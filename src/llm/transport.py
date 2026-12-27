# -*- coding: utf-8 -*-
"""Unified native 4-protocol HTTPX + SSE LLM transport and pooled router.

All runtime LLM calls (OpenAI Chat/Responses, Anthropic Messages, Google Gemini
REST, Azure OpenAI/Foundry, Cohere OpenAI-compatibility, Vertex AI Gemini/Claude,
Ollama, Hermes, and custom OpenAI-compatible relays) execute exclusively through
this native HTTPX + SSE transport with zero ``litellm`` or ``openai`` SDK imports.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import copy
import logging
import math
import os
import sys
import threading
import time
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Protocol,
    Tuple,
    runtime_checkable,
)

from src.core.stock_execution_context import raise_if_stock_cancelled
from src.llm.native_engine import (
    close_pooled_clients,
    execute_pooled_completion,
    stream_pooled_completion,
)
from src.llm.native_pool import DeploymentPool
from src.llm.native_resolve import (
    ALLOWED_REQUEST_DEFAULT_KEYS,
    CANONICAL_LITELLM_PROVIDERS,
    find_unresolved_env_var,
    resolve_deployment,
    resolve_env_reference,
    resolve_headers_env,
    url_origin,
)
from src.llm.native_types import (
    DeploymentSpec,
    NativeAPIError,
    NativeAuthenticationError,
    NativeBadRequestError,
    NativeCompletionResponse,
    NativeConfigError,
    NativeConnectionError,
    NativeContentFilterError,
    NativeContextWindowExceededError,
    NativeNotFoundError,
    NativeProviderBlockedError,
    NativeRateLimitError,
    NativeServiceUnavailableError,
    NativeStreamChunk,
    NativeTimeoutError,
    PreparedRequest,
    Unsupported,
    extract_client_overrides,
)

logger = logging.getLogger(__name__)

_ALLOWED_REQUEST_DEFAULT_KEYS: frozenset[str] = ALLOWED_REQUEST_DEFAULT_KEYS

_NATIVE_EXCEPTION_MAP: Dict[str, type[BaseException]] = {
    "RateLimitError": NativeRateLimitError,
    "ContextWindowExceededError": NativeContextWindowExceededError,
    "Timeout": NativeTimeoutError,
    "APITimeoutError": NativeTimeoutError,
    "APIConnectionError": NativeConnectionError,
    "ServiceUnavailableError": NativeServiceUnavailableError,
    "AuthenticationError": NativeAuthenticationError,
    "BadRequestError": NativeBadRequestError,
    "NotFoundError": NativeNotFoundError,
    "PermissionDeniedError": NativeProviderBlockedError,
    "APIError": NativeAPIError,
    "ContentPolicyViolationError": NativeContentFilterError,
}

# Shared dynamic model pricing registry for telemetry/usage cost lookup.
_SHARED_MODEL_COSTS_LOCK = threading.Lock()
_SHARED_MODEL_COSTS: Dict[str, Any] = {}

# Emit at most one deprecation warning per distinct legacy LLM_TRANSPORT_MODE value.
_WARNED_DEPRECATED_MODES_LOCK = threading.Lock()
_WARNED_DEPRECATED_MODES: set[str] = set()


def resolve_litellm_params_env(
    params: Optional[Mapping[str, Any]],
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Return a non-mutating copy of deployment params with ``os.environ/`` resolved."""
    if not isinstance(params, Mapping):
        return {}
    resolved: Dict[str, Any] = {}
    for key, value in params.items():
        if key in ("extra_headers", "headers") and isinstance(value, Mapping):
            resolved[key] = resolve_headers_env(value, env=env)
        elif isinstance(value, str):
            resolved[key] = resolve_env_reference(value, env=env)
        elif isinstance(value, (Mapping, list)):
            resolved[key] = copy.deepcopy(value)
        else:
            resolved[key] = value
    return resolved


def normalize_model_list_entries(
    model_list: Optional[Iterable[Mapping[str, Any]]],
    *,
    env: Optional[Mapping[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Return a normalized copy of Router ``model_list`` entries.

    Resolves ``os.environ/VAR`` references in ``litellm_params`` while preserving
    ``model_info`` metadata such as ``dsa_api_surface`` and ``dsa_channel_protocol``.
    """
    normalized: List[Dict[str, Any]] = []
    for entry in model_list or ():
        if not isinstance(entry, Mapping):
            continue
        copied = dict(entry)
        raw_params = entry.get("litellm_params")
        if isinstance(raw_params, Mapping):
            copied["litellm_params"] = resolve_litellm_params_env(raw_params, env=env)
        raw_info = entry.get("model_info")
        if isinstance(raw_info, Mapping):
            copied["model_info"] = copy.deepcopy(dict(raw_info))
        normalized.append(copied)
    return normalized


def _is_allowed_request_default_key(key: str) -> bool:
    return str(key).strip().lower() in _ALLOWED_REQUEST_DEFAULT_KEYS


def _is_responses_api_surface(api_surface: Any) -> bool:
    raw_surface = str(api_surface or "").strip().lower().replace("-", "_")
    return raw_surface in {"responses", "response", "responses_api"}


def _validate_prebuilt_router_api_surface(router: Any, model: Any, api_surface: Any) -> None:
    """Fail closed if a caller requests Responses on a prebuilt custom router without Responses deployments."""
    if not _is_responses_api_surface(api_surface):
        return
    target = str(model or "").strip()
    model_list = getattr(router, "model_list", None)
    if not isinstance(model_list, list) or not model_list:
        return
    matching_entries: List[Mapping[str, Any]] = []
    for entry in model_list:
        if not isinstance(entry, Mapping):
            continue
        params = entry.get("litellm_params")
        wire = str(params.get("model") or "").strip() if isinstance(params, Mapping) else ""
        alias = str(entry.get("model_name") or "").strip() or wire
        if not target or target == alias:
            matching_entries.append(entry)
    if not matching_entries:
        return
    all_responses = True
    for entry in matching_entries:
        params = entry.get("litellm_params")
        wire = str(params.get("model") or "").strip() if isinstance(params, Mapping) else ""
        if not (wire.startswith("openai/responses/") or "/responses/" in wire):
            all_responses = False
            break
    if not all_responses:
        raise ValueError(
            f"Router deployment for model '{target}' is not configured for the OpenAI Responses API surface"
        )


def _strip_internal_router_kwargs(kwargs: Mapping[str, Any]) -> Dict[str, Any]:
    """Strip internal metadata keys before invoking a custom/mock prebuilt router."""
    cleaned: Dict[str, Any] = {}
    for key, value in kwargs.items():
        if key in {"wire_protocol", "dsa_channel_protocol"} or str(key).startswith("_dsa_"):
            continue
        if key == "extra_body" and isinstance(value, Mapping):
            filtered_extra = {
                ek: ev
                for ek, ev in value.items()
                if ek not in {"wire_protocol", "dsa_channel_protocol"} and not str(ek).startswith("_dsa_")
            }
            if filtered_extra or not value:
                cleaned[key] = filtered_extra
            continue
        cleaned[key] = value
    return cleaned


def normalize_deployment_spec(entry: Mapping[str, Any]) -> DeploymentSpec:
    """Normalize a Router ``model_list`` entry into a ``DeploymentSpec``."""
    raw_params = entry.get("litellm_params")
    params = resolve_litellm_params_env(raw_params if isinstance(raw_params, Mapping) else {})
    raw_info = entry.get("model_info")
    model_info = copy.deepcopy(dict(raw_info)) if isinstance(raw_info, Mapping) else {}

    alias = str(entry.get("model_name") or params.get("model") or "").strip()
    wire_model = str(params.get("model") or alias).strip()
    channel_protocol = str(model_info.get("dsa_channel_protocol") or "").strip()
    wire_protocol = str(params.get("wire_protocol") or "").strip()
    custom_llm_provider = str(params.get("custom_llm_provider") or "").strip()
    api_surface = str(
        model_info.get("dsa_api_surface")
        or params.get("api_surface")
        or ""
    ).strip()
    if "base_url" in params and params.get("base_url") is not None:
        api_base = str(params.get("base_url")).strip()
    else:
        api_base = str(params.get("api_base") or "").strip()
    api_key = str(params.get("api_key") or "").strip()
    raw_resolved_headers = params.get("extra_headers")
    extra_headers = (
        dict(raw_resolved_headers)
        if isinstance(raw_resolved_headers, Mapping)
        else {}
    )
    raw_extra_body = params.get("extra_body")
    extra_body = copy.deepcopy(dict(raw_extra_body)) if isinstance(raw_extra_body, Mapping) else {}

    raw_priority = model_info.get(
        "priority",
        params.get("priority", params.get("order", 0)),
    )
    try:
        priority = int(raw_priority) if raw_priority is not None else 0
    except (TypeError, ValueError):
        priority = 0

    raw_timeout = params.get("timeout")
    timeout: Optional[float] = None
    if raw_timeout is not None and raw_timeout != "":
        try:
            parsed_timeout = float(raw_timeout)
            if math.isfinite(parsed_timeout) and parsed_timeout > 0:
                timeout = parsed_timeout
        except (TypeError, ValueError):
            timeout = None

    request_defaults = {
        key: copy.deepcopy(value)
        for key, value in params.items()
        if _is_allowed_request_default_key(key) and value is not None
    }

    return DeploymentSpec(
        alias=alias,
        wire_model=wire_model,
        channel_protocol=channel_protocol,
        wire_protocol=wire_protocol,
        custom_llm_provider=custom_llm_provider,
        api_surface=api_surface,
        api_base=api_base,
        api_key=api_key,
        extra_headers=extra_headers,
        extra_body=extra_body,
        request_defaults=request_defaults,
        priority=priority,
        timeout=timeout,
        model_info=model_info,
    )


def normalize_deployment_specs(
    model_list: Optional[Iterable[Mapping[str, Any]]],
) -> List[DeploymentSpec]:
    """Normalize a sequence of Router ``model_list`` dicts into ``DeploymentSpec``s."""
    return [
        normalize_deployment_spec(entry)
        for entry in (model_list or ())
        if isinstance(entry, Mapping)
    ]


def _is_cjk_char(ch: str) -> bool:
    """Return True when ``ch`` is a CJK ideograph, punctuation, kana, or hangul char."""
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0x20000 <= code <= 0x2A6DF
        or 0xF900 <= code <= 0xFAFF
        or 0x3000 <= code <= 0x303F
        or 0xFF00 <= code <= 0xFFEF
        or 0x3040 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
    )


def estimate_tokens_fallback(text: str) -> int:
    """CJK-aware token estimate used for prompt budgeting."""
    normalized = str(text or "")
    if not normalized:
        return 0
    cjk_chars = sum(1 for ch in normalized if _is_cjk_char(ch))
    other_chars = len(normalized) - cjk_chars
    if cjk_chars == 0:
        return int(math.ceil(other_chars / 3))
    return int(math.ceil(cjk_chars * 1.5 + other_chars / 3))


@runtime_checkable
class LLMTransport(Protocol):
    """Internal transport contract consumed by all LLM call sites."""

    def completion(self, **kwargs: Any) -> Any: ...

    def create_router(self, model_list: List[Dict[str, Any]], **kwargs: Any) -> Any: ...

    def can_register_model(self) -> bool: ...

    def register_model(self, model_cost: Mapping[str, Any]) -> None: ...

    def get_model_cost(self) -> Dict[str, Any]: ...

    def estimate_tokens(self, text: str, *, model: Optional[str] = None) -> int: ...

    def get_model_providers(self) -> frozenset[str]: ...

    def disable_streaming_logging(self) -> None: ...

    def silence_logs(self) -> None: ...

    def resolve_exception(self, name: str) -> type[BaseException]: ...


_HARD_CONFIG_ERROR_REASONS = frozenset(
    {
        "invalid_deployment_param",
        "unsupported_channel_protocol",
        "unresolved_endpoint_env",
        "conflicting_api_base",
        "conflicting_api_version",
        "endpoint_surface_mismatch",
    }
)


# ============================================================
# Native 4-Protocol HTTPX + SSE Router & Transport
# ============================================================


def _apply_deployment_generation_policy(
    entry: DeploymentSpec,
    kwargs: Mapping[str, Any],
) -> Dict[str, Any]:
    """Apply per-deployment temperature policy right before protocol serialization.

    Ensures:
    1. Models that reject ``temperature`` (e.g. Claude 5+, GPT-5/6, o-series, MiniMax M4)
       omit it even when a YAML deployment sets ``litellm_params.temperature``.
    2. Mixed-provider shared aliases preserve the caller's requested temperature
       when failing over from an omitting deployment to a non-omitting backup.
    """
    from src.llm.generation_params import (
        _merge_omit_params,
        resolve_litellm_temperature_directive,
    )

    effective = dict(kwargs)
    thinking_context: Dict[str, Any] = {}
    if isinstance(entry.extra_body, Mapping):
        thinking_context["extra_body"] = dict(entry.extra_body)
    if isinstance(entry.request_defaults, Mapping) and "thinking" in entry.request_defaults:
        thinking_context["thinking"] = entry.request_defaults["thinking"]
    if "thinking" in effective:
        thinking_context["thinking"] = effective["thinking"]
    if isinstance(effective.get("extra_body"), Mapping):
        merged_extra = dict(thinking_context.get("extra_body") or {})
        merged_extra.update(effective["extra_body"])
        thinking_context["extra_body"] = merged_extra

    directive = resolve_litellm_temperature_directive(
        entry.wire_model,
        request_overrides=thinking_context,
    )
    existing_omits = _merge_omit_params(effective.get("_dsa_omit_params"))

    if directive.omit_temperature:
        effective.pop("temperature", None)
        effective["_dsa_omit_params"] = _merge_omit_params(existing_omits, to_add=("temperature",))
    elif directive.temperature is not None and "temperature" not in existing_omits:
        if (
            "temperature" in effective
            or effective.get("_dsa_requested_temperature") is not None
            or (isinstance(entry.request_defaults, Mapping) and "temperature" in entry.request_defaults)
        ):
            effective["temperature"] = directive.temperature
    elif (
        "temperature" not in effective
        and "temperature" not in existing_omits
        and effective.get("_dsa_requested_temperature") is not None
    ):
        effective["temperature"] = effective["_dsa_requested_temperature"]
    return effective


def _prepare_protocol_request(
    entry: DeploymentSpec,
    messages: List[Dict[str, Any]],
    stream: bool,
    kwargs: Mapping[str, Any],
    *,
    default_timeout: float = 120.0,
) -> PreparedRequest:
    effective_kwargs = _apply_deployment_generation_policy(entry, kwargs)
    if entry.protocol == "anthropic":
        from src.llm.anthropic_transport import prepare_anthropic_request

        return prepare_anthropic_request(
            entry, messages, stream, effective_kwargs, default_timeout=default_timeout
        )
    if entry.protocol == "gemini":
        from src.llm.gemini_transport import prepare_gemini_request

        return prepare_gemini_request(
            entry, messages, stream, effective_kwargs, default_timeout=default_timeout
        )
    from src.llm.openai_transport import prepare_openai_request

    return prepare_openai_request(
        entry, messages, stream, effective_kwargs, default_timeout=default_timeout
    )


def _parse_protocol_response(
    entry: DeploymentSpec,
    payload: Mapping[str, Any],
    secrets: Iterable[str] = (),
) -> NativeCompletionResponse:
    if entry.protocol == "anthropic":
        from src.llm.anthropic_transport import parse_anthropic_response

        return parse_anthropic_response(
            payload,
            default_model=entry.wire_model,
            provider=entry.provider or "anthropic",
            secrets=secrets,
        )
    if entry.protocol == "gemini":
        from src.llm.gemini_transport import parse_gemini_response

        return parse_gemini_response(
            payload,
            default_model=entry.wire_model,
            provider=entry.provider or "gemini",
            secrets=secrets,
        )
    from src.llm.openai_transport import parse_openai_response

    return parse_openai_response(entry, payload, secrets=secrets)


def _iter_protocol_stream_chunks(
    entry: DeploymentSpec,
    byte_chunks: Iterable[bytes],
    secrets: Iterable[str] = (),
    cancel_check: Optional[Callable[[], None]] = None,
) -> Iterator[NativeStreamChunk]:
    if entry.protocol == "anthropic":
        from src.llm.anthropic_transport import iter_anthropic_stream_chunks

        return iter_anthropic_stream_chunks(
            byte_chunks,
            default_model=entry.wire_model,
            provider=entry.provider or "anthropic",
            secrets=secrets,
            cancel_check=cancel_check,
        )
    if entry.protocol == "gemini":
        from src.llm.gemini_transport import iter_gemini_stream_chunks

        return iter_gemini_stream_chunks(
            byte_chunks,
            default_model=entry.wire_model,
            provider=entry.provider or "gemini",
            secrets=secrets,
            cancel_check=cancel_check,
        )
    from src.llm.openai_transport import iter_openai_stream_chunks

    return iter_openai_stream_chunks(
        entry,
        byte_chunks,
        secrets=secrets,
        cancel_check=cancel_check,
    )


class NativeUnifiedRouter:
    """Pooled 4-protocol HTTPX router with exact alias matching and per-alias error isolation."""

    _dsa_accepts_transport_metadata = True

    def __init__(
        self,
        model_list: Optional[List[Dict[str, Any]]] = None,
        *,
        pool: Optional[DeploymentPool] = None,
        http_transport: Optional[Any] = None,
        timeout: float = 120.0,
        num_retries: int = 2,
        cooldown_time: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        now_wall: Optional[Callable[[], float]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        routing_strategy: Optional[str] = None,
        allowed_fails: Optional[int] = None,
        **_extra_kwargs: Any,
    ) -> None:
        del routing_strategy, allowed_fails, _extra_kwargs
        self.model_list: List[Dict[str, Any]] = list(model_list or [])
        self._http_transport = http_transport
        self._timeout = float(timeout)
        self._num_retries = max(0, int(num_retries))
        self._cooldown_time = max(1.0, float(cooldown_time))
        self._clock = clock
        self._now_wall = now_wall
        self._sleep_fn = sleep_fn
        self._alias_errors: Dict[str, NativeConfigError] = {}
        self._deployment_clients: Dict[str, Any] = {}
        self._populated = False

        if pool is not None:
            self._pool = pool
            self._populated = bool(pool.deployments)
        else:
            native_specs: List[DeploymentSpec] = []
            grouped: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
            for idx, raw_entry in enumerate(self.model_list):
                if not isinstance(raw_entry, Mapping):
                    continue
                entry_dict = dict(raw_entry)
                raw_params = entry_dict.get("litellm_params")
                params = raw_params if isinstance(raw_params, Mapping) else {}
                alias = str(entry_dict.get("model_name") or params.get("model") or "").strip()
                if not alias:
                    continue
                grouped.setdefault(alias, []).append((idx, entry_dict))

            self._populated = bool(grouped)

            for alias, indexed_entries in grouped.items():
                resolved_group: List[DeploymentSpec] = []
                group_clients: Dict[str, Any] = {}
                first_unsupported: Optional[Unsupported] = None
                hard_config_error: Optional[Unsupported] = None
                # Scan ALL entries in the alias group so a hard config error is never masked,
                # and isolate broken aliases without taking down independent healthy aliases.
                for idx, entry_dict in indexed_entries:
                    try:
                        res = resolve_deployment(
                            entry_dict,
                            deployment_id=f"{alias}:{idx}",
                            alias=alias,
                        )
                    except Exception as exc:
                        res = Unsupported(
                            reason="invalid_deployment_param",
                            provider="",
                            detail=f"Malformed deployment configuration: {exc}",
                            model=alias,
                        )
                    if isinstance(res, Unsupported):
                        if first_unsupported is None:
                            first_unsupported = res
                        if res.reason in _HARD_CONFIG_ERROR_REASONS and hard_config_error is None:
                            hard_config_error = res
                        continue
                    resolved_group.append(res)
                    raw_params = entry_dict.get("litellm_params")
                    if isinstance(raw_params, Mapping):
                        _, dep_client_base, dep_http = extract_client_overrides(raw_params)
                        if dep_http is not None:
                            dep_origin = url_origin(dep_client_base) if dep_client_base else None
                            res_origin = url_origin(res.api_base)
                            if dep_origin is None or (res_origin is not None and dep_origin == res_origin):
                                group_clients[res.deployment_id] = dep_http

                chosen_err = hard_config_error or first_unsupported
                if chosen_err is not None:
                    # Put the short actionable detail first and cap strictly to <= 240 chars
                    # AFTER redaction, keeping alias on structured metadata.
                    err_message = str(chosen_err.detail or "").strip()
                    if alias and alias not in err_message and len(err_message) + len(alias) + 10 <= 236:
                        err_message = f"{err_message} (alias: {alias})"
                    alias_exc = NativeConfigError(
                        err_message,
                        status_code=400,
                        provider=chosen_err.provider,
                        error_code=chosen_err.reason,
                    )
                    if len(alias_exc.message) > 240:
                        capped = alias_exc.message[:237].rstrip() + "..."
                        alias_exc.message = capped
                        alias_exc.args = (capped,)
                    setattr(alias_exc, "alias", alias)
                    self._alias_errors[alias] = alias_exc
                else:
                    native_specs.extend(resolved_group)
                    self._deployment_clients.update(group_clients)

            self._pool = DeploymentPool(
                native_specs,
                clock=clock,
                base_cooldown_seconds=self._cooldown_time,
            )

    @property
    def pool(self) -> DeploymentPool:
        """Expose underlying :class:`DeploymentPool`."""
        return self._pool

    @property
    def alias_errors(self) -> Dict[str, NativeConfigError]:
        """Return isolated per-alias configuration errors captured during router setup."""
        return dict(self._alias_errors)

    def _prepare_request(
        self,
        entry: DeploymentSpec,
        messages: List[Dict[str, Any]],
        stream: bool,
        kwargs: Mapping[str, Any],
    ) -> PreparedRequest:
        return _prepare_protocol_request(
            entry,
            messages,
            stream,
            kwargs,
            default_timeout=self._timeout,
        )

    def completion(
        self,
        *,
        model: str,
        messages: List[Dict[str, Any]],
        stream: bool = False,
        **kwargs: Any,
    ) -> Any:
        """Execute pooled completion with exact alias matching and isolated per-alias errors."""
        req_kwargs = dict(kwargs)
        raw_retries = req_kwargs.pop("num_retries", self._num_retries)
        effective_retries = max(0, int(raw_retries if raw_retries is not None else self._num_retries))
        _, caller_client_base, caller_http = extract_client_overrides(req_kwargs)
        caller_client_origin = url_origin(caller_client_base) if caller_client_base else None
        raw_caller_base = (
            resolve_env_reference(req_kwargs.get("base_url"))
            or resolve_env_reference(req_kwargs.get("api_base"))
            or caller_client_base
        )
        caller_header_origin = url_origin(str(raw_caller_base)) if raw_caller_base else None
        target_alias = str(model or "").strip()

        if self._populated:
            if self._pool.has_alias(target_alias):
                candidates = self._pool.peek_candidates(target_alias)
                using_pool = True
            elif target_alias in self._alias_errors:
                raise self._alias_errors[target_alias]
            else:
                raise NativeBadRequestError(
                    f"Model alias '{target_alias}' is not configured in router model_list",
                    status_code=400,
                    provider="openai",
                    error_code="unknown_router_alias",
                )
        else:
            resolved = resolve_deployment(
                target_alias,
                deployment_id=f"direct:{target_alias}",
                alias=target_alias,
                params=req_kwargs,
            )
            if isinstance(resolved, Unsupported):
                raise NativeConfigError(
                    resolved.detail,
                    status_code=400,
                    provider=resolved.provider,
                    error_code=resolved.reason,
                )
            candidates = [resolved]
            using_pool = False

        if stream:
            return stream_pooled_completion(
                candidates=candidates,
                pool=self._pool,
                using_pool=using_pool,
                messages=messages,
                kwargs=req_kwargs,
                prepare_request_fn=self._prepare_request,
                iter_stream_fn=_iter_protocol_stream_chunks,
                http_transport=self._http_transport,
                http_client=caller_http,
                deployment_clients=self._deployment_clients,
                caller_client_origin=caller_client_origin,
                caller_header_origin=caller_header_origin,
                request_model=target_alias,
                num_retries=effective_retries,
                default_timeout=self._timeout,
                clock=self._clock,
                now_wall=self._now_wall,
                sleep_fn=self._sleep_fn,
                cancel_check=raise_if_stock_cancelled,
            )

        return execute_pooled_completion(
            candidates=candidates,
            pool=self._pool,
            using_pool=using_pool,
            messages=messages,
            kwargs=req_kwargs,
            prepare_request_fn=self._prepare_request,
            parse_response_fn=_parse_protocol_response,
            http_transport=self._http_transport,
            http_client=caller_http,
            deployment_clients=self._deployment_clients,
            caller_client_origin=caller_client_origin,
            caller_header_origin=caller_header_origin,
            request_model=target_alias,
            num_retries=effective_retries,
            default_timeout=self._timeout,
            clock=self._clock,
            now_wall=self._now_wall,
            sleep_fn=self._sleep_fn,
            cancel_check=raise_if_stock_cancelled,
        )


class NativeUnifiedTransport:
    """Unified native 4-protocol ``httpx`` transport implementing ``LLMTransport``."""

    transport_engine: str = "native"

    def __init__(
        self,
        *,
        http_transport: Optional[Any] = None,
        clock: Callable[[], float] = time.monotonic,
        now_wall: Optional[Callable[[], float]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        default_timeout: float = 120.0,
    ) -> None:
        self._http_transport = http_transport
        self._clock = clock
        self._now_wall = now_wall
        self._sleep_fn = sleep_fn
        self._default_timeout = float(default_timeout)

    def completion(self, **kwargs: Any) -> Any:
        """Dispatch a single completion through the native HTTPX + SSE engine."""
        model = str(kwargs.get("model") or "").strip()
        resolved = resolve_deployment(model, deployment_id=f"direct:{model}", alias=model, params=kwargs)

        if isinstance(resolved, Unsupported):
            raise NativeConfigError(
                resolved.detail,
                status_code=400,
                provider=resolved.provider,
                error_code=resolved.reason,
            )

        call_kwargs = dict(kwargs)
        raw_retries = call_kwargs.pop("num_retries", 0)
        effective_retries = max(0, int(raw_retries if raw_retries is not None else 0))
        messages = call_kwargs.pop("messages", [])
        stream = bool(call_kwargs.pop("stream", False))
        call_kwargs.pop("model", None)
        _, caller_client_base, caller_http = extract_client_overrides(call_kwargs)
        caller_client_origin = url_origin(caller_client_base) if caller_client_base else None
        disable_env = bool(call_kwargs.get("_dsa_disable_env_expansion"))
        raw_caller_base = (
            (call_kwargs.get("base_url") if disable_env else resolve_env_reference(call_kwargs.get("base_url")))
            or (call_kwargs.get("api_base") if disable_env else resolve_env_reference(call_kwargs.get("api_base")))
            or caller_client_base
        )
        caller_header_origin = url_origin(str(raw_caller_base)) if raw_caller_base else None

        def _prepare(
            entry: DeploymentSpec,
            msgs: List[Dict[str, Any]],
            is_stream: bool,
            kw: Mapping[str, Any],
        ) -> PreparedRequest:
            return _prepare_protocol_request(
                entry,
                msgs,
                is_stream,
                kw,
                default_timeout=self._default_timeout,
            )

        if stream:
            return stream_pooled_completion(
                candidates=[resolved],
                pool=None,
                using_pool=False,
                messages=messages,
                kwargs=call_kwargs,
                prepare_request_fn=_prepare,
                iter_stream_fn=_iter_protocol_stream_chunks,
                http_transport=self._http_transport,
                http_client=caller_http,
                caller_client_origin=caller_client_origin,
                caller_header_origin=caller_header_origin,
                request_model=model,
                num_retries=effective_retries,
                default_timeout=self._default_timeout,
                clock=self._clock,
                now_wall=self._now_wall,
                sleep_fn=self._sleep_fn,
                cancel_check=raise_if_stock_cancelled,
            )

        return execute_pooled_completion(
            candidates=[resolved],
            pool=None,
            using_pool=False,
            messages=messages,
            kwargs=call_kwargs,
            prepare_request_fn=_prepare,
            parse_response_fn=_parse_protocol_response,
            http_transport=self._http_transport,
            http_client=caller_http,
            caller_client_origin=caller_client_origin,
            caller_header_origin=caller_header_origin,
            request_model=model,
            num_retries=effective_retries,
            default_timeout=self._default_timeout,
            clock=self._clock,
            now_wall=self._now_wall,
            sleep_fn=self._sleep_fn,
            cancel_check=raise_if_stock_cancelled,
        )

    def create_router(self, model_list: List[Dict[str, Any]], **kwargs: Any) -> Any:
        """Create a pooled :class:`NativeUnifiedRouter`."""
        router_kwargs = dict(kwargs)
        timeout = float(router_kwargs.pop("timeout", None) or self._default_timeout)
        num_retries = int(router_kwargs.pop("num_retries", 2))
        cooldown_time = float(router_kwargs.pop("cooldown_time", 30.0))
        return NativeUnifiedRouter(
            model_list=model_list,
            http_transport=self._http_transport,
            timeout=timeout,
            num_retries=num_retries,
            cooldown_time=cooldown_time,
            clock=self._clock,
            now_wall=self._now_wall,
            sleep_fn=self._sleep_fn,
            **router_kwargs,
        )

    def can_register_model(self) -> bool:
        return True

    def register_model(self, model_cost: Mapping[str, Any]) -> None:
        if isinstance(model_cost, Mapping):
            with _SHARED_MODEL_COSTS_LOCK:
                _SHARED_MODEL_COSTS.update(dict(model_cost))

    def get_model_cost(self) -> Dict[str, Any]:
        with _SHARED_MODEL_COSTS_LOCK:
            return dict(_SHARED_MODEL_COSTS)

    def estimate_tokens(self, text: str, *, model: Optional[str] = None) -> int:
        del model
        return estimate_tokens_fallback(text)

    def get_model_providers(self) -> frozenset[str]:
        return CANONICAL_LITELLM_PROVIDERS

    def disable_streaming_logging(self) -> None:
        return None

    def silence_logs(self) -> None:
        return None

    def resolve_exception(self, name: str) -> type[BaseException]:
        return _NATIVE_EXCEPTION_MAP.get(name, NativeAPIError)


def create_native_transport(
    *,
    http_transport: Optional[Any] = None,
    clock: Callable[[], float] = time.monotonic,
    now_wall: Optional[Callable[[], float]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    default_timeout: float = 120.0,
) -> LLMTransport:
    """Create the unified native 4-protocol HTTPX transport."""
    return NativeUnifiedTransport(
        http_transport=http_transport,
        clock=clock,
        now_wall=now_wall,
        sleep_fn=sleep_fn,
        default_timeout=default_timeout,
    )


# ============================================================
# Transport Registry & Lifecycle Cache
# ============================================================

_ACTIVE_TRANSPORT: ContextVar[Optional[LLMTransport]] = ContextVar(
    "dsa_active_llm_transport",
    default=None,
)
_DEFAULT_TRANSPORT: Optional[LLMTransport] = None
_NATIVE_SINGLETON_LOCK = threading.Lock()
_NATIVE_SINGLETON: Optional[LLMTransport] = None


def resolve_llm_transport_mode(
    raw: Optional[str] = None,
    *,
    config: Optional[Any] = None,
) -> str:
    """Deprecated compatibility helper: warns once per process if legacy ``LLM_TRANSPORT_MODE`` is set and returns ``native``."""
    candidate: Optional[Any] = raw
    if candidate is None and config is not None:
        cfg_mode = getattr(config, "llm_transport_mode", None)
        cfg_cleaned = str(cfg_mode or "").strip().lower()
        if cfg_cleaned and cfg_cleaned not in {"native", "native_only", "httpx", "native_httpx"}:
            candidate = cfg_mode
    if candidate is None:
        candidate = os.getenv("LLM_TRANSPORT_MODE")
    cleaned = str(candidate or "").strip().lower()
    if cleaned and cleaned not in {"native", "native_only", "httpx", "native_httpx"}:
        with _WARNED_DEPRECATED_MODES_LOCK:
            if not _WARNED_DEPRECATED_MODES:
                _WARNED_DEPRECATED_MODES.add(cleaned)
                logger.warning(
                    "[LLMTransport] LLM_TRANSPORT_MODE=%r is deprecated and ignored; "
                    "native HTTPX transport is always used",
                    candidate,
                )
    return "native"


def _get_native_singleton() -> LLMTransport:
    global _NATIVE_SINGLETON
    with _NATIVE_SINGLETON_LOCK:
        if _NATIVE_SINGLETON is None:
            _NATIVE_SINGLETON = create_native_transport()
        return _NATIVE_SINGLETON


def get_transport_override() -> Optional[LLMTransport]:
    """Return the active context-scoped transport override, if installed."""
    return _ACTIVE_TRANSPORT.get()


def set_default_transport(transport: Optional[LLMTransport]) -> None:
    """Override the process-wide default LLM transport (pass ``None`` to clear)."""
    global _DEFAULT_TRANSPORT
    _DEFAULT_TRANSPORT = transport
    reset_transport_cache()


def reset_transport_cache() -> None:
    """Close pooled HTTPX clients and clear cached transports, cloud auth, and pricing caches."""
    global _NATIVE_SINGLETON
    close_pooled_clients()
    for provider in ("vertex", "azure"):
        auth_module = sys.modules.get(f"src.llm.{provider}_auth")
        reset_auth = getattr(auth_module, f"reset_{provider}_auth_cache", None)
        if callable(reset_auth):
            reset_auth()
    with _NATIVE_SINGLETON_LOCK:
        _NATIVE_SINGLETON = None
    with _SHARED_MODEL_COSTS_LOCK:
        _SHARED_MODEL_COSTS.clear()
    adapter_mod = sys.modules.get("src.agent.llm_adapter")
    if adapter_mod is not None:
        registered = getattr(adapter_mod, "_FALLBACK_MODEL_PRICING_REGISTERED", None)
        if isinstance(registered, set):
            registered.clear()


def get_transport_for_config(config: Optional[Any] = None) -> LLMTransport:
    """Return active override, process-wide default, or the native HTTPX transport."""
    active = _ACTIVE_TRANSPORT.get()
    if active is not None:
        return active
    if _DEFAULT_TRANSPORT is not None:
        return _DEFAULT_TRANSPORT
    resolve_llm_transport_mode(config=config)
    return _get_native_singleton()


def get_transport() -> LLMTransport:
    """Return the active context-scoped, process-wide, or native HTTPX transport."""
    return get_transport_for_config(None)


def is_native_transport_active(config: Optional[Any] = None) -> bool:
    """Return True when the effective transport executes via native HTTPX."""
    return isinstance(get_transport_for_config(config), NativeUnifiedTransport)


def get_transport_engine_label(
    response: Optional[Any] = None,
    *,
    transport: Optional[LLMTransport] = None,
    config: Optional[Any] = None,
) -> str:
    """Return the transport engine telemetry label (always ``native`` for built-in execution)."""
    if response is not None:
        hidden = getattr(response, "_hidden_params", None)
        if isinstance(hidden, Mapping):
            engine = str(hidden.get("transport_engine") or "").strip().lower()
            if engine:
                return engine
        direct_engine = str(getattr(response, "transport_engine", "") or "").strip().lower()
        if direct_engine:
            return direct_engine
    active = transport or get_transport_for_config(config)
    engine_attr = str(getattr(active, "transport_engine", "") or "").strip().lower()
    if engine_attr:
        return engine_attr
    return "native"


@contextmanager
def use_transport(transport: Optional[LLMTransport]) -> Iterator[Optional[LLMTransport]]:
    """Temporarily bind ``transport`` for the current thread/async context."""
    token = _ACTIVE_TRANSPORT.set(transport)
    try:
        yield transport
    finally:
        _ACTIVE_TRANSPORT.reset(token)


def dispatch_completion(
    *,
    router: Optional[Any] = None,
    transport: Optional[LLMTransport] = None,
    config: Optional[Any] = None,
    **kwargs: Any,
) -> Any:
    """Dispatch a completion call through a router or active native transport."""
    if router is not None:
        if not getattr(router, "_dsa_accepts_transport_metadata", False):
            if "api_surface" in kwargs or "wire_protocol" in kwargs:
                _validate_prebuilt_router_api_surface(
                    router,
                    kwargs.get("model"),
                    kwargs.get("api_surface"),
                )
            router_kwargs = _strip_internal_router_kwargs(kwargs)
            router_kwargs.pop("api_surface", None)
            return router.completion(**router_kwargs)
        return router.completion(**kwargs)
    if transport is not None:
        return transport.completion(**kwargs)
    override = get_transport_override()
    if override is not None:
        return override.completion(**kwargs)
    return get_transport_for_config(config).completion(**kwargs)


def create_router(
    model_list: List[Dict[str, Any]],
    *,
    router_factory: Optional[Any] = None,
    transport: Optional[LLMTransport] = None,
    config: Optional[Any] = None,
    **kwargs: Any,
) -> Any:
    """Create a multi-deployment router through the active transport or test factory."""
    if transport is not None:
        return transport.create_router(model_list, **kwargs)
    override = get_transport_override()
    if override is not None:
        return override.create_router(model_list, **kwargs)
    if router_factory is not None and callable(router_factory):
        return router_factory(model_list=model_list, **kwargs)
    return get_transport_for_config(config).create_router(model_list, **kwargs)


def can_register_model() -> bool:
    """Return whether dynamic model pricing registration is available."""
    override = get_transport_override()
    if override is not None:
        return override.can_register_model()
    return get_transport().can_register_model()


def register_model(model_cost: Mapping[str, Any]) -> None:
    """Register dynamic model pricing metadata via the active transport."""
    override = get_transport_override()
    if override is not None:
        override.register_model(dict(model_cost))
        return
    get_transport().register_model(dict(model_cost))


def get_model_cost() -> Dict[str, Any]:
    """Return the active model cost registry via the active transport."""
    override = get_transport_override()
    if override is not None:
        return override.get_model_cost()
    return get_transport().get_model_cost()


def estimate_tokens(
    text: str,
    *,
    model: Optional[str] = None,
    transport: Optional[LLMTransport] = None,
) -> int:
    """Estimate tokens for ``text`` through the active transport with CJK-aware fallback."""
    normalized_text = str(text or "")
    if not normalized_text:
        return 0
    active = transport or get_transport()
    try:
        parsed = int(active.estimate_tokens(normalized_text, model=model) or 0)
        if parsed > 0:
            return parsed
        return estimate_tokens_fallback(normalized_text)
    except Exception as exc:
        logger.debug("Transport estimate_tokens failed; using CJK-aware heuristic: %s", exc)
        return estimate_tokens_fallback(normalized_text)


def get_model_providers(*, transport: Optional[LLMTransport] = None) -> frozenset[str]:
    """Return recognized provider routing prefixes exposed by the active transport."""
    active = transport or get_transport()
    return active.get_model_providers()


def resolve_exception_types(name: str) -> Tuple[type[BaseException], ...]:
    """Return catchable native exception classes for ``name``."""
    classes: List[type[BaseException]] = []

    def _add(candidate: Any) -> None:
        if (
            isinstance(candidate, type)
            and issubclass(candidate, BaseException)
            and candidate not in classes
        ):
            classes.append(candidate)

    override = get_transport_override()
    if override is not None:
        _add(override.resolve_exception(name))

    active = get_transport()
    if override is None:
        _add(active.resolve_exception(name))

    if name in _NATIVE_EXCEPTION_MAP:
        _add(_NATIVE_EXCEPTION_MAP[name])

    if not classes:
        _add(NativeAPIError)

    return tuple(classes)
