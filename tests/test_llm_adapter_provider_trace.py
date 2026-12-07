# -*- coding: utf-8 -*-
import copy
import json
import math
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from src.llm.native_types import NativeUsage as Usage  # noqa: E402
from src.agent.llm_adapter import LLMToolAdapter  # noqa: E402


def test_convert_messages_preserves_reasoning_blocks_and_provider_specific_fields() -> None:
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    messages = [
        {
            "role": "assistant",
            "content": "checking",
            "_trace_provider": "anthropic",
            "_trace_model": "anthropic/claude-test",
            "provider_blocks": [
                {"type": "thinking", "thinking": "opaque"},
                {"type": "redacted_thinking", "data": "redacted"},
                {"type": "text", "text": "checking"},
            ],
            "reasoning_content": "reasoning",
            "tool_calls": [
                {
                    "id": "call_1",
                    "name": "echo",
                    "arguments": {"message": "hello"},
                    "thought_signature": "sig-1",
                    "provider_specific_fields": {"thought_signature": "sig-1", "extra": "keep"},
                }
            ],
        }
    ]

    converted = adapter._convert_messages(messages)

    assert converted[0]["role"] == "assistant"
    assert converted[0]["content"][0]["type"] == "thinking"
    assert converted[0]["reasoning_content"] == "reasoning"
    assert converted[0]["tool_calls"][0]["provider_specific_fields"] == {
        "thought_signature": "sig-1",
        "extra": "keep",
    }
    assert "_trace_provider" not in converted[0]


def test_convert_messages_only_sends_provider_trace_to_matching_target_model() -> None:
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    messages = [
        {
            "role": "assistant",
            "content": "checking",
            "_trace_provider": "anthropic",
            "_trace_model": "anthropic/claude-test",
            "provider_blocks": [{"type": "thinking", "thinking": "opaque"}],
            "reasoning_content": "provider-only",
            "tool_calls": [
                {
                    "id": "call_1",
                    "name": "echo",
                    "arguments": {"message": "hello"},
                    "thought_signature": "sig-1",
                    "provider_specific_fields": {"thought_signature": "sig-1"},
                }
            ],
        }
    ]

    matching = adapter._convert_messages(messages, target_model="anthropic/claude-test")
    mismatched = adapter._convert_messages(messages, target_model="openai/gpt-4o-mini")

    assert matching[0]["content"] == [{"type": "thinking", "thinking": "opaque"}]
    assert matching[0]["reasoning_content"] == "provider-only"
    assert matching[0]["tool_calls"][0]["provider_specific_fields"] == {"thought_signature": "sig-1"}

    assert mismatched == []


def test_convert_messages_skips_entire_trace_segment_for_mismatched_attempt() -> None:
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    messages = [
        {"role": "user", "content": "u1"},
        {
            "role": "assistant",
            "content": "checking",
            "_trace_provider": "deepseek",
            "_trace_model": "deepseek/deepseek-chat",
            "reasoning_content": "provider-only",
            "tool_calls": [
                {
                    "id": "call_1",
                    "name": "echo",
                    "arguments": {"message": "hello"},
                    "provider_specific_fields": {"thought_signature": "sig-1"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": "tool-result",
            "_trace_provider": "deepseek",
            "_trace_model": "deepseek/deepseek-chat",
        },
        {"role": "assistant", "content": "a1-final"},
    ]

    primary = adapter._convert_messages(messages, target_model="openai/gpt-4o-mini")
    fallback = adapter._convert_messages(messages, target_model="deepseek/deepseek-chat")

    assert [msg["role"] for msg in primary] == ["user", "assistant"]
    assert primary[-1]["content"] == "a1-final"
    assert all(msg.get("tool_call_id") != "call_1" for msg in primary)

    assert [msg["role"] for msg in fallback] == ["user", "assistant", "tool", "assistant"]
    assert fallback[1]["reasoning_content"] == "provider-only"
    assert fallback[1]["tool_calls"][0]["provider_specific_fields"] == {"thought_signature": "sig-1"}
    assert fallback[2]["tool_call_id"] == "call_1"


def test_convert_messages_matches_slashless_openai_target_without_provider_leakage() -> None:
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    messages = [
        {
            "role": "assistant",
            "content": "checking",
            "_trace_provider": "openai",
            "_trace_model": "gpt-4o-mini",
            "reasoning_content": "provider-only",
            "tool_calls": [
                {
                    "id": "call_1",
                    "name": "echo",
                    "arguments": {},
                    "provider_specific_fields": {"thought_signature": "sig-1"},
                }
            ],
        }
    ]

    matching = adapter._convert_messages(messages, target_model="gpt-4o-mini")
    mismatched = adapter._convert_messages(messages, target_model="claude-router")

    assert matching[0]["reasoning_content"] == "provider-only"
    assert matching[0]["tool_calls"][0]["provider_specific_fields"] == {"thought_signature": "sig-1"}
    assert mismatched == []


def _reject_nonfinite_json_constant(token: str) -> float:
    """Strict JSON parser hook: RFC 8259 has no NaN/Infinity constants."""
    raise ValueError(f"non-standard JSON constant: {token}")


def test_convert_messages_sanitizes_nan_and_infinity_in_tool_content() -> None:
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    content = {
        "price": float("nan"),
        "volume": float("inf"),
        "spread": float("-inf"),
        "history": [1.5, float("nan"), {"deep": float("inf")}],
        "label": "NaN",
        "count": 3,
    }
    original = copy.deepcopy(content)
    messages = [
        {"role": "tool", "tool_call_id": "call_1", "content": content},
    ]

    converted = adapter._convert_messages(messages)
    raw = converted[0]["content"]

    # Must be strict RFC 8259 JSON: no bare NaN/Infinity tokens survive.
    parsed = json.loads(raw, parse_constant=_reject_nonfinite_json_constant)
    assert parsed["price"] is None
    assert parsed["volume"] is None
    assert parsed["spread"] is None
    assert parsed["history"] == [1.5, None, {"deep": None}]
    # Finite values and literal strings pass through unchanged.
    assert parsed["label"] == "NaN"
    assert parsed["count"] == 3
    # Original message content must not be mutated.
    assert content == original
    assert math.isnan(content["price"])


def test_convert_messages_sanitizes_nan_and_infinity_in_tool_call_arguments() -> None:
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    arguments = {
        "threshold": float("nan"),
        "gains": {"day": float("inf"), "week": float("-inf")},
        "series": [float("nan"), 2.25],
        "name": "Infinity",
    }
    original = copy.deepcopy(arguments)
    messages = [
        {
            "role": "assistant",
            "content": "checking",
            "tool_calls": [
                {"id": "call_1", "name": "echo", "arguments": arguments},
            ],
        },
    ]

    converted = adapter._convert_messages(messages)
    raw = converted[0]["tool_calls"][0]["function"]["arguments"]

    parsed = json.loads(raw, parse_constant=_reject_nonfinite_json_constant)
    assert parsed["threshold"] is None
    assert parsed["gains"] == {"day": None, "week": None}
    assert parsed["series"] == [None, 2.25]
    assert parsed["name"] == "Infinity"
    # Original tool-call arguments must not be mutated.
    assert arguments == original
    assert math.isnan(arguments["threshold"])


def test_parse_litellm_response_extracts_claude_blocks_and_tool_provider_fields() -> None:
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    blocks = [
        {"type": "thinking", "thinking": "opaque"},
        {"type": "redacted_thinking", "data": "hidden"},
        {"type": "text", "text": "Need data"},
    ]
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=blocks,
                    reasoning_content=None,
                    tool_calls=[
                        SimpleNamespace(
                            id="call_1",
                            function=SimpleNamespace(
                                name="echo",
                                arguments='{"message": "hello"}',
                                provider_specific_fields=None,
                            ),
                            provider_specific_fields={"thought_signature": "sig-1", "extra": "keep"},
                        )
                    ],
                )
            )
        ],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2, total_tokens=3),
    )

    parsed = adapter._parse_litellm_response(response, "anthropic/claude-test")

    assert parsed.content == "Need data"
    assert parsed.provider_blocks == blocks
    assert parsed.provider == "anthropic"
    assert parsed.model == "anthropic/claude-test"
    assert parsed.tool_calls[0].thought_signature == "sig-1"
    assert parsed.tool_calls[0].provider_specific_fields == {
        "thought_signature": "sig-1",
        "extra": "keep",
    }


def test_parse_litellm_response_resolves_provider_for_slashless_router_alias() -> None:
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    adapter._config = SimpleNamespace(
        llm_model_list=[
            {
                "model_name": "claude-router",
                "litellm_params": {"model": "anthropic/claude-sonnet-test"},
            }
        ]
    )
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content="ok",
                    reasoning_content=None,
                    tool_calls=[],
                )
            )
        ],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2, total_tokens=3),
    )

    parsed_alias = adapter._parse_litellm_response(response, "claude-router")
    parsed_bare_openai = adapter._parse_litellm_response(response, "gpt-4o-mini")

    assert parsed_alias.provider == "anthropic"
    assert parsed_alias.model == "claude-router"
    assert parsed_bare_openai.provider == "openai"
    assert parsed_bare_openai.model == "gpt-4o-mini"


def test_parse_litellm_response_uses_openai_wire_model_for_alias_usage_threshold() -> None:
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    adapter._config = SimpleNamespace(
        llm_model_list=[
            {
                "model_name": "fast",
                "litellm_params": {"model": "openai/gpt-4o"},
            }
        ]
    )
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content="ok",
                    reasoning_content=None,
                    tool_calls=[],
                )
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=500,
            completion_tokens=20,
            total_tokens=520,
            prompt_tokens_details={"cached_tokens": 0},
        ),
    )

    parsed = adapter._parse_litellm_response(response, "fast")

    assert parsed.provider == "openai"
    assert parsed.model == "fast"
    assert parsed.usage["provider_min_cache_tokens"] == 1024
    assert parsed.usage["cache_capability"] == "supported"
    assert parsed.usage["cache_eligibility"] == "below_threshold"
    assert parsed.usage["cache_observation"] == "unknown"
    assert parsed.usage["normalized_cache_read_tokens"] == 0
    assert parsed.usage["normalized_cache_eligible_input_tokens"] is None
    assert parsed.usage["normalized_cache_hit_ratio"] is None


def test_parse_litellm_response_normalizes_litellm_usage_object(monkeypatch) -> None:
    monkeypatch.setenv("LLM_USAGE_HMAC_SECRET", "adapter-usage-object-secret")
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    adapter._config = SimpleNamespace(llm_model_list=[])
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content="ok",
                    reasoning_content=None,
                    tool_calls=[],
                )
            )
        ],
        usage=Usage(
            prompt_tokens=2000,
            completion_tokens=100,
            total_tokens=2100,
            prompt_tokens_details={"cached_tokens": 500},
        ),
    )

    parsed = adapter._parse_litellm_response(
        response,
        "openai/gpt-4o",
        [{"role": "user", "content": "hello"}],
    )

    assert parsed.provider == "openai"
    assert parsed.usage["prompt_tokens"] == 2000
    assert parsed.usage["completion_tokens"] == 100
    assert parsed.usage["total_tokens"] == 2100
    assert parsed.usage["normalized_cache_read_tokens"] == 500
    assert parsed.usage["cache_capability"] == "supported"
    assert parsed.usage["cache_observation"] == "partial_hit"
    assert parsed.usage["messages_hmac"]


def test_parse_litellm_response_reads_private_hidden_usage_best_effort(monkeypatch) -> None:
    monkeypatch.setenv("LLM_USAGE_HMAC_SECRET", "adapter-hidden-usage-secret")
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    adapter._config = SimpleNamespace(llm_model_list=[])
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content="ok",
                    reasoning_content=None,
                    tool_calls=[],
                )
            )
        ],
        usage=None,
        _hidden_params={
            "usage": Usage(
                prompt_tokens=2000,
                completion_tokens=100,
                total_tokens=2100,
                prompt_tokens_details={"cached_tokens": 500},
            )
        },
    )

    parsed = adapter._parse_litellm_response(
        response,
        "openai/gpt-4o",
        [{"role": "user", "content": "hello"}],
    )

    assert parsed.usage["prompt_tokens"] == 2000
    assert parsed.usage["completion_tokens"] == 100
    assert parsed.usage["total_tokens"] == 2100
    assert parsed.usage["normalized_cache_read_tokens"] == 500
    assert parsed.usage["provider_usage_json"]
    assert parsed.usage["messages_hmac"]


def test_parse_litellm_response_preserves_anthropic_litellm_prompt_tokens_without_input_tokens(monkeypatch) -> None:
    monkeypatch.setenv("LLM_USAGE_HMAC_SECRET", "anthropic-normalized-secret")
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    adapter._config = SimpleNamespace(llm_model_list=[])
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content="ok",
                    reasoning_content=None,
                    tool_calls=[],
                )
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=20,
            total_tokens=120,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        ),
    )

    parsed = adapter._parse_litellm_response(
        response,
        "anthropic/claude-test",
        [{"role": "user", "content": "hello"}],
    )

    assert parsed.usage["prompt_tokens"] == 100
    assert parsed.usage["completion_tokens"] == 20
    assert parsed.usage["total_tokens"] == 120
    assert parsed.usage["normalized_prompt_tokens"] == 100
    assert parsed.usage["normalized_uncached_input_tokens"] == 100
    assert parsed.usage["cache_observation"] == "zero_hit"
    assert parsed.usage["hmac_key_version"]
    assert len(parsed.usage["messages_hmac"]) == 64


def test_parse_litellm_response_without_provider_usage_keeps_usage_empty() -> None:
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    adapter._config = SimpleNamespace(llm_model_list=[])
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content="ok",
                    reasoning_content=None,
                    tool_calls=[],
                )
            )
        ],
    )

    parsed = adapter._parse_litellm_response(
        response,
        "openai/gpt-test",
        [{"role": "user", "content": "hello"}],
    )

    assert parsed.usage == {}


def test_parse_litellm_response_maps_zhipu_usage_to_glm_cache_shape() -> None:
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    adapter._config = SimpleNamespace(llm_model_list=[])
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content="ok",
                    reasoning_content=None,
                    tool_calls=[],
                )
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=1200,
            completion_tokens=80,
            total_tokens=1280,
            prompt_tokens_details={"cached_tokens": 1200},
        ),
    )

    parsed = adapter._parse_litellm_response(response, "zhipu/glm-4.5")

    assert parsed.provider == "zhipu"
    assert parsed.usage["normalized_cache_read_tokens"] == 1200
    assert parsed.usage["cache_capability"] == "supported"
    assert parsed.usage["cache_observation"] == "full_hit"


def test_parse_litellm_response_hmac_covers_tool_call_wire_messages(monkeypatch) -> None:
    monkeypatch.setenv("LLM_USAGE_HMAC_SECRET", "agent-tool-secret")
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    adapter._config = SimpleNamespace(llm_model_list=[])

    def _response() -> SimpleNamespace:
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content="ok",
                        reasoning_content=None,
                        tool_calls=[],
                    )
                )
            ],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2, total_tokens=3),
        )

    first_messages = [
        {
            "role": "assistant",
            "content": "same",
            "tool_calls": [
                {
                    "id": "call_a",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": "{}"},
                    "provider_specific_fields": {"thought_signature": "sig-a"},
                }
            ],
        }
    ]
    second_messages = [
        {
            "role": "assistant",
            "content": "same",
            "tool_calls": [
                {
                    "id": "call_b",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": '{"n":1}'},
                    "provider_specific_fields": {"thought_signature": "sig-b"},
                }
            ],
        }
    ]

    first = adapter._parse_litellm_response(_response(), "anthropic/claude-test", first_messages)
    second = adapter._parse_litellm_response(_response(), "anthropic/claude-test", second_messages)

    assert first.usage["messages_hmac"]
    assert second.usage["messages_hmac"]
    assert first.usage["messages_hmac"] != second.usage["messages_hmac"]


def test_thinking_extra_body_caps_minimax_reasoning_effort() -> None:
    from src.agent.llm_adapter import (
        apply_thinking_extra_body_to_model_list,
        get_thinking_extra_body,
        merge_thinking_extra_body,
    )

    assert get_thinking_extra_body("MiniMax-M3.1-Flash") == {"reasoning_effort": "low"}
    assert get_thinking_extra_body("minimax-m3.1-flash") == {"reasoning_effort": "low"}
    assert get_thinking_extra_body("MiniMax-M3") is None
    assert get_thinking_extra_body("deepseek-reasoner") is None
    assert get_thinking_extra_body("deepseek-chat") == {"thinking": {"type": "enabled"}}

    # Preserves YAML deployment extra_body (e.g. OpenRouter provider routing & privacy)
    # without mutating caller data, and honors explicit user overrides.
    original_model_list = [
        {
            "model_name": "fast-minimax",
            "litellm_params": {
                "model": "openai/minimax/minimax-m3.1-flash",
                "api_base": "https://openrouter.ai/api/v1",
                "extra_body": {
                    "provider": {
                        "only": ["minimax"],
                        "allow_fallbacks": False,
                        "data_collection": "deny",
                    }
                },
            },
        },
        {
            "model_name": "explicit-extra-body",
            "litellm_params": {
                "model": "openai/minimax/minimax-m3.1-flash",
                "extra_body": {
                    "provider": {"only": ["minimax"]},
                    "reasoning_effort": "high",
                },
            },
        },
        {
            "model_name": "explicit-top-level",
            "litellm_params": {
                "model": "openai/minimax/minimax-m3.1-flash",
                "reasoning_effort": "medium",
                "extra_body": {"provider": {"only": ["minimax"]}},
            },
        },
    ]
    prepared = apply_thinking_extra_body_to_model_list(original_model_list)
    assert "reasoning_effort" not in original_model_list[0]["litellm_params"]["extra_body"]
    assert prepared[0]["litellm_params"]["extra_body"] == {
        "provider": {
            "only": ["minimax"],
            "allow_fallbacks": False,
            "data_collection": "deny",
        },
        "reasoning_effort": "low",
    }
    assert prepared[1]["litellm_params"]["extra_body"] == {
        "provider": {"only": ["minimax"]},
        "reasoning_effort": "high",
    }
    assert prepared[2]["litellm_params"]["extra_body"] == {
        "provider": {"only": ["minimax"]},
    }
    assert merge_thinking_extra_body({"reasoning_effort": "medium"}, {"reasoning_effort": "low"}) is None


def test_convert_messages_mid_run_cross_model_fallback_preserves_neutral_tool_pairs_and_drops_orphans() -> None:
    """Mid-run failover from model_A to model_B keeps neutral assistant(tool_calls)+tool pairs and drops orphans."""
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    adapter._config = SimpleNamespace(llm_model_list=[])

    # Step 1 succeeded on anthropic/claude-sonnet-4-6 with opaque thinking blocks, Gemini-style signature,
    # and two parallel tool calls; runner appended untagged role=="tool" results + one stray orphan tool msg.
    messages = [
        {"role": "system", "content": "You are an analyst."},
        {"role": "user", "content": "Analyze 600519"},
        {"role": "tool", "tool_call_id": "stray_orphan_before", "content": "must-drop"},
        {
            "role": "assistant",
            "content": "Checking quote and news.",
            "_trace_provider": "anthropic",
            "_trace_model": "anthropic/claude-sonnet-4-6",
            "provider_blocks": [
                {"type": "thinking", "thinking": "internal plan", "signature": "sig_claude"},
                {"type": "redacted_thinking", "data": "cipher"},
                {"type": "text", "text": "Checking quote and news."},
                {"type": "tool_use", "id": "call_1", "name": "get_quote", "input": {"code": "600519"}},
            ],
            "reasoning_content": "internal plan",
            "tool_calls": [
                {
                    "id": "call_1",
                    "name": "get_quote",
                    "arguments": {"code": "600519"},
                    "thought_signature": "sig-gem",
                    "provider_specific_fields": {
                        "thought_signature": "sig-gem",
                        "extra_content": {"google": {"thought_signature": "sig-gem"}},
                    },
                },
                {
                    "id": "call_unanswered",
                    "name": "get_news",
                    "arguments": {"code": "600519"},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": '{"price": 1520.0}'},
        {"role": "tool", "tool_call_id": "orphan_unmatched", "content": "must-drop-too"},
    ]

    for fallback_target in (
        "openai/gpt-4o",
        "openai/responses/gpt-5",
        "gemini/gemini-2.5-flash",
        "deepseek/deepseek-reasoner",
        "anthropic/claude-haiku-4-5",
    ):
        converted = adapter._convert_messages(messages, target_model=fallback_target)
        assert [m["role"] for m in converted] == ["system", "user", "assistant", "tool"], fallback_target
        asst = converted[2]
        assert asst["content"] == "Checking quote and news."
        assert "provider_blocks" not in asst
        assert "thinking_blocks" not in asst
        assert "reasoning_content" not in asst
        assert len(asst["tool_calls"]) == 1
        assert asst["tool_calls"][0] == {
            "id": "call_1",
            "type": "function",
            "function": {"name": "get_quote", "arguments": '{"code": "600519"}'},
        }
        assert converted[3] == {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": '{"price": 1520.0}',
        }


def test_convert_messages_preserves_deepseek_reasoning_within_deepseek_and_strips_relay_thinking_blocks() -> None:
    """DeepSeek->DeepSeek fallback keeps reasoning_content; OpenAI relay target never receives thinking blocks."""
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    adapter._config = SimpleNamespace(llm_model_list=[])

    ds_messages = [
        {"role": "user", "content": "Check 600519"},
        {
            "role": "assistant",
            "content": None,
            "_trace_provider": "deepseek",
            "_trace_model": "deepseek/deepseek-chat",
            "reasoning_content": "",
            "tool_calls": [{"id": "call_ds", "name": "get_quote", "arguments": {"code": "600519"}}],
        },
        {"role": "tool", "tool_call_id": "call_ds", "content": '{"price": 1500}'},
    ]
    ds_to_reasoner = adapter._convert_messages(ds_messages, target_model="deepseek/deepseek-reasoner")
    assert ds_to_reasoner[1]["reasoning_content"] == ""
    ds_to_openai = adapter._convert_messages(ds_messages, target_model="openai/gpt-4o")
    assert "reasoning_content" not in ds_to_openai[1]

    # Relay returning Claude-style content_blocks under openai/ model must not replay thinking blocks into content
    relay_messages = [
        {"role": "user", "content": "Check"},
        {
            "role": "assistant",
            "content": "Visible text",
            "_trace_provider": "openai",
            "_trace_model": "openai/claude-via-relay",
            "provider_blocks": [
                {"type": "thinking", "thinking": "secret", "signature": "sig"},
                {"type": "text", "text": "Visible text"},
            ],
            "tool_calls": [{"id": "c1", "name": "get_quote", "arguments": {}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "{}"},
    ]
    same_relay = adapter._convert_messages(relay_messages, target_model="openai/claude-via-relay")
    assert same_relay[1]["content"] == "Visible text"


def test_convert_messages_preserves_signed_thinking_blocks_for_vertex_claude_and_strips_for_openai_relay() -> None:
    """Anthropic wire-protocol targets (including Vertex AI Claude) keep signed thinking blocks on same-model replay."""
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    adapter._config = SimpleNamespace(
        llm_model_list=[
            {
                "model_name": "anthropic/claude-via-openai-relay",
                "litellm_params": {
                    "model": "anthropic/claude-sonnet-4-6",
                    "api_base": "https://relay.example/v1",
                    "api_key": "sk-relay",
                },
                "model_info": {"dsa_channel_protocol": "openai"},
            },
            {
                "model_name": "vertex-claude-alias",
                "litellm_params": {
                    "model": "vertex_ai/claude-sonnet-4-6",
                },
            },
        ]
    )

    signed_blocks = [
        {"type": "thinking", "thinking": "step-by-step plan", "signature": "sig_vertex_123"},
        {"type": "redacted_thinking", "data": "opaque_cipher"},
        {"type": "text", "text": "Checking quote."},
    ]

    for vertex_model in (
        "vertex_ai/claude-sonnet-4-6",
        "vertex_ai/anthropic/claude-sonnet-4-6",
        "vertex_ai_beta/claude-sonnet-4-6",
    ):
        provider_ns = vertex_model.split("/", 1)[0]
        messages = [
            {"role": "user", "content": "Analyze 600519"},
            {
                "role": "assistant",
                "content": "Checking quote.",
                "_trace_provider": provider_ns,
                "_trace_model": vertex_model,
                "provider_blocks": signed_blocks,
                "tool_calls": [{"id": "toolu_1", "name": "get_quote", "arguments": {"code": "600519"}}],
            },
            {"role": "tool", "tool_call_id": "toolu_1", "content": '{"price": 1550}'},
        ]
        same_model = adapter._convert_messages(messages, target_model=vertex_model)
        assert same_model[1]["content"] == signed_blocks, vertex_model

        # Cross-model fallback away from Vertex Claude must still strip opaque thinking blocks.
        cross_model = adapter._convert_messages(messages, target_model="anthropic/claude-sonnet-4-6")
        assert cross_model[1]["content"] == "Checking quote."
        assert cross_model[1]["tool_calls"][0]["id"] == "toolu_1"

    # Router alias pointing to vertex_ai/claude-sonnet-4-6 also preserves signed thinking blocks.
    alias_messages = [
        {"role": "user", "content": "Analyze 600519"},
        {
            "role": "assistant",
            "content": "Checking quote.",
            "_trace_provider": "vertex_ai",
            "_trace_model": "vertex-claude-alias",
            "provider_blocks": signed_blocks,
            "tool_calls": [{"id": "toolu_alias", "name": "get_quote", "arguments": {"code": "600519"}}],
        },
        {"role": "tool", "tool_call_id": "toolu_alias", "content": '{"price": 1550}'},
    ]
    same_alias = adapter._convert_messages(alias_messages, target_model="vertex-claude-alias")
    assert same_alias[1]["content"] == signed_blocks

    # An anthropic/ model served behind an OpenAI-compatible relay resolves to openai_chat and strips thinking blocks.
    relay_messages = [
        {"role": "user", "content": "Analyze 600519"},
        {
            "role": "assistant",
            "content": "Checking quote.",
            "_trace_provider": "anthropic",
            "_trace_model": "anthropic/claude-via-openai-relay",
            "provider_blocks": signed_blocks,
            "tool_calls": [{"id": "call_r1", "name": "get_quote", "arguments": {"code": "600519"}}],
        },
        {"role": "tool", "tool_call_id": "call_r1", "content": '{"price": 1550}'},
    ]
    relay_converted = adapter._convert_messages(
        relay_messages,
        target_model="anthropic/claude-via-openai-relay",
    )
    assert relay_converted[1]["content"] == "Checking quote."


def test_convert_messages_multi_protocol_yaml_alias_preserves_anthropic_thinking_blocks() -> None:
    """When one YAML alias has both OpenAI relay (first/priority=10) and Anthropic (priority=0), keep thinking blocks."""
    adapter = LLMToolAdapter.__new__(LLMToolAdapter)
    adapter._config = SimpleNamespace(
        llm_model_list=[
            {
                "model_name": "claude-mixed-alias",
                "litellm_params": {
                    "model": "openai/claude-sonnet-4-6",
                    "api_base": "https://relay.example/v1",
                    "api_key": "sk-relay",
                    "priority": 10,
                },
            },
            {
                "model_name": "claude-mixed-alias",
                "litellm_params": {
                    "model": "anthropic/claude-sonnet-4-6",
                    "api_key": "sk-ant",
                    "priority": 0,
                },
            },
        ]
    )
    signed_blocks = [
        {"type": "thinking", "thinking": "deep plan", "signature": "sig_mixed"},
        {"type": "redacted_thinking", "data": "cipher_mixed"},
        {"type": "text", "text": "Checking quote."},
    ]
    messages = [
        {"role": "user", "content": "Analyze 600519"},
        {
            "role": "assistant",
            "content": "Checking quote.",
            "_trace_provider": "openai",
            "_trace_model": "claude-mixed-alias",
            "provider_blocks": signed_blocks,
            "tool_calls": [{"id": "toolu_m1", "name": "get_quote", "arguments": {"code": "600519"}}],
        },
        {"role": "tool", "tool_call_id": "toolu_m1", "content": '{"price": 1550}'},
    ]
    converted = adapter._convert_messages(messages, target_model="claude-mixed-alias")
    assert converted[1]["content"] == signed_blocks
