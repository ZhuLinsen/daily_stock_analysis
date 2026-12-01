# -*- coding: utf-8 -*-
"""
===================================
图片股票代码提取 (Vision LLM)
===================================

从截图/图片中提取股票代码，使用 Vision LLM。
优先级：Gemini -> Anthropic -> OpenAI（首个可用）。
"""

from __future__ import annotations

import base64
import json
import logging
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from src.config import (
    Config,
    apply_litellm_api_surface,
    channel_allows_empty_api_key,
    get_config,
    normalize_llm_channel_api_surface,
)
from src.agent.provider_trace import resolved_model_provider_identity
from src.llm.generation_params import resolve_anthropic_max_tokens_for_route
from src.llm.hermes import route_has_hermes
from src.llm.native_resolve import normalize_endpoint_url
from src.llm.provider_cache import filter_prompt_cache_telemetry
from src.llm.transport import (
    dispatch_completion,
    find_unresolved_env_var,
    resolve_env_reference,
    resolve_litellm_params_env,
)
from src.llm.usage import (
    extract_usage_payload,
    normalize_litellm_usage,
    should_persist_usage_telemetry,
)
from src.services.market_symbol_utils import is_suffix_market_symbol
from src.storage import persist_llm_usage

logger = logging.getLogger(__name__)

EXTRACT_PROMPT = """请分析这张股票市场截图或图片，提取其中所有可见的股票代码及名称。

重要：若图中同时显示股票名称和代码（如自选股列表、ETF 列表），必须同时提取两者，每个元素必须包含 code 和 name 字段。

输出格式：仅返回有效的 JSON 数组，不要 markdown、不要解释。
每个元素为对象：{"code":"股票代码","name":"股票名称","confidence":"high|medium|low"}
- code: 必填，股票代码（A股6位、港股5位、美股1-5字母、ETF 如 159887/512880）
- name: 若图中有名称则必填（如 贵州茅台、银行ETF、证券ETF），与代码一一对应；仅当图中确实无名称时可省略
- confidence: 必填，识别置信度，high=确定、medium=较确定、low=不确定

示例（图中同时有名称和代码时）：
- 个股：600519 贵州茅台、300750 宁德时代
- 港股：00700 腾讯控股、09988 阿里巴巴
- 美股：AAPL 苹果、TSLA 特斯拉
- ETF：159887 银行ETF、512880 证券ETF、512000 券商ETF、512480 半导体ETF、515030 新能源车ETF

输出示例：[{"code":"600519","name":"贵州茅台","confidence":"high"},{"code":"159887","name":"银行ETF","confidence":"high"}]

禁止只返回代码数组如 ["159887","512880"]，必须使用对象格式。若未找到任何股票代码，返回：[]"""

# Valid confidence values; invalid ones normalized to medium
_VALID_CONFIDENCE = frozenset({"high", "medium", "low"})

# LLM sometimes returns JSON field names or markdown labels as "code"; filter these out
_FAKE_CODES = frozenset({"CODE", "NAME", "HIGH", "LOW", "MEDIUM", "CONFIDENCE", "JSON"})

ALLOWED_MIME = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
MAX_SIZE_BYTES = 5 * 1024 * 1024  # 5MB
VISION_API_TIMEOUT = 60  # seconds; avoid long blocks on network/API issues

# Magic bytes for server-side MIME validation (client Content-Type can be forged)
_IMAGE_SIGNATURES = {
    "image/jpeg": [b"\xff\xd8\xff"],
    "image/png": [b"\x89PNG\r\n\x1a\n"],
    "image/gif": [b"GIF87a", b"GIF89a"],
    "image/webp": [b"RIFF"],  # bytes[8:12] must be WEBP, checked separately
}


def _verify_image_magic_bytes(image_bytes: bytes, mime_type: str) -> None:
    """Verify actual file content matches declared MIME type (rejects forged Content-Type)."""
    if len(image_bytes) < 12:
        raise ValueError("图片文件过小或损坏")
    if mime_type not in _IMAGE_SIGNATURES:
        raise ValueError(f"无法验证类型: {mime_type}")
    if mime_type == "image/webp":
        if image_bytes[:4] != b"RIFF" or image_bytes[8:12] != b"WEBP":
            raise ValueError("文件内容与声明的类型 image/webp 不匹配，可能被篡改")
        return
    for sig in _IMAGE_SIGNATURES[mime_type]:
        if image_bytes.startswith(sig):
            return
    raise ValueError(f"文件内容与声明的类型 {mime_type} 不匹配，可能被篡改")


def _normalize_code(raw: str) -> Optional[str]:
    """Normalize and validate a single stock code. A-shares & HK: 5-6 digits; US: 1-5 letters."""
    s = raw.strip().upper()
    if not s:
        return None
    # A-shares & HK: 5-6 digit codes (600519, 00700, 09988)
    if s.isdigit() and len(s) in (5, 6):
        return s
    # US stocks: 1-5 letters, optionally with . (e.g. BRK.B)
    if re.match(r"^[A-Z]{1,5}(\.[A-Z])?$", s):
        return s
    # ASX: 1-6 alphanumeric base + .AX (e.g. BHP.AX, A2M.AX)
    if is_suffix_market_symbol(s, "au"):
        return s
    # 尝试去除 SH/SZ 后缀
    for suffix in (".SH", ".SZ", ".SS"):
        if s.endswith(suffix):
            base = s[: -len(suffix)].strip()
            if base.isdigit() and len(base) in (5, 6):
                return base
    return None


def _parse_codes_from_text(text: str) -> List[str]:
    """从 LLM 响应文本解析股票代码（legacy format）。"""
    seen: set[str] = set()
    result: List[str] = []

    # 优先尝试 JSON 数组；只移除开头的 markdown 围栏，避免 find("```") 误删结尾导致清空
    cleaned = text.strip()
    for start in ("```json", "```"):
        if cleaned.startswith(start):
            cleaned = cleaned[len(start) :].strip()
            break
    end_idx = cleaned.rfind("```")
    if end_idx >= 0:
        cleaned = cleaned[:end_idx].strip()

    try:
        data = json.loads(cleaned)
        if isinstance(data, list):
            for item in data:
                if isinstance(item, str):
                    c = _normalize_code(item)
                    if c and c not in seen and c not in _FAKE_CODES:
                        seen.add(c)
                        result.append(c)
            return result
    except json.JSONDecodeError:
        pass

    # 兜底：按最大整词提取（保留 .AX/.B 等后缀），仅剥离末尾单个句点；
    # 不修复首尾畸形 token，无效整词整体拒绝，不产生裸片段。
    # ASCII 守卫：非 ASCII 整词（如 ß/ﬃ/全角数字）整体跳过，
    # 避免 upper() 将其折叠为 ASCII 假 ticker 或接受全角数字码，
    # 防止制造子串；仅处理纯 ASCII 候选。
    for m in re.finditer(r"[\w.\-]+", text):
        candidate = m.group(0)
        if not candidate.isascii():
            continue
        if candidate.endswith('.') and not candidate.endswith('..'):
            candidate = candidate[:-1]
        c = _normalize_code(candidate)
        if c and c not in seen and c not in _FAKE_CODES:
            seen.add(c)
            result.append(c)

    return result


def _parse_items_from_text(text: str) -> List[Tuple[str, Optional[str], str]]:
    """
    Parse LLM response into items (code, name, confidence).
    Tries new format first, fallback to legacy codes-only format.
    """
    cleaned = text.strip()
    for start in ("```json", "```"):
        if cleaned.startswith(start):
            cleaned = cleaned[len(start) :].strip()
            break
    end_idx = cleaned.rfind("```")
    if end_idx >= 0:
        cleaned = cleaned[:end_idx].strip()

    # Try new format: list of objects
    parsed_data = None
    try:
        parsed_data = json.loads(cleaned)
    except json.JSONDecodeError:
        try:
            from json_repair import repair_json

            parsed_data = repair_json(cleaned, return_objects=True)
            logger.debug("[ImageExtractor] json.loads failed, repaired malformed JSON response")
        except Exception:
            parsed_data = None

    if isinstance(parsed_data, list):
        seen: set[str] = set()
        result: List[Tuple[str, Optional[str], str]] = []
        for item in parsed_data:
            if not isinstance(item, dict):
                continue
            code_raw = item.get("code") if isinstance(item.get("code"), str) else None
            if not code_raw:
                continue
            code = _normalize_code(code_raw)
            if not code or code in seen or code in _FAKE_CODES:
                continue
            seen.add(code)
            name = item.get("name")
            if isinstance(name, str) and name.strip():
                name = name.strip()
            else:
                name = None
            conf = item.get("confidence")
            if isinstance(conf, str) and conf.lower() in _VALID_CONFIDENCE:
                conf = conf.lower()
            else:
                conf = "medium"
            result.append((code, name, conf))
        if result:
            return result

    # Fallback: legacy format (codes only)
    codes = _parse_codes_from_text(text)
    if not codes:
        logger.info("[ImageExtractor] Unable to parse as structured items, and legacy code extraction is empty")
    return [(c, None, "medium") for c in codes]


def _resolve_vision_model() -> str:
    """Determine the litellm model to use for vision."""
    cfg = get_config()
    # Prefer explicit vision model, then OPENAI_VISION_MODEL alias, then primary litellm model
    model = (
        str(cfg.vision_model or "").strip()
        or str(cfg.openai_vision_model or "").strip()
        or str(cfg.litellm_model or "").strip()
    )
    if not model:
        # Fallback: infer from available keys
        if cfg.gemini_api_keys:
            model_name = cfg.gemini_model or "gemini-4-hydrogen"
            model = model_name if "/" in model_name else f"gemini/{model_name}"
        elif cfg.anthropic_api_keys:
            model = f"anthropic/{cfg.anthropic_model or 'claude-sonnet-5-5'}"
        elif cfg.openai_api_keys:
            model = f"openai/{cfg.openai_model or 'gpt-6.2-sol'}"
        else:
            return ""
    return model


def _matching_vision_deployments(model: str, cfg: Config) -> List[Dict[str, Any]]:
    """Return configured LiteLLM deployments for a public vision route."""
    normalized_model = (model or "").strip()
    if not normalized_model:
        return []
    return [
        entry
        for entry in (getattr(cfg, "llm_model_list", []) or [])
        if isinstance(entry, dict)
        and str(entry.get("model_name") or "").strip() == normalized_model
        and isinstance(entry.get("litellm_params"), dict)
    ]


def _normalize_vision_endpoint_url(url: str) -> str:
    """Normalize scheme/host case and trailing slash via ``urlsplit``, preserving semicolon params & query."""
    return normalize_endpoint_url(url)


def _has_deployment_endpoint_conflict(deployment: Dict[str, Any]) -> bool:
    """Return True when a vision deployment specifies conflicting ``api_base`` and ``base_url``."""
    raw_params = resolve_litellm_params_env(deployment.get("litellm_params") or {})
    has_explicit_base_url = "base_url" in raw_params and raw_params.get("base_url") is not None
    if not has_explicit_base_url:
        return False
    raw_resolved_base_url = str(raw_params.get("base_url")).strip()
    raw_resolved_api_base = str(raw_params.get("api_base") or "").strip()
    if not raw_resolved_api_base:
        return False
    return _normalize_vision_endpoint_url(raw_resolved_base_url) != _normalize_vision_endpoint_url(
        raw_resolved_api_base
    )


def _find_deployment_unresolved_endpoint_env(
    deployment: Dict[str, Any],
) -> Optional[Tuple[str, str]]:
    """Return ``(endpoint_key, missing_env_var)`` when a vision deployment endpoint env var is unset."""
    raw_info = deployment.get("model_info")
    if isinstance(raw_info, dict):
        marker = str(raw_info.get("_dsa_unresolved_endpoint_env") or "").strip()
        if marker:
            if ":" in marker:
                endpoint_key, missing_var = marker.split(":", 1)
                return endpoint_key.strip() or "api_base", missing_var.strip() or "<empty>"
            return "api_base", marker
    raw_params = deployment.get("litellm_params") or {}
    if isinstance(raw_params, dict):
        for endpoint_key in ("base_url", "api_base"):
            missing_var = find_unresolved_env_var(raw_params.get(endpoint_key))
            if missing_var is not None:
                return endpoint_key, missing_var
    return None


def _resolve_deployment_api_key(deployment: Dict[str, Any]) -> str:
    raw_params = deployment.get("litellm_params") or {}
    if not isinstance(raw_params, dict):
        return ""
    return str(resolve_env_reference(raw_params.get("api_key")) or "").strip()


_VISION_IAM_KEYLESS_PROVIDERS: frozenset[str] = frozenset(
    {
        "bedrock",
        "bedrock_mantle",
        "vertex_ai",
        "vertex_ai_beta",
        "sagemaker",
        "sagemaker_chat",
        "sagemaker_nova",
    }
)

_HANDLED_VISION_DEPLOYMENT_KEYS: frozenset[str] = frozenset(
    {
        "model",
        "api_key",
        "api_base",
        "base_url",
        "extra_headers",
        "api_surface",
        "wire_protocol",
        "custom_llm_provider",
        "dsa_channel_protocol",
        "messages",
        "input",
        "contents",
        "system",
        "max_tokens",
        "max_completion_tokens",
        "max_output_tokens",
        "timeout",
        "stream",
    }
)


_EXTRACTOR_OWNED_EXTRA_BODY_KEYS: frozenset[str] = frozenset(
    {
        "model",
        "messages",
        "input",
        "contents",
        "system",
        "stream",
        "max_tokens",
        "max_completion_tokens",
        "max_output_tokens",
        "timeout",
    }
)


def _uses_bare_native_pool(model: str, cfg: Config) -> Optional[str]:
    """Return 'gemini' or 'anthropic' when a bare model should use its native key pool.

    When a bare (unprefixed) ``gemini*`` or ``claude*`` model has no native key
    configured AND an explicit ``OPENAI_BASE_URL`` relay is set, return ``None``
    so it routes through the OpenAI-compatible relay instead of failing.
    """
    lower = (model or "").strip().lower()
    if not lower or "/" in lower:
        return None
    has_openai_relay = bool(str(getattr(cfg, "openai_base_url", "") or "").strip())
    if lower.startswith("gemini"):
        has_native_key = any(k and len(k) >= 8 for k in (cfg.gemini_api_keys or []))
        return "gemini" if (has_native_key or not has_openai_relay) else None
    if lower.startswith("claude"):
        has_native_key = any(k and len(k) >= 8 for k in (cfg.anthropic_api_keys or []))
        return "anthropic" if (has_native_key or not has_openai_relay) else None
    return None


def _get_api_keys_for_model(model: str, cfg: Config) -> List[str]:
    """Return available API keys for the given litellm model."""
    deployment_keys: List[str] = []
    for deployment in _matching_vision_deployments(model, cfg):
        key = _resolve_deployment_api_key(deployment)
        if key and len(key) >= 8 and key not in deployment_keys:
            deployment_keys.append(key)
    if deployment_keys:
        return deployment_keys
    from src.config import get_explicit_llm_channel_model_provider

    explicit_provider = get_explicit_llm_channel_model_provider(model)
    if explicit_provider in _VISION_IAM_KEYLESS_PROVIDERS:
        return []
    bare_native = _uses_bare_native_pool(model, cfg)
    if explicit_provider == "gemini" or bare_native == "gemini":
        return [k for k in cfg.gemini_api_keys if k and len(k) >= 8]
    if explicit_provider == "anthropic" or bare_native == "anthropic":
        return [k for k in cfg.anthropic_api_keys if k and len(k) >= 8]
    if explicit_provider == "deepseek":
        return [k for k in cfg.deepseek_api_keys if k and len(k) >= 8]
    # P0-5: Restrict the OpenAI key pool strictly to OpenAI-compatible Vision routes
    # (openai/*, bare non-native models, or opaque org namespaces such as Qwen/Qwen-VL).
    # Never leak OPENAI_API_KEY to recognized non-OpenAI providers (azure/*, azure_ai/*,
    # cohere/*, vertex_ai/*, etc.).
    if explicit_provider and explicit_provider != "openai":
        return []
    return [k for k in cfg.openai_api_keys if k and len(k) >= 8]


def build_direct_vision_litellm_params(model: str, cfg: Config) -> Dict[str, Any]:
    """Build direct LiteLLM call params for an unmapped vision model (shared with Doctor)."""
    normalized = str(model or "").strip()
    params: Dict[str, Any] = {"model": normalized}
    if not normalized:
        return params
    from src.config import get_explicit_llm_channel_model_provider

    explicit_provider = get_explicit_llm_channel_model_provider(normalized)
    bare_native = _uses_bare_native_pool(normalized, cfg)
    is_openai_compat_route = (explicit_provider == "openai") or (
        not explicit_provider and bare_native is None
    )
    if is_openai_compat_route:
        if cfg.openai_base_url:
            params["api_base"] = cfg.openai_base_url
            if "/" not in normalized and normalized.lower().startswith(("claude", "gemini")):
                params["custom_llm_provider"] = "openai"
        if cfg.openai_base_url and "aihubmix.com" in cfg.openai_base_url:
            params["extra_headers"] = {"APP-Code": "GPIJ3886"}
    keys = _get_api_keys_for_model(normalized, cfg)
    if keys:
        params["api_key"] = keys[0]
    return params


def _deployment_allows_empty_api_key(deployment: Dict[str, Any]) -> bool:
    """Return whether a configured vision deployment is a supported keyless or alternate-auth endpoint."""
    params = resolve_litellm_params_env(deployment.get("litellm_params") or {})
    if str(params.get("api_key") or "").strip():
        return False
    if str(params.get("azure_ad_token") or "").strip():
        return True
    for hdr_key in ("extra_headers", "headers", "default_headers"):
        raw_headers = params.get(hdr_key)
        if isinstance(raw_headers, dict):
            if any(
                str(k).strip().lower() in {"authorization", "api-key", "x-api-key", "x-goog-api-key"}
                and str(v or "").strip()
                for k, v in raw_headers.items()
            ):
                return True
    raw_info = deployment.get("model_info")
    info = raw_info if isinstance(raw_info, dict) else {}
    custom_provider = str(params.get("custom_llm_provider") or "").strip().lower()
    channel_protocol = str(
        info.get("dsa_channel_protocol") or params.get("dsa_channel_protocol") or ""
    ).strip().lower()
    if custom_provider in _VISION_IAM_KEYLESS_PROVIDERS or channel_protocol in _VISION_IAM_KEYLESS_PROVIDERS:
        return True
    wire_model = str(params.get("model") or "").strip()
    protocol = (
        wire_model.split("/", 1)[0].strip().lower()
        if "/" in wire_model
        else (custom_provider or channel_protocol or None)
    )
    if protocol in _VISION_IAM_KEYLESS_PROVIDERS:
        return True
    if "base_url" in params and params.get("base_url") is not None:
        api_base = params.get("base_url")
    else:
        api_base = params.get("api_base")
    return channel_allows_empty_api_key(protocol, api_base, models=[wire_model])


def _call_litellm_vision(image_b64: str, mime_type: str, api_key: Optional[str] = None) -> str:
    """Extract stock codes from an image using the configured LLM transport (OpenAI vision format)."""
    cfg = get_config()
    model = _resolve_vision_model()
    if not model:
        raise ValueError("未配置 Vision API。请设置 LITELLM_MODEL 或相关 API Key。")
    if route_has_hermes(getattr(cfg, "llm_model_list", []) or [], model):
        raise ValueError("Hermes Vision 未验证：VISION_MODEL 不能选择包含 Hermes deployment 的 route。")

    deployments = _matching_vision_deployments(model, cfg)
    keys = _get_api_keys_for_model(model, cfg)
    key = api_key if api_key and api_key in keys else (random.choice(keys) if keys else None)

    deployment_params: Dict[str, Any] = {}
    deployment_info: Dict[str, Any] = {}
    if deployments:
        deployment = next(
            (
                item
                for item in deployments
                if _resolve_deployment_api_key(item) == key
            ),
            None,
        )
        if deployment is None:
            deployment = next(
                (item for item in deployments if _deployment_allows_empty_api_key(item)),
                None,
            )
            if deployment is not None:
                key = None
        if deployment is not None:
            unresolved = _find_deployment_unresolved_endpoint_env(deployment)
            if unresolved is not None:
                endpoint_key, missing_var = unresolved
                raise ValueError(
                    f"Vision deployment {endpoint_key} environment variable '{missing_var}' is not set"
                )
            deployment_params = resolve_litellm_params_env(deployment.get("litellm_params") or {})
            raw_info = deployment.get("model_info")
            if isinstance(raw_info, dict):
                deployment_info = dict(raw_info)
        else:
            # Fail closed instead of falling back to legacy OpenAI routing when
            # deployments matched this alias but none was usable.
            for item in deployments:
                unresolved = _find_deployment_unresolved_endpoint_env(item)
                if unresolved is not None:
                    endpoint_key, missing_var = unresolved
                    raise ValueError(
                        f"Vision deployment {endpoint_key} environment variable '{missing_var}' is not set"
                    )
                if _has_deployment_endpoint_conflict(item):
                    raise ValueError("Vision deployment has conflicting api_base and base_url values")
            raise ValueError(f"No API key found for vision model {model}")
    from src.config import get_explicit_llm_channel_model_provider

    model_prefix = get_explicit_llm_channel_model_provider(model)
    if key is None and not deployment_params and model_prefix not in _VISION_IAM_KEYLESS_PROVIDERS:
        # P0-5: Allow direct-env native providers (e.g. azure/*, azure_ai/*, cohere/*, ollama/*)
        # to authenticate via the shared native resolver instead of failing prematurely.
        direct_env_ready = False
        if model_prefix and model_prefix not in {"openai", "gemini", "anthropic", "deepseek"}:
            from src.llm.native_resolve import check_deployment_auth_readiness, resolve_deployment
            from src.llm.native_types import Unsupported as _VisionUnsupported

            direct_res = resolve_deployment(model, alias=model)
            if isinstance(direct_res, _VisionUnsupported):
                direct_env_ready = True  # Let dispatch_completion raise the exact NativeConfigError.
            elif check_deployment_auth_readiness(direct_res) is None:
                direct_env_ready = True
        if not direct_env_ready:
            raise ValueError(f"No API key found for vision model {model}")
    wire_model = str(deployment_params.get("model") or model).strip()
    raw_api_surface = str(
        deployment_info.get("dsa_api_surface")
        or deployment_params.get("api_surface")
        or ""
    ).strip()
    resolved_api_surface = (
        normalize_llm_channel_api_surface(raw_api_surface)
        if raw_api_surface
        else ""
    )
    if resolved_api_surface == "responses":
        wire_model = apply_litellm_api_surface(wire_model, resolved_api_surface)

    data_url = f"data:{mime_type};base64,{image_b64}"
    call_kwargs: dict = {
        "model": wire_model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": EXTRACT_PROMPT},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
        "max_tokens": 1024,
        "timeout": VISION_API_TIMEOUT,
    }
    effective_api_key = str(deployment_params.get("api_key") or key or "").strip()
    if effective_api_key:
        call_kwargs["api_key"] = effective_api_key
    has_explicit_base_url = (
        "base_url" in deployment_params and deployment_params.get("base_url") is not None
    )
    raw_resolved_base_url = (
        str(deployment_params.get("base_url")).strip() if has_explicit_base_url else ""
    )
    raw_resolved_api_base = str(deployment_params.get("api_base") or "").strip()
    if (
        has_explicit_base_url
        and raw_resolved_api_base
        and _normalize_vision_endpoint_url(raw_resolved_base_url)
        != _normalize_vision_endpoint_url(raw_resolved_api_base)
    ):
        raise ValueError("Vision deployment has conflicting api_base and base_url values")
    deployment_api_base = (
        raw_resolved_base_url if has_explicit_base_url else raw_resolved_api_base
    )
    if deployment_api_base:
        call_kwargs["api_base"] = deployment_api_base
    if resolved_api_surface:
        call_kwargs["api_surface"] = resolved_api_surface
    # P1-12: Preserve deployment routing metadata when building direct Vision kwargs.
    raw_wire_protocol = str(deployment_params.get("wire_protocol") or "").strip()
    if raw_wire_protocol:
        call_kwargs["wire_protocol"] = raw_wire_protocol
    raw_custom_provider = str(deployment_params.get("custom_llm_provider") or "").strip()
    raw_channel_protocol = str(
        deployment_info.get("dsa_channel_protocol")
        or deployment_params.get("dsa_channel_protocol")
        or ""
    ).strip()
    if raw_custom_provider:
        call_kwargs["custom_llm_provider"] = raw_custom_provider
    elif raw_channel_protocol.lower() in _VISION_IAM_KEYLESS_PROVIDERS and "/" not in wire_model:
        call_kwargs["custom_llm_provider"] = raw_channel_protocol.lower()
    if raw_channel_protocol:
        call_kwargs["dsa_channel_protocol"] = raw_channel_protocol
    if deployment_params.get("extra_headers"):
        call_kwargs["extra_headers"] = dict(deployment_params["extra_headers"])

    def _strip_gemini_max_output_tokens(raw_gc: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(raw_gc, dict):
            return None
        cleaned = {
            gc_k: gc_v
            for gc_k, gc_v in raw_gc.items()
            if str(gc_k).strip().lower() not in {"maxoutputtokens", "max_output_tokens"}
        }
        return cleaned or None

    for param_key, param_val in deployment_params.items():
        key_str = str(param_key)
        key_lower = key_str.strip().lower()
        if key_str in _HANDLED_VISION_DEPLOYMENT_KEYS or key_str.startswith("_dsa_"):
            continue
        if key_lower in {"generation_config", "generationconfig"}:
            cleaned_gc = _strip_gemini_max_output_tokens(param_val)
            if cleaned_gc:
                call_kwargs.setdefault(key_str, cleaned_gc)
            continue
        if key_str == "extra_body":
            if isinstance(param_val, dict):
                sanitized_extra: Dict[str, Any] = {}
                for eb_k, eb_v in param_val.items():
                    eb_k_lower = str(eb_k).strip().lower()
                    if eb_k_lower in _EXTRACTOR_OWNED_EXTRA_BODY_KEYS:
                        continue
                    if eb_k_lower in {"generationconfig", "generation_config"} and isinstance(eb_v, dict):
                        cleaned_nested_gc = _strip_gemini_max_output_tokens(eb_v)
                        if cleaned_nested_gc:
                            sanitized_extra[eb_k] = cleaned_nested_gc
                        continue
                    sanitized_extra[eb_k] = eb_v
                if sanitized_extra:
                    call_kwargs["extra_body"] = sanitized_extra
            continue
        if param_val is not None:
            call_kwargs.setdefault(key_str, param_val)
    # Add api_base and custom headers for unmapped OpenAI-compatible vision models
    if not deployment_params:
        direct_params = build_direct_vision_litellm_params(model, cfg)
        if direct_params.get("api_base"):
            call_kwargs["api_base"] = direct_params["api_base"]
        if direct_params.get("extra_headers"):
            call_kwargs["extra_headers"] = dict(direct_params["extra_headers"])
        if direct_params.get("custom_llm_provider") and "custom_llm_provider" not in call_kwargs:
            call_kwargs["custom_llm_provider"] = direct_params["custom_llm_provider"]

    anthropic_max_tokens = resolve_anthropic_max_tokens_for_route(
        model,
        cfg,
        model_list=getattr(cfg, "llm_model_list", []) or [],
        call_kwargs=call_kwargs,
        requested_max_tokens=call_kwargs.get("max_tokens"),
    )
    if anthropic_max_tokens is not None:
        call_kwargs["max_tokens"] = anthropic_max_tokens

    response = dispatch_completion(config=cfg, **call_kwargs)
    _persist_vision_llm_usage(
        response,
        model=model,
        wire_model=wire_model,
        config=cfg,
    )
    if response and response.choices and response.choices[0].message.content:
        return response.choices[0].message.content
    raise ValueError("LiteLLM vision returned empty response")


def _persist_vision_llm_usage(
    response: Any,
    *,
    model: str,
    wire_model: str,
    config: Config,
) -> None:
    """Persist token usage reported by a vision LLM response (fire-and-forget)."""
    usage_payload = extract_usage_payload(response)
    if not usage_payload:
        return
    raw_response_model = (
        response.get("model") if isinstance(response, dict) else getattr(response, "model", None)
    )
    response_model = raw_response_model.strip() if isinstance(raw_response_model, str) else ""
    usage_model, provider_name = resolved_model_provider_identity(
        model or wire_model,
        getattr(config, "llm_model_list", []) or [],
    )
    actual_model = response_model or usage_model or wire_model or model
    usage = normalize_litellm_usage(
        usage_payload,
        model=actual_model,
        provider=provider_name or None,
    )
    usage = filter_prompt_cache_telemetry(usage, config)
    if should_persist_usage_telemetry(usage):
        persist_llm_usage(usage, actual_model, call_type="vision")


def extract_stock_codes_from_image(
    image_bytes: bytes,
    mime_type: str,
) -> Tuple[List[Tuple[str, Optional[str], str]], str]:
    """
    从图片中提取股票代码及名称（使用 Vision LLM）。

    优先级：Gemini -> Anthropic -> OpenAI（首个可用）。
    支持多 Key 轮询与重试（最多 3 次，指数退避）。

    Args:
        image_bytes: 原始图片字节
        mime_type: MIME 类型（如 image/jpeg, image/png）

    Returns:
        (items, raw_text) - items 为 [(code, name?, confidence), ...]，raw_text 为原始 LLM 响应。

    Raises:
        ValueError: 图片无效、未配置 Vision API 或提取失败时。
    """
    mime_type = (mime_type or "image/jpeg").strip().lower().split(";")[0].strip()
    if mime_type not in ALLOWED_MIME:
        raise ValueError(f"不支持的图片类型: {mime_type}。允许: {list(ALLOWED_MIME)}")

    if not image_bytes:
        raise ValueError("图片内容为空")

    if len(image_bytes) > MAX_SIZE_BYTES:
        raise ValueError(f"Image too large (max {MAX_SIZE_BYTES // (1024 * 1024)}MB)")

    _verify_image_magic_bytes(image_bytes, mime_type)

    image_b64 = base64.b64encode(image_bytes).decode("ascii")
    model = _resolve_vision_model()
    keys = _get_api_keys_for_model(model, get_config())

    from src.llm.native_types import NativeConfigError

    last_error: Optional[Exception] = None
    for attempt in range(3):
        try:
            key = random.choice(keys) if keys else None
            raw = _call_litellm_vision(image_b64, mime_type, api_key=key)
            logger.debug("[ImageExtractor] raw LLM response:\n%s", raw)
            items = _parse_items_from_text(raw)
            logger.info(
                f"[ImageExtractor] {model} extracted {len(items)} item(s): "
                f"{[(i[0], i[1]) for i in items[:5]]}{'...' if len(items) > 5 else ''}"
            )
            return items, raw
        except NativeConfigError as e:
            logger.error("[ImageExtractor] Non-retryable LLM config error: %s", e)
            raise ValueError(f"Vision 模型配置错误: {e}") from e
        except Exception as e:
            last_error = e
            if attempt < 2:
                delay = 2 ** attempt
                logger.warning(f"[ImageExtractor] Attempt {attempt + 1}/3 failed, retrying in {delay}s: {e}")
                time.sleep(delay)

    raise ValueError(
        f"Vision API 调用失败，请检查 API Key 与网络: {last_error}"
    ) from last_error
