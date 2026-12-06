# -*- coding: utf-8 -*-
"""Offline regression tests for closed-loop outcome evaluation, portfolio context hydration,
AgentOrchestrator context forwarding, and post-Agent news search deduplication.
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import main
from src.agent.agents.technical_agent import TechnicalAgent
from src.agent.executor import AgentResult
from src.agent.news_evidence import record_news_evidence, record_news_response
from src.agent.orchestrator import AgentOrchestrator
from src.agent.stock_scope import resolve_stock_scope
from src.config import Config
from src.core.pipeline import StockAnalysisPipeline
from src.enums import ReportType
from src.services.backtest_service import BacktestService
from src.services.portfolio_service import PortfolioService
from src.repositories.portfolio_repo import PortfolioRepository
from src.storage import (
    AnalysisHistory,
    BacktestResult,
    DatabaseManager,
    DecisionSignalOutcomeRecord,
    DecisionSignalRecord,
    SkillOpinionOutcomeRecord,
    SkillOpinionSampleRecord,
    StockDaily,
)


@pytest.fixture()
def isolated_db(tmp_path):
    old_env = {
        key: os.environ.get(key)
        for key in ("DATABASE_PATH", "ENV_FILE", "BACKTEST_EVAL_WINDOW_DAYS")
    }
    env_file = tmp_path / ".env"
    env_file.write_text("STOCK_LIST=600519\n", encoding="utf-8")
    os.environ["ENV_FILE"] = str(env_file)
    os.environ["DATABASE_PATH"] = str(tmp_path / "closed_loop_test.db")
    os.environ["BACKTEST_EVAL_WINDOW_DAYS"] = "3"

    Config.reset_instance()
    DatabaseManager.reset_instance()
    db = DatabaseManager.get_instance()
    try:
        yield db
    finally:
        DatabaseManager.reset_instance()
        Config.reset_instance()
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_auto_backtest_evaluates_skill_opinion_and_decision_signal_outcomes(
    isolated_db: DatabaseManager,
) -> None:
    """_run_auto_backtest -> BacktestService.run_backtest should evaluate both sidecar outcome tables."""
    created_at = datetime(2024, 2, 1, 15, 30, 0)
    snapshot = json.dumps(
        {
            "enhanced_context": {"date": "2024-02-01"},
            "market_phase_summary": {
                "phase": "postmarket",
                "market": "cn",
                "session_date": "2024-02-01",
                "effective_daily_bar_date": "2024-02-01",
            },
        }
    )

    with isolated_db.get_session() as session:
        history = AnalysisHistory(
            query_id="q-closed-loop-1",
            code="600519",
            name="贵州茅台",
            report_type="simple",
            sentiment_score=82,
            operation_advice="买入",
            trend_prediction="看多",
            analysis_summary="trend up",
            stop_loss=95.0,
            take_profit=112.0,
            created_at=created_at,
            context_snapshot=snapshot,
        )
        session.add(history)
        session.flush()

        session.add(
            SkillOpinionSampleRecord(
                analysis_history_id=history.id,
                stock_code="600519",
                skill_id="bull_trend",
                signal="buy",
                confidence=0.85,
                sample_schema_version="skill-opinion-sample-v1",
                created_at=created_at,
            )
        )
        session.add(
            DecisionSignalRecord(
                trace_id="trace-closed-loop-1",
                stock_code="600519",
                stock_name="贵州茅台",
                market="cn",
                market_phase="postmarket",
                trigger_source="schedule",
                action="buy",
                action_label="买入",
                horizon="3d",
                reason="trend up",
                source_type="analysis",
                source_report_id=history.id,
                plan_quality="complete",
                status="active",
                created_at=created_at,
                data_quality_summary_json='{"level": "good"}',
                metadata_json=json.dumps(
                    {
                        "market_phase_summary": {"session_date": "2024-02-01"},
                        "holding_state": "empty",
                    }
                ),
            )
        )
        session.add_all(
            [
                StockDaily(code="600519", date=date(2024, 2, 1), open=100.0, high=101.0, low=99.0, close=100.0),
                StockDaily(code="600519", date=date(2024, 2, 2), open=101.0, high=104.0, low=100.0, close=103.0),
                StockDaily(code="600519", date=date(2024, 2, 5), open=103.0, high=106.0, low=102.0, close=105.0),
                StockDaily(code="600519", date=date(2024, 2, 6), open=105.0, high=109.0, low=104.0, close=108.0),
            ]
        )
        session.commit()

    cfg = SimpleNamespace(
        backtest_enabled=True,
        backtest_eval_window_days=3,
        backtest_min_age_days=0,
    )
    main._run_auto_backtest(cfg)

    with isolated_db.get_session() as session:
        bt_rows = session.query(BacktestResult).all()
        skill_outcomes = session.query(SkillOpinionOutcomeRecord).all()
        signal_outcomes = session.query(DecisionSignalOutcomeRecord).all()

    assert len(bt_rows) == 1
    assert bt_rows[0].eval_status == "completed"

    by_horizon = {row.horizon: row for row in skill_outcomes}
    assert by_horizon["1d"].eval_status == "evaluated"
    assert by_horizon["1d"].outcome == "hit"
    assert by_horizon["3d"].eval_status == "evaluated"
    assert by_horizon["3d"].outcome == "hit"

    assert len(signal_outcomes) == 1
    assert signal_outcomes[0].horizon == "3d"
    assert signal_outcomes[0].eval_status == "completed"
    assert signal_outcomes[0].outcome == "hit"


def test_backtest_sidecar_outcome_failures_and_large_limits_do_not_break_backtest(
    isolated_db: DatabaseManager,
) -> None:
    """Sidecar outcome exceptions or limit > 500 must never break BacktestService.run_backtest."""
    service = BacktestService(isolated_db)

    with (
        patch(
            "src.services.skill_opinion_outcome_service.SkillOpinionOutcomeService.run_outcomes",
            side_effect=RuntimeError("skill outcome boom"),
        ) as mock_skill_run,
        patch(
            "src.services.decision_signal_outcome_service.DecisionSignalOutcomeService.run_outcomes",
            side_effect=RuntimeError("signal outcome boom"),
        ) as mock_signal_run,
    ):
        stats = service.run_backtest(
            code="600519",
            force=True,
            eval_window_days=3,
            min_age_days=0,
            limit=1200,
        )

    assert stats["processed"] == 0
    assert stats["errors"] == 0
    mock_skill_run.assert_called_once_with(stock_code="600519", limit=500)
    mock_signal_run.assert_called_once_with(stock_code="600519", force=True, limit=500)


def test_orchestrator_build_context_preserves_fundamental_and_portfolio_context() -> None:
    """AgentOrchestrator._build_context must copy fundamental_context and portfolio_context into ctx.data."""
    orch = AgentOrchestrator(tool_registry=MagicMock(), llm_adapter=MagicMock())
    fundamental_ctx = {"status": "ok", "valuation": {"pe_ttm": 22.5}}
    portfolio_ctx = {"account_id": 1, "symbol": "SH600519", "quantity": 100.0, "avg_cost": 1500.0}

    ctx = orch._build_context(
        "Analyze 600519",
        context={
            "stock_code": "600519",
            "stock_name": "贵州茅台",
            "fundamental_context": fundamental_ctx,
            "portfolio_context": portfolio_ctx,
        },
    )

    fundamental_ctx["status"] = "mutated"
    portfolio_ctx["quantity"] = 999.0

    assert ctx.get_data("fundamental_context") == {"status": "ok", "valuation": {"pe_ttm": 22.5}}
    assert ctx.get_data("portfolio_context") == {
        "account_id": 1,
        "symbol": "SH600519",
        "quantity": 100.0,
        "avg_cost": 1500.0,
    }

    tech_agent = TechnicalAgent(tool_registry=MagicMock(), llm_adapter=MagicMock())
    tech_agent.memory.enabled = False
    injected = tech_agent._inject_cached_data(ctx)
    assert "[Pre-fetched: fundamental_context]" in injected
    assert "[Pre-fetched: portfolio_context]" in injected

    switched = resolve_stock_scope(
        "换成 000001 分析",
        {
            "stock_code": "600519",
            "stock_name": "贵州茅台",
            "fundamental_context": {"status": "ok"},
            "portfolio_context": {"quantity": 100.0},
        },
        registry=False,
    )
    assert switched.stock_scope is not None
    assert switched.stock_scope.mode == "switch"
    assert "fundamental_context" not in switched.effective_context
    assert "portfolio_context" not in switched.effective_context


def test_pipeline_auto_hydrates_open_local_portfolio_position_without_network_calls(
    isolated_db: DatabaseManager,
) -> None:
    """process_single_stock should auto-hydrate open SQLite holdings (> 0) with zero live quote calls."""
    repo = PortfolioRepository(db_manager=isolated_db)
    portfolio_service = PortfolioService(repo=repo)

    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.db = isolated_db
    pipeline.portfolio_context = None
    pipeline.query_id = "q-hydrate"
    pipeline.trace_id = "t-hydrate"
    pipeline.query_source = "schedule"
    pipeline.progress_callback = None

    # 1. Empty portfolio -> None
    assert pipeline._resolve_local_portfolio_context("600519") is None

    # 2. Seed an active account + open position + local StockDaily close
    account = portfolio_service.create_account(
        name="Main CN",
        broker="manual",
        market="cn",
        base_currency="CNY",
    )
    account_id = int(account["id"])
    with isolated_db.get_session() as session:
        session.add(
            StockDaily(
                code="600519",
                date=date(2026, 5, 20),
                open=1580.0,
                high=1610.0,
                low=1575.0,
                close=1600.0,
            )
        )
        session.commit()

    portfolio_service.record_trade(
        account_id=account_id,
        symbol="SH600519",
        trade_date=date(2026, 5, 18),
        side="buy",
        quantity=100.0,
        price=1500.0,
        fee=5.0,
        tax=0.0,
        market="cn",
        currency="CNY",
    )

    with patch.object(
        PortfolioService,
        "_fetch_realtime_position_price",
        side_effect=AssertionError("realtime network call must not happen during auto-hydration"),
    ):
        hydrated = pipeline._resolve_local_portfolio_context("600519")

    assert hydrated is not None
    assert hydrated["account_id"] == account_id
    assert hydrated["account_name"] == "Main CN"
    assert hydrated["symbol"] == "SH600519"
    assert hydrated["quantity"] == 100.0
    assert hydrated["avg_cost"] == pytest.approx(1500.05)
    assert hydrated["price_source"] == "history_close"

    # Verify process_single_stock forwards hydrated portfolio_context into analyze_stock
    pipeline.fetch_and_save_stock_data = MagicMock(return_value=(True, None))
    captured_kwargs = {}

    def fake_analyze_stock(code, report_type, query_id, current_time=None, analysis_target=None, *, portfolio_context=None):
        captured_kwargs["code"] = code
        captured_kwargs["portfolio_context"] = portfolio_context
        return None

    pipeline.analyze_stock = fake_analyze_stock
    pipeline.process_single_stock("600519", skip_analysis=False, report_type=ReportType.SIMPLE)
    assert captured_kwargs["portfolio_context"] is not None
    assert captured_kwargs["portfolio_context"]["quantity"] == 100.0

    # 3. Sell all shares -> closed position (quantity == 0) must return None
    portfolio_service.record_trade(
        account_id=account_id,
        symbol="SH600519",
        trade_date=date(2026, 5, 19),
        side="sell",
        quantity=100.0,
        price=1600.0,
        fee=5.0,
        tax=1.0,
        market="cn",
        currency="CNY",
    )
    assert pipeline._resolve_local_portfolio_context("600519") is None


def test_agent_mode_reuses_captured_news_without_duplicate_live_search() -> None:
    """When Agent tools already collected news in news_evidence, pipeline must not re-call search_stock_news."""
    with (
        patch("src.core.pipeline.get_config") as mock_config,
        patch("src.core.pipeline.get_db"),
        patch("src.core.pipeline.DataFetcherManager"),
        patch("src.core.pipeline.GeminiAnalyzer"),
        patch("src.core.pipeline.NotificationService"),
        patch("src.core.pipeline.SearchService"),
        patch("src.agent.factory.build_agent_executor") as mock_build_executor,
    ):
        mock_cfg = MagicMock()
        mock_cfg.max_workers = 2
        mock_cfg.agent_mode = True
        mock_cfg.agent_max_steps = 6
        mock_cfg.agent_skills = []
        mock_cfg.bocha_api_keys = []
        mock_cfg.tavily_api_keys = []
        mock_cfg.anspire_api_keys = []
        mock_cfg.brave_api_keys = []
        mock_cfg.serpapi_keys = []
        mock_cfg.minimax_api_keys = []
        mock_cfg.searxng_base_urls = []
        mock_cfg.searxng_public_instances_enabled = False
        mock_cfg.news_max_age_days = 7
        mock_cfg.enable_realtime_quote = False
        mock_cfg.enable_chip_distribution = False
        mock_cfg.save_context_snapshot = False
        mock_cfg.report_language = "zh"
        mock_config.return_value = mock_cfg

        pipeline = StockAnalysisPipeline(config=mock_cfg, query_id="q-dedup-news", query_source="cli")
        pipeline.search_service.is_available = True
        pipeline.db.save_analysis_history.return_value = 101
        pipeline._extract_decision_signal_after_history_save = MagicMock()

        captured_resp = SimpleNamespace(
            success=True,
            query="贵州茅台 最新消息",
            provider="bocha",
            results=[
                SimpleNamespace(
                    title="茅台批价企稳",
                    snippet="渠道库存良性",
                    url="https://example.com/news/1",
                    source="财联社",
                    published_date="2026-05-20",
                )
            ],
        )

        def fake_executor_run(_message, context=None):
            del context
            record_news_evidence(len(captured_resp.results))
            record_news_response("latest_news", captured_resp)
            return AgentResult(
                success=True,
                content="{}",
                dashboard={
                    "stock_name": "贵州茅台",
                    "sentiment_score": 76,
                    "trend_prediction": "震荡看多",
                    "operation_advice": "买入",
                    "decision_type": "buy",
                },
                provider="gemini",
            )

        mock_executor = MagicMock()
        mock_executor.run.side_effect = fake_executor_run
        mock_build_executor.return_value = mock_executor

        result = pipeline._analyze_with_agent(
            code="600519",
            report_type=ReportType.SIMPLE,
            query_id="q-dedup-news",
            stock_name="股票600519",
            realtime_quote=None,
            chip_data=None,
        )

        assert result is not None
        assert result.news_result_count == 1
        pipeline.search_service.search_stock_news.assert_not_called()
        pipeline.db.save_news_intel.assert_called_once()
        save_kwargs = pipeline.db.save_news_intel.call_args.kwargs
        assert save_kwargs["code"] == "600519"
        assert save_kwargs["name"] == "贵州茅台"
        assert save_kwargs["dimension"] == "latest_news"
        assert save_kwargs["response"] is captured_resp
        assert save_kwargs["query_context"]["query_id"] == "q-dedup-news"
