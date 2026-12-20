from unittest import mock

import bot.platforms.feishu_stream as feishu_stream
from bot.platforms.feishu_stream import (
    FEISHU_DOMAIN,
    LARK_DOMAIN,
    FeishuReplyClient,
    FeishuStreamClient,
)
from src.formatters import format_feishu_markdown


class DummyFeishuReplyClient(FeishuReplyClient):
    def __init__(self, max_bytes: int = 1000):
        # Bypass parent init to avoid SDK dependency
        self._max_bytes = max_bytes
        self.calls = []

    def _send_interactive_card(
        self,
        content: str,
        message_id: str | None = None,
        chat_id: str | None = None,
        receive_id_type: str = "chat_id",
        at_user: bool = False,
        user_id: str | None = None,
    ) -> bool:
        self.calls.append(
            {
                "content": content,
                "message_id": message_id,
                "chat_id": chat_id,
                "receive_id_type": receive_id_type,
                "at_user": at_user,
                "user_id": user_id,
            }
        )
        return True


def test_reply_client_uses_lark_domain_from_config():
    builder = mock.MagicMock()
    builder.app_id.return_value = builder
    builder.app_secret.return_value = builder
    builder.domain.return_value = builder
    builder.log_level.return_value = builder

    config = mock.Mock(feishu_domain="lark", feishu_max_bytes=20000)
    with mock.patch.object(feishu_stream, "FEISHU_SDK_AVAILABLE", True), \
            mock.patch.object(feishu_stream, "get_config", return_value=config), \
            mock.patch.object(feishu_stream, "lark", create=True) as lark:
        lark.Client.builder.return_value = builder
        FeishuReplyClient("cli_test", "secret")

    builder.domain.assert_called_once_with(LARK_DOMAIN)


def test_stream_and_reply_clients_share_lark_domain():
    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="lark",
    )
    reply_client = mock.Mock()
    ws_client = mock.Mock()

    with mock.patch.object(feishu_stream, "FEISHU_SDK_AVAILABLE", True), \
            mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(
                feishu_stream,
                "FeishuReplyClient",
                return_value=reply_client,
            ) as reply_client_class, \
            mock.patch.object(feishu_stream, "ws", create=True) as ws, \
            mock.patch.object(feishu_stream, "lark", create=True) as lark:
        ws.Client.return_value = ws_client
        client = FeishuStreamClient()
        with mock.patch.object(client, "_create_event_handler", return_value=mock.Mock()):
            client.start()

    ws.Client.assert_called_once_with(
        app_id="cli_test",
        app_secret="secret",
        event_handler=mock.ANY,
        domain=LARK_DOMAIN,
        log_level=lark.LogLevel.WARNING,
        auto_reconnect=True,
    )
    reply_client_class.assert_not_called()
    ws_client.start.assert_called_once_with()

    with mock.patch.object(feishu_stream, "FeishuReplyClient") as reply_client_class:
        client._create_message_handler = mock.Mock(return_value=mock.Mock())
        with mock.patch.object(feishu_stream, "FeishuStreamHandler"), \
                mock.patch.object(feishu_stream, "lark", create=True):
            client._create_event_handler()

    reply_client_class.assert_called_once_with(
        "cli_test",
        "secret",
        domain=LARK_DOMAIN,
    )


def test_invalid_stream_domain_falls_back_to_feishu(caplog):
    assert feishu_stream._resolve_feishu_domain("invalid") == FEISHU_DOMAIN
    assert "falling back to feishu" in caplog.text


def test_reply_text_chunked_keeps_reply_and_at_user(monkeypatch):
    sleep_calls = []
    monkeypatch.setattr(
        "bot.platforms.feishu_stream.time.sleep",
        lambda seconds: sleep_calls.append(seconds),
    )
    client = DummyFeishuReplyClient(max_bytes=1000)

    message_id = "msg_123"
    user_id = "user_456"
    text = "A" * 3000  # longer than max_bytes so it will be chunked

    result = client.reply_text(message_id=message_id, text=text, at_user=True, user_id=user_id)

    assert result is True
    # Should produce multiple chunks
    assert len(client.calls) >= 2
    assert sleep_calls == [1] * (len(client.calls) - 1)

    for call in client.calls:
        assert call["message_id"] == message_id
        assert call["chat_id"] is None
        assert call["at_user"] is True
        assert call["user_id"] == user_id


def test_reply_text_uses_legacy_feishu_markdown_formatter():
    client = DummyFeishuReplyClient(max_bytes=1000)
    text = "# 日报\n\n## 📊 分析结果摘要\n\n| 股票 | 信号 |\n| --- | --- |\n| 600519 | 强势 |"

    result = client.reply_text(message_id="msg_123", text=text)

    assert result is True
    assert client.calls[0]["content"] == format_feishu_markdown(text)


def test_send_to_chat_chunked_uses_chat_id(monkeypatch):
    sleep_calls = []
    monkeypatch.setattr(
        "bot.platforms.feishu_stream.time.sleep",
        lambda seconds: sleep_calls.append(seconds),
    )
    client = DummyFeishuReplyClient(max_bytes=1000)

    chat_id = "chat_123"
    text = "B" * 3000  # longer than max_bytes so it will be chunked

    result = client.send_to_chat(chat_id=chat_id, text=text, receive_id_type="chat_id")

    assert result is True
    assert len(client.calls) >= 2
    assert sleep_calls == [1] * (len(client.calls) - 1)

    for call in client.calls:
        assert call["message_id"] is None
        assert call["chat_id"] == chat_id
        assert call["receive_id_type"] == "chat_id"
        assert call["at_user"] is False
        assert call["user_id"] is None


def test_stream_preserves_lines_that_fit_without_page_markers(monkeypatch):
    monkeypatch.setattr(feishu_stream.time, "sleep", lambda _: None)
    tables = "\n---\n".join(
        f"| 股票 | 信号 | 摘要 |\n| --- | --- | --- |\n| Stock-{i} | Hold | {'涨' * 60} |"
        for i in range(3)
    )
    for limit, text in [(230, tables), (55, "早盘走势\n[查看完整报告](https://example.com/report)\n收盘")]:
        client = DummyFeishuReplyClient(max_bytes=limit)
        assert client.send_to_chat("chat", text)
        pages = [call["content"] for call in client.calls]
        assert all(len(page.encode()) <= limit for page in pages)
        for line in format_feishu_markdown(text).splitlines():
            assert any(line in page for page in pages)


def test_stream_multisection_chinese_report_fits_serialized_request(monkeypatch):
    monkeypatch.setattr(feishu_stream.time, "sleep", lambda _: None)
    client = DummyFeishuReplyClient(max_bytes=20000)
    section = "\n".join(["中" * 80] * 45)
    report = "\n---\n".join([section] * 3)
    assert client.send_to_chat("chat", report)
    pages = [call["content"] for call in client.calls]
    assert len(pages) > 1
    assert sum(page.count("中") for page in pages) == 10800
    for page in pages:
        assert len(page.encode()) <= 20000
        assert client._app_card_wire_bytes(client._interactive_card_json(page, False, None), "chat") <= 30000


def test_stream_card_budget_counts_json_escaping_and_mentions(monkeypatch):
    monkeypatch.setattr(feishu_stream.time, "sleep", lambda _: None)
    client = DummyFeishuReplyClient(max_bytes=20000)
    text = ('"\\中' * 3800)
    assert client.reply_text("msg", text, at_user=True, user_id="user")
    assert len(client.calls) > 1
    assert "".join(c["content"].split("\n\n📄")[0] for c in client.calls) == text
    for call in client.calls:
        card = client._interactive_card_json(call["content"], True, "user")
        assert client._app_card_wire_bytes(card, "") <= 30000


def test_stream_tiny_budget_never_splits_a_unicode_character(monkeypatch):
    monkeypatch.setattr(feishu_stream.time, "sleep", lambda _: None)
    client = DummyFeishuReplyClient(max_bytes=5)
    assert client.send_to_chat("chat", "中📈a中")
    assert "".join(call["content"] for call in client.calls) == "中📈a中"
    assert all(len(call["content"].encode()) <= 5 for call in client.calls)
    client = DummyFeishuReplyClient(max_bytes=2)
    assert not client.send_to_chat("chat", "a中")
    assert not client.calls


def test_stream_keeps_wide_table_micro_card_record_intact_across_pages(monkeypatch):
    """OR-COR-6a23c2c3: keep wide-table sections and individual micro-card records intact across pages."""
    monkeypatch.setattr(feishu_stream.time, "sleep", lambda _: None)
    indices_md = (
        "| 指数 | 最新 | 涨跌幅 | 开盘 | 最高 | 最低 | 振幅 | 成交额(亿) |\n"
        "|------|------|--------|------|------|------|------|-----------|\n"
        "| 上证指数 | 3000.62 | 🔴 +1.25% | 2988.10 | 3012.45 | 2985.00 | 0.92% | 4521.30 |\n"
        "| 深证成指 | 9500.18 | 🔴 +1.68% | 9410.00 | 9540.20 | 9395.50 | 1.54% | 5810.45 |"
    )
    formatted_indices = format_feishu_markdown(indices_md)
    idx_lines = formatted_indices.splitlines()
    sh_record = "\n".join(idx_lines[:3])
    sz_record = "\n".join(idx_lines[3:])
    assert sz_record.startswith("• **深证成指**\n  ")
    assert len(sz_record.encode("utf-8")) == 157

    # Subcase A: ~19,710-byte prefix followed by '---' divider and the 2-index wide table.
    # Because the post-divider section (313 bytes) fits intact on page 2, the entire 2-index
    # table moves cleanly to page 2 (matching baseline section pagination).
    prefix_lines = ["行情复盘：" + ("a" * 84) for _ in range(197)]
    prefix = "\n".join(prefix_lines)
    prefix += "x" * (19710 - len(prefix.encode("utf-8")))
    assert len(prefix.encode("utf-8")) == 19710

    divider_report = f"{prefix}\n---\n{indices_md}"

    for mode in ("send_to_chat", "reply_text"):
        client = DummyFeishuReplyClient(max_bytes=20000)
        if mode == "send_to_chat":
            assert client.send_to_chat("chat_1", divider_report)
        else:
            assert client.reply_text("msg_1", divider_report, at_user=True, user_id="ou_user_1")

        pages = [call["content"] for call in client.calls]
        assert len(pages) == 2
        assert pages[0].endswith("\n\n📄 1/2")
        assert pages[1].endswith("\n\n📄 2/2")

        for call in client.calls:
            page = call["content"]
            assert len(page.encode("utf-8")) <= 20000
            card = client._interactive_card_json(page, call["at_user"], call["user_id"])
            assert client._app_card_wire_bytes(card, call["chat_id"] or "") <= 30000

        assert "上证指数" not in pages[0]
        assert "深证成指" not in pages[0]
        assert sh_record in pages[1]
        assert sz_record in pages[1]
        assert pages[1].startswith(sh_record)

    # Subcase B: Within a single oversized section (no '---' divider), the first record fits on
    # page 1 while the second record (title + ALL metric lines) moves intact to page 2.
    same_section_report = f"{prefix}y{'z' * 40}\n{indices_md}"
    for mode in ("send_to_chat", "reply_text"):
        client = DummyFeishuReplyClient(max_bytes=20000)
        if mode == "send_to_chat":
            assert client.send_to_chat("chat_1", same_section_report)
        else:
            assert client.reply_text("msg_1", same_section_report, at_user=True, user_id="ou_user_1")

        pages = [call["content"] for call in client.calls]
        assert len(pages) == 2
        assert pages[0].endswith("\n\n📄 1/2")
        assert pages[1].endswith("\n\n📄 2/2")
        assert sh_record in pages[0]
        assert "深证成指" not in pages[0]
        assert sz_record in pages[1]
        assert pages[1].startswith(sz_record)


def test_stream_keeps_stock_sections_and_heading_subsections_intact_across_pages(monkeypatch):
    """OR-COR-1bf74939: divider-less multi-stock H2/H3 reports and oversized single-stock
    reports must keep each fitting stock section (or H3 battle plan) together with its stop-loss.
    """
    monkeypatch.setattr(feishu_stream.time, "sleep", lambda _: None)

    # 1. Multi-stock report using ## headings WITHOUT '---' dividers
    stock_blocks = ["# 🎯 组合跟踪"]
    for idx in range(18):
        code = f"6000{idx:02d}"
        stop_val = "26.25" if code == "600016" else f"{18.0 + idx:.2f}"
        stock_blocks.append(
            f"## 🟢 测试标的{idx:02d} ({code})\n\n"
            f"### 📌 核心结论\n\n"
            f"> **一句话决策**: {'趋势稳健回踩布局，量价配合良好。' * 28}\n\n"
            f"### 🎯 作战计划\n\n"
            f"| 点位 | 价格 |\n"
            f"|---|---|\n"
            f"| 理想买入 | 27.00 |\n"
            f"| 止损位 | {stop_val} |\n"
            f"| 目标位 | 29.80 |"
        )
    dividerless_report = "\n\n".join(stock_blocks)

    client = DummyFeishuReplyClient(max_bytes=20000)
    assert client.send_to_chat("chat_1", dividerless_report)
    pages = [call["content"] for call in client.calls]
    assert len(pages) >= 2
    for page in pages:
        assert len(page.encode("utf-8")) <= 20000
        first_non_empty = next(ln for ln in page.splitlines() if ln.strip())
        assert not first_non_empty.startswith("• 止损位")
        assert not first_non_empty.startswith("• 目标位")

    for idx in range(18):
        code = f"6000{idx:02d}"
        stop_val = "26.25" if code == "600016" else f"{18.0 + idx:.2f}"
        header_pages = [i for i, p in enumerate(pages) if f"**🟢 测试标的{idx:02d} ({code})**" in p]
        stop_pages = [i for i, p in enumerate(pages) if f"• 止损位：{stop_val}" in p]
        assert len(header_pages) == 1
        assert header_pages == stop_pages

    # 2. Single oversized stock (> 20,000 bytes) still keeps its ### 🎯 作战计划 subsection intact
    oversized_single_stock = (
        "## 🟢 超长单股 (600016)\n\n"
        f"### 📰 重要信息\n\n{'深度纪要内容。' * 947}\n\n"
        "### 🎯 作战计划\n\n"
        "**📍 操作点位**\n\n"
        "| 点位 | 价格 |\n"
        "|---|---|\n"
        "| 理想买入 | 27.00 |\n"
        "| 止损位 | 26.25 |\n"
        "| 目标位 | 29.80 |"
    )
    client_single = DummyFeishuReplyClient(max_bytes=20000)
    assert client_single.send_to_chat("chat_1", oversized_single_stock)
    single_pages = [call["content"] for call in client_single.calls]
    assert len(single_pages) == 2
    assert "**🎯 作战计划**" in single_pages[1]
    assert "• 理想买入：27.00" in single_pages[1]
    assert "• 止损位：26.25" in single_pages[1]

    # 3. Setext H2 ('600016\n---') and Setext H1 ('600016\n===') stock headings stay bound
    #    to their stop-loss table (with and without an inner '### 作战计划' ATX H3 subsection)
    #    instead of leaving the Setext heading orphaned at the end of page 1.
    for underline in ("---", "==="):
        for inner_h3 in ("", "### 作战计划\n\n"):
            setext_stock = (
                f"600016\n{underline}\n\n"
                f"{inner_h3}"
                "| 点位 | 价格 |\n"
                "| --- | --- |\n"
                "| 止损位 | 26.25 |"
            )
            prefix_len = 19950 if inner_h3 else 19975
            setext_report = f"{'a' * prefix_len}\n\n{setext_stock}"
            client_setext = DummyFeishuReplyClient(max_bytes=20000)
            assert client_setext.send_to_chat("chat_1", setext_report)
            setext_pages = [call["content"] for call in client_setext.calls]
            assert len(setext_pages) == 2
            assert "600016" not in setext_pages[0]
            assert "600016" in setext_pages[1]
            if inner_h3:
                assert "**作战计划**" in setext_pages[1]
            assert "• 止损位：26.25" in setext_pages[1]

    # 4. Near-budget composite stock section (19,995 B on 20,000 B budget) backs off to
    #    unmarked pagination instead of splitting the stock heading from its stop-loss.
    near_header = "## 🟢 临界单股 (600016)\n\n"
    near_tail = "\n\n| 点位 | 价格 |\n| --- | --- |\n| 止损位 | 26.25 |"
    formatted_shell = format_feishu_markdown(f"{near_header}X{near_tail}")
    pad_len = 19995 - (len(formatted_shell.encode("utf-8")) - 1)
    near_stock = f"{near_header}{'b' * pad_len}{near_tail}"
    assert len(format_feishu_markdown(near_stock).encode("utf-8")) == 19995
    near_report = f"# 组合报告\n\n## 🟢 前置股 (600000)\n\n• 止损位：18.00\n\n{near_stock}"
    client_near = DummyFeishuReplyClient(max_bytes=20000)
    assert client_near.send_to_chat("chat_1", near_report)
    near_pages = [call["content"] for call in client_near.calls]
    assert len(near_pages) == 2
    assert all(len(p.encode("utf-8")) <= 20000 for p in near_pages)
    assert "**🟢 临界单股 (600016)**" in near_pages[1]
    assert "• 止损位：26.25" in near_pages[1]


def test_stream_preserves_page_footers_near_budget_boundary_without_splitting_records(monkeypatch):
    monkeypatch.setattr(feishu_stream.time, "sleep", lambda _: None)
    indices_md = (
        "| 指数 | 最新 | 涨跌幅 | 开盘 | 最高 | 最低 | 振幅 | 成交额(亿) |\n"
        "|------|------|--------|------|------|------|------|-----------|\n"
        "| 上证指数 | 3000.62 | 🔴 +1.25% | 2988.10 | 3012.45 | 2985.00 | 0.92% | 4521.30 |\n"
        "| 深证成指 | 9500.18 | 🔴 +1.68% | 9410.00 | 9540.20 | 9395.50 | 1.54% | 5810.45 |"
    )
    formatted_indices = format_feishu_markdown(indices_md)
    idx_lines = formatted_indices.splitlines()
    sh_record = "\n".join(idx_lines[:3])
    sz_record = "\n".join(idx_lines[3:])

    # Prefix + 上证指数 = 19,996 bytes (> 20,000 once "\n\n📄 1/2" is added).
    # Marker-aware pagination should move 上证指数 cleanly to page 2 so both records stay intact with footers.
    prefix_lines = ["a" * 99 for _ in range(198)]
    prefix = "\n".join(prefix_lines)
    target_prefix_bytes = 20000 - len(sh_record.encode("utf-8")) - 1 - 4
    prefix += "b" * (target_prefix_bytes - len(prefix.encode("utf-8")))
    report = f"{prefix}\n{indices_md}"

    client = DummyFeishuReplyClient(max_bytes=20000)
    assert client.send_to_chat("chat_1", report)
    pages = [call["content"] for call in client.calls]
    assert len(pages) == 2
    assert pages[0].endswith("\n\n📄 1/2")
    assert pages[1].endswith("\n\n📄 2/2")
    assert all(len(page.encode("utf-8")) <= 20000 for page in pages)
    assert sh_record in pages[1]
    assert sz_record in pages[1]


def test_stream_keeps_headerless_wide_table_micro_card_intact(monkeypatch):
    monkeypatch.setattr(feishu_stream.time, "sleep", lambda _: None)
    snapshot_md = (
        "| 收盘价 | 昨收 | 开盘 | 最高 | 最低 | 涨跌幅 |\n"
        "|------|------|------|------|------|------|\n"
        "| 23.50 | 23.10 | 23.20 | 24.10 | 23.00 | +1.73% |"
    )
    formatted_snapshot = format_feishu_markdown(snapshot_md)
    assert "\n  " in formatted_snapshot

    # Prefix leaves room for line 1 of the snapshot but not the full 2-line record.
    prefix = "x" * 160
    client = DummyFeishuReplyClient(max_bytes=240)
    assert client.send_to_chat("chat_1", f"{prefix}\n{snapshot_md}")
    pages = [call["content"] for call in client.calls]
    assert len(pages) == 2
    assert pages[0].endswith("\n\n📄 1/2")
    assert pages[1].endswith("\n\n📄 2/2")
    assert all(len(page.encode("utf-8")) <= 240 for page in pages)
    assert formatted_snapshot in pages[1]


def test_stream_falls_back_when_single_wide_table_record_exceeds_budget(monkeypatch):
    monkeypatch.setattr(feishu_stream.time, "sleep", lambda _: None)
    indices_md = (
        "| 指数 | 最新 | 涨跌幅 | 开盘 | 最高 | 最低 | 振幅 | 成交额(亿) |\n"
        "|------|------|--------|------|------|------|------|-----------|\n"
        "| 上证指数 | 3000.62 | 🔴 +1.25% | 2988.10 | 3012.45 | 2985.00 | 0.92% | 4521.30 |\n"
        "| 深证成指 | 9500.18 | 🔴 +1.68% | 9410.00 | 9540.20 | 9395.50 | 1.54% | 5810.45 |"
    )
    formatted_lines = format_feishu_markdown(indices_md).splitlines()

    # Subcase A: single 157-byte record exceeds 120-byte budget, but each line fits with page markers.
    client_line = DummyFeishuReplyClient(max_bytes=120)
    assert client_line.send_to_chat("chat_1", indices_md)
    pages_line = [call["content"] for call in client_line.calls]
    assert len(pages_line) > 2
    assert all(len(page.encode("utf-8")) <= 120 for page in pages_line)
    assert all(page.endswith(f"\n\n📄 {i}/{len(pages_line)}") for i, page in enumerate(pages_line, 1))
    reconstructed = [
        line
        for page in pages_line
        for line in page.split("\n\n📄")[0].splitlines()
    ]
    assert reconstructed == formatted_lines

    # Subcase B: even an individual metric line (77 bytes) exceeds a 55-byte budget -> char fallback.
    client_char = DummyFeishuReplyClient(max_bytes=55)
    assert client_char.send_to_chat("chat_1", indices_md)
    pages_char = [call["content"] for call in client_char.calls]
    assert len(pages_char) > 4
    assert all(len(page.encode("utf-8")) <= 55 for page in pages_char)
    joined = "".join(page.split("\n\n📄")[0].replace("\n", "") for page in pages_char)
    assert joined == "".join(formatted_lines)


def test_stream_wide_table_followed_by_indented_note_does_not_split_record(monkeypatch):
    """Exact formatter record boundaries prevent a trailing indented note from merging into the last micro-card."""
    monkeypatch.setattr(feishu_stream.time, "sleep", lambda _: None)
    indices_md = (
        "| 指数 | 最新 | 涨跌幅 | 开盘 | 最高 | 最低 | 振幅 | 成交额(亿) |\n"
        "|------|------|--------|------|------|------|------|-----------|\n"
        "| 上证指数 | 3000.6 | 🔴 +1.25% | 2988.10 | 3012.45 | 2985.00 | 0.92% | 4521.30 |\n"
        "| 深证成指 | 9500.18 | 🔴 +1.68% | 9410.00 | 9540.20 | 9395.50 | 1.54% | 5810.45 |"
    )
    formatted_indices = format_feishu_markdown(indices_md).splitlines()
    sh_record = "\n".join(formatted_indices[:3])
    sz_record = "\n".join(formatted_indices[3:])
    assert len(sz_record.encode("utf-8")) == 157

    report = f"{indices_md}\n  - 备注"

    for mode in ("send_to_chat", "reply_text"):
        # Budget 166 fits the 157-byte 深证成指 record intact without markers,
        # but merging "  - 备注" (168 bytes) would have forced splitting it.
        client = DummyFeishuReplyClient(max_bytes=166)
        if mode == "send_to_chat":
            assert client.send_to_chat("chat_1", report)
        else:
            assert client.reply_text("msg_1", report, at_user=True, user_id="ou_1")
        pages = [call["content"] for call in client.calls]
        assert len(pages) == 3
        assert all(len(page.encode("utf-8")) <= 166 for page in pages)
        assert pages[0] == sh_record
        assert pages[1] == sz_record
        assert pages[2] == "  - 备注"

        # Budget 167 fits the 157-byte record PLUS "\n\n📄 2/3" (10 bytes).
        client_marked = DummyFeishuReplyClient(max_bytes=167)
        if mode == "send_to_chat":
            assert client_marked.send_to_chat("chat_1", report)
        else:
            assert client_marked.reply_text("msg_1", report, at_user=True, user_id="ou_1")
        pages_marked = [call["content"] for call in client_marked.calls]
        assert len(pages_marked) == 3
        assert all(len(page.encode("utf-8")) <= 167 for page in pages_marked)
        assert pages_marked[0] == f"{sh_record}\n\n📄 1/3"
        assert pages_marked[1] == f"{sz_record}\n\n📄 2/3"
        assert pages_marked[2] == "  - 备注\n\n📄 3/3"


def test_stream_keeps_closed_fenced_code_block_intact_when_it_fits(monkeypatch):
    monkeypatch.setattr(feishu_stream.time, "sleep", lambda _: None)
    code_blocks = [
        "```python\nprice = 100.0\nvolume = 2000\n```",
        "~~~python\nprice = 100.0\nvolume = 2000\n~~~",
        "  ```python\n  price = 100.0\n  volume = 2000\n  ```",
        "````markdown\n```python\nx = 1\n```\n````",
    ]
    for code_block in code_blocks:
        report = f"{'a' * 140}\n\n{code_block}"
        client = DummyFeishuReplyClient(max_bytes=170)
        assert client.send_to_chat("chat_1", report)
        pages = [call["content"] for call in client.calls]
        assert len(pages) == 2
        assert pages[0].endswith("\n\n📄 1/2")
        assert pages[1].endswith("\n\n📄 2/2")
        assert all(len(page.encode("utf-8")) <= 170 for page in pages)
        assert pages[1].startswith(code_block)


def test_stream_uses_exact_per_page_marker_width_across_digit_boundaries(monkeypatch):
    monkeypatch.setattr(feishu_stream.time, "sleep", lambda _: None)

    # 9 -> 10 digit boundary: page 1 + "\n\n📄 1/10" is exactly 40 bytes (11-byte marker),
    # while page 10 + "\n\n📄 10/10" is 28 bytes (12-byte marker).
    report_10 = "x" * 29 + "\n" + "\n".join(["y" * 16] * 9)
    client_10 = DummyFeishuReplyClient(max_bytes=40)
    assert client_10.send_to_chat("chat_1", report_10)
    pages_10 = [call["content"] for call in client_10.calls]
    assert len(pages_10) == 10
    assert all(len(page.encode("utf-8")) <= 40 for page in pages_10)
    assert all(page.endswith(f"\n\n📄 {i}/10") for i, page in enumerate(pages_10, 1))
    assert pages_10[0] == f"{'x' * 29}\n\n📄 1/10"

    # 99 -> 100 digit boundary: page 1 + "\n\n📄 1/100" is exactly 41 bytes (12-byte marker).
    report_100 = "x" * 29 + "\n" + "\n".join(["y" * 16] * 99)
    client_100 = DummyFeishuReplyClient(max_bytes=41)
    assert client_100.send_to_chat("chat_1", report_100)
    pages_100 = [call["content"] for call in client_100.calls]
    assert len(pages_100) == 100
    assert all(len(page.encode("utf-8")) <= 41 for page in pages_100)
    assert all(page.endswith(f"\n\n📄 {i}/100") for i, page in enumerate(pages_100, 1))
    assert pages_100[0] == f"{'x' * 29}\n\n📄 1/100"

    # Small budget with a single oversized line still keeps valid page markers (no 24-byte cutoff).
    client_small = DummyFeishuReplyClient(max_bytes=32)
    assert client_small.send_to_chat("chat_1", "a" * 41)
    pages_small = [call["content"] for call in client_small.calls]
    assert len(pages_small) == 2
    assert all(len(page.encode("utf-8")) <= 32 for page in pages_small)
    assert pages_small[0] == f"{'a' * 22}\n\n📄 1/2"
    assert pages_small[1] == f"{'a' * 19}\n\n📄 2/2"


def test_stream_oversized_line_skips_whitespace_only_cards(monkeypatch):
    monkeypatch.setattr(feishu_stream.time, "sleep", lambda _: None)
    client = DummyFeishuReplyClient(max_bytes=5)
    assert client.send_to_chat("chat_1", "xxxxx     yyyyy")
    pages = [call["content"] for call in client.calls]
    assert pages == ["xxxxx", "yyyyy"]
    assert all(page.strip() for page in pages)


def test_send_to_chat_uses_legacy_feishu_markdown_formatter():
    client = DummyFeishuReplyClient(max_bytes=1000)
    text = "# 日报\n\n[详情](https://example.com/report)"

    result = client.send_to_chat(chat_id="chat_123", text=text)

    assert result is True
    assert client.calls[0]["content"] == format_feishu_markdown(text)


def test_stream_background_fails_fast_on_sdk_import_error_and_syncs_package_flag(monkeypatch):
    """OR-COR-0da35f7a: permanent SDK ImportError must fail fast and sync bot.platforms.FEISHU_SDK_AVAILABLE."""
    import builtins
    import bot.platforms as bot_platforms

    monkeypatch.setattr(feishu_stream, "FEISHU_SDK_AVAILABLE", True)
    monkeypatch.setattr(feishu_stream, "_stream_client", None)
    monkeypatch.setattr(feishu_stream, "lark", None)
    monkeypatch.setattr(feishu_stream, "ws", None)
    monkeypatch.setattr(feishu_stream, "_LARK_STREAM_CACHE", {})

    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "lark_oapi" or name.startswith("lark_oapi."):
            raise ModuleNotFoundError("No module named 'websockets'", name="websockets")
        return real_import(name, globals, locals, fromlist, level)

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
    )
    monkeypatch.setattr(builtins, "__import__", fake_import)
    with mock.patch("src.config.get_config", return_value=config):
        started = bot_platforms.start_feishu_stream_background()

    assert started is False
    assert feishu_stream.FEISHU_SDK_AVAILABLE is False
    assert bot_platforms.FEISHU_SDK_AVAILABLE is False
    assert feishu_stream._stream_client is None


def test_stream_background_fails_fast_when_websockets_missing_in_clean_subprocess():
    """OR-COR-0da35f7a: real lark_oapi installed without websockets must fail fast without retrying."""
    import importlib.util
    import subprocess
    import sys
    from pathlib import Path

    if importlib.util.find_spec("lark_oapi") is None:
        return

    repo_root = Path(__file__).resolve().parents[1]
    script = "\n".join([
        "import sys, threading",
        "from unittest import mock",
        "sys.modules['websockets'] = None",
        "import bot.platforms as bp",
        "import bot.platforms.feishu_stream as fs",
        "assert 'lark_oapi' not in sys.modules, 'lark_oapi imported eagerly'",
        "assert bp.FEISHU_SDK_AVAILABLE is True",
        "cfg = mock.Mock(feishu_app_id='cli_test', feishu_app_secret='secret', feishu_domain='feishu', feishu_stream_enabled=True)",
        "with mock.patch('src.config.get_config', return_value=cfg):",
        "    started = bp.start_feishu_stream_background()",
        "assert started is False, f'expected False, got {started}'",
        "assert fs.FEISHU_SDK_AVAILABLE is False",
        "assert bp.FEISHU_SDK_AVAILABLE is False",
        "from bot.platforms import FEISHU_SDK_AVAILABLE as imported_flag",
        "assert imported_flag is False",
        "assert fs._stream_client is None",
        "assert not any(t.name == 'FeishuStreamClient' and t.is_alive() for t in threading.enumerate())",
        "print('FAIL_FAST_OK')",
    ])
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "FAIL_FAST_OK" in proc.stdout


def test_run_in_background_does_not_retry_permanent_import_error():
    """Permanent ImportError inside start() must stop immediately instead of spinning in 5s retries."""
    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
    )
    calls = 0

    def failing_start():
        nonlocal calls
        calls += 1
        raise ImportError("No module named 'websockets'")

    with mock.patch.object(feishu_stream, "FEISHU_SDK_AVAILABLE", True), \
            mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(feishu_stream, "ws", create=True), \
            mock.patch.object(feishu_stream, "lark", create=True):
        client = FeishuStreamClient()
        with mock.patch.object(client, "start", side_effect=failing_start):
            client.start_background()
            assert client._background_thread is not None
            client._background_thread.join(timeout=2)

    assert not client._background_thread.is_alive()
    assert calls == 1
    assert client.is_running is False


def test_stop_during_background_startup_is_not_overwritten():
    """OR-COR-bdc36c5c: stop() during slow background SDK/reply init must stay stopped and never connect."""
    import threading

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
    )
    entered_init = threading.Event()
    allow_resume = threading.Event()
    ws_client = mock.Mock()

    def slow_reply_client(*args, **kwargs):
        entered_init.set()
        assert allow_resume.wait(timeout=5)
        return mock.Mock()

    with mock.patch.object(feishu_stream, "FEISHU_SDK_AVAILABLE", True), \
            mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(feishu_stream, "FeishuReplyClient", side_effect=slow_reply_client), \
            mock.patch.object(feishu_stream, "ws", create=True) as ws, \
            mock.patch.object(feishu_stream, "lark", create=True):
        ws.Client.return_value = ws_client
        client = FeishuStreamClient()
        client.start_background()
        assert entered_init.wait(timeout=2)

        client.stop()
        assert client.is_running is False

        allow_resume.set()
        assert client._background_thread is not None
        client._background_thread.join(timeout=2)

    assert not client._background_thread.is_alive()
    assert client.is_running is False
    assert client._ws_client is None
    assert client._message_handler is None
    ws.Client.assert_not_called()
    ws_client.start.assert_not_called()


def test_stop_during_ws_client_construction_does_not_start_ws_or_reopen_running():
    """OR-COR-bdc36c5c: stop() during ws.Client construction must not call ws_client.start() or flip is_running."""
    import threading

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
    )
    entered_ws_ctor = threading.Event()
    allow_resume = threading.Event()
    ws_client = mock.Mock()

    def slow_ws_ctor(*args, **kwargs):
        entered_ws_ctor.set()
        assert allow_resume.wait(timeout=5)
        return ws_client

    with mock.patch.object(feishu_stream, "FEISHU_SDK_AVAILABLE", True), \
            mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(feishu_stream, "ws", create=True) as ws, \
            mock.patch.object(feishu_stream, "lark", create=True):
        ws.Client.side_effect = slow_ws_ctor
        client = FeishuStreamClient()
        with mock.patch.object(client, "_create_event_handler", return_value=mock.Mock()):
            client.start_background()
            assert entered_ws_ctor.wait(timeout=2)

            client.stop()
            assert client.is_running is False

            allow_resume.set()
            assert client._background_thread is not None
            client._background_thread.join(timeout=2)

    assert not client._background_thread.is_alive()
    assert client.is_running is False
    assert client._ws_client is None
    ws_client.start.assert_not_called()


def test_stop_at_pre_start_log_prevents_ws_client_start():
    """OR-COR-bdc36c5c: stop() during pre-start logging must prevent ws_client.start()."""
    import threading

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
    )
    entered_log = threading.Event()
    allow_resume = threading.Event()
    ws_client = mock.Mock()
    real_info = feishu_stream.logger.info

    def pausing_info(msg, *args, **kwargs):
        if "Client started, waiting for messages" in str(msg):
            entered_log.set()
            assert allow_resume.wait(timeout=5)
        return real_info(msg, *args, **kwargs)

    with mock.patch.object(feishu_stream, "FEISHU_SDK_AVAILABLE", True), \
            mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(feishu_stream, "ws", create=True) as ws, \
            mock.patch.object(feishu_stream, "lark", create=True), \
            mock.patch.object(feishu_stream.logger, "info", side_effect=pausing_info):
        ws.Client.return_value = ws_client
        client = FeishuStreamClient()
        with mock.patch.object(client, "_create_event_handler", return_value=mock.Mock()):
            client.start_background()
            assert entered_log.wait(timeout=2)

            client.stop()
            assert client.is_running is False

            allow_resume.set()
            assert client._background_thread is not None
            client._background_thread.join(timeout=2)

    assert not client._background_thread.is_alive()
    assert client.is_running is False
    assert client._ws_client is None
    ws_client.start.assert_not_called()


def test_real_ws_client_start_guard_aborts_if_stopped_after_registration():
    """OR-COR-bdc36c5c: even if stop() races after ws_client registration, guarded _get_conn_url aborts before dialing."""
    import threading

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
    )
    entered_start = threading.Event()
    allow_connect = threading.Event()
    conn_url_called = False

    class FakeSDKWSClient:
        def __init__(self, **kwargs):
            self._auto_reconnect = kwargs.get("auto_reconnect", True)

        def _get_conn_url(self) -> str:
            nonlocal conn_url_called
            conn_url_called = True
            return "wss://example.invalid/ws"

        def start(self) -> None:
            entered_start.set()
            assert allow_connect.wait(timeout=5)
            # Mirrors lark_oapi.ws.Client.start(): calls _get_conn_url inside _connect()
            try:
                self._get_conn_url()
            except Exception:
                if self._auto_reconnect:
                    raise AssertionError("auto_reconnect should be disabled on stop abort")
                raise

    with mock.patch.object(feishu_stream, "FEISHU_SDK_AVAILABLE", True), \
            mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(feishu_stream, "ws", create=True) as ws, \
            mock.patch.object(feishu_stream, "lark", create=True):
        ws.Client.side_effect = lambda **kwargs: FakeSDKWSClient(**kwargs)
        client = FeishuStreamClient()
        with mock.patch.object(client, "_create_event_handler", return_value=mock.Mock()):
            client.start_background()
            assert entered_start.wait(timeout=2)

            client.stop()
            assert client.is_running is False

            allow_connect.set()
            assert client._background_thread is not None
            client._background_thread.join(timeout=2)

    assert not client._background_thread.is_alive()
    assert client.is_running is False
    assert client._ws_client is None
    assert conn_url_called is False


def test_restart_refused_while_previous_background_thread_alive(monkeypatch):
    """OR-COR-b8c53e76: stop() + start_background() while old receive thread is alive must not spawn a second thread."""
    import threading
    import bot.platforms as bot_platforms

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
    )
    first_started = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    release_second = threading.Event()

    ws1 = mock.Mock(name="ws1")
    ws1._auto_reconnect = True

    def ws1_start():
        first_started.set()
        assert release_first.wait(timeout=5)

    ws1.start.side_effect = ws1_start

    ws2 = mock.Mock(name="ws2")
    ws2._auto_reconnect = True

    def ws2_start():
        second_started.set()
        assert release_second.wait(timeout=5)

    ws2.start.side_effect = ws2_start

    with mock.patch.object(feishu_stream, "FEISHU_SDK_AVAILABLE", True), \
            mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(feishu_stream, "ws", create=True) as ws, \
            mock.patch.object(feishu_stream, "lark", create=True):
        ws.Client.side_effect = [ws1, ws2]
        client = FeishuStreamClient()
        monkeypatch.setattr(feishu_stream, "_stream_client", client)

        with mock.patch.object(client, "_create_event_handler", return_value=mock.Mock()):
            client.start_background()
            thread1 = client._background_thread
            assert first_started.wait(timeout=2)
            assert thread1 is not None and thread1.is_alive()

            # Stop while SDK receive loop thread is still blocked/alive
            client.stop()
            assert client.is_running is False
            assert ws1._auto_reconnect is False
            assert thread1.is_alive()

            # Restart attempt while old thread is alive must be refused (no colliding 2nd thread)
            assert bot_platforms.start_feishu_stream_background() is False
            assert client._background_thread is thread1
            assert client.is_running is False
            assert ws.Client.call_count == 1

            # Once old thread exits, restart succeeds cleanly
            release_first.set()
            thread1.join(timeout=2)
            assert not thread1.is_alive()

            assert bot_platforms.start_feishu_stream_background() is True
            thread2 = client._background_thread
            assert thread2 is not None and thread2 is not thread1
            assert second_started.wait(timeout=2)
            assert client.is_running is True
            assert ws.Client.call_count == 2

            client.stop()
            release_second.set()
            thread2.join(timeout=2)

    assert client.is_running is False


def test_send_raw_card_to_chat_resolves_lazy_sdk_symbols(monkeypatch):
    """Ensure #2782 Card 2.0 _send_raw_card_to_chat resolves CreateMessageRequest lazily when globals are None."""
    fake_req = mock.Mock(name="built_request")
    fake_req_builder = mock.MagicMock()
    fake_req_builder.receive_id_type.return_value = fake_req_builder
    fake_req_builder.request_body.return_value = fake_req_builder
    fake_req_builder.build.return_value = fake_req
    fake_req_cls = mock.MagicMock()
    fake_req_cls.builder.return_value = fake_req_builder

    fake_body = mock.Mock(name="built_body")
    fake_body_builder = mock.MagicMock()
    fake_body_builder.receive_id.return_value = fake_body_builder
    fake_body_builder.content.return_value = fake_body_builder
    fake_body_builder.msg_type.return_value = fake_body_builder
    fake_body_builder.build.return_value = fake_body
    fake_body_cls = mock.MagicMock()
    fake_body_cls.builder.return_value = fake_body_builder

    fake_resp = mock.Mock()
    fake_resp.success.return_value = True

    reply_client = FeishuReplyClient.__new__(FeishuReplyClient)
    reply_client._client = mock.MagicMock()
    reply_client._client.im.v1.message.create.return_value = fake_resp

    # Module globals remain None while private cache holds lazy-loaded SDK symbols
    monkeypatch.setattr(feishu_stream, "FEISHU_SDK_AVAILABLE", True)
    monkeypatch.setattr(feishu_stream, "CreateMessageRequest", None)
    monkeypatch.setattr(feishu_stream, "CreateMessageRequestBody", None)
    monkeypatch.setattr(
        feishu_stream,
        "_LARK_STREAM_CACHE",
        {
            "CreateMessageRequest": fake_req_cls,
            "CreateMessageRequestBody": fake_body_cls,
        },
    )

    status = reply_client._send_raw_card_to_chat(
        '{"schema":"2.0"}',
        chat_id="oc_chat_1",
        receive_id_type="chat_id",
    )

    assert status == "ok"
    reply_client._client.im.v1.message.create.assert_called_once_with(fake_req)
    fake_body_builder.receive_id.assert_called_once_with("oc_chat_1")
    fake_body_builder.content.assert_called_once_with('{"schema":"2.0"}')
    fake_body_builder.msg_type.assert_called_once_with("interactive")


def test_real_sdk_lazy_import_inside_running_asyncio_loop_uses_worker_loop():
    """Real lark-oapi: first lazy import & start_background inside asyncio.run() must use a worker-owned loop."""
    import importlib.util
    import subprocess
    import sys
    from pathlib import Path

    if importlib.util.find_spec("lark_oapi") is None:
        return

    repo_root = Path(__file__).resolve().parents[1]
    script = "\n".join([
        "import asyncio, json, sys, threading",
        "from unittest import mock",
        "import requests, websockets",
        "import bot.platforms as bp",
        "assert 'lark_oapi' not in sys.modules, 'lark_oapi imported eagerly'",
        "cfg = mock.Mock(",
        "    feishu_app_id='cli_test',",
        "    feishu_app_secret='secret',",
        "    feishu_domain='feishu',",
        "    feishu_encrypt_key='',",
        "    feishu_verification_token='',",
        ")",
        "endpoint_payload = json.dumps({",
        "    'code': 0,",
        "    'msg': 'ok',",
        "    'data': {",
        "        'URL': 'ws://127.0.0.1:9/ws?device_id=dev1&service_id=1',",
        "        'ClientConfig': {'ReconnectCount': -1, 'ReconnectInterval': 60, 'ReconnectNonce': 0, 'PingInterval': 60},",
        "    },",
        "}).encode('utf-8')",
        "fake_http_resp = mock.Mock(status_code=200, content=endpoint_payload)",
        "connected = threading.Event()",
        "closed = threading.Event()",
        "class FakeWSConn:",
        "    async def recv(self):",
        "        connected.set()",
        "        await asyncio.Future()",
        "    async def send(self, data):",
        "        pass",
        "    async def close(self):",
        "        closed.set()",
        "async def fake_ws_connect(url, **kwargs):",
        "    return FakeWSConn()",
        "async def app_main():",
        "    app_loop = asyncio.get_running_loop()",
        "    with mock.patch('src.config.get_config', return_value=cfg), \\",
        "         mock.patch.object(requests, 'post', return_value=fake_http_resp), \\",
        "         mock.patch.object(websockets, 'connect', side_effect=fake_ws_connect):",
        "        client = bp.FeishuStreamClient('cli_test', 'secret')",
        "        client.start_background()",
        "        assert await asyncio.to_thread(connected.wait, 5), 'worker failed to connect'",
        "        assert client._worker_loop is not None",
        "        assert client._worker_loop is not app_loop",
        "        assert client.is_running is True",
        "        client.stop()",
        "        await asyncio.to_thread(client._background_thread.join, 5)",
        "        assert not client._background_thread.is_alive()",
        "        assert client.is_running is False",
        "        assert closed.is_set()",
        "        # Verify clean restart still works inside the same running app loop",
        "        connected.clear()",
        "        closed.clear()",
        "        client.start_background()",
        "        assert await asyncio.to_thread(connected.wait, 5), 'worker failed to reconnect on restart'",
        "        client.stop()",
        "        await asyncio.to_thread(client._background_thread.join, 5)",
        "        assert not client._background_thread.is_alive()",
        "        assert closed.is_set()",
        "asyncio.run(app_main())",
        "print('WORKER_LOOP_OK')",
    ])
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "WORKER_LOOP_OK" in proc.stdout


def test_real_sdk_stop_cancels_in_progress_reconnect_loop_and_allows_restart(monkeypatch):
    """Real lark-oapi: stop() must cancel an active unlimited _reconnect() loop promptly so restart succeeds."""
    import asyncio
    import importlib.util
    import json
    import threading
    import requests
    import websockets

    if importlib.util.find_spec("lark_oapi") is None:
        return

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
        feishu_encrypt_key="",
        feishu_verification_token="",
    )
    endpoint_payload = json.dumps(
        {
            "code": 0,
            "msg": "ok",
            "data": {
                "URL": "ws://127.0.0.1:9/ws?device_id=dev2&service_id=2",
                "ClientConfig": {
                    "ReconnectCount": -1,
                    "ReconnectInterval": 60,
                    "ReconnectNonce": 0,
                    "PingInterval": 60,
                },
            },
        }
    ).encode("utf-8")
    fake_http_resp = mock.Mock(status_code=200, content=endpoint_payload)

    ws_attempts = 0
    reconnect_attempt_seen = threading.Event()
    restarted_connected = threading.Event()
    restarted_closed = threading.Event()
    allow_connect = False

    class FakeWSConn:
        async def recv(self):
            restarted_connected.set()
            await asyncio.Future()

        async def send(self, data):
            pass

        async def close(self):
            restarted_closed.set()

    async def fake_ws_connect(url, **kwargs):
        nonlocal ws_attempts
        ws_attempts += 1
        if not allow_connect:
            if ws_attempts >= 2:
                reconnect_attempt_seen.set()
            raise OSError("simulated network failure")
        return FakeWSConn()

    monkeypatch.setattr(feishu_stream, "FEISHU_SDK_AVAILABLE", True)
    monkeypatch.setattr(feishu_stream, "lark", None)
    monkeypatch.setattr(feishu_stream, "ws", None)

    with mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(requests, "post", return_value=fake_http_resp), \
            mock.patch.object(websockets, "connect", side_effect=fake_ws_connect):
        client = FeishuStreamClient("cli_test", "secret")
        client.start_background()
        # Attempt 1 fails initial _connect(), entering real SDK _reconnect(); attempt 2 fails inside _try_connect()
        # and puts real SDK into its 60-second unlimited retry sleep.
        assert reconnect_attempt_seen.wait(timeout=5)
        first_thread = client._background_thread
        assert first_thread is not None and first_thread.is_alive()

        # Stop must cancel the active reconnect task immediately (well under the 60s retry interval).
        client.stop()
        first_thread.join(timeout=3)
        assert not first_thread.is_alive()
        assert client.is_running is False
        assert client._worker_loop is None

        # Restart must now succeed cleanly with a fresh worker loop and connect.
        allow_connect = True
        client.start_background()
        assert restarted_connected.wait(timeout=5)
        assert client.is_running is True

        client.stop()
        assert client._background_thread is not None
        client._background_thread.join(timeout=3)
        assert not client._background_thread.is_alive()
        assert client.is_running is False
        assert restarted_closed.is_set()


def test_real_sdk_stop_as_websocket_handshake_completes_exits_and_allows_restart(monkeypatch):
    """Real lark-oapi: stop() as WS handshake completes must not let _select() escape cancellation."""
    import asyncio
    import importlib.util
    import json
    import threading
    import requests
    import websockets

    if importlib.util.find_spec("lark_oapi") is None:
        return

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
        feishu_encrypt_key="",
        feishu_verification_token="",
    )
    endpoint_payload = json.dumps(
        {
            "code": 0,
            "msg": "ok",
            "data": {
                "URL": "ws://127.0.0.1:9/ws?device_id=dev3&service_id=3",
                "ClientConfig": {
                    "ReconnectCount": -1,
                    "ReconnectInterval": 60,
                    "ReconnectNonce": 0,
                    "PingInterval": 60,
                },
            },
        }
    ).encode("utf-8")
    fake_http_resp = mock.Mock(status_code=200, content=endpoint_payload)

    first_closed = threading.Event()
    second_connected = threading.Event()
    second_closed = threading.Event()
    attempt = 0

    class FirstWSConn:
        async def recv(self):
            await asyncio.Future()

        async def send(self, data):
            pass

        async def close(self):
            first_closed.set()

    class SecondWSConn:
        async def recv(self):
            second_connected.set()
            await asyncio.Future()

        async def send(self, data):
            pass

        async def close(self):
            second_closed.set()

    client: FeishuStreamClient

    async def fake_ws_connect(url, **kwargs):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            # Trigger stop() right as the handshake completes, before Client.start() creates _select().
            client.stop()
            return FirstWSConn()
        return SecondWSConn()

    monkeypatch.setattr(feishu_stream, "FEISHU_SDK_AVAILABLE", True)
    monkeypatch.setattr(feishu_stream, "lark", None)
    monkeypatch.setattr(feishu_stream, "ws", None)

    with mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(requests, "post", return_value=fake_http_resp), \
            mock.patch.object(websockets, "connect", side_effect=fake_ws_connect):
        client = FeishuStreamClient("cli_test", "secret")
        client.start_background()
        first_thread = client._background_thread
        assert first_thread is not None
        first_thread.join(timeout=3)
        assert not first_thread.is_alive()
        assert client.is_running is False
        assert first_closed.is_set()

        # Restart must succeed cleanly because the stopped worker exited.
        client.start_background()
        assert second_connected.wait(timeout=5)
        assert client.is_running is True

        client.stop()
        assert client._background_thread is not None
        client._background_thread.join(timeout=3)
        assert not client._background_thread.is_alive()
        assert second_closed.is_set()


def test_real_sdk_overlapping_second_client_cannot_overwrite_active_sdk_loop(monkeypatch):
    """Real lark-oapi: a second FeishuStreamClient must not overwrite the active client's SDK loop."""
    import asyncio
    import importlib.util
    import json
    import threading
    import pytest
    import requests
    import websockets

    if importlib.util.find_spec("lark_oapi") is None:
        return

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
        feishu_encrypt_key="",
        feishu_verification_token="",
    )
    endpoint_payload = json.dumps(
        {
            "code": 0,
            "msg": "ok",
            "data": {
                "URL": "ws://127.0.0.1:9/ws?device_id=dev4&service_id=4",
                "ClientConfig": {
                    "ReconnectCount": -1,
                    "ReconnectInterval": 60,
                    "ReconnectNonce": 0,
                    "PingInterval": 60,
                },
            },
        }
    ).encode("utf-8")
    fake_http_resp = mock.Mock(status_code=200, content=endpoint_payload)

    connected_events = [threading.Event(), threading.Event()]
    connect_idx = 0

    class FakeWSConn:
        def __init__(self, idx: int):
            self._idx = idx

        async def recv(self):
            connected_events[self._idx].set()
            await asyncio.Future()

        async def send(self, data):
            pass

        async def close(self):
            pass

    async def fake_ws_connect(url, **kwargs):
        nonlocal connect_idx
        idx = connect_idx
        connect_idx += 1
        return FakeWSConn(idx)

    monkeypatch.setattr(feishu_stream, "FEISHU_SDK_AVAILABLE", True)
    monkeypatch.setattr(feishu_stream, "lark", None)
    monkeypatch.setattr(feishu_stream, "ws", None)

    with mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(requests, "post", return_value=fake_http_resp), \
            mock.patch.object(websockets, "connect", side_effect=fake_ws_connect):
        client1 = FeishuStreamClient("cli_test_1", "secret_1")
        client2 = FeishuStreamClient("cli_test_2", "secret_2")

        client1.start_background()
        assert connected_events[0].wait(timeout=5)
        ws_client_mod = feishu_stream._get_real_ws_client_module(feishu_stream._resolve_sdk_symbol("ws"))
        assert ws_client_mod is not None
        active_sdk_loop = ws_client_mod.loop

        # Overlapping background start on client2 is refused without replacing ws_client_mod.loop.
        client2.start_background()
        assert client2.is_running is False
        assert client2._background_thread is None
        assert ws_client_mod.loop is active_sdk_loop

        # Overlapping blocking start on client2 raises RuntimeError without replacing ws_client_mod.loop.
        with pytest.raises(RuntimeError):
            client2.start()
        assert client2.is_running is False
        assert ws_client_mod.loop is active_sdk_loop

        # Overlapping blocking start on the SAME connected client1 must ALSO fail without replacing its loop.
        active_worker_loop = client1._worker_loop
        with pytest.raises(RuntimeError):
            client1.start()
        assert client1.is_running is True
        assert client1._worker_loop is active_worker_loop
        assert ws_client_mod.loop is active_sdk_loop

        # Stopping client1 releases process-wide ownership so client2 can start cleanly.
        client1.stop()
        assert client1._background_thread is not None
        client1._background_thread.join(timeout=3)
        assert not client1._background_thread.is_alive()

        client2.start_background()
        assert connected_events[1].wait(timeout=5)
        assert client2.is_running is True

        client2.stop()
        assert client2._background_thread is not None
        client2._background_thread.join(timeout=3)
        assert not client2._background_thread.is_alive()


def test_real_sdk_repeated_stop_still_closes_websocket_cleanly(monkeypatch):
    """Real lark-oapi: calling stop() twice must not cancel teardown's _disconnect() socket close."""
    import asyncio
    import importlib.util
    import json
    import threading
    import requests
    import websockets

    if importlib.util.find_spec("lark_oapi") is None:
        return

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
        feishu_encrypt_key="",
        feishu_verification_token="",
    )
    endpoint_payload = json.dumps(
        {
            "code": 0,
            "msg": "ok",
            "data": {
                "URL": "ws://127.0.0.1:9/ws?device_id=dev5&service_id=5",
                "ClientConfig": {
                    "ReconnectCount": -1,
                    "ReconnectInterval": 60,
                    "ReconnectNonce": 0,
                    "PingInterval": 60,
                },
            },
        }
    ).encode("utf-8")
    fake_http_resp = mock.Mock(status_code=200, content=endpoint_payload)

    connected = threading.Event()
    closed = threading.Event()
    client: FeishuStreamClient

    class SlowCloseWSConn:
        async def recv(self):
            connected.set()
            await asyncio.Future()

        async def send(self, data):
            pass

        async def close(self):
            # Trigger a second stop() right while teardown is closing the socket.
            client.stop()
            await asyncio.sleep(0)
            closed.set()

    async def fake_ws_connect(url, **kwargs):
        return SlowCloseWSConn()

    monkeypatch.setattr(feishu_stream, "FEISHU_SDK_AVAILABLE", True)
    monkeypatch.setattr(feishu_stream, "lark", None)
    monkeypatch.setattr(feishu_stream, "ws", None)

    with mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(requests, "post", return_value=fake_http_resp), \
            mock.patch.object(websockets, "connect", side_effect=fake_ws_connect):
        client = FeishuStreamClient("cli_test", "secret")
        client.start_background()
        assert connected.wait(timeout=5)
        assert client._worker_loop is not None

        # Call stop() twice back-to-back (and a third time inside close())
        client.stop()
        client.stop()
        assert client._background_thread is not None
        client._background_thread.join(timeout=3)

    assert not client._background_thread.is_alive()
    assert client.is_running is False
    assert closed.is_set()


def test_real_sdk_blocking_start_restores_caller_event_loop_on_failure(monkeypatch):
    """Real lark-oapi: blocking start() must restore the caller thread's prior asyncio loop on failure."""
    import asyncio
    import importlib.util
    import json
    import pytest
    import requests

    if importlib.util.find_spec("lark_oapi") is None:
        return

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
        feishu_encrypt_key="",
        feishu_verification_token="",
    )
    # Non-retryable ClientException response (code=100004003 != OK/SYSTEM_BUSY/INTERNAL_ERROR)
    client_err_payload = json.dumps({"code": 100004003, "msg": "invalid app"}).encode("utf-8")
    fake_http_resp = mock.Mock(status_code=200, content=client_err_payload)

    monkeypatch.setattr(feishu_stream, "FEISHU_SDK_AVAILABLE", True)
    monkeypatch.setattr(feishu_stream, "lark", None)
    monkeypatch.setattr(feishu_stream, "ws", None)

    caller_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(caller_loop)
    try:
        with mock.patch("src.config.get_config", return_value=config), \
                mock.patch.object(requests, "post", return_value=fake_http_resp):
            client = FeishuStreamClient("cli_test", "secret")
            with pytest.raises(Exception):
                client.start()
        assert asyncio.get_event_loop() is caller_loop
        assert client.is_running is False
    finally:
        asyncio.set_event_loop(None)
        caller_loop.close()
