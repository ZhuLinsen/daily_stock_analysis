# -*- coding: utf-8 -*-
"""
===================================
A股自选股智能分析系统 - 通知服务单元测试
===================================

职责：
1. 验证通知服务的配置检测逻辑
2. 验证通知服务的渠道检测逻辑
3. 验证通知服务的消息发送逻辑

TODO: 
1. 添加发送渠道以外的测试，如：
    - 生成日报
2. 添加 send_to_context 的测试
"""
import json
import os
import sys
import unittest
from datetime import date
from unittest import mock
from typing import Optional

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# Keep this test runnable when optional LLM/runtime deps are not installed.
for optional_module in ("litellm", "json_repair"):
    try:
        __import__(optional_module)
    except ModuleNotFoundError:
        sys.modules[optional_module] = mock.MagicMock()

from src.config import Config
from src.notification import NotificationBuilder, NotificationChannel, NotificationService
from src.notification_noise import reset_notification_noise_state
from src.analyzer import AnalysisResult
from src.share_image import build_share_image_html
from bot.models import BotMessage, ChatType
import requests


def _make_config(**overrides) -> Config:
    """Create a Config instance overriding only notification-related fields."""
    return Config(stock_list=[], **overrides)


def _make_response(status_code: int, json: Optional[dict] = None) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    if json:
        response.json = lambda: json
    return response


def _attach_decision_signal_summary(result: AnalysisResult) -> AnalysisResult:
    result.decision_signal_summary = {
        "action": "sell",
        "action_label": "卖出",
        "horizon": "1d",
        "reason": "技术面走弱",
    }
    return result


def _make_feishu_message() -> BotMessage:
    return BotMessage(
        platform="feishu",
        message_id="msg-1",
        user_id="user-1",
        user_name="tester",
        chat_id="chat-1",
        chat_type=ChatType.GROUP,
        content="/a 600519",
    )


def _make_dingtalk_message() -> BotMessage:
    return BotMessage(
        platform="dingtalk",
        message_id="msg-2",
        user_id="user-2",
        user_name="tester",
        chat_id="dingtalk-chat",
        chat_type=ChatType.GROUP,
        content="/a 600519",
        raw_data={
            "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=abc123",
        },
    )


def _make_telegram_message() -> BotMessage:
    return BotMessage(
        platform="telegram",
        message_id="msg-3",
        user_id="user-3",
        user_name="tester",
        chat_id="100200300",
        chat_type=ChatType.PRIVATE,
        content="/a 600519",
        raw_data={"chat_id": "100200300"},
    )


class TestNotificationServiceSendToMethods(unittest.TestCase):
    """测试通知发送服务

    测试设计：

    测试按照渠道的字母顺序排列，在合适位置添加新的测试方法。
    如果采用长消息分批发送，必须单独测试分批发送的逻辑，
        e.g. test_send_to_discord_via_notification_service_with_bot_requires_chunking

    1. 添加模拟配置：
    使用 mock.patch 装饰器来模拟 get_config 函数，
    使用 _make_config 函数添加配置，并返回 Config 实例。

    2. 检查配置是否正确：
    使用 assertIn 检查 NotificationChannel.xxxx 是否在
    `NotificationService.get_available_channels()` 返回值中。

    3. 模拟请求响应：
    使用 mock.patch 装饰器来模拟 requests.post 函数，
    使用 _make_response 函数模拟请求响应，并返回 Response 实例。
    若使用其他函数模拟请求响应，则使用 mock.patch 装饰器来模拟该函数。

    4. 使用 assertTrue 检查 send 的返回值。

    5. 使用 assert_called_once 检查请求函数是否被调用一次。
    测试分批发送时，使用 assertAlmostEqual(mock_post.call_count, ...) 检查请求函数被调用次数

    """

    def setUp(self):
        reset_notification_noise_state()

    @mock.patch("src.notification.get_config")
    def test_no_channels_service_unavailable_and_send_returns_false(self, mock_get_config):
        mock_get_config.return_value = _make_config()

        service = NotificationService()

        self.assertFalse(service.is_available())
        result = service.send("test content")
        self.assertFalse(result)

    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_astrbot_via_notification_service(self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock):
        cfg = _make_config(astrbot_url="https://astrbot.example")
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200)

        service = NotificationService()
        self.assertIn(NotificationChannel.ASTRBOT, service.get_available_channels())

        ok = service.send("astrbot content")

        self.assertTrue(ok)
        mock_post.assert_called_once()

    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_custom_webhook_via_notification_service(
        self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(custom_webhook_urls=["https://example.com/webhook"])
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200)

        service = NotificationService()
        self.assertIn(NotificationChannel.CUSTOM, service.get_available_channels())

        ok = service.send("custom content")

        self.assertTrue(ok)
        mock_post.assert_called_once()

    @mock.patch("src.notification.get_config")
    def test_send_isolates_channel_exceptions(self, mock_get_config: mock.MagicMock):
        cfg = _make_config(
            wechat_webhook_url="https://wechat.example/hook",
            custom_webhook_urls=["https://example.com/webhook"],
        )
        mock_get_config.return_value = cfg

        service = NotificationService()
        self.assertIn(NotificationChannel.WECHAT, service.get_available_channels())
        self.assertIn(NotificationChannel.CUSTOM, service.get_available_channels())

        with mock.patch.object(service, "send_to_wechat", side_effect=RuntimeError("boom")), \
             mock.patch.object(service, "send_to_custom", return_value=True) as mock_custom:
            ok = service.send("content")

        self.assertTrue(ok)
        mock_custom.assert_called_once_with("content")

    @mock.patch("src.notification.get_config")
    def test_send_with_results_reports_per_channel_attempts(self, mock_get_config: mock.MagicMock):
        cfg = _make_config(
            wechat_webhook_url="https://wechat.example/hook",
            custom_webhook_urls=["https://example.com/webhook"],
        )
        mock_get_config.return_value = cfg

        service = NotificationService()

        with mock.patch.object(service, "send_to_wechat", side_effect=RuntimeError("token=secret-token failed")), \
             mock.patch.object(service, "send_to_custom", return_value=True):
            result = service.send_with_results("content")

        self.assertTrue(result.dispatched)
        self.assertTrue(result.success)
        self.assertEqual(result.status, "partial_failed")
        by_channel = {item.channel: item for item in result.channel_results}
        self.assertFalse(by_channel["wechat"].success)
        self.assertEqual(by_channel["wechat"].error_code, "exception")
        self.assertNotIn("secret-token", by_channel["wechat"].diagnostics)
        self.assertTrue(by_channel["custom"].success)

    @mock.patch("src.notification.get_config")
    def test_send_with_results_reports_route_no_channel(self, mock_get_config: mock.MagicMock):
        cfg = _make_config(
            custom_webhook_urls=["https://example.com/webhook"],
            notification_report_channels=["unknown-route-channel"],
        )
        mock_get_config.return_value = cfg

        service = NotificationService()

        with mock.patch.object(service, "send_to_custom", return_value=True) as mock_custom:
            result = service.send_with_results("content", route_type="report")

        self.assertFalse(result.dispatched)
        self.assertFalse(result.success)
        self.assertEqual(result.status, "no_channel")
        self.assertEqual(result.channel_results, [])
        mock_custom.assert_not_called()

    @mock.patch("src.notification.get_config")
    def test_send_route_empty_keeps_all_configured_channels(self, mock_get_config: mock.MagicMock):
        cfg = _make_config(
            wechat_webhook_url="https://wechat.example/hook",
            custom_webhook_urls=["https://example.com/webhook"],
        )
        mock_get_config.return_value = cfg

        service = NotificationService()

        with mock.patch.object(service, "send_to_wechat", return_value=True) as mock_wechat, \
             mock.patch.object(service, "send_to_custom", return_value=True) as mock_custom:
            ok = service.send("content", route_type="report")

        self.assertTrue(ok)
        mock_wechat.assert_called_once_with("content")
        mock_custom.assert_called_once_with("content")

    @mock.patch("src.notification.get_config")
    def test_send_report_route_filters_static_channels(self, mock_get_config: mock.MagicMock):
        cfg = _make_config(
            wechat_webhook_url="https://wechat.example/hook",
            custom_webhook_urls=["https://example.com/webhook"],
            notification_report_channels=["custom"],
        )
        mock_get_config.return_value = cfg

        service = NotificationService()

        with mock.patch.object(service, "send_to_wechat", return_value=True) as mock_wechat, \
             mock.patch.object(service, "send_to_custom", return_value=True) as mock_custom:
            ok = service.send("content", route_type="report")

        self.assertTrue(ok)
        mock_wechat.assert_not_called()
        mock_custom.assert_called_once_with("content")

    @mock.patch("src.notification.get_config")
    def test_send_alert_and_system_error_routes_filter_independently(self, mock_get_config: mock.MagicMock):
        cfg = _make_config(
            wechat_webhook_url="https://wechat.example/hook",
            custom_webhook_urls=["https://example.com/webhook"],
            notification_alert_channels=["wechat"],
            notification_system_error_channels=["custom"],
        )
        mock_get_config.return_value = cfg

        service = NotificationService()

        with mock.patch.object(service, "send_to_wechat", return_value=True) as mock_wechat, \
             mock.patch.object(service, "send_to_custom", return_value=True) as mock_custom:
            self.assertTrue(service.send("alert", route_type="alert"))
            self.assertTrue(service.send("system", route_type="system_error"))

        mock_wechat.assert_called_once_with("alert")
        mock_custom.assert_called_once_with("system")

    @mock.patch("src.notification.get_config")
    def test_send_route_with_no_matching_channel_does_not_fallback(self, mock_get_config: mock.MagicMock):
        cfg = _make_config(
            custom_webhook_urls=["https://example.com/webhook"],
            notification_report_channels=["unknown-route-channel"],
        )
        mock_get_config.return_value = cfg

        service = NotificationService()

        with mock.patch.object(service, "send_to_custom", return_value=True) as mock_custom:
            ok = service.send("content", route_type="report")

        self.assertFalse(ok)
        mock_custom.assert_not_called()

    @mock.patch("src.notification.get_config")
    def test_send_to_context_is_not_limited_by_route(self, mock_get_config: mock.MagicMock):
        cfg = _make_config(
            custom_webhook_urls=["https://example.com/webhook"],
            notification_report_channels=["telegram"],
        )
        mock_get_config.return_value = cfg

        service = NotificationService()

        with mock.patch.object(service, "send_to_context", return_value=True) as mock_context, \
             mock.patch.object(service, "send_to_custom", return_value=True) as mock_custom:
            ok = service.send("content", route_type="report")

        self.assertTrue(ok)
        mock_context.assert_called_once_with("content")
        mock_custom.assert_not_called()

    @mock.patch("src.notification.get_config")
    def test_feishu_context_response_strips_hidden_metadata_and_skips_static_webhook(
        self,
        mock_get_config: mock.MagicMock,
    ):
        cfg = _make_config(
            feishu_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test-token",
            feishu_app_id="cli_test",
            feishu_app_secret="app-secret",
        )
        mock_get_config.return_value = cfg
        service = NotificationService(source_message=_make_feishu_message())
        content = "[dsa-market-region]: # (cn)\n\n# 市场复盘\n\n正文"

        with mock.patch.object(service, "_send_feishu_stream_reply", return_value=True) as mock_reply, \
             mock.patch.object(service, "send_to_feishu", return_value=True) as mock_webhook:
            result = service.send_with_results(content, route_type="report")

        self.assertTrue(result.dispatched)
        self.assertTrue(result.success)
        self.assertEqual(result.status, "sent")
        self.assertEqual([item.channel for item in result.channel_results], ["__context__"])
        mock_reply.assert_called_once_with("chat-1", "# 市场复盘\n\n正文")
        mock_webhook.assert_not_called()

    @mock.patch("src.notification.get_config")
    def test_feishu_stream_table_is_formatted_before_pagination(self, mock_get_config):
        from bot.platforms.feishu_stream import FeishuReplyClient
        from src.formatters import format_feishu_markdown

        cfg = _make_config(feishu_app_id="cli_test", feishu_app_secret="test", feishu_max_bytes=210)
        mock_get_config.return_value = cfg
        service = NotificationService(source_message=_make_feishu_message())
        client = object.__new__(FeishuReplyClient)
        client._max_bytes = cfg.feishu_max_bytes
        client._send_interactive_card = mock.Mock(return_value=True)
        report = "[dsa-market-region]: # (cn)\n\n| Stock | Signal |\n| --- | --- |\n"
        report += "\n".join(f"| Stock-{i:02} | Hold |" for i in range(24))
        with mock.patch("bot.platforms.feishu_stream.FEISHU_SDK_AVAILABLE", True), \
             mock.patch("src.config.get_config", return_value=cfg), \
             mock.patch("bot.platforms.feishu_stream.FeishuReplyClient", return_value=client), \
             mock.patch("time.sleep"):
            result = service.send_with_results(report, route_type="report")

        self.assertTrue(result.success)
        self.assertGreater(client._send_interactive_card.call_count, 1)
        rows = []
        for call in client._send_interactive_card.call_args_list:
            self.assertEqual(call.kwargs["chat_id"], "chat-1")
            text = call.args[0]
            self.assertLessEqual(len(text.encode()), 210)
            self.assertNotIn("dsa-market-region", text)
            rows.extend(line for line in text.splitlines() if line and not line.startswith("📄"))
        expected = format_feishu_markdown(report.split("\n\n", 1)[1]).splitlines()
        self.assertEqual(len(expected), 24)
        self.assertEqual(rows, expected)

    @mock.patch("src.notification.get_config")
    def test_feishu_stream_18_stock_dashboard_report_keeps_each_stock_and_stop_loss_on_same_card(
        self,
        mock_get_config,
    ):
        """OR-COR-1bf74939: 18-stock generate_dashboard_report sent via send_with_results over
        Feishu Stream (default 20,000-byte budget, Markdown path without ViewModel) must never
        split 600016's stop-loss ('止损位：26.25') onto a continuation card lacking 600016's heading.
        """
        from bot.platforms.feishu_stream import FeishuReplyClient
        from src.analyzer import AnalysisResult

        cfg = _make_config(feishu_app_id="cli_test", feishu_app_secret="test", feishu_max_bytes=20000)
        mock_get_config.return_value = cfg
        service = NotificationService(source_message=_make_feishu_message())
        results = []
        for idx in range(18):
            code = f"6000{idx:02d}"
            stop_val = "26.25" if code == "600016" else f"{18.0 + idx:.2f}"
            results.append(
                AnalysisResult(
                    code=code,
                    name=f"测试股票{idx:02d}",
                    sentiment_score=85 - idx,
                    trend_prediction="看多",
                    operation_advice="买入",
                    analysis_summary="均线多头排列，量能温和放大，回踩支撑有效。" * 5,
                    dashboard={
                        "intelligence": {
                            "sentiment_summary": "机构调研热度上升，市场情绪偏积极。" * 4,
                            "earnings_outlook": "主营业务订单稳健增长，盈利能力持续改善。" * 4,
                            "risk_alerts": ["原材料价格波动风险", "下游需求复苏节奏不及预期"],
                            "positive_catalysts": ["新产线投产释放增量", "行业景气度回升"],
                            "latest_news": (
                                ("简报\n---\n公司公告：" + "重点事项。" * 60)
                                if code == "600016"
                                else (
                                    "公司披露最新经营简报，核心产品产销两旺，在手订单充裕。" * 6
                                    + ("\n\n---\n\n公司公告：" + "重点事项。" * 40 if code == "600015" else "")
                                )
                            ),
                        },
                        "core_conclusion": {
                            "one_sentence": "回踩5日线企稳后可分批参与，严格执行止损纪律。",
                            "time_sensitivity": "近3个交易日择机关注",
                            "position_advice": {
                                "no_position": "回踩支撑位附近分批低吸，不追高",
                                "has_position": "依托均线继续持有，关注压力位表现",
                            },
                        },
                        "data_perspective": {
                            "trend_status": {"ma_alignment": "多头排列", "is_bullish": True, "trend_score": 82},
                            "price_position": {
                                "current_price": 27.50,
                                "ma5": 27.10,
                                "ma10": 26.80,
                                "ma20": 26.40,
                                "bias_ma5": 1.48,
                                "bias_status": "安全",
                                "support_level": 26.50,
                                "resistance_level": 29.80,
                            },
                            "volume_analysis": {
                                "volume_ratio": 1.28,
                                "volume_status": "温和放量",
                                "turnover_rate": 2.4,
                                "volume_meaning": "资金承接稳健",
                            },
                        },
                        "battle_plan": {
                            "sniper_points": {
                                "ideal_buy": "27.00",
                                "secondary_buy": "26.60",
                                "stop_loss": stop_val,
                                "take_profit": "29.80",
                            },
                            "position_strategy": {
                                "suggested_position": "30%",
                                "entry_plan": "分两批介入",
                                "risk_control": "跌破止损位无条件离场",
                            },
                        },
                    },
                )
            )

        report = service.generate_dashboard_report(results, report_date="2026-12-20")
        client = object.__new__(FeishuReplyClient)
        client._max_bytes = cfg.feishu_max_bytes
        client._send_interactive_card = mock.Mock(return_value=True)

        with mock.patch("bot.platforms.feishu_stream.FEISHU_SDK_AVAILABLE", True), \
             mock.patch("src.config.get_config", return_value=cfg), \
             mock.patch("bot.platforms.feishu_stream.FeishuReplyClient", return_value=client), \
             mock.patch("time.sleep"):
            send_res = service.send_with_results(report, route_type="report")

        self.assertTrue(send_res.success)
        pages = [call.args[0] for call in client._send_interactive_card.call_args_list]
        self.assertGreaterEqual(len(pages), 3)

        for i, page in enumerate(pages, 1):
            self.assertLessEqual(len(page.encode("utf-8")), 20000)
            card_json = client._interactive_card_json(page, False, None)
            self.assertLessEqual(client._app_card_wire_bytes(card_json, "chat-1"), 30000)
            self.assertTrue(page.endswith(f"\n\n📄 {i}/{len(pages)}"))
            first_line = next(ln for ln in page.splitlines() if ln.strip())
            self.assertFalse(first_line.startswith("• 止损位"))
            self.assertFalse(first_line.startswith("• 风控策略"))

        for idx in range(18):
            code = f"6000{idx:02d}"
            stop_val = "26.25" if code == "600016" else f"{18.0 + idx:.2f}"
            detail_heading = f"**🟢 测试股票{idx:02d} ({code})**"
            stop_line = f"• 止损位：{stop_val}"
            heading_cards = [i for i, p in enumerate(pages) if detail_heading in p]
            stop_cards = [i for i, p in enumerate(pages) if stop_line in p]
            self.assertEqual(len(heading_cards), 1, code)
            self.assertEqual(heading_cards, stop_cards, code)
            card_text = pages[heading_cards[0]]
            self.assertLess(card_text.index(detail_heading), card_text.index(stop_line), code)

        # Exact-budget backoff check: when feishu_max_bytes equals the exact byte size of one
        # formatted stock section, unmarked backoff keeps 600016's heading + stop-loss on 1 card.
        from src.formatters import format_feishu_markdown_tree

        root_nodes = format_feishu_markdown_tree(report)
        stock_nodes = root_nodes[0].children if len(root_nodes) == 1 and root_nodes[0].children else root_nodes
        node_600016 = next(n for n in stock_nodes if "**🟢 测试股票16 (600016)**" in n.text)
        exact_stock_bytes = len(node_600016.text.encode("utf-8"))
        cfg_exact = _make_config(
            feishu_app_id="cli_test",
            feishu_app_secret="test",
            feishu_max_bytes=exact_stock_bytes,
        )
        mock_get_config.return_value = cfg_exact
        exact_client = object.__new__(FeishuReplyClient)
        exact_client._max_bytes = exact_stock_bytes
        exact_client._send_interactive_card = mock.Mock(return_value=True)
        with mock.patch("bot.platforms.feishu_stream.FEISHU_SDK_AVAILABLE", True), \
             mock.patch("src.config.get_config", return_value=cfg_exact), \
             mock.patch("bot.platforms.feishu_stream.FeishuReplyClient", return_value=exact_client), \
             mock.patch("time.sleep"):
            exact_res = service.send_with_results(report, route_type="report")
        self.assertTrue(exact_res.success)
        exact_pages = [c.args[0] for c in exact_client._send_interactive_card.call_args_list]
        self.assertTrue(all(len(p.encode("utf-8")) <= exact_stock_bytes for p in exact_pages))
        cards_h16 = [i for i, p in enumerate(exact_pages) if "**🟢 测试股票16 (600016)**" in p]
        cards_s16 = [i for i, p in enumerate(exact_pages) if "• 止损位：26.25" in p]
        self.assertEqual(len(cards_h16), 1)
        self.assertEqual(cards_h16, cards_s16)

    @mock.patch("src.notification.get_config")
    def test_feishu_stream_3_stock_dashboard_keeps_600016_intact_across_embedded_headings_and_trailing_dividers(
        self,
        mock_get_config,
    ):
        """OR-COR-1bf74939 late-discovery boundaries: 3-stock generate_dashboard_report via
        send_with_results (default 20,000-byte budget, no ViewModel) must keep 600016's detail
        heading and '止损位：26.25' on the same card when latest_news embeds ATX/Setext headings
        or when 600016's formatted body is 19,998 bytes right before the section divider/footer.
        """
        from bot.platforms.feishu_stream import FeishuReplyClient
        from src.analyzer import AnalysisResult
        from src.formatters import format_feishu_markdown

        def _make_stock(code: str, name: str, stop_val: str, latest_news: str) -> AnalysisResult:
            return AnalysisResult(
                code=code,
                name=name,
                sentiment_score=85,
                trend_prediction="看多",
                operation_advice="买入",
                analysis_summary="均线多头排列，量能温和放大。" * 3,
                dashboard={
                    "intelligence": {
                        "sentiment_summary": "机构调研热度上升。" * 3,
                        "earnings_outlook": "主营业务订单稳健增长。" * 3,
                        "risk_alerts": ["原材料价格波动风险"],
                        "positive_catalysts": ["新产线投产"],
                        "latest_news": latest_news,
                    },
                    "core_conclusion": {
                        "one_sentence": "回踩5日线企稳后可分批参与。",
                        "time_sensitivity": "近3个交易日择机关注",
                        "position_advice": {
                            "no_position": "分批低吸",
                            "has_position": "继续持有",
                        },
                    },
                    "battle_plan": {
                        "sniper_points": {
                            "ideal_buy": "27.00",
                            "secondary_buy": "26.60",
                            "stop_loss": stop_val,
                            "take_profit": "29.80",
                        },
                    },
                },
            )

        cfg = _make_config(feishu_app_id="cli_test", feishu_app_secret="test", feishu_max_bytes=20000)
        mock_get_config.return_value = cfg
        service = NotificationService(source_message=_make_feishu_message())

        def _send_and_assert(results, label: str):
            report = service.generate_dashboard_report(results, report_date="2026-12-20")
            client = object.__new__(FeishuReplyClient)
            client._max_bytes = cfg.feishu_max_bytes
            client._send_interactive_card = mock.Mock(return_value=True)
            with mock.patch("bot.platforms.feishu_stream.FEISHU_SDK_AVAILABLE", True), \
                 mock.patch("src.config.get_config", return_value=cfg), \
                 mock.patch("bot.platforms.feishu_stream.FeishuReplyClient", return_value=client), \
                 mock.patch("time.sleep"):
                res = service.send_with_results(report, route_type="report")
            self.assertTrue(res.success, label)
            pages = [c.args[0] for c in client._send_interactive_card.call_args_list]
            self.assertGreaterEqual(len(pages), 2, label)
            for page in pages:
                self.assertLessEqual(len(page.encode("utf-8")), 20000, label)
                card_json = client._interactive_card_json(page, False, None)
                self.assertLessEqual(client._app_card_wire_bytes(card_json, "chat-1"), 30000, label)
                self.assertNotEqual(page.strip(), "────────", label)
            heading_cards = [i for i, p in enumerate(pages) if "**🟢 测试股票16 (600016)**" in p]
            stop_cards = [i for i, p in enumerate(pages) if "• 止损位：26.25" in p]
            self.assertEqual(len(heading_cards), 1, label)
            self.assertEqual(heading_cards, stop_cards, label)
            card = pages[heading_cards[0]]
            self.assertLess(card.index("**🟢 测试股票16 (600016)**"), card.index("• 止损位：26.25"), label)

        # 1. Embedded ATX '##' / '#' and Setext '===' headings inside 600016 latest_news
        stock_00_long = _make_stock("600000", "测试股票00", "18.00", "a" * 16000)
        stock_17 = _make_stock("600017", "测试股票17", "20.00", "常规新闻")
        for label, news in (
            ("embedded_h2", "简报\n## 公告摘要\n" + "b" * 4000),
            ("embedded_setext_h1", "简报\n公告摘要\n===\n" + "b" * 4000),
            ("embedded_h1", "简报\n# 公告摘要\n" + "b" * 4000),
        ):
            _send_and_assert(
                [stock_00_long, _make_stock("600016", "测试股票16", "26.25", news), stock_17],
                label,
            )

        # 2. Exact 19,998-byte formatted detail body + generator trailing '---' divider
        probe_report = service.generate_dashboard_report(
            [_make_stock("600016", "测试股票16", "26.25", "X")],
            report_date="2026-12-20",
        )
        probe_section = probe_report.split("\n---\n")[1].strip()
        pad_needed = 19998 - (len(format_feishu_markdown(probe_section).encode("utf-8")) - 1)
        stock_16_19998 = _make_stock("600016", "测试股票16", "26.25", "p" * pad_needed)
        stock_00_small = _make_stock("600000", "测试股票00", "18.00", "常规新闻")

        _send_and_assert([stock_00_small, stock_16_19998, stock_17], "exact_19998_mid_stock")
        _send_and_assert(
            [stock_00_small, _make_stock("600015", "测试股票15", "19.00", "常规新闻"), stock_16_19998],
            "exact_19998_last_stock_with_footer",
        )

    @mock.patch("src.notification.get_config")
    def test_send_feishu_stream_reply_strips_hidden_metadata_before_chunking(
        self,
        mock_get_config: mock.MagicMock,
    ):
        cfg = _make_config(
            feishu_app_id="cli_test",
            feishu_app_secret="app-secret",
            feishu_max_bytes=10,
        )
        mock_get_config.return_value = cfg
        service = NotificationService()
        reply_client = mock.MagicMock()
        content = "[dsa-market-region]: # (cn)\n\n# 市场复盘\n\n正文"

        with mock.patch("bot.platforms.feishu_stream.FEISHU_SDK_AVAILABLE", True), \
             mock.patch("src.config.get_config", return_value=cfg), \
             mock.patch("bot.platforms.feishu_stream.FeishuReplyClient", return_value=reply_client):
            result = service._send_feishu_stream_reply("chat-1", content)

        self.assertTrue(result)
        reply_client.send_to_chat.assert_called_once_with("chat-1", "# 市场复盘\n\n正文")

    @mock.patch("src.notification.get_config")
    def test_feishu_context_failure_does_not_fallback_to_static_webhook(self, mock_get_config: mock.MagicMock):
        cfg = _make_config(
            feishu_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test-token",
            feishu_app_id="cli_test",
            feishu_app_secret="app-secret",
        )
        mock_get_config.return_value = cfg
        service = NotificationService(source_message=_make_feishu_message())

        with mock.patch.object(service, "_send_feishu_stream_reply", return_value=False), \
             mock.patch.object(service, "send_to_feishu", return_value=True) as mock_webhook:
            result = service.send_with_results("content", route_type="report")

        self.assertTrue(result.dispatched)
        self.assertFalse(result.success)
        self.assertEqual(result.status, "all_failed")
        self.assertEqual([item.channel for item in result.channel_results], ["__context__"])
        mock_webhook.assert_not_called()

    @mock.patch("src.notification.get_config")
    def test_dingtalk_context_response_skips_static_webhook(self, mock_get_config: mock.MagicMock):
        cfg = _make_config(
            feishu_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test-token",
            dingtalk_app_key="dingtalk-key",
            dingtalk_app_secret="dingtalk-secret",
            wechat_webhook_url="https://wechat.example/hook",
        )
        mock_get_config.return_value = cfg
        service = NotificationService(source_message=_make_dingtalk_message())

        with mock.patch.object(service, "_send_dingtalk_chunked", return_value=True) as mock_dingtalk, \
             mock.patch.object(service, "send_to_wechat", return_value=True) as mock_wechat:
            result = service.send_with_results("content", route_type="report")

        self.assertTrue(result.dispatched)
        self.assertTrue(result.success)
        self.assertEqual([item.channel for item in result.channel_results], ["__context__"])
        mock_dingtalk.assert_called_once_with("https://oapi.dingtalk.com/robot/sendBySession?session=abc123", "content", max_bytes=20000)
        mock_wechat.assert_not_called()

    @mock.patch("src.notification.get_config")
    def test_telegram_context_response_skips_static_webhook(self, mock_get_config: mock.MagicMock):
        cfg = _make_config(
            telegram_bot_token="TOKEN",
            telegram_chat_id="123456",
            wechat_webhook_url="https://wechat.example/hook",
        )
        mock_get_config.return_value = cfg
        service = NotificationService(source_message=_make_telegram_message())

        with mock.patch.object(service, "send_to_telegram", return_value=True) as mock_telegram, \
             mock.patch.object(service, "send_to_wechat", return_value=True) as mock_wechat:
            result = service.send_with_results("content", route_type="report")

        self.assertTrue(result.dispatched)
        self.assertTrue(result.success)
        self.assertEqual([item.channel for item in result.channel_results], ["__context__"])
        mock_telegram.assert_called_once_with("content", chat_id="100200300")
        mock_wechat.assert_not_called()

    @mock.patch("src.notification.get_config")
    def test_feishu_webhook_still_sends_without_source_context(self, mock_get_config: mock.MagicMock):
        cfg = _make_config(
            feishu_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test-token",
            feishu_app_id="cli_test",
            feishu_app_secret="app-secret",
        )
        mock_get_config.return_value = cfg
        service = NotificationService()

        with mock.patch.object(service, "send_to_feishu", return_value=True) as mock_webhook:
            result = service.send_with_results("content", route_type="report")

        self.assertTrue(result.dispatched)
        self.assertTrue(result.success)
        self.assertEqual([item.channel for item in result.channel_results], ["feishu"])
        mock_webhook.assert_called_once_with("content")

    @mock.patch("src.notification.get_config")
    def test_feishu_send_as_file_route_report_calls_send_feishu_file(self, mock_get_config):
        """When FEISHU_SEND_AS_FILE=true and route_type=report, use file sending."""
        cfg = _make_config(
            feishu_webhook_url="https://feishu.example/hook",
            feishu_send_as_file=True,
        )
        mock_get_config.return_value = cfg
        service = NotificationService()
        with mock.patch.object(service, "send_feishu_file", return_value=True) as mock_file, \
             mock.patch.object(service, "save_report_to_file", return_value="/tmp/report.md") as mock_save:
            result = service.send_with_results("report content", route_type="report")
        self.assertTrue(result.success)
        mock_file.assert_called_once()
        mock_save.assert_called_once_with("report content", filename=mock.ANY)

    @mock.patch("src.notification.get_config")
    def test_feishu_send_as_file_route_report_strips_hidden_metadata_before_save(self, mock_get_config):
        cfg = _make_config(
            feishu_webhook_url="https://feishu.example/hook",
            feishu_send_as_file=True,
        )
        mock_get_config.return_value = cfg
        service = NotificationService()
        content = "[dsa-market-region]: # (cn)\n\n# 市场复盘\n\n正文"

        with mock.patch.object(service, "send_feishu_file", return_value=True), \
             mock.patch.object(service, "save_report_to_file", return_value="/tmp/report.md") as mock_save:
            result = service.send_with_results(content, route_type="report")

        self.assertTrue(result.success)
        saved_content = mock_save.call_args.args[0]
        self.assertNotIn("[dsa-market-region]", saved_content)
        self.assertIn("# 市场复盘", saved_content)

    @mock.patch("src.notification.get_config")
    def test_feishu_send_as_file_route_alert_calls_send_to_feishu(self, mock_get_config):
        """When FEISHU_SEND_AS_FILE=true but route_type=alert, use text sending."""
        cfg = _make_config(
            feishu_webhook_url="https://feishu.example/hook",
            feishu_send_as_file=True,
        )
        mock_get_config.return_value = cfg
        service = NotificationService()
        with mock.patch.object(service, "send_to_feishu", return_value=True) as mock_text, \
             mock.patch.object(service, "save_report_to_file") as mock_save:
            result = service.send_with_results("alert content", route_type="alert")
        self.assertTrue(result.success)
        mock_text.assert_called_once_with("alert content")
        mock_save.assert_not_called()

    @mock.patch("src.notification.get_config")
    def test_feishu_send_as_file_route_none_uses_text(self, mock_get_config):
        """When FEISHU_SEND_AS_FILE=true and route_type=None, use text (not file)."""
        cfg = _make_config(
            feishu_webhook_url="https://feishu.example/hook",
            feishu_send_as_file=True,
        )
        mock_get_config.return_value = cfg
        service = NotificationService()
        with mock.patch.object(service, "send_to_feishu", return_value=True) as mock_text, \
             mock.patch.object(service, "save_report_to_file") as mock_save:
            result = service.send_with_results("report content")
        self.assertTrue(result.success)
        mock_text.assert_called_once_with("report content")
        mock_save.assert_not_called()

    @mock.patch("src.notification.get_config")
    def test_feishu_send_as_file_false_uses_text_even_for_report(self, mock_get_config):
        """When FEISHU_SEND_AS_FILE=false (default), report still uses text."""
        cfg = _make_config(
            feishu_webhook_url="https://feishu.example/hook",
            feishu_send_as_file=False,
        )
        mock_get_config.return_value = cfg
        service = NotificationService()
        with mock.patch.object(service, "send_to_feishu", return_value=True) as mock_text, \
             mock.patch.object(service, "save_report_to_file") as mock_save:
            result = service.send_with_results("report content", route_type="report")
        self.assertTrue(result.success)
        mock_text.assert_called_once_with("report content")
        mock_save.assert_not_called()

    @mock.patch("src.notification.get_config")
    def test_feishu_send_as_file_alert_does_not_leak_into_other_channels(self, mock_get_config):
        """FEISHU_SEND_AS_FILE only affects Feishu, not other channels."""
        cfg = _make_config(
            feishu_webhook_url="https://feishu.example/hook",
            custom_webhook_urls=["https://example.com/hook"],
            feishu_send_as_file=True,
        )
        mock_get_config.return_value = cfg
        service = NotificationService()
        with mock.patch.object(service, "send_feishu_file", return_value=True) as mock_file, \
             mock.patch.object(service, "send_to_custom", return_value=True) as mock_custom, \
             mock.patch.object(service, "save_report_to_file", return_value="/tmp/report.md"):
            result = service.send_with_results("content", route_type="report")
        self.assertTrue(result.success)
        mock_file.assert_called_once()
        mock_custom.assert_called_once_with("content")

    @mock.patch("src.notification.get_config")
    def test_feishu_send_as_file_system_error_uses_text(self, mock_get_config):
        """FEISHU_SEND_AS_FILE does not activate for system_error routes."""
        cfg = _make_config(
            feishu_webhook_url="https://feishu.example/hook",
            feishu_send_as_file=True,
        )
        mock_get_config.return_value = cfg
        service = NotificationService()
        with mock.patch.object(service, "send_to_feishu", return_value=True) as mock_text, \
             mock.patch.object(service, "save_report_to_file") as mock_save:
            result = service.send_with_results("error", route_type="system_error")
        self.assertTrue(result.success)
        mock_text.assert_called_once_with("error")
        mock_save.assert_not_called()

    @mock.patch("src.notification.get_config")
    def test_send_dedup_suppresses_static_channels_after_success(self, mock_get_config: mock.MagicMock):
        cfg = _make_config(
            custom_webhook_urls=["https://example.com/webhook"],
            notification_dedup_ttl_seconds=60,
        )
        mock_get_config.return_value = cfg

        service = NotificationService()

        with mock.patch.object(service, "send_to_custom", return_value=True) as mock_custom:
            self.assertTrue(service.send("content at 12:00", route_type="report", dedup_key="report:aggregate:simple:600519"))
            self.assertFalse(service.send("content at 12:01", route_type="report", dedup_key="report:aggregate:simple:600519"))

        mock_custom.assert_called_once_with("content at 12:00")

    @mock.patch("src.notification.get_config")
    def test_send_releases_noise_reservation_when_static_channels_fail(self, mock_get_config: mock.MagicMock):
        cfg = _make_config(
            custom_webhook_urls=["https://example.com/webhook"],
            notification_dedup_ttl_seconds=60,
        )
        mock_get_config.return_value = cfg

        service = NotificationService()

        with mock.patch.object(service, "send_to_custom", side_effect=[False, True]) as mock_custom:
            self.assertFalse(
                service.send(
                    "content at 12:00",
                    route_type="report",
                    dedup_key="report:aggregate:simple:600519",
                )
            )
            self.assertTrue(
                service.send(
                    "content at 12:01",
                    route_type="report",
                    dedup_key="report:aggregate:simple:600519",
                )
            )

        self.assertEqual(mock_custom.call_count, 2)

    @mock.patch("src.notification.get_config")
    def test_send_to_context_is_not_limited_by_noise_controls(self, mock_get_config: mock.MagicMock):
        cfg = _make_config(
            custom_webhook_urls=["https://example.com/webhook"],
            notification_dedup_ttl_seconds=60,
        )
        mock_get_config.return_value = cfg

        service = NotificationService()

        with mock.patch.object(service, "send_to_context", return_value=True) as mock_context, \
             mock.patch.object(service, "send_to_custom", return_value=True) as mock_custom:
            self.assertTrue(service.send("content at 12:00", route_type="report", dedup_key="report:aggregate:simple:600519"))
            self.assertTrue(service.send("content at 12:01", route_type="report", dedup_key="report:aggregate:simple:600519"))

        self.assertEqual(mock_context.call_count, 2)
        mock_custom.assert_called_once_with("content at 12:00")

    @mock.patch("src.notification.get_config")
    def test_noise_check_failure_does_not_block_static_send(self, mock_get_config: mock.MagicMock):
        cfg = _make_config(custom_webhook_urls=["https://example.com/webhook"])
        mock_get_config.return_value = cfg

        service = NotificationService()

        with mock.patch("src.notification_noise._evaluate_notification_noise", side_effect=RuntimeError("boom")), \
             mock.patch.object(service, "send_to_custom", return_value=True) as mock_custom:
            ok = service.send("content", route_type="report")

        self.assertTrue(ok)
        mock_custom.assert_called_once_with("content")

    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_discord_via_notification_service_with_webhook(
        self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(discord_webhook_url="https://discord.example/webhook")
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(204)

        service = NotificationService()
        self.assertIn(NotificationChannel.DISCORD, service.get_available_channels())

        ok = service.send("discord content")

        self.assertTrue(ok)
        mock_post.assert_called_once()

    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_discord_via_notification_service_with_bot(
        self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(discord_bot_token="TOKEN", discord_main_channel_id="123")
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200)

        service = NotificationService()
        self.assertIn(NotificationChannel.DISCORD, service.get_available_channels())

        ok = service.send("discord content")

        self.assertTrue(ok)
        mock_post.assert_called_once()
        
    @mock.patch("src.notification.get_config")
    @mock.patch("src.notification_sender.discord_sender.time.sleep", return_value=None)
    @mock.patch("requests.post")
    def test_send_to_discord_via_notification_service_with_bot_requires_chunking(
        self,
        mock_post: mock.MagicMock,
        _mock_sleep: mock.MagicMock,
        mock_get_config: mock.MagicMock,
    ):
        cfg = _make_config(
            discord_bot_token="TOKEN",
            discord_main_channel_id="123",
            discord_max_words=2000,
        )
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200)

        service = NotificationService()
        self.assertIn(NotificationChannel.DISCORD, service.get_available_channels())

        ok = service.send("A" * 6000)

        self.assertTrue(ok)
        self.assertAlmostEqual(mock_post.call_count, 4, delta=1)


class TestNotificationServiceReportGeneration(unittest.TestCase):
    """报告生成与选路相关测试。"""

    @staticmethod
    def _source_result(
        code: str,
        name: str,
        score: int,
        data_sources: Optional[str],
    ) -> AnalysisResult:
        result = AnalysisResult(
            code=code,
            name=name,
            sentiment_score=score,
            trend_prediction="震荡",
            operation_advice="观望",
            analysis_summary=f"{name} summary",
            report_language="zh",
            data_sources=data_sources or "",
        )
        if data_sources is None:
            setattr(result, "data_sources", None)
        return result

    @mock.patch("src.notification.get_config")
    def test_market_snapshot_source_names_in_report_renderers(self, mock_get_config):
        """Known sources without Korean names must not abort report generation."""
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        renderers = {
            "daily": lambda result: service.generate_daily_report([result]),
            "dashboard": lambda result: service.generate_dashboard_report([result]),
            "single_stock": service.generate_single_stock_report,
        }
        for source, names in service._SOURCE_DISPLAY_NAMES.items():
            for language, expected in (("zh", names["zh"]), ("en", names["en"]), ("ko", names["en"])):
                result = self._source_result("AAPL", "Apple", 50, source)
                result.report_language = language
                result.market_snapshot = {"price": 100, "source": source}
                for renderer, render in renderers.items():
                    with self.subTest(source=source, language=language, renderer=renderer):
                        self.assertIn(f"| {expected} |", render(result))

    @mock.patch("src.notification.get_config")
    def test_market_snapshot_unknown_source_is_preserved(self, mock_get_config):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        for source, expected in (("custom_source", "custom_source"), (None, "N/A")):
            result = self._source_result("AAPL", "Apple", 50, source)
            result.report_language = "ko"
            result.market_snapshot = {"price": 100, "source": source}
            with self.subTest(source=source):
                self.assertIn(f"| {expected} |", service.generate_single_stock_report(result))

    def test_signal_metadata_uses_resolved_eight_state_action(self):
        service = NotificationService()
        cases = [
            ("avoid", "Avoid", 90, ("Avoid", "🟡", "hold")),
            ("add", "Add", 50, ("Add", "🟢", "buy")),
            ("alert", "Alert", 85, ("Alert", "🔴", "sell")),
        ]

        for action, action_label, score, expected in cases:
            with self.subTest(action=action):
                result = AnalysisResult(
                    code="AAPL",
                    name="Apple",
                    sentiment_score=score,
                    trend_prediction="Neutral",
                    operation_advice="Hold",
                    report_language="en",
                    action=action,
                    action_label=action_label,
                )

                self.assertEqual(service._get_signal_level(result), expected)

    def test_build_stock_summary_uses_resolved_eight_state_action(self):
        summary = NotificationBuilder.build_stock_summary(
            [
                AnalysisResult(
                    code="AVOID",
                    name="Avoid Corp",
                    sentiment_score=90,
                    trend_prediction="Neutral",
                    operation_advice="Avoid",
                    report_language="en",
                    action="avoid",
                    action_label="Avoid",
                ),
                AnalysisResult(
                    code="ALERT",
                    name="Alert Corp",
                    sentiment_score=85,
                    trend_prediction="Neutral",
                    operation_advice="Alert",
                    report_language="en",
                    action="alert",
                    action_label="Alert",
                ),
                AnalysisResult(
                    code="ADD",
                    name="Add Corp",
                    sentiment_score=50,
                    trend_prediction="Neutral",
                    operation_advice="Add",
                    report_language="en",
                    action="add",
                    action_label="Add",
                ),
            ]
        )

        self.assertIn("🟡 Avoid Corp(AVOID): Avoid | Score 90", summary)
        self.assertIn("🔴 Alert Corp(ALERT): Alert | Score 85", summary)
        self.assertIn("🟢 Add Corp(ADD): Add | Score 50", summary)
        self.assertNotIn("Buy | Score 50", summary)
        self.assertNotIn("Strong Buy", summary)

    @mock.patch("src.notification.get_config")
    def test_report_rows_and_summary_use_same_score_aligned_action(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="AAPL",
            name="Apple",
            sentiment_score=72,
            trend_prediction="Bullish",
            operation_advice="Hold",
            decision_type="hold",
            report_language="en",
        )

        out = service.generate_brief_report([result], report_date="2026-07-11")

        self.assertIn("🟢1 🟡0 🔴0", out)
        self.assertIn("Buy | Score 72", out)
        self.assertNotIn("Hold | Score 72", out)

    @mock.patch("src.notification.get_config")
    def test_generate_aggregate_report_routes_by_report_type(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config()
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        )

        with mock.patch.object(service, "generate_dashboard_report", return_value="dashboard") as mock_dashboard, mock.patch.object(
            service, "generate_brief_report", return_value="brief"
        ) as mock_brief:
            self.assertEqual(service.generate_aggregate_report([result], "simple"), "dashboard")
            self.assertEqual(service.generate_aggregate_report([result], "full"), "dashboard")
            self.assertEqual(service.generate_aggregate_report([result], "detailed"), "dashboard")
            self.assertEqual(service.generate_aggregate_report([result], "brief"), "brief")

        self.assertEqual(mock_dashboard.call_count, 3)
        mock_brief.assert_called_once()

    @mock.patch("src.notification.get_config")
    def test_dashboard_sources_are_isolated_in_builtin_and_template_renderers(
        self, mock_get_config: mock.MagicMock
    ):
        alpha = self._source_result("AAA", "Alpha", 80, "agent:a,daily:AlphaFetcher")
        empty = self._source_result("NONE", "NoSource", 70, None)
        beta = self._source_result("BBB", "Beta", 60, "agent:b,daily:BetaFetcher")

        for renderer_enabled in (False, True):
            with self.subTest(renderer_enabled=renderer_enabled):
                mock_get_config.return_value = _make_config(
                    report_renderer_enabled=renderer_enabled
                )
                service = NotificationService()
                out = service.generate_dashboard_report(
                    [beta, empty, alpha], report_date="2026-08-27"
                )

                alpha_start = out.index("Alpha (AAA)")
                empty_start = out.index("NoSource (NONE)")
                beta_start = out.index("Beta (BBB)")
                alpha_block = out[alpha_start:empty_start]
                empty_block = out[empty_start:beta_start]
                beta_block = out[beta_start:]

                self.assertIn("agent:a,daily:AlphaFetcher", alpha_block)
                self.assertNotIn("daily:BetaFetcher", alpha_block)
                self.assertNotIn("数据来源", empty_block)
                self.assertIn("agent:b,daily:BetaFetcher", beta_block)
                self.assertNotIn("daily:AlphaFetcher", beta_block)
                self.assertEqual(out.count("agent:a,daily:AlphaFetcher"), 1)
                self.assertEqual(out.count("agent:b,daily:BetaFetcher"), 1)
                if not renderer_enabled:
                    self.assertIn(
                        "agent:a,daily:AlphaFetcher*\n\n---",
                        alpha_block,
                    )

    @mock.patch("src.notification.get_config")
    def test_brief_sources_are_isolated_in_builtin_and_template_renderers(
        self, mock_get_config: mock.MagicMock
    ):
        alpha = self._source_result("AAA", "Alpha", 80, "daily:AlphaFetcher")
        empty = self._source_result("NONE", "NoSource", 70, "")
        beta = self._source_result("BBB", "Beta", 60, "daily:BetaFetcher")

        for renderer_enabled in (False, True):
            with self.subTest(renderer_enabled=renderer_enabled):
                mock_get_config.return_value = _make_config(
                    report_renderer_enabled=renderer_enabled
                )
                service = NotificationService()
                out = service.generate_brief_report(
                    [beta, empty, alpha], report_date="2026-08-27"
                )

                alpha_start = out.index("**Alpha(AAA)**")
                empty_start = out.index("**NoSource(NONE)**")
                beta_start = out.index("**Beta(BBB)**")
                alpha_block = out[alpha_start:empty_start]
                empty_block = out[empty_start:beta_start]
                beta_block = out[beta_start:]

                self.assertIn("daily:AlphaFetcher", alpha_block)
                self.assertNotIn("daily:BetaFetcher", alpha_block)
                self.assertNotIn("数据来源", empty_block)
                self.assertIn("daily:BetaFetcher", beta_block)
                self.assertNotIn("daily:AlphaFetcher", beta_block)
                self.assertEqual(out.count("daily:AlphaFetcher"), 1)
                self.assertEqual(out.count("daily:BetaFetcher"), 1)

    @mock.patch("src.notification.get_config")
    def test_dashboard_summary_only_keeps_sources_without_restoring_details(
        self, mock_get_config: mock.MagicMock
    ):
        result = self._source_result("AAA", "Alpha", 80, "daily:AlphaFetcher")
        result.dashboard = {
            "core_conclusion": {"one_sentence": "summary-only conclusion"},
            "battle_plan": {"entry_plan": "detail-only plan"},
        }

        for renderer_enabled in (False, True):
            with self.subTest(renderer_enabled=renderer_enabled):
                mock_get_config.return_value = _make_config(
                    report_renderer_enabled=renderer_enabled
                )
                service = NotificationService()
                service._report_summary_only = True
                out = service.generate_dashboard_report(
                    [result], report_date="2026-08-27"
                )

                self.assertEqual(out.count("daily:AlphaFetcher"), 1)
                self.assertNotIn("核心结论", out)
                self.assertNotIn("detail-only plan", out)

    @mock.patch("src.notification.get_config")
    def test_empty_template_output_falls_back_to_source_aware_reports(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=True)
        result = self._source_result("AAA", "Alpha", 80, "daily:AlphaFetcher")
        service = NotificationService()

        with mock.patch("src.services.report_renderer.render", return_value=None) as render:
            dashboard = service.generate_dashboard_report(
                [result], report_date="2026-08-27"
            )
            brief = service.generate_brief_report([result], report_date="2026-08-27")

        self.assertEqual(render.call_count, 2)
        self.assertEqual(dashboard.count("daily:AlphaFetcher"), 1)
        self.assertEqual(brief.count("daily:AlphaFetcher"), 1)
        self.assertIn("*📋 数据来源：daily:AlphaFetcher*", dashboard)
        self.assertIn("*📋 数据来源：daily:AlphaFetcher*", brief)

    @mock.patch("src.notification.get_config")
    def test_source_labels_render_in_all_supported_languages(
        self, mock_get_config: mock.MagicMock
    ):
        labels_by_language = {
            "zh": "数据来源",
            "en": "Data Sources",
            "ko": "데이터 출처",
        }
        for language, expected_label in labels_by_language.items():
            for renderer_enabled in (False, True):
                for report_type in ("simple", "brief"):
                    with self.subTest(
                        language=language,
                        renderer_enabled=renderer_enabled,
                        report_type=report_type,
                    ):
                        mock_get_config.return_value = _make_config(
                            report_renderer_enabled=renderer_enabled
                        )
                        service = NotificationService()
                        result = self._source_result(
                            "AAA", "Alpha", 80, "daily:AlphaFetcher"
                        )
                        result.report_language = language

                        out = service.generate_aggregate_report(
                            [result], report_type, report_date="2026-08-27"
                        )

                        self.assertIn(
                            f"*📋 {expected_label}：daily:AlphaFetcher*",
                            out,
                        )

    @mock.patch("src.notification.get_config")
    def test_reports_omit_source_label_when_data_sources_are_missing(
        self, mock_get_config: mock.MagicMock
    ):
        for data_sources in (None, "", "   "):
            for renderer_enabled in (False, True):
                for report_type in ("simple", "brief"):
                    with self.subTest(
                        data_sources=data_sources,
                        renderer_enabled=renderer_enabled,
                        report_type=report_type,
                    ):
                        mock_get_config.return_value = _make_config(
                            report_renderer_enabled=renderer_enabled
                        )
                        service = NotificationService()
                        result = self._source_result(
                            "AAA", "Alpha", 80, data_sources
                        )

                        out = service.generate_aggregate_report(
                            [result], report_type, report_date="2026-08-27"
                        )

                        self.assertNotIn("数据来源", out)

    @mock.patch("src.notification.get_config")
    def test_generate_daily_report_keeps_existing_source_line(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = self._source_result(
            "AAA", "Alpha", 80, "agent:a,daily:AlphaFetcher"
        )

        out = service.generate_daily_report([result], report_date="2026-08-27")

        self.assertEqual(
            out.count("*📋 数据来源：agent:a,daily:AlphaFetcher*"),
            1,
        )

    @mock.patch("src.notification.get_config")
    def test_generate_single_stock_report_keeps_legacy_simple_format(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config(report_renderer_enabled=True)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        )

        with mock.patch("src.services.report_renderer.render") as mock_render:
            out = service.generate_single_stock_report(result)

        mock_render.assert_not_called()
        self.assertIn("贵州茅台", out)
        self.assertIn("600519", out)

    @mock.patch("src.notification.get_config")
    def test_generate_brief_report_shows_model_by_default(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
            model_used="gemini/gemini-2.5-flash",
        )

        out = service.generate_brief_report([result], report_date="2026-02-01")

        self.assertIn("*分析模型: gemini/gemini-2.5-flash*", out)

    @mock.patch("src.notification.get_config")
    def test_generate_dashboard_report_shows_model_by_default(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
            model_used="gemini/gemini-2.5-flash",
        )

        out = service.generate_dashboard_report([result], report_date="2026-02-01")

        self.assertIn("*分析模型：gemini/gemini-2.5-flash*", out)

    @mock.patch("src.notification.get_config")
    def test_generate_dashboard_report_shows_phase_decision_in_default_renderer(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="等待确认",
            dashboard={
                "core_conclusion": {"one_sentence": "等待确认"},
                "phase_decision": {
                    "action_window": "盘中跟踪",
                    "immediate_action": "等待确认",
                    "watch_conditions": ["放量突破"],
                    "next_check_time": "14:30",
                    "confidence_reason": "数据质量可用",
                    "data_limitations": ["quote: stale"],
                },
            },
        )

        out = service.generate_dashboard_report([result], report_date="2026-02-01")

        self.assertIn("盘中决策护栏", out)
        self.assertIn("盘中跟踪", out)
        self.assertIn("等待确认", out)
        self.assertIn("放量突破", out)
        self.assertIn("quote: stale", out)

    @mock.patch("src.notification.get_config")
    def test_generate_dashboard_report_skips_context_only_phase_decision_default_renderer(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="等待确认",
            dashboard={
                "core_conclusion": {"one_sentence": "等待确认"},
                "phase_decision": {
                    "phase_context": {"phase": "intraday", "market": "cn"},
                    "watch_conditions": [],
                    "data_limitations": [],
                },
            },
        )

        out = service.generate_dashboard_report([result], report_date="2026-02-01")

        self.assertNotIn("盘中决策护栏", out)

    @mock.patch("src.notification.get_config")
    def test_generate_dashboard_report_omits_decision_signal_excerpt_fallback(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = _attach_decision_signal_summary(AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        ))

        out = service.generate_dashboard_report([result], report_date="2026-02-01")

        self.assertNotIn("AI 决策信号", out)
        self.assertNotIn("理由: 技术面走弱", out)

    @mock.patch("src.notification.get_config")
    def test_generate_daily_report_omits_decision_signal_excerpt_fallback(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        result = _attach_decision_signal_summary(AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        ))

        for summary_only in (True, False):
            service = NotificationService()
            service._report_summary_only = summary_only
            out = service.generate_daily_report([result], report_date="2026-02-01")
            self.assertNotIn("AI 决策信号", out)
            self.assertNotIn("理由: 技术面走弱", out)

    @mock.patch("src.notification.get_config")
    def test_generate_wechat_dashboard_omits_decision_signal_excerpt_fallback(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        result = _attach_decision_signal_summary(AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        ))

        for summary_only in (True, False):
            service = NotificationService()
            service._report_summary_only = summary_only
            out = service.generate_wechat_dashboard([result])
            self.assertNotIn("AI 决策信号", out)
            self.assertNotIn("理由: 技术面走弱", out)

    @mock.patch("src.notification.get_config")
    def test_strategy_synthesis_legacy_shapes_are_safe_in_fallback_reports(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()

        for malformed in ("bad-shape", ["bad-shape"], 42, True):
            result = AnalysisResult(
                code="600519",
                name="贵州茅台",
                sentiment_score=50,
                trend_prediction="震荡",
                operation_advice="观望",
                report_language="zh",
                dashboard={
                    "core_conclusion": {"one_sentence": "测试"},
                    "intelligence": {},
                    "battle_plan": {},
                    "strategy_synthesis": malformed,
                },
            )

            markdown = service.generate_dashboard_report([result], report_date="2026-07-19")
            wechat = service.generate_wechat_dashboard([result])

            self.assertNotIn("多策略综合", markdown)
            self.assertNotIn("多策略综合", wechat)

        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=50,
            trend_prediction="震荡",
            operation_advice="观望",
            report_language="zh",
            dashboard={
                "core_conclusion": {"one_sentence": "测试"},
                "intelligence": {},
                "battle_plan": {},
                "strategy_synthesis": {
                    "final_signal": "hold",
                    "consensus_level": "insufficient",
                    "conflict_severity": "none",
                    "conflict_count": 0,
                    "supporting_skills": "bad-shape",
                    "opposing_skills": ["bad-shape"],
                    "conflicts": "bad-shape",
                    "summary_params": {"invalid_opinion_count": "3"},
                },
            },
        )

        markdown = service.generate_dashboard_report([result], report_date="2026-07-19")
        wechat = service.generate_wechat_dashboard([result])

        self.assertIn("另有 3 个策略解析失败", markdown)
        self.assertIn("另有 3 个策略解析失败", wechat)

    @mock.patch("src.notification.get_config")
    def test_generate_wechat_summary_omits_decision_signal_excerpt(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = _attach_decision_signal_summary(AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        ))

        out = service.generate_wechat_summary([result])

        self.assertNotIn("AI 决策信号", out)
        self.assertNotIn("动作: 卖出", out)

    @mock.patch("src.notification.get_config")
    def test_generate_dashboard_report_omits_decision_signal_excerpt_with_renderer(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=True)
        service = NotificationService()
        result = _attach_decision_signal_summary(AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        ))

        out = service.generate_dashboard_report([result], report_date="2026-02-01")

        self.assertNotIn("AI 决策信号", out)
        self.assertNotIn("理由: 技术面走弱", out)

    @mock.patch("src.notification.get_config")
    def test_aggregate_reports_show_compact_market_status_only(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        )
        result.market_phase_summary = {
            "phase": "intraday",
            "market": "cn",
            "trigger_source": "portfolio",
            "is_partial_bar": True,
        }
        result.analysis_context_pack_overview = {
            "data_quality": {
                "level": "limited",
                "limitations": ["quote: stale", "news: missing", "portfolio_context: hidden"],
            }
        }
        result.raw_response = "raw context pack and prompt should not appear"

        out = service.generate_brief_report([result], report_date="2026-02-01")

        self.assertIn("市场状态：A股 · 盘中", out)
        self.assertNotIn("阶段：intraday", out)
        self.assertNotIn("触发来源：portfolio", out)
        self.assertNotIn("盘中数据提示", out)
        self.assertNotIn("数据质量: limited", out)
        self.assertNotIn("限制: quote: stale", out)
        self.assertNotIn("限制: news: missing", out)
        self.assertNotIn("portfolio_context: hidden", out)
        self.assertNotIn("raw context pack", out)
        self.assertNotIn("prompt", out.lower())

    @mock.patch("src.notification.get_config")
    def test_template_dashboard_report_uses_single_market_status_line(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config(report_renderer_enabled=True)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        )
        result.market_phase_summary = {
            "phase": "postmarket",
            "market": "cn",
            "trigger_source": "cli",
        }
        result.analysis_context_pack_overview = {
            "data_quality": {
                "level": "good",
                "limitations": ["technical: partial"],
            }
        }

        out = service.generate_dashboard_report([result], report_date="2026-02-01")

        self.assertIn("市场状态：A股 · 盘后", out)
        self.assertEqual(out.count("市场状态："), 1)
        self.assertNotIn("阶段：postmarket", out)
        self.assertNotIn("触发来源：cli", out)
        self.assertNotIn("数据质量: good", out)
        self.assertNotIn("technical: partial", out)

    @mock.patch("src.notification.get_config")
    def test_generated_reports_skip_phase_pack_excerpt_when_summary_missing(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        )

        out = service.generate_brief_report([result], report_date="2026-02-01")

        self.assertNotIn("摘要来源", out)
        self.assertNotIn("评估器快照", out)

    @mock.patch("src.notification.get_config")
    def test_generate_dashboard_report_collapses_unavailable_chip_structure(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
            dashboard={
                "data_perspective": {
                    "chip_structure": {
                        "profit_ratio": "数据缺失，无法判断",
                        "avg_cost": "数据缺失，无法判断",
                        "concentration": "数据缺失，无法判断",
                        "chip_health": "数据缺失，无法判断",
                    }
                }
            },
        )

        out = service.generate_dashboard_report([result], report_date="2026-02-01")

        self.assertIn("**筹码**: 筹码分布未启用或数据源暂不可用，未纳入筹码判断。", out)
        self.assertEqual(out.count("数据缺失，无法判断"), 0)

    @mock.patch("src.notification.get_config")
    def test_generate_reports_hide_model_when_disabled(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config(
            report_renderer_enabled=False,
            report_show_llm_model=False,
        )
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
            model_used="gemini/gemini-2.5-flash",
        )

        dashboard = service.generate_dashboard_report([result], report_date="2026-02-01")
        single = service.generate_single_stock_report(result)

        self.assertNotIn("分析模型", dashboard)
        self.assertNotIn("gemini/gemini-2.5-flash", dashboard)
        self.assertNotIn("分析模型", single)
        self.assertNotIn("gemini/gemini-2.5-flash", single)

    @mock.patch("src.notification.get_config")
    def test_generate_dashboard_report_localizes_english_fallback(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False, report_language="en")
        service = NotificationService()
        result = AnalysisResult(
            code="AAPL",
            name="Apple",
            sentiment_score=78,
            trend_prediction="Bullish",
            operation_advice="Buy",
            analysis_summary="Momentum remains constructive.",
            decision_type="buy",
            report_language="en",
            dashboard={
                "core_conclusion": {
                    "one_sentence": "Favor buying on pullbacks.",
                    "position_advice": {
                        "no_position": "Open a starter position.",
                        "has_position": "Hold and trail the stop.",
                    },
                },
                "battle_plan": {
                    "sniper_points": {
                        "ideal_buy": "180-182",
                        "stop_loss": "172",
                        "take_profit": "195",
                    }
                },
            },
        )

        out = service.generate_dashboard_report([result], report_date="2026-03-18")

        self.assertIn("Decision Dashboard", out)
        self.assertIn("Summary", out)
        self.assertIn("Action Levels", out)
        self.assertIn("Buy", out)

    @mock.patch("src.notification.get_config")
    def test_generate_dashboard_report_localizes_english_no_dashboard_fallback(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False, report_language="en")
        service = NotificationService()
        result = AnalysisResult(
            code="AAPL",
            name="Apple",
            sentiment_score=61,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="Wait for confirmation.",
            report_language="en",
            buy_reason="Momentum remains constructive.",
            risk_warning="Watch for a failed breakout.",
            ma_analysis="Price remains above MA20.",
            volume_analysis="Volume is steady.",
            news_summary="Product cycle remains supportive.",
        )

        out = service.generate_dashboard_report([result], report_date="2026-03-19")

        self.assertIn("Rationale", out)
        self.assertIn("Risk Warning", out)
        self.assertIn("Technicals", out)
        self.assertIn("Moving Averages", out)
        self.assertIn("Volume", out)
        self.assertIn("News Flow", out)
        self.assertNotIn("操作理由", out)
        self.assertNotIn("风险提示", out)
        self.assertNotIn("技术面", out)
        self.assertNotIn("消息面", out)

    @mock.patch("src.notification.get_config")
    def test_generate_single_stock_report_aligns_english_fallback_with_score(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False, report_language="en")
        service = NotificationService()
        result = AnalysisResult(
            code="AAPL",
            name="Apple",
            sentiment_score=65,
            trend_prediction="Sideways",
            operation_advice="Hold",
            analysis_summary="Wait for a cleaner breakout.",
            report_language="en",
            dashboard={
                "core_conclusion": {"one_sentence": "Wait for confirmation."},
                "battle_plan": {
                    "sniper_points": {
                        "ideal_buy": "190",
                        "stop_loss": "182",
                        "take_profit": "205",
                    }
                },
            },
        )

        out = service.generate_single_stock_report(result)

        self.assertIn("Core Conclusion", out)
        self.assertIn("Action Levels", out)
        self.assertIn("Buy", out)

    @mock.patch("src.notification.get_config")
    def test_single_stock_share_image_reads_trend_from_generated_report(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="回调到支撑区可分批关注。",
            dashboard={
                "core_conclusion": {"one_sentence": "回调到支撑区可分批关注。"},
                "battle_plan": {
                    "sniper_points": {
                        "ideal_buy": "1420-1450",
                        "stop_loss": "1350",
                        "take_profit": "1580",
                    }
                },
            },
        )

        markdown = service.generate_single_stock_report(result)
        html = build_share_image_html(markdown, generated_on=date(2026, 7, 31))

        self.assertIn('class="signal-trend positive"', html)
        self.assertIn(">看多<", html)
        self.assertIn("个股决策卡", html)

    @mock.patch("src.notification.get_config")
    def test_dashboard_share_image_reads_chinese_volume_line_from_generated_report(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健持有。",
            dashboard={
                "core_conclusion": {"one_sentence": "稳健持有。"},
                "data_perspective": {
                    "trend_status": {
                        "ma_alignment": "多头排列",
                        "is_bullish": True,
                        "trend_score": 78,
                    },
                    "price_position": {
                        "current_price": "1450",
                        "ma5": "1442",
                        "ma10": "1430",
                        "ma20": "1408",
                        "bias_ma5": "0.55",
                        "bias_status": "偏强",
                        "support_level": "1420",
                        "resistance_level": "1490",
                    },
                    "volume_analysis": {
                        "volume_ratio": "1.35",
                        "volume_status": "放量",
                        "turnover_rate": "0.82",
                        "volume_meaning": "量能配合上攻",
                    },
                },
                "battle_plan": {
                    "sniper_points": {
                        "ideal_buy": "1420-1450",
                        "stop_loss": "1350",
                        "take_profit": "1580",
                    }
                },
            },
        )

        markdown = service.generate_dashboard_report([result], report_date="2026-07-31")
        html = build_share_image_html(markdown, generated_on=date(2026, 7, 31))

        self.assertIn("技术参考", html)
        self.assertIn(">量能<", html)
        self.assertIn("1.35", html)
        self.assertIn("0.82%", html)

    def _make_fundamental_context(self) -> dict:
        return {
            "earnings": {
                "status": "ok",
                "data": {
                    "financial_report": {
                        "report_date": "2024-09-30",
                        "revenue": 1_236_000_000_000.0,  # 1.236 万亿 -> 12360.00 亿元
                        "net_profit_parent": 60_800_000_000.0,
                        "operating_cash_flow": 72_500_000_000.0,
                        "roe": 22.45,
                    },
                    "dividend": {
                        "events": [
                            {
                                "event_date": "2024-06-26",
                                "ex_dividend_date": "2024-06-26",
                                "cash_dividend_per_share": 30.876,
                                "is_pre_tax": True,
                            }
                        ],
                        "ttm_event_count": 1,
                        "ttm_cash_dividend_per_share": 30.876,
                        "ttm_dividend_yield_pct": 1.85,
                    },
                },
            },
            "growth": {
                "status": "ok",
                "data": {
                    "revenue_yoy": 15.23,
                    "net_profit_yoy": 19.87,
                    "roe": 22.45,
                    "gross_margin": 91.55,
                },
            },
            "boards": {
                "status": "ok",
                "data": {
                    "top": [
                        {"name": "白酒", "change_pct": 3.42},
                        {"name": "食品饮料", "change_pct": 2.10},
                    ],
                    "bottom": [
                        {"name": "光伏设备", "change_pct": -2.65},
                    ],
                },
            },
            "concept_boards": {
                "status": "ok",
                "data": {
                    "top": [
                        {"name": "MSCI中国", "change_pct": 1.23},
                    ],
                    "bottom": [],
                },
            },
            "belong_boards": [
                {"name": "白酒", "code": "BK0596", "type": "行业"},
                {"name": "MSCI中国", "code": "BK0805", "type": "概念"},
            ],
        }

    @mock.patch("src.notification.get_config")
    def test_generate_single_stock_report_appends_fundamental_blocks(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        )
        result.fundamental_context = self._make_fundamental_context()

        out = service.generate_single_stock_report(result)

        # 财务摘要
        self.assertIn("财务摘要", out)
        self.assertIn("2024-09-30", out)
        self.assertIn("12360.00 亿元", out)
        self.assertIn("22.45%", out)
        self.assertIn("15.23%", out)
        self.assertIn("91.55%", out)
        # 股东回报
        self.assertIn("股东回报", out)
        self.assertIn("30.8760 元", out)
        self.assertIn("1.85%", out)
        self.assertIn("2024-06-26", out)
        # 关联板块（白酒带行业信号；MSCI中国 带概念信号）
        self.assertIn("关联板块", out)
        self.assertIn("白酒", out)
        self.assertIn("领涨", out)
        self.assertIn("+3.42%", out)
        self.assertIn("MSCI中国", out)
        self.assertIn("- 白酒 (行业板块 领涨 +3.42%)", out)
        self.assertIn("- MSCI中国 (概念板块 领涨 +1.23%)", out)
        self.assertIn("+1.23%", out)
        self.assertNotIn("| 板块 | 类型 | 板块表现 | 板块涨跌幅 |", out)

    @mock.patch("src.notification.get_config")
    def test_related_boards_uses_concept_rankings_for_concept_boards(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        )
        result.fundamental_context = {
            "boards": {"status": "ok", "data": {
                "top": [{"name": "白酒", "change_pct": 2.31}],
                "bottom": [],
            }},
            "concept_boards": {"status": "ok", "data": {
                "top": [],
                "bottom": [{"name": "白酒", "change_pct": -3.2}],
            }},
            "belong_boards": [{"name": "白酒", "type": "概念"}],
        }

        out = service.generate_single_stock_report(result)

        self.assertIn("关联板块", out)
        self.assertIn("- 白酒 (概念板块 领跌 -3.20%)", out)
        self.assertNotIn("| 白酒 | 概念 |", out)
        self.assertNotIn("+2.31%", out)

    @mock.patch("src.notification.get_config")
    def test_generate_single_stock_report_skips_fundamental_blocks_when_missing(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        )

        out = service.generate_single_stock_report(result)

        self.assertNotIn("财务摘要", out)
        self.assertNotIn("股东回报", out)
        self.assertNotIn("关联板块", out)

    @mock.patch("src.notification.get_config")
    def test_generate_single_stock_report_handles_partial_fundamental_context(
        self, mock_get_config: mock.MagicMock
    ):
        """Only dividend data present — render shareholder return, skip the other two."""
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        )
        result.fundamental_context = {
            "earnings": {
                "status": "partial",
                "data": {
                    "dividend": {
                        "events": [],
                        "ttm_event_count": 0,
                        "ttm_cash_dividend_per_share": 0.5,
                    }
                },
            },
        }

        out = service.generate_single_stock_report(result)

        self.assertNotIn("财务摘要", out)
        self.assertIn("股东回报", out)
        self.assertIn("0.5000 元", out)
        self.assertNotIn("关联板块", out)

    @mock.patch("src.notification.get_config")
    def test_generate_single_stock_report_uses_currency_for_us(
        self, mock_get_config: mock.MagicMock
    ):
        """USD currency on financial_report yields 亿美元 suffix instead of 亿元."""
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="AAPL",
            name="Apple Inc.",
            sentiment_score=64,
            trend_prediction="震荡",
            operation_advice="观望",
            analysis_summary="观望等待 AI 兑现节奏。",
        )
        result.fundamental_context = {
            "earnings": {
                "status": "ok",
                "data": {
                    "financial_report": {
                        "report_date": "2026-03-31",
                        "revenue": 1.11e11,
                        "net_profit_parent": 2.95e10,
                        "operating_cash_flow": 2.87e10,
                        "roe": 141.47,
                        "currency": "USD",
                    },
                    "dividend": {
                        "events": [{
                            "event_date": "2026-05-11",
                            "ex_dividend_date": "2026-05-11",
                            "cash_dividend_per_share": 0.27,
                            "is_pre_tax": True,
                        }],
                        "ttm_event_count": 4,
                        "ttm_cash_dividend_per_share": 1.05,
                        "ttm_dividend_yield_pct": 0.36,
                    },
                },
            },
            "growth": {"status": "ok", "data": {"revenue_yoy": 16.60, "roe": 141.47, "gross_margin": 47.86}},
            "belong_boards": [
                {"name": "Technology", "type": "行业"},
                {"name": "Consumer Electronics", "type": "概念"},
            ],
        }

        out = service.generate_single_stock_report(result)

        self.assertIn("财务摘要", out)
        self.assertIn("亿美元", out)
        self.assertNotIn("12360.00 亿元", out)
        # Sample expected formatted values
        self.assertIn("1110.00 亿美元", out)
        self.assertIn("141.47%", out)
        # Dividend per share also picks up currency suffix
        self.assertIn("1.0500 美元", out)
        # Sector + industry render as belong_boards
        self.assertIn("Technology", out)
        self.assertIn("Consumer Electronics", out)

    @mock.patch("src.notification.get_config")
    def test_related_boards_drops_signal_columns_when_no_sector_data(
        self, mock_get_config: mock.MagicMock
    ):
        """HK/US lack 板块涨跌榜 — drop status / change_pct columns entirely."""
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="AAPL",
            name="Apple Inc.",
            sentiment_score=64,
            trend_prediction="震荡",
            operation_advice="观望",
            analysis_summary="观望等待 AI 兑现节奏。",
        )
        result.fundamental_context = {
            "earnings": {"status": "ok", "data": {
                "financial_report": {
                    "report_date": "2026-03-31",
                    "revenue": 1.11e11,
                    "currency": "USD",
                },
            }},
            "growth": {"status": "ok", "data": {"revenue_yoy": 16.60}},
            "belong_boards": [
                {"name": "Technology", "type": "行业"},
                {"name": "Consumer Electronics", "type": "概念"},
            ],
        }

        out = service.generate_single_stock_report(result)

        self.assertIn("关联板块", out)
        self.assertIn("Technology / Consumer Electronics", out)
        self.assertIn("Technology", out)
        self.assertIn("Consumer Electronics", out)
        # When no sector ranking data is available, drop the 4-col layout.
        self.assertNotIn("板块表现", out)
        self.assertNotIn("板块涨跌幅", out)
        # And no table/type noise either.
        self.assertNotIn("| 板块 | 类型 |", out)
        self.assertNotIn("| -- | -- |", out)

    @mock.patch("src.notification.get_config")
    def test_related_boards_without_type_infers_concepts_and_keeps_unknowns(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        )
        result.fundamental_context = {
            "earnings": {"status": "ok", "data": {}},
            "growth": {"status": "ok", "data": {}},
            "belong_boards": [
                {"name": "白酒Ⅲ"},
                {"name": "白酒Ⅱ"},
                {"name": "食品饮料"},
                {"name": "贵州板块"},
                {"name": "酿酒概念"},
            ],
        }

        out = service.generate_single_stock_report(result)

        self.assertIn("关联板块", out)
        self.assertIn("白酒Ⅲ / 白酒Ⅱ / 食品饮料 / 贵州板块 / 酿酒概念", out)
        self.assertNotIn("| 板块 | 类型 |", out)
        self.assertNotIn("| 白酒Ⅲ | N/A |", out)

    @mock.patch("src.notification.get_config")
    def test_related_boards_renders_each_board_signal_without_placeholder(
        self, mock_get_config: mock.MagicMock
    ):
        """Rows without a matching change_pct stay as plain board entries."""
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        )
        result.fundamental_context = {
            "earnings": {"status": "ok", "data": {}},
            "growth": {"status": "ok", "data": {}},
            "boards": {"status": "ok", "data": {
                "top": [{"name": "白酒", "change_pct": 3.42}],
                "bottom": [],
            }},
            "belong_boards": [
                {"name": "白酒", "code": "BK0596", "type": "行业"},
                {"name": "MSCI中国", "code": "BK0805", "type": "概念"},
            ],
        }

        out = service.generate_single_stock_report(result)

        self.assertNotIn("板块表现", out)
        self.assertNotIn("板块涨跌幅", out)
        self.assertIn("领涨", out)
        self.assertIn("+3.42%", out)
        self.assertIn("- 白酒 (行业板块 领涨 +3.42%)", out)
        self.assertIn("MSCI中国", out)
        self.assertIn("- MSCI中国", out)
        self.assertNotIn("- MSCI中国 (", out)
        self.assertNotIn("| MSCI中国 | 概念 | -- | -- |", out)

    @mock.patch("src.notification.get_config")
    def test_related_boards_ignores_matching_signal_without_change_pct(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        )
        result.fundamental_context = {
            "earnings": {"status": "ok", "data": {}},
            "growth": {"status": "ok", "data": {}},
            "boards": {"status": "ok", "data": {
                "top": [{"name": "白酒"}],
                "bottom": [],
            }},
            "belong_boards": [
                {"name": "白酒", "code": "BK0596", "type": "行业"},
            ],
        }

        out = service.generate_single_stock_report(result)

        self.assertIn("关联板块", out)
        self.assertIn("白酒", out)
        self.assertNotIn("| 白酒 | 行业 |", out)
        self.assertNotIn("领涨", out)
        self.assertNotIn("板块涨跌幅", out)

    @mock.patch("src.notification.get_config")
    def test_generate_single_stock_report_uses_currency_for_hk(
        self, mock_get_config: mock.MagicMock
    ):
        """HK ADRs have financialCurrency=CNY but trade/pay dividends in HKD.

        The financial summary must render in 元 (CNY income statement) while
        dividends must render in 港元 — they are NOT the same currency on
        yfinance HK payloads, so the renderer must read each block's own
        ``currency`` field rather than assuming a single global currency.
        """
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="HK09988",
            name="阿里巴巴-W",
            sentiment_score=68,
            trend_prediction="看多",
            operation_advice="逢低买入",
            analysis_summary="云业务回正，回购持续。",
        )
        result.fundamental_context = {
            "earnings": {
                "status": "ok",
                "data": {
                    "financial_report": {
                        "report_date": "2026-03-31",
                        "revenue": 1.02e12,
                        "net_profit_parent": 1.04e11,
                        "operating_cash_flow": 3.6e10,
                        "roe": 9.22,
                        "currency": "CNY",
                    },
                    "dividend": {
                        "events": [{
                            "event_date": "2025-06-11",
                            "ex_dividend_date": "2025-06-11",
                            "cash_dividend_per_share": 1.95812,
                            "is_pre_tax": True,
                        }],
                        "ttm_event_count": 1,
                        "ttm_cash_dividend_per_share": 1.95812,
                        "ttm_dividend_yield_pct": 1.75,
                        "currency": "HKD",
                    },
                },
            },
            "growth": {"status": "ok", "data": {"revenue_yoy": 2.9, "roe": 9.22, "gross_margin": 39.81}},
            "belong_boards": [
                {"name": "Consumer Cyclical", "type": "行业"},
                {"name": "Internet Retail", "type": "概念"},
            ],
        }

        out = service.generate_single_stock_report(result)

        # Income statement still rendered in CNY (financialCurrency).
        self.assertIn("10200.00 亿元", out)
        # Dividend per share follows the dividend currency, NOT the financial currency.
        self.assertIn("1.9581 港元", out)
        self.assertNotIn("1.9581 元 ", out)
        self.assertIn("Consumer Cyclical", out)

    @mock.patch("src.notification.get_config")
    def test_dividend_currency_falls_back_to_financial_when_missing(
        self, mock_get_config: mock.MagicMock
    ):
        """A-share AkShare payload has no dividend.currency — fall back to financial_report.currency."""
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
        )
        result.fundamental_context = {
            "earnings": {
                "status": "ok",
                "data": {
                    "financial_report": {"report_date": "2026-03-31", "revenue": 4.5e10},
                    "dividend": {
                        "events": [{"event_date": "2025-06-20", "ex_dividend_date": "2025-06-20"}],
                        "ttm_event_count": 1,
                        "ttm_cash_dividend_per_share": 27.6,
                    },
                },
            },
        }

        out = service.generate_single_stock_report(result)

        # Without explicit dividend currency, default to 元 (matches AkShare A-share semantics).
        self.assertIn("27.6000 元", out)

    @mock.patch("src.notification.get_config")
    def test_generate_dashboard_report_appends_fundamental_blocks(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(report_renderer_enabled=False)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
            dashboard={
                "core_conclusion": {"one_sentence": "稳健持有"},
                "battle_plan": {
                    "sniper_points": {
                        "ideal_buy": "1600",
                        "stop_loss": "1500",
                        "take_profit": "1800",
                    }
                },
            },
        )
        result.fundamental_context = self._make_fundamental_context()

        out = service.generate_dashboard_report([result], report_date="2026-05-20")

        self.assertIn("财务摘要", out)
        self.assertIn("股东回报", out)
        self.assertIn("关联板块", out)
        self.assertIn("白酒", out)
        self.assertIn("领涨", out)

    @mock.patch("src.notification.get_config")
    def test_history_compare_context_uses_cache(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config(report_history_compare_n=3)
        service = NotificationService()
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=72,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
            query_id="q-1",
        )

        with mock.patch(
            "src.services.history_comparison_service.get_signal_changes_batch",
            return_value={"600519": []},
        ) as mock_batch:
            first = service._get_history_compare_context([result])
            second = service._get_history_compare_context([result])

        self.assertEqual(first, {"history_by_code": {"600519": []}})
        self.assertEqual(second, {"history_by_code": {"600519": []}})
        mock_batch.assert_called_once()

    @mock.patch("src.notification.get_config")
    @mock.patch("smtplib.SMTP_SSL")
    def test_send_to_email_via_notification_service(
        self, mock_smtp_ssl: mock.MagicMock, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(
            email_sender="user@qq.com",
            email_password="PASS",
            email_receivers=["default@example.com"],
        )
        mock_get_config.return_value = cfg

        service = NotificationService()
        self.assertIn(NotificationChannel.EMAIL, service.get_available_channels())

        ok = service.send("email content")

        self.assertTrue(ok)
        mock_smtp_ssl.assert_called_once()
        mock_smtp_ssl.return_value.send_message.assert_called_once()

    @mock.patch("src.notification.get_config")
    @mock.patch("smtplib.SMTP_SSL")
    def test_send_to_email_via_notification_service_strips_hidden_market_metadata(
        self, mock_smtp_ssl: mock.MagicMock, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(
            email_sender="user@qq.com",
            email_password="PASS",
            email_receivers=["default@example.com"],
        )
        mock_get_config.return_value = cfg

        service = NotificationService()

        ok = service.send("[dsa-market-region]: # (cn)\n\n# 🎯 Market Review\n\nBody")

        self.assertTrue(ok)
        msg = mock_smtp_ssl.return_value.send_message.call_args[0][0]
        payloads = msg.get_payload()
        self.assertNotIn("[dsa-market-region]", payloads[0].get_payload(decode=True).decode("utf-8"))
        self.assertNotIn("[dsa-market-region]", payloads[1].get_payload(decode=True).decode("utf-8"))

    @mock.patch("src.notification.get_config")
    def test_email_text_fallback_strips_hidden_market_metadata_before_sender(
        self, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(
            email_sender="user@qq.com",
            email_password="PASS",
            email_receivers=["default@example.com"],
        )
        mock_get_config.return_value = cfg

        service = NotificationService()
        service.send_to_email = mock.MagicMock(return_value=True)

        ok = service._send_to_static_channel(
            NotificationChannel.EMAIL,
            "[dsa-market-region]: # (cn)\n\n# 🎯 Market Review\n\nBody",
            image_bytes=None,
            email_stock_codes=None,
            email_send_to_all=False,
            route_type="report",
        )

        self.assertTrue(ok)
        service.send_to_email.assert_called_once_with(
            "# 🎯 Market Review\n\nBody",
            receivers=None,
        )

    @mock.patch("src.notification.get_config")
    def test_static_text_channels_strip_hidden_market_metadata_before_sender(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config()
        service = NotificationService()
        raw_content = "[dsa-market-region]: # (cn)\n\n# 🎯 Market Review\n\nBody"
        expected = "# 🎯 Market Review\n\nBody"
        cases = [
            (NotificationChannel.FEISHU, "send_to_feishu"),
            (NotificationChannel.DINGTALK, "send_to_dingtalk"),
            (NotificationChannel.NTFY, "send_to_ntfy"),
            (NotificationChannel.GOTIFY, "send_to_gotify"),
            (NotificationChannel.PUSHPLUS, "send_to_pushplus"),
            (NotificationChannel.SERVERCHAN3, "send_to_serverchan3"),
            (NotificationChannel.CUSTOM, "send_to_custom"),
            (NotificationChannel.ASTRBOT, "send_to_astrbot"),
        ]

        for channel, method_name in cases:
            with self.subTest(channel=channel.value), mock.patch.object(
                service, method_name, return_value=True
            ) as mock_sender:
                ok = service._send_to_static_channel(
                    channel,
                    raw_content,
                    image_bytes=None,
                    email_stock_codes=None,
                    email_send_to_all=False,
                    route_type="report",
                )

                self.assertTrue(ok)
                mock_sender.assert_called_once_with(expected)

    @mock.patch("src.notification.get_config")
    @mock.patch("smtplib.SMTP_SSL")
    def test_send_to_email_with_stock_group_routing(
        self, mock_smtp_ssl: mock.MagicMock, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(
            email_sender="user@qq.com",
            email_password="PASS",
            email_receivers=["default@example.com"],
            stock_email_groups=[(["000001", "600519"], ["group@example.com"])],
        )
        mock_get_config.return_value = cfg

        service = NotificationService()
        self.assertIn(NotificationChannel.EMAIL, service.get_available_channels())

        server = mock_smtp_ssl.return_value

        ok = service.send("content", email_stock_codes=["000001"])

        self.assertTrue(ok)
        mock_smtp_ssl.assert_called_once()
        server.send_message.assert_called_once()
        msg = server.send_message.call_args[0][0]
        self.assertIn("group@example.com", msg["To"])

    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_feishu_via_notification_service(self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock):
        cfg = _make_config(feishu_webhook_url="https://feishu.example")
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200, {"code": 0})

        service = NotificationService()
        self.assertIn(NotificationChannel.FEISHU, service.get_available_channels())

        ok = service.send("hello feishu")

        self.assertTrue(ok)
        mock_post.assert_called_once()
        
    @mock.patch("src.notification_sender.feishu_sender.time.sleep")
    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_feishu_via_notification_service_requires_chunking(
        self,
        mock_post: mock.MagicMock,
        mock_get_config: mock.MagicMock,
        mock_sleep: mock.MagicMock,
    ):
        cfg = _make_config(feishu_webhook_url="https://feishu.example", feishu_max_bytes=2000)
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200, {"code": 0})

        service = NotificationService()
        self.assertIn(NotificationChannel.FEISHU, service.get_available_channels())

        ok = service.send("A" * 6000)

        self.assertTrue(ok)
        self.assertAlmostEqual(mock_post.call_count, 4, delta=1)
        self.assertEqual(mock_sleep.call_count, mock_post.call_count - 1)

    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_gotify_via_notification_service(
        self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(gotify_url="https://gotify.example", gotify_token="secret-token")
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200)

        service = NotificationService()
        self.assertIn(NotificationChannel.GOTIFY, service.get_available_channels())

        ok = service.send("gotify content")

        self.assertTrue(ok)
        mock_post.assert_called_once()
        self.assertEqual(mock_post.call_args.args[0], "https://gotify.example/message")
        self.assertEqual(mock_post.call_args.kwargs["headers"]["X-Gotify-Key"], "secret-token")
        self.assertEqual(mock_post.call_args.kwargs["json"]["message"], "gotify content")
        self.assertEqual(
            mock_post.call_args.kwargs["json"]["extras"]["client::display"]["contentType"],
            "text/markdown",
        )

    @mock.patch("src.notification.get_config")
    def test_gotify_without_token_is_not_available(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config(gotify_url="https://gotify.example")

        service = NotificationService()

        self.assertNotIn(NotificationChannel.GOTIFY, service.get_available_channels())
        self.assertFalse(service.is_available())

    @mock.patch("src.notification.get_config")
    def test_gotify_blank_token_is_not_available(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config(
            gotify_url="https://gotify.example",
            gotify_token="   ",
        )

        service = NotificationService()

        self.assertNotIn(NotificationChannel.GOTIFY, service.get_available_channels())
        self.assertFalse(service.is_available())

    @mock.patch("src.notification.get_config")
    def test_gotify_message_endpoint_is_not_available(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config(
            gotify_url="https://gotify.example/message",
            gotify_token="secret-token",
        )

        service = NotificationService()

        self.assertNotIn(NotificationChannel.GOTIFY, service.get_available_channels())
        self.assertFalse(service.is_available())

    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_gotify_does_not_trigger_markdown_to_image(
        self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(
            gotify_url="https://gotify.example",
            gotify_token="secret-token",
            markdown_to_image_channels=["gotify"],
        )
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200)

        service = NotificationService()
        with mock.patch("src.md2img.markdown_to_image", return_value=b"png") as mock_md2img:
            ok = service.send("gotify content")

        self.assertTrue(ok)
        mock_md2img.assert_not_called()
        mock_post.assert_called_once()

    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_ntfy_via_notification_service(
        self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(ntfy_url="https://ntfy.sh/dsa-topic")
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200)

        service = NotificationService()
        self.assertIn(NotificationChannel.NTFY, service.get_available_channels())

        ok = service.send("ntfy content")

        self.assertTrue(ok)
        mock_post.assert_called_once()
        self.assertEqual(mock_post.call_args.args[0], "https://ntfy.sh")
        self.assertEqual(
            json.loads(mock_post.call_args.kwargs["data"].decode("utf-8"))["topic"],
            "dsa-topic",
        )

    @mock.patch("src.notification_sender.ntfy_sender.time.sleep")
    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_long_report_to_ntfy_is_split_via_notification_service(
        self,
        mock_post: mock.MagicMock,
        mock_get_config: mock.MagicMock,
        _mock_sleep: mock.MagicMock,
    ):
        mock_get_config.return_value = _make_config(ntfy_url="https://ntfy.sh/dsa-topic")
        mock_post.return_value = _make_response(200)
        report = "\n\n---\n\n".join(
            f"## 股票 {index}\n\n" + "中文分析正文。" * 120 for index in range(1, 7)
        )

        ok = NotificationService().send(report)

        self.assertTrue(ok)
        self.assertGreaterEqual(mock_post.call_count, 2)
        for call in mock_post.call_args_list:
            body = call.kwargs["data"]
            self.assertLessEqual(len(body), 8192)
            message = json.loads(body.decode("utf-8"))["message"]
            self.assertLess(len(message.encode("utf-8")), 4096)

    @mock.patch("src.notification.get_config")
    def test_ntfy_url_without_topic_is_not_available(self, mock_get_config: mock.MagicMock):
        mock_get_config.return_value = _make_config(ntfy_url="https://ntfy.sh")

        service = NotificationService()

        self.assertNotIn(NotificationChannel.NTFY, service.get_available_channels())
        self.assertFalse(service.is_available())

    @mock.patch("src.notification.get_config")
    def test_ntfy_url_with_unsupported_scheme_is_not_available(
        self, mock_get_config: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(ntfy_url="ntfy://ntfy.sh/dsa-topic")

        service = NotificationService()

        self.assertNotIn(NotificationChannel.NTFY, service.get_available_channels())
        self.assertFalse(service.is_available())

    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_ntfy_does_not_trigger_markdown_to_image(
        self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(
            ntfy_url="https://ntfy.sh/dsa-topic",
            markdown_to_image_channels=["ntfy"],
        )
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200)

        service = NotificationService()
        with mock.patch("src.md2img.markdown_to_image", return_value=b"png") as mock_md2img:
            ok = service.send("ntfy content")

        self.assertTrue(ok)
        mock_md2img.assert_not_called()
        mock_post.assert_called_once()

    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_pushover_via_notification_service(
        self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(
            pushover_user_key="USER",
            pushover_api_token="TOKEN",
        )
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200, {"status": 1})

        service = NotificationService()
        self.assertIn(NotificationChannel.PUSHOVER, service.get_available_channels())

        ok = service.send("pushover content")

        self.assertTrue(ok)
        mock_post.assert_called_once()

    @mock.patch("time.sleep")
    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_pushover_splits_a_section_longer_than_the_limit(
        self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock, _mock_sleep: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(
            pushover_user_key="USER",
            pushover_api_token="TOKEN",
        )
        mock_post.return_value = _make_response(200, {"status": 1})
        lines = [f"第{i:02d}行：缩量回踩均线获得支撑，等待放量确认后再加仓。" for i in range(40)]
        content = "开头\n\n---\n\n" + "\n".join(lines) + "\n\n---\n\n结尾"

        ok = NotificationService().send_to_pushover(content)

        self.assertTrue(ok)
        messages = [c.kwargs["data"]["message"] for c in mock_post.call_args_list]
        self.assertTrue(all(len(m) <= 1024 for m in messages), [len(m) for m in messages])
        delivered = "".join(messages)
        for line in lines:
            self.assertIn(line, delivered)

    @mock.patch("time.sleep")
    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_pushover_skips_blank_chunks_for_exact_limit_line_with_blank_lines(
        self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock, _mock_sleep: mock.MagicMock
    ):
        mock_get_config.return_value = _make_config(
            pushover_user_key="USER",
            pushover_api_token="TOKEN",
        )
        mock_post.return_value = _make_response(200, {"status": 1})
        long_line = "A" * 1024
        content = f"开头\n\n---\n\n\n{long_line}\n\n\n---\n\n结尾"

        ok = NotificationService().send_to_pushover(content)

        self.assertTrue(ok)
        messages = [c.kwargs["data"]["message"] for c in mock_post.call_args_list]
        self.assertTrue(messages)
        self.assertTrue(all(len(m) <= 1024 for m in messages), [len(m) for m in messages])
        self.assertTrue(all(m.strip() for m in messages), messages)
        delivered = "".join(messages)
        self.assertGreaterEqual(delivered.count("A"), len(long_line))
        self.assertIn("开头", delivered)
        self.assertIn("结尾", delivered)

    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_pushplus_via_notification_service(
        self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(pushplus_token="TOKEN")
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200, {"code": 200})

        service = NotificationService()
        self.assertIn(NotificationChannel.PUSHPLUS, service.get_available_channels())

        ok = service.send("pushplus content")

        self.assertTrue(ok)
        mock_post.assert_called_once()

    @mock.patch("src.notification_sender.pushplus_sender.time.sleep")
    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_pushplus_via_notification_service_requires_chunking(
        self,
        mock_post: mock.MagicMock,
        mock_get_config: mock.MagicMock,
        _mock_sleep: mock.MagicMock,
    ):
        cfg = _make_config(pushplus_token="TOKEN")
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200, {"code": 200})

        service = NotificationService()
        self.assertIn(NotificationChannel.PUSHPLUS, service.get_available_channels())

        ok = service.send("A" * 25000)

        self.assertTrue(ok)
        self.assertGreaterEqual(mock_post.call_count, 2)

    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_slack_via_notification_service_with_webhook(
        self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(slack_webhook_url="https://hooks.slack.com/services/T/B/xxx")
        mock_get_config.return_value = cfg
        resp = mock.MagicMock()
        resp.status_code = 200
        resp.text = "ok"
        mock_post.return_value = resp

        service = NotificationService()
        self.assertIn(NotificationChannel.SLACK, service.get_available_channels())

        ok = service.send("slack content")

        self.assertTrue(ok)
        mock_post.assert_called_once()

    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_slack_via_notification_service_with_bot(
        self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(slack_bot_token="xoxb-test", slack_channel_id="C123")
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200, {"ok": True})

        service = NotificationService()
        self.assertIn(NotificationChannel.SLACK, service.get_available_channels())

        ok = service.send("slack bot content")

        self.assertTrue(ok)
        mock_post.assert_called_once()

    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_serverchan3_via_notification_service(
        self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(serverchan3_sendkey="SCTKEY")
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200, {"code": 0})

        service = NotificationService()
        self.assertIn(NotificationChannel.SERVERCHAN3, service.get_available_channels())

        ok = service.send("serverchan content")

        self.assertTrue(ok)
        mock_post.assert_called_once()

    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_telegram_via_notification_service(
        self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock
    ):
        cfg = _make_config(telegram_bot_token="TOKEN", telegram_chat_id="123")
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200, {"ok": True})

        service = NotificationService()
        self.assertIn(NotificationChannel.TELEGRAM, service.get_available_channels())

        ok = service.send("hello telegram")

        self.assertTrue(ok)
        mock_post.assert_called_once()

    @mock.patch("src.notification_sender.telegram_sender.time.sleep")
    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_telegram_via_notification_service_respects_flood_control(
        self, mock_post, mock_get_config, mock_sleep
    ):
        mock_get_config.return_value = _make_config(telegram_bot_token="TOKEN", telegram_chat_id="123")
        limited = requests.Response()
        limited.status_code = 429
        limited._content = b'{"ok": false, "parameters": {"retry_after": 37}}'
        mock_post.side_effect = [limited, _make_response(200, {"ok": True})]

        self.assertTrue(NotificationService().send("hello telegram"))

        mock_sleep.assert_called_once_with(37)
        self.assertEqual(mock_post.call_count, 2)

    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_wechat_via_notification_service(self, mock_post: mock.MagicMock, mock_get_config: mock.MagicMock):
        cfg = _make_config(wechat_webhook_url="https://wechat.example")
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200, {"errcode": 0})

        service = NotificationService()
        self.assertIn(NotificationChannel.WECHAT, service.get_available_channels())

        ok = service.send("hello wechat")

        self.assertTrue(ok)
        mock_post.assert_called_once()

    @mock.patch("src.notification_sender.wechat_sender.time.sleep")
    @mock.patch("src.notification.get_config")
    @mock.patch("requests.post")
    def test_send_to_wechat_via_notification_service_requires_chunking(
        self,
        mock_post: mock.MagicMock,
        mock_get_config: mock.MagicMock,
        mock_sleep: mock.MagicMock,
    ):
        cfg = _make_config(wechat_webhook_url="https://wechat.example", wechat_max_bytes=2000)
        mock_get_config.return_value = cfg
        mock_post.return_value = _make_response(200, {"errcode": 0})

        service = NotificationService()
        self.assertIn(NotificationChannel.WECHAT, service.get_available_channels())

        ok = service.send("A" * 6000)

        self.assertTrue(ok)
        self.assertAlmostEqual(mock_post.call_count, 4, delta=1)
        self.assertEqual(mock_sleep.call_count, mock_post.call_count - 1)


if __name__ == "__main__":
    unittest.main()
