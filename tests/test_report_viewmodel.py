# -*- coding: utf-8 -*-
"""Tests for the runtime report ViewModel (src/services/report_viewmodel.py)."""

import sys
import unittest
from unittest.mock import MagicMock

try:
    import litellm  # noqa: F401
except ModuleNotFoundError:
    sys.modules["litellm"] = MagicMock()

from src.analyzer import AnalysisResult
from src.market_analyzer import MarketIndex, MarketOverview
from src.services.report_viewmodel import (
    MetricVM,
    build_dashboard_viewmodel,
    build_market_review_viewmodel,
    build_stock_viewmodel,
    split_level_note,
)


def _screenshot_dashboard() -> dict:
    return {
        "core_conclusion": {
            "one_sentence": "弱势多头，等待回踩确认",
            "position_advice": {"no_position": "等待回踩MA5企稳再介入", "has_position": "持有，跌破MA20离场"},
        },
        "intelligence": {
            "risk_alerts": ["量能异常放大", "估值偏高"],
            "positive_catalysts": ["转让光芯片股权增厚收益"],
            "latest_news": "公司公告转让子公司股权",
        },
        "data_perspective": {
            "trend_status": {"ma_alignment": "弱势多头", "is_bullish": False},
            "price_position": {"current_price": 23.85, "ma5": 23.30, "ma10": 21.55, "ma20": 21.50, "bias_ma5": 2.36},
            "volume_analysis": {"volume_ratio": 3.2, "turnover_rate": 8.5},
            "chip_structure": {"chip_health": "unavailable", "status": "unavailable"},
        },
        "battle_plan": {
            "sniper_points": {
                "ideal_buy": "理想买入点：23.30元（回踩MA5获得有效支撑）",
                "secondary_buy": "21.55元（回踩MA10获得有效支撑）",
                "stop_loss": "21.50元（跌破MA20关键支撑）",
                "take_profit": "—",
            },
            "position_strategy": {
                "suggested_position": "建议仓位：2成以内",
                "entry_plan": "分批建仓，首次不超过1成",
                "risk_control": "跌破MA20无条件离场",
            },
            "action_checklist": [
                "⚠️ 检查项1：未满足标准多头排列",
                "✅ 检查项2：乖离率安全",
                "❌ 检查项5：筹码分布数据缺失无法判断健康度",
            ],
        },
        "signal_attribution": {
            "technical_indicators": 50,
            "news_sentiment": 30,
            "fundamentals": 15,
            "market_conditions": 5,
            "strongest_bullish_signal": "股权转让增厚收益",
            "strongest_bearish_signal": "估值偏高",
        },
    }


def _result(code="600487", name="亨通光电", score=58, decision="hold", advice="观望", dashboard=None, lang="zh"):
    return AnalysisResult(
        code=code,
        name=name,
        trend_prediction="看多",
        sentiment_score=score,
        operation_advice=advice,
        analysis_summary="弱势多头",
        decision_type=decision,
        dashboard=_screenshot_dashboard() if dashboard is None else dashboard,
        report_language=lang,
        model_used="gemini/gemini-test",
    )


class TestStockViewModel(unittest.TestCase):
    def test_split_level_note(self) -> None:
        self.assertEqual(split_level_note("23.30元（回踩MA5获得有效支撑）"), ("23.30元", "回踩MA5获得有效支撑"))
        self.assertEqual(split_level_note("21.50"), ("21.50", ""))

    def test_split_level_note_preserves_conditions_after_parentheses(self) -> None:
        for price, note in (
            ("18.20-18.60", "（均线附近），等待缩量（量比<0.8）并企稳"),
            ("19.50以上", "(reclaim MA10) and hold"),
            ("第一目标20.10", "（前高）；第二目标21.20（压力区）"),
        ):
            self.assertEqual(split_level_note(price + note), (price, note))
        self.assertEqual(split_level_note("18.50（支撑（MA20）附近）"), ("18.50", "支撑（MA20）附近"))
        for raw in (
            "18.50（未闭合", "等待（确认）后再看", "（暂无）",
            "MA20（动态支撑）跌破后以18.50元止损", "跌破 EMA120（确认）后看15元",
            "20日均线（动态支撑）跌破后以18.50元止损",
        ):
            self.assertEqual(split_level_note(raw), (raw, ""))

    def test_core_fields_are_display_ready(self) -> None:
        vm = build_stock_viewmodel(_result())
        self.assertEqual(vm.code, "600487")
        self.assertEqual(vm.position_size, "2成以内")
        self.assertEqual([lvl.key for lvl in vm.sniper_levels], ["ideal_buy", "secondary_buy", "stop_loss"])
        ideal = vm.sniper_levels[0]
        self.assertEqual((ideal.label, ideal.price, ideal.note, ideal.tone), ("理想买入点", "23.30元", "回踩MA5获得有效支撑", "buy"))
        self.assertEqual(vm.sniper_levels[2].tone, "stop")
        self.assertEqual(vm.risk_alerts, ("量能异常放大", "估值偏高"))
        self.assertTrue(vm.has_urgent_risk)  # risk alerts + score < 60
        self.assertEqual(vm.tone, "alert")
        self.assertEqual(vm.model_used, "gemini/gemini-test")

    def test_checklist_and_attribution_reuse_shared_semantics(self) -> None:
        vm = build_stock_viewmodel(_result())
        self.assertIsNotNone(vm.checklist)
        self.assertEqual([i.status for i in vm.checklist.items], ["warn", "missing", "pass"])
        self.assertEqual(vm.checklist.summary, "警示 1 · 缺失 1 · 通过 1")
        self.assertFalse(any("检查项" in i.text for i in vm.checklist.items))
        self.assertEqual(vm.attribution.line, "技术指标 50% · 新闻舆情 30% · 基本面 15% · 市场环境 5%")
        self.assertEqual([w.pct for w in vm.attribution.weights], [50, 30, 15, 5])
        self.assertEqual(vm.attribution.bear_signal, "估值偏高")

    def test_snapshot_and_technicals(self) -> None:
        vm = build_stock_viewmodel(_result())
        labels = [m.label for m in vm.snapshot_items]
        self.assertIn("量比", labels)
        self.assertEqual(vm.current_price, "23.85")
        tech = {m.label: m.value for m in vm.technicals}
        self.assertEqual(tech["MA5"], "23.30")
        self.assertIn("+2.36%", tech["乖离率(MA5)"] if "乖离率(MA5)" in tech else next(v for k, v in tech.items() if "乖离" in k))

    def test_fundamentals_hook_and_model_toggle(self) -> None:
        def fundamentals(_result, _labels):
            return [MetricVM("ROE", "12.5%")], [MetricVM("TTM 股息率", "1.2%")], ["通信设备", "光通信"]

        vm = build_stock_viewmodel(_result(), fundamentals_fn=fundamentals, show_llm_model=False)
        self.assertEqual(vm.financials[0].value, "12.5%")
        self.assertEqual(vm.sectors, ("通信设备", "光通信"))
        self.assertEqual(vm.model_used, "")

    def test_english_labels(self) -> None:
        vm = build_stock_viewmodel(_result(lang="en"))
        self.assertEqual(vm.sniper_levels[0].label, "Ideal Entry")
        self.assertIn("Warning 1", vm.checklist.summary)

    def test_empty_dashboard_degrades_gracefully(self) -> None:
        vm = build_stock_viewmodel(_result(dashboard={}))
        self.assertEqual(vm.sniper_levels, ())
        self.assertIsNone(vm.checklist)
        self.assertIsNone(vm.attribution)
        self.assertEqual(vm.one_sentence, "弱势多头")


class TestDashboardViewModel(unittest.TestCase):
    def test_alert_first_order_and_counts(self) -> None:
        buy = _result(code="000001", name="平安银行", score=82, decision="buy", advice="买入",
                      dashboard={"core_conclusion": {"one_sentence": "突破"}})
        sell = _result(code="000002", name="万科A", score=30, decision="sell", advice="卖出",
                       dashboard={"core_conclusion": {"one_sentence": "破位"}})
        hold = _result()
        vm = build_dashboard_viewmodel([buy, hold, sell], report_date="2026-12-05", markdown_fallback="# md")
        self.assertEqual([s.code for s in vm.stocks], ["000002", "600487", "000001"])
        self.assertEqual((vm.total, vm.buy_count, vm.sell_count, vm.hold_count), (3, 1, 1, 1))
        self.assertFalse(vm.single_stock)
        self.assertEqual(vm.markdown_fallback, "# md")
        self.assertEqual(vm.labels["level_label"], "点位")
        self.assertIn("2026-12-05", vm.title)

    def test_single_stock_flag(self) -> None:
        vm = build_dashboard_viewmodel([_result()])
        self.assertTrue(vm.single_stock)
        self.assertEqual(vm.models_used, ("gemini/gemini-test",))


class TestMarketReviewViewModel(unittest.TestCase):
    def _overview(self, with_concepts: bool = True) -> MarketOverview:
        overview = MarketOverview(
            date="2026-12-05",
            indices=[
                MarketIndex(code="000001", name="上证指数", current=3000.62, change_pct=1.25, amplitude=1.8, amount=4.5e11),
                MarketIndex(code="399001", name="深证成指", current=9876.5, change_pct=-0.42),
            ],
            up_count=3642,
            down_count=1428,
            flat_count=120,
            limit_up_count=88,
            limit_down_count=3,
            total_amount=12345.67,
            top_sectors=[{"name": "通信设备", "change_pct": 3.1}],
            bottom_sectors=[{"name": "煤炭", "change_pct": -1.2}],
        )
        if with_concepts:
            overview.top_concepts = [{"name": "光模块(CPO)", "change_pct": 5.6}]
            overview.bottom_concepts = [{"name": "猪肉", "change_pct": -2.3}]
        return overview

    def test_indices_breadth_and_theme_boards(self) -> None:
        vm = build_market_review_viewmodel(self._overview(), report_markdown="## 复盘", report_language="zh")
        self.assertEqual(vm.indices[0].close, "3,000.62")
        self.assertEqual((vm.indices[0].change_pct, vm.indices[0].tone), ("+1.25%", "up"))
        self.assertEqual(vm.indices[1].tone, "down")
        breadth = {m.label: m.value for m in vm.breadth}
        self.assertEqual(breadth["上涨"], "3642")
        self.assertEqual(breadth["成交额"], "12,346亿")
        self.assertEqual(vm.board_kind_label, "题材")
        self.assertEqual(vm.leading_boards[0].name, "光模块(CPO)")
        self.assertEqual(vm.summary_markdown, "## 复盘")

    def test_falls_back_to_sector_boards(self) -> None:
        vm = build_market_review_viewmodel(self._overview(with_concepts=False), report_language="zh")
        self.assertEqual(vm.board_kind_label, "行业板块")
        self.assertEqual(vm.lagging_boards[0].name, "煤炭")

    def test_index_amount_handles_yuan_yi_and_zero(self) -> None:
        overview = MarketOverview(
            date="2026-12-05",
            indices=[
                MarketIndex(code="000001", name="上证指数", current=3000.62, change_pct=1.25, amount=4.5e11),
                MarketIndex(code="399001", name="深证成指", current=9876.50, change_pct=-0.42, amount=5234.5),
                MarketIndex(code="399006", name="创业板指", current=2100.00, change_pct=0.50, amount=0.0),
            ],
        )
        vm = build_market_review_viewmodel(overview, report_language="zh")
        amounts = {idx.name: {m.label: m.value for m in idx.extras}.get("成交额") for idx in vm.indices}
        self.assertEqual(amounts["上证指数"], "4,500亿")
        self.assertEqual(amounts["深证成指"], "5,234亿")
        self.assertIsNone(amounts["创业板指"])

    def test_english_amount_unit_and_non_iterable_indices_guard(self) -> None:
        overview = MarketOverview(
            date="2026-12-05",
            indices=[MarketIndex(code="000001", name="SSE", current=3000.62, change_pct=0.0, amount=10e8)],
            total_amount=12345.0,
        )
        vm_en = build_market_review_viewmodel(overview, report_language="en")
        idx_turnover = {m.label: m.value for m in vm_en.indices[0].extras}["Turnover"]
        self.assertEqual(idx_turnover, "10.00 100M CNY")
        self.assertNotIn("B CNY", idx_turnover)

        bad_overview = MarketOverview(date="2026-12-05")
        bad_overview.indices = 1  # type: ignore[assignment]
        vm_bad = build_market_review_viewmodel(bad_overview, report_language="zh")
        self.assertEqual(vm_bad.indices, ())

    def test_snapshot_preserves_flat_zero_change_pct(self) -> None:
        res = _result()
        res.market_snapshot = {"price": 23.85, "change_pct": 0.0, "pct_chg": 3.5}
        vm = build_stock_viewmodel(res)
        self.assertEqual(vm.change_pct, "0.00%")
        self.assertEqual(vm.change_tone, "flat")


class TestNotificationViewModelWiring(unittest.TestCase):
    def test_build_report_viewmodel_projects_fundamentals_and_boards(self) -> None:
        from src.notification import NotificationService

        result = _result()
        result.fundamental_context = {
            "earnings": {
                "data": {
                    "financial_report": {"report_date": "2026-09-30", "revenue": 4.2e10, "roe": 12.5},
                    "dividend": {"ttm_cash_dividend_per_share": 0.45, "ttm_dividend_yield_pct": 1.8},
                }
            },
            "belong_boards": [{"name": "光通信"}, {"name": "通信设备"}],
        }
        service = NotificationService()
        vm = service.build_report_viewmodel([result], markdown_fallback="# md")
        self.assertEqual(len(vm.stocks), 1)
        stock = vm.stocks[0]
        self.assertEqual(stock.sectors, ("光通信", "通信设备"))
        self.assertTrue(any(m.label == "ROE" and m.value == "12.50%" for m in stock.financials))
        self.assertTrue(any("1.80%" in m.value for m in stock.dividend))

    def test_send_to_static_channel_forwards_viewmodel_only_when_supported(self) -> None:
        from src.notification import NotificationChannel, NotificationService

        service = NotificationService()
        vm = service.build_report_viewmodel([_result()])
        seen = {}

        def fake_feishu(content, *, viewmodel=None):
            seen["feishu"] = (content, viewmodel)
            return True

        def fake_telegram_legacy(content):
            seen["telegram"] = content
            return True

        def fake_email(content, receivers=None, *, viewmodel=None):
            seen["email"] = (content, receivers, viewmodel)
            return True

        def fake_wechat(content, *, viewmodel=None):
            seen["wechat"] = (content, viewmodel)
            return True

        service.send_to_feishu = fake_feishu
        service.send_to_telegram = fake_telegram_legacy
        service.send_to_email = fake_email
        service.send_to_wechat = fake_wechat

        self.assertTrue(
            service._send_to_static_channel(
                NotificationChannel.WECHAT, "hello", image_bytes=None,
                email_stock_codes=None, email_send_to_all=False, viewmodel=vm,
            )
        )
        self.assertIs(seen["wechat"][1], vm)
        self.assertTrue(
            service._send_to_static_channel(
                NotificationChannel.FEISHU, "hello", image_bytes=None,
                email_stock_codes=None, email_send_to_all=False, viewmodel=vm,
            )
        )
        self.assertIs(seen["feishu"][1], vm)
        self.assertTrue(
            service._send_to_static_channel(
                NotificationChannel.TELEGRAM, "hello", image_bytes=None,
                email_stock_codes=None, email_send_to_all=False, viewmodel=vm,
            )
        )
        self.assertEqual(seen["telegram"], "hello")
        self.assertTrue(
            service._send_to_static_channel(
                NotificationChannel.EMAIL, "hello", image_bytes=None,
                email_stock_codes=None, email_send_to_all=False, viewmodel=vm,
            )
        )
        self.assertIs(seen["email"][2], vm)

    def test_legacy_subclass_overrides_without_viewmodel_do_not_raise(self) -> None:
        from src.notification import NotificationChannel, NotificationDispatchResult, NotificationService

        calls = []

        class LegacySendWithResultsSubclass(NotificationService):
            def send_with_results(
                self,
                content,
                email_stock_codes=None,
                email_send_to_all=False,
                route_type=None,
                severity=None,
                dedup_key=None,
                cooldown_key=None,
                structured_payload=None,
            ):
                calls.append(("send_with_results", content))
                return NotificationDispatchResult(dispatched=True, success=True, status="sent")

        legacy = LegacySendWithResultsSubclass()
        vm = legacy.build_report_viewmodel([_result()])
        self.assertTrue(legacy.send("plain"))
        self.assertTrue(legacy.send("with_vm", viewmodel=vm))
        self.assertEqual(calls, [("send_with_results", "plain"), ("send_with_results", "with_vm")])

        static_calls = []

        class LegacyStaticChannelSubclass(NotificationService):
            def _send_to_static_channel(
                self,
                channel,
                content,
                *,
                image_bytes,
                email_stock_codes,
                email_send_to_all,
                route_type=None,
            ):
                static_calls.append((channel, content))
                return True

        legacy_static = LegacyStaticChannelSubclass()
        legacy_static._available_channels = [NotificationChannel.EMAIL]
        legacy_static._markdown_to_image_channels = set()
        self.assertTrue(legacy_static.send("plain_static"))
        self.assertTrue(legacy_static.send("vm_static", viewmodel=vm))
        self.assertEqual(
            static_calls,
            [(NotificationChannel.EMAIL, "plain_static"), (NotificationChannel.EMAIL, "vm_static")],
        )

    def test_public_send_forwards_viewmodel_to_supported_channel(self) -> None:
        from src.notification import NotificationChannel, NotificationService

        service = NotificationService()
        service._available_channels = [NotificationChannel.EMAIL]
        service._markdown_to_image_channels = set()
        vm = service.build_report_viewmodel([_result()])
        captured = {}

        def fake_email(content, receivers=None, *, viewmodel=None):
            captured["content"] = content
            captured["viewmodel"] = viewmodel
            return True

        service.send_to_email = fake_email
        self.assertTrue(service.send("body", viewmodel=vm))
        self.assertEqual(captured["content"], "body")
        self.assertIs(captured["viewmodel"], vm)

    def test_context_sections_project_phase_strategy_and_object_or_dict_history(self) -> None:
        from datetime import datetime
        from types import SimpleNamespace
        from unittest.mock import patch
        from src.notification import NotificationService

        dash = _screenshot_dashboard()
        dash["phase_decision"] = {
            "action_window": "尾盘确认",
            "immediate_action": "观望等待回踩",
            "next_check_time": "14:45",
            "watch_conditions": ["回踩MA5缩量企稳", "量比回落至2.0以下"],
            "confidence_reason": "均线结构尚未完全修复",
            "data_limitations": ["缺少盘后龙虎榜数据"],
        }
        dash["strategy_synthesis"] = {
            "final_signal": "buy",
            "consensus_level": "moderate",
            "conflict_severity": "medium",
            "conflict_count": 4,
            "confidence": 0.78,
            "opinion_count": 3,
            "summary_params": {"invalid_opinion_count": 1},
            "supporting_skills": [
                {"skill_id": "trend_following", "signal": "buy", "confidence": 0.85},
                {"skill_id": "volume_breakout", "signal": "strong_buy", "confidence": 0.72},
            ],
            "opposing_skills": [
                {"skill_id": "mean_reversion", "signal": "sell", "confidence": 0.64},
            ],
            "conflicts": [
                {
                    "conflict_type": "trend_vs_reversion",
                    "description": "趋势看多但短线超买回调",
                    "severity": "high",
                    "participants": ["trend_following", "mean_reversion"],
                },
                {"conflict_type": "volume_divergence", "severity": "medium", "participants": ["volume_breakout"]},
                {"severity": "low", "description": "短线乖离偏高分歧", "participants": ["trend_following"]},
                {"severity": "medium", "description": "第4条冲突不可被截断", "participants": ["mean_reversion"]},
            ],
        }
        result = _result(dashboard=dash)

        # Mix attribute-bearing object (ORM/SimpleNamespace) and dict history rows
        hist_rows = [
            SimpleNamespace(
                created_at=datetime(2026, 4, 19, 15, 5),
                sentiment_score=62,
                action_label="",
                action="buy",
                operation_advice="买入",
                trend_prediction="看多",
            ),
            {
                "created_at": "2026-04-18 15:00:00",
                "sentiment_score": 48,
                "action_label": "观望",
                "trend_prediction": "震荡",
            },
        ]

        service = NotificationService()
        with patch.object(service, "_get_history_compare_context", return_value={"history_by_code": {"600487": hist_rows}}):
            vm = service.build_report_viewmodel([result], markdown_fallback="# md")

        sections = vm.stocks[0].context_sections
        self.assertEqual(len(sections), 3)
        for sec in sections:
            self.assertFalse(sec.title.startswith("#"))
            for ln in sec.lines:
                self.assertNotIn("###", ln)

        # 1. Phase decision
        phase_sec = sections[0]
        self.assertIn("🛡️", phase_sec.title)
        phase_text = "\n".join(phase_sec.lines)
        self.assertIn("尾盘确认", phase_text)
        self.assertIn("14:45", phase_text)
        self.assertIn("回踩MA5缩量企稳", phase_text)
        self.assertIn("均线结构尚未完全修复", phase_text)
        self.assertIn("缺少盘后龙虎榜数据", phase_text)

        # 2. Strategy synthesis (100% lossless: confidence, conflict_count, invalid_opinion_count, per-skill signal/conf, all 4 conflicts)
        strat_sec = sections[1]
        self.assertIn("🧩", strat_sec.title)
        strat_text = "\n".join(strat_sec.lines)
        self.assertIn("78%", strat_text)
        self.assertIn("(4)", strat_text)
        self.assertIn("85%", strat_text)
        self.assertIn("64%", strat_text)
        self.assertIn("另有 1 个策略解析失败", strat_text)
        self.assertIn("trend_vs_reversion: 趋势看多但短线超买回调", strat_text)
        self.assertIn("短线乖离偏高分歧", strat_text)
        self.assertIn("第4条冲突不可被截断", strat_text)

        # 3. History comparison (both SimpleNamespace and dict rows projected)
        hist_sec = sections[2]
        self.assertIn("📜", hist_sec.title)
        self.assertEqual(len(hist_sec.lines), 2)
        self.assertIn("2026-04-19 15:05", hist_sec.lines[0])
        self.assertIn("62", hist_sec.lines[0])
        self.assertIn("2026-04-18 15:00", hist_sec.lines[1])
        self.assertIn("48", hist_sec.lines[1])

    def test_context_sections_malformed_containers_and_english_history_localization(self) -> None:
        dash = _screenshot_dashboard()
        dash["strategy_synthesis"] = {
            "final_signal": "buy",
            "consensus_level": "strong",
            "conflict_severity": "low",
            "conflict_count": 1,
            "confidence": 0.9,
            "conflicts": [
                {"conflict_type": "signal_clash", "description": "custom detail", "participants": "not_a_list"},
                {"description": "int participants", "participants": 42},
            ],
        }
        # Non-iterable / string history_rows must not raise TypeError or iterate char-by-char
        vm_bad = build_dashboard_viewmodel(
            [_result(code="600487", dashboard=dash), _result(code="600519", dashboard={})],
            history_by_code={"600487": 12345, "600519": "bad_str"},  # type: ignore[dict-item]
        )
        strat_sec = [s for s in vm_bad.stocks[0].context_sections if "🧩" in s.title][0]
        strat_text = "\n".join(strat_sec.lines)
        self.assertIn("signal_clash: custom detail", strat_text)
        self.assertNotIn("n、o、t", strat_text)
        self.assertEqual(vm_bad.stocks[1].context_sections, ())

        # English report localizes `action` first instead of leaking Chinese `action_label`
        vm_en = build_stock_viewmodel(
            _result(lang="en", dashboard={}),
            report_language="en",
            history_rows=[
                {"created_at": "2026-04-19 15:00", "sentiment_score": 75, "action": "buy", "action_label": "买入", "trend_prediction": "看多"},
            ],
        )
        hist_line = vm_en.context_sections[0].lines[0]
        self.assertIn("Buy", hist_line)
        self.assertNotIn("买入", hist_line)

    def test_pipeline_batch_send_forwards_viewmodel_to_pushplus_and_wecom_aibot(self) -> None:
        from types import SimpleNamespace
        from src.core.pipeline import NotificationChannel, StockAnalysisPipeline
        from src.enums import ReportType

        pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipeline.config = SimpleNamespace(stock_email_groups=[])
        vm = build_dashboard_viewmodel([_result()])
        seen = {}

        class _BatchNotifier:
            def __init__(self):
                self._markdown_to_image_channels = set()
                self._markdown_to_image_max_chars = 15000

            def generate_dashboard_report(self, results):
                return "# report"

            def save_report_to_file(self, report):
                return "/tmp/report.md"

            def is_available(self):
                return True

            def get_available_channels(self):
                return [NotificationChannel.PUSHPLUS, NotificationChannel.WECOM_AIBOT]

            def get_channels_for_route(self, route_type, channels=None):
                return list(channels if channels is not None else self.get_available_channels())

            def send_to_context(self, report):
                return False

            def _should_use_image_for_channel(self, channel, image_bytes):
                return False

            def build_report_viewmodel(self, results, **kwargs):
                return vm

            def send_to_pushplus(self, content, *, viewmodel=None):
                seen["pushplus"] = (content, viewmodel)
                return True

            def send_to_wecom_aibot_chat(self, content, *, viewmodel=None):
                seen["wecom_aibot"] = (content, viewmodel)
                return True

        pipeline.notifier = _BatchNotifier()
        pipeline._send_notifications([_result()], ReportType.FULL)

        self.assertIn("pushplus", seen)
        self.assertIn("wecom_aibot", seen)
        self.assertIs(seen["pushplus"][1], vm)
        self.assertIs(seen["wecom_aibot"][1], vm)


if __name__ == "__main__":
    unittest.main()
