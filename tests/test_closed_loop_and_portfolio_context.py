# -*- coding: utf-8 -*-
"""Offline regression tests for closed-loop outcome evaluation, portfolio context hydration,
AgentOrchestrator privacy-safe context forwarding, and post-Agent news attribution/deduplication.
"""

from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import event

import main
from src.agent.agents.technical_agent import TechnicalAgent
from src.agent.executor import AgentResult
from src.agent.news_evidence import (
    activate_news_evidence_scope,
    get_current_news_evidence,
    reset_news_evidence_scope,
)
from src.agent.orchestrator import AgentOrchestrator
from src.agent.stock_scope import resolve_stock_scope
from src.agent.tools import search_tools
from src.agent.tools.execution import TOOL_CANCEL_EVENT
from src.config import Config
from src.core.pipeline import StockAnalysisPipeline
from src.enums import ReportType
from src.repositories.portfolio_repo import PortfolioRepository
from src.search_service import SearchResponse, SearchResult
from src.services.backtest_service import BacktestService
from src.services.decision_signal_outcome_service import DECISION_SIGNAL_OUTCOME_ENGINE_VERSION
from src.services.portfolio_service import PortfolioService
from src.storage import (
    AnalysisHistory,
    BacktestResult,
    DatabaseManager,
    DecisionSignalOutcomeRecord,
    DecisionSignalRecord,
    NewsIntel,
    SkillOpinionOutcomeRecord,
    SkillOpinionSampleRecord,
    StockDaily,
    utc_naive_now,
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
            min_age_days=5,
            analysis_date_from=date(2024, 1, 1),
            analysis_date_to=date(2024, 1, 31),
            limit=1200,
        )

    assert stats["processed"] == 0
    assert stats["errors"] == 0
    skill_kwargs = mock_skill_run.call_args.kwargs
    assert skill_kwargs["stock_code"] == "600519"
    assert "SH600519" in skill_kwargs["stock_codes"]
    assert skill_kwargs["market"] == "cn"
    assert skill_kwargs["min_age_days"] == 5
    assert skill_kwargs["analysis_date_from"] == date(2024, 1, 1)
    assert skill_kwargs["analysis_date_to"] == date(2024, 1, 31)
    assert skill_kwargs["limit"] == 500

    signal_kwargs = mock_signal_run.call_args.kwargs
    assert signal_kwargs["stock_code"] == "600519"
    assert "SH600519" in signal_kwargs["stock_codes"]
    assert signal_kwargs["market"] == "cn"
    assert signal_kwargs["force"] is True
    assert signal_kwargs["limit"] == 500
    assert signal_kwargs["min_age_days"] == 5
    assert signal_kwargs["analysis_date_from"] == date(2024, 1, 1)
    assert signal_kwargs["analysis_date_to"] == date(2024, 1, 31)


def test_orchestrator_and_base_agent_never_send_sensitive_portfolio_fields_to_llm(
    isolated_db: DatabaseManager,
) -> None:
    """OR-COR-6d09bb7d / e10bbe2c: multi-agent prompts must strip account IDs, names, quantities, costs, and PnL."""
    orch = AgentOrchestrator(tool_registry=MagicMock(), llm_adapter=MagicMock())
    fundamental_ctx = {"status": "ok", "valuation": {"pe_ttm": 22.5}}
    raw_portfolio_ctx = {
        "account_id": 42,
        "account_name": "Secret Private Brokerage",
        "symbol": "SH600519",
        "market": "cn",
        "currency": "CNY",
        "quantity": 1234.5,
        "avg_cost": 1523.45,
        "total_cost": 1880699.025,
        "unrealized_pnl_base": 98765.43,
        "unrealized_pnl_pct": 5.25,
        "price_source": "history_close",
        "price_date": "2026-05-20",
        "price_available": True,
        "price_stale": False,
        "cost_method": "fifo",
    }

    ctx = orch._build_context(
        "Analyze 600519",
        context={
            "stock_code": "600519",
            "stock_name": "贵州茅台",
            "fundamental_context": fundamental_ctx,
            "portfolio_context": raw_portfolio_ctx,
        },
    )

    fundamental_ctx["status"] = "mutated"
    raw_portfolio_ctx["quantity"] = 9999.0

    assert ctx.get_data("fundamental_context") == {"status": "ok", "valuation": {"pe_ttm": 22.5}}
    assert ctx.get_data("portfolio_context") == {
        "holding_state": "holding",
        "price_available": True,
        "price_stale": False,
    }

    tech_agent = TechnicalAgent(tool_registry=MagicMock(), llm_adapter=MagicMock())
    tech_agent.memory.enabled = False
    messages = tech_agent._build_messages(ctx)
    prompt_blob = "\n".join(str(msg.get("content") or "") for msg in messages)
    assert "[Pre-fetched: fundamental_context]" in prompt_blob
    assert '"holding_state": "holding"' in prompt_blob
    for forbidden in (
        "account_id",
        "account_name",
        "Secret Private Brokerage",
        "avg_cost",
        "total_cost",
        "unrealized_pnl_base",
        "unrealized_pnl_pct",
        "1234.5",
        "1523.45",
        "1880699",
        "98765.43",
        "5.25",
    ):
        assert forbidden not in prompt_blob

    # Defense-in-depth: even if raw sensitive portfolio_context is injected directly into ctx.data,
    # BaseAgent._inject_cached_data must sanitize it before serialization.
    ctx.set_data("portfolio_context", dict(raw_portfolio_ctx))
    injected_direct = tech_agent._inject_cached_data(ctx)
    assert '"holding_state": "holding"' in injected_direct
    for forbidden in (
        "account_id",
        "account_name",
        "Secret Private Brokerage",
        "avg_cost",
        "total_cost",
        "unrealized_pnl",
        "9999.0",
        "1523.45",
        "98765.43",
    ):
        assert forbidden not in injected_direct

    # Stock switch cleanup must still remove portfolio_context and fundamental_context.
    switched = resolve_stock_scope(
        "换成 000001 分析",
        {
            "stock_code": "600519",
            "stock_name": "贵州茅台",
            "fundamental_context": {"status": "ok"},
            "portfolio_context": {"holding_state": "holding"},
        },
        registry=False,
    )
    assert switched.stock_scope is not None
    assert switched.stock_scope.mode == "switch"
    assert "fundamental_context" not in switched.effective_context
    assert "portfolio_context" not in switched.effective_context

    # End-to-end pipeline._analyze_with_agent: external executor receives ONLY sanitized portfolio_context,
    # while internal DecisionSignalRecord still records holding_state="holding".
    mock_cfg = MagicMock()
    mock_cfg.max_workers = 1
    mock_cfg.agent_mode = True
    mock_cfg.agent_max_steps = 4
    mock_cfg.agent_skills = []
    mock_cfg.save_context_snapshot = True
    mock_cfg.report_language = "zh"
    mock_cfg.agent_litellm_model = "test-model"

    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.config = mock_cfg
    pipeline.db = isolated_db
    pipeline.search_service = SimpleNamespace(is_available=False)
    pipeline.social_sentiment_service = None
    pipeline.intelligence_service = None
    pipeline.analysis_skills = None
    pipeline.save_context_snapshot = True
    pipeline.query_id = "q-privacy-e2e"
    pipeline.trace_id = "t-privacy-e2e"
    pipeline.query_source = "schedule"
    pipeline.source_message = None
    pipeline.portfolio_context = None
    pipeline.progress_callback = None
    pipeline._ensure_agent_history = MagicMock()
    pipeline._load_agent_analysis_context = MagicMock(return_value={})
    pipeline._load_persisted_intelligence_context = MagicMock(return_value=None)
    pipeline._append_daily_data_source = MagicMock()

    seen_initial_context = {}

    def fake_run(_message, context=None):
        seen_initial_context.update(context or {})
        return AgentResult(
            success=True,
            content="{}",
            dashboard={
                "stock_name": "贵州茅台",
                "sentiment_score": 78,
                "trend_prediction": "震荡看多",
                "operation_advice": "买入",
                "decision_type": "buy",
            },
            provider="test",
        )

    mock_executor = MagicMock()
    mock_executor.run.side_effect = fake_run

    with patch("src.agent.factory.build_agent_executor", return_value=mock_executor):
        result = pipeline._analyze_with_agent(
            code="600519",
            report_type=ReportType.SIMPLE,
            query_id="q-privacy-e2e",
            stock_name="贵州茅台",
            realtime_quote=None,
            chip_data=None,
            portfolio_context=raw_portfolio_ctx,
        )

    assert result is not None and result.success
    assert seen_initial_context["portfolio_context"] == {
        "holding_state": "holding",
        "price_available": True,
        "price_stale": False,
    }
    assert "Secret Private Brokerage" not in json.dumps(seen_initial_context, ensure_ascii=False)
    assert "1523.45" not in json.dumps(seen_initial_context, ensure_ascii=False)

    with isolated_db.get_session() as session:
        signals = session.query(DecisionSignalRecord).all()
    assert len(signals) == 1
    signal_meta = json.loads(signals[0].metadata_json or "{}")
    assert signal_meta.get("holding_state") == "holding"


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


def test_us_intraday_hydration_after_server_midnight(isolated_db: DatabaseManager) -> None:
    service = PortfolioService(repo=PortfolioRepository(db_manager=isolated_db))
    account = service.create_account(name="US", broker="manual", market="us", base_currency="USD")
    service.record_trade(
        account_id=account["id"], symbol="AAPL", trade_date=date(2026, 1, 2),
        side="buy", quantity=1, price=180, market="us", currency="USD",
    )
    with isolated_db.get_session() as session:
        session.add(StockDaily(code="AAPL", date=date(2026, 1, 12), close=205))
        session.commit()
    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.db = isolated_db
    reference = datetime(2026, 1, 13, 2, tzinfo=timezone(timedelta(hours=8)))
    context = pipeline._resolve_local_portfolio_context("AAPL", current_time=reference)
    assert context["price_date"] == "2026-01-12"
    assert context["price_available"]
    assert not context["price_stale"]


def _tokyo_portfolio_pipeline(db: DatabaseManager, quote_key: str) -> StockAnalysisPipeline:
    service = PortfolioService(repo=PortfolioRepository(db_manager=db))
    account = service.create_account(name="Tokyo", broker="manual", market="jp", base_currency="JPY")
    service.record_trade(
        account_id=account["id"], symbol="8035", trade_date=date(2026, 5, 18),
        side="buy", quantity=50, price=25000, market="jp", currency="JPY",
    )
    with db.get_session() as session:
        session.add(StockDaily(code=quote_key, date=date(2026, 5, 22), close=26000))
        session.commit()
    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.db = db
    return pipeline


@pytest.mark.parametrize("quote_key", ["8035", "8035.T"])
def test_hydration_quote_key_preserves_weekend_freshness(isolated_db: DatabaseManager, quote_key: str) -> None:
    pipeline = _tokyo_portfolio_pipeline(isolated_db, quote_key)
    sunday = datetime(2026, 5, 24, 6, tzinfo=timezone.utc)
    context = pipeline._resolve_local_portfolio_context("8035.T", current_time=sunday)
    assert context["price_date"] == "2026-05-22"
    assert context["price_available"]
    assert not context["price_stale"]
    with patch("src.core.trading_calendar._XCALS_AVAILABLE", False):
        fallback = pipeline._resolve_local_portfolio_context("8035.T", current_time=sunday)
    assert fallback["price_stale"]


@pytest.mark.parametrize("quote_key", ["8035", "8035.T"])
def test_hydration_batch_uses_frozen_tokyo_close(isolated_db: DatabaseManager, quote_key: str) -> None:
    pipeline = _tokyo_portfolio_pipeline(isolated_db, quote_key)
    before = datetime(2026, 5, 25, 6, 29, tzinfo=timezone.utc)
    close = before.replace(minute=30)
    with patch("src.services.portfolio_service.date", wraps=date) as clock, patch(
        "src.services.portfolio_service.datetime",
    ) as instant:
        clock.today.return_value = before.date()
        flags = []
        for execution, reference in [(before, before), (close, before), (close, close)]:
            instant.now.return_value = execution
            context = pipeline._resolve_local_portfolio_context("8035.T", current_time=reference)
            flags.append(context["price_stale"])
        assert flags == [False, False, True]


def test_local_portfolio_hydration_isolates_cross_market_same_number_symbols(
    isolated_db: DatabaseManager,
) -> None:
    """OR-COR-f7ce27f2 / 44441780: HK 08035.HK must NEVER match JP bare 8035 holding."""
    repo = PortfolioRepository(db_manager=isolated_db)
    portfolio_service = PortfolioService(repo=repo)

    jp_account = portfolio_service.create_account(
        name="Tokyo Account",
        broker="manual",
        market="jp",
        base_currency="JPY",
    )
    portfolio_service.record_trade(
        account_id=int(jp_account["id"]),
        symbol="8035",
        trade_date=date(2026, 5, 18),
        side="buy",
        quantity=50.0,
        price=25000.0,
        fee=0.0,
        tax=0.0,
        market="jp",
        currency="JPY",
    )

    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.db = isolated_db
    pipeline.portfolio_context = None

    assert pipeline._resolve_local_portfolio_context("08035.HK") is None
    assert pipeline._resolve_local_portfolio_context("HK08035") is None

    # OR-COM-3b606cef: analyzing JP 8035.T must find the same-market bare 8035 JP holding.
    with isolated_db.get_session() as session:
        session.add(
            StockDaily(
                code="8035.T",
                date=date(2026, 5, 20),
                open=25500.0,
                high=26100.0,
                low=25400.0,
                close=26000.0,
            )
        )
        session.commit()
    hydrated_jp = pipeline._resolve_local_portfolio_context("8035.T")
    assert hydrated_jp is not None
    assert hydrated_jp["account_id"] == int(jp_account["id"])
    assert hydrated_jp["market"] == "jp"
    assert hydrated_jp["quantity"] == 50.0
    assert hydrated_jp["price_source"] == "history_close"

    # Once an actual HK position exists, 08035.HK matches ONLY HK and 8035.T matches ONLY JP.
    hk_account = portfolio_service.create_account(
        name="HK Account",
        broker="manual",
        market="hk",
        base_currency="HKD",
    )
    portfolio_service.record_trade(
        account_id=int(hk_account["id"]),
        symbol="HK08035",
        trade_date=date(2026, 5, 18),
        side="buy",
        quantity=200.0,
        price=12.5,
        fee=0.0,
        tax=0.0,
        market="hk",
        currency="HKD",
    )
    hydrated_hk = pipeline._resolve_local_portfolio_context("08035.HK")
    assert hydrated_hk is not None
    assert hydrated_hk["account_id"] == int(hk_account["id"])
    assert hydrated_hk["market"] == "hk"
    assert hydrated_hk["quantity"] == 200.0

    hydrated_jp_after = pipeline._resolve_local_portfolio_context("8035.T")
    assert hydrated_jp_after is not None
    assert hydrated_jp_after["account_id"] == int(jp_account["id"])
    assert hydrated_jp_after["market"] == "jp"
    assert hydrated_jp_after["quantity"] == 50.0


def test_local_portfolio_hydration_and_trade_filter_support_legacy_ss_prefix(
    isolated_db: DatabaseManager,
) -> None:
    """OR-COM-905cf0a7: legacy SS600519 trades must be found when analyzing bare 600519 or SH600519."""
    repo = PortfolioRepository(db_manager=isolated_db)
    portfolio_service = PortfolioService(repo=repo)

    account = portfolio_service.create_account(
        name="Legacy SS CN",
        broker="manual",
        market="cn",
        base_currency="CNY",
    )
    portfolio_service.record_trade(
        account_id=int(account["id"]),
        symbol="SS600519",
        trade_date=date(2026, 5, 18),
        side="buy",
        quantity=80.0,
        price=1550.0,
        fee=0.0,
        tax=0.0,
        market="cn",
        currency="CNY",
    )

    assert portfolio_service.list_trade_events(symbol="600519")["total"] == 1
    assert portfolio_service.list_trade_events(symbol="SH600519")["total"] == 1
    assert portfolio_service.list_trade_events(symbol="SS600519")["total"] == 1

    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.db = isolated_db
    pipeline.portfolio_context = None

    for query_code in ("600519", "SH600519", "SS600519"):
        hydrated = pipeline._resolve_local_portfolio_context(query_code)
        assert hydrated is not None, f"expected hydrated position for {query_code}"
        assert hydrated["account_id"] == int(account["id"])
        assert hydrated["quantity"] == 80.0


def test_agent_mode_isolates_peer_stock_news_and_reuses_same_stock_news_in_real_sqlite(
    isolated_db: DatabaseManager,
    monkeypatch,
) -> None:
    """OR-COR-52f525fe / a0047b83: peer MSFT tool news must never be attached to AAPL or skip AAPL fallback search."""
    msft_resp = SearchResponse(
        query="Microsoft latest news",
        results=[
            SearchResult(
                title="Microsoft Azure AI expansion",
                snippet="Cloud revenue accelerates",
                url="https://example.invalid/msft-peer-1",
                source="Reuters",
                published_date="2026-05-20",
            )
        ],
        provider="bocha",
        success=True,
    )
    aapl_fallback_resp = SearchResponse(
        query="Apple latest news",
        results=[
            SearchResult(
                title="Apple iPhone supply chain update",
                snippet="New hardware cycle",
                url="https://example.invalid/aapl-fallback-1",
                source="Bloomberg",
                published_date="2026-05-20",
            )
        ],
        provider="bocha",
        success=True,
    )
    aapl_tool_resp = SearchResponse(
        query="Apple tool news",
        results=[
            SearchResult(
                title="Apple services record quarter",
                snippet="Services margin expands",
                url="https://example.invalid/aapl-tool-1",
                source="CNBC",
                published_date="2026-05-20",
            )
        ],
        provider="bocha",
        success=True,
    )

    tool_search_service = MagicMock()
    tool_search_service.is_available = True
    tool_search_service.search_stock_news.side_effect = lambda code, name, max_results=5: (
        msft_resp if code.upper() == "MSFT" else aapl_tool_resp
    )

    monkeypatch.setattr(search_tools, "_get_db", lambda: isolated_db)
    monkeypatch.setattr(search_tools, "_get_search_service", lambda: tool_search_service)

    mock_cfg = MagicMock()
    mock_cfg.max_workers = 1
    mock_cfg.agent_mode = True
    mock_cfg.agent_max_steps = 6
    mock_cfg.agent_skills = []
    mock_cfg.save_context_snapshot = False
    mock_cfg.report_language = "en"
    mock_cfg.agent_litellm_model = "test-model"

    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.config = mock_cfg
    pipeline.db = isolated_db
    pipeline.search_service = MagicMock()
    pipeline.search_service.is_available = True
    pipeline.search_service.search_stock_news.return_value = aapl_fallback_resp
    pipeline.social_sentiment_service = None
    pipeline.intelligence_service = None
    pipeline.analysis_skills = None
    pipeline.save_context_snapshot = False
    pipeline.query_id = "q-aapl-peer-check"
    pipeline.trace_id = "t-aapl-peer-check"
    pipeline.query_source = "cli"
    pipeline.source_message = None
    pipeline.portfolio_context = None
    pipeline.progress_callback = None
    pipeline._ensure_agent_history = MagicMock()
    pipeline._load_agent_analysis_context = MagicMock(return_value={})
    pipeline._load_persisted_intelligence_context = MagicMock(return_value=None)
    pipeline._append_daily_data_source = MagicMock()
    pipeline._extract_decision_signal_after_history_save = MagicMock()

    # Scenario A: During AAPL analysis, Agent only searches peer stock MSFT.
    def fake_peer_only_run(_message, context=None):
        del context
        tool_out = search_tools._handle_search_stock_news("MSFT", "Microsoft")
        assert tool_out["success"] is True
        return AgentResult(
            success=True,
            content="{}",
            dashboard={
                "stock_name": "Apple Inc.",
                "sentiment_score": 72,
                "trend_prediction": "Bullish",
                "operation_advice": "Buy",
                "decision_type": "buy",
            },
            provider="test",
        )

    mock_executor = MagicMock()
    mock_executor.run.side_effect = fake_peer_only_run
    with patch("src.agent.factory.build_agent_executor", return_value=mock_executor):
        result_peer = pipeline._analyze_with_agent(
            code="AAPL",
            report_type=ReportType.SIMPLE,
            query_id="q-aapl-peer-check",
            stock_name="Apple",
            realtime_quote=None,
            chip_data=None,
        )

    assert result_peer is not None
    # Fallback search MUST still run for AAPL because MSFT news does not match AAPL.
    pipeline.search_service.search_stock_news.assert_called_once()
    with isolated_db.get_session() as session:
        msft_row = (
            session.query(NewsIntel)
            .filter(NewsIntel.url == "https://example.invalid/msft-peer-1")
            .one()
        )
        aapl_query_rows = (
            session.query(NewsIntel)
            .filter(NewsIntel.query_id == "q-aapl-peer-check")
            .all()
        )
    assert msft_row.code == "MSFT"
    assert msft_row.name == "Microsoft"
    assert msft_row.query_id != "q-aapl-peer-check"
    assert [row.url for row in aapl_query_rows] == ["https://example.invalid/aapl-fallback-1"]
    assert aapl_query_rows[0].code == "AAPL"
    assert aapl_query_rows[0].name == "Apple"

    # Scenario B: During AAPL analysis, Agent searches AAPL itself -> reused without duplicate search.
    pipeline.search_service.search_stock_news.reset_mock()

    def fake_same_stock_run(_message, context=None):
        del context
        tool_out = search_tools._handle_search_stock_news("AAPL", "Apple")
        assert tool_out["success"] is True
        return AgentResult(
            success=True,
            content="{}",
            dashboard={
                "stock_name": "Apple Inc.",
                "sentiment_score": 80,
                "trend_prediction": "Bullish",
                "operation_advice": "Buy",
                "decision_type": "buy",
            },
            provider="test",
        )

    mock_executor.run.side_effect = fake_same_stock_run
    with patch("src.agent.factory.build_agent_executor", return_value=mock_executor):
        result_reuse = pipeline._analyze_with_agent(
            code="AAPL",
            report_type=ReportType.SIMPLE,
            query_id="q-aapl-reuse-check",
            stock_name="股票AAPL",
            realtime_quote=None,
            chip_data=None,
        )

    assert result_reuse is not None
    assert result_reuse.news_result_count == 1
    pipeline.search_service.search_stock_news.assert_not_called()
    with isolated_db.get_session() as session:
        reused_rows = (
            session.query(NewsIntel)
            .filter(NewsIntel.query_id == "q-aapl-reuse-check")
            .all()
        )
    assert [row.url for row in reused_rows] == ["https://example.invalid/aapl-tool-1"]
    assert reused_rows[0].code == "AAPL"
    assert reused_rows[0].name == "Apple Inc."


@pytest.mark.parametrize("tool_mode", ["comprehensive_intel", "stock_news"])
def test_timed_out_search_tool_under_sqlite_lock_does_not_record_news_response(
    tmp_path,
    monkeypatch,
    tool_mode: str,
) -> None:
    """OR-COR-7329c3da: tool timeout during SQLite write lock must never commit captured news responses."""
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / f'tool_timeout_{tool_mode}.db'}")
    monkeypatch.setattr(search_tools, "_get_db", lambda: db)

    dim_response = SearchResponse(
        query="贵州茅台 最新消息",
        results=[
            SearchResult(
                title="茅台季度公告",
                snippet="业绩符合预期",
                url=f"https://example.invalid/{tool_mode}-1",
                source="财联社",
                published_date="2026-05-20",
            )
        ],
        provider="bocha",
        success=True,
    )
    fake_search = MagicMock()
    fake_search.is_available = True
    fake_search.search_stock_news.return_value = dim_response
    fake_search.search_comprehensive_intel.return_value = {"latest_news": dim_response}
    fake_search.format_intel_report.return_value = "intel report"
    monkeypatch.setattr(search_tools, "_get_search_service", lambda: fake_search)

    waiting_for_lock = threading.Event()
    tool_cancelled = threading.Event()

    @event.listens_for(db._engine, "before_cursor_execute")
    def observe_write(_conn, _cursor, statement, *_args):
        if statement in ("BEGIN IMMEDIATE", "BEGIN EXCLUSIVE"):
            waiting_for_lock.set()

    news_token = activate_news_evidence_scope()
    news_evidence = get_current_news_evidence()
    assert news_evidence is not None

    def run_tool():
        cancel_token = TOOL_CANCEL_EVENT.set(tool_cancelled)
        try:
            if tool_mode == "comprehensive_intel":
                return search_tools._handle_search_comprehensive_intel("600519", "贵州茅台")
            return search_tools._handle_search_stock_news("600519", "贵州茅台")
        finally:
            TOOL_CANCEL_EVENT.reset(cancel_token)

    try:
        from contextvars import copy_context

        worker_ctx = copy_context()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with db._engine.connect() as blocker:
                blocker.exec_driver_sql("BEGIN IMMEDIATE")
                waiting_for_lock.clear()
                future = pool.submit(worker_ctx.run, run_tool)
                assert waiting_for_lock.wait(timeout=3)
                tool_cancelled.set()
                blocker.rollback()
            tool_result = future.result(timeout=5)
    finally:
        reset_news_evidence_scope(news_token)

    assert "error" in tool_result
    assert news_evidence.captured_responses == []
    assert news_evidence.total == 0
    assert db.get_recent_news("600519") == []


def test_date_and_age_scoped_backtest_does_not_write_or_overwrite_out_of_range_outcomes(
    isolated_db: DatabaseManager,
) -> None:
    """OR-COR-d65f66d8 / 51ea189b: date-filtered or force backtests must never touch out-of-range sidecar outcomes."""
    feb_created = datetime(2024, 2, 1, 15, 30, 0)
    feb_snapshot = json.dumps(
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
    recent_date = date.today() - timedelta(days=1)
    recent_created_local = datetime.now() - timedelta(days=1)
    recent_created_utc = utc_naive_now() - timedelta(days=1)
    recent_snapshot = json.dumps(
        {
            "enhanced_context": {"date": recent_date.isoformat()},
            "market_phase_summary": {
                "phase": "postmarket",
                "market": "cn",
                "session_date": recent_date.isoformat(),
                "effective_daily_bar_date": recent_date.isoformat(),
            },
        }
    )

    with isolated_db.get_session() as session:
        feb_history = AnalysisHistory(
            query_id="q-feb-scope",
            code="600519",
            name="贵州茅台",
            report_type="simple",
            sentiment_score=80,
            operation_advice="买入",
            trend_prediction="看多",
            analysis_summary="feb",
            created_at=feb_created,
            context_snapshot=feb_snapshot,
        )
        recent_history = AnalysisHistory(
            query_id="q-recent-scope",
            code="600519",
            name="贵州茅台",
            report_type="simple",
            sentiment_score=80,
            operation_advice="买入",
            trend_prediction="看多",
            analysis_summary="recent",
            created_at=recent_created_local,
            context_snapshot=recent_snapshot,
        )
        session.add_all([feb_history, recent_history])
        session.flush()

        feb_sample = SkillOpinionSampleRecord(
            analysis_history_id=feb_history.id,
            stock_code="600519",
            skill_id="bull_trend",
            signal="buy",
            confidence=0.8,
            sample_schema_version="skill-opinion-sample-v1",
            created_at=feb_created,
        )
        recent_sample = SkillOpinionSampleRecord(
            analysis_history_id=recent_history.id,
            stock_code="600519",
            skill_id="bull_trend",
            signal="buy",
            confidence=0.8,
            sample_schema_version="skill-opinion-sample-v1",
            created_at=recent_created_utc,
        )
        feb_signal = DecisionSignalRecord(
            trace_id="trace-feb-scope",
            stock_code="600519",
            stock_name="贵州茅台",
            market="cn",
            market_phase="postmarket",
            trigger_source="schedule",
            action="buy",
            action_label="买入",
            horizon="3d",
            reason="feb",
            source_type="analysis",
            source_report_id=feb_history.id,
            plan_quality="complete",
            status="active",
            created_at=feb_created,
            metadata_json=json.dumps({"market_phase_summary": {"session_date": "2024-02-01"}}),
        )
        recent_signal = DecisionSignalRecord(
            trace_id="trace-recent-scope",
            stock_code="600519",
            stock_name="贵州茅台",
            market="cn",
            market_phase="postmarket",
            trigger_source="schedule",
            action="buy",
            action_label="买入",
            horizon="3d",
            reason="recent",
            source_type="analysis",
            source_report_id=recent_history.id,
            plan_quality="complete",
            status="active",
            created_at=recent_created_utc,
            metadata_json=json.dumps(
                {"market_phase_summary": {"session_date": recent_date.isoformat()}}
            ),
        )
        session.add_all([feb_sample, recent_sample, feb_signal, recent_signal])
        session.flush()

        # Pre-seed an existing February signal outcome with sentinel values that force=True would overwrite.
        session.add(
            DecisionSignalOutcomeRecord(
                signal_id=feb_signal.id,
                horizon="3d",
                engine_version=DECISION_SIGNAL_OUTCOME_ENGINE_VERSION,
                action="buy",
                market="cn",
                eval_status="completed",
                outcome="miss",
                direction_expected="up",
                direction_correct=False,
                anchor_date=date(2024, 2, 1),
                eval_window_days=3,
                start_price=100.0,
                end_close=95.0,
                stock_return_pct=-5.0,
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
        feb_signal_id = int(feb_signal.id)
        recent_sample_id = int(recent_sample.id)
        recent_signal_id = int(recent_signal.id)

    service = BacktestService(isolated_db)

    # 1. Force backtest scoped strictly to January -> February outcomes must be untouched.
    jan_stats = service.run_backtest(
        code="600519",
        force=True,
        eval_window_days=3,
        min_age_days=0,
        analysis_date_from=date(2024, 1, 1),
        analysis_date_to=date(2024, 1, 31),
        limit=100,
    )
    assert jan_stats["processed"] == 0

    with isolated_db.get_session() as session:
        assert session.query(SkillOpinionOutcomeRecord).count() == 0
        feb_outcome = (
            session.query(DecisionSignalOutcomeRecord)
            .filter(DecisionSignalOutcomeRecord.signal_id == feb_signal_id)
            .one()
        )
        assert feb_outcome.outcome == "miss"
        assert feb_outcome.stock_return_pct == -5.0
        assert (
            session.query(DecisionSignalOutcomeRecord)
            .filter(DecisionSignalOutcomeRecord.signal_id == recent_signal_id)
            .count()
            == 0
        )

    # 2. min_age_days=30 must exclude the 1-day-old recent sample and signal.
    service.run_backtest(
        code="600519",
        force=False,
        eval_window_days=3,
        min_age_days=30,
        limit=100,
    )
    with isolated_db.get_session() as session:
        assert (
            session.query(SkillOpinionOutcomeRecord)
            .filter(SkillOpinionOutcomeRecord.skill_opinion_sample_id == recent_sample_id)
            .count()
            == 0
        )
        assert (
            session.query(DecisionSignalOutcomeRecord)
            .filter(DecisionSignalOutcomeRecord.signal_id == recent_signal_id)
            .count()
            == 0
        )
        assert session.query(SkillOpinionOutcomeRecord).count() > 0


def test_single_hk_backtest_isolates_signal_market_evaluates_legacy_skill_samples_and_daily_aliases(
    isolated_db: DatabaseManager,
) -> None:
    """Covers OR-COR-d3f949b8, OR-COM-5e03a339, and OR-COM-b5e82b85 in one real SQLite scenario."""
    created_at = datetime(2024, 2, 1, 16, 15, 0)
    hk_snapshot = json.dumps(
        {
            "enhanced_context": {"date": "2024-02-01"},
            "market_phase_summary": {
                "phase": "postmarket",
                "market": "hk",
                "session_date": "2024-02-01",
                "effective_daily_bar_date": "2024-02-01",
            },
        }
    )
    cn_snapshot = json.dumps(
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
        hk_history = AnalysisHistory(
            query_id="q-hk-700",
            code="HK00700",
            name="腾讯控股",
            report_type="simple",
            sentiment_score=85,
            operation_advice="买入",
            trend_prediction="看多",
            analysis_summary="hk buy",
            created_at=created_at,
            context_snapshot=hk_snapshot,
        )
        cn_history = AnalysisHistory(
            query_id="q-cn-00700",
            code="00700",
            name="Other Market 00700",
            report_type="simple",
            sentiment_score=75,
            operation_advice="买入",
            trend_prediction="看多",
            analysis_summary="cn buy",
            created_at=created_at,
            context_snapshot=cn_snapshot,
        )
        session.add_all([hk_history, cn_history])
        session.flush()

        # Blocker 8 (OR-COM-5e03a339): legacy HK00700 skill sample + other-market 00700 skill sample
        hk_sample = SkillOpinionSampleRecord(
            analysis_history_id=hk_history.id,
            stock_code="HK00700",
            skill_id="bull_trend",
            signal="buy",
            confidence=0.9,
            sample_schema_version="skill-opinion-sample-v1",
            created_at=created_at,
        )
        cn_sample = SkillOpinionSampleRecord(
            analysis_history_id=cn_history.id,
            stock_code="00700",
            skill_id="bull_trend",
            signal="buy",
            confidence=0.9,
            sample_schema_version="skill-opinion-sample-v1",
            created_at=created_at,
        )

        # Blocker 7 (OR-COR-d3f949b8) & Blocker 9 (OR-COM-b5e82b85):
        # HK00700 signal (bars stored ONLY under legacy 00700.HK) + other-market 00700 signal
        hk_signal = DecisionSignalRecord(
            trace_id="trace-hk-700",
            stock_code="HK00700",
            stock_name="腾讯控股",
            market="hk",
            market_phase="postmarket",
            trigger_source="schedule",
            action="buy",
            action_label="买入",
            horizon="3d",
            reason="hk buy",
            source_type="analysis",
            source_report_id=hk_history.id,
            plan_quality="complete",
            status="active",
            created_at=created_at,
            metadata_json=json.dumps({"market_phase_summary": {"session_date": "2024-02-01"}}),
        )
        cn_signal = DecisionSignalRecord(
            trace_id="trace-cn-00700",
            stock_code="00700",
            stock_name="Other Market 00700",
            market="cn",
            market_phase="postmarket",
            trigger_source="schedule",
            action="buy",
            action_label="买入",
            horizon="3d",
            reason="cn buy",
            source_type="analysis",
            source_report_id=cn_history.id,
            plan_quality="complete",
            status="active",
            created_at=created_at,
            metadata_json=json.dumps({"market_phase_summary": {"session_date": "2024-02-01"}}),
        )
        session.add_all([hk_sample, cn_sample, hk_signal, cn_signal])
        session.flush()

        # Pre-seed existing outcome on the non-HK 00700 signal to confirm force=True doesn't touch it.
        session.add(
            DecisionSignalOutcomeRecord(
                signal_id=cn_signal.id,
                horizon="3d",
                engine_version=DECISION_SIGNAL_OUTCOME_ENGINE_VERSION,
                action="buy",
                market="cn",
                eval_status="completed",
                outcome="miss",
                direction_expected="up",
                direction_correct=False,
                anchor_date=date(2024, 2, 1),
                eval_window_days=3,
                start_price=50.0,
                end_close=45.0,
                stock_return_pct=-10.0,
            )
        )

        # Store HK daily bars ONLY under legacy 00700.HK (NOT HK00700), plus 00700 bars for other market.
        session.add_all(
            [
                StockDaily(code="00700.HK", date=date(2024, 2, 1), open=300.0, high=302.0, low=298.0, close=300.0),
                StockDaily(code="00700.HK", date=date(2024, 2, 2), open=302.0, high=310.0, low=301.0, close=309.0),
                StockDaily(code="00700.HK", date=date(2024, 2, 5), open=310.0, high=320.0, low=308.0, close=318.0),
                StockDaily(code="00700.HK", date=date(2024, 2, 6), open=318.0, high=332.0, low=316.0, close=330.0),
                StockDaily(code="00700", date=date(2024, 2, 1), open=50.0, high=51.0, low=49.0, close=50.0),
                StockDaily(code="00700", date=date(2024, 2, 2), open=51.0, high=53.0, low=50.0, close=52.0),
                StockDaily(code="00700", date=date(2024, 2, 5), open=52.0, high=55.0, low=51.0, close=54.0),
                StockDaily(code="00700", date=date(2024, 2, 6), open=54.0, high=57.0, low=53.0, close=56.0),
            ]
        )
        session.commit()
        hk_sample_id = int(hk_sample.id)
        cn_sample_id = int(cn_sample.id)
        hk_signal_id = int(hk_signal.id)
        cn_signal_id = int(cn_signal.id)

    stats = BacktestService(isolated_db).run_backtest(
        code="HK00700",
        force=True,
        eval_window_days=3,
        min_age_days=0,
        limit=100,
    )
    assert stats["completed"] == 1

    with isolated_db.get_session() as session:
        # Blocker 8: HK00700 legacy skill sample evaluated, CN 00700 sample untouched
        hk_skill_outcomes = {
            row.horizon: row
            for row in session.query(SkillOpinionOutcomeRecord)
            .filter(SkillOpinionOutcomeRecord.skill_opinion_sample_id == hk_sample_id)
            .all()
        }
        cn_skill_outcomes = (
            session.query(SkillOpinionOutcomeRecord)
            .filter(SkillOpinionOutcomeRecord.skill_opinion_sample_id == cn_sample_id)
            .all()
        )
        assert hk_skill_outcomes["1d"].eval_status == "evaluated"
        assert hk_skill_outcomes["1d"].outcome == "hit"
        assert hk_skill_outcomes["3d"].eval_status == "evaluated"
        assert hk_skill_outcomes["3d"].outcome == "hit"
        assert cn_skill_outcomes == []

        # Blocker 9: HK00700 signal evaluated via 00700.HK daily bars (NOT missing_anchor_price)
        hk_signal_outcome = (
            session.query(DecisionSignalOutcomeRecord)
            .filter(DecisionSignalOutcomeRecord.signal_id == hk_signal_id)
            .one()
        )
        assert hk_signal_outcome.eval_status == "completed"
        assert hk_signal_outcome.outcome == "hit"
        assert hk_signal_outcome.unable_reason is None
        assert hk_signal_outcome.start_price == pytest.approx(300.0)
        assert hk_signal_outcome.end_close == pytest.approx(330.0)

        # Blocker 7: Other-market 00700 signal outcome must NOT be overwritten
        cn_signal_outcome = (
            session.query(DecisionSignalOutcomeRecord)
            .filter(DecisionSignalOutcomeRecord.signal_id == cn_signal_id)
            .one()
        )
        assert cn_signal_outcome.outcome == "miss"
        assert cn_signal_outcome.stock_return_pct == -10.0


def test_agent_mode_does_not_attach_index_news_to_same_number_stock_report(
    isolated_db: DatabaseManager,
    monkeypatch,
) -> None:
    """OR-COR-52f525fe: searching index sh000001 during Ping An Bank (000001) analysis must never attach index news."""
    index_resp = SearchResponse(
        query="上证指数 最新消息",
        results=[
            SearchResult(
                title="上证指数午后拉升站上3200点",
                snippet="权重股带动大盘走强",
                url="https://example.invalid/sh000001-index-1",
                source="证券时报",
                published_date="2026-05-20",
            )
        ],
        provider="bocha",
        success=True,
    )
    pingan_fallback_resp = SearchResponse(
        query="平安银行 最新消息",
        results=[
            SearchResult(
                title="平安银行零售转型稳步推进",
                snippet="净息差趋稳",
                url="https://example.invalid/sz000001-pingan-1",
                source="财联社",
                published_date="2026-05-20",
            )
        ],
        provider="bocha",
        success=True,
    )

    tool_search_service = MagicMock()
    tool_search_service.is_available = True
    tool_search_service.search_stock_news.return_value = index_resp
    monkeypatch.setattr(search_tools, "_get_db", lambda: isolated_db)
    monkeypatch.setattr(search_tools, "_get_search_service", lambda: tool_search_service)

    mock_cfg = MagicMock()
    mock_cfg.max_workers = 1
    mock_cfg.agent_mode = True
    mock_cfg.agent_max_steps = 6
    mock_cfg.agent_skills = []
    mock_cfg.save_context_snapshot = False
    mock_cfg.report_language = "zh"
    mock_cfg.agent_litellm_model = "test-model"

    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.config = mock_cfg
    pipeline.db = isolated_db
    pipeline.search_service = MagicMock()
    pipeline.search_service.is_available = True
    pipeline.search_service.search_stock_news.return_value = pingan_fallback_resp
    pipeline.social_sentiment_service = None
    pipeline.intelligence_service = None
    pipeline.analysis_skills = None
    pipeline.save_context_snapshot = False
    pipeline.query_id = "q-pingan-000001"
    pipeline.trace_id = "t-pingan-000001"
    pipeline.query_source = "cli"
    pipeline.source_message = None
    pipeline.portfolio_context = None
    pipeline.progress_callback = None
    pipeline._ensure_agent_history = MagicMock()
    pipeline._load_agent_analysis_context = MagicMock(return_value={})
    pipeline._load_persisted_intelligence_context = MagicMock(return_value=None)
    pipeline._append_daily_data_source = MagicMock()
    pipeline._extract_decision_signal_after_history_save = MagicMock()

    def fake_index_only_run(_message, context=None):
        del context
        tool_out = search_tools._handle_search_stock_news("sh000001", "上证指数")
        assert tool_out["success"] is True
        return AgentResult(
            success=True,
            content="{}",
            dashboard={
                "stock_name": "平安银行",
                "sentiment_score": 68,
                "trend_prediction": "震荡",
                "operation_advice": "持有",
                "decision_type": "hold",
            },
            provider="test",
        )

    mock_executor = MagicMock()
    mock_executor.run.side_effect = fake_index_only_run
    with patch("src.agent.factory.build_agent_executor", return_value=mock_executor):
        result = pipeline._analyze_with_agent(
            code="000001",
            report_type=ReportType.SIMPLE,
            query_id="q-pingan-000001",
            stock_name="平安银行",
            realtime_quote=None,
            chip_data=None,
        )

    assert result is not None
    # Fallback search MUST still run for stock 000001 because sh000001 is an index, not stock 000001.
    pipeline.search_service.search_stock_news.assert_called_once()
    with isolated_db.get_session() as session:
        index_row = (
            session.query(NewsIntel)
            .filter(NewsIntel.url == "https://example.invalid/sh000001-index-1")
            .one()
        )
        pingan_query_rows = (
            session.query(NewsIntel)
            .filter(NewsIntel.query_id == "q-pingan-000001")
            .all()
        )
    assert index_row.code == "sh000001"
    assert index_row.name == "上证指数"
    assert index_row.query_id != "q-pingan-000001"
    assert [row.url for row in pingan_query_rows] == ["https://example.invalid/sz000001-pingan-1"]
    assert pingan_query_rows[0].code == "000001"
    assert pingan_query_rows[0].name == "平安银行"


def test_runner_timeout_during_tool_serialization_discards_staged_news_evidence(
    isolated_db: DatabaseManager,
    monkeypatch,
) -> None:
    """OR-COR-7329c3da: if runner times out a search tool AFTER handler records evidence (e.g. during serialization),
    parent news_evidence must contain 0 count and 0 captured responses.
    """
    from src.agent.llm_adapter import ToolCall
    from src.agent.runner import _execute_tools
    from src.agent.tools import execution as tool_execution
    from src.agent.tools.registry import ToolRegistry

    dim_response = SearchResponse(
        query="贵州茅台 最新消息",
        results=[
            SearchResult(
                title="茅台序列化超时测试新闻",
                snippet="测试内容",
                url="https://example.invalid/serialize-timeout-1",
                source="财联社",
                published_date="2026-05-20",
            )
        ],
        provider="bocha",
        success=True,
    )
    fake_search = MagicMock()
    fake_search.is_available = True
    fake_search.search_comprehensive_intel.return_value = {"latest_news": dim_response}
    fake_search.format_intel_report.return_value = "intel report"
    monkeypatch.setattr(search_tools, "_get_db", lambda: isolated_db)
    monkeypatch.setattr(search_tools, "_get_search_service", lambda: fake_search)

    registry = ToolRegistry()
    registry.register(search_tools.search_comprehensive_intel_tool)

    # Scenario A: tool handler completes and commits into its staged accumulator,
    # then serialize_tool_result blocks past the runner's per-tool timeout.
    entered_serialize = threading.Event()
    release_serialize = threading.Event()
    original_serialize = tool_execution.serialize_tool_result

    def slow_serialize(res):
        entered_serialize.set()
        release_serialize.wait(timeout=5)
        return original_serialize(res)

    monkeypatch.setattr(tool_execution, "serialize_tool_result", slow_serialize)

    token = activate_news_evidence_scope()
    parent_evidence = get_current_news_evidence()
    assert parent_evidence is not None
    tool_calls_log = []
    try:
        batch_results = _execute_tools(
            tool_calls=[
                ToolCall(
                    id="call-timeout-ser-1",
                    name="search_comprehensive_intel",
                    arguments={"stock_code": "600519", "stock_name": "贵州茅台"},
                )
            ],
            tool_registry=registry,
            step=1,
            progress_callback=None,
            tool_calls_log=tool_calls_log,
            tool_call_timeout_seconds=0.05,
        )
        assert entered_serialize.is_set()
        release_serialize.set()
    finally:
        release_serialize.set()
        reset_news_evidence_scope(token)

    assert len(batch_results) == 1
    assert tool_calls_log[0].get("timeout") is True
    assert parent_evidence.total == 0
    assert parent_evidence.captured_responses == []

    # Scenario B: normal non-timed-out completion merges staged evidence into parent accumulator.
    monkeypatch.setattr(tool_execution, "serialize_tool_result", original_serialize)
    token_ok = activate_news_evidence_scope()
    parent_evidence_ok = get_current_news_evidence()
    assert parent_evidence_ok is not None
    tool_calls_log_ok = []
    try:
        _execute_tools(
            tool_calls=[
                ToolCall(
                    id="call-ok-ser-2",
                    name="search_comprehensive_intel",
                    arguments={"stock_code": "600519", "stock_name": "贵州茅台"},
                )
            ],
            tool_registry=registry,
            step=1,
            progress_callback=None,
            tool_calls_log=tool_calls_log_ok,
            tool_call_timeout_seconds=5.0,
        )
    finally:
        reset_news_evidence_scope(token_ok)

    assert tool_calls_log_ok[0].get("timeout") is not True
    assert parent_evidence_ok.total == 1
    assert len(parent_evidence_ok.captured_responses) == 1
    assert parent_evidence_ok.captured_responses[0].stock_code == "600519"


def test_date_scoped_force_backtest_aligns_linked_signal_to_history_snapshot_date(
    isolated_db: DatabaseManager,
) -> None:
    """OR-COR-d65f66d8: when premarket Monday analysis uses Friday enhanced_context.date,
    date-scoped force backtest must align linked DecisionSignalRecord filtering to the report's analysis date.
    """
    monday_premarket = datetime(2024, 2, 5, 8, 30, 0)
    friday_snapshot = json.dumps(
        {
            "enhanced_context": {"date": "2024-02-02"},
            "market_phase_summary": {
                "phase": "premarket",
                "market": "cn",
                "session_date": "2024-02-05",
                "effective_daily_bar_date": "2024-02-02",
            },
        }
    )

    with isolated_db.get_session() as session:
        history = AnalysisHistory(
            query_id="q-premarket-align",
            code="600519",
            name="贵州茅台",
            report_type="simple",
            sentiment_score=80,
            operation_advice="买入",
            trend_prediction="看多",
            analysis_summary="premarket monday",
            created_at=monday_premarket,
            context_snapshot=friday_snapshot,
        )
        session.add(history)
        session.flush()

        linked_signal = DecisionSignalRecord(
            trace_id="trace-premarket-align",
            stock_code="600519",
            stock_name="贵州茅台",
            market="cn",
            market_phase="premarket",
            trigger_source="schedule",
            action="buy",
            action_label="买入",
            horizon="1d",
            reason="premarket monday",
            source_type="analysis",
            source_report_id=history.id,
            plan_quality="complete",
            status="active",
            created_at=monday_premarket,
            metadata_json=json.dumps({"market_phase_summary": {"session_date": "2024-02-05"}}),
        )
        session.add(linked_signal)
        session.flush()

        # Pre-seed sentinel outcome on linked signal that force=True would overwrite if out-of-range.
        session.add(
            DecisionSignalOutcomeRecord(
                signal_id=linked_signal.id,
                horizon="1d",
                engine_version=DECISION_SIGNAL_OUTCOME_ENGINE_VERSION,
                action="buy",
                market="cn",
                eval_status="completed",
                outcome="miss",
                direction_expected="up",
                direction_correct=False,
                anchor_date=date(2024, 2, 5),
                eval_window_days=1,
                start_price=100.0,
                end_close=96.0,
                stock_return_pct=-4.0,
            )
        )
        session.add_all(
            [
                StockDaily(code="600519", date=date(2024, 2, 2), open=99.0, high=101.0, low=98.0, close=100.0),
                StockDaily(code="600519", date=date(2024, 2, 5), open=100.0, high=102.0, low=99.0, close=100.0),
                StockDaily(code="600519", date=date(2024, 2, 6), open=101.0, high=106.0, low=100.0, close=105.0),
            ]
        )
        session.commit()
        linked_signal_id = int(linked_signal.id)

    service = BacktestService(isolated_db)

    # 1. Force backtest strictly for Monday 2024-02-05 -> Friday-dated report is excluded,
    #    and its linked signal MUST NOT be overwritten.
    monday_stats = service.run_backtest(
        code="600519",
        force=True,
        eval_window_days=1,
        min_age_days=0,
        analysis_date_from=date(2024, 2, 5),
        analysis_date_to=date(2024, 2, 5),
        limit=100,
    )
    assert monday_stats["processed"] == 0
    with isolated_db.get_session() as session:
        outcome_after_monday = (
            session.query(DecisionSignalOutcomeRecord)
            .filter(DecisionSignalOutcomeRecord.signal_id == linked_signal_id)
            .one()
        )
        assert outcome_after_monday.outcome == "miss"
        assert outcome_after_monday.stock_return_pct == -4.0

    # 2. Force backtest strictly for Friday 2024-02-02 -> Friday-dated report IS included,
    #    and its linked signal IS re-evaluated.
    friday_stats = service.run_backtest(
        code="600519",
        force=True,
        eval_window_days=1,
        min_age_days=0,
        analysis_date_from=date(2024, 2, 2),
        analysis_date_to=date(2024, 2, 2),
        limit=100,
    )
    assert friday_stats["processed"] == 1
    assert friday_stats["completed"] == 1
    with isolated_db.get_session() as session:
        outcome_after_friday = (
            session.query(DecisionSignalOutcomeRecord)
            .filter(DecisionSignalOutcomeRecord.signal_id == linked_signal_id)
            .one()
        )
        assert outcome_after_friday.outcome == "hit"
        assert outcome_after_friday.stock_return_pct == pytest.approx(5.0)


def test_us_suffix_backtest_evaluates_aapl_us_decision_signal(
    isolated_db: DatabaseManager,
) -> None:
    """OR-COM-e945fd3c: backtesting AAPL.US must evaluate API-persisted market=us stock_code=AAPL.US signals."""
    created_at = datetime(2024, 2, 1, 21, 30, 0)
    us_snapshot = json.dumps(
        {
            "enhanced_context": {"date": "2024-02-01"},
            "market_phase_summary": {
                "phase": "postmarket",
                "market": "us",
                "session_date": "2024-02-01",
                "effective_daily_bar_date": "2024-02-01",
            },
        }
    )

    with isolated_db.get_session() as session:
        history = AnalysisHistory(
            query_id="q-aapl-us-bt",
            code="AAPL.US",
            name="Apple Inc.",
            report_type="simple",
            sentiment_score=84,
            operation_advice="Buy",
            trend_prediction="Bullish",
            analysis_summary="us buy",
            created_at=created_at,
            context_snapshot=us_snapshot,
        )
        session.add(history)
        session.flush()

        aapl_us_signal = DecisionSignalRecord(
            trace_id="trace-aapl-us-1",
            stock_code="AAPL.US",
            stock_name="Apple Inc.",
            market="us",
            market_phase="postmarket",
            trigger_source="api",
            action="buy",
            action_label="Buy",
            horizon="3d",
            reason="strong momentum",
            source_type="manual",
            source_report_id=None,
            plan_quality="complete",
            status="active",
            created_at=created_at,
            metadata_json=json.dumps({"market_phase_summary": {"session_date": "2024-02-01"}}),
        )
        session.add(aapl_us_signal)
        session.flush()

        session.add_all(
            [
                StockDaily(code="AAPL", date=date(2024, 2, 1), open=185.0, high=187.0, low=184.0, close=186.0),
                StockDaily(code="AAPL", date=date(2024, 2, 2), open=186.0, high=190.0, low=185.0, close=189.0),
                StockDaily(code="AAPL", date=date(2024, 2, 5), open=189.0, high=193.0, low=188.0, close=192.0),
                StockDaily(code="AAPL", date=date(2024, 2, 6), open=192.0, high=196.0, low=191.0, close=195.0),
            ]
        )
        session.commit()
        signal_id = int(aapl_us_signal.id)

    stats = BacktestService(isolated_db).run_backtest(
        code="AAPL.US",
        force=True,
        eval_window_days=3,
        min_age_days=0,
        limit=100,
    )
    assert stats["completed"] == 1

    with isolated_db.get_session() as session:
        outcome = (
            session.query(DecisionSignalOutcomeRecord)
            .filter(DecisionSignalOutcomeRecord.signal_id == signal_id)
            .one()
        )
    assert outcome.eval_status == "completed"
    assert outcome.outcome == "hit"
    assert outcome.start_price == pytest.approx(186.0)
    assert outcome.end_close == pytest.approx(195.0)
