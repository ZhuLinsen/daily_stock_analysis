# -*- coding: utf-8 -*-
"""Unit tests for PR-1 multi-platform structured report renderers & senders.

Covers:
1. Institutional Email card HTML (`templates/email_report.html.j2` +
   `src/services/email_card_renderer.py` + `EmailSender.send_to_email(viewmodel=...)`).
2. Feishu Card JSON 2.0 (`src/services/feishu_card_builder.py` +
   `FeishuSender.send_to_feishu(viewmodel=...)`, including wire-size budgeting
   and automatic fallback to Card 1.0 on API rejection).
3. Telegram HTML (`src/services/telegram_html_renderer.py` +
   `TelegramSender.send_to_telegram(viewmodel=...)`, including 4096 UTF-16
   budgeting, `<blockquote expandable>`, and entity-error plain-text fallback).
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

from src.formatters import format_slack_mrkdwn, markdown_to_plain_text, utf16_len
from src.notification import NotificationChannel, NotificationService
from src.notification_sender.custom_webhook_sender import CustomWebhookSender
from src.notification_sender.dingtalk_sender import DingtalkSender
from src.notification_sender.discord_sender import DiscordSender
from src.notification_sender.email_sender import EmailSender
from src.notification_sender.feishu_sender import FeishuSender
from src.notification_sender.gotify_sender import GotifySender
from src.notification_sender.pushplus_sender import PushplusSender
from src.notification_sender.serverchan3_sender import Serverchan3Sender
from src.notification_sender.telegram_sender import TelegramSender
from src.notification_sender.wechat_sender import WechatSender
from src.notification_sender.wecom_aibot_sender import WecomAibotSender
from src.services.email_card_renderer import render_email_card_html
from src.services.feishu_card_builder import (
    build_feishu_cards_v2,
    extract_card_v2_fallback_markdown,
)
from src.services.report_viewmodel import (
    AttributionVM,
    AttributionWeightVM,
    BoardMoverVM,
    ChecklistItemVM,
    ChecklistVM,
    DashboardReportViewModel,
    IndexVM,
    MarketReviewViewModel,
    MetricVM,
    SniperLevelVM,
    StockReportViewModel,
    split_level_note,
)
from src.services.telegram_html_renderer import (
    render_telegram_html_chunks,
    strip_telegram_html_tags,
)
from src.services.wecom_markdown_renderer import render_wecom_markdown_chunks


def _sample_market_review(*, board_kind: str = "题材", lang: str = "zh") -> MarketReviewViewModel:
    return MarketReviewViewModel(
        report_date="2026-04-20",
        report_language=lang,
        title="2026-04-20 大盘复盘",
        indices=(
            IndexVM(
                name="上证指数",
                code="000001.SH",
                close="3,345.67",
                change_pct="+0.85%",
                tone="up",
                extras=(MetricVM("振幅", "1.42%"), MetricVM("成交额", "6,240亿")),
            ),
            IndexVM(
                name="深证成指",
                code="399001.SZ",
                close="10,612.34",
                change_pct="+1.26%",
                tone="up",
                extras=(MetricVM("振幅", "1.88%"), MetricVM("成交额", "8,990亿")),
            ),
            IndexVM(
                name="创业板指",
                code="399006.SZ",
                close="2,185.10",
                change_pct="-0.32%",
                tone="down",
                extras=(MetricVM("振幅", "2.15%"), MetricVM("成交额", "4,120亿")),
            ),
        ),
        breadth=(
            MetricVM("上涨", "3,820", "up"),
            MetricVM("下跌", "1,310", "down"),
            MetricVM("平盘", "215", "neutral"),
            MetricVM("涨停", "92", "up"),
            MetricVM("跌停", "8", "down"),
            MetricVM("成交额", "15,230亿", "neutral"),
        ),
        leading_boards=(
            BoardMoverVM("算力光模块", "+4.85%", "up"),
            BoardMoverVM("CPO概念", "+4.20%", "up"),
            BoardMoverVM("液冷服务器", "+3.65%", "up"),
        ),
        lagging_boards=(
            BoardMoverVM("煤炭开采", "-1.85%", "down"),
            BoardMoverVM("银行", "-0.92%", "down"),
            BoardMoverVM("高速公路", "-0.78%", "down"),
        ),
        board_kind_label=board_kind,
        summary_markdown=(
            "## 2026-04-20 大盘复盘\n\n"
            "### 市场总结\n"
            "两市放量普涨，成交额重回 1.5 万亿上方。\n\n"
            "#### 领涨题材 Top 5\n"
            "| 排名 | 题材 | 涨跌幅 |\n"
            "|------|------|--------|\n"
            "| 1 | 算力光模块 | +4.85% |\n\n"
            "### 后市展望\n"
            "- 关注量能能否持续站稳 1.4 万亿。\n"
            "- [光模块业绩超预期](https://example.com/news)（财联社）\n"
        ),
        markdown_fallback="# 2026-04-20 大盘复盘\n\nfallback",
    )


def _sample_stock(
    *,
    code: str = "600105",
    name: str = "永鼎股份",
    action: str = "buy",
    bucket: str = "buy",
    tone: str = "buy",
    signal_text: str = "买入",
    score: int = 78,
    has_urgent_risk: bool = False,
    lang: str = "zh",
) -> StockReportViewModel:
    return StockReportViewModel(
        code=code,
        name=name,
        report_language=lang,
        action=action,
        decision_bucket=bucket,
        tone=tone,
        signal_text=signal_text,
        signal_emoji="🟢" if tone == "buy" else "🔴",
        sentiment_score=score,
        trend_prediction="强势多头",
        current_price="24.60",
        change_pct="+3.45%" if tone == "buy" else "-2.80%",
        change_tone="up" if tone == "buy" else "down",
        one_sentence="光通信主升浪确立，回踩MA5低吸，严格以22.40元为止损底线。",
        time_sensitivity="本周内有效",
        risk_alerts=("短期乖离率偏高，切忌追高", "注意大盘量能衰减风险"),
        catalysts=("800G光模块订单放量", "超导带材产能释放"),
        has_urgent_risk=has_urgent_risk,
        position_no="等待回踩 23.30 元附近分批介入",
        position_has="持股待涨，跌破 22.40 元坚决止损",
        sniper_levels=(
            SniperLevelVM("ideal_buy", "理想买点", "23.30元", "回踩MA5获得有效支撑", "buy"),
            SniperLevelVM("secondary_buy", "次优买点", "22.85元", "MA10强支撑位", "secondary"),
            SniperLevelVM("stop_loss", "止损位", "22.40元", "跌破前期平台下沿", "stop"),
            SniperLevelVM("take_profit", "目标位", "27.80元", "前高阻力区", "target"),
        ),
        position_size="15%-20%",
        entry_plan="分两批建仓，首仓10%",
        risk_control="单笔亏损不超过总资金2%",
        checklist=ChecklistVM(
            items=(
                ChecklistItemVM("warn", "⚠️", "乖离率偏高（+4.8%）"),
                ChecklistItemVM("missing", "ℹ️", "筹码集中度待刷新"),
                ChecklistItemVM("pass", "✅", "均线多头排列（MA5 > MA10 > MA20）"),
                ChecklistItemVM("pass", "✅", "量能温和放大"),
            ),
            summary="2项通过 · 1项注意 · 1项缺失",
            warn_count=1,
            missing_count=1,
            pass_count=2,
        ),
        attribution=AttributionVM(
            weights=(
                AttributionWeightVM("technical_indicators", "技术面", 45),
                AttributionWeightVM("news_sentiment", "舆情面", 25),
                AttributionWeightVM("fundamentals", "基本面", 20),
                AttributionWeightVM("market_conditions", "市场环境", 10),
            ),
            line="技术面 45% · 舆情面 25% · 基本面 20% · 市场环境 10%",
            bull_signal="放量突破箱体上沿且MACD金叉",
            bear_signal="短线获利盘回吐压力",
        ),
        snapshot_items=(
            MetricVM("当前价", "24.60", "up"),
            MetricVM("涨跌幅", "+3.45%", "up"),
            MetricVM("量比", "1.65"),
            MetricVM("换手率", "8.42%"),
        ),
        technicals=(
            MetricVM("均线排列", "多头排列"),
            MetricVM("MA5", "23.48"),
            MetricVM("MA10", "22.90"),
            MetricVM("MA20", "21.80"),
            MetricVM("乖离率", "+4.77% 偏高", "warn"),
            MetricVM("筹码", "获利比例 78.2% · 平均成本 22.80 · 90%集中度 8.5% · 筹码健康"),
        ),
        news_items=(
            MetricVM("业绩预期", "Q1营收同比+28%"),
            MetricVM("最新动态", "光通信与超导业务双轮驱动"),
        ),
        sectors=("光通信", "算力概念", "超导概念"),
        data_sources="efinance, akshare, tavily",
        model_used="gemini-2.5-pro",
        empty_news_disclosure="",
        financials=(MetricVM("市盈率(TTM)", "32.5"), MetricVM("营收同比", "+28.4%")),
        dividend=(MetricVM("股息率", "1.20%"),),
    )


def _sample_dashboard(*, include_market: bool = True, stocks=None, lang: str = "zh") -> DashboardReportViewModel:
    stock_tuple = tuple(
        stocks
        if stocks is not None
        else (
            _sample_stock(
                code="600519",
                name="贵州茅台",
                action="sell",
                bucket="sell",
                tone="sell",
                signal_text="减仓",
                score=42,
                has_urgent_risk=True,
                lang=lang,
            ),
            _sample_stock(code="600105", name="永鼎股份", lang=lang),
        )
    )
    buy_n = sum(1 for s in stock_tuple if s.decision_bucket == "buy")
    sell_n = sum(1 for s in stock_tuple if s.decision_bucket == "sell")
    return DashboardReportViewModel(
        report_date="2026-04-20",
        generated_at="2026-04-20 18:05",
        report_language=lang,
        title="2026-04-20 股票智能分析决策日报",
        single_stock=len(stock_tuple) == 1,
        summary_only=False,
        total=len(stock_tuple),
        buy_count=buy_n,
        hold_count=len(stock_tuple) - buy_n - sell_n,
        sell_count=sell_n,
        alert_count=sum(1 for s in stock_tuple if s.has_urgent_risk),
        stocks=stock_tuple,
        market_status_line="A股放量走强 · 算力领涨",
        models_used=("gemini-2.5-pro",),
        disclaimer="AI分析仅供参考，不构成投资建议。",
        market_review=_sample_market_review(lang=lang) if include_market else None,
        markdown_fallback="# fallback markdown",
    )


# ---------------------------------------------------------------------------
# 1. Institutional Email Card HTML Tests
# ---------------------------------------------------------------------------


def test_email_card_html_combined_report_structure_and_size():
    vm = _sample_dashboard(include_market=True)
    html_doc = render_email_card_html(vm)
    assert html_doc is not None

    # Gmail clipping budget (<55KB for Market Review + 2 stocks after style tightening)
    size_bytes = len(html_doc.encode("utf-8"))
    assert size_bytes < 55_000, f"Email HTML too large: {size_bytes} bytes"

    # Pure email-safe HTML tables only: NO flex, NO grid, NO SVG, NO overflow-x:auto
    lowered = html_doc.lower()
    assert "display:flex" not in lowered and "display: flex" not in lowered
    assert "display:grid" not in lowered and "display: grid" not in lowered
    assert "<svg" not in lowered
    assert "overflow-x" not in lowered

    # Institutional hero banner + real board_kind_label ("题材") + full stock & market fields
    assert "#0f172a" in lowered
    assert "领涨题材" in html_doc
    assert "领跌题材" in html_doc
    assert "算力光模块" in html_doc
    assert "永鼎股份" in html_doc and "贵州茅台" in html_doc
    # Stop-loss prominently bordered in red
    assert "2px solid #dc2626" in html_doc
    assert "22.40元" in html_doc
    # Long chip structure promoted to full-width row (not squeezed into half-cell)
    assert "获利比例 78.2%" in html_doc
    # Financials, catalysts, sectors, data sources preserved
    assert "市盈率(TTM)" in html_doc
    assert "股息率" in html_doc
    assert "800G光模块订单放量" in html_doc
    assert "光通信" in html_doc
    assert "efinance, akshare, tavily" in html_doc
    # Orphaned markdown table heading should NOT appear in summary box
    assert "领涨题材 Top 5" not in html_doc
    assert "光模块业绩超预期" in html_doc


def test_email_card_dark_mode_and_single_stock_pushplus_budget():
    from src.notification_sender.pushplus_sender import PUSHPLUS_HTML_CARD_MAX_BYTES

    vm = _sample_dashboard(include_market=False, stocks=(_sample_stock(),))
    html_doc = render_email_card_html(vm)
    assert html_doc is not None
    assert len(html_doc.encode("utf-8")) <= PUSHPLUS_HTML_CARD_MAX_BYTES
    assert "作战点位" in html_doc
    assert '<meta name="color-scheme" content="light dark">' in html_doc
    assert '<meta name="supported-color-schemes" content="light dark">' in html_doc
    dark = html_doc.split("@media (prefers-color-scheme: dark){", 1)[1].split("}}", 1)[0]
    assert ".card{background:#1e293b;color:#f1f5f9" in dark
    assert ".red{color:#fecaca" in dark and ".green{color:#a7f3d0" in dark
    assert "[data-ogsc] .card" in html_doc and "[data-ogsb] .card" in html_doc
    # Without the stylesheet, the entire report below the hero must inherit client colors.
    content = html_doc.split('class="card"', 1)[1]
    assert 'class="w tint red"' in content
    assert 'class="w tint green"' in content
    assert not re.search(r'style="[^"]*\bcolor:', content)


def test_long_execution_levels_preserve_conditions_across_channels():
    stock = _sample_stock()
    conditions = "（均线重叠支撑区），等待缩量（量比<0.8）且日线确认企稳"
    price, note = split_level_note("18.20-18.60" + conditions)
    levels = (replace(stock.sniper_levels[0], price=price, note=note), *stock.sniper_levels[1:])
    position = "首次不超过两成，确认后再分批调整，已有仓位保持不变，避免追高"
    vm = _sample_dashboard(include_market=False, stocks=(replace(stock, sniper_levels=levels, position_size=position),))

    for webview in (False, True):
        html = render_email_card_html(vm, webview=webview)
        section = html.split("作战点位", 1)[1].split("仓位与执行纪律", 1)[0]
        assert section.count('colspan="2"') == 4
        assert "word-break:keep-all" not in section
        assert ">18.20-18.60</div>" in section and conditions.replace("<", "&lt;") in section
        assert re.search(r'<span class="tint blue"[^>]*overflow-wrap:anywhere[^>]*>' + position, html)

    telegram = "\n".join(render_telegram_html_chunks(vm))
    assert f"<b>{price}</b>{conditions.replace('<', '&lt;')}" in telegram
    wecom = "\n".join(render_wecom_markdown_chunks(vm))
    assert f'**{price}**' in wecom and f'<font color="comment">{conditions}</font>' in wecom
    feishu = json.dumps(build_feishu_cards_v2(vm), ensure_ascii=False)
    assert f"**{price}**" in feishu and f"<font color='grey'>{conditions}</font>" in feishu


def test_wecom_long_stop_note_keeps_each_color_span_balanced():
    stock = _sample_stock()
    price, note = split_level_note("18.50元（收盘确认）" + "调整仓位" * 110)
    levels = (replace(stock.sniper_levels[2], price=price, note=note),)
    vm = _sample_dashboard(include_market=False, stocks=(replace(stock, sniper_levels=levels),))
    chunks = render_wecom_markdown_chunks(vm, max_bytes=512)
    for chunk in chunks:
        assert len(chunk.encode("utf-8")) <= 512
        assert chunk.count("<font ") == chunk.count("</font>")
    plain = re.sub(r"</?font[^>]*>", "", "".join(chunks))
    assert price in plain and note in plain


def test_pushplus_html_only_card_fits_before_and_after_long_level_wrapping():
    from src.notification_sender.pushplus_sender import PUSHPLUS_HTML_CARD_MAX_BYTES

    stock = _sample_stock()
    extra = "a" * 1719
    first = stock.sniper_levels[0]
    levels = (replace(first, note=first.note + extra), *stock.sniper_levels[1:])
    vm = _sample_dashboard(include_market=False, stocks=(replace(stock, sniper_levels=levels),))
    sender = PushplusSender(SimpleNamespace(pushplus_token="tok", pushplus_topic=None, pushplus_max_bytes=20000))
    with patch("src.notification_sender.pushplus_sender.requests.post") as post:
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"code": 200}
        assert sender.send_to_pushplus("", viewmodel=vm)
    post.assert_called_once()
    payload = post.call_args.kwargs["json"]
    assert payload["template"] == "html" and extra in payload["content"]
    assert len(payload["content"].encode("utf-8")) <= PUSHPLUS_HTML_CARD_MAX_BYTES


def test_email_short_levels_pair_and_unpaired_or_verbose_levels_use_full_width():
    stock = _sample_stock()
    for levels, full_rows in (
        (stock.sniper_levels, 0),
        (stock.sniper_levels[:3], 1),
        ((replace(stock.sniper_levels[0], price="MA10/VWAP" * 8), stock.sniper_levels[1]), 2),
    ):
        vm = _sample_dashboard(include_market=False, stocks=(replace(stock, sniper_levels=levels),))
        html = render_email_card_html(vm)
        section = html.split("作战点位", 1)[1].split("仓位与执行纪律", 1)[0]
        assert section.count('colspan="2"') == full_rows
        assert section.count('class="c50') == len(levels) - full_rows


def test_email_card_html_escapes_untrusted_text():
    evil_stock = _sample_stock(name='<script>alert("xss")</script>')
    vm = _sample_dashboard(include_market=False, stocks=(evil_stock,))
    html_doc = render_email_card_html(vm)
    assert html_doc is not None
    assert "<script>" not in html_doc
    assert "&lt;script&gt;" in html_doc


def test_email_card_html_standalone_market_review_no_duplicate_title():
    mv = _sample_market_review(board_kind="题材")
    html_doc = render_email_card_html(mv)
    assert html_doc is not None
    # Title appears in <title> and hero banner, NOT duplicated as a third card heading
    assert html_doc.count("2026-04-20 大盘复盘") == 2


def test_email_sender_uses_card_html_when_viewmodel_provided_and_falls_back_when_none():
    cfg = SimpleNamespace(
        email_sender="bot@qq.com",
        email_password="secret",
        email_receivers=["user@qq.com"],
        email_sender_name="DSA",
        stock_email_groups=[],
    )
    sender = EmailSender(cfg)
    vm = _sample_dashboard(include_market=False)

    sent_messages = []

    class _FakeSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def login(self, u, p):
            pass

        def send_message(self, msg):
            sent_messages.append(msg)

        def quit(self):
            pass

    with patch("src.notification_sender.email_sender.smtplib.SMTP_SSL", _FakeSMTP):
        assert sender.send_to_email("# raw md", viewmodel=vm) is True
        assert sender.send_to_email("# raw md") is True

    assert len(sent_messages) == 2
    card_html_part = sent_messages[0].get_payload()[1].get_payload(decode=True).decode("utf-8")
    md_html_part = sent_messages[1].get_payload()[1].get_payload(decode=True).decode("utf-8")
    assert "DAILY STOCK ANALYSIS" in card_html_part
    assert "2px solid #dc2626" in card_html_part
    assert "DAILY STOCK ANALYSIS" not in md_html_part
    # Default subject backward-compatible
    assert "股票智能分析报告" in str(sent_messages[0]["Subject"])


# ---------------------------------------------------------------------------
# 2. Feishu Card JSON 2.0 Tests
# ---------------------------------------------------------------------------


def test_feishu_card_v2_schema_elements_and_wire_budget():
    vm = _sample_dashboard(include_market=True)
    cards = build_feishu_cards_v2(
        vm,
        web_url="https://dsa.example.com/reports",
        keyword="[DSA]",
        max_card_bytes=18_500,
    )
    # Market review card + 1 or 2 stock cards (auto-split cleanly under 18.5KB ASCII wire bytes)
    assert len(cards) >= 2
    for card in cards:
        assert card["schema"] == "2.0"
        assert card["config"]["width_mode"] == "fill"
        header = card["header"]
        assert "title" in header and "template" in header
        assert len(header.get("text_tag_list", [])) <= 3
        wire_bytes = len(json.dumps(card, ensure_ascii=True).encode("utf-8"))
        assert wire_bytes <= 18_500, f"Card exceeded budget: {wire_bytes}"
        # Keyword present in body for webhook keyword security
        body_str = json.dumps(card["body"], ensure_ascii=False)
        assert "[DSA]" in body_str

    # Check market review card uses real board_kind_label ("题材") and collapsible_panel
    mv_card = cards[0]
    mv_str = json.dumps(mv_card, ensure_ascii=False)
    assert "领涨题材" in mv_str
    assert any(el.get("tag") == "column_set" for el in mv_card["body"]["elements"])
    assert any(el.get("tag") == "collapsible_panel" for el in mv_card["body"]["elements"])

    # Check stock card has column_set sniper grid + red stop-loss + collapsible_panel with financials
    stock_str = json.dumps(cards[1:], ensure_ascii=False)
    assert "column_set" in stock_str
    assert "collapsible_panel" in stock_str
    assert "22.40元" in stock_str
    assert "市盈率(TTM)" in stock_str
    assert "open_url" in stock_str


def test_feishu_sender_webhook_v2_and_auto_fallback_to_v1_on_api_error():
    cfg = SimpleNamespace(
        feishu_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test",
        feishu_webhook_secret="",
        feishu_webhook_keyword="",
        feishu_max_bytes=20000,
        feishu_send_as_file=False,
        webhook_verify_ssl=True,
        feishu_app_id=None,
        feishu_app_secret=None,
        feishu_chat_id=None,
        feishu_domain="feishu",
        web_ui_url="",
    )
    sender = FeishuSender(cfg)
    vm = _sample_dashboard(include_market=False, stocks=(_sample_stock(),))

    # Case A: Webhook accepts Card 2.0
    posted = []

    def _ok_post(url, json=None, **kwargs):
        posted.append(json)
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"code": 0}
        return resp

    with patch("src.notification_sender.feishu_sender.requests.post", side_effect=_ok_post):
        assert sender.send_to_feishu("# fallback md", viewmodel=vm) is True
    assert len(posted) == 1
    assert posted[0]["card"]["schema"] == "2.0"

    # Case B: Webhook rejects Card 2.0 -> automatically falls back to Card 1.0!
    posted_fb = []

    def _reject_v2_accept_v1(url, json=None, **kwargs):
        posted_fb.append(json)
        resp = MagicMock(status_code=200)
        if json and isinstance(json.get("card"), dict) and json["card"].get("schema") == "2.0":
            resp.json.return_value = {"code": 200671, "msg": "schema 2.0 unsupported"}
        else:
            resp.json.return_value = {"code": 0}
        return resp

    with patch("src.notification_sender.feishu_sender.requests.post", side_effect=_reject_v2_accept_v1):
        assert sender.send_to_feishu("# 决策日报\n\n永鼎股份 买入", viewmodel=vm) is True

    assert len(posted_fb) == 2
    assert posted_fb[0]["card"]["schema"] == "2.0"
    assert "schema" not in posted_fb[1]["card"]  # Card 1.0 fallback succeeded!


def test_feishu_sender_app_bot_v2_and_auto_fallback_to_v1_on_rejection():
    cfg = SimpleNamespace(
        feishu_webhook_url=None,
        feishu_webhook_secret="",
        feishu_webhook_keyword="",
        feishu_max_bytes=20000,
        feishu_send_as_file=False,
        webhook_verify_ssl=True,
        feishu_app_id="cli_test",
        feishu_app_secret="sec_test",
        feishu_chat_id="oc_chat_1",
        feishu_domain="feishu",
        web_ui_url="",
    )
    sender = FeishuSender(cfg)
    vm = _sample_dashboard(include_market=False, stocks=(_sample_stock(),))

    sent_payloads = []

    def _fake_app_send_raw(client, msg_type, content_json):
        sent_payloads.append((msg_type, content_json))
        parsed = json.loads(content_json)
        # Reject Card 2.0 on first call, accept Card 1.0 fallback
        return parsed.get("schema") != "2.0"

    with patch.object(sender, "_ensure_app_client", return_value=object()), \
         patch.object(
             sender,
             "_app_card_request_bytes",
             side_effect=lambda s: len(
                 json.dumps(
                     {"receive_id": "oc_chat_1", "msg_type": "interactive", "content": s, "uuid": "0" * 36},
                     ensure_ascii=False,
                 ).encode("utf-8")
             ),
         ), \
         patch.object(sender, "_app_send_raw", side_effect=_fake_app_send_raw):
        assert sender.send_to_feishu("# 决策日报\n\n永鼎股份 买入", viewmodel=vm) is True

    assert len(sent_payloads) == 2
    assert json.loads(sent_payloads[0][1])["schema"] == "2.0"
    assert "schema" not in json.loads(sent_payloads[1][1])


def test_email_card_html_single_stock_summary_only_and_five_stock_budget():
    single_vm = replace(
        _sample_dashboard(include_market=False, stocks=(_sample_stock(),)),
        summary_only=True,
    )
    single_html = render_email_card_html(single_vm)
    assert single_html is not None
    assert "永鼎股份" in single_html
    assert "600105" in single_html
    assert "光通信主升浪确立" in single_html
    # Detail-only battle plan section should stay hidden in summary_only mode
    assert "作战点位" not in single_html

    five_stocks = tuple(
        _sample_stock(code=f"60010{i}", name=f"样本标的{i}", score=70 + i)
        for i in range(5)
    )
    five_vm = _sample_dashboard(include_market=True, stocks=five_stocks)
    five_html = render_email_card_html(five_vm)
    assert five_html is not None
    assert len(five_html.encode("utf-8")) < 102_000, (
        f"5-stock + market review HTML exceeded Gmail 102KB clip line: {len(five_html.encode('utf-8'))}"
    )


def test_telegram_summary_only_paginates_all_stocks_and_flattens_unicode_linebreaks():
    many_stocks = tuple(
        _sample_stock(code=f"600{i:03d}", name=f"标的{i}\r\u2028测\u2029试", score=60 + (i % 35))
        for i in range(45)
    )
    vm = replace(_sample_dashboard(include_market=False, stocks=many_stocks), summary_only=True)
    chunks = render_telegram_html_chunks(vm, max_utf16=1200)
    assert len(chunks) >= 2
    joined = "\n".join(chunks)
    for ch in chunks:
        assert utf16_len(ch) <= 1200
        assert ch.count("<b>") == ch.count("</b>")
        assert ch.count("<code>") == ch.count("</code>")
        assert "\r" not in ch and "\u2028" not in ch and "\u2029" not in ch
    # Zero stocks dropped across paginated summary chunks
    for i in range(45):
        assert f"600{i:03d}" in joined

    # Non-summary stock with \r / \u2028 / \u2029 inside one_sentence under tight budget stays tag-balanced
    tricky = replace(
        _sample_stock(),
        one_sentence="第一段结论\r第二段结论\u2028第三段结论\u2029第四段结论",
    )
    tricky_vm = _sample_dashboard(include_market=False, stocks=(tricky,))
    tricky_chunks = render_telegram_html_chunks(tricky_vm, max_utf16=420)
    assert len(tricky_chunks) >= 1
    for ch in tricky_chunks:
        assert utf16_len(ch) <= 420
        assert ch.count("<b>") == ch.count("</b>")
        assert ch.count("<blockquote") == ch.count("</blockquote>")


def test_feishu_card_v2_lossless_pagination_never_drops_panel_data():
    heavy_news = tuple(
        MetricVM(f"动态{i}", f"第{i}条重要业绩与行业催化详情内容，包含完整数据与跟踪要点。")
        for i in range(1, 25)
    )
    heavy_stock = replace(_sample_stock(), news_items=heavy_news)
    vm = _sample_dashboard(include_market=False, stocks=(heavy_stock,))

    cards = build_feishu_cards_v2(vm, max_card_bytes=4500, ensure_ascii_budget=True)
    assert len(cards) >= 2
    for card in cards:
        assert card["schema"] == "2.0"
        assert len(json.dumps(card, ensure_ascii=True).encode("utf-8")) <= 4500

    combined_text = json.dumps(cards, ensure_ascii=False)
    # 100% of financials, tail news, and data sources preserved across continuation cards!
    assert "市盈率(TTM)" in combined_text
    assert "动态24" in combined_text
    assert "efinance, akshare, tavily" in combined_text

    # When max_card_bytes is impossibly small for lossless Card 2.0, return [] to trigger Card 1.0 fallback
    assert build_feishu_cards_v2(vm, max_card_bytes=200, ensure_ascii_budget=True) == []


def test_feishu_webhook_timeout_does_not_duplicate_and_second_card_rejection_preserves_first():
    cfg = SimpleNamespace(
        feishu_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test",
        feishu_webhook_secret="",
        feishu_webhook_keyword="",
        feishu_max_bytes=20000,
        feishu_send_as_file=False,
        webhook_verify_ssl=True,
        feishu_app_id=None,
        feishu_app_secret=None,
        feishu_chat_id=None,
        feishu_domain="feishu",
        web_ui_url="",
    )
    sender = FeishuSender(cfg)
    single_vm = _sample_dashboard(include_market=False, stocks=(_sample_stock(),))

    # Case 1: Network Timeout on card 1 (ambiguous delivery) -> MUST NOT resend as Card 1.0!
    timeout_calls = []

    def _raise_timeout(url, json=None, **kwargs):
        timeout_calls.append(json)
        raise requests.exceptions.ReadTimeout("read timed out")

    with patch("src.notification_sender.feishu_sender.requests.post", side_effect=_raise_timeout):
        assert sender.send_to_feishu("# fallback md", viewmodel=single_vm) is False
    assert len(timeout_calls) == 1
    assert timeout_calls[0]["card"]["schema"] == "2.0"

    # Case 2: Multi-card batch where card 1 succeeds and card 2 is explicitly rejected ->
    # MUST fall back ONLY for card 2 and NEVER resend card 1!
    multi_vm = _sample_dashboard(include_market=True)
    multi_calls = []

    def _card1_ok_card2_v2_rejected(url, json=None, **kwargs):
        # Verify real outer wire size <= 20,000 bytes for every webhook request
        wire_bytes = len(requests.models.complexjson.dumps(json, allow_nan=False).encode("utf-8"))
        assert wire_bytes <= 20_000
        multi_calls.append(json)
        resp = MagicMock(status_code=200)
        if len(multi_calls) == 2 and isinstance(json.get("card"), dict) and json["card"].get("schema") == "2.0":
            resp.json.return_value = {"code": 200671, "msg": "card 2 schema rejected"}
        else:
            resp.json.return_value = {"code": 0}
        return resp

    with patch("src.notification_sender.feishu_sender.requests.post", side_effect=_card1_ok_card2_v2_rejected), \
         patch("src.notification_sender.feishu_sender.time.sleep"):
        assert sender.send_to_feishu("# full fallback", viewmodel=multi_vm) is True

    # Expected: card 1 (v2, ok) -> card 2 (v2, rejected) -> card 2 fallback (v1, ok)
    assert len(multi_calls) == 3
    assert multi_calls[0]["card"]["schema"] == "2.0"
    assert multi_calls[1]["card"]["schema"] == "2.0"
    assert "schema" not in multi_calls[2]["card"]
    # Card 1 (market review "上证指数") must NOT be resent in card 2's fallback!
    card2_fallback_str = json.dumps(multi_calls[2]["card"], ensure_ascii=False)
    assert "上证指数" not in card2_fallback_str
    assert "贵州茅台" in card2_fallback_str


def test_feishu_card_v2_forbids_saturated_column_backgrounds():
    """Guard against dark solid column_set backgrounds that swallow colored text on real Feishu."""
    forbidden = {
        "red", "green", "blue", "orange", "carmine",
        "turquoise", "purple", "indigo", "wathet", "yellow", "lime", "violet",
    }
    vm = _sample_dashboard(include_market=True)
    cards = build_feishu_cards_v2(vm)
    assert len(cards) >= 2

    def _check_elements(elems):
        for el in elems:
            if el.get("tag") == "column_set":
                for col in el.get("columns") or []:
                    bg = col.get("background_style")
                    assert bg not in forbidden, f"Forbidden saturated column background_style={bg!r}"
                    assert bg in {None, "grey", "default"}
                    _check_elements(col.get("elements") or [])
            elif el.get("tag") == "collapsible_panel":
                _check_elements(el.get("elements") or [])

    for card in cards:
        _check_elements(card["body"]["elements"])

    full_str = json.dumps(cards, ensure_ascii=False)
    assert "<text_tag color='red'>领涨题材</text_tag>" in full_str
    assert "<text_tag color='green'>领跌题材</text_tag>" in full_str
    assert "<text_tag color='red'>止损位</text_tag>" in full_str


def test_feishu_card_v2_panel_contrast_escaping_and_fallback_tag_stripping():
    tricky = _sample_stock(name="*ST示范 <at id=all>提醒</at>", code="600001")
    vm = _sample_dashboard(include_market=False, stocks=(tricky,))
    cards = build_feishu_cards_v2(vm)
    assert len(cards) == 1
    card = cards[0]

    # Collapsible panel uses default outer background so grey KPI cards inside keep contrast
    panels = [el for el in card["body"]["elements"] if el.get("tag") == "collapsible_panel"]
    assert panels and all(p.get("background_color") == "default" for p in panels)

    # Free text escapes *ST and strips <at id=all>
    vm_multi = _sample_dashboard(include_market=False, stocks=(tricky, _sample_stock()))
    multi_str = json.dumps(build_feishu_cards_v2(vm_multi), ensure_ascii=False)
    assert "<at id=all>" not in multi_str
    assert r"\*ST示范" in multi_str

    # Card 2.0 -> 1.0 fallback markdown strips <font> and <text_tag> tags cleanly
    fallback_md = extract_card_v2_fallback_markdown(card)
    assert "<font" not in fallback_md and "</font>" not in fallback_md
    assert "<text_tag" not in fallback_md and "</text_tag>" not in fallback_md
    assert "22.40元" in fallback_md


def _parse_commonmark_code_spans(text: str) -> list[str]:
    """Extract inline code span contents following CommonMark 0.31.2 section 6.1."""
    spans: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "\\" and i + 1 < n and text[i + 1] == "`":
            i += 2
            continue
        if text[i] != "`":
            i += 1
            continue
        open_end = i
        while open_end < n and text[open_end] == "`":
            open_end += 1
        fence_len = open_end - i
        j = open_end
        found_end = None
        while j < n:
            if text[j] != "`":
                j += 1
                continue
            run_end = j
            while run_end < n and text[run_end] == "`":
                run_end += 1
            if run_end - j == fence_len:
                found_end = (j, run_end)
                break
            j = run_end
        if found_end is None:
            i = open_end
            continue
        raw = text[open_end:found_end[0]].replace("\n", " ")
        if len(raw) >= 2 and raw.startswith(" ") and raw.endswith(" ") and raw.strip(" ") != "":
            raw = raw[1:-1]
        spans.append(raw)
        i = found_end[1]
    return spans


def test_feishu_card_v2_summary_only_and_footer_escape_untrusted_markdown():
    tricky_summary = replace(
        _sample_stock(
            name="*ST示范 <at id=all>提醒</at>",
            code="600`001",
            signal_text="买入~观察 <a href='https://evil.example'>x</a>",
        ),
        one_sentence="关注 *MA5* 与 `支撑` <at id=all>全员</at> ~风险~ <font color='red'>x</font>",
    )
    double_bt_stock = replace(
        _sample_stock(name="双反引号股份", code="600``002"),
        one_sentence="  <at id=all></at>  ",
    )
    edge_bt_backslash_stock = replace(
        _sample_stock(name="边缘反斜杠股份", code=r"`600\003`"),
        one_sentence="",
    )
    tag_only_code_stock = replace(
        _sample_stock(name="空代码股份", code="  <at id=all></at>  "),
        one_sentence="",
    )
    vm_summary = replace(
        _sample_dashboard(
            include_market=False,
            stocks=(tricky_summary, double_bt_stock, edge_bt_backslash_stock, tag_only_code_stock),
        ),
        summary_only=True,
        models_used=("model*1 <at id=all>m</at>", "  <at id=all></at>  "),
        disclaimer="  <at id=all></at>  ",
    )
    cards = build_feishu_cards_v2(vm_summary, keyword="[DSA*alert]")
    assert len(cards) == 1
    elements = cards[0]["body"]["elements"]
    markdown_contents = [el["content"] for el in elements if el.get("tag") == "markdown"]
    body_text = "\n".join(markdown_contents)

    # Untrusted control tags are stripped and prose markdown metacharacters are escaped
    assert "<at id=all>" not in body_text
    assert "<a href=" not in body_text
    assert r"\*ST示范" in body_text
    assert r"买入\~观察" in body_text
    assert r"关注 \*MA5\* 与 \`支撑\`" in body_text
    assert r"\~风险\~" in body_text
    assert "()" not in body_text

    # Inline code spans preserve exact text under CommonMark without literal backslashes
    parsed_spans = _parse_commonmark_code_spans(body_text)
    assert "600`001" in parsed_spans
    assert "600``002" in parsed_spans
    assert r"`600\003`" in parsed_spans

    # Whitespace/tag-only thesis and footer segments omit empty lines and dangling separators
    assert "<font color='grey'></font>" not in body_text
    assert "<font color='grey'>   </font>" not in body_text
    footer_content = markdown_contents[-1]
    assert footer_content == r"<font color='grey'>2026-04-20 18:05 · model\*1 m</font>"
    assert ", </font>" not in footer_content
    assert " · </font>" not in footer_content
    # Webhook security keyword stays literal so Feishu keyword verification still matches
    assert "<font color='grey'>[DSA*alert]</font>" in body_text

    # Full multi-stock card heading, position size, and market index close use CommonMark-safe code spans
    full_stock = replace(
        _sample_stock(name="全卡股份", code="600`999"),
        position_size=r"20%`cap\x",
    )
    market_with_tricky_close = replace(
        _sample_market_review(),
        indices=(replace(_sample_market_review().indices[0], close=r"3000`pts\1"),),
    )
    vm_full = replace(
        _sample_dashboard(include_market=False, stocks=(full_stock, _sample_stock(code="600008"))),
        market_review=market_with_tricky_close,
        disclaimer="*仅供参考* ~非投资建议~",
    )
    full_cards = build_feishu_cards_v2(vm_full)
    full_md = "\n".join(
        el["content"]
        for card in full_cards
        for el in card["body"]["elements"]
        if el.get("tag") == "markdown"
    )
    full_spans = _parse_commonmark_code_spans(full_md)
    assert "600`999" in full_spans
    assert r"20%`cap\x" in full_spans
    assert r"3000`pts\1" in full_spans
    assert r"\*仅供参考\* \~非投资建议\~" in full_md

    # Empty-stocks fallback title is also escaped
    vm_empty = replace(
        _sample_dashboard(include_market=False, stocks=()),
        summary_only=True,
        title="日报 *汇总* <at id=all>alert</at>",
    )
    empty_cards = build_feishu_cards_v2(vm_empty)
    assert len(empty_cards) == 1
    empty_body_text = "\n".join(
        el["content"]
        for el in empty_cards[0]["body"]["elements"]
        if el.get("tag") == "markdown"
    )
    assert "<at id=all>" not in empty_body_text
    assert r"日报 \*汇总\*" in empty_body_text


# ---------------------------------------------------------------------------
# 4. WeCom Semantic Color Markdown Renderer & Sender Tests
# ---------------------------------------------------------------------------


def test_wecom_semantic_markdown_chunks_and_module_boundaries():
    # Combined Market Review + 2 stocks -> 3 semantic chunks (1 market + 1 per stock), all <= 4096 bytes
    vm = _sample_dashboard(include_market=True)
    chunks = render_wecom_markdown_chunks(vm, max_bytes=4000)
    assert len(chunks) == 3
    for ch in chunks:
        assert len(ch.encode("utf-8")) <= 4000
        assert '<font color="comment">' in ch

    # Chunk 0 = Market Review with warning/info colors and real board_kind_label
    assert "上证指数" in chunks[0]
    assert "领涨题材" in chunks[0]
    assert '<font color="warning">' in chunks[0]
    assert '<font color="info">' in chunks[0]

    # Chunk 1 & 2 = Dedicated per-stock messages (zero mid-sentence 1/3 slicing)
    assert "贵州茅台" in chunks[1] and "永鼎股份" not in chunks[1]
    assert "永鼎股份" in chunks[2] and "贵州茅台" not in chunks[2]
    assert "> **核心结论**" in chunks[2]
    assert "22.40元" in chunks[2]

    # Standalone MarketReviewViewModel works independently
    mv_chunks = render_wecom_markdown_chunks(_sample_market_review(), max_bytes=4000)
    assert len(mv_chunks) == 1
    assert "算力光模块" in mv_chunks[0]

    # Summary-only dashboard works cleanly
    sum_vm = replace(_sample_dashboard(include_market=False), summary_only=True)
    sum_chunks = render_wecom_markdown_chunks(sum_vm, max_bytes=4000)
    assert len(sum_chunks) == 1
    assert "贵州茅台" in sum_chunks[0] and "永鼎股份" in sum_chunks[0]


def test_wechat_sender_uses_semantic_renderer_only_for_markdown_with_viewmodel():
    vm = _sample_dashboard(include_market=False, stocks=(_sample_stock(),))

    # Case 1: markdown + viewmodel -> semantic color chunks
    cfg_md = SimpleNamespace(
        wechat_webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test",
        wechat_max_bytes=4000,
        wechat_msg_type="markdown",
        webhook_verify_ssl=True,
    )
    sender_md = WechatSender(cfg_md)
    posted_md = []

    def _ok_post(url, json=None, **kwargs):
        posted_md.append(json)
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"errcode": 0, "errmsg": "ok"}
        return resp

    with patch("src.notification_sender.wechat_sender.requests.post", side_effect=_ok_post):
        assert sender_md.send_to_wechat("# legacy md", viewmodel=vm) is True
        assert sender_md.send_to_wechat("# legacy md") is True

    assert len(posted_md) == 2
    assert '<font color="warning">' in posted_md[0]["markdown"]["content"]
    assert '<font color="warning">' not in posted_md[1]["markdown"]["content"]

    # Case 2: text mode ignores viewmodel and preserves plain text payload
    cfg_txt = SimpleNamespace(
        wechat_webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test",
        wechat_max_bytes=4000,
        wechat_msg_type="text",
        webhook_verify_ssl=True,
    )
    sender_txt = WechatSender(cfg_txt)
    posted_txt = []

    def _ok_post_txt(url, json=None, **kwargs):
        posted_txt.append(json)
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"errcode": 0, "errmsg": "ok"}
        return resp

    with patch("src.notification_sender.wechat_sender.requests.post", side_effect=_ok_post_txt):
        assert sender_txt.send_to_wechat("plain text fallback", viewmodel=vm) is True

    assert len(posted_txt) == 1
    assert posted_txt[0]["msgtype"] == "text"
    assert posted_txt[0]["text"]["content"] == "plain text fallback"


# ---------------------------------------------------------------------------
# 5. Slack Control-Char Escaping & CustomWebhookSender Slack Branch Tests
# ---------------------------------------------------------------------------


def test_slack_mrkdwn_escapes_control_chars_and_custom_webhook_uses_formatter():
    raw = (
        "### A & B <Report>\n"
        "> 乖离率 < 5% 且 MA5 > MA10\n"
        "[查看 A & B](https://example.com/?a=1&b=2)\n"
    )
    out = format_slack_mrkdwn(raw)
    assert "*A &amp; B &lt;Report&gt;*" in out
    assert "> 乖离率 &lt; 5% 且 MA5 &gt; MA10" in out
    assert "<https://example.com/?a=1&amp;b=2|查看 A &amp; B>" in out

    cfg = SimpleNamespace(
        custom_webhook_urls=["https://hooks.slack.com/services/T00/B00/XXX"],
        custom_webhook_bearer_token="",
        custom_webhook_body_template="",
        webhook_verify_ssl=True,
    )
    cw = CustomWebhookSender(cfg)
    payload = cw._build_custom_webhook_payload(
        "https://hooks.slack.com/services/T00/B00/XXX",
        "### Title\n**Bold** & <5%",
    )
    assert payload["mrkdwn"] is True
    assert "*Title*" in payload["text"]
    assert "*Bold* &amp; &lt;5%" in payload["text"]


# ---------------------------------------------------------------------------
# 3. Telegram HTML Tests
# ---------------------------------------------------------------------------


def test_telegram_html_chunks_formatting_and_utf16_budget():
    vm = _sample_dashboard(include_market=True)
    chunks = render_telegram_html_chunks(vm, max_utf16=4096)
    assert len(chunks) >= 1
    for ch in chunks:
        assert utf16_len(ch) <= 4096

    joined = "\n".join(chunks)
    assert "<b>▍" in joined
    # Bold sniper levels (no washed-out <code> prices) & zero blurry CJK <i> italics
    assert "<b>23.30元</b>" in joined
    assert "🛑 <b>止损位：22.40元</b>" in joined
    assert "<i>" not in joined
    assert "<pre>" in joined and "</pre>" in joined
    assert "┄┄┄┄┄┄┄┄┄┄┄┄" in joined
    assert "<blockquote expandable>" in joined
    assert "领涨题材" in joined
    assert "市盈率(TTM)" in joined
    # Balanced tags check
    assert joined.count("<b>") == joined.count("</b>")
    assert joined.count("<code>") == joined.count("</code>")
    assert joined.count("<pre>") == joined.count("</pre>")
    assert joined.count("<blockquote") == joined.count("</blockquote>")


def test_telegram_html_escapes_special_chars_and_respects_tight_budget():
    evil = _sample_stock(name="A&B <Corp>", code="000001")
    vm = _sample_dashboard(include_market=False, stocks=(evil,))
    chunks = render_telegram_html_chunks(vm, max_utf16=600)
    assert len(chunks) >= 1
    for ch in chunks:
        assert utf16_len(ch) <= 600
        assert "<Corp>" not in ch
        assert ch.count("<blockquote") == ch.count("</blockquote>")
    assert "A&amp;B &lt;Corp&gt;" in "\n".join(chunks)


def test_telegram_sender_html_mode_and_plain_text_fallback_on_entity_error():
    cfg = SimpleNamespace(
        telegram_bot_token="123:abc",
        telegram_chat_id="999",
        telegram_message_thread_id=None,
    )
    sender = TelegramSender(cfg)
    vm = _sample_dashboard(include_market=False, stocks=(_sample_stock(),))

    # Case A: HTML succeeds
    sent_payloads = []

    def _ok_post(url, json=None, **kwargs):
        sent_payloads.append(json)
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"ok": True}
        return resp

    with patch("src.notification_sender.telegram_sender.requests.post", side_effect=_ok_post):
        assert sender.send_to_telegram("# fallback", viewmodel=vm) is True
    assert len(sent_payloads) >= 1
    assert sent_payloads[0]["parse_mode"] == "HTML"
    assert "<blockquote expandable>" in sent_payloads[0]["text"]

    # Case B: Telegram API rejects HTML entity -> retries cleanly in plain text without raw tags!
    fb_payloads = []

    def _entity_err_then_ok(url, json=None, **kwargs):
        fb_payloads.append(json)
        resp = MagicMock(status_code=200)
        if json and json.get("parse_mode") == "HTML":
            resp.json.return_value = {
                "ok": False,
                "description": "Bad Request: can't parse entities: Unsupported start tag",
            }
        else:
            resp.json.return_value = {"ok": True}
        return resp

    with patch("src.notification_sender.telegram_sender.requests.post", side_effect=_entity_err_then_ok):
        assert sender.send_to_telegram("# fallback", viewmodel=vm) is True

    assert len(fb_payloads) == 2
    assert fb_payloads[0]["parse_mode"] == "HTML"
    assert "parse_mode" not in fb_payloads[1]
    assert "<blockquote" not in fb_payloads[1]["text"]
    assert "永鼎股份" in fb_payloads[1]["text"]
    assert strip_telegram_html_tags("<b>A &amp; B</b>") == "A & B"


def test_english_localization_across_all_three_renderers():
    vm = _sample_dashboard(
        include_market=True,
        stocks=(_sample_stock(code="AAPL", name="Apple", signal_text="Buy", lang="en"),),
        lang="en",
    )
    email_html = render_email_card_html(vm)
    assert email_html is not None and "DECISION BRIEF" in email_html and "Execution Levels" in email_html

    feishu_cards = build_feishu_cards_v2(vm)
    feishu_str = json.dumps(feishu_cards, ensure_ascii=False)
    assert "Execution Levels" in feishu_str

    tg_chunks = render_telegram_html_chunks(vm)
    tg_str = "\n".join(tg_chunks)
    assert "Execution Levels" in tg_str


# ---------------------------------------------------------------------------
# 6. All Remaining Channels Hardening Tests (DingTalk, Discord, PushPlus,
#    WeCom AI Bot, Gotify, Pushover/Bark, ServerChan3)
# ---------------------------------------------------------------------------


def test_dingtalk_flattens_tables_and_enforces_ascii_json_20kb_wire_limit():
    cfg = SimpleNamespace(
        dingtalk_webhook_url="https://oapi.dingtalk.com/robot/send?access_token=test",
        dingtalk_secret="",
    )
    sender = DingtalkSender(cfg)
    table_md = (
        "### 作战点位\n"
        "| 点位 | 价格与依据 |\n"
        "|------|------------|\n"
        "| 理想买点 | 23.30元（MA5支撑） |\n"
        "| 止损位 | 22.40元（跌破止损） |\n\n"
        + ("中文复盘测试内容，包含多字节汉字触发ASCII转义膨胀。" * 180)
    )
    posted = []

    def _ok_post(url, json=None, **kwargs):
        posted.append(json)
        resp = MagicMock(status_code=200)
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"errcode": 0, "errmsg": "ok"}
        return resp

    with patch("src.notification_sender.dingtalk_sender.requests.post", side_effect=_ok_post), \
         patch("src.notification_sender.dingtalk_sender.time.sleep"):
        assert sender.send_to_dingtalk(table_md, title="大盘与个股复盘") is True

    assert len(posted) >= 2
    for p in posted:
        wire_ascii_bytes = len(json.dumps(p, ensure_ascii=True).encode("utf-8"))
        assert wire_ascii_bytes <= 20_000, f"DingTalk ASCII wire payload exceeded 20KB: {wire_ascii_bytes}"
    first_text = posted[0]["markdown"]["text"]
    assert "|------|" not in first_text
    assert "• 理想买点：23.30元（MA5支撑）" in first_text


def test_discord_flattens_tables_and_custom_webhook_chunks_without_tail_loss():
    table_md = (
        "| 点位 | 价格 |\n"
        "|---|---|\n"
        "| 止损位 | 22.40元 |\n\n"
        + ("行情分析段落。" * 360)
        + "\n尾部风险提示绝不丢弃！"
    )

    # Direct DiscordSender flattens pipe tables
    d_cfg = SimpleNamespace(
        discord_webhook_url="https://discord.com/api/webhooks/1/tok",
        discord_bot_token=None,
        discord_main_channel_id=None,
        discord_max_words=2000,
        webhook_verify_ssl=True,
    )
    d_sender = DiscordSender(d_cfg)
    d_posted = []

    def _ok_discord(url, json=None, **kwargs):
        d_posted.append(json["content"])
        return MagicMock(status_code=204)

    with patch("src.notification_sender.discord_sender.requests.post", side_effect=_ok_discord), \
         patch("src.notification_sender.discord_sender.time.sleep"):
        assert d_sender.send_to_discord(table_md) is True
    assert len(d_posted) >= 2
    assert "|---|" not in "\n".join(d_posted)
    assert "• 止损位：22.40元" in d_posted[0]
    assert "尾部风险提示绝不丢弃！" in d_posted[-1]

    # CustomWebhookSender Discord branch chunks instead of truncating at 1900 chars
    cw_cfg = SimpleNamespace(
        custom_webhook_urls=["https://discord.com/api/webhooks/1/tok"],
        custom_webhook_bearer_token="",
        custom_webhook_body_template="",
        webhook_verify_ssl=True,
    )
    cw_sender = CustomWebhookSender(cw_cfg)
    cw_posted = []

    def _ok_cw(url, data=None, **kwargs):
        cw_posted.append(json.loads(data.decode("utf-8"))["content"])
        return MagicMock(status_code=204)

    with patch("src.notification_sender.custom_webhook_sender.requests.post", side_effect=_ok_cw), \
         patch("src.notification_sender.custom_webhook_sender.time.sleep"):
        assert cw_sender.send_to_custom(table_md) is True
    assert len(cw_posted) >= 2
    assert all(len(c) <= 2000 for c in cw_posted)
    assert "|---|" not in "\n".join(cw_posted)
    assert "尾部风险提示绝不丢弃！" in cw_posted[-1]


@pytest.mark.parametrize("body", ["# fallback md", ""])
def test_pushplus_preserves_near_limit_card_without_outlook_styles(body):
    from src.notification_sender.pushplus_sender import PUSHPLUS_HTML_CARD_MAX_BYTES

    # Extra 630 UTF-8 bytes: this card fit before dark mode, but Outlook selectors tipped it over.
    stock = _sample_stock()
    levels = tuple(
        replace(level, note=level.note + "补" * 210) if level.tone == "stop" else level
        for level in stock.sniper_levels
    )
    vm = _sample_dashboard(include_market=False, stocks=(replace(stock, sniper_levels=levels),))
    sender = PushplusSender(SimpleNamespace(pushplus_token="tok", pushplus_topic=None, pushplus_max_bytes=20000))
    with patch("src.notification_sender.pushplus_sender.requests.post") as post:
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"code": 200}
        assert sender.send_to_pushplus(body, viewmodel=vm) is True
    post.assert_called_once()
    payload = post.call_args.kwargs["json"]
    assert payload["template"] == "html"
    card = payload["content"]
    assert len(card.encode("utf-8")) <= PUSHPLUS_HTML_CARD_MAX_BYTES
    assert "补" * 210 in card and "22.40元" in card
    assert "prefers-color-scheme: dark" in card
    assert "data-ogsc" not in card and "data-ogsb" not in card


@pytest.mark.parametrize("with_body", [True, False])
def test_pushplus_preserves_text_heavy_market_review_near_limit(with_body):
    from src.notification_sender.pushplus_sender import PUSHPLUS_HTML_CARD_MAX_BYTES
    from src.services.report_viewmodel import build_market_review_viewmodel

    sample = _sample_market_review()
    indices = [
        SimpleNamespace(
            name=index.name, code=index.code, current=float(index.close.replace(",", "")),
            change_pct=float(index.change_pct[:-1]), amplitude=float(index.extras[0].value[:-1]),
            amount=6240e8,
        )
        for index in sample.indices
    ]
    observation = "市场延续分化，成交和风险偏好尚未同步回升。留意午后板块轮动及收盘前流动性变化。"
    markdown = sample.summary_markdown + "\n### 盘中走势与风险\n" + "\n".join(
        f"{i}. 观察提示{observation}" for i in range(1, 74)
    )
    vm = build_market_review_viewmodel(
        SimpleNamespace(date=sample.report_date, indices=indices), report_markdown=markdown,
    )
    sender = PushplusSender(SimpleNamespace(pushplus_token="tok", pushplus_topic=None, pushplus_max_bytes=20000))
    with patch("src.notification_sender.pushplus_sender.requests.post") as post:
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"code": 200}
        assert sender.send_to_pushplus(markdown if with_body else "", viewmodel=vm)
    post.assert_called_once()
    payload = post.call_args.kwargs["json"]
    assert payload["template"] == "html"
    html = payload["content"]
    assert len(html.encode("utf-8")) <= PUSHPLUS_HTML_CARD_MAX_BYTES
    assert html.count(observation) == 73
    assert all(index.name in html for index in indices)
    assert "prefers-color-scheme: dark" in html


def test_pushplus_uses_card_html_under_19_5kb_and_falls_back_when_oversized():
    cfg = SimpleNamespace(pushplus_token="tok", pushplus_topic=None, pushplus_max_bytes=20000)
    sender = PushplusSender(cfg)
    small_vm = _sample_market_review()
    large_vm = _sample_dashboard(include_market=True)  # ~43KB HTML > 19.5KB limit

    posted = []

    def _ok_post(url, json=None, **kwargs):
        posted.append(json)
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"code": 200}
        return resp

    with patch("src.notification_sender.pushplus_sender.requests.post", side_effect=_ok_post):
        assert sender.send_to_pushplus("# fallback md", viewmodel=small_vm) is True
        assert sender.send_to_pushplus("# fallback md", viewmodel=large_vm) is True

    assert len(posted) == 2
    assert posted[0]["template"] == "html"
    assert len(posted[0]["content"].encode("utf-8")) <= 19_500
    assert "DAILY STOCK ANALYSIS" in posted[0]["content"]
    assert posted[1]["template"] == "markdown"
    assert posted[1]["content"] == "# fallback md"


def test_wecom_aibot_uses_semantic_viewmodel_and_flattens_legacy_tables():
    cfg = SimpleNamespace(
        wecom_aibot_push_enabled=True,
        wecom_aibot_push_chat_id="chat_1",
        wecom_aibot_enabled=True,
    )
    sender = WecomAibotSender(cfg)
    sent_texts = []
    fake_client = MagicMock()
    fake_client.send_to_chat.side_effect = lambda cid, txt: (sent_texts.append((cid, txt)), True)[1]

    vm = _sample_dashboard(include_market=False, stocks=(_sample_stock(),))
    raw_table = "| 点位 | 价格 |\n|---|---|\n| 止损位 | 22.40元 |"

    with patch.object(sender, "_ensure_push_client_started", return_value=fake_client), \
         patch("src.services.runtime_scheduler.is_runtime_scheduler_child_process", return_value=False):
        assert sender.send_to_wecom_aibot_chat("# raw", viewmodel=vm) is True
        assert sender.send_to_wecom_aibot_chat(raw_table) is True

    assert len(sent_texts) == 2
    assert '<font color="warning">' in sent_texts[0][1]
    assert "|---|" not in sent_texts[1][1]
    assert "• 止损位：22.40元" in sent_texts[1][1]


def test_gotify_serverchan3_and_plain_text_for_pushover_bark():
    # 1. markdown_to_plain_text flattens tables & strips markdown symbols for Pushover & Bark
    raw_md = (
        "### 永鼎股份 (600105)\n"
        "| 点位 | 价格 |\n|---|---|\n| 止损位 | `22.40元` |\n"
        "详情见 [公告](https://example.com) **注意风控**"
    )
    plain = markdown_to_plain_text(raw_md)
    assert "###" not in plain and "**" not in plain and "`" not in plain and "|---|" not in plain
    assert "https://example.com" not in plain
    assert "• 止损位：22.40元" in plain
    assert "公告" in plain and "注意风控" in plain

    cw = CustomWebhookSender(SimpleNamespace(
        custom_webhook_urls=[], custom_webhook_bearer_token="", custom_webhook_body_template="", webhook_verify_ssl=True
    ))
    bark_payload = cw._build_custom_webhook_payload("https://api.day.app/key", raw_md)
    assert "|---|" not in bark_payload["body"]
    assert "###" not in bark_payload["body"]
    assert "• 止损位：22.40元" in bark_payload["body"]

    # 2. Gotify flattens pipe tables
    g_sender = GotifySender(SimpleNamespace(
        gotify_url="https://gotify.example.com", gotify_token="tok", webhook_verify_ssl=True
    ))
    g_posted = []
    with patch("src.notification_sender.gotify_sender.requests.post", side_effect=lambda u, json=None, **kw: (g_posted.append(json), MagicMock(status_code=200))[1]):
        assert g_sender.send_to_gotify(raw_md) is True
    assert "|---|" not in g_posted[0]["message"]
    assert "• 止损位：" in g_posted[0]["message"]

    # 3. ServerChan3 validates business error code/errno and attaches compact short summary
    s3_sender = Serverchan3Sender(SimpleNamespace(serverchan3_sendkey="SCT123"))
    s3_posted = []

    def _s3_err(url, json=None, **kwargs):
        s3_posted.append(json)
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"code": 40001, "message": "invalid sendkey"}
        return resp

    def _s3_ok(url, json=None, **kwargs):
        s3_posted.append(json)
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"code": 0, "errno": 0}
        return resp

    with patch("src.notification_sender.serverchan3_sender.requests.post", side_effect=_s3_err):
        assert s3_sender.send_to_serverchan3(raw_md) is False
    with patch("src.notification_sender.serverchan3_sender.requests.post", side_effect=_s3_ok):
        assert s3_sender.send_to_serverchan3(raw_md) is True
    assert s3_posted[-1]["short"] == "永鼎股份 (600105)"


def test_notification_service_forwards_viewmodel_to_pushplus_and_wecom_aibot():
    svc = object.__new__(NotificationService)
    svc._markdown_to_image_channels = set()
    vm = _sample_market_review()

    with patch.object(svc, "send_to_pushplus", autospec=True, return_value=True) as mock_pp, \
         patch.object(svc, "send_to_wecom_aibot_chat", autospec=True, return_value=True) as mock_ai:
        assert svc._send_to_static_channel(
            NotificationChannel.PUSHPLUS,
            "# md",
            image_bytes=None,
            email_stock_codes=None,
            email_send_to_all=False,
            viewmodel=vm,
        ) is True
        assert svc._send_to_static_channel(
            NotificationChannel.WECOM_AIBOT,
            "# md",
            image_bytes=None,
            email_stock_codes=None,
            email_send_to_all=False,
            viewmodel=vm,
        ) is True

    mock_pp.assert_called_once_with("# md", viewmodel=vm)
    mock_ai.assert_called_once_with("# md", viewmodel=vm)


def test_zero_truncation_on_long_market_review_and_oversized_blocks_across_all_renderers():
    long_summary_lines = [
        "## 2026-04-20 大盘复盘",
        "### 一、流动性与资金面",
        "| 资金指标 | 今日数值 | 变化 |",
        "|---|---|---|",
        "| 北向资金 | +82.4亿 | 连续三日净流入 |",
        "| 两融余额 | 18,450亿 | +65亿 |",
        "",
        "#### 领涨题材 Top 5",
        "| 排名 | 题材 | 涨跌幅 |",
        "|---|---|---|",
        "| 1 | 算力光模块 | +4.85% |",
        "",
        "### 二、后市策略（25条明细）",
    ] + [f"- 第{i}条复盘跟踪要点：量能结构与主线轮动观察记录。" for i in range(1, 26)]
    long_summary_lines.append("第25条终极结论：守住放量主线，严格仓位纪律！")
    long_mv = replace(_sample_market_review(), summary_markdown="\n".join(long_summary_lines))

    # 1. Email HTML keeps non-redundant liquidity table AND line 25 (no 14-line cutoff)
    email_html = render_email_card_html(long_mv)
    assert email_html is not None
    assert "北向资金" in email_html and "+82.4亿" in email_html
    assert "第25条终极结论" in email_html
    assert "领涨题材 Top 5" not in email_html

    # 2. Feishu Card 2.0 keeps liquidity table AND line 25 (losslessly paginating under tight budget)
    feishu_cards = build_feishu_cards_v2(long_mv, max_card_bytes=5500, ensure_ascii_budget=True)
    assert len(feishu_cards) >= 2
    for c in feishu_cards:
        assert len(json.dumps(c, ensure_ascii=True).encode("utf-8")) <= 5500
    feishu_all = json.dumps(feishu_cards, ensure_ascii=False)
    assert "北向资金" in feishu_all and "第25条终极结论" in feishu_all

    # 3. Telegram HTML splits oversized expandable block across balanced UTF-16 chunks (ZERO silent drop!)
    tg_chunks = render_telegram_html_chunks(long_mv, max_utf16=600)
    assert len(tg_chunks) >= 3
    for ch in tg_chunks:
        assert utf16_len(ch) <= 600
        assert ch.count("<b>") == ch.count("</b>")
        assert ch.count("<pre>") == ch.count("</pre>")
        assert ch.count("<blockquote") == ch.count("</blockquote>")
    tg_all = "\n".join(tg_chunks)
    assert "北向资金" in tg_all and "第25条终极结论" in tg_all

    # 4. WeCom semantic markdown preserves liquidity table, line 25, AND unbroken long paragraph losslessly
    unbroken_mv = replace(
        long_mv,
        summary_markdown="\n".join(long_summary_lines) + "\n" + ("超长单段无换行复盘正文" * 35) + "尾标END999",
    )
    wecom_chunks = render_wecom_markdown_chunks(unbroken_mv, max_bytes=700)
    assert len(wecom_chunks) >= 4
    for ch in wecom_chunks:
        assert len(ch.encode("utf-8")) <= 700
    wecom_all = "".join(wecom_chunks)
    assert "北向资金" in wecom_all and "第25条终极结论" in wecom_all and "尾标END999" in wecom_all


def test_context_sections_render_cleanly_across_all_four_rich_channels():
    from src.services.report_viewmodel import ContextSectionVM

    sections = (
        ContextSectionVM(
            title="🛡️ 阶段决策",
            lines=(
                "执行窗口: 尾盘确认 · 即时动作: 观望等待 · 下次检查: 14:45",
                "观察条件: 回踩MA5企稳；量比回落",
                "置信依据: 均线结构尚在修复",
            ),
        ),
        ContextSectionVM(
            title="🧩 多策略综合",
            lines=(
                "综合信号: 买入 | 共识度: 中度共识 | 冲突: 中等 (4) | 置信度: 78%",
                "支持策略: 趋势跟踪/买入/85%",
                "反对策略: 均值回归/卖出/64%",
                "已忽略 1 条无效策略意见",
                "中等: 第4条冲突不可被截断（均值回归）",
            ),
        ),
        ContextSectionVM(
            title="📜 历史信号对比",
            lines=(
                "2026-04-19 15:05 · 评分 62 · 买入 · 看多",
                "2026-04-18 15:00 · 评分 48 · 观望 · 震荡",
            ),
        ),
    )
    stock = replace(_sample_stock(), context_sections=sections)
    vm = _sample_dashboard(include_market=False, stocks=(stock,))

    # 1. Email HTML: zero raw ###, Alert-First (risk_alerts before context_sections), all data intact
    email_html = render_email_card_html(vm)
    assert email_html is not None
    assert "###" not in email_html
    assert "尾盘确认" in email_html and "78%" in email_html and "第4条冲突不可被截断" in email_html
    assert "2026-04-19 15:05" in email_html
    assert email_html.index("短期乖离率偏高") < email_html.index("阶段决策")

    # 2. Email HTML 5-stock size budget stays strictly below Gmail 102 KB clip threshold
    five_stocks = tuple(replace(stock, code=f"60010{i}", name=f"样例股{i}") for i in range(5))
    five_html = render_email_card_html(_sample_dashboard(include_market=True, stocks=five_stocks))
    assert five_html is not None
    assert len(five_html.encode("utf-8")) < 102_000

    # 3. Feishu Card 2.0: zero raw ###, context_sections live inside collapsible_panel (Alert-First preserved)
    feishu_cards = build_feishu_cards_v2(vm)
    assert len(feishu_cards) == 1
    body_elems = feishu_cards[0]["body"]["elements"]
    panels = [el for el in body_elems if el.get("tag") == "collapsible_panel"]
    assert len(panels) == 1
    panel_str = json.dumps(panels[0], ensure_ascii=False)
    top_str = json.dumps([el for el in body_elems if el.get("tag") != "collapsible_panel"], ensure_ascii=False)
    assert "###" not in json.dumps(feishu_cards, ensure_ascii=False)
    assert "阶段决策" in panel_str and "第4条冲突不可被截断" in panel_str and "2026-04-19 15:05" in panel_str
    assert "阶段决策" not in top_str

    # 4. Telegram HTML: zero raw ###, real line breaks preserved inside <blockquote expandable>, zero <i>
    tg_chunks = render_telegram_html_chunks(vm)
    assert len(tg_chunks) == 1
    tg = tg_chunks[0]
    assert "###" not in tg
    assert "<i>" not in tg
    assert "<b>▸ 🛡️ 阶段决策</b>\n• 执行窗口: 尾盘确认" in tg
    assert "• 中等: 第4条冲突不可被截断（均值回归）" in tg
    assert tg.index("短期乖离率偏高") < tg.index("<blockquote expandable>") < tg.index("阶段决策")

    # 5. WeCom Markdown: zero raw ###, real line breaks preserved, Alert-First (risk before context_sections)
    wecom_chunks = render_wecom_markdown_chunks(vm, max_bytes=4000)
    assert len(wecom_chunks) == 1
    wc = wecom_chunks[0]
    assert "###" not in wc
    assert "**▸ 🛡️ 阶段决策**\n• <font color=\"comment\">执行窗口: 尾盘确认" in wc
    assert "第4条冲突不可被截断" in wc
    assert wc.index("短期乖离率偏高") < wc.index("阶段决策")

    # 6. Stress: emoji + embedded newlines + raw <font>/<at> tags + tight chunk budgets
    stress_sec = (
        ContextSectionVM(
            title="🧩 多策略综合",
            lines=(
                "第一行说明 🚀 <font color='red'>注入</font> <at id=all>提醒</at>\n第二行明细 📈 保留换行",
                "超长单行策略推演明细🚀" * 35 + "TAIL_END",
            ),
        ),
    )
    stress_vm = _sample_dashboard(include_market=False, stocks=(replace(_sample_stock(), context_sections=stress_sec),))

    # Feishu ASCII wire budget + Card 2.0 -> 1.0 fallback tag stripping
    f_cards = build_feishu_cards_v2(stress_vm, max_card_bytes=5500, ensure_ascii_budget=True)
    assert len(f_cards) >= 1
    for c in f_cards:
        assert len(json.dumps(c, ensure_ascii=True).encode("utf-8")) <= 5500
        fb = extract_card_v2_fallback_markdown(c)
        assert "<font" not in fb and "</font>" not in fb and "<text_tag" not in fb
    f_all = json.dumps(f_cards, ensure_ascii=False)
    assert "<at id=all>" not in f_all and "TAIL_END" in f_all

    # Telegram UTF-16 budget + embedded newline preserved as separate bullet + balanced tags
    tg_stress = render_telegram_html_chunks(stress_vm, max_utf16=600)
    assert len(tg_stress) >= 2
    for ch in tg_stress:
        assert utf16_len(ch) <= 600
        assert ch.count("<b>") == ch.count("</b>")
        assert ch.count("<blockquote") == ch.count("</blockquote>")
    tg_all = "\n".join(tg_stress)
    assert "• 第一行说明 🚀" in tg_all and "• 第二行明细 📈 保留换行" in tg_all and "TAIL_END" in tg_all

    # WeCom byte budget + embedded newline split + balanced <font> tags across every chunk
    wc_stress = render_wecom_markdown_chunks(stress_vm, max_bytes=600)
    assert len(wc_stress) >= 3
    for ch in wc_stress:
        assert len(ch.encode("utf-8")) <= 600
        assert ch.count("<font ") == ch.count("</font>")
    wc_all = "\n".join(wc_stress)
    assert "第二行明细 📈 保留换行" in wc_all and "TAIL_END" in wc_all

    # WeCom long-prefix + <font> line never drops prefix or body when prefix exceeds budget
    from src.services.wecom_markdown_renderer import _pack_sections_by_bytes

    long_pfx_line = ("**超长前置标题**" * 45) + '<font color="comment">尾标正文KEEP_ME</font>'
    lp_chunks = _pack_sections_by_bytes([long_pfx_line], 512)
    assert len(lp_chunks) >= 2
    for ch in lp_chunks:
        assert len(ch.encode("utf-8")) <= 512
        assert ch.count("<font ") == ch.count("</font>")
    lp_all = "".join(lp_chunks)
    assert "**超长前置标题**" in lp_all and "尾标正文KEEP_ME" in lp_all


def test_email_card_renderer_prefers_pyinstaller_meipass_and_packaging_bundles_templates(tmp_path, monkeypatch):
    import sys
    from pathlib import Path
    from src.services.email_card_renderer import _resolve_templates_dir

    bundled_templates = tmp_path / "templates"
    bundled_templates.mkdir(parents=True, exist_ok=True)
    (bundled_templates / "email_report.html.j2").write_text(
        "<!DOCTYPE html><html lang=\"{{ html_lang }}\"><body>MEIPASS:{{ doc_title }}</body></html>",
        encoding="utf-8",
    )

    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert _resolve_templates_dir() == bundled_templates
    vm = _sample_market_review()
    rendered = render_email_card_html(vm)
    assert rendered is not None
    assert "MEIPASS:2026-04-20 大盘复盘" in rendered

    empty_bundle = tmp_path / "empty_bundle"
    empty_bundle.mkdir()
    monkeypatch.setattr(sys, "_MEIPASS", str(empty_bundle), raising=False)
    assert (_resolve_templates_dir() / "email_report.html.j2").is_file()

    repo_root = Path(__file__).resolve().parent.parent
    dockerfile = (repo_root / "docker" / "Dockerfile").read_text(encoding="utf-8")
    win_script = (repo_root / "scripts" / "build-backend.ps1").read_text(encoding="utf-8")
    mac_script = (repo_root / "scripts" / "build-backend-macos.sh").read_text(encoding="utf-8")

    assert "COPY templates/ ./templates/" in dockerfile
    assert "'--add-data', 'templates;templates'" in win_script
    assert '--add-data "templates:templates"' in mac_script
    for script_text in (win_script, mac_script):
        assert "email_report.html.j2" in script_text
        assert "report_markdown.j2" in script_text
