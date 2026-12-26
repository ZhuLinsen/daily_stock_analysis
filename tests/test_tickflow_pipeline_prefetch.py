# -*- coding: utf-8 -*-
"""Pipeline-level regression tests for TickFlow batch prefetch wiring."""

import os
import sys
import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


from data_provider import DataFetcherManager
from data_provider.tickflow_fetcher import TickFlowFetcher
from src.analyzer import AnalysisResult
from src.core.pipeline import StockAnalysisPipeline
from src.core.trading_calendar import get_effective_trading_date


def _make_result(code: str) -> AnalysisResult:
    return AnalysisResult(
        code=code,
        name=f"Stock{code}",
        sentiment_score=80,
        trend_prediction="bullish",
        operation_advice="hold",
        analysis_summary="ok",
        success=True,
    )


class _TrackingFetcherManager:
    def __init__(self, events):
        self.events = events
        self.end_dates = []

    def prefetch_daily_klines(self, stock_codes, days=30, end_date=None):
        self.events.append(("daily_prefetch", list(stock_codes), days))
        self.end_dates.append(end_date)
        return len(stock_codes)

    def prefetch_realtime_quotes(self, stock_codes):
        self.events.append(("realtime_prefetch", list(stock_codes)))
        return len(stock_codes)

    def prefetch_stock_names(self, stock_codes, use_bulk=False):
        self.events.append(("name_prefetch", list(stock_codes), use_bulk))
        return len(stock_codes)


class TestTickFlowPipelinePrefetch(unittest.TestCase):
    def test_run_prefetches_daily_klines_before_realtime_and_stock_processing(self):
        events = []
        pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipeline.max_workers = 1
        pipeline.fetcher_manager = _TrackingFetcherManager(events)
        pipeline._save_local_report = MagicMock()
        pipeline._send_notifications = MagicMock()
        pipeline.config = SimpleNamespace(
            stock_list=[],
            refresh_stock_list=lambda: None,
            single_stock_notify=False,
            report_type="simple",
            analysis_delay=0,
        )

        def _process(code, skip_analysis=False, single_stock_notify=False, report_type=None, analysis_query_id=None, current_time=None):
            events.append(("process", code))
            return _make_result(code)

        pipeline.process_single_stock = MagicMock(side_effect=_process)

        results = pipeline.run(
            stock_codes=["600519", "000001", "300750", "000858", "601318"],
            dry_run=False,
            send_notification=False,
        )

        self.assertEqual(len(results), 5)
        self.assertEqual(events[0][0], "daily_prefetch")
        self.assertEqual(events[0][2], 30)
        self.assertEqual(events[1][0], "realtime_prefetch")
        self.assertEqual(events[2][0], "name_prefetch")
        self.assertTrue(all(event[0] != "process" for event in events[:3]))
        self.assertEqual([event[0] for event in events[3:]], ["process"] * 5)

    def test_run_prefetches_daily_klines_with_frozen_effective_trade_date(self):
        events = []
        pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipeline.max_workers = 1
        pipeline.fetcher_manager = _TrackingFetcherManager(events)
        pipeline._save_local_report = MagicMock()
        pipeline._send_notifications = MagicMock()
        pipeline.config = SimpleNamespace(
            stock_list=[],
            refresh_stock_list=lambda: None,
            single_stock_notify=False,
            report_type="simple",
            analysis_delay=0,
        )
        pipeline.process_single_stock = MagicMock(side_effect=lambda code, **kwargs: _make_result(code))
        reference_time = datetime(2026, 1, 5, 2, 0, tzinfo=timezone.utc)

        with patch("src.core.pipeline.get_effective_trading_date", return_value=date(2026, 1, 2)) as effective:
            results = pipeline.run(
                stock_codes=["600519", "000001", "300750", "000858", "601318"],
                dry_run=False,
                send_notification=False,
                current_time=reference_time,
            )

        self.assertEqual(len(results), 5)
        self.assertEqual(pipeline.fetcher_manager.end_dates, ["2026-01-02"])
        self.assertEqual(effective.call_args.args[0], "cn")
        self.assertEqual(effective.call_args.kwargs.get("current_time"), reference_time)

    def test_prefetch_pipeline_manager_fetcher_cache_hits_provider_once(self):
        reference_time = datetime(2026, 1, 5, 2, 0, tzinfo=timezone.utc)
        target_end_date = get_effective_trading_date(
            "cn", current_time=reference_time
        ).isoformat()
        rows = pd.DataFrame([
            {
                "symbol": "600519.SH",
                "trade_date": day.strftime("%Y-%m-%d"),
                "open": 10.0,
                "high": 11.0,
                "low": 9.0,
                "close": 10.0 + index,
                "volume": 100 + index,
                "amount": 1000 + index,
            }
            for index, day in enumerate(pd.bdate_range(end=pd.Timestamp(target_end_date), periods=5))
        ])

        class _FakeKlines:
            def __init__(self):
                self.batch_calls = []
                self.get_calls = []

            def batch(self, symbols, **kwargs):
                self.batch_calls.append({"symbols": list(symbols), **kwargs})
                return {symbol: rows for symbol in symbols if symbol == "600519.SH"}

            def get(self, symbol, **kwargs):
                self.get_calls.append({"symbol": symbol, **kwargs})
                return rows

        class _FakeClient:
            def __init__(self):
                self.klines = _FakeKlines()

        tickflow = TickFlowFetcher(api_key="sk-test")
        tickflow._client = _FakeClient()
        pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipeline.fetcher_manager = DataFetcherManager(fetchers=[tickflow])
        stock_codes = ["600519", "000001", "300750", "000858", "601318"]

        with patch(
            "src.config.get_config",
            return_value=SimpleNamespace(prefetch_realtime_quotes=False),
        ):
            pipeline._prefetch_batch_data(
                stock_codes, dry_run=True, reference_time=reference_time
            )

        cache_keys = list(tickflow._daily_cache.keys())
        self.assertEqual(len(cache_keys), 1)
        self.assertEqual(cache_keys[0][0], "600519.SH")
        self.assertEqual(cache_keys[0][2], target_end_date)
        self.assertEqual(len(tickflow._client.klines.batch_calls), 1)

        df, source = pipeline.fetcher_manager.get_daily_data(
            "600519", end_date=target_end_date, days=30
        )

        self.assertEqual(source, "TickFlowFetcher")
        self.assertEqual(tickflow._client.klines.get_calls, [])
        self.assertEqual(len(df), 5)


if __name__ == "__main__":
    unittest.main()
