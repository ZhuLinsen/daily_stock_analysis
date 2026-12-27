# -*- coding: utf-8 -*-
"""Time-aligned intraday relative volume (RVOL at Time) for US regular sessions.

Avoids comparing an incomplete intraday cumulative volume against prior full
trading-day averages (Issue #2845). Aligns today's completed 5-minute regular
session bars with the exact same elapsed window across the prior N eligible
XNYS trading sessions, and fails closed to ``intraday_unavailable`` whenever
reliable same-time minute data cannot be established.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

from src.core.trading_calendar import MARKET_TIMEZONE, get_session_open_close

logger = logging.getLogger(__name__)

_US_TZ = ZoneInfo(MARKET_TIMEZONE["us"])
_COMPACT_TZ_OFFSET_RE = re.compile(r"([+-]\d{2})(\d{2})$")

SessionWindowResolver = Callable[[date], Tuple[Optional[datetime], Optional[datetime]]]


def parse_iso_datetime(raw_val: Any) -> Optional[datetime]:
    """Parse a ``datetime`` or ISO-8601 string (including ``Z``/``z`` and compact ``+0800`` offsets on Python 3.10)."""
    if isinstance(raw_val, datetime):
        return raw_val
    if not isinstance(raw_val, str):
        return None
    text = raw_val.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        iso_text = f"{text[:-1]}+00:00"
    else:
        iso_text = _COMPACT_TZ_OFFSET_RE.sub(r"\1:\2", text)
    try:
        return datetime.fromisoformat(iso_text)
    except ValueError:
        return None


def extract_quote_session_date(quote: Any, *, market_tz: Any = None) -> Optional[str]:
    """Return explicit ``YYYY-MM-DD`` provider session date from a quote object or dict, if any."""
    if quote is None:
        return None
    is_map = isinstance(quote, Mapping)
    for attr in ("session_date", "trade_date", "quote_date", "provider_timestamp"):
        raw_val = quote.get(attr) if is_map else getattr(quote, attr, None)
        if raw_val is None:
            continue
        parsed_date: Optional[str] = None
        if isinstance(raw_val, datetime):
            dt = raw_val
            if dt.tzinfo is not None and market_tz is not None:
                dt = dt.astimezone(market_tz)
            parsed_date = dt.date().isoformat()
        elif isinstance(raw_val, date):
            parsed_date = raw_val.isoformat()
        else:
            text = str(raw_val).strip()
            if len(text) == 10 and text[4:5] == "-" and text[7:8] == "-":
                try:
                    parsed_date = date.fromisoformat(text).isoformat()
                except ValueError:
                    parsed_date = None
            elif text:
                dt = parse_iso_datetime(text)
                if dt is not None:
                    if dt.tzinfo is not None and market_tz is not None:
                        dt = dt.astimezone(market_tz)
                    parsed_date = dt.date().isoformat()
        if parsed_date is not None:
            return parsed_date
    return None


def aligned_quote_fields(
    context: Dict[str, Any],
    quote: Any = None,
    *,
    market_tz: Any = None,
) -> Dict[str, Any]:
    """Override a provider's full-day ratio only when positive same-session-date proof matches."""
    basis = context.get("basis")
    if basis not in ("intraday_rvol_5d", "intraday_unavailable"):
        return {}
    tz = market_tz if market_tz is not None else _US_TZ
    quote_session_date = extract_quote_session_date(quote, market_tz=tz)
    expected_session_date = extract_quote_session_date(
        {"session_date": context.get("session_date")},
        market_tz=tz,
    )
    if (
        quote_session_date is None
        or expected_session_date is None
        or quote_session_date != expected_session_date
    ):
        return {}
    ratio = context.get("ratio") if basis == "intraday_rvol_5d" else None
    return {
        "volume_ratio": round(ratio, 2) if ratio is not None else None,
        "volume_ratio_basis": basis,
        "volume_ratio_window": context.get("window_label"),
        "volume_ratio_session_date": expected_session_date,
    }


_INELIGIBLE_QUOTE_METRIC_KEYS = (
    "price",
    "change_pct",
    "change_amount",
    "volume",
    "amount",
    "volume_ratio",
    "turnover_rate",
    "amplitude",
    "open_price",
    "open",
    "high",
    "low",
    "pre_close",
    "pe_ratio",
    "pb_ratio",
    "total_mv",
    "circ_mv",
    "change_60d",
    "high_52w",
    "low_52w",
)


_CN_NUMERIC_PREFIX_RE = re.compile(r"^(?:sh|sz|csi)\.?\d{5,6}(?:\.(?:sh|sz|csi))?$", re.IGNORECASE)
_EXCHANGE_TO_MARKET = {
    "US": "us",
    "SH": "cn",
    "SZ": "cn",
    "BJ": "cn",
    "CSI": "cn",
    "HK": "hk",
    "T": "jp",
}


def resolve_agent_tool_market(
    stock_code: str,
    *,
    analysis_target: Any = None,
    quote: Any = None,
) -> Optional[str]:
    """Resolve exchange market key for Agent tool calls across canonical and US-alias tickers."""
    from data_provider.base import normalize_stock_code
    from src.core.trading_calendar import get_market_for_stock
    from src.services.stock_list_parser import ParseStatus, parse_analysis_target

    if analysis_target is not None and getattr(analysis_target, "asset_type", None) == ParseStatus.INDEX:
        exch = str(getattr(analysis_target, "exchange", "") or "").strip().upper()
        return "us" if exch == "US" else "cn"

    raw = str(stock_code or "").strip()
    normalized = normalize_stock_code(raw)
    market = get_market_for_stock(normalized) or get_market_for_stock(raw)
    if not market:
        parsed = analysis_target if analysis_target is not None else (parse_analysis_target(raw) if raw else None)
        if parsed is not None:
            exch = str(getattr(parsed, "exchange", "") or "").strip().upper()
            market = _EXCHANGE_TO_MARKET.get(exch)
    if not market and _CN_NUMERIC_PREFIX_RE.match(raw):
        market = "cn"
    if not market and quote is not None:
        market = get_market_for_stock(str(getattr(quote, "code", "") or "").strip())
        if not market:
            q_mkt = str(getattr(quote, "market", "") or "").strip().lower()
            if q_mkt in MARKET_TIMEZONE:
                market = q_mkt
    return market


def build_ineligible_us_quote_metadata(
    *,
    target_session_date: Optional[str],
    resolved_quote_date: Optional[str],
    is_stale_for_session: bool,
    is_unverified_for_session: bool,
) -> Dict[str, Any]:
    """Build explicit eligibility and freshness metadata for rejected cross-session or dateless US quotes."""
    meta: Dict[str, Any] = {
        "availability": "missing",
        "volume_ratio_suppressed": True,
    }
    if resolved_quote_date is not None:
        meta["resolved_quote_date"] = resolved_quote_date
    if target_session_date is not None:
        meta["target_session_date"] = target_session_date
    if is_stale_for_session:
        meta["is_stale_for_session"] = True
        meta["is_stale"] = True
        meta["price_stale"] = True
        meta["stale_warning"] = (
            f"Quote session date {resolved_quote_date} does not match target US session "
            f"{target_session_date}; prior-session fallback quote suppressed so it is not used as live market data."
        )
    elif is_unverified_for_session:
        meta["is_unverified_for_session"] = True
        meta["stale_warning"] = (
            f"Quote lacks provider session date or timestamp for US session {target_session_date}; "
            "unverified quote suppressed so it is not used as live intraday market data."
        )
    return meta


def isolate_ineligible_us_quote_dict(
    quote_dict: Dict[str, Any],
    *,
    target_session_date: Optional[str],
    resolved_quote_date: Optional[str],
    is_stale_for_session: bool,
    is_unverified_for_session: bool,
) -> Dict[str, Any]:
    """Strip session-bound market values from an ineligible US quote dict while preserving provenance."""
    sanitized = dict(quote_dict)
    for key in _INELIGIBLE_QUOTE_METRIC_KEYS:
        sanitized.pop(key, None)
    sanitized.update(
        build_ineligible_us_quote_metadata(
            target_session_date=target_session_date,
            resolved_quote_date=resolved_quote_date,
            is_stale_for_session=is_stale_for_session,
            is_unverified_for_session=is_unverified_for_session,
        )
    )
    return sanitized


def normalize_daily_bar_dates(series: pd.Series) -> pd.Series:
    """Normalize mixed daily bar ``date`` values to exchange-local naive midnight Timestamps.

    Daily OHLCV bars carry exchange-local calendar dates (e.g. ``2026-12-16 00:00+09:00``
    in ``Asia/Tokyo`` or ``datetime.date(2026, 12, 16)``). Converting tz-aware daily
    timestamps to UTC would shift UTC+ markets back to the prior calendar day; instead
    we preserve each entry's own local ``(year, month, day)``.
    """
    values = []
    for raw in series:
        if raw is None or raw is pd.NaT:
            values.append(pd.NaT)
            continue
        try:
            if pd.isna(raw):
                values.append(pd.NaT)
                continue
        except (TypeError, ValueError):
            pass
        if isinstance(raw, datetime):
            values.append(pd.Timestamp(year=raw.year, month=raw.month, day=raw.day))
            continue
        if isinstance(raw, date):
            values.append(pd.Timestamp(year=raw.year, month=raw.month, day=raw.day))
            continue
        try:
            text = str(raw).strip()
            if not text:
                values.append(pd.NaT)
                continue
            if len(text) >= 10 and text[4:5] == "-" and text[7:8] == "-":
                try:
                    d = date.fromisoformat(text[:10])
                    values.append(pd.Timestamp(year=d.year, month=d.month, day=d.day))
                    continue
                except ValueError:
                    pass
            ts = pd.Timestamp(raw)
            if pd.isna(ts):
                values.append(pd.NaT)
            else:
                values.append(pd.Timestamp(year=ts.year, month=ts.month, day=ts.day))
        except Exception:
            values.append(pd.NaT)
    return pd.Series(values, index=series.index)


def extract_latest_daily_bar_date(df: Optional[pd.DataFrame]) -> Optional[date]:
    """Return the latest valid exchange-local calendar date in ``df['date']``, or ``None``."""
    if df is None or getattr(df, "empty", True) or "date" not in df.columns:
        return None
    parsed = normalize_daily_bar_dates(df["date"]).dropna()
    if parsed.empty:
        return None
    return parsed.max().date()


def concat_aligned_daily_frames(base_df: pd.DataFrame, extra_df: pd.DataFrame) -> pd.DataFrame:
    """Concatenate daily OHLCV DataFrames while keeping ``date`` column dtype homogeneous."""
    work_base = base_df
    work_extra = extra_df.copy()
    if "date" in work_base.columns and "date" in work_extra.columns:
        base_dates = work_base["date"]
        extra_local = normalize_daily_bar_dates(work_extra["date"])
        if pd.api.types.is_datetime64_any_dtype(base_dates):
            tz = getattr(base_dates.dtype, "tz", None)
            if tz is not None:
                extra_local = extra_local.dt.tz_localize(tz)
            work_extra["date"] = extra_local
        else:
            non_null = base_dates.dropna()
            if not non_null.empty and any(isinstance(v, pd.Timestamp) for v in non_null):
                work_base = work_base.copy()
                work_base.attrs.update(base_df.attrs)
                work_base["date"] = normalize_daily_bar_dates(work_base["date"])
                work_extra["date"] = extra_local
            elif not non_null.empty and isinstance(non_null.iloc[-1], str):
                work_extra["date"] = extra_local.dt.strftime("%Y-%m-%d")
            else:
                work_extra["date"] = extra_local.dt.date
    if not work_extra.empty:
        keep_cols = [
            col for col in work_extra.columns
            if col == "date" or not bool(work_extra[col].isna().all())
        ]
        missing_all_na = [
            col for col in work_extra.columns
            if col not in keep_cols and col not in work_base.columns
        ]
        work_extra = work_extra[keep_cols]
    else:
        missing_all_na = []
    combined = pd.concat([work_base, work_extra], ignore_index=True)
    for col in missing_all_na:
        combined[col] = None
    combined.attrs.update(base_df.attrs)
    return combined


def sanitize_intraday_analysis_context(
    context: Dict[str, Any],
    intraday_volume_context: Optional[Mapping[str, Any]] = None,
    *,
    is_partial_bar: bool = False,
) -> Dict[str, Any]:
    """Strip unaligned full-day volume ratios from ``context`` and nested ``today`` during US intraday."""
    if not isinstance(context, dict) or not context:
        return context
    ctx = dict(context)
    basis = None
    ratio_val: Optional[float] = None
    window_label: Optional[str] = None
    scoped_session: Optional[str] = None
    if isinstance(intraday_volume_context, Mapping):
        raw_basis = intraday_volume_context.get("basis")
        if raw_basis in ("intraday_rvol_5d", "intraday_unavailable"):
            basis = str(raw_basis)
        raw_ratio = intraday_volume_context.get("ratio")
        if (
            basis == "intraday_rvol_5d"
            and isinstance(raw_ratio, (int, float))
            and not isinstance(raw_ratio, bool)
            and math.isfinite(float(raw_ratio))
            and float(raw_ratio) >= 0.0
        ):
            ratio_val = round(float(raw_ratio), 2)
        raw_win = intraday_volume_context.get("window_label")
        if isinstance(raw_win, str) and raw_win.strip():
            window_label = raw_win.strip()
        scoped_session = extract_quote_session_date(
            {"session_date": intraday_volume_context.get("session_date")},
            market_tz=_US_TZ,
        )

    today_raw = ctx.get("today")
    today_dict = dict(today_raw) if isinstance(today_raw, dict) else None
    today_date = (
        extract_quote_session_date({"session_date": today_dict.get("date")}, market_tz=_US_TZ)
        if today_dict is not None
        else None
    )
    today_marked_partial = bool(
        today_dict is not None
        and (
            today_dict.get("is_partial_bar") is True
            or today_dict.get("isPartialBar") is True
            or (scoped_session is not None and today_date == scoped_session)
        )
    )
    active_partial = bool(basis is not None or is_partial_bar or today_marked_partial)
    if not active_partial:
        return ctx

    if today_marked_partial or is_partial_bar:
        ctx.pop("volume_change_ratio", None)

    if today_dict is not None and (today_marked_partial or (is_partial_bar and scoped_session is None)):
        today_dict.pop("volume_ratio", None)
        today_dict.pop("volumeRatio", None)
        if basis == "intraday_rvol_5d" and ratio_val is not None:
            today_dict["volume_ratio"] = ratio_val
            today_dict["volume_ratio_basis"] = "intraday_rvol_5d"
            if window_label:
                today_dict["volume_ratio_window"] = window_label
        else:
            today_dict["volume_ratio"] = None
            today_dict["volume_ratio_basis"] = basis or "intraday_unavailable"
            today_dict.pop("volume_ratio_window", None)
        ctx["today"] = today_dict

    if basis is not None and (today_marked_partial or today_dict is None):
        ctx["volume_ratio_basis"] = basis
        if basis == "intraday_rvol_5d" and window_label:
            ctx["volume_ratio_window"] = window_label
        else:
            ctx.pop("volume_ratio_window", None)
    return ctx


def clamp_db_analysis_context_to_cutoff(
    db: Any,
    code: str,
    context: Optional[Dict[str, Any]],
    *,
    max_closed_date: date,
    allow_session_date: Optional[date] = None,
    max_updated_at: Optional[datetime] = None,
    enforce_strict: bool = False,
) -> Optional[Dict[str, Any]]:
    """Ensure ``context`` does not expose an unclosed intraday bar or future DB bar past cutoff.

    Queries closed bars ``<= max_closed_date`` without an arbitrary 14-day window limit,
    and fails closed (returns ``None``) rather than leaking a known-unclosed or future row
    when no closed bar exists or the DB lookup fails.
    """
    if not isinstance(context, dict) or not context:
        return context

    today_obj = context.get("today")
    today_dict = today_obj if isinstance(today_obj, dict) else {}
    raw_ctx_date = today_dict.get("date") if today_dict.get("date") is not None else context.get("date")
    parsed_ctx_date_str = extract_quote_session_date({"session_date": raw_ctx_date})
    if parsed_ctx_date_str is None:
        return context
    try:
        ctx_date = date.fromisoformat(parsed_ctx_date_str)
    except ValueError:
        return context

    from src.core.candlestick_patterns import _is_explicitly_unclosed_row

    today_explicitly_unclosed = (
        _is_explicitly_unclosed_row(today_dict, tuple(today_dict.keys()))
        if today_dict
        else False
    )
    yesterday_obj = context.get("yesterday")
    yesterday_dict = yesterday_obj if isinstance(yesterday_obj, dict) else {}
    yesterday_explicitly_unclosed = (
        _is_explicitly_unclosed_row(yesterday_dict, tuple(yesterday_dict.keys()))
        if yesterday_dict
        else False
    )

    # StockDaily.to_dict() omits updated_at / is_partial_bar, so inspect underlying DB rows
    # via cached_daily_frame before trusting a same-day or post-close cached context row.
    if not (today_explicitly_unclosed or yesterday_explicitly_unclosed) and hasattr(db, "get_data_range"):
        try:
            from src.services.history_loader import cached_daily_frame

            probe_start = ctx_date
            yest_date_str = extract_quote_session_date({"session_date": yesterday_dict.get("date")})
            if yest_date_str is not None:
                try:
                    probe_start = min(probe_start, date.fromisoformat(yest_date_str))
                except ValueError:
                    pass
            probe_rows = db.get_data_range(code, probe_start, ctx_date)
            if isinstance(probe_rows, list) and probe_rows:
                probe_frame = cached_daily_frame(probe_rows)
                if not probe_frame.empty and "is_partial_bar" in probe_frame.columns:
                    partial_dates = {
                        str(d)[:10]
                        for d, is_part in zip(
                            probe_frame["date"].tolist(),
                            probe_frame["is_partial_bar"].fillna(False).astype(bool).tolist(),
                        )
                        if is_part
                    }
                    if ctx_date.isoformat() in partial_dates:
                        today_explicitly_unclosed = True
                    if yest_date_str is not None and yest_date_str in partial_dates:
                        yesterday_explicitly_unclosed = True
        except Exception:
            pass

    # Check if a same-day allowed session bar is valid and not from the future relative to max_updated_at.
    if allow_session_date is not None and ctx_date == allow_session_date and not yesterday_explicitly_unclosed:
        future_stamp = False
        if max_updated_at is not None and hasattr(db, "get_data_range"):
            try:
                same_day_rows = db.get_data_range(code, allow_session_date, allow_session_date)
                if isinstance(same_day_rows, list) and len(same_day_rows) == 1:
                    stamp = getattr(same_day_rows[0], "updated_at", None)
                    if not isinstance(stamp, datetime) or stamp.timestamp() > max_updated_at.timestamp():
                        future_stamp = True
            except Exception:
                future_stamp = True
        if not future_stamp:
            return context
    elif ctx_date <= max_closed_date and not today_explicitly_unclosed and not yesterday_explicitly_unclosed:
        return context

    if not enforce_strict:
        return context

    if not hasattr(db, "get_data_range"):
        return None

    try:
        from src.services.history_loader import cached_daily_frame

        candidate_rows = db.get_data_range(code, date(1970, 1, 1), max_closed_date)
        if not isinstance(candidate_rows, list) or not candidate_rows:
            return None
        ordered = sorted(
            [r for r in candidate_rows if getattr(r, "date", max_closed_date) <= max_closed_date],
            key=lambda r: getattr(r, "date", max_closed_date),
        )
        if not ordered:
            return None
        # Exclude any older cached partial bars flagged by cached_daily_frame.
        frame = cached_daily_frame(ordered)
        if not frame.empty and "is_partial_bar" in frame.columns:
            closed_mask = ~frame["is_partial_bar"].fillna(False).astype(bool)
            ordered = [row for row, keep in zip(ordered, closed_mask.tolist()) if keep]
        if not ordered:
            return None
        latest_bar = ordered[-1]
        prev_bar = ordered[-2] if len(ordered) > 1 else None
        latest_date = getattr(latest_bar, "date", max_closed_date)
        rebuilt: Dict[str, Any] = {
            "code": code,
            "date": latest_date.isoformat() if hasattr(latest_date, "isoformat") else str(latest_date),
            "today": latest_bar.to_dict() if hasattr(latest_bar, "to_dict") else dict(latest_bar),
        }
        if prev_bar is not None:
            rebuilt["yesterday"] = (
                prev_bar.to_dict() if hasattr(prev_bar, "to_dict") else dict(prev_bar)
            )
            prev_vol = rebuilt["yesterday"].get("volume")
            latest_vol = rebuilt["today"].get("volume")
            if (
                prev_vol is not None
                and latest_vol is not None
                and math.isfinite(float(prev_vol))
                and math.isfinite(float(latest_vol))
                and float(prev_vol) > 0
                and float(latest_vol) >= 0
            ):
                rebuilt["volume_change_ratio"] = round(float(latest_vol) / float(prev_vol), 2)
            prev_close = rebuilt["yesterday"].get("close")
            latest_close = rebuilt["today"].get("close")
            if (
                prev_close is not None
                and latest_close is not None
                and math.isfinite(float(prev_close))
                and math.isfinite(float(latest_close))
                and float(prev_close) > 0
            ):
                rebuilt["price_change_ratio"] = round(
                    (float(latest_close) - float(prev_close)) / float(prev_close) * 100, 2
                )
            if hasattr(db, "_analyze_ma_status"):
                rebuilt["ma_status"] = db._analyze_ma_status(latest_bar)
        if context.get("stock_name"):
            rebuilt["stock_name"] = context["stock_name"]
        return rebuilt
    except Exception:
        logger.debug("[%s] Closed-bar context clamp failed closed", code, exc_info=True)
        return None


@dataclass
class IntradayVolumeRatioResult:
    """Result of time-aligned intraday relative volume calculation."""

    ratio: Optional[float]
    basis: str  # "intraday_rvol_5d" | "intraday_unavailable"
    window_label: Optional[str] = None
    today_volume: Optional[float] = None
    baseline_avg_volume: Optional[float] = None
    prior_sessions_used: int = 0
    bars_used: int = 0
    session_date: Optional[str] = None
    cutoff_local: Optional[str] = None
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "ratio": self.ratio,
            "basis": self.basis,
            "window_label": self.window_label,
            "today_volume": self.today_volume,
            "baseline_avg_volume": self.baseline_avg_volume,
            "prior_sessions_used": self.prior_sessions_used,
            "bars_used": self.bars_used,
            "session_date": self.session_date,
            "cutoff_local": self.cutoff_local,
            "reason": self.reason,
        }
        return payload


def _unavailable(reason: str, *, session_date: Optional[date] = None) -> IntradayVolumeRatioResult:
    return IntradayVolumeRatioResult(
        ratio=None,
        basis="intraday_unavailable",
        session_date=session_date.isoformat() if session_date is not None else None,
        reason=reason,
    )


def _to_us_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=_US_TZ)
    return value.astimezone(_US_TZ)


def _parse_provider_cutoff(raw_cutoff: Any) -> Optional[datetime]:
    """Parse an optional provider feed cutoff timestamp into ``America/New_York`` time."""
    if raw_cutoff is None or isinstance(raw_cutoff, bool):
        return None
    if isinstance(raw_cutoff, (int, float)):
        if not math.isfinite(float(raw_cutoff)) or float(raw_cutoff) <= 0:
            return None
        return datetime.fromtimestamp(float(raw_cutoff), tz=timezone.utc).astimezone(_US_TZ)
    if isinstance(raw_cutoff, pd.Timestamp):
        if pd.isna(raw_cutoff):
            return None
        return _to_us_datetime(raw_cutoff.to_pydatetime())
    if isinstance(raw_cutoff, datetime):
        return _to_us_datetime(raw_cutoff)
    if isinstance(raw_cutoff, str) and raw_cutoff.strip():
        text = raw_cutoff.strip()
        iso_text = f"{text[:-1]}+00:00" if text.endswith("Z") else text
        try:
            parsed = datetime.fromisoformat(iso_text)
        except ValueError:
            return None
        return _to_us_datetime(parsed)
    return None


def _normalize_intraday_frame(intraday_df: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    """Return a US-ET-indexed DataFrame preserving bar timestamps and marking missing/zero volume NaN.

    Yahoo Finance's ``yfinance`` SDK fills missing minute ``Volume`` entries with ``0``
    whenever OHLC prices are present. Keeping observed timestamps in the index with
    ``NaN`` volume prevents both middle-bar and trailing-bar missing volumes from
    passing completeness checks or shrinking the elapsed window silently.
    """
    if intraday_df is None or not isinstance(intraday_df, pd.DataFrame) or intraday_df.empty:
        return None
    if not isinstance(intraday_df.index, pd.DatetimeIndex):
        return None

    vol_col = None
    for candidate in ("volume", "Volume"):
        if candidate in intraday_df.columns:
            vol_col = candidate
            break
    if vol_col is None:
        return None

    idx = intraday_df.index
    if idx.tz is None:
        idx = idx.tz_localize(_US_TZ)
    else:
        idx = idx.tz_convert(_US_TZ)

    volumes = pd.to_numeric(intraday_df[vol_col], errors="coerce")
    valid_volumes = volumes.map(
        lambda v: float(v) if (pd.notna(v) and math.isfinite(float(v)) and float(v) > 0.0) else float("nan")
    )
    cleaned = pd.DataFrame({"volume": valid_volumes.to_numpy(dtype=float)}, index=idx)
    if cleaned["volume"].dropna().empty:
        return None

    cleaned = cleaned.sort_index()
    cleaned = cleaned[~cleaned.index.duplicated(keep="last")]
    return cleaned


def compute_us_intraday_rvol(
    intraday_df: Optional[pd.DataFrame],
    *,
    market_now: datetime,
    provider_cutoff: Any = None,
    session_date: Optional[date] = None,
    session_open: Optional[datetime] = None,
    session_close: Optional[datetime] = None,
    session_window_resolver: Optional[SessionWindowResolver] = None,
    interval_minutes: int = 5,
    lookback_sessions: int = 5,
) -> IntradayVolumeRatioResult:
    """Compute US regular-session same-time-of-day relative volume (RVOL at Time).

    Bars are assumed to be labeled by bar start time (Yahoo Finance / standard
    intraday OHLCV convention). A bar starting at ``t`` is completed when
    ``t + interval_minutes <= clock_cutoff`` under the effective feed clock.
    When a delayed feed omits ``provider_cutoff`` and lags behind ``market_now``
    without emitting a subsequent bar, the trailing bar on ``target_date`` may
    still be accumulating and is excluded until confirmed complete.
    """
    if interval_minutes <= 0 or lookback_sessions <= 0:
        return _unavailable("invalid_parameters")

    now_et = _to_us_datetime(market_now)
    target_date = session_date or now_et.date()

    resolver: SessionWindowResolver = (
        session_window_resolver
        if session_window_resolver is not None
        else (lambda d: get_session_open_close("us", d))
    )

    if session_open is None or session_close is None:
        resolved_open, resolved_close = resolver(target_date)
        session_open = session_open or resolved_open
        session_close = session_close or resolved_close

    if session_open is None or session_close is None:
        return _unavailable("calendar_unavailable", session_date=target_date)

    open_et = _to_us_datetime(session_open)
    close_et = _to_us_datetime(session_close)
    if close_et <= open_et:
        return _unavailable("invalid_session_window", session_date=target_date)

    raw_cutoff = (
        provider_cutoff
        if provider_cutoff is not None
        else (getattr(intraday_df, "attrs", {}).get("provider_cutoff") if intraday_df is not None else None)
    )
    provider_cutoff_et = _parse_provider_cutoff(raw_cutoff)

    effective_now = min(now_et, close_et)
    if provider_cutoff_et is not None:
        effective_now = min(effective_now, provider_cutoff_et)
    elapsed_minutes = int((effective_now - open_et).total_seconds() // 60)
    clock_completed_minutes = (elapsed_minutes // interval_minutes) * interval_minutes
    if clock_completed_minutes < interval_minutes:
        return _unavailable("opening_window_incomplete", session_date=target_date)

    frame = _normalize_intraday_frame(intraday_df)
    if frame is None:
        return _unavailable("missing_intraday_data", session_date=target_date)

    bar_step = timedelta(minutes=interval_minutes)
    clock_cutoff = open_et + timedelta(minutes=clock_completed_minutes)
    session_bars = frame[(frame.index >= open_et) & (frame.index < close_et)]
    if session_bars.empty:
        return _unavailable("missing_today_intraday_bars", session_date=target_date)

    grid_session_bars = session_bars[((session_bars.index - open_et) % bar_step) == timedelta(0)]
    if grid_session_bars.empty:
        return _unavailable("misaligned_today_intraday_bars", session_date=target_date)

    latest_grid_bar_start = grid_session_bars.index.max().to_pydatetime()
    contiguous_grid_end = open_et
    for grid_ts in grid_session_bars.index:
        grid_dt = grid_ts.to_pydatetime()
        if grid_dt == contiguous_grid_end:
            contiguous_grid_end += bar_step
        elif grid_dt > contiguous_grid_end:
            break

    # Any grid bar arriving after a missing grid slot (e.g. 09:30, 09:35, 09:50 with
    # 09:40/09:45 missing) means today's minute series has a hole; fail closed rather
    # than letting a gapped bar confirm a partial trailing bar or shorten the window.
    if latest_grid_bar_start >= contiguous_grid_end:
        return _unavailable("incomplete_today_intraday_bars", session_date=target_date)

    # A grid slot [t, t + interval_minutes) during an active session is confirmed
    # complete only when its contiguous successor grid bar t + interval_minutes
    # has arrived (or an explicit provider cutoff proves regular-session close).
    session_closed_by_provider = (
        provider_cutoff_et is not None and provider_cutoff_et >= close_et
    )
    if not session_closed_by_provider:
        contiguous_confirmed_cutoff = contiguous_grid_end - bar_step
        if contiguous_confirmed_cutoff < clock_cutoff:
            clock_cutoff = min(clock_cutoff, contiguous_confirmed_cutoff)
            if int((clock_cutoff - open_et).total_seconds() // 60) < interval_minutes:
                return _unavailable("opening_window_incomplete", session_date=target_date)

    today_bars = frame[(frame.index >= open_et) & (frame.index <= clock_cutoff - bar_step)]
    if today_bars.empty:
        return _unavailable("missing_today_intraday_bars", session_date=target_date)

    last_bar_start = today_bars.index.max().to_pydatetime()
    effective_cutoff = min(last_bar_start + bar_step, clock_cutoff)
    effective_offset_minutes = int((effective_cutoff - open_et).total_seconds() // 60)
    if effective_offset_minutes < interval_minutes:
        return _unavailable("opening_window_incomplete", session_date=target_date)

    # Verify the entire grid, not just the last timestamp or the row count.
    # Missing/invalid bars cannot be treated as zero-volume intervals.
    if (effective_cutoff - open_et) % bar_step:
        return _unavailable("misaligned_today_intraday_bars", session_date=target_date)
    offsets = pd.timedelta_range(start=timedelta(0), end=effective_cutoff - open_et - bar_step, freq=bar_step)
    today_window_bars = frame[(frame.index >= open_et) & (frame.index < effective_cutoff)]
    if not today_window_bars.index.equals(open_et + offsets) or bool(today_window_bars["volume"].isna().any()):
        return _unavailable("incomplete_today_intraday_bars", session_date=target_date)

    today_cum_vol = float(today_window_bars["volume"].sum())
    if not math.isfinite(today_cum_vol) or today_cum_vol <= 0.0:
        return _unavailable("zero_today_intraday_volume", session_date=target_date)

    candidate_dates = sorted(
        {ts.date() for ts in frame.index if ts.date() < target_date},
        reverse=True,
    )
    prior_vols = []
    for prior_date in candidate_dates:
        if len(prior_vols) >= lookback_sessions:
            break
        hist_open, hist_close = resolver(prior_date)
        if hist_open is None or hist_close is None:
            continue
        hist_open_et = _to_us_datetime(hist_open)
        hist_close_et = _to_us_datetime(hist_close)
        if hist_close_et <= hist_open_et:
            continue
        hist_cutoff = hist_open_et + timedelta(minutes=effective_offset_minutes)
        # Skip prior early-close sessions that closed before the current elapsed window.
        if hist_cutoff > hist_close_et:
            continue
        prior_bars = frame[(frame.index >= hist_open_et) & (frame.index < hist_cutoff)]
        if not prior_bars.index.equals(hist_open_et + offsets) or bool(prior_bars["volume"].isna().any()):
            continue
        prior_vol = float(prior_bars["volume"].sum())
        if not math.isfinite(prior_vol) or prior_vol <= 0.0:
            continue
        prior_vols.append(prior_vol)

    if len(prior_vols) < lookback_sessions:
        return _unavailable("insufficient_historical_intraday_sessions", session_date=target_date)

    baseline_avg = sum(prior_vols) / len(prior_vols)
    if not math.isfinite(baseline_avg) or baseline_avg <= 0.0:
        return _unavailable("invalid_baseline_volume", session_date=target_date)

    ratio = today_cum_vol / baseline_avg
    if not math.isfinite(ratio) or ratio < 0.0:
        return _unavailable("invalid_ratio", session_date=target_date)

    window_label = f"{open_et.strftime('%H:%M')}-{effective_cutoff.strftime('%H:%M')} ET"
    return IntradayVolumeRatioResult(
        ratio=ratio,
        basis="intraday_rvol_5d",
        window_label=window_label,
        today_volume=today_cum_vol,
        baseline_avg_volume=baseline_avg,
        prior_sessions_used=len(prior_vols),
        bars_used=len(today_window_bars),
        session_date=target_date.isoformat(),
        cutoff_local=effective_cutoff.isoformat(),
        reason="ok",
    )
