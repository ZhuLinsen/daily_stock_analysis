# -*- coding: utf-8 -*-
"""Agent-safe LiteLLM route resolution."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional

from src.config import (
    _uses_direct_env_provider,
    extra_litellm_params,
    get_api_keys_for_model,
    get_effective_agent_models_to_try,
    get_effective_agent_primary_model,
    get_configured_llm_models,
)
from src.llm.backend_registry import (
    AUTO_AGENT_BACKEND_ID,
    GENERATION_ONLY_BACKEND_IDS,
    LITELLM_BACKEND_ID,
    resolve_agent_generation_backend_id,
)
from src.llm.generation_backend import GenerationError
from src.llm.native_resolve import (
    Unsupported,
    resolve_deployment,
    scoped_env_mapping,
)
from src.llm.hermes import (
    build_route_provenance_map,
    filter_non_hermes_deployments,
    route_deployment_origins,
    route_identity_candidates,
)


@dataclass(frozen=True)
class AgentLiteLLMRouteResolution:
    available: bool
    primary_model: str = ""
    models_to_try: List[str] = field(default_factory=list)
    model_list: List[Dict[str, Any]] = field(default_factory=list)
    reason: str = ""


def _is_model_agent_safe(config: Any, model: str, provenance: Dict[str, Any]) -> bool:
    if not model:
        return False
    route = route_deployment_origins(getattr(config, "llm_model_list", []) or [], model)
    if route.has_hermes or route.has_non_hermes:
        return route.has_non_hermes
    route = provenance.get(model)
    if route is not None:
        return route.has_non_hermes
    return True


def _matched_route_alias(model: str, provenance: Dict[str, Any]) -> str:
    for candidate in route_identity_candidates(model):
        if candidate in provenance:
            return candidate
    return (model or "").strip()


def resolve_agent_litellm_route(config: Any) -> AgentLiteLLMRouteResolution:
    """Resolve the Agent LiteLLM route without allowing Hermes-only deployments."""

    agent_backend = str(
        getattr(config, "agent_generation_backend", AUTO_AGENT_BACKEND_ID)
        or AUTO_AGENT_BACKEND_ID
    ).strip().lower()
    if agent_backend in GENERATION_ONLY_BACKEND_IDS:
        return AgentLiteLLMRouteResolution(False, reason="unsupported_agent_backend")

    primary = get_effective_agent_primary_model(config)
    if not primary:
        return AgentLiteLLMRouteResolution(False, reason="no_agent_primary")

    model_list = list(getattr(config, "llm_model_list", []) or [])
    provenance = build_route_provenance_map(model_list)
    filtered_model_list = filter_non_hermes_deployments(model_list)
    configured_models = set(get_configured_llm_models(model_list))
    configured_agent_model = bool((getattr(config, "agent_litellm_model", "") or "").strip())

    primary_route = route_deployment_origins(model_list, primary)
    if primary_route is not None and primary_route.has_hermes and not primary_route.has_non_hermes:
        return AgentLiteLLMRouteResolution(
            False,
            primary_model=primary,
            model_list=filtered_model_list,
            reason=(
                "explicit_agent_model_no_safe_deployment"
                if configured_agent_model
                else "hermes_primary_not_agent_safe"
            ),
        )
    safe_models: List[str] = []
    seen = set()
    for model in get_effective_agent_models_to_try(config):
        normalized = (model or "").strip()
        if not normalized or normalized in seen:
            continue
        if not _is_model_agent_safe(config, normalized, provenance):
            continue
        safe_model = _matched_route_alias(normalized, provenance)
        if safe_model in seen:
            continue
        seen.add(safe_model)
        safe_models.append(safe_model)

    if not safe_models:
        return AgentLiteLLMRouteResolution(
            False,
            primary_model=primary,
            model_list=filtered_model_list,
            reason="no_safe_agent_models",
        )

    return AgentLiteLLMRouteResolution(
        True,
        primary_model=safe_models[0],
        models_to_try=safe_models,
        model_list=filtered_model_list,
        reason="",
    )


def _has_nonblank_extra_header(extra_headers: Any, header_name: str) -> bool:
    if not isinstance(extra_headers, dict):
        return False
    target = str(header_name or "").strip().lower()
    if not target:
        return False
    return any(
        str(k).strip().lower() == target and str(v or "").strip()
        for k, v in extra_headers.items()
    )


def _is_deployment_auth_ready(spec: Any) -> bool:
    """Return whether *spec* satisfies transport authentication requirements."""
    if getattr(spec, "allow_keyless", False):
        return True
    if str(getattr(spec, "api_key", "") or "").strip():
        return True
    if getattr(spec, "auth_mode", "") in {"vertex_adc", "azure_default_credential", "bedrock_sigv4"}:
        return True
    extra_headers = getattr(spec, "extra_headers", None) or {}
    auth_header_name = str(getattr(spec, "auth_header_name", "") or "").strip()
    if auth_header_name:
        return _has_nonblank_extra_header(extra_headers, auth_header_name)
    # OpenAI-compatible transports (prepare_openai_request) also accept
    # header-only api-key authentication in extra_headers without a separate api_key.
    protocol = str(
        getattr(spec, "protocol", "") or getattr(spec, "wire_protocol", "") or ""
    ).strip().lower()
    if protocol in {"openai_chat", "openai_responses"}:
        return _has_nonblank_extra_header(extra_headers, "api-key")
    return False


def _has_usable_agent_model_source(
    config: Any,
    model: str,
    safe_model_list: List[Dict[str, Any]],
    *,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Return whether *model* resolves to a ready Agent-safe deployment or direct route.

    Uses the native deployment resolver and auth-readiness check (matching
    :mod:`src.services.doctor_service` and :class:`NativeUnifiedRouter`) so
    stale aliases, malformed deployments, or unauthenticated direct models
    never trigger Agent auto-enablement or abort stock analysis.
    """
    normalized = str(model or "").strip()
    if not normalized:
        return False

    matching_entries = [
        (idx, entry)
        for idx, entry in enumerate(safe_model_list)
        if isinstance(entry, dict)
        and str(
            entry.get("model_name")
            or (entry.get("litellm_params") or {}).get("model")
            or ""
        ).strip() == normalized
    ]
    with scoped_env_mapping(env):
        if matching_entries:
            has_ready_deployment = False
            for idx, entry in matching_entries:
                try:
                    resolved = resolve_deployment(
                        entry,
                        deployment_id=f"agent-probe:{idx}",
                        alias=normalized,
                    )
                except Exception:
                    # Mirror NativeUnifiedRouter per-alias error isolation: a
                    # malformed deployment rejects this alias without aborting
                    # fallback or standard generation.
                    return False
                if isinstance(resolved, Unsupported):
                    # Mirror NativeUnifiedRouter (src/llm/transport.py): any
                    # unsupported deployment under an alias rejects the whole alias.
                    return False
                if _is_deployment_auth_ready(resolved):
                    has_ready_deployment = True
            return has_ready_deployment

        # When explicit router routes (LLM_CHANNELS / LITELLM_CONFIG) exist, an
        # unconfigured alias is an unknown channel model rather than a legacy
        # direct call (unless it targets a direct-env provider such as ollama/
        # or vertex_ai/). Mirrors Config.validate_structured().
        configured_router_models = get_configured_llm_models(
            getattr(config, "llm_model_list", None) or []
        )
        if configured_router_models and not _uses_direct_env_provider(normalized):
            return False

        direct_params: Dict[str, Any] = {"model": normalized}
        try:
            extra_params = extra_litellm_params(normalized, config)
            if isinstance(extra_params, dict):
                direct_params.update(extra_params)
        except Exception:
            pass
        try:
            keys = get_api_keys_for_model(normalized, config)
            if keys and not direct_params.get("api_key"):
                direct_params["api_key"] = keys[0]
        except Exception:
            pass

        try:
            resolved = resolve_deployment(
                {"model_name": normalized, "litellm_params": direct_params},
                deployment_id=f"agent-direct:{normalized}",
                alias=normalized,
            )
        except Exception:
            return False
        if isinstance(resolved, Unsupported):
            return False
        return _is_deployment_auth_ready(resolved)


def can_auto_enable_agent_for_config(
    config: Any,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Return whether skills may auto-enable the stock-analysis Agent path.

    Shared by :class:`src.core.pipeline.StockAnalysisPipeline` and
    :class:`src.services.system_config_service.SystemConfigService` so the
    settings save gate and runtime routing always make the same decision:

    - Explicit ``AGENT_MODE=false`` is an opt-out (skills stay prompt-only);
      blank/unset ``AGENT_MODE`` permits auto-enablement.
    - Stock-analysis ``AGENT_GENERATION_BACKEND`` must resolve to ``litellm``
      (independent of the chat-only ``AGENT_BACKEND`` setting).
    - An Agent-safe LiteLLM route must exist, and at least one model in
      ``models_to_try`` must pass native route & auth-readiness checks
      (whether backed by Router deployments or direct provider credentials).
    """
    is_available_fn = getattr(config, "is_agent_available", None)
    if callable(is_available_fn) and not is_available_fn():
        return False

    agent_mode_explicit = getattr(config, "_agent_mode_explicit", False)
    if agent_mode_explicit is True and not getattr(config, "agent_mode", False):
        return False

    try:
        agent_generation_backend = resolve_agent_generation_backend_id(config)
    except (GenerationError, ValueError):
        return False
    if agent_generation_backend != LITELLM_BACKEND_ID:
        return False

    resolution = resolve_agent_litellm_route(config)
    if not resolution.available:
        return False

    raw_model_list = getattr(config, "llm_model_list", None) or []
    if raw_model_list and not resolution.model_list:
        return False

    return any(
        _has_usable_agent_model_source(
            config,
            model,
            resolution.model_list,
            env=env,
        )
        for model in resolution.models_to_try
    )
