# -*- coding: utf-8 -*-
"""Unit tests for src.services.history_loader (Issue #1066)."""
from __future__ import annotations

import unittest
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import pandas as pd


class HistoryLoaderTestCase(unittest.TestCase):
    """Tests for load_history_df and frozen target date ContextVar."""

    # ------------------------------------------------------------------
    # ContextVar lifecycle
    # ------------------------------------------------------------------
    def test_ratio_normalization_preserves_partial_bar_flags(self):
        from src.services.history_loader import cached_daily_frame

        bars = []
        for ratio in (1.0, 0.0, None, float("inf")):
            bar = MagicMock()
            bar.to_dict.return_value = {"code": "600519", "date": date(2026, 6, 12), "volume_ratio": ratio}
            bars.append(bar)
        with patch("src.core.trading_calendar.was_cached_before_close", side_effect=[False, False, False, True]):
            frame = cached_daily_frame(bars)
        self.assertEqual(frame["volume_ratio"].tolist(), [1.0, 0.0, None, None])
        self.assertEqual(frame["is_partial_bar"].tolist(), [False, False, False, True])

    def test_frozen_target_date_lifecycle(self):
        from src.services.history_loader import (
            get_frozen_target_date,
            reset_frozen_target_date,
            set_frozen_target_date,
        )

        self.assertIsNone(get_frozen_target_date())
        d = date(2026, 4, 18)
        token = set_frozen_target_date(d)
        self.assertEqual(get_frozen_target_date(), d)
        reset_frozen_target_date(token)
        self.assertIsNone(get_frozen_target_date())

    # ------------------------------------------------------------------
    # DB hit path
    # ------------------------------------------------------------------
    @patch("src.storage.get_db")
    def test_returns_db_data_when_sufficient(self, mock_get_db):
        from src.services.history_loader import load_history_df

        fake_bar = MagicMock()
        fake_bar.to_dict.return_value = {
            "date": "2026-04-18",
            "open": 10,
            "high": 11,
            "low": 9,
            "close": 10.5,
            "volume": 100,
        }
        mock_db = MagicMock()
        mock_db.get_data_range.return_value = [fake_bar] * 40
        mock_get_db.return_value = mock_db

        df, source = load_history_df("600519", days=60, target_date=date(2026, 4, 18))

        self.assertIsNotNone(df)
        self.assertEqual(source, "db_cache")
        self.assertEqual(len(df), 40)
        mock_db.get_data_range.assert_called_once()

    # ------------------------------------------------------------------
    # DB miss → DFM fallback
    # ------------------------------------------------------------------
    @patch("src.services.history_loader._get_fetcher_manager")
    @patch("src.storage.get_db")
    def test_falls_back_to_dfm_when_db_empty(self, mock_get_db, mock_get_fm):
        from src.services.history_loader import load_history_df

        mock_db = MagicMock()
        mock_db.get_data_range.return_value = []
        mock_get_db.return_value = mock_db

        fake_df = pd.DataFrame({"close": [1, 2, 3]})
        mock_fm = MagicMock()
        mock_fm.get_daily_data.return_value = (fake_df, "eastmoney")
        mock_get_fm.return_value = mock_fm

        df, source = load_history_df("600519", days=60, target_date=date(2026, 4, 18))

        self.assertIsNotNone(df)
        self.assertEqual(source, "eastmoney")
        mock_fm.get_daily_data.assert_called_once_with(
            "600519",
            end_date="2026-04-18",
            days=60,
        )

    @patch("src.services.history_loader._get_fetcher_manager")
    @patch("src.storage.get_db")
    def test_fallback_drops_post_freeze_rows_when_cache_misses(self, mock_get_db, mock_get_fm):
        from src.services.history_loader import (
            load_history_df,
            reset_frozen_target_date,
            set_frozen_target_date,
        )

        frozen_date = date(2026, 4, 15)
        token = set_frozen_target_date(frozen_date)
        try:
            mock_db = MagicMock()
            mock_db.get_data_range.return_value = []
            mock_get_db.return_value = mock_db

            provider_df = pd.DataFrame([
                {"date": "2026-04-14", "close": 99.0},
                {"date": "2026-04-15", "close": 100.0},
                {"date": "2026-04-16", "close": 130.0},
            ])
            mock_fm = MagicMock()
            mock_fm.get_daily_data.return_value = (provider_df, "akshare")
            mock_get_fm.return_value = mock_fm

            df, source = load_history_df("600519", days=60, min_records=60)
            self.assertEqual(source, "akshare")
            mock_fm.get_daily_data.assert_called_once_with(
                "600519",
                end_date="2026-04-15",
                days=60,
                min_records=60,
            )
            self.assertEqual(list(df["date"]), ["2026-04-14", "2026-04-15"])
        finally:
            reset_frozen_target_date(token)

    @patch("src.services.history_loader._get_fetcher_manager")
    @patch("src.storage.get_db")
    def test_prefers_fresher_fallback_over_stale_cache_and_fuller_fresh_db_when_dates_tie(
        self, mock_get_db, mock_get_fm
    ):
        from datetime import timedelta
        from src.services.history_loader import load_history_df

        target = date(2026, 4, 24)
        stale_bars = []
        for idx in range(30):
            bar = MagicMock()
            bar.to_dict.return_value = {
                "date": (target - timedelta(days=1 + idx)).isoformat(),
                "close": 100.0 + idx,
            }
            bar.date = target - timedelta(days=1 + idx)
            stale_bars.append(bar)

        mock_db = MagicMock()
        mock_db.get_data_range.return_value = stale_bars
        mock_get_db.return_value = mock_db

        fresher_small_df = pd.DataFrame([{"date": target.isoformat(), "close": 150.0}])
        mock_fm = MagicMock()
        mock_fm.get_daily_data.return_value = (fresher_small_df, "Fetcher")
        mock_get_fm.return_value = mock_fm

        df, source = load_history_df("600519", days=60, target_date=target)
        self.assertEqual(source, "Fetcher")
        self.assertIs(df, fresher_small_df)

        fresh_bars = []
        for idx in range(30):
            bar = MagicMock()
            bar.to_dict.return_value = {
                "date": (target - timedelta(days=idx)).isoformat(),
                "close": 100.0 + idx,
            }
            bar.date = target - timedelta(days=idx)
            fresh_bars.append(bar)
        mock_db.get_data_range.return_value = fresh_bars

        smaller_same_date_df = pd.DataFrame([
            {"date": (target - timedelta(days=idx)).isoformat(), "close": 110.0 + idx}
            for idx in range(5)
        ])
        mock_fm.get_daily_data.return_value = (smaller_same_date_df, "Fetcher")

        df_retained, source_retained = load_history_df(
            "600519", days=60, target_date=target, min_records=60
        )
        self.assertEqual(source_retained, "db_cache")
        self.assertEqual(len(df_retained), 30)

    # ------------------------------------------------------------------
    # ContextVar integration
    # ------------------------------------------------------------------
    @patch("src.storage.get_db")
    def test_uses_frozen_target_date_from_contextvar(self, mock_get_db):
        from src.services.history_loader import (
            load_history_df,
            reset_frozen_target_date,
            set_frozen_target_date,
        )

        frozen_date = date(2026, 4, 15)
        token = set_frozen_target_date(frozen_date)
        try:
            mock_db = MagicMock()
            fake_bar = MagicMock()
            fake_bar.to_dict.return_value = {"date": "2026-04-15", "close": 10}
            mock_db.get_data_range.return_value = [fake_bar] * 30
            mock_get_db.return_value = mock_db

            df, source = load_history_df("600519", days=30)

            self.assertEqual(source, "db_cache")
            call_args = mock_db.get_data_range.call_args
            _code, _start, end = call_args[0]
            self.assertEqual(end, frozen_date)
        finally:
            reset_frozen_target_date(token)

    # ------------------------------------------------------------------
    # normalize_stock_code fallback for prefixed codes
    # ------------------------------------------------------------------
    @patch("src.storage.get_db")
    def test_uses_normalize_fallback_for_prefixed_code(self, mock_get_db):
        from src.services.history_loader import load_history_df

        fake_bar = MagicMock()
        fake_bar.to_dict.return_value = {"date": "2026-04-18", "close": 10}

        mock_db = MagicMock()

        def side_effect(code, start, end):
            if code == "SH600519":
                return []
            return [fake_bar] * 30

        mock_db.get_data_range.side_effect = side_effect
        mock_get_db.return_value = mock_db

        df, source = load_history_df("SH600519", days=30, target_date=date(2026, 4, 18))

        self.assertEqual(source, "db_cache")
        self.assertEqual(mock_db.get_data_range.call_count, 2)

    # ------------------------------------------------------------------
    # Both paths fail gracefully
    # ------------------------------------------------------------------
    @patch("src.services.history_loader._get_fetcher_manager")
    @patch("src.storage.get_db")
    def test_graceful_when_both_fail(self, mock_get_db, mock_get_fm):
        from src.services.history_loader import load_history_df

        mock_db = MagicMock()
        mock_db.get_data_range.side_effect = Exception("DB down")
        mock_get_db.return_value = mock_db

        mock_fm = MagicMock()
        mock_fm.get_daily_data.side_effect = Exception("API down")
        mock_get_fm.return_value = mock_fm

        df, source = load_history_df("600519", days=60, target_date=date(2026, 4, 18))

        self.assertIsNone(df)
        self.assertEqual(source, "none")

    @patch("src.storage.get_db")
    def test_cache_rebuild_preserves_missing_volume_ratio_as_none(self, mock_get_db):
        from src.services.history_loader import load_history_df

        target = date(2026, 11, 23)
        ratios = [1.0, None, None, None, None, None]
        bars = []
        for ratio in ratios:
            bar = MagicMock()
            bar.date = target
            bar.to_dict.return_value = {
                "date": target.isoformat(),
                "close": 10.0,
                "volume": 0.0,
                "volume_ratio": ratio,
            }
            bars.append(bar)
        mock_db = MagicMock()
        mock_db.get_data_range.return_value = bars
        mock_get_db.return_value = mock_db

        df, source = load_history_df("600001", days=6, target_date=target)

        self.assertEqual(source, "db_cache")
        self.assertEqual(df["volume_ratio"].tolist(), ratios)
        self.assertTrue(all(value is None or value == 1.0 for value in df["volume_ratio"].tolist()))

    # ------------------------------------------------------------------
    # Single-flight deduplication under concurrent cold-cache tool calls
    # ------------------------------------------------------------------
    def test_single_flight_deduplicates_parallel_cold_cache_history_and_trend_tools(self):
        import json
        import threading
        import time
        from src.agent.llm_adapter import ToolCall
        from src.agent.runner import _execute_tools
        from src.agent.tools.analysis_tools import analyze_trend_tool
        from src.agent.tools.data_tools import get_daily_history_tool
        from src.agent.tools.registry import ToolRegistry

        target = date(2026, 4, 18)
        sample_df = pd.DataFrame(
            [
                {
                    "date": (target - timedelta(days=35 - idx)).isoformat(),
                    "open": 100.0 + idx * 0.5,
                    "high": 102.0 + idx * 0.5,
                    "low": 99.0 + idx * 0.5,
                    "close": 101.0 + idx * 0.5,
                    "volume": 100000 + idx * 500,
                }
                for idx in range(35)
            ]
        )

        # Simulate DataFetcherManager's serialized per-fetcher RLock where a
        # single fetch takes 0.30s and each tool only has a 0.52s timeout:
        # two serialized fetches (0.60s) would time out the second tool, while
        # single-flight completes both tools in ~0.30s with 1 upstream call.
        fetcher_lock = threading.RLock()
        fetch_calls = []

        class _SerializedFetcherManager:
            def get_daily_data(self, stock_code, end_date=None, days=60, **kwargs):
                with fetcher_lock:
                    fetch_calls.append((stock_code, end_date, days))
                    time.sleep(0.30)
                    return sample_df.copy(), "SerializedFetcher"

        fake_manager = _SerializedFetcherManager()
        cold_db = MagicMock()
        cold_db.get_data_range.return_value = []
        cold_db.save_daily_data.return_value = len(sample_df)

        registry = ToolRegistry()
        registry.register(get_daily_history_tool)
        registry.register(analyze_trend_tool)

        tool_calls = [
            ToolCall(id="tc-hist", name="get_daily_history", arguments={"stock_code": "600519", "days": 60}),
            ToolCall(id="tc-trend", name="analyze_trend", arguments={"stock_code": "600519"}),
        ]
        tool_calls_log = []

        with patch("src.storage.get_db", return_value=cold_db), \
             patch("src.agent.tools.data_tools._get_db", return_value=cold_db), \
             patch("src.services.history_loader._get_fetcher_manager", return_value=fake_manager):
            started = time.monotonic()
            results = _execute_tools(
                tool_calls,
                tool_registry=registry,
                step=1,
                progress_callback=None,
                tool_calls_log=tool_calls_log,
                tool_call_timeout_seconds=0.52,
            )
            elapsed = time.monotonic() - started

        self.assertEqual(len(fetch_calls), 1)
        self.assertLess(elapsed, 0.52)
        self.assertEqual(len(tool_calls_log), 2)
        self.assertTrue(all(entry["success"] for entry in tool_calls_log))
        self.assertFalse(any(entry.get("timeout") for entry in tool_calls_log))

        by_tool = {item["tc"].name: json.loads(item["result_str"]) for item in results}
        self.assertEqual(by_tool["get_daily_history"]["actual_records"], 35)
        self.assertEqual(by_tool["analyze_trend"]["code"], "600519")
        self.assertGreater(by_tool["analyze_trend"]["ma5"], 0)
        self.assertGreater(by_tool["analyze_trend"]["ma20"], 0)

    def test_single_flight_isolates_returned_dataframes_across_concurrent_callers(self):
        import threading
        import time
        from concurrent.futures import ThreadPoolExecutor
        from src.services.history_loader import load_history_df

        target = date(2026, 4, 18)
        sample_df = pd.DataFrame(
            [{"date": (target - timedelta(days=idx)).isoformat(), "close": 100.0 + idx} for idx in range(25)]
        )
        entered = threading.Event()
        release = threading.Event()
        call_count = 0

        class _BlockingManager:
            def get_daily_data(self, stock_code, end_date=None, days=60, **kwargs):
                nonlocal call_count
                call_count += 1
                entered.set()
                release.wait(timeout=2.0)
                return sample_df.copy(), "MockProvider"

        manager = _BlockingManager()
        cold_db = MagicMock()
        cold_db.get_data_range.return_value = []

        with patch("src.storage.get_db", return_value=cold_db), \
             patch("src.services.history_loader._get_fetcher_manager", return_value=manager):
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut1 = pool.submit(load_history_df, "600519", 60, target)
                self.assertTrue(entered.wait(timeout=2.0))
                fut2 = pool.submit(load_history_df, "600519", 30, target)
                time.sleep(0.05)
                release.set()
                df1, src1 = fut1.result(timeout=2.0)
                df2, src2 = fut2.result(timeout=2.0)

        self.assertEqual(call_count, 1)
        self.assertEqual(src1, "MockProvider")
        self.assertEqual(src2, "MockProvider")
        self.assertIsNot(df1, df2)
        df1.attrs["_history_source"] = "mutated"
        self.assertNotIn("_history_source", df2.attrs)

    def test_single_flight_leader_per_tool_timeout_propagates_cancelled_and_follower_retries_fresh(self):
        from concurrent.futures import CancelledError, ThreadPoolExecutor
        import contextvars
        import threading
        import time
        from src.agent.tools.execution import TOOL_CANCEL_EVENT
        from src.core.stock_execution_context import (
            StockCancellationToken,
            raise_if_stock_cancelled,
            set_current_stock_cancellation,
            track_stock_worker_abandonment,
        )
        from src.services.history_loader import _inflight_fetches, load_history_df

        target = date(2026, 4, 18)
        stale_date = date(2026, 4, 10)
        stale_bars = []
        for idx in range(30):
            bar = MagicMock()
            bar_day = stale_date - timedelta(days=idx)
            bar.date = bar_day
            bar.to_dict.return_value = {"date": bar_day.isoformat(), "close": 90.0 + idx}
            stale_bars.append(bar)

        fresh_df = pd.DataFrame(
            [{"date": (target - timedelta(days=idx)).isoformat(), "close": 120.0 + idx} for idx in range(30)]
        )

        leader_entered = threading.Event()
        leader_release = threading.Event()
        leader_cancel_event = threading.Event()
        follower_cancel_event = threading.Event()
        call_count = 0
        call_lock = threading.Lock()

        class _AsymmetricTimeoutManager:
            def get_daily_data(self, stock_code, end_date=None, days=60, **kwargs):
                nonlocal call_count
                with call_lock:
                    call_count += 1
                    attempt = call_count
                if attempt == 1:
                    leader_entered.set()
                    leader_release.wait(timeout=2.0)
                    raise_if_stock_cancelled()
                    return None, "none"
                raise_if_stock_cancelled()
                return fresh_df.copy(), "FreshProvider"

        manager = _AsymmetricTimeoutManager()
        stale_db = MagicMock()
        stale_db.get_data_range.return_value = stale_bars

        stock_token = StockCancellationToken()
        prev_token = set_current_stock_cancellation(stock_token)
        try:
            leader_ctx = contextvars.copy_context()
            leader_ctx.run(track_stock_worker_abandonment, leader_cancel_event)
            leader_ctx.run(TOOL_CANCEL_EVENT.set, leader_cancel_event)

            follower_ctx = contextvars.copy_context()
            follower_ctx.run(track_stock_worker_abandonment, follower_cancel_event)
            follower_ctx.run(TOOL_CANCEL_EVENT.set, follower_cancel_event)

            with patch("src.storage.get_db", return_value=stale_db), \
                 patch("src.services.history_loader._get_fetcher_manager", return_value=manager):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    leader_fut = pool.submit(leader_ctx.run, load_history_df, "600519", 60, target)
                    self.assertTrue(leader_entered.wait(timeout=2.0))
                    follower_fut = pool.submit(follower_ctx.run, load_history_df, "600519", 60, target)
                    # Let follower join the in-flight leader before cancelling leader
                    time.sleep(0.08)
                    leader_cancel_event.set()
                    leader_release.set()

                    with self.assertRaises(CancelledError):
                        leader_fut.result(timeout=2.0)

                    follower_df, follower_source = follower_fut.result(timeout=2.0)

            self.assertEqual(call_count, 2)
            self.assertEqual(follower_source, "FreshProvider")
            self.assertIsNotNone(follower_df)
            self.assertEqual(len(follower_df), 30)
            self.assertEqual(_inflight_fetches, {})
        finally:
            set_current_stock_cancellation(prev_token)

    def test_single_flight_whole_stock_cancellation_propagates_without_stale_fallback(self):
        from concurrent.futures import CancelledError, ThreadPoolExecutor
        import contextvars
        import threading
        import time
        from src.core.stock_execution_context import (
            StockCancellationToken,
            raise_if_stock_cancelled,
            set_current_stock_cancellation,
        )
        from src.services.history_loader import _inflight_fetches, load_history_df

        target = date(2026, 4, 18)
        stale_date = date(2026, 4, 10)
        stale_bars = []
        for idx in range(30):
            bar = MagicMock()
            bar_day = stale_date - timedelta(days=idx)
            bar.date = bar_day
            bar.to_dict.return_value = {"date": bar_day.isoformat(), "close": 90.0 + idx}
            stale_bars.append(bar)

        leader_entered = threading.Event()
        leader_release = threading.Event()
        call_count = 0
        call_lock = threading.Lock()

        class _CancellableManager:
            def get_daily_data(self, stock_code, end_date=None, days=60, **kwargs):
                nonlocal call_count
                with call_lock:
                    call_count += 1
                leader_entered.set()
                leader_release.wait(timeout=2.0)
                raise_if_stock_cancelled()
                return None, "none"

        manager = _CancellableManager()
        stale_db = MagicMock()
        stale_db.get_data_range.return_value = stale_bars

        stock_token = StockCancellationToken()
        prev_token = set_current_stock_cancellation(stock_token)
        try:
            leader_ctx = contextvars.copy_context()
            follower_ctx = contextvars.copy_context()

            with patch("src.storage.get_db", return_value=stale_db), \
                 patch("src.services.history_loader._get_fetcher_manager", return_value=manager):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    leader_fut = pool.submit(leader_ctx.run, load_history_df, "600519", 60, target)
                    self.assertTrue(leader_entered.wait(timeout=2.0))
                    follower_fut = pool.submit(follower_ctx.run, load_history_df, "600519", 60, target)
                    time.sleep(0.08)

                    # Whole-stock cancellation must propagate CancelledError out of both
                    # leader and follower rather than falling back to db_cache_stale.
                    stock_token.cancel()
                    leader_release.set()

                    with self.assertRaises(CancelledError):
                        leader_fut.result(timeout=2.0)
                    with self.assertRaises(CancelledError):
                        follower_fut.result(timeout=2.0)

            self.assertEqual(call_count, 1)
            self.assertEqual(_inflight_fetches, {})
        finally:
            set_current_stock_cancellation(prev_token)


if __name__ == "__main__":
    unittest.main()
