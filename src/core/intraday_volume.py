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
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

from src.core.trading_calendar import MARKET_TIMEZONE, get_session_open_close

logger = logging.getLogger(__name__)

_US_TZ = ZoneInfo(MARKET_TIMEZONE["us"])

SessionWindowResolver = Callable[[date], Tuple[Optional[datetime], Optional[datetime]]]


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
                iso_text = f"{text[:-1]}+00:00" if text.endswith("Z") else text
                try:
                    dt = datetime.fromisoformat(iso_text)
                    if dt.tzinfo is not None and market_tz is not None:
                        dt = dt.astimezone(market_tz)
                    parsed_date = dt.date().isoformat()
                except ValueError:
                    parsed_date = None
        if parsed_date is not None:
            return parsed_date
    return None


def aligned_quote_fields(
    context: Dict[str, Any],
    quote: Any = None,
    *,
    market_tz: Any = None,
) -> Dict[str, Any]:
    """Override a provider's full-day ratio only for a scoped partial session matching the quote date."""
    basis = context.get("basis")
    if basis not in ("intraday_rvol_5d", "intraday_unavailable"):
        return {}
    tz = market_tz if market_tz is not None else _US_TZ
    quote_session_date = extract_quote_session_date(quote, market_tz=tz)
    if quote_session_date is not None:
        expected_session_date = extract_quote_session_date(
            {"session_date": context.get("session_date")},
            market_tz=tz,
        )
        if expected_session_date is None:
            from src.core.trading_calendar import get_market_now

            expected_session_date = get_market_now("us").date().isoformat()
        if quote_session_date != expected_session_date:
            return {}
    ratio = context.get("ratio") if basis == "intraday_rvol_5d" else None
    return {
        "volume_ratio": round(ratio, 2) if ratio is not None else None,
        "volume_ratio_basis": basis,
        "volume_ratio_window": context.get("window_label"),
    }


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

    latest_session_bar_start = session_bars.index.max().to_pydatetime()
    # A trailing bar is confirmed complete only if a newer bar at/after
    # clock_cutoff already arrived in the bar stream, or the effective cutoff
    # lands on an exact bar boundary matching that slot's end. This also
    # protects delayed 5m bar feeds when quote-level metadata carries a live
    # regularMarketTime ahead of the delayed bar array.
    exact_boundary_match = (
        effective_now == clock_cutoff
        and latest_session_bar_start == clock_cutoff - bar_step
    )
    if latest_session_bar_start < clock_cutoff and not exact_boundary_match:
        clock_cutoff = min(clock_cutoff, latest_session_bar_start)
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
