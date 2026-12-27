# -*- coding: utf-8 -*-
"""
Multi-provider LLM Tool-Calling Adapter.

Normalizes function-calling / tool-use across all providers into a unified
interface consumed by the AgentExecutor, via LiteLLM.
"""

import copy
import json
import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from src.llm.transport import (
    NativeConfigError,
    can_register_model,
    create_router,
    dispatch_completion,
    get_model_cost,
    register_model,
    resolve_exception_types,
)

from src.config import (
    extra_litellm_params,
    get_api_keys_for_model,
    get_config,
    get_configured_llm_models,
    get_effective_agent_primary_model,
)
from src.agent.litellm_route_resolution import (
    AgentLiteLLMRouteResolution,
    resolve_agent_litellm_route,
)
from src.agent.provider_trace import (
    TRACE_MODEL_KEY,
    TRACE_PROVIDER_KEY,
    resolved_model_provider_identity,
    resolved_provider_namespace,
    trace_model_matches,
)
from src.llm.errors import call_litellm_with_param_recovery
from src.core.stock_execution_context import raise_if_stock_cancelled
from src.llm.backend_registry import (
    AUTO_AGENT_BACKEND_ID,
    GENERATION_ONLY_BACKEND_IDS,
    LITELLM_BACKEND_ID,
    resolve_agent_generation_backend_id,
)
from src.llm.generation_backend import GenerationError, GenerationErrorCode
from src.llm.generation_params import (
    apply_litellm_generation_params,
    resolve_anthropic_max_tokens_for_route,
    resolve_litellm_wire_model,
)
from src.llm.native_resolve import resolve_target_wire_protocols
from src.llm.usage import attach_message_hmacs, extract_usage_payload, normalize_litellm_usage
from src.llm.provider_cache import (
    build_provider_cache_route_context,
    filter_prompt_cache_telemetry,
    normalize_prompt_cache_diagnostics_level,
    resolve_provider_cache_caps,
)

logger = logging.getLogger(__name__)
Router = create_router


def _resolve_litellm_exception(name: str) -> Tuple[type[BaseException], ...]:
    """Return catchable native exception classes for the given error name."""
    return resolve_exception_types(name)


# ============================================================
# Unified response types
# ============================================================

@dataclass
class ToolCall:
    """A single tool call requested by the LLM."""
    id: str
    name: str
    arguments: Dict[str, Any]
    thought_signature: Optional[str] = None
    provider_specific_fields: Dict[str, Any] = field(default_factory=dict)


@dataclass
class LLMResponse:
    """Normalized response from any LLM provider."""
    content: Optional[str] = None          # text response (final answer)
    tool_calls: List[ToolCall] = field(default_factory=list)  # tool calls to execute
    reasoning_content: Optional[str] = None  # Chain-of-thought (CoT) from DeepSeek thinking mode; must be passed back in multi-turn assistant messages; None for other providers
    provider_blocks: List[Dict[str, Any]] = field(default_factory=list)  # Opaque provider content blocks (e.g. Claude thinking/redacted_thinking)
    usage: Dict[str, Any] = field(default_factory=dict)       # token usage info
    provider: str = ""                     # which provider handled this call
    model: str = ""                        # full model name used (e.g. gemini/gemini-4-hydrogen), for report meta
    raw: Any = None                        # raw provider response for debugging
    finish_reason: Optional[str] = None    # normalized stop/finish reason (e.g. "stop", "tool_calls", "length")


# Models that auto-return reasoning_content; do NOT send extra_body (may cause 400).
_AUTO_THINKING_MODELS: List[str] = ["deepseek-reasoner", "deepseek-r1", "qwq"]

# Models that need explicit opt-in via extra_body; payload decoupled from model name.
_OPT_IN_THINKING_MODELS: Dict[str, dict] = {
    "deepseek-chat": {"thinking": {"type": "enabled"}},
}

# Reasoning models whose hidden reasoning can exhaust the whole completion
# budget and return HTTP 200 with empty ``content``. Capping the effort keeps
# the final answer inside ``max_tokens``.
_REASONING_EFFORT_LOW_MODELS: Dict[str, dict] = {
    "minimax-m3.1-flash": {"reasoning_effort": "low"},
}

# Custom model pricing for models not in LiteLLM's built-in price list.
# Official global USD pricing: https://platform.minimax.io/docs/pricing/overview
# - MiniMax-M4: $0.80/M input, $3.10/M output, $0.05/M cache reads (1M context, 262K max output).
# - MiniMax-M4-Highspeed: $1.60/M input, $6.20/M output, $0.10/M cache reads (1M context, 262K max output).
# - MiniMax-M3.1-Flash: $0.15/M input, $0.60/M output, $0.015/M cache reads.
# - MiniMax-M3: $0.3/M input tokens, $1.2/M output tokens for prompts <=512K input
#   tokens. Officially supports up to 1M input tokens with a separate higher
#   price tier for the >512K bucket; we conservatively register only the
#   <=512K bucket here because the cost tracker carries a single per-token
#   price and the higher-tier price is not modeled. Long prompts will be
#   cost-estimated using the <=512K rate; treat the estimate as a floor in
#   that case.
# - MiniMax-M2.7: $0.3/M input tokens, $1.2/M output tokens.
# - MiniMax-M2.5: kept as legacy so existing user configs continue to report
#   accurate cost. Still listed as a Legacy Model on the official pricing
#   page; remove only after we have user-facing migration guidance.
_CUSTOM_MODEL_PRICING: Dict[str, dict] = {
    "MiniMax-M4": {
        "supports_function_calling": True,
        "supports_vision": True,
        "supports_audio_input": False,
        "supports_audio_output": False,
        "context_window": 1000000,
        "max_tokens": 262144,
        "input_cost_per_token": 0.0000008,
        "output_cost_per_token": 0.0000031,
        "cache_read_input_token_cost": 0.00000005,
    },
    "MiniMax-M4-Highspeed": {
        "supports_function_calling": True,
        "supports_vision": True,
        "supports_audio_input": False,
        "supports_audio_output": False,
        "context_window": 1000000,
        "max_tokens": 262144,
        "input_cost_per_token": 0.0000016,
        "output_cost_per_token": 0.0000062,
        "cache_read_input_token_cost": 0.0000001,
    },
    "MiniMax-M3.1-Flash": {
        "supports_function_calling": True,
        "supports_vision": True,
        "supports_audio_input": False,
        "supports_audio_output": False,
        "context_window": 1000000,
        "max_tokens": 524288,
        "input_cost_per_token": 0.00000015,
        "output_cost_per_token": 0.0000006,
        "cache_read_input_token_cost": 0.000000015,
    },
    "MiniMax-M3": {
        "supports_function_calling": True,
        "supports_vision": True,
        "supports_audio_input": False,
        "supports_audio_output": False,
        # Project-conservative bound for the <=512K input-token price tier.
        # MiniMax-M3 supports up to 1M input tokens officially, but pricing
        # changes above 512K; see comment block above.
        "context_window": 512000,
        "max_tokens": 128000,
        "input_cost_per_token": 0.0000003,   # $0.3 / 1M tokens (<=512K input bucket)
        "output_cost_per_token": 0.0000012,   # $1.2 / 1M tokens (<=512K input bucket)
        "cache_read_input_token_cost": 0.00000006,
    },
    "MiniMax-M2.7": {
        "supports_function_calling": True,
        "supports_vision": False,
        "supports_audio_input": False,
        "supports_audio_output": False,
        "context_window": 100000,
        "max_tokens": 10000,
        "input_cost_per_token": 0.0000003,   # $0.3 / 1M tokens
        "output_cost_per_token": 0.0000012,   # $1.2 / 1M tokens
    },
    # Legacy model retained for backward compatibility with existing user
    # configs; values match the previous M2.5 entry to avoid silently
    # zero-costing prior cost estimates.
    "MiniMax-M2.5": {
        "supports_function_calling": True,
        "supports_vision": False,
        "supports_audio_input": False,
        "supports_audio_output": False,
        "context_window": 245760,
        "max_tokens": 8192,
        "input_cost_per_token": 0.0000003,   # $0.3 / 1M tokens (legacy)
        "output_cost_per_token": 0.0000012,   # $1.2 / 1M tokens (legacy)
    },
}

_FALLBACK_MODEL_PRICING: Dict[str, Any] = {
    "supports_function_calling": True,
    "supports_vision": False,
    "supports_audio_input": False,
    "supports_audio_output": False,
    "context_window": 100000,
    "max_tokens": 10000,
    "input_cost_per_token": 0.0,
    "output_cost_per_token": 0.0,
}
_FALLBACK_MODEL_PRICING_REGISTERED: set[str] = set()


def _split_provider_model(model: str) -> Tuple[str, str]:
    normalized = (model or "").strip()
    if not normalized:
        return "", ""
    if "/" in normalized:
        provider, remainder = normalized.split("/", 1)
        return provider.lower(), remainder.strip()
    return "openai", normalized


def _object_to_dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if hasattr(value, "model_dump"):
        try:
            dumped = value.model_dump()
            if isinstance(dumped, dict):
                return dumped
        except Exception:
            pass
    if hasattr(value, "dict"):
        try:
            dumped = value.dict()
            if isinstance(dumped, dict):
                return dumped
        except Exception:
            pass
    result: Dict[str, Any] = {}
    for key in (
        "type",
        "text",
        "content",
        "thinking",
        "signature",
        "data",
        "thought",
        "thoughtSignature",
        "thought_signature",
        "functionCall",
        "encrypted_content",
        "summary",
        "id",
        "name",
        "input",
    ):
        if hasattr(value, key):
            result[key] = getattr(value, key)
    return result


def _provider_specific_fields_from(value: Any) -> Dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    data = _object_to_dict(value)
    return data if isinstance(data, dict) else {}


def _extract_provider_blocks(choice: Any) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Return opaque provider blocks and joined text block content, if present."""
    block_sources = []
    message = getattr(choice, "message", None)
    for owner in (message, choice):
        if owner is None:
            continue
        has_provider_blocks = isinstance(getattr(owner, "provider_blocks", None), list)
        for attr in ("content", "content_blocks", "provider_blocks", "thinking_blocks"):
            if attr == "thinking_blocks" and has_provider_blocks:
                # Avoid duplicating thinking blocks already preserved in ordered provider_blocks.
                continue
            value = getattr(owner, attr, None)
            if isinstance(value, list):
                block_sources.append(value)

    blocks: List[Dict[str, Any]] = []
    text_parts: List[str] = []
    for source in block_sources:
        for raw_block in source:
            block = _object_to_dict(raw_block)
            if not block:
                continue
            blocks.append(block)
            block_type = str(block.get("type") or "")
            text = block.get("text") or block.get("content")
            if block_type == "text" and text:
                text_parts.append(str(text))
    return blocks, ("".join(text_parts).strip() or None)


def _message_trace_matches_target(
    message: Dict[str, Any],
    target_model: Optional[str],
    *,
    target_provider: Optional[str] = None,
) -> bool:
    """Whether provider-specific fields in ``message`` can be sent to target."""
    if not target_model:
        return True
    trace_provider = message.get(TRACE_PROVIDER_KEY)
    trace_model = message.get(TRACE_MODEL_KEY)
    if not trace_provider and not trace_model:
        return True
    return trace_model_matches(
        trace_provider,
        trace_model,
        target_model,
        current_provider=target_provider,
    )


def _model_matches(model: str, entries: List[str]) -> bool:
    """Check if model name matches any entry (exact or prefix with version suffix)."""
    if not model:
        return False
    m = model.lower().strip()
    for e in entries:
        if m == e or m.startswith(e + "-"):
            return True
    return False


def _get_opt_in_payload(model: str, opt_in: Dict[str, dict]) -> Optional[dict]:
    """Return extra_body payload for opt-in thinking models, or None."""
    if not model:
        return None
    m = model.lower().strip()
    for key, payload in opt_in.items():
        if m == key or m.startswith(key + "-"):
            return payload
    return None


def get_thinking_extra_body(model: str) -> Optional[dict]:
    """Return extra_body for thinking mode, or None.

    - Auto-thinking models (_AUTO_THINKING_MODELS: deepseek-reasoner, deepseek-r1, qwq):
      These models automatically return reasoning_content in API responses; sending
      extra_body would cause 400 because the API already enables thinking by default.
      Return None to avoid duplicate activation.
    - Opt-in models (_OPT_IN_THINKING_MODELS: deepseek-chat): Return the activation
      payload to explicitly enable thinking mode.
    - Budget-capped reasoning models (_REASONING_EFFORT_LOW_MODELS: MiniMax-M3.1-Flash):
      Return a low-effort payload so hidden reasoning cannot consume the whole
      completion budget and leave an empty answer.
    - All other models: Return None (no thinking mode).
    """
    if _model_matches(model, _AUTO_THINKING_MODELS):
        return None
    return (
        _get_opt_in_payload(model, _OPT_IN_THINKING_MODELS)
        or _get_opt_in_payload(model, _REASONING_EFFORT_LOW_MODELS)
    )


def merge_thinking_extra_body(
    params: Mapping[str, Any],
    default_extra: Optional[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Merge default thinking/reasoning extra_body without overwriting explicit config.

    Precedence: explicit deployment/request configuration (either inside
    ``extra_body`` or as a matching top-level parameter such as
    ``reasoning_effort`` or ``thinking``) always wins over defaults.
    Returns ``None`` when there is nothing to set or when an existing non-dict
    ``extra_body`` should be left untouched.
    """
    existing_extra = params.get("extra_body")
    if existing_extra is not None and not isinstance(existing_extra, Mapping):
        return None
    merged: Dict[str, Any] = copy.deepcopy(dict(existing_extra)) if isinstance(existing_extra, Mapping) else {}
    if not default_extra:
        return merged if isinstance(existing_extra, Mapping) else None
    added = False
    for key, value in default_extra.items():
        if key in merged or (key in params and params.get(key) is not None):
            continue
        merged[key] = copy.deepcopy(value)
        added = True
    if not added and not isinstance(existing_extra, Mapping):
        return None
    return merged


def apply_thinking_extra_body_to_model_list(
    model_list: Optional[List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Return a copied Router model_list with per-deployment default extra_body merged."""
    prepared: List[Dict[str, Any]] = []
    for entry in model_list or []:
        if not isinstance(entry, dict):
            prepared.append(entry)
            continue
        raw_params = entry.get("litellm_params")
        if not isinstance(raw_params, dict):
            prepared.append(dict(entry))
            continue
        wire_model = str(raw_params.get("model") or entry.get("model_name") or "").strip()
        model_short = wire_model.split("/")[-1] if "/" in wire_model else wire_model
        default_extra = get_thinking_extra_body(model_short)
        if not default_extra:
            prepared.append(dict(entry))
            continue
        merged_extra = merge_thinking_extra_body(raw_params, default_extra)
        if merged_extra is None:
            prepared.append(dict(entry))
            continue
        new_params = dict(raw_params)
        new_params["extra_body"] = merged_extra
        new_entry = dict(entry)
        new_entry["litellm_params"] = new_params
        prepared.append(new_entry)
    return prepared


def resolve_fallback_litellm_wire_models(
    model: str,
    model_list: Optional[List[Dict[str, Any]]] = None,
) -> List[str]:
    """Resolve all wire models reachable from a configured alias."""
    normalized_model = (model or "").strip()
    if not normalized_model:
        return []

    resolved: List[str] = []
    if model_list:
        for entry in model_list:
            if not isinstance(entry, dict):
                continue
            entry_model_name = str(entry.get("model_name", "") or "").strip()
            if not entry_model_name:
                entry_params = entry.get("litellm_params", {}) or {}
                entry_model_name = str(entry_params.get("model") or "").strip()
            if entry_model_name != normalized_model:
                continue

            entry_params = entry.get("litellm_params", {}) or {}
            wire_model = str(entry_params.get("model") or normalized_model).strip()
            if wire_model and wire_model not in resolved:
                resolved.append(wire_model)

    if not resolved:
        wire_model = resolve_litellm_wire_model(normalized_model, model_list)
        if wire_model and wire_model not in resolved:
            resolved.append(wire_model)
    return resolved


# ============================================================
# LLM Tool Adapter
# ============================================================

class LLMToolAdapter:
    """Unified adapter for tool-calling via LiteLLM.

    Supports all providers (Gemini, Anthropic, OpenAI, DeepSeek, etc.) through
    a single litellm.completion() interface with optional Router for multi-key
    load balancing.
    """

    def __init__(self, config=None):
        config = config or get_config()
        self._config = config
        self._router = None          # litellm Router (multi-key primary model)
        self._router_has_merged_extra_body = False
        self._legacy_router_model_list: List[Dict[str, Any]] = []
        self._litellm_available = False
        self._backend_error: Optional[GenerationError] = None
        self._generation_backend_id = ""
        self._route_resolution: AgentLiteLLMRouteResolution = AgentLiteLLMRouteResolution(False)
        self._register_custom_model_pricing()
        self._init_litellm()

    @staticmethod
    def _register_custom_model_pricing() -> None:
        """Register custom model pricing for models not in LiteLLM's built-in price list.

        This prevents cost calculation errors for MiniMax-M2.7 and similar models.
        """
        for model_name, pricing in _CUSTOM_MODEL_PRICING.items():
            try:
                register_model({model_name: pricing})
                logger.debug(f"Registered custom pricing for {model_name}")
            except Exception as e:
                logger.debug(f"Model {model_name} may already be registered or pricing error: {e}")

    def _has_channel_config(self) -> bool:
        """Check if multi-channel config (channels / YAML) is active."""
        return bool(self._config.llm_model_list) and not all(
            e.get('model_name', '').startswith('__legacy_') for e in self._config.llm_model_list
        )

    def _init_litellm(self) -> None:
        """Initialize litellm Router from channels / YAML / legacy keys."""
        config = self._config
        self._router_has_merged_extra_body = False
        self._legacy_router_model_list = []
        try:
            self._generation_backend_id = resolve_agent_generation_backend_id(config)
        except GenerationError as exc:
            self._backend_error = exc
            logger.error("Agent LLM backend configuration error: %s", exc.message)
            return
        if self._generation_backend_id != LITELLM_BACKEND_ID:
            self._backend_error = GenerationError(
                error_code=GenerationErrorCode.UNSUPPORTED_TOOL_CALLING,
                stage="generation",
                retryable=False,
                fallbackable=False,
                backend=self._generation_backend_id,
                provider=self._generation_backend_id,
                details={
                    "field": "AGENT_GENERATION_BACKEND",
                    "requested_backend": self._generation_backend_id,
                    "supported_tool_backend": LITELLM_BACKEND_ID,
                },
            )
            logger.error(
                "Agent LLM backend %s does not support tool calling",
                self._generation_backend_id,
            )
            return

        self._route_resolution = resolve_agent_litellm_route(config)
        litellm_model = self._route_resolution.primary_model or get_effective_agent_primary_model(config)
        if not self._route_resolution.available and litellm_model:
            self._backend_error = GenerationError(
                error_code=GenerationErrorCode.UNSUPPORTED_TOOL_CALLING,
                stage="generation",
                retryable=False,
                fallbackable=False,
                backend=LITELLM_BACKEND_ID,
                provider="agent",
                details={
                    "field": "AGENT_LITELLM_MODEL",
                    "reason": self._route_resolution.reason,
                    "primary_model": litellm_model,
                },
            )
            logger.error("Agent LLM unavailable: %s", self._route_resolution.reason)
            return
        if not litellm_model:
            generation_backend = str(
                getattr(config, "generation_backend", LITELLM_BACKEND_ID) or LITELLM_BACKEND_ID
            ).strip().lower()
            agent_backend = str(
                getattr(config, "agent_generation_backend", AUTO_AGENT_BACKEND_ID)
                or AUTO_AGENT_BACKEND_ID
            ).strip().lower()
            if generation_backend in GENERATION_ONLY_BACKEND_IDS and agent_backend == AUTO_AGENT_BACKEND_ID:
                self._backend_error = GenerationError(
                    error_code=GenerationErrorCode.UNSUPPORTED_TOOL_CALLING,
                    stage="generation",
                    retryable=False,
                    fallbackable=False,
                    backend=generation_backend,
                    provider=generation_backend,
                    details={
                        "field": "AGENT_GENERATION_BACKEND",
                        "requested_backend": AUTO_AGENT_BACKEND_ID,
                        "generation_backend": generation_backend,
                        "supported_tool_backend": LITELLM_BACKEND_ID,
                        "reason": "litellm_agent_backend_unavailable",
                    },
                )
                logger.error(
                    "Agent auto backend cannot inherit %s because it does not support tool calling",
                    generation_backend,
                )
                return
            logger.warning("Agent LLM: no effective primary model configured")
            return

        # --- Channel / YAML path ---
        if self._has_channel_config():
            model_list = self._route_resolution.model_list
            if not model_list:
                self._backend_error = GenerationError(
                    error_code=GenerationErrorCode.UNSUPPORTED_TOOL_CALLING,
                    stage="generation",
                    retryable=False,
                    fallbackable=False,
                    backend=LITELLM_BACKEND_ID,
                    provider="agent",
                    details={
                        "field": "AGENT_LITELLM_MODEL",
                        "reason": self._route_resolution.reason or "no_safe_agent_models",
                        "primary_model": litellm_model,
                    },
                )
                logger.warning("Agent LLM: no Agent-safe channel deployments after Hermes filtering")
                return
            prepared_model_list = apply_thinking_extra_body_to_model_list(model_list)
            try:
                self._router = create_router(
                    prepared_model_list,
                    routing_strategy="simple-shuffle",
                    num_retries=2,
                    router_factory=Router if Router is not create_router else None,
                    config=config,
                )
            except NativeConfigError as exc:
                self._backend_error = GenerationError(
                    error_code=GenerationErrorCode.BACKEND_NOT_CONFIGURED,
                    stage="generation",
                    retryable=False,
                    fallbackable=False,
                    backend=LITELLM_BACKEND_ID,
                    provider=exc.llm_provider or "native",
                    details={
                        "reason": exc.error_code or "native_transport_unsupported",
                        "message": str(exc),
                        "primary_model": litellm_model,
                    },
                )
                logger.error("Agent LLM: native transport rejected channel/YAML router config: %s", exc)
                return
            self._router_has_merged_extra_body = True
            unique_models = list(dict.fromkeys(
                e['litellm_params']['model'] for e in model_list
            ))
            logger.info(
                f"Agent LLM: Router initialized from channels/YAML — "
                f"{len(prepared_model_list)} deployment(s), models: {unique_models}"
            )
            return

        # --- Legacy path ---
        keys = get_api_keys_for_model(litellm_model, config)
        if not keys:
            logger.info(
                f"Agent LLM: litellm initialized (model={litellm_model}, "
                f"API key from environment)"
            )
            self._litellm_available = True
            return

        if len(keys) > 1:
            ep = extra_litellm_params(litellm_model, config)
            legacy_model_list = apply_thinking_extra_body_to_model_list([
                {
                    "model_name": litellm_model,
                    "litellm_params": {
                        "model": litellm_model,
                        "api_key": k,
                        **ep,
                    },
                }
                for k in keys
            ])
            self._legacy_router_model_list = legacy_model_list
            try:
                self._router = create_router(
                    legacy_model_list,
                    routing_strategy="simple-shuffle",
                    num_retries=2,
                    router_factory=Router if Router is not create_router else None,
                    config=config,
                )
            except NativeConfigError as exc:
                self._backend_error = GenerationError(
                    error_code=GenerationErrorCode.BACKEND_NOT_CONFIGURED,
                    stage="generation",
                    retryable=False,
                    fallbackable=False,
                    backend=LITELLM_BACKEND_ID,
                    provider=exc.llm_provider or "native",
                    details={
                        "reason": exc.error_code or "native_transport_unsupported",
                        "message": str(exc),
                        "primary_model": litellm_model,
                    },
                )
                logger.error("Agent LLM: native transport rejected legacy router config: %s", exc)
                return
            self._router_has_merged_extra_body = True
            logger.info(
                f"Agent LLM: Legacy Router initialized with {len(keys)} keys "
                f"for {litellm_model}"
            )
        else:
            logger.info(f"Agent LLM: litellm initialized (model={litellm_model})")
        self._litellm_available = True

    @property
    def is_available(self) -> bool:
        """True if litellm is configured and at least one API key is present."""
        if self._backend_error is not None:
            return False
        return self._router is not None or self._litellm_available

    @property
    def primary_provider(self) -> str:
        """Provider name extracted from litellm_model prefix."""
        model = get_effective_agent_primary_model(self._config)
        if "/" in model:
            return model.split("/")[0]
        return model or "none"

    # ============================================================
    # Unified call
    # ============================================================

    def call_with_tools(
        self,
        messages: List[Dict[str, Any]],
        tools: List[dict],
        provider: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> LLMResponse:
        """Send messages + tool declarations to LLM, return normalized response.

        Args:
            messages: Conversation history in provider-neutral format:
                      [{"role": "system"/"user"/"assistant"/"tool", "content": ...}, ...]
            tools: OpenAI-format tool declarations; litellm converts to each provider's format.
            provider: Ignored (kept for backward compatibility).

        Returns:
            LLMResponse with either content (final answer) or tool_calls.
        """
        return self.call_completion(messages, tools=tools, provider=provider, timeout=timeout)

    def call_text(
        self,
        messages: List[Dict[str, Any]],
        *,
        provider: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        timeout: Optional[float] = None,
    ) -> LLMResponse:
        """Send a text-only completion through the shared routing stack."""
        return self.call_completion(
            messages,
            tools=None,
            provider=provider,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
        )

    def call_completion(
        self,
        messages: List[Dict[str, Any]],
        *,
        tools: Optional[List[dict]] = None,
        provider: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        timeout: Optional[float] = None,
    ) -> LLMResponse:
        """Shared completion path for both tool and text-only calls."""
        config = self._config
        if self._backend_error is not None:
            detail_msg = ""
            if isinstance(self._backend_error.details, dict):
                detail_msg = str(self._backend_error.details.get("message") or "").strip()
            error_msg = (
                f"Agent generation backend configuration error: {detail_msg}"
                if detail_msg
                else f"Agent generation backend configuration error: {self._backend_error.message}"
            )
            logger.error(error_msg)
            return LLMResponse(content=error_msg, provider="error")
        route_resolution = resolve_agent_litellm_route(config)
        models_to_try = route_resolution.models_to_try
        if not models_to_try:
            error_msg = (
                "No LLM configured. Please set LITELLM_MODEL, LLM_CHANNELS, "
                "or provider API keys before using Agent."
            )
            logger.error(error_msg)
            return LLMResponse(content=error_msg, provider="error")
        started_at = time.time()
        providers = [self._get_model_provider(model) for model in models_to_try]

        last_error = None
        hit_rate_limit = False
        for idx, model in enumerate(models_to_try):
            raise_if_stock_cancelled()
            remaining_timeout = timeout
            if timeout is not None and timeout > 0:
                remaining_timeout = max(0.0, float(timeout) - (time.time() - started_at))
                if remaining_timeout <= 0:
                    last_error = TimeoutError(
                        f"LLM completion timed out before trying fallback model {model}"
                    )
                    break
            try:
                return self._call_litellm_model(
                    messages,
                    tools or [],
                    model,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    timeout=remaining_timeout,
                )
            except Exception as e:
                raise_if_stock_cancelled()
                if isinstance(e, _resolve_litellm_exception("RateLimitError")):
                    logger.warning("Agent LLM rate-limited on %s: %s", model, e)
                    last_error = e
                    hit_rate_limit = True

                    # Avoid blind backoff across different providers; cross-provider
                    # fallback usually means different accounts/rate-limit buckets.
                    should_backoff = (
                        idx + 1 < len(models_to_try)
                        and providers[idx] == providers[idx + 1]
                    )
                    if should_backoff:
                        backoff_sleep = min(2.0, (time.time() - started_at) * 0.1 + 0.5)
                        if timeout is not None and timeout > 0:
                            remaining_timeout = max(0.0, float(timeout) - (time.time() - started_at))
                            if remaining_timeout > 0:
                                time.sleep(min(backoff_sleep, remaining_timeout))
                        else:
                            time.sleep(backoff_sleep)
                    continue
                if isinstance(e, _resolve_litellm_exception("ContextWindowExceededError")):
                    logger.warning("Agent LLM context window exceeded on %s: %s", model, e)
                    last_error = e
                    continue
                logger.warning("Agent LLM call failed with %s: %s", model, e)
                last_error = e
                continue

        suffix = " (rate-limit encountered during fallback)" if hit_rate_limit else ""
        error_msg = f"All LLM models failed{suffix}. Last error: {last_error}"
        logger.error(error_msg)
        return LLMResponse(content=error_msg, provider="error")

    @staticmethod
    def _get_model_provider(model: str) -> str:
        """Return LiteLLM provider namespace for model fallback grouping."""
        if "/" in model:
            return model.split("/", 1)[0]
        return "openai"

    def _call_litellm_model(
        self,
        messages: List[Dict[str, Any]],
        tools: List[dict],
        model: str,
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        timeout: Optional[float] = None,
    ) -> LLMResponse:
        """Call a specific litellm model with OpenAI-format messages and tools."""
        openai_messages = self._convert_messages(messages, target_model=model)

        # Use short model name (without provider prefix) for thinking model lookup
        model_short = model.split("/")[-1] if "/" in model else model
        extra = get_thinking_extra_body(model_short)

        call_kwargs: Dict[str, Any] = {
            "model": model,
            "messages": openai_messages,
        }
        if max_tokens is not None:
            call_kwargs["max_tokens"] = max_tokens
        if timeout is not None:
            call_kwargs["timeout"] = timeout

        if tools:
            call_kwargs["tools"] = tools

        # Use Router for primary model (multi-key), direct litellm for others
        use_channel_router = self._has_channel_config()
        resolution = getattr(self, "_route_resolution", None) or resolve_agent_litellm_route(self._config)
        _router_model_names = set(get_configured_llm_models(resolution.model_list))
        agent_primary_model = resolution.primary_model or get_effective_agent_primary_model(self._config)
        uses_router = (
            bool(use_channel_router and self._router and model in _router_model_names)
            or bool(self._router and model == agent_primary_model and not use_channel_router)
        )
        recovery_model_list = resolution.model_list or self._config.llm_model_list
        if self._router and model == agent_primary_model and not use_channel_router:
            recovery_model_list = self._legacy_router_model_list or self._config.llm_model_list
        if uses_router and getattr(self, "_router_has_merged_extra_body", False):
            recovery_model_list = apply_thinking_extra_body_to_model_list(recovery_model_list)
        else:
            if not uses_router:
                keys = get_api_keys_for_model(model, self._config)
                if keys:
                    call_kwargs["api_key"] = keys[0]
                call_kwargs.update(extra_litellm_params(model, self._config))
            merged_extra = merge_thinking_extra_body(call_kwargs, extra)
            if merged_extra is not None:
                call_kwargs["extra_body"] = merged_extra
        anthropic_max_tokens = resolve_anthropic_max_tokens_for_route(
            model,
            self._config,
            model_list=recovery_model_list,
            call_kwargs=call_kwargs,
            requested_max_tokens=max_tokens,
        )
        if anthropic_max_tokens is not None:
            call_kwargs["max_tokens"] = anthropic_max_tokens
        call_kwargs = apply_litellm_generation_params(
            call_kwargs,
            model,
            self._get_temperature() if temperature is None else temperature,
            model_list=recovery_model_list,
        )
        diagnostics_level = normalize_prompt_cache_diagnostics_level(
            getattr(self._config, "llm_prompt_cache_diagnostics_level", "off")
        )
        if diagnostics_level != "off":
            route_context = build_provider_cache_route_context(
                model=model,
                call_kwargs=call_kwargs,
                model_list=recovery_model_list,
                call_type="agent",
            )
            caps = resolve_provider_cache_caps(route_context)
            logger.debug(
                "[PromptCache] agent diagnostics provider=%s api_surface=%s verification=%s activation=%s",
                caps.provider,
                caps.api_surface,
                caps.verification_status,
                caps.cache_activation,
            )
        register_fallback_model_pricing(
            resolve_fallback_litellm_wire_models(model, recovery_model_list)
        )
        if use_channel_router and self._router and model in _router_model_names:
            # Channel / YAML path: Router manages all models in its model_list
            response = call_litellm_with_param_recovery(
                lambda kwargs: dispatch_completion(router=self._router, config=self._config, **kwargs),
                model=model,
                call_kwargs=call_kwargs,
                model_list=recovery_model_list,
                logger=logger,
            )
        elif self._router and model == agent_primary_model and not use_channel_router:
            # Legacy path: Router for primary model multi-key
            response = call_litellm_with_param_recovery(
                lambda kwargs: dispatch_completion(router=self._router, config=self._config, **kwargs),
                model=model,
                call_kwargs=call_kwargs,
                model_list=recovery_model_list,
                logger=logger,
            )
        else:
            # Legacy/direct-env path: direct call (also handles direct-env
            # providers like groq/ or bedrock/ that are not in the Router
            # model_list even when channel mode is active)
            response = call_litellm_with_param_recovery(
                lambda kwargs: dispatch_completion(config=self._config, **kwargs),
                model=model,
                call_kwargs=call_kwargs,
                model_list=recovery_model_list,
                logger=logger,
            )

        return self._parse_litellm_response(
            response,
            model,
            openai_messages,
            model_list=recovery_model_list,
        )

    def _get_temperature(self) -> float:
        """Return the raw configured temperature before per-model normalization."""
        return float(self._config.llm_temperature)

    @staticmethod
    def _normalize_nonfinite(value: Any) -> Any:
        """Recursively convert non-finite floats (NaN / +/-Infinity) to None.

        Dicts, lists and tuples are rebuilt without mutating the original
        values; finite numbers, strings (including literal ``"NaN"``) and all
        other types pass through unchanged.
        """
        if isinstance(value, float):
            return None if math.isnan(value) or math.isinf(value) else value
        if isinstance(value, dict):
            return {key: LLMToolAdapter._normalize_nonfinite(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            normalized = [LLMToolAdapter._normalize_nonfinite(item) for item in value]
            return tuple(normalized) if isinstance(value, tuple) else normalized
        return value

    @classmethod
    def _nan_safe_dumps(cls, value: Any) -> str:
        """Serialize to strict RFC 8259 JSON for the provider wire format.

        Normalizes non-finite floats to ``null`` first, then dumps with
        ``allow_nan=False`` so any unhandled non-finite numeric value fails
        locally instead of emitting invalid JSON that LiteLLM rejects with
        ``BadRequestError: "NaN" is not valid JSON``.
        """
        return json.dumps(cls._normalize_nonfinite(value), allow_nan=False)

    @staticmethod
    def _strip_opaque_content_blocks(content: Any, *, empty_as_none: bool = False) -> Any:
        """Strip provider-opaque thinking/reasoning blocks from list content and join plain text."""
        if content is None or isinstance(content, str):
            return content
        if not isinstance(content, list):
            return content
        text_parts: List[str] = []
        kept_structured: List[Any] = []
        had_opaque = False
        for part in content:
            if isinstance(part, str):
                if part:
                    text_parts.append(part)
                continue
            if not isinstance(part, Mapping):
                continue
            ptype = str(part.get("type") or ("text" if "text" in part else "")).strip().lower()
            if (
                ptype in {"thinking", "redacted_thinking", "reasoning", "signature", "tool_use", "function_call"}
                or part.get("thought") is True
                or "functionCall" in part
                or ("thoughtSignature" in part and "text" not in part)
            ):
                had_opaque = True
                continue
            if ptype in {"text", "output_text"} and set(part.keys()) <= {"type", "text", "thoughtSignature", "thought_signature"}:
                txt = str(part.get("text") or "")
                if txt:
                    text_parts.append(txt)
                if "thoughtSignature" in part or "thought_signature" in part:
                    had_opaque = True
            else:
                cleaned_part = {
                    k: v
                    for k, v in part.items()
                    if k not in {"thoughtSignature", "thought_signature"}
                }
                kept_structured.append(cleaned_part)
        if kept_structured:
            if text_parts:
                return [{"type": "text", "text": "".join(text_parts)}, *kept_structured]
            return kept_structured
        joined = "".join(text_parts)
        if joined:
            return joined
        if had_opaque or empty_as_none:
            return None if empty_as_none else ""
        return []

    @classmethod
    def _select_assistant_wire_content(
        cls,
        msg: Mapping[str, Any],
        *,
        trace_matches_target: bool,
        target_model: Optional[str],
        target_provider: str,
        target_protocol: str = "",
        target_protocols: Optional[Iterable[str]] = None,
        has_tool_calls: bool,
    ) -> Any:
        """Select protocol-safe assistant content without leaking opaque thinking blocks across models."""
        raw_content = msg.get("content")
        if not trace_matches_target:
            return cls._strip_opaque_content_blocks(raw_content, empty_as_none=has_tool_calls)

        norm_target_provider = str(target_provider or "").strip().lower()
        norm_protocols = {
            str(p or "").strip().lower()
            for p in (target_protocols or ())
            if str(p or "").strip()
        }
        norm_target_protocol = str(target_protocol or "").strip().lower()
        if norm_target_protocol:
            norm_protocols.add(norm_target_protocol)
        is_anthropic_protocol = (
            "anthropic" in norm_protocols
            if norm_protocols
            else norm_target_provider == "anthropic"
        )
        raw_pblocks = msg.get("provider_blocks")
        if isinstance(raw_pblocks, list) and raw_pblocks:
            if target_model is not None and not is_anthropic_protocol:
                non_claude_blocks = [
                    blk
                    for blk in raw_pblocks
                    if not (
                        isinstance(blk, Mapping)
                        and str(blk.get("type") or "").strip().lower()
                        in {"thinking", "redacted_thinking", "signature"}
                    )
                ]
                has_protocol_blocks = any(
                    isinstance(blk, Mapping)
                    and (
                        str(blk.get("type") or "").strip().lower() in {"reasoning", "function_call"}
                        or blk.get("thought") is True
                        or "thoughtSignature" in blk
                        or "thought_signature" in blk
                        or "functionCall" in blk
                    )
                    for blk in non_claude_blocks
                )
                if has_protocol_blocks:
                    return non_claude_blocks
                if raw_content is not None and not isinstance(raw_content, list):
                    return raw_content
                return cls._strip_opaque_content_blocks(
                    raw_content if raw_content is not None else non_claude_blocks,
                    empty_as_none=has_tool_calls,
                )
            return raw_pblocks

        if (
            target_model is not None
            and not is_anthropic_protocol
            and isinstance(raw_content, list)
        ):
            return cls._strip_opaque_content_blocks(raw_content, empty_as_none=has_tool_calls)
        return raw_content

    def _format_wire_tool_call(
        self,
        tc: Mapping[str, Any],
        *,
        include_provider_fields: bool,
    ) -> Dict[str, Any]:
        """Serialize one tool call to OpenAI wire shape, optionally stripping opaque signatures."""
        if "function" in tc and isinstance(tc["function"], Mapping):
            fn_obj = tc["function"]
            fn_name = str(fn_obj.get("name") or "")
            raw_args = fn_obj.get("arguments", {})
            args_str = raw_args if isinstance(raw_args, str) else self._nan_safe_dumps(raw_args)
        else:
            fn_name = str(tc["name"])
            raw_args = tc.get("arguments", {})
            args_str = self._nan_safe_dumps(raw_args)

        tc_dict: Dict[str, Any] = {
            "id": tc.get("id", str(uuid.uuid4())[:8]),
            "type": "function",
            "function": {
                "name": fn_name,
                "arguments": args_str,
            },
        }
        if include_provider_fields:
            provider_specific_fields = dict(tc.get("provider_specific_fields") or {})
            sig = tc.get("thought_signature")
            if sig is not None:
                provider_specific_fields.setdefault("thought_signature", sig)
            if provider_specific_fields:
                tc_dict["provider_specific_fields"] = provider_specific_fields
        return tc_dict

    def _convert_messages(
        self,
        messages: List[Dict[str, Any]],
        *,
        target_model: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Convert internal message format to OpenAI-compatible format for litellm."""
        openai_messages: List[Dict[str, Any]] = []
        target_provider = self._trace_provider_for_target(target_model)
        target_protocols = self._target_protocols_for_target(target_model)
        norm_target_provider = str(target_provider or "").strip().lower()
        open_tool_call_ids: Optional[set[str]] = None

        for idx, msg in enumerate(messages):
            role = msg.get("role")
            if role != "tool":
                open_tool_call_ids = None

            trace_matches_target = _message_trace_matches_target(
                msg,
                target_model,
                target_provider=target_provider,
            )

            if role == "tool":
                if not trace_matches_target:
                    continue
                tc_id = str(msg.get("tool_call_id") or "")
                if target_model is not None:
                    if not open_tool_call_ids or tc_id not in open_tool_call_ids:
                        continue
                openai_messages.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": (
                        msg["content"]
                        if isinstance(msg["content"], str)
                        else self._nan_safe_dumps(msg["content"])
                    ),
                })
                continue

            if role == "assistant" and msg.get("tool_calls"):
                if trace_matches_target:
                    openai_tc = [
                        self._format_wire_tool_call(tc, include_provider_fields=True)
                        for tc in msg["tool_calls"]
                        if isinstance(tc, Mapping)
                    ]
                    open_tool_call_ids = {
                        str(tc_item["id"])
                        for tc_item in openai_tc
                        if tc_item.get("id")
                    }
                    content = self._select_assistant_wire_content(
                        msg,
                        trace_matches_target=True,
                        target_model=target_model,
                        target_provider=target_provider,
                        target_protocols=target_protocols,
                        has_tool_calls=True,
                    )
                    openai_msg: Dict[str, Any] = {
                        "role": "assistant",
                        "content": content,
                        "tool_calls": openai_tc,
                    }
                    if msg.get("reasoning_content") is not None:
                        openai_msg["reasoning_content"] = msg["reasoning_content"]
                    openai_messages.append(openai_msg)
                    continue

                # Mid-run cross-model fallback: if subsequent role=="tool" messages are active
                # for target_model and reference tool_calls from this assistant turn, preserve
                # the neutral assistant(content, tool_calls) + tool(tool_call_id, content) pair
                # while stripping provider-opaque artifacts. Cross-turn trace segments whose
                # tool messages are also trace-scoped to another model have paired_tool_ids == set()
                # and continue to be skipped cleanly.
                paired_tool_ids: set[str] = set()
                lookahead = idx + 1
                while lookahead < len(messages) and messages[lookahead].get("role") == "tool":
                    tool_msg = messages[lookahead]
                    if _message_trace_matches_target(
                        tool_msg,
                        target_model,
                        target_provider=target_provider,
                    ):
                        tid = str(tool_msg.get("tool_call_id") or "")
                        if tid:
                            paired_tool_ids.add(tid)
                    lookahead += 1

                matched_tcs = [
                    tc
                    for tc in msg["tool_calls"]
                    if isinstance(tc, Mapping) and str(tc.get("id") or "") in paired_tool_ids
                ]
                if not matched_tcs:
                    open_tool_call_ids = None
                    continue

                openai_tc = [
                    self._format_wire_tool_call(tc, include_provider_fields=False)
                    for tc in matched_tcs
                ]
                open_tool_call_ids = {
                    str(tc_item["id"])
                    for tc_item in openai_tc
                    if tc_item.get("id")
                }
                neutral_content = self._select_assistant_wire_content(
                    msg,
                    trace_matches_target=False,
                    target_model=target_model,
                    target_provider=target_provider,
                    target_protocols=target_protocols,
                    has_tool_calls=True,
                )
                neutral_msg: Dict[str, Any] = {
                    "role": "assistant",
                    "content": neutral_content,
                    "tool_calls": openai_tc,
                }
                trace_provider = str(msg.get(TRACE_PROVIDER_KEY) or "").strip().lower()
                if (
                    msg.get("reasoning_content") is not None
                    and trace_provider == "deepseek"
                    and norm_target_provider == "deepseek"
                ):
                    neutral_msg["reasoning_content"] = msg["reasoning_content"]
                openai_messages.append(neutral_msg)
                continue

            if not trace_matches_target:
                continue

            converted_msg: Dict[str, Any] = {
                "role": role,
                "content": (
                    self._select_assistant_wire_content(
                        msg,
                        trace_matches_target=True,
                        target_model=target_model,
                        target_provider=target_provider,
                        target_protocols=target_protocols,
                        has_tool_calls=False,
                    )
                    if role == "assistant"
                    else msg["content"]
                ),
            }
            if role == "assistant" and msg.get("reasoning_content") is not None:
                rt_model = msg.get("_trace_reasoning_model")
                rt_provider = str(msg.get("_trace_reasoning_provider") or "").strip().lower()
                if rt_model and target_model is not None:
                    if trace_model_matches(
                        rt_provider,
                        rt_model,
                        target_model,
                        current_provider=target_provider,
                    ) or (rt_provider == "deepseek" and norm_target_provider == "deepseek"):
                        converted_msg["reasoning_content"] = msg["reasoning_content"]
                else:
                    converted_msg["reasoning_content"] = msg["reasoning_content"]
            openai_messages.append(converted_msg)
        return openai_messages

    def _trace_provider_for_target(self, target_model: Optional[str]) -> str:
        if not target_model:
            return ""
        resolution = getattr(self, "_route_resolution", None)
        model_list = (
            getattr(resolution, "model_list", None)
            or getattr(getattr(self, "_config", None), "llm_model_list", [])
            or []
        )
        return resolved_provider_namespace(target_model, model_list)

    def _target_protocols_for_target(self, target_model: Optional[str]) -> set[str]:
        if not target_model:
            return set()
        resolution = getattr(self, "_route_resolution", None)
        model_list = (
            getattr(resolution, "model_list", None)
            or getattr(getattr(self, "_config", None), "llm_model_list", [])
            or []
        )
        return resolve_target_wire_protocols(target_model, model_list)

    def _parse_litellm_response(
        self,
        response: Any,
        model: str,
        messages: Optional[List[Dict[str, Any]]] = None,
        *,
        model_list: Optional[List[Dict[str, Any]]] = None,
    ) -> LLMResponse:
        """Parse litellm OpenAI-compatible response into LLMResponse."""
        choice = response.choices[0]
        raw_finish_reason = getattr(choice, "finish_reason", None)
        finish_reason = (
            raw_finish_reason.strip()
            if isinstance(raw_finish_reason, str) and raw_finish_reason.strip()
            else None
        )
        tool_calls: List[ToolCall] = []

        provider_blocks, provider_text = _extract_provider_blocks(choice)

        # Handle MiniMax-specific content_blocks format
        # MiniMax-M3 may return content_blocks at choice level or inside message
        # Check both possible locations for content_blocks to ensure consistency
        # Concatenate ALL text blocks to avoid truncating multi-block responses
        text_content = choice.message.content
        if isinstance(text_content, list):
            text_content = provider_text
        if text_content is None:
            text_content = provider_text

        # DeepSeek/Qwen thinking mode; not in standard OpenAI type, accessed via getattr
        reasoning_content = getattr(choice.message, "reasoning_content", None)

        if choice.message.tool_calls:
            for tc in choice.message.tool_calls:
                args: Dict[str, Any] = {}
                if tc.function.arguments:
                    try:
                        args = json.loads(tc.function.arguments)
                    except json.JSONDecodeError:
                        args = {"raw": tc.function.arguments}

                provider_specific_fields = _provider_specific_fields_from(
                    getattr(tc, "provider_specific_fields", None)
                )
                provider_specific_fields.update(
                    _provider_specific_fields_from(
                        getattr(tc.function, "provider_specific_fields", None)
                    )
                )
                sig = provider_specific_fields.get("thought_signature")
                if sig is None:
                    sig = getattr(tc, "thought_signature", None)

                tool_calls.append(ToolCall(
                    id=tc.id,
                    name=tc.function.name,
                    arguments=args,
                    thought_signature=sig,
                    provider_specific_fields=provider_specific_fields,
                ))

        usage_model_list = (
            model_list
            if model_list is not None
            else getattr(getattr(self, "_config", None), "llm_model_list", []) or []
        )
        usage_model, provider_name = resolved_model_provider_identity(model, usage_model_list)
        usage_payload = extract_usage_payload(response)
        if usage_payload:
            usage = normalize_litellm_usage(
                usage_payload,
                model=usage_model or model,
                provider=provider_name,
            )
            usage = attach_message_hmacs(usage, messages)
            usage = filter_prompt_cache_telemetry(usage, getattr(self, "_config", None))
        else:
            usage = {}
        return LLMResponse(
            content=text_content,
            tool_calls=tool_calls,
            reasoning_content=reasoning_content,
            provider_blocks=provider_blocks,
            usage=usage,
            provider=provider_name,
            model=model,
            raw=response,
            finish_reason=finish_reason,
        )


def register_fallback_model_pricing(models: Iterable[str]) -> None:
    """Register zero-cost pricing for unknown OpenAI-compatible models."""
    if not models:
        return
    if not can_register_model():
        return
    cost_map = get_model_cost()
    for model in models:
        provider, wire_model = _split_provider_model(str(model))
        if provider != "openai":
            continue
        if not wire_model or wire_model.startswith("__legacy_"):
            continue
        custom_pricing = _CUSTOM_MODEL_PRICING.get(wire_model)
        if custom_pricing is not None:
            if wire_model in cost_map:
                continue
            try:
                register_model({wire_model: dict(custom_pricing)})
                logger.debug("Registered custom pricing for %s", wire_model)
            except Exception as exc:
                logger.debug(
                    "Custom pricing registration failed for %s, will try fallback pricing: %s",
                    wire_model,
                    exc,
                )
            else:
                continue
        if wire_model in cost_map or wire_model in _FALLBACK_MODEL_PRICING_REGISTERED:
            continue
        try:
            register_model({wire_model: dict(_FALLBACK_MODEL_PRICING)})
            _FALLBACK_MODEL_PRICING_REGISTERED.add(wire_model)
            logger.debug("Registered fallback pricing for %s", wire_model)
        except Exception as exc:
            logger.debug("Fallback pricing registration skipped for %s: %s", wire_model, exc)
