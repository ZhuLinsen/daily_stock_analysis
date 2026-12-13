# -*- coding: utf-8 -*-
"""Canonical validation, extraction, localization, and safe formatting for candlestick evidence (Issue #2783)."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from src.core.candlestick_patterns import (
    PATTERN_CATALOG,
    REPORT_MAX_PATTERNS,
    REPORT_PATTERN_ID_SET,
    parse_strict_iso_date,
)
from src.report_language import normalize_report_language

_CANONICAL_KEYS = frozenset({"pattern_id", "direction", "strength", "confirmed_date"})
_STRENGTH_RANK: Dict[str, int] = {"strong": 3, "medium": 2, "weak": 1}

_DIRECTION_LABELS: Dict[str, Dict[str, str]] = {
    "zh": {"bullish": "偏多", "bearish": "偏空"},
    "en": {"bullish": "Bullish", "bearish": "Bearish"},
    "ko": {"bullish": "상승 우세", "bearish": "하락 우세"},
}

_PROMPT_DIRECTION_LABELS: Dict[str, Dict[str, str]] = {
    "zh": {"bullish": "偏多", "bearish": "偏空"},
    "en": {"bullish": "bullish", "bearish": "bearish"},
    "ko": {"bullish": "상승 우세", "bearish": "하락 우세"},
}

_PROMPT_STRENGTH_LABELS: Dict[str, Dict[str, str]] = {
    "zh": {"strong": "强", "medium": "中"},
    "en": {"strong": "strong", "medium": "medium"},
    "ko": {"strong": "강함", "medium": "보통"},
}

_PROMPT_HEADINGS: Dict[str, str] = {
    "zh": "#### 近期已确认 K 线形态",
    "en": "#### Recently confirmed candlestick patterns",
    "ko": "#### 최근 확정된 캔들 패턴",
}

_PROMPT_FOOTERS: Dict[str, str] = {
    "zh": "仅作为辅助技术证据。请结合趋势、量能和风险综合判断，不得仅凭形态给出买卖建议。",
    "en": "Use as supplementary technical evidence alongside trend, volume, and risk. Do not derive a trading recommendation from a pattern alone.",
    "ko": "보조 기술적 근거로만 활용하고 추세, 거래량, 위험을 함께 고려하세요. 패턴만으로 매매를 권고하지 마세요.",
}


def normalize_candlestick_patterns(
    value: Any,
    *,
    max_patterns: int = REPORT_MAX_PATTERNS,
) -> List[Dict[str, str]]:
    """Validate and normalize canonical 4-field candlestick evidence.

    Accepts only lists/tuples of strict 4-key mappings whose ``pattern_id`` is in
    ``REPORT_PATTERN_ID_SET``, whose ``direction`` and ``strength`` match the static
    catalog, and whose ``confirmed_date`` is a valid strict ISO ``YYYY-MM-DD`` string.
    Malformed entries are dropped individually; valid entries are deduplicated by
    latest date per ``pattern_id``, deterministically ranked, and capped.
    """
    if not isinstance(value, (list, tuple)):
        return []

    best_by_id: Dict[str, Dict[str, str]] = {}
    for item in value:
        if not isinstance(item, Mapping):
            continue
        if set(item.keys()) != _CANONICAL_KEYS:
            continue
        pid = item.get("pattern_id")
        direction = item.get("direction")
        strength = item.get("strength")
        confirmed_date = item.get("confirmed_date")
        if (
            not isinstance(pid, str)
            or pid not in REPORT_PATTERN_ID_SET
            or not isinstance(direction, str)
            or not isinstance(strength, str)
            or not isinstance(confirmed_date, str)
        ):
            continue
        spec = PATTERN_CATALOG[pid]
        if direction != spec.direction or strength != spec.strength:
            continue
        if parse_strict_iso_date(confirmed_date) is None:
            continue

        canonical = {
            "pattern_id": pid,
            "direction": spec.direction,
            "strength": spec.strength,
            "confirmed_date": confirmed_date,
        }
        existing = best_by_id.get(pid)
        if existing is None or confirmed_date > existing["confirmed_date"]:
            best_by_id[pid] = canonical

    if not best_by_id:
        return []

    ranked = sorted(
        best_by_id.values(),
        key=lambda rec: (
            # Descending ISO YYYY-MM-DD date string via negated ordinal
            -parse_strict_iso_date(rec["confirmed_date"]).toordinal(),  # type: ignore[union-attr]
            -_STRENGTH_RANK.get(rec["strength"], 0),
            -PATTERN_CATALOG[rec["pattern_id"]].formation_rank,
            rec["pattern_id"],
        ),
    )
    limit = max(0, int(max_patterns))
    return [dict(rec) for rec in ranked[:limit]]


def _nested_mapping(mapping: Any, *keys: str) -> Optional[Mapping[str, Any]]:
    cur = mapping
    for key in keys:
        if not isinstance(cur, Mapping):
            return None
        cur = cur.get(key)
    return cur if isinstance(cur, Mapping) else None


def extract_candlestick_patterns(
    raw_result: Any = None,
    context_snapshot: Any = None,
    *,
    fallback_raw_result: Any = None,
    fallback_details: Any = None,
    max_patterns: int = REPORT_MAX_PATTERNS,
) -> List[Dict[str, str]]:
    """Extract validated canonical candlestick patterns across persisted report containers.

    Precedence (using explicit key presence):
    1. ``raw_result["candlestick_patterns"]``
    2. ``fallback_raw_result["candlestick_patterns"]``
    3. ``context_snapshot["enhanced_context"]["trend_analysis"]["candlestick_patterns"]``
    4. ``context_snapshot["enhanced_context"]["trend_result"]["candlestick_patterns"]``
    5. ``fallback_details["candlestick_patterns"]``

    An explicitly present empty, null, or malformed canonical field in a higher-precedence
    container is authoritative absence and never falls back to older snapshot evidence.
    """
    candidates: List[Optional[Mapping[str, Any]]] = [
        raw_result if isinstance(raw_result, Mapping) else None,
        fallback_raw_result if isinstance(fallback_raw_result, Mapping) else None,
        _nested_mapping(context_snapshot, "enhanced_context", "trend_analysis"),
        _nested_mapping(context_snapshot, "enhanced_context", "trend_result"),
        fallback_details if isinstance(fallback_details, Mapping) else None,
    ]

    for container in candidates:
        if container is not None and "candlestick_patterns" in container:
            return normalize_candlestick_patterns(
                container.get("candlestick_patterns"),
                max_patterns=max_patterns,
            )
    return []


def format_candlestick_evidence(
    patterns: Any,
    report_language: Optional[str] = None,
) -> str:
    """Format validated candlestick evidence into a single neutral compact line.

    Returns ``""`` when empty or invalid. All displayed text comes exclusively
    from the static pattern catalog.
    """
    rows = candlestick_display_rows(patterns, report_language)
    return " / ".join(f"{name} · {day} · {label}" for name, day, label, _ in rows)


def candlestick_display_rows(
    patterns: Any,
    report_language: Optional[str] = None,
) -> list[tuple[str, str, str, str]]:
    """Return localized display fields and the validated direction for each row."""
    normalized = normalize_candlestick_patterns(patterns)
    lang = normalize_report_language(report_language)
    dir_map = _DIRECTION_LABELS.get(lang, _DIRECTION_LABELS["zh"])
    rows = []
    for item in normalized:
        spec = PATTERN_CATALOG[item["pattern_id"]]
        name = spec.names.get(lang, spec.names["zh"])
        direction_label = dir_map.get(spec.direction, spec.direction)
        rows.append((name, item["confirmed_date"], direction_label, spec.direction))
    return rows


def format_candlestick_prompt_section(
    patterns: Any,
    report_language: Optional[str] = None,
) -> str:
    """Format validated candlestick evidence for LLM prompt injection (zh / en / ko).

    Returns ``""`` when empty or invalid. Never interpolates untrusted text.
    """
    normalized = normalize_candlestick_patterns(patterns)
    if not normalized:
        return ""

    lang = normalize_report_language(report_language)
    heading = _PROMPT_HEADINGS.get(lang, _PROMPT_HEADINGS["zh"])
    footer = _PROMPT_FOOTERS.get(lang, _PROMPT_FOOTERS["zh"])
    dir_map = _PROMPT_DIRECTION_LABELS.get(lang, _PROMPT_DIRECTION_LABELS["zh"])
    str_map = _PROMPT_STRENGTH_LABELS.get(lang, _PROMPT_STRENGTH_LABELS["zh"])

    lines: List[str] = ["", heading]
    for item in normalized:
        spec = PATTERN_CATALOG[item["pattern_id"]]
        name = spec.names.get(lang, spec.names["zh"])
        desc = spec.descriptions.get(lang, spec.descriptions["zh"])
        d_label = dir_map.get(spec.direction, spec.direction)
        s_label = str_map.get(spec.strength, spec.strength)
        if lang == "zh":
            lines.append(f"- {item['confirmed_date']} {name}（{d_label}，{s_label}）")
        else:
            lines.append(f"- {item['confirmed_date']} {name} ({d_label}, {s_label})")
        lines.append(f"  {desc}")

    lines.append("")
    lines.append(footer)
    lines.append("")
    return "\n".join(lines)


def sanitize_candlestick_payload(payload: Any) -> Any:
    """Return a non-mutating path-shallow copy of echoed raw_result / context_snapshot.

    Uses shallow path-only copying (never ``copy.deepcopy``) so deeply nested
    malformed JSON payloads can never trigger ``RecursionError``.
    Preserves an explicitly present empty canonical ``candlestick_patterns`` key as ``[]``
    so re-projecting never resurrects stale snapshot evidence, while stripping
    malformed entries and unauthorized ``dashboard`` copies.
    """
    if not isinstance(payload, Mapping):
        return payload

    cleaned: Dict[str, Any] = dict(payload)

    def _clean_container(container: Mapping[str, Any], *, preserve_empty: bool) -> Dict[str, Any]:
        copied = dict(container)
        if "candlestick_patterns" in copied:
            valid = normalize_candlestick_patterns(copied.get("candlestick_patterns"))
            if valid:
                copied["candlestick_patterns"] = valid
            elif preserve_empty:
                copied["candlestick_patterns"] = []
            else:
                copied.pop("candlestick_patterns", None)
        return copied

    if "candlestick_patterns" in cleaned:
        cleaned = _clean_container(cleaned, preserve_empty=True)

    # Strip unauthorized dashboard copies if present (path-shallow copy only).
    dashboard = cleaned.get("dashboard")
    if isinstance(dashboard, Mapping):
        dash_copy: Optional[Dict[str, Any]] = None
        if "candlestick_patterns" in dashboard:
            dash_copy = dict(dashboard)
            dash_copy.pop("candlestick_patterns", None)
        data_persp = dashboard.get("data_perspective")
        if isinstance(data_persp, Mapping) and "candlestick_patterns" in data_persp:
            if dash_copy is None:
                dash_copy = dict(dashboard)
            dp_copy = dict(data_persp)
            dp_copy.pop("candlestick_patterns", None)
            dash_copy["data_perspective"] = dp_copy
        if dash_copy is not None:
            cleaned["dashboard"] = dash_copy

    enhanced = cleaned.get("enhanced_context")
    if isinstance(enhanced, Mapping):
        enh_copy: Optional[Dict[str, Any]] = None
        for key in ("trend_analysis", "trend_result"):
            sub = enhanced.get(key)
            if isinstance(sub, Mapping) and "candlestick_patterns" in sub:
                if enh_copy is None:
                    enh_copy = dict(enhanced)
                enh_copy[key] = _clean_container(sub, preserve_empty=True)
        if enh_copy is not None:
            cleaned["enhanced_context"] = enh_copy

    return cleaned
