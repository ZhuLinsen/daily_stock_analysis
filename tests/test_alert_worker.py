# -*- coding: utf-8 -*-
"""Alert worker tests for Issue #1202 P2."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd

from src.config import Config
from src.core.trading_calendar import MarketPhase
from src.notification import ChannelAttemptResult, NotificationDispatchResult
from src.services.alert_indicators import (
    _calculate_rsi,
    compute_requested_days,
    compute_required_bars,
    evaluate_indicator_alert,
    normalize_indicator_parameters,
)
from src.services.alert_service import AlertService
from src.services.alert_worker import AlertWorker
from src.services.decision_signal_service import DecisionSignalService
from src.storage import DatabaseManager


class AlertIndicatorHelperTestCase(unittest.TestCase):
    def test_required_bars_and_requested_days_are_stable(self) -> None:
        cases = {
            "ma_price_cross": ({"window": 20, "direction": "above"}, 21),
            "rsi_threshold": ({"period": 12, "threshold": 70, "direction": "above"}, 13),
            "macd_cross": (
                {"fast_period": 12, "slow_period": 26, "signal_period": 9, "direction": "bullish_cross"},
                36,
            ),
            "kdj_cross": ({"period": 9, "k_period": 3, "d_period": 3, "direction": "bullish_cross"}, 16),
            "cci_threshold": ({"period": 14, "threshold": 100, "direction": "above"}, 15),
        }

        for alert_type, (params, required_bars) in cases.items():
            normalized = normalize_indicator_parameters(alert_type, params)
            self.assertEqual(compute_required_bars(alert_type, normalized), required_bars)
            self.assertEqual(
                compute_requested_days(alert_type, normalized),
                min(max(required_bars * 3, required_bars + 30), 365),
            )

    def test_rejects_indicator_periods_that_exceed_fetchable_history(self) -> None:
        cases = [
            ("macd_cross", {"fast_period": 2, "slow_period": 250, "signal_period": 250}),
            ("kdj_cross", {"period": 250, "k_period": 250, "d_period": 250}),
        ]

        for alert_type, params in cases:
            with self.subTest(alert_type=alert_type):
                with self.assertRaisesRegex(ValueError, "at most 365 days"):
                    normalize_indicator_parameters(alert_type, params)

    def test_indicator_edge_cross_and_level_only_semantics(self) -> None:
        ma_params = normalize_indicator_parameters("ma_price_cross", {"window": 2, "direction": "above"})
        triggered = evaluate_indicator_alert(
            "ma_price_cross",
            "TEST",
            ma_params,
            pd.DataFrame({
                "date": pd.date_range("2026-01-01", periods=3),
                "close": [10, 9, 12],
            }),
        )
        level_only = evaluate_indicator_alert(
            "ma_price_cross",
            "TEST",
            ma_params,
            pd.DataFrame({
                "date": pd.date_range("2026-01-01", periods=3),
                "close": [10, 12, 13],
            }),
        )

        self.assertEqual(triggered.status, "triggered")
        self.assertEqual(level_only.status, "not_triggered")

    def test_rsi_uses_wilder_not_sma(self) -> None:
        close = pd.Series([10.0, 9.0, 11.0])
        old_sma_rsi = 66.66666666666666
        wilder_rsi = _calculate_rsi(close, 2)

        self.assertNotAlmostEqual(float(wilder_rsi.iloc[-1]), old_sma_rsi)
        self.assertAlmostEqual(float(wilder_rsi.iloc[-1]), 80.0)

    def test_indicator_formulas_cover_rsi_macd_kdj_cci_and_chinese_columns(self) -> None:
        rsi_params = normalize_indicator_parameters("rsi_threshold", {
            "period": 2,
            "threshold": 50,
            "direction": "above",
        })
        rsi = evaluate_indicator_alert(
            "rsi_threshold",
            "TEST",
            rsi_params,
            pd.DataFrame({"日期": pd.date_range("2026-01-01", periods=3), "收盘": [10, 9, 11]}),
        )

        macd_params = normalize_indicator_parameters("macd_cross", {
            "fast_period": 2,
            "slow_period": 3,
            "signal_period": 2,
            "direction": "bullish_cross",
        })
        macd = evaluate_indicator_alert(
            "macd_cross",
            "TEST",
            macd_params,
            pd.DataFrame({
                "date": pd.date_range("2026-01-01", periods=7),
                "close": [10, 9, 8, 7, 6, 5, 10],
            }),
        )

        kdj_params = normalize_indicator_parameters("kdj_cross", {
            "period": 3,
            "k_period": 2,
            "d_period": 2,
            "direction": "bullish_cross",
        })
        kdj_close = [5, 5, 5, 5, 5, 5, 5, 6]
        kdj = evaluate_indicator_alert(
            "kdj_cross",
            "TEST",
            kdj_params,
            pd.DataFrame({
                "date": pd.date_range("2026-01-01", periods=len(kdj_close)),
                "high": [value + 1 for value in kdj_close],
                "low": [value - 1 for value in kdj_close],
                "close": kdj_close,
            }),
        )

        cci_params = normalize_indicator_parameters("cci_threshold", {
            "period": 3,
            "threshold": 50,
            "direction": "above",
        })
        cci_close = [5, 5, 6, 5, 7]
        cci = evaluate_indicator_alert(
            "cci_threshold",
            "TEST",
            cci_params,
            pd.DataFrame({
                "date": pd.date_range("2026-01-01", periods=len(cci_close)),
                "high": [value + 1 for value in cci_close],
                "low": [value - 1 for value in cci_close],
                "close": cci_close,
            }),
        )

        self.assertEqual(rsi.status, "triggered")
        self.assertAlmostEqual(rsi.observed_value, 80.0)
        self.assertEqual(macd.status, "triggered")
        self.assertAlmostEqual(macd.observed_value, 0.321823559670782)
        self.assertEqual(kdj.status, "triggered")
        self.assertAlmostEqual(kdj.observed_value, 4.166666666666664)
        self.assertEqual(cci.status, "triggered")
        self.assertAlmostEqual(cci.observed_value, 100.00000000000001)

    def test_indicator_degraded_paths_cover_missing_data_and_partial_bar(self) -> None:
        missing_columns = evaluate_indicator_alert(
            "cci_threshold",
            "TEST",
            normalize_indicator_parameters("cci_threshold", {"period": 3, "threshold": 100}),
            pd.DataFrame({"date": pd.date_range("2026-01-01", periods=4), "close": [1, 2, 3, 4]}),
        )
        partial = evaluate_indicator_alert(
            "ma_price_cross",
            "TEST",
            normalize_indicator_parameters("ma_price_cross", {"window": 2, "direction": "above"}),
            pd.DataFrame({
                "date": [date(2026, 5, 16), date(2026, 5, 17), date(2026, 5, 18), date(2026, 5, 19)],
                "close": [10, 9, 12, 8],
            }),
            now=pd.Timestamp("2026-05-19 15:00:00").to_pydatetime(),
        )

        self.assertEqual(missing_columns.status, "degraded")
        self.assertIn("missing high", missing_columns.message)
        self.assertEqual(partial.status, "triggered")
        self.assertEqual(partial.data_timestamp, pd.Timestamp("2026-05-18").to_pydatetime())

    def test_indicator_drops_unparseable_last_bar_before_cutoff(self) -> None:
        result = evaluate_indicator_alert(
            "ma_price_cross",
            "TEST",
            normalize_indicator_parameters("ma_price_cross", {"window": 2, "direction": "above"}),
            pd.DataFrame({
                "date": [date(2026, 5, 16), date(2026, 5, 17), date(2026, 5, 18), "not-a-date"],
                "close": [10, 11, 12, 8],
            }),
            now=pd.Timestamp("2026-05-19 15:00:00").to_pydatetime(),
        )

        self.assertEqual(result.status, "not_triggered")
        self.assertEqual(result.data_timestamp, pd.Timestamp("2026-05-18").to_pydatetime())

    def test_indicator_requires_two_closed_bars_for_edge_evaluation(self) -> None:
        result = evaluate_indicator_alert(
            "ma_price_cross",
            "TEST",
            normalize_indicator_parameters("ma_price_cross", {"window": 2, "direction": "above"}),
            pd.DataFrame({
                "date": [date(2026, 5, 18), "not-a-date"],
                "close": [10, 12],
            }),
            now=pd.Timestamp("2026-05-19 15:00:00").to_pydatetime(),
        )

        self.assertEqual(result.status, "degraded")
        self.assertEqual(result.message, "insufficient closed bars for edge evaluation")
        self.assertEqual(result.data_timestamp, pd.Timestamp("2026-05-18").to_pydatetime())


class AlertWorkerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name)
        self.env_path = self.data_dir / ".env"
        self.db_path = self.data_dir / "alert_worker_test.db"
        self.env_path.write_text(
            "\n".join([
                "STOCK_LIST=600519",
                "GEMINI_API_KEY=test",
                "ADMIN_AUTH_ENABLED=false",
                f"DATABASE_PATH={self.db_path}",
            ])
            + "\n",
            encoding="utf-8",
        )
        os.environ["ENV_FILE"] = str(self.env_path)
        os.environ["DATABASE_PATH"] = str(self.db_path)
        Config.reset_instance()
        DatabaseManager.reset_instance()
        self.service = AlertService()
        # AlertService.test_rule（dry-run）会发送带【测试】标记的通知；统一 mock
        # 通知服务，避免宿主进程环境变量里的渠道配置导致测试真实推送外部渠道。
        notification_patcher = patch("src.notification.NotificationService")
        notification_cls = notification_patcher.start()
        notification_cls.return_value.send_with_results.return_value = SimpleNamespace(
            dispatched=False,
            success=False,
            status="no_channel",
            channel_results=[],
            message="notification route alert has no configured channel",
        )
        self.addCleanup(notification_patcher.stop)
        # 交易日过滤默认放行（视为交易日），非交易日行为由个别用例覆盖；
        # 不 patch 的话周末/节假日跑测试会整批失败
        calendar_patcher = patch("src.core.trading_calendar.is_market_open", return_value=True)
        calendar_patcher.start()
        self.addCleanup(calendar_patcher.stop)
        # 盘中时段过滤默认放行（视为盘中），非交易时段行为由个别用例覆盖
        session_patcher = patch(
            "src.core.trading_calendar.infer_market_phase",
            return_value=MarketPhase.INTRADAY,
        )
        session_patcher.start()
        self.addCleanup(session_patcher.stop)

    def tearDown(self) -> None:
        DatabaseManager.reset_instance()
        Config.reset_instance()
        os.environ.pop("ENV_FILE", None)
        os.environ.pop("DATABASE_PATH", None)
        self.temp_dir.cleanup()

    def _config(self, raw_rules: str = "", **overrides) -> SimpleNamespace:
        values = {
            "agent_event_monitor_enabled": True,
            "agent_event_alert_rules_json": raw_rules,
            "trading_day_check_enabled": False,
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def _create_rule(self, **overrides) -> dict:
        payload = {
            "name": "Moutai breakout",
            "target_scope": "single_symbol",
            "target": "600519",
            "alert_type": "price_cross",
            "parameters": {"direction": "above", "price": 1800},
            "severity": "warning",
            "enabled": True,
        }
        payload.update(overrides)
        return self.service.create_rule(payload)

    def _triggers(self, **filters) -> list[dict]:
        return self.service.list_triggers(page_size=100, **filters)["items"]

    def _notifications(self, **filters) -> list[dict]:
        return self.service.list_notifications(page_size=100, **filters)["items"]

    def _dispatch_result(
        self,
        success: bool = True,
        *,
        dispatched: bool = True,
        status: str | None = None,
        channel: str = "custom",
        error_code: str | None = None,
    ) -> NotificationDispatchResult:
        if status is None:
            status = "sent" if success else "all_failed"
        channel_results = []
        if dispatched:
            channel_results.append(
                ChannelAttemptResult(
                    channel=channel,
                    success=success,
                    error_code=error_code if error_code is not None else (None if success else "send_failed"),
                    retryable=not success,
                )
            )
        return NotificationDispatchResult(
            dispatched=dispatched,
            success=success,
            status=status,
            channel_results=channel_results,
        )

    def _notifier(self, *results) -> MagicMock:
        notifier = MagicMock()
        if not results:
            results = (self._dispatch_result(True),)
        if len(results) == 1:
            notifier.send_with_results.return_value = results[0]
        else:
            notifier.send_with_results.side_effect = list(results)
        return notifier

    def test_p6_triggered_stock_alert_links_latest_active_decision_signal(self) -> None:
        self._create_rule(target="600519")
        signal_service = DecisionSignalService()
        signal_service.create_signal({
            "stock_code": "600519",
            "stock_name": "贵州茅台",
            "market": "cn",
            "source_type": "analysis",
            "source_report_id": 1390,
            "trace_id": "analysis-1390",
            "trigger_source": "api",
            "action": "sell",
            "reason": "跌破关键支撑",
            "watch_conditions": "观察能否收回均线",
            "risk_summary": "下行风险扩大",
        })
        notifier = self._notifier()
        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            decision_signal_service=signal_service,
            notifier=notifier,
        )

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            stats = worker.run_once()

        self.assertEqual(stats["triggered"], 1)
        all_signals = signal_service.list_signals(stock_code="600519", market="cn", page_size=10)["items"]
        self.assertEqual(len(all_signals), 1)
        self.assertEqual(all_signals[0]["source_type"], "analysis")
        trigger = self._triggers(status="triggered")[0]
        summary = trigger["decision_signal_summary"]
        self.assertEqual(summary["id"], all_signals[0]["id"])
        self.assertEqual(summary["action"], "sell")
        alert_text = notifier.send_with_results.call_args.args[0]
        self.assertIn("AI 决策信号", alert_text)
        self.assertIn("跌破关键支撑", alert_text)
        self.assertIn("观察能否收回均线", alert_text)

    def test_p6_triggered_stock_alert_creates_alert_signal_when_no_active_signal(self) -> None:
        self._create_rule(target="600519")
        signal_service = DecisionSignalService()
        notifier = self._notifier()
        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            decision_signal_service=signal_service,
            notifier=notifier,
        )

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            stats = worker.run_once()

        self.assertEqual(stats["triggered"], 1)
        signals = signal_service.list_signals(source_type="alert", stock_code="600519", market="cn", page_size=10)[
            "items"
        ]
        self.assertEqual(len(signals), 1)
        item = signals[0]
        self.assertEqual(item["action"], "alert")
        self.assertEqual(item["trigger_source"], "alert")
        self.assertEqual(item["source_agent"], "alert_worker")
        self.assertIsNone(item["market_phase"])
        self.assertTrue(str(item["trace_id"]).startswith("alert-rule-"))
        self.assertEqual(item["metadata"]["rule_id"], 1)
        self.assertEqual(item["metadata"]["alert_type"], "price_cross")
        self.assertEqual(self._triggers(status="triggered")[0]["decision_signal_summary"]["id"], item["id"])

    def test_p6_alert_signal_trace_id_is_idempotent_for_same_rule(self) -> None:
        self._create_rule(target="600519")
        signal_service = DecisionSignalService()
        notifier = self._notifier(
            self._dispatch_result(False, dispatched=True),
            self._dispatch_result(False, dispatched=True),
        )
        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            decision_signal_service=signal_service,
            notifier=notifier,
        )

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            worker.run_once()
            worker.run_once()

        signals = signal_service.list_signals(source_type="alert", stock_code="600519", market="cn", page_size=10)[
            "items"
        ]
        self.assertEqual(len(signals), 1)
        self.assertIsNone(signals[0]["market_phase"])
        self.assertEqual(len(self._triggers(status="triggered")), 2)

    def test_p6_non_stock_alert_targets_skip_decision_signal_write(self) -> None:
        signal_service = MagicMock()
        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            decision_signal_service=signal_service,
        )
        for runtime_rule in (
            SimpleNamespace(
                key="market:cn",
                rule=SimpleNamespace(target_scope="market", target="cn", metadata={}),
                source="db",
                severity="warning",
                effective_target="cn",
                display_target="cn",
            ),
            SimpleNamespace(
                key="portfolio_account:all",
                rule=SimpleNamespace(target_scope="portfolio_account", target="all", metadata={}),
                source="db",
                severity="warning",
                effective_target="portfolio_account:all",
                display_target="all accounts",
            ),
            SimpleNamespace(
                key="single_symbol:SPX",
                rule=SimpleNamespace(
                    target_scope="single_symbol",
                    stock_code="SPX",
                    metadata={},
                ),
                source="db",
                severity="warning",
                effective_target="SPX",
                display_target="SPX",
            ),
        ):
            worker._attach_decision_signal_summary_safely(runtime_rule, {"record_status": "triggered"})

        signal_service.get_latest_active.assert_not_called()
        signal_service.create_signal.assert_not_called()

    def test_p6_notification_failure_does_not_block_alert_signal_write(self) -> None:
        self._create_rule(target="600519")
        signal_service = DecisionSignalService()

        class FailingNotifier:
            def send_with_results(self, *_args, **_kwargs):
                raise RuntimeError("webhook token=secret failed")

        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            decision_signal_service=signal_service,
            notifier=FailingNotifier(),
        )

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            stats = worker.run_once()

        self.assertEqual(stats["triggered"], 1)
        self.assertEqual(stats["recorded"], 1)
        self.assertEqual(stats["notified"], 0)
        self.assertEqual(len(self._triggers(status="triggered")), 1)
        signals = signal_service.list_signals(source_type="alert", stock_code="600519", market="cn", page_size=10)[
            "items"
        ]
        self.assertEqual(len(signals), 1)

    def test_triggered_diagnostics_merge_visibility_and_market_scope_uses_region(self) -> None:
        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service)
        runtime_rule = SimpleNamespace(
            target_scope="market",
            target="cn",
            effective_target="cn",
        )
        result = {
            "status": "triggered",
            "diagnostics": '{"existing":"keep"}',
        }

        with patch(
            "src.services.alert_worker.build_market_phase_context",
            return_value={
                "phase": "intraday",
                "market": "cn",
                "trigger_source": "alert",
                "is_trading_day": True,
                "is_partial_bar": True,
            },
        ) as build_context, patch(
            "src.services.alert_worker.get_market_for_stock",
            side_effect=AssertionError("market scope must not infer stock market"),
        ):
            diagnostics = worker._diagnostics_for_status("triggered", result, runtime_rule)

        payload = json.loads(diagnostics)
        self.assertEqual(payload["existing"], "keep")
        visibility = payload["analysis_visibility"]
        self.assertEqual(visibility["source"], "alert_trigger_market_context")
        self.assertEqual(visibility["market_phase_summary"]["phase"], "intraday")
        self.assertEqual(visibility["market_phase_summary"]["market"], "cn")
        self.assertTrue(visibility["market_phase_summary"]["is_partial_bar"])
        build_context.assert_called_once()
        self.assertEqual(build_context.call_args.kwargs["market"], "cn")

    def test_enabled_db_rule_triggers_and_disabled_rule_is_ignored(self) -> None:
        enabled_rule = self._create_rule(target="600519")
        self._create_rule(
            name="Disabled",
            target="000001",
            parameters={"direction": "above", "price": 10},
            enabled=False,
        )
        notifier = self._notifier()
        seen_codes = []

        async def _quote(_monitor, stock_code):
            seen_codes.append(stock_code)
            return SimpleNamespace(price=1810.0)

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)
        with patch("src.agent.events.EventMonitor._get_realtime_quote", new=_quote):
            stats = worker.run_once()

        self.assertEqual(stats["loaded"], 1)
        self.assertEqual(stats["triggered"], 1)
        self.assertEqual(seen_codes, ["600519"])
        triggers = self._triggers(rule_id=enabled_rule["id"])
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["status"], "triggered")
        self.assertEqual(triggers[0]["target"], "600519")
        self.assertEqual(triggers[0]["observed_value"], 1810.0)
        self.assertEqual(triggers[0]["threshold"], 1800.0)
        notifier.send_with_results.assert_called_once()
        self.assertEqual(notifier.send_with_results.call_args.kwargs["route_type"], "alert")
        notifications = self._notifications(trigger_id=triggers[0]["id"])
        self.assertEqual(len(notifications), 1)
        self.assertEqual(notifications[0]["channel"], "custom")
        self.assertTrue(notifications[0]["success"])

    def test_create_trigger_if_absent_rejects_non_dedupable_history(self) -> None:
        cases = [
            {
                "name": "non_triggered_status",
                "fields": {
                    "rule_id": 1,
                    "target": "600519",
                    "status": "skipped",
                    "data_timestamp": date(2026, 5, 15),
                },
            },
            {
                "name": "missing_rule_id",
                "fields": {
                    "target": "600519",
                    "status": "triggered",
                    "data_timestamp": date(2026, 5, 15),
                },
            },
            {
                "name": "missing_data_timestamp",
                "fields": {
                    "rule_id": 1,
                    "target": "600519",
                    "status": "triggered",
                    "data_timestamp": None,
                },
            },
        ]
        for case in cases:
            with self.subTest(case["name"]):
                with self.assertRaisesRegex(ValueError, "requires triggered status"):
                    self.service.repo.create_trigger_if_absent(case["fields"])

    def test_legacy_rules_coexist_with_db_rules_and_db_rule_wins_duplicate_key(self) -> None:
        self._create_rule(target="600519")
        legacy_rules = (
            '[{"stock_code":"600519","alert_type":"price_cross","direction":"above","price":1800},'
            '{"stock_code":"300750","alert_type":"price_change_percent","direction":"down","change_pct":3.5}]'
        )

        async def _quote(_monitor, stock_code):
            if stock_code == "300750":
                return {"pct_chg": "-3.75%"}
            return SimpleNamespace(price=1810.0)

        worker = AlertWorker(
            config_provider=lambda: self._config(legacy_rules),
            service=self.service,
            notifier=self._notifier(),
        )
        with patch("src.agent.events.EventMonitor._get_realtime_quote", new=_quote):
            stats = worker.run_once()

        self.assertEqual(stats["loaded"], 2)
        self.assertEqual(stats["triggered"], 2)
        targets = {item["target"] for item in self._triggers()}
        self.assertEqual(targets, {"600519", "300750"})

    def test_legacy_rules_keep_existing_duplicate_trigger_history(self) -> None:
        legacy_rules = (
            '[{"stock_code":"600519","alert_type":"price_cross","direction":"above","price":1800}]'
        )
        notifier = self._notifier()

        async def _quote(_monitor, _stock_code):
            return SimpleNamespace(price=1810.0)

        worker = AlertWorker(
            config_provider=lambda: self._config(legacy_rules),
            service=self.service,
            notifier=notifier,
        )
        with patch("src.agent.events.EventMonitor._get_realtime_quote", new=_quote):
            first = worker.run_once()
            second = worker.run_once()

        self.assertEqual(first["triggered"], 1)
        self.assertEqual(first["recorded"], 1)
        self.assertEqual(second["triggered"], 1)
        self.assertEqual(second["recorded"], 1)
        triggers = self._triggers(status="triggered")
        self.assertEqual(len(triggers), 2)
        self.assertTrue(all(item["rule_id"] is None for item in triggers))
        self.assertTrue(all(item["data_timestamp"] is None for item in triggers))
        notifier.send_with_results.assert_called_once()

    def test_legacy_json_parse_failure_does_not_crash_or_block_persisted_rules(self) -> None:
        before = self.env_path.read_text(encoding="utf-8")
        self._create_rule(target="600519")
        notifier = self._notifier()
        worker = AlertWorker(config_provider=lambda: self._config("[invalid"), service=self.service, notifier=notifier)

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            stats = worker.run_once()

        self.assertEqual(stats["loaded"], 1)
        self.assertEqual(stats["triggered"], 1)
        self.assertEqual(len(self._triggers()), 1)
        self.assertEqual(self.env_path.read_text(encoding="utf-8"), before)

    def test_all_invalid_legacy_rules_do_not_crash(self) -> None:
        invalid_rules = (
            '[{"stock_code":"600519","alert_type":"price_cross","direction":"sideways","price":1800},'
            '{"stock_code":"300750","alert_type":"price_change_percent","direction":"down","change_pct":0}]'
        )
        worker = AlertWorker(config_provider=lambda: self._config(invalid_rules), service=self.service)

        stats = worker.run_once()

        self.assertEqual(stats["loaded"], 0)
        self.assertEqual(stats["evaluated"], 0)
        self.assertEqual(self._triggers(), [])

    def test_empty_sources_are_a_noop(self) -> None:
        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service)

        stats = worker.run_once()

        self.assertEqual(stats["loaded"], 0)
        self.assertEqual(stats["evaluated"], 0)
        self.assertEqual(self._triggers(), [])

    def test_missing_quote_writes_skipped_trigger_without_notification(self) -> None:
        self._create_rule(target="600519")
        notifier = self._notifier()
        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)

        with patch("src.agent.events.EventMonitor._get_realtime_quote", new=AsyncMock(return_value=None)):
            stats = worker.run_once()

        self.assertEqual(stats["skipped"], 1)
        triggers = self._triggers(status="skipped")
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["target"], "600519")
        self.assertIn("No realtime quote", triggers[0]["diagnostics"])
        notifier.send_with_results.assert_not_called()

    def test_price_cross_numeric_yyyymmdd_quote_date_writes_correct_timestamp(self) -> None:
        rule = self._create_rule(target="600519")
        notifier = self._notifier()
        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0, date=20260517)),
        ):
            stats = worker.run_once()

        self.assertEqual(stats["triggered"], 1)
        triggers = self._triggers(rule_id=rule["id"], status="triggered")
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["data_timestamp"], "2026-05-17T00:00:00")

    def test_price_cross_space_separated_quote_time_writes_timestamp(self) -> None:
        rule = self._create_rule(target="600519")
        notifier = self._notifier()
        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0, quote_time="2026-05-17 15:00:00")),
        ):
            stats = worker.run_once()

        self.assertEqual(stats["triggered"], 1)
        triggers = self._triggers(rule_id=rule["id"], status="triggered")
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["data_timestamp"], "2026-05-17T15:00:00")

    def test_ambiguous_numeric_quote_timestamp_is_not_written_as_epoch(self) -> None:
        rule = self._create_rule(target="600519")
        notifier = self._notifier()
        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0, timestamp=1700000000)),
        ):
            stats = worker.run_once()

        self.assertEqual(stats["triggered"], 1)
        triggers = self._triggers(rule_id=rule["id"], status="triggered")
        self.assertEqual(len(triggers), 1)
        self.assertIsNone(triggers[0]["data_timestamp"])

    def test_rule_check_interval_defers_until_due(self) -> None:
        """规则带 60 分钟巡检间隔：首评后 5 分钟不到期跳过，61 分钟后再评估。"""
        self._create_rule(target="600519", check_interval_minutes=60)
        clock = {"now": 1_700_000_000.0}
        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            notifier=self._notifier(),
            now_provider=lambda: clock["now"],
        )

        quote = patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1700.0)),
        )
        with quote:
            first = worker.run_once()
            clock["now"] += 5 * 60
            second = worker.run_once()
            clock["now"] += 56 * 60
            third = worker.run_once()

        self.assertEqual(first["evaluated"], 1)
        self.assertEqual(second["evaluated"], 0)
        self.assertEqual(second["interval_deferred"], 1)
        self.assertEqual(third["evaluated"], 1)
        self.assertEqual(third["interval_deferred"], 0)

    def test_rule_without_interval_evaluates_every_cycle(self) -> None:
        """未配置间隔的规则每轮都评估（与历史行为一致，频率即全局 tick）。"""
        self._create_rule(target="600519")
        clock = {"now": 1_700_000_000.0}
        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            notifier=self._notifier(),
            now_provider=lambda: clock["now"],
        )

        quote = patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1700.0)),
        )
        with quote:
            first = worker.run_once()
            clock["now"] += 60  # 下一轮 tick（时间几乎未走也照常评估）
            second = worker.run_once()

        self.assertEqual(first["evaluated"], 1)
        self.assertEqual(second["evaluated"], 1)
        self.assertEqual(second["interval_deferred"], 0)

    def test_market_closed_rule_skipped_without_evaluation(self) -> None:
        """标的所属市场当日休市：本轮跳过评估，不写触发历史。"""
        self._create_rule(target="600519")
        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            notifier=self._notifier(),
        )

        with patch("src.core.trading_calendar.is_market_open", return_value=False), patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ) as quote:
            stats = worker.run_once()

        self.assertEqual(stats["evaluated"], 0)
        self.assertEqual(stats["market_closed_skipped"], 1)
        quote.assert_not_awaited()
        self.assertEqual(self._triggers(), [])

    def test_us_symbol_still_evaluated_when_cn_market_closed(self) -> None:
        """A 股休市日，美股标的规则仍正常评估（按标的市场逐条过滤）。"""
        self._create_rule(target="AAPL")
        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            notifier=self._notifier(),
        )

        def _only_cn_closed(market, _date):
            return market != "cn"

        with patch(
            "src.core.trading_calendar.is_market_open", side_effect=_only_cn_closed
        ), patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            stats = worker.run_once()

        self.assertEqual(stats["evaluated"], 1)
        self.assertEqual(stats["market_closed_skipped"], 0)
        self.assertEqual(stats["triggered"], 1)

    def test_premarket_rule_skipped_without_evaluation(self) -> None:
        """盘前时段：规则跳过评估，不写触发历史。"""
        self._create_rule(target="600519")
        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            notifier=self._notifier(),
        )

        with patch(
            "src.core.trading_calendar.infer_market_phase", return_value=MarketPhase.PREMARKET
        ), patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ) as quote:
            stats = worker.run_once()

        self.assertEqual(stats["evaluated"], 0)
        self.assertEqual(stats["trading_session_skipped"], 1)
        quote.assert_not_awaited()
        self.assertEqual(self._triggers(), [])

    def test_unknown_session_phase_fails_open_and_evaluates(self) -> None:
        """时段判定失败（UNKNOWN）放行评估，不把巡检停死。"""
        self._create_rule(target="600519")
        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            notifier=self._notifier(),
        )

        with patch(
            "src.core.trading_calendar.infer_market_phase", return_value=MarketPhase.UNKNOWN
        ), patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            stats = worker.run_once()

        self.assertEqual(stats["evaluated"], 1)
        self.assertEqual(stats["trading_session_skipped"], 0)

    def test_trading_session_filter_disabled_evaluates_off_hours(self) -> None:
        """开关关闭（TRADING_SESSIONS_ONLY=false）恢复 7×24 全时段评估。"""
        self._create_rule(target="600519")
        worker = AlertWorker(
            config_provider=lambda: self._config(
                agent_event_monitor_trading_sessions_only=False
            ),
            service=self.service,
            notifier=self._notifier(),
        )

        with patch(
            "src.core.trading_calendar.infer_market_phase", return_value=MarketPhase.PREMARKET
        ), patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            stats = worker.run_once()

        # 开关关闭：盘前时段仍评估（infer_market_phase 仅被通知的阶段摘要链路调用）
        self.assertEqual(stats["evaluated"], 1)
        self.assertEqual(stats["trading_session_skipped"], 0)

    def test_notification_title_includes_resolved_symbol_name(self) -> None:
        """通知标题把名称缀在代码后（持仓 - 512170 医疗ETF）。"""
        self._create_rule(
            name="医疗ETF减仓",
            target="512170",
            alert_type="price_cross",
            parameters={"direction": "above", "price": 0.30},
        )
        notifier = self._notifier()
        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            notifier=notifier,
        )

        with patch.object(
            AlertService, "resolve_symbol_name", staticmethod(lambda code: "医疗ETF" if code == "512170" else None)
        ), patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=0.36)),
        ):
            worker.run_once()

        alert_text = notifier.send_with_results.call_args.args[0]
        self.assertIn("512170 医疗ETF", alert_text)

    def test_notification_prepends_rule_name_and_signal_context(self) -> None:
        """通知正文前置「规则 + 信号解读」两行（规则名/偏离幅度），原始判定保留在后。"""
        self._create_rule(
            name="减仓① 医疗ETF 0.30上方（减半）",
            target="512170",
            alert_type="price_cross",
            parameters={"direction": "above", "price": 0.30},
        )
        notifier = self._notifier()
        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            notifier=notifier,
        )

        with patch.object(
            AlertService, "resolve_symbol_name", staticmethod(lambda code: "医疗ETF" if code == "512170" else None)
        ), patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=0.36)),
        ):
            worker.run_once()

        alert_text = notifier.send_with_results.call_args.args[0]
        # 规则名（操作意图）与信号解读前置
        self.assertIn("规则：减仓① 医疗ETF 0.30上方（减半）", alert_text)
        self.assertIn("信号：当前价 0.36 已站上阈值 0.3（偏离 +20.00%）", alert_text)
        # 原始判定文本保留
        self.assertIn("price above 0.3", alert_text)

    def test_notification_signal_line_macd_cross(self) -> None:
        """MACD 规则通知的信号行翻译为金叉/死叉并带 delta 观察值。"""
        self._create_rule(
            name="持仓MACD死叉",
            target_scope="portfolio_holdings",
            target="all",
            alert_type="macd_cross",
            parameters={"direction": "bearish_cross", "fast_period": 12, "slow_period": 26, "signal_period": 9},
        )
        notifier = self._notifier()
        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            notifier=notifier,
        )

        fake_df = pd.DataFrame({"close": [1.0, 1.1]})
        with patch.object(
            AlertService, "resolve_symbol_name", staticmethod(lambda code: None)
        ), patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=10.0)),
        ), patch(
            "data_provider.base.DataFetcherManager.get_daily_data",
            return_value=(fake_df, "TestSource"),
        ), patch(
            "src.services.alert_service.evaluate_indicator_alert",
            return_value=SimpleNamespace(
                status="triggered",
                observed_value=-0.0225,
                threshold=0.0,
                message="600900 MACD DIF/DEA bearish_cross: delta = -0.0225",
                data_timestamp=None,
            ),
        ):
            worker.run_once()

        if notifier.send_with_results.call_args:
            alert_text = notifier.send_with_results.call_args.args[0]
            self.assertIn("信号：MACD 死叉（DIF 下穿 DEA），DIF-DEA = -0.0225", alert_text)

    def _sell_above_rule(self, **overrides) -> dict:
        payload = {
            "name": "清仓① 新希望 7.10上方（卖1/2）",
            "target": "000876",
            "parameters": {"direction": "above", "price": 7.1},
        }
        payload.update(overrides)
        return self._create_rule(**payload)

    def _touch_quote(self, *, price: float = 7.06, high: float = 7.14, low: float = 6.91) -> SimpleNamespace:
        """当日最高价越过 7.1、但评估时现价已回落到线下方的快照（当日行情时间）。"""
        quoted_at = datetime.now().replace(hour=10, minute=10, second=0, microsecond=0)
        return SimpleNamespace(price=price, high=high, low=low, provider_timestamp=quoted_at.isoformat())

    def _cooldown_summary(self, rule: dict):
        return self.service.repo.get_rule_cooldown_summary(
            rule_id=rule["id"],
            target="000876",
            severity="warning",
        )

    def test_price_cross_reports_intraday_touch_after_price_fell_back(self) -> None:
        """两次巡检之间冲过线又回落：现价未越线，但当日最高价已触线，仍要报出。"""
        rule = self._sell_above_rule()
        notifier = self._notifier()
        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=self._touch_quote()),
        ):
            stats = worker.run_once()

        self.assertEqual(stats["triggered"], 1)
        self.assertEqual(stats["notified"], 1)
        triggers = self._triggers(rule_id=rule["id"], status="triggered")
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["observed_value"], 7.14)
        self.assertIn("000876 intraday high 7.14 crossed above 7.1: current = 7.06", triggers[0]["reason"])
        alert_text = notifier.send_with_results.call_args.args[0]
        self.assertIn("信号：盘中最高 7.14 触及阈值 7.1（偏离 +0.56%），评估时现价 7.06", alert_text)
        self.assertNotIn("已站上阈值", alert_text)
        # 触及时现价已回到线下方，不写冷却：否则随后真正的现价穿越会被压住
        self.assertIsNone(self._cooldown_summary(rule))

    def test_price_cross_intraday_touch_signal_line_reports_intraday_low(self) -> None:
        rule = self._sell_above_rule(parameters={"direction": "below", "price": 22.8})
        notifier = self._notifier()
        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=self._touch_quote(price=23.1, high=23.4, low=22.75)),
        ):
            worker.run_once()

        alert_text = notifier.send_with_results.call_args.args[0]
        self.assertIn("信号：盘中最低 22.75 触及阈值 22.8（偏离 -0.22%），评估时现价 23.1", alert_text)

    def test_price_cross_intraday_touch_notifies_once_then_real_crossing_still_notifies(self) -> None:
        rule = self._sell_above_rule()
        notifier = self._notifier()
        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(side_effect=[
                self._touch_quote(),
                self._touch_quote(),
                self._touch_quote(price=7.2, high=7.2),
            ]),
        ):
            touch_cycle = worker.run_once()
            repeat_cycle = worker.run_once()
            crossing_cycle = worker.run_once()

        self.assertEqual((touch_cycle["notified"], repeat_cycle["notified"], crossing_cycle["notified"]), (1, 0, 1))
        self.assertEqual(notifier.send_with_results.call_count, 2)
        self.assertEqual(len(self._triggers(rule_id=rule["id"], status="triggered")), 2)
        # 第二条是真正的现价穿越：走原路径（写冷却）
        self.assertIn("信号：当前价 7.2 已站上阈值 7.1", notifier.send_with_results.call_args.args[0])
        self.assertIsNotNone(self._cooldown_summary(rule))

    def test_price_cross_intraday_touch_under_cooldown_is_not_replayed_after_cooldown_expires(self) -> None:
        rule = self._sell_above_rule(cooldown_policy={"cooldown_seconds": 3600})
        clock = [datetime.combine(date.today(), time(10, 0)).timestamp()]
        notifier = self._notifier()
        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            notifier=notifier,
            now_provider=lambda: clock[0],
        )

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(side_effect=[
                self._touch_quote(price=7.2, high=7.2),  # 10:00 现价越线 → 通知 + 冷却
                self._touch_quote(),  # 10:10 回落：日内触及被冷却压住
                self._touch_quote(),
            ]),
        ):
            worker.run_once()
            worker.run_once()
            clock[0] += 4201
            after_cooldown = worker.run_once()

        self.assertEqual(notifier.send_with_results.call_count, 1)
        self.assertEqual(after_cooldown["notified"], 0)
        self.assertEqual(len(self._notifications(channel="__cooldown__")), 1)

    def test_price_cross_intraday_touch_is_not_replayed_after_worker_restart(self) -> None:
        rule = self._sell_above_rule()
        notifier = self._notifier()

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=self._touch_quote()),
        ):
            AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier).run_once()
            # 进程重启后内存状态丢失：靠当日触发记录认出这次触及已经报过
            restarted = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)
            stats = restarted.run_once()

        self.assertEqual(notifier.send_with_results.call_count, 1)
        self.assertEqual(stats["notified"], 0)
        self.assertEqual(len(self._triggers(rule_id=rule["id"], status="triggered")), 1)

    def test_price_cross_intraday_touch_send_failure_is_retried_next_cycle(self) -> None:
        rule = self._sell_above_rule()
        notifier = self._notifier(self._dispatch_result(False), self._dispatch_result(True))
        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=self._touch_quote()),
        ):
            first = worker.run_once()
            second = worker.run_once()

        self.assertEqual((first["notified"], second["notified"]), (0, 1))
        self.assertEqual(notifier.send_with_results.call_count, 2)
        self.assertEqual(len(self._triggers(rule_id=rule["id"], status="triggered")), 1)

    def test_price_cross_previous_session_extremes_do_not_trigger(self) -> None:
        """上一交易日定格的快照：最高价属于上一个交易日，不能当作今日触及。"""
        rule = self._sell_above_rule()
        notifier = self._notifier()
        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)
        stale = self._touch_quote()
        stale.provider_timestamp = (
            (datetime.now() - timedelta(days=1)).replace(hour=15, minute=0, second=0, microsecond=0).isoformat()
        )

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=stale),
        ):
            stats = worker.run_once()

        self.assertEqual(stats["triggered"], 0)
        self.assertEqual(self._triggers(), [])
        notifier.send_with_results.assert_not_called()

    def test_resolve_symbol_name_skips_realtime_fallback_for_otc_funds(self) -> None:
        """场外基金无实时行情语义：名称解析不走行情兜底，避免空打实时行情熔断器。"""
        with patch("src.data.stock_index_loader.get_index_stock_name", return_value=None), patch(
            "data_provider.DataFetcherManager.get_realtime_quote"
        ) as realtime:
            self.assertIsNone(AlertService.resolve_symbol_name("100032.OF"))

        realtime.assert_not_called()

    def test_notification_title_falls_back_to_code_when_name_unresolved(self) -> None:
        """名称解析失败时通知标题保持仅代码，不阻断发送。"""
        self._create_rule(
            name="医疗ETF减仓",
            target="512170",
            alert_type="price_cross",
            parameters={"direction": "above", "price": 0.30},
        )
        notifier = self._notifier()
        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            notifier=notifier,
        )

        def _raise(code):
            raise RuntimeError("token=secret-token name lookup failed")

        with patch.object(AlertService, "resolve_symbol_name", staticmethod(_raise)), patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=0.36)),
        ):
            stats = worker.run_once()

        self.assertEqual(stats["triggered"], 1)
        alert_text = notifier.send_with_results.call_args.args[0]
        self.assertIn("512170", alert_text)
        # 标题行保持仅代码（名称解析失败不缀名）；规则名正文出现属预期
        self.assertIn("Event Alert | 512170**", alert_text)
        self.assertNotIn("Event Alert | 512170 医疗ETF", alert_text)
        self.assertNotIn("secret-token", alert_text)

    def test_service_test_rule_exception_uses_same_sanitized_reason_and_message(self) -> None:
        rule = self._create_rule(target="600519")

        async def _raise(_rule, _monitor, **_kwargs):
            raise RuntimeError("token=secret-token failed at https://example.com/webhook")

        with patch.object(self.service, "_evaluate_rule", new=_raise):
            result = self.service.test_rule(rule["id"])

        self.assertEqual(result["status"], "evaluation_error")
        self.assertEqual(result["record_status"], "failed")
        self.assertEqual(result["reason"], result["message"])
        self.assertNotIn("secret-token", result["reason"])
        self.assertNotIn("example.com/webhook", result["message"])

    def test_daily_data_unavailable_writes_degraded_trigger(self) -> None:
        self._create_rule(
            name="Volume",
            target="000858",
            alert_type="volume_spike",
            parameters={"multiplier": 2.5},
        )
        manager = MagicMock()
        manager.get_daily_data.return_value = None

        async def _run_inline(func, *args, **kwargs):
            return func(*args, **kwargs)

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service)
        with patch("data_provider.DataFetcherManager", return_value=manager), \
             patch("src.services.alert_service.asyncio.to_thread", new=_run_inline):
            stats = worker.run_once()

        self.assertEqual(stats["degraded"], 1)
        triggers = self._triggers(status="degraded")
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["target"], "000858")
        self.assertIn("No daily volume data", triggers[0]["diagnostics"])

    def test_malformed_daily_data_response_writes_degraded_trigger(self) -> None:
        self._create_rule(
            name="Volume",
            target="000858",
            alert_type="volume_spike",
            parameters={"multiplier": 2.5},
        )
        manager = MagicMock()
        manager.get_daily_data.return_value = {"unexpected": "shape"}

        async def _run_inline(func, *args, **kwargs):
            return func(*args, **kwargs)

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service)
        with patch("data_provider.DataFetcherManager", return_value=manager), \
             patch("src.services.alert_service.asyncio.to_thread", new=_run_inline):
            stats = worker.run_once()

        self.assertEqual(stats["degraded"], 1)
        triggers = self._triggers(status="degraded")
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["target"], "000858")
        self.assertIn("Malformed daily volume data", triggers[0]["diagnostics"])

    def test_volume_spike_trigger_writes_expected_trigger_fields(self) -> None:
        rule = self._create_rule(
            name="Volume",
            target="000858",
            alert_type="volume_spike",
            parameters={"multiplier": 2.0},
        )
        manager = MagicMock()
        daily = pd.DataFrame(
            {
                "date": [date(2026, 5, 13), date(2026, 5, 14), date(2026, 5, 15)],
                "volume": [1000, 1000, 5000],
            }
        )
        manager.get_daily_data.return_value = (daily, "test_source")
        notifier = self._notifier()

        async def _run_inline(func, *args, **kwargs):
            return func(*args, **kwargs)

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)
        with patch("data_provider.DataFetcherManager", return_value=manager), \
             patch("src.services.alert_service.asyncio.to_thread", new=_run_inline):
            stats = worker.run_once()

        self.assertEqual(stats["triggered"], 1)
        self.assertEqual(stats["recorded"], 1)
        self.assertEqual(stats["notified"], 1)
        triggers = self._triggers(rule_id=rule["id"], status="triggered")
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["target"], "000858")
        self.assertEqual(triggers[0]["observed_value"], 5000.0)
        self.assertAlmostEqual(triggers[0]["threshold"], 4666.666666666667)
        self.assertEqual(triggers[0]["data_source"], "daily_data")
        self.assertEqual(triggers[0]["data_timestamp"], "2026-05-15T00:00:00")
        notifier.send_with_results.assert_called_once()

    def test_volume_spike_history_deduplicates_same_daily_signal(self) -> None:
        rule = self._create_rule(
            name="Volume",
            target="000858",
            alert_type="volume_spike",
            parameters={"multiplier": 2.0},
            cooldown_policy={"cooldown_seconds": 60},
        )
        manager = MagicMock()
        manager.get_daily_data.return_value = (
            pd.DataFrame({
                "date": [date(2026, 5, 13), date(2026, 5, 14), date(2026, 5, 15)],
                "volume": [1000, 1000, 5000],
            }),
            "unit-test",
        )
        notifier = self._notifier()

        async def _run_inline(func, *args, **kwargs):
            return func(*args, **kwargs)

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)
        with patch("data_provider.DataFetcherManager", return_value=manager), \
             patch("src.services.alert_service.asyncio.to_thread", new=_run_inline):
            first = worker.run_once()
            second = worker.run_once()

        self.assertEqual(first["triggered"], 1)
        self.assertEqual(first["recorded"], 1)
        self.assertEqual(second["triggered"], 1)
        self.assertEqual(second["recorded"], 0)
        triggers = self._triggers(rule_id=rule["id"], status="triggered")
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["target"], "000858")
        self.assertEqual(triggers[0]["data_source"], "daily_data")
        self.assertEqual(triggers[0]["data_timestamp"], "2026-05-15T00:00:00")
        cooldown_attempts = self._notifications(channel="__cooldown__")
        self.assertEqual(len(cooldown_attempts), 1)
        self.assertEqual(cooldown_attempts[0]["trigger_id"], triggers[0]["id"])
        notifier.send_with_results.assert_called_once()

    def test_technical_indicator_rules_share_run_once_daily_cache(self) -> None:
        self._create_rule(
            name="MA one",
            target="600519",
            alert_type="ma_price_cross",
            parameters={"window": 2, "direction": "above"},
        )
        self._create_rule(
            name="MA two",
            target="600519",
            alert_type="ma_price_cross",
            parameters={"window": 2, "direction": "above"},
        )
        manager = MagicMock()
        manager.get_daily_data.return_value = (
            pd.DataFrame({
                "date": [date(2026, 5, 13), date(2026, 5, 14), date(2026, 5, 15)],
                "close": [10, 9, 12],
            }),
            "unit-test",
        )
        notifier = self._notifier()

        async def _run_inline(func, *args, **kwargs):
            return func(*args, **kwargs)

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)
        with patch("data_provider.DataFetcherManager", return_value=manager), \
             patch("src.services.alert_service.asyncio.to_thread", new=_run_inline):
            first = worker.run_once()
            second = worker.run_once()

        self.assertEqual(first["triggered"], 2)
        self.assertEqual(second["triggered"], 2)
        self.assertEqual(len(self._triggers(status="triggered")), 2)
        self.assertEqual(manager.get_daily_data.call_count, 2)
        manager.get_daily_data.assert_called_with("600519", days=33)

    def test_db_triggered_history_deduplicates_same_daily_signal(self) -> None:
        rule = self._create_rule(
            name="MA",
            target="600519",
            alert_type="ma_price_cross",
            parameters={"window": 2, "direction": "above"},
            cooldown_policy={"cooldown_seconds": 60},
        )
        manager = MagicMock()
        manager.get_daily_data.return_value = (
            pd.DataFrame({
                "date": [date(2026, 5, 13), date(2026, 5, 14), date(2026, 5, 15)],
                "close": [10, 9, 12],
            }),
            "unit-test",
        )
        notifier = self._notifier()

        async def _run_inline(func, *args, **kwargs):
            return func(*args, **kwargs)

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)
        with patch("data_provider.DataFetcherManager", return_value=manager), \
             patch("src.services.alert_service.asyncio.to_thread", new=_run_inline):
            first = worker.run_once()
            second = worker.run_once()

        self.assertEqual(first["triggered"], 1)
        self.assertEqual(first["recorded"], 1)
        self.assertEqual(second["triggered"], 1)
        self.assertEqual(second["recorded"], 0)
        triggers = self._triggers(rule_id=rule["id"], status="triggered")
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["data_timestamp"], "2026-05-15T00:00:00")
        cooldown_attempts = self._notifications(channel="__cooldown__")
        self.assertEqual(len(cooldown_attempts), 1)
        self.assertEqual(cooldown_attempts[0]["trigger_id"], triggers[0]["id"])
        notifier.send_with_results.assert_called_once()

    def test_db_triggered_history_keeps_distinct_data_timestamps(self) -> None:
        rule = self._create_rule(
            name="MA",
            target="600519",
            alert_type="ma_price_cross",
            parameters={"window": 2, "direction": "above"},
            cooldown_policy={"cooldown_seconds": 60},
        )
        manager = MagicMock()
        manager.get_daily_data.side_effect = [
            (
                pd.DataFrame({
                    "date": [date(2026, 5, 13), date(2026, 5, 14), date(2026, 5, 15)],
                    "close": [10, 9, 12],
                }),
                "unit-test",
            ),
            (
                pd.DataFrame({
                    "date": [date(2026, 5, 14), date(2026, 5, 15), date(2026, 5, 16)],
                    "close": [10, 9, 12],
                }),
                "unit-test",
            ),
        ]

        async def _run_inline(func, *args, **kwargs):
            return func(*args, **kwargs)

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=self._notifier())
        with patch("data_provider.DataFetcherManager", return_value=manager), \
             patch("src.services.alert_service.asyncio.to_thread", new=_run_inline):
            first = worker.run_once()
            second = worker.run_once()

        self.assertEqual(first["recorded"], 1)
        self.assertEqual(second["recorded"], 1)
        triggers = self._triggers(rule_id=rule["id"], status="triggered")
        self.assertEqual(len(triggers), 2)
        self.assertEqual(
            {item["data_timestamp"] for item in triggers},
            {"2026-05-15T00:00:00", "2026-05-16T00:00:00"},
        )

    def test_cooldown_zero_reuses_same_trigger_history_but_keeps_notifications(self) -> None:
        rule = self._create_rule(
            name="MA",
            target="600519",
            alert_type="ma_price_cross",
            parameters={"window": 2, "direction": "above"},
            cooldown_policy={"cooldown_seconds": 0},
        )
        manager = MagicMock()
        manager.get_daily_data.return_value = (
            pd.DataFrame({
                "date": [date(2026, 5, 13), date(2026, 5, 14), date(2026, 5, 15)],
                "close": [10, 9, 12],
            }),
            "unit-test",
        )
        notifier = self._notifier(self._dispatch_result(True), self._dispatch_result(True))

        async def _run_inline(func, *args, **kwargs):
            return func(*args, **kwargs)

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)
        with patch("data_provider.DataFetcherManager", return_value=manager), \
             patch("src.services.alert_service.asyncio.to_thread", new=_run_inline):
            first = worker.run_once()
            second = worker.run_once()

        self.assertEqual(first["notified"], 1)
        self.assertEqual(second["notified"], 1)
        self.assertEqual(second["recorded"], 0)
        triggers = self._triggers(rule_id=rule["id"], status="triggered")
        self.assertEqual(len(triggers), 1)
        notifications = self._notifications(trigger_id=triggers[0]["id"])
        self.assertEqual(len(notifications), 2)
        self.assertEqual(notifier.send_with_results.call_count, 2)

    def test_db_triggered_history_deduplicates_per_rule_id(self) -> None:
        first_rule = self._create_rule(
            name="MA one",
            target="600519",
            alert_type="ma_price_cross",
            parameters={"window": 2, "direction": "above"},
            cooldown_policy={"cooldown_seconds": 60},
        )
        second_rule = self._create_rule(
            name="MA two",
            target="600519",
            alert_type="ma_price_cross",
            parameters={"window": 2, "direction": "above"},
            cooldown_policy={"cooldown_seconds": 60},
        )
        manager = MagicMock()
        manager.get_daily_data.return_value = (
            pd.DataFrame({
                "date": [date(2026, 5, 13), date(2026, 5, 14), date(2026, 5, 15)],
                "close": [10, 9, 12],
            }),
            "unit-test",
        )

        async def _run_inline(func, *args, **kwargs):
            return func(*args, **kwargs)

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=self._notifier())
        with patch("data_provider.DataFetcherManager", return_value=manager), \
             patch("src.services.alert_service.asyncio.to_thread", new=_run_inline):
            first = worker.run_once()
            second = worker.run_once()

        self.assertEqual(first["recorded"], 2)
        self.assertEqual(second["recorded"], 0)
        triggers = self._triggers(status="triggered")
        self.assertEqual(len(triggers), 2)
        self.assertEqual({item["rule_id"] for item in triggers}, {first_rule["id"], second_rule["id"]})

    def test_non_triggered_status_history_is_not_deduplicated(self) -> None:
        self._create_rule(name="Skipped", target="600519")
        self._create_rule(
            name="Degraded",
            target="000858",
            alert_type="volume_spike",
            parameters={"multiplier": 2.5},
        )
        self._create_rule(
            name="Failed",
            target="300750",
            alert_type="price_change_percent",
            parameters={"direction": "down", "change_pct": 3.0},
        )
        status_by_target = {
            "600519": "skipped",
            "000858": "degraded",
            "300750": "failed",
        }

        async def _evaluate(rule, _monitor, **_kwargs):
            status = status_by_target[rule.stock_code]
            return {
                "rule_id": self.service._runtime_rule_id(rule),
                "record_status": status,
                "triggered": False,
                "observed_value": None,
                "threshold": self.service._threshold_for_rule(rule),
                "data_source": self.service._data_source_for_rule(rule),
                "data_timestamp": None,
                "reason": f"{status} test",
                "message": f"{status} test",
            }

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=self._notifier())
        with patch.object(self.service, "_evaluate_rule", new=_evaluate):
            first = worker.run_once()
            second = worker.run_once()

        self.assertEqual(first["recorded"], 3)
        self.assertEqual(second["recorded"], 3)
        for status in ("skipped", "degraded", "failed"):
            self.assertEqual(len(self._triggers(status=status)), 2)

    def test_technical_indicator_insufficient_data_writes_degraded_trigger(self) -> None:
        rule = self._create_rule(
            name="MA insufficient",
            target="600519",
            alert_type="ma_price_cross",
            parameters={"window": 20, "direction": "above"},
        )
        manager = MagicMock()
        manager.get_daily_data.return_value = (
            pd.DataFrame({
                "date": [date(2026, 5, 13), date(2026, 5, 14), date(2026, 5, 15)],
                "close": [10, 9, 12],
            }),
            "unit-test",
        )
        notifier = self._notifier()

        async def _run_inline(func, *args, **kwargs):
            return func(*args, **kwargs)

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)
        with patch("data_provider.DataFetcherManager", return_value=manager), \
             patch("src.services.alert_service.asyncio.to_thread", new=_run_inline):
            stats = worker.run_once()

        self.assertEqual(stats["degraded"], 1)
        triggers = self._triggers(rule_id=rule["id"], status="degraded")
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["target"], "600519")
        self.assertIn("insufficient data: need 21 bars, got 3", triggers[0]["diagnostics"])
        manager.get_daily_data.assert_called_once_with("600519", days=63)
        notifier.send_with_results.assert_not_called()

    def test_technical_indicator_fetch_exception_writes_failed_trigger(self) -> None:
        self._create_rule(
            name="MA",
            target="600519",
            alert_type="ma_price_cross",
            parameters={"window": 2, "direction": "above"},
        )
        manager = MagicMock()
        manager.get_daily_data.side_effect = RuntimeError("token=secret-token data fetch failed")
        notifier = self._notifier()

        async def _run_inline(func, *args, **kwargs):
            return func(*args, **kwargs)

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)
        with patch("data_provider.DataFetcherManager", return_value=manager), \
             patch("src.services.alert_service.asyncio.to_thread", new=_run_inline):
            stats = worker.run_once()

        self.assertEqual(stats["failed"], 1)
        failed = self._triggers(status="failed")
        self.assertEqual(len(failed), 1)
        self.assertNotIn("secret-token", failed[0]["diagnostics"])
        notifier.send_with_results.assert_not_called()

    def test_unsupported_persisted_rule_is_skipped_without_crashing_worker(self) -> None:
        self.service.repo.create_rule({
            "name": "Future rule",
            "target_scope": "single_symbol",
            "target": "600519",
            "alert_type": "future_indicator",
            "parameters": "{}",
            "severity": "warning",
            "enabled": True,
            "source": "api",
        })

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service)
        stats = worker.run_once()

        self.assertEqual(stats["loaded"], 0)
        self.assertEqual(stats["evaluated"], 0)
        self.assertEqual(self._triggers(), [])

    def test_market_light_rule_triggers_with_market_payload_and_deduplicates_trade_date(self) -> None:
        rule = self._create_rule(
            name="Market risk-off",
            target_scope="market",
            target="cn",
            alert_type="market_light_status",
            parameters={"statuses": ["red", "yellow"]},
        )
        snapshot = {
            "region": "cn",
            "trade_date": "2026-03-07",
            "status": "red",
            "score": 35,
            "label": "偏防守",
            "temperature_label": "偏弱",
            "reasons": ["test"],
            "guidance": "test",
            "dimensions": {
                "breadth": {"score": 20, "available": True},
                "index": {"score": 30, "available": True},
                "limit": {"score": 10, "available": True},
            },
            "data_quality": "ok",
        }
        notifier = self._notifier()
        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)

        with patch("src.services.market_light_alerts.build_current_snapshot", return_value=snapshot):
            first = worker.run_once()
            second = worker.run_once()

        self.assertEqual(first["triggered"], 1)
        self.assertEqual(first["recorded"], 1)
        self.assertEqual(second["triggered"], 1)
        self.assertEqual(second["recorded"], 0)
        notifier.send_with_results.assert_called_once()
        self.assertEqual(notifier.send_with_results.call_args.kwargs["route_type"], "alert")
        triggers = self._triggers(rule_id=rule["id"], status="triggered")
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["target"], "cn")
        self.assertEqual(triggers[0]["observed_value"], 35.0)
        self.assertEqual(triggers[0]["data_source"], "market_light")
        self.assertEqual(triggers[0]["data_timestamp"], "2026-03-07T00:00:00")

    def test_market_light_rule_skips_non_trading_day_when_check_enabled(self) -> None:
        self._create_rule(
            name="Market risk-off",
            target_scope="market",
            target="cn",
            alert_type="market_light_status",
            parameters={"statuses": ["red"]},
        )
        config = SimpleNamespace(
            agent_event_monitor_enabled=True,
            agent_event_alert_rules_json="",
            trading_day_check_enabled=True,
        )
        worker = AlertWorker(config_provider=lambda: config, service=self.service)

        with patch("src.services.market_light_alerts.get_open_markets_today", return_value=set()), patch(
            "src.services.market_light_alerts.build_current_snapshot"
        ) as build_snapshot:
            stats = worker.run_once()

        self.assertEqual(stats["skipped"], 1)
        build_snapshot.assert_not_called()
        triggers = self._triggers(status="skipped")
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["target"], "cn")
        self.assertEqual(triggers[0]["data_source"], "market_light")

    def test_single_rule_failure_does_not_block_other_rules(self) -> None:
        self._create_rule(target="600519")
        self._create_rule(
            name="CATL drop",
            target="300750",
            alert_type="price_change_percent",
            parameters={"direction": "down", "change_pct": 3.0},
        )
        notifier = self._notifier()

        async def _quote(_monitor, stock_code):
            if stock_code == "600519":
                raise RuntimeError("token=secret-token failed at https://example.com/webhook")
            return {"pct_chg": "-3.25%"}

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)
        with patch("src.agent.events.EventMonitor._get_realtime_quote", new=_quote):
            stats = worker.run_once()

        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["triggered"], 1)
        failed = self._triggers(status="failed")
        self.assertEqual(len(failed), 1)
        self.assertNotIn("secret-token", failed[0]["diagnostics"])
        self.assertNotIn("example.com/webhook", failed[0]["diagnostics"])
        self.assertEqual(len(self._triggers(status="triggered")), 1)

    def test_notification_failure_does_not_block_other_rules(self) -> None:
        self._create_rule(target="600519")
        self._create_rule(
            name="CATL drop",
            target="300750",
            alert_type="price_change_percent",
            parameters={"direction": "down", "change_pct": 3.0},
        )
        notifier = self._notifier(RuntimeError("webhook secret failed"), self._dispatch_result(True))

        async def _quote(_monitor, stock_code):
            if stock_code == "600519":
                return SimpleNamespace(price=1810.0)
            return {"pct_chg": "-3.25%"}

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)
        with patch("src.agent.events.EventMonitor._get_realtime_quote", new=_quote):
            stats = worker.run_once()

        self.assertEqual(stats["triggered"], 2)
        self.assertEqual(stats["recorded"], 2)
        self.assertEqual(stats["notified"], 1)
        self.assertEqual(len(self._triggers(status="triggered")), 2)
        self.assertEqual(notifier.send_with_results.call_count, 2)

    def test_notification_dispatch_results_are_recorded_and_success_updates_cooldown(self) -> None:
        rule = self._create_rule(target="600519", cooldown_policy={"cooldown_seconds": 60})

        class FakeNotifier:
            def send_with_results(self, *_args, **_kwargs):
                return NotificationDispatchResult(
                    dispatched=True,
                    success=True,
                    status="partial_failed",
                    channel_results=[
                        ChannelAttemptResult(channel="wechat", success=False, error_code="send_failed", retryable=True),
                        ChannelAttemptResult(channel="custom", success=True, latency_ms=12),
                    ],
                )

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=FakeNotifier())
        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            stats = worker.run_once()

        self.assertEqual(stats["notified"], 1)
        triggers = self._triggers(rule_id=rule["id"], status="triggered")
        self.assertEqual(len(triggers), 1)
        notifications = self._notifications(trigger_id=triggers[0]["id"])
        by_channel = {item["channel"]: item for item in notifications}
        self.assertEqual(set(by_channel), {"wechat", "custom"})
        self.assertFalse(by_channel["wechat"]["success"])
        self.assertTrue(by_channel["custom"]["success"])
        cooldown = self.service.repo.get_rule_cooldown_summary(
            rule_id=rule["id"],
            target="600519",
            severity="warning",
        )
        self.assertIsNotNone(cooldown)

    def test_noise_suppression_records_synthetic_attempt_without_upserting_cooldown(self) -> None:
        rule = self._create_rule(target="600519", cooldown_policy={"cooldown_seconds": 60})

        class FakeNotifier:
            def send_with_results(self, *_args, **_kwargs):
                return NotificationDispatchResult(
                    dispatched=False,
                    success=False,
                    status="noise_suppressed",
                    message="cooldown: duplicated static notification",
                )

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=FakeNotifier())
        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            stats = worker.run_once()

        self.assertEqual(stats["notified"], 0)
        triggers = self._triggers(rule_id=rule["id"], status="triggered")
        self.assertEqual(len(triggers), 1)
        notifications = self._notifications(trigger_id=triggers[0]["id"])
        self.assertEqual(len(notifications), 1)
        self.assertEqual(notifications[0]["channel"], "__noise_suppressed__")
        self.assertEqual(notifications[0]["error_code"], "noise_suppressed")
        cooldown = self.service.repo.get_rule_cooldown_summary(
            rule_id=rule["id"],
            target="600519",
            severity="warning",
        )
        self.assertIsNone(cooldown)

    def test_no_channel_and_all_failed_do_not_upsert_cooldown(self) -> None:
        rule = self._create_rule(target="600519", cooldown_policy={"cooldown_seconds": 60})
        dispatches = [
            NotificationDispatchResult(dispatched=False, success=False, status="no_channel", message="no channel"),
            NotificationDispatchResult(
                dispatched=True,
                success=False,
                status="all_failed",
                channel_results=[ChannelAttemptResult(channel="wechat", success=False, error_code="send_failed")],
            ),
        ]

        class FakeNotifier:
            def send_with_results(self, *_args, **_kwargs):
                return dispatches.pop(0)

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=FakeNotifier())
        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            first = worker.run_once()
            second = worker.run_once()

        self.assertEqual(first["notified"], 0)
        self.assertEqual(second["notified"], 0)
        channels = {item["channel"] for item in self._notifications()}
        self.assertEqual(channels, {"__no_channel__", "wechat"})
        cooldown = self.service.repo.get_rule_cooldown_summary(
            rule_id=rule["id"],
            target="600519",
            severity="warning",
        )
        self.assertIsNone(cooldown)

    def test_trigger_record_failure_does_not_block_other_rules(self) -> None:
        self._create_rule(target="600519")
        self._create_rule(
            name="CATL drop",
            target="300750",
            alert_type="price_change_percent",
            parameters={"direction": "down", "change_pct": 3.0},
        )
        notifier = self._notifier()
        original_create_trigger = self.service.repo.create_trigger

        def _create_trigger(fields):
            if fields["target"] == "600519":
                raise RuntimeError("database locked")
            return original_create_trigger(fields)

        async def _quote(_monitor, stock_code):
            if stock_code == "600519":
                return SimpleNamespace(price=1810.0)
            return {"pct_chg": "-3.25%"}

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)
        with patch.object(self.service.repo, "create_trigger", side_effect=_create_trigger), \
             patch("src.agent.events.EventMonitor._get_realtime_quote", new=_quote):
            stats = worker.run_once()

        self.assertEqual(stats["triggered"], 2)
        self.assertEqual(stats["recorded"], 1)
        self.assertEqual(stats["notified"], 2)
        triggers = self._triggers(status="triggered")
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["target"], "300750")

    def test_db_cooldown_suppresses_duplicate_notifications_but_expires(self) -> None:
        self._create_rule(target="600519", cooldown_policy={"cooldown_seconds": 60})
        notifier = self._notifier()
        now = {"value": 1000.0}

        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            notifier=notifier,
            now_provider=lambda: now["value"],
            fingerprint_ttl_seconds=60,
        )
        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            worker.run_once()
            now["value"] += 30
            worker.run_once()
            now["value"] += 61
            worker.run_once()

        self.assertEqual(notifier.send_with_results.call_count, 2)
        self.assertEqual(len(self._triggers(status="triggered")), 3)
        cooldown_attempts = self._notifications(channel="__cooldown__")
        self.assertEqual(len(cooldown_attempts), 1)
        self.assertEqual(cooldown_attempts[0]["error_code"], "cooldown_active")

    def test_db_cooldown_read_failure_uses_fingerprint_fallback(self) -> None:
        self._create_rule(target="600519", cooldown_policy={"cooldown_seconds": 60})
        notifier = self._notifier()
        now = {"value": 1000.0}

        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            notifier=notifier,
            now_provider=lambda: now["value"],
            fingerprint_ttl_seconds=86400,
        )
        with patch.object(
            self.service.repo,
            "get_active_cooldown",
            side_effect=RuntimeError("database locked token=secret-token"),
        ), patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            first = worker.run_once()
            now["value"] += 10
            second = worker.run_once()
            now["value"] += 61
            third = worker.run_once()

        self.assertEqual(first["notified"], 1)
        self.assertEqual(second["cooldown_suppressed"], 1)
        self.assertEqual(third["notified"], 1)
        self.assertEqual(notifier.send_with_results.call_count, 2)
        self.assertEqual(len(self._triggers(status="triggered")), 3)
        suppressed_attempts = self._notifications(channel="__cooldown_read_failed__")
        self.assertEqual(len(suppressed_attempts), 1)
        self.assertEqual(suppressed_attempts[0]["error_code"], "cooldown_read_failed")
        self.assertNotIn("secret-token", suppressed_attempts[0]["diagnostics"] or "")

    def test_failed_db_notification_does_not_start_read_failure_fallback_window(self) -> None:
        self._create_rule(target="600519", cooldown_policy={"cooldown_seconds": 60})
        notifier = self._notifier(self._dispatch_result(False), self._dispatch_result(True))
        now = {"value": 1000.0}

        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            notifier=notifier,
            now_provider=lambda: now["value"],
            fingerprint_ttl_seconds=60,
        )
        with patch.object(
            self.service.repo,
            "get_active_cooldown",
            side_effect=RuntimeError("database locked"),
        ), patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            first = worker.run_once()
            now["value"] += 10
            second = worker.run_once()
            now["value"] += 10
            third = worker.run_once()

        self.assertEqual(first["notified"], 0)
        self.assertEqual(second["notified"], 1)
        self.assertEqual(third["cooldown_suppressed"], 1)
        self.assertEqual(notifier.send_with_results.call_count, 2)
        self.assertEqual(len(self._notifications(channel="__cooldown_read_failed__")), 1)

    def test_db_rule_with_cooldown_zero_is_not_suppressed_by_fingerprint(self) -> None:
        self._create_rule(target="600519", cooldown_policy={"cooldown_seconds": 0})
        notifier = self._notifier()
        now = {"value": 1000.0}

        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            notifier=notifier,
            now_provider=lambda: now["value"],
            fingerprint_ttl_seconds=60,
        )
        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            worker.run_once()
            now["value"] += 10
            worker.run_once()

        self.assertEqual(notifier.send_with_results.call_count, 2)
        self.assertEqual(len(self._triggers(status="triggered")), 2)
        self.assertEqual(self._notifications(channel="__cooldown__"), [])

    def test_legacy_rule_still_uses_fingerprint_suppression(self) -> None:
        raw_rules = '[{"stock_code":"600519","alert_type":"price_cross","direction":"above","price":1800}]'
        notifier = self._notifier()
        now = {"value": 1000.0}

        worker = AlertWorker(
            config_provider=lambda: self._config(raw_rules),
            service=self.service,
            notifier=notifier,
            now_provider=lambda: now["value"],
            fingerprint_ttl_seconds=60,
        )
        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            worker.run_once()
            now["value"] += 10
            worker.run_once()
            now["value"] += 61
            worker.run_once()

        self.assertEqual(notifier.send_with_results.call_count, 2)
        self.assertEqual(len(self._triggers(status="triggered")), 3)

    def test_failed_db_notification_attempts_do_not_start_cooldown_window(self) -> None:
        self._create_rule(target="600519")
        notifier = self._notifier(
            self._dispatch_result(False),
            RuntimeError("temporary webhook failure"),
            self._dispatch_result(True),
        )
        now = {"value": 1000.0}

        worker = AlertWorker(
            config_provider=lambda: self._config(),
            service=self.service,
            notifier=notifier,
            now_provider=lambda: now["value"],
            fingerprint_ttl_seconds=60,
        )
        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1810.0)),
        ):
            first = worker.run_once()
            now["value"] += 10
            second = worker.run_once()
            now["value"] += 10
            third = worker.run_once()
            now["value"] += 10
            fourth = worker.run_once()

        self.assertEqual(first["notified"], 0)
        self.assertEqual(second["notified"], 0)
        self.assertEqual(third["notified"], 1)
        self.assertEqual(fourth["notified"], 0)
        self.assertEqual(notifier.send_with_results.call_count, 3)
        self.assertEqual(len(self._triggers(status="triggered")), 4)

    def test_p6_watchlist_expands_to_child_keys_for_db_cooldown_fallback(self) -> None:
        self._create_rule(
            name="Watchlist",
            target_scope="watchlist",
            target="default",
            alert_type="price_cross",
            parameters={"direction": "above", "price": 10},
            cooldown_policy={"cooldown_seconds": 60},
        )
        notifier = self._notifier()
        config = self._config()
        config.stock_list = ["600519", "000001"]
        now = {"value": 1000.0}

        async def _quote(_monitor, _stock_code):
            return SimpleNamespace(price=11.0)

        worker = AlertWorker(
            config_provider=lambda: config,
            service=self.service,
            notifier=notifier,
            now_provider=lambda: now["value"],
            fingerprint_ttl_seconds=86400,
        )
        with patch.object(
            self.service.repo,
            "get_active_cooldown",
            side_effect=RuntimeError("database locked"),
        ), patch("src.agent.events.EventMonitor._get_realtime_quote", new=_quote):
            first = worker.run_once()
            now["value"] += 10
            second = worker.run_once()

        self.assertEqual(first["loaded"], 2)
        self.assertEqual(first["notified"], 2)
        self.assertEqual(second["cooldown_suppressed"], 2)
        self.assertEqual(notifier.send_with_results.call_count, 2)
        targets = {item["target"] for item in self._triggers(status="triggered")}
        self.assertEqual(targets, {"600519", "000001"})

    def test_p6_empty_watchlist_writes_skipped_trigger(self) -> None:
        self._create_rule(
            name="Watchlist",
            target_scope="watchlist",
            target="default",
            alert_type="price_cross",
            parameters={"direction": "above", "price": 10},
        )
        config = self._config()
        config.stock_list = []
        worker = AlertWorker(config_provider=lambda: config, service=self.service, notifier=self._notifier())

        stats = worker.run_once()

        self.assertEqual(stats["skipped"], 1)
        triggers = self._triggers(status="skipped")
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["target"], "watchlist:default")
        self.assertIn("No watchlist targets", triggers[0]["diagnostics"])

    def test_p6_overflow_payload_is_dry_run_only_and_worker_does_not_write_degraded_history(self) -> None:
        rule = self._create_rule(
            name="Large watchlist",
            target_scope="watchlist",
            target="default",
            alert_type="price_cross",
            parameters={"direction": "above", "price": 10},
        )
        row = self.service.repo.get_rule(rule["id"])
        config = self._config()
        config.stock_list = [f"{index:06d}" for index in range(1, 102)]

        dry_run_payloads = self.service.build_runtime_payloads(row, config=config)
        worker_payloads = self.service.build_runtime_payloads(row, config=config, include_overflow_payload=False)

        self.assertEqual(len(dry_run_payloads), 101)
        self.assertTrue(dry_run_payloads[-1].effective_target.endswith(":overflow"))
        self.assertEqual(len(worker_payloads), 100)
        self.assertFalse(any(payload.effective_target.endswith(":overflow") for payload in worker_payloads))

        async def _not_triggered(rule_obj, *_args, **_kwargs):
            return {
                "rule_id": self.service._runtime_rule_id(rule_obj),
                "status": "not_triggered",
                "record_status": None,
                "triggered": False,
                "observed_value": 9.0,
                "threshold": 10.0,
                "data_source": "realtime_quote",
                "data_timestamp": None,
                "reason": "below threshold",
                "message": "below threshold",
            }

        worker = AlertWorker(config_provider=lambda: config, service=self.service, notifier=self._notifier())
        with patch.object(self.service, "_evaluate_rule", new=_not_triggered):
            stats = worker.run_once()

        self.assertEqual(stats["loaded"], 100)
        self.assertEqual(stats["degraded"], 0)
        self.assertEqual(self._triggers(status="degraded"), [])

    def test_p6_portfolio_account_risk_uses_account_effective_target_and_diagnostics(self) -> None:
        rule = self._create_rule(
            name="Portfolio risk",
            target_scope="portfolio_account",
            target="all",
            alert_type="portfolio_concentration",
            parameters={},
        )
        notifier = self._notifier()

        async def _evaluate_portfolio(rule_obj, *_args, **_kwargs):
            return {
                "rule_id": self.service._runtime_rule_id(rule_obj),
                "status": "triggered",
                "record_status": "triggered",
                "triggered": True,
                "observed_value": 42.0,
                "threshold": 35.0,
                "data_source": "portfolio_risk",
                "data_timestamp": None,
                "reason": "account all concentration top weight 42.00%",
                "message": "account all concentration top weight 42.00%",
                "diagnostics": '{"account_id":"all","currency":"CNY","as_of":"2026-05-20"}',
            }

        worker = AlertWorker(config_provider=lambda: self._config(), service=self.service, notifier=notifier)
        with patch.object(self.service, "_evaluate_rule", new=_evaluate_portfolio):
            stats = worker.run_once()

        self.assertEqual(stats["triggered"], 1)
        triggers = self._triggers(rule_id=rule["id"], status="triggered")
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["target"], "account:all")
        self.assertIn("account_id", triggers[0]["diagnostics"])


if __name__ == "__main__":
    unittest.main()
