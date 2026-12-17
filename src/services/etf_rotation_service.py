# -*- coding: utf-8 -*-
"""ETF rotation service: load ETF closes, run the rule-based rotation and
render a Markdown report (latest signal + backtest + parameter sweep).

The strategy itself lives in ``src.core.etf_rotation``; this module only
handles data loading, report rendering and optional notification.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, timedelta
import logging
import math
from typing import Callable, Dict, List, Optional, Sequence

import pandas as pd

from src.core.etf_rotation import (
    CASH,
    DAYS_PER_YEAR,
    DEFAULT_VOL_LOOKBACK_DAYS,
    MAX_FORWARD_FILL_DAYS,
    SCORING_MODES,
    STRATEGY_PRESETS,
    WEIGHTING_MODES,
    BacktestResult,
    RotationParams,
    annual_returns,
    compare_strategies,
    compute_extended_metrics,
    factor_snapshot,
    holdings_to_weights,
    is_rebalance_day,
    is_rebalance_needed,
    parameter_sweep,
    run_backtest,
    select_holdings,
)

logger = logging.getLogger(__name__)

RECENT_TRADES_LIMIT = 10
CASH_LABEL = "现金"
# History starting this long after the requested start is flagged as truncated.
TRUNCATED_HISTORY_TOLERANCE_DAYS = 30
JUMP_REASON = "非前复权数据（疑似拆分或复权缺失）"
MAX_LISTED_JUMPS = 3
# Shorter backtests make annualised figures meaningless; only the signal is shown.
MIN_BACKTEST_YEARS = 1.0
CALENDAR_MARKET = "cn"

SCORING_MODE_LABELS = {
    "return": "区间收益率动量",
    "vol_adjusted": "波动率调整动量 (Return/Vol)",
    "composite": "多周期复合动量 (短/中/长加权)",
    "trend_r2": "趋势质量动量 (Slope×R²)",
}

WEIGHTING_MODE_LABELS = {
    "equal": "等权配比",
    "inverse_vol": "反波动率风险平价",
}

PRESET_LABELS = {
    "return_equal": "区间收益 + 等权 (基线)",
    "vol_adjusted_equal": "波动率调整 + 等权",
    "composite_equal": "多周期复合 + 等权",
    "trend_r2_inv_vol": "趋势质量 R² + 反波动平价",
}

NextSessionFn = Callable[[date], Optional[date]]


@dataclass
class LoadedPrices:
    closes: pd.DataFrame
    requested_start: date
    failed: Dict[str, str] = field(default_factory=dict)
    sources: Dict[str, str] = field(default_factory=dict)


@dataclass
class RotationReport:
    markdown: str
    as_of: Optional[pd.Timestamp] = None
    target_weights: Dict[str, float] = field(default_factory=dict)
    failed_codes: Dict[str, str] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)


def params_from_config(config) -> RotationParams:
    raw_mode = getattr(config, "etf_rotation_scoring_mode", "return")
    norm_mode = raw_mode.strip().lower() if isinstance(raw_mode, str) else ""
    if norm_mode in SCORING_MODES:
        scoring_mode = norm_mode
    else:
        if raw_mode is not None and str(raw_mode).strip():
            logger.warning("[ETFRotation] Invalid scoring_mode=%r; falling back to return", raw_mode)
        scoring_mode = "return"

    raw_weighting = getattr(config, "etf_rotation_weighting", "equal")
    norm_weighting = raw_weighting.strip().lower() if isinstance(raw_weighting, str) else ""
    if norm_weighting in WEIGHTING_MODES:
        weighting = norm_weighting
    else:
        if raw_weighting is not None and str(raw_weighting).strip():
            logger.warning("[ETFRotation] Invalid weighting=%r; falling back to equal", raw_weighting)
        weighting = "equal"

    raw_vol = getattr(config, "etf_rotation_vol_lookback_days", DEFAULT_VOL_LOOKBACK_DAYS)
    if isinstance(raw_vol, bool) or raw_vol is None:
        vol_lookback = DEFAULT_VOL_LOOKBACK_DAYS
    else:
        try:
            vol_lookback = int(raw_vol)
        except (TypeError, ValueError):
            logger.warning("[ETFRotation] Invalid vol_lookback_days=%r; falling back to %d", raw_vol, DEFAULT_VOL_LOOKBACK_DAYS)
            vol_lookback = DEFAULT_VOL_LOOKBACK_DAYS
    if vol_lookback < 2:
        logger.warning("[ETFRotation] Out-of-range vol_lookback_days=%r; falling back to %d", vol_lookback, DEFAULT_VOL_LOOKBACK_DAYS)
        vol_lookback = DEFAULT_VOL_LOOKBACK_DAYS

    return RotationParams(
        lookback_days=config.etf_rotation_lookback_days,
        rebalance=config.etf_rotation_rebalance,
        top_n=config.etf_rotation_top_n,
        switch_buffer_pct=config.etf_rotation_switch_buffer_pct,
        cost_bps=config.etf_rotation_cost_bps,
        scoring_mode=scoring_mode,
        weighting=weighting,
        vol_lookback_days=vol_lookback,
    )


def _close_series(code: str, df: Optional[pd.DataFrame], end_day: date) -> pd.Series:
    if df is None or df.empty:
        raise ValueError("empty daily data")
    missing = sorted({"date", "close"} - set(df.columns))
    if missing:
        raise ValueError(f"daily data missing columns: {missing}")
    closes = pd.to_numeric(df["close"], errors="coerce")
    closes = closes.replace([math.inf, -math.inf], math.nan).where(closes > 0)
    closes.index = pd.DatetimeIndex(pd.to_datetime(df["date"])).tz_localize(None).normalize()
    closes = closes[~closes.index.duplicated(keep="last")].sort_index()
    kept = closes.loc[: pd.Timestamp(end_day)]
    if len(kept) < len(closes):
        logger.info("[ETFRotation] %s dropped bars after %s (%d unclosed)", code, end_day, len(closes) - len(kept))
    if not kept.notna().any():
        raise ValueError("no valid close prices")
    return kept


# One session can legitimately move at most the exchange limit. 20% covers
# 双创 ETF (10% covers the rest), so compounding this per missed session is the
# most a forward-adjusted series can move without an unadjusted price.
MAX_LEGIT_SESSION_MOVE = 0.20
# Exchanges round limit prices to 0.001 CNY, so a legal limit-up on a low-priced
# fund can exceed the theoretical percentage by a fraction of a point: 1.003 x
# 1.20 = 1.2036 rounds to 1.204, i.e. +20.04%. Without headroom for that
# rounding a healthy series reads as unadjusted.
LIMIT_ROUNDING_TOLERANCE = 0.005


def _reject_unadjusted_jumps(code: str, aligned: pd.Series) -> None:
    """Refuse a session-aligned series that only raw prices can explain.

    Neighbouring quotes are compared after allowing for the sessions that were
    missing between them: a legit two-session run of +20% each is +44%, not a
    data error. Comparing only adjacent rows would misjudge that as a split,
    while comparing across a gap without scaling would miss a real one.

    Rises and falls compound differently (limits cap the rise at +20% but the
    fall at -20% of the previous close), so a three-session gap allows +72.8%
    up but only -48.8% down. Using the upward figure for both would let a 50%
    haircut through.
    """
    valid = aligned.dropna()
    if len(valid) < 2:
        return
    positions = aligned.index.get_indexer(valid.index)
    offenders: list[tuple[pd.Timestamp, float]] = []
    prev_pos = int(positions[0])
    prev_value = float(valid.iloc[0])
    for pos, value in zip(positions[1:], valid.iloc[1:]):
        pos = int(pos)
        missed_sessions = max(pos - prev_pos, 1)
        allowed_up = (1.0 + MAX_LEGIT_SESSION_MOVE) ** missed_sessions - 1.0
        allowed_down = 1.0 - (1.0 - MAX_LEGIT_SESSION_MOVE) ** missed_sessions
        move = float(value) / prev_value - 1.0
        if move > allowed_up + LIMIT_ROUNDING_TOLERANCE or move < -(
            allowed_down + LIMIT_ROUNDING_TOLERANCE
        ):
            offenders.append((aligned.index[pos], move))
        prev_pos, prev_value = pos, float(value)
    if not offenders:
        return
    listed = "、".join(f"{d:%Y-%m-%d}{v * 100:+.0f}%" for d, v in offenders[:MAX_LISTED_JUMPS])
    raise ValueError(f"{JUMP_REASON}: {listed}")


def _source_validator(code: str, end_day: date):
    def validate(df: pd.DataFrame) -> None:
        closes = _close_series(code, df, end_day)
        _jump_check_series(code, closes, end_day)

    return validate


def _jump_check_series(code: str, closes: pd.Series, end_day: date) -> None:
    """Reject a single source's series when only raw prices explain its moves.

    The calendar decides which rows are sessions, so an unavailable calendar
    means there is nothing to judge against: skip instead of guessing on raw
    rows, otherwise non-session dirty rows read as jumps and a calendar outage
    gets reported as unadjusted prices. The frame-level check raises the
    calendar error once the full history is built.
    """
    from src.core.trading_calendar import get_trading_dates

    sessions = get_trading_dates(CALENDAR_MARKET, closes.index[0].date(), end_day)
    if sessions is None:
        return
    _reject_unadjusted_jumps(code, closes.reindex(sessions))


def load_closes(
    fetcher_manager,
    codes: Sequence[str],
    years: int,
    end: Optional[date] = None,
) -> LoadedPrices:
    """Fetch daily closes per code; failures are returned, not swallowed.

    Bars after ``end`` (e.g. an unfinished intraday bar) are dropped. Reindex
    against actual A-share sessions through ``end``; missing quotes stay NaN.
    An unavailable historical calendar raises rather than inventing sessions.
    """
    end_day = end or date.today()
    start_day = end_day - timedelta(days=int(years * 365.25))
    series: Dict[str, pd.Series] = {}
    failed: Dict[str, str] = {}
    sources: Dict[str, str] = {}

    from data_provider.base import DataFetcherManager, _is_etf_code

    # Keep the existing priority/fallback manager, but give this consumer a
    # request-local list whose ETF paths explicitly request forward adjustment.
    # Never change the shared manager or quietly use raw-price fallback sources.
    adjusted_manager = None
    if isinstance(fetcher_manager, DataFetcherManager):
        from data_provider.tickplus_fetcher import TickPlusFetcher

        eligible = []
        for fetcher in fetcher_manager._get_fetchers_snapshot():
            if isinstance(fetcher, TickPlusFetcher):
                # Rotation requires adjusted prices; keep ordinary analysis unadjusted.
                eligible.append(TickPlusFetcher(fetcher.api_key, fetcher.priority, kline_adjust="forward"))
            elif fetcher.name in {"EfinanceFetcher", "AkshareFetcher", "BaostockFetcher"} or (
                fetcher.name == "TickFlowFetcher" and fetcher.kline_adjust == "forward"
            ):
                eligible.append(fetcher)
        if eligible:
            adjusted_manager = DataFetcherManager(fetchers=eligible)

    for code in codes:
        try:
            if isinstance(fetcher_manager, DataFetcherManager):
                if not _is_etf_code(code):
                    raise ValueError("rotation requires an A-share ETF code")
                if adjusted_manager is None:
                    raise ValueError("no forward-adjusted ETF data source available")
            manager = adjusted_manager or fetcher_manager
            fetch_kwargs = {
                "start_date": start_day.isoformat(),
                "end_date": end_day.isoformat(),
            }
            if isinstance(manager, DataFetcherManager):
                # Let the manager move on to the next source instead of failing
                # the whole code when the first source returns raw prices.
                fetch_kwargs["daily_validator"] = _source_validator(code, end_day)
            df, source = manager.get_daily_data(code, **fetch_kwargs)
            close_series = _close_series(code, df, end_day)
            if adjusted_manager is None and df.attrs.get("price_adjustment") != "forward":
                raise ValueError("daily source does not confirm forward-adjusted prices")
            series[code] = close_series
        except Exception as exc:  # fetch errors and malformed frames alike
            failed[code] = str(exc) or type(exc).__name__
            logger.warning("[ETFRotation] %s daily data unavailable: %s", code, failed[code])
            continue
        sources[code] = source
        logger.info("[ETFRotation] %s fetched %d daily bars (source: %s)", code, len(series[code]), source)

    frame = pd.DataFrame(series).sort_index() if series else pd.DataFrame()
    if not frame.empty:
        from src.core.trading_calendar import get_trading_dates

        sessions = get_trading_dates(CALENDAR_MARKET, frame.index[0].date(), end_day)
        if sessions is None:
            raise ValueError("A-share trading calendar unavailable for ETF rotation history")
        # Keep sessions even when every source omits the date; otherwise missing
        # execution days become delayed trades and missing Fridays shift signals.
        frame = frame.reindex(sessions)
        frame = _drop_unadjusted_jump_columns(frame, end_day=end_day, failed=failed, sources=sources)
    return LoadedPrices(closes=frame, requested_start=start_day, failed=failed, sources=sources)


def _drop_unadjusted_jump_columns(
    frame: pd.DataFrame,
    *,
    end_day: date,
    failed: Dict[str, str],
    sources: Dict[str, str],
) -> pd.DataFrame:
    """Drop codes whose aligned series only makes sense as raw prices.

    ``frame`` is already reindexed to real sessions, so the calendar's own rows
    are the comparison basis and non-session dirty rows are gone. Gap length
    still matters here: the check scales its limit by the missed sessions.
    """
    for code in list(frame.columns):
        try:
            _reject_unadjusted_jumps(code, frame[code])
        except ValueError as exc:
            failed[code] = str(exc)
            sources.pop(code, None)
            frame = frame.drop(columns=[code])
            logger.warning("[ETFRotation] %s dropped: %s", code, failed[code])
    return frame


def _failure_summary(reason: str) -> str:
    """Keep the first jump date and move ahead of provider diagnostics."""
    _, marker, details = reason.partition(JUMP_REASON)
    if marker:
        # DataFetcherManager joins the individual source errors with newlines.
        reason = marker + details.partition("\n")[0]
        # Keep date and percentage together when the next jump exceeds the budget.
        if len(reason) > 60:
            end = reason.rfind("%", 0, 60)
            return reason[:end + 1] if end >= 0 else marker
    return reason[:60]


def data_quality_warnings(loaded: LoadedPrices) -> List[str]:
    """Surface data issues that silently distort a backtest."""
    warnings: List[str] = [
        f"{code} 数据获取失败，已从本次计算中剔除（{_failure_summary(reason)}）"
        for code, reason in loaded.failed.items()
    ]
    limit = pd.Timestamp(loaded.requested_start) + pd.Timedelta(days=TRUNCATED_HISTORY_TOLERANCE_DAYS)
    for code in loaded.closes.columns:
        series = loaded.closes[code].dropna()
        if series.empty:
            continue
        missing = loaded.closes[code].isna() & loaded.closes[code].notna().cummax()
        longest_gap = int(missing.groupby((~missing).cumsum()).sum().max())
        if longest_gap:
            warnings.append(
                f"{code} 上市后行情缺失，最长连续 {longest_gap} 根；缺报价日不成交，"
                "持仓按最后报价估值，恢复报价时计入完整损益"
            )
            if longest_gap > MAX_FORWARD_FILL_DAYS:
                warnings.append(f"{code} 行情缺口超过 {MAX_FORWARD_FILL_DAYS} 根，动量信号在缺口期间不可用")
        if series.index[0] > limit:
            warnings.append(
                f"{code} 历史起点为 {series.index[0]:%Y-%m-%d}（请求 {loaded.requested_start:%Y-%m-%d}），"
                "可能是上市较晚，或回退数据源只返回了部分历史，回测区间会相应缩短"
            )
    distinct = sorted(set(loaded.sources.values()))
    if len(distinct) > 1:
        detail = "、".join(f"{code}:{src}" for code, src in loaded.sources.items())
        warnings.append(f"数据来自多个数据源（{detail}），复权口径可能不一致")
    return warnings


def _resolve_names(fetcher_manager, codes: Sequence[str]) -> Dict[str, str]:
    names: Dict[str, str] = {CASH: CASH_LABEL}
    for code in codes:
        try:
            name = fetcher_manager.get_stock_name(code, allow_realtime=False)
        except Exception as exc:
            logger.debug("[ETFRotation] %s failed to resolve name: %s", code, exc)
            name = None
        names[code] = name or code
    return names


def _pct(value: float, digits: int = 1) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return "-"
    return f"{value * 100:.{digits}f}%"


def _num(value: float) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return "-"
    return f"{value:.2f}"


def _days(value: float) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return "-"
    return f"{int(round(value))} 天"


def _score_text(value: float, scoring_mode: str) -> str:
    if scoring_mode in ("vol_adjusted", "trend_r2"):
        return _num(value)
    return _pct(value)


def _label(code: str, names: Dict[str, str]) -> str:
    name = names.get(code, code)
    return name if name == code else f"{name}({code})"


def _weights_text(weights: Dict[str, float], names: Dict[str, str]) -> str:
    if not weights:
        return CASH_LABEL
    ordered = sorted(weights.items(), key=lambda kv: kv[1], reverse=True)
    return " + ".join(f"{_label(c, names)} {w * 100:.0f}%" for c, w in ordered)


def _signal_conclusion(changed: bool, rebalance_day: Optional[bool], rebalance: str) -> str:
    if rebalance_day:
        return "**需要调仓**，下一交易日收盘按目标持仓执行" if changed else "维持不变"
    period = "本周" if rebalance == "weekly" else "本月"
    outlook = "届时需要调仓" if changed else "届时维持不变"
    reason = "今天不是调仓日" if rebalance_day is False else "交易日历不可用，无法确认今天是否为调仓日"
    return f"{reason}，目标持仓仅供参考，正式信号以{period}最后一个交易日收盘为准；按当前排名{outlook}"


def _render_signal(
    as_of: pd.Timestamp,
    snapshot: pd.DataFrame,
    current: Dict[str, float],
    target: Dict[str, float],
    conclusion: str,
    names: Dict[str, str],
    params: RotationParams,
) -> List[str]:
    mode_label = SCORING_MODE_LABELS.get(params.scoring_mode, params.scoring_mode)
    weight_label = WEIGHTING_MODE_LABELS.get(params.weighting, params.weighting)
    lines = [
        f"## 最新信号（基于 {as_of:%Y-%m-%d} 收盘）",
        "",
        f"- 因子与配权：{mode_label} / {weight_label}",
        f"- 当前规则持仓：{_weights_text(current, names)}",
        f"- 最新收盘目标：{_weights_text(target, names)}",
        f"- 结论：{conclusion}",
        "",
        "| 排名 | 标的 | 动量得分 | 20日收益 | 年化波动 | 趋势R² | 是否合格 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for rank, (code, row) in enumerate(snapshot.iterrows(), start=1):
        eligible = "是" if bool(row["eligible"]) else "否"
        lines.append(
            f"| {rank} | {_label(code, names)} | "
            f"{_score_text(row['score'], params.scoring_mode)} | "
            f"{_pct(row['ret_20d'])} | {_pct(row['ann_vol'])} | "
            f"{_num(row['trend_r2'])} | {eligible} |"
        )
    return lines


def _render_metrics(result: BacktestResult) -> List[str]:
    strat = compute_extended_metrics(result.equity, result.benchmark_equity, result.trades)
    bench = compute_extended_metrics(result.benchmark_equity)
    start, end = result.equity.index[0], result.equity.index[-1]
    rows = [
        ("累计收益", "total_return", _pct),
        ("年化收益", "cagr", _pct),
        ("超额年化", "excess_cagr", _pct),
        ("年化波动", "ann_vol", _pct),
        ("夏普比率", "sharpe", _num),
        ("Sortino 比率", "sortino", _num),
        ("最大回撤", "max_drawdown", _pct),
        ("最长回撤天数", "max_drawdown_days", _days),
        ("Calmar", "calmar", _num),
        ("月度胜率", "monthly_win_rate", _pct),
        ("信息比率 (IR)", "information_ratio", _num),
        ("年均换手率", "annual_turnover", _pct),
    ]
    lines = [
        f"## 回测表现（{start:%Y-%m-%d} ~ {end:%Y-%m-%d}，已扣交易成本）",
        "",
        "| 指标 | 轮动策略 | 风险池等权持有 |",
        "| --- | --- | --- |",
    ]
    lines += [f"| {title} | {fmt(strat[key])} | {fmt(bench[key])} |" for title, key, fmt in rows]
    lines.append(f"| 调仓次数 | {len(result.trades)} | - |")
    return lines


def _render_annual(result: BacktestResult) -> List[str]:
    strat = annual_returns(result.equity)
    bench = annual_returns(result.benchmark_equity)
    lines = ["## 分年度收益", "", "| 年份 | 轮动策略 | 等权持有 | 差值 |", "| --- | --- | --- | --- |"]
    for year in strat.index:
        s, b = strat[year], bench.get(year, math.nan)
        lines.append(f"| {year} | {_pct(s)} | {_pct(b)} | {_pct(s - b)} |")
    return lines


def _render_sweep(rows, current_lookback: int) -> List[str]:
    if not rows:
        return []
    lines = [
        "## 参数平原检验（仅改变动量窗口，统一评估区间）",
        "",
        "| 动量窗口 | 年化收益 | 最大回撤 | 夏普 |",
        "| --- | --- | --- | --- |",
    ]
    for lookback, m in rows:
        mark = " ⬅ 当前" if lookback == current_lookback else ""
        lines.append(f"| {lookback}{mark} | {_pct(m['cagr'])} | {_pct(m['max_drawdown'])} | {_num(m['sharpe'])} |")
    lines += ["", "> 相邻窗口的表现应当接近；如果只有个别窗口表现好，说明结果大概率是过拟合。"]
    return lines


def _render_strategy_comparison(
    rows: List[tuple],
    params: RotationParams,
) -> List[str]:
    if not rows:
        return []
    preset_modes = {key: (mode, wt) for key, mode, wt in STRATEGY_PRESETS}
    lines = [
        "## 量化因子与配权横向对比（统一评估区间）",
        "",
        "| 策略组合 | 年化收益 | 最大回撤 | 夏普 | Sortino | 年均换手 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for key, m in rows:
        if key == "current":
            label = (
                f"{SCORING_MODE_LABELS.get(params.scoring_mode, params.scoring_mode)} + "
                f"{WEIGHTING_MODE_LABELS.get(params.weighting, params.weighting)}"
            )
            mark = " ⬅ 当前"
        else:
            label = PRESET_LABELS.get(key, key)
            mark = " ⬅ 当前" if preset_modes.get(key) == (params.scoring_mode, params.weighting) else ""
        lines.append(
            f"| {label}{mark} | {_pct(m['cagr'])} | {_pct(m['max_drawdown'])} | "
            f"{_num(m['sharpe'])} | {_num(m['sortino'])} | {_pct(m['annual_turnover'])} |"
        )
    return lines


def _render_trades(result: BacktestResult, names: Dict[str, str]) -> List[str]:
    if not result.trades:
        return []
    lines = ["## 近期调仓记录", "", "| 信号日 | 执行日 | 调出 | 调入 |", "| --- | --- | --- | --- |"]
    for trade in result.trades[-RECENT_TRADES_LIMIT:][::-1]:
        lines.append(
            f"| {trade.signal_date:%Y-%m-%d} | {trade.exec_date:%Y-%m-%d} | "
            f"{_weights_text(trade.from_weights, names)} | {_weights_text(trade.to_weights, names)} |"
        )
    return lines


def _render_rules(params: RotationParams, safe_asset: Optional[str], names: Dict[str, str]) -> List[str]:
    period = "每周最后一个交易日" if params.rebalance == "weekly" else "每月最后一个交易日"
    defensive = _label(safe_asset, names) if safe_asset else CASH_LABEL
    mode_label = SCORING_MODE_LABELS.get(params.scoring_mode, params.scoring_mode)
    window_detail = (
        f"基准窗口 {params.lookback_days} 日，波动率窗口 {params.vol_lookback_days} 日"
        if params.scoring_mode == "vol_adjusted"
        else f"基准窗口 {params.lookback_days} 日"
    )
    weight_desc = (
        f"按 {params.vol_lookback_days} 日波动率倒数分配风险预算，空缺仓位切到 {defensive}"
        if params.weighting == "inverse_vol"
        else f"每只等权占 {100 / params.top_n:.0f}%；空出的仓位切到 {defensive}"
    )
    return [
        "## 规则说明",
        "",
        f"- {period}收盘按「{mode_label}」（{window_detail}）打分，下一交易日收盘执行",
        f"- 持有得分为正的前 {params.top_n} 只，{weight_desc}",
        f"- 已持有标的在合格且落后幅度不超过 {params.switch_buffer_pct:g}% 时继续持有",
        f"- 交易成本按单边 {params.cost_bps:g} bp 乘以换手率扣除",
        "- 对比基准为风险池等权持有（日再平衡、不扣成本），与策略同从首次建仓日起算",
        "",
        "> 规则化的回测结果不代表未来收益，不构成投资建议。趋势策略在震荡市会反复止损，在急涨行情中会反应滞后。",
    ]


def build_report(
    closes: pd.DataFrame,
    risk_assets: Sequence[str],
    safe_asset: Optional[str],
    params: RotationParams,
    names: Dict[str, str],
    warnings: Sequence[str] = (),
    next_session: Optional[NextSessionFn] = None,
) -> RotationReport:
    """Render the report; ``next_session`` resolves the trading day after a date."""
    risk = [c for c in risk_assets if c in closes.columns]
    result = run_backtest(closes, risk, safe_asset, params)
    as_of, snapshot = factor_snapshot(closes, risk, params)
    ranking = snapshot["score"]
    latest_vols = snapshot["ann_vol"]
    safe_close = closes.loc[as_of, safe_asset] if safe_asset and safe_asset in closes.columns else math.nan
    usable_safe = safe_asset if pd.notna(safe_close) and math.isfinite(safe_close) and safe_close > 0 else None
    target_holdings = select_holdings(ranking, result.final_holdings, params)
    target = holdings_to_weights(
        target_holdings,
        params.top_n,
        usable_safe,
        weighting=params.weighting,
        vols=latest_vols,
    )
    changed = is_rebalance_needed(
        result.final_weights,
        target,
        result.final_holdings,
        target_holdings,
        weighting=params.weighting,
        reference_weights=result.final_target_weights or None,
    )
    following = next_session(as_of.date()) if next_session else None
    rebalance_day = is_rebalance_day(as_of, pd.Timestamp(following), params.rebalance) if following else None

    notes = list(warnings)
    if safe_asset and not usable_safe:
        notes.append(f"防守资产 {safe_asset} 不可用，防守仓位按现金（收益为 0）计算")
    start, end = result.equity.index[0], result.equity.index[-1]
    has_backtest = (end - start).days / DAYS_PER_YEAR >= MIN_BACKTEST_YEARS
    if has_backtest:
        sweep = parameter_sweep(closes, risk, safe_asset, params, min_years=MIN_BACKTEST_YEARS)
        strategy_cmp = compare_strategies(
            closes, risk, safe_asset, params, min_years=MIN_BACKTEST_YEARS, precomputed=result
        )
    else:
        sweep = []
        strategy_cmp = []
        notes.append(
            f"可回测区间仅 {start:%Y-%m-%d} ~ {end:%Y-%m-%d}，不足 {MIN_BACKTEST_YEARS:g} 年，"
            "已省略回测表现、分年度收益、参数平原检验和调仓记录，只给出最新信号"
        )

    lines = [f"# ETF 轮动信号 {as_of:%Y-%m-%d}", ""]
    if notes:
        lines += ["## ⚠️ 数据告警", ""] + [f"- {note}" for note in notes] + [""]
    conclusion = _signal_conclusion(changed, rebalance_day, params.rebalance)
    backtest_blocks = (
        (
            _render_metrics(result),
            _render_annual(result),
            _render_sweep(sweep, params.lookback_days),
            _render_strategy_comparison(strategy_cmp, params),
            _render_trades(result, names),
        )
        if has_backtest
        else ()
    )
    for block in (
        _render_signal(as_of, snapshot, result.final_weights, target, conclusion, names, params),
        *backtest_blocks,
        _render_rules(params, usable_safe, names),
    ):
        if block:
            lines += block + [""]

    return RotationReport(
        markdown="\n".join(lines).rstrip() + "\n",
        as_of=as_of,
        target_weights=target,
        warnings=notes,
    )


def _deliver(report: RotationReport, send_notification: bool, notifier) -> None:
    """Save and push the report; failures are logged, never raised."""
    try:
        if notifier is None:
            from src.notification import NotificationService

            notifier = NotificationService()
    except Exception as exc:
        logger.warning(
            "[ETFRotation] NotificationService init failed; report not saved or sent: %s\n%s",
            exc,
            report.markdown,
        )
        return

    filename = f"etf_rotation_{report.as_of:%Y%m%d}.md"
    try:
        path = notifier.save_report_to_file(report.markdown, filename)
        logger.info("[ETFRotation] Report saved: %s", path)
    except Exception as exc:
        logger.warning("[ETFRotation] Failed to save report: %s\n%s", exc, report.markdown)

    if not send_notification:
        return
    try:
        if not notifier.is_available():
            logger.info("[ETFRotation] No notification channel configured; skipping send")
        elif not notifier.send(report.markdown, route_type="report"):
            logger.warning("[ETFRotation] Notification send failed")
    except Exception as exc:
        logger.warning("[ETFRotation] Notification send error: %s", exc)


def run_etf_rotation(
    config,
    send_notification: bool = True,
    fetcher_manager=None,
    notifier=None,
    end: Optional[date] = None,
    next_session: Optional[NextSessionFn] = None,
) -> RotationReport:
    """CLI entry: fetch data, build report, save it, optionally push it.

    ``end`` defaults to the latest completed A-share session, so an intraday
    run never treats the unfinished bar as a close.
    """
    from src.core.trading_calendar import get_effective_trading_date, get_next_trading_date

    pool = [c for c in config.etf_rotation_pool if c]
    if not pool:
        raise ValueError("ETF_ROTATION_POOL 为空，请至少配置一只 ETF")
    safe_asset = config.etf_rotation_safe_asset or None
    params = params_from_config(config)

    if fetcher_manager is None:
        from data_provider import DataFetcherManager

        fetcher_manager = DataFetcherManager()

    codes = pool + ([safe_asset] if safe_asset and safe_asset not in pool else [])
    end_day = end or get_effective_trading_date(CALENDAR_MARKET)
    if next_session is None:
        def next_session(day: date) -> Optional[date]:
            return get_next_trading_date(CALENDAR_MARKET, day)

    loaded = load_closes(fetcher_manager, codes, config.etf_rotation_backtest_years, end=end_day)
    risk = [c for c in pool if c in loaded.closes.columns]
    if not risk:
        raise RuntimeError(f"ETF 轮动池全部数据获取失败: {loaded.failed}")

    names = _resolve_names(fetcher_manager, codes)
    warnings = data_quality_warnings(loaded)
    for warning in warnings:
        logger.warning("[ETFRotation] %s", warning)
    report = replace(
        build_report(loaded.closes, risk, safe_asset, params, names, warnings, next_session=next_session),
        failed_codes=dict(loaded.failed),
    )

    _deliver(report, send_notification, notifier)
    return report
