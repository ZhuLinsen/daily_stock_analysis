# -*- coding: utf-8 -*-
"""Regression tests for ViewModel parity across daily runs, multi-market reviews, and IM bots."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import main
from api.v1.schemas.system_config import (
    TestNotificationChannelRequest as NotificationTestRequest,
)
from bot.commands.ask import AskCommand
from bot.commands.research import ResearchCommand, _resolve_research_stock_code
from bot.models import BotMessage, BotResponse, ChatType
from src.analyzer import AnalysisResult
from src.core.market_review import (
    MarketReviewRunResult,
    build_market_review_viewmodel_from_context,
    run_market_review,
)
from src.formatters import utf16_len
from src.market_analyzer import MarketIndex, MarketOverview
from src.notification import NotificationService
from src.notification_sender.telegram_sender import TelegramSender
from src.services.daily_market_context import DailyMarketContext, DailyMarketContextService
from src.services.report_viewmodel import (
    DashboardReportViewModel,
    MarketReviewViewModel,
)
from src.services.system_config_service import SystemConfigService


def _make_stock_result(code: str = "600519", name: str = "贵州茅台") -> AnalysisResult:
    return AnalysisResult(
        code=code,
        name=name,
        sentiment_score=76,
        trend_prediction="看多",
        operation_advice="买入",
        decision_type="buy",
        analysis_summary="龙头企稳回升，回踩均线分批布局。",
        dashboard={
            "core_conclusion": {
                "one_sentence": "龙头企稳回升，回踩均线分批布局。",
                "position_advice": {"no_position": "回踩分批低吸", "has_position": "持有观察"},
            },
            "battle_plan": {
                "sniper_points": {
                    "ideal_buy": "1480.00元（MA5支撑）",
                    "stop_loss": "1430.00元（跌破止损）",
                }
            },
        },
    )


def _sample_cn_overview() -> MarketOverview:
    return MarketOverview(
        date="2026-12-06",
        indices=[
            MarketIndex(
                code="000001",
                name="上证指数",
                current=3350.25,
                change_pct=1.15,
                amount=5.6e11,
                amplitude=1.42,
            ),
        ],
        up_count=3650,
        down_count=1320,
        flat_count=180,
        limit_up_count=85,
        limit_down_count=6,
        total_amount=14890.0,
        top_concepts=[{"name": "算力光模块", "change_pct": 4.62}],
        bottom_concepts=[{"name": "煤炭开采", "change_pct": -1.35}],
    )


def _sample_us_overview() -> MarketOverview:
    return MarketOverview(
        date="2026-12-06",
        indices=[
            MarketIndex(
                code="SPX",
                name="标普500",
                current=6050.80,
                change_pct=0.68,
                amount=2.8e11,  # Foreign currency raw turnover — must NOT render as CNY 亿
            ),
        ],
    )


# ---------------------------------------------------------------------------
# 1. Default Daily Run (main.py) & Multi-Market Review (market_review.py)
# ---------------------------------------------------------------------------


def test_default_daily_run_merged_and_standalone_attach_structured_viewmodel(tmp_path: Path):
    """When DailyMarketContextService caches today's review during pipeline.run(),
    both MERGE_NOTIFICATION=true and MERGE_NOTIFICATION=false must send a rich ViewModel."""
    cn_ov = _sample_cn_overview()
    mv = build_market_review_viewmodel_from_context(
        overview=cn_ov,
        report_markdown="## 2026-12-06 大盘复盘\n\n两市放量普涨。",
        report_language="zh",
    )
    cached_ctx = DailyMarketContext(
        region="cn",
        trade_date=date(2026, 12, 6),
        summary="两市放量普涨。",
        source="market_review_runtime",
        query_id="q1",
        full_report="## 2026-12-06 大盘复盘\n\n两市放量普涨。",
        viewmodel=mv,
    )
    stock_res = _make_stock_result()

    # Case A: MERGE_NOTIFICATION=true attaches DashboardReportViewModel with market_review
    real_notifier = NotificationService()
    sent_merged = {}

    def _capture_merged_send(content: str, viewmodel=None, **kwargs):
        sent_merged["content"] = content
        sent_merged["kwargs"] = {**kwargs, "viewmodel": viewmodel}
        return True

    real_notifier.is_available = lambda: True  # type: ignore[method-assign]
    real_notifier.send = _capture_merged_send  # type: ignore[method-assign]
    real_notifier.save_report_to_file = MagicMock(return_value=str(tmp_path / "mr.md"))  # type: ignore[method-assign]

    pipeline_merged = MagicMock()
    pipeline_merged.notifier = real_notifier
    pipeline_merged._last_local_report_path = str(tmp_path / "report.md")
    pipeline_merged._last_primed_market_context = cached_ctx
    pipeline_merged.run.return_value = [stock_res]

    cfg_merged = SimpleNamespace(
        stock_list=["600519"],
        trading_day_check_enabled=False,
        single_stock_notify=False,
        merge_email_notification=True,
        market_review_enabled=True,
        market_review_region="cn",
        daily_market_context_enabled=True,
        analysis_delay=0,
        schedule_enabled=False,
        report_type="simple",
        report_language="zh",
        backtest_enabled=False,
        refresh_stock_list=lambda: None,
    )
    args = SimpleNamespace(
        portfolio=None,
        no_market_review=False,
        dry_run=False,
        force_run=False,
        single_notify=False,
        no_context_snapshot=True,
        workers=1,
        no_notify=False,
        schedule=False,
    )

    with patch.object(main, "_refresh_stock_index_cache_for_analysis"), \
         patch("main._resolve_daily_market_context_target_date", return_value=date(2026, 12, 6)), \
         patch("src.core.pipeline.StockAnalysisPipeline", return_value=pipeline_merged), \
         patch(
             "main._prime_daily_market_context",
             side_effect=["", ("", ""), ("两市放量普涨。", "## 2026-12-06 大盘复盘\n\n两市放量普涨。")],
         ), \
         patch("src.feishu_doc.FeishuDocManager") as mock_doc:
        mock_doc.return_value.is_configured.return_value = False
        assert main.run_full_analysis(cfg_merged, args, ["600519"]) is True

    merged_vm = sent_merged["kwargs"].get("viewmodel")
    assert isinstance(merged_vm, DashboardReportViewModel)
    assert isinstance(merged_vm.market_review, MarketReviewViewModel)
    assert merged_vm.market_review.indices[0].name == "上证指数"
    assert merged_vm.market_review.leading_boards[0].name == "算力光模块"
    assert len(merged_vm.stocks) == 1 and merged_vm.stocks[0].code == "600519"

    # Case B: MERGE_NOTIFICATION=false reused context push attaches MarketReviewViewModel
    standalone_notifier = NotificationService()
    sent_standalone = {}

    def _capture_standalone_send(content: str, viewmodel=None, **kwargs):
        sent_standalone["content"] = content
        sent_standalone["kwargs"] = {**kwargs, "viewmodel": viewmodel}
        return True

    standalone_notifier.is_available = lambda: True  # type: ignore[method-assign]
    standalone_notifier.send = _capture_standalone_send  # type: ignore[method-assign]
    standalone_notifier.save_report_to_file = MagicMock(return_value=str(tmp_path / "mr2.md"))  # type: ignore[method-assign]

    pipeline_standalone = MagicMock()
    pipeline_standalone.notifier = standalone_notifier
    pipeline_standalone._last_local_report_path = str(tmp_path / "report2.md")
    pipeline_standalone._last_primed_market_context = cached_ctx
    pipeline_standalone.run.return_value = [stock_res]

    cfg_standalone = SimpleNamespace(**{**cfg_merged.__dict__, "merge_email_notification": False})

    with patch.object(main, "_refresh_stock_index_cache_for_analysis"), \
         patch("main._resolve_daily_market_context_target_date", return_value=date(2026, 12, 6)), \
         patch("src.core.pipeline.StockAnalysisPipeline", return_value=pipeline_standalone), \
         patch(
             "main._prime_daily_market_context",
             side_effect=["", ("", ""), ("两市放量普涨。", "## 2026-12-06 大盘复盘\n\n两市放量普涨。")],
         ), \
         patch("src.feishu_doc.FeishuDocManager") as mock_doc2:
        mock_doc2.return_value.is_configured.return_value = False
        assert main.run_full_analysis(cfg_standalone, args, ["600519"]) is True

    standalone_vm = sent_standalone["kwargs"].get("viewmodel")
    assert isinstance(standalone_vm, MarketReviewViewModel)
    assert standalone_vm.indices[0].name == "上证指数"
    assert "两市放量普涨" in standalone_vm.summary_markdown


def test_multi_market_review_builds_viewmodel_and_avoids_foreign_cny_turnover():
    """MARKET_REVIEW_REGION=cn,us must populate MarketReviewViewModel on send & structured return."""
    cn_ov = _sample_cn_overview()
    us_ov = _sample_us_overview()

    def _build_analyzer(search_service=None, analyzer=None, region="cn", config=None):
        ma = MagicMock()
        if region == "cn":
            ma.run_daily_review_with_snapshot.return_value = SimpleNamespace(
                overview=cn_ov,
                report="## 2026-12-06 大盘复盘\n\nA股放量上涨。",
                market_light_snapshot=None,
                structured_payload={"region": "cn", "date": "2026-12-06", "markdown_report": "A股放量上涨。"},
            )
        else:
            ma.run_daily_review_with_snapshot.return_value = SimpleNamespace(
                overview=us_ov,
                report="## 2026-12-06 美股复盘\n\n标普温和走强。",
                market_light_snapshot=None,
                structured_payload={"region": "us", "date": "2026-12-06", "markdown_report": "标普温和走强。"},
            )
        return ma

    notifier = NotificationService()
    captured = {}

    def _fake_send(content: str, viewmodel=None, **kwargs):
        captured["content"] = content
        captured["kwargs"] = {**kwargs, "viewmodel": viewmodel}
        return True

    notifier.is_available = lambda: True  # type: ignore[method-assign]
    notifier.send = _fake_send  # type: ignore[method-assign]
    notifier.save_report_to_file = MagicMock(return_value="/tmp/mr.md")  # type: ignore[method-assign]

    cfg = SimpleNamespace(report_language="zh", market_review_region="cn,us")
    with patch("src.core.market_review.MarketAnalyzer", side_effect=_build_analyzer), \
         patch("src.core.market_review._persist_market_review_history"):
        res = run_market_review(
            notifier=notifier,
            config=cfg,
            send_notification=True,
            return_structured=True,
            save_report_file=False,
            persist_history=False,
        )

    assert isinstance(res, MarketReviewRunResult)
    assert isinstance(res.viewmodel, MarketReviewViewModel)
    sent_vm = captured["kwargs"].get("viewmodel")
    assert isinstance(sent_vm, MarketReviewViewModel)
    names = [idx.name for idx in sent_vm.indices]
    assert names == ["上证指数", "标普500"]
    # CN index keeps CNY turnover, US index omits CNY unit
    cn_extras = {m.label: m.value for m in sent_vm.indices[0].extras}
    us_extras = {m.label: m.value for m in sent_vm.indices[1].extras}
    assert cn_extras.get("成交额") == "5,600亿"
    assert "成交额" not in us_extras
    # CN breadth & boards preserved
    assert any(m.label == "上涨" and m.value == "3650" for m in sent_vm.breadth)
    assert sent_vm.leading_boards[0].name == "算力光模块"


def test_multi_market_cn_tw_rendered_cards_preserve_ohl_foreign_turnover_and_all_board_tables():
    """OR-COR-2d1cc153 / OR-COR-59a7c5c4: multi-market structured rendering must NOT drop
    index Open/High/Low, foreign-currency turnover, or unrendered industry/foreign board tables."""
    from src.services.email_card_renderer import render_email_card_html
    from src.services.feishu_card_builder import build_feishu_cards_v2
    from src.services.telegram_html_renderer import render_telegram_html_chunks
    from src.services.wecom_markdown_renderer import render_wecom_markdown_chunks

    cn_ov = _sample_cn_overview()
    cn_ov.indices[0].open = 3320.00
    cn_ov.indices[0].high = 3360.50
    cn_ov.indices[0].low = 3315.00
    cn_ov.top_sectors = [{"name": "半导体", "change_pct": 3.18}, {"name": "消费电子", "change_pct": 2.44}]

    tw_ov = MarketOverview(
        date="2026-12-06",
        indices=[
            MarketIndex(
                code="TWII",
                name="台湾加权指数",
                current=23100.00,
                change_pct=0.85,
                open=22950.00,
                high=23150.00,
                low=22900.00,
                amplitude=1.09,
                amount=4.205e11,
            ),
        ],
        top_sectors=[{"name": "电子零组件", "change_pct": 2.90}],
    )

    cn_report = (
        "## 2026-12-06 A股大盘复盘\n\n"
        "### 主要指数行情\n"
        "| 指数 | 最新 | 涨跌幅 | 开盘 | 最高 | 最低 | 振幅 | 成交额(亿) |\n"
        "|------|------|--------|------|------|------|------|-----------|\n"
        "| 上证指数 | 3350.25 | 🔴 +1.15% | 3320.00 | 3360.50 | 3315.00 | 1.42% | 5600 |\n\n"
        "#### 领涨题材 Top 5\n"
        "| 排名 | 题材 | 涨跌幅 |\n"
        "|------|------|--------|\n"
        "| 1 | 算力光模块 | +4.62% |\n\n"
        "#### 行业板块领涨 Top 5\n"
        "| 排名 | 行业板块 | 涨跌幅 |\n"
        "|------|----------|--------|\n"
        "| 1 | 半导体 | +3.18% |\n"
        "| 2 | 消费电子 | +2.44% |\n"
    )
    tw_report = (
        "## 2026-12-06 台股大盘复盘\n\n"
        "### 主要指数行情\n"
        "| 指数 | 最新 | 涨跌幅 | 开盘 | 最高 | 最低 | 振幅 | 成交额(十亿新台币) |\n"
        "|------|------|--------|------|------|------|------|-----------|\n"
        "| 台湾加权指数 | 23100.00 | 🔴 +0.85% | 22950.00 | 23150.00 | 22900.00 | 1.09% | 420.50 |\n\n"
        "#### 台股领涨板块\n"
        "| 排名 | 板块 | 涨跌幅 |\n"
        "|------|------|--------|\n"
        "| 1 | 电子零组件 | +2.90% |\n"
    )

    def _build_analyzer(search_service=None, analyzer=None, region="cn", config=None):
        ma = MagicMock()
        if region == "cn":
            ma.run_daily_review_with_snapshot.return_value = SimpleNamespace(
                overview=cn_ov,
                report=cn_report,
                market_light_snapshot=None,
                structured_payload={"region": "cn", "date": "2026-12-06", "markdown_report": cn_report},
            )
        else:
            ma.run_daily_review_with_snapshot.return_value = SimpleNamespace(
                overview=tw_ov,
                report=tw_report,
                market_light_snapshot=None,
                structured_payload={"region": "tw", "date": "2026-12-06", "markdown_report": tw_report},
            )
        return ma

    notifier = NotificationService()
    captured = {}

    def _fake_send(content: str, viewmodel=None, **kwargs):
        captured["content"] = content
        captured["viewmodel"] = viewmodel
        return True

    notifier.is_available = lambda: True  # type: ignore[method-assign]
    notifier.send = _fake_send  # type: ignore[method-assign]

    cfg = SimpleNamespace(report_language="zh", market_review_region="cn,tw")
    with patch("src.core.market_review.MarketAnalyzer", side_effect=_build_analyzer), \
         patch("src.core.market_review._persist_market_review_history"):
        res = run_market_review(
            notifier=notifier,
            config=cfg,
            send_notification=True,
            return_structured=True,
            save_report_file=False,
            persist_history=False,
        )

    mv = captured["viewmodel"]
    assert isinstance(mv, MarketReviewViewModel)
    assert isinstance(res, MarketReviewRunResult)

    # Render across ALL FOUR real structured renderers and assert zero data loss
    email_out = render_email_card_html(mv)
    assert email_out is not None
    feishu_out = json.dumps(build_feishu_cards_v2(mv), ensure_ascii=False)
    tg_out = "\n".join(render_telegram_html_chunks(mv))
    wecom_out = "\n".join(render_wecom_markdown_chunks(mv))

    for channel_name, rendered in (
        ("email", email_out),
        ("feishu", feishu_out),
        ("telegram", tg_out),
        ("wecom", wecom_out),
    ):
        # TW Open/High/Low & foreign-currency turnover preserved
        assert "22950.00" in rendered, f"{channel_name} dropped TW Open"
        assert "23150.00" in rendered, f"{channel_name} dropped TW High"
        assert "22900.00" in rendered, f"{channel_name} dropped TW Low"
        assert "420.50" in rendered, f"{channel_name} dropped TW turnover"
        assert "十亿新台币" in rendered, f"{channel_name} dropped TW turnover unit"
        # CN Open/High/Low preserved
        assert "3320.00" in rendered, f"{channel_name} dropped CN Open"
        # Unrendered industry & TW sector tables preserved
        assert "半导体" in rendered, f"{channel_name} dropped CN industry table"
        assert "+3.18%" in rendered, f"{channel_name} dropped CN industry change"
        assert "电子零组件" in rendered, f"{channel_name} dropped TW sector table"
        # Redundant already-rendered CN theme table omitted (zero duplicate heading)
        assert "领涨题材 Top 5" not in rendered, f"{channel_name} duplicated theme table heading"
        assert "算力光模块" in rendered

    # Edge case: TW table where Open/High/Low are N/A and ONLY foreign turnover is populated
    # must STILL be preserved (since TW IndexVM omits foreign turnover), whereas a fully-covered
    # compact CN index table IS cleanly omitted.
    from dataclasses import replace

    turnover_only_md = (
        "## 2026-12-06 大盘复盘\n\n"
        "### A股简表\n"
        "| 指数 | 最新 | 涨跌幅 | 振幅 | 成交额(亿) |\n"
        "|------|------|--------|------|-----------|\n"
        "| 上证指数 | 3350.25 | +1.15% | 1.42% | 5600 |\n\n"
        "### 台股成交额表\n"
        "| 指数 | 最新 | 涨跌幅 | 开盘 | 最高 | 最低 | 振幅 | 成交额(十亿新台币) |\n"
        "|------|------|--------|------|------|------|------|-----------|\n"
        "| 台湾加权指数 | 23100.00 | +0.85% | N/A | N/A | N/A | 1.09% | 420.50 |\n"
    )
    mv_edge = replace(mv, summary_markdown=turnover_only_md)
    for rendered in (
        render_email_card_html(mv_edge) or "",
        json.dumps(build_feishu_cards_v2(mv_edge), ensure_ascii=False),
        "\n".join(render_telegram_html_chunks(mv_edge)),
        "\n".join(render_wecom_markdown_chunks(mv_edge)),
    ):
        assert "420.50" in rendered and "十亿新台币" in rendered
        assert "A股简表" not in rendered


def test_daily_market_context_reconstructs_viewmodel_from_history_payload():
    payload = {
        "region": "cn",
        "language": "zh",
        "date": "2026-12-06",
        "indices": [{"code": "000001", "name": "上证指数", "current": 3350.0, "change_pct": 1.1}],
        "breadth": {"up_count": 3500, "down_count": 1400, "total_amount": 15000.0},
        "concepts": {"top": [{"name": "机器人", "change_pct": 5.2}], "bottom": []},
        "markdown_report": "## 2026-12-06 大盘复盘\n\n机器人主线领涨。",
    }
    svc = DailyMarketContextService(db_manager=MagicMock())
    ctx = svc._build_context_from_payload(
        region="cn",
        trade_date=date(2026, 12, 6),
        payload=payload,
        source="analysis_history",
    )
    assert ctx is not None
    vm = ctx.resolve_viewmodel()
    assert isinstance(vm, MarketReviewViewModel)
    assert vm.indices[0].name == "上证指数"
    assert vm.leading_boards[0].name == "机器人"


# ---------------------------------------------------------------------------
# 2. Interactive Bot Replies (Feishu Stream, Telegram, WeCom AI Bot) & Fallbacks
# ---------------------------------------------------------------------------


def test_interactive_bot_context_threads_viewmodel_to_feishu_telegram_and_wecom():
    stock = _make_stock_result()

    # A. Feishu Stream Bot sends Card JSON 2.0 when viewmodel is present, and falls back to Card 1.0 on rejection
    import bot.platforms.feishu_stream as feishu_stream

    feishu_msg = BotMessage(
        platform="feishu",
        message_id="om_1",
        user_id="ou_1",
        user_name="u",
        chat_id="oc_chat_99",
        chat_type=ChatType.GROUP,
        content="/analyze 600519",
    )
    svc_feishu = NotificationService(source_message=feishu_msg)
    vm = svc_feishu.build_report_viewmodel([stock], markdown_fallback="# fallback")

    sent_feishu_cards = []

    class _FakeLarkResp:
        def __init__(self, ok: bool):
            self._ok = ok
            self.code = 0 if ok else 200671
            self.msg = "ok" if ok else "rejected"

        def success(self):
            return self._ok

        def get_log_id(self):
            return "log1"

    reply_client = feishu_stream.FeishuReplyClient.__new__(feishu_stream.FeishuReplyClient)
    reply_client._max_bytes = 20000
    reply_client._web_url = ""
    reply_client._client = MagicMock()

    def _create_msg(req):
        # Extract content JSON from builder mock or inspect _send_raw_card_to_chat
        return _FakeLarkResp(True)

    with patch.object(
        reply_client,
        "_send_raw_card_to_chat",
        side_effect=lambda card_json, **kw: (sent_feishu_cards.append(json.loads(card_json)), "ok")[1],
    ):
        assert reply_client.send_to_chat("oc_chat_99", "# fallback", viewmodel=vm) is True

    assert len(sent_feishu_cards) == 1
    assert sent_feishu_cards[0]["schema"] == "2.0"
    assert "贵州茅台" in json.dumps(sent_feishu_cards[0], ensure_ascii=False)

    # First-card rejection on Card 2.0 falls back cleanly to legacy Card 1.0
    fallback_contents = []
    with patch.object(
        reply_client,
        "_send_raw_card_to_chat",
        return_value="rejected",
    ), patch.object(
        reply_client,
        "_send_interactive_card",
        side_effect=lambda content, **kw: (fallback_contents.append(content), True)[1],
    ):
        assert reply_client.send_to_chat("oc_chat_99", "# fallback", viewmodel=vm) is True
    assert len(fallback_contents) == 1
    assert "fallback" in fallback_contents[0]

    # Verify NotificationService.send_with_results forwards viewmodel to _send_feishu_stream_reply
    with patch.object(
        svc_feishu,
        "_send_feishu_stream_reply",
        autospec=True,
        return_value=True,
    ) as mock_fs:
        res = svc_feishu.send_with_results("# fallback", route_type="report", viewmodel=vm)
    assert res.success is True
    mock_fs.assert_called_once_with("oc_chat_99", "# fallback", viewmodel=vm)

    # B. Telegram Bot context receives viewmodel -> renders HTML <blockquote expandable>
    tg_msg = BotMessage(
        platform="telegram",
        message_id="1",
        user_id="100",
        user_name="u",
        chat_id="88888",
        chat_type=ChatType.PRIVATE,
        content="/analyze 600519",
    )
    svc_tg = NotificationService(source_message=tg_msg)
    svc_tg._telegram_config = {"bot_token": "tok", "chat_id": "default", "message_thread_id": None}
    tg_posts = []

    def _ok_tg(url, json=None, **kwargs):
        tg_posts.append(json)
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"ok": True}
        return resp

    with patch("src.notification_sender.telegram_sender.requests.post", side_effect=_ok_tg):
        res_tg = svc_tg.send_with_results("# fallback", route_type="report", viewmodel=vm)
    assert res_tg.success is True
    assert tg_posts[0]["chat_id"] == "88888"
    assert tg_posts[0]["parse_mode"] == "HTML"
    assert "<blockquote expandable>" in tg_posts[0]["text"]

    # C. WeCom AI Bot context (/analyze & /batch aggregate recovery) renders semantic <font> chunks
    wecom_msg = BotMessage(
        platform="wecom",
        message_id="w1",
        user_id="u1",
        user_name="u1",
        chat_id="wrk-chat-1",
        chat_type=ChatType.GROUP,
        content="/batch",
    )
    svc_wecom = NotificationService(source_message=wecom_msg)
    fake_wecom_client = MagicMock()
    wecom_sent = []
    fake_wecom_client.send_to_chat.side_effect = lambda cid, txt: (wecom_sent.append((cid, txt)), True)[1]

    agg_report = svc_wecom.generate_aggregate_report([stock], "simple")
    with patch("bot.platforms.wecom_aibot.WECOM_AIBOT_SDK_AVAILABLE", True), \
         patch("bot.platforms.wecom_aibot.get_wecom_aibot_client", return_value=fake_wecom_client):
        # Simulates pipeline.py calling notifier.send_to_context(report) without viewmodel kwarg!
        assert svc_wecom.send_to_context(agg_report) is True

    assert len(wecom_sent) == 1
    assert wecom_sent[0][0] == "wrk-chat-1"
    assert '<font color="' in wecom_sent[0][1]
    assert "贵州茅台" in wecom_sent[0][1]


def test_telegram_and_wecom_aibot_fallback_flatten_pipe_tables_safely():
    # 1. Telegram fallback flattens pipe tables while keeping \n---\n chunk boundaries intact
    sender = TelegramSender(SimpleNamespace(
        telegram_bot_token="tok",
        telegram_chat_id="123",
        telegram_message_thread_id=None,
    ))
    md_with_table_and_hr = (
        "### 作战点位\n"
        "| 点位 | 价格与依据 |\n"
        "| --- | --- |\n"
        "| 理想买点 | 1480.00元 |\n"
        "| 止损位 | 1430.00元 |\n"
        "\n---\n"
        "### 风险提示\n"
        "- 严格执行止损纪律"
    )
    converted = sender._convert_to_telegram_markdown(md_with_table_and_hr)
    assert "| --- |" not in converted
    assert "• 理想买点：1480.00元" in converted
    assert "• 止损位：1430.00元" in converted
    assert "\n---\n" in converted
    assert utf16_len(converted) < 4096

    # 2. WeCom AI Bot reply with viewmodel=None flattens pipe tables via format_wechat_markdown
    wecom_msg = BotMessage(
        platform="wecom",
        message_id="w2",
        user_id="u1",
        user_name="u1",
        chat_id="wrk-chat-2",
        chat_type=ChatType.PRIVATE,
        content="/analyze",
    )
    svc = NotificationService(source_message=wecom_msg)
    fake_client = MagicMock()
    sent = []
    fake_client.send_to_chat.side_effect = lambda cid, txt: (sent.append(txt), True)[1]

    with patch("bot.platforms.wecom_aibot.WECOM_AIBOT_SDK_AVAILABLE", True), \
         patch("bot.platforms.wecom_aibot.get_wecom_aibot_client", return_value=fake_client):
        assert svc._send_wecom_aibot_reply("wrk-chat-2", md_with_table_and_hr) is True

    assert len(sent) == 1
    assert "| --- |" not in sent[0]
    assert "• 理想买点：1480.00元" in sent[0]


# ---------------------------------------------------------------------------
# 3. WeCom AI Bot Synchronous Chunking, Test Channel, JPY/KRW, DingTalk & 7-Market Bots
# ---------------------------------------------------------------------------


@contextmanager
def _running_event_loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        yield loop
    finally:
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            pass
        thread.join(timeout=5)
        loop.close()


def test_wecom_aibot_synchronous_reply_chunks_over_4096_bytes():
    """OR-COR-fbd74691 / OR-COR-602d5284: multi-chunk synchronous replies run on a real
    event loop, await each chunk ACK in order, and abort subsequent chunks on rejection/timeout."""
    from bot.platforms.wecom_aibot import WecomAibotHandler

    oversized = "深研结论" * 750  # 3000 Chinese chars = 9000 UTF-8 bytes > 4096B
    frame = {"headers": {"req_id": "req-sync-1"}, "body": {"chatid": "chat-sync"}}

    # Case A: All chunks ACK with errcode=0 -> full delivery in order, quota debited per chunk
    sent_ok = []

    async def _reply_ok(_frame, body):
        sent_ok.append(body["markdown"]["content"])
        return {"errcode": 0, "errmsg": "ok"}

    sdk_ok = SimpleNamespace(reply=_reply_ok)
    handler_ok = WecomAibotHandler(sdk_client=sdk_ok, reply_stream_enabled=False)
    with _running_event_loop() as loop:
        handler_ok._loop = loop
        try:
            assert handler_ok._reply_to_frame(frame, oversized) is True
            assert len(sent_ok) >= 3
            for chunk in sent_ok:
                assert len(chunk.encode("utf-8")) <= 4096
            assert "".join(sent_ok).count("深研结论") == 750
            assert len(handler_ok._outbound_minute_limiter._requests["chat-sync"]) == len(sent_ok)
        finally:
            handler_ok._loop = None
            handler_ok.shutdown(wait=False)

    # Case B: Chunk 1 returns non-zero errcode -> abort immediately, chunk 2 NEVER sent, quota refunded
    sent_reject_dict = []

    async def _reply_first_reject_dict(_frame, body):
        sent_reject_dict.append(body["markdown"]["content"])
        if len(sent_reject_dict) == 1:
            return {"errcode": 40001, "errmsg": "rejected"}
        return {"errcode": 0, "errmsg": "ok"}

    handler_rej = WecomAibotHandler(
        sdk_client=SimpleNamespace(reply=_reply_first_reject_dict),
        reply_stream_enabled=False,
    )
    with _running_event_loop() as loop:
        handler_rej._loop = loop
        try:
            assert handler_rej._reply_to_frame(frame, oversized) is False
            assert len(sent_reject_dict) == 1
            assert len(handler_rej._outbound_minute_limiter._requests["chat-sync"]) == 0
        finally:
            handler_rej._loop = None
            handler_rej.shutdown(wait=False)

    # Case C: Chunk 1 raises real SDK errcode RuntimeError -> abort immediately, quota refunded
    sent_reject_exc = []

    async def _reply_first_reject_exc(_frame, body):
        sent_reject_exc.append(body["markdown"]["content"])
        if len(sent_reject_exc) == 1:
            raise RuntimeError("Reply ack error: errcode=45009, errmsg=rate limit")
        return {"errcode": 0, "errmsg": "ok"}

    handler_exc = WecomAibotHandler(
        sdk_client=SimpleNamespace(reply=_reply_first_reject_exc),
        reply_stream_enabled=False,
    )
    with _running_event_loop() as loop:
        handler_exc._loop = loop
        try:
            assert handler_exc._reply_to_frame(frame, oversized) is False
            assert len(sent_reject_exc) == 1
            assert len(handler_exc._outbound_minute_limiter._requests["chat-sync"]) == 0
        finally:
            handler_exc._loop = None
            handler_exc.shutdown(wait=False)

    # Case D: Chunk 1 succeeds, chunk 2 rejected -> chunk 3 NEVER sent, chunk 1 kept & chunk 2 refunded
    sent_second_fail = []

    async def _reply_second_reject(_frame, body):
        sent_second_fail.append(body["markdown"]["content"])
        if len(sent_second_fail) == 2:
            return {"errcode": 40001, "errmsg": "rejected on chunk 2"}
        return {"errcode": 0, "errmsg": "ok"}

    handler_mid = WecomAibotHandler(
        sdk_client=SimpleNamespace(reply=_reply_second_reject),
        reply_stream_enabled=False,
    )
    with _running_event_loop() as loop:
        handler_mid._loop = loop
        try:
            assert handler_mid._reply_to_frame(frame, oversized) is False
            assert len(sent_second_fail) == 2
            assert len(handler_mid._outbound_minute_limiter._requests["chat-sync"]) == 1
        finally:
            handler_mid._loop = None
            handler_mid.shutdown(wait=False)

    # Case E: Chunk 1 ACK times out -> abort immediately, chunk 2 NEVER sent, quota conservatively kept
    sent_timeout = []

    async def _reply_hang(_frame, body):
        sent_timeout.append(body["markdown"]["content"])
        await asyncio.sleep(5.0)
        return {"errcode": 0}

    handler_to = WecomAibotHandler(
        sdk_client=SimpleNamespace(reply=_reply_hang),
        reply_stream_enabled=False,
    )
    handler_to._CHUNK_REPLY_ACK_TIMEOUT_SECONDS = 0.15
    with _running_event_loop() as loop:
        handler_to._loop = loop
        try:
            assert handler_to._reply_to_frame(frame, oversized) is False
            assert len(sent_timeout) == 1
            assert len(handler_to._outbound_minute_limiter._requests["chat-sync"]) == 1
        finally:
            handler_to._loop = None
            handler_to.shutdown(wait=False)


def _make_real_wecom_singleton(bot_id: str = "bot-1", secret: str = "sec-1"):
    import bot.platforms.wecom_aibot as wecom_mod

    cfg = SimpleNamespace(
        wecom_aibot_enabled=True,
        wecom_aibot_bot_id=bot_id,
        wecom_aibot_secret=secret,
        wecom_aibot_reply_stream=False,
    )
    with patch.object(wecom_mod, "get_config", return_value=cfg), \
         patch.object(wecom_mod, "WECOM_AIBOT_SDK_AVAILABLE", True):
        return wecom_mod.WecomAibotClient(bot_id=bot_id, secret=secret)


def test_system_config_service_supports_wecom_aibot_notification_test(tmp_path: Path):
    """OR-COR-60214cb9 / OR-COR-e0216b8b: notification test strictly reuses the active
    in-process singleton with matching credentials and NEVER spawns a temporary client."""
    import bot.platforms.wecom_aibot as wecom_mod
    from src.core.config_manager import ConfigManager
    from src.services.runtime_scheduler import RUNTIME_SCHEDULER_CHILD_ENV

    req = NotificationTestRequest(
        channel="wecom_aibot",
        items=[
            {"key": "WECOM_AIBOT_BOT_ID", "value": "bot-1"},
            {"key": "WECOM_AIBOT_SECRET", "value": "sec-1"},
            {"key": "WECOM_AIBOT_PUSH_CHAT_ID", "value": "chat-1"},
        ],
    )
    assert req.channel == "wecom_aibot"

    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    svc = SystemConfigService(manager=ConfigManager(env_path=env_file))
    items_payload = [item.model_dump() for item in req.items]

    # 1. Missing config keys -> structured config_missing
    missing_res = svc.test_notification_channel(channel="wecom_aibot", items=[])
    assert missing_res["success"] is False
    assert missing_res["error_code"] == "config_missing"
    assert "WECOM_AIBOT_BOT_ID" in missing_res["message"]

    # 2. No running in-process singleton (e.g. bot runs in another process/container):
    #    must fail safely WITHOUT constructing or starting any temporary client.
    wecom_mod._reset_wecom_aibot_client()
    with patch.object(wecom_mod, "WECOM_AIBOT_SDK_AVAILABLE", True), \
         patch.object(
             wecom_mod,
             "WecomAibotClient",
             side_effect=AssertionError("Must never instantiate a temporary WecomAibotClient"),
         ):
        no_client_res = svc.test_notification_channel(
            channel="wecom_aibot",
            items=items_payload,
        )
    assert no_client_res["success"] is False
    assert no_client_res["error_code"] == "client_not_running"

    # 3. Runtime-scheduler child process -> explicitly refused (never kicks off parent connection)
    with patch.dict("os.environ", {RUNTIME_SCHEDULER_CHILD_ENV: "1"}), \
         patch.object(wecom_mod, "WECOM_AIBOT_SDK_AVAILABLE", True):
        child_res = svc.test_notification_channel(
            channel="wecom_aibot",
            items=items_payload,
        )
    assert child_res["success"] is False
    assert child_res["error_code"] == "connection_not_owned"

    # 4. Running singleton with DIFFERENT credentials -> refused, active client untouched
    other_client = _make_real_wecom_singleton(bot_id="bot-other", secret="sec-other")
    other_client._running = True
    try:
        wecom_mod._wecom_aibot_client = other_client
        with patch.object(wecom_mod, "WECOM_AIBOT_SDK_AVAILABLE", True), \
             patch.object(other_client, "stop", side_effect=AssertionError("Must never stop active client")), \
             patch.object(other_client, "start_background", side_effect=AssertionError("Must never restart")):
            mismatch_res = svc.test_notification_channel(
                channel="wecom_aibot",
                items=items_payload,
            )
        assert mismatch_res["success"] is False
        assert mismatch_res["error_code"] == "credential_mismatch"
    finally:
        other_client._running = False
        wecom_mod._reset_wecom_aibot_client()

    # 5. Running singleton with MATCHING credentials -> sends via existing connection cleanly
    live_client = _make_real_wecom_singleton(bot_id="bot-1", secret="sec-1")
    sent_payloads = []

    async def _send_ok(chatid, body):
        sent_payloads.append((chatid, body))
        return {"errcode": 0, "errmsg": "ok"}

    with _running_event_loop() as loop:
        live_client._loop = loop
        live_client._handler._loop = loop
        live_client._sdk_client = SimpleNamespace(send_message=_send_ok)
        live_client._running = True
        wecom_mod._wecom_aibot_client = live_client
        try:
            with patch.object(wecom_mod, "WECOM_AIBOT_SDK_AVAILABLE", True), \
                 patch.object(live_client, "start_background", side_effect=AssertionError("Must never start")), \
                 patch.object(live_client, "stop", side_effect=AssertionError("Must never stop")):
                ok_res = svc.test_notification_channel(
                    channel="wecom_aibot",
                    items=items_payload,
                    timeout_seconds=5.0,
                )
        finally:
            live_client._running = False
            live_client._loop = None
            live_client._handler._loop = None
            live_client._handler.shutdown(wait=False)
            wecom_mod._reset_wecom_aibot_client()

    assert ok_res["success"] is True
    assert len(sent_payloads) == 1
    assert sent_payloads[0][0] == "chat-1"
    assert "DSA 通知测试" in sent_payloads[0][1]["markdown"]["content"]


def test_wecom_aibot_notification_test_enforces_timeout_seconds_across_auth_and_ack(tmp_path: Path):
    """OR-COR-26644ff7 / OR-COR-4f2db13f: timeout_seconds bounds BOTH wait_for_auth_ready
    and send ACK wait; expired auth budget must abort without sending late messages."""
    import bot.platforms.wecom_aibot as wecom_mod
    from src.core.config_manager import ConfigManager

    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    svc = SystemConfigService(manager=ConfigManager(env_path=env_file))
    items_payload = [
        {"key": "WECOM_AIBOT_BOT_ID", "value": "bot-to"},
        {"key": "WECOM_AIBOT_SECRET", "value": "sec-to"},
        {"key": "WECOM_AIBOT_PUSH_CHAT_ID", "value": "chat-to"},
    ]

    # Case A: Auth gate stays closed beyond timeout_seconds=1.0 -> aborts around 1s (NOT 10s),
    #         zero wire writes, zero quota consumed.
    client_auth_to = _make_real_wecom_singleton(bot_id="bot-to", secret="sec-to")
    send_calls_a = []

    async def _send_a(chatid, body):
        send_calls_a.append((chatid, body))
        return {"errcode": 0}

    with _running_event_loop() as loop:
        client_auth_to._loop = loop
        client_auth_to._handler._loop = loop
        client_auth_to._sdk_client = SimpleNamespace(send_message=_send_a)
        client_auth_to._auth_ready_event = threading.Event()  # Closed gate
        client_auth_to._running = True
        wecom_mod._wecom_aibot_client = client_auth_to
        try:
            started = time.monotonic()
            with patch.object(wecom_mod, "WECOM_AIBOT_SDK_AVAILABLE", True):
                res_a = svc.test_notification_channel(
                    channel="wecom_aibot",
                    items=items_payload,
                    timeout_seconds=1.0,
                )
            elapsed_a = time.monotonic() - started
        finally:
            client_auth_to._running = False
            client_auth_to._loop = None
            client_auth_to._handler._loop = None
            client_auth_to._handler.shutdown(wait=False)
            wecom_mod._reset_wecom_aibot_client()

    assert res_a["success"] is False
    assert elapsed_a < 2.5, f"Auth wait ignored timeout_seconds=1.0 (took {elapsed_a:.2f}s)"
    assert send_calls_a == []
    assert client_auth_to._handler._outbound_minute_limiter.get_remaining("chat-to") == 30

    # Case B: Auth completes in 0.25s, ACK stalls for 5s with timeout_seconds=1.0 ->
    #         aborts around ~1.0s total (NOT 15s default ACK timeout).
    client_ack_to = _make_real_wecom_singleton(bot_id="bot-to", secret="sec-to")
    send_calls_b = []

    async def _send_slow_ack(chatid, body):
        send_calls_b.append(chatid)
        await asyncio.sleep(5.0)
        return {"errcode": 0}

    with _running_event_loop() as loop:
        client_ack_to._loop = loop
        client_ack_to._handler._loop = loop
        client_ack_to._sdk_client = SimpleNamespace(send_message=_send_slow_ack)
        client_ack_to._auth_ready_event = threading.Event()
        client_ack_to._running = True
        wecom_mod._wecom_aibot_client = client_ack_to

        def _auth_soon():
            time.sleep(0.25)
            client_ack_to._on_authenticated()

        auth_thread = threading.Thread(target=_auth_soon, daemon=True)
        auth_thread.start()
        try:
            started = time.monotonic()
            with patch.object(wecom_mod, "WECOM_AIBOT_SDK_AVAILABLE", True):
                res_b = svc.test_notification_channel(
                    channel="wecom_aibot",
                    items=items_payload,
                    timeout_seconds=1.0,
                )
            elapsed_b = time.monotonic() - started
        finally:
            auth_thread.join(timeout=2)
            client_ack_to._running = False
            client_ack_to._loop = None
            client_ack_to._handler._loop = None
            client_ack_to._handler.shutdown(wait=False)
            wecom_mod._reset_wecom_aibot_client()

    assert res_b["success"] is False
    assert send_calls_b == ["chat-to"]
    assert elapsed_b < 2.5, f"ACK wait ignored remaining timeout_seconds=1.0 budget (took {elapsed_b:.2f}s)"


def test_jpy_and_krw_currency_suffixes_never_mislabel_as_rmb():
    assert NotificationService._format_amount_cn(3.5e12, "JPY") == "35000.00 亿日元"
    assert NotificationService._format_per_share(45.0, "JPY") == "45.0000 日元"
    assert NotificationService._format_amount_cn(7.9e13, "KRW") == "790000.00 亿韩元"
    assert NotificationService._format_per_share(1444.0, "KRW") == "1444.0000 韩元"
    assert NotificationService._format_amount_cn(1.2e9, "AUD") == "12.00 亿澳元"
    assert NotificationService._format_amount_cn(2.8e12, "TWD") == "28000.00 亿新台币"


def test_dingtalk_stream_sends_reply_when_at_user_false_or_sender_nick_empty():
    import bot.platforms.dingtalk_stream as dt_mod

    if not dt_mod.DINGTALK_STREAM_AVAILABLE:
        pytest.skip("dingtalk-stream not installed")

    parent = dt_mod.DingtalkStreamHandler(
        on_message=lambda _msg: BotResponse.markdown_response("分析结果正文", at_user=False)
    )
    chatbot = parent.create_handler()
    incoming = SimpleNamespace(
        text=SimpleNamespace(content="/status"),
        conversation_type="1",
        sender_nick="",
        msg_id="m1",
        sender_id="u1",
        conversation_id="c1",
        session_webhook="https://oapi.dingtalk.com/robot/sendBySession",
    )
    callback = SimpleNamespace(data={})

    with patch.object(dt_mod.dingtalk_stream.ChatbotMessage, "from_dict", return_value=incoming), \
         patch.object(chatbot, "reply_markdown") as mock_md, \
         patch.object(chatbot, "reply_text") as mock_txt:
        status, _ = asyncio.run(chatbot.process(callback))

    assert status == dt_mod.AckMessage.STATUS_OK
    mock_md.assert_called_once_with(
        title="股票分析助手",
        text="分析结果正文",
        incoming_message=incoming,
    )
    mock_txt.assert_not_called()


def test_seven_market_codes_and_chinese_prefixes_across_ask_research_and_models():
    # 1. Chinese prefix commands in BotMessage
    msg_wl = BotMessage(
        platform="wecom",
        message_id="1",
        user_id="u",
        user_name="u",
        chat_id="c",
        chat_type=ChatType.PRIVATE,
        content="自选 add 7203.T",
    )
    assert msg_wl.get_command_and_args("/") == ("watchlist", ["add", "7203.T"])

    msg_ask = BotMessage(
        platform="wecom",
        message_id="2",
        user_id="u",
        user_name="u",
        chat_id="c",
        chat_type=ChatType.PRIVATE,
        content="问股 005930.KS 缠论",
    )
    assert msg_ask.get_command_and_args("/") == ("ask", ["005930.KS", "缠论"])

    # 2. AskCommand accepts JP, KR, TW, AU, suffixed CN/HK, and rejects invalid shapes
    ask = AskCommand()
    for valid_args in (
        ["7203.T"],
        ["005930.KS", "vs", "2330.TW"],
        ["BHP.AX,", "600519.SH", "波浪理论"],
        ["00700.HK"],
        ["sh000016"],
    ):
        assert ask.validate_args(valid_args) is None, f"Expected valid: {valid_args}"

    raw_codes, rest = ask._merge_code_args(["7203.T,", "005930.KS", "缠论"])
    assert ask._parse_stock_codes(raw_codes) == ["7203.T", "005930.KS"]
    assert rest == ["缠论"]

    for bad_args in (["600519.BJ"], ["SH000858"], ["1234"], ["us1"]):
        assert ask.validate_args(bad_args) is not None, f"Expected invalid: {bad_args}"

    # 3. ResearchCommand detects 7-market codes while keeping Chinese topic queries intact
    assert _resolve_research_stock_code("7203.T") == "7203.T"
    assert _resolve_research_stock_code("005930.KS") == "005930.KS"
    assert _resolve_research_stock_code("2330.TW") == "2330.TW"
    assert _resolve_research_stock_code("BHP.AX") == "BHP.AX"
    assert _resolve_research_stock_code("600519.SH") == "600519.SH"
    assert _resolve_research_stock_code("新能源板块前景分析") is None

    rc = ResearchCommand()
    fake_agent = MagicMock()
    fake_agent.research.return_value = SimpleNamespace(
        timed_out=False,
        success=True,
        sub_questions=["q1"],
        findings_count=3,
        duration_s=1.2,
        total_tokens=500,
        report="Toyota fundamentals strong.",
    )
    with patch("bot.commands.research.get_config", return_value=SimpleNamespace(agent_mode=True)), \
         patch("src.agent.factory.get_tool_registry", return_value=MagicMock()), \
         patch("src.agent.llm_adapter.LLMToolAdapter", return_value=MagicMock()), \
         patch("src.agent.research.ResearchAgent", return_value=fake_agent):
        resp = rc.execute(msg_ask, ["7203.T", "近期汇率影响"])
    assert resp.markdown is True
    assert "Stock: 7203.T" in resp.text
    fake_agent.research.assert_called_once()
    assert fake_agent.research.call_args.args[1] == {"stock_code": "7203.T", "stock_name": ""}
