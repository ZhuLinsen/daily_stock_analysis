# -*- coding: utf-8 -*-
"""Readability contract for the shared report Markdown source.

The dashboard Markdown is produced by three entry points that must stay in sync:
``NotificationService.generate_dashboard_report``,
``HistoryService._generate_single_stock_markdown`` and
``templates/report_markdown.j2`` (via ``report_renderer.render``).

These tests pin the fixes for the report readability issues:
- action-level prices were labelled "当前价" (current price);
- "建议仓位：" was echoed after the "仓位建议" label;
- checklist items carried "检查项N：" numbering with PASS/WARN/FAIL interleaved;
- attribution weights took four bullet lines.
"""

import sys
import unittest
from unittest.mock import MagicMock

try:
    import litellm  # noqa: F401
except ModuleNotFoundError:
    sys.modules["litellm"] = MagicMock()

from src.analyzer import AnalysisResult
from src.notification import NotificationService
from src.report_language import get_report_labels
from src.services.history_service import HistoryService
from src.services.report_renderer import (
    build_checklist_markdown_lines,
    classify_checklist_item,
    clean_position_value,
    clean_sniper_value,
    flagged_checklist_items,
    format_attribution_weights_line,
    group_checklist_items,
    render,
)

SCREENSHOT_CHECKLIST = [
    "⚠️ 检查项1：未满足标准多头排列，仅为弱势多头形态",
    "✅ 检查项2：乖离率绝对值<5%处于安全区间",
    "⚠️ 检查项3：量能异常放大超百倍，需降权解读",
    "✅ 检查项4：近3日无重大利空事件",
    "❌ 检查项5：筹码分布数据缺失无法判断健康度",
    "⚠️ 检查项6：PE估值明显偏高",
]


def _screenshot_dashboard() -> dict:
    return {
        "core_conclusion": {"one_sentence": "弱势多头，等待回踩确认"},
        "intelligence": {"risk_alerts": []},
        "data_perspective": {
            "price_position": {"current_price": 23.85, "ma5": 23.30, "ma10": 21.55, "ma20": 21.50},
        },
        "battle_plan": {
            "sniper_points": {
                "ideal_buy": "理想买入点：23.30元（回踩MA5获得有效支撑）",
                "secondary_buy": "21.55元（回踩MA10获得有效支撑）",
                "stop_loss": "21.50元（跌破MA20关键支撑）",
                "take_profit": "25.13元（布林带上轨压力位）",
            },
            "position_strategy": {
                "suggested_position": "建议仓位：2成以内",
                "entry_plan": "待量能回归正常、价格确认支撑后，分批建仓，首次介入仓位不超过1成",
                "risk_control": "严格设置止损，跌破MA20无条件离场，总持仓不超过3成，不追高",
            },
            "action_checklist": list(SCREENSHOT_CHECKLIST),
        },
        "signal_attribution": {
            "technical_indicators": 50,
            "news_sentiment": 30,
            "fundamentals": 15,
            "market_conditions": 5,
            "strongest_bullish_signal": "转让光芯片股权大幅增厚投资收益",
            "strongest_bearish_signal": "未形成标准多头排列+估值显著偏高",
        },
    }


def _make_result(report_language: str = "zh") -> AnalysisResult:
    return AnalysisResult(
        code="600487",
        name="亨通光电",
        trend_prediction="看多",
        sentiment_score=58,
        operation_advice="观望",
        analysis_summary="弱势多头",
        decision_type="hold",
        dashboard=_screenshot_dashboard(),
        report_language=report_language,
    )


class _MockRecord:
    created_at = None


def _all_entry_outputs(report_language: str = "zh") -> dict:
    result = _make_result(report_language)
    notification = NotificationService()
    return {
        "notification": notification.generate_dashboard_report([result]),
        "history": HistoryService.__new__(HistoryService)._generate_single_stock_markdown(result, _MockRecord()),
        "template": render(
            "markdown", [result], summary_only=False, extra_context={"report_language": report_language}
        ),
    }


class TestSharedReportHelpers(unittest.TestCase):
    def test_classify_strips_numbering_and_detects_missing_data(self) -> None:
        self.assertEqual(
            classify_checklist_item("⚠️ 检查项1：未满足标准多头排列"),
            ("warn", "未满足标准多头排列"),
        )
        self.assertEqual(
            classify_checklist_item("❌ 检查项5：筹码分布数据缺失无法判断健康度"),
            ("missing", "筹码分布数据缺失无法判断健康度"),
        )
        self.assertEqual(classify_checklist_item("✅ Check 2: Bias within 5%"), ("pass", "Bias within 5%"))
        # Unmarked items are never silently promoted to "passed".
        self.assertEqual(classify_checklist_item("量能配合"), ("other", "量能配合"))

    def test_classify_handles_numbering_before_icon(self) -> None:
        self.assertEqual(classify_checklist_item("检查项1：❌ 跌破止损位"), ("fail", "跌破止损位"))
        self.assertEqual(flagged_checklist_items(["检查项1：❌ 跌破止损位"]), ["❌ 跌破止损位"])

    def test_negated_missing_wording_keeps_risk_status(self) -> None:
        self.assertEqual(classify_checklist_item("⚠️ 无数据缺失，但估值过高"), ("warn", "无数据缺失，但估值过高"))
        self.assertEqual(
            classify_checklist_item("⚠️ No missing data, PE too high"),
            ("warn", "No missing data, PE too high"),
        )
        self.assertEqual(classify_checklist_item("⚠️ 데이터 누락 없음, 밸류 부담"), ("warn", "데이터 누락 없음, 밸류 부담"))
        self.assertEqual(classify_checklist_item("⚠️ 暂无数据，无法评估筹码"), ("missing", "暂无数据，无法评估筹码"))

    def test_group_orders_risk_first_and_keeps_inner_order(self) -> None:
        statuses = [status for status, _ in group_checklist_items(SCREENSHOT_CHECKLIST)]
        self.assertEqual(statuses, ["warn", "warn", "warn", "missing", "pass", "pass"])
        texts = [text for _, text in group_checklist_items(SCREENSHOT_CHECKLIST)]
        self.assertEqual(texts[0], "未满足标准多头排列，仅为弱势多头形态")
        self.assertEqual(texts[2], "PE估值明显偏高")

    def test_checklist_block_has_summary_and_single_icon_per_item(self) -> None:
        lines = build_checklist_markdown_lines(SCREENSHOT_CHECKLIST, get_report_labels("zh"))
        self.assertEqual(lines[0], "**📋 检查清单** · 警示 3 · 缺失 1 · 通过 2")
        self.assertIn("- ❓ 筹码分布数据缺失无法判断健康度", lines)
        self.assertIn("- ✅ 近3日无重大利空事件", lines)
        self.assertFalse(any("检查项" in line for line in lines))
        self.assertEqual(build_checklist_markdown_lines([], get_report_labels("zh")), [])

    def test_flagged_items_exclude_passed(self) -> None:
        flagged = flagged_checklist_items(SCREENSHOT_CHECKLIST)
        self.assertEqual(len(flagged), 4)
        self.assertTrue(all(not item.startswith("✅") for item in flagged))
        self.assertEqual(flagged[-1], "❓ 筹码分布数据缺失无法判断健康度")

    def test_position_and_sniper_cleaning(self) -> None:
        self.assertEqual(clean_position_value("建议仓位：2成以内"), "2成以内")
        self.assertEqual(clean_position_value("Position Size: 20%"), "20%")
        self.assertEqual(clean_position_value("轻仓试探"), "轻仓试探")
        self.assertEqual(clean_position_value(None), "N/A")
        self.assertEqual(clean_sniper_value("理想买入点：23.30元"), "23.30元")
        self.assertEqual(clean_sniper_value("止损位：—"), "N/A")
        ko_labels = get_report_labels("ko")
        self.assertEqual(clean_sniper_value(f"{ko_labels['stop_loss_label']}: 21,500원"), "21,500원")
        self.assertEqual(clean_sniper_value("—"), "N/A")
        self.assertEqual(clean_sniper_value(""), "N/A")
        self.assertEqual(clean_sniper_value(21.5), "21.5")

    def test_attribution_weights_single_line(self) -> None:
        line = format_attribution_weights_line(
            [("technical_indicators", 50), ("news_sentiment", 30), ("fundamentals", 15), ("market_conditions", 5)],
            get_report_labels("zh"),
        )
        self.assertEqual(line, "技术指标 50% · 新闻舆情 30% · 基本面 15% · 市场环境 5%")
        self.assertEqual(format_attribution_weights_line([], get_report_labels("zh")), "")

    def test_new_labels_exist_for_all_languages(self) -> None:
        for lang in ("zh", "en", "ko"):
            labels = get_report_labels(lang)
            for key in (
                "level_label",
                "level_price_label",
                "metric_value_label",
                "checklist_warn_label",
                "checklist_missing_label",
                "checklist_pass_label",
            ):
                self.assertTrue(labels.get(key), f"{lang} missing {key}")


class TestReportMarkdownEntriesStayConsistent(unittest.TestCase):
    def test_action_levels_no_longer_labelled_current_price(self) -> None:
        for name, output in _all_entry_outputs().items():
            with self.subTest(entry=name):
                self.assertIsNotNone(output)
                self.assertNotIn("| 操作点位 | 当前价 |", output)
                self.assertIn("| 点位 | 价格与依据 |", output)
                self.assertIn("| 理想买入点 | 23.30元（回踩MA5获得有效支撑） |", output)
                self.assertIn("| 止损位 | 21.50元（跌破MA20关键支撑） |", output)
                self.assertNotIn("| 价格指标 | 当前价 |", output)
                self.assertIn("| 价格指标 | 数值 |", output)

    def test_position_checklist_and_attribution_are_compact(self) -> None:
        for name, output in _all_entry_outputs().items():
            with self.subTest(entry=name):
                self.assertIn("**💰 仓位建议**: 2成以内", output)
                self.assertNotIn("建议仓位：", output)
                self.assertNotIn("检查项", output)
                self.assertIn("**📋 检查清单** · 警示 3 · 缺失 1 · 通过 2", output)
                warn_pos = output.index("- ⚠️ PE估值明显偏高")
                missing_pos = output.index("- ❓ 筹码分布数据缺失无法判断健康度")
                pass_pos = output.index("- ✅ 乖离率绝对值<5%处于安全区间")
                self.assertLess(warn_pos, missing_pos)
                self.assertLess(missing_pos, pass_pos)
                self.assertIn(
                    "**归因权重**: 技术指标 50% · 新闻舆情 30% · 基本面 15% · 市场环境 5%",
                    output,
                )
                self.assertNotIn("- 📈 技术指标", output)
                self.assertNotIn("### 🎯 信号归因分析", output)
                self.assertIn("信号归因分析", output)

    def test_english_labels_follow_same_structure(self) -> None:
        for name, output in _all_entry_outputs("en").items():
            with self.subTest(entry=name):
                self.assertIn("| Level | Price & Basis |", output)
                self.assertIn("| Price Metrics | Value |", output)
                self.assertIn("Warning 3 · Missing 1 · Passed 2", output)


if __name__ == "__main__":
    unittest.main()
