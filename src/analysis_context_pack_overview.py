# -*- coding: utf-8 -*-
"""Low-sensitivity public overview for Issue #1389 AnalysisContextPack P4."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Dict, List, Optional

from src.analysis_context_pack_prompt import (
    SENSITIVE_MARKERS,
    analysis_context_pack_to_dict,
    get_analysis_context_pack_block_labels,
    iter_analysis_context_pack_block_keys,
)
from src.market_phase_summary import MARKET_PHASE_SUMMARY_KEY
from src.report_language import SUPPORTED_REPORT_LANGUAGES, normalize_report_language
from src.schemas.analysis_context_pack import ContextFieldStatus
from src.services.stock_list_parser import ParseStatus, parse_analysis_target


ANALYSIS_CONTEXT_PACK_OVERVIEW_KEY = "analysis_context_pack_overview"
_CN_ETF_PREFIXES = ("51", "52", "56", "58", "15", "16", "18")
_ALL_STATUSES = tuple(status.value for status in ContextFieldStatus)
_DATA_QUALITY_BLOCK_KEYS = {"quote", "daily_bars", "technical", "news", "fundamentals", "chip"}
_DEGRADED_DISPLAY_STATUSES = frozenset({"fetch_failed", "missing", "partial"})
_NON_NEWS_DIMENSION_ORDER = (
    "quote",
    "daily_bars",
    "technical",
    "fundamentals",
    "capital_flow",
    "chip",
    "portfolio",
)
_NON_NEWS_DIMENSION_LABELS: Dict[str, Dict[str, str]] = {
    "zh": {
        "quote": "行情",
        "daily_bars": "日线",
        "technical": "技术",
        "fundamentals": "基本面",
        "capital_flow": "资金流",
        "chip": "筹码",
        "portfolio": "持仓",
    },
    "en": {
        "quote": "quote",
        "daily_bars": "daily bars",
        "technical": "technical",
        "fundamentals": "fundamentals",
        "capital_flow": "capital flow",
        "chip": "chip",
        "portfolio": "portfolio",
    },
    "ko": {
        "quote": "시세",
        "daily_bars": "일봉",
        "technical": "기술",
        "fundamentals": "펀더멘털",
        "capital_flow": "자금 흐름",
        "chip": "매물대",
        "portfolio": "포트폴리오",
    },
}
_DEGRADED_STATUS_LABELS: Dict[str, Dict[str, str]] = {
    "zh": {
        "timed_out": "超时",
        "fetch_failed": "获取失败",
        "missing": "缺失",
        "partial": "部分缺失",
    },
    "en": {
        "timed_out": "timed out",
        "fetch_failed": "fetch failed",
        "missing": "missing",
        "partial": "partial",
    },
    "ko": {
        "timed_out": "시간 초과",
        "fetch_failed": "수집 실패",
        "missing": "누락",
        "partial": "부분 누락",
    },
}
_DEGRADED_LINE_TEMPLATES: Dict[str, str] = {
    "zh": "⚠️ 部分数据维度受限：{items}，以下结论仅基于已获取数据。",
    "en": "⚠️ Degraded data dimensions: {items}; conclusions below reflect available data only.",
    "ko": "⚠️ 일부 데이터 차원 제한: {items} — 아래 결론은 확보된 데이터만 반영했습니다.",
}
if (
    set(_NON_NEWS_DIMENSION_LABELS) != set(SUPPORTED_REPORT_LANGUAGES)
    or set(_DEGRADED_STATUS_LABELS) != set(SUPPORTED_REPORT_LANGUAGES)
    or set(_DEGRADED_LINE_TEMPLATES) != set(SUPPORTED_REPORT_LANGUAGES)
):
    raise RuntimeError(
        "Non-news degraded dimension disclosures must cover every SUPPORTED_REPORT_LANGUAGES value"
    )
logger = logging.getLogger(__name__)


def render_analysis_context_pack_overview(
    pack: Any,
    *,
    report_language: str = "zh",
) -> Optional[Dict[str, Any]]:
    """Project an AnalysisContextPack into a public, low-sensitivity overview."""
    try:
        payload = analysis_context_pack_to_dict(pack)
        subject = payload.get("subject")
        blocks = payload.get("blocks")
        if not isinstance(subject, Mapping) or not isinstance(blocks, Mapping):
            return None

        labels = get_analysis_context_pack_block_labels(report_language)
        overview_blocks: List[Dict[str, Any]] = []
        counts = {status: 0 for status in _ALL_STATUSES}

        for key in iter_analysis_context_pack_block_keys(blocks):
            block = blocks.get(key)
            if not isinstance(block, Mapping):
                continue
            status = _safe_status(block.get("status"))
            if status is None:
                continue

            counts[status] += 1
            overview_blocks.append(
                {
                    "key": _safe_text(key),
                    "label": labels.get(key, _safe_text(key)),
                    "status": status,
                    "source": _first_non_empty(
                        block.get("source"),
                        _first_item_field(block.get("items"), "source"),
                    ),
                    **_public_timestamps(block),
                    "warnings": _list_strings(block.get("warnings")),
                    "missing_reasons": _item_missing_reasons(block.get("items")),
                }
            )

        if not overview_blocks:
            return None

        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), Mapping) else {}
        return {
            "pack_version": _safe_text(payload.get("pack_version")) or "1.0",
            "created_at": _safe_text(payload.get("created_at")) or None,
            "subject": {
                "code": _safe_text(subject.get("code")),
                "stock_name": _safe_text(subject.get("stock_name")) or None,
                "market": _safe_text(subject.get("market")) or None,
            },
            "blocks": overview_blocks,
            "counts": counts,
            "data_quality": _sanitize_data_quality(payload.get("data_quality")),
            "warnings": _list_strings(_nested(payload, "data_quality", "warnings")),
            "metadata": {
                "trigger_source": _safe_text(metadata.get("trigger_source")) or None,
                "news_result_count": _safe_int(metadata.get("news_result_count")),
            },
        }
    except Exception as exc:
        logger.debug("render analysis context pack overview failed: %s", exc, exc_info=True)
        return None


def extract_analysis_context_pack_overview(context_snapshot: Any) -> Optional[Dict[str, Any]]:
    """Extract the persisted public overview from a context snapshot."""
    snapshot = _as_mapping(context_snapshot)
    if not snapshot:
        return None
    overview = snapshot.get(ANALYSIS_CONTEXT_PACK_OVERVIEW_KEY)
    if not isinstance(overview, Mapping):
        return None
    return _sanitize_persisted_overview(overview)


def sanitize_context_snapshot_for_api(context_snapshot: Any) -> Any:
    """Return a context snapshot without separately exposed public summary fields."""
    snapshot = _as_mapping(context_snapshot)
    if snapshot is not None:
        sanitized = dict(snapshot)
        sanitized.pop(ANALYSIS_CONTEXT_PACK_OVERVIEW_KEY, None)
        sanitized.pop(MARKET_PHASE_SUMMARY_KEY, None)
        sanitized.pop("daily_market_context_summary", None)
        sanitized.pop("portfolio_context", None)
        enhanced_context = sanitized.get("enhanced_context")
        if isinstance(enhanced_context, Mapping):
            safe_enhanced_context = dict(enhanced_context)
            safe_enhanced_context.pop("daily_market_context_summary", None)
            safe_enhanced_context.pop("portfolio_context", None)
            sanitized["enhanced_context"] = safe_enhanced_context
        return sanitized
    return context_snapshot


def _classify_structural_subject(
    subject_code: str,
    subject_market: str,
) -> tuple[bool, bool]:
    """Return ``(is_index, is_cn_etf)`` for legacy and current overview subjects."""
    raw_code = str(subject_code or "").strip()
    if not raw_code:
        return False, False
    try:
        parsed = parse_analysis_target(raw_code)
        if parsed.asset_type == ParseStatus.INDEX:
            return True, False
    except Exception:
        pass
    if subject_market and subject_market != "cn":
        return False, False
    cleaned = raw_code.upper()
    for suffix in (".SH", ".SZ", ".SS"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
            break
    if cleaned.startswith(("SH", "SZ")) and len(cleaned) == 8 and cleaned[2:].isdigit():
        cleaned = cleaned[2:]
    is_cn_etf = len(cleaned) == 6 and cleaned.isdigit() and cleaned.startswith(_CN_ETF_PREFIXES)
    return False, is_cn_etf


def format_non_news_degraded_dimensions_line(
    overview: Any,
    *,
    report_language: str = "zh",
    subject_code_hint: Optional[str] = None,
) -> str:
    """Format one concise localized line for non-news degraded/timed-out dimensions.

    Only abnormal states (``fetch_failed``, ``missing``, ``partial``) on allowlisted
    non-news dimensions are surfaced. Structural ``not_supported``, ``available``,
    ``fallback``, ``estimated``, ``stale``, normal intraday overlay ``partial``,
    intentionally disabled optional switches, and the ``news`` block (owned by
    ``empty_news_disclosure``) are excluded.
    """
    lang = normalize_report_language(report_language)
    mapping = _coerce_overview_mapping(overview, report_language=lang)
    if not mapping:
        return ""

    blocks = mapping.get("blocks")
    if not isinstance(blocks, list) or not blocks:
        return ""

    subject = mapping.get("subject")
    subject_code = (
        str(subject.get("code") or "").strip()
        if isinstance(subject, Mapping)
        else ""
    ) or str(subject_code_hint or "").strip()
    subject_market = (
        str(subject.get("market") or "").strip().lower()
        if isinstance(subject, Mapping)
        else ""
    )
    is_index_subject, is_cn_etf_subject = _classify_structural_subject(
        subject_code,
        subject_market,
    )

    by_key: Dict[str, tuple[str, List[str], List[str]]] = {}
    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        key = str(block.get("key") or "").strip()
        if not key or key == "news" or key not in _NON_NEWS_DIMENSION_ORDER:
            continue
        if key in by_key:
            continue
        status = str(block.get("status") or "").strip().lower()
        if status not in _DEGRADED_DISPLAY_STATUSES:
            continue

        raw_warnings = block.get("warnings")
        warnings = (
            [str(w).strip().lower() for w in raw_warnings if isinstance(w, str) and str(w).strip()]
            if isinstance(raw_warnings, list)
            else []
        )
        raw_reasons = block.get("missing_reasons")
        reasons = (
            [str(r).strip().lower() for r in raw_reasons if isinstance(r, str) and str(r).strip()]
            if isinstance(raw_reasons, list)
            else []
        )
        all_tokens = (*warnings, *reasons)
        has_timeout_token = any("timeout" in token or "timed_out" in token for token in all_tokens)
        has_failed_token = any("failed" in token for token in all_tokens)

        # Intentionally disabled optional capabilities are configuration choices, not runtime failures.
        if (
            key == "quote"
            and status == "missing"
            and "realtime_quote_disabled" in all_tokens
        ):
            continue
        # Normal intraday realtime overlay marks technical as partial with estimated item;
        # it is not a failed or missing data dimension.
        if (
            key == "technical"
            and status == "partial"
            and "intraday_realtime_overlay" in warnings
            and not reasons
        ):
            continue
        # Skip redundant fundamentals partial when only capital_flow degraded (already
        # surfaced via capital_flow), when all remaining sub-blocks are structural not_supported,
        # or on legacy/current CN ETF and Index snapshots where corporate fundamentals are structural.
        if key == "fundamentals":
            if status == "partial" and (
                "capital_flow_only_degraded" in warnings
                or "structural_partial_only" in warnings
                or (
                    (is_cn_etf_subject or is_index_subject)
                    and not has_timeout_token
                    and not has_failed_token
                )
            ):
                continue
            if (
                status == "missing"
                and is_index_subject
                and not has_timeout_token
                and not has_failed_token
            ):
                continue
        # Capital flow is structurally unsupported on indices, CN ETFs, and non-CN/HK markets.
        if (
            key == "capital_flow"
            and status == "missing"
            and (
                "capital_flow_not_supported" in all_tokens
                or is_index_subject
                or is_cn_etf_subject
                or (subject_market and subject_market not in {"cn", "hk"})
            )
        ):
            continue
        # Chip distribution providers apply to CN individual stocks only and may be intentionally disabled.
        if (
            key == "chip"
            and status == "missing"
            and (
                "chip_not_supported" in all_tokens
                or "chip_distribution_disabled" in all_tokens
                or is_index_subject
                or is_cn_etf_subject
                or (subject_market and subject_market != "cn")
            )
        ):
            continue

        by_key[key] = (status, warnings, reasons)

    if not by_key:
        return ""

    dim_labels = _NON_NEWS_DIMENSION_LABELS[lang]
    status_labels = _DEGRADED_STATUS_LABELS[lang]
    items: List[str] = []
    for key in _NON_NEWS_DIMENSION_ORDER:
        entry = by_key.get(key)
        if entry is None:
            continue
        status, warnings, reasons = entry
        if status in {"fetch_failed", "partial"} and any(
            "timeout" in token or "timed_out" in token for token in (*warnings, *reasons)
        ):
            status_key = "timed_out"
        else:
            status_key = status
        dim_text = dim_labels[key]
        status_text = status_labels[status_key]
        if lang == "zh":
            items.append(f"{dim_text}（{status_text}）")
        elif lang == "ko":
            items.append(f"{dim_text}({status_text})")
        else:
            items.append(f"{dim_text} ({status_text})")

    if not items:
        return ""
    sep = "、" if lang == "zh" else ", "
    return _DEGRADED_LINE_TEMPLATES[lang].format(items=sep.join(items))


def non_news_degraded_dimensions_disclosure(
    result: Any,
    report_language: Optional[str] = None,
) -> str:
    """Derive the non-news degraded dimensions line from an AnalysisResult or stored dict."""
    if result is None:
        return ""
    raw_lang = report_language
    if not raw_lang:
        raw_lang = (
            result.get("report_language")
            if isinstance(result, Mapping)
            else getattr(result, "report_language", None)
        )
    lang = normalize_report_language(raw_lang)

    if isinstance(result, Mapping):
        code_hint = result.get("code") or result.get("stock_code")
        overview = result.get(ANALYSIS_CONTEXT_PACK_OVERVIEW_KEY)
        if overview is None and "context_snapshot" in result:
            overview = extract_analysis_context_pack_overview(result.get("context_snapshot"))
    else:
        code_hint = getattr(result, "code", None)
        overview = getattr(result, ANALYSIS_CONTEXT_PACK_OVERVIEW_KEY, None)
        if overview is None:
            overview = extract_analysis_context_pack_overview(getattr(result, "context_snapshot", None))
    return format_non_news_degraded_dimensions_line(
        overview,
        report_language=lang,
        subject_code_hint=str(code_hint or "").strip() or None,
    )


def _coerce_overview_mapping(
    overview: Any,
    *,
    report_language: str = "zh",
) -> Optional[Mapping[str, Any]]:
    if overview is None:
        return None
    if not isinstance(overview, (Mapping, str)):
        blocks_attr = getattr(overview, "blocks", None)
        if isinstance(blocks_attr, Mapping):
            return render_analysis_context_pack_overview(overview, report_language=report_language)
        model_dump = getattr(overview, "model_dump", None)
        if callable(model_dump):
            try:
                dumped = model_dump(mode="json")
            except TypeError:
                dumped = model_dump()
            except Exception:
                return None
            overview = dumped if isinstance(dumped, Mapping) else None
    mapping = _as_mapping(overview)
    if not mapping:
        return None
    if "blocks" not in mapping and ANALYSIS_CONTEXT_PACK_OVERVIEW_KEY in mapping:
        mapping = _as_mapping(mapping.get(ANALYSIS_CONTEXT_PACK_OVERVIEW_KEY))
        if not mapping:
            return None
    if isinstance(mapping.get("blocks"), Mapping):
        return render_analysis_context_pack_overview(mapping, report_language=report_language)
    return mapping


def _as_mapping(value: Any) -> Optional[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, Mapping) else None
    return None


def _sanitize_persisted_overview(overview: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    subject = overview.get("subject")
    blocks = overview.get("blocks")
    if not isinstance(subject, Mapping) or not isinstance(blocks, list):
        return None

    subject_code = _safe_text(subject.get("code"))
    if not subject_code:
        return None

    overview_blocks: List[Dict[str, Any]] = []
    counts = {status: 0 for status in _ALL_STATUSES}
    for block in blocks:
        if not isinstance(block, Mapping):
            return None

        key = _safe_text(block.get("key"))
        status = _safe_status(block.get("status"))
        if not key or status is None:
            return None

        counts[status] += 1
        overview_blocks.append(
            {
                "key": key,
                "label": _safe_text(block.get("label")) or key,
                "status": status,
                "source": _safe_text(block.get("source")) or None,
                **_public_timestamps(block),
                "warnings": _list_strings(block.get("warnings")),
                "missing_reasons": _list_strings(block.get("missing_reasons"), limit=3),
            }
        )

    if not overview_blocks:
        return None

    metadata = overview.get("metadata") if isinstance(overview.get("metadata"), Mapping) else {}
    sanitized = {
        "pack_version": _safe_text(overview.get("pack_version")) or "1.0",
        "created_at": _safe_text(overview.get("created_at")) or None,
        "subject": {
            "code": subject_code,
            "stock_name": _safe_text(subject.get("stock_name")) or None,
            "market": _safe_text(subject.get("market")) or None,
        },
        "blocks": overview_blocks,
        "counts": counts,
        "warnings": _list_strings(overview.get("warnings")),
        "metadata": {
            "trigger_source": _safe_text(metadata.get("trigger_source")) or None,
            "news_result_count": _safe_int(metadata.get("news_result_count")),
        },
    }
    if "data_quality" in overview:
        sanitized["data_quality"] = _sanitize_data_quality(overview.get("data_quality"))
    return sanitized


def _public_timestamps(block: Mapping[str, Any]) -> Dict[str, str]:
    """Preserve timing provenance without treating retrieval time as observation time."""
    metadata = block.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    result: Dict[str, str] = {}
    for key in ("timestamp", "provider_timestamp", "fetched_at"):
        # Rendered blocks carry named times in metadata; persisted overviews
        # already have these allowlisted fields at the top level.
        value = block.get(key) if key in block else metadata.get(key)
        if not isinstance(value, str) or "T" not in value:
            continue
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            continue
        result[key] = value
    return result


def _sanitize_data_quality(value: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(value, Mapping):
        return None
    return {
        "overall_score": _safe_score(value.get("overall_score")),
        "level": _safe_quality_level(value.get("level")),
        "block_scores": _safe_block_scores(value.get("block_scores")),
        "limitations": _list_strings(value.get("limitations"), limit=5),
    }


def _safe_status(value: Any) -> Optional[str]:
    text = _safe_text(value)
    return text if text in _ALL_STATUSES else None


def _safe_quality_level(value: Any) -> Optional[str]:
    text = _safe_text(value)
    return text if text in {"good", "usable", "limited", "poor"} else None


def _safe_score(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if 0 <= value <= 100:
        return value
    return None


def _safe_block_scores(value: Any) -> Dict[str, int]:
    if not isinstance(value, Mapping):
        return {}
    result: Dict[str, int] = {}
    for key, score in value.items():
        text_key = _safe_text(key)
        safe_score = _safe_score(score)
        if text_key in _DATA_QUALITY_BLOCK_KEYS and safe_score is not None:
            result[text_key] = safe_score
    return result


def _safe_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    lowered = text.lower()
    if any(marker in lowered for marker in SENSITIVE_MARKERS):
        return "[REDACTED]"
    return text


def _list_strings(value: Any, *, limit: int = 5) -> List[str]:
    if not isinstance(value, list):
        return []
    result: List[str] = []
    for item in value:
        text = _safe_text(item)
        if text and text not in result:
            result.append(text)
    return result[:limit]


def _first_non_empty(*values: Any) -> Optional[str]:
    for value in values:
        text = _safe_text(value)
        if text:
            return text
    return None


def _first_item_field(items: Any, field: str) -> Optional[str]:
    if not isinstance(items, Mapping):
        return None
    for item in items.values():
        if not isinstance(item, Mapping):
            continue
        value = _safe_text(item.get(field))
        if value:
            return value
    return None


def _item_missing_reasons(items: Any) -> List[str]:
    if not isinstance(items, Mapping):
        return []
    reasons: List[str] = []
    for item in items.values():
        if not isinstance(item, Mapping):
            continue
        reason = _safe_text(item.get("missing_reason"))
        if reason and reason not in reasons:
            reasons.append(reason)
    return reasons[:3]


def _nested(value: Any, *keys: str) -> Any:
    current = value
    for key in keys:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def _safe_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None
