# -*- coding: utf-8 -*-
"""Native HTTPX OpenAI Dual-Protocol Adapter (Chat Completions + Responses API).

Pure prepare/parse/stream-iterator adapter for ``openai_chat`` and
``openai_responses`` wire protocols. Contains zero router/pool orchestration.
"""

from __future__ import annotations

import copy
import json
import re
import time
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional
from urllib.parse import urlsplit
import uuid

from src.llm.generation_params import is_minimax_m4_model
from src.llm.native_resolve import (
    BEDROCK_PROVIDERS,
    is_official_openai_url,
    resolve_env_reference,
    resolve_openai_endpoint_url,
)
from src.llm.native_types import (
    DeploymentSpec,
    NativeAPIError,
    NativeChoice,
    NativeCompletionResponse,
    NativeConfigError,
    NativeFunctionCall,
    NativeIncompleteStreamError,
    NativeMessage,
    NativeStreamChunk,
    NativeToolCall,
    NativeUsage,
    PreparedRequest,
    check_in_band_json_error,
    has_header_case_insensitive,
    merge_header_overrides,
    parse_strict_bool,
)
from src.llm.sse import SSEStreamState, iter_sse_json_events
from src.llm.bedrock_wire import Route as BedrockRoute, Stream as BedrockStream

_CHAT_COMPLETIONS_OPTIONAL_KEYS = (
    "temperature",
    "top_p",
    "max_tokens",
    "max_completion_tokens",
    "stop",
    "seed",
    "presence_penalty",
    "frequency_penalty",
    "response_format",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "reasoning_effort",
    "prompt_cache_key",
    "prompt_cache_retention",
    "store",
    "user",
    "logit_bias",
    "logprobs",
    "top_logprobs",
    "n",
    "service_tier",
)

_FILTERED_REQUEST_KWARGS = frozenset(
    {
        "model",
        "messages",
        "stream",
        "api_key",
        "api_base",
        "base_url",
        "extra_headers",
        "headers",
        "default_headers",
        "custom_llm_provider",
        "wire_protocol",
        "api_surface",
        "dsa_channel_protocol",
        "timeout",
        "num_retries",
        "fallbacks",
        "metadata",
        "caching",
        "drop_params",
        "client",
        "_dsa_deadline_monotonic",
        "_dsa_skip_sensitive_caller_headers",
        "_dsa_disable_env_expansion",
        "_dsa_omit_params",
        "_dsa_requested_temperature",
    }
)

_INTERNAL_MESSAGE_KEYS = frozenset(
    {
        "provider_specific_fields",
        "thinking_blocks",
        "provider_blocks",
        "trace_provider",
        "trace_model",
        "_trace_provider",
        "_trace_model",
        "_dsa_trace_provider",
        "_dsa_trace_model",
    }
)


def _uses_max_completion_tokens(wire_model: str) -> bool:
    """Return True for OpenAI reasoning / GPT-5+ model families requiring ``max_completion_tokens``."""
    parts = [p for p in re.split(r"[/:\s]+", str(wire_model or "").lower()) if p]
    for part in parts:
        if (
            part in {"o1", "o3", "o4"}
            or part.startswith(("o1-", "o3-", "o4-"))
            or part == "gpt-5"
            or part.startswith(("gpt-5-", "gpt-5.", "gpt5", "gpt-6", "gpt6"))
        ):
            return True
    return False


def _extract_caller_kwargs(kwargs: Mapping[str, Any]) -> Dict[str, Any]:
    """Return caller request kwargs without filtered transport metadata keys."""
    return {
        k: v
        for k, v in kwargs.items()
        if k not in _FILTERED_REQUEST_KWARGS
    }


def _merge_request_defaults(
    entry: DeploymentSpec,
    kwargs: Mapping[str, Any],
) -> Dict[str, Any]:
    """Merge R8 deployment defaults under explicit per-request kwargs."""
    merged: Dict[str, Any] = {}
    if isinstance(entry.request_defaults, Mapping):
        for k, v in entry.request_defaults.items():
            if v is not None:
                merged[k] = copy.deepcopy(v)
    for k, v in kwargs.items():
        if k in _FILTERED_REQUEST_KWARGS:
            continue
        if v is None and k == "response_format":
            merged.pop("response_format", None)
            continue
        if v is not None:
            merged[k] = v
    if kwargs.get("_dsa_disable_response_format"):
        merged.pop("response_format", None)
    omit_params = kwargs.get("_dsa_omit_params")
    if isinstance(omit_params, (tuple, list, set, frozenset)):
        for param in omit_params:
            merged.pop(str(param), None)
    return merged


def _normalize_usage(raw_usage: Any) -> Optional[NativeUsage]:
    if not isinstance(raw_usage, Mapping):
        return None
    prompt_tokens = raw_usage.get("prompt_tokens")
    if prompt_tokens is None:
        prompt_tokens = raw_usage.get("input_tokens")
    completion_tokens = raw_usage.get("completion_tokens")
    if completion_tokens is None:
        completion_tokens = raw_usage.get("output_tokens")
    total_tokens = raw_usage.get("total_tokens")
    if total_tokens is None and prompt_tokens is not None and completion_tokens is not None:
        try:
            total_tokens = int(prompt_tokens) + int(completion_tokens)
        except (TypeError, ValueError):
            total_tokens = None

    prompt_details: Optional[Dict[str, Any]] = None
    for detail_key in ("prompt_tokens_details", "input_tokens_details"):
        raw_detail = raw_usage.get(detail_key)
        if isinstance(raw_detail, Mapping):
            prompt_details = dict(raw_detail)
            break
    if prompt_details is None and raw_usage.get("prompt_cache_hit_tokens") is not None:
        prompt_details = {"cached_tokens": raw_usage.get("prompt_cache_hit_tokens")}

    completion_details: Optional[Dict[str, Any]] = None
    for detail_key in ("completion_tokens_details", "output_tokens_details"):
        raw_detail = raw_usage.get(detail_key)
        if isinstance(raw_detail, Mapping):
            completion_details = dict(raw_detail)
            break

    extra: Dict[str, Any] = {}
    for key in (
        "prompt_cache_hit_tokens",
        "prompt_cache_miss_tokens",
        "cached_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
    ):
        if raw_usage.get(key) is not None:
            extra[key] = raw_usage.get(key)

    return NativeUsage(
        prompt_tokens=int(prompt_tokens) if prompt_tokens is not None else None,
        completion_tokens=int(completion_tokens) if completion_tokens is not None else None,
        total_tokens=int(total_tokens) if total_tokens is not None else None,
        prompt_tokens_details=prompt_details,
        completion_tokens_details=completion_details,
        extra=extra,
    )


def _extract_tool_call_thought_sig_and_psf(
    raw_tc: Mapping[str, Any],
) -> tuple[Optional[str], Dict[str, Any]]:
    """Extract ``thought_signature`` and ``provider_specific_fields`` including ``extra_content.google``."""
    psf: Dict[str, Any] = {}
    raw_psf = raw_tc.get("provider_specific_fields")
    if isinstance(raw_psf, Mapping):
        psf.update(dict(raw_psf))
    fn = raw_tc.get("function")
    if isinstance(fn, Mapping) and isinstance(fn.get("provider_specific_fields"), Mapping):
        psf.update(dict(fn["provider_specific_fields"]))

    extra_content = raw_tc.get("extra_content")
    google_sig: Optional[str] = None
    if isinstance(extra_content, Mapping):
        google_obj = extra_content.get("google")
        if isinstance(google_obj, Mapping):
            raw_sig = google_obj.get("thought_signature") or google_obj.get("thoughtSignature")
            if raw_sig:
                google_sig = str(raw_sig)

    sig_val = (
        raw_tc.get("thought_signature")
        or raw_tc.get("thoughtSignature")
        or psf.get("thought_signature")
        or psf.get("thoughtSignature")
        or google_sig
    )
    sig_str = str(sig_val) if sig_val else None
    if sig_str:
        psf.setdefault("thought_signature", sig_str)
    if isinstance(extra_content, Mapping):
        psf.setdefault("extra_content", copy.deepcopy(dict(extra_content)))
    return sig_str, psf


_OPAQUE_CHAT_CONTENT_BLOCK_TYPES = frozenset(
    {
        "thinking",
        "redacted_thinking",
        "reasoning",
        "signature",
        "tool_use",
        "function_call",
    }
)


def _sanitize_chat_content(content: Any, *, has_tool_calls: bool = False) -> Any:
    """Strip Anthropic/Gemini/Responses opaque blocks from ``openai_chat`` ``messages[].content``."""
    if not isinstance(content, list):
        return copy.deepcopy(content)

    kept_parts: List[Any] = []
    dropped_opaque = False
    for part in content:
        if isinstance(part, str):
            kept_parts.append(part)
            continue
        if not isinstance(part, Mapping):
            kept_parts.append(copy.deepcopy(part))
            continue
        ptype = str(part.get("type") or "").strip().lower()
        if (
            ptype in _OPAQUE_CHAT_CONTENT_BLOCK_TYPES
            or part.get("thought") is True
            or "functionCall" in part
            or (("thoughtSignature" in part or "thought_signature" in part) and "text" not in part and not ptype)
        ):
            dropped_opaque = True
            continue
        cleaned_part: Dict[str, Any] = {}
        for pk, pv in part.items():
            pk_str = str(pk)
            if (
                pk_str in _INTERNAL_MESSAGE_KEYS
                or pk_str in {"thought_signature", "thoughtSignature"}
                or pk_str.startswith(("_dsa_", "_trace_"))
            ):
                dropped_opaque = True
                continue
            cleaned_part[pk_str] = copy.deepcopy(pv)
        kept_parts.append(cleaned_part)

    if not dropped_opaque:
        return kept_parts
    if not kept_parts:
        return None if has_tool_calls else ""
    if all(
        isinstance(it, Mapping)
        and str(it.get("type") or "text").strip().lower() in {"text", "output_text"}
        and set(it.keys()) <= {"type", "text"}
        for it in kept_parts
    ):
        return "".join(str(it.get("text") or "") for it in kept_parts)
    return kept_parts


def _extract_reasoning_text(raw: Any) -> Optional[str]:
    """Extract ``reasoning_content`` (preserving explicit ``""``) or non-empty ``reasoning``."""
    if not isinstance(raw, Mapping):
        return None
    rc = raw.get("reasoning_content")
    r = raw.get("reasoning")
    if isinstance(rc, str) and rc:
        return rc
    if isinstance(r, str) and r:
        return r
    if rc is not None:
        return str(rc)
    return None


_DEEPSEEK_AUTO_THINKING_PREFIXES: tuple[str, ...] = (
    "deepseek-reasoner",
    "deepseek-r1",
    "deepseek-flash",
    "deepseek-v4",
)
_STRICT_NO_REASONING_CONTENT_PROVIDERS: frozenset[str] = frozenset(
    {
        "azure",
        "azure_ai",
        "gemini",
        "vertex_ai",
        "vertex_ai_beta",
        "cohere",
        "cohere_chat",
    }
)
_STRICT_NO_REASONING_CONTENT_HOSTS: frozenset[str] = frozenset(
    {
        "api.openai.com",
        "generativelanguage.googleapis.com",
        "aiplatform.googleapis.com",
        "api.cohere.ai",
        "api.cohere.com",
    }
)
_STRICT_NO_REASONING_CONTENT_HOST_SUFFIXES: tuple[str, ...] = (
    ".openai.azure.com",
    ".services.ai.azure.com",
    ".cognitiveservices.azure.com",
    "-aiplatform.googleapis.com",
)
_REASONING_CONTENT_PROVIDERS: frozenset[str] = frozenset(
    {
        "deepseek",
        "moonshot",
        "dashscope",
        "zai",
        "minimax",
        "volcengine",
        "ark",
        "xiaomi_mimo",
    }
)
_MINIMAX_HOSTS: frozenset[str] = frozenset(
    {
        "api.minimax.io",
        "api.minimax.cn",
        "api.minimax.com",
        "api.minimaxi.com",
        "api.minimax.chat",
    }
)
_REASONING_CONTENT_HOSTS: frozenset[str] = frozenset(
    {
        "api.deepseek.com",
        *_MINIMAX_HOSTS,
        "api.moonshot.ai",
        "api.moonshot.cn",
        "dashscope.aliyuncs.com",
        "dashscope-intl.aliyuncs.com",
        "open.bigmodel.cn",
        "api.z.ai",
        "ark.cn-beijing.volces.com",
        "ark.ap-southeast.bytepluses.com",
        "api.xiaomimimo.com",
    }
)
_NON_REASONING_CONTENT_MODEL_PREFIXES: tuple[str, ...] = (
    "gpt-",
    "gpt5",
    "gpt6",
    "chatgpt-",
    "codex",
    "o1",
    "o3",
    "o4",
    "claude-",
    "gemini-",
)
_GEMINI_SKIP_THOUGHT_SIGNATURE = "skip_thought_signature_validator"
_GEMINI_STRICT_THOUGHT_SIGNATURE_RE = re.compile(
    r"(?:^|[/.:])gemini-(?:[3-9]|\d{2,})(?:[.\-]|$)"
)
_GLM_ALWAYS_THINKING_RE = re.compile(
    r"(?:^|[/:.])glm-(?:5\.[3-9]|5\.\d{2,}|[6-9](?:\.\d+)?)(?:$|[-.:@])"
)
_DISABLING_THINKING_TYPES = frozenset({"disabled", "disable", "off", "none"})
_DISABLING_EFFORT_VALUES = frozenset({"none", "off", "disabled", "disable", "minimal"})


def _is_minimax_m4_model(wire_model: str) -> bool:
    """Return True for MiniMax M4 family models (M4 / M4-Highspeed)."""
    return is_minimax_m4_model(wire_model)


def _is_minimax_responses_target(
    wire_model: str,
    *,
    provider: str = "",
    endpoint_url: str = "",
) -> bool:
    """Return True when targeting MiniMax's OpenAI-compatible ``/v1/responses`` surface."""
    if str(provider or "").strip().lower() == "minimax":
        return True
    if endpoint_url:
        try:
            host = (urlsplit(endpoint_url).hostname or "").strip().lower()
        except ValueError:
            host = ""
        if host in _MINIMAX_HOSTS:
            return True
    leaf = str(wire_model or "").strip().lower().split("/")[-1]
    return leaf.startswith("minimax-")


def _is_glm_always_thinking_model(wire_model: str) -> bool:
    """Return True for Zhipu GLM-5.3+ / GLM-5.4+ models that enforce thinking and ``low|high|max`` effort."""
    return bool(_GLM_ALWAYS_THINKING_RE.search(str(wire_model or "").strip().lower()))


def _normalize_minimax_m4_effort(value: Any) -> Any:
    if value is None:
        return None
    norm = str(value).strip().lower()
    if norm in _DISABLING_EFFORT_VALUES:
        return "low"
    return value


def _normalize_glm_always_thinking_effort(value: Any) -> Any:
    if value is None:
        return None
    norm = str(value).strip().lower()
    if norm in _DISABLING_EFFORT_VALUES:
        return "low"
    if norm == "medium":
        return "high"
    if norm == "xhigh":
        return "max"
    return value


def _thinking_config_disables_thinking(thinking_cfg: Any) -> bool:
    if thinking_cfg is False:
        return True
    if isinstance(thinking_cfg, Mapping):
        t_type = str(thinking_cfg.get("type") or "").strip().lower()
        if t_type in _DISABLING_THINKING_TYPES or thinking_cfg.get("enabled") is False:
            return True
    return False


def _is_non_reasoning_content_model(wire_model: str) -> bool:
    """Return True for OpenAI/Anthropic/Gemini model families that never use ``messages[].reasoning_content``."""
    parts = [p for p in re.split(r"[/:\s@]+", str(wire_model or "").lower()) if p]
    for p in parts:
        if p in {"o1", "o3", "o4", "claude", "gemini", "codex"}:
            return True
        if p.startswith(("o1-", "o3-", "o4-")):
            return True
        if any(p.startswith(prefix) for prefix in _NON_REASONING_CONTENT_MODEL_PREFIXES if prefix not in {"o1", "o3", "o4"}):
            return True
    return False


def _allows_assistant_reasoning_content(
    wire_model: str,
    body: Mapping[str, Any],
    *,
    provider: str = "",
    endpoint_url: str = "",
) -> bool:
    """Return True only when the target ``openai_chat`` endpoint/model accepts ``messages[].reasoning_content``."""
    norm_provider = str(provider or "").strip().lower()
    if norm_provider in _STRICT_NO_REASONING_CONTENT_PROVIDERS:
        return False
    if is_official_openai_url(endpoint_url):
        return False
    host = ""
    if endpoint_url:
        try:
            host = (urlsplit(endpoint_url).hostname or "").strip().lower()
        except ValueError:
            host = ""
    if host in _STRICT_NO_REASONING_CONTENT_HOSTS or host.endswith(
        _STRICT_NO_REASONING_CONTENT_HOST_SUFFIXES
    ):
        return False

    thinking_cfg = body.get("thinking")
    if isinstance(thinking_cfg, Mapping):
        t_type = str(thinking_cfg.get("type") or "").strip().lower()
        if t_type in {"disabled", "disable", "off", "none"} or thinking_cfg.get("enabled") is False:
            return False
        if t_type in {"enabled", "enable", "on", "thinking", "adaptive"} or thinking_cfg.get("enabled") is True:
            return True
    elif isinstance(thinking_cfg, bool):
        return thinking_cfg

    enable_thinking = body.get("enable_thinking")
    if isinstance(enable_thinking, bool):
        return enable_thinking

    if norm_provider in _REASONING_CONTENT_PROVIDERS or host in _REASONING_CONTENT_HOSTS:
        return True

    if _is_non_reasoning_content_model(wire_model):
        return False

    # Custom/self-hosted OpenAI-compatible gateways (e.g. vLLM/SGLang/Ollama/private relays
    # serving non-OpenAI/Claude/Gemini custom model IDs) may natively round-trip reasoning_content.
    return True


def _is_deepseek_auto_thinking_model(wire_model: str) -> bool:
    """Return True for DeepSeek models whose thinking mode is enabled by default on the wire."""
    parts = [p for p in re.split(r"[/:\s@]+", str(wire_model or "").lower()) if p]
    return any(
        p == prefix or p.startswith((f"{prefix}-", f"{prefix}."))
        for p in parts
        for prefix in _DEEPSEEK_AUTO_THINKING_PREFIXES
    )


def _is_google_openai_compat_target(
    wire_model: str,
    *,
    provider: str = "",
    endpoint_url: str = "",
) -> bool:
    """Return True when targeting a Gemini model over Google's OpenAI-compatible endpoint."""
    if "gemini" not in str(wire_model or "").strip().lower():
        return False
    norm_provider = str(provider or "").strip().lower()
    if norm_provider in {"gemini", "vertex_ai", "vertex_ai_beta"}:
        return True
    url_lower = str(endpoint_url or "").lower()
    return "generativelanguage.googleapis.com" in url_lower or "aiplatform.googleapis.com" in url_lower


def _requires_google_openai_compat_thought_signature(
    wire_model: str,
    *,
    provider: str = "",
    endpoint_url: str = "",
) -> bool:
    """Return True when targeting Gemini 3+/4+ over Google's OpenAI-compatible endpoint."""
    if not _GEMINI_STRICT_THOUGHT_SIGNATURE_RE.search(str(wire_model or "").strip().lower()):
        return False
    return _is_google_openai_compat_target(
        wire_model,
        provider=provider,
        endpoint_url=endpoint_url,
    )


def _requires_assistant_reasoning_content(wire_model: str, body: Mapping[str, Any]) -> bool:
    """Return True when assistant tool-call turns must carry ``reasoning_content`` (DeepSeek contract)."""
    thinking_cfg = body.get("thinking")
    if isinstance(thinking_cfg, Mapping):
        t_type = str(thinking_cfg.get("type") or "").strip().lower()
        if t_type in {"disabled", "disable", "off", "none"} or thinking_cfg.get("enabled") is False:
            return False
        if t_type in {"enabled", "enable", "on", "thinking"} or thinking_cfg.get("enabled") is True:
            return True
    elif isinstance(thinking_cfg, bool):
        return thinking_cfg
    return _is_deepseek_auto_thinking_model(wire_model)


def _sanitize_chat_messages(
    messages: List[Dict[str, Any]],
    *,
    preserve_google_thought_signature: bool = False,
) -> List[Dict[str, Any]]:
    """Strip internal trace/provider fields from wire Chat messages while keeping ``reasoning_content``."""
    sanitized: List[Dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, Mapping):
            continue
        has_tool_calls = bool(msg.get("tool_calls"))
        cleaned: Dict[str, Any] = {}
        for k, v in msg.items():
            key_str = str(k)
            if key_str in _INTERNAL_MESSAGE_KEYS or key_str.startswith(("_dsa_", "_trace_")):
                continue
            if key_str == "content":
                cleaned["content"] = _sanitize_chat_content(v, has_tool_calls=has_tool_calls)
            elif key_str == "tool_calls" and isinstance(v, list):
                cleaned_tcs: List[Dict[str, Any]] = []
                for tc in v:
                    if not isinstance(tc, Mapping):
                        continue
                    tc_out: Dict[str, Any] = {}
                    for tk, tv in tc.items():
                        tk_str = str(tk)
                        if (
                            tk_str in _INTERNAL_MESSAGE_KEYS
                            or tk_str == "thought_signature"
                            or tk_str.startswith(("_dsa_", "_trace_"))
                        ):
                            continue
                        if tk_str == "function" and isinstance(tv, Mapping):
                            tc_out["function"] = {
                                fk: fv
                                for fk, fv in tv.items()
                                if str(fk) not in _INTERNAL_MESSAGE_KEYS
                                and not str(fk).startswith(("_dsa_", "_trace_"))
                            }
                        else:
                            tc_out[tk_str] = copy.deepcopy(tv)
                    # Preserve Gemini OpenAI-compat extra_content.google.thought_signature if carried in psf.
                    raw_psf = tc.get("provider_specific_fields")
                    if "extra_content" not in tc_out and isinstance(raw_psf, Mapping):
                        if isinstance(raw_psf.get("extra_content"), Mapping):
                            tc_out["extra_content"] = copy.deepcopy(dict(raw_psf["extra_content"]))
                    # When targeting Google's OpenAI-compat endpoint for Gemini, also bridge a genuine
                    # native Gemini thought_signature (from GenerateContent) into extra_content.google
                    # so cross-protocol failover within the same Gemini model never replaces a real
                    # signature with the bypass placeholder.
                    if preserve_google_thought_signature:
                        existing_extra = tc_out.get("extra_content")
                        existing_google = (
                            existing_extra.get("google")
                            if isinstance(existing_extra, Mapping)
                            else None
                        )
                        has_existing_sig = isinstance(existing_google, Mapping) and bool(
                            existing_google.get("thought_signature")
                            or existing_google.get("thoughtSignature")
                        )
                        if not has_existing_sig:
                            sig_str, _ = _extract_tool_call_thought_sig_and_psf(tc)
                            if sig_str:
                                extra_obj = tc_out.setdefault("extra_content", {})
                                if isinstance(extra_obj, dict):
                                    google_obj = extra_obj.setdefault("google", {})
                                    if isinstance(google_obj, dict):
                                        google_obj["thought_signature"] = sig_str
                    cleaned_tcs.append(tc_out)
                cleaned["tool_calls"] = cleaned_tcs
            else:
                cleaned[key_str] = copy.deepcopy(v)
        sanitized.append(cleaned)
    return sanitized


# ============================================================
# Chat Completions Request / Response Translation
# ============================================================


def build_chat_completions_payload(
    *,
    wire_model: str,
    messages: List[Dict[str, Any]],
    stream: bool = False,
    deployment_extra_body: Optional[Mapping[str, Any]] = None,
    deployment_request_defaults: Optional[Mapping[str, Any]] = None,
    endpoint_url: str = "",
    provider: str = "openai",
    **kwargs: Any,
) -> Dict[str, Any]:
    """Assemble an OpenAI Chat Completions JSON request body."""
    force_max_tokens = bool(kwargs.get("_dsa_force_max_tokens"))
    disable_stream_options = bool(kwargs.get("_dsa_disable_stream_options"))
    disable_response_format = bool(kwargs.get("_dsa_disable_response_format")) or (
        "response_format" in kwargs and kwargs.get("response_format") is None
    )

    preserve_google_sig = _is_google_openai_compat_target(
        wire_model,
        provider=provider,
        endpoint_url=endpoint_url,
    )
    body: Dict[str, Any] = {
        "model": wire_model,
        "messages": _sanitize_chat_messages(
            messages,
            preserve_google_thought_signature=preserve_google_sig,
        ),
        "stream": bool(stream),
    }

    # 1. Apply deployment extra_body (filtering reserved _dsa_* keys, P1-6a).
    if isinstance(deployment_extra_body, Mapping):
        for key, value in deployment_extra_body.items():
            if value is not None and not str(key).startswith("_dsa_"):
                body[key] = copy.deepcopy(value)

    # 2. Apply deployment request_defaults on top of deployment_extra_body (P0-3/P0-4).
    if isinstance(deployment_request_defaults, Mapping):
        for key in _CHAT_COMPLETIONS_OPTIONAL_KEYS:
            if key in deployment_request_defaults and deployment_request_defaults[key] is not None:
                body[key] = copy.deepcopy(deployment_request_defaults[key])
        if (
            stream
            and not disable_stream_options
            and isinstance(deployment_request_defaults.get("stream_options"), Mapping)
        ):
            body["stream_options"] = dict(deployment_request_defaults["stream_options"])

    # 3. Apply explicit caller kwargs on top so caller choices win over deployment defaults.
    caller_extra = kwargs.get("extra_body") if isinstance(kwargs.get("extra_body"), Mapping) else {}
    caller_has_max_tokens = (
        ("max_tokens" in kwargs and kwargs.get("max_tokens") is not None)
        or ("max_tokens" in caller_extra and caller_extra.get("max_tokens") is not None)
    )
    caller_has_max_completion = (
        ("max_completion_tokens" in kwargs and kwargs.get("max_completion_tokens") is not None)
        or ("max_completion_tokens" in caller_extra and caller_extra.get("max_completion_tokens") is not None)
    )

    if stream and not disable_stream_options:
        caller_stream_opts = kwargs.get("stream_options")
        if isinstance(caller_stream_opts, Mapping):
            body["stream_options"] = dict(caller_stream_opts)
        elif (
            caller_stream_opts is None
            and "stream_options" not in body
            and is_official_openai_url(endpoint_url)
        ):
            body["stream_options"] = {"include_usage": True}

    for key in _CHAT_COMPLETIONS_OPTIONAL_KEYS:
        if key in kwargs and kwargs[key] is not None:
            body[key] = kwargs[key]

    if caller_extra:
        for key, value in caller_extra.items():
            if value is not None and not str(key).startswith("_dsa_"):
                body[key] = copy.deepcopy(value)

    # Keep explicit top-level caller store/parallel_tool_calls authoritative over extra_body.
    for auth_key in ("store", "parallel_tool_calls"):
        if kwargs.get(auth_key) is not None:
            body[auth_key] = kwargs[auth_key]

    if disable_stream_options:
        body.pop("stream_options", None)
    if disable_response_format:
        body.pop("response_format", None)

    for bool_key in ("store", "parallel_tool_calls"):
        if bool_key in body and body[bool_key] is not None:
            raw_b = resolve_env_reference(body[bool_key]) if isinstance(body[bool_key], str) else body[bool_key]
            body[bool_key] = parse_strict_bool(raw_b, field_name=bool_key, provider="openai")

    # P1-8: Normalize max_tokens vs max_completion_tokens AFTER all merges so BOTH are never sent.
    if "max_tokens" in body and "max_completion_tokens" in body:
        if caller_has_max_tokens and not caller_has_max_completion:
            body.pop("max_completion_tokens", None)
        else:
            body.pop("max_tokens", None)

    # Map max_tokens -> max_completion_tokens for o1/o3/o4/gpt-5+ families unless
    # one-shot 400 recovery forced max_tokens (P1-10).
    if force_max_tokens:
        if "max_completion_tokens" in body and "max_tokens" not in body:
            body["max_tokens"] = body.pop("max_completion_tokens")
        else:
            body.pop("max_completion_tokens", None)
    elif (
        "max_tokens" in body
        and "max_completion_tokens" not in body
        and provider not in {"azure", "azure_ai"}
        and (provider in BEDROCK_PROVIDERS or _uses_max_completion_tokens(wire_model))
    ):
        body["max_completion_tokens"] = body.pop("max_tokens")

    # Normalize always-on thinking, unsupported sampling params, and effort constraints
    # for MiniMax M4 family and GLM-5.3+/5.4+ BEFORE reasoning_content eligibility checks
    # so legacy disabled configs or sampling params never trigger HTTP 400.
    if _is_minimax_m4_model(wire_model):
        body.pop("temperature", None)
        body.pop("top_p", None)
        raw_thinking = body.get("thinking")
        if _thinking_config_disables_thinking(raw_thinking) or (
            isinstance(raw_thinking, Mapping)
            and str(raw_thinking.get("type") or "").strip().lower() == "enabled"
        ):
            body["thinking"] = {"type": "adaptive"}
        if "reasoning_effort" in body and body["reasoning_effort"] is not None:
            body["reasoning_effort"] = _normalize_minimax_m4_effort(body["reasoning_effort"])
        if isinstance(body.get("reasoning"), Mapping) and body["reasoning"].get("effort") is not None:
            normalized_reasoning = copy.deepcopy(dict(body["reasoning"]))
            normalized_reasoning["effort"] = _normalize_minimax_m4_effort(normalized_reasoning["effort"])
            body["reasoning"] = normalized_reasoning
    elif _is_glm_always_thinking_model(wire_model):
        raw_thinking = body.get("thinking")
        if _thinking_config_disables_thinking(raw_thinking):
            if isinstance(raw_thinking, Mapping):
                normalized_thinking = copy.deepcopy(dict(raw_thinking))
                normalized_thinking.pop("enabled", None)
                normalized_thinking["type"] = "enabled"
                body["thinking"] = normalized_thinking
            else:
                body["thinking"] = {"type": "enabled"}
        if "reasoning_effort" in body and body["reasoning_effort"] is not None:
            body["reasoning_effort"] = _normalize_glm_always_thinking_effort(body["reasoning_effort"])

    if not _allows_assistant_reasoning_content(
        wire_model,
        body,
        provider=provider,
        endpoint_url=endpoint_url,
    ):
        for wire_msg in body["messages"]:
            if isinstance(wire_msg, dict):
                wire_msg.pop("reasoning_content", None)
    elif _requires_assistant_reasoning_content(wire_model, body):
        has_wire_tools = bool(body.get("tools"))
        for wire_msg in body["messages"]:
            if (
                isinstance(wire_msg, dict)
                and wire_msg.get("role") == "assistant"
                and (has_wire_tools or wire_msg.get("tool_calls"))
                and wire_msg.get("reasoning_content") is None
            ):
                wire_msg["reasoning_content"] = ""

    if _requires_google_openai_compat_thought_signature(
        wire_model,
        provider=provider,
        endpoint_url=endpoint_url,
    ):
        for wire_msg in body["messages"]:
            if not (isinstance(wire_msg, dict) and wire_msg.get("role") == "assistant"):
                continue
            wire_tcs = wire_msg.get("tool_calls")
            if not isinstance(wire_tcs, list) or not wire_tcs:
                continue
            has_sig = any(
                isinstance(tc, Mapping)
                and isinstance(tc.get("extra_content"), Mapping)
                and isinstance(tc["extra_content"].get("google"), Mapping)
                and bool(
                    tc["extra_content"]["google"].get("thought_signature")
                    or tc["extra_content"]["google"].get("thoughtSignature")
                )
                for tc in wire_tcs
            )
            if not has_sig and isinstance(wire_tcs[0], dict):
                extra_content = wire_tcs[0].setdefault("extra_content", {})
                if isinstance(extra_content, dict):
                    google_ext = extra_content.setdefault("google", {})
                    if isinstance(google_ext, dict):
                        google_ext["thought_signature"] = _GEMINI_SKIP_THOUGHT_SIGNATURE

    return body


def parse_chat_completion_response(
    payload: Mapping[str, Any],
    *,
    default_model: str = "",
    provider: str = "openai",
    secrets: Iterable[str] = (),
) -> NativeCompletionResponse:
    """Normalize a Chat Completions JSON payload into :class:`NativeCompletionResponse`."""
    check_in_band_json_error(payload, provider=provider, secrets=secrets)

    raw_choices = payload.get("choices") or []
    choices: List[NativeChoice] = []
    for idx, raw_choice in enumerate(raw_choices):
        if not isinstance(raw_choice, Mapping):
            continue
        msg_raw = raw_choice.get("message") or {}
        tool_calls: Optional[List[NativeToolCall]] = None
        raw_tcs = msg_raw.get("tool_calls") if isinstance(msg_raw, Mapping) else None
        if isinstance(raw_tcs, list) and raw_tcs:
            tool_calls = []
            for tc_idx, raw_tc in enumerate(raw_tcs):
                if not isinstance(raw_tc, Mapping):
                    continue
                fn = raw_tc.get("function") or {}
                sig_str, psf = _extract_tool_call_thought_sig_and_psf(raw_tc)
                tool_calls.append(
                    NativeToolCall(
                        id=str(raw_tc.get("id") or f"call_{tc_idx}"),
                        type=str(raw_tc.get("type") or "function"),
                        index=int(raw_tc.get("index", tc_idx)),
                        function=NativeFunctionCall(
                            name=fn.get("name") if isinstance(fn, Mapping) else None,
                            arguments=fn.get("arguments") if isinstance(fn, Mapping) else None,
                        ),
                        thought_signature=sig_str,
                        provider_specific_fields=psf,
                    )
                )

        reasoning = _extract_reasoning_text(msg_raw)
        raw_msg_blocks = msg_raw.get("content_blocks") if isinstance(msg_raw, Mapping) else None
        msg_content_blocks = (
            [dict(b) if isinstance(b, Mapping) else b for b in raw_msg_blocks]
            if isinstance(raw_msg_blocks, list)
            else None
        )
        raw_choice_blocks = raw_choice.get("content_blocks")
        choice_content_blocks = (
            [dict(b) if isinstance(b, Mapping) else b for b in raw_choice_blocks]
            if isinstance(raw_choice_blocks, list)
            else None
        )
        msg = NativeMessage(
            role=str(msg_raw.get("role") or "assistant") if isinstance(msg_raw, Mapping) else "assistant",
            content=msg_raw.get("content") if isinstance(msg_raw, Mapping) else None,
            tool_calls=tool_calls,
            reasoning_content=reasoning,
            provider_blocks=msg_raw.get("provider_blocks") if provider in BEDROCK_PROVIDERS else None,
            content_blocks=msg_content_blocks,
        )
        choices.append(
            NativeChoice(
                index=int(raw_choice.get("index", idx)),
                message=msg,
                finish_reason=raw_choice.get("finish_reason"),
                content_blocks=choice_content_blocks,
            )
        )

    return NativeCompletionResponse(
        id=str(payload.get("id") or f"chatcmpl-{uuid.uuid4().hex[:12]}"),
        model=str(payload.get("model") or default_model),
        choices=choices,
        usage=_normalize_usage(payload.get("usage")),
        created=int(payload.get("created") or time.time()),
        object=str(payload.get("object") or "chat.completion"),
    )


def parse_chat_completion_stream_chunk(
    payload: Mapping[str, Any],
    *,
    default_model: str = "",
    provider: str = "openai",
    secrets: Iterable[str] = (),
) -> Optional[NativeStreamChunk]:
    """Normalize a single Chat Completions SSE JSON chunk into :class:`NativeStreamChunk`."""
    check_in_band_json_error(payload, provider=provider, secrets=secrets)

    raw_choices = payload.get("choices") or []
    usage = _normalize_usage(payload.get("usage"))
    choices: List[NativeChoice] = []
    for idx, raw_choice in enumerate(raw_choices):
        if not isinstance(raw_choice, Mapping):
            continue
        raw_delta = raw_choice.get("delta") or {}
        tool_calls: Optional[List[NativeToolCall]] = None
        raw_tcs = raw_delta.get("tool_calls") if isinstance(raw_delta, Mapping) else None
        if isinstance(raw_tcs, list) and raw_tcs:
            tool_calls = []
            for tc_idx, raw_tc in enumerate(raw_tcs):
                if not isinstance(raw_tc, Mapping):
                    continue
                fn = raw_tc.get("function") or {}
                sig_str, psf = _extract_tool_call_thought_sig_and_psf(raw_tc)
                tool_calls.append(
                    NativeToolCall(
                        id=raw_tc.get("id"),
                        type=str(raw_tc.get("type") or "function"),
                        index=int(raw_tc.get("index", tc_idx)),
                        function=NativeFunctionCall(
                            name=fn.get("name") if isinstance(fn, Mapping) else None,
                            arguments=fn.get("arguments") if isinstance(fn, Mapping) else None,
                        ),
                        thought_signature=sig_str,
                        provider_specific_fields=psf,
                    )
                )
        reasoning = _extract_reasoning_text(raw_delta)
        delta = NativeMessage(
            role=str(raw_delta.get("role") or "assistant") if isinstance(raw_delta, Mapping) else "assistant",
            content=raw_delta.get("content") if isinstance(raw_delta, Mapping) else None,
            tool_calls=tool_calls,
            reasoning_content=reasoning,
            provider_blocks=raw_delta.get("provider_blocks") if provider in BEDROCK_PROVIDERS else None,
        )
        choices.append(
            NativeChoice(
                index=int(raw_choice.get("index", idx)),
                delta=delta,
                finish_reason=raw_choice.get("finish_reason"),
            )
        )

    if not choices and usage is None:
        return None
    if not choices and usage is not None:
        choices = [NativeChoice(index=0, delta=NativeMessage(), finish_reason=None)]

    return NativeStreamChunk(
        id=str(payload.get("id") or f"chatcmpl-{uuid.uuid4().hex[:12]}"),
        model=str(payload.get("model") or default_model),
        choices=choices,
        usage=usage,
        created=int(payload.get("created") or time.time()),
    )


def _iter_chat_stream_chunks(
    byte_chunks: Iterable[bytes],
    *,
    default_model: str = "",
    provider: str = "openai",
    secrets: Iterable[str] = (),
    cancel_check: Optional[Callable[[], None]] = None,
) -> Iterator[NativeStreamChunk]:
    """Stream OpenAI Chat Completions SSE chunks, requiring ``[DONE]`` terminal marker."""
    state = SSEStreamState()
    for _ev, data in iter_sse_json_events(
        byte_chunks,
        state=state,
        stop_on_done=True,
        provider=provider,
        secrets=secrets,
        cancel_check=cancel_check,
    ):
        chunk = parse_chat_completion_stream_chunk(
            data,
            default_model=default_model,
            provider=provider,
            secrets=secrets,
        )
        if chunk is not None:
            yield chunk

    if not state.saw_done:
        raise NativeIncompleteStreamError(
            "OpenAI Chat SSE stream ended without [DONE] terminal marker",
            provider=provider,
            secrets=secrets,
            error_code="incomplete_stream",
        )


# ============================================================
# Responses API Request / Response Translation
# ============================================================


def _convert_content_parts_for_responses(content: Any, *, role: str) -> Any:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content or "")

    converted: List[Dict[str, Any]] = []
    text_type = "output_text" if role == "assistant" else "input_text"
    for part in content:
        if isinstance(part, str):
            converted.append({"type": text_type, "text": part})
            continue
        if not isinstance(part, Mapping):
            continue
        ptype = str(part.get("type") or "text")
        if ptype in {"reasoning", "thinking", "redacted_thinking", "signature", "tool_use", "function_call"}:
            # Reasoning/thinking/tool blocks are not Responses message content parts.
            continue
        if ptype in {"text", "input_text", "output_text"}:
            converted.append({"type": text_type, "text": str(part.get("text") or "")})
        elif ptype == "image_url":
            img = part.get("image_url")
            url = img.get("url") if isinstance(img, Mapping) else img
            if url:
                converted.append({"type": "input_image", "image_url": str(url)})
        else:
            converted.append(dict(part))
    return converted


def _convert_tools_for_responses(tools: Any) -> Optional[List[Dict[str, Any]]]:
    if not isinstance(tools, list) or not tools:
        return None
    converted: List[Dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, Mapping):
            continue
        if tool.get("type") == "function" and isinstance(tool.get("function"), Mapping):
            fn = tool["function"]
            entry: Dict[str, Any] = {
                "type": "function",
                "name": fn.get("name"),
            }
            if fn.get("description") is not None:
                entry["description"] = fn.get("description")
            if fn.get("parameters") is not None:
                entry["parameters"] = fn.get("parameters")
            if fn.get("strict") is not None:
                entry["strict"] = fn.get("strict")
            converted.append(entry)
        else:
            converted.append(dict(tool))
    return converted or None


def _convert_tool_choice_for_responses(tool_choice: Any) -> Any:
    if tool_choice is None or isinstance(tool_choice, str):
        return tool_choice
    if isinstance(tool_choice, Mapping):
        if tool_choice.get("type") == "function" and isinstance(tool_choice.get("function"), Mapping):
            fn_name = tool_choice["function"].get("name")
            if fn_name:
                return {"type": "function", "name": str(fn_name)}
        return dict(tool_choice)
    return tool_choice


def _convert_response_format_for_responses(response_format: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(response_format, Mapping):
        return None
    rtype = str(response_format.get("type") or "").strip().lower()
    if rtype == "json_object":
        return {"format": {"type": "json_object"}}
    if rtype == "json_schema" and isinstance(response_format.get("json_schema"), Mapping):
        js = response_format["json_schema"]
        fmt: Dict[str, Any] = {"type": "json_schema"}
        if js.get("name") is not None:
            fmt["name"] = str(js["name"])
        if isinstance(js.get("schema"), Mapping):
            fmt["schema"] = dict(js["schema"])
        if js.get("strict") is not None:
            fmt["strict"] = bool(js["strict"])
        return {"format": fmt}
    return None


def _normalize_minimax_reasoning_summary(raw_summary: Any) -> List[Dict[str, str]]:
    """Extract MiniMax Create Response ``InputItem.summary`` parts (``summary_text`` only)."""
    if not isinstance(raw_summary, list):
        return []
    parts: List[Dict[str, str]] = []
    for entry in raw_summary:
        if not isinstance(entry, Mapping):
            continue
        text = entry.get("text")
        if text is None or text == "":
            continue
        etype = str(entry.get("type") or "summary_text").strip()
        if etype != "summary_text":
            continue
        parts.append({"type": "summary_text", "text": str(text)})
    return parts


def _responses_reasoning_item(
    block: Mapping[str, Any],
    *,
    require_summary: bool = False,
    minimax_schema: bool = False,
) -> Optional[Dict[str, Any]]:
    """Carry the documented wire fields needed to replay a stateless Responses reasoning item."""
    if minimax_schema:
        # MiniMax Create Response InputItem schema for type=reasoning only declares
        # ``summary`` (array of ``summary_text`` items) and does not declare ``id``,
        # ``encrypted_content``, ``content``, or ``status``.
        summary_parts = _normalize_minimax_reasoning_summary(block.get("summary"))
        if not summary_parts:
            return None
        return {
            "type": "reasoning",
            "summary": summary_parts,
        }
    item: Dict[str, Any] = {"type": "reasoning"}
    if block.get("id"):
        item["id"] = block["id"]
    if isinstance(block.get("summary"), list):
        item["summary"] = copy.deepcopy(block["summary"])
    elif require_summary:
        item["summary"] = []
    if block.get("encrypted_content") is not None:
        item["encrypted_content"] = block["encrypted_content"]
    return item


def _extract_responses_reasoning_items(
    msg: Mapping[str, Any],
    *,
    minimax_schema: bool = False,
) -> List[Dict[str, Any]]:
    """Collect reasoning items from ``provider_blocks`` or list ``content`` for stateless replay."""
    items: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_primary_fingerprints: set[str] = set()

    def _collect(source: Any, *, is_fallback: bool = False) -> None:
        if not isinstance(source, list):
            return
        for blk in source:
            if not isinstance(blk, Mapping) or blk.get("type") != "reasoning":
                continue
            item_id = str(blk.get("id") or "")
            if item_id and item_id in seen_ids:
                continue
            replayed = _responses_reasoning_item(
                blk,
                require_summary=True,
                minimax_schema=minimax_schema,
            )
            if replayed is None:
                continue
            if item_id:
                seen_ids.add(item_id)
            else:
                fingerprint = json.dumps(replayed, sort_keys=True, ensure_ascii=False)
                if is_fallback and fingerprint in seen_primary_fingerprints:
                    continue
                if not is_fallback:
                    seen_primary_fingerprints.add(fingerprint)
            items.append(replayed)

    _collect(msg.get("provider_blocks"), is_fallback=False)
    _collect(msg.get("content"), is_fallback=True)
    return items


def build_responses_api_payload(
    *,
    wire_model: str,
    messages: List[Dict[str, Any]],
    stream: bool = False,
    deployment_extra_body: Optional[Mapping[str, Any]] = None,
    deployment_request_defaults: Optional[Mapping[str, Any]] = None,
    endpoint_url: str = "",
    provider: str = "openai",
    **kwargs: Any,
) -> Dict[str, Any]:
    """Translate Chat Completions-style inputs into an OpenAI Responses API JSON body."""
    is_minimax_target = _is_minimax_responses_target(
        wire_model,
        provider=provider,
        endpoint_url=endpoint_url,
    )
    instructions_parts: List[str] = []
    input_items: List[Dict[str, Any]] = []

    for msg in messages:
        if not isinstance(msg, Mapping):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        if role in {"system", "developer"}:
            raw_content = msg.get("content")
            if isinstance(raw_content, str) and raw_content.strip():
                instructions_parts.append(raw_content.strip())
            elif isinstance(raw_content, list):
                text = " ".join(
                    str(p.get("text") or "")
                    for p in raw_content
                    if isinstance(p, Mapping) and p.get("text")
                ).strip()
                if text:
                    instructions_parts.append(text)
            continue

        if role == "tool":
            raw_out = msg.get("content")
            output_text = raw_out if isinstance(raw_out, str) else json.dumps(raw_out, ensure_ascii=False)
            input_items.append(
                {
                    "type": "function_call_output",
                    "call_id": str(msg.get("tool_call_id") or ""),
                    "output": output_text,
                }
            )
            continue

        if role == "assistant":
            # P1-9: Preserve interleaved [reasoning_1, function_call_1, reasoning_2, function_call_2]
            # ordering when provider_blocks/content carries ordered Responses items.
            raw_pblocks = msg.get("provider_blocks")
            raw_content = msg.get("content")
            ordered_source = (
                raw_pblocks
                if isinstance(raw_pblocks, list) and raw_pblocks
                else (raw_content if isinstance(raw_content, list) else None)
            )
            has_interleaved_ordered = isinstance(ordered_source, list) and any(
                isinstance(b, Mapping) and b.get("type") in {"reasoning", "function_call"}
                for b in ordered_source
            )
            emitted_call_ids: set[str] = set()
            emitted_text_from_blocks = False

            if has_interleaved_ordered and ordered_source is not None:
                pending_text_parts: List[Dict[str, Any]] = []

                def _flush_pending_text() -> None:
                    nonlocal pending_text_parts
                    if pending_text_parts:
                        input_items.append({"role": "assistant", "content": pending_text_parts})
                        pending_text_parts = []

                for blk in ordered_source:
                    if not isinstance(blk, Mapping):
                        continue
                    btype = str(blk.get("type") or "")
                    if btype == "reasoning":
                        r_item = _responses_reasoning_item(
                            blk,
                            require_summary=True,
                            minimax_schema=is_minimax_target,
                        )
                        if r_item is not None:
                            _flush_pending_text()
                            input_items.append(r_item)
                    elif btype == "function_call":
                        _flush_pending_text()
                        cid = str(blk.get("call_id") or blk.get("id") or f"call_{uuid.uuid4().hex[:8]}")
                        args = blk.get("arguments")
                        if not isinstance(args, str):
                            args = json.dumps(args or {}, ensure_ascii=False)
                        input_items.append(
                            {
                                "type": "function_call",
                                "call_id": cid,
                                "name": str(blk.get("name") or ""),
                                "arguments": args,
                            }
                        )
                        emitted_call_ids.add(cid)
                    elif btype in {"text", "output_text"} and blk.get("text"):
                        emitted_text_from_blocks = True
                        pending_text_parts.append({"type": "output_text", "text": str(blk["text"])})
                _flush_pending_text()
                if not emitted_text_from_blocks and isinstance(raw_content, str) and raw_content:
                    input_items.append(
                        {
                            "role": "assistant",
                            "content": _convert_content_parts_for_responses(raw_content, role="assistant"),
                        }
                    )
            else:
                for reasoning_item in _extract_responses_reasoning_items(
                    msg,
                    minimax_schema=is_minimax_target,
                ):
                    input_items.append(reasoning_item)
                converted_content = (
                    _convert_content_parts_for_responses(raw_content, role="assistant")
                    if raw_content
                    else None
                )
                if converted_content:
                    input_items.append(
                        {
                            "role": "assistant",
                            "content": converted_content,
                        }
                    )

            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, Mapping):
                    continue
                cid = str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}")
                if cid in emitted_call_ids:
                    continue
                fn = tc.get("function") or {}
                args = fn.get("arguments") if isinstance(fn, Mapping) else ""
                if not isinstance(args, str):
                    args = json.dumps(args or {}, ensure_ascii=False)
                input_items.append(
                    {
                        "type": "function_call",
                        "call_id": cid,
                        "name": str(fn.get("name") or "") if isinstance(fn, Mapping) else "",
                        "arguments": args,
                    }
                )
                emitted_call_ids.add(cid)
            continue

        input_items.append(
            {
                "role": "user",
                "content": _convert_content_parts_for_responses(msg.get("content", ""), role="user"),
            }
        )

    dep_defaults = deployment_request_defaults if isinstance(deployment_request_defaults, Mapping) else {}
    dep_extra = deployment_extra_body if isinstance(deployment_extra_body, Mapping) else {}
    caller_extra = kwargs.get("extra_body") if isinstance(kwargs.get("extra_body"), Mapping) else {}
    merged_extra: Dict[str, Any] = {}
    for k, v in dep_extra.items():
        if v is not None and not str(k).startswith("_dsa_"):
            merged_extra[k] = copy.deepcopy(v)
    for k, v in caller_extra.items():
        if v is not None and not str(k).startswith("_dsa_"):
            merged_extra[k] = copy.deepcopy(v)

    def _pick_param(name: str, default: Any = None) -> Any:
        if kwargs.get(name) is not None:
            return kwargs[name]
        if dep_defaults.get(name) is not None:
            return dep_defaults[name]
        return default

    # P0-4: Resolve store while caller vs deployment sources remain distinct:
    # caller top-level > caller extra_body > deployment request_defaults > deployment extra_body > False.
    if kwargs.get("store") is not None:
        raw_store = kwargs["store"]
    elif "store" in caller_extra and caller_extra["store"] is not None:
        raw_store = caller_extra["store"]
    elif dep_defaults.get("store") is not None:
        raw_store = dep_defaults["store"]
    elif dep_extra.get("store") is not None:
        raw_store = dep_extra["store"]
    else:
        raw_store = False
    if isinstance(raw_store, str):
        raw_store = resolve_env_reference(raw_store)
    store_value = parse_strict_bool(raw_store, field_name="store", provider="openai")

    # P2: Resolve parallel_tool_calls with the same caller-authoritative precedence.
    raw_ptc: Any = None
    if kwargs.get("parallel_tool_calls") is not None:
        raw_ptc = kwargs["parallel_tool_calls"]
    elif "parallel_tool_calls" in caller_extra and caller_extra["parallel_tool_calls"] is not None:
        raw_ptc = caller_extra["parallel_tool_calls"]
    elif dep_defaults.get("parallel_tool_calls") is not None:
        raw_ptc = dep_defaults["parallel_tool_calls"]
    elif dep_extra.get("parallel_tool_calls") is not None:
        raw_ptc = dep_extra["parallel_tool_calls"]

    body: Dict[str, Any] = {
        "model": wire_model,
        "input": input_items,
        "stream": bool(stream),
        "store": store_value,
    }
    if instructions_parts:
        body["instructions"] = "\n\n".join(instructions_parts)

    responses_tools = _convert_tools_for_responses(_pick_param("tools"))
    if responses_tools:
        body["tools"] = responses_tools
    if _pick_param("tool_choice") is not None:
        body["tool_choice"] = _convert_tool_choice_for_responses(_pick_param("tool_choice"))
    if raw_ptc is not None:
        if isinstance(raw_ptc, str):
            raw_ptc = resolve_env_reference(raw_ptc)
        body["parallel_tool_calls"] = parse_strict_bool(
            raw_ptc, field_name="parallel_tool_calls", provider="openai"
        )
    if _pick_param("temperature") is not None:
        body["temperature"] = _pick_param("temperature")
    if _pick_param("top_p") is not None:
        body["top_p"] = _pick_param("top_p")

    max_out = (
        kwargs.get("max_output_tokens")
        or kwargs.get("max_completion_tokens")
        or kwargs.get("max_tokens")
        or dep_defaults.get("max_output_tokens")
        or dep_defaults.get("max_completion_tokens")
        or dep_defaults.get("max_tokens")
    )
    if max_out is not None:
        body["max_output_tokens"] = max_out

    if _pick_param("reasoning_effort") is not None:
        body["reasoning"] = {"effort": _pick_param("reasoning_effort")}

    disable_resp_fmt = bool(kwargs.get("_dsa_disable_response_format")) or (
        "response_format" in kwargs and kwargs.get("response_format") is None
    )
    if isinstance(kwargs.get("text"), Mapping):
        body["text"] = dict(kwargs["text"])
    elif not disable_resp_fmt and "text" not in merged_extra and _pick_param("response_format") is not None:
        converted_text = _convert_response_format_for_responses(_pick_param("response_format"))
        if converted_text is not None:
            body["text"] = converted_text

    for cache_key_field in ("prompt_cache_key", "prompt_cache_retention"):
        val = _pick_param(cache_key_field)
        if val is not None:
            body[cache_key_field] = val

    for key, value in merged_extra.items():
        if value is not None and key not in {"store", "parallel_tool_calls"} and not str(key).startswith("_dsa_"):
            body[key] = value

    # Normalize always-on thinking, unsupported sampling params, and effort constraints
    # for MiniMax M4 family on Responses API.
    # Zhipu GLM Responses API natively supports reasoning.effort=none/minimal to skip thinking,
    # so GLM Responses payloads are forwarded verbatim.
    if _is_minimax_m4_model(wire_model):
        body.pop("temperature", None)
        body.pop("top_p", None)
        extra_effort = body.pop("reasoning_effort", None)
        if extra_effort is not None:
            existing_r = body.get("reasoning")
            if isinstance(existing_r, Mapping):
                merged_r = copy.deepcopy(dict(existing_r))
                merged_r.setdefault("effort", extra_effort)
                body["reasoning"] = merged_r
            else:
                body["reasoning"] = {"effort": extra_effort}
        if isinstance(body.get("reasoning"), Mapping) and body["reasoning"].get("effort") is not None:
            normalized_r = copy.deepcopy(dict(body["reasoning"]))
            normalized_r["effort"] = _normalize_minimax_m4_effort(normalized_r["effort"])
            body["reasoning"] = normalized_r
        if _thinking_config_disables_thinking(body.get("thinking")):
            body.pop("thinking", None)

    # When store=False, request encrypted reasoning content for stateless replay on
    # OpenAI Responses endpoints. MiniMax's Create Response schema does not declare
    # ``include`` or ``encrypted_content``, so skip auto-appending ``include`` there.
    if store_value is False and not is_minimax_target:
        existing_include = body.get("include")
        include_list = list(existing_include) if isinstance(existing_include, list) else []
        if "reasoning.encrypted_content" not in include_list:
            include_list.append("reasoning.encrypted_content")
        body["include"] = include_list

    return body


def parse_responses_api_response(
    payload: Mapping[str, Any],
    *,
    default_model: str = "",
    provider: str = "openai",
    endpoint_url: str = "",
    secrets: Iterable[str] = (),
) -> NativeCompletionResponse:
    """Normalize an OpenAI Responses API JSON payload into :class:`NativeCompletionResponse`."""
    check_in_band_json_error(payload, provider=provider, secrets=secrets)
    is_minimax_target = _is_minimax_responses_target(
        default_model or str(payload.get("model") or ""),
        provider=provider,
        endpoint_url=endpoint_url,
    )

    status = str(payload.get("status") or "").strip().lower()
    if status == "failed":
        err = payload.get("error") or payload
        raise NativeAPIError(
            f"Responses API failed: {err}",
            provider=provider,
            body=payload,
            secrets=secrets,
        )

    text_parts: List[str] = []
    reasoning_parts: List[str] = []
    provider_blocks: List[Dict[str, Any]] = []
    tool_calls: List[NativeToolCall] = []

    for item in payload.get("output") or []:
        if not isinstance(item, Mapping):
            continue
        itype = str(item.get("type") or "")
        if itype == "message":
            for part in item.get("content") or []:
                if not isinstance(part, Mapping):
                    continue
                ptype = str(part.get("type") or "")
                if ptype in {"output_text", "text"} and part.get("text"):
                    text_val = str(part["text"])
                    text_parts.append(text_val)
                    provider_blocks.append({"type": "text", "text": text_val})
                elif ptype == "refusal" and part.get("refusal"):
                    refusal_val = str(part["refusal"])
                    text_parts.append(refusal_val)
                    provider_blocks.append({"type": "text", "text": refusal_val})
        elif itype == "function_call":
            idx = len(tool_calls)
            call_id = str(item.get("call_id") or item.get("id") or f"call_{idx}")
            fn_name = str(item.get("name") or "")
            args = item.get("arguments")
            args_str = args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False)
            provider_blocks.append(
                {
                    "type": "function_call",
                    "call_id": call_id,
                    "name": fn_name,
                    "arguments": args_str,
                }
            )
            tool_calls.append(
                NativeToolCall(
                    id=call_id,
                    index=idx,
                    function=NativeFunctionCall(
                        name=fn_name,
                        arguments=args_str,
                    ),
                )
            )
        elif itype == "reasoning":
            reasoning_block = _responses_reasoning_item(
                item,
                minimax_schema=is_minimax_target,
            )
            if isinstance(item.get("summary"), list):
                for summary_item in item["summary"]:
                    if isinstance(summary_item, Mapping) and summary_item.get("text"):
                        reasoning_parts.append(str(summary_item["text"]))
            if isinstance(item.get("content"), list):
                for content_item in item["content"]:
                    if isinstance(content_item, Mapping) and content_item.get("text"):
                        reasoning_parts.append(str(content_item["text"]))
            if reasoning_block is not None:
                provider_blocks.append(reasoning_block)

    if not text_parts and isinstance(payload.get("output_text"), str) and payload.get("output_text"):
        text_parts.append(payload["output_text"])

    if status == "incomplete":
        finish_reason = "length"
    elif tool_calls:
        finish_reason = "tool_calls"
    else:
        finish_reason = "stop"

    has_reasoning = any(
        blk.get("type") == "reasoning"
        for blk in provider_blocks
    )
    message = NativeMessage(
        role="assistant",
        content="".join(text_parts) if text_parts else None,
        tool_calls=tool_calls or None,
        reasoning_content="\n".join(reasoning_parts) if reasoning_parts else None,
        provider_blocks=provider_blocks if has_reasoning else None,
    )

    return NativeCompletionResponse(
        id=str(payload.get("id") or f"resp-{uuid.uuid4().hex[:12]}"),
        model=str(payload.get("model") or default_model),
        choices=[NativeChoice(index=0, message=message, finish_reason=finish_reason)],
        usage=_normalize_usage(payload.get("usage")),
        created=int(payload.get("created_at") or time.time()),
        object="chat.completion",
    )


def _iter_responses_stream_chunks(
    byte_chunks: Iterable[bytes],
    *,
    default_model: str = "",
    provider: str = "openai",
    endpoint_url: str = "",
    secrets: Iterable[str] = (),
    cancel_check: Optional[Callable[[], None]] = None,
) -> Iterator[NativeStreamChunk]:
    """Stream Responses API SSE frames as Chat Completions-compatible :class:`NativeStreamChunk`."""
    tool_index_by_key: Dict[str, int] = {}
    tool_state_by_index: Dict[int, Dict[str, Any]] = {}
    pending_unlinked_calls: List[Dict[str, Any]] = []
    next_tool_index = 0
    next_arg_seq = 0
    emitted_reasoning_ids: set[str] = set()
    pending_reasoning_blocks: Dict[str, Dict[str, Any]] = {}
    saw_tool_calls = False
    saw_terminal = False
    response_id = f"resp-{uuid.uuid4().hex[:12]}"
    model_name = default_model

    def _next_seq() -> int:
        nonlocal next_arg_seq
        next_arg_seq += 1
        return next_arg_seq

    def _merge_ordered_arg_chunks(*chunk_lists: Iterable[tuple[int, str]]) -> str:
        combined: List[tuple[int, str]] = []
        for chunk_list in chunk_lists:
            for item in chunk_list:
                if item[1]:
                    combined.append(item)
        if not combined:
            return ""
        combined.sort(key=lambda pair: pair[0])
        return "".join(text for _, text in combined)

    def _build_lookup_keys(
        *,
        item_id: Any = None,
        call_id: Any = None,
        output_index: Any = None,
    ) -> List[str]:
        lookup_keys: List[str] = []
        if item_id is not None and str(item_id):
            lookup_keys.append(f"id:{item_id}")
            lookup_keys.append(f"call:{item_id}")
        if call_id is not None and str(call_id):
            lookup_keys.append(f"call:{call_id}")
            lookup_keys.append(f"id:{call_id}")
        if output_index is not None and str(output_index) != "":
            lookup_keys.append(f"out:{output_index}")
        return lookup_keys

    def _find_existing_tool_index(
        *,
        item_id: Any = None,
        call_id: Any = None,
        output_index: Any = None,
    ) -> Optional[int]:
        for key in _build_lookup_keys(
            item_id=item_id,
            call_id=call_id,
            output_index=output_index,
        ):
            if key in tool_index_by_key:
                return tool_index_by_key[key]
        return None

    def _bind_tool_keys(
        tc_idx: int,
        *,
        item_id: Any = None,
        call_id: Any = None,
        output_index: Any = None,
    ) -> None:
        if item_id is not None and str(item_id):
            tool_index_by_key[f"id:{item_id}"] = tc_idx
        if call_id is not None and str(call_id):
            tool_index_by_key[f"call:{call_id}"] = tc_idx
        if output_index is not None and str(output_index) != "":
            tool_index_by_key[f"out:{output_index}"] = tc_idx

    def _resolve_tool_index(
        *,
        item_id: Any = None,
        call_id: Any = None,
        output_index: Any = None,
        forced_tc_idx: Optional[int] = None,
    ) -> int:
        nonlocal next_tool_index
        tc_idx = (
            forced_tc_idx
            if forced_tc_idx is not None
            else _find_existing_tool_index(
                item_id=item_id,
                call_id=call_id,
                output_index=output_index,
            )
        )
        if tc_idx is None:
            tc_idx = next_tool_index
            next_tool_index += 1
        _bind_tool_keys(
            tc_idx,
            item_id=item_id,
            call_id=call_id,
            output_index=output_index,
        )
        st = tool_state_by_index.setdefault(
            tc_idx,
            {
                "call_id": None,
                "has_explicit_call_id": False,
                "has_item_id": False,
                "name": "",
                "buffered_name": "",
                "emitted_args": "",
                "emitted_any": False,
                "args_finalized": False,
                "last_emitted_arg_seq": 0,
                "buffered_chunks": [],
            },
        )
        if item_id is not None and str(item_id):
            st["has_item_id"] = True
        return tc_idx

    def _buffer_unlinked_fragment(
        *,
        item_id: Any = None,
        call_id: Any = None,
        output_index: Any = None,
        name: Any = None,
        args_delta: Optional[str] = None,
        args_full: Optional[str] = None,
    ) -> None:
        keys = set(
            _build_lookup_keys(
                item_id=item_id,
                call_id=call_id,
                output_index=output_index,
            )
        )
        target_entry: Optional[Dict[str, Any]] = None
        if keys:
            for entry in pending_unlinked_calls:
                if keys & entry["keys"]:
                    target_entry = entry
                    break
        if target_entry is None:
            target_entry = {
                "keys": set(),
                "item_id": None,
                "call_id": None,
                "output_index": None,
                "name": "",
                "chunks": [],
                "full_args": None,
            }
            pending_unlinked_calls.append(target_entry)
        target_entry["keys"].update(keys)
        if item_id is not None and str(item_id):
            target_entry["item_id"] = str(item_id)
        if call_id is not None and str(call_id):
            target_entry["call_id"] = str(call_id)
        if output_index is not None and str(output_index) != "":
            target_entry["output_index"] = output_index
        if name and not target_entry["name"]:
            target_entry["name"] = str(name)
        if args_full is not None:
            if args_full or target_entry["full_args"] is None:
                target_entry["full_args"] = args_full
        elif args_delta:
            target_entry["chunks"].append((_next_seq(), args_delta))

    def _absorb_pending_unlinked(
        *,
        item_id: Any = None,
        call_id: Any = None,
        output_index: Any = None,
    ) -> Dict[str, Any]:
        keys = set(
            _build_lookup_keys(
                item_id=item_id,
                call_id=call_id,
                output_index=output_index,
            )
        )
        if not keys or not pending_unlinked_calls:
            return {}
        matched: List[Dict[str, Any]] = []
        remaining: List[Dict[str, Any]] = []
        for entry in pending_unlinked_calls:
            if keys & entry["keys"]:
                matched.append(entry)
            else:
                remaining.append(entry)
        if not matched:
            return {}
        pending_unlinked_calls[:] = remaining
        merged_item_id: Optional[str] = None
        merged_call_id: Optional[str] = None
        merged_name = ""
        merged_chunks: List[tuple[int, str]] = []
        merged_full_args: Optional[str] = None
        for entry in matched:
            if entry.get("item_id") and not merged_item_id:
                merged_item_id = entry["item_id"]
            if entry.get("call_id") and not merged_call_id:
                merged_call_id = entry["call_id"]
            if entry.get("name") and not merged_name:
                merged_name = entry["name"]
            merged_chunks.extend(entry.get("chunks") or [])
            entry_full = entry.get("full_args")
            if entry_full is not None and (entry_full or merged_full_args is None):
                merged_full_args = str(entry_full)
        return {
            "item_id": merged_item_id,
            "call_id": merged_call_id,
            "name": merged_name,
            "chunks": merged_chunks,
            "full_args": merged_full_args,
            "args": (
                merged_full_args
                if merged_full_args not in (None, "")
                else _merge_ordered_arg_chunks(merged_chunks)
            ),
        }

    def _finalize_function_call(
        *,
        item_id: Any = None,
        call_id: Any = None,
        output_index: Any = None,
        name: Any = None,
        raw_args: Any = None,
        extra_chunks: Optional[Iterable[tuple[int, str]]] = None,
        forced_tc_idx: Optional[int] = None,
        is_terminal_flush: bool = False,
    ) -> Optional[NativeStreamChunk]:
        nonlocal saw_tool_calls
        saw_tool_calls = True
        absorbed = _absorb_pending_unlinked(
            item_id=item_id,
            call_id=call_id,
            output_index=output_index,
        )
        effective_item_id = item_id or absorbed.get("item_id")
        effective_call_id = call_id or absorbed.get("call_id")
        effective_name = name or absorbed.get("name")
        tc_idx = _resolve_tool_index(
            item_id=effective_item_id,
            call_id=effective_call_id,
            output_index=output_index,
            forced_tc_idx=forced_tc_idx,
        )
        st = tool_state_by_index[tc_idx]

        explicit_cid = str(effective_call_id or "")
        if explicit_cid and (not st["has_explicit_call_id"] or st["call_id"] != explicit_cid):
            cid_to_send: Optional[str] = explicit_cid
            st["call_id"] = explicit_cid
            st["has_explicit_call_id"] = True
        elif not st["call_id"]:
            fallback_cid = str(effective_item_id or f"call_{tc_idx}")
            cid_to_send = fallback_cid
            st["call_id"] = fallback_cid
        else:
            cid_to_send = None

        fn_name = str(effective_name or st.get("buffered_name") or "")
        st["buffered_name"] = ""
        if fn_name and not st["name"]:
            name_to_send: Optional[str] = fn_name
            st["name"] = fn_name
        else:
            name_to_send = None

        absorbed_full = absorbed.get("full_args")
        explicit_full_supplied = (
            raw_args not in (None, "")
            or absorbed_full not in (None, "")
        )
        slot_incomplete_identity = (not st["has_explicit_call_id"]) or (not st["has_item_id"])
        defer_buffered_args = (
            not explicit_full_supplied
            and not is_terminal_flush
            and bool(pending_unlinked_calls)
            and slot_incomplete_identity
        )

        if defer_buffered_args:
            if absorbed.get("chunks"):
                st["buffered_chunks"].extend(absorbed["chunks"])
            if extra_chunks:
                st["buffered_chunks"].extend(extra_chunks)
            full_args = ""
        else:
            slot_buffered: List[tuple[int, str]] = list(st["buffered_chunks"])
            st["buffered_chunks"].clear()
            if raw_args is not None and raw_args != "":
                if isinstance(raw_args, str):
                    full_args = raw_args
                else:
                    full_args = json.dumps(raw_args, ensure_ascii=False)
            elif absorbed_full not in (None, ""):
                full_args = str(absorbed_full)
            elif st["args_finalized"]:
                # Complete arguments were already finalized/emitted by an earlier done frame;
                # never append stale earlier unlinked fragments absorbed during late ID linkage.
                full_args = ""
            else:
                raw_buffered_chunks: List[tuple[int, str]] = [
                    c
                    for c in (
                        list(absorbed.get("chunks") or [])
                        + slot_buffered
                        + list(extra_chunks or [])
                    )
                    if c[1]
                ]
                if st["emitted_args"]:
                    raw_buffered_chunks = [
                        c for c in raw_buffered_chunks if c[0] > st["last_emitted_arg_seq"]
                    ]
                ordered_buffered = _merge_ordered_arg_chunks(raw_buffered_chunks)
                if ordered_buffered:
                    full_args = st["emitted_args"] + ordered_buffered if st["emitted_args"] else ordered_buffered
                    st["last_emitted_arg_seq"] = max(
                        st["last_emitted_arg_seq"],
                        max(seq for seq, _ in raw_buffered_chunks),
                    )
                else:
                    full_args = ""

        emitted_args: str = st["emitted_args"]
        if not full_args:
            args_to_send: Optional[str] = "" if not st["emitted_any"] else None
        elif not emitted_args:
            args_to_send = full_args
            st["emitted_args"] = full_args
        elif full_args == emitted_args:
            args_to_send = None
        elif full_args.startswith(emitted_args):
            args_to_send = full_args[len(emitted_args):]
            st["emitted_args"] = full_args
        else:
            args_to_send = None

        if explicit_full_supplied and full_args:
            st["args_finalized"] = True

        if (
            not st["emitted_any"]
            or cid_to_send is not None
            or name_to_send is not None
            or (args_to_send is not None and args_to_send != "")
        ):
            st["emitted_any"] = True
            return NativeStreamChunk(
                id=response_id,
                model=model_name,
                choices=[
                    NativeChoice(
                        index=0,
                        delta=NativeMessage(
                            tool_calls=[
                                NativeToolCall(
                                    id=cid_to_send,
                                    index=tc_idx,
                                    function=NativeFunctionCall(
                                        name=name_to_send,
                                        arguments=args_to_send,
                                    ),
                                )
                            ]
                        ),
                    )
                ],
            )
        return None

    def _collect_unemitted_tool_chunks(resp_mapping: Optional[Mapping[str, Any]]) -> List[NativeStreamChunk]:
        chunks_out: List[NativeStreamChunk] = []
        if not isinstance(resp_mapping, Mapping):
            return chunks_out
        for out_idx, out_item in enumerate(resp_mapping.get("output") or []):
            if not isinstance(out_item, Mapping) or out_item.get("type") != "function_call":
                continue
            reconciled = _finalize_function_call(
                item_id=out_item.get("id"),
                call_id=out_item.get("call_id"),
                output_index=out_idx,
                name=out_item.get("name"),
                raw_args=out_item.get("arguments"),
                is_terminal_flush=True,
            )
            if reconciled is not None:
                chunks_out.append(reconciled)
        return chunks_out

    def _flush_pending_unlinked_calls() -> List[NativeStreamChunk]:
        chunks_out: List[NativeStreamChunk] = []
        if pending_unlinked_calls:
            entries = list(pending_unlinked_calls)
            pending_unlinked_calls.clear()
            if len(entries) == 1 and not entries[0].get("name"):
                candidate_slots = [
                    idx
                    for idx, st in tool_state_by_index.items()
                    if not st["has_explicit_call_id"] and not st["emitted_args"]
                ]
                if len(candidate_slots) == 1:
                    entry = entries[0]
                    reconciled = _finalize_function_call(
                        item_id=entry.get("item_id"),
                        call_id=entry.get("call_id"),
                        output_index=entry.get("output_index"),
                        name=entry.get("name"),
                        raw_args=entry.get("full_args"),
                        extra_chunks=entry.get("chunks") or [],
                        forced_tc_idx=candidate_slots[0],
                        is_terminal_flush=True,
                    )
                    if reconciled is not None:
                        chunks_out.append(reconciled)
                    entries = []
            for entry in entries:
                reconciled = _finalize_function_call(
                    item_id=entry.get("item_id"),
                    call_id=entry.get("call_id"),
                    output_index=entry.get("output_index"),
                    name=entry.get("name"),
                    raw_args=entry.get("full_args"),
                    extra_chunks=entry.get("chunks") or [],
                    is_terminal_flush=True,
                )
                if reconciled is not None:
                    chunks_out.append(reconciled)

        for idx, st in list(tool_state_by_index.items()):
            if st["buffered_chunks"]:
                reconciled = _finalize_function_call(
                    forced_tc_idx=idx,
                    is_terminal_flush=True,
                )
                if reconciled is not None:
                    chunks_out.append(reconciled)
        return chunks_out

    def _is_minimax_stream() -> bool:
        return _is_minimax_responses_target(
            model_name or default_model,
            provider=provider,
            endpoint_url=endpoint_url,
        )

    def _collect_unemitted_reasoning(resp_mapping: Optional[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        # F7: Emit canonical reasoning items in wire order without duplicating IDs whose
        # ciphertext arrived on response.completed instead of response.output_item.done.
        missing: List[Dict[str, Any]] = []
        minimax_target = _is_minimax_stream()
        if isinstance(resp_mapping, Mapping):
            for out_idx, out_item in enumerate(resp_mapping.get("output") or []):
                if not isinstance(out_item, Mapping) or out_item.get("type") != "reasoning":
                    continue
                rkey = str(out_item.get("id") or f"idx:{out_idx}")
                if rkey in emitted_reasoning_ids:
                    continue
                emitted_reasoning_ids.add(rkey)
                prior = pending_reasoning_blocks.pop(rkey, None)
                block = _responses_reasoning_item(
                    out_item,
                    minimax_schema=minimax_target,
                )
                if block is None:
                    if prior is not None:
                        missing.append(prior)
                    continue
                if (
                    not minimax_target
                    and prior
                    and block.get("encrypted_content") is None
                    and prior.get("encrypted_content") is not None
                ):
                    block["encrypted_content"] = prior["encrypted_content"]
                missing.append(block)
        for rkey, pending_block in list(pending_reasoning_blocks.items()):
            if rkey not in emitted_reasoning_ids:
                emitted_reasoning_ids.add(rkey)
                missing.append(pending_block)
        pending_reasoning_blocks.clear()
        return missing

    for event_name, data in iter_sse_json_events(
        byte_chunks,
        stop_on_done=True,
        provider=provider,
        secrets=secrets,
        cancel_check=cancel_check,
    ):
        etype = str(data.get("type") or event_name or "")
        resp_obj = data.get("response") if isinstance(data.get("response"), Mapping) else None
        if resp_obj:
            response_id = str(resp_obj.get("id") or response_id)
            model_name = str(resp_obj.get("model") or model_name)

        if etype in {"error", "response.failed"} or data.get("error"):
            err_payload: Mapping[str, Any] = (
                {"error": (resp_obj or {}).get("error") or data.get("error") or data}
            )
            check_in_band_json_error(err_payload, provider=provider, secrets=secrets)
            raise NativeAPIError(
                f"Responses stream error: {err_payload}",
                provider=provider,
                body=err_payload,
                secrets=secrets,
            )

        if etype == "response.output_text.delta":
            delta_text = data.get("delta")
            if delta_text:
                yield NativeStreamChunk(
                    id=response_id,
                    model=model_name,
                    choices=[NativeChoice(index=0, delta=NativeMessage(content=str(delta_text)))],
                )
        elif etype == "response.refusal.delta":
            delta_refusal = data.get("delta")
            if delta_refusal:
                yield NativeStreamChunk(
                    id=response_id,
                    model=model_name,
                    choices=[NativeChoice(index=0, delta=NativeMessage(content=str(delta_refusal)))],
                )
        elif etype in {
            "response.reasoning_summary_text.delta",
            "response.reasoning_text.delta",
            "response.reasoning.delta",
        }:
            delta_reasoning = data.get("delta")
            if delta_reasoning:
                yield NativeStreamChunk(
                    id=response_id,
                    model=model_name,
                    choices=[NativeChoice(index=0, delta=NativeMessage(reasoning_content=str(delta_reasoning)))],
                )
        elif etype == "response.output_item.added":
            item = data.get("item")
            if isinstance(item, Mapping) and item.get("type") == "function_call":
                saw_tool_calls = True
                absorbed = _absorb_pending_unlinked(
                    item_id=item.get("id"),
                    call_id=item.get("call_id"),
                    output_index=data.get("output_index"),
                )
                explicit_cid = str(item.get("call_id") or absorbed.get("call_id") or "")
                tc_index = _resolve_tool_index(
                    item_id=item.get("id") or absorbed.get("item_id"),
                    call_id=explicit_cid or None,
                    output_index=data.get("output_index"),
                )
                st = tool_state_by_index[tc_index]
                call_id = explicit_cid or str(item.get("id") or f"call_{tc_index}")
                name = str(item.get("name") or absorbed.get("name") or "")
                raw_init_args = item.get("arguments")
                if raw_init_args is None or raw_init_args == "":
                    initial_args = str(absorbed.get("args") or "")
                elif isinstance(raw_init_args, str):
                    initial_args = raw_init_args
                else:
                    initial_args = json.dumps(raw_init_args, ensure_ascii=False)
                st["call_id"] = call_id
                st["has_explicit_call_id"] = bool(explicit_cid)
                if name:
                    st["name"] = name
                if initial_args:
                    st["emitted_args"] += initial_args
                st["emitted_any"] = True
                yield NativeStreamChunk(
                    id=response_id,
                    model=model_name,
                    choices=[
                        NativeChoice(
                            index=0,
                            delta=NativeMessage(
                                tool_calls=[
                                    NativeToolCall(
                                        id=call_id,
                                        index=tc_index,
                                        function=NativeFunctionCall(name=name, arguments=initial_args),
                                    )
                                ]
                            ),
                        )
                    ],
                )
        elif etype == "response.output_item.done":
            # F7 & P1-15: Emit reasoning immediately only when encrypted_content is already present
            # and no earlier reasoning item is buffered awaiting completion ciphertext; otherwise defer
            # to response.completed/incomplete so wire order is preserved with zero duplicate IDs.
            item = data.get("item")
            if isinstance(item, Mapping) and item.get("type") == "reasoning":
                minimax_target = _is_minimax_stream()
                rkey = str(
                    item.get("id")
                    or f"idx:{data.get('output_index', len(emitted_reasoning_ids) + len(pending_reasoning_blocks))}"
                )
                rblock = _responses_reasoning_item(
                    item,
                    minimax_schema=minimax_target,
                )
                has_cipher = (not minimax_target) and item.get("encrypted_content") is not None
                if rblock is not None and rkey not in emitted_reasoning_ids:
                    if has_cipher and not pending_reasoning_blocks:
                        emitted_reasoning_ids.add(rkey)
                        yield NativeStreamChunk(
                            id=response_id,
                            model=model_name,
                            choices=[NativeChoice(index=0, delta=NativeMessage(provider_blocks=[rblock]))],
                        )
                    else:
                        pending_reasoning_blocks[rkey] = rblock
            elif isinstance(item, Mapping) and item.get("type") == "function_call":
                reconciled_chunk = _finalize_function_call(
                    item_id=item.get("id") or data.get("item_id"),
                    call_id=item.get("call_id") or data.get("call_id"),
                    output_index=data.get("output_index"),
                    name=item.get("name"),
                    raw_args=item.get("arguments"),
                )
                if reconciled_chunk is not None:
                    yield reconciled_chunk
        elif etype == "response.function_call_arguments.delta":
            raw_item_id = data.get("item_id")
            raw_call_id = data.get("call_id")
            raw_out_idx = data.get("output_index")
            delta_args = str(data.get("delta") or "")

            tc_index: Optional[int] = None
            if not raw_item_id and not raw_call_id and raw_out_idx is None:
                if "out:0" in tool_index_by_key:
                    tc_index = tool_index_by_key["out:0"]
                elif len(tool_state_by_index) == 1:
                    tc_index = next(iter(tool_state_by_index))
                else:
                    raw_out_idx = 0
            if tc_index is None:
                tc_index = _find_existing_tool_index(
                    item_id=raw_item_id,
                    call_id=raw_call_id,
                    output_index=raw_out_idx,
                )

            if tc_index is None:
                # Defer unlinked fragments whose item_id/call_id has not yet been associated
                # with a known output_item.added slot so a later done frame linking both IDs
                # never leaves behind a split/orphan tool index.
                _buffer_unlinked_fragment(
                    item_id=raw_item_id,
                    call_id=raw_call_id,
                    output_index=raw_out_idx,
                    name=data.get("name"),
                    args_delta=delta_args,
                )
                continue

            _bind_tool_keys(
                tc_index,
                item_id=raw_item_id,
                call_id=raw_call_id,
                output_index=raw_out_idx,
            )
            absorbed = _absorb_pending_unlinked(
                item_id=raw_item_id,
                call_id=raw_call_id,
                output_index=raw_out_idx,
            )
            st = tool_state_by_index[tc_index]
            if raw_item_id is not None and str(raw_item_id):
                st["has_item_id"] = True
            eff_call_id = raw_call_id or absorbed.get("call_id")
            eff_name = data.get("name") or absorbed.get("name") or st.get("buffered_name")

            # If an earlier unlinked call_id/item_id fragment is still buffered and this slot
            # still lacks either item_id or explicit call_id, defer emitting argument deltas so
            # a later suffix never gets emitted ahead of an unlinked prefix.
            will_have_explicit_cid = st["has_explicit_call_id"] or bool(eff_call_id)
            slot_incomplete_identity = (not will_have_explicit_cid) or (not st["has_item_id"])
            if pending_unlinked_calls and slot_incomplete_identity:
                if eff_name and not st["name"] and not st["buffered_name"]:
                    st["buffered_name"] = str(eff_name)
                if absorbed.get("chunks"):
                    st["buffered_chunks"].extend(absorbed["chunks"])
                if delta_args:
                    st["buffered_chunks"].append((_next_seq(), delta_args))
                continue

            cid_delta: Optional[str] = None
            if eff_call_id and (not st["has_explicit_call_id"] or st["call_id"] != str(eff_call_id)):
                cid_delta = str(eff_call_id)
                st["call_id"] = cid_delta
                st["has_explicit_call_id"] = True
            name_delta: Optional[str] = None
            st["buffered_name"] = ""
            if eff_name and not st["name"]:
                name_delta = str(eff_name)
                st["name"] = name_delta

            if st["args_finalized"]:
                combined_delta_args = ""
            else:
                cur_chunks = [(_next_seq(), delta_args)] if delta_args else []
                slot_buffered = list(st["buffered_chunks"])
                st["buffered_chunks"].clear()
                all_delta_chunks = [
                    c
                    for c in (list(absorbed.get("chunks") or []) + slot_buffered + cur_chunks)
                    if c[1]
                ]
                if st["emitted_args"]:
                    all_delta_chunks = [
                        c for c in all_delta_chunks if c[0] > st["last_emitted_arg_seq"]
                    ]
                combined_delta_args = _merge_ordered_arg_chunks(all_delta_chunks)
                if all_delta_chunks:
                    st["last_emitted_arg_seq"] = max(
                        st["last_emitted_arg_seq"],
                        max(seq for seq, _ in all_delta_chunks),
                    )
            if combined_delta_args or cid_delta is not None or name_delta is not None:
                saw_tool_calls = True
                if combined_delta_args:
                    st["emitted_args"] += combined_delta_args
                st["emitted_any"] = True
                yield NativeStreamChunk(
                    id=response_id,
                    model=model_name,
                    choices=[
                        NativeChoice(
                            index=0,
                            delta=NativeMessage(
                                tool_calls=[
                                    NativeToolCall(
                                        id=cid_delta,
                                        index=tc_index,
                                        function=NativeFunctionCall(
                                            name=name_delta,
                                            arguments=combined_delta_args or None,
                                        ),
                                    )
                                ]
                            ),
                        )
                    ],
                )
        elif etype == "response.function_call_arguments.done":
            raw_item_id = data.get("item_id")
            raw_call_id = data.get("call_id")
            raw_out_idx = data.get("output_index")
            raw_done_args = data.get("arguments")
            if raw_done_args is None:
                done_args_str = ""
            elif isinstance(raw_done_args, str):
                done_args_str = raw_done_args
            else:
                done_args_str = json.dumps(raw_done_args, ensure_ascii=False)

            tc_index = None
            if not raw_item_id and not raw_call_id and raw_out_idx is None:
                if "out:0" in tool_index_by_key:
                    tc_index = tool_index_by_key["out:0"]
                elif len(tool_state_by_index) == 1:
                    tc_index = next(iter(tool_state_by_index))
                else:
                    raw_out_idx = 0
            if tc_index is None:
                tc_index = _find_existing_tool_index(
                    item_id=raw_item_id,
                    call_id=raw_call_id,
                    output_index=raw_out_idx,
                )

            if tc_index is None:
                _buffer_unlinked_fragment(
                    item_id=raw_item_id,
                    call_id=raw_call_id,
                    output_index=raw_out_idx,
                    name=data.get("name"),
                    args_full=done_args_str,
                )
                continue

            reconciled_chunk = _finalize_function_call(
                item_id=raw_item_id,
                call_id=raw_call_id,
                output_index=raw_out_idx,
                name=data.get("name"),
                raw_args=raw_done_args,
                forced_tc_idx=tc_index,
            )
            if reconciled_chunk is not None:
                yield reconciled_chunk
        elif etype == "response.incomplete":
            saw_terminal = True
            for tc_chunk in _collect_unemitted_tool_chunks(resp_obj):
                yield tc_chunk
            for tc_chunk in _flush_pending_unlinked_calls():
                yield tc_chunk
            missing_reasoning = _collect_unemitted_reasoning(resp_obj)
            usage = _normalize_usage((resp_obj or {}).get("usage") or data.get("usage"))
            yield NativeStreamChunk(
                id=response_id,
                model=model_name,
                choices=[
                    NativeChoice(
                        index=0,
                        delta=NativeMessage(provider_blocks=missing_reasoning or None),
                        finish_reason="length",
                    )
                ],
                usage=usage,
            )
            return
        elif etype == "response.completed":
            saw_terminal = True
            for tc_chunk in _collect_unemitted_tool_chunks(resp_obj):
                yield tc_chunk
            for tc_chunk in _flush_pending_unlinked_calls():
                yield tc_chunk
            missing_reasoning = _collect_unemitted_reasoning(resp_obj)
            usage = _normalize_usage((resp_obj or {}).get("usage") or data.get("usage"))
            resp_status = str((resp_obj or {}).get("status") or "").lower()
            if resp_status == "incomplete":
                finish_reason = "length"
            elif saw_tool_calls:
                finish_reason = "tool_calls"
            else:
                finish_reason = "stop"
            yield NativeStreamChunk(
                id=response_id,
                model=model_name,
                choices=[
                    NativeChoice(
                        index=0,
                        delta=NativeMessage(provider_blocks=missing_reasoning or None),
                        finish_reason=finish_reason,
                    )
                ],
                usage=usage,
            )
            return

    if not saw_terminal:
        raise NativeIncompleteStreamError(
            "OpenAI Responses SSE stream ended without response.completed or response.incomplete event",
            provider=provider,
            secrets=secrets,
            error_code="incomplete_stream",
        )


# ============================================================
# Protocol Adapter Entrypoints (consumed by NativeUnifiedRouter)
# ============================================================


def prepare_openai_request(
    entry: DeploymentSpec,
    messages: List[Dict[str, Any]],
    stream: bool,
    kwargs: Mapping[str, Any],
    *,
    default_timeout: float = 120.0,
) -> PreparedRequest:
    """Build URL, headers, JSON payload, and timeout for OpenAI Chat or Responses protocol."""
    url = entry.endpoint_url or resolve_openai_endpoint_url(
        entry.api_base,
        entry.protocol or "openai_chat",
        provider=entry.provider or "openai",
    )
    headers: Dict[str, str] = {"Content-Type": "application/json"}
    restrict_cross_origin = bool(kwargs.get("_dsa_skip_sensitive_caller_headers"))
    disable_env_expansion = bool(kwargs.get("_dsa_disable_env_expansion"))
    merge_header_overrides(headers, {"extra_headers": entry.extra_headers})
    merge_header_overrides(
        headers,
        kwargs,
        resolve_env_fn=None if disable_env_expansion else resolve_env_reference,
        safe_allowlist_only=restrict_cross_origin,
    )

    req_timeout = kwargs.get("timeout")
    if req_timeout is None:
        req_timeout = entry.timeout if entry.timeout is not None else default_timeout
    auth_timeout = kwargs.get("_dsa_auth_timeout")
    if auth_timeout is None and isinstance(req_timeout, (int, float)):
        auth_timeout = float(req_timeout)

    api_key = entry.api_key or (None if restrict_cross_origin else kwargs.get("api_key"))
    if entry.auth_mode == "vertex_adc":
        if not has_header_case_insensitive(headers, "authorization"):
            from src.llm.vertex_auth import apply_vertex_adc_auth

            apply_vertex_adc_auth(
                headers,
                url=url,
                vertex_credentials=entry.vertex_credentials,
                timeout=auth_timeout,
            )
    elif entry.auth_mode in {"api_key", "azure_default_credential"}:
        if entry.provider in {"azure", "azure_ai"} and has_header_case_insensitive(headers, "authorization"):
            # P1-B: If a per-call Authorization header overrides an Azure api-key deployment,
            # remove any stale api-key header so Azure never receives dual conflicting auth headers.
            for existing_k in [k for k in list(headers.keys()) if k.lower() == "api-key"]:
                headers.pop(existing_k, None)
        elif (
            api_key
            and not has_header_case_insensitive(headers, "api-key")
            and not has_header_case_insensitive(headers, "authorization")
        ):
            headers["api-key"] = str(api_key)
        elif entry.auth_mode == "azure_default_credential" and not has_header_case_insensitive(headers, "api-key"):
            from src.llm.azure_auth import apply_azure_default_credential

            apply_azure_default_credential(headers, url=url, provider=entry.provider, timeout=auth_timeout)
    elif entry.auth_mode == "bearer" and entry.provider in {"azure", "azure_ai"}:
        # P0-3: Explicit Azure Entra Bearer token takes precedence and emits strictly ONE auth header.
        if api_key and not has_header_case_insensitive(headers, "authorization"):
            for existing_k in [k for k in list(headers.keys()) if k.lower() == "api-key"]:
                headers.pop(existing_k, None)
            headers["Authorization"] = f"Bearer {api_key}"
        elif has_header_case_insensitive(headers, "authorization"):
            for existing_k in [k for k in list(headers.keys()) if k.lower() == "api-key"]:
                headers.pop(existing_k, None)
    else:
        if (
            api_key
            and not has_header_case_insensitive(headers, "authorization")
            and not has_header_case_insensitive(headers, "api-key")
        ):
            headers["Authorization"] = f"Bearer {api_key}"

    caller_kwargs = _extract_caller_kwargs(kwargs)
    omit_params = kwargs.get("_dsa_omit_params")
    omit_set = (
        {str(param) for param in omit_params}
        if isinstance(omit_params, (tuple, list, set, frozenset))
        else set()
    )
    effective_defaults = (
        {
            k: v
            for k, v in entry.request_defaults.items()
            if k not in omit_set
        }
        if omit_set and isinstance(entry.request_defaults, Mapping)
        else entry.request_defaults
    )
    if entry.protocol == "openai_responses":
        payload = build_responses_api_payload(
            wire_model=entry.wire_model,
            messages=messages,
            stream=stream,
            deployment_extra_body=entry.extra_body,
            deployment_request_defaults=effective_defaults,
            endpoint_url=url,
            provider=entry.provider or "openai",
            **caller_kwargs,
        )
    else:
        payload = build_chat_completions_payload(
            wire_model=entry.wire_model,
            messages=messages,
            stream=stream,
            deployment_extra_body=entry.extra_body,
            deployment_request_defaults=effective_defaults,
            endpoint_url=url,
            provider=entry.provider or "openai",
            **caller_kwargs,
        )
    for param in omit_set:
        payload.pop(param, None)

    if entry.provider in BEDROCK_PROVIDERS:
        if entry.auth_mode != "bedrock_sigv4" and not has_header_case_insensitive(headers, "authorization"):
            raise NativeConfigError(
                "Provide a Bedrock channel key or configure direct inference with AWS credentials.",
                provider=entry.provider, error_code="missing_credentials",
            )
        route = BedrockRoute(entry.api_base, entry.wire_model, responses=entry.protocol == "openai_responses")
        if stream:
            route.stream_decoder()
        url = route.url(stream)
        if entry.protocol == "openai_responses":
            # The native Responses adapter already owns the payload and both decoders.
            payload.update(model=route.model, store=False)
        else:
            if route.uses_anthropic_messages:
                # The Chat sanitizer strips the signed blocks required on tool continuation.
                payload["messages"] = messages
            payload = route.payload(payload)
            token = None
            if route.api == "messages":
                for name in list(headers):
                    if name.lower() == "authorization":
                        token = headers.pop(name).removeprefix("Bearer ")
            headers.update(route.headers(token, stream))

    return url, headers, payload, req_timeout


def parse_openai_response(
    entry: DeploymentSpec,
    payload: Mapping[str, Any],
    secrets: Iterable[str] = (),
) -> NativeCompletionResponse:
    """Parse OpenAI Chat Completions or Responses JSON response."""
    if entry.protocol == "openai_responses":
        return parse_responses_api_response(
            payload,
            default_model=entry.wire_model,
            provider=entry.provider or "openai",
            endpoint_url=entry.endpoint_url or entry.api_base or "",
            secrets=secrets,
        )
    if entry.provider in BEDROCK_PROVIDERS:
        check_in_band_json_error(payload, provider=entry.provider, secrets=secrets)
        payload = BedrockRoute(entry.api_base, entry.wire_model).completion(dict(payload))
    return parse_chat_completion_response(
        payload,
        default_model=entry.wire_model,
        provider=entry.provider or "openai",
        secrets=secrets,
    )


def _bedrock_stream_chunks(
    entry: DeploymentSpec, chunks: Iterable[bytes], secrets: Iterable[str],
    cancel_check: Optional[Callable[[], None]],
) -> Iterator[NativeStreamChunk]:
    decoder = BedrockStream(BedrockRoute(entry.api_base, entry.wire_model))
    for data in decoder.decode(chunks, secrets=secrets, cancel_check=cancel_check):
        part = parse_chat_completion_stream_chunk(data, provider=entry.provider, secrets=secrets)
        if part is not None:
            yield part


def iter_openai_stream_chunks(
    entry: DeploymentSpec,
    byte_chunks: Iterable[bytes],
    secrets: Iterable[str] = (),
    cancel_check: Optional[Callable[[], None]] = None,
) -> Iterator[NativeStreamChunk]:
    """Iterate normalized stream chunks for OpenAI Chat Completions or Responses SSE."""
    if entry.protocol == "openai_responses":
        return _iter_responses_stream_chunks(
            byte_chunks,
            default_model=entry.wire_model,
            provider=entry.provider or "openai",
            endpoint_url=entry.endpoint_url or entry.api_base or "",
            secrets=secrets,
            cancel_check=cancel_check,
        )
    if entry.provider in BEDROCK_PROVIDERS:
        return _bedrock_stream_chunks(entry, byte_chunks, secrets, cancel_check)
    return _iter_chat_stream_chunks(
        byte_chunks,
        default_model=entry.wire_model,
        provider=entry.provider or "openai",
        secrets=secrets,
        cancel_check=cancel_check,
    )
