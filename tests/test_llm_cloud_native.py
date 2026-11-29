# -*- coding: utf-8 -*-
"""Offline httpx.MockTransport contract tests for native Azure, Cohere, and Vertex AI support,
plus Bedrock/SageMaker gateway diagnostics and per-alias router error isolation."""

from __future__ import annotations

import json
import os
import sys
from types import ModuleType
from typing import Any, Dict, List
from unittest.mock import patch

import httpx
import pytest

from src.config import Config, channel_allows_empty_api_key, get_api_keys_for_model
from src.llm.native_resolve import DeploymentSpec, Unsupported, resolve_deployment
from src.llm.native_types import NativeConfigError
from src.llm.transport import NativeUnifiedRouter, NativeUnifiedTransport, reset_transport_cache


def _openai_chat_ok_response(text: str = "OK") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-cloud-1",
            "object": "chat.completion",
            "model": "test-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        },
    )


def test_azure_classic_v1_entra_and_foundry_wire_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Azure classic deployments, /openai/v1, Entra Bearer token, and Foundry azure_ai send exact URLs & single auth header."""
    captured: List[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content.decode("utf-8"))
            if body.get("stream"):
                sse = (
                    'data: {"id":"c1","object":"chat.completion.chunk","model":"dep","choices":[{"index":0,"delta":{"role":"assistant","content":"hi"},"finish_reason":null}]}\n\n'
                    'data: {"id":"c1","object":"chat.completion.chunk","model":"dep","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                    "data: [DONE]\n\n"
                ).encode("utf-8")
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse)
        return _openai_chat_ok_response("AZURE_OK")

    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(_handler))

    # 1. Classic Azure OpenAI deployment: api-key ONLY (never Authorization), api_version from YAML,
    # and custom deployment name "o3-custom-prod" MUST NOT auto-remap max_tokens -> max_completion_tokens.
    resp = transport.completion(
        model="azure/o3-custom-prod",
        messages=[{"role": "user", "content": "ping"}],
        api_base="https://myres.openai.azure.com",
        api_key="az-key-123456",
        api_version="2024-10-21",
        max_tokens=128,
    )
    assert resp.choices[0].message.content == "AZURE_OK"
    req = captured[-1]
    assert str(req.url) == (
        "https://myres.openai.azure.com/openai/deployments/o3-custom-prod/chat/completions"
        "?api-version=2024-10-21"
    )
    assert req.headers.get("api-key") == "az-key-123456"
    assert "authorization" not in {k.lower() for k in req.headers.keys()}
    body = json.loads(req.content.decode("utf-8"))
    assert body["model"] == "o3-custom-prod"
    assert body["max_tokens"] == 128
    assert "max_completion_tokens" not in body

    # 2. Azure OpenAI v1 (/openai/v1): no /deployments/ and no default dated api-version.
    transport.completion(
        model="azure/my-v1-dep",
        messages=[{"role": "user", "content": "ping"}],
        api_base="https://myres.openai.azure.com/openai/v1",
        api_key="az-v1-key-1234",
    )
    req_v1 = captured[-1]
    assert str(req_v1.url) == "https://myres.openai.azure.com/openai/v1/chat/completions"
    assert req_v1.headers.get("api-key") == "az-v1-key-1234"
    assert "authorization" not in {k.lower() for k in req_v1.headers.keys()}

    # 3. Azure Entra ID token (azure_ad_token): Authorization Bearer ONLY (never api-key).
    transport.completion(
        model="azure/my-entra-dep",
        messages=[{"role": "user", "content": "ping"}],
        api_base="https://myres.openai.azure.com/openai/deployments/my-entra-dep",
        azure_ad_token="entra-jwt-token-xyz",
        api_version="2024-12-01-preview",
    )
    req_entra = captured[-1]
    # Existing /openai/deployments/ path MUST NOT be double-appended.
    assert str(req_entra.url) == (
        "https://myres.openai.azure.com/openai/deployments/my-entra-dep/chat/completions"
        "?api-version=2024-12-01-preview"
    )
    assert req_entra.headers.get("authorization") == "Bearer entra-jwt-token-xyz"
    assert "api-key" not in {k.lower() for k in req_entra.headers.keys()}

    # 4. Azure AI Foundry (azure_ai/*): preserves /models/chat/completions?api-version=2024-05-01-preview.
    transport.completion(
        model="azure_ai/Llama-3.3-70B-Instruct",
        messages=[{"role": "user", "content": "ping"}],
        api_base="https://my-foundry.services.ai.azure.com",
        api_key="foundry-key-1234",
    )
    req_foundry = captured[-1]
    assert str(req_foundry.url) == (
        "https://my-foundry.services.ai.azure.com/models/chat/completions"
        "?api-version=2024-05-01-preview"
    )
    assert req_foundry.headers.get("api-key") == "foundry-key-1234"

    # 5. Conflicting api-version in query vs deployment param fails closed.
    bad_ver = resolve_deployment(
        "azure/my-dep",
        api_base="https://myres.openai.azure.com?api-version=2024-02-01",
        api_key="az-key-1234",
        params={"api_version": "2024-10-21"},
    )
    assert isinstance(bad_ver, Unsupported)
    assert bad_ver.reason == "conflicting_api_version"

    # 6. Legacy azure_text/* fails with clear diagnostic.
    bad_text = resolve_deployment("azure_text/davinci-002", api_base="https://myres.openai.azure.com", api_key="k")
    assert isinstance(bad_text, Unsupported)
    assert bad_text.reason == "unsupported_text_completions"
    del monkeypatch


def test_cohere_openai_compatibility_wire_and_param_guard() -> None:
    """Cohere uses https://api.cohere.ai/compatibility/v1 without auto stream_options and rejects unsupported params."""
    captured: List[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        body = json.loads(request.content.decode("utf-8"))
        if body.get("stream"):
            sse = (
                'data: {"id":"coh-1","object":"chat.completion.chunk","model":"command-a","choices":[{"index":0,"delta":{"role":"assistant","content":"ok"},"finish_reason":null}]}\n\n'
                'data: {"id":"coh-1","object":"chat.completion.chunk","model":"command-a","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            ).encode("utf-8")
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse)
        return _openai_chat_ok_response("COHERE_OK")

    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(_handler))
    resp = transport.completion(
        model="cohere/command-a-plus",
        messages=[{"role": "user", "content": "hi"}],
        api_key="cohere-secret-key",
    )
    assert resp.choices[0].message.content == "COHERE_OK"
    req = captured[-1]
    assert str(req.url) == "https://api.cohere.ai/compatibility/v1/chat/completions"
    assert req.headers.get("authorization") == "Bearer cohere-secret-key"
    assert json.loads(req.content.decode("utf-8"))["model"] == "command-a-plus"

    # Streaming allows missing usage chunk and never auto-injects stream_options.
    stream = transport.completion(
        model="cohere_chat/command-a-plus",
        messages=[{"role": "user", "content": "hi"}],
        api_key="cohere-secret-key",
        stream=True,
    )
    chunks = list(stream)
    assert any(c.choices and c.choices[0].delta and c.choices[0].delta.content == "ok" for c in chunks)
    stream_body = json.loads(captured[-1].content.decode("utf-8"))
    assert "stream_options" not in stream_body

    # Explicit unsupported parameter fails closed cleanly.
    bad_param = resolve_deployment(
        "cohere/command-a-plus",
        api_key="cohere-secret-key",
        params={"parallel_tool_calls": True},
    )
    assert isinstance(bad_param, Unsupported)
    assert bad_param.reason == "unsupported_deployment_param"
    assert "Cohere" in bad_param.detail


def _install_fake_google_auth(monkeypatch: pytest.MonkeyPatch, token_box: Dict[str, Any]) -> None:
    """Install a lightweight fake google.auth module to test ADC before_request() refresh without installing google-auth."""
    google_pkg = ModuleType("google")
    auth_mod = ModuleType("google.auth")
    transport_pkg = ModuleType("google.auth.transport")
    requests_mod = ModuleType("google.auth.transport.requests")
    oauth2_pkg = ModuleType("google.oauth2")
    sa_mod = ModuleType("google.oauth2.service_account")

    class _FakeCreds:
        def before_request(self, request: Any, method: str, url: str, headers: Dict[str, str]) -> None:
            del request, method, url
            token_box["refreshes"] += 1
            headers["Authorization"] = f"Bearer {token_box['token']}"

    class _FakeRequest:
        pass

    class _FakeSA:
        @staticmethod
        def from_service_account_info(info: Dict[str, Any], scopes: Any = None) -> _FakeCreds:
            del info, scopes
            return _FakeCreds()

    auth_mod.default = lambda scopes=None: (_FakeCreds(), "proj-default")  # type: ignore[attr-defined]
    requests_mod.Request = _FakeRequest  # type: ignore[attr-defined]
    sa_mod.Credentials = _FakeSA  # type: ignore[attr-defined]
    google_pkg.auth = auth_mod  # type: ignore[attr-defined]
    google_pkg.oauth2 = oauth2_pkg  # type: ignore[attr-defined]
    auth_mod.transport = transport_pkg  # type: ignore[attr-defined]
    transport_pkg.requests = requests_mod  # type: ignore[attr-defined]
    oauth2_pkg.service_account = sa_mod  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "google", google_pkg)
    monkeypatch.setitem(sys.modules, "google.auth", auth_mod)
    monkeypatch.setitem(sys.modules, "google.auth.transport", transport_pkg)
    monkeypatch.setitem(sys.modules, "google.auth.transport.requests", requests_mod)
    monkeypatch.setitem(sys.modules, "google.oauth2", oauth2_pkg)
    monkeypatch.setitem(sys.modules, "google.oauth2.service_account", sa_mod)


def test_vertex_gemini_and_claude_adc_refresh_and_express(monkeypatch: pytest.MonkeyPatch) -> None:
    """Vertex AI supports Gemini (regional, global, v1beta1, Express) and Claude (:rawPredict / :streamRawPredict)."""
    reset_transport_cache()
    token_box: Dict[str, Any] = {"token": "gcp-adc-token-1", "refreshes": 0}
    _install_fake_google_auth(monkeypatch, token_box)

    captured: List[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if ":streamGenerateContent" in request.url.path:
            sse = (
                'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"vtx-stream"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":3,"candidatesTokenCount":2,"totalTokenCount":5}}\n\n'
            ).encode("utf-8")
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse)
        if ":generateContent" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {"role": "model", "parts": [{"text": "VERTEX_GEMINI_OK"}]},
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 2, "totalTokenCount": 6},
                },
            )
        if ":streamRawPredict" in request.url.path:
            sse = (
                'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_v1","model":"claude-sonnet-4-6","usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
                'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"VTX_CLAUDE_STREAM"}}\n\n'
                'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
                'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}\n\n'
                'event: message_stop\ndata: {"type":"message_stop"}\n\n'
            ).encode("utf-8")
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse)
        if ":rawPredict" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "id": "msg_vtx_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": "VERTEX_CLAUDE_OK"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 5, "output_tokens": 3},
                },
            )
        return httpx.Response(404, text="unexpected")

    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(_handler))

    # 1. Vertex Gemini regional + v1beta1 + streaming URL toggle + ADC Bearer (never x-goog-api-key).
    resp_reg = transport.completion(
        model="vertex_ai_beta/gemini-2.5-flash",
        messages=[{"role": "user", "content": "hi"}],
        vertex_project="my-gcp-proj",
        vertex_location="us-central1",
    )
    assert resp_reg.choices[0].message.content == "VERTEX_GEMINI_OK"
    req_reg = captured[-1]
    assert str(req_reg.url) == (
        "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/my-gcp-proj"
        "/locations/us-central1/publishers/google/models/gemini-2.5-flash:generateContent"
    )
    assert req_reg.headers.get("authorization") == "Bearer gcp-adc-token-1"
    assert "x-goog-api-key" not in {k.lower() for k in req_reg.headers.keys()}

    # 2. Vertex Gemini global location uses aiplatform.googleapis.com (NOT global-aiplatform...) with locations/global!
    token_box["token"] = "gcp-adc-token-2"
    stream_glob = transport.completion(
        model="vertex_ai/gemini-3-flash-preview",
        messages=[{"role": "user", "content": "hi"}],
        vertex_project="my-gcp-proj",
        vertex_location="global",
        stream=True,
    )
    assert any(
        c.choices and c.choices[0].delta and c.choices[0].delta.content == "vtx-stream"
        for c in stream_glob
    )
    req_glob = captured[-1]
    assert str(req_glob.url) == (
        "https://aiplatform.googleapis.com/v1/projects/my-gcp-proj"
        "/locations/global/publishers/google/models/gemini-3-flash-preview:streamGenerateContent?alt=sse"
    )
    assert req_glob.headers.get("authorization") == "Bearer gcp-adc-token-2"
    assert token_box["refreshes"] >= 2

    # 3. Vertex Express API key (no vertex_project) uses global Express path + x-goog-api-key.
    with patch.dict(os.environ, {"GEMINI_API_KEY": "AIza-ordinary-gemini-key-should-not-leak"}, clear=True):
        # Ordinary GEMINI_API_KEY MUST NOT be reused as Vertex Express credential.
        no_proj = resolve_deployment("vertex_ai/gemini-2.5-flash")
        assert isinstance(no_proj, Unsupported)
        assert no_proj.reason == "missing_vertex_project"
        cfg = Config._load_from_env()
        assert get_api_keys_for_model("vertex_ai/gemini-2.5-flash", cfg) == []

        resp_exp = transport.completion(
            model="vertex_ai/gemini-2.5-flash",
            messages=[{"role": "user", "content": "hi"}],
            api_key="vtx-express-key-999",
        )
        assert resp_exp.choices[0].message.content == "VERTEX_GEMINI_OK"
        req_exp = captured[-1]
        assert str(req_exp.url) == (
            "https://aiplatform.googleapis.com/v1/publishers/google/models/gemini-2.5-flash:generateContent"
        )
        assert req_exp.headers.get("x-goog-api-key") == "vtx-express-key-999"

    # 4. Claude on Vertex AI: :rawPredict & :streamRawPredict, anthropic_version in body, NO model in body,
    # NO x-api-key / NO anthropic-version header, uses Vertex ADC Bearer!
    resp_cl = transport.completion(
        model="vertex_ai/claude-sonnet-4-6@20250514",
        messages=[{"role": "user", "content": "hi"}],
        vertex_project="my-gcp-proj",
        vertex_location="us-east5",
    )
    assert resp_cl.choices[0].message.content == "VERTEX_CLAUDE_OK"
    req_cl = captured[-1]
    assert str(req_cl.url) == (
        "https://us-east5-aiplatform.googleapis.com/v1/projects/my-gcp-proj"
        "/locations/us-east5/publishers/anthropic/models/claude-sonnet-4-6@20250514:rawPredict"
    )
    assert req_cl.headers.get("authorization") == "Bearer gcp-adc-token-2"
    lower_hdrs = {k.lower() for k in req_cl.headers.keys()}
    assert "x-api-key" not in lower_hdrs
    assert "anthropic-version" not in lower_hdrs
    cl_body = json.loads(req_cl.content.decode("utf-8"))
    assert "model" not in cl_body
    assert cl_body["anthropic_version"] == "vertex-2023-10-16"

    stream_cl = transport.completion(
        model="vertex_ai/anthropic/claude-sonnet-4-6",
        messages=[{"role": "user", "content": "hi"}],
        vertex_project="my-gcp-proj",
        vertex_location="global",
        stream=True,
    )
    assert any(
        c.choices and c.choices[0].delta and c.choices[0].delta.content == "VTX_CLAUDE_STREAM"
        for c in stream_cl
    )
    assert str(captured[-1].url) == (
        "https://aiplatform.googleapis.com/v1/projects/my-gcp-proj"
        "/locations/global/publishers/anthropic/models/claude-sonnet-4-6:streamRawPredict"
    )

    # 5. Keyless Vertex AI channel is accepted by channel_allows_empty_api_key.
    assert channel_allows_empty_api_key("vertex_ai", "") is True
    reset_transport_cache()


def test_vertex_adc_missing_google_auth_gives_clear_install_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    """When optional google-auth is absent, Vertex ADC raises NativeConfigError with pip install google-auth."""
    reset_transport_cache()
    monkeypatch.setitem(sys.modules, "google.auth", None)  # type: ignore[arg-type]
    transport = NativeUnifiedTransport(
        http_transport=httpx.MockTransport(lambda req: httpx.Response(500, text="should not run"))
    )
    with pytest.raises(NativeConfigError) as exc_info:
        transport.completion(
            model="vertex_ai/gemini-2.5-flash",
            messages=[{"role": "user", "content": "hi"}],
            vertex_project="my-gcp-proj",
            vertex_location="us-central1",
        )
    assert exc_info.value.error_code == "vertex_auth_dependency_missing"
    assert "pip install google-auth" in str(exc_info.value)
    reset_transport_cache()


def test_bedrock_sagemaker_gateway_error_and_per_alias_isolation() -> None:
    """Bedrock & SageMaker fail with actionable gateway guidance without breaking independent valid aliases."""
    for model, expected_provider in (
        ("bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0", "bedrock"),
        ("bedrock_mantle/openai.gpt-oss-120b-1:0", "bedrock_mantle"),
        ("sagemaker/my-endpoint", "sagemaker"),
    ):
        res = resolve_deployment(model)
        assert isinstance(res, Unsupported)
        assert res.reason == "unsupported_provider_requires_gateway"
        assert res.provider == expected_provider
        assert "LLM_CUSTOM_BASE_URL" in res.detail

    # Multi-alias router isolates bad Bedrock alias while keeping independent OpenAI alias healthy!
    router = NativeUnifiedRouter(
        model_list=[
            {
                "model_name": "alias-bedrock",
                "litellm_params": {"model": "bedrock/anthropic.claude-3-5-sonnet"},
            },
            {
                "model_name": "alias-openai",
                "litellm_params": {
                    "model": "openai/gpt-5.4",
                    "api_base": "https://relay.example/v1",
                    "api_key": "sk-good-key",
                },
            },
        ],
        fallback_transport=None,
        http_transport=httpx.MockTransport(lambda req: _openai_chat_ok_response("ISOLATED_OK")),
    )
    assert "alias-bedrock" in router.alias_errors
    assert router.alias_errors["alias-bedrock"].error_code == "unsupported_provider_requires_gateway"

    # Good alias runs normally.
    good_resp = router.completion(model="alias-openai", messages=[{"role": "user", "content": "hi"}])
    assert good_resp.choices[0].message.content == "ISOLATED_OK"

    # Bad alias raises its exact NativeConfigError when selected.
    with pytest.raises(NativeConfigError) as exc_info:
        router.completion(model="alias-bedrock", messages=[{"role": "user", "content": "hi"}])
    assert exc_info.value.error_code == "unsupported_provider_requires_gateway"
    assert "alias-bedrock" in str(exc_info.value)
