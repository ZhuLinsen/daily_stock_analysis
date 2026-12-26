# -*- coding: utf-8 -*-
"""
BaseAgent — abstract base for all specialised agents.

Every agent in the multi-agent pipeline inherits from this class and
implements :meth:`run`.  The base class provides shared utilities:
tool-subset selection, prompt assembly, LLM invocation via the shared
runner, and structured opinion output.
"""

from __future__ import annotations

import json
import logging
import math
import time
from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, List, Optional

from src.agent.llm_adapter import LLMToolAdapter
from src.agent.memory import AgentMemory
from src.agent.protocols import (
    AgentContext,
    AgentOpinion,
    StageFailureReason,
    StageResult,
    StageStatus,
)
from src.agent.runner import RunLoopResult, run_agent_loop
from src.agent.skills.defaults import extract_skill_id
from src.agent.stock_scope import sanitize_portfolio_context_for_llm
from src.agent.tools.registry import ToolRegistry
from src.market_phase_prompt import format_market_phase_prompt_section
from src.market_structure_prompt import format_market_structure_prompt_section
from src.report_language import normalize_report_language
from src.services.daily_market_context import format_daily_market_context_prompt_section

logger = logging.getLogger(__name__)


def coerce_finite_float(raw: Any) -> Optional[float]:
    """Parse a finite float from scalar input, rejecting booleans and non-finite values."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        candidate: Any = stripped
    else:
        candidate = raw
    try:
        val = float(candidate)
    except (OverflowError, TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def coerce_confidence(
    raw: Any,
    *,
    default: float = 0.5,
    scale: float = 1.0,
    present: bool = True,
) -> tuple[float, bool]:
    """Coerce a raw confidence/score input to ``(clamped_0_to_1, input_valid)``."""
    if not present:
        return (default, False)
    val = coerce_finite_float(raw)
    if val is None or scale <= 0 or not math.isfinite(scale):
        return (default, False)
    scaled = val / scale
    is_numeric_input = isinstance(raw, (int, float)) and not isinstance(raw, bool)
    input_valid = is_numeric_input and (0.0 <= scaled <= 1.0)
    return (max(0.0, min(1.0, scaled)), input_valid)


def coerce_text(
    raw: Any,
    *,
    default: str = "",
    fallback_on_empty: bool = False,
) -> str:
    """Coerce an optional scalar value to text without crashing on None or containers."""
    if raw is None:
        return default
    if isinstance(raw, str):
        return raw if (raw.strip() or not fallback_on_empty) else default
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        if coerce_finite_float(raw) is None:
            return default
        return str(raw)
    return default


def coerce_str_list(raw: Any) -> List[str]:
    """Coerce a list or single string into non-empty strings without char iteration."""
    if isinstance(raw, str):
        text = raw.strip()
        return [text] if text else []
    if isinstance(raw, list):
        return [item.strip() for item in raw if isinstance(item, str) and item.strip()]
    return []


def coerce_key_levels(raw: Any) -> Dict[str, float]:
    """Extract finite numeric price levels from a dict-shaped key_levels payload."""
    if not isinstance(raw, dict):
        return {}
    levels: Dict[str, float] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k.strip():
            continue
        num = coerce_finite_float(v)
        if num is not None:
            levels[k] = num
    return levels


class BaseAgent(ABC):
    """Abstract base for all specialised agents.

    Subclasses **must** implement:
    - :pyattr:`agent_name` — unique agent identifier
    - :meth:`system_prompt` — return the LLM system prompt
    - :meth:`build_user_message` — construct the user message for the LLM

    Subclasses **may** override:
    - :pyattr:`tool_names` — restrict which tools the agent can access
    - :pyattr:`max_steps` — per-agent step limit  (default 6)
    - :meth:`post_process` — transform the raw LLM text into an :class:`AgentOpinion`
    """

    # Subclass overrides
    agent_name: str = "base"
    tool_names: Optional[List[str]] = None  # None → all tools available
    max_steps: int = 6

    def __init__(
        self,
        tool_registry: ToolRegistry,
        llm_adapter: LLMToolAdapter,
        skill_instructions: str = "",
        technical_skill_policy: str = "",
    ):
        self.tool_registry = tool_registry
        self.llm_adapter = llm_adapter
        self.skill_instructions = skill_instructions
        self.technical_skill_policy = technical_skill_policy
        self.memory = AgentMemory.from_config()

    # -----------------------------------------------------------------
    # Abstract interface
    # -----------------------------------------------------------------

    @abstractmethod
    def system_prompt(self, ctx: AgentContext) -> str:
        """Build the system prompt for this agent."""

    @abstractmethod
    def build_user_message(self, ctx: AgentContext) -> str:
        """Build the user message sent to the LLM."""

    # -----------------------------------------------------------------
    # Default hook for structured output
    # -----------------------------------------------------------------

    def post_process(self, ctx: AgentContext, raw_text: str) -> Optional[AgentOpinion]:
        """Extract a structured :class:`AgentOpinion` from the raw LLM text.

        Default: returns ``None`` (the raw text is still stored in
        ``StageResult.meta["raw_text"]``).  Subclasses that produce
        analysis opinions should override this.
        """
        return None

    def _format_json_output_language_instruction(
        self,
        ctx: AgentContext,
        *,
        enum_fields: str = "",
    ) -> str:
        """Build a shared output-language section for structured-JSON sub-agents."""
        lang = normalize_report_language(ctx.meta.get("report_language", "zh"))
        enum_en = (
            f"- Canonical enum fields ({enum_fields}) must remain exact lowercase ASCII tokens.\n"
            if enum_fields
            else ""
        )
        enum_zh = (
            f"- 枚举字段（{enum_fields}）必须保持约定的英文小写标识。\n"
            if enum_fields
            else ""
        )
        if lang == "en":
            return (
                "\n## Output Language\n"
                "- Keep every JSON key unchanged.\n"
                f"{enum_en}"
                "- Write all human-readable string values (e.g. reasoning, alerts, descriptions, summaries) in English.\n"
            )
        if lang == "ko":
            return (
                "\n## Output Language\n"
                "- Keep every JSON key unchanged.\n"
                f"{enum_en}"
                "- Write all human-readable string values (e.g. reasoning, alerts, descriptions, summaries) in Korean (한국어).\n"
            )
        return (
            "\n## 输出语言\n"
            "- 所有 JSON 键名保持不变。\n"
            f"{enum_zh}"
            "- 所有人类可读文本值（如 reasoning、alerts、descriptions、summary）必须使用中文。\n"
        )

    # -----------------------------------------------------------------
    # Execution
    # -----------------------------------------------------------------

    def run(
        self,
        ctx: AgentContext,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        timeout_seconds: Optional[float] = None,
    ) -> StageResult:
        """Execute this agent and return a :class:`StageResult`.

        Steps:
        1. Build system + user messages.
        2. Optionally inject pre-fetched data from ``ctx.data``.
        3. Delegate to :func:`run_agent_loop`.
        4. Call :meth:`post_process` to produce an opinion.
        5. Append the opinion to ``ctx.opinions``.
        """
        from src.agent.news_evidence import (
            NewsEvidenceAccumulator, get_current_news_evidence, reset_news_evidence_scope,
            set_news_evidence_accumulator,
        )

        t0 = time.time()
        result = StageResult(stage_name=self.agent_name, status=StageStatus.RUNNING)
        parent = get_current_news_evidence()
        stage = None
        token = None

        try:
            messages = self._build_messages(ctx)
            # The decision prompt is assembled above, after all parallel opinions
            # have been joined. Attribute other stages' tool calls independently.
            if parent is not None and self.agent_name != "decision":
                stage = NewsEvidenceAccumulator()
                token = set_news_evidence_accumulator(stage)

            # Restrict tools if the agent declares a subset
            registry = self._filtered_registry()

            from src.agent.tool_semantics import ToolFailureFact, normalize_task_type

            task_type = normalize_task_type(
                ctx.meta.get("task_type"),
                agent_name=self.agent_name,
            )
            upstream_failures = (
                tuple(
                    item
                    for item in (ctx.meta.get("tool_failures") or ())
                    if type(item) is ToolFailureFact
                )
                if self.agent_name in {"decision", "risk"}
                else ()
            )
            loop_result: RunLoopResult = run_agent_loop(
                messages=messages,
                tool_registry=registry,
                llm_adapter=self.llm_adapter,
                max_steps=self.max_steps,
                progress_callback=progress_callback,
                max_wall_clock_seconds=timeout_seconds,
                stock_scope=ctx.meta.get("stock_scope"),
                emit_stage_events=False,
                task_type=task_type,
                upstream_tool_failures=upstream_failures,
            )

            result.tokens_used = loop_result.total_tokens
            result.tool_calls_count = len(loop_result.tool_calls_log)
            # Keep compatibility with lightweight test doubles and legacy
            # adapters that predate RunLoopResult.total_steps.
            result.total_steps = getattr(loop_result, "total_steps", 0)
            result.meta["raw_text"] = loop_result.content
            result.meta["models_used"] = loop_result.models_used
            result.meta["tool_calls_log"] = loop_result.tool_calls_log
            stage_tool_failures = tuple(
                item
                for item in (getattr(loop_result, "tool_failures", ()) or ())
                if type(item) is ToolFailureFact
            )
            if stage_tool_failures:
                result.meta["tool_failures"] = stage_tool_failures
            failure_reason = getattr(loop_result, "failure_reason", None)
            result.failure_reason = failure_reason

            if not loop_result.success:
                result.status = StageStatus.FAILED
                result.error = loop_result.error or "Agent loop did not produce a final answer"
                result.failure_reason = failure_reason or StageFailureReason.STAGE_FAILURE
                return result

            # Post-process into structured opinion
            opinion = self.post_process(ctx, loop_result.content)
            if opinion is not None:
                opinion.agent_name = self.agent_name
                opinion.source_evidence_ids = tuple(dict.fromkeys(
                    f"tool:{entry['tool_call_id']}"
                    for entry in loop_result.tool_calls_log
                    if entry.get("success") and entry.get("tool_call_id")
                ))
                self._apply_memory_calibration(ctx, opinion, result)
                ctx.add_opinion(opinion)
                result.opinion = opinion

            result.status = StageStatus.COMPLETED

        except TimeoutError as exc:
            logger.error("[%s] execution timed out: %s", self.agent_name, exc, exc_info=True)
            result.status = StageStatus.FAILED
            result.error = str(exc)
            result.failure_reason = StageFailureReason.TIMEOUT
        except Exception as exc:
            logger.error("[%s] execution failed: %s", self.agent_name, exc, exc_info=True)
            result.status = StageStatus.FAILED
            result.error = str(exc)
            result.failure_reason = StageFailureReason.STAGE_FAILURE
        finally:
            if stage is not None and parent is not None:
                reset_news_evidence_scope(token)
                parent.finish_stage(stage, result.opinion if result.status == StageStatus.COMPLETED else None)
            result.duration_s = round(time.time() - t0, 2)

        return result

    # -----------------------------------------------------------------
    # Internal helpers
    # -----------------------------------------------------------------

    def _build_messages(self, ctx: AgentContext) -> List[Dict[str, Any]]:
        """Assemble the initial messages list for the LLM."""
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt(ctx)},
        ]
        scope = ctx.meta.get("stock_scope")
        strict_chat = scope is not None and scope.strict
        if strict_chat:
            messages[0]["content"] += (
                "\n\n[Server-confirmed Chat scope]\n"
                + json.dumps(scope.as_log_payload(), ensure_ascii=False)
                + "\nAn empty main object is intentional, not missing input. Do not select a main "
                "stock from history or from the allowed comparison set. Use only the allowed identities "
                "for stock tools. With an empty allowed set, answer the general question without stock tools."
            )

        history = ctx.meta.get("conversation_history")
        if isinstance(history, list):
            for message in history:
                if not isinstance(message, dict):
                    continue
                role = message.get("role")
                content = message.get("content")
                if role in {"user", "assistant", "system"} and isinstance(content, str) and content:
                    messages.append({"role": role, "content": content})

        report_language = normalize_report_language(ctx.meta.get("report_language", "zh"))
        market_phase_section = format_market_phase_prompt_section(
            ctx.meta.get("market_phase_context"),
            report_language=report_language,
        )
        if market_phase_section:
            messages.append({"role": "user", "content": market_phase_section})

        daily_market_context_section = format_daily_market_context_prompt_section(
            ctx.meta.get("daily_market_context"),
            report_language=report_language,
        )
        if daily_market_context_section:
            messages.append({"role": "user", "content": daily_market_context_section})

        market_structure_section = format_market_structure_prompt_section(
            ctx.meta.get("market_structure_context"),
            report_language=report_language,
        )
        if market_structure_section:
            messages.append({"role": "user", "content": market_structure_section})

        analysis_context_pack_summary = ctx.meta.get("analysis_context_pack_summary")
        if isinstance(analysis_context_pack_summary, str) and analysis_context_pack_summary:
            messages.append({"role": "user", "content": analysis_context_pack_summary})
        analysis_memory_section = ctx.meta.get("analysis_memory_section")
        if isinstance(analysis_memory_section, str) and analysis_memory_section.strip():
            messages.append({"role": "user", "content": analysis_memory_section})

        # Inject pre-fetched data as a synthetic assistant context
        cached_data = self._inject_cached_data(ctx)
        if cached_data:
            messages.append({"role": "user", "content": cached_data})
            messages.append({"role": "assistant", "content": "Understood, I have the pre-fetched data. Proceeding with analysis."})

        if strict_chat and not ctx.stock_code:
            user_message = f"Current Chat question: {ctx.query}\nNo main object is confirmed. Apply your stage to this question within the server-confirmed scope."
        else:
            user_message = self.build_user_message(ctx)
        messages.append({"role": "user", "content": user_message})
        return messages

    def _inject_cached_data(self, ctx: AgentContext) -> str:
        """Build a context string from already-fetched data in ``ctx.data``.

        This avoids redundant tool calls when earlier stages have already
        fetched the data this agent needs.
        """
        import json
        parts: List[str] = []
        for key, value in ctx.data.items():
            if (self.agent_name == "decision" and key == "intel_opinion"
                    and any(op.raw_data is value for op in ctx.opinions)):
                # DecisionAgent includes this exact opinion in the evidence chain.
                continue
            if value is not None:
                payload = (
                    sanitize_portfolio_context_for_llm(value)
                    if key == "portfolio_context"
                    else value
                )
                if payload is None:
                    continue
                try:
                    serialised = json.dumps(payload, ensure_ascii=False, default=str)
                except (TypeError, ValueError):
                    serialised = str(payload)
                # Cap per-field size to avoid overwhelming the context window
                if len(serialised) > 8000:
                    serialised = serialised[:8000] + "...(truncated)"
                parts.append(f"[Pre-fetched: {key}]\n{serialised}")
        memory_context = self._build_memory_context(ctx)
        if memory_context:
            parts.append(memory_context)
        return "\n\n".join(parts) if parts else ""

    def _filtered_registry(self) -> ToolRegistry:
        """Return a ToolRegistry restricted to ``self.tool_names``.

        If ``tool_names`` is None (default), the full registry is returned.
        """
        if self.tool_names is None:
            return self.tool_registry

        from src.agent.tools.registry import ToolRegistry as TR
        # Carry the source registry's category-timeout map so the filtered subset
        # still enforces the per-category ceilings (review OR-COM-7f3d3f5b).
        filtered = TR(category_timeout_map=self.tool_registry.category_timeout_map)
        for name in self.tool_names:
            tool_def = self.tool_registry.get(name)
            if tool_def:
                filtered.register(tool_def)
            else:
                logger.warning("[%s] requested tool '%s' not found in registry", self.agent_name, name)
        return filtered

    def _build_memory_context(self, ctx: AgentContext) -> str:
        """Summarise recent analysis history for prompt injection."""
        if not self.memory.enabled or not ctx.stock_code:
            return ""

        has_structured_memory = bool(str(ctx.meta.get("analysis_memory_section") or "").strip())
        entries = [] if has_structured_memory else self.memory.get_stock_history(ctx.stock_code, limit=3)
        review = self.memory.get_decision_signal_review(ctx.stock_code)
        if not entries and review is None:
            return ""

        sections: List[str] = []
        if entries:
            lines = ["[Memory: recent analysis history]"]
            for entry in entries:
                parts = [
                    entry.date or "unknown_date",
                    f"signal={entry.signal or 'unknown'}",
                    f"sentiment={entry.sentiment_score}",
                ]
                if entry.price_at_analysis:
                    parts.append(f"price={entry.price_at_analysis}")
                if entry.outcome_5d is not None:
                    parts.append(f"outcome_5d={entry.outcome_5d}")
                if entry.outcome_20d is not None:
                    parts.append(f"outcome_20d={entry.outcome_20d}")
                version = getattr(entry, "engine_version", None)
                if version:
                    parts.append(f"backtest_engine={version}")
                days = getattr(entry, "evaluation_days", None)
                if entry.was_correct is not None and days:
                    parts.append(f"was_correct={entry.was_correct} (window={days}d)")
                lines.append("- " + ", ".join(parts))
            lines.append("Use this memory as context only; do not copy it verbatim into the final answer.")
            sections.append("\n".join(lines))
        if review is not None:
            review_lines = [
                "[Memory: decision-signal review]",
                "- " + review.to_prompt_line(),
                "This review is observation-only context; do not treat historical "
                "hit rate as a buy/sell strength signal.",
            ]
            sections.append("\n".join(review_lines))
        return "\n\n".join(sections)

    def _apply_memory_calibration(self, ctx: AgentContext, opinion: AgentOpinion, result: StageResult) -> None:
        """Adjust confidence using historical calibration when enabled."""
        if not self.memory.enabled:
            return

        skill_id = extract_skill_id(self.agent_name)
        calibration = self.memory.get_calibration(
            agent_name=self.agent_name,
            stock_code=ctx.stock_code or None,
            skill_id=skill_id,
        )
        if not calibration.calibrated:
            return

        raw_confidence = opinion.confidence
        opinion.confidence = max(0.0, min(1.0, raw_confidence * calibration.calibration_factor))
        result.meta["memory_calibration"] = {
            "raw_confidence": raw_confidence,
            "calibrated_confidence": opinion.confidence,
            "factor": calibration.calibration_factor,
            "samples": calibration.total_samples,
        }
