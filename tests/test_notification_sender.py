# -*- coding: utf-8 -*-
"""
Unit tests for src.notification_sender module.

Tests sender classes in isolation (config, request shape, error handling).
Does not duplicate test_notification.py which tests NotificationService.send() flow.
"""
import base64
import hashlib
import hmac
import json
import os
import sys
import unittest
from email.header import decode_header, make_header
from email.utils import parseaddr
from types import SimpleNamespace
from unittest import mock
from typing import Optional

import requests

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import Config
from src.formatters import TRUNCATION_SUFFIX, utf16_len
from src.notification_sender import (
    AstrbotSender,
    CustomWebhookSender,
    DiscordSender,
    EmailSender,
    FeishuSender,
    GotifySender,
    NtfySender,
    PushoverSender,
    PushplusSender,
    Serverchan3Sender,
    SlackSender,
    TelegramSender,
    WechatSender,
    WECHAT_IMAGE_MAX_BYTES,
)


def _config(**overrides):
    """Minimal Config for sender tests."""
    return Config(stock_list=[], **overrides)


def _response(status_code: int, json_body: Optional[dict] = None):
    resp = mock.MagicMock()
    resp.status_code = status_code
    if status_code == 200:
        resp.text = "ok"
    else:
        resp.text = "error"
    if json_body is not None:
        resp.json.return_value = json_body
    return resp


def _sdk_response(success: bool, *, code: int = 0, msg: str = "ok", log_id: str = "log-id"):
    resp = mock.MagicMock()
    resp.success.return_value = success
    resp.code = code
    resp.msg = msg
    resp.get_log_id.return_value = log_id
    return resp


def _fake_feishu_client(*side_effects):
    create = mock.Mock()
    if side_effects:
        create.side_effect = list(side_effects)
    client = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(
                message=SimpleNamespace(create=create)
            )
        )
    )
    return client, create


class TestDiscordSender(unittest.TestCase):
    """Unit tests for DiscordSender."""

    def test_send_returns_false_when_not_configured(self):
        cfg = _config()
        sender = DiscordSender(cfg)
        result = sender.send_to_discord("hello")
        self.assertFalse(result)

    def test_is_discord_configured_webhook_only(self):
        cfg = _config(discord_webhook_url="https://discord.com/webhook/1")
        sender = DiscordSender(cfg)
        self.assertTrue(sender._is_discord_configured())

    def test_is_discord_configured_bot_only(self):
        cfg = _config(discord_bot_token="T", discord_main_channel_id="123")
        sender = DiscordSender(cfg)
        self.assertTrue(sender._is_discord_configured())

    def test_is_discord_configured_neither(self):
        cfg = _config()
        sender = DiscordSender(cfg)
        self.assertFalse(sender._is_discord_configured())

    @mock.patch("src.notification_sender.discord_sender.requests.post")
    def test_send_webhook_success_builds_correct_payload(self, mock_post):
        mock_post.return_value = _response(200)
        cfg = _config(discord_webhook_url="https://discord.com/webhook/1")
        sender = DiscordSender(cfg)
        result = sender.send_to_discord("content")
        self.assertTrue(result)
        mock_post.assert_called_once()
        call_kw = mock_post.call_args[1]
        self.assertEqual(call_kw["json"]["content"], "content")
        self.assertIn("username", call_kw["json"])

    @mock.patch("src.notification_sender.discord_sender.requests.post")
    def test_send_strips_hidden_market_region_metadata_from_text_payload(self, mock_post):
        mock_post.return_value = _response(204)
        cfg = _config(discord_webhook_url="https://discord.com/webhook/1")
        sender = DiscordSender(cfg)

        result = sender.send_to_discord("[dsa-market-region]: # (cn)\n\n# 🎯 Market Review\n\nBody")

        self.assertTrue(result)
        call_kw = mock_post.call_args[1]
        self.assertNotIn("[dsa-market-region]", call_kw["json"]["content"])
        self.assertIn("# 🎯 Market Review", call_kw["json"]["content"])
        self.assertIn("Body", call_kw["json"]["content"])

    @mock.patch("src.notification_sender.discord_sender.requests.post")
    def test_send_preserves_standard_markdown_reference_definitions(self, mock_post):
        mock_post.return_value = _response(204)
        cfg = _config(discord_webhook_url="https://discord.com/webhook/1")
        sender = DiscordSender(cfg)

        content = "[详情][ref]\n\n[ref]: https://example.com/report"
        result = sender.send_to_discord(content)

        self.assertTrue(result)
        call_kw = mock_post.call_args[1]
        self.assertEqual(call_kw["json"]["content"], content)

    @mock.patch("src.notification_sender.discord_sender.requests.post")
    def test_send_webhook_http_error_returns_false(self, mock_post):
        mock_post.return_value = _response(400)
        cfg = _config(discord_webhook_url="https://discord.com/webhook/1")
        sender = DiscordSender(cfg)
        result = sender.send_to_discord("content")
        self.assertFalse(result)

    @mock.patch("src.notification_sender.discord_sender.requests.post")
    def test_send_bot_success_uses_channel_url(self, mock_post):
        mock_post.return_value = _response(200)
        cfg = _config(discord_bot_token="TOKEN", discord_main_channel_id="CH123")
        sender = DiscordSender(cfg)
        result = sender.send_to_discord("content")
        self.assertTrue(result)
        self.assertIn("discord.com/api/v10/channels/CH123/messages", mock_post.call_args[0][0])
        call_kw = mock_post.call_args[1]
        self.assertEqual(call_kw["headers"]["Authorization"], "Bot TOKEN")

    @mock.patch("src.notification_sender.discord_sender.time.sleep", return_value=None)
    @mock.patch("src.notification_sender.discord_sender.requests.post")
    def test_send_webhook_long_content_sends_all_chunks(self, mock_post, mock_sleep):
        mock_post.return_value = _response(204)
        cfg = _config(discord_webhook_url="https://discord.com/webhook/1", discord_max_words=2000)
        sender = DiscordSender(cfg)

        result = sender.send_to_discord("A" * 6000)

        self.assertTrue(result)
        self.assertGreater(mock_post.call_count, 1)
        self.assertEqual(mock_sleep.call_count, mock_post.call_count - 1)
        payload_lengths = [len(call.kwargs["json"]["content"]) for call in mock_post.call_args_list]
        self.assertTrue(all(length <= 2000 for length in payload_lengths))

    @mock.patch("src.notification_sender.discord_sender.time.sleep", return_value=None)
    @mock.patch("src.notification_sender.discord_sender.requests.post")
    def test_send_webhook_long_content_retries_429_and_continues(self, mock_post, mock_sleep):
        mock_post.side_effect = [
            _response(204),
            _response(429, {"retry_after": 0}),
            _response(204),
            _response(204),
            _response(204),
        ]
        cfg = _config(discord_webhook_url="https://discord.com/webhook/1", discord_max_words=2000)
        sender = DiscordSender(cfg)

        result = sender.send_to_discord("A" * 6000)

        self.assertTrue(result)
        self.assertEqual(mock_post.call_count, 5)
        mock_sleep.assert_any_call(0.0)

    @mock.patch("src.notification_sender.discord_sender.time.sleep", return_value=None)
    @mock.patch("src.notification_sender.discord_sender.requests.post")
    def test_send_webhook_long_content_does_not_short_circuit_after_failed_chunk(self, mock_post, _mock_sleep):
        mock_post.side_effect = [
            _response(204),
            _response(400),
            _response(204),
            _response(204),
        ]
        cfg = _config(discord_webhook_url="https://discord.com/webhook/1", discord_max_words=2000)
        sender = DiscordSender(cfg)

        result = sender.send_to_discord("A" * 6000)

        self.assertFalse(result)
        self.assertEqual(mock_post.call_count, 4)

    @mock.patch("src.notification_sender.discord_sender.time.sleep", return_value=None)
    @mock.patch("src.notification_sender.discord_sender.requests.post")
    def test_send_webhook_long_content_continues_after_request_exception(self, mock_post, _mock_sleep):
        cfg = _config(discord_webhook_url="https://discord.com/webhook/1", discord_max_words=2000)
        sender = DiscordSender(cfg)
        content = "A" * 6000
        chunk_count = len(sender._split_discord_content(content))
        request_error = requests.exceptions.ChunkedEncodingError("broken response")
        mock_post.side_effect = (
            [_response(204)]
            + [request_error] * 3
            + [_response(204)] * (chunk_count - 2)
        )

        result = sender.send_to_discord(content)

        self.assertFalse(result)
        self.assertEqual(mock_post.call_count, chunk_count + 2)

    @mock.patch("src.notification_sender.discord_sender.time.sleep", return_value=None)
    @mock.patch("src.notification_sender.discord_sender.requests.post")
    def test_send_bot_clamps_configured_limit_to_discord_content_limit(self, mock_post, _mock_sleep):
        mock_post.return_value = _response(200)
        cfg = _config(
            discord_bot_token="TOKEN",
            discord_main_channel_id="CH123",
            discord_max_words=5000,
        )
        sender = DiscordSender(cfg)

        result = sender.send_to_discord("A" * 4500)

        self.assertTrue(result)
        self.assertGreater(mock_post.call_count, 1)
        payload_lengths = [len(call.kwargs["json"]["content"]) for call in mock_post.call_args_list]
        self.assertTrue(all(length <= 2000 for length in payload_lengths))


class TestWechatSender(unittest.TestCase):
    """Unit tests for WechatSender."""

    def test_send_returns_false_when_no_webhook_url(self):
        cfg = _config()
        sender = WechatSender(cfg)
        result = sender.send_to_wechat("hello")
        self.assertFalse(result)

    @mock.patch("src.notification_sender.wechat_sender.requests.post")
    def test_send_success_returns_true(self, mock_post):
        mock_post.return_value = _response(200, {"errcode": 0})
        cfg = _config(wechat_webhook_url="https://wechat.example/hook")
        sender = WechatSender(cfg)
        result = sender.send_to_wechat("hello")
        self.assertTrue(result)

    @mock.patch("src.notification_sender.wechat_sender.requests.post")
    def test_send_strips_hidden_market_region_metadata_from_text_payload(self, mock_post):
        mock_post.return_value = _response(200, {"errcode": 0})
        cfg = _config(wechat_webhook_url="https://wechat.example/hook", wechat_msg_type="text")
        sender = WechatSender(cfg)

        result = sender.send_to_wechat("[dsa-market-region]: # (us)\n\n# 🎯 Market Review\n\nBody")

        self.assertTrue(result)
        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["msgtype"], "text")
        self.assertNotIn("[dsa-market-region]", payload["text"]["content"])
        self.assertIn("# 🎯 Market Review", payload["text"]["content"])
        self.assertIn("Body", payload["text"]["content"])

    def test_gen_wechat_payload_markdown(self):
        cfg = _config(wechat_webhook_url="u", wechat_msg_type="markdown")
        sender = WechatSender(cfg)
        payload = sender._gen_wechat_payload("## title\nbody")
        self.assertEqual(payload["msgtype"], "markdown")
        self.assertEqual(payload["markdown"]["content"], "## title\nbody")

    def test_gen_wechat_payload_markdown_flattens_pipe_tables(self):
        cfg = _config(wechat_webhook_url="u", wechat_msg_type="markdown")
        sender = WechatSender(cfg)
        md = "| 股票 | 信号 |\n| --- | --- |\n| 600519 | 强势 |"
        payload = sender._gen_wechat_payload(md)
        self.assertEqual(payload["msgtype"], "markdown")
        self.assertIn("• 600519：强势", payload["markdown"]["content"])
        self.assertNotIn("| --- |", payload["markdown"]["content"])

    @mock.patch("src.notification_sender.wechat_sender.time.sleep")
    @mock.patch("src.notification_sender.wechat_sender.requests.post")
    def test_send_wechat_chunked_does_not_reformat_split_fenced_code_and_respects_max_bytes(self, mock_post, _sleep):
        mock_post.return_value = _response(200, {"errcode": 0})
        cfg = _config(
            wechat_webhook_url="https://wechat.example/hook",
            wechat_msg_type="markdown",
            wechat_max_bytes=220,
        )
        sender = WechatSender(cfg)
        fenced = (
            "```markdown\n"
            "| ColA | ColB |\n"
            "| --- | --- |\n"
            + "\n".join(f"| Row{i} | Value{i}_padding_text |" for i in range(10))
            + "\n```"
        )

        result = sender.send_to_wechat(fenced)

        self.assertTrue(result)
        self.assertGreater(mock_post.call_count, 1)
        sent_chunks = [c.kwargs["json"]["markdown"]["content"] for c in mock_post.call_args_list]
        for chunk in sent_chunks:
            self.assertLessEqual(len(chunk.encode("utf-8")), 220)
            # Fenced code rows must NOT be re-expanded into bullet rows on later chunks.
            self.assertNotIn("• Row", chunk)
        self.assertTrue(any("| Row0 | Value0_padding_text |" in c for c in sent_chunks))

    def test_gen_wechat_payload_text(self):
        cfg = _config(wechat_webhook_url="u", wechat_msg_type="text")
        sender = WechatSender(cfg)
        payload = sender._gen_wechat_payload("plain")
        self.assertEqual(payload["msgtype"], "text")
        self.assertEqual(payload["text"]["content"], "plain")

    def test_gen_wechat_payload_text_strips_hidden_market_region_metadata(self):
        cfg = _config(wechat_webhook_url="u", wechat_msg_type="text")
        sender = WechatSender(cfg)
        payload = sender._gen_wechat_payload("[dsa-market-region]: # (us)\n\n# 🎯 Market Review\n\nBody")
        self.assertEqual(payload["msgtype"], "text")
        self.assertNotIn("[dsa-market-region]", payload["text"]["content"])
        self.assertIn("# 🎯 Market Review", payload["text"]["content"])
        self.assertIn("Body", payload["text"]["content"])

    @mock.patch("src.notification_sender.wechat_sender.requests.post")
    def test_send_wechat_image_over_limit_returns_false(self, mock_post):
        cfg = _config(wechat_webhook_url="https://wechat.example/hook")
        sender = WechatSender(cfg)
        big = b"x" * (WECHAT_IMAGE_MAX_BYTES + 1)
        result = sender._send_wechat_image(big)
        self.assertFalse(result)
        mock_post.assert_not_called()


class TestFeishuSender(unittest.TestCase):
    """Unit tests for FeishuSender."""

    def test_send_returns_false_when_no_webhook_url(self):
        cfg = _config()
        sender = FeishuSender(cfg)
        result = sender.send_to_feishu("hello")
        self.assertFalse(result)

    @mock.patch("src.notification_sender.feishu_sender.requests.post")
    def test_send_success_returns_true(self, mock_post):
        mock_post.return_value = _response(200, {"code": 0})
        cfg = _config(feishu_webhook_url="https://feishu.example/hook")
        sender = FeishuSender(cfg)
        result = sender.send_to_feishu("hello")
        self.assertTrue(result)

    @mock.patch.object(FeishuSender, "_send_via_webhook", return_value=True)
    def test_send_strips_hidden_market_region_metadata_before_routing(self, mock_send):
        cfg = _config(feishu_webhook_url="https://feishu.example/hook")
        sender = FeishuSender(cfg)

        result = sender.send_to_feishu("[dsa-market-region]: # (us)\n\n# 🎯 Market Review\n\nBody")

        self.assertTrue(result)
        mock_send.assert_called_once_with("# 🎯 Market Review\n\nBody", timeout_seconds=None)

    @mock.patch("src.notification_sender.feishu_sender.requests.post")
    def test_send_http_error_returns_false(self, mock_post):
        mock_post.return_value = _response(400)
        cfg = _config(feishu_webhook_url="https://feishu.example/hook")
        sender = FeishuSender(cfg)
        result = sender.send_to_feishu("hello")
        self.assertFalse(result)

    @mock.patch("src.notification_sender.feishu_sender.time.time", return_value=1700000000)
    @mock.patch("src.notification_sender.feishu_sender.requests.post")
    def test_send_with_secret_and_keyword_builds_signed_payload(self, mock_post, _mock_time):
        mock_post.return_value = _response(200, {"code": 0})
        cfg = _config(
            feishu_webhook_url="https://feishu.example/hook",
            feishu_webhook_secret="secret-token",
            feishu_webhook_keyword="股票日报",
        )
        sender = FeishuSender(cfg)

        result = sender.send_to_feishu("hello")

        self.assertTrue(result)
        mock_post.assert_called_once()
        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["timestamp"], "1700000000")
        expected_sign = base64.b64encode(
            hmac.new(
                b"1700000000\nsecret-token",
                digestmod=hashlib.sha256,
            ).digest()
        ).decode("utf-8")
        self.assertEqual(payload["sign"], expected_sign)
        self.assertEqual(
            payload["card"]["elements"][0]["text"]["content"],
            "股票日报\nhello",
        )

    @mock.patch("src.notification_sender.feishu_sender.requests.post")
    def test_send_uses_legacy_feishu_report_formatter(self, mock_post):
        mock_post.return_value = _response(200, {"code": 0})
        cfg = _config(feishu_webhook_url="https://feishu.example/hook")
        sender = FeishuSender(cfg)
        content = (
            "# 日报\n\n"
            "## 📊 分析结果摘要\n\n"
            "| 股票 | 信号 |\n"
            "| --- | --- |\n"
            "| 600519 | 强势 |\n\n"
            "[详情](https://example.com/report)"
        )

        result = sender.send_to_feishu(content)

        self.assertTrue(result)
        payload = mock_post.call_args.kwargs["json"]
        rendered = payload["card"]["elements"][0]["text"]["content"]
        self.assertIn("**日报**", rendered)
        self.assertIn("**📊 分析结果摘要**", rendered)
        self.assertIn("• 600519：强势", rendered)
        self.assertNotIn("股票：600519", rendered)
        self.assertIn("[详情](https://example.com/report)", rendered)
        self.assertNotIn("| --- |", rendered)

    @mock.patch("src.notification_sender.feishu_sender.requests.post")
    def test_send_error_response_returns_false(self, mock_post):
        mock_post.return_value = _response(200, {"code": 19024, "msg": "keyword not found"})
        cfg = _config(feishu_webhook_url="https://feishu.example/hook")
        sender = FeishuSender(cfg)

        result = sender.send_to_feishu("hello")

        self.assertFalse(result)
        self.assertEqual(mock_post.call_count, 2)

    @mock.patch("src.notification_sender.feishu_sender.requests.post")
    def test_send_with_keyword_that_leaves_too_little_chunk_budget_returns_false(self, mock_post):
        cfg = _config(
            feishu_webhook_url="https://feishu.example/hook",
            feishu_webhook_keyword="abcd",
            feishu_max_bytes=60,
        )
        sender = FeishuSender(cfg)

        result = sender.send_to_feishu("x" * 100)

        self.assertFalse(result)
        mock_post.assert_not_called()

    # ------------------------------------------------------------------
    # App Bot mode tests
    # ------------------------------------------------------------------

    def test_app_bot_returns_false_when_no_app_credentials(self):
        """send_to_feishu returns False when app credentials are missing."""
        cfg = _config(feishu_chat_id="oc_chat")
        sender = FeishuSender(cfg)
        self.assertFalse(sender.send_to_feishu("hello"))

    def test_app_bot_returns_false_when_no_chat_id(self):
        """send_to_feishu returns False when feishu_chat_id is missing."""
        cfg = _config(
            feishu_app_id="cli_app",
            feishu_app_secret="secret",
        )
        sender = FeishuSender(cfg)
        self.assertFalse(sender.send_to_feishu("hello"))

    def test_app_bot_success_via_card(self):
        """send_to_feishu sends an interactive card via App Bot on success."""
        cfg = _config(
            feishu_app_id="cli_app",
            feishu_app_secret="secret",
            feishu_chat_id="oc_chat",
        )
        sender = FeishuSender(cfg)
        dummy_client = object()
        with mock.patch.object(FeishuSender, "_ensure_app_client", return_value=dummy_client), \
             mock.patch.object(FeishuSender, "_app_send_raw", return_value=True) as mock_raw:
            result = sender.send_to_feishu("**hello** world")

        self.assertTrue(result)
        mock_raw.assert_called_once()
        self.assertIs(mock_raw.call_args[0][0], dummy_client)
        # call_args[0] = (client, msg_type, content_json)
        msg_type = mock_raw.call_args[0][1]
        content_json = mock_raw.call_args[0][2]
        self.assertEqual(msg_type, "interactive")
        self.assertIn("**hello**", content_json)

    def test_app_bot_card_fallback_to_text_on_formatted_content(self):
        """App Bot falls back to text when interactive card fails."""
        cfg = _config(
            feishu_app_id="cli_app",
            feishu_app_secret="secret",
            feishu_chat_id="oc_chat",
        )
        sender = FeishuSender(cfg)
        with mock.patch.object(FeishuSender, "_ensure_app_client", return_value=object()), \
             mock.patch.object(FeishuSender, "_app_send_raw", side_effect=[False, True]) as mock_raw:
            result = sender.send_to_feishu("hello world")

        self.assertTrue(result)
        self.assertEqual(mock_raw.call_count, 2)
        # call_args_list[0][0] = (client, msg_type, content_json)
        self.assertEqual(mock_raw.call_args_list[0][0][1], "interactive")
        self.assertEqual(mock_raw.call_args_list[1][0][1], "text")

    def test_app_bot_card_first_success_no_fallback(self):
        """App Bot sends interactive card successfully and does not try text."""
        cfg = _config(
            feishu_app_id="cli_app",
            feishu_app_secret="secret",
            feishu_chat_id="oc_chat",
        )
        sender = FeishuSender(cfg)
        with mock.patch.object(FeishuSender, "_ensure_app_client", return_value=object()), \
             mock.patch.object(FeishuSender, "_app_send_raw", return_value=True) as mock_raw:
            result = sender.send_to_feishu("**bold** text")

        self.assertTrue(result)
        mock_raw.assert_called_once()
        # call_args_list[0][0][1] = msg_type, [0][0][2] = content_json
        self.assertEqual(mock_raw.call_args_list[0][0][1], "interactive")
        self.assertIn("**bold**", mock_raw.call_args_list[0][0][2])

    @mock.patch("src.notification_sender.feishu_sender.requests.post")
    @mock.patch.object(FeishuSender, "_app_send_raw", return_value=True)
    def test_webhook_takes_precedence_over_app_bot(self, mock_app_raw, mock_webhook_post):
        """When both webhook URL and App Bot credentials are configured, webhook is used."""
        mock_webhook_post.return_value = _response(200, {"code": 0})
        cfg = _config(
            feishu_webhook_url="https://feishu.example/hook",
            feishu_app_id="cli_app",
            feishu_app_secret="secret",
            feishu_chat_id="oc_chat",
        )
        sender = FeishuSender(cfg)
        result = sender.send_to_feishu("hello")

        self.assertTrue(result)
        mock_webhook_post.assert_called_once()
        mock_app_raw.assert_not_called()

    @mock.patch("src.notification_sender.feishu_sender.requests.post")
    def test_webhook_does_not_require_sdk_when_app_bot_is_also_configured(self, mock_webhook_post):
        """Webhook precedence keeps SDK absence from breaking existing delivery."""
        mock_webhook_post.return_value = _response(200, {"code": 0})
        cfg = _config(
            feishu_webhook_url="https://feishu.example/hook",
            feishu_app_id="cli_app",
            feishu_app_secret="secret",
            feishu_chat_id="oc_chat",
        )
        sender = FeishuSender(cfg)

        with mock.patch("src.notification_sender.feishu_sender.FEISHU_SDK_AVAILABLE", False), \
             mock.patch.object(FeishuSender, "_ensure_app_client", side_effect=AssertionError("SDK should not be used")):
            result = sender.send_to_feishu("hello")

        self.assertTrue(result)
        mock_webhook_post.assert_called_once()

    def test_app_bot_missing_sdk_logs_standard_requirements_install(self):
        """App Bot SDK absence fails closed with the standard project install hint."""
        cfg = _config(
            feishu_app_id="cli_app",
            feishu_app_secret="secret",
            feishu_chat_id="oc_chat",
        )
        sender = FeishuSender(cfg)

        with mock.patch("src.notification_sender.feishu_sender.FEISHU_SDK_AVAILABLE", False), \
             self.assertLogs("src.notification_sender.feishu_sender", level="WARNING") as logs:
            result = sender.send_to_feishu("hello")

        self.assertFalse(result)
        install_hints = [
            line
            for line in logs.output
            if "pip install -r requirements.txt" in line
        ]
        self.assertEqual(install_hints, logs.output)
        self.assertEqual(len(install_hints), 1)

    def test_app_bot_chunking_long_content(self):
        """Long content is chunked for App Bot."""
        cfg = _config(
            feishu_app_id="cli_app",
            feishu_app_secret="secret",
            feishu_chat_id="oc_chat",
            feishu_max_bytes=200,
        )
        sender = FeishuSender(cfg)

        with mock.patch.object(FeishuSender, "_ensure_app_client", return_value=object()), \
             mock.patch.object(FeishuSender, "_app_send_raw", return_value=False) as mock_raw, \
             mock.patch("src.notification_sender.feishu_sender.time.sleep") as mock_sleep:
            result = sender.send_to_feishu("A" * 500)

        self.assertFalse(result)  # All chunks fail
        self.assertGreater(mock_raw.call_count, 1)
        self.assertEqual(
            [item.args[0] for item in mock_sleep.call_args_list],
            [1, 1, 1],
        )

    @mock.patch.object(FeishuSender, "_app_send_raw", return_value=True)
    def test_app_bot_request_shape_interactive(self, mock_raw):
        """App Bot sends an interactive card payload with lark_md."""
        cfg = _config(
            feishu_app_id="cli_app",
            feishu_app_secret="secret",
            feishu_chat_id="oc_chat",
        )
        sender = FeishuSender(cfg)
        with mock.patch.object(sender, "_ensure_app_client", return_value=object()):
            result = sender.send_to_feishu("**bold** text")

        self.assertTrue(result)
        call = mock_raw.call_args
        self.assertEqual(call[0][1], "interactive")  # msg_type
        card = json.loads(call[0][2])
        self.assertEqual(card["header"]["title"]["content"], "股票智能分析报告")
        self.assertEqual(card["elements"][0]["text"]["tag"], "lark_md")
        self.assertIn("**bold**", card["elements"][0]["text"]["content"])

    @mock.patch.object(FeishuSender, "_app_send_raw")
    def test_app_bot_request_shape_text_fallback(self, mock_raw):
        """App Bot falls back to text payload when a card fails."""
        mock_raw.side_effect = [False, True]
        cfg = _config(
            feishu_app_id="cli_app",
            feishu_app_secret="secret",
            feishu_chat_id="oc_chat",
        )
        sender = FeishuSender(cfg)
        with mock.patch.object(sender, "_ensure_app_client", return_value=object()):
            result = sender.send_to_feishu("plain text")

        self.assertTrue(result)
        self.assertEqual(mock_raw.call_count, 2)
        # Second call is text fallback
        second_call = mock_raw.call_args_list[1]
        self.assertEqual(second_call[0][1], "text")
        text_content = json.loads(second_call[0][2])
        self.assertIn("plain text", text_content["text"])

    @mock.patch("src.notification_sender.feishu_sender.uuid_mod.uuid4", return_value="uuid-open-id")
    def test_app_bot_request_includes_receive_id_type(self, _mock_uuid4):
        """_app_send_raw request builder passes receive_id_type and request body fields."""
        cfg = _config(
            feishu_app_id="cli_app",
            feishu_app_secret="secret",
            feishu_chat_id="ou_user",
            feishu_receive_id_type="open_id",
        )
        sender = FeishuSender(cfg)
        client, create = _fake_feishu_client(_sdk_response(True))

        result = sender._app_send_raw(client, "text", json.dumps({"text": "hi"}))

        self.assertTrue(result)
        create.assert_called_once()
        req = create.call_args[0][0]
        self.assertEqual(req.receive_id_type, "open_id")
        self.assertEqual(req.request_body.receive_id, "ou_user")
        self.assertEqual(req.request_body.msg_type, "text")
        self.assertEqual(json.loads(req.request_body.content), {"text": "hi"})
        self.assertEqual(req.request_body.uuid, "uuid-open-id")

    @mock.patch("src.notification_sender.feishu_sender.uuid_mod.uuid4")
    def test_app_bot_idempotency_uuid_per_call(self, mock_uuid4):
        """Each _app_send_raw invocation gets a fresh UUID."""
        cfg = _config(
            feishu_app_id="cli_app",
            feishu_app_secret="secret",
            feishu_chat_id="oc_chat",
        )
        sender = FeishuSender(cfg)
        client, create = _fake_feishu_client(_sdk_response(True), _sdk_response(True))

        mock_uuid4.side_effect = ["aaaa-bbbb-cccc", "dddd-eeee-ffff"]
        sender._app_send_raw(client, "text", json.dumps({"text": "a"}))
        sender._app_send_raw(client, "text", json.dumps({"text": "b"}))

        self.assertEqual(create.call_count, 2)
        call1_req = create.call_args_list[0][0][0]
        call2_req = create.call_args_list[1][0][0]
        self.assertEqual(call1_req.request_body.uuid, "aaaa-bbbb-cccc")
        self.assertEqual(call2_req.request_body.uuid, "dddd-eeee-ffff")

    @mock.patch("src.notification_sender.feishu_sender.time.sleep")
    def test_app_bot_retries_sdk_response_failure(self, mock_sleep):
        """_app_send_raw retries failed SDK responses and stops after success."""
        cfg = _config(
            feishu_app_id="cli_app",
            feishu_app_secret="secret",
            feishu_chat_id="oc_chat",
        )
        sender = FeishuSender(cfg)
        client, create = _fake_feishu_client(
            _sdk_response(False, code=999, msg="temporary"),
            _sdk_response(True),
        )

        result = sender._app_send_raw(client, "text", json.dumps({"text": "retry"}))

        self.assertTrue(result)
        self.assertEqual(create.call_count, 2)
        mock_sleep.assert_called_once()

    @mock.patch("src.notification_sender.feishu_sender.time.sleep")
    def test_app_bot_retries_sdk_exception(self, mock_sleep):
        """_app_send_raw retries exceptions raised by the SDK create call."""
        cfg = _config(
            feishu_app_id="cli_app",
            feishu_app_secret="secret",
            feishu_chat_id="oc_chat",
        )
        sender = FeishuSender(cfg)
        client, create = _fake_feishu_client(RuntimeError("network"), _sdk_response(True))

        result = sender._app_send_raw(client, "text", json.dumps({"text": "retry"}))

        self.assertTrue(result)
        self.assertEqual(create.call_count, 2)
        mock_sleep.assert_called_once()

    @mock.patch("src.notification_sender.feishu_sender.time.sleep")
    def test_app_bot_first_success_does_not_retry(self, mock_sleep):
        """_app_send_raw does not retry after the first successful SDK response."""
        cfg = _config(
            feishu_app_id="cli_app",
            feishu_app_secret="secret",
            feishu_chat_id="oc_chat",
        )
        sender = FeishuSender(cfg)
        client, create = _fake_feishu_client(_sdk_response(True))

        result = sender._app_send_raw(client, "text", json.dumps({"text": "once"}))

        self.assertTrue(result)
        create.assert_called_once()
        mock_sleep.assert_not_called()

    @mock.patch("src.notification_sender.feishu_sender.time.sleep")
    @mock.patch("src.notification_sender.feishu_sender.CreateMessageRequest.builder", side_effect=RuntimeError("bad builder"))
    def test_app_bot_builder_failure_does_not_retry(self, _mock_builder, mock_sleep):
        """Request builder failures are not treated as transient send failures."""
        cfg = _config(
            feishu_app_id="cli_app",
            feishu_app_secret="secret",
            feishu_chat_id="oc_chat",
        )
        sender = FeishuSender(cfg)
        client, create = _fake_feishu_client(_sdk_response(True))

        result = sender._app_send_raw(client, "text", json.dumps({"text": "bad"}))

        self.assertFalse(result)
        create.assert_not_called()
        mock_sleep.assert_not_called()

    # ------------------------------------------------------------------
    # send_feishu_file tests
    # ------------------------------------------------------------------

    @mock.patch("src.notification_sender.feishu_sender.Path")
    def test_send_feishu_file_returns_false_when_file_not_found(self, mock_path_cls):
        """send_feishu_file returns False when the file does not exist."""
        mock_path = mock_path_cls.return_value
        mock_path.is_file.return_value = False
        cfg = _config(feishu_webhook_url="https://feishu.example/hook")
        sender = FeishuSender(cfg)
        result = sender.send_feishu_file("/nonexistent/report.md")
        self.assertFalse(result)

    @mock.patch("src.notification_sender.feishu_sender.Path")
    @mock.patch("src.notification_sender.feishu_sender.requests.post")
    def test_send_feishu_file_webhook_reads_file_and_sends_content(self, mock_post, mock_path_cls):
        """Webhook fallback reads the file and sends its content as a message."""
        mock_post.return_value = _response(200, {"code": 0})
        mock_path = mock_path_cls.return_value
        mock_path.is_file.return_value = True
        mock_path.name = "report_20260705.md"
        mock_path.suffix = ".md"
        mock_path.read_text.return_value = "# Test Report\n\nHello"
        cfg = _config(feishu_webhook_url="https://feishu.example/hook")
        sender = FeishuSender(cfg)
        result = sender.send_feishu_file("/tmp/report_20260705.md")
        self.assertTrue(result)
        mock_post.assert_called_once()
        payload = mock_post.call_args.kwargs["json"]
        rendered = payload["card"]["elements"][0]["text"]["content"]
        self.assertIn("📄 Markdown 文件内容: report_20260705.md", rendered)
        self.assertIn("**Test Report**", rendered)

    @mock.patch("src.notification_sender.feishu_sender.Path")
    @mock.patch("src.notification_sender.feishu_sender.requests.post")
    def test_send_feishu_file_webhook_strips_hidden_metadata_from_file_content(self, mock_post, mock_path_cls):
        mock_post.return_value = _response(200, {"code": 0})
        mock_path = mock_path_cls.return_value
        mock_path.is_file.return_value = True
        mock_path.name = "report.md"
        mock_path.suffix = ".md"
        mock_path.read_text.return_value = "[dsa-market-region]: # (cn)\n\n# Test Report\n\nHello"
        cfg = _config(feishu_webhook_url="https://feishu.example/hook")
        sender = FeishuSender(cfg)

        result = sender.send_feishu_file("/tmp/report.md")

        self.assertTrue(result)
        rendered = mock_post.call_args.kwargs["json"]["card"]["elements"][0]["text"]["content"]
        self.assertNotIn("[dsa-market-region]", rendered)
        self.assertIn("**Test Report**", rendered)

    @mock.patch("src.notification_sender.feishu_sender.Path")
    def test_send_feishu_file_webhook_unreadable_file_returns_false(self, mock_path_cls):
        """Webhook fallback returns False when the file cannot be read."""
        mock_path = mock_path_cls.return_value
        mock_path.is_file.return_value = True
        mock_path.read_text.side_effect = OSError("Permission denied")
        cfg = _config(feishu_webhook_url="https://feishu.example/hook")
        sender = FeishuSender(cfg)
        result = sender.send_feishu_file("/tmp/protected.md")
        self.assertFalse(result)

    @mock.patch("src.notification_sender.feishu_sender.Path")
    def test_send_feishu_file_app_bot_missing_chat_id_returns_false(self, mock_path_cls):
        """App Bot mode returns False when chat_id is not configured."""
        mock_path = mock_path_cls.return_value
        mock_path.is_file.return_value = True
        cfg = _config(feishu_app_id="cli_app", feishu_app_secret="secret")
        sender = FeishuSender(cfg)
        result = sender.send_feishu_file("/tmp/report.md")
        self.assertFalse(result)

    @mock.patch("src.notification_sender.feishu_sender._CreateFileRequestBody", create=True)
    @mock.patch("src.notification_sender.feishu_sender._CreateFileRequest", create=True)
    @mock.patch("src.notification_sender.feishu_sender.FEISHU_FILE_SDK_AVAILABLE", True)
    @mock.patch("src.notification_sender.feishu_sender.Path")
    def test_send_feishu_file_app_bot_uploads_file_and_sends_message(self, *_):
        """App Bot uploads the file via SDK and sends a file message."""
        mock_path = mock.MagicMock()
        mock_path.is_file.return_value = True
        mock_path.name = "report.md"
        mock_path.suffix = ".md"
        mock_path.open.return_value.__enter__.return_value = mock.MagicMock()
        with mock.patch("src.notification_sender.feishu_sender.Path", return_value=mock_path):
            cfg = _config(
                feishu_app_id="cli_app",
                feishu_app_secret="secret",
                feishu_chat_id="oc_chat",
            )
            sender = FeishuSender(cfg)
            dummy_client = mock.MagicMock()
            file_resp = mock.MagicMock()
            file_resp.success.return_value = True
            file_resp.code = 0
            file_resp.msg = "ok"
            file_resp.data.file_key = "file_key_abc"
            dummy_client.im.v1.file.create.return_value = file_resp
            with mock.patch.object(FeishuSender, "_ensure_app_client", return_value=dummy_client), \
                 mock.patch.object(FeishuSender, "_app_send_raw", return_value=True) as mock_raw:
                result = sender.send_feishu_file("/tmp/report.md")
        self.assertTrue(result)
        dummy_client.im.v1.file.create.assert_called_once()
        mock_raw.assert_called_once()
        self.assertEqual(mock_raw.call_args[0][1], "file")
        content_json = json.loads(mock_raw.call_args[0][2])
        self.assertEqual(content_json["file_key"], "file_key_abc")

    @mock.patch("src.notification_sender.feishu_sender._CreateFileRequestBody", create=True)
    @mock.patch("src.notification_sender.feishu_sender._CreateFileRequest", create=True)
    @mock.patch("src.notification_sender.feishu_sender.FEISHU_FILE_SDK_AVAILABLE", True)
    @mock.patch("src.notification_sender.feishu_sender.tempfile.NamedTemporaryFile")
    def test_send_feishu_file_app_bot_strips_hidden_metadata_before_upload(self, mock_tmpfile, *_):
        mock_path = mock.MagicMock()
        mock_path.is_file.return_value = True
        mock_path.name = "report.md"
        mock_path.suffix = ".md"
        mock_path.read_text.return_value = "[dsa-market-region]: # (cn)\n\n# Test Report\n\nHello"

        temp_handle = mock.MagicMock()
        temp_handle.name = "/tmp/feishu_sanitized.md"
        temp_handle.__enter__.return_value = temp_handle
        temp_handle.__exit__.return_value = None
        mock_tmpfile.return_value = temp_handle

        sanitized_path = mock.MagicMock()
        sanitized_path.name = "feishu_sanitized.md"
        sanitized_path.suffix = ".md"
        sanitized_path.open.return_value.__enter__.return_value = mock.MagicMock()
        sanitized_path.unlink.return_value = None

        with mock.patch("src.notification_sender.feishu_sender.Path", side_effect=[mock_path, sanitized_path]):
            cfg = _config(
                feishu_app_id="cli_app",
                feishu_app_secret="secret",
                feishu_chat_id="oc_chat",
            )
            sender = FeishuSender(cfg)
            dummy_client = mock.MagicMock()
            file_resp = mock.MagicMock()
            file_resp.success.return_value = True
            file_resp.code = 0
            file_resp.msg = "ok"
            file_resp.data.file_key = "file_key_abc"
            dummy_client.im.v1.file.create.return_value = file_resp
            with mock.patch.object(FeishuSender, "_ensure_app_client", return_value=dummy_client), \
                 mock.patch.object(FeishuSender, "_app_send_raw", return_value=True):
                result = sender.send_feishu_file("/tmp/report.md")

        self.assertTrue(result)
        temp_handle.write.assert_called_once()
        written_content = temp_handle.write.call_args.args[0]
        self.assertNotIn("[dsa-market-region]", written_content)
        self.assertIn("# Test Report", written_content)
        sanitized_path.open.assert_called_once()
        sanitized_path.unlink.assert_called_once()

    @mock.patch("src.notification_sender.feishu_sender._CreateFileRequestBody", create=True)
    @mock.patch("src.notification_sender.feishu_sender._CreateFileRequest", create=True)
    @mock.patch("src.notification_sender.feishu_sender.FEISHU_FILE_SDK_AVAILABLE", True)
    def test_send_feishu_file_app_bot_upload_failure_returns_false(self, *_):
        """App Bot returns False when the file upload fails."""
        mock_path = mock.MagicMock()
        mock_path.is_file.return_value = True
        mock_path.name = "report.md"
        mock_path.suffix = ".md"
        mock_path.open.return_value.__enter__.return_value = mock.MagicMock()
        with mock.patch("src.notification_sender.feishu_sender.Path", return_value=mock_path):
            cfg = _config(
                feishu_app_id="cli_app",
                feishu_app_secret="secret",
                feishu_chat_id="oc_chat",
            )
            sender = FeishuSender(cfg)
            dummy_client = mock.MagicMock()
            file_resp = mock.MagicMock()
            file_resp.success.return_value = False
            file_resp.code = 999
            file_resp.msg = "upload failed"
            dummy_client.im.v1.file.create.return_value = file_resp
            with mock.patch.object(FeishuSender, "_ensure_app_client", return_value=dummy_client):
                result = sender.send_feishu_file("/tmp/report.md")
        self.assertFalse(result)

    @mock.patch("src.notification_sender.feishu_sender._CreateFileRequestBody", create=True)
    @mock.patch("src.notification_sender.feishu_sender._CreateFileRequest", create=True)
    @mock.patch("src.notification_sender.feishu_sender.FEISHU_FILE_SDK_AVAILABLE", True)
    def test_send_feishu_file_app_bot_missing_file_key_returns_false(self, *_):
        """App Bot returns False when upload succeeds but file_key is missing."""
        mock_path = mock.MagicMock()
        mock_path.is_file.return_value = True
        mock_path.name = "report.md"
        mock_path.suffix = ".md"
        mock_path.open.return_value.__enter__.return_value = mock.MagicMock()
        with mock.patch("src.notification_sender.feishu_sender.Path", return_value=mock_path):
            cfg = _config(
                feishu_app_id="cli_app",
                feishu_app_secret="secret",
                feishu_chat_id="oc_chat",
            )
            sender = FeishuSender(cfg)
            dummy_client = mock.MagicMock()
            file_resp = mock.MagicMock()
            file_resp.success.return_value = True
            file_resp.data = None
            dummy_client.im.v1.file.create.return_value = file_resp
            with mock.patch.object(FeishuSender, "_ensure_app_client", return_value=dummy_client):
                result = sender.send_feishu_file("/tmp/report.md")
        self.assertFalse(result)

    def test_file_upload_sdk_classes_exist_non_mock(self):
        """Smoke: lark-oapi SDK actually exports CreateFileRequest/RequestBody."""
        from lark_oapi.api.im.v1 import CreateFileRequest, CreateFileRequestBody
        self.assertTrue(hasattr(CreateFileRequest, 'builder'))
        self.assertTrue(hasattr(CreateFileRequestBody, 'builder'))


class TestEmailSender(unittest.TestCase):
    """Unit tests for EmailSender (config and receiver logic; send path covered via service)."""

    def test_send_returns_false_when_not_configured(self):
        cfg = _config()
        sender = EmailSender(cfg)
        result = sender.send_to_email("body")
        self.assertFalse(result)

    def test_get_receivers_for_stocks_no_groups_returns_default(self):
        cfg = _config(
            email_sender="a@qq.com",
            email_password="p",
            email_receivers=["b@qq.com", "c@qq.com"],
        )
        sender = EmailSender(cfg)
        self.assertEqual(
            sender.get_receivers_for_stocks(["000001"]),
            ["b@qq.com", "c@qq.com"],
        )

    def test_get_receivers_for_stocks_with_matching_group(self):
        cfg = _config(
            email_sender="a@qq.com",
            email_password="p",
            email_receivers=["default@qq.com"],
            stock_email_groups=[(["000001", "600519"], ["group1@qq.com"])],
        )
        sender = EmailSender(cfg)
        self.assertEqual(
            sender.get_receivers_for_stocks(["000001"]),
            ["group1@qq.com"],
        )

    def test_get_receivers_for_stocks_no_match_falls_back_to_default(self):
        cfg = _config(
            email_sender="a@qq.com",
            email_password="p",
            email_receivers=["default@qq.com"],
            stock_email_groups=[(["000001"], ["group@qq.com"])],
        )
        sender = EmailSender(cfg)
        self.assertEqual(
            sender.get_receivers_for_stocks(["999999"]),
            ["default@qq.com"],
        )

    def test_get_all_email_receivers_returns_union(self):
        cfg = _config(
            email_sender="a@qq.com",
            email_password="p",
            email_receivers=["default@qq.com"],
            stock_email_groups=[
                (["000001"], ["g1@qq.com"]),
                (["600519"], ["g2@qq.com"]),
            ],
        )
        sender = EmailSender(cfg)
        receivers = sender.get_all_email_receivers()
        self.assertIn("g1@qq.com", receivers)
        self.assertIn("g2@qq.com", receivers)
        self.assertIn("default@qq.com", receivers)

    @mock.patch("smtplib.SMTP_SSL")
    def test_send_to_email_encodes_non_ascii_sender_name(self, mock_smtp_ssl):
        cfg = _config(
            email_sender="a@qq.com",
            email_password="p",
            email_receivers=["b@qq.com"],
            email_sender_name="daily_stock_analysis股票分析助手",
        )
        sender = EmailSender(cfg)

        result = sender.send_to_email("body", subject="测试主题")

        self.assertTrue(result)
        server = mock_smtp_ssl.return_value
        server.send_message.assert_called_once()
        msg = server.send_message.call_args[0][0]
        realname, addr = parseaddr(msg["From"])
        self.assertEqual(addr, "a@qq.com")
        self.assertEqual(
            str(make_header(decode_header(realname))),
            "daily_stock_analysis股票分析助手",
        )
        server.quit.assert_called_once()

    @mock.patch("smtplib.SMTP_SSL")
    def test_send_to_email_strips_hidden_market_metadata(self, mock_smtp_ssl):
        cfg = _config(
            email_sender="a@qq.com",
            email_password="p",
            email_receivers=["b@qq.com"],
        )
        sender = EmailSender(cfg)

        result = sender.send_to_email("[dsa-market-region]: # (cn)\n\n# 🎯 Market Review\n\nBody")

        self.assertTrue(result)
        msg = mock_smtp_ssl.return_value.send_message.call_args[0][0]
        payloads = msg.get_payload()
        self.assertNotIn("[dsa-market-region]", payloads[0].get_payload(decode=True).decode("utf-8"))
        self.assertNotIn("[dsa-market-region]", payloads[1].get_payload(decode=True).decode("utf-8"))

    @mock.patch("smtplib.SMTP_SSL")
    def test_send_image_email_encodes_non_ascii_sender_name(self, mock_smtp_ssl):
        cfg = _config(
            email_sender="a@qq.com",
            email_password="p",
            email_receivers=["b@qq.com"],
            email_sender_name="daily_stock_analysis股票分析助手",
        )
        sender = EmailSender(cfg)

        result = sender._send_email_with_inline_image(b"PNG_BYTES", receivers=["b@qq.com"])

        self.assertTrue(result)
        server = mock_smtp_ssl.return_value
        server.send_message.assert_called_once()
        msg = server.send_message.call_args[0][0]
        realname, addr = parseaddr(msg["From"])
        self.assertEqual(addr, "a@qq.com")
        self.assertEqual(
            str(make_header(decode_header(realname))),
            "daily_stock_analysis股票分析助手",
        )
        server.quit.assert_called_once()


class TestNtfySender(unittest.TestCase):
    """Unit tests for NtfySender."""

    def test_send_returns_false_when_not_configured(self):
        cfg = _config()
        sender = NtfySender(cfg)

        result = sender.send_to_ntfy("hello")

        self.assertFalse(result)

    @mock.patch("src.notification_sender.ntfy_sender.requests.post")
    def test_send_success_uses_json_publish_with_topic_endpoint(self, mock_post):
        mock_post.return_value = _response(200)
        cfg = _config(
            ntfy_url="https://ntfy.sh/dsa-topic",
            ntfy_token="secret-token",
            webhook_verify_ssl=False,
        )
        sender = NtfySender(cfg)

        result = sender.send_to_ntfy("正文 **Markdown**", title="中文标题", timeout_seconds=5)

        self.assertTrue(result)
        mock_post.assert_called_once()
        self.assertEqual(mock_post.call_args.args[0], "https://ntfy.sh")
        call_kw = mock_post.call_args.kwargs
        self.assertEqual(
            json.loads(call_kw["data"].decode("utf-8")),
            {
                "topic": "dsa-topic",
                "title": "中文标题",
                "message": "正文 **Markdown**",
                "markdown": True,
            },
        )
        # The body is raw UTF-8, not \uXXXX escapes that double its size.
        self.assertIn("正文".encode("utf-8"), call_kw["data"])
        self.assertEqual(call_kw["headers"]["Authorization"], "Bearer secret-token")
        self.assertEqual(call_kw["timeout"], 5)
        self.assertFalse(call_kw["verify"])

    @mock.patch("src.notification_sender.ntfy_sender.requests.post")
    def test_send_strips_hidden_market_region_metadata_from_message(self, mock_post):
        mock_post.return_value = _response(200)
        cfg = _config(ntfy_url="https://ntfy.sh/dsa-topic")
        sender = NtfySender(cfg)

        result = sender.send_to_ntfy("[dsa-market-region]: # (cn)\n\n# 🎯 Market Review\n\nBody")

        self.assertTrue(result)
        self.assertEqual(
            json.loads(mock_post.call_args.kwargs["data"].decode("utf-8"))["message"],
            "# 🎯 Market Review\n\nBody",
        )

    @mock.patch("src.notification_sender.ntfy_sender.requests.post")
    def test_send_supports_self_hosted_path_prefix(self, mock_post):
        mock_post.return_value = _response(200)
        cfg = _config(ntfy_url="https://example.com/ntfy/dsa-topic")
        sender = NtfySender(cfg)

        result = sender.send_to_ntfy("body", title="title")

        self.assertTrue(result)
        self.assertEqual(mock_post.call_args.args[0], "https://example.com/ntfy")
        self.assertEqual(
            json.loads(mock_post.call_args.kwargs["data"].decode("utf-8"))["topic"],
            "dsa-topic",
        )

    @staticmethod
    def _long_chinese_report() -> str:
        sections = [
            f"## 股票 {index}\n\n" + "这是一段用于验证分批发送的中文分析正文。" * 40
            for index in range(1, 9)
        ]
        return "# 📊 决策仪表盘\n\n" + "\n\n---\n\n".join(sections)

    @mock.patch("src.notification_sender.ntfy_sender.time.sleep")
    @mock.patch("src.notification_sender.ntfy_sender.requests.post")
    def test_send_long_report_is_split_within_ntfy_size_limits(self, mock_post, mock_sleep):
        mock_post.return_value = _response(200)
        cfg = _config(ntfy_url="https://ntfy.sh/dsa-topic")
        sender = NtfySender(cfg)
        report = self._long_chinese_report()
        self.assertGreater(len(report.encode("utf-8")), 4096 * 2)

        result = sender.send_to_ntfy(report, title="日报")

        self.assertTrue(result)
        total = mock_post.call_count
        self.assertGreaterEqual(total, 2)
        self.assertEqual(mock_sleep.call_count, total - 1)
        for index, call in enumerate(mock_post.call_args_list, start=1):
            body = call.kwargs["data"]
            payload = json.loads(body.decode("utf-8"))
            # ntfy turns a message of 4096+ bytes into an attachment and
            # rejects a JSON body above 8192 bytes with HTTP 413.
            self.assertLess(len(payload["message"].encode("utf-8")), 4096)
            self.assertLessEqual(len(body), 8192)
            self.assertEqual(payload["title"], f"日报 ({index}/{total})")
            self.assertEqual(payload["topic"], "dsa-topic")
            self.assertTrue(payload["markdown"])
        sent_text = "".join(
            json.loads(call.kwargs["data"].decode("utf-8"))["message"]
            for call in mock_post.call_args_list
        )
        for index in range(1, 9):
            self.assertIn(f"## 股票 {index}", sent_text)

    @mock.patch("src.notification_sender.ntfy_sender.time.sleep")
    @mock.patch("src.notification_sender.ntfy_sender.requests.post")
    def test_send_message_full_of_json_escapes_stays_under_body_limit(self, mock_post, _mock_sleep):
        mock_post.return_value = _response(200)
        cfg = _config(ntfy_url="https://ntfy.sh/dsa-topic")
        sender = NtfySender(cfg)

        result = sender.send_to_ntfy('"\n' * 6000, title="t")

        self.assertTrue(result)
        self.assertGreaterEqual(mock_post.call_count, 2)
        for call in mock_post.call_args_list:
            self.assertLessEqual(len(call.kwargs["data"]), 8192)

    @mock.patch("src.notification_sender.ntfy_sender.time.sleep")
    @mock.patch("src.notification_sender.ntfy_sender.requests.post")
    def test_send_short_message_is_not_split_or_renamed(self, mock_post, mock_sleep):
        mock_post.return_value = _response(200)
        cfg = _config(ntfy_url="https://ntfy.sh/dsa-topic")
        sender = NtfySender(cfg)

        result = sender.send_to_ntfy("股" * 1300, title="日报")

        self.assertTrue(result)
        mock_post.assert_called_once()
        mock_sleep.assert_not_called()
        payload = json.loads(mock_post.call_args.kwargs["data"].decode("utf-8"))
        self.assertEqual(payload["title"], "日报")
        self.assertEqual(payload["message"], "股" * 1300)

    @mock.patch("src.notification_sender.ntfy_sender.time.sleep")
    @mock.patch("src.notification_sender.ntfy_sender.requests.post")
    def test_send_long_report_fails_when_any_part_fails(self, mock_post, _mock_sleep):
        report = self._long_chinese_report()
        mock_post.side_effect = [_response(200), _response(500)] + [_response(200)] * 20
        cfg = _config(ntfy_url="https://ntfy.sh/dsa-topic")
        sender = NtfySender(cfg)

        result = sender.send_to_ntfy(report)

        self.assertFalse(result)
        # Later parts are still attempted so one failed part does not drop the rest.
        self.assertGreaterEqual(mock_post.call_count, 3)

    @mock.patch("src.notification_sender.ntfy_sender.requests.post")
    def test_send_returns_false_when_url_has_no_topic(self, mock_post):
        cfg = _config(ntfy_url="https://ntfy.sh")
        sender = NtfySender(cfg)

        result = sender.send_to_ntfy("body")

        self.assertFalse(result)
        mock_post.assert_not_called()

    @mock.patch("src.notification_sender.ntfy_sender.requests.post")
    def test_send_returns_false_when_url_scheme_is_not_http(self, mock_post):
        cfg = _config(ntfy_url="ftp://ntfy.example/dsa-topic")
        sender = NtfySender(cfg)

        result = sender.send_to_ntfy("body")

        self.assertFalse(result)
        mock_post.assert_not_called()

    @mock.patch("src.notification_sender.ntfy_sender.requests.post")
    def test_send_http_error_returns_false(self, mock_post):
        mock_post.return_value = _response(500)
        cfg = _config(ntfy_url="https://ntfy.sh/dsa-topic")
        sender = NtfySender(cfg)

        result = sender.send_to_ntfy("body")

        self.assertFalse(result)

    @mock.patch("src.notification_sender.ntfy_sender.requests.post")
    def test_send_timeout_does_not_log_token_value(self, mock_post):
        mock_post.side_effect = requests.exceptions.Timeout("secret-token")
        cfg = _config(ntfy_url="https://ntfy.sh/dsa-topic", ntfy_token="secret-token")
        sender = NtfySender(cfg)

        with self.assertLogs("src.notification_sender.ntfy_sender", level="ERROR") as captured:
            result = sender.send_to_ntfy("body")

        self.assertFalse(result)
        self.assertNotIn("secret-token", "\n".join(captured.output))


class TestGotifySender(unittest.TestCase):
    """Unit tests for GotifySender."""

    def test_send_returns_false_when_not_configured(self):
        cfg = _config()
        sender = GotifySender(cfg)

        result = sender.send_to_gotify("hello")

        self.assertFalse(result)

    def test_send_returns_false_when_token_is_blank(self):
        cfg = _config(gotify_url="https://gotify.example", gotify_token="   ")
        sender = GotifySender(cfg)

        result = sender.send_to_gotify("hello")

        self.assertFalse(result)

    @mock.patch("src.notification_sender.gotify_sender.requests.post")
    def test_send_success_uses_json_payload_and_header_auth(self, mock_post):
        mock_post.return_value = _response(200)
        cfg = _config(
            gotify_url="https://gotify.example",
            gotify_token="secret-token",
            webhook_verify_ssl=False,
        )
        sender = GotifySender(cfg)

        result = sender.send_to_gotify("正文 **Markdown**", title="中文标题", timeout_seconds=5)

        self.assertTrue(result)
        mock_post.assert_called_once()
        self.assertEqual(mock_post.call_args.args[0], "https://gotify.example/message")
        call_kw = mock_post.call_args.kwargs
        self.assertEqual(
            call_kw["json"],
            {
                "title": "中文标题",
                "message": "正文 **Markdown**",
                "extras": {
                    "client::display": {
                        "contentType": "text/markdown",
                    },
                },
            },
        )
        self.assertEqual(call_kw["headers"]["X-Gotify-Key"], "secret-token")
        self.assertNotIn("secret-token", mock_post.call_args.args[0])
        self.assertEqual(call_kw["timeout"], 5)
        self.assertFalse(call_kw["verify"])

    @mock.patch("src.notification_sender.gotify_sender.requests.post")
    def test_send_strips_hidden_market_region_metadata_from_message(self, mock_post):
        mock_post.return_value = _response(200)
        cfg = _config(gotify_url="https://gotify.example", gotify_token="secret-token")
        sender = GotifySender(cfg)

        result = sender.send_to_gotify("[dsa-market-region]: # (cn)\n\n# 🎯 Market Review\n\nBody")

        self.assertTrue(result)
        self.assertEqual(
            mock_post.call_args.kwargs["json"]["message"],
            "# 🎯 Market Review\n\nBody",
        )

    @mock.patch("src.notification_sender.gotify_sender.requests.post")
    def test_send_supports_reverse_proxy_path_prefix(self, mock_post):
        mock_post.return_value = _response(200)
        cfg = _config(gotify_url="https://example.com/gotify", gotify_token="secret-token")
        sender = GotifySender(cfg)

        result = sender.send_to_gotify("body", title="title")

        self.assertTrue(result)
        self.assertEqual(mock_post.call_args.args[0], "https://example.com/gotify/message")

    @mock.patch("src.notification_sender.gotify_sender.requests.post")
    def test_send_returns_false_when_url_already_includes_message_endpoint(self, mock_post):
        cfg = _config(gotify_url="https://gotify.example/message", gotify_token="secret-token")
        sender = GotifySender(cfg)

        result = sender.send_to_gotify("body")

        self.assertFalse(result)
        mock_post.assert_not_called()

    @mock.patch("src.notification_sender.gotify_sender.requests.post")
    def test_send_timeout_does_not_log_token_value(self, mock_post):
        mock_post.side_effect = requests.exceptions.Timeout("secret-token")
        cfg = _config(gotify_url="https://gotify.example", gotify_token="secret-token")
        sender = GotifySender(cfg)

        with self.assertLogs("src.notification_sender.gotify_sender", level="ERROR") as captured:
            result = sender.send_to_gotify("body")

        self.assertFalse(result)
        self.assertNotIn("secret-token", "\n".join(captured.output))


class TestAstrbotSender(unittest.TestCase):
    """Unit tests for AstrbotSender."""

    @mock.patch("src.notification_sender.astrbot_sender.requests.post")
    def test_failures_do_not_log_webhook_paths_or_response_bodies(self, mock_post):
        url = "https://astrbot.example/hooks/private-route?key=private-query"
        sender = AstrbotSender(_config(astrbot_url=url))
        rejected = _response(403)
        rejected.text = "Rejected hook private-route"
        mock_post.side_effect = [rejected, requests.ConnectionError(f"Failed to connect to {url}")]

        with self.assertLogs("src.notification_sender.astrbot_sender", level="DEBUG") as logs:
            self.assertFalse(sender.send_to_astrbot("hello"))
            self.assertFalse(sender.send_to_astrbot("hello"))
        output = "\n".join(logs.output)
        self.assertIn("HTTP 403", output)
        self.assertIn("ConnectionError", output)
        self.assertNotIn("private-route", output)
        self.assertNotIn("private-query", output)
        self.assertNotIn("Rejected hook", output)

    def test_send_returns_false_when_no_url(self):
        cfg = _config()
        sender = AstrbotSender(cfg)
        result = sender.send_to_astrbot("hello")
        self.assertFalse(result)

    @mock.patch("src.notification_sender.astrbot_sender.requests.post")
    def test_send_success_returns_true(self, mock_post):
        mock_post.return_value = _response(200)
        cfg = _config(astrbot_url="https://astrbot.example/api")
        sender = AstrbotSender(cfg)
        result = sender.send_to_astrbot("hello")
        self.assertTrue(result)
        self.assertEqual(mock_post.call_args[0][0], "https://astrbot.example/api")

    @mock.patch("src.notification_sender.astrbot_sender.requests.post")
    def test_send_strips_hidden_market_region_metadata_before_html_conversion(self, mock_post):
        mock_post.return_value = _response(200)
        cfg = _config(astrbot_url="https://astrbot.example/api")
        sender = AstrbotSender(cfg)

        result = sender.send_to_astrbot("[dsa-market-region]: # (us)\n\n# 🎯 Market Review\n\nBody")

        self.assertTrue(result)
        payload = mock_post.call_args.kwargs["json"]["content"]
        self.assertNotIn("[dsa-market-region]", payload)
        self.assertIn("Market Review", payload)
        self.assertIn("Body", payload)


class TestCustomWebhookSender(unittest.TestCase):
    """Unit tests for CustomWebhookSender."""

    def test_send_returns_false_when_no_urls(self):
        cfg = _config()
        sender = CustomWebhookSender(cfg)
        result = sender.send_to_custom("hello")
        self.assertFalse(result)

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_send_success_payload_has_text_and_content(self, mock_post):
        mock_post.return_value = _response(200)
        cfg = _config(custom_webhook_urls=["https://example.com/webhook"])
        sender = CustomWebhookSender(cfg)
        result = sender.send_to_custom("hello")
        self.assertTrue(result)
        body = mock_post.call_args[1]["data"].decode("utf-8")
        self.assertIn("hello", body)

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_send_strips_hidden_market_region_metadata_from_payload(self, mock_post):
        mock_post.return_value = _response(200)
        cfg = _config(custom_webhook_urls=["https://example.com/webhook"])
        sender = CustomWebhookSender(cfg)

        result = sender.send_to_custom("[dsa-market-region]: # (cn)\n\n# 🎯 Market Review\n\nBody")

        self.assertTrue(result)
        body = mock_post.call_args.kwargs["data"].decode("utf-8")
        self.assertNotIn("[dsa-market-region]", body)
        self.assertIn("Market Review", body)
        self.assertIn("Body", body)

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_send_returns_true_when_one_custom_webhook_succeeds(self, mock_post):
        mock_post.side_effect = [_response(500), _response(200)]
        cfg = _config(
            custom_webhook_urls=[
                "https://example.com/fail",
                "https://example.com/ok",
            ]
        )
        sender = CustomWebhookSender(cfg)

        result = sender.send_to_custom("hello")

        self.assertTrue(result)
        self.assertEqual(mock_post.call_count, 2)

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_test_custom_webhooks_returns_ordered_attempts(self, mock_post):
        mock_post.side_effect = [_response(500), _response(200)]
        cfg = _config(
            custom_webhook_urls=[
                "https://example.com/fail?access_token=secret",
                "https://example.com/ok",
            ]
        )
        sender = CustomWebhookSender(cfg)

        attempts = sender.test_custom_webhooks("hello", timeout_seconds=7)

        self.assertEqual(len(attempts), 2)
        self.assertFalse(attempts[0]["success"])
        self.assertTrue(attempts[1]["success"])
        self.assertEqual(attempts[0]["http_status"], 500)
        self.assertEqual(mock_post.call_args_list[0].kwargs["timeout"], 7)

    def test_bark_payload_shape_is_stable(self):
        sender = CustomWebhookSender(_config())

        payload = sender._build_custom_webhook_payload("https://api.day.app/key", "hello")

        self.assertEqual(
            payload,
            {
                "title": "股票分析报告",
                "body": "hello",
                "group": "stock",
            },
        )

    def test_bark_payload_truncates_long_content(self):
        sender = CustomWebhookSender(_config())

        payload = sender._build_custom_webhook_payload("https://api.day.app/key", "x" * 5000)

        self.assertEqual(payload["body"], "x" * 2997 + "...")

    @staticmethod
    def _apns_payload_bytes(payload: dict) -> int:
        """Approximate the APNs payload Bark server builds (Go encoding/json)."""
        apns = {
            "aps": {
                "alert": {"title": payload.get("title", ""), "body": payload.get("body", "")},
                "category": "myNotificationCategory",
                "mutable-content": 1,
                "sound": "1107.caf",
                "thread-id": payload.get("group", ""),
            },
            "group": payload.get("group", ""),
        }
        raw = json.dumps(apns, ensure_ascii=False, separators=(",", ":"))
        for ch, escaped in (
            ("<", "\\u003c"),
            (">", "\\u003e"),
            ("&", "\\u0026"),
            ("\u2028", "\\u2028"),
            ("\u2029", "\\u2029"),
        ):
            raw = raw.replace(ch, escaped)
        return len(raw.encode("utf-8"))

    def test_bark_payload_fits_apns_limit_for_chinese_report(self):
        """Issue #2503: 4000 CJK chars (~12KB) exceeded APNs 4096-byte payload limit."""
        sender = CustomWebhookSender(_config())
        report = "\n".join(
            f"> **贵州茅台(600519)** 建议：持有 | 评分 72 | 趋势 <多头> & 量能放大 {i}"
            for i in range(300)
        )
        self.assertGreater(len(report.encode("utf-8")), 4096)

        payload = sender._build_custom_webhook_payload("https://api.day.app/key", report)

        self.assertTrue(payload["body"].endswith("..."))
        from src.formatters import markdown_to_plain_text
        expected_plain = markdown_to_plain_text(report)
        self.assertTrue(expected_plain.startswith(payload["body"][:-3]))
        self.assertNotIn("**", payload["body"])
        self.assertLessEqual(sender._bark_encoded_bytes(payload["body"]), 3000)
        self.assertLess(self._apns_payload_bytes(payload), 4096)

    def test_bark_short_content_is_not_truncated(self):
        sender = CustomWebhookSender(_config())
        content = "贵州茅台 建议持有" * 50

        payload = sender._build_custom_webhook_payload("https://api.day.app/key", content)

        self.assertEqual(payload["body"], content)

    def test_bark_custom_body_template_content_fits_apns_limit(self):
        cfg = _config(
            custom_webhook_body_template=(
                '{"title":$title_json,"body":$content_json,"group":"stock"}'
            ),
        )
        sender = CustomWebhookSender(cfg)
        report = "贵州茅台建议持有，" * 1000

        payload = sender._build_custom_webhook_payload("https://api.day.app/key", report)

        self.assertTrue(payload["body"].endswith("..."))
        self.assertLess(self._apns_payload_bytes(payload), 4096)

    def test_custom_body_template_does_not_truncate_non_bark_url(self):
        cfg = _config(custom_webhook_body_template='{"content":$content_json}')
        sender = CustomWebhookSender(cfg)
        report = "贵州茅台建议持有，" * 1000

        payload = sender._build_custom_webhook_payload("https://example.com/hook", report)

        self.assertEqual(payload["content"], report)

    def test_bark_detection_uses_hostname_not_substring(self):
        cfg = _config(custom_webhook_body_template='{"content":$content_json}')
        sender = CustomWebhookSender(cfg)
        report = "x" * 5000

        for url in (
            "https://notify.example.org/webhook?source=api.day.app",
            "https://notify.example.org/api.day.app/hook",
            "https://api.day.app.example.org/hook",
        ):
            with self.subTest(url=url):
                self.assertFalse(sender._is_bark_webhook(url))
                payload = sender._build_custom_webhook_payload(url, report)
                self.assertEqual(payload["content"], report)

        self.assertTrue(sender._is_bark_webhook("https://API.day.app/key"))
        self.assertTrue(sender._is_bark_webhook("https://api.day.app:443/key"))

    def test_bark_raw_content_template_keeps_escape_across_truncation_boundary(self):
        """Truncation must not split a JSON escape in a raw $content template."""
        cfg = _config(
            custom_webhook_body_template='{"body":"$content","group":"alerts","sound":"bell"}',
        )
        sender = CustomWebhookSender(cfg)
        # The raw escape "\\n" ends exactly at the 2997-byte budget, so cutting
        # the raw text before rendering would leave a dangling backslash.
        content = "a" * 2995 + "\\n" + "b" * 3000

        payload = sender._build_custom_webhook_payload("https://api.day.app/key", content)

        self.assertEqual(payload["group"], "alerts")
        self.assertEqual(payload["sound"], "bell")
        # Truncated after parsing: the decoded newline is trimmed, not split.
        self.assertEqual(payload["body"], "a" * 2995 + "...")

    def test_bark_counts_line_separators_as_go_json_escapes(self):
        sender = CustomWebhookSender(_config())
        self.assertEqual(sender._bark_encoded_bytes("\u2028\u2029"), 12)

        payload = sender._build_custom_webhook_payload("https://api.day.app/key", "好\u2028" * 1000)

        # Each pair is 3 + 6 bytes, so 333 pairs fill the 2997-byte budget.
        self.assertEqual(payload["body"], "好\u2028" * 332 + "好...")
        self.assertLess(self._apns_payload_bytes(payload), 4096)

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_send_to_custom_posts_bark_body_within_apns_limit(self, mock_post):
        mock_post.return_value = _response(200)
        sender = CustomWebhookSender(_config(custom_webhook_urls=["https://api.day.app/key"]))

        self.assertTrue(sender.send_to_custom("贵州茅台建议持有，" * 1000))

        sent = json.loads(mock_post.call_args.kwargs["data"].decode("utf-8"))
        self.assertEqual(set(sent), {"title", "body", "group"})
        self.assertLess(self._apns_payload_bytes(sent), 4096)

    def test_custom_body_template_overrides_bark_auto_payload(self):
        cfg = _config(
            custom_webhook_body_template=(
                '{"title":$title_json,"body":$content_json,"sound":"bell"}'
            ),
        )
        sender = CustomWebhookSender(cfg)

        payload = sender._build_custom_webhook_payload("https://api.day.app/key", "hello")

        self.assertEqual(
            payload,
            {
                "title": "股票分析报告",
                "body": "hello",
                "sound": "bell",
            },
        )
        self.assertNotIn("group", payload)

    def test_custom_body_template_json_placeholders_escape_content(self):
        cfg = _config(
            custom_webhook_body_template=(
                '{"title":$title_json,"content":$content_json}'
            ),
        )
        sender = CustomWebhookSender(cfg)

        payload = sender._build_custom_webhook_payload(
            "https://example.com/webhook",
            'line 1\nline "2"',
        )

        self.assertEqual(
            payload,
            {
                "title": "股票分析报告",
                "content": 'line 1\nline "2"',
            },
        )

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_send_uses_custom_body_template(self, mock_post):
        mock_post.return_value = _response(200)
        cfg = _config(
            custom_webhook_urls=["https://example.com/webhook"],
            custom_webhook_body_template='{"msg_type":"text","content":$content_json}',
        )
        sender = CustomWebhookSender(cfg)

        result = sender.send_to_custom('hello "world"')

        self.assertTrue(result)
        body = mock_post.call_args[1]["data"].decode("utf-8")
        self.assertEqual(
            json.loads(body),
            {"msg_type": "text", "content": 'hello "world"'},
        )

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_dingtalk_send_uses_custom_body_template(self, mock_post):
        mock_post.return_value = _response(200)
        cfg = _config(
            custom_webhook_urls=["https://oapi.dingtalk.com/robot/send?access_token=token"],
            custom_webhook_body_template='{"msgtype":"text","text":{"content":$content_json}}',
        )
        sender = CustomWebhookSender(cfg)

        result = sender.send_to_custom("hello dingtalk")

        self.assertTrue(result)
        mock_post.assert_called_once()
        body = mock_post.call_args[1]["data"].decode("utf-8")
        self.assertEqual(
            json.loads(body),
            {"msgtype": "text", "text": {"content": "hello dingtalk"}},
        )

    @mock.patch("time.sleep", return_value=None)
    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_dingtalk_template_failure_falls_back_to_chunked_send(
        self, mock_post, _mock_sleep
    ):
        mock_post.side_effect = [_response(400), _response(200), _response(200), _response(200)]
        cfg = _config(
            custom_webhook_urls=["https://oapi.dingtalk.com/robot/send?access_token=token"],
            custom_webhook_body_template='{"msgtype":"text","text":{"content":$content_json}}',
        )
        sender = CustomWebhookSender(cfg)

        result = sender.send_to_custom("A" * 40000)

        self.assertTrue(result)
        self.assertGreater(mock_post.call_count, 1)
        first_body = json.loads(mock_post.call_args_list[0].kwargs["data"].decode("utf-8"))
        fallback_body = json.loads(mock_post.call_args_list[1].kwargs["data"].decode("utf-8"))
        self.assertEqual(first_body["msgtype"], "text")
        self.assertEqual(fallback_body["msgtype"], "markdown")
        self.assertIn("markdown", fallback_body)

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_invalid_custom_body_template_falls_back(self, mock_post):
        mock_post.return_value = _response(200)
        cfg = _config(
            custom_webhook_urls=["https://example.com/webhook"],
            custom_webhook_body_template='{"content": $content',
        )
        sender = CustomWebhookSender(cfg)

        result = sender.send_to_custom("hello")

        self.assertTrue(result)
        body = mock_post.call_args[1]["data"].decode("utf-8")
        self.assertIn("hello", body)

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_non_object_custom_body_template_falls_back(self, mock_post):
        mock_post.return_value = _response(200)
        cfg = _config(
            custom_webhook_urls=["https://example.com/webhook"],
            custom_webhook_body_template='["not", "object"]',
        )
        sender = CustomWebhookSender(cfg)

        result = sender.send_to_custom("hello")

        self.assertTrue(result)
        body = json.loads(mock_post.call_args[1]["data"].decode("utf-8"))
        self.assertEqual(body["content"], "hello")
        self.assertEqual(body["message"], "hello")

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_send_accepts_204_no_content_for_discord_and_generic_webhooks(self, mock_post):
        mock_post.side_effect = [_response(204), _response(201), _response(202)]
        cfg = _config(
            custom_webhook_urls=[
                "https://discord.com/api/webhooks/123/abc",
                "https://example.com/created",
                "https://example.com/accepted",
            ]
        )
        sender = CustomWebhookSender(cfg)

        result = sender.send_to_custom("hello 2xx")

        self.assertTrue(result)
        self.assertEqual(mock_post.call_count, 3)

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_test_custom_webhooks_accepts_204_no_content(self, mock_post):
        mock_post.return_value = _response(204)
        cfg = _config(custom_webhook_urls=["https://discord.com/api/webhooks/123/abc"])
        sender = CustomWebhookSender(cfg)

        attempts = sender.test_custom_webhooks("hello", timeout_seconds=5)

        self.assertEqual(len(attempts), 1)
        self.assertTrue(attempts[0]["success"])
        self.assertEqual(attempts[0]["http_status"], 204)
        self.assertIsNone(attempts[0]["error_code"])

    @mock.patch("time.sleep", return_value=None)
    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_dingtalk_http_200_nonzero_errcode_fails_and_triggers_template_fallback(
        self, mock_post, _mock_sleep
    ):
        direct_cfg = _config(
            custom_webhook_urls=["https://oapi.dingtalk.com/robot/send?access_token=token"]
        )
        direct_sender = CustomWebhookSender(direct_cfg)

        mock_post.return_value = _response(200, {"errcode": 310000, "errmsg": "keywords not in content"})
        self.assertFalse(direct_sender.send_to_custom("hello"))

        attempts = direct_sender.test_custom_webhooks("hello")
        self.assertEqual(len(attempts), 1)
        self.assertFalse(attempts[0]["success"])
        self.assertEqual(attempts[0]["error_code"], "api_error")
        self.assertEqual(attempts[0]["http_status"], 200)

        mock_post.reset_mock()
        mock_post.side_effect = [
            _response(200, {"errcode": 400002, "errmsg": "msg too long"}),
            _response(200, {"errcode": 0, "errmsg": "ok"}),
            _response(200, {"errcode": 0, "errmsg": "ok"}),
            _response(200, {"errcode": 0, "errmsg": "ok"}),
        ]
        templated_cfg = _config(
            custom_webhook_urls=["https://oapi.dingtalk.com/robot/send?access_token=token"],
            custom_webhook_body_template='{"msgtype":"text","text":{"content":$content_json}}',
        )
        templated_sender = CustomWebhookSender(templated_cfg)

        self.assertTrue(templated_sender.send_to_custom("A" * 40000))
        self.assertGreater(mock_post.call_count, 1)

    @mock.patch("time.sleep", return_value=None)
    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_dingtalk_chunked_continues_after_request_exception_and_skips_empty(
        self, mock_post, _mock_sleep
    ):
        cfg = _config(
            custom_webhook_urls=["https://oapi.dingtalk.com/robot/send?access_token=token"]
        )
        sender = CustomWebhookSender(cfg)

        self.assertFalse(sender.send_to_custom("[dsa-market-region]: # (cn)\n   "))
        mock_post.assert_not_called()

        mock_post.side_effect = [
            requests.exceptions.Timeout("chunk 1 timed out"),
            _response(200, {"errcode": 0, "errmsg": "ok"}),
            _response(200, {"errcode": 0, "errmsg": "ok"}),
        ]
        result = sender.send_to_custom("A" * 40000)

        self.assertFalse(result)
        self.assertGreaterEqual(mock_post.call_count, 2)

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_non_dingtalk_webhook_with_dingtalk_in_query_succeeds_across_paths(self, mock_post):
        mock_post.return_value = _response(200, {"queued": True, "errcode": 12})
        cfg = _config(
            custom_webhook_urls=["https://relay.example/notify?route=dingtalk"],
            custom_webhook_body_template='{"msgtype":"text","text":{"content":$content_json}}',
        )
        sender = CustomWebhookSender(cfg)

        self.assertTrue(sender.send_to_custom("hello"))
        self.assertEqual(mock_post.call_count, 1)

        attempts = sender.test_custom_webhooks("hello")
        self.assertEqual(len(attempts), 1)
        self.assertTrue(attempts[0]["success"])
        self.assertEqual(mock_post.call_count, 2)

        self.assertTrue(sender._send_custom_webhook_image(b"png-bytes", fallback_content="hello"))
        self.assertEqual(mock_post.call_count, 3)

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_dingtalk_error_redacts_urls_and_tokens_in_logs_and_test_attempts(self, mock_post):
        mock_post.return_value = _response(
            200,
            {
                "errcode": 310000,
                "errmsg": (
                    "rejected https://oapi.dingtalk.com/robot/send"
                    "?access_token=SUPERSECRET123&sign=SIGSECRET456"
                ),
            },
        )
        cfg = _config(
            custom_webhook_urls=["https://oapi.dingtalk.com/robot/send?access_token=topsecret"],
        )
        sender = CustomWebhookSender(cfg)

        with self.assertLogs("src.notification_sender.custom_webhook_sender", level="ERROR") as captured:
            self.assertFalse(sender.send_to_custom("hello"))

        joined_logs = "\n".join(captured.output)
        self.assertIn("errcode=310000", joined_logs)
        self.assertNotIn("SUPERSECRET123", joined_logs)
        self.assertNotIn("SIGSECRET456", joined_logs)

        attempts = sender.test_custom_webhooks("hello")
        self.assertEqual(len(attempts), 1)
        self.assertFalse(attempts[0]["success"])
        self.assertIn("errcode=310000", attempts[0]["message"])
        self.assertNotIn("SUPERSECRET123", attempts[0]["message"])
        self.assertNotIn("SIGSECRET456", attempts[0]["message"])

    @mock.patch("time.sleep", return_value=None)
    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_dingtalk_rate_limit_skips_chunked_fallback_and_marks_attempt_retryable(
        self, mock_post, _mock_sleep
    ):
        mock_post.return_value = _response(200, {"errcode": 410100, "errmsg": "rate limit exceeded"})
        cfg = _config(
            custom_webhook_urls=["https://oapi.dingtalk.com/robot/send?access_token=token"],
            custom_webhook_body_template='{"msgtype":"text","text":{"content":$content_json}}',
        )
        sender = CustomWebhookSender(cfg)

        self.assertFalse(sender.send_to_custom("A" * 40000))
        self.assertEqual(mock_post.call_count, 1)

        attempts = sender.test_custom_webhooks("hello")
        self.assertEqual(len(attempts), 1)
        self.assertFalse(attempts[0]["success"])
        self.assertEqual(attempts[0]["error_code"], "api_error")
        self.assertTrue(attempts[0]["retryable"])

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_dingtalk_error_redacts_json_quoted_secrets_in_logs_and_test_attempts(self, mock_post):
        mock_post.return_value = _response(
            200,
            {
                "errcode": 310000,
                "errmsg": 'invalid request: {"access_token": "JSONSECRET789", "sign": "JSONSIGN012"}',
            },
        )
        cfg = _config(
            custom_webhook_urls=["https://oapi.dingtalk.com/robot/send?access_token=topsecret"],
        )
        sender = CustomWebhookSender(cfg)

        with self.assertLogs("src.notification_sender.custom_webhook_sender", level="ERROR") as captured:
            self.assertFalse(sender.send_to_custom("hello"))

        joined_logs = "\n".join(captured.output)
        self.assertIn("errcode=310000", joined_logs)
        self.assertNotIn("JSONSECRET789", joined_logs)
        self.assertNotIn("JSONSIGN012", joined_logs)
        self.assertNotIn("[REDACTED]]", joined_logs)

        attempts = sender.test_custom_webhooks("hello")
        self.assertEqual(len(attempts), 1)
        self.assertFalse(attempts[0]["success"])
        self.assertNotIn("JSONSECRET789", attempts[0]["message"])
        self.assertNotIn("JSONSIGN012", attempts[0]["message"])
        self.assertNotIn("[REDACTED]]", attempts[0]["message"])

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_dingtalk_error_redacts_escaped_quotes_inside_json_and_escaped_json_secrets(self, mock_post):
        nested_json = json.dumps({"password": 'PW_INNER_901"ESC\\"TAIL_902', "access_token": 'TOK_MID_903"END\\904'})
        mock_post.return_value = _response(
            200,
            {
                "errcode": 310000,
                "errmsg": f"invalid request: {nested_json} raw={json.dumps(nested_json)}",
            },
        )
        cfg = _config(
            custom_webhook_urls=["https://oapi.dingtalk.com/robot/send?access_token=topsecret"],
        )
        sender = CustomWebhookSender(cfg)

        with self.assertLogs("src.notification_sender.custom_webhook_sender", level="ERROR") as captured:
            self.assertFalse(sender.send_to_custom("hello"))

        joined_logs = "\n".join(captured.output)
        for leaked in ("PW_INNER_901", "TAIL_902", "TOK_MID_903", "904"):
            self.assertNotIn(leaked, joined_logs)

        attempts = sender.test_custom_webhooks("hello")
        self.assertEqual(len(attempts), 1)
        for leaked in ("PW_INNER_901", "TAIL_902", "TOK_MID_903", "904"):
            self.assertNotIn(leaked, attempts[0]["message"])

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_dingtalk_error_redacts_url_adjacent_to_escaped_quote_json_and_truncated_body_fast(self, mock_post):
        """OR-COR-87984975 & OR-COR-5cf031ab: URL before `\"` does not split redaction and truncated bodies run in linear time."""
        import time as _time

        nested_json = json.dumps({"secret": 'https://proxy.example/cb?k=SECRET999"TAIL_999\\END_999', "ok": 1})
        mock_post.return_value = _response(
            200,
            {
                "errcode": 310000,
                "errmsg": f"proxy err: {nested_json} raw={json.dumps(nested_json)}",
            },
        )
        cfg = _config(
            custom_webhook_urls=["https://oapi.dingtalk.com/robot/send?access_token=topsecret"],
        )
        sender = CustomWebhookSender(cfg)

        with self.assertLogs("src.notification_sender.custom_webhook_sender", level="ERROR") as captured:
            self.assertFalse(sender.send_to_custom("hello"))

        joined_logs = "\n".join(captured.output)
        attempts = sender.test_custom_webhooks("hello")
        for surface in (joined_logs, attempts[0]["message"]):
            for leaked in ("SECRET999", "TAIL_999", "END_999"):
                self.assertNotIn(leaked, surface)

        # Truncated large escaped-JSON secret payload must complete in linear time without backtracking.
        truncated = r'{"secret":"' + ("a" * 50000)
        start = _time.monotonic()
        redacted = CustomWebhookSender._sanitize_error_text(truncated)
        elapsed = _time.monotonic() - start
        self.assertLess(elapsed, 0.2)
        self.assertNotIn("aaaa", redacted)
        self.assertNotIn("[REDACTED]]", redacted)

        # Backslash-flood input must also run in linear time without ReDoS backtracking.
        backslash_flood = "secret" + ("\\" * 50000) + "a"
        start = _time.monotonic()
        flood_redacted = CustomWebhookSender._sanitize_error_text(backslash_flood)
        elapsed = _time.monotonic() - start
        self.assertLess(elapsed, 0.2)
        self.assertTrue(flood_redacted.startswith("secret"))

    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_dingtalk_error_redacts_arbitrarily_nested_json_dumps_secrets(self, mock_post):
        """OR-COR-f3da1870: 3x and 4x json.dumps escaped secrets with quotes, trailing backslashes, and URLs."""
        base_payload = {
            "secret": 'TOPSECRET_765"TAIL_SECRET_876\\END_SECRET_987\\',
            "token": 'https://proxy.example/cb?k=URLSECRET_111"URLTAIL_222\\',
            "ok": 1,
        }
        depth_0 = json.dumps(base_payload)
        depth_1 = json.dumps(depth_0)
        depth_2 = json.dumps(depth_1)  # 3x json.dumps: \\\"secret\\\": \\\"...\\\"
        depth_3 = json.dumps(depth_2)  # 4x json.dumps: \\\\\\\"secret\\\\\\\": \\\\\\\"...\\\\\\\"

        for label, encoded in (("3x", depth_2), ("4x", depth_3)):
            with self.subTest(depth=label):
                redacted = CustomWebhookSender._sanitize_error_text(encoded, max_len=2000)
                for leaked in ("TOPSECRET_765", "TAIL_SECRET_876", "END_SECRET_987", "URLSECRET_111", "URLTAIL_222"):
                    self.assertNotIn(leaked, redacted)
                self.assertIn("[REDACTED]", redacted)
                self.assertNotIn("[REDACTED]]", redacted)
                self.assertIn("ok", redacted)

        # Verify end-to-end DingTalk error logging and test attempt output on 3x json.dumps payload.
        nested_3x = json.dumps(
            json.dumps(
                json.dumps({"secret": 'TOPSECRET_765"TAIL_SECRET_876\\END_SECRET_987', "ok": 1})
            )
        )
        mock_post.return_value = _response(200, {"errcode": 310000, "errmsg": f"nested={nested_3x}"})
        cfg = _config(
            custom_webhook_urls=["https://oapi.dingtalk.com/robot/send?access_token=topsecret"],
        )
        sender = CustomWebhookSender(cfg)

        with self.assertLogs("src.notification_sender.custom_webhook_sender", level="ERROR") as captured:
            self.assertFalse(sender.send_to_custom("hello"))

        joined_logs = "\n".join(captured.output)
        attempts = sender.test_custom_webhooks("hello")
        for surface in (joined_logs, attempts[0]["message"]):
            for leaked in ("TOPSECRET_765", "TAIL_SECRET_876", "END_SECRET_987", "topsecret"):
                self.assertNotIn(leaked, surface)
            self.assertNotIn("[REDACTED]]", surface)

    @mock.patch("time.sleep", return_value=None)
    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_dingtalk_system_busy_errcode_minus_one_is_retryable_but_not_rate_limited(
        self, mock_post, mock_sleep
    ):
        mock_post.side_effect = [
            _response(200, {"errcode": 400002, "errmsg": "msg too long"}),
            _response(200, {"errcode": -1, "errmsg": "system busy"}),
            _response(200, {"errcode": 0, "errmsg": "ok"}),
            _response(200, {"errcode": 0, "errmsg": "ok"}),
            _response(200, {"errcode": 0, "errmsg": "ok"}),
        ]
        cfg = _config(
            custom_webhook_urls=["https://oapi.dingtalk.com/robot/send?access_token=token"],
            custom_webhook_body_template='{"msgtype":"text","text":{"content":$content_json}}',
        )
        sender = CustomWebhookSender(cfg)

        # Chunk 1 fails with errcode=-1 ("system busy"), but remaining 3 chunks still continue cleanly.
        self.assertFalse(sender.send_to_custom("A" * 60000))
        self.assertEqual(mock_post.call_count, 5)
        self.assertEqual(mock_sleep.call_count, 3)

        mock_post.side_effect = None
        mock_post.return_value = _response(200, {"errcode": -1, "errmsg": "system busy"})
        attempts = sender.test_custom_webhooks("hello")
        self.assertEqual(len(attempts), 1)
        self.assertFalse(attempts[0]["success"])
        self.assertEqual(attempts[0]["error_code"], "api_error")
        self.assertTrue(attempts[0]["retryable"])

    @mock.patch("time.sleep", return_value=None)
    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_dingtalk_relay_url_preserves_markdown_format_and_chunking_without_template(
        self, mock_post, _mock_sleep
    ):
        mock_post.return_value = _response(200, {"queued": True})
        cfg = _config(
            custom_webhook_urls=["https://relay.example.test/dingtalk"],
        )
        sender = CustomWebhookSender(cfg)

        long_report = ("line\n" * 4500).strip()
        self.assertTrue(sender.send_to_custom(long_report))
        self.assertGreater(mock_post.call_count, 1)
        for call in mock_post.call_args_list:
            payload = json.loads(call.kwargs["data"].decode("utf-8"))
            self.assertEqual(payload["msgtype"], "markdown")
            self.assertIn("text", payload["markdown"])

        mock_post.reset_mock()
        attempts = sender.test_custom_webhooks("short relay notice")
        self.assertEqual(len(attempts), 1)
        self.assertTrue(attempts[0]["success"])
        test_payload = json.loads(mock_post.call_args.kwargs["data"].decode("utf-8"))
        self.assertEqual(test_payload["msgtype"], "markdown")

        mock_post.reset_mock()
        self.assertTrue(sender._send_custom_webhook_image(b"png-bytes", fallback_content="fallback notice"))
        image_fallback_payload = json.loads(mock_post.call_args.kwargs["data"].decode("utf-8"))
        self.assertEqual(image_fallback_payload["msgtype"], "markdown")

    @mock.patch("time.sleep", return_value=None)
    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_dingtalk_chunked_fallback_aborts_immediately_on_chunk_rate_limit(
        self, mock_post, mock_sleep
    ):
        mock_post.side_effect = [
            _response(200, {"errcode": 400002, "errmsg": "msg too long"}),
            _response(200, {"errcode": 410100, "errmsg": "rate limit exceeded"}),
            _response(200, {"errcode": 0, "errmsg": "ok"}),
            _response(200, {"errcode": 0, "errmsg": "ok"}),
        ]
        cfg = _config(
            custom_webhook_urls=["https://oapi.dingtalk.com/robot/send?access_token=token"],
            custom_webhook_body_template='{"msgtype":"text","text":{"content":$content_json}}',
        )
        sender = CustomWebhookSender(cfg)

        self.assertFalse(sender.send_to_custom("A" * 60000))
        # 1 templated attempt + 1 chunk that hit 410100 rate limit; remaining chunks aborted cleanly.
        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_not_called()

    @mock.patch("time.sleep", return_value=None)
    @mock.patch("src.notification_sender.custom_webhook_sender.requests.post")
    def test_dingtalk_chunked_fallback_splits_json_escaped_content_losslessly(
        self, mock_post, _mock_sleep
    ):
        import re as _re

        call_index = 0

        def _side_effect(*_args, **_kwargs):
            nonlocal call_index
            call_index += 1
            if call_index == 1:
                return _response(200, {"errcode": 400002, "errmsg": "msg too long"})
            return _response(200, {"errcode": 0, "errmsg": "ok"})

        mock_post.side_effect = _side_effect
        content = '"' * 18500
        cfg = _config(
            custom_webhook_urls=["https://oapi.dingtalk.com/robot/send?access_token=token"],
            custom_webhook_body_template='{"msgtype":"text","text":{"content":$content_json}}',
        )
        sender = CustomWebhookSender(cfg)

        self.assertTrue(sender.send_to_custom(content))
        self.assertGreater(mock_post.call_count, 1)

        reconstructed = []
        for call in mock_post.call_args_list[1:]:
            raw_body = call.kwargs["data"]
            self.assertLessEqual(len(raw_body), 20000)
            payload = json.loads(raw_body.decode("utf-8"))
            text = _re.sub(r"\n\n📄 \*\(\d+/\d+\)\*$", "", payload["markdown"]["text"])
            reconstructed.append(text)

        self.assertEqual("".join(reconstructed), content)


class TestPushoverSender(unittest.TestCase):
    """Unit tests for PushoverSender."""

    def test_send_returns_false_when_not_configured(self):
        cfg = _config()
        sender = PushoverSender(cfg)
        result = sender.send_to_pushover("hello")
        self.assertFalse(result)

    @mock.patch("src.notification_sender.pushover_sender.requests.post")
    def test_send_success_returns_true(self, mock_post):
        mock_post.return_value = _response(200, {"status": 1})
        cfg = _config(pushover_user_key="U", pushover_api_token="T")
        sender = PushoverSender(cfg)
        result = sender.send_to_pushover("hello")
        self.assertTrue(result)
        call_data = mock_post.call_args[1]["data"]
        self.assertEqual(call_data["user"], "U")
        self.assertEqual(call_data["token"], "T")

    @mock.patch("src.notification_sender.pushover_sender.requests.post")
    def test_send_strips_hidden_market_region_metadata_from_plain_text(self, mock_post):
        mock_post.return_value = _response(200, {"status": 1})
        cfg = _config(pushover_user_key="U", pushover_api_token="T")
        sender = PushoverSender(cfg)

        result = sender.send_to_pushover("[dsa-market-region]: # (us)\n\n# 🎯 Market Review\n\nBody")

        self.assertTrue(result)
        call_data = mock_post.call_args[1]["data"]
        self.assertNotIn("[dsa-market-region]", call_data["message"])
        self.assertIn("🎯 Market Review", call_data["message"])
        self.assertIn("Body", call_data["message"])

    @mock.patch("time.sleep")
    @mock.patch("src.notification_sender.pushover_sender.requests.post")
    def test_send_chunked_uses_test_timeout(self, mock_post, _mock_sleep):
        mock_post.return_value = _response(200, {"status": 1})
        cfg = _config(pushover_user_key="U", pushover_api_token="T")
        sender = PushoverSender(cfg)

        result = sender.send_to_pushover("\n\n".join(["A" * 800, "B" * 800, "C" * 800]), timeout_seconds=9)

        self.assertTrue(result)
        self.assertGreaterEqual(mock_post.call_count, 2)
        self.assertTrue(all(call.kwargs["timeout"] == 9 for call in mock_post.call_args_list))


class TestPushplusSender(unittest.TestCase):
    """Unit tests for PushplusSender."""

    def test_send_returns_false_when_no_token(self):
        cfg = _config()
        sender = PushplusSender(cfg)
        result = sender.send_to_pushplus("hello")
        self.assertFalse(result)

    @mock.patch("src.notification_sender.pushplus_sender.requests.post")
    def test_send_success_returns_true(self, mock_post):
        mock_post.return_value = _response(200, {"code": 200})
        cfg = _config(pushplus_token="TOKEN")
        sender = PushplusSender(cfg)
        result = sender.send_to_pushplus("hello")
        self.assertTrue(result)
        mock_post.assert_called_once()
        self.assertEqual(mock_post.call_args.args[0], "https://www.pushplus.plus/send")

    @mock.patch("src.notification_sender.pushplus_sender.requests.post")
    def test_send_strips_hidden_market_region_metadata_from_content(self, mock_post):
        mock_post.return_value = _response(200, {"code": 200})
        cfg = _config(pushplus_token="TOKEN")
        sender = PushplusSender(cfg)

        result = sender.send_to_pushplus("[dsa-market-region]: # (cn)\n\n# 🎯 Market Review\n\nBody")

        self.assertTrue(result)
        self.assertEqual(mock_post.call_args.args[0], "https://www.pushplus.plus/send")
        self.assertEqual(
            mock_post.call_args.kwargs["json"]["content"],
            "# 🎯 Market Review\n\nBody",
        )

    @mock.patch("src.notification_sender.pushplus_sender.time.sleep")
    @mock.patch("src.notification_sender.pushplus_sender.requests.post")
    def test_send_long_message_chunks_pushplus_requests(self, mock_post, _mock_sleep):
        mock_post.return_value = _response(200, {"code": 200})
        cfg = _config(pushplus_token="TOKEN")
        sender = PushplusSender(cfg)

        result = sender.send_to_pushplus("A" * 25000)

        self.assertTrue(result)
        self.assertGreaterEqual(mock_post.call_count, 2)
        self.assertTrue(
            all(call.args[0] == "https://www.pushplus.plus/send" for call in mock_post.call_args_list)
        )

    @mock.patch("src.notification_sender.pushplus_sender.time.sleep", return_value=None)
    @mock.patch("src.notification_sender.pushplus_sender.requests.post")
    def test_send_chunked_forwards_timeout_seconds(self, mock_post, _mock_sleep):
        mock_post.return_value = _response(200, {"code": 200})
        cfg = _config(pushplus_token="TOKEN")
        sender = PushplusSender(cfg)

        result = sender.send_to_pushplus("A" * 25000, timeout_seconds=7)

        self.assertTrue(result)
        self.assertGreaterEqual(mock_post.call_count, 2)
        self.assertTrue(
            all(
                call.args[0] == "https://www.pushplus.plus/send" and call.kwargs["timeout"] == 7
                for call in mock_post.call_args_list
            )
        )

    @mock.patch("src.notification_sender.pushplus_sender.render_email_card_html", return_value="<div>card</div>")
    @mock.patch("src.notification_sender.pushplus_sender.requests.post")
    def test_send_viewmodel_html_uses_https_without_http_fallback(self, mock_post, _mock_render):
        mock_post.return_value = _response(200, {"code": 200})
        cfg = _config(pushplus_token="TOKEN")
        sender = PushplusSender(cfg)

        self.assertTrue(sender.send_to_pushplus("fallback md", viewmodel=object()))
        mock_post.assert_called_once()
        self.assertEqual(mock_post.call_args.args[0], "https://www.pushplus.plus/send")
        self.assertEqual(mock_post.call_args.kwargs["json"]["template"], "html")

        mock_post.reset_mock()
        mock_post.side_effect = requests.exceptions.SSLError("TLS handshake failed")
        self.assertFalse(sender.send_to_pushplus("hello"))
        mock_post.assert_called_once()
        self.assertEqual(mock_post.call_args.args[0], "https://www.pushplus.plus/send")

    @mock.patch("src.notification_sender.pushplus_sender.requests.post")
    def test_send_skips_empty_or_metadata_only_content(self, mock_post):
        cfg = _config(pushplus_token="TOKEN")
        sender = PushplusSender(cfg)

        result = sender.send_to_pushplus("[dsa-market-region]: # (cn)\n   ")

        self.assertFalse(result)
        mock_post.assert_not_called()

    @mock.patch("src.notification_sender.pushplus_sender.time.sleep", return_value=None)
    @mock.patch("src.notification_sender.pushplus_sender.requests.post")
    def test_send_chunked_continues_after_chunk_exception_and_handles_invalid_json(
        self, mock_post, _mock_sleep
    ):
        cfg = _config(pushplus_token="TOKEN")
        sender = PushplusSender(cfg)

        mock_post.side_effect = [
            requests.exceptions.Timeout("chunk 1 timed out"),
            _response(200, {"code": 200}),
        ]
        result = sender.send_to_pushplus("A" * 25000)

        self.assertFalse(result)
        self.assertGreaterEqual(mock_post.call_count, 2)

        bad_json_resp = _response(200)
        bad_json_resp.json.side_effect = ValueError("not json")
        mock_post.side_effect = None
        mock_post.return_value = bad_json_resp

        self.assertFalse(sender.send_to_pushplus("hello"))

    @mock.patch("src.notification_sender.pushplus_sender.requests.post")
    def test_normalizes_invalid_or_none_pushplus_max_bytes(self, mock_post):
        mock_post.return_value = _response(200, {"code": 200})

        for invalid_value in (None, "bad", 500, True):
            with self.subTest(invalid_value=invalid_value):
                cfg = _config(pushplus_token="TOKEN")
                cfg.pushplus_max_bytes = invalid_value
                sender = PushplusSender(cfg)
                self.assertGreaterEqual(sender._pushplus_max_bytes, 2500)
                self.assertTrue(sender.send_to_pushplus("hello"))


class TestServerchan3Sender(unittest.TestCase):
    """Unit tests for Serverchan3Sender."""

    def test_send_returns_false_when_no_sendkey(self):
        cfg = _config()
        sender = Serverchan3Sender(cfg)
        result = sender.send_to_serverchan3("hello")
        self.assertFalse(result)

    @mock.patch("src.notification_sender.serverchan3_sender.requests.post")
    def test_send_returns_false_when_sendkey_is_whitespace(self, mock_post):
        cfg = _config(serverchan3_sendkey="   \t\n ")
        sender = Serverchan3Sender(cfg)
        result = sender.send_to_serverchan3("hello")
        self.assertFalse(result)
        mock_post.assert_not_called()

    @mock.patch("src.notification_sender.serverchan3_sender.requests.post")
    def test_send_success_returns_true(self, mock_post):
        mock_post.return_value = _response(200, {"code": 0})
        cfg = _config(serverchan3_sendkey="SCT12345TAbCdEf")
        sender = Serverchan3Sender(cfg)
        result = sender.send_to_serverchan3("hello", title="Daily Report", timeout_seconds=15)
        self.assertTrue(result)
        mock_post.assert_called_once_with(
            "https://sctapi.ftqq.com/SCT12345TAbCdEf.send",
            json={"title": "Daily Report", "desp": "hello", "options": {}, "short": "hello"},
            headers={"Content-Type": "application/json;charset=utf-8"},
            timeout=15,
        )

    @mock.patch("src.notification_sender.serverchan3_sender.requests.post")
    def test_send_routes_serverchan_max_and_preserves_case_with_trimming(self, mock_post):
        mock_post.return_value = _response(200, {"code": 0, "message": "ok", "data": {}})
        key = "scx-12345-AbCdEfGhIjKlMnOpQrStUvWx"
        cfg = _config(serverchan3_sendkey=f"  {key}  ")
        sender = Serverchan3Sender(cfg)

        result = sender.send_to_serverchan3("market summary", title="Max Title")

        self.assertTrue(result)
        mock_post.assert_called_once_with(
            f"https://12345.max.ft07.com/{key}.send",
            json={"title": "Max Title", "desp": "market summary", "options": {}, "short": "market summary"},
            headers={"Content-Type": "application/json;charset=utf-8"},
            timeout=10,
        )

    @mock.patch("src.notification_sender.serverchan3_sender.requests.post")
    def test_send_max_success_redacts_readkey_and_sendkey_in_info_logs(self, mock_post):
        readkey = "SCTSECRETREADKEY987654"
        key = "scx-12345-AbCdEfGhIjKlMnOpQrStUvWx"
        mock_post.return_value = _response(
            200,
            {
                "code": 0,
                "message": f"ok via https://12345.max.ft07.com/{key}.send",
                "data": {
                    "pushid": "10086",
                    "readkey": readkey,
                    "errno": 0,
                },
            },
        )
        cfg = _config(serverchan3_sendkey=key)
        sender = Serverchan3Sender(cfg)

        with self.assertLogs("src.notification_sender.serverchan3_sender", level="INFO") as logs:
            result = sender.send_to_serverchan3("market summary", title="Max Title")

        self.assertTrue(result)
        joined_logs = "\n".join(logs.output)
        self.assertNotIn(readkey, joined_logs)
        self.assertNotIn(key, joined_logs)
        self.assertIn("10086", joined_logs)
        self.assertIn("[REDACTED]", joined_logs)

    @mock.patch("src.notification_sender.serverchan3_sender.requests.post")
    def test_send_routes_serverchan3_sctp(self, mock_post):
        mock_post.return_value = _response(200, {"code": 0})
        key = "sctp12345tAbCdEf"
        cfg = _config(serverchan3_sendkey=f" {key}\n")
        sender = Serverchan3Sender(cfg)

        result = sender.send_to_serverchan3("sc3 body", title="SC3 Title")

        self.assertTrue(result)
        mock_post.assert_called_once_with(
            f"https://12345.push.ft07.com/send/{key}.send",
            json={"title": "SC3 Title", "desp": "sc3 body", "options": {}, "short": "sc3 body"},
            headers={"Content-Type": "application/json;charset=utf-8"},
            timeout=10,
        )

    def test_whitespace_serverchan_sendkey_treated_as_unconfigured_across_layers(self):
        from bot.commands.status import StatusCommand
        from src.config import Config
        from src.notification import NotificationChannel, NotificationService

        cfg = _config(serverchan3_sendkey="   \t\n ")
        channels = NotificationService.detect_configured_channels(cfg)
        self.assertNotIn(NotificationChannel.SERVERCHAN3, channels)

        real_cfg = Config(serverchan3_sendkey="   \t\n ")
        issues = real_cfg.validate_structured()
        self.assertTrue(
            any("未配置通知渠道" in issue.message for issue in issues),
            f"Expected missing notification warning, got: {[i.message for i in issues]}",
        )

        status_cmd = StatusCommand()
        status = status_cmd._collect_status(real_cfg)
        self.assertFalse(status["notify_push"])

    @mock.patch("src.notification_sender.serverchan3_sender.requests.post")
    def test_send_max_api_error_returns_false_and_redacts_secrets(self, mock_post):
        readkey = "SCTSECRETREADKEYERR999"
        key = "scx-12345-AbCdEfGhIjKlMnOpQrStUvWx"
        mock_post.return_value = _response(
            200,
            {
                "code": 40001,
                "message": f"failed for https://12345.max.ft07.com/{key}.send",
                "data": {"readkey": readkey},
            },
        )
        cfg = _config(serverchan3_sendkey=key)
        sender = Serverchan3Sender(cfg)

        with self.assertLogs("src.notification_sender.serverchan3_sender", level="ERROR") as logs:
            result = sender.send_to_serverchan3("market summary", title="Max Title")

        self.assertFalse(result)
        joined_logs = "\n".join(logs.output)
        self.assertNotIn(readkey, joined_logs)
        self.assertNotIn(key, joined_logs)
        self.assertIn("[REDACTED]", joined_logs)

    @mock.patch("src.notification_sender.serverchan3_sender.requests.post")
    def test_send_rejects_invalid_scx_keys_without_fallback_or_secret_leak(self, mock_post):
        from src.notification_sender.serverchan3_sender import build_serverchan_url

        invalid_keys = [
            "scx-0-abc",
            "scx-abc-def",
            "scx-1-",
            "scx-1",
            "scx-123456789012345678901-abc",
        ]
        for bad_key in invalid_keys:
            with self.subTest(bad_key=bad_key):
                with self.assertRaises(ValueError) as ctx:
                    build_serverchan_url(bad_key)
                self.assertNotIn(bad_key, str(ctx.exception))

                cfg = _config(serverchan3_sendkey=bad_key)
                sender = Serverchan3Sender(cfg)
                with self.assertLogs("src.notification_sender.serverchan3_sender", level="ERROR") as logs:
                    result = sender.send_to_serverchan3("hello")
                self.assertFalse(result)
                mock_post.assert_not_called()
                joined_logs = "\n".join(logs.output)
                self.assertNotIn(bad_key, joined_logs)
                self.assertNotIn("sctapi.ftqq.com", joined_logs)

    @mock.patch("src.notification_sender.serverchan3_sender.requests.post")
    def test_send_rejects_invalid_sctp_key_without_fallback_or_secret_leak(self, mock_post):
        bad_key = "sctpInvalidKeyNoUid"
        cfg = _config(serverchan3_sendkey=bad_key)
        sender = Serverchan3Sender(cfg)

        with self.assertLogs("src.notification_sender.serverchan3_sender", level="ERROR") as logs:
            result = sender.send_to_serverchan3("hello")

        self.assertFalse(result)
        mock_post.assert_not_called()
        joined_logs = "\n".join(logs.output)
        self.assertNotIn(bad_key, joined_logs)
        self.assertNotIn("sctapi.ftqq.com", joined_logs)

    @mock.patch("src.notification_sender.serverchan3_sender.requests.post")
    def test_send_redacts_sendkey_and_url_on_request_exception(self, mock_post):
        key = "scx-12345-AbCdEfGhIjKlMnOpQrStUvWx"
        url = f"https://12345.max.ft07.com/{key}.send"
        mock_post.side_effect = RuntimeError(f"Connection failed to {url} path /{key}.send")
        cfg = _config(serverchan3_sendkey=key)
        sender = Serverchan3Sender(cfg)

        with self.assertLogs("src.notification_sender.serverchan3_sender", level="ERROR") as logs:
            result = sender.send_to_serverchan3("hello")

        self.assertFalse(result)
        joined_logs = "\n".join(logs.output)
        self.assertNotIn(key, joined_logs)
        self.assertNotIn("12345.max.ft07.com", joined_logs)

    def test_build_serverchan_url_case_sensitivity_and_uid_bounds(self):
        from src.notification_sender.serverchan3_sender import build_serverchan_url

        max_20 = "scx-12345678901234567890-TokenCase"
        self.assertEqual(
            build_serverchan_url(max_20),
            f"https://12345678901234567890.max.ft07.com/{max_20}.send",
        )
        # Prefix check is strictly case-sensitive: uppercase SCX- is not routed to max.ft07.com
        upper_key = "SCX-12345-AbCd"
        self.assertEqual(
            build_serverchan_url(upper_key),
            f"https://sctapi.ftqq.com/{upper_key}.send",
        )

    @mock.patch("src.notification_sender.serverchan3_sender.requests.post")
    def test_send_redacts_sendkey_on_non_200_response_body(self, mock_post):
        key = "scx-12345-AbCdEfGhIjKlMnOpQrStUvWx"
        resp = mock.MagicMock()
        resp.status_code = 403
        resp.text = f"forbidden for https://12345.max.ft07.com/{key}.send"
        mock_post.return_value = resp
        cfg = _config(serverchan3_sendkey=key)
        sender = Serverchan3Sender(cfg)

        with self.assertLogs("src.notification_sender.serverchan3_sender", level="ERROR") as logs:
            result = sender.send_to_serverchan3("hello")

        self.assertFalse(result)
        joined_logs = "\n".join(logs.output)
        self.assertNotIn(key, joined_logs)
        self.assertNotIn("12345.max.ft07.com", joined_logs)

    @mock.patch("src.notification_sender.serverchan3_sender.requests.post")
    def test_send_strips_hidden_market_region_metadata_from_desp(self, mock_post):
        mock_post.return_value = _response(200, {"code": 0})
        cfg = _config(serverchan3_sendkey="SCT123")
        sender = Serverchan3Sender(cfg)

        result = sender.send_to_serverchan3("[dsa-market-region]: # (us)\n\n# 🎯 Market Review\n\nBody")

        self.assertTrue(result)
        self.assertEqual(
            mock_post.call_args.kwargs["json"]["desp"],
            "# 🎯 Market Review\n\nBody",
        )


class TestSlackSender(unittest.TestCase):
    """Unit tests for SlackSender."""

    def test_send_returns_false_when_not_configured(self):
        cfg = _config()
        sender = SlackSender(cfg)
        result = sender.send_to_slack("hello")
        self.assertFalse(result)

    def test_is_slack_configured_webhook_only(self):
        cfg = _config(slack_webhook_url="https://hooks.slack.com/services/T/B/xxx")
        sender = SlackSender(cfg)
        self.assertTrue(sender._is_slack_configured())

    def test_is_slack_configured_bot_only(self):
        cfg = _config(slack_bot_token="xoxb-test", slack_channel_id="C123")
        sender = SlackSender(cfg)
        self.assertTrue(sender._is_slack_configured())

    def test_is_slack_configured_neither(self):
        cfg = _config()
        sender = SlackSender(cfg)
        self.assertFalse(sender._is_slack_configured())

    @mock.patch("src.notification_sender.slack_sender.requests.post")
    def test_send_webhook_success(self, mock_post):
        resp = mock.MagicMock()
        resp.status_code = 200
        resp.text = "ok"
        mock_post.return_value = resp
        cfg = _config(slack_webhook_url="https://hooks.slack.com/services/T/B/xxx")
        sender = SlackSender(cfg)
        result = sender.send_to_slack("hello")
        self.assertTrue(result)
        mock_post.assert_called_once()

    @mock.patch("src.notification_sender.slack_sender.requests.post")
    def test_send_webhook_http_error_returns_false(self, mock_post):
        resp = mock.MagicMock()
        resp.status_code = 400
        resp.text = "invalid_payload"
        mock_post.return_value = resp
        cfg = _config(slack_webhook_url="https://hooks.slack.com/services/T/B/xxx")
        sender = SlackSender(cfg)
        result = sender.send_to_slack("hello")
        self.assertFalse(result)

    @mock.patch("src.notification_sender.slack_sender.requests.post")
    def test_send_bot_success(self, mock_post):
        mock_post.return_value = _response(200, {"ok": True})
        cfg = _config(slack_bot_token="xoxb-test", slack_channel_id="C123")
        sender = SlackSender(cfg)
        result = sender.send_to_slack("hello")
        self.assertTrue(result)
        self.assertIn("chat.postMessage", mock_post.call_args[0][0])

    @mock.patch("src.notification_sender.slack_sender.requests.post")
    def test_send_bot_error_returns_false(self, mock_post):
        mock_post.return_value = _response(200, {"ok": False, "error": "channel_not_found"})
        cfg = _config(slack_bot_token="xoxb-test", slack_channel_id="C123")
        sender = SlackSender(cfg)
        result = sender.send_to_slack("hello")
        self.assertFalse(result)

    def test_build_blocks_splits_long_content(self):
        cfg = _config(slack_webhook_url="https://hooks.slack.com/services/T/B/xxx")
        sender = SlackSender(cfg)
        content = "A" * 6500  # > 3000 * 2, should produce 3 blocks
        blocks = sender._build_blocks(content)
        self.assertEqual(len(blocks), 3)
        self.assertEqual(blocks[0]["type"], "section")
        self.assertEqual(blocks[0]["text"]["type"], "mrkdwn")

    @mock.patch("src.notification_sender.slack_sender.requests.post")
    def test_send_preserves_legacy_text_payload(self, mock_post):
        resp = mock.MagicMock()
        resp.status_code = 200
        resp.text = "ok"
        mock_post.return_value = resp
        cfg = _config(slack_webhook_url="https://hooks.slack.com/services/T/B/xxx")
        sender = SlackSender(cfg)

        result = sender.send_to_slack("## 日报\n\n[详情](https://example.com/report)")

        self.assertTrue(result)
        payload = json.loads(mock_post.call_args.kwargs["data"].decode("utf-8"))
        self.assertIn("## 日报", payload["text"])
        self.assertIn("[详情](https://example.com/report)", payload["text"])
        block_text = payload["blocks"][0]["text"]["text"]
        self.assertIn("*日报*", block_text)
        self.assertIn("<https://example.com/report|详情>", block_text)
        self.assertNotIn("## 日报", block_text)

    @mock.patch("src.notification_sender.slack_sender.requests.post")
    def test_send_slack_blocks_convert_markdown_tables(self, mock_post):
        resp = mock.MagicMock()
        resp.status_code = 200
        resp.text = "ok"
        mock_post.return_value = resp
        cfg = _config(slack_webhook_url="https://hooks.slack.com/services/T/B/xxx")
        sender = SlackSender(cfg)
        md = "## 日报\n\n| 股票 | 信号 |\n| --- | --- |\n| 600519 | 强势 |"

        result = sender.send_to_slack(md)

        self.assertTrue(result)
        payload = json.loads(mock_post.call_args.kwargs["data"].decode("utf-8"))
        block_text = payload["blocks"][0]["text"]["text"]
        self.assertIn("*日报*", block_text)
        self.assertIn("• 600519：强势", block_text)
        self.assertNotIn("| --- |", block_text)

    def test_build_blocks_filters_whitespace_only_segments(self):
        cfg = _config(slack_webhook_url="https://hooks.slack.com/services/T/B/xxx")
        sender = SlackSender(cfg)
        content = ("A" * 2995) + "\n" + (" " * 20) + "\n" + ("B" * 20)
        blocks = sender._build_blocks(content, already_formatted=True)
        self.assertTrue(all(b["text"]["text"].strip() for b in blocks))

    @mock.patch("src.notification_sender.slack_sender.requests.post")
    def test_send_slack_formats_full_document_before_chunking_and_caps_50_blocks(self, mock_post):
        resp = mock.MagicMock()
        resp.status_code = 200
        resp.text = "ok"
        mock_post.return_value = resp
        cfg = _config(slack_webhook_url="https://hooks.slack.com/services/T/B/xxx")
        sender = SlackSender(cfg)
        # > 39KB markdown containing a table spanning the 39KB boundary.
        padding = "X" * 38950
        table = "\n\n| 股票 | 信号 |\n| --- | --- |\n" + "\n".join(f"| S{i:04d} | 买入 |" for i in range(40))
        result = sender.send_to_slack(padding + table)

        self.assertTrue(result)
        self.assertGreaterEqual(mock_post.call_count, 2)
        all_block_texts = []
        for call in mock_post.call_args_list:
            payload = json.loads(call.kwargs["data"].decode("utf-8"))
            self.assertLessEqual(len(payload["blocks"]), 50)
            for blk in payload["blocks"]:
                self.assertTrue(blk["text"]["text"].strip())
                all_block_texts.append(blk["text"]["text"])
        combined = "\n".join(all_block_texts)
        self.assertIn("• S0000：买入", combined)
        self.assertIn("• S0039：买入", combined)
        self.assertNotIn("| --- |", combined)

    @mock.patch("src.notification_sender.slack_sender.requests.post")
    def test_send_strips_hidden_market_region_metadata_from_text_payload(self, mock_post):
        resp = mock.MagicMock()
        resp.status_code = 200
        resp.text = "ok"
        mock_post.return_value = resp
        cfg = _config(slack_webhook_url="https://hooks.slack.com/services/T/B/xxx")
        sender = SlackSender(cfg)

        result = sender.send_to_slack("[dsa-market-region]: # (us)\n\n# 🎯 Market Review\n\nBody")

        self.assertTrue(result)
        payload = json.loads(mock_post.call_args.kwargs["data"].decode("utf-8"))
        self.assertNotIn("[dsa-market-region]", payload["text"])
        self.assertIn("# 🎯 Market Review", payload["text"])
        self.assertIn("Body", payload["text"])

    @mock.patch("src.notification_sender.slack_sender.requests.post")
    def test_send_preserves_standard_markdown_reference_definitions(self, mock_post):
        resp = mock.MagicMock()
        resp.status_code = 200
        resp.text = "ok"
        mock_post.return_value = resp
        cfg = _config(slack_webhook_url="https://hooks.slack.com/services/T/B/xxx")
        sender = SlackSender(cfg)

        content = "[详情][ref]\n\n[ref]: https://example.com/report"
        result = sender.send_to_slack(content)

        self.assertTrue(result)
        payload = json.loads(mock_post.call_args.kwargs["data"].decode("utf-8"))
        self.assertIn("[详情][ref]", payload["text"])
        self.assertIn("[ref]: https://example.com/report", payload["text"])

    @mock.patch("src.notification_sender.slack_sender.requests.post")
    def test_send_text_prefers_bot_when_both_configured(self, mock_post):
        """When both webhook and bot are configured, text must go via bot
        so it lands in the same channel as images."""
        mock_post.return_value = _response(200, {"ok": True})
        cfg = _config(
            slack_webhook_url="https://hooks.slack.com/services/T/B/xxx",
            slack_bot_token="xoxb-test",
            slack_channel_id="C123",
        )
        sender = SlackSender(cfg)
        result = sender.send_to_slack("hello")
        self.assertTrue(result)
        self.assertIn("chat.postMessage", mock_post.call_args[0][0])

    @mock.patch("src.notification_sender.slack_sender.requests.post")
    def test_send_image_bot_success(self, mock_post):
        # Mock three sequential calls: getUploadURLExternal, PUT upload, completeUploadExternal
        mock_post.side_effect = [
            _response(200, {"ok": True, "upload_url": "https://files.slack.com/upload/v1/test", "file_id": "F123"}),
            _response(200, {}),
            _response(200, {"ok": True}),
        ]
        cfg = _config(slack_bot_token="xoxb-test", slack_channel_id="C123")
        sender = SlackSender(cfg)
        result = sender._send_slack_image(b"PNG_BYTES")
        self.assertTrue(result)
        self.assertEqual(mock_post.call_count, 3)
        self.assertIn("getUploadURLExternal", mock_post.call_args_list[0][0][0])
        # Step 2: upload must send raw bytes (not multipart) to match declared length
        upload_call_kwargs = mock_post.call_args_list[1][1]
        self.assertEqual(upload_call_kwargs.get("data"), b"PNG_BYTES")
        self.assertNotIn("files", upload_call_kwargs)
        self.assertIn("completeUploadExternal", mock_post.call_args_list[2][0][0])

    @mock.patch("src.notification_sender.slack_sender.requests.post")
    def test_send_image_fallback_to_text_when_no_bot(self, mock_post):
        resp = mock.MagicMock()
        resp.status_code = 200
        resp.text = "ok"
        mock_post.return_value = resp
        cfg = _config(slack_webhook_url="https://hooks.slack.com/services/T/B/xxx")
        sender = SlackSender(cfg)
        result = sender._send_slack_image(b"PNG_BYTES", fallback_content="fallback text")
        self.assertTrue(result)


class TestTelegramSender(unittest.TestCase):
    """Unit tests for TelegramSender."""

    @mock.patch("src.notification_sender.telegram_sender.requests.post")
    def test_many_source_links_reach_the_correct_destinations(self, mock_post):
        mock_post.return_value = _response(200, {"ok": True})
        sender = TelegramSender(_config(telegram_bot_token="BOT", telegram_chat_id="CHAT"))
        links = "\n".join(f"[Source {i}](https://example.org/{i})" for i in range(1, 13))
        for prefix, expected_payloads in (("", [links]), ("x" * 4096 + "\n---\n", ["x" * 4096, links])):
            with self.subTest(messages=len(expected_payloads)):
                mock_post.reset_mock()
                self.assertTrue(sender.send_to_telegram(prefix + links))
                payloads = [call.kwargs["json"]["text"] for call in mock_post.call_args_list]
                self.assertEqual(payloads, expected_payloads)

    @mock.patch("src.notification_sender.telegram_sender.time.sleep")
    @mock.patch("src.notification_sender.telegram_sender.requests.post")
    def test_send_respects_json_flood_control_delay(self, mock_post, mock_sleep):
        cfg = _config(telegram_bot_token="BOT", telegram_chat_id="CHAT")
        sender = TelegramSender(cfg)

        for delay, header in ((37, None), (37, "2"), (0, "2")):
            with self.subTest(delay=delay, header=header):
                limited = requests.Response()
                limited.status_code = 429
                limited._content = json.dumps({
                    "ok": False,
                    "error_code": 429,
                    "parameters": {"retry_after": delay},
                }).encode("utf-8")
                if header is not None:
                    limited.headers["Retry-After"] = header
                mock_post.reset_mock()
                mock_sleep.reset_mock()
                mock_post.side_effect = [limited, _response(200, {"ok": True})]

                self.assertTrue(sender.send_to_telegram("hello", timeout_seconds=3))

                mock_sleep.assert_called_once_with(delay)
                self.assertEqual(mock_post.call_count, 2)
                self.assertEqual(mock_post.call_args_list[0], mock_post.call_args_list[1])
                self.assertEqual(mock_post.call_args.kwargs["timeout"], 3)

    @mock.patch("src.notification_sender.telegram_sender.time.sleep")
    @mock.patch("src.notification_sender.telegram_sender.requests.post")
    def test_send_rate_limit_preserves_header_and_backoff_fallbacks(self, mock_post, mock_sleep):
        cfg = _config(telegram_bot_token="BOT", telegram_chat_id="CHAT")
        sender = TelegramSender(cfg)
        cases = (
            (b"{}", "7", 7),
            (b"proxy rate limit", "7", 7),
            (b'{"parameters": null}', "7", 7),
            (b'{"parameters": {"retry_after": "invalid"}}', "7", 7),
            (b"{}", None, 2),
            (b"proxy rate limit", "invalid", 2),
        )
        for body, header, delay in cases:
            with self.subTest(body=body, header=header):
                limited = requests.Response()
                limited.status_code = 429
                limited._content = body
                if header is not None:
                    limited.headers["Retry-After"] = header
                mock_post.reset_mock()
                mock_sleep.reset_mock()
                mock_post.side_effect = [limited, _response(200, {"ok": True})]

                self.assertTrue(sender.send_to_telegram("hello"))

                mock_sleep.assert_called_once_with(delay)
                self.assertEqual(mock_post.call_count, 2)

    @mock.patch("src.notification_sender.telegram_sender.time.sleep")
    @mock.patch("src.notification_sender.telegram_sender.requests.post")
    def test_send_rate_limit_stops_after_three_attempts(self, mock_post, mock_sleep):
        limited = requests.Response()
        limited.status_code = 429
        limited._content = b'{"ok": false, "parameters": {"retry_after": 37}}'
        mock_post.return_value = limited
        cfg = _config(telegram_bot_token="BOT", telegram_chat_id="CHAT")

        self.assertFalse(TelegramSender(cfg).send_to_telegram("hello"))

        self.assertEqual(mock_post.call_count, 3)
        self.assertEqual(mock_sleep.call_args_list, [mock.call(37), mock.call(37)])

    def test_send_returns_false_when_not_configured(self):
        cfg = _config()
        sender = TelegramSender(cfg)
        result = sender.send_to_telegram("hello")
        self.assertFalse(result)

    @mock.patch("src.notification_sender.telegram_sender.requests.post")
    def test_send_success_returns_true(self, mock_post):
        mock_post.return_value = _response(200, {"ok": True})
        cfg = _config(telegram_bot_token="BOT", telegram_chat_id="CHAT")
        sender = TelegramSender(cfg)
        result = sender.send_to_telegram("hello")
        self.assertTrue(result)
        self.assertIn("sendMessage", mock_post.call_args[0][0])

    @mock.patch("src.notification_sender.telegram_sender.requests.post")
    def test_send_retries_plain_text_when_markdown_http_400(self, mock_post):
        markdown_error = _response(400)
        markdown_error.text = (
            '{"ok":false,"error_code":400,"description":"Bad Request: can\'t parse entities"}'
        )
        plain_text_success = _response(200, {"ok": True})
        mock_post.side_effect = [markdown_error, plain_text_success]

        cfg = _config(telegram_bot_token="BOT", telegram_chat_id="CHAT")
        sender = TelegramSender(cfg)
        result = sender.send_to_telegram("*ST宝实")

        self.assertTrue(result)
        self.assertEqual(mock_post.call_count, 2)
        first_payload = mock_post.call_args_list[0][1]["json"]
        second_payload = mock_post.call_args_list[1][1]["json"]
        self.assertEqual(first_payload["parse_mode"], "Markdown")
        self.assertNotIn("parse_mode", second_payload)
        self.assertEqual(second_payload["text"], "*ST宝实")

    @mock.patch("src.notification_sender.telegram_sender.requests.post")
    def test_send_plain_text_fallback_keeps_original_text_after_legacy_markdown_error(self, mock_post):
        markdown_error = _response(400)
        markdown_error.text = (
            '{"ok":false,"error_code":400,"description":"Bad Request: can\'t parse entities"}'
        )
        plain_text_success = _response(200, {"ok": True})
        mock_post.side_effect = [markdown_error, plain_text_success]

        cfg = _config(telegram_bot_token="BOT", telegram_chat_id="CHAT")
        sender = TelegramSender(cfg)
        content = "关注 **AAPL** (未闭合)"
        result = sender.send_to_telegram(content)

        self.assertTrue(result)
        first_payload = mock_post.call_args_list[0][1]["json"]
        second_payload = mock_post.call_args_list[1][1]["json"]
        self.assertEqual(first_payload["text"], "关注 *AAPL* \\(未闭合\\)")
        self.assertEqual(second_payload["text"], content)

    @mock.patch("src.notification_sender.telegram_sender.requests.post")
    def test_send_uses_legacy_telegram_report_formatter(self, mock_post):
        mock_post.return_value = _response(200, {"ok": True})
        cfg = _config(telegram_bot_token="BOT", telegram_chat_id="CHAT")
        sender = TelegramSender(cfg)
        content = (
            "# 日报\n\n"
            "## 📊 分析结果摘要\n\n"
            "| 股票 | 信号 |\n"
            "| --- | --- |\n"
            "| 600519 | 强势 |\n\n"
            "[详情](https://example.com/report)"
        )

        result = sender.send_to_telegram(content)

        self.assertTrue(result)
        payload = mock_post.call_args.kwargs["json"]
        rendered = payload["text"]
        self.assertIn("日报", rendered)
        self.assertIn("📊 分析结果摘要", rendered)
        self.assertIn("• 600519：强势", rendered)
        self.assertNotIn("| --- |", rendered)
        self.assertIn("[详情](https://example.com/report)", rendered)
        self.assertNotIn("# 日报", rendered)

    @mock.patch("src.notification_sender.telegram_sender.requests.post")
    def test_send_strips_hidden_market_region_metadata_from_text_payload(self, mock_post):
        mock_post.return_value = _response(200, {"ok": True})
        cfg = _config(telegram_bot_token="BOT", telegram_chat_id="CHAT")
        sender = TelegramSender(cfg)

        result = sender.send_to_telegram("[dsa-market-region]: # (us)\n\n# 🎯 Market Review\n\nBody")

        self.assertTrue(result)
        payload = mock_post.call_args.kwargs["json"]
        self.assertNotIn("[dsa-market-region]", payload["text"])
        self.assertIn("🎯 Market Review", payload["text"])
        self.assertIn("Body", payload["text"])

    @mock.patch.object(TelegramSender, "_send_telegram_message", return_value=True)
    def test_send_telegram_chunked_splits_large_reason_without_delimiter(self, mock_send_telegram_message):
        cfg = _config(telegram_bot_token="BOT", telegram_chat_id="CHAT")
        sender = TelegramSender(cfg)
        long_reason = "原因过长需分段测试：" + ("A" * 5000)
        content = f"**AI 决策信号**\n- 理由: {long_reason}\n"

        result = sender._send_telegram_chunked(
            "http://api.telegram.org",
            "CHAT",
            sender._convert_to_telegram_markdown(content),
            max_length=4096,
            timeout_seconds=3,
        )

        self.assertTrue(result)
        self.assertGreaterEqual(len(mock_send_telegram_message.call_args_list), 2)
        for call in mock_send_telegram_message.call_args_list:
            sent_text = call.args[2]
            self.assertLessEqual(len(sent_text), 4096)

    @mock.patch.object(TelegramSender, "_send_telegram_message", return_value=True)
    def test_send_to_telegram_chunked_path_with_long_reason_without_delimiter(self, mock_send_telegram_message):
        cfg = _config(telegram_bot_token="BOT", telegram_chat_id="CHAT")
        sender = TelegramSender(cfg)
        long_reason = "原因过长需分段测试：" + ("B" * 5000)
        content = f"**AI 决策信号**\n- 理由: {long_reason}\n"

        result = sender.send_to_telegram(content)

        self.assertTrue(result)
        self.assertGreaterEqual(len(mock_send_telegram_message.call_args_list), 2)
        for call in mock_send_telegram_message.call_args_list:
            sent_text = call.args[2]
            self.assertLessEqual(len(sent_text), 4096)

    @mock.patch("src.notification_sender.telegram_sender.requests.post")
    def test_send_chunks_by_final_markdown_payload_length(self, mock_post):
        mock_post.return_value = _response(200, {"ok": True})
        cfg = _config(telegram_bot_token="BOT", telegram_chat_id="CHAT")
        sender = TelegramSender(cfg)
        content = "(" * 4090

        result = sender.send_to_telegram(content)

        self.assertTrue(result)
        self.assertGreaterEqual(mock_post.call_count, 2)
        payload_texts = [call.kwargs["json"]["text"] for call in mock_post.call_args_list]
        self.assertTrue(all(len(text) <= 4096 for text in payload_texts))
        self.assertEqual("".join(payload_texts), sender._convert_to_telegram_markdown(content))

    @mock.patch("src.notification_sender.telegram_sender.requests.post")
    def test_send_chunks_by_utf16_length_for_emoji_content(self, mock_post):
        mock_post.return_value = _response(200, {"ok": True})
        cfg = _config(telegram_bot_token="BOT", telegram_chat_id="CHAT")
        sender = TelegramSender(cfg)
        # 4000 code points, but 4200 UTF-16 units because each emoji takes two.
        content = ("📈" + "x" * 19) * 200

        result = sender.send_to_telegram(content)

        self.assertTrue(result)
        payload_texts = [call.kwargs["json"]["text"] for call in mock_post.call_args_list]
        self.assertGreaterEqual(len(payload_texts), 2)
        self.assertTrue(all(utf16_len(text) <= 4096 for text in payload_texts))
        self.assertEqual("".join(payload_texts), sender._convert_to_telegram_markdown(content))

    @mock.patch("src.notification_sender.telegram_sender.requests.post")
    def test_send_plain_text_fallback_handles_non_json_200(self, mock_post):
        markdown_error = _response(400)
        markdown_error.text = (
            '{"ok":false,"error_code":400,"description":"Bad Request: can\'t parse entities"}'
        )
        plain_text_non_json = _response(200)
        plain_text_non_json.text = "upstream proxy error"
        plain_text_non_json.json.side_effect = ValueError("invalid json")
        mock_post.side_effect = [markdown_error, plain_text_non_json]

        cfg = _config(telegram_bot_token="BOT", telegram_chat_id="CHAT")
        sender = TelegramSender(cfg)
        result = sender.send_to_telegram("*ST宝实")

        self.assertFalse(result)
        self.assertEqual(mock_post.call_count, 2)


class TestFeishuStructuredCard(unittest.TestCase):
    def _send_card(self, report, mode, web_url="", fallback_url=""):
        settings = {
            "webhook": {"feishu_webhook_url": "https://feishu.example/hook"},
            "app": {"feishu_app_id": "cli_app", "feishu_app_secret": "secret", "feishu_chat_id": "oc_chat"},
        }
        with mock.patch.dict("os.environ", {"FEISHU_CARD_WEB_URL": web_url, "DSA_WEB_URL": fallback_url}):
            sender = FeishuSender(_config(**settings[mode]))
        if mode == "webhook":
            with mock.patch("requests.post", return_value=_response(200, {"code": 0})) as post:
                self.assertTrue(sender.send_to_feishu(report))
            post.assert_called_once()
            payload = post.call_args.kwargs["json"]
            self.assertEqual(payload["msg_type"], "interactive")
            return payload["card"]

        client, create = _fake_feishu_client(_sdk_response(True))
        with mock.patch.object(sender, "_ensure_app_client", return_value=client):
            self.assertTrue(sender.send_to_feishu(report))
        create.assert_called_once()
        body = create.call_args.args[0].request_body
        self.assertEqual(body.msg_type, "interactive")
        return json.loads(body.content)

    def test_real_reports_keep_titles_and_bounded_risk_panels_in_both_modes(self):
        from src.analyzer import AnalysisResult
        from src.notification import NotificationService

        stock = AnalysisResult(
            code="600519", name="贵州茅台", sentiment_score=85, trend_prediction="看多",
            operation_advice="买入", analysis_summary="趋势向好",
            dashboard={"intelligence": {
                "risk_alerts": ["监管调查"], "positive_catalysts": ["销售回升"],
            }},
        )
        other_stock = AnalysisResult(
            code="000001", name="平安银行", sentiment_score=55, trend_prediction="震荡", operation_advice="观望",
            dashboard={"intelligence": {"risk_alerts": ["估值风险"]}},
        )
        with mock.patch("src.notification.get_config", return_value=_config(report_renderer_enabled=False)):
            service = NotificationService()
            reports = [(service.generate_single_stock_report(stock), 1)]
            reports.append((service.generate_dashboard_report([stock, other_stock], "2026-02-01"), 2))
        with mock.patch("src.notification.get_config", return_value=_config(report_renderer_enabled=True)):
            reports.append((service.generate_dashboard_report([stock, other_stock], "2026-02-01"), 2))

        web_url = "https://dsa.example.com/chat?stock=600519"
        for mode in ("webhook", "app"):
            for report, risk_count in reports:
                with self.subTest(mode=mode, risk_count=risk_count):
                    card = self._send_card(report, mode, web_url)
                    self.assertEqual(card["header"]["title"]["content"], report.lstrip().splitlines()[0].lstrip("# "))
                    self.assertEqual(card["header"]["template"], "red")
                    bodies = [element["text"]["content"] for element in card["elements"] if element["tag"] == "div"]
                    panels = [body for body in bodies if "风险警报" in body]
                    self.assertEqual(len(panels), risk_count)
                    self.assertIn("监管调查", panels[0])
                    self.assertNotIn("销售回升", panels[0])
                    self.assertNotIn("平安银行", panels[0])
                    self.assertGreater(next(i for i, body in enumerate(bodies) if "销售回升" in body), bodies.index(panels[0]))
                    if risk_count == 2:
                        self.assertIn("估值风险", panels[1])
                        self.assertTrue(any("平安银行" in body for body in bodies[bodies.index(panels[0]) + 1:]))
                    self.assertEqual(card["elements"][-1]["actions"][0]["url"], web_url)

    def test_workspace_url_priority_and_plain_text_title_in_both_modes(self):
        preferred_url = "https://dsa.example/chat"
        fallback_url = "https://fallback.example/chat"
        for mode in ("webhook", "app"):
            for configured_url, expected_url in ((preferred_url, preferred_url), (" ", fallback_url)):
                card = self._send_card("## 🟢 \\*ST 示例\n\nReport", mode, configured_url, fallback_url)
                self.assertEqual(card["header"]["title"]["content"], "🟢 *ST 示例")
                self.assertEqual(card["elements"][-1]["actions"][0]["url"], expected_url)

    def test_code_example_does_not_supply_card_title_or_risk_panel(self):
        report = "```md\n# 🔴 示例标题\n🚨 **风险警报**:\n- 示例风险\n```\n\n# 🟢 实际报告\n\n正文"
        for mode in ("webhook", "app"):
            with self.subTest(mode=mode):
                card = self._send_card(report, mode)
                self.assertEqual(card["header"]["title"]["content"], "🟢 实际报告")
                self.assertEqual(card["header"]["template"], "green")
                self.assertEqual([item["tag"] for item in card["elements"]], ["div"])
                self.assertIn("示例风险", card["elements"][0]["text"]["content"])

    def test_real_dashboard_colors_ignore_zero_counts_in_both_modes(self):
        from src.analyzer import AnalysisResult
        from src.notification import NotificationService

        for renderer_enabled in (False, True):
            with mock.patch("src.notification.get_config", return_value=_config(
                report_renderer_enabled=renderer_enabled,
            )):
                service = NotificationService()
                for advice, score, color in (("买入", 85, "green"), ("观望", 55, "orange"), ("卖出", 20, "red")):
                    result = AnalysisResult(
                        code="600519", name="贵州茅台", sentiment_score=score,
                        trend_prediction="震荡", operation_advice=advice,
                    )
                    report = service.generate_dashboard_report([result], "2026-02-01")
                    for mode in ("webhook", "app"):
                        with self.subTest(renderer_enabled=renderer_enabled, mode=mode, advice=advice):
                            card = self._send_card(report, mode)
                            self.assertEqual(card["header"]["template"], color)
                            self.assertTrue(all(element["tag"] != "action" for element in card["elements"]))

    @mock.patch("src.notification_sender.feishu_sender.time.sleep")
    def test_app_bot_near_limit_keeps_cards_and_buttons_with_wire_size_budget(self, _sleep):
        from lark_oapi import JSON

        report = "A" * 29602
        web_url = "https://dsa.example.com/chat?query=" + "x" * 1350
        client, create = _fake_feishu_client()

        def send_with_feishu_limit(request):
            within_limit = len(JSON.marshal(request.request_body).encode("utf-8")) <= 30000
            return _sdk_response(within_limit, code=0 if within_limit else 230025)

        create.side_effect = send_with_feishu_limit
        with mock.patch.dict("os.environ", {"FEISHU_CARD_WEB_URL": web_url}):
            sender = FeishuSender(_config(
                feishu_app_id="cli_app", feishu_app_secret="secret", feishu_chat_id="oc_chat", feishu_max_bytes=30000,
            ))
        with mock.patch.object(sender, "_ensure_app_client", return_value=client):
            self.assertTrue(sender.send_to_feishu(report))

        self.assertGreater(create.call_count, 1)
        recovered = []
        for page, call in enumerate(create.call_args_list, start=1):
            body = call.args[0].request_body
            self.assertEqual(body.msg_type, "interactive")
            self.assertLessEqual(len(JSON.marshal(body).encode("utf-8")), 30000)
            elements = json.loads(body.content)["elements"]
            self.assertEqual(elements[-1]["actions"][0]["url"], web_url)
            content, marker = elements[0]["text"]["content"].rsplit("\n\n", 1)
            self.assertEqual(marker, f"📄 {page}/{create.call_count}")
            recovered.append(content.removesuffix(TRUNCATION_SUFFIX))
        self.assertEqual("".join(recovered), report)

    def test_app_bot_omits_a_button_that_cannot_fit_on_a_card(self):
        report = "# 🟢 个股报告\n\n正文"
        web_url = "https://dsa.example.com/chat?query=" + "x" * 30000

        card = self._send_card(report, "app", web_url)

        self.assertEqual(card["header"]["title"]["content"], "🟢 个股报告")
        self.assertEqual([element["tag"] for element in card["elements"]], ["div"])
        self.assertIn("正文", card["elements"][0]["text"]["content"])

    @mock.patch("src.notification_sender.feishu_sender.time.sleep")
    def test_webhook_near_limit_keeps_cards_and_buttons_with_wire_size_budget(self, _sleep):
        url = "https://feishu.example/hook"
        web_url = "https://dsa.example.com/chat?query=" + "x" * 420

        def send_with_feishu_limit(url, *, json, **kwargs):
            prepared = requests.Request("POST", url, json=json).prepare()
            return _response(200, {"code": 0 if len(prepared.body) <= 20000 else 19028})

        cases = [
            ("A" * 19700, 20000, {}),
            ("股" * 4000, 20000, {"feishu_webhook_secret": "signed", "feishu_webhook_keyword": "报告"}),
            ("A" * 400, 170, {}),
        ]
        for report, content_budget, security in cases:
            with self.subTest(signed=bool(security), content_budget=content_budget), \
                 mock.patch.dict("os.environ", {"FEISHU_CARD_WEB_URL": web_url}), \
                 mock.patch("requests.post", side_effect=send_with_feishu_limit) as post:
                sender = FeishuSender(_config(feishu_webhook_url=url, feishu_max_bytes=content_budget, **security))
                self.assertTrue(sender.send_to_feishu(report, timeout_seconds=7))

                recovered = []
                for page, call in enumerate(post.call_args_list, start=1):
                    payload = call.kwargs["json"]
                    self.assertEqual(payload["msg_type"], "interactive")
                    self.assertEqual(call.kwargs["timeout"], 7)
                    self.assertLessEqual(len(requests.Request("POST", url, json=payload).prepare().body), 20000)
                    if security:
                        self.assertIn("sign", payload)
                        self.assertIn("timestamp", payload)
                    elements = payload["card"]["elements"]
                    self.assertEqual(elements[-1]["actions"][0]["url"], web_url)
                    body = elements[0]["text"]["content"]
                    self.assertLessEqual(len(body.encode("utf-8")), content_budget)
                    body, marker = body.rsplit("\n\n", 1)
                    self.assertEqual(marker, f"📄 {page}/{post.call_count}")
                    recovered.append(body.removeprefix("报告\n").removesuffix(TRUNCATION_SUFFIX))
                self.assertGreater(post.call_count, 1)
                self.assertEqual("".join(recovered), report)

    @mock.patch("src.notification_sender.feishu_sender.time.sleep")
    def test_webhook_fallback_preserves_budget_and_refreshes_signatures(self, sleep):
        body = "股" * 4000
        url = "https://feishu.example/hook"
        timestamp = 1700000000

        def advance_time(_seconds):
            nonlocal timestamp
            timestamp += 1

        def post_payload(url, *, json, **kwargs):
            self.assertLessEqual(len(requests.Request("POST", url, json=json).prepare().body), 20000)
            self.assertEqual(json["timestamp"], str(timestamp))
            return _response(200, {"code": 1 if json["msg_type"] == "interactive" else 0})

        sleep.side_effect = advance_time
        with mock.patch.dict("os.environ", {"FEISHU_CARD_WEB_URL": "https://dsa.example/?" + "x" * 20000}), \
             mock.patch("src.notification_sender.feishu_sender.time.time", side_effect=lambda: timestamp), \
             mock.patch("requests.post", side_effect=post_payload) as post:
            sender = FeishuSender(_config(feishu_webhook_url=url, feishu_webhook_secret="signed"))
            self.assertTrue(sender.send_to_feishu(body))

        payloads = [call.kwargs["json"] for call in post.call_args_list]
        self.assertGreater(len(payloads), 2)
        for card, text in zip(payloads[::2], payloads[1::2]):
            self.assertEqual(card["msg_type"], "interactive")
            self.assertEqual(text["msg_type"], "text")
            self.assertEqual(card["sign"], text["sign"])
            self.assertFalse(any(element["tag"] == "action" for element in card["card"]["elements"]))

    @mock.patch("src.notification_sender.feishu_sender.requests.post")
    def test_webhook_sends_text_when_keyword_leaves_no_room_for_card(self, post):
        post.return_value = _response(200, {"code": 0})
        url = "https://feishu.example/hook"
        keyword = "A" * 19900
        sender = FeishuSender(_config(feishu_webhook_url=url, feishu_webhook_keyword=keyword))

        self.assertTrue(sender.send_to_feishu("Report"))

        post.assert_called_once()
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["msg_type"], "text")
        self.assertEqual(payload["content"]["text"], f"{keyword}\nReport")
        self.assertLessEqual(len(requests.Request("POST", url, json=payload).prepare().body), 20000)


class DingtalkMultiDigitChunkBudgetTests(unittest.TestCase):
    """Regression for OR-COR-a5f9e1d2: >=100 chunks must stay <= max_bytes on the wire."""

    @mock.patch("src.notification_sender.dingtalk_sender.time.sleep")
    @mock.patch("src.notification_sender.dingtalk_sender.requests.post")
    def test_dingtalk_three_digit_chunk_headers_stay_within_wire_budget(self, mock_post, _mock_sleep):
        from src.notification_sender.dingtalk_sender import DingtalkSender

        mock_post.return_value = _response(200, {"errcode": 0, "errmsg": "ok"})
        sender = DingtalkSender(_config(dingtalk_webhook_url="https://oapi.dingtalk.com/robot/send?access_token=tok"))
        # Pick a small max_bytes so >=100 chunks are produced fast while exercising
        # the exact same pagination budget logic as 20,000B with >2M ASCII bytes.
        tight_limit = 160
        content = "A" * 9500
        with mock.patch("src.notification_sender.dingtalk_sender.DINGTALK_MAX_WIRE_BYTES", tight_limit):
            ok = sender.send_to_dingtalk(content, title="Report")

        self.assertTrue(ok)
        total = mock_post.call_count
        self.assertGreaterEqual(total, 100)

        reconstructed = []
        for idx, call in enumerate(mock_post.call_args_list):
            payload = call.kwargs["json"]
            wire_bytes = len(json.dumps(payload, ensure_ascii=True).encode("utf-8"))
            self.assertLessEqual(
                wire_bytes,
                tight_limit,
                f"chunk {idx + 1}/{total} exceeded wire budget: {wire_bytes} > {tight_limit}",
            )
            self.assertTrue(payload["markdown"]["title"].endswith(f"({idx + 1}/{total})"))
            text = payload["markdown"]["text"]
            if idx == 0:
                self.assertTrue(text.startswith("### Report\n\n"))
                text = text[len("### Report\n\n"):]
            reconstructed.append(text)

        self.assertEqual("".join(reconstructed), content)


class FeishuLarkLazyImportTests(unittest.TestCase):
    """Ensure lark_oapi is lazily imported on first App Bot / Stream use."""

    def test_importing_notification_and_bot_platforms_does_not_load_lark_oapi(self):
        import subprocess
        from pathlib import Path

        repo_root = Path(__file__).resolve().parents[1]
        script = (
            "import importlib.util, sys; "
            "import src.notification_sender.feishu_sender as fs; "
            "import src.notification; "
            "import bot.platforms as bp; "
            "expected = importlib.util.find_spec('lark_oapi') is not None; "
            "assert 'lark_oapi' not in sys.modules, 'lark_oapi should not be eagerly imported'; "
            "assert fs.FEISHU_SDK_AVAILABLE is expected; "
            "assert fs.FEISHU_FILE_SDK_AVAILABLE is expected; "
            "assert bp.FEISHU_SDK_AVAILABLE is expected; "
            "print('LAZY_OK')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("LAZY_OK", proc.stdout)

    def test_feishu_app_bot_lazy_loads_sdk_on_first_client_init_and_respects_mocks(self):
        import importlib.util
        import subprocess
        from pathlib import Path

        from src.notification_sender import feishu_sender

        # 1. Mock compatibility: patching _lark or lark bypasses real SDK client construction.
        fake_lark = mock.MagicMock()
        fake_client = mock.MagicMock()
        fake_lark.Client.builder.return_value.app_id.return_value.app_secret.return_value.domain.return_value.log_level.return_value.build.return_value = fake_client
        cfg = _config(
            feishu_app_id="cli_lazy_app",
            feishu_app_secret="secret_lazy",
            feishu_chat_id="oc_lazy_chat",
        )
        with mock.patch.object(feishu_sender, "FEISHU_SDK_AVAILABLE", True), \
             mock.patch.object(feishu_sender, "_lark", fake_lark, create=True):
            sender = FeishuSender(cfg)
            self.assertIs(sender._ensure_app_client(), fake_client)

        with mock.patch.object(feishu_sender, "FEISHU_SDK_AVAILABLE", True), \
             mock.patch.object(feishu_sender, "lark", fake_lark, create=True):
            sender = FeishuSender(cfg)
            self.assertIs(sender._ensure_app_client(), fake_client)

        # 2. Clean subprocess: cold patch("_lark") does NOT trigger real import or break later real init.
        if importlib.util.find_spec("lark_oapi") is not None:
            repo_root = Path(__file__).resolve().parents[1]
            script = "\n".join([
                "import sys",
                "from unittest import mock",
                "from src.config import Config",
                "from src.notification_sender import feishu_sender as fs",
                "from src.notification_sender.feishu_sender import FeishuSender",
                "wh = FeishuSender(Config(feishu_webhook_url='https://feishu.example/hook'))",
                "assert 'lark_oapi' not in sys.modules",
                "fake_lark = mock.MagicMock()",
                "fake_client = object()",
                "fake_lark.Client.builder.return_value.app_id.return_value.app_secret.return_value.domain.return_value.log_level.return_value.build.return_value = fake_client",
                "with mock.patch.object(fs, '_lark', fake_lark):",
                "    s1 = FeishuSender(Config(feishu_app_id='cli_a', feishu_app_secret='sec_a', feishu_chat_id='oc_1'))",
                "    assert s1._ensure_app_client() is fake_client",
                "    assert 'lark_oapi' not in sys.modules",
                "assert fs._lark is None and 'lark_oapi' not in sys.modules",
                "s2 = FeishuSender(Config(feishu_app_id='cli_a', feishu_app_secret='sec_a', feishu_chat_id='oc_1'))",
                "client = s2._ensure_app_client()",
                "assert client is not None and client is not fake_client and 'lark_oapi' in sys.modules",
                "print('APP_BOT_LAZY_LOAD_OK')",
            ])
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("APP_BOT_LAZY_LOAD_OK", proc.stdout)

    def test_detect_lark_sdk_available_handles_fake_module_and_none_entry(self):
        import types
        from importlib.machinery import ModuleSpec
        from src.notification_sender import feishu_sender
        from bot.platforms import feishu_stream

        fake_mod = types.ModuleType("lark_oapi")  # __spec__ is None
        for mod in (feishu_sender, feishu_stream):
            with mock.patch.dict(sys.modules, {"lark_oapi": fake_mod}):
                self.assertTrue(mod._detect_lark_sdk_available())
            with mock.patch.dict(sys.modules, {"lark_oapi": None}):
                self.assertFalse(mod._detect_lark_sdk_available())
            saved = sys.modules.pop("lark_oapi", None)
            try:
                ns_spec = ModuleSpec(name="lark_oapi", loader=None, is_package=True)
                with mock.patch("importlib.util.find_spec", return_value=ns_spec):
                    self.assertFalse(mod._detect_lark_sdk_available())
                with mock.patch("importlib.util.find_spec", side_effect=ValueError("spec is None")):
                    self.assertFalse(mod._detect_lark_sdk_available())
            finally:
                if saved is not None:
                    sys.modules["lark_oapi"] = saved

    def test_app_card_request_bytes_raises_runtime_error_when_sdk_unavailable(self):
        from src.notification_sender import feishu_sender

        cfg = _config(
            feishu_app_id="cli_lazy_app",
            feishu_app_secret="secret_lazy",
            feishu_chat_id="oc_lazy_chat",
        )
        sender = FeishuSender(cfg)
        with mock.patch.object(feishu_sender, "FEISHU_SDK_AVAILABLE", False), \
             mock.patch.object(feishu_sender, "_lark", None), \
             mock.patch.object(feishu_sender, "lark", None):
            with self.assertRaises(RuntimeError):
                sender._app_card_request_bytes('{"elements":[]}')


if __name__ == "__main__":
    unittest.main()
