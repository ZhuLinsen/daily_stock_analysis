# -*- coding: utf-8 -*-
"""
===================================
Report Engine - Jinja2 Report Renderer
===================================

Renders reports from Jinja2 templates. Falls back to caller's logic on template
missing or render error. Template path is relative to project root.
Any expensive data preparation should be injected by the caller via extra_context.
"""

from __future__ import annotations

import logging
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from src.analysis_context_pack_overview import non_news_degraded_dimensions_disclosure
from src.config import get_config
from src.market_phase_summary import format_public_market_status_line, format_public_phase_pack_excerpt
from src.report_language import (
    get_localized_stock_name,
    get_report_labels,
    get_signal_level,
    get_chip_unavailable_reason,
    is_chip_structure_unavailable,
    localize_chip_health,
    localize_conflict_severity,
    localize_consensus_level,
    localize_operation_advice,
    localize_strategy_signal,
    localize_strategy_skill,
    localize_strategy_conflict_description,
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
from src.utils.data_processing import (
    normalize_model_used,
    signal_attribution_has_content,
    signal_attribution_weight_items,
)

if TYPE_CHECKING:
    from src.analyzer import AnalysisResult

logger = logging.getLogger(__name__)

_VALID_PLATFORM_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_UNESCAPED_PIPE_RE = re.compile(r"(?<!\\)((?:\\\\)*)\|")


def _escape_unescaped_pipes(text: str) -> str:
    """Escape unescaped GFM table pipes without double-escaping existing \\| sequences."""
    return _UNESCAPED_PIPE_RE.sub(r"\1\\|", text)


def _escape_md(text: str) -> str:
    """Escape markdown special chars (*ST etc)."""
    if not text:
        return ""
    return text.replace("*", "\\*").replace("_", "\\_")


def _single_line(val: Any, default: str = "") -> str:
    """Collapse multi-line text into a single trimmed line while preserving numeric 0."""
    if val is None:
        return default
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return str(val)
    text = " ".join(str(val).splitlines()).strip()
    return text if text else default


def _md_cell(val: Any, default: str = "N/A") -> str:
    """Sanitize a value for safe single-line GFM Markdown table cells."""
    text = _single_line(val, "")
    if not text:
        text = _single_line(default, "N/A")
    return _escape_unescaped_pipes(text)


# ---------------------------------------------------------------------------
# Shared report-markdown semantics.
#
# ``NotificationService``, ``HistoryService`` and ``templates/report_markdown.j2``
# all render the same dashboard sections. These helpers are the single source
# for cleaning LLM-produced values so the three entry points stay consistent.
# They are pure functions with no heavy imports.
# ---------------------------------------------------------------------------

_EMPTY_VALUE_TOKENS = {"", "-", "—", "N/A", "n/a", "None", "null"}

_SNIPER_LABEL_PREFIX_KEYS = ("ideal_buy_label", "secondary_buy_label", "stop_loss_label", "take_profit_label")


def _build_sniper_label_prefixes() -> Tuple[str, ...]:
    """Collect "<label>：" / "<label>:" prefixes for every report language (zh/en/ko)."""
    labels: List[str] = ["理想买入点", "次优买入点", "止损位", "目标位", "Ideal Entry", "Secondary Entry", "Stop Loss", "Target"]
    for lang in ("zh", "en", "ko"):
        lang_labels = get_report_labels(lang)
        labels.extend(str(lang_labels.get(key) or "") for key in _SNIPER_LABEL_PREFIX_KEYS)
    unique = [label for label in dict.fromkeys(labels) if label]
    # Longest first so "Stop Loss" wins over shorter overlaps.
    unique.sort(key=len, reverse=True)
    return tuple(f"{label}{sep}" for label in unique for sep in ("：", ":"))


_SNIPER_LABEL_PREFIXES: Tuple[str, ...] = _build_sniper_label_prefixes()

_POSITION_LABEL_PREFIX_RE = re.compile(
    r"^\s*(?:建议仓位|仓位建议|建议持仓|仓位|"
    r"suggested\s+position(?:\s+size)?|position\s+size|position|"
    r"권장\s*비중|비중\s*제안|비중)\s*[:：]\s*",
    re.IGNORECASE,
)

_CHECKLIST_STATUS_MARKERS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("fail", ("❌", "✗", "✘", "×")),
    ("warn", ("⚠️", "⚠")),
    ("missing", ("❓", "❔")),
    ("pass", ("✅", "✔️", "✔", "☑️", "☑")),
)

# "检查项1：" / "Check 1:" / "Checklist item 2 -" / "항목 3:" style numbering added by the prompt template.
_CHECKLIST_INDEX_PREFIX_RE = re.compile(
    r"^(?:检查项|检查|check(?:list)?(?:\s*item)?|item|항목|체크)\s*\d+\s*[:：.、)\-]\s*",
    re.IGNORECASE,
)

_CHECKLIST_MISSING_HINT_RE = re.compile(
    r"数据缺失|缺失|暂无数据|数据不足|无法判断|无法评估|待确认"
    r"|missing|unavailable|insufficient\s+data|no\s+data|not\s+available"
    r"|데이터\s*(?:없음|부족|누락)|확인\s*불가|누락",
    re.IGNORECASE,
)
# "无数据缺失" / "未缺失" / "No missing data" / "누락 없음" negate the hint: still a real risk/pass item.
_CHECKLIST_MISSING_NEGATION_BEFORE_RE = re.compile(
    r"(?:无|未|没有|并无|不存在|\bno|\bnot|\bwithout|\bnon)[\s\-]*$",
    re.IGNORECASE,
)
_CHECKLIST_MISSING_NEGATION_AFTER_RE = re.compile(r"^\s*(?:없|아님)")

CHECKLIST_STATUS_ICONS: Dict[str, str] = {
    "fail": "❌",
    "warn": "⚠️",
    "missing": "❓",
    "pass": "✅",
}

_CHECKLIST_STATUS_ORDER = ("fail", "warn", "missing", "pass", "other")

_ATTRIBUTION_LABELS: Tuple[Tuple[str, str, str], ...] = (
    ("technical_indicators", "technical_indicators_label", "技术指标"),
    ("news_sentiment", "news_sentiment_label", "新闻舆情"),
    ("fundamentals", "fundamentals_label", "基本面"),
    ("market_conditions", "market_conditions_label", "市场环境"),
)


def clean_sniper_value(val: Any) -> str:
    """Normalize a sniper point value: empty-ish -> ``N/A``; strip echoed label prefixes."""
    if val is None:
        return "N/A"
    if isinstance(val, bool):
        return str(val)
    if isinstance(val, (int, float)):
        return str(val)
    s = str(val).strip()
    if s in _EMPTY_VALUE_TOKENS:
        return "N/A"
    for prefix in _SNIPER_LABEL_PREFIXES:
        if s.startswith(prefix):
            stripped = s[len(prefix):].strip()
            return "N/A" if stripped in _EMPTY_VALUE_TOKENS else stripped
    return s


def _clean_sniper_value(val: Any) -> str:
    """Template-facing variant: shared cleaning + single-line, pipe-escaped GFM table cell."""
    return _escape_unescaped_pipes(_single_line(clean_sniper_value(val), "N/A"))


def clean_position_value(val: Any) -> str:
    """Strip echoed "建议仓位：" / "Position Size:" prefixes from a position suggestion."""
    if val is None:
        return "N/A"
    s = str(val).strip()
    if s in _EMPTY_VALUE_TOKENS:
        return "N/A"
    stripped = _POSITION_LABEL_PREFIX_RE.sub("", s, count=1).strip()
    return stripped or s


def _strip_checklist_status_marker(text: str) -> Tuple[Optional[str], str]:
    for candidate, markers in _CHECKLIST_STATUS_MARKERS:
        marker = next((m for m in markers if text.startswith(m)), None)
        if marker:
            return candidate, text[len(marker):].lstrip("\ufe0f").strip()
    return None, text


def _has_missing_data_hint(text: str) -> bool:
    for match in _CHECKLIST_MISSING_HINT_RE.finditer(text):
        if _CHECKLIST_MISSING_NEGATION_BEFORE_RE.search(text[:match.start()]):
            continue
        if _CHECKLIST_MISSING_NEGATION_AFTER_RE.search(text[match.end():]):
            continue
        return True
    return False


def classify_checklist_item(item: Any) -> Tuple[str, str]:
    """Return ``(status, text)`` for one LLM checklist item.

    ``status`` is one of ``fail`` / ``warn`` / ``missing`` / ``pass`` / ``other``.
    The status emoji and "检查项N：" numbering are removed from ``text`` in either
    order ("⚠️ 检查项1：…" and "检查项1：⚠️ …").
    Items whose text says the data is missing are reported as ``missing`` instead
    of a plain warning/failure, so readers can tell "risk" from "unknown";
    negated wording such as "无数据缺失" / "No missing data" keeps the original status.
    Unmarked items stay ``other`` (never silently treated as passed).
    """
    text = str(item or "").strip()
    status, text = _strip_checklist_status_marker(text)
    text = _CHECKLIST_INDEX_PREFIX_RE.sub("", text, count=1).strip()
    if status is None:
        status, text = _strip_checklist_status_marker(text)
    status = status or "other"
    if status in {"fail", "warn", "other"} and _has_missing_data_hint(text):
        status = "missing"
    return status, text


def group_checklist_items(checklist: Optional[Iterable[Any]]) -> List[Tuple[str, str]]:
    """Classify checklist items and order them risk-first: fail, warn, missing, pass, other."""
    classified = [classify_checklist_item(item) for item in (checklist or [])]
    classified = [(status, text) for status, text in classified if text]
    rank = {status: idx for idx, status in enumerate(_CHECKLIST_STATUS_ORDER)}
    # sorted() is stable, so the original order is kept inside each group.
    return sorted(classified, key=lambda pair: rank.get(pair[0], len(rank)))


def format_checklist_summary(items: Sequence[Tuple[str, str]], labels: Mapping[str, str]) -> str:
    """Build "警示 3 · 缺失 1 · 通过 2" (zero groups omitted)."""
    warn_count = sum(1 for status, _ in items if status in {"fail", "warn"})
    missing_count = sum(1 for status, _ in items if status == "missing")
    pass_count = sum(1 for status, _ in items if status == "pass")
    parts = []
    if warn_count:
        parts.append(f"{labels.get('checklist_warn_label', '警示')} {warn_count}")
    if missing_count:
        parts.append(f"{labels.get('checklist_missing_label', '缺失')} {missing_count}")
    if pass_count:
        parts.append(f"{labels.get('checklist_pass_label', '通过')} {pass_count}")
    return " · ".join(parts)


def format_checklist_item(status: str, text: str) -> str:
    """Render one classified checklist item with a single status icon."""
    icon = CHECKLIST_STATUS_ICONS.get(status)
    return f"{icon} {text}" if icon else text


def build_checklist_markdown_lines(
    checklist: Optional[Iterable[Any]],
    labels: Mapping[str, str],
) -> List[str]:
    """Render the battle-plan checklist as a risk-first grouped Markdown block."""
    items = group_checklist_items(checklist)
    if not items:
        return []
    heading = f"**📋 {labels.get('checklist_heading', '检查清单')}**"
    summary = format_checklist_summary(items, labels)
    lines = [f"{heading} · {summary}" if summary else heading, ""]
    lines.extend(f"- {format_checklist_item(status, text)}" for status, text in items)
    lines.append("")
    return lines


def flagged_checklist_items(checklist: Optional[Iterable[Any]]) -> List[str]:
    """Return cleaned fail/warn/missing items (risk-first) for compact digests."""
    return [
        format_checklist_item(status, text)
        for status, text in group_checklist_items(checklist)
        if status in {"fail", "warn", "missing"}
    ]


def format_attribution_weights_line(
    weight_items: Optional[Iterable[Tuple[str, Any]]],
    labels: Mapping[str, str],
) -> str:
    """Render attribution weights on one line: "技术指标 50% · 新闻舆情 30% · ..."."""
    values = dict(weight_items or [])
    parts = []
    for key, label_key, default_label in _ATTRIBUTION_LABELS:
        if key in values:
            parts.append(f"{labels.get(label_key, default_label)} {values[key]}%")
    return " · ".join(parts)


def _resolve_templates_dir() -> Path:
    """Resolve template directory relative to PyInstaller bundle or project root."""
    config = get_config()
    templates_dir = Path(config.report_templates_dir)
    if templates_dir.is_absolute():
        return templates_dir
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        bundled = Path(bundle_root) / templates_dir
        if bundled.is_dir():
            return bundled
    repo_templates = Path(__file__).resolve().parent.parent.parent / templates_dir
    if bundle_root and not repo_templates.is_dir():
        return Path(bundle_root) / templates_dir
    return repo_templates


from src.services.empty_news import empty_news_disclosure


def render(
    platform: str,
    results: List[AnalysisResult],
    report_date: Optional[str] = None,
    summary_only: bool = False,
    extra_context: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """
    Render report using Jinja2 template.

    Args:
        platform: One of: markdown, wechat, brief
        results: List of AnalysisResult
        report_date: Report date string (default: today)
        summary_only: Whether to output summary only
        extra_context: Additional template context

    Returns:
        Rendered string, or None on error (caller should fallback).
    """
    from datetime import datetime

    try:
        from jinja2 import Environment, FileSystemLoader, select_autoescape
    except ImportError:
        logger.warning("jinja2 not installed, report renderer disabled")
        return None

    if report_date is None:
        report_date = datetime.now().strftime("%Y-%m-%d")

    if not isinstance(platform, str) or not _VALID_PLATFORM_RE.fullmatch(platform):
        logger.debug("Invalid report template platform: %r", platform)
        return None

    templates_dir = _resolve_templates_dir()
    template_name = f"report_{platform}.j2"
    template_path = templates_dir / template_name
    if not template_path.exists():
        logger.debug("Report template not found: %s", template_path)
        return None

    report_language = normalize_report_language(
        (extra_context or {}).get("report_language")
        or next(
            (getattr(result, "report_language", None) for result in results if getattr(result, "report_language", None)),
            None,
        )
        or getattr(get_config(), "report_language", "zh")
    )
    labels = get_report_labels(report_language)

    # Build template context with pre-computed signal levels (sorted by score)
    sorted_results = sorted(results, key=lambda x: x.sentiment_score, reverse=True)
    sorted_enriched = []
    for r in sorted_results:
        display_action = display_action_fields_for_result(
            r,
            report_language=report_language,
        )["action"]
        display_advice = display_operation_advice_for_result(
            r,
            report_language=report_language,
        )
        signal_action = {
            "buy": "buy",
            "add": "buy",
            "hold": "hold",
            "reduce": "reduce",
            "sell": "sell",
            "watch": "watch",
            "avoid": "hold",
            "alert": "sell",
        }.get(display_action, display_action)
        _, se, _ = get_signal_level(signal_action or display_advice, r.sentiment_score, report_language)
        from src.services.candlestick_evidence import format_candlestick_evidence

        rn = get_localized_stock_name(r.name, r.code, report_language)
        sorted_enriched.append({
            "result": r,
            "empty_news_disclosure": empty_news_disclosure(r, report_language),
            "degraded_dimensions_disclosure": _single_line(
                _escape_md(non_news_degraded_dimensions_disclosure(r, report_language))
            ),
            "candlestick_evidence": format_candlestick_evidence(
                getattr(r, "candlestick_patterns", None),
                report_language,
            ),
            "signal_text": display_advice,
            "signal_emoji": se,
            "stock_name": _escape_md(rn),
            "localized_operation_advice": display_advice,
            "localized_trend_prediction": localize_trend_prediction(r.trend_prediction, report_language),
        })

    display_buckets = [
        display_decision_type_for_result(r, report_language=report_language)
        for r in results
    ]
    buy_count = sum(1 for bucket in display_buckets if bucket == "buy")
    sell_count = sum(1 for bucket in display_buckets if bucket == "sell")
    hold_count = len(display_buckets) - buy_count - sell_count
    show_llm_model = bool(getattr(get_config(), "report_show_llm_model", True))
    models_used: List[str] = []
    if show_llm_model:
        for result in results:
            model = normalize_model_used(getattr(result, "model_used", None))
            if model:
                models_used.append(model)
        models_used = list(dict.fromkeys(models_used))

    report_timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def failed_checks(checklist: List[str]) -> List[str]:
        return flagged_checklist_items(checklist)

    def phase_pack_excerpt(result: AnalysisResult) -> str:
        return format_public_phase_pack_excerpt(
            getattr(result, "market_phase_summary", None),
            getattr(result, "analysis_context_pack_overview", None),
            source=getattr(result, "analysis_visibility_source", None) or "evaluator_snapshot",
            report_language=report_language,
        )

    def market_status_line() -> str:
        for source_results in (results or [], sorted_results):
            for result in source_results:
                line = format_public_market_status_line(
                    getattr(result, "market_phase_summary", None),
                    report_language=report_language,
                )
                if line:
                    return line
        return ""

    context: Dict[str, Any] = {
        "report_date": report_date,
        "report_timestamp": report_timestamp,
        "results": sorted_results,
        "enriched": sorted_enriched,  # Sorted by sentiment_score desc
        "summary_only": summary_only,
        "buy_count": buy_count,
        "sell_count": sell_count,
        "hold_count": hold_count,
        "labels": labels,
        "report_language": report_language,
        "models_used": models_used,
        "show_llm_model": show_llm_model,
        "market_status_line": market_status_line(),
        "escape_md": _escape_md,
        "single_line": _single_line,
        "md_cell": _md_cell,
        "clean_sniper": _clean_sniper_value,
        "clean_position": clean_position_value,
        "checklist_lines": lambda checklist: build_checklist_markdown_lines(checklist, labels),
        "attribution_weights_line": lambda weight_items: format_attribution_weights_line(weight_items, labels),
        "failed_checks": failed_checks,
        "phase_pack_excerpt": phase_pack_excerpt,
        "history_by_code": {},
        "get_chip_unavailable_reason": get_chip_unavailable_reason,
        "is_chip_structure_unavailable": is_chip_structure_unavailable,
        "localize_operation_advice": localize_operation_advice,
        "localize_action_label": localize_action_label,
        "localize_trend_prediction": localize_trend_prediction,
        "localize_chip_health": localize_chip_health,
        "localize_strategy_signal": localize_strategy_signal,
        "localize_strategy_skill": localize_strategy_skill,
        "localize_strategy_conflict_description": localize_strategy_conflict_description,
        "localize_strategy_synthesis_summary": localize_strategy_synthesis_summary,
        "localize_consensus_level": localize_consensus_level,
        "localize_conflict_severity": localize_conflict_severity,
        "normalize_strategy_synthesis_payload": normalize_strategy_synthesis_payload,
        "strategy_invalid_opinion_count": strategy_invalid_opinion_count,
        "signal_attribution_has_content": signal_attribution_has_content,
        "signal_attribution_weight_items": signal_attribution_weight_items,
    }
    if extra_context:
        safe_extra_context = dict(extra_context)
        safe_extra_context.pop("labels", None)
        safe_extra_context.pop("report_language", None)
        context.update(safe_extra_context)

    try:
        env = Environment(
            loader=FileSystemLoader(str(templates_dir)),
            autoescape=select_autoescape(default=False),
        )
        template = env.get_template(template_name)
        return template.render(**context)
    except Exception as e:
        logger.warning("Report render failed for %s: %s", template_name, e)
        return None
