# -*- coding: utf-8 -*-
"""Phase 2 push channel sender tests (Issue #755 Phase 2, Wave 2).

Covers ``src/notification_sender/wecom_aibot_sender.py``:

- disabled / unconfigured -> explicit ``False`` with ZERO side effects
  (``get_wecom_aibot_client`` must not even be called, so no client object
  is constructed);
- CLI/scheduler mode (no API server, background client never started by
  ``main.start_bot_stream_clients``): the sender lazy-starts the background
  client (module-level ``threading.Lock`` + double-check) and the send
  succeeds — this is the regression proof for the critic-found
  "push always dies outside API server mode" gap;
- lazy start is skipped when the client is already running (no duplicate
  start against the single-connection mutex);
- lazy start is skipped when the long-connection master switch
  (``WECOM_AIBOT_ENABLED``) is off;
- send failure / exception -> explicit ``False`` (never fake success);
- empty content -> explicit ``False`` before any client access;
- the sender does NOT add a second auth wait: ``send_to_chat`` performs the
  single bounded ``wait_for_auth_ready`` (Wave 1), so ``start_background``
  is the only lifecycle call the sender makes;
- export surface: ``WecomAibotSender`` is importable from
  ``src.notification_sender`` and wired into ``NotificationService``.
"""

import os
import sys
import threading
import unittest
from unittest import mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import src.notification_sender.wecom_aibot_sender as sender_module
from src.notification_capabilities import get_channel_profile
from src.notification_sender.wecom_aibot_sender import (
    WecomAibotSender,
    _wecom_aibot_push_start_lock,
)
from src.services.runtime_scheduler import RUNTIME_SCHEDULER_CHILD_ENV


def _config(**overrides):
    from src.config import Config

    base = dict(
        stock_list=[],
        wecom_aibot_enabled=True,
        wecom_aibot_bot_id="bot-abc",
        wecom_aibot_secret="secret-xyz",
        wecom_aibot_push_enabled=True,
        wecom_aibot_push_chat_id="chat-push-1",
    )
    base.update(overrides)
    return Config(**base)


class _FakeClient:
    """Fake client shaped like the REAL WecomAibotClient interface.

    ``is_running`` is a bool PROPERTY (bot/platforms/wecom_aibot.py), not a
    method — modeling it as a callable MagicMock masked the r1-review blocker
    (``client.is_running()`` -> TypeError on the real client). Keep the
    property shape here so any call-site regression fails loudly.
    """

    def __init__(self, running=False, send_result=True):
        self._running = running
        self._send_result = send_result
        self.start_calls = 0
        self.send_calls = []

    @property
    def is_running(self) -> bool:
        return self._running

    def start_background(self) -> bool:
        # Mirror the real client: reject a duplicate start on a live thread.
        if self._running:
            return False
        self.start_calls += 1
        self._running = True
        return True

    def send_to_chat(self, chatid, text, timeout_seconds=15.0):
        self.send_calls.append((chatid, text))
        return self._send_result


def _fake_client(running=False, send_result=True):
    return _FakeClient(running=running, send_result=send_result)


class _RacyStartFakeClient(_FakeClient):
    """Fake whose ``start_background`` check-then-start is NON-atomic.

    Deterministic race window (no sleeps, no scheduling luck):

    1. snapshot ``_running`` (False);
    2. meet the concurrent sender at a 2-party gate — released as soon as
       BOTH threads arrive (lock removed -> both act on the stale snapshot
       -> two starts -> the test goes red), or a lone thread (lock held ->
       only one caller ever gets here) times out and proceeds by itself;
    3. act on the STALE snapshot, so a genuinely thread-unsafe client would
       happily start twice — the sender's lock is the only thing preventing
       it, which is exactly what this test must prove.
    """

    GATE_TIMEOUT_SECONDS = 0.2

    def __init__(self, running=False, send_result=True):
        super().__init__(running=running, send_result=send_result)
        self._gate = threading.Barrier(2)
        self._observed_running = None

    def start_background(self):
        if self._observed_running is None:
            # Take the observation BEFORE entering the gate window.
            self._observed_running = self._running
            try:
                self._gate.wait(timeout=self.GATE_TIMEOUT_SECONDS)
            except threading.BrokenBarrierError:
                # No second party arrived within the window: the sender's
                # lock serialized us. Abort the gate so it cannot leak.
                self._gate.abort()
        if self._observed_running:
            return False
        self.start_calls += 1
        self._running = True
        return True


class TestWecomAibotPushSenderDisabled:
    """① disabled/unconfigured -> explicit False with zero side effects."""

    def test_push_disabled_returns_false_without_touching_client(self):
        sender = WecomAibotSender(_config(wecom_aibot_push_enabled=False))
        with mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client"
        ) as get_client:
            result = sender.send_to_wecom_aibot_chat("report body")

        assert result is False
        get_client.assert_not_called()

    def test_missing_chat_id_returns_false_without_touching_client(self):
        sender = WecomAibotSender(_config(wecom_aibot_push_chat_id=""))
        with mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client"
        ) as get_client:
            result = sender.send_to_wecom_aibot_chat("report body")

        assert result is False
        get_client.assert_not_called()

    def test_default_config_push_channel_is_off(self):
        from src.config import Config

        config = Config(stock_list=[])
        assert config.wecom_aibot_push_enabled is False
        assert config.wecom_aibot_push_chat_id is None


class TestWecomAibotPushLazyStart:
    """② CLI/scheduler mode: lazy start then send (critic gap fix)."""

    def test_lazy_starts_background_client_when_not_running(self):
        sender = WecomAibotSender(_config())
        client = _fake_client(running=False, send_result=True)

        with mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            result = sender.send_to_wecom_aibot_chat("report body")

        assert result is True
        assert client.start_calls == 1
        # Single wait point: sender must NOT touch wait_for_auth_ready;
        # send_to_chat (Wave 1) already performs the bounded auth wait.
        sender_wait = getattr(sender, "wait_for_auth_ready", None)
        assert sender_wait is None
        assert client.send_calls == [("chat-push-1", "report body")]

    def test_lazy_start_is_locked_and_double_checked(self):
        """Exactly one start despite concurrent senders (lock + double-check).

        The fake client is deliberately NON-atomic in ``start_background``:
        it snapshots ``_running`` first, then meets the other sender at a
        2-party gate (released the moment both arrive; a lone holder — i.e.
        the lock working — times out and proceeds alone), then acts on the
        STALE snapshot. That is exactly the interleaving that turns a missing
        lock into two starts, so this test fails loudly (start_calls == 2) if
        ``_wecom_aibot_push_start_lock`` is removed, and is deterministic —
        no sleeps, no luck-based scheduling.
        """
        sender = WecomAibotSender(_config())
        client = _RacyStartFakeClient(running=False, send_result=True)

        with mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            results = []
            threads = [
                threading.Thread(
                    target=lambda: results.append(
                        sender.send_to_wecom_aibot_chat("body")
                    )
                )
                for _ in range(2)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        assert results == [True, True]
        assert client.start_calls == 1, (
            "concurrent senders must lazy-start the client exactly once "
            "(module-level lock + double-check)"
        )
        assert _wecom_aibot_push_start_lock is not None

    def test_no_duplicate_start_when_client_already_running(self):
        sender = WecomAibotSender(_config())
        client = _fake_client(running=True, send_result=True)

        with mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            result = sender.send_to_wecom_aibot_chat("report body")

        assert result is True
        assert client.start_calls == 0
        assert client.send_calls == [("chat-push-1", "report body")]

    def test_lazy_start_skipped_when_master_switch_off(self):
        """WECOM_AIBOT_ENABLED=false must not lazily start the bot client."""
        sender = WecomAibotSender(_config(wecom_aibot_enabled=False))
        client = _fake_client(running=False, send_result=True)

        with mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            result = sender.send_to_wecom_aibot_chat("report body")

        assert result is False
        assert client.start_calls == 0
        assert client.send_calls == []

    def test_runtime_scheduler_spawn_child_defers_report_not_drops(self):
        """OR-COR-84d93ecb + OR-COR-a35bdd10: no second connection, no drop.

        The spawned analysis child cannot share the Web/API parent's
        long-connection singleton (module singletons and locks are
        per-process). Lazily starting the same bot id there authenticates a
        second connection that KICKS THE PARENT's conversation connection
        off (bot/platforms/wecom_aibot.py documents the kick-out semantics).
        But the report is real output of a completed analysis: refusing with
        False silently drops it for Web/API scheduled runs whose only
        channel is wecom_aibot (scheduler status still shows success). The
        child must defer the push to the parent process instead: return
        True (= accepted for parent delivery), no start_background, no
        local send.
        """
        sender = WecomAibotSender(_config())
        client = _fake_client(running=False, send_result=True)

        with mock.patch.dict(
            os.environ, {RUNTIME_SCHEDULER_CHILD_ENV: "1"}
        ), mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            result = sender.send_to_wecom_aibot_chat("report body")

        assert result is True, (
            "sender inside a runtime-scheduler spawn child must defer the "
            "report to the parent process (return True) instead of "
            "silently dropping it with False"
        )
        assert client.start_calls == 0, (
            "lazy start must be suppressed in a scheduler spawn child: a "
            "second subscription for the same bot id kicks the parent "
            "connection off"
        )
        assert client.send_calls == [], (
            "the spawn child must not send on its own connection"
        )

    def test_spawn_child_records_report_into_scheduler_collector(self):
        """OR-COR-a35bdd10: the deferred report lands in the collector.

        The parent consumes the worker result queue and delivers whatever
        the child recorded; without the record the deferral above would be
        a lie (True without any delivery path).
        """
        from src.services.runtime_scheduler import (
            PENDING_WECOM_REPORTS,
            _drain_pending_wecom_reports,
        )

        _drain_pending_wecom_reports()
        sender = WecomAibotSender(_config())
        client = _fake_client(running=False, send_result=True)
        try:
            with mock.patch.dict(
                os.environ, {RUNTIME_SCHEDULER_CHILD_ENV: "1"}
            ), mock.patch(
                "bot.platforms.wecom_aibot.get_wecom_aibot_client",
                return_value=client,
            ):
                result = sender.send_to_wecom_aibot_chat("report body")

            assert result is True, (
                "deferred push must report acceptance (True) to the "
                "notification pipeline"
            )
            assert PENDING_WECOM_REPORTS == [("chat-push-1", "report body")], (
                "deferred report must be recorded (chat_id, content) in the "
                "runtime-scheduler collector for the parent to deliver"
            )
        finally:
            _drain_pending_wecom_reports()

    def test_lazy_start_unavailable_client_returns_false(self):
        """SDK missing / client factory returns None -> explicit False."""
        sender = WecomAibotSender(_config())

        with mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=None,
        ):
            result = sender.send_to_wecom_aibot_chat("report body")

        assert result is False


class TestWecomAibotPushSenderFailures:
    """③ failure paths must return explicit False (no fake success)."""

    def test_send_failure_returns_false(self):
        sender = WecomAibotSender(_config())
        client = _fake_client(running=True, send_result=False)

        with mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            result = sender.send_to_wecom_aibot_chat("report body")

        assert result is False

    def test_send_exception_returns_false(self):
        sender = WecomAibotSender(_config())
        client = _fake_client(running=True)

        def boom(chatid, text, timeout_seconds=15.0):
            raise RuntimeError("boom")

        client.send_to_chat = boom

        with mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            result = sender.send_to_wecom_aibot_chat("report body")

        assert result is False

    def test_client_factory_exception_returns_false_not_raises(self):
        """r1 finding 3: factory/start_background exceptions must surface as
        explicit False (documented semantics), never escape to the caller."""
        sender = WecomAibotSender(_config())

        with mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            side_effect=RuntimeError("factory exploded"),
        ):
            result = sender.send_to_wecom_aibot_chat("report body")

        assert result is False

    def test_empty_content_returns_false_without_client(self):
        sender = WecomAibotSender(_config())

        with mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client"
        ) as get_client:
            assert sender.send_to_wecom_aibot_chat("   ") is False

        get_client.assert_not_called()


class TestWecomAibotPushChunking:
    """OR-COR-1f63b4e7: chunk pushes at the declared 4096-byte limit.

    The capability table (``notification_capabilities.py``) declares
    ``wecom_aibot max_text_bytes=4096`` — the aibot_send_msg markdown body
    limit — but the sender used to pass full reports (pipeline daily /
    market-review reports routinely exceed 4096 UTF-8 bytes) straight into
    a single ``send_to_chat`` markdown body, which the server rejects.
    Mirrors the wechat sender precedent: chunk in the SENDER layer
    (``src.formatters.chunk_content_by_max_bytes``), keep the client's
    ``send_to_chat`` signature untouched, fail explicitly with a logged
    progress note when any chunk fails.
    """

    DECLARED_LIMIT = get_channel_profile("wecom_aibot").max_text_bytes

    def test_long_chinese_content_is_chunked_within_declared_limit(self):
        """2000 汉字 ≈ 6000 UTF-8 bytes > 4096：必须分 ≥2 块且逐块不超限。"""
        content = "涨" * 2000
        assert len(content.encode("utf-8")) > self.DECLARED_LIMIT
        sender = WecomAibotSender(_config())
        client = _fake_client(running=True, send_result=True)

        with mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            result = sender.send_to_wecom_aibot_chat(content)

        assert result is True
        assert len(client.send_calls) >= 2, (
            "content exceeding the declared 4096-byte limit must be sent "
            "as multiple markdown bodies, not one oversized body"
        )
        total = ""
        for chatid, text in client.send_calls:
            assert chatid == "chat-push-1"
            assert len(text.encode("utf-8")) <= self.DECLARED_LIMIT, (
                "every chunk must stay within the declared max_text_bytes"
            )
            total += text
        # No content silently dropped or duplicated across chunks. The
        # shared chunker may add page markers, so assert on the payload
        # body characters, not raw equality.
        assert total.count("涨") == 2000

    def test_short_content_still_sent_as_single_message(self):
        """不超限内容不被无谓拆分（与 wechat 分块行为对齐）。"""
        sender = WecomAibotSender(_config())
        client = _fake_client(running=True, send_result=True)

        with mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            result = sender.send_to_wecom_aibot_chat("report body")

        assert result is True
        assert client.send_calls == [("chat-push-1", "report body")]

    def test_midway_chunk_failure_returns_false_and_logs_progress(self):
        """任一块失败即显式 False，且日志记录已发送进度（不虚报成功）。"""
        sender = WecomAibotSender(_config())
        content = "涨" * 2000
        client = _fake_client(running=True, send_result=True)
        attempts = {"n": 0}

        def fail_on_second(chatid, text, timeout_seconds=15.0):
            attempts["n"] += 1
            if attempts["n"] == 2:
                return False
            client.send_calls.append((chatid, text))
            return True

        client.send_to_chat = fail_on_second

        with mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            with mock.patch.object(sender_module.logger, "error") as err_log:
                result = sender.send_to_wecom_aibot_chat(content)

        assert result is False
        assert attempts["n"] >= 2, "chunking must continue into the failing chunk"
        err_log.assert_called(), "a midway chunk failure must be logged"


class TestWecomAibotRealClientIntegration:
    """Real WecomAibotClient through the sender — the r1 blocker regression.

    The r1 review blocker: the sender called ``client.is_running()`` as a
    method, but the real client exposes a bool PROPERTY -> TypeError
    "'bool' object is not callable" on every real push (CLI/scheduler 100%
    broken). MagicMock fakes hid it; these tests use the real client class
    (stub SDK, same pattern as tests/test_wecom_aibot.py ``_client()``).
    """

    def _real_client(self):
        from bot.platforms import wecom_aibot as wa

        cfg = mock.MagicMock(
            wecom_aibot_enabled=True,
            wecom_aibot_bot_id="bot-abc",
            wecom_aibot_secret="secret-xyz",
            wecom_aibot_reply_stream=False,
        )
        with mock.patch.object(wa, "get_config", return_value=cfg), \
                mock.patch.object(wa, "WECOM_AIBOT_SDK_AVAILABLE", True), \
                mock.patch.object(wa, "aibot", create=True):
            client = wa.WecomAibotClient()
        wa._reset_wecom_aibot_client()
        return client

    @staticmethod
    def _mark_auth_ready(client):
        client._auth_ready_event = threading.Event()
        client._auth_ready_event.set()

    def test_real_running_client_pushes_via_sender(self):
        client = self._real_client()
        # Real client running with auth already done (background cycle live).
        client._running = True
        self._mark_auth_ready(client)

        sends = []

        def stub_send(chatid, text, timeout_seconds=15.0):
            sends.append((chatid, text))
            return True

        # Stub the WHOLE send_to_chat (not just the SDK frame): the auth
        # wait / quota / receipt path inside send_to_chat is bypassed here.
        # Sender-side defects (wrong chatid, false success, method-vs-property
        # is_running) are still caught; the SDK-frame-internal path is covered
        # by tests/test_wecom_aibot.py.
        client.send_to_chat = stub_send

        sender = WecomAibotSender(_config())
        with mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            result = sender.send_to_wecom_aibot_chat("report body")

        assert result is True
        assert sends == [("chat-push-1", "report body")]

    def test_real_client_lazy_start_once_then_push(self):
        from bot.platforms import wecom_aibot as wa

        client = self._real_client()
        assert client.is_running is False

        sends = []

        def stub_send(chatid, text, timeout_seconds=15.0):
            sends.append((chatid, text))
            return True

        # Whole send_to_chat stubbed (same caveat as the test above): auth
        # wait / quota / receipt path bypassed; sender-side behavior covered.
        client.send_to_chat = stub_send

        with mock.patch.object(client, "_run_background"), \
                mock.patch.object(wa, "WECOM_AIBOT_SDK_AVAILABLE", True):
            # Real start_background: flips is_running, spawns a (no-op) thread.
            sender = WecomAibotSender(_config())
            with mock.patch(
                "bot.platforms.wecom_aibot.get_wecom_aibot_client",
                return_value=client,
            ):
                result = sender.send_to_wecom_aibot_chat("report body")

        assert result is True
        assert client.is_running is True
        assert sends == [("chat-push-1", "report body")]


class TestWecomAibotPushSenderWiring:
    """Export surface + NotificationService mixin wiring."""

    def test_exported_from_notification_sender_package(self):
        from src.notification_sender import WecomAibotSender as Exported

        assert Exported is WecomAibotSender

    def test_notification_service_uses_wecom_aibot_sender_mixin(self):
        from src.notification import NotificationService

        with mock.patch("src.notification.get_config", return_value=_config()):
            service = NotificationService()

        assert isinstance(service, WecomAibotSender)

    def test_notification_service_invokes_push_sender_for_channel(self):
        from src.notification import NotificationChannel, NotificationService

        with mock.patch("src.notification.get_config", return_value=_config()):
            service = NotificationService()

        channels = service.get_available_channels()
        assert NotificationChannel.WECOM_AIBOT in channels

        with mock.patch.object(
            service,
            "send_to_wecom_aibot_chat",
            return_value=True,
        ) as push:
            result = service.send_with_results("report body")

        assert result.success is True
        push.assert_called_once()
        sent_channels = [item.channel for item in result.channel_results]
        assert "wecom_aibot" in sent_channels


class TestWecomAibotReplyChunking:
    """OR-COR-1f63b4e7 (third delivery path): chunk session replies too.

    The push (sender) and scheduler-relay paths already chunk oversized
    bodies at the declared ``max_text_bytes``; the session reply path
    (``NotificationService._send_wecom_aibot_reply`` — the /analyze answer
    routed back to the originating WeCom conversation) still hands the full
    sanitized report to a single ``send_to_chat`` markdown body, which the
    server rejects above 4096 UTF-8 bytes. Content within the limit keeps
    the plain single-send behavior.
    """

    DECLARED_LIMIT = get_channel_profile("wecom_aibot").max_text_bytes

    def _reply(self, content, client):
        """Drive ``_send_wecom_aibot_reply`` fully hermetic (no env reads).

        ``NotificationService()`` is constructed without a source message,
        INSIDE the patch block: ``get_config`` is patched so ``__init__``
        never touches env/.env (the constructor must not run against the
        real config singleton - review round-1 blocker fix).
        The SDK flag is imported lazily INSIDE the reply method, so patching
        the module attributes is sufficient (value-at-call-time semantics).
        """
        from src.notification import NotificationService

        with mock.patch(
            "src.notification.get_config", return_value=_config()
        ), mock.patch(
            "bot.platforms.wecom_aibot.WECOM_AIBOT_SDK_AVAILABLE", True
        ), mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
        ):
            service = NotificationService()
            return service._send_wecom_aibot_reply("chat-reply-1", content)

    def test_long_chinese_reply_is_chunked_within_declared_limit(self):
        """2000 汉字 ≈ 6000 UTF-8 字节 > 4096：回传必须分块（实测恰 2 块）且逐块不超限。"""
        content = "涨" * 2000
        content_bytes = len(content.encode("utf-8"))
        assert content_bytes > self.DECLARED_LIMIT, (
            f"reply path sent {content_bytes}B in 1 message, must chunk "
            f"at {self.DECLARED_LIMIT}B"
        )
        client = _fake_client(running=True, send_result=True)

        result = self._reply(content, client)

        assert result is True
        # 6000B segments to exactly 2 chunks under the page-marker budget
        # (measured: [4088, 1966]B) - lock the precise count so both an
        # accidental over-split and a regression to a single send fail.
        assert len(client.send_calls) == 2, (
            f"a {content_bytes}B session reply exceeds the declared "
            f"{self.DECLARED_LIMIT}B limit and must be sent as multiple "
            "markdown bodies, not one oversized body"
        )
        total = ""
        for chatid, text in client.send_calls:
            assert chatid == "chat-reply-1"
            assert len(text.encode("utf-8")) <= self.DECLARED_LIMIT, (
                "every reply chunk must stay within the declared "
                "max_text_bytes"
            )
            total += text
        # The shared chunker may add page markers: assert on payload body
        # characters, not raw equality (mirrors the push-path precedent).
        assert total.count("涨") == 2000

    def test_short_reply_still_sent_as_single_message(self):
        """不超限的短回传不被无谓拆分（保持既有单发行为）。"""
        client = _fake_client(running=True, send_result=True)

        result = self._reply("report body", client)

        assert result is True
        assert client.send_calls == [("chat-reply-1", "report body")]

    def test_midway_chunk_failure_returns_false_and_logs_progress(self):
        """任一块失败即显式 False，日志记录进度（3000 汉字 ≈ 3 块）。"""
        import src.notification as notification_module

        content = "涨" * 3000
        client = _fake_client(running=True, send_result=True)
        attempts = {"n": 0}

        def fail_on_second(chatid, text, timeout_seconds=15.0):
            attempts["n"] += 1
            if attempts["n"] == 2:
                return False
            client.send_calls.append((chatid, text))
            return True

        client.send_to_chat = fail_on_second

        with mock.patch.object(notification_module.logger, "error") as err_log:
            result = self._reply(content, client)

        assert result is False
        assert attempts["n"] == 2, (
            "the first failed chunk must stop the remaining ones (3-chunk "
            "payload: failing on chunk 2 means chunk 3 is never attempted)"
        )
        assert client.send_calls, "the first chunk must still be delivered"
        err_log.assert_called(), "a midway chunk failure must be logged"
        combined = " ".join(
            str(arg) for call in err_log.call_args_list for arg in call.args
        )
        assert "2/3" in combined, (
            f"failure log must carry chunk progress, got: {combined}"
        )
        assert "delivered 1" in combined or "已送达 1" in combined, (
            f"failure log must carry the delivered count, got: {combined}"
        )

    def test_chunk_exception_returns_false_and_logs_progress(self):
        """中途块抛异常 → 显式 False（不向调用方抛出），日志记录进度。"""
        import src.notification as notification_module

        content = "涨" * 3000
        client = _fake_client(running=True, send_result=True)
        attempts = {"n": 0}

        def raise_on_second(chatid, text, timeout_seconds=15.0):
            attempts["n"] += 1
            if attempts["n"] == 2:
                raise RuntimeError("chunk transport exploded")
            client.send_calls.append((chatid, text))
            return True

        client.send_to_chat = raise_on_second

        with mock.patch.object(notification_module.logger, "error") as err_log:
            result = self._reply(content, client)

        assert result is False
        assert attempts["n"] == 2, (
            "an exception on chunk 2 must stop the remaining ones"
        )
        assert client.send_calls, "the first chunk must still be delivered"
        err_log.assert_called(), "a chunk exception must be logged"
        combined = " ".join(
            str(arg) for call in err_log.call_args_list for arg in call.args
        )
        assert "2/3" in combined, (
            f"exception log must carry chunk progress, got: {combined}"
        )
        assert "delivered 1" in combined, (
            f"exception log must carry the delivered count, got: {combined}"
        )

    def test_first_chunk_failure_returns_false_and_logs_zero_delivered(self):
        """首块即失败：不发送任何内容，日志记录 1/3 与 delivered 0。"""
        import src.notification as notification_module

        content = "涨" * 3000
        client = _fake_client(running=True, send_result=True)
        attempts = {"n": 0}

        def fail_on_first(chatid, text, timeout_seconds=15.0):
            attempts["n"] += 1
            return False

        client.send_to_chat = fail_on_first

        with mock.patch.object(notification_module.logger, "error") as err_log:
            result = self._reply(content, client)

        assert result is False
        assert attempts["n"] == 1, (
            "a first-chunk failure must stop immediately (no second attempt)"
        )
        assert client.send_calls == [], "no chunk may be reported delivered"
        err_log.assert_called(), "a first-chunk failure must be logged"
        combined = " ".join(
            str(arg) for call in err_log.call_args_list for arg in call.args
        )
        assert "1/3" in combined, (
            f"failure log must carry chunk progress, got: {combined}"
        )
        assert "delivered 0" in combined, (
            f"failure log must carry the delivered count, got: {combined}"
        )


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
