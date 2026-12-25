# -*- coding: utf-8 -*-
"""Benchmark comparison helpers for backtest summaries.

Comparisons use locally cached index daily bars from ``stock_daily``. A
benchmark return is measured over the same session window as each evaluated
analysis; missing or unsupported benchmark data degrades to ``unavailable``.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Mapping, Optional

BENCHMARKS_BY_MARKET: Dict[str, Dict[str, str]] = {
    "cn": {"symbol": "sh000300", "name_zh": "沪深300", "name_en": "CSI 300"},
    "us": {"symbol": "SPX", "name_zh": "标普500", "name_en": "S&P 500"},
}


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        return row.get(key, default)
    return getattr(row, key, default)


def resolve_benchmark_for_code(code: Optional[str]) -> Optional[Dict[str, str]]:
    """Return the benchmark mapping for a stock code's market, if supported."""
    raw = str(code or "").strip()
    if not raw:
        return None
    try:
        from src.services.stock_code_utils import resolve_daily_stock_identity

        identity = resolve_daily_stock_identity(raw)
        market = identity.market if identity is not None else None
    except Exception:
        market = None
    if not market:
        return None
    return BENCHMARKS_BY_MARKET.get(str(market).strip().lower())


def _round(value: Optional[float]) -> Optional[float]:
    return round(value, 2) if value is not None and math.isfinite(value) else None


def benchmark_return_pct(start_close: Any, end_close: Any) -> Optional[float]:
    """Compute percentage return from start/end closes, or None if invalid."""
    start = _finite(start_close)
    end = _finite(end_close)
    if start is None or end is None or start <= 0 or end <= 0:
        return None
    return (end - start) / start * 100.0


def resolve_benchmark_window_dates(
    *,
    code: Optional[str],
    analysis_date: Optional[Any],
    engine_version: Optional[str],
    context_snapshot: Optional[str] = None,
    eval_window_days: int = 0,
    stock_repo: Any = None,
) -> tuple[Optional[Any], Optional[Any]]:
    """Resolve authoritative stock evaluation start/end dates for benchmark pairing.

    Falls back to ``(analysis_date, None)`` when no phase snapshot or stock
    window is available; callers must treat a missing end date as unavailable.
    """
    if analysis_date is None:
        return None, None
    start_date = analysis_date
    resolution = None
    try:
        from src.services.stock_daily_start_resolver import resolve_stock_daily_start

        resolution = resolve_stock_daily_start(
            stock_code=code,
            context_snapshot=context_snapshot,
            analysis_date=analysis_date,
            engine_version=engine_version,
        )
        if resolution.backtest_start_date is not None:
            start_date = resolution.backtest_start_date
    except Exception:
        resolution = None

    end_date = None
    if stock_repo is not None and resolution is not None and resolution.identity is not None:
        try:
            window = int(eval_window_days or 0)
        except (TypeError, ValueError):
            window = 0
        if window > 0:
            try:
                from src.services.stock_daily_window_resolver import resolve_stock_daily_window

                candidate_window = resolve_stock_daily_window(
                    stock_repo=stock_repo,
                    code_candidates=list(resolution.identity.code_candidates),
                    expected_start_date=start_date,
                    eval_window_days=window,
                )
                if candidate_window is not None and len(candidate_window.forward_bars) >= window:
                    end_date = candidate_window.forward_bars[window - 1].date
            except Exception:
                end_date = None
    return start_date, end_date


def resolve_benchmark_start_date(
    *,
    code: Optional[str],
    analysis_date: Optional[Any],
    engine_version: Optional[str],
    context_snapshot: Optional[str] = None,
) -> Optional[Any]:
    """Resolve only the authoritative stock evaluation start date."""
    start_date, _ = resolve_benchmark_window_dates(
        code=code,
        analysis_date=analysis_date,
        engine_version=engine_version,
        context_snapshot=context_snapshot,
    )
    return start_date


def build_benchmark_metrics(
    rows: Iterable[Any],
    stock_repo: Any,
    *,
    snapshots_by_history_id: Optional[Mapping[int, Optional[str]]] = None,
) -> Dict[str, Any]:
    """Aggregate benchmark and excess returns for completed backtest rows."""
    if stock_repo is None:
        return {
            "status": "unavailable",
            "symbols": [],
            "completed_count": 0,
            "aligned_count": 0,
            "excess_count": 0,
            "avg_benchmark_return_pct": None,
            "avg_aligned_simulated_return_pct": None,
            "avg_excess_return_pct": None,
        }

    snapshots = snapshots_by_history_id or {}
    completed = [row for row in rows if (_row_get(row, "eval_status") or "") == "completed"]
    symbols: set[str] = set()
    aligned_returns: List[float] = []
    paired_simulated_returns: List[float] = []
    excess_returns: List[float] = []
    aligned_count = 0
    symbol_data_cache: Dict[str, bool] = {}
    bar_cache: Dict[tuple, Any] = {}
    window_cache: Dict[tuple, tuple] = {}

    def _get_bar(symbol: str, target_date: Any) -> Any:
        key = (symbol, target_date)
        if key in bar_cache:
            return bar_cache[key]
        try:
            bar = stock_repo.get_daily_on_date(code=symbol, target_date=target_date)
        except Exception:
            bar = None
        bar_cache[key] = bar
        return bar

    def _has_symbol_data(symbol: str) -> bool:
        if symbol in symbol_data_cache:
            return symbol_data_cache[symbol]
        has_data = True
        latest_getter = getattr(stock_repo, "get_latest", None)
        if callable(latest_getter):
            try:
                has_data = bool(latest_getter(symbol, days=1))
            except Exception:
                has_data = True
        symbol_data_cache[symbol] = has_data
        return has_data

    for row in completed:
        code = _row_get(row, "code")
        benchmark = resolve_benchmark_for_code(code)
        if benchmark is None:
            continue
        symbol = benchmark["symbol"]
        if not _has_symbol_data(symbol):
            continue
        analysis_date = _row_get(row, "analysis_date")
        try:
            window = int(_row_get(row, "eval_window_days", 0) or 0)
        except (TypeError, ValueError):
            window = 0
        if analysis_date is None or window <= 0:
            continue
        history_id = _row_get(row, "analysis_history_id")
        snapshot = snapshots.get(history_id) if history_id is not None else None
        start_date = _row_get(row, "eval_start_date")
        stock_end_date = _row_get(row, "eval_end_date")
        if start_date is None or stock_end_date is None:
            cache_key = (
                code,
                analysis_date,
                _row_get(row, "engine_version"),
                window,
                snapshot,
            )
            resolved = window_cache.get(cache_key)
            if resolved is None:
                resolved = resolve_benchmark_window_dates(
                    code=code,
                    analysis_date=analysis_date,
                    engine_version=_row_get(row, "engine_version"),
                    context_snapshot=snapshot,
                    eval_window_days=window,
                    stock_repo=stock_repo,
                )
                window_cache[cache_key] = resolved
            resolved_start, resolved_end = resolved
            start_date = start_date or resolved_start
            stock_end_date = stock_end_date or resolved_end
        if start_date is None or stock_end_date is None:
            continue
        start_bar = _get_bar(symbol, start_date)
        end_bar = _get_bar(symbol, stock_end_date)
        if start_bar is None or end_bar is None:
            continue
        return_pct = benchmark_return_pct(
            getattr(start_bar, "close", None),
            getattr(end_bar, "close", None),
        )
        if return_pct is None:
            continue
        simulated = _finite(_row_get(row, "simulated_return_pct"))
        if simulated is None:
            continue
        symbols.add(symbol)
        aligned_count += 1
        aligned_returns.append(return_pct)
        paired_simulated_returns.append(simulated)
        excess_returns.append(simulated - return_pct)

    completed_count = len(completed)
    if aligned_count == 0:
        status = "unavailable"
    elif aligned_count == completed_count:
        status = "ok"
    else:
        status = "partial"

    return {
        "status": status,
        "symbols": sorted(symbols),
        "completed_count": completed_count,
        "aligned_count": aligned_count,
        "excess_count": len(excess_returns),
        "avg_benchmark_return_pct": _round(
            sum(aligned_returns) / len(aligned_returns) if aligned_returns else None
        ),
        "avg_aligned_simulated_return_pct": _round(
            sum(paired_simulated_returns) / len(paired_simulated_returns)
            if paired_simulated_returns
            else None
        ),
        "avg_excess_return_pct": _round(
            sum(excess_returns) / len(excess_returns) if excess_returns else None
        ),
    }
