# -*- coding: utf-8 -*-
"""Integration tests for portfolio API endpoints (P0 PR1 scope)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
from fastapi.testclient import TestClient


import src.auth as auth
from api.app import create_app
from src.config import Config
from src.services.portfolio_alerts import PortfolioRiskAlert, evaluate_portfolio_risk_alert
from src.services.portfolio_service import PortfolioBusyError, PortfolioService
from src.storage import DatabaseManager


def _reset_auth_globals() -> None:
    auth._auth_enabled = None
    auth._session_secret = None
    auth._password_hash_salt = None
    auth._password_hash_stored = None
    auth._rate_limit = {}


class PortfolioApiTestCase(unittest.TestCase):
    """Portfolio API contract tests for account/events/snapshot."""

    def setUp(self) -> None:
        _reset_auth_globals()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name)
        self.env_path = self.data_dir / ".env"
        self.db_path = self.data_dir / "portfolio_api_test.db"
        self.env_path.write_text(
            "\n".join(
                [
                    "STOCK_LIST=600519",
                    "GEMINI_API_KEY=test",
                    "ADMIN_AUTH_ENABLED=false",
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

    def _save_close(self, symbol: str, on_date: date, close: float) -> None:
        df = pd.DataFrame(
            [
                {
                    "date": on_date,
                    "open": close,
                    "high": close,
                    "low": close,
                    "close": close,
                    "volume": 1.0,
                    "amount": close,
                    "pct_chg": 0.0,
                }
            ]
        )
        self.db.save_daily_data(df, code=symbol, data_source="portfolio-api-test")

    def _create_position(
        self,
        *,
        name: str = "Main",
        symbol: str = "600519",
        quantity: float = 10.0,
        market: str = "cn",
        currency: str = "CNY",
    ) -> int:
        create_resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": name, "broker": "Demo", "market": market, "base_currency": currency},
        )
        self.assertEqual(create_resp.status_code, 200, create_resp.text)
        account_id = create_resp.json()["id"]
        trade_resp = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": account_id,
                "symbol": symbol,
                "trade_date": "2026-01-02",
                "side": "buy",
                "quantity": quantity,
                "price": 100,
                "fee": 0,
                "tax": 0,
                "market": market,
                "currency": currency,
            },
        )
        self.assertEqual(trade_resp.status_code, 200, trade_resp.text)
        self._save_close(symbol, date(2026, 1, 3), 110.0)
        return account_id

    def test_fx_refresh_timeout_without_cache_does_not_store_a_rate(self) -> None:
        service = PortfolioService()
        aid = service.create_account(name="FX", broker="Demo", market="us", base_currency="USD")["id"]
        day = date(2026, 1, 4)
        with patch("src.services.portfolio_service.yf") as provider:
            provider.Ticker.return_value.history.side_effect = TimeoutError("timeout")
            response = self.client.post(
                "/api/v1/portfolio/fx/refresh", params={"account_id": aid, "as_of": day.isoformat()},
            )
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual((result["updated_count"], result["stale_count"], result["error_count"]), (0, 0, 1))
        self.assertIsNone(service.repo.get_latest_fx_rate(from_currency="USD", to_currency="CNY", as_of=day))

    def test_event_api_rejects_non_finite_numbers_without_writes(self) -> None:
        aid = self._create_position()
        cases = [
            ("trades", {"symbol": "600519", "trade_date": "2026-01-02",
                        "side": "buy", "quantity": 10, "price": 100},
             ("quantity", "price", "fee", "tax")),
            ("cash-ledger", {"event_date": "2026-01-02", "direction": "in", "amount": 1000},
             ("amount",)),
            ("corporate-actions", {"symbol": "600519", "effective_date": "2026-01-02",
                                   "action_type": "cash_dividend", "cash_dividend_per_share": 0},
             ("cash_dividend_per_share", "split_ratio")),
            ("corporate-actions", {"symbol": "600519", "effective_date": "2026-01-02",
                                   "action_type": "split_adjustment", "split_ratio": 2},
             ("split_ratio", "cash_dividend_per_share")),
        ]
        for endpoint, payload, fields in cases:
            url = f"/api/v1/portfolio/{endpoint}"
            before = self.client.get(url, params={"account_id": aid}).json()["total"]
            for field in fields:
                # Include valid JSON numbers whose float conversion overflows,
                # as well as string inputs accepted by Pydantic's float coercion.
                for token in ('"Infinity"', '"-Infinity"', '"NaN"', '"1e309"', '1e309', '-1e309', 'NaN'):
                    with self.subTest(endpoint=endpoint, field=field, token=token):
                        body = json.dumps({"account_id": aid, **payload, field: "NONFINITE"})
                        body = body.replace('"NONFINITE"', token)
                        resp = self.client.post(url, content=body, headers={"Content-Type": "application/json"})
                        self.assertEqual(resp.status_code, 422, resp.text)
                        error = resp.json()
                        self.assertEqual(error["error"], "validation_error")
                        self.assertEqual(error["detail"][0]["loc"], ["body", field])
                        self.assertEqual(error["detail"][0]["type"], "finite_number")
                        json.dumps(error, allow_nan=False)
            self.assertEqual(self.client.get(url, params={"account_id": aid}).json()["total"], before)
        snapshot = self.client.get("/api/v1/portfolio/snapshot", params={
            "account_id": aid, "as_of": "2026-01-03", "include_realtime": False,
        })
        self.assertEqual(snapshot.status_code, 200, snapshot.text)
        self.assertEqual(snapshot.json()["accounts"][0]["positions"][0]["quantity"], 10)
        self.assertIsNotNone(snapshot.json()["total_equity"])

    def test_validation_error_serializes_nested_non_finite_input(self) -> None:
        body = ('{"account_id": 1, "symbol": "600519", "trade_date": "2026-01-02", '
                '"side": {"nested": [1e309]}, "quantity": 10, "price": -1.5}')
        resp = self.client.post("/api/v1/portfolio/trades", content=body,
                                headers={"Content-Type": "application/json"})
        self.assertEqual(resp.status_code, 422, resp.text)
        errors = {item["loc"][-1]: item for item in resp.json()["detail"]}
        self.assertEqual(errors["side"]["input"], {"nested": ["inf"]})
        self.assertEqual(errors["price"]["input"], -1.5)
        json.dumps(resp.json(), allow_nan=False)

    def test_account_event_snapshot_flow(self) -> None:
        create_resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Main", "broker": "Demo", "market": "cn", "base_currency": "CNY"},
        )
        self.assertEqual(create_resp.status_code, 200)
        account_id = create_resp.json()["id"]

        list_resp = self.client.get("/api/v1/portfolio/accounts")
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(len(list_resp.json()["accounts"]), 1)

        cash_resp = self.client.post(
            "/api/v1/portfolio/cash-ledger",
            json={
                "account_id": account_id,
                "event_date": "2026-01-01",
                "direction": "in",
                "amount": 10000,
                "currency": "CNY",
            },
        )
        self.assertEqual(cash_resp.status_code, 200)

        trade_resp = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": account_id,
                "symbol": "600519",
                "trade_date": "2026-01-02",
                "side": "buy",
                "quantity": 100,
                "price": 100,
                "fee": 0,
                "tax": 0,
                "market": "cn",
                "currency": "CNY",
            },
        )
        self.assertEqual(trade_resp.status_code, 200)
        self._save_close("600519", date(2026, 1, 3), 110.0)

        snapshot_resp = self.client.get(
            "/api/v1/portfolio/snapshot",
            params={"account_id": account_id, "as_of": "2026-01-03"},
        )
        self.assertEqual(snapshot_resp.status_code, 200)
        payload = snapshot_resp.json()
        self.assertEqual(payload["account_count"], 1)
        self.assertEqual(payload["cost_method"], "fifo")
        account_snapshot = payload["accounts"][0]
        self.assertAlmostEqual(account_snapshot["total_cash"], 0.0, places=6)
        self.assertAlmostEqual(account_snapshot["total_market_value"], 11000.0, places=6)
        self.assertAlmostEqual(account_snapshot["total_equity"], 11000.0, places=6)

    def test_snapshot_exposes_per_account_values_in_aggregate_currency(self) -> None:
        cn_id = self._create_position(name="CNY Account", quantity=1)
        us_id = self._create_position(name="USD Account", symbol="AAPL", quantity=1, market="us", currency="USD")
        self._save_close("600519", date(2026, 1, 3), 70)
        self._save_close("AAPL", date(2026, 1, 3), 100)
        service = PortfolioService()

        for stale in (False, True):
            with self.subTest(fx_stale=stale):
                service.repo.save_fx_rate(
                    from_currency="USD", to_currency="CNY", rate_date=date(2026, 1, 3),
                    rate=7, source="manual", is_stale=stale,
                )
                response = self.client.get(
                    "/api/v1/portfolio/snapshot",
                    params={"as_of": "2026-01-03", "include_realtime": False},
                )
                self.assertEqual(response.status_code, 200, response.text)
                snapshot = response.json()
                accounts = {item["account_id"]: item for item in snapshot["accounts"]}
                self.assertEqual(snapshot["currency"], "CNY")
                self.assertEqual(snapshot["total_market_value"], 770)
                self.assertEqual(snapshot["fx_stale"], stale)
                self.assertEqual(accounts[cn_id]["total_market_value_aggregate"], 70)
                self.assertEqual(accounts[us_id]["total_market_value_aggregate"], 700)
                self.assertEqual(accounts[us_id]["total_market_value"], 100)
                self.assertEqual(accounts[us_id]["positions"][0]["market_value_base"], 100)

                response = self.client.get(
                    "/api/v1/portfolio/snapshot",
                    params={"account_id": us_id, "as_of": "2026-01-03", "include_realtime": False},
                )
                self.assertEqual(response.status_code, 200, response.text)
                selected = response.json()
                self.assertEqual(selected["total_market_value"], 700)
                self.assertEqual(selected["accounts"][0]["total_market_value_aggregate"], 700)

    def test_historical_exchange_today_uses_end_of_day_before_and_after_close(self) -> None:
        aid = self._create_position(symbol="AAPL", market="us", currency="USD")
        self._save_close("AAPL", date(2026, 1, 9), 118)
        self._save_close("AAPL", date(2026, 1, 13), 130)
        params = {"account_id": aid, "as_of": "2026-01-12", "include_realtime": False}
        with patch("src.services.portfolio_service.date", wraps=date) as clock, patch(
            "src.services.portfolio_service.datetime",
        ) as instant:
            clock.today.return_value = date(2026, 1, 13)
            # Both New York noon and close are already January 13 in Shanghai.
            for hour in (17, 21):
                with self.subTest(hour=hour):
                    instant.now.return_value = datetime(2026, 1, 12, hour, tzinfo=timezone.utc)
                    response = self.client.get("/api/v1/portfolio/snapshot", params=params)
                    self.assertEqual(response.status_code, 200, response.text)
                    pos = response.json()["accounts"][0]["positions"][0]
                    self.assertEqual(pos["price_date"], "2026-01-09")
                    self.assertTrue(pos["price_stale"])

    def test_weekend_close_recomputes_staleness_without_looking_ahead(self) -> None:
        aid = self._create_position()
        friday, sunday, monday = date(2026, 1, 9), date(2026, 1, 11), date(2026, 1, 12)
        self._save_close("600519", friday, 118.0)
        self._save_close("600519", date(2026, 1, 13), 130.0)
        for day, stale in [(sunday, False), (monday, True), (sunday, False)]:
            with self.subTest(day=day):
                response = self.client.get(
                    "/api/v1/portfolio/snapshot",
                    params={"account_id": aid, "as_of": day.isoformat(), "include_realtime": False},
                )
                self.assertEqual(response.status_code, 200, response.text)
                position = response.json()["accounts"][0]["positions"][0]
                self.assertEqual(position["price_date"], friday.isoformat())
                self.assertTrue(position["price_available"])
                self.assertEqual(position["market_value_base"], 1180.0)
                self.assertEqual(position["price_stale"], stale)

    def test_snapshot_include_realtime_false_skips_realtime_quote(self) -> None:
        today = date.today()
        create_resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Fast", "broker": "Demo", "market": "cn", "base_currency": "CNY"},
        )
        self.assertEqual(create_resp.status_code, 200)
        account_id = create_resp.json()["id"]

        trade_resp = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": account_id,
                "symbol": "600519",
                "trade_date": today.isoformat(),
                "side": "buy",
                "quantity": 10,
                "price": 100,
                "fee": 0,
                "tax": 0,
                "market": "cn",
                "currency": "CNY",
            },
        )
        self.assertEqual(trade_resp.status_code, 200, trade_resp.text)
        self._save_close("600519", today, 118.0)

        with patch(
            "src.services.portfolio_service.PortfolioService._fetch_realtime_position_price",
            side_effect=AssertionError("include_realtime=false should not fetch realtime quote"),
        ):
            snapshot_resp = self.client.get(
                "/api/v1/portfolio/snapshot",
                params={
                    "account_id": account_id,
                    "as_of": today.isoformat(),
                    "include_realtime": "false",
                },
            )

        self.assertEqual(snapshot_resp.status_code, 200, snapshot_resp.text)
        position = snapshot_resp.json()["accounts"][0]["positions"][0]
        self.assertEqual(position["price_source"], "history_close")
        self.assertAlmostEqual(position["last_price"], 118.0, places=6)

    def test_snapshot_exposes_partial_quality_fields_for_mixed_position_markets(self) -> None:
        create_resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Mixed", "broker": "Demo", "market": "cn", "base_currency": "CNY"},
        )
        self.assertEqual(create_resp.status_code, 200)
        account_id = create_resp.json()["id"]

        trade_resp = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": account_id,
                "symbol": "7203.T",
                "trade_date": "2026-01-02",
                "side": "buy",
                "quantity": 10,
                "price": 1000,
                "fee": 0,
                "tax": 0,
                "market": "jp",
                "currency": "JPY",
            },
        )
        self.assertEqual(trade_resp.status_code, 200, trade_resp.text)
        self._save_close("7203.T", date(2026, 1, 3), 1200.0)

        snapshot_resp = self.client.get(
            "/api/v1/portfolio/snapshot",
            params={"as_of": "2026-01-03"},
        )
        self.assertEqual(snapshot_resp.status_code, 200)
        payload = snapshot_resp.json()
        self.assertEqual(payload["data_quality"], "partial")
        self.assertIn("fx_and_cost_basis_partial", payload["limitations"])
        account_snapshot = payload["accounts"][0]
        position = account_snapshot["positions"][0]

        self.assertEqual(account_snapshot["market"], "cn")
        self.assertEqual(account_snapshot["data_quality"], "partial")
        self.assertIn("fx_and_cost_basis_partial", account_snapshot["limitations"])
        self.assertEqual(position["market"], "jp")
        self.assertEqual(position["data_quality"], "partial")
        self.assertIn("realtime_quote_best_effort", position["limitations"])

    def test_delete_account_deactivates_without_hard_deleting(self) -> None:
        create_resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Mistyped", "broker": "Demo", "market": "cn", "base_currency": "CNY"},
        )
        self.assertEqual(create_resp.status_code, 200)
        account_id = create_resp.json()["id"]

        delete_resp = self.client.delete(f"/api/v1/portfolio/accounts/{account_id}")
        self.assertEqual(delete_resp.status_code, 200)
        self.assertEqual(delete_resp.json()["deleted"], 1)

        active_resp = self.client.get("/api/v1/portfolio/accounts")
        self.assertEqual(active_resp.status_code, 200)
        self.assertEqual(active_resp.json()["accounts"], [])

        inactive_resp = self.client.get(
            "/api/v1/portfolio/accounts",
            params={"include_inactive": True},
        )
        self.assertEqual(inactive_resp.status_code, 200)
        inactive_accounts = inactive_resp.json()["accounts"]
        self.assertEqual(len(inactive_accounts), 1)
        self.assertEqual(inactive_accounts[0]["id"], account_id)
        self.assertFalse(inactive_accounts[0]["is_active"])

        snapshot_resp = self.client.get(
            "/api/v1/portfolio/snapshot",
            params={"account_id": account_id, "as_of": "2026-01-03"},
        )
        self.assertEqual(snapshot_resp.status_code, 400)
        self.assertEqual(snapshot_resp.json()["error"], "validation_error")

    def test_event_lists_hide_archived_account_rows_by_default(self) -> None:
        create_resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Archived", "broker": "Demo", "market": "cn", "base_currency": "CNY"},
        )
        self.assertEqual(create_resp.status_code, 200)
        account_id = create_resp.json()["id"]

        cash_resp = self.client.post(
            "/api/v1/portfolio/cash-ledger",
            json={
                "account_id": account_id,
                "event_date": "2026-01-01",
                "direction": "in",
                "amount": 10000,
                "currency": "CNY",
            },
        )
        trade_resp = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": account_id,
                "symbol": "600519",
                "trade_date": "2026-01-02",
                "side": "buy",
                "quantity": 10,
                "price": 100,
                "fee": 0,
                "tax": 0,
                "market": "cn",
                "currency": "CNY",
            },
        )
        corp_resp = self.client.post(
            "/api/v1/portfolio/corporate-actions",
            json={
                "account_id": account_id,
                "symbol": "600519",
                "effective_date": "2026-01-03",
                "action_type": "cash_dividend",
                "market": "cn",
                "currency": "CNY",
                "cash_dividend_per_share": 1.0,
            },
        )
        self.assertEqual(cash_resp.status_code, 200)
        self.assertEqual(trade_resp.status_code, 200)
        self.assertEqual(corp_resp.status_code, 200)

        delete_resp = self.client.delete(f"/api/v1/portfolio/accounts/{account_id}")
        self.assertEqual(delete_resp.status_code, 200)

        for endpoint in (
            "/api/v1/portfolio/trades",
            "/api/v1/portfolio/cash-ledger",
            "/api/v1/portfolio/corporate-actions",
        ):
            list_resp = self.client.get(endpoint)
            self.assertEqual(list_resp.status_code, 200, list_resp.text)
            payload = list_resp.json()
            self.assertEqual(payload["total"], 0)
            self.assertEqual(payload["items"], [])

    def test_stop_loss_at_exact_threshold_after_cost_replay(self) -> None:
        day = date.today()
        account = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Replay", "market": "cn", "base_currency": "CNY"},
        )
        self.assertEqual(account.status_code, 200, account.text)
        account_id = account.json()["id"]
        trade = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": account_id, "symbol": "600519", "trade_date": day.isoformat(),
                "side": "buy", "quantity": 3, "price": 7.10, "market": "cn", "currency": "CNY",
            },
        )
        self.assertEqual(trade.status_code, 200, trade.text)
        self._save_close("600519", day, 6.39)
        with patch.multiple(
            Config.get_instance(),
            portfolio_risk_stop_loss_alert_pct=10.0,
            portfolio_risk_stop_loss_near_ratio=0.8,
        ), patch(
            "src.services.portfolio_risk_service.PortfolioRiskService._fetch_belong_boards", return_value=[]
        ), patch.object(PortfolioService, "_fetch_realtime_position_price", return_value=(None, None)):
            for method in ("fifo", "avg"):
                with self.subTest(cost_method=method):
                    response = self.client.get(
                        "/api/v1/portfolio/risk",
                        params={"account_id": account_id, "cost_method": method, "include_realtime": False},
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    stop_loss = response.json()["stop_loss"]
                    self.assertEqual(stop_loss["items"][0]["loss_pct"], 10.0)
                    self.assertEqual(stop_loss["triggered_count"], 1)
                    self.assertTrue(stop_loss["items"][0]["is_triggered"])
            alert = evaluate_portfolio_risk_alert(PortfolioRiskAlert(
                target_scope="portfolio_account", target=str(account_id),
                alert_type="portfolio_stop_loss", parameters={"mode": "breach"},
            ))
            self.assertTrue(alert["triggered"])

    def test_recurring_cost_stop_loss_from_buys_and_split(self) -> None:
        service = PortfolioService()
        day = date.today()
        aid = service.create_account(name="Recurring", broker="Demo", market="cn", base_currency="CNY")["id"]
        key = {"account_id": aid, "market": "cn", "currency": "CNY"}
        for symbol, quantity, price in [("600519", 200, 2), ("600519", 100, 4), ("000001", 1, 8)]:
            service.record_trade(
                **key, symbol=symbol, trade_date=day - timedelta(days=1), side="buy", quantity=quantity, price=price,
            )
        service.record_corporate_action(
            **key, symbol="000001", effective_date=day, action_type="split_adjustment", split_ratio=3,
        )
        rule = PortfolioRiskAlert(
            target_scope="portfolio_account", target=str(aid),
            alert_type="portfolio_stop_loss", parameters={"mode": "breach"},
        )
        with patch.multiple(
            Config.get_instance(), portfolio_risk_stop_loss_alert_pct=10.0, portfolio_risk_stop_loss_near_ratio=0.8,
        ), patch(
            "src.services.portfolio_risk_service.PortfolioRiskService._fetch_belong_boards", return_value=[],
        ), patch.object(PortfolioService, "_fetch_realtime_position_price", return_value=(None, None)):
            for close, expected in [(2.40, True), (2.4000000001, False), (2.3999999999, True)]:
                for symbol in ("600519", "000001"):
                    self._save_close(symbol, day, close)
                for method in ("fifo", "avg"):
                    with self.subTest(method=method, close=close):
                        response = self.client.get(
                            "/api/v1/portfolio/risk",
                            params={"account_id": aid, "cost_method": method, "include_realtime": False},
                        )
                        self.assertEqual(response.status_code, 200, response.text)
                        result = response.json()["stop_loss"]
                        self.assertEqual(result["near_count"], 2)
                        self.assertEqual([item["loss_pct"] for item in result["items"]], [10.0, 10.0])
                        self.assertEqual({item["symbol"]: item["is_triggered"] for item in result["items"]},
                                         {"600519": expected, "000001": expected})
                        self.assertEqual(result["triggered_count"], 2 if expected else 0)
                with self.subTest(path="alert", close=close):
                    self.assertEqual(evaluate_portfolio_risk_alert(rule)["triggered"], expected)

    def test_fractional_boundary_legacy_ledger_replays_through_api(self) -> None:
        service = PortfolioService()
        aid = service.create_account(name="Legacy", broker="Demo", market="cn", base_currency="CNY")["id"]
        key = {"account_id": aid, "market": "cn", "currency": "CNY", "symbol": "600519"}
        day = date.today()
        for offset, side, qty in [(4, "buy", 1), (3, "sell", 0.99999999), (2, "buy", 1)]:
            service.record_trade(**key, trade_date=day - timedelta(days=offset), side=side, quantity=qty, price=10)
        service.record_corporate_action(
            **key, effective_date=day - timedelta(days=1), action_type="split_adjustment", split_ratio=2,
        )
        # Seed an already accepted sale without passing through today's write validation.
        service.repo.add_trade(
            **key, trade_date=day, trade_uid=None, side="sell", quantity=2.00000002, price=5, fee=0, tax=0,
        )
        self._assert_closed_ledger(aid)

    def test_split_first_legacy_ledger_replays_through_api_and_alert(self) -> None:
        service = PortfolioService()
        aid = service.create_account(name="Split", broker="Demo", market="cn", base_currency="CNY")["id"]
        key = {"account_id": aid, "market": "cn", "currency": "CNY", "symbol": "600519"}
        day = date.today()
        service.record_trade(**key, trade_date=day - timedelta(days=4), side="buy", quantity=0.1, price=100)
        service.record_corporate_action(
            **key, effective_date=day - timedelta(days=3), action_type="split_adjustment", split_ratio=3,
        )
        service.record_trade(**key, trade_date=day - timedelta(days=2), side="sell", quantity=0.29999999, price=30)
        service.record_corporate_action(
            **key, effective_date=day - timedelta(days=1), action_type="split_adjustment", split_ratio=10,
        )
        # The old ledger already accepted the closing trade.
        service.repo.add_trade(
            **key, trade_date=day, trade_uid=None, side="sell", quantity=1e-7, price=3, fee=0, tax=0,
        )
        self._assert_closed_ledger(aid)
        alert = evaluate_portfolio_risk_alert(PortfolioRiskAlert(
            target_scope="portfolio_account", target=str(aid),
            alert_type="portfolio_stop_loss", parameters={"mode": "breach"},
        ))
        self.assertFalse(alert["triggered"])

    def _assert_closed_ledger(self, aid: int) -> None:
        for method in ("fifo", "avg"):
            for endpoint in ("snapshot", "risk"):
                with self.subTest(method=method, endpoint=endpoint):
                    response = self.client.get(
                        f"/api/v1/portfolio/{endpoint}",
                        params={"account_id": aid, "cost_method": method, "include_realtime": False},
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    if endpoint == "snapshot":
                        self.assertEqual(response.json()["accounts"][0]["positions"], [])
                    else:
                        self.assertEqual(response.json()["stop_loss"]["triggered_count"], 0)

    def test_fifo_partial_sale_stop_loss_at_and_just_below_threshold(self) -> None:
        service = PortfolioService()
        aid = service.create_account(name="Fractional", broker="Demo", market="cn", base_currency="CNY")["id"]
        day = date.today()
        for side, quantity, price in [("buy", 4.1, 105), ("buy", 0.1, 95), ("sell", 4, 100)]:
            service.record_trade(
                account_id=aid, symbol="600519", trade_date=day, side=side,
                quantity=quantity, price=price, fee=0, tax=0, market="cn", currency="CNY",
            )
        rule = PortfolioRiskAlert(
            target_scope="portfolio_account", target=str(aid),
            alert_type="portfolio_stop_loss", parameters={"mode": "breach"},
        )
        with patch.multiple(
            Config.get_instance(),
            portfolio_risk_stop_loss_alert_pct=10.0,
            portfolio_risk_stop_loss_near_ratio=0.8,
        ), patch(
            "src.services.portfolio_risk_service.PortfolioRiskService._fetch_belong_boards", return_value=[]
        ), patch.object(PortfolioService, "_fetch_realtime_position_price", return_value=(None, None)):
            # Both remaining lots hold 0.1 shares. Both losses display as 10%, only one reaches it.
            for close, expected in [(90.0, True), (90.0000000001, False)]:
                self._save_close("600519", day, close)
                with self.subTest(close=close, path="risk"):
                    response = self.client.get(
                        "/api/v1/portfolio/risk",
                        params={"account_id": aid, "cost_method": "fifo", "include_realtime": False},
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    stop = response.json()["stop_loss"]
                    self.assertEqual(stop["near_count"], 1)
                    self.assertEqual(stop["items"][0]["avg_cost"], 100.0)
                    self.assertEqual(stop["items"][0]["loss_pct"], 10.0)
                    self.assertEqual(stop["items"][0]["is_triggered"], expected)
                    self.assertEqual(stop["triggered_count"], int(expected))
                with self.subTest(close=close, path="breach"):
                    alert = evaluate_portfolio_risk_alert(rule, portfolio_service=service)
                    self.assertEqual(alert["triggered"], expected)

    def test_risk_stop_loss_precision_at_breach(self) -> None:
        day = date(2026, 1, 5)
        account = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Boundary", "market": "cn", "base_currency": "CNY"},
        )
        self.assertEqual(account.status_code, 200, account.text)
        account_id = account.json()["id"]
        for symbol, quantity, price in [
            ("600519", 10, 10.10),
            ("600520", 10, 10.10),
            ("600521", 1.0000002, 10.09),
            ("600521", 1, 10.11),
        ]:
            trade = self.client.post(
                "/api/v1/portfolio/trades",
                json={
                    "account_id": account_id, "symbol": symbol, "trade_date": day.isoformat(),
                    "side": "buy", "quantity": quantity, "price": price, "market": "cn", "currency": "CNY",
                },
            )
            self.assertEqual(trade.status_code, 200, trade.text)
        self._save_close("600519", day, 9.09)
        self._save_close("600520", day, 9.0900000001)
        self._save_close("600521", day, 9.09)
        params = {"account_id": account_id, "as_of": day.isoformat(), "include_realtime": False}
        snapshot = self.client.get("/api/v1/portfolio/snapshot", params=params)
        self.assertEqual(snapshot.status_code, 200, snapshot.text)
        for position in snapshot.json()["accounts"][0]["positions"]:
            self.assertEqual(position["avg_cost"], 10.10)
            self.assertEqual(position["last_price"], 9.09)
        with patch.multiple(
            Config.get_instance(),
            portfolio_risk_stop_loss_alert_pct=10.0,
            portfolio_risk_stop_loss_near_ratio=0.8,
        ), patch("src.services.portfolio_risk_service.PortfolioRiskService._fetch_belong_boards", return_value=[]):
            response = self.client.get("/api/v1/portfolio/risk", params=params)
        self.assertEqual(response.status_code, 200, response.text)
        stop_loss = response.json()["stop_loss"]
        self.assertEqual(stop_loss["near_count"], 3)
        items = {item["symbol"]: item for item in stop_loss["items"]}
        for symbol, triggered in [("600519", True), ("600520", False), ("600521", False)]:
            with self.subTest(symbol=symbol):
                self.assertEqual(items[symbol]["loss_pct"], 10.0)
                self.assertEqual(items[symbol]["is_triggered"], triggered)
        self.assertEqual(stop_loss["triggered_count"], 1)

    def test_default_risk_hides_archived_account_snapshot_drawdown(self) -> None:
        create_resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Archived Risk", "broker": "Demo", "market": "cn", "base_currency": "CNY"},
        )
        self.assertEqual(create_resp.status_code, 200)
        account_id = create_resp.json()["id"]

        cash_resp = self.client.post(
            "/api/v1/portfolio/cash-ledger",
            json={
                "account_id": account_id,
                "event_date": "2026-01-01",
                "direction": "in",
                "amount": 20000,
                "currency": "CNY",
            },
        )
        trade_resp = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": account_id,
                "symbol": "600519",
                "trade_date": "2026-01-01",
                "side": "buy",
                "quantity": 100,
                "price": 100,
                "fee": 0,
                "tax": 0,
                "market": "cn",
                "currency": "CNY",
            },
        )
        self.assertEqual(cash_resp.status_code, 200)
        self.assertEqual(trade_resp.status_code, 200)
        self._save_close("600519", date(2026, 1, 1), 100.0)
        self._save_close("600519", date(2026, 1, 2), 70.0)

        with patch(
            "src.services.portfolio_risk_service.PortfolioRiskService._fetch_belong_boards",
            return_value=[],
        ):
            before_archive = self.client.get(
                "/api/v1/portfolio/risk",
                params={"as_of": "2026-01-02", "cost_method": "fifo"},
            )
            self.assertEqual(before_archive.status_code, 200, before_archive.text)
            before_payload = before_archive.json()
            self.assertGreaterEqual(before_payload["drawdown"]["series_points"], 2)
            self.assertGreater(before_payload["drawdown"]["max_drawdown_pct"], 10.0)
            self.assertTrue(before_payload["drawdown"]["alert"])

            delete_resp = self.client.delete(f"/api/v1/portfolio/accounts/{account_id}")
            self.assertEqual(delete_resp.status_code, 200)

            after_archive = self.client.get(
                "/api/v1/portfolio/risk",
                params={"as_of": "2026-01-02", "cost_method": "fifo"},
            )
            self.assertEqual(after_archive.status_code, 200, after_archive.text)
            after_payload = after_archive.json()
            self.assertAlmostEqual(after_payload["concentration"]["total_market_value"], 0.0, places=6)
            self.assertEqual(after_payload["drawdown"]["series_points"], 0)
            self.assertAlmostEqual(after_payload["drawdown"]["max_drawdown_pct"], 0.0, places=6)
        self.assertAlmostEqual(after_payload["drawdown"]["current_drawdown_pct"], 0.0, places=6)
        self.assertFalse(after_payload["drawdown"]["alert"])

    def test_position_analysis_accepts_real_holding_and_passes_internal_context(self) -> None:
        account_id = self._create_position(quantity=10)
        accepted_task = SimpleNamespace(
            task_id="task-portfolio-1",
            trace_id="trace-portfolio-1",
            stock_code="600519",
            analysis_phase="intraday",
        )
        queue = MagicMock()
        queue.submit_tasks_batch.return_value = ([accepted_task], [])

        with patch(
            "src.services.portfolio_service.PortfolioService._fetch_realtime_position_price",
            return_value=(None, None),
        ), patch("api.v1.endpoints.portfolio.get_task_queue", return_value=queue):
            resp = self.client.post(
                "/api/v1/portfolio/positions/600519/analysis",
                json={"account_id": account_id, "analysis_phase": "intraday", "force": True},
            )

        self.assertEqual(resp.status_code, 202, resp.text)
        payload = resp.json()
        self.assertEqual(payload["task_id"], "task-portfolio-1")
        self.assertEqual(payload["analysis_phase"], "intraday")
        self.assertNotIn("portfolio_context", str(payload))

        args, kwargs = queue.submit_tasks_batch.call_args
        self.assertEqual(args[0], ["600519"])
        self.assertEqual(kwargs["selection_source"], "manual")
        self.assertEqual(kwargs["query_source"], "portfolio")
        self.assertEqual(kwargs["analysis_phase"], "intraday")
        self.assertTrue(kwargs["force_refresh"])
        self.assertEqual(kwargs["portfolio_context"]["account_id"], account_id)
        self.assertEqual(kwargs["portfolio_context"]["quantity"], 10.0)
        self.assertEqual(kwargs["portfolio_context"]["cost_method"], "fifo")

    def test_position_analysis_matches_exchange_suffix_position_symbol(self) -> None:
        account_id = self._create_position(symbol="600519.SH", quantity=10)
        accepted_task = SimpleNamespace(
            task_id="task-portfolio-sh",
            trace_id="trace-portfolio-sh",
            stock_code="SH600519",
            analysis_phase="auto",
        )
        queue = MagicMock()
        queue.submit_tasks_batch.return_value = ([accepted_task], [])

        with patch(
            "src.services.portfolio_service.PortfolioService._fetch_realtime_position_price",
            return_value=(None, None),
        ), patch("api.v1.endpoints.portfolio.get_task_queue", return_value=queue):
            resp = self.client.post(
                "/api/v1/portfolio/positions/600519.SH/analysis",
                json={"account_id": account_id},
            )

        self.assertEqual(resp.status_code, 202, resp.text)
        args, kwargs = queue.submit_tasks_batch.call_args
        self.assertEqual(args[0], ["SH600519"])
        self.assertEqual(kwargs["portfolio_context"]["symbol"], "SH600519")

    def test_position_analysis_matches_hk_suffix_position_symbol(self) -> None:
        account_id = self._create_position(
            symbol="1810.HK",
            quantity=10,
            market="hk",
            currency="HKD",
        )
        accepted_task = SimpleNamespace(
            task_id="task-portfolio-hk",
            trace_id="trace-portfolio-hk",
            stock_code="HK01810",
            analysis_phase="auto",
        )
        queue = MagicMock()
        queue.submit_tasks_batch.return_value = ([accepted_task], [])

        with patch(
            "src.services.portfolio_service.PortfolioService._fetch_realtime_position_price",
            return_value=(None, None),
        ), patch("api.v1.endpoints.portfolio.get_task_queue", return_value=queue):
            resp = self.client.post(
                "/api/v1/portfolio/positions/1810.HK/analysis",
                json={"account_id": account_id},
            )

        self.assertEqual(resp.status_code, 202, resp.text)
        args, kwargs = queue.submit_tasks_batch.call_args
        self.assertEqual(args[0], ["HK01810"])
        self.assertEqual(kwargs["portfolio_context"]["symbol"], "HK01810")
        self.assertEqual(kwargs["portfolio_context"]["market"], "hk")
        self.assertEqual(kwargs["portfolio_context"]["currency"], "HKD")

    def test_position_analysis_returns_404_for_missing_holding(self) -> None:
        resp = self.client.post("/api/v1/portfolio/positions/600519/analysis", json={})

        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json()["error"], "not_found")

    def test_position_analysis_requires_account_when_symbol_is_held_in_multiple_accounts(self) -> None:
        self._create_position(name="Main", quantity=10)
        self._create_position(name="Second", quantity=20)

        with patch(
            "src.services.portfolio_service.PortfolioService._fetch_realtime_position_price",
            return_value=(None, None),
        ):
            resp = self.client.post("/api/v1/portfolio/positions/600519/analysis", json={})

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"], "ambiguous_position_account")

    def test_position_analysis_duplicate_task_returns_409(self) -> None:
        account_id = self._create_position(quantity=10)
        duplicate = SimpleNamespace(stock_code="600519.SH", existing_task_id="existing-task-1")
        queue = MagicMock()
        queue.submit_tasks_batch.return_value = ([], [duplicate])

        with patch(
            "src.services.portfolio_service.PortfolioService._fetch_realtime_position_price",
            return_value=(None, None),
        ), patch("api.v1.endpoints.portfolio.get_task_queue", return_value=queue):
            resp = self.client.post(
                "/api/v1/portfolio/positions/600519/analysis",
                json={"account_id": account_id, "force": True},
            )

        self.assertEqual(resp.status_code, 409, resp.text)
        payload = resp.json()
        self.assertEqual(payload["error"], "duplicate_task")
        self.assertEqual(payload["existing_task_id"], "existing-task-1")
        self.assertTrue(queue.submit_tasks_batch.call_args.kwargs["force_refresh"])

    def test_snapshot_invalid_cost_method_returns_400(self) -> None:
        resp = self.client.get("/api/v1/portfolio/snapshot", params={"cost_method": "bad"})
        self.assertEqual(resp.status_code, 400)
        detail = resp.json()
        self.assertEqual(detail.get("error"), "validation_error")

    def test_duplicate_trade_uid_returns_409(self) -> None:
        create_resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Main", "broker": "Demo", "market": "cn", "base_currency": "CNY"},
        )
        self.assertEqual(create_resp.status_code, 200)
        account_id = create_resp.json()["id"]

        payload = {
            "account_id": account_id,
            "symbol": "600519",
            "trade_date": "2026-01-02",
            "side": "buy",
            "quantity": 10,
            "price": 100,
            "fee": 0,
            "tax": 0,
            "market": "cn",
            "currency": "CNY",
            "trade_uid": "dup-uid-1",
        }
        first = self.client.post("/api/v1/portfolio/trades", json=payload)
        self.assertEqual(first.status_code, 200)

        second = self.client.post("/api/v1/portfolio/trades", json=payload)
        self.assertEqual(second.status_code, 409)
        detail = second.json()
        self.assertEqual(detail.get("error"), "conflict")

    def test_oversell_trade_returns_409_with_business_error(self) -> None:
        create_resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Main", "broker": "Demo", "market": "cn", "base_currency": "CNY"},
        )
        self.assertEqual(create_resp.status_code, 200)
        account_id = create_resp.json()["id"]

        buy_resp = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": account_id,
                "symbol": "600519",
                "trade_date": "2026-01-02",
                "side": "buy",
                "quantity": 10,
                "price": 100,
                "fee": 0,
                "tax": 0,
                "market": "cn",
                "currency": "CNY",
            },
        )
        self.assertEqual(buy_resp.status_code, 200)

        sell_resp = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": account_id,
                "symbol": "600519",
                "trade_date": "2026-01-03",
                "side": "sell",
                "quantity": 20,
                "price": 90,
                "fee": 0,
                "tax": 0,
                "market": "cn",
                "currency": "CNY",
            },
        )
        self.assertEqual(sell_resp.status_code, 409)
        detail = sell_resp.json()
        self.assertEqual(detail.get("error"), "portfolio_oversell")
        self.assertIn("Oversell detected", detail.get("message", ""))

    def test_backdated_sell_reports_future_conflict_without_persisting(self) -> None:
        account = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Main", "broker": "Demo", "market": "cn", "base_currency": "CNY"},
        )
        self.assertEqual(account.status_code, 200, account.text)
        account_id = account.json()["id"]
        trade_url = "/api/v1/portfolio/trades"
        trade = {"account_id": account_id, "symbol": "600519", "price": 100}
        for day, side in [("2026-01-02", "buy"), ("2026-01-10", "sell")]:
            response = self.client.post(trade_url, json={**trade, "trade_date": day, "side": side, "quantity": 10})
            self.assertEqual(response.status_code, 200, response.text)

        response = self.client.post(
            trade_url, json={**trade, "trade_date": "2026-01-05", "side": "sell", "quantity": 5},
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["error"], "portfolio_oversell")
        self.assertIn("2026-01-10", response.json()["message"])

        events = self.client.get(trade_url, params={"account_id": account_id})
        self.assertEqual(events.status_code, 200, events.text)
        self.assertEqual({row["trade_date"] for row in events.json()["items"]}, {"2026-01-02", "2026-01-10"})

    def test_legacy_unnormalizable_symbol_does_not_block_valid_sell_api(self) -> None:
        account = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "US", "broker": "Demo", "market": "us", "base_currency": "USD"},
        )
        self.assertEqual(account.status_code, 200, account.text)
        account_id = account.json()["id"]
        trade_url = "/api/v1/portfolio/trades"

        for payload in [
            {"account_id": account_id, "symbol": "AAPL", "trade_date": "2026-01-02", "side": "buy", "quantity": 10, "price": 150, "market": "us", "currency": "USD"},
            {"account_id": account_id, "symbol": "INVALID.AX", "trade_date": "2026-01-10", "side": "buy", "quantity": 5, "price": 10, "market": "us", "currency": "USD"},
            {"account_id": account_id, "symbol": "INVALID.AX", "trade_date": "2026-01-10", "side": "buy", "quantity": 5, "price": 10, "market": "au", "currency": "AUD"},
        ]:
            resp = self.client.post(trade_url, json=payload)
            self.assertEqual(resp.status_code, 200, resp.text)

        sell_resp = self.client.post(
            trade_url,
            json={
                "account_id": account_id,
                "symbol": "AAPL",
                "trade_date": "2026-01-05",
                "side": "sell",
                "quantity": 5,
                "price": 160,
                "market": "us",
                "currency": "USD",
            },
        )
        self.assertEqual(sell_resp.status_code, 200, sell_resp.text)

        invalid_sell_resp = self.client.post(
            trade_url,
            json={
                "account_id": account_id,
                "symbol": "INVALID.AX",
                "trade_date": "2026-01-11",
                "side": "sell",
                "quantity": 2,
                "price": 11,
                "market": "us",
                "currency": "USD",
            },
        )
        self.assertEqual(invalid_sell_resp.status_code, 400, invalid_sell_resp.text)
        self.assertEqual(invalid_sell_resp.json()["error"], "validation_error")

        events_resp = self.client.get(trade_url, params={"account_id": account_id})
        self.assertEqual(events_resp.status_code, 200, events_resp.text)
        invalid_sells = [
            row
            for row in events_resp.json()["items"]
            if row["symbol"] == "INVALID.AX" and row["side"] == "sell"
        ]
        self.assertEqual(invalid_sells, [])

        snap_resp = self.client.get(
            "/api/v1/portfolio/snapshot",
            params={"account_id": account_id, "as_of": "2026-01-10", "cost_method": "fifo", "include_realtime": "false"},
        )
        self.assertEqual(snap_resp.status_code, 200, snap_resp.text)

        invalid_analysis_resp = self.client.post(
            "/api/v1/portfolio/positions/INVALID.AX/analysis",
            json={"account_id": account_id},
        )
        self.assertEqual(invalid_analysis_resp.status_code, 400, invalid_analysis_resp.text)
        self.assertEqual(invalid_analysis_resp.json()["error"], "validation_error")

        def fake_realtime_price(symbol: str):
            if symbol == "AAPL":
                return (180.0, "demo_rt")
            return (None, None)

        with patch(
            "src.services.portfolio_service.PortfolioService._fetch_realtime_position_price",
            side_effect=fake_realtime_price,
        ) as mock_rt, patch("api.v1.endpoints.portfolio.get_task_queue") as mock_get_queue:
            fake_task = MagicMock(
                task_id="task-aapl-1",
                trace_id="trace-aapl-1",
                stock_code="AAPL",
                analysis_phase="auto",
            )
            mock_get_queue.return_value.submit_tasks_batch.return_value = ([fake_task], [])
            valid_analysis_resp = self.client.post(
                "/api/v1/portfolio/positions/AAPL/analysis",
                json={"account_id": account_id},
            )
        self.assertEqual(valid_analysis_resp.status_code, 202, valid_analysis_resp.text)
        self.assertTrue(mock_rt.called)
        ctx = mock_get_queue.return_value.submit_tasks_batch.call_args.kwargs["portfolio_context"]
        self.assertEqual(ctx["symbol"], "AAPL")
        self.assertEqual(ctx["price_source"], "realtime_quote")
        self.assertEqual(ctx["price_provider"], "demo_rt")
        self.assertTrue(ctx["price_available"])
        self.assertFalse(ctx["price_stale"])
        self.assertAlmostEqual(ctx["unrealized_pnl_pct"], 20.0, places=6)

    def test_backdated_sell_fifo_eps_split_conflict_returns_409_and_keeps_snapshot_healthy(self) -> None:
        account = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "US", "broker": "Demo", "market": "us", "base_currency": "USD"},
        )
        self.assertEqual(account.status_code, 200, account.text)
        account_id = account.json()["id"]
        trade_url = "/api/v1/portfolio/trades"
        trade = {"account_id": account_id, "symbol": "AAPL", "market": "us", "currency": "USD", "price": 100}

        for day, side, qty in [("2026-01-02", "buy", 2.0), ("2026-01-03", "buy", 10.0)]:
            resp = self.client.post(trade_url, json={**trade, "trade_date": day, "side": side, "quantity": qty})
            self.assertEqual(resp.status_code, 200, resp.text)

        split_resp = self.client.post(
            "/api/v1/portfolio/corporate-actions",
            json={
                "account_id": account_id,
                "symbol": "AAPL",
                "market": "us",
                "currency": "USD",
                "effective_date": "2026-01-08",
                "action_type": "split_adjustment",
                "split_ratio": 10.0,
            },
        )
        self.assertEqual(split_resp.status_code, 200, split_resp.text)

        later_sell = self.client.post(
            trade_url,
            json={**trade, "trade_date": "2026-01-10", "side": "sell", "quantity": 100.00000008},
        )
        self.assertEqual(later_sell.status_code, 200, later_sell.text)

        backfill_resp = self.client.post(
            trade_url,
            json={**trade, "trade_date": "2026-01-05", "side": "sell", "quantity": 1.99999999},
        )
        self.assertEqual(backfill_resp.status_code, 409, backfill_resp.text)
        self.assertEqual(backfill_resp.json()["error"], "portfolio_oversell")
        self.assertIn("2026-01-10", backfill_resp.json()["message"])

        snap_resp = self.client.get(
            "/api/v1/portfolio/snapshot",
            params={"account_id": account_id, "as_of": "2026-01-10", "cost_method": "fifo", "include_realtime": "false"},
        )
        self.assertEqual(snap_resp.status_code, 200, snap_resp.text)

    def test_duplicate_full_close_sell_still_returns_conflict(self) -> None:
        create_resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Main", "broker": "Demo", "market": "cn", "base_currency": "CNY"},
        )
        self.assertEqual(create_resp.status_code, 200)
        account_id = create_resp.json()["id"]

        buy_resp = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": account_id,
                "symbol": "600519",
                "trade_date": "2026-01-01",
                "side": "buy",
                "quantity": 10,
                "price": 100,
                "fee": 0,
                "tax": 0,
                "market": "cn",
                "currency": "CNY",
            },
        )
        self.assertEqual(buy_resp.status_code, 200)

        payload = {
            "account_id": account_id,
            "symbol": "600519",
            "trade_date": "2026-01-02",
            "side": "sell",
            "quantity": 10,
            "price": 90,
            "fee": 0,
            "tax": 0,
            "market": "cn",
            "currency": "CNY",
            "trade_uid": "dup-full-close-sell-1",
        }
        first_sell = self.client.post("/api/v1/portfolio/trades", json=payload)
        self.assertEqual(first_sell.status_code, 200)

        second_sell = self.client.post("/api/v1/portfolio/trades", json=payload)
        self.assertEqual(second_sell.status_code, 409)
        detail = second_sell.json()
        self.assertEqual(detail.get("error"), "conflict")
        self.assertIn("Duplicate trade_uid", detail.get("message", ""))

    def test_event_list_endpoints_and_filters(self) -> None:
        create_resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Main", "broker": "Demo", "market": "cn", "base_currency": "CNY"},
        )
        self.assertEqual(create_resp.status_code, 200)
        account_id = create_resp.json()["id"]

        cash_resp = self.client.post(
            "/api/v1/portfolio/cash-ledger",
            json={
                "account_id": account_id,
                "event_date": "2026-01-01",
                "direction": "in",
                "amount": 10000,
                "currency": "CNY",
            },
        )
        self.assertEqual(cash_resp.status_code, 200)

        trade_payload = {
            "account_id": account_id,
            "symbol": "600519",
            "side": "buy",
            "quantity": 10,
            "price": 100,
            "fee": 1,
            "tax": 0,
            "market": "cn",
            "currency": "CNY",
        }
        self.assertEqual(
            self.client.post("/api/v1/portfolio/trades", json={**trade_payload, "trade_date": "2026-01-02"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post("/api/v1/portfolio/trades", json={**trade_payload, "trade_date": "2026-01-03"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/portfolio/corporate-actions",
                json={
                    "account_id": account_id,
                    "symbol": "600519",
                    "effective_date": "2026-01-04",
                    "action_type": "cash_dividend",
                    "market": "cn",
                    "currency": "CNY",
                    "cash_dividend_per_share": 0.5,
                },
            ).status_code,
            200,
        )

        trades_resp = self.client.get(
            "/api/v1/portfolio/trades",
            params={"account_id": account_id, "page": 1, "page_size": 1},
        )
        self.assertEqual(trades_resp.status_code, 200)
        trades_payload = trades_resp.json()
        self.assertEqual(trades_payload["total"], 2)
        self.assertEqual(len(trades_payload["items"]), 1)
        self.assertEqual(trades_payload["items"][0]["trade_date"], "2026-01-03")

        cash_list_resp = self.client.get(
            "/api/v1/portfolio/cash-ledger",
            params={"account_id": account_id, "direction": "in"},
        )
        self.assertEqual(cash_list_resp.status_code, 200)
        cash_payload = cash_list_resp.json()
        self.assertEqual(cash_payload["total"], 1)
        self.assertEqual(cash_payload["items"][0]["direction"], "in")

        corp_list_resp = self.client.get(
            "/api/v1/portfolio/corporate-actions",
            params={"account_id": account_id, "action_type": "cash_dividend"},
        )
        self.assertEqual(corp_list_resp.status_code, 200)
        corp_payload = corp_list_resp.json()
        self.assertEqual(corp_payload["total"], 1)
        self.assertEqual(corp_payload["items"][0]["action_type"], "cash_dividend")

    def test_delete_event_endpoints_remove_records_and_allow_snapshot_recovery(self) -> None:
        create_resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Main", "broker": "Demo", "market": "cn", "base_currency": "CNY"},
        )
        self.assertEqual(create_resp.status_code, 200)
        account_id = create_resp.json()["id"]

        cash_resp = self.client.post(
            "/api/v1/portfolio/cash-ledger",
            json={
                "account_id": account_id,
                "event_date": "2026-01-01",
                "direction": "in",
                "amount": 10000,
                "currency": "CNY",
            },
        )
        trade_resp = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": account_id,
                "symbol": "600519",
                "trade_date": "2026-01-02",
                "side": "buy",
                "quantity": 10,
                "price": 100,
                "fee": 0,
                "tax": 0,
                "market": "cn",
                "currency": "CNY",
            },
        )
        corp_resp = self.client.post(
            "/api/v1/portfolio/corporate-actions",
            json={
                "account_id": account_id,
                "symbol": "600519",
                "effective_date": "2026-01-03",
                "action_type": "cash_dividend",
                "market": "cn",
                "currency": "CNY",
                "cash_dividend_per_share": 1.0,
            },
        )
        self.assertEqual(cash_resp.status_code, 200)
        self.assertEqual(trade_resp.status_code, 200)
        self.assertEqual(corp_resp.status_code, 200)

        self._save_close("600519", date(2026, 1, 3), 100.0)
        snapshot_before = self.client.get(
            "/api/v1/portfolio/snapshot",
            params={"account_id": account_id, "as_of": "2026-01-03"},
        )
        self.assertEqual(snapshot_before.status_code, 200)
        self.assertEqual(snapshot_before.json()["accounts"][0]["positions"][0]["quantity"], 10.0)

        delete_trade = self.client.delete(f"/api/v1/portfolio/trades/{trade_resp.json()['id']}")
        self.assertEqual(delete_trade.status_code, 200)
        self.assertEqual(delete_trade.json()["deleted"], 1)

        snapshot_after_trade = self.client.get(
            "/api/v1/portfolio/snapshot",
            params={"account_id": account_id, "as_of": "2026-01-03"},
        )
        self.assertEqual(snapshot_after_trade.status_code, 200)
        self.assertEqual(snapshot_after_trade.json()["accounts"][0]["positions"], [])

        delete_cash = self.client.delete(f"/api/v1/portfolio/cash-ledger/{cash_resp.json()['id']}")
        self.assertEqual(delete_cash.status_code, 200)
        self.assertEqual(delete_cash.json()["deleted"], 1)

        delete_corp = self.client.delete(f"/api/v1/portfolio/corporate-actions/{corp_resp.json()['id']}")
        self.assertEqual(delete_corp.status_code, 200)
        self.assertEqual(delete_corp.json()["deleted"], 1)

        missing_trade = self.client.delete("/api/v1/portfolio/trades/999999")
        self.assertEqual(missing_trade.status_code, 404)

    def test_create_trade_busy_returns_409(self) -> None:
        with patch(
            "api.v1.endpoints.portfolio.PortfolioService.record_trade",
            side_effect=PortfolioBusyError("Portfolio ledger is busy; please retry shortly."),
        ):
            resp = self.client.post(
                "/api/v1/portfolio/trades",
                json={
                    "account_id": 1,
                    "symbol": "600519",
                    "trade_date": "2026-01-02",
                    "side": "buy",
                    "quantity": 10,
                    "price": 100,
                    "fee": 0,
                    "tax": 0,
                    "market": "cn",
                    "currency": "CNY",
                },
            )

        self.assertEqual(resp.status_code, 409)
        detail = resp.json()
        self.assertEqual(detail.get("error"), "portfolio_busy")

    def test_delete_trade_busy_returns_409(self) -> None:
        with patch(
            "api.v1.endpoints.portfolio.PortfolioService.delete_trade_event",
            side_effect=PortfolioBusyError("Portfolio ledger is busy; please retry shortly."),
        ):
            resp = self.client.delete("/api/v1/portfolio/trades/1")

        self.assertEqual(resp.status_code, 409)
        detail = resp.json()
        self.assertEqual(detail.get("error"), "portfolio_busy")

    def test_create_cash_ledger_busy_returns_409(self) -> None:
        with patch(
            "api.v1.endpoints.portfolio.PortfolioService.record_cash_ledger",
            side_effect=PortfolioBusyError("Portfolio ledger is busy; please retry shortly."),
        ):
            resp = self.client.post(
                "/api/v1/portfolio/cash-ledger",
                json={
                    "account_id": 1,
                    "event_date": "2026-01-02",
                    "direction": "in",
                    "amount": 1000,
                    "currency": "CNY",
                },
            )

        self.assertEqual(resp.status_code, 409)
        detail = resp.json()
        self.assertEqual(detail.get("error"), "portfolio_busy")

    def test_delete_cash_ledger_busy_returns_409(self) -> None:
        with patch(
            "api.v1.endpoints.portfolio.PortfolioService.delete_cash_ledger_event",
            side_effect=PortfolioBusyError("Portfolio ledger is busy; please retry shortly."),
        ):
            resp = self.client.delete("/api/v1/portfolio/cash-ledger/1")

        self.assertEqual(resp.status_code, 409)
        detail = resp.json()
        self.assertEqual(detail.get("error"), "portfolio_busy")

    def test_create_corporate_action_busy_returns_409(self) -> None:
        with patch(
            "api.v1.endpoints.portfolio.PortfolioService.record_corporate_action",
            side_effect=PortfolioBusyError("Portfolio ledger is busy; please retry shortly."),
        ):
            resp = self.client.post(
                "/api/v1/portfolio/corporate-actions",
                json={
                    "account_id": 1,
                    "symbol": "600519",
                    "effective_date": "2026-01-02",
                    "action_type": "split_adjustment",
                    "market": "cn",
                    "currency": "CNY",
                    "split_ratio": 2.0,
                },
            )

        self.assertEqual(resp.status_code, 409)
        detail = resp.json()
        self.assertEqual(detail.get("error"), "portfolio_busy")

    def test_delete_corporate_action_busy_returns_409(self) -> None:
        with patch(
            "api.v1.endpoints.portfolio.PortfolioService.delete_corporate_action_event",
            side_effect=PortfolioBusyError("Portfolio ledger is busy; please retry shortly."),
        ):
            resp = self.client.delete("/api/v1/portfolio/corporate-actions/1")

        self.assertEqual(resp.status_code, 409)
        detail = resp.json()
        self.assertEqual(detail.get("error"), "portfolio_busy")

    def test_csv_broker_list_endpoint(self) -> None:
        resp = self.client.get("/api/v1/portfolio/imports/csv/brokers")
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        brokers = {item["broker"] for item in payload["brokers"]}
        self.assertIn("huatai", brokers)
        self.assertIn("citic", brokers)
        self.assertIn("cmb", brokers)

    def test_event_list_invalid_page_size_returns_422(self) -> None:
        resp = self.client.get("/api/v1/portfolio/trades", params={"page_size": 101})
        self.assertEqual(resp.status_code, 422)

    def test_delete_and_reverse_split_oversell_return_409_and_keep_snapshot_healthy(self) -> None:
        acc_resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Timeline", "broker": "Demo", "market": "us", "base_currency": "USD"},
        )
        self.assertEqual(acc_resp.status_code, 200)
        account_id = acc_resp.json()["id"]

        buy_resp = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": account_id,
                "symbol": "AAPL",
                "trade_date": "2026-01-02",
                "side": "buy",
                "quantity": 10,
                "price": 100,
                "fee": 0,
                "tax": 0,
                "market": "us",
                "currency": "USD",
            },
        )
        split_resp = self.client.post(
            "/api/v1/portfolio/corporate-actions",
            json={
                "account_id": account_id,
                "symbol": "AAPL",
                "effective_date": "2026-01-05",
                "action_type": "split_adjustment",
                "market": "us",
                "currency": "USD",
                "split_ratio": 2.0,
            },
        )
        sell_resp = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": account_id,
                "symbol": "AAPL",
                "trade_date": "2026-01-10",
                "side": "sell",
                "quantity": 15,
                "price": 60,
                "fee": 0,
                "tax": 0,
                "market": "us",
                "currency": "USD",
            },
        )
        self.assertEqual(buy_resp.status_code, 200)
        self.assertEqual(split_resp.status_code, 200)
        self.assertEqual(sell_resp.status_code, 200)

        del_buy = self.client.delete(f"/api/v1/portfolio/trades/{buy_resp.json()['id']}")
        self.assertEqual(del_buy.status_code, 409)
        self.assertEqual(del_buy.json().get("error"), "portfolio_oversell")

        del_split = self.client.delete(f"/api/v1/portfolio/corporate-actions/{split_resp.json()['id']}")
        self.assertEqual(del_split.status_code, 409)
        self.assertEqual(del_split.json().get("error"), "portfolio_oversell")

        rev_split = self.client.post(
            "/api/v1/portfolio/corporate-actions",
            json={
                "account_id": account_id,
                "symbol": "AAPL",
                "effective_date": "2026-01-07",
                "action_type": "split_adjustment",
                "market": "us",
                "currency": "USD",
                "split_ratio": 0.25,
            },
        )
        self.assertEqual(rev_split.status_code, 409)
        self.assertEqual(rev_split.json().get("error"), "portfolio_oversell")

        snap = self.client.get(
            "/api/v1/portfolio/snapshot",
            params={"account_id": account_id, "as_of": "2026-01-10"},
        )
        self.assertEqual(snap.status_code, 200)
        self.assertEqual(snap.json()["accounts"][0]["positions"][0]["quantity"], 5.0)


    def test_account_endpoints_expose_stable_ledger_scope_that_changes_for_backup_clone(self) -> None:
        create_resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Primary", "broker": "IBKR", "market": "us", "base_currency": "USD"},
        )
        self.assertEqual(create_resp.status_code, 200)
        created = create_resp.json()
        self.assertTrue(created.get("ledger_scope"))

        list_resp = self.client.get("/api/v1/portfolio/accounts")
        self.assertEqual(list_resp.status_code, 200)
        listed = list_resp.json()["accounts"][0]
        self.assertEqual(listed["ledger_scope"], created["ledger_scope"])

        update_resp = self.client.put(
            f"/api/v1/portfolio/accounts/{created['id']}",
            json={"broker": "Schwab"},
        )
        self.assertEqual(update_resp.status_code, 200)
        self.assertEqual(update_resp.json()["ledger_scope"], created["ledger_scope"])

        trade_resp = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": created["id"],
                "symbol": "AAPL",
                "trade_date": "2026-01-02",
                "side": "buy",
                "quantity": 10,
                "price": 185.0,
            },
        )
        self.assertEqual(trade_resp.status_code, 200)
        post_trade_scope = trade_resp.json()["ledger_scope"]
        self.assertTrue(post_trade_scope)
        self.assertNotEqual(post_trade_scope, created["ledger_scope"])

        after_trade_list = self.client.get("/api/v1/portfolio/accounts").json()["accounts"][0]
        self.assertEqual(after_trade_list["ledger_scope"], post_trade_scope)
        self.assertIn(created["ledger_scope"], after_trade_list["previous_ledger_scopes"])

        # Pointing the API to a backup clone rotates ledger_scope and clears previous_ledger_scopes.
        clone_db = self.data_dir / "portfolio_api_clone.db"
        DatabaseManager.reset_instance()
        shutil.copyfile(self.db_path, clone_db)
        os.environ["DATABASE_PATH"] = str(clone_db)
        Config.reset_instance()
        DatabaseManager.reset_instance()

        clone_list_resp = self.client.get("/api/v1/portfolio/accounts")
        self.assertEqual(clone_list_resp.status_code, 200)
        clone_account = clone_list_resp.json()["accounts"][0]
        self.assertEqual(clone_account["id"], created["id"])
        self.assertEqual(clone_account["created_at"], created["created_at"])
        self.assertNotEqual(clone_account["ledger_scope"], created["ledger_scope"])
        self.assertNotEqual(clone_account["ledger_scope"], post_trade_scope)
        self.assertEqual(clone_account["previous_ledger_scopes"], [])

        # Overwriting the original DB file in-place (preserving inode) with an
        # independently mutated legacy backup also rotates ledger_scope and clears lineage.
        os.environ["DATABASE_PATH"] = str(self.db_path)
        Config.reset_instance()
        DatabaseManager.reset_instance()
        legacy_backup = self.data_dir / "portfolio_api_legacy_backup.db"
        shutil.copyfile(self.db_path, legacy_backup)
        with closing(sqlite3.connect(legacy_backup)) as conn:
            conn.execute(
                "UPDATE portfolio_trades SET quantity = 99.0 WHERE account_id = ?",
                (created["id"],),
            )
            conn.commit()
        ino_before = os.stat(self.db_path).st_ino
        shutil.copyfile(legacy_backup, self.db_path)
        self.assertEqual(os.stat(self.db_path).st_ino, ino_before)
        DatabaseManager.reset_instance()

        overwritten_account = self.client.get("/api/v1/portfolio/accounts").json()["accounts"][0]
        self.assertNotEqual(overwritten_account["ledger_scope"], created["ledger_scope"])
        self.assertNotEqual(overwritten_account["ledger_scope"], post_trade_scope)
        self.assertEqual(overwritten_account["previous_ledger_scopes"], [])



if __name__ == "__main__":
    unittest.main()
