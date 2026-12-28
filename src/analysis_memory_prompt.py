# -*- coding: utf-8 -*-
"""Render compact prior-analysis memory for the stock analysis prompt.

The prompt uses only dates, scores, whitelisted actions, numeric price levels
and optional backtest outcomes. Previous model narratives stay out of it.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, List, Optional

from src.agent.memory import AgentMemory, HistoryBacktest, backtest_prompt_fields

logger = logging.getLogger(__name__)

DEFAULT_DAYS = 30
DEFAULT_LIMIT = 3

_STOCK_ACTIONS = frozenset({"buy", "add", "hold", "reduce", "sell", "watch", "avoid", "alert"})
_INDEX_FORM_RE = re.compile(
    r"^(?:(?:sh|sz|csi)\d{6}|\d{6}\.(?:sh|sz|csi))$",
    re.IGNORECASE,
)


def _fmt_price(value: Any) -> Optional[str]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return f"{number:.6f}".rstrip("0").rstrip(".")


def _structured_advice(record: Any) -> Optional[str]:
    """Return only a whitelisted action enum from stored JSON, never model prose."""
    raw = getattr(record, "raw_result", None)
    if isinstance(raw, str) and raw:
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = None
    if not isinstance(raw, dict):
        return None
    for key in ("action", "decision_type"):
        value = str(raw.get(key) or "").strip().lower()
        if key == "action" and value in _STOCK_ACTIONS:
            return value
        if key == "decision_type" and value in {"buy", "hold", "sell"}:
            return value
    return None


def _record_line(record: Any, language: str, outcome: Optional[HistoryBacktest] = None) -> str:
    created_at = getattr(record, "created_at", None)
    date_text = created_at.strftime("%Y-%m-%d") if hasattr(created_at, "strftime") else "unknown"
    parts: List[str] = [date_text]
    score = getattr(record, "sentiment_score", None)
    if score is not None:
        parts.append(f"score={score}")
    advice = _structured_advice(record)
    if advice:
        parts.append(f"advice={advice}")
    for label, attr in (("buy", "ideal_buy"), ("stop", "stop_loss"), ("target", "take_profit")):
        price = _fmt_price(getattr(record, attr, None))
        if price is not None:
            parts.append(f"{label}={price}")
    if outcome:
        parts.extend(backtest_prompt_fields(**outcome.for_signal(advice)))
    return "- " + " | ".join(parts)


def _section_text(lines: List[str], count: int, days: int, language: str) -> str:
    body = "\n".join(lines)
    if language in ("en", "ko"):
        return (
            f"\n\n## 🧠 Prior Analysis Memory\n"
            f"Most recent {count} saved analyses for this stock within {days} days "
            f"(structured fields only):\n\n{body}\n\n"
            "Rules:\n"
            "- Prior analyses are continuity context only, not a buy/sell basis; "
            "base this decision on the latest data.\n"
            "- Do not describe or justify changes from prior advice in the report; "
            "the report must stand on the latest data only.\n"
        )
    return (
        f"\n\n## 🧠 历史分析参考\n"
        f"以下为该股票近 {days} 天内最近 {count} 次已保存分析（仅结构化字段）：\n\n{body}\n\n"
        "使用规则：\n"
        "- 历史记录仅作连续性参考，不构成买卖依据；本次判断必须基于最新数据。\n"
        "- 请勿在报告正文中描述或解释本次与历史建议的变化，报告结论仅基于最新数据。\n"
    )


def _history_code_candidates(code: str) -> List[str]:
    text = str(code or "").strip()
    if not text:
        return []
    try:
        from src.services.history_service import HistoryService

        candidates = HistoryService._history_code_filter_candidates(text)
    except Exception:
        return [text]
    if _INDEX_FORM_RE.match(text):
        # Without a loadable index registry the parser degrades index codes to
        # stocks, so alias expansion would pull in the same-number stock.
        try:
            from src.services.stock_list_parser import (
                ParseStatus,
                default_index_registry,
                parse_analysis_target,
            )

            registry = default_index_registry()
            if len(registry) == 0:
                return [text]
            target = parse_analysis_target(text, registry)
            if target.asset_type == ParseStatus.UNSUPPORTED:
                return [text]
        except Exception:
            return [text]
    return candidates


def build_analysis_memory_section(
    code: str,
    *,
    db: Any = None,
    days: int = DEFAULT_DAYS,
    limit: int = DEFAULT_LIMIT,
    report_language: str = "zh",
    exclude_query_id: Optional[str] = None,
    include_backtest_outcomes: bool = False,
) -> str:
    """Return a prompt section with recent structured analyses, or "" when unavailable."""
    if not code:
        return ""
    language = report_language if report_language in ("en", "ko") else "zh"
    candidates = [c for c in _history_code_candidates(code) if c]
    if not candidates:
        return ""
    try:
        if db is None:
            from src.storage import get_db

            db = get_db()
        records = list(
            db.get_analysis_history(
                code=candidates,
                days=days,
                limit=limit,
                exclude_query_id=exclude_query_id,
            )
        )
        if not records:
            return ""
        outcomes = AgentMemory.load_backtest_outcomes(db, records) if include_backtest_outcomes else {}
        lines = [
            _record_line(record, language, outcomes.get(getattr(record, "id", None)))
            for record in records
        ]
        return _section_text(lines, len(lines), days, language)
    except Exception as exc:
        logger.debug("[AnalysisMemory] skipped due to history lookup error: %s", exc)
        return ""
