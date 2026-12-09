# -*- coding: utf-8 -*-
"""Offline tests for the optional HiThink A-share daily source."""

import logging
import os
import unittest
from unittest.mock import patch

import pandas as pd

from data_provider.base import STANDARD_COLUMNS, BaseFetcher, DataFetchError, DataFetcherManager
from data_provider.hithink_fetcher import HiThinkFetcher
from src.config import Config, get_config


class _Response:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _StubFetcher(BaseFetcher):
    def __init__(self, name, priority, frame=None, error=None):
        self.name = name
        self.priority = priority
        self._frame = frame if frame is not None else pd.DataFrame()
        self._error = error
        self.calls = 0

    def _fetch_raw_data(self, stock_code, start_date, end_date):
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._frame.copy()

    def _normalize_data(self, df, stock_code):
        if df is None or df.empty:
            return pd.DataFrame(columns=STANDARD_COLUMNS)
        return df


def _bar(day, close=10.0, volume=100):
    return {
        "date_ms": HiThinkFetcher._date_to_ms(day),
        "open_price": close,
        "high_price": close,
        "low_price": close,
        "close_price": close,
        "volume": volume,
        "turnover": close * volume,
    }


def _payload(bars):
    return {"code": 0, "data": {"item": bars, "interval": "1d", "adjust": "none"}}


class HiThinkDailySourceTestCase(unittest.TestCase):
    def setUp(self):
        self._previous_key = getattr(get_config(), "hithink_finance_api_key", None)
        os.environ.pop("HITHINK_FINANCE_API_KEY", None)

    def tearDown(self):
        get_config().hithink_finance_api_key = self._previous_key
        Config.reset_instance()

    def test_missing_key_does_not_register_fetcher(self):
        get_config().hithink_finance_api_key = "   "
        manager = DataFetcherManager()

        self.assertNotIn("HiThinkFetcher", [fetcher.name for fetcher in manager._fetchers])
        self.assertNotIn("HiThinkFetcher", DataFetcherManager._CN_INDEX_DAILY_SOURCE_ORDER)

    def test_configured_key_registers_last_daily_fetcher_only(self):
        get_config().hithink_finance_api_key = "unit-test-key"
        manager = DataFetcherManager()
        fetcher = next(item for item in manager._fetchers if item.name == "HiThinkFetcher")

        self.assertEqual(fetcher.priority, 100)
        self.assertEqual(fetcher.kline_adjust, "none")
        self.assertEqual(fetcher.timeout, 15.0)
        self.assertNotIn("prefetch_daily_klines", HiThinkFetcher.__dict__)
        self.assertNotIn("get_realtime_quote", HiThinkFetcher.__dict__)
        self.assertNotIn("get_stock_name", HiThinkFetcher.__dict__)
        self.assertNotIn("get_main_indices", HiThinkFetcher.__dict__)
        self.assertNotIn("get_index_daily_data", HiThinkFetcher.__dict__)

    def test_market_support_is_cn_only(self):
        fetcher = HiThinkFetcher("unit-test-key", retry_backoff=0)
        manager = DataFetcherManager(fetchers=[fetcher, _StubFetcher("Stub", 0)])

        cn_names = [item.name for item in manager._filter_daily_fetchers_for_market(manager._fetchers, "cn")]
        hk_names = [item.name for item in manager._filter_daily_fetchers_for_market(manager._fetchers, "hk")]
        us_names = [item.name for item in manager._filter_daily_fetchers_for_market(manager._fetchers, "us")]

        self.assertIn("HiThinkFetcher", cn_names)
        self.assertNotIn("HiThinkFetcher", hk_names)
        self.assertNotIn("HiThinkFetcher", us_names)

    def test_historical_request_uses_single_unadjusted_endpoint(self):
        fetcher = HiThinkFetcher("unit-test-key", retry_backoff=0)
        calls = []
        records = []

        class _ListHandler(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        handler = _ListHandler()
        logger = logging.getLogger("data_provider.hithink_fetcher")
        logger.addHandler(handler)
        try:
            with patch("data_provider.hithink_fetcher.requests.get", side_effect=self._capture(calls, [_Response(_payload([
                _bar("2024-01-02", 10),
                _bar("2024-01-03", 11),
                _bar("2024-01-04", 12),
            ]))])):
                frame = fetcher.get_daily_data("600519", start_date="2024-01-02", end_date="2024-01-04")
                fetcher.get_daily_data("600519", start_date="2024-01-02", end_date="2024-01-04")
        finally:
            logger.removeHandler(handler)

        self.assertEqual(len(calls), 1)
        url, params, headers, timeout = calls[0]
        self.assertTrue(url.endswith("/api/a-share/prices/historical"))
        self.assertEqual(params["thscode"], "600519.SH")
        self.assertEqual(params["interval"], "1d")
        self.assertEqual(params["adjust"], "none")
        self.assertEqual(headers["X-api-key"], "unit-test-key")
        self.assertEqual(timeout, 15.0)
        self.assertEqual(list(frame["close"]), [10.0, 11.0, 12.0])
        self.assertEqual(frame.attrs["price_adjustment"], "none")
        self.assertFalse(any("unit-test-key" in message for message in records))

    def test_zero_close_does_not_cover_the_window(self):
        fetcher = HiThinkFetcher("unit-test-key", retry_backoff=0)
        calls = []
        responses = [
            _Response(_payload([_bar("2024-01-02", 10), _bar("2024-01-03", 0), _bar("2024-01-04", 12)])),
            _Response(_payload([_bar("2024-01-02", 10), _bar("2024-01-03", 11), _bar("2024-01-04", 12)])),
        ]
        with patch("data_provider.hithink_fetcher.requests.get", side_effect=self._capture(calls, responses)):
            fetcher._fetch_raw_data("600519", "2024-01-02", "2024-01-04")
            fetcher._fetch_raw_data("600519", "2024-01-02", "2024-01-04")

        self.assertEqual(len(calls), 2)

    def test_later_zero_close_does_not_replace_a_stored_bar(self):
        fetcher = HiThinkFetcher("unit-test-key", retry_backoff=0)
        calls = []
        responses = [
            _Response(_payload([_bar("2024-01-02", 10), _bar("2024-01-03", 11), _bar("2024-01-04", 12)])),
            _Response(_payload([_bar("2024-01-02", 0), _bar("2024-01-05", 13)])),
        ]
        with patch("data_provider.hithink_fetcher.requests.get", side_effect=self._capture(calls, responses)):
            fetcher._fetch_raw_data("600519", "2024-01-02", "2024-01-04")
            fetcher._fetch_raw_data("600519", "2024-01-02", "2024-01-05")

        stored = fetcher._daily_cache[("600519.SH", "none")]
        january_second = stored[stored["date"] == "2024-01-02"]
        self.assertEqual(len(calls), 2)
        self.assertEqual(float(january_second["close_price"].iloc[0]), 10.0)
        self.assertFalse(fetcher._range_covered(
            fetcher._daily_coverage[("600519.SH", "none")],
            "2024-01-02",
            "2024-01-05",
        ))

    def test_non_a_share_targets_do_not_call_http(self):
        fetcher = HiThinkFetcher("unit-test-key", retry_backoff=0)
        with patch("data_provider.hithink_fetcher.requests.get") as get:
            for code in ("510050", "00700", "AAPL", "sh000001"):
                with self.assertRaises(DataFetchError):
                    fetcher._fetch_raw_data(code, "2024-01-02", "2024-01-04")
        get.assert_not_called()

    def test_permission_denial_cools_daily_data_only(self):
        fetcher = HiThinkFetcher("unit-test-key", retry_backoff=0)
        calls = []
        with patch(
            "data_provider.hithink_fetcher.requests.get",
            side_effect=self._capture(calls, [_Response({"code": 2003, "message": "denied"})]),
        ):
            with self.assertRaises(DataFetchError):
                fetcher._fetch_raw_data("600519", "2024-01-02", "2024-01-04")
            with self.assertRaises(DataFetchError):
                fetcher._fetch_raw_data("600519", "2024-01-02", "2024-01-04")

        self.assertEqual(len(calls), 1)
        self.assertTrue(fetcher.is_available())
        self.assertFalse(fetcher.is_available("daily_data"))

    def test_rate_limit_cools_the_fetcher(self):
        fetcher = HiThinkFetcher("unit-test-key", retry_backoff=0)
        calls = []
        with patch(
            "data_provider.hithink_fetcher.requests.get",
            side_effect=self._capture(calls, [_Response({}, status_code=429)]),
        ):
            with self.assertRaises(DataFetchError):
                fetcher._fetch_raw_data("600519", "2024-01-02", "2024-01-04")
            with self.assertRaises(DataFetchError):
                fetcher._fetch_raw_data("600519", "2024-01-02", "2024-01-04")

        self.assertEqual(len(calls), 3)
        self.assertFalse(fetcher.is_available())

    def test_recovered_rate_limit_leaves_the_next_request_available(self):
        fetcher = HiThinkFetcher("unit-test-key", retry_backoff=0)
        calls = []
        bars = [_bar("2024-01-02", 10), _bar("2024-01-03", 11), _bar("2024-01-04", 12)]
        responses = [
            _Response({}, status_code=429),
            _Response(_payload(bars)),
            _Response({"code": 4001, "message": "rate limit"}),
            _Response(_payload([_bar("2024-01-02", 9)])),
        ]
        with patch(
            "data_provider.hithink_fetcher.requests.get",
            side_effect=self._capture(calls, responses),
        ):
            first = fetcher.get_daily_data("600519", start_date="2024-01-02", end_date="2024-01-04")
            self.assertTrue(fetcher.is_available("daily_data"))
            second = fetcher._fetch_raw_data("000001", "2024-01-02", "2024-01-02")

        self.assertEqual(len(calls), 4)
        self.assertEqual(list(first["close"]), [10.0, 11.0, 12.0])
        self.assertEqual(float(second["close_price"].iloc[0]), 9.0)
        self.assertTrue(fetcher.is_available())

    def test_manager_uses_hithink_only_after_an_earlier_failure(self):
        failing = _StubFetcher("FailingFetcher", 0, error=DataFetchError("upstream failed"))
        hithink = HiThinkFetcher("unit-test-key", retry_backoff=0)
        with patch(
            "data_provider.hithink_fetcher.requests.get",
            return_value=_Response(_payload([
                _bar("2024-01-02", 10),
                _bar("2024-01-03", 11),
                _bar("2024-01-04", 12),
            ])),
        ):
            frame, source = DataFetcherManager(fetchers=[failing, hithink]).get_daily_data(
                "600519",
                start_date="2024-01-02",
                end_date="2024-01-04",
            )

        self.assertEqual(source, "HiThinkFetcher")
        self.assertEqual(len(frame), 3)
        self.assertEqual(failing.calls, 1)

    def test_hithink_failure_does_not_stop_the_next_fetcher(self):
        hithink = HiThinkFetcher("unit-test-key", retry_backoff=0)
        fallback = _StubFetcher(
            "FallbackFetcher",
            101,
            frame=pd.DataFrame({
                "date": ["2024-01-02"],
                "open": [9.0],
                "high": [10.0],
                "low": [8.0],
                "close": [10.0],
                "volume": [100],
                "amount": [1000],
                "pct_chg": [0.0],
            }),
        )
        with patch(
            "data_provider.hithink_fetcher.requests.get",
            return_value=_Response({"code": 2001, "message": "auth"}),
        ):
            frame, source = DataFetcherManager(fetchers=[hithink, fallback]).get_daily_data(
                "600519",
                start_date="2024-01-02",
                end_date="2024-01-04",
            )

        self.assertEqual(source, "FallbackFetcher")
        self.assertEqual(len(frame), 1)
        self.assertEqual(fallback.calls, 1)

    def test_config_loads_only_the_api_key(self):
        with patch("src.config.setup_env"), patch.object(Config, "_parse_litellm_yaml", return_value=[]):
            with patch.dict(os.environ, {"HITHINK_FINANCE_API_KEY": "unit-test-key"}, clear=True):
                configured = Config._load_from_env()
            with patch.dict(os.environ, {}, clear=True):
                missing = Config._load_from_env()

        self.assertEqual(configured.hithink_finance_api_key, "unit-test-key")
        self.assertIsNone(missing.hithink_finance_api_key)

    @staticmethod
    def _capture(calls, responses):
        def _get(url, params=None, headers=None, timeout=None):
            calls.append((url, params, headers, timeout))
            response = responses[min(len(calls) - 1, len(responses) - 1)]
            if isinstance(response, Exception):
                raise response
            return response

        return _get


if __name__ == "__main__":
    unittest.main()
