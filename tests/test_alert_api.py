# -*- coding: utf-8 -*-
"""Integration tests for Alert API MVP (Issue #1202 P1)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
from fastapi.testclient import TestClient


import src.auth as auth
from api.app import create_app
from src.config import Config
from src.repositories.alert_repo import AlertRepository
from src.repositories.portfolio_repo import PortfolioRepository
from src.services.alert_service import AlertService
from src.services.alert_worker import AlertWorker
from src.services.portfolio_service import PortfolioService
from src.storage import (
    AlertCooldownRecord, AlertNotificationRecord, AlertTriggerRecord, Base, DatabaseManager,
    PortfolioDailySnapshot, PortfolioPosition, PortfolioPositionLot, PortfolioTrade,
)


def _reset_auth_globals() -> None:
    auth._auth_enabled = None
    auth._session_secret = None
    auth._password_hash_salt = None
    auth._password_hash_stored = None
    auth._rate_limit = {}


class AlertApiTestCase(unittest.TestCase):
    """Alert API contract tests for P1 rule and history endpoints."""

    def setUp(self) -> None:
        _reset_auth_globals()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name)
        self.env_path = self.data_dir / ".env"
        self.db_path = self.data_dir / "alert_api_test.db"
        self.env_path.write_text(
            "\n".join(
                [
                    "STOCK_LIST=600519",
                    "GEMINI_API_KEY=test",
                    "ADMIN_AUTH_ENABLED=false",
                    'AGENT_EVENT_ALERT_RULES_JSON=[{"stock_code":"000001","alert_type":"price_cross","direction":"above","price":10}]',
                    f"DATABASE_PATH={self.db_path}",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        os.environ["ENV_FILE"] = str(self.env_path)
        os.environ["DATABASE_PATH"] = str(self.db_path)
        Config.reset_instance()
        DatabaseManager.reset_instance()
        app = create_app(static_dir=self.data_dir / "empty-static")
        self.client = TestClient(app)
        self.db = DatabaseManager.get_instance()

    def tearDown(self) -> None:
        DatabaseManager.reset_instance()
        Config.reset_instance()
        os.environ.pop("ENV_FILE", None)
        os.environ.pop("DATABASE_PATH", None)
        self.temp_dir.cleanup()
        _reset_auth_globals()

    def _create_rule(self, payload: dict | None = None) -> dict:
        body = {
            "name": "Moutai breakout",
            "target_scope": "single_symbol",
            "target": "600519",
            "alert_type": "price_cross",
            "parameters": {"direction": "above", "price": 1800},
            "severity": "warning",
            "enabled": True,
        }
        if payload:
            body.update(payload)
        resp = self.client.post("/api/v1/alerts/rules", json=body)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def test_legacy_source_counts_follow_worker_dedup_and_db_deletion(self) -> None:
        legacy = {"stock_code": "000001", "alert_type": "price_cross", "direction": "above", "price": 10}
        config = SimpleNamespace(agent_event_alert_rules_json=json.dumps([legacy]))
        with patch("api.v1.endpoints.alerts.get_config", return_value=config):
            initial = self.client.get("/api/v1/alerts/rules").json()
            self.assertEqual(initial["total"], 0)
            self.assertEqual(initial["rule_sources"], {"legacy_configured": 1, "legacy_effective": 1})
            created = self.client.post("/api/v1/alerts/rules", json={
                "target": "000001", "alert_type": "price_cross",
                "parameters": {"direction": "above", "price": 10},
            }).json()
            rule_id = created["id"]
            # Source counts describe the unfiltered runtime, not this page.
            shadowed = self.client.get("/api/v1/alerts/rules?enabled=false").json()
            self.assertEqual(shadowed["total"], 0)
            self.assertEqual(shadowed["rule_sources"], {"legacy_configured": 1, "legacy_effective": 0})
            self.client.post(f"/api/v1/alerts/rules/{rule_id}/disable")
            self.assertEqual(self.client.get("/api/v1/alerts/rules").json()["rule_sources"]["legacy_effective"], 1)
            self.client.delete(f"/api/v1/alerts/rules/{rule_id}")
            final = self.client.get("/api/v1/alerts/rules").json()
            self.assertEqual(final["total"], 0)
            self.assertEqual(final["rule_sources"], initial["rule_sources"])

    def test_legacy_source_counts_validate_and_deduplicate_config_entries(self) -> None:
        legacy = {"stock_code": "000001", "alert_type": "price_cross", "direction": "above", "price": 10}
        for raw, configured, effective in (
            ("", 0, 0),
            ("not-json", 0, 0),
            (json.dumps([legacy, legacy, {**legacy, "price": -1}]), 2, 1),
        ):
            with self.subTest(raw=raw), patch(
                "api.v1.endpoints.alerts.get_config",
                return_value=SimpleNamespace(agent_event_alert_rules_json=raw),
            ):
                response = self.client.get("/api/v1/alerts/rules")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["rule_sources"], {
                    "legacy_configured": configured, "legacy_effective": effective,
                })

    def test_legacy_sources_replay_real_holdings_without_quotes_or_writes(self) -> None:
        portfolio = PortfolioService()
        account = portfolio.create_account(name="Sources", broker=None, market="us", base_currency="USD")
        account_id = account["id"]
        portfolio.record_trade(
            account_id=account_id, symbol="AAPL", trade_date=date.today(), side="buy", quantity=2, price=10,
        )
        portfolio.record_trade(
            account_id=account_id, symbol="MSFT", trade_date=date.today(), side="buy", quantity=1, price=20,
        )
        self._create_rule({"target": "000001", "parameters": {"direction": "above", "price": 10}})
        self._create_rule({"target_scope": "watchlist", "target": "default"})
        self._create_rule({"target_scope": "portfolio_holdings", "target": str(account_id)})
        legacy = {"stock_code": "000001", "alert_type": "price_cross", "direction": "above", "price": 10}
        config = SimpleNamespace(
            agent_event_monitor_enabled=False,
            agent_event_alert_rules_json=json.dumps([legacy, legacy]),
            stock_list=["000001", "AAPL", "MSFT"],
        )

        def stored_state():
            with self.db.get_session() as session:
                return [
                    session.execute(model.__table__.select().order_by(model.id)).all()
                    for model in (PortfolioPosition, PortfolioPositionLot, PortfolioDailySnapshot)
                ]

        # Test both an unreplayed ledger and populated caches. A cached-position
        # shortcut would miss the holdings entirely in the first case.
        for seed_cache in (False, True):
            if seed_cache:
                portfolio.get_portfolio_snapshot(account_id=account_id, include_realtime=False)
            before = stored_state()
            self.assertEqual([len(rows) for rows in before], [2, 2, 1] if seed_cache else [0, 0, 0])
            # Only guard the actual I/O boundaries; use real services, ledger replay,
            # expansion, repository ordering and database reads throughout.
            with patch("api.v1.endpoints.alerts.get_config", return_value=config), patch.object(
                PortfolioService, "_fetch_realtime_position_price", side_effect=AssertionError("unexpected live quote"),
            ) as quote, patch.object(
                PortfolioRepository, "replace_positions_lots_and_snapshot", autospec=True,
                side_effect=PortfolioRepository.replace_positions_lots_and_snapshot,
            ) as write, patch("src.services.portfolio_alerts.EXPANDED_TARGET_SOFT_CAP", 2):
                # The two holdings and two capped watchlist targets consume four
                # slots before the older single-symbol rule can shadow the legacy.
                for limit, effective in ((1, 1), (2, 1), (3, 1), (4, 1), (5, 0)):
                    with self.subTest(limit=limit), patch("src.services.alert_worker.ALERT_WORKER_RULE_LIMIT", limit):
                        for monitor_enabled in (False, True):
                            config.agent_event_monitor_enabled = monitor_enabled
                            for query in ("", "?enabled=false", "?page=2&page_size=1", "?target_scope=single_symbol"):
                                response = self.client.get(f"/api/v1/alerts/rules{query}")
                                self.assertEqual(response.status_code, 200, response.text)
                                self.assertEqual(response.json()["rule_sources"], {
                                    "legacy_configured": 2, "legacy_effective": effective,
                                })
                quote.assert_not_called()
                write.assert_not_called()
                self.assertEqual(stored_state(), before)

        # Background loading retains its live quote and snapshot persistence.
        with patch.object(PortfolioService, "_fetch_realtime_position_price", return_value=(30.0, "test")) as quote:
            runtime = AlertWorker()._load_runtime_rules(config)
        self.assertEqual(sum(rule.source == "legacy_env" for rule in runtime), 0)
        self.assertEqual({call.args[0] for call in quote.call_args_list}, {"AAPL", "MSFT"})
        self.assertNotEqual(stored_state(), before)

    def test_legacy_sources_cache_holdings_expansion_only_within_each_request(self) -> None:
        portfolio = PortfolioService()
        account_ids = [
            portfolio.create_account(name=name, broker=None, market="us", base_currency="USD")["id"]
            for name in ("First", "Second")
        ]
        for account_id, symbol, quantity in (
            (account_ids[0], "AAPL", 2), (account_ids[0], "MSFT", 1), (account_ids[1], "TSLA", 1),
        ):
            portfolio.record_trade(
                account_id=account_id, symbol=symbol, trade_date=date.today(),
                side="buy", quantity=quantity, price=10,
            )
        legacy = {"stock_code": "000001", "alert_type": "price_cross", "direction": "above", "price": 10}
        config = SimpleNamespace(agent_event_alert_rules_json=json.dumps([legacy]))
        self._create_rule({"target": "000001", "parameters": {"direction": "above", "price": 10}})
        for target in (str(account_ids[0]), str(account_ids[1]), "all"):
            for price in (10, 11):
                self._create_rule({
                    "target_scope": "portfolio_holdings", "target": target,
                    "parameters": {"direction": "above", "price": price},
                })

        with patch("api.v1.endpoints.alerts.get_config", return_value=config), patch.object(
            PortfolioService, "get_portfolio_snapshot", autospec=True,
            side_effect=PortfolioService.get_portfolio_snapshot,
        ) as snapshot, patch.object(
            PortfolioService, "_replay_account", autospec=True, side_effect=PortfolioService._replay_account,
        ) as replay, patch.object(
            PortfolioService, "_fetch_realtime_position_price", side_effect=AssertionError("unexpected live quote"),
        ) as quote, patch.object(
            PortfolioRepository, "replace_positions_lots_and_snapshot", autospec=True,
            side_effect=PortfolioRepository.replace_positions_lots_and_snapshot,
        ) as write, patch("src.services.portfolio_alerts.EXPANDED_TARGET_SOFT_CAP", 2):
            # Six batch rules still consume ten runtime slots after expansion;
            # caching must share targets, not omit repeated rules from that count.
            for limit, effective in ((10, 1), (11, 0)):
                with patch("src.services.alert_worker.ALERT_WORKER_RULE_LIMIT", limit):
                    for query in ("", "?enabled=false", "?page=2&page_size=1", "?target_scope=single_symbol"):
                        snapshot.reset_mock()
                        replay.reset_mock()
                        response = self.client.get(f"/api/v1/alerts/rules{query}")
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertEqual(response.json()["rule_sources"], {
                            "legacy_configured": 1, "legacy_effective": effective,
                        })
                        self.assertEqual(snapshot.call_count, 3)
                        self.assertEqual(replay.call_count, 4)
                        self.assertEqual(
                            {call.kwargs["account_id"] for call in snapshot.call_args_list},
                            {None, *account_ids},
                        )
                        self.assertTrue(all(call.kwargs["read_only"] for call in snapshot.call_args_list))

            # Close the first account's holdings without populating position caches.
            # A new request must see fewer expanded slots and the restored DB shadow.
            for symbol, quantity in (("AAPL", 2), ("MSFT", 1)):
                portfolio.record_trade(
                    account_id=account_ids[0], symbol=symbol, trade_date=date.today(),
                    side="sell", quantity=quantity, price=10,
                )
            snapshot.reset_mock()
            replay.reset_mock()
            with patch("src.services.alert_worker.ALERT_WORKER_RULE_LIMIT", 10):
                response = self.client.get("/api/v1/alerts/rules")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["rule_sources"], {"legacy_configured": 1, "legacy_effective": 0})
            self.assertEqual(snapshot.call_count, 3)
            self.assertEqual(replay.call_count, 4)
            quote.assert_not_called()
            write.assert_not_called()

            config.agent_event_alert_rules_json = ""
            snapshot.reset_mock()
            response = self.client.get("/api/v1/alerts/rules")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["rule_sources"], {"legacy_configured": 0, "legacy_effective": 0})
            snapshot.assert_not_called()

    def test_legacy_sources_cache_failed_holdings_expansion_and_retry_next_request(self) -> None:
        portfolio = PortfolioService()
        account_id = portfolio.create_account(
            name="Invalid ledger", broker=None, market="us", base_currency="USD",
        )["id"]
        trade_id = portfolio.record_trade(
            account_id=account_id, symbol="AAPL", trade_date=date.today(),
            side="buy", quantity=1, price=10,
        )["id"]
        # Simulate a malformed imported ledger, without mocking replay or expansion.
        with self.db.get_session() as session:
            session.query(PortfolioTrade).filter_by(id=trade_id).update({"quantity": -1})
            session.commit()

        legacy = {"stock_code": "000001", "alert_type": "price_cross", "direction": "above", "price": 10}
        config = SimpleNamespace(agent_event_alert_rules_json=json.dumps([legacy]))
        self._create_rule({"target": "000001", "parameters": {"direction": "above", "price": 10}})
        holdings = [
            self._create_rule({
                "target_scope": "portfolio_holdings", "target": str(account_id),
                "parameters": {"direction": "above", "price": price},
            })
            for price in (10, 11)
        ]
        with patch("api.v1.endpoints.alerts.get_config", return_value=config), patch.object(
            PortfolioService, "_replay_account", autospec=True, side_effect=PortfolioService._replay_account,
        ) as replay:
            # Each failed rule still consumes one slot, even though expansion is shared.
            for limit, effective in ((2, 1), (3, 0)):
                replay.reset_mock()
                with patch("src.services.alert_worker.ALERT_WORKER_RULE_LIMIT", limit):
                    response = self.client.get("/api/v1/alerts/rules")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["rule_sources"], {
                    "legacy_configured": 1, "legacy_effective": effective,
                })
                self.assertEqual(replay.call_count, 1)

            replay.reset_mock()
            runtime = AlertWorker()._load_runtime_rules(config, read_only=True)
            failed = [rule for rule in runtime if rule.effective_target == f"portfolio_holdings:{account_id}"]
            self.assertEqual({rule.rule.metadata["persisted_rule_id"] for rule in failed}, {
                row["id"] for row in holdings
            })
            self.assertTrue(all(rule.rule.record_status == "failed" for rule in failed))
            self.assertEqual(replay.call_count, 1)

            # A repaired ledger must be read on the next request, without a stale failure.
            with self.db.get_session() as session:
                session.query(PortfolioTrade).filter_by(id=trade_id).update({"quantity": 1})
                session.commit()
            replay.reset_mock()
            response = self.client.get("/api/v1/alerts/rules")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["rule_sources"], {"legacy_configured": 1, "legacy_effective": 0})
            self.assertEqual(replay.call_count, 1)
            runtime = AlertWorker()._load_runtime_rules(config, read_only=True)
            self.assertEqual(sum(rule.effective_target == "AAPL" for rule in runtime), 2)

    def test_rule_crud_enable_disable_and_delete(self) -> None:
        created = self._create_rule()
        rule_id = created["id"]
        self.assertEqual(created["target"], "600519")
        self.assertEqual(created["alert_type"], "price_cross")
        self.assertEqual(created["parameters"]["price"], 1800.0)
        self.assertTrue(created["enabled"])
        self.assertEqual(created["source"], "api")
        self.assertIsNone(created["last_triggered_at"])
        self.assertIsNone(created["cooldown_until"])
        self.assertFalse(created["cooldown_active"])
        self.assertIsNotNone(created["created_at"])
        self.assertIsNotNone(created["updated_at"])

        list_resp = self.client.get("/api/v1/alerts/rules")
        self.assertEqual(list_resp.status_code, 200)
        payload = list_resp.json()
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["id"], rule_id)

        detail_resp = self.client.get(f"/api/v1/alerts/rules/{rule_id}")
        self.assertEqual(detail_resp.status_code, 200)
        self.assertEqual(detail_resp.json()["id"], rule_id)

        patch_resp = self.client.patch(
            f"/api/v1/alerts/rules/{rule_id}",
            json={"enabled": False, "parameters": {"direction": "below", "price": 1600}},
        )
        self.assertEqual(patch_resp.status_code, 200, patch_resp.text)
        self.assertFalse(patch_resp.json()["enabled"])
        self.assertEqual(patch_resp.json()["parameters"], {"direction": "below", "price": 1600.0})

        enable_resp = self.client.post(f"/api/v1/alerts/rules/{rule_id}/enable")
        self.assertEqual(enable_resp.status_code, 200)
        self.assertTrue(enable_resp.json()["enabled"])

        disable_resp = self.client.post(f"/api/v1/alerts/rules/{rule_id}/disable")
        self.assertEqual(disable_resp.status_code, 200)
        self.assertFalse(disable_resp.json()["enabled"])

        delete_resp = self.client.delete(f"/api/v1/alerts/rules/{rule_id}")
        self.assertEqual(delete_resp.status_code, 200)
        self.assertEqual(delete_resp.json(), {"deleted": 1})

        missing_resp = self.client.get(f"/api/v1/alerts/rules/{rule_id}")
        self.assertEqual(missing_resp.status_code, 404)

    def test_rule_response_includes_server_cooldown_active_flag(self) -> None:
        created = self._create_rule()
        repo = AlertRepository(self.db)
        now_dt = datetime.now()
        cooldown_until = now_dt + timedelta(minutes=5)
        repo.upsert_cooldown(
            rule_id=created["id"],
            rule_key="single_symbol:600519:price_cross:{}",
            target="600519",
            severity="warning",
            last_triggered_at=now_dt,
            cooldown_until=cooldown_until,
            reason="active cooldown",
        )

        list_resp = self.client.get("/api/v1/alerts/rules")
        self.assertEqual(list_resp.status_code, 200, list_resp.text)
        item = list_resp.json()["items"][0]
        self.assertEqual(item["id"], created["id"])
        self.assertEqual(item["cooldown_until"], cooldown_until.isoformat())
        self.assertTrue(item["cooldown_active"])

        expired_at = datetime.now() - timedelta(minutes=5)
        repo.upsert_cooldown(
            rule_id=created["id"],
            rule_key="single_symbol:600519:price_cross:{}",
            target="600519",
            severity="warning",
            last_triggered_at=expired_at,
            cooldown_until=expired_at,
            reason="expired cooldown",
        )

        detail_resp = self.client.get(f"/api/v1/alerts/rules/{created['id']}")
        self.assertEqual(detail_resp.status_code, 200, detail_resp.text)
        self.assertFalse(detail_resp.json()["cooldown_active"])

    def test_rule_update_rejects_empty_payload(self) -> None:
        rule = self._create_rule()

        resp = self.client.patch(f"/api/v1/alerts/rules/{rule['id']}", json={})

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"], "validation_error")

    def test_rule_update_rejects_null_for_non_nullable_fields(self) -> None:
        rule = self._create_rule()

        for field_name in ("enabled", "severity", "name"):
            resp = self.client.patch(f"/api/v1/alerts/rules/{rule['id']}", json={field_name: None})
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertEqual(resp.json()["error"], "validation_error")

        detail_resp = self.client.get(f"/api/v1/alerts/rules/{rule['id']}")
        self.assertEqual(detail_resp.status_code, 200)
        detail = detail_resp.json()
        self.assertTrue(detail["enabled"])
        self.assertEqual(detail["severity"], "warning")
        self.assertEqual(detail["name"], "Moutai breakout")

    def test_rule_update_allows_null_for_reserved_policy_fields(self) -> None:
        rule = self._create_rule(
            {
                "cooldown_policy": {"cooldown_seconds": 60},
                "notification_policy": {"channels": ["wechat"]},
            }
        )

        resp = self.client.patch(
            f"/api/v1/alerts/rules/{rule['id']}",
            json={"cooldown_policy": None, "notification_policy": None},
        )

        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIsNone(resp.json()["cooldown_policy"])
        self.assertIsNone(resp.json()["notification_policy"])

    def test_supported_rule_types_and_filters(self) -> None:
        self._create_rule()
        self._create_rule(
            {
                "name": "CATL drop",
                "target": "300750",
                "alert_type": "price_change_percent",
                "parameters": {"direction": "down", "change_pct": 3.5},
                "enabled": False,
            }
        )
        self._create_rule(
            {
                "name": "Wuliangye volume",
                "target": "000858",
                "alert_type": "volume_spike",
                "parameters": {"multiplier": 2.5},
            }
        )

        resp = self.client.get(
            "/api/v1/alerts/rules",
            params={"alert_type": "price_change_percent", "enabled": False},
        )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["target"], "300750")
        self.assertEqual(payload["items"][0]["parameters"]["change_pct"], 3.5)

    def test_single_symbol_filter_is_case_insensitive_for_legacy_targets(self) -> None:
        created = self._create_rule({"target": "Brk.B"})

        resp = self.client.get(
            "/api/v1/alerts/rules",
            params={"target_scope": "single_symbol", "target": "BRK.B"},
        )

        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["total"], 1)
        self.assertEqual(resp.json()["items"][0]["id"], created["id"])
        self.assertEqual(resp.json()["items"][0]["target"], "Brk.B")

    def test_create_p5_technical_indicator_rules(self) -> None:
        cases = [
            ("ma_price_cross", {"direction": "above", "window": 20}),
            ("rsi_threshold", {"direction": "below", "period": 12, "threshold": 30}),
            (
                "macd_cross",
                {"direction": "bullish_cross", "fast_period": 12, "slow_period": 26, "signal_period": 9},
            ),
            ("kdj_cross", {"direction": "bearish_cross", "period": 9, "k_period": 3, "d_period": 3}),
            ("cci_threshold", {"direction": "above", "period": 14, "threshold": 100}),
        ]

        for alert_type, parameters in cases:
            created = self._create_rule({
                "name": f"{alert_type} rule",
                "alert_type": alert_type,
                "parameters": parameters,
            })
            self.assertEqual(created["alert_type"], alert_type)
            self.assertEqual(created["parameters"], parameters)

    def test_p5_technical_indicator_rules_skip_legacy_event_validator(self) -> None:
        with patch("src.services.alert_service.validate_event_alert_rule") as legacy_validator:
            created = self._create_rule({
                "name": "RSI threshold",
                "alert_type": "rsi_threshold",
                "parameters": {"direction": "above", "period": 12, "threshold": 70},
            })

        self.assertEqual(created["alert_type"], "rsi_threshold")
        legacy_validator.assert_not_called()

        with patch("src.services.alert_service.validate_event_alert_rule") as legacy_validator:
            self._create_rule({
                "name": "Legacy price cross",
                "alert_type": "price_cross",
                "parameters": {"direction": "above", "price": 1800},
            })

        legacy_validator.assert_called_once()

    def test_rejects_invalid_p5_technical_indicator_parameters(self) -> None:
        cases = [
            ("ma_price_cross", {"window": 0, "direction": "above"}),
            ("rsi_threshold", {"period": -1, "threshold": 50, "direction": "above"}),
            ("rsi_threshold", {"period": 12, "threshold": 200, "direction": "above"}),
            ("macd_cross", {"fast_period": 26, "slow_period": 12, "signal_period": 9}),
            ("macd_cross", {"fast_period": 2, "slow_period": 250, "signal_period": 250}),
            ("kdj_cross", {"period": 250, "k_period": 250, "d_period": 250}),
            ("kdj_cross", {"period": 9, "k_period": 3, "d_period": 3, "direction": "golden"}),
        ]

        for alert_type, parameters in cases:
            resp = self.client.post(
                "/api/v1/alerts/rules",
                json={
                    "target_scope": "single_symbol",
                    "target": "600519",
                    "alert_type": alert_type,
                    "parameters": parameters,
                },
            )
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertEqual(resp.json()["error"], "validation_error")

    def test_p6_scope_type_matrix_and_target_validation(self) -> None:
        account = PortfolioService().create_account(
            name="Main",
            broker="Demo",
            market="us",
            base_currency="USD",
        )
        valid_cases = [
            {
                "target_scope": "watchlist",
                "target": "default",
                "alert_type": "price_cross",
                "parameters": {"direction": "above", "price": 10},
            },
            {
                "target_scope": "portfolio_holdings",
                "target": str(account["id"]),
                "alert_type": "rsi_threshold",
                "parameters": {"direction": "below", "period": 12, "threshold": 30},
            },
            {
                "target_scope": "portfolio_account",
                "target": "all",
                "alert_type": "portfolio_stop_loss",
                "parameters": {"mode": "breach"},
            },
        ]
        for body in valid_cases:
            resp = self.client.post("/api/v1/alerts/rules", json=body)
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(resp.json()["target_scope"], body["target_scope"])

        invalid_cases = [
            {
                "target_scope": "watchlist",
                "target": "600519",
                "alert_type": "price_cross",
                "parameters": {"direction": "above", "price": 10},
            },
            {
                "target_scope": "portfolio_account",
                "target": "all",
                "alert_type": "price_cross",
                "parameters": {"direction": "above", "price": 10},
            },
            {
                "target_scope": "portfolio_holdings",
                "target": "all",
                "alert_type": "portfolio_drawdown",
                "parameters": {},
            },
            {
                "target_scope": "portfolio_account",
                "target": "99999",
                "alert_type": "portfolio_drawdown",
                "parameters": {},
            },
        ]
        for body in invalid_cases:
            resp = self.client.post("/api/v1/alerts/rules", json=body)
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertEqual(resp.json()["error"], "validation_error")

    def test_p6_watchlist_dry_run_aggregates_targets_without_stock_code_validation(self) -> None:
        rule = self._create_rule({
            "name": "Watchlist breakout",
            "target_scope": "watchlist",
            "target": "default",
            "alert_type": "price_cross",
            "parameters": {"direction": "above", "price": 10},
        })

        async def _quote(_monitor, stock_code):
            return SimpleNamespace(price=11.0 if stock_code == "600519" else 9.0)

        with patch("src.agent.events.EventMonitor._get_realtime_quote", new=_quote):
            resp = self.client.post(f"/api/v1/alerts/rules/{rule['id']}/test")

        self.assertEqual(resp.status_code, 200, resp.text)
        payload = resp.json()
        self.assertEqual(payload["target_scope"], "watchlist")
        self.assertTrue(payload["triggered"])
        self.assertGreaterEqual(payload["evaluated_count"], 1)
        self.assertEqual(payload["triggered_count"], 1)
        self.assertEqual(payload["target_results"][0]["target"], "600519")

    def test_p6_watchlist_dry_run_timeout_counts_target_as_skipped(self) -> None:
        rule = self._create_rule({
            "name": "Watchlist slow",
            "target_scope": "watchlist",
            "target": "default",
            "alert_type": "price_cross",
            "parameters": {"direction": "above", "price": 10},
        })

        async def _slow_quote(_monitor, _stock_code):
            await asyncio.sleep(0.05)
            return SimpleNamespace(price=11.0)

        with patch("src.services.alert_service.DRY_RUN_TARGET_TIMEOUT_SECONDS", 0.001), patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=_slow_quote,
        ):
            resp = self.client.post(f"/api/v1/alerts/rules/{rule['id']}/test")

        self.assertEqual(resp.status_code, 200, resp.text)
        payload = resp.json()
        self.assertEqual(payload["status"], "not_triggered")
        self.assertFalse(payload["triggered"])
        self.assertEqual(payload["evaluated_count"], 1)
        self.assertEqual(payload["skipped_count"], 1)
        self.assertEqual(payload["failed_count"], 0)
        self.assertEqual(payload["target_results"][0]["record_status"], "skipped")
        self.assertIn("timed out", payload["target_results"][0]["message"])

    def test_p6_watchlist_dry_run_truncated_batch_exposes_failed_count(self) -> None:
        rule = self._create_rule({
            "name": "Watchlist 21 targets",
            "target_scope": "watchlist",
            "target": "default",
            "alert_type": "price_cross",
            "parameters": {"direction": "above", "price": 10},
        })
        symbols = [f"600{idx:03d}" for idx in range(1, 22)]
        failed_symbol = symbols[-1]
        watchlist_config = SimpleNamespace(stock_list=symbols)

        async def _quote(_monitor, stock_code):
            if stock_code == failed_symbol:
                raise RuntimeError("quote provider failed")
            return SimpleNamespace(price=12.0)

        with patch("src.config.get_config", return_value=watchlist_config), patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=_quote,
        ):
            resp = self.client.post(f"/api/v1/alerts/rules/{rule['id']}/test")

        self.assertEqual(resp.status_code, 200, resp.text)
        payload = resp.json()
        self.assertEqual(payload["status"], "triggered")
        self.assertTrue(payload["triggered"])
        self.assertEqual(payload["evaluated_count"], 21)
        self.assertEqual(payload["triggered_count"], 20)
        self.assertEqual(payload["degraded_count"], 0)
        self.assertEqual(payload["skipped_count"], 0)
        self.assertEqual(payload["failed_count"], 1)
        self.assertEqual(len(payload["target_results"]), 20)
        self.assertTrue(all(item["triggered"] for item in payload["target_results"]))
        self.assertIn("1 failed", payload["message"])

    def test_p6_portfolio_account_cooldown_summary_uses_effective_target(self) -> None:
        created = self._create_rule({
            "name": "Portfolio drawdown",
            "target_scope": "portfolio_account",
            "target": "all",
            "alert_type": "portfolio_drawdown",
            "parameters": {},
        })
        repo = AlertRepository(self.db)
        now_dt = datetime.now()
        cooldown_until = now_dt + timedelta(minutes=5)
        repo.upsert_cooldown(
            rule_id=created["id"],
            rule_key="portfolio_account:all:portfolio_drawdown:{}|account:all",
            target="account:all",
            severity="warning",
            last_triggered_at=now_dt,
            cooldown_until=cooldown_until,
            reason="active cooldown",
        )

        detail_resp = self.client.get(f"/api/v1/alerts/rules/{created['id']}")

        self.assertEqual(detail_resp.status_code, 200, detail_resp.text)
        self.assertTrue(detail_resp.json()["cooldown_active"])

    def test_rejects_unsupported_and_invalid_rules(self) -> None:
        unsupported = self.client.post(
            "/api/v1/alerts/rules",
            json={
                "target_scope": "single_symbol",
                "target": "600519",
                "alert_type": "sentiment_shift",
                "parameters": {},
            },
        )
        self.assertEqual(unsupported.status_code, 400)
        self.assertEqual(unsupported.json()["error"], "unsupported_alert_type")

        invalid_price = self.client.post(
            "/api/v1/alerts/rules",
            json={
                "target_scope": "single_symbol",
                "target": "600519",
                "alert_type": "price_cross",
                "parameters": {"direction": "sideways", "price": 0},
            },
        )
        self.assertEqual(invalid_price.status_code, 400)
        self.assertEqual(invalid_price.json()["error"], "validation_error")

        missing_target = self.client.post(
            "/api/v1/alerts/rules",
            json={"target_scope": "single_symbol", "alert_type": "price_cross", "parameters": {"price": 10}},
        )
        self.assertEqual(missing_target.status_code, 422)

    def test_market_alert_scope_type_matrix_and_target_normalization(self) -> None:
        created = self._create_rule({
            "name": "Market red/yellow",
            "target_scope": "market",
            "target": " CN ",
            "alert_type": "market_light_status",
            "parameters": {"statuses": ["red", "yellow"]},
        })
        self.assertEqual(created["target"], "cn")
        self.assertEqual(created["parameters"], {"statuses": ["red", "yellow"]})

        invalid_symbol_rule = self.client.post(
            "/api/v1/alerts/rules",
            json={
                "target_scope": "market",
                "target": "cn",
                "alert_type": "price_cross",
                "parameters": {"direction": "above", "price": 10},
            },
        )
        self.assertEqual(invalid_symbol_rule.status_code, 400, invalid_symbol_rule.text)
        self.assertEqual(invalid_symbol_rule.json()["error"], "validation_error")

        invalid_market_rule = self.client.post(
            "/api/v1/alerts/rules",
            json={
                "target_scope": "single_symbol",
                "target": "600519",
                "alert_type": "market_light_status",
                "parameters": {"statuses": ["red"]},
            },
        )
        self.assertEqual(invalid_market_rule.status_code, 400, invalid_market_rule.text)
        self.assertEqual(invalid_market_rule.json()["error"], "validation_error")

        invalid_target = self.client.post(
            "/api/v1/alerts/rules",
            json={
                "target_scope": "market",
                "target": "eu",
                "alert_type": "market_light_score_drop",
                "parameters": {"min_drop": 10},
            },
        )
        self.assertEqual(invalid_target.status_code, 400, invalid_target.text)
        self.assertEqual(invalid_target.json()["error"], "validation_error")

        for market in ("jp", "kr"):
            with self.subTest(market=market):
                unsupported_market = self.client.post(
                    "/api/v1/alerts/rules",
                    json={
                        "target_scope": "market",
                        "target": market,
                        "alert_type": "market_light_status",
                        "parameters": {"statuses": ["red"]},
                    },
                )
                self.assertEqual(unsupported_market.status_code, 400, unsupported_market.text)
                self.assertEqual(unsupported_market.json()["error"], "validation_error")
                self.assertIn("cn, hk, us", unsupported_market.json()["message"])

    def test_dry_run_market_light_rule_uses_snapshot_and_does_not_write_history(self) -> None:
        rule = self._create_rule({
            "name": "Market risk-off",
            "target_scope": "market",
            "target": "cn",
            "alert_type": "market_light_status",
            "parameters": {"statuses": ["red", "yellow"]},
        })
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

        async def _run_inline(func, *args, **kwargs):
            return func(*args, **kwargs)

        with patch("src.services.market_light_alerts.get_open_markets_today", return_value={"cn"}), patch(
            "src.services.market_light_alerts.build_current_snapshot", return_value=snapshot
        ) as build_snapshot, patch("src.services.alert_service.asyncio.to_thread", new=_run_inline):
            resp = self.client.post(f"/api/v1/alerts/rules/{rule['id']}/test")

        self.assertEqual(resp.status_code, 200, resp.text)
        payload = resp.json()
        self.assertEqual(payload["target_scope"], "market")
        self.assertTrue(payload["triggered"])
        self.assertEqual(payload["status"], "triggered")
        self.assertEqual(payload["observed_value"], 35.0)
        self.assertEqual(payload["evaluated_count"], 1)
        self.assertEqual(payload["triggered_count"], 1)
        self.assertEqual(payload["target_results"][0]["target"], "cn")
        self.assertEqual(payload["target_results"][0]["display_target"], "A股大盘")
        self.assertEqual(payload["target_results"][0]["observed_value"], 35.0)
        build_snapshot.assert_called_once_with("cn")

        self.assertEqual(self.client.get("/api/v1/alerts/triggers").json()["total"], 0)
        self.assertEqual(self.client.get("/api/v1/alerts/notifications").json()["total"], 0)

    def test_dry_run_price_cross_uses_mocked_quote_and_does_not_write_history(self) -> None:
        rule = self._create_rule()

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1800.0)),
        ) as quote:
            resp = self.client.post(f"/api/v1/alerts/rules/{rule['id']}/test")

        self.assertEqual(resp.status_code, 200, resp.text)
        payload = resp.json()
        self.assertTrue(payload["triggered"])
        self.assertEqual(payload["status"], "triggered")
        self.assertEqual(payload["observed_value"], 1800.0)
        quote.assert_awaited_once_with("600519")

        self.assertEqual(self.client.get("/api/v1/alerts/triggers").json()["total"], 0)
        self.assertEqual(self.client.get("/api/v1/alerts/notifications").json()["total"], 0)

    def test_dry_run_price_cross_not_triggered_keeps_observed_value(self) -> None:
        rule = self._create_rule()

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=SimpleNamespace(price=1700.0)),
        ):
            resp = self.client.post(f"/api/v1/alerts/rules/{rule['id']}/test")

        self.assertEqual(resp.status_code, 200, resp.text)
        payload = resp.json()
        self.assertFalse(payload["triggered"])
        self.assertEqual(payload["status"], "not_triggered")
        self.assertEqual(payload["observed_value"], 1700.0)

    def test_dry_run_quote_exception_returns_evaluation_error_and_sanitizes_message(self) -> None:
        rule = self._create_rule()

        async def _raise_quote_error(_stock_code):
            raise RuntimeError("token=secret-token failed at https://example.com/webhook")

        with patch("src.agent.events.EventMonitor._get_realtime_quote", new=_raise_quote_error):
            resp = self.client.post(f"/api/v1/alerts/rules/{rule['id']}/test")

        self.assertEqual(resp.status_code, 200, resp.text)
        payload = resp.json()
        self.assertFalse(payload["triggered"])
        self.assertEqual(payload["status"], "evaluation_error")
        self.assertEqual(payload["evaluated_count"], 1)
        self.assertEqual(payload["failed_count"], 1)
        self.assertEqual(payload["skipped_count"], 0)
        self.assertNotIn("secret-token", payload["message"])
        self.assertNotIn("example.com/webhook", payload["message"])

    def test_dry_run_price_change_supports_quote_aliases(self) -> None:
        rule = self._create_rule(
            {
                "target": "300750",
                "alert_type": "price_change_percent",
                "parameters": {"direction": "down", "change_pct": 3.25},
            }
        )

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value={"pct_chg": " -3.25% "}),
        ):
            resp = self.client.post(f"/api/v1/alerts/rules/{rule['id']}/test")

        self.assertEqual(resp.status_code, 200, resp.text)
        payload = resp.json()
        self.assertTrue(payload["triggered"])
        self.assertEqual(payload["observed_value"], -3.25)

    def test_dry_run_volume_spike_uses_mocked_daily_data(self) -> None:
        rule = self._create_rule(
            {
                "target": "000858",
                "alert_type": "volume_spike",
                "parameters": {"multiplier": 2.5},
            }
        )
        df = pd.DataFrame({"volume": [100.0] * 19 + [300.0]})
        manager = MagicMock()
        manager.get_daily_data.return_value = (df, "unit-test")

        async def _run_inline(func, *args, **kwargs):
            return func(*args, **kwargs)

        with patch("data_provider.DataFetcherManager", return_value=manager), \
             patch("src.services.alert_service.asyncio.to_thread", new=_run_inline):
            resp = self.client.post(f"/api/v1/alerts/rules/{rule['id']}/test")

        self.assertEqual(resp.status_code, 200, resp.text)
        payload = resp.json()
        self.assertTrue(payload["triggered"])
        self.assertEqual(payload["status"], "triggered")
        manager.get_daily_data.assert_called_once_with("000858", days=20)

    def test_dry_run_volume_exception_returns_evaluation_error(self) -> None:
        rule = self._create_rule(
            {
                "target": "000858",
                "alert_type": "volume_spike",
                "parameters": {"multiplier": 2.5},
            }
        )
        manager = MagicMock()
        manager.get_daily_data.side_effect = RuntimeError("sendkey=secret-token data source failed")

        async def _run_inline(func, *args, **kwargs):
            return func(*args, **kwargs)

        with patch("data_provider.DataFetcherManager", return_value=manager), \
             patch("src.services.alert_service.asyncio.to_thread", new=_run_inline):
            resp = self.client.post(f"/api/v1/alerts/rules/{rule['id']}/test")

        self.assertEqual(resp.status_code, 200, resp.text)
        payload = resp.json()
        self.assertEqual(payload["status"], "evaluation_error")
        self.assertFalse(payload["triggered"])
        self.assertNotIn("secret-token", payload["message"])

    def test_dry_run_p5_technical_indicator_rules_use_mocked_daily_data(self) -> None:
        triggered_rule = self._create_rule(
            {
                "target": "600519",
                "alert_type": "ma_price_cross",
                "parameters": {"window": 2, "direction": "above"},
            }
        )
        not_triggered_rule = self._create_rule(
            {
                "target": "000001",
                "alert_type": "ma_price_cross",
                "parameters": {"window": 2, "direction": "above"},
            }
        )
        error_rule = self._create_rule(
            {
                "target": "300750",
                "alert_type": "ma_price_cross",
                "parameters": {"window": 2, "direction": "above"},
            }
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
                    "date": [date(2026, 5, 13), date(2026, 5, 14), date(2026, 5, 15)],
                    "close": [10, 12, 13],
                }),
                "unit-test",
            ),
            RuntimeError("token=secret-token data source failed"),
        ]

        async def _run_inline(func, *args, **kwargs):
            return func(*args, **kwargs)

        with patch("data_provider.DataFetcherManager", return_value=manager), \
             patch("src.services.alert_service.asyncio.to_thread", new=_run_inline):
            triggered_resp = self.client.post(f"/api/v1/alerts/rules/{triggered_rule['id']}/test")
            not_triggered_resp = self.client.post(f"/api/v1/alerts/rules/{not_triggered_rule['id']}/test")
            error_resp = self.client.post(f"/api/v1/alerts/rules/{error_rule['id']}/test")

        self.assertEqual(triggered_resp.status_code, 200, triggered_resp.text)
        self.assertTrue(triggered_resp.json()["triggered"])
        self.assertEqual(triggered_resp.json()["status"], "triggered")
        self.assertEqual(not_triggered_resp.status_code, 200, not_triggered_resp.text)
        self.assertFalse(not_triggered_resp.json()["triggered"])
        self.assertEqual(not_triggered_resp.json()["status"], "not_triggered")
        self.assertEqual(error_resp.status_code, 200, error_resp.text)
        self.assertEqual(error_resp.json()["status"], "evaluation_error")
        self.assertNotIn("secret-token", error_resp.json()["message"])
        self.assertEqual(manager.get_daily_data.call_count, 3)

    def test_dry_run_missing_data_returns_not_triggered(self) -> None:
        rule = self._create_rule()

        with patch(
            "src.agent.events.EventMonitor._get_realtime_quote",
            new=AsyncMock(return_value=None),
        ):
            resp = self.client.post(f"/api/v1/alerts/rules/{rule['id']}/test")

        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload["status"], "not_triggered")
        self.assertFalse(payload["triggered"])
        self.assertIsNone(payload["observed_value"])
        self.assertEqual(payload["evaluated_count"], 1)
        self.assertEqual(payload["skipped_count"], 1)
        self.assertEqual(payload["degraded_count"], 0)
        self.assertEqual(payload["failed_count"], 0)
        self.assertEqual(payload["message"], "No realtime quote available")
        self.assertEqual(len(payload["target_results"]), 1)
        self.assertEqual(payload["target_results"][0]["record_status"], "skipped")
        self.assertEqual(payload["target_results"][0]["message"], "No realtime quote available")

    def test_legacy_json_config_is_not_rewritten(self) -> None:
        before = self.env_path.read_text(encoding="utf-8")
        self._create_rule()
        after = self.env_path.read_text(encoding="utf-8")
        self.assertEqual(before, after)
        self.assertIn("AGENT_EVENT_ALERT_RULES_JSON", after)

    def test_trigger_and_notification_queries_are_paginated_and_sanitized(self) -> None:
        rule = self._create_rule()
        with self.db.get_session() as session:
            trigger = AlertTriggerRecord(
                rule_id=rule["id"],
                target="600519",
                observed_value=1810.0,
                threshold=1800.0,
                reason="breakout",
                data_source="unit-test",
                triggered_at=datetime(2026, 1, 1, 9, 30),
                status="triggered",
                diagnostics="url=https://example.com/hook?token=secret-token",
            )
            session.add(trigger)
            session.commit()
            session.refresh(trigger)
            notification = AlertNotificationRecord(
                trigger_id=trigger.id,
                channel="wechat",
                attempt=1,
                success=False,
                error_code="timeout",
                retryable=True,
                latency_ms=123,
                diagnostics="Bearer secret-token timeout at https://example.com/webhook?key=secret",
            )
            session.add(notification)
            session.commit()

        trigger_resp = self.client.get("/api/v1/alerts/triggers", params={"page": 1, "page_size": 10})
        self.assertEqual(trigger_resp.status_code, 200)
        trigger_payload = trigger_resp.json()
        self.assertEqual(trigger_payload["total"], 1)
        self.assertNotIn("secret-token", str(trigger_payload))
        self.assertNotIn("example.com/hook", str(trigger_payload))
        self.assertIsNone(trigger_payload["items"][0]["market_phase_summary"])
        self.assertIsNone(trigger_payload["items"][0]["analysis_context_pack_overview"])
        self.assertEqual(trigger_payload["items"][0]["analysis_visibility_source"], "legacy_text")

        notification_resp = self.client.get("/api/v1/alerts/notifications", params={"channel": "wechat"})
        self.assertEqual(notification_resp.status_code, 200)
        notification_payload = notification_resp.json()
        self.assertEqual(notification_payload["total"], 1)
        self.assertTrue(notification_payload["items"][0]["retryable"])
        self.assertNotIn("secret-token", str(notification_payload))
        self.assertNotIn("example.com/webhook", str(notification_payload))

    def test_trigger_query_derives_analysis_visibility_from_json_diagnostics(self) -> None:
        rule = self._create_rule()
        diagnostics = {
            "existing": "keep",
            "analysis_visibility": {
                "source": "analysis_history_snapshot",
                "market_phase_summary": {
                    "phase": "postmarket",
                    "market": "cn",
                    "trigger_source": "alert",
                    "is_partial_bar": False,
                },
                "analysis_context_pack_overview": {
                    "pack_version": "1.0",
                    "subject": {"code": "600519", "market": "cn"},
                    "data_quality": {
                        "overall_score": 88,
                        "level": "good",
                        "limitations": ["news: missing"],
                    },
                    "blocks": [
                        {"key": "quote", "label": "行情", "status": "available"},
                        {"key": "news", "label": "新闻", "status": "missing"},
                    ],
                },
            },
        }
        with self.db.get_session() as session:
            session.add(
                AlertTriggerRecord(
                    rule_id=rule["id"],
                    target="600519",
                    observed_value=1810.0,
                    threshold=1800.0,
                    reason="breakout",
                    data_source="unit-test",
                    triggered_at=datetime(2026, 1, 1, 9, 30),
                    status="triggered",
                    diagnostics=json.dumps(diagnostics),
                )
            )
            session.commit()

        resp = self.client.get("/api/v1/alerts/triggers", params={"page": 1, "page_size": 10})

        self.assertEqual(resp.status_code, 200, resp.text)
        item = resp.json()["items"][0]
        self.assertEqual(item["analysis_visibility_source"], "analysis_history_snapshot")
        self.assertEqual(item["market_phase_summary"]["phase"], "postmarket")
        self.assertEqual(item["analysis_context_pack_overview"]["data_quality"]["level"], "good")

    def test_alert_cooldowns_table_create_all_is_idempotent(self) -> None:
        constraint_names = {constraint.name for constraint in AlertCooldownRecord.__table__.constraints}
        self.assertIn("uix_alert_cooldown_rule_target_severity", constraint_names)

        Base.metadata.create_all(self.db._engine)
        Base.metadata.create_all(self.db._engine)

        with self.db.get_session() as session:
            session.add(
                AlertCooldownRecord(
                    rule_id=1,
                    rule_key="single_symbol:600519:price_cross:{}",
                    target="600519",
                    severity="warning",
                    state="active",
                )
            )
            session.commit()
            count = session.query(AlertCooldownRecord).count()

        self.assertEqual(count, 1)

    def test_alert_cooldown_upsert_keeps_one_row_per_rule_target_severity(self) -> None:
        repo = AlertRepository(self.db)
        first = repo.upsert_cooldown(
            rule_id=1,
            rule_key="single_symbol:600519:price_cross:{}",
            target="600519",
            severity="warning",
            last_triggered_at=datetime(2026, 5, 18, 10, 0, 0),
            cooldown_until=datetime(2026, 5, 18, 11, 0, 0),
            reason="first trigger",
        )
        second = repo.upsert_cooldown(
            rule_id=1,
            rule_key="single_symbol:600519:price_cross:{}",
            target="600519",
            severity="warning",
            last_triggered_at=datetime(2026, 5, 18, 10, 30, 0),
            cooldown_until=datetime(2026, 5, 18, 11, 30, 0),
            reason="updated trigger",
        )

        with self.db.get_session() as session:
            rows = session.query(AlertCooldownRecord).all()

        self.assertEqual(first.id, second.id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].reason, "updated trigger")
        self.assertEqual(rows[0].cooldown_until, datetime(2026, 5, 18, 11, 30, 0))

    def test_rule_create_rejects_non_finite_and_boolean_numeric_thresholds(self) -> None:
        cases = [
            ("single_symbol", "600519", "price_cross", {"direction": "above", "price": "NaN"}),
            ("single_symbol", "600519", "price_cross", {"direction": "above", "price": "Infinity"}),
            ("single_symbol", "600519", "price_cross", {"direction": "above", "price": True}),
            ("watchlist", "default", "price_change_percent", {"direction": "up", "change_pct": "Infinity"}),
            ("single_symbol", "600519", "volume_spike", {"multiplier": "NaN"}),
            ("single_symbol", "600519", "rsi_threshold", {"direction": "above", "period": 12, "threshold": True}),
            ("market", "cn", "market_light_score_drop", {"min_drop": "Infinity"}),
        ]
        for target_scope, target, alert_type, parameters in cases:
            with self.subTest(alert_type=alert_type, parameters=parameters):
                resp = self.client.post(
                    "/api/v1/alerts/rules",
                    json={
                        "target_scope": target_scope,
                        "target": target,
                        "alert_type": alert_type,
                        "parameters": parameters,
                    },
                )
                self.assertEqual(resp.status_code, 400, resp.text)
                self.assertEqual(resp.json()["error"], "validation_error")

        _, total = AlertRepository(self.db).list_rules(page=1, page_size=100)
        self.assertEqual(total, 0)

    def test_patch_legacy_invalid_rule_disable_repair_and_validation_guards(self) -> None:
        repo = AlertRepository(self.db)

        def _old_invalid_rule() -> int:
            created = self._create_rule({"parameters": {"direction": "above", "price": 10}})
            repo.update_rule(
                created["id"],
                {"parameters": json.dumps({"direction": "below", "price": float("inf")})},
            )
            return created["id"]

        # A legacy invalid enabled rule can be disabled through PATCH.
        rule_id = _old_invalid_rule()
        resp = self.client.patch(f"/api/v1/alerts/rules/{rule_id}", json={"enabled": False})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertFalse(resp.json()["enabled"])
        row = repo.get_rule(rule_id)
        self.assertFalse(row.enabled)
        self.assertIn("Infinity", row.parameters)

        # Disabling does not grant permission to re-enable without repairing.
        resp = self.client.patch(f"/api/v1/alerts/rules/{rule_id}", json={"enabled": True})
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.json()["error"], "validation_error")
        self.assertFalse(repo.get_rule(rule_id).enabled)

        # A PATCH without explicit parameters still validates non-disable changes.
        before_name = repo.get_rule(rule_id).name
        resp = self.client.patch(f"/api/v1/alerts/rules/{rule_id}", json={"name": "Renamed legacy"})
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(repo.get_rule(rule_id).name, before_name)

        # Repairing parameters is allowed while disabled and keeps the disabled state.
        resp = self.client.patch(
            f"/api/v1/alerts/rules/{rule_id}",
            json={"parameters": {"direction": "below", "price": 1600}},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertFalse(resp.json()["enabled"])
        row = repo.get_rule(rule_id)
        self.assertEqual(json.loads(row.parameters), {"direction": "below", "price": 1600.0})

        # After repair, re-enable works again.
        resp = self.client.patch(f"/api/v1/alerts/rules/{rule_id}", json={"enabled": True})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(repo.get_rule(rule_id).enabled)

        # Disabling and repairing in one PATCH is allowed when the new parameters are valid.
        combo_rule_id = _old_invalid_rule()
        resp = self.client.patch(
            f"/api/v1/alerts/rules/{combo_rule_id}",
            json={"enabled": False, "parameters": {"direction": "below", "price": 1400}},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertFalse(resp.json()["enabled"])
        row = repo.get_rule(combo_rule_id)
        self.assertFalse(row.enabled)
        self.assertEqual(json.loads(row.parameters), {"direction": "below", "price": 1400.0})

        # Existing disable endpoint also remains usable for legacy invalid rules.
        endpoint_rule_id = _old_invalid_rule()
        resp = self.client.post(f"/api/v1/alerts/rules/{endpoint_rule_id}/disable")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertFalse(repo.get_rule(endpoint_rule_id).enabled)

        # Repair + re-enable in one PATCH is allowed once the resulting rule is valid.
        resp = self.client.patch(
            f"/api/v1/alerts/rules/{endpoint_rule_id}",
            json={"enabled": True, "parameters": {"direction": "above", "price": 1300}},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["enabled"])
        self.assertEqual(json.loads(repo.get_rule(endpoint_rule_id).parameters), {"direction": "above", "price": 1300.0})

        # Disabling plus invalid parameters is still rejected atomically.
        atomic_rule_id = _old_invalid_rule()
        before = repo.get_rule(atomic_rule_id)
        resp = self.client.patch(
            f"/api/v1/alerts/rules/{atomic_rule_id}",
            json={"enabled": False, "parameters": {"direction": "above", "price": "NaN"}},
        )
        self.assertEqual(resp.status_code, 400, resp.text)
        after = repo.get_rule(atomic_rule_id)
        self.assertTrue(after.enabled)
        self.assertEqual(after.parameters, before.parameters)

        # Changing a valid rule to invalid parameters is rejected without partial writes.
        valid = self._create_rule({"name": "Valid original", "parameters": {"direction": "above", "price": 10}})
        resp = self.client.patch(
            f"/api/v1/alerts/rules/{valid['id']}",
            json={"name": "Should not stick", "parameters": {"direction": "above", "price": "NaN"}},
        )
        self.assertEqual(resp.status_code, 400, resp.text)
        after_valid = repo.get_rule(valid["id"])
        self.assertEqual(after_valid.name, "Valid original")
        self.assertEqual(json.loads(after_valid.parameters), {"direction": "above", "price": 10.0})

        # Deleting a legacy invalid rule remains possible.
        delete_rule_id = _old_invalid_rule()
        resp = self.client.delete(f"/api/v1/alerts/rules/{delete_rule_id}")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.client.get(f"/api/v1/alerts/rules/{delete_rule_id}").status_code, 404)


if __name__ == "__main__":
    unittest.main()
