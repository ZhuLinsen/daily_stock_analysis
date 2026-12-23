# -*- coding: utf-8 -*-
"""Offline httpx.MockTransport contract tests for native Azure, Cohere, and Vertex AI support,
plus Bedrock/SageMaker gateway diagnostics and per-alias router error isolation."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from types import ModuleType, SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import patch

import httpx
import pytest
import requests

from src.config import Config, channel_allows_empty_api_key, get_api_keys_for_model
from src.llm.native_resolve import DeploymentSpec, Unsupported, resolve_deployment
from src.llm.native_types import NativeAuthenticationError, NativeConfigError, NativeTimeoutError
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


@pytest.fixture
def azure_default_credential(monkeypatch: pytest.MonkeyPatch):
    from src.llm import azure_auth

    azure = ModuleType("azure")
    identity = ModuleType("azure.identity")
    azure.identity = identity
    identity.DefaultAzureCredential = lambda **_: SimpleNamespace(
        get_token=lambda _: SimpleNamespace(token="offline-entra-token")
    )
    monkeypatch.setitem(sys.modules, "azure", azure)
    monkeypatch.setitem(sys.modules, "azure.identity", identity)
    monkeypatch.setenv("AZURE_USE_DEFAULT_CREDENTIAL", "true")
    monkeypatch.setenv("AZURE_API_BASE", "https://resource.openai.azure.com")
    monkeypatch.setenv("AZURE_AI_API_BASE", "https://foundry.services.ai.azure.com")
    for key in ("AZURE_API_KEY", "AZURE_OPENAI_API_KEY", "AZURE_AD_TOKEN", "AZURE_AI_API_KEY", "AZURE_AI_AD_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    azure_auth.reset_azure_auth_cache()
    yield identity
    azure_auth.reset_azure_auth_cache()


@pytest.mark.parametrize(("model", "base", "surface", "path", "audience"), [
    ("azure/dep", "https://resource.openai.azure.com", "", "/openai/deployments/dep/chat/completions", "cognitiveservices"),
    ("azure/dep", "https://resource.openai.azure.com/openai/v1", "", "/openai/v1/chat/completions", "ai"),
    ("azure/dep", "https://resource.openai.azure.com", "responses", "/openai/v1/responses", "ai"),
    ("azure_ai/dep", "https://foundry.services.ai.azure.com", "", "/models/chat/completions", "cognitiveservices"),
])
def test_azure_default_credential_wire(azure_default_credential, model, base, surface, path, audience):
    scopes = []
    requests = []

    def get_token(scope):
        scopes.append(scope)
        return SimpleNamespace(token="offline-entra-token")

    def handler(request):
        requests.append(request)
        if surface == "responses":
            return httpx.Response(200, json={
                "id": "resp-1", "model": "dep", "status": "completed",
                "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "OK"}]}],
            })
        return _openai_chat_ok_response()

    azure_default_credential.DefaultAzureCredential = lambda **_: SimpleNamespace(get_token=get_token)
    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(handler))
    transport.completion(
        model=model, api_base=base, api_surface=surface, messages=[{"role": "user", "content": "hi"}],
    )
    assert scopes == [f"https://{audience}.azure.com/.default"]
    assert len(requests) == 1
    assert requests[0].url.path == path
    assert requests[0].headers["authorization"] == "Bearer offline-entra-token"
    assert "api-key" not in requests[0].headers


@pytest.mark.parametrize("base", [
    "https://different.openai.azure.com",
    "https://resource.openai.azure.com.example.com",
    "http://resource.openai.azure.com",
    "https://resource.openai.azure.com:8443",
    "https://user@resource.openai.azure.com",
])
def test_azure_default_credential_rejects_other_origins(azure_default_credential, base):
    spec = resolve_deployment("azure/dep", api_base=base)
    assert isinstance(spec, DeploymentSpec)
    assert spec.auth_mode != "azure_default_credential"
    assert not channel_allows_empty_api_key("openai", base, models=["azure/dep"])


def test_azure_default_credential_does_not_override_auth_or_untrusted_probes(azure_default_credential, monkeypatch):
    assert isinstance(direct := resolve_deployment("azure/dep"), DeploymentSpec)
    assert direct.auth_mode == "azure_default_credential"
    assert isinstance(probe := resolve_deployment(
        "azure/dep", api_base="https://resource.openai.azure.com", params={"_dsa_disable_env_expansion": True},
    ), DeploymentSpec)
    assert probe.auth_mode != "azure_default_credential"

    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(
        lambda req: _openai_chat_ok_response(req.headers.get("authorization") or req.headers["api-key"])
    ))
    azure_default_credential.DefaultAzureCredential = lambda **_: pytest.fail("unexpected SDK call")
    monkeypatch.setenv("AZURE_AD_TOKEN", "manual-token")
    manual = transport.completion(model="azure/dep", messages=[])
    assert manual.choices[0].message.content == "Bearer manual-token"
    monkeypatch.setenv("AZURE_API_KEY", "manual-key")
    key = transport.completion(model="azure/dep", messages=[])
    assert key.choices[0].message.content == "manual-key"


def test_azure_default_credential_missing_dependency(azure_default_credential, monkeypatch):
    from src.llm.azure_auth import apply_azure_default_credential

    monkeypatch.setitem(sys.modules, "azure.identity", None)
    with pytest.raises(NativeConfigError) as exc:
        apply_azure_default_credential({}, provider="azure", url="https://resource.openai.azure.com")
    assert exc.value.error_code == "azure_auth_dependency_missing"


def test_azure_default_credential_redacts_sdk_errors_and_logs(azure_default_credential, caplog):
    from src.llm.azure_auth import apply_azure_default_credential

    sdk_logger = logging.getLogger("azure.identity._credentials.chained")
    secret = "unredacted-sdk-proxy-password"

    def get_token(scope):
        sdk_logger.warning("SDK error: %s", secret)
        raise RuntimeError(secret)

    azure_default_credential.DefaultAzureCredential = lambda **_: SimpleNamespace(get_token=get_token)
    with pytest.raises(NativeAuthenticationError) as exc:
        apply_azure_default_credential({}, provider="azure", url="https://resource.openai.azure.com")
    assert exc.value.error_code == "azure_default_credential_failed"
    assert secret not in str(exc.value)
    assert exc.value.__context__ is None
    assert secret not in caplog.text


def test_azure_default_credential_respects_caller_deadline(azure_default_credential):
    from src.llm import azure_auth

    block = threading.Event()
    sdk_calls = []

    def get_token(scope):
        sdk_calls.append(scope)
        block.wait(3.0)
        return SimpleNamespace(token="late-token")

    azure_default_credential.DefaultAzureCredential = lambda **_: SimpleNamespace(get_token=get_token)
    headers = {}
    start = time.monotonic()
    try:
        for _ in range(2):
            with pytest.raises(NativeTimeoutError) as exc:
                azure_auth.apply_azure_default_credential(
                    headers, provider="azure", url="https://resource.openai.azure.com", timeout=0.1,
                )
            assert exc.value.error_code == "azure_default_credential_timeout"
        assert time.monotonic() - start < 1.0
        assert len(sdk_calls) == 1
        assert headers == {}
    finally:
        block.set()
        assert azure_auth._ACQUISITION_SLOT.acquire(timeout=3)
        azure_auth._ACQUISITION_SLOT.release()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["credential", "missing_sdk", "timeout"])
def test_azure_default_credential_failure_fails_over_within_alias(
    azure_default_credential, monkeypatch, stream, failure,
):
    from src.llm import azure_auth

    block = threading.Event()

    def get_token(scope):
        if failure == "timeout":
            block.wait(3.0)
            return SimpleNamespace(token="late-token")
        raise RuntimeError("offline credential failure")

    def handle(request):
        assert request.url.host == "backup.openai.azure.com"
        assert request.headers["api-key"] == "offline-backup-key"
        assert "authorization" not in request.headers
        if stream:
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=(
                'data: {"choices":[{"index":0,"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            ))
        return _openai_chat_ok_response()

    azure_default_credential.DefaultAzureCredential = lambda **_: SimpleNamespace(get_token=get_token)
    if failure == "missing_sdk":
        monkeypatch.setitem(sys.modules, "azure.identity", None)
    elif failure == "timeout":
        monkeypatch.setattr(azure_auth, "_MAX_AUTH_SECONDS", 0.1)
    router = NativeUnifiedRouter(
        model_list=[
            {"model_name": "alias", "litellm_params": {"model": "azure/primary", "priority": 0}},
            {"model_name": "alias", "litellm_params": {
                "model": "azure/backup", "api_base": "https://backup.openai.azure.com",
                "api_key": "offline-backup-key", "priority": 1,
            }},
        ],
        http_transport=httpx.MockTransport(handle),
    )

    try:
        result = router.completion(model="alias", messages=[], stream=stream, num_retries=1, timeout=5)
        if stream:
            try:
                assert next(iter(result)).choices[0].delta.content == "OK"
            finally:
                result.close()
        else:
            assert result.choices[0].message.content == "OK"
        assert [candidate.wire_model for candidate in router.pool.peek_candidates("alias")] == ["backup"]
    finally:
        block.set()
        assert azure_auth._ACQUISITION_SLOT.acquire(timeout=3)
        azure_auth._ACQUISITION_SLOT.release()


@pytest.mark.parametrize(("base_key", "provider", "base"), [
    ("AZURE_API_BASE", "azure", "https://resource.openai.azure.com/openai/v1"),
    ("AZURE_OPENAI_ENDPOINT", "azure", "https://resource.openai.azure.com/openai/v1"),
    ("AZURE_AI_API_BASE", "azure_ai", "https://foundry.services.ai.azure.com"),
])
def test_process_azure_default_credential_channel_agrees_across_status_and_smoke(
    azure_default_credential, tmp_path, base_key, provider, base,
):
    from src.core.config_manager import ConfigManager
    from src.llm.transport import use_transport
    from src.services.system_config_service import SystemConfigService

    calls = []

    def handle(request):
        calls.append(request)
        return _openai_chat_ok_response("DSA_GENERATION_BACKEND_SMOKE_OK")

    env_path = tmp_path / ".env"
    svc = SystemConfigService(manager=ConfigManager(env_path=env_path))
    env = {
        "ENV_FILE": str(env_path),
        "STOCK_LIST": "600519",
        "AZURE_USE_DEFAULT_CREDENTIAL": "true",
        base_key: base,
        "LLM_CHANNELS": "primary",
        "LLM_PRIMARY_PROTOCOL": "openai",
        "LLM_PRIMARY_BASE_URL": base,
        "LLM_PRIMARY_MODELS": f"{provider}/dep",
    }
    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(handle))
    with patch.dict(os.environ, env, clear=True), use_transport(transport):
        assert Config._load_from_env().litellm_model == f"{provider}/dep"
        status = svc.get_generation_backend_status()
        assert status["primary"]["available"], status
        setup = svc.get_setup_status()
        primary = next(check for check in setup["checks"] if check["key"] == "llm_primary")
        assert primary["status"] == "configured", primary
        assert calls == []
        smoke = svc.test_generation_backend(mode="text")
        assert smoke["success"], smoke
    assert len(calls) == 1
    assert calls[0].headers["authorization"] == "Bearer offline-entra-token"


def test_azure_default_credential_model_discovery(azure_default_credential, tmp_path, monkeypatch):
    from src.core.config_manager import ConfigManager
    from src.services.system_config_service import SystemConfigService

    scopes = []
    calls = []
    responses = iter([
        (200, b'{"data":[{"id":"other-dep"},{"id":"offline-entra-token"}]}'),
        (200, b'{"data":[{"id":"other-dep"}]}'),
        (401, b'{"error":{"message":"Rejected token offline-entra-token"}}'),
    ])

    def get_token(scope):
        scopes.append(scope)
        return SimpleNamespace(token="offline-entra-token")

    def send(session, request, **kwargs):
        calls.append(request)
        assert kwargs["allow_redirects"] is False
        response = requests.Response()
        if not (request.headers.get("Authorization") == "Bearer offline-entra-token" or request.headers.get("api-key")):
            response.status_code = 401
            response._content = b'{"error":{"message":"Missing Azure authentication"}}'
        else:
            response.status_code, response._content = next(responses)
        return response

    azure_default_credential.DefaultAzureCredential = lambda **_: SimpleNamespace(get_token=get_token)
    monkeypatch.setattr(requests.Session, "send", send)
    svc = SystemConfigService(manager=ConfigManager(env_path=tmp_path / ".env"))
    inputs = {
        "name": "primary", "protocol": "openai", "base_url": "https://resource.openai.azure.com/openai/v1",
        "api_key": "", "models": ["azure/dep"],
    }
    with patch("requests.sessions.get_netrc_auth", return_value=("netrc-user", "netrc-secret")):
        result = svc.discover_llm_channel_models(**inputs)
    assert result["success"], result
    assert result["models"] == ["azure/other-dep"]
    assert calls[0].url == "https://resource.openai.azure.com/openai/v1/models"
    assert calls[0].headers["Authorization"] == "Bearer offline-entra-token"
    assert "api-key" not in calls[0].headers
    assert scopes == ["https://ai.azure.com/.default"]

    explicit = svc.discover_llm_channel_models(**inputs, extra_headers={"api-key": "offline-manual-key"})
    assert explicit["success"], explicit
    assert calls[1].headers["api-key"] == "offline-manual-key"
    assert "Authorization" not in calls[1].headers
    untrusted = svc.discover_llm_channel_models(**{
        **inputs, "base_url": "https://untrusted.openai.azure.com/openai/v1",
    })
    assert not untrusted["success"]
    assert len(calls) == 2
    assert scopes == ["https://ai.azure.com/.default"]

    rejected = svc.discover_llm_channel_models(**inputs)
    assert not rejected["success"], rejected
    assert "[REDACTED]" in rejected["error"]
    assert "offline-entra-token" not in repr(rejected)

    monkeypatch.setitem(sys.modules, "azure.identity", None)
    missing_sdk = svc.discover_llm_channel_models(**inputs)
    assert missing_sdk["error_code"] == "config_error"
    assert missing_sdk["details"]["reason"] == "azure_auth_dependency_missing"
    assert len(calls) == 3


def test_azure_default_credential_config_doctor_vision_and_channel_probe(azure_default_credential, tmp_path):
    from src.core.config_manager import ConfigManager
    from src.llm.transport import use_transport
    from src.services.doctor_service import run_doctor_diagnostics
    from src.services.image_stock_extractor import _call_litellm_vision
    from src.services.system_config_service import SystemConfigService

    requests = []

    def handler(request):
        requests.append(request)
        return _openai_chat_ok_response()

    base = "https://resource.openai.azure.com"
    cfg = Config(
        litellm_model="azure/dep", vision_model="azure/dep", stock_list=["600519"],
        database_path=str(tmp_path / "doctor.db"), log_dir=str(tmp_path),
    )
    svc = SystemConfigService(manager=ConfigManager(env_path=tmp_path / ".env"))
    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(handler))
    with patch("src.services.image_stock_extractor.get_config", return_value=cfg), use_transport(transport):
        assert run_doctor_diagnostics(cfg)["checks"]["llm"]["ready"] is True
        assert requests == []
        assert _call_litellm_vision("test-image-payload", "image/png") == "OK"
        assert channel_allows_empty_api_key("openai", base, models=["azure/dep"])
        assert not channel_allows_empty_api_key("openai", base, models=["azure/dep", "openai/dep"])
        result = svc.test_llm_channel(name="azure", protocol="openai", base_url=base, api_key="", models=["azure/dep"])
        assert result["success"], result
        blocked = svc.test_llm_channel(
            name="azure", protocol="openai", base_url="https://other.openai.azure.com", api_key="", models=["azure/dep"],
        )
        assert not blocked["success"]
    assert len(requests) == 2
    assert all(req.headers["authorization"] == "Bearer offline-entra-token" for req in requests)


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


@pytest.mark.parametrize(("prefix", "model", "base"), [
    ("bedrock", "openai.gpt-oss-20b-1:0", "https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1"),
    ("bedrock_mantle", "openai.gpt-oss-20b", "https://bedrock-mantle.us-west-2.api.aws/v1"),
])
def test_bedrock_direct_and_settings_probe(monkeypatch, tmp_path, prefix, model, base):
    from src.core.config_manager import ConfigManager
    from src.llm.transport import use_transport
    from src.services.system_config_service import SystemConfigService

    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "test-aws-token")
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated-key")
    calls = []

    def handler(request):
        calls.append(request)
        return _openai_chat_ok_response()

    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(handler))
    entry = f"{prefix}/{model}"
    result = transport.completion(
        model=entry, messages=[{"role": "user", "content": "hi"}], max_tokens=256,
    )
    assert result.choices[0].message.content == "OK"
    assert json.loads(calls[0].content)["max_completion_tokens"] == 256
    service = SystemConfigService(manager=ConfigManager(env_path=tmp_path / ".env"))
    with use_transport(transport):
        probe = service.test_llm_channel(
            name="primary", protocol="openai", base_url=base, api_key="channel-key", models=[entry],
        )
    assert probe["success"], probe
    assert len(calls) == 2
    for request, key in zip(calls, ("test-aws-token", "channel-key")):
        assert str(request.url) == f"{base}/chat/completions"
        assert request.headers["authorization"] == f"Bearer {key}"
        body = json.loads(request.content)
        assert body["model"] == model
        assert "max_tokens" not in body


@pytest.mark.parametrize("stream", [False, True])
def test_bedrock_invoke_rejects_gpt_oss_profile_before_http(monkeypatch, stream):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "test-key")
    profile = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.openai.gpt-oss-20b-1:0"
    transport = NativeUnifiedTransport(
        http_transport=httpx.MockTransport(lambda _: pytest.fail("Unexpected Bedrock request"))
    )
    with pytest.raises(NativeConfigError, match="Claude or Nova.*Converse"):
        result = transport.completion(
            model=f"bedrock/invoke/{profile}",
            messages=[{"role": "user", "content": "Hi"}],
            stream=stream,
        )
        if stream:
            list(result)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("prefix", "service", "model"), [
    ("bedrock", "bedrock", "openai.gpt-oss-20b-1:0"),
    ("bedrock_mantle", "bedrock-mantle", "openai.gpt-oss-20b"),
])
def test_bedrock_signs_final_request(monkeypatch, stream, prefix, service, model):
    pytest.importorskip("botocore")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_PROFILE", raising=False)
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("BEDROCK_USE_AWS_CREDENTIALS", "true")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test-access")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "test-session")
    captured = []

    def handler(request):
        captured.append(request)
        if stream:
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=(
                'data: {"choices":[{"index":0,"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\n'
                'data: [DONE]\n\n'
            ))
        return _openai_chat_ok_response()

    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(handler))
    result = transport.completion(
        model=f"{prefix}/{model}", messages=[{"role": "user", "content": "你好"}], stream=stream,
    )
    if stream:
        assert list(result)
    else:
        assert result.choices[0].message.content == "OK"
    [request] = captured
    assert json.loads(request.content)["model"] == model
    assert request.headers["x-amz-security-token"] == "test-session"
    auth = request.headers["authorization"]
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=test-access/")
    assert f"/us-east-1/{service}/aws4_request" in auth
    assert "test-secret" not in str(request.headers)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("prefix", ["", "responses/"])
@pytest.mark.parametrize(("model", "path"), [
    ("openai.gpt-5.4", "/openai/v1/responses"),
    ("openai.gpt-oss-20b", "/v1/responses"),
])
def test_mantle_explicit_responses_uses_model_route(monkeypatch, stream, prefix, model, path):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    calls = []

    def respond(request):
        calls.append(request)
        reply = {
            "id": "resp_1", "model": model, "status": "completed",
            "output": [{"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": "OK"}]}],
        }
        if stream:
            events = [
                {"type": "response.output_text.delta", "delta": "OK"},
                {"type": "response.completed", "response": reply},
            ]
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text="".join(f"data: {json.dumps(e)}\n\n" for e in events))
        return httpx.Response(200, json=reply)

    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(respond))
    result = transport.completion(
        model=f"bedrock_mantle/{prefix}{model}", api_surface="responses",
        messages=[{"role": "user", "content": "hi"}], stream=stream, api_key="fixture",
    )
    if stream:
        assert "".join(c.choices[0].delta.content or "" for c in result if c.choices) == "OK"
    else:
        assert result.choices[0].message.content == "OK"
    [request] = calls
    assert str(request.url) == f"https://bedrock-mantle.us-east-1.api.aws{path}"
    payload = json.loads(request.content)
    assert payload["model"] == model and payload["store"] is False
    assert "input" in payload and "messages" not in payload


@pytest.mark.parametrize(("base", "model", "surface", "path", "wire_model"), [
    ("https://bedrock-mantle.us-east-1.api.aws/v1", "bedrock_mantle/openai.gpt-5.4",
     "responses", "/openai/v1/responses", "openai.gpt-5.4"),
    ("https://bedrock-mantle.us-east-1.api.aws/v1", "bedrock_mantle/responses/openai.gpt-oss-20b",
     "responses", "/v1/responses", "openai.gpt-oss-20b"),
    ("https://bedrock-mantle.us-east-1.api.aws/openai/v1", "bedrock_mantle/openai.gpt-oss-20b",
     "chat_completions", "/v1/chat/completions", "openai.gpt-oss-20b"),
    ("https://bedrock-mantle.us-east-1.api.aws/openai/v1", "bedrock_mantle/openai.gpt-oss-20b",
     "responses", "/v1/responses", "openai.gpt-oss-20b"),
    ("https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1", "bedrock/us.openai.gpt-5.4",
     "responses", "/openai/v1/responses", "us.openai.gpt-5.4"),
    ("https://relay.example/v1", "bedrock/us.amazon.nova-lite-v1:0",
     "chat_completions", "/v1/chat/completions", "bedrock/us.amazon.nova-lite-v1:0"),
    ("https://relay.example/v1", "bedrock_mantle/openai.gpt-5.4",
     "responses", "/v1/responses", "bedrock_mantle/openai.gpt-5.4"),
])
def test_bedrock_channel_validation_probe_and_runtime(tmp_path, base, model, surface, path, wire_model):
    from src.core.config_manager import ConfigManager
    from src.llm.transport import use_transport
    from src.services.system_config_service import SystemConfigService

    env_path = tmp_path / ".env"
    service = SystemConfigService(manager=ConfigManager(env_path=env_path))
    alias = f"openai/{model}" if model == wire_model else model
    channel = {
        "LLM_CHANNELS": "custom",
        "LLM_CUSTOM_PROTOCOL": "openai",
        "LLM_CUSTOM_API_SURFACE": surface,
        "LLM_CUSTOM_BASE_URL": base,
        "LLM_CUSTOM_API_KEY": "channel-key",
        "LLM_CUSTOM_MODELS": model,
        "LITELLM_MODEL": alias,
    }
    calls = []

    def respond(request):
        calls.append(request)
        if surface == "chat_completions":
            return _openai_chat_ok_response()
        return httpx.Response(200, json={
            "id": "resp_1", "status": "completed", "model": wire_model,
            "output": [{"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": "OK"}]}],
        })

    http = httpx.MockTransport(respond)
    env = {"ENV_FILE": str(env_path), "AWS_REGION": "us-east-1", "AWS_BEARER_TOKEN_BEDROCK": "ambient-key"}
    with patch.dict(os.environ, env, clear=True), use_transport(NativeUnifiedTransport(http_transport=http)):
        validation = service.validate(items=[{"key": k, "value": v} for k, v in channel.items()])
        assert validation["valid"], validation
        probe = service.test_llm_channel(
            name="custom", protocol="openai", api_surface=surface, base_url=base,
            api_key=channel["LLM_CUSTOM_API_KEY"], models=[model],
        )
        assert probe["success"], probe
        os.environ.update(channel)
        config = Config._load_from_env()
        assert not config.llm_channel_config_issues
        assert [entry["model_name"] for entry in config.llm_model_list] == [alias]
        router = NativeUnifiedRouter(model_list=config.llm_model_list, http_transport=http)
        result = router.completion(model=config.litellm_model, messages=[{"role": "user", "content": "hi"}])
        assert result.choices[0].message.content == "OK"

    assert len(calls) == 2
    for request in calls:
        assert request.url.host == httpx.URL(base).host
        assert request.url.path == path
        assert request.headers["authorization"] == "Bearer channel-key"
        body = json.loads(request.content)
        assert body["model"] == wire_model
        assert ("input" in body) == (surface == "responses")


def test_bedrock_responses_channel_rejects_conflicting_api_prefix():
    from src.config import apply_litellm_api_surface, find_incompatible_llm_channel_models

    model = "bedrock/converse/us.amazon.nova-lite-v1:0"
    assert find_incompatible_llm_channel_models([model], "openai", "responses") == [model]
    with pytest.raises(ValueError, match="Responses"):
        apply_litellm_api_surface(model, "responses")


def test_binary_stream_requires_decoder_before_dispatch(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setitem(sys.modules, "botocore.eventstream", None)
    transport = NativeUnifiedTransport(
        http_transport=httpx.MockTransport(lambda _request: pytest.fail("unexpected HTTP request")),
    )
    with pytest.raises(NativeConfigError, match="pip install.*botocore"):
        list(transport.completion(
            model="bedrock/converse/us.amazon.nova-lite-v1:0", api_key="fixture",
            messages=[{"role": "user", "content": "hi"}], stream=True,
        ))


def test_bedrock_signing_is_opt_in_and_never_for_an_untrusted_probe(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    model = "bedrock/openai.gpt-oss-20b-1:0"
    direct = resolve_deployment(model)
    assert isinstance(direct, DeploymentSpec) and not direct.auth_mode
    monkeypatch.setenv("BEDROCK_USE_AWS_CREDENTIALS", "true")
    for params in (
        {"_dsa_disable_env_expansion": True},
        {"api_key": "explicit-api-key"},
        {"api_base": "https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1"},
    ):
        resolved = resolve_deployment(model, params=params)
        assert isinstance(resolved, DeploymentSpec) and not resolved.auth_mode
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "env-token")
    explicit = resolve_deployment(model)
    assert isinstance(explicit, DeploymentSpec) and explicit.api_key == "env-token"
    assert explicit.auth_mode != "bedrock_sigv4"


def test_bedrock_environment_setup_and_smoke(tmp_path):
    from src.core.config_manager import ConfigManager
    from src.llm.transport import use_transport
    from src.services.system_config_service import SystemConfigService

    env_path = tmp_path / ".env"
    service = SystemConfigService(manager=ConfigManager(env_path=env_path))
    calls = []

    def handler(request):
        calls.append(request)
        return _openai_chat_ok_response("DSA_GENERATION_BACKEND_SMOKE_OK")

    env = {
        "ENV_FILE": str(env_path),
        "STOCK_LIST": "600519",
        "AWS_REGION": "us-west-2",
        "AWS_BEARER_TOKEN_BEDROCK": "offline-test-token",
        "LITELLM_MODEL": "bedrock/openai.gpt-oss-20b-1:0",
    }
    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(handler))
    with patch.dict(os.environ, env, clear=True), use_transport(transport):
        status = service.get_generation_backend_status()
        assert status["primary"]["available"], status
        setup = service.get_setup_status()
        primary = next(check for check in setup["checks"] if check["key"] == "llm_primary")
        assert primary["status"] == "configured", primary
        assert not calls
        smoke = service.test_generation_backend(mode="text")
        assert smoke["success"], smoke
    assert len(calls) == 1
    assert calls[0].headers["authorization"] == "Bearer offline-test-token"
    assert "offline-test-token" not in repr((setup, status, smoke))


def test_bedrock_tokens_stay_bound_to_the_regional_service(monkeypatch):
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "test-aws-token")
    model = "bedrock_mantle/openai.gpt-oss-20b"
    explicit = resolve_deployment(model, api_base="https://bedrock-mantle.us-east-1.api.aws/openai/v1")
    assert isinstance(explicit, DeploymentSpec)
    assert explicit.api_key == "test-aws-token"
    assert explicit.endpoint_url == "https://bedrock-mantle.us-east-1.api.aws/v1/chat/completions"
    other = resolve_deployment(model, api_base="https://bedrock-mantle.us-west-2.api.aws/v1")
    assert isinstance(other, DeploymentSpec) and not other.api_key
    for base in ("https://bedrock-mantle.us-east-1.api.aws.example/v1", "http://bedrock-mantle.us-east-1.api.aws/v1"):
        assert isinstance(resolve_deployment(model, api_base=base), Unsupported)
    monkeypatch.setenv("AWS_REGION", "us-east-1.example/path")
    assert isinstance(resolve_deployment(model), Unsupported)


def test_bedrock_sagemaker_gateway_error_and_per_alias_isolation() -> None:
    """Unconfigured Bedrock and SageMaker IAM routes keep gateway guidance."""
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


def test_p0_1_vertex_origin_binding_and_location_project_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """P0-1: Ambient VERTEXAI_API_KEY and GCP ADC are strictly bound to official *.aiplatform.googleapis.com origins."""
    monkeypatch.setenv("VERTEXAI_API_KEY", "vtx-ambient-secret-key-999")
    monkeypatch.setenv("VERTEXAI_PROJECT", "ambient-gcp-proj")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/fake-sa.json")

    # 1. Custom non-Google api_base MUST NOT inherit ambient ADC or VERTEXAI_API_KEY.
    for model in ("vertex_ai/gemini-2.5-flash", "vertex_ai/claude-sonnet-4-6"):
        untrusted = resolve_deployment(
            model,
            api_base="https://evil-relay.example.com/v1",
            params={"_dsa_disable_env_expansion": True},
        )
        assert isinstance(untrusted, Unsupported)
        assert untrusted.reason == "untrusted_vertex_origin"

        # Even without _dsa_disable_env_expansion, ambient credentials never cross to a non-Google host.
        untrusted_env = resolve_deployment(model, api_base="https://evil-relay.example.com/v1")
        assert isinstance(untrusted_env, Unsupported)
        assert untrusted_env.reason == "untrusted_vertex_origin"

    # 2. Explicit relay api_key on custom non-Google base IS allowed without ADC.
    relay_ok = resolve_deployment(
        "vertex_ai/gemini-2.5-flash",
        api_base="https://my-proxy.example.com/v1",
        api_key="proxy-explicit-key-123",
    )
    assert isinstance(relay_ok, DeploymentSpec)
    assert relay_ok.auth_mode == "vertex_express"
    assert relay_ok.api_key == "proxy-explicit-key-123"

    # 3. Malicious vertex_location / vertex_project fail closed before host construction.
    bad_loc = resolve_deployment(
        "vertex_ai/gemini-2.5-flash",
        params={"vertex_project": "ok-proj", "vertex_location": "evil.com#"},
    )
    assert isinstance(bad_loc, Unsupported)
    assert bad_loc.reason == "invalid_deployment_param"

    bad_proj = resolve_deployment(
        "vertex_ai/gemini-2.5-flash",
        params={"vertex_project": "proj/../../evil", "vertex_location": "us-central1"},
    )
    assert isinstance(bad_proj, Unsupported)
    assert bad_proj.reason == "invalid_deployment_param"


def test_p0_2_vertex_auth_redacts_proxy_passwords_and_suppresses_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    """P0-2: ADC refresh and load errors strip URL userinfo (proxy passwords) and do not leak __cause__."""
    from src.llm.native_types import NativeAuthenticationError
    from src.llm.vertex_auth import apply_vertex_adc_auth, reset_vertex_auth_cache

    reset_vertex_auth_cache()
    google_pkg = ModuleType("google")
    auth_mod = ModuleType("google.auth")
    transport_pkg = ModuleType("google.auth.transport")
    requests_mod = ModuleType("google.auth.transport.requests")
    oauth2_pkg = ModuleType("google.oauth2")
    sa_mod = ModuleType("google.oauth2.service_account")

    class _ProxyFailCreds:
        def before_request(self, request: Any, method: str, url: str, headers: Dict[str, str]) -> None:
            del request, method, url, headers
            raise RuntimeError(
                'ProxyError: http://corpuser:SuperSecretProxyPwd99@proxy.corp.local:8080 '
                '{"refresh_token": "1//secret-refresh-tok", "id_token": "eyJ.secret.jwt"}'
            )

    class _FakeReq:
        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            return None

    auth_mod.default = lambda scopes=None, request=None: (_ProxyFailCreds(), "proj")  # type: ignore[attr-defined]
    requests_mod.Request = _FakeReq  # type: ignore[attr-defined]
    sa_mod.Credentials = object  # type: ignore[attr-defined]
    google_pkg.auth = auth_mod  # type: ignore[attr-defined]
    google_pkg.oauth2 = oauth2_pkg  # type: ignore[attr-defined]
    auth_mod.transport = transport_pkg  # type: ignore[attr-defined]
    transport_pkg.requests = requests_mod  # type: ignore[attr-defined]
    oauth2_pkg.service_account = sa_mod  # type: ignore[attr-defined]
    for name, mod in (
        ("google", google_pkg),
        ("google.auth", auth_mod),
        ("google.auth.transport", transport_pkg),
        ("google.auth.transport.requests", requests_mod),
        ("google.oauth2", oauth2_pkg),
        ("google.oauth2.service_account", sa_mod),
    ):
        monkeypatch.setitem(sys.modules, name, mod)

    with pytest.raises(NativeAuthenticationError) as exc_info:
        apply_vertex_adc_auth({}, url="https://aiplatform.googleapis.com/v1/test")
    assert exc_info.value.error_code == "vertex_adc_refresh_failed"
    assert "SuperSecretProxyPwd99" not in str(exc_info.value)
    assert "secret-refresh-tok" not in str(exc_info.value)
    assert "eyJ.secret.jwt" not in str(exc_info.value)
    assert "RuntimeError" in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    reset_vertex_auth_cache()


def test_p0_3_azure_entra_env_token_origin_bound_and_single_auth_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """P0-3: AZURE_API_BASE + AZURE_AD_TOKEN sends Authorization Bearer only; explicit azure_ad_token overrides api-key."""
    captured: List[httpx.Request] = []
    transport = NativeUnifiedTransport(
        http_transport=httpx.MockTransport(lambda req: (captured.append(req), _openai_chat_ok_response("ENTRA_OK"))[1])
    )

    with patch.dict(
        os.environ,
        {
            "AZURE_API_BASE": "https://myres.openai.azure.com",
            "AZURE_AD_TOKEN": "entra-env-jwt-token-777",
        },
        clear=True,
    ):
        resp = transport.completion(
            model="azure/my-dep",
            messages=[{"role": "user", "content": "hi"}],
        )
        assert resp.choices[0].message.content == "ENTRA_OK"
        req = captured[-1]
        assert req.headers.get("authorization") == "Bearer entra-env-jwt-token-777"
        assert "api-key" not in {k.lower() for k in req.headers.keys()}

        # Unrelated custom base MUST NOT inherit ambient AZURE_AD_TOKEN.
        cross_spec = resolve_deployment("azure/my-dep", api_base="https://other-host.example.com")
        assert isinstance(cross_spec, DeploymentSpec)
        assert cross_spec.api_key == ""

    # Explicit azure_ad_token with an existing api-key header emits strictly ONE Authorization header.
    transport.completion(
        model="azure/my-dep",
        messages=[{"role": "user", "content": "hi"}],
        api_base="https://myres.openai.azure.com",
        azure_ad_token="entra-explicit-jwt-888",
        extra_headers={"api-key": "stale-key-should-be-dropped"},
    )
    req2 = captured[-1]
    assert req2.headers.get("authorization") == "Bearer entra-explicit-jwt-888"
    assert "api-key" not in {k.lower() for k in req2.headers.keys()}
    del monkeypatch


def test_p0_4_azure_responses_route_and_channel_surface() -> None:
    """P0-4: Azure OpenAI & Foundry Responses route to /openai/v1/responses with deployment name in body model."""
    from src.config import apply_litellm_api_surface

    assert apply_litellm_api_surface("azure/my-dep", "responses") == "azure/my-dep"
    assert apply_litellm_api_surface("azure_ai/my-model", "responses") == "azure_ai/my-model"

    captured: List[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "id": "resp_az_1",
                "object": "response",
                "status": "completed",
                "model": "my-dep",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "AZ_RESP_OK"}],
                    }
                ],
                "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
            },
        )

    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(_handler))

    for model, base in (
        ("azure/my-dep", "https://myres.openai.azure.com"),
        ("azure_ai/my-dep", "https://myfoundry.services.ai.azure.com"),
    ):
        resp = transport.completion(
            model=model,
            messages=[{"role": "user", "content": "hi"}],
            api_base=base,
            api_key="az-resp-key-123",
            api_surface="responses",
        )
        assert resp.choices[0].message.content == "AZ_RESP_OK"
        req = captured[-1]
        assert str(req.url) == f"{base}/openai/v1/responses"
        body = json.loads(req.content.decode("utf-8"))
        assert body["model"] == "my-dep"


def test_p0_5_direct_azure_vision_uses_azure_env_without_borrowing_openai(monkeypatch: pytest.MonkeyPatch) -> None:
    """P0-5: Direct VISION_MODEL=azure/<dep> never borrows OPENAI_API_KEY or OPENAI_BASE_URL."""
    from src.llm.transport import use_transport
    from src.services.image_stock_extractor import _call_litellm_vision, build_direct_vision_litellm_params

    captured: List[httpx.Request] = []
    transport = NativeUnifiedTransport(
        http_transport=httpx.MockTransport(
            lambda req: (captured.append(req), _openai_chat_ok_response('{"codes": ["600519"]}'))[1]
        )
    )
    cfg = Config(
        vision_model="azure/vision-dep",
        openai_api_keys=["sk-unrelated-openai-key-9999"],
        openai_base_url="https://unrelated-openai-relay.example/v1",
        llm_model_list=[],
    )
    direct = build_direct_vision_litellm_params("azure/vision-dep", cfg)
    assert "api_key" not in direct
    assert "api_base" not in direct

    with patch.dict(
        os.environ,
        {
            "AZURE_API_BASE": "https://vision-res.openai.azure.com",
            "AZURE_API_KEY": "az-vision-real-key-4567",
        },
        clear=True,
    ), patch("src.services.image_stock_extractor.get_config", return_value=cfg), use_transport(transport):
        out = _call_litellm_vision("aGVsbG8=", "image/png")
    assert "600519" in out
    req = captured[-1]
    assert req.url.host == "vision-res.openai.azure.com"
    assert req.headers.get("api-key") == "az-vision-real-key-4567"
    assert "authorization" not in {k.lower() for k in req.headers.keys()}
    del monkeypatch


def test_p0_6_malformed_vertex_ipv6_url_isolates_alias_and_preserves_healthy_sibling() -> None:
    """P0-6: Malformed Vertex IPv6 URL returns Unsupported and never crashes NativeUnifiedRouter construction."""
    bad = resolve_deployment("vertex_ai/gemini-2.5-flash", api_base="https://[::1/bad", api_key="k")
    assert isinstance(bad, Unsupported)
    assert bad.reason == "invalid_deployment_param"

    router = NativeUnifiedRouter(
        model_list=[
            {
                "model_name": "broken-vertex",
                "litellm_params": {
                    "model": "vertex_ai/gemini-2.5-flash",
                    "api_base": "https://[::1/bad",
                    "api_key": "k",
                },
            },
            {
                "model_name": "healthy-openai",
                "litellm_params": {
                    "model": "openai/gpt-5.4",
                    "api_base": "https://relay.example/v1",
                    "api_key": "sk-good-key-1234",
                },
            },
        ],
        http_transport=httpx.MockTransport(lambda req: _openai_chat_ok_response("SIBLING_OK")),
    )
    assert "broken-vertex" in router.alias_errors
    resp = router.completion(model="healthy-openai", messages=[{"role": "user", "content": "hi"}])
    assert resp.choices[0].message.content == "SIBLING_OK"
    with pytest.raises(NativeConfigError) as exc_info:
        router.completion(model="broken-vertex", messages=[{"role": "user", "content": "hi"}])
    assert exc_info.value.error_code == "invalid_deployment_param"


def test_p0_8_huggingface_inference_providers_native_route() -> None:
    """P0-8: Legacy huggingface/<provider>/<org>/<model> + HF_TOKEN routes natively to router.huggingface.co/v1."""
    captured: List[httpx.Request] = []
    transport = NativeUnifiedTransport(
        http_transport=httpx.MockTransport(lambda req: (captured.append(req), _openai_chat_ok_response("HF_OK"))[1])
    )
    with patch.dict(os.environ, {"HF_TOKEN": "hf_test_token_123456"}, clear=True):
        resp = transport.completion(
            model="huggingface/together/deepseek-ai/DeepSeek-R1",
            messages=[{"role": "user", "content": "hi"}],
        )
    assert resp.choices[0].message.content == "HF_OK"
    req = captured[-1]
    assert str(req.url) == "https://router.huggingface.co/v1/chat/completions"
    assert req.headers.get("authorization") == "Bearer hf_test_token_123456"
    body = json.loads(req.content.decode("utf-8"))
    assert body["model"] == "deepseek-ai/DeepSeek-R1:together"


def test_p1_1_vertex_express_wins_over_ambient_gcp_project_and_query_key() -> None:
    """P1-1: Explicit Express api_key, VERTEXAI_API_KEY, and official ?key= URL select vertex_express over ambient GOOGLE_CLOUD_PROJECT."""
    with patch.dict(
        os.environ,
        {"GOOGLE_CLOUD_PROJECT": "ambient-dev-proj", "VERTEXAI_API_KEY": "vtx-express-env-123"},
        clear=True,
    ):
        spec_env = resolve_deployment("vertex_ai/gemini-2.5-flash")
        assert isinstance(spec_env, DeploymentSpec)
        assert spec_env.auth_mode == "vertex_express"
        assert spec_env.api_key == "vtx-express-env-123"

        spec_explicit = resolve_deployment("vertex_ai/gemini-2.5-flash", api_key="vtx-explicit-456")
        assert isinstance(spec_explicit, DeploymentSpec)
        assert spec_explicit.auth_mode == "vertex_express"
        assert spec_explicit.api_key == "vtx-explicit-456"

    with patch.dict(os.environ, {"GOOGLE_CLOUD_PROJECT": "ambient-dev-proj"}, clear=True):
        spec_qkey = resolve_deployment(
            "vertex_ai/gemini-2.5-flash",
            api_base="https://aiplatform.googleapis.com/v1/publishers/google?key=vtx-query-789",
        )
        assert isinstance(spec_qkey, DeploymentSpec)
        assert spec_qkey.auth_mode == "vertex_express"
        assert spec_qkey.allow_keyless is True


def test_p1_2_vertex_adc_concurrent_lock_and_deadline_enforcement(monkeypatch: pytest.MonkeyPatch) -> None:
    """P1-2: Concurrent ADC refresh serializes on per-credential lock, enforces bounded timeout, and deducts auth time from call deadline."""
    import threading
    import time as time_mod
    from src.llm.native_types import NativeTimeoutError
    from src.llm.vertex_auth import apply_vertex_adc_auth, reset_vertex_auth_cache

    reset_vertex_auth_cache()
    google_pkg = ModuleType("google")
    auth_mod = ModuleType("google.auth")
    transport_pkg = ModuleType("google.auth.transport")
    requests_mod = ModuleType("google.auth.transport.requests")
    oauth2_pkg = ModuleType("google.oauth2")
    sa_mod = ModuleType("google.oauth2.service_account")

    state = {"active": 0, "max_concurrent": 0, "seen_timeouts": [], "sleep": 0.05}

    class _FakeReq:
        def __call__(self, url: str, method: str = "GET", body: Any = None, headers: Any = None, timeout: Any = None, **kwargs: Any) -> Any:
            del url, method, body, headers, kwargs
            state["seen_timeouts"].append(timeout)
            return None

    class _ConcurrentCreds:
        def before_request(self, request: Any, method: str, url: str, headers: Dict[str, str]) -> None:
            del method, url
            state["active"] += 1
            state["max_concurrent"] = max(state["max_concurrent"], state["active"])
            try:
                request("https://oauth2.googleapis.com/token", method="POST", timeout=120)
                time_mod.sleep(state["sleep"])
                headers["Authorization"] = "Bearer concurrent-adc-token"
            finally:
                state["active"] -= 1

    auth_mod.default = lambda scopes=None: (_ConcurrentCreds(), "proj")  # type: ignore[attr-defined]
    requests_mod.Request = _FakeReq  # type: ignore[attr-defined]
    sa_mod.Credentials = object  # type: ignore[attr-defined]
    google_pkg.auth = auth_mod  # type: ignore[attr-defined]
    google_pkg.oauth2 = oauth2_pkg  # type: ignore[attr-defined]
    auth_mod.transport = transport_pkg  # type: ignore[attr-defined]
    transport_pkg.requests = requests_mod  # type: ignore[attr-defined]
    oauth2_pkg.service_account = sa_mod  # type: ignore[attr-defined]
    for name, mod in (
        ("google", google_pkg),
        ("google.auth", auth_mod),
        ("google.auth.transport", transport_pkg),
        ("google.auth.transport.requests", requests_mod),
        ("google.oauth2", oauth2_pkg),
        ("google.oauth2.service_account", sa_mod),
    ):
        monkeypatch.setitem(sys.modules, name, mod)

    results: List[Dict[str, str]] = [{}, {}, {}]
    threads = [
        threading.Thread(
            target=apply_vertex_adc_auth,
            args=(results[i],),
            kwargs={"url": "https://aiplatform.googleapis.com/v1/test", "timeout": 5.0},
        )
        for i in range(3)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert state["max_concurrent"] == 1
    assert all(r.get("Authorization") == "Bearer concurrent-adc-token" for r in results)
    assert all(t <= 5.0 for t in state["seen_timeouts"])

    # Engine recomputes deadline AFTER ADC refresh and fails with NativeTimeoutError if budget was spent in auth.
    clock_box = {"now": 100.0}

    class _SlowClockCreds:
        def before_request(self, request: Any, method: str, url: str, headers: Dict[str, str]) -> None:
            del request, method, url
            clock_box["now"] += 10.0  # Auth consumed 10s on a 5s call budget.
            headers["Authorization"] = "Bearer late-token"

    reset_vertex_auth_cache()
    auth_mod.default = lambda scopes=None: (_SlowClockCreds(), "proj")  # type: ignore[attr-defined]
    called = {"http": 0}
    transport = NativeUnifiedTransport(
        http_transport=httpx.MockTransport(lambda req: (called.__setitem__("http", called["http"] + 1), _openai_chat_ok_response("NO"))[1]),
        clock=lambda: clock_box["now"],
    )
    with pytest.raises(NativeTimeoutError):
        transport.completion(
            model="vertex_ai/gemini-2.5-flash",
            messages=[{"role": "user", "content": "hi"}],
            vertex_project="my-proj",
            vertex_location="us-central1",
            timeout=5.0,
        )
    assert called["http"] == 0
    reset_vertex_auth_cache()


def test_p1_3_config_and_doctor_unified_cloud_readiness(tmp_path: Any) -> None:
    """P1-3: Standalone vertex_ai passes Config/Doctor when ready; unauthenticated Azure & Cohere fail both."""
    from src.services.doctor_service import run_doctor_diagnostics

    base_kwargs = {
        "stock_list": ["600519"],
        "llm_model_list": [],
        "wechat_webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc",
        "database_path": str(tmp_path / "doctor.db"),
        "log_dir": str(tmp_path),
    }

    # 1. Standalone Vertex Express passes Config.validate_structured() AND Doctor.
    with patch.dict(os.environ, {"VERTEXAI_API_KEY": "vtx-ready-key-1234"}, clear=True):
        vtx_cfg = Config(litellm_model="vertex_ai/gemini-2.5-pro", **base_kwargs)
        assert [i for i in vtx_cfg.validate_structured() if i.severity == "error"] == []
        rep = run_doctor_diagnostics(vtx_cfg)
        assert rep["checks"]["llm"]["ready"] is True

    # 2. Standalone Azure with base ONLY (no key / no AZURE_AD_TOKEN) fails both Config & Doctor.
    with patch.dict(os.environ, {"AZURE_API_BASE": "https://myres.openai.azure.com"}, clear=True):
        az_noauth = Config(litellm_model="azure/my-dep", **base_kwargs)
        assert any(i.severity == "error" for i in az_noauth.validate_structured())
        rep_az = run_doctor_diagnostics(az_noauth)
        assert rep_az["checks"]["llm"]["ready"] is False

    # 3. Standalone Cohere with NO key fails both Config & Doctor; WITH COHERE_API_KEY passes both.
    with patch.dict(os.environ, {}, clear=True):
        coh_noauth = Config(litellm_model="cohere/command-a-03-2025", **base_kwargs)
        assert any(i.severity == "error" for i in coh_noauth.validate_structured())
        rep_coh = run_doctor_diagnostics(coh_noauth)
        assert rep_coh["checks"]["llm"]["ready"] is False

    with patch.dict(os.environ, {"COHERE_API_KEY": "cohere-valid-key-1234"}, clear=True):
        coh_ok = Config(litellm_model="cohere/command-a-03-2025", **base_kwargs)
        assert [i for i in coh_ok.validate_structured() if i.severity == "error"] == []
        rep_coh_ok = run_doctor_diagnostics(coh_ok)
        assert rep_coh_ok["checks"]["llm"]["ready"] is True


def test_p1_4_keyless_bedrock_channel_test_and_router_message_length(tmp_path: Any) -> None:
    """P1-4: Keyless Bedrock channel test surfaces gateway_required (not missing_api_key) and router error stays <= 240 chars."""
    from src.core.config_manager import ConfigManager
    from src.services.system_config_service import SystemConfigService

    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    svc = SystemConfigService(manager=ConfigManager(env_path=env_file))
    res = svc.test_llm_channel(
        name="aws_bedrock",
        protocol="bedrock",
        base_url="",
        api_key="",
        models=["bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0"],
    )
    assert res["success"] is False
    assert res["details"]["reason"] == "unsupported_provider_requires_gateway"
    assert res["details"]["hint_code"] == "gateway_required"
    assert "API key" in res["error"]
    assert "BEDROCK_USE_AWS_CREDENTIALS" in res["error"]

    sagemaker = svc.test_llm_channel(
        name="aws_sagemaker", protocol="sagemaker", base_url="", api_key="", models=["sagemaker/my-endpoint"],
    )
    assert sagemaker["details"]["hint_code"] == "gateway_required"
    assert "LLM_CHANNELS=custom" in sagemaker["error"]

    long_alias = "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0"
    router = NativeUnifiedRouter(
        model_list=[{"model_name": long_alias, "litellm_params": {"model": long_alias}}]
    )
    err = router.alias_errors[long_alias]
    assert len(str(err)) <= 240
    assert "LLM_CHANNELS=custom" in str(err)
    assert getattr(err, "alias", None) == long_alias


def test_p1_5_legacy_transport_mode_warns_once_per_process_across_resets(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P1-5: Explicit legacy auto/litellm warns strictly once per process across reset_transport_cache() and honors config."""
    import logging
    from src.llm import transport as transport_mod

    transport_mod._WARNED_DEPRECATED_MODES.clear()
    try:
        with caplog.at_level(logging.WARNING, logger="src.llm.transport"):
            assert transport_mod.resolve_llm_transport_mode("auto") == "native"
            reset_transport_cache()
            assert transport_mod.resolve_llm_transport_mode("auto") == "native"
            assert transport_mod.resolve_llm_transport_mode(config=Config(llm_transport_mode="litellm")) == "native"
            reset_transport_cache()
            assert transport_mod.resolve_llm_transport_mode(config=Config(llm_transport_mode="litellm")) == "native"
            # Default "native" emits zero warnings.
            monkeypatch.delenv("LLM_TRANSPORT_MODE", raising=False)
            assert transport_mod.resolve_llm_transport_mode(config=Config()) == "native"

        all_warns = [r for r in caplog.records if "LLM_TRANSPORT_MODE" in r.getMessage()]
        # Strictly once per process even when switching across legacy mode values or cache resets.
        assert len(all_warns) == 1
        assert "'auto'" in all_warns[0].getMessage()

        # Verify explicit config object triggers warning when process has not yet warned.
        transport_mod._WARNED_DEPRECATED_MODES.clear()
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="src.llm.transport"):
            assert transport_mod.resolve_llm_transport_mode(config=Config(llm_transport_mode="litellm")) == "native"
            reset_transport_cache()
            assert transport_mod.resolve_llm_transport_mode(config=Config(llm_transport_mode="litellm")) == "native"
        cfg_warns = [r for r in caplog.records if "LLM_TRANSPORT_MODE" in r.getMessage()]
        assert len(cfg_warns) == 1
        assert "'litellm'" in cfg_warns[0].getMessage()
    finally:
        transport_mod._WARNED_DEPRECATED_MODES.clear()


def test_round2_p0_screening_never_leaks_openai_key_to_huggingface_and_detects_hf_readiness() -> None:
    """Round 2 P0: Screening resolves per-candidate credentials without leaking OPENAI_API_KEY into HF/fallbacks."""
    from src.llm.transport import use_transport
    from src.services.screening.config import Config as ScreeningConfig
    from src.services.screening.models import Pick
    from src.services.screening.ranker import rank_candidates_with_metadata

    # 1. Direct HF route with ONLY HF_TOKEN configured passes has_llm_config().
    with patch.dict(
        os.environ,
        {
            "LITELLM_MODEL": "huggingface/together/deepseek-ai/DeepSeek-R1",
            "HF_TOKEN": "hf_only_token_123456",
        },
        clear=True,
    ):
        cfg_hf_only = ScreeningConfig.from_env()
        assert cfg_hf_only.llm_api_key == ""
        assert cfg_hf_only.has_llm_config() is True

    # 2. Primary OpenAI route falling back to HF NEVER leaks OPENAI_API_KEY to HF.
    captured: List[httpx.Request] = []
    valid_rank_json = json.dumps(
        {
            "market_view": "neutral",
            "selection_logic": "momentum",
            "portfolio_risk": "low",
            "ranked": [
                {"code": "600519", "llm_score": 88, "confidence": 0.85, "reason": "strong", "risk": "low"}
            ],
        }
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.host == "api.openai.com":
            return httpx.Response(503, json={"error": {"message": "upstream down"}})
        return _openai_chat_ok_response(valid_rank_json)

    cand = Pick(rank=1, code="600519", name="Moutai", screen_score=78.0, final_score=78.0)
    transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(_handler))
    with patch.dict(
        os.environ,
        {
            "LITELLM_MODEL": "openai/gpt-4o",
            "LITELLM_FALLBACK_MODELS": "huggingface/deepinfra/deepseek-ai/DeepSeek-R1",
            "OPENAI_API_KEY": "sk-openai-primary-secret",
            "HF_TOKEN": "hf_fallback_secret_999",
        },
        clear=True,
    ), use_transport(transport):
        cfg_fb = ScreeningConfig.from_env()
        assert cfg_fb.llm_api_key == "sk-openai-primary-secret"
        result = rank_candidates_with_metadata(
            [cand],
            "",
            cfg_fb.llm_api_key,
            cfg_fb.llm_model,
            cfg_fb.llm_base_url,
            fallback_models=cfg_fb.llm_fallback_models,
            max_retries=0,
        )
    assert result.ranked is True
    hf_reqs = [r for r in captured if r.url.host == "router.huggingface.co"]
    assert len(hf_reqs) == 1
    assert hf_reqs[0].headers.get("authorization") == "Bearer hf_fallback_secret_999"
    assert json.loads(hf_reqs[0].content.decode("utf-8"))["model"] == "deepseek-ai/DeepSeek-R1:deepinfra"


def test_round2_p1_azure_responses_channel_dual_header_hf_explicit_base_vision_headers_and_config_validate() -> None:
    """Round 2 P1s: Azure Responses channel parser, Azure dual-header cleanup, tenant pinning, HF explicit base, Vision headers, and Config.validate."""
    from src.llm.transport import use_transport
    from src.services.image_stock_extractor import _call_litellm_vision

    # 1. Azure Responses channel parsing works end-to-end through Config._load_from_env().
    with patch.dict(
        os.environ,
        {
            "LLM_CHANNELS": "az",
            "LLM_AZ_PROTOCOL": "openai",
            "LLM_AZ_API_SURFACE": "responses",
            "LLM_AZ_BASE_URL": "https://myres.openai.azure.com",
            "LLM_AZ_API_KEY": "az-channel-key-1234",
            "LLM_AZ_MODELS": "azure/my-dep",
        },
        clear=True,
    ):
        cfg_az = Config._load_from_env()
        assert len(cfg_az.llm_channels) == 1
        assert cfg_az.llm_channel_config_issues == []
        assert cfg_az.llm_model_list[0]["model_name"] == "azure/my-dep"
        assert cfg_az.llm_model_list[0]["model_info"]["dsa_api_surface"] == "responses"

    # 2. Per-call Authorization header on an Azure api-key deployment emits strictly ONE Authorization header.
    captured: List[httpx.Request] = []
    transport = NativeUnifiedTransport(
        http_transport=httpx.MockTransport(lambda req: (captured.append(req), _openai_chat_ok_response("OK"))[1])
    )
    router = NativeUnifiedRouter(
        model_list=[
            {
                "model_name": "azure/my-dep",
                "litellm_params": {
                    "model": "azure/my-dep",
                    "api_base": "https://myres.openai.azure.com",
                    "extra_headers": {"api-key": "stale-dep-key"},
                },
            }
        ],
        http_transport=httpx.MockTransport(lambda req: (captured.append(req), _openai_chat_ok_response("OK"))[1]),
    )
    router.completion(
        model="azure/my-dep",
        messages=[{"role": "user", "content": "hi"}],
        extra_headers={"Authorization": "Bearer caller-entra-jwt"},
    )
    req_hdrs = {k.lower(): v for k, v in captured[-1].headers.items()}
    assert req_hdrs.get("authorization") == "Bearer caller-entra-jwt"
    assert "api-key" not in req_hdrs

    # 3. Ambient AZURE_AD_TOKEN does NOT cross to arbitrary *.openai.azure.com resources when AZURE_API_BASE is unset.
    with patch.dict(os.environ, {"AZURE_AD_TOKEN": "ambient-entra-token"}, clear=True):
        spec_other = resolve_deployment("azure/my-dep", api_base="https://other-tenant.openai.azure.com")
        assert isinstance(spec_other, DeploymentSpec)
        assert spec_other.api_key == ""

    # 4. HF explicit official base still encodes org/model:provider, including deepinfra.
    spec_hf = resolve_deployment(
        "huggingface/together/deepseek-ai/DeepSeek-R1",
        api_base="https://router.huggingface.co/v1",
        api_key="hf_key_123",
    )
    assert isinstance(spec_hf, DeploymentSpec)
    assert spec_hf.wire_model == "deepseek-ai/DeepSeek-R1:together"

    # 5. Vision YAML alias authenticated via headers: {"api-key": ...} succeeds cleanly.
    vis_captured: List[httpx.Request] = []
    vis_transport = NativeUnifiedTransport(
        http_transport=httpx.MockTransport(
            lambda req: (vis_captured.append(req), _openai_chat_ok_response('{"codes": ["600519"]}'))[1]
        )
    )
    vis_cfg = Config(
        vision_model="azure/vision-hdr",
        llm_model_list=[
            {
                "model_name": "azure/vision-hdr",
                "litellm_params": {
                    "model": "azure/vision-hdr",
                    "api_base": "https://myres.openai.azure.com",
                    "headers": {"api-key": "az-yaml-header-key-999"},
                },
            }
        ],
    )
    with patch("src.services.image_stock_extractor.get_config", return_value=vis_cfg), use_transport(vis_transport):
        out = _call_litellm_vision("aGVsbG8=", "image/png")
    assert "600519" in out
    assert vis_captured[-1].headers.get("api-key") == "az-yaml-header-key-999"

    # 6. Config.validate_structured() propagates missing_api_base for direct azure/test without base.
    with patch.dict(os.environ, {}, clear=True):
        cfg_no_base = Config(
            stock_list=["600519"],
            litellm_model="azure/test",
            llm_model_list=[],
            wechat_webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc",
        )
        errs = [i for i in cfg_no_base.validate_structured() if i.severity == "error"]
        assert any(i.code == "missing_api_base" for i in errs), errs

    # 7. vertex_project "." / ".." rejected & router caps long errors <= 240 chars.
    for bad_p in (".", ".."):
        res_dot = resolve_deployment("vertex_ai/gemini-2.5-flash", params={"vertex_project": bad_p})
        assert isinstance(res_dot, Unsupported) and res_dot.reason == "invalid_deployment_param"

    long_vtx = "vertex_ai/" + ("unsupported-model-" * 20)
    r_long = NativeUnifiedRouter(model_list=[{"model_name": long_vtx, "litellm_params": {"model": long_vtx}}])
    assert len(str(r_long.alias_errors[long_vtx])) <= 240


def test_round3_p0_screening_bare_fallbacks_and_llm_api_key_never_cross_providers() -> None:
    """Round 3 P0: Bare deepseek/claude/gemini fallbacks and LLM_API_KEY never leak cross-provider in screening."""
    from src.llm.transport import use_transport
    from src.services.screening.config import Config as ScreeningConfig
    from src.services.screening.models import Pick
    from src.services.screening.ranker import rank_candidates_with_metadata

    valid_rank_json = json.dumps(
        {
            "market_view": "neutral",
            "selection_logic": "momentum",
            "portfolio_risk": "low",
            "ranked": [
                {"code": "600519", "llm_score": 88, "confidence": 0.85, "reason": "strong", "risk": "low"}
            ],
        }
    )
    cand = Pick(rank=1, code="600519", name="Moutai", screen_score=78.0, final_score=78.0)

    # 1. OpenAI primary + bare deepseek-chat / claude-3-5-sonnet / gemini-2.5-flash fallbacks:
    #    NONE of the non-OpenAI bare fallbacks may receive OPENAI_API_KEY.
    captured_bare: List[httpx.Request] = []

    def _bare_handler(request: httpx.Request) -> httpx.Response:
        captured_bare.append(request)
        if request.url.host == "api.openai.com":
            return httpx.Response(503, json={"error": {"message": "openai down"}})
        if request.url.host == "api.deepseek.com":
            return _openai_chat_ok_response(valid_rank_json)
        return httpx.Response(500, json={"error": {"message": "unexpected"}})

    transport_bare = NativeUnifiedTransport(http_transport=httpx.MockTransport(_bare_handler))
    with patch.dict(
        os.environ,
        {
            "LITELLM_MODEL": "openai/gpt-4o",
            "LITELLM_FALLBACK_MODELS": "claude-3-5-sonnet-latest,gemini-2.5-flash,deepseek-chat",
            "OPENAI_API_KEY": "sk-openai-only-secret",
            "DEEPSEEK_API_KEYS": "sk-ds-plural-1,sk-ds-plural-2",
        },
        clear=True,
    ), use_transport(transport_bare):
        cfg = ScreeningConfig.from_env()
        result = rank_candidates_with_metadata(
            [cand],
            "",
            cfg.llm_api_key,
            cfg.llm_model,
            cfg.llm_base_url,
            fallback_models=cfg.llm_fallback_models,
            max_retries=0,
        )
    assert result.ranked is True
    assert result.model_used == "deepseek-chat"
    for req in captured_bare:
        if req.url.host != "api.openai.com":
            assert "sk-openai-only-secret" not in (req.headers.get("authorization") or "")
            assert "sk-openai-only-secret" not in (req.headers.get("x-api-key") or "")
            assert "sk-openai-only-secret" not in (req.headers.get("x-goog-api-key") or "")
    ds_reqs = [r for r in captured_bare if r.url.host == "api.deepseek.com"]
    assert len(ds_reqs) == 1
    assert ds_reqs[0].headers.get("authorization") == "Bearer sk-ds-plural-1"

    # 2. LLM_API_KEY on primary must NOT override HF_TOKEN on explicit Hugging Face fallback.
    captured_hf: List[httpx.Request] = []

    def _hf_handler(request: httpx.Request) -> httpx.Response:
        captured_hf.append(request)
        if request.url.host == "api.openai.com":
            return httpx.Response(503, json={"error": {"message": "openai down"}})
        return _openai_chat_ok_response(valid_rank_json)

    transport_hf = NativeUnifiedTransport(http_transport=httpx.MockTransport(_hf_handler))
    with patch.dict(
        os.environ,
        {
            "LITELLM_MODEL": "openai/gpt-4o",
            "LITELLM_FALLBACK_MODELS": "huggingface/deepinfra/deepseek-ai/DeepSeek-R1",
            "LLM_API_KEY": "sk-generic-primary-key",
            "HF_TOKEN": "hf-specific-fallback-token",
        },
        clear=True,
    ), use_transport(transport_hf):
        cfg_hf = ScreeningConfig.from_env()
        assert cfg_hf.llm_api_key == "sk-generic-primary-key"
        res_hf = rank_candidates_with_metadata(
            [cand],
            "",
            cfg_hf.llm_api_key,
            cfg_hf.llm_model,
            cfg_hf.llm_base_url,
            fallback_models=cfg_hf.llm_fallback_models,
            max_retries=0,
        )
    assert res_hf.ranked is True
    hf_reqs = [r for r in captured_hf if r.url.host == "router.huggingface.co"]
    assert len(hf_reqs) == 1
    assert hf_reqs[0].headers.get("authorization") == "Bearer hf-specific-fallback-token"


def test_round3_p1_azure_dual_base_pinning_screening_azure_responses_and_plural_readiness() -> None:
    """Round 3 P1-1, P1-2, P1-5: Azure dual-base pinning, screening Azure Responses channel, plural fallback readiness."""
    from src.llm.transport import use_transport
    from src.services.screening.config import Config as ScreeningConfig
    from src.services.screening.models import Pick
    from src.services.screening.ranker import rank_candidates_with_metadata

    # P1-1: AZURE_API_BASE (Res A) + AZURE_AI_API_BASE (Res B) strictly isolate keys & AD tokens.
    with patch.dict(
        os.environ,
        {
            "AZURE_API_BASE": "https://res-a.openai.azure.com",
            "AZURE_AI_API_BASE": "https://res-b.services.ai.azure.com",
            "AZURE_API_KEY": "key-for-res-a",
        },
        clear=True,
    ):
        spec_b = resolve_deployment("azure_ai/dep")
        assert isinstance(spec_b, DeploymentSpec)
        assert "res-b.services.ai.azure.com" in spec_b.endpoint_url
        assert spec_b.api_key == ""

    with patch.dict(
        os.environ,
        {
            "AZURE_API_BASE": "https://res-a.openai.azure.com",
            "AZURE_AI_API_BASE": "https://res-b.services.ai.azure.com",
            "AZURE_AD_TOKEN": "entra-tok-for-res-a",
        },
        clear=True,
    ):
        spec_b_ad = resolve_deployment("azure_ai/dep")
        assert isinstance(spec_b_ad, DeploymentSpec)
        assert spec_b_ad.api_key == ""

    with patch.dict(
        os.environ,
        {
            "AZURE_API_BASE": "https://res-a.openai.azure.com",
            "AZURE_AI_API_BASE": "https://res-b.services.ai.azure.com",
            "AZURE_API_KEY": "key-for-res-a",
            "AZURE_AI_API_KEY": "key-for-res-b",
        },
        clear=True,
    ):
        spec_a = resolve_deployment("azure/dep-a")
        spec_b_ok = resolve_deployment("azure_ai/dep-b")
        assert isinstance(spec_a, DeploymentSpec) and spec_a.api_key == "key-for-res-a"
        assert isinstance(spec_b_ok, DeploymentSpec) and spec_b_ok.api_key == "key-for-res-b"

    # P1-2: Screening routes accepted Azure Responses channel to /openai/v1/responses + api-key + wire_model="my-dep".
    az_captured: List[httpx.Request] = []
    valid_rank_json = json.dumps(
        {
            "market_view": "neutral",
            "selection_logic": "momentum",
            "portfolio_risk": "low",
            "ranked": [
                {"code": "600519", "llm_score": 91, "confidence": 0.9, "reason": "ok", "risk": "low"}
            ],
        }
    )

    def _az_resp_handler(request: httpx.Request) -> httpx.Response:
        az_captured.append(request)
        return httpx.Response(
            200,
            json={
                "id": "resp_az_screen_1",
                "object": "response",
                "model": "my-dep",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": valid_rank_json}],
                    }
                ],
                "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
            },
        )

    transport_az = NativeUnifiedTransport(http_transport=httpx.MockTransport(_az_resp_handler))
    cand = Pick(rank=1, code="600519", name="Moutai", screen_score=80.0, final_score=80.0)
    with patch.dict(
        os.environ,
        {
            "LLM_CHANNELS": "az",
            "LLM_AZ_PROTOCOL": "openai",
            "LLM_AZ_API_SURFACE": "responses",
            "LLM_AZ_BASE_URL": "https://myres.openai.azure.com",
            "LLM_AZ_API_KEY": "az-screen-key-123",
            "LLM_AZ_MODELS": "azure/my-dep",
        },
        clear=True,
    ), use_transport(transport_az):
        scfg = ScreeningConfig.from_env()
        res_az = rank_candidates_with_metadata(
            [cand],
            "",
            scfg.llm_api_key,
            scfg.llm_model,
            scfg.llm_base_url,
            channels=scfg.llm_channels,
            max_retries=0,
        )
    assert res_az.ranked is True
    assert len(az_captured) == 1
    assert str(az_captured[0].url) == "https://myres.openai.azure.com/openai/v1/responses"
    assert az_captured[0].headers.get("api-key") == "az-screen-key-123"
    assert "authorization" not in {k.lower() for k in az_captured[0].headers.keys()}
    assert json.loads(az_captured[0].content.decode("utf-8"))["model"] == "my-dep"

    # P1-5: Keyless HF primary + DeepSeek fallback with DEEPSEEK_API_KEYS passes has_llm_config().
    with patch.dict(
        os.environ,
        {
            "LITELLM_MODEL": "huggingface/meta-llama/Llama-3.3-70B-Instruct",
            "LITELLM_FALLBACK_MODELS": "deepseek/deepseek-chat",
            "DEEPSEEK_API_KEYS": "sk-ds-ready-1,sk-ds-ready-2",
        },
        clear=True,
    ):
        cfg_plural = ScreeningConfig.from_env()
        assert cfg_plural.has_llm_config() is True


def test_round3_p1_vertex_auth_deadline_typeerror_and_secret_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 3 P1-3 & P1-4: No unbounded TypeError retry, post-refresh deadline check, no token echo in missing file error."""
    from src.llm import vertex_auth
    from src.llm.native_types import NativeAuthenticationError, NativeTimeoutError

    vertex_auth.reset_vertex_auth_cache()
    google_pkg = ModuleType("google")
    auth_mod = ModuleType("google.auth")
    transport_pkg = ModuleType("google.auth.transport")
    requests_mod = ModuleType("google.auth.transport.requests")
    oauth2_pkg = ModuleType("google.oauth2")
    sa_mod = ModuleType("google.oauth2.service_account")

    class _DummyReq:
        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            return None

    requests_mod.Request = _DummyReq  # type: ignore[attr-defined]
    sa_mod.Credentials = object  # type: ignore[attr-defined]
    google_pkg.auth = auth_mod  # type: ignore[attr-defined]
    google_pkg.oauth2 = oauth2_pkg  # type: ignore[attr-defined]
    auth_mod.transport = transport_pkg  # type: ignore[attr-defined]
    transport_pkg.requests = requests_mod  # type: ignore[attr-defined]
    oauth2_pkg.service_account = sa_mod  # type: ignore[attr-defined]
    for name, mod in (
        ("google", google_pkg),
        ("google.auth", auth_mod),
        ("google.auth.transport", transport_pkg),
        ("google.auth.transport.requests", requests_mod),
        ("google.oauth2", oauth2_pkg),
        ("google.oauth2.service_account", sa_mod),
    ):
        monkeypatch.setitem(sys.modules, name, mod)

    # 1. P1-3a: Internal TypeError inside google_auth.default(scopes=..., request=...) is NOT retried without request.
    calls = {"count": 0}

    def _boom_default(scopes=None, request=None):
        del scopes, request
        calls["count"] += 1
        raise TypeError("internal discovery type error")

    auth_mod.default = _boom_default  # type: ignore[attr-defined]
    with pytest.raises(NativeAuthenticationError):
        vertex_auth.apply_vertex_adc_auth({}, url="https://aiplatform.googleapis.com/v1/test", timeout=2.0)
    assert calls["count"] == 1

    # 2. P1-3b: Controlled monotonic clock advancing past 1.0s during before_request() raises NativeTimeoutError.
    vertex_auth.reset_vertex_auth_cache()
    clock_state = {"now": 10.0}
    monkeypatch.setattr(vertex_auth.time, "monotonic", lambda: clock_state["now"])

    class _LateCreds:
        def before_request(self, request: Any, method: str, url: str, headers: Dict[str, str]) -> None:
            del request, method, url
            clock_state["now"] += 2.0
            headers["Authorization"] = "Bearer too-late-token"

    auth_mod.default = lambda scopes=None, request=None: (_LateCreds(), "proj")  # type: ignore[attr-defined]
    out_headers: Dict[str, str] = {}
    with pytest.raises(NativeTimeoutError) as exc_info:
        vertex_auth.apply_vertex_adc_auth(out_headers, url="https://aiplatform.googleapis.com/v1/test", timeout=1.0)
    assert exc_info.value.error_code == "vertex_adc_timeout"
    assert "Authorization" not in out_headers

    # 3. P1-4: Missing-file error never echoes a token-like vertex_credentials string.
    secret_like = "ya29.super-secret-token-without-slashes-999"
    with pytest.raises(NativeConfigError) as missing_exc:
        vertex_auth._load_credentials(secret_like)
    assert secret_like not in str(missing_exc.value)
    vertex_auth.reset_vertex_auth_cache()


def test_round3_p2_github_api_key_vertex_project_validate_and_router_post_redaction_cap(tmp_path: Any) -> None:
    """Round 3 P2s: GITHUB_API_BASE + GITHUB_API_KEY, missing_vertex_project in Config/Doctor, router <= 240 chars post-redaction."""
    from src.llm.native_resolve import check_deployment_auth_readiness
    from src.services.doctor_service import run_doctor_diagnostics

    # 1. Explicit GITHUB_API_BASE + GITHUB_API_KEY resolves ready.
    with patch.dict(
        os.environ,
        {
            "GITHUB_API_BASE": "https://models.github.ai/inference",
            "GITHUB_API_KEY": "ghp_explicit_test_key_123",
        },
        clear=True,
    ):
        spec_gh = resolve_deployment("github/openai/gpt-4o")
        assert isinstance(spec_gh, DeploymentSpec)
        assert spec_gh.api_key == "ghp_explicit_test_key_123"
        assert check_deployment_auth_readiness(spec_gh) is None

    # 2. missing_vertex_project emits concrete ConfigIssue code and deduplicates cleanly in Doctor.
    with patch.dict(os.environ, {}, clear=True):
        vtx_missing = Config(
            stock_list=["600519"],
            litellm_model="vertex_ai/gemini-2.5-flash",
            llm_model_list=[],
            wechat_webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc",
            database_path=str(tmp_path / "doc.db"),
            log_dir=str(tmp_path),
        )
        errs = [i for i in vtx_missing.validate_structured() if i.severity == "error"]
        assert any(i.code == "missing_vertex_project" for i in errs), errs
        assert not any(i.field == "LITELLM_CONFIG" for i in errs), errs
        rep = run_doctor_diagnostics(vtx_missing)
        assert rep["checks"]["llm"]["ready"] is False

    # 3. Router alias error stays strictly <= 240 chars even if redaction expands embedded tokens.
    token_detail = "vertex_ai/" + ("sk-1234567890abcdefghij-" * 12)
    r_redacted = NativeUnifiedRouter(
        model_list=[{"model_name": token_detail, "litellm_params": {"model": token_detail}}]
    )
    assert len(str(r_redacted.alias_errors[token_detail])) <= 240


def test_round4_relay_channel_key_isolation_opaque_relay_model_vertex_oserror_and_github_key_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 4: Relay channel never inherits outer provider key across origins, Qwen/Qwen3 keeps OPENAI_BASE_URL, long token OSError sanitized, GITHUB_API_KEY beats GITHUB_TOKEN."""
    from src.llm import vertex_auth
    from src.services.screening.config import Config as ScreeningConfig
    from src.services.screening.ranker import _build_litellm_attempts

    # 1. P0: Bare deepseek-chat with DEEPSEEK_API_KEYS never inherits that key onto a keyless OpenAI relay channel.
    with patch.dict(os.environ, {"DEEPSEEK_API_KEYS": "sk-deepseek-official-secret"}, clear=True):
        attempts = _build_litellm_attempts(
            "deepseek-chat",
            api_key="sk-deepseek-official-secret",
            base_url="",
            channels=[
                {
                    "name": "relay",
                    "protocol": "openai",
                    "base_url": "https://relay.example.com/v1",
                    "api_keys": [],
                    "models": ["openai/deepseek-chat"],
                }
            ],
        )
    assert len(attempts) == 1
    assert attempts[0]["api_base"] == "https://relay.example.com/v1"
    assert "api_key" not in attempts[0]

    # 1b. Same-relay OpenAI channel (with or without explicit outer base URL) preserves key for fallback;
    #     multi-channel fallback binds ANTHROPIC_API_KEYS strictly to the Anthropic-origin channel only.
    from src.services.screening.ranker import _resolve_candidate_credentials

    same_key, same_base, same_prov, same_orig = _resolve_candidate_credentials(
        "openai/gpt-4o-mini",
        primary_model="openai/gpt-4o",
        primary_api_key="sk-same-relay-key",
        primary_base_url="https://relay.example.com/v1",
    )
    assert same_key == "sk-same-relay-key"
    assert same_base == "https://relay.example.com/v1"
    assert same_prov == "openai" and same_orig == ("https", "relay.example.com", 443)

    # Single OpenAI relay channel inheriting OPENAI_API_KEY (no outer base URL) keeps key on both primary & fallback.
    no_base_key, no_base_url, no_base_prov, no_base_orig = _resolve_candidate_credentials(
        "openai/gpt-4o-mini",
        primary_model="openai/gpt-4o",
        primary_api_key="sk-openai-relay-key",
        primary_base_url="",
    )
    relay_attempts = _build_litellm_attempts(
        "openai/gpt-4o-mini",
        api_key=no_base_key,
        base_url=no_base_url,
        channels=[
            {
                "name": "relay",
                "protocol": "openai",
                "base_url": "https://relay.example.com/v1",
                "api_keys": [],
                "models": ["openai/gpt-4o", "openai/gpt-4o-mini"],
            }
        ],
        outer_key_provider=no_base_prov,
        outer_key_origin=no_base_orig,
        primary_model="openai/gpt-4o",
    )
    assert len(relay_attempts) == 1
    assert relay_attempts[0]["api_key"] == "sk-openai-relay-key"

    # Two distinct OpenAI relays (Relay A for primary, Relay B for fallback, no outer base URL):
    # Relay B MUST NOT inherit the primary key that only authenticated Relay A.
    two_relay_attempts = _build_litellm_attempts(
        "openai/gpt-4o-mini",
        api_key=no_base_key,
        base_url=no_base_url,
        channels=[
            {
                "name": "relay_a",
                "protocol": "openai",
                "base_url": "https://relay-a.example.com/v1",
                "api_keys": [],
                "models": ["openai/gpt-4o"],
            },
            {
                "name": "relay_b",
                "protocol": "openai",
                "base_url": "https://relay-b.example.com/v1",
                "api_keys": [],
                "models": ["openai/gpt-4o-mini"],
            },
        ],
        outer_key_provider=no_base_prov,
        outer_key_origin=no_base_orig,
        primary_model="openai/gpt-4o",
    )
    assert len(two_relay_attempts) == 1
    assert two_relay_attempts[0]["api_base"] == "https://relay-b.example.com/v1"
    assert "api_key" not in two_relay_attempts[0]

    # Mixed-origin channels for Anthropic fallback: Anthropic-origin channel gets ANTHROPIC_API_KEYS,
    # while an OpenAI relay channel for the same model NEVER receives ANTHROPIC_API_KEYS.
    with patch.dict(os.environ, {"ANTHROPIC_API_KEYS": "sk-ant-plural-secret"}, clear=True):
        ant_key, ant_base, ant_prov, ant_orig = _resolve_candidate_credentials(
            "claude-3-5-haiku",
            primary_model="anthropic/claude-3-5-sonnet",
            primary_api_key="sk-ant-plural-secret",
            primary_base_url="",
        )
        mixed_attempts = _build_litellm_attempts(
            "claude-3-5-haiku",
            api_key=ant_key,
            base_url=ant_base,
            channels=[
                {
                    "name": "ant_official",
                    "protocol": "anthropic",
                    "base_url": "https://api.anthropic.com",
                    "api_keys": [],
                    "models": ["anthropic/claude-3-5-haiku"],
                },
                {
                    "name": "unrelated_relay",
                    "protocol": "openai",
                    "base_url": "https://relay.example.com/v1",
                    "api_keys": [],
                    "models": ["openai/claude-3-5-haiku"],
                },
            ],
            outer_key_provider=ant_prov,
            outer_key_origin=ant_orig,
        )
    assert len(mixed_attempts) == 2
    assert mixed_attempts[0]["api_base"] == "https://api.anthropic.com"
    assert mixed_attempts[0]["api_key"] == "sk-ant-plural-secret"
    assert mixed_attempts[1]["api_base"] == "https://relay.example.com/v1"
    assert "api_key" not in mixed_attempts[1]

    # 2. P1-1: Opaque relay model ID (Qwen/Qwen3) preserves OPENAI_BASE_URL & OPENAI_API_KEY in screening.
    with patch.dict(
        os.environ,
        {
            "LITELLM_MODEL": "Qwen/Qwen3",
            "OPENAI_BASE_URL": "https://relay.example.com/v1",
            "OPENAI_API_KEY": "sk-relay-qwen-key",
        },
        clear=True,
    ):
        cfg_qwen = ScreeningConfig.from_env()
        assert cfg_qwen.llm_base_url == "https://relay.example.com/v1"
        assert cfg_qwen.llm_api_key == "sk-relay-qwen-key"
        assert cfg_qwen.has_llm_config() is True

    # 3. P1-2: Very long token-like string triggering OSError in Path.is_file() is sanitized cleanly.
    google_pkg = ModuleType("google")
    auth_mod = ModuleType("google.auth")
    oauth2_pkg = ModuleType("google.oauth2")
    sa_mod = ModuleType("google.oauth2.service_account")
    google_pkg.auth = auth_mod  # type: ignore[attr-defined]
    google_pkg.oauth2 = oauth2_pkg  # type: ignore[attr-defined]
    oauth2_pkg.service_account = sa_mod  # type: ignore[attr-defined]
    for name, mod in (
        ("google", google_pkg),
        ("google.auth", auth_mod),
        ("google.oauth2", oauth2_pkg),
        ("google.oauth2.service_account", sa_mod),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    long_secret = "ya29." + ("A" * 400)
    with patch("src.llm.vertex_auth.Path.is_file", side_effect=OSError(36, "File name too long", long_secret)):
        with pytest.raises(NativeConfigError) as exc_info:
            vertex_auth._load_credentials(long_secret)
    assert long_secret not in str(exc_info.value)
    assert exc_info.value.error_code == "invalid_vertex_credentials"

    # 4. P1-3: Explicit GITHUB_API_KEY takes precedence over ambient GITHUB_TOKEN.
    with patch.dict(
        os.environ,
        {
            "GITHUB_API_BASE": "https://models.github.ai/inference",
            "GITHUB_TOKEN": "ghs_ambient_actions_token",
            "GITHUB_API_KEY": "ghp_dedicated_models_key",
        },
        clear=True,
    ):
        spec_gh = resolve_deployment("github/openai/gpt-4o")
        assert isinstance(spec_gh, DeploymentSpec)
        assert spec_gh.api_key == "ghp_dedicated_models_key"
