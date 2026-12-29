# -*- coding: utf-8 -*-
"""Read-only MCP stdio server over DSA's internal ``ToolSurface``.

Optional dependency: install ``mcp>=1.0.0,<2`` and run::

    python -m src.mcp_server
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import logging
import os
import sys
from contextlib import redirect_stdout
from dataclasses import replace
from importlib.metadata import PackageNotFoundError, version as package_version
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from src.agent.factory import get_tool_registry
from src.agent.skills.base import Skill, SkillManager
from src.agent.tool_surface import ToolSurface
from src.agent.tools.execution import (
    ToolAccessContext,
    redact_diagnostic_value,
    redact_external_tool_result,
)
from src.config import Config, get_config

# Portfolio and write/config tools stay closed on the read-only MCP surface.
_EXCLUDED_MCP_TOOL_NAMES = frozenset({"get_portfolio_snapshot"})
_EXCLUDED_MCP_PREFIXES = ("fxmacrodata_",)
_EXCLUDED_TRADINGMCP_PREFIXES = ("tradingmcp_",)
_ALLOWED_REPORT_TYPES = frozenset({"simple", "detailed", "full", "brief"})
_MAX_RESOLVE_BATCH_SIZE = 20
_STRATEGY_URI_PREFIX = "dsa://strategies/"
_STRATEGY_RESOURCE_MIME_TYPE = "application/json"
_NONCANONICAL_RESOURCE_URI_SENTINEL = "dsa://invalid/__noncanonical_uri__"
_MCP_RESOURCE_NOT_FOUND_CODE = -32002
_MCP_INVALID_PARAMS_CODE = -32602

_ASYNC_TOOL_DESCRIPTORS: List[Dict[str, Any]] = [
    {
        "name": "resolve_stock",
        "description": (
            "Resolve one or more Chinese/English stock names, tickers, or registered indices "
            "into canonical code and asset type. Provide either 'query' or 'queries' "
            f"(up to {_MAX_RESOLVE_BATCH_SIZE} items)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Single stock name or code (e.g. '贵州茅台', '600519', 'AAPL', 'hk00700', 'sh000016').",
                },
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": _MAX_RESOLVE_BATCH_SIZE,
                    "description": f"Batch list of stock names or codes to resolve (1 to {_MAX_RESOLVE_BATCH_SIZE} items).",
                },
            },
            "oneOf": [
                {"required": ["query"]},
                {"required": ["queries"]},
            ],
        },
    },
    {
        "name": "start_stock_analysis",
        "description": "Submit an async stock/index AI analysis task (notifications disabled by default). Returns task_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "stock_code": {
                    "type": "string",
                    "description": "Stock/index code or Chinese name.",
                },
                "report_type": {
                    "type": "string",
                    "description": "Report detail level: simple, detailed, full, or brief.",
                    "enum": ["simple", "detailed", "full", "brief"],
                },
                "force_refresh": {
                    "type": "boolean",
                    "description": "Bypass analysis cache and force fresh run.",
                },
            },
            "required": ["stock_code"],
        },
    },
    {
        "name": "get_analysis_status",
        "description": "Query the status and progress of an async analysis task submitted via start_stock_analysis.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task identifier returned by start_stock_analysis.",
                }
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "get_latest_report",
        "description": "Fetch the latest persisted canonical analysis report for a stock/index from local history.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "stock_code": {
                    "type": "string",
                    "description": "Stock/index code or Chinese name.",
                }
            },
            "required": ["stock_code"],
        },
    },
]


def _redact_structured_payload(payload: Any) -> Any:
    """Redact secrets across a structured JSON-compatible payload without truncation."""
    redacted_json = redact_external_tool_result(payload)
    try:
        return json.loads(redacted_json)
    except (TypeError, ValueError):
        return redacted_json


def _mcp_tool_result_is_error(result: Any) -> bool:
    """Map both adapter and wrapped tool failures to MCP ``isError``."""
    if not isinstance(result, dict):
        return False
    if result.get("ok") is False:
        return True

    # ToolSurface deliberately wraps handler values in ``ok=True``. Several
    # existing read-only handlers signal a provider/business failure with an
    # inner ``{"error": ...}`` payload instead of raising, so the protocol
    # adapter must inspect the public result as well.
    nested_result = result.get("result")
    if isinstance(nested_result, dict):
        return nested_result.get("ok") is False or bool(nested_result.get("error"))
    return bool(result.get("error"))


def _configure_stderr_logging() -> None:
    """Route all Python logging to stderr so stdout stays dedicated to JSON-RPC."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setLevel(logging.WARNING)
    stream_handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root.addHandler(stream_handler)
    root.setLevel(logging.WARNING)


def resolve_stock_query(query: str) -> Dict[str, Any]:
    """Resolve stock/index code or Chinese name into canonical target metadata."""
    text = (query or "").strip()
    if not text:
        return {"ok": False, "error": "empty_query", "message": "query must be non-empty"}

    from src.services.name_to_code_resolver import resolve_name_to_code
    from src.services.stock_list_parser import ParseStatus, parse_analysis_target

    target = parse_analysis_target(text)
    if target.asset_type == ParseStatus.INDEX and target.canonical_id:
        return {
            "ok": True,
            "query": text,
            "stock_code": target.canonical_id,
            "canonical_id": target.canonical_id,
            "asset_type": "index",
            "stock_name": getattr(target.matched_index, "display_name", None),
        }
    if target.asset_type == ParseStatus.STOCK and target.canonical_id:
        return {
            "ok": True,
            "query": text,
            "stock_code": target.normalized_code or target.canonical_id,
            "canonical_id": target.canonical_id,
            "asset_type": "stock",
            "stock_name": None,
        }

    resolved = resolve_name_to_code(text)
    if resolved:
        resolved_target = parse_analysis_target(resolved)
        return {
            "ok": True,
            "query": text,
            "stock_code": resolved,
            "canonical_id": resolved_target.canonical_id or resolved,
            "asset_type": "index" if resolved_target.asset_type == ParseStatus.INDEX else "stock",
            "stock_name": text,
        }

    return {
        "ok": False,
        "query": text,
        "error": "unresolved_stock",
        "message": f"Could not resolve stock or index: {text}",
    }


def resolve_stock_queries(queries: Any) -> Dict[str, Any]:
    """Resolve a batch of stock/index queries while keeping per-item resolution semantics."""
    if not isinstance(queries, list) or len(queries) == 0:
        return {
            "ok": False,
            "error": "invalid_arguments",
            "message": "queries must be a non-empty list of strings",
        }
    if len(queries) > _MAX_RESOLVE_BATCH_SIZE:
        return {
            "ok": False,
            "error": "invalid_arguments",
            "message": f"queries accepts at most {_MAX_RESOLVE_BATCH_SIZE} items",
        }
    if not all(isinstance(item, str) for item in queries):
        return {
            "ok": False,
            "error": "invalid_arguments",
            "message": "each item in queries must be a string",
        }

    results = [resolve_stock_query(item) for item in queries]
    resolved_count = sum(1 for item in results if item.get("ok"))
    return {
        "ok": True,
        "results": results,
        "total": len(results),
        "resolved_count": resolved_count,
        "unresolved_count": len(results) - resolved_count,
    }


def _resolve_analysis_target(query: str, resolved: Optional[Dict[str, Any]] = None) -> Any:
    """Return the parser target used to preserve index identity in the queue."""
    from src.services.stock_list_parser import parse_analysis_target

    target = parse_analysis_target(query)
    if getattr(target, "asset_type", None) == "index":
        return target
    if resolved and resolved.get("ok"):
        return parse_analysis_target(str(resolved.get("stock_code") or query))
    return target


def _build_stock_scope_for_code(stock_code: str) -> Any:
    try:
        from src.agent.stock_scope import StockIdentity, StockScope
        from src.services.stock_list_parser import default_index_registry

        registry = default_index_registry()
        identity = StockIdentity.from_code(stock_code, registry)
        return StockScope(
            expected_stock_code=identity.stock_code,
            allowed_stock_codes={identity.stock_code},
            mode="maintain",
            strict=True,
            identities=(identity,),
        )
    except Exception:
        return None


def _validate_mcp_tool_arguments(schema: Optional[Dict[str, Any]], args: Dict[str, Any]) -> Optional[str]:
    if not isinstance(schema, dict):
        return None
    try:
        import jsonschema
    except ImportError:
        return None
    try:
        jsonschema.validate(instance=args, schema=schema)
    except jsonschema.ValidationError as exc:
        return str(getattr(exc, "message", None) or str(exc) or "Invalid tool arguments")
    except Exception:
        return None
    return None


class _InvalidResourceUriError(ValueError):
    """Raised when a resource URI is empty, malformed, or uses disallowed syntax."""


class _UnknownResourceUriError(ValueError):
    """Raised when a canonical strategy URI is not in the built-in whitelist."""


def _load_builtin_strategy_whitelist() -> Mapping[str, Skill]:
    """Load built-in strategies exclusively via SkillManager into a sorted, immutable URI map."""
    manager = SkillManager()
    manager.load_builtin_skills()
    builtin_skills = sorted(
        (
            replace(
                skill,
                core_rules=list(skill.core_rules),
                required_tools=list(skill.required_tools),
                allowed_tools=list(skill.allowed_tools),
                aliases=list(skill.aliases),
                market_regimes=list(skill.market_regimes),
                enabled=False,
                source="builtin",
                entrypoint="",
                bundle_dir="",
            )
            for skill in manager.list_skills()
            if skill.source == "builtin" and skill.name
        ),
        key=lambda item: item.name,
    )
    return MappingProxyType(
        {f"{_STRATEGY_URI_PREFIX}{skill.name}": skill for skill in builtin_skills}
    )


class McpReadOnlySurface:
    """Thin adapter exposing read-only DSA tools, built-in strategy resources, and async helpers over MCP."""

    def __init__(
        self,
        config: Optional[Config] = None,
        *,
        include_macro: bool = False,
        include_tradingmcp: bool = False,
    ) -> None:
        self._config = config or get_config()
        self._include_macro = include_macro
        self._include_tradingmcp = include_tradingmcp
        self._registry = get_tool_registry(self._config)
        self._surface = ToolSurface(self._registry)
        self._strategy_resources: Mapping[str, Skill] = _load_builtin_strategy_whitelist()

    @property
    def strategy_resources(self) -> Mapping[str, Skill]:
        """Return the immutable in-memory built-in strategy whitelist keyed by canonical URI."""
        return self._strategy_resources

    def list_resources(self) -> List[Dict[str, str]]:
        """List read-only built-in strategy resource descriptors sorted by strategy name."""
        return [
            {
                "uri": uri,
                "name": skill.name,
                "description": skill.description,
                "mimeType": _STRATEGY_RESOURCE_MIME_TYPE,
            }
            for uri, skill in self._strategy_resources.items()
        ]

    def read_resource(self, uri: Any) -> Dict[str, Any]:
        """Look up a built-in strategy strictly by exact canonical URI in the in-memory whitelist."""
        if isinstance(uri, str):
            raw_uri = uri
        elif (
            uri is not None
            and not isinstance(uri, (bytes, bytearray, dict, list, tuple, set, int, float, bool))
            and hasattr(uri, "scheme")
            and hasattr(uri, "path")
        ):
            raw_uri = str(uri)
        else:
            raise _InvalidResourceUriError("MCP strategy resource URI must be a non-empty string.")

        if raw_uri == _NONCANONICAL_RESOURCE_URI_SENTINEL:
            raise _InvalidResourceUriError("Non-canonical or traversal MCP resource URI is not allowed.")

        if (
            not raw_uri
            or not raw_uri.strip()
            or raw_uri != raw_uri.strip()
            or any(ch.isspace() for ch in raw_uri)
            or ".." in raw_uri
            or "/." in raw_uri
            or "\\" in raw_uri
            or "?" in raw_uri
            or "#" in raw_uri
            or "%" in raw_uri
        ):
            raise _InvalidResourceUriError(
                f"Invalid MCP strategy resource URI: {redact_diagnostic_value(raw_uri)}"
            )

        skill = self._strategy_resources.get(raw_uri)
        if skill is None:
            if not raw_uri.startswith(_STRATEGY_URI_PREFIX):
                raise _InvalidResourceUriError(
                    f"Unsupported MCP resource URI: {redact_diagnostic_value(raw_uri)}"
                )
            strategy_key = raw_uri[len(_STRATEGY_URI_PREFIX):]
            if not strategy_key or "/" in strategy_key:
                raise _InvalidResourceUriError(
                    f"Invalid MCP strategy resource URI: {redact_diagnostic_value(raw_uri)}"
                )
            raise _UnknownResourceUriError(
                f"Unknown built-in strategy resource: {redact_diagnostic_value(raw_uri)}"
            )

        return {
            "uri": raw_uri,
            "name": skill.name,
            "display_name": skill.display_name,
            "description": skill.description,
            "category": skill.category,
            "core_rules": list(skill.core_rules),
            "required_tools": list(skill.required_tools),
            "aliases": list(skill.aliases),
            "market_regimes": list(skill.market_regimes),
            "instructions": skill.instructions,
            "source": "builtin",
        }

    def _is_allowed_surface_tool(self, desc: Dict[str, Any]) -> bool:
        name = str(desc.get("name") or "")
        if not name or name in _EXCLUDED_MCP_TOOL_NAMES:
            return False
        if not self._include_macro and name.startswith(_EXCLUDED_MCP_PREFIXES):
            return False
        if not self._include_tradingmcp and name.startswith(_EXCLUDED_TRADINGMCP_PREFIXES):
            return False
        tool_def = self._registry.resolve(name)
        if tool_def is None or not getattr(tool_def.policy, "read_only", False):
            return False
        return True

    def list_tools(self) -> List[Dict[str, Any]]:
        descriptors = [
            desc
            for desc in self._surface.list_tools("mcp_descriptor")
            if self._is_allowed_surface_tool(desc)
        ]
        descriptors.extend(_ASYNC_TOOL_DESCRIPTORS)
        return descriptors

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if arguments is not None and not isinstance(arguments, dict):
            return {
                "ok": False,
                "error": "invalid_arguments",
                "message": "arguments must be an object",
            }
        args = dict(arguments or {})
        try:
            if name == "resolve_stock":
                return self._resolve_stock(args)
            if name == "start_stock_analysis":
                return self._start_stock_analysis(args)
            if name == "get_analysis_status":
                return self._get_analysis_status(args)
            if name == "get_latest_report":
                return self._get_latest_report(args)

            allowed_tools = {d["name"]: d for d in self.list_tools()}
            if name not in allowed_tools:
                return {
                    "ok": False,
                    "error": "tool_not_allowed",
                    "message": f"Tool '{name}' is not available on the read-only MCP surface.",
                }

            schema_error = _validate_mcp_tool_arguments(allowed_tools[name].get("inputSchema"), args)
            if schema_error is not None:
                return {
                    "ok": False,
                    "error": "invalid_arguments",
                    "message": schema_error,
                    "tool_name": name,
                }

            stock_scope = None
            if isinstance(args.get("stock_code"), str) and args["stock_code"].strip():
                resolved = resolve_stock_query(args["stock_code"])
                if resolved.get("ok"):
                    args["stock_code"] = resolved["stock_code"]
                stock_scope = _build_stock_scope_for_code(str(args["stock_code"]))

            ctx = ToolAccessContext(
                stock_scope=stock_scope,
                redact_result=True,
                audit_context={"surface": "mcp_stdio"},
            )
            result = self._surface.execute_tool(name, args, context=ctx)
            if (
                isinstance(result, dict)
                and result.get("ok") is False
                and isinstance(result.get("error"), dict)
                and result["error"].get("code") == "invalid_arguments"
            ):
                return {
                    "ok": False,
                    "error": "invalid_arguments",
                    "message": str(
                        result["error"].get("message") or f"Invalid arguments for tool '{name}'"
                    ),
                    "tool_name": name,
                }
            return result
        except Exception as exc:
            return {
                "ok": False,
                "error": "tool_execution_error",
                "message": str(redact_diagnostic_value(str(exc))),
            }

    def _resolve_stock(self, args: Dict[str, Any]) -> Dict[str, Any]:
        has_query = "query" in args
        has_queries = "queries" in args
        if has_query and has_queries:
            return {
                "ok": False,
                "error": "invalid_arguments",
                "message": "Provide either 'query' or 'queries', not both",
            }
        if has_queries:
            return resolve_stock_queries(args["queries"])
        if has_query:
            if not isinstance(args["query"], str):
                return {
                    "ok": False,
                    "error": "invalid_arguments",
                    "message": "query must be a string",
                }
            return resolve_stock_query(args["query"])
        return {
            "ok": False,
            "error": "invalid_arguments",
            "message": "Provide either 'query' or 'queries'",
        }

    def _start_stock_analysis(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if "stock_code" in args and not isinstance(args["stock_code"], str):
            return {"ok": False, "error": "invalid_arguments", "message": "stock_code must be a string"}
        raw_code = str(args.get("stock_code") or "").strip()
        if not raw_code:
            return {"ok": False, "error": "invalid_arguments", "message": "stock_code is required"}
        if "report_type" in args:
            raw_report_type = args["report_type"]
            if not isinstance(raw_report_type, str) or raw_report_type not in _ALLOWED_REPORT_TYPES:
                return {
                    "ok": False,
                    "error": "invalid_arguments",
                    "message": f"report_type must be one of {sorted(_ALLOWED_REPORT_TYPES)}",
                }
            report_type = raw_report_type
        else:
            report_type = "detailed"
        if "force_refresh" in args and not isinstance(args["force_refresh"], bool):
            return {"ok": False, "error": "invalid_arguments", "message": "force_refresh must be a boolean"}
        force_refresh = bool(args.get("force_refresh", False))
        resolved = resolve_stock_query(raw_code)
        target_code = resolved["stock_code"] if resolved.get("ok") else raw_code
        analysis_target = _resolve_analysis_target(raw_code, resolved)

        from src.services.task_queue import get_task_queue

        queue = get_task_queue()
        accepted, duplicates = queue.submit_tasks_batch(
            [target_code],
            stock_name=resolved.get("stock_name") if resolved.get("ok") else None,
            original_query=raw_code,
            query_source="mcp",
            report_type=report_type,
            force_refresh=force_refresh,
            notify=False,
            analysis_targets=[analysis_target] if getattr(analysis_target, "asset_type", None) == "index" else None,
        )
        if duplicates:
            dup = duplicates[0]
            return {
                "ok": True,
                "duplicate": True,
                "task_id": dup.existing_task_id,
                "stock_code": target_code,
                "status": "pending",
                "notify": False,
            }
        if not accepted:
            return {
                "ok": False,
                "error": "submission_rejected",
                "message": f"Analysis task for '{target_code}' was not accepted.",
            }
        task = accepted[0]
        return {
            "ok": True,
            "task_id": task.task_id,
            "stock_code": task.stock_code,
            "status": task.status.value,
            "notify": False,
        }

    def _get_analysis_status(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if "task_id" in args and not isinstance(args["task_id"], str):
            return {"ok": False, "error": "invalid_arguments", "message": "task_id must be a string"}
        task_id = str(args.get("task_id") or "").strip()
        if not task_id:
            return {"ok": False, "error": "invalid_arguments", "message": "task_id is required"}

        from src.services.task_queue import get_task_queue

        task = get_task_queue().get_task(task_id)
        if task is None:
            return {"ok": False, "error": "not_found", "message": f"Task '{task_id}' not found"}
        redacted = _redact_structured_payload(task.to_dict())
        if isinstance(redacted, dict):
            return {"ok": True, **redacted}
        return {"ok": True, "task": redacted}

    def _get_latest_report(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if "stock_code" in args and not isinstance(args["stock_code"], str):
            return {"ok": False, "error": "invalid_arguments", "message": "stock_code must be a string"}
        raw_code = str(args.get("stock_code") or "").strip()
        if not raw_code:
            return {"ok": False, "error": "invalid_arguments", "message": "stock_code is required"}
        resolved = resolve_stock_query(raw_code)
        target_code = resolved["stock_code"] if resolved.get("ok") else raw_code

        from src.services.report_builder_service import get_latest_analysis_report_payload

        payload = get_latest_analysis_report_payload(target_code)
        if payload is None:
            return {
                "ok": False,
                "error": "not_found",
                "message": f"No persisted report found for '{target_code}'",
            }
        return {"ok": True, "report": _redact_structured_payload(payload)}


def _import_mcp_sdk() -> Tuple[Any, Any, Any]:
    """Import optional ``mcp`` SDK lazily with actionable install guidance."""
    try:
        from mcp.server import Server
        from mcp.server.stdio import stdio_server
        import mcp.types as types
    except ImportError as exc:
        raise RuntimeError(
            "Optional dependency 'mcp' is required for the MCP stdio server. "
            "Install it with: pip install \"mcp>=1.0.0,<2\""
        ) from exc
    try:
        installed_version = package_version("mcp")
    except PackageNotFoundError:
        installed_version = ""
    if installed_version.split(".", 1)[0] == "2":
        raise RuntimeError(
            f"Installed MCP SDK {installed_version} is unsupported; "
            "install a 1.x release with: pip install \"mcp>=1.0.0,<2\""
        )
    return Server, stdio_server, types


def _register_call_tool(server: Any, handler: Any, types: Any) -> None:
    """Register tools/call without SDK pre-validation while preserving CallToolResult."""
    call_tool = server.call_tool
    try:
        params = inspect.signature(call_tool).parameters
    except (TypeError, ValueError):
        params = {}
    if "validate_input" in params:
        call_tool(validate_input=False)(handler)
        return

    # Legacy MCP SDKs (e.g. mcp==1.0.0) wrap the @server.call_tool() return value
    # inside CallToolResult(content=list(results), isError=False), which breaks when
    # returning a CallToolResult directly and discards isError. Bind directly to
    # request_handlers[CallToolRequest] when supported by the Server instance.
    request_handlers = getattr(server, "request_handlers", None)
    call_tool_request = getattr(types, "CallToolRequest", None)
    server_result_cls = getattr(types, "ServerResult", None)
    if isinstance(request_handlers, dict) and call_tool_request is not None and server_result_cls is not None:
        async def legacy_call_tool_handler(req: Any) -> Any:
            try:
                req_params = getattr(req, "params", None)
                tool_name = getattr(req_params, "name", "")
                arguments = getattr(req_params, "arguments", None)
                call_result = await handler(tool_name, {} if arguments is None else arguments)
                return server_result_cls(call_result)
            except Exception as exc:
                payload = json.dumps(
                    {
                        "ok": False,
                        "error": "tool_execution_error",
                        "message": str(redact_diagnostic_value(str(exc))),
                    },
                    ensure_ascii=False,
                )
                return server_result_cls(
                    types.CallToolResult(
                        content=[types.TextContent(type="text", text=payload)],
                        isError=True,
                    )
                )

        request_handlers[call_tool_request] = legacy_call_tool_handler
        return

    async def legacy_content_handler(name: str, arguments: Optional[Dict[str, Any]]) -> Any:
        call_result = await handler(name, arguments)
        content = getattr(call_result, "content", call_result)
        if getattr(call_result, "isError", False):
            error_text = ""
            if isinstance(content, list) and content:
                error_text = str(getattr(content[0], "text", "") or "")
            if not error_text:
                error_text = json.dumps(
                    {
                        "ok": False,
                        "error": "tool_execution_error",
                        "message": "Tool call returned an error result.",
                    },
                    ensure_ascii=False,
                )
            raise RuntimeError(error_text)
        return content

    call_tool()(legacy_content_handler)


def _build_mcp_resource_exception(exc: Exception, types: Any) -> Exception:
    """Map resource lookup failures to an MCP protocol error that also satisfies ValueError."""
    message = str(redact_diagnostic_value(str(exc)))
    invalid_params_code = int(getattr(types, "INVALID_PARAMS", _MCP_INVALID_PARAMS_CODE))
    code = (
        invalid_params_code
        if isinstance(exc, _InvalidResourceUriError)
        else _MCP_RESOURCE_NOT_FOUND_CODE
    )
    error_data_cls = getattr(types, "ErrorData", None)
    try:
        from mcp.shared.exceptions import McpError
    except ImportError:
        McpError = None  # type: ignore[assignment]

    if McpError is not None and error_data_cls is not None:
        class _McpStrategyResourceError(McpError, ValueError):
            def __init__(self, err_data: Any) -> None:
                McpError.__init__(self, err_data)

        return _McpStrategyResourceError(error_data_cls(code=code, message=message))
    return ValueError(message)


def _surface_allowed_resource_uris(surface: Any) -> frozenset[str]:
    list_resources_fn = getattr(surface, "list_resources", None)
    if not callable(list_resources_fn):
        return frozenset()
    try:
        items = list_resources_fn()
    except Exception:
        return frozenset()
    if not isinstance(items, list):
        return frozenset()
    return frozenset(
        item["uri"]
        for item in items
        if isinstance(item, dict) and isinstance(item.get("uri"), str)
    )


class _CanonicalResourceReadStream:
    """Prevent SDK URL parsers from normalizing dot-segment or non-canonical resource URIs into valid ones."""

    def __init__(self, inner: Any, surface: Any) -> None:
        self._inner = inner
        self._surface = surface
        self._allowed_uris: Optional[frozenset[str]] = None

    def _get_allowed_uris(self) -> frozenset[str]:
        if self._allowed_uris is None:
            self._allowed_uris = _surface_allowed_resource_uris(self._surface)
        return self._allowed_uris

    async def __aenter__(self) -> "_CanonicalResourceReadStream":
        enter = getattr(self._inner, "__aenter__", None)
        if callable(enter):
            await enter()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        exit_fn = getattr(self._inner, "__aexit__", None)
        if callable(exit_fn):
            return await exit_fn(exc_type, exc, tb)
        return False

    def __aiter__(self) -> "_CanonicalResourceReadStream":
        return self

    async def __anext__(self) -> Any:
        item = await self._inner.__anext__()
        return self._inspect(item)

    async def receive(self) -> Any:
        item = await self._inner.receive()
        return self._inspect(item)

    async def aclose(self) -> None:
        aclose_fn = getattr(self._inner, "aclose", None)
        if callable(aclose_fn):
            await aclose_fn()

    def _inspect(self, item: Any) -> Any:
        rpc_msg = getattr(item, "message", item)
        root = getattr(rpc_msg, "root", rpc_msg)
        if getattr(root, "method", None) != "resources/read":
            return item
        params = getattr(root, "params", None)
        if not isinstance(params, dict):
            return item
        raw_uri = params.get("uri")
        if not isinstance(raw_uri, str) or not raw_uri.strip():
            return item
        allowed_uris = self._get_allowed_uris()
        if raw_uri in allowed_uris:
            return item

        needs_sentinel = (
            ".." in raw_uri
            or "/." in raw_uri
            or "%" in raw_uri
            or "\\" in raw_uri
            or raw_uri != raw_uri.strip()
            or any(ch.isspace() for ch in raw_uri)
        )
        if not needs_sentinel and allowed_uris:
            try:
                from pydantic import AnyUrl

                if str(AnyUrl(raw_uri)) in allowed_uris:
                    needs_sentinel = True
            except Exception:
                pass

        if needs_sentinel:
            sanitized_params = {**params, "uri": _NONCANONICAL_RESOURCE_URI_SENTINEL}
            try:
                root.params = sanitized_params
            except Exception:
                model_copy = getattr(root, "model_copy", None)
                if callable(model_copy):
                    new_root = model_copy(update={"params": sanitized_params})
                    try:
                        rpc_msg.root = new_root
                    except Exception:
                        pass
        return item


def _register_resources(server: Any, surface: McpReadOnlySurface, types: Any) -> None:
    """Register resources/list and resources/read compatibly across mcp>=1.0.0,<2."""
    list_resources_fn = getattr(server, "list_resources", None)
    resource_cls = getattr(types, "Resource", None)
    request_handlers = getattr(server, "request_handlers", None)
    server_result_cls = getattr(types, "ServerResult", None)

    if callable(list_resources_fn) and resource_cls is not None:
        @list_resources_fn()
        async def handle_list_resources() -> List[Any]:
            return [
                resource_cls(
                    uri=desc["uri"],
                    name=desc["name"],
                    description=desc.get("description") or "",
                    mimeType=desc.get("mimeType") or _STRATEGY_RESOURCE_MIME_TYPE,
                )
                for desc in surface.list_resources()
            ]
    elif (
        isinstance(request_handlers, dict)
        and getattr(types, "ListResourcesRequest", None) is not None
        and getattr(types, "ListResourcesResult", None) is not None
        and server_result_cls is not None
        and resource_cls is not None
    ):
        async def legacy_list_resources_handler(_req: Any) -> Any:
            resources = [
                resource_cls(
                    uri=desc["uri"],
                    name=desc["name"],
                    description=desc.get("description") or "",
                    mimeType=desc.get("mimeType") or _STRATEGY_RESOURCE_MIME_TYPE,
                )
                for desc in surface.list_resources()
            ]
            return server_result_cls(types.ListResourcesResult(resources=resources))

        request_handlers[types.ListResourcesRequest] = legacy_list_resources_handler

    read_resource_request = getattr(types, "ReadResourceRequest", None)
    read_resource_result_cls = getattr(types, "ReadResourceResult", None)
    text_resource_contents_cls = getattr(types, "TextResourceContents", None)

    if (
        isinstance(request_handlers, dict)
        and read_resource_request is not None
        and read_resource_result_cls is not None
        and text_resource_contents_cls is not None
        and server_result_cls is not None
    ):
        async def handle_read_resource_request(req: Any) -> Any:
            req_params = getattr(req, "params", None)
            raw_uri = getattr(req_params, "uri", None)
            try:
                payload = await asyncio.to_thread(surface.read_resource, raw_uri)
            except Exception as exc:
                raise _build_mcp_resource_exception(exc, types) from exc
            text = json.dumps(payload, ensure_ascii=False)
            return server_result_cls(
                read_resource_result_cls(
                    contents=[
                        text_resource_contents_cls(
                            uri=payload["uri"],
                            text=text,
                            mimeType=_STRATEGY_RESOURCE_MIME_TYPE,
                        )
                    ]
                )
            )

        request_handlers[read_resource_request] = handle_read_resource_request
    elif callable(getattr(server, "read_resource", None)):
        read_resource_fn = server.read_resource
        try:
            from mcp.server.lowlevel.helper_types import ReadResourceContents
        except ImportError:
            ReadResourceContents = None  # type: ignore[assignment]

        use_helper_contents = (
            ReadResourceContents is not None
            and getattr(type(server), "__module__", "").startswith("mcp.")
        )

        @read_resource_fn()
        async def handle_read_resource_fallback(uri: Any) -> Any:
            try:
                payload = await asyncio.to_thread(surface.read_resource, uri)
            except Exception as exc:
                raise _build_mcp_resource_exception(exc, types) from exc
            text = json.dumps(payload, ensure_ascii=False)
            if use_helper_contents:
                return [ReadResourceContents(content=text, mime_type=_STRATEGY_RESOURCE_MIME_TYPE)]
            return text

    orig_run = getattr(server, "run", None)
    if callable(orig_run):
        async def guarded_run(read_stream: Any, write_stream: Any, *args: Any, **kwargs: Any) -> Any:
            return await orig_run(
                _CanonicalResourceReadStream(read_stream, surface),
                write_stream,
                *args,
                **kwargs,
            )

        try:
            setattr(server, "run", guarded_run)
        except (AttributeError, TypeError):
            pass


def build_mcp_server(surface: McpReadOnlySurface) -> Tuple[Any, Any]:
    """Build a low-level MCP Server bound to ``surface``."""
    Server, _, types = _import_mcp_sdk()
    server = Server("daily-stock-analysis")

    @server.list_tools()
    async def handle_list_tools() -> List[Any]:
        return [
            types.Tool(
                name=desc["name"],
                description=desc.get("description") or "",
                inputSchema=desc.get("inputSchema") or {"type": "object", "properties": {}},
            )
            for desc in surface.list_tools()
        ]

    async def handle_call_tool(name: str, arguments: Optional[Dict[str, Any]]) -> Any:
        result = await asyncio.to_thread(surface.call_tool, name, arguments)
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=json.dumps(result, ensure_ascii=False, default=str),
                )
            ],
            isError=_mcp_tool_result_is_error(result),
        )

    _register_call_tool(server, handle_call_tool, types)
    _register_resources(server, surface, types)

    return server, types


async def _serve_stdio_async(surface: McpReadOnlySurface) -> None:
    _, stdio_server, _ = _import_mcp_sdk()
    server, _ = build_mcp_server(surface)
    async with stdio_server() as (read_stream, write_stream):
        # stdio_server has already wrapped the underlying stdout buffer;
        # redirect text sys.stdout to stderr so stray print() calls in worker
        # threads cannot corrupt the JSON-RPC stream.
        prev_stdout = sys.stdout
        sys.stdout = sys.stderr
        try:
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )
        finally:
            sys.stdout = prev_stdout


def run_mcp_stdio_server(
    *,
    include_macro: bool = False,
    include_tradingmcp: bool = False,
) -> int:
    """Start the blocking read-only MCP stdio server."""
    os.environ.setdefault("TQDM_DISABLE", "1")
    _configure_stderr_logging()

    try:
        _import_mcp_sdk()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    with redirect_stdout(sys.stderr):
        surface = McpReadOnlySurface(
            include_macro=include_macro,
            include_tradingmcp=include_tradingmcp,
        )
    asyncio.run(_serve_stdio_async(surface))
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.mcp_server",
        description="Run Daily Stock Analysis read-only MCP stdio server (requires optional mcp>=1.0.0,<2).",
    )
    parser.add_argument(
        "--include-macro",
        action="store_true",
        help="Also expose optional fxmacrodata_* tools when available.",
    )
    parser.add_argument(
        "--include-tradingmcp",
        action="store_true",
        help="Also expose optional tradingmcp_* quantitative & backtest tools when available.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    return run_mcp_stdio_server(
        include_macro=bool(args.include_macro),
        include_tradingmcp=bool(args.include_tradingmcp),
    )


if __name__ == "__main__":
    raise SystemExit(main())
