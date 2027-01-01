# -*- coding: utf-8 -*-
"""Unit tests for P6 portfolio alert helpers."""

from __future__ import annotations

import json
import unittest
from datetime import date

from src.services.portfolio_alerts import (
    PortfolioRiskAlert,
    aggregate_dry_run_results,
    evaluate_portfolio_risk_alert,
    expand_symbol_targets,
    normalize_portfolio_alert_parameters,
)
from src.services.portfolio_risk_service import PortfolioRiskService


class FakeRiskService:
    def __init__(self, report):
        self.report = report
        self.calls = []

    def get_risk_report(self, **kwargs):
        self.calls.append(kwargs)
        return self.report


class FakePortfolioService:
    def __init__(self, *, snapshot=None, accounts=None):
        self.snapshot = snapshot or {}
        self.accounts = accounts or []

    def get_portfolio_snapshot(self, **_kwargs):
        return self.snapshot

    def list_accounts(self, include_inactive=False):
        return self.accounts


def _risk_rule(alert_type: str, *, target="1", parameters=None) -> PortfolioRiskAlert:
    return PortfolioRiskAlert(
        target_scope="portfolio_account",
        target=target,
        alert_type=alert_type,
        parameters=parameters or {},
        metadata={"persisted_rule_id": 7, "effective_target": f"account:{target}"},
    )


def _risk_report():
    return {
        "as_of": "2026-05-20",
        "account_id": 1,
        "currency": "USD",
        "thresholds": {
            "concentration_alert_pct": 35.0,
            "drawdown_alert_pct": 10.0,
            "stop_loss_alert_pct": 10.0,
            "stop_loss_near_ratio": 0.8,
        },
        "stop_loss": {
            "near_alert": True,
            "triggered_count": 1,
            "near_count": 2,
            "items": [
                {"account_id": 1, "symbol": "AAPL", "loss_pct": 12.0, "is_triggered": True},
                {"account_id": 1, "symbol": "MSFT", "loss_pct": 8.5, "is_triggered": False},
            ],
        },
        "concentration": {
            "top_weight_pct": 42.5,
            "alert": True,
            "total_market_value": 10000.0,
            "top_positions": [{"symbol": "AAPL", "weight_pct": 42.5}],
        },
        "drawdown": {
            "series_points": 5,
            "current_drawdown_pct": 5.0,
            "max_drawdown_pct": 20.0,
            "alert": True,
            "fx_stale": True,
        },
    }


class PortfolioAlertsTestCase(unittest.TestCase):
    def test_normalizes_stop_loss_mode(self) -> None:
        self.assertEqual(normalize_portfolio_alert_parameters("portfolio_stop_loss", {}), {"mode": "near"})
        self.assertEqual(
            normalize_portfolio_alert_parameters("portfolio_stop_loss", {"mode": "breach"}),
            {"mode": "breach"},
        )
        with self.assertRaisesRegex(ValueError, "near or breach"):
            normalize_portfolio_alert_parameters("portfolio_stop_loss", {"mode": "bad"})

    def test_stop_loss_precision_in_alert_modes(self) -> None:
        report = _risk_report()
        for price, breached in [(9.292, False), (9.09, True)]:
            position = {"symbol": "AAPL", "avg_cost": 10.10, "last_price": price}
            snapshot = {"accounts": [{"account_id": 1, "positions": [position]}]}
            report["stop_loss"] = PortfolioRiskService._build_stop_loss(snapshot, report["thresholds"])
            for mode, expected in [("near", True), ("breach", breached)]:
                with self.subTest(price=price, mode=mode):
                    result = evaluate_portfolio_risk_alert(
                        _risk_rule("portfolio_stop_loss", parameters={"mode": mode}),
                        risk_service=FakeRiskService(report),
                    )
                    self.assertEqual(result["triggered"], expected)

    def test_truncated_breach_with_equal_display_losses(self) -> None:
        report = _risk_report()
        report["thresholds"].update(stop_loss_alert_pct=8.0, stop_loss_near_ratio=0.99999875)
        positions = [
            {"symbol": f"A{i:02d}", "avg_cost": 100, "last_price": 92.00001} for i in range(20)
        ]
        positions.append({"symbol": "Z", "avg_cost": 100, "last_price": 92})
        snapshot = {"accounts": [{"account_id": 1, "positions": positions}]}
        stop_loss = PortfolioRiskService._build_stop_loss(snapshot, report["thresholds"])
        report["stop_loss"] = stop_loss
        self.assertEqual(stop_loss["near_count"], 21)
        self.assertEqual(stop_loss["triggered_count"], 1)
        self.assertEqual(len(stop_loss["items"]), 20)
        for mode, count in [("breach", 1), ("near", 21)]:
            with self.subTest(mode=mode):
                result = evaluate_portfolio_risk_alert(
                    _risk_rule("portfolio_stop_loss", parameters={"mode": mode}),
                    risk_service=FakeRiskService(report),
                )
                self.assertTrue(result["triggered"])
                self.assertIn(f"{count} affected symbols", result["message"])
                self.assertEqual(json.loads(result["diagnostics"])["top_affected_symbols"][0], "Z")

    def test_tiny_positive_stop_loss_does_not_trigger_for_gains(self) -> None:
        report = _risk_report()
        report["thresholds"].update(stop_loss_alert_pct=1e-12)
        for price in (110.0, 100.0, 99.9999999999995):
            position = {"symbol": "AAPL", "avg_cost": 100, "last_price": price}
            snapshot = {"accounts": [{"account_id": 1, "positions": [position]}]}
            report["stop_loss"] = PortfolioRiskService._build_stop_loss(snapshot, report["thresholds"])
            for mode in ("near", "breach"):
                with self.subTest(price=price, mode=mode):
                    result = evaluate_portfolio_risk_alert(
                        _risk_rule("portfolio_stop_loss", parameters={"mode": mode}),
                        risk_service=FakeRiskService(report),
                    )
                    self.assertFalse(result["triggered"])

    def test_stop_loss_near_and_breach_are_account_level_triggers(self) -> None:
        report = _risk_report()
        risk_service = FakeRiskService(report)

        near = evaluate_portfolio_risk_alert(
            _risk_rule("portfolio_stop_loss", parameters={"mode": "near"}),
            risk_service=risk_service,
        )
        breach = evaluate_portfolio_risk_alert(
            _risk_rule("portfolio_stop_loss", parameters={"mode": "breach"}),
            risk_service=FakeRiskService(report),
        )

        self.assertTrue(near["triggered"])
        self.assertEqual(near["observed_value"], 12.0)
        self.assertIn("2 affected symbols", near["message"])
        self.assertTrue(breach["triggered"])
        self.assertIn("1 affected symbols", breach["message"])
        diagnostics = json.loads(near["diagnostics"])
        self.assertEqual(diagnostics["account_id"], 1)
        self.assertEqual(diagnostics["currency"], "USD")
        self.assertEqual(diagnostics["as_of"], "2026-05-20")
        self.assertEqual(diagnostics["top_affected_symbols"], ["AAPL", "MSFT"])

    def test_concentration_uses_top_weight_pct(self) -> None:
        result = evaluate_portfolio_risk_alert(
            _risk_rule("portfolio_concentration"),
            risk_service=FakeRiskService(_risk_report()),
        )

        self.assertTrue(result["triggered"])
        self.assertEqual(result["observed_value"], 42.5)
        self.assertEqual(result["threshold"], 35.0)

    def test_drawdown_uses_risk_report_alert_and_max_drawdown(self) -> None:
        result = evaluate_portfolio_risk_alert(
            _risk_rule("portfolio_drawdown"),
            risk_service=FakeRiskService(_risk_report()),
        )

        self.assertTrue(result["triggered"])
        self.assertEqual(result["observed_value"], 20.0)
        diagnostics = json.loads(result["diagnostics"])
        self.assertEqual(diagnostics["current_drawdown_pct"], 5.0)
        self.assertEqual(diagnostics["max_drawdown_pct"], 20.0)
        self.assertTrue(diagnostics["fx_stale"])

    def test_price_stale_respects_fresh_prior_session_close(self) -> None:
        snapshot = {
            "as_of": "2026-01-11",
            "accounts": [{"account_id": 1, "positions": [{
                "symbol": "AAPL", "price_source": "history_close", "price_date": "2026-01-09",
                "price_stale": False, "price_available": True,
            }]}],
        }
        result = evaluate_portfolio_risk_alert(
            _risk_rule("portfolio_price_stale"), portfolio_service=FakePortfolioService(snapshot=snapshot),
        )
        self.assertFalse(result["triggered"])
        self.assertEqual(result["observed_value"], 0)

    def test_price_stale_triggers_on_stale_or_missing_position_price(self) -> None:
        snapshot = {
            "as_of": "2026-05-20",
            "currency": "CNY",
            "fx_stale": False,
            "accounts": [
                {
                    "account_id": 3,
                    "positions": [
                        {"symbol": "600519", "price_stale": True, "price_available": True},
                        {"symbol": "000001", "price_stale": True, "price_available": False},
                    ],
                }
            ],
        }
        result = evaluate_portfolio_risk_alert(
            _risk_rule("portfolio_price_stale", target="3"),
            portfolio_service=FakePortfolioService(snapshot=snapshot),
        )

        self.assertTrue(result["triggered"])
        self.assertEqual(result["observed_value"], 2.0)
        diagnostics = json.loads(result["diagnostics"])
        self.assertEqual(diagnostics["account_id"], 3)
        self.assertTrue(diagnostics["price_stale"])
        self.assertFalse(diagnostics["data_available"])
        self.assertEqual(diagnostics["top_affected_symbols"], ["600519", "000001"])

    def test_portfolio_holdings_expansion_deduplicates_symbols_and_caps(self) -> None:
        snapshot = {
            "accounts": [
                {"positions": [{"symbol": "aapl", "quantity": 2}, {"symbol": "AAPL", "quantity": 1}]},
                {"positions": [{"symbol": "hk00700", "quantity": 3}, {"symbol": "ZERO", "quantity": 0}]},
            ]
        }

        targets, overflow = expand_symbol_targets(
            target_scope="portfolio_holdings",
            target="all",
            config=None,
            portfolio_service=FakePortfolioService(snapshot=snapshot),
        )

        self.assertEqual([item.symbol for item in targets], ["AAPL", "HK00700"])
        self.assertEqual(overflow, 0)

    def test_portfolio_holdings_expansion_preserves_exchange_identity_and_dedupes_equivalent_formats(self) -> None:
        snapshot = {
            "accounts": [
                {
                    "positions": [
                        {"symbol": "SH000001", "quantity": 2},
                        {"symbol": "000001.SH", "quantity": 2},
                        {"symbol": "SZ000001", "quantity": 1},
                        {"symbol": "000001.SZ", "quantity": 1},
                        {"symbol": "000001", "quantity": 3},
                        {"symbol": "600519.SH", "quantity": 4},
                        {"symbol": "SH600519", "quantity": 4},
                    ]
                },
            ]
        }

        targets, overflow = expand_symbol_targets(
            target_scope="portfolio_holdings",
            target="all",
            config=None,
            portfolio_service=FakePortfolioService(snapshot=snapshot),
        )

        self.assertEqual([item.symbol for item in targets], ["SH000001", "SZ000001", "000001", "SH600519"])
        self.assertEqual(overflow, 0)

    def test_watchlist_expansion_refreshes_stock_list(self) -> None:
        class Config:
            stock_list = ["600519", "600519", "aapl"]

            def __init__(self):
                self.refreshed = False

            def refresh_stock_list(self):
                self.refreshed = True
                self.stock_list = ["000001", "000001", "hk00700"]

        config = Config()
        targets, overflow = expand_symbol_targets(
            target_scope="watchlist",
            target="default",
            config=config,
        )

        self.assertTrue(config.refreshed)
        self.assertEqual([item.symbol for item in targets], ["000001", "HK00700"])
        self.assertEqual(overflow, 0)

    def test_aggregate_dry_run_results_exposes_failed_count_when_truncated(self) -> None:
        results = [
            {
                "target": f"600{idx:03d}",
                "display_target": f"自选股 - 600{idx:03d}",
                "status": "triggered",
                "record_status": "triggered",
                "triggered": True,
                "observed_value": 20.0 + idx,
                "threshold": 10.0,
                "message": "triggered",
            }
            for idx in range(20)
        ]
        results.append(
            {
                "target": "600999",
                "display_target": "自选股 - 600999",
                "status": "evaluation_error",
                "record_status": "failed",
                "triggered": False,
                "observed_value": None,
                "threshold": 10.0,
                "message": "quote backend failed",
            }
        )

        aggregated = aggregate_dry_run_results(11, "watchlist", results)

        self.assertEqual(aggregated["status"], "triggered")
        self.assertTrue(aggregated["triggered"])
        self.assertEqual(aggregated["evaluated_count"], 21)
        self.assertEqual(aggregated["triggered_count"], 20)
        self.assertEqual(aggregated["degraded_count"], 0)
        self.assertEqual(aggregated["skipped_count"], 0)
        self.assertEqual(aggregated["failed_count"], 1)
        self.assertEqual(len(aggregated["target_results"]), 20)
        self.assertTrue(all(item["triggered"] for item in aggregated["target_results"]))
        self.assertIn("1 failed", aggregated["message"])

    def test_aggregate_dry_run_results_counts_evaluation_error_without_failed_record_status(self) -> None:
        aggregated = aggregate_dry_run_results(
            12,
            "watchlist",
            [
                {
                    "target": "600519",
                    "display_target": "自选股 - 600519",
                    "status": "triggered",
                    "record_status": "triggered",
                    "triggered": True,
                    "observed_value": 1805.0,
                    "threshold": 1800.0,
                    "message": "triggered",
                },
                {
                    "target": "000001",
                    "display_target": "自选股 - 000001",
                    "status": "evaluation_error",
                    "record_status": None,
                    "triggered": False,
                    "observed_value": None,
                    "threshold": 10.0,
                    "message": "unexpected error",
                },
            ],
        )

        self.assertEqual(aggregated["failed_count"], 1)
        self.assertEqual(aggregated["evaluated_count"], 2)
        self.assertEqual(aggregated["triggered_count"], 1)

    def test_aggregate_dry_run_results_empty_sets_zero_failed_count(self) -> None:
        aggregated = aggregate_dry_run_results(13, "watchlist", [])

        self.assertEqual(aggregated["status"], "evaluation_error")
        self.assertFalse(aggregated["triggered"])
        self.assertEqual(aggregated["evaluated_count"], 0)
        self.assertEqual(aggregated["failed_count"], 0)

    def test_missing_price_does_not_trigger_stop_loss_alert_via_risk_service(self) -> None:
        from src.services.portfolio_risk_service import PortfolioRiskService

        snapshot = {
            "as_of": "2026-05-20",
            "currency": "CNY",
            "total_market_value": 0.0,
            "accounts": [
                {
                    "account_id": 1,
                    "positions": [
                        {
                            "symbol": "600519",
                            "avg_cost": 1500.0,
                            "last_price": 0.0,
                            "price_available": False,
                            "price_stale": True,
                            "price_source": "missing",
                        }
                    ],
                }
            ],
        }
        thresholds = {"stop_loss_alert_pct": 10.0, "stop_loss_near_ratio": 0.8}
        stop_loss = PortfolioRiskService._build_stop_loss(snapshot, thresholds)
        report = {
            "as_of": "2026-05-20",
            "account_id": 1,
            "currency": "CNY",
            "thresholds": thresholds,
            "stop_loss": stop_loss,
            "drawdown": {"fx_stale": False},
        }
        for mode in ("near", "breach"):
            stop_alert = evaluate_portfolio_risk_alert(
                _risk_rule("portfolio_stop_loss", parameters={"mode": mode}),
                risk_service=FakeRiskService(report),
            )
            self.assertFalse(stop_alert["triggered"])
            self.assertEqual(stop_alert["record_status"], "degraded")
            self.assertIsNone(stop_alert["observed_value"])
            diagnostics = json.loads(stop_alert["diagnostics"])
            self.assertFalse(diagnostics["data_available"])
            self.assertTrue(diagnostics["price_stale"])
            self.assertEqual(diagnostics["evaluated_count"], 0)
            self.assertEqual(diagnostics["unavailable_count"], 1)
            self.assertEqual(diagnostics["top_affected_symbols"], ["600519"])

        stale_alert = evaluate_portfolio_risk_alert(
            _risk_rule("portfolio_price_stale"),
            portfolio_service=FakePortfolioService(snapshot=snapshot),
        )
        self.assertTrue(stale_alert["triggered"])

        from src.services.alert_service import AlertService
        from src.services.alert_worker import WRITABLE_TRIGGER_STATUSES

        payload = _risk_rule("portfolio_stop_loss", parameters={"mode": "breach"})
        from src.services.portfolio_alerts import make_portfolio_risk_payload

        runtime_payload = make_portfolio_risk_payload(
            parent_key="db:7",
            data={"target_scope": "portfolio_account", "target": "1", "alert_type": "portfolio_stop_loss", "parameters": {"mode": "breach"}, "id": 7},
        )
        degraded_res = evaluate_portfolio_risk_alert(payload, risk_service=FakeRiskService(report))
        dry_run = AlertService._dry_run_response_for_single(runtime_payload, degraded_res, target_scope="portfolio_account")
        self.assertEqual(dry_run["degraded_count"], 1)
        self.assertIsNone(dry_run["observed_value"])
        self.assertIn(degraded_res["record_status"], WRITABLE_TRIGGER_STATUSES)

    def test_prerounded_zero_avg_cost_with_positive_total_cost_and_account_dry_run(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch
        from src.services.alert_service import AlertService
        from src.services.portfolio_risk_service import PortfolioRiskService

        snapshot = {
            "as_of": "2026-05-20",
            "currency": "CNY",
            "total_market_value": 0.0,
            "accounts": [
                {
                    "account_id": 1,
                    "positions": [
                        {
                            "symbol": "600519",
                            "quantity": 100.0,
                            "avg_cost": 0.0,
                            "total_cost": 0.0000001,
                            "last_price": 0.0,
                            "price_available": False,
                            "price_stale": True,
                            "price_source": "missing",
                        }
                    ],
                }
            ],
        }
        thresholds = {"stop_loss_alert_pct": 10.0, "stop_loss_near_ratio": 0.8}
        stop_loss = PortfolioRiskService._build_stop_loss(snapshot, thresholds)
        self.assertEqual(stop_loss["evaluated_count"], 0)
        self.assertEqual(stop_loss["unavailable_count"], 1)
        self.assertEqual(stop_loss["unavailable_symbols"], ["600519"])

        report = {
            "as_of": "2026-05-20",
            "account_id": 1,
            "currency": "CNY",
            "thresholds": thresholds,
            "stop_loss": stop_loss,
            "drawdown": {"fx_stale": False},
        }
        from src.services.portfolio_alerts import make_portfolio_risk_payload

        fake_row = SimpleNamespace(
            id=11,
            name="Tiny cost stop loss",
            target_scope="portfolio_account",
            target="1",
            alert_type="portfolio_stop_loss",
            parameters_json=json.dumps({"mode": "near"}),
            enabled=True,
            cooldown_minutes=60,
        )
        runtime_payload = make_portfolio_risk_payload(
            parent_key="db:11",
            data={
                "id": 11,
                "name": "Tiny cost stop loss",
                "target_scope": "portfolio_account",
                "target": "1",
                "alert_type": "portfolio_stop_loss",
                "parameters": {"mode": "near"},
            },
        )
        service = AlertService(db_manager=SimpleNamespace())
        service.repo = SimpleNamespace(get_rule=lambda rule_id: fake_row if rule_id == 11 else None)
        with (
            patch.object(service, "build_runtime_payloads", return_value=[runtime_payload]),
            patch("src.services.portfolio_alerts.PortfolioRiskService", return_value=FakeRiskService(report)),
        ):
            dry_run = service.test_rule(11)

        self.assertEqual(dry_run["degraded_count"], 1)
        self.assertIsNone(dry_run["observed_value"])
        self.assertFalse(dry_run["triggered"])


if __name__ == "__main__":
    unittest.main()
