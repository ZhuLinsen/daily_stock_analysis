# -*- coding: utf-8 -*-
"""Runtime report ViewModel shared by rich channel renderers.

The ViewModel is derived from ``AnalysisResult`` / ``MarketOverview`` with pure
functions at send time. Nothing here is persisted (no DB migration); old history
records simply fall back to the Markdown report.

Cleaning and grouping reuse ``src.services.report_renderer`` so the Markdown
report, the history report, the Jinja templates and the rich renderers (Email
cards, Feishu Card 2.0, Telegram HTML) all show the same semantics.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable, List, Mapping, Optional, Sequence, Tuple

from src.analysis_context_pack_overview import non_news_degraded_dimensions_disclosure
from src.report_language import (
    get_chip_unavailable_reason,
    get_localized_stock_name,
    get_report_labels,
    get_signal_level,
    is_chip_structure_unavailable,
    localize_chip_health,
    localize_conflict_severity,
    localize_consensus_level,
    localize_operation_advice,
    localize_strategy_conflict_description,
    localize_strategy_signal,
    localize_strategy_skill,
    localize_strategy_synthesis_summary,
    localize_trend_prediction,
    normalize_report_language,
    normalize_strategy_synthesis_payload,
    strategy_invalid_opinion_count,
)
from src.schemas.decision_action import (
    display_action_fields_for_result,
    display_decision_type_for_result,
    display_operation_advice_for_result,
    localize_action_label,
)
from src.services.report_renderer import (
    CHECKLIST_STATUS_ICONS,
    clean_position_value,
    clean_sniper_value,
    format_attribution_weights_line,
    format_checklist_summary,
    group_checklist_items,
)
from src.utils.data_processing import (
    normalize_model_used,
    signal_attribution_has_content,
    signal_attribution_weight_items,
)

# ---------------------------------------------------------------------------
# Dataclasses (display-ready strings; empty string means "hide")
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MetricVM:
    label: str
    value: str
    tone: str = "neutral"  # up | down | warn | neutral
    # Structured cells for rich layouts. Plain-text channels still consume value.
    pattern_rows: Tuple[Tuple[str, str, str, str], ...] = ()


@dataclass(frozen=True)
class SniperLevelVM:
    key: str  # ideal_buy | secondary_buy | stop_loss | take_profit
    label: str
    price: str  # e.g. "23.30元"
    note: str  # e.g. "回踩MA5获得有效支撑"
    tone: str  # buy | secondary | stop | target


@dataclass(frozen=True)
class ChecklistItemVM:
    status: str  # fail | warn | missing | pass | other
    icon: str
    text: str


@dataclass(frozen=True)
class ChecklistVM:
    items: Tuple[ChecklistItemVM, ...]
    summary: str
    warn_count: int
    missing_count: int
    pass_count: int


@dataclass(frozen=True)
class AttributionWeightVM:
    key: str
    label: str
    pct: int


@dataclass(frozen=True)
class AttributionVM:
    weights: Tuple[AttributionWeightVM, ...]
    line: str
    bull_signal: str
    bear_signal: str


@dataclass(frozen=True)
class ContextSectionVM:
    title: str
    lines: Tuple[str, ...] = ()


@dataclass(frozen=True)
class StockReportViewModel:
    code: str
    name: str
    report_language: str
    action: str
    decision_bucket: str  # buy | hold | sell
    tone: str  # buy | hold | sell | alert
    signal_text: str
    signal_emoji: str
    sentiment_score: Optional[int]
    trend_prediction: str
    current_price: str
    change_pct: str
    change_tone: str  # up | down | flat
    one_sentence: str
    time_sensitivity: str
    risk_alerts: Tuple[str, ...]
    catalysts: Tuple[str, ...]
    has_urgent_risk: bool
    position_no: str
    position_has: str
    sniper_levels: Tuple[SniperLevelVM, ...]
    position_size: str
    entry_plan: str
    risk_control: str
    checklist: Optional[ChecklistVM]
    attribution: Optional[AttributionVM]
    snapshot_items: Tuple[MetricVM, ...]
    technicals: Tuple[MetricVM, ...]
    news_items: Tuple[MetricVM, ...]
    sectors: Tuple[str, ...]
    data_sources: str
    model_used: str
    empty_news_disclosure: str
    financials: Tuple[MetricVM, ...] = ()
    dividend: Tuple[MetricVM, ...] = ()
    # Structured optional context blocks (phase_decision, strategy_synthesis, history)
    context_sections: Tuple[ContextSectionVM, ...] = ()
    degraded_dimensions_disclosure: str = ""


@dataclass(frozen=True)
class IndexVM:
    name: str
    code: str
    close: str
    change_pct: str
    tone: str
    extras: Tuple[MetricVM, ...] = ()


@dataclass(frozen=True)
class BoardMoverVM:
    name: str
    change_pct: str
    tone: str


@dataclass(frozen=True)
class MarketReviewViewModel:
    report_date: str
    report_language: str
    title: str
    indices: Tuple[IndexVM, ...]
    breadth: Tuple[MetricVM, ...]
    leading_boards: Tuple[BoardMoverVM, ...]
    lagging_boards: Tuple[BoardMoverVM, ...]
    board_kind_label: str
    summary_markdown: str
    markdown_fallback: str


@dataclass(frozen=True)
class DashboardReportViewModel:
    report_date: str
    generated_at: str
    report_language: str
    title: str
    single_stock: bool
    summary_only: bool
    total: int
    buy_count: int
    hold_count: int
    sell_count: int
    alert_count: int
    stocks: Tuple[StockReportViewModel, ...]
    market_status_line: str
    models_used: Tuple[str, ...]
    disclaimer: str
    labels: Mapping[str, str] = field(default_factory=dict)
    market_review: Optional[MarketReviewViewModel] = None
    markdown_fallback: str = ""


# Optional hook: ``(result, labels) -> (financials, dividend, sectors)``.
# NotificationService injects its existing formatters so number formatting is not duplicated.
FundamentalsFn = Callable[[Any, Mapping[str, str]], Tuple[Sequence[MetricVM], Sequence[MetricVM], Sequence[str]]]

_EMPTY = {"", "-", "—", "N/A", "n/a", "None", "null"}
# Only split trailing conditions after an explicit price. MA20 and 20日均线
# are indicators, so keep their full instructions in the primary text.
_LEVEL_PRICE_RE = re.compile(
    r"(?:第[一二三四五\d]+目标|目标价?|止损价?|买入价?)?\s*"
    r"[¥￥$]?\d+(?:\.\d+)?(?:\s*[-~～至–—]\s*[¥￥$]?\d+(?:\.\d+)?)?"
    r"\s*(?:元|美元|港元)?(?:以上|以下|附近)?"
)
_SNIPER_KEYS = (
    ("ideal_buy", "ideal_buy_label", "buy"),
    ("secondary_buy", "secondary_buy_label", "secondary"),
    ("stop_loss", "stop_loss_label", "stop"),
    ("take_profit", "take_profit_label", "target"),
)
_ATTRIBUTION_LABEL_KEYS = {
    "technical_indicators": "technical_indicators_label",
    "news_sentiment": "news_sentiment_label",
    "fundamentals": "fundamentals_label",
    "market_conditions": "market_conditions_label",
}
_SIGNAL_ACTION = {
    "buy": "buy", "add": "buy", "hold": "hold", "reduce": "reduce", "sell": "sell",
    "watch": "watch", "avoid": "hold", "alert": "sell",
}


def _text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip()
    return "" if text in _EMPTY else text


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _string_tuple(value: Any) -> Tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(text for text in (_text(item) for item in value) if text)


def _to_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).replace(",", "").rstrip("%"))
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _format_number(value: Any, digits: int = 2) -> str:
    number = _to_float(value)
    if number is None:
        return _text(value)
    return f"{number:,.{digits}f}" if abs(number) >= 1000 else f"{number:.{digits}f}"


def _format_pct(value: Any, signed: bool = True) -> Tuple[str, str]:
    """Return (display, tone) for a percentage value."""
    number = _to_float(value)
    if number is None:
        return _text(value), "neutral"
    sign = "+" if signed and number > 0 else ""
    tone = "up" if number > 0 else ("down" if number < 0 else "neutral")
    return f"{sign}{number:.2f}%", tone


def split_level_note(value: str) -> Tuple[str, str]:
    """Strip one enclosing pair only when it surrounds the entire explanation."""
    text = (value or "").strip()
    start = None
    depth = 0
    for i, char in enumerate(text):
        if char in "（(":
            if start is None:
                start = i
            depth += 1
        elif char in "）)" and start is not None:
            depth -= 1
            if depth:
                continue
            price = text[:start].strip()
            inner = text[start + 1:i].strip()
            if not price or not inner:
                break
            if i == len(text) - 1:
                return price, inner
            # Keep punctuation and all later conditions, including additional targets.
            if _LEVEL_PRICE_RE.fullmatch(price):
                return price, text[start:]
            break
    return value, ""


def _metric(label: str, value: Any, tone: str = "neutral") -> Optional[MetricVM]:
    text = _text(value)
    return MetricVM(label=label, value=text, tone=tone) if text else None


def _compact(items: Iterable[Optional[MetricVM]]) -> Tuple[MetricVM, ...]:
    return tuple(item for item in items if item is not None)


# ---------------------------------------------------------------------------
# Stock ViewModel
# ---------------------------------------------------------------------------


def _build_sniper_levels(sniper: Mapping[str, Any], labels: Mapping[str, str]) -> Tuple[SniperLevelVM, ...]:
    levels: List[SniperLevelVM] = []
    for key, label_key, tone in _SNIPER_KEYS:
        cleaned = clean_sniper_value(sniper.get(key))
        if cleaned == "N/A":
            continue
        price, note = split_level_note(cleaned)
        levels.append(SniperLevelVM(key=key, label=labels.get(label_key, key), price=price, note=note, tone=tone))
    return tuple(levels)


def _build_checklist(checklist: Any, labels: Mapping[str, str]) -> Optional[ChecklistVM]:
    items = group_checklist_items(checklist if isinstance(checklist, (list, tuple)) else [])
    if not items:
        return None
    return ChecklistVM(
        items=tuple(ChecklistItemVM(status=s, icon=CHECKLIST_STATUS_ICONS.get(s, ""), text=t) for s, t in items),
        summary=format_checklist_summary(items, labels),
        warn_count=sum(1 for s, _ in items if s in {"fail", "warn"}),
        missing_count=sum(1 for s, _ in items if s == "missing"),
        pass_count=sum(1 for s, _ in items if s == "pass"),
    )


def _build_attribution(signal_attr: Any, labels: Mapping[str, str]) -> Optional[AttributionVM]:
    attr = dict(_mapping(signal_attr))
    if not signal_attribution_has_content(attr):
        return None
    weight_items = list(signal_attribution_weight_items(attr))
    weights = tuple(
        AttributionWeightVM(key=key, label=labels.get(_ATTRIBUTION_LABEL_KEYS.get(key, key), key), pct=int(value))
        for key, value in weight_items
    )
    return AttributionVM(
        weights=weights,
        line=format_attribution_weights_line(weight_items, labels),
        bull_signal=_text(attr.get("strongest_bullish_signal")),
        bear_signal=_text(attr.get("strongest_bearish_signal")),
    )


def _build_technicals(
    data_persp: Mapping[str, Any],
    labels: Mapping[str, str],
    lang: str,
    candlestick_patterns: Any = None,
) -> Tuple[MetricVM, ...]:
    from src.services.candlestick_evidence import candlestick_display_rows, format_candlestick_evidence

    trend = _mapping(data_persp.get("trend_status"))
    price = _mapping(data_persp.get("price_position"))
    chip = _mapping(data_persp.get("chip_structure"))
    bias_text, _ = _format_pct(price.get("bias_ma5"))
    bias_status = _text(price.get("bias_status"))
    chip_value = ""
    if chip and is_chip_structure_unavailable(chip):
        chip_value = _text(get_chip_unavailable_reason(chip, lang))
    elif chip:
        chip_value = " · ".join(
            part for part in (
                _text(chip.get("profit_ratio")),
                _text(chip.get("avg_cost")),
                _text(chip.get("concentration")),
                _text(localize_chip_health(chip.get("chip_health"), lang)) if chip.get("chip_health") else "",
            ) if part
        )
    elif data_persp:
        chip_value = _text(get_chip_unavailable_reason(dict(data_persp), lang))
    candlestick_text = format_candlestick_evidence(candlestick_patterns, lang)
    return _compact((
        _metric(labels.get("ma_alignment_label", "均线排列"), trend.get("ma_alignment")),
        _metric(labels.get("ma5_label", "MA5"), _format_number(price.get("ma5"))),
        _metric(labels.get("ma10_label", "MA10"), _format_number(price.get("ma10"))),
        _metric(labels.get("ma20_label", "MA20"), _format_number(price.get("ma20"))),
        _metric(labels.get("bias_ma5_label", "乖离率"), " ".join(p for p in (bias_text, bias_status) if p),
                "warn" if bias_text and abs(_to_float(price.get("bias_ma5")) or 0) >= 5 else "neutral"),
        _metric(labels.get("support_level_label", "支撑位"), _format_number(price.get("support_level"))),
        _metric(labels.get("resistance_level_label", "压力位"), _format_number(price.get("resistance_level"))),
        _metric(labels.get("chip_label", "筹码"), chip_value),
        MetricVM(
            label=labels.get("candlestick_patterns_label", "近期 K 线形态"),
            value=candlestick_text,
            pattern_rows=tuple(candlestick_display_rows(candlestick_patterns, lang)),
        ) if candlestick_text else None,
    ))


def _build_snapshot(result: Any, data_persp: Mapping[str, Any], labels: Mapping[str, str]) -> Tuple[str, str, str, Tuple[MetricVM, ...]]:
    snapshot = _mapping(getattr(result, "market_snapshot", None))
    price_position = _mapping(data_persp.get("price_position"))
    volume = _mapping(data_persp.get("volume_analysis"))
    raw_price = getattr(result, "current_price", None)
    if _to_float(raw_price) is None:
        raw_price = snapshot.get("price") or snapshot.get("close") or price_position.get("current_price")
    raw_change = getattr(result, "change_pct", None)
    if _to_float(raw_change) is None:
        raw_change = (
            snapshot.get("change_pct")
            if snapshot.get("change_pct") is not None
            else snapshot.get("pct_chg")
        )
    price_text = _format_number(raw_price)
    change_text, change_tone = _format_pct(raw_change)
    volume_ratio = snapshot.get("volume_ratio") if snapshot.get("volume_ratio") is not None else volume.get("volume_ratio")
    turnover = snapshot.get("turnover_rate") if snapshot.get("turnover_rate") is not None else volume.get("turnover_rate")
    turnover_text, _ = _format_pct(turnover, signed=False)
    items = _compact((
        _metric(labels.get("current_price_label", "当前价"), price_text, change_tone),
        _metric(labels.get("change_pct_label", "涨跌幅"), change_text, change_tone),
        _metric(labels.get("volume_ratio_label", "量比"), _format_number(volume_ratio)),
        _metric(labels.get("turnover_rate_label", "换手率"), turnover_text),
    ))
    tone = "flat" if change_tone == "neutral" else change_tone
    return price_text, change_text, tone, items


def _stock_tone(action: str, bucket: str, has_urgent_risk: bool) -> str:
    if bucket == "sell" or action in {"sell", "reduce"}:
        return "sell"
    if action == "alert" or has_urgent_risk:
        return "alert"
    if bucket == "buy" or action in {"buy", "add"}:
        return "buy"
    return "hold"


def _row_field(row: Any, key: str) -> Any:
    return row.get(key) if isinstance(row, Mapping) else getattr(row, key, None)


def _format_skill_entries(items: Any, lang: str) -> List[str]:
    out: List[str] = []
    for item in items if isinstance(items, (list, tuple)) else ():
        if isinstance(item, Mapping):
            skill_id = _text(item.get("skill_id"))
            if not skill_id:
                continue
            label = localize_strategy_skill(skill_id, lang)
            signal = _text(item.get("signal"))
            if signal:
                label += f"/{localize_strategy_signal(signal, lang)}"
            conf = item.get("confidence")
            if isinstance(conf, (int, float)) and not isinstance(conf, bool):
                label += f"/{conf:.0%}"
            out.append(label)
        else:
            skill_id = _text(item)
            if skill_id:
                out.append(localize_strategy_skill(skill_id, lang))
    return out


def _build_context_sections(
    dashboard: Mapping[str, Any],
    history_rows: Optional[Sequence[Any]],
    labels: Mapping[str, str],
    lang: str,
) -> Tuple[ContextSectionVM, ...]:
    """Project optional phase_decision, strategy_synthesis, and history into structured sections."""
    sections: List[ContextSectionVM] = []

    # 1. Phase decision (action window, immediate action, next check, watch conditions, limitations)
    phase = _mapping(dashboard.get("phase_decision"))
    if phase:
        pd_lines: List[str] = []
        trio = " · ".join(
            f"{labels.get(lbl_key, fallback)}: {_text(phase.get(key))}"
            for key, lbl_key, fallback in (
                ("action_window", "action_window_label", "执行窗口"),
                ("immediate_action", "immediate_action_label", "即时动作"),
                ("next_check_time", "next_check_time_label", "下次检查"),
            )
            if _text(phase.get(key))
        )
        if trio:
            pd_lines.append(trio)
        phase_ctx = _mapping(phase.get("phase_context"))
        phase_name = _text(phase_ctx.get("phase")) or _text(phase_ctx.get("label"))
        if phase_name:
            pd_lines.append(phase_name)
        watch_conds = _string_tuple(phase.get("watch_conditions"))
        if watch_conds:
            pd_lines.append(f"{labels.get('watch_conditions_label', '观察条件')}: " + "；".join(watch_conds))
        conf_reason = _text(phase.get("confidence_reason"))
        if conf_reason:
            pd_lines.append(f"{labels.get('confidence_reason_label', '置信依据')}: {conf_reason}")
        data_limits = _string_tuple(phase.get("data_limitations"))
        if data_limits:
            pd_lines.append(f"{labels.get('data_limitations_label', '数据限制')}: " + "；".join(data_limits))
        if pd_lines:
            sections.append(ContextSectionVM(
                title=f"🛡️ {labels.get('phase_decision_heading', '阶段决策')}",
                lines=tuple(pd_lines),
            ))

    # 2. Strategy synthesis (100% lossless: signal, consensus, conflict+count, confidence, skills, ALL conflicts)
    raw_strategy = dashboard.get("strategy_synthesis")
    strategy = normalize_strategy_synthesis_payload(raw_strategy)
    if strategy:
        ss_lines: List[str] = []
        conf_raw = strategy.get("confidence")
        conf_text = f"{conf_raw:.0%}" if isinstance(conf_raw, (int, float)) and not isinstance(conf_raw, bool) else ""
        conflict_count = strategy.get("conflict_count", 0)
        conflict_count = int(conflict_count) if isinstance(conflict_count, (int, float)) and not isinstance(conflict_count, bool) else 0
        metrics_parts = [
            f"{labels.get('strategy_final_signal_label', '综合信号')}: {localize_strategy_signal(strategy.get('final_signal'), lang)}"
            if _text(strategy.get("final_signal")) else "",
            f"{labels.get('strategy_consensus_level_label', '共识度')}: {localize_consensus_level(strategy.get('consensus_level'), lang)}"
            if _text(strategy.get("consensus_level")) else "",
            f"{labels.get('strategy_conflict_label', '冲突')}: {localize_conflict_severity(strategy.get('conflict_severity', 'none'), lang)} ({conflict_count})"
            if _text(strategy.get("conflict_severity")) or conflict_count else "",
            f"{labels.get('strategy_confidence_label', '置信度')}: {conf_text}" if conf_text else "",
        ]
        metrics_line = " | ".join(p for p in metrics_parts if p)
        if metrics_line:
            ss_lines.append(metrics_line)
        summary_text = (
            _text(localize_strategy_synthesis_summary(strategy, lang))
            or _text(strategy.get("summary"))
            or _text(strategy.get("summary_text"))
        )
        if summary_text:
            ss_lines.append(f"{labels.get('strategy_summary_label', '综合摘要')}: {summary_text}")
        none_label = labels.get("none_label", "无")
        sup = _format_skill_entries(strategy.get("supporting_skills"), lang)
        opp = _format_skill_entries(strategy.get("opposing_skills"), lang)
        ss_lines.append(
            f"{labels.get('strategy_supporting_skills_label', '支持策略')}: " + ("、".join(sup) if sup else none_label)
        )
        ss_lines.append(
            f"{labels.get('strategy_opposing_skills_label', '反对策略')}: " + ("、".join(opp) if opp else none_label)
        )
        invalid_count = strategy_invalid_opinion_count(strategy)
        if invalid_count > 0:
            tpl = labels.get("strategy_invalid_opinions_label", "已忽略 {count} 条无效策略意见")
            ss_lines.append(tpl.format(count=invalid_count))
        conflicts_raw = strategy.get("conflicts")
        for conflict in conflicts_raw if isinstance(conflicts_raw, (list, tuple)) else ():
            if not isinstance(conflict, Mapping):
                continue
            ctype = _text(conflict.get("conflict_type"))
            type_desc = _text(localize_strategy_conflict_description(ctype, lang)) if ctype else ""
            raw_desc = _text(conflict.get("description"))
            if type_desc and raw_desc and raw_desc != type_desc:
                desc = f"{type_desc}: {raw_desc}"
            else:
                desc = type_desc or raw_desc
            if not desc:
                continue
            sev = localize_conflict_severity(conflict.get("severity", "medium"), lang)
            parts_raw = conflict.get("participants")
            participants = [
                localize_strategy_skill(p, lang)
                for p in (parts_raw if isinstance(parts_raw, (list, tuple)) else ())
                if _text(p)
            ]
            suffix = f"（{'、'.join(participants)}）" if participants else ""
            ss_lines.append(f"{sev}: {desc}{suffix}")
        if ss_lines:
            sections.append(ContextSectionVM(
                title=f"🧩 {labels.get('strategy_synthesis_heading', '多策略综合')}",
                lines=tuple(ss_lines),
            ))

    # 3. History comparison (handles both ORM/dataclass objects and dicts)
    h_lines: List[str] = []
    hist_iter = (
        history_rows
        if isinstance(history_rows, Sequence) and not isinstance(history_rows, (str, bytes))
        else ()
    )
    for row in hist_iter:
        if row is None or isinstance(row, (str, bytes)):
            continue
        created_raw = _text(_row_field(row, "created_at"))
        created = created_raw[:16] if created_raw else ""
        score_raw = _to_float(_row_field(row, "sentiment_score"))
        score_s = f"{labels.get('score_label', '评分')} {int(round(score_raw))}" if score_raw is not None else ""
        action_raw = _text(_row_field(row, "action"))
        advice_raw = _text(_row_field(row, "operation_advice"))
        action_s = (
            (_text(localize_action_label(action_raw, lang)) if action_raw else "")
            or (_text(localize_operation_advice(advice_raw, lang)) if advice_raw else "")
            or _text(_row_field(row, "action_label"))
        )
        trend_raw = _text(_row_field(row, "trend_prediction"))
        trend_s = _text(localize_trend_prediction(trend_raw, lang)) if trend_raw else ""
        line = " · ".join(p for p in (created, score_s, action_s, trend_s) if p)
        if line:
            h_lines.append(line)
    if h_lines:
        sections.append(ContextSectionVM(
            title=f"📜 {labels.get('history_compare_heading', '历史信号对比')}",
            lines=tuple(h_lines),
        ))

    return tuple(sections)


def build_stock_viewmodel(
    result: Any,
    *,
    report_language: Optional[str] = None,
    show_llm_model: bool = True,
    fundamentals_fn: Optional[FundamentalsFn] = None,
    empty_news_fn: Optional[Callable[[Any, str], str]] = None,
    history_rows: Optional[Sequence[Any]] = None,
) -> StockReportViewModel:
    lang = normalize_report_language(report_language or getattr(result, "report_language", None))
    labels = get_report_labels(lang)
    dashboard = _mapping(getattr(result, "dashboard", None))
    core = _mapping(dashboard.get("core_conclusion"))
    intel = _mapping(dashboard.get("intelligence"))
    battle = _mapping(dashboard.get("battle_plan"))
    data_persp = _mapping(dashboard.get("data_perspective"))
    position_advice = _mapping(core.get("position_advice"))
    position = _mapping(battle.get("position_strategy"))

    action = _text(display_action_fields_for_result(result, report_language=lang).get("action")) or "watch"
    bucket = _text(display_decision_type_for_result(result, report_language=lang)) or "hold"
    signal_text = _text(display_operation_advice_for_result(result, report_language=lang))
    score_raw = _to_float(getattr(result, "sentiment_score", None))
    score = int(round(score_raw)) if score_raw is not None else None
    _, signal_emoji, _ = get_signal_level(
        _SIGNAL_ACTION.get(action, action) or signal_text, score if score is not None else 50, lang
    )

    risk_alerts = _string_tuple(intel.get("risk_alerts")) or _string_tuple(getattr(result, "risk_warning", None))
    has_urgent_risk = bool(
        bucket == "sell"
        or action in {"sell", "reduce", "alert"}
        or (risk_alerts and score is not None and score < 60)
    )
    price_text, change_text, change_tone, snapshot_items = _build_snapshot(result, data_persp, labels)

    financials: Sequence[MetricVM] = ()
    dividend: Sequence[MetricVM] = ()
    sectors: Sequence[str] = ()
    if fundamentals_fn is not None:
        financials, dividend, sectors = fundamentals_fn(result, labels)

    disclosure = ""
    if empty_news_fn is not None:
        disclosure = _text(empty_news_fn(result, lang))

    degraded_disclosure = _text(non_news_degraded_dimensions_disclosure(result, lang))

    context_sections = _build_context_sections(dashboard, history_rows, labels, lang)

    return StockReportViewModel(
        code=_text(getattr(result, "code", "")),
        name=_text(get_localized_stock_name(getattr(result, "name", None), getattr(result, "code", ""), lang)),
        report_language=lang,
        action=action,
        decision_bucket=bucket,
        tone=_stock_tone(action, bucket, has_urgent_risk),
        signal_text=signal_text,
        signal_emoji=_text(signal_emoji),
        sentiment_score=score,
        trend_prediction=_text(localize_trend_prediction(getattr(result, "trend_prediction", None), lang))
        if getattr(result, "trend_prediction", None) else "",
        current_price=price_text,
        change_pct=change_text,
        change_tone=change_tone,
        one_sentence=_text(core.get("one_sentence")) or _text(getattr(result, "analysis_summary", None)),
        time_sensitivity=_text(core.get("time_sensitivity")),
        risk_alerts=risk_alerts,
        catalysts=_string_tuple(intel.get("positive_catalysts")),
        has_urgent_risk=has_urgent_risk,
        position_no=_text(position_advice.get("no_position")),
        position_has=_text(position_advice.get("has_position")),
        sniper_levels=_build_sniper_levels(_mapping(battle.get("sniper_points")), labels),
        position_size=_text(clean_position_value(position.get("suggested_position"))),
        entry_plan=_text(position.get("entry_plan")),
        risk_control=_text(position.get("risk_control")),
        checklist=_build_checklist(battle.get("action_checklist"), labels),
        attribution=_build_attribution(dashboard.get("signal_attribution"), labels),
        snapshot_items=snapshot_items,
        technicals=_build_technicals(
            data_persp,
            labels,
            lang,
            candlestick_patterns=getattr(result, "candlestick_patterns", None),
        ),
        news_items=_compact((
            _metric(labels.get("earnings_outlook_label", "业绩预期"), intel.get("earnings_outlook")),
            _metric(labels.get("sentiment_summary_label", "舆情情绪"), intel.get("sentiment_summary")),
            _metric(labels.get("latest_news_label", "最新动态"), intel.get("latest_news")),
        )),
        sectors=tuple(_text(s) for s in sectors if _text(s)),
        data_sources=_text(getattr(result, "data_sources", None)),
        model_used=_text(normalize_model_used(getattr(result, "model_used", None))) if show_llm_model else "",
        empty_news_disclosure=disclosure,
        financials=tuple(financials),
        dividend=tuple(dividend),
        context_sections=context_sections,
        degraded_dimensions_disclosure=degraded_disclosure,
    )


def _alert_first_key(stock: StockReportViewModel) -> Tuple[int, int, str]:
    score = stock.sentiment_score if stock.sentiment_score is not None else 50
    rank = {"sell": 0, "alert": 1, "buy": 2, "hold": 3}.get(stock.tone, 3)
    # Risky names: lowest score first; buy/hold: highest score first.
    return rank, (score if rank <= 1 else -score), stock.code


def build_dashboard_viewmodel(
    results: Iterable[Any],
    *,
    report_language: Optional[str] = None,
    report_date: Optional[str] = None,
    summary_only: bool = False,
    show_llm_model: bool = True,
    markdown_fallback: str = "",
    market_status_line: str = "",
    fundamentals_fn: Optional[FundamentalsFn] = None,
    empty_news_fn: Optional[Callable[[Any, str], str]] = None,
    market_review: Optional[MarketReviewViewModel] = None,
    history_by_code: Optional[Mapping[str, Sequence[Any]]] = None,
) -> DashboardReportViewModel:
    result_list = list(results or [])
    lang = normalize_report_language(
        report_language
        or next((getattr(r, "report_language", None) for r in result_list if getattr(r, "report_language", None)), None)
    )
    labels = get_report_labels(lang)
    stocks = tuple(sorted(
        (
            build_stock_viewmodel(
                r,
                report_language=lang,
                show_llm_model=show_llm_model,
                fundamentals_fn=fundamentals_fn,
                empty_news_fn=empty_news_fn,
                history_rows=(
                    history_by_code.get(getattr(r, "code", ""), ())
                    if isinstance(history_by_code, Mapping) else ()
                ),
            )
            for r in result_list
        ),
        key=_alert_first_key,
    ))
    buy_count = sum(1 for s in stocks if s.decision_bucket == "buy")
    sell_count = sum(1 for s in stocks if s.decision_bucket == "sell")
    date_text = report_date or datetime.now().strftime("%Y-%m-%d")
    title_key = "report_title"
    return DashboardReportViewModel(
        report_date=date_text,
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
        report_language=lang,
        title=f"{date_text} {labels.get(title_key, '')}".strip(),
        single_stock=len(stocks) == 1,
        summary_only=summary_only,
        total=len(stocks),
        buy_count=buy_count,
        hold_count=len(stocks) - buy_count - sell_count,
        sell_count=sell_count,
        alert_count=sum(1 for s in stocks if s.has_urgent_risk),
        stocks=stocks,
        market_status_line=_text(market_status_line),
        models_used=tuple(dict.fromkeys(s.model_used for s in stocks if s.model_used)),
        disclaimer=labels.get("not_investment_advice", ""),
        labels=labels,
        market_review=market_review,
        markdown_fallback=markdown_fallback or "",
    )


# ---------------------------------------------------------------------------
# Market review ViewModel
# ---------------------------------------------------------------------------

_BOARD_KIND_LABELS = {
    "zh": {"concept": "题材", "sector": "行业板块"},
    "en": {"concept": "Themes", "sector": "Sectors"},
    "ko": {"concept": "테마", "sector": "업종"},
}
_BREADTH_LABELS = {
    "zh": ("上涨", "下跌", "平盘", "涨停", "跌停", "成交额"),
    "en": ("Advancers", "Decliners", "Unchanged", "Limit Up", "Limit Down", "Turnover"),
    "ko": ("상승", "하락", "보합", "상한가", "하한가", "거래대금"),
}
_REVIEW_TITLES = {"zh": "大盘复盘", "en": "Market Review", "ko": "시장 리뷰"}
_AMOUNT_UNITS = {"zh": "亿", "en": " 100M CNY", "ko": "억"}


def _board_movers(rows: Any) -> Tuple[BoardMoverVM, ...]:
    movers: List[BoardMoverVM] = []
    for row in rows if isinstance(rows, (list, tuple)) else []:
        row_map = _mapping(row)
        name = _text(row_map.get("name"))
        if not name:
            continue
        change, tone = _format_pct(row_map.get("change_pct"))
        movers.append(BoardMoverVM(name=name, change_pct=change, tone=tone))
    return tuple(movers[:5])


def _format_index_amount(amount: Optional[float], lang: str) -> str:
    """Format index turnover aligned with MarketAnalyzer._format_turnover_value.

    Values > 1e6 are raw yuan (divided by 1e8); smaller positive values are
    already in 亿元; zero or missing values are omitted.
    """
    if amount is None or amount <= 0:
        return ""
    value_yi = amount / 1e8 if amount > 1e6 else amount
    number_text = f"{value_yi:,.0f}" if value_yi >= 100 else f"{value_yi:.2f}"
    return f"{number_text}{_AMOUNT_UNITS.get(lang, '亿')}"


def build_market_review_viewmodel(
    overview: Any,
    *,
    report_markdown: str = "",
    report_language: Optional[str] = "zh",
) -> MarketReviewViewModel:
    lang = normalize_report_language(report_language)
    indices: List[IndexVM] = []
    raw_indices = getattr(overview, "indices", None)
    for index in raw_indices if isinstance(raw_indices, (list, tuple)) else ():
        change, tone = _format_pct(getattr(index, "change_pct", None))
        amplitude, _ = _format_pct(getattr(index, "amplitude", None), signed=False)
        amount = _to_float(getattr(index, "amount", None))
        extras = _compact((
            _metric("振幅" if lang == "zh" else ("Amplitude" if lang == "en" else "진폭"), amplitude if amplitude != "0.00%" else ""),
            _metric(
                "成交额" if lang == "zh" else ("Turnover" if lang == "en" else "거래대금"),
                _format_index_amount(amount, lang),
            ),
        ))
        indices.append(IndexVM(
            name=_text(getattr(index, "name", "")),
            code=_text(getattr(index, "code", "")),
            close=_format_number(getattr(index, "current", None)),
            change_pct=change,
            tone=tone,
            extras=extras,
        ))

    breadth_labels = _BREADTH_LABELS.get(lang, _BREADTH_LABELS["zh"])
    up, down, flat = (getattr(overview, attr, 0) or 0 for attr in ("up_count", "down_count", "flat_count"))
    limit_up, limit_down = (getattr(overview, attr, 0) or 0 for attr in ("limit_up_count", "limit_down_count"))
    total_amount = _to_float(getattr(overview, "total_amount", None))
    breadth = _compact((
        _metric(breadth_labels[0], up or "", "up"),
        _metric(breadth_labels[1], down or "", "down"),
        _metric(breadth_labels[2], flat or ""),
        _metric(breadth_labels[3], limit_up or "", "up"),
        _metric(breadth_labels[4], limit_down or "", "down"),
        _metric(breadth_labels[5], f"{total_amount:,.0f}{_AMOUNT_UNITS.get(lang, '亿')}" if total_amount else ""),
    ))

    # Prefer concept/theme boards (matches the market-review report wording); fall back to sector boards.
    top_concepts, bottom_concepts = getattr(overview, "top_concepts", None), getattr(overview, "bottom_concepts", None)
    use_concepts = bool(top_concepts or bottom_concepts)
    kind = "concept" if use_concepts else "sector"
    leading = _board_movers(top_concepts if use_concepts else getattr(overview, "top_sectors", None))
    lagging = _board_movers(bottom_concepts if use_concepts else getattr(overview, "bottom_sectors", None))

    date_text = _text(getattr(overview, "date", "")) or datetime.now().strftime("%Y-%m-%d")
    return MarketReviewViewModel(
        report_date=date_text,
        report_language=lang,
        title=f"{date_text} {_REVIEW_TITLES.get(lang, _REVIEW_TITLES['zh'])}",
        indices=tuple(indices),
        breadth=breadth,
        leading_boards=leading,
        lagging_boards=lagging,
        board_kind_label=_BOARD_KIND_LABELS.get(lang, _BOARD_KIND_LABELS["zh"])[kind],
        summary_markdown=report_markdown or "",
        markdown_fallback=report_markdown or "",
    )
