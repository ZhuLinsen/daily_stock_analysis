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
from src.notification_sender.wecom_aibot_sender import (
    WecomAibotSender,
    _wecom_aibot_push_start_lock,
)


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


def _fake_client(running=False, send_result=True):
    client = mock.MagicMock()
    client.is_running.return_value = running
    client.send_to_chat.return_value = send_result
    return client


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
        client.start_background.assert_called_once_with()
        # Single wait point: sender must NOT touch wait_for_auth_ready;
        # send_to_chat (Wave 1) already performs the bounded auth wait.
        sender_wait = getattr(sender, "wait_for_auth_ready", None)
        assert sender_wait is None
        client.send_to_chat.assert_called_once_with("chat-push-1", "report body")

    def test_lazy_start_is_locked_and_double_checked(self):
        """Exactly one start despite concurrent senders (lock + double-check)."""
        sender = WecomAibotSender(_config())
        client = mock.MagicMock()
        state = {"running": False, "starts": 0}
        state_lock = threading.Lock()

        def real_start():
            # Mirror the real client: only the first start flips the state;
            # a second start on a live thread would be rejected.
            with state_lock:
                if state["running"]:
                    return False
                state["starts"] += 1
                state["running"] = True
                return True

        client.start_background.side_effect = real_start
        client.is_running.side_effect = lambda: state["running"]
        client.send_to_chat.return_value = True

        barrier = threading.Barrier(2)
        results = []

        def push():
            barrier.wait()  # release both threads into the race together
            with mock.patch(
                "bot.platforms.wecom_aibot.get_wecom_aibot_client",
                return_value=client,
            ):
                results.append(sender.send_to_wecom_aibot_chat("body"))

        threads = [threading.Thread(target=push) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert results == [True, True]
        assert state["starts"] == 1, (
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
        client.start_background.assert_not_called()
        client.send_to_chat.assert_called_once_with("chat-push-1", "report body")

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
        client.start_background.assert_not_called()
        client.send_to_chat.assert_not_called()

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
        client.send_to_chat.side_effect = RuntimeError("boom")

        with mock.patch(
            "bot.platforms.wecom_aibot.get_wecom_aibot_client",
            return_value=client,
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


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
