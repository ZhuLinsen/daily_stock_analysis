"""Offline Agent report regressions for #1655 P6."""

import json
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import pytest

from api.v1.schemas.history import AnalysisReport
from data_provider.base import DataFetcherManager
from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote
from src.agent.executor import AgentResult
from src.agent.llm_adapter import ToolCall
from src.agent.runner import _execute_tools
from src.agent.runtime_facts import AgentRuntimeFacts
from src.agent.tools import search_tools
from src.agent.tools.registry import ToolRegistry
from src.config import Config
from src.core.pipeline import StockAnalysisPipeline
from src.enums import ReportType
from src.schemas.report_schema import AnalysisReportSchema
from src.search_service import SearchResponse, SearchService
from src.services.report_builder_service import build_analysis_report_payload
from src.services.run_diagnostics import build_run_diagnostic_summary
from src.stock_analyzer import TrendAnalysisResult


CASES = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "agent_data_quality.json").read_text(encoding="utf-8")
)
NOW = "2026-06-02T10:30:00+08:00"


def _run_search(context, subject, trace):
    """Run registered search tools and the real formatter with offline provider responses."""
    registry = ToolRegistry()
    registry.register(search_tools.search_stock_news_tool)
    registry.register(search_tools.search_comprehensive_intel_tool)
    failures = context["tool_failures"]
    empty = SearchResponse("fixture", context["news"], "fixture")
    failed = SearchResponse("fixture", [], "fixture", success=False, error_message="private provider detail")
    response = failed if "provider_failure" in failures else empty
    release = Event()
    service = SearchService()
    service._providers = [Mock(is_available=True)]

    def search(*args, **kwargs):
        """Keep a timed-out call blocked until the runner has recorded it."""
        if "timeout" in failures:
            release.wait(30)
        return response

    service.search_stock_news = search
    service.search_comprehensive_intel = lambda **kwargs: {
        "latest_news": response, "risk_check": failed if "risk_check" in failures else response,
    }
    if "provider_exception" in failures:
        setattr(service, context["tool"], Mock(side_effect=RuntimeError("private provider detail")))
    if "invalid_arguments" in failures:
        subject = {"stock_code": subject["stock_code"]}
    call = ToolCall(id="fixture", name=context["tool"], arguments=subject)
    with patch.object(search_tools, "_get_search_service", return_value=service):
        try:
            # A deadline exercises staged evidence merging even when the tool completes normally.
            return _execute_tools(
                [call], registry, 1, None, trace,
                tool_call_timeout_seconds=0.05 if "timeout" in failures else 60,
            )[0]["result_str"]
        finally:
            release.set()


def _quote(code, metadata):
    """Use the manager's real cache TTL comparison with a fixed acquisition time."""
    manager = DataFetcherManager.__new__(DataFetcherManager)
    quote = UnifiedRealtimeQuote(
        code=code, price=100, source=RealtimeSource(metadata["source"]),
        provider_timestamp=metadata.get("provider_timestamp", NOW),
    )
    with patch.object(manager, "_utc_now_iso", return_value=metadata.get("fetched_at", NOW)):
        return manager._enrich_realtime_quote(
            quote, realtime_cache_ttl=metadata.get("realtime_cache_ttl", 600), fallback_from=metadata.get("fallback_from"),
        )


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
def test_agent_data_quality_boundaries(case):
    """Follow tool evidence through Pipeline, guardrails and both report contracts."""
    identity, context = case["market_identity"], case["provided_context"]
    code = identity["code"]
    subject = {"stock_code": code, "stock_name": "测试标的"}
    quote = _quote(code, context.get("quote", {"source": "tencent"}))
    phase = {
        "phase": identity["phase"], "market": identity["market"], "market_local_time": NOW,
        "is_trading_day": True, "is_market_open_now": True, "is_partial_bar": True, "warnings": [],
    }
    trace, messages = [], []

    def run(*args, **kwargs):
        """Substitute only the model response, running tools inside the evidence scope."""
        if "tool" in context:
            messages.append(_run_search(context, subject, trace))
        # A full model-supplied list must not hide or contradict observed limitations.
        limits = ["a", "b", "c", "d", "e"]
        if context.get("tool_failures") or "search_skipped" in case["scenario_tags"]:
            limits[:3] = ["news: empty", "news: fetch_failed", "news: timeout"]
        return AgentResult(
            success=True, content="{}", tool_calls_log=trace, runtime_facts=AgentRuntimeFacts(),
            dashboard={
                "sentiment_score": 80, "trend_prediction": "看多", "operation_advice": "买入",
                "decision_type": "buy", "confidence_level": "高", "analysis_summary": "测试分析",
                "dashboard": {"phase_decision": {"data_limitations": limits}},
            },
        )

    with (
        patch("src.core.pipeline.get_db") as get_db,
        patch("src.core.pipeline.DataFetcherManager"),
        patch("src.core.pipeline.GeminiAnalyzer"),
        patch("src.core.pipeline.NotificationService"),
        patch("src.core.pipeline.SearchService") as search,
        patch("src.agent.factory.build_agent_executor") as build,
        patch.object(StockAnalysisPipeline, "_ensure_agent_history", return_value=False),
        patch.object(StockAnalysisPipeline, "_load_persisted_intelligence_context", return_value=None),
    ):
        get_db.return_value.get_analysis_context.return_value = {"today": {"close": 100}, "yesterday": {"close": 99}}
        search.return_value.is_available = True
        search.return_value.search_stock_news.return_value = SearchResponse("post-hoc", [], "fixture")
        build.return_value.run.side_effect = run
        pipeline = StockAnalysisPipeline(config=Config(report_language="zh"))
        result = pipeline._analyze_with_agent(
            code=code, stock_name=subject["stock_name"], report_type=ReportType.SIMPLE,
            query_id=case["id"], realtime_quote=quote, chip_data=None,
            market_phase_context=phase, market_phase_summary=phase,
            trend_result=TrendAnalysisResult(code=code, current_price=100, ma5=99),
        )

    assert result is not None and result.success
    saved = get_db.return_value.save_analysis_history.call_args.kwargs
    payload = build_analysis_report_payload(
        {"details": {"raw_result": saved["result"].to_dict()}},
        query_id=case["id"], stock_code=code, context_snapshot=saved["context_snapshot"],
    )
    public = AnalysisReport.model_validate(payload)
    report = AnalysisReportSchema.model_validate(public.details.raw_result)
    decision = report.dashboard.phase_decision
    assert decision.phase_context["phase"] == identity["phase"]
    assert report.dashboard.agent_disagreement_explanation.final_action == public.summary.action
    assert len(decision.data_limitations) <= 5
    labels = set(decision.data_limitations)
    if (
        public.summary.action == "buy"
        and report.confidence_level == "高"
        and decision.phase_context["phase"] == "intraday"
    ):
        labels.add("high_confidence_intraday_buy")
    assert set(case["expected_disclosures"]) <= labels
    assert labels.isdisjoint(case["forbidden_claims"])
    assert "private provider detail" not in public.model_dump_json()

    if "tool" in context or "search_skipped" in case["scenario_tags"]:
        expected = {
            "news: empty": ("degraded", "搜索无结果"),
            "news: fetch_failed": ("degraded", "检索失败"),
            "news: timeout": ("degraded", "检索超时"),
        }
        status, message = next(
            (expected[item] for item in case["expected_disclosures"] if item in expected),
            ("degraded", "未执行"),
        )
        assert saved["context_snapshot"]["news_result_count"] == 0
        for snapshot in (saved["context_snapshot"], None):
            summary = build_run_diagnostic_summary(context_snapshot=snapshot, raw_result=result.to_dict())
            news = summary["components"]["news"]
            assert news["status"] == status and message in news["message"]
            assert news["details"]["record_count"] == 0
            if "search_skipped" in case["scenario_tags"]:
                assert "新闻未进入本次分析输入" in summary["copy_text"]
            assert "private provider detail" not in summary["copy_text"]

    if "tool" in context:
        assert "private provider detail" not in messages[0]
        assert trace[0]["success"] is (not context["tool_failures"] or "partial" in case["scenario_tags"])
        assert bool(trace[0].get("timeout")) == ("timeout" in case["scenario_tags"])
        assert result.news_result_count == 0 and not result.news_evidence_present
        assert public.details.empty_news_disclosure
    else:
        overview = public.details.analysis_context_pack_overview
        block = next(block for block in overview.blocks if block.key == "quote")
        assert block.source == context["quote"]["source"]
        if "fresh_quote" in case["scenario_tags"]:
            assert block.status == "available"
            assert "high_confidence_intraday_buy" in labels
        else:
            assert block.status == ("stale" if "stale_quote" in case["scenario_tags"] else "fallback")
            assert report.confidence_level == "中"


def test_search_context_does_not_report_provider_failure_as_a_zero_hit():
    """The single-response context must not turn a failed request into an empty list."""
    failure = SearchResponse("fixture", [], "fixture", success=False, error_message="private provider detail")
    empty = SearchResponse("fixture", [], "fixture")
    assert "未找到相关结果" in empty.to_context()
    assert "搜索失败" in failure.to_context()
    assert "未找到相关结果" not in failure.to_context()
    assert "private provider detail" not in failure.to_context()
