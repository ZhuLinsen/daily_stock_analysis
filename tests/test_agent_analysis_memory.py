# -*- coding: utf-8 -*-
"""Tests for prior-analysis memory injection on Agent (single/multi) paths."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.agent.agents.base_agent import BaseAgent
from src.agent.executor import AgentExecutor
from src.agent.memory import AgentMemory, DecisionSignalReview
from src.agent.orchestrator import AgentOrchestrator
from src.agent.protocols import AgentContext
from src.agent.tools.registry import ToolRegistry
from src.enums import ReportType


SECTION = "\n\n## 🧠 历史分析参考\n\n- 2026-12-16 | score=57 | advice=watch\n"


class _DummyAgent(BaseAgent):
    agent_name = "dummy"

    def system_prompt(self, ctx: AgentContext) -> str:
        return "system"

    def build_user_message(self, ctx: AgentContext) -> str:
        return "current turn"


def test_single_agent_user_message_injects_memory_section():
    executor = AgentExecutor(ToolRegistry(), MagicMock(), max_steps=1)

    msg = executor._build_user_message(
        "Analyze",
        context={
            "stock_code": "000829",
            "report_language": "zh",
            "analysis_memory_section": SECTION,
        },
    )

    assert "历史分析参考" in msg
    assert "analysis_memory_section" not in msg


def test_single_agent_user_message_skips_empty_memory_section():
    executor = AgentExecutor(ToolRegistry(), MagicMock(), max_steps=1)

    msg = executor._build_user_message(
        "Analyze",
        context={"stock_code": "000829", "report_language": "zh", "analysis_memory_section": " \n "},
    )

    assert "历史分析参考" not in msg


def test_multi_agent_context_keeps_memory_section_in_meta_not_data():
    orchestrator = AgentOrchestrator(
        tool_registry=MagicMock(),
        llm_adapter=MagicMock(),
        mode="standard",
    )

    ctx = orchestrator._build_context(
        "Analyze 000829",
        context={
            "stock_code": "000829",
            "report_language": "zh",
            "analysis_memory_section": SECTION,
        },
    )

    assert ctx.meta["analysis_memory_section"] == SECTION
    assert "analysis_memory_section" not in ctx.data


def test_multi_agent_base_agent_injects_memory_section():
    agent = _DummyAgent(tool_registry=ToolRegistry(), llm_adapter=None)
    ctx = AgentContext(query="hello", stock_code="000829")
    ctx.meta["analysis_memory_section"] = SECTION

    messages = agent._build_messages(ctx)

    contents = [m["content"] for m in messages if m["role"] == "user"]
    assert any("历史分析参考" in content for content in contents)


def test_multi_agent_skips_duplicate_legacy_history_but_keeps_review():
    agent = _DummyAgent(tool_registry=ToolRegistry(), llm_adapter=None)
    memory = MagicMock(enabled=True)
    memory.get_decision_signal_review.return_value = DecisionSignalReview(
        stock_code="000829", sample_size=12, completed=12,
        hit_rate_pct=66.67, confidence_adjustment="upgrade",
    )
    agent.memory = memory
    ctx = AgentContext(query="q", stock_code="000829")
    ctx.meta["analysis_memory_section"] = SECTION

    context = agent._build_memory_context(ctx)

    memory.get_stock_history.assert_not_called()
    assert "[Memory: recent analysis history]" not in context
    assert "[Memory: decision-signal review]" in context


@pytest.mark.parametrize("memory_enabled", [False, True])
def test_pipeline_agent_path_passes_memory_section_into_initial_context(memory_enabled):
    with patch("src.core.pipeline.get_config") as mock_config, \
         patch("src.core.pipeline.get_db") as mock_get_db, \
         patch("src.core.pipeline.DataFetcherManager"), \
         patch("src.core.pipeline.GeminiAnalyzer"), \
         patch("src.core.pipeline.NotificationService"), \
         patch("src.core.pipeline.SearchService"), \
         patch("src.core.pipeline.fill_price_position_if_needed"), \
         patch("src.core.pipeline.stabilize_decision_with_structure"), \
         patch("src.core.pipeline.build_analysis_memory_section", return_value=SECTION) as mock_memory, \
         patch("src.core.pipeline.current_diagnostic_snapshot"):

        mock_cfg = MagicMock()
        mock_cfg.max_workers = 2
        mock_cfg.agent_mode = True
        mock_cfg.agent_memory_enabled = memory_enabled
        mock_cfg.agent_max_steps = 10
        mock_cfg.agent_skills = []
        mock_cfg.bocha_api_keys = []
        mock_cfg.tavily_api_keys = []
        mock_cfg.anspire_api_keys = []
        mock_cfg.brave_api_keys = []
        mock_cfg.serpapi_keys = []
        mock_cfg.searxng_base_urls = []
        mock_cfg.searxng_public_instances_enabled = False
        mock_cfg.news_max_age_days = 7
        mock_cfg.enable_realtime_quote = True
        mock_cfg.enable_chip_distribution = True
        mock_cfg.realtime_source_priority = []
        mock_cfg.save_context_snapshot = True
        mock_cfg.report_language = "zh"
        mock_cfg.report_integrity_enabled = False
        mock_config.return_value = mock_cfg
        mock_get_db.return_value = MagicMock()

        from src.core.pipeline import StockAnalysisPipeline

        pipeline = StockAnalysisPipeline(config=mock_cfg)
        pipeline.search_service.is_available = False
        pipeline._ensure_agent_history = MagicMock()
        pipeline._agent_result_to_analysis_result = MagicMock(
            return_value=SimpleNamespace(
                success=True,
                code="000829",
                name="天音控股",
                model_used="agent-model",
                sentiment_score=34,
                operation_advice="减仓",
                trend_prediction="看空",
                analysis_summary="测试摘要",
            )
        )
        pipeline.db.save_analysis_history = MagicMock(return_value=1)
        pipeline._persist_skill_opinion_samples_after_history_save = MagicMock()

        captured = {}
        mock_executor = MagicMock()

        def _capture_run(task, context=None):
            captured["context"] = dict(context or {})
            return SimpleNamespace(
                success=True,
                provider="agent-provider",
                dashboard={"stock_name": "天音控股"},
            )

        mock_executor.run.side_effect = _capture_run
        with patch("src.agent.factory.build_agent_executor", return_value=mock_executor):
            pipeline._analyze_with_agent(
                code="000829",
                report_type=ReportType.SIMPLE,
                query_id="q-agent-memory",
                stock_name="天音控股",
                realtime_quote=None,
                chip_data=None,
            )

        assert captured["context"]["analysis_memory_section"] == SECTION
        mock_memory.assert_called_once()
        assert mock_memory.call_args.kwargs["exclude_query_id"] == "q-agent-memory"
        assert mock_memory.call_args.kwargs["include_backtest_outcomes"] is memory_enabled
        saved_snapshot = pipeline.db.save_analysis_history.call_args.kwargs["context_snapshot"]
        assert "analysis_memory_section" not in str(saved_snapshot)
        assert "历史分析参考" not in str(saved_snapshot)


def test_api_snapshot_sanitizer_strips_memory_section():
    from src.analysis_context_pack_overview import sanitize_context_snapshot_for_api

    snapshot = {
        "analysis_memory_section": SECTION,
        "enhanced_context": {
            "analysis_memory_section": SECTION,
            "stock_name": "天音控股",
        },
    }

    sanitized = sanitize_context_snapshot_for_api(snapshot)

    assert "analysis_memory_section" not in sanitized
    assert "analysis_memory_section" not in sanitized["enhanced_context"]
    assert "历史分析参考" not in str(sanitized)


def test_chat_api_builder_drops_client_analysis_memory_section():
    from api.v1.endpoints.agent import ChatRequest, _build_agent_chat_context

    request = ChatRequest(
        message="分析000829",
        context={"stock_code": "000829", "analysis_memory_section": SECTION},
    )

    context = _build_agent_chat_context(request, SimpleNamespace(report_language="zh"), None)

    assert "analysis_memory_section" not in context


def test_chat_session_switch_and_same_stock_turn_drop_memory_section(tmp_path):
    from src.config import Config
    from src.services.agent_chat_session_service import AgentChatSessionService
    from src.storage import DatabaseManager

    DatabaseManager.reset_instance()
    Config.reset_instance()
    try:
        db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'chat_memory.db'}")
        config = Config.get_instance()
        service = AgentChatSessionService(db)
        session_id = "chat-memory-switch"
        service.commit_user_turn(service.prepare_session_turn(config, session_id, "分析000829", []))

        switched = service.prepare_session_turn(
            config, session_id, "改看600519", [],
            context={
                "stock_code": "000829",
                "canonical_id": "sz000829",
                "asset_type": "stock",
                "analysis_memory_section": SECTION,
            },
        )
        assert switched.effective_context["stock_code"] == "600519"
        assert "analysis_memory_section" not in switched.effective_context

        maintained = service.prepare_session_turn(
            config, session_id, "风险呢", [],
            context={"stock_code": "600519", "analysis_memory_section": SECTION},
        )
        assert "analysis_memory_section" not in maintained.effective_context
    finally:
        DatabaseManager.reset_instance()
        Config.reset_instance()
