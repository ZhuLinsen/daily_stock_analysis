# -*- coding: utf-8 -*-
"""Offline tests for stock history ohlc_synthesized and price_adjustment metadata."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pandas as pd

from api.v1.endpoints.stocks import router as stocks_router
from data_provider.alphavantage_fetcher import AlphaVantageFetcher
from data_provider.efinance_fetcher import EfinanceFetcher
from data_provider.pytdx_fetcher import PytdxFetcher
from data_provider.tickflow_fetcher import TickFlowFetcher
from data_provider.tushare_fetcher import TushareFetcher
from data_provider.yfinance_fetcher import YfinanceFetcher
from src.services.stock_service import StockService


class _StubFetcherManager:
    def __init__(self, df: pd.DataFrame, source_name: str, stock_name: str = "Test Stock") -> None:
        self._df = df
        self._source_name = source_name
        self._stock_name = stock_name

    def get_daily_data(self, stock_code: str, days: int = 30):
        return self._df, self._source_name

    def get_stock_name(self, stock_code: str):
        return self._stock_name


def _create_stocks_client() -> TestClient:
    app = FastAPI()
    app.include_router(stocks_router, prefix="/api/v1/stocks")
    return TestClient(app)


class TestStockHistoryMetadata(unittest.TestCase):
    def test_efinance_close_only_sets_ohlc_synthesized_end_to_end(self) -> None:
        dates = pd.bdate_range("2026-10-01", periods=15).strftime("%Y-%m-%d").tolist()
        raw_df = pd.DataFrame(
            {
                "日期": dates,
                "收盘": [100.0] * 15,
                "成交量": [1000] * 15,
            }
        )
        fetcher = EfinanceFetcher()
        with patch.object(fetcher, "_fetch_raw_data", return_value=raw_df):
            df = fetcher.get_daily_data("600519", start_date=dates[0], end_date=dates[-1])

        self.assertTrue(df.attrs.get("ohlc_synthesized"))
        self.assertEqual(df.attrs.get("price_adjustment"), "forward")

        stub_manager = _StubFetcherManager(df, "EfinanceFetcher", "贵州茅台")
        with patch("data_provider.base.DataFetcherManager", return_value=stub_manager):
            service_result = StockService().get_history_data("600519", days=15)
            client = _create_stocks_client()
            resp = client.get("/api/v1/stocks/600519/history?period=daily&days=15")

        self.assertTrue(service_result["ohlc_synthesized"])
        self.assertEqual(service_result["price_adjustment"], "forward")
        self.assertEqual(len(service_result["data"]), 15)
        self.assertEqual(service_result["data"][-1]["open"], 0.0)
        self.assertEqual(service_result["data"][-1]["high"], 0.0)
        self.assertEqual(service_result["data"][-1]["low"], 0.0)
        self.assertEqual(service_result["data"][-1]["close"], 100.0)

        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertIs(payload["ohlc_synthesized"], True)
        self.assertEqual(payload["price_adjustment"], "forward")
        self.assertEqual(payload["data"][0]["open"], 0.0)
        self.assertEqual(payload["data"][0]["high"], 0.0)
        self.assertEqual(payload["data"][0]["low"], 0.0)
        self.assertEqual(payload["data"][0]["close"], 100.0)

    def test_efinance_full_ohlc_preserves_measured_range_and_false_flag(self) -> None:
        dates = pd.bdate_range("2026-10-01", periods=15).strftime("%Y-%m-%d").tolist()
        raw_df = pd.DataFrame(
            {
                "日期": dates,
                "开盘": [99.0] * 15,
                "最高": [102.0] * 15,
                "最低": [98.0] * 15,
                "收盘": [100.0] * 15,
                "成交量": [1000] * 15,
            }
        )
        fetcher = EfinanceFetcher()
        with patch.object(fetcher, "_fetch_raw_data", return_value=raw_df):
            df = fetcher.get_daily_data("600519", start_date=dates[0], end_date=dates[-1])

        self.assertFalse(df.attrs.get("ohlc_synthesized", False))
        self.assertEqual(df.attrs.get("price_adjustment"), "forward")

        stub_manager = _StubFetcherManager(df, "EfinanceFetcher", "贵州茅台")
        with patch("data_provider.base.DataFetcherManager", return_value=stub_manager):
            resp = _create_stocks_client().get("/api/v1/stocks/600519/history?period=daily&days=15")

        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertIs(payload["ohlc_synthesized"], False)
        self.assertEqual(payload["price_adjustment"], "forward")
        self.assertEqual(payload["data"][-1]["open"], 99.0)
        self.assertEqual(payload["data"][-1]["high"], 102.0)
        self.assertEqual(payload["data"][-1]["low"], 98.0)

    def test_alphavantage_marks_unadjusted_and_propagates_to_history_api(self) -> None:
        dates = pd.bdate_range("2026-08-01", periods=60)
        closes = [100.0] * 59 + [50.0]
        raw_df = pd.DataFrame(
            {
                "1. open": closes,
                "2. high": closes,
                "3. low": closes,
                "4. close": closes,
                "5. volume": [100000.0] * 60,
            },
            index=dates,
        )
        fetcher = AlphaVantageFetcher()
        fetcher._api_key = "test_key"
        with patch.object(fetcher, "_fetch_raw_data", return_value=raw_df):
            df = fetcher.get_daily_data("AAPL", start_date="2026-08-01", end_date="2026-11-30")

        self.assertEqual(df.attrs.get("price_adjustment"), "unadjusted")

        stub_manager = _StubFetcherManager(df, "AlphaVantageFetcher", "Apple Inc.")
        with patch("data_provider.base.DataFetcherManager", return_value=stub_manager):
            resp = _create_stocks_client().get("/api/v1/stocks/AAPL/history?period=daily&days=60")

        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload["price_adjustment"], "unadjusted")
        self.assertIs(payload["ohlc_synthesized"], False)
        self.assertEqual(len(payload["data"]), 60)

    def test_tushare_pytdx_and_tickflow_normalize_set_adjustment_attrs(self) -> None:
        ts_raw = pd.DataFrame(
            {
                "trade_date": ["20261119", "20261120"],
                "open": [10.0, 10.5],
                "high": [10.6, 10.8],
                "low": [9.9, 10.2],
                "close": [10.4, 10.7],
                "vol": [100.0, 120.0],
                "amount": [104.0, 128.0],
                "pct_chg": [1.0, 2.88],
            }
        )
        ts_df = TushareFetcher.__new__(TushareFetcher)._normalize_data(ts_raw, "600519")
        self.assertEqual(ts_df.attrs.get("price_adjustment"), "unadjusted")

        tdx_raw = pd.DataFrame(
            {
                "datetime": ["2026-11-19", "2026-11-20"],
                "open": [10.0, 10.5],
                "high": [10.6, 10.8],
                "low": [9.9, 10.2],
                "close": [10.4, 10.7],
                "vol": [10000.0, 12000.0],
                "amount": [104000.0, 128000.0],
            }
        )
        tdx_df = PytdxFetcher.__new__(PytdxFetcher)._normalize_data(tdx_raw, "600519")
        self.assertEqual(tdx_df.attrs.get("price_adjustment"), "unadjusted")

        tf_raw = pd.DataFrame(
            {
                "trade_date": ["2026-11-19", "2026-11-20"],
                "open": [10.0, 10.5],
                "high": [10.6, 10.8],
                "low": [9.9, 10.2],
                "close": [10.4, 10.7],
                "volume": [100.0, 120.0],
                "amount": [104000.0, 128000.0],
            }
        )
        tf_unadj = TickFlowFetcher(api_key="test-key", kline_adjust="none")._normalize_data(tf_raw, "600519")
        self.assertEqual(tf_unadj.attrs.get("price_adjustment"), "unadjusted")
        tf_fwd = TickFlowFetcher(api_key="test-key", kline_adjust="forward")._normalize_data(tf_raw, "600519")
        self.assertEqual(tf_fwd.attrs.get("price_adjustment"), "forward")

    def test_yfinance_sdk_zero_does_not_prove_zero_volume(self) -> None:
        # The SDK replaces both an explicit zero and a missing volume with 0.
        raw = pd.DataFrame({
            "Date": pd.date_range("2026-11-23", periods=3),
            "Open": 100, "High": 101, "Low": 99, "Close": 100,
            "Volume": pd.Series([0, None, 123]).fillna(0).astype("int64"),
        })
        fetcher = YfinanceFetcher()
        with patch.object(fetcher, "_fetch_raw_data", return_value=raw):
            bars = fetcher.get_daily_data("AAPL", "2026-11-23", "2026-11-25")
        with patch("data_provider.base.DataFetcherManager", return_value=_StubFetcherManager(bars, fetcher.name)):
            rows = _create_stocks_client().get("/api/v1/stocks/AAPL/history?days=3").json()["data"]
        self.assertEqual([r["volume"] for r in rows], [None, None, 123])
        self.assertEqual([r["amount"] for r in rows], [None, None, 12300])
        self.assertEqual([r["change_percent"] for r in rows], [None, 0, 0])

    def test_futu_missing_return_survives_cache_round_trip(self) -> None:
        from data_provider.futu_fetcher import FutuFetcher
        from src.storage import DatabaseManager

        DatabaseManager.reset_instance()
        self.addCleanup(DatabaseManager.reset_instance)
        db = DatabaseManager("sqlite:///:memory:")
        raw = pd.DataFrame({
            "date": ["2026-11-23", "2026-11-24", "2026-11-25"],
            "open": 100, "high": 103, "low": 99, "close": [100, 100, 102],
            "volume": 10, "amount": 1000,
        })
        fetcher = FutuFetcher()
        with patch.object(fetcher, "_fetch_raw_data", return_value=raw):
            bars = fetcher.get_daily_data("600519", "2026-11-23", "2026-11-25")
        db.save_daily_data(bars, "600519", fetcher.name)
        saved = sorted(db.get_latest_data("600519", days=3), key=lambda row: row.date)
        self.assertEqual(len(saved), 3)
        self.assertIsNone(saved[0].pct_chg)
        self.assertEqual(saved[1].pct_chg, 0.0)
        self.assertAlmostEqual(saved[2].pct_chg, 2.0)

    def test_history_preserves_genuine_zero_and_drops_non_finite_optional_metrics(self) -> None:
        """Issue #2717: preserve real 0.0 values while turning NaN/Inf and synthesized placeholders into null."""
        from data_provider.yfinance_fetcher import YfinanceFetcher

        df = pd.DataFrame(
            {
                "date": ["2026-11-26", "2026-11-27", "2026-11-30"],
                "open": [100.0, 100.0, 100.0],
                "high": [101.0, 100.0, 102.0],
                "low": [99.0, 100.0, 98.0],
                "close": [100.0, 100.0, 101.0],
                "volume": [0.0, float("nan"), 1500.0],
                "amount": [0.0, float("inf"), 151500.0],
                "pct_chg": [0.0, float("nan"), 1.0],
            }
        )
        with patch("data_provider.base.DataFetcherManager", return_value=_StubFetcherManager(df, "StubFetcher")):
            resp = _create_stocks_client().get("/api/v1/stocks/600519/history?period=daily&days=3")

        self.assertEqual(resp.status_code, 200)
        rows = resp.json()["data"]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["volume"], 0.0)
        self.assertEqual(rows[0]["amount"], 0.0)
        self.assertEqual(rows[0]["change_percent"], 0.0)
        self.assertIsNone(rows[1]["volume"])
        self.assertIsNone(rows[1]["amount"])
        self.assertIsNone(rows[1]["change_percent"])

        # Efinance raw payload without turnover column must not expose fake amount=0.0
        ef_raw = pd.DataFrame(
            {
                "日期": ["2026-11-27", "2026-11-30"],
                "开盘": [100.0, 100.0],
                "最高": [101.0, 101.0],
                "最低": [99.0, 99.0],
                "收盘": [100.0, 100.0],
                "成交量": [1000, 1200],
                "涨跌幅": [0.5, 0.0],
            }
        )
        ef_fetcher = EfinanceFetcher()
        with patch.object(ef_fetcher, "_fetch_raw_data", return_value=ef_raw):
            ef_df = ef_fetcher.get_daily_data("600519", start_date="2026-11-27", end_date="2026-11-30")
        with patch("data_provider.base.DataFetcherManager", return_value=_StubFetcherManager(ef_df, "EfinanceFetcher")):
            ef_payload = _create_stocks_client().get("/api/v1/stocks/600519/history?period=daily&days=2").json()
        self.assertIsNone(ef_payload["data"][0]["amount"])
        self.assertEqual(ef_payload["data"][1]["change_percent"], 0.0)

        # Yfinance derived pct_chg: baseline-less first bar -> null, subsequent flat bar -> 0.0
        yf_raw = pd.DataFrame(
            {
                "Date": pd.to_datetime(["2026-11-26", "2026-11-27", "2026-11-30"]),
                "Open": [100.0, 100.0, 102.0],
                "High": [101.0, 100.5, 103.0],
                "Low": [99.0, 99.5, 101.0],
                "Close": [100.0, 100.0, 102.0],
                "Volume": [1000, 1000, 1500],
            }
        )
        yf_fetcher = YfinanceFetcher()
        with patch.object(yf_fetcher, "_fetch_raw_data", return_value=yf_raw):
            yf_df = yf_fetcher.get_daily_data("AAPL", start_date="2026-11-26", end_date="2026-11-30")
        with patch("data_provider.base.DataFetcherManager", return_value=_StubFetcherManager(yf_df, "YfinanceFetcher")):
            yf_payload = _create_stocks_client().get("/api/v1/stocks/AAPL/history?period=daily&days=3").json()
        self.assertIsNone(yf_payload["data"][0]["change_percent"])
        self.assertEqual(yf_payload["data"][1]["change_percent"], 0.0)
        self.assertEqual(yf_payload["data"][2]["change_percent"], 2.0)

    def test_history_partial_missing_ohlc_emits_zero_sentinel_and_preserves_valid_close(self) -> None:
        """Issue #2719: keep valid-close bars with 0.0 sentinel for missing open/high/low and drop invalid closes."""
        df = pd.DataFrame(
            {
                "date": ["2026-11-25", "2026-11-26", "2026-11-27", "2026-11-30"],
                "open": [99.0, 100.0, 100.0, float("nan")],
                "high": [101.0, 102.0, 103.0, float("nan")],
                "low": [98.0, 99.0, 99.0, 99.5],
                "close": [100.0, float("inf"), 0.0, 100.5],
                "volume": [1000.0, 900.0, 800.0, 1100.0],
                "amount": [100000.0, 90000.0, 80000.0, 110550.0],
                "pct_chg": [1.0, 0.0, 0.0, 0.5],
            }
        )
        with patch("data_provider.base.DataFetcherManager", return_value=_StubFetcherManager(df, "StubFetcher")):
            resp = _create_stocks_client().get("/api/v1/stocks/600519/history?period=daily&days=4")

        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertIs(payload["ohlc_synthesized"], False)
        self.assertEqual([row["date"] for row in payload["data"]], ["2026-11-25", "2026-11-30"])
        self.assertEqual(payload["data"][0]["open"], 99.0)
        self.assertEqual(payload["data"][1]["close"], 100.5)
        self.assertEqual(payload["data"][1]["open"], 0.0)
        self.assertEqual(payload["data"][1]["high"], 0.0)
        self.assertEqual(payload["data"][1]["low"], 99.5)

    def test_history_all_missing_intraday_ohlc_flags_ohlc_synthesized(self) -> None:
        df = pd.DataFrame(
            {
                "date": ["2026-11-27", "2026-11-30"],
                "open": [float("nan"), float("nan")],
                "high": [float("nan"), float("inf")],
                "low": [float("nan"), -1.0],
                "close": [100.0, 100.5],
                "volume": [1000.0, 1100.0],
                "pct_chg": [0.0, 0.5],
            }
        )
        with patch("data_provider.base.DataFetcherManager", return_value=_StubFetcherManager(df, "StubFetcher")):
            payload = _create_stocks_client().get("/api/v1/stocks/600519/history?period=daily&days=2").json()

        self.assertIs(payload["ohlc_synthesized"], True)
        self.assertEqual(len(payload["data"]), 2)
        for row in payload["data"]:
            self.assertEqual(row["open"], 0.0)
            self.assertEqual(row["high"], 0.0)
            self.assertEqual(row["low"], 0.0)

    def test_longbridge_preserves_missing_returns_when_metadata_is_lost(self) -> None:
        from data_provider.longbridge_fetcher import LongbridgeFetcher

        closes = [0.0, 11.0, 11.0]
        raw = pd.DataFrame({
            "date": pd.date_range("2026-11-23", periods=3),
            "open": closes, "high": closes, "low": closes, "close": closes,
            "volume": [10] * 3, "turnover": [price * 10 for price in closes],
        })
        fetcher = LongbridgeFetcher()
        with patch.object(fetcher, "_fetch_raw_data", return_value=raw):
            bars = fetcher.get_daily_data("AAPL", start_date="2026-11-23", end_date="2026-11-25")
        self.assertTrue(pd.isna(bars.iloc[0]["pct_chg"]))
        self.assertTrue(pd.isna(bars.iloc[1]["pct_chg"]))
        self.assertEqual(bars.iloc[2]["pct_chg"], 0.0)

    def test_derived_pct_chg_marks_bar_after_invalid_close_as_null(self) -> None:
        """Bar immediately after an invalid/dropped close must report change_percent=null rather than 0.0 or -100.0."""
        yf_fetcher = YfinanceFetcher()
        for invalid_close in (float("nan"), float("inf"), 0.0):
            with self.subTest(invalid_close=invalid_close):
                yf_raw = pd.DataFrame(
                    {
                        "Date": pd.to_datetime(["2026-11-25", "2026-11-26", "2026-11-27"]),
                        "Open": [100.0, 100.0, 100.0],
                        "High": [101.0, 101.0, 101.0],
                        "Low": [99.0, 99.0, 99.0],
                        "Close": [100.0, invalid_close, 100.0],
                        "Volume": [1000, 1000, 1200],
                    }
                )
                with patch.object(yf_fetcher, "_fetch_raw_data", return_value=yf_raw):
                    yf_df = yf_fetcher.get_daily_data(
                        "AAPL", start_date="2026-11-25", end_date="2026-11-27"
                    )
                with patch(
                    "data_provider.base.DataFetcherManager",
                    return_value=_StubFetcherManager(yf_df, "YfinanceFetcher"),
                ):
                    payload = (
                        _create_stocks_client()
                        .get("/api/v1/stocks/AAPL/history?period=daily&days=3")
                        .json()
                    )
                self.assertEqual(
                    [row["date"] for row in payload["data"]],
                    ["2026-11-25", "2026-11-27"],
                )
                self.assertIsNone(payload["data"][0]["change_percent"])
                self.assertIsNone(payload["data"][1]["change_percent"])

    def test_alphavantage_missing_volume_reports_null_without_masking_explicit_zero(self) -> None:
        """AlphaVantage omitted 5. volume must emit null volume/amount while explicit '0' stays 0.0."""
        from unittest.mock import MagicMock

        av_fetcher = AlphaVantageFetcher()
        av_fetcher._api_key = "test-key"
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {
            "Time Series (Daily)": {
                "2026-11-27": {
                    "1. open": "102.0",
                    "2. high": "103.0",
                    "3. low": "101.0",
                    "4. close": "102.0",
                    "5. volume": "2500",
                },
                "2026-11-26": {
                    "1. open": "100.0",
                    "2. high": "101.0",
                    "3. low": "99.0",
                    "4. close": "100.0",
                },
                "2026-11-25": {
                    "1. open": "100.0",
                    "2. high": "100.0",
                    "3. low": "100.0",
                    "4. close": "100.0",
                    "5. volume": "0",
                },
            }
        }
        with patch.object(av_fetcher, "random_sleep"), patch(
            "data_provider.alphavantage_fetcher.requests.get",
            return_value=mock_resp,
        ):
            av_df = av_fetcher.get_daily_data(
                "AAPL", start_date="2026-11-25", end_date="2026-11-27"
            )
        with patch(
            "data_provider.base.DataFetcherManager",
            return_value=_StubFetcherManager(av_df, "AlphaVantageFetcher"),
        ):
            payload = (
                _create_stocks_client()
                .get("/api/v1/stocks/AAPL/history?period=daily&days=3")
                .json()
            )
        rows = payload["data"]
        self.assertEqual([r["date"] for r in rows], ["2026-11-25", "2026-11-26", "2026-11-27"])
        self.assertEqual(rows[0]["volume"], 0.0)
        self.assertEqual(rows[0]["amount"], 0.0)
        self.assertIsNone(rows[1]["volume"])
        self.assertIsNone(rows[1]["amount"])
        self.assertEqual(rows[1]["change_percent"], 0.0)
        self.assertEqual(rows[2]["volume"], 2500.0)
        self.assertEqual(rows[2]["amount"], 255000.0)
        self.assertEqual(rows[2]["change_percent"], 2.0)
