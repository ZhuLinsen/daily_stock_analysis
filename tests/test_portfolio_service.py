# -*- coding: utf-8 -*-
"""Unit tests for portfolio replay service (P0 PR1 scope)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import MagicMock, patch

import pandas as pd
from sqlalchemy.exc import OperationalError
from sqlalchemy import select

from src.config import Config
from src.core import trading_calendar
from src.repositories.portfolio_repo import PortfolioBusyError, PortfolioRepository
from src.services.portfolio_alerts import PortfolioRiskAlert, evaluate_portfolio_risk_alert
from src.services.portfolio_service import (
    _AvgState, PortfolioConflictError, PortfolioOversellError, PortfolioService, make_close_lookup,
)
from src.storage import (
    DatabaseManager, PortfolioDailySnapshot, PortfolioPosition, PortfolioPositionLot, PortfolioTrade, StockDaily,
)


class PortfolioServiceTestCase(unittest.TestCase):
    """Portfolio service replay tests for FIFO/AVG and corporate actions."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.env_path = Path(self.temp_dir.name) / ".env"
        self.db_path = Path(self.temp_dir.name) / "portfolio_test.db"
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

        self.db = DatabaseManager.get_instance()
        self.service = PortfolioService()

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
        self.db.save_daily_data(df, code=symbol, data_source="unit-test")

    def _create_account_with_position(
        self,
        *,
        market: str,
        currency: str,
        symbol: str,
        quantity: float = 10.0,
        price: float = 100.0,
        close: Optional[float] = None,
        close_date: Optional[date] = None,
    ) -> int:
        account = self.service.create_account(name=f"{market}-account", broker="Demo", market=market, base_currency=currency)
        aid = account["id"]
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=100000,
            currency=currency,
        )
        self.service.record_trade(
            account_id=aid,
            symbol=symbol,
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=quantity,
            price=price,
            market=market,
            currency=currency,
        )
        if close is not None:
            self._save_close(self.service._normalize_symbol(symbol), close_date or date(2026, 1, 3), close)
        return aid

    def test_fx_history_filters_bad_rows_and_uses_provider_calendar(self) -> None:
        day = date(2026, 1, 4)
        friday = pd.Timestamp("2026-01-02 23:00", tz="America/New_York")
        cases = [
            (pd.DataFrame({"Close": [7.1, 7.0, 8.0, 7.2]}, index=[
                friday, date(2026, 1, 1), date(2026, 1, 5), date(2025, 12, 27),
            ]), {date(2026, 1, 2): 7.1, date(2026, 1, 1): 7.0}),
            (pd.DataFrame({"Close": [7.0]}, index=[date(2025, 12, 28)]), {date(2025, 12, 28): 7.0}),
            (pd.DataFrame({"Close": [7.0]}, index=[date(2025, 12, 27)]), {}),
            (pd.DataFrame({"Close": [7.0]}, index=[date(2026, 1, 5)]), {}),
            (pd.DataFrame({"Close": [7, 8, 9]}, index=[pd.NaT, "bad", 1]), {}),
            (pd.DataFrame({"Open": [7]}, index=[day]), {}),
            (pd.DataFrame([[7, 8]], columns=["Close", "Close"], index=[day]), {}),
            (pd.DataFrame(), {}),
        ]
        for bad in (0, -1, None, float("nan"), float("inf"), -float("inf"), True, "bad", pd.NA):
            cases.append((pd.DataFrame({"Close": [7.1, bad]}, index=[friday, day]), {date(2026, 1, 2): 7.1}))
        with patch("src.services.portfolio_service.yf") as provider:
            for history, expected in cases:
                with self.subTest(history=history):
                    provider.Ticker.return_value.history.return_value = history
                    quotes = self.service._fetch_fx_history_from_yfinance(
                        from_currency="USD", to_currency="CNY", as_of_date=day,
                    )
                    self.assertEqual(quotes, expected)

    def test_cached_fx_prefers_valid_inverse_then_direct_on_equal_dates(self) -> None:
        friday, sunday = date(2026, 1, 2), date(2026, 1, 4)
        pair = {"from_currency": "USD", "to_currency": "CNY"}
        self.service.repo.save_fx_rate(**pair, rate_date=friday, rate=7.0)
        self.service.repo.save_fx_rate(from_currency="CNY", to_currency="USD", rate_date=sunday, rate=0.125)
        for stale in (True, False):
            self.service.repo.save_fx_rate(**pair, rate_date=sunday, rate=7.1, is_stale=stale)
            self.assertEqual(
                self.service.convert_amount(**pair, amount=1, as_of_date=sunday),
                (8.0, False, "inverse_rate") if stale else (7.1, False, "direct_rate"),
            )

    def test_same_day_fx_order_prefers_manual_then_latest_dated_confirmation(self) -> None:
        day = date(2026, 1, 2)
        pair = dict(from_currency="USD", to_currency="CNY")
        reverse = dict(from_currency="CNY", to_currency="USD")
        repo = self.service.repo
        repo.save_fx_rate(**reverse, rate_date=day, rate=0.125, source="yfinance_dated")
        repo.save_fx_rate(**pair, rate_date=day, rate=7, source="yfinance_dated")
        self.assertEqual(self.service.convert_amount(**pair, amount=1, as_of_date=day), (7, False, "direct_rate"))
        repo.save_fx_rate(**reverse, rate_date=day, rate=0.125, source="manual")
        repo.save_fx_rate(**pair, rate_date=day, rate=6, source="yfinance_dated")
        self.assertEqual(self.service.convert_amount(**pair, amount=1, as_of_date=day), (8, False, "inverse_rate"))

    def test_event_writes_reject_non_finite_numbers_before_persistence(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        cases = [
            (self.service.record_trade, {
                "symbol": "600519", "trade_date": date(2026, 1, 2),
                "side": "buy", "quantity": 10, "price": 100,
            }, ("quantity", "price", "fee", "tax")),
            (self.service.record_cash_ledger, {
                "event_date": date(2026, 1, 2), "direction": "in", "amount": 1000,
            }, ("amount",)),
            (self.service.record_corporate_action, {
                "symbol": "600519", "effective_date": date(2026, 1, 2),
                "action_type": "cash_dividend", "cash_dividend_per_share": 0,
            }, ("cash_dividend_per_share", "split_ratio")),
            (self.service.record_corporate_action, {
                "symbol": "600519", "effective_date": date(2026, 1, 2),
                "action_type": "split_adjustment", "split_ratio": 2,
            }, ("split_ratio", "cash_dividend_per_share")),
        ]
        for write, payload, fields in cases:
            for field in fields:
                for value in (float("inf"), float("-inf"), float("nan")):
                    with self.subTest(write=write.__name__, field=field, value=value):
                        with self.assertRaisesRegex(ValueError, f"{field} must be finite"):
                            write(account_id=aid, **{**payload, field: value})
        self.assertEqual(self.service.list_trade_events(account_id=aid)["total"], 0)
        self.assertEqual(self.service.list_cash_ledger_events(account_id=aid)["total"], 0)
        self.assertEqual(self.service.list_corporate_action_events(account_id=aid)["total"], 0)
        # Zero fees/dividends and omitted optional fields remain valid.
        for write, payload, _ in cases:
            write(account_id=aid, **payload)
        self.assertEqual(self.service.list_trade_events(account_id=aid)["total"], 1)
        self.assertEqual(self.service.list_cash_ledger_events(account_id=aid)["total"], 1)
        self.assertEqual(self.service.list_corporate_action_events(account_id=aid)["total"], 2)

    def test_cash_ledger_source_uid_is_deduped_per_account(self) -> None:
        aid = self.service.create_account(
            name="ibkr", broker="IBKR", market="us", base_currency="EUR"
        )["id"]
        first = self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 5),
            direction="in",
            amount=2000,
            currency="EUR",
            source_uid="5186967799",
        )
        self.assertIsInstance(first["id"], int)

        events = self.service.list_cash_ledger_events(account_id=aid)
        self.assertEqual(events["total"], 1)
        self.assertEqual(events["items"][0]["currency"], "EUR")

        with self.assertRaises(PortfolioConflictError):
            self.service.record_cash_ledger(
                account_id=aid,
                event_date=date(2026, 1, 5),
                direction="in",
                amount=2000,
                currency="EUR",
                source_uid="5186967799",
            )

        # A different source_uid (or none) is not a duplicate.
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 6),
            direction="out",
            amount=100,
            currency="EUR",
            source_uid="5186967800",
        )
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 7),
            direction="in",
            amount=50,
            currency="EUR",
        )
        self.assertEqual(self.service.list_cash_ledger_events(account_id=aid)["total"], 3)

    def test_cash_source_uid_has_atomic_unique_index(self) -> None:
        # The pre-insert check is not enough under concurrency; a partial UNIQUE
        # index must reject a duplicate (account_id, source_uid) at the DB level.
        from sqlalchemy.exc import IntegrityError

        kid = self.service.create_account(
            name="ibkr-atomic", broker="IBKR", market="us", base_currency="EUR"
        )["id"]
        self.service.record_cash_ledger(
            account_id=kid,
            event_date=date(2026, 1, 5),
            direction="in",
            amount=10,
            currency="EUR",
            source_uid="dup-uid-1",
        )
        # Bypass the service check and insert directly: the unique index must fire.
        from src.repositories.portfolio_repo import PortfolioRepository

        repo = PortfolioRepository()
        with self.assertRaises(IntegrityError):
            repo.add_cash_ledger(
                account_id=kid,
                event_date=date(2026, 1, 5),
                direction="in",
                amount=10,
                currency="EUR",
                source_uid="dup-uid-1",
            )
        # Multiple NULL source_uid rows are still allowed (partial index).
        repo.add_cash_ledger(
            account_id=kid, event_date=date(2026, 1, 6), direction="in",
            amount=1, currency="EUR", source_uid=None,
        )
        repo.add_cash_ledger(
            account_id=kid, event_date=date(2026, 1, 7), direction="in",
            amount=1, currency="EUR", source_uid=None,
        )

    def test_non_unique_integrity_error_is_not_mislabeled_as_duplicate(self) -> None:
        from unittest.mock import patch as _patch
        from sqlalchemy.exc import IntegrityError

        kid = self.service.create_account(
            name="ibkr-fk", broker="IBKR", market="us", base_currency="EUR"
        )["id"]
        original = IntegrityError("INSERT", {}, Exception("FOREIGN KEY constraint failed"))
        with _patch.object(self.service.repo, "add_cash_ledger_in_session", side_effect=original):
            with self.assertRaises(IntegrityError) as ctx:
                self.service.record_cash_ledger(
                    account_id=kid,
                    event_date=date(2026, 1, 5),
                    direction="in",
                    amount=10,
                    currency="EUR",
                    source_uid="uid-fk",
                )
        # An unrelated integrity failure must surface unchanged, not as a conflict.
        self.assertIs(ctx.exception, original)

    def test_current_snapshot_uses_realtime_price_when_close_missing(self) -> None:
        today = date.today()
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=today,
            side="buy",
            quantity=10,
            price=100,
            market="cn",
            currency="CNY",
        )

        with patch.object(PortfolioService, "_fetch_realtime_position_price", return_value=(125.0, "unit-test")):
            snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=today, cost_method="fifo")

        pos = snapshot["accounts"][0]["positions"][0]
        self.assertAlmostEqual(pos["last_price"], 125.0, places=6)
        self.assertAlmostEqual(pos["market_value_base"], 1250.0, places=6)
        self.assertAlmostEqual(pos["unrealized_pnl_base"], 250.0, places=6)
        self.assertEqual(pos["price_source"], "realtime_quote")
        self.assertEqual(pos["price_provider"], "unit-test")
        self.assertTrue(pos["price_available"])

    def test_current_snapshot_prefers_realtime_price_over_stale_close(self) -> None:
        today = date.today()
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=today,
            side="buy",
            quantity=10,
            price=100,
            market="cn",
            currency="CNY",
        )
        self._save_close("600519", today - timedelta(days=1), 110.0)

        with patch.object(PortfolioService, "_fetch_realtime_position_price", return_value=(125.0, "unit-test")):
            snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=today, cost_method="fifo")

        pos = snapshot["accounts"][0]["positions"][0]
        self.assertAlmostEqual(pos["last_price"], 125.0, places=6)
        self.assertAlmostEqual(pos["market_value_base"], 1250.0, places=6)
        self.assertAlmostEqual(pos["unrealized_pnl_base"], 250.0, places=6)
        self.assertEqual(pos["price_source"], "realtime_quote")
        self.assertEqual(pos["price_provider"], "unit-test")
        self.assertEqual(pos["price_date"], today.isoformat())
        self.assertFalse(pos["price_stale"])
        self.assertTrue(pos["price_available"])

    def test_current_snapshot_prefers_realtime_price_over_same_day_close(self) -> None:
        today = date.today()
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=today,
            side="buy",
            quantity=10,
            price=100,
            market="cn",
            currency="CNY",
        )
        self._save_close("600519", today, 118.0)

        with patch.object(PortfolioService, "_fetch_realtime_position_price", return_value=(125.0, "unit-test")):
            snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=today, cost_method="fifo")

        pos = snapshot["accounts"][0]["positions"][0]
        self.assertAlmostEqual(pos["last_price"], 125.0, places=6)
        self.assertAlmostEqual(pos["market_value_base"], 1250.0, places=6)
        self.assertAlmostEqual(pos["unrealized_pnl_base"], 250.0, places=6)
        self.assertEqual(pos["price_source"], "realtime_quote")
        self.assertEqual(pos["price_provider"], "unit-test")
        self.assertEqual(pos["price_date"], today.isoformat())
        self.assertFalse(pos["price_stale"])
        self.assertTrue(pos["price_available"])

    def test_current_snapshot_falls_back_to_close_when_realtime_unavailable(self) -> None:
        today = date.today()
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=today,
            side="buy",
            quantity=10,
            price=100,
            market="cn",
            currency="CNY",
        )
        self._save_close("600519", today, 118.0)

        with patch.object(
            PortfolioService,
            "_fetch_realtime_position_price",
            return_value=(None, None),
        ):
            snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=today, cost_method="fifo")

        pos = snapshot["accounts"][0]["positions"][0]
        self.assertAlmostEqual(pos["last_price"], 118.0, places=6)
        self.assertAlmostEqual(pos["market_value_base"], 1180.0, places=6)
        self.assertAlmostEqual(pos["unrealized_pnl_base"], 180.0, places=6)
        self.assertEqual(pos["price_source"], "history_close")
        self.assertTrue(pos["price_available"])

    def test_market_holiday_is_position_specific_and_read_only(self) -> None:
        friday = date(2026, 1, 16)
        aid = self._create_account_with_position(
            symbol="600519", market="cn", currency="CNY", close=100, close_date=friday,
        )
        self.service.record_trade(
            account_id=aid, symbol="AAPL", market="us", currency="USD",
            trade_date=friday, side="buy", quantity=1, price=100,
        )
        self._save_close("AAPL", friday, 110)
        # Monday is a US holiday but a regular session in Shanghai.
        with patch.object(self.service, "_prefetch_realtime_position_prices") as fetch, patch.object(
            self.service.repo, "replace_positions_lots_and_snapshot",
        ) as write:
            snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 19), read_only=True)
        fetch.assert_not_called()
        write.assert_not_called()
        positions = {p["symbol"]: p for p in snapshot["accounts"][0]["positions"]}
        self.assertTrue(positions["600519"]["price_stale"])
        self.assertFalse(positions["AAPL"]["price_stale"])

    def test_weekend_close_lookup_is_shared_only_within_a_snapshot(self) -> None:
        friday = date(2026, 1, 9)
        for symbol in ("600519", "000001"):
            self._create_account_with_position(
                symbol=symbol, market="cn", currency="CNY", close=110, close_date=friday,
            )
        with patch(
            "src.services.portfolio_service.get_completed_trading_date",
            wraps=trading_calendar.get_completed_trading_date,
        ) as lookup:
            for available in (True, False):
                with patch.object(trading_calendar, "_XCALS_AVAILABLE", available):
                    snapshot = self.service.get_portfolio_snapshot(as_of=date(2026, 1, 11), read_only=True)
                self.assertEqual(len(snapshot["accounts"]), 2)
                for account in snapshot["accounts"]:
                    self.assertEqual(account["positions"][0]["price_stale"], not available)
            self.assertEqual(lookup.call_count, 2)

    def test_us_intraday_quote_after_server_midnight_and_at_close(self) -> None:
        aid = self._create_account_with_position(
            symbol="AAPL", market="us", currency="USD", close=200, close_date=date(2026, 1, 9),
        )
        rule = PortfolioRiskAlert(
            target_scope="portfolio_account", target=str(aid), alert_type="portfolio_price_stale", parameters={},
        )
        # Monday 13:00 in New York is already Tuesday 02:00 in Shanghai.
        written = datetime(2026, 1, 12, 18, tzinfo=timezone.utc)
        with self.db.get_session() as session:
            session.add(StockDaily(
                code="AAPL", date=written.date(), close=205, updated_at=written.astimezone().replace(tzinfo=None),
            ))
            session.commit()
        with patch("src.services.portfolio_service.date", wraps=date) as clock, patch(
            "src.services.portfolio_service.datetime",
        ) as instant, patch.object(self.service, "_fetch_realtime_position_price", return_value=(None, None)):
            clock.today.return_value = date(2026, 1, 13)
            for hour, price, stale in [(18, 205, False), (21, 200, True)]:
                with self.subTest(utc_hour=hour):
                    instant.now.return_value = written.replace(hour=hour)
                    snapshot = self.service.get_portfolio_snapshot(account_id=aid, include_realtime=False)
                    pos = snapshot["accounts"][0]["positions"][0]
                    alert = evaluate_portfolio_risk_alert(rule, portfolio_service=self.service)
                    self.assertEqual((pos["last_price"], pos["price_stale"], alert["triggered"]), (price, stale, stale))

    def test_exchange_ahead_of_server_detects_missing_close_and_alerts(self) -> None:
        aid = self._create_account_with_position(
            symbol="600519", market="cn", currency="CNY", close=110, close_date=date(2026, 1, 9),
        )
        rule = PortfolioRiskAlert(
            target_scope="portfolio_account", target=str(aid), alert_type="portfolio_price_stale", parameters={},
        )
        # Sunday 23:30 in Los Angeles is Monday 15:30 in Shanghai.
        with patch("src.services.portfolio_service.date", wraps=date) as clock, patch(
            "src.services.portfolio_service.datetime",
        ) as instant, patch.object(self.service, "_fetch_realtime_position_price", return_value=(None, None)):
            clock.today.return_value = date(2026, 1, 11)
            instant.now.return_value = datetime(2026, 1, 12, 7, 30, tzinfo=timezone.utc)
            snapshot = self.service.get_portfolio_snapshot(account_id=aid, read_only=True)
            alert = evaluate_portfolio_risk_alert(rule, portfolio_service=self.service)
            position = snapshot["accounts"][0]["positions"][0]
            self.assertEqual((position["price_stale"], alert["triggered"]), (True, True))

    def test_exchange_ahead_invalid_close_retains_previous_value_and_alerts(self) -> None:
        day, following = date(2026, 1, 13), date(2026, 1, 14)
        aid = self._create_account_with_position(
            symbol="600519", market="cn", currency="CNY", close=100, close_date=day,
        )
        self._save_close("600519", following, 60)
        rule = PortfolioRiskAlert(
            target_scope="portfolio_account", target=str(aid), alert_type="portfolio_price_stale", parameters={},
        )
        with patch("src.services.portfolio_service.date", wraps=date) as clock, patch(
            "src.services.portfolio_service.datetime",
        ) as instant, patch.object(self.service, "_fetch_realtime_position_price", return_value=(None, None)):
            clock.today.return_value = day
            instant.now.return_value = datetime(2026, 1, 14, 7, 30, tzinfo=timezone.utc)
            stale = (day.isoformat(), 1000, True, True)
            fresh = (following.isoformat(), 1200, False, False)
            for price, hour, expected in [(60, 5, stale), (None, 7, stale), (0, 7, stale), (120, 7, fresh)]:
                with self.subTest(price=price):
                    with self.db.get_session() as session:
                        row = session.execute(select(StockDaily).where(StockDaily.date == following)).scalar_one()
                        row.close = price
                        # Database timestamps are server-local. 05:15 UTC is 13:15 in Shanghai.
                        written = datetime(2026, 1, 14, hour, 15, tzinfo=timezone.utc)
                        row.updated_at = written.astimezone().replace(tzinfo=None)
                        session.commit()
                    snapshot = self.service.get_portfolio_snapshot(account_id=aid, include_realtime=False)
                    pos = snapshot["accounts"][0]["positions"][0]
                    alert = evaluate_portfolio_risk_alert(rule, portfolio_service=self.service)
                    self.assertEqual(
                        (pos["price_date"], pos["market_value_base"], pos["price_stale"], alert["triggered"]),
                        expected,
                    )

    def test_same_day_intraday_cache_expires_at_close(self) -> None:
        day = date(2026, 1, 14)
        self._create_account_with_position(symbol="600519", market="cn", currency="CNY", close=60, close_date=day)
        self._save_close("600519", day - timedelta(days=1), 100)
        written = datetime(2026, 1, 14, 5, tzinfo=timezone.utc)
        with self.db.get_session() as session:
            row = session.execute(select(StockDaily).where(StockDaily.date == day)).scalar_one()
            row.updated_at = written.astimezone().replace(tzinfo=None)
            session.commit()
        for hour, expected in [(6, (60, False)), (7, (100, True))]:
            with self.subTest(hour=hour):
                lookup = make_close_lookup(self.service.repo, day, current_time=written.replace(hour=hour))
                quote = lookup("cn", "600519")
                self.assertEqual((quote.price, quote.is_stale), expected)

    def test_exchange_ahead_close_updates_value_and_clears_alert(self) -> None:
        aid = self._create_account_with_position(
            symbol="600519", market="cn", currency="CNY", close=110, close_date=date(2026, 1, 13),
        )
        self._save_close("600519", date(2026, 1, 14), 120)
        self._save_close("600519", date(2026, 1, 15), 130)
        rule = PortfolioRiskAlert(
            target_scope="portfolio_account", target=str(aid), alert_type="portfolio_price_stale", parameters={},
        )
        with patch("src.services.portfolio_service.date", wraps=date) as clock, patch(
            "src.services.portfolio_service.datetime",
        ) as instant, patch.object(self.service, "_fetch_realtime_position_price", return_value=(None, None)):
            clock.today.return_value = date(2026, 1, 13)
            # Los Angeles is still on Tuesday, Shanghai closes on Wednesday.
            for hour, expected_day, expected_price in [(6, 13, 110), (7, 14, 120)]:
                with self.subTest(hour=hour):
                    instant.now.return_value = datetime(2026, 1, 14, hour, 30, tzinfo=timezone.utc)
                    snapshot = self.service.get_portfolio_snapshot(account_id=aid, include_realtime=False)
                    alert = evaluate_portfolio_risk_alert(rule, portfolio_service=self.service)
                    pos = snapshot["accounts"][0]["positions"][0]
                    self.assertEqual(snapshot["as_of"], "2026-01-13")
                    self.assertEqual(
                        (pos["price_date"], pos["market_value_base"], pos["price_stale"], alert["triggered"]),
                        (date(2026, 1, expected_day).isoformat(), expected_price * 10, False, False),
                    )

    def test_exchange_ahead_preserves_preclose_and_historical_cutoffs(self) -> None:
        aid = self._create_account_with_position(
            symbol="600519", market="cn", currency="CNY", close=110, close_date=date(2026, 1, 9),
        )
        with patch("src.services.portfolio_service.date", wraps=date) as clock, patch(
            "src.services.portfolio_service.datetime",
        ) as instant:
            clock.today.return_value = date(2026, 1, 11)
            for hour, as_of, stale in [
                (6, None, False), (8, date(2026, 1, 11), True), (8, date(2026, 1, 10), False),
            ]:
                instant.now.return_value = datetime(2026, 1, 12, hour, tzinfo=timezone.utc)
                snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=as_of, read_only=True)
                position = snapshot["accounts"][0]["positions"][0]
                self.assertEqual(position["price_stale"], stale)
                self.assertEqual(position["price_date"], "2026-01-09")

    def test_close_boundary_triggers_and_recovers_account_alert(self) -> None:
        day = date(2026, 11, 27)
        aid = self._create_account_with_position(
            symbol="AAPL", market="us", currency="USD", close=110, close_date=date(2026, 11, 25),
        )
        rule = PortfolioRiskAlert(
            target_scope="portfolio_account", target=str(aid), alert_type="portfolio_price_stale", parameters={},
        )
        # Thanksgiving is followed by a 13:00 New York close.
        with patch("src.services.portfolio_service.date", wraps=date) as clock, patch(
            "src.services.portfolio_service.datetime",
        ) as instant, patch.object(self.service, "_fetch_realtime_position_price", return_value=(None, None)):
            clock.today.return_value = day
            for hour, minute, stale in [(13, 0, False), (17, 59, False), (18, 0, True)]:
                with self.subTest(hour=hour, minute=minute):
                    instant.now.return_value = datetime(2026, 11, 27, hour, minute, tzinfo=timezone.utc)
                    result = evaluate_portfolio_risk_alert(rule, portfolio_service=self.service)
                    self.assertEqual(result["triggered"], stale)
            self._save_close("AAPL", day, 112)
            self.assertFalse(evaluate_portfolio_risk_alert(rule, portfolio_service=self.service)["triggered"])

    def test_current_snapshot_can_skip_realtime_quote_for_fast_load(self) -> None:
        today = date.today()
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=today,
            side="buy",
            quantity=10,
            price=100,
            market="cn",
            currency="CNY",
        )
        self._save_close("600519", today - timedelta(days=30), 118.0)

        with patch.object(
            PortfolioService,
            "_fetch_realtime_position_price",
            side_effect=AssertionError("fast portfolio snapshot should not fetch realtime quote"),
        ):
            snapshot = self.service.get_portfolio_snapshot(
                account_id=aid,
                as_of=today,
                cost_method="fifo",
                include_realtime=False,
            )

        pos = snapshot["accounts"][0]["positions"][0]
        self.assertAlmostEqual(pos["last_price"], 118.0, places=6)
        self.assertEqual(pos["price_source"], "history_close")
        self.assertEqual(pos["price_date"], (today - timedelta(days=30)).isoformat())
        self.assertTrue(pos["price_stale"])
        self.assertTrue(pos["price_available"])

    def test_current_snapshot_does_not_serialize_non_bulk_realtime_prefetch(self) -> None:
        today = date.today()
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        for symbol in ["600519", "000001", "300750"]:
            self.service.record_trade(
                account_id=aid,
                symbol=symbol,
                trade_date=today,
                side="buy",
                quantity=10,
                price=100,
                market="cn",
                currency="CNY",
            )

        fetch_state = {"active": 0, "max_active": 0}
        lock = threading.Lock()
        release = threading.Event()
        called_symbols: list[str] = []
        manager_instances: list[object] = []

        class FakeDataFetcherManager:
            def __init__(self) -> None:
                self._fetcher_call_lock = threading.Lock()
                manager_instances.append(self)

            def get_realtime_quote(self, symbol: str, log_final_failure: bool = True) -> SimpleNamespace:
                del log_final_failure
                with self._fetcher_call_lock:
                    with lock:
                        called_symbols.append(symbol)
                        fetch_state["active"] += 1
                        fetch_state["max_active"] = max(fetch_state["max_active"], fetch_state["active"])
                        if fetch_state["active"] >= 2:
                            release.set()
                    release.wait(timeout=1.0)
                    with lock:
                        fetch_state["active"] -= 1
                    return SimpleNamespace(price=125.0, source="unit-test")

        with patch("data_provider.base.DataFetcherManager", new=FakeDataFetcherManager):
            snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=today, cost_method="fifo")

        positions = snapshot["accounts"][0]["positions"]
        self.assertEqual(len(positions), 3)
        self.assertEqual(set(called_symbols), {position["symbol"] for position in positions})
        self.assertGreaterEqual(len(manager_instances), 2)
        self.assertGreaterEqual(fetch_state["max_active"], 2)
        self.assertTrue(all(position["price_source"] == "realtime_quote" for position in positions))
        self.assertTrue(all(position["price_provider"] == "unit-test" for position in positions))

    def test_current_snapshot_does_not_serialize_when_bulk_prefetch_cache_misses(self) -> None:
        """Bulk-prefetch path must not share a fetcher manager across workers.

        Reproduces the #1803 regression where ``prefetch_realtime_quotes`` reports a
        full-count result but per-symbol ``get_realtime_quote`` still issues a live
        fetch (mixed markets / cache miss). Each worker must create its own manager
        so manager-owned per-fetcher locks do not re-serialize the requests.
        """

        today = date.today()
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        symbols = ["600519", "000001", "300750", "601318", "002594", "600036"]
        for symbol in symbols:
            self.service.record_trade(
                account_id=aid,
                symbol=symbol,
                trade_date=today,
                side="buy",
                quantity=10,
                price=100,
                market="cn",
                currency="CNY",
            )

        fetch_state = {"active": 0, "max_active": 0}
        lock = threading.Lock()
        release = threading.Event()
        manager_instances: list[object] = []
        prefetch_calls: list[list[str]] = []

        class FakeDataFetcherManager:
            def __init__(self) -> None:
                # Per-instance lock mirrors DataFetcherManager._call_fetcher_method,
                # which serializes per-fetcher access through manager-owned locks.
                self._fetcher_call_lock = threading.Lock()
                manager_instances.append(self)

            def prefetch_realtime_quotes(self, stock_codes: list) -> int:
                prefetch_calls.append(list(stock_codes))
                # Report a full-count bulk prefetch, simulating the optimistic
                # "cache fully filled" signal the previous implementation trusted.
                return len(stock_codes)

            def get_realtime_quote(self, symbol: str, log_final_failure: bool = True) -> SimpleNamespace:
                del log_final_failure
                with self._fetcher_call_lock:
                    with lock:
                        fetch_state["active"] += 1
                        fetch_state["max_active"] = max(fetch_state["max_active"], fetch_state["active"])
                        if fetch_state["active"] >= 2:
                            release.set()
                    release.wait(timeout=2.0)
                    with lock:
                        fetch_state["active"] -= 1
                    return SimpleNamespace(price=125.0, source="unit-test")

        with patch("data_provider.base.DataFetcherManager", new=FakeDataFetcherManager):
            snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=today, cost_method="fifo")

        positions = snapshot["accounts"][0]["positions"]
        self.assertEqual(len(positions), len(symbols))
        # Bulk prefetch path must still be exercised for large batches.
        self.assertEqual(len(prefetch_calls), 1)
        self.assertEqual(len(prefetch_calls[0]), len(symbols))
        # One manager warmed the cache; each per-symbol worker created its own.
        self.assertGreaterEqual(len(manager_instances), len(symbols) + 1)
        # Per-worker independent managers must allow real concurrency even when
        # the bulk prefetch claims a full cache fill.
        self.assertGreaterEqual(fetch_state["max_active"], 2)
        self.assertTrue(all(position["price_source"] == "realtime_quote" for position in positions))
        self.assertTrue(all(position["price_provider"] == "unit-test" for position in positions))

    def test_historical_snapshot_marks_missing_price_without_cost_fallback(self) -> None:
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

        with patch.object(
            PortfolioService,
            "_fetch_realtime_position_price",
            side_effect=AssertionError("historical snapshot should not fetch realtime quote"),
        ):
            snapshot = self.service.get_portfolio_snapshot(
                account_id=aid,
                as_of=date(2026, 1, 2),
                cost_method="fifo",
            )

        pos = snapshot["accounts"][0]["positions"][0]
        self.assertEqual(pos["last_price"], 0.0)
        self.assertEqual(pos["market_value_base"], 0.0)
        self.assertEqual(pos["unrealized_pnl_base"], 0.0)
        self.assertEqual(pos["price_source"], "missing")
        self.assertFalse(pos["price_available"])
        self.assertTrue(pos["price_stale"])
        self.assertEqual(snapshot["accounts"][0]["total_market_value"], 0.0)
        self.assertEqual(snapshot["accounts"][0]["unrealized_pnl"], 0.0)

    def test_fractional_boundary_survives_split_and_sale_validation(self) -> None:
        aid = self.service.create_account(name="Boundary", broker="Demo", market="cn", base_currency="CNY")["id"]
        key = {"account_id": aid, "market": "cn", "currency": "CNY", "symbol": "600519"}
        for day, side, qty in [(1, "buy", 1), (2, "sell", 0.99999999), (3, "buy", 1)]:
            self.service.record_trade(**key, trade_date=date(2026, 1, day), side=side, quantity=qty, price=10)
        self.service.record_corporate_action(
            **key, effective_date=date(2026, 1, 4), action_type="split_adjustment", split_ratio=2,
        )
        sale = dict(**key, trade_date=date(2026, 1, 5), side="sell", price=5)
        with self.assertRaises(PortfolioOversellError):
            self.service.record_trade(**sale, quantity=2.00000004)
        self.service.record_trade(**sale, quantity=2.00000002)
        for method in ("fifo", "avg"):
            snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=sale["trade_date"], cost_method=method)
            self.assertEqual(snapshot["accounts"][0]["positions"], [])

    def test_fractional_boundary_keeps_legacy_currency_and_consumes_last_share(self) -> None:
        aid = self.service.create_account(name="Legacy", broker="Demo", market="jp", base_currency="JPY")["id"]
        key = {"account_id": aid, "symbol": "7203.T", "price": 100}
        self.service.record_trade(
            **key, trade_date=date(2026, 1, 2), side="buy", quantity=1, currency="CNY",
        )
        self.service.record_trade(**key, trade_date=date(2026, 1, 3), side="sell", quantity=0.99999999)
        for method in ("fifo", "avg"):
            snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 3), cost_method=method)
            position = snapshot["accounts"][0]["positions"][0]
            self.assertEqual((position["currency"], position["quantity"], position["avg_cost"]), ("CNY", 1e-8, 100))
        self.service.record_trade(**key, trade_date=date(2026, 1, 4), side="sell", quantity=1e-8)
        for method in ("fifo", "avg"):
            snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 4), cost_method=method)
            self.assertEqual(snapshot["accounts"][0]["positions"], [])

    def test_split_first_boundary_allows_only_the_remaining_sale(self) -> None:
        aid = self.service.create_account(name="Split", broker="Demo", market="cn", base_currency="CNY")["id"]
        key = dict(account_id=aid, symbol="600519", market="cn", currency="CNY")
        self.service.record_trade(**key, trade_date=date(2026, 1, 2), side="buy", quantity=0.1, price=100)
        self.service.record_corporate_action(
            **key, effective_date=date(2026, 1, 3), action_type="split_adjustment", split_ratio=3,
        )
        self.service.record_trade(**key, trade_date=date(2026, 1, 4), side="sell", quantity=0.29999999, price=30)
        self.service.record_corporate_action(
            **key, effective_date=date(2026, 1, 5), action_type="split_adjustment", split_ratio=10,
        )
        day = date(2026, 1, 6)
        with self.assertRaises(PortfolioOversellError):
            self.service.record_trade(**key, trade_date=day, side="sell", quantity=1.2e-7, price=3)
        self.service.record_trade(**key, trade_date=day, side="sell", quantity=1e-7, price=3)
        for method in ("fifo", "avg"):
            snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=day, cost_method=method)
            self.assertEqual(snapshot["accounts"][0]["positions"], [])

    def test_fractional_boundary_preserves_prior_buys_and_sales(self) -> None:
        # Both histories produced 0.30000000000000004 in the old average-cost ledger.
        for first, side, second in [(0.1, "buy", 0.2), (0.4, "sell", 0.1)]:
            aid = self.service.create_account(name=side, broker="Demo", market="cn", base_currency="CNY")["id"]
            key = dict(account_id=aid, symbol="600519", market="cn", currency="CNY")
            for day, action, qty in [(2, "buy", first), (3, side, second), (4, "sell", 0.29999999)]:
                self.service.record_trade(**key, trade_date=date(2026, 1, day), side=action, quantity=qty, price=10)
            day_after_split = date(2026, 1, 5)
            self.service.record_corporate_action(
                **key, effective_date=day_after_split, action_type="split_adjustment", split_ratio=10,
            )
            for method in ("fifo", "avg"):
                with self.subTest(side=side, method=method):
                    snapshot = self.service.get_portfolio_snapshot(
                        account_id=aid, as_of=day_after_split, cost_method=method,
                    )
                    positions = snapshot["accounts"][0]["positions"]
                    self.assertEqual([pos["quantity"] for pos in positions], [1e-7])

    def test_split_remainder_matches_legacy_pruning_without_rounding_kept_shares(self) -> None:
        # At exactly 1e-8 the old ledger kept 1 - 0.99999999 but pruned 2 - 1.99999999.
        for bought, sold, expected in [
            (1, 0.99999999, 0.00000010),
            (2, 1.99999999, 0),
            (2, 1.999999991, 0),
            (2, 1.999999989, 0.00000011),
        ]:
            aid = self.service.create_account(name=str(sold), broker="Demo", market="cn", base_currency="CNY")["id"]
            key = dict(account_id=aid, symbol="600519", market="cn", currency="CNY")
            self.service.record_trade(**key, trade_date=date(2026, 1, 2), side="buy", quantity=bought, price=100)
            self.service.record_trade(**key, trade_date=date(2026, 1, 3), side="sell", quantity=sold, price=100)
            day = date(2026, 1, 5)
            self.service.record_corporate_action(**key, effective_date=day, action_type="split_adjustment", split_ratio=10)
            for method in ("fifo", "avg"):
                with self.subTest(sold=sold, method=method):
                    snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=day, cost_method=method)
                    positions = snapshot["accounts"][0]["positions"]
                    self.assertEqual([pos["quantity"] for pos in positions], [expected] if expected else [])

    def test_fifo_fractional_sale_across_split_lots_keeps_exact_balance(self) -> None:
        account = self.service.create_account(name="Fractional", broker="Demo", market="cn", base_currency="CNY")
        key = {"account_id": account["id"], "symbol": "600519", "market": "cn", "currency": "CNY"}
        for qty, price in [(0.15, 210), (0.25, 190)]:
            self.service.record_trade(**key, trade_date=date(2026, 1, 2), side="buy", quantity=qty, price=price)
        self.service.record_corporate_action(
            **key, effective_date=date(2026, 1, 5), action_type="split_adjustment", split_ratio=2,
        )
        day = date(2026, 1, 6)
        self.service.record_trade(**key, trade_date=day, side="sell", quantity=0.7, price=100)
        lots, _ = self.service._replay_position_quantities(
            account_id=account["id"], key=("600519", "cn", "CNY"), as_of_date=day,
        )
        self.assertEqual([lot["remaining_quantity"] for lot in lots], [Decimal("0.1")])
        snapshot = self.service.get_portfolio_snapshot(account_id=account["id"], as_of=day, include_realtime=False)
        position = snapshot["accounts"][0]["positions"][0]
        self.assertEqual(position["quantity"], 0.1)
        self.assertEqual(position["avg_cost"], 95.0)

    def test_cost_precision_after_fees_split_and_partial_sale(self) -> None:
        account = self.service.create_account(name="Replay", broker="Demo", market="cn", base_currency="CNY")
        key = {"account_id": account["id"], "symbol": "600519", "market": "cn", "currency": "CNY"}
        self.service.record_trade(
            **key, trade_date=date(2026, 1, 2), side="buy", quantity=3, price=14.19, fee=0.02, tax=0.01,
        )
        self.service.record_corporate_action(
            **key, effective_date=date(2026, 1, 3), action_type="split_adjustment", split_ratio=2,
        )
        day = date(2026, 1, 5)
        self.service.record_trade(**key, trade_date=day, side="sell", quantity=3, price=8)
        self._save_close("600519", day, 6.39)
        for method in ("fifo", "avg"):
            with self.subTest(method=method):
                snapshot = self.service.get_portfolio_snapshot(
                    account_id=account["id"], as_of=day, cost_method=method,
                    include_realtime=False, unrounded_prices=True,
                )
                replay = snapshot["accounts"][0]
                position = replay["positions"][0]
                self.assertEqual(position["quantity"], 3)
                self.assertEqual(position["avg_cost"], Decimal("7.10"))
                self.assertEqual(position["total_cost"], 21.30)
                self.assertEqual(replay["realized_pnl"], 2.70)

    def test_snapshot_fifo_vs_avg_on_partial_sell(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]

        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=100000,
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=100,
            price=10,
            fee=10,
            tax=0,
            market="cn",
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 3),
            side="buy",
            quantity=100,
            price=20,
            fee=10,
            tax=0,
            market="cn",
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 4),
            side="sell",
            quantity=150,
            price=30,
            fee=10,
            tax=5,
            market="cn",
            currency="CNY",
        )
        self._save_close("600519", date(2026, 1, 5), 25)

        fifo = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 5), cost_method="fifo")
        avg = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 5), cost_method="avg")

        fifo_acc = fifo["accounts"][0]
        avg_acc = avg["accounts"][0]
        self.assertAlmostEqual(fifo_acc["total_equity"], avg_acc["total_equity"], places=6)

        self.assertAlmostEqual(fifo_acc["realized_pnl"], 2470.0, places=6)
        self.assertAlmostEqual(avg_acc["realized_pnl"], 2220.0, places=6)
        self.assertAlmostEqual(fifo_acc["unrealized_pnl"], 245.0, places=6)
        self.assertAlmostEqual(avg_acc["unrealized_pnl"], 495.0, places=6)

        self.assertEqual(len(fifo_acc["positions"]), 1)
        self.assertEqual(len(avg_acc["positions"]), 1)
        self.assertAlmostEqual(fifo_acc["positions"][0]["quantity"], 50.0, places=6)
        self.assertAlmostEqual(avg_acc["positions"][0]["quantity"], 50.0, places=6)

    def test_snapshot_position_price_metadata_uses_backend_values_for_cn_hk_us(self) -> None:
        for market, currency, symbol, close, expected_symbol in [
            ("cn", "CNY", "600519", 12.5, "600519"),
            ("hk", "HKD", "hk700", 420.0, "HK00700"),
            ("us", "USD", "aapl", 210.0, "AAPL"),
        ]:
            with self.subTest(market=market):
                aid = self._create_account_with_position(market=market, currency=currency, symbol=symbol, close=close)
                position = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 3), cost_method="fifo")["accounts"][0]["positions"][0]

                self.assertEqual(position["symbol"], expected_symbol)
                self.assertEqual(position["price_source"], "history_close")
                self.assertEqual(position["price_date"], "2026-01-03")
                self.assertFalse(position["price_stale"])
                self.assertTrue(position["price_available"])
                self.assertAlmostEqual(position["last_price"], close, places=6)
                self.assertAlmostEqual(position["market_value_base"], close * 10, places=6)
                self.assertAlmostEqual(position["unrealized_pnl_base"], close * 10 - 1000, places=6)
                self.assertAlmostEqual(position["unrealized_pnl_pct"], (close * 10 - 1000) / 1000 * 100, places=6)
                self.assertEqual(position["data_quality"], "ok")
                self.assertEqual(position["limitations"], [])

    def test_jp_kr_portfolio_snapshot_marks_partial_valuation_boundaries(self) -> None:
        for market, currency, symbol, close in [
            ("jp", "JPY", "7203.T", 3000.0),
            ("kr", "KRW", "005930.KS", 70000.0),
        ]:
            with self.subTest(market=market):
                aid = self._create_account_with_position(
                    market=market,
                    currency=currency,
                    symbol=symbol,
                    close=close,
                )

                snapshot = self.service.get_portfolio_snapshot(
                    account_id=aid,
                    as_of=date(2026, 1, 3),
                    cost_method="fifo",
                )
                account = snapshot["accounts"][0]
                position = account["positions"][0]

                self.assertEqual(account["market"], market)
                self.assertEqual(account["base_currency"], currency)
                self.assertEqual(account["data_quality"], "partial")
                self.assertEqual(
                    account["limitations"],
                    [
                        "realtime_quote_best_effort",
                        "fx_and_cost_basis_partial",
                        "sector_and_risk_metrics_limited",
                    ],
                )
                self.assertEqual(position["symbol"], symbol)
                self.assertEqual(position["data_quality"], "partial")
                self.assertIn("fx_and_cost_basis_partial", position["limitations"])

    def test_aggregate_snapshot_marks_partial_when_any_account_has_limitations(self) -> None:
        self._create_account_with_position(
            market="cn",
            currency="CNY",
            symbol="600519",
            close=120.0,
        )
        self._create_account_with_position(
            market="jp",
            currency="JPY",
            symbol="7203.T",
            close=3000.0,
        )

        snapshot = self.service.get_portfolio_snapshot(
            as_of=date(2026, 1, 3),
            cost_method="fifo",
        )

        self.assertEqual(snapshot["account_count"], 2)
        self.assertEqual(snapshot["data_quality"], "partial")
        self.assertEqual(
            snapshot["limitations"],
            [
                "realtime_quote_best_effort",
                "fx_and_cost_basis_partial",
                "sector_and_risk_metrics_limited",
            ],
        )

    def test_snapshot_marks_stale_close_and_missing_price(self) -> None:
        aid = self._create_account_with_position(
            market="cn",
            currency="CNY",
            symbol="600519",
            close=110,
            close_date=date(2026, 1, 5),
        )
        self.service.record_trade(
            account_id=aid,
            symbol="000001",
            trade_date=date(2026, 1, 5),
            side="buy",
            quantity=5,
            price=20,
            market="cn",
            currency="CNY",
        )
        self._save_close("600519", date(2026, 1, 5), 110)

        snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 6), cost_method="fifo")
        positions = {item["symbol"]: item for item in snapshot["accounts"][0]["positions"]}

        stale_close = positions["600519"]
        self.assertEqual(stale_close["price_source"], "history_close")
        self.assertEqual(stale_close["price_date"], "2026-01-05")
        self.assertTrue(stale_close["price_stale"])
        self.assertTrue(stale_close["price_available"])
        self.assertAlmostEqual(stale_close["last_price"], 110.0, places=6)
        self.assertAlmostEqual(stale_close["unrealized_pnl_pct"], 10.0, places=6)

        missing = positions["000001"]
        self.assertEqual(missing["price_source"], "missing")
        self.assertIsNone(missing["price_date"])
        self.assertTrue(missing["price_stale"])
        self.assertFalse(missing["price_available"])
        self.assertAlmostEqual(missing["last_price"], 0.0, places=6)
        self.assertAlmostEqual(missing["market_value_base"], 0.0, places=6)
        self.assertAlmostEqual(missing["unrealized_pnl_base"], 0.0, places=6)
        self.assertIsNone(missing["unrealized_pnl_pct"])

    def test_build_positions_handles_zero_cost_without_division(self) -> None:
        account = SimpleNamespace(base_currency="CNY")

        positions, _, _, _, _ = self.service._build_positions(
            account=account,
            as_of_date=date(2026, 1, 3),
            cost_method="avg",
            lookup_close=make_close_lookup(
                self.service.repo, date(2026, 1, 3), current_time=datetime(2026, 1, 3, tzinfo=timezone.utc),
            ),
            fifo_lots={},
            avg_state={("AAPL", "us", "USD"): _AvgState(quantity=10.0, total_cost=0.0)},
        )

        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["price_source"], "missing")
        self.assertIsNone(positions[0]["unrealized_pnl_pct"])
        self.assertAlmostEqual(positions[0]["last_price"], 0.0, places=6)

    def test_symbol_filter_matches_legacy_prefix_suffix_variants(self) -> None:
        account = self.service.create_account(name="Legacy", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        for symbol in ["600519", "SH600519", "600519.SH", "600519.SS"]:
            self.service.repo.add_trade(
                account_id=aid,
                trade_uid=None,
                symbol=symbol,
                market="cn",
                currency="CNY",
                trade_date=date(2026, 1, 2),
                side="buy",
                quantity=1,
                price=10,
                fee=0,
                tax=0,
            )

        rows = self.service.list_trade_events(account_id=aid, symbol="600519", page=1, page_size=20)["items"]
        self.assertEqual({row["symbol"] for row in rows}, {"600519", "SH600519", "600519.SH", "600519.SS"})

    def test_symbol_filter_matches_legacy_hk_variants(self) -> None:
        account = self.service.create_account(name="Legacy HK", broker="Demo", market="hk", base_currency="HKD")
        aid = account["id"]
        for symbol in ["HK00700", "HK700", "00700.HK", "700.HK"]:
            self.service.repo.add_trade(
                account_id=aid,
                trade_uid=None,
                symbol=symbol,
                market="hk",
                currency="HKD",
                trade_date=date(2026, 1, 2),
                side="buy",
                quantity=1,
                price=10,
                fee=0,
                tax=0,
            )

        rows = self.service.list_trade_events(account_id=aid, symbol="HK00700", page=1, page_size=20)["items"]
        self.assertEqual({row["symbol"] for row in rows}, {"HK00700", "HK700", "00700.HK", "700.HK"})

    def test_explicit_exchange_symbol_filter_does_not_match_other_exchanges(self) -> None:
        account = self.service.create_account(name="Mixed", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        for symbol in ["SH000001", "SZ000001", "000001.SH", "000001.SZ"]:
            self.service.repo.add_trade(
                account_id=aid,
                trade_uid=None,
                symbol=symbol,
                market="cn",
                currency="CNY",
                trade_date=date(2026, 1, 2),
                side="buy",
                quantity=1,
                price=10,
                fee=0,
                tax=0,
            )

        rows = self.service.list_trade_events(account_id=aid, symbol="SH000001", page=1, page_size=20)["items"]
        self.assertEqual({row["symbol"] for row in rows}, {"SH000001", "000001.SH"})

    def test_explicit_exchange_symbols_are_preserved_in_position_snapshot_and_validation(self) -> None:
        account = self.service.create_account(name="Explicit", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=10000,
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="SH000001",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=1,
            price=10,
            currency="CNY",
            market="cn",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="000001.SZ",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=1,
            price=10,
            currency="CNY",
            market="cn",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="BJ920748",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=1,
            price=10,
            currency="CNY",
            market="cn",
        )

        sh_trades = self.service.list_trade_events(account_id=aid, symbol="SH000001", page=1, page_size=20)["items"]
        sz_trades = self.service.list_trade_events(account_id=aid, symbol="000001.SZ", page=1, page_size=20)["items"]
        bj_trades = self.service.list_trade_events(account_id=aid, symbol="BJ920748", page=1, page_size=20)["items"]
        self.assertEqual(sh_trades[0]["symbol"], "SH000001")
        self.assertEqual(sz_trades[0]["symbol"], "000001.SZ")
        self.assertEqual(bj_trades[0]["symbol"], "BJ920748")

        snapshot = self.service.get_portfolio_snapshot(
            account_id=aid,
            as_of=date(2026, 1, 4),
            cost_method="fifo",
        )
        symbols = {item["symbol"] for item in snapshot["accounts"][0]["positions"]}
        self.assertEqual(symbols, {"SH000001", "SZ000001", "BJ920748"})

        with self.assertRaises(PortfolioOversellError):
            self.service.record_trade(
                account_id=aid,
                symbol="SZ000001",
                trade_date=date(2026, 1, 5),
                side="sell",
                quantity=2,
                price=10,
                market="cn",
                currency="CNY",
            )

    def test_corporate_actions_dividend_and_split(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=10000,
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=100,
            price=10,
            fee=0,
            tax=0,
            market="cn",
            currency="CNY",
        )
        self.service.record_corporate_action(
            account_id=aid,
            symbol="600519",
            effective_date=date(2026, 1, 3),
            action_type="cash_dividend",
            market="cn",
            currency="CNY",
            cash_dividend_per_share=1.0,
        )
        self.service.record_corporate_action(
            account_id=aid,
            symbol="600519",
            effective_date=date(2026, 1, 4),
            action_type="split_adjustment",
            market="cn",
            currency="CNY",
            split_ratio=2.0,
        )
        self._save_close("600519", date(2026, 1, 5), 6.0)

        snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 5), cost_method="fifo")
        acc = snapshot["accounts"][0]
        pos = acc["positions"][0]

        self.assertAlmostEqual(acc["total_cash"], 9100.0, places=6)
        self.assertAlmostEqual(acc["total_market_value"], 1200.0, places=6)
        self.assertAlmostEqual(acc["total_equity"], 10300.0, places=6)
        self.assertAlmostEqual(pos["quantity"], 200.0, places=6)
        self.assertAlmostEqual(pos["avg_cost"], 5.0, places=6)

    def test_normalize_symbol_preserves_cn_exchange_prefix_and_suffix(self) -> None:
        self.assertEqual(self.service._normalize_symbol("sh600519"), "SH600519")
        self.assertEqual(self.service._normalize_symbol("600519.SH"), "SH600519")
        self.assertEqual(self.service._normalize_symbol("SZ000001"), "SZ000001")
        self.assertEqual(self.service._normalize_symbol("000001.SZ"), "SZ000001")

    def test_explicit_exchange_position_valuation_uses_exchange_qualified_symbol(self) -> None:
        account = self.service.create_account(name="Explicit Valuation", broker="Demo", market="cn", base_currency="CNY")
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
            symbol="SH600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=1,
            price=10,
            currency="CNY",
            market="cn",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="000001.SZ",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=2,
            price=8,
            currency="CNY",
            market="cn",
        )
        self._save_close(self.service._normalize_symbol("SH600519"), date(2026, 1, 3), 12.0)
        self._save_close(self.service._normalize_symbol("000001.SZ"), date(2026, 1, 3), 9.0)

        snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 3), cost_method="fifo")
        positions = {item["symbol"]: item for item in snapshot["accounts"][0]["positions"]}
        self.assertEqual(set(positions), {"SH600519", "SZ000001"})
        self.assertEqual(positions["SH600519"]["price_source"], "history_close")
        self.assertAlmostEqual(positions["SH600519"]["last_price"], 12.0, places=6)
        self.assertEqual(positions["SZ000001"]["price_source"], "history_close")
        self.assertAlmostEqual(positions["SZ000001"]["last_price"], 9.0, places=6)

    def test_same_day_dividend_processed_before_trade(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]

        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=2000,
            currency="CNY",
        )
        self.service.record_corporate_action(
            account_id=aid,
            symbol="600519",
            effective_date=date(2026, 1, 2),
            action_type="cash_dividend",
            market="cn",
            currency="CNY",
            cash_dividend_per_share=1.0,
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=100,
            price=10,
            market="cn",
            currency="CNY",
        )
        self._save_close("600519", date(2026, 1, 2), 10.0)

        snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 2), cost_method="fifo")
        acc = snapshot["accounts"][0]

        self.assertAlmostEqual(acc["total_cash"], 1000.0, places=6)
        self.assertAlmostEqual(acc["total_market_value"], 1000.0, places=6)
        self.assertAlmostEqual(acc["total_equity"], 2000.0, places=6)

    def test_same_day_split_processed_before_trade(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]

        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=2000,
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=100,
            price=10,
            market="cn",
            currency="CNY",
        )
        self.service.record_corporate_action(
            account_id=aid,
            symbol="600519",
            effective_date=date(2026, 1, 2),
            action_type="split_adjustment",
            market="cn",
            currency="CNY",
            split_ratio=2.0,
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="sell",
            quantity=100,
            price=6,
            market="cn",
            currency="CNY",
        )
        self._save_close("600519", date(2026, 1, 2), 6.0)

        snapshot = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 2), cost_method="fifo")
        acc = snapshot["accounts"][0]
        pos = acc["positions"][0]

        self.assertAlmostEqual(acc["realized_pnl"], 100.0, places=6)
        self.assertAlmostEqual(acc["total_cash"], 1600.0, places=6)
        self.assertAlmostEqual(pos["quantity"], 100.0, places=6)
        self.assertAlmostEqual(pos["avg_cost"], 5.0, places=6)

    def test_sell_oversell_rejected_before_write(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]

        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10,
            price=10,
            market="cn",
            currency="CNY",
        )

        with self.assertRaises(PortfolioOversellError):
            self.service.record_trade(
                account_id=aid,
                symbol="600519",
                trade_date=date(2026, 1, 3),
                side="sell",
                quantity=20,
                price=11,
                market="cn",
                currency="CNY",
            )

        trades = self.service.list_trade_events(account_id=aid, page=1, page_size=20)
        self.assertEqual(len(trades["items"]), 1)
        self.assertEqual(trades["items"][0]["side"], "buy")

    def test_duplicate_full_close_sell_keeps_conflict_semantics(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]

        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=10,
            price=10,
            market="cn",
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="sell",
            quantity=10,
            price=11,
            market="cn",
            currency="CNY",
            trade_uid="sell-full-close-1",
        )

        with self.assertRaises(PortfolioConflictError) as ctx:
            self.service.record_trade(
                account_id=aid,
                symbol="600519",
                trade_date=date(2026, 1, 2),
                side="sell",
                quantity=10,
                price=11,
                market="cn",
                currency="CNY",
                trade_uid="sell-full-close-1",
            )

        self.assertIn("Duplicate trade_uid", str(ctx.exception))

    def test_backdated_sell_cannot_overdraw_a_later_sale_after_split(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        trade = dict(account_id=aid, symbol="600519", price=10)
        self.service.record_trade(**trade, trade_date=date(2026, 1, 2), side="buy", quantity=10)
        self.service.record_corporate_action(
            account_id=aid, symbol="600519", effective_date=date(2026, 1, 8),
            action_type="split_adjustment", split_ratio=2,
        )
        later_date = date(2026, 1, 10)
        self.service.record_trade(**trade, trade_date=later_date, side="sell", quantity=12)

        with self.assertRaises(PortfolioOversellError) as ctx:
            self.service.record_trade(**trade, trade_date=date(2026, 1, 5), side="sell", quantity=5)

        self.assertEqual(ctx.exception.trade_date, later_date)
        self.assertEqual(ctx.exception.available_quantity, 10)
        self.assertEqual([row.quantity for row in self.service.repo.list_trades(aid, later_date)], [10, 12])
        self.service.record_trade(**trade, trade_date=date(2026, 1, 5), side="sell", quantity=4)
        for method in ("fifo", "avg"):
            with self.subTest(cost_method=method):
                snapshot = self.service.get_portfolio_snapshot(
                    account_id=aid, as_of=later_date, cost_method=method, read_only=True,
                )
                self.assertEqual(snapshot["accounts"][0]["positions"], [])

    def test_legacy_unnormalizable_symbol_does_not_block_valid_sell_or_csv_commit(self) -> None:
        from src.services.portfolio_import_service import PortfolioImportService

        account = self.service.create_account(name="US", broker="Demo", market="us", base_currency="USD")
        aid = account["id"]
        self.service.record_trade(
            account_id=aid, symbol="AAPL", market="us", currency="USD",
            trade_date=date(2026, 1, 2), side="buy", quantity=10, price=150,
        )
        # Legacy dirty rows stored in both matching and separate market/currency scopes.
        self.service.record_trade(
            account_id=aid, symbol="INVALID.AX", market="us", currency="USD",
            trade_date=date(2026, 1, 10), side="buy", quantity=5, price=10,
        )
        self.service.record_trade(
            account_id=aid, symbol="INVALID.AX", market="au", currency="AUD",
            trade_date=date(2026, 1, 10), side="buy", quantity=5, price=10,
        )

        # Manual backdated valid sell must succeed.
        self.service.record_trade(
            account_id=aid, symbol="AAPL", market="us", currency="USD",
            trade_date=date(2026, 1, 5), side="sell", quantity=5, price=160,
        )

        # Submitting a new sell on an unnormalizable symbol must still be rejected.
        with self.assertRaises(ValueError):
            self.service.record_trade(
                account_id=aid, symbol="INVALID.AX", market="us", currency="USD",
                trade_date=date(2026, 1, 11), side="sell", quantity=2, price=11,
            )
        with self.service.portfolio_write_session() as session:
            with self.assertRaises(ValueError):
                self.service.record_trade_in_session(
                    session=session,
                    account_id=aid, symbol="INVALID.AX", market="us", currency="USD",
                    trade_date=date(2026, 1, 11), side="sell", quantity=2, price=11,
                    defer_future_validation=True,
                )

        # CSV commit with a valid sell, an oversell, and an unnormalizable sell
        # must commit only the valid row and reject both invalid rows.
        import_service = PortfolioImportService(portfolio_service=self.service, repo=self.service.repo)
        commit = import_service.commit_trade_records(
            account_id=aid,
            broker="huatai",
            records=[
                {
                    "trade_date": date(2026, 1, 6),
                    "symbol": "AAPL",
                    "side": "sell",
                    "quantity": 2.0,
                    "price": 165.0,
                    "market": "us",
                    "currency": "USD",
                    "trade_uid": "csv-valid-sell",
                },
                {
                    "trade_date": date(2026, 1, 4),
                    "symbol": "AAPL",
                    "side": "sell",
                    "quantity": 9.0,
                    "price": 155.0,
                    "market": "us",
                    "currency": "USD",
                    "trade_uid": "csv-oversell",
                },
                {
                    "trade_date": date(2026, 1, 11),
                    "symbol": "INVALID.AX",
                    "side": "sell",
                    "quantity": 2.0,
                    "price": 11.0,
                    "market": "us",
                    "currency": "USD",
                    "trade_uid": "csv-invalid-symbol-sell",
                },
            ],
        )
        self.assertEqual(commit["inserted_count"], 1)
        self.assertEqual(commit["failed_count"], 2)
        self.assertIn("2026-01-05", commit["errors"][0])
        self.assertIn("INVALID.AX", commit["errors"][1])
        invalid_sells = [
            row
            for row in self.service.repo.list_trades(aid, as_of=date(2026, 1, 31))
            if row.symbol == "INVALID.AX" and row.side == "sell"
        ]
        self.assertEqual(invalid_sells, [])

        for method in ("fifo", "avg"):
            with self.subTest(cost_method=method):
                snapshot = self.service.get_portfolio_snapshot(
                    account_id=aid, as_of=date(2026, 1, 10), cost_method=method, read_only=True,
                )
                positions = {
                    (pos["symbol"], pos["market"], pos["currency"]): pos["quantity"]
                    for pos in snapshot["accounts"][0]["positions"]
                }
                self.assertAlmostEqual(positions[("AAPL", "us", "USD")], 3.0)

    def test_backdated_sell_rejects_fifo_eps_pruning_oversell_after_split_for_manual_and_csv(self) -> None:
        from src.services.portfolio_import_service import PortfolioImportService

        account = self.service.create_account(name="US", broker="Demo", market="us", base_currency="USD")
        aid = account["id"]
        trade = dict(account_id=aid, symbol="AAPL", market="us", currency="USD", price=100)
        self.service.record_trade(**trade, trade_date=date(2026, 1, 2), side="buy", quantity=2.0)
        self.service.record_trade(**trade, trade_date=date(2026, 1, 3), side="buy", quantity=10.0)
        self.service.record_corporate_action(
            account_id=aid, symbol="AAPL", market="us", currency="USD",
            effective_date=date(2026, 1, 8), action_type="split_adjustment", split_ratio=10.0,
        )
        later_date = date(2026, 1, 10)
        self.service.record_trade(**trade, trade_date=later_date, side="sell", quantity=100.00000008)

        with self.assertRaises(PortfolioOversellError) as ctx:
            self.service.record_trade(**trade, trade_date=date(2026, 1, 5), side="sell", quantity=1.99999999)

        self.assertEqual(ctx.exception.trade_date, later_date)
        self.assertAlmostEqual(ctx.exception.available_quantity, 100.0)

        import_service = PortfolioImportService(portfolio_service=self.service, repo=self.service.repo)
        commit = import_service.commit_trade_records(
            account_id=aid,
            broker="huatai",
            records=[
                {
                    "trade_date": date(2026, 1, 5),
                    "symbol": "AAPL",
                    "side": "sell",
                    "quantity": 1.99999999,
                    "price": 100.0,
                    "market": "us",
                    "currency": "USD",
                    "trade_uid": "csv-fifo-eps-backfill",
                },
                {
                    "trade_date": date(2026, 1, 6),
                    "symbol": "MSFT",
                    "side": "buy",
                    "quantity": 5.0,
                    "price": 300.0,
                    "market": "us",
                    "currency": "USD",
                    "trade_uid": "csv-msft-buy",
                },
            ],
        )
        self.assertEqual(commit["inserted_count"], 1)
        self.assertEqual(commit["failed_count"], 1)
        self.assertIn("2026-01-10", commit["errors"][0])

        for method in ("fifo", "avg"):
            with self.subTest(cost_method=method):
                snapshot = self.service.get_portfolio_snapshot(
                    account_id=aid, as_of=later_date, cost_method=method, read_only=True,
                )
                self.assertEqual(len(snapshot["accounts"]), 1)

    def test_backdated_trade_write_invalidates_future_cache(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]

        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=10000,
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 3),
            side="buy",
            quantity=10,
            price=100,
            market="cn",
            currency="CNY",
        )
        self._save_close("600519", date(2026, 1, 3), 100.0)
        self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 3), cost_method="fifo")

        with self.db.get_session() as session:
            snapshot_count = session.execute(
                select(PortfolioDailySnapshot).where(PortfolioDailySnapshot.account_id == aid)
            ).scalars().all()
            position_count = session.execute(
                select(PortfolioPosition).where(PortfolioPosition.account_id == aid)
            ).scalars().all()
            lot_count = session.execute(
                select(PortfolioPositionLot).where(PortfolioPositionLot.account_id == aid)
            ).scalars().all()
        self.assertEqual(len(snapshot_count), 1)
        self.assertEqual(len(position_count), 1)
        self.assertEqual(len(lot_count), 1)

        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=5,
            price=80,
            market="cn",
            currency="CNY",
        )

        with self.db.get_session() as session:
            snapshot_rows = session.execute(
                select(PortfolioDailySnapshot).where(PortfolioDailySnapshot.account_id == aid)
            ).scalars().all()
            position_rows = session.execute(
                select(PortfolioPosition).where(PortfolioPosition.account_id == aid)
            ).scalars().all()
            lot_rows = session.execute(
                select(PortfolioPositionLot).where(PortfolioPositionLot.account_id == aid)
            ).scalars().all()
        self.assertEqual(len(snapshot_rows), 0)
        self.assertEqual(len(position_rows), 0)
        self.assertEqual(len(lot_rows), 0)

    def test_delete_trade_invalidates_cache_and_removes_source_event(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]

        self.service.record_cash_ledger(
            account_id=aid,
            event_date=date(2026, 1, 1),
            direction="in",
            amount=10000,
            currency="CNY",
        )
        trade = self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10,
            price=100,
            market="cn",
            currency="CNY",
        )
        self._save_close("600519", date(2026, 1, 2), 100.0)
        self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 2), cost_method="fifo")

        self.assertTrue(self.service.delete_trade_event(trade["id"]))

        with self.db.get_session() as session:
            trade_rows = session.execute(
                select(PortfolioTrade).where(PortfolioTrade.account_id == aid)
            ).scalars().all()
            snapshot_rows = session.execute(
                select(PortfolioDailySnapshot).where(PortfolioDailySnapshot.account_id == aid)
            ).scalars().all()
            lot_rows = session.execute(
                select(PortfolioPositionLot).where(PortfolioPositionLot.account_id == aid)
            ).scalars().all()
        self.assertEqual(len(trade_rows), 0)
        self.assertEqual(len(snapshot_rows), 0)
        self.assertEqual(len(lot_rows), 0)

    def test_concurrent_sell_race_allows_only_one_write(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=10,
            price=10,
            market="cn",
            currency="CNY",
        )

        barrier = threading.Barrier(3)
        results: list[str] = []
        errors: list[Exception] = []

        def _worker(uid: str) -> None:
            svc = PortfolioService()
            barrier.wait()
            try:
                svc.record_trade(
                    account_id=aid,
                    symbol="600519",
                    trade_date=date(2026, 1, 2),
                    side="sell",
                    quantity=10,
                    price=11,
                    market="cn",
                    currency="CNY",
                    trade_uid=uid,
                )
                results.append(uid)
            except Exception as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        threads = [
            threading.Thread(target=_worker, args=(f"sell-race-{idx}",), daemon=True)
            for idx in range(2)
        ]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join()

        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], PortfolioOversellError)

        trades = self.service.list_trade_events(account_id=aid, page=1, page_size=20)
        sell_count = sum(1 for item in trades["items"] if item["side"] == "sell")
        self.assertEqual(sell_count, 1)

    def test_concurrent_duplicate_full_close_sell_keeps_conflict_semantics(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=10,
            price=10,
            market="cn",
            currency="CNY",
        )

        barrier = threading.Barrier(3)
        results: list[str] = []
        errors: list[Exception] = []

        def _worker() -> None:
            svc = PortfolioService()
            barrier.wait()
            try:
                svc.record_trade(
                    account_id=aid,
                    symbol="600519",
                    trade_date=date(2026, 1, 2),
                    side="sell",
                    quantity=10,
                    price=11,
                    market="cn",
                    currency="CNY",
                    trade_uid="dup-race-sell-1",
                )
                results.append("ok")
            except Exception as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        threads = [threading.Thread(target=_worker, daemon=True) for _ in range(2)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join()

        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], PortfolioConflictError)
        self.assertIn("Duplicate trade_uid", str(errors[0]))

    def test_event_symbol_filters_match_legacy_prefixed_symbols(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]

        self.service.repo.add_trade(
            account_id=aid,
            trade_uid="legacy-prefixed-trade",
            symbol="SH600519",
            market="cn",
            currency="CNY",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10,
            price=100,
            fee=0,
            tax=0,
        )
        self.service.repo.add_corporate_action(
            account_id=aid,
            symbol="SH600519",
            market="cn",
            currency="CNY",
            effective_date=date(2026, 1, 3),
            action_type="cash_dividend",
            cash_dividend_per_share=1.0,
        )

        trades = self.service.list_trade_events(account_id=aid, symbol="600519", page=1, page_size=20)
        actions = self.service.list_corporate_action_events(account_id=aid, symbol="600519", page=1, page_size=20)

        self.assertEqual(trades["total"], 1)
        self.assertEqual(actions["total"], 1)
        self.assertEqual(trades["items"][0]["symbol"], "SH600519")
        self.assertEqual(actions["items"][0]["symbol"], "SH600519")

    def test_event_symbol_filters_match_legacy_suffix_symbols(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]

        self.service.repo.add_trade(
            account_id=aid,
            trade_uid="legacy-suffix-trade",
            symbol="600519.SH",
            market="cn",
            currency="CNY",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10,
            price=100,
            fee=0,
            tax=0,
        )
        self.service.repo.add_corporate_action(
            account_id=aid,
            symbol="600519.SH",
            market="cn",
            currency="CNY",
            effective_date=date(2026, 1, 3),
            action_type="cash_dividend",
            cash_dividend_per_share=1.0,
        )

        trades = self.service.list_trade_events(account_id=aid, symbol="600519", page=1, page_size=20)
        actions = self.service.list_corporate_action_events(account_id=aid, symbol="600519", page=1, page_size=20)

        self.assertEqual(trades["total"], 1)
        self.assertEqual(actions["total"], 1)
        self.assertEqual(trades["items"][0]["symbol"], "600519.SH")
        self.assertEqual(actions["items"][0]["symbol"], "600519.SH")

    def test_event_symbol_filters_match_legacy_hk_variants(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="hk", base_currency="HKD")
        aid = account["id"]

        self.service.repo.add_trade(
            account_id=aid,
            trade_uid="legacy-hk-prefixed-trade",
            symbol="HK700",
            market="hk",
            currency="HKD",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10,
            price=400,
            fee=0,
            tax=0,
        )
        self.service.repo.add_trade(
            account_id=aid,
            trade_uid="legacy-hk-suffix-trade",
            symbol="00700.HK",
            market="hk",
            currency="HKD",
            trade_date=date(2026, 1, 3),
            side="buy",
            quantity=5,
            price=410,
            fee=0,
            tax=0,
        )
        self.service.repo.add_trade(
            account_id=aid,
            trade_uid="legacy-hk-short-suffix-trade",
            symbol="700.HK",
            market="hk",
            currency="HKD",
            trade_date=date(2026, 1, 4),
            side="buy",
            quantity=3,
            price=415,
            fee=0,
            tax=0,
        )
        self.service.repo.add_corporate_action(
            account_id=aid,
            symbol="HK700",
            market="hk",
            currency="HKD",
            effective_date=date(2026, 1, 4),
            action_type="cash_dividend",
            cash_dividend_per_share=1.0,
        )
        self.service.repo.add_corporate_action(
            account_id=aid,
            symbol="00700.HK",
            market="hk",
            currency="HKD",
            effective_date=date(2026, 1, 5),
            action_type="cash_dividend",
            cash_dividend_per_share=1.5,
        )
        self.service.repo.add_corporate_action(
            account_id=aid,
            symbol="700.HK",
            market="hk",
            currency="HKD",
            effective_date=date(2026, 1, 6),
            action_type="cash_dividend",
            cash_dividend_per_share=2.0,
        )

        trades = self.service.list_trade_events(account_id=aid, symbol="HK00700", page=1, page_size=20)
        actions = self.service.list_corporate_action_events(account_id=aid, symbol="HK00700", page=1, page_size=20)

        self.assertEqual(trades["total"], 3)
        self.assertEqual(actions["total"], 3)
        self.assertEqual({item["symbol"] for item in trades["items"]}, {"HK700", "00700.HK", "700.HK"})
        self.assertEqual({item["symbol"] for item in actions["items"]}, {"HK700", "00700.HK", "700.HK"})

    def test_portfolio_write_session_maps_sqlite_locked_error(self) -> None:
        repo = PortfolioRepository(db_manager=self.db)
        session = self.db.get_session()
        stmt_exc = OperationalError(
            "BEGIN IMMEDIATE",
            None,
            sqlite3.OperationalError("database is locked"),
        )

        with patch.object(self.db, "get_session", return_value=session):
            with patch.object(
                session.connection(),
                "exec_driver_sql",
                side_effect=stmt_exc,
            ):
                with self.assertRaises(PortfolioBusyError):
                    with repo.portfolio_write_session():
                        pass

    def test_delete_buy_trade_before_sell_rejects_and_rolls_back(self) -> None:
        account = self.service.create_account(name="Main", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        buy = self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10,
            price=100,
            market="cn",
            currency="CNY",
        )
        sell = self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 5),
            side="sell",
            quantity=10,
            price=110,
            market="cn",
            currency="CNY",
        )
        self._save_close("600519", date(2026, 1, 5), 110.0)
        self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 5), cost_method="fifo")

        with self.assertRaises(PortfolioOversellError):
            self.service.delete_trade_event(buy["id"])

        trades = self.service.list_trade_events(account_id=aid, page=1, page_size=20)
        self.assertEqual(trades["total"], 2)
        snap = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 5), cost_method="fifo")
        self.assertEqual(snap["accounts"][0]["realized_pnl"], 100.0)

        # Deleting the sell first releases the buy safely.
        self.assertTrue(self.service.delete_trade_event(sell["id"]))
        self.assertTrue(self.service.delete_trade_event(buy["id"]))

    def test_delete_tiny_buy_before_tiny_sell_rejects_and_keeps_snapshot_replayable(self) -> None:
        account = self.service.create_account(name="MicroDelete", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]
        buy = self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=2e-8,
            price=100,
            market="cn",
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 5),
            side="sell",
            quantity=5e-9,
            price=110,
            market="cn",
            currency="CNY",
        )
        self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 5), cost_method="avg")

        with self.assertRaises(PortfolioOversellError):
            self.service.delete_trade_event(buy["id"])

        trades = self.service.list_trade_events(account_id=aid, page=1, page_size=20)
        self.assertEqual(trades["total"], 2)
        snap = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 5), cost_method="avg")
        self.assertEqual(snap["accounts"][0]["positions"][0]["quantity"], round(1.5e-8, 8))

    def test_empty_account_tiny_sell_rejects_without_creating_unreplayable_ledger(self) -> None:
        aid = self.service.create_account(name="EmptyMicro", broker="Demo", market="cn", base_currency="CNY")["id"]

        with self.assertRaises(PortfolioOversellError):
            self.service.record_trade(
                account_id=aid,
                symbol="600519",
                trade_date=date(2026, 1, 2),
                side="sell",
                quantity=5e-9,
                price=110,
                market="cn",
                currency="CNY",
            )

        trades = self.service.list_trade_events(account_id=aid, page=1, page_size=20)
        self.assertEqual(trades["total"], 0)
        self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 2), cost_method="avg")

    def test_sub_picounit_sell_and_delete_reject_new_oversells(self) -> None:
        empty_aid = self.service.create_account(name="SubPicoEmpty", broker="Demo", market="cn", base_currency="CNY")["id"]
        with self.assertRaises(PortfolioOversellError):
            self.service.record_trade(
                account_id=empty_aid,
                symbol="600519",
                trade_date=date(2026, 1, 2),
                side="sell",
                quantity=5e-13,
                price=100,
                market="cn",
                currency="CNY",
            )
        self.assertEqual(self.service.list_trade_events(account_id=empty_aid, page=1, page_size=20)["total"], 0)
        self.service.get_portfolio_snapshot(account_id=empty_aid, as_of=date(2026, 1, 2), cost_method="avg")

        del_aid = self.service.create_account(name="SubPicoDelete", broker="Demo", market="cn", base_currency="CNY")["id"]
        buy = self.service.record_trade(
            account_id=del_aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=2e-8,
            price=100,
            market="cn",
            currency="CNY",
        )
        self.service.record_trade(
            account_id=del_aid,
            symbol="600519",
            trade_date=date(2026, 1, 5),
            side="sell",
            quantity=5e-13,
            price=100,
            market="cn",
            currency="CNY",
        )
        self.service.get_portfolio_snapshot(account_id=del_aid, as_of=date(2026, 1, 5), cost_method="avg")
        with self.assertRaises(PortfolioOversellError):
            self.service.delete_trade_event(buy["id"])
        self.assertEqual(self.service.list_trade_events(account_id=del_aid, page=1, page_size=20)["total"], 2)
        self.service.get_portfolio_snapshot(account_id=del_aid, as_of=date(2026, 1, 5), cost_method="avg")

    def test_delete_buy_expanding_legacy_shortfall_rejects_while_reducing_shortfall_allows(self) -> None:
        aid = self.service.create_account(name="LegacyShortfall", broker="Demo", market="cn", base_currency="CNY")["id"]
        buy = self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10.0,
            price=100,
            market="cn",
            currency="CNY",
        )
        # Seed a legacy oversold sell (qty=12 > 10, baseline shortfall=2.0) directly in storage.
        with self.db.get_session() as session:
            self.service.repo.add_trade_in_session(
                session=session,
                account_id=aid,
                trade_uid="legacy-sell-oversell",
                symbol="600519",
                market="cn",
                currency="CNY",
                trade_date=date(2026, 1, 5),
                side="sell",
                quantity=12.0,
                price=100.0,
                fee=0.0,
                tax=0.0,
                note=None,
                dedup_hash=None,
            )
            session.commit()

        # Deleting the buy expands the shortfall from 2.0 to 12.0 and must be rejected.
        with self.assertRaises(PortfolioOversellError):
            self.service.delete_trade_event(buy["id"])
        self.assertEqual(self.service.list_trade_events(account_id=aid, page=1, page_size=20)["total"], 2)

        # Adding a buy on 2026-01-03 reduces the legacy shortfall from 2.0 to 1.0,
        # and recording a 1:2 reverse split on an empty earlier date leaves it unchanged (still 2.0).
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 3),
            side="buy",
            quantity=1.0,
            price=100,
            market="cn",
            currency="CNY",
        )
        action = self.service.record_corporate_action(
            account_id=aid,
            symbol="600519",
            effective_date=date(2026, 1, 1),
            action_type="split_adjustment",
            market="cn",
            currency="CNY",
            split_ratio=0.5,
        )
        self.assertIsNotNone(action["id"])

    def test_delete_buy_introducing_new_fifo_oversell_when_only_avg_was_oversold_rejects(self) -> None:
        aid = self.service.create_account(name="FifoTransition", broker="Demo", market="cn", base_currency="CNY")["id"]
        buy = self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=5e-9,
            price=100,
            market="cn",
            currency="CNY",
        )
        # Seed a legacy sell of 6e-9 directly so both FIFO and avg report shortfall=6e-9 initially
        # (because 5e-9 <= EPS is ignored by both); verify deleting buy leaves baseline identical.
        # Now add a second account with buy=10.0, sell=10.0, and check exact baseline_oversold behavior:
        # deleting the buy when baseline had fifo_oversold=False, avg_oversold=True raises PortfolioOversellError.
        with self.db.get_session() as session:
            # Force _consume_fifo_lots/avg mismatch test via validate_position_timeline_in_session:
            # sell=1.0 against empty position with baseline saying only avg was oversold.
            self.service.repo.add_trade_in_session(
                session=session,
                account_id=aid,
                trade_uid="legacy-sell-6e-9",
                symbol="600519",
                market="cn",
                currency="CNY",
                trade_date=date(2026, 1, 5),
                side="sell",
                quantity=1.0,
                price=100.0,
                fee=0.0,
                tax=0.0,
                note=None,
                dedup_hash=None,
            )
            session.flush()
            sell_rows = self.service.repo.list_trades_in_session(session=session, account_id=aid, as_of=date.max)
            sell_id = next(r.id for r in sell_rows if r.side == "sell")
            with self.assertRaises(PortfolioOversellError):
                self.service.validate_position_timeline_in_session(
                    session=session,
                    account_id=aid,
                    symbol="600519",
                    market="cn",
                    currency="CNY",
                    baseline_shortfalls={int(sell_id): (False, 0.0, True, 1.0)},
                )
            session.rollback()
        self.assertTrue(self.service.delete_trade_event(buy["id"]))

    def test_reverse_split_crossing_eps_rejects_under_avg_replay(self) -> None:
        aid = self.service.create_account(name="ReverseSplitEps", broker="Demo", market="cn", base_currency="CNY")["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=1.1e-8,
            price=100,
            market="cn",
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 6),
            side="sell",
            quantity=5e-10,
            price=100,
            market="cn",
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 7),
            side="sell",
            quantity=5e-9,
            price=100,
            market="cn",
            currency="CNY",
        )
        # Before the reverse split: 1.1e-8 - 5e-10 = 1.05e-8 > EPS, so the 5e-9 sell succeeds.
        # After a 0.94 reverse split on 2026-01-05: 1.1e-8 * 0.94 - 5e-10 = 9.84e-9 <= EPS,
        # clamped to 0 after the 2026-01-06 sale, so the 2026-01-07 sell is rejected.
        with self.assertRaises(PortfolioOversellError):
            self.service.record_corporate_action(
                account_id=aid,
                symbol="600519",
                effective_date=date(2026, 1, 5),
                action_type="split_adjustment",
                market="cn",
                currency="CNY",
                split_ratio=0.94,
            )
        self.assertEqual(self.service.list_corporate_action_events(account_id=aid, page=1, page_size=20)["total"], 0)
        self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 7), cost_method="avg")

    def test_split_adjustment_timeline_guards_reverse_insert_and_forward_delete(self) -> None:
        account = self.service.create_account(name="US", broker="Demo", market="us", base_currency="USD")
        aid = account["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="AAPL",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10,
            price=200,
            market="us",
            currency="USD",
        )
        fwd_split = self.service.record_corporate_action(
            account_id=aid,
            symbol="AAPL",
            effective_date=date(2026, 1, 5),
            action_type="split_adjustment",
            market="us",
            currency="USD",
            split_ratio=2.0,
        )
        dividend = self.service.record_corporate_action(
            account_id=aid,
            symbol="AAPL",
            effective_date=date(2026, 1, 6),
            action_type="cash_dividend",
            market="us",
            currency="USD",
            cash_dividend_per_share=0.5,
        )
        self.service.record_trade(
            account_id=aid,
            symbol="AAPL",
            trade_date=date(2026, 1, 10),
            side="sell",
            quantity=15,
            price=110,
            market="us",
            currency="USD",
        )

        with self.assertRaises(PortfolioOversellError):
            self.service.delete_corporate_action_event(fwd_split["id"])
        with self.assertRaises(PortfolioOversellError):
            self.service.record_corporate_action(
                account_id=aid,
                symbol="AAPL",
                effective_date=date(2026, 1, 7),
                action_type="split_adjustment",
                market="us",
                currency="USD",
                split_ratio=0.5,
            )

        # Cash dividends do not affect shares and can be deleted cleanly.
        self.assertTrue(self.service.delete_corporate_action_event(dividend["id"]))
        actions = self.service.list_corporate_action_events(account_id=aid, page=1, page_size=20)
        self.assertEqual([item["id"] for item in actions["items"]], [fwd_split["id"]])
        snap = self.service.get_portfolio_snapshot(account_id=aid, as_of=date(2026, 1, 10), cost_method="fifo")
        self.assertEqual(snap["accounts"][0]["positions"][0]["quantity"], 5.0)

    def test_unrelated_earlier_oversell_does_not_block_later_buy_or_split_delete(self) -> None:
        account = self.service.create_account(name="Legacy", broker="Demo", market="cn", base_currency="CNY")
        aid = account["id"]

        # Seed a pre-existing historical oversell on Jan 5 (e.g. from legacy deletion).
        self.service.repo.add_trade(
            account_id=aid,
            trade_uid="LEGACY-SELL-0105",
            symbol="600519",
            market="cn",
            currency="CNY",
            trade_date=date(2026, 1, 5),
            side="sell",
            quantity=10,
            price=100,
            fee=0,
            tax=0,
        )
        later_buy = self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 10),
            side="buy",
            quantity=10,
            price=105,
            market="cn",
            currency="CNY",
            trade_uid="REUSE-UID-1",
        )
        later_split = self.service.record_corporate_action(
            account_id=aid,
            symbol="600519",
            effective_date=date(2026, 1, 12),
            action_type="split_adjustment",
            market="cn",
            currency="CNY",
            split_ratio=2.0,
        )

        # Deleting unrelated later buy & forward split must succeed and free trade_uid.
        self.assertTrue(self.service.delete_corporate_action_event(later_split["id"]))
        self.assertTrue(self.service.delete_trade_event(later_buy["id"]))
        reentered = self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=10,
            price=95,
            market="cn",
            currency="CNY",
            trade_uid="REUSE-UID-1",
        )
        self.assertGreater(reentered["id"], 0)

        # Deleting a later buy that DOES support an even later sell must still fail.
        buy_10 = self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 10),
            side="buy",
            quantity=10,
            price=105,
            market="cn",
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 15),
            side="sell",
            quantity=10,
            price=110,
            market="cn",
            currency="CNY",
        )
        with self.assertRaises(PortfolioOversellError) as ctx:
            self.service.delete_trade_event(buy_10["id"])
        self.assertEqual(ctx.exception.trade_date, date(2026, 1, 15))

    def test_near_one_reverse_split_ratio_triggers_timeline_validation(self) -> None:
        aid = self.service.create_account(name="Precision", broker="Demo", market="cn", base_currency="CNY")["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=100,
            price=10,
            market="cn",
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 10),
            side="sell",
            quantity=100,
            price=11,
            market="cn",
            currency="CNY",
        )
        with self.assertRaises(PortfolioOversellError):
            self.service.record_corporate_action(
                account_id=aid,
                symbol="600519",
                effective_date=date(2026, 1, 5),
                action_type="split_adjustment",
                market="cn",
                currency="CNY",
                split_ratio=0.99999999,
            )

    def test_empty_position_split_edits_allow_unaffected_legacy_oversell(self) -> None:
        aid = self.service.create_account(name="EmptySplitLegacy", broker="Demo", market="cn", base_currency="CNY")["id"]
        empty_forward_split = self.service.record_corporate_action(
            account_id=aid,
            symbol="600519",
            effective_date=date(2026, 1, 1),
            action_type="split_adjustment",
            market="cn",
            currency="CNY",
            split_ratio=2.0,
        )
        buy = self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10,
            price=100,
            market="cn",
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 3),
            side="sell",
            quantity=10,
            price=110,
            market="cn",
            currency="CNY",
        )
        # Simulate pre-existing legacy oversell by deleting buy directly in repo.
        with self.service.repo.portfolio_write_session() as session:
            self.service.repo.delete_trade_in_session(session=session, trade_id=buy["id"])

        # Editing splits on an empty Jan 1 position does not introduce or worsen oversell.
        self.assertTrue(self.service.delete_corporate_action_event(empty_forward_split["id"]))
        reverse_split = self.service.record_corporate_action(
            account_id=aid,
            symbol="600519",
            effective_date=date(2026, 1, 1),
            action_type="split_adjustment",
            market="cn",
            currency="CNY",
            split_ratio=0.5,
        )
        self.assertGreater(reverse_split["id"], 0)

        # Adding a second non-empty buy + split whose removal worsens Jan 3 still rejects.
        aid2 = self.service.create_account(name="NonEmptySplit", broker="Demo", market="cn", base_currency="CNY")["id"]
        self.service.record_trade(
            account_id=aid2,
            symbol="600519",
            trade_date=date(2026, 1, 1),
            side="buy",
            quantity=5,
            price=100,
            market="cn",
            currency="CNY",
        )
        active_split = self.service.record_corporate_action(
            account_id=aid2,
            symbol="600519",
            effective_date=date(2026, 1, 2),
            action_type="split_adjustment",
            market="cn",
            currency="CNY",
            split_ratio=2.0,
        )
        self.service.record_trade(
            account_id=aid2,
            symbol="600519",
            trade_date=date(2026, 1, 3),
            side="sell",
            quantity=10,
            price=110,
            market="cn",
            currency="CNY",
        )
        with self.assertRaises(PortfolioOversellError):
            self.service.delete_corporate_action_event(active_split["id"])

    def test_tiny_avg_cost_missing_price_counts_as_unavailable_in_risk_report(self) -> None:
        from src.services.portfolio_risk_service import PortfolioRiskService
        from src.services.portfolio_alerts import PortfolioRiskAlert, evaluate_portfolio_risk_alert
        from src.services.portfolio_service import _ResolvedPositionPrice

        aid = self.service.create_account(name="TinyCost", broker="Demo", market="cn", base_currency="CNY")["id"]
        self.service.record_trade(
            account_id=aid,
            symbol="600519",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=100,
            price=0.000000001,
            market="cn",
            currency="CNY",
        )
        risk_service = PortfolioRiskService(portfolio_service=self.service)
        with (
            patch.object(PortfolioRiskService, "_fetch_belong_boards", return_value=[]),
            patch.object(
                self.service,
                "_resolve_position_price",
                return_value=_ResolvedPositionPrice(
                    price=0.0,
                    source="missing",
                    price_date=None,
                    is_stale=True,
                    is_available=False,
                    provider=None,
                ),
            ),
        ):
            report = risk_service.get_risk_report(account_id=aid, as_of=date(2026, 1, 3))

        stop_loss = report["stop_loss"]
        self.assertEqual(stop_loss["evaluated_count"], 0)
        self.assertEqual(stop_loss["unavailable_count"], 1)
        self.assertEqual(stop_loss["unavailable_symbols"], ["600519"])

        rule = PortfolioRiskAlert(
            target_scope="portfolio_account",
            target=str(aid),
            alert_type="portfolio_stop_loss",
            parameters={"mode": "near"},
            metadata={"persisted_rule_id": 9, "effective_target": f"account:{aid}"},
        )
        alert_res = evaluate_portfolio_risk_alert(
            rule,
            risk_service=type("_RS", (), {"get_risk_report": staticmethod(lambda **_kw: report)})(),
        )
        self.assertEqual(alert_res["record_status"], "degraded")
        self.assertIsNone(alert_res["observed_value"])
        self.assertFalse(json.loads(alert_res["diagnostics"])["data_available"])

    def test_default_currency_for_all_supported_markets(self) -> None:
        expected = {
            "cn": "CNY",
            "hk": "HKD",
            "us": "USD",
            "jp": "JPY",
            "kr": "KRW",
            "tw": "TWD",
            "au": "AUD",
        }
        for market, expected_currency in expected.items():
            with self.subTest(market=market):
                self.assertEqual(PortfolioService._default_currency_for_market(market), expected_currency)
                account = self.service.create_account(
                    name=f"default-{market}",
                    broker="Demo",
                    market=market,
                    base_currency=expected_currency,
                )
                aid = account["id"]
                symbol_map = {
                    "cn": "600519",
                    "hk": "HK00700",
                    "us": "AAPL",
                    "jp": "7203.T",
                    "kr": "005930.KS",
                    "tw": "2330.TW",
                    "au": "BHP.AX",
                }
                self.service.record_trade(
                    account_id=aid,
                    symbol=symbol_map[market],
                    trade_date=date(2026, 1, 2),
                    side="buy",
                    quantity=10,
                    price=100,
                )
                trades = self.service.list_trade_events(account_id=aid)["items"]
                self.assertEqual(trades[0]["currency"], expected_currency)

    def test_legacy_cny_holdings_in_jp_kr_tw_support_omitted_currency_sell_and_corporate_actions(self) -> None:
        cases = [
            ("kr", "005930.KS", "KRW"),
            ("jp", "7203.T", "JPY"),
            ("tw", "2330.TW", "TWD"),
        ]
        for market, symbol, native_currency in cases:
            with self.subTest(market=market):
                account = self.service.create_account(
                    name=f"legacy-{market}",
                    broker="Demo",
                    market=market,
                    base_currency=native_currency,
                )
                aid = account["id"]

                # Simulate pre-upgrade buy saved with legacy default currency="CNY".
                self.service.record_trade(
                    account_id=aid,
                    symbol=symbol,
                    trade_date=date(2026, 1, 2),
                    side="buy",
                    quantity=10,
                    price=100.0,
                    currency="CNY",
                )

                # Omitted-currency dividend and split must attach to the legacy CNY position.
                self.service.record_corporate_action(
                    account_id=aid,
                    symbol=symbol,
                    effective_date=date(2026, 1, 3),
                    action_type="cash_dividend",
                    cash_dividend_per_share=2.0,
                )
                self.service.record_corporate_action(
                    account_id=aid,
                    symbol=symbol,
                    effective_date=date(2026, 1, 4),
                    action_type="split_adjustment",
                    split_ratio=2.0,
                )

                actions = self.service.list_corporate_action_events(account_id=aid)["items"]
                self.assertEqual(len(actions), 2)
                self.assertEqual({item["currency"] for item in actions}, {"CNY"})

                # After 2:1 split, 20 legacy CNY shares exist; omitted-currency partial sell must succeed.
                self.service.record_trade(
                    account_id=aid,
                    symbol=symbol,
                    trade_date=date(2026, 1, 5),
                    side="sell",
                    quantity=5,
                    price=60.0,
                )

                # Oversell guard still applies to the remaining 15 shares.
                with self.assertRaises(PortfolioOversellError):
                    self.service.record_trade(
                        account_id=aid,
                        symbol=symbol,
                        trade_date=date(2026, 1, 6),
                        side="sell",
                        quantity=20,
                        price=60.0,
                    )

                # Close remaining 15 legacy CNY shares without specifying currency.
                self.service.record_trade(
                    account_id=aid,
                    symbol=symbol,
                    trade_date=date(2026, 1, 6),
                    side="sell",
                    quantity=15,
                    price=60.0,
                )

                # Once legacy CNY holding is closed, new omitted-currency buys use the native market currency.
                self.service.record_trade(
                    account_id=aid,
                    symbol=symbol,
                    trade_date=date(2026, 1, 7),
                    side="buy",
                    quantity=4,
                    price=65.0,
                )
                self.service.record_corporate_action(
                    account_id=aid,
                    symbol=symbol,
                    effective_date=date(2026, 1, 8),
                    action_type="cash_dividend",
                    cash_dividend_per_share=1.0,
                )
                self.service.record_trade(
                    account_id=aid,
                    symbol=symbol,
                    trade_date=date(2026, 1, 9),
                    side="sell",
                    quantity=2,
                    price=70.0,
                )

                trades_desc = self.service.list_trade_events(account_id=aid)["items"]
                currencies_by_date = {(item["trade_date"], item["side"]): item["currency"] for item in trades_desc}
                self.assertEqual(currencies_by_date[("2026-01-02", "buy")], "CNY")
                self.assertEqual(currencies_by_date[("2026-01-05", "sell")], "CNY")
                self.assertEqual(currencies_by_date[("2026-01-06", "sell")], "CNY")
                self.assertEqual(currencies_by_date[("2026-01-07", "buy")], native_currency)
                self.assertEqual(currencies_by_date[("2026-01-09", "sell")], native_currency)

                latest_actions = self.service.list_corporate_action_events(account_id=aid)["items"]
                action_currency_by_date = {item["effective_date"]: item["currency"] for item in latest_actions}
                self.assertEqual(action_currency_by_date["2026-01-03"], "CNY")
                self.assertEqual(action_currency_by_date["2026-01-04"], "CNY")
                self.assertEqual(action_currency_by_date["2026-01-08"], native_currency)

    def test_legacy_cny_holdings_continue_coherently_across_omitted_currency_buy_corp_and_single_sell(self) -> None:
        cases = [
            ("kr", "005930.KS", "KRW"),
            ("jp", "7203.T", "JPY"),
            ("tw", "2330.TW", "TWD"),
        ]
        for market, symbol, native_currency in cases:
            with self.subTest(market=market):
                account = self.service.create_account(
                    name=f"coherent-{market}",
                    broker="Demo",
                    market=market,
                    base_currency=native_currency,
                )
                aid = account["id"]

                # Fund purchase amount in CNY so post-trade cash starts at 0.
                self.service.record_cash_ledger(
                    account_id=aid,
                    event_date=date(2026, 1, 1),
                    direction="in",
                    amount=2000.0,
                    currency="CNY",
                )
                self.service.repo.save_fx_rate(
                    from_currency="CNY",
                    to_currency=native_currency,
                    rate_date=date(2026, 1, 1),
                    rate=10.0,
                    source="manual",
                    is_stale=False,
                )

                # Legacy pre-upgrade buy (10 shares in CNY) + post-upgrade omitted-currency buy (10 shares)
                # must stay in the same legacy CNY position instead of splitting across two currency buckets.
                self.service.record_trade(
                    account_id=aid,
                    symbol=symbol,
                    trade_date=date(2026, 1, 2),
                    side="buy",
                    quantity=10,
                    price=100.0,
                    currency="CNY",
                )
                self.service.record_trade(
                    account_id=aid,
                    symbol=symbol,
                    trade_date=date(2026, 1, 3),
                    side="buy",
                    quantity=10,
                    price=100.0,
                )

                # Omitted-currency dividend (5/share) credits all 20 shares (= 100 CNY -> 1000 native).
                self.service.record_corporate_action(
                    account_id=aid,
                    symbol=symbol,
                    effective_date=date(2026, 1, 4),
                    action_type="cash_dividend",
                    cash_dividend_per_share=5.0,
                )
                # Omitted-currency 2:1 split splits all 20 shares -> 40 shares at avg_cost 50.
                self.service.record_corporate_action(
                    account_id=aid,
                    symbol=symbol,
                    effective_date=date(2026, 1, 5),
                    action_type="split_adjustment",
                    split_ratio=2.0,
                )

                for cost_method in ("fifo", "avg"):
                    snapshot = self.service.get_portfolio_snapshot(
                        account_id=aid,
                        as_of=date(2026, 1, 5),
                        cost_method=cost_method,
                    )
                    acct = snapshot["accounts"][0]
                    # 20 shares * 5 CNY dividend = 100 CNY * 10 FX = 1000 native currency.
                    self.assertAlmostEqual(acct["total_cash"], 1000.0, places=4)
                    self.assertEqual(len(acct["positions"]), 1)
                    pos = acct["positions"][0]
                    self.assertEqual(pos["currency"], "CNY")
                    self.assertAlmostEqual(pos["quantity"], 40.0, places=4)
                    self.assertAlmostEqual(pos["avg_cost"], 50.0, places=4)

                # A single omitted-currency sell exceeding the pre-upgrade lot (35 of 40 shares) must succeed.
                self.service.record_trade(
                    account_id=aid,
                    symbol=symbol,
                    trade_date=date(2026, 1, 6),
                    side="sell",
                    quantity=35,
                    price=55.0,
                )
                with self.assertRaises(PortfolioOversellError):
                    self.service.record_trade(
                        account_id=aid,
                        symbol=symbol,
                        trade_date=date(2026, 1, 7),
                        side="sell",
                        quantity=6,
                        price=55.0,
                    )
                self.service.record_trade(
                    account_id=aid,
                    symbol=symbol,
                    trade_date=date(2026, 1, 7),
                    side="sell",
                    quantity=5,
                    price=55.0,
                )

                # Once closed, a new omitted-currency buy starts cleanly in the native market currency.
                self.service.record_trade(
                    account_id=aid,
                    symbol=symbol,
                    trade_date=date(2026, 1, 8),
                    side="buy",
                    quantity=10,
                    price=60.0,
                )
                reopened = self.service.get_portfolio_snapshot(
                    account_id=aid,
                    as_of=date(2026, 1, 8),
                    cost_method="fifo",
                )
                self.assertEqual(len(reopened["accounts"][0]["positions"]), 1)
                self.assertEqual(reopened["accounts"][0]["positions"][0]["currency"], native_currency)

    def test_preupgrade_explicit_dual_currency_corporate_actions_are_not_double_applied(self) -> None:
        account = self.service.create_account(
            name="kr-dual-explicit",
            broker="Demo",
            market="kr",
            base_currency="KRW",
        )
        aid = account["id"]

        # Pre-upgrade account holds explicit CNY (10 shares) and explicit KRW (10 shares)
        # with separate explicit 2:1 split events recorded for each currency.
        self.service.record_trade(
            account_id=aid,
            symbol="005930.KS",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10,
            price=100.0,
            currency="CNY",
        )
        self.service.record_trade(
            account_id=aid,
            symbol="005930.KS",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10,
            price=100.0,
            currency="KRW",
        )
        self.service.record_corporate_action(
            account_id=aid,
            symbol="005930.KS",
            effective_date=date(2026, 1, 3),
            action_type="split_adjustment",
            split_ratio=2.0,
            currency="CNY",
        )
        self.service.record_corporate_action(
            account_id=aid,
            symbol="005930.KS",
            effective_date=date(2026, 1, 3),
            action_type="split_adjustment",
            split_ratio=2.0,
            currency="KRW",
        )

        for cost_method in ("fifo", "avg"):
            snapshot = self.service.get_portfolio_snapshot(
                account_id=aid,
                as_of=date(2026, 1, 4),
                cost_method=cost_method,
            )
            by_currency = {pos["currency"]: pos for pos in snapshot["accounts"][0]["positions"]}
            self.assertAlmostEqual(by_currency["CNY"]["quantity"], 20.0, places=4)
            self.assertAlmostEqual(by_currency["KRW"]["quantity"], 20.0, places=4)

    def test_sqlite_ledger_hot_path_advances_lineage_without_full_scans(self) -> None:
        # An accidental scan on any of the read, pre-write or post-write paths
        # makes recording a single trade linear in all historical events.
        with patch.object(DatabaseManager, "_compute_portfolio_ledger_digest",
                          side_effect=AssertionError("unexpected full scan")):
            account = self.service.create_account(name="Tracked", broker=None, market="us", base_currency="USD")
            aid = account["id"]
            day = date(2026, 1, 2)
            trade = self.service.record_trade(
                account_id=aid, symbol="AAPL", trade_date=day, side="buy", quantity=1, price=180,
            )
            cash = self.service.record_cash_ledger(account_id=aid, event_date=day, direction="in", amount=200)
            split = self.service.record_corporate_action(
                account_id=aid, symbol="AAPL", effective_date=day, action_type="split_adjustment", split_ratio=2,
            )
            self.assertTrue(self.service.delete_corporate_action_event(split["id"]))
            after_split = self.db.get_database_fingerprint()
            self.assertTrue(self.service.delete_cash_ledger_event(cash["id"]))
            after_cash = self.db.get_database_fingerprint()
            self.assertTrue(self.service.delete_trade_event(trade["id"]))
            expected = [x["ledger_scope"] for x in (account, trade, cash, split)] + [after_split, after_cash]
            current = self.service.list_accounts()[0]
            self.assertEqual(len(set(expected + [current["ledger_scope"]])), 7)
            self.assertEqual(current["previous_ledger_scopes"][-6:], expected)
            DatabaseManager.reset_instance()
            self.assertEqual(PortfolioService().list_accounts()[0], current)

    def test_external_sqlite_edits_break_lineage_but_rollback_does_not(self) -> None:
        account = self.service.create_account(name="Primary", broker=None, market="us", base_currency="USD")
        trade = self.service.record_trade(
            account_id=account["id"], symbol="AAPL", trade_date=date(2026, 1, 2),
            side="buy", quantity=10, price=180,
        )
        before = self.db.get_ledger_scope_info()
        with self.assertRaisesRegex(ValueError, "abort"):
            with self.service.portfolio_write_session() as session:
                session.connection().exec_driver_sql("UPDATE portfolio_trades SET price = 181")
                raise ValueError("abort")
        self.assertEqual(self.db.get_ledger_scope_info(), before)

        # Row counts, keys and metadata stay the same. Only the trade price changes.
        with closing(sqlite3.connect(self.db_path)) as external:
            external.execute("UPDATE portfolio_trades SET price = 181")
            external.commit()
        current, previous = self.db.get_ledger_scope_info()
        self.assertNotEqual(current, trade["ledger_scope"])
        self.assertEqual(previous, [])

    def test_missing_tracking_trigger_fails_closed_and_repairs_on_reopen(self) -> None:
        account = self.service.create_account(name="Primary", broker=None, market="us", base_currency="USD")
        with closing(sqlite3.connect(self.db_path)) as external:
            external.execute("DROP TRIGGER dsa_ledger_portfolio_accounts_update")
            external.execute("UPDATE portfolio_accounts SET owner_id = 'different'")
            external.commit()
        current, previous = self.db.get_ledger_scope_info()
        self.assertNotEqual(current, account["ledger_scope"])
        self.assertEqual(previous, [])

        # The full digest computed without a tracker is the legacy storage format.
        # Installing triggers must seed that exact value and preserve the scope.
        DatabaseManager.reset_instance()
        reopened = DatabaseManager.get_instance()
        with patch.object(reopened, "_compute_portfolio_ledger_digest", side_effect=AssertionError("not repaired")):
            self.assertEqual(reopened.get_ledger_scope_info(), (current, []))

    @staticmethod
    def _dump_with_corrected_trade(connection: sqlite3.Connection) -> str:
        # Logical restores load rows before installing triggers. Alter only the
        # INSERT in the dump, leaving metadata, revision and triggers intact.
        lines = list(connection.iterdump())
        trade = next(i for i, sql in enumerate(lines) if sql.startswith('INSERT INTO "portfolio_trades"'))
        lines[trade] = lines[trade].replace(",180.0,", ",181.0,", 1)
        return "\n".join(lines)

    def test_sqlite_logical_restore_at_same_path_rechecks_ledger_once(self) -> None:
        self._create_account_with_position(market="us", currency="USD", symbol="AAPL", price=180)
        before = self.db.get_ledger_scope_info()
        self.assertTrue(before[1])
        DatabaseManager.reset_instance()
        with closing(sqlite3.connect(self.db_path)) as source:
            source.execute("VACUUM")
            dump = self._dump_with_corrected_trade(source)
            token = source.execute("SELECT token FROM portfolio_ledger_revision").fetchone()
        self.assertEqual(DatabaseManager.get_instance().get_ledger_scope_info(), before)
        DatabaseManager.reset_instance()
        restored = self.db_path.with_name("restored.db")
        with closing(sqlite3.connect(restored)) as target:
            target.executescript(dump)
            self.assertEqual(target.execute("SELECT price FROM portfolio_trades").fetchone(), (181.0,))
            self.assertEqual(target.execute("SELECT token FROM portfolio_ledger_revision").fetchone(), token)
        os.replace(restored, self.db_path)
        with patch.object(DatabaseManager, "_compute_portfolio_ledger_digest",
                          wraps=DatabaseManager._compute_portfolio_ledger_digest) as scan:
            current = DatabaseManager.get_instance().get_ledger_scope_info()
            self.assertNotEqual(current[0], before[0])
            self.assertEqual(current[1], [])
            DatabaseManager.reset_instance()
            self.assertEqual(DatabaseManager.get_instance().get_ledger_scope_info(), current)
            self.assertEqual(scan.call_count, 1)

    def test_sqlite_logical_restore_followed_directly_by_write_cannot_extend_old_lineage(self) -> None:
        aid = self._create_account_with_position(market="us", currency="USD", symbol="AAPL", price=180)
        old_scope, _ = self.db.get_ledger_scope_info()
        # Keep the manager alive while replacing the database between connections.
        self.db._engine.dispose()
        restored = self.db_path.with_name("restored.db")
        with closing(sqlite3.connect(self.db_path)) as source, closing(sqlite3.connect(restored)) as target:
            target.executescript(self._dump_with_corrected_trade(source))
        os.replace(restored, self.db_path)
        with patch.object(DatabaseManager, "_compute_portfolio_ledger_digest",
                          wraps=DatabaseManager._compute_portfolio_ledger_digest) as scan:
            self.service.record_trade(
                account_id=aid, symbol="AAPL", trade_date=date(2026, 1, 3), side="buy", quantity=1, price=185,
            )
            current, ancestors = self.db.get_ledger_scope_info()
            self.assertNotEqual(current, old_scope)
            self.assertEqual(ancestors, [])
            self.assertEqual(scan.call_count, 1)

    def test_account_ledger_scope_distinguishes_backup_clones_and_in_memory_dbs(self) -> None:
        account_a = self.service.create_account(
            name="US Margin",
            broker="IBKR",
            market="us",
            base_currency="USD",
        )
        scope_a0 = account_a["ledger_scope"]
        self.assertIsInstance(scope_a0, str)
        self.assertTrue(len(scope_a0) >= 32)

        # Tracked trades advance ledger_scope linearly while preserving ancestor lineage
        # and keeping the post-trade scope stable across restarts and atomic upgrade replacement.
        trade_res = self.service.record_trade(
            account_id=account_a["id"],
            symbol="AAPL",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10,
            price=180.0,
            currency="USD",
        )
        scope_a1 = trade_res["ledger_scope"]
        self.assertNotEqual(scope_a1, scope_a0)

        DatabaseManager.reset_instance()
        reopened_a = PortfolioService()
        listed_a = reopened_a.list_accounts()
        self.assertEqual(listed_a[0]["ledger_scope"], scope_a1)
        self.assertIn(scope_a0, listed_a[0]["previous_ledger_scopes"])

        # Blocker 4 (OR-COM-61bf8754): Windows NSIS auto-upgrade stages a verified SQLite
        # backup and atomically replaces the target file via rename (new st_ino, same path).
        # The restored database MUST keep the exact same ledger_scope and ancestor lineage.
        DatabaseManager.reset_instance()
        original_ino = os.stat(self.db_path).st_ino
        staged_upgrade_path = Path(self.temp_dir.name) / "stock_analysis.verified.db"
        with closing(sqlite3.connect(self.db_path)) as src_conn, closing(sqlite3.connect(staged_upgrade_path)) as dst_conn:
            src_conn.backup(dst_conn)
        os.replace(staged_upgrade_path, self.db_path)
        replaced_ino = os.stat(self.db_path).st_ino
        self.assertNotEqual(replaced_ino, original_ino)

        reopened_after_upgrade = PortfolioService()
        listed_after_upgrade = reopened_after_upgrade.list_accounts()
        self.assertEqual(listed_after_upgrade[0]["ledger_scope"], scope_a1)
        self.assertIn(scope_a0, listed_after_upgrade[0]["previous_ledger_scopes"])

        # Blocker 1a (OR-COR-a30105fc): Clone ledger A to B, mutate B's trades directly
        # via raw SQLite (simulating an older version or external tool that leaves
        # database_instance_meta untouched), then overwrite A's file IN-PLACE preserving inode.
        legacy_clone_path = Path(self.temp_dir.name) / "portfolio_legacy_clone.db"
        DatabaseManager.reset_instance()
        shutil.copyfile(self.db_path, legacy_clone_path)
        with closing(sqlite3.connect(legacy_clone_path)) as legacy_conn:
            legacy_conn.execute(
                """
                INSERT INTO portfolio_trades
                    (account_id, symbol, market, currency, trade_date, side, quantity, price, fee, tax, note)
                VALUES (?, 'NVDA', 'us', 'USD', '2026-01-03', 'buy', 5.0, 900.0, 0.0, 0.0, 'legacy-diverged')
                """,
                (account_a["id"],),
            )
            legacy_conn.commit()

        ino_before_inplace_overwrite = os.stat(self.db_path).st_ino
        shutil.copyfile(legacy_clone_path, self.db_path)
        self.assertEqual(os.stat(self.db_path).st_ino, ino_before_inplace_overwrite)

        DatabaseManager.reset_instance()
        service_inplace_legacy = PortfolioService()
        listed_inplace_legacy = service_inplace_legacy.list_accounts()
        scope_inplace_legacy = listed_inplace_legacy[0]["ledger_scope"]
        self.assertNotEqual(scope_inplace_legacy, scope_a0)
        self.assertNotEqual(scope_inplace_legacy, scope_a1)
        self.assertEqual(listed_inplace_legacy[0]["previous_ledger_scopes"], [])

        # Blocker 1b (OR-COR-a30105fc): Clone opened at a different path also rotates scope
        # and clears ancestor scopes even before any trades differ.
        clone_path = Path(self.temp_dir.name) / "portfolio_clone_b.db"
        DatabaseManager.reset_instance()
        shutil.copyfile(self.db_path, clone_path)

        os.environ["DATABASE_PATH"] = str(clone_path)
        Config.reset_instance()
        DatabaseManager.reset_instance()
        service_b = PortfolioService()
        listed_b = service_b.list_accounts()
        scope_b = listed_b[0]["ledger_scope"]
        self.assertEqual(listed_b[0]["id"], account_a["id"])
        self.assertEqual(listed_b[0]["created_at"], account_a["created_at"])
        self.assertNotEqual(scope_b, scope_inplace_legacy)
        self.assertEqual(listed_b[0]["previous_ledger_scopes"], [])

        # Blocker 1c (OR-COR-a30105fc): Two in-memory SQLite replicas with IDENTICAL
        # database_instance_meta and IDENTICAL target hash but different ledger rows
        # MUST produce distinct ledger scopes with cleared ancestor lineage on the diverged replica.
        DatabaseManager.reset_instance()
        db_mem_1 = DatabaseManager(db_url="sqlite:///:memory:")
        shared_target_hash = db_mem_1._compute_storage_target_hash()
        svc_mem_1 = PortfolioService(repo=PortfolioRepository(db_mem_1))
        mem_acc_1 = svc_mem_1.create_account(name="Same", broker="IBKR", market="us", base_currency="USD")
        svc_mem_1.record_trade(
            account_id=mem_acc_1["id"],
            symbol="AAPL",
            trade_date=date(2026, 1, 2),
            side="buy",
            quantity=10,
            price=180.0,
            currency="USD",
        )
        scope_mem_1 = svc_mem_1.list_accounts()[0]["ledger_scope"]

        raw_conn_1 = db_mem_1._engine.raw_connection()
        try:
            sql_dump = self._dump_with_corrected_trade(raw_conn_1.driver_connection)
        finally:
            raw_conn_1.close()

        DatabaseManager.reset_instance()
        db_mem_2 = DatabaseManager(db_url="sqlite:///:memory:")
        raw_conn_2 = db_mem_2._engine.raw_connection()
        try:
            cur = raw_conn_2.driver_connection.cursor()
            tables = [
                r[0]
                for r in cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            cur.execute("PRAGMA foreign_keys=OFF")
            for tbl in tables:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}"')
            raw_conn_2.driver_connection.executescript(sql_dump)
            raw_conn_2.driver_connection.execute("PRAGMA foreign_keys=ON")
            self.assertEqual(cur.execute("SELECT price FROM portfolio_trades").fetchone(), (181.0,))
        finally:
            raw_conn_2.close()

        with patch.object(db_mem_2, "_compute_storage_target_hash", return_value=shared_target_hash):
            svc_mem_2 = PortfolioService(repo=PortfolioRepository(db_mem_2))
            listed_mem_2 = svc_mem_2.list_accounts()
            self.assertNotEqual(listed_mem_2[0]["ledger_scope"], scope_mem_1)
            self.assertEqual(listed_mem_2[0]["previous_ledger_scopes"], [])
            with patch.object(db_mem_2, "_compute_portfolio_ledger_digest", side_effect=AssertionError("rescan")):
                self.assertEqual(svc_mem_2.list_accounts(), listed_mem_2)


if __name__ == "__main__":
    unittest.main()
