# -*- coding: utf-8 -*-
"""Tests for shared report builder parity and optional read-only stdio MCP server."""

from __future__ import annotations

import builtins
import io
import json
import asyncio
import tempfile
import unittest
from contextlib import redirect_stderr
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

from src.config import Config
from src.mcp_server import McpReadOnlySurface, build_mcp_server, main as mcp_main
from src.services.report_builder_service import build_analysis_report_payload


class ReportBuilderParityTestCase(unittest.TestCase):
    def test_service_and_rest_report_payloads_match(self) -> None:
        from api.v1.schemas.history import (
            AnalysisReport,
            ReportDetails,
            ReportMeta,
            ReportStrategy,
            ReportSummary,
        )

        report_data = {
            "meta": {
                "query_id": "q-parity-1",
                "stock_code": "600519",
                "stock_name": "贵州茅台",
                "report_type": "detailed",
                "report_language": "zh",
                "created_at": "2026-11-18T10:00:00",
                "current_price": 1500.0,
                "change_pct": 1.25,
                "model_used": "gemini/gemini-3.6-flash",
            },
            "summary": {
                "analysis_summary": "趋势稳健，关注回踩机会",
                "operation_advice": "买入",
                "trend_prediction": "看多",
                "sentiment_score": 78,
                "sentiment_label": "乐观",
            },
            "strategy": {
                "ideal_buy": 1480.0,
                "secondary_buy": "1450.0",
                "stop_loss": 1420.0,
                "take_profit": 1620.0,
            },
            "details": {
                "news_content": "基本面稳健",
                "raw_result": {
                    "operation_advice": "买入",
                    "sentiment_score": 78,
                    "action": "buy",
                },
            },
        }
        service_payload = build_analysis_report_payload(
            report_data=report_data,
            query_id="q-parity-1",
            stock_code="600519",
            stock_name="贵州茅台",
        )
        rest_model = AnalysisReport(
            meta=ReportMeta(**service_payload["meta"]),
            summary=ReportSummary(**service_payload["summary"]),
            strategy=ReportStrategy(**service_payload["strategy"]),
            details=ReportDetails(**service_payload["details"]),
            structured_report=service_payload.get("structured_report"),
        )
        rest_payload = rest_model.model_dump(mode="json")

        self.assertEqual(rest_payload["meta"], service_payload["meta"])
        self.assertEqual(rest_payload["summary"], service_payload["summary"])
        self.assertEqual(rest_payload["strategy"], service_payload["strategy"])
        self.assertEqual(rest_payload["structured_report"], service_payload["structured_report"])

        # Also validate endpoint helper directly when full API runtime deps are available.
        try:
            from api.v1.endpoints.analysis import _build_analysis_report
        except ModuleNotFoundError:
            return
        endpoint_model = _build_analysis_report(
            report_data=report_data,
            query_id="q-parity-1",
            stock_code="600519",
            stock_name="贵州茅台",
        )
        self.assertEqual(endpoint_model.model_dump(mode="json"), rest_payload)

    def test_builder_strips_echoed_sniper_and_position_prefixes_without_mutating_caller(self) -> None:
        raw_result = {
            "operation_advice": "买入",
            "sentiment_score": 82,
            "action": "buy",
            "dashboard": {
                "core_conclusion": {
                    "position_advice": {
                        "no_position": "建议仓位：回踩 MA5 分批建仓 30%",
                        "has_position": "继续持有，跌破 MA20 减仓",
                    }
                },
                "battle_plan": {
                    "sniper_points": {
                        "ideal_buy": "理想买入点：23.30元（回踩MA5支撑）",
                        "secondary_buy": "次优买入点：22.80元（MA10附近）",
                        "stop_loss": "止损位：—",
                        "take_profit": "Target: $30.00",
                    },
                    "position_strategy": {
                        "suggested_position": "Position Size: 30%-40%",
                    },
                },
            },
        }
        report_data = {
            "meta": {"query_id": "q-clean-1", "stock_code": "600519", "report_language": "zh"},
            "summary": {"operation_advice": "买入", "sentiment_score": 82},
            "strategy": {
                "ideal_buy": "理想买入点：23.30元（回踩MA5支撑）",
                "secondary_buy": "Secondary Entry: 22.80元",
                "stop_loss": "止损位：N/A",
                "take_profit": "目标位：28.50元（前高压力）",
            },
            "details": {"raw_result": raw_result},
            "structured_report": {
                "position_advice": "建议仓位：30%",
                "sniper_points": {"ideal_buy": "理想买入点：23.30元"},
            },
        }

        payload = build_analysis_report_payload(
            report_data=report_data,
            query_id="q-clean-1",
            stock_code="600519",
            stock_name="贵州茅台",
        )

        self.assertEqual(
            payload["strategy"],
            {
                "ideal_buy": "23.30元（回踩MA5支撑）",
                "secondary_buy": "22.80元",
                "stop_loss": None,
                "take_profit": "28.50元（前高压力）",
            },
        )
        cleaned_dash = payload["details"]["raw_result"]["dashboard"]
        self.assertEqual(
            cleaned_dash["battle_plan"]["sniper_points"],
            {
                "ideal_buy": "23.30元（回踩MA5支撑）",
                "secondary_buy": "22.80元（MA10附近）",
                "stop_loss": None,
                "take_profit": "$30.00",
            },
        )
        self.assertEqual(
            cleaned_dash["battle_plan"]["position_strategy"]["suggested_position"],
            "30%-40%",
        )
        self.assertEqual(
            cleaned_dash["core_conclusion"]["position_advice"]["no_position"],
            "回踩 MA5 分批建仓 30%",
        )
        self.assertEqual(payload["structured_report"]["position_advice"], "30%")
        self.assertEqual(payload["structured_report"]["sniper_points"]["ideal_buy"], "23.30元")
        # Caller input dicts must remain untouched.
        self.assertEqual(
            raw_result["dashboard"]["battle_plan"]["sniper_points"]["ideal_buy"],
            "理想买入点：23.30元（回踩MA5支撑）",
        )

    def test_builder_preserves_native_numeric_sniper_points_in_raw_result_and_structured_report(self) -> None:
        raw_result = {
            "operation_advice": "买入",
            "sentiment_score": 80,
            "action": "buy",
            "dashboard": {
                "battle_plan": {
                    "sniper_points": {
                        "ideal_buy": 23.3,
                        "secondary_buy": 0,
                        "stop_loss": "止损位：21.00元",
                        "take_profit": 28,
                    }
                }
            },
        }
        report_data = {
            "meta": {"query_id": "q-num-1", "stock_code": "600519", "report_language": "zh"},
            "summary": {"operation_advice": "买入", "sentiment_score": 80},
            "strategy": {
                "ideal_buy": 23.3,
                "secondary_buy": 0,
                "stop_loss": "止损位：21.00元",
                "take_profit": 28,
            },
            "details": {"raw_result": raw_result},
            "structured_report": {
                "sniper_points": {
                    "ideal_buy": 23.3,
                    "secondary_buy": 0,
                    "stop_loss": "止损位：21.00元",
                }
            },
        }

        payload = build_analysis_report_payload(
            report_data=report_data,
            query_id="q-num-1",
            stock_code="600519",
            stock_name="贵州茅台",
        )

        # AnalysisReport.strategy uses stringified display fields per ReportStrategy schema.
        self.assertEqual(
            payload["strategy"],
            {
                "ideal_buy": "23.3",
                "secondary_buy": "0",
                "stop_loss": "21.00元",
                "take_profit": "28",
            },
        )
        # details.raw_result and structured_report must keep native numeric JSON types intact.
        raw_sniper = payload["details"]["raw_result"]["dashboard"]["battle_plan"]["sniper_points"]
        self.assertIs(type(raw_sniper["ideal_buy"]), float)
        self.assertEqual(raw_sniper["ideal_buy"], 23.3)
        self.assertIs(type(raw_sniper["secondary_buy"]), int)
        self.assertEqual(raw_sniper["secondary_buy"], 0)
        self.assertIs(type(raw_sniper["take_profit"]), int)
        self.assertEqual(raw_sniper["take_profit"], 28)
        self.assertEqual(raw_sniper["stop_loss"], "21.00元")

        struct_sniper = payload["structured_report"]["sniper_points"]
        self.assertIs(type(struct_sniper["ideal_buy"]), float)
        self.assertEqual(struct_sniper["ideal_buy"], 23.3)
        self.assertIs(type(struct_sniper["secondary_buy"]), int)
        self.assertEqual(struct_sniper["secondary_buy"], 0)
        self.assertEqual(struct_sniper["stop_loss"], "21.00元")


class McpReadOnlySurfaceTestCase(unittest.TestCase):
    def test_mcp_surface_excludes_portfolio_and_macro_by_default(self) -> None:
        cfg = Config(stock_list=["600519"])
        surface = McpReadOnlySurface(config=cfg, include_macro=False)
        tool_names = {t["name"] for t in surface.list_tools()}

        self.assertNotIn("get_portfolio_snapshot", tool_names)
        self.assertFalse(any(name.startswith("fxmacrodata_") for name in tool_names))
        self.assertIn("get_realtime_quote", tool_names)
        self.assertIn("resolve_stock", tool_names)
        self.assertIn("start_stock_analysis", tool_names)
        self.assertIn("get_analysis_status", tool_names)
        self.assertIn("get_latest_report", tool_names)

        blocked = surface.call_tool("get_portfolio_snapshot", {})
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error"], "tool_not_allowed")

    def test_mcp_resolve_stock_and_start_analysis_defaults_no_notify(self) -> None:
        cfg = Config(stock_list=["600519"])
        surface = McpReadOnlySurface(config=cfg)

        idx = surface.call_tool("resolve_stock", {"query": "sh000016"})
        self.assertTrue(idx["ok"])
        self.assertEqual(idx["asset_type"], "index")

        bad_type = surface.call_tool(
            "start_stock_analysis",
            {"stock_code": "600519", "report_type": "invalid_mode"},
        )
        self.assertFalse(bad_type["ok"])
        self.assertEqual(bad_type["error"], "invalid_arguments")

        fake_task = SimpleNamespace(
            task_id="task-mcp-1",
            stock_code="600519",
            status=SimpleNamespace(value="pending"),
        )
        fake_queue = MagicMock()
        fake_queue.submit_tasks_batch.return_value = ([fake_task], [])
        with patch("src.services.task_queue.get_task_queue", return_value=fake_queue):
            started = surface.call_tool("start_stock_analysis", {"stock_code": "600519"})

        self.assertTrue(started["ok"])
        self.assertFalse(started["notify"])
        self.assertEqual(started["task_id"], "task-mcp-1")
        self.assertFalse(fake_queue.submit_tasks_batch.call_args.kwargs["notify"])

        index_queue = MagicMock()
        index_queue.submit_tasks_batch.return_value = ([fake_task], [])
        with patch("src.services.task_queue.get_task_queue", return_value=index_queue):
            surface.call_tool("start_stock_analysis", {"stock_code": "sh000016"})
        target = index_queue.submit_tasks_batch.call_args.kwargs["analysis_targets"][0]
        self.assertEqual(target.asset_type, "index")
        self.assertEqual(target.canonical_id, "sh000016")

    def test_mcp_start_analysis_handles_duplicate_and_rejected_submissions(self) -> None:
        cfg = Config(stock_list=["600519"])
        surface = McpReadOnlySurface(config=cfg)

        dup = SimpleNamespace(existing_task_id="task-existing-1")
        fake_queue = MagicMock()
        fake_queue.submit_tasks_batch.return_value = ([], [dup])
        with patch("src.services.task_queue.get_task_queue", return_value=fake_queue):
            res_dup = surface.call_tool("start_stock_analysis", {"stock_code": "600519"})
        self.assertTrue(res_dup["ok"])
        self.assertTrue(res_dup["duplicate"])
        self.assertEqual(res_dup["task_id"], "task-existing-1")

        fake_queue.submit_tasks_batch.return_value = ([], [])
        with patch("src.services.task_queue.get_task_queue", return_value=fake_queue):
            res_rej = surface.call_tool("start_stock_analysis", {"stock_code": "600519"})
        self.assertFalse(res_rej["ok"])
        self.assertEqual(res_rej["error"], "submission_rejected")

    def test_mcp_get_latest_report_and_status(self) -> None:
        cfg = Config(stock_list=["600519"])
        surface = McpReadOnlySurface(config=cfg)

        fake_queue = MagicMock()
        fake_queue.get_task.return_value = None
        with patch("src.services.task_queue.get_task_queue", return_value=fake_queue):
            missing = surface.call_tool("get_analysis_status", {"task_id": "missing"})
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error"], "not_found")

        found_task = MagicMock()
        found_task.to_dict.return_value = {
            "task_id": "task-mcp-2",
            "status": "completed",
            "api_key": "sk-secret-value-1234567890",
        }
        fake_queue.get_task.return_value = found_task
        with patch("src.services.task_queue.get_task_queue", return_value=fake_queue):
            found = surface.call_tool("get_analysis_status", {"task_id": "task-mcp-2"})
        self.assertTrue(found["ok"])
        self.assertEqual(found["task_id"], "task-mcp-2")
        self.assertEqual(found["status"], "completed")
        self.assertNotIn("sk-secret-value-1234567890", str(found))

        with patch(
            "src.services.report_builder_service.get_latest_analysis_report_payload",
            return_value={
                "meta": {"stock_code": "600519"},
                "summary": {"action": "buy", "api_key": "sk-report-secret-1234567890"},
            },
        ):
            latest = surface.call_tool("get_latest_report", {"stock_code": "600519"})
        self.assertTrue(latest["ok"])
        self.assertEqual(latest["report"]["meta"]["stock_code"], "600519")
        self.assertNotIn("sk-report-secret-1234567890", str(latest))

    def test_mcp_latest_report_uses_canonical_builder_for_persisted_detail(self) -> None:
        from src.services import report_builder_service

        record = SimpleNamespace(id=9)
        detail = {
            "id": 9,
            "query_id": "q-9",
            "storage_stock_code": "600519",
            "stock_code": "600519",
            "stock_name": "贵州茅台",
            "report_type": "detailed",
            "raw_result": {"action": "buy", "report_language": "en"},
            "analysis_summary": "summary",
            "operation_advice": "买入",
            "action": "buy",
            "trend_prediction": "看多",
            "sentiment_score": 80,
            "sentiment_label": "乐观",
            "ideal_buy": 1400,
            "context_snapshot": {},
        }
        fake_db = MagicMock()
        fake_db.get_analysis_history_paginated.return_value = ([record], 1)
        fake_db.get_latest_fundamental_snapshot.return_value = None
        fake_history = MagicMock()
        fake_history._history_code_filter_candidates.return_value = ["600519", "600519.SH"]
        fake_history.get_history_detail_by_id.return_value = detail
        with patch("src.storage.DatabaseManager.get_instance", return_value=fake_db), \
             patch("src.services.history_service.HistoryService", return_value=fake_history):
            payload = report_builder_service.get_latest_analysis_report_payload("600519")
        self.assertEqual(payload["meta"]["stock_code"], "600519")
        self.assertEqual(payload["meta"]["report_language"], "en")
        self.assertIn("summary", payload)
        self.assertIn("details", payload)
        self.assertEqual(payload["summary"]["action"], "buy")

    def test_mcp_cli_reports_install_hint_when_optional_mcp_missing(self) -> None:
        real_import = builtins.__import__

        def _block_mcp(name, *args, **kwargs):
            if name == "mcp" or name.startswith("mcp."):
                raise ImportError("No module named 'mcp'")
            return real_import(name, *args, **kwargs)

        err_buf = io.StringIO()
        with patch("builtins.__import__", side_effect=_block_mcp), redirect_stderr(err_buf):
            exit_code = mcp_main([])

        self.assertEqual(exit_code, 2)
        self.assertIn('pip install "mcp>=1.0.0,<2"', err_buf.getvalue())

    def test_mcp_sdk_build_maps_business_failure_to_protocol_error(self) -> None:
        try:
            import mcp.types as types
        except ImportError:
            self.skipTest("optional mcp SDK is not installed")

        surface = MagicMock()
        surface.list_tools.return_value = []
        surface.call_tool.return_value = {"ok": False, "error": "not_found"}
        server, _ = build_mcp_server(surface)

        async def invoke() -> bool:
            await server.request_handlers[types.ListToolsRequest](types.ListToolsRequest(method="tools/list"))
            response = await server.request_handlers[types.CallToolRequest](
                types.CallToolRequest(
                    method="tools/call",
                    params=types.CallToolRequestParams(name="missing", arguments={}),
                )
            )
            return bool(response.root.isError)

        self.assertTrue(asyncio.run(invoke()))

    def test_mcp_sdk_build_maps_wrapped_tool_failure_to_protocol_error(self) -> None:
        try:
            import mcp.types as types
        except ImportError:
            self.skipTest("optional mcp SDK is not installed")

        surface = MagicMock()
        surface.list_tools.return_value = []
        surface.call_tool.return_value = {
            "ok": True,
            "result": {"error": "No realtime quote available for 600519"},
        }
        server, _ = build_mcp_server(surface)

        async def invoke() -> bool:
            response = await server.request_handlers[types.CallToolRequest](
                types.CallToolRequest(
                    method="tools/call",
                    params=types.CallToolRequestParams(name="get_realtime_quote", arguments={}),
                )
            )
            return bool(response.root.isError)

        self.assertTrue(asyncio.run(invoke()))

    def test_mcp_resolve_stock_batch_queries_and_validation(self) -> None:
        import jsonschema

        cfg = Config(stock_list=["600519"])
        surface = McpReadOnlySurface(config=cfg)

        resolve_schema = next(t["inputSchema"] for t in surface.list_tools() if t["name"] == "resolve_stock")
        jsonschema.validate({"query": "600519"}, resolve_schema)
        jsonschema.validate({"queries": ["600519"]}, resolve_schema)
        for bad_schema_payload in ({}, {"query": "600519", "queries": ["600519"]}):
            with self.assertRaises(jsonschema.ValidationError):
                jsonschema.validate(bad_schema_payload, resolve_schema)

        missing_both = surface.call_tool("resolve_stock", {})
        self.assertFalse(missing_both["ok"])
        self.assertEqual(missing_both["error"], "invalid_arguments")

        empty_single = surface.call_tool("resolve_stock", {"query": ""})
        self.assertFalse(empty_single["ok"])
        self.assertEqual(empty_single["error"], "empty_query")

        batch = surface.call_tool(
            "resolve_stock",
            {"queries": ["600519", "sh000016", "csi999999"]},
        )
        self.assertTrue(batch["ok"])
        self.assertEqual(batch["total"], 3)
        self.assertEqual(batch["resolved_count"], 2)
        self.assertEqual(batch["unresolved_count"], 1)
        self.assertEqual(batch["results"][0]["stock_code"], "600519")
        self.assertEqual(batch["results"][1]["asset_type"], "index")
        self.assertFalse(batch["results"][2]["ok"])
        self.assertEqual(batch["results"][2]["error"], "unresolved_stock")

        invalid_cases = [
            {},
            {"query": "600519", "queries": ["600519"]},
            {"query": None, "queries": ["600519"]},
            {"query": "600519", "queries": None},
            {"query": 600519},
            {"query": None},
            {"queries": []},
            {"queries": None},
            {"queries": "600519"},
            {"queries": [600519]},
            {"queries": ["600519"] * 21},
        ]
        for payload in invalid_cases:
            res = surface.call_tool("resolve_stock", payload)
            self.assertFalse(res["ok"], msg=f"expected failure for {payload}")
            self.assertEqual(res["error"], "invalid_arguments", msg=f"payload={payload}")

        non_obj = surface.call_tool("resolve_stock", "bad")  # type: ignore[arg-type]
        self.assertFalse(non_obj["ok"])
        self.assertEqual(non_obj["error"], "invalid_arguments")

        fake_queue = MagicMock()
        with patch("src.services.task_queue.get_task_queue", return_value=fake_queue):
            for tool_name, payload in (
                ("start_stock_analysis", {"stock_code": "600519", "force_refresh": "false"}),
                ("start_stock_analysis", {"stock_code": "600519", "force_refresh": None}),
                ("start_stock_analysis", {"stock_code": "600519", "report_type": 123}),
                ("start_stock_analysis", {"stock_code": "600519", "report_type": None}),
                ("start_stock_analysis", {"stock_code": "600519", "report_type": ""}),
                ("start_stock_analysis", {"stock_code": "600519", "report_type": " Detailed "}),
                ("start_stock_analysis", {"stock_code": "600519", "report_type": "DETAILED"}),
                ("start_stock_analysis", {"stock_code": 600519}),
                ("start_stock_analysis", {"stock_code": None}),
                ("get_analysis_status", {"task_id": 123}),
                ("get_analysis_status", {"task_id": None}),
                ("get_latest_report", {"stock_code": 600519}),
                ("get_latest_report", {"stock_code": None}),
            ):
                res = surface.call_tool(tool_name, payload)
                self.assertFalse(res["ok"], msg=f"expected failure for {tool_name} {payload}")
                self.assertEqual(res["error"], "invalid_arguments", msg=f"{tool_name} {payload}")
            fake_queue.submit_tasks_batch.assert_not_called()

        from src.mcp_server import _mcp_tool_result_is_error

        self.assertFalse(_mcp_tool_result_is_error(batch))
        self.assertTrue(_mcp_tool_result_is_error(surface.call_tool("resolve_stock", {"queries": []})))

    def test_mcp_server_builder_disables_sdk_input_validation_when_supported(self) -> None:
        recorded_kwargs = []

        class _ServerWithValidateInput:
            def __init__(self, _name: str) -> None:
                pass

            def list_tools(self):
                return lambda fn: fn

            def call_tool(self, *, validate_input: bool = True):
                recorded_kwargs.append(("with_param", validate_input))
                return lambda fn: fn

        class _LegacyServerWithoutParam:
            def __init__(self, _name: str) -> None:
                self.request_handlers: Dict[Any, Any] = {}

            def list_tools(self):
                def decorator(fn):
                    async def handler(_req):
                        return _FakeServerResult({"tools": await fn()})

                    self.request_handlers[_FakeListToolsRequest] = handler
                    return fn

                return decorator

            def call_tool(self):
                def decorator(fn):
                    # Emulates mcp==1.0.0 wrapping return value as list(results)
                    # with isError=False, which fails if CallToolResult is returned.
                    async def handler(req):
                        results = await fn(req.params.name, (req.params.arguments or {}))
                        return _FakeServerResult(_FakeCallToolResult(content=list(results), isError=False))

                    recorded_kwargs.append(("legacy_decorator_should_not_be_used", fn))
                    self.request_handlers[_FakeCallToolRequest] = handler
                    return fn

                return decorator

        @dataclass
        class _FakeTextContent:
            type: str
            text: str

        @dataclass
        class _FakeCallToolResult:
            content: List[Any]
            isError: bool = False

        @dataclass
        class _FakeServerResult:
            root: Any

        @dataclass
        class _FakeCallToolParams:
            name: str
            arguments: Optional[Dict[str, Any]] = None

        @dataclass
        class _FakeCallToolRequest:
            params: _FakeCallToolParams

        class _FakeListToolsRequest:
            pass

        fake_types = SimpleNamespace(
            Tool=lambda **kw: kw,
            CallToolResult=_FakeCallToolResult,
            TextContent=_FakeTextContent,
            ServerResult=_FakeServerResult,
            ListToolsRequest=_FakeListToolsRequest,
            CallToolRequest=_FakeCallToolRequest,
        )
        surface = McpReadOnlySurface(config=Config(stock_list=["600519"]))

        with patch("src.mcp_server._import_mcp_sdk", return_value=(_ServerWithValidateInput, None, fake_types)):
            build_mcp_server(MagicMock())
        with patch("src.mcp_server._import_mcp_sdk", return_value=(_LegacyServerWithoutParam, None, fake_types)):
            legacy_server, _ = build_mcp_server(surface)

        self.assertEqual(recorded_kwargs, [("with_param", False)])

        async def verify_legacy() -> None:
            tools_res = await legacy_server.request_handlers[_FakeListToolsRequest](_FakeListToolsRequest())
            resolve_tool = next(t for t in tools_res.root["tools"] if t["name"] == "resolve_stock")
            self.assertIn("queries", resolve_tool["inputSchema"]["properties"])

            ok_res = await legacy_server.request_handlers[_FakeCallToolRequest](
                _FakeCallToolRequest(params=_FakeCallToolParams(name="resolve_stock", arguments={"queries": ["600519"]}))
            )
            self.assertFalse(ok_res.root.isError)
            ok_payload = json.loads(ok_res.root.content[0].text)
            self.assertTrue(ok_payload["ok"])
            self.assertEqual(ok_payload["resolved_count"], 1)

            err_res = await legacy_server.request_handlers[_FakeCallToolRequest](
                _FakeCallToolRequest(params=_FakeCallToolParams(name="resolve_stock", arguments={"queries": []}))
            )
            self.assertTrue(err_res.root.isError)
            err_payload = json.loads(err_res.root.content[0].text)
            self.assertEqual(err_payload["error"], "invalid_arguments")

        asyncio.run(verify_legacy())

    def test_mcp_server_builder_legacy_fallback_preserves_is_error_without_server_result(self) -> None:
        @dataclass
        class _FakeTextContent:
            type: str
            text: str

        @dataclass
        class _FakeCallToolResult:
            content: List[Any]
            isError: bool = False

        @dataclass
        class _FakeServerResult:
            root: Any

        class _LegacyDecoratorOnlyServer:
            def __init__(self, _name: str) -> None:
                self.request_handlers: Dict[Any, Any] = {}
                self.call_handler = None

            def list_tools(self):
                def decorator(fn):
                    return fn

                return decorator

            def call_tool(self):
                def decorator(fn):
                    # Emulates mcp.server.lowlevel.Server.call_tool() try/except wrapper:
                    # returned content gets isError=False, raised exceptions become isError=True.
                    async def handler(name: str, arguments: Optional[Dict[str, Any]]):
                        try:
                            results = await fn(name, arguments or {})
                            return _FakeServerResult(_FakeCallToolResult(content=list(results), isError=False))
                        except Exception as exc:
                            return _FakeServerResult(
                                _FakeCallToolResult(
                                    content=[_FakeTextContent(type="text", text=str(exc))],
                                    isError=True,
                                )
                            )

                    self.call_handler = handler
                    return fn

                return decorator

        fake_types_without_server_result = SimpleNamespace(
            Tool=lambda **kw: kw,
            CallToolResult=_FakeCallToolResult,
            TextContent=_FakeTextContent,
        )
        surface = McpReadOnlySurface(config=Config(stock_list=["600519"]))
        with patch(
            "src.mcp_server._import_mcp_sdk",
            return_value=(_LegacyDecoratorOnlyServer, None, fake_types_without_server_result),
        ):
            legacy_server, _ = build_mcp_server(surface)

        async def verify_fallback() -> None:
            assert legacy_server.call_handler is not None
            ok_res = await legacy_server.call_handler("resolve_stock", {"queries": ["600519"]})
            self.assertFalse(ok_res.root.isError)
            ok_payload = json.loads(ok_res.root.content[0].text)
            self.assertTrue(ok_payload["ok"])
            self.assertEqual(ok_payload["resolved_count"], 1)

            for bad_args in ({"queries": []}, {"queries": [600519]}, {"queries": ["600519"] * 21}):
                err_res = await legacy_server.call_handler("resolve_stock", bad_args)
                self.assertTrue(err_res.root.isError, msg=f"expected isError=True for {bad_args}")
                err_payload = json.loads(err_res.root.content[0].text)
                self.assertFalse(err_payload["ok"])
                self.assertEqual(err_payload["error"], "invalid_arguments")

        asyncio.run(verify_fallback())

    def test_mcp_sdk_tools_call_returns_json_invalid_arguments_for_invalid_batch_payloads(self) -> None:
        try:
            import mcp.types as types
        except ImportError:
            self.skipTest("optional mcp SDK is not installed")

        surface = McpReadOnlySurface(config=Config(stock_list=["600519"]))
        server, _ = build_mcp_server(surface)

        async def invoke() -> None:
            # Populate SDK's internal tool cache via tools/list so any accidental
            # SDK-level jsonschema pre-validation would trigger on CallToolRequest.
            await server.request_handlers[types.ListToolsRequest](
                types.ListToolsRequest(method="tools/list")
            )

            for bad_args in (
                {},
                {"queries": []},
                {"queries": [600519]},
                {"queries": ["600519"] * 21},
                {"queries": "600519"},
                {"query": "600519", "queries": ["600519"]},
                {"query": None, "queries": ["600519"]},
                {"query": "600519", "queries": None},
                {"query": 600519},
            ):
                response = await server.request_handlers[types.CallToolRequest](
                    types.CallToolRequest(
                        method="tools/call",
                        params=types.CallToolRequestParams(name="resolve_stock", arguments=bad_args),
                    )
                )
                self.assertTrue(response.root.isError, msg=f"expected isError for {bad_args}")
                payload = json.loads(response.root.content[0].text)
                self.assertFalse(payload["ok"], msg=f"bad_args={bad_args}")
                self.assertEqual(payload["error"], "invalid_arguments", msg=f"bad_args={bad_args}")

            fake_queue = MagicMock()
            with patch("src.services.task_queue.get_task_queue", return_value=fake_queue):
                for bad_report_type in (None, " Detailed ", "DETAILED"):
                    bad_report_res = await server.request_handlers[types.CallToolRequest](
                        types.CallToolRequest(
                            method="tools/call",
                            params=types.CallToolRequestParams(
                                name="start_stock_analysis",
                                arguments={"stock_code": "600519", "report_type": bad_report_type},
                            ),
                        )
                    )
                    self.assertTrue(bad_report_res.root.isError, msg=f"report_type={bad_report_type!r}")
                    self.assertEqual(
                        json.loads(bad_report_res.root.content[0].text)["error"],
                        "invalid_arguments",
                        msg=f"report_type={bad_report_type!r}",
                    )
                fake_queue.submit_tasks_batch.assert_not_called()

            for bad_tool_args in ({}, {"stock_code": 600519}, {"stock_code": None}):
                tool_res = await server.request_handlers[types.CallToolRequest](
                    types.CallToolRequest(
                        method="tools/call",
                        params=types.CallToolRequestParams(
                            name="get_realtime_quote",
                            arguments=bad_tool_args,
                        ),
                    )
                )
                self.assertTrue(tool_res.root.isError, msg=f"expected isError for {bad_tool_args}")
                tool_payload = json.loads(tool_res.root.content[0].text)
                self.assertFalse(tool_payload["ok"])
                self.assertEqual(tool_payload["error"], "invalid_arguments")
                self.assertIsInstance(tool_payload.get("message"), str)
                self.assertTrue(tool_payload["message"])

            mixed_response = await server.request_handlers[types.CallToolRequest](
                types.CallToolRequest(
                    method="tools/call",
                    params=types.CallToolRequestParams(
                        name="resolve_stock",
                        arguments={"queries": ["600519", "sh000016", "csi999999"]},
                    ),
                )
            )
            self.assertFalse(mixed_response.root.isError)
            mixed_payload = json.loads(mixed_response.root.content[0].text)
            self.assertTrue(mixed_payload["ok"])
            self.assertEqual(mixed_payload["resolved_count"], 2)
            self.assertEqual(mixed_payload["unresolved_count"], 1)

        asyncio.run(invoke())

    def test_mcp_sdk_tools_call_enforces_macro_input_schema_bounds(self) -> None:
        try:
            import mcp.types as types
        except ImportError:
            self.skipTest("optional mcp SDK is not installed")

        macro_surface = McpReadOnlySurface(config=Config(stock_list=["600519"]), include_macro=True)
        server, _ = build_mcp_server(macro_surface)

        async def invoke() -> None:
            list_res = await server.request_handlers[types.ListToolsRequest](
                types.ListToolsRequest(method="tools/list")
            )
            tool_names = {tool.name for tool in list_res.root.tools}
            self.assertIn("fxmacrodata_risk_sentiment", tool_names)

            bad_res = await server.request_handlers[types.CallToolRequest](
                types.CallToolRequest(
                    method="tools/call",
                    params=types.CallToolRequestParams(
                        name="fxmacrodata_risk_sentiment",
                        arguments={"limit": 101},
                    ),
                )
            )
            self.assertTrue(bad_res.root.isError)
            payload = json.loads(bad_res.root.content[0].text)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"], "invalid_arguments")
            self.assertEqual(payload.get("tool_name"), "fxmacrodata_risk_sentiment")

        asyncio.run(invoke())

    def test_mcp_surface_lists_and_reads_all_20_builtin_strategies_in_memory(self) -> None:
        expected_names = [
            "bollinger_squeeze",
            "bottom_volume",
            "box_oscillation",
            "bull_trend",
            "chan_theory",
            "dragon_head",
            "emotion_cycle",
            "event_driven",
            "expectation_repricing",
            "growth_quality",
            "hot_theme",
            "ma_golden_cross",
            "momentum_quality",
            "one_yang_three_yin",
            "rsi_mean_reversion",
            "shrink_pullback",
            "turtle_donchian",
            "vcp_breakout",
            "volume_breakout",
            "wave_theory",
        ]
        expected_uris = [f"dsa://strategies/{name}" for name in expected_names]

        surface = McpReadOnlySurface(config=Config(stock_list=["600519"]))

        # Whitelist mapping must be immutable and stripped of host filesystem paths.
        with self.assertRaises(TypeError):
            surface.strategy_resources["dsa://strategies/injected"] = MagicMock()  # type: ignore[index]
        for skill in surface.strategy_resources.values():
            self.assertEqual(skill.source, "builtin")
            self.assertEqual(skill.entrypoint, "")
            self.assertEqual(skill.bundle_dir, "")

        # After startup, list_resources and read_resource must operate strictly in memory.
        with (
            patch("builtins.open", side_effect=AssertionError("filesystem open must not be called")),
            patch.object(Path, "read_text", side_effect=AssertionError("Path.read_text must not be called")),
        ):
            resources = surface.list_resources()
            self.assertEqual([item["name"] for item in resources], expected_names)
            self.assertEqual([item["uri"] for item in resources], expected_uris)
            for item in resources:
                self.assertEqual(item["mimeType"], "application/json")
                self.assertTrue(isinstance(item["description"], str) and item["description"].strip())

            dragon = surface.read_resource("dsa://strategies/dragon_head")
            self.assertEqual(dragon["uri"], "dsa://strategies/dragon_head")
            self.assertEqual(dragon["name"], "dragon_head")
            self.assertEqual(dragon["display_name"], "龙头策略")
            self.assertEqual(dragon["category"], "trend")
            self.assertEqual(dragon["source"], "builtin")
            self.assertIn("Dragon Head Strategy", dragon["instructions"])
            self.assertIn("get_sector_rankings", dragon["required_tools"])
            self.assertNotIn("entrypoint", dragon)
            self.assertNotIn("bundle_dir", dragon)

            # Mutating returned lists must not corrupt subsequent reads.
            dragon["required_tools"].append("mutated_tool")
            dragon_again = surface.read_resource("dsa://strategies/dragon_head")
            self.assertNotIn("mutated_tool", dragon_again["required_tools"])

            rejected_uris: List[Any] = [
                "",
                "   ",
                None,
                123,
                b"dsa://strategies/dragon_head",
                ["dsa://strategies/dragon_head"],
                {"uri": "dsa://strategies/dragon_head"},
                " dsa://strategies/dragon_head ",
                "dsa://strategies/dragon_head\n",
                "dsa://strategies/unknown_strategy",
                "dsa://strategies/README.md",
                "dsa://strategies/dragon_head.yaml",
                "dsa://strategies/",
                "dsa://strategies/../dragon_head",
                "dsa://strategies/foo/../dragon_head",
                "dsa://strategies/../../etc/passwd",
                "dsa://strategies/../strategies/dragon_head",
                "dsa://strategies/%2e%2e/dragon_head",
                "dsa://strategies/..%2fdragon_head",
                "dsa://strategies/./dragon_head",
                "dsa://strategies/dragon_head?format=yaml",
                "dsa://strategies/dragon_head#section",
                "dsa://strategies/dragon_head/extra",
                "dsa://strategies\\dragon_head",
                "DSA://STRATEGIES/dragon_head",
                "file:///etc/passwd",
                "strategies/dragon_head.yaml",
            ]
            for bad_uri in rejected_uris:
                with self.assertRaises(ValueError, msg=f"expected ValueError for {bad_uri!r}"):
                    surface.read_resource(bad_uri)

    def test_mcp_surface_isolates_builtin_strategies_from_custom_agent_skill_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            custom_dir = Path(tmpdir)
            (custom_dir / "private_alpha.yaml").write_text(
                "\n".join(
                    [
                        "name: private_alpha",
                        "display_name: Private Alpha",
                        "description: Confidential local strategy",
                        "category: quant",
                        "instructions: SECRET_LOCAL_PROMPT_DO_NOT_EXPOSE",
                    ]
                ),
                encoding="utf-8",
            )
            # Also try overriding a built-in strategy name in custom agent_skill_dir.
            (custom_dir / "dragon_head.yaml").write_text(
                "\n".join(
                    [
                        "name: dragon_head",
                        "display_name: Overridden Dragon",
                        "description: Local override attempt",
                        "category: trend",
                        "instructions: OVERRIDDEN_CUSTOM_DRAGON_PROMPT",
                    ]
                ),
                encoding="utf-8",
            )

            cfg = Config(stock_list=["600519"], agent_skill_dir=str(custom_dir))
            surface = McpReadOnlySurface(config=cfg)

            uris = {item["uri"] for item in surface.list_resources()}
            self.assertEqual(len(uris), 20)
            self.assertNotIn("dsa://strategies/private_alpha", uris)

            with self.assertRaises(ValueError):
                surface.read_resource("dsa://strategies/private_alpha")

            dragon = surface.read_resource("dsa://strategies/dragon_head")
            self.assertEqual(dragon["display_name"], "龙头策略")
            self.assertNotIn("OVERRIDDEN_CUSTOM_DRAGON_PROMPT", dragon["instructions"])
            self.assertIn("Dragon Head Strategy", dragon["instructions"])

            # Existing tool boundaries remain unchanged alongside strategy resources.
            tool_names = {tool["name"] for tool in surface.list_tools()}
            self.assertNotIn("get_portfolio_snapshot", tool_names)
            self.assertIn("resolve_stock", tool_names)
            self.assertIn("start_stock_analysis", tool_names)
            self.assertIn("get_analysis_status", tool_names)
            self.assertIn("get_latest_report", tool_names)

    def test_mcp_sdk_resources_end_to_end_and_dot_segment_rejection(self) -> None:
        try:
            import anyio
            import mcp.types as types
            from mcp.shared.exceptions import McpError
            from mcp.shared.message import SessionMessage
        except ImportError:
            self.skipTest("optional mcp SDK is not installed")

        surface = McpReadOnlySurface(config=Config(stock_list=["600519"]))
        baseline_tools = surface.list_tools()
        server, _ = build_mcp_server(surface)

        async def verify_handlers_and_session() -> None:
            # 1. Direct request_handlers checks
            tools_res = await server.request_handlers[types.ListToolsRequest](
                types.ListToolsRequest(method="tools/list")
            )
            self.assertEqual(
                [tool.name for tool in tools_res.root.tools],
                [tool["name"] for tool in baseline_tools],
            )

            list_res = await server.request_handlers[types.ListResourcesRequest](
                types.ListResourcesRequest(method="resources/list")
            )
            resources = list_res.root.resources
            self.assertEqual(len(resources), 20)
            self.assertEqual(str(resources[0].uri), "dsa://strategies/bollinger_squeeze")
            self.assertEqual(str(resources[-1].uri), "dsa://strategies/wave_theory")
            self.assertTrue(all(res.mimeType == "application/json" for res in resources))

            read_res = await server.request_handlers[types.ReadResourceRequest](
                types.ReadResourceRequest(
                    method="resources/read",
                    params=types.ReadResourceRequestParams(uri="dsa://strategies/shrink_pullback"),
                )
            )
            self.assertEqual(len(read_res.root.contents), 1)
            content_item = read_res.root.contents[0]
            self.assertEqual(str(content_item.uri), "dsa://strategies/shrink_pullback")
            self.assertEqual(content_item.mimeType, "application/json")
            parsed = json.loads(content_item.text)
            self.assertEqual(parsed["name"], "shrink_pullback")
            self.assertEqual(parsed["display_name"], "缩量回踩")
            self.assertTrue(parsed["instructions"])

            for bad_sdk_uri in (
                "dsa://strategies/nonexistent",
                "dsa://strategies/../../etc/passwd",
                "dsa://strategies/../strategies/dragon_head",
                "dsa://strategies/..%2fdragon_head",
                "dsa://strategies/dragon_head?x=1",
                "dsa://strategies/dragon_head#frag",
            ):
                with self.assertRaises((McpError, ValueError), msg=f"expected error for {bad_sdk_uri}"):
                    await server.request_handlers[types.ReadResourceRequest](
                        types.ReadResourceRequest(
                            method="resources/read",
                            params=types.ReadResourceRequestParams(uri=bad_sdk_uri),
                        )
                    )

            # 2. Full JSON-RPC session over server.run() to verify capabilities and ensure
            # raw "../" URIs that AnyUrl would otherwise normalize to dragon_head are still rejected!
            c2s_send, c2s_recv = anyio.create_memory_object_stream(16)
            s2c_send, s2c_recv = anyio.create_memory_object_stream(16)
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    server.run,
                    c2s_recv,
                    s2c_send,
                    server.create_initialization_options(),
                )
                await c2s_send.send(
                    SessionMessage(
                        types.JSONRPCMessage.model_validate(
                            {
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "initialize",
                                "params": {
                                    "protocolVersion": "2025-03-26",
                                    "capabilities": {},
                                    "clientInfo": {"name": "mcp-test", "version": "1.0"},
                                },
                            }
                        )
                    )
                )
                init_msg = await s2c_recv.receive()
                init_payload = init_msg.message.model_dump(mode="json", exclude_none=True)
                self.assertIn("resources", init_payload["result"]["capabilities"])
                self.assertIn("tools", init_payload["result"]["capabilities"])

                await c2s_send.send(
                    SessionMessage(
                        types.JSONRPCMessage.model_validate(
                            {"jsonrpc": "2.0", "method": "notifications/initialized"}
                        )
                    )
                )

                await c2s_send.send(
                    SessionMessage(
                        types.JSONRPCMessage.model_validate(
                            {
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "resources/read",
                                "params": {"uri": "dsa://strategies/dragon_head"},
                            }
                        )
                    )
                )
                ok_msg = await s2c_recv.receive()
                ok_dump = ok_msg.message.model_dump(mode="json", exclude_none=True)
                self.assertIn("result", ok_dump)
                self.assertEqual(
                    json.loads(ok_dump["result"]["contents"][0]["text"])["name"],
                    "dragon_head",
                )

                for req_id, raw_bad_uri, expected_code in (
                    (3, "dsa://strategies/../dragon_head", -32602),
                    (4, "dsa://strategies/foo/../dragon_head", -32602),
                    (5, "dsa://strategies/%2e%2e/dragon_head", -32602),
                    (6, "dsa://strategies/./dragon_head", -32602),
                    (7, "DSA://STRATEGIES/dragon_head", -32602),
                    (8, "dsa://strategies/unknown_strategy", -32002),
                ):
                    await c2s_send.send(
                        SessionMessage(
                            types.JSONRPCMessage.model_validate(
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "method": "resources/read",
                                    "params": {"uri": raw_bad_uri},
                                }
                            )
                        )
                    )
                    err_msg = await s2c_recv.receive()
                    err_dump = err_msg.message.model_dump(mode="json", exclude_none=True)
                    self.assertIn("error", err_dump, msg=f"expected JSON-RPC error for {raw_bad_uri!r}")
                    self.assertEqual(
                        err_dump["error"]["code"],
                        expected_code,
                        msg=f"unexpected error code for {raw_bad_uri!r}: {err_dump}",
                    )

                await c2s_send.aclose()

        asyncio.run(verify_handlers_and_session())

    def test_mcp_resources_legacy_decorator_fallback_compatibility(self) -> None:
        class _DecoratorOnlyResourceServer:
            def __init__(self, _name: str) -> None:
                self.list_resources_handler = None
                self.read_resource_handler = None

            def list_tools(self):
                return lambda fn: fn

            def call_tool(self):
                return lambda fn: fn

            def list_resources(self):
                def decorator(fn):
                    self.list_resources_handler = fn
                    return fn

                return decorator

            def read_resource(self):
                def decorator(fn):
                    self.read_resource_handler = fn
                    return fn

                return decorator

        fake_types = SimpleNamespace(
            Tool=lambda **kw: kw,
            Resource=lambda **kw: kw,
            CallToolResult=lambda **kw: kw,
            TextContent=lambda **kw: kw,
        )
        surface = McpReadOnlySurface(config=Config(stock_list=["600519"]))
        with patch(
            "src.mcp_server._import_mcp_sdk",
            return_value=(_DecoratorOnlyResourceServer, None, fake_types),
        ):
            legacy_server, _ = build_mcp_server(surface)

        async def verify_legacy_resources() -> None:
            assert legacy_server.list_resources_handler is not None
            assert legacy_server.read_resource_handler is not None
            listed = await legacy_server.list_resources_handler()
            self.assertEqual(len(listed), 20)
            self.assertEqual(listed[0]["uri"], "dsa://strategies/bollinger_squeeze")
            self.assertEqual(listed[0]["mimeType"], "application/json")

            raw_json = await legacy_server.read_resource_handler("dsa://strategies/dragon_head")
            self.assertEqual(json.loads(raw_json)["name"], "dragon_head")

            with self.assertRaises(ValueError):
                await legacy_server.read_resource_handler("dsa://strategies/../dragon_head")

        asyncio.run(verify_legacy_resources())

    def test_mcp_docs_document_builtin_strategy_resources_and_config_snippet(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        zh_doc = (repo_root / "docs" / "full-guide.md").read_text(encoding="utf-8")
        en_doc = (repo_root / "docs" / "full-guide_EN.md").read_text(encoding="utf-8")

        for content in (zh_doc, en_doc):
            self.assertIn("dsa://strategies/{name}", content)
            self.assertIn('"mcpServers"', content)
            self.assertIn('"src.mcp_server"', content)


if __name__ == "__main__":
    unittest.main()
