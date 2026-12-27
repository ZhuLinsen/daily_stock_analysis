# -*- coding: utf-8 -*-
"""Shared agent-tool execution helpers.

This module is intentionally runtime-neutral.  It contains the existing
runner semantics that later Tool Surface / AgentBackend adapters can reuse
without importing the full ReAct loop.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterable, List, Optional

from src.agent.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Cooperative cancellation signal (best-effort timeouts, Issue #1890 / review)
# ---------------------------------------------------------------------------
# Python cannot forcibly stop an already-started tool thread, so when a tool
# times out its handler may keep running in the background.  To give long or
# side-effecting handlers a way to honour the timeout, the runner arms a
# per-call ``threading.Event`` on timeout and publishes it through this
# contextvar for the duration of the call.  Handlers MAY poll
# ``is_tool_cancellation_requested`` and abort early; the same signal is also
# honoured by the existing ``check_tool_execution()`` checkpoint that data /
# backtest / tool-surface handlers already call, so a timed-out handler stops at
# its next safe boundary even without opting into the helper.  The signal is
# strictly opt-in by checkpoint: handlers that never call either are completely
# unaffected, and the runner only sets the event after a timeout has already
# fired — never during normal completion.  This is the "in-handler cooperative
# cancel" mitigation requested in review, layered on top of the non-retriable
# cache (which blocks the LLM from re-launching the same call).
TOOL_CANCEL_EVENT: "contextvars.ContextVar[Optional[threading.Event]]" = contextvars.ContextVar(
    "tool_cancel_event", default=None
)


def is_tool_cancellation_requested() -> bool:
    """Return True when the current tool call has been asked to cancel.

    Tool handlers may call this cheaply inside long loops or before performing
    an irreversible side effect, to honour a best-effort timeout.  Returns False
    unless the runner has armed the cancellation event for the running call.
    """
    event = TOOL_CANCEL_EVENT.get()
    return event is not None and event.is_set()


_SUMMARY_LIMIT = 500
_TOKEN_PATTERN = re.compile(
    r"(?i)\b(?:sk|pk|ghp|gho|github_pat|xox[baprs]?|bearer)[-_a-z0-9]{12,}\b"
)
_AUTH_PATTERN = re.compile(
    r"(?i)\b((?:proxy[-_]?authorization|authorization)\s*[:=]\s*)"
    r"[^\s,;\"']+(?:\s+[^\s,;\"']+)?"
)
_URL_CREDENTIAL_PATTERN = re.compile(r"([a-z][a-z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@", re.IGNORECASE)
_HEADER_SECRET_PATTERN = re.compile(r"(?i)\b(api[-_]?key|token|secret|cookie|set-cookie)\b\s*[:=]\s*[^\s,;]+")
_QUOTED_SECRET_FIELD_PATTERN = re.compile(
    r"(?i)([\"']?(?:authorization|proxy-authorization|api[-_]?key|x-api-key|token|access[-_]?token|"
    r"refresh[-_]?token|secret|client[-_]?secret|password|passwd|cookie|set-cookie)[\"']?\s*[:=]\s*)([\"']).*?(\2)"
)
_HOME_PATH_PATTERN = re.compile(r"(/Users/[^/\s]+|/home/[^/\s]+)(/[^\s,;]*)?")
_SECRET_KEY_NAMES = {
    "authorization",
    "proxy_authorization",
    "api_key",
    "apikey",
    "x_api_key",
    "token",
    "access_token",
    "refresh_token",
    "secret",
    "client_secret",
    "password",
    "passwd",
    "cookie",
    "set_cookie",
}
_SECRET_KEY_MARKERS = ("api_key", "apikey", "token", "secret", "password", "passwd", "cookie")


@dataclass
class ToolAccessContext:
    """Execution context for Tool Surface calls."""

    stock_scope: Any = None
    market: Optional[str] = None
    time_range: Optional[dict] = None
    data_sources: Optional[List[str]] = None
    backend: Optional[str] = None
    session_id: Optional[str] = None
    timeout_seconds: Optional[float] = None
    deadline: Optional[float] = None
    cancel_event: Optional[threading.Event] = None
    max_result_bytes: Optional[int] = None
    redact_result: bool = False
    audit_context: Dict[str, Any] = field(default_factory=dict)
    stock_identity: Any = None  # validated once, bound only for this handler call
    analysis_target: Any = None


@dataclass(frozen=True)
class ToolStockAccess:
    identity: Any
    target: Any


class ToolExecutionCancelled(Exception):
    """Raised at a cooperative checkpoint after the caller cancels a tool."""


class ToolExecutionDeadlineExceeded(Exception):
    """Raised at a cooperative checkpoint after the tool deadline expires."""


def get_tool_stock_identity(stock_code: str) -> Any:
    """Return a strict handler's validated identity, never reparse its registry."""
    context = _ACTIVE_TOOL_CONTEXT.get()
    if context is None or not getattr(context.stock_scope, "strict", False):
        return None
    identity = context.stock_identity
    if identity is None or stock_code != identity.stock_code:
        raise ValueError("Strict tool handler lost its validated stock identity")
    return identity


def get_tool_analysis_target(stock_code: str) -> Any:
    """Strict consumers must retain the boundary's target, not reclassify it."""
    identity = get_tool_stock_identity(stock_code)
    if identity is None:
        return None
    target = _ACTIVE_TOOL_CONTEXT.get().analysis_target
    if target is None or target.canonical_id != identity.canonical_id or target.asset_type != identity.asset_type:
        raise ValueError("Strict tool handler lost its validated analysis target")
    return target


_ACTIVE_TOOL_CONTEXT: contextvars.ContextVar[Optional[ToolAccessContext]] = contextvars.ContextVar(
    "active_tool_access_context",
    default=None,
)


def bind_tool_execution_context(context: ToolAccessContext) -> contextvars.Token:
    """Bind one Tool Surface execution context for runtime-neutral handlers."""
    return _ACTIVE_TOOL_CONTEXT.set(context)


def reset_tool_execution_context(token: contextvars.Token) -> None:
    """Restore the previous Tool Surface execution context."""
    _ACTIVE_TOOL_CONTEXT.reset(token)


def check_tool_execution() -> None:
    """Stop at a safe handler boundary when cancellation or deadline is reached."""
    context = _ACTIVE_TOOL_CONTEXT.get()
    if context is not None:
        if context.cancel_event is not None and context.cancel_event.is_set():
            raise ToolExecutionCancelled("Tool execution was cancelled")
        if context.deadline is not None and time.monotonic() >= context.deadline:
            raise ToolExecutionDeadlineExceeded("Tool execution deadline was exceeded")
    # Runner-armed cooperative cancel (Issue #1890): when a per-tool timeout
    # fires, the runner arms ``TOOL_CANCEL_EVENT`` for the running call.  Real
    # tool handlers (data/backtest/tool-surface) poll this checkpoint rather than
    # the opt-in ``is_tool_cancellation_requested()`` helper, so honour the signal
    # here too — a still-running handler then aborts before its next side-effecting
    # step instead of running to completion in the background thread.
    cancel_event = TOOL_CANCEL_EVENT.get()
    if cancel_event is not None and cancel_event.is_set():
        raise ToolExecutionCancelled("Tool execution timed out (cooperative cancel)")


def serialize_tool_result(result: Any) -> str:
    """Serialize a tool result to a JSON string consumable by an LLM."""
    if result is None:
        return json.dumps({"result": None})
    if isinstance(result, str):
        return result
    if isinstance(result, (dict, list)):
        try:
            return json.dumps(result, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return str(result)
    if hasattr(result, "__dict__"):
        try:
            d = {k: v for k, v in result.__dict__.items() if not k.startswith("_")}
            return json.dumps(d, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return str(result)
    return str(result)


def _normalize_tool_stock_code(value: Any, registry: Optional[Any] = None) -> Any:
    """Canonicalize a stock argument for tool scope and cache keys.

    An injected registry preserves exact parser INDEX canonicals. Direct calls
    without one retain the legacy stock/HK normalization path.
    """
    if not isinstance(value, str):
        return value

    text = value.strip()
    if not text:
        return text

    if registry is not None:
        try:
            from src.services.stock_list_parser import ParseStatus, parse_analysis_target

            target = parse_analysis_target(text, registry)
            if target.asset_type == ParseStatus.INDEX and target.canonical_id:
                return target.canonical_id
        except Exception:
            # Registry malformed/unavailable — fall through to the stock path.
            pass

    upper = text.upper()
    if upper.endswith(".HK"):
        base = upper[:-3]
        if base.isdigit() and 1 <= len(base) <= 5:
            return f"HK{base.zfill(5)}"

    if upper.startswith("HK"):
        base = upper[2:]
        if base.isdigit() and 1 <= len(base) <= 5:
            return f"HK{base.zfill(5)}"

    if upper.isdigit() and len(upper) == 5:
        return f"HK{upper}"

    try:
        from data_provider.base import canonical_stock_code, normalize_stock_code

        return canonical_stock_code(normalize_stock_code(upper))
    except Exception:
        return upper


def _default_index_registry_or_none() -> Optional[Any]:
    """Return the default IndexRegistry, failing open to stock semantics."""
    try:
        from src.services.stock_list_parser import default_index_registry

        return default_index_registry()
    except Exception:
        return None


def _build_tool_cache_key(
    tool_name: str, arguments: Dict[str, Any], *, stock_scope: Any = None,
    resolved_identity: Any = None,
) -> Optional[str]:
    """Build a stable cache key without folding index and bare-stock identities."""
    if not isinstance(arguments, dict):
        return None

    if getattr(stock_scope, "strict", False) and "stock_code" in arguments:
        if resolved_identity is None:
            try:
                resolved_identity = _validated_chat_tool_identity(
                    stock_scope, arguments["stock_code"], _default_index_registry_or_none(),
                )
            except (ValueError, LookupError):
                return None
        normalized = dict(arguments, stock_code=resolved_identity.stock_code,
                          _stock_identity=resolved_identity.as_payload())
        return f"{tool_name}:{json.dumps(normalized, ensure_ascii=False, sort_keys=True, default=str)}"

    registry = None
    if "stock_code" in arguments:
        registry = _default_index_registry_or_none()

    normalized_args: Dict[str, Any] = {}
    for key, value in arguments.items():
        if key == "stock_code":
            normalized_args[key] = _normalize_tool_stock_code(value, registry)
        else:
            normalized_args[key] = value

    try:
        payload = json.dumps(normalized_args, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return None
    return f"{tool_name}:{payload}"


def _is_non_retriable_tool_result(result: Any) -> bool:
    """Return True when a tool result explicitly tells the agent not to retry."""
    return (
        isinstance(result, dict)
        and (bool(result.get("error")) or result.get("success") is False)
        and result.get("retriable") is False
    )


def _is_stock_scoped_tool(tool_registry: ToolRegistry, tool_name: str) -> bool:
    tool_def = tool_registry.resolve(tool_name)
    if tool_def is None:
        return False
    return any(param.name == "stock_code" for param in tool_def.parameters)


def _normalize_guard_stock_code(value: Any, registry: Optional[Any] = None) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    raw = value if isinstance(value, str) else str(value)
    normalized = _normalize_tool_stock_code(raw, registry)
    return normalized if isinstance(normalized, str) else str(normalized)


def _iter_allowed_stock_codes(stock_scope: Any) -> Iterable[Any]:
    return getattr(stock_scope, "allowed_stock_codes", set()) or set()


def _guard_tool_stock_scope(
    tool_registry: ToolRegistry,
    tool_name: str,
    arguments: Dict[str, Any],
    stock_scope: Any,
    index_registry: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    """Enforce one tool stock argument against the active canonical scope."""
    return _resolve_tool_stock_access(
        tool_registry, tool_name, arguments, stock_scope, index_registry,
    )[0]


def _validated_chat_tool_identity(stock_scope: Any, value: str, registry: Any) -> Any:
    return _validated_chat_tool_target(stock_scope, value, registry).identity


def _validated_chat_tool_target(stock_scope: Any, value: str, registry: Any) -> ToolStockAccess:
    from src.agent.stock_scope import StockIdentity
    from src.services.stock_list_parser import _normalize_index_key, parse_analysis_target

    if registry is None or not isinstance(value, str) or not value.strip():
        raise ValueError("Tool target cannot be validated")
    target = parse_analysis_target(value, registry)
    requested = StockIdentity.from_target(target, registry)
    if requested not in stock_scope.identities:
        # Detect a requested accepted index that has silently become a stock.
        # Unrelated scope members are deliberately not revalidated here.
        if any(_normalize_index_key(value) in {_normalize_index_key(item.stock_code),
                                              _normalize_index_key(item.canonical_id)}
               for item in stock_scope.identities):
            raise ValueError("Accepted Chat identity changed in execution registry")
        raise LookupError("Tool call is outside the accepted Chat scope")
    accepted = next(item for item in stock_scope.identities if item == requested)
    identity = replace(accepted, stock_name=accepted.stock_name or requested.stock_name)
    return ToolStockAccess(identity, replace(target, raw_input=identity.stock_code))


def _resolve_tool_stock_access(
    tool_registry: ToolRegistry, tool_name: str, arguments: Dict[str, Any],
    stock_scope: Any, index_registry: Optional[Any] = None,
) -> tuple[Optional[Dict[str, Any]], Any]:
    if stock_scope is None or not isinstance(arguments, dict):
        return None, None
    if not _is_stock_scoped_tool(tool_registry, tool_name):
        return None, None
    if "stock_code" not in arguments:
        if not getattr(stock_scope, "strict", False):
            return None, None
        return {"error": "stock_scope_violation", "retriable": False}, None

    if index_registry is None:
        index_registry = _default_index_registry_or_none()

    if getattr(stock_scope, "strict", False):
        details = {"expected_stock_code": stock_scope.expected_stock_code,
                   "requested_stock_code": arguments.get("stock_code"),
                   "allowed_stock_codes": sorted(stock_scope.allowed_stock_codes), "retriable": False}
        try:
            access = _validated_chat_tool_target(stock_scope, arguments.get("stock_code"), index_registry)
        except LookupError:
            return dict(details, error="stock_scope_violation"), None
        except ValueError:
            return dict(details, error="stock_identity_unavailable"), None
        supported = tool_registry.resolve(tool_name).policy.supported_asset_types
        if supported is None:
            return dict(details, error="stock_tool_contract_unknown"), None
        if access.identity.asset_type not in supported:
            return dict(details, error="stock_tool_unsupported"), None
        return None, access

    requested = _normalize_guard_stock_code(arguments.get("stock_code"), index_registry)
    expected = _normalize_guard_stock_code(
        getattr(stock_scope, "expected_stock_code", ""), index_registry
    )
    allowed = {
        normalized
        for code in _iter_allowed_stock_codes(stock_scope)
        for normalized in [_normalize_guard_stock_code(code, index_registry)]
        if normalized
    }
    if requested and (requested == expected or requested in allowed):
        return None, None

    return {
        "error": "stock_scope_violation",
        "expected_stock_code": expected,
        "requested_stock_code": requested,
        "allowed_stock_codes": sorted(allowed),
        "retriable": False,
    }, None


def _normalize_secret_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(key).strip().lower()).strip("_")


def _is_secret_key(key: Any) -> bool:
    normalized = _normalize_secret_key(key)
    if not normalized:
        return False
    if normalized in _SECRET_KEY_NAMES:
        return True
    return any(marker in normalized for marker in _SECRET_KEY_MARKERS)


def _redact_structured_secrets(value: Any, *, _depth: int = 0) -> Any:
    if _depth > 12:
        return "<redacted_depth_limit>"
    if isinstance(value, dict):
        redacted: Dict[Any, Any] = {}
        for key, item in value.items():
            if _is_secret_key(key):
                redacted[key] = "[REDACTED]"
            else:
                redacted[key] = _redact_structured_secrets(item, _depth=_depth + 1)
        return redacted
    if isinstance(value, list):
        return [_redact_structured_secrets(item, _depth=_depth + 1) for item in value]
    if isinstance(value, tuple):
        return [_redact_structured_secrets(item, _depth=_depth + 1) for item in value]
    return value


def _redact_json_string_if_possible(text: str) -> str:
    stripped = text.strip()
    if not stripped or stripped[0] not in "[{":
        return text
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return text
    try:
        return json.dumps(_redact_structured_secrets(parsed), ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return text


def redact_external_tool_result(result: Any) -> str:
    """Serialize and redact a ToolSurface result before external roundtrip."""
    if isinstance(result, (dict, list, tuple)):
        try:
            text = json.dumps(_redact_structured_secrets(result), ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = serialize_tool_result(result)
    elif isinstance(result, str):
        text = _redact_json_string_if_possible(result)
    else:
        text = serialize_tool_result(result)
    return redact_diagnostic_value(text, limit=max(len(text), 1))


@dataclass(frozen=True)
class _PreparedToolCall:
    """Immutable coordinator-validated execution descriptor for one tool call."""

    tool_call: Any
    tool_registry: ToolRegistry
    stock_scope: Any
    guard_result: Optional[Dict[str, Any]]
    access: Any
    identity: Any
    cache_key: Optional[str]
    registered_param_names: tuple[str, ...]
    is_side_effecting: bool
    semantic_tool_name: str = "unknown_tool"
    is_known_tool: bool = False


@dataclass(frozen=True)
class _ToolExecutionObservation:
    """Staged worker execution outcome committed solely by the coordinator."""

    tool_call: Any
    raw_result: Any
    result_str: str
    ok: bool
    duration: float
    cached: bool
    guard_result: Optional[Dict[str, Any]]
    cache_key: Optional[str]
    is_non_retriable: bool
    exception_type_name: Optional[str]
    registered_param_names: tuple[str, ...]
    resolved_identity: Any
    is_side_effecting: bool
    semantic_tool_name: str = "unknown_tool"
    is_known_tool: bool = False


def _is_side_effecting_tool(tool_registry: ToolRegistry, tool_name: str) -> bool:
    """Return True when a tool declares non-cache write/action side effects or category='action'."""
    tool_def = tool_registry.resolve(tool_name)
    if tool_def is None:
        return False
    if str(getattr(tool_def, "category", "") or "").strip().lower() == "action":
        return True
    policy = getattr(tool_def, "policy", None)
    if policy is None:
        return False
    if getattr(policy, "read_only", True) is False:
        return True
    side_effects = getattr(policy, "side_effects", None) or ()
    allowed_read_effects = {"network_read", "db_read", "db_write_cache"}
    return any(str(eff) not in allowed_read_effects for eff in side_effects)


def _prepare_runner_tool_call(
    *,
    tool_call: Any,
    tool_registry: ToolRegistry,
    stock_scope: Any = None,
) -> _PreparedToolCall:
    """Validate stock scope and resolve canonical exact execution key once before dispatch."""
    guard_result, access = _resolve_tool_stock_access(
        tool_registry, tool_call.name, tool_call.arguments, stock_scope,
    )
    identity = access.identity if access is not None else None
    cache_key = (
        None
        if guard_result is not None and getattr(stock_scope, "strict", False)
        else _build_tool_cache_key(
            tool_call.name,
            tool_call.arguments,
            stock_scope=stock_scope,
            resolved_identity=identity,
        )
    )
    tool_def = tool_registry.resolve(tool_call.name)
    is_known_tool = tool_def is not None
    from src.agent.tool_semantics import safe_semantic_tool_name

    semantic_tool_name = safe_semantic_tool_name(
        tool_def.name if tool_def is not None else tool_call.name,
        is_known_tool=is_known_tool,
    )
    registered_params = (
        tuple(p.name for p in tool_def.parameters)
        if tool_def is not None and getattr(tool_def, "parameters", None)
        else ()
    )
    return _PreparedToolCall(
        tool_call=tool_call,
        tool_registry=tool_registry,
        stock_scope=stock_scope,
        guard_result=guard_result,
        access=access,
        identity=identity,
        cache_key=cache_key,
        registered_param_names=registered_params,
        is_side_effecting=_is_side_effecting_tool(tool_registry, tool_call.name),
        semantic_tool_name=semantic_tool_name,
        is_known_tool=is_known_tool,
    )


def _execute_prepared_tool_call(
    prepared: _PreparedToolCall,
    *,
    cached_non_retriable_str: Optional[str] = None,
) -> _ToolExecutionObservation:
    """Execute one prepared tool call without mutating any shared runner cache or ledger."""
    t0 = time.time()
    tc = prepared.tool_call

    if prepared.guard_result is not None:
        dur = round(time.time() - t0, 2)
        result_str = serialize_tool_result(prepared.guard_result)
        logger.warning(
            "Tool '%s' blocked by stock scope: error=%s",
            prepared.semantic_tool_name,
            prepared.guard_result.get("error"),
        )
        return _ToolExecutionObservation(
            tool_call=tc,
            raw_result=prepared.guard_result,
            result_str=result_str,
            ok=False,
            duration=dur,
            cached=False,
            guard_result=prepared.guard_result,
            cache_key=prepared.cache_key,
            is_non_retriable=True,
            exception_type_name=None,
            registered_param_names=prepared.registered_param_names,
            resolved_identity=prepared.identity,
            is_side_effecting=prepared.is_side_effecting,
            semantic_tool_name=prepared.semantic_tool_name,
            is_known_tool=prepared.is_known_tool,
        )

    if cached_non_retriable_str is not None:
        dur = round(time.time() - t0, 2)
        logger.info("Tool '%s' skipped via non-retriable cache", prepared.semantic_tool_name)
        parsed_cached: Any = None
        try:
            parsed_cached = json.loads(cached_non_retriable_str)
        except (TypeError, ValueError):
            parsed_cached = None
        return _ToolExecutionObservation(
            tool_call=tc,
            raw_result=parsed_cached,
            result_str=cached_non_retriable_str,
            ok=False,
            duration=dur,
            cached=True,
            guard_result=None,
            cache_key=prepared.cache_key,
            is_non_retriable=True,
            exception_type_name=None,
            registered_param_names=prepared.registered_param_names,
            resolved_identity=prepared.identity,
            is_side_effecting=prepared.is_side_effecting,
            semantic_tool_name=prepared.semantic_tool_name,
            is_known_tool=prepared.is_known_tool,
        )

    context_token = None
    arguments = tc.arguments
    if prepared.identity is not None:
        arguments = dict(arguments, stock_code=prepared.identity.stock_code)
        context_token = bind_tool_execution_context(
            ToolAccessContext(
                stock_scope=prepared.stock_scope,
                stock_identity=prepared.identity,
                analysis_target=prepared.access.target,
            )
        )
    raw_res: Any = None
    exc_type_name: Optional[str] = None
    is_non_retriable = False
    try:
        raw_res = prepared.tool_registry.execute(tc.name, **arguments)
        res_str = serialize_tool_result(raw_res)
        # Handlers can report failure without raising. Empty or partial data
        # alone does not make a tool call unsuccessful.
        ok = not (
            isinstance(raw_res, dict)
            and (bool(raw_res.get("error")) or raw_res.get("success") is False)
        )
        is_non_retriable = _is_non_retriable_tool_result(raw_res)
    except Exception as e:
        exc_type_name = type(e).__name__
        raw_res = {"error": str(e)}
        res_str = json.dumps(raw_res)
        ok = False
        logger.warning(
            "Tool '%s' failed with exception_type=%s",
            prepared.semantic_tool_name,
            exc_type_name,
        )
    finally:
        if context_token is not None:
            reset_tool_execution_context(context_token)
    dur = round(time.time() - t0, 2)
    return _ToolExecutionObservation(
        tool_call=tc,
        raw_result=raw_res,
        result_str=res_str,
        ok=ok,
        duration=dur,
        cached=False,
        guard_result=None,
        cache_key=prepared.cache_key,
        is_non_retriable=is_non_retriable,
        exception_type_name=exc_type_name,
        registered_param_names=prepared.registered_param_names,
        resolved_identity=prepared.identity,
        is_side_effecting=prepared.is_side_effecting,
        semantic_tool_name=prepared.semantic_tool_name,
        is_known_tool=prepared.is_known_tool,
    )


def execute_runner_tool_call(
    *,
    tool_call: Any,
    tool_registry: ToolRegistry,
    stock_scope: Any = None,
    non_retriable_tool_results: Optional[Dict[str, str]] = None,
) -> tuple[Any, str, bool, float, bool, Optional[Dict[str, Any]]]:
    """Execute a single tool call preserving the legacy 6-tuple runner contract."""
    prepared = _prepare_runner_tool_call(
        tool_call=tool_call,
        tool_registry=tool_registry,
        stock_scope=stock_scope,
    )
    cached_str = (
        non_retriable_tool_results.get(prepared.cache_key)
        if prepared.cache_key and non_retriable_tool_results is not None
        else None
    )
    obs = _execute_prepared_tool_call(prepared, cached_non_retriable_str=cached_str)
    if (
        not obs.cached
        and obs.is_non_retriable
        and obs.cache_key
        and non_retriable_tool_results is not None
    ):
        non_retriable_tool_results[obs.cache_key] = obs.result_str
    return obs.tool_call, obs.result_str, obs.ok, obs.duration, obs.cached, obs.guard_result


def redact_diagnostic_value(value: Any, *, limit: int = _SUMMARY_LIMIT) -> str:
    """Return a redacted and truncated diagnostic preview."""
    try:
        if isinstance(value, str):
            text = _redact_json_string_if_possible(value)
        else:
            text = json.dumps(_redact_structured_secrets(value), ensure_ascii=False, default=str)
    except Exception:
        try:
            text = str(value)
        except Exception:
            text = "<unserializable>"

    text = _AUTH_PATTERN.sub(r"\1[REDACTED]", text)
    text = _URL_CREDENTIAL_PATTERN.sub(r"\1[REDACTED]@", text)
    text = _QUOTED_SECRET_FIELD_PATTERN.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]{m.group(3)}", text)
    text = _HEADER_SECRET_PATTERN.sub(lambda m: f"{m.group(1)}=[REDACTED]", text)
    text = _TOKEN_PATTERN.sub("[REDACTED_TOKEN]", text)
    text = _HOME_PATH_PATTERN.sub(lambda m: f"{m.group(1).rsplit('/', 1)[0] if '/' in m.group(1) else m.group(1)}/[REDACTED_PATH]", text)
    if len(text) > limit:
        return f"{text[:limit]}...<truncated {len(text) - limit} chars>"
    return text


def build_tool_audit(
    *,
    tool_name: str,
    arguments: Any,
    result: Any = None,
    error_code: Optional[str] = None,
    duration: float = 0.0,
    context: Optional[ToolAccessContext] = None,
) -> Dict[str, Any]:
    """Build a redacted Tool Surface audit record."""
    ctx = context or ToolAccessContext()
    payload = {
        "tool_name": tool_name,
        "arguments_summary": redact_diagnostic_value(arguments),
        "duration": round(duration, 4),
        "result_summary": redact_diagnostic_value(result),
        "error_code": error_code,
        "backend": ctx.backend,
        "session_id": ctx.session_id,
    }
    if ctx.audit_context:
        payload["audit_context"] = redact_diagnostic_value(ctx.audit_context)
    return payload
