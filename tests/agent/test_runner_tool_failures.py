# -*- coding: utf-8 -*-
"""Runner, concurrency, wire-safety, and multi-agent tests for P5 tool failure semantics."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from src.agent.agents.base_agent import BaseAgent
from src.agent.llm_adapter import LLMResponse, LLMToolAdapter, ToolCall
from src.agent.orchestrator import AgentOrchestrator
from src.agent.protocols import AgentContext, AgentOpinion, StageResult, StageStatus
from src.agent.runner import run_agent_loop
from src.agent.stock_scope import StockIdentity, StockScope
from src.agent.tool_semantics import (
    ADVISORY_TOOL_FIELD,
    MAX_ADVISORY_CHARS,
    DataImpact,
    TaskType,
    ToolErrorType,
    ToolFailureFact,
    ToolFailureLedger,
    TrustedModelHintCode,
    inject_advisory_into_call_messages,
)
from src.agent.tools.registry import ToolDefinition, ToolParameter, ToolPolicy, ToolRegistry
from src.llm.anthropic_transport import build_anthropic_payload
from src.llm.gemini_transport import build_gemini_payload
from src.llm.openai_transport import build_chat_completions_payload, build_responses_api_payload


def _register_stock_tool(
    registry: ToolRegistry,
    name: str,
    handler,
    *,
    category: str = "data",
    policy: ToolPolicy | None = None,
) -> None:
    registry.register(
        ToolDefinition(
            name=name,
            description=f"Test tool {name}",
            parameters=[
                ToolParameter(
                    name="stock_code",
                    type="string",
                    description="Stock code",
                    required=True,
                )
            ],
            handler=handler,
            category=category,
            policy=policy or ToolPolicy.unknown(),
        )
    )


# ---------------------------------------------------------------------------
# 1. Transient Recovery, Retry Budget Exhaustion, Immediate Rejection & Cooldown
# ---------------------------------------------------------------------------


def test_transient_failure_recovers_on_retry_and_retains_resolved_observation():
    calls = {"count": 0}

    def _flaky(stock_code: str):
        calls["count"] += 1
        if calls["count"] == 1:
            return {"error": "temporary 503 api_key=sk-1234567890abcdef", "source": "akshare"}
        return {"price": 1820.5, "source": "akshare", "is_fresh": True}

    registry = ToolRegistry()
    _register_stock_tool(registry, "get_realtime_quote", _flaky)

    seen_calls = []

    def _llm(messages, tools, timeout=None):
        seen_calls.append(json.loads(json.dumps(messages, ensure_ascii=False)))
        idx = len(seen_calls)
        if idx == 1:
            return LLMResponse(
                tool_calls=[ToolCall(id="c1", name="get_realtime_quote", arguments={"stock_code": "600519"})],
                usage={},
            )
        if idx == 2:
            return LLMResponse(
                tool_calls=[ToolCall(id="c2", name="get_realtime_quote", arguments={"stock_code": "600519"})],
                usage={},
            )
        return LLMResponse(content="Recovered quote 1820.5.", usage={})

    adapter = Mock()
    adapter.call_with_tools.side_effect = _llm

    result = run_agent_loop(
        messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "check 600519"}],
        tool_registry=registry,
        llm_adapter=adapter,
        max_steps=4,
        task_type=TaskType.INTRADAY_TRADING,
    )

    assert result.success is True
    assert calls["count"] == 2
    assert [e["success"] for e in result.tool_calls_log] == [False, True]
    assert [e["cached"] for e in result.tool_calls_log] == [False, False]

    # Step 2 LLM call received temporary advisory on c1 tool message; step 3 cleared advisory after recovery
    step2_tool_msg = json.loads(seen_calls[1][-1]["content"])
    assert ADVISORY_TOOL_FIELD in step2_tool_msg
    assert "sk-1234567890" not in seen_calls[1][-1]["content"]
    step3_tool_msg = json.loads(seen_calls[2][-1]["content"])
    assert ADVISORY_TOOL_FIELD not in step3_tool_msg

    # RunLoopResult.messages never stores transient advisory; failure record is retained as resolved=True
    stored_tool_msgs = [m for m in result.messages if m["role"] == "tool"]
    assert all(ADVISORY_TOOL_FIELD not in m["content"] for m in stored_tool_msgs)
    assert len(result.failure_records) == 1
    assert result.tool_failures[0].resolved is True


def test_retry_budget_exhaustion_suppresses_third_duplicate_and_increments_counter():
    calls = {"count": 0}

    def _always_fail(stock_code: str):
        calls["count"] += 1
        return {"error": "upstream timeout from provider", "source": "akshare"}

    registry = ToolRegistry()
    _register_stock_tool(registry, "get_realtime_quote", _always_fail)

    adapter = Mock()
    adapter.call_with_tools.side_effect = [
        LLMResponse(tool_calls=[ToolCall(id="c1", name="get_realtime_quote", arguments={"stock_code": "600519"})], usage={}),
        LLMResponse(tool_calls=[ToolCall(id="c2", name="get_realtime_quote", arguments={"stock_code": "600519"})], usage={}),
        LLMResponse(tool_calls=[ToolCall(id="c3", name="get_realtime_quote", arguments={"stock_code": "600519"})], usage={}),
        LLMResponse(content="Done after exhaustion.", usage={}),
    ]

    result = run_agent_loop(
        messages=[{"role": "user", "content": "quote 600519"}],
        tool_registry=registry,
        llm_adapter=adapter,
        max_steps=5,
        task_type=TaskType.INTRADAY_TRADING,
    )

    assert result.success is True
    # Default budget=1: initial attempt + 1 retry = 2 real calls; 3rd is suppressed (cached=True)
    assert calls["count"] == 2
    assert [e["cached"] for e in result.tool_calls_log] == [False, False, True]
    assert len(result.failure_records) == 1
    rec = result.failure_records[0]
    assert rec.retry_count == 1
    assert rec.retry_budget == 1
    assert rec.suppressed_duplicates_count == 1
    assert rec.data_impact == DataImpact.BLOCKING


@pytest.mark.parametrize(
    "payload",
    [
        {"success": False, "error": None, "retriable": False},
        {"error": "bad args", "error_code": "validation_error"},
        {"error": "bad json", "error_code": "parse_error"},
    ],
)
def test_non_retriable_and_null_error_failures_suppress_immediately(payload):
    calls = {"count": 0}

    def _fail(stock_code: str):
        calls["count"] += 1
        return dict(payload)

    registry = ToolRegistry()
    _register_stock_tool(registry, "get_realtime_quote", _fail)

    adapter = Mock()
    adapter.call_with_tools.side_effect = [
        LLMResponse(tool_calls=[ToolCall(id="c1", name="get_realtime_quote", arguments={"stock_code": "600519"})], usage={}),
        LLMResponse(tool_calls=[ToolCall(id="c2", name="get_realtime_quote", arguments={"stock_code": "600519"})], usage={}),
        LLMResponse(content="Stopped.", usage={}),
    ]

    result = run_agent_loop(
        messages=[{"role": "user", "content": "quote 600519"}],
        tool_registry=registry,
        llm_adapter=adapter,
        max_steps=4,
    )

    assert calls["count"] == 1
    assert [e["cached"] for e in result.tool_calls_log] == [False, True]
    assert result.failure_records[0].retry_budget == 0
    assert result.failure_records[0].suppressed_duplicates_count == 1


def test_side_effecting_tool_has_zero_retry_budget():
    calls = {"count": 0}

    def _mutate(stock_code: str):
        calls["count"] += 1
        return {"error": "upstream 503"}

    registry = ToolRegistry()
    _register_stock_tool(
        registry,
        "update_watchlist",
        _mutate,
        category="action",
        policy=ToolPolicy.declared(read_only=False, side_effects=["db_write"]),
    )

    adapter = Mock()
    adapter.call_with_tools.side_effect = [
        LLMResponse(tool_calls=[ToolCall(id="c1", name="update_watchlist", arguments={"stock_code": "600519"})], usage={}),
        LLMResponse(tool_calls=[ToolCall(id="c2", name="update_watchlist", arguments={"stock_code": "600519"})], usage={}),
        LLMResponse(content="Did not re-execute mutation.", usage={}),
    ]

    result = run_agent_loop(
        messages=[{"role": "user", "content": "add 600519"}],
        tool_registry=registry,
        llm_adapter=adapter,
        max_steps=4,
    )

    assert calls["count"] == 1
    assert result.failure_records[0].retry_budget == 0


def test_cooldown_suppresses_without_sleeping_or_consuming_budget_then_allows():
    fake_now = [100.0]
    calls = {"count": 0}

    def _rate_limited(stock_code: str):
        calls["count"] += 1
        if calls["count"] == 1:
            return {"error": "rate limit", "error_code": "rate_limited", "retry_after_seconds": 10}
        return {"price": 1800.0, "is_fresh": True, "source": "akshare"}

    registry = ToolRegistry()
    _register_stock_tool(registry, "get_realtime_quote", _rate_limited)

    step_idx = {"i": 0}

    def _llm(messages, tools, timeout=None):
        step_idx["i"] += 1
        if step_idx["i"] == 1:
            return LLMResponse(tool_calls=[ToolCall(id="c1", name="get_realtime_quote", arguments={"stock_code": "600519"})], usage={})
        if step_idx["i"] == 2:
            # Still inside 10s cooldown -> must suppress without consuming retry budget
            fake_now[0] = 105.0
            return LLMResponse(tool_calls=[ToolCall(id="c2", name="get_realtime_quote", arguments={"stock_code": "600519"})], usage={})
        if step_idx["i"] == 3:
            # Past cooldown -> retry budget still intact, executes and recovers!
            fake_now[0] = 111.0
            return LLMResponse(tool_calls=[ToolCall(id="c3", name="get_realtime_quote", arguments={"stock_code": "600519"})], usage={})
        return LLMResponse(content="Recovered after cooldown.", usage={})

    adapter = Mock()
    adapter.call_with_tools.side_effect = _llm

    with patch("src.agent.tool_semantics.time.monotonic", side_effect=lambda: fake_now[0]):
        result = run_agent_loop(
            messages=[{"role": "user", "content": "quote 600519"}],
            tool_registry=registry,
            llm_adapter=adapter,
            max_steps=5,
        )

    assert calls["count"] == 2
    assert [e["cached"] for e in result.tool_calls_log] == [False, True, False]
    assert [e["success"] for e in result.tool_calls_log] == [False, False, True]
    assert result.failure_records[0].suppressed_duplicates_count == 1
    assert result.tool_failures[0].resolved is True


def test_alternating_error_types_cannot_reset_exact_key_retry_budget():
    calls = {"count": 0}

    def _alternating(stock_code: str):
        calls["count"] += 1
        if calls["count"] == 1:
            return {"error": "provider error", "error_code": "provider_failure", "source": "akshare"}
        return {"error": "rate limit", "error_code": "rate_limited", "source": "akshare"}

    registry = ToolRegistry()
    _register_stock_tool(registry, "get_realtime_quote", _alternating)

    adapter = Mock()
    adapter.call_with_tools.side_effect = [
        LLMResponse(tool_calls=[ToolCall(id="c1", name="get_realtime_quote", arguments={"stock_code": "600519"})], usage={}),
        LLMResponse(tool_calls=[ToolCall(id="c2", name="get_realtime_quote", arguments={"stock_code": "600519"})], usage={}),
        LLMResponse(tool_calls=[ToolCall(id="c3", name="get_realtime_quote", arguments={"stock_code": "600519"})], usage={}),
        LLMResponse(content="Budget held.", usage={}),
    ]

    result = run_agent_loop(
        messages=[{"role": "user", "content": "quote 600519"}],
        tool_registry=registry,
        llm_adapter=adapter,
        max_steps=5,
    )

    assert calls["count"] == 2
    assert [e["cached"] for e in result.tool_calls_log] == [False, False, True]


# ---------------------------------------------------------------------------
# 2. Timeout Terminal, Late Worker Isolation, Strict-Scope Separation & Coalescing
# ---------------------------------------------------------------------------


def test_runner_timeout_is_terminal_and_late_worker_cannot_mutate_cache_or_ledger():
    release_late = threading.Event()
    calls = {"count": 0}

    def _slow(stock_code: str):
        calls["count"] += 1
        release_late.wait(timeout=2.0)
        return {"price": 999.0, "is_fresh": True}

    registry = ToolRegistry()
    _register_stock_tool(registry, "get_realtime_quote", _slow)

    adapter = Mock()
    adapter.call_with_tools.side_effect = [
        LLMResponse(tool_calls=[ToolCall(id="c1", name="get_realtime_quote", arguments={"stock_code": "600519"})], usage={}),
        LLMResponse(tool_calls=[ToolCall(id="c2", name="get_realtime_quote", arguments={"stock_code": "600519"})], usage={}),
        LLMResponse(content="Done.", usage={}),
    ]

    try:
        result = run_agent_loop(
            messages=[{"role": "user", "content": "quote 600519"}],
            tool_registry=registry,
            llm_adapter=adapter,
            max_steps=4,
            tool_call_timeout_seconds=0.05,
        )
    finally:
        release_late.set()

    assert calls["count"] == 1
    assert [e["cached"] for e in result.tool_calls_log] == [False, True]
    assert result.tool_calls_log[0]["timeout"] is True
    assert result.failure_records[0].error_type == ToolErrorType.TIMEOUT
    assert result.tool_failures[0].resolved is False
    assert result.failure_records[0].suppressed_duplicates_count == 1
    assert result.failure_records[0].sanitized_reason.startswith("Tool execution timed out after ")


def test_strict_scope_index_and_stock_stay_separate_on_timeout_and_retry():
    release = threading.Event()
    executed = []

    def _handler(stock_code: str):
        executed.append(stock_code)
        if stock_code == "sh000001":
            release.wait(timeout=2.0)
            return {"price": 3100.0}
        return {"price": 12.5, "source": "akshare", "is_fresh": True}

    registry = ToolRegistry()
    _register_stock_tool(
        registry,
        "get_realtime_quote",
        _handler,
        policy=ToolPolicy.declared(
            read_only=True,
            scope_dimensions=["stock"],
            supported_asset_types=("stock", "index"),
        ),
    )

    scope = StockScope(
        expected_stock_code="sh000001",
        allowed_stock_codes={"sh000001", "000001"},
        strict=True,
        identities=(
            StockIdentity(stock_code="sh000001", canonical_id="sh000001", asset_type="index"),
            StockIdentity(stock_code="000001", canonical_id="sz000001", asset_type="stock"),
        ),
    )

    adapter = Mock()
    adapter.call_with_tools.side_effect = [
        LLMResponse(tool_calls=[ToolCall(id="c1", name="get_realtime_quote", arguments={"stock_code": "sh000001"})], usage={}),
        LLMResponse(tool_calls=[ToolCall(id="c2", name="get_realtime_quote", arguments={"stock_code": "000001"})], usage={}),
        LLMResponse(content="Separated.", usage={}),
    ]

    try:
        result = run_agent_loop(
            messages=[{"role": "user", "content": "compare sh000001 and 000001"}],
            tool_registry=registry,
            llm_adapter=adapter,
            max_steps=4,
            tool_call_timeout_seconds=0.05,
            stock_scope=scope,
        )
    finally:
        release.set()

    # Timing out sh000001 must NOT suppress or poison bare stock 000001
    assert executed == ["sh000001", "000001"]
    assert [e["success"] for e in result.tool_calls_log] == [False, True]
    assert [e["cached"] for e in result.tool_calls_log] == [False, False]


def test_in_batch_duplicate_retry_coalescing_executes_once_and_emits_two_events():
    calls = {"count": 0}

    def _flaky(stock_code: str):
        calls["count"] += 1
        if calls["count"] == 1:
            return {"error": "transient 503", "source": "akshare"}
        return {"price": 1850.0, "source": "akshare", "is_fresh": True}

    registry = ToolRegistry()
    _register_stock_tool(registry, "get_realtime_quote", _flaky)

    events = []
    adapter = Mock()
    adapter.call_with_tools.side_effect = [
        LLMResponse(tool_calls=[ToolCall(id="c1", name="get_realtime_quote", arguments={"stock_code": "600519"})], usage={}),
        # Step 2 emits TWO identical retries for the same failed cache_key in one batch!
        LLMResponse(
            tool_calls=[
                ToolCall(id="c2a", name="get_realtime_quote", arguments={"stock_code": "600519"}),
                ToolCall(id="c2b", name="get_realtime_quote", arguments={"stock_code": "600519"}),
            ],
            usage={},
        ),
        LLMResponse(content="Coalesced.", usage={}),
    ]

    result = run_agent_loop(
        messages=[{"role": "user", "content": "quote 600519"}],
        tool_registry=registry,
        llm_adapter=adapter,
        max_steps=4,
        progress_callback=events.append,
    )

    # Handler runs once in step 1 (fail) + ONCE in step 2 (coalesced retry -> success) = 2 total
    assert calls["count"] == 2
    assert len(result.tool_calls_log) == 3
    done_events = [e for e in events if e["type"] == "tool_done"]
    assert len(done_events) == 3
    assert [e["success"] for e in done_events] == [False, True, True]
    tool_msgs = [m for m in result.messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["c1", "c2a", "c2b"]


# ---------------------------------------------------------------------------
# 3. Prefix Stability & Wire-Safety Across OpenAI, Anthropic, Gemini & LiteLLM
# ---------------------------------------------------------------------------


def test_prefix_stability_and_real_wire_payload_builders_accept_injected_advisory():
    # Byte-identical messages when no failures occur
    registry = ToolRegistry()
    _register_stock_tool(
        registry,
        "get_realtime_quote",
        lambda stock_code: {"price": 1800.0, "source": "akshare", "is_fresh": True},
    )
    captured_clean = []

    def _llm_clean(messages, tools, timeout=None):
        captured_clean.append(json.loads(json.dumps(messages, ensure_ascii=False)))
        if len(captured_clean) == 1:
            return LLMResponse(
                tool_calls=[ToolCall(id="call_ok", name="get_realtime_quote", arguments={"stock_code": "600519"})],
                usage={},
            )
        return LLMResponse(content="OK", usage={})

    adapter_mock = Mock()
    adapter_mock.call_with_tools.side_effect = _llm_clean
    run_agent_loop(
        messages=[{"role": "system", "content": "SYS_PREFIX"}, {"role": "user", "content": "USER_MSG"}],
        tool_registry=registry,
        llm_adapter=adapter_mock,
        max_steps=3,
    )
    assert captured_clean[1][0] == {"role": "system", "content": "SYS_PREFIX"}
    assert captured_clean[1][1] == {"role": "user", "content": "USER_MSG"}
    assert ADVISORY_TOOL_FIELD not in captured_clean[1][-1]["content"]

    # Now build an advisory-injected conversation and verify ALL 4 real native payload builders
    # plus LLMToolAdapter._convert_messages!
    advisory = (
        "[Tool evidence limitations]\n\n"
        "get_realtime_quote | timeout | availability=unknown\n"
        "impact=blocking | retry=0/0\n"
        "DO_NOT_INFER_INTRADAY_TREND: Realtime quote evidence is unavailable; do not infer intraday price trend."
    )
    assert len(advisory) <= MAX_ADVISORY_CHARS

    base_msgs = [
        {"role": "system", "content": "SYS_PREFIX"},
        {"role": "user", "content": "Analyze 600519"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "name": "get_realtime_quote",
                    "arguments": {"stock_code": "600519"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "name": "get_realtime_quote",
            "content": '{"error":"Provider request timed out","retriable":false,"success":false,"timeout":true}',
        },
    ]
    injected = inject_advisory_into_call_messages(base_msgs, advisory)
    # Prefix messages are untouched
    assert injected[0] == base_msgs[0]
    assert injected[1] == base_msgs[1]
    assert injected[2] == base_msgs[2]

    # 1) LLMToolAdapter._convert_messages (LiteLLM wire format)
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    adapter._config = SimpleNamespace(llm_model_list=[])
    adapter._route_resolution = None
    wire_msgs = adapter._convert_messages(injected, target_model="openai/gpt-4o-mini")
    assert [m["role"] for m in wire_msgs] == ["system", "user", "assistant", "tool"]
    assert json.loads(wire_msgs[-1]["content"])[ADVISORY_TOOL_FIELD] == advisory

    # 2) Native OpenAI Chat Completions payload builder
    oa_chat = build_chat_completions_payload(wire_model="gpt-4o-mini", messages=wire_msgs)
    assert [m["role"] for m in oa_chat["messages"]] == ["system", "user", "assistant", "tool"]
    assert json.loads(oa_chat["messages"][-1]["content"])[ADVISORY_TOOL_FIELD] == advisory

    # 3) Native OpenAI Responses API payload builder
    oa_resp = build_responses_api_payload(wire_model="gpt-4o-mini", messages=wire_msgs)
    fn_outputs = [item for item in oa_resp["input"] if item.get("type") == "function_call_output"]
    assert len(fn_outputs) == 1
    assert json.loads(fn_outputs[0]["output"])[ADVISORY_TOOL_FIELD] == advisory

    # 4) Native Anthropic Messages payload builder (strict alternating turns, no consecutive user turns)
    anth = build_anthropic_payload(wire_model="claude-sonnet-4-20250514", messages=wire_msgs)
    anth_roles = [m["role"] for m in anth["messages"]]
    assert anth_roles == ["user", "assistant", "user"]
    assert all(anth_roles[i] != anth_roles[i + 1] for i in range(len(anth_roles) - 1))
    anth_tool_block = anth["messages"][-1]["content"][0]
    assert json.loads(anth_tool_block["content"])[ADVISORY_TOOL_FIELD] == advisory

    # 5) Native Gemini REST payload builder (strict functionResponse pairing)
    gem = build_gemini_payload(wire_model="gemini-2.5-flash", messages=wire_msgs)
    assert len(gem["contents"]) == 3
    gem_resp = gem["contents"][-1]["parts"][0]["functionResponse"]["response"]
    assert ADVISORY_TOOL_FIELD in json.dumps(gem_resp, ensure_ascii=False)
    assert "DO_NOT_INFER_INTRADAY_TREND" in json.dumps(gem_resp, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 4. Multi-Agent Parallel Discovery Deterministic Handoff to Tool-Free Decision
# ---------------------------------------------------------------------------


def test_parallel_discovery_merges_tool_failures_deterministically_into_decision_stage():
    """Verify REAL parallel execution via TechnicalAgent + IntelAgent + DecisionAgent with a barrier."""
    from src.agent.agents.decision_agent import DecisionAgent
    from src.agent.agents.intel_agent import IntelAgent
    from src.agent.agents.technical_agent import TechnicalAgent

    fact_tech = ToolFailureFact(
        tool_name="get_daily_history",
        error_type="timeout",
        data_impact="blocking",
        affected_fields=("daily_bars",),
        trusted_model_hint_code=TrustedModelHintCode.REPORT_PROVIDER_FAILURE_NOT_NO_DATA.value,
    )
    fact_intel = ToolFailureFact(
        tool_name="search_stock_news",
        error_type="provider_failure",
        data_impact="high",
        affected_fields=("news",),
        trusted_model_hint_code=TrustedModelHintCode.REPORT_PROVIDER_FAILURE_NOT_NO_DATA.value,
    )

    def _run_real_parallel_order(delay_technical: bool):
        # Barrier proves BOTH TechnicalAgent and IntelAgent run concurrently in separate threads!
        barrier = threading.Barrier(2, timeout=2.0)
        captured_decision_messages = []

        tech_registry = ToolRegistry()
        _register_stock_tool(
            tech_registry,
            "get_daily_history",
            lambda stock_code: {"error": "upstream timeout", "error_code": "timeout", "retriable": False},
        )
        intel_registry = ToolRegistry()
        _register_stock_tool(
            intel_registry,
            "search_stock_news",
            lambda stock_code: {"error": "search provider 503", "retriable": False},
        )

        tech_calls = {"n": 0}
        intel_calls = {"n": 0}

        def _tech_llm(messages, tools, timeout=None):
            tech_calls["n"] += 1
            if tech_calls["n"] == 1:
                barrier.wait()
                if delay_technical:
                    threading.Event().wait(0.03)
                return LLMResponse(
                    tool_calls=[ToolCall(id="t1", name="get_daily_history", arguments={"stock_code": "600519"})],
                    usage={},
                )
            return LLMResponse(
                content=json.dumps({"signal": "hold", "confidence": 0.6, "reasoning": "limited history"}),
                usage={},
            )

        def _intel_llm(messages, tools, timeout=None):
            intel_calls["n"] += 1
            if intel_calls["n"] == 1:
                barrier.wait()
                if not delay_technical:
                    threading.Event().wait(0.03)
                return LLMResponse(
                    tool_calls=[ToolCall(id="i1", name="search_stock_news", arguments={"stock_code": "600519"})],
                    usage={},
                )
            return LLMResponse(
                content=json.dumps({"signal": "hold", "confidence": 0.6, "reasoning": "limited news"}),
                usage={},
            )

        def _decision_llm(messages, tools, timeout=None):
            captured_decision_messages.append(json.loads(json.dumps(messages, ensure_ascii=False)))
            return LLMResponse(
                content=json.dumps(
                    {
                        "stock_name": "Test",
                        "decision_type": "hold",
                        "sentiment_score": 50,
                        "operation_advice": "hold",
                        "analysis_summary": "limited evidence",
                        "dashboard": {"core_conclusion": {"one_sentence": "hold"}},
                    }
                ),
                usage={},
            )

        tech_adapter = Mock()
        tech_adapter.call_with_tools.side_effect = _tech_llm
        intel_adapter = Mock()
        intel_adapter.call_with_tools.side_effect = _intel_llm
        decision_adapter = Mock()
        decision_adapter.call_with_tools.side_effect = _decision_llm

        tech_agent = TechnicalAgent(tech_registry, tech_adapter)
        intel_agent = IntelAgent(intel_registry, intel_adapter)
        decision_agent = DecisionAgent(ToolRegistry(), decision_adapter)

        orch = AgentOrchestrator(
            tool_registry=ToolRegistry(),
            llm_adapter=decision_adapter,
            config=SimpleNamespace(agent_orchestrator_timeout_s=0, agent_risk_override=False),
        )
        assert orch._can_parallelize_discovery_pair(tech_agent, intel_agent) is True
        ctx = AgentContext(query="analyze 600519", stock_code="600519")
        with patch.object(orch, "_build_agent_chain", return_value=[tech_agent, intel_agent, decision_agent]):
            res = orch._execute_pipeline(ctx, parse_dashboard=True)
        return res, captured_decision_messages[0]

    res_a, decision_msgs_a = _run_real_parallel_order(delay_technical=True)
    res_b, decision_msgs_b = _run_real_parallel_order(delay_technical=False)

    assert res_a.success is True and res_b.success is True
    assert res_a.runtime_facts is not None and res_b.runtime_facts is not None
    assert res_a.runtime_facts.tool_failures == res_b.runtime_facts.tool_failures
    assert [f.tool_name for f in res_a.runtime_facts.tool_failures] == [
        fact_tech.tool_name,
        fact_intel.tool_name,
    ]
    assert decision_msgs_a == decision_msgs_b
    user_content = decision_msgs_a[-1]["content"]
    assert "[Tool evidence limitations]" in user_content
    assert "get_daily_history" in user_content
    assert "search_stock_news" in user_content


# ---------------------------------------------------------------------------
# 5. Review Hardening Regression Tests (Coalescing, Guard Dup, Deadlines, Pool)
# ---------------------------------------------------------------------------


def test_first_batch_duplicate_initial_calls_coalesce_for_reads_and_actions():
    for tool_name, category, policy, expected_budget in (
        ("get_realtime_quote", "data", ToolPolicy.declared(read_only=True), 1),
        ("update_watchlist", "action", ToolPolicy.declared(read_only=False, side_effects=["db_write"]), 0),
    ):
        calls = {"count": 0}

        def _fail(stock_code: str):
            calls["count"] += 1
            return {"error": "upstream 503"}

        registry = ToolRegistry()
        _register_stock_tool(registry, tool_name, _fail, category=category, policy=policy)
        adapter = Mock()
        adapter.call_with_tools.side_effect = [
            LLMResponse(
                tool_calls=[
                    ToolCall(id=f"c{i}", name=tool_name, arguments={"stock_code": "600519"})
                    for i in range(5)
                ],
                usage={},
            ),
            LLMResponse(content="Done.", usage={}),
        ]
        result = run_agent_loop(
            messages=[{"role": "user", "content": "check 600519"}],
            tool_registry=registry,
            llm_adapter=adapter,
            max_steps=3,
        )
        assert calls["count"] == 1
        assert len(result.tool_calls_log) == 5
        assert [e["cached"] for e in result.tool_calls_log] == [False, True, True, True, True]
        assert result.failure_records[0].retry_count == 0
        assert result.failure_records[0].retry_budget == expected_budget
        assert result.failure_records[0].suppressed_duplicates_count == 4


def test_duplicate_non_strict_scope_guard_suppresses_without_exceeding_zero_budget():
    registry = ToolRegistry()
    _register_stock_tool(registry, "get_realtime_quote", lambda stock_code: {"price": 1.0})
    scope = StockScope(expected_stock_code="600519", allowed_stock_codes={"600519"}, strict=False)
    adapter = Mock()
    adapter.call_with_tools.side_effect = [
        LLMResponse(tool_calls=[ToolCall(id="c1", name="get_realtime_quote", arguments={"stock_code": "000001"})], usage={}),
        LLMResponse(tool_calls=[ToolCall(id="c2", name="get_realtime_quote", arguments={"stock_code": "000001"})], usage={}),
        LLMResponse(content="Done.", usage={}),
    ]
    result = run_agent_loop(
        messages=[{"role": "user", "content": "check 600519"}],
        tool_registry=registry,
        llm_adapter=adapter,
        max_steps=4,
        stock_scope=scope,
    )
    assert [e["cached"] for e in result.tool_calls_log] == [False, True]
    rec = result.failure_records[0]
    assert rec.retry_count == 0
    assert rec.retry_budget == 0
    assert rec.suppressed_duplicates_count == 1


def test_exhausted_worker_pool_terminates_queued_call_without_hanging():
    release = threading.Event()
    registry = ToolRegistry()
    for i in range(6):
        name = f"slow_tool_{i}"
        registry.register(
            ToolDefinition(
                name=name,
                description="Blocked handler",
                parameters=[],
                handler=lambda: (release.wait(timeout=10.0), {"ok": True})[1],
                category="data",
            )
        )

    adapter = Mock()
    adapter.call_with_tools.side_effect = [
        LLMResponse(
            tool_calls=[ToolCall(id=f"c{i}", name=f"slow_tool_{i}", arguments={}) for i in range(6)],
            usage={},
        ),
        LLMResponse(content="Recovered from pool exhaustion.", usage={}),
    ]

    try:
        result = run_agent_loop(
            messages=[{"role": "user", "content": "run 6 slow tools"}],
            tool_registry=registry,
            llm_adapter=adapter,
            max_steps=3,
            tool_call_timeout_seconds=0.05,
        )
    finally:
        release.set()

    assert result.success is True
    assert len(result.tool_calls_log) == 6
    assert all(e.get("timeout") is True for e in result.tool_calls_log)


def test_deadline_precision_accepts_timely_completion_under_blocking_callback():
    """Codex P1 #7: A tool completing before its deadline must be accepted even when
    another tool's progress_callback blocks the coordinator loop past the deadline.
    """
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="fast_a",
            description="Fast tool A",
            parameters=[],
            handler=lambda: {"val": "A"},
            category="data",
        )
    )
    registry.register(
        ToolDefinition(
            name="fast_b",
            description="Fast tool B",
            parameters=[],
            handler=lambda: (threading.Event().wait(0.015), {"val": "B"})[1],
            category="data",
        )
    )

    def _slow_callback(ev):
        if ev.get("type") == "tool_done" and ev.get("tool") == "fast_a":
            # Block coordinator past fast_b's 0.08s deadline AFTER fast_b already finished at 0.015s!
            threading.Event().wait(0.12)

    adapter = Mock()
    adapter.call_with_tools.side_effect = [
        LLMResponse(
            tool_calls=[
                ToolCall(id="ca", name="fast_a", arguments={}),
                ToolCall(id="cb", name="fast_b", arguments={}),
            ],
            usage={},
        ),
        LLMResponse(content="Both timely.", usage={}),
    ]
    result = run_agent_loop(
        messages=[{"role": "user", "content": "run fast_a and fast_b"}],
        tool_registry=registry,
        llm_adapter=adapter,
        max_steps=3,
        tool_call_timeout_seconds=0.08,
        progress_callback=_slow_callback,
    )
    assert result.success is True
    assert all(e["success"] is True for e in result.tool_calls_log)
    assert all(not e.get("timeout") for e in result.tool_calls_log)


def test_atomic_cache_and_ledger_clear_on_recovery_and_provider_timeout_retry():
    """Verify provider-reported transient timeout gets 1 retry while runner timeout gets 0,
    and recovery clears any stale cache entry cleanly.
    """
    calls = {"count": 0}

    def _provider_timeout_then_ok(stock_code: str):
        calls["count"] += 1
        if calls["count"] == 1:
            return {"error": "upstream timed out", "error_code": "timeout", "source": "akshare"}
        return {"price": 1800.0, "source": "akshare", "is_fresh": True}

    registry = ToolRegistry()
    _register_stock_tool(registry, "get_realtime_quote", _provider_timeout_then_ok)
    adapter = Mock()
    adapter.call_with_tools.side_effect = [
        LLMResponse(tool_calls=[ToolCall(id="c1", name="get_realtime_quote", arguments={"stock_code": "600519"})], usage={}),
        LLMResponse(tool_calls=[ToolCall(id="c2", name="get_realtime_quote", arguments={"stock_code": "600519"})], usage={}),
        LLMResponse(content="Recovered from provider timeout.", usage={}),
    ]
    result = run_agent_loop(
        messages=[{"role": "user", "content": "quote 600519"}],
        tool_registry=registry,
        llm_adapter=adapter,
        max_steps=4,
    )
    assert calls["count"] == 2
    assert [e["success"] for e in result.tool_calls_log] == [False, True]
    assert result.tool_failures[0].resolved is True


def test_registered_handler_key_error_is_reported_as_provider_failure():
    def _broken_handler(stock_code: str):
        raise KeyError("missing provider field")

    registry = ToolRegistry()
    _register_stock_tool(registry, "get_realtime_quote", _broken_handler)
    adapter = Mock()
    adapter.call_with_tools.side_effect = [
        LLMResponse(
            tool_calls=[ToolCall(id="c1", name="get_realtime_quote", arguments={"stock_code": "600519"})],
            usage={},
        ),
        LLMResponse(content="Handled provider failure.", usage={}),
    ]

    result = run_agent_loop(
        messages=[{"role": "user", "content": "quote 600519"}],
        tool_registry=registry,
        llm_adapter=adapter,
        max_steps=2,
    )

    assert result.success is True
    assert len(result.failure_records) == 1
    failure = result.failure_records[0]
    assert failure.error_type == ToolErrorType.PROVIDER_FAILURE
    assert failure.retry_budget == 1
    assert failure.sanitized_reason == "Provider request failed"
    assert failure.trusted_model_hint_code == TrustedModelHintCode.DO_NOT_INFER_INTRADAY_TREND
