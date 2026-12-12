# -*- coding: utf-8 -*-
"""Wecom aibot push channel routing tests (Issue #755 Phase 2, Wave 2).

Covers the notification pipeline integration:

- routing whitelist: ``wecom_aibot`` is a valid ``NOTIFICATION_REPORT_CHANNELS``
  token (before Wave 2 it was rejected as ``invalid_allowed_value``);
- ``ChannelDetector`` activates the channel only when BOTH switches are on,
  long-connection credentials exist AND the push chat id is set (default off);
- static dispatch routes report notifications into the wecom_aibot branch;
- 旁路互斥 characterization (plan 默认值 6, zero filter changes): when the
  source message carries any context channel, ``should_broadcast_static_channels``
  is False and ALL static channels — including ``wecom_aibot`` — are skipped,
  so no duplicate push happens alongside the context reply.
"""

import os
import sys
import unittest
from unittest import mock
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from bot.models import BotMessage, ChatType
from src.config import Config
from src.notification import ChannelDetector, NotificationChannel, NotificationService
from src.notification_routing import split_notification_route_channels


def _config(**overrides):
    base = dict(
        stock_list=[],
        wechat_webhook_url=None,
        dingtalk_webhook_url=None,
        feishu_webhook_url=None,
        telegram_bot_token=None,
        telegram_chat_id=None,
        email_sender=None,
        email_password=None,
        wecom_aibot_enabled=True,
        wecom_aibot_bot_id="bot-abc",
        wecom_aibot_secret="secret-xyz",
        wecom_aibot_push_enabled=True,
        wecom_aibot_push_chat_id="chat-push-1",
    )
    base.update(overrides)
    return Config(**base)


def _service(config, source_message=None):
    with mock.patch("src.notification.get_config", return_value=config):
        return NotificationService(source_message=source_message)


def _wecom_source_message():
    return BotMessage(
        platform="wecom",
        message_id="msg-wx-route-1",
        user_id="enc-user-route",
        user_name="enc-user-route",
        chat_id="wrk-group-route",
        chat_type=ChatType.GROUP,
        content="/analyze 600519",
        raw_data={},
    )


class TestRoutingWhitelist:
    """④ NOTIFICATION_REPORT_CHANNELS=...,wecom_aibot must be legal."""

    def test_wecom_aibot_is_a_routable_channel_token(self):
        valid, invalid = split_notification_route_channels("email,wecom_aibot")

        assert valid == ["email", "wecom_aibot"]
        assert invalid == []

    def test_registry_route_allowed_values_include_wecom_aibot(self):
        from src.core.config_registry import get_field_definition

        field = get_field_definition("NOTIFICATION_REPORT_CHANNELS")
        assert "wecom_aibot" in field["validation"]["allowed_values"]

        alert_field = get_field_definition("NOTIFICATION_ALERT_CHANNELS")
        assert "wecom_aibot" in alert_field["validation"]["allowed_values"]

        error_field = get_field_definition("NOTIFICATION_SYSTEM_ERROR_CHANNELS")
        assert "wecom_aibot" in error_field["validation"]["allowed_values"]

    def test_report_route_config_keeps_only_wecom_aibot(self):
        config = _config(notification_report_channels=["wecom_aibot"])
        service = _service(config)

        routed = service.get_channels_for_route("report")

        assert routed == [NotificationChannel.WECOM_AIBOT]

    def test_empty_route_config_keeps_all_channels(self):
        config = _config(notification_report_channels=[])
        service = _service(config)

        routed = service.get_channels_for_route("report")

        assert NotificationChannel.WECOM_AIBOT in routed


class TestChannelDetection:
    """Static detection: both switches + credentials + chat_id, default off.

    Note: the detector staticmethod lives on ``NotificationService``
    (``detect_configured_channels``, notification.py :495); ChannelDetector
    only carries ``get_channel_name``.
    """

    def test_detects_when_all_conditions_met(self):
        channels = NotificationService.detect_configured_channels(_config())

        assert NotificationChannel.WECOM_AIBOT in channels

    def test_not_detected_when_push_switch_off(self):
        config = _config(wecom_aibot_push_enabled=False)
        channels = NotificationService.detect_configured_channels(config)

        assert NotificationChannel.WECOM_AIBOT not in channels

    def test_not_detected_when_master_switch_off(self):
        config = _config(wecom_aibot_enabled=False)
        channels = NotificationService.detect_configured_channels(config)

        assert NotificationChannel.WECOM_AIBOT not in channels

    def test_not_detected_when_credentials_missing(self):
        config = _config(wecom_aibot_bot_id=None)
        channels = NotificationService.detect_configured_channels(config)
        assert NotificationChannel.WECOM_AIBOT not in channels

        config = _config(wecom_aibot_secret=None)
        channels = NotificationService.detect_configured_channels(config)
        assert NotificationChannel.WECOM_AIBOT not in channels

    def test_not_detected_when_chat_id_missing(self):
        config = _config(wecom_aibot_push_chat_id=None)
        channels = NotificationService.detect_configured_channels(config)

        assert NotificationChannel.WECOM_AIBOT not in channels

    def test_not_detected_by_default_config(self):
        config = Config(stock_list=[])
        channels = NotificationService.detect_configured_channels(config)

        assert NotificationChannel.WECOM_AIBOT not in channels

    def test_channel_has_chinese_display_name(self):
        name = ChannelDetector.get_channel_name(NotificationChannel.WECOM_AIBOT)

        assert name and name != "未知渠道"


class TestStaticDispatch:
    """Static dispatch reaches the wecom_aibot branch once."""

    def test_send_dispatches_into_wecom_aibot_branch(self):
        service = _service(_config())

        with mock.patch.object(
            service, "send_to_wecom_aibot_chat", return_value=True
        ) as push:
            result = service.send_with_results("report body")

        assert result.success is True
        push.assert_called_once()
        assert [item.channel for item in result.channel_results] == ["wecom_aibot"]


class _FakeAibotNotifier:
    """Minimal notifier stub mirroring tests/test_pipeline_notification_image_routing.py."""

    def __init__(self, channels):
        self._channels = channels
        self._markdown_to_image_channels = set()
        self._markdown_to_image_max_chars = 15000
        self.generate_dashboard_report = MagicMock(return_value="dashboard report")
        self.save_report_to_file = MagicMock(return_value="/tmp/report.md")
        self.is_available = MagicMock(return_value=True)
        self.get_available_channels = MagicMock(return_value=list(channels))
        self.get_channels_for_route = MagicMock(
            side_effect=lambda route_type, channels=None: list(
                channels if channels is not None else self.get_available_channels()
            )
        )
        self.send_to_context = MagicMock(return_value=False)
        self._should_use_image_for_channel = MagicMock(return_value=False)
        self.send_to_wecom_aibot_chat = MagicMock(return_value=True)


class TestPipelineDailyReportDispatch:
    """The daily-analysis pipeline has its own static dispatch loop
    (``StockAnalysisPipeline._send_notifications``); the wecom_aibot branch
    must forward to the push sender there too (same role as the astrbot
    branch), otherwise the detected channel silently degrades to an
    "Unknown notification channel" warning on the main report path."""

    def _build_pipeline(self, channels):
        from types import SimpleNamespace

        from src.core.pipeline import StockAnalysisPipeline

        pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipeline.notifier = _FakeAibotNotifier(channels)
        pipeline.config = SimpleNamespace(stock_email_groups=[])
        return pipeline

    def test_pipeline_dispatches_report_into_wecom_aibot_branch(self):
        from src.enums import ReportType

        pipeline = self._build_pipeline([NotificationChannel.WECOM_AIBOT])

        pipeline._send_notifications([], ReportType.SIMPLE)

        pipeline.notifier.send_to_wecom_aibot_chat.assert_called_once_with(
            "dashboard report"
        )

    def test_pipeline_dispatch_keeps_astrbot_branch_intact(self):
        from src.enums import ReportType

        pipeline = self._build_pipeline([NotificationChannel.ASTRBOT])
        pipeline.notifier.send_to_astrbot = MagicMock(return_value=True)

        pipeline._send_notifications([], ReportType.SIMPLE)

        pipeline.notifier.send_to_astrbot.assert_called_once()


class TestBypassMutexCharacterization:
    """旁路互斥既有语义锁定（零过滤逻辑改动）。

    Existing behavior: any context channel hit
    (``_has_context_channel()``) skips ALL static channels — dingtalk /
    feishu / telegram / wecom context are uniform. Wave 2 adds the
    wecom_aibot static channel and must NOT weaken this rule: an /analyze
    issued inside a WeCom conversation is replied via the context session
    exactly once; the static push channel stays silent (no duplicate push).
    """

    def test_context_hit_skips_all_static_channels_including_wecom_aibot(self):
        service = _service(_config(), source_message=_wecom_source_message())

        assert service.should_broadcast_static_channels() is False

        with mock.patch.object(
            service, "send_to_context", return_value=True
        ) as context, mock.patch.object(
            service, "send_to_wecom_aibot_chat", return_value=True
        ) as push:
            result = service.send_with_results("report body")

        assert result.dispatched is True
        assert result.success is True
        assert [item.channel for item in result.channel_results] == ["__context__"]
        context.assert_called_once()
        push.assert_not_called()

    def test_channel_results_never_mix_context_and_wecom_aibot(self):
        """No duplicate push: a context hit must not also list wecom_aibot."""
        service = _service(_config(), source_message=_wecom_source_message())

        with mock.patch.object(service, "send_to_context", return_value=True):
            result = service.send_with_results("report body")

        channels = [item.channel for item in result.channel_results]
        assert "wecom_aibot" not in channels
        assert "__context__" in channels


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
