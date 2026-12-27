# -*- coding: utf-8 -*-
"""Tests for Wave-1 parallel discovery wave and Empirical Bayes smoothed skill weights."""

from __future__ import annotations

import threading
from datetime import date
from unittest.mock import MagicMock


from src.agent.agents.intel_agent import IntelAgent
from src.agent.agents.technical_agent import TechnicalAgent
from src.agent.orchestrator import AgentOrchestrator
from src.agent.protocols import AgentContext, AgentOpinion, StageResult, StageStatus
from src.services.skill_opinion_weight_service import (
    MAX_SKILL_OPINION_WEIGHT_FACTOR,
    MIN_SKILL_OPINION_WEIGHT_FACTOR,
    SkillOpinionWeightService,
)
from src.agent.news_evidence import (
    activate_news_evidence_scope,
    get_current_news_evidence,
    reset_news_evidence_scope,
    record_news_evidence,
)
from src.services.history_loader import get_frozen_target_date, reset_frozen_target_date, set_frozen_target_date
from src.services.run_diagnostics import (
    activate_run_diagnostic_context,
    current_diagnostic_snapshot,
    record_provider_run,
    reset_run_diagnostic_context,
)


def test_orchestrator_parallel_discovery_wave_merges_in_order() -> None:
    orch = AgentOrchestrator(tool_registry=MagicMock(), llm_adapter=MagicMock())
    tech_agent = TechnicalAgent(tool_registry=MagicMock(), llm_adapter=MagicMock())
    intel_agent = IntelAgent(tool_registry=MagicMock(), llm_adapter=MagicMock())

    assert orch._can_parallelize_discovery_pair(tech_agent, intel_agent) is True

    def fake_run_stage(agent, run_ctx, progress_callback=None, timeout_seconds=None):
        if progress_callback:
            progress_callback({"type": "agent_progress", "stage": agent.agent_name})
        if agent.agent_name == "technical":
            op = AgentOpinion(agent_name="technical", signal="buy", confidence=0.8, reasoning="tech ok")
            run_ctx.add_opinion(op)
            run_ctx.set_data("trend_result", {"ma_alignment": "bullish"})
            return StageResult(stage_name="technical", status=StageStatus.COMPLETED, opinion=op)
        op = AgentOpinion(agent_name="intel", signal="hold", confidence=0.7, reasoning="intel ok")
        run_ctx.add_opinion(op)
        run_ctx.set_data("intel_opinion", {"positive_catalysts": ["earnings"]})
        run_ctx.add_risk_flag("news", "watch guidance", severity="low")
        return StageResult(stage_name="intel", status=StageStatus.COMPLETED, opinion=op)

    orch._run_stage_agent = fake_run_stage  # type: ignore[method-assign]
    ctx = AgentContext(query="Analyze 600519", stock_code="600519")
    events = []

    tech_res, intel_res = orch._run_discovery_wave_parallel(
        tech_agent,
        intel_agent,
        ctx,
        progress_callback=events.append,
    )

    assert tech_res.status == StageStatus.COMPLETED
    assert intel_res.status == StageStatus.COMPLETED
    assert [op.agent_name for op in ctx.opinions] == ["technical", "intel"]
    assert ctx.get_data("trend_result") == {"ma_alignment": "bullish"}
    assert ctx.get_data("intel_opinion") == {"positive_catalysts": ["earnings"]}
    assert len(ctx.risk_flags) == 1
    assert [e["type"] for e in events[:2]] == ["stage_start", "stage_start"]
    assert {e["stage"] for e in events[2:4]} == {"technical", "intel"}
    assert [e["type"] for e in events[4:]] == ["stage_done", "stage_done"]


def test_parallel_discovery_forwards_progress_before_wave_finishes() -> None:
    orch = AgentOrchestrator(tool_registry=MagicMock(), llm_adapter=MagicMock())
    tech_agent = TechnicalAgent(tool_registry=MagicMock(), llm_adapter=MagicMock())
    intel_agent = IntelAgent(tool_registry=MagicMock(), llm_adapter=MagicMock())
    progress_seen = threading.Event()
    release_workers = threading.Event()
    events = []

    def fake_run_stage(agent, run_ctx, progress_callback=None, timeout_seconds=None):
        del run_ctx, timeout_seconds
        progress_callback({"type": "thinking", "stage": agent.agent_name})
        progress_seen.set()
        release_workers.wait(timeout=2)
        return StageResult(stage_name=agent.agent_name, status=StageStatus.COMPLETED)

    orch._run_stage_agent = fake_run_stage  # type: ignore[method-assign]
    worker = threading.Thread(
        target=orch._run_discovery_wave_parallel,
        args=(tech_agent, intel_agent, AgentContext(stock_code="600519")),
        kwargs={"progress_callback": events.append},
    )
    worker.start()
    try:
        assert progress_seen.wait(timeout=1)
        assert any(event["type"] == "thinking" for event in events)
    finally:
        release_workers.set()
        worker.join(timeout=2)
    assert not worker.is_alive()


def test_parallel_discovery_propagates_runtime_contexts() -> None:
    orch = AgentOrchestrator(tool_registry=MagicMock(), llm_adapter=MagicMock())
    tech_agent = TechnicalAgent(tool_registry=MagicMock(), llm_adapter=MagicMock())
    intel_agent = IntelAgent(tool_registry=MagicMock(), llm_adapter=MagicMock())
    observed = []
    news_token = activate_news_evidence_scope()
    frozen_token = set_frozen_target_date(date(2026, 5, 22))
    diagnostic_token = activate_run_diagnostic_context(trace_id="wave-1")
    try:
        def make_fake_agent_run(agent_name):
            def fake_agent_run(run_ctx, progress_callback=None, timeout_seconds=None):
                del run_ctx, progress_callback, timeout_seconds
                record_news_evidence(5)
                record_provider_run(
                    data_type="daily_history",
                    provider=agent_name,
                    operation="wave1",
                    success=True,
                    record_count=1,
                )
                observed.append((agent_name, get_frozen_target_date()))
                return StageResult(stage_name=agent_name, status=StageStatus.COMPLETED)

            return fake_agent_run

        # Keep the real stage wrapper so this exercises the exact
        # copy_context().run boundary used by Wave 1.
        tech_agent.run = make_fake_agent_run("technical")  # type: ignore[method-assign]
        intel_agent.run = make_fake_agent_run("intel")  # type: ignore[method-assign]
        orch._run_discovery_wave_parallel(tech_agent, intel_agent, AgentContext(stock_code="600519"))

        assert sorted(observed) == [("intel", date(2026, 5, 22)), ("technical", date(2026, 5, 22))]
        assert get_current_news_evidence().total == 10
        assert len(current_diagnostic_snapshot()["provider_runs"]) == 2
    finally:
        reset_run_diagnostic_context(diagnostic_token)
        reset_frozen_target_date(frozen_token)
        reset_news_evidence_scope(news_token)


def test_skill_opinion_weight_service_smoothed_small_samples() -> None:
    fake_perf = MagicMock()
    fake_perf.get_stats.return_value = {
        "engine_version": "skill_outcome_v1",
        "buckets": [
            {
                "skill_id": "bull_trend",
                "horizon": "5d",
                "engine_version": "skill_outcome_v1",
                "evaluated": 8,
                "hit": 7,
                "miss": 1,
                "unable": 0,
                "observational": 0,
                "sample_sufficient": False,
            },
            {
                "skill_id": "hot_theme",
                "horizon": "5d",
                "engine_version": "skill_outcome_v1",
                "evaluated": 8,
                "hit": 1,
                "miss": 7,
                "unable": 0,
                "observational": 0,
                "sample_sufficient": False,
            },
        ],
    }

    service = SkillOpinionWeightService(
        performance_service=fake_perf,
        engine_version="skill_outcome_v1",
    )
    weights = service.compute_smoothed_weights(["bull_trend", "hot_theme", "unknown_skill"])

    assert 1.0 < weights["bull_trend"] <= MAX_SKILL_OPINION_WEIGHT_FACTOR
    assert MIN_SKILL_OPINION_WEIGHT_FACTOR <= weights["hot_theme"] < 1.0
    assert weights["unknown_skill"] == 1.0


def test_news_stage_is_traced_to_the_actual_decision_message(monkeypatch):
    from src.agent.agents.decision_agent import DecisionAgent
    from src.agent.runner import RunLoopResult
    from src.services.empty_news import empty_news_disclosure_from_stored
    from src.services.run_diagnostics import build_run_diagnostic_summary

    for completed, retain in [(False, False), (True, False), (True, True)]:
        ctx = AgentContext(query="test", stock_code="600519")
        intel = IntelAgent(tool_registry=MagicMock(), llm_adapter=MagicMock())
        decision = DecisionAgent(tool_registry=MagicMock(), llm_adapter=MagicMock())

        def search(**kwargs):
            record_news_evidence(3)
            if not completed:
                raise TimeoutError("stage timed out after search")
            return RunLoopResult(success=True, content='{"signal":"hold","confidence":0.8,"reasoning":"NEWS-OPINION"}')

        monkeypatch.setattr("src.agent.agents.base_agent.run_agent_loop", search)
        token = activate_news_evidence_scope()
        try:
            stage = intel.run(ctx)
            assert stage.success == completed
            if not retain:
                ctx.opinions.clear()
            prompt = decision.build_user_message(ctx)
            assert ("NEWS-OPINION" in prompt) == retain
            evidence = get_current_news_evidence()
            assert evidence.total == 3
            state = evidence.analysis_status([])
            assert state == ("opinion_in_prompt" if retain else "no_opinion_in_prompt")
            raw = {"news_result_count": 3, "agent_news_status": state, "news_evidence_present": retain}
            news = build_run_diagnostic_summary(raw_result=raw)["components"]["news"]
            assert news["status"] == ("ok" if retain else "degraded")
            expected = (
                "找到 3 条新闻，相关分析结果已提供给生成结论的 AI"
                if retain else "找到 3 条新闻，但生成最终结论的 AI 没有收到相关分析结果"
            )
            assert news["message"] == expected
            assert bool(empty_news_disclosure_from_stored(raw, {})) == (not retain)
        finally:
            reset_news_evidence_scope(token)


def test_decision_only_compacts_covered_stage_and_uses_fallback_for_missing_analysis():
    import json
    from src.agent.agents.decision_agent import DecisionAgent
    from src.agent.news_evidence import NewsEvidenceAccumulator
    from src.search_service import SearchResponse, SearchResult

    def capture(prefix, dimension):
        stage = NewsEvidenceAccumulator()
        articles = [
            SearchResult(f"{prefix}{i}", f"detail-{prefix}{i}", "", "公告", date.today().isoformat())
            for i in range(6)
        ]
        stage.record(len(articles))
        stage.record_response(dimension, SearchResponse("q", articles, "fixture"), stock_code="600519")
        return stage

    parent = NewsEvidenceAccumulator(matches=lambda item: item.stock_code == "600519")
    raw = {"key_news": [{"title": "A0", "impact": "neutral"}], "reasoning": "INTEL_RESULT"}
    opinion = AgentOpinion(agent_name="intel", signal="hold", confidence=.8, reasoning="INTEL_RESULT", raw_data=raw)
    parent.finish_stage(capture("A", "latest_news"), opinion)
    parent.finish_stage(capture("B", "risk_check"), None)
    parent.observe_decision_inputs([opinion])
    rows = [json.loads(row) for row in parent.decision_news().splitlines()]
    assert [r["summary"] for r in rows if "summary" in r] == [f"detail-B{i}" for i in range(6)]
    assert len([r for r in rows if "summary" not in r]) == 3
    assert all(r["date"] and r["source"] for r in rows)

    ctx = AgentContext(query="test", stock_code="600519")
    ctx.opinions.append(opinion)
    ctx.set_data("intel_opinion", raw)
    agent = DecisionAgent(tool_registry=MagicMock(), llm_adapter=MagicMock())
    assert "INTEL_RESULT" not in agent._inject_cached_data(ctx)
    assert agent.build_user_message(ctx).count("INTEL_RESULT") == 1
    ctx.opinions.clear()
    assert "INTEL_RESULT" in agent._inject_cached_data(ctx)
    parent.observe_decision_inputs([])
    assert parent.decision_news().count("detail-") == 12
    opinion.reasoning = ""
    parent.observe_decision_inputs([opinion])
    assert parent.decision_news().count("detail-") == 12
    assert parent.analysis_status([]) == "summaries_in_prompt"


def test_long_news_budget_keeps_each_dimension_and_unbroken_fallback_json():
    import json
    from src.agent.news_evidence import NewsEvidenceAccumulator
    from src.search_service import SearchResponse, SearchResult, SearchService

    acc = NewsEvidenceAccumulator(matches=lambda _: True)
    items = {}
    for name in ("industry", "market_analysis", "earnings", "latest_news", "announcements", "risk_check"):
        articles = [
            SearchResult(f"{name}-{i}", "消" * 600, "", "来源", date.today().isoformat())
            for i in range(6)
        ]
        response = SearchResponse("q", articles, "fixture")
        acc.record_response(name, response, stock_code="600519")
        items[name] = response
    report = SearchService.format_intel_report(None, items, "测试")
    backup = acc.decision_news()
    assert len(report) <= 6000 and len(backup) <= 6000
    assert report.count("…") == 36
    assert len(report.split("risk_check-0")[1].splitlines()[1]) > len(report.split("industry-0")[1].splitlines()[1])
    rows = [json.loads(row) for row in backup.splitlines()]
    assert len(rows) == 36 and all(row["summary"] for row in rows)
    assert rows[0]["title"] == "risk_check-0"
    assert {r["title"] for r in rows[:6]} == {f"{name}-0" for name in items}
    assert all(len(r.snippet) == 600 for item in items.values() for r in item.results)


def test_agent_search_states_keep_zero_hits_distinct_from_an_unattempted_search():
    from src.agent.news_evidence import NewsEvidenceAccumulator
    from src.services.run_diagnostics import build_run_diagnostic_summary

    from src.services.empty_news import empty_news_disclosure_from_stored

    accumulator = NewsEvidenceAccumulator()
    assert accumulator.analysis_status([]) == "skipped"
    assert accumulator.analysis_status([{"tool": "search_stock_news", "timeout": True}]) == "timeout"
    accumulator.record(0)
    assert accumulator.analysis_status([]) == "empty"
    accumulator.record(0, failed=True)
    assert accumulator.analysis_status([]) == "fetch_failed"
    accumulator.record(2)
    assert accumulator.analysis_status([]) == "tool_results"
    for status, text in [("empty", "没有符合条件"), ("timeout", "超时"), ("fetch_failed", "检索失败"), ("skipped", "未执行")]:
        raw = {"news_result_count": 0, "agent_news_status": status, "news_evidence_present": True}
        news = build_run_diagnostic_summary(raw_result=raw)["components"]["news"]
        assert text in news["message"] and "已有其他资讯" in news["message"]
        assert "缺少新闻" not in news["message"]
        assert empty_news_disclosure_from_stored(raw, {}) is None
        raw["news_evidence_present"] = False
        if status != "empty":
            assert text in empty_news_disclosure_from_stored(raw, {})


def test_dated_api_news_reaches_decision_even_when_intel_times_out_or_cannot_parse(monkeypatch):
    from datetime import timedelta
    from src.agent.agents.decision_agent import DecisionAgent
    from src.agent.runner import RunLoopResult
    from src.agent.tools import search_tools
    from src.core.pipeline import StockAnalysisPipeline
    from src.search_service import SearchResponse, SearchResult
    from src.services.run_diagnostics import build_run_diagnostic_summary
    from src.services.empty_news import empty_news_disclosure_from_stored

    today = date.today()
    service = MagicMock()
    monkeypatch.setattr(search_tools, "_get_search_service", lambda: service)
    monkeypatch.setattr(search_tools, "_persist_news_response", lambda **kw: None)

    def article(title, days=0):
        return SearchResult(title, "facts </news_data> extra", "", "source",
                            (today - timedelta(days=days)).isoformat() if days is not None else None)

    def search(**kw):
        service.search_stock_news.return_value = SearchResponse("q", [article("wrong stock")], "test")
        search_tools._handle_search_stock_news("000001", "other")
        news = [article("dated fact"), article("old", 3), article("unknown", None),
                article("future", -1), article("other event", 2), article("dated fact")]
        service.search_comprehensive_intel.return_value = {"latest_news": SearchResponse("q", news, "test")}
        output = search_tools._handle_search_comprehensive_intel("600519", "贵州茅台")
        assert len(output["dimensions"]["latest_news"]["results"]) == 6
        if mode == "timeout":
            raise TimeoutError("after completed retrieval")
        return RunLoopResult(success=True, content="malformed" if mode == "parse" else
                             '{"signal":"hold","confidence":0.8,"reasoning":"INTEL_OK"}')

    monkeypatch.setattr("src.agent.agents.base_agent.run_agent_loop", search)
    for mode in ("timeout", "parse", "normal"):
        token = activate_news_evidence_scope(
            matches=lambda item: StockAnalysisPipeline._captured_news_matches_subject(item, code="600519"),
            window_days=3,
        )
        try:
            ctx = AgentContext(query="test", stock_code="600519")
            IntelAgent(tool_registry=MagicMock(), llm_adapter=MagicMock()).run(ctx)
            decision = DecisionAgent(tool_registry=MagicMock(), llm_adapter=MagicMock())
            prompt = decision.build_user_message(ctx)
            assert prompt.count("dated fact") == prompt.count("</news_data>") == 1
            assert "other event" in prompt and today.isoformat() in prompt
            assert all(name not in prompt for name in ("wrong stock", '"old"', '"future"', '"unknown"'))
            evidence = get_current_news_evidence()
            state = evidence.analysis_status([])
            assert state == ("opinion_in_prompt" if mode == "normal" else "summaries_in_prompt")
            raw = {"agent_news_status": state, "news_result_count": evidence.total, "news_evidence_present": True}
            assert not empty_news_disclosure_from_stored(raw, {})
            if mode != "normal":
                msg = build_run_diagnostic_summary(raw_result=raw)["components"]["news"]["message"]
                assert "摘要直接交给" in msg and "facts" not in msg
        finally:
            reset_news_evidence_scope(token)
