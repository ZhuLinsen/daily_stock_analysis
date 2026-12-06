# -*- coding: utf-8 -*-
"""Tests for agent progress stream event helpers."""

import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


from src.agent.agents.base_agent import BaseAgent
from src.agent.llm_adapter import LLMResponse
from src.agent.orchestrator import AgentOrchestrator
from src.agent.protocols import AgentContext, StageResult, StageStatus
from src.agent.runner import _summarize_tool_result, run_agent_loop
from src.agent.stream_events import stream_event
from src.agent.tools.registry import ToolDefinition, ToolParameter, ToolRegistry


def _make_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="echo",
            description="Echoes the message",
            parameters=[
                ToolParameter(name="message", type="string", description="Message"),
            ],
            handler=lambda message: {"echo": message},
        )
    )
    return registry


class _StreamTestAgent(BaseAgent):
    max_steps = 1

    def __init__(self, agent_name, tool_registry, llm_adapter):
        super().__init__(tool_registry=tool_registry, llm_adapter=llm_adapter)
        self.agent_name = agent_name

    def system_prompt(self, ctx: AgentContext) -> str:
        return f"{self.agent_name} system"

    def build_user_message(self, ctx: AgentContext) -> str:
        return ctx.query

    def post_process(self, ctx: AgentContext, raw_text: str) -> None:
        if self.agent_name == "decision":
            ctx.set_data("final_dashboard_raw", raw_text)
        return None


def test_stream_event_keeps_legacy_fields_and_drops_none() -> None:
    event = stream_event(
        "tool_done",
        step=2,
        tool="echo",
        success=False,
        duration=0.0,
        message=None,
    )

    assert event == {
        "type": "tool_done",
        "step": 2,
        "tool": "echo",
        "success": False,
        "duration": 0.0,
    }


def test_stream_event_supports_stage_metadata() -> None:
    event = stream_event(
        "stage_start",
        stage="decision",
        message="Starting decision analysis...",
        meta={"mode": "single"},
    )

    assert event["type"] == "stage_start"
    assert event["stage"] == "decision"
    assert event["message"] == "Starting decision analysis..."
    assert event["meta"] == {"mode": "single"}


def test_run_agent_loop_emits_paired_stage_and_legacy_progress_events() -> None:
    adapter = MagicMock()
    adapter.call_with_tools.return_value = LLMResponse(
        content="Done.",
        tool_calls=[],
        usage={},
        provider="openai",
        model="openai/gpt-test",
    )
    events = []

    result = run_agent_loop(
        messages=[{"role": "user", "content": "Analyze"}],
        tool_registry=_make_registry(),
        llm_adapter=adapter,
        max_steps=1,
        progress_callback=events.append,
    )

    assert result.success is True
    assert events[0] == {
        "type": "stage_start",
        "stage": "agent_loop",
        "message": "Starting agent analysis...",
    }
    assert events[-1]["type"] == "stage_done"
    assert events[-1]["stage"] == "agent_loop"
    assert events[-1]["status"] == "completed"
    assert "duration" in events[-1]
    assert any(event["type"] == "thinking" and "step" in event for event in events)
    assert any(event["type"] == "generating" and "step" in event for event in events)


def test_orchestrator_real_agent_path_does_not_emit_nested_agent_loop_stage() -> None:
    adapter = MagicMock()
    adapter.call_with_tools.side_effect = [
        LLMResponse(
            content="Technical done.",
            tool_calls=[],
            usage={},
            provider="openai",
            model="openai/gpt-test",
        ),
        LLMResponse(
            content="Decision done.",
            tool_calls=[],
            usage={},
            provider="openai",
            model="openai/gpt-test",
        ),
    ]
    registry = _make_registry()
    orch = AgentOrchestrator(
        tool_registry=registry,
        llm_adapter=adapter,
        mode="quick",
        config=SimpleNamespace(agent_orchestrator_timeout_s=0),
    )
    ctx = AgentContext(query="Analyze 600519", stock_code="600519")
    agents = [
        _StreamTestAgent("technical", registry, adapter),
        _StreamTestAgent("decision", registry, adapter),
    ]
    events = []

    with patch.object(orch, "_build_agent_chain", return_value=agents):
        result = orch._execute_pipeline(
            ctx,
            parse_dashboard=False,
            progress_callback=events.append,
        )

    assert result.success is True
    assert result.content == "Decision done."
    stage_events = [
        (event["type"], event.get("stage"))
        for event in events
        if event["type"] in {"stage_start", "stage_done"}
    ]
    assert stage_events == [
        ("stage_start", "technical"),
        ("stage_done", "technical"),
        ("stage_start", "decision"),
        ("stage_done", "decision"),
    ]
    assert ("stage_start", "agent_loop") not in stage_events
    assert ("stage_done", "agent_loop") not in stage_events
    assert any(event["type"] == "thinking" for event in events)
    assert any(event["type"] == "generating" for event in events)


def test_orchestrator_emits_stage_start_and_done_events() -> None:
    orch = AgentOrchestrator(
        tool_registry=_make_registry(),
        llm_adapter=MagicMock(),
        mode="quick",
        config=SimpleNamespace(agent_orchestrator_timeout_s=0),
    )
    ctx = AgentContext(query="Analyze 600519", stock_code="600519")
    agents = [
        SimpleNamespace(agent_name="technical"),
        SimpleNamespace(agent_name="decision"),
    ]
    events = []

    def _run_stage(agent, run_ctx, **_kwargs):
        if agent.agent_name == "decision":
            run_ctx.set_data("final_dashboard_raw", "Done.")
        return StageResult(
            stage_name=agent.agent_name,
            status=StageStatus.COMPLETED,
            duration_s=0.25,
            meta={"models_used": [f"mock/{agent.agent_name}"]},
        )

    with patch.object(orch, "_build_agent_chain", return_value=agents), patch.object(
        orch,
        "_run_stage_agent",
        side_effect=_run_stage,
    ):
        result = orch._execute_pipeline(
            ctx,
            parse_dashboard=False,
            progress_callback=events.append,
        )

    assert result.success is True
    assert result.content == "Done."
    assert events == [
        {
            "type": "stage_start",
            "stage": "technical",
            "message": "Starting technical analysis...",
        },
        {
            "type": "stage_done",
            "stage": "technical",
            "status": "completed",
            "duration": 0.25,
        },
        {
            "type": "stage_start",
            "stage": "decision",
            "message": "Starting decision analysis...",
        },
        {
            "type": "stage_done",
            "stage": "decision",
            "status": "completed",
            "duration": 0.25,
        },
    ]


def test_orchestrator_emits_stage_done_before_timeout_after_stage() -> None:
    orch = AgentOrchestrator(
        tool_registry=_make_registry(),
        llm_adapter=MagicMock(),
        mode="quick",
        config=SimpleNamespace(agent_orchestrator_timeout_s=1),
    )
    ctx = AgentContext(query="Analyze 600519", stock_code="600519")
    agents = [SimpleNamespace(agent_name="technical")]
    events = []

    def _run_stage(agent, _run_ctx, **_kwargs):
        return StageResult(
            stage_name=agent.agent_name,
            status=StageStatus.COMPLETED,
            duration_s=0.25,
            meta={"models_used": ["mock/technical"]},
        )

    time_values = iter([0.0, 0.0])

    def _time():
        return next(time_values, 1.1)

    with patch.object(orch, "_build_agent_chain", return_value=agents), patch.object(
        orch,
        "_run_stage_agent",
        side_effect=_run_stage,
    ), patch("src.agent.orchestrator.time.time", side_effect=_time):
        result = orch._execute_pipeline(
            ctx,
            parse_dashboard=False,
            progress_callback=events.append,
        )

    assert result.success is False
    assert result.error == "Pipeline timed out after 1.10s (limit: 1s)"
    assert events == [
        {
            "type": "stage_start",
            "stage": "technical",
            "message": "Starting technical analysis...",
        },
        {
            "type": "stage_done",
            "stage": "technical",
            "status": "completed",
            "duration": 0.25,
        },
        {
            "type": "pipeline_timeout",
            "stage": "technical",
            "elapsed": 1.1,
            "timeout": 1,
        },
    ]


def test_orchestrator_emits_budget_skipped_before_unstarted_stage() -> None:
    orch = AgentOrchestrator(
        tool_registry=_make_registry(),
        llm_adapter=MagicMock(),
        mode="quick",
        config=SimpleNamespace(agent_orchestrator_timeout_s=20),
    )
    ctx = AgentContext(query="Analyze 600519", stock_code="600519")
    ctx.meta["response_mode"] = "chat"
    agents = [
        SimpleNamespace(agent_name="technical"),
        SimpleNamespace(agent_name="decision"),
    ]
    events = []

    def _run_stage(agent, run_ctx, **_kwargs):
        run_ctx.set_data("final_response_text", "Technical partial.")
        return StageResult(
            stage_name=agent.agent_name,
            status=StageStatus.COMPLETED,
            duration_s=0.25,
            meta={"models_used": [f"mock/{agent.agent_name}"]},
        )

    time_values = iter([0.0, 0.0, 6.0, 6.0])

    def _time():
        return next(time_values, 6.0)

    with patch.object(orch, "_build_agent_chain", return_value=agents), patch.object(
        orch,
        "_run_stage_agent",
        side_effect=_run_stage,
    ), patch("src.agent.orchestrator.time.time", side_effect=_time):
        result = orch._execute_pipeline(
            ctx,
            parse_dashboard=False,
            progress_callback=events.append,
        )

    assert result.success is True
    assert result.content == "Technical partial."
    assert result.error == (
        "Pipeline skipped before stage 'decision' due to insufficient budget "
        "(14.0s remaining, minimum 15s required)"
    )
    assert events == [
        {
            "type": "stage_start",
            "stage": "technical",
            "message": "Starting technical analysis...",
        },
        {
            "type": "stage_done",
            "stage": "technical",
            "status": "completed",
            "duration": 0.25,
        },
        {
            "type": "pipeline_budget_skipped",
            "stage": "decision",
            "elapsed": 6.0,
            "timeout": 20,
            "remaining": 14.0,
            "minimum": 15,
            "reason": "insufficient_budget",
            "message": "Skipped decision analysis due to insufficient remaining budget",
        },
    ]
    assert "pipeline_timeout" not in {event["type"] for event in events}
    assert ("stage_start", "decision") not in {
        (event["type"], event.get("stage")) for event in events
    }


def test_summarize_tool_result_formats_common_tools_and_redacts_safely() -> None:
    import json
    from src.agent.llm_adapter import ToolCall

    quote_summary = _summarize_tool_result(
        "get_realtime_quote",
        {"stock_code": "600519"},
        json.dumps({"code": "600519", "price": 1880.5, "change_pct": 1.25}),
        success=True,
    )
    assert quote_summary == "600519 1880.50 (+1.25%)"

    trend_summary = _summarize_tool_result(
        "analyze_trend",
        {"stock_code": "600519"},
        json.dumps({"code": "600519", "ma_alignment": "多头排列", "signal_score": 82, "rsi_12": 58.24}),
        success=True,
    )
    assert trend_summary == "多头排列 · score 82 · RSI 58.2"

    stale_trend_summary = _summarize_tool_result(
        "analyze_trend",
        {"stock_code": "600519"},
        json.dumps({
            "code": "600519",
            "ma_alignment": "多头排列",
            "signal_score": 82,
            "rsi_12": 58.24,
            "data_date": "2026-04-01",
            "is_stale": True,
            "stale_warning": "Provider fallback unavailable",
        }),
        success=True,
    )
    assert stale_trend_summary == "[stale 2026-04-01] · 多头排列 · score 82 · RSI 58.2"
    assert stale_trend_summary != trend_summary

    stale_trend_no_date = _summarize_tool_result(
        "analyze_trend",
        {"stock_code": "600519"},
        json.dumps({
            "code": "600519",
            "ma_alignment": "多头排列",
            "signal_score": 82,
            "rsi_12": 58.24,
            "data_date": None,
            "is_stale": True,
        }),
        success=True,
    )
    assert stale_trend_no_date == "[stale] · 多头排列 · score 82 · RSI 58.2"

    stale_trend_long = _summarize_tool_result(
        "analyze_trend",
        {"stock_code": "600519"},
        json.dumps({
            "code": "600519",
            "ma_alignment": "多头排列 " + ("趋势延续" * 30),
            "signal_score": 82,
            "rsi_12": 58.24,
            "data_date": "2026-04-01",
            "is_stale": True,
        }),
        success=True,
    )
    assert stale_trend_long is not None
    assert stale_trend_long.startswith("[stale 2026-04-01]")
    assert len(stale_trend_long) <= 80

    history_summary = _summarize_tool_result(
        "get_daily_history",
        {"stock_code": "600519", "days": 60},
        json.dumps({
            "code": "600519",
            "actual_records": 2,
            "data": [{"date": "2026-01-05 00:00:00"}, {"date": "2026-04-03T00:00:00"}],
        }),
        success=True,
    )
    assert history_summary == "600519 · 2 bars (2026-01-05~2026-04-03)"

    stale_history_summary = _summarize_tool_result(
        "get_daily_history",
        {"stock_code": "600519", "days": 60},
        json.dumps({
            "code": "600519",
            "source": "db_cache_stale",
            "actual_records": 2,
            "data": [{"date": "2026-01-05"}, {"date": "2026-03-28"}],
        }),
        success=True,
    )
    assert stale_history_summary == "[stale] · 600519 · 2 bars (2026-01-05~2026-03-28)"

    news_summary = _summarize_tool_result(
        "search_stock_news",
        {"stock_code": "AAPL"},
        json.dumps({"success": True, "results_count": 4, "results": [{}, {}, {}, {}]}),
        success=True,
    )
    assert news_summary == "AAPL · 4 articles"

    # Redaction, <=80 char bound, and exception-free fallback
    long_dirty = _summarize_tool_result(
        "analyze_trend",
        {"stock_code": "AAPL"},
        json.dumps({
            "ma_alignment": "Bearer secret_tok_123456 https://internal.example/api?api_key=abc123456 " + ("X" * 90),
            "signal_score": 70,
        }),
        success=True,
    )
    assert long_dirty is not None
    assert len(long_dirty) <= 80
    assert "secret_tok" not in long_dirty
    assert "https://" not in long_dirty
    assert "abc123456" not in long_dirty

    assert _summarize_tool_result("get_realtime_quote", {"stock_code": "AAPL"}, "{not-json", success=True) is None
    assert _summarize_tool_result("get_realtime_quote", {"stock_code": "AAPL"}, "{}", success=False) == "AAPL · unavailable"
    assert _summarize_tool_result("get_realtime_quote", {"stock_code": "AAPL"}, "{}", success=False, timed_out=True) == "AAPL · timed out"
    assert _summarize_tool_result("get_realtime_quote", {"stock_code": "AAPL"}, "{}", success=False, guarded=True) == "scope guard blocked"
    assert _summarize_tool_result("echo", {"message": "hi"}, '{"echo": "hi"}', success=True) is None
    assert _summarize_tool_result("echo", {"message": "hi"}, "{}", success=False, timed_out=True) is None
    assert _summarize_tool_result("echo", {"message": "hi"}, "{}", success=False, guarded=True) is None

    # End-to-end run_agent_loop tool_done event includes summary (and stale marker) while preserving legacy fields
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="get_realtime_quote",
            description="Quote",
            parameters=[ToolParameter(name="stock_code", type="string", description="code")],
            handler=lambda stock_code: {"code": stock_code, "price": 195.4, "change_pct": -0.85},
        )
    )
    registry.register(
        ToolDefinition(
            name="analyze_trend",
            description="Trend",
            parameters=[ToolParameter(name="stock_code", type="string", description="code")],
            handler=lambda stock_code: {
                "code": stock_code,
                "ma_alignment": "多头排列",
                "signal_score": 82,
                "rsi_12": 58.2,
                "data_date": "2026-04-01",
                "is_stale": True,
                "stale_warning": "cached bars only",
            },
        )
    )
    adapter = MagicMock()
    adapter.call_with_tools.side_effect = [
        LLMResponse(
            content="",
            tool_calls=[
                ToolCall(id="tc1", name="get_realtime_quote", arguments={"stock_code": "AAPL"}),
                ToolCall(id="tc2", name="analyze_trend", arguments={"stock_code": "AAPL"}),
            ],
            usage={},
            provider="openai",
            model="openai/gpt-test",
        ),
        LLMResponse(content="Done.", tool_calls=[], usage={}, provider="openai", model="openai/gpt-test"),
    ]
    emitted = []
    loop_res = run_agent_loop(
        messages=[{"role": "user", "content": "Check AAPL"}],
        tool_registry=registry,
        llm_adapter=adapter,
        max_steps=3,
        progress_callback=emitted.append,
    )
    assert loop_res.success is True
    done_by_tool = {e["tool"]: e for e in emitted if e["type"] == "tool_done"}
    done_evt = done_by_tool["get_realtime_quote"]
    assert done_evt["step"] == 1
    assert done_evt["tool"] == "get_realtime_quote"
    assert done_evt["success"] is True
    assert isinstance(done_evt["duration"], (int, float))
    assert done_evt["summary"] == "AAPL 195.40 (-0.85%)"
    trend_evt = done_by_tool["analyze_trend"]
    assert trend_evt["success"] is True
    assert trend_evt["summary"] == "[stale 2026-04-01] · 多头排列 · score 82 · RSI 58.2"
