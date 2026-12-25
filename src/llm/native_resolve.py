# -*- coding: utf-8 -*-
"""Single shared deployment resolver for the native 4-protocol HTTPX + SSE engine.

Implements invariants R1-R9 from Issue #2622 Phase 2:
- R1 Deterministic protocol precedence (cloud-IAM fallback first, no gpt-5/o3 auto-hijack)
- R2 Fail-closed endpoints aligned with installed LiteLLM defaults (never default non-openai to api.openai.com)
- R3 Origin-bound credentials and env fallbacks + centralized ``os.environ/VAR`` expansion
- R4 Opaque wire model pass-through (strip only single canonical wire prefix, never org namespaces)
- R5 Query-safe ``urlsplit``/``urlunsplit`` URL normalization preserving semicolon params & query args
- R8 Carry allowlisted YAML/deployment generation defaults into ``DeploymentSpec.request_defaults``
- R9 Transport-mode-independent canonical provider registry (no org prefixes)
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import math
import os
import re
from typing import Any, Dict, Iterable, Iterator, Mapping, Optional, Tuple, Union
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from src.llm.bedrock_wire import Route as BedrockRoute, split_api_prefix
from src.llm.native_types import (
    DeploymentSpec,
    NativeBadRequestError,
    NativeConfigError,
    Unsupported,
    extract_client_overrides,
    has_header_case_insensitive,
    merge_header_overrides,
    parse_strict_bool,
)

# ============================================================
# Canonical Provider & Protocol Tables (R1, R2, R3, R4, R9)
# ============================================================

NATIVE_PROTOCOLS: frozenset[str] = frozenset(
    {
        "openai_chat",
        "openai_responses",
        "anthropic",
        "gemini",
    }
)

# Providers whose direct cloud IAM or proprietary inference APIs are not built-in.
# Users configure an OpenAI-compatible endpoint or relay (LLM_CHANNELS=custom) instead.
GATEWAY_REQUIRED_PROVIDERS: frozenset[str] = frozenset(
    {
        "sagemaker",
        "sagemaker_chat",
        "sagemaker_nova",
    }
)

# Deprecated alias retained during Phase 4 transition; only non-native providers remain.
FALLBACK_ONLY_PROVIDERS: frozenset[str] = GATEWAY_REQUIRED_PROVIDERS | frozenset({"azure_text"})

# Native Vertex AI provider prefixes (Gemini REST + Anthropic rawPredict + OpenAI-compat).
NATIVE_VERTEX_WIRE_PROVIDERS: frozenset[str] = frozenset({"vertex_ai", "vertex_ai_beta"})

# Native Azure OpenAI / Foundry provider prefixes (reusing OpenAI Chat/Responses wire codec).
NATIVE_AZURE_WIRE_PROVIDERS: frozenset[str] = frozenset({"azure", "azure_ai"})

# Native Cohere OpenAI-compatibility provider prefixes.
NATIVE_COHERE_WIRE_PROVIDERS: frozenset[str] = frozenset({"cohere", "cohere_chat"})

BEDROCK_PROVIDERS = frozenset({"bedrock", "bedrock_mantle"})

# Canonical wire prefixes that speak native OpenAI-compatible wire protocol.
# NEVER includes org/vendor namespace prefixes such as qwen, glm, zhipu, ark,
# siliconflow, google, or claude (R1, R4, R9).
NATIVE_OPENAI_WIRE_PROVIDERS: frozenset[str] = frozenset(
    {
        *BEDROCK_PROVIDERS,
        "openai",
        "openai_compatible",
        "openai_like",
        "custom",
        "custom_openai",
        "azure",
        "azure_ai",
        "cohere",
        "cohere_chat",
        "deepseek",
        "moonshot",
        "dashscope",
        "zai",
        "minimax",
        "volcengine",
        "openrouter",
        "ollama",
        "ollama_chat",
        "groq",
        "xai",
        "together_ai",
        "fireworks_ai",
        "mistral",
        "perplexity",
        "cerebras",
        "deepinfra",
        "novita",
        "sambanova",
        "nvidia_nim",
        "hosted_vllm",
        "vllm",
        "lm_studio",
        "github",
        "nebius",
        "hyperbolic",
        "featherless_ai",
        "friendliai",
        "huggingface",
        "chutes",
        "xiaomi_mimo",
    }
)

_HF_INFERENCE_PROVIDERS: frozenset[str] = frozenset(
    {
        "together",
        "fireworks-ai",
        "novita",
        "nebius",
        "sambanova",
        "cerebras",
        "deepinfra",
        "featherless-ai",
        "hyperbolic",
        "hf-inference",
        "groq",
        "cohere",
        "replicate",
        "nscale",
        "publicai",
        "scaleway",
        "ovhcloud",
        "wavespeed",
        "zai-org",
        "black-forest-labs",
        "fal-ai",
    }
)

_VERTEX_LOCATION_RE = re.compile(r"^[A-Za-z0-9-]+$")
_VERTEX_PROJECT_RE = re.compile(r"^[A-Za-z0-9._:-]+$")

NATIVE_ANTHROPIC_WIRE_PROVIDERS: frozenset[str] = frozenset({"anthropic"})
NATIVE_GEMINI_WIRE_PROVIDERS: frozenset[str] = frozenset({"gemini"})

# Static snapshot of canonical LiteLLM provider prefixes (R9: transport-mode
# independent; NEVER includes org prefixes qwen/glm/zhipu/ark/siliconflow/google/claude).
CANONICAL_LITELLM_PROVIDERS: frozenset[str] = frozenset(
    {
        "a2a",
        "a2a_agent",
        "ai21",
        "ai21_chat",
        "aiml",
        "aiohttp_openai",
        "amazon_nova",
        "anthropic",
        "anthropic_text",
        "apertis",
        "assemblyai",
        "auto_router",
        "aws_polly",
        "azure",
        "azure_ai",
        "azure_text",
        "baseten",
        "bedrock",
        "bedrock_mantle",
        "black_forest_labs",
        "bytez",
        "cerebras",
        "charity_engine",
        "chatgpt",
        "chutes",
        "clarifai",
        "cloudflare",
        "codestral",
        "cohere",
        "cohere_chat",
        "cometapi",
        "compactifai",
        "cursor",
        "custom",
        "custom_openai",
        "dashscope",
        "databricks",
        "datarobot",
        "deepgram",
        "deepinfra",
        "deepseek",
        "docker_model_runner",
        "dotprompt",
        "elevenlabs",
        "empower",
        "fal_ai",
        "featherless_ai",
        "fireworks_ai",
        "friendliai",
        "galadriel",
        "gemini",
        "gigachat",
        "github",
        "github_copilot",
        "gradient_ai",
        "groq",
        "helicone",
        "heroku",
        "hosted_vllm",
        "huggingface",
        "humanloop",
        "hyperbolic",
        "infinity",
        "jina_ai",
        "lambda_ai",
        "langfuse",
        "langgraph",
        "lemonade",
        "litellm_agent",
        "litellm_proxy",
        "llamafile",
        "lm_studio",
        "manus",
        "maritalk",
        "meta_llama",
        "milvus",
        "minimax",
        "mistral",
        "moonshot",
        "morph",
        "nano-gpt",
        "nebius",
        "nlp_cloud",
        "novita",
        "nscale",
        "nvidia_nim",
        "nvidia_riva",
        "oci",
        "ollama",
        "ollama_chat",
        "oobabooga",
        "openai",
        "openai_like",
        "openrouter",
        "ovhcloud",
        "perplexity",
        "petals",
        "pg_vector",
        "poe",
        "predibase",
        "publicai",
        "ragflow",
        "recraft",
        "reducto",
        "replicate",
        "runwayml",
        "s3_vectors",
        "sagemaker",
        "sagemaker_chat",
        "sagemaker_nova",
        "sambanova",
        "sap",
        "scaleway",
        "snowflake",
        "stability",
        "synthetic",
        "text-completion-codestral",
        "text-completion-openai",
        "together_ai",
        "topaz",
        "triton",
        "v0",
        "vercel_ai_gateway",
        "vertex_ai",
        "vertex_ai_beta",
        "vllm",
        "volcengine",
        "voyage",
        "wandb",
        "watsonx",
        "watsonx_text",
        "xai",
        "xiaomi_mimo",
        "xinference",
        "zai",
    }
)

DEFAULT_OPENAI_BASE = "https://api.openai.com/v1"
DEFAULT_ANTHROPIC_BASE = "https://api.anthropic.com"
DEFAULT_GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_COHERE_COMPAT_BASE = "https://api.cohere.ai/compatibility/v1"
DEFAULT_AZURE_API_VERSION = "2024-10-21"
DEFAULT_AZURE_AI_API_VERSION = "2024-05-01-preview"

# Verified official default bases (R2).
# Providers omitted here (e.g. custom, openai_compatible, vllm, hosted_vllm,
# lm_studio, azure, azure_ai) MUST provide an explicit api_base or env base and fail closed otherwise.
VERIFIED_DEFAULT_PROVIDER_BASES: Dict[str, str] = {
    "openai": DEFAULT_OPENAI_BASE,
    "anthropic": DEFAULT_ANTHROPIC_BASE,
    "gemini": DEFAULT_GEMINI_BASE,
    "cohere": DEFAULT_COHERE_COMPAT_BASE,
    "cohere_chat": DEFAULT_COHERE_COMPAT_BASE,
    "deepseek": "https://api.deepseek.com/v1",
    "moonshot": "https://api.moonshot.ai/v1",
    "dashscope": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "zai": "https://api.z.ai/api/paas/v4",
    "minimax": "https://api.minimax.io/v1",
    "volcengine": "https://ark.cn-beijing.volces.com/api/v3",
    "ark": "https://ark.cn-beijing.volces.com/api/v3",
    "openrouter": "https://openrouter.ai/api/v1",
    "ollama": "http://localhost:11434/v1",
    "ollama_chat": "http://localhost:11434/v1",
    "groq": "https://api.groq.com/openai/v1",
    "xai": "https://api.x.ai/v1",
    "together_ai": "https://api.together.xyz/v1",
    "fireworks_ai": "https://api.fireworks.ai/inference/v1",
    "mistral": "https://api.mistral.ai/v1",
    "perplexity": "https://api.perplexity.ai",
    "cerebras": "https://api.cerebras.ai/v1",
    "deepinfra": "https://api.deepinfra.com/v1/openai",
    "huggingface": "https://router.huggingface.co/v1",
    "sambanova": "https://api.sambanova.ai/v1",
    "novita": "https://api.novita.ai/v3/openai",
    "nebius": "https://api.studio.nebius.com/v1",
    "nvidia_nim": "https://integrate.api.nvidia.com/v1",
    "hyperbolic": "https://api.hyperbolic.xyz/v1",
    "featherless_ai": "https://api.featherless.ai/v1",
    "friendliai": "https://api.friendli.ai/serverless/v1",
    "chutes": "https://llm.chutes.ai/v1",
}

# Standard provider env base URL lookup order (R2).
PROVIDER_ENV_BASES: Dict[str, Tuple[str, ...]] = {
    "openai": ("OPENAI_API_BASE", "OPENAI_BASE_URL"),
    "anthropic": ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_BASE"),
    "gemini": ("GEMINI_API_BASE", "GOOGLE_API_BASE"),
    "azure": ("AZURE_API_BASE", "AZURE_OPENAI_ENDPOINT"),
    "azure_ai": ("AZURE_AI_API_BASE", "AZURE_API_BASE"),
    "cohere": ("COHERE_API_BASE",),
    "cohere_chat": ("COHERE_API_BASE",),
    "ollama": ("OLLAMA_API_BASE",),
    "ollama_chat": ("OLLAMA_API_BASE",),
    "openrouter": ("OPENROUTER_API_BASE",),
    "deepseek": ("DEEPSEEK_API_BASE",),
    "moonshot": ("MOONSHOT_API_BASE",),
    "dashscope": ("DASHSCOPE_API_BASE",),
    "zai": ("ZAI_API_BASE",),
    "minimax": ("MINIMAX_API_BASE",),
    "volcengine": ("VOLCENGINE_API_BASE",),
    "ark": ("VOLCENGINE_API_BASE",),
    "groq": ("GROQ_API_BASE",),
    "xai": ("XAI_API_BASE",),
    "together_ai": ("TOGETHERAI_API_BASE", "TOGETHER_API_BASE"),
    "fireworks_ai": ("FIREWORKS_AI_API_BASE",),
    "mistral": ("MISTRAL_API_BASE",),
    "perplexity": ("PERPLEXITYAI_API_BASE",),
    "cerebras": ("CEREBRAS_API_BASE",),
    "deepinfra": ("DEEPINFRA_API_BASE",),
    "huggingface": ("HUGGINGFACE_API_BASE", "HF_API_BASE"),
    "sambanova": ("SAMBANOVA_API_BASE",),
    "novita": ("NOVITA_API_BASE",),
    "nebius": ("NEBIUS_API_BASE",),
    "nvidia_nim": ("NVIDIA_NIM_API_BASE",),
    "hyperbolic": ("HYPERBOLIC_API_BASE",),
    "featherless_ai": ("FEATHERLESS_AI_API_BASE",),
    "friendliai": ("FRIENDLI_API_BASE",),
    "chutes": ("CHUTES_API_BASE",),
    "github": ("GITHUB_API_BASE",),
}

# Standard provider env API key lookup order (R3).
PROVIDER_ENV_KEYS: Dict[str, Tuple[str, ...]] = {
    "bedrock": ("AWS_BEARER_TOKEN_BEDROCK",),
    "bedrock_mantle": ("AWS_BEARER_TOKEN_BEDROCK",),
    "openai": ("OPENAI_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "azure": ("AZURE_API_KEY", "AZURE_OPENAI_API_KEY"),
    "azure_ai": ("AZURE_AI_API_KEY", "AZURE_API_KEY"),
    "cohere": ("COHERE_API_KEY", "CO_API_KEY"),
    "cohere_chat": ("COHERE_API_KEY", "CO_API_KEY"),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "moonshot": ("MOONSHOT_API_KEY",),
    "dashscope": ("DASHSCOPE_API_KEY",),
    "zai": ("ZAI_API_KEY",),
    "minimax": ("MINIMAX_API_KEY",),
    "volcengine": ("VOLCENGINE_API_KEY", "ARK_API_KEY"),
    "ark": ("ARK_API_KEY", "VOLCENGINE_API_KEY"),
    "openrouter": ("OPENROUTER_API_KEY",),
    "groq": ("GROQ_API_KEY",),
    "xai": ("XAI_API_KEY",),
    "together_ai": ("TOGETHERAI_API_KEY", "TOGETHER_API_KEY"),
    "fireworks_ai": ("FIREWORKS_AI_API_KEY", "FIREWORKS_API_KEY"),
    "mistral": ("MISTRAL_API_KEY",),
    "perplexity": ("PERPLEXITYAI_API_KEY", "PERPLEXITY_API_KEY"),
    "cerebras": ("CEREBRAS_API_KEY",),
    "deepinfra": ("DEEPINFRA_API_KEY",),
    "huggingface": ("HF_TOKEN", "HUGGINGFACE_API_KEY"),
    "sambanova": ("SAMBANOVA_API_KEY",),
    "novita": ("NOVITA_API_KEY",),
    "nebius": ("NEBIUS_API_KEY",),
    "nvidia_nim": ("NVIDIA_NIM_API_KEY",),
    "hyperbolic": ("HYPERBOLIC_API_KEY",),
    "featherless_ai": ("FEATHERLESS_AI_API_KEY",),
    "friendliai": ("FRIENDLI_TOKEN", "FRIENDLIAI_API_KEY"),
    "chutes": ("CHUTES_API_KEY",),
    "github": ("GITHUB_API_KEY", "GITHUB_TOKEN"),
    "ollama": (),
    "ollama_chat": (),
}

ALLOWED_REQUEST_DEFAULT_KEYS: frozenset[str] = frozenset(
    {
        "temperature",
        "top_p",
        "top_k",
        "max_tokens",
        "max_completion_tokens",
        "max_output_tokens",
        "stop",
        "stop_sequences",
        "seed",
        "presence_penalty",
        "frequency_penalty",
        "response_format",
        "reasoning_effort",
        "thinking",
        "thinking_config",
        "generation_config",
        "store",
        "parallel_tool_calls",
        "prompt_cache_key",
        "prompt_cache_retention",
        "stream_options",
        "user",
        "logit_bias",
        "logprobs",
        "top_logprobs",
        "n",
        "service_tier",
    }
)

_KNOWN_DEPLOYMENT_OR_CALL_KEYS: frozenset[str] = frozenset(
    {
        "model",
        "messages",
        "stream",
        "tools",
        "tool_choice",
        "api_key",
        "api_base",
        "base_url",
        "extra_headers",
        "headers",
        "default_headers",
        "extra_body",
        "custom_llm_provider",
        "wire_protocol",
        "api_surface",
        "dsa_channel_protocol",
        "priority",
        "order",
        "timeout",
        "request_timeout",
        "num_retries",
        "max_retries",
        "fallbacks",
        "metadata",
        "caching",
        "drop_params",
        "client",
        "rpm",
        "tpm",
        "max_parallel_requests",
        "weight",
        "tags",
        "stream_timeout",
        "api_version",
        "azure_ad_token",
        "vertex_project",
        "vertex_location",
        "vertex_credentials",
    }
)

_COHERE_UNSUPPORTED_REQUEST_DEFAULT_KEYS: frozenset[str] = frozenset(
    {
        "parallel_tool_calls",
        "n",
        "store",
        "stream_options",
        "logit_bias",
        "logprobs",
        "top_logprobs",
        "service_tier",
        "prompt_cache_key",
        "prompt_cache_retention",
    }
)

_PROTOCOL_SUPPORTED_REQUEST_DEFAULT_KEYS: Dict[str, frozenset[str]] = {
    "openai_chat": frozenset(
        {
            "temperature",
            "top_p",
            "max_tokens",
            "max_completion_tokens",
            "stop",
            "seed",
            "presence_penalty",
            "frequency_penalty",
            "response_format",
            "reasoning_effort",
            "prompt_cache_key",
            "prompt_cache_retention",
            "store",
            "parallel_tool_calls",
            "stream_options",
            "user",
            "logit_bias",
            "logprobs",
            "top_logprobs",
            "n",
            "service_tier",
        }
    ),
    "openai_responses": frozenset(
        {
            "temperature",
            "top_p",
            "max_tokens",
            "max_completion_tokens",
            "max_output_tokens",
            "response_format",
            "reasoning_effort",
            "prompt_cache_key",
            "prompt_cache_retention",
            "store",
            "parallel_tool_calls",
            "user",
        }
    ),
    "anthropic": frozenset(
        {
            "temperature",
            "top_p",
            "top_k",
            "max_tokens",
            "max_completion_tokens",
            "max_output_tokens",
            "stop",
            "stop_sequences",
            "response_format",
            "thinking",
            "reasoning_effort",
            "parallel_tool_calls",
        }
    ),
    "gemini": frozenset(
        {
            "temperature",
            "top_p",
            "top_k",
            "max_tokens",
            "max_completion_tokens",
            "max_output_tokens",
            "stop",
            "stop_sequences",
            "seed",
            "presence_penalty",
            "frequency_penalty",
            "response_format",
            "thinking",
            "thinking_config",
            "reasoning_effort",
            "generation_config",
        }
    ),
}

_LOCALHOST_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})
_GEMINI_VERSION_SEGMENT_RE = re.compile(r"/(?:v1|v1beta1|v1beta|v1alpha)(?:/|$)", re.IGNORECASE)


# ============================================================
# Centralized os.environ/VAR Expansion & URL Helpers (R3, R5)
# ============================================================


_NATIVE_RESOLVE_ENV: contextvars.ContextVar[Optional[Mapping[str, str]]] = contextvars.ContextVar(
    "native_resolve_env",
    default=None,
)


@contextlib.contextmanager
def scoped_env_mapping(env: Optional[Mapping[str, str]]) -> Iterator[None]:
    """Temporarily bind a request-scoped env mapping for ``native_resolve`` lookups."""
    if env is None:
        yield
        return
    token = _NATIVE_RESOLVE_ENV.set(env)
    try:
        yield
    finally:
        _NATIVE_RESOLVE_ENV.reset(token)


def _resolve_env_mapping(env: Optional[Mapping[str, str]] = None) -> Mapping[str, str]:
    if env is not None:
        return env
    scoped = _NATIVE_RESOLVE_ENV.get()
    if scoped is not None:
        return scoped
    return os.environ


def _get_env(name: str, default: str = "", *, env: Optional[Mapping[str, str]] = None) -> str:
    value = _resolve_env_mapping(env).get(name)
    return default if value is None else str(value)


def find_unresolved_env_var(
    value: Any,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Return the missing env var name if ``value`` is an unset ``os.environ/VAR`` ref."""
    if not isinstance(value, str) or not value.startswith("os.environ/"):
        return None
    env_name = value.split("/", 1)[1].strip()
    if not env_name:
        return "<empty>"
    if not _get_env(env_name, "", env=env).strip():
        return env_name
    return None


def resolve_env_reference(
    value: Any,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Any:
    """Resolve ``os.environ/VAR`` syntax used in LiteLLM YAML configs."""
    if isinstance(value, str) and value.startswith("os.environ/"):
        env_name = value.split("/", 1)[1].strip()
        return _get_env(env_name, "", env=env) if env_name else ""
    return value


def resolve_headers_env(
    headers: Optional[Mapping[str, Any]],
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """Copy a header mapping while resolving any ``os.environ/VAR`` values."""
    if not isinstance(headers, Mapping):
        return {}
    resolved: Dict[str, str] = {}
    for key, raw_value in headers.items():
        header_name = str(key).strip()
        if not header_name:
            continue
        value = resolve_env_reference(raw_value, env=env)
        if value is None:
            continue
        resolved[header_name] = str(value)
    return resolved


def normalize_endpoint_url(url: Any) -> str:
    """Normalize scheme/host case, implicit default port, and trailing slash via ``urlsplit``."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        split = urlsplit(raw)
        port = split.port
    except ValueError:
        return raw.rstrip("/")
    if split.scheme and split.netloc:
        scheme = split.scheme.lower()
        host = (split.hostname or "").lower()
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        default_port = 443 if scheme == "https" else (80 if scheme == "http" else None)
        userinfo = ""
        if split.username is not None:
            userinfo = split.username
            if split.password is not None:
                userinfo = f"{userinfo}:{split.password}"
            userinfo = f"{userinfo}@"
        if host:
            if port is not None and port != default_port:
                normalized_netloc = f"{userinfo}{host}:{port}"
            else:
                normalized_netloc = f"{userinfo}{host}"
        else:
            normalized_netloc = split.netloc.lower()
        normalized_path = split.path.rstrip("/")
        return urlunsplit(
            (
                scheme,
                normalized_netloc,
                normalized_path,
                split.query,
                "",
            )
        )
    return raw.rstrip("/")


def url_origin(url: Optional[str]) -> Optional[Tuple[str, str, int]]:
    """Return canonical ``(scheme, hostname, port)`` origin tuple for a URL, or ``None``."""
    raw = str(url or "").strip()
    if not raw:
        return None
    try:
        split = urlsplit(raw)
        port = split.port
    except ValueError:
        return None
    scheme = split.scheme.lower()
    host = (split.hostname or "").strip().lower()
    if not scheme or not host:
        return None
    if port is None:
        port = 443 if scheme == "https" else (80 if scheme == "http" else 0)
    return (scheme, host, port)


def is_localhost_url(url: Optional[str]) -> bool:
    """Return True when ``url`` points at a loopback/localhost host."""
    origin = url_origin(url)
    return origin is not None and origin[1] in _LOCALHOST_HOSTS


def is_official_openai_url(url: Optional[str]) -> bool:
    """Return True when ``url`` points to official OpenAI API host."""
    origin = url_origin(url)
    return origin is not None and origin[1] == "api.openai.com"


# ============================================================
# R5 Query-Safe Protocol Endpoint URL Normalizers
# ============================================================


def resolve_openai_endpoint_url(
    api_base: str,
    protocol: str,
    *,
    provider: str = "openai",
) -> str:
    """Normalize OpenAI Chat or Responses endpoint URL via ``urlsplit``/``urlunsplit``.

    - Preserves existing query parameters and semicolon path parameters.
    - Normalizes bare Ollama origins (``http://127.0.0.1:11434``) to ``/v1/chat/completions``.
    - Deduplicates ``/chat/completions`` and ``/responses``.
    - Never rewrites an explicit full endpoint of the opposite surface (raises ValueError).
    """
    raw = str(api_base or "").strip()
    if not raw:
        raise ValueError("Missing api_base for OpenAI endpoint resolution")

    split = urlsplit(raw)
    path = split.path.rstrip("/")
    lower_path = path.lower()
    target_suffix = "/responses" if protocol == "openai_responses" else "/chat/completions"

    if protocol == "openai_responses" and lower_path.endswith("/chat/completions"):
        raise ValueError(
            "Explicit /chat/completions endpoint cannot be rewritten to OpenAI Responses surface"
        )
    if protocol == "openai_chat" and lower_path.endswith("/responses"):
        raise ValueError(
            "Explicit /responses endpoint cannot be rewritten to OpenAI Chat Completions surface"
        )

    if provider in {"ollama", "ollama_chat"} and path == "":
        path = "/v1"
        lower_path = "/v1"

    if not lower_path.endswith(target_suffix):
        path = f"{path}{target_suffix}"

    return urlunsplit((split.scheme, split.netloc, path, split.query, split.fragment))


def _is_official_vertex_origin(url: str) -> bool:
    """Return True only for official HTTPS Google Vertex AI ``aiplatform.googleapis.com`` origins."""
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        split = urlsplit(raw)
        port = split.port
    except ValueError:
        return False
    if split.scheme.lower() != "https":
        return False
    if port is not None and port != 443:
        return False
    host = (split.hostname or "").strip().lower()
    if host == "aiplatform.googleapis.com":
        return True
    suffix = "-aiplatform.googleapis.com"
    if host.endswith(suffix):
        region = host[: -len(suffix)]
        return bool(region) and bool(_VERTEX_LOCATION_RE.fullmatch(region)) and not region.startswith("-") and not region.endswith("-")
    return False


def _is_official_azure_origin(url: str) -> bool:
    """Return True for official HTTPS Azure OpenAI / Azure AI Foundry hosts."""
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        split = urlsplit(raw)
        port = split.port
    except ValueError:
        return False
    if split.scheme.lower() != "https" or "@" in split.netloc or "\\" in raw:
        return False
    if port is not None and port != 443:
        return False
    host = (split.hostname or "").lower()
    if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host):
        return False
    official_suffixes = (
        ".openai.azure.com",
        ".services.ai.azure.com",
        ".cognitiveservices.azure.com",
        ".inference.ai.azure.com",
        ".models.ai.azure.com",
    )
    return any(host.endswith(suf) and len(host) > len(suf) for suf in official_suffixes)


def allows_azure_default_credential(
    provider: str, url: Optional[str] = None, *, env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Allow ambient Entra credentials only on the provider's operator-configured Azure origin."""
    from src.config import parse_env_bool

    values = _resolve_env_mapping(env)
    if provider not in NATIVE_AZURE_WIRE_PROVIDERS or not parse_env_bool(values.get("AZURE_USE_DEFAULT_CREDENTIAL")):
        return False
    base = next((value for name in PROVIDER_ENV_BASES[provider] if (value := values.get(name, "").strip())), "")
    target = base if url is None else url
    return (
        _is_official_azure_origin(base)
        and _is_official_azure_origin(target)
        and url_origin(base) == url_origin(target)
    )


def _validate_http_endpoint_url(url: str) -> Optional[str]:
    """Return an error message if ``url`` is not a valid HTTP(S) URL with a valid host/port."""
    raw = str(url or "").strip()
    if not raw:
        return "Endpoint URL is empty"
    try:
        split = urlsplit(raw)
        _ = split.port
    except ValueError as exc:
        return f"Malformed endpoint URL: {exc}"
    if split.scheme.lower() not in {"http", "https"} or not (split.hostname or "").strip():
        return f"Endpoint URL must be a valid http(s) URL: {raw!r}"
    return None


def resolve_azure_endpoint_url(
    api_base: str,
    wire_model: str,
    protocol: str,
    *,
    provider: str = "azure",
    api_version: Optional[str] = None,
    explicit_api_version: Optional[str] = None,
) -> str:
    """Resolve Azure OpenAI (classic + v1) and Azure AI Foundry Chat/Responses URLs.

    Preserves existing query parameters, rejects conflicting ``api-version`` query
    vs deployment param values, avoids double-appending ``/openai/deployments/``,
    and routes Responses requests from resource-root bases to ``/openai/v1/responses``
    (keeping ``/openai/v1`` free of legacy dated versions unless explicitly supplied).
    """
    raw = str(api_base or "").strip()
    if not raw:
        raise ValueError("Missing api_base for Azure endpoint resolution")

    split = urlsplit(raw)
    path = split.path.rstrip("/")
    lower_path = path.lower()
    target_suffix = "/responses" if protocol == "openai_responses" else "/chat/completions"

    if protocol == "openai_responses" and lower_path.endswith("/chat/completions"):
        raise ValueError(
            "Explicit /chat/completions endpoint cannot be rewritten to OpenAI Responses surface"
        )
    if protocol == "openai_chat" and lower_path.endswith("/responses"):
        raise ValueError(
            "Explicit /responses endpoint cannot be rewritten to OpenAI Chat Completions surface"
        )

    query_pairs = parse_qsl(split.query, keep_blank_values=True)
    existing_api_versions = [v for k, v in query_pairs if k.lower() == "api-version" and v.strip()]
    clean_explicit_ver = str(explicit_api_version or "").strip()
    if clean_explicit_ver and existing_api_versions and existing_api_versions[0].strip() != clean_explicit_ver:
        raise ValueError(
            f"Conflicting Azure api-version: URL query has '{existing_api_versions[0]}' "
            f"but deployment api_version is '{clean_explicit_ver}'"
        )

    is_v1_path = "/openai/v1" in lower_path
    is_full_endpoint = lower_path.endswith("/chat/completions") or lower_path.endswith("/responses")
    has_deployments_segment = "/openai/deployments/" in lower_path

    uses_v1_surface = is_v1_path
    if is_full_endpoint:
        normalized_path = path
    elif is_v1_path:
        normalized_path = f"{path}{target_suffix}"
    elif protocol == "openai_responses":
        # Azure OpenAI / Foundry Responses REST contract uses /openai/v1/responses
        # with the deployment name in JSON body "model" (never /openai/deployments/<dep>/responses).
        if has_deployments_segment:
            dep_idx = lower_path.find("/openai/deployments/")
            root_path = path[:dep_idx]
        elif lower_path.endswith("/openai"):
            root_path = path[:-7]
        elif lower_path.endswith("/models"):
            root_path = path[:-7]
        else:
            root_path = path
        normalized_path = f"{root_path}/openai/v1/responses"
        uses_v1_surface = True
    elif has_deployments_segment:
        normalized_path = f"{path}{target_suffix}"
    elif provider == "azure_ai":
        if lower_path.endswith("/models"):
            normalized_path = f"{path}{target_suffix}"
        else:
            normalized_path = f"{path}/models{target_suffix}"
    else:
        base_path = path[:-7] if lower_path.endswith("/openai") else path
        deployment_name = str(wire_model or "").strip().lstrip("/")
        if not deployment_name:
            raise ValueError("Azure OpenAI deployment name is empty")
        normalized_path = f"{base_path}/openai/deployments/{deployment_name}{target_suffix}"

    effective_version = clean_explicit_ver
    if not effective_version and not existing_api_versions and not uses_v1_surface:
        default_ver = DEFAULT_AZURE_AI_API_VERSION if provider == "azure_ai" else DEFAULT_AZURE_API_VERSION
        effective_version = str(api_version or "").strip() or default_ver

    if effective_version and not existing_api_versions:
        query_pairs.append(("api-version", effective_version))

    merged_query = urlencode(query_pairs)
    return urlunsplit((split.scheme, split.netloc, normalized_path, merged_query, split.fragment))


def resolve_anthropic_endpoint_url(api_base: str) -> str:
    """Normalize Anthropic ``/v1/messages`` URL via ``urlsplit``/``urlunsplit``."""
    raw = str(api_base or "").strip()
    if not raw:
        raise ValueError("Missing api_base for Anthropic endpoint resolution")

    split = urlsplit(raw)
    path = split.path.rstrip("/")
    lower_path = path.lower()

    if (
        lower_path.endswith("/v1/messages")
        or lower_path.endswith("/messages")
        or lower_path.endswith(":rawpredict")
        or lower_path.endswith(":streamrawpredict")
    ):
        normalized_path = path
    elif lower_path.endswith("/v1"):
        normalized_path = f"{path}/messages"
    else:
        normalized_path = f"{path}/v1/messages"

    return urlunsplit((split.scheme, split.netloc, normalized_path, split.query, split.fragment))


def resolve_vertex_claude_endpoint_url(
    endpoint_url: str,
    *,
    wire_model: str = "",
    stream: bool = False,
) -> str:
    """Resolve a Vertex AI Anthropic endpoint between ``:rawPredict`` and ``:streamRawPredict``."""
    raw = str(endpoint_url or "").strip()
    if not raw:
        raise ValueError("Missing endpoint URL for Vertex Claude resolution")
    split = urlsplit(raw)
    path = split.path.rstrip("/")
    lower_path = path.lower()
    target = ":streamRawPredict" if stream else ":rawPredict"
    for suffix in (":streamrawpredict", ":rawpredict"):
        if lower_path.endswith(suffix):
            path = path[: -len(suffix)] + target
            return urlunsplit((split.scheme, split.netloc, path, split.query, split.fragment))
    if "/models/" not in lower_path:
        clean_model = str(wire_model or "").strip().lstrip("/")
        if clean_model:
            return urlunsplit((split.scheme, split.netloc, f"{path}/models/{clean_model}{target}", split.query, split.fragment))
    return urlunsplit((split.scheme, split.netloc, f"{path}{target}", split.query, split.fragment))


def resolve_gemini_endpoint_url(
    api_base: str,
    wire_model: str,
    *,
    stream: bool = False,
) -> str:
    """Normalize Gemini REST URL via ``urlsplit``/``urlunsplit`` with query-safe ``alt=sse`` merge.

    Appends ``/v1beta`` for any host (official OR custom reverse proxy) whose path
    lacks ``/v1``, ``/v1beta``, ``/v1alpha``, or ``/models/``. Preserves existing
    query parameters such as ``?key=...``.
    """
    raw = str(api_base or "").strip()
    if not raw:
        raise ValueError("Missing api_base for Gemini endpoint resolution")

    split = urlsplit(raw)
    path = split.path.rstrip("/")
    query_pairs = parse_qsl(split.query, keep_blank_values=True)
    method = ":streamGenerateContent" if stream else ":generateContent"

    lower_path = path.lower()
    matched_method = False
    for existing_suffix in (":streamgeneratecontent", ":generatecontent"):
        if lower_path.endswith(existing_suffix):
            path = path[: -len(existing_suffix)] + method
            matched_method = True
            break

    if not matched_method:
        if "/models/" not in lower_path and not _GEMINI_VERSION_SEGMENT_RE.search(path):
            path = f"{path}/v1beta"
        clean_model = str(wire_model or "").strip().lstrip("/")
        if clean_model and not clean_model.startswith("models/"):
            clean_model = f"models/{clean_model}"
        if clean_model:
            if not path.lower().endswith(f"/{clean_model.lower()}"):
                path = f"{path}/{clean_model}"
        path = f"{path}{method}"

    if stream:
        query_pairs = [(k, v) for k, v in query_pairs if k.lower() != "alt"]
        query_pairs.append(("alt", "sse"))
    else:
        query_pairs = [(k, v) for k, v in query_pairs if not (k.lower() == "alt" and v.lower() == "sse")]

    merged_query = urlencode(query_pairs)
    return urlunsplit((split.scheme, split.netloc, path, merged_query, split.fragment))


# ============================================================
# Protocol, Wire Model, Base URL, and Credential Resolution
# ============================================================


def _normalize_wire_protocol(raw: Optional[str]) -> Optional[str]:
    cleaned = str(raw or "").strip().lower().replace("-", "_")
    if not cleaned:
        return None
    if cleaned in {"openai_chat", "chat", "chat_completions", "chat_completion"}:
        return "openai_chat"
    if cleaned in {"openai_responses", "responses", "response", "responses_api"}:
        return "openai_responses"
    if cleaned in {"anthropic", "anthropic_messages", "messages"}:
        return "anthropic"
    if cleaned in {"gemini", "gemini_generate_content", "google_gemini"}:
        return "gemini"
    return f"__invalid__:{cleaned}"


def _normalize_api_surface(raw: Optional[str]) -> str:
    cleaned = str(raw or "").strip().lower().replace("-", "_")
    if cleaned in {"chat", "chat_completion", "chat_completions", "completions", "openai_chat"}:
        return "chat_completions"
    if cleaned in {"response", "responses", "responses_api", "openai_responses"}:
        return "responses"
    return ""


def _parse_responses_encoding(model: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Decode ``responses/<m>``, ``openai/responses/<m>``, or ``openai_compatible/responses/<m>``.

    Returns ``(provider, wire_model, encoded_surface)`` if matched, else ``(None, None, None)``.
    """
    raw = str(model or "").strip()
    if "/" not in raw:
        return None, None, None
    prefix, rest = raw.split("/", 1)
    prefix_l = prefix.strip().lower()
    rest_clean = rest.strip()
    if prefix_l == "responses" and rest_clean:
        return None, rest_clean, "responses"
    if prefix_l in {"openai", "openai_compatible"} and rest_clean.lower().startswith("responses/"):
        inner = rest_clean.split("/", 1)[1].strip()
        if inner:
            return prefix_l, inner, "responses"
    return None, None, None


def _detect_protocol_from_api_base(api_base: str) -> Optional[str]:
    """R1 step 7: infer protocol from ``api_base`` host/path without corrupting query params."""
    raw = str(api_base or "").strip()
    if not raw:
        return None
    try:
        split = urlsplit(raw)
    except ValueError:
        return "openai_chat"
    host = (split.hostname or "").strip().lower()
    path = (split.path or "").strip().rstrip("/").lower()

    # Gemini OpenAI-compatibility endpoint or any explicit /openai path MUST win over host rules.
    if "/v1beta/openai" in path or path == "/openai" or path.endswith("/openai") or "/openai/" in path:
        return "openai_chat"
    if host == "api.anthropic.com" or host.endswith(".anthropic.com") or path.endswith("/messages"):
        return "anthropic"
    if (
        host == "generativelanguage.googleapis.com"
        or ":generatecontent" in path
        or ":streamgeneratecontent" in path
    ):
        return "gemini"
    if path.endswith("/responses"):
        return "openai_responses"
    return "openai_chat"


def _bedrock_channel_declares(model: str) -> bool:
    """A skipped channel still owns its native aliases, even with no deployments."""
    from src.config import normalize_llm_channel_model, parse_env_bool

    for name in _get_env("LLM_CHANNELS").split(","):
        prefix = f"LLM_{name.strip().upper()}"
        if not name.strip() or not parse_env_bool(_get_env(f"{prefix}_ENABLED"), default=True):
            continue
        if model not in (m.strip() for m in _get_env(f"{prefix}_MODELS").split(",")):
            continue
        # A relay's bedrock/... wire ID belongs to a different local alias.
        if normalize_llm_channel_model(
            model, _get_env(f"{prefix}_PROTOCOL"), _get_env(f"{prefix}_BASE_URL"),
        ) == model:
            return True
    return False


def _bedrock_region_base(provider: str) -> str:
    region = _get_env("AWS_REGION").strip() or _get_env("AWS_DEFAULT_REGION").strip()
    if not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-\d+", region):
        return ""
    if provider == "bedrock_mantle":
        return f"https://bedrock-mantle.{region}.api.aws/v1"
    return f"https://bedrock-runtime.{region}.amazonaws.com/openai/v1"


def _bedrock_base_matches(provider: str, base: str) -> bool:
    # Restrict the AWS bearer key to the selected service, even when a
    # channel supplies an explicit base or a vendor-specific env override.
    pattern = (
        r"https://bedrock-mantle\.[a-z0-9-]+\.api\.aws/(?:openai/)?v1"
        if provider == "bedrock_mantle"
        else r"https://bedrock-runtime\.[a-z0-9-]+\.amazonaws\.com/openai/v1"
    )
    return re.fullmatch(pattern, base.rstrip("/")) is not None


def _resolve_provider_env_base(provider: str) -> str:
    if provider in BEDROCK_PROVIDERS:
        return _bedrock_region_base(provider)
    env_names = list(PROVIDER_ENV_BASES.get(provider, ()))
    if provider and re.fullmatch(r"[a-z0-9_]+", provider):
        generic_env = f"{provider.upper()}_API_BASE"
        if generic_env not in env_names:
            env_names.append(generic_env)
    for env_key in env_names:
        val = _get_env(env_key, "").strip()
        if val:
            return val
    return ""


def _resolve_azure_env_credentials(
    effective_provider: str,
    target_origin: Optional[Tuple[str, str, int]],
) -> Tuple[str, bool]:
    """Resolve Azure env API key or Entra Bearer token strictly pinned to ``target_origin``.

    When both ``AZURE_API_BASE`` / ``AZURE_OPENAI_ENDPOINT`` (Resource A) and
    ``AZURE_AI_API_BASE`` (Resource B) point to distinct origins, Resource A's
    ``AZURE_API_KEY`` / ``AZURE_OPENAI_API_KEY`` / ``AZURE_AD_TOKEN`` are NEVER
    reused on Resource B (and vice versa).
    """
    if target_origin is None:
        return "", False

    azure_api_base = _get_env("AZURE_API_BASE", "").strip()
    azure_oai_base = _get_env("AZURE_OPENAI_ENDPOINT", "").strip()
    azure_ai_base = _get_env("AZURE_AI_API_BASE", "").strip()

    api_orig = url_origin(azure_api_base) if azure_api_base else None
    oai_orig = url_origin(azure_oai_base) if azure_oai_base else None
    ai_orig = url_origin(azure_ai_base) if azure_ai_base else None
    std_orig = api_orig or oai_orig

    if effective_provider == "azure_ai":
        if ai_orig is not None:
            if target_origin == ai_orig:
                # Resource B explicitly configured via AZURE_AI_API_BASE.
                key = _get_env("AZURE_AI_API_KEY", "").strip()
                if key:
                    return key, False
                ad_ai = _get_env("AZURE_AI_AD_TOKEN", "").strip()
                if ad_ai:
                    return ad_ai, True
                # Only fall back to AZURE_API_KEY / AZURE_AD_TOKEN when no distinct
                # standard Azure resource origin is configured.
                if std_orig is None or std_orig == ai_orig:
                    fallback_key = _get_env("AZURE_API_KEY", "").strip()
                    if fallback_key:
                        return fallback_key, False
                    fallback_ad = _get_env("AZURE_AD_TOKEN", "").strip()
                    if fallback_ad:
                        return fallback_ad, True
                return "", False
            # Explicit api_base pointed at Resource A while AZURE_AI_API_BASE is Resource B.
            if std_orig is not None and target_origin == std_orig:
                key = (
                    _get_env("AZURE_API_KEY", "").strip()
                    if (api_orig is None or target_origin == api_orig)
                    else ""
                ) or (
                    _get_env("AZURE_OPENAI_API_KEY", "").strip()
                    if (oai_orig is None or target_origin == oai_orig)
                    else ""
                )
                if key:
                    return key, False
                ad_std = _get_env("AZURE_AD_TOKEN", "").strip()
                if ad_std:
                    return ad_std, True
            return "", False

        # AZURE_AI_API_BASE is unset: azure_ai inherits standard Azure resource origin.
        if std_orig is not None and target_origin == std_orig:
            key = (
                _get_env("AZURE_AI_API_KEY", "").strip()
                or (
                    _get_env("AZURE_API_KEY", "").strip()
                    if (api_orig is None or target_origin == api_orig)
                    else ""
                )
                or (
                    _get_env("AZURE_OPENAI_API_KEY", "").strip()
                    if (oai_orig is None or target_origin == oai_orig)
                    else ""
                )
            )
            if key:
                return key, False
            ad_tok = _get_env("AZURE_AI_AD_TOKEN", "").strip() or _get_env("AZURE_AD_TOKEN", "").strip()
            if ad_tok:
                return ad_tok, True
        return "", False

    # effective_provider == "azure"
    if api_orig is not None and target_origin == api_orig:
        key = _get_env("AZURE_API_KEY", "").strip()
        if not key and (oai_orig is None or oai_orig == api_orig):
            key = _get_env("AZURE_OPENAI_API_KEY", "").strip()
        if key:
            return key, False
        ad_tok = _get_env("AZURE_AD_TOKEN", "").strip()
        if ad_tok:
            return ad_tok, True
        return "", False
    if oai_orig is not None and target_origin == oai_orig:
        key = _get_env("AZURE_OPENAI_API_KEY", "").strip()
        if not key and (api_orig is None or api_orig == oai_orig):
            key = _get_env("AZURE_API_KEY", "").strip()
        if key:
            return key, False
        ad_tok = _get_env("AZURE_AD_TOKEN", "").strip()
        if ad_tok and (api_orig is None or api_orig == oai_orig):
            return ad_tok, True
        return "", False
    return "", False


def _resolve_provider_env_key(provider: str) -> str:
    for env_key in PROVIDER_ENV_KEYS.get(provider, ()):
        val = _get_env(env_key, "").strip()
        if val:
            return val
    return ""


def _resolve_wire_model(
    raw_model: str,
    *,
    effective_provider: str,
    custom_llm_provider: str,
    channel_protocol: str,
    protocol: str,
    has_custom_api_base: bool,
) -> str:
    """R4 opaque wire model resolution: strip ONLY one explicit canonical transport prefix."""
    model = str(raw_model or "").strip()
    if not model:
        return ""

    # Decode explicit responses encoding first.
    _enc_prov, enc_wire, enc_surface = _parse_responses_encoding(model)
    if enc_surface == "responses" and enc_wire:
        return enc_wire

    if "/" not in model:
        return model

    prefix, remainder = model.split("/", 1)
    prefix_l = prefix.strip().lower()
    remainder_clean = remainder.strip()
    if not remainder_clean:
        return model

    if prefix_l == effective_provider and prefix_l in BEDROCK_PROVIDERS:
        return remainder_clean

    # Hugging Face Inference Providers legacy LiteLLM format:
    # huggingface/<provider>/<org>/<model> -> <org>/<model>:<provider> on router.huggingface.co/v1.
    if prefix_l == "huggingface":
        if not has_custom_api_base and "/" in remainder_clean:
            first_seg, rest = remainder_clean.split("/", 1)
            if first_seg.strip().lower() in _HF_INFERENCE_PROVIDERS and "/" in rest and ":" not in rest:
                return f"{rest.strip()}:{first_seg.strip().lower()}"
        return remainder_clean

    # OpenRouter special case matching LiteLLM: keep ``openrouter/auto`` intact,
    # strip only the single leading ``openrouter/`` for ``openrouter/anthropic/...``.
    if prefix_l == "openrouter":
        if remainder_clean.lower() == "auto":
            return model
        return remainder_clean

    # If custom_llm_provider matches the leading segment, strip that single transport prefix.
    if custom_llm_provider and prefix_l == custom_llm_provider:
        return remainder_clean

    # On an OpenAI-compatible relay (explicit openai/custom channel or custom_llm_provider=openai),
    # strip ONLY a leading openai/openai_compatible/custom transport prefix so vendor-qualified
    # relay IDs such as ``anthropic/claude-sonnet-4`` or ``Qwen/Qwen3-235B`` stay 100% opaque.
    if custom_llm_provider in {"openai", "openai_compatible", "custom", "custom_openai", "openai_like"} or (
        channel_protocol == "openai" and protocol in {"openai_chat", "openai_responses"}
    ):
        if prefix_l in {"openai", "openai_compatible", "custom", "custom_openai", "openai_like"}:
            return remainder_clean
        return model

    # Strip canonical native wire prefix ONLY when it matches the resolved protocol family.
    if protocol == "anthropic" and prefix_l in NATIVE_ANTHROPIC_WIRE_PROVIDERS:
        return remainder_clean
    if protocol == "gemini" and prefix_l in NATIVE_GEMINI_WIRE_PROVIDERS:
        return remainder_clean
    if protocol in {"openai_chat", "openai_responses"} and prefix_l in NATIVE_OPENAI_WIRE_PROVIDERS:
        return remainder_clean

    # Never strip org prefixes (Qwen/, deepseek-ai/, zhipu/, glm/, ark/, siliconflow/, google/, claude/).
    del has_custom_api_base
    return model


def _infer_auth_header_name(
    protocol: str,
    api_key: str,
    extra_headers: Mapping[str, str],
    endpoint_url: str,
) -> str:
    if has_header_case_insensitive(extra_headers, "authorization"):
        return "Authorization"
    if protocol == "anthropic":
        if has_header_case_insensitive(extra_headers, "x-api-key") or api_key:
            return "x-api-key"
        return ""
    if protocol == "gemini":
        if has_header_case_insensitive(extra_headers, "x-goog-api-key"):
            return "x-goog-api-key"
        # Respect explicit ?key= query auth without injecting duplicate auth header if no key.
        query_keys = {k.lower() for k, _ in parse_qsl(urlsplit(endpoint_url).query, keep_blank_values=True)}
        if api_key and "key" not in query_keys:
            return "x-goog-api-key"
        if "key" in query_keys:
            return "query:key"
        return ""
    return "Authorization" if api_key else ""


def resolve_deployment(
    entry_or_model: Union[Mapping[str, Any], str],
    *,
    deployment_id: str = "",
    alias: Optional[str] = None,
    api_base: Any = None,
    base_url: Any = None,
    api_key: Any = None,
    custom_llm_provider: Optional[str] = None,
    wire_protocol: Optional[str] = None,
    api_surface: Optional[str] = None,
    channel_protocol: Optional[str] = None,
    extra_headers: Optional[Mapping[str, Any]] = None,
    extra_body: Optional[Mapping[str, Any]] = None,
    model_info: Optional[Mapping[str, Any]] = None,
    client: Any = None,
    timeout: Any = None,
    priority: Optional[int] = None,
    params: Optional[Mapping[str, Any]] = None,
) -> Union[DeploymentSpec, Unsupported]:
    """Resolve a Router ``model_list`` entry or direct call kwargs into ``DeploymentSpec | Unsupported``.

    This is the single shared resolver used by analyzer, Agent, Vision, screening,
    and Test Channel.
    """
    raw_params: Dict[str, Any] = {}
    raw_info: Dict[str, Any] = {}
    resolved_alias = str(alias or "").strip()
    raw_model = ""

    if isinstance(entry_or_model, Mapping):
        entry_params = entry_or_model.get("litellm_params")
        if isinstance(entry_params, Mapping):
            raw_params.update(entry_params)
        entry_info = entry_or_model.get("model_info")
        if isinstance(entry_info, Mapping):
            raw_info.update(copy.deepcopy(dict(entry_info)))
        resolved_alias = resolved_alias or str(entry_or_model.get("model_name") or "").strip()
        raw_model = str(raw_params.get("model") or resolved_alias).strip()
    else:
        raw_model = str(entry_or_model or "").strip()
        if not resolved_alias:
            resolved_alias = raw_model

    if isinstance(params, Mapping):
        raw_params.update(params)
    if isinstance(model_info, Mapping):
        raw_info.update(copy.deepcopy(dict(model_info)))

    # Apply explicit keyword overrides on top of raw_params.
    if api_base is not None:
        raw_params["api_base"] = api_base
    if base_url is not None:
        raw_params["base_url"] = base_url
    if api_key is not None:
        raw_params["api_key"] = api_key
    if custom_llm_provider is not None:
        raw_params["custom_llm_provider"] = custom_llm_provider
    if wire_protocol is not None:
        raw_params["wire_protocol"] = wire_protocol
    if api_surface is not None:
        raw_params["api_surface"] = api_surface
    if extra_headers is not None:
        raw_params["extra_headers"] = extra_headers
    if extra_body is not None:
        raw_params["extra_body"] = extra_body
    if client is not None:
        raw_params["client"] = client
    if timeout is not None:
        raw_params["timeout"] = timeout

    if not raw_model:
        raw_model = str(raw_params.get("model") or resolved_alias).strip()
    if not resolved_alias:
        resolved_alias = raw_model

    # Fail closed on unresolved os.environ/VAR endpoint references (Codex #35 P0-3).
    disable_env_expansion = bool(raw_params.get("_dsa_disable_env_expansion"))

    def _resolve_val(value: Any) -> Any:
        return value if disable_env_expansion else resolve_env_reference(value)

    unresolved_marker = str(raw_info.get("_dsa_unresolved_endpoint_env") or "").strip()
    if unresolved_marker:
        return Unsupported(
            reason="unresolved_endpoint_env",
            provider="unknown",
            detail=f"Endpoint environment variable is unset ({unresolved_marker})",
            model=raw_model,
        )
    if not disable_env_expansion:
        for endpoint_key in ("base_url", "api_base"):
            missing_var = find_unresolved_env_var(raw_params.get(endpoint_key))
            if missing_var is not None:
                return Unsupported(
                    reason="unresolved_endpoint_env",
                    provider="unknown",
                    detail=f"{endpoint_key} environment variable '{missing_var}' is not set",
                    model=raw_model,
                )

    # Check conflicting explicit api_base vs base_url (Codex #35 P0-3 + P1-3 urlsplit).
    has_explicit_base_url = "base_url" in raw_params and raw_params.get("base_url") is not None
    resolved_base_url_val = (
        str(_resolve_val(raw_params.get("base_url")) or "").strip()
        if has_explicit_base_url
        else ""
    )
    resolved_api_base_val = str(_resolve_val(raw_params.get("api_base")) or "").strip()
    if (
        has_explicit_base_url
        and resolved_api_base_val
        and normalize_endpoint_url(resolved_base_url_val)
        != normalize_endpoint_url(resolved_api_base_val)
    ):
        return Unsupported(
            reason="conflicting_api_base",
            provider="unknown",
            detail="Deployment has conflicting api_base and base_url values",
            model=raw_model,
        )

    client_api_key, client_base_url, _client_http = extract_client_overrides(raw_params)
    explicit_api_base = (
        resolved_base_url_val
        if has_explicit_base_url
        else (resolved_api_base_val or str(client_base_url or "").strip())
    )

    # Extract provider hints & metadata.
    eff_custom_provider = str(_resolve_val(raw_params.get("custom_llm_provider")) or "").strip().lower()
    eff_channel_protocol = str(
        channel_protocol
        if channel_protocol is not None
        else (
            raw_info.get("dsa_channel_protocol")
            or _resolve_val(raw_params.get("dsa_channel_protocol"))
            or ""
        )
    ).strip().lower()
    raw_wire_protocol = str(_resolve_val(raw_params.get("wire_protocol")) or "").strip()
    raw_surface = str(
        raw_info.get("dsa_api_surface")
        or _resolve_val(raw_params.get("api_surface"))
        or ""
    ).strip()
    eff_surface = _normalize_api_surface(raw_surface)

    model_prefix = raw_model.split("/", 1)[0].strip().lower() if "/" in raw_model else ""
    all_native_wire_providers = (
        NATIVE_OPENAI_WIRE_PROVIDERS
        | NATIVE_ANTHROPIC_WIRE_PROVIDERS
        | NATIVE_GEMINI_WIRE_PROVIDERS
        | NATIVE_VERTEX_WIRE_PROVIDERS
    )

    # ------------------------------------------------------------
    # R1 Step 1: Non-built-in cloud IAM / legacy text providers fail fast
    # with actionable gateway remediation (before wire_protocol!)
    # ------------------------------------------------------------
    for candidate_prov in (eff_custom_provider, eff_channel_protocol, model_prefix):
        if not candidate_prov:
            continue
        if candidate_prov == "azure_text":
            return Unsupported(
                reason="unsupported_text_completions",
                provider="azure_text",
                detail=(
                    "Provider 'azure_text' targets legacy text completions, which is not supported. "
                    "Use 'azure/<deployment>' for Azure OpenAI Chat Completions."
                ),
                model=raw_model,
            )
        if candidate_prov in BEDROCK_PROVIDERS:
            if (
                not explicit_api_base
                and raw_params.get("api_key") is None
                and _bedrock_channel_declares(raw_model)
            ):
                return Unsupported(
                    reason="invalid_deployment_param",
                    provider=candidate_prov,
                    detail="Fix the enabled Bedrock channel before using this alias. "
                    "Its region, API and credentials cannot be inherited from the host.",
                    model=raw_model,
                )
            base = explicit_api_base or _bedrock_region_base(candidate_prov)
            if _bedrock_base_matches(candidate_prov, base):
                continue
            return Unsupported(
                reason="unsupported_provider_requires_gateway",
                provider=candidate_prov,
                detail=(
                    "Set AWS_REGION and AWS_BEARER_TOKEN_BEDROCK or supply a regional Bedrock "
                    "base URL and API key. For IAM enable BEDROCK_USE_AWS_CREDENTIALS or use "
                    "LLM_CHANNELS=custom with LLM_CUSTOM_BASE_URL."
                ),
                model=raw_model,
            )
        if candidate_prov in GATEWAY_REQUIRED_PROVIDERS:
            return Unsupported(
                reason="unsupported_provider_requires_gateway",
                provider=candidate_prov,
                detail=(
                    f"Direct AWS IAM '{candidate_prov}' is not built-in. Configure an OpenAI-compatible "
                    "endpoint or relay via LLM_CHANNELS=custom (LLM_CUSTOM_BASE_URL, "
                    "LLM_CUSTOM_API_KEY, LLM_CUSTOM_MODELS)."
                ),
                model=raw_model,
            )

    # ------------------------------------------------------------
    # R1 Step 1b: Native Vertex AI (Gemini REST, Claude rawPredict, OpenAI-compat)
    # ------------------------------------------------------------
    vertex_provider = ""
    for candidate_prov in (eff_custom_provider, eff_channel_protocol, model_prefix):
        if candidate_prov in NATIVE_VERTEX_WIRE_PROVIDERS:
            vertex_provider = candidate_prov
            break

    vertex_mode = ""
    auth_mode = ""
    resolved_vertex_credentials: Any = None
    if vertex_provider:
        if "/" in raw_model and model_prefix in NATIVE_VERTEX_WIRE_PROVIDERS:
            inner_vertex_model = raw_model.split("/", 1)[1].strip()
        else:
            inner_vertex_model = raw_model
        if not inner_vertex_model:
            return Unsupported(
                reason="unsupported_vertex_model",
                provider=vertex_provider,
                detail="Vertex AI deployment model name is empty",
                model=raw_model,
            )

        if explicit_api_base:
            url_err = _validate_http_endpoint_url(explicit_api_base)
            if url_err:
                return Unsupported(
                    reason="invalid_deployment_param",
                    provider=vertex_provider,
                    detail=url_err,
                    model=raw_model,
                )

        explicit_vertex_project_param = str(_resolve_val(raw_params.get("vertex_project")) or "").strip()
        env_vertex_project = "" if disable_env_expansion else _get_env("VERTEXAI_PROJECT", "").strip()
        ambient_gcp_project = (
            ""
            if disable_env_expansion
            else (_get_env("GOOGLE_CLOUD_PROJECT", "").strip() or _get_env("GCLOUD_PROJECT", "").strip())
        )
        vertex_project = explicit_vertex_project_param or env_vertex_project or ambient_gcp_project
        if vertex_project and (vertex_project in {".", ".."} or not _VERTEX_PROJECT_RE.fullmatch(vertex_project)):
            return Unsupported(
                reason="invalid_deployment_param",
                provider=vertex_provider,
                detail=f"Invalid Vertex AI project identifier: {vertex_project!r}",
                model=raw_model,
            )

        vertex_location = str(
            _resolve_val(raw_params.get("vertex_location"))
            or ("" if disable_env_expansion else _get_env("VERTEXAI_LOCATION", ""))
            or ("" if disable_env_expansion else _get_env("GOOGLE_CLOUD_LOCATION", ""))
            or "us-central1"
        ).strip()
        if not vertex_location or not _VERTEX_LOCATION_RE.fullmatch(vertex_location) or vertex_location.startswith("-") or vertex_location.endswith("-"):
            return Unsupported(
                reason="invalid_deployment_param",
                provider=vertex_provider,
                detail=f"Invalid Vertex AI location: {vertex_location!r}",
                model=raw_model,
            )

        raw_vcred = raw_params.get("vertex_credentials")
        resolved_vertex_credentials = (
            _resolve_val(raw_vcred) if isinstance(raw_vcred, str) else raw_vcred
        )
        vertex_version = "v1beta1" if vertex_provider == "vertex_ai_beta" else "v1"
        vertex_host = (
            "aiplatform.googleapis.com"
            if vertex_location.lower() == "global"
            else f"{vertex_location}-aiplatform.googleapis.com"
        )

        # Resolve headers up front so origin-binding and explicit auth checks see deployment headers.
        resolved_headers: Dict[str, str] = {}
        for hdr_key in ("extra_headers", "headers", "default_headers"):
            raw_hdrs = raw_params.get(hdr_key)
            if isinstance(raw_hdrs, Mapping):
                if disable_env_expansion:
                    literal_hdrs = {
                        str(hk).strip(): str(hv)
                        for hk, hv in raw_hdrs.items()
                        if str(hk).strip() and hv is not None
                    }
                    merge_header_overrides(resolved_headers, {hdr_key: literal_hdrs})
                else:
                    merge_header_overrides(resolved_headers, {hdr_key: resolve_headers_env(raw_hdrs)})

        is_official_vertex_base = (not explicit_api_base) or _is_official_vertex_origin(explicit_api_base)
        explicit_url_query_keys: set[str] = set()
        if explicit_api_base:
            try:
                explicit_url_query_keys = {
                    k.lower()
                    for k, v in parse_qsl(urlsplit(explicit_api_base).query, keep_blank_values=True)
                    if str(v).strip()
                }
            except ValueError as exc:
                return Unsupported(
                    reason="invalid_deployment_param",
                    provider=vertex_provider,
                    detail=f"Malformed Vertex AI api_base URL: {exc}",
                    model=raw_model,
                )
        has_url_query_key = "key" in explicit_url_query_keys
        has_explicit_auth_header = (
            has_header_case_insensitive(resolved_headers, "authorization")
            or has_header_case_insensitive(resolved_headers, "x-goog-api-key")
            or has_header_case_insensitive(resolved_headers, "x-api-key")
        )

        inner_lower = inner_vertex_model.lower()
        is_vertex_claude = inner_lower.startswith("anthropic/") or inner_lower.startswith("claude")
        is_vertex_gemini = inner_lower.startswith("google/") or inner_lower.startswith("gemini")
        explicit_base_lower = explicit_api_base.lower() if explicit_api_base else ""
        is_vertex_openai_compat = (
            "/endpoints/openapi" in explicit_base_lower
            or explicit_base_lower.rstrip("/").endswith("/chat/completions")
        )

        raw_api_key_present = "api_key" in raw_params and raw_params.get("api_key") is not None
        raw_api_key_unresolved = (
            None if disable_env_expansion else find_unresolved_env_var(raw_params.get("api_key"))
        )
        resolved_explicit_key = (
            ""
            if raw_api_key_unresolved is not None
            else str(_resolve_val(raw_params.get("api_key")) or "").strip()
        )
        explicit_empty_key = raw_api_key_present and not resolved_explicit_key

        if is_vertex_claude:
            vertex_mode = "anthropic"
            protocol = "anthropic"
            wire_model = (
                inner_vertex_model.split("/", 1)[1].strip()
                if inner_lower.startswith("anthropic/")
                else inner_vertex_model
            )
            if not explicit_api_base and not vertex_project:
                return Unsupported(
                    reason="missing_vertex_project",
                    provider=vertex_provider,
                    detail=(
                        "Claude on Vertex AI requires vertex_project (or VERTEXAI_PROJECT / "
                        "GOOGLE_CLOUD_PROJECT) and Google Cloud ADC credentials (Vertex Express "
                        "API keys are not supported for Claude)."
                    ),
                    model=raw_model,
                )
            if explicit_api_base:
                resolved_base = explicit_api_base
                try:
                    endpoint_url = resolve_vertex_claude_endpoint_url(
                        explicit_api_base,
                        wire_model=wire_model,
                        stream=False,
                    )
                except ValueError as exc:
                    return Unsupported(
                        reason="invalid_deployment_param",
                        provider=vertex_provider,
                        detail=str(exc),
                        model=raw_model,
                    )
                if not is_official_vertex_base:
                    # P0-1: Never send GCP ADC tokens to non-Google custom origins.
                    if resolved_explicit_key or has_explicit_auth_header:
                        effective_api_key = resolved_explicit_key
                        auth_mode = "bearer" if resolved_explicit_key else "custom_header"
                        allow_keyless = has_explicit_auth_header
                    else:
                        return Unsupported(
                            reason="untrusted_vertex_origin",
                            provider=vertex_provider,
                            detail=(
                                "Vertex AI ADC credentials cannot be sent to a non-Google custom api_base; "
                                "supply explicit relay credentials (api_key or Authorization header) or use "
                                "an official *.aiplatform.googleapis.com endpoint."
                            ),
                            model=raw_model,
                        )
                else:
                    effective_api_key = ""
                    auth_mode = "vertex_adc"
                    allow_keyless = True
            else:
                resolved_base = (
                    f"https://{vertex_host}/{vertex_version}/projects/{vertex_project}"
                    f"/locations/{vertex_location}/publishers/anthropic"
                )
                endpoint_url = f"{resolved_base}/models/{wire_model}:rawPredict"
                effective_api_key = ""
                auth_mode = "vertex_adc"
                allow_keyless = True
        elif is_vertex_openai_compat:
            vertex_mode = "openai"
            protocol = "openai_chat"
            wire_model = inner_vertex_model
            resolved_base = explicit_api_base
            try:
                endpoint_url = resolve_openai_endpoint_url(resolved_base, protocol, provider=vertex_provider)
            except ValueError as exc:
                return Unsupported(
                    reason="endpoint_surface_mismatch",
                    provider=vertex_provider,
                    detail=str(exc),
                    model=raw_model,
                )
            if resolved_explicit_key:
                effective_api_key = resolved_explicit_key
                auth_mode = "bearer"
                allow_keyless = False
            elif has_explicit_auth_header:
                effective_api_key = ""
                auth_mode = "custom_header"
                allow_keyless = True
            elif is_official_vertex_base:
                effective_api_key = ""
                auth_mode = "vertex_adc"
                allow_keyless = True
            else:
                return Unsupported(
                    reason="untrusted_vertex_origin",
                    provider=vertex_provider,
                    detail=(
                        "Vertex AI ADC credentials cannot be sent to a non-Google custom api_base; "
                        "supply an explicit api_key or Authorization header."
                    ),
                    model=raw_model,
                )
        elif is_vertex_gemini:
            vertex_mode = "gemini"
            protocol = "gemini"
            wire_model = (
                inner_vertex_model.split("/", 1)[1].strip()
                if inner_lower.startswith("google/")
                else inner_vertex_model
            )
            env_vertex_express_key = (
                ""
                if (disable_env_expansion or explicit_empty_key or raw_api_key_unresolved is not None or not is_official_vertex_base)
                else _get_env("VERTEXAI_API_KEY", "").strip()
            )
            has_explicit_adc_hint = bool(
                explicit_vertex_project_param
                or env_vertex_project
                or resolved_vertex_credentials
                or (not disable_env_expansion and _get_env("GOOGLE_APPLICATION_CREDENTIALS", "").strip())
            )

            try:
                if not is_official_vertex_base:
                    # P0-1: Custom non-Google relay must use explicit deployment credentials,
                    # NEVER ambient VERTEXAI_API_KEY or GCP ADC.
                    if resolved_explicit_key or has_url_query_key or has_explicit_auth_header:
                        resolved_base = explicit_api_base
                        endpoint_url = resolve_gemini_endpoint_url(resolved_base, wire_model, stream=False)
                        effective_api_key = resolved_explicit_key
                        auth_mode = "vertex_express"
                        allow_keyless = has_url_query_key or has_explicit_auth_header
                    else:
                        return Unsupported(
                            reason="untrusted_vertex_origin",
                            provider=vertex_provider,
                            detail=(
                                "Vertex AI ambient credentials (ADC / VERTEXAI_API_KEY) cannot be sent "
                                "to a non-Google custom api_base; supply an explicit api_key, ?key= query "
                                "credential, or auth header for your custom relay."
                            ),
                            model=raw_model,
                        )
                elif has_url_query_key or (
                    resolved_explicit_key
                    and not explicit_vertex_project_param
                    and not resolved_vertex_credentials
                ):
                    # P1-1: Explicit Express credentials (api_key or official ?key= URL) win over
                    # ambient GOOGLE_CLOUD_PROJECT / GCLOUD_PROJECT hints.
                    resolved_base = explicit_api_base or f"https://aiplatform.googleapis.com/{vertex_version}/publishers/google"
                    endpoint_url = resolve_gemini_endpoint_url(resolved_base, wire_model, stream=False)
                    effective_api_key = resolved_explicit_key
                    auth_mode = "vertex_express"
                    allow_keyless = has_url_query_key
                elif has_explicit_adc_hint and (vertex_project or explicit_api_base):
                    if explicit_api_base:
                        resolved_base = explicit_api_base
                    else:
                        resolved_base = (
                            f"https://{vertex_host}/{vertex_version}/projects/{vertex_project}"
                            f"/locations/{vertex_location}/publishers/google"
                        )
                    endpoint_url = resolve_gemini_endpoint_url(resolved_base, wire_model, stream=False)
                    effective_api_key = ""
                    auth_mode = "vertex_adc"
                    allow_keyless = True
                elif env_vertex_express_key:
                    # P1-1: Explicit VERTEXAI_API_KEY beats ambient GOOGLE_CLOUD_PROJECT.
                    resolved_base = explicit_api_base or f"https://aiplatform.googleapis.com/{vertex_version}/publishers/google"
                    endpoint_url = resolve_gemini_endpoint_url(resolved_base, wire_model, stream=False)
                    effective_api_key = env_vertex_express_key
                    auth_mode = "vertex_express"
                    allow_keyless = False
                elif vertex_project or explicit_api_base:
                    if explicit_api_base:
                        resolved_base = explicit_api_base
                    else:
                        resolved_base = (
                            f"https://{vertex_host}/{vertex_version}/projects/{vertex_project}"
                            f"/locations/{vertex_location}/publishers/google"
                        )
                    endpoint_url = resolve_gemini_endpoint_url(resolved_base, wire_model, stream=False)
                    effective_api_key = ""
                    auth_mode = "vertex_adc"
                    allow_keyless = True
                else:
                    return Unsupported(
                        reason="missing_vertex_project",
                        provider=vertex_provider,
                        detail=(
                            "Vertex AI requires vertex_project (or VERTEXAI_PROJECT / "
                            "GOOGLE_CLOUD_PROJECT) for Google Cloud ADC, or an explicit Vertex "
                            "Express API key (VERTEXAI_API_KEY)."
                        ),
                        model=raw_model,
                    )
            except ValueError as exc:
                return Unsupported(
                    reason="invalid_deployment_param",
                    provider=vertex_provider,
                    detail=str(exc),
                    model=raw_model,
                )
        else:
            display_vertex_model = (
                inner_vertex_model
                if len(inner_vertex_model) <= 80
                else inner_vertex_model[:77].rstrip() + "..."
            )
            return Unsupported(
                reason="unsupported_vertex_model",
                provider=vertex_provider,
                detail=(
                    f"Vertex AI native transport supports Gemini and Claude models (or an "
                    f"explicit /endpoints/openapi api_base); got '{display_vertex_model}'."
                ),
                model=raw_model,
            )

        effective_provider = vertex_provider

        raw_extra_body = raw_params.get("extra_body")
        resolved_extra_body = (
            copy.deepcopy(dict(raw_extra_body)) if isinstance(raw_extra_body, Mapping) else {}
        )
        protocol_supported_defaults = _PROTOCOL_SUPPORTED_REQUEST_DEFAULT_KEYS.get(
            protocol,
            ALLOWED_REQUEST_DEFAULT_KEYS,
        )
        request_defaults: Dict[str, Any] = {}
        for k, v in raw_params.items():
            if v is None:
                continue
            k_lower = str(k).strip().lower()
            if k_lower.startswith("_dsa_") or k_lower in _KNOWN_DEPLOYMENT_OR_CALL_KEYS:
                continue
            if k_lower in protocol_supported_defaults:
                resolved_v = _resolve_val(v) if isinstance(v, str) else copy.deepcopy(v)
                if (
                    protocol == "anthropic"
                    and k_lower == "response_format"
                    and isinstance(resolved_v, Mapping)
                ):
                    rtype = str(resolved_v.get("type") or "").strip().lower()
                    if rtype and rtype not in {"json_schema", "text"}:
                        return Unsupported(
                            reason="unsupported_deployment_param",
                            provider=effective_provider,
                            detail=(
                                f"Alias '{resolved_alias}': Anthropic native transport does not "
                                f"support response_format type={rtype!r}; use type='json_schema' instead."
                            ),
                            model=raw_model,
                        )
                if k_lower in {"store", "parallel_tool_calls"}:
                    try:
                        resolved_v = parse_strict_bool(
                            resolved_v,
                            field_name=str(k),
                            provider=effective_provider,
                        )
                    except NativeBadRequestError as exc:
                        return Unsupported(
                            reason="invalid_deployment_param",
                            provider=effective_provider,
                            detail=str(exc),
                            model=raw_model,
                        )
                request_defaults[k] = resolved_v
            else:
                return Unsupported(
                    reason="unsupported_deployment_param",
                    provider=effective_provider,
                    detail=(
                        f"Alias '{resolved_alias}': parameter '{k}' is not supported for "
                        f"protocol '{protocol}'."
                    ),
                    model=raw_model,
                )

        if priority is not None:
            resolved_priority = int(priority)
        else:
            raw_priority = raw_info.get(
                "priority",
                raw_info.get("order", raw_params.get("priority", raw_params.get("order", 0))),
            )
            try:
                resolved_priority = int(raw_priority) if raw_priority is not None else 0
            except (TypeError, ValueError):
                resolved_priority = 0

        raw_timeout = raw_params.get("timeout")
        resolved_timeout: Optional[float] = None
        if raw_timeout is not None and raw_timeout != "":
            try:
                parsed_timeout = float(raw_timeout)
                if math.isfinite(parsed_timeout) and parsed_timeout > 0:
                    resolved_timeout = parsed_timeout
            except (TypeError, ValueError):
                resolved_timeout = None

        auth_header_name = (
            "Authorization"
            if auth_mode in {"vertex_adc", "bearer"}
            else _infer_auth_header_name(protocol, effective_api_key, resolved_headers, endpoint_url)
        )
        return DeploymentSpec(
            alias=resolved_alias,
            wire_model=wire_model,
            channel_protocol=eff_channel_protocol,
            wire_protocol=raw_wire_protocol,
            custom_llm_provider=eff_custom_provider,
            api_surface=eff_surface,
            api_base=resolved_base,
            api_key=effective_api_key,
            extra_headers=resolved_headers,
            extra_body=resolved_extra_body,
            request_defaults=request_defaults,
            priority=resolved_priority,
            timeout=resolved_timeout,
            model_info=raw_info,
            deployment_id=deployment_id or resolved_alias,
            protocol=protocol,
            provider=effective_provider,
            endpoint_url=endpoint_url,
            auth_header_name=auth_header_name,
            allow_keyless=allow_keyless,
            auth_mode=auth_mode,
            vertex_mode=vertex_mode,
            vertex_credentials=resolved_vertex_credentials,
        )

    # ------------------------------------------------------------
    # R1 Steps 2-8: Deterministic Protocol Precedence
    # ------------------------------------------------------------
    enc_provider, _enc_wire, enc_surface = _parse_responses_encoding(raw_model)
    explicit_base_path = ""
    if explicit_api_base:
        try:
            explicit_base_path = (urlsplit(explicit_api_base).path or "").rstrip("/").lower()
        except ValueError:
            explicit_base_path = ""

    # Enforce provider/prefix/channel identity independently of api_surface/wire_protocol so
    # unknown non-OpenAI providers (e.g. replicate/internal-model + api_surface, or bare model
    # + dsa_channel_protocol="replicate" + wire_protocol="openai_chat" without api_base) NEVER
    # fall through to api.openai.com (P0-1).
    if eff_custom_provider and eff_custom_provider not in (all_native_wire_providers | {"ark"}):
        if not raw_wire_protocol:
            return Unsupported(
                reason="unsupported_custom_provider",
                provider=eff_custom_provider,
                detail=f"Unsupported custom_llm_provider '{eff_custom_provider}'",
                model=raw_model,
            )

    if eff_channel_protocol and eff_channel_protocol not in (all_native_wire_providers | {"ark"}):
        if not explicit_api_base:
            return Unsupported(
                reason="unsupported_channel_protocol",
                provider=eff_channel_protocol,
                detail=(
                    f"Channel protocol '{eff_channel_protocol}' is unrecognized and requires "
                    "an explicit api_base"
                ),
                model=raw_model,
            )

    if (
        "/" in raw_model
        and enc_surface is None
        and not eff_custom_provider
        and not explicit_api_base
        and model_prefix not in all_native_wire_providers
    ):
        return Unsupported(
            reason="unknown_provider_without_api_base",
            provider=model_prefix or "unknown",
            detail=(
                f"Model '{raw_model}' has non-canonical prefix '{model_prefix}' "
                "and no api_base is configured"
            ),
            model=raw_model,
        )

    protocol: Optional[str] = None

    # Step 2: Explicit wire_protocol
    norm_wp = _normalize_wire_protocol(raw_wire_protocol)
    if norm_wp is not None:
        if norm_wp.startswith("__invalid__:"):
            return Unsupported(
                reason="unsupported_wire_protocol",
                provider=eff_custom_provider or model_prefix or "unknown",
                detail=f"Unsupported wire_protocol '{raw_wire_protocol}'",
                model=raw_model,
            )
        protocol = norm_wp

    # Step 3: model_info.dsa_api_surface / api_surface
    if protocol is None and eff_surface:
        if eff_surface == "responses":
            protocol = "openai_responses"
        elif eff_surface == "chat_completions":
            protocol = "openai_chat"

    # Step 4: responses/ encoding or explicit /responses path
    if protocol is None:
        if enc_surface == "responses" or explicit_base_path.endswith("/responses"):
            protocol = "openai_responses"

    # Step 5: custom_llm_provider
    if protocol is None and eff_custom_provider:
        if eff_custom_provider in NATIVE_ANTHROPIC_WIRE_PROVIDERS:
            protocol = "anthropic"
        elif eff_custom_provider in NATIVE_GEMINI_WIRE_PROVIDERS:
            protocol = "gemini"
        elif eff_custom_provider in NATIVE_OPENAI_WIRE_PROVIDERS or eff_custom_provider == "ark":
            protocol = "openai_chat"
        else:
            return Unsupported(
                reason="unsupported_custom_provider",
                provider=eff_custom_provider,
                detail=f"Unsupported custom_llm_provider '{eff_custom_provider}'",
                model=raw_model,
            )

    # Step 6: canonical wire provider prefix (NEVER org prefixes qwen/glm/zhipu/ark/siliconflow/google/claude!)
    if protocol is None and model_prefix:
        if model_prefix in NATIVE_ANTHROPIC_WIRE_PROVIDERS:
            # If channel_protocol explicitly declares openai (e.g. OpenAI relay serving anthropic/...),
            # keep openai_chat instead of misrouting to Anthropic.
            if eff_channel_protocol == "openai" and explicit_api_base:
                protocol = "openai_chat"
            else:
                protocol = "anthropic"
        elif model_prefix in NATIVE_GEMINI_WIRE_PROVIDERS:
            if eff_channel_protocol == "openai" and explicit_api_base:
                protocol = "openai_chat"
            else:
                protocol = "gemini"
        elif model_prefix in NATIVE_OPENAI_WIRE_PROVIDERS:
            protocol = "openai_chat"

    # Also honor explicit channel_protocol if canonical and still unresolved.
    if protocol is None and eff_channel_protocol:
        if eff_channel_protocol in NATIVE_ANTHROPIC_WIRE_PROVIDERS:
            protocol = "anthropic"
        elif eff_channel_protocol in NATIVE_GEMINI_WIRE_PROVIDERS:
            protocol = "gemini"
        elif eff_channel_protocol in NATIVE_OPENAI_WIRE_PROVIDERS:
            protocol = "openai_chat"

    # Step 7: api_base host/path detection (BEFORE bare model name inference so
    # OPENAI_BASE_URL + OPENAI_MODEL=claude-sonnet-4-6 routes to openai_chat!)
    if protocol is None and explicit_api_base:
        protocol = _detect_protocol_from_api_base(explicit_api_base)

    # Step 8: bare model fallback (no '/' prefix and no api_base)
    if protocol is None:
        if "/" in raw_model:
            # Unknown non-canonical prefix (e.g. Qwen/Qwen3-235B or foo/bar) without api_base -> fail closed!
            return Unsupported(
                reason="unknown_provider_without_api_base",
                provider=model_prefix or "unknown",
                detail=(
                    f"Model '{raw_model}' has non-canonical prefix '{model_prefix}' "
                    "and no api_base is configured"
                ),
                model=raw_model,
            )
        lowered_bare = raw_model.lower()
        if lowered_bare.startswith("claude"):
            protocol = "anthropic"
        elif lowered_bare.startswith("gemini"):
            protocol = "gemini"
        else:
            protocol = "openai_chat"

    # Determine canonical effective provider for default base/env key/telemetry lookup.
    if model_prefix in BEDROCK_PROVIDERS:
        effective_provider = model_prefix
    elif eff_custom_provider:
        effective_provider = eff_custom_provider
    elif enc_provider:
        effective_provider = enc_provider
    elif model_prefix in all_native_wire_providers:
        if eff_channel_protocol == "openai" and protocol in {"openai_chat", "openai_responses"} and explicit_api_base:
            effective_provider = "openai"
        else:
            effective_provider = model_prefix
    elif eff_channel_protocol in (all_native_wire_providers | {"ark"}):
        effective_provider = eff_channel_protocol
    elif protocol == "anthropic":
        effective_provider = "anthropic"
    elif protocol == "gemini":
        effective_provider = "gemini"
    elif "/" not in raw_model and raw_model.lower().startswith("deepseek"):
        effective_provider = "deepseek"
    elif explicit_api_base:
        effective_provider = "openai"
    else:
        effective_provider = "openai"

    # ------------------------------------------------------------
    # R2 Fail-Closed Endpoint Resolution
    # ------------------------------------------------------------
    env_base = _resolve_provider_env_base(effective_provider)
    if effective_provider in BEDROCK_PROVIDERS and protocol not in {"openai_chat", "openai_responses"}:
        return Unsupported(
            reason="endpoint_surface_mismatch",
            provider=effective_provider,
            detail="Choose the openai channel and use the Bedrock model prefix to select the AWS API.",
            model=raw_model,
        )
    if explicit_api_base:
        resolved_base = explicit_api_base
        base_source = "explicit"
    elif env_base:
        resolved_base = env_base
        base_source = "env"
    elif effective_provider in VERIFIED_DEFAULT_PROVIDER_BASES:
        resolved_base = VERIFIED_DEFAULT_PROVIDER_BASES[effective_provider]
        base_source = "default"
    elif protocol == "anthropic" and effective_provider == "anthropic":
        resolved_base = DEFAULT_ANTHROPIC_BASE
        base_source = "default"
    elif protocol == "gemini" and effective_provider == "gemini":
        resolved_base = DEFAULT_GEMINI_BASE
        base_source = "default"
    else:
        # Fail closed BEFORE any network I/O! NEVER default non-openai to api.openai.com.
        return Unsupported(
            reason="missing_api_base",
            provider=effective_provider,
            detail=(
                f"Provider '{effective_provider}' requires an explicit api_base "
                "(no verified default base URL)"
            ),
            model=raw_model,
        )

    # P0-1: Guard against mismatched official default host in ALL protocol directions
    # (anthropic->anthropic, gemini->gemini, OpenAI/compat->openai_chat/openai_responses).
    if base_source == "default":
        default_compatible = (
            (effective_provider == "anthropic" and protocol == "anthropic")
            or (effective_provider == "gemini" and protocol == "gemini")
            or (
                effective_provider not in {"anthropic", "gemini"}
                and protocol in {"openai_chat", "openai_responses"}
            )
        )
        if not default_compatible:
            return Unsupported(
                reason="endpoint_surface_mismatch",
                provider=effective_provider,
                detail=(
                    f"Official '{effective_provider}' default endpoint does not serve '{protocol}' "
                    "without an explicit api_base"
                ),
                model=raw_model,
            )

    # ------------------------------------------------------------
    # R4 Opaque Wire Model
    # ------------------------------------------------------------
    is_custom_non_hf_base = bool(explicit_api_base) and not (
        effective_provider == "huggingface"
        and url_origin(resolved_base) == url_origin(VERIFIED_DEFAULT_PROVIDER_BASES["huggingface"])
    )
    wire_model = _resolve_wire_model(
        raw_model,
        effective_provider=effective_provider,
        custom_llm_provider=eff_custom_provider,
        channel_protocol=eff_channel_protocol,
        protocol=protocol,
        has_custom_api_base=is_custom_non_hf_base,
    )

    # ------------------------------------------------------------
    # R5 Query-Safe Endpoint URL Normalization
    # ------------------------------------------------------------
    base_url_err = _validate_http_endpoint_url(resolved_base)
    if base_url_err:
        return Unsupported(
            reason="invalid_deployment_param",
            provider=effective_provider,
            detail=base_url_err,
            model=raw_model,
        )

    explicit_azure_api_version = (
        str(_resolve_val(raw_params.get("api_version")) or "").strip()
        if "api_version" in raw_params and raw_params.get("api_version") is not None
        else ""
    )
    env_azure_api_version = ""
    if not disable_env_expansion and effective_provider in NATIVE_AZURE_WIRE_PROVIDERS:
        if effective_provider == "azure_ai":
            _az_ai_base = _get_env("AZURE_AI_API_BASE", "").strip()
            _az_std_base = _get_env("AZURE_API_BASE", "").strip() or _get_env("AZURE_OPENAI_ENDPOINT", "").strip()
            _az_ai_orig = url_origin(_az_ai_base) if _az_ai_base else None
            _az_std_orig = url_origin(_az_std_base) if _az_std_base else None
            _distinct_az = (
                _az_ai_orig is not None
                and _az_std_orig is not None
                and _az_ai_orig != _az_std_orig
            )
            env_azure_api_version = _get_env("AZURE_AI_API_VERSION", "").strip()
            if not env_azure_api_version and not _distinct_az:
                env_azure_api_version = _get_env("AZURE_API_VERSION", "").strip()
        else:
            env_azure_api_version = _get_env("AZURE_API_VERSION", "").strip()
    try:
        if protocol == "anthropic":
            endpoint_url = resolve_anthropic_endpoint_url(resolved_base)
        elif protocol == "gemini":
            endpoint_url = resolve_gemini_endpoint_url(resolved_base, wire_model, stream=False)
        elif effective_provider in BEDROCK_PROVIDERS:
            route = BedrockRoute(resolved_base, wire_model, responses=protocol == "openai_responses")
            endpoint_url = route.url(False)
            if route.api == "responses":
                # Both configuration styles use the native Responses serializer and decoders.
                protocol = "openai_responses"
                eff_surface = "responses"
                wire_model = route.model
        elif effective_provider in NATIVE_AZURE_WIRE_PROVIDERS:
            endpoint_url = resolve_azure_endpoint_url(
                resolved_base,
                wire_model,
                protocol,
                provider=effective_provider,
                api_version=env_azure_api_version,
                explicit_api_version=explicit_azure_api_version,
            )
        else:
            endpoint_url = resolve_openai_endpoint_url(
                resolved_base,
                protocol,
                provider=effective_provider,
            )
    except (ValueError, NativeConfigError) as exc:
        err_reason = (
            "conflicting_api_version"
            if "Conflicting Azure api-version" in str(exc)
            else "endpoint_surface_mismatch"
        )
        return Unsupported(
            reason=err_reason,
            provider=effective_provider,
            detail=str(exc),
            model=raw_model,
        )

    # ------------------------------------------------------------
    # R3 Origin-Bound Credentials & Headers
    # ------------------------------------------------------------
    raw_api_key_present = "api_key" in raw_params and raw_params.get("api_key") is not None
    raw_api_key_unresolved = (
        None if disable_env_expansion else find_unresolved_env_var(raw_params.get("api_key"))
    )
    resolved_explicit_key = (
        ""
        if raw_api_key_unresolved is not None
        else str(_resolve_val(raw_params.get("api_key")) or "").strip()
    )
    explicit_empty_key = raw_api_key_present and not resolved_explicit_key
    resolved_azure_ad_token = (
        str(_resolve_val(raw_params.get("azure_ad_token")) or "").strip()
        if effective_provider in NATIVE_AZURE_WIRE_PROVIDERS and raw_params.get("azure_ad_token") is not None
        else ""
    )

    allow_keyless = effective_provider in {"ollama", "ollama_chat"} or is_localhost_url(resolved_base)
    target_origin = url_origin(resolved_base)
    client_origin = url_origin(client_base_url) if client_base_url else None

    has_caller_explicit_base = has_explicit_base_url or bool(resolved_api_base_val)
    effective_api_key = ""
    used_azure_ad_token = False
    if resolved_azure_ad_token:
        effective_api_key = resolved_azure_ad_token
        used_azure_ad_token = True
    elif resolved_explicit_key:
        effective_api_key = resolved_explicit_key
    elif client_api_key and (
        (client_origin is not None and target_origin is not None and client_origin == target_origin)
        or (client_origin is None and not has_caller_explicit_base)
    ):
        # P0-2a / P0-3c: client_api_key is strictly bound to client.base_url's origin, and an
        # originless client never binds its key to an unrelated explicit api_base.
        effective_api_key = client_api_key
    elif not disable_env_expansion and not explicit_empty_key and raw_api_key_unresolved is None:
        # P0-2b: Origin-bound env key fallback. When env_base is configured, the provider
        # env key belongs ONLY to env_base's origin (never also to official default origin).
        allowed_origins = set()
        if env_base:
            env_orig = url_origin(env_base)
            if env_orig is not None:
                allowed_origins.add(env_orig)
        else:
            default_base = VERIFIED_DEFAULT_PROVIDER_BASES.get(effective_provider)
            if default_base:
                def_orig = url_origin(default_base)
                if def_orig is not None:
                    allowed_origins.add(def_orig)
        origin_allowed = (
            base_source in {"env", "default"}
            or (target_origin is not None and target_origin in allowed_origins)
        )
        if effective_provider in NATIVE_AZURE_WIRE_PROVIDERS:
            effective_api_key, used_azure_ad_token = _resolve_azure_env_credentials(
                effective_provider,
                target_origin,
            )
        elif origin_allowed:
            effective_api_key = _resolve_provider_env_key(effective_provider)

    # Resolve headers with os.environ/VAR expansion (disabled for untrusted API probes).
    resolved_headers: Dict[str, str] = {}
    for hdr_key in ("extra_headers", "headers", "default_headers"):
        raw_hdrs = raw_params.get(hdr_key)
        if isinstance(raw_hdrs, Mapping):
            if disable_env_expansion:
                literal_hdrs = {
                    str(hk).strip(): str(hv)
                    for hk, hv in raw_hdrs.items()
                    if str(hk).strip() and hv is not None
                }
                merge_header_overrides(resolved_headers, {hdr_key: literal_hdrs})
            else:
                merge_header_overrides(resolved_headers, {hdr_key: resolve_headers_env(raw_hdrs)})

    raw_extra_body = raw_params.get("extra_body")
    resolved_extra_body = (
        copy.deepcopy(dict(raw_extra_body)) if isinstance(raw_extra_body, Mapping) else {}
    )

    # R8: Carry YAML/deployment allowlisted generation defaults into request_defaults.
    # Reject unrecognized or provider-unsupported request params fail-closed.
    protocol_supported_defaults = _PROTOCOL_SUPPORTED_REQUEST_DEFAULT_KEYS.get(
        protocol,
        ALLOWED_REQUEST_DEFAULT_KEYS,
    )
    request_defaults: Dict[str, Any] = {}
    for k, v in raw_params.items():
        if v is None:
            continue
        k_lower = str(k).strip().lower()
        if k_lower.startswith("_dsa_") or k_lower in _KNOWN_DEPLOYMENT_OR_CALL_KEYS:
            continue
        if (
            effective_provider in NATIVE_COHERE_WIRE_PROVIDERS
            and k_lower in _COHERE_UNSUPPORTED_REQUEST_DEFAULT_KEYS
        ):
            return Unsupported(
                reason="unsupported_deployment_param",
                provider=effective_provider,
                detail=(
                    f"Alias '{resolved_alias}': Cohere OpenAI compatibility API does not "
                    f"support parameter '{k}'."
                ),
                model=raw_model,
            )
        if k_lower in protocol_supported_defaults:
            resolved_v = _resolve_val(v) if isinstance(v, str) else copy.deepcopy(v)
            if (
                protocol == "anthropic"
                and k_lower == "response_format"
                and isinstance(resolved_v, Mapping)
            ):
                rtype = str(resolved_v.get("type") or "").strip().lower()
                if rtype and rtype not in {"json_schema", "text"}:
                    return Unsupported(
                        reason="unsupported_deployment_param",
                        provider=effective_provider,
                        detail=(
                            f"Alias '{resolved_alias}': Anthropic native transport does not "
                            f"support response_format type={rtype!r}; use type='json_schema' instead."
                        ),
                        model=raw_model,
                    )
            if k_lower in {"store", "parallel_tool_calls"}:
                try:
                    resolved_v = parse_strict_bool(
                        resolved_v,
                        field_name=str(k),
                        provider=effective_provider,
                    )
                except NativeBadRequestError as exc:
                    # P1-5: Invalid deployment boolean fails closed as typed config error.
                    return Unsupported(
                        reason="invalid_deployment_param",
                        provider=effective_provider,
                        detail=str(exc),
                        model=raw_model,
                    )
            request_defaults[k] = resolved_v
        else:
            return Unsupported(
                reason="unsupported_deployment_param",
                provider=effective_provider,
                detail=(
                    f"Alias '{resolved_alias}': parameter '{k}' is not supported for "
                    f"protocol '{protocol}'."
                ),
                model=raw_model,
            )

    # P2: Default priority is 0 unless model_info.priority / order explicitly specified.
    if priority is not None:
        resolved_priority = int(priority)
    else:
        raw_priority = raw_info.get(
            "priority",
            raw_info.get("order", raw_params.get("priority", raw_params.get("order", 0))),
        )
        try:
            resolved_priority = int(raw_priority) if raw_priority is not None else 0
        except (TypeError, ValueError):
            resolved_priority = 0

    raw_timeout = raw_params.get("timeout")
    resolved_timeout: Optional[float] = None
    if raw_timeout is not None and raw_timeout != "":
        try:
            parsed_timeout = float(raw_timeout)
            if math.isfinite(parsed_timeout) and parsed_timeout > 0:
                resolved_timeout = parsed_timeout
        except (TypeError, ValueError):
            resolved_timeout = None

    if effective_provider in NATIVE_AZURE_WIRE_PROVIDERS:
        if used_azure_ad_token or has_header_case_insensitive(resolved_headers, "authorization"):
            auth_mode = "bearer"
            auth_header_name = "Authorization"
        elif effective_api_key or has_header_case_insensitive(resolved_headers, "api-key"):
            auth_mode = "api_key"
            auth_header_name = "api-key"
        elif (
            raw_api_key_unresolved is None
            and (not disable_env_expansion or raw_params.get("_dsa_allow_azure_default_credential") is True)
            and allows_azure_default_credential(effective_provider, endpoint_url)
        ):
            auth_mode = "azure_default_credential"
            auth_header_name = "Authorization"
        else:
            auth_mode = "api_key"
            auth_header_name = ""
    else:
        auth_header_name = _infer_auth_header_name(
            protocol,
            effective_api_key,
            resolved_headers,
            endpoint_url,
        )
        # Ambient credentials require an explicit operator opt-in. Restrict
        # signing to the configured AWS origin and never use it for UI probes.
        if (
            effective_provider in BEDROCK_PROVIDERS
            and not auth_header_name
            and not effective_api_key
            and not disable_env_expansion
            and not explicit_empty_key
            and raw_api_key_unresolved is None
            and _get_env("BEDROCK_USE_AWS_CREDENTIALS").strip().lower() in {"1", "true", "yes"}
            and env_base and target_origin == url_origin(env_base)
        ):
            auth_mode = "bedrock_sigv4"
            auth_header_name = "Authorization"

    return DeploymentSpec(
        alias=resolved_alias,
        wire_model=wire_model,
        channel_protocol=eff_channel_protocol,
        wire_protocol=raw_wire_protocol,
        custom_llm_provider=eff_custom_provider,
        api_surface=eff_surface,
        api_base=resolved_base,
        api_key=effective_api_key,
        extra_headers=resolved_headers,
        extra_body=resolved_extra_body,
        request_defaults=request_defaults,
        priority=resolved_priority,
        timeout=resolved_timeout,
        model_info=raw_info,
        deployment_id=deployment_id or resolved_alias,
        protocol=protocol,
        provider=effective_provider,
        endpoint_url=endpoint_url,
        auth_header_name=auth_header_name,
        allow_keyless=allow_keyless,
        auth_mode=auth_mode,
    )


def _infer_entry_wire_protocol(
    entry: Optional[Mapping[str, Any]],
    fallback_model: str,
) -> str:
    """Resolve the effective wire protocol for one deployment entry or bare model string."""
    resolved = resolve_deployment(dict(entry) if entry is not None else fallback_model)
    if isinstance(resolved, DeploymentSpec):
        # Agent history must retain signed Claude blocks until the AWS serializer runs.
        if resolved.provider in BEDROCK_PROVIDERS and resolved.protocol == "openai_chat":
            if BedrockRoute(resolved.api_base, resolved.wire_model).uses_anthropic_messages:
                return "anthropic"
        return resolved.protocol
    if entry is not None:
        raw_params = (
            dict(entry.get("litellm_params") or {})
            if isinstance(entry.get("litellm_params"), Mapping)
            else {}
        )
        raw_info = (
            dict(entry.get("model_info") or {})
            if isinstance(entry.get("model_info"), Mapping)
            else {}
        )
        raw_model = str(raw_params.get("model") or fallback_model).strip()
    else:
        raw_params = {}
        raw_info = {}
        raw_model = fallback_model

    disable_env_expansion = bool(raw_params.get("_dsa_disable_env_expansion"))

    def _resolve_val(value: Any) -> Any:
        return value if disable_env_expansion else resolve_env_reference(value)

    eff_custom_provider = str(_resolve_val(raw_params.get("custom_llm_provider")) or "").strip().lower()
    eff_channel_protocol = str(
        raw_info.get("dsa_channel_protocol")
        or _resolve_val(raw_params.get("dsa_channel_protocol"))
        or raw_info.get("channel_protocol")
        or _resolve_val(raw_params.get("channel_protocol"))
        or ""
    ).strip().lower()
    raw_wire_protocol = str(_resolve_val(raw_params.get("wire_protocol")) or "").strip()
    raw_surface = str(
        raw_info.get("dsa_api_surface")
        or _resolve_val(raw_params.get("api_surface"))
        or ""
    ).strip()
    eff_surface = _normalize_api_surface(raw_surface)
    _, client_base_url, _ = extract_client_overrides(raw_params)
    explicit_api_base = str(
        _resolve_val(raw_params.get("base_url"))
        or _resolve_val(raw_params.get("api_base"))
        or client_base_url
        or ""
    ).strip()
    explicit_base_lower = explicit_api_base.lower()
    try:
        explicit_base_path = urlsplit(explicit_api_base).path.rstrip("/").lower() if explicit_api_base else ""
    except ValueError:
        explicit_base_path = ""

    model_prefix = raw_model.split("/", 1)[0].strip().lower() if "/" in raw_model else ""

    for candidate_prov in (eff_custom_provider, eff_channel_protocol, model_prefix):
        if candidate_prov in NATIVE_VERTEX_WIRE_PROVIDERS:
            inner_vertex_model = (
                raw_model.split("/", 1)[1].strip()
                if "/" in raw_model and model_prefix in NATIVE_VERTEX_WIRE_PROVIDERS
                else raw_model
            )
            inner_lower = inner_vertex_model.lower()
            if inner_lower.startswith("anthropic/") or inner_lower.startswith("claude"):
                return "anthropic"
            if "/endpoints/openapi" in explicit_base_lower or explicit_base_lower.rstrip("/").endswith("/chat/completions"):
                return "openai_chat"
            if inner_lower.startswith("google/") or inner_lower.startswith("gemini"):
                return "gemini"
            return "openai_chat"

    norm_wp = _normalize_wire_protocol(raw_wire_protocol)
    if norm_wp is not None and not norm_wp.startswith("__invalid__:"):
        return norm_wp

    if model_prefix in BEDROCK_PROVIDERS and split_api_prefix(raw_model.split("/", 1)[1])[0] == "responses":
        return "openai_responses"
    if eff_surface == "responses":
        return "openai_responses"
    if eff_surface == "chat_completions":
        return "openai_chat"

    _enc_provider, _enc_wire, enc_surface = _parse_responses_encoding(raw_model)
    if enc_surface == "responses" or explicit_base_path.endswith("/responses"):
        return "openai_responses"

    if eff_custom_provider in NATIVE_ANTHROPIC_WIRE_PROVIDERS:
        return "anthropic"
    if eff_custom_provider in NATIVE_GEMINI_WIRE_PROVIDERS:
        return "gemini"
    if eff_custom_provider in NATIVE_OPENAI_WIRE_PROVIDERS or eff_custom_provider == "ark":
        return "openai_chat"

    if model_prefix in NATIVE_ANTHROPIC_WIRE_PROVIDERS:
        return "openai_chat" if (eff_channel_protocol == "openai" and explicit_api_base) else "anthropic"
    if model_prefix in NATIVE_GEMINI_WIRE_PROVIDERS:
        return "openai_chat" if (eff_channel_protocol == "openai" and explicit_api_base) else "gemini"
    if model_prefix in NATIVE_OPENAI_WIRE_PROVIDERS:
        return "openai_chat"

    if eff_channel_protocol in NATIVE_ANTHROPIC_WIRE_PROVIDERS:
        return "anthropic"
    if eff_channel_protocol in NATIVE_GEMINI_WIRE_PROVIDERS:
        return "gemini"
    if eff_channel_protocol in NATIVE_OPENAI_WIRE_PROVIDERS:
        return "openai_chat"

    if explicit_api_base:
        return _detect_protocol_from_api_base(explicit_api_base)

    if "/" not in raw_model:
        lowered_bare = raw_model.lower()
        if lowered_bare.startswith("claude"):
            return "anthropic"
        if lowered_bare.startswith("gemini"):
            return "gemini"
    return "openai_chat"


def _matching_deployments_for_target(
    target_model: str,
    model_list: Optional[Iterable[Mapping[str, Any]]] = None,
) -> list[Mapping[str, Any]]:
    """Collect all deployments matching ``target_model`` (exact alias, else CI alias, else wire model)."""
    if not model_list:
        return []
    lower_target = target_model.lower()
    exact_matches: list[Mapping[str, Any]] = []
    ci_matches: list[Mapping[str, Any]] = []
    wire_matches: list[Mapping[str, Any]] = []
    for entry in model_list:
        if not isinstance(entry, Mapping):
            continue
        alias = str(entry.get("model_name") or "").strip()
        params = entry.get("litellm_params")
        wire = str(params.get("model") or "").strip() if isinstance(params, Mapping) else ""
        if alias == target_model:
            exact_matches.append(entry)
        elif alias.lower() == lower_target:
            ci_matches.append(entry)
        elif wire and (wire == target_model or wire.lower() == lower_target):
            wire_matches.append(entry)
    return exact_matches or ci_matches or wire_matches


def resolve_target_wire_protocols(
    target_model: Optional[str],
    model_list: Optional[Iterable[Mapping[str, Any]]] = None,
) -> set[str]:
    """Resolve the set of candidate native wire protocols for ``target_model``.

    A single YAML router alias may contain multiple deployments of different
    protocols (selected dynamically by priority, cooldown, and round-robin
    inside the native pool). Inspecting every matching deployment ensures
    pre-dispatch message conversion never prematurely strips thinking blocks
    required by an Anthropic sibling deployment.
    """
    normalized = str(target_model or "").strip()
    if not normalized:
        return set()
    matched_entries = _matching_deployments_for_target(normalized, model_list)
    if matched_entries:
        protocols = {
            _infer_entry_wire_protocol(entry, normalized)
            for entry in matched_entries
        }
        return {p for p in protocols if p}
    inferred = _infer_entry_wire_protocol(None, normalized)
    return {inferred} if inferred else set()


def check_deployment_auth_readiness(spec: DeploymentSpec) -> Optional[Tuple[str, str]]:
    """Return ``(reason, detail)`` when a resolved ``DeploymentSpec`` lacks required authentication."""
    if spec.allow_keyless:
        return None
    if str(spec.api_key or "").strip():
        return None
    if spec.auth_mode in {"vertex_adc", "azure_default_credential", "bedrock_sigv4"}:
        return None
    if str(spec.auth_header_name or "").strip():
        return None
    return (
        "missing_credentials",
        f"Provider '{spec.provider}' route '{spec.alias}' is missing required API credentials.",
    )
