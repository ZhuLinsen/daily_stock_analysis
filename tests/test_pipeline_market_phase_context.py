# -*- coding: utf-8 -*-
"""Regression tests for Issue #1386 P1a market phase context plumbing."""

import os
import sys
import unittest
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


from src.analyzer import AnalysisResult
from src.core.pipeline import StockAnalysisPipeline
from src.enums import ReportType
from src.services.run_diagnostics import activate_run_diagnostic_context, current_diagnostic_snapshot, reset_run_diagnostic_context


def _analysis_result() -> AnalysisResult:
    return AnalysisResult(
        code="600519",
        name="贵州茅台",
        sentiment_score=62,
        trend_prediction="震荡",
        operation_advice="持有",
        decision_type="hold",
    )


def _phase_payload() -> dict:
    return {
        "market": "cn",
        "phase": "intraday",
        "market_local_time": "2026-03-27T10:00:00+08:00",
        "session_date": "2026-03-27",
        "effective_daily_bar_date": "2026-03-26",
        "is_trading_day": True,
        "is_market_open_now": True,
        "is_partial_bar": True,
        "minutes_to_open": None,
        "minutes_to_close": 300,
        "trigger_source": "system",
        "analysis_intent": "auto",
        "warnings": [],
    }


def _make_pipeline(*, agent_mode: bool = False, save_context_snapshot: bool = True) -> StockAnalysisPipeline:
    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.config = SimpleNamespace(
        enable_realtime_quote=False,
        enable_chip_distribution=False,
        realtime_source_priority=[],
        agent_mode=agent_mode,
        agent_skills=[],
        save_context_snapshot=save_context_snapshot,
        report_language="zh",
        report_integrity_enabled=False,
        fundamental_stage_timeout_seconds=1,
    )
    pipeline.source_message = None
    pipeline.query_id = None
    pipeline.query_source = "system"
    pipeline.save_context_snapshot = save_context_snapshot
    pipeline.progress_callback = None
    pipeline.analysis_skills = None
    pipeline.analysis_phase = "auto"
    pipeline.social_sentiment_service = None

    pipeline.fetcher_manager = MagicMock()
    pipeline.fetcher_manager.get_stock_name.return_value = "贵州茅台"
    pipeline.fetcher_manager.get_realtime_quote.return_value = None
    pipeline.fetcher_manager.get_chip_distribution.return_value = None
    pipeline.fetcher_manager.get_fundamental_context.return_value = {
        "market": "cn",
        "coverage": {"boards": "not_supported"},
        "source_chain": [],
    }
    pipeline.fetcher_manager.build_failed_fundamental_context.return_value = {
        "market": "cn",
        "coverage": {"boards": "not_supported"},
        "source_chain": [],
    }

    pipeline.db = MagicMock()
    pipeline.db.get_data_range.return_value = []
    pipeline.db.get_analysis_context.return_value = {
        "code": "600519",
        "stock_name": "贵州茅台",
        "date": "2026-03-26",
        "today": {},
        "yesterday": {},
    }

    pipeline.trend_analyzer = MagicMock()
    pipeline.analyzer = MagicMock()
    pipeline.analyzer.analyze.return_value = _analysis_result()
    pipeline.search_service = MagicMock()
    pipeline.search_service.is_available = False
    pipeline.search_service.news_window_days = 3
    pipeline._emit_progress = MagicMock()
    return pipeline


class PipelineMarketPhaseContextTestCase(unittest.TestCase):
    def test_frozen_us_session_uses_only_already_cached_partial_row_when_quote_fails(self):
        from datetime import timedelta
        from zoneinfo import ZoneInfo
        from src.core.trading_calendar import get_exchange_sessions_in_range
        from src.stock_analyzer import StockTrendAnalyzer
        from src.storage import StockDaily

        now = datetime(2026, 12, 16, 11, 15, tzinfo=ZoneInfo("America/New_York"))
        sessions = get_exchange_sessions_in_range("us", date(2026, 10, 1), now.date())
        for agent, future in ((False, False), (True, False), (False, True)):
            with self.subTest(agent=agent, future=future):
                pipeline = _make_pipeline(agent_mode=agent)
                pipeline.config.enable_realtime_quote = True
                pipeline.fetch_and_save_stock_data = MagicMock(return_value=(True, None))
                pipeline._resolve_local_portfolio_context = MagicMock(return_value=None)
                pipeline._analyze_with_agent = MagicMock(return_value=_analysis_result())
                pipeline.fetcher_manager.get_intraday_bars.return_value = None
                pipeline.trend_analyzer = MagicMock(wraps=StockTrendAnalyzer())
                bars = [
                    StockDaily(code="MU", date=d, open=101, high=105, low=100, close=102,
                               volume=400 if d == now.date() else 1000,
                               updated_at=now + timedelta(minutes=5 if future else -5))
                    for d in sessions
                ]
                pipeline.db.get_data_range.side_effect = lambda code, start, end: [
                    row for row in bars if start <= row.date <= end
                ]
                pipeline.db.get_analysis_context.return_value = {
                    "code": "MU", "today": bars[-1].to_dict(), "yesterday": bars[-2].to_dict(),
                    "volume_change_ratio": 0.4,
                }
                result = pipeline.process_single_stock("MU", report_type=ReportType.SIMPLE, current_time=now)
                self.assertIsNotNone(result)
                self.assertEqual(pipeline.db.get_data_range.call_args_list[0].args[-1], sessions[-2])
                analysis = pipeline.trend_analyzer.analyze.call_args
                self.assertEqual(analysis.kwargs["pattern_bars"]["date"].max(), sessions[-2])
                if future:
                    self.assertEqual(analysis.args[0]["date"].max(), sessions[-2])
                    pipeline.fetcher_manager.get_intraday_bars.assert_not_called()
                    continue
                self.assertEqual(analysis.args[0]["date"].max(), now.date())
                if agent:
                    scoped = pipeline._analyze_with_agent.call_args.kwargs["intraday_volume_context"]
                    self.assertEqual(scoped["basis"], "intraday_unavailable")
                    self.assertEqual(scoped["previous_date"], sessions[-2].isoformat())
                else:
                    enhanced = pipeline.analyzer.analyze.call_args.args[0]
                    self.assertNotIn("volume_change_ratio", enhanced)
                    self.assertEqual(enhanced["trend_analysis"]["volume_ratio_basis"], "intraday_unavailable")
                    self.assertIsNone(enhanced["trend_analysis"]["volume_ratio_5d"])

    def test_disable_realtime_technical_indicators_skips_cached_partial_bar_and_intraday_rvol(self):
        from datetime import timedelta
        from zoneinfo import ZoneInfo
        from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote
        from src.core.trading_calendar import get_exchange_sessions_in_range
        from src.stock_analyzer import StockTrendAnalyzer
        from src.storage import StockDaily

        now = datetime(2026, 12, 16, 11, 15, tzinfo=ZoneInfo("America/New_York"))
        sessions = get_exchange_sessions_in_range("us", date(2026, 10, 1), now.date())
        baseline_bars = [
            StockDaily(
                code="MU",
                date=d,
                open=99.0,
                high=101.0,
                low=98.0,
                close=100.0,
                volume=1000,
                updated_at=datetime(d.year, d.month, d.day, 17, 0, tzinfo=ZoneInfo("America/New_York")),
            )
            for d in sessions[:-1]
        ]
        partial_today = StockDaily(
            code="MU",
            date=now.date(),
            open=105.0,
            high=132.0,
            low=104.0,
            close=130.0,
            volume=400,
            updated_at=now - timedelta(minutes=5),
        )
        all_bars = baseline_bars + [partial_today]
        expected_closed_trend = StockTrendAnalyzer().analyze(
            pd.DataFrame([b.to_dict() for b in baseline_bars]),
            "MU",
        )
        live_quote = UnifiedRealtimeQuote(
            code="MU",
            name="Micron Technology",
            source=RealtimeSource.FALLBACK,
            price=130.0,
            open_price=105.0,
            high=132.0,
            low=104.0,
            pre_close=100.0,
            volume=400,
            change_pct=30.0,
            quote_date="2026-12-16",
        )

        for agent in (False, True):
            for quote in (None, live_quote):
                with self.subTest(agent=agent, has_quote=quote is not None):
                    pipeline = _make_pipeline(agent_mode=agent)
                    pipeline.config.enable_realtime_quote = True
                    pipeline.config.enable_realtime_technical_indicators = False
                    pipeline.fetch_and_save_stock_data = MagicMock(return_value=(True, None))
                    pipeline._resolve_local_portfolio_context = MagicMock(return_value=None)
                    pipeline._analyze_with_agent = MagicMock(return_value=_analysis_result())
                    pipeline.fetcher_manager.get_realtime_quote.return_value = quote
                    pipeline.trend_analyzer = MagicMock(wraps=StockTrendAnalyzer())
                    pipeline.db.get_data_range.side_effect = lambda code, start, end: [
                        row for row in all_bars if start <= row.date <= end
                    ]
                    pipeline.db.get_analysis_context.return_value = {
                        "code": "MU",
                        "today": baseline_bars[-1].to_dict(),
                        "yesterday": baseline_bars[-2].to_dict(),
                    }

                    result = pipeline.process_single_stock("MU", report_type=ReportType.SIMPLE, current_time=now)
                    self.assertIsNotNone(result)
                    analysis = pipeline.trend_analyzer.analyze.call_args
                    self.assertEqual(analysis.args[0]["date"].max(), sessions[-2])
                    self.assertEqual(float(analysis.args[0].iloc[-1]["close"]), 100.0)
                    pipeline.fetcher_manager.get_intraday_bars.assert_not_called()
                    if agent:
                        self.assertIsNone(
                            pipeline._analyze_with_agent.call_args.kwargs["intraday_volume_context"]
                        )
                    else:
                        enh_ctx = pipeline.analyzer.analyze.call_args.args[0]
                        trend_ctx = enh_ctx["trend_analysis"]
                        self.assertNotIn("volume_ratio_basis", trend_ctx)
                        self.assertAlmostEqual(trend_ctx["bias_ma5"], expected_closed_trend.bias_ma5, places=4)
                        self.assertEqual(trend_ctx["signal_score"], expected_closed_trend.signal_score)
                        # closed today & ma_status must not be overwritten by live_quote when realtime indicators are disabled.
                        self.assertEqual(enh_ctx["today"]["close"], 100.0)
                        if quote is not None:
                            self.assertEqual(enh_ctx["realtime"]["price"], 130.0)

    def test_disable_realtime_quote_skips_cached_partial_bar_and_intraday_rvol(self):
        from datetime import timedelta
        from zoneinfo import ZoneInfo
        from src.core.trading_calendar import get_exchange_sessions_in_range
        from src.services.history_loader import agent_intraday_volume_context
        from src.stock_analyzer import StockTrendAnalyzer
        from src.storage import StockDaily

        now = datetime(2026, 12, 16, 11, 15, tzinfo=ZoneInfo("America/New_York"))
        sessions = get_exchange_sessions_in_range("us", date(2026, 10, 1), now.date())
        baseline_bars = [
            StockDaily(
                code="MU",
                date=d,
                open=99.0,
                high=101.0,
                low=98.0,
                close=100.0,
                volume=1000,
                updated_at=datetime(d.year, d.month, d.day, 17, 0, tzinfo=ZoneInfo("America/New_York")),
            )
            for d in sessions[:-1]
        ]
        partial_today = StockDaily(
            code="MU",
            date=now.date(),
            open=105.0,
            high=132.0,
            low=104.0,
            close=130.0,
            volume=400,
            updated_at=now - timedelta(minutes=5),
        )
        all_bars = baseline_bars + [partial_today]
        expected_closed_trend = StockTrendAnalyzer().analyze(
            pd.DataFrame([b.to_dict() for b in baseline_bars]),
            "MU",
        )

        # 1. Normal and Agent modes via process_single_stock when ENABLE_REALTIME_QUOTE=false
        # (with ENABLE_REALTIME_TECHNICAL_INDICATORS=true left at its default).
        for agent in (False, True):
            with self.subTest(agent=agent):
                pipeline = _make_pipeline(agent_mode=agent)
                pipeline.config.enable_realtime_quote = False
                pipeline.config.enable_realtime_technical_indicators = True
                pipeline.fetch_and_save_stock_data = MagicMock(return_value=(True, None))
                pipeline._resolve_local_portfolio_context = MagicMock(return_value=None)
                pipeline._analyze_with_agent = MagicMock(return_value=_analysis_result())
                pipeline.trend_analyzer = MagicMock(wraps=StockTrendAnalyzer())
                pipeline.db.get_data_range.side_effect = lambda code, start, end: [
                    row for row in all_bars if start <= row.date <= end
                ]
                pipeline.db.get_analysis_context.return_value = {
                    "code": "MU",
                    "today": baseline_bars[-1].to_dict(),
                    "yesterday": baseline_bars[-2].to_dict(),
                }

                result = pipeline.process_single_stock("MU", report_type=ReportType.SIMPLE, current_time=now)
                self.assertIsNotNone(result)
                pipeline.fetcher_manager.get_realtime_quote.assert_not_called()
                pipeline.fetcher_manager.get_intraday_bars.assert_not_called()
                analysis = pipeline.trend_analyzer.analyze.call_args
                self.assertEqual(analysis.args[0]["date"].max(), sessions[-2])
                self.assertEqual(float(analysis.args[0].iloc[-1]["close"]), 100.0)
                if agent:
                    self.assertIsNone(
                        pipeline._analyze_with_agent.call_args.kwargs["intraday_volume_context"]
                    )
                else:
                    trend_ctx = pipeline.analyzer.analyze.call_args.args[0]["trend_analysis"]
                    self.assertNotIn("volume_ratio_basis", trend_ctx)
                    self.assertEqual(trend_ctx["signal_score"], expected_closed_trend.signal_score)

        # 2. Also exercise the real _analyze_with_agent post-backfill trend recomputation path directly.
        from src.services.history_loader import reset_frozen_target_date, set_frozen_target_date

        agent_pipeline = _make_pipeline(agent_mode=True)
        agent_pipeline.config.enable_realtime_quote = False
        agent_pipeline.config.enable_realtime_technical_indicators = True
        agent_pipeline._ensure_agent_history = MagicMock(return_value=True)
        agent_pipeline._load_agent_analysis_context = MagicMock(return_value={})
        agent_pipeline._build_analysis_context_pack_outputs = MagicMock(return_value=("", None))
        agent_pipeline._load_persisted_intelligence_context = MagicMock(return_value=None)
        agent_pipeline.social_sentiment_service = None
        agent_pipeline.trend_analyzer = MagicMock(wraps=StockTrendAnalyzer())
        agent_pipeline.db.get_data_range.side_effect = lambda code, start, end: [
            row for row in all_bars if start <= row.date <= end
        ]
        captured_scoped_ctx = {}

        def _fake_exec_run(msg, context=None):
            from src.agent.executor import AgentResult

            captured_scoped_ctx["scoped"] = agent_intraday_volume_context("MU")
            captured_scoped_ctx["trend_result"] = (context or {}).get("trend_result")
            return AgentResult(
                success=True,
                dashboard={
                    "stock_name": "Micron Technology",
                    "sentiment_score": 60,
                    "trend_prediction": "震荡",
                    "operation_advice": "观望",
                    "decision_type": "hold",
                    "confidence_level": "中",
                    "analysis_summary": "Closed bar test",
                },
                provider="mock",
                total_steps=1,
                total_tokens=10,
                tool_calls_log=[],
                content="{}",
            )

        fake_executor = MagicMock()
        fake_executor.run.side_effect = _fake_exec_run
        from src.core.trading_calendar import build_market_phase_context

        phase_dict = build_market_phase_context(market="us", current_time=now).to_dict()
        token = set_frozen_target_date(sessions[-2])
        try:
            with patch("src.agent.factory.build_agent_executor", return_value=fake_executor):
                agent_res = agent_pipeline._analyze_with_agent(
                    "MU",
                    ReportType.SIMPLE,
                    "q-no-rt",
                    "Micron Technology",
                    None,
                    None,
                    {"status": "not_supported"},
                    None,
                    market_phase_context=phase_dict,
                )
        finally:
            reset_frozen_target_date(token)

        self.assertIsNotNone(agent_res)
        agent_pipeline.fetcher_manager.get_intraday_bars.assert_not_called()
        self.assertEqual(agent_pipeline.trend_analyzer.analyze.call_args.args[0]["date"].max(), sessions[-2])
        self.assertIsNone(captured_scoped_ctx["scoped"])
        self.assertNotIn("volume_ratio_basis", captured_scoped_ctx["trend_result"] or {})

        # 3. Real in-memory SQLite DatabaseManager containing today's cached partial bar:
        # neither pipeline._clamp_analysis_context_to_closed_bar nor Agent tool get_analysis_context
        # may leak the unclosed partial bar when enable_realtime_quote=False.
        from src.agent.tools.data_tools import _handle_get_analysis_context
        from src.storage import DatabaseManager

        DatabaseManager.reset_instance()
        self.addCleanup(DatabaseManager.reset_instance)
        mem_db = DatabaseManager("sqlite:///:memory:")
        raw_df = pd.DataFrame(
            [
                {
                    "code": "MU",
                    "date": b.date,
                    "open": b.open,
                    "high": b.high,
                    "low": b.low,
                    "close": b.close,
                    "volume": b.volume,
                    "amount": b.amount,
                    "pct_chg": b.pct_chg,
                }
                for b in all_bars
            ]
        )
        mem_db.save_daily_data(raw_df, "MU", "YfinanceFetcher")
        self.assertEqual(mem_db.get_analysis_context("MU")["date"], sessions[-1].isoformat())

        sqlite_pipeline = _make_pipeline(agent_mode=False)
        sqlite_pipeline.config.enable_realtime_quote = False
        sqlite_pipeline.config.enable_realtime_technical_indicators = True
        sqlite_pipeline.db = mem_db
        clamped_ctx = sqlite_pipeline._clamp_analysis_context_to_closed_bar(
            "MU", mem_db.get_analysis_context("MU"), phase_dict
        )
        self.assertEqual(clamped_ctx["date"], sessions[-2].isoformat())
        self.assertEqual(str(clamped_ctx["today"]["date"]), sessions[-2].isoformat())
        self.assertEqual(clamped_ctx["today"]["close"], baseline_bars[-1].close)

        token_sql = set_frozen_target_date(sessions[-2])
        try:
            with patch("src.agent.tools.data_tools._get_db", return_value=mem_db):
                tool_ctx = _handle_get_analysis_context("MU")
        finally:
            reset_frozen_target_date(token_sql)
        self.assertEqual(tool_ctx["date"], sessions[-2].isoformat())
        self.assertEqual(str(tool_ctx["today"]["date"]), sessions[-2].isoformat())
        self.assertEqual(tool_ctx["today"]["close"], baseline_bars[-1].close)

        # 4. >14-day trading halt (26-day gap) still finds the latest closed bar without 14-day truncation,
        # while an IPO-only DB (only today's unclosed bar) or DB error fails closed instead of leaking today's bar.
        DatabaseManager.reset_instance()
        halt_db = DatabaseManager("sqlite:///:memory:")
        halt_closed_date = date(2026, 11, 20)
        halt_df = pd.DataFrame(
            [
                {
                    "code": "IPO",
                    "date": halt_closed_date,
                    "open": 88.0,
                    "high": 90.0,
                    "low": 87.0,
                    "close": 89.5,
                    "volume": 1_000,
                    "amount": 89_500.0,
                    "pct_chg": 1.0,
                },
                {
                    "code": "IPO",
                    "date": now.date(),
                    "open": 105.0,
                    "high": 132.0,
                    "low": 104.0,
                    "close": 130.0,
                    "volume": 400,
                    "amount": 52_000.0,
                    "pct_chg": 45.25,
                },
            ]
        )
        halt_db.save_daily_data(halt_df, "IPO", "YfinanceFetcher")
        sqlite_pipeline.db = halt_db
        halt_clamped = sqlite_pipeline._clamp_analysis_context_to_closed_bar(
            "IPO", halt_db.get_analysis_context("IPO"), phase_dict
        )
        self.assertIsNotNone(halt_clamped)
        self.assertEqual(halt_clamped["date"], halt_closed_date.isoformat())
        self.assertEqual(halt_clamped["today"]["close"], 89.5)

        DatabaseManager.reset_instance()
        ipo_only_db = DatabaseManager("sqlite:///:memory:")
        ipo_only_db.save_daily_data(halt_df.iloc[1:], "NEWIPO", "YfinanceFetcher")
        sqlite_pipeline.db = ipo_only_db
        self.assertIsNone(
            sqlite_pipeline._clamp_analysis_context_to_closed_bar(
                "NEWIPO", ipo_only_db.get_analysis_context("NEWIPO"), phase_dict
            )
        )
        token_ipo = set_frozen_target_date(sessions[-2])
        try:
            with patch("src.agent.tools.data_tools._get_db", return_value=ipo_only_db):
                ipo_tool_ctx = _handle_get_analysis_context("NEWIPO")
        finally:
            reset_frozen_target_date(token_ipo)
        self.assertIn("error", ipo_tool_ctx)
        self.assertNotIn("today", ipo_tool_ctx)

    def test_jp_kr_analysis_context_uses_daily_fetcher_when_db_context_missing(self):
        pipeline = _make_pipeline()
        pipeline.db.get_analysis_context.side_effect = [None, None]
        pipeline.db.save_daily_data.return_value = 2
        pipeline.db._analyze_ma_status.return_value = "短期向好"
        daily_df = pd.DataFrame(
            [
                {
                    "code": "7203.T",
                    "date": "2026-06-17",
                    "open": 2862.5,
                    "high": 2863.5,
                    "low": 2803.5,
                    "close": 2810.0,
                    "volume": 26726100,
                    "amount": 75100341000.0,
                    "pct_chg": -1.32,
                    "ma5": 2816.6,
                    "ma10": 2823.8,
                    "ma20": 2898.08,
                    "volume_ratio": 1.0,
                },
                {
                    "code": "7203.T",
                    "date": "2026-06-18",
                    "open": 2800.0,
                    "high": 2807.0,
                    "low": 2774.5,
                    "close": 2793.5,
                    "volume": 27620900,
                    "amount": 77158981500.0,
                    "pct_chg": -0.59,
                    "ma5": 2825.8,
                    "ma10": 2819.3,
                    "ma20": 2888.85,
                    "volume_ratio": 1.03,
                },
            ]
        )
        pipeline.fetcher_manager.get_daily_data.return_value = (daily_df, "YfinanceFetcher")

        context = pipeline._get_analysis_context_with_market_fallback("7203.T")

        self.assertIsNotNone(context)
        self.assertNotIn("data_missing", context)
        self.assertEqual(context["code"], "7203.T")
        self.assertEqual(context["date"], "2026-06-18")
        self.assertEqual(context["today"]["close"], 2793.5)
        self.assertEqual(context["yesterday"]["close"], 2810.0)
        self.assertEqual(context["price_change_ratio"], -0.59)
        self.assertEqual(context["ma_status"], "短期向好")
        pipeline.fetcher_manager.get_daily_data.assert_called_once_with("7203.T", days=60)
        pipeline.db.save_daily_data.assert_called_once_with(daily_df, "7203.T", "YfinanceFetcher")

    def test_process_single_stock_propagates_current_time_to_analyze_stock(self):
        pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipeline.query_id = None
        pipeline._emit_progress = MagicMock()
        pipeline._resolve_resume_target_date = MagicMock(return_value=date(2026, 3, 26))
        pipeline.fetch_and_save_stock_data = MagicMock(return_value=(True, None))
        pipeline.analyze_stock = MagicMock(
            return_value=SimpleNamespace(
                success=True,
                operation_advice="持有",
                sentiment_score=60,
            )
        )
        frozen_time = datetime(2026, 3, 27, 10, 0)

        pipeline.process_single_stock(
            "600519",
            report_type=ReportType.SIMPLE,
            analysis_query_id="q-frozen",
            current_time=frozen_time,
        )

        pipeline.analyze_stock.assert_called_once_with(
            "600519",
            ReportType.SIMPLE,
            query_id="q-frozen",
            current_time=frozen_time,
        )

    def test_legacy_analysis_artifacts_helper_maps_full_pipeline_fields(self):
        pipeline = _make_pipeline(agent_mode=False, save_context_snapshot=True)
        pipeline.query_source = "api"
        phase = _phase_payload()
        context = {"code": "600519", "today": {"close": 1800.0}, "yesterday": {}}
        enhanced_context = {"realtime": {"price": 1888.0}, "stock_name": "贵州茅台"}
        realtime_quote = {"price": 1888.0, "source": "test"}
        trend_result = {"ma_trend": "up"}
        chip_data = {"concentration": "medium"}
        fundamental_context = {"market": "cn", "pe": 28}
        news_context = "news summary"

        artifacts = pipeline._build_legacy_analysis_artifacts(
            code="600519",
            stock_name="贵州茅台",
            market="cn",
            phase=phase,
            context=context,
            enhanced_context=enhanced_context,
            realtime_quote=realtime_quote,
            trend_result=trend_result,
            chip_data=chip_data,
            fundamental_context=fundamental_context,
            news_context=news_context,
            news_result_count=3,
            query_id="q-legacy",
        )

        self.assertEqual(artifacts.code, "600519")
        self.assertEqual(artifacts.stock_name, "贵州茅台")
        self.assertEqual(artifacts.market, "cn")
        self.assertIs(artifacts.phase, phase)
        self.assertIs(artifacts.base_context, context)
        self.assertIs(artifacts.enhanced_context, enhanced_context)
        self.assertIs(artifacts.realtime_quote, realtime_quote)
        self.assertIs(artifacts.trend_result, trend_result)
        self.assertIs(artifacts.chip_data, chip_data)
        self.assertIs(artifacts.fundamental_context, fundamental_context)
        self.assertEqual(artifacts.news_context, news_context)
        self.assertEqual(artifacts.news_result_count, 3)
        self.assertEqual(
            artifacts.metadata,
            {"query_id": "q-legacy", "trigger_source": "api"},
        )

    def test_context_snapshot_strips_runtime_portfolio_context(self):
        pipeline = _make_pipeline(agent_mode=False, save_context_snapshot=True)

        snapshot = pipeline._build_context_snapshot(
            enhanced_context={
                "code": "600519",
                "daily_market_context_summary": "仅供prompt注入，不应入库存档",
                "market_phase_context": _phase_payload(),
                "portfolio_context": {
                    "quantity": 100,
                    "avg_cost": 1800,
                    "unrealized_pnl_base": 5000,
                },
            },
            news_content=None,
            realtime_quote=None,
            chip_data=None,
        )

        self.assertNotIn("market_phase_context", snapshot["enhanced_context"])
        self.assertNotIn("portfolio_context", snapshot["enhanced_context"])
        self.assertNotIn("daily_market_context_summary", snapshot["enhanced_context"])
        self.assertNotIn("avg_cost", str(snapshot))

    def test_context_snapshot_records_realtime_quote_disabled_flag(self):
        pipeline = _make_pipeline(agent_mode=False, save_context_snapshot=True)

        snapshot = pipeline._build_context_snapshot(
            enhanced_context={"code": "600519"},
            news_content=None,
            realtime_quote=None,
            chip_data=None,
            realtime_quote_disabled=True,
        )
        self.assertIs(snapshot["realtime_quote_disabled"], True)

        enabled = pipeline._build_context_snapshot(
            enhanced_context={"code": "600519"},
            news_content=None,
            realtime_quote=None,
            chip_data=None,
            realtime_quote_disabled=False,
        )
        self.assertIs(enabled["realtime_quote_disabled"], False)

    def _agent_diagnostic_summary(
        self,
        *,
        query_id: str,
        config_updates: dict,
        realtime_quote,
        extra_diagnostic_records=None,
    ):
        from src.agent.executor import AgentResult
        from src.services.run_diagnostics import build_run_diagnostic_summary

        pipeline = _make_pipeline(agent_mode=True, save_context_snapshot=True)
        for key, value in config_updates.items():
            setattr(pipeline.config, key, value)
        pipeline._ensure_agent_history = MagicMock(return_value=False)
        pipeline.db.get_analysis_context.return_value = {
            "code": "600519",
            "stock_name": "贵州茅台",
            "date": "2026-03-26",
            "today": {
                "date": "2026-03-26",
                "open": 1790.0,
                "high": 1810.0,
                "low": 1780.0,
                "close": 1800.0,
                "volume": 1000,
            },
            "yesterday": {
                "date": "2026-03-25",
                "open": 1780.0,
                "high": 1805.0,
                "low": 1775.0,
                "close": 1795.0,
                "volume": 1200,
            },
        }
        executor = MagicMock()
        executor.run.return_value = AgentResult(
            success=True,
            content="{}",
            dashboard={
                "stock_name": "贵州茅台",
                "sentiment_score": 66,
                "trend_prediction": "震荡",
                "operation_advice": "持有",
                "decision_type": "hold",
            },
            provider="test",
        )
        token = activate_run_diagnostic_context(
            trace_id=f"trace-{query_id}",
            query_id=query_id,
            stock_code="600519",
            trigger_source="api",
        )
        try:
            if extra_diagnostic_records:
                extra_diagnostic_records()
            with patch("src.agent.factory.build_agent_executor", return_value=executor), \
                 patch.object(
                     pipeline,
                     "_load_persisted_intelligence_context",
                     return_value="本地资讯：公司公告与行业动态",
                 ):
                result = pipeline._analyze_with_agent(
                    code="600519",
                    report_type=ReportType.SIMPLE,
                    query_id=query_id,
                    stock_name="贵州茅台",
                    realtime_quote=realtime_quote,
                    chip_data=None,
                    market_phase_context=_phase_payload(),
                )
            self.assertIsNotNone(result)
            snapshot = pipeline.db.save_analysis_history.call_args.kwargs["context_snapshot"]
            summary = build_run_diagnostic_summary(
                context_snapshot=snapshot,
                raw_result={
                    "success": True,
                    "model_used": "deepseek-chat",
                    "news_result_count": 3,
                    "news_result_count_known": True,
                },
                report_saved=True,
            )
        finally:
            reset_run_diagnostic_context(token)
        return snapshot, summary

    def test_daily_cache_hit_without_provider_run_keeps_summary_normal(self):
        from src.services.run_diagnostics import record_notification_run, record_provider_run

        def _records():
            record_notification_run(
                channel="report",
                status="skipped",
                success=False,
                attempts=0,
            )
            record_provider_run(
                data_type="realtime_quote",
                provider="QuoteFetcher",
                operation="get_realtime_quote",
                success=True,
            )

        snapshot, summary = self._agent_diagnostic_summary(
            query_id="q-daily-cache-hit",
            config_updates={"enable_realtime_quote": True},
            realtime_quote=SimpleNamespace(source="futu", price=1800.0, change_pct=0.5),
            extra_diagnostic_records=_records,
        )
        overview_blocks = {
            block["key"]: block
            for block in snapshot["analysis_context_pack_overview"]["blocks"]
        }
        self.assertEqual(overview_blocks["daily_bars"]["status"], "available")
        self.assertNotIn(
            "daily_data",
            [
                run.get("data_type")
                for run in snapshot["diagnostics"]["provider_runs"]
            ],
        )
        daily = summary["components"]["daily_data"]
        self.assertEqual(daily["status"], "skipped")
        self.assertIn("本地已有数据", daily["message"])
        self.assertIs(daily["details"]["analysis_input_used"], True)
        self.assertEqual(summary["components"]["realtime_quote"]["status"], "ok")
        self.assertEqual(summary["status"], "normal")
        self.assertEqual(
            [key for key, component in summary["components"].items() if component["status"] == "unknown"],
            [],
        )

    def test_disabled_realtime_quote_keeps_summary_normal(self):
        from src.services.run_diagnostics import record_notification_run, record_provider_run

        def _records():
            record_notification_run(
                channel="report",
                status="skipped",
                success=False,
                attempts=0,
            )
            record_provider_run(
                data_type="daily_data",
                provider="DailyFetcher",
                operation="get_daily_data",
                success=True,
            )

        snapshot, summary = self._agent_diagnostic_summary(
            query_id="q-quote-disabled",
            config_updates={"enable_realtime_quote": False},
            realtime_quote=None,
            extra_diagnostic_records=_records,
        )
        self.assertIs(snapshot["realtime_quote_disabled"], True)
        quote = summary["components"]["realtime_quote"]
        self.assertEqual(quote["status"], "skipped")
        self.assertIn("禁用", quote["message"])
        self.assertIs(quote["details"]["analysis_input_used"], False)
        self.assertEqual(quote["details"]["analysis_input_status"], "missing")
        self.assertEqual(summary["components"]["daily_data"]["status"], "ok")
        self.assertEqual(summary["status"], "normal")
        self.assertEqual(
            [key for key, component in summary["components"].items() if component["status"] == "unknown"],
            [],
        )

    def test_agent_analysis_artifacts_helper_maps_initial_context_zero_fetch(self):
        pipeline = _make_pipeline(agent_mode=True, save_context_snapshot=True)
        pipeline.query_source = "system"
        phase = _phase_payload()
        realtime_quote = {"price": 1888.0, "source": "test"}
        trend_result = {"ma_trend": "up"}
        chip_distribution = {"concentration": "medium"}
        fundamental_context = {"market": "cn", "pe": 28}
        initial_context = {
            "realtime_quote": realtime_quote,
            "trend_result": trend_result,
            "chip_distribution": chip_distribution,
            "news_context": "prefetched news",
        }

        artifacts = pipeline._build_agent_analysis_artifacts(
            code="600519",
            stock_name="贵州茅台",
            market="cn",
            phase=phase,
            initial_context=initial_context,
            fundamental_context=fundamental_context,
            query_id="q-agent",
        )

        self.assertEqual(artifacts.code, "600519")
        self.assertEqual(artifacts.stock_name, "贵州茅台")
        self.assertEqual(artifacts.market, "cn")
        self.assertIs(artifacts.phase, phase)
        self.assertEqual(
            artifacts.base_context,
            {
                "code": "600519",
                "stock_name": "贵州茅台",
                "data_missing": True,
                "today": {},
                "yesterday": {},
            },
        )
        self.assertNotIn("date", artifacts.base_context)
        self.assertEqual(artifacts.enhanced_context, {})
        self.assertIs(artifacts.realtime_quote, realtime_quote)
        self.assertIs(artifacts.trend_result, trend_result)
        self.assertIs(artifacts.chip_data, chip_distribution)
        self.assertIs(artifacts.fundamental_context, fundamental_context)
        self.assertEqual(artifacts.news_context, "prefetched news")
        self.assertIsNone(artifacts.news_result_count)
        self.assertEqual(
            artifacts.metadata,
            {"query_id": "q-agent", "trigger_source": "system"},
        )

        daily_context = {
            "code": "600519",
            "date": "2026-03-26",
            "today": {"date": "2026-03-26", "close": 1888.0},
            "yesterday": {"date": "2026-03-25", "close": 1860.0},
        }
        artifacts_with_daily = pipeline._build_agent_analysis_artifacts(
            code="600519",
            stock_name="贵州茅台",
            market="cn",
            phase=phase,
            initial_context=initial_context,
            fundamental_context=fundamental_context,
            query_id="q-agent",
            base_context=daily_context,
        )
        self.assertEqual(artifacts_with_daily.base_context["today"]["close"], 1888.0)
        self.assertEqual(artifacts_with_daily.base_context["yesterday"]["close"], 1860.0)
        self.assertNotIn("data_missing", artifacts_with_daily.base_context)

        artifacts_without_chip = pipeline._build_agent_analysis_artifacts(
            code="600519",
            stock_name="贵州茅台",
            market="cn",
            phase=phase,
            initial_context={},
            fundamental_context=fundamental_context,
            query_id="q-agent-no-chip",
        )
        self.assertIsNone(artifacts_without_chip.chip_data)

    def test_legacy_pipeline_passes_market_phase_context_to_analyzer_only(self):
        pipeline = _make_pipeline(agent_mode=False, save_context_snapshot=True)
        phase_payload = _phase_payload()
        phase_context = SimpleNamespace(to_dict=MagicMock(return_value=phase_payload))

        with patch("src.core.pipeline.build_market_phase_context", return_value=phase_context) as mock_build:
            result = pipeline.analyze_stock(
                "600519",
                ReportType.SIMPLE,
                "q-runtime",
                current_time=datetime(2026, 3, 27, 10, 0),
            )

        self.assertIsNotNone(result)
        mock_build.assert_called_once()
        enhanced_context = pipeline.analyzer.analyze.call_args.args[0]
        self.assertEqual(enhanced_context["market_phase_context"], phase_payload)
        analyze_kwargs = pipeline.analyzer.analyze.call_args.kwargs
        self.assertIn("分析上下文包摘要", analyze_kwargs["analysis_context_pack_summary"])
        self.assertIn("日线: missing", analyze_kwargs["analysis_context_pack_summary"])
        self.assertIn("盘中判断受", analyze_kwargs["analysis_context_pack_summary"])
        self.assertIn("数据质量限制", analyze_kwargs["analysis_context_pack_summary"])

        save_kwargs = pipeline.db.save_analysis_history.call_args.kwargs
        self.assertTrue(save_kwargs["save_snapshot"])
        snapshot = save_kwargs["context_snapshot"]
        self.assertNotIn("market_phase_context", snapshot["enhanced_context"])
        self.assertNotIn("analysis_context_pack_summary", snapshot["enhanced_context"])
        self.assertEqual(snapshot["market_phase_summary"]["phase"], "intraday")
        self.assertEqual(snapshot["market_phase_summary"]["market"], "cn")
        self.assertIn("analysis_context_pack_overview", snapshot)
        self.assertEqual(snapshot["analysis_context_pack_overview"]["subject"]["code"], "600519")
        self.assertTrue(snapshot["analysis_context_pack_overview"]["blocks"])
        self.assertNotIn("items", str(snapshot["analysis_context_pack_overview"]))
        self.assertNotIn("分析上下文包摘要", str(snapshot))
        self.assertEqual(result.dashboard["phase_decision"]["phase_context"]["phase"], "intraday")
        self.assertIsInstance(result.dashboard["phase_decision"]["watch_conditions"], list)
        self.assertIn("daily_bars: missing", result.dashboard["phase_decision"]["data_limitations"])

    def test_pipeline_passes_configured_analysis_phase_to_market_context(self):
        pipeline = _make_pipeline(agent_mode=False, save_context_snapshot=True)
        pipeline.analysis_phase = "postmarket"
        phase_payload = {
            **_phase_payload(),
            "phase": "postmarket",
            "analysis_intent": "postmarket",
            "is_market_open_now": False,
            "is_partial_bar": False,
            "minutes_to_close": None,
        }
        phase_context = SimpleNamespace(to_dict=MagicMock(return_value=phase_payload))

        with patch("src.core.pipeline.build_market_phase_context", return_value=phase_context) as mock_build:
            result = pipeline.analyze_stock(
                "600519",
                ReportType.SIMPLE,
                "q-runtime-phase",
                current_time=datetime(2026, 3, 27, 16, 0),
            )

        self.assertIsNotNone(result)
        self.assertEqual(mock_build.call_args.kwargs["analysis_phase"], "postmarket")

    def test_legacy_pipeline_fail_open_when_pack_summary_generation_fails(self):
        pipeline = _make_pipeline(agent_mode=False, save_context_snapshot=True)
        phase_payload = _phase_payload()
        phase_context = SimpleNamespace(to_dict=MagicMock(return_value=phase_payload))

        with (
            patch("src.core.pipeline.build_market_phase_context", return_value=phase_context),
            patch(
                "src.core.pipeline.AnalysisContextBuilder.build",
                side_effect=RuntimeError("pack builder unavailable"),
            ),
            self.assertLogs("src.core.pipeline", level="WARNING") as logs,
        ):
            result = pipeline.analyze_stock(
                "600519",
                ReportType.SIMPLE,
                "q-runtime",
                current_time=datetime(2026, 3, 27, 10, 0),
            )

        self.assertIsNotNone(result)
        analyze_kwargs = pipeline.analyzer.analyze.call_args.kwargs
        self.assertEqual(analyze_kwargs["analysis_context_pack_summary"], "")
        self.assertIn(
            "AnalysisContextPack output generation failed for 600519 query_id=q-runtime",
            "\n".join(logs.output),
        )
        save_kwargs = pipeline.db.save_analysis_history.call_args.kwargs
        self.assertEqual(save_kwargs["context_snapshot"]["market_phase_summary"]["phase"], "intraday")
        self.assertNotIn("analysis_context_pack_overview", save_kwargs["context_snapshot"])

    def test_agent_legacy_context_gets_runtime_key_but_history_snapshot_strips_it(self):
        pipeline = _make_pipeline(agent_mode=True, save_context_snapshot=True)
        pipeline._ensure_agent_history = MagicMock()
        phase_payload = _phase_payload()

        from src.agent.executor import AgentResult

        agent_result = AgentResult(
            success=True,
            content="{}",
            dashboard={
                "stock_name": "贵州茅台",
                "sentiment_score": 66,
                "trend_prediction": "震荡",
                "operation_advice": "持有",
                "decision_type": "hold",
            },
            provider="test",
        )
        executor = MagicMock()
        executor.run.return_value = agent_result

        with patch("src.agent.factory.build_agent_executor", return_value=executor):
            result = pipeline._analyze_with_agent(
                code="600519",
                report_type=ReportType.SIMPLE,
                query_id="q-agent",
                stock_name="贵州茅台",
                realtime_quote=None,
                chip_data=None,
                fundamental_context={"market": "cn"},
                trend_result=None,
                market_phase_context=phase_payload,
                market_phase_summary=phase_payload,
            )

        self.assertIsNotNone(result)
        run_context = executor.run.call_args.kwargs["context"]
        self.assertEqual(run_context["market_phase_context"], phase_payload)
        self.assertIn("analysis_context_pack_summary", run_context)
        self.assertIn("分析上下文包摘要", run_context["analysis_context_pack_summary"])
        self.assertIn("新闻: missing", run_context["analysis_context_pack_summary"])
        self.assertIn("盘中判断受", run_context["analysis_context_pack_summary"])
        self.assertIn("数据质量限制", run_context["analysis_context_pack_summary"])

        save_kwargs = pipeline.db.save_analysis_history.call_args.kwargs
        self.assertTrue(save_kwargs["save_snapshot"])
        self.assertNotIn("market_phase_context", save_kwargs["context_snapshot"])
        self.assertNotIn("analysis_context_pack_summary", save_kwargs["context_snapshot"])
        self.assertEqual(save_kwargs["context_snapshot"]["market_phase_summary"]["phase"], "intraday")
        self.assertIn("analysis_context_pack_overview", save_kwargs["context_snapshot"])
        self.assertEqual(
            save_kwargs["context_snapshot"]["analysis_context_pack_overview"]["subject"]["code"],
            "600519",
        )
        self.assertTrue(save_kwargs["context_snapshot"]["analysis_context_pack_overview"]["blocks"])
        self.assertNotIn(
            "items",
            str(save_kwargs["context_snapshot"]["analysis_context_pack_overview"]),
        )
        self.assertNotIn("分析上下文包摘要", str(save_kwargs["context_snapshot"]))
        enhanced_context = save_kwargs["context_snapshot"]["enhanced_context"]
        self.assertEqual(enhanced_context["stock_name"], "贵州茅台")
        self.assertEqual(result.dashboard["phase_decision"]["phase_context"]["phase"], "intraday")
        self.assertIsInstance(result.dashboard["phase_decision"]["watch_conditions"], list)

    def test_agent_pack_summary_uses_prefetched_news_context_when_present(self):
        pipeline = _make_pipeline(agent_mode=True, save_context_snapshot=True)
        pipeline._ensure_agent_history = MagicMock()
        pipeline.social_sentiment_service = MagicMock()
        pipeline.social_sentiment_service.is_available = True
        pipeline.social_sentiment_service.get_social_context.return_value = (
            "Social sentiment raw payload should stay in legacy news_context only."
        )

        from src.agent.executor import AgentResult

        executor = MagicMock()
        executor.run.return_value = AgentResult(
            success=True,
            content="{}",
            dashboard={
                "stock_name": "Apple",
                "sentiment_score": 66,
                "trend_prediction": "震荡",
                "operation_advice": "持有",
                "decision_type": "hold",
            },
            provider="test",
        )

        with patch("src.agent.factory.build_agent_executor", return_value=executor):
            result = pipeline._analyze_with_agent(
                code="AAPL",
                report_type=ReportType.SIMPLE,
                query_id="q-agent-news",
                stock_name="Apple",
                realtime_quote=None,
                chip_data=None,
                fundamental_context={"market": "us"},
                trend_result=None,
                market_phase_context=_phase_payload(),
            )

        self.assertIsNotNone(result)
        run_context = executor.run.call_args.kwargs["context"]
        self.assertIn("Social sentiment raw payload", run_context["news_context"])
        summary = run_context["analysis_context_pack_summary"]
        self.assertIn("新闻: available", summary)
        self.assertNotIn("新闻: missing", summary)
        self.assertNotIn("Social sentiment raw payload", summary)

        save_kwargs = pipeline.db.save_analysis_history.call_args.kwargs
        self.assertNotIn("analysis_context_pack_summary", save_kwargs["context_snapshot"])
        self.assertIn("analysis_context_pack_overview", save_kwargs["context_snapshot"])
        self.assertNotIn(
            "items",
            str(save_kwargs["context_snapshot"]["analysis_context_pack_overview"]),
        )

    def test_agent_pack_summary_uses_db_daily_context_after_history_prefetch(self):
        pipeline = _make_pipeline(agent_mode=True, save_context_snapshot=True)
        pipeline._ensure_agent_history = MagicMock()
        pipeline.db.get_analysis_context.return_value = {
            "code": "600519",
            "stock_name": "贵州茅台",
            "date": "2026-06-02",
            "today": {"date": "2026-06-02", "close": 6.67, "volume": 1000.0},
            "yesterday": {"date": "2026-06-01", "close": 6.78, "volume": 900.0},
        }

        from src.agent.executor import AgentResult

        executor = MagicMock()
        executor.run.return_value = AgentResult(
            success=True,
            content="{}",
            dashboard={
                "stock_name": "贵州茅台",
                "sentiment_score": 66,
                "trend_prediction": "震荡",
                "operation_advice": "持有",
                "decision_type": "hold",
            },
            provider="test",
        )

        with patch("src.agent.factory.build_agent_executor", return_value=executor):
            result = pipeline._analyze_with_agent(
                code="600519",
                report_type=ReportType.SIMPLE,
                query_id="q-agent-daily",
                stock_name="贵州茅台",
                realtime_quote=None,
                chip_data=None,
                fundamental_context={"market": "cn"},
                trend_result=None,
                market_phase_context=_phase_payload(),
                market_phase_summary=_phase_payload(),
            )

        self.assertIsNotNone(result)
        pipeline._ensure_agent_history.assert_called_once_with("600519")
        pipeline.db.get_analysis_context.assert_called_with("600519")

        run_context = executor.run.call_args.kwargs["context"]
        self.assertIn("日线: available", run_context["analysis_context_pack_summary"])
        self.assertNotIn("daily_bars_missing", run_context["analysis_context_pack_summary"])

        save_kwargs = pipeline.db.save_analysis_history.call_args.kwargs
        overview = save_kwargs["context_snapshot"]["analysis_context_pack_overview"]
        daily_block = next(
            block for block in overview["blocks"] if block["key"] == "daily_bars"
        )
        self.assertEqual(daily_block["status"], "available")
        self.assertEqual(daily_block["source"], "storage.get_analysis_context")
        self.assertEqual(daily_block["missing_reasons"], [])
        self.assertEqual(save_kwargs["context_snapshot"]["market_phase_summary"]["phase"], "intraday")

    def test_agent_pipeline_fail_open_when_pack_summary_generation_fails(self):
        pipeline = _make_pipeline(agent_mode=True, save_context_snapshot=True)
        pipeline._ensure_agent_history = MagicMock()
        phase_payload = _phase_payload()

        from src.agent.executor import AgentResult

        executor = MagicMock()
        executor.run.return_value = AgentResult(
            success=True,
            content="{}",
            dashboard={
                "stock_name": "贵州茅台",
                "sentiment_score": 66,
                "trend_prediction": "震荡",
                "operation_advice": "持有",
                "decision_type": "hold",
            },
            provider="test",
        )

        with (
            patch("src.agent.factory.build_agent_executor", return_value=executor),
            patch(
                "src.core.pipeline.AnalysisContextBuilder.build",
                side_effect=RuntimeError("pack builder unavailable"),
            ),
            self.assertLogs("src.core.pipeline", level="WARNING") as logs,
        ):
            result = pipeline._analyze_with_agent(
                code="600519",
                report_type=ReportType.SIMPLE,
                query_id="q-agent",
                stock_name="贵州茅台",
                realtime_quote=None,
                chip_data=None,
                fundamental_context={"market": "cn"},
                trend_result=None,
                market_phase_context=phase_payload,
                market_phase_summary=phase_payload,
            )

        self.assertIsNotNone(result)
        run_context = executor.run.call_args.kwargs["context"]
        self.assertNotIn("analysis_context_pack_summary", run_context)
        self.assertIn(
            "AnalysisContextPack output generation failed for 600519 query_id=q-agent",
            "\n".join(logs.output),
        )
        save_kwargs = pipeline.db.save_analysis_history.call_args.kwargs
        self.assertEqual(save_kwargs["context_snapshot"]["market_phase_summary"]["phase"], "intraday")
        self.assertNotIn("analysis_context_pack_overview", save_kwargs["context_snapshot"])

    def test_agent_history_snapshot_contains_diagnostics_context_when_active(self):
        pipeline = _make_pipeline(agent_mode=True, save_context_snapshot=True)
        pipeline._ensure_agent_history = MagicMock()
        phase_payload = _phase_payload()
        token = activate_run_diagnostic_context(
            trace_id="trace-agent",
            query_id="q-agent",
            stock_code="600519",
            trigger_source="api",
        )
        try:
            from src.agent.executor import AgentResult

            agent_result = AgentResult(
                success=True,
                content="{}",
                dashboard={
                    "stock_name": "贵州茅台",
                    "sentiment_score": 70,
                    "trend_prediction": "震荡",
                    "operation_advice": "持有",
                    "decision_type": "hold",
                },
                provider="test",
            )
            executor = MagicMock()
            executor.run.return_value = agent_result

            with patch("src.agent.factory.build_agent_executor", return_value=executor):
                result = pipeline._analyze_with_agent(
                    code="600519",
                    report_type=ReportType.SIMPLE,
                    query_id="q-agent",
                    stock_name="贵州茅台",
                    realtime_quote=None,
                    chip_data=None,
                    fundamental_context={"market": "cn"},
                    trend_result=None,
                    market_phase_context=phase_payload,
                )

            self.assertIsNotNone(result)
            save_kwargs = pipeline.db.save_analysis_history.call_args.kwargs
            self.assertTrue(save_kwargs["save_snapshot"])
            snapshot = save_kwargs["context_snapshot"]
            self.assertIn("diagnostics", snapshot)
            self.assertNotIn("analysis_context_pack_summary", snapshot)
            self.assertIn("analysis_context_pack_overview", snapshot)
            diagnostics = snapshot["diagnostics"]
            self.assertIsNotNone(diagnostics)
            self.assertEqual(diagnostics["trace_id"], "trace-agent")
            self.assertEqual(diagnostics["query_id"], "q-agent")
            self.assertEqual(diagnostics["provider_runs"], [])
            # history_runs will be populated after save_analysis_history callback, so compare core fields only
            current_snapshot = current_diagnostic_snapshot()
            self.assertEqual(current_snapshot["trace_id"], diagnostics["trace_id"])
            self.assertEqual(current_snapshot["query_id"], diagnostics["query_id"])
            self.assertEqual(current_snapshot["provider_runs"], diagnostics["provider_runs"])
        finally:
            reset_run_diagnostic_context(token)

    def test_agent_history_snapshot_includes_diagnostic_summary(self):
        pipeline = _make_pipeline(agent_mode=True, save_context_snapshot=True)
        pipeline._ensure_agent_history = MagicMock()

        from src.agent.executor import AgentResult
        executor = MagicMock()
        executor.run.return_value = AgentResult(
            success=True,
            content="{}",
            dashboard={
                "stock_name": "贵州茅台",
                "sentiment_score": 66,
                "trend_prediction": "震荡",
                "operation_advice": "持有",
                "decision_type": "hold",
            },
            provider="test",
        )

        token = activate_run_diagnostic_context(
            trace_id="trace-agent",
            query_id="q-agent",
            stock_code="600519",
            trigger_source="system",
        )
        try:
            with patch("src.agent.factory.build_agent_executor", return_value=executor):
                result = pipeline._analyze_with_agent(
                    code="600519",
                    report_type=ReportType.SIMPLE,
                    query_id="q-agent",
                    stock_name="贵州茅台",
                    realtime_quote=None,
                    chip_data=None,
                )

            self.assertIsNotNone(result)
            save_kwargs = pipeline.db.save_analysis_history.call_args.kwargs
            context_snapshot = save_kwargs["context_snapshot"]
            diagnostics = context_snapshot.get("diagnostics")
            self.assertIsNotNone(diagnostics)
            self.assertEqual(diagnostics["trace_id"], "trace-agent")
            self.assertTrue(any(run.get("call_type") == "agent_analysis" for run in diagnostics["llm_runs"]))
        finally:
            reset_run_diagnostic_context(token)

    def test_agent_history_snapshot_persists_news_count_and_search_state(self):
        from src.agent.executor import AgentResult
        from src.agent.news_evidence import record_news_evidence

        pipeline = _make_pipeline(agent_mode=True, save_context_snapshot=True)
        pipeline._ensure_agent_history = MagicMock()
        pipeline.search_service.is_available = True
        executor = MagicMock()

        def _run_agent(*args, **kwargs):
            record_news_evidence(3)
            return AgentResult(
                success=True,
                content="{}",
                dashboard={
                    "stock_name": "贵州茅台",
                    "sentiment_score": 66,
                    "trend_prediction": "震荡",
                    "operation_advice": "持有",
                    "decision_type": "hold",
                },
                provider="test",
                model="test-model",
                tool_calls_log=[{"tool": "search_stock_news", "success": True}],
            )

        executor.run.side_effect = _run_agent
        with patch("src.agent.factory.build_agent_executor", return_value=executor):
            result = pipeline._analyze_with_agent(
                code="600519",
                report_type=ReportType.SIMPLE,
                query_id="q-agent-news-count",
                stock_name="贵州茅台",
                realtime_quote=None,
                chip_data=None,
            )

        self.assertIsNotNone(result)
        self.assertEqual(result.news_result_count, 3)
        context_snapshot = pipeline.db.save_analysis_history.call_args.kwargs["context_snapshot"]
        self.assertEqual(context_snapshot["news_result_count"], 3)
        self.assertEqual(context_snapshot["news_search_state"], "retrieved")
        self.assertEqual(context_snapshot["news_search_provider_phase"], "analysis_only")
        self.assertEqual(result.to_dict()["news_result_count"], 3)

    def test_agent_zero_without_tool_call_record_keeps_summary_conservative(self):
        from src.agent.executor import AgentResult
        from src.services.run_diagnostics import build_run_diagnostic_summary

        pipeline = _make_pipeline(agent_mode=True, save_context_snapshot=True)
        pipeline._ensure_agent_history = MagicMock()
        pipeline.search_service.is_available = True
        executor = MagicMock()
        executor.run.return_value = AgentResult(
            success=True,
            content="{}",
            dashboard={
                "stock_name": "贵州茅台",
                "sentiment_score": 66,
                "trend_prediction": "震荡",
                "operation_advice": "持有",
                "decision_type": "hold",
            },
            provider="test",
            model="test-model",
            tool_calls_log=[],
        )
        with patch("src.agent.factory.build_agent_executor", return_value=executor):
            result = pipeline._analyze_with_agent(
                code="600519",
                report_type=ReportType.SIMPLE,
                query_id="q-agent-news-zero",
                stock_name="贵州茅台",
                realtime_quote=None,
                chip_data=None,
            )

        self.assertIsNotNone(result)
        self.assertEqual(result.news_result_count, 0)
        context_snapshot = pipeline.db.save_analysis_history.call_args.kwargs["context_snapshot"]
        self.assertEqual(context_snapshot["news_result_count"], 0)
        self.assertNotIn("news_search_state", context_snapshot)

        summary = build_run_diagnostic_summary(
            context_snapshot=context_snapshot,
            raw_result=result.to_dict(),
            report_saved=True,
        )
        news = summary["components"]["news"]
        self.assertEqual(news["status"], "degraded")
        self.assertEqual(news["message"], "未获取到可用新闻")

    def test_agent_tool_news_results_enter_model_input_and_are_diagnosed_used(self):
        import json
        from datetime import datetime as dt

        from src.agent.executor import AgentResult
        from src.agent.tools import search_tools
        from src.search_service import SearchResponse, SearchResult
        from src.services.run_diagnostics import (
            activate_run_diagnostic_context,
            build_run_diagnostic_summary,
            record_notification_run,
            record_provider_run,
            reset_run_diagnostic_context,
        )

        today = dt.now().date().isoformat()
        results = [
            SearchResult(
                title=f"贵州茅台 600519 最新消息 {index}",
                snippet="公司发布经营数据，稳健增长。",
                url=f"https://example.invalid/news-{index}",
                source="财联社",
                published_date=today,
            )
            for index in range(1, 4)
        ]
        fake_search = MagicMock()
        fake_search.is_available = True
        fake_search.search_stock_news.return_value = SearchResponse(
            query="贵州茅台 600519 最新消息",
            results=results,
            provider="FakeSearch",
            success=True,
        )

        pipeline = _make_pipeline(agent_mode=True, save_context_snapshot=True)
        pipeline._ensure_agent_history = MagicMock(return_value=False)
        pipeline._load_persisted_intelligence_context = MagicMock(return_value=None)
        pipeline.search_service = fake_search

        executor = MagicMock()

        def _run_agent(*args, **kwargs):
            tool_output = search_tools._handle_search_stock_news("600519", "贵州茅台")
            self.assertTrue(tool_output.get("success"))
            return AgentResult(
                success=True,
                content="{}",
                dashboard={
                    "stock_name": "贵州茅台",
                    "sentiment_score": 66,
                    "trend_prediction": "震荡",
                    "operation_advice": "持有",
                    "decision_type": "hold",
                },
                provider="test",
                model="test-model",
                tool_calls_log=[{"tool": "search_stock_news", "success": True}],
                messages=[
                    {
                        "role": "tool",
                        "name": "search_stock_news",
                        "content": json.dumps(tool_output, ensure_ascii=False),
                    }
                ],
            )

        executor.run.side_effect = _run_agent
        token = activate_run_diagnostic_context(
            trace_id="trace-agent-news",
            query_id="q-agent-news-tool",
            stock_code="600519",
            trigger_source="api",
        )
        try:
            record_provider_run(
                data_type="realtime_quote",
                provider="QuoteFetcher",
                operation="get_realtime_quote",
                success=True,
            )
            record_provider_run(
                data_type="daily_data",
                provider="DailyFetcher",
                operation="get_daily_data",
                success=True,
                record_count=30,
            )
            record_notification_run(channel="report", status="skipped", success=False)
            with (
                patch("src.agent.factory.build_agent_executor", return_value=executor),
                patch.object(search_tools, "_get_search_service", return_value=fake_search),
                patch.object(search_tools, "_get_db", return_value=pipeline.db),
            ):
                result = pipeline._analyze_with_agent(
                    code="600519",
                    report_type=ReportType.SIMPLE,
                    query_id="q-agent-news-tool",
                    stock_name="贵州茅台",
                    realtime_quote=None,
                    chip_data=None,
                )
        finally:
            reset_run_diagnostic_context(token)

        self.assertIsNotNone(result)
        self.assertEqual(result.news_result_count, 3)
        self.assertTrue(result.news_evidence_present)
        context_snapshot = pipeline.db.save_analysis_history.call_args.kwargs["context_snapshot"]
        self.assertEqual(context_snapshot["news_result_count"], 3)
        self.assertEqual(context_snapshot["news_search_state"], "retrieved")
        self.assertIs(context_snapshot["news_evidence_present"], True)
        self.assertEqual(
            context_snapshot["analysis_context_pack_overview"]["blocks"][-1]["status"],
            "missing",
        )

        summary = build_run_diagnostic_summary(
            context_snapshot=context_snapshot,
            raw_result=result.to_dict(),
            report_saved=True,
        )
        news = summary["components"]["news"]
        self.assertEqual(news["status"], "ok")
        self.assertEqual(news["message"], "新闻检索返回 3 条结果")
        self.assertIs(news["details"]["analysis_input_used"], True)
        self.assertEqual(news["details"]["analysis_input_source"], "agent_tool_results")

    def test_agent_partial_zero_hit_and_all_failed_align_diagnostics_with_report(self):
        from src.agent.executor import AgentResult
        from src.agent.tools import search_tools
        from src.services.run_diagnostics import (
            build_run_diagnostic_summary,
            record_notification_run,
            record_provider_run,
        )
        from tests.test_notification_empty_news_disclosure import (
            ZERO_HIT_DISCLOSURE,
            NotificationService,
            _StubSearchService,
        )

        for (
            case_name,
            intel_failures,
            expected_state,
            expected_news_status,
            expected_limitation,
        ) in (
            ("partial_zero_hit", {"risk_check"}, "empty", "degraded", "news: empty"),
            (
                "all_failed",
                {"latest_news", "risk_check"},
                "failed",
                "failed",
                "news: fetch_failed",
            ),
        ):
            with self.subTest(case=case_name):
                service = _StubSearchService(
                    intel_counts={"latest_news": 0, "risk_check": 0},
                    intel_failures=intel_failures,
                )
                pipeline = _make_pipeline(agent_mode=True, save_context_snapshot=True)
                pipeline._ensure_agent_history = MagicMock(return_value=False)
                pipeline._load_persisted_intelligence_context = MagicMock(return_value=None)
                pipeline.search_service = service
                executor = MagicMock()

                def _run_agent(*args, **kwargs):
                    search_tools._handle_search_comprehensive_intel("600519", "贵州茅台")
                    return AgentResult(
                        success=True,
                        content="{}",
                        dashboard={
                            "stock_name": "贵州茅台",
                            "sentiment_score": 66,
                            "trend_prediction": "震荡",
                            "operation_advice": "持有",
                            "decision_type": "hold",
                        },
                        provider="test",
                        model="test-model",
                        tool_calls_log=[
                            {
                                "tool": "search_comprehensive_intel",
                                "success": expected_state != "failed",
                            }
                        ],
                    )

                executor.run.side_effect = _run_agent
                token = activate_run_diagnostic_context(
                    trace_id=f"trace-{case_name}",
                    query_id=f"q-{case_name}",
                    stock_code="600519",
                    trigger_source="api",
                )
                try:
                    record_provider_run(
                        data_type="realtime_quote",
                        provider="QuoteFetcher",
                        operation="get_realtime_quote",
                        success=True,
                    )
                    record_provider_run(
                        data_type="daily_data",
                        provider="DailyFetcher",
                        operation="get_daily_data",
                        success=True,
                    )
                    record_notification_run(
                        channel="report",
                        status="skipped",
                        success=False,
                    )
                    with patch("src.agent.factory.build_agent_executor", return_value=executor), \
                         patch.object(search_tools, "_get_search_service", return_value=service), \
                         patch.object(search_tools, "_get_db", return_value=pipeline.db):
                        result = pipeline._analyze_with_agent(
                            code="600519",
                            report_type=ReportType.SIMPLE,
                            query_id=f"q-{case_name}",
                            stock_name="贵州茅台",
                            realtime_quote=None,
                            chip_data=None,
                        )
                finally:
                    reset_run_diagnostic_context(token)

                self.assertIsNotNone(result)
                snapshot = pipeline.db.save_analysis_history.call_args.kwargs["context_snapshot"]
                self.assertEqual(snapshot["news_search_state"], expected_state)
                summary = build_run_diagnostic_summary(
                    context_snapshot=snapshot,
                    raw_result=result.to_dict(),
                    report_saved=True,
                )
                news = summary["components"]["news"]
                self.assertEqual(news["status"], expected_news_status)
                self.assertEqual(news["details"]["search_state"], expected_state)
                if expected_state == "empty":
                    self.assertEqual(news["message"], "新闻搜索无结果")
                else:
                    self.assertIn("新闻检索失败", news["message"])

                report = NotificationService.generate_daily_report(
                    NotificationService(),
                    [result],
                    report_date="2026-08-18",
                )
                self.assertIn(ZERO_HIT_DISCLOSURE, report)
                phase_decision = (result.dashboard or {}).get("phase_decision") or {}
                self.assertIn(
                    expected_limitation,
                    phase_decision.get("data_limitations") or [],
                )
                dashboard_report = NotificationService.generate_dashboard_report(
                    NotificationService(),
                    [result],
                    report_date="2026-08-18",
                )
                self.assertIn(expected_limitation, dashboard_report)

    def test_agent_post_hoc_news_supplement_does_not_pollute_analysis_diagnostics(self):
        from datetime import datetime as dt

        from src.agent.executor import AgentResult
        from src.search_service import SearchResponse, SearchResult, SearchService
        from src.services.run_diagnostics import (
            activate_run_diagnostic_context,
            build_run_diagnostic_summary,
            reset_run_diagnostic_context,
        )

        pipeline = _make_pipeline(agent_mode=True, save_context_snapshot=True)
        pipeline._ensure_agent_history = MagicMock(return_value=False)
        pipeline._load_persisted_intelligence_context = MagicMock(return_value=None)
        service = SearchService(
            bocha_keys=["dummy_key"],
            searxng_public_instances_enabled=False,
            news_max_age_days=3,
            news_strategy_profile="short",
        )
        today = dt.now().date().isoformat()
        fresh_results = [
            SearchResult(
                title=f"贵州茅台 600519 最新公告 {index}",
                snippet="经营数据稳健。",
                url=f"https://example.invalid/post-hoc-{index}",
                source="财联社",
                published_date=today,
            )
            for index in range(1, 4)
        ]

        def _agent_zero(_message, context=None):
            del context
            return AgentResult(
                success=True,
                content="{}",
                dashboard={
                    "stock_name": "贵州茅台",
                    "sentiment_score": 66,
                    "trend_prediction": "震荡",
                    "operation_advice": "持有",
                    "decision_type": "hold",
                },
                provider="test",
                model="test-model",
                tool_calls_log=[],
            )

        executor = MagicMock()
        executor.run.side_effect = _agent_zero

        cases = (
            (
                "success",
                SearchResponse(
                    query="贵州茅台 600519 最新消息",
                    results=fresh_results,
                    provider="Tavily",
                    success=True,
                ),
                None,
            ),
            ("timeout", None, TimeoutError("post-hoc provider timed out")),
        )
        for name, search_response, search_error in cases:
            with self.subTest(case=name):
                provider = SimpleNamespace(is_available=True, name="Tavily")
                if search_error is not None:
                    provider.search = MagicMock(side_effect=search_error)
                else:
                    provider.search = MagicMock(return_value=search_response)
                service._providers = [provider]
                pipeline.search_service = service
                pipeline.db.save_analysis_history.reset_mock()
                pipeline.db.save_analysis_history.return_value = MagicMock()

                token = activate_run_diagnostic_context(
                    trace_id=f"trace-post-hoc-{name}",
                    query_id=f"q-post-hoc-{name}",
                    stock_code="600519",
                    trigger_source="api",
                )
                try:
                    with patch("src.agent.factory.build_agent_executor", return_value=executor):
                        result = pipeline._analyze_with_agent(
                            code="600519",
                            report_type=ReportType.SIMPLE,
                            query_id=f"q-post-hoc-{name}",
                            stock_name="贵州茅台",
                            realtime_quote=None,
                            chip_data=None,
                        )
                finally:
                    reset_run_diagnostic_context(token)

                self.assertIsNotNone(result)
                self.assertEqual(result.news_result_count, 0)
                context_snapshot = pipeline.db.save_analysis_history.call_args.kwargs["context_snapshot"]
                diagnostics = context_snapshot["diagnostics"]
                self.assertEqual(
                    [
                        run for run in diagnostics["provider_runs"]
                        if run.get("data_type") == "news_search"
                    ],
                    [],
                )
                summary = build_run_diagnostic_summary(
                    context_snapshot=context_snapshot,
                    raw_result=result.to_dict(),
                    report_saved=True,
                )
                news = summary["components"]["news"]
                self.assertEqual(news["status"], "degraded")
                self.assertEqual(news["message"], "未获取到可用新闻")
                self.assertNotEqual(news["status"], "failed")

    def test_decision_signal_helper_uses_saved_history_id(self):
        pipeline = _make_pipeline(agent_mode=False, save_context_snapshot=True)
        pipeline.trace_id = "trace-helper"
        pipeline.query_source = "api"
        result = _analysis_result()
        context_snapshot = {"market_phase_summary": _phase_payload()}

        with patch("src.core.pipeline.extract_and_persist_from_analysis_result") as mock_extract:
            pipeline._extract_decision_signal_after_history_save(
                result=result,
                query_id="q-helper",
                source_report_id=42,
                report_type=ReportType.SIMPLE.value,
                context_snapshot=context_snapshot,
            )

        pipeline.db.get_latest_analysis_history_id.assert_not_called()
        mock_extract.assert_called_once()
        self.assertIs(mock_extract.call_args.args[0], result)
        kwargs = mock_extract.call_args.kwargs
        self.assertIs(kwargs["context_snapshot"], context_snapshot)
        self.assertEqual(kwargs["source_report_id"], 42)
        self.assertEqual(kwargs["trace_id"], "trace-helper")
        self.assertEqual(kwargs["query_source"], "api")
        self.assertEqual(kwargs["report_type"], ReportType.SIMPLE.value)
        self.assertEqual(kwargs["profile_source"], "auto_default")

    def test_decision_signal_helper_failure_does_not_raise(self):
        pipeline = _make_pipeline(agent_mode=False, save_context_snapshot=True)

        with patch(
            "src.core.pipeline.extract_and_persist_from_analysis_result",
            side_effect=RuntimeError("boom"),
        ):
            pipeline._extract_decision_signal_after_history_save(
                result=_analysis_result(),
                query_id="q-helper-fail",
                source_report_id=42,
                report_type=ReportType.SIMPLE.value,
                context_snapshot={"market_phase_summary": _phase_payload()},
            )

    def test_legacy_pipeline_extracts_decision_signal_with_saved_history_id(self):
        pipeline = _make_pipeline(agent_mode=False, save_context_snapshot=True)
        pipeline.trace_id = "trace-runtime"
        pipeline.query_source = "api"
        pipeline.db.save_analysis_history.return_value = 42
        phase_context = SimpleNamespace(to_dict=MagicMock(return_value=_phase_payload()))

        with (
            patch("src.core.pipeline.build_market_phase_context", return_value=phase_context),
            patch("src.core.pipeline.extract_and_persist_from_analysis_result") as mock_extract,
        ):
            result = pipeline.analyze_stock(
                "600519",
                ReportType.SIMPLE,
                "q-runtime-signal",
                current_time=datetime(2026, 3, 27, 10, 0),
            )

        self.assertIsNotNone(result)
        mock_extract.assert_called_once()
        kwargs = mock_extract.call_args.kwargs
        self.assertEqual(kwargs["source_report_id"], 42)
        self.assertEqual(kwargs["trace_id"], "trace-runtime")
        self.assertEqual(kwargs["query_source"], "api")
        self.assertEqual(kwargs["report_type"], ReportType.SIMPLE.value)
        self.assertEqual(kwargs["profile_source"], "auto_default")
        # No index target -> no market override.
        self.assertIsNone(kwargs["market_override"])

    def test_legacy_pipeline_passes_market_override_cn_for_index_target(self):
        """V8 — index targets must reach extract_and_persist_from_analysis_result
        with market_override="cn" via the real wiring (not a mocked helper)."""
        from src.services.stock_list_parser import ParseStatus, parse_analysis_target

        target = parse_analysis_target("sh000016")
        self.assertEqual(target.asset_type, ParseStatus.INDEX)

        pipeline = _make_pipeline(agent_mode=False, save_context_snapshot=True)
        pipeline.trace_id = "trace-index"
        pipeline.query_source = "api"
        pipeline.db.save_analysis_history.return_value = 42
        phase_context = SimpleNamespace(to_dict=MagicMock(return_value=_phase_payload()))

        with (
            patch("src.core.pipeline.build_market_phase_context", return_value=phase_context),
            patch("src.core.pipeline.extract_and_persist_from_analysis_result") as mock_extract,
        ):
            result = pipeline.analyze_stock(
                "sh000016",
                ReportType.SIMPLE,
                "q-index-signal",
                current_time=datetime(2026, 3, 27, 10, 0),
                analysis_target=target,
            )

        self.assertIsNotNone(result)
        mock_extract.assert_called_once()
        kwargs = mock_extract.call_args.kwargs
        self.assertEqual(kwargs["source_report_id"], 42)
        self.assertEqual(kwargs["market_override"], "cn")

    def test_legacy_pipeline_passes_market_override_none_for_stock_target(self):
        """Stock targets (and analysis_target=None) must keep market_override=None."""
        from src.services.stock_list_parser import parse_analysis_target

        target = parse_analysis_target("600519")
        self.assertEqual(target.asset_type, "stock")

        pipeline = _make_pipeline(agent_mode=False, save_context_snapshot=True)
        pipeline.trace_id = "trace-stock"
        pipeline.query_source = "api"
        pipeline.db.save_analysis_history.return_value = 42
        phase_context = SimpleNamespace(to_dict=MagicMock(return_value=_phase_payload()))

        with (
            patch("src.core.pipeline.build_market_phase_context", return_value=phase_context),
            patch("src.core.pipeline.extract_and_persist_from_analysis_result") as mock_extract,
        ):
            result = pipeline.analyze_stock(
                "600519",
                ReportType.SIMPLE,
                "q-stock-signal",
                current_time=datetime(2026, 3, 27, 10, 0),
                analysis_target=target,
            )

        self.assertIsNotNone(result)
        mock_extract.assert_called_once()
        self.assertIsNone(mock_extract.call_args.kwargs["market_override"])

    def test_legacy_pipeline_does_not_extract_when_history_save_fails(self):
        pipeline = _make_pipeline(agent_mode=False, save_context_snapshot=True)
        pipeline.db.save_analysis_history.return_value = 0
        phase_context = SimpleNamespace(to_dict=MagicMock(return_value=_phase_payload()))

        with (
            patch("src.core.pipeline.build_market_phase_context", return_value=phase_context),
            patch("src.core.pipeline.extract_and_persist_from_analysis_result") as mock_extract,
        ):
            result = pipeline.analyze_stock(
                "600519",
                ReportType.SIMPLE,
                "q-runtime-no-signal",
                current_time=datetime(2026, 3, 27, 10, 0),
            )

        self.assertIsNotNone(result)
        mock_extract.assert_not_called()

    def test_legacy_pipeline_extract_failure_does_not_mark_history_save_failed(self):
        pipeline = _make_pipeline(agent_mode=False, save_context_snapshot=True)
        pipeline.db.save_analysis_history.return_value = 42
        phase_context = SimpleNamespace(to_dict=MagicMock(return_value=_phase_payload()))

        with (
            patch("src.core.pipeline.build_market_phase_context", return_value=phase_context),
            patch(
                "src.core.pipeline.extract_and_persist_from_analysis_result",
                side_effect=RuntimeError("boom"),
            ) as mock_extract,
            patch("src.core.pipeline.record_history_run") as mock_record,
        ):
            result = pipeline.analyze_stock(
                "600519",
                ReportType.SIMPLE,
                "q-runtime-extract-fail",
                current_time=datetime(2026, 3, 27, 10, 0),
            )

        self.assertIsNotNone(result)
        mock_extract.assert_called_once()
        self.assertEqual(mock_record.call_args.kwargs["analysis_history_id"], 42)
        self.assertTrue(mock_record.call_args.kwargs["report_saved"])

    def test_agent_pipeline_extracts_decision_signal_with_saved_history_id(self):
        pipeline = _make_pipeline(agent_mode=True, save_context_snapshot=True)
        pipeline.db.save_analysis_history.return_value = 84
        pipeline._ensure_agent_history = MagicMock()
        phase_payload = _phase_payload()

        from src.agent.executor import AgentResult

        agent_result = AgentResult(
            success=True,
            content="{}",
            dashboard={
                "stock_name": "贵州茅台",
                "sentiment_score": 66,
                "trend_prediction": "震荡",
                "operation_advice": "持有",
                "decision_type": "hold",
            },
            provider="test",
        )
        executor = MagicMock()
        executor.run.return_value = agent_result

        with (
            patch("src.agent.factory.build_agent_executor", return_value=executor),
            patch("src.core.pipeline.extract_and_persist_from_analysis_result") as mock_extract,
        ):
            result = pipeline._analyze_with_agent(
                code="600519",
                report_type=ReportType.SIMPLE,
                query_id="q-agent-signal",
                stock_name="贵州茅台",
                realtime_quote=None,
                chip_data=None,
                fundamental_context={"market": "cn"},
                trend_result=None,
                market_phase_context=phase_payload,
                market_phase_summary=phase_payload,
            )

        self.assertIsNotNone(result)
        mock_extract.assert_called_once()
        kwargs = mock_extract.call_args.kwargs
        self.assertEqual(kwargs["source_report_id"], 84)
        self.assertEqual(kwargs["report_type"], ReportType.SIMPLE.value)
        self.assertEqual(kwargs["profile_source"], "auto_default")
        self.assertIs(kwargs["context_snapshot"], pipeline.db.save_analysis_history.call_args.kwargs["context_snapshot"])


if __name__ == "__main__":
    unittest.main()
