# -*- coding: utf-8 -*-
"""Institutional card HTML renderer for Email notifications.

Renders ``DashboardReportViewModel`` or ``MarketReviewViewModel`` through
``templates/email_report.html.j2`` using pure HTML ``<table>`` layouts and
inline styles (no CSS flex/grid/SVG) so mobile (375px) and desktop (680px+)
email clients display 100% of fields with zero horizontal overflow and zero
vertical digit wrapping.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.formatters import extract_market_review_summary_lines

logger = logging.getLogger(__name__)

_HTML_LANG = {"zh": "zh-CN", "en": "en", "ko": "ko"}

_UI_TEXT: Dict[str, Dict[str, str]] = {
    "zh": {
        "eyebrow_dashboard": "决策研报",
        "eyebrow_market": "大盘复盘",
        "market_breadth": "市场宽度与成交",
        "major_indices": "主要指数行情",
        "leading_prefix": "领涨",
        "lagging_prefix": "领跌",
        "market_summary": "复盘要点",
        "overview_strip": "标的决策一览",
        "score_label": "评分",
        "core_conclusion": "核心结论",
        "time_sensitivity": "时效性",
        "risk_alerts": "风险警报",
        "battle_levels": "作战点位",
        "position_discipline": "仓位与执行纪律",
        "suggested_position": "建议仓位",
        "entry_plan": "建仓策略",
        "risk_control": "风控策略",
        "no_position": "空仓者",
        "has_position": "持仓者",
        "signal_attribution": "信号归因分析",
        "strongest_bull": "最强看多",
        "strongest_bear": "最强看空",
        "checklist": "检查清单",
        "market_and_tech": "当日行情与技术透视",
        "intel_and_catalysts": "催化与情报",
        "catalysts": "利好催化",
        "financials": "财务与股东回报",
        "related_boards": "关联板块",
        "data_sources": "数据来源",
        "buy_pill": "买入",
        "hold_pill": "观望",
        "sell_pill": "卖出",
        "alert_pill": "预警",
        "generated_at": "生成时间",
        "analysis_model": "分析模型",
    },
    "en": {
        "eyebrow_dashboard": "DECISION BRIEF",
        "eyebrow_market": "MARKET RECAP",
        "market_breadth": "Market Breadth & Turnover",
        "major_indices": "Major Indices",
        "leading_prefix": "Leading ",
        "lagging_prefix": "Lagging ",
        "market_summary": "Session Takeaways",
        "overview_strip": "Watchlist Overview",
        "score_label": "Score",
        "core_conclusion": "Core Thesis",
        "time_sensitivity": "Horizon",
        "risk_alerts": "Risk Alerts",
        "battle_levels": "Execution Levels",
        "position_discipline": "Position & Risk Discipline",
        "suggested_position": "Position",
        "entry_plan": "Entry Plan",
        "risk_control": "Risk Control",
        "no_position": "No Position",
        "has_position": "Holding",
        "signal_attribution": "Signal Attribution",
        "strongest_bull": "Strongest Bullish",
        "strongest_bear": "Strongest Bearish",
        "checklist": "Checklist",
        "market_and_tech": "Market Snapshot & Technicals",
        "intel_and_catalysts": "Catalysts & Intel",
        "catalysts": "Positive Catalysts",
        "financials": "Financials & Dividends",
        "related_boards": "Related Boards",
        "data_sources": "Data Sources",
        "buy_pill": "Buy",
        "hold_pill": "Watch",
        "sell_pill": "Sell",
        "alert_pill": "Alerts",
        "generated_at": "Generated",
        "analysis_model": "Model",
    },
    "ko": {
        "eyebrow_dashboard": "의사결정 리포트",
        "eyebrow_market": "시황 리뷰",
        "market_breadth": "시장 폭 및 거래대금",
        "major_indices": "주요 지수",
        "leading_prefix": "강세 ",
        "lagging_prefix": "약세 ",
        "market_summary": "시황 요약",
        "overview_strip": "종목 요약",
        "score_label": "점수",
        "core_conclusion": "핵심 결론",
        "time_sensitivity": "유효 기간",
        "risk_alerts": "리스크 경보",
        "battle_levels": "매매 가격대",
        "position_discipline": "포지션 및 리스크 관리",
        "suggested_position": "권장 비중",
        "entry_plan": "진입 전략",
        "risk_control": "리스크 관리",
        "no_position": "미보유",
        "has_position": "보유 중",
        "signal_attribution": "신호 기여도",
        "strongest_bull": "최강 강세 신호",
        "strongest_bear": "최강 약세 신호",
        "checklist": "체크리스트",
        "market_and_tech": "시세 스냅샷 및 기술 지표",
        "intel_and_catalysts": "촉매 및 뉴스",
        "catalysts": "긍정 촉매",
        "financials": "재무 및 배당",
        "related_boards": "관련 섹터",
        "data_sources": "데이터 출처",
        "buy_pill": "매수",
        "hold_pill": "관망",
        "sell_pill": "매도",
        "alert_pill": "경보",
        "generated_at": "생성 시각",
        "analysis_model": "분석 모델",
    },
}

_WEIGHT_BAR_COLORS = ("#2563eb", "#0891b2", "#7c3aed", "#d97706", "#059669")


def _pair_items(items: Sequence[Any]) -> List[Tuple[Any, Optional[Any]]]:
    seq = list(items)
    pairs: List[Tuple[Any, Optional[Any]]] = []
    for i in range(0, len(seq), 2):
        left = seq[i]
        right = seq[i + 1] if i + 1 < len(seq) else None
        pairs.append((left, right))
    return pairs


def _split_short_and_long_metrics(items: Sequence[Any], *, max_short_len: int = 16) -> Tuple[List[Any], List[Any]]:
    short_items: List[Any] = []
    long_items: List[Any] = []
    for m in items:
        val = str(getattr(m, "value", "") or "")
        lbl = str(getattr(m, "label", "") or "")
        if len(val) > max_short_len or len(lbl) + len(val) > 22:
            long_items.append(m)
        else:
            short_items.append(m)
    return short_items, long_items


def _tone_fg(tone: str) -> str:
    return {
        "up": "#dc2626",
        "down": "#059669",
        "warn": "#d97706",
        "flat": "#475569",
    }.get((tone or "").lower(), "#0f172a")


def _tone_bg(tone: str) -> str:
    return {
        "up": "#fee2e2",
        "down": "#d1fae5",
        "warn": "#fef3c7",
        "flat": "#f1f5f9",
    }.get((tone or "").lower(), "#f1f5f9")


def _action_accent(tone: str) -> str:
    return {
        "buy": "#059669",
        "sell": "#dc2626",
        "alert": "#dc2626",
        "hold": "#d97706",
    }.get((tone or "").lower(), "#2563eb")


def _action_bg(tone: str) -> str:
    return {
        "buy": "#d1fae5",
        "sell": "#fee2e2",
        "alert": "#fee2e2",
        "hold": "#fef3c7",
    }.get((tone or "").lower(), "#e0f2fe")


def _action_fg(tone: str) -> str:
    return {
        "buy": "#065f46",
        "sell": "#991b1b",
        "alert": "#991b1b",
        "hold": "#92400e",
    }.get((tone or "").lower(), "#075985")


def _sniper_bg(tone: str) -> str:
    return {
        "buy": "#ecfdf5",
        "secondary": "#eff6ff",
        "stop": "#fef2f2",
        "target": "#fffbeb",
    }.get((tone or "").lower(), "#f8fafc")


def _sniper_fg(tone: str) -> str:
    return {
        "buy": "#047857",
        "secondary": "#1d4ed8",
        "stop": "#dc2626",
        "target": "#b45309",
    }.get((tone or "").lower(), "#334155")


def _sniper_border(tone: str) -> str:
    if (tone or "").lower() == "stop":
        return "2px solid #dc2626"
    return {
        "buy": "1px solid #a7f3d0",
        "secondary": "1px solid #bfdbfe",
        "target": "1px solid #fde68a",
    }.get((tone or "").lower(), "1px solid #e2e8f0")


def _check_bg(status: str) -> str:
    return {
        "fail": "#fef2f2",
        "warn": "#fffbeb",
        "missing": "#f8fafc",
        "pass": "#ecfdf5",
    }.get((status or "").lower(), "#f8fafc")


def _check_fg(status: str) -> str:
    return {
        "fail": "#991b1b",
        "warn": "#92400e",
        "missing": "#475569",
        "pass": "#065f46",
    }.get((status or "").lower(), "#334155")


def _weight_color(index: int) -> str:
    return _WEIGHT_BAR_COLORS[index % len(_WEIGHT_BAR_COLORS)]


def _prepare_market_review(mv: Any) -> Dict[str, Any]:
    raw_indices = list(getattr(mv, "indices", ()) or ())
    indices = []
    for idx in raw_indices:
        extras = getattr(idx, "extras", ()) or ()
        extras_line = " · ".join(
            f"{m.label} {m.value}" for m in extras if getattr(m, "value", "")
        )
        indices.append({
            "name": getattr(idx, "name", ""),
            "code": getattr(idx, "code", ""),
            "close": getattr(idx, "close", ""),
            "change_pct": getattr(idx, "change_pct", ""),
            "tone": getattr(idx, "tone", "neutral"),
            "extras_line": extras_line,
        })
    breadth = list(getattr(mv, "breadth", ()) or ())
    leading_boards = list(getattr(mv, "leading_boards", ()) or ())
    lagging_boards = list(getattr(mv, "lagging_boards", ()) or ())
    title = getattr(mv, "title", "")
    return {
        "title": title,
        "indices": indices,
        "breadth": breadth,
        "breadth_pairs": _pair_items(breadth),
        "leading_boards": leading_boards,
        "lagging_boards": lagging_boards,
        "board_kind_label": getattr(mv, "board_kind_label", "") or "板块",
        "summary_lines": extract_market_review_summary_lines(
            getattr(mv, "summary_markdown", "") or "",
            skip_title=title,
            has_structured_indices=bool(indices),
            has_structured_boards=bool(leading_boards or lagging_boards),
            structured_indices=raw_indices,
            structured_boards=leading_boards + lagging_boards,
        ),
    }


def _prepare_stock(s: Any) -> Dict[str, Any]:
    sniper_levels = list(getattr(s, "sniper_levels", ()) or ())
    snapshot_items = list(getattr(s, "snapshot_items", ()) or ())
    technicals = list(getattr(s, "technicals", ()) or ())
    kpi_short, kpi_full = _split_short_and_long_metrics(snapshot_items + technicals)
    financials = list(getattr(s, "financials", ()) or ()) + list(getattr(s, "dividend", ()) or ())
    fin_short, fin_full = _split_short_and_long_metrics(financials)
    return {
        "code": getattr(s, "code", ""),
        "name": getattr(s, "name", ""),
        "tone": getattr(s, "tone", "hold"),
        "signal_text": getattr(s, "signal_text", ""),
        "sentiment_score": getattr(s, "sentiment_score", None),
        "trend_prediction": getattr(s, "trend_prediction", ""),
        "current_price": getattr(s, "current_price", ""),
        "change_pct": getattr(s, "change_pct", ""),
        "change_tone": getattr(s, "change_tone", "flat"),
        "one_sentence": getattr(s, "one_sentence", ""),
        "time_sensitivity": getattr(s, "time_sensitivity", ""),
        "risk_alerts": list(getattr(s, "risk_alerts", ()) or ()),
        "catalysts": list(getattr(s, "catalysts", ()) or ()),
        "has_urgent_risk": bool(getattr(s, "has_urgent_risk", False)),
        "position_no": getattr(s, "position_no", ""),
        "position_has": getattr(s, "position_has", ""),
        "sniper_pairs": _pair_items(sniper_levels),
        "position_size": getattr(s, "position_size", ""),
        "entry_plan": getattr(s, "entry_plan", ""),
        "risk_control": getattr(s, "risk_control", ""),
        "checklist": getattr(s, "checklist", None),
        "attribution": getattr(s, "attribution", None),
        "kpi_pairs": _pair_items(kpi_short),
        "kpi_full_rows": kpi_full,
        "news_items": list(getattr(s, "news_items", ()) or ()),
        "financial_pairs": _pair_items(fin_short),
        "financial_full_rows": fin_full,
        "sectors": list(getattr(s, "sectors", ()) or ()),
        "data_sources": getattr(s, "data_sources", ""),
        "empty_news_disclosure": getattr(s, "empty_news_disclosure", ""),
        "context_sections": list(getattr(s, "context_sections", ()) or ()),
    }


def _resolve_templates_dir() -> Path:
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        bundled = Path(bundle_root) / "templates"
        if bundled.is_dir():
            return bundled
    repo_templates = Path(__file__).resolve().parent.parent.parent / "templates"
    if bundle_root and not repo_templates.is_dir():
        return Path(bundle_root) / "templates"
    return repo_templates


def render_email_card_html(viewmodel: Any) -> Optional[str]:
    """Render a ``DashboardReportViewModel`` or ``MarketReviewViewModel`` to rich card HTML.

    Returns ``None`` if Jinja2 or the template is unavailable so callers can
    seamlessly fall back to ``markdown_to_html_document``.
    """
    if viewmodel is None:
        return None
    try:
        from jinja2 import Environment, FileSystemLoader, select_autoescape
    except ImportError:
        logger.warning("jinja2 not installed; falling back to markdown_to_html_document")
        return None

    templates_dir = _resolve_templates_dir()
    template_path = templates_dir / "email_report.html.j2"
    if not template_path.is_file():
        logger.warning("Email card template missing: %s", template_path)
        return None

    lang = str(getattr(viewmodel, "report_language", "zh") or "zh").strip().lower()
    if lang not in _UI_TEXT:
        lang = "zh"
    ui = _UI_TEXT[lang]

    is_dashboard = hasattr(viewmodel, "stocks")
    market_review_vm = getattr(viewmodel, "market_review", None) if is_dashboard else viewmodel
    market_review = _prepare_market_review(market_review_vm) if market_review_vm is not None else None
    stocks = [_prepare_stock(s) for s in (getattr(viewmodel, "stocks", ()) or ())] if is_dashboard else []

    hero_badges: List[Dict[str, str]] = []
    if is_dashboard:
        buy_n = int(getattr(viewmodel, "buy_count", 0) or 0)
        hold_n = int(getattr(viewmodel, "hold_count", 0) or 0)
        sell_n = int(getattr(viewmodel, "sell_count", 0) or 0)
        alert_n = int(getattr(viewmodel, "alert_count", 0) or 0)
        if buy_n > 0:
            hero_badges.append({"text": f"{ui['buy_pill']} {buy_n}", "bg": "#065f46", "fg": "#ecfdf5"})
        if hold_n > 0:
            hero_badges.append({"text": f"{ui['hold_pill']} {hold_n}", "bg": "#92400e", "fg": "#fffbeb"})
        if sell_n > 0:
            hero_badges.append({"text": f"{ui['sell_pill']} {sell_n}", "bg": "#991b1b", "fg": "#fef2f2"})
        if alert_n > 0:
            hero_badges.append({"text": f"⚠ {ui['alert_pill']} {alert_n}", "bg": "#7f1d1d", "fg": "#fecaca"})

    report_date = str(getattr(viewmodel, "report_date", "") or "")
    market_status_line = str(getattr(viewmodel, "market_status_line", "") or "") if is_dashboard else ""
    hero_subtitle = " · ".join(p for p in (report_date, market_status_line) if p)

    footer_parts: List[str] = []
    generated_at = str(getattr(viewmodel, "generated_at", "") or "")
    if generated_at:
        footer_parts.append(f"{ui['generated_at']}: {generated_at}")
    models_used = list(getattr(viewmodel, "models_used", ()) or ())
    if models_used:
        footer_parts.append(f"{ui['analysis_model']}: {', '.join(models_used)}")

    context: Dict[str, Any] = {
        "html_lang": _HTML_LANG.get(lang, "zh-CN"),
        "doc_title": str(getattr(viewmodel, "title", "") or f"{report_date} {ui['eyebrow_dashboard']}"),
        "hero_eyebrow": ui["eyebrow_dashboard"] if is_dashboard else ui["eyebrow_market"],
        "hero_subtitle": hero_subtitle,
        "hero_badges": hero_badges,
        "market_review": market_review,
        "stocks": stocks,
        "summary_only": bool(getattr(viewmodel, "summary_only", False)) if is_dashboard else False,
        "footer_meta": " · ".join(footer_parts),
        "disclaimer": str(getattr(viewmodel, "disclaimer", "") or ""),
        "ui": ui,
        "tone_fg": _tone_fg,
        "tone_bg": _tone_bg,
        "action_accent": _action_accent,
        "action_bg": _action_bg,
        "action_fg": _action_fg,
        "sniper_bg": _sniper_bg,
        "sniper_fg": _sniper_fg,
        "sniper_border": _sniper_border,
        "check_bg": _check_bg,
        "check_fg": _check_fg,
        "weight_color": _weight_color,
    }

    try:
        env = Environment(
            loader=FileSystemLoader(str(templates_dir)),
            autoescape=select_autoescape(["html", "j2"]),
            trim_blocks=True,
            lstrip_blocks=True,
        )
        template = env.get_template("email_report.html.j2")
        return template.render(**context)
    except Exception as exc:
        logger.warning("Email card HTML render failed: %s", exc)
        return None
