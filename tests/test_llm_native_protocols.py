# -*- coding: utf-8 -*-
"""Suites 3 & 4: Per-protocol payload golden tests, 2-turn Anthropic/Gemini replay, and exhaustive SSE fuzzing."""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Iterable, List

import httpx
import pytest

from src.agent.llm_adapter import LLMToolAdapter
from src.config import Config
from src.llm.anthropic_transport import (
    build_anthropic_payload,
    iter_anthropic_stream_chunks,
    parse_anthropic_response,
)
from src.llm.errors import (
    call_litellm_with_param_recovery,
    classify_litellm_generation_param_error,
)
from src.llm.gemini_transport import (
    _clean_gemini_schema,
    build_gemini_payload,
    iter_gemini_stream_chunks,
    parse_gemini_response,
)
from src.llm.native_resolve import resolve_deployment
from src.llm.native_types import (
    DeploymentSpec,
    NativeAPIError,
    NativeBadRequestError,
    NativeContentFilterError,
    NativeIncompleteStreamError,
    NativeProviderBlockedError,
    NativeRateLimitError,
    classify_http_error,
)
from src.llm.openai_transport import (
    build_chat_completions_payload,
    build_responses_api_payload,
    iter_openai_stream_chunks,
    parse_chat_completion_response,
    parse_responses_api_response,
    prepare_openai_request,
)
from src.llm.sse import iter_sse_events
from src.llm.transport import create_native_transport, use_transport


# ============================================================
# Suite 3: Per-Protocol Payload Golden Tests & 2-Turn Replays
# ============================================================


def test_openai_chat_payload_max_completion_tokens_stream_options_store_and_sanitization() -> None:
    """OpenAI Chat maps max_tokens for o1/o3/o4/gpt-5, gates stream_options, preserves store, strips trace keys."""
    messages = [
        {
            "role": "assistant",
            "content": "partial",
            "reasoning_content": "step by step",
            "provider_specific_fields": {"internal": "drop"},
            "thinking_blocks": [{"type": "thinking", "thinking": "x"}],
            "_dsa_trace_provider": "deepseek",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_quote", "arguments": '{"code":"600519"}'},
                    "provider_specific_fields": {
                        "thought_signature": "sig-g",
                        "extra_content": {"google": {"thought_signature": "sig-g"}},
                    },
                }
            ],
        }
    ]

    # 1. gpt-5 on third-party relay -> max_completion_tokens, NO auto stream_options, store passed through
    relay_payload = build_chat_completions_payload(
        wire_model="gpt-5-mini",
        messages=messages,
        stream=True,
        endpoint_url="https://relay.example.com/v1/chat/completions",
        max_tokens=1024,
        store=False,
    )
    assert relay_payload["max_completion_tokens"] == 1024
    assert "max_tokens" not in relay_payload
    assert "stream_options" not in relay_payload
    assert relay_payload["store"] is False
    wire_msg = relay_payload["messages"][0]
    assert "reasoning_content" not in wire_msg
    assert "provider_specific_fields" not in wire_msg
    assert "thinking_blocks" not in wire_msg
    assert "_dsa_trace_provider" not in wire_msg
    assert "provider_specific_fields" not in wire_msg["tool_calls"][0]
    assert wire_msg["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "sig-g"

    # 1b. DeepSeek model on direct/relay endpoint preserves reasoning_content while stripping internal trace keys
    ds_payload = build_chat_completions_payload(
        wire_model="deepseek-reasoner",
        messages=messages,
        provider="deepseek",
        endpoint_url="https://api.deepseek.com/v1/chat/completions",
    )
    ds_wire_msg = ds_payload["messages"][0]
    assert ds_wire_msg["reasoning_content"] == "step by step"
    assert "provider_specific_fields" not in ds_wire_msg
    assert "thinking_blocks" not in ds_wire_msg
    assert "_dsa_trace_provider" not in ds_wire_msg

    # 2. Official api.openai.com streaming -> auto include_usage
    official_payload = build_chat_completions_payload(
        wire_model="gpt-4o",
        messages=[{"role": "user", "content": "hi"}],
        stream=True,
        endpoint_url="https://api.openai.com/v1/chat/completions",
        max_tokens=256,
    )
    assert official_payload["max_tokens"] == 256
    assert official_payload["stream_options"] == {"include_usage": True}

    # 3. Response parses content_blocks and extra_content.google.thought_signature
    parsed = parse_chat_completion_response(
        {
            "id": "chatcmpl-x",
            "model": "gemini-2.5-flash",
            "choices": [
                {
                    "index": 0,
                    "content_blocks": [{"type": "thinking", "text": "t"}, {"type": "text", "text": "ans"}],
                    "message": {
                        "role": "assistant",
                        "content": "ans",
                        "tool_calls": [
                            {
                                "id": "call_g1",
                                "type": "function",
                                "function": {"name": "lookup", "arguments": "{}"},
                                "extra_content": {"google": {"thought_signature": "sig-from-google"}},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        }
    )
    assert parsed.choices[0].content_blocks == [{"type": "thinking", "text": "t"}, {"type": "text", "text": "ans"}]
    assert parsed.choices[0].message is not None
    assert parsed.choices[0].message.tool_calls is not None
    assert parsed.choices[0].message.tool_calls[0].thought_signature == "sig-from-google"
    assert parsed.choices[0].message.tool_calls[0].provider_specific_fields["thought_signature"] == "sig-from-google"


def test_openai_chat_request_defaults_and_400_param_recovery() -> None:
    """R8 request_defaults flow into payload (overridden by call kwargs); errors.py recovers max_tokens & stream_options."""
    spec = resolve_deployment(
        {
            "model_name": "my-gpt",
            "litellm_params": {
                "model": "openai/gpt-4o",
                "api_base": "https://relay.example.com/v1",
                "api_key": "sk-1234",
                "temperature": 0.2,
                "store": False,
                "max_tokens": 500,
            },
        }
    )
    assert isinstance(spec, DeploymentSpec)
    _url, _headers, payload, _timeout = prepare_openai_request(
        spec,
        [{"role": "user", "content": "hi"}],
        False,
        {"temperature": 0.9},
    )
    assert payload["temperature"] == 0.9
    assert payload["store"] is False
    assert payload["max_tokens"] == 500

    # errors.py one-shot 400 recovery: max_tokens -> max_completion_tokens
    rec1 = classify_litellm_generation_param_error(
        NativeBadRequestError("Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead.")
    )
    assert rec1 is not None
    assert rec1.rename_params == {"max_tokens": "max_completion_tokens"}

    seen_calls: List[Dict[str, Any]] = []

    def _flaky_call(kw: Dict[str, Any]) -> str:
        seen_calls.append(dict(kw))
        if "max_tokens" in kw:
            raise NativeBadRequestError("Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens'.")
        return "ok"

    assert call_litellm_with_param_recovery(
        _flaky_call,
        model="openai/custom-reasoning",
        call_kwargs={"model": "openai/custom-reasoning", "max_tokens": 777},
        cache_recovery=False,
    ) == "ok"
    assert seen_calls[1]["max_completion_tokens"] == 777
    assert "max_tokens" not in seen_calls[1]

    # errors.py one-shot 400 recovery: stream_options unsupported
    rec2 = classify_litellm_generation_param_error(
        NativeBadRequestError("Unrecognized request argument supplied: stream_options")
    )
    assert rec2 is not None
    assert rec2.omit_params == ("stream_options",)


def test_openai_responses_store_false_encrypted_reasoning_replay_and_incomplete() -> None:
    """OpenAI Responses defaults store=False + encrypted reasoning replay, honors store=True, maps incomplete -> length."""
    payload = build_responses_api_payload(
        wire_model="gpt-5",
        messages=[{"role": "user", "content": "analyze"}],
        stream=False,
    )
    assert payload["store"] is False
    assert "reasoning.encrypted_content" in payload["include"]

    payload_stored = build_responses_api_payload(
        wire_model="gpt-5",
        messages=[{"role": "user", "content": "analyze"}],
        stream=False,
        store=True,
    )
    assert payload_stored["store"] is True
    assert "include" not in payload_stored

    # Parse response with encrypted reasoning and status=incomplete
    parsed = parse_responses_api_response(
        {
            "id": "resp_1",
            "model": "gpt-5",
            "status": "incomplete",
            "output": [
                {
                    "type": "reasoning",
                    "id": "rs_01",
                    "summary": [{"type": "summary_text", "text": "checked PE"}],
                    "encrypted_content": "enc_blob_xyz",
                },
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "Partial answer"}],
                },
            ],
            "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
        }
    )
    assert parsed.choices[0].finish_reason == "length"
    assert parsed.choices[0].message is not None
    assert parsed.choices[0].message.content == "Partial answer"
    assert parsed.choices[0].message.provider_blocks is not None
    assert parsed.choices[0].message.provider_blocks[0]["encrypted_content"] == "enc_blob_xyz"

    # Turn 2 replays encrypted reasoning item before assistant message
    turn2 = build_responses_api_payload(
        wire_model="gpt-5",
        messages=[
            {"role": "user", "content": "analyze"},
            {
                "role": "assistant",
                "content": parsed.choices[0].message.provider_blocks,
            },
            {"role": "user", "content": "continue"},
        ],
    )
    assert turn2["input"][1]["type"] == "reasoning"
    assert turn2["input"][1]["encrypted_content"] == "enc_blob_xyz"
    assert turn2["input"][2]["role"] == "assistant"


def test_anthropic_two_turn_thinking_and_visible_text_replay_through_llm_tool_adapter(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Anthropic preserves BOTH thinking AND visible text across 2-turn LLMToolAdapter replay, joins text with ''."""
    captured_bodies: List[Dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_bodies.append(body)
        if len(captured_bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "msg_1",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [
                        {"type": "thinking", "thinking": "Checking fundamentals...", "signature": "sig_abc"},
                        {"type": "text", "text": "Let me look "},
                        {"type": "text", "text": "up 600519."},
                        {"type": "tool_use", "id": "toolu_01", "name": "get_quote", "input": {"code": "600519"}},
                    ],
                    "stop_reason": "tool_use",
                    "usage": {"input_tokens": 100, "output_tokens": 40},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "msg_2",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "Final answer"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 150, "output_tokens": 20},
            },
        )

    transport = create_native_transport(
        http_transport=httpx.MockTransport(_handler),
    )
    cfg = Config(
        litellm_model="anthropic/claude-sonnet-4-6",
        agent_litellm_model="anthropic/claude-sonnet-4-6",
        anthropic_api_keys=["sk-ant-test-12345678"],
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_quote",
                "description": "Get stock quote",
                "parameters": {"type": "object", "properties": {"code": {"type": "string"}}},
            },
        }
    ]
    with use_transport(transport):
        adapter = LLMToolAdapter(cfg)
        turn1 = adapter.call_with_tools(
            messages=[{"role": "user", "content": "Analyze 600519"}],
            tools=tools,
        )
        # Text blocks joined with "" (not "\n")
        assert turn1.content == "Let me look up 600519."
        assert len(turn1.tool_calls) == 1
        assert turn1.tool_calls[0].id == "toolu_01"
        # provider_blocks keeps thinking AND visible text without duplicating thinking
        thinking_blocks = [b for b in turn1.provider_blocks if b.get("type") == "thinking"]
        text_blocks = [b for b in turn1.provider_blocks if b.get("type") == "text"]
        assert len(thinking_blocks) == 1
        assert len(text_blocks) == 2

        # Turn 2 replay through LLMToolAdapter
        history = [
            {"role": "user", "content": "Analyze 600519"},
            {
                "role": "assistant",
                "content": turn1.content,
                "provider_blocks": turn1.provider_blocks,
                "tool_calls": [
                    {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                    for tc in turn1.tool_calls
                ],
            },
            {"role": "tool", "tool_call_id": "toolu_01", "content": '{"price": 1600}'},
        ]
        turn2 = adapter.call_with_tools(messages=history, tools=tools)
        assert turn2.content == "Final answer"

    # Verify turn 2 wire payload preserved thinking + BOTH text blocks + tool_use in exact order!
    replayed_assistant = captured_bodies[1]["messages"][1]
    assert replayed_assistant["role"] == "assistant"
    block_types = [b["type"] for b in replayed_assistant["content"]]
    assert block_types == ["thinking", "text", "text", "tool_use"]
    assert replayed_assistant["content"][0]["signature"] == "sig_abc"
    assert "".join(b["text"] for b in replayed_assistant["content"] if b["type"] == "text") == "Let me look up 600519."

    # Additional Anthropic payload checks: list system cache_control, empty user text drop, leading user turn, reasoning_effort budget log
    with caplog.at_level(logging.INFO, logger="src.llm.anthropic_transport"):
        anth_body = build_anthropic_payload(
            wire_model="claude-sonnet-4-6",
            messages=[
                {
                    "role": "system",
                    "content": [
                        {"type": "text", "text": "System rules", "cache_control": {"type": "ephemeral"}},
                    ],
                },
                {"role": "assistant", "content": "Assistant first"},
                {"role": "user", "content": [{"type": "text", "text": ""}, {"type": "text", "text": "Hello"}]},
            ],
            max_tokens=1024,
            reasoning_effort="medium",
        )
    assert anth_body["system"] == [{"type": "text", "text": "System rules", "cache_control": {"type": "ephemeral"}}]
    assert anth_body["messages"][0]["role"] == "user"
    assert anth_body["thinking"] == {"type": "enabled", "budget_tokens": 4096}
    assert anth_body["max_tokens"] == 4096 + 1024
    assert "Adjusted max_tokens" in caplog.text
    # Empty user text block omitted
    last_user_blocks = anth_body["messages"][-1]["content"]
    assert all(b.get("text") != "" for b in last_user_blocks if b.get("type") == "text")


def test_gemini_two_turn_replay_thought_signature_block_reason_schema_and_extra_body() -> None:
    """Gemini preserves functionCall.id, replays thoughtSignature on any part, enforces allowlist & schema parity."""
    captured_bodies: List[Dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_bodies.append(body)
        if len(captured_bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "responseId": "gem_1",
                    "modelVersion": "gemini-2.5-flash",
                    "candidates": [
                        {
                            "index": 0,
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"text": "Checking quote.", "thoughtSignature": "text-sig-111"},
                                    {
                                        "functionCall": {
                                            "id": "fc_native_42",
                                            "name": "get_quote",
                                            "args": {"code": "600519"},
                                        },
                                        "thoughtSignature": "fc-sig-222",
                                    },
                                ],
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 15, "totalTokenCount": 65},
                },
            )
        return httpx.Response(
            200,
            json={
                "responseId": "gem_2",
                "modelVersion": "gemini-2.5-flash",
                "candidates": [
                    {
                        "index": 0,
                        "content": {"role": "model", "parts": [{"text": "Done."}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 80, "candidatesTokenCount": 5, "totalTokenCount": 85},
            },
        )

    transport = create_native_transport(
        http_transport=httpx.MockTransport(_handler),
    )
    cfg = Config(
        litellm_model="gemini/gemini-2.5-flash",
        agent_litellm_model="gemini/gemini-2.5-flash",
        gemini_api_keys=["AIzaTestKey012345678901234"],
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_quote",
                "description": "Get quote",
                "parameters": {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "$defs": {"Code": {"type": ["string", "null"], "additionalProperties": False}},
                    "type": "object",
                    "properties": {"code": {"$ref": "#/$defs/Code"}},
                    "additionalProperties": False,
                },
            },
        }
    ]
    with use_transport(transport):
        adapter = LLMToolAdapter(cfg)
        turn1 = adapter.call_with_tools(messages=[{"role": "user", "content": "Check 600519"}], tools=tools)
        assert turn1.tool_calls[0].id == "fc_native_42"
        assert turn1.tool_calls[0].thought_signature == "fc-sig-222"
        assert turn1.provider_blocks[0]["thoughtSignature"] == "text-sig-111"

        # Turn 2 replays BOTH text thoughtSignature AND functionCall id + thoughtSignature AND functionResponse id
        history = [
            {"role": "user", "content": "Check 600519"},
            {
                "role": "assistant",
                "content": turn1.content,
                "provider_blocks": turn1.provider_blocks,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "name": tc.name,
                        "arguments": tc.arguments,
                        "thought_signature": tc.thought_signature,
                        "provider_specific_fields": tc.provider_specific_fields,
                    }
                    for tc in turn1.tool_calls
                ],
            },
            {"role": "tool", "tool_call_id": "fc_native_42", "content": '{"price": 1600}'},
        ]
        turn2 = adapter.call_with_tools(messages=history, tools=tools)
        assert turn2.content == "Done."

    # Verify schema sanitization (inlined $ref, nullable type array, stripped $schema/additionalProperties)
    decl_params = captured_bodies[0]["tools"][0]["functionDeclarations"][0]["parameters"]
    assert "$schema" not in decl_params
    assert "$defs" not in decl_params
    assert "additionalProperties" not in decl_params
    assert decl_params["properties"]["code"] == {"type": "string", "nullable": True}

    # Verify Turn 2 wire replay
    model_parts = captured_bodies[1]["contents"][1]["parts"]
    assert model_parts[0]["thoughtSignature"] == "text-sig-111"
    assert model_parts[1]["functionCall"]["id"] == "fc_native_42"
    assert model_parts[1]["thoughtSignature"] == "fc-sig-222"
    tool_resp_part = captured_bodies[1]["contents"][2]["parts"][0]["functionResponse"]
    assert tool_resp_part["id"] == "fc_native_42"
    assert tool_resp_part["name"] == "get_quote"

    # Deterministic fallback ID when provider omits functionCall.id
    r_a = parse_gemini_response(
        {"candidates": [{"index": 0, "content": {"parts": [{"functionCall": {"name": "f", "args": {"x": 1}}}]}, "finishReason": "STOP"}]}
    )
    r_b = parse_gemini_response(
        {"candidates": [{"index": 0, "content": {"parts": [{"functionCall": {"name": "f", "args": {"x": 1}}}]}, "finishReason": "STOP"}]}
    )
    assert r_a.choices[0].message.tool_calls[0].id == r_b.choices[0].message.tool_calls[0].id

    # promptFeedback.blockReason raises NativeContentFilterError
    with pytest.raises(NativeContentFilterError, match="SAFETY"):
        parse_gemini_response({"promptFeedback": {"blockReason": "SAFETY"}})

    # extra_body allowlist, inlineData pass-through, reasoning_effort, reject arbitrary HTTP image URL
    gem_body = build_gemini_payload(
        wire_model="gemini-2.5-flash",
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "describe"},
                    {"inlineData": {"mimeType": "image/png", "data": "AAAA"}},
                ],
            }
        ],
        reasoning_effort="low",
        extra_body={
            "generationConfig": {"candidateCount": 2},
            "safetySettings": [{"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"}],
            "forbidden_top_level_key": "must_be_dropped",
        },
    )
    assert "forbidden_top_level_key" not in gem_body
    assert gem_body["generationConfig"]["candidateCount"] == 2
    assert gem_body["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 1024}
    assert gem_body["contents"][0]["parts"][1] == {"inlineData": {"mimeType": "image/png", "data": "AAAA"}}

    with pytest.raises(NativeBadRequestError, match="HTTP\\(S\\) image URLs"):
        build_gemini_payload(
            wire_model="gemini-2.5-flash",
            messages=[{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]}],
        )

    # Per-candidate streaming tool state
    stream_bytes = [
        b'data: {"candidates":[{"index":0,"content":{"parts":[{"functionCall":{"name":"fn0","args":{}}}]}},{"index":1,"content":{"parts":[{"functionCall":{"name":"fn1","args":{}}}]}}]}\n\n',
        b'data: {"candidates":[{"index":0,"content":{"parts":[{"functionCall":{"name":"fn0_b","args":{}}}]},"finishReason":"STOP"},{"index":1,"finishReason":"STOP"}]}\n\n',
    ]
    chunks = list(iter_gemini_stream_chunks(stream_bytes, default_model="gemini-2.5-flash"))
    assert chunks[0].choices[0].delta.tool_calls[0].index == 0
    assert chunks[0].choices[1].delta.tool_calls[0].index == 0
    assert chunks[1].choices[0].delta.tool_calls[0].index == 1


def test_all_protocols_in_band_errors_html_200_and_waf_403_classification() -> None:
    """HTTP 200 JSON error, HTTP 200 HTML, WAF 403, and Model disabled 403 are classified accurately."""
    # 1. HTTP 200 JSON {"error": ...} raises classified error (never IndexError!)
    with pytest.raises(NativeRateLimitError):
        parse_chat_completion_response({"error": {"message": "Rate limit exceeded", "type": "rate_limit_error"}})
    with pytest.raises(NativeAPIError):
        parse_anthropic_response({"error": {"type": "overloaded_error", "message": "Overloaded"}})
    with pytest.raises(NativeRateLimitError):
        parse_gemini_response({"error": {"code": 429, "message": "Quota exceeded"}})

    # 2. HTTP 200 text/html fails fast with /v1 hint
    def _html_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<!DOCTYPE html><html><body>Landing Page</body></html>")

    transport = create_native_transport(http_transport=httpx.MockTransport(_html_handler))
    with pytest.raises(NativeBadRequestError, match="text/html"):
        transport.completion(
            model="openai/gpt-4o",
            api_base="https://relay.example.com",
            api_key="sk-1234",
            messages=[{"role": "user", "content": "hi"}],
        )

    # 3. Cloudflare/WAF HTML 403 -> NativeProviderBlockedError with truncated body <= 512 chars
    huge_html = "<!DOCTYPE html><html><title>Just a moment...</title><body>" + ("x" * 2000) + "</body></html>"
    waf_err = classify_http_error(
        403,
        huge_html,
        provider="openai",
        headers={"content-type": "text/html", "cf-ray": "abc123"},
    )
    assert isinstance(waf_err, NativeProviderBlockedError)
    assert waf_err.is_waf_blocked is True
    assert len(str(waf_err.body)) <= 512

    # 4. Model disabled 403 -> NativeProviderBlockedError (NOT AuthenticationError)
    disabled_err = classify_http_error(
        403,
        json.dumps({"error": {"message": "Model is disabled for this organization"}}),
        provider="openai",
    )
    assert isinstance(disabled_err, NativeProviderBlockedError)
    assert disabled_err.error_code == "model_access_denied"


# ============================================================
# Suite 4: Exhaustive SSE Fuzzing
# ============================================================


_OPENAI_CHAT_SSE_FIXTURE = (
    b"\xef\xbb\xbf"  # UTF-8 BOM
    b": keepalive comment\r\n\r\n"
    b'data: {"id":"c1","model":"gpt-4o","choices":[{"index":0,"delta":{"content":"\xe8\xb4\xb5\xe5\xb7\x9e"}}]}\r\n\r\n'
    b'data: {"id":"c1","model":"gpt-4o","choices":[{"index":0,"delta":{"content":"\xe8\x8c\x85\xe5\x8f\xb0"},"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\r\n\r\n"
)

_OPENAI_RESPONSES_SSE_FIXTURE = (
    b"event: response.reasoning_text.delta\r"
    b'data: {"type":"response.reasoning_text.delta","delta":"think "}\r\r'
    b"event: response.output_text.delta\n"
    b'data: {"type":"response.output_text.delta","delta":"OK"}\n\n'
    b"event: response.refusal.delta\n"
    b'data: {"type":"response.refusal.delta","delta":"!"}\n\n'
    b"event: response.incomplete\n"
    b'data: {"type":"response.incomplete","response":{"id":"r1","model":"gpt-5","status":"incomplete","usage":{"input_tokens":4,"output_tokens":2}}}\n\n'
)

_ANTHROPIC_SSE_FIXTURE = (
    b'event: message_start\ndata: {"type":"message_start","message":{"id":"m1","model":"claude-sonnet-4-6","usage":{"input_tokens":5}}}\n\n'
    b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"\xe6\x88\x90\xe5\x8a\x9f"}}\n\n'
    b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}\n\n'
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)

_GEMINI_SSE_FIXTURE = (
    b'data: {"responseId":"g1","modelVersion":"gemini-2.5-flash","candidates":[{"index":0,"content":{"parts":[{"text":"Hi"}]}}]}\n\n'
    b'data: {"responseId":"g1","modelVersion":"gemini-2.5-flash","candidates":[{"index":0,"content":{"parts":[{"text":"!"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":3,"candidatesTokenCount":2}}\n\n'
)


def _split_1_byte(raw: bytes) -> List[bytes]:
    return [raw[i : i + 1] for i in range(len(raw))]


def test_sse_fuzz_every_byte_offset_and_1_byte_chunks_all_protocols() -> None:
    """Every protocol SSE fixture parses identically across 1-byte chunks and every single split offset."""
    chat_spec = DeploymentSpec(alias="m", wire_model="gpt-4o", protocol="openai_chat", provider="openai")
    resp_spec = DeploymentSpec(alias="m", wire_model="gpt-5", protocol="openai_responses", provider="openai")

    # 1. OpenAI Chat: BOM + CRLF/LF mix + multibyte CJK split at EVERY offset & 1-byte
    expected_chat = "".join(c.choices[0].delta.content or "" for c in iter_openai_stream_chunks(chat_spec, [_OPENAI_CHAT_SSE_FIXTURE]))
    assert expected_chat == "贵州茅台"
    assert "".join(c.choices[0].delta.content or "" for c in iter_openai_stream_chunks(chat_spec, _split_1_byte(_OPENAI_CHAT_SSE_FIXTURE))) == "贵州茅台"
    for offset in range(1, len(_OPENAI_CHAT_SSE_FIXTURE)):
        parts = [_OPENAI_CHAT_SSE_FIXTURE[:offset], _OPENAI_CHAT_SSE_FIXTURE[offset:]]
        got = "".join(c.choices[0].delta.content or "" for c in iter_openai_stream_chunks(chat_spec, parts))
        assert got == "贵州茅台", f"Failed at byte offset {offset}"

    # 2. OpenAI Responses: CR-only + LF + reasoning_text + refusal + response.incomplete -> length
    resp_chunks_1b = list(iter_openai_stream_chunks(resp_spec, _split_1_byte(_OPENAI_RESPONSES_SSE_FIXTURE)))
    assert "".join(c.choices[0].delta.content or "" for c in resp_chunks_1b) == "OK!"
    assert "".join(c.choices[0].delta.reasoning_content or "" for c in resp_chunks_1b) == "think "
    assert resp_chunks_1b[-1].choices[0].finish_reason == "length"
    for offset in range(1, len(_OPENAI_RESPONSES_SSE_FIXTURE)):
        parts = [_OPENAI_RESPONSES_SSE_FIXTURE[:offset], _OPENAI_RESPONSES_SSE_FIXTURE[offset:]]
        c_list = list(iter_openai_stream_chunks(resp_spec, parts))
        assert "".join(c.choices[0].delta.content or "" for c in c_list) == "OK!"

    # 3. Anthropic: 1-byte chunks & every offset
    anth_1b = "".join(c.choices[0].delta.content or "" for c in iter_anthropic_stream_chunks(_split_1_byte(_ANTHROPIC_SSE_FIXTURE)))
    assert anth_1b == "成功"
    for offset in range(1, len(_ANTHROPIC_SSE_FIXTURE)):
        parts = [_ANTHROPIC_SSE_FIXTURE[:offset], _ANTHROPIC_SSE_FIXTURE[offset:]]
        assert "".join(c.choices[0].delta.content or "" for c in iter_anthropic_stream_chunks(parts)) == "成功"

    # 4. Gemini: 1-byte chunks & every offset
    gem_1b = "".join(c.choices[0].delta.content or "" for c in iter_gemini_stream_chunks(_split_1_byte(_GEMINI_SSE_FIXTURE)))
    assert gem_1b == "Hi!"
    for offset in range(1, len(_GEMINI_SSE_FIXTURE)):
        parts = [_GEMINI_SSE_FIXTURE[:offset], _GEMINI_SSE_FIXTURE[offset:]]
        assert "".join(c.choices[0].delta.content or "" for c in iter_gemini_stream_chunks(parts)) == "Hi!"


def test_sse_fuzz_truncated_eof_missing_terminal_and_in_band_errors_raise() -> None:
    """Truncated EOF, missing terminal markers, and in-band SSE error frames MUST raise across all 4 protocols."""
    chat_spec = DeploymentSpec(alias="m", wire_model="gpt-4o", protocol="openai_chat", provider="openai")
    resp_spec = DeploymentSpec(alias="m", wire_model="gpt-5", protocol="openai_responses", provider="openai")

    # Truncated EOF mid-line / unterminated event frame (must NOT flush!)
    with pytest.raises(NativeIncompleteStreamError):
        list(iter_sse_events([b'data: {"partial": true}']))
    with pytest.raises(NativeIncompleteStreamError):
        list(iter_sse_events([b'data: {"no_blank_line": true}\n']))

    # Missing terminal markers for each of the 4 protocols
    with pytest.raises(NativeIncompleteStreamError):
        list(iter_openai_stream_chunks(chat_spec, [b'data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n']))
    with pytest.raises(NativeIncompleteStreamError):
        list(iter_openai_stream_chunks(resp_spec, [b'data: {"type":"response.output_text.delta","delta":"hi"}\n\n']))
    with pytest.raises(NativeIncompleteStreamError):
        list(iter_anthropic_stream_chunks([b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n']))
    with pytest.raises(NativeIncompleteStreamError):
        list(iter_gemini_stream_chunks([b'data: {"candidates":[{"index":0,"content":{"parts":[{"text":"hi"}]}}]}\n\n']))

    # In-band SSE error frames for all 4 protocols (with secret redaction!)
    secret = "sk-sse-super-secret-9999"
    with pytest.raises(NativeRateLimitError) as e_chat:
        list(iter_openai_stream_chunks(chat_spec, [f'data: {{"error":{{"message":"rate limit for {secret}","type":"rate_limit_error"}}}}\n\n'.encode()], secrets=[secret]))
    assert secret not in str(e_chat.value)
    assert secret not in str(e_chat.value.body)

    with pytest.raises(NativeAPIError) as e_resp:
        list(iter_openai_stream_chunks(resp_spec, [f'data: {{"type":"response.failed","response":{{"error":{{"message":"boom {secret}"}}}}}}\n\n'.encode()], secrets=[secret]))
    assert secret not in str(e_resp.value)

    with pytest.raises(NativeAPIError) as e_anth:
        list(iter_anthropic_stream_chunks([f'event: error\ndata: {{"type":"error","error":{{"type":"overloaded_error","message":"oops {secret}"}}}}\n\n'.encode()], secrets=[secret]))
    assert secret not in str(e_anth.value)

    with pytest.raises(NativeRateLimitError) as e_gem:
        list(iter_gemini_stream_chunks([f'data: {{"error":{{"code":429,"message":"quota {secret}"}}}}\n\n'.encode()], secrets=[secret]))
    assert secret not in str(e_gem.value)


def test_p0_3_and_p1_15_openai_store_precedence_trace_sanitizer_and_responses_stream_reasoning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-3: caller store=False wins over deployment_extra_body; P1-15: Responses stream preserves encrypted reasoning."""
    from src.llm.native_types import NativeBadRequestError
    from src.llm.openai_transport import (
        build_chat_completions_payload,
        build_responses_api_payload,
        prepare_openai_request,
    )

    # P0-3 Chat: explicit caller store=False stays authoritative over deployment_extra_body["store"]=True
    chat_body = build_chat_completions_payload(
        wire_model="gpt-4o",
        messages=[
            {
                "role": "assistant",
                "content": "hello",
                "_trace_provider": "openai",
                "_trace_model": "gpt-4o",
            },
            {"role": "user", "content": "next"},
        ],
        deployment_extra_body={"store": True},
        store=False,
    )
    assert chat_body["store"] is False
    # P2: _trace_provider and _trace_model are stripped from wire messages
    assert "_trace_provider" not in chat_body["messages"][0]
    assert "_trace_model" not in chat_body["messages"][0]

    # P0-3 Responses: string "false" -> False + encrypted reasoning preserved; invalid string raises
    resp_body = build_responses_api_payload(
        wire_model="gpt-5",
        messages=[{"role": "user", "content": "hi"}],
        deployment_extra_body={"store": True},
        store="false",
        parallel_tool_calls=False,
    )
    assert resp_body["store"] is False
    assert "reasoning.encrypted_content" in resp_body["include"]
    assert resp_body["parallel_tool_calls"] is False

    with pytest.raises(NativeBadRequestError):
        build_responses_api_payload(
            wire_model="gpt-5",
            messages=[{"role": "user", "content": "hi"}],
            store="definitely-not-a-bool",
        )

    # P2: direct-call extra_headers resolves os.environ/VAR instead of overwriting with raw ref
    monkeypatch.setenv("DSA_CUSTOM_HDR_VAL", "resolved-token-42")
    spec = DeploymentSpec(
        alias="openai/gpt-4o",
        wire_model="gpt-4o",
        protocol="openai_chat",
        provider="openai",
        api_base="https://relay.example/v1",
        api_key="sk-1234",
        endpoint_url="https://relay.example/v1/chat/completions",
        extra_headers={"X-Custom": "resolved-token-42"},
    )
    _url, hdrs, _payload, _timeout = prepare_openai_request(
        spec,
        [{"role": "user", "content": "hi"}],
        False,
        {"extra_headers": {"X-Custom": "os.environ/DSA_CUSTOM_HDR_VAL"}},
    )
    assert hdrs["X-Custom"] == "resolved-token-42"

    # P1-15 + P2: Responses streaming preserves encrypted reasoning items once in order & returns immediately on completed
    resp_spec = DeploymentSpec(alias="m", wire_model="gpt-5", protocol="openai_responses", provider="openai")
    sse_payload = (
        b'data: {"type":"response.output_item.done","output_index":0,"item":{"type":"reasoning","id":"rs_1","summary":[{"type":"summary_text","text":"step1"}],"encrypted_content":"ENC_BLOB_1"}}\n\n'
        b'data: {"type":"response.output_text.delta","delta":"done"}\n\n'
        b'data: {"type":"response.completed","response":{"id":"r1","model":"gpt-5","status":"completed","output":[{"type":"reasoning","id":"rs_1","encrypted_content":"ENC_BLOB_1"},{"type":"reasoning","id":"rs_2","encrypted_content":"ENC_BLOB_2"}],"usage":{"input_tokens":5,"output_tokens":2}}}\n\n'
        b'data: {"type":"response.output_text.delta","delta":"TRAILING_AFTER_COMPLETED"}\n\n'
    )
    chunks = list(iter_openai_stream_chunks(resp_spec, [sse_payload]))
    collected_blocks = [
        blk
        for ch in chunks
        for blk in (ch.choices[0].delta.provider_blocks or [])
    ]
    assert [b["id"] for b in collected_blocks] == ["rs_1", "rs_2"]
    assert [b["encrypted_content"] for b in collected_blocks] == ["ENC_BLOB_1", "ENC_BLOB_2"]
    assert "".join(c.choices[0].delta.content or "" for c in chunks) == "done"


def test_p1_16_and_p1_17_anthropic_interleaved_replay_response_format_and_thinking_guards() -> None:
    """P1-16: [thinking, tool_use, text] & [tool_use, text] keep wire order; P1-17: response_format handled; P2 guards."""
    from src.agent.llm_adapter import LLMToolAdapter
    from src.config import Config
    from src.llm.anthropic_transport import build_anthropic_payload, parse_anthropic_response
    from src.llm.native_types import NativeBadRequestError

    adapter = LLMToolAdapter(Config())

    # 1. [thinking, tool_use, text] replays in exact order through LLMToolAdapter
    raw_interleaved = {
        "id": "msg_order_1",
        "role": "assistant",
        "model": "claude-sonnet-4-6",
        "content": [
            {"type": "thinking", "thinking": "plan", "signature": "sig_plan"},
            {"type": "tool_use", "id": "toolu_mid", "name": "lookup", "input": {"code": "600519"}},
            {"type": "text", "text": "After tool call."},
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    parsed1 = parse_anthropic_response(raw_interleaved)
    llm_resp1 = adapter._parse_litellm_response(parsed1, "anthropic/claude-sonnet-4-6")
    history = [
        {"role": "user", "content": "analyze"},
        {
            "role": "assistant",
            "content": llm_resp1.content,
            "provider_blocks": llm_resp1.provider_blocks,
            "tool_calls": [
                {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                for tc in llm_resp1.tool_calls
            ],
        },
        {"role": "tool", "tool_call_id": "toolu_mid", "content": '{"ok": true}'},
    ]
    openai_msgs = adapter._convert_messages(history)
    replayed = build_anthropic_payload(wire_model="claude-sonnet-4-6", messages=openai_msgs)
    assistant_blocks = replayed["messages"][1]["content"]
    assert [b["type"] for b in assistant_blocks] == ["thinking", "tool_use", "text"]
    assert assistant_blocks[1]["id"] == "toolu_mid"

    # 2. [tool_use, text] WITHOUT thinking also preserves exact order
    raw_no_think = {
        "id": "msg_order_2",
        "role": "assistant",
        "model": "claude-sonnet-4-6",
        "content": [
            {"type": "tool_use", "id": "toolu_first", "name": "lookup", "input": {"code": "000001"}},
            {"type": "text", "text": "Tail text"},
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 5, "output_tokens": 3},
    }
    parsed2 = parse_anthropic_response(raw_no_think)
    assert [b["type"] for b in (parsed2.choices[0].message.provider_blocks or [])] == ["tool_use", "text"]
    replayed2 = build_anthropic_payload(
        wire_model="claude-sonnet-4-6",
        messages=[
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "Tail text",
                "provider_blocks": parsed2.choices[0].message.provider_blocks,
                "tool_calls": [
                    {"id": "toolu_first", "type": "function", "function": {"name": "lookup", "arguments": '{"code":"000001"}'}}
                ],
            },
        ],
    )
    assert [b["type"] for b in replayed2["messages"][1]["content"]] == ["tool_use", "text"]

    # 3. P1-17: response_format json_schema translates to output_config; json_object raises typed error
    schema_payload = build_anthropic_payload(
        wire_model="claude-sonnet-4-6",
        messages=[{"role": "user", "content": "hi"}],
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "out",
                "schema": {"type": "object", "properties": {"score": {"type": "number"}}},
            },
        },
        tools=[{"type": "function", "function": {"name": "f", "description": "d", "parameters": {"type": "object"}}}],
        parallel_tool_calls=False,
    )
    assert schema_payload["output_config"]["format"]["type"] == "json_schema"
    assert schema_payload["output_config"]["format"]["schema"]["properties"]["score"]["type"] == "number"
    assert schema_payload["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}

    with pytest.raises(NativeBadRequestError, match="response_format"):
        build_anthropic_payload(
            wire_model="claude-sonnet-4-6",
            messages=[{"role": "user", "content": "hi"}],
            response_format={"type": "json_object"},
        )

    # 4. P2: Post-merge extra_body.temperature != 1.0 and thinking+forced-tool raise NativeBadRequestError
    with pytest.raises(NativeBadRequestError, match="temperature=1.0"):
        build_anthropic_payload(
            wire_model="claude-sonnet-4-6",
            messages=[{"role": "user", "content": "hi"}],
            reasoning_effort="low",
            extra_body={"temperature": 0.3},
        )
    with pytest.raises(NativeBadRequestError, match="forced tool_choice"):
        build_anthropic_payload(
            wire_model="claude-sonnet-4-6",
            messages=[{"role": "user", "content": "hi"}],
            reasoning_effort="low",
            tools=[{"type": "function", "function": {"name": "f", "description": "d", "parameters": {"type": "object"}}}],
            tool_choice="required",
        )

    # 5. P2: Anthropic stream stops immediately on message_stop
    anth_sse = (
        b'data: {"type":"message_start","message":{"id":"m1","model":"claude-sonnet-4-6","usage":{"input_tokens":1}}}\n\n'
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}\n\n'
        b'data: {"type":"message_stop"}\n\n'
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"TRAILING"}}\n\n'
    )
    assert "".join(c.choices[0].delta.content or "" for c in iter_anthropic_stream_chunks([anth_sse])) == "OK"


def test_p1_18_to_p1_21_gemini_parts_replay_schema_properties_finish_and_partial_args() -> None:
    """P1-18..P1-21 + P2: Gemini thought/sig parts order, properties.title/default, multi-cand EOF, partialArgs."""
    from src.agent.llm_adapter import LLMToolAdapter
    from src.config import Config
    from src.llm.gemini_transport import (
        _clean_gemini_schema,
        build_gemini_payload,
        parse_gemini_response,
        parse_gemini_usage,
    )
    from src.llm.native_types import NativeBadRequestError

    adapter = LLMToolAdapter(Config())

    # P1-18: thought: true + thoughtSignature + signature-only + [functionCall, signed_text] exact order
    raw_gem = {
        "responseId": "gem_order",
        "modelVersion": "gemini-2.5-pro",
        "candidates": [
            {
                "index": 0,
                "content": {
                    "role": "model",
                    "parts": [
                        {"text": "hidden thought", "thought": True, "thoughtSignature": "SIG_THOUGHT"},
                        {"thoughtSignature": "SIG_ONLY"},
                        {"functionCall": {"id": "fc_1", "name": "quote", "args": {"code": "600519"}}, "thoughtSignature": "SIG_FC"},
                        {"text": "Visible tail", "thoughtSignature": "SIG_TEXT"},
                    ],
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 20,
            "candidatesTokenCount": 10,
            "thoughtsTokenCount": 7,
            "toolUsePromptTokenCount": 5,
        },
    }
    parsed = parse_gemini_response(raw_gem)
    # P2: completion_tokens includes thoughtsTokenCount; total includes toolUsePromptTokenCount
    assert parsed.usage.completion_tokens == 17
    assert parsed.usage.total_tokens == 42

    llm_resp = adapter._parse_litellm_response(parsed, "gemini/gemini-2.5-pro")
    assert llm_resp.content == "Visible tail"
    history = [
        {"role": "user", "content": "check"},
        {
            "role": "assistant",
            "content": llm_resp.content,
            "provider_blocks": llm_resp.provider_blocks,
            "tool_calls": [
                {
                    "id": tc.id,
                    "name": tc.name,
                    "arguments": tc.arguments,
                    "thought_signature": tc.thought_signature,
                    "provider_specific_fields": tc.provider_specific_fields,
                }
                for tc in llm_resp.tool_calls
            ],
        },
        {"role": "tool", "tool_call_id": "fc_1", "name": "quote", "content": '{"p":1500}'},
    ]
    replayed = build_gemini_payload(
        wire_model="gemini-2.5-pro",
        messages=adapter._convert_messages(history),
        reasoning_effort="none",  # P2: Gemini 2.5 Pro must NOT emit thinkingBudget=0
    )
    assert "thinkingConfig" not in replayed.get("generationConfig", {})
    replayed_parts = replayed["contents"][1]["parts"]
    assert len(replayed_parts) == 4
    assert replayed_parts[0] == {"thought": True, "text": "hidden thought", "thoughtSignature": "SIG_THOUGHT"}
    assert replayed_parts[1] == {"thoughtSignature": "SIG_ONLY"}
    assert replayed_parts[2]["functionCall"]["id"] == "fc_1"
    assert replayed_parts[2]["thoughtSignature"] == "SIG_FC"
    assert replayed_parts[3] == {"text": "Visible tail", "thoughtSignature": "SIG_TEXT"}

    # P1-19: _clean_gemini_schema MUST preserve user properties named 'title', 'default', 'strict'
    schema = {
        "type": "object",
        "title": "OuterSchemaTitleToStrip",
        "additionalProperties": False,
        "properties": {
            "title": {"type": "string", "title": "InnerTitleToStrip"},
            "default": {"type": "string", "default": "fallback"},
            "strict": {"type": "boolean"},
        },
        "required": ["title", "default", "strict"],
    }
    cleaned = _clean_gemini_schema(schema)
    assert "title" not in cleaned
    assert "additionalProperties" not in cleaned
    assert set(cleaned["properties"].keys()) == {"title", "default", "strict"}
    assert "title" not in cleaned["properties"]["title"]
    assert "default" not in cleaned["properties"]["default"]
    assert cleaned["required"] == ["title", "default", "strict"]

    # P2: fileData with arbitrary HTTP URL raises NativeBadRequestError
    with pytest.raises(NativeBadRequestError):
        build_gemini_payload(
            wire_model="gemini-2.5-flash",
            messages=[{"role": "user", "content": [{"fileData": {"fileUri": "https://evil.example/img.png"}}]}],
        )

    # P2: MALFORMED_FUNCTION_CALL surfaces distinctly (not disguised as "stop")
    malformed_resp = parse_gemini_response(
        {"candidates": [{"index": 0, "content": {"parts": []}, "finishReason": "MALFORMED_FUNCTION_CALL"}]}
    )
    assert malformed_resp.choices[0].finish_reason == "malformed_function_call"

    # P1-20: No premature finish_reason="tool_calls" before provider finishReason; per-candidate EOF check
    stream_mid_tool = (
        b'data: {"candidates":[{"index":0,"content":{"parts":[{"functionCall":{"id":"fc1","name":"f","args":{"x":1}}}]}}]}\n\n'
        b'data: {"candidates":[{"index":0,"content":{"parts":[]},"finishReason":"STOP"}]}\n\n'
    )
    chunks_mid = list(iter_gemini_stream_chunks([stream_mid_tool]))
    assert chunks_mid[0].choices[0].finish_reason is None
    assert chunks_mid[-1].choices[0].finish_reason == "tool_calls"

    multi_cand_truncated = (
        b'data: {"candidates":[{"index":0,"content":{"parts":[{"text":"a"}]},"finishReason":"STOP"},{"index":1,"content":{"parts":[{"text":"b"}]}}]}\n\n'
    )
    with pytest.raises(NativeIncompleteStreamError):
        list(iter_gemini_stream_chunks([multi_cand_truncated]))

    # P1-21: Streamed partialArgs / willContinue assemble into ONE single complete tool call
    partial_sse = (
        b'data: {"candidates":[{"index":0,"content":{"parts":[{"functionCall":{"id":"fc_p1","name":"get_quote","partialArgs":[{"jsonPath":"$.code","stringValue":"600"}],"willContinue":true},"thoughtSignature":"SIG_P"}]}}]}\n\n'
        b'data: {"candidates":[{"index":0,"content":{"parts":[{"functionCall":{"partialArgs":[{"jsonPath":"$.code","stringValue":"519"},{"jsonPath":"$.days","numberValue":5}],"willContinue":false}}]},"finishReason":"STOP"}]}\n\n'
    )
    partial_chunks = list(iter_gemini_stream_chunks([partial_sse]))
    emitted_tcs = [
        tc
        for ch in partial_chunks
        for tc in (ch.choices[0].delta.tool_calls or [])
    ]
    assert len(emitted_tcs) == 1
    assert emitted_tcs[0].id == "fc_p1"
    assert emitted_tcs[0].function.name == "get_quote"
    assert json.loads(emitted_tcs[0].function.arguments) == {"code": "600519", "days": 5}
    assert emitted_tcs[0].thought_signature == "SIG_P"


def test_p2_sse_empty_data_preserved_and_buffer_caps_enforced() -> None:
    """P2: iter_sse_events preserves empty data: frames while bounding pathological line/event buffers."""
    from src.llm.sse import iter_sse_json_events

    events = list(iter_sse_events([b"data:\n\ndata: {\"ok\": 1}\n\n"]))
    assert len(events) == 2
    assert events[0].data == ""
    assert events[1].data == '{"ok": 1}'

    json_events = list(iter_sse_json_events([b"data:\n\ndata: {\"ok\": 1}\n\n"]))
    assert len(json_events) == 1
    assert json_events[0][1] == {"ok": 1}

    with pytest.raises(NativeAPIError) as exc_line:
        list(iter_sse_events([b"data: " + b"a" * 2048 + b"\n\n"], max_line_chars=1024))
    assert exc_line.value.error_code == "sse_frame_too_large"

    with pytest.raises(NativeAPIError) as exc_ev:
        list(iter_sse_events([b"data: " + b"a" * 700 + b"\ndata: " + b"b" * 700 + b"\n\n"], max_event_chars=1024))
    assert exc_ev.value.error_code == "sse_frame_too_large"


def test_round2_p0_4_p1_6a_p1_8_p1_9_p2_openai_precedence_filtering_and_interleaved_replay() -> None:
    """Round 2 P0-4, P1-6a, P1-8, P1-9, P2: Responses store precedence, _dsa_* filtering, mutual max_tokens, interleaved replay & stream ciphertext upgrade."""
    # P0-4: Deployment request_defaults store=True vs caller extra_body={"store": False} -> store=False + encrypted_content!
    resp_spec = DeploymentSpec(
        alias="openai/responses/gpt-5",
        wire_model="gpt-5",
        protocol="openai_responses",
        provider="openai",
        api_base="https://relay.example/v1",
        api_key="sk-1234",
        endpoint_url="https://relay.example/v1/responses",
        request_defaults={"store": True, "response_format": {"type": "json_object"}},
        extra_body={"parallel_tool_calls": True, "_dsa_leaked_dep": "nope"},
    )
    _u, _h, resp_body, _t = prepare_openai_request(
        resp_spec,
        [{"role": "user", "content": "hi"}],
        False,
        {
            "extra_body": {"store": False, "_dsa_leaked_caller": "nope"},
            "parallel_tool_calls": False,
            "_dsa_disable_response_format": True,
        },
    )
    assert resp_body["store"] is False
    assert "reasoning.encrypted_content" in resp_body.get("include", [])
    assert resp_body["parallel_tool_calls"] is False
    assert "text" not in resp_body
    assert not any(k.startswith("_dsa_") for k in resp_body)

    # Top-level caller store=False also beats caller extra_body={"store": True} in Chat Completions
    chat_top = build_chat_completions_payload(
        wire_model="gpt-4o",
        messages=[{"role": "user", "content": "hi"}],
        deployment_extra_body={"max_completion_tokens": 500, "_dsa_dep_flag": 1},
        deployment_request_defaults={"response_format": {"type": "json_object"}},
        extra_body={"store": True, "_dsa_caller_flag": 2},
        store=False,
        max_tokens=100,
        _dsa_disable_response_format=True,
    )
    assert chat_top["store"] is False
    assert chat_top["max_tokens"] == 100
    assert "max_completion_tokens" not in chat_top
    assert "response_format" not in chat_top
    assert not any(k.startswith("_dsa_") for k in chat_top)

    # P1-8: gpt-5 with deployment extra_body.max_completion_tokens + caller max_tokens sends ONLY max_completion_tokens
    chat_gpt5 = build_chat_completions_payload(
        wire_model="gpt-5",
        messages=[{"role": "user", "content": "hi"}],
        deployment_extra_body={"max_completion_tokens": 500},
        max_tokens=100,
    )
    assert chat_gpt5["max_completion_tokens"] == 100
    assert "max_tokens" not in chat_gpt5

    # P1-9 Responses: interleaved [reasoning_1, function_call_1, reasoning_2, function_call_2] round-trips in exact order
    raw_interleaved = {
        "id": "resp_interleaved",
        "model": "gpt-5",
        "status": "completed",
        "output": [
            {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "r1"}], "encrypted_content": "ENC_1"},
            {"type": "function_call", "call_id": "call_1", "name": "f1", "arguments": '{"a":1}'},
            {"type": "reasoning", "id": "rs_2", "summary": [{"type": "summary_text", "text": "r2"}], "encrypted_content": "ENC_2"},
            {"type": "function_call", "call_id": "call_2", "name": "f2", "arguments": '{"b":2}'},
        ],
    }
    parsed = parse_responses_api_response(raw_interleaved)
    replayed = build_responses_api_payload(
        wire_model="gpt-5",
        messages=[
            {"role": "user", "content": "go"},
            {
                "role": "assistant",
                "content": parsed.choices[0].message.content or "",
                "provider_blocks": parsed.choices[0].message.provider_blocks,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                    }
                    for tc in (parsed.choices[0].message.tool_calls or [])
                ],
            },
        ],
    )
    # input[0] is user message; input[1..4] must preserve exact interleaved order!
    wire_items = replayed["input"][1:]
    assert [(it.get("type"), it.get("id") or it.get("call_id")) for it in wire_items] == [
        ("reasoning", "rs_1"),
        ("function_call", "call_1"),
        ("reasoning", "rs_2"),
        ("function_call", "call_2"),
    ]
    assert wire_items[0]["encrypted_content"] == "ENC_1"
    assert wire_items[2]["encrypted_content"] == "ENC_2"

    # P1-9 Responses SSE: output_item.done without ciphertext upgraded by response.completed ciphertext for same ID!
    sse_upgrade = (
        b'data: {"type":"response.output_item.done","output_index":0,"item":{"type":"reasoning","id":"rs_up","summary":[{"type":"summary_text","text":"s1"}]}}\n\n'
        b'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
        b'data: {"type":"response.completed","response":{"id":"r_up","model":"gpt-5","status":"completed","output":[{"type":"reasoning","id":"rs_up","summary":[{"type":"summary_text","text":"s1"}],"encrypted_content":"ENC_UPGRADED"}]}}\n\n'
    )
    up_chunks = list(iter_openai_stream_chunks(resp_spec, [sse_upgrade]))
    up_blocks = [b for ch in up_chunks for b in (ch.choices[0].delta.provider_blocks or [])]
    assert any(b.get("id") == "rs_up" and b.get("encrypted_content") == "ENC_UPGRADED" for b in up_blocks)


def test_round2_p1_9_p1_10_p2_anthropic_sse_block_order_output_config_merge_and_guards() -> None:
    """Round 2 P1-9, P1-10, P2: Anthropic SSE block order, output_config deep merge, _dsa_disable_response_format, top_p & parallel_tool_calls guards."""
    # P1-9 Anthropic SSE: [thinking, tool_use, text] emit completed provider_blocks in wire order
    sse_anth = (
        b'data: {"type":"message_start","message":{"id":"m_ord","model":"claude-sonnet-4-6","usage":{"input_tokens":5}}}\n\n'
        b'data: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}\n\n'
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"plan"}}\n\n'
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"sig_1"}}\n\n'
        b'data: {"type":"content_block_stop","index":0}\n\n'
        b'data: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"toolu_1","name":"quote","input":{}}}\n\n'
        b'data: {"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\\"code\\":\\"600519\\"}"}}\n\n'
        b'data: {"type":"content_block_stop","index":1}\n\n'
        b'data: {"type":"content_block_start","index":2,"content_block":{"type":"text","text":""}}\n\n'
        b'data: {"type":"content_block_delta","index":2,"delta":{"type":"text_delta","text":"done"}}\n\n'
        b'data: {"type":"content_block_stop","index":2}\n\n'
        b'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":4}}\n\n'
        b'data: {"type":"message_stop"}\n\n'
    )
    anth_chunks = list(iter_anthropic_stream_chunks([sse_anth]))
    emitted_blocks = [b for ch in anth_chunks for b in (ch.choices[0].delta.provider_blocks or [])]
    assert [b["type"] for b in emitted_blocks] == ["thinking", "tool_use", "text"]
    assert emitted_blocks[0]["signature"] == "sig_1"
    assert emitted_blocks[1]["input"] == {"code": "600519"}
    assert emitted_blocks[2]["text"] == "done"

    # P1-10: output_config deep merge preserves existing {"effort": "low"} alongside json_schema format
    merged_oc_body = build_anthropic_payload(
        wire_model="claude-sonnet-4-6",
        messages=[{"role": "user", "content": "hi"}],
        extra_body={"output_config": {"effort": "low"}, "tool_choice": {"type": "auto"}},
        response_format={
            "type": "json_schema",
            "json_schema": {"name": "s", "schema": {"type": "object", "properties": {"x": {"type": "integer"}}}},
        },
        tools=[{"type": "function", "function": {"name": "f", "description": "d", "parameters": {"type": "object"}}}],
        parallel_tool_calls=False,
    )
    assert merged_oc_body["output_config"]["effort"] == "low"
    assert merged_oc_body["output_config"]["format"]["type"] == "json_schema"
    # P2: caller parallel_tool_calls=False survives extra_body.tool_choice override
    assert merged_oc_body["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}

    # P1-10: _dsa_disable_response_format suppresses response_format
    suppressed_anth = build_anthropic_payload(
        wire_model="claude-sonnet-4-6",
        messages=[{"role": "user", "content": "hi"}],
        response_format={"type": "json_object"},
        _dsa_disable_response_format=True,
    )
    assert "output_config" not in suppressed_anth

    # P2: post-merge top_p outside [0.95, 1.0] under extended thinking raises NativeBadRequestError
    with pytest.raises(NativeBadRequestError, match="top_p"):
        build_anthropic_payload(
            wire_model="claude-sonnet-4-6",
            messages=[{"role": "user", "content": "hi"}],
            reasoning_effort="low",
            extra_body={"top_p": 0.5},
        )


def test_round2_p1_9_p1_11_p2_gemini_sse_order_quoted_jsonpath_sparse_array_and_finish_reason() -> None:
    """Round 2 P1-9, P1-11a/b, P2: Gemini SSE ordered parts, quoted/sparse/malformed JSONPath, leaf willContinue, FINISH_REASON_UNSPECIFIED, tightened fileUri."""
    # P1-9 Gemini SSE: unsigned functionCall precedes signed text -> ordered provider_blocks emitted for BOTH!
    sse_order = (
        b'data: {"candidates":[{"index":0,"content":{"parts":[{"functionCall":{"id":"fc_u","name":"lookup","args":{"c":"1"}}}]}}]}\n\n'
        b'data: {"candidates":[{"index":0,"content":{"parts":[{"text":"tail","thoughtSignature":"SIG_T"}]},"finishReason":"STOP"}]}\n\n'
    )
    ord_chunks = list(iter_gemini_stream_chunks([sse_order]))
    ord_blocks = [b for ch in ord_chunks for b in (ch.choices[0].delta.provider_blocks or [])]
    assert len(ord_blocks) == 2
    assert ord_blocks[0]["functionCall"]["id"] == "fc_u"
    assert ord_blocks[1] == {"text": "tail", "thoughtSignature": "SIG_T"}

    # P1-11a: Quoted bracket key $['target.symbol'] + sparse array out-of-order $.rows[1].code then $.rows[0].code
    sse_jsonpath = (
        b'data: {"candidates":[{"index":0,"content":{"parts":[{"functionCall":{"id":"fc_jp","name":"scan","partialArgs":[{"jsonPath":"$[\'target.symbol\']","stringValue":"600519"},{"jsonPath":"$.rows[1].code","stringValue":"000002"}],"willContinue":true}}]}}]}\n\n'
        b'data: {"candidates":[{"index":0,"content":{"parts":[{"functionCall":{"partialArgs":[{"jsonPath":"$.rows[0].code","stringValue":"000001"}],"willContinue":false}}]},"finishReason":"STOP"}]}\n\n'
    )
    jp_chunks = list(iter_gemini_stream_chunks([sse_jsonpath]))
    jp_tcs = [tc for ch in jp_chunks for tc in (ch.choices[0].delta.tool_calls or [])]
    assert len(jp_tcs) == 1
    assert json.loads(jp_tcs[0].function.arguments) == {
        "target.symbol": "600519",
        "rows": [{"code": "000001"}, {"code": "000002"}],
    }

    # P1-11a: Malformed JSONPath & huge array index (>1024) raise NativeBadRequestError
    for bad_path in ("$..wild", "$.rows[abc]", "$.rows[2048].code", "no_dollar"):
        bad_sse = (
            f'data: {{"candidates":[{{"index":0,"content":{{"parts":[{{"functionCall":{{"id":"fc_b","name":"f","partialArgs":[{{"jsonPath":"{bad_path}","stringValue":"x"}}],"willContinue":false}}}}]}},"finishReason":"STOP"}}]}}\n\n'
        ).encode("utf-8")
        with pytest.raises(NativeBadRequestError):
            list(iter_gemini_stream_chunks([bad_sse]))

    # P1-11a: Unfinished leaf-level willContinue: true at EOF raises NativeIncompleteStreamError
    unfinished_leaf_sse = (
        b'data: {"candidates":[{"index":0,"content":{"parts":[{"functionCall":{"id":"fc_lf","name":"f","partialArgs":[{"jsonPath":"$.code","stringValue":"600","willContinue":true}],"willContinue":false}}]},"finishReason":"STOP"}]}\n\n'
    )
    with pytest.raises(NativeIncompleteStreamError):
        list(iter_gemini_stream_chunks([unfinished_leaf_sse]))

    # P1-11b: FINISH_REASON_UNSPECIFIED and whitespace finishReason are non-terminal -> raise NativeIncompleteStreamError on EOF
    for non_term in ("FINISH_REASON_UNSPECIFIED", "   ", ""):
        non_term_sse = (
            f'data: {{"candidates":[{{"index":0,"content":{{"parts":[{{"text":"hi"}}]}},"finishReason":"{non_term}"}}]}}\n\n'
        ).encode("utf-8")
        with pytest.raises(NativeIncompleteStreamError):
            list(iter_gemini_stream_chunks([non_term_sse]))

    # P2: Tightened _is_gemini_file_uri validation
    for bad_uri in (
        "http://generativelanguage.googleapis.com/v1beta/files/abc",
        "https://generativelanguage.googleapis.com/other/abc",
        "gs://bucket-only",
        "gs://bucket-only/",
    ):
        with pytest.raises(NativeBadRequestError):
            build_gemini_payload(
                wire_model="gemini-2.5-flash",
                messages=[{"role": "user", "content": [{"fileData": {"fileUri": bad_uri}}]}],
            )
    for good_uri in (
        "https://generativelanguage.googleapis.com/v1beta/files/abc123",
        "gs://my-bucket/folder/image.png",
    ):
        ok_payload = build_gemini_payload(
            wire_model="gemini-2.5-flash",
            messages=[{"role": "user", "content": [{"fileData": {"fileUri": good_uri}}]}],
        )
        assert ok_payload["contents"][0]["parts"][0]["fileData"]["fileUri"] == good_uri


def test_round3_f7_f8_responses_sse_dedup_gemini_leading_text_and_jsonpath_escapes() -> None:
    """Round 3 F7 & F8: Responses SSE deduplicates upgraded reasoning IDs & preserves store=True reasoning; Gemini SSE preserves leading unsigned text in provider_blocks; JSONPath decodes escapes and rejects malformed ones."""
    # 1. F7 Responses SSE: output_item.done has r1 without ciphertext, r2 with ciphertext,
    # then response.completed has [r1(ENC_1), r2(ENC_2)] -> MUST emit [r1(ENC_1), r2(ENC_2)] once with ZERO duplicates!
    resp_spec = DeploymentSpec(alias="m", wire_model="gpt-5", protocol="openai_responses", provider="openai")
    sse_dedup = (
        b'data: {"type":"response.output_item.done","output_index":0,"item":{"type":"reasoning","id":"r1","summary":[{"type":"summary_text","text":"s1"}]}}\n\n'
        b'data: {"type":"response.output_item.done","output_index":1,"item":{"type":"reasoning","id":"r2","summary":[{"type":"summary_text","text":"s2"}],"encrypted_content":"ENC_2"}}\n\n'
        b'data: {"type":"response.output_text.delta","delta":"done"}\n\n'
        b'data: {"type":"response.completed","response":{"id":"resp_dedup","model":"gpt-5","status":"completed","output":[{"type":"reasoning","id":"r1","summary":[{"type":"summary_text","text":"s1"}],"encrypted_content":"ENC_1"},{"type":"reasoning","id":"r2","summary":[{"type":"summary_text","text":"s2"}],"encrypted_content":"ENC_2"}]}}\n\n'
    )
    dedup_chunks = list(iter_openai_stream_chunks(resp_spec, [sse_dedup]))
    dedup_blocks = [b for ch in dedup_chunks for b in (ch.choices[0].delta.provider_blocks or [])]
    assert [(b["id"], b.get("encrypted_content")) for b in dedup_blocks] == [("r1", "ENC_1"), ("r2", "ENC_2")]

    # F7 micro-fix: If response.completed omits encrypted_content that was already present on deferred r2, preserve prior ciphertext!
    sse_keep_prior = (
        b'data: {"type":"response.output_item.done","output_index":0,"item":{"type":"reasoning","id":"r1","summary":[{"type":"summary_text","text":"s1"}]}}\n\n'
        b'data: {"type":"response.output_item.done","output_index":1,"item":{"type":"reasoning","id":"r2","summary":[{"type":"summary_text","text":"s2"}],"encrypted_content":"ENC_2_PRIOR"}}\n\n'
        b'data: {"type":"response.completed","response":{"id":"resp_kp","model":"gpt-5","status":"completed","output":[{"type":"reasoning","id":"r1","summary":[{"type":"summary_text","text":"s1"}],"encrypted_content":"ENC_1"},{"type":"reasoning","id":"r2","summary":[{"type":"summary_text","text":"s2"}]}]}}\n\n'
    )
    kp_chunks = list(iter_openai_stream_chunks(resp_spec, [sse_keep_prior]))
    kp_blocks = [b for ch in kp_chunks for b in (ch.choices[0].delta.provider_blocks or [])]
    assert [(b["id"], b.get("encrypted_content")) for b in kp_blocks] == [("r1", "ENC_1"), ("r2", "ENC_2_PRIOR")]

    # F7 Responses store=True non-stream preserves reasoning items even without encrypted_content
    parsed_store_true = parse_responses_api_response(
        {
            "id": "resp_st",
            "model": "gpt-5",
            "status": "completed",
            "output": [
                {"type": "reasoning", "id": "rs_st1", "summary": [{"type": "summary_text", "text": "think"}]},
                {"type": "function_call", "call_id": "call_st1", "name": "f", "arguments": "{}"},
            ],
        }
    )
    assert parsed_store_true.choices[0].message.provider_blocks is not None
    assert [b["type"] for b in parsed_store_true.choices[0].message.provider_blocks] == ["reasoning", "function_call"]

    # 2. F7 Gemini SSE: leading unsigned "lead" text in frame 1 + tool_call & signed "tail" in frame 2
    # MUST preserve "lead" in ordered provider_blocks so turn-2 replay does not drop it!
    sse_gem_lead = (
        b'data: {"candidates":[{"index":0,"content":{"parts":[{"text":"lead"}]}}]}\n\n'
        b'data: {"candidates":[{"index":0,"content":{"parts":[{"functionCall":{"id":"fc_l","name":"lookup","args":{"c":"1"}}},{"text":"tail","thoughtSignature":"SIG_TAIL"}]},"finishReason":"STOP"}]}\n\n'
    )
    lead_chunks = list(iter_gemini_stream_chunks([sse_gem_lead]))
    assert lead_chunks[0].choices[0].delta.content == "lead"
    assert lead_chunks[0].choices[0].delta.provider_blocks is None
    all_gem_blocks = [b for ch in lead_chunks for b in (ch.choices[0].delta.provider_blocks or [])]
    assert len(all_gem_blocks) == 3
    assert all_gem_blocks[0] == {"text": "lead"}
    assert all_gem_blocks[1]["functionCall"]["id"] == "fc_l"
    assert all_gem_blocks[2] == {"text": "tail", "thoughtSignature": "SIG_TAIL"}

    replayed_gem = build_gemini_payload(
        wire_model="gemini-2.5-pro",
        messages=[
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "leadtail", "provider_blocks": all_gem_blocks},
        ],
    )
    assert replayed_gem["contents"][1]["parts"][0] == {"text": "lead"}
    assert replayed_gem["contents"][1]["parts"][1]["functionCall"]["id"] == "fc_l"
    assert replayed_gem["contents"][1]["parts"][2] == {"text": "tail", "thoughtSignature": "SIG_TAIL"}

    # 3. F8 Gemini JSONPath escape decoding (\u002e, surrogate pairs, standard escapes) & malformed escape rejection
    sse_escapes = (
        b'data: {"candidates":[{"index":0,"content":{"parts":[{"functionCall":{"id":"fc_esc","name":"scan","partialArgs":[{"jsonPath":"$[\'target\\\\u002esymbol\']","stringValue":"600519"},{"jsonPath":"$[\\"line\\\\nbreak\\"]","stringValue":"ok"},{"jsonPath":"$[\'\\\\uD83D\\\\uDE00\']","stringValue":"smile"}],"willContinue":false}}]},"finishReason":"STOP"}]}\n\n'
    )
    esc_chunks = list(iter_gemini_stream_chunks([sse_escapes]))
    esc_tcs = [tc for ch in esc_chunks for tc in (ch.choices[0].delta.tool_calls or [])]
    assert json.loads(esc_tcs[0].function.arguments) == {
        "target.symbol": "600519",
        "line\nbreak": "ok",
        "😀": "smile",
    }

    for bad_esc_path in (r"$['bad\q']", r"$['\u123']", r"$['\uD800']", r"$['\uDC00']"):
        bad_payload = json.dumps(
            {
                "candidates": [
                    {
                        "index": 0,
                        "content": {
                            "parts": [
                                {
                                    "functionCall": {
                                        "id": "fc_be",
                                        "name": "f",
                                        "partialArgs": [{"jsonPath": bad_esc_path, "stringValue": "x"}],
                                        "willContinue": False,
                                    }
                                }
                            ]
                        },
                        "finishReason": "STOP",
                    }
                ]
            }
        )
        with pytest.raises(NativeBadRequestError):
            list(iter_gemini_stream_chunks([f"data: {bad_payload}\n\n".encode("utf-8")]))

    # F8 micro-fix: Literal lone surrogate already decoded by JSON parser is also rejected!
    from src.llm.gemini_transport import _parse_json_path_tokens

    with pytest.raises(NativeBadRequestError):
        _parse_json_path_tokens("$['\ud800']")


@pytest.mark.parametrize(
    "model",
    [
        "claude-sonnet-5-5",
        "claude-opus-5-5",
        "claude-haiku-5-5",
        "claude-fable-5-2",
        "claude-mythos-5-2",
        "claude-sonnet-5-5-20260928",
        "claude-fable-5-2@20261109",
    ],
)
def test_claude_55_omits_sampling_and_uses_adaptive_thinking(model: str) -> None:
    payload = build_anthropic_payload(
        wire_model=model,
        messages=[{"role": "user", "content": "Summarize this report"}],
        temperature=0.7,
        top_p=0.95,
        reasoning_effort="low",
        deployment_extra_body={"top_k": 40},
        max_tokens=2048,
    )

    assert not {"temperature", "top_p", "top_k"} & payload.keys()
    assert payload["thinking"] == {"type": "adaptive"}
    assert payload["output_config"] == {"effort": "low"}
    assert payload["max_tokens"] == 2048


@pytest.mark.parametrize(
    ("model", "effort", "expected_thinking"),
    [
        ("claude-sonnet-5", "low", {"type": "disabled"}),
        ("claude-sonnet-5-20260501", "high", {"type": "disabled"}),
        ("claude-sonnet-5", "max", {"type": "adaptive"}),
        ("claude-opus-5", "low", {"type": "disabled"}),
        ("claude-opus-5", "high", {"type": "disabled"}),
        ("claude-opus-5", "xhigh", {"type": "adaptive"}),
        ("claude-haiku-5-5", "low", {"type": "disabled"}),
        ("claude-haiku-5-5", "max", {"type": "adaptive"}),
        ("claude-sonnet-5-5", "high", {"type": "between_tools"}),
        ("claude-sonnet-5-5", "xhigh", {"type": "adaptive"}),
        ("claude-opus-5-5", "low", None),
        ("claude-fable-5-2", "high", None),
        ("claude-fable-5-2-20261109", "max", None),
    ],
)
def test_claude_5_plus_normalizes_disabled_thinking_per_tier_and_effort(
    model: str,
    effort: str,
    expected_thinking: dict | None,
) -> None:
    payload = build_anthropic_payload(
        wire_model=model,
        messages=[{"role": "user", "content": "Analyze 600519"}],
        reasoning_effort=effort,
        deployment_extra_body={"thinking": {"type": "disabled"}},
    )
    assert payload.get("thinking") == expected_thinking
    assert payload["output_config"] == {"effort": effort}


def test_claude_5_extra_output_config_max_overrides_disabled_thinking_precedence() -> None:
    payload = build_anthropic_payload(
        wire_model="claude-sonnet-5-5",
        messages=[{"role": "user", "content": "Analyze 600519"}],
        reasoning_effort="low",
        extra_body={"output_config": {"effort": "max"}, "thinking": {"type": "disabled"}},
    )
    assert payload["output_config"] == {"effort": "max"}
    assert payload["thinking"] == {"type": "adaptive"}


def test_claude_5_plus_converts_legacy_enabled_budget_to_adaptive() -> None:
    payload = build_anthropic_payload(
        wire_model="claude-fable-5-2",
        messages=[{"role": "user", "content": "Deep analysis"}],
        max_tokens=2048,
        deployment_extra_body={"thinking": {"type": "enabled", "budget_tokens": 4096}},
        reasoning_effort="xhigh",
    )
    assert payload["thinking"] == {"type": "adaptive"}
    assert payload["output_config"] == {"effort": "xhigh"}
    assert payload["max_tokens"] == 2048


@pytest.mark.parametrize("wire_model", ["MiniMax-M4", "MiniMax-M4-Highspeed"])
@pytest.mark.parametrize("effort", [None, "low", "medium", "high", "xhigh", "max"])
def test_minimax_m4_messages_uses_native_effort_and_omits_sampling_params(
    wire_model: str,
    effort: str | None,
) -> None:
    payload = build_anthropic_payload(
        wire_model=wire_model,
        messages=[{"role": "user", "content": "17 + 26?"}],
        reasoning_effort=effort,
        max_tokens=2048,
        temperature=0.7,
        top_p=0.9,
        extra_body={"temperature": 0.5, "top_p": 0.8},
    )
    assert payload.get("output_config") == ({"effort": effort} if effort else None)
    assert "thinking" not in payload
    assert "reasoning_effort" not in payload
    assert payload["max_tokens"] == 2048
    assert "temperature" not in payload
    assert "top_p" not in payload


@pytest.mark.parametrize("wire_model", ["MiniMax-M4", "MiniMax-M4-Highspeed"])
@pytest.mark.parametrize(
    "options",
    [
        {"thinking": {"type": "disabled"}},
        {"extra_body": {"thinking": {"type": "disabled"}}},
        {"deployment_extra_body": {"thinking": {"type": "disabled"}}},
        {"deployment_extra_body": {"thinking": {"type": "enabled", "budget_tokens": 2048}}},
    ],
)
def test_minimax_m4_messages_respects_always_on_thinking(wire_model: str, options: dict) -> None:
    payload = build_anthropic_payload(
        wire_model=wire_model,
        messages=[{"role": "user", "content": "17 + 26?"}],
        reasoning_effort="none",
        temperature=0.7,
        top_p=0.9,
        **options,
    )
    assert payload["thinking"] == {"type": "adaptive"}
    assert payload["output_config"] == {"effort": "low"}
    assert "temperature" not in payload
    assert "top_p" not in payload


@pytest.mark.parametrize("wire_model", ["MiniMax-M4", "MiniMax-M4-Highspeed"])
def test_minimax_m4_chat_and_responses_normalize_legacy_m3_disabled_reasoning(wire_model: str) -> None:
    """Reusing a legacy MiniMax M3 deployment on M4/M4-Highspeed omits sampling params and normalizes disabled thinking."""
    chat_entry = resolve_deployment(
        {
            "model_name": "minimax-m4-chat",
            "litellm_params": {
                "model": f"openai/{wire_model}",
                "api_base": "https://api.minimax.io/v1",
                "api_key": "test-only",
                "temperature": 0.7,
                "top_p": 0.9,
                "reasoning_effort": "none",
                "extra_body": {"thinking": {"type": "disabled"}, "temperature": 0.4, "top_p": 0.8},
            },
        }
    )
    _, _, chat_payload, _ = prepare_openai_request(
        chat_entry,
        messages=[
            {"role": "user", "content": "Analyze 600519"},
            {
                "role": "assistant",
                "content": None,
                "reasoning_content": "step-1",
                "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "quote", "arguments": "{}"}}
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "1500"},
        ],
        stream=False,
        kwargs={"temperature": 0.7, "top_p": 0.9},
    )
    assert chat_payload["thinking"] == {"type": "adaptive"}
    assert chat_payload["reasoning_effort"] == "low"
    assert chat_payload["messages"][1]["reasoning_content"] == "step-1"
    assert "temperature" not in chat_payload
    assert "top_p" not in chat_payload

    # Adaptive thinking does not inject synthetic empty reasoning_content into migrated turns.
    migrated_chat = build_chat_completions_payload(
        wire_model=wire_model,
        messages=[
            {"role": "user", "content": "Analyze 600519"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "quote", "arguments": "{}"}}
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "1500"},
        ],
        temperature=0.7,
        top_p=0.9,
        deployment_extra_body={"thinking": {"type": "disabled"}, "temperature": 0.3, "top_p": 0.85},
    )
    assert migrated_chat["thinking"] == {"type": "adaptive"}
    assert "reasoning_content" not in migrated_chat["messages"][1]
    assert "temperature" not in migrated_chat
    assert "top_p" not in migrated_chat

    resp_entry = resolve_deployment(
        {
            "model_name": "minimax-m4-resp",
            "model_info": {"dsa_api_surface": "responses"},
            "litellm_params": {
                "model": f"openai/{wire_model}",
                "api_base": "https://api.minimax.io/v1",
                "api_key": "test-only",
                "temperature": 0.7,
                "top_p": 0.9,
                "reasoning_effort": "none",
                "extra_body": {"thinking": {"type": "disabled"}, "temperature": 0.4, "top_p": 0.8},
            },
        }
    )
    _, _, resp_payload, _ = prepare_openai_request(
        resp_entry,
        messages=[{"role": "user", "content": "Analyze 600519"}],
        stream=False,
        kwargs={"temperature": 0.7, "top_p": 0.9},
    )
    assert resp_payload["reasoning"] == {"effort": "low"}
    assert "thinking" not in resp_payload
    assert "include" not in resp_payload
    assert "temperature" not in resp_payload
    assert "top_p" not in resp_payload

    resp_extra_none = build_responses_api_payload(
        wire_model=wire_model,
        messages=[{"role": "user", "content": "Analyze 600519"}],
        temperature=0.7,
        top_p=0.9,
        extra_body={"reasoning": {"effort": "none"}, "temperature": 0.5, "top_p": 0.85},
    )
    assert resp_extra_none["reasoning"] == {"effort": "low"}
    assert "include" not in resp_extra_none
    assert "temperature" not in resp_extra_none
    assert "top_p" not in resp_extra_none


def test_minimax_m3_preserves_sampling_params_across_native_protocols() -> None:
    chat = build_chat_completions_payload(
        wire_model="MiniMax-M3",
        messages=[{"role": "user", "content": "hi"}],
        temperature=0.7,
        top_p=0.9,
    )
    assert chat["temperature"] == 0.7
    assert chat["top_p"] == 0.9

    resp = build_responses_api_payload(
        wire_model="MiniMax-M3",
        messages=[{"role": "user", "content": "hi"}],
        temperature=0.7,
        top_p=0.9,
    )
    assert resp["temperature"] == 0.7
    assert resp["top_p"] == 0.9

    anth = build_anthropic_payload(
        wire_model="MiniMax-M3",
        messages=[{"role": "user", "content": "hi"}],
        temperature=0.7,
        top_p=0.9,
    )
    assert anth["temperature"] == 0.7
    assert anth["top_p"] == 0.9


@pytest.mark.parametrize("stream", [False, True])
def test_minimax_m4_responses_parses_documented_reasoning_text_and_omits_undocumented_replay_fields(
    stream: bool,
) -> None:
    """MiniMax Create Response output reasoning_text is surfaced while stateless replay omits OpenAI-only fields."""
    # Exact OutputItem shape from MiniMax Create Response OpenAPI spec (no encrypted_content, empty summary).
    reasoning = {
        "id": "07229fa44f3853da55eef9fb8bd29297_rs",
        "type": "reasoning",
        "status": "completed",
        "summary": [],
        "content": [{"type": "reasoning_text", "text": "Need to look up current quote for 600519."}],
    }
    fc = {
        "id": "07229fa44f3853da55eef9fb8bd29297_fc_0",
        "type": "function_call",
        "status": "completed",
        "call_id": "call_function_1",
        "name": "get_quote",
        "arguments": '{"code":"600519"}',
    }
    model = "MiniMax-M4"
    returned = {"id": "07229fa44f3853da55eef9fb8bd29297", "model": model, "status": "completed", "output": [reasoning, fc]}
    entry = resolve_deployment(
        model,
        wire_protocol="openai_responses",
        api_base="https://api.minimax.io/v1",
        api_key="test-only",
    )
    if stream:
        events = [
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {"id": reasoning["id"], "type": "reasoning", "status": "in_progress", "summary": [], "content": []},
            },
            {
                "type": "response.reasoning_text.delta",
                "output_index": 0,
                "content_index": 0,
                "item_id": reasoning["id"],
                "delta": "Need to look up ",
            },
            {
                "type": "response.reasoning_text.delta",
                "output_index": 0,
                "content_index": 0,
                "item_id": reasoning["id"],
                "delta": "current quote for 600519.",
            },
            {"type": "response.output_item.done", "output_index": 0, "item": reasoning},
            {"type": "response.output_item.done", "output_index": 1, "item": fc},
            {"type": "response.completed", "response": returned},
        ]
        chunks = list(iter_openai_stream_chunks(entry, [f"data: {json.dumps(e)}\n\n".encode() for e in events]))
        reasoning_text = "".join(
            chunk.choices[0].delta.reasoning_content or ""
            for chunk in chunks
        )
        blocks = [block for chunk in chunks for block in (chunk.choices[0].delta.provider_blocks or [])]
        assert reasoning_text == "Need to look up current quote for 600519."
        assert blocks == []
    else:
        reply = parse_responses_api_response(
            returned,
            default_model=model,
            endpoint_url="https://api.minimax.io/v1/responses",
        )
        assert reply.choices[0].message.reasoning_content == "Need to look up current quote for 600519."
        assert reply.choices[0].message.provider_blocks is None
        assert reply.choices[0].message.tool_calls is not None
        assert reply.choices[0].message.tool_calls[0].id == "call_function_1"

    # Even if an incoming assistant turn carries a raw reasoning item with OpenAI-only or output-only
    # fields (id/encrypted_content/status/content) and empty summary, MiniMax Responses omits both the
    # empty reasoning item and OpenAI-only include=["reasoning.encrypted_content"].
    _, _, next_payload, _ = prepare_openai_request(
        entry,
        messages=[
            {"role": "user", "content": "Check 600519"},
            {
                "role": "assistant",
                "provider_blocks": [
                    {**reasoning, "encrypted_content": "should-not-be-sent"},
                    {"type": "function_call", "call_id": "call_function_1", "name": "get_quote", "arguments": '{"code":"600519"}'},
                ],
                "tool_calls": [
                    {"id": "call_function_1", "type": "function", "function": {"name": "get_quote", "arguments": '{"code":"600519"}'}}
                ],
            },
            {"role": "tool", "tool_call_id": "call_function_1", "content": "1500"},
        ],
        stream=False,
        kwargs={},
    )
    assert "include" not in next_payload
    assert [item.get("role") or item.get("type") for item in next_payload["input"]] == [
        "user",
        "function_call",
        "function_call_output",
    ]
    assert all(item.get("type") != "reasoning" for item in next_payload["input"])
    assert next_payload["input"][1]["call_id"] == next_payload["input"][2]["call_id"] == "call_function_1"


@pytest.mark.parametrize("stream", [False, True])
def test_minimax_m4_responses_replays_documented_summary_only_and_preserves_interleaved_order(
    stream: bool,
) -> None:
    """When MiniMax returns non-empty summary_text items, replay sends only schema-documented type+summary."""
    r1 = {
        "id": "07229fa4_rs_1",
        "type": "reasoning",
        "status": "completed",
        "summary": [{"type": "summary_text", "text": "step 1"}],
        "content": [{"type": "reasoning_text", "text": "step 1 detail"}],
    }
    fc1 = {"type": "function_call", "call_id": "call_1", "name": "get_quote", "arguments": '{"code":"600519"}'}
    r2 = {
        "id": "07229fa4_rs_2",
        "type": "reasoning",
        "status": "completed",
        "summary": [{"type": "summary_text", "text": "step 2"}],
        "content": [{"type": "reasoning_text", "text": "step 2 detail"}],
    }
    fc2 = {"type": "function_call", "call_id": "call_2", "name": "get_news", "arguments": '{"code":"600519"}'}
    returned = {"id": "resp_interleaved", "model": "MiniMax-M4", "status": "completed", "output": [r1, fc1, r2, fc2]}
    entry = resolve_deployment(
        "MiniMax-M4",
        wire_protocol="openai_responses",
        api_base="https://api.minimax.io/v1",
        api_key="test-only",
    )
    if stream:
        events = [
            {"type": "response.output_item.done", "output_index": 0, "item": r1},
            {"type": "response.output_item.done", "output_index": 1, "item": fc1},
            {"type": "response.output_item.done", "output_index": 2, "item": r2},
            {"type": "response.output_item.done", "output_index": 3, "item": fc2},
            {"type": "response.completed", "response": returned},
        ]
        chunks = list(iter_openai_stream_chunks(entry, [f"data: {json.dumps(e)}\n\n".encode() for e in events]))
        blocks = [block for chunk in chunks for block in (chunk.choices[0].delta.provider_blocks or [])]
        assert blocks == [
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "step 1"}]},
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "step 2"}]},
        ]
        replayed_payload = build_responses_api_payload(
            wire_model="MiniMax-M4",
            endpoint_url="https://api.minimax.io/v1/responses",
            messages=[
                {
                    "role": "assistant",
                    "content": blocks,
                    "tool_calls": [
                        {"id": "call_1", "type": "function", "function": {"name": "get_quote", "arguments": '{"code":"600519"}'}},
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "ok1"},
            ],
        )
        assert "include" not in replayed_payload
        assert replayed_payload["input"][0] == {"type": "reasoning", "summary": [{"type": "summary_text", "text": "step 1"}]}
        assert replayed_payload["input"][1] == {"type": "reasoning", "summary": [{"type": "summary_text", "text": "step 2"}]}
    else:
        reply = parse_responses_api_response(
            returned,
            default_model="MiniMax-M4",
            endpoint_url="https://api.minimax.io/v1/responses",
        )
        assert reply.choices[0].message.reasoning_content == "step 1\nstep 1 detail\nstep 2\nstep 2 detail"
        replayed_payload = build_responses_api_payload(
            wire_model="MiniMax-M4",
            endpoint_url="https://api.minimax.io/v1/responses",
            messages=[
                {
                    "role": "assistant",
                    "provider_blocks": reply.choices[0].message.provider_blocks,
                    "tool_calls": [
                        {"id": "call_1", "type": "function", "function": {"name": "get_quote", "arguments": '{"code":"600519"}'}},
                        {"id": "call_2", "type": "function", "function": {"name": "get_news", "arguments": '{"code":"600519"}'}},
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "ok1"},
                {"role": "tool", "tool_call_id": "call_2", "content": "ok2"},
            ],
        )
        assert "include" not in replayed_payload
        replayed = replayed_payload["input"]
        assert [item["type"] for item in replayed[:4]] == ["reasoning", "function_call", "reasoning", "function_call"]
        assert replayed[0] == {"type": "reasoning", "summary": [{"type": "summary_text", "text": "step 1"}]}
        assert replayed[2] == {"type": "reasoning", "summary": [{"type": "summary_text", "text": "step 2"}]}
        for r_item in (replayed[0], replayed[2]):
            assert set(r_item.keys()) == {"type", "summary"}


def test_minimax_host_responses_omits_include_and_undocumented_fields_for_third_party_model() -> None:
    """Any model routed to api.minimax.io/v1/responses (e.g. DeepSeek-Flash) follows MiniMax Responses schema."""
    entry = resolve_deployment(
        {
            "model_name": "minimax-deepseek-resp",
            "model_info": {"dsa_api_surface": "responses"},
            "litellm_params": {
                "model": "openai/DeepSeek-Flash",
                "api_base": "https://api.minimax.io/v1",
                "api_key": "test-only",
            },
        }
    )
    _, _, payload, _ = prepare_openai_request(
        entry,
        messages=[
            {
                "role": "assistant",
                "provider_blocks": [
                    {
                        "id": "rs_foreign",
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": "checked"}],
                        "encrypted_content": "foreign-cipher",
                    }
                ],
                "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "quote", "arguments": "{}"}}
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        ],
        stream=False,
        kwargs={},
    )
    assert "include" not in payload
    assert payload["input"][0] == {"type": "reasoning", "summary": [{"type": "summary_text", "text": "checked"}]}


def test_glm_53_54_enforces_thinking_and_clamps_reasoning_effort() -> None:
    chat_payload = build_chat_completions_payload(
        wire_model="glm-5.4",
        messages=[{"role": "user", "content": "Analyze 600519"}],
        reasoning_effort="medium",
        deployment_extra_body={"thinking": {"type": "disabled", "clear_thinking": False}},
        provider="openai",
        endpoint_url="https://open.bigmodel.cn/api/paas/v4/chat/completions",
    )
    assert chat_payload["thinking"] == {"type": "enabled", "clear_thinking": False}
    assert chat_payload["reasoning_effort"] == "high"

    for effort_in, effort_out in (
        ("none", "low"),
        ("minimal", "low"),
        ("low", "low"),
        ("medium", "high"),
        ("high", "high"),
        ("xhigh", "max"),
        ("max", "max"),
    ):
        body = build_chat_completions_payload(
            wire_model="glm-5.3-flash",
            messages=[{"role": "user", "content": "hi"}],
            reasoning_effort=effort_in,
        )
        assert body["reasoning_effort"] == effort_out

    # BigModel Responses API natively accepts reasoning.effort=none/minimal to skip thinking;
    # preserve Responses payloads verbatim.
    for resp_effort in ("none", "minimal", "high"):
        resp_entry = resolve_deployment(
            {
                "model_name": "glm-resp",
                "model_info": {"dsa_api_surface": "responses"},
                "litellm_params": {
                    "model": "openai/glm-5.4",
                    "api_base": "https://open.bigmodel.cn/api/v1",
                    "api_key": "test-only",
                    "extra_body": {"reasoning": {"effort": resp_effort}},
                },
            }
        )
        _, _, resp_payload, _ = prepare_openai_request(
            resp_entry,
            messages=[{"role": "user", "content": "hi"}],
            stream=False,
            kwargs={},
        )
        assert resp_payload["reasoning"] == {"effort": resp_effort}

    anth_payload = build_anthropic_payload(
        wire_model="glm-5.4",
        messages=[{"role": "user", "content": "hi"}],
        deployment_extra_body={"thinking": {"type": "disabled"}},
    )
    assert "thinking" not in anth_payload

    # Legacy GLM-5 / GLM-4.7 deployments still allow disabling thinking.
    legacy_glm = build_chat_completions_payload(
        wire_model="glm-4.7",
        messages=[{"role": "user", "content": "hi"}],
        deployment_extra_body={"thinking": {"type": "disabled"}},
    )
    assert legacy_glm["thinking"] == {"type": "disabled"}


def test_gpt_63_astra_chat_and_responses_params() -> None:
    chat_payload = build_chat_completions_payload(
        wire_model="gpt-6.3-astra",
        messages=[
            {"role": "user", "content": "Analyze AAPL"},
            {"role": "assistant", "content": "Thinking", "reasoning_content": "strip-me"},
        ],
        max_tokens=4096,
        reasoning_effort="xhigh",
        endpoint_url="https://api.openai.com/v1/chat/completions",
    )
    assert chat_payload["max_completion_tokens"] == 4096
    assert "max_tokens" not in chat_payload
    assert chat_payload["reasoning_effort"] == "xhigh"
    assert "reasoning_content" not in chat_payload["messages"][1]

    resp_payload = build_responses_api_payload(
        wire_model="gpt-6.3-astra",
        messages=[{"role": "user", "content": "Analyze AAPL"}],
        max_tokens=4096,
        reasoning_effort="max",
    )
    assert resp_payload["max_output_tokens"] == 4096
    assert resp_payload["reasoning"] == {"effort": "max"}
    assert "reasoning.encrypted_content" in resp_payload["include"]


@pytest.mark.parametrize(
    ("model", "effort", "expected_level"),
    [
        ("gemini-4-hydrogen", "low", "LOW"),
        ("gemini-4-hydrogen", "max", "XHIGH"),
        ("gemini-4-neon", "xhigh", "XHIGH"),
        ("models/gemini-4-neon", "none", "LOW"),
        ("gemini-4-carbon", "medium", "MEDIUM"),
        ("gemini-4-carbon", "xhigh", "HIGH"),
        ("gemini-4-carbon-001", "max", "HIGH"),
        ("gemini-3.6-flash", "none", "MINIMAL"),
        ("gemini-3.5-flash-lite", "minimal", "MINIMAL"),
        ("gemini-3.5-flash-lite", "high", "HIGH"),
        ("gemini-3.8-flash", "minimal", "LOW"),
        ("gemini-3.8-flash", "none", "LOW"),
        ("gemini-3.8-flash", "high", "HIGH"),
        ("gemini-3-pro", "none", "LOW"),
    ],
)
def test_gemini_3_and_4_use_thinking_level_with_model_caps(
    model: str,
    effort: str,
    expected_level: str,
) -> None:
    payload = build_gemini_payload(
        wire_model=model,
        messages=[{"role": "user", "content": "Summarize this report"}],
        reasoning_effort=effort,
    )
    assert payload["generationConfig"]["thinkingConfig"] == {"thinkingLevel": expected_level}


def test_gemini_4_migrates_legacy_thinking_budget_and_clamps_carbon_xhigh() -> None:
    migrated = build_gemini_payload(
        wire_model="gemini-4-neon",
        messages=[{"role": "user", "content": "Analyze"}],
        deployment_extra_body={
            "generationConfig": {"thinkingConfig": {"thinkingBudget": 4096, "includeThoughts": True}}
        },
    )
    assert migrated["generationConfig"]["thinkingConfig"] == {
        "thinkingLevel": "MEDIUM",
        "includeThoughts": True,
    }

    dynamic = build_gemini_payload(
        wire_model="gemini-4-hydrogen",
        messages=[{"role": "user", "content": "Analyze"}],
        thinking_config={"thinkingBudget": -1},
    )
    assert "thinkingConfig" not in dynamic.get("generationConfig", {})

    clamped_carbon = build_gemini_payload(
        wire_model="gemini-4-carbon",
        messages=[{"role": "user", "content": "Analyze"}],
        thinking_config={"thinkingLevel": "XHIGH"},
    )
    assert clamped_carbon["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "HIGH"}


def test_deepseek_empty_reasoning_content_preserved_and_injected_for_thinking_tool_calls() -> None:
    """DeepSeek explicit reasoning_content='' survives parse/stream and is injected on thinking tool_calls."""
    from src.llm.openai_transport import parse_chat_completion_stream_chunk

    parsed_empty = parse_chat_completion_response(
        {
            "id": "chatcmpl-ds-empty",
            "model": "deepseek-chat",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "reasoning_content": "",
                        "tool_calls": [
                            {
                                "id": "call_ds_1",
                                "type": "function",
                                "function": {"name": "get_quote", "arguments": '{"code":"600519"}'},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        }
    )
    assert parsed_empty.choices[0].message is not None
    assert parsed_empty.choices[0].message.reasoning_content == ""

    parsed_null = parse_chat_completion_response(
        {
            "id": "chatcmpl-null",
            "model": "gpt-4o",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok", "reasoning_content": None},
                    "finish_reason": "stop",
                }
            ],
        }
    )
    assert parsed_null.choices[0].message is not None
    assert parsed_null.choices[0].message.reasoning_content is None

    stream_chunk = parse_chat_completion_stream_chunk(
        {"id": "c1", "model": "deepseek-chat", "choices": [{"index": 0, "delta": {"reasoning_content": ""}}]}
    )
    assert stream_chunk is not None
    assert stream_chunk.choices[0].delta is not None
    assert stream_chunk.choices[0].delta.reasoning_content == ""

    # Missing reasoning_content on assistant(tool_calls) is populated with "" for DeepSeek thinking & reasoner
    history_no_rc = [
        {"role": "user", "content": "Analyze 600519"},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "opaque"},
                {"type": "redacted_thinking", "data": "enc"},
                {"type": "text", "text": "Checking quote."},
            ],
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "get_quote", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": '{"price":1500}'},
    ]
    ds_thinking_body = build_chat_completions_payload(
        wire_model="deepseek-chat",
        messages=history_no_rc,
        extra_body={"thinking": {"type": "enabled"}},
    )
    assert ds_thinking_body["messages"][1]["reasoning_content"] == ""
    # Anthropic thinking/redacted_thinking blocks must NEVER leak into openai_chat wire content!
    assert ds_thinking_body["messages"][1]["content"] == "Checking quote."

    ds_reasoner_body = build_chat_completions_payload(
        wire_model="deepseek-reasoner",
        messages=history_no_rc,
    )
    assert ds_reasoner_body["messages"][1]["reasoning_content"] == ""
    assert ds_reasoner_body["messages"][1]["content"] == "Checking quote."

    # Default thinking-enabled DeepSeek models (deepseek-flash, deepseek-v4-pro, deepseek-v4-flash)
    # MUST backfill reasoning_content="" without needing an explicit thinking parameter.
    for auto_ds_model in (
        "deepseek-flash",
        "deepseek-v4-pro",
        "deepseek-v4-flash",
        "deepseek-ai/DeepSeek-V4-Pro",
    ):
        auto_body = build_chat_completions_payload(
            wire_model=auto_ds_model,
            messages=history_no_rc,
        )
        assert auto_body["messages"][1]["reasoning_content"] == "", auto_ds_model
        assert auto_body["messages"][1]["content"] == "Checking quote.", auto_ds_model

    # Explicitly disabling thinking on deepseek-flash suppresses synthetic reasoning_content backfill.
    ds_flash_disabled = build_chat_completions_payload(
        wire_model="deepseek-flash",
        messages=history_no_rc,
        extra_body={"thinking": {"type": "disabled"}},
    )
    assert "reasoning_content" not in ds_flash_disabled["messages"][1]

    # Multi-turn plain-text assistant history (no tool_calls) when request carries tools:
    # DeepSeek thinking mode requires reasoning_content on ALL assistant turns when tools are supplied.
    plain_text_history = [
        {"role": "user", "content": "Analyze 600519"},
        {"role": "assistant", "content": "600519 looks strong on cash flow."},
        {"role": "user", "content": "Check valuation too."},
    ]
    sample_tools = [
        {
            "type": "function",
            "function": {
                "name": "get_quote",
                "description": "Get stock quote",
                "parameters": {"type": "object", "properties": {"code": {"type": "string"}}},
            },
        }
    ]
    ds_flash_with_tools = build_chat_completions_payload(
        wire_model="deepseek-flash",
        messages=plain_text_history,
        tools=sample_tools,
    )
    assert ds_flash_with_tools["messages"][1]["reasoning_content"] == ""

    # Non-tool chat (no tools, no tool_calls) does not inject synthetic reasoning_content on prior turns.
    ds_flash_no_tools = build_chat_completions_payload(
        wire_model="deepseek-flash",
        messages=plain_text_history,
    )
    assert "reasoning_content" not in ds_flash_no_tools["messages"][1]

    # Explicit thinking disabled on deepseek-flash with tools suppresses synthetic backfill.
    ds_flash_tools_disabled = build_chat_completions_payload(
        wire_model="deepseek-flash",
        messages=plain_text_history,
        tools=sample_tools,
        extra_body={"thinking": {"type": "disabled"}},
    )
    assert "reasoning_content" not in ds_flash_tools_disabled["messages"][1]

    # Standard non-thinking OpenAI model does NOT get synthetic reasoning_content injected
    gpt4o_body = build_chat_completions_payload(
        wire_model="gpt-4o",
        messages=history_no_rc,
    )
    assert "reasoning_content" not in gpt4o_body["messages"][1]
    assert gpt4o_body["messages"][1]["content"] == "Checking quote."


def test_mid_run_cross_model_fallback_e2e_all_protocols_receive_valid_tool_pairs() -> None:
    """E2E: Step 1 succeeds on Claude, Step 2 fails over across Responses -> Gemini -> DeepSeek with valid tool pairs."""
    seen_protocols: List[str] = []
    step_phase = [1]

    def _handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        body = json.loads(request.content.decode("utf-8"))
        if step_phase[0] == 1:
            seen_protocols.append("anthropic_step1")
            return httpx.Response(
                200,
                json={
                    "id": "msg_step1",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [
                        {"type": "thinking", "thinking": "check quote", "signature": "sig_1"},
                        {"type": "text", "text": "Fetching quote."},
                        {"type": "tool_use", "id": "call_step1", "name": "get_quote", "input": {"code": "600519"}},
                    ],
                    "stop_reason": "tool_use",
                    "usage": {"input_tokens": 20, "output_tokens": 10},
                },
            )

        if "/v1/messages" in url_str:
            seen_protocols.append("anthropic_step2")
            return httpx.Response(429, json={"error": {"type": "rate_limit_error", "message": "429"}})

        if "/v1/responses" in url_str:
            seen_protocols.append("openai_responses")
            items = body["input"]
            assert any(it.get("type") == "function_call" and it.get("call_id") == "call_step1" for it in items)
            assert any(it.get("type") == "function_call_output" and it.get("call_id") == "call_step1" for it in items)
            assert not any(it.get("type") in {"thinking", "redacted_thinking"} for it in items)
            return httpx.Response(503, json={"error": {"message": "overloaded"}})

        if "generativelanguage.googleapis.com" in url_str:
            seen_protocols.append("gemini")
            all_parts = [p for turn in body["contents"] for p in turn.get("parts", [])]
            assert any("functionCall" in p and p["functionCall"].get("id") == "call_step1" for p in all_parts)
            assert any("functionResponse" in p and p["functionResponse"].get("id") == "call_step1" for p in all_parts)
            assert not any("thoughtSignature" in p for p in all_parts)
            return httpx.Response(503, json={"error": {"code": 503, "message": "busy"}})

        # DeepSeek Chat fallback (with thinking={"type": "enabled"} from _OPT_IN_THINKING_MODELS)
        seen_protocols.append("deepseek_chat")
        wire_asst = [m for m in body["messages"] if m.get("role") == "assistant"][0]
        assert wire_asst["tool_calls"][0]["id"] == "call_step1"
        assert wire_asst["reasoning_content"] == ""
        assert wire_asst["content"] == "Fetching quote."
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-ds-final",
                "model": "deepseek-chat",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Final cross-model analysis.",
                            "reasoning_content": "",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 12, "total_tokens": 62},
            },
        )

    transport = create_native_transport(http_transport=httpx.MockTransport(_handler))
    cfg = Config(
        litellm_model="anthropic/claude-sonnet-4-6",
        agent_litellm_model="anthropic/claude-sonnet-4-6",
        litellm_fallback_models=[
            "openai/responses/gpt-5",
            "gemini/gemini-2.5-flash",
            "deepseek/deepseek-chat",
        ],
        llm_model_list=[
            {
                "model_name": "anthropic/claude-sonnet-4-6",
                "litellm_params": {"model": "anthropic/claude-sonnet-4-6", "api_key": "sk-ant-1"},
            },
            {
                "model_name": "openai/responses/gpt-5",
                "litellm_params": {"model": "openai/responses/gpt-5", "api_key": "sk-oa-1"},
            },
            {
                "model_name": "gemini/gemini-2.5-flash",
                "litellm_params": {"model": "gemini/gemini-2.5-flash", "api_key": "AIzaSyTest1234567890123"},
            },
            {
                "model_name": "deepseek/deepseek-chat",
                "litellm_params": {"model": "deepseek/deepseek-chat", "api_key": "sk-ds-1"},
            },
        ],
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_quote",
                "description": "Get stock quote",
                "parameters": {"type": "object", "properties": {"code": {"type": "string"}}},
            },
        }
    ]
    with use_transport(transport):
        adapter = LLMToolAdapter(cfg)
        step1 = adapter.call_with_tools(messages=[{"role": "user", "content": "Analyze 600519"}], tools=tools)
        assert step1.provider == "anthropic"
        assert len(step1.tool_calls) == 1

        # Exact runner.py message assembly (assistant has _trace_model/_trace_provider, tool is untagged)
        history = [
            {"role": "user", "content": "Analyze 600519"},
            {
                "role": "assistant",
                "content": step1.content,
                "_trace_provider": step1.provider,
                "_trace_model": step1.model,
                "provider_blocks": step1.provider_blocks,
                "reasoning_content": step1.reasoning_content,
                "tool_calls": [
                    {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                    for tc in step1.tool_calls
                ],
            },
            {"role": "tool", "name": "get_quote", "tool_call_id": "call_step1", "content": '{"price": 1555}'},
        ]
        step_phase[0] = 2
        step2 = adapter.call_with_tools(messages=history, tools=tools)
        assert step2.content == "Final cross-model analysis."
        assert step2.reasoning_content == ""
        for expected_proto in ("anthropic_step1", "anthropic_step2", "openai_responses", "gemini", "deepseek_chat"):
            assert expected_proto in seen_protocols


def test_vertex_claude_same_model_two_turn_replay_preserves_signed_thinking_blocks_e2e() -> None:
    """E2E: Vertex AI Claude preserves signed thinking blocks unmodified across same-model tool replay."""
    seen_bodies: List[Dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        if len(seen_bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "msg_vertex_1",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [
                        {"type": "thinking", "thinking": "vertex reasoning", "signature": "sig_vertex_abc"},
                        {"type": "redacted_thinking", "data": "cipher_xyz"},
                        {"type": "text", "text": "Fetching quote."},
                        {"type": "tool_use", "id": "toolu_v1", "name": "get_quote", "input": {"code": "600519"}},
                    ],
                    "stop_reason": "tool_use",
                    "usage": {"input_tokens": 20, "output_tokens": 12},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "msg_vertex_2",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "Vertex Claude final answer."}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 40, "output_tokens": 10},
            },
        )

    transport = create_native_transport(http_transport=httpx.MockTransport(_handler))
    cfg = Config(
        litellm_model="vertex_ai/claude-sonnet-4-6",
        agent_litellm_model="vertex_ai/claude-sonnet-4-6",
        llm_model_list=[
            {
                "model_name": "vertex_ai/claude-sonnet-4-6",
                "litellm_params": {
                    "model": "vertex_ai/claude-sonnet-4-6",
                    "api_base": "https://vertex-relay.example/v1/projects/p/locations/us-east5/publishers/anthropic",
                    "api_key": "vertex-relay-key",
                    "extra_body": {"thinking": {"type": "enabled", "budget_tokens": 1024}},
                },
            }
        ],
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_quote",
                "description": "Get stock quote",
                "parameters": {"type": "object", "properties": {"code": {"type": "string"}}},
            },
        }
    ]
    with use_transport(transport):
        adapter = LLMToolAdapter(cfg)
        step1 = adapter.call_with_tools(messages=[{"role": "user", "content": "Analyze 600519"}], tools=tools)
        assert step1.provider == "vertex_ai"
        assert step1.model == "vertex_ai/claude-sonnet-4-6"

        history = [
            {"role": "user", "content": "Analyze 600519"},
            {
                "role": "assistant",
                "content": step1.content,
                "_trace_provider": step1.provider,
                "_trace_model": step1.model,
                "provider_blocks": step1.provider_blocks,
                "reasoning_content": step1.reasoning_content,
                "tool_calls": [
                    {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                    for tc in step1.tool_calls
                ],
            },
            {"role": "tool", "name": "get_quote", "tool_call_id": "toolu_v1", "content": '{"price": 1555}'},
        ]
        step2 = adapter.call_with_tools(messages=history, tools=tools)
        assert step2.content == "Vertex Claude final answer."

    assert len(seen_bodies) == 2
    replayed_asst = [m for m in seen_bodies[1]["messages"] if m.get("role") == "assistant"][0]
    block_types = [b.get("type") for b in replayed_asst["content"]]
    assert block_types == ["thinking", "redacted_thinking", "text", "tool_use"]
    assert replayed_asst["content"][0] == {
        "type": "thinking",
        "thinking": "vertex reasoning",
        "signature": "sig_vertex_abc",
    }
    assert replayed_asst["content"][1] == {"type": "redacted_thinking", "data": "cipher_xyz"}


def test_cross_model_fallback_to_gemini4_hydrogen_and_deepseek_flash_e2e() -> None:
    """E2E: Claude -> Vertex Gemini 4 Hydrogen injects bypass thoughtSignature; -> deepseek-flash backfills reasoning_content."""
    seen_targets: List[str] = []
    step_phase = [1]

    def _handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        body = json.loads(request.content.decode("utf-8"))
        if step_phase[0] == 1:
            seen_targets.append("claude_step1")
            return httpx.Response(
                200,
                json={
                    "id": "msg_c1",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [
                        {"type": "thinking", "thinking": "check quote and news", "signature": "sig_c1"},
                        {"type": "tool_use", "id": "call_1", "name": "get_quote", "input": {"code": "600519"}},
                        {"type": "tool_use", "id": "call_2", "name": "get_news", "input": {"code": "600519"}},
                    ],
                    "stop_reason": "tool_use",
                    "usage": {"input_tokens": 15, "output_tokens": 10},
                },
            )

        if "/v1/messages" in url_str:
            seen_targets.append("claude_step2_429")
            return httpx.Response(429, json={"error": {"type": "rate_limit_error", "message": "429"}})

        if "gemini-4-hydrogen" in url_str:
            seen_targets.append("vertex_gemini4_hydrogen")
            model_turns = [t for t in body["contents"] if t.get("role") == "model"]
            assert len(model_turns) == 1
            fc_parts = [p for p in model_turns[0]["parts"] if "functionCall" in p]
            assert len(fc_parts) == 2
            # Google rule: ONLY the first parallel functionCall in a model turn carries the bypass sentinel.
            assert fc_parts[0]["thoughtSignature"] == "skip_thought_signature_validator"
            assert "thoughtSignature" not in fc_parts[1]
            return httpx.Response(503, json={"error": {"code": 503, "message": "overloaded"}})

        # Fallback to default DeepSeek model deepseek-flash without any explicit thinking config.
        seen_targets.append("deepseek_flash")
        assert body["model"] == "deepseek-flash"
        assert "thinking" not in body
        wire_asst = [m for m in body["messages"] if m.get("role") == "assistant"][0]
        assert wire_asst["reasoning_content"] == ""
        assert [tc["id"] for tc in wire_asst["tool_calls"]] == ["call_1", "call_2"]
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-ds-flash",
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "DeepSeek Flash completed fallback.",
                            "reasoning_content": "evaluated quote and news",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 45, "completion_tokens": 12, "total_tokens": 57},
            },
        )

    transport = create_native_transport(http_transport=httpx.MockTransport(_handler))
    cfg = Config(
        litellm_model="anthropic/claude-sonnet-4-6",
        agent_litellm_model="anthropic/claude-sonnet-4-6",
        litellm_fallback_models=[
            "vertex_ai/gemini-4-hydrogen",
            "deepseek/deepseek-flash",
        ],
        llm_model_list=[
            {
                "model_name": "anthropic/claude-sonnet-4-6",
                "litellm_params": {"model": "anthropic/claude-sonnet-4-6", "api_key": "sk-ant-1"},
            },
            {
                "model_name": "vertex_ai/gemini-4-hydrogen",
                "litellm_params": {
                    "model": "vertex_ai/gemini-4-hydrogen",
                    "api_key": "vertex-express-key",
                },
            },
            {
                "model_name": "deepseek/deepseek-flash",
                "litellm_params": {"model": "deepseek/deepseek-flash", "api_key": "sk-ds-flash"},
            },
        ],
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_quote",
                "description": "Get stock quote",
                "parameters": {"type": "object", "properties": {"code": {"type": "string"}}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_news",
                "description": "Get stock news",
                "parameters": {"type": "object", "properties": {"code": {"type": "string"}}},
            },
        },
    ]
    with use_transport(transport):
        adapter = LLMToolAdapter(cfg)
        step1 = adapter.call_with_tools(messages=[{"role": "user", "content": "Analyze 600519"}], tools=tools)
        assert len(step1.tool_calls) == 2

        history = [
            {"role": "user", "content": "Analyze 600519"},
            {
                "role": "assistant",
                "content": step1.content,
                "_trace_provider": step1.provider,
                "_trace_model": step1.model,
                "provider_blocks": step1.provider_blocks,
                "reasoning_content": step1.reasoning_content,
                "tool_calls": [
                    {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                    for tc in step1.tool_calls
                ],
            },
            {"role": "tool", "name": "get_quote", "tool_call_id": "call_1", "content": '{"price": 1555}'},
            {"role": "tool", "name": "get_news", "tool_call_id": "call_2", "content": '{"items": []}'},
        ]
        step_phase[0] = 2
        step2 = adapter.call_with_tools(messages=history, tools=tools)
        assert step2.content == "DeepSeek Flash completed fallback."
        unique_order = list(dict.fromkeys(seen_targets))
        assert unique_order == [
            "claude_step1",
            "claude_step2_429",
            "vertex_gemini4_hydrogen",
            "deepseek_flash",
        ]


def test_gemini_strict_thought_signature_backfill_unit_rules() -> None:
    """Gemini 3+/4+ injects bypass sentinel per unsigned model turn while preserving genuine signatures and Gemini 2.5."""
    sequential_unsigned = [
        {"role": "user", "content": "Analyze 600519"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "get_quote", "arguments": '{"code":"600519"}'}},
                {"id": "c2", "type": "function", "function": {"name": "get_news", "arguments": '{"code":"600519"}'}},
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": '{"price": 1500}'},
        {"role": "tool", "tool_call_id": "c2", "content": '{"news": []}'},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c3", "type": "function", "function": {"name": "get_flow", "arguments": '{"code":"600519"}'}},
            ],
        },
        {"role": "tool", "tool_call_id": "c3", "content": '{"flow": 10}'},
    ]

    h_body = build_gemini_payload(wire_model="gemini-4-hydrogen", messages=sequential_unsigned)
    model_turns = [t for t in h_body["contents"] if t.get("role") == "model"]
    assert len(model_turns) == 2
    assert model_turns[0]["parts"][0]["thoughtSignature"] == "skip_thought_signature_validator"
    assert "thoughtSignature" not in model_turns[0]["parts"][1]
    assert model_turns[1]["parts"][0]["thoughtSignature"] == "skip_thought_signature_validator"

    # Genuine signature on first functionCall is preserved untouched.
    signed_msgs = [
        {"role": "user", "content": "Check"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "get_quote", "arguments": "{}"},
                    "thought_signature": "real_sig_42",
                },
                {"id": "c2", "type": "function", "function": {"name": "get_news", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "{}"},
        {"role": "tool", "tool_call_id": "c2", "content": "{}"},
    ]
    h_signed = build_gemini_payload(wire_model="gemini-4-hydrogen", messages=signed_msgs)
    signed_model_parts = [t for t in h_signed["contents"] if t.get("role") == "model"][0]["parts"]
    assert signed_model_parts[0]["thoughtSignature"] == "real_sig_42"
    assert "thoughtSignature" not in signed_model_parts[1]

    # Gemini 2.5 does NOT inject synthetic bypass signature.
    g25_body = build_gemini_payload(wire_model="gemini-2.5-flash", messages=sequential_unsigned)
    g25_parts = [p for t in g25_body["contents"] for p in t.get("parts", [])]
    assert not any("thoughtSignature" in p for p in g25_parts)

    # Google OpenAI-compat endpoint for Gemini 4 Hydrogen also backfills extra_content.google.thought_signature.
    oa_gem_body = build_chat_completions_payload(
        wire_model="gemini-4-hydrogen",
        messages=sequential_unsigned,
        provider="gemini",
        endpoint_url="https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    )
    oa_tcs_1 = oa_gem_body["messages"][1]["tool_calls"]
    assert oa_tcs_1[0]["extra_content"]["google"]["thought_signature"] == "skip_thought_signature_validator"
    assert "extra_content" not in oa_tcs_1[1]


def test_openai_responses_sse_tool_call_id_aliasing_and_done_only_arguments() -> None:
    """Responses SSE captures tool args from output_item.done / arguments.done, upgrades call_id, and never splits indices."""
    resp_spec = DeploymentSpec(alias="m", wire_model="gpt-5", protocol="openai_responses", provider="openai")

    # 1. output_item.added omits call_id & has empty args, delta uses call_id alias with shared output_index
    sse_alias_and_upgrade = (
        b'data: {"type":"response.output_item.added","output_index":0,"item":{"id":"fc_item_1","type":"function_call","name":"get_quote","arguments":""}}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","call_id":"call_real_1","output_index":0,"delta":"{\\"code\\":"}\n\n'
        b'data: {"type":"response.function_call_arguments.done","item_id":"fc_item_1","output_index":0,"arguments":"{\\"code\\":\\"600519\\"}"}\n\n'
        b'data: {"type":"response.output_item.done","output_index":0,"item":{"id":"fc_item_1","type":"function_call","call_id":"call_real_1","name":"get_quote","arguments":"{\\"code\\":\\"600519\\"}"}}\n\n'
        b'data: {"type":"response.completed","response":{"id":"r1","model":"gpt-5","status":"completed","output":[{"id":"fc_item_1","type":"function_call","call_id":"call_real_1","name":"get_quote","arguments":"{\\"code\\":\\"600519\\"}"}]}}\n\n'
    )
    chunks_1 = list(iter_openai_stream_chunks(resp_spec, [sse_alias_and_upgrade]))
    tcs_1 = [tc for ch in chunks_1 for tc in (ch.choices[0].delta.tool_calls or [])]
    assert {tc.index for tc in tcs_1} == {0}
    final_id_1 = [tc.id for tc in tcs_1 if tc.id][-1]
    assert final_id_1 == "call_real_1"
    joined_args_1 = "".join(tc.function.arguments or "" for tc in tcs_1 if tc.function)
    assert json.loads(joined_args_1) == {"code": "600519"}
    assert chunks_1[-1].choices[0].finish_reason == "tool_calls"

    # 2. Gateway sends added(only item.id=fc_1), delta(only call_id=call_1, NO output_index), then done(both IDs).
    # Must NOT split into index 0 + bogus index 1!
    sse_late_link = (
        b'data: {"type":"response.output_item.added","item":{"id":"fc_1","type":"function_call","name":"get_quote","arguments":""}}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","call_id":"call_1","delta":"{\\"code\\":"}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","call_id":"call_1","delta":"\\"600519\\"}"}\n\n'
        b'data: {"type":"response.function_call_arguments.done","call_id":"call_1","arguments":"{\\"code\\":\\"600519\\"}"}\n\n'
        b'data: {"type":"response.output_item.done","item":{"id":"fc_1","call_id":"call_1","type":"function_call","name":"get_quote","arguments":"{\\"code\\":\\"600519\\"}"}}\n\n'
        b'data: {"type":"response.completed","response":{"id":"r_late","model":"gpt-5","status":"completed","output":[{"id":"fc_1","call_id":"call_1","type":"function_call","name":"get_quote","arguments":"{\\"code\\":\\"600519\\"}"}]}}\n\n'
    )
    chunks_late = list(iter_openai_stream_chunks(resp_spec, [sse_late_link]))
    tcs_late = [tc for ch in chunks_late for tc in (ch.choices[0].delta.tool_calls or [])]
    assert {tc.index for tc in tcs_late} == {0}
    assert [tc.id for tc in tcs_late if tc.id][-1] == "call_1"
    assert [tc.function.name for tc in tcs_late if tc.function and tc.function.name] == ["get_quote"]
    assert json.loads("".join(tc.function.arguments or "" for tc in tcs_late if tc.function)) == {"code": "600519"}
    assert chunks_late[-1].choices[0].finish_reason == "tool_calls"

    # 3. Parallel tool calls where BOTH deltas only carry call_id (no item_id / output_index) and done links them.
    sse_parallel_late_link = (
        b'data: {"type":"response.output_item.added","item":{"id":"fc_a","type":"function_call","name":"get_quote","arguments":""}}\n\n'
        b'data: {"type":"response.output_item.added","item":{"id":"fc_b","type":"function_call","name":"get_news","arguments":""}}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","call_id":"call_a","delta":"{\\"code\\":\\"600519\\"}"}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","call_id":"call_b","delta":"{\\"days\\":3}"}\n\n'
        b'data: {"type":"response.output_item.done","item":{"id":"fc_a","call_id":"call_a","type":"function_call","name":"get_quote","arguments":""}}\n\n'
        b'data: {"type":"response.output_item.done","item":{"id":"fc_b","call_id":"call_b","type":"function_call","name":"get_news","arguments":""}}\n\n'
        b'data: {"type":"response.completed","response":{"id":"r_par","model":"gpt-5","status":"completed","output":[]}}\n\n'
    )
    chunks_par = list(iter_openai_stream_chunks(resp_spec, [sse_parallel_late_link]))
    tcs_par = [tc for ch in chunks_par for tc in (ch.choices[0].delta.tool_calls or [])]
    assert {tc.index for tc in tcs_par} == {0, 1}
    by_idx: Dict[int, Dict[str, str]] = {}
    for tc in tcs_par:
        slot = by_idx.setdefault(tc.index, {"id": "", "name": "", "args": ""})
        if tc.id:
            slot["id"] = tc.id
        if tc.function and tc.function.name:
            slot["name"] = tc.function.name
        if tc.function and tc.function.arguments:
            slot["args"] += tc.function.arguments
    assert by_idx == {
        0: {"id": "call_a", "name": "get_quote", "args": '{"code":"600519"}'},
        1: {"id": "call_b", "name": "get_news", "args": '{"days":3}'},
    }

    # 4. Gateway emits ZERO added/delta events and delivers function_call ONLY in output_item.done
    sse_done_only = (
        b'data: {"type":"response.output_item.done","output_index":0,"item":{"id":"fc_2","type":"function_call","call_id":"call_done_2","name":"get_news","arguments":"{\\"days\\":3}"}}\n\n'
        b'data: {"type":"response.completed","response":{"id":"r2","model":"gpt-5","status":"completed","output":[{"id":"fc_2","type":"function_call","call_id":"call_done_2","name":"get_news","arguments":"{\\"days\\":3}"}]}}\n\n'
    )
    chunks_2 = list(iter_openai_stream_chunks(resp_spec, [sse_done_only]))
    tcs_2 = [tc for ch in chunks_2 for tc in (ch.choices[0].delta.tool_calls or [])]
    assert len(tcs_2) == 1
    assert tcs_2[0].id == "call_done_2"
    assert tcs_2[0].function.name == "get_news"
    assert json.loads(tcs_2[0].function.arguments) == {"days": 3}
    assert chunks_2[-1].choices[0].finish_reason == "tool_calls"

    # 5. Delta-only stream with no added/done frames flushes cleanly on response.completed.
    sse_delta_only = (
        b'data: {"type":"response.function_call_arguments.delta","call_id":"call_only","name":"get_quote","delta":"{\\"code\\":\\"000001\\"}"}\n\n'
        b'data: {"type":"response.completed","response":{"id":"r3","model":"gpt-5","status":"completed","output":[]}}\n\n'
    )
    chunks_3 = list(iter_openai_stream_chunks(resp_spec, [sse_delta_only]))
    tcs_3 = [tc for ch in chunks_3 for tc in (ch.choices[0].delta.tool_calls or [])]
    assert {tc.index for tc in tcs_3} == {0}
    assert tcs_3[0].id == "call_only"
    assert tcs_3[0].function.name == "get_quote"
    assert json.loads(tcs_3[0].function.arguments) == {"code": "000001"}
    assert chunks_3[-1].choices[0].finish_reason == "tool_calls"

    # 6. Interleaved call_id (prefix) and item_id (suffix) with NO output_index, linked at done.
    # Suffix MUST NOT be emitted prematurely before unlinked prefix.
    sse_interleaved = (
        b'data: {"type":"response.output_item.added","item":{"id":"fc_1","type":"function_call","name":"get_quote","arguments":""}}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","call_id":"call_1","delta":"{\\"code\\":"}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","item_id":"fc_1","delta":"\\"600519\\"}"}\n\n'
        b'data: {"type":"response.output_item.done","item":{"id":"fc_1","call_id":"call_1","type":"function_call","name":"get_quote","arguments":"{\\"code\\":\\"600519\\"}"}}\n\n'
        b'data: {"type":"response.completed","response":{"id":"r_inter","model":"gpt-5","status":"completed","output":[{"id":"fc_1","call_id":"call_1","type":"function_call","name":"get_quote","arguments":"{\\"code\\":\\"600519\\"}"}]}}\n\n'
    )
    chunks_inter = list(iter_openai_stream_chunks(resp_spec, [sse_interleaved]))
    tcs_inter = [tc for ch in chunks_inter for tc in (ch.choices[0].delta.tool_calls or [])]
    assert {tc.index for tc in tcs_inter} == {0}
    assert [tc.id for tc in tcs_inter if tc.id][-1] == "call_1"
    assert [tc.function.name for tc in tcs_inter if tc.function and tc.function.name] == ["get_quote"]
    assert json.loads("".join(tc.function.arguments or "" for tc in tcs_inter if tc.function)) == {"code": "600519"}
    assert chunks_inter[-1].choices[0].finish_reason == "tool_calls"

    # 7. Multi-alternating call_id / item_id deltas where output_item.done omits arguments:
    # Sequence-ordered merge still reconstructs exact JSON.
    sse_alternating_empty_done = (
        b'data: {"type":"response.output_item.added","item":{"id":"fc_alt","type":"function_call","name":"get_quote","arguments":""}}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","call_id":"call_alt","delta":"{\\"a\\":"}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","item_id":"fc_alt","delta":"1,"}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","call_id":"call_alt","delta":"\\"b\\":"}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","item_id":"fc_alt","delta":"2}"}\n\n'
        b'data: {"type":"response.output_item.done","item":{"id":"fc_alt","call_id":"call_alt","type":"function_call","name":"get_quote","arguments":""}}\n\n'
        b'data: {"type":"response.completed","response":{"id":"r_alt","model":"gpt-5","status":"completed","output":[]}}\n\n'
    )
    chunks_alt = list(iter_openai_stream_chunks(resp_spec, [sse_alternating_empty_done]))
    tcs_alt = [tc for ch in chunks_alt for tc in (ch.choices[0].delta.tool_calls or [])]
    assert {tc.index for tc in tcs_alt} == {0}
    assert [tc.id for tc in tcs_alt if tc.id][-1] == "call_alt"
    assert json.loads("".join(tc.function.arguments or "" for tc in tcs_alt if tc.function)) == {"a": 1, "b": 2}
    assert chunks_alt[-1].choices[0].finish_reason == "tool_calls"

    # 8. Interleaved call_id + item_id where item_id-only arguments.done emits full JSON FIRST,
    # followed by output_item.done linking both IDs while omitting arguments: stale call_id prefix
    # MUST be discarded instead of appended after the already-emitted complete JSON.
    sse_done_before_link = (
        b'data: {"type":"response.output_item.added","item":{"id":"fc_1","type":"function_call","name":"get_quote","arguments":""}}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","call_id":"call_1","delta":"{\\"code\\":"}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","item_id":"fc_1","delta":"\\"600519\\"}"}\n\n'
        b'data: {"type":"response.function_call_arguments.done","item_id":"fc_1","arguments":"{\\"code\\":\\"600519\\"}"}\n\n'
        b'data: {"type":"response.output_item.done","item":{"id":"fc_1","call_id":"call_1","type":"function_call","name":"get_quote","arguments":""}}\n\n'
        b'data: {"type":"response.completed","response":{"id":"r_dbl","model":"gpt-5","status":"completed","output":[{"id":"fc_1","call_id":"call_1","type":"function_call","name":"get_quote","arguments":"{\\"code\\":\\"600519\\"}"}]}}\n\n'
    )
    chunks_dbl = list(iter_openai_stream_chunks(resp_spec, [sse_done_before_link]))
    tcs_dbl = [tc for ch in chunks_dbl for tc in (ch.choices[0].delta.tool_calls or [])]
    assert {tc.index for tc in tcs_dbl} == {0}
    assert [tc.id for tc in tcs_dbl if tc.id][-1] == "call_1"
    joined_dbl = "".join(tc.function.arguments or "" for tc in tcs_dbl if tc.function)
    assert joined_dbl == '{"code":"600519"}'
    assert json.loads(joined_dbl) == {"code": "600519"}
    assert chunks_dbl[-1].choices[0].finish_reason == "tool_calls"

    # 9. Exact OR-COR-59e8eec5 counterexample: added(item.id=fc_1) -> delta(call_id=call_1, prefix) ->
    # delta(item_id=fc_1, suffix) -> output_item.done(ONLY item.id=fc_1, NO arguments) ->
    # response.completed links BOTH IDs and supplies full arguments.
    # output_item.done MUST NOT flush the buffered suffix prematurely!
    sse_link_only_at_completed = (
        b'data: {"type":"response.output_item.added","item":{"id":"fc_1","type":"function_call","name":"get_quote","arguments":""}}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","call_id":"call_1","delta":"{\\"code\\":"}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","item_id":"fc_1","delta":"\\"600519\\"}"}\n\n'
        b'data: {"type":"response.output_item.done","item":{"id":"fc_1","type":"function_call","name":"get_quote"}}\n\n'
        b'data: {"type":"response.completed","response":{"id":"r_comp","model":"gpt-5","status":"completed","output":[{"id":"fc_1","call_id":"call_1","type":"function_call","name":"get_quote","arguments":"{\\"code\\":\\"600519\\"}"}]}}\n\n'
    )
    chunks_comp = list(iter_openai_stream_chunks(resp_spec, [sse_link_only_at_completed]))
    tcs_comp = [tc for ch in chunks_comp for tc in (ch.choices[0].delta.tool_calls or [])]
    assert {tc.index for tc in tcs_comp} == {0}
    assert [tc.id for tc in tcs_comp if tc.id][-1] == "call_1"
    joined_comp = "".join(tc.function.arguments or "" for tc in tcs_comp if tc.function)
    assert joined_comp == '{"code":"600519"}'
    assert json.loads(joined_comp) == {"code": "600519"}
    assert chunks_comp[-1].choices[0].finish_reason == "tool_calls"

    # 10. Same late-link sequence where response.completed ALSO omits arguments:
    # Sequence-ordered terminal merge reconstructs prefix + suffix cleanly.
    sse_link_only_at_completed_no_args = (
        b'data: {"type":"response.output_item.added","item":{"id":"fc_1","type":"function_call","name":"get_quote","arguments":""}}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","call_id":"call_1","delta":"{\\"code\\":"}\n\n'
        b'data: {"type":"response.function_call_arguments.delta","item_id":"fc_1","delta":"\\"600519\\"}"}\n\n'
        b'data: {"type":"response.output_item.done","item":{"id":"fc_1","type":"function_call","name":"get_quote"}}\n\n'
        b'data: {"type":"response.completed","response":{"id":"r_comp2","model":"gpt-5","status":"completed","output":[{"id":"fc_1","call_id":"call_1","type":"function_call","name":"get_quote","arguments":""}]}}\n\n'
    )
    chunks_comp2 = list(iter_openai_stream_chunks(resp_spec, [sse_link_only_at_completed_no_args]))
    tcs_comp2 = [tc for ch in chunks_comp2 for tc in (ch.choices[0].delta.tool_calls or [])]
    assert {tc.index for tc in tcs_comp2} == {0}
    assert [tc.id for tc in tcs_comp2 if tc.id][-1] == "call_1"
    joined_comp2 = "".join(tc.function.arguments or "" for tc in tcs_comp2 if tc.function)
    assert joined_comp2 == '{"code":"600519"}'
    assert json.loads(joined_comp2) == {"code": "600519"}
    assert chunks_comp2[-1].choices[0].finish_reason == "tool_calls"


def test_deepseek_flash_chat_roundtrips_original_plain_text_reasoning_content_e2e() -> None:
    """E2E: AgentExecutor.chat with deepseek-flash persists and replays original non-empty reasoning_content for plain-text turns."""
    from src.agent.executor import AgentExecutor
    from src.agent.tools.registry import ToolDefinition, ToolParameter, ToolRegistry
    from src.storage import DatabaseManager

    DatabaseManager.reset_instance()
    Config.reset_instance()
    db = DatabaseManager(db_url="sqlite:///:memory:")
    seen_bodies: List[Dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        if len(seen_bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl-ds-chat-t1",
                    "model": "deepseek-flash",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "600519 fundamentals are stable.",
                                "reasoning_content": "checked revenue and cash flow",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 15, "total_tokens": 35},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-ds-chat-t2",
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Valuation is around 20x PE.",
                            "reasoning_content": "checked PE multiple",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 40, "completion_tokens": 12, "total_tokens": 52},
            },
        )

    transport = create_native_transport(http_transport=httpx.MockTransport(_handler))
    cfg = Config(
        litellm_model="deepseek/deepseek-flash",
        agent_litellm_model="deepseek/deepseek-flash",
        agent_context_compression_enabled=False,
        llm_model_list=[
            {
                "model_name": "deepseek/deepseek-flash",
                "litellm_params": {"model": "deepseek/deepseek-flash", "api_key": "sk-ds-flash"},
            }
        ],
    )
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="get_quote",
            description="Get stock quote",
            parameters=[ToolParameter(name="code", type="string", description="Stock code")],
            handler=lambda code="": {"code": code, "price": 1555},
        )
    )
    try:
        with use_transport(transport):
            adapter = LLMToolAdapter(cfg)
            executor = AgentExecutor(registry, adapter, max_steps=3)
            turn1 = executor.chat("Analyze 600519", "ds-plain-reasoning-session")
            assert turn1.success
            assert turn1.content == "600519 fundamentals are stable."

            # Provider trace stores final-answer reasoning without leaking it into visible messages.
            visible_rows = db.get_conversation_messages("ds-plain-reasoning-session")
            assert [r["role"] for r in visible_rows] == ["user", "assistant"]
            assert visible_rows[1]["content"] == "600519 fundamentals are stable."
            assert "reasoning_content" not in visible_rows[1]
            assert len(db.get_agent_provider_turns("ds-plain-reasoning-session")) == 1

            turn2 = executor.chat("What about valuation?", "ds-plain-reasoning-session")
            assert turn2.success
            assert turn2.content == "Valuation is around 20x PE."

            # Cross-model fallback to non-DeepSeek preserves visible assistant text while stripping reasoning_content.
            from src.agent.chat_context import build_agent_chat_context_bundle

            bundle = build_agent_chat_context_bundle(
                "ds-plain-reasoning-session",
                adapter,
                cfg,
                db_manager=db,
            )
            fallback_msgs = adapter._convert_messages(
                bundle.context_messages,
                target_model="openai/gpt-4o",
            )
            fallback_assts = [m for m in fallback_msgs if m.get("role") == "assistant"]
            assert [m["content"] for m in fallback_assts] == [
                "600519 fundamentals are stable.",
                "Valuation is around 20x PE.",
            ]
            assert all("reasoning_content" not in m for m in fallback_assts)

        assert len(seen_bodies) == 2
        assert seen_bodies[1]["tools"]
        replayed_assts = [m for m in seen_bodies[1]["messages"] if m.get("role") == "assistant"]
        assert len(replayed_assts) == 1
        assert replayed_assts[0]["content"] == "600519 fundamentals are stable."
        assert replayed_assts[0]["reasoning_content"] == "checked revenue and cash flow"
    finally:
        DatabaseManager.reset_instance()
        Config.reset_instance()


def test_gemini4_same_alias_generate_content_to_openai_compat_preserves_genuine_thought_signature_e2e() -> None:
    """E2E: Same-alias failover from Gemini GenerateContent to Google OpenAI-compat preserves real thoughtSignature."""
    phase = [1]
    openai_compat_bodies: List[Dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        body = json.loads(request.content.decode("utf-8"))
        if ":generateContent" in url_str:
            if phase[0] == 1:
                return httpx.Response(
                    200,
                    json={
                        "responseId": "gem_h_1",
                        "modelVersion": "gemini-4-hydrogen",
                        "candidates": [
                            {
                                "index": 0,
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {
                                            "thought": True,
                                            "text": "hidden gemini reasoning",
                                            "thoughtSignature": "REAL_THOUGHT_SIG_001",
                                        },
                                        {
                                            "functionCall": {
                                                "id": "call_gem_1",
                                                "name": "get_quote",
                                                "args": {"code": "600519"},
                                            },
                                            "thoughtSignature": "REAL_SIG_HYDROGEN_999",
                                        },
                                    ],
                                },
                                "finishReason": "STOP",
                            }
                        ],
                        "usageMetadata": {"promptTokenCount": 15, "candidatesTokenCount": 10},
                    },
                )
            return httpx.Response(503, json={"error": {"code": 503, "message": "overloaded"}})

        openai_compat_bodies.append(body)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-gem-compat",
                "model": "gemini-4-hydrogen",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "OpenAI-compat Gemini completed."},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40},
            },
        )

    transport = create_native_transport(http_transport=httpx.MockTransport(_handler))
    cfg = Config(
        litellm_model="gemini-h-pool",
        agent_litellm_model="gemini-h-pool",
        llm_model_list=[
            {
                "model_name": "gemini-h-pool",
                "litellm_params": {
                    "model": "gemini/gemini-4-hydrogen",
                    "api_key": "AIzaSyPrimaryTest123456",
                    "priority": 0,
                },
            },
            {
                "model_name": "gemini-h-pool",
                "litellm_params": {
                    "model": "openai/gemini-4-hydrogen",
                    "api_base": "https://generativelanguage.googleapis.com/v1beta/openai",
                    "api_key": "AIzaSyBackupTest123456",
                    "priority": 10,
                },
            },
        ],
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_quote",
                "description": "Get stock quote",
                "parameters": {"type": "object", "properties": {"code": {"type": "string"}}},
            },
        }
    ]
    with use_transport(transport):
        adapter = LLMToolAdapter(cfg)
        step1 = adapter.call_with_tools(messages=[{"role": "user", "content": "Analyze 600519"}], tools=tools)
        assert len(step1.tool_calls) == 1
        assert step1.reasoning_content == "hidden gemini reasoning"
        assert step1.tool_calls[0].thought_signature == "REAL_SIG_HYDROGEN_999"

        history = [
            {"role": "user", "content": "Analyze 600519"},
            {
                "role": "assistant",
                "content": step1.content,
                "_trace_provider": step1.provider,
                "_trace_model": step1.model,
                "provider_blocks": step1.provider_blocks,
                "reasoning_content": step1.reasoning_content,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "name": tc.name,
                        "arguments": tc.arguments,
                        "thought_signature": tc.thought_signature,
                        "provider_specific_fields": tc.provider_specific_fields,
                    }
                    for tc in step1.tool_calls
                ],
            },
            {"role": "tool", "name": "get_quote", "tool_call_id": "call_gem_1", "content": '{"price": 1555}'},
        ]
        phase[0] = 2
        step2 = adapter.call_with_tools(messages=history, tools=tools)
        assert step2.content == "OpenAI-compat Gemini completed."

    assert len(openai_compat_bodies) == 1
    wire_asst = [m for m in openai_compat_bodies[0]["messages"] if m.get("role") == "assistant"][0]
    assert "reasoning_content" not in wire_asst
    assert wire_asst["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "REAL_SIG_HYDROGEN_999"


def test_deepseek_flash_multi_turn_plain_text_history_with_tools_backfills_reasoning_content_e2e() -> None:
    """E2E: Turn 1 returns plain text + reasoning_content; Turn 2 chat replay with tools backfills reasoning_content=''."""
    seen_bodies: List[Dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        if len(seen_bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl-ds-t1",
                    "model": "deepseek-flash",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "600519 fundamentals are stable.",
                                "reasoning_content": "checked revenue and cash flow",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 15, "total_tokens": 35},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-ds-t2",
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Valuation is around 20x PE.",
                            "reasoning_content": "checked PE multiple",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 40, "completion_tokens": 12, "total_tokens": 52},
            },
        )

    transport = create_native_transport(http_transport=httpx.MockTransport(_handler))
    cfg = Config(
        litellm_model="deepseek/deepseek-flash",
        agent_litellm_model="deepseek/deepseek-flash",
        llm_model_list=[
            {
                "model_name": "deepseek/deepseek-flash",
                "litellm_params": {"model": "deepseek/deepseek-flash", "api_key": "sk-ds-flash"},
            }
        ],
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_quote",
                "description": "Get stock quote",
                "parameters": {"type": "object", "properties": {"code": {"type": "string"}}},
            },
        }
    ]
    with use_transport(transport):
        adapter = LLMToolAdapter(cfg)
        turn1 = adapter.call_with_tools(messages=[{"role": "user", "content": "Analyze 600519"}], tools=tools)
        assert turn1.content == "600519 fundamentals are stable."
        assert turn1.reasoning_content == "checked revenue and cash flow"

        # Chat history persisted by executor/chat_context only stores visible role + content.
        turn2_history = [
            {"role": "user", "content": "Analyze 600519"},
            {"role": "assistant", "content": turn1.content},
            {"role": "user", "content": "What about valuation?"},
        ]
        turn2 = adapter.call_with_tools(messages=turn2_history, tools=tools)
        assert turn2.content == "Valuation is around 20x PE."

    assert len(seen_bodies) == 2
    assert seen_bodies[1]["tools"]
    replayed_asst = [m for m in seen_bodies[1]["messages"] if m.get("role") == "assistant"][0]
    assert replayed_asst["content"] == "600519 fundamentals are stable."
    assert replayed_asst["reasoning_content"] == ""


def test_multi_protocol_yaml_alias_preserves_anthropic_thinking_and_sanitizes_openai_failover_e2e() -> None:
    """E2E: Same YAML alias with OpenAI relay (priority=10) listed before Anthropic (priority=0) keeps thinking on Anthropic and strips on OpenAI failover."""
    phase = [1]
    anthropic_bodies: List[Dict[str, Any]] = []
    openai_bodies: List[Dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        body = json.loads(request.content.decode("utf-8"))
        if "/v1/messages" in url_str:
            anthropic_bodies.append(body)
            if phase[0] == 1:
                return httpx.Response(
                    200,
                    json={
                        "id": "msg_pool_1",
                        "role": "assistant",
                        "model": "claude-sonnet-4-6",
                        "content": [
                            {"type": "thinking", "thinking": "pool thinking", "signature": "sig_pool_1"},
                            {"type": "redacted_thinking", "data": "cipher_pool_1"},
                            {"type": "text", "text": "Fetching quote."},
                            {"type": "tool_use", "id": "toolu_p1", "name": "get_quote", "input": {"code": "600519"}},
                        ],
                        "stop_reason": "tool_use",
                        "usage": {"input_tokens": 20, "output_tokens": 12},
                    },
                )
            if phase[0] == 2:
                return httpx.Response(
                    200,
                    json={
                        "id": "msg_pool_2",
                        "role": "assistant",
                        "model": "claude-sonnet-4-6",
                        "content": [{"type": "text", "text": "Anthropic pool continuation ok."}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 30, "output_tokens": 8},
                    },
                )
            return httpx.Response(429, json={"error": {"type": "rate_limit_error", "message": "429"}})

        # Intra-alias failover to the priority=10 OpenAI-compatible relay deployment.
        openai_bodies.append(body)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-pool-relay",
                "model": "claude-sonnet-4-6",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "OpenAI relay failover ok."},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 30, "completion_tokens": 8, "total_tokens": 38},
            },
        )

    transport = create_native_transport(http_transport=httpx.MockTransport(_handler))
    cfg = Config(
        litellm_model="claude-pool",
        agent_litellm_model="claude-pool",
        llm_model_list=[
            {
                "model_name": "claude-pool",
                "litellm_params": {
                    "model": "openai/claude-sonnet-4-6",
                    "api_base": "https://relay.example/v1",
                    "api_key": "sk-relay",
                    "priority": 10,
                },
            },
            {
                "model_name": "claude-pool",
                "litellm_params": {
                    "model": "anthropic/claude-sonnet-4-6",
                    "api_key": "sk-ant",
                    "priority": 0,
                    "extra_body": {"thinking": {"type": "enabled", "budget_tokens": 1024}},
                },
            },
        ],
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_quote",
                "description": "Get stock quote",
                "parameters": {"type": "object", "properties": {"code": {"type": "string"}}},
            },
        }
    ]
    with use_transport(transport):
        adapter = LLMToolAdapter(cfg)
        step1 = adapter.call_with_tools(messages=[{"role": "user", "content": "Analyze 600519"}], tools=tools)
        assert len(step1.tool_calls) == 1

        history = [
            {"role": "user", "content": "Analyze 600519"},
            {
                "role": "assistant",
                "content": step1.content,
                "_trace_provider": step1.provider,
                "_trace_model": step1.model,
                "provider_blocks": step1.provider_blocks,
                "reasoning_content": step1.reasoning_content,
                "tool_calls": [
                    {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                    for tc in step1.tool_calls
                ],
            },
            {"role": "tool", "name": "get_quote", "tool_call_id": "toolu_p1", "content": '{"price": 1555}'},
        ]

        # Step 2 hits the same priority=0 Anthropic deployment: signed thinking blocks MUST be preserved verbatim.
        phase[0] = 2
        step2 = adapter.call_with_tools(messages=history, tools=tools)
        assert step2.content == "Anthropic pool continuation ok."

        replayed_ant_asst = [m for m in anthropic_bodies[1]["messages"] if m.get("role") == "assistant"][0]
        assert [b.get("type") for b in replayed_ant_asst["content"]] == [
            "thinking",
            "redacted_thinking",
            "text",
            "tool_use",
        ]
        assert replayed_ant_asst["content"][0]["signature"] == "sig_pool_1"
        assert replayed_ant_asst["content"][1]["data"] == "cipher_pool_1"

        # Step 3 rate-limits Anthropic so pool fails over intra-alias to priority=10 OpenAI relay:
        # OpenAI transport MUST strip thinking/redacted_thinking blocks cleanly before hitting the wire.
        phase[0] = 3
        step3 = adapter.call_with_tools(messages=history, tools=tools)
        assert step3.content == "OpenAI relay failover ok."

        assert len(openai_bodies) == 1
        replayed_oa_asst = [m for m in openai_bodies[0]["messages"] if m.get("role") == "assistant"][0]
        assert replayed_oa_asst["content"] == "Fetching quote."
        assert "reasoning_content" not in replayed_oa_asst
        assert replayed_oa_asst["tool_calls"][0]["id"] == "toolu_p1"


def test_strict_openai_azure_and_empty_reasoning_relay_never_leak_reasoning_content() -> None:
    """Strict OpenAI/Azure/Google endpoints strip reasoning_content; empty 'reasoning': '' on relays never becomes ''."""
    from src.llm.openai_transport import parse_chat_completion_stream_chunk

    # 1. Relay returning "reasoning": "" on gpt-4o (non-streaming & streaming) produces reasoning_content=None.
    parsed_empty_r = parse_chat_completion_response(
        {
            "id": "chatcmpl-empty-r",
            "model": "gpt-4o",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "reasoning": "",
                        "tool_calls": [
                            {
                                "id": "call_r0",
                                "type": "function",
                                "function": {"name": "get_quote", "arguments": '{"code":"600519"}'},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        },
        default_model="gpt-4o",
    )
    assert parsed_empty_r.choices[0].message.reasoning_content is None

    stream_empty_r = parse_chat_completion_stream_chunk(
        {
            "id": "chatcmpl-empty-r-s",
            "model": "gpt-4o",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": "hi", "reasoning": ""}}],
        },
        default_model="gpt-4o",
    )
    assert stream_empty_r is not None
    assert stream_empty_r.choices[0].delta.reasoning_content is None

    # 2. Strict endpoints (Official OpenAI, Azure OpenAI, Google OpenAI-compat) and thinking=disabled strip reasoning_content.
    history_with_rc = [
        {"role": "user", "content": "Analyze 600519"},
        {
            "role": "assistant",
            "content": "Checking.",
            "reasoning_content": "leaked upstream thought",
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "get_quote", "arguments": '{"code":"600519"}'}}
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": '{"price": 1555}'},
    ]

    official_oa = build_chat_completions_payload(
        wire_model="gpt-4o",
        messages=history_with_rc,
        provider="openai",
        endpoint_url="https://api.openai.com/v1/chat/completions",
    )
    assert "reasoning_content" not in official_oa["messages"][1]

    azure_oa = build_chat_completions_payload(
        wire_model="deepseek-r1-deploy",
        messages=history_with_rc,
        provider="azure",
        endpoint_url="https://my-resource.openai.azure.com/openai/deployments/deepseek-r1-deploy/chat/completions?api-version=2024-10-21",
        extra_body={"thinking": {"type": "enabled"}},
    )
    assert "reasoning_content" not in azure_oa["messages"][1]

    google_oa = build_chat_completions_payload(
        wire_model="gemini-4-hydrogen",
        messages=history_with_rc,
        provider="gemini",
        endpoint_url="https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    )
    assert "reasoning_content" not in google_oa["messages"][1]

    ds_disabled = build_chat_completions_payload(
        wire_model="deepseek-flash",
        messages=history_with_rc,
        provider="deepseek",
        endpoint_url="https://api.deepseek.com/v1/chat/completions",
        extra_body={"thinking": {"type": "disabled"}},
    )
    assert "reasoning_content" not in ds_disabled["messages"][1]

    # DeepSeek via compatible third-party relay (SiliconFlow / OpenRouter) STILL keeps reasoning_content.
    ds_relay = build_chat_completions_payload(
        wire_model="deepseek-ai/DeepSeek-V3.2",
        messages=history_with_rc,
        provider="openai",
        endpoint_url="https://api.siliconflow.cn/v1/chat/completions",
    )
    assert ds_relay["messages"][1]["reasoning_content"] == "leaked upstream thought"

    # Custom/self-hosted gateway model ID (e.g. local vLLM / MiniMax proxy) preserves reasoning_content,
    # while OpenAI/Claude/Gemini model families on relays still strip it.
    custom_gw = build_chat_completions_payload(
        wire_model="custom-model",
        messages=history_with_rc,
        provider="openai",
        endpoint_url="http://127.0.0.1:8000/v1/chat/completions",
    )
    assert custom_gw["messages"][1]["reasoning_content"] == "leaked upstream thought"
    relay_claude = build_chat_completions_payload(
        wire_model="anthropic/claude-sonnet-4-6",
        messages=history_with_rc,
        provider="openai",
        endpoint_url="https://relay.example.com/v1/chat/completions",
    )
    assert "reasoning_content" not in relay_claude["messages"][1]
    relay_gemini = build_chat_completions_payload(
        wire_model="google/gemini-2.5-flash",
        messages=history_with_rc,
        provider="openai",
        endpoint_url="https://relay.example.com/v1/chat/completions",
    )
    assert "reasoning_content" not in relay_gemini["messages"][1]

    # 3. E2E intra-alias failover from Anthropic (thinking block) -> Official OpenAI (api.openai.com)
    # strips reasoning_content completely on the Official OpenAI wire request.
    phase = [1]
    official_openai_bodies: List[Dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        body = json.loads(request.content.decode("utf-8"))
        if "/v1/messages" in url_str:
            if phase[0] == 1:
                return httpx.Response(
                    200,
                    json={
                        "id": "msg_ant_oa_1",
                        "role": "assistant",
                        "model": "claude-sonnet-4-6",
                        "content": [
                            {"type": "thinking", "thinking": "anthropic secret thought", "signature": "sig_oa_1"},
                            {"type": "text", "text": "Checking quote."},
                            {"type": "tool_use", "id": "call_oa_1", "name": "get_quote", "input": {"code": "600519"}},
                        ],
                        "stop_reason": "tool_use",
                        "usage": {"input_tokens": 15, "output_tokens": 10},
                    },
                )
            return httpx.Response(429, json={"error": {"type": "rate_limit_error", "message": "429"}})

        official_openai_bodies.append(body)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-official-oa",
                "model": "gpt-4o",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Official OpenAI succeeded."},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 30, "completion_tokens": 8, "total_tokens": 38},
            },
        )

    transport = create_native_transport(http_transport=httpx.MockTransport(_handler))
    cfg = Config(
        litellm_model="mixed-official-pool",
        agent_litellm_model="mixed-official-pool",
        llm_model_list=[
            {
                "model_name": "mixed-official-pool",
                "litellm_params": {
                    "model": "anthropic/claude-sonnet-4-6",
                    "api_key": "sk-ant-1",
                    "priority": 0,
                },
            },
            {
                "model_name": "mixed-official-pool",
                "litellm_params": {
                    "model": "openai/gpt-4o",
                    "api_key": "sk-oa-official",
                    "priority": 10,
                },
            },
        ],
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_quote",
                "description": "Get stock quote",
                "parameters": {"type": "object", "properties": {"code": {"type": "string"}}},
            },
        }
    ]
    with use_transport(transport):
        adapter = LLMToolAdapter(cfg)
        step1 = adapter.call_with_tools(messages=[{"role": "user", "content": "Analyze 600519"}], tools=tools)
        assert step1.reasoning_content == "anthropic secret thought"
        history = [
            {"role": "user", "content": "Analyze 600519"},
            {
                "role": "assistant",
                "content": step1.content,
                "_trace_provider": step1.provider,
                "_trace_model": step1.model,
                "provider_blocks": step1.provider_blocks,
                "reasoning_content": step1.reasoning_content,
                "tool_calls": [
                    {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                    for tc in step1.tool_calls
                ],
            },
            {"role": "tool", "name": "get_quote", "tool_call_id": "call_oa_1", "content": '{"price": 1555}'},
        ]
        phase[0] = 2
        step2 = adapter.call_with_tools(messages=history, tools=tools)
        assert step2.content == "Official OpenAI succeeded."

    assert len(official_openai_bodies) == 1
    oa_wire_asst = [m for m in official_openai_bodies[0]["messages"] if m.get("role") == "assistant"][0]
    assert oa_wire_asst["content"] == "Checking quote."
    assert "reasoning_content" not in oa_wire_asst
    assert oa_wire_asst["tool_calls"][0]["id"] == "call_oa_1"


def test_scalar_timeout_connect_cap_and_pooled_client_keepalive_limits() -> None:
    """Scalar float timeouts cap connect/pool <= 10s & write <= 30s while keeping full read; pooled clients keep warm sockets 45s."""
    from src.llm.native_engine import (
        _POOLED_CLIENT_LIMITS,
        build_attempt_httpx_timeout,
        close_pooled_clients,
        get_pooled_httpx_client,
    )

    t_120 = build_attempt_httpx_timeout(120.0, 120.0)
    assert t_120.connect == pytest.approx(10.0)
    assert t_120.pool == pytest.approx(10.0)
    assert t_120.write == pytest.approx(30.0)
    assert t_120.read == pytest.approx(120.0)

    t_600 = build_attempt_httpx_timeout(600.0, None)
    assert t_600.connect == pytest.approx(10.0)
    assert t_600.pool == pytest.approx(10.0)
    assert t_600.write == pytest.approx(30.0)
    assert t_600.read == pytest.approx(600.0)

    t_short = build_attempt_httpx_timeout(120.0, 3.5)
    assert t_short.connect == pytest.approx(3.5)
    assert t_short.pool == pytest.approx(3.5)
    assert t_short.write == pytest.approx(3.5)
    assert t_short.read == pytest.approx(3.5)

    assert _POOLED_CLIENT_LIMITS.max_keepalive_connections == 32
    assert _POOLED_CLIENT_LIMITS.max_connections == 100
    assert _POOLED_CLIENT_LIMITS.keepalive_expiry == pytest.approx(45.0)

    close_pooled_clients()
    client = get_pooled_httpx_client(trust_env=False)
    pool_obj = getattr(client._transport, "_pool", None)
    assert pool_obj is not None
    assert getattr(pool_obj, "_max_keepalive_connections", None) == 32
    assert getattr(pool_obj, "_max_connections", None) == 100
    assert getattr(pool_obj, "_keepalive_expiry", None) == pytest.approx(45.0)
