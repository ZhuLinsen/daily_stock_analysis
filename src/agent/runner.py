# -*- coding: utf-8 -*-
"""
Shared runner — extracted LLM + tool execution loop.

Provides ``run_agent_loop``, the single authoritative implementation of the
ReAct execute-loop that was previously inlined inside ``AgentExecutor._run_loop``.
All current and future agents should delegate to this runner instead of
re-implementing the loop themselves.

Design goals:
- Keep the same observable behaviour as the original ``_run_loop``
- Accept pluggable callbacks for progress, message history, and result handling
- Remain stateless — all mutable state lives in the caller
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
import threading
import contextvars
from concurrent.futures import FIRST_COMPLETED, wait
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from src.agent.llm_adapter import LLMToolAdapter
from src.agent.dashboard_payload import sanitize_agent_dashboard_payload
from src.agent.data_evidence import (
    AgentDataEvidenceAccumulator,
    get_current_data_evidence,
    reset_data_evidence_scope,
    set_data_evidence_accumulator,
)
from src.agent.news_evidence import (
    NewsEvidenceAccumulator,
    get_current_news_evidence,
    set_news_evidence_accumulator,
)
from src.agent.protocols import StageFailureReason
from src.agent.stream_events import stream_event
from src.agent.tools.registry import ToolRegistry
from src.agent.tools.execution import (
    TOOL_CANCEL_EVENT,
    _PreparedToolCall,
    _ToolExecutionObservation,
    _build_tool_cache_key,
    _execute_prepared_tool_call,
    _guard_tool_stock_scope,
    _is_non_retriable_tool_result,
    _is_stock_scoped_tool,
    _normalize_guard_stock_code,
    _normalize_tool_stock_code,
    _prepare_runner_tool_call,
    execute_runner_tool_call,
    serialize_tool_result,
)
from src.agent.tool_semantics import (
    ToolFailure,
    ToolFailureFact,
    ToolFailureLedger,
    build_safe_model_tool_result,
    classify_tool_outcome,
    inject_advisory_into_call_messages,
    normalize_task_type,
    safe_semantic_tool_name,
)
from src.agent.stock_scope import StockScope
from src.core.stock_execution_context import (
    get_current_stock_cancellation,
    raise_if_stock_cancelled,
    stock_child_thread_pool,
    track_stock_worker_abandonment,
)
from src.llm.usage import should_persist_usage_telemetry
from src.utils.data_processing import normalize_report_signal_attribution
from src.storage import persist_llm_usage as _persist_usage

logger = logging.getLogger(__name__)

__all__ = [
    "RunLoopResult",
    "parse_dashboard_json",
    "run_agent_loop",
    "sanitize_non_finite_floats",
    "serialize_tool_result",
    "try_parse_json",
    "_build_tool_cache_key",
    "_guard_tool_stock_scope",
    "_is_non_retriable_tool_result",
    "_is_stock_scoped_tool",
    "_normalize_guard_stock_code",
    "_normalize_tool_stock_code",
]

# Tool name → friendly label for progress messages
_THINKING_TOOL_LABELS: Dict[str, str] = {
    "get_realtime_quote": "行情获取",
    "get_daily_history": "K线数据获取",
    "analyze_trend": "技术指标分析",
    "get_chip_distribution": "筹码分布分析",
    "search_stock_news": "新闻搜索",
    "search_comprehensive_intel": "综合情报搜索",
    "get_market_indices": "市场概览获取",
    "get_sector_rankings": "行业板块分析",
    "get_analysis_context": "历史分析上下文",
    "get_stock_info": "基本信息获取",
    "analyze_pattern": "K线形态识别",
    "get_volume_analysis": "量能分析",
    "calculate_ma": "均线计算",
    "calculate_quant_factors": "量化多因子计算",
    "get_skill_backtest_summary": "技能回测概览",
    "get_strategy_backtest_summary": "策略回测概览",
    "get_stock_backtest_summary": "个股回测数据",
}


# ============================================================
# RunLoopResult — the output of one run_agent_loop invocation
# ============================================================

@dataclass
class RunLoopResult:
    """Output produced by :func:`run_agent_loop`."""

    success: bool = False
    content: str = ""
    tool_calls_log: List[Dict[str, Any]] = field(default_factory=list)
    total_steps: int = 0
    total_tokens: int = 0
    provider: str = ""
    models_used: List[str] = field(default_factory=list)
    error: Optional[str] = None
    failure_reason: Optional[StageFailureReason] = None
    finish_reason: Optional[str] = None
    # Raw messages list at the end of the loop (callers may want to persist)
    messages: List[Dict[str, Any]] = field(default_factory=list)
    # Bounded low-sensitivity tool failure facts (Issue #1655 P5)
    tool_failures: Tuple[ToolFailureFact, ...] = ()
    # Full per-run failure records (run-local diagnostics / tests only)
    failure_records: Tuple[ToolFailure, ...] = ()

    @property
    def model(self) -> str:
        """Comma-separated de-duplicated model names used during the run."""
        return ", ".join(dict.fromkeys(m for m in self.models_used if m))


# ============================================================
# Helpers
# ============================================================

_TRUNCATED_FINISH_REASONS = frozenset({"length", "max_tokens"})


def _is_truncated_finish_reason(finish_reason: Any) -> bool:
    """Return True when the provider stop/finish reason indicates output truncation."""
    if not isinstance(finish_reason, str):
        return False
    return finish_reason.strip().lower() in _TRUNCATED_FINISH_REASONS


def sanitize_non_finite_floats(value: Any) -> Any:
    """Iteratively replace NaN/Infinity floats with None without hitting Python recursion limits."""
    root = [value]
    active_ids: set[int] = set()
    stack: List[tuple[str, Any, Any, Any]] = [("SET", root, 0, value)]
    while stack:
        action, parent, key, current = stack.pop()
        if action == "EXIT":
            active_ids.discard(parent)
            continue
        if action == "BUILD_TUPLE":
            parent[key] = tuple(current)
            active_ids.discard(id(current))
            continue

        if isinstance(current, float):
            parent[key] = current if math.isfinite(current) else None
        elif isinstance(current, dict):
            obj_id = id(current)
            if obj_id in active_ids:
                parent[key] = None
                continue
            active_ids.add(obj_id)
            cloned_dict = dict(current)
            parent[key] = cloned_dict
            stack.append(("EXIT", obj_id, None, None))
            for child_key, child_val in cloned_dict.items():
                if isinstance(child_val, (float, dict, list, tuple)):
                    stack.append(("SET", cloned_dict, child_key, child_val))
        elif isinstance(current, list):
            obj_id = id(current)
            if obj_id in active_ids:
                parent[key] = None
                continue
            active_ids.add(obj_id)
            cloned_list = list(current)
            parent[key] = cloned_list
            stack.append(("EXIT", obj_id, None, None))
            for idx, child_val in enumerate(cloned_list):
                if isinstance(child_val, (float, dict, list, tuple)):
                    stack.append(("SET", cloned_list, idx, child_val))
        elif isinstance(current, tuple):
            staging = list(current)
            active_ids.add(id(staging))
            stack.append(("BUILD_TUPLE", parent, key, staging))
            for idx, child_val in enumerate(staging):
                if isinstance(child_val, (float, dict, list, tuple)):
                    stack.append(("SET", staging, idx, child_val))
    return root[0]


def parse_dashboard_json(content: str) -> Optional[Dict[str, Any]]:
    """Extract and parse a Decision Dashboard JSON from agent text.

    Tries multiple strategies:
    1. Markdown code blocks (```json ... ```)
    2. Raw JSON parse
    3. ``json_repair`` library
    4. Brace-delimited substring
    """
    if not isinstance(content, str) or not content:
        return None

    from json_repair import repair_json

    # Strategy 1: markdown code blocks
    json_blocks = re.findall(r"```(?:json)?\s*\n?(.*?)\n?```", content, re.DOTALL)
    if json_blocks:
        for block in json_blocks:
            parsed = _try_parse_json(block)
            if parsed is not None:
                return _finalize_dashboard_payload(parsed)
            parsed = _try_repair_json(block, repair_json)
            if parsed is not None:
                return _finalize_dashboard_payload(parsed)

    # Strategy 2: raw parse
    parsed = _try_parse_json(content)
    if parsed is not None:
        return _finalize_dashboard_payload(parsed)

    # Strategy 3: json_repair on full content
    parsed = _try_repair_json(content, repair_json)
    if parsed is not None:
        return _finalize_dashboard_payload(parsed)

    # Strategy 4: brace-delimited
    brace_start = content.find("{")
    brace_end = content.rfind("}")
    if brace_start >= 0 and brace_end > brace_start:
        candidate = content[brace_start : brace_end + 1]
        parsed = _try_parse_json(candidate)
        if parsed is not None:
            return _finalize_dashboard_payload(parsed)
        parsed = _try_repair_json(candidate, repair_json)
        if parsed is not None:
            return _finalize_dashboard_payload(parsed)

    logger.warning("Failed to parse dashboard JSON from agent response")
    return None


_SENTIMENT_SCORE_STR_RE = re.compile(
    r"^\s*([+-]?\d+(?:\.\d+)?)\s*(?:分|%|点|점|pts?|points?|/100)?\s*$",
    re.IGNORECASE,
)


def _parse_dashboard_sentiment_score(value: Any) -> Optional[int]:
    """Parse a finite integer dashboard sentiment score within [0, 100]."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, int):
            return value if 0 <= value <= 100 else None
        return int(value) if math.isfinite(value) and 0.0 <= value <= 100.0 else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
        except OverflowError:
            return None
        except ValueError:
            match = _SENTIMENT_SCORE_STR_RE.match(text)
            if not match:
                return None
            try:
                num = float(match.group(1))
            except (OverflowError, ValueError):
                return None
        return int(num) if math.isfinite(num) and 0.0 <= num <= 100.0 else None
    return None


def _finalize_dashboard_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Sanitize reserved fields before running normal dashboard normalization."""
    sanitized = sanitize_agent_dashboard_payload(payload)
    sanitized = sanitize_non_finite_floats(sanitized)
    if "sentiment_score" in sanitized:
        if _parse_dashboard_sentiment_score(sanitized.get("sentiment_score")) is None:
            sanitized["sentiment_score"] = None
    nested_dashboard = sanitized.get("dashboard")
    if isinstance(nested_dashboard, dict) and "sentiment_score" in nested_dashboard:
        if _parse_dashboard_sentiment_score(nested_dashboard.get("sentiment_score")) is None:
            nested_copy = dict(nested_dashboard)
            nested_copy["sentiment_score"] = None
            sanitized["dashboard"] = nested_copy
    normalize_report_signal_attribution(sanitized)
    return sanitize_non_finite_floats(sanitized)


def try_parse_json(text: str) -> Optional[Dict[str, Any]]:
    """Best-effort JSON dict extraction from LLM text.

    Handles:
    1. Direct JSON parse
    2. Markdown code fences (```json ... ```)
    3. Brace-delimited substring
    4. ``json_repair`` fallback for slightly malformed JSON

    This is the shared utility that all agent ``post_process`` methods
    should use instead of duplicating the same logic.
    """
    if not isinstance(text, str) or not text:
        return None

    candidates: List[str] = []
    cleaned = text.strip()
    if cleaned:
        candidates.append(cleaned)

    if cleaned.startswith("```"):
        unfenced = re.sub(r'^```(?:json)?\s*', '', cleaned)
        unfenced = re.sub(r'\s*```$', '', unfenced)
        if unfenced:
            candidates.append(unfenced.strip())

    fenced_blocks = re.findall(r"```(?:json)?\s*\n?(.*?)\n?```", text, re.DOTALL)
    for block in fenced_blocks:
        block = block.strip()
        if block:
            candidates.append(block)

    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        snippet = text[start:end + 1].strip()
        if snippet:
            candidates.append(snippet)

    seen: set[str] = set()
    unique_candidates: List[str] = []
    for candidate in candidates:
        if candidate not in seen:
            seen.add(candidate)
            unique_candidates.append(candidate)

    for candidate in unique_candidates:
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except (json.JSONDecodeError, ValueError):
            continue

    try:
        from json_repair import repair_json
    except Exception:
        repair_json = None

    if repair_json is not None:
        for candidate in unique_candidates:
            repaired = _try_repair_json(candidate, repair_json)
            if repaired is not None:
                return repaired

    return None


# Keep private alias used internally by parse_dashboard_json
_try_parse_json = try_parse_json


def _try_repair_json(text: str, repair_fn: Callable) -> Optional[Dict[str, Any]]:
    try:
        repaired = repair_fn(text)
        obj = json.loads(repaired)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _remaining_timeout_seconds(
    start_time: float,
    max_wall_clock_seconds: Optional[float],
) -> Optional[float]:
    """Return remaining wall-clock budget in seconds, or None when disabled."""
    if max_wall_clock_seconds is None or max_wall_clock_seconds <= 0:
        return None
    return max(0.0, float(max_wall_clock_seconds) - (time.time() - start_time))


def _build_timeout_result(
    *,
    start_time: float,
    max_wall_clock_seconds: float,
    step: int,
    tool_calls_log: List[Dict[str, Any]],
    total_tokens: int,
    provider_used: str,
    models_used: List[str],
    messages: List[Dict[str, Any]],
) -> RunLoopResult:
    elapsed = time.time() - start_time
    return RunLoopResult(
        success=False,
        content="",
        tool_calls_log=tool_calls_log,
        total_steps=step,
        total_tokens=total_tokens,
        provider=provider_used,
        models_used=models_used,
        error=f"Agent timed out after {elapsed:.2f}s (limit: {max_wall_clock_seconds:.2f}s)",
        failure_reason=StageFailureReason.TIMEOUT,
        messages=messages,
    )


def _build_budget_guard_result(
    *,
    start_time: float,
    step: int,
    tool_calls_log: List[Dict[str, Any]],
    total_tokens: int,
    provider_used: str,
    models_used: List[str],
    messages: List[Dict[str, Any]],
    remaining_timeout_s: float,
    min_step_budget_s: float,
) -> RunLoopResult:
    elapsed = time.time() - start_time
    return RunLoopResult(
        success=False,
        content="",
        tool_calls_log=tool_calls_log,
        total_steps=step,
        total_tokens=total_tokens,
        provider=provider_used,
        models_used=models_used,
        error=(
            "Agent step skipped due to insufficient budget: "
            f"{remaining_timeout_s:.2f}s remaining, minimum {min_step_budget_s:.1f}s required"
        ),
        failure_reason=StageFailureReason.BUDGET_SKIP,
        messages=messages,
    )


# ============================================================
# Core loop
# ============================================================

def run_agent_loop(
    *,
    messages: List[Dict[str, Any]],
    tool_registry: ToolRegistry,
    llm_adapter: LLMToolAdapter,
    max_steps: int = 10,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    thinking_labels: Optional[Dict[str, str]] = None,
    max_wall_clock_seconds: Optional[float] = None,
    tool_call_timeout_seconds: Optional[float] = None,
    stock_scope: Optional[StockScope] = None,
    emit_stage_events: bool = True,
    task_type: Optional[Any] = None,
    upstream_tool_failures: Sequence[ToolFailureFact] = (),
    hmac_secret: Optional[bytes] = None,
) -> RunLoopResult:
    """Execute the ReAct LLM ↔ tool loop.

    This is the *single shared implementation* of the agent execution loop.
    Both the legacy ``AgentExecutor`` and any future multi-agent runner
    should delegate here.

    Args:
        messages: The initial message list (system + user + optional history).
                  **Mutated in-place** — tool results are appended.
        tool_registry: Registry of callable tools.
        llm_adapter: LLM backend (handles multi-provider fallback).
        max_steps: Maximum number of LLM round-trips.
        progress_callback: Optional callback receiving progress dicts.
        thinking_labels: Override map of tool_name → friendly label.
        max_wall_clock_seconds: Optional overall timeout budget for the loop.
        tool_call_timeout_seconds: Optional explicit per-run tool-call timeout.
                  Highest-priority (first-wins) in the per-tool timeout chain —
                  overrides per-tool declarations and category defaults — but is
                  capped by ``max_wall_clock_seconds`` when both are set.
        emit_stage_events: Whether to emit the synthetic ``agent_loop``
            stage lifecycle. Orchestrated business stages disable this so
            ``stage_start`` / ``stage_done`` only describe real stages.

    Returns:
        A :class:`RunLoopResult` with the final content, stats, and the
        (mutated) messages list.
    """
    labels = thinking_labels or _THINKING_TOOL_LABELS
    tool_decls = tool_registry.to_openai_tools()

    start_time = time.time()
    tool_calls_log: List[Dict[str, Any]] = []
    non_retriable_tool_results: Dict[str, str] = {}
    failure_ledger = ToolFailureLedger(
        task_type=normalize_task_type(task_type),
        hmac_secret=hmac_secret,
    )
    total_tokens = 0
    provider_used = ""
    models_used: List[str] = []

    # Minimum seconds needed for a meaningful LLM round-trip.  If the
    # remaining budget is positive but below this threshold, the step will
    # almost certainly timeout mid-call, wasting a billed request.  Only
    # enforced from step 2 onwards so the first step always gets a chance
    # even when the total budget is small.
    _MIN_STEP_BUDGET_S = 8.0

    def _finish(result: RunLoopResult) -> RunLoopResult:
        result.tool_failures = failure_ledger.snapshot_facts()
        result.failure_records = failure_ledger.snapshot_failures()
        if progress_callback and emit_stage_events:
            progress_callback(
                stream_event(
                    "stage_done",
                    stage="agent_loop",
                    status="completed" if result.success else "failed",
                    duration=round(time.time() - start_time, 2),
                )
            )
        return result

    if progress_callback and emit_stage_events:
        progress_callback(
            stream_event(
                "stage_start",
                stage="agent_loop",
                message="Starting agent analysis...",
            )
        )

    for step in range(max_steps):
        remaining_timeout = _remaining_timeout_seconds(start_time, max_wall_clock_seconds)
        timeout_exhausted = remaining_timeout is not None and remaining_timeout <= 0
        budget_guard_triggered = (
            not timeout_exhausted
            and remaining_timeout is not None
            and step > 0
            and remaining_timeout <= _MIN_STEP_BUDGET_S
        )
        if timeout_exhausted or budget_guard_triggered:
            if budget_guard_triggered:
                logger.warning(
                    "Agent budget too low for step %d (%.1fs remaining, min %.1fs)",
                    step + 1,
                    remaining_timeout,
                    _MIN_STEP_BUDGET_S,
                )
                return _finish(_build_budget_guard_result(
                    start_time=start_time,
                    step=step,
                    tool_calls_log=tool_calls_log,
                    total_tokens=total_tokens,
                    provider_used=provider_used,
                    models_used=models_used,
                    messages=messages,
                    remaining_timeout_s=remaining_timeout,
                    min_step_budget_s=_MIN_STEP_BUDGET_S,
                ))

            if remaining_timeout <= 0:
                logger.warning("Agent timed out before step %d", step + 1)
            return _finish(_build_timeout_result(
                start_time=start_time,
                max_wall_clock_seconds=float(max_wall_clock_seconds),
                step=step,
                tool_calls_log=tool_calls_log,
                total_tokens=total_tokens,
                provider_used=provider_used,
                models_used=models_used,
                messages=messages,
            ))

        logger.info("Agent step %d/%d", step + 1, max_steps)

        # --- progress: thinking ---
        if progress_callback:
            if not tool_calls_log:
                thinking_msg = "正在制定分析路径..."
            else:
                last_tool = tool_calls_log[-1].get("tool", "")
                label = labels.get(last_tool, last_tool)
                thinking_msg = f"「{label}」已完成，继续深入分析..."
            progress_callback(stream_event("thinking", step=step + 1, message=thinking_msg))

        # --- LLM call ---
        raise_if_stock_cancelled()
        advisory = failure_ledger.format_advisory(upstream_facts=upstream_tool_failures)
        call_messages = (
            inject_advisory_into_call_messages(messages, advisory)
            if advisory
            else messages
        )
        response = llm_adapter.call_with_tools(
            call_messages,
            tool_decls,
            timeout=remaining_timeout,
        )
        raise_if_stock_cancelled()
        provider_used = response.provider
        total_tokens += (response.usage or {}).get("total_tokens", 0)
        m = getattr(response, "model", "") or response.provider
        if m and m != "error":
            models_used.append(m)
        model_for_usage = m or response.provider
        if model_for_usage and model_for_usage != "error" and should_persist_usage_telemetry(response.usage):
            _persist_usage(response.usage, model_for_usage, call_type="agent")

        remaining_timeout = _remaining_timeout_seconds(start_time, max_wall_clock_seconds)
        if remaining_timeout is not None and remaining_timeout <= 0:
            logger.warning("Agent timed out after LLM call at step %d", step + 1)
            return _finish(_build_timeout_result(
                start_time=start_time,
                max_wall_clock_seconds=float(max_wall_clock_seconds),
                step=step + 1,
                tool_calls_log=tool_calls_log,
                total_tokens=total_tokens,
                provider_used=provider_used,
                models_used=models_used,
                messages=messages,
            ))

        raw_finish_reason = getattr(response, "finish_reason", None)
        finish_reason = (
            raw_finish_reason.strip()
            if isinstance(raw_finish_reason, str) and raw_finish_reason.strip()
            else None
        )
        if response.provider != "error" and _is_truncated_finish_reason(finish_reason):
            if response.tool_calls:
                trunc_error = (
                    f"LLM response truncated (finish_reason={finish_reason}) "
                    f"with {len(response.tool_calls)} unfinished tool call(s); "
                    "refusing to execute partial tool call(s)."
                )
            else:
                trunc_error = (
                    f"LLM response truncated (finish_reason={finish_reason}); "
                    "final answer is incomplete."
                )
            logger.warning(
                "Agent step %d/%d stopped due to truncated LLM response "
                "(finish_reason=%s, tool_calls=%d)",
                step + 1,
                max_steps,
                finish_reason,
                len(response.tool_calls or []),
            )
            return _finish(RunLoopResult(
                success=False,
                content="",
                tool_calls_log=tool_calls_log,
                total_steps=step + 1,
                total_tokens=total_tokens,
                provider=provider_used,
                models_used=models_used,
                error=trunc_error,
                failure_reason=StageFailureReason.STAGE_FAILURE,
                finish_reason=finish_reason,
                messages=messages,
            ))

        if response.tool_calls:
            # ---- tool execution branch ----
            safe_logged_names = [
                safe_semantic_tool_name(
                    tool_def.name if (tool_def := tool_registry.resolve(tc.name)) is not None else tc.name,
                    is_known_tool=(tool_registry.resolve(tc.name) is not None),
                )
                for tc in response.tool_calls
            ]
            logger.info(
                "Agent requesting %d tool call(s): %s",
                len(response.tool_calls),
                safe_logged_names,
            )

            # Append assistant message (with tool_calls) to history
            assistant_msg: Dict[str, Any] = {
                "role": "assistant",
                "content": response.content,
                "_trace_provider": response.provider,
                "_trace_model": m,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "name": tc.name,
                        "arguments": tc.arguments,
                        **({"provider_specific_fields": tc.provider_specific_fields} if tc.provider_specific_fields else {}),
                        **({"thought_signature": tc.thought_signature} if tc.thought_signature is not None else {}),
                    }
                    for tc in response.tool_calls
                ],
            }
            if response.reasoning_content is not None:
                assistant_msg["reasoning_content"] = response.reasoning_content
            if response.provider_blocks:
                assistant_msg["provider_blocks"] = response.provider_blocks
            messages.append(assistant_msg)

            # Execute tools (parallel when > 1).  ``tool_call_timeout_seconds`` is
            # the caller's explicit per-run override — highest priority in the
            # first-wins chain (Issue #1890 contract) — while ``remaining_timeout``
            # is the unbreakable outer wall-clock cap for this batch.
            tool_results = _execute_tools(
                response.tool_calls,
                tool_registry,
                step + 1,
                progress_callback,
                tool_calls_log,
                non_retriable_tool_results,
                tool_call_timeout_seconds=tool_call_timeout_seconds,
                tool_wait_timeout_seconds=remaining_timeout,
                stock_scope=stock_scope,
                failure_ledger=failure_ledger,
            )

            # Append tool results preserving original call order
            tc_order = {tc.id: i for i, tc in enumerate(response.tool_calls)}
            tool_results.sort(key=lambda x: tc_order.get(x["tc"].id, 0))
            for tr in tool_results:
                messages.append(
                    {
                        "role": "tool",
                        "name": tr["tc"].name,
                        "tool_call_id": tr["tc"].id,
                        "content": tr.get("model_result_str", tr["result_str"]),
                    }
                )

            remaining_timeout = _remaining_timeout_seconds(start_time, max_wall_clock_seconds)
            if remaining_timeout is not None and remaining_timeout <= 0:
                logger.warning("Agent timed out after tool execution at step %d", step + 1)
                return _finish(_build_timeout_result(
                    start_time=start_time,
                    max_wall_clock_seconds=float(max_wall_clock_seconds),
                    step=step + 1,
                    tool_calls_log=tool_calls_log,
                    total_tokens=total_tokens,
                    provider_used=provider_used,
                    models_used=models_used,
                    messages=messages,
                ))

        else:
            # ---- final answer branch ----
            logger.info(
                "Agent completed in %d steps (%.1fs, %d tokens)",
                step + 1,
                time.time() - start_time,
                total_tokens,
            )
            if progress_callback:
                progress_callback(stream_event("generating", step=step + 1, message="正在生成最终分析..."))

            final_content = response.content if isinstance(response.content, str) else ""
            is_error = response.provider == "error"
            if (
                not is_error
                and final_content
                and tool_decls
                and response.reasoning_content is not None
            ):
                messages.append(
                    {
                        "role": "assistant",
                        "content": final_content,
                        "_trace_provider": response.provider,
                        "_trace_model": m,
                        "_trace_final_reasoning": True,
                        "reasoning_content": response.reasoning_content,
                    }
                )

            return _finish(RunLoopResult(
                success=not is_error and bool(final_content),
                content=final_content if not is_error else "",
                tool_calls_log=tool_calls_log,
                total_steps=step + 1,
                total_tokens=total_tokens,
                provider=provider_used,
                models_used=models_used,
                error=final_content if is_error else None,
                failure_reason=(StageFailureReason.STAGE_FAILURE if is_error else None),
                finish_reason=finish_reason,
                messages=messages,
            ))

    # Max steps exceeded
    logger.warning("Agent hit max steps (%d)", max_steps)
    return _finish(RunLoopResult(
        success=False,
        content="",
        tool_calls_log=tool_calls_log,
        total_steps=max_steps,
        total_tokens=total_tokens,
        provider=provider_used,
        models_used=models_used,
        error=f"Agent exceeded max steps ({max_steps}). Try increasing AGENT_MAX_STEPS if analysis tasks are complex.",
        failure_reason=StageFailureReason.STAGE_FAILURE,
        messages=messages,
    ))


# ============================================================
# Internal tool execution
# ============================================================

_TOOL_SUMMARY_MAX_CHARS = 80
_SUMMARY_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_SUMMARY_SECRET_RE = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._\-]+|"
    r"(?:sk|rk|pk|tvly|ghp|github_pat|xox[baprs])-[A-Za-z0-9_\-]{6,}|"
    r"(?:api[_-]?key|token|secret|password|authorization)\s*[:=]\s*\S+)",
    re.IGNORECASE,
)
_KNOWN_SUMMARY_TOOLS = frozenset({
    "get_realtime_quote",
    "get_daily_history",
    "analyze_trend",
    "search_stock_news",
    "search_comprehensive_intel",
    "get_chip_distribution",
    "get_stock_info",
})


def _sanitize_tool_summary_text(value: Any, max_chars: int = _TOOL_SUMMARY_MAX_CHARS) -> Optional[str]:
    """Redact URLs/credentials, collapse whitespace, and cap length at ``max_chars``."""
    if not isinstance(value, str):
        return None
    text = _SUMMARY_URL_RE.sub("[url]", value)
    text = _SUMMARY_SECRET_RE.sub("[redacted]", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


def _coerce_summary_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _summarize_tool_result(
    tool_name: str,
    arguments: Any,
    result_str: str,
    *,
    success: bool,
    timed_out: bool = False,
    guarded: bool = False,
) -> Optional[str]:
    """Build a short, deterministic, redacted progress summary (<= 80 chars) for ``tool_done``.

    Never raises exceptions and returns ``None`` for unknown/unstructured tools so
    existing ``stream_event`` payloads keep backward-compatible keys.
    """
    try:
        if tool_name not in _KNOWN_SUMMARY_TOOLS:
            return None

        arg_code = ""
        if isinstance(arguments, dict):
            raw_code = arguments.get("stock_code") or arguments.get("code")
            if isinstance(raw_code, (str, int)) and not isinstance(raw_code, bool):
                arg_code = str(raw_code).strip()

        if timed_out:
            prefix = f"{arg_code} · " if arg_code else ""
            return _sanitize_tool_summary_text(f"{prefix}timed out")
        if guarded:
            return _sanitize_tool_summary_text("scope guard blocked")
        if not success:
            prefix = f"{arg_code} · " if arg_code else ""
            return _sanitize_tool_summary_text(f"{prefix}unavailable")

        if not isinstance(result_str, str) or not result_str.strip():
            return None

        payload = json.loads(result_str)
        if not isinstance(payload, dict):
            return None

        code = str(payload.get("code") or arg_code or "").strip()

        if tool_name == "get_realtime_quote":
            price = _coerce_summary_float(payload.get("price"))
            chg = _coerce_summary_float(payload.get("change_pct"))
            is_stale = bool(
                payload.get("is_stale")
                or payload.get("price_stale")
                or payload.get("is_stale_for_session")
            )
            is_unverified = bool(payload.get("is_unverified_for_session"))
            parts: List[str] = []
            if is_stale:
                parts.append("[stale]")
            elif is_unverified:
                parts.append("[unverified]")
            if code:
                parts.append(code)
            if price is not None:
                parts.append(f"{price:.2f}")
            if chg is not None:
                parts.append(f"({chg:+.2f}%)")
            return _sanitize_tool_summary_text(" ".join(parts))

        if tool_name == "analyze_trend":
            alignment = str(payload.get("ma_alignment") or payload.get("trend_status") or "").strip()
            score = _coerce_summary_float(
                payload.get("signal_score")
                if payload.get("signal_score") is not None
                else payload.get("trend_strength")
            )
            rsi = _coerce_summary_float(
                payload.get("rsi_12") if payload.get("rsi_12") is not None else payload.get("rsi_6")
            )
            is_stale = bool(payload.get("is_stale"))
            raw_date = payload.get("data_date")
            date_text = (
                str(raw_date).split(" ")[0].split("T")[0][:10].strip()
                if isinstance(raw_date, str)
                else ""
            )
            segments: List[str] = []
            if is_stale:
                segments.append(f"[stale {date_text}]" if date_text else "[stale]")
            if alignment:
                segments.append(alignment)
            if score is not None:
                segments.append(f"score {int(round(score))}")
            if rsi is not None:
                segments.append(f"RSI {rsi:.1f}")
            return _sanitize_tool_summary_text(" · ".join(segments))

        if tool_name == "get_daily_history":
            records = payload.get("data")
            bar_count = payload.get("actual_records")
            if not isinstance(bar_count, int) or isinstance(bar_count, bool):
                bar_count = payload.get("total_records")
            if not isinstance(bar_count, int) or isinstance(bar_count, bool):
                bar_count = len(records) if isinstance(records, list) else None
            if bar_count is None:
                return None
            date_span = ""
            if isinstance(records, list) and records:
                first_rec = records[0] if isinstance(records[0], dict) else {}
                last_rec = records[-1] if isinstance(records[-1], dict) else {}
                d_start = str(first_rec.get("date") or "").split(" ")[0].split("T")[0][:10]
                d_end = str(last_rec.get("date") or "").split(" ")[0].split("T")[0][:10]
                if d_start and d_end:
                    date_span = f" ({d_start}~{d_end})" if d_start != d_end else f" ({d_end})"
            bar_label = "bar" if bar_count == 1 else "bars"
            is_stale = bool(payload.get("is_stale")) or payload.get("source") == "db_cache_stale"
            stale_prefix = "[stale] · " if is_stale else ""
            prefix = f"{code} · " if code else ""
            return _sanitize_tool_summary_text(f"{stale_prefix}{prefix}{bar_count} {bar_label}{date_span}")

        if tool_name == "search_stock_news":
            count = payload.get("results_count")
            if not isinstance(count, int) or isinstance(count, bool):
                results_list = payload.get("results")
                count = len(results_list) if isinstance(results_list, list) else None
            if count is None:
                return None
            noun = "article" if count == 1 else "articles"
            prefix = f"{code} · " if code else ""
            return _sanitize_tool_summary_text(f"{prefix}{count} {noun}")

        if tool_name == "search_comprehensive_intel":
            dims = payload.get("dimensions")
            if not isinstance(dims, dict):
                return None
            total_items = 0
            dim_count = 0
            for dim_val in dims.values():
                if isinstance(dim_val, dict):
                    dim_count += 1
                    c = dim_val.get("results_count")
                    if isinstance(c, int) and not isinstance(c, bool):
                        total_items += c
            noun = "item" if total_items == 1 else "items"
            prefix = f"{code} · " if code else ""
            return _sanitize_tool_summary_text(f"{prefix}{total_items} {noun} ({dim_count} dims)")

        if tool_name == "get_chip_distribution":
            profit_ratio = _coerce_summary_float(payload.get("profit_ratio"))
            avg_cost = _coerce_summary_float(payload.get("avg_cost"))
            segments = []
            if code:
                segments.append(code)
            if profit_ratio is not None:
                pct = profit_ratio * 100.0 if abs(profit_ratio) <= 1.0 else profit_ratio
                segments.append(f"profit {pct:.1f}%")
            if avg_cost is not None:
                segments.append(f"cost {avg_cost:.2f}")
            return _sanitize_tool_summary_text(" · ".join(segments))

        if tool_name == "get_stock_info":
            pe = _coerce_summary_float(payload.get("pe_ratio"))
            pb = _coerce_summary_float(payload.get("pb_ratio"))
            segments = []
            if code:
                segments.append(code)
            if pe is not None:
                segments.append(f"PE {pe:.1f}")
            if pb is not None:
                segments.append(f"PB {pb:.2f}")
            if len(segments) == 1 and isinstance(payload.get("name"), str) and payload["name"].strip():
                segments.append(payload["name"].strip())
            return _sanitize_tool_summary_text(" · ".join(segments))

        return None
    except Exception:
        return None


def _coerce_positive_timeout(value) -> Optional[float]:
    """Coerce a timeout candidate to a positive finite float, else ``None``.

    ``None`` / non-numeric / non-positive / ``inf`` / ``nan`` all map to
    ``None`` ("no limit at this level").  Rejecting non-finite values prevents
    an ``OverflowError`` from ``future.result(timeout=inf)`` and avoids the
    undefined ordering a ``nan`` would produce.
    """
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v) or v <= 0:
        return None
    return v


def _build_timeout_result_payload(
    tool_name: str,
    arguments: Dict[str, Any],
    timeout_s: float,
    non_retriable_tool_results: Optional[Dict[str, str]],
    *,
    cache_key: Optional[str] = None,
    stock_scope: Optional[StockScope] = None,
) -> str:
    """Build the timeout-shaped result string and record it as non-retriable.

    A timed-out call is marked ``"retriable": False`` and inserted into
    ``non_retriable_tool_results`` so the LLM's retry of the *same* call reuses
    the cached failure instead of spinning up a second (possibly side-effecting)
    execution — a best-effort guard against duplicate work, since Python cannot
    forcibly cancel an already-started tool thread.
    """
    label = f"{timeout_s:.2f}s"
    result_str = json.dumps({
        "error": f"Tool execution timed out after {label}",
        "timeout": True,
        "retriable": False,
    })
    if non_retriable_tool_results is not None:
        resolved_key = (
            cache_key
            if cache_key is not None
            else _build_tool_cache_key(tool_name, arguments, stock_scope=stock_scope)
        )
        # Non-dict / missing ``arguments`` yields ``None`` here; skip the write so
        # unrelated no-arg tool calls cannot collide on a shared ``None`` key.
        if resolved_key:
            non_retriable_tool_results[resolved_key] = result_str
    return result_str


def _resolve_per_tool_timeout(
    tool_call,
    tool_registry: Optional[ToolRegistry],
    explicit_timeout: Optional[float] = None,
    wall_clock_budget: Optional[float] = None,
) -> Optional[float]:
    """Resolve the effective timeout for a single tool call (Issue #1890).

    Precedence is *first-wins*, exactly as confirmed in the issue contract:

        1. explicit per-run timeout (``tool_call_timeout_seconds``)
        2. per-tool declaration (``ToolDefinition.timeout_seconds``)
        3. category default (``AGENT_*_TOOL_TIMEOUT_S``)
        4. none (no per-tool limit)

    An earlier level is never lowered by a later one: an explicit
    ``tool_call_timeout_seconds`` can *relax* a stricter per-tool or category
    default (the previous ``min()`` across all levels made that impossible), and
    a per-tool declaration is never overridden by a smaller category default.

    ``wall_clock_budget`` (the remaining overall loop budget) is then applied as
    an *unbreakable outer cap*: the winner can never exceed it, so a long
    explicit timeout cannot blow past the caller's overall wall-clock budget.
    """
    explicit = _coerce_positive_timeout(explicit_timeout)
    budget = _coerce_positive_timeout(wall_clock_budget)

    if tool_registry is None:
        base = explicit
    else:
        tool_def = tool_registry.get(tool_call.name)
        if tool_def is None:
            base = explicit
        else:
            per_tool = _coerce_positive_timeout(getattr(tool_def, "timeout_seconds", None))
            category = _coerce_positive_timeout(
                tool_registry.category_default_timeout(tool_def.category)
            )
            # First-wins: explicit per-run > per-tool declaration > category default.
            base = (
                explicit
                if explicit is not None
                else (per_tool if per_tool is not None else category)
            )

    if base is None:
        # No explicit/per-tool/category limit; the wall-clock budget governs.
        return budget
    if budget is not None:
        return min(base, budget)
    return base


def _compact_news_for_model(tool_name: str, model_result: str) -> str:
    """Compact the sanitized model copy only. Preserve raw results for other callers."""
    if tool_name not in {"search_comprehensive_intel", "search_stock_news"}:
        return model_result
    try:
        payload = json.loads(model_result)
    except (TypeError, ValueError):
        return model_result
    if not isinstance(payload, dict):
        return model_result
    if tool_name == "search_comprehensive_intel":
        report = payload.get("report")
        if not isinstance(report, str) or not report.strip() or not isinstance(payload.get("dimensions"), dict):
            return model_result
        payload.pop("dimensions")
    else:
        articles = payload.get("results")
        if not isinstance(articles, list):
            return model_result
        changed = False
        for item in articles:
            snippet = item.get("snippet") if isinstance(item, dict) else None
            if isinstance(snippet, str) and len(snippet) > 320:
                item["snippet"] = snippet[:319] + "…"
                changed = True
        if not changed:
            return model_result
    return json.dumps(payload, ensure_ascii=False)


def _execute_tools(
    tool_calls,
    tool_registry: ToolRegistry,
    step: int,
    progress_callback: Optional[Callable],
    tool_calls_log: List[Dict[str, Any]],
    non_retriable_tool_results: Optional[Dict[str, str]] = None,
    tool_call_timeout_seconds: Optional[float] = None,
    tool_wait_timeout_seconds: Optional[float] = None,
    stock_scope: Optional[StockScope] = None,
    failure_ledger: Optional[ToolFailureLedger] = None,
) -> List[Dict[str, Any]]:
    """Execute one or more tool calls, returning ordered result dicts.

    Coordinator-owned mutation invariant (Issue #1655 P5):
    - Workers execute prepared calls without mutating ``non_retriable_tool_results``
      or ``failure_ledger``.
    - Only the coordinator commits accepted completions/timeouts, discarding late
      completions from abandoned workers.
    - Each returned dict preserves exact raw ``result_str`` and carries an
      independently constructed safe ``model_result_str`` for LLM history.
    """

    def _exec_prepared(prepared: _PreparedToolCall) -> _ToolExecutionObservation:
        raise_if_stock_cancelled()
        return _execute_prepared_tool_call(prepared)

    def _emit_tool_done_and_record(
        tc_item,
        *,
        result_str: str,
        model_result_str: str,
        success: bool,
        dur: float,
        cached: bool,
        timed_out: bool,
        guard_result: Optional[Dict[str, Any]],
    ) -> Tuple[str, str, bool]:
        if progress_callback:
            summary = _summarize_tool_result(
                tc_item.name,
                tc_item.arguments,
                result_str,
                success=success,
                timed_out=bool(timed_out),
                guarded=guard_result is not None,
            )
            progress_callback(stream_event(
                "tool_done",
                step=step,
                tool=tc_item.name,
                success=success,
                duration=dur,
                summary=summary,
            ))
        log_entry = {
            "step": step, "tool": tc_item.name, "arguments": tc_item.arguments,
            "success": success, "duration": dur, "result_length": len(result_str),
            "cached": cached,
        }
        call_id = getattr(tc_item, "id", None)
        if call_id:
            log_entry["tool_call_id"] = call_id
        if timed_out:
            log_entry["timeout"] = True
        if guard_result is not None:
            log_entry.update({
                "guarded": True,
                "expected_stock_code": guard_result.get("expected_stock_code"),
                "requested_stock_code": guard_result.get("requested_stock_code"),
                "allowed_stock_codes": guard_result.get("allowed_stock_codes", []),
            })
        tool_calls_log.append(log_entry)
        if success:
            model_result_str = _compact_news_for_model(tc_item.name, model_result_str)
        results.append({
            "tc": tc_item,
            "result_str": result_str,
            "model_result_str": model_result_str,
        })
        return result_str, model_result_str, success

    def _commit_observation(
        tc_item,
        prepared: _PreparedToolCall,
        *,
        timed_out: bool,
        timeout_s: Optional[float] = None,
        obs: Optional[_ToolExecutionObservation] = None,
        suppressed_raw_str: Optional[str] = None,
        suppressed_model_str: Optional[str] = None,
    ) -> Tuple[str, str, bool]:
        """Commit one accepted outcome on the coordinator thread."""
        if suppressed_raw_str is not None:
            result_str = suppressed_raw_str
            model_result_str = suppressed_model_str or suppressed_raw_str
            success = False
            dur = 0.0
            cached = True
            guard_result = None
            if failure_ledger is not None:
                failure_ledger.record_suppressed(prepared.cache_key)
        elif obs is not None:
            result_str = obs.result_str
            success = obs.ok
            dur = obs.duration
            cached = obs.cached
            guard_result = obs.guard_result
            if non_retriable_tool_results is not None and obs.cache_key:
                if success:
                    # Keep cache and ledger atomically synchronized on accepted recovery.
                    non_retriable_tool_results.pop(obs.cache_key, None)
                elif not cached and obs.is_non_retriable:
                    non_retriable_tool_results[obs.cache_key] = result_str
            if failure_ledger is not None:
                _, model_result_str, _ = failure_ledger.record_outcome(
                    tool_name=prepared.semantic_tool_name,
                    arguments=tc_item.arguments,
                    raw_result=obs.raw_result,
                    raw_result_str=result_str,
                    ok=success,
                    timed_out=False,
                    cached=cached,
                    guard_result=guard_result,
                    exception_type_name=obs.exception_type_name,
                    cache_key=obs.cache_key,
                    registered_param_names=obs.registered_param_names,
                    resolved_identity=obs.resolved_identity,
                    is_side_effecting=obs.is_side_effecting,
                    is_known_tool=prepared.is_known_tool,
                )
            else:
                _, err_t, _, _ = classify_tool_outcome(
                    tool_name=prepared.semantic_tool_name,
                    raw_result=obs.raw_result,
                    ok=success,
                    timed_out=False,
                    guard_result=guard_result,
                    exception_type_name=obs.exception_type_name,
                    is_known_tool=prepared.is_known_tool,
                )
                model_result_str = build_safe_model_tool_result(
                    raw_result=obs.raw_result,
                    raw_result_str=result_str,
                    ok=success,
                    error_type=err_t,
                    retriable=not obs.is_non_retriable,
                    timed_out=False,
                    guard_result=guard_result,
                )
        else:
            effective_timeout_s = float(timeout_s or 0.0)
            result_str = _build_timeout_result_payload(
                tc_item.name,
                tc_item.arguments,
                effective_timeout_s,
                non_retriable_tool_results,
                cache_key=prepared.cache_key,
                stock_scope=stock_scope,
            )
            success = False
            dur = round(effective_timeout_s, 2)
            cached = False
            guard_result = None
            raw_timeout_obj = {
                "error": f"Tool execution timed out after {effective_timeout_s:.2f}s",
                "timeout": True,
                "retriable": False,
            }
            if failure_ledger is not None:
                _, model_result_str, _ = failure_ledger.record_outcome(
                    tool_name=prepared.semantic_tool_name,
                    arguments=tc_item.arguments,
                    raw_result=raw_timeout_obj,
                    raw_result_str=result_str,
                    ok=False,
                    timed_out=True,
                    cached=False,
                    guard_result=None,
                    exception_type_name=None,
                    cache_key=prepared.cache_key,
                    registered_param_names=prepared.registered_param_names,
                    resolved_identity=prepared.identity,
                    is_side_effecting=prepared.is_side_effecting,
                    is_known_tool=prepared.is_known_tool,
                )
            else:
                model_result_str = build_safe_model_tool_result(
                    raw_result=raw_timeout_obj,
                    raw_result_str=result_str,
                    ok=False,
                    error_type=None,
                    retriable=False,
                    timed_out=True,
                )

        return _emit_tool_done_and_record(
            tc_item,
            result_str=result_str,
            model_result_str=model_result_str,
            success=success,
            dur=dur,
            cached=cached,
            timed_out=bool(timed_out),
            guard_result=guard_result,
        )

    results: List[Dict[str, Any]] = []
    if not tool_calls:
        return results

    # Coordinator pre-flight: emit tool_start, prepare scope/key once, enforce ledger
    # admission before legacy cache/guard re-execution, and coalesce duplicate exact keys.
    eligible_entries: List[Tuple[int, Any, _PreparedToolCall, Optional[float]]] = []
    in_batch_leaders: Dict[str, int] = {}
    batch_followers: Dict[int, List[Tuple[Any, _PreparedToolCall]]] = {}

    for idx, tc in enumerate(tool_calls):
        per_tool_timeout = _resolve_per_tool_timeout(
            tc, tool_registry, tool_call_timeout_seconds, tool_wait_timeout_seconds,
        )
        if progress_callback:
            progress_callback(stream_event("tool_start", step=step, tool=tc.name))

        prepared = _prepare_runner_tool_call(
            tool_call=tc,
            tool_registry=tool_registry,
            stock_scope=stock_scope,
        )

        # 1. Ledger admission check FIRST (handles terminal failures, duplicate non-strict
        #    guard hits, retry-budget exhaustion, and cooldown without re-classification).
        if failure_ledger is not None and prepared.cache_key:
            allowed, supp_raw, supp_model, _ = failure_ledger.check_admission(prepared.cache_key)
            if not allowed:
                _commit_observation(
                    tc,
                    prepared,
                    timed_out=False,
                    suppressed_raw_str=supp_raw,
                    suppressed_model_str=supp_model,
                )
                continue

        # 2. Scope guard rejection (first occurrence or strict unkeyed guard; never enters pool)
        if prepared.guard_result is not None:
            obs = _execute_prepared_tool_call(prepared)
            _commit_observation(tc, prepared, timed_out=False, obs=obs)
            continue

        # 3. Legacy non-retriable cache fallback (active when failure_ledger is None or pre-seeded)
        if (
            prepared.cache_key
            and non_retriable_tool_results is not None
            and prepared.cache_key in non_retriable_tool_results
        ):
            obs = _execute_prepared_tool_call(
                prepared,
                cached_non_retriable_str=non_retriable_tool_results[prepared.cache_key],
            )
            _commit_observation(tc, prepared, timed_out=False, obs=obs)
            continue

        # 4. In-batch duplicate exact-key coalescing (initial calls and retries alike when
        #    failure_ledger is active, preventing first-batch duplicates from bypassing budgets).
        if failure_ledger is not None and prepared.cache_key:
            if prepared.cache_key in in_batch_leaders:
                leader_idx = in_batch_leaders[prepared.cache_key]
                batch_followers.setdefault(leader_idx, []).append((tc, prepared))
                continue
            in_batch_leaders[prepared.cache_key] = idx

        eligible_entries.append((idx, tc, prepared, per_tool_timeout))

    if not eligible_entries:
        return results

    def _replay_followers(leader_idx: int, raw_str: str, model_str: str, succeeded: bool) -> None:
        for follower_tc, follower_prep in batch_followers.get(leader_idx, ()):
            if succeeded:
                # Reuse the leader's already-sanitized model_str directly without re-parsing
                # or re-running failure classification.
                _emit_tool_done_and_record(
                    follower_tc,
                    result_str=raw_str,
                    model_result_str=model_str,
                    success=True,
                    dur=0.0,
                    cached=True,
                    timed_out=False,
                    guard_result=None,
                )
            else:
                _commit_observation(
                    follower_tc,
                    follower_prep,
                    timed_out=False,
                    suppressed_raw_str=raw_str,
                    suppressed_model_str=model_str,
                )

    # Fast path: a single eligible tool with no resolved timeout runs inline (no thread).
    if len(eligible_entries) == 1 and not (eligible_entries[0][3] and eligible_entries[0][3] > 0):
        leader_idx, tc, prepared, _ = eligible_entries[0]
        parent_inline_data = get_current_data_evidence()
        staged_inline_data: Optional[AgentDataEvidenceAccumulator] = None
        inline_data_token = None
        if parent_inline_data is not None:
            staged_inline_data = AgentDataEvidenceAccumulator()
            inline_data_token = set_data_evidence_accumulator(staged_inline_data)
        try:
            inline_obs = _exec_prepared(prepared)
        finally:
            if inline_data_token is not None:
                reset_data_evidence_scope(inline_data_token)
        raw_str, model_str, ok = _commit_observation(
            tc,
            prepared,
            timed_out=False,
            obs=inline_obs,
        )
        if ok and parent_inline_data is not None and staged_inline_data is not None:
            parent_inline_data.merge_from(staged_inline_data)
        _replay_followers(leader_idx, raw_str, model_str, ok)
        return results

    pool_size = min(len(eligible_entries), 5)
    abandoned_tools = threading.Event()
    pool = stock_child_thread_pool(pool_size, "agent-tool", abandon_workers_when=abandoned_tools)
    stock_token = get_current_stock_cancellation()
    parent_news_evidence = get_current_news_evidence()
    parent_data_evidence = get_current_data_evidence()
    worker_lock = threading.Lock()
    active_timed_out_workers = [0]
    futures: Dict[Any, Tuple[int, Any, _PreparedToolCall]] = {}
    cancel_of: Dict[Any, threading.Event] = {}
    staged_news_of: Dict[Any, NewsEvidenceAccumulator] = {}
    staged_data_of: Dict[Any, AgentDataEvidenceAccumulator] = {}
    deadline_of: Dict[Any, List[Optional[float]]] = {}
    worker_state_of: Dict[Any, Dict[str, bool]] = {}
    timeout_of: Dict[Any, float] = {}
    timeout_triggered = False

    def _exec_with_deadline(
        prepared_item: _PreparedToolCall,
        per_tool_timeout: Optional[float],
        deadline_holder: List[Optional[float]],
        w_state: Dict[str, bool],
    ) -> Tuple[_ToolExecutionObservation, float]:
        with worker_lock:
            w_state["started"] = True
        if per_tool_timeout and per_tool_timeout > 0:
            deadline_holder[0] = time.monotonic() + per_tool_timeout
        try:
            obs_item = _exec_prepared(prepared_item)
            return obs_item, time.monotonic()
        finally:
            with worker_lock:
                w_state["exited"] = True
                if w_state["abandoned"]:
                    active_timed_out_workers[0] = max(0, active_timed_out_workers[0] - 1)

    try:
        for leader_idx, tc, prepared, per_tool_timeout in eligible_entries:
            cancel_event = threading.Event()
            ctx = contextvars.copy_context()
            ctx.run(TOOL_CANCEL_EVENT.set, cancel_event)
            staged_news: Optional[NewsEvidenceAccumulator] = None
            if parent_news_evidence is not None:
                staged_news = NewsEvidenceAccumulator()
                ctx.run(set_news_evidence_accumulator, staged_news)
            staged_data: Optional[AgentDataEvidenceAccumulator] = None
            if parent_data_evidence is not None:
                staged_data = AgentDataEvidenceAccumulator()
                ctx.run(set_data_evidence_accumulator, staged_data)
            deadline_holder: List[Optional[float]] = [None]
            w_state = {"started": False, "exited": False, "abandoned": False}
            if stock_token is not None:
                ctx.run(track_stock_worker_abandonment, cancel_event)
            fut = pool.submit(
                ctx.run,
                _exec_with_deadline,
                prepared,
                per_tool_timeout,
                deadline_holder,
                w_state,
            )
            futures[fut] = (leader_idx, tc, prepared)
            cancel_of[fut] = cancel_event
            if staged_news is not None:
                staged_news_of[fut] = staged_news
            if staged_data is not None:
                staged_data_of[fut] = staged_data
            timeout_of[fut] = per_tool_timeout or 0.0
            deadline_of[fut] = deadline_holder
            worker_state_of[fut] = w_state

        batch_deadline = (
            time.monotonic() + tool_wait_timeout_seconds
            if tool_wait_timeout_seconds and tool_wait_timeout_seconds > 0
            else None
        )
        pending = set(futures)
        pool_exhausted_since: Optional[float] = None

        def _is_completion_timely(fut_item: Any, completed_at: float) -> bool:
            holder = deadline_of.get(fut_item)
            deadline = holder[0] if holder is not None else None
            if deadline is not None and completed_at > deadline:
                return False
            if batch_deadline is not None and completed_at > batch_deadline:
                return False
            return True

        def _commit_timeout_for_future(fut_item: Any) -> None:
            nonlocal timeout_triggered
            cancel_of[fut_item].set()
            timeout_triggered = True
            fut_item.cancel()
            w_state = worker_state_of[fut_item]
            with worker_lock:
                if w_state["started"] and not w_state["exited"] and not w_state["abandoned"]:
                    w_state["abandoned"] = True
                    active_timed_out_workers[0] += 1
            timeout_s = timeout_of.get(fut_item) or (tool_wait_timeout_seconds or 0.0)
            leader_idx, tc_item, prep_item = futures[fut_item]
            logger.warning(
                "Tool '%s' timed out after %.2fs at step %d",
                prep_item.semantic_tool_name,
                timeout_s,
                step,
            )
            raw_str, model_str, ok = _commit_observation(
                tc_item,
                prep_item,
                timed_out=True,
                timeout_s=timeout_s,
            )
            _replay_followers(leader_idx, raw_str, model_str, ok)

        def _commit_completed_future(fut_item: Any) -> None:
            obs_item, completed_at = fut_item.result()
            if not _is_completion_timely(fut_item, completed_at):
                _commit_timeout_for_future(fut_item)
                return
            staged_news = staged_news_of.get(fut_item)
            if parent_news_evidence is not None and staged_news is not None:
                parent_news_evidence.merge_from(staged_news)
            leader_idx, tc_item, prep_item = futures[fut_item]
            raw_str, model_str, ok = _commit_observation(
                tc_item,
                prep_item,
                timed_out=False,
                obs=obs_item,
            )
            staged_data = staged_data_of.get(fut_item)
            if ok and parent_data_evidence is not None and staged_data is not None:
                parent_data_evidence.merge_from(staged_data)
            _replay_followers(leader_idx, raw_str, model_str, ok)

        while pending:
            raise_if_stock_cancelled()
            now = time.monotonic()
            deadlines = []
            for f in pending:
                holder = deadline_of.get(f)
                if holder is not None and holder[0] is not None:
                    deadlines.append(holder[0])
            if batch_deadline is not None:
                deadlines.append(batch_deadline)

            with worker_lock:
                wedged_count = active_timed_out_workers[0]
            has_unstarted = any(
                deadline_of.get(f, [None])[0] is None and not worker_state_of[f]["started"]
                for f in pending
            )
            if wedged_count >= pool_size and has_unstarted:
                if pool_exhausted_since is None:
                    pool_exhausted_since = now
                max_queued_timeout = max((timeout_of.get(f, 0.0) for f in pending), default=0.0)
                starvation_grace_s = max(0.5, min(5.0, (max_queued_timeout or 0.5) * 3.0))
                deadlines.append(pool_exhausted_since + starvation_grace_s)
            else:
                pool_exhausted_since = None

            next_deadline = min(deadlines) if deadlines else None
            if next_deadline is not None:
                wait_timeout = max(0.0, next_deadline - now)
            elif any(timeout_of.get(f, 0.0) > 0 for f in pending):
                wait_timeout = 0.01
            else:
                wait_timeout = None
            if stock_token is not None:
                wait_timeout = min(wait_timeout, 0.05) if wait_timeout is not None else 0.05
            done, _ = wait(pending, timeout=wait_timeout, return_when=FIRST_COMPLETED)
            raise_if_stock_cancelled()
            for fut in sorted(done, key=lambda f: futures[f][0]):
                pending.discard(fut)
                _commit_completed_future(fut)

            now = time.monotonic()
            with worker_lock:
                wedged_count = active_timed_out_workers[0]
            for fut in sorted(list(pending), key=lambda f: futures[f][0]):
                if fut.done():
                    # A worker that finished on time while another callback ran must be evaluated
                    # against its recorded completion timestamp, not falsely timed out.
                    pending.discard(fut)
                    _commit_completed_future(fut)
                    continue
                holder = deadline_of.get(fut)
                deadline = holder[0] if holder is not None else None
                expired = (deadline is not None and now >= deadline) or (
                    batch_deadline is not None and now >= batch_deadline
                )
                if not expired and wedged_count >= pool_size and pool_exhausted_since is not None:
                    if deadline is None and not worker_state_of[fut]["started"]:
                        queued_grace = max(0.5, min(5.0, (timeout_of.get(fut, 0.0) or 0.5) * 3.0))
                        if now >= pool_exhausted_since + queued_grace:
                            expired = True
                if not expired:
                    continue
                pending.discard(fut)
                _commit_timeout_for_future(fut)
    finally:
        for fut, cancel_event in cancel_of.items():
            if not fut.done():
                cancel_event.set()
                timeout_triggered = True
        if timeout_triggered:
            abandoned_tools.set()
        pool.shutdown(wait=not timeout_triggered, cancel_futures=True)

    return results
