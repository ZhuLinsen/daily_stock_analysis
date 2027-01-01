# -*- coding: utf-8 -*-
"""
Analysis tools — wraps StockTrendAnalyzer as an agent-callable tool.

Tools:
- analyze_trend: comprehensive technical trend analysis
"""

from datetime import date
from decimal import Decimal, DecimalException
import logging
import math
from typing import Optional

from src.agent.data_evidence import record_data_artifact
from src.agent.tools.registry import ToolParameter, ToolDefinition, ToolPolicy
from src.core.candlestick_patterns import (
    _is_explicitly_unclosed_row,
    detect_candlestick_patterns,
    to_agent_patterns,
)

logger = logging.getLogger(__name__)

_ANALYSIS_READ_POLICY = ToolPolicy.declared(
    read_only=True,
    side_effects=["network_read", "db_read"],
    permissions=["market_data:read"],
    scope_dimensions=["stock"],
    supported_asset_types=("stock", "index"),
)


def _date_sort_key(series):
    """Normalize mixed Timestamp/date/str series to exchange-local naive Timestamps for sorting."""
    from src.core.intraday_volume import normalize_daily_bar_dates

    return normalize_daily_bar_dates(series)


def _concat_aligned_partial_bar(df, partial: dict):
    """Append ``partial`` onto ``df`` while keeping ``date`` column dtype homogeneous."""
    import pandas as pd
    from src.core.intraday_volume import concat_aligned_daily_frames

    return concat_aligned_daily_frames(df, pd.DataFrame([partial]))


def _extract_latest_bar_date(df) -> Optional[date]:
    """Return the latest valid exchange-local calendar date present in `df['date']`, or None."""
    from src.core.intraday_volume import extract_latest_daily_bar_date

    return extract_latest_daily_bar_date(df)


def _drop_invalid_date_rows(df):
    """Drop rows with missing/NaT dates while preserving DataFrame attrs."""
    if df is None or getattr(df, "empty", True) or "date" not in df.columns:
        return df
    norm_dates = _date_sort_key(df["date"])
    if bool(norm_dates.notna().all()):
        return df
    cleaned = df.loc[norm_dates.notna()].reset_index(drop=True)
    cleaned.attrs.update(df.attrs)
    return cleaned


def _strip_explicitly_unclosed_rows(df):
    """Drop rows with invalid/NaT dates or explicitly flagged as unclosed/partial while preserving DataFrame attrs."""
    work = _drop_invalid_date_rows(df)
    if work is None or getattr(work, "empty", True):
        return work
    unclosed_cols = ("is_partial", "is_partial_bar", "is_estimated", "is_synthetic", "realtime_augmented")
    if not any(col in work.columns for col in unclosed_cols):
        return work
    keep = [not _is_explicitly_unclosed_row(row, work.columns) for row in work.to_dict(orient="records")]
    if all(keep):
        return work
    filtered = work.loc[keep].reset_index(drop=True)
    filtered.attrs.update(df.attrs)
    return filtered


def _resolve_unclosed_cutoff_date(stock_code: str) -> Optional[date]:
    """Return max proven-closed date when the stock's current trading session is unclosed, else ``None``."""
    from datetime import timedelta
    from src.agent.tools.execution import get_tool_analysis_target
    from src.core.intraday_volume import resolve_agent_tool_market
    from src.core.trading_calendar import (
        build_market_phase_context,
        get_market_now,
        is_session_daily_bar_unclosed,
        resolve_pattern_closed_through,
    )
    from src.services.history_loader import get_frozen_target_date

    target = get_tool_analysis_target(stock_code)
    market = resolve_agent_tool_market(stock_code, analysis_target=target)
    if not market:
        return None
    mkt_now = get_market_now(market)
    if not is_session_daily_bar_unclosed(market, market_now=mkt_now):
        return None
    max_closed = mkt_now.date() - timedelta(days=1)
    cal_cutoff = resolve_pattern_closed_through(
        build_market_phase_context(market=market, current_time=mkt_now),
        frozen_target=get_frozen_target_date(),
    )
    if cal_cutoff is not None and cal_cutoff < max_closed:
        max_closed = cal_cutoff
    return max_closed


def _strip_unaligned_unclosed_bars(stock_code: str, df):
    """Strip explicitly flagged partial bars AND live network bars from an active unclosed session."""
    clean_df = _strip_explicitly_unclosed_rows(df)
    if clean_df is None or getattr(clean_df, "empty", True) or "date" not in clean_df.columns:
        return clean_df
    max_closed = _resolve_unclosed_cutoff_date(stock_code)
    if max_closed is None:
        return clean_df
    norm_dates = _date_sort_key(clean_df["date"])
    keep_mask = norm_dates.isna() | (norm_dates.dt.date <= max_closed)
    if bool(keep_mask.all()):
        return clean_df
    filtered = clean_df.loc[keep_mask].reset_index(drop=True)
    filtered.attrs.update(clean_df.attrs)
    return filtered


def _with_scoped_intraday_volume(stock_code: str, df):
    """Reuse the active session only on its matching history; strip unaligned partial bars otherwise."""
    from src.services.history_loader import agent_intraday_volume_context

    df = _drop_invalid_date_rows(df)
    scoped_ctx = agent_intraday_volume_context(stock_code)
    if scoped_ctx is None:
        return _strip_unaligned_unclosed_bars(stock_code, df), None
    latest_bar_date = _extract_latest_bar_date(df)
    scoped_session_raw = scoped_ctx.get("session_date")
    scoped_session_date = None
    if isinstance(scoped_session_raw, str) and len(scoped_session_raw) >= 10:
        try:
            scoped_session_date = date.fromisoformat(scoped_session_raw[:10])
        except ValueError:
            scoped_session_date = None
    if scoped_session_date is None or latest_bar_date is None:
        return _strip_unaligned_unclosed_bars(stock_code, df), None
    if latest_bar_date == scoped_session_date:
        return df, scoped_ctx
    clean_df = _strip_unaligned_unclosed_bars(stock_code, df)
    clean_latest_date = _extract_latest_bar_date(clean_df)
    partial = scoped_ctx.get("partial_bar")
    if (
        clean_latest_date is not None
        and clean_latest_date < scoped_session_date
        and clean_latest_date.isoformat() == scoped_ctx.get("previous_date")
        and isinstance(partial, dict)
        and str(partial.get("date"))[:10] == scoped_session_date.isoformat()
    ):
        augmented = _concat_aligned_partial_bar(clean_df, partial)
        augmented.attrs = dict(getattr(clean_df, "attrs", {}))
        return augmented, scoped_ctx
    return clean_df, None


def _fetch_trend_data(stock_code: str):
    """Fetch historical OHLCV (DataFrame) for trend analysis. DB first, then DataFetcher fallback."""
    from src.services.history_loader import load_history_df

    df, source = load_history_df(stock_code, days=60)
    if df is not None:
        df.attrs["_history_source"] = source
    return df


def _handle_analyze_trend(stock_code: str) -> dict:
    """Run technical trend analysis on a stock."""
    from src.services.history_loader import get_frozen_target_date
    from src.stock_analyzer import StockTrendAnalyzer

    if not (stock_code and str(stock_code).strip()):
        return {"error": "stock_code is required"}

    df = _fetch_trend_data(stock_code)
    if df is None or df.empty:
        return {"error": f"No historical data available for trend analysis on {stock_code}"}

    df, scoped_intraday_ctx = _with_scoped_intraday_volume(stock_code, df)
    if len(df) < 20:
        return {"error": f"Insufficient data for trend analysis on {stock_code} (need >= 20 days)"}

    if scoped_intraday_ctx is not None and "intraday_volume_context" not in df.attrs:
        df = df.copy()
        df.attrs["intraday_volume_context"] = scoped_intraday_ctx

    analyzer = StockTrendAnalyzer()
    try:
        result = analyzer.analyze(df, stock_code)
    except Exception:
        logger.warning("analyze_trend(%s): Trend analysis failed", stock_code, exc_info=True)
        return {"error": f"Trend analysis failed for {stock_code}"}

    source = getattr(df, "attrs", {}).get("_history_source")
    latest_bar_date = _extract_latest_bar_date(df)
    unclosed_cutoff = _resolve_unclosed_cutoff_date(stock_code) if scoped_intraday_ctx is None else None
    effective_target = get_frozen_target_date() or unclosed_cutoff or date.today()
    is_stale = (source == "db_cache_stale") or (
        latest_bar_date is not None
        and source in ("db_cache", "db_cache_stale")
        and latest_bar_date < effective_target
    )

    payload = {
        "code": result.code,
        "trend_status": result.trend_status.value,
        "ma_alignment": result.ma_alignment,
        "trend_strength": result.trend_strength,
        "ma5": result.ma5,
        "ma10": result.ma10,
        "ma20": result.ma20,
        "ma60": result.ma60,
        "current_price": result.current_price,
        "bias_ma5": round(result.bias_ma5, 2),
        "bias_ma10": round(result.bias_ma10, 2),
        "bias_ma20": round(result.bias_ma20, 2),
        "volume_status": result.volume_status.value,
        "volume_ratio_5d": round(result.volume_ratio_5d, 2) if result.volume_ratio_5d is not None else None,
        "volume_trend": result.volume_trend,
        **(
            {"volume_ratio_basis": result.volume_ratio_basis}
            if getattr(result, "volume_ratio_basis", "daily_5d") != "daily_5d"
            else {}
        ),
        **(
            {"volume_ratio_window": result.volume_ratio_window}
            if getattr(result, "volume_ratio_window", None)
            else {}
        ),
        **(
            {"volume_ratio_session_date": result.volume_ratio_session_date}
            if getattr(result, "volume_ratio_session_date", None)
            else {}
        ),
        "support_ma5": result.support_ma5,
        "support_ma10": result.support_ma10,
        "resistance_levels": result.resistance_levels,
        "support_levels": result.support_levels,
        "macd_dif": round(result.macd_dif, 4),
        "macd_dea": round(result.macd_dea, 4),
        "macd_bar": round(result.macd_bar, 4),
        "macd_status": result.macd_status.value,
        "macd_signal": result.macd_signal,
        "rsi_6": round(result.rsi_6, 2),
        "rsi_12": round(result.rsi_12, 2),
        "rsi_24": round(result.rsi_24, 2),
        "rsi_status": result.rsi_status.value,
        "rsi_signal": result.rsi_signal,
        "buy_signal": result.buy_signal.value,
        "signal_score": result.signal_score,
        "signal_reasons": result.signal_reasons,
        "risk_factors": result.risk_factors,
        "data_date": latest_bar_date.isoformat() if latest_bar_date else None,
        "source": source,
        "is_stale": bool(is_stale),
    }
    if is_stale:
        date_text = latest_bar_date.isoformat() if latest_bar_date else "unknown"
        payload["stale_warning"] = (
            f"Provider fallback unavailable; computed from cached bars as of {date_text} "
            f"(target date {effective_target.isoformat()})"
        )
    if not is_stale:
        record_data_artifact("trend_result", result, stock_code=stock_code)
    return payload


analyze_trend_tool = ToolDefinition(
    name="analyze_trend",
    description="Run comprehensive technical trend analysis on a stock. "
                "Fetches historical data from database or data source. "
                "Returns MA alignment, bias rates, MACD status, RSI levels, "
                "volume analysis, support/resistance levels, and a buy/sell signal "
                "with a score (0-100).",
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="Stock code to analyze, e.g., '600519'",
        ),
    ],
    handler=_handle_analyze_trend,
    category="analysis",
    policy=_ANALYSIS_READ_POLICY,
)


# ============================================================
# calculate_ma — flexible moving average calculator
# ============================================================

def _handle_calculate_ma(stock_code: str, periods: Optional[str] = None, days: Optional[int] = None) -> dict:
    """Calculate moving averages for arbitrary periods from historical K-line data."""
    import pandas as pd
    from data_provider.base import restore_close_gaps
    from src.services.history_loader import get_frozen_target_date, load_history_df

    # Parse requested periods (default: 5,10,20,30,60,120,250)
    default_periods = [5, 10, 20, 30, 60, 120, 250]
    if periods:
        try:
            requested = [int(p.strip()) for p in periods.split(",") if p.strip().isdigit() and int(p.strip()) > 0]
            period_list = sorted(set(requested)) if requested else default_periods
        except Exception:
            period_list = default_periods
    else:
        period_list = default_periods

    longest = max(period_list)
    lookback = max(120, longest) if days is None else days
    if not isinstance(lookback, int) or isinstance(lookback, bool) or lookback < 1:
        return {"error": "days must be a positive integer"}
    df, source = load_history_df(
        stock_code, days=lookback, min_records=min(lookback, longest), contiguous=True,
    )
    if df is None or df.empty:
        return {"error": f"No historical data for {stock_code}"}
    target = get_frozen_target_date() or date.today()
    df = restore_close_gaps(df, target).tail(lookback)
    latest = _extract_latest_bar_date(df)
    close = pd.to_numeric(df["close"], errors="coerce")
    close = close.where(close.gt(0))
    if pd.isna(close.iloc[-1]) or not math.isfinite(close.iloc[-1]):
        return {"error": f"No valid latest close for {stock_code}"}
    current_price = float(close.iloc[-1])
    result: dict = {
        "code": stock_code,
        "source": source,
        "current_price": round(current_price, 2),
        "data_date": latest.isoformat() if latest else None,
        "is_stale": bool(latest and latest < target),
        "data_points": len(df),
        "ma": {},
    }

    for period in period_list:
        if len(close) < period:
            result["ma"][f"ma{period}"] = None
            continue
        ma_val = float(close.rolling(window=period).mean().iloc[-1])
        if not math.isfinite(ma_val):
            result["ma"][f"ma{period}"] = None
            continue
        bias = round((current_price - ma_val) / ma_val * 100, 2) if ma_val else None
        result["ma"][f"ma{period}"] = {
            "value": round(ma_val, 2),
            "bias_pct": bias if bias is not None and math.isfinite(bias) else None,
            "price_above": current_price > ma_val,
        }

    # Summary: how many MAs is the price above?
    ma_values = [v for v in result["ma"].values() if v is not None]
    above_count = sum(1 for v in ma_values if v["price_above"])
    result["above_ma_count"] = above_count
    result["total_ma_count"] = len(ma_values)
    result["ma_alignment"] = (
        "数据不足" if not ma_values
        else "多头排列" if above_count == len(ma_values)
        else "空头排列" if above_count == 0
        else f"混合({above_count}/{len(ma_values)}条均线上方)"
    )
    return result


calculate_ma_tool = ToolDefinition(
    name="calculate_ma",
    description="Calculate moving averages (MA5/10/20/30/60/120/250 or custom periods) "
                "for a stock. Returns each MA value, price bias %, and whether price "
                "is above each MA. Also returns overall MA alignment (多头/空头/混合).",
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="Stock code, e.g., '600519'",
        ),
        ToolParameter(
            name="periods",
            type="string",
            description="Comma-separated MA periods to calculate (default: '5,10,20,30,60,120,250'). "
                        "E.g., '5,10,20,60'",
            required=False,
            default="5,10,20,30,60,120,250",
        ),
        ToolParameter(
            name="days",
            type="integer",
            description="Trading days to request. If omitted, use the longest MA period "
                        "with a minimum of 120 days (250 for the default periods).",
            required=False,
        ),
    ],
    handler=_handle_calculate_ma,
    category="analysis",
    policy=_ANALYSIS_READ_POLICY,
)


# ============================================================
# get_volume_analysis — volume-price relationship analysis
# ============================================================

def _handle_get_volume_analysis(stock_code: str, days: int = 30) -> dict:
    """Analyse volume-price patterns over recent trading days."""
    import pandas as pd
    from data_provider.base import effective_volume_series
    from src.services.history_loader import load_history_df

    df, source = load_history_df(stock_code, days=max(days + 20, 60))

    if df is None or df.empty:
        return {"error": f"No historical data for {stock_code}"}

    df, scoped_intraday_ctx = _with_scoped_intraday_volume(stock_code, df)
    df = _drop_invalid_date_rows(df)
    attrs_backup = dict(getattr(df, "attrs", {}))
    if "date" in df.columns:
        df = df.sort_values("date", key=_date_sort_key).reset_index(drop=True)
        df.attrs = dict(attrs_backup)
    # Select the requested number of completed sessions before computing baselines;
    # exclude both today's active partial session and any older pre-close cached rows.
    base_df = df.iloc[:-1] if scoped_intraday_ctx is not None else df
    keep_completed = [
        not _is_explicitly_unclosed_row(row, base_df.columns)
        for row in base_df.to_dict(orient="records")
    ]
    completed_pool = base_df if all(keep_completed) else base_df.loc[keep_completed]
    completed_df = completed_pool.tail(days).copy()
    completed_df.attrs = dict(attrs_backup)
    if len(completed_df) < 5:
        return {"error": f"Insufficient data for volume analysis (got {len(completed_df)} days, need >= 5)"}

    close = completed_df["close"]
    volume = effective_volume_series(completed_df)

    def _complete_window_mean(series) -> Optional[float]:
        if len(series) == 0 or bool(series.isna().any()):
            return None
        mean_val = float(series.mean())
        return mean_val if math.isfinite(mean_val) else None

    # Average volumes (exclude incomplete US intraday bar and stale partial bars from completed-day baselines).
    # Known missing volume in a window makes that window's average unavailable (no substitute older day).
    # Short-window (< 20 completed sessions) keeps the existing avg_vol_10 fallback when volumes are valid.
    avg_vol_5 = _complete_window_mean(volume.tail(5))
    avg_vol_10 = _complete_window_mean(volume.tail(10))
    if len(completed_df) >= 20:
        avg_vol_20 = _complete_window_mean(volume.tail(20))
    else:
        avg_vol_20 = None if bool(volume.isna().any()) else avg_vol_10

    full_volume = effective_volume_series(df) if scoped_intraday_ctx is not None else volume
    raw_latest_vol = full_volume.iloc[-1] if len(full_volume) > 0 else float("nan")
    latest_vol: Optional[float] = (
        float(raw_latest_vol)
        if pd.notna(raw_latest_vol) and math.isfinite(float(raw_latest_vol))
        else None
    )

    volume_ratio_basis: Optional[str] = None
    volume_ratio_window: Optional[str] = None
    volume_ratio_session_date: Optional[str] = None
    if scoped_intraday_ctx is not None:
        raw_sd = scoped_intraday_ctx.get("session_date")
        if isinstance(raw_sd, str) and len(raw_sd.strip()) >= 10:
            volume_ratio_session_date = raw_sd.strip()[:10]
        elif isinstance(raw_sd, date):
            volume_ratio_session_date = raw_sd.isoformat()[:10]
        basis = scoped_intraday_ctx.get("basis")
        if basis == "intraday_rvol_5d":
            raw_ratio = scoped_intraday_ctx.get("ratio")
            try:
                parsed_ratio = float(raw_ratio)
            except (TypeError, ValueError):
                parsed_ratio = float("nan")
            if math.isfinite(parsed_ratio) and parsed_ratio >= 0.0:
                vol_ratio_5d = round(parsed_ratio, 2)
                volume_ratio_basis = "intraday_rvol_5d"
                raw_window = scoped_intraday_ctx.get("window_label")
                if isinstance(raw_window, str) and raw_window.strip():
                    volume_ratio_window = raw_window.strip()
            else:
                vol_ratio_5d = None
                volume_ratio_basis = "intraday_unavailable"
        else:
            vol_ratio_5d = None
            volume_ratio_basis = "intraday_unavailable"
        vol_ratio_20d = None
    else:
        vol_ratio_5d = (
            round(latest_vol / avg_vol_5, 2)
            if (latest_vol is not None and avg_vol_5 is not None and avg_vol_5 > 0)
            else None
        )
        vol_ratio_20d = (
            round(latest_vol / avg_vol_20, 2)
            if (latest_vol is not None and avg_vol_20 is not None and avg_vol_20 > 0)
            else None
        )

    # Price direction for each day
    price_change = close.diff()

    # Volume-price correlation (last N days, using effective volumes so missing days aren't zero-filled)
    try:
        pairs = pd.DataFrame({
            "volume": volume,
            "close": pd.to_numeric(close, errors="coerce"),
        }).replace([math.inf, -math.inf], float("nan")).dropna()
        vp_corr = None
        # Floating-point centering can give a constant decimal series nonzero variance.
        if pairs["volume"].nunique() > 1 and pairs["close"].nunique() > 1:
            corr = float(pairs["volume"].corr(pairs["close"]))
            vp_corr = round(corr, 3) if math.isfinite(corr) else None
    except Exception:
        vp_corr = None

    # Detect shrinking volume on up days (bearish divergence) vs expanding on up days (healthy)
    up_vols = volume[price_change > 0].dropna()
    down_vols = volume[price_change < 0].dropna()
    both_directions = not up_vols.empty and not down_vols.empty
    avg_up_vol = float(up_vols.mean()) if not up_vols.empty else 0.0
    avg_down_vol = float(down_vols.mean()) if not down_vols.empty else 0.0

    # Volume trend: compare last 5 days vs prior 5 days (requires complete non-missing 5d windows)
    if len(volume) >= 10:
        recent_5_avg = _complete_window_mean(volume.tail(5))
        prior_5_avg = _complete_window_mean(volume.iloc[-10:-5])
        if recent_5_avg is None or prior_5_avg is None:
            vol_trend_pct = None
            vol_trend = "数据不足"
        else:
            vol_trend_pct = round((recent_5_avg - prior_5_avg) / prior_5_avg * 100, 1) if prior_5_avg > 0 else 0
            vol_trend = "放量" if vol_trend_pct > 20 else "缩量" if vol_trend_pct < -20 else "量能平稳"
    else:
        vol_trend_pct = 0
        vol_trend = "数据不足"

    # High-volume days (> 2x 20d avg); unavailable when 20d average is unavailable
    if avg_vol_20 is None:
        high_vol_days = None
    elif avg_vol_20 > 0:
        high_vol_days = int((volume > avg_vol_20 * 2).sum())
    else:
        high_vol_days = 0

    # Volume-price pattern interpretation
    pattern = "未知"
    if both_directions and avg_up_vol > avg_down_vol * 1.3:
        pattern = "量价配合良好（上涨放量、下跌缩量）"
    elif both_directions and avg_down_vol > avg_up_vol * 1.3:
        pattern = "量价背离（下跌放量、上涨缩量，偏空）"
    elif vol_ratio_5d is not None and vol_ratio_5d > 1.5:
        pattern = "近期明显放量"
    elif vol_ratio_5d is not None and vol_ratio_5d < 0.6:
        pattern = "近期明显缩量"
    else:
        pattern = "量价关系中性"

    return {
        "code": stock_code,
        "source": source,
        "period_days": len(completed_df),
        "latest_volume": latest_vol,
        "avg_volume_5d": round(avg_vol_5, 0) if avg_vol_5 is not None else None,
        "avg_volume_20d": round(avg_vol_20, 0) if avg_vol_20 is not None else None,
        "volume_ratio_vs_5d": vol_ratio_5d,
        "volume_ratio_vs_20d": vol_ratio_20d,
        **(
            {"volume_ratio_basis": volume_ratio_basis}
            if volume_ratio_basis
            else {}
        ),
        **(
            {"volume_ratio_window": volume_ratio_window}
            if volume_ratio_window
            else {}
        ),
        **(
            {"volume_ratio_session_date": volume_ratio_session_date}
            if volume_ratio_session_date
            else {}
        ),
        "avg_up_day_volume": round(avg_up_vol, 0),
        "avg_down_day_volume": round(avg_down_vol, 0),
        "volume_trend": vol_trend,
        "volume_trend_pct": vol_trend_pct,
        "high_volume_days": high_vol_days,
        "volume_price_corr": vp_corr,
        "pattern": pattern,
    }


get_volume_analysis_tool = ToolDefinition(
    name="get_volume_analysis",
    description="Analyse volume-price relationship for a stock. Returns volume ratios, "
                "average volume on up vs down days, volume trend (expanding/shrinking), "
                "and pattern interpretation (量价配合/背离). Useful for confirming trend "
                "strength and detecting distribution or accumulation phases.",
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="Stock code, e.g., '600519'",
        ),
        ToolParameter(
            name="days",
            type="integer",
            description="Number of recent trading days to analyse (default: 30)",
            required=False,
            default=30,
        ),
    ],
    handler=_handle_get_volume_analysis,
    category="analysis",
    policy=_ANALYSIS_READ_POLICY,
)


# ============================================================
# analyze_pattern — candlestick / chart pattern recognition
# ============================================================

def _handle_analyze_pattern(stock_code: str, days: int = 60) -> dict:
    """Detect common candlestick and chart patterns in recent price history."""
    from src.services.history_loader import agent_volume_unverified, load_history_df

    df, source = load_history_df(stock_code, days=max(days, 120))

    if df is None or df.empty:
        return {"error": f"No historical data for {stock_code}"}

    from src.services.history_loader import closed_agent_bars
    df = closed_agent_bars(stock_code, df)
    attrs_backup = dict(getattr(df, "attrs", {}))
    history = df  # full loaded history: pre-trend before a candle may precede the scan window
    df = df.tail(days).copy().reset_index(drop=True)
    df.attrs = dict(attrs_backup)
    if len(df) < 10:
        return {"error": f"Insufficient data for pattern analysis (got {len(df)} days, need >= 10)"}

    h = df["high"].values
    l = df["low"].values   # noqa: E741
    c = df["close"].values

    n = len(c)
    expected_sessions = None
    if "date" in history.columns:
        try:
            from data_provider.base import normalize_stock_code
            from src.core.candlestick_patterns import _coerce_bar_date
            from src.core.trading_calendar import (
                get_exchange_sessions_in_range,
                get_market_for_stock,
            )

            parsed_dates = [
                d
                for d in (_coerce_bar_date(v) for v in history["date"].tolist())
                if d is not None
            ]
            if parsed_dates and len(parsed_dates) == len(history):
                mkt = get_market_for_stock(normalize_stock_code(stock_code))
                if not mkt and str(stock_code or "").strip().lower().startswith(("sh", "sz", "csi")):
                    mkt = "cn"
                sessions = (
                    get_exchange_sessions_in_range(mkt, min(parsed_dates), max(parsed_dates))
                    if mkt
                    else None
                )
                # Only align to the exchange grid when the input actually consists of
                # real exchange sessions (preserving synthetic calendar-day fixtures).
                if sessions and set(parsed_dates).issubset(set(sessions)):
                    expected_sessions = sessions
        except Exception:
            expected_sessions = None
    hits = detect_candlestick_patterns(
        history,
        days=days,
        expected_sessions=expected_sessions,
    )
    patterns_detected = to_agent_patterns(hits)

    def has_breakout_volume():
        """Require a complete five-day baseline and a valid volume for the breakout day."""
        if "volume" not in df:
            return False
        try:
            if (
                df.attrs.get("volume_unverified")
                or df.attrs.get("volume_unavailable")
                or agent_volume_unverified(stock_code)
            ):
                return False
            from data_provider.base import extract_volume_missing_dates, normalize_iso_date_str

            tail_6 = df.tail(6)
            if len(tail_6) < 6:
                return False
            missing_dates = extract_volume_missing_dates(df)
            if missing_dates and "date" in tail_6.columns:
                if any(
                    (d := normalize_iso_date_str(v)) is not None and d in missing_dates
                    for v in tail_6["date"].tolist()
                ):
                    return False
            # Decimal strings reject boolean flags and preserve equality at the 1.5x boundary.
            volumes = [Decimal(str(value)) for value in tail_6["volume"]]
            if not all(v.is_finite() and v >= 0 for v in volumes):
                return False
            avg_5d = sum(volumes[:-1]) / 5
            return avg_5d > 0 and volumes[-1] > avg_5d * Decimal("1.5")
        except (DecimalException, TypeError, ValueError):
            return False

    # Upward breakout: closes above 20d high (excluding last day itself)
    if n >= 21:
        high_20d = max(h[n - 21:n - 1])
        if c[-1] > high_20d and has_breakout_volume():
            patterns_detected.append({
                "pattern": "放量突破20日高点", "type": "bullish_breakout",
                "day_offset": 0, "strength": "强", "desc": "收盘突破近20日最高，量能配合"
            })

    # Price in consolidation box (box oscillation)
    if n >= 10:
        recent_high = max(h[n - 10:])
        recent_low = min(l[n - 10:])
        box_range_pct = (recent_high - recent_low) / recent_low * 100 if recent_low > 0 else 0
        if box_range_pct < 8:
            patterns_detected.append({
                "pattern": "箱体震荡", "type": "consolidation",
                "day_offset": 0, "strength": "中",
                "desc": f"近10日波幅 {box_range_pct:.1f}%，价格在区间内震荡"
            })

    # Deduplicate by pattern name, keep most recent
    seen = set()
    unique_patterns = []
    for p in reversed(patterns_detected):
        if p["pattern"] not in seen:
            seen.add(p["pattern"])
            unique_patterns.append(p)
    unique_patterns = list(reversed(unique_patterns))

    return {
        "code": stock_code,
        "source": source,
        "period_days": len(df),
        "current_price": round(float(c[-1]), 2),
        "patterns_count": len(unique_patterns),
        "patterns": unique_patterns,
        "summary": (
            "未发现明显形态" if not unique_patterns
            else "、".join(p["pattern"] for p in unique_patterns)
        ),
    }


analyze_pattern_tool = ToolDefinition(
    name="analyze_pattern",
    description="Detect candlestick and chart patterns in recent price history. "
                "Identifies: Doji, Hammer, Shooting Star, Morning/Evening Star, Engulfing, "
                "Double Bottom, upward breakout, box oscillation, and more. "
                "Returns pattern list with type (bullish/bearish/reversal) and strength.",
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="Stock code, e.g., '600519'",
        ),
        ToolParameter(
            name="days",
            type="integer",
            description="Number of recent trading days to scan (default: 60)",
            required=False,
            default=60,
        ),
    ],
    handler=_handle_analyze_pattern,
    category="analysis",
    policy=_ANALYSIS_READ_POLICY,
)


def _handle_calculate_quant_factors(stock_code: str, days: int = 120) -> dict:
    """Compute quantitative multi-factor indicators (BOLL, Donchian, ATR, KDJ, ADX, OBV/VWAP/MFI, Momentum)."""
    import pandas as pd

    from src.quant_factors import compute_quant_factors
    from src.services.history_loader import get_frozen_target_date, load_history_df

    if not (stock_code and str(stock_code).strip()):
        return {"error": "stock_code is required"}

    try:
        lookback = max(30, min(int(days), 365))
    except (TypeError, ValueError):
        lookback = 120

    df, source = load_history_df(stock_code, days=lookback, min_records=min(lookback, 61))
    if df is None or df.empty:
        return {"error": f"No historical data available for quant factor analysis on {stock_code}"}

    frozen = get_frozen_target_date()
    if "date" in df.columns:
        if frozen is not None:
            parsed_dates = _date_sort_key(df["date"]).dt.date
            df = df[parsed_dates.isna() | (parsed_dates <= frozen)].copy()
        df = df.sort_values("date", key=_date_sort_key).reset_index(drop=True)

    if len(df) > lookback:
        df = df.tail(lookback).reset_index(drop=True)

    if len(df) < 20:
        return {"error": f"Insufficient data for quant factor analysis on {stock_code} (need >= 20 days)"}

    try:
        result = compute_quant_factors(df, stock_code)
    except Exception:
        logger.warning("calculate_quant_factors(%s): Quant factor calculation failed", stock_code, exc_info=True)
        return {"error": f"Quant factor calculation failed for {stock_code}"}

    payload = result.to_dict()
    if not payload.get("sufficient_data"):
        return {"error": f"Insufficient valid OHLCV bars for quant factor analysis on {stock_code}"}

    prices = pd.to_numeric(df["close"], errors="coerce")
    latest_bar_date = _extract_latest_bar_date(df.loc[(prices > 0) & (prices < float("inf"))])
    effective_target = frozen or date.today()
    is_stale = (source == "db_cache_stale") or (
        latest_bar_date is not None
        and latest_bar_date < effective_target
    )
    payload["data_date"] = latest_bar_date.isoformat() if latest_bar_date else None
    payload["source"] = source
    payload["is_stale"] = bool(is_stale)
    if is_stale:
        date_text = latest_bar_date.isoformat() if latest_bar_date else "unknown"
        payload["stale_warning"] = (
            f"Computed from {source} bars as of {date_text} "
            f"(target date {effective_target.isoformat()})"
        )
    return payload


calculate_quant_factors_tool = ToolDefinition(
    name="calculate_quant_factors",
    description="Calculate institutional quantitative multi-factor indicators over daily history. "
                "Returns Bollinger Bands (20,2) & squeeze status, Donchian channels (20/10d breakout), "
                "ATR(14) & 2xATR stop-loss, HV20 annualized volatility, VCP contraction ratio, "
                "KDJ(9,3,3), Wilder ADX(14)/+DI/-DI trend regime, OBV & divergence, 20d VWAP bias, "
                "MFI(14), 5/20/60d momentum, 60d max drawdown, Sharpe60, and composite factor score.",
    parameters=[
        ToolParameter(
            name="stock_code",
            type="string",
            description="Stock code, e.g., '600519'",
        ),
        ToolParameter(
            name="days",
            type="integer",
            description="Number of recent trading days to inspect (default: 120, range 30-365)",
            required=False,
            default=120,
        ),
    ],
    handler=_handle_calculate_quant_factors,
    category="analysis",
    policy=_ANALYSIS_READ_POLICY,
)


ALL_ANALYSIS_TOOLS = [
    analyze_trend_tool,
    calculate_ma_tool,
    get_volume_analysis_tool,
    analyze_pattern_tool,
    calculate_quant_factors_tool,
]
