# -*- coding: utf-8 -*-
"""Regression tests for #1391 Phase 2 run diagnostic summaries."""

from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import datetime
from types import SimpleNamespace

from fastapi import HTTPException

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from api.v1.endpoints.history import get_history_diagnostics
from src.services.history_service import HistoryService
from src.services.run_diagnostics import build_run_diagnostic_summary, sanitize_diagnostic_text


def _diagnostic_snapshot() -> dict:
    return {
        "trace_id": "trace-p2",
        "task_id": "task-p2",
        "query_id": "query-p2",
        "stock_code": "600519",
        "trigger_source": "api",
        "provider_runs": [
            {
                "trace_id": "trace-p2",
                "data_type": "realtime_quote",
                "provider": "FirstQuote",
                "operation": "get_realtime_quote",
                "success": False,
                "error_type": "TimeoutError",
                "error_message_sanitized": "token=<redacted>",
                "fallback_to": "SecondQuote",
            },
            {
                "trace_id": "trace-p2",
                "data_type": "realtime_quote",
                "provider": "SecondQuote",
                "operation": "get_realtime_quote",
                "success": True,
            },
            {
                "trace_id": "trace-p2",
                "data_type": "daily_data",
                "provider": "DailyFetcher",
                "operation": "get_daily_data",
                "success": True,
                "record_count": 30,
            },
        ],
        "llm_runs": [
            {
                "trace_id": "trace-p2",
                "model": "deepseek-chat",
                "call_type": "analysis",
                "success": True,
                "tokens": 1234,
            }
        ],
        "notification_runs": [
            {
                "trace_id": "trace-p2",
                "channel": "wechat",
                "status": "success",
                "success": True,
            }
        ],
        "history_runs": [
            {
                "trace_id": "trace-p2",
                "report_saved": True,
                "metadata_saved": True,
            }
        ],
    }


def _healthy_diagnostic_snapshot(*, notification_status: str = "skipped") -> dict:
    diagnostics = _diagnostic_snapshot()
    diagnostics["provider_runs"] = [
        {
            "trace_id": "trace-p2",
            "data_type": "realtime_quote",
            "provider": "QuoteFetcher",
            "operation": "get_realtime_quote",
            "success": True,
        },
        {
            "trace_id": "trace-p2",
            "data_type": "daily_data",
            "provider": "DailyFetcher",
            "operation": "get_daily_data",
            "success": True,
            "record_count": 30,
        },
    ]
    if notification_status == "skipped":
        diagnostics["notification_runs"] = [
            {
                "trace_id": "trace-p2",
                "channel": "report",
                "status": "skipped",
                "success": False,
            }
        ]
    return diagnostics


def _news_overview(*, status: str = "missing") -> dict:
    return _analysis_context_overview(
        blocks=[
            {
                "key": "news",
                "label": "新闻",
                "status": status,
                "source": None,
                "warnings": [],
                "missing_reasons": ["news_context_missing"] if status == "missing" else [],
            }
        ]
    )


def _quote_overview(*, status: str = "missing") -> dict:
    return _analysis_context_overview(
        blocks=[
            {
                "key": "quote",
                "label": "行情",
                "status": status,
                "source": "QuoteFetcher",
                "warnings": [],
                "missing_reasons": ["realtime_quote_missing"] if status == "missing" else [],
            }
        ]
    )


_ABSENT = object()


def _history_record(*, context_snapshot: dict | None) -> SimpleNamespace:
    return SimpleNamespace(
        id=1,
        query_id="query-p2",
        code="600519",
        name="贵州茅台",
        report_type="detailed",
        created_at=datetime(2026, 5, 24, 12, 0, 0),
        raw_result=json.dumps(
            {
                "success": True,
                "model_used": "deepseek-chat",
                "analysis_summary": "测试摘要",
                "news_summary": "新闻摘要",
            },
            ensure_ascii=False,
        ),
        context_snapshot=(
            json.dumps(context_snapshot, ensure_ascii=False)
            if context_snapshot is not None
            else None
        ),
        sentiment_score=60,
        operation_advice="持有",
        trend_prediction="看多",
        analysis_summary="测试摘要",
        news_content="新闻摘要",
        ideal_buy=None,
        secondary_buy=None,
        stop_loss=None,
        take_profit=None,
    )


def _analysis_context_overview(*, blocks: list[dict]) -> dict:
    counts = {
        "available": 0,
        "missing": 0,
        "not_supported": 0,
        "fallback": 0,
        "stale": 0,
        "estimated": 0,
        "partial": 0,
        "fetch_failed": 0,
    }
    for block in blocks:
        status = block["status"]
        counts[status] += 1
    return {
        "pack_version": "1.0",
        "subject": {
            "code": "600519",
            "stock_name": "贵州茅台",
            "market": "cn",
        },
        "blocks": blocks,
        "counts": counts,
        "warnings": [],
        "metadata": {},
    }


class _FakeHistoryDb:
    def __init__(self, record: SimpleNamespace | None):
        self.record = record

    def get_analysis_history_by_id(self, record_id: int):
        return self.record if record_id == 1 else None

    def get_latest_analysis_by_query_id(self, query_id: str):
        return self.record if query_id == "query-p2" else None


class _FailingHistoryDb:
    def get_analysis_history_by_id(self, record_id: int):
        raise RuntimeError("database unavailable")

    def get_latest_analysis_by_query_id(self, query_id: str):
        raise RuntimeError("database unavailable")


class RunDiagnosticsP2TestCase(unittest.TestCase):
    def test_news_diagnostics_use_retrieval_evidence_not_model_summary(self) -> None:
        diagnostics = _diagnostic_snapshot()
        diagnostics["provider_runs"] = [
            {
                "trace_id": "trace-p2",
                "data_type": "realtime_quote",
                "provider": "QuoteFetcher",
                "operation": "get_realtime_quote",
                "success": True,
            },
            {
                "trace_id": "trace-p2",
                "data_type": "daily_data",
                "provider": "DailyFetcher",
                "operation": "get_daily_data",
                "success": True,
                "record_count": 30,
            },
        ]

        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": diagnostics,
                "news_content": None,
            },
            raw_result={
                "success": True,
                "model_used": "deepseek-chat",
                "analysis_summary": "测试摘要",
                "news_summary": "模型生成的新闻摘要",
            },
            report_saved=True,
        )

        self.assertEqual(summary["components"]["news"]["status"], "unknown")
        self.assertEqual(summary["status"], "unknown")
        self.assertIn("未记录", summary["reason"])

    def test_news_summary_string_is_not_treated_as_retrieval_evidence(self) -> None:
        diagnostics = _diagnostic_snapshot()

        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": diagnostics,
                "news_content": "模型生成的新闻摘要",
            },
            raw_result={
                "success": True,
                "model_used": "deepseek-chat",
                "analysis_summary": "测试摘要",
                "news_summary": "模型生成的新闻摘要",
            },
            report_saved=True,
        )

        self.assertEqual(summary["components"]["news"]["status"], "unknown")

    def test_news_result_count_zero_is_degraded_even_with_formatted_text(self) -> None:
        diagnostics = _diagnostic_snapshot()

        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": diagnostics,
                "news_content": "【贵州茅台 情报搜索结果】\n  未找到相关信息",
                "news_result_count": 0,
            },
            raw_result={
                "success": True,
                "model_used": "deepseek-chat",
                "analysis_summary": "测试摘要",
                "news_summary": "模型生成的新闻摘要",
            },
            report_saved=True,
        )

        self.assertEqual(summary["components"]["news"]["status"], "degraded")
        self.assertEqual(summary["components"]["news"]["details"]["record_count"], 0)

    def _news_count_summary(
        self,
        *,
        snapshot_count: object = _ABSENT,
        raw_count: object = _ABSENT,
        raw_known: bool = True,
        news_block_status: str = "missing",
        snapshot_extra: dict | None = None,
        raw_extra: dict | None = None,
    ) -> dict:
        snapshot: dict = {
            "diagnostics": _healthy_diagnostic_snapshot(),
            "analysis_context_pack_overview": _news_overview(status=news_block_status),
        }
        if snapshot_count is not _ABSENT:
            snapshot["news_result_count"] = snapshot_count
        if snapshot_extra:
            snapshot.update(snapshot_extra)
        raw_result: dict = {
            "success": True,
            "model_used": "deepseek-chat",
        }
        if raw_count is not _ABSENT:
            raw_result["news_result_count"] = raw_count
            raw_result["news_result_count_known"] = raw_known
        if raw_extra:
            raw_result.update(raw_extra)
        return build_run_diagnostic_summary(
            context_snapshot=snapshot,
            raw_result=raw_result,
            report_saved=True,
        )

    def test_news_count_location_produces_consistent_diagnostics(self) -> None:
        """Issue #2894: the same count from snapshot or raw result must agree."""
        cases = (
            ("snapshot_missing_raw_zero", _ABSENT, 0, 0),
            ("snapshot_missing_raw_three", _ABSENT, 3, 3),
            ("snapshot_zero_raw_zero", 0, 0, 0),
            ("snapshot_three_raw_three", 3, 3, 3),
        )
        summaries: dict[str, dict] = {}
        for name, snapshot_count, raw_count, expected_count in cases:
            with self.subTest(case=name):
                summary = self._news_count_summary(
                    snapshot_count=snapshot_count,
                    raw_count=raw_count,
                )
                news = summary["components"]["news"]
                self.assertEqual(news["status"], "degraded")
                self.assertEqual(news["details"]["record_count"], expected_count)
                self.assertEqual(summary["status"], "degraded")
                self.assertEqual(summary["status_label"], "部分降级")
                if expected_count == 0:
                    self.assertEqual(news["message"], "未获取到可用新闻")
                else:
                    self.assertIn("新闻检索返回 3 条结果", news["message"])
                    self.assertIn("未进入本次分析输入", news["message"])
                summaries[name] = summary

        self.assertEqual(
            summaries["snapshot_missing_raw_zero"]["components"]["news"],
            summaries["snapshot_zero_raw_zero"]["components"]["news"],
        )
        self.assertEqual(
            summaries["snapshot_missing_raw_three"]["components"]["news"],
            summaries["snapshot_three_raw_three"]["components"]["news"],
        )

    def test_news_count_snapshot_takes_precedence_over_raw_result(self) -> None:
        summary = self._news_count_summary(snapshot_count=3, raw_count=0)

        news = summary["components"]["news"]
        self.assertEqual(news["status"], "degraded")
        self.assertEqual(news["details"]["record_count"], 3)
        self.assertIn("新闻检索返回 3 条结果", news["message"])

    def test_raw_news_count_fallback_reports_ok_when_news_entered_input(self) -> None:
        summary = self._news_count_summary(
            raw_count=3,
            news_block_status="available",
        )

        news = summary["components"]["news"]
        self.assertEqual(news["status"], "ok")
        self.assertEqual(news["message"], "新闻检索返回 3 条结果")
        self.assertEqual(summary["status"], "normal")
        self.assertIs(news["details"]["analysis_input_used"], True)
        self.assertEqual(news["details"]["analysis_input_source"], "pre_injected_context")

    def test_agent_tool_news_evidence_entering_model_is_not_degraded(self) -> None:
        summary = self._news_count_summary(
            snapshot_count=3,
            raw_count=3,
            news_block_status="missing",
            snapshot_extra={
                "news_search_state": "retrieved",
                "news_evidence_present": True,
            },
            raw_extra={"news_evidence_present": True},
        )

        news = summary["components"]["news"]
        self.assertEqual(news["status"], "ok")
        self.assertEqual(news["message"], "新闻检索返回 3 条结果")
        self.assertEqual(news["details"]["record_count"], 3)
        self.assertIs(news["details"]["analysis_input_used"], True)
        self.assertEqual(news["details"]["analysis_input_source"], "agent_tool_results")
        self.assertEqual(summary["status"], "normal")

    def test_legacy_zero_hit_placeholder_text_is_not_reported_as_used(self) -> None:
        summary = self._news_count_summary(
            snapshot_count=0,
            raw_count=0,
            news_block_status="available",
            snapshot_extra={
                "news_search_state": "empty",
                "news_evidence_present": False,
            },
            raw_extra={"news_evidence_present": False},
        )

        news = summary["components"]["news"]
        self.assertEqual(news["status"], "degraded")
        self.assertEqual(news["message"], "新闻搜索无结果")
        self.assertIs(news["details"]["analysis_input_used"], False)
        self.assertEqual(news["details"]["analysis_input_source"], "none")
        self.assertEqual(summary["status"], "degraded")

    def test_older_legacy_local_intelligence_is_marked_used_without_evidence_field(self) -> None:
        summary = self._news_count_summary(
            snapshot_count=0,
            raw_count=0,
            news_block_status="available",
            snapshot_extra={
                "news_content": (
                    "## 本地资讯证据池（贵州茅台/600519）\n"
                    "1. 公司发布重大合同公告（公告 / 2026-12-01）\n"
                    "   摘要：合同金额达到披露标准。"
                ),
            },
        )

        news = summary["components"]["news"]
        self.assertEqual(news["status"], "degraded")
        self.assertEqual(news["message"], "未获取到可用新闻")
        self.assertIs(news["details"]["analysis_input_used"], True)
        self.assertEqual(news["details"]["analysis_input_source"], "pre_injected_context")

    def test_older_legacy_placeholder_only_content_without_evidence_field_is_not_used(self) -> None:
        summary = self._news_count_summary(
            snapshot_count=0,
            raw_count=0,
            news_block_status="available",
            snapshot_extra={
                "news_content": (
                    "【贵州茅台 情报搜索结果】\n"
                    "📰 最新消息 (来源: bocha):\n"
                    "  未找到相关信息"
                ),
            },
        )

        news = summary["components"]["news"]
        self.assertEqual(news["status"], "degraded")
        self.assertIs(news["details"]["analysis_input_used"], False)
        self.assertEqual(news["details"]["analysis_input_source"], "none")

    def test_agent_zero_without_tool_call_record_does_not_claim_search_result(self) -> None:
        summary = self._news_count_summary(snapshot_count=0, raw_count=0)

        news = summary["components"]["news"]
        self.assertEqual(news["status"], "degraded")
        self.assertEqual(news["message"], "未获取到可用新闻")
        self.assertNotIn("检索失败", news["message"])
        self.assertNotIn("无结果", news["message"])
        self.assertEqual(summary["status"], "degraded")

    def test_legacy_news_without_any_evidence_is_unknown_not_failed(self) -> None:
        summary = build_run_diagnostic_summary(
            context_snapshot={"diagnostics": _healthy_diagnostic_snapshot()},
            raw_result={"success": True, "model_used": "deepseek-chat"},
            report_saved=True,
        )

        news = summary["components"]["news"]
        self.assertEqual(news["status"], "unknown")
        self.assertEqual(summary["status"], "unknown")
        self.assertEqual(summary["status_label"], "未知")
        self.assertIn("新闻搜索未记录诊断信息", summary["reason"])

    def test_news_execution_evidence_distinguishes_outcomes(self) -> None:
        with self.subTest(outcome="failed_from_snapshot"):
            summary = self._news_count_summary(
                snapshot_count=0,
                snapshot_extra={"news_search_state": "failed"},
            )
            news = summary["components"]["news"]
            self.assertEqual(news["status"], "failed")
            self.assertIn("新闻检索失败", news["message"])
            self.assertEqual(summary["status"], "degraded")

        with self.subTest(outcome="zero_hit_from_snapshot"):
            summary = self._news_count_summary(
                snapshot_count=0,
                snapshot_extra={"news_search_state": "empty"},
            )
            news = summary["components"]["news"]
            self.assertEqual(news["status"], "degraded")
            self.assertEqual(news["message"], "新闻搜索无结果")
            self.assertEqual(news["details"]["search_state"], "empty")

        with self.subTest(outcome="skipped_from_snapshot"):
            summary = self._news_count_summary(
                snapshot_count=0,
                snapshot_extra={"news_search_state": "skipped"},
            )
            news = summary["components"]["news"]
            self.assertEqual(news["status"], "skipped")
            self.assertEqual(news["message"], "未获取到可用新闻")
            self.assertEqual(news["details"]["search_state"], "skipped")
            self.assertEqual(summary["status"], "normal")

        with self.subTest(outcome="not_configured"):
            summary = self._news_count_summary(
                snapshot_count=None,
                raw_count=None,
                raw_known=True,
            )
            news = summary["components"]["news"]
            self.assertEqual(news["status"], "not_configured")
            self.assertIn("未配置搜索渠道", news["message"])
            self.assertEqual(summary["status"], "normal")

    def test_news_provider_run_evidence_distinguishes_failure_from_zero_hit(self) -> None:
        diagnostics = _healthy_diagnostic_snapshot()
        diagnostics["provider_runs"].append(
            {
                "trace_id": "trace-p2",
                "data_type": "news_search",
                "provider": "TavilySearchProvider",
                "operation": "search_stock_news",
                "success": False,
                "error_type": "TimeoutError",
                "error_message_sanitized": "request timed out",
            }
        )
        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": diagnostics,
                "news_result_count": 0,
                "news_search_provider_phase": "analysis_only",
            },
            raw_result={
                "success": True,
                "model_used": "deepseek-chat",
                "news_result_count": 0,
                "news_result_count_known": True,
            },
            report_saved=True,
        )
        news = summary["components"]["news"]
        self.assertEqual(news["status"], "failed")
        self.assertIn("TimeoutError", news["message"])
        self.assertEqual(news["details"]["attempts"], 1)
        self.assertEqual(summary["status"], "degraded")

        diagnostics["provider_runs"][-1].update(
            {
                "success": False,
                "error_type": "NoUsableNews",
                "error_message_sanitized": "过滤后无有效新闻",
            }
        )
        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": diagnostics,
                "news_result_count": 0,
                "news_search_provider_phase": "analysis_only",
            },
            raw_result={"success": True, "model_used": "deepseek-chat"},
            report_saved=True,
        )
        news = summary["components"]["news"]
        self.assertEqual(news["status"], "degraded")
        self.assertEqual(news["message"], "新闻搜索无结果")
        self.assertEqual(news["details"]["search_state"], "empty")

    def test_historical_agent_post_hoc_news_runs_are_not_attributed_to_analysis(self) -> None:
        """Unphased legacy provider runs may come from the post-analysis supplement."""
        for name, provider_run in (
            (
                "post_hoc_success",
                {
                    "trace_id": "trace-p2",
                    "data_type": "news_search",
                    "provider": "Tavily",
                    "operation": "search_stock_news",
                    "success": True,
                    "record_count": 3,
                },
            ),
            (
                "post_hoc_timeout",
                {
                    "trace_id": "trace-p2",
                    "data_type": "news_search",
                    "provider": "Tavily",
                    "operation": "search_stock_news",
                    "success": False,
                    "error_type": "TimeoutError",
                    "error_message_sanitized": "request timed out",
                },
            ),
            (
                "post_hoc_provider_timeout_response",
                {
                    "trace_id": "trace-p2",
                    "data_type": "news_search",
                    "provider": "Bocha",
                    "operation": "search_stock_news",
                    "success": False,
                    "error_type": "NoUsableNews",
                    "error_message_sanitized": "请求超时",
                },
            ),
        ):
            with self.subTest(case=name):
                diagnostics = _healthy_diagnostic_snapshot()
                diagnostics["provider_runs"].append(provider_run)
                summary = build_run_diagnostic_summary(
                    context_snapshot={
                        "diagnostics": diagnostics,
                        "news_result_count": 0,
                    },
                    raw_result={
                        "success": True,
                        "model_used": "deepseek-chat",
                        "news_result_count": 0,
                        "news_result_count_known": True,
                    },
                    report_saved=True,
                )
                news = summary["components"]["news"]
                self.assertEqual(news["status"], "unknown")
                self.assertIn("无法确认", news["message"])
                self.assertNotIn("新闻搜索无结果", news["message"])
                self.assertNotIn("新闻检索失败", news["message"])
                self.assertNotIn("TimeoutError", news["message"])
                self.assertNotIn("请求超时", news["message"])
                self.assertNotIn("attempts", news["details"])
                self.assertEqual(news["details"]["search_state"], "unknown")
                self.assertEqual(summary["status"], "unknown")

    def test_historical_generic_no_usable_news_is_unknown_not_zero_hit(self) -> None:
        for name, provider, error_message in (
            ("generic_message", "MiniMax", "过滤后无有效新闻"),
            ("empty_message", "MiniMax", ""),
            ("concrete_quota_message", "Tavily", "API 配额已用尽: quota exceeded"),
            ("provider_timeout_message", "Bocha", "请求超时"),
        ):
            with self.subTest(case=name):
                diagnostics = _healthy_diagnostic_snapshot()
                diagnostics["provider_runs"].append(
                    {
                        "trace_id": "trace-p2",
                        "data_type": "news_search",
                        "provider": provider,
                        "operation": "search_stock_news",
                        "success": False,
                        "error_type": "NoUsableNews",
                        "error_message_sanitized": error_message,
                    }
                )
                summary = build_run_diagnostic_summary(
                    context_snapshot={
                        "diagnostics": diagnostics,
                        "news_result_count": 0,
                    },
                    raw_result={
                        "success": True,
                        "model_used": "deepseek-chat",
                        "news_result_count": 0,
                        "news_result_count_known": True,
                    },
                    report_saved=True,
                )
                news = summary["components"]["news"]
                self.assertEqual(news["status"], "unknown")
                self.assertIn("无法确认", news["message"])
                self.assertNotIn("新闻搜索无结果", news["message"])
                self.assertNotIn("新闻检索失败", news["message"])
                if error_message:
                    self.assertNotIn(error_message, news["message"])
                self.assertEqual(summary["status"], "unknown")

    def test_historical_explicit_provider_error_with_message_is_failed(self) -> None:
        diagnostics = _healthy_diagnostic_snapshot()
        diagnostics["provider_runs"].append(
            {
                "trace_id": "trace-p2",
                "data_type": "news_search",
                "provider": "Tavily",
                "operation": "search_stock_news",
                "success": False,
                "error_type": "ProviderError",
                "error_message_sanitized": "API 配额已用尽: quota exceeded",
            }
        )
        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": diagnostics,
                "news_result_count": 0,
            },
            raw_result={
                "success": True,
                "model_used": "deepseek-chat",
                "news_result_count": 0,
                "news_result_count_known": True,
            },
            report_saved=True,
        )

        news = summary["components"]["news"]
        self.assertEqual(news["status"], "failed")
        self.assertIn("API 配额已用尽", news["message"])
        self.assertNotIn("新闻搜索无结果", news["message"])
        self.assertEqual(news["details"]["search_state"], "failed")
        self.assertEqual(summary["status"], "degraded")

    def test_production_provider_failure_record_is_reported_as_failed(self) -> None:
        from unittest.mock import MagicMock

        from src.search_service import SearchResponse, SearchService
        from src.services.run_diagnostics import (
            activate_run_diagnostic_context,
            current_diagnostic_snapshot,
            reset_run_diagnostic_context,
        )

        service = SearchService(
            bocha_keys=["dummy_key"],
            searxng_public_instances_enabled=False,
            news_max_age_days=3,
            news_strategy_profile="short",
        )
        provider = SimpleNamespace(
            is_available=True,
            name="Tavily",
            search=MagicMock(
                return_value=SearchResponse(
                    query="贵州茅台 最新消息",
                    results=[],
                    provider="Tavily",
                    success=False,
                    error_message="API 配额已用尽: quota exceeded",
                )
            ),
        )
        service._providers = [provider]

        token = activate_run_diagnostic_context(
            trace_id="trace-provider-failure",
            query_id="q-provider-failure",
            stock_code="600519",
            trigger_source="api",
        )
        try:
            response = service.search_stock_news("600519", "贵州茅台", max_results=3)
            diagnostics = current_diagnostic_snapshot()
        finally:
            reset_run_diagnostic_context(token)

        self.assertFalse(response.success)
        provider_runs = [
            run for run in diagnostics["provider_runs"]
            if run.get("data_type") == "news_search"
        ]
        self.assertEqual(len(provider_runs), 1)
        self.assertEqual(provider_runs[0]["error_type"], "ProviderError")
        self.assertIn("API 配额已用尽", provider_runs[0]["error_message_sanitized"])

        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": diagnostics,
                "news_result_count": 0,
            },
            raw_result={
                "success": True,
                "model_used": "deepseek-chat",
                "news_result_count": 0,
                "news_result_count_known": True,
            },
            report_saved=True,
        )
        news = summary["components"]["news"]
        self.assertEqual(news["status"], "failed")
        self.assertIn("API 配额已用尽", news["message"])
        self.assertNotIn("新闻搜索无结果", news["message"])

    def test_quote_reconciliation_marks_isolated_metadata_unused(self) -> None:
        for name, isolated_quote in (
            (
                "stale_session",
                {
                    "source": "futu",
                    "availability": "missing",
                    "is_stale_for_session": True,
                    "is_stale": True,
                    "price_stale": True,
                    "volume_ratio_suppressed": True,
                },
            ),
            (
                "unverified_session",
                {
                    "source": "futu",
                    "availability": "missing",
                    "is_unverified_for_session": True,
                    "volume_ratio_suppressed": True,
                },
            ),
        ):
            with self.subTest(case=name):
                diagnostics = _healthy_diagnostic_snapshot()
                diagnostics["provider_runs"].insert(
                    0,
                    {
                        "trace_id": "trace-p2",
                        "data_type": "realtime_quote",
                        "provider": "QuoteFetcher",
                        "operation": "get_realtime_quote",
                        "success": True,
                    },
                )
                summary = build_run_diagnostic_summary(
                    context_snapshot={
                        "diagnostics": diagnostics,
                        "enhanced_context": {"realtime_quote": isolated_quote},
                        "analysis_context_pack_overview": _quote_overview(
                            status="stale" if name == "stale_session" else "available"
                        ),
                    },
                    raw_result={"success": True, "model_used": "deepseek-chat"},
                    report_saved=True,
                )
                quote = summary["components"]["realtime_quote"]
                self.assertEqual(quote["status"], "degraded")
                self.assertIn("未进入本次分析输入", quote["message"])
                self.assertIs(quote["details"]["analysis_input_used"], False)
                self.assertEqual(quote["details"]["analysis_input_status"], "missing")
                self.assertEqual(quote["details"]["provider_run_status"], "ok")
                self.assertEqual(quote["details"]["provider_run_message"], "实时行情QuoteFetcher 成功")
                self.assertEqual(summary["status"], "degraded")

    def test_quote_reconciliation_keeps_real_stale_quote_as_used(self) -> None:
        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": _healthy_diagnostic_snapshot(),
                "enhanced_context": {
                    "realtime_quote": {
                        "source": "futu",
                        "price": 100.0,
                        "change_pct": 1.2,
                        "is_stale": True,
                        "price_stale": True,
                    }
                },
                "analysis_context_pack_overview": _quote_overview(status="stale"),
            },
            raw_result={"success": True, "model_used": "deepseek-chat"},
            report_saved=True,
        )
        quote = summary["components"]["realtime_quote"]
        self.assertEqual(quote["status"], "ok")
        self.assertIs(quote["details"]["analysis_input_used"], True)
        self.assertEqual(quote["details"]["analysis_input_status"], "stale")

    def test_notification_skipped_counts_as_known_normal_but_missing_stays_unknown(self) -> None:
        healthy_snapshot = {
            "diagnostics": _healthy_diagnostic_snapshot(),
            "news_result_count": 3,
            "analysis_context_pack_overview": _news_overview(status="available"),
        }
        healthy = build_run_diagnostic_summary(
            context_snapshot=healthy_snapshot,
            raw_result={"success": True, "model_used": "deepseek-chat"},
            report_saved=True,
        )
        self.assertEqual(healthy["components"]["news"]["status"], "ok")
        self.assertEqual(healthy["components"]["notification"]["status"], "skipped")
        self.assertEqual(healthy["status"], "normal")
        self.assertEqual(
            sum(
                1
                for component in healthy["components"].values()
                if component["status"] == "unknown"
            ),
            0,
        )

        diagnostics = _healthy_diagnostic_snapshot()
        diagnostics["notification_runs"] = []
        missing = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": diagnostics,
                "news_result_count": 3,
                "analysis_context_pack_overview": _news_overview(status="available"),
            },
            raw_result={"success": True, "model_used": "deepseek-chat"},
            report_saved=True,
        )
        self.assertEqual(missing["components"]["notification"]["status"], "unknown")
        self.assertEqual(missing["status"], "unknown")
        self.assertIn("通知结果未记录", missing["reason"])

    def test_daily_cache_hit_without_provider_run_is_skipped_not_unknown(self) -> None:
        diagnostics = _healthy_diagnostic_snapshot()
        diagnostics["provider_runs"] = [
            run for run in diagnostics["provider_runs"]
            if run.get("data_type") != "daily_data"
        ]
        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": diagnostics,
                "news_result_count": 3,
                "analysis_context_pack_overview": _analysis_context_overview(
                    blocks=[
                        {
                            "key": "daily_bars",
                            "label": "日线",
                            "status": "available",
                            "source": "storage.get_analysis_context",
                            "warnings": [],
                            "missing_reasons": [],
                        },
                        {
                            "key": "news",
                            "label": "新闻",
                            "status": "available",
                            "source": None,
                            "warnings": [],
                            "missing_reasons": [],
                        },
                    ]
                ),
            },
            raw_result={"success": True, "model_used": "deepseek-chat"},
            report_saved=True,
        )
        daily = summary["components"]["daily_data"]
        self.assertEqual(daily["status"], "skipped")
        self.assertIn("本地已有数据", daily["message"])
        self.assertIs(daily["details"]["analysis_input_used"], True)
        self.assertEqual(daily["details"]["analysis_input_status"], "available")
        self.assertEqual(summary["status"], "normal")
        self.assertEqual(
            [key for key, component in summary["components"].items() if component["status"] == "unknown"],
            [],
        )

    def test_disabled_realtime_quote_without_provider_run_is_skipped_not_unknown(self) -> None:
        diagnostics = _healthy_diagnostic_snapshot()
        diagnostics["provider_runs"] = [
            run for run in diagnostics["provider_runs"]
            if run.get("data_type") != "realtime_quote"
        ]
        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": diagnostics,
                "realtime_quote_disabled": True,
                "news_result_count": 3,
                "analysis_context_pack_overview": _analysis_context_overview(
                    blocks=[
                        {
                            "key": "quote",
                            "label": "行情",
                            "status": "missing",
                            "source": None,
                            "warnings": [],
                            "missing_reasons": ["realtime_quote_missing"],
                        },
                        {
                            "key": "daily_bars",
                            "label": "日线",
                            "status": "available",
                            "source": "storage.get_analysis_context",
                            "warnings": [],
                            "missing_reasons": [],
                        },
                        {
                            "key": "news",
                            "label": "新闻",
                            "status": "available",
                            "source": None,
                            "warnings": [],
                            "missing_reasons": [],
                        },
                    ]
                ),
            },
            raw_result={"success": True, "model_used": "deepseek-chat"},
            report_saved=True,
        )
        quote = summary["components"]["realtime_quote"]
        self.assertEqual(quote["status"], "skipped")
        self.assertIn("禁用", quote["message"])
        self.assertIs(quote["details"]["analysis_input_used"], False)
        self.assertEqual(quote["details"]["analysis_input_status"], "missing")
        self.assertIs(quote["details"]["realtime_quote_disabled"], True)
        self.assertEqual(summary["status"], "normal")
        self.assertEqual(
            [key for key, component in summary["components"].items() if component["status"] == "unknown"],
            [],
        )

    def test_missing_quote_and_daily_without_provider_runs_stay_unknown(self) -> None:
        diagnostics = _healthy_diagnostic_snapshot()
        diagnostics["provider_runs"] = []
        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": diagnostics,
                "news_result_count": 3,
                "analysis_context_pack_overview": _analysis_context_overview(
                    blocks=[
                        {
                            "key": "quote",
                            "label": "行情",
                            "status": "missing",
                            "source": None,
                            "warnings": [],
                            "missing_reasons": ["realtime_quote_missing"],
                        },
                        {
                            "key": "daily_bars",
                            "label": "日线",
                            "status": "missing",
                            "source": "storage.get_analysis_context",
                            "warnings": [],
                            "missing_reasons": ["daily_bars_missing"],
                        },
                        {
                            "key": "news",
                            "label": "新闻",
                            "status": "available",
                            "source": None,
                            "warnings": [],
                            "missing_reasons": [],
                        },
                    ]
                ),
            },
            raw_result={"success": True, "model_used": "deepseek-chat"},
            report_saved=True,
        )
        self.assertEqual(summary["components"]["realtime_quote"]["status"], "unknown")
        self.assertEqual(summary["components"]["daily_data"]["status"], "unknown")
        self.assertEqual(summary["status"], "unknown")
        self.assertEqual(
            2,
            sum(
                1
                for component in summary["components"].values()
                if component["status"] == "unknown"
            ),
        )

    def test_summary_classifies_provider_fallback_as_degraded_and_copy_text_is_sanitized(self) -> None:
        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": _diagnostic_snapshot(),
                "news_content": "新闻摘要",
            },
            raw_result={
                "success": True,
                "model_used": "deepseek-chat",
                "analysis_summary": "测试摘要",
            },
            report_saved=True,
        )

        self.assertEqual(summary["status"], "degraded")
        self.assertEqual(summary["status_label"], "部分降级")
        self.assertEqual(summary["components"]["realtime_quote"]["status"], "degraded")
        self.assertEqual(summary["components"]["daily_data"]["status"], "ok")
        self.assertEqual(summary["components"]["llm"]["status"], "ok")
        self.assertEqual(summary["components"]["notification"]["status"], "ok")
        self.assertIn("trace_id: trace-p2", summary["copy_text"])
        self.assertNotIn("secret", summary["copy_text"])

    def test_daily_provider_success_with_missing_analysis_input_is_degraded(self) -> None:
        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": _diagnostic_snapshot(),
                "analysis_context_pack_overview": _analysis_context_overview(
                    blocks=[
                        {
                            "key": "daily_bars",
                            "label": "日线",
                            "status": "missing",
                            "source": "storage.get_analysis_context",
                            "warnings": [],
                            "missing_reasons": ["daily_bars_missing"],
                        }
                    ]
                ),
            },
            raw_result={"success": True, "model_used": "deepseek-chat"},
            report_saved=True,
        )

        daily = summary["components"]["daily_data"]
        self.assertEqual(summary["status"], "degraded")
        self.assertEqual(daily["status"], "degraded")
        self.assertIn("未进入本次分析输入", daily["message"])
        self.assertEqual(daily["details"]["analysis_input_status"], "missing")
        self.assertEqual(
            daily["details"]["analysis_input_missing_reasons"],
            ["daily_bars_missing"],
        )
        self.assertEqual(daily["details"]["provider_run_status"], "ok")
        self.assertEqual(daily["details"]["provider_run_message"], "日线数据DailyFetcher 成功")

    def test_news_input_missing_mentions_followup_related_news_scope(self) -> None:
        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": _diagnostic_snapshot(),
                "analysis_context_pack_overview": _analysis_context_overview(
                    blocks=[
                        {
                            "key": "news",
                            "label": "新闻",
                            "status": "missing",
                            "source": None,
                            "warnings": [],
                            "missing_reasons": ["news_context_missing"],
                        }
                    ]
                ),
            },
            raw_result={"success": True, "model_used": "deepseek-chat"},
            report_saved=True,
        )

        news = summary["components"]["news"]
        self.assertEqual(news["status"], "unknown")
        self.assertIn("未进入本次分析输入", news["message"])
        self.assertIn("后续检索", news["message"])
        self.assertEqual(news["details"]["analysis_input_status"], "missing")

    def test_news_results_with_missing_analysis_input_are_degraded(self) -> None:
        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": _diagnostic_snapshot(),
                "news_result_count": 3,
                "analysis_context_pack_overview": _analysis_context_overview(
                    blocks=[
                        {
                            "key": "news",
                            "label": "新闻",
                            "status": "missing",
                            "source": None,
                            "warnings": [],
                            "missing_reasons": ["news_context_missing"],
                        }
                    ]
                ),
            },
            raw_result={"success": True, "model_used": "deepseek-chat"},
            report_saved=True,
        )

        news = summary["components"]["news"]
        self.assertEqual(summary["status"], "degraded")
        self.assertEqual(news["status"], "degraded")
        self.assertEqual(news["details"]["record_count"], 3)
        self.assertEqual(news["details"]["analysis_input_status"], "missing")
        self.assertEqual(news["details"]["evidence_scope"], "retrieval_vs_analysis_input")
        self.assertIn("新闻检索返回 3 条结果", news["message"])
        self.assertIn("未进入本次分析输入", news["message"])

    def test_summary_marks_llm_failure_as_failed(self) -> None:
        diagnostics = _diagnostic_snapshot()
        diagnostics["llm_runs"] = [
            {
                "trace_id": "trace-p2",
                "model": "deepseek-chat",
                "success": False,
                "error_type": "RuntimeError",
                "error_message_sanitized": "api_key=<redacted>",
            }
        ]

        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": diagnostics,
                "news_content": "新闻摘要",
            },
            raw_result={"success": False, "error_message": "api_key=secret-value"},
            report_saved=True,
        )

        self.assertEqual(summary["status"], "failed")
        self.assertEqual(summary["components"]["llm"]["status"], "failed")
        self.assertIn("LLM 失败", summary["reason"])
        self.assertNotIn("secret-value", summary["copy_text"])

    def test_copy_text_redacts_authorization_bearer_tokens(self) -> None:
        diagnostics = _diagnostic_snapshot()
        diagnostics["llm_runs"] = [
            {
                "trace_id": "trace-p2",
                "model": "deepseek-chat",
                "success": False,
                "error_type": "Unauthorized",
                "error_message_sanitized": (
                    "request failed Authorization: Bearer sk-live-token-abc123"
                ),
            }
        ]

        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": diagnostics,
                "news_content": "新闻摘要",
            },
            raw_result={
                "success": False,
                "error_message": "Authorization: Bearer sk-raw-token-xyz789",
            },
            report_saved=True,
        )

        self.assertEqual(summary["status"], "failed")
        self.assertIn("authorization=<redacted>", summary["copy_text"].lower())
        self.assertNotIn("sk-live-token-abc123", summary["copy_text"])
        self.assertNotIn("sk-raw-token-xyz789", summary["copy_text"])
        self.assertNotIn("Bearer sk-", summary["copy_text"])

    def test_copy_text_redacts_env_json_and_proxy_credentials(self) -> None:
        diagnostics = _diagnostic_snapshot()
        diagnostics["llm_runs"] = [
            {
                "trace_id": "trace-p2",
                "model": "deepseek-chat",
                "success": False,
                "error_type": "ProxyError",
                "error_message_sanitized": (
                    "OPENAI_API_KEY=sk-env-secret "
                    "\"api_key\": \"sk-json-secret\" "
                    "proxy http://proxy_user:proxy_pass@proxy.example.com"
                ),
            }
        ]

        summary = build_run_diagnostic_summary(
            context_snapshot={
                "diagnostics": diagnostics,
                "news_content": "news summary",
            },
            raw_result={
                "success": False,
                "error_message": (
                    "DEEPSEEK_API_KEY=sk-raw-secret "
                    "'access_token': 'raw-token-secret' "
                    "http://raw_user:raw_pass@proxy.internal"
                ),
            },
            report_saved=True,
        )

        copy_text = summary["copy_text"]
        self.assertIn("OPENAI_API_KEY=<redacted>", copy_text)
        self.assertIn("\"api_key\": \"<redacted>\"", copy_text)
        self.assertIn("http://<redacted>:<redacted>@proxy.example.com", copy_text)
        for leaked in (
            "sk-env-secret",
            "sk-json-secret",
            "proxy_user",
            "proxy_pass",
        ):
            self.assertNotIn(leaked, copy_text)

    def test_sanitize_diagnostic_text_redacts_common_secret_shapes(self) -> None:
        text = (
            "OPENAI_API_KEY=sk-env-secret "
            "\"api_key\": \"sk-json-secret\" "
            "'access_token': 'raw-token-secret' "
            "http://proxy_user:proxy_pass@proxy.example.com "
            "Authorization: Bearer sk-auth-secret"
        )

        sanitized = sanitize_diagnostic_text(text)

        self.assertIsNotNone(sanitized)
        self.assertIn("OPENAI_API_KEY=<redacted>", sanitized)
        self.assertIn("\"api_key\": \"<redacted>\"", sanitized)
        self.assertIn("'access_token': '<redacted>'", sanitized)
        self.assertIn("http://<redacted>:<redacted>@proxy.example.com", sanitized)
        self.assertIn("Authorization=<redacted>", sanitized)
        for leaked in (
            "sk-env-secret",
            "sk-json-secret",
            "sk-raw-secret",
            "raw-token-secret",
            "proxy_user",
            "proxy_pass",
            "sk-auth-secret",
        ):
            self.assertNotIn(leaked, sanitized)

    def test_legacy_report_without_diagnostics_returns_unknown(self) -> None:
        summary = build_run_diagnostic_summary(
            context_snapshot={"news_content": "legacy news"},
            raw_result={"success": True, "model_used": "deepseek-chat"},
            report_saved=True,
            query_id="legacy-query",
            stock_code="600519",
        )

        self.assertEqual(summary["status"], "unknown")
        self.assertEqual(summary["status_label"], "未知")
        self.assertEqual(summary["query_id"], "legacy-query")

    def test_history_service_and_endpoint_return_diagnostic_summary(self) -> None:
        context_snapshot = {
            "diagnostics": _diagnostic_snapshot(),
            "news_content": "新闻摘要",
        }
        db = _FakeHistoryDb(_history_record(context_snapshot=context_snapshot))

        service_summary = HistoryService(db).resolve_and_get_diagnostics("1")
        endpoint_summary = get_history_diagnostics("1", db_manager=db)

        self.assertIsNotNone(service_summary)
        self.assertEqual(service_summary["trace_id"], "trace-p2")
        self.assertEqual(endpoint_summary.trace_id, "trace-p2")
        self.assertIn("realtime_quote", endpoint_summary.components)

    def test_history_service_returns_unknown_for_legacy_record(self) -> None:
        db = _FakeHistoryDb(_history_record(context_snapshot=None))

        summary = HistoryService(db).resolve_and_get_diagnostics("1")

        self.assertIsNotNone(summary)
        self.assertEqual(summary["status"], "unknown")
        self.assertIn("copy_text", summary)

    def test_history_diagnostics_endpoint_surfaces_lookup_errors(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            get_history_diagnostics("1", db_manager=_FailingHistoryDb())

        self.assertEqual(ctx.exception.status_code, 500)

    def test_history_diagnostics_endpoint_surfaces_malformed_payloads(self) -> None:
        record = _history_record(context_snapshot=None)
        record.context_snapshot = "{invalid-json"
        db = _FakeHistoryDb(record)

        with self.assertRaises(ValueError):
            HistoryService(db).resolve_and_get_diagnostics("1")
        with self.assertRaises(HTTPException) as ctx:
            get_history_diagnostics("1", db_manager=db)

        self.assertEqual(ctx.exception.status_code, 500)


if __name__ == "__main__":
    unittest.main()
