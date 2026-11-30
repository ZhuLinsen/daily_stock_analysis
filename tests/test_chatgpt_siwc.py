"""Regression coverage for ChatGPT connection ownership and the Responses contract."""

import asyncio
import builtins
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from functools import partial
from http.client import HTTPConnection
import json
import socket
from threading import Event, RLock
from types import SimpleNamespace
from unittest.mock import ANY, Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.v1.endpoints import chatgpt
from src.agent.chatgpt_adapter import ChatGPTToolAdapter
from src.analyzer import GeminiAnalyzer
from src.config import Config
from src.llm.chatgpt_generation_backend import SiwcGenerationBackend
from src.llm.chatgpt_responses import ChatGPTResponse, consume_responses
from src.llm.model_source import ChatGPTModelSource
from src.services.agent_backend_status_service import evaluate_agent_backend_config
from src.services import chatgpt_oauth_service
from src.services.chatgpt_oauth_service import ChatGPTError, ChatGPTOAuthService


SOURCE = ChatGPTModelSource(provider="chatgpt_siwc", connection_id="local", model="test-model")
REGISTRATION = {"issuer": chatgpt_oauth_service.ISSUER, "client_id": "issued", "sub": "account", "label": "Test account"}
MESSAGES = [{"role": "system", "content": "Instructions"}, {"role": "user", "content": "Question"}]
TOOLS = [{"type": "function", "function": {"name": "quote", "parameters": {"type": "object"}}}]


@contextmanager
def _responses_server(monkeypatch, responder):
    from src.llm import chatgpt_responses
    from tests.test_llm_native_runtime import _LoopbackServer

    with _LoopbackServer(responder) as server:
        def connection(host, port, *, timeout, context):
            assert host == "api.openai.com"
            return HTTPConnection("127.0.0.1", server.port, timeout=timeout)

        monkeypatch.setattr(chatgpt_responses, "HTTPSConnection", connection)
        yield server


@pytest.fixture
def responses_server(monkeypatch):
    with ExitStack() as stack:
        yield lambda responder: stack.enter_context(_responses_server(monkeypatch, responder))


def _send_responses_body(handler, body, *, status=200, headers=None):
    if isinstance(body, str):
        body = body.encode()
    handler.send_response(status)
    all_headers = {"Content-Type": "text/event-stream", "Content-Length": str(len(body)), "Connection": "close"}
    all_headers.update(headers or {})
    for key, value in all_headers.items():
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(body)


@pytest.fixture
def oauth(tmp_path, monkeypatch):
    monkeypatch.setattr("src.services.chatgpt_oauth_service.is_auth_enabled", lambda: True)
    service = ChatGPTOAuthService(tmp_path / "private")
    yield service
    service.close()


def token_body(scope="offline_access resource.invoke chatgpt.tokens.use.direct"):
    return {
        "token_type": "Bearer", "access_token": "access-new", "refresh_token": "refresh-new",
        "id_token": "identity", "expires_in": 3600, "scope": scope,
    }


def begin(service):
    service._save({**service.data, "current_registration": "issued", "registrations": {"issued": REGISTRATION}})
    attempt = {"id": "attempt", "loop": None, "registration": REGISTRATION, "expected_client_id": "issued",
               "nonce": "nonce", "verifier": "pkce", "redirect_uri": "redirect"}
    service.pending = attempt
    return attempt


def expire_connection(service):
    service._save({**service.data, "current_registration": "issued", "registrations": {"issued": REGISTRATION}, "connection": {
        "generation": "first", "id": SOURCE.connection_id, "expires_at": 0, "access_token": "access-old",
        "scopes": token_body()["scope"].split(), "refresh_token": "refresh-old",
    }})
    service.models_cache = (SOURCE.connection_id, ({"slug": SOURCE.model},))


def mock_revocation_transport(monkeypatch, handler):
    client = httpx.AsyncClient

    def make_client(**options):
        options.setdefault("transport", httpx.MockTransport(handler))
        return client(**options)

    monkeypatch.setattr(
        chatgpt_oauth_service.httpx, "AsyncClient", make_client,
    )


async def disconnect_in_worker(service, **target):
    return await asyncio.to_thread(service.disconnect, asyncio.get_running_loop(), **(target or {"connection_id": SOURCE.connection_id}))


@pytest.mark.parametrize("subject,fields,error", [
    ("different", {"expires_in": 0}, "chatgpt_invalid_identity"),
    ("account", {"expires_in": 0}, "chatgpt_protocol_error"),
    ("account", {"scope": "openid"}, "chatgpt_plan_permission_required"),
])
def test_exchange_retirement_uses_verified_identity(oauth, monkeypatch, subject, fields, error):
    attempt = begin(oauth)
    monkeypatch.setattr(oauth, "_grant_request", Mock(return_value={**token_body(), **fields}))
    monkeypatch.setattr(oauth, "_revoke_before", Mock(return_value=False))
    identity = Mock(return_value={"sub": subject})
    monkeypatch.setattr(oauth, "_identity", identity)
    oauth._complete(attempt, {"code": ["code"]})
    identity.assert_called_once_with(attempt, "identity", "issued", "nonce")
    assert oauth.status()["error"] == error
    assert oauth.status()["revocations"][0]["owner_kind"] == ("registered" if subject == "account" else "unverified")
    assert set(oauth._load()["unknown"]) == ({"issued"} if subject == "account" else {""})
    assert not oauth.status()["connected"]
    assert oauth.data["current_registration"] == "issued"


def test_malformed_jwks_is_an_identity_error(oauth, monkeypatch):
    jwt = pytest.importorskip("jwt")
    encoded = jwt.encode({}, "fixture" * 5, algorithm="HS256", headers={"kid": "fixture"})
    issuer = chatgpt_oauth_service.ISSUER
    monkeypatch.setattr(oauth, "_grant_request", Mock(side_effect=[
        {"issuer": issuer, "jwks_uri": issuer + "/fixture-jwks"}, {"keys": [None]},
    ]))
    with pytest.raises(ChatGPTError, match="chatgpt_invalid_identity"):
        oauth._identity({}, encoded, "client", "nonce")


@pytest.mark.parametrize("has_refresh", [True, False])
def test_cancel_while_token_exchange_is_in_flight(oauth, monkeypatch, has_refresh):
    attempt = begin(oauth)
    started, finish = Event(), Event()

    def exchange(*args, **kwargs):
        started.set()
        assert finish.wait(5)
        body = token_body()
        if not has_refresh:
            body.pop("refresh_token")
            body["scope"] = "openid"
        return body

    monkeypatch.setattr(oauth, "_grant_request", exchange)
    revoke = Mock(return_value=True)
    monkeypatch.setattr(oauth, "_revoke_before", revoke)
    monkeypatch.setattr(oauth, "_identity", lambda *_: {"sub": "account"})
    with ThreadPoolExecutor() as executor:
        callback = executor.submit(oauth._complete, attempt, {"code": ["code"]})
        try:
            assert started.wait(5)
            asyncio.run(disconnect_in_worker(oauth, attempt_id="attempt"))
        finally:
            finish.set()
        callback.result(timeout=5)
    assert not oauth.status()["connected"]
    with pytest.raises(ChatGPTError, match="chatgpt_target_changed"):
        oauth.disconnect(None, attempt_id="attempt")
    assert bool(oauth.status()["revocations"]) is (not has_refresh)
    if has_refresh:
        assert revoke.call_args.args[1:3] == ("issued", "refresh-new")
    else:
        revoke.assert_not_called()
    assert "access-new" not in (oauth.directory / "connection.json").read_text()


@pytest.mark.parametrize("omitted,overrides,error,saved_refresh", [
    ("refresh_token", {}, None, "refresh-old"),
    (None, {"scope": "openid"}, "chatgpt_plan_permission_required", None),
    (None, {"refresh_token": {"invalid": "object"}}, "chatgpt_refresh_unavailable", "refresh-old"),
], ids=["keep-refresh-token", "reject-narrowed-grant", "reject-malformed-token"])
def test_refresh_uses_existing_credentials_only_for_omitted_fields(
    oauth, monkeypatch, omitted, overrides, error, saved_refresh,
):
    expire_connection(oauth)
    body = {**token_body(), **overrides}
    if omitted:
        del body[omitted]
    monkeypatch.setattr(oauth, "_json", Mock(return_value=body))
    revoke = Mock(return_value=True)
    monkeypatch.setattr(oauth, "_revoke_before", revoke)
    if error:
        with pytest.raises(ChatGPTError, match=error):
            oauth.prepare_request(SOURCE)
    else:
        assert oauth.prepare_request(SOURCE)[0] == "access-new"
    stored = json.loads((oauth.directory / "connection.json").read_text())["connection"]
    assert (stored or {}).get("refresh_token") == saved_refresh
    if stored:
        assert stored["access_token"] == ("access-old" if error else "access-new")
    if error == "chatgpt_plan_permission_required":
        assert revoke.call_args.args[1:3] == ("issued", "refresh-new")
        assert not bool(oauth.status()["revocations"])
    else:
        revoke.assert_not_called()
        assert not oauth.status()["revocations"]
        assert oauth.status()["connected"] is (error is None)


def test_refresh_and_disconnect_serialize_and_reconnect_changes_reference(oauth, monkeypatch):
    expire_connection(oauth)
    refreshing, release = Event(), Event()

    def refresh(*args, **kwargs):
        refreshing.set()
        assert release.wait(5)
        body = token_body()
        del body["scope"]
        return body

    monkeypatch.setattr(oauth, "_json", refresh)

    def revoke(request):
        stored = json.loads((oauth.directory / "connection.json").read_text())
        assert stored["connection"] is None
        assert stored["registrations"]["issued"] == REGISTRATION
        if request.method == "GET":
            return httpx.Response(200, json={
                "issuer": chatgpt_oauth_service.ISSUER,
                "revocation_endpoint": chatgpt_oauth_service.ISSUER + "/fixture-revoke",
            })
        assert parse_qs(request.content.decode())["token"] == ["refresh-new"]
        return httpx.Response(200)

    monkeypatch.setattr(oauth, "_request", Mock(side_effect=AssertionError("Unexpected synchronous HTTP request")))
    mock_revocation_transport(monkeypatch, revoke)
    with ThreadPoolExecutor() as executor:
        dispatch = executor.submit(oauth.prepare_request, SOURCE)
        try:
            assert refreshing.wait(5)
            disconnect = executor.submit(asyncio.run, disconnect_in_worker(oauth))
        finally:
            release.set()
        assert dispatch.result(timeout=5)[0] == "access-new"
        assert disconnect.result(timeout=5)["revocation_confirmed"]

    attempt = begin(oauth)
    monkeypatch.setattr(oauth, "_grant_request", Mock(return_value=token_body()))
    monkeypatch.setattr(oauth, "_identity", lambda *_: {"sub": "account"})
    oauth._complete(attempt, {"code": ["code"]})
    assert oauth.status()["connection_id"] != SOURCE.connection_id
    with pytest.raises(ChatGPTError, match="chatgpt_target_changed"):
        oauth.prepare_request(SOURCE)


def test_disconnect_bounds_lock_wait_and_remote_revocation(oauth, monkeypatch):
    expire_connection(oauth)
    monkeypatch.setattr(chatgpt_oauth_service, "DISCONNECT_LOCK_TIMEOUT", 0.01, raising=False)
    monkeypatch.setattr(chatgpt_oauth_service, "DISCONNECT_TIMEOUT", 0.2, raising=False)
    monkeypatch.setattr(oauth, "_request", Mock(side_effect=AssertionError("Unexpected synchronous HTTP request")))
    remote_finished = Event()
    dns_started = Event()
    finish_dns = Event()

    def slow_dns_lookup():
        dns_started.set()
        assert finish_dns.wait(3)

    async def upstream(request):
        assert request.url == chatgpt_oauth_service.METADATA
        try:
            await asyncio.to_thread(slow_dns_lookup)
        finally:
            remote_finished.set()

    mock_revocation_transport(monkeypatch, upstream)
    with ThreadPoolExecutor() as executor:
        with oauth.lock:
            attempt = executor.submit(asyncio.run, disconnect_in_worker(oauth))
            with pytest.raises(ChatGPTError, match="chatgpt_connection_busy"):
                attempt.result(timeout=1)
            assert oauth.status()["connected"]
            assert not dns_started.is_set()

    async def disconnect_with_slow_dns():
        try:
            assert await asyncio.wait_for(disconnect_in_worker(oauth), timeout=1) == {
                "disconnected": True, "revocation_confirmed": False,
            }
            assert dns_started.is_set()
            assert await asyncio.to_thread(remote_finished.wait, 1)
        finally:
            finish_dns.set()

    asyncio.run(disconnect_with_slow_dns())
    assert json.loads((oauth.directory / "connection.json").read_text())["connection"] is None
    assert not oauth.status()["connected"]


def test_dynamic_registration_retry_keeps_issued_id_without_an_account(oauth, monkeypatch):
    grant = Mock(side_effect=ChatGPTError(
        "chatgpt_http_error", "fixture", status=400, upstream_code="invalid_grant",
    ))
    monkeypatch.setattr(oauth, "_grant_request", grant)
    first = oauth.connect(None)
    first_attempt = oauth.pending
    oauth._complete(first_attempt, {"code": ["expired"], "client_id": ["new-issued"]})
    first_attempt["thread"].join(2)
    assert oauth.status()["retry_id"] == first["attempt_id"]
    assert not oauth.status()["pending"] and not oauth._registrations()

    retried = oauth.connect(None, retry_id=first["attempt_id"])
    retry_attempt = oauth.pending
    first_query = parse_qs(urlsplit(first["authorization_url"]).query)
    retry_query = parse_qs(urlsplit(retried["authorization_url"]).query)
    assert retry_query["client_id"] == ["new-issued"]
    assert retry_query["ext_agent_host_id"] == first_query["ext_agent_host_id"]
    for key in ("state", "nonce", "code_challenge"):
        assert retry_query[key] != first_query[key]
    with pytest.raises(ChatGPTError, match="chatgpt_target_changed"):
        oauth.connect(None, retry_id=first["attempt_id"])
    grant.side_effect = None
    grant.return_value = token_body()
    monkeypatch.setattr(oauth, "_identity", Mock(return_value={"sub": "verified"}))
    oauth._complete(retry_attempt, {"code": ["fresh"]})
    retry_attempt["thread"].join(2)
    assert grant.call_args.kwargs["data"]["client_id"] == "new-issued"
    assert grant.call_args.kwargs["data"]["code"] == "fresh"
    assert oauth.data["current_registration"] == "new-issued"
    assert oauth.status()["retry_id"] is None


@pytest.mark.parametrize("renamed", [False, True], ids=["prior-file", "pending-file"])
def test_uncertain_refresh_write_blocks_second_request_until_reconciled(oauth, monkeypatch, renamed):
    expire_connection(oauth)
    replace = oauth._replace_file
    record = oauth.directory / "connection.json"
    grant = Mock(return_value=token_body())
    monkeypatch.setattr(oauth, "_json", grant)

    def interrupted(data):
        if renamed:
            replace(data)
        raise OSError("fixture write interruption")

    with monkeypatch.context() as fault:
        fault.setattr(oauth, "_replace_file", interrupted)
        fault.setattr(oauth, "_load", Mock(side_effect=OSError("fixture unreadable")))
        with pytest.raises(OSError):
            oauth.prepare_request(SOURCE)
        after_failure = record.read_bytes()
        status = oauth.status()
        assert "restart_required" not in status
        assert not status["connected"] and status["error"] == "chatgpt_store_unavailable"
        with pytest.raises(ChatGPTError, match="chatgpt_store_unavailable"):
            oauth.prepare_request(SOURCE)
        assert record.read_bytes() == after_failure
        grant.assert_not_called()

    status = oauth.status()
    if renamed:
        assert not status["connected"] and status["error"] == "chatgpt_refresh_unavailable"
        assert record.read_bytes() == after_failure
        with pytest.raises(ChatGPTError, match="chatgpt_refresh_unavailable"):
            oauth.prepare_request(SOURCE)
        grant.assert_not_called()
    else:
        assert status["connected"] and record.read_bytes() == after_failure
        # Reconciliation invalidates the catalog cache; use the account's catalog fixture.
        grant.side_effect = [token_body(), {"models": [{"slug": SOURCE.model, "visibility": "list"}]}]
        assert oauth.prepare_request(SOURCE)[0] == "access-new"


@pytest.fixture
def chatgpt_routes(oauth, monkeypatch):
    app = FastAPI()
    app.include_router(chatgpt.router)
    monkeypatch.setattr(chatgpt, "require_chatgpt_access", lambda request: None)
    monkeypatch.setattr(chatgpt, "chatgpt_unavailable_reason", lambda request: None)
    monkeypatch.setattr(chatgpt, "get_chatgpt_service", lambda: oauth)
    return app


@pytest.mark.parametrize("failure", ["unsent", "503", "invalid-json"])
def test_refresh_failure_preserves_credentials_and_blocks_only_unknown_results(oauth, chatgpt_routes, monkeypatch, failure):
    expire_connection(oauth)
    oauth._save({**oauth.data, "host_id": "urn:uuid:fixture"})
    attempts = []

    def upstream(request):
        if request.url == chatgpt_oauth_service.TOKEN:
            attempts.append(parse_qs(request.content.decode())["refresh_token"])
            if len(attempts) > 1:
                assert failure == "unsent"
                return httpx.Response(200, json=token_body())
            if failure == "unsent":
                raise httpx.ConnectTimeout("fixture before sending", request=request)
            if failure == "invalid-json":
                return httpx.Response(200, content=b"invalid JSON")
            return httpx.Response(503, json={"error": "temporarily_unavailable"})
        assert request.url == chatgpt_oauth_service.RESOURCE + "/models"
        assert request.headers["Authorization"] == "Bearer access-new"
        return httpx.Response(200, json={"models": [{"slug": SOURCE.model, "visibility": "list"}]})

    oauth.http.close()
    oauth.http = httpx.Client(transport=httpx.MockTransport(upstream))
    target = {"connection_id": SOURCE.connection_id}
    client = TestClient(chatgpt_routes)
    response = client.get("/models", params={**target, "refresh": True})
    assert response.status_code == 503 and response.json()["detail"]["error"] == "chatgpt_refresh_unavailable"
    record = oauth.directory / "connection.json"
    stored = json.loads(record.read_text())
    assert stored["connection"]["refresh_token"] == "refresh-old"

    if failure == "unsent":
        assert stored["grant_pending"] is None and client.get("/status").json()["connected"]
        assert client.get("/models", params={**target, "refresh": True}).status_code == 200
        assert client.get("/status").json()["connection_id"] == SOURCE.connection_id
        assert attempts == [["refresh-old"], ["refresh-old"]]
        return

    assert stored["grant_pending"]["kind"] == "refresh"
    assert attempts == [["refresh-old"]]
    oauth.close()
    restarted = ChatGPTOAuthService(oauth.directory)
    try:
        monkeypatch.setattr(chatgpt, "get_chatgpt_service", lambda: restarted)
        remote = Mock(side_effect=AssertionError("No request using the uncertain token"))
        monkeypatch.setattr(restarted, "_json", remote)
        status = client.get("/status").json()
        assert not status["connected"] and status["error"] == "chatgpt_refresh_unavailable"
        assert not status["revocations"] and json.loads(record.read_text()) == stored
        actions = {action["kind"]: action["target"] for action in status["actions"]}
        assert actions == {"reauth": {"registration_id": "issued"}, "disconnect": target}
        assert client.get("/models", params=target).status_code == 503
        with pytest.raises(ChatGPTError, match="chatgpt_refresh_unavailable"):
            restarted.prepare_request(SOURCE)

        if failure == "503":
            assert client.post("/connect", json=actions["reauth"]).status_code == 200
            attempt = restarted.pending
            assert client.post("/disconnect", json={"attempt_id": attempt["id"]}).status_code == 200
            attempt["thread"].join(2)
            assert json.loads(record.read_text()) == stored

            def reject_exchange(*_args, **_kwargs):
                assert restarted._load()["connection"] is None
                raise ChatGPTError("chatgpt_http_error", "fixture", status=400, upstream_code="invalid_grant")

            monkeypatch.setattr(restarted, "_grant_request", reject_exchange)
            assert client.post("/connect", json=actions["reauth"]).status_code == 200
            attempt = restarted.pending
            restarted._complete(attempt, {"code": ["fixture"]})
            attempt["thread"].join(2)
            assert restarted._load()["connection"] is None
            assert client.get("/models", params=target).status_code == 409
        remote.assert_not_called()
    finally:
        restarted.close()


@pytest.mark.parametrize("revocation", ["refused", "exiting", "refresh-rejected"])
def test_stale_disconnect_cannot_replace_failed_refresh_retirement(oauth, chatgpt_routes, monkeypatch, revocation):
    expire_connection(oauth)
    target = {"connection_id": SOURCE.connection_id}

    def refresh(request):
        assert request.url == chatgpt_oauth_service.TOKEN
        if revocation == "refresh-rejected":
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(200, json=token_body("offline_access"))

    async def verify():
        loop = asyncio.get_running_loop()
        oauth.loop = loop
        monkeypatch.setattr(chatgpt_oauth_service, "DISCONNECT_TIMEOUT", 0.5)
        exiting, release = asyncio.Event(), asyncio.Event()
        revoked = []

        async def upstream(request):
            if request.url == chatgpt_oauth_service.METADATA:
                return httpx.Response(200, json={
                    "issuer": chatgpt_oauth_service.ISSUER,
                    "revocation_endpoint": chatgpt_oauth_service.ISSUER + "/fixture-revoke",
                })
            form = parse_qs(request.content.decode())
            assert form["client_id"] == ["issued"]
            token, = form["token"]
            revoked.append(token)
            if token == "refresh-old":
                return httpx.Response(200)
            if revocation == "exiting":
                try:
                    await asyncio.sleep(60)
                finally:
                    exiting.set()
                    await release.wait()
            return httpx.Response(400)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=chatgpt_routes), base_url="http://test") as client:
            mock_revocation_transport(monkeypatch, upstream)
            oauth.http.close()
            oauth.http = httpx.Client(transport=httpx.MockTransport(refresh), trust_env=False)
            try:
                with monkeypatch.context() as failed:
                    save = oauth._save
                    def fail_after_pending(data):
                        if data.get("grant_pending"):
                            return save(data)
                        raise OSError("fixture")
                    failed.setattr(oauth, "_save", fail_after_pending)
                    result = await client.get("/models", params={**target, "refresh": True})
                assert result.status_code == 503
                if revocation == "exiting":
                    await asyncio.wait_for(exiting.wait(), timeout=2)
                    assert not oauth.revoking["issued"].done()
                status = (await client.get("/status")).json()
                assert not status["connected"]
                assert bool(status["revocations"]) == (revocation != "refresh-rejected")
                assert status["disconnect_retry_connection_id"] is None
                before = status["revocations"]
                record = oauth.directory / "connection.json"
                previous_file = record.read_bytes()

                stale = await client.post("/disconnect", json=target)
                assert stale.status_code == 409 and stale.json()["detail"]["error"] == "chatgpt_target_changed"
                assert revoked == (["refresh-new"] if revocation in {"refused", "exiting"} else [])
                assert record.read_bytes() == previous_file
                assert oauth.status()["revocations"] == before
                assert (await client.get("/status")).json() == status
            finally:
                release.set()
                finished = oauth.revoking.get("issued")
                if finished:
                    await asyncio.to_thread(finished.result, 2)

    asyncio.run(verify())
    directory = oauth.directory
    oauth.close()
    restarted = ChatGPTOAuthService(directory)
    try:
        assert not restarted.status()["connected"]
        # Even an explicit invalid_grant was only observed in memory; disk still contains the pending refresh.
        assert restarted.status()["error"] == "chatgpt_refresh_unavailable"
        revoke = Mock()
        monkeypatch.setattr(restarted, "_revoke_before", revoke)
        assert restarted.disconnect(None, connection_id=SOURCE.connection_id) == {
            "disconnected": True, "revocation_confirmed": False,
        }
        revoke.assert_not_called()
        assert restarted.status()["revocations"][0]["state"] == "unknown"
    finally:
        restarted.close()


def test_disconnect_write_failure_keeps_the_original_api_target_until_detached(oauth, chatgpt_routes, monkeypatch):
    expire_connection(oauth)
    target = {"connection_id": SOURCE.connection_id}
    previous_end = {"earlier": {"owner": "earlier", "label": "Earlier"}}
    oauth._save({**oauth.data, "unknown": previous_end})
    revoked = []

    def upstream(request):
        if request.url == chatgpt_oauth_service.METADATA:
            return httpx.Response(200, json={
                "issuer": chatgpt_oauth_service.ISSUER,
                "revocation_endpoint": chatgpt_oauth_service.ISSUER + "/fixture-revoke",
            })
        revoked.append(parse_qs(request.content.decode())["token"])
        return httpx.Response(200)

    mock_revocation_transport(monkeypatch, upstream)
    client = TestClient(chatgpt_routes)
    with monkeypatch.context() as failed:
        failed.setattr(oauth, "_save", Mock(side_effect=OSError("fixture")))
        assert client.post("/disconnect", json=target).status_code == 503
    status = client.get("/status").json()
    assert not status["connected"] and status["connection_id"] is None
    assert status["disconnect_retry_connection_id"] == SOURCE.connection_id
    assert revoked == [] and oauth.data["unknown"] == previous_end and status["revocations"]
    assert client.get("/models", params=target).json()["detail"]["error"] == "chatgpt_target_changed"
    connect = client.post("/connect", json={})
    assert connect.status_code == 409 and connect.json()["detail"]["error"] == "chatgpt_connection_busy"
    assert oauth.pending is None

    assert client.post("/disconnect", json=target).json() == {"disconnected": True, "revocation_confirmed": True}
    status = client.get("/status").json()
    assert status["disconnect_retry_connection_id"] is None and status["revocations"][0]["label"] == "Earlier"
    record = oauth.directory / "connection.json"
    after = record.read_bytes()
    stale = client.post("/disconnect", json=target)
    assert stale.status_code == 409 and stale.json()["detail"]["error"] == "chatgpt_target_changed"
    assert revoked == [["refresh-old"]] and record.read_bytes() == after
    assert client.get("/status").json() == status
    assert client.post("/connect", json={"registration_id": "issued"}).status_code == 200


def test_second_write_failure_preserves_local_disconnect_and_live_result(oauth, monkeypatch):
    expire_connection(oauth)
    original_save = oauth._save

    def save(data):
        if not data.get("revocations"):
            raise OSError("fixture")
        original_save(data)

    monkeypatch.setattr(oauth, "_save", save)
    monkeypatch.setattr(oauth, "_revoke_before", Mock(return_value=True))
    result = oauth.disconnect(None, connection_id=SOURCE.connection_id)
    assert result["disconnected"] and result["revocation_confirmed"]
    assert not oauth.status()["connected"] and not bool(oauth.status()["revocations"])
    oauth.data = oauth._load()
    assert not oauth.status()["connected"] and bool(oauth.status()["revocations"])


def test_same_registration_waits_for_revocation_task_exit(oauth, monkeypatch):
    expire_connection(oauth)
    monkeypatch.setattr(chatgpt_oauth_service, "DISCONNECT_TIMEOUT", 0.15)
    finishing, release = Event(), Event()

    async def revoke(*args):
        try:
            await asyncio.sleep(60)
        finally:
            finishing.set()
            while not release.is_set():
                await asyncio.sleep(0.005)

    monkeypatch.setattr(oauth, "_revoke", revoke)

    async def verify():
        loop = asyncio.get_running_loop()
        try:
            result = await disconnect_in_worker(oauth)
            assert result == {"disconnected": True, "revocation_confirmed": False}
            assert await asyncio.to_thread(finishing.wait, 1)
            with pytest.raises(ChatGPTError, match="chatgpt_connection_busy"):
                await asyncio.to_thread(oauth.connect, loop, registration_id="issued")
            different = await asyncio.to_thread(oauth.connect, loop, mode="new")
            assert parse_qs(urlsplit(different["authorization_url"]).query)["client_id"] == ["dynamic_agent_client"]
            dynamic = oauth.pending
            exchange = Mock()
            monkeypatch.setattr(oauth, "_grant_request", exchange)
            await asyncio.to_thread(oauth._complete, dynamic, {"client_id": ["issued"], "code": ["code"]})
            exchange.assert_not_called()
            assert oauth.status()["error"] == "chatgpt_connection_busy"
            await asyncio.to_thread(dynamic["thread"].join, 1)
        finally:
            release.set()
        assert await asyncio.to_thread(oauth.revoking["issued"].result, 1) is False
        await asyncio.to_thread(oauth.connect, loop, registration_id="issued")
        assert bool(oauth.status()["revocations"])

    asyncio.run(verify())


def test_revoke_timeout_before_scheduling_does_not_strand_registration(oauth, monkeypatch):
    callbacks = []
    loop = Mock()
    loop.is_running.return_value = True
    loop.call_soon_threadsafe.side_effect = callbacks.append
    revoke = Mock()
    monkeypatch.setattr(oauth, "_revoke", revoke)
    with oauth.lock:
        assert not oauth._revoke_before(loop, "issued", "fixture", chatgpt_oauth_service.time.monotonic() + 0.02)
    with pytest.raises(ChatGPTError, match="chatgpt_connection_busy"):
        oauth._check_revoking("issued")
    for callback in callbacks:
        callback()
    revoke.assert_not_called()
    loop.create_task.assert_not_called()
    assert oauth.revoking["issued"].done()
    oauth._check_revoking("issued")


def item(text, phase=None):
    result = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}
    if phase:
        result["phase"] = phase
    return result


def done(index, data):
    return {"type": "response.output_item.done", "output_index": index, "item": data}


def completed(*items):
    return {"type": "response.completed", "response": {
        "id": "resp_test", "status": "completed", "model": "test-model", "usage": None, "output": list(items),
    }}


def test_responses_two_observed_output_shapes():
    reasoning = {"type": "reasoning", "encrypted_content": "opaque"}
    assert consume_responses([done(1, item("final")), done(0, reasoning), completed()]).items == [
        reasoning, item("final"),
    ]
    result = consume_responses([done(0, item("done event")), completed(item("terminal", "final_answer"))])
    assert result.items == [item("terminal", "final_answer")]
    assert result.final_text() == "terminal"


@pytest.mark.parametrize("events", [
    [done(0, item("no end"))],
    [{"type": "response.failed", "response": {
        "id": "resp_failed", "error": {"code": "subscription_sharing_usage_limit_exceeded"},
    }}],
    [{"type": "response.incomplete", "response": {
        "id": "resp_incomplete", "incomplete_details": {"reason": "timeout"},
    }}],
    [completed(item("only commentary", "commentary"))],
    [completed()],
])
def test_incomplete_or_nonfinal_output_fails(events):
    with pytest.raises(ChatGPTError):
        consume_responses(events).final_text()


def _call(call_id):
    return {
        "type": "function_call", "namespace": "dsa_market_data", "name": "quote",
        "call_id": call_id, "arguments": "{}",
    }


def test_adapter_replays_two_complete_tool_rounds(monkeypatch):
    upstream = [
        [{"type": "reasoning", "encrypted_content": "opaque"}, _call("first")],
        [_call("second")], [item("final")],
    ]
    captured = []

    def transport(service, source, *, items, **kwargs):
        captured.append(list(items))
        return ChatGPTResponse(upstream[len(captured) - 1], source.model, {})

    monkeypatch.setattr("src.agent.chatgpt_adapter.get_chatgpt_service", lambda: object())
    monkeypatch.setattr("src.agent.chatgpt_adapter.request_responses", transport)
    adapter = ChatGPTToolAdapter(SOURCE, 30)
    messages = [*MESSAGES]
    results = []
    for call_id in ("first", "second"):
        response = adapter.call_with_tools(messages, TOOLS)
        assert response.tool_calls[0].id == call_id
        messages.extend([{"role": "assistant"}, {"role": "tool", "tool_call_id": call_id, "name": "quote", "content": "1"}])
        results.append({"type": "function_call_output", "call_id": call_id, "output": "1"})
    assert adapter.call_with_tools(messages, TOOLS).content == "final"
    assert captured[2] == [MESSAGES[1], *upstream[0], results[0], *upstream[1], results[1]]


@pytest.mark.parametrize("bad", [{"name": "unknown"}, {"call_id": ""}, {"arguments": "[]"}])
def test_adapter_rejects_invalid_calls(monkeypatch, bad):
    monkeypatch.setattr("src.agent.chatgpt_adapter.get_chatgpt_service", lambda: object())
    monkeypatch.setattr("src.agent.chatgpt_adapter.request_responses", lambda *a, **kw:
                        ChatGPTResponse([{**_call("id"), **bad}], SOURCE.model, {}))
    response = ChatGPTToolAdapter(SOURCE, 30).call_with_tools(MESSAGES, TOOLS)
    assert response.provider == "error"
    assert response.tool_calls == []


def test_report_backend_and_chat_factory_without_legacy_keys(monkeypatch):
    from src.agent.factory import build_agent_chat_executor

    config = Config()
    monkeypatch.setattr("src.services.agent_backend_status_service.get_chatgpt_service",
                        lambda: SimpleNamespace(validate=lambda source: None))
    monkeypatch.setattr("src.analyzer.GeminiAnalyzer._init_litellm", Mock(side_effect=AssertionError("legacy init")))
    monkeypatch.setattr("src.agent.llm_adapter.LLMToolAdapter", Mock(side_effect=AssertionError("legacy adapter")))
    backend = SiwcGenerationBackend(SOURCE, 30)
    analyzer = GeminiAnalyzer(config=config, generation_backend=backend, generation_source=SOURCE)
    assert analyzer.is_available()
    assert analyzer.get_generation_backend_identity() == (SOURCE.provider, SOURCE.model)
    assert evaluate_agent_backend_config(config, model_source=SOURCE)["available"]
    executor = build_agent_chat_executor(config, model_source=SOURCE)
    assert executor.backend.backend_id == SOURCE.provider
    assert not executor.include_provider_trace


def test_report_failure_keeps_safe_error_and_never_retries(monkeypatch):
    config = Config(generation_fallback_backend="litellm")
    backend = SiwcGenerationBackend(SOURCE, 30)
    analyzer = GeminiAnalyzer(config=config, generation_backend=backend, generation_source=SOURCE)
    monkeypatch.setattr("src.llm.chatgpt_generation_backend.get_chatgpt_service", lambda: object())
    request = Mock(side_effect=ChatGPTError(
        "chatgpt_inference_failed", "Request failed", upstream_code="usage_limit", request_id="req_safe",
    ))
    monkeypatch.setattr("src.llm.chatgpt_generation_backend.request_responses", request)
    result = analyzer.analyze({"code": "600519", "today": {}})
    assert not result.success
    assert "usage_limit" in result.error_message and "req_safe" in result.error_message
    assert request.call_count == 1


def test_model_source_may_be_omitted_but_not_null():
    from pydantic import ValidationError
    from api.v1.endpoints.agent import ChatRequest
    from api.v1.schemas.analysis import AnalyzeRequest

    for schema, payload in ((AnalyzeRequest, {"stock_code": "600519"}), (ChatRequest, {"message": "Hello"})):
        assert schema.model_validate(payload).model_source is None
        with pytest.raises(ValidationError) as error:
            schema.model_validate({**payload, "model_source": None})
        assert error.value.errors()[0]["loc"][0] == "model_source"


def test_connection_endpoints_require_local_admin_and_same_origin(oauth, monkeypatch, tmp_path):
    from api.app import create_app
    app = create_app(tmp_path / "no-static")
    monkeypatch.setattr("api.middlewares.auth.is_auth_enabled", lambda: False)
    path = "/api/v1/chatgpt"
    from src.auth import COOKIE_NAME
    monkeypatch.setattr("src.auth.is_auth_enabled", lambda: False)
    origin = "http://127.0.0.1:8765"
    client = TestClient(app, base_url=origin)
    app.state.chatgpt_start_error = "chatgpt_store_unavailable"
    assert client.get(path + "/status").json() == {
        "available": False, "connected": False, "error": "chatgpt_deployment_unsupported",
    }
    app.state.chatgpt_origin = origin
    assert client.get(path + "/status").json() == {
        "available": False, "connected": False, "error": "chatgpt_admin_auth_required",
    }
    monkeypatch.setattr("src.auth.is_auth_enabled", lambda: True)
    monkeypatch.setattr("src.auth.verify_session", lambda cookie: cookie == "valid")
    assert client.get(path + "/status").json() == {
        "available": False, "connected": False, "error": "chatgpt_store_unavailable", "restart_required": True,
    }
    app.state.chatgpt_start_error = None
    assert client.get(path + "/status").status_code == 401
    client.cookies.set(COOKIE_NAME, "valid")
    assert client.post(path + "/disconnect", json={"connection_id": "local"}).status_code == 403
    assert client.get(path + "/status", headers={"Host": "testserver"}).status_code == 403
    def upstream(request):
        if request.url == chatgpt_oauth_service.METADATA:
            return httpx.Response(200, json={
                "issuer": chatgpt_oauth_service.ISSUER,
                "revocation_endpoint": chatgpt_oauth_service.ISSUER + "/fixture-revoke",
            })
        assert parse_qs(request.content.decode())["token"] == ["refresh-old"]
        return httpx.Response(200)

    expire_connection(oauth)
    mock_revocation_transport(monkeypatch, upstream)
    monkeypatch.setattr(chatgpt, "get_chatgpt_service", lambda: oauth)
    headers = {"Origin": app.state.chatgpt_origin}
    stale = client.post(path + "/disconnect", headers=headers, json={"connection_id": "older"})
    assert stale.status_code == 409 and oauth.status()["connected"]
    response = client.post(path + "/disconnect", headers=headers, json={"connection_id": "local"})
    assert response.json() == {"disconnected": True, "revocation_confirmed": True}
    assert not client.get(path + "/status").json()["connected"]
    expire_connection(oauth)
    error = ChatGPTError("chatgpt_http_error", "fixture", upstream_code="invalid_grant")
    monkeypatch.setattr(oauth, "_json", Mock(side_effect=error))
    response = client.get(path + "/models", params={"connection_id": SOURCE.connection_id, "refresh": True})
    assert response.status_code == 400 and response.json()["error"] == "chatgpt_reauthorization_required"
    assert not client.get(path + "/status").json()["connected"]


@pytest.mark.parametrize("cache_telemetry_enabled", [True, False], ids=["cache_enabled", "cache_disabled"])
def test_responses_sends_only_selected_model_and_reuses_complete_done_item(oauth, monkeypatch, tmp_path,
                                                                       cache_telemetry_enabled, responses_server):
    from src.llm.chatgpt_responses import request_responses
    from src.storage import DatabaseManager, LLMUsage

    monkeypatch.setattr(Config, "_instance", Config(llm_prompt_cache_telemetry_enabled=cache_telemetry_enabled))

    call = _call("native-http-test")
    call.update(id="fc_test", status="completed")
    events = [
        {"type": "response.output_item.done", "output_index": 0, "sequence_number": 0, "item": call},
        {"type": "response.completed", "sequence_number": 1, "response": {
            "id": "resp_test", "status": "completed", "model": SOURCE.model, "output": [],
            "usage": {
                "input_tokens": 36741, "input_tokens_details": {"cached_tokens": 34944},
                "output_tokens": 38, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 36779,
            },
        }},
    ]

    def upstream(request, handler):
        assert request["path"] == "/v1/responses"
        headers = request["headers"]
        assert headers["authorization"] == "Bearer access-old"
        assert "openai-organization" not in headers and "openai-project" not in headers
        payload = request["body"]
        assert payload == {
            "model": SOURCE.model, "input": MESSAGES[1:], "instructions": "Instructions",
            "store": False, "stream": True, "tools": [namespace], "tool_choice": "auto",
        }
        _send_responses_body(handler, "".join(f"data: {json.dumps(event)}\n\n" for event in events))

    namespace = {"type": "namespace", "name": "dsa_market_data", "tools": [
        {"type": "function", **TOOLS[0]["function"], "strict": False},
    ]}
    monkeypatch.setenv("OPENAI_API_KEY", "legacy")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://legacy.invalid/v1")
    monkeypatch.setenv("OPENAI_ORG_ID", "legacy-organization")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "legacy-project")
    responses_server(upstream)
    expire_connection(oauth)
    oauth._save({**oauth.data, "connection": {**oauth.data["connection"], "expires_at": 9999999999}})
    ensure_active = Mock(wraps=oauth.ensure_active)
    monkeypatch.setattr(oauth, "ensure_active", ensure_active)
    db = DatabaseManager(f"sqlite:///{tmp_path / 'usage.db'}")
    monkeypatch.setattr(DatabaseManager, "get_instance", lambda: db)
    response = request_responses(
        oauth, SOURCE, call_type="agent", items=MESSAGES[1:], instructions="Instructions", timeout=5, tools=[namespace],
    )
    assert response.items == [call]
    assert response.usage["provider"] == SOURCE.provider
    assert response.usage["prompt_tokens"] == 36741
    assert response.usage["completion_tokens"] == 38
    assert response.usage["total_tokens"] == 36779
    ensure_active.assert_called_once_with(SOURCE)
    if cache_telemetry_enabled:
        assert response.usage["normalized_cache_read_tokens"] == 34944
    else:
        with db.session_scope() as session:
            row = session.query(LLMUsage).one()
            assert (row.prompt_tokens, row.completion_tokens, row.total_tokens) == (36741, 38, 36779)
            assert row.provider == SOURCE.provider
            assert row.provider_usage_json is None
            assert row.normalized_cache_read_tokens is None
            assert row.cache_observation is None


def test_analysis_accepted_source_and_skill_survive_queue_delay(monkeypatch):
    from concurrent.futures import Future
    from api.v1.endpoints import analysis
    from api.v1.schemas.analysis import AnalyzeRequest
    from src.services.task_queue import AnalysisTaskQueue
    from src.services.analysis_service import AnalysisService

    class DeferredExecutor:
        def submit(self, work, *args):
            self.run = lambda: work(*args)
            return Future()

    monkeypatch.setattr(AnalysisTaskQueue, "_instance", None)
    executor = DeferredExecutor()
    queue = AnalysisTaskQueue()
    queue._executor = executor
    config = Config(agent_mode=False, agent_skills=["all"])
    monkeypatch.setattr(analysis, "get_task_queue", lambda: queue)
    monkeypatch.setattr(analysis, "_resolve_analysis_input", lambda code: (code, None))
    validate = Mock()
    monkeypatch.setattr(analysis, "validate_chatgpt_source", validate)
    request = AnalyzeRequest(stock_code="600519", async_mode=True, notify=False, model_source=SOURCE)
    assert analysis.trigger_analysis(request, config).status_code == 202
    config.agent_mode = True
    config.agent_skills = ["changed"]
    config.litellm_model = "changed/old-model"
    service = Mock(return_value={"stock_name": "test"})
    monkeypatch.setattr(AnalysisService, "analyze_stock", service)
    executor.run()
    assert service.call_args.kwargs["model_source"] == SOURCE
    assert service.call_args.kwargs["skills"] == ["all"]
    assert service.call_args.kwargs["send_notification"] is False
    validate.assert_called_once_with(None, SOURCE)


@pytest.mark.parametrize("stream", [False, True])
def test_chat_explicit_source_uses_real_status_factory_and_persists_failure(tmp_path, monkeypatch, stream):
    from api.v1.endpoints import agent
    from src.auth import COOKIE_NAME
    from src.services.agent_chat_session_service import AgentChatSessionService
    from src.storage import DatabaseManager

    origin = "http://127.0.0.1:8765"
    app = FastAPI()
    app.state.chatgpt_origin = origin
    app.include_router(agent.router)
    db = DatabaseManager(f"sqlite:///{tmp_path / 'chat.db'}")
    app.dependency_overrides[agent.get_agent_chat_session_service] = lambda: AgentChatSessionService(db)
    monkeypatch.setattr("src.auth.is_auth_enabled", lambda: True)
    monkeypatch.setattr("src.auth.verify_session", lambda cookie: cookie == "valid")
    monkeypatch.setattr(agent, "get_config", lambda: Config())
    service = SimpleNamespace(
        validate=Mock(), ensure_inference_allowed=Mock(), lock=RLock(),
        status=lambda: {"available": True, "connection_id": SOURCE.connection_id, "account_label": "Fixture"},
    )
    monkeypatch.setattr(chatgpt_oauth_service, "get_chatgpt_service", lambda: service)
    monkeypatch.setattr("src.services.agent_backend_status_service.get_chatgpt_service", lambda: service)
    monkeypatch.setattr("src.agent.chatgpt_adapter.get_chatgpt_service", lambda: service)
    upstream = Mock(side_effect=ChatGPTError("chatgpt_timeout", "request timed out"))
    monkeypatch.setattr("src.agent.chatgpt_adapter.request_responses", upstream)
    client = TestClient(app, base_url=origin)
    client.cookies.set(COOKIE_NAME, "valid")
    assert client.get("/status", params=SOURCE.model_dump()).json()["available"]
    endpoint = "/chat/stream" if stream else "/chat"
    preview = client.get("/chat/sessions/siwc-failed-chat", params={"chatgpt_connection_id": SOURCE.connection_id}).json()["chatgpt_preview"]
    response = client.post(endpoint, headers={"Origin": origin}, json={
        "snapshot_id": preview["snapshot_id"], "message": "你好", "session_id": "siwc-failed-chat", "model_source": SOURCE.model_dump(),
    })
    assert response.status_code == 200
    assert "chatgpt_timeout" in response.text
    if stream:
        assert '"type": "accepted"' in response.text
    else:
        assert not response.json()["success"]
    upstream.assert_called_once()
    visible = db.get_visible_conversation_messages("siwc-failed-chat")
    assert [(entry["role"], entry["content"]) for entry in visible] == [
        ("user", "你好"), ("assistant", "[分析失败] chatgpt_timeout · request timed out"),
    ]


def test_newest_successful_catalog_owns_validation(oauth, monkeypatch):
    expire_connection(oauth)
    monkeypatch.setattr(oauth, "_bearer", lambda _: "fixture")
    entered, release = Event(), Event()

    def catalog(*args, **kwargs):
        slug = SOURCE.model
        if not entered.is_set():
            entered.set()
            assert release.wait(3)
            slug = "older-model"
        return {"models": [{"slug": value, "visibility": "list"} for value in (slug, "", "  ")]}

    monkeypatch.setattr(oauth, "_json", catalog)
    with ThreadPoolExecutor() as executor:
        older = executor.submit(oauth.models, SOURCE.connection_id, refresh=True)
        try:
            assert entered.wait(2)
            newest = oauth.models(SOURCE.connection_id, refresh=True)
        finally:
            release.set()
        assert older.result(timeout=2) == newest
    assert [model["slug"] for model in newest] == [SOURCE.model]
    oauth.validate(SOURCE)


def test_switching_saved_accounts_reuses_registration_and_host(oauth, monkeypatch):
    oauth._save({"current_registration": "issued", "registrations": {"issued": REGISTRATION}, "host_id": "original-host"})
    grants = [token_body("openid"), token_body(), token_body()]
    monkeypatch.setattr(oauth, "_grant_request", Mock(side_effect=grants))
    revoke = Mock(side_effect=[True, False])
    monkeypatch.setattr(oauth, "_revoke_before", revoke)
    monkeypatch.setattr(oauth, "_identity", lambda attempt, *args: {
        "sub": "account" if attempt["registration"] else "other", "email": "same@example.org",
    })

    def authorize(registration_id, issued, *, on_started=None):
        started = oauth.connect(None, registration_id=registration_id, mode=None if registration_id else "new")
        params = parse_qs(urlsplit(started["authorization_url"]).query)
        attempt = oauth.pending
        if on_started is not None:
            on_started()
        oauth._complete(attempt, {"client_id": [issued], "code": ["fixture"]})
        attempt["thread"].join(2)
        return params

    authorize("issued", "issued")
    assert oauth.status()["error"] == "chatgpt_plan_permission_required"
    assert "id_token_hint" not in authorize(None, "other-client")
    status = oauth.status()
    assert set(oauth._registrations()) == {"issued", "other-client"}
    assert [a["kind"] for a in status["actions"]] == ["disconnect"]
    assert oauth.disconnect(None, connection_id=status["connection_id"])["revocation_confirmed"] is False
    assert oauth._load()["identity"] is None
    pause_id = None

    def cap_during_reauthorization():
        nonlocal pause_id
        oauth._pause_usage((chatgpt_oauth_service.ISSUER, "issued", REGISTRATION["sub"]))
        pause_id = oauth._load()["registrations"]["issued"]["usage_pause_id"]

    params = authorize("issued", "issued", on_started=cap_during_reauthorization)
    assert "id_token_hint" not in params
    assert params["prompt"] == ["consent"]
    assert params["client_id"] == ["issued"] and params["ext_agent_host_id"] == ["original-host"]
    status = oauth.status()
    assert status["connected"] and oauth.data["current_registration"] == "issued"
    assert pause_id and status["usage_pause_id"] == pause_id == oauth._load()["registrations"]["issued"]["usage_pause_id"]


def test_signed_in_identity_survives_grant_cleanup_and_can_sign_out(oauth, chatgpt_routes, monkeypatch):
    attempt = begin(oauth)
    monkeypatch.setattr(oauth, "_identity", Mock(return_value={"sub": "account"}))
    body = {**token_body("openid"), "id_token": "fixture-id-token"}
    monkeypatch.setattr(oauth, "_grant_request", Mock(return_value=body))

    def finish_unused_grant(*_args):
        status = oauth.status()
        assert status["pending"] and not status["actions"]
        with pytest.raises(ChatGPTError, match="chatgpt_target_changed"):
            oauth.disconnect(None, attempt_id=attempt["id"])
        return True

    monkeypatch.setattr(oauth, "_revoke_before", finish_unused_grant)
    oauth._complete(attempt, {"code": ["fixture"]})
    oauth.close()

    restarted = ChatGPTOAuthService(oauth.directory)
    try:
        monkeypatch.setattr(chatgpt, "get_chatgpt_service", lambda: restarted)
        revoke = Mock()
        monkeypatch.setattr(restarted, "_revoke_before", revoke)
        client = TestClient(chatgpt_routes)
        status = client.get("/status")
        assert not status.json()["connected"]
        assert body["id_token"] not in status.text
        actions = {action["kind"]: action["target"] for action in status.json()["actions"]}
        target = actions["sign_out"]
        grant = client.post("/connect", json=actions["grant_plan"])
        assert grant.headers["cache-control"] == "no-store"
        params = parse_qs(urlsplit(grant.json()["authorization_url"]).query)
        assert params["client_id"] == ["issued"]
        assert params["id_token_hint"] == [body["id_token"]]
        assert params["prompt"] == ["consent"]

        assert client.post("/disconnect", json=target).json()["detail"]["error"] == "chatgpt_connection_busy"
        upgrade = restarted.pending
        assert client.post("/disconnect", json={"attempt_id": upgrade["id"]}).status_code == 200
        upgrade["thread"].join(2)
        with monkeypatch.context() as failed:
            failed.setattr(restarted, "_replace_file", Mock(side_effect=OSError("fixture")))
            assert client.post("/disconnect", json=target).status_code == 503
        assert client.post("/disconnect", json=target).json() == {
            "disconnected": True, "revocation_confirmed": None,
        }
        assert client.post("/disconnect", json=target).status_code == 409
        assert restarted._load()["identity"] is None
        revoke.assert_not_called()

        returning = client.post("/connect", json={"registration_id": "issued"})
        params = parse_qs(urlsplit(returning.json()["authorization_url"]).query)
        assert params["client_id"] == ["issued"]
        assert params["prompt"] == ["consent"]
        assert "id_token_hint" not in params
    finally:
        restarted.close()


@pytest.mark.parametrize("failure", ["save", "malformed"])
def test_failed_activation_never_publishes_credentials(oauth, monkeypatch, failure):
    attempt = begin(oauth)
    body = token_body()
    if failure == "malformed":
        body["refresh_token"] = {"invalid": True}
    else:
        save = oauth._save
        def fail_activation(data):
            if data.get("connection"):
                raise OSError("fixture")
            save(data)
        monkeypatch.setattr(oauth, "_save", fail_activation)
    monkeypatch.setattr(oauth, "_grant_request", Mock(return_value=body))
    monkeypatch.setattr(oauth, "_identity", lambda *_: {"sub": "account"})
    revoke = Mock(return_value=True)
    monkeypatch.setattr(oauth, "_revoke_before", revoke)
    oauth._complete(attempt, {"code": ["code"]})
    assert not oauth.status()["connected"] and oauth.pending is None
    if failure == "save":
        assert revoke.call_args.args[1:3] == ("issued", "refresh-new")
    else:
        assert oauth.status()["error"] == "chatgpt_protocol_error"
        revoke.assert_not_called()


@pytest.mark.parametrize("renamed", [False, True], ids=["pending-exchange", "active-connection"])
def test_reconcile_activation_uses_file_before_treating_issued_token_as_unused(oauth, monkeypatch, renamed):
    attempt = begin(oauth)
    replace = oauth._replace_file
    revoke = Mock()
    monkeypatch.setattr(oauth, "_grant_request", Mock(return_value=token_body()))
    monkeypatch.setattr(oauth, "_identity", Mock(return_value={"sub": REGISTRATION["sub"]}))
    monkeypatch.setattr(oauth, "_revoke_before", revoke)

    def interrupt_activation(data):
        if not data.get("connection"):
            return replace(data)
        if renamed:
            replace(data)
        raise OSError("fixture ambiguous activation")

    with monkeypatch.context() as fault:
        fault.setattr(oauth, "_replace_file", interrupt_activation)
        fault.setattr(oauth, "_load", Mock(side_effect=OSError("fixture unreadable")))
        oauth._complete(attempt, {"code": ["fixture"]})
        assert not oauth.status()["connected"]
    status = oauth.status()
    revoke.assert_not_called()
    assert status["connected"] is renamed
    if renamed:
        assert not status["revocations"] and oauth._load()["connection"]["id"] == status["connection_id"]
    else:
        assert status["revocations"][0]["label"] == "Test account (issued)"
        assert oauth._load()["connection"] is None
        assert oauth._load().get("identity") is None


def test_completed_calls_reach_ledger_before_local_validation(oauth, monkeypatch, tmp_path, responses_server):
    from src.agent.runner import run_agent_loop
    from src.agent.tools.registry import ToolRegistry
    from src.storage import DatabaseManager, LLMUsage

    config = Config(llm_prompt_cache_telemetry_enabled=False)
    db = DatabaseManager(f"sqlite:///{tmp_path / 'completed.db'}")
    monkeypatch.setattr(Config, "_instance", config)
    monkeypatch.setattr(DatabaseManager, "get_instance", lambda: db)
    expire_connection(oauth)
    oauth._save({**oauth.data, "connection": {**oauth.data["connection"], "expires_at": 9999999999}})
    monkeypatch.setattr("src.llm.chatgpt_generation_backend.get_chatgpt_service", lambda: oauth)
    monkeypatch.setattr("src.agent.chatgpt_adapter.get_chatgpt_service", lambda: oauth)
    completions = iter([('{"sentiment_score":50}', 13), ('{"sentiment_score":60}', 21), ("invalid", 8), ("", 34)])

    def upstream(request, handler):
        content, tokens = next(completions)
        event = {"type": "response.completed", "sequence_number": 1, "response": {
            "id": f"fixture-{tokens}", "status": "completed", "model": SOURCE.model,
            "output": [item(content)], "usage": {"input_tokens": tokens, "output_tokens": 0, "total_tokens": tokens},
        }}
        _send_responses_body(handler, f"data: {json.dumps(event)}\n\n")

    responses_server(upstream)
    analyzer = GeminiAnalyzer(config=config, generation_backend=SiwcGenerationBackend(SOURCE, 5), generation_source=SOURCE)
    monkeypatch.setattr(analyzer, "_check_content_integrity", Mock(side_effect=[(False, ["analysis_summary"]), (True, [])]))
    assert analyzer.analyze({"code": "600519", "today": {}}).success
    invalid_report = analyzer.analyze({"code": "600519", "today": {}})
    assert not invalid_report.success
    assert "invalid_json" in invalid_report.error_message
    assert "fixture-8" in invalid_report.error_message
    result = run_agent_loop(messages=MESSAGES.copy(), tool_registry=ToolRegistry(), llm_adapter=ChatGPTToolAdapter(SOURCE, 5))
    assert not result.success and result.total_tokens == 34
    with db.session_scope() as session:
        rows = session.query(LLMUsage).order_by(LLMUsage.id).all()
        assert [(r.call_type, r.stock_code, r.total_tokens) for r in rows] == [
            ("analysis", "600519", 13), ("analysis", "600519", 21), ("analysis", "600519", 8), ("agent", None, 34),
        ]
        assert all(r.cache_observation is None for r in rows)


@pytest.mark.parametrize("timeout_a", [False, True], ids=["valid-old-revision", "expired"])
def test_revocation_updates_only_its_registration_across_new_revision(oauth, monkeypatch, timeout_a):
    expire_connection(oauth)
    monkeypatch.setattr(oauth, "_grant_request", Mock(return_value=token_body()))
    monkeypatch.setattr(oauth, "_identity", Mock(return_value={"sub": "b", "name": "Account B"}))
    monkeypatch.setattr(chatgpt_oauth_service, "DISCONNECT_TIMEOUT", 1 if timeout_a else 10)

    async def verify():
        entered, release = asyncio.Event(), asyncio.Event()

        async def issuer(request):
            if request.method == "GET":
                return httpx.Response(200, json={
                    "issuer": chatgpt_oauth_service.ISSUER, "revocation_endpoint": chatgpt_oauth_service.ISSUER + "/revoke",
                })
            if parse_qs(request.content.decode())["client_id"] == ["issued"]:
                entered.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    await release.wait()
            return httpx.Response(200)

        mock_revocation_transport(monkeypatch, issuer)
        a = asyncio.create_task(disconnect_in_worker(oauth))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            pending = oauth._load()
            assert "refresh-old" not in json.dumps(pending)
            assert oauth.status()["revocations"][0]["state"] == "pending"
            loop = asyncio.get_running_loop()
            await asyncio.to_thread(oauth.connect, loop, mode="new")
            attempt = oauth.pending
            await asyncio.to_thread(oauth._complete, attempt, {"code": ["fixture"], "client_id": ["registered-b"]})
            b = oauth.status()
            assert b["connected"] and b["account_label"].startswith("Account B")
            ended = await disconnect_in_worker(oauth, connection_id=b["connection_id"])
            assert ended["revocation_confirmed"] and oauth._load()["revision"] > pending["revision"]
            if not timeout_a:
                release.set()
            assert (await a)["revocation_confirmed"] is (not timeout_a)
        finally:
            release.set()
            await a

    asyncio.run(verify())
    oauth.close()
    restarted = ChatGPTOAuthService(oauth.directory)
    try:
        warnings = restarted.status()["revocations"]
        assert warnings == ([{"state": "unknown", "operation_id": None, "owner_kind": "registered",
                              "label": "Test account (issued)"}] if timeout_a else [])
        assert restarted.data["current_registration"] == "registered-b" and not restarted.status()["connected"]
    finally:
        restarted.close()


def test_unknown_state_is_not_consumed(tmp_path):
    folder = tmp_path / "private"
    folder.mkdir(mode=0o700)
    path = folder / "connection.json"
    path.write_text(json.dumps({"schema_version": 9, "revision": 1}))
    path.chmod(0o600)
    original = path.read_bytes()

    with pytest.raises(ValueError, match="Unsupported ChatGPT credential record"):
        ChatGPTOAuthService(folder)

    assert path.read_bytes() == original


def test_chatgpt_preview_matches_wire_payload_and_conflicts_before_accept(oauth, tmp_path, monkeypatch, responses_server):
    from api.v1.endpoints import agent
    from src.agent.chat_executor import AgentChatExecutor
    from src.market_context import get_market_guidelines
    from src.auth import COOKIE_NAME
    from src.services.agent_chat_session_service import AgentChatSessionService
    from src.storage import DatabaseManager

    expire_connection(oauth)
    oauth._save({**oauth.data, "connection": {**oauth.data["connection"], "expires_at": 9999999999}})
    origin = "http://127.0.0.1:8765"
    app = FastAPI()
    app.state.chatgpt_origin = origin
    app.include_router(agent.router)
    db = DatabaseManager(f"sqlite:///{tmp_path / 'preview.db'}")
    session_id = "long-session"
    config = Config(report_language="en")
    sessions = AgentChatSessionService(db)
    lookup_rows = {
        "600519": (("600519.SH", "贵州茅台", "stock"),),
        "300750": (("300750.SZ", "宁德时代", "stock"),),
    }
    monkeypatch.setattr("src.services.agent_chat_session_service.get_chat_stock_lookup", lambda: {
        "codes": {**lookup_rows, "600519.SH": lookup_rows["600519"], "300750.SZ": lookup_rows["300750"]},
        "names": {"贵州茅台": lookup_rows["600519"], "宁德时代": lookup_rows["300750"]},
        "index_rows": [],
    })
    for n in range(120):
        db.save_conversation_message(session_id, "user" if n % 2 == 0 else "assistant", f"history-{n}")
    app.dependency_overrides[agent.get_agent_chat_session_service] = lambda: sessions
    monkeypatch.setattr("src.auth.is_auth_enabled", lambda: True)
    monkeypatch.setattr("src.auth.verify_session", lambda cookie: cookie == "fixture")
    monkeypatch.setattr(agent, "get_config", lambda: config)
    monkeypatch.setattr(chatgpt_oauth_service, "get_chatgpt_service", lambda: oauth)
    monkeypatch.setattr("src.services.agent_backend_status_service.get_chatgpt_service", lambda: oauth)
    monkeypatch.setattr("src.agent.chatgpt_adapter.get_chatgpt_service", lambda: oauth)
    client = TestClient(app, base_url=origin)
    client.cookies.set(COOKIE_NAME, "fixture")
    calls = []

    def upstream(request, handler):
        calls.append(request["body"])
        event = {"type": "response.completed", "sequence_number": 1, "response": {
            "id": "fixture-preview", "status": "completed", "model": SOURCE.model,
            "output": [item("fixture visible reply")],
        }}
        _send_responses_body(handler, f"data: {json.dumps(event)}\n\n")

    responses_server(upstream)

    original_execute = AgentChatExecutor.execute_turn
    scopes = []

    def execute(executor, turn, **kwargs):
        scopes.append(turn.prepared.stock_scope.expected_stock_code)
        return original_execute(executor, turn, **kwargs)

    monkeypatch.setattr(AgentChatExecutor, "execute_turn", execute)

    def read(hint=None):
        return client.get("/chat/sessions/" + session_id, params={"chatgpt_connection_id": SOURCE.connection_id, **(hint or {})}).json()["chatgpt_preview"]

    def send(preview, endpoint="/chat", message="你好", hint=None):
        return client.post(endpoint, headers={"Origin": origin}, json={
            "message": message, "session_id": session_id, "snapshot_id": preview["snapshot_id"],
            "model_source": SOURCE.model_dump(), "context": {"previous_analysis_summary": "NOT_APPROVED", **(hint or {})},
        })

    preview = read()
    assert [m["content"] for m in preview["messages"]] == [f"history-{n}" for n in range(100, 120)]
    for role in ("assistant", "user"):
        db.save_conversation_message(session_id, role, "other tab")
        size = len(db.read_chat_session_snapshot(session_id)["messages"])
        assert send(preview, "/chat/stream").status_code == 409
        assert send(preview).status_code == 409
        assert len(db.read_chat_session_snapshot(session_id)["messages"]) == size and not calls
        preview = read()
    # Insert a reply after preflight and before the actual SQLite accept transaction.
    commit = db.commit_chat_user_turn

    def accept_after_reply(*args, **kwargs):
        db.save_conversation_message(session_id, "assistant", "concurrent reply")
        return commit(*args, **kwargs)

    with monkeypatch.context() as concurrent:
        concurrent.setattr(db, "commit_chat_user_turn", accept_after_reply)
        assert send(preview, "/chat/stream").status_code == 409
    rows = db.read_chat_session_snapshot(session_id)["messages"]
    assert rows[-1]["content"] == "concurrent reply" and not calls
    assert all(row["content"] != "你好" for row in rows)
    db.save_conversation_user_turn(session_id, "saved selection", ["ma_golden_cross"])
    preview = read()
    response = send(preview)
    assert response.status_code == 200 and "fixture visible reply" in response.text
    assert db.get_conversation_session_selected_skill_ids(session_id) == ["ma_golden_cross"]
    assert len(calls) == 1 and "NOT_APPROVED" not in json.dumps(calls)
    assert calls[0]["input"] == [{"role": row["role"], "content": row["content"]} for row in preview["messages"]] + [
        {"role": "user", "content": "你好"},
    ]
    for endpoint in ("/chat", "/chat/stream"):
        sessions.commit_user_turn(sessions.prepare_session_turn(config, session_id, "切换到 600519"))
        confirmed = read()
        assert confirmed["stock"]["stock_code"] == "600519"
        response = send(confirmed, endpoint, "切换到 AAPL")
        assert response.status_code == 200 and "fixture visible reply" in response.text
        inbound = response.json() if endpoint == "/chat" else json.loads(response.text.split("\n")[0][6:])
        assert inbound["active_stock_context"]["stock_code"] == scopes[-1] == "AAPL"
        assert db.read_chat_session_snapshot(session_id)["active_stock_context"]["stock_code"] == "AAPL"
        payload = calls[-1]
        assert '"stock_code": "AAPL"' in payload["instructions"]
        assert '"stock_code": "600519"' not in payload["instructions"]
        assert get_market_guidelines("AAPL", "en") in payload["instructions"]
        assert "Reply in English." in payload["instructions"] and "NOT_APPROVED" not in json.dumps(payload)
        assert payload["input"] == [{"role": row["role"], "content": row["content"]} for row in confirmed["messages"]] + [
            {"role": "user", "content": "切换到 AAPL"},
        ]

    named = send(read(), message="切换到宁德时代")
    assert named.json()["active_stock_context"]["stock_code"] == scopes[-1] == "300750"
    assert '"stock_code": "300750"' in calls[-1]["instructions"]
    count = len(calls)
    explicit = {"stock_code": "300750", "stock_name": "宁德时代"}
    conflict = send(read(explicit), message="切换到贵州茅台", hint=explicit)
    assert conflict.json()["active_stock_context"]["stock_code"] == "300750"
    assert conflict.json()["answer_backend"] is None and len(calls) == count

    bound = read()
    db.delete_conversation_session(session_id)
    db.ensure_chat_session_generation(session_id)
    assert send(bound).status_code == 409 and not db.read_chat_session_snapshot(session_id)["messages"]
    preview = read()
    with monkeypatch.context() as storage:
        storage.setattr(oauth, "_unconfirmed_digest", "fixture")
        storage.setattr(oauth, "_load", Mock(side_effect=OSError("fixture unreadable")))
        failed_preview = client.get(f"/chat/sessions/{session_id}", params={"chatgpt_connection_id": SOURCE.connection_id})
        assert failed_preview.status_code == 503
        assert failed_preview.json()["detail"]["error"] == "chatgpt_store_unavailable"
    oauth.disconnect(None, connection_id=SOURCE.connection_id)
    assert send(preview).status_code == 409 and len(calls) == count


@pytest.mark.parametrize("error_transport", ["http", "sse"])
def test_usage_pause_rejects_new_reports_and_chat_until_explicit_resume(
    oauth, tmp_path, monkeypatch, error_transport, responses_server,
):
    from api.v1.endpoints import agent, analysis
    from src.auth import COOKIE_NAME
    from src.llm.chatgpt_responses import request_responses
    from src.services.agent_chat_session_service import AgentChatSessionService
    from src.storage import DatabaseManager

    expire_connection(oauth)
    oauth._save({**oauth.data, "connection": {**oauth.data["connection"], "expires_at": 9999999999}})
    origin = "http://127.0.0.1:8765"
    app = FastAPI()
    app.state.chatgpt_origin = origin
    app.include_router(agent.router)
    app.include_router(analysis.router, prefix="/analysis")
    app.include_router(chatgpt.router, prefix="/chatgpt")
    db = DatabaseManager(f"sqlite:///{tmp_path / 'usage-pause.db'}")
    config = Config()
    app.dependency_overrides[agent.get_agent_chat_session_service] = lambda: AgentChatSessionService(db)
    app.dependency_overrides[analysis.get_config_dep] = lambda: config
    monkeypatch.setattr(agent, "get_config", lambda: config)
    monkeypatch.setattr("src.auth.is_auth_enabled", lambda: True)
    monkeypatch.setattr("src.auth.verify_session", lambda cookie: cookie == "fixture")
    monkeypatch.setattr(chatgpt_oauth_service, "get_chatgpt_service", lambda: service)
    monkeypatch.setattr(chatgpt, "get_chatgpt_service", lambda: service)
    monkeypatch.setattr("src.services.agent_backend_status_service.get_chatgpt_service", lambda: service)
    monkeypatch.setattr("src.agent.chatgpt_adapter.get_chatgpt_service", lambda: service)
    queue = Mock()
    monkeypatch.setattr(analysis, "get_task_queue", queue)
    service = oauth

    def limit(handler):
        error = {"code": chatgpt_oauth_service.UPSTREAM_USAGE_LIMIT, "message": "Fixture cap"}
        if error_transport == "http":
            _send_responses_body(handler, json.dumps({"error": error}), status=429)
        else:
            event = {"type": "response.failed", "sequence_number": 1, "response": {
                "id": "fixture-cap", "status": "failed", "model": SOURCE.model, "output": [], "error": error,
            }}
            _send_responses_body(handler, f"data: {json.dumps(event)}\n\n")

    def ask():
        return request_responses(service, SOURCE, call_type="analysis", items=MESSAGES[1:], instructions="fixture", timeout=5)

    def already_dispatched(handler):
        with pytest.raises(ChatGPTError, match="chatgpt_usage_limit_paused"):
            ask()
        event = {"type": "response.completed", "sequence_number": 1, "response": {
            "id": "accepted-before-cap", "status": "completed", "model": SOURCE.model,
            "output": [item("still completes")],
        }}
        _send_responses_body(handler, f"data: {json.dumps(event)}\n\n")

    post = Mock(side_effect=[
        partial(_send_responses_body, body=json.dumps({
            "error": {"code": "rate_limit_exceeded", "message": "Fixture rate limit"},
        }), status=429),
        limit, already_dispatched, limit, limit,
    ])

    def upstream(request, handler):
        assert request["path"] == "/v1/responses"
        post()(handler)

    responses_server(upstream)
    client = TestClient(app, base_url=origin)
    client.cookies.set(COOKIE_NAME, "fixture")
    headers = {"Origin": origin}
    report = {"stock_code": "600519", "async_mode": True, "notify": False, "model_source": SOURCE.model_dump()}
    preview = client.get("/chat/sessions/limited", params={"chatgpt_connection_id": SOURCE.connection_id}).json()["chatgpt_preview"]
    chat = {"session_id": "limited", "message": "分析 600519", "snapshot_id": preview["snapshot_id"], "model_source": SOURCE.model_dump()}

    with pytest.raises(ChatGPTError, match="rate_limit_exceeded"):
        ask()
    assert service.status()["usage_pause_id"] is None
    with monkeypatch.context() as disk:
        disk.setattr(oauth, "_replace_file", Mock(side_effect=OSError("readable old file")))
        with pytest.raises(ChatGPTError, match="chatgpt_usage_limit_paused"):
            ask()
        pause_id = client.get("/chatgpt/status").json()["usage_pause_id"]
        assert pause_id and "usage_pause_id" not in oauth._load()["registrations"]["issued"]
        service.models_cache = None
        for route, payload in (("/analysis/analyze", report), ("/chat/stream", chat)):
            rejected = client.post(route, json=payload, headers=headers)
            assert rejected.status_code == 429
            assert rejected.json()["detail"]["error"] == "chatgpt_usage_limit_paused"
        assert not db.get_visible_conversation_messages("limited")
        queue.assert_not_called()
        assert post.call_count == 2
        target = {"connection_id": SOURCE.connection_id, "usage_pause_id": pause_id}
        assert client.post("/chatgpt/usage/resume", json=target, headers=headers).status_code == 503
        assert service.status()["usage_pause_id"] == pause_id

    assert client.get("/chatgpt/status").json()["usage_pause_id"] == pause_id
    assert oauth._load()["registrations"]["issued"]["usage_pause_id"] == pause_id
    revision = oauth.data["revision"]
    oauth.close()
    service = ChatGPTOAuthService(tmp_path / "private")
    try:
        assert client.get("/chatgpt/status").json()["usage_pause_id"] == pause_id
        assert client.post("/analysis/analyze", json=report, headers=headers).status_code == 429
        assert client.post("/chatgpt/usage/resume", json=target, headers=headers).status_code == 200
        assert service.data["revision"] == revision + 1 and service.status()["usage_pause_id"] is None
        assert post.call_count == 2
        service.models_cache = (SOURCE.connection_id, ({"slug": SOURCE.model},))
        # Land the next cap after model validation and before accepting the turn.
        select_backend = agent._select_agent_chat_backend
        def select_and_hit_cap(*args, **kwargs):
            backend = select_backend(*args, **kwargs)
            assert ask().final_text() == "still completes"
            return backend

        with monkeypatch.context() as race:
            race.setattr(agent, "_select_agent_chat_backend", select_and_hit_cap)
            rejected = client.post("/chat/stream", json=chat, headers=headers)
        assert rejected.status_code == 429 and rejected.json()["detail"]["error"] == "chatgpt_usage_limit_paused"
        assert not db.get_visible_conversation_messages("limited")
        assert post.call_count == 4
        next_pause_id = service.status()["usage_pause_id"]
        assert next_pause_id != pause_id
        assert client.post("/chatgpt/usage/resume", json=target, headers=headers).status_code == 409

        target["usage_pause_id"] = next_pause_id
        assert client.post("/chatgpt/usage/resume", json=target, headers=headers).status_code == 200
        failed_stream = client.post("/chat/stream", json=chat, headers=headers)
        assert failed_stream.status_code == 200
        events = [json.loads(line[6:]) for line in failed_stream.text.splitlines() if line.startswith("data: ")]
        assert events[0]["type"] == "accepted"
        assert events[-1]["type"] == "done" and events[-1]["error_code"] == "chatgpt_usage_limit_paused"
        assert service.status()["usage_pause_id"] and post.call_count == 5
    finally:
        service.close()


def test_chatgpt_inference_maps_uncertain_storage_consistently(oauth, monkeypatch):
    from fastapi import HTTPException

    from api import deps
    from api.v1.endpoints import agent

    oauth._unconfirmed_digest = "fixture"
    config = Config()
    monkeypatch.setattr(deps, "require_chatgpt_access", Mock())
    monkeypatch.setattr(chatgpt_oauth_service, "get_chatgpt_service", lambda: oauth)
    monkeypatch.setattr("src.services.agent_backend_status_service.get_chatgpt_service", lambda: oauth)

    with pytest.raises(HTTPException, match="chatgpt_store_unavailable") as report:
        deps.validate_chatgpt_source(None, SOURCE)
    with pytest.raises(HTTPException, match="chatgpt_store_unavailable") as chat:
        agent._select_agent_chat_backend(config, model_source=SOURCE)
    monkeypatch.setattr(agent, "_select_agent_chat_backend", Mock(return_value="chatgpt_siwc"))
    with pytest.raises(HTTPException, match="chatgpt_store_unavailable") as locked_chat:
        agent._prepare_confirmed_request(SimpleNamespace(model_source=SOURCE), config, "fixture", Mock())

    assert (report.value.status_code, chat.value.status_code, locked_chat.value.status_code) == (503, 503, 503)


def test_usage_pause_wins_over_late_readback_of_resume(oauth, monkeypatch):
    expire_connection(oauth)
    owner = oauth._usage_owner()
    oauth._pause_usage(owner)
    pause_id = oauth.status()["usage_pause_id"]
    replace = oauth._replace_file

    def lose_readback(data):
        replace(data)
        raise OSError("uncertain rename result")

    with monkeypatch.context() as disk:
        disk.setattr(oauth, "_replace_file", lose_readback)
        disk.setattr(oauth, "_load", Mock(side_effect=OSError("unreadable")))
        with pytest.raises(OSError):
            oauth.resume_usage(connection_id=SOURCE.connection_id, usage_pause_id=pause_id)
        oauth._pause_usage(owner)
        new_pause_id = oauth._usage_pause_id(owner)
        assert new_pause_id != pause_id
        oauth._pause_usage(owner)
        assert oauth._usage_pause_id(owner) == new_pause_id
        # An already dispatched success still uses the same live connection.
        oauth.ensure_active(SOURCE)

    assert oauth.status()["usage_pause_id"] == new_pause_id
    assert oauth._load()["registrations"]["issued"]["usage_pause_id"] == new_pause_id
    with pytest.raises(ChatGPTError, match="chatgpt_usage_limit_paused"):
        oauth.validate(SOURCE)


def _native_report_and_tools(tmp_path):
    from datetime import date
    import pandas as pd

    from api.v1.endpoints import agent, history
    from data_provider import DataFetcherManager
    from src.agent.factory import get_tool_registry
    from src.auth import COOKIE_NAME
    from src.services.agent_chat_session_service import AgentChatSessionService
    from src.services.analysis_service import AnalysisService
    from src.services.portfolio_service import PortfolioService
    from src.utils.data_processing import parse_json_field
    from src.storage import DatabaseManager, LLMUsage
    from tests.test_llm_native_runtime import _send_chunked_sse

    db = DatabaseManager(f"sqlite:///{tmp_path / 'native.db'}")
    origin = "http://127.0.0.1:8765"
    app = FastAPI()
    app.state.chatgpt_origin = origin
    app.include_router(agent.router, prefix="/agent")
    app.include_router(history.router, prefix="/history")
    app.dependency_overrides[agent.get_agent_chat_session_service] = lambda: AgentChatSessionService(db)
    client = TestClient(app, base_url=origin)
    client.cookies.set(COOKIE_NAME, "fixture")
    report_summary = "Fixture report found a 125.50 close."
    bars = pd.DataFrame([
        {"date": date(2026, 1, 5), "open": 120, "high": 123, "low": 119, "close": 122, "volume": 800},
        {"date": date(2026, 1, 6), "open": 122, "high": 126, "low": 121, "close": 125.50, "volume": 900},
    ])
    report_body = {
        "sentiment_score": 50, "operation_advice": "观望", "analysis_summary": report_summary,
        "dashboard": {
            "core_conclusion": {"one_sentence": report_summary},
            "intelligence": {"risk_alerts": ["Fixture risk"]},
            "battle_plan": {"sniper_points": {"stop_loss": 118}},
            "phase_decision": {
                "phase_context": {}, "action_window": "Next trading day", "immediate_action": "Wait",
                "watch_conditions": [], "next_check_time": "After the open", "confidence_reason": "Fixture",
                "data_limitations": [],
            },
        },
    }
    reasoning = {"type": "reasoning", "encrypted_content": "opaque", "id": "reasoning"}
    first, second = [
        {"type": "function_call", "namespace": "dsa_market_data", "name": "get_daily_history",
         "arguments": json.dumps({"stock_code": "600519", "days": days}), "call_id": f"fixture-call-{days}"}
        for days in (1, 2)
    ]
    outputs = [[item(json.dumps(report_body), "final_answer")], [reasoning, first], [second],
               [item("The fixture close was 125.50 after 122.", "final_answer")],
               [{**first, "name": "get_portfolio_snapshot", "call_id": "fixture-portfolio", "arguments": "{}"}]]
    payloads = []

    def upstream(request, handler):
        assert request["method"] == "POST" and request["path"] == "/v1/responses"
        assert request["headers"]["authorization"] == "Bearer access-old"
        assert request["headers"]["accept"] == "text/event-stream"
        payload = request["body"]
        assert payload["model"] == SOURCE.model and payload["stream"] is True and payload["store"] is False
        assert {"temperature", "max_output_tokens", "previous_response_id"}.isdisjoint(payload)
        output = outputs[len(payloads)]
        payloads.append(payload)
        event = completed(*output)
        event["response"].update(usage={"input_tokens": 5, "output_tokens": 2, "total_tokens": 7})
        _send_chunked_sse(handler, [f"data: {json.dumps(event)}\n\n".encode()], content_type=None)

    with pytest.MonkeyPatch.context() as patch, _responses_server(patch, upstream):
        patch.setattr(Config, "_instance", Config(
            enable_realtime_quote=False, daily_market_context_enabled=False,
        ))
        patch.setattr(DatabaseManager, "get_instance", lambda: db)
        patch.setattr("src.auth.is_auth_enabled", lambda: True)
        patch.setattr("src.auth.verify_session", lambda cookie: cookie == "fixture")
        patch.setattr(chatgpt_oauth_service, "is_auth_enabled", lambda: True)
        patch.setattr(DataFetcherManager, "get_stock_name", lambda *_args, **_kwargs: "贵州茅台")
        patch.setattr(DataFetcherManager, "get_daily_data", lambda *_args, **_kwargs: (bars, "fixed OHLCV"))
        patch.setattr(DataFetcherManager, "get_chip_distribution", lambda *_: None)
        patch.setattr(DataFetcherManager, "get_fundamental_context",
                      lambda *_args, **_kwargs: {"market": "cn", "boards": {"status": "not_supported"}})
        patch.setattr("src.services.history_loader.load_history_df", lambda code, **_: (bars, "db_cache"))
        service = ChatGPTOAuthService(tmp_path / "credentials")
        try:
            expire_connection(service)
            service._save({**service.data, "connection": {**service.data["connection"], "expires_at": 9999999999}})
            patch.setattr(chatgpt_oauth_service, "get_chatgpt_service", lambda: service)
            patch.setattr("src.llm.chatgpt_generation_backend.get_chatgpt_service", lambda: service)
            patch.setattr("src.agent.chatgpt_adapter.get_chatgpt_service", lambda: service)
            patch.setattr("src.services.agent_backend_status_service.get_chatgpt_service", lambda: service)

            analysis = AnalysisService()
            report = analysis.analyze_stock("600519", query_id="native-report", send_notification=False, model_source=SOURCE)
            assert report is not None, analysis.last_error
            history_rows = db.get_analysis_history(query_id="native-report")
            assert len(history_rows) == 1
            saved_report = client.get(f"/history/{history_rows[0].id}")
            assert saved_report.status_code == 200, saved_report.text
            assert saved_report.json()["summary"]["analysis_summary"] == report_summary
            assert SOURCE.model in saved_report.json()["meta"]["model_used"]
            raw_report = parse_json_field(history_rows[0].raw_result)
            assert raw_report["llm_provider"] == SOURCE.provider
            assert "connection_id" not in raw_report

            session_id = "native-chat"
            session_url = f"/agent/chat/sessions/{session_id}"
            db.save_conversation_message(session_id, "user", "What was the recent price?")
            db.save_conversation_message(session_id, "assistant", "I'll check the daily bars.")
            preview = client.get(session_url, params={"chatgpt_connection_id": SOURCE.connection_id}).json()["chatgpt_preview"]
            question = "分析600519的日线"
            response = client.post("/agent/chat", headers={"Origin": origin}, json={
                "message": question, "session_id": session_id, "snapshot_id": preview["snapshot_id"],
                "model_source": SOURCE.model_dump(),
            })
            assert response.status_code == 200, response.text
            answer = response.json()
            assert answer["success"] and answer["content"] == "The fixture close was 125.50 after 122."
            assert answer["answer_backend"] == SOURCE.provider
            assert client.get(session_url).json()["messages"][-1]["backend"] == SOURCE.provider
            assert len(payloads) == 4
            assert "125.5" in json.dumps(payloads[0]["input"])
            assert payloads[0]["instructions"] and "tools" not in payloads[0]
            _, initial, followup, final = payloads
            assert initial["input"] == [
                {"role": row["role"], "content": row["content"]} for row in preview["messages"]
            ] + [{"role": "user", "content": question}]
            assert '"stock_code": "600519"' in initial["instructions"]
            assert initial["tools"][0]["name"] == "dsa_market_data"
            names = {tool["name"] for tool in initial["tools"][0]["tools"]}
            assert "get_daily_history" in names and "get_portfolio_snapshot" not in names
            assert "get_portfolio_snapshot" in get_tool_registry()
            assert followup["input"][:-1] == initial["input"] + [reasoning, first]
            assert final["input"][:-1] == followup["input"] + [second]
            for payload, call, expected_closes in ((followup, first, [125.5]), (final, second, [122, 125.5])):
                output = payload["input"][-1]
                assert output["type"] == "function_call_output" and output["call_id"] == call["call_id"]
                result_body = json.loads(output["output"])
                assert result_body["code"] == "600519" and result_body["source"] == "db_cache"
                assert [row["close"] for row in result_body["data"]] == expected_closes
            with db.session_scope() as session:
                rows = session.query(LLMUsage).order_by(LLMUsage.id).all()
                assert [(row.call_type, row.total_tokens) for row in rows] == [
                    ("analysis", 7), ("agent", 7), ("agent", 7), ("agent", 7),
                ]

            holdings = Mock(return_value={"accounts": [{"account_name": "fixture-private-portfolio"}]})
            patch.setattr(PortfolioService, "get_portfolio_snapshot", holdings)
            preview = client.get(session_url, params={"chatgpt_connection_id": SOURCE.connection_id}).json()["chatgpt_preview"]
            blocked = client.post("/agent/chat", headers={"Origin": origin}, json={
                "message": "分析600519", "session_id": session_id, "snapshot_id": preview["snapshot_id"],
                "model_source": SOURCE.model_dump(),
            })
            assert blocked.status_code == 200 and not blocked.json()["success"]
            assert "unknown tool" in blocked.json()["error"]
            assert len(payloads) == 5
            holdings.assert_not_called()
        finally:
            service.close()


def test_native_report_and_two_tool_rounds_without_sdk_imports(tmp_path):
    import subprocess
    import sys

    result = subprocess.run([sys.executable, "-c", """
import importlib.abc
import sys
from pathlib import Path

blocked = {"litellm", "openai"}
attempts = []

class BlockProviderSDKs(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in blocked:
            attempts.append(fullname)
            raise AssertionError(f"Unexpected provider SDK import: {fullname}")

sys.meta_path.insert(0, BlockProviderSDKs())
from tests.test_chatgpt_siwc import _native_report_and_tools
_native_report_and_tools(Path(sys.argv[1]))
assert not attempts
assert not blocked.intersection(sys.modules)
""", str(tmp_path)], capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("ending", ["completed", "deadline", "cancelled"])
def test_native_response_releases_auth_lock_and_closes_resources(oauth, monkeypatch, ending, responses_server):
    from concurrent.futures import CancelledError
    from src.core.stock_execution_context import StockCancellationToken, set_current_stock_cancellation
    from src.llm import chatgpt_responses
    from tests.test_llm_native_runtime import _send_chunked_sse

    expire_connection(oauth)
    oauth._save({**oauth.data, "connection": {**oauth.data["connection"], "expires_at": 9999999999}})
    clock = [0]
    monkeypatch.setattr(chatgpt_responses, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    token = StockCancellationToken()

    def upstream(request, handler):
        _send_chunked_sse(handler, [b": still here\n\n", f"data: {json.dumps(completed(item('done')))}\n\n".encode()])

    server = responses_server(upstream)
    connect = chatgpt_responses.HTTPSConnection
    closed = []

    def tracked(*args, **kwargs):
        conn = connect(*args, **kwargs)
        original_close = conn.close
        original_getresponse = conn.getresponse

        def close():
            closed.append("connection")
            original_close()

        def getresponse():
            response = original_getresponse()
            read = response.read1
            close_response = response.close

            def read1(size):
                with ThreadPoolExecutor(max_workers=1) as executor:
                    assert executor.submit(oauth.status).result(timeout=3)["connected"]
                data = read(size)
                clock[0] = 6
                if ending == "cancelled":
                    token.request_cancel()
                return data

            def response_close():
                closed.append("response")
                close_response()

            response.read1 = read1
            response.close = response_close
            return response

        conn.close = close
        conn.getresponse = getresponse
        return conn

    monkeypatch.setattr(chatgpt_responses, "HTTPSConnection", tracked)
    previous = set_current_stock_cancellation(token)
    try:
        def ask():
            return chatgpt_responses.request_responses(
                oauth, SOURCE, call_type="analysis", items=MESSAGES[1:], instructions="Fixture",
                timeout=10 if ending == "completed" else 5,
            )

        if ending == "completed":
            assert ask().final_text() == "done"
        elif ending == "cancelled":
            with pytest.raises(CancelledError, match="Stock analysis cancelled"):
                ask()
        else:
            with pytest.raises(ChatGPTError, match="chatgpt_timeout"):
                ask()
    finally:
        set_current_stock_cancellation(previous)
    assert [request["path"] for request in server.requests] == ["/v1/responses"]
    assert {"connection", "response"} == set(closed)


@pytest.mark.parametrize("waiting", ["headers", "error-body"])
def test_status_and_disconnect_complete_while_responses_wait(oauth, monkeypatch, responses_server, waiting):
    from src.llm.chatgpt_responses import request_responses

    expire_connection(oauth)
    oauth._save({**oauth.data, "connection": {**oauth.data["connection"], "expires_at": 9999999999}})
    monkeypatch.setattr(oauth, "_revoke_before", Mock(return_value=True))
    reached, release = Event(), Event()

    def upstream(request, handler):
        if waiting == "headers":
            reached.set()
            assert release.wait(5)
            _send_responses_body(handler, f"data: {json.dumps(completed(item('old answer')))}\n\n")
        else:
            body = b'{"error":{"code":"bad_request"}}'
            handler.send_response(400)
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.flush()
            reached.set()
            assert release.wait(5)
            handler.wfile.write(body)

    server = responses_server(upstream)
    with ThreadPoolExecutor(max_workers=2) as executor:
        reply = executor.submit(
            request_responses, oauth, SOURCE, call_type="analysis", items=MESSAGES[1:], instructions="Fixture", timeout=6,
        )
        try:
            assert reached.wait(3)
            assert executor.submit(oauth.status).result(timeout=1)["connected"]
            disconnected = executor.submit(oauth.disconnect, None, connection_id=SOURCE.connection_id)
            assert disconnected.result(timeout=1)["disconnected"]
            assert not reply.done()
        finally:
            release.set()
        expected = "chatgpt_target_changed" if waiting == "headers" else "chatgpt_http_error"
        with pytest.raises(ChatGPTError, match=expected):
            reply.result(timeout=3)
    assert len(server.requests) == 1


@pytest.mark.parametrize(("transition", "error"), [
    ("disconnect", "chatgpt_target_changed"),
    ("pause", "chatgpt_usage_limit_paused"),
    ("pause-resume", "chatgpt_target_changed"),
    ("rotate", "chatgpt_target_changed"),
])
def test_transition_before_write_sends_zero_http_bytes(oauth, monkeypatch, transition, error):
    from src.llm import chatgpt_responses

    expire_connection(oauth)
    oauth._save({**oauth.data, "connection": {**oauth.data["connection"], "expires_at": 9999999999}})
    monkeypatch.setattr(oauth, "_revoke_before", Mock(return_value=True))
    entered, release = Event(), Event()

    with closing(socket.socket()) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(3)
        port = listener.getsockname()[1]

        class ParkedConnection(HTTPConnection):
            def connect(self):
                super().connect()
                entered.set()
                assert release.wait(5)

        monkeypatch.setattr(
            chatgpt_responses, "HTTPSConnection",
            lambda host, port_arg, *, timeout, context: ParkedConnection("127.0.0.1", port, timeout=timeout),
        )
        with ThreadPoolExecutor() as executor:
            reply = executor.submit(
                chatgpt_responses.request_responses, oauth, SOURCE,
                call_type="analysis", items=MESSAGES[1:], instructions="Fixture", timeout=8,
            )
            try:
                assert entered.wait(3)
                peer, _ = listener.accept()
                with peer:
                    peer.settimeout(3)
                    if transition == "disconnect":
                        assert oauth.disconnect(None, connection_id=SOURCE.connection_id)["disconnected"]
                    elif transition == "rotate":
                        monkeypatch.setattr(oauth, "_json", Mock(return_value=token_body()))
                        with oauth.lock:
                            oauth._save({**oauth.data, "connection": {**oauth.data["connection"], "expires_at": 0}})
                        assert oauth.prepare_request(SOURCE)[0] == "access-new"
                    else:
                        oauth._pause_usage(oauth._usage_owner())
                        pause_id = oauth.status()["usage_pause_id"]
                        assert pause_id
                        if transition == "pause-resume":
                            assert oauth.resume_usage(connection_id=SOURCE.connection_id, usage_pause_id=pause_id)["resumed"]
                    release.set()
                    with pytest.raises(ChatGPTError, match=error):
                        reply.result(timeout=3)
                    assert peer.recv(1) == b""
            finally:
                release.set()


@pytest.mark.parametrize("case,expected", [
    ("non-sse", "chatgpt_protocol_error"),
    ("truncated", "chatgpt_stream_incomplete"),
    ("bad-json", "chatgpt_protocol_error"),
    ("bad-field", "chatgpt_protocol_error"),
    ("large-error", "chatgpt_http_error"),
    ("structured-error", "chatgpt_http_error"),
])
def test_native_transport_rejects_invalid_streams_and_redacts_errors(oauth, case, expected, responses_server):
    from src.llm.chatgpt_responses import _MAX_ERROR_BODY_BYTES, request_responses

    expire_connection(oauth)
    oauth._save({**oauth.data, "connection": {**oauth.data["connection"], "expires_at": 9999999999}})

    release = Event()

    events = {
        "truncated": b'data: {"type":"response.completed"}\n',
        "bad-json": b'data: access-old\n\n',
        "bad-field": b'data: {"type":"response.output_text.delta","delta":1}\n\n',
    }

    def upstream(request, handler):
        assert request["headers"]["authorization"] == "Bearer access-old"
        headers = {"x-request-id": "access-old" if case == "structured-error" else "safe-request"}
        if case == "large-error":
            _send_responses_body(handler, b"x" * _MAX_ERROR_BODY_BYTES, status=400,
                                 headers={**headers, "Content-Length": str(_MAX_ERROR_BODY_BYTES + 1)})
            handler.wfile.flush()
            assert release.wait(5)
        elif case == "structured-error":
            _send_responses_body(handler, json.dumps({"error": {"code": "bad_request", "param": "access-old"}}),
                                 status=400, headers=headers)
        elif case == "non-sse":
            _send_responses_body(handler, b'{"message":"access-old"}',
                                 headers={**headers, "Content-Type": "application/json"})
        else:
            _send_responses_body(handler, events[case], headers=headers)

    responses_server(upstream)
    try:
        with pytest.raises(ChatGPTError) as error:
            request_responses(oauth, SOURCE, call_type="analysis", items=MESSAGES[1:], instructions="Fixture", timeout=3)
    finally:
        release.set()
    assert error.value.code == expected
    assert error.value.request_id == (None if case == "structured-error" else "safe-request")
    assert "access-old" not in str(error.value)


def test_chatgpt_needs_restart_after_enabling_auth_at_runtime(tmp_path, monkeypatch):
    from api import app as app_module
    from src import auth

    monkeypatch.setattr(auth, "_auth_enabled", False)
    monkeypatch.setattr(auth, "_get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(auth, "_session_secret", None)
    monkeypatch.setattr(app_module, "_schedule_stock_index_background_refresh", lambda *_: None)
    monkeypatch.setattr("src.services.name_to_code_resolver.warmup_akshare_cache", lambda: None)
    monkeypatch.setenv(app_module.RUNTIME_SCHEDULER_SUPPRESS_START_ENV, "1")
    start_service = Mock()
    monkeypatch.setattr(chatgpt_oauth_service, "start_chatgpt_service", start_service)
    origin = "http://127.0.0.1:8765"
    app = app_module.create_app(tmp_path / "no-static")
    app.state.chatgpt_origin = origin

    with TestClient(app, base_url=origin) as client:
        route = "/api/v1/chatgpt"
        before = client.get(f"{route}/status")
        assert before.status_code == 200 and before.json()["error"] == "chatgpt_admin_auth_required"

        auth._auth_enabled = True
        headers = {"Cookie": f"{auth.COOKIE_NAME}={auth.create_session()}", "Origin": origin}
        status = client.get(f"{route}/status", headers=headers)
        assert status.status_code == 200
        assert status.json() == {
            "available": False, "connected": False, "error": "chatgpt_restart_required", "restart_required": True,
        }
        connect = client.post(f"{route}/connect", json={"mode": "new"}, headers=headers)
        assert connect.status_code == 503 and connect.json()["error"] == "chatgpt_restart_required"
        start_service.assert_not_called()


@pytest.mark.parametrize("dependency", ["jwt", "jwt.algorithms", None], ids=["missing", "missing-submodule", "no-rs256"])
def test_chatgpt_dependency_is_optional_at_web_startup(tmp_path, monkeypatch, dependency):
    from api import app as app_module
    from src.auth import COOKIE_NAME

    import_module = builtins.__import__

    def fixture_import(name, *args, **kwargs):
        if name == "jwt.algorithms":
            if dependency is not None:
                raise ModuleNotFoundError(f"No module named {dependency!r}", name=dependency)
            return SimpleNamespace(get_default_algorithms=lambda: {"HS256": object()})
        return import_module(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fixture_import)
    monkeypatch.setattr("api.middlewares.auth.is_auth_enabled", lambda: False)
    monkeypatch.setattr("src.auth.is_auth_enabled", lambda: True)
    monkeypatch.setattr("src.auth.verify_session", lambda cookie: cookie == "fixture")
    monkeypatch.setattr(app_module, "_schedule_stock_index_background_refresh", lambda *_: None)
    monkeypatch.setattr("src.services.name_to_code_resolver.warmup_akshare_cache", lambda: None)
    monkeypatch.setenv(app_module.RUNTIME_SCHEDULER_SUPPRESS_START_ENV, "1")
    origin = "http://127.0.0.1:8765"
    app = app_module.create_app(tmp_path / "no-static")
    app.state.chatgpt_origin = origin
    with TestClient(app, base_url=origin) as client:
        client.cookies.set(COOKIE_NAME, "fixture")
        status = client.get("/api/v1/chatgpt/status")
        assert status.json() == {"available": False, "connected": False, "error": "chatgpt_dependency_missing"}
        start = client.post("/api/v1/chatgpt/connect", json={"mode": "new"}, headers={"Origin": origin})
        assert start.status_code == 503 and start.json()["error"] == "chatgpt_dependency_missing"
        query = SOURCE.model_dump()
        rejected = client.get("/api/v1/agent/status", params=query)
        assert rejected.status_code == 503 and rejected.json()["error"] == "chatgpt_dependency_missing"
        normal = client.get("/api/v1/agent/status")
        assert normal.status_code == 200 and normal.json()["backend"] == "litellm"
