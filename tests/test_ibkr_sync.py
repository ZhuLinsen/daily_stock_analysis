from __future__ import annotations

import os
import unittest
from datetime import date, time
from unittest.mock import MagicMock, patch

from src.brokers.ibkr import sync
from src.brokers.ibkr.flex import IbkrPortfolioError
from src.services.portfolio_service import PortfolioConflictError, PortfolioOversellError


def _trade(symbol, side, trade_id, trade_date="20260102", exchange="NASDAQ", currency="USD",
           open_close=None, account="U0000000", trade_time="093000", quantity=None):
    if quantity is None:
        qty = "10" if side == "BUY" else "-5"
    else:
        qty = str(quantity)
    # Default mirrors a long-only ledger: buys open, sells close.
    if open_close is None:
        open_close = "O" if side == "BUY" else "C"
    return (
        '<Trade assetCategory="STK" levelOfDetail="EXECUTION" '
        f'symbol="{symbol}" listingExchange="{exchange}" currency="{currency}" '
        f'buySell="{side}" quantity="{qty}" tradePrice="230.5" '
        f'ibCommission="-1" taxes="0" tradeDate="{trade_date}" '
        f'dateTime="{trade_date};{trade_time}" tradeID="{trade_id}" '
        f'accountId="{account}" openCloseIndicator="{open_close}" />'
    )


def _cash(amount, transaction_id, event_date="20260102", currency="USD", account="U0000000"):
    return (
        '<CashTransaction type="Deposits/Withdrawals" '
        f'amount="{amount}" currency="{currency}" dateTime="{event_date}" '
        f'transactionID="{transaction_id}" description="deposit" accountId="{account}" />'
    )


def _statement(*trades: str, cash: tuple[str, ...] = ()) -> bytes:
    return (
        '<FlexQueryResponse queryName="test" type="AF"><FlexStatements count="1">'
        '<FlexStatement accountId="U0000000" fromDate="20260101" toDate="20261117" period="YearToDate">'
        f"<Trades>{''.join(trades)}</Trades><CashTransactions>{''.join(cash)}</CashTransactions>"
        "</FlexStatement></FlexStatements></FlexQueryResponse>"
    ).encode()


class IbkrSyncTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = patch.dict(
            "os.environ",
            {"IBKR_FLEX_TOKEN": "tok", "IBKR_FLEX_STATEMENT_QUERY_ID": "1712897"},
            clear=False,
        )
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()

    def _service(self) -> MagicMock:
        service = MagicMock()
        service.list_accounts.return_value = [{"id": 1, "broker": "IBKR"}]
        service.has_trade_uid_in_session.return_value = False
        service.find_same_day_trade_conflicts_in_session.return_value = []
        service.record_trade_in_session.return_value = {"id": 1}
        service.record_cash_ledger.return_value = {"id": 1}
        return service

    def test_imports_trades_in_chronological_order(self) -> None:
        service = self._service()
        statement = _statement(
            _trade("AAPL", "SELL", "200"),  # deliberately out of order
            _trade("AAPL", "BUY", "100"),
        )
        with patch.object(sync, "PortfolioService", return_value=service), patch.object(
            sync, "download_flex_statement", side_effect=[statement, _statement()]
        ):
            summary = sync.sync_ibkr_portfolio()

        sides = [c.kwargs["side"] for c in service.record_trade_in_session.call_args_list]
        self.assertEqual(sides, ["buy", "sell"])
        self.assertEqual(summary["trades_inserted"], 2)
        self.assertEqual(summary["trades_duplicate"], 0)

    def test_duplicate_trades_and_cash_are_counted_not_errors(self) -> None:
        service = self._service()
        service.record_trade_in_session.side_effect = PortfolioConflictError("dup")

        body = (
            '<FlexQueryResponse queryName="t" type="AF"><FlexStatements count="1">'
            '<FlexStatement accountId="U0000000" fromDate="20260101" toDate="20261117" period="YearToDate">'
            '<Trades>' + _trade("AAPL", "BUY", "100") + "</Trades>"
            '<CashTransactions><CashTransaction type="Deposits/Withdrawals" amount="2000" '
            'currency="EUR" dateTime="20260105" transactionID="111" description="d" '
            'accountId="U0000000" />'
            "</CashTransactions></FlexStatement></FlexStatements></FlexQueryResponse>"
        ).encode()
        service.record_cash_ledger.side_effect = PortfolioConflictError("dup")

        with patch.object(sync, "PortfolioService", return_value=service), patch.object(
            sync, "download_flex_statement", side_effect=[body, _statement()]
        ):
            summary = sync.sync_ibkr_portfolio()

        self.assertEqual(summary["trades_duplicate"], 1)
        self.assertEqual(summary["cash_duplicate"], 1)
        self.assertEqual(summary["trades_inserted"], 0)
        self.assertEqual(summary["cash_inserted"], 0)
        self.assertEqual(summary["errors"], [])

    def test_oversell_is_reported_as_error_and_sync_continues(self) -> None:
        service = self._service()
        service.record_trade_in_session.side_effect = PortfolioOversellError(
            symbol="AAPL", trade_date=date(2026, 1, 2), requested_quantity=5, available_quantity=0
        )
        with patch.object(sync, "PortfolioService", return_value=service), patch.object(
            sync, "download_flex_statement", side_effect=[_statement(_trade("AAPL", "SELL", "100")), _statement()]
        ):
            summary = sync.sync_ibkr_portfolio()

        self.assertTrue(any("oversell" in e for e in summary["errors"]))
        self.assertEqual(summary["trades_inserted"], 0)

    def test_symbol_is_blocked_after_oversell_to_avoid_phantom_long(self) -> None:
        # Short open fails as oversell, then the buy-to-cover must NOT be imported.
        service = self._service()
        service.record_trade_in_session.side_effect = PortfolioOversellError(
            symbol="AAPL", trade_date=date(2026, 1, 2), requested_quantity=10, available_quantity=0
        )
        statement = _statement(
            _trade("AAPL", "SELL", "100", trade_date="20260102"),
            _trade("AAPL", "BUY", "101", trade_date="20260103"),
        )
        with patch.object(sync, "PortfolioService", return_value=service), patch.object(
            sync, "download_flex_statement", side_effect=[statement, _statement()]
        ):
            summary = sync.sync_ibkr_portfolio()

        # Only the first (failing) attempt reached record_trade; the cover was skipped.
        self.assertEqual(service.record_trade_in_session.call_count, 1)
        self.assertEqual(summary["trades_inserted"], 0)
        self.assertEqual(summary["trades_skipped_unbalanced"], 1)

    def test_dry_run_parses_but_does_not_write(self) -> None:
        service = self._service()
        with patch.object(sync, "PortfolioService", return_value=service), patch.object(
            sync, "download_flex_statement", side_effect=[_statement(_trade("AAPL", "BUY", "100")), _statement()]
        ):
            summary = sync.sync_ibkr_portfolio(dry_run=True)

        service.record_trade_in_session.assert_not_called()
        service.record_cash_ledger.assert_not_called()
        self.assertEqual(summary["dry_run"], True)
        self.assertEqual(summary["trades_inserted"], 1)

    def test_requires_credentials(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(IbkrPortfolioError, "IBKR_FLEX_TOKEN"):
                sync._resolve_credentials()

    def test_resolve_account_id(self) -> None:
        service = MagicMock()
        service.list_accounts.return_value = [{"id": 7, "broker": "IBKR"}, {"id": 8, "broker": "Demo"}]
        self.assertEqual(sync._resolve_account_id(service, None), 7)
        # An explicit id must still be an IBKR account.
        self.assertEqual(sync._resolve_account_id(service, 7), 7)
        with self.assertRaisesRegex(IbkrPortfolioError, "不是 broker=IBKR"):
            sync._resolve_account_id(service, 8)

        service.list_accounts.return_value = [{"id": 7, "broker": "A"}, {"id": 8, "broker": "B"}]
        with self.assertRaisesRegex(IbkrPortfolioError, "broker=IBKR"):
            sync._resolve_account_id(service, None)

    def test_dry_run_does_not_construct_the_ledger_service(self) -> None:
        # Constructing PortfolioService initializes the DB and runs migrations,
        # so a preview must never reach it.
        with patch.object(sync, "PortfolioService") as service_cls, patch.object(
            sync, "download_flex_statement", side_effect=[_statement(_trade("AAPL", "BUY", "1")), _statement()]
        ):
            summary = sync.sync_ibkr_portfolio(dry_run=True)

        service_cls.assert_not_called()
        self.assertIsNone(summary["account_id"])
        self.assertEqual(summary["trades_inserted"], 1)

    def test_short_cover_buy_is_skipped_outside_the_sync_window(self) -> None:
        # The short opened before --since, so only the closing BUY is in the
        # window; booking it as a long would be a phantom position.
        service = self._service()
        cover = _trade("AAPL", "BUY", "100", open_close="C")
        with patch.object(sync, "PortfolioService", return_value=service), patch.object(
            sync, "download_flex_statement", side_effect=[_statement(cover), _statement()]
        ):
            summary = sync.sync_ibkr_portfolio()

        service.record_trade_in_session.assert_not_called()
        self.assertEqual(summary["trades_inserted"], 0)
        self.assertEqual(summary["trades_skipped_unbalanced"], 1)

    def test_resolve_account_id_never_uses_a_non_ibkr_account(self) -> None:
        service = MagicMock()
        # A sole active account belonging to another broker must not be reused.
        service.list_accounts.return_value = [{"id": 3, "broker": "Futu"}]
        with self.assertRaisesRegex(IbkrPortfolioError, "broker=IBKR"):
            sync._resolve_account_id(service, None)

    def test_resolve_account_id_rejects_multiple_ibkr_accounts(self) -> None:
        service = MagicMock()
        service.list_accounts.return_value = [
            {"id": 1, "broker": "IBKR"},
            {"id": 2, "broker": "IBKR"},
        ]
        with self.assertRaisesRegex(IbkrPortfolioError, "多个 IBKR"):
            sync._resolve_account_id(service, None)

    def test_chunk_windows_respects_365_day_limit(self) -> None:
        windows = sync._chunk_windows(date(2024, 1, 1), date(2026, 11, 18))
        self.assertEqual(len(windows), 3)
        self.assertEqual(windows[0][0], "20240101")
        self.assertEqual(windows[-1][1], "20261118")


if __name__ == "__main__":
    unittest.main()


class IbkrSyncShortSymmetryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = patch.dict(
            "os.environ",
            {"IBKR_FLEX_TOKEN": "tok", "IBKR_FLEX_STATEMENT_QUERY_ID": "1712897"},
            clear=False,
        )
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()

    def _service(self):
        service = MagicMock()
        service.list_accounts.return_value = [{"id": 1, "broker": "IBKR"}]
        service.has_trade_uid_in_session.return_value = False
        service.find_same_day_trade_conflicts_in_session.return_value = []
        service.record_trade_in_session.return_value = {"id": 1}
        service.record_cash_ledger.return_value = {"id": 1}
        return service

    def test_short_open_sell_is_skipped_not_booked_as_a_sale(self) -> None:
        service = self._service()
        short_open = _trade("AAPL", "SELL", "100", open_close="O")
        with patch.object(sync, "PortfolioService", return_value=service), patch.object(
            sync, "download_flex_statement", side_effect=[_statement(short_open), _statement()]
        ):
            summary = sync.sync_ibkr_portfolio()

        service.record_trade_in_session.assert_not_called()
        self.assertEqual(summary["trades_skipped_unbalanced"], 1)

    def test_long_sale_marked_close_is_still_imported(self) -> None:
        service = self._service()
        long_sale = _trade("AAPL", "SELL", "100", open_close="C")
        with patch.object(sync, "PortfolioService", return_value=service), patch.object(
            sync, "download_flex_statement", side_effect=[_statement(long_sale), _statement()]
        ):
            summary = sync.sync_ibkr_portfolio()

        self.assertEqual(service.record_trade_in_session.call_count, 1)
        self.assertEqual(summary["trades_inserted"], 1)


class IbkrSyncShortOpenThenLongTest(unittest.TestCase):
    """A skipped short cover must not block a later genuine long open."""

    def setUp(self) -> None:
        self.env = patch.dict(
            "os.environ",
            {"IBKR_FLEX_TOKEN": "tok", "IBKR_FLEX_STATEMENT_QUERY_ID": "1712897"},
            clear=False,
        )
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()

    def test_cover_then_open_long_imports_the_long(self) -> None:
        service = MagicMock()
        service.list_accounts.return_value = [{"id": 1, "broker": "IBKR"}]
        service.has_trade_uid_in_session.return_value = False
        service.find_same_day_trade_conflicts_in_session.return_value = []
        service.record_trade_in_session.return_value = {"id": 1}
        service.record_cash_ledger.return_value = {"id": 1}
        statement = _statement(
            _trade("AAPL", "BUY", "100", trade_date="20260102", open_close="C"),
            _trade("AAPL", "BUY", "101", trade_date="20260103", open_close="O"),
        )
        with patch.object(sync, "PortfolioService", return_value=service), patch.object(
            sync, "download_flex_statement", side_effect=[statement, _statement()]
        ):
            summary = sync.sync_ibkr_portfolio()

        self.assertEqual(service.record_trade_in_session.call_count, 1)
        self.assertEqual(summary["trades_inserted"], 1)
        self.assertEqual(summary["trades_skipped_unbalanced"], 1)


class IbkrSameDayOrderingTest(unittest.TestCase):
    """Same-day executions commit in time order, not trade-id order (PR #2565 review)."""

    def setUp(self) -> None:
        self.env = patch.dict(
            "os.environ",
            {"IBKR_FLEX_TOKEN": "tok", "IBKR_FLEX_STATEMENT_QUERY_ID": "1712897"},
            clear=False,
        )
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()

    def _service(self):
        service = MagicMock()
        service.list_accounts.return_value = [{"id": 1, "broker": "IBKR"}]
        service.has_trade_uid_in_session.return_value = False
        service.find_same_day_trade_conflicts_in_session.return_value = []
        service.record_trade_in_session.return_value = {"id": 1}
        service.record_cash_ledger.return_value = {"id": 1}
        return service

    def _sync(self, service, *trades):
        with patch.object(sync, "PortfolioService", return_value=service), patch.object(
            sync, "download_flex_statement", side_effect=[_statement(*trades), _statement()]
        ):
            return sync.sync_ibkr_portfolio()

    def test_intraday_buy_then_sell_with_reversed_trade_ids(self) -> None:
        # The reported blocker: a 09:30 buy and a 15:30 sell whose trade ids run
        # backwards. Sorting by id would commit the sell first, report an
        # oversell and skip the real buy.
        service = self._service()
        summary = self._sync(
            service,
            _trade("AAPL", "BUY", "900", trade_time="093000"),
            _trade("AAPL", "SELL", "100", trade_time="153000"),
        )

        sides = [c.kwargs["side"] for c in service.record_trade_in_session.call_args_list]
        self.assertEqual(sides, ["buy", "sell"])
        self.assertEqual(summary["errors"], [])
        self.assertEqual(summary["trades_skipped_unbalanced"], 0)
        self.assertEqual(summary["trades_inserted"], 2)

    def test_non_numeric_trade_ids_still_order_by_time(self) -> None:
        service = self._service()
        self._sync(
            service,
            _trade("MSFT", "SELL", "exec-b", trade_time="100000"),
            _trade("MSFT", "BUY", "exec-a", trade_time="093000"),
        )

        self.assertEqual(
            [c.kwargs["side"] for c in service.record_trade_in_session.call_args_list], ["buy", "sell"]
        )

    def test_trade_id_breaks_ties_at_the_same_second(self) -> None:
        service = self._service()
        self._sync(
            service,
            _trade("AAPL", "SELL", "200", trade_time="093000"),
            _trade("AAPL", "BUY", "100", trade_time="093000"),
        )

        self.assertEqual(
            [c.kwargs["side"] for c in service.record_trade_in_session.call_args_list], ["buy", "sell"]
        )

    def test_sort_key_uses_date_then_time_then_id(self) -> None:
        from src.brokers.ibkr.statement import TradeRecord

        def record(day, clock, uid):
            return TradeRecord(
                symbol="AAPL", market="us", currency="USD", trade_date=day, trade_time=clock,
                side="buy", quantity=1.0, price=1.0, fee=0.0, tax=0.0, trade_uid=uid,
            )

        early = record(date(2026, 1, 2), time(9, 30), "900")
        late = record(date(2026, 1, 2), time(15, 30), "100")
        next_day = record(date(2026, 1, 3), time(9, 0), "1")

        self.assertEqual(
            sorted([late, next_day, early], key=sync._trade_sort_key),
            [early, late, next_day],
        )


class IbkrSameDayLedgerConflictTest(unittest.TestCase):
    """Guard against mixing a new import with same-day rows already in the ledger.

    These run against a real SQLite ledger, because the ordering the guard
    protects is decided by stored ids on replay, not by the import batch.
    """

    def setUp(self) -> None:
        self.env = patch.dict(
            "os.environ",
            {"IBKR_FLEX_TOKEN": "tok", "IBKR_FLEX_STATEMENT_QUERY_ID": "1712897"},
            clear=False,
        )
        self.env.start()

        import tempfile
        from pathlib import Path

        from src.config import Config
        from src.storage import DatabaseManager

        self.temp_dir = tempfile.TemporaryDirectory()
        env_path = Path(self.temp_dir.name) / ".env"
        db_path = Path(self.temp_dir.name) / "ibkr_guard.db"
        env_path.write_text(
            "\n".join(
                [
                    "STOCK_LIST=AAPL",
                    "GEMINI_API_KEY=test",
                    "ADMIN_AUTH_ENABLED=false",
                    f"DATABASE_PATH={db_path}",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        os.environ["ENV_FILE"] = str(env_path)
        os.environ["DATABASE_PATH"] = str(db_path)
        Config.reset_instance()
        DatabaseManager.reset_instance()
        self.db = DatabaseManager.get_instance()

    def tearDown(self) -> None:
        from src.config import Config
        from src.storage import DatabaseManager

        self.env.stop()
        os.environ.pop("ENV_FILE", None)
        os.environ.pop("DATABASE_PATH", None)
        Config.reset_instance()
        DatabaseManager.reset_instance()
        self.temp_dir.cleanup()

    def _ledger(self):
        from src.services.portfolio_service import PortfolioService

        service = PortfolioService()
        account = service.create_account(name="IBKR", broker="IBKR", market="us", base_currency="USD")
        return service, account["id"]

    def _sync(self, *trades, cash: tuple[str, ...] = ()):
        with patch.object(
            sync, "download_flex_statement", side_effect=[_statement(*trades, cash=cash), _statement()]
        ):
            return sync.sync_ibkr_portfolio()

    def test_existing_same_day_row_refuses_the_import(self) -> None:
        from src.brokers.ibkr.flex import IbkrPortfolioError

        service, account_id = self._ledger()
        # A row already in the ledger for that symbol and date, written earlier
        # and therefore with a lower id than anything this import would add.
        service.record_trade(
            account_id=account_id, symbol="AAPL", trade_date=date(2026, 1, 2),
            side="buy", quantity=10, price=200.0, trade_uid="manual-1",
        )

        with self.assertRaises(IbkrPortfolioError) as ctx:
            self._sync(_trade("AAPL", "BUY", "900", trade_time="093000"))

        self.assertIn("AAPL@2026-01-02", str(ctx.exception))
        self.assertEqual(len(service.repo.list_trades(account_id, date(2026, 1, 2))), 1)

    def test_other_date_or_symbol_does_not_refuse(self) -> None:
        service, account_id = self._ledger()
        service.record_trade(
            account_id=account_id, symbol="AAPL", trade_date=date(2025, 12, 31),
            side="buy", quantity=10, price=200.0, trade_uid="older",
        )
        service.record_trade(
            account_id=account_id, symbol="MSFT", trade_date=date(2026, 1, 2),
            side="buy", quantity=5, price=300.0, trade_uid="other-symbol",
        )

        summary = self._sync(_trade("AAPL", "BUY", "900", trade_time="093000"))

        self.assertEqual(summary["trades_inserted"], 1)
        self.assertEqual(summary["errors"], [])

    def test_skipped_shorts_do_not_trigger_same_day_conflict(self) -> None:
        service, account_id = self._ledger()
        service.record_trade(
            account_id=account_id, symbol="AAPL", trade_date=date(2026, 1, 2),
            side="buy", quantity=10, price=200, trade_uid="manual",
        )

        summary = self._sync(
            _trade("AAPL", "SELL", "100", open_close="O"),
            _trade("AAPL", "BUY", "200", open_close="C"),
            _trade("MSFT", "BUY", "300"),
        )

        self.assertEqual(summary["trades_skipped_unbalanced"], 2)
        self.assertEqual(summary["errors"], [])
        rows = service.repo.list_trades(account_id, date(2026, 1, 2))
        self.assertEqual([row.trade_uid for row in rows], ["manual", "300"])

    def test_same_day_conflict_uses_ledger_identity_for_hk_aliases(self) -> None:
        service, account_id = self._ledger()
        service.record_trade(
            account_id=account_id, symbol="700.HK", market="hk", currency="HKD",
            trade_date=date(2026, 1, 2), side="buy", quantity=10, price=200, trade_uid="manual",
        )

        with self.assertRaisesRegex(IbkrPortfolioError, "HK00700@2026-01-02"):
            self._sync(_trade("700", "BUY", "100", exchange="SEHK", currency="HKD"))

        rows = service.repo.list_trades(account_id, date(2026, 1, 2))
        self.assertEqual([row.trade_uid for row in rows], ["manual"])

    def test_same_day_conflict_allows_distinct_currency_or_market_positions(self) -> None:
        service, account_id = self._ledger()
        service.record_trade(
            account_id=account_id, symbol="700.HK", market="hk", currency="USD",
            trade_date=date(2026, 1, 2), side="buy", quantity=10, price=200, trade_uid="manual-usd",
        )

        summary = self._sync(
            _trade("700", "BUY", "100", exchange="SEHK", currency="HKD"),
            _trade("MSFT", "BUY", "200", exchange="NASDAQ", currency="USD"),
            cash=(_cash("5000", "cash-1", event_date="20260102", currency="USD"),),
        )

        self.assertEqual(summary["trades_inserted"], 2)
        self.assertEqual(summary["cash_inserted"], 1)
        self.assertEqual(summary["errors"], [])
        rows = service.repo.list_trades(account_id, date(2026, 1, 2))
        self.assertEqual([row.trade_uid for row in rows], ["manual-usd", "100", "200"])

    def test_backfill_rollback_is_isolated_by_position_currency_and_market(self) -> None:
        service, account_id = self._ledger()
        self._add_open_and_later_close(service, account_id)

        summary = self._sync(
            _trade("AAPL", "SELL", "usd-backfill", trade_date="20260105", exchange="NASDAQ", currency="USD"),
            _trade("AAPL", "BUY", "eur-buy", trade_date="20260106", exchange="NASDAQ", currency="EUR"),
            _trade("MSFT", "BUY", "msft-buy", trade_date="20260106", exchange="NASDAQ", currency="USD"),
            cash=(_cash("1500", "cash-2", event_date="20260106", currency="USD"),),
        )

        self.assertEqual(summary["trades_inserted"], 2)
        self.assertEqual(summary["trades_skipped_unbalanced"], 1)
        self.assertEqual(summary["cash_inserted"], 1)
        self.assertEqual(summary["errors_count"], 1)
        self.assertIn("AAPL on 2026-01-10", summary["errors"][0])
        rows = service.repo.list_trades(account_id, date(2026, 1, 10))
        self.assertEqual([row.trade_uid for row in rows], ["opening", "eur-buy", "msft-buy", "closing"])

    def test_legacy_unnormalizable_symbol_does_not_block_same_day_check_or_backfill(self) -> None:
        service, account_id = self._ledger()
        service.record_trade(
            account_id=account_id, symbol="AAPL", market="us", currency="USD",
            trade_date=date(2026, 1, 2), side="buy", quantity=10, price=200, trade_uid="opening",
        )
        # Legacy dirty rows stored via buy path in both matching (us/USD) and distinct (au/AUD) scopes.
        service.record_trade(
            account_id=account_id, symbol="INVALID.AX", market="us", currency="USD",
            trade_date=date(2026, 1, 10), side="buy", quantity=5, price=10, trade_uid="legacy-us",
        )
        service.record_trade(
            account_id=account_id, symbol="INVALID.AX", market="au", currency="AUD",
            trade_date=date(2026, 1, 10), side="buy", quantity=5, price=10, trade_uid="legacy-au",
        )

        summary = self._sync(
            _trade("AAPL", "SELL", "aapl-sell", trade_date="20260105", exchange="NASDAQ", currency="USD"),
            _trade("MSFT", "BUY", "msft-buy", trade_date="20260110", exchange="NASDAQ", currency="USD"),
            cash=(_cash("1000", "cash-3", event_date="20260110", currency="USD"),),
        )

        self.assertEqual(summary["trades_inserted"], 2)
        self.assertEqual(summary["cash_inserted"], 1)
        self.assertEqual(summary["errors"], [])
        rows = service.repo.list_trades(account_id, date(2026, 1, 10))
        self.assertEqual(
            {row.trade_uid for row in rows},
            {"opening", "legacy-us", "legacy-au", "aapl-sell", "msft-buy"},
        )

    def test_backfill_rolls_back_when_fifo_eps_pruning_and_split_cause_later_oversell(self) -> None:
        service, account_id = self._ledger()
        service.record_trade(
            account_id=account_id, symbol="AAPL", market="us", currency="USD",
            trade_date=date(2026, 1, 2), side="buy", quantity=2.0, price=100, trade_uid="lot-1",
        )
        service.record_trade(
            account_id=account_id, symbol="AAPL", market="us", currency="USD",
            trade_date=date(2026, 1, 3), side="buy", quantity=10.0, price=100, trade_uid="lot-2",
        )
        service.record_corporate_action(
            account_id=account_id, symbol="AAPL", market="us", currency="USD",
            effective_date=date(2026, 1, 8), action_type="split_adjustment", split_ratio=10.0,
        )
        service.record_trade(
            account_id=account_id, symbol="AAPL", market="us", currency="USD",
            trade_date=date(2026, 1, 10), side="sell", quantity=100.00000008, price=15, trade_uid="later-sell",
        )

        summary = self._sync(
            _trade(
                "AAPL", "SELL", "fifo-eps-backfill",
                trade_date="20260105", exchange="NASDAQ", currency="USD", quantity="-1.99999999",
            ),
            _trade("MSFT", "BUY", "msft-ok", trade_date="20260106", exchange="NASDAQ", currency="USD"),
            cash=(_cash("2000", "cash-4", event_date="20260106", currency="USD"),),
        )

        self.assertEqual(summary["trades_inserted"], 1)
        self.assertEqual(summary["trades_skipped_unbalanced"], 1)
        self.assertEqual(summary["cash_inserted"], 1)
        self.assertEqual(summary["errors_count"], 1)
        self.assertIn("AAPL on 2026-01-10", summary["errors"][0])
        rows = service.repo.list_trades(account_id, date(2026, 1, 10))
        self.assertEqual([row.trade_uid for row in rows], ["lot-1", "lot-2", "msft-ok", "later-sell"])
        snapshot = service.get_portfolio_snapshot(
            account_id=account_id, as_of=date(2026, 1, 10), cost_method="fifo", read_only=True,
        )
        self.assertEqual(len(snapshot["accounts"]), 1)

    def test_backfill_rolls_back_symbol_when_it_breaks_an_existing_future_sale(self) -> None:
        service, account_id = self._ledger()
        self._add_open_and_later_close(service, account_id)

        summary = self._sync(
            _trade("AAPL", "BUY", "100", trade_date="20260103").replace('quantity="10"', 'quantity="1"'),
            _trade("AAPL", "SELL", "200", trade_date="20260105"),
            _trade("MSFT", "BUY", "300", trade_date="20260106"),
        )

        self.assertEqual(summary["trades_inserted"], 1)
        self.assertEqual(summary["trades_skipped_unbalanced"], 2)
        self.assertIn("AAPL on 2026-01-10", summary["errors"][0])
        rows = service.repo.list_trades(account_id, date(2026, 1, 10))
        self.assertEqual([row.trade_uid for row in rows], ["opening", "300", "closing"])

    def test_backfill_keeps_legacy_split_remainder_for_valid_later_close(self) -> None:
        service, account_id = self._ledger()
        key = dict(account_id=account_id, symbol="AAPL", market="us", currency="USD")
        for day in (2, 6):
            service.record_trade(
                **key, trade_date=date(2026, 1, day), side="buy", quantity=1, price=100, trade_uid=f"buy-{day}",
            )
        service.record_corporate_action(
            **key, effective_date=date(2026, 1, 8), action_type="split_adjustment", split_ratio=2,
        )
        service.record_trade(
            **key, trade_date=date(2026, 1, 10), side="sell", quantity=2.00000002, price=50, trade_uid="close",
        )
        summary = self._sync(_trade("AAPL", "SELL", "partial", trade_date="20260105", quantity="-0.99999999"))
        self.assertEqual(summary["errors"], [])
        self.assertEqual(summary["trades_inserted"], 1)
        self.assertEqual(summary["trades_skipped_unbalanced"], 0)
        for method in ("fifo", "avg"):
            snapshot = service.get_portfolio_snapshot(
                account_id=account_id, as_of=date(2026, 1, 10), cost_method=method, read_only=True,
            )
            self.assertEqual(snapshot["accounts"][0]["positions"], [])

    def test_backfill_accepts_later_imported_buy_that_keeps_existing_sale_valid(self) -> None:
        service, account_id = self._ledger()
        self._add_open_and_later_close(service, account_id)

        summary = self._sync(
            _trade("AAPL", "SELL", "100", trade_date="20260105"),
            _trade("AAPL", "BUY", "200", trade_date="20260106"),
        )

        self.assertEqual(summary["trades_inserted"], 2)
        self.assertEqual(summary["errors"], [])
        rows = service.repo.list_trades(account_id, date(2026, 1, 10))
        self.assertEqual([row.trade_uid for row in rows], ["opening", "100", "200", "closing"])

    def test_cli_returns_nonzero_for_an_import_error_and_prints_summary(self) -> None:
        import io
        import json
        from contextlib import redirect_stdout

        service, account_id = self._ledger()
        output = io.StringIO()
        sell = _statement(_trade("AAPL", "SELL", "100"))
        with patch.object(sync, "download_flex_statement", side_effect=[sell, _statement()]):
            with redirect_stdout(output):
                exit_code = sync.main(["--account-id", str(account_id)])

        self.assertEqual(exit_code, 1)
        summary = json.loads(output.getvalue())
        self.assertEqual(summary["trades_inserted"], 0)
        self.assertEqual(summary["errors_count"], 1)
        self.assertIn("oversell", summary["errors"][0])
        self.assertEqual(service.repo.list_trades(account_id, date(2026, 1, 2)), [])

    @staticmethod
    def _add_open_and_later_close(service, account_id) -> None:
        for day, side, trade_uid in [(2, "buy", "opening"), (10, "sell", "closing")]:
            service.record_trade(
                account_id=account_id, symbol="AAPL", trade_date=date(2026, 1, day),
                side=side, quantity=10, price=200, trade_uid=trade_uid,
            )

    def test_rerun_of_the_same_trades_is_still_idempotent(self) -> None:
        # Everything this sync would write already exists, so there is nothing to
        # order: the guard must not turn a no-op re-run into a failure.
        service, account_id = self._ledger()
        service.record_trade(
            account_id=account_id, symbol="AAPL", trade_date=date(2026, 1, 2),
            side="buy", quantity=10, price=230.5, trade_uid="100",
        )

        summary = self._sync(_trade("AAPL", "BUY", "100", trade_time="093000"))

        self.assertEqual(summary["trades_inserted"], 0)
        self.assertEqual(summary["trades_duplicate"], 1)
        self.assertEqual(summary["errors"], [])

    def test_dry_run_never_touches_the_ledger_or_the_guard(self) -> None:
        statement = _statement(_trade("AAPL", "BUY", "900", trade_time="093000"))
        with patch.object(sync, "PortfolioService") as service_cls, patch.object(
            sync, "download_flex_statement", side_effect=[statement, _statement()]
        ):
            summary = sync.sync_ibkr_portfolio(dry_run=True)

        service_cls.assert_not_called()
        self.assertEqual(summary["trades_inserted"], 1)


class IbkrAtomicBatchLockTest(unittest.TestCase):
    """The same-day check and the whole batch share one write transaction.

    This is what makes the guard immune to a concurrent writer: while the batch
    transaction is open, an independent write cannot commit, so nothing can be
    inserted between the check and the inserts.
    """

    def setUp(self) -> None:
        self.env = patch.dict(
            "os.environ",
            {"IBKR_FLEX_TOKEN": "tok", "IBKR_FLEX_STATEMENT_QUERY_ID": "1712897"},
            clear=False,
        )
        self.env.start()

        import tempfile
        from pathlib import Path

        from src.config import Config
        from src.storage import DatabaseManager

        self.temp_dir = tempfile.TemporaryDirectory()
        env_path = Path(self.temp_dir.name) / ".env"
        db_path = Path(self.temp_dir.name) / "ibkr_lock.db"
        env_path.write_text(
            "\n".join(
                [
                    "STOCK_LIST=AAPL",
                    "GEMINI_API_KEY=test",
                    "ADMIN_AUTH_ENABLED=false",
                    "SQLITE_BUSY_TIMEOUT_MS=200",
                    f"DATABASE_PATH={db_path}",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        os.environ["ENV_FILE"] = str(env_path)
        os.environ["DATABASE_PATH"] = str(db_path)
        Config.reset_instance()
        DatabaseManager.reset_instance()

    def tearDown(self) -> None:
        from src.config import Config
        from src.storage import DatabaseManager

        self.env.stop()
        os.environ.pop("ENV_FILE", None)
        os.environ.pop("DATABASE_PATH", None)
        Config.reset_instance()
        DatabaseManager.reset_instance()
        self.temp_dir.cleanup()

    def test_open_batch_transaction_blocks_a_concurrent_writer(self) -> None:
        from src.repositories.portfolio_repo import PortfolioBusyError
        from src.services.portfolio_service import PortfolioService

        service = PortfolioService()
        account = service.create_account(name="IBKR", broker="IBKR", market="us", base_currency="USD")
        account_id = account["id"]

        with service.portfolio_write_session():
            # The batch transaction holds the SQLite write lock, so an independent
            # writer (the Portfolio API path uses record_trade on its own session)
            # cannot commit until the batch finishes.
            with self.assertRaises(PortfolioBusyError):
                service.record_trade(
                    account_id=account_id, symbol="MSFT", trade_date=date(2026, 1, 3),
                    side="buy", quantity=5, price=100.0, trade_uid="api-row",
                )

        # Once the batch transaction closes, the same write goes through.
        service.record_trade(
            account_id=account_id, symbol="MSFT", trade_date=date(2026, 1, 3),
            side="buy", quantity=5, price=100.0, trade_uid="api-row",
        )
        rows = service.repo.list_trades(account_id, date(2026, 1, 3))
        self.assertEqual(len(rows), 1)

    def test_concurrent_writer_cannot_interleave_between_check_and_batch(self) -> None:
        import threading

        from src.brokers.ibkr import sync as sync_mod
        from src.repositories.portfolio_repo import PortfolioBusyError
        from src.services.portfolio_service import PortfolioService

        service = PortfolioService()
        account = service.create_account(name="IBKR", broker="IBKR", market="us", base_currency="USD")
        account_id = account["id"]

        # Pause the batch between its same-day check and its writes, then let a
        # second thread try to insert a manual same-day AAPL row through the API
        # path. Because the batch holds the write lock, that row cannot commit.
        ready = threading.Event()
        attempted = threading.Event()
        outcome: dict[str, bool] = {}
        real_check = service.find_same_day_trade_conflicts_in_session

        def hook(*, session, account_id, wanted):
            result = real_check(session=session, account_id=account_id, wanted=wanted)
            ready.set()
            attempted.wait(timeout=5)
            return result

        def concurrent_writer() -> None:
            ready.wait(timeout=5)
            try:
                service.record_trade(
                    account_id=account_id, symbol="AAPL", trade_date=date(2026, 1, 2),
                    side="buy", quantity=1, price=1.0, trade_uid="api-row",
                )
                outcome["committed"] = True
            except PortfolioBusyError:
                outcome["busy"] = True
            finally:
                attempted.set()

        statement = _statement(_trade("AAPL", "BUY", "900", trade_time="093000"))
        writer = threading.Thread(target=concurrent_writer)
        with patch.object(sync_mod, "PortfolioService", return_value=service), patch.object(
            sync_mod, "download_flex_statement", side_effect=[statement, _statement()]
        ), patch.object(service, "find_same_day_trade_conflicts_in_session", side_effect=hook):
            writer.start()
            summary = sync_mod.sync_ibkr_portfolio()
            writer.join(timeout=10)

        self.assertFalse(writer.is_alive(), "concurrent writer did not finish")
        self.assertTrue(outcome.get("busy"), "concurrent write was not blocked")
        self.assertIsNone(outcome.get("committed"), "concurrent write must not commit")
        self.assertEqual(summary["trades_inserted"], 1)
        rows = service.repo.list_trades(account_id, date(2026, 1, 2))
        self.assertEqual([row.trade_uid for row in rows], ["900"])
