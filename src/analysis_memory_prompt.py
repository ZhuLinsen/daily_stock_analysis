# -*- coding: utf-8 -*-
"""Render compact prior-analysis memory for the stock analysis prompt.

Only structured fields (date, score, advice, price levels) are injected so a
previous LLM narrative cannot anchor or leak into the new analysis.
"""

from __future__ import annotations

import logging
from typing import Any, List, Optional

logger = logging.getLogger(__name__)

DEFAULT_DAYS = 30
DEFAULT_LIMIT = 3


def _fmt_price(value: Any) -> Optional[str]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return f"{number:.2f}"


def _record_line(record: Any, language: str) -> str:
    created_at = getattr(record, "created_at", None)
    date_text = created_at.strftime("%Y-%m-%d") if hasattr(created_at, "strftime") else "unknown"
    parts: List[str] = [date_text]
    score = getattr(record, "sentiment_score", None)
    if score is not None:
        parts.append(f"score={score}")
    advice = str(getattr(record, "operation_advice", "") or "").strip()
    if advice:
        parts.append(f"advice={advice}")
    for label, attr in (("buy", "ideal_buy"), ("stop", "stop_loss"), ("target", "take_profit")):
        price = _fmt_price(getattr(record, attr, None))
        if price is not None:
            parts.append(f"{label}={price}")
    prefix = "- " if language in ("en", "ko") else "- "
    return prefix + " | ".join(parts)


def _section_text(lines: List[str], days: int, limit: int, language: str) -> str:
    body = "\n".join(lines)
    if language in ("en", "ko"):
        return (
            f"\n\n## 🧠 Prior Analysis Memory\n"
            f"Most recent {limit} saved analyses for this stock within {days} days "
            f"(structured fields only):\n\n{body}\n\n"
            "Rules:\n"
            "- Prior analyses are continuity context only, not a buy/sell basis; "
            "base this decision on the latest data.\n"
            "- If this conclusion clearly differs from the latest prior analysis, "
            "explain the change in risk alerts or the analysis summary.\n"
        )
    return (
        f"\n\n## 🧠 历史分析参考\n"
        f"以下为该股票近 {days} 天内最近 {limit} 次已保存分析（仅结构化字段）：\n\n{body}\n\n"
        "使用规则：\n"
        "- 历史记录仅作连续性参考，不构成买卖依据；本次判断必须基于最新数据。\n"
        "- 若本次结论与最近一次明显不同，必须在风险提示或分析摘要中说明变化原因。\n"
    )


def build_analysis_memory_section(
    code: str,
    *,
    db: Any = None,
    days: int = DEFAULT_DAYS,
    limit: int = DEFAULT_LIMIT,
    report_language: str = "zh",
    exclude_query_id: Optional[str] = None,
) -> str:
    """Return a prompt section with recent structured analyses, or "" when unavailable."""
    if not code:
        return ""
    language = report_language if report_language in ("en", "ko") else "zh"
    try:
        if db is None:
            from src.storage import get_db

            db = get_db()
        records = list(
            db.get_analysis_history(code=code, days=days, limit=limit + 1 if exclude_query_id else limit)
        )
        if exclude_query_id:
            records = [
                record for record in records
                if getattr(record, "query_id", None) != exclude_query_id
            ]
        records = records[:limit]
        if not records:
            return ""
        lines = [_record_line(record, language) for record in records]
        return _section_text(lines, days, limit, language)
    except Exception as exc:
        logger.debug("[AnalysisMemory] skipped due to history lookup error: %s", exc)
        return ""
