# -*- coding: utf-8 -*-
"""PR2 tests for portfolio CSV import, risk thresholds and FX stale fallback."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
from fastapi.testclient import TestClient
from sqlalchemy import event, select


import src.auth as auth
from api.app import create_app
from src.config import Config
from src.services.decision_signal_service import DecisionSignalService
from src.services.portfolio_import_service import PortfolioImportService
from src.services.portfolio_risk_service import PortfolioRiskService
from src.services.portfolio_service import PortfolioBusyError, PortfolioService
from src.storage import DatabaseManager, PortfolioDailySnapshot, PortfolioPositionLot


def _reset_auth_globals() -> None:
    auth._auth_enabled = None
    auth._session_secret = None
    auth._password_hash_salt = None
    auth._password_hash_stored = None
    auth._rate_limit = {}


class PortfolioStopLossTestCase(unittest.TestCase):
    def test_stop_loss_precision_at_both_thresholds(self) -> None:
        thresholds = {"stop_loss_alert_pct": 10.0, "stop_loss_near_ratio": 0.8}
        for price, near, triggered in [
            (9.29201, 0, 0),
            (9.292, 1, 0),
            (9.09001, 1, 0),
            (9.0900000001, 1, 0),  # Displays as 10%, but still below the threshold.
            (9.09, 1, 1),
            (9.08, 1, 1),
        ]:
            with self.subTest(price=price):
                position = {"avg_cost": 10.10, "last_price": price}
                snapshot = {"accounts": [{"positions": [position]}]}
                result = PortfolioRiskService._build_stop_loss(snapshot, thresholds)
                self.assertEqual(result["near_alert"], bool(near))
                self.assertEqual(result["near_count"], near)
                self.assertEqual(result["triggered_count"], triggered)

    def test_stop_loss_precision_counts_all_accounts_before_truncation(self) -> None:
        snapshot = {"accounts": [
            {"account_id": 1, "positions": []},
            {"account_id": 2, "positions": [
                {"symbol": "ZERO", "avg_cost": 0, "last_price": 0},
                {"symbol": "FIRST", "avg_cost": 10.10, "last_price": 9.09},
            ]},
            {"account_id": 3, "positions": [
                {"symbol": f"S{i}", "avg_cost": 10.10, "last_price": 9.09} for i in range(20)
            ]},
        ]}
        result = PortfolioRiskService._build_stop_loss(
            snapshot, {"stop_loss_alert_pct": 10.0, "stop_loss_near_ratio": 0.8}
        )
        self.assertEqual(result["near_count"], 21)
        self.assertEqual(result["triggered_count"], 21)
        self.assertEqual(len(result["items"]), 20)
        self.assertEqual({item["account_id"] for item in result["items"]}, {2, 3})


class PortfolioPr2TestCase(unittest.TestCase):
    """End-to-end style tests for PR2 import, dedup, risk and fx behavior."""

    def setUp(self) -> None:
        _reset_auth_globals()
        self.temp_dir = tempfile.TemporaryDirectory()
        data_dir = Path(self.temp_dir.name)
        self.env_path = data_dir / ".env"
        self.db_path = data_dir / "portfolio_pr2_test.db"
        self.env_path.write_text(
            "\n".join(
                [
                    "STOCK_LIST=600519",
                    "GEMINI_API_KEY=test",
                    "ADMIN_AUTH_ENABLED=false",
                    "PORTFOLIO_RISK_CONCENTRATION_ALERT_PCT=70.0",
                    "PORTFOLIO_RISK_DRAWDOWN_ALERT_PCT=10.0",
                    "PORTFOLIO_RISK_STOP_LOSS_ALERT_PCT=25.0",
                    "PORTFOLIO_RISK_STOP_LOSS_NEAR_RATIO=0.8",
                    "PORTFOLIO_RISK_LOOKBACK_DAYS=365",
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

        self.db = DatabaseManager.get_instance()
        self.service = PortfolioService()
        self.import_service = PortfolioImportService(portfolio_service=self.service)
        self.risk_service = PortfolioRiskService(portfolio_service=self.service)
        self._board_fetch_patcher = patch.object(PortfolioRiskService, "_fetch_belong_boards", return_value=[])
        self._board_fetch_patcher.start()
        self.client = TestClient(create_app(static_dir=data_dir / "empty-static"))

    def tearDown(self) -> None:
        DatabaseManager.reset_instance()
        Config.reset_instance()
        os.environ.pop("ENV_FILE", None)
        os.environ.pop("DATABASE_PATH", None)
        self._board_fetch_patcher.stop()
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
        self.db.save_daily_data(df, code=symbol, data_source="portfolio-pr2-test")

    def _create_position(self, account_id: int, symbol: str, price: float = 100.0, *, market: str = "cn") -> None:
        self.service.record_trade(
            account_id=account_id,
            symbol=symbol,
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=10,
            price=price,
            market=market,
            currency="CNY" if market == "cn" else "USD",
        )
        self._save_close(symbol, date(2026, 1, 1), price)

    def _create_signal(self, symbol: str, action: str, **overrides) -> dict:
        payload = {
            "stock_code": symbol,
            "stock_name": symbol,
            "market": "cn",
            "source_type": "manual",
            "trace_id": f"signal-{symbol}-{action}-{len(overrides)}",
            "trigger_source": "api",
            "action": action,
            "reason": f"{symbol} {action} reason",
            "status": "active",
        }
        payload.update(overrides)
        return DecisionSignalService().create_signal(payload)["item"]

    @staticmethod
    def _csv_bytes(with_trade_uid: bool = True) -> bytes:
        if with_trade_uid:
            csv_text = (
                "成交日期,证券代码,买卖标志,成交数量,成交均价,成交编号,手续费,印花税\n"
                "2026-01-02,600519,买入,10,100,HT-001,1,0\n"
            )
        else:
            csv_text = (
                "成交日期,证券代码,买卖标志,成交数量,成交均价,手续费,印花税\n"
                "2026-01-02,600519,买入,10,100,1,0\n"
            )
        return csv_text.encode("utf-8")

    def test_import_dedup_trade_uid_and_hash(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]

        parsed_uid = self.import_service.parse_trade_csv(broker="huatai", content=self._csv_bytes(with_trade_uid=True))
        first_uid = self.import_service.commit_trade_records(
            account_id=aid,
            broker="huatai",
            records=parsed_uid["records"],
        )
        second_uid = self.import_service.commit_trade_records(
            account_id=aid,
            broker="huatai",
            records=parsed_uid["records"],
        )
        self.assertEqual(first_uid["inserted_count"], 1)
        self.assertEqual(second_uid["duplicate_count"], 1)

        parsed_hash = self.import_service.parse_trade_csv(
            broker="huatai",
            content=self._csv_bytes(with_trade_uid=False),
        )
        first_hash = self.import_service.commit_trade_records(
            account_id=aid,
            broker="huatai",
            records=parsed_hash["records"],
        )
        second_hash = self.import_service.commit_trade_records(
            account_id=aid,
            broker="huatai",
            records=parsed_hash["records"],
        )
        self.assertEqual(first_hash["inserted_count"], 0)
        self.assertEqual(first_hash["duplicate_count"], 1)
        self.assertEqual(second_hash["inserted_count"], 0)

    def test_csv_rejects_non_finite_numbers_before_any_write(self) -> None:
        aid = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")["id"]
        header = "成交日期,证券代码,买卖标志,成交数量,成交均价,手续费,印花税"
        fields = {"quantity": 3, "price": 4, "手续费": 5, "印花税": 6}
        for field, index in fields.items():
            for token in ("Infinity", "-inf", "NaN", "+NaN", "1e309"):
                row = ["2026-01-02", "000001", "买入", "10", "100", "0", "0"]
                row[index] = token
                # A valid first row must not be partially committed when a
                # later row fails numeric validation.
                content = (header + "\n2026-01-02,600519,买入,10,100,0,0\n" + ",".join(row) + "\n").encode()
                for endpoint, dry_run in (("parse", True), ("commit", True), ("commit", False)):
                    with self.subTest(field=field, token=token, endpoint=endpoint, dry_run=dry_run):
                        resp = self.client.post(
                            f"/api/v1/portfolio/imports/csv/{endpoint}",
                            data={"broker": "huatai", "account_id": aid, "dry_run": str(dry_run).lower()},
                            files={"file": ("trades.csv", content, "text/csv")},
                        )
                        self.assertEqual(resp.status_code, 400, resp.text)
                        self.assertIn(f"CSV row 3: {field} must be finite", resp.json()["message"])
        self.assertEqual(self.service.list_trade_events(account_id=aid)["total"], 0)

    def test_csv_rejects_overflow_in_combined_fees_and_taxes(self) -> None:
        for columns, field in (("手续费,佣金", "fee"), ("印花税,税费", "tax")):
            with self.subTest(field=field):
                content = ("成交日期,证券代码,买卖标志,成交数量,成交均价," + columns
                           + "\n2026-01-02,600519,买入,10,100,1e308,1e308\n").encode()
                with self.assertRaisesRegex(ValueError, f"CSV row 2: {field} must be finite"):
                    self.import_service.parse_trade_csv(broker="huatai", content=content)

    def test_import_records_reject_non_finite_numbers_in_dry_run_and_commit(self) -> None:
        aid = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")["id"]
        record = self.import_service.parse_trade_csv(broker="huatai", content=self._csv_bytes())["records"][0]
        for field in ("quantity", "price", "fee", "tax"):
            for value in (float("inf"), float("-inf"), float("nan")):
                for dry_run in (True, False):
                    with self.subTest(field=field, value=value, dry_run=dry_run):
                        result = self.import_service.commit_trade_records(
                            account_id=aid, broker="huatai", records=[{**record, field: value}], dry_run=dry_run,
                        )
                        self.assertEqual(result["inserted_count"], 0)
                        self.assertEqual(result["failed_count"], 1)
                        self.assertIn(f"{field} must be finite", result["errors"][0])
        self.assertEqual(self.service.list_trade_events(account_id=aid)["total"], 0)

    def test_csv_accepts_finite_scientific_notation_and_blank_optional_fees(self) -> None:
        content = ("成交日期,证券代码,买卖标志,成交数量,成交均价,手续费,印花税\n"
                   '2026-01-02,000001,买入,"1,000",1e2,,0\n').encode()
        parsed = self.import_service.parse_trade_csv(broker="huatai", content=content)
        self.assertEqual(parsed["record_count"], 1)
        record = parsed["records"][0]
        self.assertEqual(record["symbol"], "000001")
        self.assertEqual((record["quantity"], record["price"], record["fee"], record["tax"]), (1000, 100, 0, 0))

    def test_import_side_parser_avoids_false_sell_match(self) -> None:
        csv_text = (
            "成交日期,证券代码,买卖标志,成交数量,成交均价,成交编号\n"
            "2026-01-02,600519,Asset Transfer,10,100,HT-002\n"
        )
        parsed = self.import_service.parse_trade_csv(
            broker="huatai",
            content=csv_text.encode("utf-8"),
        )
        self.assertEqual(parsed["record_count"], 0)

    def test_import_supported_broker_registry(self) -> None:
        items = self.import_service.list_supported_brokers()
        broker_map = {item["broker"]: item for item in items}
        self.assertIn("huatai", broker_map)
        self.assertIn("citic", broker_map)
        self.assertIn("cmb", broker_map)
        self.assertIn("zhongxin", broker_map["citic"]["aliases"])
        self.assertIn("zhaoshang", broker_map["cmb"]["aliases"])

    def test_import_preserves_leading_zero_symbol(self) -> None:
        csv_text = (
            "成交日期,证券代码,买卖标志,成交数量,成交均价,成交编号\n"
            "2026-01-02,000001,买入,10,100,HT-003\n"
        )
        parsed = self.import_service.parse_trade_csv(
            broker="huatai",
            content=csv_text.encode("utf-8"),
        )
        self.assertEqual(parsed["record_count"], 1)
        self.assertEqual(parsed["records"][0]["symbol"], "000001")

    def test_import_dry_run_counts_in_file_duplicates(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        csv_text = (
            "成交日期,证券代码,买卖标志,成交数量,成交均价,成交编号,手续费,印花税\n"
            "2026-01-02,600519,买入,10,100,HT-004,1,0\n"
            "2026-01-02,600519,买入,10,100,HT-004,1,0\n"
        )
        parsed = self.import_service.parse_trade_csv(
            broker="huatai",
            content=csv_text.encode("utf-8"),
        )
        result = self.import_service.commit_trade_records(
            account_id=aid,
            broker="huatai",
            records=parsed["records"],
            dry_run=True,
        )
        self.assertEqual(result["record_count"], 2)
        self.assertEqual(result["inserted_count"], 1)
        self.assertEqual(result["duplicate_count"], 1)

    def test_import_allows_identical_split_fills_without_trade_uid(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        csv_text = (
            "成交日期,证券代码,买卖标志,成交数量,成交均价,手续费,印花税\n"
            "2026-01-02,600519,买入,10,100,1,0\n"
            "2026-01-02,600519,买入,10,100,1,0\n"
        )
        parsed = self.import_service.parse_trade_csv(
            broker="huatai",
            content=csv_text.encode("utf-8"),
        )
        self.assertEqual(parsed["record_count"], 2)
        self.assertEqual(len({item["dedup_hash"] for item in parsed["records"]}), 2)

        first_commit = self.import_service.commit_trade_records(
            account_id=aid,
            broker="huatai",
            records=parsed["records"],
        )
        second_commit = self.import_service.commit_trade_records(
            account_id=aid,
            broker="huatai",
            records=parsed["records"],
        )

        self.assertEqual(first_commit["inserted_count"], 2)
        self.assertEqual(first_commit["duplicate_count"], 0)
        self.assertEqual(second_commit["inserted_count"], 0)
        self.assertEqual(second_commit["duplicate_count"], 2)

    def test_import_oversell_counts_failed_not_duplicate(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=10,
            price=100,
            market="cn",
            currency="CNY",
        )

        result = self.import_service.commit_trade_records(
            account_id=aid,
            broker="huatai",
            records=[
                {
                    "trade_date": "2026-01-02",
                    "symbol": "600519",
                    "side": "sell",
                    "quantity": 20,
                    "price": 90,
                    "fee": 0.0,
                    "tax": 0.0,
                    "trade_uid": "HT-SELL-001",
                    "dedup_hash": "oversell-hash-001",
                    "market": "cn",
                    "currency": "CNY",
                }
            ],
        )

        self.assertEqual(result["inserted_count"], 0)
        self.assertEqual(result["duplicate_count"], 0)
        self.assertEqual(result["failed_count"], 1)
        self.assertEqual(len(result["errors"]), 1)

    def test_import_busy_counts_failed_not_duplicate(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]

        with patch.object(
            self.import_service.portfolio_service,
            "record_trade",
            side_effect=PortfolioBusyError("Portfolio ledger is busy; please retry shortly."),
        ):
            result = self.import_service.commit_trade_records(
                account_id=aid,
                broker="huatai",
                records=[
                    {
                        "trade_date": "2026-01-02",
                        "symbol": "600519",
                        "side": "buy",
                        "quantity": 10,
                        "price": 90,
                        "fee": 0.0,
                        "tax": 0.0,
                        "trade_uid": "HT-BUSY-001",
                        "dedup_hash": "busy-hash-001",
                        "market": "cn",
                        "currency": "CNY",
                    }
                ],
            )

        self.assertEqual(result["inserted_count"], 0)
        self.assertEqual(result["duplicate_count"], 0)
        self.assertEqual(result["failed_count"], 1)
        self.assertIn("portfolio_busy", result["errors"][0])

    def test_risk_threshold_boundary(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=20000,
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=100,
            price=100,
            market="cn",
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="000001",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=100,
            price=20,
            market="cn",
            currency="CNY",
        )

        self._save_close("600519", date(2026, 1, 1), 100.0)
        self._save_close("000001", date(2026, 1, 1), 20.0)
        self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 1), cost_method="fifo")

        self._save_close("600519", date(2026, 1, 2), 70.0)
        self._save_close("000001", date(2026, 1, 2), 20.0)
        report = self.risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 2), cost_method="fifo")

        self.assertTrue(report["concentration"]["alert"])
        self.assertTrue(report["drawdown"]["alert"])
        self.assertTrue(report["stop_loss"]["near_alert"])
        self.assertGreaterEqual(report["stop_loss"]["triggered_count"], 1)
        self.assertAlmostEqual(report["thresholds"]["drawdown_alert_pct"], 10.0, places=6)

    def test_risk_drawdown_backfills_snapshot_window_on_first_call(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=20000,
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=100,
            price=100,
            market="cn",
            currency="CNY",
        )
        self._save_close("600519", date(2026, 1, 1), 100.0)
        self._save_close("600519", date(2026, 1, 2), 70.0)

        report = self.risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 2), cost_method="fifo")
        self.assertGreaterEqual(report["drawdown"]["series_points"], 2)
        self.assertGreater(report["drawdown"]["max_drawdown_pct"], 10.0)
        self.assertTrue(report["drawdown"]["alert"])

    def test_concentration_preserves_positive_exposure_with_rounded_zero_weight(self) -> None:
        risk = PortfolioRiskService()
        snapshot = {"total_market_value": 10_000_001, "accounts": [{
            "base_currency": "CNY", "market": "cn", "positions": [
                {"symbol": "600519", "market_value_base": 10_000_000, "valuation_currency": "CNY"},
                {"symbol": "000001", "market_value_base": 1, "valuation_currency": "CNY"},
            ],
        }]}
        concentration = risk._build_concentration(snapshot, 30, as_of_date=date(2026, 1, 1))
        with patch.object(risk, "_resolve_primary_sector", side_effect=["白酒", "银行"]):
            sectors = risk._build_sector_concentration(snapshot, 30, as_of_date=date(2026, 1, 1))
        for block, rows_key in ((concentration, "top_positions"), (sectors, "top_sectors")):
            self.assertEqual(block["top_weight_pct"], 100)
            self.assertEqual([row["weight_pct"] for row in block[rows_key]], [100, 0])
            self.assertEqual(block[rows_key][1]["market_value_base"], 1)
            self.assertTrue(block["alert"])

    def test_concentration_uses_cny_normalized_exposure(self) -> None:
        cn_account = self.service.create_account(name="CN", broker="Demo", market="cn", base_currency="CNY")
        us_account = self.service.create_account(name="US", broker="Demo", market="us", base_currency="USD")
        cn_id = cn_account["id"]
        us_id = us_account["id"]

        self.service.record_cash_ledger(
            account_id=cn_id,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=1000.0,
            currency="CNY",
        )
        self.service.record_trade(
            account_id=cn_id,
            symbol="600519",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=10,
            price=100,
            market="cn",
            currency="CNY",
        )

        self.service.record_cash_ledger(
            account_id=us_id,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=100.0,
            currency="USD",
        )
        self.service.record_trade(
            account_id=us_id,
            symbol="AAPL",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=1,
            price=100,
            market="us",
            currency="USD",
        )
        self._save_close("600519", date(2026, 1, 1), 100.0)
        self._save_close("AAPL", date(2026, 1, 1), 100.0)
        self.service.repo.save_fx_rate(
            from_currency="USD",
            to_currency="CNY",
            rate_date=date(2026, 1, 1),
            rate=7.0,
            source="manual",
            is_stale=False,
        )
        self.service.get_portfolio_snapshot(as_of=date(2026, 1, 1), cost_method="fifo")

        report = self.risk_service.get_risk_report(as_of=date(2026, 1, 1), cost_method="fifo")
        positions = {item["symbol"]: item for item in report["concentration"]["top_positions"]}
        self.assertIn("AAPL", positions)
        self.assertAlmostEqual(positions["AAPL"]["market_value_base"], 700.0, places=6)

    def test_sector_concentration_uses_unclassified_for_non_cn(self) -> None:
        us_account = self.service.create_account(name="US", broker="Demo", market="us", base_currency="USD")
        us_id = us_account["id"]
        self.service.record_cash_ledger(
            account_id=us_id,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=100.0,
            currency="USD",
        )
        self.service.record_trade(
            account_id=us_id,
            symbol="AAPL",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=1,
            price=100,
            market="us",
            currency="USD",
        )
        self._save_close("AAPL", date(2026, 1, 1), 100.0)
        report = self.risk_service.get_risk_report(account_id=us_id, as_of=date(2026, 1, 1), cost_method="fifo")
        self.assertIn("sector_concentration", report)
        sectors = report["sector_concentration"]["top_sectors"]
        self.assertTrue(len(sectors) >= 1)
        self.assertEqual(sectors[0]["sector"], "UNCLASSIFIED")

    @patch.object(PortfolioRiskService, "_fetch_belong_boards", return_value=[{"name": "白酒", "type": "行业"}])
    def test_sector_concentration_cn_board_mapping(self, _mock_fetch) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=10000.0,
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=100,
            price=100,
            market="cn",
            currency="CNY",
        )
        self._save_close("600519", date(2026, 1, 1), 100.0)
        report = self.risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 1), cost_method="fifo")
        sectors = report["sector_concentration"]["top_sectors"]
        self.assertTrue(len(sectors) >= 1)
        self.assertEqual(sectors[0]["sector"], "白酒")

    def test_risk_report_aggregates_active_defensive_decision_signals_for_holdings(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=100000.0,
            currency="CNY",
        )
        for symbol in ("SH600519", "300750", "000001", "000002", "000003"):
            self._create_position(aid, symbol)

        self._create_signal("600519.SH", "sell")
        self._create_signal("300750", "reduce")
        self._create_signal("000001", "alert")
        self._create_signal("000002", "buy")
        self._create_signal("000003", "watch")
        self._create_signal("002000", "sell")
        self._create_signal("600519", "alert", status="expired", trace_id="expired-alert-600519")

        report = self.risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 1), cost_method="fifo")

        block = report["decision_signal_risk"]
        self.assertTrue(block["available"])
        self.assertEqual(block["total"], 3)
        self.assertEqual(block["actions"], {"sell": 1, "reduce": 1, "alert": 1})
        symbols = {item["symbol"] for item in block["items"]}
        self.assertEqual(symbols, {"SH600519", "300750", "000001"})
        signal_actions = {item["symbol"]: item["signal"]["action"] for item in block["items"]}
        self.assertNotIn("000002", signal_actions)
        self.assertNotIn("000003", signal_actions)
        self.assertNotIn("002000", signal_actions)
        self.assertEqual(signal_actions["SH600519"], "sell")
        self.assertEqual(signal_actions["300750"], "reduce")
        self.assertEqual(signal_actions["000001"], "alert")

    def test_risk_report_uses_requested_snapshot_for_decision_signal_filters(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=100000.0,
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=10,
            price=100,
            market="cn",
            currency="CNY",
        )
        self._save_close("600519", date(2026, 1, 1), 100.0)
        self._save_close("600519", date(2026, 1, 2), 100.0)
        self.service.record_trade(
            account_id=aid,
            symbol="000001",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10,
            price=20,
            market="cn",
            currency="CNY",
        )
        self._save_close("000001", date(2026, 1, 2), 20.0)
        self._create_signal("000001", "sell")

        original = self.risk_service.decision_signal_service.list_signals
        with patch.object(
            self.risk_service.decision_signal_service,
            "list_signals",
            wraps=original,
        ) as spy:
            report = self.risk_service.get_risk_report(
                account_id=aid,
                as_of=date(2026, 1, 2),
                cost_method="fifo",
            )

        block = report["decision_signal_risk"]
        self.assertTrue(block["available"])
        self.assertEqual(block["total"], 1)
        self.assertEqual(block["items"][0]["symbol"], "000001")
        self.assertEqual(block["items"][0]["signal"]["action"], "sell")
        for call in spy.mock_calls:
            self.assertIsNot(call.kwargs.get("holding_only"), True)
        identity_calls = [
            call.kwargs.get("stock_identities")
            for call in spy.mock_calls
            if call.kwargs.get("stock_identities") is not None
        ]
        observed_identities = {
            identity
            for ids in identity_calls
            for identity in ids
        }
        self.assertIn(("cn", "000001"), observed_identities)
        self.assertIn(("cn", "600519"), observed_identities)

    def test_risk_report_decision_signal_fail_open(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=10000.0,
            currency="CNY",
        )
        self._create_position(aid, "600519")

        class BrokenSignalService:
            def list_signals(self, **_kwargs):
                raise RuntimeError("decision signal unavailable")

        risk_service = PortfolioRiskService(
            portfolio_service=self.service,
            decision_signal_service=BrokenSignalService(),
        )
        report = risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 1), cost_method="fifo")

        self.assertFalse(report["decision_signal_risk"]["available"])
        self.assertEqual(report["decision_signal_risk"]["total"], 0)
        self.assertEqual(report["decision_signal_risk"]["items"], [])

    def test_portfolio_risk_endpoint_returns_defensive_decision_signals(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=10000.0,
            currency="CNY",
        )
        self._create_position(aid, "600519")
        self._create_signal("600519", "sell")

        response = self.client.get(
            "/api/v1/portfolio/risk",
            params={"account_id": aid, "as_of": "2026-01-01", "cost_method": "fifo"},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIn("decision_signal_risk", payload)
        self.assertEqual(payload["decision_signal_risk"]["total"], 1)
        self.assertEqual(payload["decision_signal_risk"]["items"][0]["signal"]["action"], "sell")

    def test_overlapping_drawdown_backfills_share_one_historical_snapshot(self) -> None:
        aid = self.service.create_account(name="Concurrent", broker="Demo", market="cn", base_currency="CNY")["id"]
        day, following = date(2026, 1, 13), date(2026, 1, 14)
        self.service.record_cash_ledger(account_id=aid, event_date=day, direction="in", amount=1000, currency="CNY")
        with self.db.get_session() as session:
            engine = session.get_bind()
        overlapping = []

        def before_insert(conn, cursor, statement, parameters, context, executemany):
            # Pause the first request just before SQLite writes the missing day.
            # The second risk calculation acquires its own connection and commits first.
            if (not overlapping and statement.startswith("INSERT INTO portfolio_daily_snapshots")
                    and day.isoformat() in parameters):
                overlapping.append(None)
                overlapping[0] = self.risk_service.get_risk_report(as_of=following, include_realtime=False)

        event.listen(engine, "before_cursor_execute", before_insert)
        try:
            response = self.client.get(
                "/api/v1/portfolio/risk",
                params={"account_id": aid, "as_of": following.isoformat(), "include_realtime": False},
            )
        finally:
            event.remove(engine, "before_cursor_execute", before_insert)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(overlapping), 1)
        self.assertEqual(response.json()["drawdown"]["max_drawdown_pct"], 0)
        self.assertEqual(overlapping[0]["drawdown"]["max_drawdown_pct"], 0)
        with self.db.get_session() as session:
            row = session.execute(select(PortfolioDailySnapshot).where(
                PortfolioDailySnapshot.account_id == aid, PortfolioDailySnapshot.snapshot_date == day,
                PortfolioDailySnapshot.cost_method == "fifo",
            )).scalar_one()
            self.assertEqual(row.total_equity, 1000)

    def test_exchange_ahead_close_does_not_replace_previous_day_drawdown_peak(self) -> None:
        aid = self.service.create_account(name="Shanghai", broker="Demo", market="cn", base_currency="CNY")["id"]
        day, following = date(2026, 1, 13), date(2026, 1, 14)
        self.service.record_cash_ledger(account_id=aid, event_date=day, direction="in", amount=1000, currency="CNY")
        self.service.record_trade(
            account_id=aid, symbol="600519", trade_date=day, side="buy", quantity=10, price=100,
            market="cn", currency="CNY",
        )
        self.service.record_trade(
            account_id=aid, symbol="000001", trade_date=following, side="buy", quantity=1, price=100,
            market="cn", currency="CNY",
        )
        self._save_close("000001", following, 100)
        self._save_close("600519", day, 100)
        self._save_close("600519", following, 80)
        with patch("src.services.portfolio_service.date", wraps=date) as clock, patch(
            "src.services.portfolio_service.datetime",
        ) as instant:
            clock.today.return_value = day
            instant.now.return_value = datetime(2026, 1, 14, 7, 30, tzinfo=timezone.utc)
            live = self.service.get_portfolio_snapshot(account_id=aid, include_realtime=False)
            self.assertEqual(live["total_equity"], 800)
            clock.today.return_value = following
            instant.now.return_value = datetime(2026, 1, 14, 8, 30, tzinfo=timezone.utc)
            report = self.risk_service.get_risk_report(account_id=aid, as_of=following, include_realtime=False)
            self.assertEqual(report["drawdown"]["max_drawdown_pct"], 20)
            self.assertIn(("cn", "000001"), self.service.repo.list_cached_position_identities(account_id=aid))

    def test_risk_api_caps_backfill_when_exchange_is_a_day_ahead(self) -> None:
        import json

        day, following = date(2026, 1, 13), date(2026, 1, 14)
        aid = self.service.create_account(name="Shanghai", broker="Demo", market="cn", base_currency="CNY")["id"]
        self.service.record_cash_ledger(account_id=aid, event_date=day, direction="in", amount=1000, currency="CNY")
        self.service.record_trade(
            account_id=aid, symbol="600519", trade_date=day, side="buy", quantity=10, price=100,
            market="cn", currency="CNY",
        )
        self._save_close("600519", day, 100)
        self._save_close("600519", following, 80)
        # Shanghai has closed on Jan 14 while the server is still on Jan 13.
        with patch("src.services.portfolio_service.date", wraps=date) as clock, patch(
            "src.services.portfolio_service.datetime",
        ) as instant, patch.object(PortfolioService, "_fetch_realtime_position_price", return_value=(75, "test")) as live:
            clock.today.return_value = day
            instant.now.return_value = datetime(2026, 1, 14, 7, 30, tzinfo=timezone.utc)
            for realtime in (False, True):
                with self.subTest(include_realtime=realtime):
                    if realtime:
                        # Replace the prior historical point with a valid live valuation.
                        snapshot = self.service.get_portfolio_snapshot(account_id=aid, include_realtime=False)
                        self.assertEqual(snapshot["total_equity"], 800)
                    response = self.client.get(
                        "/api/v1/portfolio/risk",
                        params={"account_id": aid, "as_of": following.isoformat(), "include_realtime": realtime},
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()["drawdown"]["max_drawdown_pct"], 20)
                    with self.db.get_session() as session:
                        saved = session.query(PortfolioDailySnapshot).filter_by(account_id=aid, snapshot_date=day).one()
                        self.assertEqual(saved.total_equity, 1000)
                        self.assertEqual(json.loads(saved.payload)["positions"][0]["price_date"], day.isoformat())
            live.assert_not_called()

    def test_fx_revaluation_discards_close_beyond_historical_snapshot_date(self) -> None:
        day, following = date(2026, 1, 13), date(2026, 1, 14)
        aid = self._fx_cash_account("CNY")
        self.service.record_trade(
            account_id=aid, symbol="600519", trade_date=day, side="buy", quantity=1, price=100,
            market="cn", currency="CNY",
        )
        self._save_close("600519", day, 100)
        self._save_close("600519", following, 80)
        self._usd_quote(13, 7)
        with patch("src.services.portfolio_service.date", wraps=date) as clock, patch(
            "src.services.portfolio_service.datetime",
        ) as instant:
            clock.today.return_value = day
            instant.now.return_value = datetime(2026, 1, 14, 7, 30, tzinfo=timezone.utc)
            live = self.service.get_portfolio_snapshot(account_id=aid, include_realtime=False)
            self.assertEqual(live["total_equity"], 680)
            self._usd_quote(13, 8)
            self._usd_quote(14, 8)
            clock.today.return_value = following
            self.risk_service.get_risk_report(account_id=aid, as_of=following, include_realtime=False)

        with self.db.get_session() as session:
            saved = session.query(PortfolioDailySnapshot).filter_by(account_id=aid, snapshot_date=day).one()
            # Revalue the USD balance at 8 and use the historical 100 close, not the live 80.
            self.assertEqual(saved.total_equity, 800)

    def test_snapshot_does_not_trigger_online_fx_refresh(self) -> None:
        account = self.service.create_account(name="US", broker="Demo", market="us", base_currency="CNY")
        aid = account["id"]
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=1000.0,
            currency="USD",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="AAPL",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=1,
            price=100,
            market="us",
            currency="USD",
        )
        self._save_close("AAPL", date(2026, 1, 1), 100.0)
        self.service.repo.save_fx_rate(
            from_currency="USD",
            to_currency="CNY",
            rate_date=date(2026, 1, 1),
            rate=7.0,
            source="manual",
            is_stale=False,
        )

        with patch("src.services.portfolio_service.yf") as provider:
            self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 1), cost_method="fifo")
        provider.Ticker.assert_not_called()

    def _fx_cash_account(self, base: str) -> int:
        aid = self.service.create_account(name="FX", broker="Demo", market="us", base_currency=base)["id"]
        self.service.record_cash_ledger(
            account_id=aid, event_date=date(2026, 1, 2), direction="in", amount=100, currency="USD",
        )
        return aid

    def _usd_quote(self, day: int, rate: float, *, stale: bool = False) -> None:
        self.service.repo.save_fx_rate(
            from_currency="USD", to_currency="CNY", rate_date=date(2026, 1, day), rate=rate, is_stale=stale,
        )

    def _refresh_usd(self, aid: int, requested: int, quoted: int, rate: float) -> None:
        with patch("src.services.portfolio_service.yf") as provider:
            provider.Ticker.return_value.history.return_value = pd.DataFrame(
                {"Close": [rate]}, index=[date(2026, 1, quoted)],
            )
            result = self.service.refresh_fx_rates(account_id=aid, as_of=date(2026, 1, requested))
            self.assertEqual(result["stale_count" if requested != quoted else "updated_count"], 1)

    def test_fx_race_backfill_between_replay_and_snapshot_write(self) -> None:
        from sqlalchemy import event

        aid = self._fx_cash_account("CNY")
        self._usd_quote(1, 8)
        with self.db.get_session() as session:
            engine = session.get_bind()
        for snapshot_only in (False, True):
            with self.subTest(snapshot_only=snapshot_only):
                self._usd_quote(2, 8, stale=True)
                self.assertEqual(self.service.get_portfolio_snapshot(
                    account_id=aid, as_of=date(2026, 1, 2), read_only=True,
                )["total_equity"], 800)
                refreshed = False

                def refresh_before_write(conn, cursor, statement, parameters, context, executemany):
                    nonlocal refreshed
                    writes = ("BEGIN IMMEDIATE", "DELETE", "INSERT", "UPDATE")
                    if refreshed or not statement.lstrip().upper().startswith(writes):
                        return
                    refreshed = True
                    self._refresh_usd(aid, 4, 2, 6.4)

                event.listen(engine, "before_cursor_execute", refresh_before_write)
                try:
                    result = self.service.get_portfolio_snapshot(
                        account_id=aid, as_of=date(2026, 1, 2), snapshot_only=snapshot_only,
                    )
                finally:
                    event.remove(engine, "before_cursor_execute", refresh_before_write)
                self.assertTrue(refreshed)
                self.assertEqual(result["total_equity"], 640)
                with self.db.get_session() as session:
                    saved = session.query(PortfolioDailySnapshot).filter_by(
                        account_id=aid, snapshot_date=date(2026, 1, 2),
                    ).one()
                    self.assertEqual(saved.total_equity, 640)
                risk = self.risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 4))
                self.assertEqual(risk["drawdown"]["max_drawdown_pct"], 0)
                self.assertFalse(risk["drawdown"]["alert"])

    def test_fx_retry_preserves_stop_loss_precision(self) -> None:
        day = date(2026, 1, 2)
        aid = self._fx_cash_account("CNY")
        self.service.record_trade(
            account_id=aid, symbol="AAPL", trade_date=day, side="buy",
            quantity=1, price=100, market="us", currency="USD",
        )
        self._save_close("AAPL", day, 75.0000000001)
        self._usd_quote(2, 8, stale=True)
        write = self.service.repo.replace_positions_lots_and_snapshot
        attempts = []

        def refresh_before_first_write(**kwargs):
            if not attempts:
                self._refresh_usd(aid, 4, 2, 6.4)
            attempts.append(kwargs["total_equity"])
            return write(**kwargs)

        with patch.object(self.service.repo, "replace_positions_lots_and_snapshot", refresh_before_first_write):
            report = self.risk_service.get_risk_report(account_id=aid, as_of=day, include_realtime=False)

        self.assertEqual(len(attempts), 2)
        self.assertAlmostEqual(attempts[0], 600)
        self.assertAlmostEqual(attempts[1], 480)
        self.assertEqual(report["stop_loss"]["near_count"], 1)
        self.assertEqual(report["stop_loss"]["triggered_count"], 0)

    def test_fx_unused_backfill_preserves_realtime_drawdown_peak(self) -> None:
        friday, sunday = date(2026, 1, 2), date(2026, 1, 4)
        aid = self.service.create_account(name="Peak", broker="Demo", market="us", base_currency="CNY")["id"]
        self.service.record_cash_ledger(
            account_id=aid, event_date=friday, direction="in", amount=1000, currency="CNY",
        )
        self.service.record_trade(
            account_id=aid, symbol="AAPL", trade_date=friday, side="buy",
            quantity=1, price=100, market="us", currency="USD",
        )
        self._save_close("AAPL", friday, 100)
        self._usd_quote(2, 7)
        with patch("src.services.portfolio_service.date", wraps=date) as clock, patch.object(
            self.service, "_fetch_realtime_position_price", return_value=(150, "test"),
        ):
            clock.today.return_value = friday
            peak = self.service.get_portfolio_snapshot(account_id=aid, as_of=friday)
        self.assertEqual(peak["total_equity"], 1350)
        self.assertNotIn("fx_inputs", peak["accounts"][0])
        before = self.risk_service.get_risk_report(account_id=aid, as_of=sunday)["drawdown"]
        self.assertAlmostEqual(before["max_drawdown_pct"], 25.9259, places=4)
        self.assertTrue(before["alert"])
        with self.db.get_session() as session:
            original = session.query(PortfolioDailySnapshot).filter_by(account_id=aid, snapshot_date=friday).one()
            timestamp = original.updated_at
        self._refresh_usd(aid, 4, 1, 7)
        after = self.risk_service.get_risk_report(account_id=aid, as_of=sunday)["drawdown"]
        self.assertEqual(after, before)
        with self.db.get_session() as session:
            unchanged = session.query(PortfolioDailySnapshot).filter_by(account_id=aid, snapshot_date=friday).one()
            self.assertEqual(unchanged.updated_at, timestamp)

        # A real correction should reprice the same 150 USD observation, not
        # substitute the 100 USD close. Equity becomes 1000 + (150 - 100) * 8.
        self._usd_quote(2, 8)
        corrected = self.risk_service.get_risk_report(account_id=aid, as_of=sunday)["drawdown"]
        self.assertAlmostEqual(corrected["max_drawdown_pct"], 28.5714, places=4)
        with self.db.get_session() as session:
            saved = session.query(PortfolioDailySnapshot).filter_by(account_id=aid, snapshot_date=friday).one()
            self.assertEqual(saved.total_equity, 1400)

    def test_fx_later_refresh_corrects_intraday_quote_and_saved_drawdown(self) -> None:
        from src.services.portfolio_alerts import PortfolioRiskAlert, _evaluate_drawdown

        aid = self._fx_cash_account("CNY")
        friday, sunday, monday = date(2026, 1, 2), date(2026, 1, 4), date(2026, 1, 5)
        rule = PortfolioRiskAlert(
            target_scope="portfolio_account", target=str(aid), alert_type="portfolio_drawdown", parameters={},
        )
        self._refresh_usd(aid, 2, 2, 9)
        self.assertEqual(self.service.get_portfolio_snapshot(account_id=aid, as_of=friday)["total_equity"], 900)
        self.service.get_portfolio_snapshot(account_id=aid, as_of=sunday)
        self._refresh_usd(aid, 4, 2, 7.5)
        with self.subTest(refresh="Sunday"):
            weekend = self.service.get_portfolio_snapshot(account_id=aid, as_of=sunday)
            self.assertEqual((weekend["total_equity"], weekend["fx_stale"]), (750, True))

        with patch("src.services.portfolio_service.yf") as provider:
            provider.Ticker.return_value.history.return_value = pd.DataFrame(
                {"Close": [7.5, 7.5]}, index=[friday, monday],
            )
            result = self.service.refresh_fx_rates(account_id=aid, as_of=monday)
        self.assertEqual((result["updated_count"], result["stale_count"], result["error_count"]), (1, 0, 0))
        report = self.risk_service.get_risk_report(account_id=aid, as_of=monday)
        alert = _evaluate_drawdown(rule, report)
        self.assertEqual((report["drawdown"]["max_drawdown_pct"], alert["triggered"]), (0, False))
        rows = self.service.repo.list_daily_snapshots_for_risk(account_id=aid, as_of=monday, cost_method="fifo")
        self.assertEqual([row.total_equity for row in rows], [750] * 4)

    def test_fx_monday_batch_revises_friday_without_weekend_refresh(self) -> None:
        aid = self._fx_cash_account("USD")
        friday, monday = date(2026, 1, 2), date(2026, 1, 5)
        self._refresh_usd(aid, 2, 2, 9)
        with patch("src.services.portfolio_service.yf") as provider:
            provider.Ticker.return_value.history.return_value = pd.DataFrame(
                {"Close": [7.5, 7.5]}, index=[monday, friday],
            )
            self.service.refresh_fx_rates(account_id=aid, as_of=monday)
        weekend = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 4))
        drawdown = self.risk_service.get_risk_report(account_id=aid, as_of=monday)["drawdown"]
        self.assertEqual((weekend["total_equity"], drawdown["max_drawdown_pct"], drawdown["alert"]), (750, 0, False))

    def test_fx_delayed_refresh_cannot_undo_same_value_confirmation(self) -> None:
        aid = self._fx_cash_account("CNY")
        self._refresh_usd(aid, 2, 2, 7.5)
        self._usd_quote(5, 7.5)
        self._check_delayed_fx_refresh(aid, slow_day=4, confirmation_days=[2])

    def test_fx_delayed_refresh_for_requested_day_cannot_undo_monday_batch(self) -> None:
        aid = self._fx_cash_account("CNY")
        self._refresh_usd(aid, 2, 2, 9)
        self._check_delayed_fx_refresh(aid, slow_day=2, confirmation_days=[2, 5])

    def _check_delayed_fx_refresh(self, aid, slow_day, confirmation_days):
        friday, sunday, monday = date(2026, 1, 2), date(2026, 1, 4), date(2026, 1, 5)
        confirmations = []

        def delayed_history(**kwargs):
            with patch("src.services.portfolio_service.yf") as other:
                dates = [date(2026, 1, day) for day in confirmation_days]
                other.Ticker.return_value.history.return_value = pd.DataFrame({"Close": 7.5}, index=dates)
                confirmations.append(self.service.refresh_fx_rates(account_id=aid, as_of=dates[-1]))
            return pd.DataFrame({"Close": [9.0]}, index=[friday])

        with patch("src.services.portfolio_service.yf") as provider:
            provider.Ticker.return_value.history.side_effect = delayed_history
            result = self.service.refresh_fx_rates(account_id=aid, as_of=date(2026, 1, slow_day))
        self.assertEqual(confirmations[0]["updated_count"], 1)
        weekend = self.service.get_portfolio_snapshot(account_id=aid, as_of=sunday)
        drawdown = self.risk_service.get_risk_report(account_id=aid, as_of=monday)["drawdown"]
        self.assertEqual((weekend["total_equity"], drawdown["max_drawdown_pct"], drawdown["alert"]), (750, 0, False))
        self.assertEqual((result["updated_count"], result["stale_count"], result["error_count"]), (0, 1, 0))

    def test_fx_later_request_can_correct_an_earlier_response_that_finished_first(self) -> None:
        from datetime import datetime, timedelta

        aid = self._fx_cash_account("CNY")
        friday = date(2026, 1, 2)
        earlier_start = datetime.now() - timedelta(seconds=1)

        def history_after_first_response(**kwargs):
            self.service.repo.save_fx_history(
                "USD", "CNY", friday, {friday: 9}, fetch_started_at=earlier_start,
            )
            return pd.DataFrame({"Close": [7.5]}, index=[friday])

        with patch("src.services.portfolio_service.yf") as provider:
            provider.Ticker.return_value.history.side_effect = history_after_first_response
            self.service.refresh_fx_rates(account_id=aid, as_of=date(2026, 1, 4))
        self.assertEqual(self.service.get_portfolio_snapshot(account_id=aid, as_of=friday)["total_equity"], 750)

    def test_fx_risk_backfill_preserves_concurrent_price_correction(self) -> None:
        from sqlalchemy import event

        friday, sunday = date(2026, 1, 2), date(2026, 1, 4)
        aid = self.service.create_account(name="Race", broker="Demo", market="us", base_currency="CNY")["id"]
        self.service.record_cash_ledger(
            account_id=aid, event_date=friday, direction="in", amount=1000, currency="CNY",
        )
        self.service.record_trade(
            account_id=aid, symbol="AAPL", trade_date=friday, side="buy",
            quantity=1, price=100, market="us", currency="USD",
        )
        self._save_close("AAPL", friday, 150)
        self._usd_quote(2, 7)
        old = self.service.get_portfolio_snapshot(account_id=aid, as_of=friday, include_realtime=False)
        self.assertEqual(old["total_equity"], 1350)
        self._save_close("AAPL", friday, 100)
        self._usd_quote(2, 7.5)
        with self.db.get_session() as session:
            engine = session.get_bind()
        corrected = []

        def save_corrected_snapshot(conn, cursor, statement, parameters, context, executemany):
            if (not corrected and (context.isinsert or context.isupdate)
                    and "portfolio_daily_snapshots" in statement and friday.isoformat() in parameters):
                corrected.append(None)
                corrected[0] = self.service.get_portfolio_snapshot(
                    account_id=aid, as_of=friday, include_realtime=False,
                )["total_equity"]

        event.listen(engine, "before_cursor_execute", save_corrected_snapshot)
        try:
            report = self.risk_service.get_risk_report(account_id=aid, as_of=sunday, include_realtime=False)
        finally:
            event.remove(engine, "before_cursor_execute", save_corrected_snapshot)
        self.assertEqual(corrected, [1000])
        rows = self.service.repo.list_daily_snapshots_for_risk(account_id=aid, as_of=friday, cost_method="fifo")
        again = self.risk_service.get_risk_report(as_of=sunday, include_realtime=False)
        self.assertEqual(
            (rows[0].total_equity, report["drawdown"]["max_drawdown_pct"], report["drawdown"]["alert"],
             again["drawdown"]["max_drawdown_pct"], again["drawdown"]["alert"]),
            (1000, 0, False, 0, False),
        )

    def test_fx_delayed_backfill_preserves_newer_provider_write(self) -> None:
        aid = self._fx_cash_account("CNY")
        friday = date(2026, 1, 2)
        self._refresh_usd(aid, 2, 2, 9)

        def delayed_history(**kwargs):
            self._refresh_usd(aid, 2, 2, 7.5)
            return pd.DataFrame({"Close": [8]}, index=[friday])

        with patch("src.services.portfolio_service.yf") as provider:
            provider.Ticker.return_value.history.side_effect = delayed_history
            self.service.refresh_fx_rates(account_id=aid, as_of=date(2026, 1, 4))
            provider.Ticker.return_value.history.assert_called_once()
        self.assertEqual(self.service.get_portfolio_snapshot(account_id=aid, as_of=friday)["total_equity"], 750)

    def test_fx_first_monday_refresh_retains_friday_from_same_batch(self) -> None:
        aid = self._fx_cash_account("CNY")
        friday, saturday, monday = date(2026, 1, 2), date(2026, 1, 3), date(2026, 1, 5)
        pair = dict(from_currency="USD", to_currency="CNY")
        self.service.repo.save_fx_rate(**pair, rate_date=saturday, rate=9, source="yfinance")
        self.service.get_portfolio_snapshot(account_id=aid, as_of=saturday)
        with patch("src.services.portfolio_service.yf") as provider:
            provider.Ticker.return_value.history.return_value = pd.DataFrame(
                {"Close": [7.5, 7.5]}, index=[monday, friday],
            )
            result = self.service.refresh_fx_rates(account_id=aid, as_of=monday)
        self.assertEqual((result["updated_count"], result["stale_count"], result["error_count"]), (1, 0, 0))
        drawdown = self.risk_service.get_risk_report(account_id=aid, as_of=monday)["drawdown"]
        snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=saturday)
        self.assertEqual((snapshot["total_equity"], drawdown["max_drawdown_pct"], drawdown["alert"]), (750, 0, False))
        self.assertEqual(self.service.repo.get_latest_fx_rate(**pair, as_of=friday).rate, 7.5)

    def test_fx_history_preserves_existing_quotes_and_rolls_back_a_failed_batch(self) -> None:
        from sqlalchemy import event
        from sqlalchemy.exc import IntegrityError

        friday, monday = date(2026, 1, 2), date(2026, 1, 5)
        pair = dict(from_currency="USD", to_currency="CNY")
        self._usd_quote(2, 7.1)
        repo = self.service.repo
        repo.save_fx_history(**pair, requested=monday, quotes={friday: 6, monday: 7.5})
        self.assertEqual(repo.get_latest_fx_rate(**pair, as_of=friday).rate, 7.1)
        with self.db.get_session() as session:
            engine = session.get_bind()

        def reject_last_write(conn, cursor, statement, parameters, context, executemany):
            if statement.startswith("INSERT INTO portfolio_fx_rates") and monday.isoformat() in parameters:
                raise IntegrityError(statement, parameters, ValueError("Rejected quote"))

        event.listen(engine, "before_cursor_execute", reject_last_write)
        try:
            with self.assertRaises(IntegrityError):
                repo.save_fx_history(**pair, requested=monday, quotes={date(2026, 1, 1): 6, monday: 7.6})
        finally:
            event.remove(engine, "before_cursor_execute", reject_last_write)
        self.assertIsNone(repo.get_latest_fx_rate(**pair, as_of=date(2026, 1, 1)))
        self.assertEqual(repo.get_latest_fx_rate(**pair, as_of=monday).rate, 7.5)

    def test_fx_overlapping_snapshot_writes_keep_risk_available(self) -> None:
        from sqlalchemy import event, select

        aid = self._fx_cash_account("CNY")
        friday, sunday = date(2026, 1, 2), date(2026, 1, 4)
        self._usd_quote(2, 7.5)
        with self.db.get_session() as session:
            engine = session.get_bind()
        written = False

        def write_before_insert(conn, cursor, statement, parameters, context, executemany):
            nonlocal written
            if (not written and statement.startswith("INSERT INTO portfolio_daily_snapshots")
                    and friday.isoformat() in parameters):
                written = True
                self.service.get_portfolio_snapshot(account_id=aid, as_of=friday, include_realtime=False)

        event.listen(engine, "before_cursor_execute", write_before_insert)
        try:
            response = self.client.get(
                "/api/v1/portfolio/risk",
                params={"account_id": aid, "as_of": sunday.isoformat(), "include_realtime": False},
            )
        finally:
            event.remove(engine, "before_cursor_execute", write_before_insert)
        self.assertTrue(written)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["drawdown"]["series_points"], 3)
        with self.db.get_session() as session:
            row = session.execute(select(PortfolioDailySnapshot).where(
                PortfolioDailySnapshot.account_id == aid, PortfolioDailySnapshot.snapshot_date == friday,
                PortfolioDailySnapshot.cost_method == "fifo",
            )).scalar_one()
            self.assertEqual(row.total_equity, 750)

    def test_fx_weekend_drawdown_distinguishes_valid_carry_from_fallback(self) -> None:
        for base in ("CNY", "USD"):
            with self.subTest(base=base):
                aid = self._fx_cash_account(base)
                self._usd_quote(2, 7.5, stale=True)
                params = {"account_id": aid, "as_of": "2026-01-04", "include_realtime": False}
                for fallback in (True, False):
                    if not fallback:
                        self._refresh_usd(aid, 4, 2, 7.5)
                    response = self.client.get("/api/v1/portfolio/risk", params=params)
                    self.assertEqual(response.status_code, 200, response.text)
                    block = response.json()["drawdown"]
                    self.assertEqual((block["series_points"], block["max_drawdown_pct"], block["fx_stale"]), (3, 0, True))
                    self.assertEqual(block["fx_fallback"], fallback)

    def test_fx_review_monday_refresh_skips_misdated_legacy_weekend(self) -> None:
        aid = self._fx_cash_account("CNY")
        friday, saturday, monday = date(2026, 1, 2), date(2026, 1, 3), date(2026, 1, 5)
        self.service.repo.save_fx_rate(
            from_currency="USD", to_currency="CNY", rate_date=saturday, rate=6, source="yfinance",
        )
        self.service.get_portfolio_snapshot(account_id=aid, as_of=saturday)
        self._refresh_usd(aid, 2, 2, 7.5)
        with patch("src.services.portfolio_service.yf") as provider:
            provider.Ticker.return_value.history.return_value = pd.DataFrame(
                {"Close": [7.5, 7.5]}, index=[friday, monday],
            )
            self.service.refresh_fx_rates(account_id=aid, as_of=monday)
        drawdown = self.risk_service.get_risk_report(account_id=aid, as_of=monday)["drawdown"]
        snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=saturday)
        self.assertEqual(
            (snapshot["total_equity"], snapshot["accounts"][0]["fx_stale"],
             drawdown["max_drawdown_pct"], drawdown["alert"]),
            (750, True, 0, False),
        )

    def test_fx_explicit_weekday_refresh_reconciles_legacy_request_date(self) -> None:
        wed, thu, fri = date(2026, 1, 7), date(2026, 1, 8), date(2026, 1, 9)
        aid = self.service.create_account(name="Legacy", broker="Demo", market="us", base_currency="CNY")["id"]
        self.service.record_cash_ledger(account_id=aid, event_date=wed, direction="in", amount=100, currency="USD")
        pair = dict(from_currency="USD", to_currency="CNY")
        self.service.repo.save_fx_rate(**pair, rate_date=thu, rate=9, source="yfinance")
        self.assertEqual(self.service.get_portfolio_snapshot(account_id=aid, as_of=thu)["total_equity"], 900)
        self._refresh_usd(aid, 8, 7, 7.5)
        with self.subTest(stage="Thursday"):
            snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=thu, read_only=True)
            self.assertEqual((snapshot["total_equity"], snapshot["fx_stale"]), (750, True))
        with patch("src.services.portfolio_service.yf") as provider:
            provider.Ticker.return_value.history.return_value = pd.DataFrame(
                {"Close": [7.5, 7.5]}, index=[wed, fri],
            )
            self.service.refresh_fx_rates(account_id=aid, as_of=fri)
        drawdown = self.risk_service.get_risk_report(account_id=aid, as_of=fri)["drawdown"]
        rows = self.service.repo.list_daily_snapshots_for_risk(account_id=aid, as_of=fri, cost_method="fifo")
        self.assertEqual(
            ([row.total_equity for row in rows], drawdown["max_drawdown_pct"], drawdown["alert"]),
            ([750, 750, 750], 0, False),
        )

    def test_fx_same_day_inverse_close_supersedes_direct_intraday_cache(self) -> None:
        friday, sunday, monday = date(2026, 1, 2), date(2026, 1, 4), date(2026, 1, 5)
        aid = self._fx_cash_account("CNY")
        other = self.service.create_account(name="Inverse", broker="Demo", market="us", base_currency="USD")["id"]
        self.service.record_cash_ledger(account_id=other, event_date=friday, direction="in", amount=750, currency="CNY")
        self._refresh_usd(aid, 2, 2, 9)
        self.assertEqual(self.service.get_portfolio_snapshot(account_id=aid, as_of=friday)["total_equity"], 900)

        pair = dict(from_currency="USD", to_currency="CNY")
        cached = self.service.repo.get_latest_fx_rate(**pair, as_of=friday)

        def ticker(symbol):
            def history(*, end, **kwargs):
                if end == "2026-01-03":
                    if symbol == "USDCNY=X":
                        raise TimeoutError("Direct quote unavailable")
                    return pd.DataFrame({"Close": [1 / 7.5]}, index=[friday])
                if symbol == "CNYUSD=X":
                    return pd.DataFrame({"Close": [1 / 7.5, 1 / 7.5]}, index=[friday, monday])
                return pd.DataFrame({"Close": [7.5]}, index=[monday])

            return SimpleNamespace(history=history)

        with patch("src.services.portfolio_service.yf", Ticker=ticker):
            result = self.service.refresh_fx_rates(as_of=friday)
            self.assertEqual((result["updated_count"], result["stale_count"]), (1, 1))
            direct = self.service.repo.get_latest_fx_rate(**pair, as_of=friday)
            self.assertEqual((direct.rate, direct.is_stale, direct.updated_at), (9, False, cached.updated_at))
            snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=friday, read_only=True)
            self.assertEqual((snapshot["total_equity"], snapshot["fx_stale"]), (750, False))
            self.assertEqual(self.service.refresh_fx_rates(as_of=monday)["updated_count"], 2)
        weekend = self.service.get_portfolio_snapshot(account_id=aid, as_of=sunday, read_only=True)
        drawdown = self.risk_service.get_risk_report(account_id=aid, as_of=monday)["drawdown"]
        self.assertEqual(
            (weekend["total_equity"], drawdown["max_drawdown_pct"], drawdown["alert"], drawdown["fx_fallback"]),
            (750, 0, False, False),
        )

    def test_fx_weekday_reconciliation_preserves_trusted_rates_and_recovers_legacy(self) -> None:
        aid = self._fx_cash_account("CNY")
        pair = dict(from_currency="USD", to_currency="CNY")
        thu = date(2026, 1, 8)
        for source in ("manual", "yfinance_dated", "yfinance"):
            with self.subTest(source=source):
                self.service.repo.save_fx_rate(**pair, rate_date=thu, rate=8, source=source)
                with patch("src.services.portfolio_service.yf", None):
                    self.service.refresh_fx_rates(account_id=aid, as_of=thu)
                self.assertEqual(self.service.convert_amount(**pair, amount=100, as_of_date=thu)[0], 800)
                self._refresh_usd(aid, 8, 7, 7.5)
                quote = self.service.convert_amount(**pair, amount=100, as_of_date=thu)
                self.assertEqual(quote[:2], (750, True) if source == "yfinance" else (800, False))
        self._refresh_usd(aid, 8, 8, 7.6)
        self.assertEqual(self.service.convert_amount(**pair, amount=100, as_of_date=thu)[:2], (760, False))

    def test_fx_review_missing_history_preserves_legacy_weekday(self) -> None:
        aid = self._fx_cash_account("CNY")
        friday = date(2026, 1, 2)
        pair = dict(from_currency="USD", to_currency="CNY")
        self.service.repo.save_fx_rate(**pair, rate_date=friday, rate=7.5, source="yfinance")
        self._refresh_usd(aid, 4, 1, 6)
        row = self.service.repo.get_latest_fx_rate(**pair, as_of=friday)
        snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=friday)
        self.assertEqual((row.rate, row.is_stale, snapshot["total_equity"]), (7.5, False, 750))

    def test_fx_review_refresh_after_cached_signature_does_not_mix_equity(self) -> None:
        aid = self._fx_cash_account("CNY")
        self._usd_quote(2, 8)
        for day in (2, 3):
            self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, day))
        original = self.service.fx_signature
        refreshed = False

        def refresh_after_read(base, target, day, **kwargs):
            nonlocal refreshed
            signature = original(base, target, day, **kwargs)
            if not refreshed and day == date(2026, 1, 2):
                refreshed = True
                self._refresh_usd(aid, 2, 2, 6.4)
            return signature

        with patch.object(self.service, "fx_signature", side_effect=refresh_after_read):
            drawdown = self.risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 4))["drawdown"]
        self.assertTrue(refreshed)
        self.assertEqual((drawdown["series_points"], drawdown["max_drawdown_pct"], drawdown["alert"]), (3, 0, False))

    def test_fx_review_drawdown_conversions_share_one_read_view(self) -> None:
        aid = self._fx_cash_account("USD")
        self._usd_quote(2, 8)
        original = self.service.convert_amount
        refreshed = False

        def refresh_after_conversion(**kwargs):
            nonlocal refreshed
            result = original(**kwargs)
            if not refreshed and kwargs["as_of_date"] == date(2026, 1, 2):
                refreshed = True
                self._refresh_usd(aid, 2, 2, 6.4)
            return result

        with patch.object(self.service, "convert_amount", side_effect=refresh_after_conversion):
            report = self.risk_service.get_risk_report(as_of=date(2026, 1, 4))
        self.assertTrue(refreshed)
        self.assertEqual(report["drawdown"]["max_drawdown_pct"], 0)
        self.assertFalse(report["drawdown"]["alert"])
        self.assertEqual(self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 2))["total_equity"], 640)

    def test_fx_review_snapshot_api_aggregates_internal_staleness(self) -> None:
        aid = self._fx_cash_account("CNY")
        self._refresh_usd(aid, 4, 2, 7.5)
        for scope in ({"account_id": aid}, {}):
            with self.subTest(scope=scope):
                response = self.client.get(
                    "/api/v1/portfolio/snapshot", params={**scope, "as_of": "2026-01-04", "include_realtime": False},
                )
                self.assertEqual(response.status_code, 200, response.text)
                snapshot = response.json()
                self.assertTrue(snapshot["accounts"][0]["fx_stale"])
                self.assertTrue(snapshot["fx_stale"])
        self._refresh_usd(aid, 4, 4, 7.5)
        self.assertFalse(self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 4))["fx_stale"])

    def test_fx_legacy_online_request_date_does_not_hide_actual_quote(self) -> None:
        aid = self._fx_cash_account("USD")
        self.service.repo.save_fx_rate(
            from_currency="USD", to_currency="CNY", rate_date=date(2026, 1, 3),
            rate=6.8, source="yfinance", is_stale=False,
        )
        for requested in (4, 3):
            self._refresh_usd(aid, requested, 2, 7.1)
            for day in (3, 4):
                with self.subTest(requested=requested, day=day):
                    snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, day))
                    self.assertEqual((snapshot["total_equity"], snapshot["fx_stale"]), (710, True))

    def test_fx_legacy_repair_respects_verified_and_manual_rates(self) -> None:
        aid = self._fx_cash_account("USD")
        self._refresh_usd(aid, 3, 3, 7.3)
        self._usd_quote(4, 7.4)
        self._refresh_usd(aid, 4, 2, 7.1)
        for day, value in [(2, 710), (3, 730), (4, 740)]:
            snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, day))
            self.assertEqual((snapshot["total_equity"], snapshot["fx_stale"]), (value, False))

    def test_fx_legacy_copy_does_not_mask_backfill(self) -> None:
        aid = self._fx_cash_account("USD")
        self._usd_quote(1, 6.8)
        self._usd_quote(3, 6.8, stale=True)
        self._refresh_usd(aid, 4, 2, 7.1)
        snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 4))
        self.assertTrue(snapshot["fx_stale"])
        self.assertEqual(snapshot["total_equity"], 710)

    def test_fx_backfill_revalues_saved_drawdown(self) -> None:
        aid = self._fx_cash_account("CNY")
        self._usd_quote(1, 8)
        saved = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 2))
        self.assertEqual(saved["total_equity"], 800)
        self._refresh_usd(aid, 4, 2, 6.4)
        drawdown = self.risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 4))["drawdown"]
        self.assertEqual(drawdown["series_points"], 3)
        self.assertEqual(drawdown["max_drawdown_pct"], 0)

    def test_fx_concurrent_explicit_quote_wins(self) -> None:
        import sqlite3
        from sqlalchemy import event

        aid = self._fx_cash_account("USD")
        self._usd_quote(2, 6.8, stale=True)
        with self.db.get_session() as session:
            engine = session.get_bind()
        committed = False

        def commit_explicit_refresh(conn, cursor, statement, parameters, context, executemany):
            nonlocal committed
            if committed or "portfolio_fx_rates" not in statement or not (context.isinsert or context.isupdate):
                return
            with sqlite3.connect(self.db_path, timeout=1) as other:
                other.execute("UPDATE portfolio_fx_rates SET rate=7.2, is_stale=0 WHERE rate_date='2026-01-02'")
            other.close()
            committed = True

        event.listen(engine, "before_cursor_execute", commit_explicit_refresh)
        try:
            self._refresh_usd(aid, 4, 2, 7.0)
        finally:
            event.remove(engine, "before_cursor_execute", commit_explicit_refresh)
        self.assertTrue(committed)
        row = self.service.repo.get_latest_fx_rate(from_currency="USD", to_currency="CNY", as_of=date(2026, 1, 2))
        self.assertEqual(row.rate, 7.2)

    def test_fx_monday_drawdown_after_weekend(self) -> None:
        aid = self._fx_cash_account("USD")
        self._usd_quote(2, 8)
        self._refresh_usd(aid, 5, 5, 6.4)
        drawdown = self.risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 5))["drawdown"]
        self.assertEqual(drawdown["series_points"], 4)
        self.assertEqual(drawdown["max_drawdown_pct"], 20)
        self.assertTrue(drawdown["alert"])
        self.assertFalse(drawdown["fx_stale"])

    def test_fx_local_drawdown_distinguishes_carry_from_missing_fx(self) -> None:
        aid = self._fx_cash_account("CNY")
        sunday, monday = date(2026, 1, 4), date(2026, 1, 5)
        self._usd_quote(5, 7)
        missing = self.risk_service.get_risk_report(account_id=aid, as_of=monday)
        self.assertTrue(missing["drawdown"]["fx_stale"])

        # Inverse quotes must also invalidate local equity for all cost methods.
        self.service.repo.save_fx_rate(
            from_currency="CNY", to_currency="USD", rate_date=date(2026, 1, 2), rate=0.125,
        )
        weekend = self.risk_service.get_risk_report(account_id=aid, as_of=sunday)
        self.assertTrue(weekend["drawdown"]["fx_stale"])
        recovered = self.risk_service.get_risk_report(account_id=aid, as_of=monday)
        self.assertFalse(recovered["drawdown"]["fx_stale"])
        self.assertEqual(recovered["drawdown"]["max_drawdown_pct"], 12.5)

    def test_fx_shared_quote_revalues_both_cost_methods(self) -> None:
        first = self._fx_cash_account("CNY")
        second = self._fx_cash_account("CNY")
        self._usd_quote(1, 8)
        for method in ("fifo", "avg"):
            self.service.get_portfolio_snapshot(account_id=second, as_of=date(2026, 1, 2), cost_method=method)
        self._refresh_usd(first, 4, 2, 6.4)
        for method in ("fifo", "avg"):
            risk = self.risk_service.get_risk_report(account_id=second, as_of=date(2026, 1, 4), cost_method=method)
            self.assertEqual(risk["drawdown"]["max_drawdown_pct"], 0)
            self.assertFalse(risk["drawdown"]["alert"])

    def test_fx_backfill_keeps_current_position_cache(self) -> None:
        aid = self._fx_cash_account("CNY")
        self._usd_quote(1, 8)
        monday = date(2026, 1, 5)
        self.service.record_trade(
            account_id=aid, symbol="AAPL", trade_date=monday, side="buy",
            quantity=1, price=80, market="us", currency="USD",
        )
        self._save_close("AAPL", monday, 80)
        self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 2))
        self._refresh_usd(aid, 4, 2, 7)
        self.risk_service.get_risk_report(account_id=aid, as_of=monday)
        self.assertEqual(self.service.repo.list_cached_position_identities(account_id=aid), [("us", "AAPL")])

        with self.db.get_session() as session:
            lot = session.query(PortfolioPositionLot).filter_by(account_id=aid).one()
            self.assertEqual((lot.symbol, lot.open_date, lot.remaining_quantity), ("AAPL", monday, 1))

    def test_fx_legacy_weekend_snapshot_rebuilt_for_aggregate_risk(self) -> None:
        aid = self._fx_cash_account("CNY")
        self._usd_quote(2, 8)
        self._usd_quote(5, 7)
        sunday = date(2026, 1, 4)
        self.service.get_portfolio_snapshot(account_id=aid, as_of=sunday)
        with self.db.get_session() as session:
            old = session.query(PortfolioDailySnapshot).filter_by(account_id=aid, snapshot_date=sunday).one()
            self.assertTrue(old.fx_stale)
            old.payload = '{"fx_stale": true}'
            session.commit()
        risk = self.risk_service.get_risk_report(as_of=date(2026, 1, 5))
        self.assertFalse(risk["drawdown"]["fx_stale"])
        self.assertEqual(risk["drawdown"]["max_drawdown_pct"], 12.5)

    def test_fx_historical_fee_does_not_hide_current_exposure(self) -> None:
        aid = self._fx_cash_account("CNY")
        self._usd_quote(1, 7)
        self.service.record_trade(
            account_id=aid, symbol="AAPL", trade_date=date(2026, 1, 2), side="buy",
            quantity=1, price=80, fee=1, market="us", currency="USD",
        )
        today = date(2026, 1, 12)
        self._save_close("AAPL", today, 80)
        self._refresh_usd(aid, 12, 12, 7.2)
        account = self.service.get_portfolio_snapshot(account_id=aid, as_of=today)["accounts"][0]
        self.assertEqual(account["total_market_value"], 576)
        self.assertEqual(account["fee_total"], 7)
        self.assertFalse(account["fx_stale"])

        self.service.record_trade(
            account_id=aid, symbol="AAPL", trade_date=date(2026, 1, 3), side="sell",
            quantity=1, price=90, tax=1, market="us", currency="USD",
        )
        sold = self.service.get_portfolio_snapshot(account_id=aid, as_of=today)["accounts"][0]
        self.assertEqual((sold["tax_total"], sold["realized_pnl"]), (7, 56))
        self.assertFalse(sold["fx_stale"])

    def test_fx_refresh_weekend_keeps_provider_date_in_primary_db(self) -> None:
        friday, sunday = date(2026, 1, 2), date(2026, 1, 4)
        aid = self.service.create_account(name="Weekend", broker="Demo", market="us", base_currency="USD")["id"]
        self.service.record_cash_ledger(
            account_id=aid, event_date=friday, direction="in", amount=100, currency="USD",
        )
        pair = {"from_currency": "USD", "to_currency": "CNY"}
        params = {"account_id": aid, "as_of": sunday.isoformat()}
        with patch("src.services.portfolio_service.yf") as provider:
            provider.Ticker.return_value.history.return_value = pd.DataFrame(
                {"Close": [7.1]}, index=pd.DatetimeIndex(["2026-01-02"], tz="Asia/Tokyo"),
            )
            for _ in range(2):
                response = self.client.post("/api/v1/portfolio/fx/refresh", params=params)
                self.assertEqual(response.status_code, 200, response.text)
                row = self.service.repo.get_latest_fx_rate(**pair, as_of=sunday)
                self.assertEqual(row.rate_date, friday)
                self.assertFalse(row.is_stale)
                self.assertEqual(row.rate, 7.1)
                result = response.json()
                self.assertEqual((result["updated_count"], result["stale_count"], result["error_count"]), (0, 1, 0))
            provider.Ticker.return_value.history.assert_called_with(
                start="2025-12-28", end="2026-01-05", interval="1d", auto_adjust=False,
            )
            for day, stale in [(friday, False), (sunday, True)]:
                snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=day)
                self.assertEqual(snapshot["total_equity"], 710)
                self.assertEqual(snapshot["fx_stale"], stale)
                risk = self.risk_service.get_risk_report(account_id=aid, as_of=day)
                self.assertEqual(risk["drawdown"]["fx_stale"], stale)
                self.assertEqual(risk["drawdown"]["max_drawdown_pct"], 0)
            self.assertEqual(provider.Ticker.call_count, 2)

    def test_fx_refresh_preserves_valid_quotes_on_timeout_or_late_history(self) -> None:
        friday, sunday = date(2026, 1, 2), date(2026, 1, 4)
        aid = self.service.create_account(name="Cached", broker="Demo", market="us", base_currency="USD")["id"]
        pair = {"from_currency": "USD", "to_currency": "CNY"}
        for day, rate in [(friday, 7.0), (sunday, 7.2)]:
            self.service.repo.save_fx_rate(**pair, rate_date=day, rate=rate, source="manual")
        with patch("src.services.portfolio_service.yf") as provider:
            provider.Ticker.return_value.history.side_effect = [
                TimeoutError("timeout"),
                pd.DataFrame({"Close": [6.9]}, index=[friday]),
                pd.DataFrame({"Close": [7.3]}, index=[sunday]),
            ]
            for updated, expected in [(0, 7.2), (0, 7.2), (1, 7.3)]:
                result = self.service.refresh_fx_rates(account_id=aid, as_of=sunday)
                row = self.service.repo.get_latest_fx_rate(**pair, as_of=sunday)
                self.assertFalse(row.is_stale)
                self.assertEqual(row.rate, expected)
                self.assertEqual(result["updated_count"], updated)
                self.assertEqual(result["stale_count"], 1 - updated)
                self.assertEqual(result["error_count"], 0)
                self.assertEqual(self.service.repo.get_latest_fx_rate(**pair, as_of=friday).rate, 7.0)

    def test_fx_refresh_fallback_marks_conversion_stale_without_copying_quote(self) -> None:
        account = self.service.create_account(name="US", broker="Demo", market="us", base_currency="CNY")
        aid = account["id"]
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=1000.0,
            currency="USD",
        )
        self.service.repo.save_fx_rate(
            from_currency="USD",
            to_currency="CNY",
            rate_date=date(2026, 1, 1),
            rate=7.0,
            source="manual",
            is_stale=False,
        )

        with patch("src.services.portfolio_service.yf", None):
            summary = self.service.refresh_fx_rates(account_id=aid, as_of=date(2026, 1, 2))

        self.assertEqual(summary["pair_count"], 1)
        self.assertEqual(summary["updated_count"], 0)
        self.assertEqual(summary["stale_count"], 1)
        latest = self.service.repo.get_latest_fx_rate(
            from_currency="USD",
            to_currency="CNY",
            as_of=date(2026, 1, 2),
        )
        self.assertIsNotNone(latest)
        self.assertEqual(latest.rate_date, date(2026, 1, 1))
        self.assertFalse(latest.is_stale)
        _, stale, _ = self.service.convert_amount(
            amount=1, from_currency="USD", to_currency="CNY", as_of_date=date(2026, 1, 2),
        )
        self.assertTrue(stale)
        self.assertAlmostEqual(float(latest.rate), 7.0, places=6)

    def test_fx_refresh_disabled_returns_real_pair_count_without_fetching(self) -> None:
        account = self.service.create_account(name="US", broker="Demo", market="us", base_currency="CNY")
        aid = account["id"]
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=1000.0,
            currency="USD",
        )

        disabled_config = SimpleNamespace(portfolio_fx_update_enabled=False)
        with patch(
            "src.services.portfolio_service.get_config", return_value=disabled_config,
        ) as get_config_mock, patch("src.services.portfolio_service.yf") as provider, patch.object(
            self.service.repo, "save_fx_rate", wraps=self.service.repo.save_fx_rate,
        ) as save_fx_rate_mock:
            summary = self.service.refresh_fx_rates(account_id=aid, as_of=date(2026, 1, 2))
        provider.Ticker.assert_not_called()

        self.assertFalse(summary["refresh_enabled"])
        self.assertEqual(summary["disabled_reason"], "portfolio_fx_update_disabled")
        self.assertEqual(summary["pair_count"], 1)
        self.assertEqual(summary["updated_count"], 0)
        self.assertEqual(summary["stale_count"], 0)
        self.assertEqual(summary["error_count"], 0)
        get_config_mock.assert_called_once()
        save_fx_rate_mock.assert_not_called()

    def test_fx_refresh_disabled_skips_invalid_currency_rows(self) -> None:
        account = self.service.create_account(name="US", broker="Demo", market="us", base_currency="CNY")
        aid = account["id"]

        disabled_config = SimpleNamespace(portfolio_fx_update_enabled=False)
        invalid_row = SimpleNamespace(currency="")
        valid_row = SimpleNamespace(currency="USD")
        with patch("src.services.portfolio_service.get_config", return_value=disabled_config), patch.object(
            self.service.repo,
            "list_trades",
            return_value=[invalid_row, valid_row],
        ), patch.object(
            self.service.repo,
            "list_cash_ledger",
            return_value=[],
        ), patch("src.services.portfolio_service.yf") as provider:
            summary = self.service.refresh_fx_rates(account_id=aid, as_of=date(2026, 1, 2))
        provider.Ticker.assert_not_called()

        self.assertFalse(summary["refresh_enabled"])
        self.assertEqual(summary["pair_count"], 1)
        self.assertEqual(summary["updated_count"], 0)
        self.assertEqual(summary["stale_count"], 0)
        self.assertEqual(summary["error_count"], 0)

    def test_fx_refresh_endpoint_returns_disabled_status_fields(self) -> None:
        account = self.service.create_account(name="US", broker="Demo", market="us", base_currency="CNY")
        account_id = account["id"]
        self.service.record_cash_ledger(
            account_id=account_id,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=1000.0,
            currency="USD",
        )

        disabled_config = SimpleNamespace(portfolio_fx_update_enabled=False)
        with patch(
            "src.services.portfolio_service.get_config", return_value=disabled_config,
        ), patch("src.services.portfolio_service.yf") as provider:
            response = self.client.post(
                "/api/v1/portfolio/fx/refresh",
                params={"account_id": account_id, "as_of": "2026-01-02"},
            )
        provider.Ticker.assert_not_called()

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["refresh_enabled"])
        self.assertEqual(payload["disabled_reason"], "portfolio_fx_update_disabled")
        self.assertEqual(payload["pair_count"], 1)
        self.assertEqual(payload["updated_count"], 0)
        self.assertEqual(payload["stale_count"], 0)
        self.assertEqual(payload["error_count"], 0)

    def test_fx_refresh_endpoint_returns_enabled_status_fields(self) -> None:
        account = self.service.create_account(name="US", broker="Demo", market="us", base_currency="CNY")
        account_id = account["id"]
        self.service.record_cash_ledger(
            account_id=account_id,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=1000.0,
            currency="USD",
        )

        with patch("src.services.portfolio_service.yf", None):
            response = self.client.post(
                "/api/v1/portfolio/fx/refresh",
                params={"account_id": account_id, "as_of": "2026-01-02"},
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["refresh_enabled"])
        self.assertIsNone(payload["disabled_reason"])
        self.assertEqual(payload["pair_count"], 1)
        self.assertEqual(payload["updated_count"], 0)
        self.assertEqual(payload["stale_count"], 0)
        self.assertEqual(payload["error_count"], 1)

    def test_fx_refresh_fetches_base_to_cny_for_pure_non_cny_accounts_and_prevents_1_to_1_fallback(self) -> None:
        kr_account = self.service.create_account(
            name="KR",
            broker="Demo",
            market="kr",
            base_currency="KRW",
        )
        kr_id = kr_account["id"]
        self.service.record_cash_ledger(
            account_id=kr_id,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=1_000_000.0,
            currency="KRW",
        )
        self.service.record_trade(
            account_id=kr_id,
            symbol="005930.KS",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10,
            price=70_000.0,
            market="kr",
        )
        self._save_close("005930.KS", date(2026, 1, 2), 70_000.0)
        self._save_close("005930.KS", date(2026, 1, 3), 75_000.0)

        cn_account = self.service.create_account(
            name="CN",
            broker="Demo",
            market="cn",
            base_currency="CNY",
        )
        cn_id = cn_account["id"]
        self.service.record_cash_ledger(
            account_id=cn_id,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=5000.0,
            currency="CNY",
        )
        self.service.record_trade(
            account_id=cn_id,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10,
            price=500.0,
            market="cn",
            currency="CNY",
        )
        self._save_close("600519", date(2026, 1, 2), 500.0)
        self._save_close("600519", date(2026, 1, 3), 500.0)

        # Duplicate KRW account to verify refresh_fx_rates deduplicates (KRW, CNY) in a single run
        self.service.create_account(
            name="KR-2",
            broker="Demo",
            market="kr",
            base_currency="KRW",
        )

        with patch("src.services.portfolio_service.yf") as provider:
            provider.Ticker.return_value.history.return_value = pd.DataFrame(
                {"Close": [0.0052]}, index=[date(2026, 1, 3)],
            )
            summary = self.service.refresh_fx_rates(as_of=date(2026, 1, 3))

        provider.Ticker.assert_called_once_with("KRWCNY=X")
        self.assertEqual(summary["pair_count"], 1)
        self.assertEqual(summary["updated_count"], 1)
        self.assertEqual(summary["error_count"], 0)

        snapshot = self.service.get_portfolio_snapshot(as_of=date(2026, 1, 3), cost_method="fifo")
        self.assertFalse(snapshot["fx_stale"])
        # KR market value = 750,000 KRW * 0.0052 = 3,900 CNY; CN market value = 5,000 CNY -> 8,900 CNY (not 755,000!)
        self.assertAlmostEqual(snapshot["total_market_value"], 8900.0, places=4)

        risk_report = self.risk_service.get_risk_report(as_of=date(2026, 1, 3), cost_method="fifo")
        top_by_symbol = {row["symbol"]: row for row in risk_report["concentration"]["top_positions"]}
        self.assertAlmostEqual(top_by_symbol["005930.KS"]["market_value_base"], 3900.0, places=4)
        self.assertAlmostEqual(top_by_symbol["600519"]["market_value_base"], 5000.0, places=4)
        # Historical backfill days (Jan 1-2) before first FX refresh (Jan 3) must use Jan 3 FX rate
        # instead of 1:1 CNY fallback, avoiding a false ~99% drawdown alert on a profitable KRW account.
        self.assertEqual(risk_report["drawdown"]["max_drawdown_pct"], 0.0)
        self.assertFalse(risk_report["drawdown"]["alert"])
        self.assertTrue(risk_report["drawdown"]["fx_stale"])

    def test_fx_conversion_and_refresh_prefer_fresh_inverse_over_stale_direct_quote(self) -> None:
        # USD account with CNY cash refreshes both (CNY, USD) and (USD, CNY).
        usd_account = self.service.create_account(
            name="USD-Mixed",
            broker="Demo",
            market="us",
            base_currency="USD",
        )
        usd_id = usd_account["id"]
        self.service.record_cash_ledger(
            account_id=usd_id,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=1000.0,
            currency="USD",
        )
        self.service.record_cash_ledger(
            account_id=usd_id,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=710.0,
            currency="CNY",
        )

        # Day 1: seed USD->CNY=6.8 (fresh).
        self.service.repo.save_fx_rate(
            from_currency="USD",
            to_currency="CNY",
            rate_date=date(2026, 1, 1),
            rate=6.8,
            source="yfinance",
            is_stale=False,
        )

        # Also test AUD/CNY where alphabetical order fetches (AUD, CNY) BEFORE (CNY, AUD).
        aud_account = self.service.create_account(
            name="AUD-Mixed",
            broker="Demo",
            market="au",
            base_currency="AUD",
        )
        aud_id = aud_account["id"]
        self.service.record_cash_ledger(
            account_id=aud_id,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=1000.0,
            currency="AUD",
        )
        self.service.record_cash_ledger(
            account_id=aud_id,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=480.0,
            currency="CNY",
        )
        self.service.repo.save_fx_rate(
            from_currency="AUD",
            to_currency="CNY",
            rate_date=date(2026, 1, 1),
            rate=4.5,
            source="yfinance",
            is_stale=False,
        )

        # Day 2: direct USD->CNY and AUD->CNY fail, while inverse CNY->USD (=1/7.1) and CNY->AUD (=1/4.8) succeed.
        def ticker(symbol):
            rates = {"CNYUSD=X": 1.0 / 7.1, "CNYAUD=X": 1.0 / 4.8}
            history = pd.DataFrame({"Close": [rates.get(symbol)]}, index=[date(2026, 1, 2)])
            return SimpleNamespace(history=lambda **kwargs: history)

        with patch("src.services.portfolio_service.yf", Ticker=ticker):
            summary = self.service.refresh_fx_rates(as_of=date(2026, 1, 2))
        self.assertEqual(summary["updated_count"], 2)
        self.assertEqual(summary["stale_count"], 2)

        # Fresh inverse quotes must win over stale direct quotes for BOTH USD and AUD.
        usd_val, usd_stale, usd_method = self.service.convert_amount(
            amount=1000.0,
            from_currency="USD",
            to_currency="CNY",
            as_of_date=date(2026, 1, 2),
        )
        self.assertAlmostEqual(usd_val, 7100.0, places=4)
        self.assertFalse(usd_stale)
        self.assertEqual(usd_method, "inverse_rate")

        aud_val, aud_stale, aud_method = self.service.convert_amount(
            amount=1000.0,
            from_currency="AUD",
            to_currency="CNY",
            as_of_date=date(2026, 1, 2),
        )
        self.assertAlmostEqual(aud_val, 4800.0, places=4)
        self.assertFalse(aud_stale)
        self.assertEqual(aud_method, "inverse_rate")

        # Snapshot aggregation must use the fresh 7.1 rate and remain non-stale.
        usd_snapshot = self.service.get_portfolio_snapshot(
            account_id=usd_id,
            as_of=date(2026, 1, 2),
            cost_method="fifo",
        )
        self.assertFalse(usd_snapshot["fx_stale"])
        # Total equity = 1000 USD + 710 CNY (100 USD) = 1100 USD -> 7810 CNY.
        self.assertAlmostEqual(usd_snapshot["total_equity"], 7810.0, places=4)

        # Day 3: if all FX fetches fail, read-only fallback uses Day 2's fresh 7.1 / 4.8 (not Day 1's 6.8 / 4.5).
        with patch("src.services.portfolio_service.yf", None):
            self.service.refresh_fx_rates(as_of=date(2026, 1, 3))
        usd_day3, usd_day3_stale, _ = self.service.convert_amount(
            amount=1000.0,
            from_currency="USD",
            to_currency="CNY",
            as_of_date=date(2026, 1, 3),
        )
        aud_day3, aud_day3_stale, _ = self.service.convert_amount(
            amount=1000.0,
            from_currency="AUD",
            to_currency="CNY",
            as_of_date=date(2026, 1, 3),
        )
        self.assertAlmostEqual(usd_day3, 7100.0, places=4)
        self.assertTrue(usd_day3_stale)
        self.assertAlmostEqual(aud_day3, 4800.0, places=4)
        self.assertTrue(aud_day3_stale)

    def test_drawdown_backfill_uses_earliest_subsequent_valid_fx_and_avoids_false_alert(self) -> None:
        from src.services.portfolio_alerts import PortfolioRiskAlert, _evaluate_drawdown

        account = self.service.create_account(
            name="USD-Drawdown",
            broker="Demo",
            market="us",
            base_currency="USD",
        )
        aid = account["id"]
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=100.0,
            currency="USD",
        )

        # Day 1: no FX cached yet -> snapshot stores 100 USD.
        self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 1), cost_method="fifo")

        # Day 2: first cached USD->CNY = 7.0 -> equity is 700 CNY.
        self.service.repo.save_fx_rate(
            from_currency="USD",
            to_currency="CNY",
            rate_date=date(2026, 1, 2),
            rate=7.0,
            source="yfinance",
            is_stale=False,
        )
        self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 2), cost_method="fifo")

        # Day 3: refreshed USD->CNY = 7.4 -> equity rises monotonically to 740 CNY.
        self.service.repo.save_fx_rate(
            from_currency="USD",
            to_currency="CNY",
            rate_date=date(2026, 1, 3),
            rate=7.4,
            source="yfinance",
            is_stale=False,
        )
        self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 3), cost_method="fifo")

        risk_cfg = SimpleNamespace(
            portfolio_risk_drawdown_alert_pct=5.0,
            portfolio_risk_concentration_alert_pct=70.0,
            portfolio_risk_sector_alert_pct=80.0,
            portfolio_risk_stop_loss_alert_pct=10.0,
            portfolio_risk_stop_loss_near_ratio=0.8,
            portfolio_risk_lookback_days=180,
        )
        risk_service = PortfolioRiskService(
            repo=self.service.repo,
            portfolio_service=self.service,
            config=risk_cfg,
        )
        report = risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 3), cost_method="fifo")
        # Day 1 backfills with Day 2's 7.0 (not Day 3's 7.4): series = [700, 700, 740] -> 0% drawdown.
        self.assertEqual(report["drawdown"]["series_points"], 3)
        self.assertEqual(report["drawdown"]["max_drawdown_pct"], 0.0)
        self.assertEqual(report["drawdown"]["current_drawdown_pct"], 0.0)
        self.assertFalse(report["drawdown"]["alert"])
        self.assertTrue(report["drawdown"]["fx_stale"])

        rule = PortfolioRiskAlert(
            target_scope="portfolio_account",
            target=str(aid),
            alert_type="portfolio_drawdown",
            parameters={},
        )
        eval_result = _evaluate_drawdown(rule, report)
        self.assertFalse(eval_result["triggered"])
        self.assertEqual(eval_result["observed_value"], 0.0)

        # Verify real equity drop on Day 2 (100 -> 80 USD) is still detected accurately (20% drawdown).
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 2),
            direction="out",
            amount=20.0,
            currency="USD",
        )
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 3),
            direction="in",
            amount=20.0,
            currency="USD",
        )
        self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 2), cost_method="fifo")
        self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 3), cost_method="fifo")
        real_drop_report = risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 3), cost_method="fifo")
        self.assertAlmostEqual(real_drop_report["drawdown"]["max_drawdown_pct"], 20.0, places=4)
        self.assertTrue(real_drop_report["drawdown"]["alert"])

    def test_legacy_kr_cny_holding_can_sell_via_api_omitting_currency(self) -> None:
        create_resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "KR-Legacy", "broker": "Demo", "market": "kr", "base_currency": "KRW"},
        )
        self.assertEqual(create_resp.status_code, 200)
        account_id = create_resp.json()["id"]

        # Seed a legacy pre-upgrade buy stored with currency="CNY".
        self.service.record_trade(
            account_id=account_id,
            symbol="005930.KS",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10,
            price=70000.0,
            market="kr",
            currency="CNY",
        )

        # Selling via API without currency (same payload as Web PortfolioPage form) must succeed with 200, not 409.
        sell_resp = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": account_id,
                "symbol": "005930.KS",
                "trade_date": "2026-01-03",
                "side": "sell",
                "quantity": 1,
                "price": 72000.0,
                "fee": 0,
                "tax": 0,
            },
        )
        self.assertEqual(sell_resp.status_code, 200)

        trades = self.service.list_trade_events(account_id=account_id)["items"]
        self.assertEqual(len(trades), 2)
        self.assertEqual({item["currency"] for item in trades}, {"CNY"})

        # Buying 10 more without currency stays coherent with the legacy CNY position,
        # so selling 15 combined shares in a single Web-style request succeeds with 200.
        add_resp = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": account_id,
                "symbol": "005930.KS",
                "trade_date": "2026-01-04",
                "side": "buy",
                "quantity": 10,
                "price": 71000.0,
                "fee": 0,
                "tax": 0,
            },
        )
        self.assertEqual(add_resp.status_code, 200)
        bulk_sell_resp = self.client.post(
            "/api/v1/portfolio/trades",
            json={
                "account_id": account_id,
                "symbol": "005930.KS",
                "trade_date": "2026-01-05",
                "side": "sell",
                "quantity": 15,
                "price": 73000.0,
                "fee": 0,
                "tax": 0,
            },
        )
        self.assertEqual(bulk_sell_resp.status_code, 200)

    def test_fx_refresh_includes_foreign_currency_cash_dividend_for_cny_base_account(self) -> None:
        account = self.service.create_account(
            name="CNY-KR-Dividend",
            broker="Demo",
            market="kr",
            base_currency="CNY",
        )
        aid = account["id"]
        self.service.record_corporate_action(
            account_id=aid,
            symbol="005930.KS",
            effective_date=date(2026, 1, 2),
            action_type="cash_dividend",
            currency="KRW",
            cash_dividend_per_share=100.0,
        )

        with patch("src.services.portfolio_service.yf") as provider:
            provider.Ticker.return_value.history.return_value = pd.DataFrame(
                {"Close": [0.0052]}, index=[date(2026, 1, 3)],
            )
            summary = self.service.refresh_fx_rates(account_id=aid, as_of=date(2026, 1, 3))

        provider.Ticker.assert_called_once_with("KRWCNY=X")
        self.assertEqual(summary["pair_count"], 1)
        self.assertEqual(summary["updated_count"], 1)
        converted, stale, method = self.service.convert_amount(
            amount=1000.0,
            from_currency="KRW",
            to_currency="CNY",
            as_of_date=date(2026, 1, 3),
        )
        self.assertAlmostEqual(converted, 5.2, places=4)
        self.assertFalse(stale)
        self.assertEqual(method, "direct_rate")

    def test_import_and_risk_endpoints(self) -> None:
        create_resp = self.client.post(
            "/api/v1/portfolio/accounts",
            json={"name": "Main", "broker": "Demo", "market": "cn", "base_currency": "CNY"},
        )
        self.assertEqual(create_resp.status_code, 200)
        account_id = create_resp.json()["id"]

        import_resp = self.client.post(
            "/api/v1/portfolio/imports/csv/commit",
            data={"account_id": str(account_id), "broker": "huatai", "dry_run": "false"},
            files={"file": ("huatai.csv", self._csv_bytes(with_trade_uid=True), "text/csv")},
        )
        self.assertEqual(import_resp.status_code, 200)
        self.assertEqual(import_resp.json()["inserted_count"], 1)

        self._save_close("600519", date(2026, 1, 2), 95.0)
        self.service.get_portfolio_snapshot(account_id=account_id, as_of=date(2026, 1, 2), cost_method="fifo")
        risk_resp = self.client.get(
            "/api/v1/portfolio/risk",
            params={"account_id": account_id, "as_of": "2026-01-02", "cost_method": "fifo"},
        )
        self.assertEqual(risk_resp.status_code, 200)
        payload = risk_resp.json()
        self.assertEqual(payload["cost_method"], "fifo")
        self.assertIn("concentration", payload)
        self.assertIn("sector_concentration", payload)
        self.assertIn("drawdown", payload)
        self.assertIn("stop_loss", payload)


class PortfolioRiskBoardCacheTestCase(unittest.TestCase):
    """Sector lookups should not hit the rate-limited provider on every risk request."""

    def setUp(self) -> None:
        PortfolioRiskService.clear_belong_boards_cache_for_tests()
        self.addCleanup(PortfolioRiskService.clear_belong_boards_cache_for_tests)

    @staticmethod
    def _new_service(manager: MagicMock) -> PortfolioRiskService:
        portfolio_service = MagicMock()
        portfolio_service.convert_amount.side_effect = lambda *, amount, **_kwargs: (amount, False, "")
        service = PortfolioRiskService(
            repo=MagicMock(),
            portfolio_service=portfolio_service,
            decision_signal_service=MagicMock(),
            config=SimpleNamespace(),
        )
        service._data_manager = manager
        return service

    @staticmethod
    def _snapshot() -> dict:
        return {
            "total_market_value": 300.0,
            "accounts": [
                {
                    "market": "cn",
                    "base_currency": "CNY",
                    "positions": [
                        {"symbol": "600519", "market": "cn", "market_value_base": 200.0},
                        {"symbol": "600036", "market": "cn", "market_value_base": 100.0},
                    ],
                }
            ],
        }

    def test_sector_lookups_are_reused_by_later_requests(self) -> None:
        boards = {
            "600519": [{"name": "白酒", "type": "行业"}],
            "600036": [{"name": "银行", "type": "行业"}],
        }
        manager = MagicMock()
        manager.get_belong_boards.side_effect = lambda symbol: [dict(item) for item in boards[symbol]]

        # The risk endpoint builds a new service for every request.
        results = [
            self._new_service(manager)._build_sector_concentration(
                self._snapshot(), 50.0, as_of_date=date(2026, 1, 1)
            )
            for _ in range(2)
        ]

        for result in results:
            self.assertEqual([row["sector"] for row in result["top_sectors"]], ["白酒", "银行"])
            self.assertEqual(result["coverage"]["classified_count"], 2)
        self.assertEqual(manager.get_belong_boards.call_count, 2)

    def test_empty_belong_boards_are_not_cached(self) -> None:
        manager = MagicMock()
        manager.get_belong_boards.side_effect = [[], [{"name": "白酒", "type": "行业"}]]

        self.assertEqual(self._new_service(manager)._fetch_belong_boards("600519"), [])
        self.assertEqual(
            self._new_service(manager)._fetch_belong_boards("600519"),
            [{"name": "白酒", "type": "行业"}],
        )
        self.assertEqual(manager.get_belong_boards.call_count, 2)

    def test_expired_belong_boards_are_fetched_again(self) -> None:
        manager = MagicMock()
        manager.get_belong_boards.side_effect = [
            [{"name": "白酒", "type": "行业"}],
            [{"name": "饮料制造", "type": "行业"}],
        ]

        with patch.object(PortfolioRiskService, "_BELONG_BOARDS_CACHE_TTL_SECONDS", -1):
            self._new_service(manager)._fetch_belong_boards("600519")
            boards = self._new_service(manager)._fetch_belong_boards("600519")

        self.assertEqual(boards, [{"name": "饮料制造", "type": "行业"}])
        self.assertEqual(manager.get_belong_boards.call_count, 2)

    def test_failed_lookup_through_data_manager_is_retried(self) -> None:
        from data_provider.base import DataFetcherManager

        class _FlakyBoardFetcher:
            name = "FlakyBoardFetcher"
            priority = 1

            def __init__(self) -> None:
                self.calls = 0

            def get_belong_board(self, stock_code: str) -> pd.DataFrame:
                self.calls += 1
                if self.calls == 1:
                    raise ConnectionError("upstream timeout")
                return pd.DataFrame({"板块名称": ["白酒"], "板块代码": ["BK0896"], "板块类型": ["行业"]})

        fetcher = _FlakyBoardFetcher()
        manager = DataFetcherManager(fetchers=[fetcher])

        # The manager turns the provider error into an empty list; that must not be cached.
        self.assertEqual(self._new_service(manager)._fetch_belong_boards("600519"), [])
        retried = self._new_service(manager)._fetch_belong_boards("600519")
        cached = self._new_service(manager)._fetch_belong_boards("600519")

        self.assertEqual([board["name"] for board in retried], ["白酒"])
        self.assertEqual(cached, retried)
        self.assertEqual(fetcher.calls, 2)

    def test_changing_returned_boards_does_not_change_the_cache(self) -> None:
        manager = MagicMock()
        manager.get_belong_boards.return_value = [{"name": "白酒", "type": "行业"}]

        first = self._new_service(manager)._fetch_belong_boards("600519")
        first[0]["name"] = "changed by caller"
        first.append({"name": "extra", "type": "行业"})
        hit = self._new_service(manager)._fetch_belong_boards("600519")
        hit[0]["name"] = "changed again"
        again = self._new_service(manager)._fetch_belong_boards("600519")

        self.assertEqual(again, [{"name": "白酒", "type": "行业"}])
        self.assertEqual(manager.get_belong_boards.call_count, 1)


class StopLossMissingPriceTestCase(unittest.TestCase):
    """Verify unavailable position quotes do not trigger 100% stop-loss alerts."""

    def setUp(self) -> None:
        _reset_auth_globals()
        self.temp_dir = tempfile.TemporaryDirectory()
        data_dir = Path(self.temp_dir.name)
        self.env_path = data_dir / ".env"
        self.db_path = data_dir / "stop_loss_missing_price.db"
        self.env_path.write_text(
            "\n".join(
                [
                    "STOCK_LIST=600519",
                    "GEMINI_API_KEY=test",
                    "ADMIN_AUTH_ENABLED=false",
                    "PORTFOLIO_RISK_STOP_LOSS_ALERT_PCT=10.0",
                    "PORTFOLIO_RISK_STOP_LOSS_NEAR_RATIO=0.8",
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
        self.db = DatabaseManager.get_instance()
        self.service = PortfolioService()
        self.risk_service = PortfolioRiskService(
            portfolio_service=self.service,
            config=Config(
                stock_list=["600519"],
                portfolio_risk_stop_loss_alert_pct=10.0,
                portfolio_risk_stop_loss_near_ratio=0.8,
            ),
        )

    def tearDown(self) -> None:
        DatabaseManager.reset_instance()
        Config.reset_instance()
        os.environ.pop("ENV_FILE", None)
        os.environ.pop("DATABASE_PATH", None)
        self.temp_dir.cleanup()

    def test_missing_quote_position_is_skipped_in_stop_loss_report(self) -> None:
        aid = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=10,
            price=100.0,
            market="cn",
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="000001",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=10,
            price=100.0,
            market="cn",
            currency="CNY",
        )
        # Provide a real close only for 000001; leave 600519 with no quote or close.
        df = pd.DataFrame(
            [{"date": date(2026, 1, 2), "open": 70.0, "high": 70.0, "low": 70.0, "close": 70.0, "volume": 1.0, "amount": 70.0, "pct_chg": 0.0}]
        )
        self.db.save_daily_data(df, code="000001", data_source="test")

        with patch.object(PortfolioRiskService, "_fetch_belong_boards", return_value=[]):
            with patch.object(PortfolioService, "_fetch_realtime_position_price", return_value=(None, None)):
                report = self.risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 2), cost_method="fifo")

        stop_loss = report["stop_loss"]
        self.assertTrue(stop_loss["near_alert"])
        self.assertEqual(stop_loss["triggered_count"], 1)
        self.assertEqual(stop_loss["evaluated_count"], 1)
        self.assertEqual(stop_loss["unavailable_count"], 1)
        self.assertEqual(stop_loss["unavailable_symbols"], ["600519"])
        self.assertEqual([item["symbol"] for item in stop_loss["items"]], ["000001"])

    def test_tiny_positive_price_rounded_to_zero_still_triggers_stop_loss(self) -> None:
        aid = self.service.create_account(name="Micro", broker="Demo", market="us", base_currency="USD")["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="AAPL",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=10,
            price=100.0,
            market="us",
            currency="USD",
        )
        df = pd.DataFrame(
            [{"date": date(2026, 1, 2), "open": 1e-9, "high": 1e-9, "low": 1e-9, "close": 1e-9, "volume": 1.0, "amount": 1e-9, "pct_chg": 0.0}]
        )
        self.db.save_daily_data(df, code="AAPL", data_source="test")

        with (
            patch.object(PortfolioRiskService, "_fetch_belong_boards", return_value=[]),
            patch.object(PortfolioService, "_fetch_realtime_position_price", return_value=(None, None)),
        ):
            report = self.risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 2), cost_method="fifo")

        stop_loss = report["stop_loss"]
        self.assertTrue(stop_loss["near_alert"])
        self.assertEqual(stop_loss["triggered_count"], 1)
        self.assertEqual(stop_loss["evaluated_count"], 1)
        self.assertEqual(stop_loss["unavailable_count"], 0)
        self.assertEqual([item["symbol"] for item in stop_loss["items"]], ["AAPL"])

    def test_tiny_cost_matching_tiny_price_does_not_misreport_stop_loss(self) -> None:
        aid = self.service.create_account(name="MicroFlat", broker="Demo", market="us", base_currency="USD")["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="AAPL",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=100,
            price=1e-9,
            market="us",
            currency="USD",
        )
        df = pd.DataFrame(
            [{"date": date(2026, 1, 2), "open": 1e-9, "high": 1e-9, "low": 1e-9, "close": 1e-9, "volume": 1.0, "amount": 1e-9, "pct_chg": 0.0}]
        )
        self.db.save_daily_data(df, code="AAPL", data_source="test")

        from src.services.portfolio_alerts import PortfolioRiskAlert, evaluate_portfolio_risk_alert
        from fastapi.testclient import TestClient
        from api.app import create_app

        with (
            patch.object(PortfolioRiskService, "_fetch_belong_boards", return_value=[]),
            patch.object(PortfolioService, "_fetch_realtime_position_price", return_value=(None, None)),
        ):
            report = self.risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 2), cost_method="fifo")
            alert_res = evaluate_portfolio_risk_alert(
                PortfolioRiskAlert(
                    target_scope="portfolio_account",
                    target=str(aid),
                    alert_type="portfolio_stop_loss",
                    parameters={"mode": "breach"},
                    metadata={"persisted_rule_id": 99, "effective_target": f"account:{aid}"},
                ),
                risk_service=self.risk_service,
            )
            app = create_app()
            client = TestClient(app)
            resp = client.get(f"/api/v1/portfolio/snapshot?account_id={aid}&as_of=2026-01-02&cost_method=fifo")

        stop_loss = report["stop_loss"]
        self.assertFalse(stop_loss["near_alert"])
        self.assertEqual(stop_loss["triggered_count"], 0)
        self.assertEqual(stop_loss["evaluated_count"], 1)
        self.assertEqual(stop_loss["unavailable_count"], 0)
        self.assertEqual(stop_loss["items"], [])

        self.assertFalse(alert_res["triggered"])
        self.assertEqual(alert_res["observed_value"], 0.0)

        self.assertEqual(resp.status_code, 200)
        api_positions = resp.json()["accounts"][0]["positions"]
        self.assertEqual(len(api_positions), 1)
        self.assertNotIn("_raw_avg_cost", api_positions[0])
        self.assertNotIn("_raw_last_price", api_positions[0])

    def test_tiny_cost_and_price_rounding_cliff_uses_unrounded_values(self) -> None:
        aid = self.service.create_account(name="MicroCliff", broker="Demo", market="us", base_currency="USD")["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="AAPL",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=100,
            price=5.1e-9,
            market="us",
            currency="USD",
        )
        df = pd.DataFrame(
            [{"date": date(2026, 1, 2), "open": 4.9e-9, "high": 4.9e-9, "low": 4.9e-9, "close": 4.9e-9, "volume": 1.0, "amount": 4.9e-7, "pct_chg": -3.92}]
        )
        self.db.save_daily_data(df, code="AAPL", data_source="test")

        with (
            patch.object(PortfolioRiskService, "_fetch_belong_boards", return_value=[]),
            patch.object(PortfolioService, "_fetch_realtime_position_price", return_value=(None, None)),
        ):
            report = self.risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 2), cost_method="fifo")

        stop_loss = report["stop_loss"]
        self.assertFalse(stop_loss["near_alert"])
        self.assertEqual(stop_loss["triggered_count"], 0)
        self.assertEqual(stop_loss["near_count"], 0)
        self.assertEqual(stop_loss["evaluated_count"], 1)
        self.assertEqual(stop_loss["unavailable_count"], 0)
        self.assertEqual(stop_loss["items"], [])

    def test_exact_stop_loss_threshold_with_float_tail_triggers_for_fifo_and_avg(self) -> None:
        from src.services.portfolio_alerts import PortfolioRiskAlert, evaluate_portfolio_risk_alert

        aid = self.service.create_account(name="ExactThreshold", broker="Demo", market="us", base_currency="USD")["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="AAPL",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=3,
            price=7.10,
            market="us",
            currency="USD",
        )
        df_exact = pd.DataFrame(
            [{"date": date(2026, 1, 2), "open": 6.39, "high": 6.39, "low": 6.39, "close": 6.39, "volume": 100.0, "amount": 639.0, "pct_chg": -10.0}]
        )
        self.db.save_daily_data(df_exact, code="AAPL", data_source="test")

        for method in ("fifo", "avg"):
            with (
                patch.object(PortfolioRiskService, "_fetch_belong_boards", return_value=[]),
                patch.object(PortfolioService, "_fetch_realtime_position_price", return_value=(None, None)),
            ):
                report = self.risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 2), cost_method=method)
            stop_loss = report["stop_loss"]
            self.assertTrue(stop_loss["near_alert"], method)
            self.assertEqual(stop_loss["triggered_count"], 1, method)
            self.assertEqual(stop_loss["evaluated_count"], 1, method)
            self.assertEqual(stop_loss["unavailable_count"], 0, method)
            self.assertEqual(stop_loss["items"][0]["loss_pct"], 10.0, method)
            self.assertTrue(stop_loss["items"][0]["is_triggered"], method)

        # evaluate_portfolio_risk_alert always evaluates under cost_method="fifo".
        with (
            patch.object(PortfolioRiskService, "_fetch_belong_boards", return_value=[]),
            patch.object(PortfolioService, "_fetch_realtime_position_price", return_value=(None, None)),
        ):
            alert_res = evaluate_portfolio_risk_alert(
                PortfolioRiskAlert(
                    target_scope="portfolio_account",
                    target=str(aid),
                    alert_type="portfolio_stop_loss",
                    parameters={"mode": "breach"},
                    metadata={"persisted_rule_id": 101, "effective_target": f"account:{aid}"},
                ),
                risk_service=self.risk_service,
            )
        self.assertTrue(alert_res["triggered"])
        self.assertEqual(alert_res["observed_value"], 10.0)

        df_below = pd.DataFrame(
            [{"date": date(2026, 1, 3), "open": 6.391, "high": 6.391, "low": 6.391, "close": 6.391, "volume": 100.0, "amount": 639.1, "pct_chg": 0.02}]
        )
        self.db.save_daily_data(df_below, code="AAPL", data_source="test")

        for method in ("fifo", "avg"):
            with (
                patch.object(PortfolioRiskService, "_fetch_belong_boards", return_value=[]),
                patch.object(PortfolioService, "_fetch_realtime_position_price", return_value=(None, None)),
            ):
                report = self.risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 3), cost_method=method)
            stop_loss = report["stop_loss"]
            self.assertTrue(stop_loss["near_alert"], method)
            self.assertEqual(stop_loss["triggered_count"], 0, method)
            self.assertFalse(stop_loss["items"][0]["is_triggered"], method)
            self.assertLess(stop_loss["items"][0]["loss_pct"], 10.0, method)

    def test_all_missing_quotes_reports_zero_evaluated_and_unavailable_symbols(self) -> None:
        aid = self.service.create_account(name="NoQuotes", broker="Demo", market="cn", base_currency="CNY")["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=10,
            price=100.0,
            market="cn",
            currency="CNY",
        )
        with patch.object(PortfolioRiskService, "_fetch_belong_boards", return_value=[]):
            with patch.object(PortfolioService, "_fetch_realtime_position_price", return_value=(None, None)):
                report = self.risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 2), cost_method="fifo")

        stop_loss = report["stop_loss"]
        self.assertFalse(stop_loss["near_alert"])
        self.assertEqual(stop_loss["triggered_count"], 0)
        self.assertEqual(stop_loss["evaluated_count"], 0)
        self.assertEqual(stop_loss["unavailable_count"], 1)
        self.assertEqual(stop_loss["unavailable_symbols"], ["600519"])
        self.assertEqual(stop_loss["items"], [])


if __name__ == "__main__":
    unittest.main()
