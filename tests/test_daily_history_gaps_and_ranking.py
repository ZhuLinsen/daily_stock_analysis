# -*- coding: utf-8 -*-
"""Focused offline regressions for yfinance gap preservation, SQLite gap snapshots,
quant source valid-date ranking, and history_loader in-flight window sharing."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextvars
from datetime import date, timedelta
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
from sqlalchemy import event

from data_provider.base import BaseFetcher, DataFetchError, DataFetcherManager
from data_provider.yfinance_fetcher import YfinanceFetcher
from src.agent.tools.analysis_tools import _handle_calculate_ma, _handle_calculate_quant_factors
from src.config import Config
from src.services.history_loader import (
    _inflight_fetches,
    _inflight_lock,
    load_history_df,
    reset_frozen_target_date,
    set_frozen_target_date,
)
from src.storage import DatabaseManager


def _make_daily_df(dates: list[date], closes: list[float], *, code: str = "AAPL") -> pd.DataFrame:
    rows = []
    for day, close in zip(dates, closes):
        rows.append(
            {
                "code": code,
                "date": day.isoformat(),
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "volume": 1_000_000.0,
                "amount": close * 1_000_000.0,
                "pct_chg": 0.0,
            }
        )
    return pd.DataFrame(rows)


class _StubFetcher(BaseFetcher):
    """Minimal offline BaseFetcher double for DataFetcherManager routing tests."""

    def __init__(self, name: str, priority: int, on_fetch):
        self.name = name
        self.priority = priority
        self._on_fetch = on_fetch

    def _fetch_raw_data(self, stock_code: str, start_date: str, end_date: str) -> pd.DataFrame:
        raise NotImplementedError

    def _normalize_data(self, df: pd.DataFrame, stock_code: str) -> pd.DataFrame:
        return df

    def get_daily_data(
        self,
        stock_code: str,
        start_date=None,
        end_date=None,
        days: int = 30,
    ) -> pd.DataFrame:
        return self._on_fetch(stock_code, start_date, end_date, days)


class DailyHistoryGapsAndRankingTestCase(unittest.TestCase):
    def setUp(self):
        DataFetcherManager.reset_daily_source_health()

    def tearDown(self):
        DataFetcherManager.reset_daily_source_health()
        DatabaseManager.reset_instance()
        Config.reset_instance()

    @staticmethod
    def _build_251_price_fixture(target: date):
        """251 dates ending on target.

        Last 250 closes are 2.0..251.0 (mean == 126.50).
        Index 0 has close 220.0; recent gap at index 249 (target - 1 day) has
        close 250.0. If the gap is silently dropped, averaging the remaining
        250 closes yields (31625 - 250 + 220) / 250 == 126.38.
        """
        dates = [target - timedelta(days=250 - idx) for idx in range(251)]
        closes = [220.0] + [float(i) for i in range(2, 252)]
        gap_index = 249
        return dates, closes, gap_index

    @staticmethod
    def _make_temp_db():
        temp_dir = tempfile.TemporaryDirectory()
        db_path = os.path.join(temp_dir.name, "test_daily_gaps.db")
        DatabaseManager.reset_instance()
        db = DatabaseManager(db_url=f"sqlite:///{db_path}")
        return temp_dir, db

    # ------------------------------------------------------------------
    # Blocker 1A: yfinance all-NA OHLCV rows preserved as price gaps
    # ------------------------------------------------------------------
    def test_yfinance_preserves_all_na_ohlcv_row_as_gap_and_ma250_is_null_until_filled(self):
        target = date(2025, 12, 31)
        dates, closes, gap_index = self._build_251_price_fixture(target)
        gap_date = dates[gap_index]

        columns = pd.MultiIndex.from_tuples(
            [
                ("Open", "AAPL"),
                ("High", "AAPL"),
                ("Low", "AAPL"),
                ("Close", "AAPL"),
                ("Volume", "AAPL"),
            ]
        )
        rows = []
        for idx, close in enumerate(closes):
            if idx == gap_index:
                rows.append((np.nan, np.nan, np.nan, np.nan, np.nan))
            else:
                rows.append((close, close, close, close, 1_000_000.0))
        raw_yf_df = pd.DataFrame(rows, index=pd.DatetimeIndex(dates, name="Date"), columns=columns)

        seen_keepna = []

        def fake_download(*args, keepna=False, **kwargs):
            seen_keepna.append(keepna)
            return raw_yf_df.copy() if keepna else raw_yf_df.dropna(how="all").copy()

        fake_yf_module = types.ModuleType("yfinance")
        fake_yf_module.download = fake_download

        temp_dir, db = self._make_temp_db()
        token = set_frozen_target_date(target)
        try:
            fetcher = YfinanceFetcher()
            with patch.dict(sys.modules, {"yfinance": fake_yf_module}):
                fetched_df = fetcher.get_daily_data("AAPL", end_date=target.isoformat(), days=250)

            self.assertEqual(seen_keepna, [True])
            self.assertEqual(len(fetched_df), 250)
            self.assertEqual(fetched_df.attrs.get("missing_close_dates"), frozenset({gap_date}))

            db.save_daily_data(fetched_df, "AAPL", "YfinanceFetcher")
            self.assertEqual(
                db.get_daily_close_gaps("AAPL", dates[0], target),
                frozenset({gap_date}),
            )

            failing_fm = MagicMock()
            failing_fm.get_daily_data.side_effect = DataFetchError("offline")
            with (
                patch("src.storage.get_db", return_value=db),
                patch("src.services.history_loader._get_fetcher_manager", return_value=failing_fm),
            ):
                before_fill = _handle_calculate_ma("AAPL", periods="250")
            self.assertIsNone(before_fill["ma"]["ma250"])

            # Also verify live yfinance path (empty DB) keeps MA250 unavailable across the gap.
            empty_db = MagicMock()
            empty_db.get_data_range.return_value = []
            live_manager = DataFetcherManager([fetcher])
            with (
                patch.dict(sys.modules, {"yfinance": fake_yf_module}),
                patch("src.storage.get_db", return_value=empty_db),
                patch("src.services.history_loader._get_fetcher_manager", return_value=live_manager),
            ):
                live_result = _handle_calculate_ma("AAPL", periods="250")
            self.assertIsNone(live_result["ma"]["ma250"])

            # Fill the missing gap bar in DB; MA250 must resolve to 126.50, never 126.38.
            fill_df = _make_daily_df([gap_date], [closes[gap_index]], code="AAPL")
            db.save_daily_data(fill_df, "AAPL", "YfinanceFetcher")
            self.assertEqual(db.get_daily_close_gaps("AAPL", dates[0], target), frozenset())

            with (
                patch("src.storage.get_db", return_value=db),
                patch("src.services.history_loader._get_fetcher_manager", return_value=failing_fm),
            ):
                after_fill = _handle_calculate_ma("AAPL", periods="250")
            self.assertIsNotNone(after_fill["ma"]["ma250"])
            self.assertEqual(after_fill["ma"]["ma250"]["value"], 126.50)
        finally:
            reset_frozen_target_date(token)
            DatabaseManager.reset_instance()
            temp_dir.cleanup()

    def test_yfinance_all_na_only_response_still_raises_data_fetch_error(self):
        target = date(2025, 12, 31)
        columns = pd.MultiIndex.from_tuples(
            [("Open", "AAPL"), ("High", "AAPL"), ("Low", "AAPL"), ("Close", "AAPL"), ("Volume", "AAPL")]
        )
        all_na_df = pd.DataFrame(
            [(np.nan, np.nan, np.nan, np.nan, np.nan)],
            index=pd.DatetimeIndex([target], name="Date"),
            columns=columns,
        )
        fake_yf_module = types.ModuleType("yfinance")
        fake_yf_module.download = lambda *args, keepna=False, **kwargs: (
            all_na_df.copy() if keepna else all_na_df.dropna(how="all").copy()
        )

        fetcher = YfinanceFetcher()
        with patch.dict(sys.modules, {"yfinance": fake_yf_module}):
            with self.assertRaises(DataFetchError):
                fetcher.get_daily_data("AAPL", end_date=target.isoformat(), days=5)

    # ------------------------------------------------------------------
    # Blocker 1B: single SQLite snapshot across bars + gap markers
    # ------------------------------------------------------------------
    def test_sqlite_snapshot_prevents_torn_ma250_read_when_concurrent_writer_fills_gap(self):
        target = date(2025, 12, 31)
        dates, closes, gap_index = self._build_251_price_fixture(target)
        gap_date = dates[gap_index]

        gapped_dates = [d for idx, d in enumerate(dates) if idx != gap_index]
        gapped_closes = [c for idx, c in enumerate(closes) if idx != gap_index]
        gapped_df = _make_daily_df(gapped_dates, gapped_closes, code="AAPL")
        gapped_df.attrs["missing_close_dates"] = frozenset({gap_date})
        fill_df = _make_daily_df([gap_date], [closes[gap_index]], code="AAPL")

        temp_dir, db = self._make_temp_db()
        token = set_frozen_target_date(target)
        reader_thread = threading.current_thread()
        writer_ran = threading.Event()
        writer_errors: list[BaseException] = []

        def _after_cursor_execute(conn, cursor, statement, parameters, context, executemany):
            sql = (statement or "").strip().lower()
            if (
                threading.current_thread() is not reader_thread
                or writer_ran.is_set()
                or not sql.startswith("select")
                or "stock_daily" not in sql
                or "stock_daily_close_gap" in sql
            ):
                return
            writer_ran.set()

            def _writer():
                try:
                    db.save_daily_data(fill_df, "AAPL", "YfinanceFetcher")
                except BaseException as exc:
                    writer_errors.append(exc)

            t = threading.Thread(target=_writer, daemon=True)
            t.start()
            t.join(timeout=10.0)
            if t.is_alive():
                writer_errors.append(TimeoutError("concurrent gap-fill writer timed out"))

        try:
            db.save_daily_data(gapped_df, "AAPL", "YfinanceFetcher")

            with db.get_session() as session:
                journal_mode = session.connection().exec_driver_sql("PRAGMA journal_mode").scalar()
            self.assertEqual(str(journal_mode).lower(), "wal")

            failing_fm = MagicMock()
            failing_fm.get_daily_data.side_effect = DataFetchError("offline")

            event.listen(db._engine, "after_cursor_execute", _after_cursor_execute)
            try:
                with (
                    patch("src.storage.get_db", return_value=db),
                    patch("src.services.history_loader._get_fetcher_manager", return_value=failing_fm),
                ):
                    during_race = _handle_calculate_ma("AAPL", periods="250")
            finally:
                event.remove(db._engine, "after_cursor_execute", _after_cursor_execute)

            self.assertTrue(writer_ran.is_set())
            self.assertEqual(writer_errors, [])
            # Reader saw the pre-fill snapshot consistently (bars + gap marker): null, never 126.38.
            self.assertIsNone(during_race["ma"]["ma250"])

            with (
                patch("src.storage.get_db", return_value=db),
                patch("src.services.history_loader._get_fetcher_manager", return_value=failing_fm),
            ):
                after_fill = _handle_calculate_ma("AAPL", periods="250")
            self.assertIsNotNone(after_fill["ma"]["ma250"])
            self.assertEqual(after_fill["ma"]["ma250"]["value"], 126.50)
        finally:
            reset_frozen_target_date(token)
            DatabaseManager.reset_instance()
            temp_dir.cleanup()

    # ------------------------------------------------------------------
    # Blocker 2: rank tied quant sources by latest VALID price date (incl. DB)
    # ------------------------------------------------------------------
    def test_quant_source_ranking_prefers_latest_valid_price_date_across_providers_and_db(self):
        target = date(2026, 1, 9)
        jan8 = date(2026, 1, 8)
        jan7 = date(2026, 1, 7)

        jan8_dates = [jan8 - timedelta(days=39 - idx) for idx in range(40)]
        jan8_closes = [100.0 + idx for idx in range(40)]
        df_jan8 = _make_daily_df(jan8_dates, jan8_closes, code="600519")

        jan7_dates = [jan7 - timedelta(days=39 - idx) for idx in range(40)] + [target]
        jan7_closes = [50.0 + idx for idx in range(40)] + [0.0]
        df_jan7_zero_jan9 = _make_daily_df(jan7_dates, jan7_closes, code="600519")

        # 1) Provider vs Provider (tied 40 valid closes): Jan 8 valid beats Jan 7 + Jan 9 zero close.
        p1 = _StubFetcher("EfinanceFetcher", 0, lambda *a, **k: df_jan7_zero_jan9.copy())
        p2 = _StubFetcher("AkshareFetcher", 1, lambda *a, **k: df_jan8.copy())
        manager = DataFetcherManager([p1, p2])
        chosen_df, chosen_source = manager.get_daily_data(
            "600519",
            end_date=target.isoformat(),
            days=120,
            min_records=61,
            contiguous=False,
        )
        self.assertEqual(chosen_source, "AkshareFetcher")
        self.assertEqual(float(chosen_df["close"].iloc[-1]), 139.0)

        # 2) DB (Jan 7 + Jan 9 zero) vs Provider (Jan 8 valid) — tied at 40 valid closes.
        temp_dir_a, db_a = self._make_temp_db()
        token = set_frozen_target_date(target)
        try:
            db_a.save_daily_data(df_jan7_zero_jan9, "600519", "EfinanceFetcher")
            fm_jan8 = DataFetcherManager([_StubFetcher("AkshareFetcher", 1, lambda *a, **k: df_jan8.copy())])
            with (
                patch("src.storage.get_db", return_value=db_a),
                patch("src.services.history_loader._get_fetcher_manager", return_value=fm_jan8),
            ):
                out = _handle_calculate_quant_factors("600519", days=120)
            self.assertEqual(out["source"], "AkshareFetcher")
            self.assertEqual(out["data_date"], "2026-01-08")
            self.assertEqual(out["current_price"], 139.0)
        finally:
            reset_frozen_target_date(token)
            DatabaseManager.reset_instance()
            temp_dir_a.cleanup()

        # 3) DB (Jan 7 + Jan 9 zero) vs Provider (Jan 8 valid) — tied at 61 valid closes
        #    (DB must not treat Jan 9 zero close as fresh cache hit for target=Jan 9).
        jan8_61_dates = [jan8 - timedelta(days=60 - idx) for idx in range(61)]
        jan8_61_closes = [100.0 + idx for idx in range(61)]
        df_jan8_61 = _make_daily_df(jan8_61_dates, jan8_61_closes, code="600519")

        jan7_61_dates = [jan7 - timedelta(days=60 - idx) for idx in range(61)] + [target]
        jan7_61_closes = [50.0 + idx for idx in range(61)] + [0.0]
        df_jan7_61_zero_jan9 = _make_daily_df(jan7_61_dates, jan7_61_closes, code="600519")

        temp_dir_b, db_b = self._make_temp_db()
        token = set_frozen_target_date(target)
        try:
            db_b.save_daily_data(df_jan7_61_zero_jan9, "600519", "EfinanceFetcher")
            fm_jan8_61 = DataFetcherManager(
                [_StubFetcher("AkshareFetcher", 1, lambda *a, **k: df_jan8_61.copy())]
            )
            with (
                patch("src.storage.get_db", return_value=db_b),
                patch("src.services.history_loader._get_fetcher_manager", return_value=fm_jan8_61),
            ):
                out_61 = _handle_calculate_quant_factors("600519", days=120)
            self.assertEqual(out_61["source"], "AkshareFetcher")
            self.assertEqual(out_61["data_date"], "2026-01-08")
            self.assertEqual(out_61["current_price"], 160.0)
        finally:
            reset_frozen_target_date(token)
            DatabaseManager.reset_instance()
            temp_dir_b.cleanup()

        # 4) DB (Jan 8 valid) vs Provider (Jan 7 + Jan 9 zero) — DB must win.
        temp_dir_c, db_c = self._make_temp_db()
        token = set_frozen_target_date(target)
        try:
            db_c.save_daily_data(df_jan8, "600519", "AkshareFetcher")
            fm_jan7_zero = DataFetcherManager(
                [_StubFetcher("EfinanceFetcher", 0, lambda *a, **k: df_jan7_zero_jan9.copy())]
            )
            with (
                patch("src.storage.get_db", return_value=db_c),
                patch("src.services.history_loader._get_fetcher_manager", return_value=fm_jan7_zero),
            ):
                out_db = _handle_calculate_quant_factors("600519", days=120)
            self.assertEqual(out_db["source"], "db_cache_stale")
            self.assertEqual(out_db["data_date"], "2026-01-08")
            self.assertEqual(out_db["current_price"], 139.0)
        finally:
            reset_frozen_target_date(token)
            DatabaseManager.reset_instance()
            temp_dir_c.cleanup()

    # ------------------------------------------------------------------
    # Blocker 3: in-flight sharing rejects incompatible larger quant window
    #            while preserving same-window sharing
    # ------------------------------------------------------------------
    def test_inflight_sharing_does_not_reuse_larger_quant_window_and_preserves_same_window(self):
        target = date(2026, 1, 9)
        yf_dates = [target - timedelta(days=119 - idx) for idx in range(120)]
        yf_closes = [100.0 + idx for idx in range(117)] + [0.0, 0.0, 0.0]
        yf_df = _make_daily_df(yf_dates, yf_closes, code="AAPL")

        av_dates = [target - timedelta(days=60 - idx) for idx in range(61)]
        av_closes = [200.0 + idx for idx in range(61)]  # 60-day momentum: (260/200 - 1) * 100 = 30.0
        av_df = _make_daily_df(av_dates, av_closes, code="AAPL")

        cold_db = MagicMock()
        cold_db.get_data_range.return_value = []

        # 1) Isolation baseline for days=61 at min_records=61.
        iso_manager = DataFetcherManager(
            [
                _StubFetcher("YfinanceFetcher", 1, lambda *a, **k: yf_df.copy()),
                _StubFetcher("AlphaVantageFetcher", 3, lambda *a, **k: av_df.copy()),
            ]
        )
        token = set_frozen_target_date(target)
        try:
            with (
                patch("src.storage.get_db", return_value=cold_db),
                patch("src.services.history_loader._get_fetcher_manager", return_value=iso_manager),
            ):
                isolated = _handle_calculate_quant_factors("AAPL", days=61)
            self.assertEqual(isolated["source"], "AlphaVantageFetcher")
            self.assertEqual(isolated["bars_analyzed"], 61)
            self.assertEqual(isolated["roc_60_pct"], 30.0)

            # 2) Concurrent days=120 leader then days=61 short request at min_records=61.
            leader_entered = threading.Event()
            leader_release = threading.Event()
            yf_calls: list[int] = []
            av_calls: list[int] = []

            def _yf_fetch(stock_code, start_date, end_date, days):
                yf_calls.append(days)
                if days == 120 and not leader_entered.is_set():
                    leader_entered.set()
                    leader_release.wait(timeout=5.0)
                return yf_df.copy()

            def _av_fetch(stock_code, start_date, end_date, days):
                av_calls.append(days)
                return av_df.copy()

            concurrent_manager = DataFetcherManager(
                [
                    _StubFetcher("YfinanceFetcher", 1, _yf_fetch),
                    _StubFetcher("AlphaVantageFetcher", 3, _av_fetch),
                ]
            )

            ctx_long = contextvars.copy_context()
            ctx_short = contextvars.copy_context()
            with (
                patch("src.storage.get_db", return_value=cold_db),
                patch("src.services.history_loader._get_fetcher_manager", return_value=concurrent_manager),
            ):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    long_fut = pool.submit(ctx_long.run, _handle_calculate_quant_factors, "AAPL", 120)
                    self.assertTrue(leader_entered.wait(timeout=5.0))
                    short_fut = pool.submit(ctx_short.run, _handle_calculate_quant_factors, "AAPL", 61)

                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        with _inflight_lock:
                            total_flights = sum(len(items) for items in _inflight_fetches.values())
                        if total_flights >= 2:
                            break
                        time.sleep(0.01)

                    leader_release.set()
                    long_res = long_fut.result(timeout=5.0)
                    short_res = short_fut.result(timeout=5.0)

            self.assertEqual(long_res["source"], "YfinanceFetcher")
            self.assertEqual(long_res["bars_analyzed"], 117)
            self.assertEqual(short_res["source"], "AlphaVantageFetcher")
            self.assertEqual(short_res["bars_analyzed"], 61)
            self.assertEqual(short_res["roc_60_pct"], isolated["roc_60_pct"])
            self.assertEqual(sorted(yf_calls), [61, 120])
            self.assertEqual(av_calls, [61])
            self.assertEqual(_inflight_fetches, {})

            # 3) Same-window sharing is preserved for concurrent days=61 at min_records=61.
            same_entered = threading.Event()
            same_release = threading.Event()
            same_yf_calls = 0
            same_av_calls = 0

            def _same_yf_fetch(stock_code, start_date, end_date, days):
                nonlocal same_yf_calls
                same_yf_calls += 1
                same_entered.set()
                same_release.wait(timeout=5.0)
                return yf_df.copy()

            def _same_av_fetch(stock_code, start_date, end_date, days):
                nonlocal same_av_calls
                same_av_calls += 1
                return av_df.copy()

            same_window_manager = DataFetcherManager(
                [
                    _StubFetcher("YfinanceFetcher", 1, _same_yf_fetch),
                    _StubFetcher("AlphaVantageFetcher", 3, _same_av_fetch),
                ]
            )
            with (
                patch("src.storage.get_db", return_value=cold_db),
                patch("src.services.history_loader._get_fetcher_manager", return_value=same_window_manager),
            ):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_a = pool.submit(load_history_df, "AAPL", 61, target, min_records=61)
                    self.assertTrue(same_entered.wait(timeout=5.0))
                    fut_b = pool.submit(load_history_df, "AAPL", 61, target, min_records=61)
                    time.sleep(0.05)
                    same_release.set()
                    df_a, src_a = fut_a.result(timeout=5.0)
                    df_b, src_b = fut_b.result(timeout=5.0)

            self.assertEqual(same_yf_calls, 1)
            self.assertEqual(same_av_calls, 1)
            self.assertEqual(src_a, "AlphaVantageFetcher")
            self.assertEqual(src_b, "AlphaVantageFetcher")
            self.assertIsNot(df_a, df_b)
            self.assertEqual(len(df_a), 61)
            self.assertEqual(len(df_b), 61)
            self.assertEqual(_inflight_fetches, {})
        finally:
            reset_frozen_target_date(token)


if __name__ == "__main__":
    unittest.main()
