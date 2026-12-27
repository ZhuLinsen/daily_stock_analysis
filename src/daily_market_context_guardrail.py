# -*- coding: utf-8 -*-
"""Decision guardrail using daily market context for Issue #1381."""

from __future__ import annotations

from collections.abc import Mapping
import math
import re
from typing import Any, List, Optional

from src.report_language import (
    localize_confidence_level,
    localize_operation_advice,
    normalize_report_language,
)
from src.schemas.decision_action import build_action_fields, normalize_decision_action
from src.schemas.decision_scale import extract_decision_guardrail_reason


_CONSERVATIVE_TAGS = {"high_risk", "market_cooling", "conservative", "low_position_cap"}
_CONSERVATIVE_TEXT_MARKERS_ZH = ("退潮", "观望", "高风险", "谨慎", "保守", "仓位上限", "仓位不超过", "轻仓")
_CONSERVATIVE_TEXT_MARKERS_EN = ("high risk", "risk-off", "risk off", "watch", "cautious", "conservative", "position cap", "position limit")
_CONSERVATIVE_TEXT_MARKERS_KO = ("고위험", "관망", "위험", "신중", "보수", "비중 상한", "비중 축소", "경량")
_AGGRESSIVE_BUY_MARKERS_ZH = (
    "立即买入",
    "马上买入",
    "建议买入",
    "分批买入",
    "分批低吸",
    "回踩买入",
    "积极买入",
    "激进买入",
    "追高",
    "加仓",
)
_AGGRESSIVE_BUY_MARKERS_EN = ("buy now", "strong buy", "aggressive buy", "chase", "add aggressively")
_AGGRESSIVE_BUY_MARKERS_KO = (
    "즉시 매수",
    "지금 매수",
    "매수 추천",
    "분할 매수",
    "적극 매수",
    "공격적 매수",
    "추격 매수",
    "비중 확대",
)
_NEGATION_HINTS_ZH = ("暂不", "不建议", "不应", "不宜", "不能", "无法", "不允许", "禁止", "避免", "不要", "别", "先不")
_NEGATION_HINTS_EN = ("not", "do not", "don't", "don’t", "no", "never", "avoid", "avoids", "avoided", "avoiding")
_NEGATION_HINTS_KO = ("권하지 않", "하지 않", "하지 마", "불가", "금지", "피하", "보류", "않", "말")
_CLAUSE_SEPARATOR_RE = re.compile(r"[\r\n，,。；;:：？?!！）（()]|(?:(?<!\d)\.|(?<=\d)\.(?!\d))")
_ENGLISH_NON_NEGATION_NOT_RE = re.compile(
    r"(?<![a-z0-9_])not(?!\s+(?:only|just|merely|simply)(?![a-z0-9_]))(?![a-z0-9_])"
)
_NEGATION_LOOKBACK = 16
_NEGATION_LOOKBACK_EN = 24
_GUARDRAIL_SENTIMENT_SCORE = 52


def _softened_operation_advice(language: str) -> str:
    return localize_operation_advice("观望", language)


def _negation_hints_for(language: str) -> tuple[str, ...]:
    if language == "en":
        return _NEGATION_HINTS_EN
    if language == "ko":
        return _NEGATION_HINTS_KO
    return _NEGATION_HINTS_ZH


def apply_daily_market_context_guardrail(
    result: Any,
    *,
    daily_market_context: Any,
    report_language: str = "zh",
) -> List[str]:
    """Soften aggressive buy advice when daily market context is conservative."""

    if result is None or not _is_conservative_context(daily_market_context):
        return []

    language = normalize_report_language(report_language or getattr(result, "report_language", "zh"))
    if not _has_aggressive_buy_signal(result, language=language):
        return []

    adjustments: List[str] = []
    if str(getattr(result, "decision_type", "") or "").lower() == "buy":
        result.decision_type = "hold"
        adjustments.append("daily_market_context_buy_softened")
    elif _contains_any(
        str(getattr(result, "operation_advice", "") or ""),
        _buy_markers(language),
        language=language,
    ):
        adjustments.append("daily_market_context_buy_softened")

    softened_advice = _softened_operation_advice(language)
    result.operation_advice = softened_advice

    if _is_high_confidence(getattr(result, "confidence_level", "")):
        result.confidence_level = localize_confidence_level("medium", language)
        adjustments.append("confidence_capped_daily_market_context")

    capped_score = _cap_conservative_sentiment_score(
        getattr(result, "sentiment_score", 0)
    )
    result.sentiment_score = capped_score

    dashboard = getattr(result, "dashboard", None)
    if not isinstance(dashboard, dict):
        dashboard = {}
        result.dashboard = dashboard

    _sync_softened_dashboard_fields(
        dashboard,
        softened_advice=softened_advice,
        language=language,
        capped_score=capped_score,
    )

    phase_decision = dashboard.get("phase_decision")
    if not isinstance(phase_decision, dict):
        phase_decision = {}
        dashboard["phase_decision"] = phase_decision
    _append_softening_limitation(phase_decision, language=language)

    return adjustments


def _sync_softened_dashboard_fields(
    dashboard: dict[str, Any],
    *,
    softened_advice: str,
    language: str,
    capped_score: int = _GUARDRAIL_SENTIMENT_SCORE,
) -> None:
    dashboard["sentiment_score"] = min(
        capped_score,
        _cap_conservative_sentiment_score(dashboard.get("sentiment_score", capped_score)),
    )
    dashboard["operation_advice"] = softened_advice
    dashboard["decision_type"] = "hold"

    score_calibration = dashboard.get("decision_score_calibration")
    if isinstance(score_calibration, dict):
        score_calibration["adjusted_score"] = min(
            capped_score,
            _cap_conservative_sentiment_score(
                score_calibration.get("adjusted_score", capped_score)
            ),
        )
        score_calibration["final_action"] = "watch"
        if not str(score_calibration.get("guardrail_reason") or "").strip():
            score_calibration["guardrail_reason"] = "daily_market_context_buy_softened"

    stability = dashboard.get("decision_stability")
    if isinstance(stability, dict) and stability.get("adjusted_score") is not None:
        stability["adjusted_score"] = min(
            capped_score,
            _cap_conservative_sentiment_score(stability.get("adjusted_score", capped_score)),
        )

    core = dashboard.get("core_conclusion")
    if isinstance(core, dict):
        core["one_sentence"] = softened_advice
        core["position_advice"] = _softened_position_advice(language)

    battle_plan = dashboard.get("battle_plan")
    if isinstance(battle_plan, dict):
        battle_plan["position_strategy"] = _softened_position_strategy(language)


def _softened_position_advice(language: str) -> dict[str, str]:
    if language == "en":
        return {
            "no_position": "Do not open a new position until market risk eases or confirmation appears.",
            "has_position": "Hold only a small position; do not increase exposure, and reduce if risk controls break.",
        }
    if language == "ko":
        return {
            "no_position": "시장 위험이 완화되거나 확인 신호가 나오기 전까지 신규 진입하지 마세요.",
            "has_position": "소량만 보유하고 비중을 늘리지 마세요. 리스크 관리선이 무너지면 비중을 줄이세요.",
        }
    return {
        "no_position": "大盘环境偏谨慎，暂不开新仓，等待风险缓解或确认信号。",
        "has_position": "仅保留小仓观察，暂不扩大仓位；若跌破风控位优先降低仓位。",
    }


def _softened_position_strategy(language: str) -> dict[str, str]:
    position_advice = _softened_position_advice(language)
    if language == "en":
        return {
            "suggested_position": "Small/defensive position",
            "entry_plan": position_advice["no_position"],
            "risk_control": "Do not increase exposure before market risk eases; control drawdown strictly.",
        }
    if language == "ko":
        return {
            "suggested_position": "소량/방어적 비중",
            "entry_plan": position_advice["no_position"],
            "risk_control": "시장 위험이 완화되기 전까지 비중을 늘리지 말고 낙폭을 엄격히 관리하세요.",
        }
    return {
        "suggested_position": "小仓/低仓位",
        "entry_plan": position_advice["no_position"],
        "risk_control": "大盘风险未缓解前不扩大仓位，严格控制回撤。",
    }


def _append_softening_limitation(phase_decision: dict[str, Any], *, language: str) -> None:
    limitations = phase_decision.get("data_limitations")
    if not isinstance(limitations, list):
        limitations = []
    if language == "en":
        limitation = "Daily market context is conservative/high risk; aggressive buy advice was softened."
    elif language == "ko":
        limitation = "대시장 환경이 보수적/고위험이라 공격적 매수 권고를 완화했습니다."
    else:
        limitation = "大盘环境偏谨慎/高风险，已软化激进买入建议。"
    # The phase guardrail reserves five slots. The reason below also records market risk.
    if limitation not in limitations and len(limitations) < 5:
        limitations.append(limitation)
    phase_decision["data_limitations"] = limitations
    reason = str(phase_decision.get("confidence_reason") or "").strip()
    if language == "en":
        reason_note = "Market context requires conservative sizing."
    elif language == "ko":
        reason_note = "시장 환경상 보수적인 비중 관리가 필요합니다."
    else:
        reason_note = "大盘环境要求降低进攻性并控制仓位。"
    separator = "; " if language == "en" else "；"
    phase_decision["confidence_reason"] = (
        f"{reason}{separator}{reason_note}" if reason else reason_note
    )


def _is_conservative_context(context: Any) -> bool:
    if not isinstance(context, Mapping):
        return False
    tags = context.get("risk_tags")
    if isinstance(tags, list) and any(str(tag) in _CONSERVATIVE_TAGS for tag in tags):
        return True
    if str(context.get("position_cap") or "").strip():
        return True
    summary = str(context.get("summary") or "")
    lowered = summary.lower()
    return (
        any(marker in summary for marker in _CONSERVATIVE_TEXT_MARKERS_ZH)
        or any(marker in summary for marker in _CONSERVATIVE_TEXT_MARKERS_KO)
        or any(marker in lowered for marker in _CONSERVATIVE_TEXT_MARKERS_EN)
    )


def _safe_bounded_score(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(numeric):
        return None
    score = int(numeric)
    return score if 0 <= score <= 100 else None


def _resolves_to_bullish_public_action(result: Any, advice: str) -> bool:
    explicit_action = normalize_decision_action(getattr(result, "action", None))
    raw_action = explicit_action or normalize_decision_action(advice)
    if raw_action in {"buy", "add"}:
        return True

    dashboard = getattr(result, "dashboard", None)
    effective_score = None
    if isinstance(dashboard, Mapping):
        calibration = dashboard.get("decision_score_calibration")
        if isinstance(calibration, Mapping):
            effective_score = _safe_bounded_score(calibration.get("adjusted_score"))
    if effective_score is None:
        effective_score = _safe_bounded_score(getattr(result, "sentiment_score", None))

    guardrail_reason = extract_decision_guardrail_reason(
        {
            "guardrail_reason": getattr(result, "guardrail_reason", None),
            "downgrade_reason": getattr(result, "downgrade_reason", None),
            "dashboard": dashboard,
            "metadata": getattr(result, "metadata", None),
        }
    )
    aligned = build_action_fields(
        operation_advice=advice,
        explicit_action=getattr(result, "action", None),
        sentiment_score=effective_score,
        guardrail_reason=guardrail_reason,
        align_with_score=True,
    )["action"]
    return aligned in {"buy", "add"}


def _has_aggressive_buy_signal(result: Any, *, language: str) -> bool:
    decision_type = str(getattr(result, "decision_type", "") or "").lower()
    advice = str(getattr(result, "operation_advice", "") or "")
    markers = _buy_markers(language)
    if decision_type == "buy":
        if _contains_any(advice, markers, language=language):
            return True
        if _contains_any(advice, markers, language=language, require_negation=True):
            if language == "en":
                return _resolves_to_bullish_public_action(result, advice)
            return False
        return True
    if _contains_any(advice, markers, language=language):
        return True
    if language == "en" and _contains_any(advice, markers, language=language, require_negation=True):
        return _resolves_to_bullish_public_action(result, advice)
    return False


def _buy_markers(language: str) -> tuple[str, ...]:
    if language == "en":
        return _AGGRESSIVE_BUY_MARKERS_EN
    if language == "ko":
        return _AGGRESSIVE_BUY_MARKERS_KO
    return _AGGRESSIVE_BUY_MARKERS_ZH


def _contains_any(
    text: str,
    markers: tuple[str, ...],
    *,
    language: str = "zh",
    require_negation: bool = False,
) -> bool:
    lowered = text.lower()
    negation_hints = _negation_hints_for(language)
    lookback = _NEGATION_LOOKBACK_EN if language == "en" else _NEGATION_LOOKBACK
    for marker in markers:
        marker_lower = marker.lower()
        marker_pos = 0
        while True:
            marker_pos = lowered.find(marker_lower, marker_pos)
            if marker_pos == -1:
                break
            start = max(0, marker_pos - lookback)
            if language == "en" and start > 0 and lowered[start - 1].isalnum():
                while start < marker_pos and lowered[start].isalnum():
                    start += 1
            context = lowered[start:marker_pos]
            has_negation = _contains_negation_near_marker(
                context, negation_hints, language=language
            )
            if require_negation:
                if has_negation:
                    return True
            elif not has_negation:
                return True
            marker_pos += len(marker_lower)
    return False


def _contains_negation_near_marker(
    context: str,
    negation_hints: tuple[str, ...],
    *,
    language: str = "zh",
) -> bool:
    tail = context
    sep_match = None
    for match in _CLAUSE_SEPARATOR_RE.finditer(context):
        sep_match = match
    if sep_match is not None:
        tail = context[sep_match.end() :]
    if language == "en":
        for raw_hint in negation_hints:
            hint = raw_hint.strip()
            if not hint:
                continue
            if hint == "not":
                if _ENGLISH_NON_NEGATION_NOT_RE.search(tail):
                    return True
                continue
            if re.search(rf"(?<![a-z0-9_]){re.escape(hint)}(?![a-z0-9_])", tail):
                return True
        return False
    return any(hint in tail for hint in negation_hints)


def _cap_conservative_sentiment_score(value: Any) -> int:
    if isinstance(value, bool):
        return _GUARDRAIL_SENTIMENT_SCORE
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return _GUARDRAIL_SENTIMENT_SCORE
    if not math.isfinite(numeric):
        return _GUARDRAIL_SENTIMENT_SCORE
    return min(_GUARDRAIL_SENTIMENT_SCORE, max(0, int(numeric)))

def _is_high_confidence(value: Any) -> bool:
    return str(value or "").strip().lower() in {"高", "high", "높음"}
