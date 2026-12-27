# -*- coding: utf-8 -*-
"""Tests for Issue #1381 daily market context decision guardrail."""

from __future__ import annotations

import math

from src.analyzer import AnalysisResult, populate_decision_action_fields
from src.core.pipeline import StockAnalysisPipeline
from src.daily_market_context_guardrail import apply_daily_market_context_guardrail
from src.services.decision_signal_extractor import (
    build_decision_signal_payload_from_report,
    resolve_decision_signal_action_fields,
)


def _result() -> AnalysisResult:
    return AnalysisResult(
        code="600519",
        name="贵州茅台",
        sentiment_score=82,
        trend_prediction="看多",
        operation_advice="立即买入并积极加仓",
        decision_type="buy",
        confidence_level="高",
        analysis_summary="个股信号强势",
        dashboard={
            "operation_advice": "立即买入并积极加仓",
            "decision_type": "buy",
            "core_conclusion": {
                "one_sentence": "立即买入并积极加仓",
                "position_advice": {
                    "no_position": "立即买入并积极加仓",
                    "has_position": "继续加仓",
                },
            },
            "battle_plan": {
                "position_strategy": {
                    "suggested_position": "满仓买入",
                    "entry_plan": "突破后立即买入",
                    "risk_control": "回踩继续加仓",
                },
            },
            "phase_decision": {
                "data_limitations": [],
                "confidence_reason": "趋势强",
            },
        },
    )


def test_full_limitation_budget_keeps_search_evidence_and_market_reason() -> None:
    result = _result()
    phase = result.dashboard["phase_decision"]
    phase["data_limitations"] = ["news: timeout", "quote: stale", "a", "b", "c"]
    apply_daily_market_context_guardrail(
        result, daily_market_context={"risk_tags": ["high_risk"]}, report_language="zh",
    )
    assert result.decision_type == "hold"
    assert phase["data_limitations"] == ["news: timeout", "quote: stale", "a", "b", "c"]
    assert "大盘环境" in phase["confidence_reason"]


def test_conservative_market_context_softens_aggressive_buy() -> None:
    result = _result()

    adjustments = apply_daily_market_context_guardrail(
        result,
        daily_market_context={
            "region": "cn",
            "trade_date": "2026-06-06",
            "summary": "大盘退潮，高风险，建议观望，仓位上限30%。",
            "risk_tags": ["high_risk", "low_position_cap"],
        },
        report_language="zh",
    )

    assert "daily_market_context_buy_softened" in adjustments
    assert result.decision_type == "hold"
    assert result.operation_advice == "观望"
    assert len(result.operation_advice) <= 20
    assert result.confidence_level == "中"
    assert result.sentiment_score == 52
    assert result.dashboard["operation_advice"] == result.operation_advice
    assert result.dashboard["decision_type"] == "hold"
    assert result.dashboard["sentiment_score"] == 52
    core = result.dashboard["core_conclusion"]
    assert core["one_sentence"] == result.operation_advice
    assert core["position_advice"] == {
        "no_position": "大盘环境偏谨慎，暂不开新仓，等待风险缓解或确认信号。",
        "has_position": "仅保留小仓观察，暂不扩大仓位；若跌破风控位优先降低仓位。",
    }
    position_strategy = result.dashboard["battle_plan"]["position_strategy"]
    assert position_strategy == {
        "suggested_position": "小仓/低仓位",
        "entry_plan": "大盘环境偏谨慎，暂不开新仓，等待风险缓解或确认信号。",
        "risk_control": "大盘风险未缓解前不扩大仓位，严格控制回撤。",
    }
    phase_decision = result.dashboard["phase_decision"]
    assert any("大盘环境" in item for item in phase_decision["data_limitations"])
    assert "大盘环境" in phase_decision["confidence_reason"]


def test_position_cap_only_market_context_softens_aggressive_buy() -> None:
    cases = [
        ("zh", "市场震荡，仓位不超过30%。", "立即买入并积极加仓", "高", "观望"),
        ("en", "Major indices are mixed. Position limit 30%.", "Buy now and add aggressively.", "High", "Watch"),
    ]
    for language, summary, advice, confidence, expected_advice in cases:
        result = _result()
        result.operation_advice = advice
        result.confidence_level = confidence

        adjustments = apply_daily_market_context_guardrail(
            result,
            daily_market_context={
                "region": "us" if language == "en" else "cn",
                "trade_date": "2026-06-06",
                "summary": summary,
                "risk_tags": [],
                "position_cap": "30%",
            },
            report_language=language,
        )

        assert "daily_market_context_buy_softened" in adjustments
        assert result.decision_type == "hold"
        assert result.operation_advice == expected_advice


def test_neutral_market_context_leaves_hold_unchanged() -> None:
    result = _result()
    result.decision_type = "hold"
    result.operation_advice = "持有观察"
    result.confidence_level = "中"

    adjustments = apply_daily_market_context_guardrail(
        result,
        daily_market_context={
            "region": "cn",
            "trade_date": "2026-06-06",
            "summary": "市场震荡，结构分化。",
            "risk_tags": [],
        },
        report_language="zh",
    )

    assert adjustments == []
    assert result.decision_type == "hold"
    assert result.operation_advice == "持有观察"


def test_conservative_market_context_does_not_soften_negative_buy_language() -> None:
    result = _result()
    result.decision_type = "buy"
    result.operation_advice = "暂不加仓，继续持有观察。"
    result.confidence_level = "高"

    adjustments = apply_daily_market_context_guardrail(
        result,
        daily_market_context={
            "region": "cn",
            "trade_date": "2026-06-06",
            "summary": "大盘退潮，高风险，建议观望，仓位上限30%。",
            "risk_tags": ["high_risk", "low_position_cap"],
        },
        report_language="zh",
    )

    assert adjustments == []
    assert result.decision_type == "buy"
    assert result.operation_advice == "暂不加仓，继续持有观察。"


def test_conservative_market_context_does_not_soften_no_action_in_english() -> None:
    result = _result()
    result.decision_type = "hold"
    result.operation_advice = "No add now; keep watching for confirmation."

    adjustments = apply_daily_market_context_guardrail(
        result,
        daily_market_context={
            "region": "us",
            "trade_date": "2026-06-06",
            "summary": "Market cooling and elevated risk. Cautious on new positions."
        },
        report_language="en",
    )

    assert adjustments == []
    assert result.decision_type == "hold"
    assert result.operation_advice == "No add now; keep watching for confirmation."


def test_conservative_market_context_does_not_soften_explicit_negative_add_position() -> None:
    result = _result()
    result.decision_type = "buy"
    result.operation_advice = "不建议加仓，等待窗口更清晰。"
    result.confidence_level = "高"

    adjustments = apply_daily_market_context_guardrail(
        result,
        daily_market_context={
            "region": "cn",
            "trade_date": "2026-06-06",
            "summary": "大盘退潮，高风险，建议观望，仓位上限30%。",
            "risk_tags": ["high_risk", "low_position_cap"],
        },
        report_language="zh",
    )

    assert adjustments == []
    assert result.decision_type == "buy"
    assert result.operation_advice == "不建议加仓，等待窗口更清晰。"


def test_conservative_market_context_softens_generic_buy_advice_phrase() -> None:
    result = _result()
    result.operation_advice = "回踩买入，强支撑上攻。"
    result.confidence_level = "高"

    adjustments = apply_daily_market_context_guardrail(
        result,
        daily_market_context={
            "region": "cn",
            "trade_date": "2026-06-06",
            "summary": "大盘退潮，高风险，建议观望，仓位上限30%。",
            "risk_tags": ["high_risk", "low_position_cap"],
        },
        report_language="zh",
    )

    assert "daily_market_context_buy_softened" in adjustments
    assert result.decision_type == "hold"
    assert result.operation_advice == "观望"


def test_conservative_market_context_softens_when_risk_warning_then_recommend_buy() -> None:
    result = _result()
    result.decision_type = "buy"
    result.operation_advice = "风险不能忽视，但建议买入等待确认信号。"
    result.confidence_level = "高"

    adjustments = apply_daily_market_context_guardrail(
        result,
        daily_market_context={
            "region": "cn",
            "trade_date": "2026-06-06",
            "summary": "大盘退潮，高风险，建议观望，仓位上限30%。",
            "risk_tags": ["high_risk", "low_position_cap"],
        },
        report_language="zh",
    )

    assert "daily_market_context_buy_softened" in adjustments
    assert result.decision_type == "hold"
    assert result.operation_advice == "观望"


def test_conservative_market_context_softens_when_negated_chase_then_recommend_buy() -> None:
    result = _result()
    result.decision_type = "buy"
    result.operation_advice = "不建议追高，但建议分批买入。"
    result.confidence_level = "高"

    adjustments = apply_daily_market_context_guardrail(
        result,
        daily_market_context={
            "region": "cn",
            "trade_date": "2026-06-06",
            "summary": "大盘退潮，高风险，建议观望，仓位上限30%。",
            "risk_tags": ["high_risk", "low_position_cap"],
        },
        report_language="zh",
    )

    assert "daily_market_context_buy_softened" in adjustments
    assert result.decision_type == "hold"
    assert result.operation_advice == "观望"


def test_conservative_market_context_does_not_soften_buy_when_negated_explicitly_in_english() -> None:
    result = _result()
    result.decision_type = "buy"
    result.operation_advice = "No buy now; avoid adding."

    adjustments = apply_daily_market_context_guardrail(
        result,
        daily_market_context={
            "region": "cn",
            "trade_date": "2026-06-06",
            "summary": "大盘退潮，高风险，建议观望，仓位上限30%。",
            "risk_tags": ["high_risk", "low_position_cap"],
        },
        report_language="en",
    )

    assert adjustments == []
    assert result.decision_type == "buy"
    assert result.operation_advice == "No buy now; avoid adding."


def test_conservative_market_context_does_not_soften_do_not_buy_in_english() -> None:
    result = _result()
    result.decision_type = "buy"
    result.operation_advice = "Do not buy now; sell into strength."

    adjustments = apply_daily_market_context_guardrail(
        result,
        daily_market_context={
            "region": "us",
            "trade_date": "2026-06-06",
            "summary": "Market cooling and elevated risk. Cautious on new positions.",
        },
        report_language="en",
    )

    assert adjustments == []
    assert result.decision_type == "buy"
    assert result.operation_advice == "Do not buy now; sell into strength."


def test_conservative_market_context_caps_non_finite_sentiment_scores() -> None:
    for bad_score in (math.inf, -math.inf, math.nan, "inf", 10**400, True):
        result = _result()
        result.sentiment_score = bad_score
        result.dashboard["sentiment_score"] = bad_score

        adjustments = apply_daily_market_context_guardrail(
            result,
            daily_market_context={
                "region": "cn",
                "trade_date": "2026-06-06",
                "summary": "大盘退潮，高风险，建议观望，仓位上限30%。",
                "risk_tags": ["high_risk", "low_position_cap"],
            },
            report_language="zh",
        )

        assert "daily_market_context_buy_softened" in adjustments
        assert result.sentiment_score == 52
        assert result.dashboard["sentiment_score"] == 52


def test_conservative_market_context_respects_sentence_start_english_negation() -> None:
    for decision_type, advice in (
        ("buy", "Not recommended to buy now; wait for confirmation."),
        ("hold", "Not recommended to buy now; keep watching."),
        ("buy", "Not a strong buy."),
    ):
        result = _result()
        result.decision_type = decision_type
        result.operation_advice = advice

        adjustments = apply_daily_market_context_guardrail(
            result,
            daily_market_context={
                "region": "us",
                "trade_date": "2026-06-06",
                "summary": "Market cooling and elevated risk. Cautious on new positions.",
            },
            report_language="en",
        )

        assert adjustments == []
        assert result.decision_type == decision_type
        assert result.operation_advice == advice


def test_conservative_market_context_still_softens_english_substring_false_friends_and_positive_tail() -> None:
    for advice in (
        "Notable strong buy setup.",
        "Note: buy now on breakout.",
        "Wait near piano support, buy now on volume.",
        "Not recommended to buy now, but aggressive buy on pullback.",
    ):
        result = _result()
        result.decision_type = "buy"
        result.operation_advice = advice
        result.confidence_level = "High"

        adjustments = apply_daily_market_context_guardrail(
            result,
            daily_market_context={
                "region": "us",
                "trade_date": "2026-06-06",
                "summary": "Market cooling and elevated risk. Cautious on new positions.",
            },
            report_language="en",
        )

        assert "daily_market_context_buy_softened" in adjustments
        assert result.decision_type == "hold"
        assert result.operation_advice == "Watch"


def test_conservative_market_context_does_not_leak_negation_across_sentence_boundaries() -> None:
    high_risk_context = {
        "region": "us",
        "trade_date": "2026-06-06",
        "summary": "Market cooling and elevated risk.",
        "risk_tags": ["high_risk"],
    }
    for advice in (
        "No reason to wait. Buy now.",
        "Why wait? Buy now.",
        "No need to add at $20. Buy now.",
        "No need to hold at $20. Buy now.",
        "Not only a strong buy but also a top pick.",
    ):
        for explicit_action in ("buy", None):
            result = _result()
            result.decision_type = "buy"
            result.operation_advice = advice
            result.action = explicit_action
            result.sentiment_score = 82
            result.confidence_level = "High"
            advice_before = result.operation_advice

            adjustments = apply_daily_market_context_guardrail(
                result,
                daily_market_context=high_risk_context,
                report_language="en",
            )
            StockAnalysisPipeline._refresh_decision_action_for_final_result(
                result,
                report_type="simple",
                previous_operation_advice=advice_before,
            )

            assert "daily_market_context_buy_softened" in adjustments
            assert result.decision_type == "hold"
            assert result.operation_advice == "Watch"
            assert result.sentiment_score == 52
            assert result.action == "watch"
            assert resolve_decision_signal_action_fields(result, report_type="simple")["action"] == "watch"


def test_conservative_market_context_negated_buy_never_publishes_buy_action_or_signal() -> None:
    high_risk_context = {
        "region": "us",
        "trade_date": "2026-06-06",
        "summary": "Market cooling and elevated risk.",
        "risk_tags": ["high_risk"],
    }
    result = _result()
    result.decision_type = "buy"
    result.operation_advice = "Not a strong buy."
    result.sentiment_score = 82
    result.dashboard = {"sentiment_score": 82, "operation_advice": "Not a strong buy."}
    advice_before = result.operation_advice

    adjustments = apply_daily_market_context_guardrail(
        result,
        daily_market_context=high_risk_context,
        report_language="en",
    )
    StockAnalysisPipeline._refresh_decision_action_for_final_result(
        result,
        report_type="simple",
        previous_operation_advice=advice_before,
    )

    assert adjustments == []
    assert result.operation_advice == "Not a strong buy."
    assert result.action == "avoid"
    signal_payload = build_decision_signal_payload_from_report(
        result,
        trace_id="trace-negated-buy",
        query_source="cli",
        report_type="simple",
        profile_source="auto_default",
    )
    assert signal_payload is not None
    assert signal_payload["action"] == "avoid"

    # Explicit bullish action overrides negation bypass so the guardrail still softens.
    explicit_buy = _result()
    explicit_buy.decision_type = "buy"
    explicit_buy.operation_advice = "Not a strong buy."
    explicit_buy.action = "buy"
    explicit_buy.sentiment_score = 82
    advice_before = explicit_buy.operation_advice

    adjustments_explicit = apply_daily_market_context_guardrail(
        explicit_buy,
        daily_market_context=high_risk_context,
        report_language="en",
    )
    StockAnalysisPipeline._refresh_decision_action_for_final_result(
        explicit_buy,
        report_type="simple",
        previous_operation_advice=advice_before,
    )
    assert "daily_market_context_buy_softened" in adjustments_explicit
    assert explicit_buy.operation_advice == "Watch"
    assert explicit_buy.action == "watch"


def test_conservative_market_context_preserves_reduce_with_avoiding_aggressive_buy() -> None:
    high_risk_context = {
        "region": "us",
        "trade_date": "2026-06-06",
        "summary": "Market cooling and elevated risk.",
        "risk_tags": ["high_risk"],
    }
    for score in (35, 52):
        result = _result()
        result.decision_type = "sell"
        result.operation_advice = "Recommend avoiding aggressive buy entries. Reduce exposure."
        result.action = "reduce"
        result.sentiment_score = score
        result.dashboard = {"sentiment_score": score, "operation_advice": result.operation_advice}
        advice_before = result.operation_advice

        adjustments = apply_daily_market_context_guardrail(
            result,
            daily_market_context=high_risk_context,
            report_language="en",
        )
        StockAnalysisPipeline._refresh_decision_action_for_final_result(
            result,
            report_type="simple",
            previous_operation_advice=advice_before,
        )

        assert adjustments == []
        assert result.decision_type == "sell"
        assert result.operation_advice == "Recommend avoiding aggressive buy entries. Reduce exposure."
        assert result.action == "reduce"


def test_conservative_market_context_caps_calibration_adjusted_score_with_non_finite_dashboard_score() -> None:
    result = _result()
    result.decision_type = "buy"
    result.operation_advice = "Buy now."
    result.sentiment_score = 82
    result.dashboard = {
        "sentiment_score": math.inf,
        "operation_advice": "Buy now.",
        "decision_type": "buy",
        "decision_score_calibration": {
            "raw_score": 82,
            "adjusted_score": 82,
            "final_action": "buy",
        },
    }
    advice_before = result.operation_advice

    adjustments = apply_daily_market_context_guardrail(
        result,
        daily_market_context={
            "region": "us",
            "trade_date": "2026-06-06",
            "summary": "Market cooling and elevated risk.",
            "risk_tags": ["high_risk"],
        },
        report_language="en",
    )
    StockAnalysisPipeline._refresh_decision_action_for_final_result(
        result,
        report_type="simple",
        previous_operation_advice=advice_before,
    )

    assert "daily_market_context_buy_softened" in adjustments
    assert result.sentiment_score == 52
    assert result.dashboard["sentiment_score"] == 52
    assert result.dashboard["decision_score_calibration"]["adjusted_score"] == 52
    assert result.dashboard["decision_score_calibration"]["final_action"] == "watch"
    assert result.action == "watch"
    signal_payload = build_decision_signal_payload_from_report(
        result,
        trace_id="trace-inf-calibration",
        query_source="cli",
        report_type="simple",
        profile_source="auto_default",
    )
    assert signal_payload is not None
    assert signal_payload["action"] == "watch"
    assert signal_payload["score"] == 52


def test_conservative_market_context_softens_negated_add_before_score_alignment_in_normal_path() -> None:
    high_risk_context = {
        "region": "us",
        "trade_date": "2026-06-06",
        "summary": "Market cooling and elevated risk.",
        "risk_tags": ["high_risk"],
    }
    for advice in ("Not recommended to add aggressively.", "Not to add aggressively."):
        result = _result()
        result.decision_type = "buy"
        result.operation_advice = advice
        result.sentiment_score = 82
        result.confidence_level = "High"
        result.dashboard = {
            "sentiment_score": 82,
            "operation_advice": advice,
            "decision_type": "buy",
        }
        populate_decision_action_fields(result, explicit_action=None, align_with_score=False)
        advice_before = result.operation_advice

        adjustments = apply_daily_market_context_guardrail(
            result,
            daily_market_context=high_risk_context,
            report_language="en",
        )
        StockAnalysisPipeline._refresh_decision_action_for_final_result(
            result,
            report_type="simple",
            previous_operation_advice=advice_before,
        )

        assert "daily_market_context_buy_softened" in adjustments
        assert result.decision_type == "hold"
        assert result.operation_advice == "Watch"
        assert result.sentiment_score == 52
        assert result.action == "watch"
        signal_payload = build_decision_signal_payload_from_report(
            result,
            trace_id="trace-negated-add-normal",
            query_source="cli",
            report_type="simple",
            profile_source="auto_default",
        )
        assert signal_payload is not None
        assert signal_payload["action"] == "watch"
        assert signal_payload["score"] == 52


def test_decision_signal_extractor_ignores_non_finite_calibration_raw_score() -> None:
    for bad_raw in (math.inf, 10**400, True):
        result = _result()
        result.decision_type = "hold"
        result.operation_advice = "Watch"
        result.action = "watch"
        result.sentiment_score = 52
        result.dashboard = {
            "sentiment_score": 52,
            "decision_score_calibration": {
                "raw_score": bad_raw,
                "adjusted_score": 52,
                "final_action": "watch",
                "guardrail_reason": "daily_market_context_buy_softened",
            },
        }
        payload = build_decision_signal_payload_from_report(
            result,
            trace_id="trace-nonfinite-raw-score",
            query_source="cli",
            report_type="simple",
            profile_source="auto_default",
        )
        assert payload is not None
        assert payload["action"] == "watch"
        assert payload["score"] == 52
        assert payload["metadata"]["raw_score"] == 52


def test_multiline_english_negation_does_not_leak_to_next_buy_line() -> None:
    high_risk_context = {
        "region": "us",
        "trade_date": "2026-06-06",
        "summary": "Market cooling and elevated risk.",
        "risk_tags": ["high_risk"],
    }
    advice = "No need to hold at $20\nBuy now."
    result = _result()
    result.decision_type = "buy"
    result.operation_advice = advice
    result.sentiment_score = 82
    result.confidence_level = "High"
    result.dashboard = {
        "sentiment_score": 82,
        "operation_advice": advice,
        "decision_type": "buy",
    }
    advice_before = result.operation_advice

    adjustments = apply_daily_market_context_guardrail(
        result,
        daily_market_context=high_risk_context,
        report_language="en",
    )
    StockAnalysisPipeline._refresh_decision_action_for_final_result(
        result,
        report_type="simple",
        previous_operation_advice=advice_before,
    )

    assert "daily_market_context_buy_softened" in adjustments
    assert result.decision_type == "hold"
    assert result.operation_advice == "Watch"
    assert result.sentiment_score == 52
    assert result.action == "watch"
    signal_payload = build_decision_signal_payload_from_report(
        result,
        trace_id="trace-multiline-negation",
        query_source="cli",
        report_type="simple",
        profile_source="auto_default",
    )
    assert signal_payload is not None
    assert signal_payload["action"] == "watch"
    assert signal_payload["score"] == 52


def test_downgrade_reason_preserves_negated_add_hold_across_refresh_and_signal() -> None:
    high_risk_context = {
        "region": "us",
        "trade_date": "2026-06-06",
        "summary": "Market cooling and elevated risk.",
        "risk_tags": ["high_risk"],
    }
    advice = "Not recommended to add aggressively."
    result = _result()
    result.decision_type = "buy"
    result.operation_advice = advice
    result.sentiment_score = 82
    result.confidence_level = "High"
    result.dashboard = {
        "sentiment_score": 82,
        "operation_advice": advice,
        "decision_type": "buy",
        "decision_score_calibration": {
            "downgrade_reason": "Avoid raising concentration",
        },
    }
    populate_decision_action_fields(result, explicit_action=None, align_with_score=False)
    advice_before = result.operation_advice

    adjustments = apply_daily_market_context_guardrail(
        result,
        daily_market_context=high_risk_context,
        report_language="en",
    )
    StockAnalysisPipeline._refresh_decision_action_for_final_result(
        result,
        report_type="simple",
        previous_operation_advice=advice_before,
    )

    assert adjustments == []
    assert result.action == "hold"
    signal_payload = build_decision_signal_payload_from_report(
        result,
        trace_id="trace-downgrade-reason-hold",
        query_source="cli",
        report_type="simple",
        profile_source="auto_default",
    )
    assert signal_payload is not None
    assert signal_payload["action"] == "hold"
    assert signal_payload["score"] == 82


def test_persisted_calibration_downgrade_reason_preserves_hold_across_display_paths() -> None:
    from types import SimpleNamespace

    from api.v1.endpoints.analysis import _ensure_report_action_fields
    from api.v1.endpoints.history import _extract_guardrail_reason as history_extract_guardrail_reason
    from src.schemas.decision_action import build_action_fields
    from src.schemas.decision_scale import extract_decision_guardrail_reason
    from src.services.backtest_service import BacktestService
    from src.services.decision_signal_reassess_service import (
        _extract_guardrail_reason as reassess_extract_guardrail_reason,
    )
    from src.services.decision_signal_service import DecisionSignalService
    from src.services.report_builder_service import extract_guardrail_reason as report_extract_guardrail_reason

    raw_result = {
        "sentiment_score": 82,
        "operation_advice": "Not recommended to add aggressively.",
        "action": "hold",
        "report_language": "en",
        "dashboard": {
            "decision_score_calibration": {
                "downgrade_reason": "Avoid raising concentration",
            },
        },
    }
    expected_reason = "Avoid raising concentration"
    assert extract_decision_guardrail_reason(raw_result) == expected_reason
    assert history_extract_guardrail_reason(raw_result) == expected_reason
    assert report_extract_guardrail_reason(raw_result) == expected_reason
    assert (
        DecisionSignalService._history_guardrail_reason(
            raw=raw_result,
            operation_advice=raw_result["operation_advice"],
            score=82,
            raw_action="hold",
        )
        == expected_reason
    )
    assert (
        reassess_extract_guardrail_reason(
            raw_result,
            score=82,
            raw_action="hold",
        )
        == expected_reason
    )

    history_action = build_action_fields(
        operation_advice=raw_result["operation_advice"],
        explicit_action=raw_result["action"],
        report_type="simple",
        report_language="en",
        sentiment_score=82,
        guardrail_reason=history_extract_guardrail_reason(raw_result),
        align_with_score=True,
    )
    assert history_action["action"] == "hold"

    enriched_report = _ensure_report_action_fields(
        {
            "meta": {"report_type": "simple", "report_language": "en"},
            "summary": {
                "sentiment_score": 82,
                "operation_advice": raw_result["operation_advice"],
                "action": "hold",
            },
            "details": {"raw_result": raw_result},
        }
    )
    assert enriched_report["summary"]["action"] == "hold"

    backtest_row = SimpleNamespace(
        analysis_history_id=1,
        code="AAPL",
        analysis_date=None,
        eval_window_days=10,
        engine_version="v1.2",
        eval_status="completed",
        evaluated_at=None,
        operation_advice=raw_result["operation_advice"],
        position_recommendation="cash",
        start_price=None,
        end_close=None,
        max_high=None,
        min_low=None,
        stock_return_pct=None,
        direction_expected="flat",
        direction_correct=None,
        outcome="neutral",
        stop_loss=None,
        take_profit=None,
        hit_stop_loss=None,
        hit_take_profit=None,
        first_hit=None,
        first_hit_date=None,
        first_hit_trading_days=None,
        simulated_entry_price=None,
        simulated_exit_price=None,
        simulated_exit_reason=None,
        simulated_return_pct=None,
    )
    backtest_item = BacktestService._result_to_dict(backtest_row, raw_result=raw_result)
    assert backtest_item["action"] == "hold"
