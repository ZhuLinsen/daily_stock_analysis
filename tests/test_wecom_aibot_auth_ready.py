# -*- coding: utf-8 -*-
"""Pre-auth race regressions for the WeCom AI Bot long-connection adapter.

Blocker OR-COR-1de3f759 (maintainer-reported): a proactive sender that arrives
concurrently with ``start_background()`` observes ``_running=True`` (set by the
connection thread as an auth precondition) and skips its wait, so the push
reaches the server before ``aibot_subscribe`` completes and is rejected with
``errcode=44001`` — the notification is silently lost.

Stub SDK contract pinned here (mirrors the official server-side auth gate):
- before authentication completes, the underlying ``send_message`` answers
  ``{'errcode': 44001}`` immediately;
- after ``_on_authenticated()`` (the SDK ``authenticated`` event), it answers
  ``{'errcode': 0}``.

Scenarios:
- A (was RED): second sender calling ``send_to_chat`` right after
  ``start_background()`` returns must WAIT for auth readiness and succeed.
- B (was RED): auth give-up path (5 failed attempts -> ``_running=False``)
  must wake the waiter in well under the wait budget, returning False with
  zero quota accounting and — critically — without ever touching the wire
  (the pre-fix behaviour wrote the frame into the auth gate and lost it).
- C/D (characterization, always green): direct ``send_to_chat`` on a manually
  started client without any background thread keeps the legacy behaviour;
  ``_on_authenticated`` stays safe when no background thread was ever started.
"""

import asyncio
import os
import sys
import threading
import time
from contextlib import contextmanager
from unittest import mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import bot.platforms.wecom_aibot as wecom_aibot


def _client():
    """Build a WecomAibotClient without a real SDK (existing-suite pattern)."""
    config = mock.MagicMock(
        wecom_aibot_enabled=True,
        wecom_aibot_bot_id="bot-abc",
        wecom_aibot_secret="secret-xyz",
        wecom_aibot_reply_stream=False,
    )
    with mock.patch.object(wecom_aibot, "get_config", return_value=config), \
            mock.patch.object(wecom_aibot, "WECOM_AIBOT_SDK_AVAILABLE", True), \
            mock.patch.object(wecom_aibot, "aibot", create=True):
        client = wecom_aibot.WecomAibotClient()
    wecom_aibot._reset_wecom_aibot_client()
    return client


class _AuthGateStubClient:
    """Stub SDK client implementing the server-side auth gate contract.

    Before ``aibot_subscribe`` succeeds the server answers proactive sends
    with errcode=44001; after authentication the same call succeeds.
    """

    def __init__(self):
        self.authenticated = False
        self.send_calls = []

    async def send_message(self, chatid, body):
        self.send_calls.append(chatid)
        if not self.authenticated:
            return {"errcode": 44001, "errmsg": "require auth (not subscribed)"}
        return {"errcode": 0, "errmsg": "ok"}


@contextmanager
def _running_loop(client):
    """Provide a real running event loop on the client (scheduling target)."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    client._loop = loop
    client._handler._loop = loop
    try:
        yield loop
    finally:
        client._loop = None
        client._handler._loop = None
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            pass
        thread.join(timeout=5)
        loop.close()


# ---------------------------------------------------------------------------
# Scenario A: sender arriving after start_background() returns must wait
# ---------------------------------------------------------------------------


def test_second_sender_waits_for_authentication_after_start_background_returns():
    client = _client()
    stub = _AuthGateStubClient()
    with _running_loop(client):
        client._sdk_client = stub
        with mock.patch.object(wecom_aibot, "WECOM_AIBOT_SDK_AVAILABLE", True), \
                mock.patch.object(client, "_run_background", lambda: None):
            # start_background() returned: _running=True, but authentication
            # has NOT completed yet (stub is still unauthenticated).
            assert client.start_background() is True
        assert client.is_running is True

        # The connection thread completes authentication shortly after.
        def _authenticate_later():
            time.sleep(0.5)
            stub.authenticated = True
            client._on_authenticated()

        threading.Thread(target=_authenticate_later, daemon=True).start()

        start = time.monotonic()
        result = client.send_to_chat("chat-a", "hello")
        elapsed = time.monotonic() - start

        assert result is True, (
            f"pre-auth send was rejected by the server auth gate (errcode 44001) "
            f"instead of waiting for authentication; elapsed={elapsed:.2f}s"
        )
        assert elapsed < 8.0
        assert stub.send_calls == ["chat-a"]
        # Exactly the successful send consumed quota (30/min window, 1 used).
        assert client._handler._outbound_minute_limiter.get_remaining("chat-a") == 29


# ---------------------------------------------------------------------------
# Scenario B: auth give-up must wake waiters fast, zero quota, wire untouched
# ---------------------------------------------------------------------------


def test_sender_fails_fast_without_touching_the_wire_when_auth_gives_up():
    client = _client()
    stub = _AuthGateStubClient()
    with _running_loop(client):
        client._sdk_client = stub
        with mock.patch.object(wecom_aibot, "WECOM_AIBOT_SDK_AVAILABLE", True), \
                mock.patch.object(client, "_run_background", lambda: None):
            assert client.start_background() is True

        # Authentication keeps failing; after the retry budget is exhausted
        # the adapter gives up (_running=False) shortly after the sender starts.
        def _give_up_later():
            time.sleep(0.3)
            for _ in range(client._AUTH_RETRY_MAX_ATTEMPTS + 1):
                client._handle_auth_error(Exception("Authentication failed: x"))

        threading.Thread(target=_give_up_later, daemon=True).start()

        start = time.monotonic()
        result = client.send_to_chat("chat-b", "hello")
        elapsed = time.monotonic() - start

        assert result is False
        # Must not sleep the full wait budget: give-up lands at ~0.3s, so the
        # waiter has to return long before a 10s-style timeout could expire.
        assert elapsed < 5.0, (
            f"sender did not react to the auth give-up signal quickly "
            f"(elapsed={elapsed:.2f}s)"
        )
        # The frame must never reach the wire while unauthenticated: the
        # pre-fix behaviour wrote it into the auth gate and lost the message.
        assert stub.send_calls == [], (
            f"send reached the unauthenticated gate and was lost; "
            f"calls={stub.send_calls}"
        )
        # Zero quota accounting: the dropped sender must not consume either
        # window for the conversation.
        assert client._handler._outbound_minute_limiter.get_remaining("chat-b") == 30


# ---------------------------------------------------------------------------
# Scenario C: characterization — direct send without a background thread
# ---------------------------------------------------------------------------


def test_standalone_send_without_background_thread_keeps_legacy_behavior():
    """Direct ``send_to_chat`` on a manually started client (no background
    thread ever started) must keep the existing behaviour unchanged: no wait
    gate is created and the send goes out immediately."""
    client = _client()
    stub = _AuthGateStubClient()
    stub.authenticated = True
    with _running_loop(client):
        client._sdk_client = stub
        client._running = True  # legacy pattern shared by 9+ existing tests
        # No background thread: the auth-ready event must not exist.
        assert getattr(client, "_auth_ready_event", None) is None
        assert client.send_to_chat("chat-c", "hello") is True
        assert stub.send_calls == ["chat-c"]
        assert client._handler._outbound_minute_limiter.get_remaining("chat-c") == 29


def test_on_authenticated_is_safe_without_background_thread():
    """``_on_authenticated`` must stay safe (and reset the retry budget) when
    no background thread was ever started; it must not conjure an auth-ready
    event out of thin air."""
    client = _client()
    client._handle_auth_error(Exception("Authentication failed: x"))
    assert client._auth_attempts == 1

    client._on_authenticated()

    assert client._auth_attempts == 0
    assert client._auth_failed is False
    assert getattr(client, "_auth_ready_event", None) is None


# ---------------------------------------------------------------------------
# Scenario E (r1 review finding 4): a waiter must follow the REPLACED
# _auth_ready_event after a give-up + start_background restart cycle.
# ---------------------------------------------------------------------------


def test_waiter_follows_replaced_event_after_give_up_and_restart():
    """stale-event 轮询回归：give-up 后 start_background 会替换
    _auth_ready_event；等待者每轮必须重读引用，才能在预算内等到新周期的
    认证完成，而不是对着已废弃的旧 Event 白等满预算。"""
    client = _client()
    stale = threading.Event()          # 周期 1 的事件：永不 set（认证放弃）
    client._auth_ready_event = stale
    client._running = True

    def give_up_then_restart():
        # 模拟：等待期间认证放弃 -> start_background 开启周期 2 -> 认证完成
        time.sleep(0.05)
        fresh = threading.Event()
        fresh.set()
        client._auth_ready_event = fresh

    replacer = threading.Thread(target=give_up_then_restart)
    replacer.start()
    started = time.monotonic()
    ok = client.wait_for_auth_ready(timeout=5.0)
    elapsed = time.monotonic() - started
    replacer.join()

    assert ok is True
    # 旧实现（捕获一次 stale Event）会睡满 5s 预算后返回 False。
    assert elapsed < 2.0, f"waiter followed the stale event for {elapsed:.2f}s"
