# -*- coding: utf-8 -*-
"""Tencent direct daily K-lines and market breadth for A-share fallback routing."""

from __future__ import annotations

import logging
import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import partial
from typing import Any, NamedTuple, Optional

import pandas as pd
import requests

try:
    import exchange_calendars as xcals
except ImportError:  # pragma: no cover - dependency is present in supported installs
    xcals = None

from src.core.trading_calendar import get_market_now
from src.data.stock_index_loader import get_active_a_share_stock_codes

from .base import BaseFetcher, DataFetchError, STANDARD_COLUMNS, normalize_stock_code, is_bse_code

logger = logging.getLogger(__name__)

_MAX_KLINE_BARS = 800
_QUOTE_BATCH_SIZE = 80
_QUOTE_WORKERS = 4
_MARKET_STATS_BUDGET_SECONDS = 25
_MIN_QUOTE_COVERAGE = 0.98
_MARKET_CLOSE_TIMESTAMP = "150000"
_QUOTE_ROW = re.compile(r'v_((?:sh|sz|bj)[0-9]{6})="([^"\r\n]*)";')


class _MarketQuote(NamedTuple):
    change: int | None
    amount_yuan: float
    limit_up: bool = False
    limit_down: bool = False


class TencentFetcher(BaseFetcher):
    """Fetch daily K-lines and broad-market quote aggregates from Tencent."""

    name = "TencentFetcher"
    # This direct endpoint is the last-resort A-share daily fallback. Keeping
    # it at priority 0 made a single Efinance failure skip the richer built-in
    # fallback chain and try Tencent before AkShare/PyTDX/Baostock/YFinance.
    priority = 5
    allow_empty_daily_data = True

    _KLINE_ENDPOINT = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    _QUOTE_ENDPOINT = "https://qt.gtimg.cn/q"
    _HTTP_TIMEOUT_SECONDS = 8

    def __init__(self) -> None:
        self.priority = _read_tencent_priority()

    def _fetch_raw_data(self, stock_code: str, start_date: str, end_date: str) -> pd.DataFrame:
        symbol = _to_tencent_symbol(stock_code)
        if not symbol:
            raise DataFetchError(f"TencentFetcher unsupported stock code: {stock_code}")

        lookback = _estimate_lookback_days(start_date=start_date, end_date=end_date)
        explicit_start = _format_tencent_date(start_date)
        explicit_end = _format_tencent_date(end_date)
        explicit_window = (
            f"{explicit_start},{explicit_end}"
            if explicit_start and explicit_end
            else ","
        )
        response = requests.get(
            self._KLINE_ENDPOINT,
            params={"param": f"{symbol},day,{explicit_window},{lookback},qfq"},
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json,text/plain,*/*"},
            timeout=self._HTTP_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        payload = response.json()
        rows = _extract_kline_rows(payload, symbol=symbol)
        if not rows:
            logger.info("TencentFetcher empty daily history for %s", stock_code)
            return _empty_daily_frame()

        df = pd.DataFrame(rows)
        first_returned_date = _first_returned_date(df)
        if first_returned_date and _is_capped_history_incomplete(
            first_returned_date=first_returned_date,
            start_date=start_date,
            lookback=lookback,
            returned_rows=len(rows),
        ):
            logger.info(
                "TencentFetcher incomplete capped daily history for %s: first_date=%s requested_start=%s",
                stock_code,
                first_returned_date,
                start_date,
            )
            return _empty_daily_frame()

        df = df[(df["date"] >= start_date) & (df["date"] <= end_date)]
        if df.empty:
            logger.info(
                "TencentFetcher daily history outside requested range for %s: %s~%s",
                stock_code,
                start_date,
                end_date,
            )
            return _empty_daily_frame()
        return df

    def _normalize_data(self, df: pd.DataFrame, stock_code: str) -> pd.DataFrame:
        normalized = df.copy()
        if "date" in normalized.columns:
            normalized = normalized.sort_values("date", ascending=True).reset_index(drop=True)
        for column in ("open", "high", "low", "close", "volume", "amount"):
            if column in normalized.columns:
                normalized[column] = pd.to_numeric(normalized[column], errors="coerce")
        from .base import derive_pct_chg_with_missing_dates

        pct_chg_missing_dates: frozenset[str] = frozenset()
        if "pct_chg" not in normalized.columns:
            raw_pct_chg, pct_chg_missing_dates = derive_pct_chg_with_missing_dates(
                normalized.get("date"),
                normalized["close"],
            )
            normalized["pct_chg"] = raw_pct_chg.fillna(0.0)
        normalized = normalized[["date", "open", "high", "low", "close", "volume", "amount", "pct_chg"]]
        if pct_chg_missing_dates:
            normalized.attrs["pct_chg_missing_dates"] = pct_chg_missing_dates
        return normalized

    def get_market_stats(
        self, *, allow_cache: bool = True, require_close: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Aggregate fresh quotes for the mainland session using the local equity roster."""
        # Each call requests new quotes, including callers that disallow cached statistics.
        now = get_market_now("cn")
        if now.weekday() >= 5:
            return None
        trade_date = now.strftime("%Y%m%d")
        symbols = tuple(_to_tencent_symbol(code) for code in get_active_a_share_stock_codes())
        if {symbol[:2] for symbol in symbols} != {"sh", "sz", "bj"}:
            logger.info("Tencent market stats skipped: mainland equity roster is unavailable")
            return None

        batch_count = math.ceil(len(symbols) / _QUOTE_BATCH_SIZE)
        # Spread each exchange across batches so a lost batch does not erase a board.
        batches = (symbols[offset::batch_count] for offset in range(batch_count))
        fetch_batch = partial(
            self._fetch_market_stats_batch,
            trade_date=trade_date,
            require_close=require_close,
            deadline=time.monotonic() + _MARKET_STATS_BUDGET_SECONDS,
        )
        quotes: dict[str, _MarketQuote] = {}
        with ThreadPoolExecutor(max_workers=_QUOTE_WORKERS) as pool:
            for batch in pool.map(fetch_batch, batches):
                quotes.update(batch)

        priced = [quote for quote in quotes.values() if quote.change is not None]
        if len(quotes) < len(symbols) * _MIN_QUOTE_COVERAGE or not priced:
            logger.info(
                "Tencent market stats skipped: received=%s expected=%s priced=%s session=%s",
                len(quotes), len(symbols), len(priced), trade_date,
            )
            return None

        # The existing turnover field represents the Shanghai and Shenzhen markets.
        amount = math.fsum(quote.amount_yuan for symbol, quote in quotes.items() if not symbol.startswith("bj"))
        if amount <= 0:
            return None
        return {
            "up_count": sum(quote.change == 1 for quote in priced),
            "down_count": sum(quote.change == -1 for quote in priced),
            "flat_count": sum(quote.change == 0 for quote in priced),
            "limit_up_count": sum(quote.limit_up for quote in priced),
            "limit_down_count": sum(quote.limit_down for quote in priced),
            "total_amount": amount / 1e8,
            "coverage": {
                "received": len(quotes),
                "expected": len(symbols),
                "trade_date": now.date().isoformat(),
                **({"closing_quotes_verified": True} if require_close else {}),
            },
        }

    def _fetch_market_stats_batch(
        self, symbols: tuple[str, ...], *, trade_date: str, require_close: bool, deadline: float,
    ) -> dict[str, _MarketQuote]:
        quotes: dict[str, _MarketQuote] = {}
        pending = set(symbols)
        for _ in range(2):
            remaining = deadline - time.monotonic()
            if not pending or remaining <= 0:
                break
            try:
                response = self._request_quotes(
                    tuple(sorted(pending)),
                    timeout=(min(3, remaining / 2), min(5, remaining / 2)),
                )
            except requests.RequestException as exc:
                logger.debug("Tencent market quote batch failed: %s", type(exc).__name__)
                continue

            for symbol, payload in _QUOTE_ROW.findall(response):
                if symbol not in pending:
                    continue
                quote = _parse_market_quote(symbol, payload, trade_date, require_close=require_close)
                if quote is not None:
                    quotes[symbol] = quote
                    pending.remove(symbol)
        return quotes

    def _request_quotes(self, symbols: tuple[str, ...], *, timeout: float | tuple[float, float]) -> str:
        response = requests.get(
            f"{self._QUOTE_ENDPOINT}={','.join(symbols)}",
            headers={"Referer": "https://finance.qq.com", "User-Agent": "Mozilla/5.0"},
            timeout=timeout,
        )
        response.raise_for_status()
        response.encoding = "gbk"
        return response.text

    def get_stock_name(self, stock_code: str) -> Optional[str]:
        symbol = _to_tencent_symbol(stock_code)
        if not symbol:
            return None
        try:
            content = self._request_quotes((symbol,), timeout=self._HTTP_TIMEOUT_SECONDS).strip()
            data_start = content.find('"')
            data_end = content.rfind('"')
            if data_start == -1 or data_end <= data_start:
                return None
            fields = content[data_start + 1:data_end].split("~")
            if len(fields) <= 2 or fields[2].strip() != symbol[2:]:
                return None
            name = fields[1].strip()
            return name or None
        except Exception:
            logger.debug(
                "TencentFetcher stock name lookup failed for %s",
                stock_code,
                exc_info=True,
            )
            return None


def _quote_number(value: str) -> float | None:
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _parse_market_quote(
    symbol: str, payload: str, trade_date: str, *, require_close: bool,
) -> _MarketQuote | None:
    fields = payload.split("~")
    # Field 30 is YYYYMMDDhhmmss. Field 40 identifies halted or delisted symbols.
    if len(fields) < 49 or fields[2] != symbol[2:]:
        return None
    timestamp = fields[30]
    if len(timestamp) != 14 or not timestamp.isascii() or not timestamp.isdigit() or timestamp[:8] != trade_date:
        return None
    status = fields[40].strip()
    if status == "D":
        return _MarketQuote(None, 0.0)

    # Field 35 carries price/volume/turnover in yuan, while field 37 uses 10,000 yuan.
    traded = fields[35].split("/")
    amount = _quote_number(traded[2]) if len(traded) == 3 else None
    if amount is None:
        amount_wan = _quote_number(fields[37])
        if amount_wan is None:
            return None
        amount = amount_wan * 1e4
    # A confirmed zero-turnover suspension has no closing price to contribute.
    if status == "S" and amount == 0:
        return _MarketQuote(None, 0.0)
    if require_close and timestamp[8:] < _MARKET_CLOSE_TIMESTAMP:
        return None
    if status == "S":
        return _MarketQuote(None, amount)

    price = _quote_number(fields[3])
    previous = _quote_number(fields[4])
    if not price or not previous:
        return None
    change = (price > previous) - (price < previous)
    # Use the quote's published limits, including risk-warning and listing-day rules.
    return _MarketQuote(
        change,
        amount,
        limit_up=change > 0 and price == _quote_number(fields[47]),
        limit_down=change < 0 and price == _quote_number(fields[48]),
    )


def _to_tencent_symbol(stock_code: str) -> str:
    raw_code = (stock_code or "").strip().upper()
    code = normalize_stock_code(stock_code)
    if not code or not code.isdigit() or len(code) != 6:
        return ""
    if raw_code.startswith(("SH", "SS")) or raw_code.endswith((".SH", ".SS")):
        return f"sh{code}"
    if raw_code.startswith("SZ") or raw_code.endswith(".SZ"):
        return f"sz{code}"
    if raw_code.startswith("BJ") or raw_code.endswith(".BJ"):
        return f"bj{code}"
    if is_bse_code(code):
        return f"bj{code}"
    if code.startswith(("6", "5", "9")):
        return f"sh{code}"
    return f"sz{code}"


def _read_tencent_priority() -> int:
    raw_value = os.getenv("TENCENT_PRIORITY", "5")
    try:
        return int(str(raw_value).strip())
    except (TypeError, ValueError):
        logger.warning(
            "TENCENT_PRIORITY=%r is not a valid integer; falling back to 5",
            raw_value,
        )
        return 5


def _estimate_lookback_days(*, start_date: str, end_date: str) -> int:
    try:
        start = datetime.strptime(start_date, "%Y-%m-%d")
        end = datetime.strptime(end_date, "%Y-%m-%d")
        calendar_days = max(1, (end - start).days + 1)
    except ValueError:
        calendar_days = 90
    # Trading days are sparse over calendar days; add margin for holidays/suspensions.
    return max(30, min(_MAX_KLINE_BARS, int(calendar_days * 1.8) + 20))


def _empty_daily_frame() -> pd.DataFrame:
    return pd.DataFrame(columns=STANDARD_COLUMNS)


def _first_returned_date(df: pd.DataFrame) -> Optional[str]:
    if "date" not in df.columns or df.empty:
        return None
    dates = pd.to_datetime(df["date"], errors="coerce").dropna()
    if dates.empty:
        return None
    return dates.min().strftime("%Y-%m-%d")


def _is_capped_history_incomplete(
    *,
    first_returned_date: str,
    start_date: str,
    lookback: int,
    returned_rows: int,
) -> bool:
    hit_cap = lookback >= _MAX_KLINE_BARS and returned_rows >= _MAX_KLINE_BARS
    if not hit_cap:
        return False
    try:
        first = datetime.strptime(first_returned_date, "%Y-%m-%d")
        requested_start = datetime.strptime(start_date, "%Y-%m-%d")
    except ValueError:
        return False
    return first > _first_trading_date_on_or_after(requested_start)


def _first_trading_date_on_or_after(start_date: datetime) -> datetime:
    if xcals is not None:
        try:
            cal = xcals.get_calendar("XSHG")
            session = cal.date_to_session(start_date.date(), direction="next")
            return datetime.combine(session.date(), datetime.min.time())
        except Exception:
            pass

    current = start_date
    while current.weekday() >= 5:
        current += timedelta(days=1)
    return current


def _format_tencent_date(date_text: str) -> Optional[str]:
    try:
        return datetime.strptime(date_text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def _is_star_market(symbol: str) -> bool:
    """Return True for STAR Market codes (688xxx, and 689xxx CDRs).

    Accepts Tencent symbols (``sh688111``), bare codes (``688111``) and
    suffixed codes (``688111.SH``).
    """
    code = (symbol or "").strip().lower()
    if code[:2] in ("sh", "sz", "bj"):
        code = code[2:]
    return code.startswith(("688", "689"))


def _lots_to_shares(volume: Any, symbol: str = "") -> Any:
    """Convert Tencent daily K-line volume to shares.

    Tencent reports volume in lots (手, 100 shares) for most A-shares, but in
    shares (股) for STAR Market stocks (688/689). Multiplying STAR Market volume
    by 100 inflates it 100x (Refs #2350).
    """
    try:
        value = float(volume)
    except (TypeError, ValueError):
        return volume
    return value if _is_star_market(symbol) else value * 100


def _extract_kline_rows(payload: dict[str, Any], *, symbol: str) -> list[dict[str, Any]]:
    data = payload.get("data") if isinstance(payload, dict) else None
    item = data.get(symbol) if isinstance(data, dict) else None
    if not isinstance(item, dict):
        return []
    rows = item.get("qfqday") or item.get("day") or []
    result: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        amount: Optional[Any] = row[6] if len(row) > 6 else None
        result.append(
            {
                "date": str(row[0]),
                "open": row[1],
                "close": row[2],
                "high": row[3],
                "low": row[4],
                "volume": _lots_to_shares(row[5], symbol),
                "amount": amount,
            }
        )
    return result
