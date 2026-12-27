"""Regression coverage through public settings, Agent routing and recorded Bedrock requests."""

import json
import os
import sys
from unittest.mock import patch

import httpx
import pytest
import requests

from src.agent.litellm_route_resolution import can_auto_enable_agent_for_config
from src.agent.llm_adapter import LLMToolAdapter
from src.agent.runner import run_agent_loop
from src.agent.tools.registry import ToolDefinition, ToolRegistry
from src.config import Config
from src.core.config_manager import ConfigManager
from src.llm.native_types import NativeAPIError, NativeConfigError
from src.llm.transport import NativeUnifiedRouter, NativeUnifiedTransport, use_transport
from src.llm.usage import normalize_litellm_usage
from src.services.system_config_service import SystemConfigService

MANTLE = "https://bedrock-mantle.us-east-1.api.aws"
RUNTIME = "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1"
GPT = "bedrock_mantle/openai.gpt-5.4"
OSS = "bedrock_mantle/openai.gpt-oss-20b"
MESSAGES = [{"role": "user", "content": "Hi"}]


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path):
    path = tmp_path / ".env"
    with patch.dict(os.environ, {"ENV_FILE": str(path), "AWS_EC2_METADATA_DISABLED": "true"}, clear=True):
        yield


@pytest.fixture
def service(tmp_path):
    return SystemConfigService(manager=ConfigManager(env_path=tmp_path / ".env"))


def _items(**values):
    return [{"key": key, "value": value} for key, value in values.items()]


def _chat(text="OK"):
    return httpx.Response(
        200, json={"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}
    )


@pytest.mark.parametrize("base", [MANTLE + "/v1", MANTLE + "/openai/v1"])
@pytest.mark.parametrize("surface", ["chat_completions", "responses"])
def test_discover_save_and_switch_mantle_models(service, tmp_path, base, surface):
    catalog = requests.Response()
    catalog.status_code = 200
    catalog._content = json.dumps(
        {
            "data": [
                {"id": model}
                for model in (
                    "openai.gpt-5.4",
                    "openai.gpt-oss-20b",
                    "anthropic.claude-haiku-4-5",
                )
            ]
        }
    ).encode()
    args: dict = {"name": "custom", "protocol": "openai", "base_url": base, "api_key": "channel-key"}
    with patch("requests.get", return_value=catalog) as get:
        listing = service.discover_llm_channel_models(**args)
    assert get.call_args.args[0] == MANTLE + "/v1/models"
    assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer channel-key"
    assert listing["models"] == [GPT, OSS, "bedrock_mantle/messages/anthropic.claude-haiku-4-5"]
    primary, fallback = listing["models"][:2]
    items = _items(
        LLM_CHANNELS="custom",
        LLM_CUSTOM_BASE_URL=base,
        LLM_CUSTOM_PROTOCOL="openai",
        LLM_CUSTOM_MODELS=f"{primary},{fallback}",
        LLM_CUSTOM_API_KEY="channel-key",
        LLM_CUSTOM_API_SURFACE=surface,
        LITELLM_MODEL=primary,
        LITELLM_FALLBACK_MODELS=fallback,
    )
    for _ in range(2):
        service.update(service.get_config()["config_version"], items, reload_now=False)
        service = SystemConfigService(manager=ConfigManager(env_path=tmp_path / ".env"))
    cfg = Config._load_from_env()
    assert [e["model_name"] for e in cfg.llm_model_list] == [primary, fallback]
    calls = []

    def handler(request):
        model = json.loads(request.content)["model"]
        calls.append((str(request.url), model))
        assert request.headers["authorization"] == "Bearer channel-key"
        if surface == "responses":
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {"type": "message", "content": [{"type": "output_text", "text": "OK"}]},
                    ],
                },
            )
        return _chat()

    http = httpx.MockTransport(handler)
    router = NativeUnifiedRouter(model_list=cfg.llm_model_list, http_transport=http)
    with use_transport(NativeUnifiedTransport(http_transport=http)):
        for model in (primary, fallback, primary):
            assert service.test_llm_channel(**args, models=[model], api_surface=surface)["success"]
            assert router.completion(model=model, messages=MESSAGES).choices[0].message.content == "OK"
            path = "/openai/v1" if model == primary else "/v1"
            path += "/responses" if surface == "responses" else "/chat/completions"
            assert calls[-2:] == [(MANTLE + path, model.split("/", 1)[1])] * 2


@pytest.mark.parametrize("model", ["bedrock/openai.gpt-oss-20b-1:0", GPT])
def test_agent_accepts_operator_iam_and_key_but_not_missing_credentials(model):
    os.environ.update(AWS_REGION="us-east-1", LITELLM_MODEL=model, AGENT_SKILLS="bull_trend")
    assert not can_auto_enable_agent_for_config(Config._load_from_env())
    for auth in ({"BEDROCK_USE_AWS_CREDENTIALS": "true"}, {"AWS_BEARER_TOKEN_BEDROCK": "test-key"}):
        with patch.dict(os.environ, auth):
            assert can_auto_enable_agent_for_config(Config._load_from_env())


def test_smoke_uses_draft_region_and_key_and_restores_runtime(service):
    os.environ.update(AWS_REGION="us-east-1", LITELLM_MODEL=GPT, BEDROCK_USE_AWS_CREDENTIALS="true")
    requests_sent = []

    def handler(request):
        requests_sent.append(request)
        return _chat("DSA_GENERATION_BACKEND_SMOKE_OK")

    with use_transport(NativeUnifiedTransport(http_transport=httpx.MockTransport(handler))):
        draft = _items(AWS_REGION="us-west-2", AWS_BEARER_TOKEN_BEDROCK="new-key", BEDROCK_USE_AWS_CREDENTIALS="false")
        assert service.test_generation_backend(mode="text", items=draft)["success"]
        os.environ["AWS_BEARER_TOKEN_BEDROCK"] = "old-key"
        assert service.test_generation_backend(mode="text")["success"]
        disabled = _items(AWS_BEARER_TOKEN_BEDROCK="", BEDROCK_USE_AWS_CREDENTIALS="false")
        assert not service.test_generation_backend(mode="text", items=disabled)["success"]
        os.environ["BEDROCK_USE_AWS_CREDENTIALS"] = "false"
        unauthorized = _items(AWS_BEARER_TOKEN_BEDROCK="", BEDROCK_USE_AWS_CREDENTIALS="true")
        assert not service.test_generation_backend(mode="text", items=unauthorized)["success"]
    assert [(r.url.host, r.headers["authorization"]) for r in requests_sent] == [
        ("bedrock-mantle.us-west-2.api.aws", "Bearer new-key"),
        ("bedrock-mantle.us-east-1.api.aws", "Bearer old-key"),
    ]


def test_operator_profile_switch_and_bearer_precedence(tmp_path):
    pytest.importorskip("botocore")
    credentials = tmp_path / "credentials"
    credentials.write_text(
        "".join(
            f"[{name}]\naws_access_key_id = {name}\naws_secret_access_key = synthetic\n" for name in ("first", "second")
        )
    )
    os.environ.update(
        AWS_CONFIG_FILE=str(tmp_path / "config"),
        AWS_SHARED_CREDENTIALS_FILE=str(credentials),
        AWS_REGION="us-east-1",
        BEDROCK_USE_AWS_CREDENTIALS="true",
    )
    headers = []

    def handler(request):
        headers.append(request.headers["authorization"])
        return _chat()

    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(handler))
    for name in ("first", "second"):
        os.environ["AWS_PROFILE"] = name
        transport.completion(model=GPT, messages=MESSAGES)
        assert f"Credential={name}/" in headers[-1]
    os.environ.update(AWS_PROFILE="absent", AWS_BEARER_TOKEN_BEDROCK="channel-key")
    transport.completion(model=GPT, messages=MESSAGES)
    assert headers[-1] == "Bearer channel-key"


def test_masked_bedrock_key_can_be_rotated_and_cleared(service, tmp_path):
    for value, expected in [
        ("first-secret", "first-secret"),
        ("******", "first-secret"),
        ("second-secret", "second-secret"),
        ("", ""),
    ]:
        service.update(service.get_config()["config_version"], _items(AWS_BEARER_TOKEN_BEDROCK=value), reload_now=False)
        manager = ConfigManager(env_path=tmp_path / ".env")
        assert manager.read_config_map().get("AWS_BEARER_TOKEN_BEDROCK", "") == expected
        payload = SystemConfigService(manager=manager).get_config(include_schema=False)
        item = next(x for x in payload["items"] if x["key"] == "AWS_BEARER_TOKEN_BEDROCK")
        assert item["value"] == ("******" if expected else "")
        assert item["is_masked"] == bool(expected)


@pytest.mark.parametrize(
    "base,model",
    [
        (MANTLE + "/v1", "bedrock_mantle/converse/us.amazon.nova-lite-v1:0"),
        (RUNTIME, "bedrock/invoke/openai.gpt-oss-20b-1:0"),
    ],
)
def test_reject_invalid_bedrock_before_smoke_or_save(service, base, model):
    os.environ.update(AWS_REGION="us-east-1", LITELLM_MODEL=model, AWS_BEARER_TOKEN_BEDROCK="test-key")
    assert not service.get_generation_backend_status()["primary"]["available"]
    primary = next(x for x in service.get_setup_status()["checks"] if x["key"] == "llm_primary")
    assert primary["status"] == "needs_action"
    assert not service.validate(items=_items(LITELLM_MODEL=model))["valid"]
    result = service.validate(
        items=_items(
            LLM_CHANNELS="custom",
            LLM_CUSTOM_PROTOCOL="openai",
            LLM_CUSTOM_MODELS=model,
            LLM_CUSTOM_API_KEY="channel-key",
            LLM_CUSTOM_BASE_URL=base,
            LITELLM_MODEL=model,
        )
    )
    assert not result["valid"]
    assert "endpoint_surface_mismatch" in {i["code"] for i in result["issues"]}


def test_empty_channel_does_not_fall_back_to_direct_iam(service):
    os.environ.update(
        AWS_REGION="us-east-1",
        BEDROCK_USE_AWS_CREDENTIALS="true",
        LITELLM_MODEL=GPT,
        LLM_CHANNELS="custom",
        LLM_CUSTOM_MODELS=GPT,
        LLM_CUSTOM_BASE_URL=MANTLE + "/v1",
        LLM_CUSTOM_PROTOCOL="openai",
        LLM_CUSTOM_API_SURFACE="responses",
    )
    assert not service.get_generation_backend_status()["primary"]["available"]
    cfg = Config._load_from_env()
    assert cfg.llm_channel_config_issues
    router = NativeUnifiedRouter(
        model_list=cfg.llm_model_list,
        http_transport=httpx.MockTransport(lambda _: pytest.fail("sent without channel key")),
    )
    with pytest.raises(NativeConfigError, match="channel key"):
        router.completion(model=GPT, messages=MESSAGES)


@pytest.mark.parametrize("problem", ["incompatible", "conflict", "invalid_surface", "missing_key"])
@pytest.mark.parametrize("ambient_key", ["ambient", ""])
def test_rejected_channel_never_becomes_a_direct_agent_request(service, problem, ambient_key):
    os.environ.update(
        AWS_REGION="us-east-1", AWS_BEARER_TOKEN_BEDROCK=ambient_key, BEDROCK_USE_AWS_CREDENTIALS="true",
        AWS_ACCESS_KEY_ID="synthetic", AWS_SECRET_ACCESS_KEY="synthetic",
        LITELLM_MODEL=OSS, LLM_CHANNELS="custom", LLM_CUSTOM_PROTOCOL="openai",
        LLM_CUSTOM_MODELS=OSS, LLM_CUSTOM_API_SURFACE="responses", LLM_CUSTOM_API_KEY="channel",
        LLM_CUSTOM_BASE_URL="https://bedrock-mantle.us-west-2.api.aws/v1",
    )
    if problem == "incompatible":
        os.environ["LLM_CUSTOM_MODELS"] += ",bedrock_mantle/messages/anthropic.claude-haiku-4-5"
    elif problem == "conflict":
        os.environ.update(
            LLM_CHANNELS="custom,other", LLM_OTHER_MODELS=OSS, LLM_OTHER_PROTOCOL="openai",
            LLM_OTHER_BASE_URL=MANTLE + "/v1", LLM_OTHER_API_KEY="other", LLM_OTHER_API_SURFACE="chat_completions",
        )
    elif problem == "invalid_surface":
        os.environ["LLM_CUSTOM_API_SURFACE"] = "unknown"
    else:
        del os.environ["LLM_CUSTOM_API_KEY"]

    cfg = Config._load_from_env()
    assert cfg.llm_channel_config_issues
    http = httpx.MockTransport(lambda _: pytest.fail("rejected alias reached AWS"))
    with use_transport(NativeUnifiedTransport(http_transport=http)):
        assert LLMToolAdapter(config=cfg).call_completion(MESSAGES).provider == "error"
    assert not service.get_generation_backend_status()["primary"]["available"]


def test_rejected_channel_keeps_independent_agent_fallback():
    os.environ.update(
        AWS_REGION="us-east-1", AWS_BEARER_TOKEN_BEDROCK="ambient", LITELLM_MODEL=OSS,
        LITELLM_FALLBACK_MODELS=GPT, LLM_CHANNELS="custom", LLM_CUSTOM_PROTOCOL="openai",
        LLM_CUSTOM_MODELS=OSS, LLM_CUSTOM_API_SURFACE="invalid", LLM_CUSTOM_API_KEY="channel",
        LLM_CUSTOM_BASE_URL="https://bedrock-mantle.us-west-2.api.aws/v1",
    )
    calls = []

    def handler(request):
        calls.append(json.loads(request.content)["model"])
        return _chat()

    with use_transport(NativeUnifiedTransport(http_transport=httpx.MockTransport(handler))):
        assert LLMToolAdapter(config=Config._load_from_env()).call_completion(MESSAGES).content == "OK"
    assert calls == ["openai.gpt-5.4"]


@pytest.mark.parametrize("model", [OSS, "bedrock/openai.gpt-oss-20b-1:0"])
def test_draft_channel_key_requires_explicit_region_endpoint(service, model):
    os.environ.update(AWS_REGION="us-east-1", AWS_BEARER_TOKEN_BEDROCK="ambient")
    http = httpx.MockTransport(lambda _: pytest.fail("draft inherited the host region"))
    with use_transport(NativeUnifiedTransport(http_transport=http)):
        result = service.test_llm_channel(
            name="custom", protocol="openai", base_url="", models=[model], api_key="draft",
        )
    assert not result["success"]
    assert result["details"]["issue_code"] == "missing_base_url"


@pytest.mark.parametrize("size", ["20b", "120b"])
@pytest.mark.parametrize("explicit", [True, False])
def test_runtime_gpt_oss_responses_rejected_at_every_entry(service, size, explicit):
    target = f"openai.gpt-oss-{size}-1:0"
    model = "bedrock/" + ("" if explicit else "responses/") + target
    surface = "responses" if explicit else "chat_completions"
    env = dict(
        LITELLM_MODEL=model, LLM_CHANNELS="custom", LLM_CUSTOM_MODELS=model, LLM_CUSTOM_PROTOCOL="openai",
        LLM_CUSTOM_BASE_URL=RUNTIME, LLM_CUSTOM_API_SURFACE=surface, LLM_CUSTOM_API_KEY="channel",
    )
    os.environ.update(AWS_REGION="us-east-1", AWS_BEARER_TOKEN_BEDROCK="ambient")
    assert not service.validate(items=_items(**env))["valid"]
    if not explicit:
        assert not service.validate(items=_items(LITELLM_MODEL=model))["valid"]
    os.environ.update(env)
    assert not service.get_generation_backend_status()["primary"]["available"]
    http = httpx.MockTransport(lambda _: pytest.fail("unsupported Runtime Responses request sent"))
    with use_transport(NativeUnifiedTransport(http_transport=http)):
        probe = service.test_llm_channel(
            name="custom", protocol="openai", base_url=RUNTIME, api_surface=surface, models=[model], api_key="key",
        )
        assert not probe["success"] and "Mantle" in probe["error"]
        router = NativeUnifiedRouter(model_list=Config._load_from_env().llm_model_list, http_transport=http)
        for stream in (False, True):
            with pytest.raises(NativeConfigError, match="Mantle"):
                reply = router.completion(model=model, messages=MESSAGES, stream=stream)
                if stream:
                    list(reply)


@pytest.mark.parametrize("reason", [
    "malformed_tool_use", "malformed_model_output", "guardrail_intervened", "content_filtered", "refusal",
])
def test_converse_failure_cannot_execute_agent_tool(reason):
    model = "bedrock/converse/us.amazon.nova-lite-v1:0"
    os.environ.update(AWS_REGION="us-east-1", AWS_BEARER_TOKEN_BEDROCK="key", LITELLM_MODEL=model)
    calls = []
    registry = ToolRegistry()
    registry.register(ToolDefinition("ping", "Ping", [], lambda: calls.append("ping") or "done"))

    def handler(_request):
        tool = {"toolUse": {"name": "ping", "toolUseId": "t1", "input": {}}}
        return httpx.Response(200, json={
            "stopReason": reason, "output": {"message": {"role": "assistant", "content": [tool]}},
        })

    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(handler))
    with use_transport(transport):
        result = run_agent_loop(
            messages=list(MESSAGES), tool_registry=registry,
            llm_adapter=LLMToolAdapter(config=Config._load_from_env()), max_steps=1,
        )
    assert not calls and not result.success
    with pytest.raises(NativeAPIError) as caught:
        transport.completion(model=model, messages=MESSAGES)
    assert caught.value.error_code == reason


@pytest.mark.parametrize("model", [
    "bedrock/messages/us.anthropic.claude-haiku-4-5-20251001-v1:0",
    "bedrock/invoke/us.anthropic.claude-haiku-4-5-20251001-v1:0",
    "bedrock_mantle/messages/anthropic.claude-haiku-4-5",
])
def test_claude_thinking_tool_turn_preserves_order_and_signature(model):
    os.environ.update(AWS_REGION="us-east-1", AWS_BEARER_TOKEN_BEDROCK="key", LITELLM_MODEL=model)
    blocks = [
        {"type": "thinking", "thinking": "fixture", "signature": "signed"},
        {"type": "redacted_thinking", "data": "opaque"},
        {"type": "tool_use", "id": "t1", "name": "ping", "input": {}},
        {"type": "text", "text": "Checking"},
    ]
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(200, json={"stop_reason": "tool_use", "content": blocks})
        return httpx.Response(200, json={"stop_reason": "end_turn", "content": [{"type": "text", "text": "OK"}]})

    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(handler))
    tools = [{"type": "function", "function": {"name": "ping", "parameters": {"type": "object"}}}]
    params = dict(model=model, tools=tools, max_tokens=2048, reasoning_effort="low")
    with use_transport(transport):
        reply = transport.completion(messages=MESSAGES, **params)
        message = reply.choices[0].message
        assert message.content == "Checking" and message.provider_blocks == blocks
        result = {"role": "tool", "tool_call_id": "t1", "content": "done"}
        transport.completion(messages=[*MESSAGES, message.model_dump(), result], **params)
        adapter = LLMToolAdapter(config=Config._load_from_env())
        history = [*MESSAGES, {
            "role": "assistant", "content": message.content, "provider_blocks": message.provider_blocks,
            "tool_calls": [{"id": "t1", "name": "ping", "arguments": {}}],
            "_trace_provider": model.partition("/")[0], "_trace_model": model,
        }, result]
        assert adapter.call_completion(history, tools=tools).content == "OK"
    assert bodies[0]["thinking"]["type"] == "enabled"
    assert len(bodies) == 3
    for body in bodies[1:]:
        assert body["messages"][1]["content"] == blocks
        assert body["messages"][2]["content"][0]["tool_use_id"] == "t1"


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("stream", [False, True])
def test_responses_replays_reasoning_and_final_tool_arguments(explicit, stream):
    os.environ.update(AWS_REGION="us-east-1", AWS_BEARER_TOKEN_BEDROCK="test-key")
    model = GPT if explicit else "bedrock_mantle/responses/openai.gpt-5.4"
    surface = {"api_surface": "responses"} if explicit else {}
    reasoning = {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque-fixture", "summary": []}
    tool = {"type": "function_call", "id": "fc_1", "call_id": "call_a", "name": "lookup", "arguments": '{"n":5}'}
    reply = {
        "id": "resp_1",
        "status": "completed",
        "output": [reasoning, tool],
        "usage": {"input_tokens": 9, "output_tokens": 5, "input_tokens_details": {"cached_tokens": 7}},
    }
    bodies = []

    def handler(request):
        assert str(request.url) == MANTLE + "/openai/v1/responses"
        bodies.append(json.loads(request.content))
        if not stream:
            return httpx.Response(200, json=reply)
        events = [
            {"type": "response.output_item.done", "output_index": 0, "item": reasoning},
            {"type": "response.output_item.added", "output_index": 1, "item": {**tool, "arguments": ""}},
            {
                "type": "response.function_call_arguments.done",
                "output_index": 1,
                "item_id": "fc_1",
                "arguments": tool["arguments"],
            },
            {"type": "response.completed", "response": reply},
        ]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text="".join(f"data: {json.dumps(event)}\n\n" for event in events),
        )

    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(handler))
    result = transport.completion(
        model=model,
        messages=MESSAGES,
        max_tokens=8,
        temperature=0,
        top_p=0.8,
        reasoning_effort="low",
        stream=stream,
        **surface,
    )
    if stream:
        chunks = list(result)
        assert "opaque-fixture" in repr(chunks)
        assert (
            "".join(
                tc.function.arguments or ""
                for chunk in chunks
                for c in chunk.choices
                for tc in c.delta.tool_calls or []
            )
            == tool["arguments"]
        )
        assert any(chunk.usage and chunk.usage.prompt_tokens_details == {"cached_tokens": 7} for chunk in chunks)
    else:
        message = result.choices[0].message
        assert message.provider_blocks[0] == reasoning
        assert result.usage.prompt_tokens_details == {"cached_tokens": 7}
        assert normalize_litellm_usage(result.usage, model=model)["normalized_cache_read_tokens"] == 7
        transport.completion(
            model=model,
            messages=[*MESSAGES, message.model_dump(), {"role": "tool", "tool_call_id": "call_a", "content": "done"}],
            **surface,
        )
        assert bodies[1]["input"][1] == reasoning
        assert bodies[1]["input"][-1]["call_id"] == "call_a"
    body = bodies[0]
    assert body["store"] is False and body["include"] == ["reasoning.encrypted_content"]
    assert body["temperature"] == 0 and body["top_p"] == 0.8
    assert body["max_output_tokens"] == 8 and body["reasoning"] == {"effort": "low"}


@pytest.mark.parametrize(
    "model", ["bedrock/converse/us.amazon.nova-lite-v1:0", "bedrock_mantle/messages/anthropic.claude-haiku-4-5"]
)
def test_usage_reaches_prompt_cache_telemetry(model):
    os.environ.update(AWS_REGION="us-east-1", AWS_BEARER_TOKEN_BEDROCK="test-key")

    def handler(request):
        if request.url.path.endswith("/converse"):
            return httpx.Response(
                200,
                json={
                    "output": {"message": {"content": [{"text": "OK"}]}},
                    "stopReason": "end_turn",
                    "usage": {
                        "inputTokens": 2,
                        "outputTokens": 1,
                        "cacheReadInputTokens": 20,
                        "cacheWriteInputTokens": 4,
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": "OK"}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 2,
                    "output_tokens": 1,
                    "cache_read_input_tokens": 20,
                    "cache_creation_input_tokens": 4,
                },
            },
        )

    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(handler))
    reply = transport.completion(model=model, messages=MESSAGES)
    usage = normalize_litellm_usage(reply.usage, model=model)
    assert usage["normalized_cache_read_tokens"] == 20
    assert usage["normalized_cache_write_tokens"] == 4
    assert usage["normalized_uncached_input_tokens"] == 2
    assert usage["normalized_total_tokens"] == 27


def test_screening_falls_back_from_unsupported_json_mode_before_http():
    from src.services.screening.ranker import _call_llm

    model = "bedrock/messages/us.anthropic.claude-haiku-4-5-20251001-v1:0"
    os.environ.update(AWS_REGION="us-east-1", AWS_BEARER_TOKEN_BEDROCK="test-key")
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": '{"status":"ok"}'}],
                "stop_reason": "end_turn",
            },
        )

    with use_transport(NativeUnifiedTransport(http_transport=httpx.MockTransport(handler))):
        assert _call_llm("Reply with JSON", "", model, "", temperature=0) == '{"status":"ok"}'
    [request] = calls
    assert request.url.path == "/anthropic/v1/messages"
    assert json.loads(request.content)["temperature"] == 0


@pytest.mark.parametrize("model", ["bedrock/responses/us.openai.gpt-5.4", "bedrock_mantle/responses/openai.gpt-5.4"])
def test_responses_multimodal_tool_history(model):
    os.environ.update(AWS_REGION="us-east-1", AWS_BEARER_TOKEN_BEDROCK="test-key")
    image = "data:image/png;base64,YWJj"
    messages = [
        {"role": "system", "content": "be concise"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Where?"},
                {"type": "image_url", "image_url": {"url": image}},
            ],
        },
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "lookup", "arguments": '{"city":"Paris"}'}},
            ],
        },
        {"role": "tool", "tool_call_id": "t1", "content": "result"},
    ]

    def handler(request):
        body = json.loads(request.content)
        assert body["instructions"] == "be concise"
        user, function, output = body["input"]
        assert user["content"][1]["image_url"] == image
        assert function["call_id"] == output["call_id"] == "t1"
        assert json.loads(function["arguments"]) == {"city": "Paris"}
        assert output["output"] == "result"
        return httpx.Response(200, json={"status": "completed", "output_text": "OK"})

    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(handler))
    assert transport.completion(model=model, messages=messages).choices[0].message.content == "OK"


def test_check_env_llm_skips_google_and_returns_failure(monkeypatch):
    from scripts import check_env

    os.environ.update(AWS_REGION="us-east-1", LITELLM_MODEL=GPT, AWS_BEARER_TOKEN_BEDROCK="test-key")
    monkeypatch.setattr(sys, "argv", ["check_env.py", "--llm"])
    with (
        patch("socket.socket.connect", side_effect=OSError("network disabled")) as connect,
        patch("src.analyzer.GeminiAnalyzer") as analyzer,
        patch("src.config.get_config", Config._load_from_env),
    ):
        analyzer.return_value.analyze.return_value.success = False
        assert check_env.main() == 1
        analyzer.return_value.analyze.assert_called_once()
        connect.assert_not_called()
