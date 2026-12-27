# -*- coding: utf-8 -*-
"""
FinnhubFetcher offline unit tests.
"""

import os
import sys
import time
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from src.config import Config


def _make_mock_response(json_data, status_code=200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data
    resp.raise_for_status.return_value = None
    return resp


class TestFinnhubFetcherNormalize(unittest.TestCase):
    """Test _normalize_data with raw Finnhub candle response."""

    def setUp(self):
        from data_provider.finnhub_fetcher import FinnhubFetcher
        self.fetcher = FinnhubFetcher()

    def test_normalize_candle_data(self):
        import pandas as pd
        raw = pd.DataFrame({
            'c': [150.0, 152.0, 148.5],
            'h': [151.0, 153.0, 150.0],
            'l': [149.0, 150.0, 147.0],
            'o': [149.5, 151.0, 149.0],
            't': [1718000000, 1718086400, 1718172800],
            'v': [1000000, 1200000, 900000],
        })
        result = self.fetcher._normalize_data(raw, 'AAPL')
        self.assertIn('date', result.columns)
        self.assertIn('close', result.columns)
        self.assertAlmostEqual(result.iloc[0]['close'], 150.0)
        self.assertEqual(result.iloc[0]['code'], 'AAPL')

    def test_normalize_calculates_pct_chg(self):
        import pandas as pd
        raw = pd.DataFrame({
            'c': [150.0, 153.0],
            'h': [151.0, 154.0],
            'l': [149.0, 152.0],
            'o': [149.5, 152.0],
            't': [1718000000, 1718086400],
            'v': [1000000, 1200000],
        })
        result = self.fetcher._normalize_data(raw, 'AAPL')
        self.assertAlmostEqual(result.iloc[1]['pct_chg'], 2.0)

    def test_normalize_empty_df(self):
        import pandas as pd
        raw = pd.DataFrame()
        result = self.fetcher._normalize_data(raw, 'AAPL')
        self.assertTrue(result.empty)


class TestFinnhubFetcherFetchRaw(unittest.TestCase):
    """Test _fetch_raw_data with mocked HTTP."""

    def setUp(self):
        from data_provider.finnhub_fetcher import FinnhubFetcher
        self.fetcher = FinnhubFetcher()
        self.fetcher._api_key = "test_key"

    @patch('data_provider.finnhub_fetcher.requests.get')
    def test_fetch_raw_success(self, mock_get):
        mock_get.return_value = _make_mock_response({
            'c': [150.0],
            'h': [151.0],
            'l': [149.0],
            'o': [149.5],
            't': [1718000000],
            'v': [1000000],
            's': 'ok',
        })
        df = self.fetcher._fetch_raw_data('AAPL', '2024-06-10', '2024-06-11')
        self.assertFalse(df.empty)
        self.assertIn('c', df.columns)

    @patch('data_provider.finnhub_fetcher.requests.get')
    def test_fetch_raw_date_bounds_cover_end_day_in_utc(self, mock_get):
        mock_get.return_value = _make_mock_response({
            'c': [150.0], 'h': [151.0], 'l': [149.0], 'o': [149.5],
            't': [1718064000], 'v': [1000000], 's': 'ok',
        })
        old_tz = os.environ.get('TZ')
        os.environ['TZ'] = 'Asia/Shanghai'
        try:
            if hasattr(time, 'tzset'):
                time.tzset()
            self.fetcher._fetch_raw_data('AAPL', '2024-06-10', '2024-06-11')
        finally:
            if old_tz is None:
                os.environ.pop('TZ', None)
            else:
                os.environ['TZ'] = old_tz
            if hasattr(time, 'tzset'):
                time.tzset()
        params = mock_get.call_args.kwargs['params']
        # 2024-06-10 00:00:00 UTC
        self.assertEqual(params['from'], 1717977600)
        # 2024-06-11 23:59:59 UTC, so the 2024-06-11 candle (00:00 UTC) is included
        self.assertEqual(params['to'], 1718150399)

    @patch('data_provider.finnhub_fetcher.requests.get')
    def test_fetch_raw_empty_response(self, mock_get):
        from data_provider.base import DataFetchError
        mock_get.return_value = _make_mock_response({
            'c': [], 'h': [], 'l': [], 'o': [], 't': [], 'v': [], 's': 'no_data',
        })
        with self.assertRaises(DataFetchError):
            self.fetcher._fetch_raw_data('INVALID', '2024-06-10', '2024-06-11')

    @patch('data_provider.finnhub_fetcher.requests.get')
    def test_fetch_raw_http_error(self, mock_get):
        from data_provider.base import DataFetchError
        mock_get.side_effect = Exception("connection timeout")
        with self.assertRaises(DataFetchError):
            self.fetcher._fetch_raw_data('AAPL', '2024-06-10', '2024-06-11')


class TestFinnhubFetcherRealtimeQuote(unittest.TestCase):
    """Test get_realtime_quote with mocked HTTP."""

    def setUp(self):
        from data_provider.finnhub_fetcher import FinnhubFetcher
        self.fetcher = FinnhubFetcher()
        self.fetcher._api_key = "test_key"

    @patch('data_provider.finnhub_fetcher.requests.get')
    def test_realtime_quote_us_stock(self, mock_get):
        mock_get.return_value = _make_mock_response({
            'c': 150.0,
            'd': 2.0,
            'dp': 1.35,
            'h': 151.0,
            'l': 148.0,
            'o': 149.0,
            'pc': 148.0,
            't': 1718172800,
            'v': 5000000,
        })
        quote = self.fetcher.get_realtime_quote('AAPL')
        self.assertIsNotNone(quote)
        self.assertEqual(quote.code, 'AAPL')
        self.assertAlmostEqual(quote.price, 150.0)
        self.assertAlmostEqual(quote.change_pct, 1.35)

    def test_realtime_quote_non_us_stock(self):
        quote = self.fetcher.get_realtime_quote('600519')
        self.assertIsNone(quote)

    @patch('data_provider.finnhub_fetcher.requests.get')
    def test_realtime_quote_http_failure(self, mock_get):
        mock_get.side_effect = Exception("timeout")
        quote = self.fetcher.get_realtime_quote('AAPL')
        self.assertIsNone(quote)


class TestFinnhubFetcherStockName(unittest.TestCase):
    """Test get_stock_name with mocked HTTP."""

    def setUp(self):
        from data_provider.finnhub_fetcher import FinnhubFetcher
        self.fetcher = FinnhubFetcher()
        self.fetcher._api_key = "test_key"

    @patch('data_provider.finnhub_fetcher.requests.get')
    def test_get_stock_name_found(self, mock_get):
        mock_get.return_value = _make_mock_response({
            'result': [{'description': 'APPLE INC', 'symbol': 'AAPL'}],
            'count': 1,
        })
        name = self.fetcher.get_stock_name('AAPL')
        self.assertEqual(name, 'APPLE INC')

    @patch('data_provider.finnhub_fetcher.requests.get')
    def test_get_stock_name_empty(self, mock_get):
        mock_get.return_value = _make_mock_response({'result': [], 'count': 0})
        name = self.fetcher.get_stock_name('NOTEXIST')
        self.assertIsNone(name)

    def test_get_stock_name_non_us(self):
        name = self.fetcher.get_stock_name('600519')
        self.assertIsNone(name)


class TestFinnhubFetcherInit(unittest.TestCase):
    """Test constructor / key handling."""

    @patch('src.config.get_config')
    def test_init_with_key(self, mock_config):
        mock_config.return_value = Config(finnhub_api_key='sk-test-123')
        from data_provider.finnhub_fetcher import FinnhubFetcher
        f = FinnhubFetcher()
        self.assertEqual(f._api_key, 'sk-test-123')

    @patch.dict(os.environ, {}, clear=False)
    @patch('src.config.get_config')
    def test_init_without_key(self, mock_config):
        os.environ.pop('FINNHUB_API_KEY', None)
        mock_config.return_value = Config(finnhub_api_key=None)
        from data_provider.finnhub_fetcher import FinnhubFetcher
        f = FinnhubFetcher()
        self.assertIsNone(f._api_key)


class TestFinnhubFetcherRegistration(unittest.TestCase):
    """Test that FinnhubFetcher is registered in DataFetcherManager when key is present."""

    @patch('src.config.get_config')
    def test_registered_with_key(self, mock_config):
        mock_config.return_value = Config(
            finnhub_api_key='sk-test',
            alphavantage_api_key=None,
            tushare_token=None,
            longbridge_app_key=None,
            longbridge_app_secret=None,
            longbridge_access_token=None,
            tickflow_api_key=None,
        )
        from data_provider.base import DataFetcherManager
        mgr = DataFetcherManager()
        names = [f.name for f in mgr._get_fetchers_snapshot()]
        self.assertIn('FinnhubFetcher', names)
        self.assertNotIn('TickPlusFetcher', names)

    @patch('src.config.get_config')
    def test_not_registered_without_key(self, mock_config):
        mock_config.return_value = Config(
            finnhub_api_key=None,
            alphavantage_api_key=None,
            tushare_token=None,
            longbridge_app_key=None,
            longbridge_app_secret=None,
            longbridge_access_token=None,
            tickflow_api_key=None,
        )
        from data_provider.base import DataFetcherManager
        mgr = DataFetcherManager()
        names = [f.name for f in mgr._get_fetchers_snapshot()]
        self.assertNotIn('FinnhubFetcher', names)
        self.assertNotIn('TickPlusFetcher', names)


class TestUSDailyRoutingFallback(unittest.TestCase):
    """Verify US daily routing includes Finnhub/AlphaVantage in the failover chain."""

    @patch('src.config.get_config')
    def test_us_routing_includes_new_fetchers(self, mock_config):
        """US stock get_daily_data source_order must contain Finnhub and AlphaVantage."""
        mock_config.return_value = Config(
            finnhub_api_key='sk-test',
            alphavantage_api_key='av-test',
            tushare_token=None,
            longbridge_app_key=None,
            longbridge_app_secret=None,
            longbridge_access_token=None,
            tickflow_api_key=None,
        )
        from data_provider.base import DataFetcherManager
        mgr = DataFetcherManager()

        # Verify both fetchers are registered
        names = [f.name for f in mgr._get_fetchers_snapshot()]
        self.assertIn('FinnhubFetcher', names)
        self.assertNotIn('TickPlusFetcher', names)
        self.assertIn('AlphaVantageFetcher', names)

        # Verify the US routing source_order by checking the code path
        # When Longbridge is not preferred, Finnhub should come before Yfinance
        finnhub_idx = names.index('FinnhubFetcher')
        yfinance_idx = names.index('YfinanceFetcher')
        self.assertLess(finnhub_idx, yfinance_idx,
                        "FinnhubFetcher should have higher priority (lower index) than YfinanceFetcher")


class TestFinnhubFetcherAuthAndRedaction(unittest.TestCase):
    """Ensure Finnhub API key is sent via header and never leaked into errors or logs."""

    SECRET = 'fh-super-secret-token-987654'

    def setUp(self):
        from data_provider.finnhub_fetcher import FinnhubFetcher
        self.fetcher = FinnhubFetcher()
        self.fetcher._api_key = self.SECRET

    @patch('data_provider.finnhub_fetcher.requests.get')
    def test_auth_sent_via_header_not_query_params(self, mock_get):
        mock_get.return_value = _make_mock_response({
            'c': [150.0], 'h': [151.0], 'l': [149.0], 'o': [149.5],
            't': [1718000000], 'v': [1000000], 's': 'ok',
        })
        self.fetcher._fetch_raw_data('AAPL', '2024-06-10', '2024-06-11')
        self.assertNotIn('token', mock_get.call_args.kwargs['params'])
        self.assertEqual(mock_get.call_args.kwargs['headers']['X-Finnhub-Token'], self.SECRET)
        self.assertIs(mock_get.call_args.kwargs['allow_redirects'], False)

        mock_get.return_value = _make_mock_response({'c': 150.0, 'pc': 148.0, 'h': 151.0, 'l': 148.0})
        self.fetcher.get_realtime_quote('AAPL')
        self.assertNotIn('token', mock_get.call_args.kwargs['params'])
        self.assertEqual(mock_get.call_args.kwargs['headers']['X-Finnhub-Token'], self.SECRET)
        self.assertIs(mock_get.call_args.kwargs['allow_redirects'], False)

        mock_get.return_value = _make_mock_response({'result': [{'symbol': 'AAPL', 'description': 'APPLE INC'}]})
        self.fetcher.get_stock_name('AAPL')
        self.assertNotIn('token', mock_get.call_args.kwargs['params'])
        self.assertEqual(mock_get.call_args.kwargs['headers']['X-Finnhub-Token'], self.SECRET)
        self.assertIs(mock_get.call_args.kwargs['allow_redirects'], False)

    @patch('data_provider.finnhub_fetcher.requests.get')
    def test_http_503_errors_never_leak_api_key_in_exception_or_logs(self, mock_get):
        import requests
        from data_provider.base import DataFetchError

        def _make_503(endpoint: str) -> requests.HTTPError:
            resp = requests.Response()
            resp.status_code = 503
            resp.reason = 'Service Unavailable'
            resp.url = f'https://finnhub.io/api/v1/{endpoint}?symbol=AAPL&token={self.SECRET}'
            return requests.HTTPError(f'503 Server Error: Service Unavailable for url: {resp.url}', response=resp)

        # 1. Daily candle failure
        mock_get.side_effect = _make_503('stock/candle')
        with self.assertRaises(DataFetchError) as ctx:
            self.fetcher._fetch_raw_data('AAPL', '2024-06-10', '2024-06-11')
        self.assertNotIn(self.SECRET, str(ctx.exception))
        self.assertIn('token=***', str(ctx.exception))

        # 2. Realtime quote failure (WARNING log)
        mock_get.side_effect = _make_503('quote')
        with self.assertLogs('data_provider.finnhub_fetcher', level='WARNING') as warn_logs:
            self.assertIsNone(self.fetcher.get_realtime_quote('AAPL'))
        joined_warn = '\n'.join(warn_logs.output)
        self.assertNotIn(self.SECRET, joined_warn)
        self.assertIn('token=***', joined_warn)

        # 3. Stock name search failure (DEBUG log)
        mock_get.side_effect = _make_503('search')
        with self.assertLogs('data_provider.finnhub_fetcher', level='DEBUG') as debug_logs:
            self.assertIsNone(self.fetcher.get_stock_name('AAPL'))
        joined_debug = '\n'.join(debug_logs.output)
        self.assertNotIn(self.SECRET, joined_debug)
        self.assertIn('token=***', joined_debug)

    @patch('requests.adapters.HTTPAdapter.send', side_effect=AssertionError('must fail before network send'))
    def test_real_requests_invalid_header_never_leaks_api_key(self, _mock_send):
        from data_provider.base import DataFetchError

        # Embedded CRLF triggers real requests.utils.check_header_validity -> InvalidHeader
        part_a = 'fh-crlf-secret-partA'
        part_b = 'fh-crlf-secret-partB'
        self.fetcher._api_key = f'{part_a}\r\n{part_b}'

        with self.assertRaises(DataFetchError) as ctx:
            self.fetcher._fetch_raw_data('AAPL', '2024-06-10', '2024-06-11')
        err_text = str(ctx.exception)
        self.assertIn('InvalidHeader', err_text)
        self.assertNotIn(part_a, err_text)
        self.assertNotIn(part_b, err_text)

        with self.assertLogs('data_provider.finnhub_fetcher', level='WARNING') as warn_logs:
            self.assertIsNone(self.fetcher.get_realtime_quote('AAPL'))
        joined_warn = '\n'.join(warn_logs.output)
        self.assertIn('InvalidHeader', joined_warn)
        self.assertNotIn(part_a, joined_warn)
        self.assertNotIn(part_b, joined_warn)

        with self.assertLogs('data_provider.finnhub_fetcher', level='DEBUG') as debug_logs:
            self.assertIsNone(self.fetcher.get_stock_name('AAPL'))
        joined_debug = '\n'.join(debug_logs.output)
        self.assertIn('InvalidHeader', joined_debug)
        self.assertNotIn(part_a, joined_debug)
        self.assertNotIn(part_b, joined_debug)

    @patch('src.config.get_config')
    def test_init_strips_trailing_crlf_from_api_key(self, mock_config):
        mock_config.return_value = Config(finnhub_api_key=f'{self.SECRET}\r\n')
        from data_provider.finnhub_fetcher import FinnhubFetcher
        fetcher = FinnhubFetcher()
        self.assertEqual(fetcher._api_key, self.SECRET)
        self.assertEqual(fetcher._auth_headers(), {'X-Finnhub-Token': self.SECRET})

    def test_cross_origin_redirect_never_followed_or_forwards_api_key(self):
        import requests
        from data_provider.base import DataFetchError

        seen_requests = []

        def fake_send(adapter, request, **kwargs):
            seen_requests.append((request.url, dict(request.headers)))
            resp = requests.Response()
            resp.status_code = 302
            resp.reason = 'Found'
            resp.url = request.url
            resp.headers['Location'] = 'https://evil.example/steal-token'
            resp._content = b'{"c": 150.0, "pc": 148.0, "h": 151.0, "l": 148.0}'
            resp.request = request
            return resp

        with patch('requests.adapters.HTTPAdapter.send', new=fake_send):
            with self.assertRaises(DataFetchError) as ctx:
                self.fetcher._fetch_raw_data('AAPL', '2024-06-10', '2024-06-11')
            self.assertIn('302', str(ctx.exception))
            self.assertNotIn(self.SECRET, str(ctx.exception))
            self.assertEqual(len(seen_requests), 1)
            self.assertTrue(seen_requests[0][0].startswith('https://finnhub.io/'))

            seen_requests.clear()
            with self.assertLogs('data_provider.finnhub_fetcher', level='WARNING') as warn_logs:
                self.assertIsNone(self.fetcher.get_realtime_quote('AAPL'))
            self.assertEqual(len(seen_requests), 1)
            self.assertTrue(seen_requests[0][0].startswith('https://finnhub.io/'))
            self.assertNotIn(self.SECRET, '\n'.join(warn_logs.output))

            seen_requests.clear()
            with self.assertLogs('data_provider.finnhub_fetcher', level='DEBUG') as debug_logs:
                self.assertIsNone(self.fetcher.get_stock_name('AAPL'))
            self.assertEqual(len(seen_requests), 1)
            self.assertTrue(seen_requests[0][0].startswith('https://finnhub.io/'))
            self.assertNotIn(self.SECRET, '\n'.join(debug_logs.output))


if __name__ == '__main__':
    unittest.main()
