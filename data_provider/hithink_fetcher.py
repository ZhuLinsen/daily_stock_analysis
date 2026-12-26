# -*- coding: utf-8 -*-
"""Optional HiThink daily bars for ordinary A-share stocks.

The only endpoint used here is ``GET /api/a-share/prices/historical``
(base ``https://fuyao.aicubes.cn``, header ``X-api-key``). Adjustment is
fixed to ``none``. The source is not registered unless an API key is
configured, and it does not serve indices, ETFs, realtime quotes, or
fundamentals. The key is never written into logs or exception text.
"""

from __future__ import annotations

import logging
import math
import re
import time
from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from src.services.stock_list_parser import ParseStatus, parse_analysis_target

from .base import STANDARD_COLUMNS, BaseFetcher, DataFetchError, UnsupportedTargetError, _is_etf_code
from .realtime_types import safe_float

logger = logging.getLogger(__name__)

_BASE_URL = "https://fuyao.aicubes.cn"
_HISTORICAL_PATH = "/api/a-share/prices/historical"
_SHANGHAI = ZoneInfo("Asia/Shanghai")
# Stay under the documented 10-year window, including the end-of-day timestamp.
_MAX_WINDOW_DAYS = 3600
_AUTH_CODES = {2001}
_CAPABILITY_DENIED_CODE = 2003
_PERMISSION_CODE = 2004
_RATE_LIMIT_CODE = 4001
_SERVER_CODES = {5001, 5002, 5003}
_COOLDOWN_SECONDS = 60.0
_ADJUSTMENT = "none"


class HiThinkRequestError(DataFetchError):
    """Business or transport failure that must not include the API key."""

    def __init__(
        self,
        message: str,
        *,
        code: Optional[int] = None,
        permission: bool = False,
        rate_limited: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.permission = permission
        self.rate_limited = rate_limited


class HiThinkFetcher(BaseFetcher):
    """Last-resort unadjusted daily bars for ordinary A-share stocks."""

    name = "HiThinkFetcher"
    priority = 100

    def __init__(self, api_key: Optional[str] = None, *, retry_backoff: float = 0.2) -> None:
        self.api_key = (api_key or "").strip()
        self.priority = 100
        self.kline_adjust = _ADJUSTMENT
        self.timeout = 15.0
        self.retry_backoff = max(0.0, float(retry_backoff))
        self._lock = RLock()
        self._cooldown_until = 0.0
        self._daily_disabled_until = 0.0
        self._daily_cache: Dict[Tuple[str, str], pd.DataFrame] = {}
        self._daily_coverage: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
        self._last_error = ""
        self._successful = False

    def is_available(self, capability: str = "") -> bool:
        if not self.api_key:
            return False
        now = time.monotonic()
        with self._lock:
            if now < self._cooldown_until:
                return False
            if capability == "daily_data" and now < self._daily_disabled_until:
                return False
        return True

    def _remember_error(
        self,
        message: str,
        *,
        cooldown: bool = False,
        daily_only: bool = False,
    ) -> None:
        with self._lock:
            self._last_error = message
            deadline = time.monotonic() + _COOLDOWN_SECONDS
            if cooldown:
                self._cooldown_until = deadline
            if daily_only:
                self._daily_disabled_until = deadline

    def _mark_success(self) -> None:
        with self._lock:
            self._successful = True
            self._last_error = ""

    def _thscode(self, stock_code: str) -> Tuple[str, str]:
        """Map a project stock code to a documented ``thscode``.

        Exchange comes from the existing analysis-target parser. ETF, index,
        and non-A-share identities are rejected instead of being sent upstream.
        """
        target = parse_analysis_target(stock_code)
        if target.asset_type != ParseStatus.STOCK:
            raise UnsupportedTargetError("HiThink prices API supports A-share stocks only")
        if target.exchange not in {"SH", "SZ", "BJ"}:
            raise UnsupportedTargetError("HiThink prices API supports SH, SZ, and BJ stocks only")
        code = target.normalized_code
        if not re.fullmatch(r"\d{6}", code):
            raise UnsupportedTargetError("HiThink prices API supports 6-digit A-share codes only")
        if _is_etf_code(code):
            raise UnsupportedTargetError("HiThink prices API does not document ETF coverage")
        return f"{code}.{target.exchange}", code

    def _request(self, path: str, params: Dict[str, Any]) -> Dict[str, Any]:
        """Send one historical request. Permission failures cool daily bars only."""
        if not self.api_key:
            raise DataFetchError("HiThink API key is not configured")
        if not self.is_available("daily_data"):
            raise DataFetchError("HiThink is cooling down after an authentication or rate-limit failure")

        url = f"{_BASE_URL}{path}"
        headers = {"X-api-key": self.api_key, "Accept": "application/json"}
        last_error: Optional[Exception] = None
        for attempt in range(3):
            try:
                response = requests.get(url, params=params, headers=headers, timeout=self.timeout)
            except requests.Timeout:
                last_error = HiThinkRequestError("HiThink request timed out")
                logger.warning("[HiThinkFetcher] request timed out: path=%s attempt=%s", path, attempt + 1)
                self._sleep_before_retry(attempt)
                continue
            except requests.RequestException:
                last_error = HiThinkRequestError("HiThink request failed")
                logger.warning("[HiThinkFetcher] request failed: path=%s attempt=%s", path, attempt + 1)
                self._sleep_before_retry(attempt)
                continue

            if response.status_code != 200:
                if response.status_code == 429:
                    last_error = HiThinkRequestError("HiThink rate limit", code=429, rate_limited=True)
                    if attempt < 2:
                        self._sleep_before_retry(attempt)
                        continue
                    self._remember_error(str(last_error), cooldown=True)
                    raise last_error
                last_error = HiThinkRequestError(f"HiThink HTTP {response.status_code}")
                if response.status_code >= 500:
                    self._sleep_before_retry(attempt)
                    continue
                if response.status_code in {401, 403}:
                    self._remember_error("HiThink authentication failed", cooldown=True)
                raise last_error

            try:
                payload = response.json()
            except ValueError as exc:
                logger.warning("[HiThinkFetcher] invalid JSON: path=%s", path)
                raise HiThinkRequestError("HiThink returned invalid JSON") from exc
            if not isinstance(payload, dict):
                logger.warning("[HiThinkFetcher] response is not an object: path=%s", path)
                raise HiThinkRequestError("HiThink response is not an object")

            code = payload.get("code")
            if code == 0:
                self._mark_success()
                return payload

            request_id = payload.get("request_id")
            logger.warning(
                "[HiThinkFetcher] business error: path=%s code=%s request_id=%s",
                path,
                code,
                request_id,
            )
            error = self._error_from_code(code)
            if error.code == _RATE_LIMIT_CODE:
                last_error = error
                if attempt < 2:
                    self._sleep_before_retry(attempt)
                    continue
                self._remember_error(str(error), cooldown=True)
                raise error
            if error.code in _SERVER_CODES and attempt < 2:
                last_error = error
                self._sleep_before_retry(attempt)
                continue
            if error.code in _AUTH_CODES:
                self._remember_error(str(error), cooldown=True)
            elif error.permission:
                self._remember_error(str(error), daily_only=True)
            else:
                self._remember_error(str(error))
            raise error

        if last_error is not None:
            if isinstance(last_error, HiThinkRequestError) and (
                last_error.code == _RATE_LIMIT_CODE or last_error.rate_limited
            ):
                self._remember_error(str(last_error), cooldown=True)
            raise last_error
        raise HiThinkRequestError("HiThink request failed")

    def _sleep_before_retry(self, attempt: int) -> None:
        if attempt >= 2 or self.retry_backoff <= 0:
            return
        time.sleep(self.retry_backoff * (2 ** attempt))

    @staticmethod
    def _error_from_code(code: Any) -> HiThinkRequestError:
        if code in _AUTH_CODES:
            return HiThinkRequestError("HiThink authentication failed", code=int(code))
        if code in {_CAPABILITY_DENIED_CODE, _PERMISSION_CODE}:
            return HiThinkRequestError(
                "HiThink credential is not authorized for this capability",
                code=int(code),
                permission=True,
            )
        if code == _RATE_LIMIT_CODE:
            return HiThinkRequestError("HiThink rate limit", code=int(code), rate_limited=True)
        if code in _SERVER_CODES:
            return HiThinkRequestError("HiThink upstream error", code=int(code))
        if code in {1001, 1002, 1003, 1004}:
            return HiThinkRequestError(f"HiThink rejected the request parameters ({code})", code=int(code))
        if code in {3001, 3004}:
            return HiThinkRequestError("HiThink does not have this target", code=int(code))
        if code == 3002:
            return HiThinkRequestError("HiThink data is not ready", code=int(code))
        return HiThinkRequestError(
            "HiThink returned an unsuccessful response",
            code=code if isinstance(code, int) else None,
        )

    @staticmethod
    def _date_to_ms(date_str: str, *, end_of_day: bool = False) -> int:
        moment = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=_SHANGHAI)
        if end_of_day:
            moment = moment + timedelta(days=1) - timedelta(milliseconds=1)
        return int(moment.timestamp() * 1000)

    @staticmethod
    def _ms_to_date(value: Any) -> Optional[str]:
        number = safe_float(value)
        if number is None:
            return None
        moment = datetime.fromtimestamp(number / 1000, tz=timezone.utc).astimezone(_SHANGHAI)
        return moment.strftime("%Y-%m-%d")

    @staticmethod
    def _windows(start_date: str, end_date: str) -> List[Tuple[str, str]]:
        start = datetime.strptime(start_date, "%Y-%m-%d")
        end = datetime.strptime(end_date, "%Y-%m-%d")
        if end < start:
            return []
        windows: List[Tuple[str, str]] = []
        cursor = start
        while cursor <= end:
            chunk_end = min(end, cursor + timedelta(days=_MAX_WINDOW_DAYS))
            windows.append((cursor.strftime("%Y-%m-%d"), chunk_end.strftime("%Y-%m-%d")))
            cursor = chunk_end + timedelta(days=1)
        return windows

    def _cache_key(self, thscode: str) -> Tuple[str, str]:
        return thscode, self.kline_adjust

    @staticmethod
    def _next_day(date_str: str) -> str:
        return (datetime.strptime(date_str, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")

    @staticmethod
    def _previous_day(date_str: str) -> str:
        return (datetime.strptime(date_str, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")

    @classmethod
    def _merge_coverage(
        cls,
        ranges: List[Tuple[str, str]],
        start_date: str,
        end_date: str,
    ) -> List[Tuple[str, str]]:
        """Merge only overlapping or adjacent inclusive ranges."""
        if end_date < start_date:
            return list(ranges)
        pending = sorted([*ranges, (start_date, end_date)])
        merged: List[Tuple[str, str]] = []
        for start, end in pending:
            if end < start:
                continue
            if not merged or start > cls._next_day(merged[-1][1]):
                merged.append((start, end))
                continue
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        return merged

    @classmethod
    def _subtract_coverage(
        cls,
        ranges: List[Tuple[str, str]],
        start_date: str,
        end_date: str,
    ) -> List[Tuple[str, str]]:
        """Drop a window that a later payload no longer covers."""
        if end_date < start_date:
            return list(ranges)
        kept: List[Tuple[str, str]] = []
        for start, end in ranges:
            if end < start_date or start > end_date:
                kept.append((start, end))
                continue
            if start < start_date:
                kept.append((start, cls._previous_day(start_date)))
            if end > end_date:
                kept.append((cls._next_day(end_date), end))
        return kept

    @staticmethod
    def _range_covered(ranges: List[Tuple[str, str]], start_date: str, end_date: str) -> bool:
        return any(covered_start <= start_date and covered_end >= end_date for covered_start, covered_end in ranges)

    @staticmethod
    def _has_daily_rows(frame: pd.DataFrame) -> bool:
        return (
            frame is not None
            and not frame.empty
            and "date" in frame.columns
            and bool(frame["date"].notna().any())
        )

    def _usable_daily_frame(self, frame: pd.DataFrame) -> pd.DataFrame:
        """Rows that survive the same cleaning as ``_normalize_data``."""
        if not self._has_daily_rows(frame):
            return frame.iloc[0:0].copy()
        parsed = pd.to_datetime(frame["date"], errors="coerce")
        numbers = {
            column: pd.to_numeric(frame.get(column), errors="coerce").replace(
                [math.inf, -math.inf], pd.NA
            )
            for column in ("open_price", "high_price", "low_price", "close_price", "volume")
        }
        mask = parsed.notna()
        for series in numbers.values():
            mask = mask & series.notna()
        mask = mask & (numbers["close_price"] > 0) & (numbers["volume"] >= 0)
        return frame.loc[mask].copy()

    def _usable_daily_dates(self, frame: pd.DataFrame) -> List[str]:
        """Dates that survive the same cleaning as ``_normalize_data``."""
        usable = self._usable_daily_frame(frame)
        if usable.empty:
            return []
        parsed = pd.to_datetime(usable["date"], errors="coerce").dt.strftime("%Y-%m-%d")
        return sorted(set(parsed.dropna().tolist()))

    @staticmethod
    def _only_weekend(first: datetime, last: datetime) -> bool:
        """True when every day from first through last is Saturday or Sunday."""
        if last < first:
            return True
        cursor = first
        while cursor <= last:
            if cursor.weekday() < 5:
                return False
            cursor += timedelta(days=1)
        return True

    @classmethod
    def _sessions_continue(cls, previous: str, current: str) -> bool:
        """Join the next session only when no weekday is missing.

        A three-day calendar gap is a weekend only from Friday to Monday.
        Tuesday to Friday is the same distance and skips two trading days.
        """
        prev = datetime.strptime(previous, "%Y-%m-%d")
        nxt = datetime.strptime(current, "%Y-%m-%d")
        gap = (nxt - prev).days
        if gap == 1:
            return True
        return gap == 3 and prev.weekday() == 4 and nxt.weekday() == 0

    @classmethod
    def _session_spans(cls, dates: List[str]) -> List[Tuple[str, str]]:
        """Join consecutive sessions and a Friday-to-Monday weekend only."""
        spans: List[Tuple[str, str]] = []
        for day in dates:
            if not spans:
                spans.append((day, day))
                continue
            start, end = spans[-1]
            if cls._sessions_continue(end, day):
                spans[-1] = (start, day)
                continue
            spans.append((day, day))
        return spans

    @classmethod
    def _covers_requested_window(cls, dates: List[str], start_date: str, end_date: str) -> bool:
        spans = cls._session_spans(dates)
        if len(spans) != 1 or end_date < start_date:
            return False
        span_start, span_end = spans[0]
        if span_start < start_date or span_end > end_date:
            return False
        start = datetime.strptime(start_date, "%Y-%m-%d")
        end = datetime.strptime(end_date, "%Y-%m-%d")
        first = datetime.strptime(span_start, "%Y-%m-%d")
        last = datetime.strptime(span_end, "%Y-%m-%d")
        return cls._only_weekend(start, first - timedelta(days=1)) and cls._only_weekend(
            last + timedelta(days=1),
            end,
        )

    @staticmethod
    def _cn_sessions(start_date: str, end_date: str) -> Optional[List[str]]:
        """CN session labels, or None when the trading calendar is unavailable."""
        from datetime import date as date_cls

        from src.core.trading_calendar import get_trading_dates

        sessions = get_trading_dates(
            "cn",
            date_cls.fromisoformat(start_date),
            date_cls.fromisoformat(end_date),
        )
        if sessions is None:
            return None
        return [pd.Timestamp(session).strftime("%Y-%m-%d") for session in sessions]

    def _omits_trading_day(self, dates: List[str], start_date: str, end_date: str) -> bool:
        """True when a CN session inside the request is absent from the response.

        A statutory closure is not a gap. Without a calendar, a weekday that is
        not a Friday-to-Monday weekend is treated as missing.
        """
        if not dates or end_date < start_date:
            return False
        sessions = self._cn_sessions(start_date, end_date)
        if sessions is None:
            return not self._covers_requested_window(dates, start_date, end_date)
        returned = set(dates)
        return any(session not in returned for session in sessions)

    def _store_daily(self, thscode: str, start_date: str, end_date: str, frame: pd.DataFrame) -> bool:
        incoming = self._usable_daily_frame(frame)
        dates = self._usable_daily_dates(incoming)
        if not dates or end_date < start_date:
            return False
        covers = self._covers_requested_window(dates, start_date, end_date)
        covered = [(start_date, end_date)] if covers else self._session_spans(dates)
        with self._lock:
            key = self._cache_key(thscode)
            current = self._daily_cache.get(key)
            if current is None or current.empty:
                stored = incoming
            else:
                stored = pd.concat([current, incoming], ignore_index=True)
                if "date" in stored.columns:
                    stored = stored.drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
            self._daily_cache[key] = stored
            ranges = self._daily_coverage.get(key, [])
            if not covers:
                ranges = self._subtract_coverage(ranges, start_date, end_date)
            for covered_start, covered_end in covered:
                ranges = self._merge_coverage(ranges, covered_start, covered_end)
            self._daily_coverage[key] = ranges
            return True

    def _load_daily(self, thscode: str, start_date: str, end_date: str) -> Optional[pd.DataFrame]:
        with self._lock:
            key = self._cache_key(thscode)
            if not self._range_covered(self._daily_coverage.get(key, []), start_date, end_date):
                return None
            cached = self._daily_cache.get(key)
            if cached is None or cached.empty:
                return None
            frame = cached.copy()
        if "date" not in frame.columns:
            return None
        dates = pd.to_datetime(frame["date"], errors="coerce")
        mask = dates.notna() & (dates >= pd.Timestamp(start_date)) & (dates <= pd.Timestamp(end_date))
        return frame.loc[mask].reset_index(drop=True)

    def _bars_frame(self, rows: Any, *, thscode: str) -> pd.DataFrame:
        if rows is None:
            return pd.DataFrame()
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise HiThinkRequestError("HiThink historical response has an invalid item list")
        frame = pd.DataFrame(rows)
        if frame.empty:
            return frame
        required = {"date_ms", "open_price", "high_price", "low_price", "close_price", "volume", "turnover"}
        if not required.issubset(frame.columns):
            raise HiThinkRequestError("HiThink historical response is missing required fields")
        frame["date"] = frame["date_ms"].map(self._ms_to_date)
        frame["thscode"] = thscode
        return frame

    def _fetch_historical_window(self, thscode: str, start_date: str, end_date: str) -> pd.DataFrame:
        payload = self._request(
            _HISTORICAL_PATH,
            {
                "thscode": thscode,
                "interval": "1d",
                "start": self._date_to_ms(start_date),
                "end": self._date_to_ms(end_date, end_of_day=True),
                "adjust": self.kline_adjust,
            },
        )
        data = payload.get("data") or {}
        if not isinstance(data, dict):
            raise HiThinkRequestError("HiThink historical response data is invalid")
        return self._bars_frame(data.get("item"), thscode=thscode)

    def _fetch_raw_data(self, stock_code: str, start_date: str, end_date: str) -> pd.DataFrame:
        thscode, _code = self._thscode(stock_code)
        cached = self._load_daily(thscode, start_date, end_date)
        if cached is not None:
            return cached
        frames: List[pd.DataFrame] = []
        for window_start, window_end in self._windows(start_date, end_date):
            window = self._fetch_historical_window(thscode, window_start, window_end)
            frames.append(window)
            self._store_daily(thscode, window_start, window_end, window)
        frame = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
        dates = self._usable_daily_dates(frame)
        if self._omits_trading_day(dates, start_date, end_date):
            raise DataFetchError("HiThink daily bars omit a trading day in the requested window")
        return frame

    def _normalize_data(self, df: pd.DataFrame, stock_code: str) -> pd.DataFrame:
        _thscode, code = self._thscode(stock_code)
        if df.empty:
            return pd.DataFrame(columns=["code", *STANDARD_COLUMNS])
        result = pd.DataFrame(
            {
                "date": df["date"],
                "open": pd.to_numeric(df["open_price"], errors="coerce"),
                "high": pd.to_numeric(df["high_price"], errors="coerce"),
                "low": pd.to_numeric(df["low_price"], errors="coerce"),
                "close": pd.to_numeric(df["close_price"], errors="coerce"),
                "volume": pd.to_numeric(df["volume"], errors="coerce"),
                "amount": pd.to_numeric(df["turnover"], errors="coerce"),
            }
        )
        for column in ("open", "high", "low", "close", "volume", "amount"):
            result[column] = result[column].replace([math.inf, -math.inf], pd.NA)
        result["date"] = pd.to_datetime(result["date"], errors="coerce").dt.strftime("%Y-%m-%d")
        candidate_dates = result["date"].dropna()
        self._remember_close_gaps(result)
        result = result.dropna(subset=["date", "open", "high", "low", "close", "volume"])
        result = result[(result["close"] > 0) & (result["volume"] >= 0)]
        if not result.empty:
            first = result["date"].min()
            last = result["date"].max()
            kept = set(result["date"].tolist())
            if any(first < day < last and day not in kept for day in candidate_dates):
                raise DataFetchError("HiThink daily bars contain an interior gap")
        result = result.sort_values("date").drop_duplicates("date", keep="last")
        previous = result["close"].shift(1)
        result["pct_chg"] = ((result["close"] / previous.where(previous > 0)) - 1) * 100
        result["code"] = code
        result = result[["code", *STANDARD_COLUMNS]].reset_index(drop=True)
        result.attrs["price_adjustment"] = self.kline_adjust
        return result
