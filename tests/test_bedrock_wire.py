"""No-network protocol checks for Bedrock text, image input, tools and streaming."""

import base64
import json
import struct
import sys
from zlib import crc32

import httpx
import pytest

from src.llm.bedrock_wire import Route, Stream
from src.llm.native_types import (
    NativeAPIError,
    NativeBadRequestError,
    NativeConfigError,
    NativeIncompleteStreamError,
    NativeRateLimitError,
)
from src.llm.transport import NativeUnifiedTransport

RUNTIME = "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1"
MANTLE = "https://bedrock-mantle.us-east-1.api.aws/v1"
MANTLE_OPENAI = "https://bedrock-mantle.us-east-1.api.aws/openai/v1"


@pytest.mark.parametrize("base", [MANTLE, MANTLE_OPENAI])
@pytest.mark.parametrize(
    ("model", "expected_base"),
    [
        ("openai.gpt-5.4", MANTLE_OPENAI),
        ("openai.gpt-6.2-astra", MANTLE_OPENAI),
        ("openai.gpt-oss-20b", MANTLE),
        ("openai.gpt-oss-120b", MANTLE),
    ],
)
def test_mantle_selects_the_openai_path_per_model(
    base: str, model: str, expected_base: str
) -> None:
    for api, path in [("chat", "chat/completions"), ("responses", "responses")]:
        route = Route(base, f"{api}/{model}")
        assert route.url(False) == route.url(True) == f"{expected_base}/{path}"


@pytest.mark.parametrize(
    ("base", "api", "suffix"),
    [
        (RUNTIME, "chat", "/chat/completions"),
        (RUNTIME, "messages", "/anthropic/v1/messages"),
        (RUNTIME, "invoke", "/invoke-with-response-stream"),
        (RUNTIME, "converse", "/converse-stream"),
        (MANTLE, "chat", "/chat/completions"),
        (MANTLE, "messages", "/anthropic/v1/messages"),
    ],
)
def test_multimodal_tool_history(base, api, suffix):
    route = Route(base, f"{api}/us.anthropic.claude-haiku-4-5-20251001-v1:0")
    request = {
        "model": "unused",
        "stream": True,
        "max_tokens": 120,
        "messages": [
            {"role": "system", "content": "be concise"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Where?"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,YWJj"},
                    },
                ],
            },
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "t1",
                        "type": "function",
                        "function": {"name": "locate", "arguments": '{"city":"Paris"}'},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "t1", "content": "result"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "locate",
                    "description": "Locate a city",
                    "parameters": {"type": "object"},
                },
            }
        ],
    }
    payload = route.payload(request)
    assert route.url(True).endswith(suffix)
    for value in ["be concise", "Where?", "YWJj", "locate", "t1", "Paris", "result"]:
        assert value in json.dumps(payload)
    headers = route.headers("test-token", True)
    if api == "messages":
        assert headers["x-api-key"] == "test-token" and "Authorization" not in headers
        assert headers["anthropic-version"] == "2023-06-01"
    else:
        assert headers["Authorization"] == "Bearer test-token"
    if api in {"converse", "invoke"}:
        assert "model" not in payload and "stream" not in payload


def test_arn_and_api_selection():
    profile = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/my-profile:0"
    assert (
        Route(RUNTIME, "converse/" + profile)
        .url(False)
        .endswith("profile%2Fmy-profile%3A0/converse")
    )
    assert (
        Route(MANTLE_OPENAI, "responses/model")
        .url(False)
        .endswith("/openai/v1/responses")
    )
    with pytest.raises(ValueError):
        Route(MANTLE, "invoke/anthropic.claude-haiku-4-5")
    for host in [
        "http://example.org",
        RUNTIME.replace(".amazonaws.com", ".amazonaws.com.evil.test"),
        MANTLE + "/../bad",
    ]:
        with pytest.raises(ValueError):
            Route(host, "chat/test")


@pytest.mark.parametrize(
    "model",
    [
        "us.openai.gpt-oss-20b-1:0",
        "us.anthropic.other-v1:0",
        "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/abc123def456",
        "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.openai.gpt-oss-20b-1:0",
        "arn:aws:bedrock:us-east-1:123456789012:inference-profile/team-amazon.nova-lite",
    ],
)
def test_invoke_rejects_unknown_model_families_without_disabling_converse(model):
    with pytest.raises(ValueError, match="Claude or Nova.*Converse"):
        Route(RUNTIME, "invoke/" + model)
    route = Route(RUNTIME, "converse/" + model)
    assert route.model == model
    assert route.payload({"messages": [{"role": "user", "content": "Hi"}]}) == {
        "messages": [{"role": "user", "content": [{"text": "Hi"}]}],
    }


def test_invoke_claude_profile_uses_anthropic_messages():
    profile = (
        "arn:aws:bedrock:us-east-1:123456789012:inference-profile/"
        "global.anthropic.claude-haiku-4-5-20251001-v1:0"
    )
    route = Route(RUNTIME, "invoke/" + profile)
    message = {"role": "user", "content": "Hi"}
    assert route.model == profile
    assert route.payload({"messages": [message], "max_completion_tokens": 8}) == {
        "anthropic_version": "bedrock-2023-05-31",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "Hi"}]}],
        "max_tokens": 8,
    }


@pytest.mark.parametrize(
    "model",
    [
        "amazon.nova-lite-v1:0",
        "arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-lite-v1:0",
        "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.amazon.nova-lite-v1:0",
    ],
)
def test_invoke_nova_uses_messages_v1(model):
    route = Route(RUNTIME, "invoke/" + model)
    message = {"role": "user", "content": "Hi"}
    assert route.model == model
    assert route.payload({"messages": [message], "max_completion_tokens": 8}) == {
        "schemaVersion": "messages-v1",
        "messages": [{"role": "user", "content": [{"text": "Hi"}]}],
        "inferenceConfig": {"maxTokens": 8},
    }


def _frame(kind, payload):
    def field(k, v):
        return bytes([len(k)]) + k + b"\x07" + struct.pack(">H", len(v)) + v

    headers = field(b":message-type", b"event") + field(b":event-type", kind.encode())
    data = json.dumps(payload).encode()
    prelude = struct.pack(">II", 16 + len(headers) + len(data), len(headers))
    message = prelude + struct.pack(">I", crc32(prelude)) + headers + data
    return message + struct.pack(">I", crc32(message))


@pytest.mark.parametrize("api", ["converse", "invoke", "messages", "chat"])
def test_stream_handles_arbitrary_network_boundaries(api):
    if api in {"converse", "invoke"}:
        pytest.importorskip("botocore.eventstream")
    route = Route(RUNTIME, api + "/us.anthropic.claude-example")
    if api == "converse":
        data = _frame("contentBlockDelta", {"delta": {"text": "你好"}})
        data += _frame("messageStop", {"stopReason": "end_turn"})
    else:
        events = [
            {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "你好"},
            },
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ]
        if api == "chat":
            events = [
                {"choices": [{"delta": {"content": "你好"}, "finish_reason": "stop"}]}
            ]
        if api == "invoke":
            data = b"".join(
                _frame(
                    "chunk",
                    {"bytes": base64.b64encode(json.dumps(e).encode()).decode()},
                )
                for e in events
            )
        else:
            data = b"".join(
                b"data: " + json.dumps(e, ensure_ascii=False).encode() + b"\r\n\r\n"
                for e in events
            )
    chunks = list(Stream(route).decode(data[n:n + 1] for n in range(len(data))))
    assert chunks[0]["choices"][0]["delta"]["content"] == "你好"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    with pytest.raises(NativeIncompleteStreamError, match="before its final event"):
        list(Stream(route).decode([]))


def _sse(*events):
    return [f"data: {json.dumps(event)}\n\n".encode() for event in events]


@pytest.mark.parametrize("reason", [
    "malformed_tool_use", "malformed_model_output", "guardrail_intervened", "content_filtered", "refusal",
])
def test_converse_stream_rejects_abnormal_stop_before_tool_emission(reason):
    pytest.importorskip("botocore.eventstream")
    route = Route(RUNTIME, "converse/us.amazon.nova-lite-v1:0")
    frames = [
        _frame("contentBlockStart", {"start": {"toolUse": {"toolUseId": "t1", "name": "ping"}}}),
        _frame("contentBlockDelta", {"delta": {"toolUse": {"input": "{}"}}}),
        _frame("messageStop", {"stopReason": reason}),
    ]
    with pytest.raises(NativeAPIError) as caught:
        for chunk in Stream(route).decode(frames):
            assert not chunk["choices"][0]["delta"].get("tool_calls")
    assert caught.value.error_code == reason


@pytest.mark.parametrize("api", ["messages", "invoke"])
def test_claude_stream_replays_signed_blocks_after_tool_stop(api, monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    model = f"bedrock/{api}/us.anthropic.claude-haiku-4-5-20251001-v1:0"
    blocks = [
        {"type": "thinking", "thinking": "fixture", "signature": "signed"},
        {"type": "redacted_thinking", "data": "opaque"},
        {"type": "tool_use", "id": "t1", "name": "ping", "input": {"n": 7}},
    ]
    events = [
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "fixture"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "ned"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": blocks[1]},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2, "content_block": {**blocks[2], "input": {}}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"n":7}'}},
        {"type": "content_block_stop", "index": 2},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
        {"type": "message_stop"},
    ]
    if api == "invoke":
        pytest.importorskip("botocore.eventstream")
        data = b"".join(_frame("chunk", {"bytes": base64.b64encode(json.dumps(e).encode()).decode()}) for e in events)
    else:
        data = b"".join(_sse(*events))
    http = httpx.MockTransport(lambda _: httpx.Response(200, content=data))
    stream = NativeUnifiedTransport(http_transport=http).completion(
        model=model, api_key="fixture", messages=[{"role": "user", "content": "Hi"}], stream=True,
    )
    choices = [chunk.choices[0] for chunk in stream if chunk.choices]
    assert choices[-1].finish_reason == "tool_calls"
    assert [b for c in choices for b in c.delta.provider_blocks or []] == blocks
    assert not any(c.delta.content for c in choices)
    assert len([t for c in choices for t in c.delta.tool_calls or []]) == 1


@pytest.mark.parametrize("answer,expected,finish", [
    ("<reasoning>partial", "<reasoning>partial", "length"),
    ("<reasoning>x</reas", "<reasoning>x</reas", "length"),
    ("<reas", "<reas", "length"),
    ("<reasoning>one</reasoning> <reasoning>two</reasoning>\nOK <reasoning>literal</reasoning>",
     "OK <reasoning>literal</reasoning>", "stop"),
    ("<reasoning>one</reasoning><reasoning>partial", "<reasoning>partial", "length"),
])
def test_reasoning_parity_across_complete_and_streamed_chat(answer, expected, finish):
    route = Route(RUNTIME, "chat/openai.gpt-oss-20b-1:0")
    reply = route.completion({"choices": [{"message": {"content": answer}}]})
    assert reply["choices"][0]["message"]["content"] == expected
    events = [{"choices": [{"delta": {"content": ch}}]} for ch in answer]
    with pytest.raises(NativeIncompleteStreamError):
        list(Stream(route).decode(_sse(*events)))
    events.append({"choices": [{"delta": {}, "finish_reason": finish}]})
    choices = [c["choices"][0] for c in Stream(route).decode(_sse(*events))]
    assert "".join(c["delta"].get("content", "") for c in choices) == expected
    assert choices[-1]["finish_reason"] == finish


def test_multiline_chat_and_typed_stream_error():
    route = Route(MANTLE, "chat/openai.gpt-oss-20b")
    lines = [b'data: {"choices":\n', b'data: [{"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\n']
    assert next(Stream(route).decode(lines))["choices"][0]["delta"]["content"] == "OK"
    with pytest.raises(NativeRateLimitError) as exc:
        list(Stream(route).decode(_sse({"error": {"type": "rate_limit_error", "message": "key-fixture"}}),
                                  secrets=["key-fixture"]))
    assert "key-fixture" not in str(exc.value)


def test_stream_tools_require_complete_arguments_and_terminal_event():
    route = Route(MANTLE, "chat/openai.gpt-oss-20b")
    def fragment(index, args):
        return {"choices": [{"delta": {"tool_calls": [{
            "id": f"id{index}", "index": index, "function": {"name": "lookup", "arguments": args},
        }]}}]}
    finish = {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}
    first = fragment(0, '{"n":')
    with pytest.raises(NativeIncompleteStreamError):
        list(Stream(route).decode(_sse(first) + [b"data: [DONE]\n\n"]))
    with pytest.raises(NativeIncompleteStreamError):
        list(Stream(route).decode(_sse(first, finish)))
    last = {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "2}"}}]}}]}
    chunks = list(Stream(route).decode(_sse(first, fragment(1, "{}"), last, finish)))
    calls = chunks[0]["choices"][0]["delta"]["tool_calls"]
    assert [(c["index"], c["id"], json.loads(c["function"]["arguments"])) for c in calls] == [
        (0, "id0", {"n": 2}), (1, "id1", {}),
    ]
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"


def test_parameterless_messages_tool_and_cache_accounting():
    route = Route(MANTLE, "messages/anthropic.claude-haiku-4-5")
    usage = {"input_tokens": 2, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 4}
    events = _sse(
        {"type": "message_start", "message": {"usage": usage}},
        {"type": "content_block_start", "index": 1,
         "content_block": {"type": "tool_use", "name": "ping", "id": "a", "input": {}}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 1}},
        {"type": "message_stop"},
    )
    chunks = list(Stream(route).decode(events))
    assert chunks[0]["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"] == "{}"
    regular = route.completion({"content": [], "stop_reason": "end_turn", "usage": {**usage, "output_tokens": 1}})
    assert chunks[-1]["usage"] == regular["usage"]
    assert regular["usage"]["cache_read_tokens"] == 20
    assert regular["usage"]["cache_write_tokens"] == 4
    assert regular["usage"]["total_tokens"] == 27


def test_converse_usage_arrives_after_stop():
    pytest.importorskip("botocore.eventstream")
    route = Route(RUNTIME, "converse/us.amazon.nova-lite-v1:0")
    usage = {"inputTokens": 2, "outputTokens": 1, "cacheReadInputTokens": 20, "cacheWriteInputTokens": 4}
    chunks = list(Stream(route).decode([
        _frame("messageStop", {"stopReason": "end_turn"}), _frame("metadata", {"usage": usage}),
    ]))
    assert chunks[-1]["usage"]["cache_read_tokens"] == 20
    assert chunks[-1]["usage"]["cache_write_tokens"] == 4
    assert chunks[-1]["usage"]["total_tokens"] == 27


@pytest.mark.parametrize("target", ["messages/anthropic.claude-haiku-4-5", "invoke/us.anthropic.claude-haiku-4-5",
                                    "converse/us.anthropic.claude-haiku-4-5", "invoke/us.amazon.nova-lite-v1:0"])
def test_sampling_and_structured_output(target):
    route = Route(RUNTIME, target)
    chat = {"messages": [{"role": "user", "content": "Hi"}], "temperature": 0, "top_p": 0.7}
    body = route.payload(chat)
    params = body.get("inferenceConfig", body)
    assert params["temperature"] == 0
    assert params.get("topP", params.get("top_p")) == 0.7
    with pytest.raises(NativeBadRequestError, match="response_format"):
        route.payload({**chat, "response_format": {"type": "json_object"}})
    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    fmt = {"type": "json_schema", "json_schema": {"name": "result", "schema": schema}}
    if route.nova:
        with pytest.raises(NativeBadRequestError):
            route.payload({**chat, "response_format": fmt})
    elif route.api == "converse":
        data = route.payload({**chat, "response_format": fmt})["outputConfig"]["textFormat"]["structure"]
        assert json.loads(data["jsonSchema"]["schema"]) == schema
    else:
        assert route.payload({**chat, "response_format": fmt})["output_config"]["format"]["schema"] == schema


def test_explicit_responses_rejects_a_conflicting_model_prefix():
    with pytest.raises(NativeConfigError, match="api_surface=responses"):
        Route(MANTLE, "messages/anthropic.claude-example", responses=True)


def test_only_binary_streams_need_botocore_for_api_keys(monkeypatch):
    monkeypatch.setitem(sys.modules, "botocore.eventstream", None)
    for api in ("chat", "responses", "messages"):
        Stream(Route(RUNTIME, f"{api}/example"))
    for api in ("converse", "invoke"):
        with pytest.raises(NativeConfigError, match="pip install.*botocore"):
            Stream(Route(RUNTIME, f"{api}/us.anthropic.claude-example"))
