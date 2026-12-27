# -*- coding: utf-8 -*-
"""
Unit tests for formatters.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.formatters import (
    chunk_content_by_max_words,
    chunk_content_by_max_bytes,
    chunk_markdown_preserving_blocks,
    format_feishu_markdown,
    format_slack_mrkdwn,
    format_telegram_markdown,
    format_wechat_markdown,
    markdown_tables_to_key_value_rows,
    markdown_to_html_document,
    slice_at_max_bytes,
    TRUNCATION_SUFFIX,
    MIN_MAX_WORDS,
    MIN_MAX_BYTES,
    _slice_at_effective_len,
    _chunk_by_max_words,
    utf16_len,
)


class TestChunkContentByMaxWords(unittest.TestCase):
    """Tests for chunk_content_by_max_words."""

    def test_empty_string_returns_single_empty_chunk(self):
        result = chunk_content_by_max_words("", 100)
        self.assertEqual(result, [""])

    def test_short_content_no_separators_returns_single_chunk(self):
        text = "Short message without separators."
        result = chunk_content_by_max_words(text, 100)
        self.assertEqual(result, [text])

    def test_content_with_dash_separator_fits_in_one_chunk(self):
        text = "Part A\n---\nPart B"
        result = chunk_content_by_max_words(text, 500)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0], text)

    def test_content_with_dash_separator_exceeds_max_splits_into_chunks(self):
        # Use small max_words so the two parts together exceed limit
        part_a = "A" * 50
        part_b = "B" * 50
        text = f"{part_a}\n---\n{part_b}"
        result = chunk_content_by_max_words(text, 60)
        self.assertGreaterEqual(len(result), 2)
        self.assertEqual("".join(result), text)

    def test_level_one_heading_content_splits_without_recursive_failure(self):
        part_a = "A" * 40
        part_b = "B" * 40
        text = f"{part_a}\n# Section\n{part_b}"

        result = chunk_content_by_max_words(text, 60)

        self.assertGreaterEqual(len(result), 2)
        joined = "".join(result).replace(TRUNCATION_SUFFIX, "")
        self.assertEqual(joined, text)

    def test_long_level_one_section_does_not_duplicate_buffered_preamble(self):
        text = "Intro\n# Section\n" + "B" * 2500

        result = chunk_content_by_max_words(text, 2000)

        joined = "".join(result).replace(TRUNCATION_SUFFIX, "")
        self.assertEqual(joined, text)

    def test_long_content_without_separators_gets_force_split_with_suffix(self):
        long_text = "X" * 200
        result = chunk_content_by_max_words(long_text, 50)
        self.assertGreater(len(result), 1)
        # First chunks should end with the truncation suffix
        self.assertIn(TRUNCATION_SUFFIX, result[0])
        
    def test_content_with_dash_separator_with_long_sections(self):
        part_a = "A" * 80
        part_b = "B" * 80
        text = f"{part_a}\n---\n{part_b}"
        result = chunk_content_by_max_words(text, 40)
        content = ""
        for r in result[:-1]:
            content += r.replace(TRUNCATION_SUFFIX, "")
            self.assertTrue(TRUNCATION_SUFFIX in r or "\n---\n" in r)
            self.assertLessEqual(len(r), 40)
        self.assertEqual(content + result[-1], text)
        
    def test_chunk_with_emoji(self):
        text = "A" * 79 + "🎯"
        result = chunk_content_by_max_words(text, 80, special_char_len=2)
        self.assertEqual(len(result), 2)

    def test_slice_at_effective_len_with_max_effective_at_least_special_char_len(self):
        chunk, rest = _slice_at_effective_len("🎯", 2, special_char_len=2)
        self.assertEqual(chunk, "🎯")
        self.assertEqual(rest, "")

    def test_chunk_by_max_words_emoji_first_char_makes_progress(self):
        result = _chunk_by_max_words("🎯ab", MIN_MAX_WORDS, special_char_len=2)
        self.assertGreaterEqual(len(result), 1)
        self.assertEqual("".join(r.replace(TRUNCATION_SUFFIX, "") for r in result), "🎯ab")
        
    def test_chunk_raises_when_max_words_below_min_in_recursion(self):
        # Safe guard测试，避免无限循环，抛出错误
        with self.assertRaises(ValueError) as ctx:
            chunk_content_by_max_words("\n---\n###\n**\n##\n\n", MIN_MAX_WORDS, special_char_len=2)
        self.assertIn(str(MIN_MAX_WORDS), str(ctx.exception))

    def test_chunk_by_max_words_raises_when_max_words_below_min(self):
        # Safe guard测试，避免无限循环，抛出错误
        with self.assertRaises(ValueError) as ctx:
            _chunk_by_max_words("🎯ab", 2, special_char_len=2)
        self.assertIn(str(MIN_MAX_WORDS), str(ctx.exception))


class TestChunkContentByMaxBytes(unittest.TestCase):
    """Tests for chunk_content_by_max_bytes."""

    def test_empty_string_returns_single_empty_chunk(self):
        result = chunk_content_by_max_bytes("", 500)
        self.assertEqual(result, [""])

    def test_short_content_fits_in_one_chunk(self):
        text = "Short message."
        result = chunk_content_by_max_bytes(text, 500)
        self.assertEqual(result, [text])

    def test_content_under_max_bytes_returns_single_chunk(self):
        text = "A" * 100
        result = chunk_content_by_max_bytes(text, 500)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0], text)

    def test_content_with_dash_separator_fits_in_one_chunk(self):
        text = "Part A\n---\nPart B"
        result = chunk_content_by_max_bytes(text, 500)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0], text)

    def test_content_with_dash_separator_exceeds_max_splits_into_chunks(self):
        part_a = "A" * 150
        part_b = "B" * 150
        text = f"{part_a}\n---\n{part_b}"
        result = chunk_content_by_max_bytes(text, 200)
        self.assertGreaterEqual(len(result), 2)
        joined = "".join(result).replace(TRUNCATION_SUFFIX, "")
        self.assertEqual(joined, text)

    def test_level_one_heading_content_splits_without_recursive_failure(self):
        part_a = "A" * 80
        part_b = "B" * 80
        text = f"{part_a}\n# Section\n{part_b}"

        result = chunk_content_by_max_bytes(text, 100)

        self.assertGreaterEqual(len(result), 2)
        joined = "".join(result).replace(TRUNCATION_SUFFIX, "")
        self.assertEqual(joined, text)

    def test_multiple_sections_in_one_chunk_no_double_separator(self):
        # When multiple sections fit in one chunk, they must be concatenated without
        # inserting an extra separator (sections already have separator appended).
        text = "Part A\n---\nPart B\n---\nPart C"
        result = chunk_content_by_max_bytes(text, 500)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0], text)
        self.assertNotIn("\n---\n\n---\n", result[0])

    def test_long_content_without_separators_gets_force_split_with_suffix(self):
        long_text = "X" * 500
        result = chunk_content_by_max_bytes(long_text, 300)
        self.assertGreater(len(result), 1)
        self.assertIn(TRUNCATION_SUFFIX, result[0])

    def test_each_chunk_under_max_bytes(self):
        long_text = "Z" * 800
        max_bytes = 300
        result = chunk_content_by_max_bytes(long_text, max_bytes)
        for chunk in result:
            self.assertLessEqual(len(chunk.encode("utf-8")), max_bytes + 50)

    def test_raises_when_max_bytes_below_min(self):
        with self.assertRaises(ValueError) as ctx:
            chunk_content_by_max_bytes("hello", MIN_MAX_BYTES - 1)
        self.assertIn(str(MIN_MAX_BYTES), str(ctx.exception))

    def test_add_page_marker_appends_marker_to_each_chunk(self):
        text = "A" * 300
        result = chunk_content_by_max_bytes(text, 400, add_page_marker=True)
        self.assertGreaterEqual(len(result), 1)
        for i, chunk in enumerate(result):
            self.assertIn(f"{i + 1}/{len(result)}", chunk)

    def test_utf8_multibyte_boundary_not_split_mid_character(self):
        # Chinese chars are 3 bytes in UTF-8; ensure we don't split in the middle
        text = "\u6d4b" * 100  # 300 bytes in UTF-8
        result = chunk_content_by_max_bytes(text, 150)
        self.assertGreaterEqual(len(result), 2)
        for chunk in result:
            s = chunk.replace(TRUNCATION_SUFFIX, "")
            s.encode("utf-8").decode("utf-8")  # must not raise
        joined = "".join(c.replace(TRUNCATION_SUFFIX, "") for c in result)
        self.assertEqual(joined, text)

    def test_slice_at_max_bytes_returns_truncated_and_remaining_parts(self):
        chunk, remaining = slice_at_max_bytes("测试ABC", 7)
        self.assertEqual(chunk, "测试A")
        self.assertEqual(remaining, "BC")


class TestChunkMarkdownPreservingBlocks(unittest.TestCase):
    """Tests for markdown-aware notification chunking."""

    @staticmethod
    def _strip_chunk_suffix(chunk):
        return chunk.rsplit("\n\n(", 1)[0] if "\n\n(" in chunk else chunk

    def test_preserves_fenced_code_boundaries_when_split_inside_block(self):
        text = (
            "## Report\n\n"
            "```python\n"
            + "\n".join(f"print({i})" for i in range(20))
            + "\n```\n\n"
            "Done"
        )

        chunks = chunk_markdown_preserving_blocks(text, 120)

        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            body = self._strip_chunk_suffix(chunk)
            self.assertEqual(body.count("```") % 2, 0)
        bodies = [self._strip_chunk_suffix(chunk) for chunk in chunks]
        self.assertTrue(any(body.endswith("```") for body in bodies[:-1]))
        self.assertTrue(any(body.startswith("```python\n") for body in bodies[1:]))

    def test_preserves_indentation_when_carrying_fenced_code(self):
        text = (
            "## Report\n\n"
            "```python\n"
            + "\n".join(f"    print({i})" for i in range(20))
            + "\n```\n\n"
            "Done"
        )

        chunks = chunk_markdown_preserving_blocks(text, 120)

        carried_bodies = [
            self._strip_chunk_suffix(chunk)
            for chunk in chunks[1:]
            if self._strip_chunk_suffix(chunk).startswith("```python\n")
        ]
        self.assertTrue(carried_bodies)
        self.assertTrue(
            any(body.startswith("```python\n    print(") for body in carried_bodies)
        )
        self.assertFalse(
            any(body.startswith("```python\nprint(") for body in carried_bodies)
        )

    def test_preserves_space_delimiter_inside_fenced_code(self):
        text = "```python\n" + "value =" + (" item" * 30) + "\n```"

        chunks = chunk_markdown_preserving_blocks(text, 70)

        carried_bodies = [
            self._strip_chunk_suffix(chunk)
            for chunk in chunks[1:]
            if self._strip_chunk_suffix(chunk).startswith("```python\n")
        ]
        self.assertTrue(any(body.startswith("```python\n item") for body in carried_bodies))
        self.assertFalse(any(body.startswith("```python\nitem") for body in carried_bodies))

    def test_preserves_nested_list_indentation_after_split(self):
        text = (
            "- parent with enough words here\n"
            "  - nested child keeps indentation after chunking "
            + ("word " * 20)
        )

        chunks = chunk_markdown_preserving_blocks(text, 70)

        bodies = [self._strip_chunk_suffix(chunk) for chunk in chunks]
        self.assertTrue(any(body.startswith("  - nested child") for body in bodies[1:]))
        self.assertFalse(any(body.startswith("- nested child") for body in bodies[1:]))

    def test_avoids_splitting_inside_inline_code(self):
        text = "Intro " + ("word " * 8) + "`inline code with spaces and (parens)` tail " + ("more " * 20)

        chunks = chunk_markdown_preserving_blocks(text, 70)

        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            body = self._strip_chunk_suffix(chunk)
            self.assertEqual(body.count("`") % 2, 0)

    def test_avoids_splitting_inside_markdown_links(self):
        link = "[full report](https://example.com/reports/2026/05/30/daily-stock-analysis?channel=feishu)"
        text = (
            "Intro "
            + ("word " * 8)
            + link
            + " tail "
            + ("more " * 20)
        )

        chunks = chunk_markdown_preserving_blocks(text, 130)

        self.assertGreater(len(chunks), 1)
        bodies = [self._strip_chunk_suffix(chunk) for chunk in chunks]
        self.assertTrue(any(link in body for body in bodies))
        self.assertEqual([body for body in bodies if "[full report" in body and link not in body], [])

    def test_supports_utf16_length_function(self):
        text = "😀" * 20

        chunks = chunk_markdown_preserving_blocks(text, 20, len_fn=utf16_len)

        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(utf16_len(chunk), 20)

    def test_add_page_marker_appends_stable_markers(self):
        text = "A" * 180

        chunks = chunk_markdown_preserving_blocks(text, 80, add_page_marker=True)

        self.assertGreater(len(chunks), 1)
        for i, chunk in enumerate(chunks):
            self.assertIn(f"{i + 1}/{len(chunks)}", chunk)


class TestNotificationMarkdownFormatters(unittest.TestCase):
    """Tests for chat-friendly report Markdown conversions."""

    @staticmethod
    def _first_fenced_code_body(text):
        return text.split("```markdown\n", 1)[1].split("\n```", 1)[0]

    def test_markdown_tables_to_key_value_rows(self):
        text = "| 股票 | 评级 |\n| --- | --- |\n| 600519 | 买入 |\n| AAPL | 观望 |"

        result = markdown_tables_to_key_value_rows(text)

        self.assertNotIn("| --- |", result)
        self.assertIn("• 600519：买入", result)
        self.assertIn("• AAPL：观望", result)

    def test_markdown_tables_to_key_value_rows_compacts_report_metric_tables(self):
        text = (
            "| 价格指标 | 当前价 |\n"
            "|---------|------|\n"
            "| MA5 | 1292.85 |\n"
            "| 支撑位 | 1302.77 |\n\n"
            "| 板块 | 类型 |\n"
            "|:-----|:----:|\n"
            "| 白酒Ⅲ | N/A |"
        )

        result = markdown_tables_to_key_value_rows(text)

        self.assertIn("• MA5：1292.85", result)
        self.assertIn("• 支撑位：1302.77", result)
        self.assertIn("• 白酒Ⅲ", result)
        self.assertNotIn("价格指标：MA5", result)
        self.assertNotIn("类型：N/A", result)

    def test_markdown_tables_to_key_value_rows_preserves_empty_cells(self):
        text = (
            "| Header1 | Header2 | Header3 |\n"
            "|---------|---------|---------|\n"
            "| Value1  |         | Value3  |\n"
            "| Tail1   | Tail2   |         |"
        )
        colon = "\uff1a"

        result = markdown_tables_to_key_value_rows(text)

        self.assertIn(f"Header1{colon}Value1 | Header2{colon} | Header3{colon}Value3", result)
        self.assertIn(f"Header1{colon}Tail1 | Header2{colon}Tail2 | Header3{colon}", result)
        self.assertNotIn(f"Header2{colon}Value3", result)

    def test_markdown_tables_to_key_value_rows_keeps_fenced_code_tables(self):
        text = (
            "```markdown\n"
            "| 股票 | 评级 |\n"
            "| --- | --- |\n"
            "| 示例 | 不应转换 |\n"
            "```\n\n"
            "| 股票 | 评级 |\n"
            "| --- | --- |\n"
            "| 600519 | 买入 |"
        )

        result = markdown_tables_to_key_value_rows(text)

        fenced = self._first_fenced_code_body(result)
        self.assertIn("| --- |", fenced)
        self.assertIn("| 示例 | 不应转换 |", fenced)
        self.assertIn("• 600519：买入", result)
        self.assertNotIn("@@DSA_FENCED_CODE_BLOCK_", result)

    def test_feishu_formatter_compacts_two_column_tables_and_keeps_quotes(self):
        text = "# 日报\n\n> 风险提示\n\n| 股票 | 信号 |\n| --- | --- |\n| 600519 | 强势 |\n\n- 关注量能"

        result = format_feishu_markdown(text)

        self.assertIn("**日报**", result)
        self.assertIn("💬 风险提示", result)
        self.assertIn("• 600519：强势", result)
        self.assertNotIn("股票：600519", result)
        self.assertIn("• 关注量能", result)

    def test_wide_tables_render_as_compact_micro_cards_for_im(self):
        indices_md = (
            "| 指数 | 最新 | 涨跌幅 | 开盘 | 最高 | 最低 | 振幅 | 成交额(亿) |\n"
            "|------|------|--------|------|------|------|------|-----------|\n"
            "| 上证指数 | 3000.62 | 🔴 +1.25% | 2988.10 | 3012.45 | 2985.00 | 0.92% | 4521.30 |\n"
            "| 深证成指 | 9500.18 | 🔴 +1.68% | 9410.00 | 9540.20 | 9395.50 | 1.54% | 5810.45 |"
        )
        snapshot_md = (
            "| 收盘价 | 昨收 | 开盘 | 最高 | 最低 | 涨跌幅 |\n"
            "|------|------|------|------|------|------|\n"
            "| 23.50 | 23.10 | 23.20 | 24.10 | 23.00 | +1.73% |"
        )

        feishu_indices = format_feishu_markdown(indices_md)
        self.assertIn("• **上证指数**", feishu_indices)
        self.assertIn("最新 3000.62 · 涨跌幅 🔴 +1.25%", feishu_indices)
        self.assertNotIn("| --- |", feishu_indices)
        self.assertNotIn("指数：上证指数 | 最新：3000.62", feishu_indices)

        feishu_snapshot = format_feishu_markdown(snapshot_md)
        self.assertIn("• 收盘价 23.50 · 昨收 23.10 · 开盘 23.20 · 最高 24.10", feishu_snapshot)
        self.assertIn("最低 23.00 · 涨跌幅 +1.73%", feishu_snapshot)

    def test_format_feishu_markdown_blocks_separates_wide_rows_and_protects_commonmark_fences(self):
        from src.formatters import format_feishu_markdown_blocks

        text = (
            "  Intro\n\n"
            "| 指数 | 最新 | 涨跌幅 | 开盘 | 最高 | 最低 | 振幅 | 成交额(亿) |\n"
            "|------|------|--------|------|------|------|------|-----------|\n"
            "| 上证指数 | 3000.62 | 🔴 +1.25% | 2988.10 | 3012.45 | 2985.00 | 0.92% | 4521.30 |\n"
            "| 深证成指 | 9500.18 | 🔴 +1.68% | 9410.00 | 9540.20 | 9395.50 | 1.54% | 5810.45 |\n"
            "  - 备注\n\n"
            "~~~python\n"
            "# keep verbatim\n"
            "- keep verbatim\n"
            "~~~\n\n"
            "  ```python\n"
            "  # indented fence\n"
            "  ```\n"
        )
        blocks = format_feishu_markdown_blocks(text)
        rejoined = "".join(f"{sep}{block}" for sep, block in blocks)
        self.assertEqual(rejoined, format_feishu_markdown(text))

        block_texts = [block for _, block in blocks]
        self.assertEqual(block_texts[0], "Intro")
        self.assertTrue(block_texts[1].startswith("• **上证指数**\n  "))
        self.assertTrue(block_texts[2].startswith("• **深证成指**\n  "))
        self.assertNotIn("备注", block_texts[2])
        self.assertEqual(block_texts[3], "  - 备注")
        self.assertEqual(block_texts[4], "~~~python\n# keep verbatim\n- keep verbatim\n~~~")
        self.assertEqual(block_texts[5], "  ```python\n  # indented fence\n  ```")

    def test_feishu_fence_scanner_handles_tilde_lengths_literal_placeholders_and_leaves_slack_unchanged(self):
        from src.formatters import format_feishu_markdown_blocks, format_slack_mrkdwn

        # 1. Slack mrkdwn only recognizes backticks; tilde fences must still escape <!here>.
        self.assertEqual(
            format_slack_mrkdwn("~~~\n<!here>\n~~~"),
            "~~~\n&lt;!here&gt;\n~~~",
        )

        # 2. A 4-tilde fence is not closed by a 3-tilde line inside it, and an unclosed
        #    4-tilde fence is not falsely closed by 3 tildes.
        nested_tilde = "~~~~markdown\n~~~\n# inside\n~~~~"
        blocks = format_feishu_markdown_blocks(nested_tilde)
        self.assertEqual(blocks, [("", nested_tilde)])
        self.assertEqual(format_feishu_markdown(nested_tilde), nested_tilde)

        unclosed_tilde = "~~~~markdown\n~~~\n# outside"
        self.assertIn("**outside**", format_feishu_markdown(unclosed_tilde))

        # 3. Literal @@DSA_FENCED_CODE_BLOCK_0@@ after a fenced block must stay untouched.
        literal_marker = "```python\nx = 1\n```\n\n@@DSA_FENCED_CODE_BLOCK_0@@"
        marker_blocks = format_feishu_markdown_blocks(literal_marker)
        self.assertEqual(
            marker_blocks,
            [("", "```python\nx = 1\n```"), ("\n\n", "@@DSA_FENCED_CODE_BLOCK_0@@")],
        )
        self.assertEqual(format_feishu_markdown(literal_marker), literal_marker)

    def test_format_feishu_markdown_tree_preserves_text_and_ignores_dividers_inside_fences(self):
        from src.formatters import format_feishu_markdown_tree

        sample = (
            "# 日报标题\n\n"
            "---\n\n"
            "## 🟢 民生银行 (600016)\n\n"
            "~~~yaml\n"
            "---\n"
            "# fence comment must not split section\n"
            "stop_loss: 26.25\n"
            "~~~\n\n"
            "| 点位 | 价格 |\n"
            "|---|---|\n"
            "| 止损位 | 26.25 |\n\n"
            "---\n\n"
            "## 🟢 日照港 (600017)\n\n"
            "• 观望"
        )
        nodes = format_feishu_markdown_tree(sample)
        # Heading sections (# -> ##) outrank horizontal dividers: Header, 600016 (incl. fenced ---), and 600017.
        self.assertEqual(len(nodes), 3)
        reconstructed = nodes[0].text + "".join(f"{n.sep}{n.text}" for n in nodes[1:])
        self.assertEqual(reconstructed, format_feishu_markdown(sample))
        self.assertIn("**🟢 民生银行 (600016)**", nodes[1].text)
        self.assertIn("• 止损位：26.25", nodes[1].text)
        self.assertNotIn("600017", nodes[1].text)
        self.assertFalse(nodes[1].text.endswith("────────"))
        self.assertIn("────────", nodes[1].sep)
        self.assertIn("────────", nodes[2].sep)

    def test_format_feishu_markdown_tree_keeps_embedded_headings_inside_divider_delimited_sections(self):
        from src.formatters import format_feishu_markdown_tree

        for embedded_news in (
            "简报\n## 公告摘要\n正文内容",
            "简报\n公告摘要\n===\n正文内容",
            "简报\n# 公告摘要\n正文内容",
        ):
            sample = (
                "# 🎯 2026-12-20 决策仪表盘\n\n"
                "---\n\n"
                "## 🟢 测试股票00 (600000)\n\n"
                "• 止损位：18.00\n\n"
                "---\n\n"
                "## 🟢 测试股票16 (600016)\n\n"
                "### 📰 重要信息\n\n"
                f"**📢 最新消息**: {embedded_news}\n\n"
                "### 🎯 作战计划\n\n"
                "| 点位 | 价格 |\n"
                "|---|---|\n"
                "| 止损位 | 26.25 |\n\n"
                "---\n\n"
                "## 🟢 测试股票17 (600017)\n\n"
                "• 止损位：20.00\n\n"
                "---\n\n"
                "*报告生成时间：2026-12-20 12:00:00*"
            )
            nodes = format_feishu_markdown_tree(sample)
            self.assertEqual(len(nodes), 4)
            reconstructed = nodes[0].text + "".join(f"{n.sep}{n.text}" for n in nodes[1:])
            self.assertEqual(reconstructed, format_feishu_markdown(sample))
            self.assertIn("**🟢 测试股票16 (600016)**", nodes[2].text)
            self.assertIn("• 止损位：26.25", nodes[2].text)
            self.assertFalse(nodes[2].text.endswith("────────"))
            self.assertEqual(len(nodes[3].children), 2)
            self.assertIn("**🟢 测试股票17 (600017)**", nodes[3].children[0].text)
            self.assertNotIn("报告生成时间", nodes[3].children[0].text)
            self.assertIn("报告生成时间", nodes[3].children[1].text)
            self.assertIn("────────", nodes[3].children[1].sep)

    def test_feishu_formatter_preserves_empty_table_cells(self):
        text = (
            "| Header1 | Header2 | Header3 |\n"
            "|---------|---------|---------|\n"
            "| Value1  |         | Value3  |"
        )
        colon = "\uff1a"

        result = format_feishu_markdown(text)

        self.assertIn(f"Header1{colon}Value1 | Header2{colon} | Header3{colon}Value3", result)
        self.assertNotIn(f"Header2{colon}Value3", result)

    def test_feishu_and_kv_formatters_preserve_escaped_pipes_without_column_shift(self):
        text = (
            "| 行动窗口 | 当前动作 | 下次检查 |\n"
            "| --- | --- | --- |\n"
            "| 盘中 仅在放量 \\| 跌破撤单 | 保持观望 | 14:30 |"
        )

        feishu = format_feishu_markdown(text)
        self.assertIn("• 行动窗口：盘中 仅在放量 | 跌破撤单 | 当前动作：保持观望 | 下次检查：14:30", feishu)
        self.assertNotIn("列4", feishu)

        kv = markdown_tables_to_key_value_rows(text)
        self.assertIn("• 行动窗口：盘中 仅在放量 | 跌破撤单 | 当前动作：保持观望 | 下次检查：14:30", kv)
        self.assertNotIn("列4", kv)

    def test_telegram_formatter_uses_supported_markdown(self):
        text = "## 日报\n\n| 股票 | 信号 |\n| --- | --- |\n| 600519 | 强势 |\n\n[详情](https://example.com/report)"

        result = format_telegram_markdown(text)

        self.assertIn("*日报*", result)
        self.assertIn("- 600519：强势", result)
        self.assertIn("[详情](https://example.com/report)", result)

    def test_telegram_formatter_escapes_non_link_metacharacters(self):
        text = (
            "## [P4] 日报\n\n"
            "| 股票 | 信号 |\n"
            "| --- | --- |\n"
            "| 600519 | [P4] 强势 (观察) |\n\n"
            "详见 [详情](https://example.com/report)"
        )

        result = format_telegram_markdown(text)

        self.assertIn("*\\[P4\\] 日报*", result)
        self.assertIn("- 600519：\\[P4\\] 强势 \\(观察\\)", result)
        self.assertIn("[详情](https://example.com/report)", result)

    def test_telegram_formatter_preserves_text_that_looks_like_a_link_placeholder(self):
        text = "@@DSA_TELEGRAM_LINK_0@@ [Source](https://example.org/news)"
        self.assertEqual(format_telegram_markdown(text), text)

    def test_slack_formatter_uses_mrkdwn_links_and_tables(self):
        text = "## 日报\n\n| 股票 | 信号 |\n| --- | --- |\n| 600519 | 强势 |\n\n[详情](https://example.com/report)"

        result = format_slack_mrkdwn(text)

        self.assertIn("*日报*", result)
        self.assertIn("• 600519：强势", result)
        self.assertIn("<https://example.com/report|详情>", result)

    def test_wechat_formatter_keeps_markdown_but_converts_tables(self):
        text = "## 日报\n\n| 股票 | 信号 |\n| --- | --- |\n| 600519 | 强势 |"

        result = format_wechat_markdown(text)

        self.assertIn("## 日报", result)
        self.assertIn("• 600519：强势", result)
        self.assertNotIn("| --- |", result)

    def test_platform_formatters_do_not_rewrite_fenced_code_blocks(self):
        text = (
            "## 日报\n\n"
            "```markdown\n"
            "| 股票 | 信号 |\n"
            "| --- | --- |\n"
            "| 示例 | 不应转换 |\n"
            "# not heading\n"
            "[详情](https://example.com/raw)\n"
            "```\n\n"
            "| 股票 | 信号 |\n"
            "| --- | --- |\n"
            "| 600519 | 强势 |"
        )

        for formatter in (
            format_feishu_markdown,
            format_telegram_markdown,
            format_wechat_markdown,
            format_slack_mrkdwn,
        ):
            with self.subTest(formatter=formatter.__name__):
                result = formatter(text)
                fenced = self._first_fenced_code_body(result)
                self.assertIn("| --- |", fenced)
                self.assertIn("| 示例 | 不应转换 |", fenced)
                self.assertIn("# not heading", fenced)
                self.assertIn("[详情](https://example.com/raw)", fenced)
                self.assertIn("600519：强势", result)
                self.assertNotIn("@@DSA_FENCED_CODE_BLOCK_", result)


class TestMarkdownToHtmlDocument(unittest.TestCase):
    """Tests for mobile-safe Email/HTML rendering in markdown_to_html_document."""

    def test_includes_viewport_card_shell_and_no_flex_or_grid(self):
        html_doc = markdown_to_html_document("# 🎯 2026-12-05 日报\n\n> 概览：3 只股票\n\n### 📌 核心结论\n\n正文内容")

        self.assertIn('<meta name="viewport" content="width=device-width, initial-scale=1.0">', html_doc)
        self.assertIn('class="dsa-report-card"', html_doc)
        self.assertIn("border-left:3px solid #2563eb", html_doc)
        self.assertNotIn("display:flex", html_doc.replace(" ", "").lower())
        self.assertNotIn("display:grid", html_doc.replace(" ", "").lower())

    def test_dark_mode_and_stripped_styles_keep_fallback_text_readable(self):
        doc = markdown_to_html_document("# 标题\n\n> **重点**\n\n|名称|价格|\n|---|---|\n|样本|12.34|")
        self.assertIn('<meta name="color-scheme" content="light dark">', doc)
        self.assertIn('<meta name="supported-color-schemes" content="light dark">', doc)
        self.assertIn("@media (prefers-color-scheme: dark)", doc)
        self.assertIn(".dsa-report-card,.dsa-table-wrap{background:#1e293b;color:#f1f5f9", doc)
        self.assertIn("[data-ogsc] .dsa-table th", doc)
        self.assertIn("[data-ogsb] blockquote", doc)
        body = doc.split("</head>", 1)[1]
        self.assertIn("<blockquote", body)
        self.assertIn("12.34", body)
        self.assertNotRegex(body, r'style="[^"]*(?:background|color):')

    def test_wide_financial_table_prevents_vertical_number_wrapping(self):
        md = (
            "## 大盘指数\n\n"
            "| 指数 | 最新 | 涨跌幅 | 开盘 | 最高 | 最低 | 振幅 | 成交额(亿) |\n"
            "|------|------|--------|------|------|------|------|-----------|\n"
            "| 上证指数 | 3000.62 | 🔴 +1.25% | 2988.10 | 3012.45 | 2985.00 | 0.92% | 12,345.67亿 |\n"
            "| 流动性变化 | 12,345.67亿 | +1,428.35亿 (+13.08%) | 2988.10 | 3012.45 | 2985.00 | 0.92% | 4521.30 |"
        )
        html_doc = markdown_to_html_document(md)

        self.assertIn('class="dsa-table-wrap"', html_doc)
        self.assertIn("overflow-x:auto", html_doc)
        self.assertIn('class="dsa-table dsa-table-wide"', html_doc)
        self.assertIn("width:max-content;min-width:100%", html_doc)
        self.assertIn('style="white-space:nowrap;word-break:keep-all;text-align:right">3000.62</td>', html_doc)
        self.assertIn('style="white-space:nowrap;word-break:keep-all;text-align:right">12,345.67亿</td>', html_doc)
        self.assertIn('style="white-space:nowrap;word-break:keep-all;text-align:right">+1,428.35亿 (+13.08%)</td>', html_doc)
        self.assertIn("font-variant-numeric:tabular-nums", html_doc)

    def test_narrow_table_keeps_label_nowrap_and_allows_prose_wrapping(self):
        md = (
            "| 操作点位 | 价格与依据 |\n"
            "|---------|------|\n"
            "| 理想买入点 | 23.30元（回踩MA5获得有效支撑，可分批低吸关注量能配合） |"
        )
        html_doc = markdown_to_html_document(md)

        self.assertIn('class="dsa-table dsa-table-narrow"', html_doc)
        self.assertIn('style="white-space:nowrap;word-break:keep-all">理想买入点</td>', html_doc)
        self.assertIn('style="white-space:normal;overflow-wrap:break-word;min-width:140px">23.30元（回踩MA5获得有效支撑，可分批低吸关注量能配合）</td>', html_doc)

    def test_unclosed_table_and_nested_table_never_swallow_content(self):
        unclosed_md = "前文\n\n<table><tr><td>单元格</td></tr>\n\n尾部正文不能丢失"
        html_unclosed = markdown_to_html_document(unclosed_md)
        self.assertIn("单元格", html_unclosed)
        self.assertIn("尾部正文不能丢失", html_unclosed)

        nested_md = "<table><tr><td>外层</td><td><table><tr><td>内层</td></tr></table></td></tr></table>"
        html_nested = markdown_to_html_document(nested_md)
        self.assertIn("外层", html_nested)
        self.assertIn("内层", html_nested)

    def test_wide_table_cellpadding_word_alignment_and_long_cell_max_width(self):
        long_note = "这是一段超过二十八个字符的宽表说明文字用于验证最大宽度约束是否生效"
        md = (
            "| Symbol | Action | Risk | Price | Note |\n"
            "|--------|--------|------|-------|------|\n"
            f"| AAPL | Buy | high | 230.50 | {long_note} |\n"
            "| MSFT | Hold | low | 412.10 | Short |"
        )
        html_doc = markdown_to_html_document(md)

        self.assertIn('cellpadding="6" cellspacing="0"', html_doc)
        # English words "Buy" / "high" must NOT be right-aligned as numbers.
        self.assertIn('style="white-space:nowrap;word-break:keep-all">Buy</td>', html_doc)
        self.assertIn('style="white-space:nowrap;word-break:keep-all">high</td>', html_doc)
        # Numeric column IS right-aligned.
        self.assertIn('style="white-space:nowrap;word-break:keep-all;text-align:right">230.50</td>', html_doc)
        # Wide table long prose cell has max-width:260px cap.
        self.assertIn(f'style="white-space:normal;overflow-wrap:break-word;min-width:140px;max-width:260px">{long_note}</td>', html_doc)

    def test_pipe_line_without_table_separator_is_preserved_verbatim(self):
        text = "| 独立竖线说明 |\n\n正文"
        for formatter in (
            markdown_tables_to_key_value_rows,
            format_feishu_markdown,
            format_wechat_markdown,
            format_slack_mrkdwn,
        ):
            with self.subTest(formatter=formatter.__name__):
                result = formatter(text)
                self.assertIn("| 独立竖线说明 |", result)
                self.assertIn("正文", result)
