# -*- coding: utf-8 -*-
"""
Issue #234 盘中实时技术指标的单元测试。

覆盖范围：
- _augment_historical_with_realtime：追加/更新逻辑和防护条件
- _compute_ma_status：均线排列文案
- _enhance_context：使用 realtime + trend_result 覆盖 today
"""

import os
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd
from requests import Response

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))


from data_provider.realtime_types import UnifiedRealtimeQuote, RealtimeSource
from data_provider.akshare_fetcher import AkshareFetcher, _hk_realtime_cache
from data_provider.base import DataFetcherManager
from data_provider.yfinance_fetcher import YfinanceFetcher
from src.analyzer import GeminiAnalyzer
from src.core.trading_calendar import build_market_phase_context
from src.services.analysis_context_builder import AnalysisContextBuilder, PipelineAnalysisArtifacts
from src.stock_analyzer import StockTrendAnalyzer, TrendAnalysisResult, TrendStatus
from src.core.pipeline import StockAnalysisPipeline


def _make_realtime_quote(
    price: float = 15.72,
    open_price: float = 15.62,
    high: float = 16.29,
    low: float = 15.55,
    volume: int = 13995600,
    amount: float = None,
    change_pct: float = 0.96,
    **overrides,
) -> UnifiedRealtimeQuote:
    return UnifiedRealtimeQuote(
        code="600519",
        name="贵州茅台",
        source=RealtimeSource.TENCENT,
        price=price,
        open_price=open_price,
        high=high,
        low=low,
        volume=volume,
        amount=amount,
        change_pct=change_pct,
        **overrides,
    )


def _make_historical_df(days: int = 25, last_date: date = None) -> pd.DataFrame:
    """构造历史 OHLCV DataFrame。"""
    if last_date is None:
        last_date = date.today() - timedelta(days=1)
    dates = [last_date - timedelta(days=i) for i in range(days - 1, -1, -1)]
    base = 100.0
    data = []
    for i, d in enumerate(dates):
        close = base + i * 0.5
        data.append({
            "code": "600519",
            "date": d,
            "open": close - 0.2,
            "high": close + 0.3,
            "low": close - 0.3,
            "close": close,
            "volume": 1000000 + i * 10000,
            "amount": close * (1000000 + i * 10000),
            "pct_chg": 0.5,
            "ma5": close,
            "ma10": close - 0.1,
            "ma20": close - 0.2,
            "volume_ratio": 1.0,
        })
    return pd.DataFrame(data)


class _HistoryBackedFastInfo:
    """Model yfinance FastInfo properties backed by its daily history."""

    def __init__(self, history: pd.DataFrame) -> None:
        self._today = history.iloc[-1]
        self._previous = history.iloc[-2]
        self.marketCap = None

    @property
    def lastPrice(self):
        return self._today["Close"]

    @property
    def previousClose(self):
        return self._previous["Close"]

    @property
    def open(self):
        return self._today["Open"]

    @property
    def dayHigh(self):
        return self._today["High"]

    @property
    def dayLow(self):
        return self._today["Low"]

    @property
    def lastVolume(self):
        return self._today["Volume"]


def _make_yfinance_history(previous_date: str, previous: dict, today_date: str, today: dict) -> pd.DataFrame:
    return pd.DataFrame(
        [previous, today],
        index=pd.DatetimeIndex([previous_date, today_date], tz="Asia/Seoul"),
    )


class TestAugmentHistoricalWithRealtime(unittest.TestCase):
    """_augment_historical_with_realtime 的测试。"""

    def setUp(self) -> None:
        self._db_path = os.path.join(
            os.path.dirname(__file__), "..", "data", "test_issue234.db"
        )
        os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
        with patch.dict(os.environ, {"DATABASE_PATH": self._db_path}):
            from src.config import Config
            Config._instance = None
            self.config = Config._load_from_env()
        self.pipeline = StockAnalysisPipeline(config=self.config)

    def test_returns_unchanged_when_realtime_none(self) -> None:
        df = _make_historical_df()
        result = self.pipeline._augment_historical_with_realtime(df, None, "600519")
        self.assertIs(result, df)
        self.assertEqual(len(result), len(df))

    def test_returns_unchanged_when_price_invalid(self) -> None:
        df = _make_historical_df()
        quote = _make_realtime_quote(price=0)
        result = self.pipeline._augment_historical_with_realtime(df, quote, "600519")
        self.assertEqual(len(result), len(df))
        quote2 = MagicMock()
        quote2.price = None
        result2 = self.pipeline._augment_historical_with_realtime(df, quote2, "600519")
        self.assertEqual(len(result2), len(df))

    def test_returns_unchanged_when_df_empty(self) -> None:
        df = pd.DataFrame()
        quote = _make_realtime_quote()
        result = self.pipeline._augment_historical_with_realtime(df, quote, "600519")
        self.assertTrue(result.empty)

    def test_returns_unchanged_when_df_missing_close(self) -> None:
        df = pd.DataFrame({"date": [date.today()], "open": [100]})
        quote = _make_realtime_quote()
        result = self.pipeline._augment_historical_with_realtime(df, quote, "600519")
        self.assertEqual(len(result), 1)
        self.assertNotIn("close", result.columns)

    @patch("src.core.pipeline.get_market_now")
    @patch("src.core.pipeline.is_market_open", return_value=True)
    @patch("src.core.pipeline.get_market_for_stock", return_value="cn")
    def test_appends_row_when_last_date_before_today(
        self, _mock_market, _mock_open, mock_now
    ) -> None:
        today = date.today()
        # 固定市场时钟为 UTC 当日，使 pipeline 的 market_today 等于 date.today()，
        # 不受 get_market_now 通常使用的市场时区影响（例如 CST=UTC+8）。
        mock_now.return_value = datetime(
            today.year, today.month, today.day, 10, 0, tzinfo=timezone.utc
        )
        df = _make_historical_df(last_date=today - timedelta(days=1))
        quote = _make_realtime_quote(price=15.72)
        result = self.pipeline._augment_historical_with_realtime(df, quote, "600519")
        self.assertEqual(len(result), len(df) + 1)
        last = result.iloc[-1]
        self.assertEqual(last["close"], 15.72)
        self.assertEqual(last["date"], today)

    @patch("src.core.pipeline.get_market_now")
    @patch("src.core.pipeline.is_market_open", return_value=True)
    @patch("src.core.pipeline.get_market_for_stock", return_value="cn")
    def test_updates_last_row_when_last_date_is_today(
        self, _mock_market, _mock_open, mock_now
    ) -> None:
        today = date.today()
        # 固定市场时钟为当日，使 last_date >= market_today，从而更新最后一行而不是追加。
        # 这可以避免 CI 在 CST 收盘后运行时出现日期边界偏移。
        mock_now.return_value = datetime(
            today.year, today.month, today.day, 10, 0, tzinfo=timezone.utc
        )
        df = _make_historical_df(last_date=today, days=25)
        df.loc[df.index[-1], "date"] = today
        quote = _make_realtime_quote(price=16.0)
        result = self.pipeline._augment_historical_with_realtime(df, quote, "600519")
        self.assertEqual(len(result), len(df))
        self.assertEqual(result.iloc[-1]["close"], 16.0)


class TestComputeMaStatus(unittest.TestCase):
    """_compute_ma_status 的测试。"""

    def test_bullish_alignment(self) -> None:
        status = StockAnalysisPipeline._compute_ma_status(11, 10, 9.5, 9)
        self.assertIn("多头", status)

    def test_bearish_alignment(self) -> None:
        status = StockAnalysisPipeline._compute_ma_status(8, 9, 9.5, 10)
        self.assertIn("空头", status)

    def test_consolidation(self) -> None:
        status = StockAnalysisPipeline._compute_ma_status(10, 10, 10, 10)
        self.assertIn("震荡", status)


class TestTencentEfinanceVolumeNormalization(unittest.TestCase):
    def setUp(self) -> None:
        self.pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        self.pipeline.config = SimpleNamespace()
        self.pipeline.search_service = None
        self.trend = TrendAnalysisResult(code="600408", ma5=3.8)
        self.quote = UnifiedRealtimeQuote(
            code="600408",
            source=RealtimeSource.TENCENT,
            price=3.8,
            volume=114_302_600,
            provider_timestamp="2026-12-04T15:00:00+08:00",
        )

    def test_previous_session_volume_ratio_with_lots_or_shares(self) -> None:
        for phase_name, day, hour in (
            ("intraday", 4, 14),
            ("postmarket", 4, 16),
            ("non_trading", 5, 12),
        ):
            now = datetime(2026, 12, day, hour, tzinfo=ZoneInfo("Asia/Shanghai"))
            trading_day = phase_name != "non_trading"
            phase = {
                "phase": phase_name,
                "is_trading_day": trading_day,
                "session_date": now.date().isoformat(),
            }
            for source, volume in (
                ("EfinanceFetcher", 1_368_966),
                ("TushareFetcher", 136_896_600),
            ):
                with self.subTest(phase=phase_name, source=source):
                    previous_session = {
                        "date": "2026-12-03",
                        "data_source": source,
                        "close": 3.92,
                        "volume": volume,
                    }
                    other_bar = {
                        "date": "2026-12-02" if trading_day else "2026-12-04",
                        "data_source": "EfinanceFetcher",
                        "close": 3.8,
                        "volume": 1_143_026,
                    }
                    latest, previous = (
                        (previous_session, other_bar) if trading_day else (other_bar, previous_session)
                    )
                    if phase_name == "intraday":
                        self.quote.provider_timestamp = "2026-12-04T13:59:00+08:00"
                    else:
                        self.quote.provider_timestamp = "2026-12-04T15:00:00+08:00"
                    context = {
                        "code": "600408",
                        "date": latest["date"],
                        "today": latest,
                        "yesterday": previous,
                    }
                    with patch("src.core.pipeline.get_market_now", return_value=now):
                        enhanced = self.pipeline._enhance_context(
                            context, self.quote, None, self.trend,
                            fundamental_context={}, market_phase_context=phase,
                        )

                    self.assertEqual(enhanced["yesterday"], previous_session)
                    self.assertEqual(enhanced["today"]["volume"], 114_302_600)
                    self.assertEqual(enhanced["volume_change_ratio"], 0.83)

    def test_tencent_adapter_date_selects_the_previous_session(self) -> None:
        fields = [""] * 88
        for index, value in {
            1: "sample", 2: "600408", 3: "3.8", 4: "3.9", 5: "3.9", 6: "1200000",
            30: "20261204135900", 33: "3.9", 34: "3.7", 35: "3.8/1200000/456000000",
            36: "1200000", 37: "45600",
        }.items():
            fields[index] = value
        response = Response()
        response.status_code = 200
        response._content = f'v_sh600408="{"~".join(fields)}";'.encode("gbk")
        with patch("data_provider.akshare_fetcher.requests.get", return_value=response):
            quote = AkshareFetcher(sleep_min=0, sleep_max=0)._get_stock_realtime_quote_tencent("600408")
        self.assertEqual(quote.provider_timestamp, "2026-12-04T13:59:00+08:00")

        now = datetime(2026, 12, 4, 14, tzinfo=ZoneInfo("Asia/Shanghai"))
        phase = {"phase": "intraday", "is_trading_day": True, "session_date": "2026-12-04"}
        context = {
            "code": "600408",
            "today": {"date": "2026-12-03", "close": 3.9, "volume": 100000, "data_source": "EfinanceFetcher"},
            "yesterday": {"date": "2026-12-02", "close": 4.0, "volume": 1500000, "data_source": "EfinanceFetcher"},
        }
        with patch("src.core.pipeline.get_market_now", return_value=now):
            enhanced = self.pipeline._enhance_context(
                context, quote, None, self.trend, fundamental_context={}, market_phase_context=phase,
            )
            quote.provider_timestamp = None
            without_date = self.pipeline._enhance_context(
                context, quote, None, self.trend, fundamental_context={}, market_phase_context=phase,
            )
        self.assertEqual(enhanced["yesterday"]["date"], "2026-12-03")
        self.assertEqual(enhanced["volume_change_ratio"], 12.0)
        self.assertNotIn("volume_change_ratio", without_date)

    def test_realtime_trend_overlay_compares_history_in_shares(self) -> None:
        frame = _make_historical_df(last_date=date(2026, 12, 3))
        frame["volume"] = 1_368_966
        frame["data_source"] = "EfinanceFetcher"
        frame.loc[frame.index[-1], ["volume", "data_source"]] = [136_896_600, "TushareFetcher"]
        frame["amount"] = 0
        for idx, volume in zip(frame.index[-3:-1], (1_368_966, 136_896_600)):
            frame.loc[idx, ["volume", "data_source", "low", "high", "amount"]] = [
                volume, "AkshareFetcher", 9, 11, 1_368_966_000,
            ]
        now = datetime(2026, 12, 4, 14, tzinfo=ZoneInfo("Asia/Shanghai"))

        with patch("src.core.pipeline.get_market_now", return_value=now), patch(
            "src.core.pipeline.is_market_open", return_value=True
        ):
            result = self.pipeline._augment_historical_with_realtime(frame, self.quote, "600408")
            ambiguous = frame.copy()
            ambiguous.loc[ambiguous.index[-2], "amount"] = 0
            without_volume = self.pipeline._augment_historical_with_realtime(ambiguous, self.quote, "600408")

        self.assertEqual(list(result["volume"].tail(6)), [136_896_600] * 5 + [114_302_600])
        self.assertEqual(frame.iloc[0]["volume"], 1_368_966)
        self.assertEqual(without_volume["volume"].sum(), 0)
        self.assertEqual(without_volume.iloc[-1]["close"], self.quote.price)
        trend = StockTrendAnalyzer().analyze(without_volume, "600408")
        self.assertIsNone(trend.volume_ratio_5d)
        self.assertNotIn("缩量", trend.volume_trend)
        self.assertIsNone(trend.quant_factors["vwap_20"])
        self.assertIsNone(trend.quant_factors["obv"])


class TestEnhanceContextRealtimeOverride(unittest.TestCase):
    """_enhance_context 使用实时行情和趋势结果覆盖 today 的测试。"""

    def setUp(self) -> None:
        self._db_path = os.path.join(
            os.path.dirname(__file__), "..", "data", "test_issue234.db"
        )
        os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
        with patch.dict(os.environ, {"DATABASE_PATH": self._db_path}):
            from src.config import Config
            Config._instance = None
            self.config = Config._load_from_env()
        self.pipeline = StockAnalysisPipeline(config=self.config)

    @patch("src.core.pipeline.get_market_now")
    @patch("src.core.pipeline.get_market_for_stock", return_value="cn")
    def test_today_overridden_when_realtime_and_trend_exist(
        self, _mock_market, mock_now
    ) -> None:
        today = date.today()
        # 固定市场时钟，使 _enhance_context 设置 enhanced['date'] == date.today().isoformat()，
        # 不受 get_market_now 通常使用的市场时区影响（例如 CST=UTC+8）。
        mock_now.return_value = datetime(
            today.year, today.month, today.day, 10, 0, tzinfo=timezone.utc
        )
        context = {
            "code": "600519",
            "date": (today - timedelta(days=1)).isoformat(),
            "today": {"close": 15.0, "ma5": 14.8, "ma10": 14.5},
            "yesterday": {"close": 14.5, "volume": 1000000},
        }
        quote = _make_realtime_quote(price=15.72, volume=2000000)
        trend = TrendAnalysisResult(
            code="600519",
            trend_status=TrendStatus.BULL,
            ma5=15.5,
            ma10=15.2,
            ma20=14.9,
        )
        enhanced = self.pipeline._enhance_context(
            context, quote, None, trend, "贵州茅台"
        )
        self.assertEqual(enhanced["today"]["close"], 15.72)
        self.assertEqual(enhanced["today"]["ma5"], 15.5)
        self.assertEqual(enhanced["today"]["ma10"], 15.2)
        self.assertEqual(enhanced["today"]["ma20"], 14.9)
        self.assertIn("多头", enhanced["ma_status"])
        self.assertEqual(enhanced["date"], today.isoformat())
        self.assertEqual(enhanced["today"]["date"], today.isoformat())
        self.assertEqual(enhanced["today"]["data_source"], "realtime:tencent")
        self.assertEqual(enhanced["today"]["realtime_source"], "tencent")
        self.assertIn("price_change_ratio", enhanced)
        self.assertNotIn("volume_change_ratio", enhanced)

    @patch("src.core.pipeline.get_market_now")
    @patch("src.core.pipeline.get_market_for_stock", return_value="cn")
    def test_tencent_688691_volume_change_ratio_uses_normalized_share_volume(
        self, _mock_market, mock_now
    ) -> None:
        today = date.today()
        mock_now.return_value = datetime(
            today.year, today.month, today.day, 10, 0, tzinfo=timezone.utc
        )
        context = {
            "code": "688691",
            "date": (today - timedelta(days=1)).isoformat(),
            "today": {
                "close": 128.46,
                "volume": 19512753,
                "amount": 2487341983,
                "date": today.isoformat(),
                "dataSource": "AkshareFetcher",
            },
            "yesterday": {
                "close": 128.46, "volume": 19512753, "amount": 2487341983,
                "low": 125.0, "high": 130.0, "data_source": "AkshareFetcher",
                "date": (today - timedelta(days=1)).isoformat(),
            },
        }
        quote = UnifiedRealtimeQuote(
            code="688691",
            name="灿芯股份",
            source=RealtimeSource.TENCENT,
            price=122.70,
            open_price=120.09,
            high=125.96,
            low=116.20,
            volume=10931723,
            amount=1327404280,
            change_pct=3.40,
            provider_timestamp=mock_now.return_value.isoformat(),
        )
        trend = TrendAnalysisResult(
            code="688691",
            trend_status=TrendStatus.BULL,
            ma5=120.014,
            ma10=119.425,
            ma20=115.8305,
        )

        enhanced = self.pipeline._enhance_context(
            context, quote, None, trend, "灿芯股份"
        )

        self.assertEqual(enhanced["today"]["volume"], 10931723)
        self.assertEqual(enhanced["today"]["amount"], 1327404280)
        self.assertEqual(enhanced["volume_change_ratio"], 0.56)
        self.assertEqual(enhanced["today"]["date"], today.isoformat())
        self.assertEqual(enhanced["today"]["data_source"], "realtime:tencent")
        self.assertEqual(enhanced["today"]["realtime_source"], "tencent")
        self.assertNotIn("dataSource", enhanced["today"])

    @patch("src.core.pipeline.get_market_now")
    @patch("src.core.pipeline.get_market_for_stock", return_value="cn")
    def test_realtime_metadata_and_partial_estimated_fields_are_propagated(
        self, _mock_market, mock_now
    ) -> None:
        today = date.today()
        mock_now.return_value = datetime(
            today.year, today.month, today.day, 10, 0, tzinfo=timezone.utc
        )
        context = {
            "code": "600519",
            "date": (today - timedelta(days=1)).isoformat(),
            "today": {
                "close": 15.0,
                "amount": 999999,
                "date": (today - timedelta(days=1)).isoformat(),
                "dataSource": "AkshareFetcher",
            },
            "yesterday": {"close": 14.5, "volume": 1000000},
        }
        quote = _make_realtime_quote(
            price=15.72,
            amount=None,
            fetched_at="2026-05-31T10:00:05+00:00",
            provider_timestamp="2026-05-31T10:00:00+00:00",
            is_stale=False,
            stale_seconds=5,
            fallback_from="efinance",
        )
        trend = TrendAnalysisResult(
            code="600519",
            trend_status=TrendStatus.BULL,
            ma5=15.5,
            ma10=15.2,
            ma20=14.9,
        )

        enhanced = self.pipeline._enhance_context(
            context,
            quote,
            None,
            trend,
            "贵州茅台",
            market_phase_context={"is_partial_bar": True},
        )

        self.assertEqual(enhanced["realtime"]["source"], "tencent")
        self.assertEqual(enhanced["realtime"]["fetched_at"], "2026-05-31T10:00:05+00:00")
        self.assertEqual(enhanced["realtime"]["provider_timestamp"], "2026-05-31T10:00:00+00:00")
        self.assertIs(enhanced["realtime"]["is_stale"], False)
        self.assertEqual(enhanced["realtime"]["stale_seconds"], 5)
        self.assertEqual(enhanced["realtime"]["fallback_from"], "efinance")
        self.assertTrue(enhanced["today"]["is_partial_bar"])
        self.assertTrue(enhanced["today"]["is_estimated"])
        self.assertEqual(
            enhanced["today"]["estimated_fields"],
            ["close", "open", "high", "low", "ma5", "ma10", "ma20", "volume", "pct_chg"],
        )
        self.assertEqual(enhanced["today"]["fetched_at"], "2026-05-31T10:00:05+00:00")
        self.assertEqual(enhanced["today"]["provider_timestamp"], "2026-05-31T10:00:00+00:00")
        self.assertEqual(enhanced["today"]["fallback_from"], "efinance")
        self.assertNotIn("amount", enhanced["today"])
        self.assertNotIn("dataSource", enhanced["today"])

    @patch("src.core.pipeline.get_market_now")
    @patch("src.core.pipeline.get_market_for_stock", return_value="cn")
    def test_realtime_today_does_not_backfill_historical_amount_or_source(
        self, _mock_market, mock_now
    ) -> None:
        today = date.today()
        mock_now.return_value = datetime(
            today.year, today.month, today.day, 10, 0, tzinfo=timezone.utc
        )
        context = {
            "code": "600519",
            "date": (today - timedelta(days=1)).isoformat(),
            "today": {
                "close": 15.0,
                "amount": 999999,
                "date": (today - timedelta(days=1)).isoformat(),
                "dataSource": "AkshareFetcher",
                "code": "600519",
            },
            "yesterday": {"close": 14.5, "volume": 1000000},
        }
        quote = _make_realtime_quote(price=15.72, amount=None)
        trend = TrendAnalysisResult(
            code="600519",
            trend_status=TrendStatus.BULL,
            ma5=15.5,
            ma10=15.2,
            ma20=14.9,
        )

        enhanced = self.pipeline._enhance_context(
            context, quote, None, trend, "贵州茅台"
        )

        self.assertNotIn("amount", enhanced["today"])
        self.assertNotIn("dataSource", enhanced["today"])
        self.assertEqual(enhanced["today"]["date"], today.isoformat())
        self.assertEqual(enhanced["today"]["data_source"], "realtime:tencent")
        self.assertEqual(enhanced["today"]["code"], "600519")

    def test_enhance_context_injects_runtime_news_window_days(self) -> None:
        context = {"code": "600519", "today": {"close": 15.0}}
        enhanced = self.pipeline._enhance_context(
            context, None, None, None, "贵州茅台"
        )
        self.assertEqual(
            enhanced["news_window_days"],
            self.pipeline.search_service.news_window_days,
        )

    def test_today_not_overridden_when_trend_missing(self) -> None:
        context = {"code": "600519", "today": {"close": 15.0}}
        quote = _make_realtime_quote(price=15.72)
        enhanced = self.pipeline._enhance_context(
            context, quote, None, None, "贵州茅台"
        )
        self.assertEqual(enhanced["today"]["close"], 15.0)

    def test_today_not_overridden_when_realtime_missing(self) -> None:
        context = {"code": "600519", "today": {"close": 15.0}}
        trend = TrendAnalysisResult(code="600519", ma5=15.0, ma10=14.8, ma20=14.5)
        enhanced = self.pipeline._enhance_context(
            context, None, None, trend, "贵州茅台"
        )
        self.assertEqual(enhanced["today"]["close"], 15.0)

    def test_today_not_overridden_when_trend_ma_zero(self) -> None:
        """StockTrendAnalyzer 因数据不足提前返回 ma5=0.0 时，不应覆盖 today。"""
        context = {"code": "600519", "today": {"close": 15.0, "ma5": 14.8}}
        quote = _make_realtime_quote(price=15.72)
        trend = TrendAnalysisResult(code="600519")  # 默认 ma5=ma10=ma20=0.0
        enhanced = self.pipeline._enhance_context(
            context, quote, None, trend, "贵州茅台"
        )
        self.assertEqual(enhanced["today"]["close"], 15.0)
        self.assertEqual(enhanced["today"]["ma5"], 14.8)

    @staticmethod
    def _kr_005930_context(today_date: str = "2026-11-12", yesterday_date: str = "2026-11-11") -> dict:
        return {
            "code": "005930.KS",
            "date": today_date,
            "today": {
                "date": today_date,
                "open": 208500.0,
                "high": 214000.0,
                "low": 206000.0,
                "close": 208000.0,
                "volume": 19721557.0,
            },
            "yesterday": {
                "date": yesterday_date,
                "open": 197100.0,
                "high": 206500.0,
                "low": 196300.0,
                "close": 206000.0,
                "volume": 16238236.0,
            },
        }

    @staticmethod
    def _kr_005930_trend() -> TrendAnalysisResult:
        trend = TrendAnalysisResult(code="005930.KS")
        trend.ma5, trend.ma10, trend.ma20 = 202110.0, 206725.0, 214212.5
        return trend

    @staticmethod
    def _kr_005930_quote(**overrides) -> UnifiedRealtimeQuote:
        payload = {
            "code": "005930.KS",
            "name": "SamsungElec",
            "source": RealtimeSource.FALLBACK,
            "price": 207750.0,
            "change_pct": -0.12,
            "pre_close": 208000.0,
            "open_price": 214000.0,
            "high": 216000.0,
            "low": 205500.0,
            "volume": 8796683,
            "amount": None,
            "provider_timestamp": "2026-11-13T14:28:00+09:00",
        }
        payload.update(overrides)
        return UnifiedRealtimeQuote(**payload)

    def test_intraday_shifts_stored_today_to_yesterday_and_updates_market_snapshot(self) -> None:
        now = datetime(2026, 11, 13, 14, 28, tzinfo=ZoneInfo("Asia/Seoul"))
        phase = build_market_phase_context(market="kr", current_time=now).to_dict()
        stored_context = self._kr_005930_context()
        quote = self._kr_005930_quote()
        trend = self._kr_005930_trend()

        with patch("src.core.pipeline.get_market_now", return_value=now):
            enhanced = self.pipeline._enhance_context(
                stored_context,
                quote,
                None,
                trend,
                stock_name="SamsungElec",
                fundamental_context={"status": "not_supported"},
                market_phase_context=phase,
            )

        self.assertEqual(enhanced["yesterday"]["date"], "2026-11-12")
        self.assertEqual(enhanced["yesterday"]["close"], 208000.0)
        self.assertEqual(enhanced["price_change_ratio"], -0.12)
        self.assertEqual(enhanced["volume_change_ratio"], 0.45)

        snapshot = GeminiAnalyzer.__new__(GeminiAnalyzer)._build_market_snapshot(enhanced)
        self.assertEqual(snapshot["prev_close"], "208000.00")
        self.assertEqual(snapshot["change_amount"], "-250.00")
        self.assertEqual(snapshot["amplitude"], "5.05%")

    def test_yfinance_kr_quote_date_reaches_pipeline_through_manager(self) -> None:
        now = datetime(2026, 11, 13, 14, 28, tzinfo=ZoneInfo("Asia/Seoul"))
        phase = build_market_phase_context(market="kr", current_time=now).to_dict()
        ticker = MagicMock()
        history = _make_yfinance_history(
            "2026-11-12",
            {"Open": 208500.0, "High": 214000.0, "Low": 206000.0, "Close": 208000.0, "Volume": 19721557},
            "2026-11-13",
            {"Open": 214000.0, "High": 216000.0, "Low": 205500.0, "Close": 207750.0, "Volume": 8796683},
        )
        # FastInfo properties in yfinance are derived from the same daily
        # history response; do not model them as an independent payload.
        ticker.fast_info = _HistoryBackedFastInfo(history)
        ticker.history.return_value = history
        ticker.info = {
            "shortName": "SamsungElec",
            "currency": "KRW",
            # An unrelated info response must not determine the quote date.
            "regularMarketPrice": 208000.0,
            "regularMarketTime": int(datetime(2026, 11, 12, tzinfo=timezone.utc).timestamp()),
        }
        config = SimpleNamespace(enable_realtime_quote=True, realtime_cache_ttl=600)

        with (
            patch("yfinance.Ticker", return_value=ticker),
            patch("src.config.get_config", return_value=config),
            patch.object(DataFetcherManager, "_utc_now_iso", return_value=now.isoformat()),
        ):
            manager = DataFetcherManager(fetchers=[YfinanceFetcher()])
            quote = manager.get_realtime_quote("005930.KS")

        self.assertIsNotNone(quote)
        self.assertEqual(quote.price, 207750.0)
        self.assertEqual(quote.volume, 8796683)
        self.assertIsNone(quote.provider_timestamp)
        self.assertEqual(quote.quote_date, "2026-11-13")
        self.assertIsNone(quote.is_stale)
        self.assertIsNone(quote.stale_seconds)

        pack = AnalysisContextBuilder.build(
            PipelineAnalysisArtifacts(
                code="005930.KS",
                stock_name="SamsungElec",
                market="kr",
                phase=phase,
                base_context=self._kr_005930_context(),
                enhanced_context={},
                realtime_quote=quote,
                trend_result=self._kr_005930_trend(),
                chip_data=None,
                fundamental_context={"status": "not_supported"},
                news_context=None,
                news_result_count=None,
                metadata={},
            )
        )
        quote_block = pack.blocks["quote"]
        self.assertEqual(quote_block.status.value, "fallback")
        self.assertEqual(quote_block.items["quote_date"].value, "2026-11-13")
        self.assertNotIn("quote_stale", quote_block.warnings)
        self.assertNotIn("provider_timestamp", quote_block.metadata)

        with patch("src.core.pipeline.get_market_now", return_value=now):
            enhanced = self.pipeline._enhance_context(
                self._kr_005930_context(),
                quote,
                None,
                self._kr_005930_trend(),
                stock_name="SamsungElec",
                fundamental_context={"status": "not_supported"},
                market_phase_context=phase,
            )

        self.assertEqual(enhanced["yesterday"]["date"], "2026-11-12")
        self.assertEqual(enhanced["price_change_ratio"], -0.12)
        self.assertEqual(enhanced["volume_change_ratio"], 0.45)
        self.assertEqual(enhanced["today"]["pct_chg"], -0.12)

    def test_yfinance_recomputes_derived_indicators_after_history_override(self) -> None:
        ticker = MagicMock()
        fast_info_history = _make_yfinance_history(
            "2026-11-11",
            {"Open": 197100.0, "High": 206500.0, "Low": 196300.0, "Close": 206000.0, "Volume": 16238236},
            "2026-11-12",
            {"Open": 208500.0, "High": 214000.0, "Low": 206000.0, "Close": 208000.0, "Volume": 19721557},
        )
        history = _make_yfinance_history(
            "2026-11-12",
            {"Open": 208500.0, "High": 214000.0, "Low": 206000.0, "Close": 208000.0, "Volume": 19721557},
            "2026-11-13",
            {"Open": 214000.0, "High": 216000.0, "Low": 205500.0, "Close": 207750.0, "Volume": 8796683},
        )
        ticker.fast_info = _HistoryBackedFastInfo(fast_info_history)
        ticker.history.return_value = history
        ticker.info = {"shortName": "SamsungElec", "currency": "KRW"}
        config = SimpleNamespace(enable_realtime_quote=True, realtime_cache_ttl=600)

        with (
            patch("yfinance.Ticker", return_value=ticker),
            patch("src.config.get_config", return_value=config),
            patch.object(DataFetcherManager, "_utc_now_iso", return_value="2026-11-13T05:28:00+00:00"),
        ):
            manager = DataFetcherManager(fetchers=[YfinanceFetcher()])
            quote = manager.get_realtime_quote("005930.KS")

        self.assertIsNotNone(quote)
        self.assertEqual(quote.price, 207750.0)
        self.assertEqual(quote.pre_close, 208000.0)
        self.assertEqual(quote.change_amount, -250.0)
        self.assertEqual(quote.change_pct, -0.12)
        self.assertEqual(quote.amplitude, 5.05)
        self.assertFalse(ticker.history.call_args.kwargs["auto_adjust"])

    def test_yfinance_history_override_keeps_unadjusted_previous_close(self) -> None:
        ticker = MagicMock()
        adjusted_history = _make_yfinance_history(
            "2026-11-12",
            {"Open": 95.0, "High": 97.0, "Low": 94.0, "Close": 95.0, "Volume": 1000},
            "2026-11-13",
            {"Open": 96.0, "High": 97.0, "Low": 95.0, "Close": 96.0, "Volume": 1200},
        )
        unadjusted_history = adjusted_history.copy()
        unadjusted_history.loc[
            unadjusted_history.index[0], ["Open", "High", "Low", "Close"]
        ] = [100.0, 102.0, 99.0, 100.0]

        ticker.fast_info = SimpleNamespace(
            lastPrice=96.0,
            previousClose=100.0,
            open=96.0,
            dayHigh=97.0,
            dayLow=95.0,
            lastVolume=1200,
            marketCap=None,
        )
        ticker.history.side_effect = lambda **kwargs: (
            unadjusted_history if kwargs.get("auto_adjust") is False else adjusted_history
        )
        ticker.info = {"shortName": "SamsungElec", "currency": "KRW"}
        config = SimpleNamespace(enable_realtime_quote=True, realtime_cache_ttl=600)

        with (
            patch("yfinance.Ticker", return_value=ticker),
            patch("src.config.get_config", return_value=config),
            patch.object(DataFetcherManager, "_utc_now_iso", return_value="2026-11-13T05:28:00+00:00"),
        ):
            manager = DataFetcherManager(fetchers=[YfinanceFetcher()])
            quote = manager.get_realtime_quote("005930.KS")

        self.assertIsNotNone(quote)
        self.assertEqual(quote.price, 96.0)
        self.assertEqual(quote.pre_close, 100.0)
        self.assertEqual(quote.change_amount, -4.0)
        self.assertEqual(quote.change_pct, -4.0)
        self.assertEqual(quote.quote_date, "2026-11-13")
        self.assertTrue(
            all(call.kwargs["auto_adjust"] is False for call in ticker.history.call_args_list)
        )

    def test_yfinance_stale_history_does_not_use_newer_info_timestamp(self) -> None:
        now = datetime(2026, 11, 13, 14, 28, tzinfo=ZoneInfo("Asia/Seoul"))
        phase = build_market_phase_context(market="kr", current_time=now).to_dict()
        ticker = MagicMock()
        history = _make_yfinance_history(
            "2026-11-11",
            {"Open": 197100.0, "High": 206500.0, "Low": 196300.0, "Close": 206000.0, "Volume": 16238236},
            "2026-11-12",
            {"Open": 208500.0, "High": 214000.0, "Low": 206000.0, "Close": 208000.0, "Volume": 19721557},
        )
        ticker.fast_info = _HistoryBackedFastInfo(history)
        ticker.history.return_value = history
        ticker.info = {
            "shortName": "SamsungElec",
            "currency": "KRW",
            "regularMarketPrice": 207750.0,
            "regularMarketTime": int(now.timestamp()),
        }
        config = SimpleNamespace(enable_realtime_quote=True, realtime_cache_ttl=600)

        with (
            patch("yfinance.Ticker", return_value=ticker),
            patch("src.config.get_config", return_value=config),
            patch.object(DataFetcherManager, "_utc_now_iso", return_value=now.isoformat()),
        ):
            manager = DataFetcherManager(fetchers=[YfinanceFetcher()])
            quote = manager.get_realtime_quote("005930.KS")

        self.assertIsNotNone(quote)
        self.assertEqual(quote.price, 208000.0)
        self.assertEqual(quote.volume, 19721557)
        self.assertIsNone(quote.provider_timestamp)
        self.assertEqual(quote.quote_date, "2026-11-12")
        self.assertIsNone(quote.is_stale)
        self.assertIsNone(quote.stale_seconds)
        with patch("src.core.pipeline.get_market_now", return_value=now):
            enhanced = self.pipeline._enhance_context(
                self._kr_005930_context(),
                quote,
                None,
                self._kr_005930_trend(),
                stock_name="SamsungElec",
                fundamental_context={"status": "not_supported"},
                market_phase_context=phase,
            )

        self.assertEqual(enhanced["yesterday"]["date"], "2026-11-11")
        self.assertAlmostEqual(enhanced["price_change_ratio"], 0.97, places=2)
        self.assertAlmostEqual(enhanced["volume_change_ratio"], 1.21, places=2)

    def test_session_shift_requires_matching_market_date_evidence(self) -> None:
        now = datetime(2026, 11, 13, 14, 28, tzinfo=ZoneInfo("Asia/Seoul"))
        phase = build_market_phase_context(market="kr", current_time=now).to_dict()
        cases = [
            (None, False),
            ("unparseable", False),
            ("2026-11-13-not-a-timestamp", False),
            ("2026-11-12T15:30:00+09:00", False),
            ("2026-11-14T15:30:00+09:00", False),
            ("2026-11-13", True),
            (date(2026, 11, 13), True),
            (datetime(2026, 11, 13, 1, tzinfo=timezone.utc), True),
            ("2026-11-12T23:30:00Z", True),
        ]
        for timestamp, shifts in cases:
            with self.subTest(timestamp=timestamp), \
                    patch("src.core.pipeline.get_market_now", return_value=now):
                enhanced = self.pipeline._enhance_context(
                    self._kr_005930_context(),
                    self._kr_005930_quote(provider_timestamp=timestamp),
                    None, self._kr_005930_trend(), "SamsungElec",
                    fundamental_context={"status": "not_supported"},
                    market_phase_context=phase,
                )
                self.assertEqual(enhanced["yesterday"]["date"],
                                 "2026-11-12" if shifts else "2026-11-11")

    def test_intraday_open_fallback_uses_shifted_yesterday_close(self) -> None:
        now = datetime(2026, 11, 13, 14, 28, tzinfo=ZoneInfo("Asia/Seoul"))
        phase = build_market_phase_context(market="kr", current_time=now).to_dict()
        stored_context = self._kr_005930_context()
        quote = self._kr_005930_quote(open_price=None, pre_close=None)
        trend = self._kr_005930_trend()

        with patch("src.core.pipeline.get_market_now", return_value=now):
            enhanced = self.pipeline._enhance_context(
                stored_context,
                quote,
                None,
                trend,
                stock_name="SamsungElec",
                fundamental_context={"status": "not_supported"},
                market_phase_context=phase,
            )

        self.assertEqual(enhanced["today"]["open"], 208000.0)
        self.assertEqual(enhanced["yesterday"]["date"], "2026-11-12")

    def test_missing_or_invalid_quote_time_keeps_baseline_despite_price_changes(self) -> None:
        now = datetime(2026, 11, 13, 14, 28, tzinfo=ZoneInfo("Asia/Seoul"))
        phase = build_market_phase_context(market="kr", current_time=now).to_dict()
        context = self._kr_005930_context()
        for timestamp in (None, "invalid", "14:28:00"):
            with self.subTest(provider_timestamp=timestamp):
                quote = self._kr_005930_quote(
                    provider_timestamp=timestamp, fetched_at=now.isoformat(),
                )
                with patch("src.core.pipeline.get_market_now", return_value=now):
                    enhanced = self.pipeline._enhance_context(
                        context, quote, None, self._kr_005930_trend(),
                        stock_name="SamsungElec",
                        fundamental_context={"status": "not_supported"},
                        market_phase_context=phase,
                    )
                self.assertEqual(enhanced["yesterday"], context["yesterday"])

    def test_undated_hk_adapter_quotes_preserve_baseline_and_market_snapshot(self) -> None:
        now = datetime(2026, 11, 13, 9, 31, tzinfo=ZoneInfo("Asia/Hong_Kong"))
        cached_rows = pd.DataFrame([{
            "代码": "00700", "名称": "腾讯控股", "最新价": 110.0,
            "涨跌幅": 10.0, "涨跌额": 10.0, "成交量": 1000,
        }])
        context = {
            "code": "HK00700", "date": "2026-11-12",
            "today": {"date": "2026-11-12", "close": 110.0, "volume": 1000},
            "yesterday": {"date": "2026-11-11", "close": 100.0, "volume": 800},
        }
        trend = TrendAnalysisResult(code="HK00700", ma5=105.0, ma10=102.0, ma20=100.0)
        config = SimpleNamespace(
            enable_realtime_quote=True, realtime_source_priority="akshare_em",
            futu_hk_realtime_source_priority="akshare", enable_eastmoney_patch=False,
        )
        for route in ("em_cache", "sina_fallback"):
            with self.subTest(route=route):
                ak = MagicMock()
                ak.stock_hk_spot.return_value = cached_rows
                cache = {
                    "data": cached_rows if route == "em_cache" else None,
                    # The EM cache was populated before the 09:30 open.
                    "timestamp": now.timestamp() - 660 if route == "em_cache" else now.timestamp(),
                    "last_result": "success" if route == "em_cache" else "failure",
                }
                with (
                    patch.dict(sys.modules, {"akshare": ak}),
                    patch.dict(_hk_realtime_cache, cache),
                    patch("data_provider.akshare_fetcher.time.time", return_value=now.timestamp()),
                    patch("data_provider.akshare_fetcher.get_config", return_value=config),
                    patch("data_provider.akshare_fetcher.get_realtime_circuit_breaker") as breaker,
                    patch.object(AkshareFetcher, "_set_random_user_agent"),
                    patch.object(AkshareFetcher, "_enforce_rate_limit"),
                    patch("src.config.get_config", return_value=config),
                    patch.object(DataFetcherManager, "_utc_now_iso", return_value=now.isoformat()),
                ):
                    breaker.return_value.is_available.return_value = True
                    manager = DataFetcherManager(fetchers=[AkshareFetcher()])
                    quote = manager.get_realtime_quote("HK00700")

                self.assertIsNotNone(quote)
                ak.stock_hk_spot_em.assert_not_called()
                self.assertEqual(ak.stock_hk_spot.call_count, int(route == "sina_fallback"))
                self.assertEqual(quote.fetched_at, now.isoformat())
                for field in ("provider_timestamp", "pre_close", "open_price", "high", "low"):
                    self.assertIsNone(getattr(quote, field))

                for session_now in (now, now.replace(hour=17)):
                    phase = build_market_phase_context(market="hk", current_time=session_now).to_dict()
                    with patch("src.core.pipeline.get_market_now", return_value=session_now):
                        enhanced = self.pipeline._enhance_context(
                            context, quote, None, trend, stock_name="腾讯控股",
                            fundamental_context={"status": "not_supported"},
                            market_phase_context=phase,
                        )

                    self.assertEqual(enhanced["yesterday"], context["yesterday"])
                    self.assertEqual(enhanced["price_change_ratio"], 10.0)
                    self.assertEqual(enhanced["volume_change_ratio"], 1.25)
                    snapshot = GeminiAnalyzer.__new__(GeminiAnalyzer)._build_market_snapshot(enhanced)
                    self.assertEqual(snapshot["prev_close"], "100.00")
                    self.assertEqual(snapshot["change_amount"], "10.00")

    def test_postmarket_shifts_yesterday_for_current_session_quote_but_not_stale_prior_session_quote(self) -> None:
        now = datetime(2026, 11, 13, 17, 0, tzinfo=ZoneInfo("Asia/Seoul"))
        phase = build_market_phase_context(market="kr", current_time=now).to_dict()
        trend = self._kr_005930_trend()

        current_quote = self._kr_005930_quote(provider_timestamp="2026-11-13T15:30:00+09:00")
        with patch("src.core.pipeline.get_market_now", return_value=now):
            enhanced_current = self.pipeline._enhance_context(
                self._kr_005930_context(),
                current_quote,
                None,
                trend,
                stock_name="SamsungElec",
                fundamental_context={"status": "not_supported"},
                market_phase_context=phase,
            )
        self.assertEqual(enhanced_current["yesterday"]["date"], "2026-11-12")
        self.assertEqual(enhanced_current["price_change_ratio"], -0.12)
        self.assertEqual(enhanced_current["volume_change_ratio"], 0.45)

        stale_ts_quote = self._kr_005930_quote(provider_timestamp="2026-11-12T15:30:00+09:00")
        with patch("src.core.pipeline.get_market_now", return_value=now):
            enhanced_stale_ts = self.pipeline._enhance_context(
                self._kr_005930_context(),
                stale_ts_quote,
                None,
                trend,
                stock_name="SamsungElec",
                fundamental_context={"status": "not_supported"},
                market_phase_context=phase,
            )
        self.assertEqual(enhanced_stale_ts["yesterday"]["date"], "2026-11-11")

        # Fallback quote with no timestamp repeating the 2026-11-12 bar must not shift yesterday to 11-12.
        stale_fallback_quote = UnifiedRealtimeQuote(
            code="005930.KS",
            name="SamsungElec",
            source=RealtimeSource.FALLBACK,
            price=208000.0,
            pre_close=206000.0,
            open_price=208500.0,
            high=214000.0,
            low=206000.0,
            volume=19721557,
            provider_timestamp=None,
        )
        with patch("src.core.pipeline.get_market_now", return_value=now):
            enhanced_stale_fb = self.pipeline._enhance_context(
                self._kr_005930_context(),
                stale_fallback_quote,
                None,
                trend,
                stock_name="SamsungElec",
                fundamental_context={"status": "not_supported"},
                market_phase_context=phase,
            )
        self.assertEqual(enhanced_stale_fb["yesterday"]["date"], "2026-11-11")

    def test_premarket_non_trading_missing_phase_and_already_stored_current_bar_keep_yesterday(self) -> None:
        trend = self._kr_005930_trend()
        quote = self._kr_005930_quote()

        for now, expected_phase in (
            (datetime(2026, 11, 13, 8, 0, tzinfo=ZoneInfo("Asia/Seoul")), "premarket"),
            (datetime(2026, 11, 14, 12, 0, tzinfo=ZoneInfo("Asia/Seoul")), "non_trading"),
        ):
            phase = build_market_phase_context(market="kr", current_time=now).to_dict()
            self.assertEqual(phase["phase"], expected_phase)
            with patch("src.core.pipeline.get_market_now", return_value=now):
                enhanced = self.pipeline._enhance_context(
                    self._kr_005930_context(),
                    quote,
                    None,
                    trend,
                    stock_name="SamsungElec",
                    fundamental_context={"status": "not_supported"},
                    market_phase_context=phase,
                )
            self.assertEqual(enhanced["yesterday"]["date"], "2026-11-11")

        # Missing market_phase_context preserves existing yesterday baseline.
        now_intraday = datetime(2026, 11, 13, 14, 28, tzinfo=ZoneInfo("Asia/Seoul"))
        with patch("src.core.pipeline.get_market_now", return_value=now_intraday):
            enhanced_no_phase = self.pipeline._enhance_context(
                self._kr_005930_context(),
                quote,
                None,
                trend,
                stock_name="SamsungElec",
                fundamental_context={"status": "not_supported"},
                market_phase_context=None,
            )
        self.assertEqual(enhanced_no_phase["yesterday"]["date"], "2026-11-11")

        # When stored today already belongs to the current session, keep existing yesterday.
        phase_intraday = build_market_phase_context(market="kr", current_time=now_intraday).to_dict()
        already_current_ctx = self._kr_005930_context(
            today_date="2026-11-13",
            yesterday_date="2026-11-12",
        )
        with patch("src.core.pipeline.get_market_now", return_value=now_intraday):
            enhanced_existing = self.pipeline._enhance_context(
                already_current_ctx,
                quote,
                None,
                trend,
                stock_name="SamsungElec",
                fundamental_context={"status": "not_supported"},
                market_phase_context=phase_intraday,
            )
        self.assertEqual(enhanced_existing["yesterday"]["date"], "2026-11-12")


def _make_us_daily_df(
    session_dates,
    *,
    full_day_volume: int = 44_500_000,
    last_day_volume: int = 17_829_051,
    last_day_gain_pct: float = 5.5,
) -> pd.DataFrame:
    rows = []
    base = 700.0
    for idx, d in enumerate(session_dates):
        close = base + idx * 2.0
        if idx == len(session_dates) - 1:
            prev_close = rows[-1]["close"]
            close = round(prev_close * (1.0 + last_day_gain_pct / 100.0), 2)
            vol = last_day_volume
        else:
            vol = full_day_volume
        rows.append(
            {
                "code": "MU",
                "date": d,
                "open": close - 1.5,
                "high": close + 2.0,
                "low": close - 2.0,
                "close": close,
                "volume": vol,
                "amount": close * vol,
                "pct_chg": last_day_gain_pct if idx == len(session_dates) - 1 else 0.4,
            }
        )
    return pd.DataFrame(rows)


def _make_us_5m_bars(
    day_window_totals: dict,
    *,
    bars_in_window: int = 21,
    extra_after_window_bars: int = 57,
    extra_bar_volume: int = 450_000,
    include_in_progress_bar_for_day: date | None = None,
) -> pd.DataFrame:
    """Build America/New_York 5-minute OHLCV bars for exact RVOL-at-Time tests."""
    tz = ZoneInfo("America/New_York")
    records = []
    for session_day, window_total in day_window_totals.items():
        open_dt = datetime(session_day.year, session_day.month, session_day.day, 9, 30, tzinfo=tz)
        per_bar, remainder = divmod(int(window_total), bars_in_window)
        for i in range(bars_in_window):
            ts = open_dt + timedelta(minutes=5 * i)
            vol = per_bar + (remainder if i == bars_in_window - 1 else 0)
            records.append((ts, vol))
        if include_in_progress_bar_for_day == session_day:
            # In-progress bar starting exactly at cutoff (must be excluded).
            records.append((open_dt + timedelta(minutes=5 * bars_in_window), 9_999_999))
        elif session_day != max(day_window_totals.keys()):
            for j in range(extra_after_window_bars):
                ts = open_dt + timedelta(minutes=5 * (bars_in_window + j))
                records.append((ts, extra_bar_volume))
    index = pd.DatetimeIndex([r[0] for r in records])
    return pd.DataFrame({"Volume": [r[1] for r in records]}, index=index)


class TestUSIntradayVolumeRatioIssue2845(unittest.TestCase):
    """Regression suite for Issue #2845 (US intraday RVOL at Time & fail-closed guard)."""

    MU_PRIOR_WINDOW_TOTALS = {
        date(2026, 12, 9): 21_238_443,
        date(2026, 12, 10): 21_943_256,
        date(2026, 12, 11): 20_344_040,
        date(2026, 12, 14): 18_070_722,
        date(2026, 12, 15): 16_579_735,
        date(2026, 12, 16): 17_829_051,
    }

    def setUp(self) -> None:
        self.pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        self.pipeline.config = SimpleNamespace(enable_realtime_technical_indicators=True)
        self.pipeline.search_service = None
        self.pipeline.fetcher_manager = MagicMock()
        self.pipeline.trend_analyzer = StockTrendAnalyzer()

    def _mu_daily_sessions(self) -> list[date]:
        from src.core.trading_calendar import get_exchange_sessions_in_range

        sessions = get_exchange_sessions_in_range("us", date(2026, 11, 10), date(2026, 12, 16))
        self.assertIsNotNone(sessions)
        return list(sessions[-25:])

    def test_mu_intraday_1115_computes_aligned_rvol_091_instead_of_040_shrink_volume(self) -> None:
        from src.stock_analyzer import VolumeStatus

        now_et = datetime(2026, 12, 16, 11, 15, tzinfo=ZoneInfo("America/New_York"))
        phase = build_market_phase_context(market="us", current_time=now_et).to_dict()
        self.assertEqual(phase["phase"], "intraday")
        self.assertTrue(phase["is_partial_bar"])

        sessions = self._mu_daily_sessions()
        hist_df = _make_us_daily_df(sessions[:-1], full_day_volume=44_500_000, last_day_volume=44_500_000)
        bars_5m = _make_us_5m_bars(
            self.MU_PRIOR_WINDOW_TOTALS,
            bars_in_window=21,
            include_in_progress_bar_for_day=date(2026, 12, 16),
        )
        self.pipeline.fetcher_manager.get_intraday_bars.return_value = bars_5m

        quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.FALLBACK,
            price=784.13,
            open_price=755.0,
            high=786.0,
            low=750.0,
            pre_close=743.25,
            volume=17_829_051,
            change_pct=5.50,
            volume_ratio=None,
            quote_date="2026-12-16",
        )

        with patch("src.core.pipeline.get_market_now", return_value=now_et):
            augmented = self.pipeline._augment_historical_with_realtime(
                hist_df, quote, "MU", market="us", market_phase_context=phase,
            )
            trend = self.pipeline.trend_analyzer.analyze(augmented, "MU")

            context = {
                "code": "MU",
                "date": "2026-12-15",
                "today": {"date": "2026-12-15", "close": 743.25, "volume": 44_500_000},
                "yesterday": {"date": "2026-12-14", "close": 740.00, "volume": 44_000_000},
            }
            enhanced = self.pipeline._enhance_context(
                context, quote, None, trend,
                stock_name="Micron Technology",
                fundamental_context={"status": "not_supported"},
                market_phase_context=phase,
            )

        self.assertEqual(trend.volume_ratio_basis, "intraday_rvol_5d")
        self.pipeline.fetcher_manager.get_intraday_bars.assert_called_once_with(
            "MU", interval="5m", period="1mo"
        )
        from src.agent.tools.analysis_tools import _handle_analyze_trend, _handle_get_volume_analysis
        from src.services.history_loader import (
            agent_volume_scope, reset_frozen_target_date, set_frozen_target_date,
        )

        scoped = augmented.attrs["intraday_volume_context"]
        with agent_volume_scope("MU", unverified=False, intraday_volume_context=scoped):
            token = set_frozen_target_date(sessions[-2])
            try:
                with patch("src.storage.get_db") as db, patch("src.services.history_loader._get_fetcher_manager") as fm:
                    db.return_value.get_data_range.return_value = []
                    fm.return_value.get_daily_data.return_value = (_make_us_daily_df(sessions), "yfinance")
                    self.assertEqual(_handle_analyze_trend("MU")["volume_ratio_5d"], 0.91)
                    volume = _handle_get_volume_analysis("MU")
                    self.assertEqual(volume["volume_ratio_vs_5d"], 0.91)
                    self.assertEqual(volume["period_days"], len(hist_df))
                    self.assertEqual(fm.return_value.get_daily_data.call_args.kwargs["end_date"], "2026-12-15")
            finally:
                reset_frozen_target_date(token)
            with patch("src.services.history_loader.load_history_df", return_value=(hist_df.iloc[:-1], "db_cache")):
                self.assertNotIn("volume_ratio_basis", _handle_get_volume_analysis("MU"))
        self.assertEqual(trend.volume_ratio_window, "09:30-11:15 ET")
        self.assertAlmostEqual(trend.volume_ratio_5d, 0.9080, places=3)
        self.assertEqual(trend.volume_status, VolumeStatus.NORMAL)
        self.assertNotIn("缩量上涨", trend.volume_trend)
        self.assertIn("09:30-11:15 ET", trend.volume_trend)
        self.assertNotIn("volume_change_ratio", enhanced)
        self.assertEqual(enhanced["realtime"]["volume_ratio"], 0.91)
        self.assertIn("09:30-11:15 ET", enhanced["realtime"]["volume_ratio_desc"])

        analyzer = GeminiAnalyzer.__new__(GeminiAnalyzer)
        prompt_zh = analyzer._format_prompt(enhanced, "Micron Technology", report_language="zh")
        self.assertIn("RVOL at Time 09:30-11:15 ET)=0.91", prompt_zh)
        self.assertNotIn("缩量上涨，上攻动能不足", prompt_zh)
        self.assertIn("美股盘中未完成日线，不直接与昨日全天成交量相除", prompt_zh)

    def test_intraday_prompt_uses_one_basis_even_when_provider_has_a_daily_ratio(self) -> None:
        from src.agent.tools.data_tools import _handle_get_realtime_quote
        from src.services.history_loader import agent_volume_scope
        from src.services.history_service import HistoryService
        from src.stock_analyzer import TrendAnalysisResult, VolumeStatus

        quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron",
            price=100,
            source=RealtimeSource.FALLBACK,
            volume_ratio=0.40,
            quote_date="2026-12-16",
        )
        dateless_quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron",
            price=100,
            source=RealtimeSource.FALLBACK,
            volume_ratio=0.40,
        )
        trend = TrendAnalysisResult(
            code="MU",
            volume_ratio_basis="intraday_rvol_5d",
            volume_ratio_5d=0.75,
            volume_ratio_session_date="2026-12-16",
            volume_status=VolumeStatus.NORMAL,
        )
        for basis, expected in (("intraday_rvol_5d", 0.75), ("intraday_unavailable", None)):
            trend.volume_ratio_basis = basis
            trend.volume_ratio_5d = expected
            enhanced = self.pipeline._enhance_context(
                {"code": "MU"}, quote, None, trend, stock_name="Micron",
                fundamental_context={"status": "not_supported"},
                market_phase_context={"session_date": "2026-12-16", "is_partial_bar": True, "market": "us"},
            )
            rt = enhanced["realtime"]
            scoped_payload = {"basis": basis, "ratio": expected, "session_date": "2026-12-16"}
            ny_tz = ZoneInfo("America/New_York")
            intraday_now = datetime(2026, 12, 16, 11, 15, tzinfo=ny_tz)
            postclose_now = datetime(2026, 12, 16, 17, 15, tzinfo=ny_tz)
            with agent_volume_scope("MU", unverified=False, intraday_volume_context=scoped_payload):
                with patch("src.agent.tools.data_tools._get_fetcher_manager") as manager:
                    manager.return_value.get_realtime_quote.return_value = quote
                    with patch("src.core.trading_calendar.get_market_now", return_value=intraday_now):
                        agent_rt = _handle_get_realtime_quote("MU")
                        self.assertEqual(agent_rt["volume_ratio"], expected)
                        self.assertEqual(agent_rt["volume_ratio_basis"], basis)
                        self.assertEqual(agent_rt["quote_date"], "2026-12-16")
                        self.assertEqual(agent_rt["resolved_quote_date"], "2026-12-16")
                        unscoped_intraday_aapl = _handle_get_realtime_quote("AAPL")
                        self.assertIsNone(unscoped_intraday_aapl["volume_ratio"])
                        self.assertEqual(unscoped_intraday_aapl["volume_ratio_basis"], "intraday_unavailable")
                    with patch("src.core.trading_calendar.get_market_now", return_value=postclose_now):
                        self.assertEqual(_handle_get_realtime_quote("AAPL")["volume_ratio"], 0.40)

                    # Dateless quote lacks positive same-session proof and must be isolated as unverified.
                    manager.return_value.get_realtime_quote.return_value = dateless_quote
                    with patch("src.core.trading_calendar.get_market_now", return_value=intraday_now):
                        dateless_agent_rt = _handle_get_realtime_quote("MU")
                    self.assertTrue(dateless_agent_rt.get("is_unverified_for_session"))
                    self.assertTrue(dateless_agent_rt.get("volume_ratio_suppressed"))
                    self.assertIsNone(dateless_agent_rt["price"])
                    self.assertIsNone(dateless_agent_rt["volume_ratio"])
                    self.assertNotIn("volume_ratio_basis", dateless_agent_rt)
            history = HistoryService.__new__(HistoryService)
            for saved in (enhanced, {"realtime_quote": agent_rt}):
                snapshot = {
                    "enhanced_context": saved,
                    "realtime_quote_raw": {"price": 100.0, "volume_ratio": 0.40, "quote_date": "2026-12-16"},
                }
                self.assertEqual(history._extract_history_market_fields(snapshot)["volume_ratio"], expected)
            dateless_snapshot = {
                "enhanced_context": enhanced,
                "realtime_quote_raw": {"price": 100.0, "volume_ratio": 0.40},
            }
            self.assertEqual(history._extract_history_market_fields(dateless_snapshot)["volume_ratio"], 0.40)
            self.assertEqual(rt.get("volume_ratio"), expected)
            self.assertNotIn("萎缩", rt["volume_ratio_desc"])
            self.assertIn(VolumeStatus.NORMAL.value if expected else "无法判断", rt["volume_ratio_desc"])
        self.assertEqual(quote.volume_ratio, 0.40)

    def test_partial_db_report_omits_full_day_comparison_without_live_quote(self) -> None:
        enhanced = self.pipeline._enhance_context(
            {"code": "MU", "volume_change_ratio": 0.40}, None, None, None,
            fundamental_context={"status": "not_supported"},
            market_phase_context={"is_partial_bar": True},
        )
        self.assertNotIn("volume_change_ratio", enhanced)

    def test_yfinance_minutes_use_standard_month_range(self) -> None:
        from data_provider.base import DataFetcherManager
        from data_provider.yfinance_fetcher import YfinanceFetcher

        manager = DataFetcherManager.__new__(DataFetcherManager)
        manager._fetchers = [YfinanceFetcher.__new__(YfinanceFetcher)]
        with patch("yfinance.Ticker") as ticker:
            bars = pd.DataFrame({"Volume": [1]})
            ticker.return_value.history.return_value = bars
            self.assertIs(manager.get_intraday_bars("MU"), bars)
            ticker.assert_called_once_with("MU")
            ticker.return_value.history.assert_called_once_with(
                period="1mo", interval="5m", prepost=False, auto_adjust=False
            )

    def test_delayed_5m_feed_aligns_historical_baseline_to_latest_completed_today_bar(self) -> None:
        from src.core.intraday_volume import compute_us_intraday_rvol

        # Wall clock is 11:30 ET (15m ahead). Verify alignment to 09:30-11:15 ET both when
        # the delayed feed carries its 11:15+ in-progress bar and when provider_cutoff=11:15 ET.
        tz = ZoneInfo("America/New_York")
        now_et = datetime(2026, 12, 16, 11, 30, tzinfo=tz)
        bars_with_live_slot = _make_us_5m_bars(
            self.MU_PRIOR_WINDOW_TOTALS,
            bars_in_window=21,
            include_in_progress_bar_for_day=date(2026, 12, 16),
        )
        rvol = compute_us_intraday_rvol(bars_with_live_slot, market_now=now_et, session_date=date(2026, 12, 16))
        self.assertEqual(rvol.basis, "intraday_rvol_5d")
        self.assertEqual(rvol.window_label, "09:30-11:15 ET")
        self.assertEqual(rvol.bars_used, 21)
        self.assertAlmostEqual(rvol.ratio, 0.9080, places=3)

        rvol_meta = compute_us_intraday_rvol(
            bars_with_live_slot,
            market_now=now_et,
            provider_cutoff=datetime(2026, 12, 16, 11, 17, tzinfo=tz),
            session_date=date(2026, 12, 16),
        )
        self.assertEqual(rvol_meta.basis, "intraday_rvol_5d")
        self.assertEqual(rvol_meta.window_label, "09:30-11:15 ET")
        self.assertEqual(rvol_meta.bars_used, 21)
        self.assertAlmostEqual(rvol_meta.ratio, 0.9080, places=3)

    def test_opening_minutes_and_missing_minute_data_fail_closed_and_skip_volume_scoring(self) -> None:
        from src.core.intraday_volume import compute_us_intraday_rvol
        from src.stock_analyzer import VolumeStatus

        # 1. Opening < 5 minutes (09:32 ET)
        early_now = datetime(2026, 12, 16, 9, 32, tzinfo=ZoneInfo("America/New_York"))
        bars_5m = _make_us_5m_bars(
            self.MU_PRIOR_WINDOW_TOTALS,
            bars_in_window=21,
            include_in_progress_bar_for_day=date(2026, 12, 16),
        )
        early_rvol = compute_us_intraday_rvol(bars_5m, market_now=early_now, session_date=date(2026, 12, 16))
        self.assertEqual(early_rvol.basis, "intraday_unavailable")
        self.assertEqual(early_rvol.reason, "opening_window_incomplete")
        self.assertIsNone(early_rvol.ratio)

        # 2. Missing 5m bars during intraday (even with no realtime_quote when DB already holds today's partial bar)
        now_et = datetime(2026, 12, 16, 11, 15, tzinfo=ZoneInfo("America/New_York"))
        phase = build_market_phase_context(market="us", current_time=now_et).to_dict()
        sessions = self._mu_daily_sessions()
        partial_df = _make_us_daily_df(sessions, full_day_volume=44_500_000, last_day_volume=17_829_051)
        self.pipeline.fetcher_manager.get_intraday_bars.return_value = None

        guarded = self.pipeline._apply_us_intraday_volume_context(
            partial_df, "MU", market="us", market_phase_context=phase,
        )
        trend_unavail = self.pipeline.trend_analyzer.analyze(guarded, "MU")
        # Baseline comparison against an unguarded partial bar that wrongly triggered SHRINK_VOLUME_UP (6/15 pts)
        trend_raw_bug = self.pipeline.trend_analyzer.analyze(partial_df, "MU")
        self.assertEqual(trend_raw_bug.volume_status, VolumeStatus.SHRINK_VOLUME_UP)

        self.assertIsNone(trend_unavail.volume_ratio_5d)
        self.assertEqual(trend_unavail.volume_ratio_basis, "intraday_unavailable")
        self.assertEqual(trend_unavail.volume_status, VolumeStatus.UNAVAILABLE)
        self.assertIn("盘中量能无法判断", trend_unavail.volume_trend)
        # Skipping the 15-point volume component must NOT penalize a rallying stock like SHRINK_VOLUME_UP did.
        self.assertGreater(trend_unavail.signal_score, trend_raw_bug.signal_score)

        enhanced = self.pipeline._enhance_context(
            {
                "code": "MU",
                "date": "2026-12-16",
                "today": {"date": "2026-12-16", "close": 784.13, "volume": 17_829_051},
                "yesterday": {"date": "2026-12-15", "close": 743.25, "volume": 44_500_000},
                "volume_change_ratio": 0.40,
            },
            None,
            None,
            trend_unavail,
            stock_name="Micron Technology",
            fundamental_context={"status": "not_supported"},
            market_phase_context=phase,
        )
        self.assertNotIn("volume_change_ratio", enhanced)

        analyzer = GeminiAnalyzer.__new__(GeminiAnalyzer)
        prompt_zh = analyzer._format_prompt(enhanced, "Micron Technology", report_language="zh")
        prompt_en = analyzer._format_prompt(enhanced, "Micron Technology", report_language="en")
        self.assertIn("盘中量能无法判断", prompt_zh)
        self.assertIn("严禁依据未完成日线累计成交量得出", prompt_zh)
        self.assertNotIn("0.40", prompt_zh)
        self.assertIn("Intraday Volume Unavailable", prompt_en)
        self.assertIn("Do not conclude shrink-volume rally", prompt_en)

    def test_early_close_day_and_post_early_close_baseline_filtering(self) -> None:
        from src.core.intraday_volume import compute_us_intraday_rvol

        # 1. During Black Friday 2026-11-27 11:15 ET (XNYS closes 13:00 ET): 105m <= 210m, valid RVOL.
        bf_totals = {
            date(2026, 11, 19): 10_000_000,
            date(2026, 11, 20): 10_000_000,
            date(2026, 11, 23): 10_000_000,
            date(2026, 11, 24): 10_000_000,
            date(2026, 11, 25): 10_000_000,
            date(2026, 11, 27): 12_000_000,
        }
        bf_bars = _make_us_5m_bars(
            bf_totals,
            bars_in_window=21,
            include_in_progress_bar_for_day=date(2026, 11, 27),
        )
        bf_rvol = compute_us_intraday_rvol(
            bf_bars,
            market_now=datetime(2026, 11, 27, 11, 15, tzinfo=ZoneInfo("America/New_York")),
            session_date=date(2026, 11, 27),
        )
        self.assertEqual(bf_rvol.basis, "intraday_rvol_5d")
        self.assertAlmostEqual(bf_rvol.ratio, 1.2, places=3)

        # 2. Monday 2026-11-30 14:30 ET (300m elapsed): Black Friday 2026-11-27 closed at 13:00 ET (210m),
        # so 2026-11-27 MUST be skipped rather than distorting the 5-day denominator!
        tz = ZoneInfo("America/New_York")
        full_days = [
            date(2026, 11, 19),
            date(2026, 11, 20),
            date(2026, 11, 23),
            date(2026, 11, 24),
            date(2026, 11, 25),
        ]
        records = []
        # Full prior days: 60 bars (09:30-14:30) totaling 30_000_000 each
        for d in full_days:
            open_dt = datetime(d.year, d.month, d.day, 9, 30, tzinfo=tz)
            for i in range(60):
                records.append((open_dt + timedelta(minutes=5 * i), 500_000))
        # Early-close Black Friday: 42 bars (09:30-13:00) totaling only 4_200_000 (would skew average if included!)
        bf_open = datetime(2026, 11, 27, 9, 30, tzinfo=tz)
        for i in range(42):
            records.append((bf_open + timedelta(minutes=5 * i), 100_000))
        # Monday 2026-11-30: 60 completed bars (09:30-14:30) + newly opened 14:30 bar confirming 14:25 closed -> true RVOL = 1.00 (not 1.21!)
        mon_open = datetime(2026, 11, 30, 9, 30, tzinfo=tz)
        for i in range(61):
            records.append((mon_open + timedelta(minutes=5 * i), 500_000))
        mon_bars = pd.DataFrame(
            {"Volume": [r[1] for r in records]},
            index=pd.DatetimeIndex([r[0] for r in records]),
        )
        mon_rvol = compute_us_intraday_rvol(
            mon_bars,
            market_now=datetime(2026, 11, 30, 14, 30, tzinfo=tz),
            session_date=date(2026, 11, 30),
        )
        self.assertEqual(mon_rvol.basis, "intraday_rvol_5d")
        self.assertEqual(mon_rvol.window_label, "09:30-14:30 ET")
        self.assertAlmostEqual(mon_rvol.ratio, 1.0, places=3)

        # 3. After Black Friday 13:00 ET close (13:05 ET = postmarket): uses full daily_5d without 5m fetch.
        post_bf_now = datetime(2026, 11, 27, 13, 5, tzinfo=tz)
        post_bf_phase = build_market_phase_context(market="us", current_time=post_bf_now).to_dict()
        self.assertEqual(post_bf_phase["phase"], "postmarket")
        self.assertFalse(post_bf_phase["is_partial_bar"])
        self.pipeline.fetcher_manager.get_intraday_bars.reset_mock()
        post_df = _make_us_daily_df(self._mu_daily_sessions(), full_day_volume=40_000_000, last_day_volume=40_000_000)
        untouched = self.pipeline._apply_us_intraday_volume_context(
            post_df, "MU", market="us", market_phase_context=post_bf_phase,
        )
        self.pipeline.fetcher_manager.get_intraday_bars.assert_not_called()
        self.assertNotIn("intraday_volume_context", untouched.attrs)

    def test_postmarket_uses_complete_daily_volume_without_intraday_fetch(self) -> None:
        now_et = datetime(2026, 12, 16, 16, 10, tzinfo=ZoneInfo("America/New_York"))
        phase = build_market_phase_context(market="us", current_time=now_et).to_dict()
        self.assertEqual(phase["phase"], "postmarket")
        self.assertFalse(phase["is_partial_bar"])

        daily_df = _make_us_daily_df(self._mu_daily_sessions(), full_day_volume=40_000_000, last_day_volume=50_000_000)
        out = self.pipeline._apply_us_intraday_volume_context(
            daily_df, "MU", market="us", market_phase_context=phase,
        )
        self.pipeline.fetcher_manager.get_intraday_bars.assert_not_called()
        trend = self.pipeline.trend_analyzer.analyze(out, "MU")
        self.assertEqual(trend.volume_ratio_basis, "daily_5d")
        self.assertAlmostEqual(trend.volume_ratio_5d, 1.25, places=2)

    def test_intraday_windows_require_each_bar_at_the_expected_time(self) -> None:
        from src.core.intraday_volume import compute_us_intraday_rvol

        tz = ZoneInfo("America/New_York")
        now = datetime(2026, 12, 16, 11, 15, tzinfo=tz)
        bars = _make_us_5m_bars(self.MU_PRIOR_WINDOW_TOTALS)
        for day in (15, 16):
            missing = datetime(2026, 12, day, 10, 5, tzinfo=tz)
            for damaged in (bars.drop(missing), bars.rename(index={missing: missing + timedelta(minutes=1)})):
                with self.subTest(day=day, rows=len(damaged)):
                    result = compute_us_intraday_rvol(damaged, market_now=now)
                    self.assertIsNone(result.ratio)
                    self.assertEqual(result.basis, "intraday_unavailable")

    def test_agent_tools_respect_scoped_intraday_volume_context_only_for_partial_date(self) -> None:
        from src.agent.tools.analysis_tools import _handle_analyze_trend, _handle_get_volume_analysis
        from src.report_language import localize_volume_status
        from src.services.history_loader import agent_volume_scope

        sessions = self._mu_daily_sessions()
        partial_df = _make_us_daily_df(sessions, full_day_volume=44_500_000, last_day_volume=17_829_051)
        prior_only_df = _make_us_daily_df(sessions[:-1], full_day_volume=44_500_000, last_day_volume=44_500_000)
        scoped_ctx = {
            "ratio": 0.908,
            "basis": "intraday_rvol_5d",
            "window_label": "09:30-11:15 ET",
            "session_date": "2026-12-16",
        }
        with agent_volume_scope("MU", unverified=False, intraday_volume_context=scoped_ctx):
            with patch("src.services.history_loader.load_history_df", return_value=(partial_df, "db_cache")):
                res_partial = _handle_analyze_trend("MU")
                vol_partial = _handle_get_volume_analysis("MU")
                self.assertEqual(vol_partial["period_days"], len(partial_df) - 1)
                five = _handle_get_volume_analysis("MU", days=5)
                self.assertEqual(five["period_days"], 5)
                self.assertEqual(five["volume_ratio_vs_5d"], 0.91)
            with patch("src.services.history_loader.load_history_df", return_value=(partial_df.tail(5), "db_cache")):
                self.assertIn("error", _handle_get_volume_analysis("MU", days=5))
            with patch("src.services.history_loader.load_history_df", return_value=(prior_only_df, "db_cache")):
                res_prior = _handle_analyze_trend("MU")
                vol_prior = _handle_get_volume_analysis("MU")

        self.assertEqual(res_partial["volume_ratio_basis"], "intraday_rvol_5d")
        self.assertEqual(res_partial["volume_ratio_window"], "09:30-11:15 ET")
        self.assertEqual(res_partial["volume_ratio_5d"], 0.91)
        self.assertEqual(res_partial["volume_status"], "量能正常")
        self.assertEqual(vol_partial["volume_ratio_basis"], "intraday_rvol_5d")
        self.assertEqual(vol_partial["volume_ratio_window"], "09:30-11:15 ET")
        self.assertEqual(vol_partial["volume_ratio_vs_5d"], 0.91)
        self.assertIsNone(vol_partial["volume_ratio_vs_20d"])
        self.assertNotEqual(vol_partial["pattern"], "近期明显缩量")

        self.assertNotIn("volume_ratio_basis", res_prior)
        self.assertEqual(res_prior["volume_ratio_5d"], 1.0)
        self.assertNotIn("volume_ratio_basis", vol_prior)
        self.assertEqual(vol_prior["volume_ratio_vs_5d"], 1.0)

        # Unavailable scoped intraday context also avoids false shrink-volume in get_volume_analysis.
        unavail_ctx = {"ratio": None, "basis": "intraday_unavailable", "session_date": "2026-12-16"}
        with agent_volume_scope("MU", unverified=False, intraday_volume_context=unavail_ctx):
            with patch("src.services.history_loader.load_history_df", return_value=(partial_df, "db_cache")):
                vol_unavail = _handle_get_volume_analysis("MU")
        self.assertEqual(vol_unavail["volume_ratio_basis"], "intraday_unavailable")
        self.assertIsNone(vol_unavail["volume_ratio_vs_5d"])
        self.assertIsNone(vol_unavail["volume_ratio_vs_20d"])
        self.assertNotEqual(vol_unavail["pattern"], "近期明显缩量")

        self.assertEqual(localize_volume_status("盘中量能无法判断", "en"), "Intraday Volume Unavailable")
        self.assertEqual(localize_volume_status("盘中量能无法判断", "ko"), "장중 거래량 판단 불가")
        self.assertEqual(localize_volume_status("Intraday Volume Unavailable", "zh"), "盘中量能无法判断")

    def test_zero_filled_missing_volume_minute_bars_with_prices_fail_closed(self) -> None:
        from data_provider.base import DataFetcherManager
        from data_provider.yfinance_fetcher import YfinanceFetcher
        from src.core.intraday_volume import compute_us_intraday_rvol
        from src.stock_analyzer import VolumeStatus

        tz = ZoneInfo("America/New_York")
        now_et = datetime(2026, 12, 16, 9, 45, tzinfo=tz)
        phase = build_market_phase_context(market="us", current_time=now_et).to_dict()
        prior_days = [
            date(2026, 12, 9),
            date(2026, 12, 10),
            date(2026, 12, 11),
            date(2026, 12, 14),
            date(2026, 12, 15),
        ]

        def _build_price_and_volume_5m(today_vols: list[int], *, corrupt_prior: bool = False) -> pd.DataFrame:
            rows = []
            idx = []
            for d in prior_days:
                open_dt = datetime(d.year, d.month, d.day, 9, 30, tzinfo=tz)
                for slot in range(3):
                    idx.append(open_dt + timedelta(minutes=5 * slot))
                    vol = 0 if (corrupt_prior and d == date(2026, 12, 15) and slot == 1) else 100
                    rows.append(
                        {"Open": 100.0 + slot, "High": 101.0 + slot, "Low": 99.5 + slot, "Close": 100.5 + slot, "Volume": vol}
                    )
            today_open = datetime(2026, 12, 16, 9, 30, tzinfo=tz)
            for slot, vol in enumerate(today_vols):
                idx.append(today_open + timedelta(minutes=5 * slot))
                rows.append(
                    {"Open": 105.0 + slot, "High": 106.0 + slot, "Low": 104.5 + slot, "Close": 105.5 + slot, "Volume": vol}
                )
            return pd.DataFrame(rows, index=pd.DatetimeIndex(idx))

        # 1. Middle bar (09:35) has OHLC prices present and Volume=0 (yfinance fillna(0) for missing volume):
        # Must NOT compute 200 / 300 = 0.667 (SHRINK_VOLUME_UP, 6/15 pts); must fail closed & skip volume scoring.
        sdk_middle_zero = _build_price_and_volume_5m([100, 0, 100, 50])
        manager = DataFetcherManager.__new__(DataFetcherManager)
        manager._fetchers = [YfinanceFetcher.__new__(YfinanceFetcher)]
        with patch("yfinance.Ticker") as mock_ticker:
            mock_ticker.return_value.history.return_value = sdk_middle_zero
            fetched_5m = manager.get_intraday_bars("MU")
        self.assertIsNotNone(fetched_5m)
        self.assertTrue(pd.isna(fetched_5m.iloc[-3]["Volume"]))

        # Verify both sanitized YfinanceFetcher output and raw SDK DataFrame fail closed identically.
        for candidate_5m in (fetched_5m, sdk_middle_zero):
            rvol_mid = compute_us_intraday_rvol(candidate_5m, market_now=now_et, session_date=date(2026, 12, 16))
            self.assertEqual(rvol_mid.basis, "intraday_unavailable")
            self.assertIsNone(rvol_mid.ratio)
            self.assertEqual(rvol_mid.reason, "incomplete_today_intraday_bars")

        sessions = self._mu_daily_sessions()
        hist_df = _make_us_daily_df(sessions[:-1], full_day_volume=3000, last_day_volume=3000)
        quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.FALLBACK,
            price=784.13,
            open_price=755.0,
            high=786.0,
            low=750.0,
            pre_close=743.25,
            volume=200,
            change_pct=5.50,
            quote_date="2026-12-16",
        )
        self.pipeline.fetcher_manager.get_intraday_bars.return_value = sdk_middle_zero
        with patch("src.core.pipeline.get_market_now", return_value=now_et):
            augmented = self.pipeline._augment_historical_with_realtime(
                hist_df, quote, "MU", market="us", market_phase_context=phase,
            )
            trend = self.pipeline.trend_analyzer.analyze(augmented, "MU")
        self.assertEqual(trend.volume_ratio_basis, "intraday_unavailable")
        self.assertIsNone(trend.volume_ratio_5d)
        self.assertEqual(trend.volume_status, VolumeStatus.UNAVAILABLE)
        self.assertNotEqual(trend.volume_status, VolumeStatus.SHRINK_VOLUME_UP)

        # 2. Trailing completed bar (09:40, confirmed by 09:45 arrival) with prices and Volume=0 must also fail closed, not shrink window to 09:40.
        sdk_trailing_zero = _build_price_and_volume_5m([100, 100, 0, 50])
        rvol_trail = compute_us_intraday_rvol(sdk_trailing_zero, market_now=now_et, session_date=date(2026, 12, 16))
        self.assertEqual(rvol_trail.basis, "intraday_unavailable")
        self.assertIsNone(rvol_trail.ratio)

        # 3. Prior session bar with prices and Volume=0 is rejected from baseline (< 5 clean prior sessions -> unavailable).
        sdk_prior_zero = _build_price_and_volume_5m([100, 100, 100, 50], corrupt_prior=True)
        rvol_prior = compute_us_intraday_rvol(sdk_prior_zero, market_now=now_et, session_date=date(2026, 12, 16))
        self.assertEqual(rvol_prior.basis, "intraday_unavailable")
        self.assertEqual(rvol_prior.reason, "insufficient_historical_intraday_sessions")

        # 4. An in-progress bar starting at 09:45 with Volume=0 is outside [09:30, 09:45) and keeps valid ratio=1.0.
        sdk_in_progress_zero = _build_price_and_volume_5m([100, 100, 100, 0])
        rvol_ok = compute_us_intraday_rvol(sdk_in_progress_zero, market_now=now_et, session_date=date(2026, 12, 16))
        self.assertEqual(rvol_ok.basis, "intraday_rvol_5d")
        self.assertAlmostEqual(rvol_ok.ratio, 1.0, places=4)

    def test_agent_analyze_trend_handles_provider_timestamp_dates_plus_python_date_partial_bar(self) -> None:
        from data_provider.yfinance_fetcher import YfinanceFetcher
        from src.agent.tools.analysis_tools import _handle_analyze_trend, _handle_get_volume_analysis
        from src.services.history_loader import (
            agent_volume_scope,
            reset_frozen_target_date,
            set_frozen_target_date,
        )
        from src.storage import StockDaily

        now_et = datetime(2026, 12, 16, 11, 15, tzinfo=ZoneInfo("America/New_York"))
        phase = build_market_phase_context(market="us", current_time=now_et).to_dict()
        all_sessions = list(
            build_market_phase_context(market="us", current_time=now_et).session_date
            and __import__("src.core.trading_calendar", fromlist=["get_exchange_sessions_in_range"])
            .get_exchange_sessions_in_range("us", date(2026, 9, 15), date(2026, 12, 16))
        )
        closed_sessions_40 = all_sessions[-41:-1]  # 40 completed sessions ending 2026-12-15
        local_closed_25 = closed_sessions_40[-25:]  # < 30 bars in local DB triggers provider fallback

        # Build local DB history (Python datetime.date) + today's intraday augmentation (partial_bar has Python date).
        local_hist_df = _make_us_daily_df(local_closed_25, full_day_volume=44_500_000, last_day_volume=44_500_000)
        bars_5m = _make_us_5m_bars(
            self.MU_PRIOR_WINDOW_TOTALS,
            bars_in_window=21,
            include_in_progress_bar_for_day=date(2026, 12, 16),
        )
        self.pipeline.fetcher_manager.get_intraday_bars.return_value = bars_5m
        quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.FALLBACK,
            price=784.13,
            open_price=755.0,
            high=786.0,
            low=750.0,
            pre_close=float(local_hist_df.iloc[-1]["close"]),
            volume=17_829_051,
            change_pct=5.50,
            quote_date="2026-12-16",
        )
        with patch("src.core.pipeline.get_market_now", return_value=now_et):
            augmented = self.pipeline._augment_historical_with_realtime(
                local_hist_df, quote, "MU", market="us", market_phase_context=phase,
            )
        scoped_ctx = augmented.attrs["intraday_volume_context"]
        self.assertIsInstance(scoped_ctx["partial_bar"]["date"], date)
        self.assertNotIsInstance(scoped_ctx["partial_bar"]["date"], datetime)

        # Build real YfinanceFetcher._clean_data output so date column is genuine pandas datetime64[ns] (Timestamp).
        yf_fetcher = YfinanceFetcher()
        raw_yf_daily = pd.DataFrame(
            {
                "Open": [700.0 + i for i in range(len(closed_sessions_40))],
                "High": [703.0 + i for i in range(len(closed_sessions_40))],
                "Low": [698.0 + i for i in range(len(closed_sessions_40))],
                "Close": [701.0 + i for i in range(len(closed_sessions_40))],
                "Volume": [44_500_000 for _ in closed_sessions_40],
            },
            index=pd.DatetimeIndex([d.isoformat() for d in closed_sessions_40]),
        )
        provider_df = yf_fetcher._clean_data(yf_fetcher._normalize_data(raw_yf_daily, "MU"))
        self.assertTrue(pd.api.types.is_datetime64_any_dtype(provider_df["date"]))
        self.assertIsInstance(provider_df["date"].iloc[-1], pd.Timestamp)

        local_db_bars = [
            StockDaily(
                code="MU",
                date=row["date"],
                open=row["open"],
                high=row["high"],
                low=row["low"],
                close=row["close"],
                volume=row["volume"],
                updated_at=datetime(row["date"].year, row["date"].month, row["date"].day, 17, 0),
            )
            for row in local_hist_df.to_dict(orient="records")
        ]

        with agent_volume_scope("MU", unverified=False, intraday_volume_context=scoped_ctx):
            token = set_frozen_target_date(date(2026, 12, 15))
            try:
                with patch("src.storage.get_db") as mock_db, patch(
                    "src.services.history_loader._get_fetcher_manager"
                ) as mock_fm:
                    mock_db.return_value.get_data_range.return_value = local_db_bars
                    mock_fm.return_value.get_daily_data.return_value = (provider_df, "YfinanceFetcher")

                    trend_payload = _handle_analyze_trend("MU")
                    vol_payload = _handle_get_volume_analysis("MU", days=20)
            finally:
                reset_frozen_target_date(token)

        self.assertNotIn("error", trend_payload)
        self.assertEqual(trend_payload["source"], "YfinanceFetcher")
        self.assertEqual(trend_payload["data_date"], "2026-12-16")
        self.assertEqual(trend_payload["volume_ratio_basis"], "intraday_rvol_5d")
        self.assertEqual(trend_payload["volume_ratio_5d"], 0.91)
        self.assertNotIn("error", vol_payload)
        self.assertEqual(vol_payload["volume_ratio_vs_5d"], 0.91)
        self.assertEqual(vol_payload["period_days"], 20)

    def test_prior_session_quote_is_not_stamped_today_or_merged_with_today_intraday_rvol(self) -> None:
        from src.agent.tools.data_tools import _handle_get_realtime_quote
        from src.services.history_loader import agent_volume_scope
        from src.services.history_service import HistoryService
        from src.stock_analyzer import VolumeStatus
        from src.storage import StockDaily

        now_et = datetime(2026, 12, 16, 11, 15, tzinfo=ZoneInfo("America/New_York"))
        phase = build_market_phase_context(market="us", current_time=now_et).to_dict()
        sessions = self._mu_daily_sessions()
        hist_df = _make_us_daily_df(sessions[:-1], full_day_volume=44_500_000, last_day_volume=44_500_000)
        yesterday_close = float(hist_df.iloc[-1]["close"])

        # Today's 5m feed already shows heavy volume (1.6x prior 5-day same-time average = 31,416,383).
        heavy_totals = dict(self.MU_PRIOR_WINDOW_TOTALS)
        prior_avg = sum(v for d, v in heavy_totals.items() if d < date(2026, 12, 16)) / 5.0
        heavy_totals[date(2026, 12, 16)] = int(round(prior_avg * 1.60))
        bars_5m = _make_us_5m_bars(
            heavy_totals,
            bars_in_window=21,
            include_in_progress_bar_for_day=date(2026, 12, 16),
        )
        self.pipeline.fetcher_manager.get_intraday_bars.return_value = bars_5m

        stale_quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.FALLBACK,
            price=yesterday_close,
            open_price=yesterday_close - 2.0,
            high=yesterday_close + 1.0,
            low=yesterday_close - 3.0,
            pre_close=float(hist_df.iloc[-2]["close"]),
            volume=44_500_000,
            change_pct=0.27,
            volume_ratio=1.00,
            quote_date="2026-12-15",
        )

        # Case A: No 2026-12-16 partial bar in DB — stale 2026-12-15 quote must NOT fabricate a 2026-12-16 bar
        # or pair yesterday's close against itself with today's 1.6x RVOL (which previously produced HEAVY_VOLUME_DOWN).
        self.pipeline.fetcher_manager.get_intraday_bars.reset_mock()
        with patch("src.core.pipeline.get_market_now", return_value=now_et):
            unchanged = self.pipeline._augment_historical_with_realtime(
                hist_df, stale_quote, "MU", market="us", market_phase_context=phase,
            )
        self.assertEqual(len(unchanged), len(hist_df))
        self.assertEqual(unchanged["date"].max(), date(2026, 12, 15))
        self.assertNotIn("intraday_volume_context", unchanged.attrs)
        self.pipeline.fetcher_manager.get_intraday_bars.assert_not_called()
        closed_trend = self.pipeline.trend_analyzer.analyze(unchanged, "MU")
        self.assertEqual(closed_trend.volume_ratio_basis, "daily_5d")
        self.assertNotEqual(closed_trend.volume_status, VolumeStatus.HEAVY_VOLUME_DOWN)

        # Case B: DB DOES hold today's 2026-12-16 rallying partial bar (+5.5%), while quote fallback returned 2026-12-15.
        today_close = round(yesterday_close * 1.055, 2)
        db_today_bar = StockDaily(
            code="MU",
            date=date(2026, 12, 16),
            open=yesterday_close + 2.0,
            high=today_close + 1.0,
            low=yesterday_close + 1.0,
            close=today_close,
            volume=heavy_totals[date(2026, 12, 16)],
            updated_at=now_et - timedelta(minutes=5),
        )
        self.pipeline.db = MagicMock()
        self.pipeline.db.get_data_range.return_value = [db_today_bar]
        from src.services.history_loader import reset_frozen_target_date, set_frozen_target_date

        token = set_frozen_target_date(date(2026, 12, 15))
        try:
            with patch("src.core.pipeline.get_market_now", return_value=now_et):
                recovered_df = self.pipeline._augment_historical_with_realtime(
                    hist_df, stale_quote, "MU", market="us", market_phase_context=phase,
                )
                recovered_df = self.pipeline._apply_us_intraday_volume_context(
                    recovered_df, "MU", market="us", market_phase_context=phase,
                )
                intraday_trend = self.pipeline.trend_analyzer.analyze(recovered_df, "MU")
                enhanced = self.pipeline._enhance_context(
                    {
                        "code": "MU",
                        "date": "2026-12-16",
                        "today": db_today_bar.to_dict(),
                        "yesterday": hist_df.iloc[-1].to_dict(),
                    },
                    stale_quote,
                    None,
                    intraday_trend,
                    stock_name="Micron Technology",
                    fundamental_context={"status": "not_supported"},
                    market_phase_context=phase,
                )
        finally:
            reset_frozen_target_date(token)

        self.assertEqual(intraday_trend.volume_ratio_basis, "intraday_rvol_5d")
        self.assertAlmostEqual(intraday_trend.volume_ratio_5d, 1.60, places=2)
        self.assertEqual(intraday_trend.volume_status, VolumeStatus.HEAVY_VOLUME_UP)
        self.assertEqual(str(enhanced["today"]["date"]), "2026-12-16")
        self.assertEqual(enhanced["today"]["close"], today_close)
        # Stale 2026-12-15 realtime quote must keep its own volume_ratio, not today's 1.60 intraday RVOL.
        self.assertEqual(enhanced["realtime"]["volume_ratio"], 1.00)
        self.assertNotIn("盘中同期量比", enhanced["realtime"]["volume_ratio_desc"])

        scoped_ctx = recovered_df.attrs["intraday_volume_context"]
        with agent_volume_scope("MU", unverified=False, intraday_volume_context=scoped_ctx):
            with patch("src.agent.tools.data_tools._get_fetcher_manager") as mock_mgr, \
                 patch("src.core.trading_calendar.get_market_now", return_value=now_et):
                mock_mgr.return_value.get_realtime_quote.return_value = stale_quote
                agent_rt = _handle_get_realtime_quote("MU")
        self.assertTrue(agent_rt.get("is_stale_for_session"))
        self.assertTrue(agent_rt.get("is_stale"))
        self.assertEqual(agent_rt.get("quote_date"), "2026-12-15")
        self.assertEqual(agent_rt.get("resolved_quote_date"), "2026-12-15")
        self.assertEqual(agent_rt.get("target_session_date"), "2026-12-16")
        self.assertIsNone(agent_rt["price"])
        self.assertIsNone(agent_rt["change_pct"])
        self.assertIsNone(agent_rt["volume_ratio"])
        self.assertNotIn("volume_ratio_basis", agent_rt)

        # Standalone (unscoped) cold-cache Agent call during 2026-12-16 11:15 ET must reject stale quote identically.
        with patch("src.agent.tools.data_tools._get_fetcher_manager") as mock_mgr, \
             patch("src.core.trading_calendar.get_market_now", return_value=now_et):
            mock_mgr.return_value.get_realtime_quote.return_value = stale_quote
            standalone_stale_rt = _handle_get_realtime_quote("MU")
        self.assertTrue(standalone_stale_rt.get("is_stale_for_session"))
        self.assertTrue(standalone_stale_rt.get("is_stale"))
        self.assertEqual(standalone_stale_rt.get("quote_date"), "2026-12-15")
        self.assertEqual(standalone_stale_rt.get("resolved_quote_date"), "2026-12-15")
        self.assertEqual(standalone_stale_rt.get("target_session_date"), "2026-12-16")
        self.assertIsNone(standalone_stale_rt["price"])
        self.assertIsNone(standalone_stale_rt["change_pct"])
        self.assertIsNone(standalone_stale_rt["volume_ratio"])
        self.assertNotIn("volume_ratio_basis", standalone_stale_rt)

        history_svc = HistoryService.__new__(HistoryService)
        snapshot = {
            "enhanced_context": enhanced,
            "realtime_quote_raw": stale_quote.to_dict(),
        }
        extracted_fields = history_svc._extract_history_market_fields(snapshot)
        self.assertEqual(extracted_fields["current_price"], today_close)
        self.assertEqual(extracted_fields["volume_ratio"], 1.60)

        # Case C: Saved Agent history snapshot (where _without_runtime_prompt_context strips market_phase_context
        # and initial_context lacks today/date) persisted to real in-memory SQLite and read via get_history_list.
        from src.analyzer import AnalysisResult
        from src.core.intraday_volume import aligned_quote_fields
        from src.market_phase_summary import render_market_phase_summary
        from src.storage import DatabaseManager

        agent_quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.FALLBACK,
            price=100.0,
            change_pct=-1.0,
            volume=44_500_000,
            volume_ratio=1.00,
            quote_date="2026-12-15",
        )
        # Also cover a prior-session post-market UTC timestamp crossing midnight (2026-12-15 19:30 ET == 2026-12-16T00:30:00Z).
        utc_midnight_prior_quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.FALLBACK,
            price=100.0,
            change_pct=-1.0,
            volume=44_500_000,
            volume_ratio=1.00,
            provider_timestamp="2026-12-16T00:30:00+00:00",
        )
        self.pipeline.analysis_skills = None
        for q_candidate in (agent_quote, utc_midnight_prior_quote):
            initial_context = {
                "stock_code": "MU",
                "stock_name": "Micron Technology",
                "report_type": "detailed",
                "report_language": "zh",
                "market_phase_context": phase,
                "realtime_quote": self.pipeline._safe_to_dict(q_candidate),
                "trend_result": self.pipeline._safe_to_dict(intraday_trend),
            }
            initial_context["realtime_quote"] = {
                **initial_context["realtime_quote"],
                **aligned_quote_fields(scoped_ctx, quote=initial_context["realtime_quote"]),
            }
            for phase_summary in (render_market_phase_summary(phase), None):
                agent_snapshot = self.pipeline._build_context_snapshot(
                    enhanced_context={
                        **self.pipeline._without_runtime_prompt_context(initial_context),
                        "stock_name": "Micron Technology",
                    },
                    news_content=None,
                    realtime_quote=q_candidate,
                    chip_data=None,
                    market_phase_summary=phase_summary,
                )
                self.assertNotIn("market_phase_context", agent_snapshot["enhanced_context"])
                self.assertNotIn("today", agent_snapshot["enhanced_context"])
                self.assertNotIn("date", agent_snapshot["enhanced_context"])

                DatabaseManager.reset_instance()
                self.addCleanup(DatabaseManager.reset_instance)
                mem_db = DatabaseManager("sqlite:///:memory:")
                saved_id = mem_db.save_analysis_history(
                    result=AnalysisResult(
                        code="MU",
                        name="Micron Technology",
                        sentiment_score=65,
                        trend_prediction="看多",
                        operation_advice="买入",
                        analysis_summary="Intraday test",
                    ),
                    query_id="agent-stale-quote-q1",
                    report_type="detailed",
                    news_content=None,
                    context_snapshot=agent_snapshot,
                    save_snapshot=True,
                )
                self.assertGreater(saved_id, 0)
                listed = HistoryService(db_manager=mem_db).get_history_list(stock_code="MU", page=1, limit=10)
                self.assertEqual(len(listed["items"]), 1)
                row_item = listed["items"][0]
                self.assertEqual(row_item["current_price"], 100.0)
                self.assertEqual(row_item["change_pct"], -1.0)
                self.assertEqual(row_item["volume_ratio"], 1.00)

    def test_agent_volume_analysis_excludes_older_cached_partial_bars_from_completed_window(self) -> None:
        from src.agent.tools.analysis_tools import _handle_get_volume_analysis
        from src.services.history_loader import agent_volume_scope, cached_daily_frame
        from src.storage import StockDaily

        tz = ZoneInfo("America/New_York")
        # 6 prior US trading sessions + today (2026-12-16 intraday):
        # 5 are genuine post-close bars, while 2026-12-11 was cached 1 hour after open (10:30 ET) and never replaced.
        completed_specs = [
            (date(2026, 12, 7), 100.0, 900_000),
            (date(2026, 12, 8), 103.0, 1_500_000),   # up
            (date(2026, 12, 9), 101.0, 800_000),     # down
            (date(2026, 12, 10), 106.0, 1_700_000),  # up
            (date(2026, 12, 14), 104.0, 700_000),    # down
            (date(2026, 12, 15), 109.0, 1_800_000),  # up
        ]
        clean_bars = [
            StockDaily(
                code="MU",
                date=d,
                open=c - 1.0,
                high=c + 1.5,
                low=c - 1.5,
                close=c,
                volume=v,
                updated_at=datetime(d.year, d.month, d.day, 17, 0, tzinfo=tz),
            )
            for d, c, v in completed_specs
        ]
        stale_early_bar = StockDaily(
            code="MU",
            date=date(2026, 12, 11),
            open=106.0,
            high=106.5,
            low=105.0,
            close=105.2,
            volume=90_000,  # 1-hour partial volume snapshot that would severely distort 5d stats if included
            updated_at=datetime(2026, 12, 11, 10, 30, tzinfo=tz),
        )
        today_partial_bar = StockDaily(
            code="MU",
            date=date(2026, 12, 16),
            open=110.0,
            high=113.0,
            low=109.5,
            close=112.5,
            volume=420_000,
            updated_at=datetime(2026, 12, 16, 11, 15, tzinfo=tz),
        )

        bars_with_stale = sorted(clean_bars + [stale_early_bar, today_partial_bar], key=lambda b: b.date)
        bars_without_stale = sorted(clean_bars + [today_partial_bar], key=lambda b: b.date)

        frame_with_stale = cached_daily_frame(bars_with_stale)
        frame_without_stale = cached_daily_frame(bars_without_stale)
        stale_mask = frame_with_stale["date"] == date(2026, 12, 11)
        self.assertTrue(bool(frame_with_stale.loc[stale_mask, "is_partial_bar"].iloc[0]))

        scoped_ctx = {
            "ratio": 1.12,
            "basis": "intraday_rvol_5d",
            "window_label": "09:30-11:15 ET",
            "session_date": "2026-12-16",
        }
        with agent_volume_scope("MU", unverified=False, intraday_volume_context=scoped_ctx):
            with patch("src.services.history_loader.load_history_df", return_value=(frame_with_stale, "db_cache")):
                actual = _handle_get_volume_analysis("MU", days=5)
            with patch("src.services.history_loader.load_history_df", return_value=(frame_without_stale, "db_cache")):
                expected = _handle_get_volume_analysis("MU", days=5)

            # Only 4 completed bars + 1 stale early partial bar + today's partial bar -> must report < 5 completed days.
            insufficient_frame = cached_daily_frame(
                sorted(clean_bars[-4:] + [stale_early_bar, today_partial_bar], key=lambda b: b.date)
            )
            with patch("src.services.history_loader.load_history_df", return_value=(insufficient_frame, "db_cache")):
                insufficient = _handle_get_volume_analysis("MU", days=5)

        self.assertNotIn("error", actual)
        self.assertEqual(actual["period_days"], 5)
        for key in (
            "avg_volume_5d",
            "avg_volume_20d",
            "avg_up_day_volume",
            "avg_down_day_volume",
            "volume_price_corr",
            "pattern",
            "volume_ratio_vs_5d",
            "volume_ratio_basis",
        ):
            self.assertEqual(actual[key], expected[key], f"Mismatch on {key}")
        self.assertIn("error", insufficient)

    def test_delayed_feed_excludes_in_progress_trailing_bar_from_same_time_rvol(self) -> None:
        from data_provider.base import DataFetcherManager
        from data_provider.yfinance_fetcher import YfinanceFetcher
        from src.core.intraday_volume import compute_us_intraday_rvol
        from src.stock_analyzer import VolumeStatus

        tz = ZoneInfo("America/New_York")
        prior_days = [
            date(2026, 12, 9),
            date(2026, 12, 10),
            date(2026, 12, 11),
            date(2026, 12, 14),
            date(2026, 12, 15),
        ]

        def _build_delayed_feed(today_slots: list[int]) -> pd.DataFrame:
            rows = []
            idx = []
            for d in prior_days:
                open_dt = datetime(d.year, d.month, d.day, 9, 30, tzinfo=tz)
                for slot in range(4):
                    idx.append(open_dt + timedelta(minutes=5 * slot))
                    rows.append({"Open": 100.0, "High": 101.0, "Low": 99.5, "Close": 100.5, "Volume": 100})
            today_open = datetime(2026, 12, 16, 9, 30, tzinfo=tz)
            for slot, vol in enumerate(today_slots):
                idx.append(today_open + timedelta(minutes=5 * slot))
                rows.append({"Open": 105.0, "High": 106.0, "Low": 104.5, "Close": 105.8, "Volume": vol})
            return pd.DataFrame(rows, index=pd.DatetimeIndex(idx))

        # Scenario from OR-COR-b8137d0b:
        # Analysis clock is 09:52 ET (and also 09:42 ET), delayed feed updated only to 09:37 ET:
        # 09:30 completed bar has Volume=100; 09:35 in-progress bar has accumulated Volume=20 so far.
        raw_delayed = _build_delayed_feed([100, 20])
        feed_cutoff_dt = datetime(2026, 12, 16, 9, 37, 14, tzinfo=tz)

        # 1. Direct in-memory call without provider_cutoff across exact 09:40:00 boundary, 09:40:01, 09:42, 09:52,
        # plus explicit provider_cutoff=09:40:00 at 09:52 and standalone non-grid tick at 09:51:40:
        for eval_now, explicit_cutoff, extra_tick in (
            (datetime(2026, 12, 16, 9, 40, 0, tzinfo=tz), None, False),
            (datetime(2026, 12, 16, 9, 40, 1, tzinfo=tz), None, False),
            (datetime(2026, 12, 16, 9, 42, 0, tzinfo=tz), None, False),
            (datetime(2026, 12, 16, 9, 52, 0, tzinfo=tz), None, False),
            (datetime(2026, 12, 16, 9, 52, 0, tzinfo=tz), datetime(2026, 12, 16, 9, 40, 0, tzinfo=tz), False),
            (datetime(2026, 12, 16, 9, 52, 0, tzinfo=tz), None, True),
        ):
            feed_df = raw_delayed.copy()
            if extra_tick:
                tick_df = pd.DataFrame(
                    [{"Open": 105.9, "High": 106.0, "Low": 105.8, "Close": 105.9, "Volume": 5}],
                    index=pd.DatetimeIndex([datetime(2026, 12, 16, 9, 51, 40, tzinfo=tz)]),
                )
                feed_df = pd.concat([feed_df, tick_df])
            rvol_raw = compute_us_intraday_rvol(
                feed_df,
                market_now=eval_now,
                provider_cutoff=explicit_cutoff,
                session_date=date(2026, 12, 16),
            )
            self.assertEqual(rvol_raw.basis, "intraday_rvol_5d")
            self.assertEqual(rvol_raw.window_label, "09:30-09:35 ET")
            self.assertEqual(rvol_raw.bars_used, 1)
            self.assertAlmostEqual(rvol_raw.ratio, 1.00, places=4)

        # 2. End-to-end through YfinanceFetcher.get_us_intraday_bars with Yahoo _history_metadata (regularMarketTime + lastTrade):
        manager = DataFetcherManager.__new__(DataFetcherManager)
        manager._fetchers = [YfinanceFetcher.__new__(YfinanceFetcher)]
        for meta in (
            {"exchangeTimezoneName": "America/New_York", "regularMarketTime": int(feed_cutoff_dt.timestamp())},
            {
                "exchangeTimezoneName": "America/New_York",
                "regularMarketTime": int(feed_cutoff_dt.timestamp()),
                "lastTrade": {"Price": 105.8, "Time": pd.Timestamp(feed_cutoff_dt)},
            },
            # Quote-level regularMarketTime is live (09:51:40 ET) while the 5m bar array is 15-minute delayed:
            {
                "exchangeTimezoneName": "America/New_York",
                "regularMarketTime": int(datetime(2026, 12, 16, 9, 51, 40, tzinfo=tz).timestamp()),
            },
        ):
            fake_ticker = MagicMock()
            fake_ticker.history.return_value = raw_delayed.copy()
            fake_ticker._price_history = SimpleNamespace(_history_metadata=meta)
            with patch("yfinance.Ticker", return_value=fake_ticker):
                yf_bars = manager.get_intraday_bars("MU")
            self.assertIsNotNone(yf_bars)
            self.assertIn("provider_cutoff", yf_bars.attrs)

            for eval_now in (
                datetime(2026, 12, 16, 9, 52, tzinfo=tz),
                datetime(2026, 12, 16, 9, 42, tzinfo=tz),
            ):
                phase = build_market_phase_context(market="us", current_time=eval_now).to_dict()
                sessions = self._mu_daily_sessions()
                hist_df = _make_us_daily_df(sessions[:-1], full_day_volume=10_000, last_day_volume=10_000)
                quote = UnifiedRealtimeQuote(
                    code="MU",
                    name="Micron Technology",
                    source=RealtimeSource.FALLBACK,
                    price=float(hist_df.iloc[-1]["close"]) * 1.03,
                    pre_close=float(hist_df.iloc[-1]["close"]),
                    volume=120,
                    change_pct=3.0,
                    quote_date="2026-12-16",
                )
                self.pipeline.fetcher_manager.get_intraday_bars.return_value = yf_bars
                with patch("src.core.pipeline.get_market_now", return_value=eval_now):
                    aug = self.pipeline._augment_historical_with_realtime(
                        hist_df, quote, "MU", market="us", market_phase_context=phase,
                    )
                    trend = self.pipeline.trend_analyzer.analyze(aug, "MU")
                self.assertEqual(trend.volume_ratio_basis, "intraday_rvol_5d")
                self.assertEqual(trend.volume_ratio_window, "09:30-09:35 ET")
                self.assertAlmostEqual(trend.volume_ratio_5d, 1.00, places=4)
                self.assertEqual(trend.volume_status, VolumeStatus.NORMAL)
                self.assertNotEqual(trend.volume_status, VolumeStatus.SHRINK_VOLUME_UP)

        # 3. Delayed feed at 09:52 ET updated only to 09:33 ET (only in-progress 09:30 bar exists): must fail closed.
        only_first_partial = _build_delayed_feed([20])
        rvol_unavail = compute_us_intraday_rvol(
            only_first_partial,
            market_now=datetime(2026, 12, 16, 9, 52, tzinfo=tz),
            session_date=date(2026, 12, 16),
        )
        self.assertEqual(rvol_unavail.basis, "intraday_unavailable")
        self.assertIsNone(rvol_unavail.ratio)

    def test_flat_close_with_heavy_or_shrink_rvol_reports_neutral_flat_status_without_down_bias(self) -> None:
        from src.report_language import localize_volume_status
        from src.stock_analyzer import VolumeStatus

        now_et = datetime(2026, 12, 16, 11, 15, tzinfo=ZoneInfo("America/New_York"))
        phase = build_market_phase_context(market="us", current_time=now_et).to_dict()
        sessions = self._mu_daily_sessions()
        hist_df = _make_us_daily_df(sessions[:-1], full_day_volume=44_500_000, last_day_volume=44_500_000)
        prev_close = float(hist_df.iloc[-1]["close"])
        prior_avg = sum(v for d, v in self.MU_PRIOR_WINDOW_TOTALS.items() if d < date(2026, 12, 16)) / 5.0

        def _analyze_flat_with_rvol(mult: float):
            totals = dict(self.MU_PRIOR_WINDOW_TOTALS)
            totals[date(2026, 12, 16)] = int(round(prior_avg * mult))
            bars_5m = _make_us_5m_bars(
                totals,
                bars_in_window=21,
                include_in_progress_bar_for_day=date(2026, 12, 16),
            )
            self.pipeline.fetcher_manager.get_intraday_bars.return_value = bars_5m
            flat_quote = UnifiedRealtimeQuote(
                code="MU",
                name="Micron Technology",
                source=RealtimeSource.FALLBACK,
                price=prev_close,
                open_price=prev_close,
                high=prev_close + 1.0,
                low=prev_close - 1.0,
                pre_close=prev_close,
                volume=totals[date(2026, 12, 16)],
                change_pct=0.0,
                quote_date="2026-12-16",
            )
            with patch("src.core.pipeline.get_market_now", return_value=now_et):
                aug = self.pipeline._augment_historical_with_realtime(
                    hist_df, flat_quote, "MU", market="us", market_phase_context=phase,
                )
                trend_res = self.pipeline.trend_analyzer.analyze(aug, "MU")
                enh = self.pipeline._enhance_context(
                    {
                        "code": "MU",
                        "date": "2026-12-15",
                        "today": hist_df.iloc[-1].to_dict(),
                        "yesterday": hist_df.iloc[-2].to_dict(),
                    },
                    flat_quote,
                    None,
                    trend_res,
                    stock_name="Micron Technology",
                    fundamental_context={"status": "not_supported"},
                    market_phase_context=phase,
                )
            return trend_res, enh

        trend_heavy, enh_heavy = _analyze_flat_with_rvol(1.60)
        trend_shrink, enh_shrink = _analyze_flat_with_rvol(0.60)
        trend_normal, _ = _analyze_flat_with_rvol(1.00)

        self.assertEqual(trend_heavy.volume_status, VolumeStatus.HEAVY_VOLUME_FLAT)
        self.assertIn("放量平盘", trend_heavy.volume_trend)
        self.assertNotIn("放量下跌", trend_heavy.volume_trend)
        self.assertFalse(any("放量下跌" in r for r in trend_heavy.risk_factors))

        self.assertEqual(trend_shrink.volume_status, VolumeStatus.SHRINK_VOLUME_FLAT)
        self.assertIn("缩量平盘", trend_shrink.volume_trend)
        self.assertNotIn("缩量回调", trend_shrink.volume_trend)
        self.assertFalse(any("缩量回调" in r for r in trend_shrink.signal_reasons))

        # Neither flat-close branch may inject opposite directional scores (0 vs 15); both receive neutral 10 pts.
        self.assertEqual(trend_heavy.signal_score, trend_normal.signal_score)
        self.assertEqual(trend_shrink.signal_score, trend_normal.signal_score)

        analyzer = GeminiAnalyzer.__new__(GeminiAnalyzer)
        prompt_heavy_zh = analyzer._format_prompt(enh_heavy, "Micron Technology", report_language="zh")
        prompt_heavy_en = analyzer._format_prompt(enh_heavy, "Micron Technology", report_language="en")
        self.assertIn("| 量能状态 | 放量平盘 |", prompt_heavy_zh)
        self.assertIn("| Volume Status | Heavy Volume Flat |", prompt_heavy_en)
        self.assertNotIn("盘中同期放量下跌", prompt_heavy_zh)
        self.assertNotIn("⚠️ 放量下跌", prompt_heavy_zh)
        self.assertNotIn("Heavy Volume Down", prompt_heavy_en)

        prompt_shrink_zh = analyzer._format_prompt(enh_shrink, "Micron Technology", report_language="zh")
        prompt_shrink_en = analyzer._format_prompt(enh_shrink, "Micron Technology", report_language="en")
        self.assertIn("| 量能状态 | 缩量平盘 |", prompt_shrink_zh)
        self.assertIn("| Volume Status | Light Volume Flat |", prompt_shrink_en)
        self.assertNotIn("盘中同期缩量回调", prompt_shrink_zh)
        self.assertNotIn("主力洗盘", prompt_shrink_zh)
        self.assertNotIn("Light Volume Pullback", prompt_shrink_en)

        self.assertEqual(localize_volume_status("放量平盘", "en"), "Heavy Volume Flat")
        self.assertEqual(localize_volume_status("放量平盘", "ko"), "거래량 증가 보합")
        self.assertEqual(localize_volume_status("거래량 증가 보합", "en"), "Heavy Volume Flat")
        self.assertEqual(localize_volume_status("缩量平盘", "en"), "Light Volume Flat")
        self.assertEqual(localize_volume_status("缩量平盘", "ko"), "거래량 감소 보합")
        self.assertEqual(localize_volume_status("거래량 감소 보합", "zh"), "缩量平盘")

        from src.stock_analyzer import is_trend_result_populated

        self.assertFalse(
            is_trend_result_populated({"signal_score": 0, "volume_ratio_session_date": "2026-12-16"})
        )

    def test_codex_round1_adversarial_edge_cases_end_to_end(self) -> None:
        from src.agent.tools.analysis_tools import (
            _concat_aligned_partial_bar,
            _extract_latest_bar_date,
            _handle_analyze_trend,
            _handle_get_volume_analysis,
        )
        from src.agent.tools.data_tools import _handle_get_analysis_context
        from src.core import trading_calendar
        from src.quant_factors import compute_quant_factors
        from src.services.history_loader import (
            agent_volume_scope,
            reset_frozen_target_date,
            set_frozen_target_date,
        )
        from src.services.history_service import HistoryService
        from src.stock_analyzer import StockTrendAnalyzer, VolumeStatus, is_trend_result_populated
        from src.storage import DatabaseManager, StockDaily

        tz = ZoneInfo("America/New_York")
        now_et = datetime(2026, 12, 16, 11, 15, tzinfo=tz)
        phase = build_market_phase_context(market="us", current_time=now_et).to_dict()
        sessions = self._mu_daily_sessions()
        hist_df = _make_us_daily_df(sessions[:-1], full_day_volume=1_000, last_day_volume=1_000)

        # 1. Dateless quote (e.g. yfinance fast_info / Longbridge without timestamp) during US intraday:
        # Must NOT fabricate a 2026-12-16 bar or pair with today's 1.60 intraday RVOL in pipeline or HistoryService.
        dateless_quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.LONGBRIDGE,
            price=100.0,
            change_pct=-1.0,
            volume=44_500_000,
            volume_ratio=1.00,
        )
        self.pipeline.fetcher_manager.get_intraday_bars.reset_mock()
        with patch("src.core.pipeline.get_market_now", return_value=now_et):
            dateless_df = self.pipeline._augment_historical_with_realtime(
                hist_df, dateless_quote, "MU", market="us", market_phase_context=phase,
            )
        self.assertEqual(len(dateless_df), len(hist_df))
        self.assertEqual(dateless_df["date"].max(), date(2026, 12, 15))
        self.pipeline.fetcher_manager.get_intraday_bars.assert_not_called()

        # 2. Agent get_analysis_context & normal _enhance_context strip raw 0.40 fake shrinkage when intraday RVOL is active.
        DatabaseManager.reset_instance()
        self.addCleanup(DatabaseManager.reset_instance)
        mem_db = DatabaseManager("sqlite:///:memory:")
        full_plus_partial = _make_us_daily_df(sessions, full_day_volume=1_000, last_day_volume=400)
        full_plus_partial["volume_ratio"] = [1.0] * (len(sessions) - 1) + [0.40]
        mem_db.save_daily_data(full_plus_partial, "MU", "YfinanceFetcher")
        raw_db_ctx = mem_db.get_analysis_context("MU")
        self.assertEqual(raw_db_ctx["volume_change_ratio"], 0.40)
        self.assertEqual(raw_db_ctx["today"]["volume_ratio"], 0.40)

        scoped_ok = {
            "basis": "intraday_rvol_5d",
            "ratio": 0.91,
            "window_label": "09:30-11:15 ET",
            "session_date": "2026-12-16",
        }
        scoped_na = {"basis": "intraday_unavailable", "ratio": None, "session_date": "2026-12-16"}
        token = set_frozen_target_date(date(2026, 12, 15))
        try:
            with patch("src.agent.tools.data_tools._get_db", return_value=mem_db):
                with agent_volume_scope("MU", unverified=False, intraday_volume_context=scoped_ok):
                    ctx_ok = _handle_get_analysis_context("MU")
                with agent_volume_scope("MU", unverified=False, intraday_volume_context=scoped_na):
                    ctx_na = _handle_get_analysis_context("MU")
        finally:
            reset_frozen_target_date(token)
        self.assertNotIn("volume_change_ratio", ctx_ok)
        self.assertEqual(ctx_ok["today"]["volume_ratio"], 0.91)
        self.assertEqual(ctx_ok["today"]["volume_ratio_basis"], "intraday_rvol_5d")
        self.assertEqual(ctx_ok["today"]["volume_ratio_window"], "09:30-11:15 ET")
        self.assertNotIn("volume_change_ratio", ctx_na)
        self.assertIsNone(ctx_na["today"]["volume_ratio"])
        self.assertEqual(ctx_na["today"]["volume_ratio_basis"], "intraday_unavailable")

        # Normal _enhance_context must also strip orig_today["volume_ratio"] = 0.40.
        bars_5m = _make_us_5m_bars(
            self.MU_PRIOR_WINDOW_TOTALS,
            bars_in_window=21,
            include_in_progress_bar_for_day=date(2026, 12, 16),
        )
        self.pipeline.fetcher_manager.get_intraday_bars.return_value = bars_5m
        live_quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.FALLBACK,
            price=110.0,
            pre_close=float(hist_df.iloc[-1]["close"]),
            volume=400,
            change_pct=5.0,
            quote_date="2026-12-16",
        )
        with patch("src.core.pipeline.get_market_now", return_value=now_et):
            aug_live = self.pipeline._augment_historical_with_realtime(
                hist_df, live_quote, "MU", market="us", market_phase_context=phase,
            )
            trend_live = self.pipeline.trend_analyzer.analyze(aug_live, "MU")
            enh_live = self.pipeline._enhance_context(
                raw_db_ctx,
                live_quote,
                None,
                trend_live,
                stock_name="Micron Technology",
                fundamental_context={"status": "not_supported"},
                market_phase_context=phase,
            )
        self.assertNotIn("volume_change_ratio", enh_live)
        self.assertEqual(enh_live["today"]["volume_ratio"], 0.91)

        # 3. Cached partial last daily bar without intraday_volume_context must fail closed in StockTrendAnalyzer
        # and be stripped in Agent analyze_trend / get_volume_analysis when no intraday scope is active.
        unaligned_partial_df = full_plus_partial.copy()
        unaligned_partial_df["is_partial_bar"] = [False] * (len(sessions) - 1) + [True]
        direct_partial_trend = StockTrendAnalyzer().analyze(unaligned_partial_df, "MU")
        self.assertEqual(direct_partial_trend.volume_ratio_basis, "intraday_unavailable")
        self.assertIsNone(direct_partial_trend.volume_ratio_5d)
        self.assertEqual(direct_partial_trend.volume_status, VolumeStatus.UNAVAILABLE)
        self.assertNotEqual(direct_partial_trend.volume_status, VolumeStatus.SHRINK_VOLUME_UP)

        token2 = set_frozen_target_date(date(2026, 12, 15))
        try:
            with patch(
                "src.services.history_loader.load_history_df",
                return_value=(unaligned_partial_df, "db_cache"),
            ):
                at_closed = _handle_analyze_trend("MU")
                va_closed = _handle_get_volume_analysis("MU", days=5)
        finally:
            reset_frozen_target_date(token2)
        self.assertEqual(at_closed["data_date"], "2026-12-15")
        self.assertFalse(at_closed["is_stale"])
        self.assertNotIn("volume_ratio_basis", at_closed)
        self.assertEqual(at_closed["volume_ratio_5d"], 1.0)
        self.assertEqual(va_closed["volume_ratio_vs_5d"], 1.0)

        # 4. Prior row marked is_partial_bar=True without pre_close must NOT emit HEAVY_VOLUME_FLAT;
        # with verified pre_close it emits HEAVY_VOLUME_UP.
        prev_unclosed_df = hist_df.copy()
        prev_unclosed_df["is_partial_bar"] = [False] * (len(prev_unclosed_df) - 2) + [True, False]
        prev_unclosed_df.loc[prev_unclosed_df.index[-2], "close"] = 100.0
        prev_unclosed_df.loc[prev_unclosed_df.index[-1], "close"] = 110.0
        prev_unclosed_df.loc[prev_unclosed_df.index[-1], "volume"] = 1_600
        undirected_res = StockTrendAnalyzer().analyze(prev_unclosed_df, "MU")
        self.assertEqual(undirected_res.volume_status, VolumeStatus.HEAVY_VOLUME)
        self.assertNotEqual(undirected_res.volume_status, VolumeStatus.HEAVY_VOLUME_FLAT)

        with_preclose_df = prev_unclosed_df.copy()
        with_preclose_df["pre_close"] = [None] * (len(with_preclose_df) - 1) + [100.0]
        directed_res = StockTrendAnalyzer().analyze(with_preclose_df, "MU")
        self.assertEqual(directed_res.volume_status, VolumeStatus.HEAVY_VOLUME_UP)

        # 5. Manual analysis_phase="postmarket"/"premarket" during live US intraday & calendar-unavailable fail-closed.
        for forced_phase in ("postmarket", "premarket"):
            forced_ctx = build_market_phase_context(
                market="us", current_time=now_et, analysis_phase=forced_phase
            ).to_dict()
            with patch("src.core.pipeline.get_market_now", return_value=now_et):
                forced_aug = self.pipeline._augment_historical_with_realtime(
                    hist_df, live_quote, "MU", market="us", market_phase_context=forced_ctx,
                )
                forced_trend = self.pipeline.trend_analyzer.analyze(forced_aug, "MU")
            self.assertEqual(forced_trend.volume_ratio_basis, "intraday_rvol_5d")
            self.assertAlmostEqual(forced_trend.volume_ratio_5d, 0.9080, places=3)

        with patch.object(trading_calendar, "_XCALS_AVAILABLE", False):
            unknown_ctx = build_market_phase_context(market="us", current_time=now_et).to_dict()
            self.assertIsNone(unknown_ctx["is_partial_bar"])
            partial_only_df = _make_us_daily_df(sessions, full_day_volume=1_000, last_day_volume=400)
            guarded_unknown = self.pipeline._apply_us_intraday_volume_context(
                partial_only_df, "MU", market="us", market_phase_context=unknown_ctx,
            )
            unknown_trend = self.pipeline.trend_analyzer.analyze(guarded_unknown, "MU")
        self.assertEqual(unknown_trend.volume_ratio_basis, "intraday_unavailable")
        self.assertEqual(unknown_trend.volume_status, VolumeStatus.UNAVAILABLE)

        # 6. Short history (< 20 bars) during US intraday preserves intraday basis without marking trend populated.
        short_df = _make_us_daily_df(sessions[-10:-1], full_day_volume=1_000, last_day_volume=1_000)
        short_quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.FALLBACK,
            price=110.0,
            pre_close=float(short_df.iloc[-1]["close"]),
            volume=400,
            volume_ratio=0.40,
            change_pct=5.0,
            quote_date="2026-12-16",
        )
        with patch("src.core.pipeline.get_market_now", return_value=now_et):
            short_aug = self.pipeline._augment_historical_with_realtime(
                short_df, short_quote, "MU", market="us", market_phase_context=phase,
            )
            short_trend = self.pipeline.trend_analyzer.analyze(short_aug, "MU")
            short_enh = self.pipeline._enhance_context(
                {"code": "MU"},
                short_quote,
                None,
                short_trend,
                stock_name="Micron Technology",
                fundamental_context={"status": "not_supported"},
                market_phase_context=phase,
            )
        self.assertFalse(is_trend_result_populated(short_trend))
        self.assertEqual(short_trend.volume_ratio_basis, "intraday_rvol_5d")
        self.assertEqual(short_enh["realtime"]["volume_ratio"], 0.91)
        self.assertNotIn("萎缩", short_enh["realtime"]["volume_ratio_desc"])

        # 7. Stale quote in Agent orchestrator & normal prompt/snapshot never mixes volume_ratio=1.0 with Heavy Volume Up.
        from src.agent.orchestrator import AgentOrchestrator
        from src.agent.protocols import AgentContext

        stale_rt_dict = {"price": 100.0, "volume_ratio": 1.0, "turnover_rate": 2.5, "quote_date": "2026-12-15"}
        today_heavy_trend_dict = {
            "current_price": 115.0,
            "ma5": 108.0,
            "ma10": 105.0,
            "ma20": 102.0,
            "bias_ma5": 6.48,
            "volume_status": "放量上涨",
            "volume_ratio_5d": 1.60,
            "volume_ratio_basis": "intraday_rvol_5d",
            "volume_ratio_session_date": "2026-12-16",
        }
        orch_ctx = AgentContext(query="Analyze MU", stock_code="MU", stock_name="Micron")
        orch_ctx.meta["report_language"] = "en"
        orch_ctx.set_data("trend_result", today_heavy_trend_dict)
        orch_ctx.set_data("realtime_quote", stale_rt_dict)
        dp_block = AgentOrchestrator.__new__(AgentOrchestrator)._build_data_perspective(orch_ctx, {})
        vol_block = dp_block["volume_analysis"]
        self.assertEqual(vol_block["volume_status"], "Heavy Volume Up")
        self.assertEqual(vol_block["volume_ratio"], 1.6)
        self.assertEqual(vol_block["turnover_rate"], "N/A")

        stale_quote_obj = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.FALLBACK,
            price=100.0,
            volume_ratio=1.0,
            turnover_rate=2.5,
            quote_date="2026-12-15",
        )
        stale_enh = self.pipeline._enhance_context(
            {
                "code": "MU",
                "date": "2026-12-16",
                "today": {"date": "2026-12-16", "close": 115.0, "open": 110.0, "high": 116.0, "low": 109.0, "volume": 50_000, "data_source": "cache"},
                "yesterday": {"date": "2026-12-15", "close": 100.0, "volume": 40_000},
            },
            stale_quote_obj,
            None,
            TrendAnalysisResult(
                code="MU",
                current_price=115.0,
                ma5=108.0,
                ma10=105.0,
                ma20=102.0,
                volume_status=VolumeStatus.HEAVY_VOLUME_UP,
                volume_ratio_5d=1.60,
                volume_ratio_basis="intraday_rvol_5d",
                volume_ratio_session_date="2026-12-16",
            ),
            stock_name="Micron Technology",
            fundamental_context={
                "market": "us",
                "valuation": {"status": "ok", "data": {"pe_ratio": 24.75, "pb_ratio": 3.6}},
            },
            market_phase_context=phase,
        )
        self.assertIsNone(stale_enh["fundamental_context"]["valuation"]["data"]["pe_ratio"])
        analyzer = GeminiAnalyzer.__new__(GeminiAnalyzer)
        stale_prompt_en = analyzer._format_prompt(stale_enh, "Micron Technology", report_language="en")
        stale_prompt_zh = analyzer._format_prompt(stale_enh, "Micron Technology", report_language="zh")
        self.assertIn("| Quote Date | 2026-12-15 | Stale prior-session quote", stale_prompt_en)
        self.assertIn("| 报价日期 | 2026-12-15 | 上一交易日历史回退报价", stale_prompt_zh)
        mkt_snap = analyzer._build_market_snapshot(stale_enh)
        self.assertEqual(mkt_snap["volume_ratio"], 1.6)
        self.assertEqual(mkt_snap["turnover_rate"], "N/A")

        # 8. Timezone-aware daily bar dates in UTC+ markets (Asia/Tokyo) preserve exchange-local calendar date.
        tokyo_tz = ZoneInfo("Asia/Tokyo")
        tokyo_dates = pd.date_range("2026-11-18", periods=22, freq="B", tz=tokyo_tz)
        tokyo_df = pd.DataFrame(
            {
                "date": tokyo_dates,
                "open": [100.0 + i for i in range(len(tokyo_dates))],
                "high": [102.0 + i for i in range(len(tokyo_dates))],
                "low": [99.0 + i for i in range(len(tokyo_dates))],
                "close": [101.0 + i for i in range(len(tokyo_dates))],
                "volume": [10_000 for _ in range(len(tokyo_dates))],
            }
        )
        expected_last_tokyo = tokyo_dates[-1].date()
        self.assertEqual(_extract_latest_bar_date(tokyo_df), expected_last_tokyo)
        appended_tokyo = _concat_aligned_partial_bar(
            tokyo_df.iloc[:-1],
            {
                "date": expected_last_tokyo,
                "open": 130.0,
                "high": 132.0,
                "low": 129.0,
                "close": 131.0,
                "volume": 12_000,
            },
        )
        self.assertEqual(_extract_latest_bar_date(appended_tokyo), expected_last_tokyo)
        self.assertIsNotNone(StockTrendAnalyzer().analyze(appended_tokyo, "7203.T"))
        self.assertTrue(compute_quant_factors(appended_tokyo, "7203.T").to_dict()["sufficient_data"])

        # 9. Finnhub (`data["t"]`) and Longbridge (`q.timestamp`) populate `provider_timestamp` for session-date proof.
        import types
        from data_provider.finnhub_fetcher import FinnhubFetcher
        from data_provider.longbridge_fetcher import LongbridgeFetcher
        from src.core.intraday_volume import extract_quote_session_date

        ny_tz = ZoneInfo("America/New_York")
        fh_fetcher = FinnhubFetcher.__new__(FinnhubFetcher)
        fh_fetcher._api_key = "fh-test-key"
        fh_resp = MagicMock()
        fh_resp.is_redirect = False
        fh_resp.is_permanent_redirect = False
        fh_resp.status_code = 200
        fh_resp.raise_for_status.return_value = None
        fh_resp.json.return_value = {
            "c": 115.0,
            "pc": 110.0,
            "d": 5.0,
            "dp": 4.55,
            "h": 116.0,
            "l": 111.0,
            "o": 111.5,
            "v": 25_000_000,
            "t": int(datetime(2026, 12, 16, 16, 10, tzinfo=timezone.utc).timestamp()),
        }
        with patch("data_provider.finnhub_fetcher.requests.get", return_value=fh_resp):
            fh_quote = fh_fetcher.get_realtime_quote("MU")
        self.assertIsNotNone(fh_quote.provider_timestamp)
        self.assertEqual(extract_quote_session_date(fh_quote, market_tz=ny_tz), "2026-12-16")

        lb_fetcher = LongbridgeFetcher()
        lb_fetcher._available = True
        lb_ctx = MagicMock()
        lb_fetcher._ctx = lb_ctx
        lb_q = types.SimpleNamespace(
            last_done="115.0",
            prev_close="110.0",
            open="111.5",
            high="116.0",
            low="111.0",
            volume=25_000_000,
            turnover="2875000000",
            timestamp=datetime(2026, 12, 16, 16, 10, tzinfo=timezone.utc),
        )
        lb_ctx.quote.return_value = [lb_q]
        lb_ctx.static_info.return_value = []
        with patch.object(lb_fetcher, "_compute_volume_ratio", return_value=0.42):
            lb_quote = lb_fetcher.get_realtime_quote("MU")
        self.assertIsNotNone(lb_quote.provider_timestamp)
        self.assertEqual(extract_quote_session_date(lb_quote, market_tz=ny_tz), "2026-12-16")
        self.assertEqual(
            extract_quote_session_date({"provider_timestamp": "2026-12-16T00:15:00+0900"}, market_tz=ny_tz),
            "2026-12-15",
        )

    def test_codex_round2_adversarial_edge_cases_end_to_end(self):
        """Regression suite for all 9 Codex Round-2 adversarial findings (#115)."""
        from src.agent.orchestrator import AgentOrchestrator
        from src.agent.tools.analysis_tools import (
            _handle_analyze_trend,
            _handle_get_volume_analysis,
        )
        from src.agent.tools.data_tools import (
            _handle_get_analysis_context,
            _handle_get_realtime_quote,
        )
        from src.analyzer import AnalysisResult, GeminiAnalyzer
        from src.core.intraday_volume import compute_us_intraday_rvol, normalize_daily_bar_dates
        from src.enums import ReportType
        from src.core.trading_calendar import (
            build_market_phase_context,
            is_session_daily_bar_unclosed,
        )
        from src.quant_factors import compute_quant_factors
        from src.services.history_service import HistoryService
        from src.stock_analyzer import StockTrendAnalyzer, TrendAnalysisResult, VolumeStatus
        from src.storage import DatabaseManager, StockDaily
        from tests.test_pipeline_market_phase_context import _make_pipeline

        full_pipe = _make_pipeline(agent_mode=False, save_context_snapshot=True)
        full_pipe.trend_analyzer = StockTrendAnalyzer()
        full_pipe.fetcher_manager.get_stock_name.return_value = "Micron Technology"

        ny_tz = ZoneInfo("America/New_York")
        sessions = self._mu_daily_sessions()
        prior_sessions = sessions[:-1]

        # 1. Gapped on-grid tick `[09:30=100, 09:35=20, 09:50=5]` at `09:52 ET` (missing 09:40/09:45)
        # must NEVER let 09:50 confirm the partial 09:35=20 bar across a gap.
        gapped_rows = []
        for d in prior_sessions:
            for idx in range(10):
                ts = datetime(d.year, d.month, d.day, 9, 30, tzinfo=ny_tz) + timedelta(minutes=5 * idx)
                gapped_rows.append({"ts": ts, "Volume": 100.0})
        gapped_rows.extend(
            [
                {"ts": datetime(2026, 12, 16, 9, 30, tzinfo=ny_tz), "Volume": 100.0},
                {"ts": datetime(2026, 12, 16, 9, 35, tzinfo=ny_tz), "Volume": 20.0},
                {"ts": datetime(2026, 12, 16, 9, 50, tzinfo=ny_tz), "Volume": 5.0},
            ]
        )
        gapped_df = pd.DataFrame(gapped_rows).set_index("ts")
        rvol_gapped = compute_us_intraday_rvol(
            gapped_df,
            market_now=datetime(2026, 12, 16, 9, 52, 0, tzinfo=ny_tz),
            session_date=date(2026, 12, 16),
        )
        self.assertEqual(rvol_gapped.basis, "intraday_unavailable")
        self.assertIsNone(rvol_gapped.ratio)
        self.assertEqual(rvol_gapped.reason, "incomplete_today_intraday_bars")

        # 2 & 3. Real SQLite DB with closed bars through 12-15 (close=100, vol=1000) + unclosed
        # 12-16 row cached at 11:10 ET (close=130, vol=400):
        #   - Finding #2: `_XCALS_AVAILABLE=False` + `ENABLE_REALTIME_QUOTE=false` at `11:15 ET` clamps to `12-15`.
        #   - Finding #3: Post-close (`17:15 ET`) reading that `11:10 ET` unclosed `12-16` row clamps `get_analysis_context`
        #     and `_clamp_analysis_context_to_closed_bar` to `12-15` (`1.00`, not `130` / `0.40`).
        DatabaseManager.reset_instance()
        mem_db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            with mem_db.get_session() as sess:
                b_days = pd.bdate_range(end="2026-12-15", periods=35)
                for idx, ts in enumerate(b_days):
                    d_val = ts.date()
                    c_val = 100.0 if d_val == date(2026, 12, 15) else 95.0 + idx * 0.2
                    sess.add(
                        StockDaily(
                            code="MU",
                            date=d_val,
                            open=c_val - 0.5,
                            high=c_val + 0.5,
                            low=c_val - 1.0,
                            close=c_val,
                            volume=1000,
                            amount=100_000.0,
                            pct_chg=0.5,
                            updated_at=datetime(d_val.year, d_val.month, d_val.day, 17, 0, tzinfo=ny_tz)
                            .astimezone()
                            .replace(tzinfo=None),
                        )
                    )
                sess.add(
                    StockDaily(
                        code="MU",
                        date=date(2026, 12, 16),
                        open=101.0,
                        high=131.0,
                        low=100.5,
                        close=130.0,
                        volume=400,
                        amount=52_000.0,
                        pct_chg=30.0,
                        updated_at=datetime(2026, 12, 16, 11, 10, tzinfo=ny_tz)
                        .astimezone()
                        .replace(tzinfo=None),
                    )
                )
                sess.commit()

            now_1115 = datetime(2026, 12, 16, 11, 15, tzinfo=ny_tz)
            full_pipe.db = mem_db
            full_pipe.config.enable_realtime_quote = False
            full_pipe.config.enable_realtime_technical_indicators = True
            captured_no_xcals_ctx = {}

            def _capture_no_xcals(ctx, *_args, **_kwargs):
                captured_no_xcals_ctx.update(ctx)
                return AnalysisResult(
                    code="MU",
                    name="Micron Technology",
                    sentiment_score=60,
                    trend_prediction="震荡",
                    operation_advice="观望",
                    analysis_summary="ok",
                    success=True,
                )

            full_pipe.analyzer.analyze.side_effect = _capture_no_xcals
            with patch("src.core.trading_calendar._XCALS_AVAILABLE", False), \
                 patch("src.core.pipeline.get_market_now", return_value=now_1115), \
                 patch("src.core.trading_calendar.get_market_now", return_value=now_1115), \
                 patch("src.agent.tools.data_tools._get_db", return_value=mem_db):
                res_no_xcals = full_pipe.analyze_stock("MU", report_type=ReportType.SIMPLE, query_id="q-no-xcals")
                tool_ctx_no_xcals = _handle_get_analysis_context("MU")
            self.assertIsNotNone(res_no_xcals)
            self.assertEqual(str(captured_no_xcals_ctx["today"]["date"])[:10], "2026-12-15")
            self.assertEqual(captured_no_xcals_ctx["today"]["close"], 100.0)
            self.assertAlmostEqual(captured_no_xcals_ctx["trend_analysis"]["volume_ratio_5d"], 1.0, places=2)
            self.assertEqual(str(tool_ctx_no_xcals["today"]["date"])[:10], "2026-12-15")
            self.assertEqual(tool_ctx_no_xcals["today"]["close"], 100.0)

            # Finding #3: Post-close (17:15 ET) with _XCALS_AVAILABLE=True reading the 11:10 ET unclosed 12-16 cache row.
            now_1715 = datetime(2026, 12, 16, 17, 15, tzinfo=ny_tz)
            phase_1715 = build_market_phase_context(market="us", current_time=now_1715).to_dict()
            raw_db_ctx = mem_db.get_analysis_context("MU")
            self.assertEqual(str(raw_db_ctx["today"]["date"])[:10], "2026-12-16")
            full_pipe.config.enable_realtime_quote = True
            full_pipe.config.enable_realtime_technical_indicators = True
            clamped_1715 = full_pipe._clamp_analysis_context_to_closed_bar("MU", raw_db_ctx, phase_1715)
            self.assertEqual(str(clamped_1715["today"]["date"])[:10], "2026-12-15")
            self.assertEqual(clamped_1715["today"]["close"], 100.0)
            self.assertAlmostEqual(clamped_1715["volume_change_ratio"], 1.0, places=2)
            from src.core.trading_calendar import get_market_now as _real_get_market_now
            from src.services.history_loader import reset_frozen_target_date, set_frozen_target_date

            with patch(
                "src.core.trading_calendar.get_market_now",
                side_effect=lambda mkt, current_time=None: _real_get_market_now(
                    mkt, current_time=now_1715 if current_time is None else current_time
                ),
            ), \
                 patch("src.agent.tools.data_tools._get_db", return_value=mem_db), \
                 patch("src.storage.get_db", return_value=mem_db):
                # Test get_analysis_context standalone (frozen=None) AND inside frozen 2026-12-16 post-close scope.
                tool_ctx_1715_standalone = _handle_get_analysis_context("MU")
                tok_1715 = set_frozen_target_date(date(2026, 12, 16))
                try:
                    tool_ctx_1715 = _handle_get_analysis_context("MU")
                    trend_1715 = _handle_analyze_trend("MU")
                    vol_1715 = _handle_get_volume_analysis("MU", days=10)
                finally:
                    reset_frozen_target_date(tok_1715)
            self.assertEqual(str(tool_ctx_1715_standalone["today"]["date"])[:10], "2026-12-15")
            self.assertEqual(str(tool_ctx_1715["today"]["date"])[:10], "2026-12-15")
            self.assertEqual(tool_ctx_1715["today"]["close"], 100.0)
            self.assertAlmostEqual(tool_ctx_1715["volume_change_ratio"], 1.0, places=2)
            self.assertEqual(trend_1715["data_date"], "2026-12-15")
            self.assertAlmostEqual(trend_1715["volume_ratio_5d"], 1.0, places=2)
            self.assertAlmostEqual(vol_1715["volume_ratio_vs_5d"], 1.0, places=2)
        finally:
            self.pipeline.config.enable_realtime_quote = True
            self.pipeline.config.enable_realtime_technical_indicators = True
            DatabaseManager.reset_instance()

        # 4. Standalone Agent Chat cold-cache network fallback (no agent_volume_scope, no frozen_target_date)
        # during live US intraday (`11:15 ET`): live network daily row `12-16` (`vol=400`, no `is_partial_bar` col)
        # must NEVER produce `0.40`/`0.45` fake shrinkage in `analyze_trend`, `get_volume_analysis`, or `get_realtime_quote`.
        DatabaseManager.reset_instance()
        cold_db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            live_dates = list(pd.bdate_range(end="2026-12-15", periods=25)) + [pd.Timestamp("2026-12-16")]
            live_net_df = pd.DataFrame(
                {
                    "date": [ts.date().isoformat() for ts in live_dates],
                    "open": [100.0 for _ in live_dates],
                    "high": [102.0 for _ in live_dates[:-1]] + [112.0],
                    "low": [99.0 for _ in live_dates],
                    "close": [100.0 for _ in live_dates[:-1]] + [110.0],
                    "volume": [1000 for _ in live_dates[:-1]] + [400],
                    "amount": [100_000.0 for _ in live_dates],
                    "pct_chg": [0.5 for _ in live_dates[:-1]] + [10.0],
                    "volume_ratio": [1.0 for _ in live_dates[:-1]] + [0.4],
                }
            )
            fake_mgr = MagicMock()
            fake_mgr.get_daily_data.return_value = (live_net_df.copy(), "YfinanceFetcher")
            fake_mgr.get_realtime_quote.return_value = UnifiedRealtimeQuote(
                code="MU",
                name="Micron Technology",
                source=RealtimeSource.LONGBRIDGE,
                price=110.0,
                change_pct=10.0,
                volume=400,
                volume_ratio=0.40,
                quote_date="2026-12-16",
            )
            with patch("src.storage.get_db", return_value=cold_db), \
                 patch("src.services.history_loader._get_fetcher_manager", return_value=fake_mgr), \
                 patch("src.agent.tools.data_tools._get_fetcher_manager", return_value=fake_mgr), \
                 patch("src.core.trading_calendar.get_market_now", return_value=now_1115):
                cold_trend = _handle_analyze_trend("MU")
                cold_vol = _handle_get_volume_analysis("MU", days=10)
                cold_rt = _handle_get_realtime_quote("MU")
            self.assertEqual(cold_trend["data_date"], "2026-12-15")
            self.assertFalse(cold_trend["is_stale"])
            self.assertAlmostEqual(cold_trend["volume_ratio_5d"], 1.0, places=2)
            self.assertNotEqual(cold_trend["volume_status"], VolumeStatus.SHRINK_VOLUME_UP.value)
            self.assertAlmostEqual(cold_vol["volume_ratio_vs_5d"], 1.0, places=2)
            self.assertIsNone(cold_rt["volume_ratio"])
            self.assertEqual(cold_rt["volume_ratio_basis"], "intraday_unavailable")
        finally:
            DatabaseManager.reset_instance()

        # 5 & 6. Dateless quote notification snapshot (`is_unverified_for_session`), stale quote `result.current_price`
        # isolation, AND `ENABLE_REALTIME_QUOTE=true` + `ENABLE_REALTIME_TECHNICAL_INDICATORS=false` suppression across
        # Agent dashboard + real SQLite `HistoryService.get_history_list()`.
        phase_1115 = build_market_phase_context(market="us", current_time=now_1115).to_dict()
        dateless_quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.FALLBACK,
            price=100.0,
            change_pct=-1.0,
            volume_ratio=0.40,
            quote_date=None,
            provider_timestamp=None,
        )
        dateless_enh = self.pipeline._enhance_context(
            {
                "code": "MU",
                "date": "2026-12-16",
                "today": {"date": "2026-12-16", "open": 105.0, "high": 131.0, "low": 104.0, "close": 130.0, "volume": 1600, "pct_chg": 5.5},
                "yesterday": {"date": "2026-12-15", "close": 123.22, "volume": 3000},
            },
            dateless_quote,
            None,
            TrendAnalysisResult(
                code="MU",
                current_price=130.0,
                ma5=120.0,
                ma10=118.0,
                ma20=115.0,
                volume_status=VolumeStatus.HEAVY_VOLUME_UP,
                volume_ratio_5d=1.60,
                volume_ratio_basis="intraday_rvol_5d",
                volume_ratio_session_date="2026-12-16",
            ),
            stock_name="Micron Technology",
            fundamental_context={"status": "not_supported"},
            market_phase_context=phase_1115,
        )
        self.assertTrue(dateless_enh["realtime"].get("is_unverified_for_session"))
        dateless_snap = GeminiAnalyzer.__new__(GeminiAnalyzer)._build_market_snapshot(dateless_enh)
        self.assertEqual(dateless_snap["price"], "130.00")
        self.assertEqual(dateless_snap["volume_ratio"], 1.6)

        # Explicit stale quote (`12-15`, price=100.0, change_pct=-1.0) when DB only has `12-15` must NOT stamp
        # `100.0` / `-1.0` onto `result.current_price` / `result.change_pct` during `12-16` intraday.
        DatabaseManager.reset_instance()
        stale_db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            with stale_db.get_session() as sess:
                for idx, ts in enumerate(pd.bdate_range(end="2026-12-15", periods=25)):
                    d_val = ts.date()
                    sess.add(
                        StockDaily(
                            code="MU",
                            date=d_val,
                            open=100.0,
                            high=101.0,
                            low=99.0,
                            close=100.0,
                            volume=1000,
                            amount=100_000.0,
                            pct_chg=0.0,
                            updated_at=datetime(d_val.year, d_val.month, d_val.day, 17, 0, tzinfo=ny_tz)
                            .astimezone()
                            .replace(tzinfo=None),
                        )
                    )
                sess.commit()

            stale_q = UnifiedRealtimeQuote(
                code="MU",
                name="Micron Technology",
                source=RealtimeSource.FALLBACK,
                price=100.0,
                change_pct=-1.0,
                volume_ratio=0.95,
                quote_date="2026-12-15",
            )
            full_pipe.db = stale_db
            full_pipe.config.enable_realtime_quote = True
            full_pipe.config.enable_realtime_technical_indicators = True
            full_pipe.fetcher_manager.get_realtime_quote.return_value = stale_q
            full_pipe.fetcher_manager.get_stock_name.return_value = "Micron Technology"
            full_pipe.analyzer.analyze.side_effect = None
            full_pipe.analyzer.analyze.return_value = AnalysisResult(
                code="MU",
                name="Micron Technology",
                sentiment_score=55,
                trend_prediction="震荡",
                operation_advice="观望",
                analysis_summary="ok",
                success=True,
            )
            with patch("src.core.pipeline.get_market_now", return_value=now_1115), \
                 patch("src.core.trading_calendar.get_market_now", return_value=now_1115):
                stale_res = full_pipe.analyze_stock("MU", report_type=ReportType.SIMPLE, query_id="q-stale-price")
            self.assertIsNotNone(stale_res)
            self.assertIsNone(stale_res.current_price)
            self.assertIsNone(stale_res.change_pct)

            # Finding #6: ENABLE_REALTIME_QUOTE=true & ENABLE_REALTIME_TECHNICAL_INDICATORS=false at 11:15 ET
            today_raw_q = UnifiedRealtimeQuote(
                code="MU",
                name="Micron Technology",
                source=RealtimeSource.LONGBRIDGE,
                price=130.0,
                change_pct=30.0,
                volume=400,
                volume_ratio=0.40,
                quote_date="2026-12-16",
            )
            full_pipe.config.enable_realtime_quote = True
            full_pipe.config.enable_realtime_technical_indicators = False
            full_pipe.fetcher_manager.get_realtime_quote.return_value = today_raw_q
            with patch("src.core.pipeline.get_market_now", return_value=now_1115), \
                 patch("src.core.trading_calendar.get_market_now", return_value=now_1115):
                res_rt_no_tech = full_pipe.analyze_stock(
                    "MU", report_type=ReportType.SIMPLE, query_id="q-rt-no-tech-normal"
                )
            self.assertIsNotNone(res_rt_no_tech)
            self.assertEqual(res_rt_no_tech.current_price, 130.0)

            from src.agent.protocols import AgentContext

            orch_ctx_no_tech = AgentContext(query="Analyze MU", stock_code="MU", stock_name="Micron")
            orch_ctx_no_tech.meta["report_language"] = "en"
            orch_ctx_no_tech.set_data(
                "trend_result",
                {
                    "current_price": 100.0,
                    "ma5": 100.0,
                    "ma10": 100.0,
                    "ma20": 100.0,
                    "bias_ma5": 0.0,
                    "volume_status": VolumeStatus.NORMAL.value,
                    "volume_ratio_5d": 1.0,
                    "volume_ratio_basis": "daily_5d",
                },
            )
            orch_ctx_no_tech.set_data(
                "realtime_quote",
                {
                    "price": 130.0,
                    "volume_ratio": None,
                    "volume_ratio_basis": "intraday_unavailable",
                    "volume_ratio_session_date": "2026-12-16",
                    "volume_ratio_suppressed": True,
                    "quote_date": "2026-12-16",
                },
            )
            orch_rt_no_tech = AgentOrchestrator.__new__(AgentOrchestrator)._build_data_perspective(
                orch_ctx_no_tech,
                {},
            )
            self.assertEqual(orch_rt_no_tech["volume_analysis"]["volume_ratio"], "N/A")
            self.assertEqual(orch_rt_no_tech["volume_analysis"]["volume_status"], "Normal Volume")

            hist_svc = HistoryService(db_manager=stale_db)
            hist_items = hist_svc.get_history_list(stock_code="MU", page=1, limit=10)["items"]
            by_qid = {item["query_id"]: item for item in hist_items}
            self.assertIn("q-rt-no-tech-normal", by_qid)
            self.assertIsNone(by_qid["q-rt-no-tech-normal"]["volume_ratio"])
        finally:
            self.pipeline.config.enable_realtime_quote = True
            self.pipeline.config.enable_realtime_technical_indicators = True
            DatabaseManager.reset_instance()

        # 7. Missing prior session (`12-15` absent, so `df.iloc[-2]` is `12-14` close=100.0) with verified flat quote
        # (`price=110.0, pre_close=110.0, change_pct=0.0`) must emit `SHRINK_VOLUME_FLAT` (not `SHRINK_VOLUME_UP`),
        # and without `pre_close` across the `12-14 -> 12-16` gap must emit direction-neutral `SHRINK_VOLUME`.
        gapped_sessions = [d for d in sessions if d != date(2026, 12, 15)]
        gapped_daily_df = pd.DataFrame(
            {
                "date": gapped_sessions,
                "open": [100.0 for _ in gapped_sessions[:-1]] + [110.0],
                "high": [101.0 for _ in gapped_sessions[:-1]] + [111.0],
                "low": [99.0 for _ in gapped_sessions[:-1]] + [109.0],
                "close": [100.0 for _ in gapped_sessions[:-1]] + [110.0],
                "volume": [1000 for _ in gapped_sessions[:-1]] + [600],
            }
        )
        gapped_with_pre = gapped_daily_df.copy()
        gapped_with_pre["pre_close"] = [None for _ in gapped_sessions[:-1]] + [110.0]
        gapped_with_pre.attrs["intraday_volume_context"] = {
            "ratio": 0.60,
            "basis": "intraday_rvol_5d",
            "window_label": "09:30-11:15 ET",
            "session_date": "2026-12-16",
        }
        flat_gap_res = StockTrendAnalyzer().analyze(gapped_with_pre, "MU")
        self.assertEqual(flat_gap_res.volume_status, VolumeStatus.SHRINK_VOLUME_FLAT)

        gapped_no_pre = gapped_daily_df.copy()
        gapped_no_pre.attrs["intraday_volume_context"] = {
            "ratio": 0.60,
            "basis": "intraday_rvol_5d",
            "window_label": "09:30-11:15 ET",
            "session_date": "2026-12-16",
        }
        neutral_gap_res = StockTrendAnalyzer().analyze(gapped_no_pre, "MU")
        self.assertEqual(neutral_gap_res.volume_status, VolumeStatus.SHRINK_VOLUME)

        # 8. Forced manual `analysis_phase="intraday"` at `17:15 ET` (`postmarket`) must recognize physical bar completion.
        forced_intraday_1715 = build_market_phase_context(
            market="us",
            current_time=now_1715,
            analysis_phase="intraday",
        ).to_dict()
        self.assertFalse(is_session_daily_bar_unclosed("us", phase_context=forced_intraday_1715))
        closed_full_df = _make_us_daily_df(sessions, full_day_volume=1000, last_day_volume=1600)
        with patch("src.core.pipeline.get_market_now", return_value=now_1715):
            post_close_df = self.pipeline._apply_us_intraday_volume_context(
                closed_full_df,
                "MU",
                market="us",
                market_phase_context=forced_intraday_1715,
            )
        self.assertNotIn("intraday_volume_context", post_close_df.attrs)
        post_close_trend = StockTrendAnalyzer().analyze(post_close_df, "MU")
        self.assertEqual(post_close_trend.volume_ratio_basis, "daily_5d")
        self.assertAlmostEqual(post_close_trend.volume_ratio_5d, 1.6, places=2)

        # 9. `pd.NaT` in `date` column must not crash `normalize_daily_bar_dates`, `StockTrendAnalyzer`, or `compute_quant_factors`.
        nat_df = pd.concat(
            [
                closed_full_df,
                pd.DataFrame([{"date": pd.NaT, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.0, "volume": 10}]),
            ],
            ignore_index=True,
        )
        norm_nat = normalize_daily_bar_dates(nat_df["date"])
        self.assertTrue(pd.isna(norm_nat.iloc[-1]))
        nat_trend = StockTrendAnalyzer().analyze(nat_df, "MU")
        self.assertEqual(nat_trend.current_price, float(closed_full_df.iloc[-1]["close"]))
        self.assertAlmostEqual(nat_trend.volume_ratio_5d, 1.6, places=2)
        nat_qf = compute_quant_factors(nat_df, "MU")
        self.assertTrue(nat_qf.to_dict()["sufficient_data"])

    def test_codex_round3_surgical_p1_edge_cases(self):
        """Regression suite for the 4 surgical P1 findings in Codex Round 3 (#147)."""
        from src.agent.tools.analysis_tools import (
            _handle_analyze_trend,
            _handle_get_volume_analysis,
        )
        from src.analyzer import AnalysisResult, GeminiAnalyzer
        from src.core.trading_calendar import build_market_phase_context
        from src.enums import ReportType
        from src.services.history_service import HistoryService
        from src.stock_analyzer import StockTrendAnalyzer, TrendAnalysisResult, VolumeStatus
        from src.storage import DatabaseManager, StockDaily
        from tests.test_pipeline_market_phase_context import _make_pipeline

        ny_tz = ZoneInfo("America/New_York")
        full_pipe = _make_pipeline(agent_mode=False, save_context_snapshot=True)
        full_pipe.trend_analyzer = StockTrendAnalyzer()
        full_pipe.fetcher_manager.get_stock_name.return_value = "Micron Technology"

        # 1. Stale previous-session partial DB row (`Dec 16` cached at 11:10 ET) when running on `Dec 17` (11:15 ET)
        # with `ENABLE_REALTIME_QUOTE=true` & `ENABLE_REALTIME_TECHNICAL_INDICATORS=false`:
        #   - Valid `Dec 17` quote must be ACCEPTED (`result.current_price = 135.0`, raw volume_ratio suppressed).
        #   - Stale `Dec 16` quote must be REJECTED (`result.current_price = None`).
        DatabaseManager.reset_instance()
        dec17_db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            with dec17_db.get_session() as sess:
                for ts in pd.bdate_range(end="2026-12-15", periods=30):
                    d_val = ts.date()
                    sess.add(
                        StockDaily(
                            code="MU",
                            date=d_val,
                            open=100.0,
                            high=101.0,
                            low=99.0,
                            close=100.0,
                            volume=1000,
                            amount=100_000.0,
                            pct_chg=0.0,
                            updated_at=datetime(d_val.year, d_val.month, d_val.day, 17, 0, tzinfo=ny_tz)
                            .astimezone()
                            .replace(tzinfo=None),
                        )
                    )
                # Leftover unclosed Dec 16 partial row (refresh failed on Dec 17).
                sess.add(
                    StockDaily(
                        code="MU",
                        date=date(2026, 12, 16),
                        open=101.0,
                        high=131.0,
                        low=100.5,
                        close=130.0,
                        volume=400,
                        amount=52_000.0,
                        pct_chg=30.0,
                        updated_at=datetime(2026, 12, 16, 11, 10, tzinfo=ny_tz)
                        .astimezone()
                        .replace(tzinfo=None),
                    )
                )
                sess.commit()

            now_dec17 = datetime(2026, 12, 17, 11, 15, tzinfo=ny_tz)
            full_pipe.db = dec17_db
            full_pipe.config.enable_realtime_quote = True
            full_pipe.config.enable_realtime_technical_indicators = False
            full_pipe.analyzer.analyze.return_value = AnalysisResult(
                code="MU",
                name="Micron Technology",
                sentiment_score=62,
                trend_prediction="看多",
                operation_advice="持有",
                analysis_summary="ok",
                success=True,
            )

            valid_dec17_quote = UnifiedRealtimeQuote(
                code="MU",
                name="Micron Technology",
                source=RealtimeSource.LONGBRIDGE,
                price=135.0,
                change_pct=3.85,
                volume=500,
                volume_ratio=0.45,
                quote_date="2026-12-17",
            )
            full_pipe.fetcher_manager.get_realtime_quote.return_value = valid_dec17_quote
            with patch("src.core.pipeline.get_market_now", return_value=now_dec17), \
                 patch("src.core.trading_calendar.get_market_now", side_effect=lambda mkt, current_time=None: (
                     datetime.now(ny_tz) if False else (
                         current_time.astimezone(ny_tz) if isinstance(current_time, datetime) and current_time.tzinfo else now_dec17
                     )
                 )):
                res_valid_17 = full_pipe.analyze_stock("MU", report_type=ReportType.SIMPLE, query_id="q-dec17-valid")
            self.assertIsNotNone(res_valid_17)
            self.assertEqual(res_valid_17.current_price, 135.0)

            stale_dec16_quote = UnifiedRealtimeQuote(
                code="MU",
                name="Micron Technology",
                source=RealtimeSource.FALLBACK,
                price=128.0,
                change_pct=-1.5,
                volume=400,
                volume_ratio=0.40,
                quote_date="2026-12-16",
            )
            full_pipe.fetcher_manager.get_realtime_quote.return_value = stale_dec16_quote
            with patch("src.core.pipeline.get_market_now", return_value=now_dec17), \
                 patch("src.core.trading_calendar.get_market_now", side_effect=lambda mkt, current_time=None: (
                     current_time.astimezone(ny_tz) if isinstance(current_time, datetime) and current_time.tzinfo else now_dec17
                 )):
                res_stale_16 = full_pipe.analyze_stock("MU", report_type=ReportType.SIMPLE, query_id="q-dec17-stale16")
            self.assertIsNotNone(res_stale_16)
            self.assertIsNone(res_stale_16.current_price)
            self.assertIsNone(res_stale_16.change_pct)
        finally:
            DatabaseManager.reset_instance()

        # 2. Missing prior session (`Dec 15` skipped; `orig_today` is `Dec 14 close=100.0`) with `Dec 16` verified flat
        # quote (`price=110.0, pre_close=110.0`) must compute `price_change_ratio == 0.0` (not `+10.0%`) and snapshot
        # `prev_close="110.00", change_amount="0.00"` (not `100.00` / `10.00`).
        now_dec16 = datetime(2026, 12, 16, 11, 15, tzinfo=ny_tz)
        phase_dec16 = build_market_phase_context(market="us", current_time=now_dec16).to_dict()
        flat_quote_110 = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.LONGBRIDGE,
            price=110.0,
            pre_close=110.0,
            open_price=110.0,
            high=111.0,
            low=109.0,
            volume=600,
            quote_date="2026-12-16",
        )
        with patch("src.core.pipeline.get_market_now", return_value=now_dec16):
            flat_enh = self.pipeline._enhance_context(
                {
                    "code": "MU",
                    "date": "2026-12-14",
                    "today": {"date": "2026-12-14", "open": 99.0, "high": 101.0, "low": 98.5, "close": 100.0, "volume": 1000},
                    "yesterday": {"date": "2026-12-11", "close": 99.0, "volume": 1000},
                    "price_change_ratio": 1.01,
                },
                flat_quote_110,
                None,
                TrendAnalysisResult(
                    code="MU",
                    current_price=110.0,
                    ma5=104.0,
                    ma10=102.0,
                    ma20=101.0,
                    volume_status=VolumeStatus.SHRINK_VOLUME_FLAT,
                    volume_ratio_5d=0.60,
                    volume_ratio_basis="intraday_rvol_5d",
                    volume_ratio_window="09:30-11:15 ET",
                    volume_ratio_session_date="2026-12-16",
                ),
                stock_name="Micron Technology",
                fundamental_context={"status": "not_supported"},
                market_phase_context=phase_dec16,
            )
        self.assertAlmostEqual(flat_enh["price_change_ratio"], 0.0, places=2)
        flat_snap = GeminiAnalyzer.__new__(GeminiAnalyzer)._build_market_snapshot(flat_enh)
        self.assertEqual(flat_snap["prev_close"], "110.00")
        self.assertEqual(flat_snap["change_amount"], "0.00")
        self.assertEqual(flat_snap["pct_chg"], "0.00%")

        # 3. Real SQLite `HistoryService.get_history_list()` must NEVER resurrect stale/dateless `realtime_quote_raw`
        # (`99.0 / -1.0 / 0.40`) when `enhanced.realtime` was flagged `is_stale_for_session` or `is_unverified_for_session`.
        DatabaseManager.reset_instance()
        hist_db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            bars_5m_heavy = _make_us_5m_bars(
                {**self.MU_PRIOR_WINDOW_TOTALS, date(2026, 12, 16): int(19_635_239 * 1.60)},
                bars_in_window=21,
                include_in_progress_bar_for_day=date(2026, 12, 16),
            )
            with hist_db.get_session() as sess:
                for ts in pd.bdate_range(end="2026-12-15", periods=30):
                    d_val = ts.date()
                    sess.add(
                        StockDaily(
                            code="MU",
                            date=d_val,
                            open=100.0,
                            high=101.0,
                            low=99.0,
                            close=100.0,
                            volume=1000,
                            amount=100_000.0,
                            pct_chg=0.0,
                            updated_at=datetime(d_val.year, d_val.month, d_val.day, 17, 0, tzinfo=ny_tz)
                            .astimezone()
                            .replace(tzinfo=None),
                        )
                    )
                sess.add(
                    StockDaily(
                        code="MU",
                        date=date(2026, 12, 16),
                        open=125.0,
                        high=131.0,
                        low=124.0,
                        close=130.0,
                        volume=400,
                        amount=52_000.0,
                        pct_chg=5.5,
                        updated_at=datetime(2026, 12, 16, 11, 10, tzinfo=ny_tz)
                        .astimezone()
                        .replace(tzinfo=None),
                    )
                )
                sess.commit()

            full_pipe.db = hist_db
            full_pipe.config.enable_realtime_quote = True
            full_pipe.config.enable_realtime_technical_indicators = True
            full_pipe.fetcher_manager.get_intraday_bars.return_value = bars_5m_heavy
            for qid, bad_quote in (
                (
                    "q-hist-stale",
                    UnifiedRealtimeQuote(
                        code="MU",
                        name="Micron Technology",
                        source=RealtimeSource.FALLBACK,
                        price=99.0,
                        change_pct=-1.0,
                        volume_ratio=0.40,
                        quote_date="2026-12-15",
                    ),
                ),
                (
                    "q-hist-dateless",
                    UnifiedRealtimeQuote(
                        code="MU",
                        name="Micron Technology",
                        source=RealtimeSource.FALLBACK,
                        price=99.0,
                        change_pct=-1.0,
                        volume_ratio=0.40,
                        quote_date=None,
                    ),
                ),
            ):
                full_pipe.fetcher_manager.get_realtime_quote.return_value = bad_quote
                with patch("src.core.pipeline.get_market_now", return_value=now_dec16), \
                     patch("src.core.trading_calendar.get_market_now", side_effect=lambda mkt, current_time=None: (
                         current_time.astimezone(ny_tz) if isinstance(current_time, datetime) and current_time.tzinfo else now_dec16
                     )):
                    saved_res = full_pipe.analyze_stock("MU", report_type=ReportType.SIMPLE, query_id=qid)
                self.assertEqual(saved_res.current_price, 130.0)

            items = HistoryService(db_manager=hist_db).get_history_list(stock_code="MU", page=1, limit=10)["items"]
            by_q = {it["query_id"]: it for it in items}
            for qid in ("q-hist-stale", "q-hist-dateless"):
                self.assertEqual(by_q[qid]["current_price"], 130.0)
                self.assertAlmostEqual(by_q[qid]["change_pct"], 5.5, places=2)
                self.assertAlmostEqual(by_q[qid]["volume_ratio"], 1.6, places=2)
        finally:
            DatabaseManager.reset_instance()

        # 4. Cold-cache `get_volume_analysis` must drop `pd.NaT` date rows consistently with `analyze_trend`.
        DatabaseManager.reset_instance()
        nat_cold_db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            valid_days = pd.bdate_range(end="2026-12-15", periods=25)
            nat_net_df = pd.DataFrame(
                {
                    "date": list(valid_days) + [pd.NaT],
                    "open": [100.0] * 25 + [100.0],
                    "high": [101.0] * 25 + [101.0],
                    "low": [99.0] * 25 + [99.0],
                    "close": [100.0 + i * 0.1 for i in range(25)] + [103.0],
                    "volume": [1000] * 25 + [400],
                }
            )
            nat_mgr = MagicMock()
            nat_mgr.get_daily_data.return_value = (nat_net_df, "YfinanceFetcher")
            with patch("src.storage.get_db", return_value=nat_cold_db), \
                 patch("src.services.history_loader._get_fetcher_manager", return_value=nat_mgr):
                nat_trend_res = _handle_analyze_trend("MU")
                nat_vol_res = _handle_get_volume_analysis("MU", days=10)
            self.assertAlmostEqual(nat_trend_res["volume_ratio_5d"], 1.0, places=2)
            self.assertAlmostEqual(nat_vol_res["volume_ratio_vs_5d"], 1.0, places=2)
            self.assertNotEqual(nat_vol_res["pattern"], "近期明显缩量")
        finally:
            DatabaseManager.reset_instance()

        # 5. Prior-session partial DB row (`Dec 15` cached at `11:10 ET`, vol=400) when `_XCALS_AVAILABLE=False`
        # and `enable_realtime_technical_indicators=False` on `Dec 16 11:15 ET` must fail closed in `was_cached_before_close`
        # and be excluded from trend loading (`1.00` / `量能正常`, never `0.40` / `缩量上涨`).
        DatabaseManager.reset_instance()
        no_xcals_prior_db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            with no_xcals_prior_db.get_session() as sess:
                for ts in pd.bdate_range(end="2026-12-14", periods=30):
                    d_val = ts.date()
                    next_day = d_val + timedelta(days=1)
                    sess.add(
                        StockDaily(
                            code="MU",
                            date=d_val,
                            open=100.0,
                            high=101.0,
                            low=99.0,
                            close=100.0,
                            volume=1000,
                            amount=100_000.0,
                            pct_chg=0.0,
                            updated_at=datetime(next_day.year, next_day.month, next_day.day, 10, 0, tzinfo=ny_tz)
                            .astimezone()
                            .replace(tzinfo=None),
                        )
                    )
                sess.add(
                    StockDaily(
                        code="MU",
                        date=date(2026, 12, 15),
                        open=100.0,
                        high=106.0,
                        low=99.5,
                        close=105.0,
                        volume=400,
                        amount=42_000.0,
                        pct_chg=5.0,
                        updated_at=datetime(2026, 12, 15, 11, 10, tzinfo=ny_tz)
                        .astimezone()
                        .replace(tzinfo=None),
                    )
                )
                sess.commit()

            full_pipe.db = no_xcals_prior_db
            full_pipe.config.enable_realtime_quote = False
            full_pipe.config.enable_realtime_technical_indicators = False
            cap_prior_ctx = {}

            def _cap_prior(ctx, *_args, **_kwargs):
                cap_prior_ctx.update(ctx)
                return AnalysisResult(
                    code="MU",
                    name="Micron Technology",
                    sentiment_score=60,
                    trend_prediction="震荡",
                    operation_advice="观望",
                    analysis_summary="ok",
                    success=True,
                )

            full_pipe.analyzer.analyze.side_effect = _cap_prior
            with patch("src.core.trading_calendar._XCALS_AVAILABLE", False), \
                 patch("src.core.pipeline.get_market_now", return_value=now_dec16), \
                 patch("src.core.trading_calendar.get_market_now", side_effect=lambda mkt, current_time=None: (
                     current_time.astimezone(ny_tz) if isinstance(current_time, datetime) and current_time.tzinfo else now_dec16
                 )):
                res_no_xcals_prior = full_pipe.analyze_stock(
                    "MU", report_type=ReportType.SIMPLE, query_id="q-no-xcals-prior-partial"
                )
            self.assertIsNotNone(res_no_xcals_prior)
            self.assertAlmostEqual(cap_prior_ctx["trend_analysis"]["volume_ratio_5d"], 1.0, places=2)
            self.assertEqual(cap_prior_ctx["trend_analysis"]["volume_status"], VolumeStatus.NORMAL.value)
        finally:
            full_pipe.analyzer.analyze.side_effect = None
            DatabaseManager.reset_instance()

        # 6. Short-history (`< 20` bars, `ma5 == 0`) skipped-session flat close (`Dec 14 close=100`, `Dec 15` missing,
        # cached `Dec 16` partial bar at `110`, verified `Dec 16` quote `price=pre_close=110`) propagates `pre_close=110`.
        short_days = list(pd.bdate_range(end="2026-12-14", periods=10))
        short_df = pd.DataFrame(
            {
                "date": [ts.date() for ts in short_days] + [date(2026, 12, 16)],
                "open": [100.0] * 10 + [110.0],
                "high": [101.0] * 10 + [111.0],
                "low": [99.0] * 10 + [109.0],
                "close": [100.0] * 10 + [110.0],
                "volume": [1000] * 10 + [600],
                "pre_close": [None] * 10 + [110.0],
            }
        )
        short_df.attrs["intraday_volume_context"] = {
            "ratio": 0.60,
            "basis": "intraday_rvol_5d",
            "window_label": "09:30-11:15 ET",
            "session_date": "2026-12-16",
        }
        short_trend = StockTrendAnalyzer().analyze(short_df, "MU")
        self.assertEqual(short_trend.ma5, 0.0)
        self.assertEqual(short_trend.volume_status, VolumeStatus.SHRINK_VOLUME_FLAT)
        with patch("src.core.pipeline.get_market_now", return_value=now_dec16):
            short_enh = self.pipeline._enhance_context(
                {
                    "code": "MU",
                    "date": "2026-12-16",
                    "today": {"date": "2026-12-16", "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 400},
                    "yesterday": {"date": "2026-12-14", "close": 100.0, "volume": 1000},
                    "price_change_ratio": 0.0,
                },
                UnifiedRealtimeQuote(
                    code="MU",
                    name="Micron Technology",
                    source=RealtimeSource.LONGBRIDGE,
                    price=110.0,
                    pre_close=110.0,
                    change_pct=0.0,
                    open_price=110.0,
                    high=111.0,
                    low=109.0,
                    volume=600,
                    quote_date="2026-12-16",
                ),
                None,
                short_trend,
                stock_name="Micron Technology",
                fundamental_context={"status": "not_supported"},
                market_phase_context=phase_dec16,
            )
        self.assertEqual(short_enh["today"]["close"], 110.0)
        self.assertAlmostEqual(short_enh["price_change_ratio"], 0.0, places=2)
        short_snap = GeminiAnalyzer.__new__(GeminiAnalyzer)._build_market_snapshot(short_enh)
        self.assertEqual(short_snap["close"], "110.00")
        self.assertEqual(short_snap["prev_close"], "110.00")
        self.assertEqual(short_snap["change_amount"], "0.00")
        self.assertEqual(short_snap["pct_chg"], "0.00%")

        # 7. Matching Agent intraday scope (`latest_bar_date == scoped_session_date`) still drops trailing `pd.NaT` rows
        # in `get_volume_analysis` so `NaT` rows never become `df.iloc[-1]` after `sort_values`.
        DatabaseManager.reset_instance()
        scoped_nat_db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            b25 = list(pd.bdate_range(end="2026-12-15", periods=25))
            scoped_nat_df = pd.DataFrame(
                {
                    "date": [ts.date() for ts in b25] + [date(2026, 12, 16), pd.NaT, pd.NaT],
                    "open": [100.0] * 25 + [105.0, 100.0, 100.0],
                    "high": [101.0] * 25 + [111.0, 101.0, 101.0],
                    "low": [99.0] * 25 + [104.0, 99.0, 99.0],
                    "close": [100.0 + i * 0.1 for i in range(25)] + [110.0, 112.0, 115.0],
                    "volume": [1000] * 25 + [400, 10_000, 10_000],
                }
            )
            from src.services.history_loader import agent_volume_scope

            scoped_nat_mgr = MagicMock()
            scoped_nat_mgr.get_daily_data.return_value = (scoped_nat_df, "YfinanceFetcher")
            with agent_volume_scope(
                "MU",
                unverified=False,
                intraday_volume_context={
                    "ratio": 0.91,
                    "basis": "intraday_rvol_5d",
                    "window_label": "09:30-11:15 ET",
                    "session_date": "2026-12-16",
                },
            ):
                with patch("src.storage.get_db", return_value=scoped_nat_db), \
                     patch("src.services.history_loader._get_fetcher_manager", return_value=scoped_nat_mgr):
                    scoped_nat_trend = _handle_analyze_trend("MU")
                    scoped_nat_vol = _handle_get_volume_analysis("MU", days=10)
            self.assertAlmostEqual(scoped_nat_trend["volume_ratio_5d"], 0.91, places=2)
            self.assertEqual(scoped_nat_vol["latest_volume"], 400.0)
            self.assertEqual(scoped_nat_vol["avg_volume_5d"], 1000)
            self.assertAlmostEqual(scoped_nat_vol["volume_ratio_vs_5d"], 0.91, places=2)
        finally:
            DatabaseManager.reset_instance()

    def test_current_price_does_not_inherit_cached_ratios_in_prompt_or_history(self) -> None:
        from src.enums import ReportType
        from tests.test_pipeline_market_phase_context import _make_pipeline

        pipeline = _make_pipeline()
        pipeline.config.enable_realtime_quote = True
        pipeline.fetcher_manager.get_realtime_quote.return_value = UnifiedRealtimeQuote(
            code="600519", name="Example", price=130.0, source=RealtimeSource.FALLBACK, pb_ratio=4.5,
        )
        cached = {
            "market": "cn", "status": "ok",
            "valuation": {"status": "ok", "data": {"pe_ratio": 24.75, "pb_ratio": 3.6}},
            "earnings": {"data": {"dividend": {"ttm_cash_dividend_per_share": 2, "ttm_dividend_yield_pct": 2}}},
        }
        pipeline.fetcher_manager.get_fundamental_context.return_value = cached
        result = pipeline.analyze_stock(
            "600519", ReportType.SIMPLE, "q-reprice", current_time=datetime(2026, 3, 27, 10, 0),
        )
        enhanced = pipeline.analyzer.analyze.call_args.args[0]
        pipeline.db.save_fundamental_snapshot.assert_called_once()
        saved = pipeline.db.save_fundamental_snapshot.call_args.kwargs["payload"]
        for context in (saved, enhanced["fundamental_context"], result.fundamental_context):
            self.assertIsNone(context["valuation"]["data"]["pe_ratio"])
            self.assertEqual(context["valuation"]["data"]["pb_ratio"], 4.5)
            self.assertEqual(context["earnings"]["data"]["dividend"]["ttm_dividend_yield_pct"], 1.5385)
        self.assertEqual(cached["valuation"]["data"]["pe_ratio"], 24.75)

    def test_standalone_agent_realtime_quote_isolates_prior_session_and_unverified_us_quotes(self) -> None:
        """Regression for OR-COR-e793a632 across standalone get_realtime_quote, runner summary, semantics, and Agent prompt."""
        import json
        from src.agent.executor import AgentExecutor, AgentResult
        from src.agent.llm_adapter import ToolCall
        from src.agent.runner import _execute_tools
        from src.agent.tool_semantics import ConfidenceLevel, DataAvailability, DataFreshness, classify_tool_outcome
        from src.agent.tools.data_tools import _handle_get_realtime_quote, get_realtime_quote_tool
        from src.agent.tools.registry import ToolRegistry
        from src.core.trading_calendar import build_market_phase_context
        from src.enums import ReportType
        from src.stock_analyzer import TrendAnalysisResult, VolumeStatus
        from tests.test_pipeline_market_phase_context import _make_pipeline

        ny_tz = ZoneInfo("America/New_York")
        now_intraday = datetime(2026, 12, 16, 11, 15, tzinfo=ny_tz)
        now_postclose = datetime(2026, 12, 16, 17, 15, tzinfo=ny_tz)

        prior_day_quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.STOOQ,
            price=100.0,
            change_pct=-1.0,
            change_amount=-1.01,
            volume=44_500_000,
            volume_ratio=1.00,
            open_price=101.0,
            high=102.0,
            low=99.5,
            pre_close=101.01,
            quote_date="2026-12-15",
        )
        utc_midnight_prior_quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.FALLBACK,
            price=100.0,
            change_pct=-1.0,
            volume=44_500_000,
            volume_ratio=1.00,
            provider_timestamp="2026-12-16T00:30:00+00:00",
        )
        dateless_us_quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.FALLBACK,
            price=100.0,
            change_pct=-1.0,
            volume=18_000_000,
            volume_ratio=0.40,
            quote_date=None,
            provider_timestamp=None,
        )
        same_session_live_quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.LONGBRIDGE,
            price=112.5,
            change_pct=12.5,
            volume=20_000_000,
            volume_ratio=0.45,
            quote_date="2026-12-16",
            provider_timestamp="2026-12-16T16:15:00+00:00",
        )

        # 1. Standalone 11:15 ET call: prior-day quote_date, UTC-midnight prior timestamp, and US ticker aliases.
        registry = ToolRegistry()
        registry.register(get_realtime_quote_tool)
        for alias in ("MU", "mu", "MU.US", "usMU"):
            for stale_candidate in (prior_day_quote, utc_midnight_prior_quote):
                events, trace = [], []
                with patch("src.agent.tools.data_tools._get_fetcher_manager") as mock_mgr, \
                     patch("src.core.trading_calendar.get_market_now", return_value=now_intraday):
                    mock_mgr.return_value.get_realtime_quote.return_value = stale_candidate
                    exec_out = _execute_tools(
                        [ToolCall(id="q-stale", name="get_realtime_quote", arguments={"stock_code": alias})],
                        registry,
                        1,
                        events.append,
                        trace,
                    )
                self.assertTrue(trace[0]["success"])
                done_evt = next(e for e in events if e["type"] == "tool_done")
                self.assertEqual(done_evt["summary"], "[stale] MU")
                payload = json.loads(exec_out[0]["result_str"])
                self.assertTrue(payload["is_stale_for_session"])
                self.assertTrue(payload["is_stale"])
                self.assertTrue(payload["price_stale"])
                self.assertTrue(payload["volume_ratio_suppressed"])
                self.assertEqual(payload["resolved_quote_date"], "2026-12-15")
                self.assertEqual(payload["target_session_date"], "2026-12-16")
                self.assertEqual(payload["quote_date"], stale_candidate.quote_date)
                self.assertEqual(payload["provider_timestamp"], stale_candidate.provider_timestamp)
                self.assertIsNone(payload["price"])
                self.assertIsNone(payload["change_pct"])
                self.assertIsNone(payload["volume_ratio"])
                self.assertIsNone(payload["pre_close"])
                self.assertIn("2026-12-15", payload["stale_warning"])
                self.assertIn("2026-12-16", payload["stale_warning"])
                dv, failure = classify_tool_outcome(
                    tool_name="get_realtime_quote",
                    raw_result=payload,
                    ok=True,
                )[:2]
                self.assertIsNone(failure)
                self.assertEqual(dv.quality.freshness, DataFreshness.STALE)
                self.assertEqual(dv.quality.availability, DataAvailability.MISSING)
                self.assertEqual(dv.quality.confidence_level, ConfidenceLevel.LOW)

        # 2. Standalone 11:15 ET call: dateless US quote is suppressed and marked unverified.
        events_unv, trace_unv = [], []
        with patch("src.agent.tools.data_tools._get_fetcher_manager") as mock_mgr, \
             patch("src.core.trading_calendar.get_market_now", return_value=now_intraday):
            mock_mgr.return_value.get_realtime_quote.return_value = dateless_us_quote
            exec_unv = _execute_tools(
                [ToolCall(id="q-unv", name="get_realtime_quote", arguments={"stock_code": "MU"})],
                registry,
                1,
                events_unv.append,
                trace_unv,
            )
        self.assertTrue(trace_unv[0]["success"])
        done_unv = next(e for e in events_unv if e["type"] == "tool_done")
        self.assertEqual(done_unv["summary"], "[unverified] MU")
        unv_payload = json.loads(exec_unv[0]["result_str"])
        self.assertTrue(unv_payload["is_unverified_for_session"])
        self.assertTrue(unv_payload["volume_ratio_suppressed"])
        self.assertEqual(unv_payload["target_session_date"], "2026-12-16")
        self.assertIsNone(unv_payload["quote_date"])
        self.assertIsNone(unv_payload["provider_timestamp"])
        self.assertIsNone(unv_payload["price"])
        self.assertIsNone(unv_payload["change_pct"])
        self.assertIsNone(unv_payload["volume_ratio"])
        dv_unv, fail_unv = classify_tool_outcome(
            tool_name="get_realtime_quote",
            raw_result=unv_payload,
            ok=True,
        )[:2]
        self.assertIsNone(fail_unv)
        self.assertEqual(dv_unv.quality.availability, DataAvailability.MISSING)
        self.assertEqual(dv_unv.quality.confidence_level, ConfidenceLevel.LOW)

        # 3. Standalone 11:15 ET call: verified same-session quote keeps live price/change_pct, suppresses unaligned RVOL.
        with patch("src.agent.tools.data_tools._get_fetcher_manager") as mock_mgr, \
             patch("src.core.trading_calendar.get_market_now", return_value=now_intraday):
            mock_mgr.return_value.get_realtime_quote.return_value = same_session_live_quote
            live_rt = _handle_get_realtime_quote("MU")
        self.assertEqual(live_rt["price"], 112.5)
        self.assertEqual(live_rt["change_pct"], 12.5)
        self.assertIsNone(live_rt["volume_ratio"])
        self.assertEqual(live_rt["volume_ratio_basis"], "intraday_unavailable")
        self.assertTrue(live_rt["volume_ratio_suppressed"])
        self.assertEqual(live_rt["quote_date"], "2026-12-16")
        self.assertEqual(live_rt["provider_timestamp"], "2026-12-16T16:15:00+00:00")
        self.assertEqual(live_rt["resolved_quote_date"], "2026-12-16")
        self.assertNotIn("is_stale_for_session", live_rt)
        self.assertNotIn("is_unverified_for_session", live_rt)

        # 4. Post-close 17:15 ET standalone call: 2026-12-16 quote keeps full-day ratio; 2026-12-15 fallback still rejected.
        with patch("src.agent.tools.data_tools._get_fetcher_manager") as mock_mgr, \
             patch("src.core.trading_calendar.get_market_now", return_value=now_postclose):
            mock_mgr.return_value.get_realtime_quote.return_value = same_session_live_quote
            postclose_live = _handle_get_realtime_quote("MU")
            mock_mgr.return_value.get_realtime_quote.return_value = prior_day_quote
            postclose_stale = _handle_get_realtime_quote("MU")
        self.assertEqual(postclose_live["price"], 112.5)
        self.assertEqual(postclose_live["volume_ratio"], 0.45)
        self.assertNotIn("is_stale_for_session", postclose_live)
        self.assertTrue(postclose_stale["is_stale_for_session"])
        self.assertIsNone(postclose_stale["price"])
        self.assertIsNone(postclose_stale["volume_ratio"])

        # 5. Pipeline _analyze_with_agent prefetched realtime_quote prompt block also strips stale/unverified values.
        agent_pipe = _make_pipeline(agent_mode=True, save_context_snapshot=True)
        agent_pipe.config.enable_realtime_quote = True
        agent_pipe.config.enable_realtime_technical_indicators = True
        captured_contexts = []

        def _capture_run(msg, context=None):
            captured_contexts.append(dict(context or {}))
            return AgentResult(
                success=True,
                content="{}",
                dashboard={
                    "sentiment_score": 50,
                    "trend_prediction": "震荡",
                    "operation_advice": "观望",
                    "decision_type": "hold",
                    "confidence_level": "中",
                    "analysis_summary": "test",
                },
            )

        phase_intraday = build_market_phase_context(market="us", current_time=now_intraday).to_dict()
        with patch("src.agent.factory.build_agent_executor") as mock_exec_factory, \
             patch.object(agent_pipe, "_ensure_agent_history", return_value=True), \
             patch.object(agent_pipe, "_load_persisted_intelligence_context", return_value=None), \
             patch("src.core.pipeline.get_market_now", return_value=now_intraday), \
             patch("src.core.trading_calendar.get_market_now", return_value=now_intraday):
            mock_exec_factory.return_value.run.side_effect = _capture_run
            agent_pipe._analyze_with_agent(
                code="MU",
                stock_name="Micron Technology",
                report_type=ReportType.SIMPLE,
                query_id="q-agent-stale-prefetch",
                realtime_quote=prior_day_quote,
                fundamental_context={
                    "market": "us",
                    "valuation": {"status": "ok", "data": {"pe_ratio": 24.75, "pb_ratio": 3.6}},
                    "earnings": {"data": {"dividend": {"ttm_cash_dividend_per_share": 2, "ttm_dividend_yield_pct": 2}}},
                },
                chip_data=None,
                market_phase_context=phase_intraday,
                trend_result=TrendAnalysisResult(
                    code="MU",
                    current_price=112.5,
                    ma5=108.0,
                    volume_status=VolumeStatus.NORMAL,
                    volume_ratio_5d=1.10,
                    volume_ratio_basis="intraday_rvol_5d",
                    volume_ratio_session_date="2026-12-16",
                ),
            )
        self.assertEqual(len(captured_contexts), 1)
        prefetched_rt = captured_contexts[0]["realtime_quote"]
        fundamentals = captured_contexts[0]["fundamental_context"]
        agent_pipe.db.save_fundamental_snapshot.assert_called_once()
        self.assertEqual(agent_pipe.db.save_fundamental_snapshot.call_args.kwargs["payload"], fundamentals)
        self.assertIsNone(fundamentals["valuation"]["data"]["pe_ratio"])
        self.assertIsNone(fundamentals["earnings"]["data"]["dividend"]["ttm_dividend_yield_pct"])
        self.assertEqual(fundamentals["earnings"]["data"]["dividend"]["ttm_cash_dividend_per_share"], 2)
        self.assertTrue(prefetched_rt["is_stale_for_session"])
        self.assertNotIn("price", prefetched_rt)
        self.assertNotIn("volume_ratio", prefetched_rt)
        prompt_text = AgentExecutor.__new__(AgentExecutor)._build_user_message(
            "请分析股票 MU",
            context=captured_contexts[0],
        )
        self.assertIn("is_stale_for_session", prompt_text)
        self.assertNotIn('"price": 100.0', prompt_text)
        self.assertNotIn('"volume_ratio": 1.0', prompt_text)

        # 6. `SHOP.US`, `CSIQ.US`, `SZLS.US`, `.INX` must resolve to `"us"` (never misclassified as `"cn"` by `sh`/`sz`/`csi`
        # prefixes), while `sh000001`, `sz399001`, `csi930955` remain `"cn"`.
        from src.agent.tools.analysis_tools import _handle_analyze_trend, _handle_get_volume_analysis
        from src.core.intraday_volume import resolve_agent_tool_market
        from src.storage import DatabaseManager

        for us_sym in ("SHOP.US", "CSIQ.US", "SZLS.US", "MU.US", "usSHOP", "usCSIQ", ".INX"):
            self.assertEqual(resolve_agent_tool_market(us_sym), "us", us_sym)
        for cn_sym in ("sh000001", "sz399001", "csi930955", "600519", "000001"):
            self.assertEqual(resolve_agent_tool_market(cn_sym), "cn", cn_sym)

        DatabaseManager.reset_instance()
        alias_cold_db = DatabaseManager(db_url="sqlite:///:memory:")
        try:
            b25 = list(pd.bdate_range(end="2026-12-15", periods=25))
            alias_net_df = pd.DataFrame(
                {
                    "date": [ts.date() for ts in b25] + [date(2026, 12, 16)],
                    "open": [100.0] * 25 + [105.0],
                    "high": [101.0] * 25 + [111.0],
                    "low": [99.0] * 25 + [104.0],
                    "close": [100.0 + i * 0.1 for i in range(25)] + [110.0],
                    "volume": [1000] * 25 + [400],
                }
            )
            alias_mgr = MagicMock()
            alias_mgr.get_daily_data.return_value = (alias_net_df.copy(), "YfinanceFetcher")
            for tricky_us in ("SHOP.US", "CSIQ.US"):
                alias_mgr.get_realtime_quote.return_value = UnifiedRealtimeQuote(
                    code=tricky_us,
                    name=tricky_us,
                    source=RealtimeSource.FUTU,
                    price=100.0,
                    change_pct=-1.0,
                    volume_ratio=1.0,
                    quote_date=None,
                    provider_timestamp=None,
                )
                with patch("src.storage.get_db", return_value=alias_cold_db), \
                     patch("src.services.history_loader._get_fetcher_manager", return_value=alias_mgr), \
                     patch("src.agent.tools.data_tools._get_fetcher_manager", return_value=alias_mgr), \
                     patch("src.core.trading_calendar.get_market_now", return_value=now_intraday):
                    tr = _handle_analyze_trend(tricky_us)
                    vol = _handle_get_volume_analysis(tricky_us, days=10)
                    rt_out = _handle_get_realtime_quote(tricky_us)
                self.assertEqual(tr["data_date"], "2026-12-15")
                self.assertAlmostEqual(tr["volume_ratio_5d"], 1.0, places=2)
                self.assertNotEqual(tr["volume_status"], VolumeStatus.SHRINK_VOLUME_UP.value)
                self.assertAlmostEqual(vol["volume_ratio_vs_5d"], 1.0, places=2)
                self.assertTrue(rt_out["is_unverified_for_session"])
                self.assertIsNone(rt_out["price"])
                self.assertIsNone(rt_out["volume_ratio"])
        finally:
            DatabaseManager.reset_instance()

        # 7. Pipeline `analyze_stock` (Agent mode) with US aliases (`MU.US`, `SHOP.US`, `CSIQ.US`, `.INX`) during 11:15 ET
        # intraday AND with `MU` across post-close (`Dec 16 17:15 ET` + `Dec 15`), weekend (`Sat Dec 19` + `Dec 17`),
        # and holiday (`Christmas Dec 25` + `Dec 23`) must isolate obsolete/dateless quotes identically to `get_realtime_quote`.
        for alias_code in ("MU.US", "SHOP.US", "CSIQ.US", ".INX"):
            for bad_q in (
                UnifiedRealtimeQuote(
                    code=alias_code,
                    name=alias_code,
                    source=RealtimeSource.FUTU,
                    price=100.0,
                    change_pct=-1.0,
                    volume_ratio=1.0,
                    quote_date="2026-12-15",
                ),
                UnifiedRealtimeQuote(
                    code=alias_code,
                    name=alias_code,
                    source=RealtimeSource.FUTU,
                    price=100.0,
                    change_pct=-1.0,
                    volume_ratio=1.0,
                    quote_date=None,
                ),
            ):
                captured_contexts.clear()
                agent_pipe.fetcher_manager.get_realtime_quote.return_value = bad_q
                agent_pipe.fetcher_manager.get_stock_name.return_value = alias_code
                agent_pipe.db.get_analysis_context.return_value = None
                agent_pipe.db.get_latest_data.return_value = []
                with patch("src.agent.factory.build_agent_executor") as mock_exec_factory, \
                     patch.object(agent_pipe, "_ensure_agent_history", return_value=False), \
                     patch.object(agent_pipe, "_load_persisted_intelligence_context", return_value=None), \
                     patch("src.core.pipeline.get_market_now", return_value=now_intraday), \
                     patch("src.core.trading_calendar.get_market_now", return_value=now_intraday):
                    mock_exec_factory.return_value.run.side_effect = _capture_run
                    alias_res = agent_pipe.analyze_stock(
                        alias_code,
                        report_type=ReportType.SIMPLE,
                        query_id=f"q-alias-{alias_code}",
                    )
                self.assertIsNotNone(alias_res)
                self.assertIsNone(alias_res.current_price)
                self.assertIsNone(alias_res.change_pct)
                self.assertNotIn("price", captured_contexts[-1]["realtime_quote"])

        closed_session_cases = [
            (datetime(2026, 12, 16, 17, 15, tzinfo=ny_tz), "2026-12-15", "2026-12-16"),
            (datetime(2026, 12, 19, 12, 0, tzinfo=ny_tz), "2026-12-17", "2026-12-18"),
            (datetime(2026, 12, 25, 12, 0, tzinfo=ny_tz), "2026-12-23", "2026-12-24"),
        ]
        for closed_now, obsolete_qd, valid_qd in closed_session_cases:
            obsolete_q = UnifiedRealtimeQuote(
                code="MU",
                name="Micron Technology",
                source=RealtimeSource.STOOQ,
                price=100.0,
                change_pct=-1.0,
                volume_ratio=1.0,
                quote_date=obsolete_qd,
            )
            valid_closed_q = UnifiedRealtimeQuote(
                code="MU",
                name="Micron Technology",
                source=RealtimeSource.LONGBRIDGE,
                price=115.0,
                change_pct=3.5,
                volume_ratio=1.25,
                quote_date=valid_qd,
            )
            captured_contexts.clear()
            agent_pipe.fetcher_manager.get_realtime_quote.return_value = obsolete_q
            agent_pipe.fetcher_manager.get_stock_name.return_value = "Micron Technology"
            agent_pipe.db.get_analysis_context.return_value = None
            agent_pipe.db.get_latest_data.return_value = []
            with patch("src.agent.factory.build_agent_executor") as mock_exec_factory, \
                 patch.object(agent_pipe, "_ensure_agent_history", return_value=False), \
                 patch.object(agent_pipe, "_load_persisted_intelligence_context", return_value=None), \
                 patch("src.core.pipeline.get_market_now", return_value=closed_now), \
                 patch("src.core.trading_calendar.get_market_now", return_value=closed_now):
                mock_exec_factory.return_value.run.side_effect = _capture_run
                obs_res = agent_pipe.analyze_stock(
                    "MU",
                    report_type=ReportType.SIMPLE,
                    query_id=f"q-closed-obs-{obsolete_qd}",
                )
            self.assertIsNotNone(obs_res)
            self.assertIsNone(obs_res.current_price)
            self.assertIsNone(obs_res.change_pct)
            self.assertTrue(captured_contexts[-1]["realtime_quote"]["is_stale_for_session"])
            self.assertNotIn("price", captured_contexts[-1]["realtime_quote"])
            obs_prompt = AgentExecutor.__new__(AgentExecutor)._build_user_message(
                "请分析股票 MU",
                context=captured_contexts[-1],
            )
            self.assertNotIn('"price": 100.0', obs_prompt)

            # Valid latest-session quote on the same closed/weekend/holiday timestamp remains accepted.
            captured_contexts.clear()
            agent_pipe.fetcher_manager.get_realtime_quote.return_value = valid_closed_q
            with patch("src.agent.factory.build_agent_executor") as mock_exec_factory, \
                 patch.object(agent_pipe, "_ensure_agent_history", return_value=False), \
                 patch.object(agent_pipe, "_load_persisted_intelligence_context", return_value=None), \
                 patch("src.core.pipeline.get_market_now", return_value=closed_now), \
                 patch("src.core.trading_calendar.get_market_now", return_value=closed_now):
                mock_exec_factory.return_value.run.side_effect = _capture_run
                ok_res = agent_pipe.analyze_stock(
                    "MU",
                    report_type=ReportType.SIMPLE,
                    query_id=f"q-closed-ok-{valid_qd}",
                )
            self.assertIsNotNone(ok_res)
            self.assertEqual(ok_res.current_price, 115.0)
            self.assertEqual(ok_res.change_pct, 3.5)
            self.assertEqual(captured_contexts[-1]["realtime_quote"]["price"], 115.0)
            self.assertEqual(captured_contexts[-1]["realtime_quote"]["volume_ratio"], 1.25)

            # Normal-mode `_enhance_context` + `_build_market_snapshot` + `extract_realtime_detail_fields` on the same
            # closed/weekend/holiday timestamp must NOT let `obsolete_q` (`100.0`) overwrite cached `valid_qd` close (`115.0`).
            from src.analyzer import GeminiAnalyzer
            from src.utils.data_processing import extract_realtime_detail_fields

            closed_phase_dict = build_market_phase_context(market="us", current_time=closed_now).to_dict()
            with patch("src.core.pipeline.get_market_now", return_value=closed_now), \
                 patch("src.core.trading_calendar.get_market_now", return_value=closed_now):
                closed_enh = self.pipeline._enhance_context(
                    {
                        "code": "MU",
                        "date": valid_qd,
                        "today": {
                            "date": valid_qd,
                            "open": 112.0,
                            "high": 116.0,
                            "low": 111.0,
                            "close": 115.0,
                            "volume": 20_000_000,
                            "pct_chg": 3.5,
                        },
                        "yesterday": {"date": obsolete_qd, "close": 111.11, "volume": 16_000_000},
                    },
                    obsolete_q,
                    None,
                    TrendAnalysisResult(
                        code="MU",
                        current_price=115.0,
                        ma5=110.0,
                        ma10=108.0,
                        ma20=105.0,
                        volume_status=VolumeStatus.NORMAL,
                        volume_ratio_5d=1.25,
                    ),
                    stock_name="Micron Technology",
                    fundamental_context={"status": "not_supported"},
                    market_phase_context=closed_phase_dict,
                )
            self.assertTrue(closed_enh["realtime"]["is_stale_for_session"])
            self.assertEqual(str(closed_enh["today"]["date"]), valid_qd)
            self.assertEqual(closed_enh["today"]["close"], 115.0)
            closed_snap = GeminiAnalyzer.__new__(GeminiAnalyzer)._build_market_snapshot(closed_enh)
            self.assertEqual(closed_snap["price"], "115.00")
            self.assertEqual(closed_snap["close"], "115.00")
            closed_detail = extract_realtime_detail_fields(
                {"enhanced_context": closed_enh, "realtime_quote_raw": obsolete_q.to_dict()}
            )
            self.assertEqual(closed_detail["current_price"], 115.0)
            self.assertAlmostEqual(closed_detail["change_pct"], 3.5, places=2)

        # 8. Manual `analysis_phase="postmarket"` override during live 11:15 ET intraday (`is_partial_bar=False` on
        # overridden phase dict, while physical session is open) with cached Dec 15 bar (`100.0`) and stale Dec 15 quote
        # must still return `current_price=None` in `extract_realtime_detail_fields` (never treating Dec 15 as closed today).
        from src.utils.data_processing import extract_realtime_detail_fields

        forced_post_phase = build_market_phase_context(
            market="us",
            current_time=now_intraday,
            analysis_phase="postmarket",
        ).to_dict()
        self.assertIs(forced_post_phase["is_partial_bar"], False)
        with patch("src.core.pipeline.get_market_now", return_value=now_intraday), \
             patch("src.core.trading_calendar.get_market_now", return_value=now_intraday):
            forced_post_enh = self.pipeline._enhance_context(
                {
                    "code": "MU",
                    "date": "2026-12-15",
                    "today": {
                        "date": "2026-12-15",
                        "open": 101.0,
                        "high": 102.0,
                        "low": 99.5,
                        "close": 100.0,
                        "volume": 44_500_000,
                        "pct_chg": -1.0,
                    },
                    "yesterday": {"date": "2026-12-12", "close": 101.01, "volume": 40_000_000},
                },
                prior_day_quote,
                None,
                TrendAnalysisResult(
                    code="MU",
                    current_price=100.0,
                    ma5=100.0,
                    ma10=100.0,
                    ma20=100.0,
                    volume_status=VolumeStatus.NORMAL,
                    volume_ratio_5d=1.0,
                ),
                stock_name="Micron Technology",
                fundamental_context={"status": "not_supported"},
                market_phase_context=forced_post_phase,
            )
        self.assertTrue(forced_post_enh["realtime"]["is_stale_for_session"])
        from src.market_phase_summary import render_market_phase_summary

        for snap_payload in (
            {"enhanced_context": forced_post_enh, "realtime_quote_raw": prior_day_quote.to_dict()},
            {
                "enhanced_context": forced_post_enh,
                "market_phase_summary": render_market_phase_summary(forced_post_phase),
                "realtime_quote_raw": prior_day_quote.to_dict(),
            },
            {
                "enhanced_context": {**forced_post_enh, "market_phase_context": forced_post_phase},
                "realtime_quote_raw": prior_day_quote.to_dict(),
            },
        ):
            forced_post_detail = extract_realtime_detail_fields(snap_payload)
            self.assertIsNone(forced_post_detail["current_price"])
            self.assertIsNone(forced_post_detail["change_pct"])


if __name__ == "__main__":
    unittest.main()
