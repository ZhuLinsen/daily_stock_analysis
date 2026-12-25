# -*- coding: utf-8 -*-
"""System configuration service for `.env` based settings."""

from __future__ import annotations

import io
import logging
import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import urlparse, urlunparse

import requests

from src.config import (
    ANSPIRE_LLM_BASE_URL_DEFAULT,
    ANSPIRE_LLM_MODEL_DEFAULT,
    SUPPORTED_LLM_CHANNEL_API_SURFACES,
    SUPPORTED_LLM_CHANNEL_PROTOCOLS,
    Config,
    _get_litellm_provider,
    _uses_direct_env_provider,
    apply_litellm_api_surface,
    canonicalize_llm_channel_api_surface,
    canonicalize_llm_channel_protocol,
    channel_allows_empty_api_key,
    channel_requires_explicit_base_url,
    find_incompatible_llm_channel_models,
    find_llm_channel_surface_conflicts,
    derive_default_litellm_fallback_models,
    get_explicit_llm_channel_model_provider,
    get_recognized_llm_model_providers,
    get_configured_llm_models,
    is_supported_llm_channel_api_surface_value,
    normalize_agent_litellm_model,
    normalize_legacy_openai_model,
    normalize_news_strategy_profile,
    normalize_llm_channel_api_surface,
    normalize_llm_channel_model,
    parse_env_bool,
    parse_env_int,
    resolve_news_window_days,
    resolve_llm_channel_azure_auth_provider,
    resolve_llm_channel_base_url,
    resolve_llm_channel_models,
    resolve_llm_channel_api_keys,
    resolve_llm_channel_names,
    resolve_llm_channel_protocol,
    route_discovered_llm_model,
    setup_env,
)
from src.core.desktop_runtime import (
    RESERVED_DESKTOP_SECRET_ENV_KEYS,
    RESERVED_RUNTIME_ENV_KEYS,
    VALID_ENV_KEY_RE,
)
from src.llm.hermes import (
    HERMES_DEFAULT_BASE_URL,
    HERMES_DEFAULT_MODEL,
    HERMES_DEFAULT_PROTOCOL,
    build_hermes_redaction_values,
    canonicalize_hermes_model_ref,
    canonicalize_hermes_base_url,
    is_masked_secret_placeholder,
    is_reserved_hermes_name,
    open_hermes_no_proxy_client,
    parse_hermes_channel,
    route_identity_candidates,
)
from src.core.config_manager import ConfigManager
from src.core.config_registry import (
    DESKTOP_SETTINGS_HIDDEN_FROM_UI,
    build_schema_response,
    get_category_definitions,
    get_field_definition,
    get_registered_field_keys,
)
from src.notification_sender.custom_webhook_sender import (
    redact_quoted_credentials,
    redact_unquoted_credentials,
)
from src.llm.errors import call_litellm_with_param_recovery
from src.llm.backend_registry import (
    AUTO_AGENT_BACKEND_ID,
    CODEX_CLI_BACKEND_ID,
    GENERATION_ONLY_BACKEND_IDS,
    LOCAL_CLI_GENERATION_BACKEND_IDS,
    LITELLM_BACKEND_ID,
    normalize_backend_id,
)
from src.llm.bedrock_wire import MANTLE_BASE
from src.llm.generation_params import apply_litellm_generation_params
from src.llm.local_cli_backend import resolve_local_cli_preset
from src.llm.native_resolve import BEDROCK_PROVIDERS, Unsupported, resolve_deployment, scoped_env_mapping
from src.llm.native_types import (
    NativeAPIError,
    NativeTimeoutError,
    has_header_case_insensitive,
    is_benign_header_value,
    is_waf_or_html_block,
)
from src.llm.response_content import strip_leading_think_wrapper
from src.llm.transport import dispatch_completion, reset_transport_cache
from src.notification_contracts import (
    FEISHU_APP_BOT_ENV_GROUP,
    FEISHU_WEBHOOK_ENV_GROUP,
    is_feishu_app_bot_env_configured,
    is_feishu_static_env_configured,
)
from src.notification_noise import validate_notification_timezone
from src.notification_sender.gotify_sender import resolve_gotify_message_endpoint
from src.notification_sender.ntfy_sender import resolve_ntfy_endpoint
from src.services.stock_list_parser import split_stock_list
from src.services.generation_backend_status_service import GenerationBackendStatusService
from src.services.agent_backend_status_service import AgentBackendStatusService

logger = logging.getLogger(__name__)


class ConfigValidationError(Exception):
    """Raised when one or more submitted fields fail validation."""

    def __init__(self, issues: List[Dict[str, Any]]):
        super().__init__("Configuration validation failed")
        self.issues = issues


class ConfigConflictError(Exception):
    """Raised when submitted config_version is stale."""

    def __init__(self, current_version: str):
        super().__init__("Configuration version conflict")
        self.current_version = current_version


class ConfigImportError(Exception):
    """Raised when an imported `.env` payload is invalid."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class _LLMDiagnostic:
    """Internal structured diagnosis for LLM test and discovery failures."""

    error_code: str
    retryable: bool
    message: str
    reason: Optional[str] = None
    details: Dict[str, Any] = field(default_factory=dict)


def _inspect_dir_writable(path_value: Optional[str]) -> Tuple[bool, Optional[Path]]:
    """Inspect whether target dir (or deepest existing ancestor) is writable without creating dirs."""
    if not path_value:
        return False, None
    try:
        target = Path(path_value).expanduser()
        for node in (target, *target.parents):
            if node.is_symlink() and not node.exists():
                return False, node
            if node.exists():
                if not node.is_dir():
                    return False, node
                return os.access(node, os.W_OK | os.X_OK), node
        return False, None
    except OSError:
        return False, None


def check_dir_writable(path_value: Optional[str]) -> bool:
    """Return True if path (or its deepest existing ancestor) is a writable directory."""
    ok, _ = _inspect_dir_writable(path_value)
    return ok


def check_database_path_usable(db_path_value: Optional[str]) -> bool:
    """Return True if DATABASE_PATH is a writable file or creatable under a writable directory."""
    if not db_path_value:
        return False
    try:
        target = Path(db_path_value).expanduser()
        if target.is_symlink() and not target.exists():
            return False
        if target.exists():
            if target.is_dir() or not target.is_file():
                return False
            return os.access(target, os.R_OK | os.W_OK) and check_dir_writable(str(target.parent))
        parent = target.parent if target.parent != Path("") else Path(".")
        return check_dir_writable(str(parent))
    except OSError:
        return False


_SETUP_PRIMARY_MODEL_REASONS_EN = {
    "主模型未出现在当前 LiteLLM YAML model_list 中": "The primary model is not in the current LiteLLM YAML model_list.",
    "主模型未出现在当前启用渠道模型列表中": "The primary model is not in the model list of any enabled channel.",
    "主模型缺少可用渠道或匹配的 API Key": "The primary model has no usable channel or matching API key.",
    "尚未检测到主模型配置": "No primary model configured yet.",
}


class SystemConfigService:
    """Service layer for reading, validating, and updating runtime configuration."""

    _GENERATION_BACKEND_STATUS_EXACT_KEYS = {
        "BEDROCK_USE_AWS_CREDENTIALS",
        "AWS_REGION",
        "AWS_DEFAULT_REGION",
        "AWS_BEARER_TOKEN_BEDROCK",
        "GENERATION_BACKEND",
        "GENERATION_FALLBACK_BACKEND",
        "GENERATION_BACKEND_TIMEOUT_SECONDS",
        "GENERATION_BACKEND_MAX_OUTPUT_BYTES",
        "GENERATION_BACKEND_MAX_CONCURRENCY",
        "LOCAL_CLI_BACKEND_MAX_CONCURRENCY",
        "OPENCODE_CLI_MODEL",
        "LITELLM_CONFIG",
        "LITELLM_MODEL",
        "LITELLM_FALLBACK_MODELS",
        "GEMINI_API_KEY",
        "GEMINI_API_KEYS",
        "GEMINI_MODEL",
        "GEMINI_MODEL_FALLBACK",
        "GEMINI_TEMPERATURE",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_API_KEYS",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_TEMPERATURE",
        "ANTHROPIC_MAX_TOKENS",
        "OPENAI_API_KEY",
        "OPENAI_API_KEYS",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL",
        "OPENAI_VISION_MODEL",
        "OPENAI_TEMPERATURE",
        "OLLAMA_API_BASE",
        "OLLAMA_MODEL",
        "DEEPSEEK_API_KEY",
        "DEEPSEEK_API_KEYS",
        "AIHUBMIX_KEY",
        "MODELFLARE_KEY",
        "ANSPIRE_LLM_ENABLED",
        "ANSPIRE_LLM_BASE_URL",
        "ANSPIRE_LLM_MODEL",
        "ANSPIRE_API_KEYS",
    }
    _GENERATION_BACKEND_STATUS_LLM_CHANNEL_RE = re.compile(
        r"^LLM_[A-Z0-9_]+_(PROTOCOL|API_SURFACE|BASE_URL|API_KEY|API_KEYS|MODELS|EXTRA_HEADERS|ENABLED)$"
    )
    _AGENT_BACKEND_STATUS_EXACT_KEYS = {
        "AGENT_BACKEND",
        "AGENT_GENERATION_BACKEND",
        "AGENT_LITELLM_MODEL",
        "AGENT_MODE",
        "AGENT_ARCH",
        "AGENT_ORCHESTRATOR_TIMEOUT_S",
    }

    _LLM_CAPABILITY_ORDER: Tuple[str, ...] = ("json", "tools", "stream", "vision")
    _LLM_STREAM_CHUNK_LIMIT = 8
    _HTTP_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,128}$")
    _MAX_EXTRA_HEADERS_COUNT = 20
    _MAX_EXTRA_HEADERS_TOTAL_BYTES = 8192
    _LLM_EXTRA_HEADERS_KEY_RE = re.compile(r"^LLM_[A-Z0-9_]+_EXTRA_HEADERS$")
    _EXPLICIT_BASE_URL_REQUIRED_CHANNEL_RE = re.compile(
        r"^(?:custom|local|relay|proxy|vllm|lmstudio|lm_studio|oneapi|newapi)\d*$"
    )
    _EXPLICIT_BASE_URL_REQUIRED_PRESETS: Set[str] = {
        "openrouter",
        "siliconflow",
        "requesty",
        "x6ai",
        "aihubmix",
        "dashscope",
        "zhipu",
        "moonshot",
        "minimax",
        "volcengine",
    }
    _WEB_SETTINGS_LLM_CHANNEL_SUPPORT_KEY_RE = re.compile(
        r"^LLM_([A-Z0-9_]+)_(PROTOCOL|API_SURFACE|BASE_URL|API_KEY|API_KEYS|MODELS|EXTRA_HEADERS|ENABLED)$"
    )
    _LLM_CAPABILITY_PROBE_IMAGE = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
    )

    _DISPLAY_KEY_ALIASES: Dict[str, Tuple[str, ...]] = {
        "AGENT_SKILL_DIR": ("AGENT_SKILL_DIR", "AGENT_STRATEGY_DIR"),
        "AGENT_SKILL_AUTOWEIGHT": ("AGENT_SKILL_AUTOWEIGHT", "AGENT_STRATEGY_AUTOWEIGHT"),
        "AGENT_SKILL_ROUTING": ("AGENT_SKILL_ROUTING", "AGENT_STRATEGY_ROUTING"),
    }
    _DISPLAY_VALUE_ALIASES: Dict[str, Dict[str, str]] = {
        "AGENT_ORCHESTRATOR_MODE": {
            "strategy": "specialist",
            "skill": "specialist",
        }
    }
    _SERVER_MASKED_CONFIG_KEYS: Set[str] = {
        "AWS_BEARER_TOKEN_BEDROCK",
        "LLM_HERMES_API_KEY",
        "LLM_HERMES_API_KEYS",
        "LLM_HERMES_EXTRA_HEADERS",
        "LLM_USAGE_HMAC_SECRET",
        "IBKR_FLEX_TOKEN",
    }
    _NOTIFICATION_TEST_CHANNELS: Tuple[str, ...] = (
        "wechat",
        "dingtalk",
        "feishu",
        "telegram",
        "email",
        "pushover",
        "ntfy",
        "gotify",
        "pushplus",
        "serverchan3",
        "custom",
        "discord",
        "slack",
        "astrbot",
        "wecom_aibot",
    )
    _NOTIFICATION_TEST_KEY_MAP: Dict[str, Tuple[str, str]] = {
        "WECHAT_WEBHOOK_URL": ("wechat_webhook_url", "string"),
        "WECHAT_MSG_TYPE": ("wechat_msg_type", "string"),
        "WECHAT_MAX_BYTES": ("wechat_max_bytes", "int"),
        "FEISHU_WEBHOOK_URL": ("feishu_webhook_url", "string"),
        "FEISHU_WEBHOOK_SECRET": ("feishu_webhook_secret", "string"),
        "FEISHU_WEBHOOK_KEYWORD": ("feishu_webhook_keyword", "string"),
        "FEISHU_MAX_BYTES": ("feishu_max_bytes", "int"),
        "FEISHU_SEND_AS_FILE": ("feishu_send_as_file", "bool"),
        "DINGTALK_WEBHOOK_URL": ("dingtalk_webhook_url", "string"),
        "DINGTALK_SECRET": ("dingtalk_secret", "string"),
        "FEISHU_APP_ID": ("feishu_app_id", "string"),
        "FEISHU_APP_SECRET": ("feishu_app_secret", "string"),
        "FEISHU_CHAT_ID": ("feishu_chat_id", "string"),
        "FEISHU_RECEIVE_ID_TYPE": ("feishu_receive_id_type", "string"),
        "FEISHU_DOMAIN": ("feishu_domain", "string"),
        "TELEGRAM_BOT_TOKEN": ("telegram_bot_token", "string"),
        "TELEGRAM_CHAT_ID": ("telegram_chat_id", "string"),
        "TELEGRAM_MESSAGE_THREAD_ID": ("telegram_message_thread_id", "string"),
        "EMAIL_SENDER": ("email_sender", "string"),
        "EMAIL_SENDER_NAME": ("email_sender_name", "string"),
        "EMAIL_PASSWORD": ("email_password", "string"),
        "EMAIL_RECEIVERS": ("email_receivers", "csv"),
        "PUSHOVER_USER_KEY": ("pushover_user_key", "string"),
        "PUSHOVER_API_TOKEN": ("pushover_api_token", "string"),
        "NTFY_URL": ("ntfy_url", "string"),
        "NTFY_TOKEN": ("ntfy_token", "string"),
        "GOTIFY_URL": ("gotify_url", "string"),
        "GOTIFY_TOKEN": ("gotify_token", "string"),
        "PUSHPLUS_TOKEN": ("pushplus_token", "string"),
        "PUSHPLUS_TOPIC": ("pushplus_topic", "string"),
        "SERVERCHAN3_SENDKEY": ("serverchan3_sendkey", "string"),
        "CUSTOM_WEBHOOK_URLS": ("custom_webhook_urls", "csv"),
        "CUSTOM_WEBHOOK_BEARER_TOKEN": ("custom_webhook_bearer_token", "string"),
        "CUSTOM_WEBHOOK_BODY_TEMPLATE": ("custom_webhook_body_template", "string"),
        "WEBHOOK_VERIFY_SSL": ("webhook_verify_ssl", "bool"),
        "DISCORD_WEBHOOK_URL": ("discord_webhook_url", "string"),
        "DISCORD_BOT_TOKEN": ("discord_bot_token", "string"),
        "DISCORD_MAIN_CHANNEL_ID": ("discord_main_channel_id", "string"),
        "DISCORD_CHANNEL_ID": ("discord_main_channel_id", "string"),
        "DISCORD_MAX_WORDS": ("discord_max_words", "int"),
        "SLACK_WEBHOOK_URL": ("slack_webhook_url", "string"),
        "SLACK_BOT_TOKEN": ("slack_bot_token", "string"),
        "SLACK_CHANNEL_ID": ("slack_channel_id", "string"),
        "ASTRBOT_URL": ("astrbot_url", "string"),
        "ASTRBOT_TOKEN": ("astrbot_token", "string"),
        "WECOM_AIBOT_ENABLED": ("wecom_aibot_enabled", "bool"),
        "WECOM_AIBOT_BOT_ID": ("wecom_aibot_bot_id", "string"),
        "WECOM_AIBOT_SECRET": ("wecom_aibot_secret", "string"),
        "WECOM_AIBOT_REPLY_STREAM": ("wecom_aibot_reply_stream", "bool"),
        "WECOM_AIBOT_PUSH_ENABLED": ("wecom_aibot_push_enabled", "bool"),
        "WECOM_AIBOT_PUSH_CHAT_ID": ("wecom_aibot_push_chat_id", "string"),
    }
    _NOTIFICATION_REQUIRED_KEY_GROUPS: Dict[str, Tuple[Tuple[str, ...], ...]] = {
        "wechat": (("WECHAT_WEBHOOK_URL",),),
        "dingtalk": (("DINGTALK_WEBHOOK_URL",),),
        "feishu": (FEISHU_WEBHOOK_ENV_GROUP, FEISHU_APP_BOT_ENV_GROUP),
        "telegram": (("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"),),
        "email": (("EMAIL_SENDER", "EMAIL_PASSWORD"),),
        "pushover": (("PUSHOVER_USER_KEY", "PUSHOVER_API_TOKEN"),),
        "ntfy": (("NTFY_URL",),),
        "gotify": (("GOTIFY_URL", "GOTIFY_TOKEN"),),
        "pushplus": (("PUSHPLUS_TOKEN",),),
        "serverchan3": (("SERVERCHAN3_SENDKEY",),),
        "custom": (("CUSTOM_WEBHOOK_URLS",),),
        "discord": (("DISCORD_WEBHOOK_URL",), ("DISCORD_BOT_TOKEN", "DISCORD_MAIN_CHANNEL_ID"), ("DISCORD_BOT_TOKEN", "DISCORD_CHANNEL_ID")),
        "slack": (("SLACK_WEBHOOK_URL",), ("SLACK_BOT_TOKEN", "SLACK_CHANNEL_ID")),
        "astrbot": (("ASTRBOT_URL",),),
        "wecom_aibot": (("WECOM_AIBOT_BOT_ID", "WECOM_AIBOT_SECRET", "WECOM_AIBOT_PUSH_CHAT_ID"),),
    }
    _NOTIFICATION_TEST_TARGET_KEYS: Dict[str, Tuple[str, ...]] = {
        "wechat": ("WECHAT_WEBHOOK_URL",),
        "dingtalk": ("DINGTALK_WEBHOOK_URL",),
        "feishu": FEISHU_WEBHOOK_ENV_GROUP + FEISHU_APP_BOT_ENV_GROUP,
        "telegram": ("TELEGRAM_BOT_TOKEN",),
        "email": ("EMAIL_RECEIVERS", "EMAIL_SENDER"),
        "pushover": ("PUSHOVER_USER_KEY",),
        "ntfy": ("NTFY_URL",),
        "gotify": ("GOTIFY_URL",),
        "pushplus": ("PUSHPLUS_TOPIC",),
        "serverchan3": ("SERVERCHAN3_SENDKEY",),
        "custom": ("CUSTOM_WEBHOOK_URLS",),
        "discord": ("DISCORD_WEBHOOK_URL", "DISCORD_MAIN_CHANNEL_ID", "DISCORD_CHANNEL_ID"),
        "slack": ("SLACK_WEBHOOK_URL", "SLACK_CHANNEL_ID"),
        "astrbot": ("ASTRBOT_URL",),
        "wecom_aibot": ("WECOM_AIBOT_PUSH_CHAT_ID", "WECOM_AIBOT_BOT_ID"),
    }

    def __init__(self, manager: Optional[ConfigManager] = None, runtime_scheduler: Optional[Any] = None):
        self._manager = manager or ConfigManager()
        self._runtime_scheduler = runtime_scheduler

    def get_schema(self) -> Dict[str, Any]:
        """Return grouped schema metadata for UI rendering."""
        return build_schema_response()

    @staticmethod
    def _reload_runtime_singletons() -> None:
        """Reset runtime singleton services after config reload."""
        from src.agent.factory import reset_tool_registry
        from src.agent.tools.data_tools import reset_fetcher_manager
        from src.search_service import reset_search_service

        # Drop the module-level ToolRegistry so the next
        # ``build_agent_executor`` / ``build_agent_chat_executor`` call
        # rebuilds ``_TOOL_REGISTRY`` against the fresh Config and picks up
        # new ``AGENT_*_TOOL_TIMEOUT_S`` overrides (Issue #1890).
        reset_tool_registry()
        reset_fetcher_manager()
        reset_search_service()
        reset_transport_cache()

    @classmethod
    def _normalize_display_value(cls, key: str, value: str) -> str:
        alias_map = cls._DISPLAY_VALUE_ALIASES.get(key.upper())
        if not alias_map:
            return value
        return alias_map.get(value.strip().lower(), value)

    @classmethod
    def _build_display_config_map(cls, raw_config_map: Dict[str, str]) -> Dict[str, str]:
        raw_upper = {key.upper(): value for key, value in raw_config_map.items()}
        aliased_keys = {
            alias
            for candidates in cls._DISPLAY_KEY_ALIASES.values()
            for alias in candidates
        }
        display_map: Dict[str, str] = {}

        for key, value in raw_upper.items():
            if key in aliased_keys:
                continue
            display_map[key] = cls._normalize_display_value(key, value)

        for canonical_key, candidates in cls._DISPLAY_KEY_ALIASES.items():
            canonical_env_key = candidates[0]
            if canonical_env_key in raw_upper:
                display_map[canonical_key] = cls._normalize_display_value(
                    canonical_key,
                    raw_upper[canonical_env_key],
                )
                continue

            selected_value: Optional[str] = None
            candidate_seen = False
            for candidate_key in candidates[1:]:
                if candidate_key not in raw_upper:
                    continue
                candidate_seen = True
                candidate_value = raw_upper[candidate_key]
                if candidate_value:
                    selected_value = candidate_value
                    break
            if candidate_seen:
                if selected_value is None:
                    for candidate_key in candidates[1:]:
                        if candidate_key in raw_upper:
                            selected_value = raw_upper[candidate_key]
                            break
                if selected_value is None:
                    selected_value = ""
                display_map[canonical_key] = cls._normalize_display_value(
                    canonical_key,
                    selected_value,
                )

        return display_map

    @staticmethod
    def _resolve_display_value(raw_value: str, field_schema: Dict[str, Any], raw_value_exists: bool) -> str:
        if raw_value_exists:
            return raw_value

        if field_schema.get("ui_control") == "switch" and raw_value:
            return raw_value

        if field_schema.get("ui_control") == "switch":
            default_value = field_schema.get("default_value")
            if isinstance(default_value, str) and default_value:
                return default_value

        return raw_value

    @classmethod
    def _get_schema_config_keys(cls, config_map: Dict[str, str], registered_keys: Set[str]) -> Set[str]:
        """Return keys needed by the Web schema payload.

        Ordinary settings must be registry-backed. LLM channel detail keys are
        kept only as editor support data for channels declared in LLM_CHANNELS.
        """
        keys = set(registered_keys)
        if (config_map.get("LITELLM_API_KEY") or "").strip():
            keys.add("LITELLM_API_KEY")
        channel_names = {
            segment.strip().upper()
            for segment in resolve_llm_channel_names(config_map).split(",")
            if segment.strip()
        }
        if not channel_names:
            return keys

        for key in config_map:
            match = cls._WEB_SETTINGS_LLM_CHANNEL_SUPPORT_KEY_RE.match(key)
            if match and match.group(1) in channel_names:
                keys.add(key)

        return keys

    @classmethod
    def _build_runtime_display_config_map(cls, saved_config_map: Dict[str, str]) -> Dict[str, str]:
        """Return Web settings values injected through the process environment.

        Docker ``env_file`` / ``--env-file`` only populate process environment
        variables; they do not create an active ``.env`` file inside the
        container. Use these values as display fallbacks so Settings can show
        startup-injected config without letting it override later WebUI saves.
        """
        registered_keys = {key.upper() for key in get_registered_field_keys()}
        channel_names = {
            segment.strip().upper()
            for raw_channels in (
                resolve_llm_channel_names(saved_config_map),
                resolve_llm_channel_names(os.environ),
            )
            for segment in raw_channels.split(",")
            if segment.strip()
        }
        runtime_map: Dict[str, str] = {}

        for raw_key, raw_value in os.environ.items():
            key = str(raw_key).upper()
            llm_channel_match = cls._WEB_SETTINGS_LLM_CHANNEL_SUPPORT_KEY_RE.match(key)
            if (
                key in registered_keys
                or (llm_channel_match and llm_channel_match.group(1) in channel_names)
            ):
                runtime_map[key] = "" if raw_value is None else str(raw_value)

        return cls._build_display_config_map(runtime_map)

    @classmethod
    def _merge_runtime_and_saved_config_map(
        cls,
        saved_config_map: Dict[str, str],
        runtime_config_map: Dict[str, str],
    ) -> Dict[str, str]:
        """Merge persisted `.env` values with process environment values to match runtime `Config` precedence.

        At runtime:
        - `STOCK_LIST` follows the shared watchlist/batch refresh contract:
          non-empty persisted `.env` wins, falling back to `os.environ` only
          when `.env` has no non-empty `STOCK_LIST`.
        - Other keys in `Config._WEBUI_RUNTIME_ENV_FILE_PRIORITY_KEYS` prefer
          `.env` unless `Config` captured an explicit bootstrap process-env
          override.
        - All remaining keys follow `os.environ > .env` on cold start
          (`load_dotenv(override=False)`), and after an in-process WebUI save
          (`setup_env(override=True)`), `os.environ` is synchronized with `.env`.
        """
        merged: Dict[str, str] = dict(saved_config_map)
        for key, runtime_value in runtime_config_map.items():
            if key == "STOCK_LIST":
                if not (saved_config_map.get("STOCK_LIST") or "").strip():
                    merged[key] = runtime_value
            elif key in Config._WEBUI_RUNTIME_ENV_FILE_PRIORITY_KEYS:
                if key not in saved_config_map or Config.has_captured_bootstrap_runtime_env_override(key):
                    merged[key] = runtime_value
            else:
                merged[key] = runtime_value
        return merged

    def get_config(self, include_schema: bool = True, mask_token: str = "******") -> Dict[str, Any]:
        """Return display config values with mask metadata for server-masked fields."""
        with self._manager.locked():
            config_version = self._manager.get_config_version()
            saved_config_map = self._build_display_config_map(self._manager.read_config_map())
            bare_env_keys = self._manager.read_bare_keys()
            runtime_config_map = self._build_runtime_display_config_map(saved_config_map)
            updated_at = self._manager.get_updated_at()
        config_map = self._merge_runtime_and_saved_config_map(
            saved_config_map,
            runtime_config_map,
        )
        registered_keys = set(get_registered_field_keys())
        all_keys = (set(config_map.keys()) | registered_keys) - RESERVED_DESKTOP_SECRET_ENV_KEYS
        if include_schema:
            all_keys = self._get_schema_config_keys(config_map, registered_keys) - RESERVED_DESKTOP_SECRET_ENV_KEYS
        if os.getenv("DSA_DESKTOP_MODE") == "true":
            all_keys = all_keys - DESKTOP_SETTINGS_HIDDEN_FROM_UI

        category_orders = {
            item["category"]: item["display_order"]
            for item in get_category_definitions()
        }

        schema_by_key: Dict[str, Dict[str, Any]] = {
            key: get_field_definition(key, config_map.get(key, ""))
            for key in all_keys
        }

        items: List[Dict[str, Any]] = []
        for key in all_keys:
            raw_value = config_map.get(key, "")
            is_saved_in_file = key in saved_config_map
            is_runtime_override = key in runtime_config_map and (
                (is_saved_in_file and raw_value != saved_config_map.get(key))
                or (not is_saved_in_file and key in bare_env_keys)
            )
            raw_value_exists = is_saved_in_file and not is_runtime_override
            field_schema = schema_by_key[key]
            display_value = self._resolve_display_value(
                raw_value,
                field_schema,
                raw_value_exists or is_runtime_override,
            )
            is_sensitive_field = (
                bool(field_schema.get("is_sensitive", False))
                or field_schema.get("ui_control") == "password"
                or self._is_extra_headers_key(key)
            )
            is_masked = False
            if (
                key in self._SERVER_MASKED_CONFIG_KEYS
                or (is_runtime_override and is_sensitive_field)
            ) and display_value:
                display_value = mask_token
                is_masked = True
            item: Dict[str, Any] = {
                "key": key,
                "value": display_value,
                "raw_value_exists": raw_value_exists,
                "is_masked": is_masked,
            }
            if include_schema:
                item["schema"] = field_schema
            items.append(item)

        items.sort(
            key=lambda item: (
                category_orders.get(schema_by_key[item["key"]].get("category", "uncategorized"), 999),
                schema_by_key[item["key"]].get("display_order", 9999),
                item["key"],
            )
        )

        return {
            "config_version": config_version,
            "mask_token": mask_token,
            "items": items,
            # raw_value_exists only describes persistence in .env. The Web UI
            # also needs to know whether a process-injected YAML path is the
            # active LiteLLM source before hiding the generic runtime fields.
            "llm_yaml_active": self._uses_litellm_yaml(config_map),
            "llm_model_providers": sorted(get_recognized_llm_model_providers()),
            "updated_at": updated_at,
        }

    def get_watchlist_snapshot(self) -> Tuple[List[str], str]:
        """Read the effective STOCK_LIST and its version in one snapshot."""
        with self._manager.locked():
            version = self._manager.get_config_version()
            value = self._manager.read_config_map().get("STOCK_LIST", "")
            if not value.strip():
                value = os.getenv("STOCK_LIST", "")
            current_version = self._manager.get_config_version()
            if current_version != version:
                raise ConfigConflictError(current_version=current_version)
        return split_stock_list(value), version

    def validate(self, items: Sequence[Dict[str, str]], mask_token: str = "******") -> Dict[str, Any]:
        """Validate submitted items without writing to `.env`."""
        issues = self._collect_issues(items=items, mask_token=mask_token)
        valid = not any(issue["severity"] == "error" for issue in issues)
        return {
            "valid": valid,
            "issues": issues,
        }

    def test_notification_channel(
        self,
        *,
        channel: str,
        items: Sequence[Dict[str, str]],
        mask_token: str = "******",
        title: str = "DSA 通知测试",
        content: str = "这是一条来自 DSA Web 设置页的通知测试消息。",
        timeout_seconds: float = 20.0,
    ) -> Dict[str, Any]:
        """Send one real notification test without persisting submitted values."""
        normalized_channel = (channel or "").strip().lower()
        if normalized_channel not in self._NOTIFICATION_TEST_CHANNELS:
            raise ValueError(f"Unsupported notification channel: {channel}")

        effective_map = self._build_notification_test_effective_map(
            items=items,
            mask_token=mask_token,
        )
        missing = self._get_missing_notification_test_keys(normalized_channel, effective_map)
        if missing:
            return self._build_notification_test_result(
                success=False,
                message=f"通知渠道配置不完整，缺少: {', '.join(missing)}",
                error_code="config_missing",
                stage="config_validation",
                retryable=False,
                latency_ms=None,
                attempts=[],
            )
        invalid_message = self._get_invalid_notification_test_config_message(
            normalized_channel,
            effective_map,
        )
        if invalid_message:
            return self._build_notification_test_result(
                success=False,
                message=invalid_message,
                error_code="config_invalid",
                stage="config_validation",
                retryable=False,
                latency_ms=None,
                attempts=[],
            )

        config = self._build_notification_test_config(effective_map)
        try:
            return self._dispatch_notification_test(
                channel=normalized_channel,
                config=config,
                effective_map=effective_map,
                title=title.strip(),
                content=content.strip(),
                timeout_seconds=float(timeout_seconds),
            )
        except Exception as exc:
            logger.warning("Notification channel test failed for %s: %s", normalized_channel, exc)
            error_code, retryable = self._classify_notification_exception(exc)
            return self._build_notification_test_result(
                success=False,
                message=f"通知测试异常: {exc}",
                error_code=error_code,
                stage="notification_send",
                retryable=retryable,
                latency_ms=None,
                attempts=[
                    {
                        "channel": normalized_channel,
                        "success": False,
                        "message": str(exc),
                        "target": self._resolve_notification_test_target(normalized_channel, effective_map),
                        "error_code": error_code,
                        "stage": "notification_send",
                        "retryable": retryable,
                        "latency_ms": None,
                    }
                ],
            )

    def get_setup_status(self) -> Dict[str, Any]:
        """Return read-only first-run setup status without mutating runtime state."""
        effective_map = self._build_setup_effective_config_map()
        llm_check = self._build_setup_primary_llm_check(effective_map)
        agent_check = self._build_setup_agent_llm_check(effective_map, llm_check)
        checks = [
            llm_check,
            agent_check,
            self._build_setup_stock_list_check(effective_map),
            self._build_setup_notification_check(effective_map),
            self._build_setup_storage_check(effective_map),
        ]

        required_missing = [
            check["key"]
            for check in checks
            if check["required"] and check["status"] == "needs_action"
        ]
        smoke_blocking_missing = [
            check["key"]
            for check in checks
            if check["key"] in {"llm_primary", "stock_list"}
            and check["status"] == "needs_action"
        ]
        return {
            "is_complete": not required_missing,
            "ready_for_smoke": not smoke_blocking_missing,
            "required_missing_keys": required_missing,
            "next_step_key": required_missing[0] if required_missing else None,
            "checks": checks,
        }

    def get_generation_backend_status(self) -> Dict[str, Any]:
        """Return cheap generation backend status for saved/runtime config only."""
        effective_map = self._build_generation_backend_base_map()
        service = GenerationBackendStatusService(
            effective_map=effective_map,
            validation_issues=self._collect_generation_backend_issues_from_map(effective_map),
        )
        return service.get_status()

    def preview_generation_backend_status(
        self,
        *,
        items: Sequence[Dict[str, str]],
        mask_token: str = "******",
    ) -> Dict[str, Any]:
        """Return cheap generation backend status for unsaved settings draft."""
        issues = self._collect_generation_backend_issues(items=items, mask_token=mask_token)
        errors = [issue for issue in issues if issue["severity"] == "error"]
        if errors:
            raise ConfigValidationError(issues=errors)
        effective_map = self._build_generation_backend_effective_map(
            items=items,
            mask_token=mask_token,
        )
        service = GenerationBackendStatusService(
            effective_map=effective_map,
            validation_issues=issues,
        )
        return service.get_status()

    def test_generation_backend(
        self,
        *,
        backend_id: Optional[str] = None,
        mode: str = "json",
        items: Sequence[Dict[str, str]] = (),
        mask_token: str = "******",
        timeout_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Run an explicit generation backend smoke test without persisting config."""
        issues = self._collect_generation_backend_issues(items=items, mask_token=mask_token)
        errors = [issue for issue in issues if issue["severity"] == "error"]
        if errors:
            raise ConfigValidationError(issues=errors)
        effective_map = self._build_generation_backend_effective_map(
            items=items,
            mask_token=mask_token,
        )
        service = GenerationBackendStatusService(
            effective_map=effective_map,
            validation_issues=issues,
        )
        # Keep the draft local to this request, including analyzer construction.
        with scoped_env_mapping({**os.environ, **effective_map}):
            return service.smoke_test(
                backend_id=backend_id,
                mode=mode,
                timeout_seconds=timeout_seconds,
            )

    def get_agent_backend_status(self) -> Dict[str, Any]:
        """Return cheap Agent Chat backend status for saved/runtime config."""
        return AgentBackendStatusService(
            config=Config.get_instance(),
        ).get_status()

    def preview_agent_backend_status(
        self,
        *,
        items: Sequence[Dict[str, str]],
        mask_token: str = "******",
    ) -> Dict[str, Any]:
        """Return Agent Chat backend status for an unsaved settings draft."""
        filtered = self._filter_agent_backend_items(items)
        return AgentBackendStatusService(
            effective_map=self._build_agent_backend_effective_map(
                items=filtered,
                mask_token=mask_token,
            ),
        ).get_status()

    def export_env(self) -> Dict[str, Any]:
        """Return the raw active `.env` content for backup."""
        with self._manager.locked():
            if self._manager.env_path.exists():
                content = self._manager.env_path.read_text(encoding="utf-8")
            else:
                content = ""

            return {
                "content": content,
                "config_version": self._manager.get_config_version(),
                "updated_at": self._manager.get_updated_at(),
            }

    def export_desktop_env(self) -> Dict[str, Any]:
        """Return the raw active `.env` content for desktop backup compatibility."""
        return self.export_env()

    def import_env(
        self,
        *,
        config_version: str,
        content: str,
        reload_now: bool = True,
    ) -> Dict[str, Any]:
        """Merge imported `.env` assignments into the active config."""
        current_version = self._manager.get_config_version()
        if current_version != config_version:
            raise ConfigConflictError(current_version=current_version)

        updates = self._parse_imported_env_content(content)
        return self.update(
            config_version=config_version,
            items=updates,
            mask_token="__DSA_IMPORT_LITERAL_MASK__",
            reload_now=reload_now,
            allow_env_only_keys=True,
        )

    def import_desktop_env(
        self,
        *,
        config_version: str,
        content: str,
        reload_now: bool = True,
    ) -> Dict[str, Any]:
        """Merge imported `.env` assignments for desktop backup compatibility."""
        return self.import_env(
            config_version=config_version,
            content=content,
            reload_now=reload_now,
        )

    def _resolve_hermes_saved_secret(
        self,
        *,
        channel_name: str,
        protocol: str,
        base_url: str,
        submitted_api_key: str,
        use_saved_secret: bool,
        stage: str,
    ) -> Tuple[Optional[str], Dict[str, Any], Set[str]]:
        """Resolve a saved Hermes key only when the submitted endpoint is unchanged."""

        redaction_values = self._build_redaction_values(submitted_api_key)
        if not use_saved_secret:
            return submitted_api_key, {}, redaction_values

        if not is_reserved_hermes_name(channel_name):
            return None, self._build_llm_channel_result(
                success=False,
                message="Saved secret scope mismatch",
                error="Saved Hermes secret can only be used with the reserved hermes channel",
                stage=stage,
                error_code="saved_secret_scope_mismatch",
                retryable=False,
                details={"reason": "channel_identity_mismatch"},
                resolved_protocol=None,
                models=[] if stage == "model_discovery" else None,
                latency_ms=None,
                redaction_values=redaction_values,
            ), redaction_values

        saved_map = self._manager.read_config_map()
        saved_key = (saved_map.get("LLM_HERMES_API_KEY") or "").strip()
        if not saved_key or is_masked_secret_placeholder(saved_key):
            error_code = (
                "runtime_secret_not_reusable"
                if is_masked_secret_placeholder(saved_key) or (os.environ.get("LLM_HERMES_API_KEY") or "").strip()
                else "missing_saved_secret"
            )
            return None, self._build_llm_channel_result(
                success=False,
                message=(
                    "Runtime Hermes secret is not reusable"
                    if error_code == "runtime_secret_not_reusable"
                    else "Missing saved Hermes secret"
                ),
                error=(
                    "Runtime-injected LLM_HERMES_API_KEY cannot be reused from the settings test flow"
                    if error_code == "runtime_secret_not_reusable"
                    else "No saved LLM_HERMES_API_KEY is available for this endpoint"
                ),
                stage=stage,
                error_code=error_code,
                retryable=False,
                details={"reason": error_code},
                resolved_protocol=None,
                models=[] if stage == "model_discovery" else None,
                latency_ms=None,
                redaction_values=redaction_values,
            ), redaction_values

        redaction_values.update(self._build_redaction_values(saved_key))
        saved_protocol = (saved_map.get("LLM_HERMES_PROTOCOL") or "openai").strip()
        saved_base_url = (saved_map.get("LLM_HERMES_BASE_URL") or "").strip()
        try:
            submitted_protocol = (protocol or "openai").strip().lower() or "openai"
            saved_protocol_canonical = (saved_protocol or "openai").strip().lower() or "openai"
            submitted_base = canonicalize_hermes_base_url(base_url)
            saved_base = canonicalize_hermes_base_url(saved_base_url)
        except ValueError as exc:
            return None, self._build_llm_channel_result(
                success=False,
                message="Saved secret scope mismatch",
                error=str(exc),
                stage=stage,
                error_code="saved_secret_scope_mismatch",
                retryable=False,
                details={"reason": "invalid_hermes_endpoint"},
                resolved_protocol=None,
                models=[] if stage == "model_discovery" else None,
                latency_ms=None,
                redaction_values=redaction_values,
            ), redaction_values

        if submitted_protocol != saved_protocol_canonical or submitted_base != saved_base:
            return None, self._build_llm_channel_result(
                success=False,
                message="Saved secret scope mismatch",
                error="Hermes endpoint changed; re-enter LLM_HERMES_API_KEY before testing",
                stage=stage,
                error_code="saved_secret_scope_mismatch",
                retryable=False,
                details={
                    "reason": "endpoint_mismatch",
                    "submitted_base_url": submitted_base,
                    "saved_base_url": saved_base,
                },
                resolved_protocol=submitted_protocol,
                models=[] if stage == "model_discovery" else None,
                latency_ms=None,
                redaction_values=redaction_values,
            ), redaction_values

        return saved_key, {}, redaction_values

    def _validate_hermes_submitted_secret(
        self,
        *,
        api_key: str,
        use_saved_secret: bool,
        stage: str,
        models: Optional[List[str]] = None,
        capability_checks: Sequence[str] = (),
        redaction_values: Optional[Set[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Reject Hermes secret shapes that must not reach an outbound request."""

        secret = (api_key or "").strip()
        redactions = set(redaction_values or set())
        redactions.update(self._build_redaction_values(secret))
        if is_masked_secret_placeholder(secret):
            return self._build_llm_channel_result(
                success=False,
                message="Runtime Hermes secret is not reusable",
                error=(
                    "Runtime-injected Hermes secret is masked and cannot be reused by "
                    "test/discovery. Re-enter the key or save it to .env."
                ),
                stage=stage,
                error_code="runtime_secret_not_reusable",
                retryable=False,
                details={"reason": "runtime_secret_not_reusable"},
                resolved_protocol=None,
                models=models if stage == "model_discovery" else None,
                latency_ms=None,
                capability_results=(
                    self._build_skipped_capability_results(
                        capability_checks,
                        "base_test_failed",
                        "Skipped because the base channel test did not pass",
                        redaction_values=redactions,
                    )
                    if capability_checks
                    else None
                ),
                redaction_values=redactions,
            )
        if "," in secret:
            return self._build_llm_channel_result(
                success=False,
                message="Hermes API key is invalid",
                error="Hermes Phase 3 only supports a single LLM_HERMES_API_KEY",
                stage=stage,
                error_code="invalid_config",
                retryable=False,
                details={
                    "issue_key": "LLM_HERMES_API_KEY",
                    "issue_code": "multiple_api_keys",
                    "reason": "multiple_api_keys",
                },
                resolved_protocol=None,
                models=models if stage == "model_discovery" else None,
                latency_ms=None,
                capability_results=(
                    self._build_skipped_capability_results(
                        capability_checks,
                        "base_test_failed",
                        "Skipped because the base channel test did not pass",
                        redaction_values=redactions,
                    )
                    if capability_checks
                    else None
                ),
                redaction_values=redactions,
            )
        return None

    @classmethod
    def _contains_env_reference(cls, value: Any, *, split_csv: bool = False) -> bool:
        if not isinstance(value, str):
            return False
        segments = value.split(",") if split_csv else [value]
        return any(seg.strip().lower().startswith("os.environ/") for seg in segments if seg.strip())

    @classmethod
    def _validate_and_normalize_extra_headers(
        cls,
        raw_headers: Optional[Mapping[str, Any]],
        *,
        allow_env_refs: bool = False,
    ) -> Tuple[Dict[str, str], Optional[str]]:
        if raw_headers is None:
            return {}, None
        if not isinstance(raw_headers, Mapping):
            return {}, "EXTRA_HEADERS must be a JSON object mapping header names to string values"
        if len(raw_headers) > cls._MAX_EXTRA_HEADERS_COUNT:
            return {}, f"EXTRA_HEADERS may contain at most {cls._MAX_EXTRA_HEADERS_COUNT} headers"
        normalized: Dict[str, str] = {}
        total_bytes = 0
        for raw_name, raw_val in raw_headers.items():
            if not isinstance(raw_name, str) or not isinstance(raw_val, str):
                return {}, "EXTRA_HEADERS keys and values must be strings"
            if any(ch in raw_name for ch in ("\r", "\n", "\x00")):
                return {}, "EXTRA_HEADERS contains invalid control characters in header name"
            clean_name = raw_name.strip()
            if not cls._HTTP_HEADER_NAME_RE.fullmatch(clean_name):
                return {}, "EXTRA_HEADERS contains an invalid HTTP header name"
            if any(ch in raw_val for ch in ("\r", "\n", "\x00")):
                return {}, f"EXTRA_HEADERS header '{clean_name}' contains invalid control characters"
            if not allow_env_refs and cls._contains_env_reference(raw_val):
                return {}, (
                    f"EXTRA_HEADERS header '{clean_name}' cannot use os.environ/ references in API requests"
                )
            total_bytes += len(clean_name.encode("utf-8")) + len(raw_val.encode("utf-8"))
            if total_bytes > cls._MAX_EXTRA_HEADERS_TOTAL_BYTES:
                return {}, (
                    f"EXTRA_HEADERS total size exceeds {cls._MAX_EXTRA_HEADERS_TOTAL_BYTES} bytes"
                )
            normalized[clean_name] = raw_val
        return normalized, None

    @classmethod
    def _validate_extra_headers_json_string(cls, raw_value: str) -> Optional[str]:
        trimmed = (raw_value or "").strip()
        if not trimmed:
            return None
        try:
            parsed = json.loads(trimmed)
        except json.JSONDecodeError:
            return "EXTRA_HEADERS must be a valid JSON object of string key-value pairs"
        if not isinstance(parsed, dict):
            return "EXTRA_HEADERS must be a JSON object mapping header names to string values"
        _, err = cls._validate_and_normalize_extra_headers(parsed, allow_env_refs=True)
        return err

    @classmethod
    def _is_extra_headers_key(cls, key: str) -> bool:
        return bool(cls._LLM_EXTRA_HEADERS_KEY_RE.fullmatch(str(key or "").strip().upper()))

    @classmethod
    def _channel_requires_explicit_base_url(
        cls,
        channel_name: str,
        resolved_protocol: str,
        models: Sequence[str] = (),
    ) -> bool:
        return channel_requires_explicit_base_url(
            channel_name,
            resolved_protocol,
            models=models,
        )

    @staticmethod
    def _canonicalize_destination_url(url: str) -> str:
        """Canonicalize HTTP(S) destination URL: lowercase scheme/host, normalize default port, preserve path/query case."""
        raw = (url or "").strip()
        if not raw:
            return ""
        parsed = urlparse(raw)
        scheme = (parsed.scheme or "").lower()
        hostname = (parsed.hostname or "").lower()
        if scheme not in {"http", "https"} or not hostname:
            return raw.rstrip("/")
        port = parsed.port
        if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
            port = None
        netloc = f"[{hostname}]" if ":" in hostname else hostname
        if port is not None:
            netloc = f"{netloc}:{port}"
        path = (parsed.path or "").rstrip("/")
        query = f"?{parsed.query}" if parsed.query else ""
        return f"{scheme}://{netloc}{path}{query}"

    @classmethod
    def _resolve_effective_probe_destination(
        cls,
        *,
        channel_name: str,
        protocol: str,
        base_url: str,
        models: Sequence[str] = (),
    ) -> str:
        """Return canonical destination identity for saved EXTRA_HEADERS binding."""
        resolved_url = resolve_llm_channel_base_url(channel_name, base_url)
        if resolved_url:
            return cls._canonicalize_destination_url(resolved_url)
        from src.llm.native_resolve import VERIFIED_DEFAULT_PROVIDER_BASES

        model_list = [str(m).strip() for m in models if str(m).strip()]
        resolved_protocol = resolve_llm_channel_protocol(
            protocol,
            base_url="",
            models=model_list or None,
            channel_name=channel_name,
        )
        effective_provider = resolved_protocol
        if model_list:
            normalized_first = normalize_llm_channel_model(model_list[0], resolved_protocol, "")
            explicit_provider = get_explicit_llm_channel_model_provider(normalized_first)
            if explicit_provider:
                effective_provider = explicit_provider
        if not effective_provider:
            return ""
        default_base = VERIFIED_DEFAULT_PROVIDER_BASES.get(effective_provider)
        if default_base:
            return cls._canonicalize_destination_url(default_base)
        return f"provider://{effective_provider.lower()}"

    def _resolve_saved_channel_extra_headers(
        self,
        *,
        channel_name: str,
        submitted_protocol: str,
        submitted_base_url: str,
        submitted_models: Sequence[str] = (),
    ) -> Dict[str, str]:
        """Load saved non-Hermes LLM_<NAME>_EXTRA_HEADERS only when effective destination matches."""
        if is_reserved_hermes_name(channel_name):
            return {}
        upper_name = channel_name.strip().upper()
        if not upper_name:
            return {}
        saved_map = self._manager.read_config_map()
        if not isinstance(saved_map, Mapping):
            return {}
        raw_saved_headers = str(saved_map.get(f"LLM_{upper_name}_EXTRA_HEADERS") or "").strip()
        if not raw_saved_headers or is_masked_secret_placeholder(raw_saved_headers):
            return {}
        saved_protocol = (saved_map.get(f"LLM_{upper_name}_PROTOCOL") or "").strip()
        saved_base_url = saved_map.get(f"LLM_{upper_name}_BASE_URL", "")
        saved_models = [
            m.strip()
            for m in (saved_map.get(f"LLM_{upper_name}_MODELS") or "").split(",")
            if m.strip()
        ]
        saved_dest = self._resolve_effective_probe_destination(
            channel_name=channel_name,
            protocol=saved_protocol,
            base_url=saved_base_url,
            models=saved_models,
        )
        submitted_dest = self._resolve_effective_probe_destination(
            channel_name=channel_name,
            protocol=submitted_protocol,
            base_url=submitted_base_url,
            models=submitted_models,
        )
        if not saved_dest or saved_dest != submitted_dest:
            return {}
        try:
            parsed = json.loads(raw_saved_headers)
        except json.JSONDecodeError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        normalized, err = self._validate_and_normalize_extra_headers(parsed, allow_env_refs=False)
        if err:
            return {}
        return normalized

    def discover_llm_channel_models(
        self,
        *,
        name: str,
        protocol: str,
        base_url: str,
        api_key: str,
        models: Sequence[str] = (),
        timeout_seconds: float = 20.0,
        use_saved_secret: bool = False,
        extra_headers: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Discover available models from an OpenAI-compatible `/models` endpoint."""
        channel_name = name.strip() or "channel"
        base_url = resolve_llm_channel_base_url(channel_name, base_url)
        raw_extra_redactions = (
            self._build_extra_header_redaction_values(extra_headers)
            if isinstance(extra_headers, Mapping)
            else set()
        )
        normalized_extra_headers, extra_headers_error = self._validate_and_normalize_extra_headers(
            extra_headers,
            allow_env_refs=False,
        )
        existing_models_for_dest = [str(m).strip() for m in models if str(m).strip()]
        if extra_headers is None and not extra_headers_error and not is_reserved_hermes_name(channel_name):
            normalized_extra_headers = self._resolve_saved_channel_extra_headers(
                channel_name=channel_name,
                submitted_protocol=protocol,
                submitted_base_url=base_url,
                submitted_models=existing_models_for_dest,
            )
        resolved_secret, secret_error, redaction_values = self._resolve_hermes_saved_secret(
            channel_name=channel_name,
            protocol=protocol,
            base_url=base_url,
            submitted_api_key=api_key,
            use_saved_secret=use_saved_secret,
            stage="model_discovery",
        )
        redaction_values.update(raw_extra_redactions)
        redaction_values.update(self._build_extra_header_redaction_values(normalized_extra_headers))
        if extra_headers_error:
            return self._build_llm_channel_result(
                success=False,
                message="LLM channel configuration is invalid",
                error=extra_headers_error,
                stage="model_discovery",
                error_code="invalid_config",
                retryable=False,
                details={
                    "issue_key": "discover_channel_EXTRA_HEADERS",
                    "issue_code": "invalid_extra_headers",
                    "reason": "invalid_extra_headers",
                },
                resolved_protocol=None,
                models=[],
                latency_ms=None,
                redaction_values=redaction_values,
            )
        if resolved_secret is None:
            return secret_error
        api_key = resolved_secret
        redaction_values.update(self._build_redaction_values(api_key))
        if self._contains_env_reference(api_key, split_csv=True) or self._contains_env_reference(base_url):
            return self._build_llm_channel_result(
                success=False,
                message="LLM channel configuration is invalid",
                error="os.environ/ references are not allowed in API-submitted channel credentials or Base URL",
                stage="model_discovery",
                error_code="invalid_config",
                retryable=False,
                details={
                    "issue_key": "discover_channel_API_KEY",
                    "issue_code": "env_reference_not_allowed",
                    "reason": "env_reference_not_allowed",
                },
                resolved_protocol=None,
                models=[],
                latency_ms=None,
                redaction_values=redaction_values,
            )
        if is_reserved_hermes_name(channel_name):
            if normalized_extra_headers:
                return self._build_llm_channel_result(
                    success=False,
                    message="Hermes does not support EXTRA_HEADERS in Phase 3",
                    error="Hermes does not support EXTRA_HEADERS in Phase 3",
                    stage="model_discovery",
                    error_code="invalid_config",
                    retryable=False,
                    details={
                        "issue_key": "discover_channel_EXTRA_HEADERS",
                        "issue_code": "unsupported_extra_headers",
                        "reason": "unsupported_extra_headers",
                    },
                    resolved_protocol=None,
                    models=[],
                    latency_ms=None,
                    redaction_values=redaction_values,
                )
            secret_error = self._validate_hermes_submitted_secret(
                api_key=api_key,
                use_saved_secret=use_saved_secret,
                stage="model_discovery",
                models=[],
                redaction_values=redaction_values,
            )
            if secret_error is not None:
                return secret_error
            try:
                base_url = canonicalize_hermes_base_url(base_url)
            except ValueError as exc:
                return self._build_llm_channel_result(
                    success=False,
                    message="Hermes Base URL is invalid",
                    error=str(exc),
                    stage="model_discovery",
                    error_code="invalid_config",
                    retryable=False,
                    details={
                        "issue_key": "discover_channel_BASE_URL",
                        "issue_code": "invalid_hermes_url",
                        "reason": "invalid_hermes_url",
                    },
                    resolved_protocol=None,
                    models=[],
                    latency_ms=None,
                    redaction_values=redaction_values,
                )
        existing_models = [str(m).strip() for m in models if str(m).strip()]
        validation_issues, resolved_protocol = self._validate_llm_channel_connection(
            channel_name=channel_name,
            protocol_value=protocol,
            base_url_value=base_url,
            api_key_value=api_key,
            model_values=existing_models,
            field_prefix="discover_channel",
            require_base_url=True,
        )
        if not resolved_protocol and existing_models:
            resolved_protocol = resolve_llm_channel_protocol(
                protocol,
                base_url=base_url,
                models=existing_models,
                channel_name=channel_name,
            )
        errors = [issue for issue in validation_issues if issue["severity"] == "error"]
        if errors:
            error_details: Dict[str, Any] = {
                "issue_key": errors[0]["key"],
                "issue_code": errors[0]["code"],
                "reason": errors[0]["code"],
            }
            if errors[0]["code"] == "missing_base_url":
                error_details["hint_code"] = "missing_base_url"
            return self._build_llm_channel_result(
                success=False,
                message="LLM channel configuration is invalid",
                error=errors[0]["message"],
                stage="model_discovery",
                error_code="invalid_config",
                retryable=False,
                details=error_details,
                resolved_protocol=resolved_protocol or None,
                models=[],
                latency_ms=None,
                redaction_values=redaction_values,
            )

        if resolved_protocol not in {"openai", "deepseek"}:
            return self._build_llm_channel_result(
                success=False,
                message="Model discovery is not supported for this protocol",
                error=(
                    f"LLM channel '{channel_name}' protocol '{resolved_protocol}' "
                    "does not support /models discovery yet"
                ),
                stage="model_discovery",
                error_code="unsupported_protocol",
                retryable=False,
                details={"protocol": resolved_protocol or None},
                resolved_protocol=resolved_protocol or None,
                models=[],
                latency_ms=None,
                redaction_values=redaction_values,
            )

        api_keys = [segment.strip() for segment in api_key.split(",") if segment.strip()]
        selected_api_key = api_keys[0] if api_keys else ""
        redaction_values.update(self._build_redaction_values(selected_api_key))
        request_headers: Dict[str, str] = {"Accept": "application/json"}
        for header_name, header_val in normalized_extra_headers.items():
            existing_key = next(
                (k for k in request_headers if k.lower() == header_name.lower()),
                None,
            )
            if existing_key is not None:
                del request_headers[existing_key]
            request_headers[header_name] = header_val
        if selected_api_key and not any(k.lower() == "authorization" for k in request_headers):
            request_headers["Authorization"] = f"Bearer {selected_api_key}"
        if "aihubmix.com" in base_url.lower() and not any(
            k.lower() == "app-code" for k in request_headers
        ):
            request_headers["APP-Code"] = "GPIJ3886"

        try:
            models_url = self._build_llm_models_url(base_url)
        except ValueError as exc:
            return self._build_llm_channel_result(
                success=False,
                message="LLM channel configuration is invalid",
                error=str(exc),
                stage="model_discovery",
                error_code="invalid_config",
                retryable=False,
                details={
                    "issue_key": "discover_channel_BASE_URL",
                    "issue_code": "invalid_url",
                    "reason": "invalid_url",
                },
                resolved_protocol=resolved_protocol or None,
                models=[],
                latency_ms=None,
                redaction_values=redaction_values,
            )

        azure_provider = (
            resolve_llm_channel_azure_auth_provider(resolved_protocol, base_url, models=existing_models)
            if not selected_api_key else None
        )
        azure_token = ""
        try:
            started_at = time.perf_counter()
            request_timeout = max(5.0, float(timeout_seconds))
            request_options: Dict[str, Any] = {}
            if azure_provider and not any(
                has_header_case_insensitive(request_headers, name) for name in ("authorization", "api-key")
            ):
                from src.llm.azure_auth import apply_azure_default_credential

                apply_azure_default_credential(
                    request_headers, url=models_url, provider=azure_provider, timeout=request_timeout,
                )
                azure_token = request_headers["Authorization"].removeprefix("Bearer ")
                redaction_values.update(self._build_redaction_values(azure_token))
                request_timeout -= time.perf_counter() - started_at
                if request_timeout <= 0:
                    raise NativeTimeoutError("Azure model discovery timed out", provider=azure_provider)
                # Keep requests from replacing the Entra header with netrc credentials.
                request_options["auth"] = lambda request: request
            if is_reserved_hermes_name(channel_name):
                session = requests.Session()
                session.trust_env = False
                try:
                    response = session.get(
                        models_url,
                        headers=request_headers,
                        timeout=request_timeout,
                        allow_redirects=False,
                    )
                finally:
                    session.close()
            else:
                response = requests.get(
                    models_url,
                    headers=request_headers,
                    timeout=request_timeout,
                    allow_redirects=False,
                    **request_options,
                )
            latency_ms = int((time.perf_counter() - started_at) * 1000)
        except (requests.RequestException, NativeAPIError) as exc:
            logger.warning(
                "LLM channel model discovery failed for %s: %s",
                channel_name,
                self._sanitize_llm_error_text(exc, redaction_values=redaction_values),
            )
            diagnostic = self._classify_llm_exception(exc)
            return self._build_llm_channel_result(
                success=False,
                message=diagnostic.message,
                error=str(exc),
                stage="model_discovery",
                error_code=diagnostic.error_code,
                retryable=diagnostic.retryable,
                details=self._merge_llm_diagnostic_details({"endpoint": models_url}, diagnostic),
                resolved_protocol=resolved_protocol or None,
                models=[],
                latency_ms=None,
                redaction_values=redaction_values,
            )

        if 300 <= response.status_code < 400:
            return self._build_llm_channel_result(
                success=False,
                message="Model discovery request was redirected",
                error="Redirect responses are not allowed for model discovery",
                stage="model_discovery",
                error_code="network_error",
                retryable=False,
                details={"endpoint": models_url, "http_status": response.status_code},
                resolved_protocol=resolved_protocol or None,
                models=[],
                latency_ms=latency_ms,
                redaction_values=redaction_values,
            )

        if not response.ok:
            error_text = self._extract_llm_discovery_error(response)
            raw_headers = getattr(response, "headers", None)
            response_headers = raw_headers if isinstance(raw_headers, Mapping) else None
            raw_text = getattr(response, "text", "")
            response_body = raw_text if isinstance(raw_text, str) else ""
            diagnostic = self._classify_llm_http_error(
                status_code=response.status_code,
                error_text=error_text,
                headers=response_headers,
                raw_body=response_body,
                context="discovery",
            )
            return self._build_llm_channel_result(
                success=False,
                message=diagnostic.message,
                error=error_text,
                stage="model_discovery",
                error_code=diagnostic.error_code,
                retryable=diagnostic.retryable,
                details=self._merge_llm_diagnostic_details(
                    {"endpoint": models_url, "http_status": response.status_code},
                    diagnostic,
                ),
                resolved_protocol=resolved_protocol or None,
                models=[],
                latency_ms=latency_ms,
                redaction_values=redaction_values,
            )

        try:
            payload = response.json()
        except ValueError:
            is_html = self._looks_like_html_response(getattr(response, "text", "") or "")
            non_json_details: Dict[str, Any] = {
                "endpoint": models_url,
                "http_status": response.status_code,
                "reason": "non_json",
            }
            if is_html:
                non_json_details["hint_code"] = "missing_v1"
                non_json_details["html_response"] = True
            return self._build_llm_channel_result(
                success=False,
                message=(
                    "Endpoint returned HTML instead of JSON; missing /v1 in Base URL?"
                    if is_html
                    else "Model discovery returned invalid JSON"
                ),
                error="The /models endpoint did not return valid JSON",
                stage="response_parse",
                error_code="format_error",
                retryable=False,
                details=non_json_details,
                resolved_protocol=resolved_protocol or None,
                models=[],
                latency_ms=latency_ms,
                redaction_values=redaction_values,
            )

        model_ids = self._extract_discovered_llm_models(payload)
        if azure_provider:
            models = [
                f"{azure_provider}/{model_id}" for model_id in model_ids
                if not azure_token or azure_token not in model_id
            ]
        else:
            models = [route_discovered_llm_model(model_id, base_url) for model_id in model_ids]
        if not models:
            return self._build_llm_channel_result(
                success=False,
                message="Model discovery returned no models",
                error="The /models endpoint did not return any model IDs",
                stage="response_parse",
                error_code="empty_response",
                retryable=False,
                details={"endpoint": models_url, "http_status": response.status_code, "reason": "empty_models"},
                resolved_protocol=resolved_protocol or None,
                models=[],
                latency_ms=latency_ms,
                redaction_values=redaction_values,
            )

        return self._build_llm_channel_result(
            success=True,
            message="LLM channel model discovery succeeded",
            error=None,
            stage="model_discovery",
            error_code=None,
            retryable=False,
            details={"endpoint": models_url, "model_count": len(models)},
            resolved_protocol=resolved_protocol or None,
            models=models,
            latency_ms=latency_ms,
            redaction_values=redaction_values,
        )

    def test_llm_channel(
        self,
        *,
        name: str,
        protocol: str,
        api_surface: str = "chat_completions",
        base_url: str,
        api_key: str,
        models: Sequence[str],
        enabled: bool = True,
        timeout_seconds: float = 20.0,
        capability_checks: Sequence[str] = (),
        use_saved_secret: bool = False,
        extra_headers: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Run a minimal completion call against one channel definition."""
        requested_capabilities = self._normalize_llm_capability_checks(capability_checks)
        raw_models = [str(model).strip() for model in models if str(model).strip()]
        channel_name = name.strip() or "channel"
        base_url = resolve_llm_channel_base_url(channel_name, base_url)
        raw_extra_redactions = (
            self._build_extra_header_redaction_values(extra_headers)
            if isinstance(extra_headers, Mapping)
            else set()
        )
        normalized_extra_headers, extra_headers_error = self._validate_and_normalize_extra_headers(
            extra_headers,
            allow_env_refs=False,
        )
        existing_models_for_dest = [str(m).strip() for m in models if str(m).strip()]
        if extra_headers is None and not extra_headers_error and not is_reserved_hermes_name(channel_name):
            normalized_extra_headers = self._resolve_saved_channel_extra_headers(
                channel_name=channel_name,
                submitted_protocol=protocol,
                submitted_base_url=base_url,
                submitted_models=existing_models_for_dest,
            )
        if not raw_models and channel_name.lower() == "modelflare":
            effective_map = self._build_generation_backend_base_map()
            raw_models = resolve_llm_channel_models(
                channel_name, raw_models, channel_names=resolve_llm_channel_names(effective_map),
                primary_model=effective_map.get("LITELLM_MODEL") or "",
                fallback_models=effective_map.get("LITELLM_FALLBACK_MODELS") or "",
            )
        resolved_api_surface = normalize_llm_channel_api_surface(api_surface)
        generation_stage = "responses" if resolved_api_surface == "responses" else "chat_completion"
        resolved_secret, secret_error, redaction_values = self._resolve_hermes_saved_secret(
            channel_name=channel_name,
            protocol=protocol,
            base_url=base_url,
            submitted_api_key=api_key,
            use_saved_secret=use_saved_secret,
            stage=generation_stage,
        )
        redaction_values.update(raw_extra_redactions)
        redaction_values.update(self._build_extra_header_redaction_values(normalized_extra_headers))
        if extra_headers_error:
            return self._build_llm_channel_result(
                success=False,
                message="LLM channel configuration is invalid",
                error=extra_headers_error,
                stage=generation_stage,
                error_code="invalid_config",
                retryable=False,
                details={
                    "issue_key": "test_channel_EXTRA_HEADERS",
                    "issue_code": "invalid_extra_headers",
                    "reason": "invalid_extra_headers",
                },
                resolved_protocol=None,
                resolved_model=None,
                latency_ms=None,
                capability_results=self._build_skipped_capability_results(
                    requested_capabilities,
                    "base_test_failed",
                    "Skipped because the base channel test did not pass",
                    redaction_values=redaction_values,
                ),
                redaction_values=redaction_values,
            )
        if resolved_secret is None:
            result = secret_error
            if requested_capabilities and "capability_results" not in result:
                result["capability_results"] = self._build_skipped_capability_results(
                    requested_capabilities,
                    "base_test_failed",
                    "Skipped because the base channel test did not pass",
                    redaction_values=redaction_values,
                )
            return result
        api_key = resolved_secret
        redaction_values.update(self._build_redaction_values(api_key))
        if self._contains_env_reference(api_key, split_csv=True) or self._contains_env_reference(base_url):
            return self._build_llm_channel_result(
                success=False,
                message="LLM channel configuration is invalid",
                error="os.environ/ references are not allowed in API-submitted channel credentials or Base URL",
                stage=generation_stage,
                error_code="invalid_config",
                retryable=False,
                details={
                    "issue_key": "test_channel_API_KEY",
                    "issue_code": "env_reference_not_allowed",
                    "reason": "env_reference_not_allowed",
                },
                resolved_protocol=None,
                resolved_model=None,
                latency_ms=None,
                capability_results=self._build_skipped_capability_results(
                    requested_capabilities,
                    "base_test_failed",
                    "Skipped because the base channel test did not pass",
                    redaction_values=redaction_values,
                ),
                redaction_values=redaction_values,
            )
        if is_reserved_hermes_name(channel_name):
            if normalized_extra_headers:
                return self._build_llm_channel_result(
                    success=False,
                    message="Hermes does not support EXTRA_HEADERS in Phase 3",
                    error="Hermes does not support EXTRA_HEADERS in Phase 3",
                    stage=generation_stage,
                    error_code="invalid_config",
                    retryable=False,
                    details={
                        "issue_key": "test_channel_EXTRA_HEADERS",
                        "issue_code": "unsupported_extra_headers",
                        "reason": "unsupported_extra_headers",
                    },
                    resolved_protocol=None,
                    resolved_model=None,
                    latency_ms=None,
                    capability_results=self._build_skipped_capability_results(
                        requested_capabilities,
                        "base_test_failed",
                        "Skipped because the base channel test did not pass",
                        redaction_values=redaction_values,
                    ),
                    redaction_values=redaction_values,
                )
            secret_error = self._validate_hermes_submitted_secret(
                api_key=api_key,
                use_saved_secret=use_saved_secret,
                stage=generation_stage,
                capability_checks=requested_capabilities,
                redaction_values=redaction_values,
            )
            if secret_error is not None:
                return secret_error
            try:
                base_url = canonicalize_hermes_base_url(base_url)
            except ValueError as exc:
                return self._build_llm_channel_result(
                    success=False,
                    message="Hermes Base URL is invalid",
                    error=str(exc),
                    stage=generation_stage,
                    error_code="invalid_config",
                    retryable=False,
                    details={
                        "issue_key": "test_channel_BASE_URL",
                        "issue_code": "invalid_hermes_url",
                        "reason": "invalid_hermes_url",
                    },
                    resolved_protocol=None,
                    resolved_model=None,
                    latency_ms=None,
                    capability_results=self._build_skipped_capability_results(
                        requested_capabilities,
                        "base_test_failed",
                        "Skipped because the base channel test did not pass",
                        redaction_values=redaction_values,
                    ),
                    redaction_values=redaction_values,
                )
        # Unsaved channel tests cannot use the server's AWS credentials.
        from src.llm.native_resolve import GATEWAY_REQUIRED_PROVIDERS

        gateway_only = GATEWAY_REQUIRED_PROVIDERS
        if not api_key:
            gateway_only = gateway_only | BEDROCK_PROVIDERS
        gateway_provider = ""
        norm_proto_for_gw = (protocol or "").strip().lower()
        if norm_proto_for_gw in gateway_only:
            gateway_provider = norm_proto_for_gw
        else:
            for raw_m in raw_models:
                if "/" in str(raw_m or ""):
                    m_pref = str(raw_m).split("/", 1)[0].strip().lower()
                    if m_pref in gateway_only:
                        gateway_provider = m_pref
                        break
        if gateway_provider and (norm_proto_for_gw in gateway_only or not base_url.strip()):
            if gateway_provider in BEDROCK_PROVIDERS:
                gw_msg = (
                    "Enter a regional Bedrock endpoint and API key for this channel test. "
                    "For IAM at runtime, set AWS_REGION and BEDROCK_USE_AWS_CREDENTIALS=true."
                )
            else:
                gw_msg = (
                    f"Provider '{gateway_provider}' requires an OpenAI-compatible gateway. "
                    "Configure an endpoint or relay via LLM_CHANNELS=custom."
                )
            return self._build_llm_channel_result(
                success=False,
                message="LLM channel configuration is invalid",
                error=gw_msg,
                stage=generation_stage,
                error_code="invalid_config",
                retryable=False,
                details={
                    "reason": "unsupported_provider_requires_gateway",
                    "hint_code": "gateway_required",
                    "provider": gateway_provider,
                },
                resolved_protocol=gateway_provider,
                resolved_model=raw_models[0] if raw_models else None,
                latency_ms=None,
                capability_results=self._build_skipped_capability_results(
                    requested_capabilities,
                    "base_test_failed",
                    "Skipped because the base channel test did not pass",
                    redaction_values=redaction_values,
                ),
                redaction_values=redaction_values,
            )

        validation_issues = self._validate_llm_channel_definition(
            channel_name=channel_name,
            protocol_value=protocol,
            api_surface_value=api_surface,
            base_url_value=base_url,
            api_key_value=api_key,
            model_values=raw_models,
            enabled=enabled,
            field_prefix="test_channel",
            require_complete=True,
        )
        errors = [issue for issue in validation_issues if issue["severity"] == "error"]
        if errors:
            error_details = {
                "issue_key": errors[0]["key"],
                "issue_code": errors[0]["code"],
                "reason": errors[0]["code"],
            }
            if errors[0]["code"] == "missing_base_url":
                error_details["hint_code"] = "missing_base_url"
            return self._build_llm_channel_result(
                success=False,
                message="LLM channel configuration is invalid",
                error=errors[0]["message"],
                stage=generation_stage,
                error_code="invalid_config",
                retryable=False,
                details=error_details,
                resolved_protocol=None,
                resolved_model=None,
                latency_ms=None,
                capability_results=self._build_skipped_capability_results(
                    requested_capabilities,
                    "base_test_failed",
                    "Skipped because the base channel test did not pass",
                    redaction_values=redaction_values,
                ),
                redaction_values=redaction_values,
            )

        resolved_protocol = resolve_llm_channel_protocol(protocol, base_url=base_url, models=raw_models, channel_name=name)
        resolved_models = [normalize_llm_channel_model(model, resolved_protocol, base_url) for model in raw_models]
        resolved_model = resolved_models[0]
        if is_reserved_hermes_name(channel_name):
            resolved_model = canonicalize_hermes_model_ref(raw_models[0]).wire_model
        wire_model = apply_litellm_api_surface(resolved_model, resolved_api_surface)
        api_keys = [segment.strip() for segment in api_key.split(",") if segment.strip()]
        selected_api_key = api_keys[0] if api_keys else ""
        redaction_values.update(self._build_redaction_values(selected_api_key))

        explicit_model_provider = get_explicit_llm_channel_model_provider(resolved_model)
        effective_protocol = (
            explicit_model_provider
            if explicit_model_provider and explicit_model_provider != resolved_protocol
            else resolved_protocol
        )
        effective_api_surface = (
            resolved_api_surface
            if effective_protocol == "openai"
            or resolved_api_surface == "responses"
            or wire_model.startswith("openai/")
            else None
        )
        call_kwargs: Dict[str, Any] = {
            "model": wire_model,
            "messages": [{"role": "user", "content": "Reply with OK"}],
            "max_tokens": 256,  # Increased to allow MiniMax-M3 thinking process + response
            "timeout": max(5.0, float(timeout_seconds)),
            "_dsa_disable_env_expansion": True,
            "_dsa_no_redirects": True,
        }
        if effective_protocol in {"azure", "azure_ai"}:
            # The resolver rechecks the operator's configured origin; other ambient env
            # credentials and expansion remain disabled for submitted channel probes.
            call_kwargs["_dsa_allow_azure_default_credential"] = True
        if effective_protocol and not is_reserved_hermes_name(channel_name):
            call_kwargs["dsa_channel_protocol"] = effective_protocol
        if effective_api_surface:
            call_kwargs["api_surface"] = effective_api_surface
        if selected_api_key:
            call_kwargs["api_key"] = selected_api_key
        if base_url.strip():
            call_kwargs["api_base"] = base_url.strip()
        effective_extra_headers = dict(normalized_extra_headers)
        if "aihubmix.com" in base_url.lower() and not any(
            k.lower() == "app-code" for k in effective_extra_headers
        ):
            effective_extra_headers["APP-Code"] = "GPIJ3886"
        if effective_extra_headers:
            call_kwargs["extra_headers"] = effective_extra_headers
        call_kwargs = apply_litellm_generation_params(
            call_kwargs,
            wire_model,
            self._get_runtime_llm_temperature(),
        )

        try:
            from src.agent.llm_adapter import (
                resolve_fallback_litellm_wire_models,
                register_fallback_model_pricing,
            )

            # Register fallback pricing for OpenAI-compatible models to prevent cost calculation errors
            config_model_list = None
            if getattr(self, "_config", None) is not None:
                config_model_list = getattr(self._config, "llm_model_list", None)
            register_fallback_model_pricing(
                resolve_fallback_litellm_wire_models(
                    resolved_model,
                    config_model_list,
                )
            )

            started_at = time.perf_counter()
            if is_reserved_hermes_name(channel_name):
                with open_hermes_no_proxy_client(
                    api_key=selected_api_key,
                    base_url=base_url,
                    timeout=max(5.0, float(timeout_seconds)),
                ) as client:
                    hermes_call_kwargs = dict(call_kwargs)
                    hermes_call_kwargs["stream"] = False
                    hermes_call_kwargs["client"] = client
                    hermes_call_kwargs.pop("api_key", None)
                    hermes_call_kwargs.pop("api_base", None)
                    response = call_litellm_with_param_recovery(
                        lambda kwargs: dispatch_completion(config=getattr(self, "_config", None), **kwargs),
                        model=wire_model,
                        call_kwargs=hermes_call_kwargs,
                        logger=logger,
                        log_label="[Hermes channel test]",
                    )
            else:
                response = call_litellm_with_param_recovery(
                    lambda kwargs: dispatch_completion(config=getattr(self, "_config", None), **kwargs),
                    model=wire_model,
                    call_kwargs=call_kwargs,
                    logger=logger,
                    log_label="[LLM channel test]",
                )
            latency_ms = int((time.perf_counter() - started_at) * 1000)
            content, parse_error_code, parse_error, parse_reason = self._extract_llm_completion_content(response)
            if parse_error_code:
                message = (
                    "LLM channel returned an empty response"
                    if parse_error_code == "empty_response"
                    else "LLM channel returned an unexpected response format"
                )
                return self._build_llm_channel_result(
                    success=False,
                    message=message,
                    error=parse_error,
                    stage="response_parse",
                    error_code=parse_error_code,
                    retryable=False,
                    details={"response_error": parse_error, "reason": parse_reason},
                    resolved_protocol=resolved_protocol or None,
                    resolved_model=resolved_model,
                    resolved_api_surface=resolved_api_surface,
                    latency_ms=latency_ms,
                    capability_results=self._build_skipped_capability_results(
                        requested_capabilities,
                        "base_test_failed",
                        "Skipped because the base channel test did not pass",
                        redaction_values=redaction_values,
                    ),
                    redaction_values=redaction_values,
                )

            capability_results: Dict[str, Any] = {}
            if requested_capabilities and is_reserved_hermes_name(channel_name):
                capability_results = self._run_hermes_capability_checks(
                    resolved_model=resolved_model,
                    selected_api_key=selected_api_key,
                    base_url=base_url,
                    timeout_seconds=timeout_seconds,
                    capability_checks=requested_capabilities,
                    redaction_values=redaction_values,
                    api_surface=effective_api_surface,
                    extra_headers=normalized_extra_headers or None,
                )
            elif requested_capabilities:
                capability_results = self._run_llm_capability_checks(
                    resolved_model=wire_model,
                    selected_api_key=selected_api_key,
                    base_url=base_url,
                    timeout_seconds=timeout_seconds,
                    capability_checks=requested_capabilities,
                    redaction_values=redaction_values,
                    api_surface=effective_api_surface,
                    extra_headers=normalized_extra_headers or None,
                )
            sanitized_preview = self._sanitize_llm_error_text(
                content,
                redaction_values=redaction_values,
            )[:80]
            return self._build_llm_channel_result(
                success=True,
                message="LLM channel test succeeded",
                error=None,
                stage=generation_stage,
                error_code=None,
                retryable=False,
                details={"response_preview": sanitized_preview},
                resolved_protocol=resolved_protocol or None,
                resolved_model=resolved_model,
                resolved_api_surface=resolved_api_surface,
                latency_ms=latency_ms,
                capability_results=capability_results,
                redaction_values=redaction_values,
            )
        except Exception as exc:
            logger.warning(
                "LLM channel test failed for %s: %s",
                channel_name,
                self._sanitize_llm_error_text(exc, redaction_values=redaction_values),
            )
            diagnostic = self._classify_llm_exception(exc)
            merged_details = self._merge_llm_diagnostic_details({"model": resolved_model}, diagnostic)
            if (
                generation_stage == "responses"
                and diagnostic.reason == "endpoint_not_found"
                and merged_details.get("hint_code") != "responses_unsupported"
            ):
                merged_details["hint_code"] = "responses_unsupported"
            return self._build_llm_channel_result(
                success=False,
                message=diagnostic.message,
                error=str(exc),
                stage=generation_stage,
                error_code=diagnostic.error_code,
                retryable=diagnostic.retryable,
                details=merged_details,
                resolved_protocol=resolved_protocol or None,
                resolved_model=resolved_model,
                resolved_api_surface=resolved_api_surface,
                latency_ms=None,
                redaction_values=redaction_values,
                capability_results=self._build_skipped_capability_results(
                    requested_capabilities,
                    "base_test_failed",
                    "Skipped because the base channel test did not pass",
                    redaction_values=redaction_values,
                ),
            )

    @classmethod
    def _normalize_llm_capability_checks(cls, capability_checks: Sequence[str]) -> List[str]:
        requested = {str(check).strip().lower() for check in capability_checks if str(check).strip()}
        return [check for check in cls._LLM_CAPABILITY_ORDER if check in requested]

    @classmethod
    def _build_skipped_capability_results(
        cls,
        capability_checks: Sequence[str],
        reason: str,
        message: str,
        *,
        redaction_values: Optional[Set[str]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        return {
            capability: cls._build_llm_capability_result(
                capability=capability,
                status="skipped",
                message=message,
                error_code="skipped",
                retryable=False,
                details={"reason": reason},
                redaction_values=redaction_values,
            )
            for capability in capability_checks
        }

    @classmethod
    def _run_hermes_capability_checks(
        cls,
        *,
        resolved_model: str,
        selected_api_key: str,
        base_url: str,
        timeout_seconds: float,
        capability_checks: Sequence[str],
        redaction_values: Optional[Set[str]] = None,
        api_surface: Optional[str] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        results: Dict[str, Dict[str, Any]] = {}
        for capability in capability_checks:
            if capability != "json":
                results[capability] = cls._build_llm_capability_result(
                    capability=capability,
                    status="skipped",
                    message="Hermes Phase 3 does not probe this capability",
                    error_code="not_probed",
                    retryable=False,
                    details={"reason": "not_probed"},
                    redaction_values=redaction_values,
                )
                continue
            try:
                started_at = time.perf_counter()
                with open_hermes_no_proxy_client(
                    api_key=selected_api_key,
                    base_url=base_url,
                    timeout=max(5.0, float(timeout_seconds)),
                ) as client:
                    call_kwargs = cls._build_llm_capability_completion_kwargs(
                        resolved_model=resolved_model,
                        selected_api_key=selected_api_key,
                        base_url=base_url,
                        timeout_seconds=timeout_seconds,
                        messages=[{"role": "user", "content": 'Return exactly this JSON object: {"status":"ok"}'}],
                        max_tokens=64,
                        extra={"response_format": {"type": "json_object"}, "client": client},
                        api_surface=api_surface,
                        extra_headers=extra_headers,
                    )
                    call_kwargs.pop("api_key", None)
                    call_kwargs.pop("api_base", None)
                    response = dispatch_completion(**call_kwargs)
                    content, parse_error_code, parse_error, parse_reason = cls._extract_llm_completion_content(response)
                latency_ms = int((time.perf_counter() - started_at) * 1000)
                if parse_error_code:
                    results[capability] = cls._build_llm_capability_result(
                        capability="json",
                        status="failed",
                        message="JSON capability check returned no parseable content",
                        error_code=parse_error_code,
                        retryable=False,
                        latency_ms=latency_ms,
                        details={"reason": parse_reason, "response_error": parse_error},
                        redaction_values=redaction_values,
                    )
                    continue
                try:
                    payload = json.loads(content)
                except ValueError:
                    payload = None
                if not isinstance(payload, dict) or payload.get("status") != "ok":
                    sanitized_preview = cls._sanitize_llm_error_text(
                        content,
                        redaction_values=redaction_values,
                    )[:80]
                    results[capability] = cls._build_llm_capability_result(
                        capability="json",
                        status="failed",
                        message="JSON capability check returned non-JSON content",
                        error_code="format_error",
                        retryable=False,
                        latency_ms=latency_ms,
                        details={"reason": "non_json", "response_preview": sanitized_preview},
                        redaction_values=redaction_values,
                    )
                    continue
                results[capability] = cls._build_llm_capability_result(
                    capability="json",
                    status="passed",
                    message="JSON output capability check passed",
                    latency_ms=latency_ms,
                    details={"reason": "json_valid"},
                    redaction_values=redaction_values,
                )
            except Exception as exc:
                diagnostic = cls._classify_llm_capability_exception(exc, "json")
                results[capability] = cls._build_llm_capability_result_from_diagnostic(
                    "json",
                    diagnostic,
                    cls._sanitize_llm_error_text(exc, redaction_values=redaction_values),
                    redaction_values=redaction_values,
                )
        return results

    @classmethod
    def _run_llm_capability_checks(
        cls,
        *,
        resolved_model: str,
        selected_api_key: str,
        base_url: str,
        timeout_seconds: float,
        capability_checks: Sequence[str],
        redaction_values: Optional[Set[str]] = None,
        api_surface: Optional[str] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        results: Dict[str, Dict[str, Any]] = {}
        for capability in capability_checks:
            if capability == "json":
                results[capability] = cls._run_json_capability_check(
                    resolved_model=resolved_model,
                    selected_api_key=selected_api_key,
                    base_url=base_url,
                    timeout_seconds=timeout_seconds,
                    redaction_values=redaction_values,
                    api_surface=api_surface,
                    extra_headers=extra_headers,
                )
            elif capability == "tools":
                results[capability] = cls._run_tools_capability_check(
                    resolved_model=resolved_model,
                    selected_api_key=selected_api_key,
                    base_url=base_url,
                    timeout_seconds=timeout_seconds,
                    redaction_values=redaction_values,
                    api_surface=api_surface,
                    extra_headers=extra_headers,
                )
            elif capability == "stream":
                results[capability] = cls._run_stream_capability_check(
                    resolved_model=resolved_model,
                    selected_api_key=selected_api_key,
                    base_url=base_url,
                    timeout_seconds=timeout_seconds,
                    redaction_values=redaction_values,
                    api_surface=api_surface,
                    extra_headers=extra_headers,
                )
            elif capability == "vision":
                results[capability] = cls._run_vision_capability_check(
                    resolved_model=resolved_model,
                    selected_api_key=selected_api_key,
                    base_url=base_url,
                    timeout_seconds=timeout_seconds,
                    redaction_values=redaction_values,
                    api_surface=api_surface,
                    extra_headers=extra_headers,
                )
        return results

    @classmethod
    def _run_json_capability_check(
        cls,
        *,
        resolved_model: str,
        selected_api_key: str,
        base_url: str,
        timeout_seconds: float,
        redaction_values: Optional[Set[str]] = None,
        api_surface: Optional[str] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
    ) -> Dict[str, Any]:
        try:
            started_at = time.perf_counter()
            response = dispatch_completion(
                **cls._build_llm_capability_completion_kwargs(
                    resolved_model=resolved_model,
                    selected_api_key=selected_api_key,
                    base_url=base_url,
                    timeout_seconds=timeout_seconds,
                    messages=[{"role": "user", "content": 'Return exactly this JSON object: {"status":"ok"}'}],
                    max_tokens=64,
                    extra={"response_format": {"type": "json_object"}},
                    api_surface=api_surface,
                    extra_headers=extra_headers,
                ),
            )
            latency_ms = int((time.perf_counter() - started_at) * 1000)
            content, parse_error_code, parse_error, parse_reason = cls._extract_llm_completion_content(response)
            if parse_error_code:
                return cls._build_llm_capability_result(
                    capability="json",
                    status="failed",
                    message="JSON capability check returned no parseable content",
                    error_code=parse_error_code,
                    retryable=False,
                    latency_ms=latency_ms,
                    details={"reason": parse_reason, "response_error": parse_error},
                    redaction_values=redaction_values,
                )
            try:
                payload = json.loads(content)
            except ValueError:
                sanitized_preview = cls._sanitize_llm_error_text(
                    content,
                    redaction_values=redaction_values,
                )[:80]
                return cls._build_llm_capability_result(
                    capability="json",
                    status="failed",
                    message="JSON capability check returned non-JSON content",
                    error_code="format_error",
                    retryable=False,
                    latency_ms=latency_ms,
                    details={"reason": "non_json", "response_preview": sanitized_preview},
                    redaction_values=redaction_values,
                )
            if not isinstance(payload, dict) or payload.get("status") != "ok":
                sanitized_preview = cls._sanitize_llm_error_text(
                    content,
                    redaction_values=redaction_values,
                )[:80]
                return cls._build_llm_capability_result(
                    capability="json",
                    status="failed",
                    message="JSON capability check returned unexpected JSON",
                    error_code="format_error",
                    retryable=False,
                    latency_ms=latency_ms,
                    details={"reason": "non_json", "response_preview": sanitized_preview},
                    redaction_values=redaction_values,
                )
            return cls._build_llm_capability_result(
                capability="json",
                status="passed",
                message="JSON output capability check passed",
                latency_ms=latency_ms,
                details={"reason": "json_valid"},
                redaction_values=redaction_values,
            )
        except Exception as exc:
            diagnostic = cls._classify_llm_capability_exception(exc, "json")
            return cls._build_llm_capability_result_from_diagnostic(
                "json",
                diagnostic,
                str(exc),
                redaction_values=redaction_values,
            )

    @classmethod
    def _run_tools_capability_check(
        cls,
        *,
        resolved_model: str,
        selected_api_key: str,
        base_url: str,
        timeout_seconds: float,
        redaction_values: Optional[Set[str]] = None,
        api_surface: Optional[str] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
    ) -> Dict[str, Any]:
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "dsa_probe_echo",
                    "description": "Return the provided text.",
                    "parameters": {
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                        "required": ["text"],
                    },
                },
            }
        ]
        try:
            started_at = time.perf_counter()
            response = dispatch_completion(
                **cls._build_llm_capability_completion_kwargs(
                    resolved_model=resolved_model,
                    selected_api_key=selected_api_key,
                    base_url=base_url,
                    timeout_seconds=timeout_seconds,
                    messages=[{"role": "user", "content": "Call the dsa_probe_echo tool with text set to ok."}],
                    max_tokens=64,
                    extra={
                        "tools": tools,
                        "tool_choice": (
                            "required"
                            if (
                                str(resolved_model or "").strip().lower().startswith(("cohere/", "cohere_chat/"))
                                or "cohere." in str(base_url or "").strip().lower()
                            )
                            else {"type": "function", "function": {"name": "dsa_probe_echo"}}
                        ),
                    },
                    api_surface=api_surface,
                    extra_headers=extra_headers,
                ),
            )
            latency_ms = int((time.perf_counter() - started_at) * 1000)
            tool_names = cls._extract_llm_tool_call_names(response)
            if "dsa_probe_echo" not in tool_names:
                return cls._build_llm_capability_result(
                    capability="tools",
                    status="failed",
                    message="Tool calling capability check did not return the probe tool call",
                    error_code="capability_unsupported",
                    retryable=False,
                    latency_ms=latency_ms,
                    details={"reason": "tool_calls_missing", "tool_calls": tool_names},
                    redaction_values=redaction_values,
                )
            return cls._build_llm_capability_result(
                capability="tools",
                status="passed",
                message="Tool calling capability check passed",
                latency_ms=latency_ms,
                details={"reason": "tool_call_returned"},
                redaction_values=redaction_values,
            )
        except Exception as exc:
            diagnostic = cls._classify_llm_capability_exception(exc, "tools")
            return cls._build_llm_capability_result_from_diagnostic(
                "tools",
                diagnostic,
                str(exc),
                redaction_values=redaction_values,
            )

    @classmethod
    def _run_stream_capability_check(
        cls,
        *,
        resolved_model: str,
        selected_api_key: str,
        base_url: str,
        timeout_seconds: float,
        redaction_values: Optional[Set[str]] = None,
        api_surface: Optional[str] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
    ) -> Dict[str, Any]:
        stream = None
        started_at = time.perf_counter()
        try:
            stream = dispatch_completion(
                **cls._build_llm_capability_completion_kwargs(
                    resolved_model=resolved_model,
                    selected_api_key=selected_api_key,
                    base_url=base_url,
                    timeout_seconds=timeout_seconds,
                    messages=[{"role": "user", "content": "Reply with OK"}],
                    max_tokens=32,
                    extra={"stream": True},
                    api_surface=api_surface,
                    extra_headers=extra_headers,
                ),
            )
            for index, chunk in enumerate(stream):
                content = cls._extract_llm_stream_chunk_content(chunk)
                if content:
                    latency_ms = int((time.perf_counter() - started_at) * 1000)
                    return cls._build_llm_capability_result(
                        capability="stream",
                        status="passed",
                        message="Streaming capability check passed",
                        latency_ms=latency_ms,
                        details={"reason": "stream_chunk_received"},
                        redaction_values=redaction_values,
                    )
                if index + 1 >= cls._LLM_STREAM_CHUNK_LIMIT:
                    break
            latency_ms = int((time.perf_counter() - started_at) * 1000)
            return cls._build_llm_capability_result(
                capability="stream",
                status="failed",
                message="Streaming capability check returned no content chunks",
                error_code="empty_response",
                retryable=False,
                latency_ms=latency_ms,
                details={"reason": "stream_no_content"},
                redaction_values=redaction_values,
            )
        except Exception as exc:
            diagnostic = cls._classify_llm_capability_exception(exc, "stream")
            return cls._build_llm_capability_result_from_diagnostic(
                "stream",
                diagnostic,
                str(exc),
                redaction_values=redaction_values,
            )
        finally:
            close_stream = getattr(stream, "close", None)
            if callable(close_stream):
                try:
                    close_stream()
                except Exception as exc:
                    logger.debug(
                        "Failed to close LLM stream capability probe: %s",
                        cls._sanitize_llm_error_text(exc, redaction_values=redaction_values),
                    )

    @classmethod
    def _run_vision_capability_check(
        cls,
        *,
        resolved_model: str,
        selected_api_key: str,
        base_url: str,
        timeout_seconds: float,
        redaction_values: Optional[Set[str]] = None,
        api_surface: Optional[str] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
    ) -> Dict[str, Any]:
        try:
            started_at = time.perf_counter()
            response = dispatch_completion(
                **cls._build_llm_capability_completion_kwargs(
                    resolved_model=resolved_model,
                    selected_api_key=selected_api_key,
                    base_url=base_url,
                    timeout_seconds=timeout_seconds,
                    messages=[
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "Reply with OK if this image is visible."},
                                {"type": "image_url", "image_url": {"url": cls._LLM_CAPABILITY_PROBE_IMAGE}},
                            ],
                        }
                    ],
                    max_tokens=32,
                    api_surface=api_surface,
                    extra_headers=extra_headers,
                ),
            )
            latency_ms = int((time.perf_counter() - started_at) * 1000)
            content, parse_error_code, parse_error, parse_reason = cls._extract_llm_completion_content(response)
            if parse_error_code:
                return cls._build_llm_capability_result(
                    capability="vision",
                    status="failed",
                    message="Vision capability check returned no parseable content",
                    error_code=parse_error_code,
                    retryable=False,
                    latency_ms=latency_ms,
                    details={"reason": parse_reason, "response_error": parse_error},
                    redaction_values=redaction_values,
                )
            sanitized_preview = cls._sanitize_llm_error_text(
                content,
                redaction_values=redaction_values,
            )[:80]
            return cls._build_llm_capability_result(
                capability="vision",
                status="passed",
                message="Vision capability check passed",
                latency_ms=latency_ms,
                details={"reason": "vision_response_received", "response_preview": sanitized_preview},
                redaction_values=redaction_values,
            )
        except Exception as exc:
            diagnostic = cls._classify_llm_capability_exception(exc, "vision")
            return cls._build_llm_capability_result_from_diagnostic(
                "vision",
                diagnostic,
                str(exc),
                redaction_values=redaction_values,
            )

    @classmethod
    def _build_llm_capability_completion_kwargs(
        cls,
        *,
        resolved_model: str,
        selected_api_key: str,
        base_url: str,
        timeout_seconds: float,
        messages: List[Dict[str, Any]],
        max_tokens: int,
        extra: Optional[Dict[str, Any]] = None,
        api_surface: Optional[str] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
    ) -> Dict[str, Any]:
        try:
            timeout = float(timeout_seconds)
        except (TypeError, ValueError):
            timeout = 10.0
        call_kwargs: Dict[str, Any] = {
            "model": resolved_model,
            "messages": messages,
            "max_tokens": max_tokens,
            "timeout": min(max(5.0, timeout), 10.0),
            "_dsa_disable_env_expansion": True,
            "_dsa_no_redirects": True,
        }
        if selected_api_key:
            call_kwargs["api_key"] = selected_api_key
        if base_url.strip():
            call_kwargs["api_base"] = base_url.strip()
        if api_surface:
            call_kwargs["api_surface"] = api_surface
        if extra_headers:
            call_kwargs["extra_headers"] = dict(extra_headers)
        if extra:
            call_kwargs.update(extra)
        call_kwargs = apply_litellm_generation_params(
            call_kwargs,
            resolved_model,
            0.0,
        )
        return call_kwargs

    @classmethod
    def _build_llm_capability_result(
        cls,
        *,
        capability: str,
        status: str,
        message: str,
        error_code: Optional[str] = None,
        retryable: bool = False,
        latency_ms: Optional[int] = None,
        details: Optional[Dict[str, Any]] = None,
        redaction_values: Optional[Set[str]] = None,
    ) -> Dict[str, Any]:
        return {
            "status": status,
            "message": cls._sanitize_llm_error_text(message, redaction_values=redaction_values),
            "error_code": error_code,
            "stage": f"capability_{capability}",
            "retryable": retryable,
            "latency_ms": latency_ms,
            "details": {
                "capability": capability,
                **cls._sanitize_llm_details(
                    details,
                    redaction_values=redaction_values,
                ),
            },
        }

    @classmethod
    def _build_llm_capability_result_from_diagnostic(
        cls,
        capability: str,
        diagnostic: _LLMDiagnostic,
        error: str,
        *,
        redaction_values: Optional[Set[str]] = None,
    ) -> Dict[str, Any]:
        details = cls._merge_llm_diagnostic_details({"error": error}, diagnostic)
        return cls._build_llm_capability_result(
            capability=capability,
            status="failed",
            message=diagnostic.message,
            error_code=diagnostic.error_code,
            retryable=diagnostic.retryable,
            details=details,
            redaction_values=redaction_values,
        )

    @staticmethod
    def _extract_llm_tool_call_names(response: Any) -> List[str]:
        choices = response.get("choices") if isinstance(response, dict) else getattr(response, "choices", None)
        if not choices:
            return []
        choice = choices[0]
        message = choice.get("message") if isinstance(choice, dict) else getattr(choice, "message", None)
        if isinstance(message, dict):
            tool_calls = message.get("tool_calls")
        else:
            tool_calls = getattr(message, "tool_calls", None) if message is not None else None
        names: List[str] = []
        for call in tool_calls or []:
            function = call.get("function") if isinstance(call, dict) else getattr(call, "function", None)
            if isinstance(function, dict):
                name = str(function.get("name") or "").strip()
            else:
                name = str(getattr(function, "name", "") or "").strip()
            if name:
                names.append(name)
        return names

    @staticmethod
    def _extract_llm_stream_chunk_content(chunk: Any) -> str:
        choices = chunk.get("choices") if isinstance(chunk, dict) else getattr(chunk, "choices", None)
        if not choices:
            return ""
        choice = choices[0]
        delta = choice.get("delta") if isinstance(choice, dict) else getattr(choice, "delta", None)
        message = choice.get("message") if isinstance(choice, dict) else getattr(choice, "message", None)
        for container in (delta, message):
            if not container:
                continue
            content = container.get("content") if isinstance(container, dict) else getattr(container, "content", None)
            if content:
                return str(content)
        content = choice.get("text") if isinstance(choice, dict) else getattr(choice, "text", None)
        return str(content or "")

    @classmethod
    def _classify_llm_capability_exception(cls, exc: Exception, capability: str) -> _LLMDiagnostic:
        text = str(exc).lower()
        capability_tokens = {
            "json": ("response_format", "json_object", "json mode"),
            "tools": ("tool_choice", "tools", "function calling", "tool call"),
            "stream": ("stream", "streaming"),
            "vision": ("image", "image_url", "vision", "multimodal", "multi-modal"),
        }
        unsupported_markers = (
            "unsupported",
            "not support",
            "not supported",
            "unknown parameter",
            "unrecognized parameter",
            "invalid parameter",
            "unexpected keyword",
            "not allowed",
        )
        has_unsupported_marker = any(marker in text for marker in unsupported_markers)
        has_capability_token = any(token in text for token in capability_tokens.get(capability, ()))
        if has_unsupported_marker and (has_capability_token or capability in text):
            return _LLMDiagnostic(
                "capability_unsupported",
                False,
                f"LLM channel does not support {capability} capability",
                "capability_unsupported",
                {"capability": capability},
            )
        return cls._classify_llm_exception(exc)

    def update(
        self,
        config_version: str,
        items: Sequence[Dict[str, str]],
        mask_token: str = "******",
        reload_now: bool = True,
        *,
        expected_watchlist: Optional[List[str]] = None,
        allow_env_only_keys: bool = False,
    ) -> Dict[str, Any]:
        """Validate and persist updates into `.env`, then reload runtime config."""
        current_version = self._manager.get_config_version()
        if current_version != config_version:
            raise ConfigConflictError(current_version=current_version)

        issues = self._collect_issues(
            items=items,
            mask_token=mask_token,
            allow_env_only_keys=allow_env_only_keys,
        )
        errors = [issue for issue in issues if issue["severity"] == "error"]
        if errors:
            raise ConfigValidationError(issues=errors)

        previous_map = self._manager.read_config_map()
        submitted_keys: Set[str] = set()
        updates: List[Tuple[str, str]] = []
        sensitive_keys: Set[str] = set()
        for item in items:
            key = item["key"].upper()
            value = item["value"]
            field_schema = get_field_definition(key, value)
            normalized_value = self._normalize_value_for_storage(value, field_schema)
            submitted_keys.add(key)
            updates.append((key, normalized_value))
            if (
                bool(field_schema.get("is_sensitive", False))
                or key in self._SERVER_MASKED_CONFIG_KEYS
                or self._is_extra_headers_key(key)
            ):
                sensitive_keys.add(key)

        warnings: List[str] = []
        reload_triggered = False

        def check_current() -> None:
            if expected_watchlist is None:
                current_version = self._manager.get_config_version()
            else:
                # An environment fallback can change while the file stays unchanged.
                current_watchlist, current_version = self.get_watchlist_snapshot()
                if current_watchlist != expected_watchlist:
                    raise ConfigConflictError(current_version=current_version)
            if current_version != config_version:
                raise ConfigConflictError(current_version=current_version)

        with self._manager.locked():
            Config.capture_bootstrap_process_env()
            updated_keys, skipped_masked_keys, new_version = self._manager.apply_updates(
                updates=updates,
                sensitive_keys=sensitive_keys,
                mask_token=mask_token,
                check_current=check_current,
            )

            if reload_now:
                try:
                    if submitted_keys == {"STOCK_LIST"}:
                        saved_list = self._manager.read_config_map().get("STOCK_LIST", "")
                        os.environ["STOCK_LIST"] = saved_list if split_stock_list(saved_list) else ""
                        config = Config.get_instance()
                        config.refresh_stock_list()
                    else:
                        Config.reset_instance(preserve_bootstrap_process_env=True)
                        self._reload_runtime_singletons()
                        setup_env(override=True)
                        config = Config.get_instance()
                    warnings.extend(config.validate())
                    reload_triggered = True
                except Exception as exc:  # pragma: no cover - defensive branch
                    logger.error("Configuration reload failed: %s", exc, exc_info=True)
                    warnings.append("Configuration updated but reload failed")

        warnings.extend(
            self._build_explainability_warnings(
                submitted_keys=submitted_keys,
                reload_now=reload_now,
            )
        )
        warnings.extend(
            self._build_bootstrap_env_override_warnings(
                updates=updates,
                skipped_masked_keys=skipped_masked_keys,
                sensitive_keys=sensitive_keys,
                mask_token=mask_token,
                reload_now=reload_now,
                reload_triggered=reload_triggered,
            )
        )
        update_map = dict(updates)
        warnings.extend(
            self._build_runtime_model_cleanup_warnings(
                previous_map=previous_map,
                updates=update_map,
            )
        )
        warnings.extend(
            self._build_hermes_unsupported_key_cleanup_warnings(
                previous_map=previous_map,
                updates=update_map,
            )
        )
        if self._runtime_scheduler is not None and submitted_keys & {
            "SCHEDULE_ENABLED",
            "SCHEDULE_TIME",
            "SCHEDULE_TIMES",
        }:
            try:
                self._runtime_scheduler.reconcile_from_config(
                    clear_enabled_override="SCHEDULE_ENABLED" in submitted_keys,
                )
            except Exception as exc:  # pragma: no cover - defensive branch
                logger.error("Runtime scheduler reconcile failed: %s", exc, exc_info=True)
                warnings.append("Configuration updated but runtime scheduler reconcile failed")

        return {
            "success": True,
            "config_version": new_version,
            "applied_count": len(updated_keys),
            "skipped_masked_count": len(skipped_masked_keys),
            "reload_triggered": reload_triggered,
            "updated_keys": updated_keys,
            "warnings": warnings,
        }

    def _build_explainability_warnings(
        self,
        *,
        submitted_keys: Set[str],
        reload_now: bool,
    ) -> List[str]:
        """Append user-facing runtime explainability warnings for key settings."""
        warnings: List[str] = []
        if not submitted_keys:
            return warnings

        current_map = self._manager.read_config_map()

        if submitted_keys & {"NEWS_MAX_AGE_DAYS", "NEWS_STRATEGY_PROFILE"}:
            raw_profile = current_map.get("NEWS_STRATEGY_PROFILE", "short")
            profile = normalize_news_strategy_profile(raw_profile)
            try:
                max_age = max(1, int(current_map.get("NEWS_MAX_AGE_DAYS", "3") or "3"))
            except (TypeError, ValueError):
                max_age = 3
            effective_days = resolve_news_window_days(
                news_max_age_days=max_age,
                news_strategy_profile=profile,
            )
            warnings.append(
                (
                    "新闻窗口已按策略计算："
                    f"NEWS_STRATEGY_PROFILE={profile}, "
                    f"NEWS_MAX_AGE_DAYS={max_age}, "
                    f"effective_days={effective_days} "
                    "(effective_days=min(profile_days, NEWS_MAX_AGE_DAYS))."
                )
            )

        if "MAX_WORKERS" in submitted_keys:
            try:
                max_workers = max(1, int(current_map.get("MAX_WORKERS", "3") or "3"))
            except (TypeError, ValueError):
                max_workers = 3
            if reload_now:
                warnings.append(
                    (
                        f"MAX_WORKERS={max_workers} 已保存。任务队列空闲时会自动应用；"
                        "若当前存在运行中任务，将在队列空闲后生效。"
                    )
                )
            else:
                warnings.append(
                    (
                        f"MAX_WORKERS={max_workers} 已写入 .env，但本次未触发运行时重载"
                        "（reload_now=false）；重载后才会应用。"
                    )
                )

        startup_only_run_keys = submitted_keys & {
            "RUN_IMMEDIATELY",
        }
        if startup_only_run_keys:
            warnings.append(
                (
                    f"{', '.join(sorted(startup_only_run_keys))} 已写入 .env。"
                    "它属于启动期单次运行配置：当前已运行的 WebUI/API 进程不会因为本次保存立即触发分析；"
                    "请重启当前进程后，在非 schedule 模式下按新值生效。"
                )
            )

        startup_only_schedule_keys = submitted_keys & {
            "SCHEDULE_RUN_IMMEDIATELY",
        }
        if startup_only_schedule_keys:
            warnings.append(
                (
                    f"{', '.join(sorted(startup_only_schedule_keys))} 已写入 .env。"
                    "这些属于启动期调度模式配置：当前已运行的 WebUI/API 进程不会因为本次保存启动、"
                    "停止或重建 scheduler；请重启当前进程，并以 schedule 模式重新启动后生效。"
                )
            )

        if "SCHEDULE_ENABLED" in submitted_keys:
            schedule_enabled = (current_map.get("SCHEDULE_ENABLED", "false") or "false").strip().lower()
            warnings.append(
                (
                    f"SCHEDULE_ENABLED={schedule_enabled} 已写入 .env。"
                    "如果当前进程是 WebUI/API/Desktop 长运行进程，runtime scheduler 会按新配置启停；"
                    "CLI schedule 模式仍按启动参数和配置运行。"
                )
            )

        if "SCHEDULE_TIMES" in submitted_keys:
            schedule_times = (current_map.get("SCHEDULE_TIMES", "") or "").strip()
            schedule_time = (current_map.get("SCHEDULE_TIME", "") or "").strip() or "18:00"
            effective = schedule_times or schedule_time
            warnings.append(
                (
                    f"SCHEDULE_TIMES={effective} 已写入 .env。"
                    "有效时间点会去重、排序；为空时继续使用 SCHEDULE_TIME。"
                    "如果当前进程存在 runtime scheduler，会按新时间重建 daily jobs。"
                )
            )

        if "SCHEDULE_TIME" in submitted_keys:
            schedule_time = (current_map.get("SCHEDULE_TIME", "") or "").strip() or "18:00"
            warnings.append(
                (
                    f"SCHEDULE_TIME={schedule_time} 已写入 .env。"
                    "如果当前进程已经以 schedule 模式运行，scheduler 会在下一轮检查中自动重建 daily job；"
                    "如果当前进程未以 schedule 模式运行，本次保存不会启动 scheduler。"
                )
            )

        startup_only_bind_keys = submitted_keys & {
            "WEBUI_HOST",
            "WEBUI_PORT",
        }
        if startup_only_bind_keys:
            warnings.append(
                (
                    f"{', '.join(sorted(startup_only_bind_keys))} 已写入 .env。"
                    "这些属于启动期监听配置：当前已运行的 WebUI/API 进程不会因为本次保存重新绑定监听地址或端口；"
                    "请重启当前进程、Docker 容器或服务管理器后生效。"
                )
            )

        return warnings

    @staticmethod
    def _build_bootstrap_env_override_warnings(
        *,
        updates: Sequence[Tuple[str, str]],
        skipped_masked_keys: Sequence[str],
        sensitive_keys: Set[str],
        mask_token: str,
        reload_now: bool,
        reload_triggered: bool = False,
    ) -> List[str]:
        """Warn when modifying keys originally injected via process/container environment."""
        skipped = set(skipped_masked_keys)
        effective_keys: List[str] = []
        pending_keys: List[str] = []
        seen: Set[str] = set()
        for raw_key, new_value in updates:
            key = raw_key.upper()
            if key in seen or key in skipped:
                continue
            if key in sensitive_keys and new_value == mask_token:
                continue
            seen.add(key)
            bootstrap_value = Config.get_bootstrap_process_env_value(key)
            if bootstrap_value is None or bootstrap_value == new_value:
                continue
            current_env_value = os.environ.get(key)
            applied_in_process = reload_triggered and (
                current_env_value == new_value
                or (
                    key == "STOCK_LIST"
                    and split_stock_list(current_env_value or "") == split_stock_list(new_value)
                )
            )
            if applied_in_process:
                effective_keys.append(key)
            else:
                pending_keys.append(key)

        warnings: List[str] = []
        if effective_keys:
            keys_text = ", ".join(effective_keys)
            warnings.append(
                (
                    f"{keys_text} 来源于进程/容器启动环境变量（如 Docker env_file 或 environment）。"
                    "本次修改已在当前进程立即生效并写入 .env，但仅执行 docker restart 后容器仍会重新注入旧环境变量并覆盖 .env；"
                    "如需持久化生效，请同步更新宿主机 .env / 容器环境变量并重建容器（docker compose up -d --force-recreate）。"
                )
            )
        if pending_keys:
            keys_text = ", ".join(pending_keys)
            status_clause = (
                "本次修改已写入 .env（未重载运行态）"
                if not reload_now
                else "本次修改已写入 .env，但当前进程运行态尚未同步更新"
            )
            warnings.append(
                (
                    f"{keys_text} 来源于进程/容器启动环境变量（如 Docker env_file 或 environment）。"
                    f"{status_clause}，且重启容器后仍会被旧环境变量覆盖；"
                    "如需持久化生效，请同步更新宿主机 .env / 容器环境变量并重建容器（docker compose up -d --force-recreate）。"
                )
            )
        return warnings

    @staticmethod
    def _build_runtime_model_cleanup_warnings(
        *,
        previous_map: Dict[str, str],
        updates: Dict[str, str],
    ) -> List[str]:
        """Explain when save payload clears stale runtime model references."""
        runtime_labels = {
            "LITELLM_MODEL": "主模型",
            "AGENT_LITELLM_MODEL": "Agent 主模型",
            "VISION_MODEL": "Vision 模型",
        }
        cleared_labels: List[str] = []
        for key, label in runtime_labels.items():
            if previous_map.get(key, "").strip() and key in updates and not updates[key].strip():
                cleared_labels.append(label)

        removed_fallbacks: List[str] = []
        if "LITELLM_FALLBACK_MODELS" in updates:
            previous_fallbacks = [
                item.strip()
                for item in previous_map.get("LITELLM_FALLBACK_MODELS", "").split(",")
                if item.strip()
            ]
            next_fallbacks = {
                item.strip()
                for item in updates["LITELLM_FALLBACK_MODELS"].split(",")
                if item.strip()
            }
            removed_fallbacks = [item for item in previous_fallbacks if item not in next_fallbacks]

        if not cleared_labels and not removed_fallbacks:
            return []

        cleaned_targets = list(cleared_labels)
        if removed_fallbacks:
            cleaned_targets.append("备选模型中的失效项")

        cleaned_text = " / ".join(cleaned_targets)
        warning = (
            f"检测到已同步清理失效的运行时模型引用：{cleaned_text}。"
            "如需恢复，请先补回对应渠道模型列表后重新选择；"
            "也可用桌面端导出备份或手动 .env 还原之前的 LLM_* / "
            "LITELLM_MODEL / AGENT_LITELLM_MODEL / VISION_MODEL / LLM_TEMPERATURE。"
        )
        return [warning]

    @staticmethod
    def _build_hermes_unsupported_key_cleanup_warnings(
        *,
        previous_map: Dict[str, str],
        updates: Dict[str, str],
    ) -> List[str]:
        """Explain when Hermes save clears unsupported Phase 3 key/header fields."""
        unsupported_labels = {
            "LLM_HERMES_API_KEYS": "LLM_HERMES_API_KEYS",
            "LLM_HERMES_EXTRA_HEADERS": "LLM_HERMES_EXTRA_HEADERS",
        }
        cleared = [
            label
            for key, label in unsupported_labels.items()
            if previous_map.get(key, "").strip() and key in updates and not updates[key].strip()
        ]
        if not cleared:
            return []

        return [
            (
                "检测到已清理 Hermes Phase 3 不支持的配置项："
                f"{', '.join(cleared)}。"
                "Hermes reserved channel 只支持单个 LLM_HERMES_API_KEY，不支持多 Key 或额外 Header；"
                "如需恢复旧值，请从 .env 备份、Git 历史或桌面端导出备份手动还原，"
                "但非空 LLM_HERMES_API_KEYS / LLM_HERMES_EXTRA_HEADERS 仍会被后端校验拒绝。"
            )
        ]

    def apply_simple_updates(
        self,
        updates: Sequence[Tuple[str, str]],
        mask_token: str = "******",
    ) -> None:
        """Apply raw key updates without validation (internal service use only)."""
        self._manager.apply_updates(
            updates=updates,
            sensitive_keys=set(),
            mask_token=mask_token,
        )

    @staticmethod
    def _parse_imported_env_content(content: str) -> List[Dict[str, str]]:
        """Parse raw `.env` text into update items without expanding app templates."""
        normalized_content = content.replace("\ufeff", "")
        if not normalized_content.strip():
            raise ConfigImportError("未识别到有效 .env 配置")

        from dotenv import dotenv_values

        parsed = dotenv_values(stream=io.StringIO(normalized_content), interpolate=False)
        updates: List[Dict[str, str]] = []
        for key, value in parsed.items():
            if key is None:
                continue
            updates.append(
                {
                    "key": str(key).upper(),
                    "value": "" if value is None else str(value),
                }
            )

        if not updates:
            raise ConfigImportError("未识别到有效 .env 配置")

        return updates

    def _collect_issues(
        self,
        items: Sequence[Dict[str, str]],
        mask_token: str,
        *,
        allow_env_only_keys: bool = False,
    ) -> List[Dict[str, Any]]:
        """Collect field-level and cross-field validation issues."""
        saved_config_map = self._manager.read_config_map()
        display_config_map = self._build_display_config_map(saved_config_map)
        runtime_config_map = self._build_runtime_display_config_map(display_config_map)
        # Validate against the post-reload effective config: setup_env(override=True)
        # overwrites os.environ for every key explicitly assigned in .env, while keys
        # absent from .env (or bare key-only lines) keep their runtime env value.
        effective_map = {
            **runtime_config_map,
            **display_config_map,
        }
        issues: List[Dict[str, Any]] = []
        updated_map: Dict[str, str] = {}
        seen_reserved_keys: Set[str] = set()

        for item in items:
            raw_key = str(item.get("key") or "")
            value = item["value"]
            if not VALID_ENV_KEY_RE.fullmatch(raw_key):
                issues.append(
                    {
                        "key": raw_key.strip() or raw_key,
                        "code": "invalid_key",
                        "message": (
                            "Configuration key must be a valid environment variable name "
                            "(letters, digits, and underscores, starting with a letter or underscore)."
                        ),
                        "severity": "error",
                        "expected": "^[A-Za-z_][A-Za-z0-9_]*$",
                        "actual": raw_key,
                    }
                )
                continue
            key = raw_key.upper()
            if key in RESERVED_RUNTIME_ENV_KEYS:
                if key not in seen_reserved_keys:
                    seen_reserved_keys.add(key)
                    issues.append(
                        {
                            "key": key,
                            "code": "reserved_runtime_key",
                            "message": (
                                f"{key} is managed by the desktop runtime and cannot be "
                                "modified via the system configuration API"
                            ),
                            "severity": "error",
                        }
                    )
                continue
            field_schema = get_field_definition(key, value)
            is_sensitive = bool(field_schema.get("is_sensitive", False))

            if (
                (is_sensitive or key in self._SERVER_MASKED_CONFIG_KEYS or self._is_extra_headers_key(key))
                and value == mask_token
                and (
                    effective_map.get(key)
                    or runtime_config_map.get(key)
                    or saved_config_map.get(key)
                    or key in self._SERVER_MASKED_CONFIG_KEYS
                    or self._is_extra_headers_key(key)
                )
            ):
                continue

            updated_map[key] = value
            effective_map[key] = value
            issues.extend(
                self._validate_value(
                    key=key,
                    value=value,
                    field_schema=field_schema,
                    allow_env_only_keys=allow_env_only_keys,
                    mask_token=mask_token,
                )
            )

        issues.extend(self._validate_cross_field(effective_map=effective_map, updated_keys=set(updated_map.keys())))
        return issues

    @classmethod
    def _is_generation_backend_status_key(cls, key: str) -> bool:
        normalized = str(key or "").strip().upper()
        return (
            normalized in cls._GENERATION_BACKEND_STATUS_EXACT_KEYS
            or normalized == "LLM_CHANNELS"
            or bool(cls._GENERATION_BACKEND_STATUS_LLM_CHANNEL_RE.fullmatch(normalized))
        )

    # Keys that decide whether ask-stock is served over LiteLLM at all.
    _AGENT_LLM_ROUTE_KEYS = ("AGENT_BACKEND", "AGENT_GENERATION_BACKEND")
    # Keys that switch regular stock analysis into Agent mode. See
    # src/core/pipeline.py, which reads config.agent_mode, config.agent_skills,
    # and config.agent_generation_backend.
    _AGENT_ANALYSIS_KEYS = ("AGENT_MODE", "AGENT_SKILLS", "AGENT_GENERATION_BACKEND")

    @classmethod
    def _update_activates_agent_path(
        cls,
        effective_map: Dict[str, str],
        updated_keys: Set[str],
    ) -> bool:
        """Whether this update turns an Agent path on that reads the LLM graph.

        There are two independent entries, and both resolve their model through
        the LLM channel graph, so both have to be validated like any other
        model-affecting change:

        - Ask-stock over LiteLLM, decided by AGENT_BACKEND /
          AGENT_GENERATION_BACKEND.
        - Regular stock analysis in Agent mode, decided by AGENT_MODE=true or by
          AGENT_SKILLS naming something other than "all" when the runtime
          auto-enable decision (:func:`can_auto_enable_agent_for_config`) would
          actually switch stock analysis into Agent mode. That path goes through
          build_agent_executor and LLMToolAdapter directly and is not governed by
          AGENT_BACKEND, so it needs its own check.

        Without this, a save that only flips one of those keys can activate a
        model dependency that is already broken: the save succeeds, the path
        switches, and the analysis then fails with no error at save time.

        Updates that do not activate these paths stay exempt from LLM checks.
        Explicit retired backend values are still rejected by field validation;
        an existing retired value does not block an unrelated partial save.
        """
        if cls._update_activates_litellm_agent(effective_map, updated_keys):
            return True
        if not any(key in updated_keys for key in cls._AGENT_ANALYSIS_KEYS):
            return False
        # Mirror the runtime parsing exactly so the gate cannot disagree with
        # what the pipeline will actually do.
        agent_mode_raw = str(effective_map.get("AGENT_MODE") or "").strip()
        if "AGENT_MODE" in updated_keys and agent_mode_raw.lower() == "true":
            return True
        skills = [
            part.strip()
            for part in str(effective_map.get("AGENT_SKILLS") or "").split(",")
            if part.strip()
        ]
        if skills and skills != ["all"]:
            from src.agent.litellm_route_resolution import can_auto_enable_agent_for_config
            from src.llm.native_resolve import scoped_env_mapping

            # Bind pending effective_map over os.environ (matching reload
            # setup_env(override=True)) BEFORE building effective_config so
            # LITELLM_CONFIG os.environ/VAR references resolve against
            # pending credentials rather than current process env alone.
            merged_env = {**os.environ, **effective_map}
            with scoped_env_mapping(merged_env):
                effective_config = GenerationBackendStatusService(
                    effective_map=effective_map
                ).build_effective_config()
                # Share runtime fallback derivation with Config._load_from_env()
                # so both multi-model channels and legacy Gemini fallbacks match.
                if (
                    not effective_config.litellm_fallback_models
                    and not str(effective_map.get("LITELLM_FALLBACK_MODELS") or "").strip()
                ):
                    effective_config.litellm_fallback_models = derive_default_litellm_fallback_models(
                        effective_config.litellm_model,
                        effective_config.llm_model_list,
                        blocks_legacy_fallback=effective_config.llm_blocks_legacy_fallback,
                        gemini_model_fallback=os.getenv(
                            "GEMINI_MODEL_FALLBACK",
                            "gemini-3.5-flash-lite",
                        ),
                    )
            effective_config.agent_generation_backend = (
                effective_map.get("AGENT_GENERATION_BACKEND") or "auto"
            ).strip().lower()
            effective_config.agent_litellm_model = (
                effective_map.get("AGENT_LITELLM_MODEL") or ""
            ).strip()
            effective_config.agent_mode = agent_mode_raw.lower() == "true"
            effective_config._agent_mode_explicit = bool(agent_mode_raw)
            if can_auto_enable_agent_for_config(effective_config, env=merged_env):
                return True
        return False

    @classmethod
    def _update_activates_litellm_agent(
        cls,
        effective_map: Dict[str, str],
        updated_keys: Set[str],
    ) -> bool:
        """Whether this update turns the LiteLLM ask-stock path on.

        Ask-stock over LiteLLM resolves its model through the LLM channel graph,
        so switching to it has to be validated like any other model-affecting
        change -- otherwise a save that only flips the backend can activate a
        model dependency that is already broken, and ask-stock stops working
        with no error at save time.

        An unchanged retired chat backend does not activate the LiteLLM path.
        Attempts to explicitly save that backend are rejected independently by
        field validation, even when this graph check is skipped.
        """
        if not any(key in updated_keys for key in cls._AGENT_LLM_ROUTE_KEYS):
            return False
        chat_backend = str(effective_map.get("AGENT_BACKEND") or "auto").strip().lower()
        if chat_backend not in {"auto", "litellm"}:
            return False
        generation_backend = str(
            effective_map.get("AGENT_GENERATION_BACKEND") or "auto"
        ).strip().lower()
        return generation_backend in {"auto", "litellm"}

    @classmethod
    def _filter_generation_backend_items(
        cls,
        items: Sequence[Dict[str, str]],
    ) -> List[Dict[str, str]]:
        filtered: List[Dict[str, str]] = []
        for item in items:
            key = str(item.get("key", "")).strip().upper()
            if not key or not cls._is_generation_backend_status_key(key):
                continue
            filtered.append({"key": key, "value": "" if item.get("value") is None else str(item.get("value"))})
        return filtered

    @classmethod
    def _filter_agent_backend_items(
        cls,
        items: Sequence[Dict[str, str]],
    ) -> List[Dict[str, str]]:
        return [
            {
                "key": str(item.get("key", "")).strip().upper(),
                "value": "" if item.get("value") is None else str(item.get("value")),
            }
            for item in items
            if (
                str(item.get("key", "")).strip().upper() in cls._AGENT_BACKEND_STATUS_EXACT_KEYS
                or cls._is_generation_backend_status_key(
                    str(item.get("key", "")).strip().upper()
                )
            )
        ]

    def _collect_generation_backend_issues(
        self,
        *,
        items: Sequence[Dict[str, str]],
        mask_token: str,
    ) -> List[Dict[str, Any]]:
        """Collect only config issues that affect generation backend status/smoke."""
        issues = self._collect_issues(
            items=self._filter_generation_backend_items(items),
            mask_token=mask_token,
        )
        effective_map = self._build_generation_backend_effective_map(
            items=items,
            mask_token=mask_token,
        )
        issues.extend(self._validate_generation_backend_litellm_runtime_source(effective_map))
        return [
            issue for issue in issues
            if self._is_generation_backend_status_key(str(issue.get("key", "")))
        ]

    @staticmethod
    def _validate_generation_backend_litellm_runtime_source(effective_map: Dict[str, str]) -> List[Dict[str, Any]]:
        """Validate explicit LiteLLM models when no route list can back them."""
        primary_backend = normalize_backend_id(
            effective_map.get("GENERATION_BACKEND"),
            default=LITELLM_BACKEND_ID,
        )
        fallback_backend = (
            LITELLM_BACKEND_ID
            if "GENERATION_FALLBACK_BACKEND" not in effective_map
            else (effective_map.get("GENERATION_FALLBACK_BACKEND") or "").strip().lower()
        )
        litellm_selected = (
            primary_backend == LITELLM_BACKEND_ID
            or (fallback_backend == LITELLM_BACKEND_ID and primary_backend != LITELLM_BACKEND_ID)
        )
        if not litellm_selected:
            return []
        if SystemConfigService._uses_litellm_yaml(effective_map):
            return []
        if SystemConfigService._collect_llm_channel_models_from_map(effective_map):
            return []
        if resolve_llm_channel_names(effective_map):
            return []

        issues: List[Dict[str, Any]] = []
        primary_model = (effective_map.get("LITELLM_MODEL") or "").strip()
        if primary_model and not SystemConfigService._has_runtime_source_for_model(primary_model, effective_map):
            issues.append(
                {
                    "key": "LITELLM_MODEL",
                    "code": "missing_runtime_source",
                    "message": (
                        "A primary model is selected, but no usable runtime source was found. "
                        "Configure a matching provider API key, LLM channel, or LiteLLM YAML route."
                    ),
                    "severity": "error",
                    "expected": "matching provider API key, enabled channel model, or YAML model",
                    "actual": primary_model,
                }
            )

        fallback_models = [
            model.strip()
            for model in (effective_map.get("LITELLM_FALLBACK_MODELS") or "").split(",")
            if model.strip()
        ]
        invalid_fallbacks = [
            model for model in fallback_models
            if not SystemConfigService._has_runtime_source_for_model(model, effective_map)
        ]
        if invalid_fallbacks:
            issues.append(
                {
                    "key": "LITELLM_FALLBACK_MODELS",
                    "code": "missing_runtime_source",
                    "message": (
                        "Some fallback models do not have a matching provider API key, "
                        "enabled channel, or LiteLLM YAML route."
                    ),
                    "severity": "error",
                    "expected": "matching provider API key, enabled channel model, or YAML model",
                    "actual": ", ".join(invalid_fallbacks[:3]),
                }
            )
        return issues

    def _collect_generation_backend_issues_from_map(
        self,
        effective_map: Dict[str, str],
    ) -> List[Dict[str, Any]]:
        items = [
            {"key": key, "value": value}
            for key, value in effective_map.items()
            if self._is_generation_backend_status_key(key)
        ]
        return self._collect_generation_backend_issues(items=items, mask_token="******")

    @staticmethod
    def _validate_value(
        key: str,
        value: str,
        field_schema: Dict[str, Any],
        *,
        allow_env_only_keys: bool = False,
        mask_token: str = "******",
    ) -> List[Dict[str, Any]]:
        """Validate a single field value against schema metadata."""
        issues: List[Dict[str, Any]] = []
        data_type = field_schema.get("data_type", "string")
        validation = field_schema.get("validation", {}) or {}
        is_required = field_schema.get("is_required", False)

        if key == "LLM_TRANSPORT_MODE":
            if not allow_env_only_keys:
                return [{
                    "key": key,
                    "code": "env_only_key",
                    "message": (
                        "LLM_TRANSPORT_MODE is deprecated and ignored (native HTTPX transport "
                        "is always used) and cannot be edited via the structured settings API."
                    ),
                    "severity": "error",
                    "expected": "deprecated setting",
                    "actual": value,
                }]
            return issues

        if key == "AGENT_BACKEND" and value.strip().lower() == "codex_app_server":
            from src.config import AGENT_BACKEND_REMOVED_MESSAGE

            return [{
                "key": key, "code": "backend_removed", "message": AGENT_BACKEND_REMOVED_MESSAGE,
                "severity": "error", "expected": "auto or litellm", "actual": value,
            }]

        # Empty values are valid for non-required fields (skip type validation)
        if not value.strip() and not is_required:
            return issues

        if SystemConfigService._LLM_EXTRA_HEADERS_KEY_RE.fullmatch(key):
            if value == mask_token:
                return issues
            extra_headers_error = SystemConfigService._validate_extra_headers_json_string(value)
            if extra_headers_error:
                return [{
                    "key": key,
                    "code": "invalid_extra_headers",
                    "message": extra_headers_error,
                    "severity": "error",
                    "expected": 'JSON object of string headers (e.g. {"X-Tenant":"team-a"})',
                    "actual": "[REDACTED]",
                }]

        if ("\n" in value or "\r" in value) and data_type != "json":
            issues.append(
                {
                    "key": key,
                    "code": "invalid_value",
                    "message": "Value cannot contain newline characters",
                    "severity": "error",
                    "expected": "single-line value",
                    "actual": "contains newline",
                }
            )
            return issues

        if data_type == "integer":
            try:
                numeric = int(value)
            except ValueError:
                return [
                    {
                        "key": key,
                        "code": "invalid_type",
                        "message": "Value must be an integer",
                        "severity": "error",
                        "expected": "integer",
                        "actual": value,
                    }
                ]
            issues.extend(SystemConfigService._validate_numeric_range(key, numeric, validation))

        elif data_type == "number":
            try:
                numeric = float(value)
            except ValueError:
                return [
                    {
                        "key": key,
                        "code": "invalid_type",
                        "message": "Value must be a number",
                        "severity": "error",
                        "expected": "number",
                        "actual": value,
                    }
                ]
            issues.extend(SystemConfigService._validate_numeric_range(key, numeric, validation))

        elif data_type == "boolean":
            if value.strip().lower() not in {"true", "false"}:
                issues.append(
                    {
                        "key": key,
                        "code": "invalid_type",
                        "message": "Value must be true or false",
                        "severity": "error",
                        "expected": "true|false",
                        "actual": value,
                    }
                )

        elif data_type == "time":
            pattern = validation.get("pattern") or r"^([01]\d|2[0-3]):[0-5]\d$"
            if not re.match(pattern, value.strip()):
                issues.append(
                    {
                        "key": key,
                        "code": "invalid_format",
                        "message": "Value must be in HH:MM format",
                        "severity": "error",
                        "expected": "HH:MM",
                        "actual": value,
                    }
                )

        elif data_type == "json":
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                issues.append(
                    {
                        "key": key,
                        "code": "invalid_json",
                        "message": "Value must be valid JSON",
                        "severity": "error",
                        "expected": "valid JSON",
                        "actual": value[:120],
                    }
                )
            else:
                if key == "AGENT_EVENT_ALERT_RULES_JSON":
                    try:
                        from src.agent.events import parse_event_alert_rules, validate_event_alert_rule

                        rule_index = 0
                        for rule_index, rule in enumerate(parse_event_alert_rules(parsed), start=1):
                            validate_event_alert_rule(rule)
                    except ValueError as exc:
                        issues.append(
                            {
                                "key": key,
                                "code": "invalid_event_rule",
                                "message": f"Rule validation failed: {exc}",
                                "severity": "error",
                                "expected": "supported EventMonitor rule fields and enum values",
                                "actual": f"rule #{rule_index or 1}",
                            }
                        )

        elif validation.get("pattern"):
            pattern = validation["pattern"]
            if not re.match(pattern, value.strip()):
                issues.append(
                    {
                        "key": key,
                        "code": "invalid_format",
                        "message": "Value does not match the required format",
                        "severity": "error",
                        "expected": pattern,
                        "actual": value,
                    }
                )

        if validation.get("timezone") and value:
            try:
                validate_notification_timezone(value)
            except ValueError as exc:
                issues.append(
                    {
                        "key": key,
                        "code": "invalid_timezone",
                        "message": str(exc),
                        "severity": "error",
                        "expected": "valid IANA timezone or empty",
                        "actual": value,
                    }
                )

        if "enum" in validation and value and value not in validation["enum"]:
            issues.append(
                {
                    "key": key,
                    "code": "invalid_enum",
                    "message": "Value is not in allowed options",
                    "severity": "error",
                    "expected": ",".join(validation["enum"]),
                    "actual": value,
                }
            )

        if "allowed_values" in validation and value:
            delimiter = validation.get("delimiter")
            raw_values = value.split(delimiter) if delimiter else [value]
            allowed_values = {str(item).strip().lower() for item in validation["allowed_values"]}
            invalid_values = []
            seen_invalid = set()
            for raw_item in raw_values:
                item = raw_item.strip().lower()
                if not item:
                    continue
                if item not in allowed_values and item not in seen_invalid:
                    invalid_values.append(item)
                    seen_invalid.add(item)
            if invalid_values:
                issues.append(
                    {
                        "key": key,
                        "code": "invalid_allowed_value",
                        "message": "Value contains unsupported item(s)",
                        "severity": "error",
                        "expected": ",".join(str(item) for item in validation["allowed_values"]),
                        "actual": ", ".join(invalid_values),
                    }
                )

        if validation.get("item_type") == "url":
            delimiter = validation.get("delimiter", ",")
            values = [item.strip() for item in value.split(delimiter)] if validation.get("multi_value") else [value.strip()]
            allowed_schemes = tuple(validation.get("allowed_schemes", ["http", "https"]))
            invalid_values = [
                item for item in values
                if item and not SystemConfigService._is_valid_url(item, allowed_schemes=allowed_schemes)
            ]
            if invalid_values:
                issues.append(
                    {
                        "key": key,
                        "code": "invalid_url",
                        "message": "Value must contain valid URLs with scheme and host",
                        "severity": "error",
                        "expected": ",".join(allowed_schemes) + " URL(s)",
                        "actual": ", ".join(invalid_values[:3]),
                    }
                )

        if key == "NTFY_URL" and value.strip():
            allowed_schemes = tuple(validation.get("allowed_schemes", ["http", "https"]))
            if SystemConfigService._is_valid_url(value.strip(), allowed_schemes=allowed_schemes):
                ntfy_server_url, ntfy_topic = resolve_ntfy_endpoint(value)
                if not ntfy_server_url or not ntfy_topic:
                    issues.append(
                        {
                            "key": key,
                            "code": "invalid_ntfy_url",
                            "message": "NTFY_URL must include a topic path, e.g. https://ntfy.sh/my-topic",
                            "severity": "error",
                            "expected": "ntfy publish endpoint with topic path",
                            "actual": value,
                        }
                    )

        if key == "GOTIFY_URL" and value.strip():
            allowed_schemes = tuple(validation.get("allowed_schemes", ["http", "https"]))
            if SystemConfigService._is_valid_url(value.strip(), allowed_schemes=allowed_schemes):
                gotify_endpoint = resolve_gotify_message_endpoint(value)
                if not gotify_endpoint:
                    issues.append(
                        {
                            "key": key,
                            "code": "invalid_gotify_url",
                            "message": "GOTIFY_URL must be a Gotify server base URL and must not include /message",
                            "severity": "error",
                            "expected": "Gotify server base URL, e.g. https://gotify.example",
                            "actual": value,
                        }
                    )

        return issues

    @staticmethod
    def _normalize_value_for_storage(value: str, field_schema: Dict[str, Any]) -> str:
        """Normalize submitted values before persisting to the single-line .env file."""
        if field_schema.get("data_type", "string") != "json":
            return value

        if not value.strip():
            return value

        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return value

        return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _validate_numeric_range(key: str, numeric_value: float, validation: Dict[str, Any]) -> List[Dict[str, Any]]:
        issues: List[Dict[str, Any]] = []
        min_value = validation.get("min")
        max_value = validation.get("max")

        if min_value is not None and numeric_value < min_value:
            issues.append(
                {
                    "key": key,
                    "code": "out_of_range",
                    "message": "Value is lower than minimum",
                    "severity": "error",
                    "expected": f">={min_value}",
                    "actual": str(numeric_value),
                }
            )
        if max_value is not None and numeric_value > max_value:
            issues.append(
                {
                    "key": key,
                    "code": "out_of_range",
                    "message": "Value is greater than maximum",
                    "severity": "error",
                    "expected": f"<={max_value}",
                    "actual": str(numeric_value),
                }
            )
        return issues

    @staticmethod
    def _is_valid_url(value: str, allowed_schemes: Tuple[str, ...]) -> bool:
        """Return True when *value* looks like a valid absolute URL."""
        parsed = urlparse(value)
        return parsed.scheme in allowed_schemes and bool(parsed.netloc)

    @staticmethod
    def _canonical_ipv4_numeric_host(host: str) -> Optional[str]:
        """Return canonical IPv4 for libc-style numeric host aliases."""
        import socket

        candidate = (host or "").lower()
        if not candidate or ":" in candidate:
            return None

        try:
            return socket.inet_ntoa(socket.inet_aton(candidate))
        except (OSError, ValueError):
            return None

    @staticmethod
    def _is_noncanonical_ipv4_numeric_host(host: str) -> bool:
        canonical = SystemConfigService._canonical_ipv4_numeric_host(host)
        return canonical is not None and host.lower() != canonical

    @staticmethod
    def _normalize_hostname_for_security(host: str) -> Optional[str]:
        """Return a normalized ASCII host for URL safety checks."""
        import unicodedata

        candidate = (host or "").strip().lower().rstrip(".")
        if not candidate:
            return None
        if ":" in candidate:
            return candidate
        try:
            normalized = unicodedata.normalize("NFKC", candidate)
            ascii_host = normalized.encode("idna").decode("ascii").lower().rstrip(".")
        except UnicodeError:
            return None
        return ascii_host or None

    @staticmethod
    def _is_valid_llm_base_url(value: str, allowed_schemes: Tuple[str, ...] = ("http", "https")) -> bool:
        """Return True when an LLM base URL is safe to parse consistently."""
        if not value:
            return False
        if any(char == "\\" or char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
            return False

        try:
            parsed = urlparse(value)
            host = parsed.hostname
            _ = parsed.port
        except ValueError:
            return False

        if parsed.scheme not in allowed_schemes or not parsed.netloc or not host:
            return False
        if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
            return False
        if SystemConfigService._is_noncanonical_ipv4_numeric_host(host):
            return False

        return True

    @staticmethod
    def _split_csv(value: str) -> List[str]:
        return [item.strip() for item in (value or "").split(",") if item.strip()]

    def _build_notification_test_effective_map(
        self,
        *,
        items: Sequence[Dict[str, str]],
        mask_token: str,
    ) -> Dict[str, str]:
        """Merge saved/runtime config with unsaved notification test items."""
        allowed_keys = set(self._NOTIFICATION_TEST_KEY_MAP)
        effective = {
            key: value
            for key, value in self._build_display_config_map(self._manager.read_config_map()).items()
            if key in allowed_keys
        }

        for raw_key, raw_value in os.environ.items():
            key = str(raw_key).upper()
            if key in allowed_keys:
                effective[key] = "" if raw_value is None else str(raw_value)

        for item in items:
            key = str(item.get("key", "")).strip().upper()
            if key not in allowed_keys:
                continue
            value = "" if item.get("value") is None else str(item.get("value"))
            if value == mask_token:
                continue
            effective[key] = value

        return effective

    def _get_missing_notification_test_keys(
        self,
        channel: str,
        effective_map: Dict[str, str],
    ) -> List[str]:
        """Return missing keys for a channel, honoring alternative key groups."""
        groups = self._NOTIFICATION_REQUIRED_KEY_GROUPS.get(channel, ())
        if not groups:
            return []

        missing_by_group: List[List[str]] = []
        for group in groups:
            missing = [key for key in group if not (effective_map.get(key) or "").strip()]
            if not missing:
                return []
            missing_by_group.append(missing)

        if not missing_by_group:
            return []
        ranked_groups = []
        for group, missing in zip(groups, missing_by_group):
            present_count = len(group) - len(missing)
            ranked_groups.append((len(missing), -present_count, missing))
        ranked_groups.sort(key=lambda item: (item[0], item[1]))
        return ranked_groups[0][2]

    @staticmethod
    def _get_invalid_notification_test_config_message(
        channel: str,
        effective_map: Dict[str, str],
    ) -> Optional[str]:
        if channel == "ntfy":
            ntfy_url = (effective_map.get("NTFY_URL") or "").strip()
            if not ntfy_url:
                return None
            ntfy_server_url, ntfy_topic = resolve_ntfy_endpoint(ntfy_url)
            if ntfy_server_url and ntfy_topic:
                return None
            return "NTFY_URL 必须包含 topic path，例如 https://ntfy.sh/my-topic。"
        if channel == "gotify":
            gotify_url = (effective_map.get("GOTIFY_URL") or "").strip()
            if not gotify_url:
                return None
            if resolve_gotify_message_endpoint(gotify_url):
                return None
            return "GOTIFY_URL 必须是 Gotify server base URL，不包含 /message。"
        return None

    def _build_notification_test_config(self, effective_map: Dict[str, str]) -> Config:
        """Build an isolated Config instance for notification testing."""
        kwargs: Dict[str, Any] = {"stock_list": []}
        for key, (attr, value_type) in self._NOTIFICATION_TEST_KEY_MAP.items():
            if key not in effective_map:
                continue
            if key == "DISCORD_CHANNEL_ID" and (effective_map.get("DISCORD_MAIN_CHANNEL_ID") or "").strip():
                continue
            raw_value = effective_map.get(key, "")
            kwargs[attr] = self._parse_notification_test_value(key, raw_value, value_type)
        return Config(**kwargs)

    def _parse_notification_test_value(self, key: str, value: str, value_type: str) -> Any:
        if value_type == "csv":
            return self._split_csv(value)
        if value_type == "bool":
            return parse_env_bool(value, default=True)
        if value_type == "int":
            defaults = {
                "WECHAT_MAX_BYTES": 4000,
                "FEISHU_MAX_BYTES": 20000,
                "DISCORD_MAX_WORDS": 2000,
            }
            return parse_env_int(value, defaults.get(key, 0), field_name=key, minimum=1)
        stripped = (value or "").strip()
        return stripped or None

    def _dispatch_notification_test(
        self,
        *,
        channel: str,
        config: Config,
        effective_map: Dict[str, str],
        title: str,
        content: str,
        timeout_seconds: float,
    ) -> Dict[str, Any]:
        from src.notification_sender import (
            AstrbotSender,
            CustomWebhookSender,
            DiscordSender,
            EmailSender,
            FeishuSender,
            GotifySender,
            NtfySender,
            PushoverSender,
            PushplusSender,
            Serverchan3Sender,
            SlackSender,
            TelegramSender,
            WechatSender,
            WecomAibotSender,
            DingtalkSender,
        )

        started_at = time.perf_counter()
        target = self._resolve_notification_test_target(channel, effective_map)
        titled_content = self._build_notification_test_content(title, content)

        if channel == "custom":
            attempts = CustomWebhookSender(config).test_custom_webhooks(
                titled_content,
                timeout_seconds=timeout_seconds,
            )
            latency_ms = int((time.perf_counter() - started_at) * 1000)
            success_count = sum(1 for attempt in attempts if bool(attempt.get("success")))
            total_count = len(attempts)
            success = success_count > 0
            if success_count == total_count and total_count > 0:
                message = f"自定义 Webhook 通知测试成功（{success_count}/{total_count}）"
            elif success_count > 0:
                message = f"自定义 Webhook 通知测试部分成功（{success_count}/{total_count}）"
            else:
                message = f"自定义 Webhook 通知测试失败（{success_count}/{total_count}）"
            return self._build_notification_test_result(
                success=success,
                message=message,
                error_code=None if success else "send_failed",
                stage="notification_send",
                retryable=any(bool(attempt.get("retryable")) for attempt in attempts),
                latency_ms=latency_ms,
                attempts=attempts,
            )

        if channel == "wecom_aibot":
            return self._dispatch_wecom_aibot_test(
                config=config,
                sender_cls=WecomAibotSender,
                content=titled_content,
                target=target,
                timeout_seconds=timeout_seconds,
                started_at=started_at,
            )

        dispatch = {
            "wechat": lambda: WechatSender(config).send_to_wechat(titled_content, timeout_seconds=timeout_seconds),
            "dingtalk": lambda: DingtalkSender(config).send_to_dingtalk(titled_content, title="Test Message", timeout_seconds=timeout_seconds),
            "feishu": lambda: FeishuSender(config).send_to_feishu(titled_content, timeout_seconds=timeout_seconds),
            "telegram": lambda: TelegramSender(config).send_to_telegram(titled_content, timeout_seconds=timeout_seconds),
            "email": lambda: EmailSender(config).send_to_email(content, subject=title, timeout_seconds=timeout_seconds),
            "pushover": lambda: PushoverSender(config).send_to_pushover(content, title=title, timeout_seconds=timeout_seconds),
            "ntfy": lambda: NtfySender(config).send_to_ntfy(content, title=title, timeout_seconds=timeout_seconds),
            "gotify": lambda: GotifySender(config).send_to_gotify(content, title=title, timeout_seconds=timeout_seconds),
            "pushplus": lambda: PushplusSender(config).send_to_pushplus(content, title=title, timeout_seconds=timeout_seconds),
            "serverchan3": lambda: Serverchan3Sender(config).send_to_serverchan3(content, title=title, timeout_seconds=timeout_seconds),
            "discord": lambda: DiscordSender(config).send_to_discord(titled_content, timeout_seconds=timeout_seconds),
            "slack": lambda: SlackSender(config).send_to_slack(titled_content, timeout_seconds=timeout_seconds),
            "astrbot": lambda: AstrbotSender(config).send_to_astrbot(titled_content, timeout_seconds=timeout_seconds),
        }

        ok = bool(dispatch[channel]())
        latency_ms = int((time.perf_counter() - started_at) * 1000)
        attempt = {
            "channel": channel,
            "success": ok,
            "message": "通知测试发送成功" if ok else "通知测试发送失败",
            "target": target,
            "error_code": None if ok else "send_failed",
            "stage": "notification_send",
            "retryable": False,
            "latency_ms": latency_ms,
        }
        return self._build_notification_test_result(
            success=ok,
            message=f"{channel} 通知测试成功" if ok else f"{channel} 通知测试失败",
            error_code=None if ok else "send_failed",
            stage="notification_send",
            retryable=False,
            latency_ms=latency_ms,
            attempts=[attempt],
        )

    def _dispatch_wecom_aibot_test(
        self,
        *,
        config: Config,
        sender_cls: Any,
        content: str,
        target: str,
        timeout_seconds: float,
        started_at: float,
    ) -> Dict[str, Any]:
        """Test WeCom AI Bot push strictly via the active in-process singleton.

        WeCom AI Bot allows only one live WebSocket connection per Bot ID across
        all processes/containers. Opening a temporary client here would kick off
        an active conversation client running in another process and steal inbound
        text callbacks before immediately stopping. Therefore this test reuses
        only the running in-process singleton with matching credentials and
        enforces the caller's ``timeout_seconds`` budget end-to-end.
        """
        import bot.platforms.wecom_aibot as wecom_mod
        from src.services.runtime_scheduler import is_runtime_scheduler_child_process

        def _fail(message: str, *, error_code: str, stage: str = "connection_check") -> Dict[str, Any]:
            latency_ms = int((time.perf_counter() - started_at) * 1000)
            attempt = {
                "channel": "wecom_aibot",
                "success": False,
                "message": message,
                "target": target,
                "error_code": error_code,
                "stage": stage,
                "retryable": False,
                "latency_ms": latency_ms,
            }
            return self._build_notification_test_result(
                success=False,
                message=message,
                error_code=error_code,
                stage=stage,
                retryable=False,
                latency_ms=latency_ms,
                attempts=[attempt],
            )

        if is_runtime_scheduler_child_process():
            return _fail(
                "当前为调度子进程，未持有企微智能机器人长连接；为避免踢掉父进程会话连接，已拒绝在子进程中测试推送。",
                error_code="connection_not_owned",
            )

        if not getattr(wecom_mod, "WECOM_AIBOT_SDK_AVAILABLE", False):
            return _fail(
                "未安装 wecom-aibot-python-sdk，无法测试企微智能机器人通知。",
                error_code="sdk_unavailable",
            )

        existing = wecom_mod.get_running_wecom_aibot_client()
        if existing is None:
            return _fail(
                "当前进程未运行企微智能机器人长连接客户端；同一 Bot ID 仅允许单条长连接，测试通知不会新建临时连接以免挤掉其他进程中的会话连接，请先启用 WECOM_AIBOT_ENABLED 并启动当前服务长连接后重试。",
                error_code="client_not_running",
            )

        if (
            getattr(existing, "_bot_id", None) != config.wecom_aibot_bot_id
            or getattr(existing, "_secret", None) != config.wecom_aibot_secret
        ):
            return _fail(
                "当前运行中的企微智能机器人长连接凭据与测试提交的 WECOM_AIBOT_BOT_ID / WECOM_AIBOT_SECRET 不一致；为避免同一 Bot ID 建立重复连接挤掉现有会话客户端，请先保存配置并重启当前服务长连接后再测试。",
                error_code="credential_mismatch",
            )

        config.wecom_aibot_enabled = True
        config.wecom_aibot_push_enabled = True
        sender = sender_cls(config)
        ok = bool(
            sender.send_to_wecom_aibot_chat(
                content,
                timeout_seconds=timeout_seconds,
                allow_lazy_start=False,
            )
        )
        latency_ms = int((time.perf_counter() - started_at) * 1000)
        attempt = {
            "channel": "wecom_aibot",
            "success": ok,
            "message": "通知测试发送成功" if ok else "通知测试发送失败",
            "target": target,
            "error_code": None if ok else "send_failed",
            "stage": "notification_send",
            "retryable": False,
            "latency_ms": latency_ms,
        }
        return self._build_notification_test_result(
            success=ok,
            message="wecom_aibot 通知测试成功" if ok else "wecom_aibot 通知测试失败",
            error_code=None if ok else "send_failed",
            stage="notification_send",
            retryable=False,
            latency_ms=latency_ms,
            attempts=[attempt],
        )

    @staticmethod
    def _build_notification_test_content(title: str, content: str) -> str:
        title = title.strip()
        content = content.strip()
        return f"{title}\n\n{content}" if title else content

    def _resolve_notification_test_target(self, channel: str, effective_map: Dict[str, str]) -> str:
        for key in self._NOTIFICATION_TEST_TARGET_KEYS.get(channel, ()):
            raw_value = (effective_map.get(key) or "").strip()
            if not raw_value:
                continue
            if key == "CUSTOM_WEBHOOK_URLS":
                first_url = self._split_csv(raw_value)[0] if self._split_csv(raw_value) else ""
                return self._mask_notification_target(first_url, source_key=key)
            return self._mask_notification_target(raw_value, source_key=key)
        return channel

    @classmethod
    def _build_notification_test_result(
        cls,
        *,
        success: bool,
        message: str,
        error_code: Optional[str],
        stage: Optional[str],
        retryable: bool,
        latency_ms: Optional[int],
        attempts: Sequence[Dict[str, Any]],
    ) -> Dict[str, Any]:
        sanitized_attempts = [cls._sanitize_notification_attempt(attempt) for attempt in attempts]
        return {
            "success": success,
            "message": cls._sanitize_notification_text(message),
            "error_code": error_code,
            "stage": stage,
            "retryable": retryable,
            "latency_ms": latency_ms,
            "attempts": sanitized_attempts,
        }

    @classmethod
    def _sanitize_notification_attempt(cls, attempt: Dict[str, Any]) -> Dict[str, Any]:
        sanitized = dict(attempt)
        if "message" in sanitized:
            sanitized["message"] = cls._sanitize_notification_text(sanitized["message"])
        if "target" in sanitized:
            sanitized["target"] = cls._mask_notification_target(str(sanitized.get("target") or ""))
        return sanitized

    @classmethod
    def _sanitize_notification_text(cls, text: Any) -> str:
        sanitized = cls._sanitize_llm_error_text(text)
        if not sanitized:
            return ""
        sanitized = redact_quoted_credentials(sanitized)
        sanitized = re.sub(
            r"(?i)(bearer\s+)(?:\"[^\"]*\"|'[^']*'|[a-z0-9._\-:+/=]+)",
            r"\1[REDACTED]",
            sanitized,
        )
        sanitized = redact_unquoted_credentials(sanitized)
        sanitized = re.sub(
            r"https?://[^\s\"'\\<>\)\],;]+",
            lambda match: cls._mask_notification_target(match.group(0)),
            sanitized,
        )
        return sanitized[:300]

    @staticmethod
    def _mask_notification_target(target: str, *, source_key: Optional[str] = None) -> str:
        value = (target or "").strip()
        if not value:
            return ""
        source_key_upper = (source_key or "").upper()
        sensitive_source = any(
            marker in source_key_upper
            for marker in ("TOKEN", "PASSWORD", "SECRET", "SENDKEY", "USER_KEY", "API_KEY")
        )
        try:
            parsed = urlparse(value)
        except ValueError:
            if re.match(r"(?i)^https?://", value):
                return "[REDACTED_URL]"
            return "***"
        if not parsed.scheme or not parsed.netloc:
            if sensitive_source:
                return "***"
            if len(value) > 10:
                return f"{value[:3]}***{value[-2:]}"
            return value

        safe_netloc = parsed.netloc.rsplit("@", 1)[-1]
        safe_segments: List[str] = []
        path_segments = parsed.path.split("/")
        last_non_empty_index = next(
            (index for index in range(len(path_segments) - 1, -1, -1) if path_segments[index]),
            -1,
        )
        for index, segment in enumerate(path_segments):
            if not segment:
                safe_segments.append(segment)
                continue
            lower = segment.lower()
            looks_secret = (
                (source_key_upper == "NTFY_URL" and index == last_non_empty_index)
                or
                len(segment) >= 16
                or lower.startswith("bot")
                or "token" in lower
                or "sendkey" in lower
                or "secret" in lower
                or re.search(r"[a-zA-Z].*\d|\d.*[a-zA-Z]", segment) is not None and len(segment) >= 10
            )
            if looks_secret:
                safe_segments.append("***")
            else:
                safe_segments.append(segment)

        query = ""
        if parsed.query:
            query = "&".join(
                f"{part.split('=', 1)[0]}=***" if "=" in part else "***"
                for part in parsed.query.split("&")
                if part
            )
        return urlunparse(parsed._replace(netloc=safe_netloc, path="/".join(safe_segments), query=query, fragment=""))

    @staticmethod
    def _classify_notification_exception(exc: Exception) -> Tuple[str, bool]:
        if isinstance(exc, requests.exceptions.Timeout):
            return "timeout", True
        if isinstance(exc, requests.exceptions.ConnectionError):
            return "network_error", True
        if isinstance(exc, requests.exceptions.RequestException):
            return "network_error", True
        return "unexpected_error", False

    @staticmethod
    def _setup_check(
        key: str,
        title: Tuple[str, str],
        category: str,
        required: bool,
        status: str,
        message: Tuple[str, str],
        next_step: Optional[Tuple[str, str]] = None,
    ) -> Dict[str, Any]:
        """Build one setup check; texts are (zh, en) pairs, kept as zh fields plus *_en fields."""
        return {
            "key": key,
            "title": title[0],
            "title_en": title[1],
            "category": category,
            "required": required,
            "status": status,
            "message": message[0],
            "message_en": message[1],
            "next_step": next_step[0] if next_step else None,
            "next_step_en": next_step[1] if next_step else None,
        }

    @staticmethod
    def _is_setup_relevant_env_key(key: str) -> bool:
        if key in {
            "BEDROCK_USE_AWS_CREDENTIALS",
            "AWS_REGION",
            "AWS_DEFAULT_REGION",
            "AWS_BEARER_TOKEN_BEDROCK",
            "STOCK_LIST",
            "DATABASE_PATH",
            "LITELLM_CONFIG",
            "LITELLM_MODEL",
            "LITELLM_FALLBACK_MODELS",
            "AGENT_LITELLM_MODEL",
            "VISION_MODEL",
            "OPENAI_BASE_URL",
            "OLLAMA_API_BASE",
            "AZURE_USE_DEFAULT_CREDENTIAL",
            "AZURE_API_BASE",
            "AZURE_OPENAI_ENDPOINT",
            "AZURE_AI_API_BASE",
            "FEISHU_STREAM_ENABLED",
        }:
            return True
        prefixes = (
            "LLM_",
            "GEMINI_",
            "OPENAI_",
            "ANTHROPIC_",
            "DEEPSEEK_",
            "OLLAMA_",
            "FEISHU_",
            "TELEGRAM_",
            "EMAIL_",
            "DISCORD_",
            "SLACK_",
            "DINGTALK_",
            "WECHAT_",
            "PUSHOVER_",
            "NTFY_",
            "GOTIFY_",
            "PUSHPLUS_",
            "SERVERCHAN",
            "CUSTOM_WEBHOOK",
            "WECOM_",
            "ASTRBOT_",
        )
        return key.startswith(prefixes) or key.endswith("_API_KEY") or key.endswith("_API_KEYS")

    def _build_setup_effective_config_map(self) -> Dict[str, str]:
        """Combine saved `.env` values with injected runtime env values for status checks."""
        saved_map = self._build_display_config_map(self._manager.read_config_map())
        effective_map = dict(saved_map)
        registered_keys = {key.upper() for key in get_registered_field_keys()}

        for raw_key, raw_value in os.environ.items():
            key = str(raw_key).upper()
            value = "" if raw_value is None else str(raw_value)
            if key in registered_keys or self._is_setup_relevant_env_key(key):
                effective_map[key] = value

        return self._build_display_config_map(effective_map)

    def _build_generation_backend_base_map(self) -> Dict[str, str]:
        """Build generation backend status config with saved values taking precedence."""
        saved_map = self._build_display_config_map(self._manager.read_config_map())
        effective_map = dict(saved_map)
        registered_keys = {key.upper() for key in get_registered_field_keys()}

        for raw_key, raw_value in os.environ.items():
            key = str(raw_key).upper()
            if key in effective_map:
                continue
            value = "" if raw_value is None else str(raw_value)
            if key in registered_keys or self._is_setup_relevant_env_key(key):
                effective_map[key] = value

        return self._build_display_config_map(effective_map)

    def _build_generation_backend_effective_map(
        self,
        *,
        items: Sequence[Dict[str, str]],
        mask_token: str,
    ) -> Dict[str, str]:
        """Merge saved/runtime config with unsaved status/smoke preview items."""
        effective_map = self._build_generation_backend_base_map()
        for item in self._filter_generation_backend_items(items):
            key = str(item.get("key", "")).strip().upper()
            if not key:
                continue
            value = "" if item.get("value") is None else str(item.get("value"))
            field_schema = get_field_definition(key, value)
            if value == mask_token and (field_schema.get("is_sensitive") or key in self._SERVER_MASKED_CONFIG_KEYS):
                continue
            # A draft may turn IAM off but cannot authorize use of a host role.
            if key == "BEDROCK_USE_AWS_CREDENTIALS" and not parse_env_bool(effective_map.get(key), default=False):
                continue
            effective_map[key] = value

        return self._build_display_config_map(effective_map)

    def _build_agent_backend_effective_map(
        self,
        *,
        items: Sequence[Dict[str, str]],
        mask_token: str,
    ) -> Dict[str, str]:
        """Overlay Agent backend draft fields on the runtime-effective config."""
        effective_map = self._build_setup_effective_config_map()
        runtime_config = Config.get_instance()
        effective_map.update(
            {
                "AGENT_BACKEND": runtime_config.agent_backend,
                "AGENT_GENERATION_BACKEND": runtime_config.agent_generation_backend,
                "AGENT_LITELLM_MODEL": runtime_config.agent_litellm_model,
                "AGENT_ARCH": runtime_config.agent_arch,
                "AGENT_ORCHESTRATOR_TIMEOUT_S": str(
                    runtime_config.agent_orchestrator_timeout_s
                ),
            }
        )
        if runtime_config._agent_mode_explicit:
            effective_map["AGENT_MODE"] = "true" if runtime_config.agent_mode else "false"
        else:
            effective_map.pop("AGENT_MODE", None)
        saved_map = self._build_display_config_map(self._manager.read_config_map())
        for item in self._filter_agent_backend_items(items):
            key = item["key"]
            value = item["value"]
            field_schema = get_field_definition(key, value)
            if bool(field_schema.get("is_sensitive", False)) and value == mask_token and key in saved_map:
                continue
            effective_map[key] = value
        return self._build_display_config_map(effective_map)

    @staticmethod
    def _has_any_config_value(effective_map: Dict[str, str], keys: Sequence[str]) -> bool:
        return any((effective_map.get(key) or "").strip() for key in keys)

    @staticmethod
    def _has_valid_ntfy_endpoint(effective_map: Dict[str, str]) -> bool:
        ntfy_server_url, ntfy_topic = resolve_ntfy_endpoint(effective_map.get("NTFY_URL"))
        return bool(ntfy_server_url and ntfy_topic)

    @staticmethod
    def _has_valid_gotify_config(effective_map: Dict[str, str]) -> bool:
        return bool(
            resolve_gotify_message_endpoint(effective_map.get("GOTIFY_URL"))
            and (effective_map.get("GOTIFY_TOKEN") or "").strip()
        )

    @classmethod
    def _anspire_legacy_llm_enabled(cls, effective_map: Dict[str, str]) -> bool:
        if not parse_env_bool(effective_map.get("ANSPIRE_LLM_ENABLED"), default=True):
            return False
        for name in cls._split_csv(resolve_llm_channel_names(effective_map)):
            if name.strip().lower() != "anspire":
                continue
            enabled_raw = effective_map.get("LLM_ANSPIRE_ENABLED")
            if not (enabled_raw or "").strip():
                enabled_raw = effective_map.get("ANSPIRE_LLM_ENABLED")
            return parse_env_bool(enabled_raw, default=True)
        return True

    @classmethod
    def _provider_has_setup_credentials(cls, provider: str, effective_map: Dict[str, str]) -> bool:
        normalized = canonicalize_llm_channel_protocol(provider)
        if normalized in {"bedrock", "bedrock_mantle"}:
            return cls._has_any_config_value(effective_map, ("AWS_REGION", "AWS_DEFAULT_REGION")) and (
                cls._has_any_config_value(effective_map, ("AWS_BEARER_TOKEN_BEDROCK",))
                or parse_env_bool(effective_map.get("BEDROCK_USE_AWS_CREDENTIALS"), default=False)
            )
        if normalized == "ollama":
            return True
        if normalized == "gemini":
            return cls._has_any_config_value(effective_map, ("GEMINI_API_KEYS", "GEMINI_API_KEY"))
        if normalized in {"vertex_ai", "vertex_ai_beta"}:
            return cls._has_any_config_value(
                effective_map,
                (
                    "VERTEXAI_API_KEY",
                    "VERTEXAI_PROJECT",
                    "GOOGLE_CLOUD_PROJECT",
                    "GCLOUD_PROJECT",
                    "GOOGLE_APPLICATION_CREDENTIALS",
                ),
            )
        if normalized in {"azure", "azure_ai"}:
            from src.llm.native_resolve import allows_azure_default_credential

            keys = (
                ("AZURE_API_KEYS", "AZURE_API_KEY", "AZURE_OPENAI_API_KEY", "AZURE_AD_TOKEN")
                if normalized == "azure"
                else ("AZURE_AI_API_KEY", "AZURE_API_KEY", "AZURE_AD_TOKEN")
            )
            return cls._has_any_config_value(effective_map, keys) or allows_azure_default_credential(
                normalized, env=effective_map
            )
        if normalized in {"cohere", "cohere_chat"}:
            return cls._has_any_config_value(
                effective_map,
                ("COHERE_API_KEYS", "COHERE_API_KEY", "CO_API_KEY"),
            )
        if normalized == "anthropic":
            return cls._has_any_config_value(effective_map, ("ANTHROPIC_API_KEYS", "ANTHROPIC_API_KEY"))
        if normalized == "deepseek":
            return cls._has_any_config_value(effective_map, ("DEEPSEEK_API_KEYS", "DEEPSEEK_API_KEY"))
        if normalized == "openai":
            if cls._has_any_config_value(effective_map, ("OPENAI_API_KEYS", "OPENAI_API_KEY", "AIHUBMIX_KEY")):
                return True
            if (
                cls._anspire_legacy_llm_enabled(effective_map)
                and cls._has_any_config_value(effective_map, ("ANSPIRE_API_KEYS",))
            ):
                return True
            base_url = (effective_map.get("OPENAI_BASE_URL") or "").strip()
            return channel_allows_empty_api_key("openai", base_url)

        env_prefix = normalized.upper().replace("-", "_")
        return cls._has_any_config_value(
            effective_map,
            (f"{env_prefix}_API_KEYS", f"{env_prefix}_API_KEY"),
        )

    @classmethod
    def _has_setup_runtime_source_for_model(cls, model: str, effective_map: Dict[str, str]) -> bool:
        normalized_model = (model or "").strip()
        if not normalized_model:
            return False
        provider = _get_litellm_provider(normalized_model)
        return cls._provider_has_setup_credentials(provider, effective_map)

    @classmethod
    def _collect_setup_channel_models(cls, effective_map: Dict[str, str]) -> List[str]:
        models: List[str] = []
        seen: Set[str] = set()
        for raw_name in cls._split_csv(resolve_llm_channel_names(effective_map)):
            name = raw_name.strip()
            if not name:
                continue
            prefix = f"LLM_{name.upper()}"
            enabled_raw = effective_map.get(f"{prefix}_ENABLED")
            if name.lower() == "anspire" and not (enabled_raw or "").strip():
                enabled_raw = effective_map.get("ANSPIRE_LLM_ENABLED")
            enabled = parse_env_bool(enabled_raw, default=True)
            if not enabled:
                continue

            base_url = resolve_llm_channel_base_url(name, effective_map.get(f"{prefix}_BASE_URL"))
            if name.lower() == "anspire" and not base_url:
                base_url = (
                    effective_map.get("ANSPIRE_LLM_BASE_URL")
                    or ANSPIRE_LLM_BASE_URL_DEFAULT
                ).strip()
            protocol = (effective_map.get(f"{prefix}_PROTOCOL") or "").strip()
            if name.lower() == "anspire" and not protocol:
                protocol = "openai"
            api_surface = (effective_map.get(f"{prefix}_API_SURFACE") or "").strip()
            if not is_supported_llm_channel_api_surface_value(api_surface):
                continue
            api_key = (
                (effective_map.get(f"{prefix}_API_KEYS") or "").strip()
                or (effective_map.get(f"{prefix}_API_KEY") or "").strip()
            )
            if name.lower() == "anspire" and not api_key:
                api_key = (effective_map.get("ANSPIRE_API_KEYS") or "").strip()
            api_key = ','.join(resolve_llm_channel_api_keys(name, cls._split_csv(api_key), effective_map))
            raw_models = cls._split_csv(effective_map.get(f"{prefix}_MODELS") or "")
            raw_models = resolve_llm_channel_models(
                name, raw_models, channel_names=resolve_llm_channel_names(effective_map),
                primary_model=effective_map.get("LITELLM_MODEL") or "",
                fallback_models=effective_map.get("LITELLM_FALLBACK_MODELS") or "",
            )
            if name.lower() == "anspire" and not raw_models:
                raw_models = [
                    (
                        effective_map.get("ANSPIRE_LLM_MODEL")
                        or ANSPIRE_LLM_MODEL_DEFAULT
                    ).strip()
                ]
            if is_reserved_hermes_name(name):
                if normalize_llm_channel_api_surface(api_surface) == "responses":
                    continue
                result = parse_hermes_channel(
                    enabled=True,
                    protocol=protocol or HERMES_DEFAULT_PROTOCOL,
                    base_url=base_url or HERMES_DEFAULT_BASE_URL,
                    api_key=(effective_map.get(f"{prefix}_API_KEY") or "").strip(),
                    api_keys_raw=(effective_map.get(f"{prefix}_API_KEYS") or "").strip(),
                    extra_headers_raw=(effective_map.get(f"{prefix}_EXTRA_HEADERS") or "").strip(),
                    models=raw_models or [HERMES_DEFAULT_MODEL],
                )
                channel = result.channel or {}
                for raw_model in channel.get("models") or []:
                    if raw_model and raw_model not in seen:
                        seen.add(raw_model)
                        models.append(raw_model)
                continue
            resolved_protocol = resolve_llm_channel_protocol(
                protocol,
                base_url=base_url,
                models=raw_models,
                channel_name=name,
            )
            if not raw_models or not resolved_protocol:
                continue
            if find_incompatible_llm_channel_models(
                raw_models,
                resolved_protocol,
                api_surface,
                base_url,
            ):
                continue
            if not api_key and not channel_allows_empty_api_key(
                resolved_protocol, base_url, models=raw_models, env=effective_map
            ):
                continue

            for raw_model in raw_models:
                normalized_model = normalize_llm_channel_model(raw_model, resolved_protocol, base_url)
                if normalized_model and normalized_model not in seen:
                    seen.add(normalized_model)
                    models.append(normalized_model)
        return models

    @classmethod
    def _infer_setup_legacy_primary_model(cls, effective_map: Dict[str, str]) -> str:
        if cls._has_any_config_value(effective_map, ("GEMINI_API_KEYS", "GEMINI_API_KEY")):
            model = (effective_map.get("GEMINI_MODEL") or "gemini-4-hydrogen").strip()
            return model if "/" in model else f"gemini/{model}"
        if cls._has_any_config_value(effective_map, ("ANTHROPIC_API_KEYS", "ANTHROPIC_API_KEY")):
            model = (effective_map.get("ANTHROPIC_MODEL") or "claude-sonnet-5-5").strip()
            return model if "/" in model else f"anthropic/{model}"
        if cls._has_any_config_value(effective_map, ("DEEPSEEK_API_KEYS", "DEEPSEEK_API_KEY")):
            return "deepseek/deepseek-flash"
        if cls._has_any_config_value(effective_map, ("OPENAI_API_KEYS", "OPENAI_API_KEY", "AIHUBMIX_KEY")):
            model = (effective_map.get("OPENAI_MODEL") or "gpt-6.2-sol").strip()
            openai_base_url = (effective_map.get("OPENAI_BASE_URL") or "").strip() or (
                "https://aihubmix.com/v1" if (effective_map.get("AIHUBMIX_KEY") or "").strip() else ""
            )
            return normalize_legacy_openai_model(model, openai_base_url)
        if (
            cls._anspire_legacy_llm_enabled(effective_map)
            and cls._has_any_config_value(effective_map, ("ANSPIRE_API_KEYS",))
        ):
            model = (
                effective_map.get("ANSPIRE_LLM_MODEL")
                or effective_map.get("OPENAI_MODEL")
                or ANSPIRE_LLM_MODEL_DEFAULT
            ).strip()
            return model if "/" in model else f"openai/{model}"
        if (effective_map.get("OLLAMA_API_BASE") or "").strip():
            model = (effective_map.get("OLLAMA_MODEL") or "").strip()
            return model if model.startswith("ollama/") else (f"ollama/{model}" if model else "ollama/local")
        return ""

    def _resolve_setup_primary_model(self, effective_map: Dict[str, str]) -> Tuple[str, str]:
        explicit_model = (effective_map.get("LITELLM_MODEL") or "").strip()
        yaml_models = self._collect_yaml_models_from_map(effective_map)
        channel_models = self._collect_setup_channel_models(effective_map)

        if explicit_model:
            if explicit_model.partition("/")[0] in BEDROCK_PROVIDERS:
                status = GenerationBackendStatusService(effective_map=effective_map)
                if issue := status.bedrock_route_issue(explicit_model):
                    return "", issue[1]
            if _uses_direct_env_provider(explicit_model):
                return explicit_model, "explicit"
            has_direct_source = self._has_setup_runtime_source_for_model(explicit_model, effective_map)
            if yaml_models and explicit_model not in set(yaml_models):
                return "", "主模型未出现在当前 LiteLLM YAML model_list 中"
            if channel_models and explicit_model not in set(channel_models):
                return "", "主模型未出现在当前启用渠道模型列表中"
            if yaml_models or channel_models or has_direct_source:
                return explicit_model, "explicit"
            return "", "主模型缺少可用渠道或匹配的 API Key"

        if yaml_models:
            return yaml_models[0], "yaml"
        if channel_models:
            return channel_models[0], "channel"

        legacy_model = self._infer_setup_legacy_primary_model(effective_map)
        if legacy_model:
            return legacy_model, "legacy"

        return "", "尚未检测到主模型配置"

    def _build_setup_primary_llm_check(self, effective_map: Dict[str, str]) -> Dict[str, Any]:
        generation_backend = normalize_backend_id(
            effective_map.get("GENERATION_BACKEND"),
            default=LITELLM_BACKEND_ID,
        )
        if generation_backend in LOCAL_CLI_GENERATION_BACKEND_IDS:
            preset = resolve_local_cli_preset(generation_backend)
            if shutil.which(preset.executable):
                return self._setup_check(
                    "llm_primary",
                    ("LLM 主渠道", "Primary LLM channel"),
                    "ai_model",
                    True,
                    "configured",
                    (f"已启用 {preset.display_name} 本地生成 Backend（experimental/limited）。", f"{preset.display_name} local generation backend is enabled (experimental/limited)."),
                )
            return self._setup_check(
                "llm_primary",
                ("LLM 主渠道", "Primary LLM channel"),
                "ai_model",
                True,
                "needs_action",
                (
                    ("已选择 codex_cli，但 DSA 后端进程当前 PATH 中找不到 codex 可执行文件。", "codex_cli is selected, but the codex executable is not on the DSA backend process PATH.")
                    if generation_backend == CODEX_CLI_BACKEND_ID
                    else (f"已选择 {generation_backend}，但未找到 {preset.executable} 可执行文件。", f"{generation_backend} is selected, but the {preset.executable} executable was not found.")
                ),
                (
                    ("请确认 Codex CLI 已安装到后端 PATH 可见目录；桌面端请完全退出并重开。"
                    "打开 Codex CLI 交互窗口不会改变已运行后端的 PATH；若找到后仍失败，再检查 Codex CLI 登录态，"
                    "或将 GENERATION_BACKEND 设回 litellm。", "Make sure Codex CLI is installed in a directory on the backend PATH; for the desktop app, quit fully and reopen it. "
                    "Opening an interactive Codex CLI window does not change the PATH of a running backend; if it still fails once found, "
                    "check the Codex CLI login, or set GENERATION_BACKEND back to litellm.")
                    if generation_backend == CODEX_CLI_BACKEND_ID
                    else ("请先安装并登录对应 CLI，或将 GENERATION_BACKEND 设回 litellm。", "Install and sign in to the CLI first, or set GENERATION_BACKEND back to litellm.")
                ),
            )

        model, source = self._resolve_setup_primary_model(effective_map)
        if model:
            source_label = {
                "explicit": "显式主模型",
                "yaml": "LiteLLM YAML",
                "channel": "LLM 渠道",
                "legacy": "legacy provider",
            }.get(source, source)
            source_label_en = {"explicit": "explicit primary model", "channel": "LLM channel"}.get(source, source_label)
            return self._setup_check(
                "llm_primary",
                ("LLM 主渠道", "Primary LLM channel"),
                "ai_model",
                True,
                "configured",
                (f"已检测到 {source_label}: {model}", f"Detected {source_label_en}: {model}"),
            )
        return self._setup_check(
            "llm_primary",
            ("LLM 主渠道", "Primary LLM channel"),
            "ai_model",
            True,
            "needs_action",
            # Keep the resolver's specific reason; it tells the user what to fix.
            (source, _SETUP_PRIMARY_MODEL_REASONS_EN.get(source, source)),
            ("请配置 LITELLM_MODEL、LLM_CHANNELS、LITELLM_CONFIG 或 legacy provider API Key。", "Configure LITELLM_MODEL, LLM_CHANNELS, LITELLM_CONFIG or a legacy provider API key."),
        )

    def _build_setup_agent_llm_check(
        self,
        effective_map: Dict[str, str],
        primary_check: Dict[str, Any],
    ) -> Dict[str, Any]:
        generation_backend = normalize_backend_id(
            effective_map.get("GENERATION_BACKEND"),
            default=LITELLM_BACKEND_ID,
        )
        agent_backend = normalize_backend_id(
            effective_map.get("AGENT_GENERATION_BACKEND"),
            default=AUTO_AGENT_BACKEND_ID,
        )
        if agent_backend in GENERATION_ONLY_BACKEND_IDS:
            return self._setup_check(
                "llm_agent",
                ("Agent 渠道", "Agent channel"),
                "agent",
                True,
                "needs_action",
                (f"Agent 工具调用暂不支持 {agent_backend} text-only backend。", f"Agent tool calls do not support the {agent_backend} text-only backend yet."),
                ("请将 AGENT_GENERATION_BACKEND 设为 auto 或 litellm，并配置 LiteLLM 工具调用渠道。", "Set AGENT_GENERATION_BACKEND to auto or litellm, and configure a LiteLLM tool-calling channel."),
            )

        agent_model_raw = (effective_map.get("AGENT_LITELLM_MODEL") or "").strip()
        hermes_routes = set(self._collect_hermes_channel_models_from_map(effective_map))
        non_hermes_routes = set(self._collect_non_hermes_channel_models_from_map(effective_map))
        if not agent_model_raw:
            if generation_backend in LOCAL_CLI_GENERATION_BACKEND_IDS:
                litellm_model, _source = self._resolve_setup_primary_model(effective_map)
                if litellm_model:
                    if litellm_model in hermes_routes and litellm_model not in non_hermes_routes:
                        return self._setup_check(
                            "llm_agent",
                            ("Agent 渠道", "Agent channel"),
                            "agent",
                            True,
                            "needs_action",
                            ("普通分析使用 Codex CLI；但当前 LiteLLM Agent 路径继承的是 Hermes-only 模型，"
                            "Hermes Phase 3 不支持 Agent 工具调用。", "Regular analysis uses Codex CLI, but the LiteLLM Agent path inherits a Hermes-only model, "
                            "and Hermes Phase 3 does not support Agent tool calls."),
                            ("如需使用 Ask-Stock Agent，请配置非 Hermes 的 AGENT_LITELLM_MODEL，"
                            "或配置包含非 Hermes deployment 的 mixed Agent route。", "To use the Ask-Stock Agent, configure a non-Hermes AGENT_LITELLM_MODEL, "
                            "or a mixed Agent route that includes a non-Hermes deployment."),
                        )
                    return self._setup_check(
                        "llm_agent",
                        ("Agent 渠道", "Agent channel"),
                        "agent",
                        True,
                        "configured",
                        (f"普通分析使用 Codex CLI；Agent 工具调用仍使用 LiteLLM 主模型: {litellm_model}", f"Regular analysis uses Codex CLI; Agent tool calls still use the LiteLLM primary model: {litellm_model}"),
                    )
                if agent_backend == LITELLM_BACKEND_ID:
                    return self._setup_check(
                        "llm_agent",
                        ("Agent 渠道", "Agent channel"),
                        "agent",
                        True,
                        "needs_action",
                        ("AGENT_GENERATION_BACKEND 已选择 litellm，但未检测到可用 LiteLLM 模型配置。", "AGENT_GENERATION_BACKEND is set to litellm, but no usable LiteLLM model configuration was found."),
                        ("如需使用 Ask-Stock Agent，请配置 AGENT_LITELLM_MODEL、LITELLM_MODEL、LLM_CHANNELS 或 LITELLM_CONFIG。", "To use the Ask-Stock Agent, configure AGENT_LITELLM_MODEL, LITELLM_MODEL, LLM_CHANNELS or LITELLM_CONFIG."),
                    )
                return self._setup_check(
                    "llm_agent",
                    ("Agent 渠道", "Agent channel"),
                    "agent",
                    True,
                    "needs_action",
                    ("Agent 工具调用需要 LiteLLM 模型配置；local CLI 主生成方式不会被自动继承。", "Agent tool calls need a LiteLLM model configuration; a local CLI primary backend is not inherited automatically."),
                    ("如需使用 Ask-Stock Agent，请配置 LiteLLM 模型，或将 AGENT_GENERATION_BACKEND 固定为 litellm 后补齐模型配置。", "To use the Ask-Stock Agent, configure a LiteLLM model, or set AGENT_GENERATION_BACKEND to litellm and complete its model configuration."),
                )
            if primary_check["status"] == "configured":
                primary_model, _source = self._resolve_setup_primary_model(effective_map)
                if primary_model in hermes_routes and primary_model not in non_hermes_routes:
                    return self._setup_check(
                        "llm_agent",
                        ("Agent 渠道", "Agent channel"),
                        "agent",
                        True,
                        "needs_action",
                        ("Hermes Phase 3 不支持 Agent 工具调用，且当前继承的主模型没有非 Hermes deployment。", "Hermes Phase 3 does not support Agent tool calls, and the inherited primary model has no non-Hermes deployment."),
                        ("请选择非 Hermes Agent 模型，或配置包含非 Hermes deployment 的 mixed Agent route。", "Choose a non-Hermes Agent model, or configure a mixed Agent route that includes a non-Hermes deployment."),
                    )
                return self._setup_check(
                    "llm_agent",
                    ("Agent 渠道", "Agent channel"),
                    "agent",
                    True,
                    "inherited",
                    ("未单独配置 Agent 主模型，将继承 LLM 主渠道。", "No separate Agent model is configured; it inherits the primary LLM channel."),
                )
            return self._setup_check(
                "llm_agent",
                ("Agent 渠道", "Agent channel"),
                "agent",
                True,
                "needs_action",
                ("Agent 未配置独立模型，且 LLM 主渠道尚不可用。", "The Agent has no separate model, and the primary LLM channel is not available yet."),
                ("请先补齐 LLM 主渠道配置。", "Complete the primary LLM channel configuration first."),
            )

        configured_models = set(
            self._collect_yaml_models_from_map(effective_map)
            or self._collect_setup_channel_models(effective_map)
        )
        agent_model = normalize_agent_litellm_model(agent_model_raw, configured_models=configured_models)
        if agent_model in hermes_routes and agent_model not in non_hermes_routes:
            return self._setup_check(
                "llm_agent",
                ("Agent 渠道", "Agent channel"),
                "agent",
                True,
                "needs_action",
                (f"Agent 主模型 {agent_model} 只有 Hermes deployment，Phase 3 不支持 Agent 工具调用。", f"Agent model {agent_model} only has a Hermes deployment; Phase 3 does not support Agent tool calls."),
                ("请选择非 Hermes Agent 模型，或配置 mixed route 中的非 Hermes deployment。", "Choose a non-Hermes Agent model, or add a non-Hermes deployment to the mixed route."),
            )
        configured_agent_message = (
            f"已配置 Agent 主模型: {agent_model}",
            f"Agent model configured: {agent_model}",
        )
        if generation_backend == CODEX_CLI_BACKEND_ID:
            configured_agent_message = (
                f"普通分析使用 Codex CLI；Agent 工具调用仍使用 LiteLLM 主模型: {agent_model}",
                f"Regular analysis uses Codex CLI; Agent tool calls still use the LiteLLM primary model: {agent_model}",
            )
        if _uses_direct_env_provider(agent_model):
            return self._setup_check(
                "llm_agent",
                ("Agent 渠道", "Agent channel"),
                "agent",
                True,
                "configured",
                configured_agent_message,
            )
        if (
            not configured_models
            and self._has_setup_runtime_source_for_model(agent_model, effective_map)
        ) or agent_model in configured_models:
            return self._setup_check(
                "llm_agent",
                ("Agent 渠道", "Agent channel"),
                "agent",
                True,
                "configured",
                configured_agent_message,
            )

        return self._setup_check(
            "llm_agent",
            ("Agent 渠道", "Agent channel"),
            "agent",
            True,
            "needs_action",
            (f"Agent 主模型 {agent_model} 缺少可用渠道或匹配的 API Key。", f"Agent model {agent_model} has no usable channel or matching API key."),
            ("请调整 AGENT_LITELLM_MODEL 或补齐对应渠道配置。", "Adjust AGENT_LITELLM_MODEL or complete the matching channel configuration."),
        )

    def _build_setup_stock_list_check(self, effective_map: Dict[str, str]) -> Dict[str, Any]:
        stocks = split_stock_list(effective_map.get("STOCK_LIST") or "")
        if stocks:
            return self._setup_check(
                "stock_list",
                ("自选股", "Watchlist"),
                "base",
                True,
                "configured",
                (f"已配置 {len(stocks)} 只股票。", f"{len(stocks)} stock(s) configured."),
            )
        return self._setup_check(
            "stock_list",
            ("自选股", "Watchlist"),
            "base",
            True,
            "needs_action",
            ("当前 STOCK_LIST 为空。", "STOCK_LIST is empty."),
            ("请至少添加 1 只股票用于首次试跑。", "Add at least one stock for the first test run."),
        )

    def _build_setup_notification_check(self, effective_map: Dict[str, str]) -> Dict[str, Any]:
        configured = (
            self._has_any_config_value(effective_map, ("WECHAT_WEBHOOK_URL", "DISCORD_WEBHOOK_URL", "DINGTALK_WEBHOOK_URL"))
            or is_feishu_static_env_configured(effective_map)
            or (
                self._has_any_config_value(effective_map, ("TELEGRAM_BOT_TOKEN",))
                and self._has_any_config_value(effective_map, ("TELEGRAM_CHAT_ID",))
            )
            or (
                self._has_any_config_value(effective_map, ("EMAIL_SENDER",))
                and self._has_any_config_value(effective_map, ("EMAIL_PASSWORD",))
            )
            or (
                self._has_any_config_value(effective_map, ("DINGTALK_APP_KEY",))
                and self._has_any_config_value(effective_map, ("DINGTALK_APP_SECRET",))
            )
            or (
                self._has_any_config_value(effective_map, ("DISCORD_BOT_TOKEN",))
                and self._has_any_config_value(effective_map, ("DISCORD_MAIN_CHANNEL_ID", "DISCORD_CHANNEL_ID"))
            )
            or (
                self._has_any_config_value(effective_map, ("PUSHOVER_USER_KEY",))
                and self._has_any_config_value(effective_map, ("PUSHOVER_API_TOKEN",))
            )
            or self._has_any_config_value(effective_map, ("SLACK_WEBHOOK_URL",))
            or (
                self._has_any_config_value(effective_map, ("SLACK_BOT_TOKEN",))
                and self._has_any_config_value(effective_map, ("SLACK_CHANNEL_ID",))
            )
            or self._has_any_config_value(
                effective_map,
                (
                    "PUSHPLUS_TOKEN",
                    "SERVERCHAN3_SENDKEY",
                    "CUSTOM_WEBHOOK_URLS",
                    "WECOM_WEBHOOK_URL",
                    "ASTRBOT_URL",
                ),
            )
            or self._has_valid_ntfy_endpoint(effective_map)
            or self._has_valid_gotify_config(effective_map)
        )
        if configured:
            return self._setup_check(
                "notification",
                ("通知渠道", "Notification channels"),
                "notification",
                False,
                "configured",
                ("已检测到至少一个通知渠道配置。", "At least one notification channel is configured."),
            )
        return self._setup_check(
            "notification",
            ("通知渠道", "Notification channels"),
            "notification",
            False,
            "optional",
            ("通知为可选项，未配置也不影响首次跑通。", "Notifications are optional; the first run works without them."),
            ("需要推送时可稍后配置飞书、钉钉、Telegram、邮件或其他通知渠道。", "Configure Feishu, DingTalk, Telegram, email or another channel later when you want push notifications."),
        )

    def _build_setup_storage_check(self, effective_map: Dict[str, str]) -> Dict[str, Any]:
        raw_db_path = (effective_map.get("DATABASE_PATH") or "./data/stock_analysis.db").strip()
        db_path = Path(raw_db_path).expanduser()
        parent = db_path.parent if db_path.parent != Path("") else Path(".")

        try:
            if db_path.is_symlink() and not db_path.exists():
                return self._setup_check(
                    "storage",
                    ("数据库 / 本地存储", "Database / local storage"),
                    "system",
                    True,
                    "needs_action",
                    (f"数据库路径软链接无效: {db_path}", f"Database path is a broken symlink: {db_path}"),
                    ("请将 DATABASE_PATH 设置为可用的 SQLite 文件路径。", "Set DATABASE_PATH to a usable SQLite file path."),
                )
            if db_path.exists():
                if db_path.is_dir() or not db_path.is_file():
                    return self._setup_check(
                        "storage",
                        ("数据库 / 本地存储", "Database / local storage"),
                        "system",
                        True,
                        "needs_action",
                        (f"数据库路径指向目录或非常规文件: {db_path}", f"Database path points to a directory or a non-regular file: {db_path}"),
                        ("请将 DATABASE_PATH 设置为具体 SQLite 文件路径（如 ./data/stock_analysis.db）。", "Set DATABASE_PATH to a SQLite file path (for example ./data/stock_analysis.db)."),
                    )
                if not check_database_path_usable(str(db_path)):
                    return self._setup_check(
                        "storage",
                        ("数据库 / 本地存储", "Database / local storage"),
                        "system",
                        True,
                        "needs_action",
                        (f"数据库文件或所在目录不可写: {db_path}", f"The database file or its directory is not writable: {db_path}"),
                        ("请调整 DATABASE_PATH 或目录权限。", "Adjust DATABASE_PATH or the directory permissions."),
                    )
                return self._setup_check(
                    "storage",
                    ("数据库 / 本地存储", "Database / local storage"),
                    "system",
                    True,
                    "configured",
                    (f"数据库路径可用: {db_path}", f"Database path is usable: {db_path}"),
                )
        except OSError as exc:
            return self._setup_check(
                "storage",
                ("数据库 / 本地存储", "Database / local storage"),
                "system",
                True,
                "needs_action",
                (f"数据库路径检查失败: {exc}", f"Database path check failed: {exc}"),
                ("请检查 DATABASE_PATH 或上级目录权限。", "Check DATABASE_PATH or the parent directory permissions."),
            )

        writable, probe = _inspect_dir_writable(str(parent))
        if not writable:
            if probe is not None and probe.exists() and probe.is_dir():
                return self._setup_check(
                    "storage",
                    ("数据库 / 本地存储", "Database / local storage"),
                    "system",
                    True,
                    "needs_action",
                    (f"数据库路径上级目录不可写: {probe}", f"The database parent directory is not writable: {probe}"),
                    ("请调整 DATABASE_PATH 或目录权限。", "Adjust DATABASE_PATH or the directory permissions."),
                )
            return self._setup_check(
                "storage",
                ("数据库 / 本地存储", "Database / local storage"),
                "system",
                True,
                "needs_action",
                (f"数据库路径父目录不可用: {parent}", f"The database parent directory is not usable: {parent}"),
                ("请检查 DATABASE_PATH 或上级目录权限。", "Check DATABASE_PATH or the parent directory permissions."),
            )

        detail = (f"数据库路径可用: {db_path}", f"Database path is usable: {db_path}") if parent.exists() else (f"数据库上级目录可创建: {parent}", f"The database parent directory can be created: {parent}")
        return self._setup_check(
            "storage",
            ("数据库 / 本地存储", "Database / local storage"),
            "system",
            True,
            "configured",
            detail,
        )

    @staticmethod
    def _is_safe_base_url(value: str) -> bool:
        """Block link-local and cloud metadata addresses to prevent SSRF.

        Allows localhost / private-LAN addresses (e.g. Ollama on 192.168.x.x)
        but blocks 169.254.x.x (AWS/Azure/GCP/Alibaba instance-metadata service)
        and other known metadata hostnames.
        """
        import ipaddress

        try:
            parsed = urlparse(value)
            raw_host = parsed.hostname or ""
        except ValueError:
            return False
        if not raw_host:
            return True
        host = SystemConfigService._normalize_hostname_for_security(raw_host)
        if not host:
            return False
        # Known cloud metadata hostnames
        _BLOCKED_HOSTS = frozenset({
            "169.254.169.254",
            "metadata.google.internal",
            "100.100.100.200",
        })
        if host in _BLOCKED_HOSTS:
            return False
        if SystemConfigService._is_noncanonical_ipv4_numeric_host(host):
            return False
        # Numeric IPs: block link-local range (169.254.0.0/16), including IPv4-mapped IPv6.
        try:
            addr = ipaddress.ip_address(host)
            candidate_addrs = [addr]
            mapped_addr = getattr(addr, "ipv4_mapped", None)
            if mapped_addr is not None:
                candidate_addrs.append(mapped_addr)
            for candidate_addr in candidate_addrs:
                if str(candidate_addr) in _BLOCKED_HOSTS or candidate_addr.is_link_local:
                    return False
        except ValueError:
            pass  # hostname, not an IP — already checked against blocklist above
        return True

    @staticmethod
    def _build_llm_models_url(base_url: str) -> str:
        """Convert a channel base URL into a `/models` endpoint."""
        if not SystemConfigService._is_valid_llm_base_url(base_url):
            raise ValueError("LLM channel base URL must be a valid absolute URL")
        if not SystemConfigService._is_safe_base_url(base_url):
            raise ValueError("LLM channel base URL points to a restricted address")

        parsed = urlparse(base_url)
        if MANTLE_BASE.fullmatch(base_url.rstrip("/")):
            return urlunparse(parsed._replace(path="/v1/models"))
        normalized = (parsed.path or "").rstrip("/")
        for suffix in ("/chat/completions", "/completions"):
            if normalized.endswith(suffix):
                normalized = normalized[: -len(suffix)]
                break
        if normalized.endswith("/models"):
            models_path = normalized or "/models"
        else:
            models_path = f"{normalized}/models" if normalized else "/models"
        models_url = urlunparse(parsed._replace(path=models_path, params="", query="", fragment=""))
        if not SystemConfigService._is_valid_llm_base_url(models_url):
            raise ValueError("LLM channel models URL must be a valid absolute URL")
        if not SystemConfigService._is_safe_base_url(models_url):
            raise ValueError("LLM channel models URL points to a restricted address")
        return models_url

    @staticmethod
    def _get_runtime_llm_temperature() -> float:
        """Return the current configured LLM temperature for ad-hoc channel tests."""
        config = Config._load_from_env()
        try:
            return float(getattr(config, "llm_temperature", 0.7))
        except (TypeError, ValueError):
            return 0.7

    @classmethod
    def _build_llm_channel_result(
        cls,
        *,
        success: bool,
        message: str,
        error: Optional[str],
        stage: Optional[str],
        error_code: Optional[str],
        retryable: Optional[bool],
        details: Optional[Dict[str, Any]] = None,
        resolved_protocol: Optional[str] = None,
        resolved_api_surface: Optional[str] = None,
        resolved_model: Optional[str] = None,
        models: Optional[List[str]] = None,
        latency_ms: Optional[int] = None,
        capability_results: Optional[Dict[str, Any]] = None,
        redaction_values: Optional[Set[str]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "success": success,
            "message": cls._sanitize_llm_error_text(message, redaction_values=redaction_values),
            "error": cls._sanitize_llm_error_text(error, redaction_values=redaction_values) if error else None,
            "stage": stage,
            "error_code": error_code,
            "retryable": retryable,
            "details": cls._sanitize_llm_details(details, redaction_values=redaction_values),
            "resolved_protocol": cls._sanitize_llm_error_text(
                resolved_protocol,
                redaction_values=redaction_values,
            ) if resolved_protocol is not None else None,
            "resolved_api_surface": cls._sanitize_llm_error_text(
                resolved_api_surface,
                redaction_values=redaction_values,
            ) if resolved_api_surface is not None else None,
            "latency_ms": latency_ms,
        }
        if resolved_model is not None or models is None:
            payload["resolved_model"] = cls._sanitize_llm_error_text(
                resolved_model,
                redaction_values=redaction_values,
            ) if resolved_model is not None else resolved_model
        if models is not None:
            # Never run secret redaction over returned /models IDs on successful 200 discovery
            # (e.g. X-Provider: openai must not corrupt openai/gpt-4o into [REDACTED]/gpt-4o).
            payload["models"] = (
                list(models)
                if success
                else cls._sanitize_llm_value(models, redaction_values=redaction_values)
            )
        if capability_results is not None:
            payload["capability_results"] = cls._sanitize_llm_capability_results(
                capability_results,
                redaction_values=redaction_values,
            )
        return payload

    @classmethod
    def _sanitize_llm_capability_results(
        cls,
        capability_results: Dict[str, Any],
        *,
        redaction_values: Optional[Set[str]] = None,
    ) -> Dict[str, Any]:
        """Sanitize capability payloads while preserving controlled capability keys and enum fields."""
        preserved_fields = frozenset({"status", "error_code", "stage", "retryable", "latency_ms"})
        sanitized_results: Dict[str, Any] = {}
        for capability_key, entry in capability_results.items():
            if isinstance(entry, dict):
                sanitized_entry: Dict[str, Any] = {}
                for field_name, field_value in entry.items():
                    if field_name in preserved_fields:
                        sanitized_entry[field_name] = field_value
                    elif field_name == "details" and isinstance(field_value, dict):
                        capability_label = field_value.get("capability")
                        rest = {k: v for k, v in field_value.items() if k != "capability"}
                        sanitized_details = cls._sanitize_llm_details(
                            rest,
                            redaction_values=redaction_values,
                        )
                        if capability_label is not None:
                            sanitized_entry[field_name] = {
                                "capability": capability_label,
                                **sanitized_details,
                            }
                        else:
                            sanitized_entry[field_name] = sanitized_details
                    else:
                        sanitized_entry[field_name] = cls._sanitize_llm_value(
                            field_value,
                            redaction_values=redaction_values,
                        )
                sanitized_results[capability_key] = sanitized_entry
            else:
                sanitized_results[capability_key] = cls._sanitize_llm_value(
                    entry,
                    redaction_values=redaction_values,
                )
        return sanitized_results

    @staticmethod
    def _merge_llm_diagnostic_details(
        base_details: Optional[Dict[str, Any]],
        diagnostic: _LLMDiagnostic,
    ) -> Dict[str, Any]:
        details: Dict[str, Any] = dict(base_details or {})
        if diagnostic.reason:
            details.setdefault("reason", diagnostic.reason)
        details.update(diagnostic.details)
        return details

    @staticmethod
    def _build_redaction_values(*values: Any) -> Set[str]:
        return build_hermes_redaction_values(*values)

    @staticmethod
    def _comma_flexible_secret_pattern(secret: str) -> Optional[re.Pattern[str]]:
        normalized = re.sub(r"(?i)^\s*authorization\s*[:=]\s*", "", str(secret or "").strip())
        normalized = re.sub(r"(?i)^\s*bearer\s+", "", normalized)
        parts = [part.strip() for part in normalized.split(",") if part.strip()]
        if len(parts) <= 1:
            return None
        return re.compile(
            r"(?i)(?:authorization\s*[:=]\s*)?(?:bearer\s+)?"
            + r"\s*,\s*".join(re.escape(part) for part in parts)
        )

    @classmethod
    def _build_extra_header_redaction_values(cls, headers: Mapping[str, Any]) -> Set[str]:
        """Collect redaction tokens for every submitted custom header value unless the value itself is a benign media/format literal."""
        redactions: Set[str] = set()
        auth_scheme_pattern = re.compile(r"(?i)^\s*(?:bearer|token|basic|apikey|api-key)\s+(.+?)\s*$")
        secret_prefix_pattern = re.compile(r"(?i)^(?:sk-|pk-|ghp_|gho_|glpat-|eyj[a-z0-9_-]{8,})")
        for _, raw_value in headers.items():
            if raw_value is None:
                continue
            raw_text = str(raw_value)
            value = raw_text.strip()
            if not value:
                continue
            scheme_match = auth_scheme_pattern.match(value)
            looks_like_secret = bool(secret_prefix_pattern.match(value))
            if (
                is_benign_header_value(value)
                and not scheme_match
                and not looks_like_secret
            ):
                continue
            redactions.add(raw_text)
            redactions.update(cls._build_redaction_values(value))
            if scheme_match:
                bare_token = scheme_match.group(1).strip()
                if bare_token:
                    redactions.update(cls._build_redaction_values(bare_token))
        return redactions

    @classmethod
    def _sanitize_llm_error_text(cls, text: Any, *, redaction_values: Optional[Set[str]] = None) -> str:
        if text is None:
            return ""
        sanitized = str(text).strip()
        if not sanitized:
            return ""
        for secret in sorted((redaction_values or set()), key=len, reverse=True):
            pattern = cls._comma_flexible_secret_pattern(secret)
            if pattern is not None:
                sanitized = pattern.sub("[REDACTED]", sanitized)
        for secret in sorted((redaction_values or set()), key=len, reverse=True):
            if not secret:
                continue
            if len(secret) <= 2:
                sanitized = re.sub(
                    r"(?<!\w)" + re.escape(secret) + r"(?!\w)",
                    "[REDACTED]",
                    sanitized,
                )
            else:
                sanitized = sanitized.replace(secret, "[REDACTED]")

        patterns = [
            (r"(?i)(authorization\s*[:=]\s*)(bearer\s+)?([^\s,;]+)", r"\1[REDACTED]"),
            (r"(?i)(api[_-]?key\s*[:=]\s*)([^\s,;]+)", r"\1[REDACTED]"),
            (r"(?i)(cookie\s*[:=]\s*)([^\s,;]+)", r"\1[REDACTED]"),
            (r"(?i)bearer\s+[a-z0-9._\-]+", "Bearer [REDACTED]"),
            (r"(?i)sk-[a-z0-9_\-]+", "[REDACTED]"),
        ]
        for pattern, replacement in patterns:
            sanitized = re.sub(pattern, replacement, sanitized)
        sanitized = " ".join(sanitized.split())
        return sanitized[:300]

    @classmethod
    def _sanitize_llm_details(
        cls,
        details: Optional[Dict[str, Any]],
        *,
        redaction_values: Optional[Set[str]] = None,
    ) -> Dict[str, Any]:
        if not details:
            return {}
        sanitized = cls._sanitize_llm_value(details, redaction_values=redaction_values)
        return sanitized if isinstance(sanitized, dict) else {}

    @classmethod
    def _sanitize_llm_value(cls, value: Any, *, redaction_values: Optional[Set[str]] = None) -> Any:
        if isinstance(value, str):
            return cls._sanitize_llm_error_text(value, redaction_values=redaction_values)
        if isinstance(value, dict):
            return {
                cls._sanitize_llm_error_text(key, redaction_values=redaction_values): cls._sanitize_llm_value(
                    item,
                    redaction_values=redaction_values,
                )
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [
                cls._sanitize_llm_value(item, redaction_values=redaction_values)
                for item in value
            ]
        if isinstance(value, tuple):
            return [
                cls._sanitize_llm_value(item, redaction_values=redaction_values)
                for item in value
            ]
        return value

    @staticmethod
    def _looks_like_html_response(text: str) -> bool:
        stripped = (text or "").lstrip().lower()
        return stripped.startswith("<!doctype html") or stripped.startswith("<html")

    @staticmethod
    def _has_waf_403_signal(
        status_code: int,
        text: str,
        *,
        headers: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        return is_waf_or_html_block(status_code, text or "", headers=headers)

    @staticmethod
    def _classify_llm_http_error(
        status_code: int,
        error_text: str,
        *,
        headers: Optional[Mapping[str, Any]] = None,
        raw_body: Optional[str] = None,
        context: str = "test",
    ) -> _LLMDiagnostic:
        lowered = (error_text or "").lower()
        body_for_waf = raw_body if raw_body is not None and raw_body != "" else (error_text or "")
        is_models_endpoint_404 = (
            status_code == 404
            and (
                bool(re.search(r"/models\b", lowered))
                or (
                    context == "discovery"
                    and not SystemConfigService._has_model_not_found_signal(error_text or "")
                )
            )
        )
        if SystemConfigService._has_model_access_denied_signal(error_text or ""):
            return _LLMDiagnostic(
                "model_not_found",
                False,
                "Configured model is not available for this channel",
                "model_access_denied",
                details={"hint_code": "unknown_model"},
            )
        if (
            not is_models_endpoint_404
            and "model" in lowered
            and any(token in lowered for token in ("not found", "does not exist", "unknown"))
            and SystemConfigService._has_model_not_found_signal(error_text or "")
        ):
            return _LLMDiagnostic(
                "model_not_found",
                False,
                "Configured model could not be found on this channel",
                "model_not_found",
                details={"hint_code": "unknown_model"},
            )
        if status_code == 402 or any(token in lowered for token in ("billing", "balance", "insufficient balance")):
            return _LLMDiagnostic(
                "quota",
                True,
                "LLM request was rejected by quota or billing limits",
                "insufficient_balance",
            )
        if any(token in lowered for token in ("quota", "insufficient_quota", "quota exceeded")):
            return _LLMDiagnostic(
                "quota",
                True,
                "LLM request was rejected by quota or rate limiting",
                "quota_exceeded",
            )
        if status_code == 429 or any(token in lowered for token in ("rate limit", "too many requests", "rpm", "tpm")):
            return _LLMDiagnostic(
                "quota",
                True,
                "LLM request was rejected by quota or rate limiting",
                "rate_limit",
            )
        if SystemConfigService._has_transport_blocked_signal(error_text or ""):
            return _LLMDiagnostic(
                "network_error",
                True,
                "LLM request failed before a valid response was returned",
                "network_error",
            )
        if SystemConfigService._has_waf_403_signal(status_code, body_for_waf, headers=headers):
            return _LLMDiagnostic(
                "request_blocked",
                False,
                "Blocked by Cloudflare/WAF, not invalid API key",
                "provider_blocked",
                details={"waf_blocked": True, "hint_code": "waf_blocked"},
            )
        if SystemConfigService._has_request_blocked_signal(error_text or ""):
            return _LLMDiagnostic(
                "request_blocked",
                False,
                "LLM request was blocked by provider or gateway policy",
                "provider_blocked",
            )
        if status_code in {401, 403} or any(token in lowered for token in ("unauthorized", "forbidden", "invalid api key", "authentication")):
            return _LLMDiagnostic("auth", False, "LLM authentication failed", "api_key_rejected")
        if status_code == 404:
            return _LLMDiagnostic(
                "network_error",
                False,
                "LLM model discovery endpoint could not be found",
                "endpoint_not_found",
                details={"hint_code": "missing_v1"},
            )
        if any(token in lowered for token in ("timeout", "timed out")):
            return _LLMDiagnostic("timeout", True, "LLM request timed out", "timeout")
        return _LLMDiagnostic(
            "network_error",
            status_code >= 500,
            "LLM request failed before a valid response was returned",
            "http_error",
        )

    @staticmethod
    def _has_model_not_found_signal(text: str) -> bool:
        lowered = (text or "").lower()
        # Exclude endpoint-path 404s like "404 /models not found" or "Cannot GET /v1/models"
        # unless the text also carries a singular "model" failure phrase.
        if re.search(r"/models\b", lowered) and not re.search(r"\bmodel\b", lowered):
            return False

        model_candidates = [
            re.search(r"\bmodel\s+not\s+found\s*[:：]?\s*[`\"']?\s*([a-z0-9._/-]{2,})", lowered),
            re.search(r"\bmodel\s*[`\"']?\s*([a-z0-9._/-]{2,})\s*[`\"']?\s+does\s+not\s+exist", lowered),
            re.search(r"\bmodel\s+does\s+not\s+exist\s*[:：]?\s*[`\"']?\s*([a-z0-9._/-]{2,})", lowered),
            re.search(r"\bunknown\s+model\s*[:：]?\s*[`\"']?\s*([a-z0-9._/-]{2,})", lowered),
            re.search(r"\bno\s+such\s+model\s*[:：]?\s*[`\"']?\s*([a-z0-9._/-]{2,})", lowered),
        ]

        for match in model_candidates:
            if not match:
                continue
            model_id = match.group(1).strip()
            if model_id and not model_id.startswith("/") and "http" not in model_id:
                return True

        # Also match bare singular model-not-found messages (e.g. "HTTP 404: Model not found").
        bare_patterns = (
            r"\bmodel\s+not\s+found\b(?!\s*[:：]?\s*(?:/|https?://))",
            r"\bmodel\s+does\s+not\s+exist\b",
            r"\bunknown\s+model\b",
            r"\bno\s+such\s+model\b",
        )
        return any(re.search(pat, lowered) for pat in bare_patterns)

    @staticmethod
    def _has_model_access_denied_signal(text: str) -> bool:
        lowered = text.lower()
        if "model" not in lowered:
            return False

        # Best-effort classifier for observed provider messages. Keep it gated by
        # an explicit "model" mention plus access/disabled/unavailable signals so
        # unrelated provider-specific failures continue to use the fallback path.
        access_denied_tokens = (
            "not authorized",
            "not allowed",
            "access denied",
            "permission denied",
            "model disabled",
            "model is disabled",
            "disabled model",
            "model has been disabled",
            "model not enabled",
            "model not available",
            "model is not available",
        )
        return any(token in lowered for token in access_denied_tokens)

    @staticmethod
    def _has_request_blocked_signal(text: str) -> bool:
        lowered = text.lower()
        if SystemConfigService._has_transport_blocked_signal(lowered):
            return False
        blocked_tokens = (
            "your request was blocked",
            "the request was blocked",
            "request blocked by policy",
            "blocked by policy",
            "blocked due to policy",
            "moderation_blocked",
            "policy_blocked",
            "请求被拦截",
        )
        return any(token in lowered for token in blocked_tokens)

    @staticmethod
    def _has_transport_blocked_signal(text: str) -> bool:
        lowered = text.lower()
        transport_tokens = (
            "connection blocked",
            "connection request was blocked",
            "network blocked",
            "blocked by network policy",
            "blocked by firewall",
            "firewall blocked",
        )
        return any(token in lowered for token in transport_tokens)

    @staticmethod
    def _has_provider_prefix_mismatch_signal(text: str) -> bool:
        lowered = text.lower()
        mismatch_tokens = (
            "provider prefix",
            "llm provider not provided",
            "invalid provider",
            "unknown provider",
            "custom_llm_provider",
            "not a valid llm provider",
        )
        return any(token in lowered for token in mismatch_tokens)

    @staticmethod
    def _classify_llm_exception(exc: Exception) -> _LLMDiagnostic:
        exc_name = type(exc).__name__.lower()
        text = str(exc).lower()
        # P2: Classify typed NativeConfigError BEFORE message-substring timeout/quota checks.
        native_code = getattr(exc, "error_code", None)
        if exc_name == "nativeconfigerror" or native_code in {
            "unsupported_provider_requires_gateway",
            "unsupported_text_completions",
            "vertex_auth_dependency_missing",
            "missing_vertex_project",
            "unsupported_vertex_model",
            "untrusted_vertex_origin",
            "conflicting_api_version",
            "missing_api_base",
            "unknown_provider_without_api_base",
            "unsupported_wire_protocol",
            "unsupported_custom_provider",
            "unsupported_channel_protocol",
            "endpoint_surface_mismatch",
            "unresolved_endpoint_env",
            "conflicting_api_base",
            "invalid_deployment_param",
            "unsupported_deployment_param",
        }:
            config_reason = str(native_code or "native_config_error")
            config_details: Dict[str, Any] = {}
            if config_reason == "unsupported_provider_requires_gateway":
                config_details["hint_code"] = "gateway_required"
            elif config_reason in {"vertex_auth_dependency_missing", "azure_auth_dependency_missing"}:
                config_details["hint_code"] = config_reason
            elif config_reason == "missing_vertex_project":
                config_details["hint_code"] = "missing_vertex_project"
            elif config_reason in {
                "missing_api_base",
                "unknown_provider_without_api_base",
            }:
                config_details["hint_code"] = "missing_base_url"
            elif config_reason == "endpoint_surface_mismatch":
                config_details["hint_code"] = "responses_unsupported"
            return _LLMDiagnostic(
                "config_error",
                False,
                str(exc) or "LLM native transport configuration error",
                config_reason,
                details=config_details,
            )
        if native_code == "azure_default_credential_failed":
            return _LLMDiagnostic("auth", False, str(exc), native_code)
        if isinstance(exc, TimeoutError) or "timeout" in exc_name or "timed out" in text:
            reason = native_code if native_code == "azure_default_credential_timeout" else "timeout"
            return _LLMDiagnostic("timeout", True, "LLM request timed out", reason)
        if any(token in text for token in ("billing", "balance", "insufficient balance")):
            return _LLMDiagnostic(
                "quota",
                True,
                "LLM request was rejected by quota or billing limits",
                "insufficient_balance",
            )
        if any(token in text for token in ("quota", "insufficient_quota", "quota exceeded")):
            return _LLMDiagnostic(
                "quota",
                True,
                "LLM request was rejected by quota or rate limiting",
                "quota_exceeded",
            )
        if "ratelimit" in exc_name or any(token in text for token in ("rate limit", "too many requests", "rpm", "tpm")):
            return _LLMDiagnostic(
                "quota",
                True,
                "LLM request was rejected by quota or rate limiting",
                "rate_limit",
            )
        exc_response = getattr(exc, "response", None)
        raw_exc_headers = getattr(exc_response, "headers", None) if exc_response is not None else None
        exc_headers = raw_exc_headers if isinstance(raw_exc_headers, Mapping) else None
        exc_status = getattr(exc, "status_code", None)
        if exc_status is None and exc_response is not None:
            exc_status = getattr(exc_response, "status_code", None)
        if getattr(exc, "is_waf_blocked", False) or (
            getattr(exc, "error_code", None) == "provider_blocked"
        ) or (
            exc_status == 403
            and SystemConfigService._has_waf_403_signal(403, str(exc), headers=exc_headers)
        ):
            is_waf = bool(getattr(exc, "is_waf_blocked", False)) or SystemConfigService._has_waf_403_signal(
                exc_status or 403,
                str(exc),
                headers=exc_headers,
            )
            waf_details = {"waf_blocked": True, "hint_code": "waf_blocked"} if is_waf else {}
            return _LLMDiagnostic(
                "request_blocked",
                False,
                (
                    "Blocked by Cloudflare/WAF, not invalid API key"
                    if is_waf
                    else "LLM request was blocked by provider or gateway policy"
                ),
                "provider_blocked",
                details=waf_details,
            )
        if getattr(exc, "error_code", None) == "non_json_html" or (
            "text/html" in text and "base url" in text
        ):
            return _LLMDiagnostic(
                "format_error",
                False,
                "Endpoint returned HTML instead of JSON; missing /v1 in Base URL?",
                "non_json_html",
                details={"hint_code": "missing_v1"},
            )
        if getattr(exc, "status_code", None) == 404 and "/responses" in text and "model" not in text:
            return _LLMDiagnostic(
                "network_error",
                False,
                "Relay lacks /responses; use Chat Completions",
                "endpoint_not_found",
                details={"hint_code": "responses_unsupported"},
            )
        if SystemConfigService._has_provider_prefix_mismatch_signal(text):
            return _LLMDiagnostic(
                "model_not_found",
                False,
                "Configured model prefix does not match this channel",
                "provider_prefix_mismatch",
            )
        if SystemConfigService._has_model_access_denied_signal(str(exc)):
            return _LLMDiagnostic(
                "model_not_found",
                False,
                "Configured model is not available for this channel",
                "model_access_denied",
                details={"hint_code": "unknown_model"},
            )
        if SystemConfigService._has_request_blocked_signal(str(exc)):
            return _LLMDiagnostic(
                "request_blocked",
                False,
                "LLM request was blocked by provider or gateway policy",
                "provider_blocked",
            )
        if any(token in exc_name for token in ("auth", "permission")) or any(token in text for token in ("unauthorized", "forbidden", "invalid api key", "authentication")):
            return _LLMDiagnostic("auth", False, "LLM authentication failed", "api_key_rejected")
        if ("notfound" in exc_name or "model" in text) and (
            "not found" in text or "does not exist" in text or "unknown model" in text
        ) and SystemConfigService._has_model_not_found_signal(text):
            return _LLMDiagnostic(
                "model_not_found",
                False,
                "Configured model could not be found on this channel",
                "model_not_found",
                details={"hint_code": "unknown_model"},
            )
        if getattr(exc, "status_code", None) == 404 and "model" not in text:
            return _LLMDiagnostic(
                "network_error",
                False,
                "Endpoint returned 404; check whether Base URL is missing /v1 or the provider path",
                "endpoint_not_found",
                details={"hint_code": "missing_v1"},
            )
        if "dns" in text or "name resolution" in text or "temporary failure in name resolution" in text:
            return _LLMDiagnostic("network_error", True, "LLM request failed before a valid response was returned", "dns_error")
        if "refused" in text or "connection refused" in text:
            return _LLMDiagnostic("network_error", True, "LLM request failed before a valid response was returned", "connection_refused")
        if "ssl" in text or "tls" in text or "certificate" in text:
            return _LLMDiagnostic("network_error", True, "LLM request failed before a valid response was returned", "tls_error")
        if any(token in exc_name for token in ("connection", "network")) or any(
            token in text for token in ("connection", "network", "firewall")
        ):
            return _LLMDiagnostic("network_error", True, "LLM request failed before a valid response was returned", "network_error")
        return _LLMDiagnostic("network_error", False, "LLM channel test failed", "unknown_error")

    @staticmethod
    def _extract_llm_completion_content(response: Any) -> Tuple[str, Optional[str], Optional[str], Optional[str]]:
        def _field(obj: Any, key: str) -> Any:
            if isinstance(obj, dict):
                return obj.get(key)
            return getattr(obj, key, None)

        def _text_from_blocks(blocks: Any) -> str:
            if not isinstance(blocks, list):
                return ""
            text_parts: List[str] = []
            for block in blocks:
                if isinstance(block, str):
                    text_parts.append(block)
                    continue
                block_type = str(_field(block, "type") or "").strip().lower()
                if block_type and block_type not in {"text", "output_text"}:
                    continue
                text = _field(block, "text")
                if text is None:
                    text = _field(block, "content")
                if isinstance(text, str) and text:
                    text_parts.append(text)
            return strip_leading_think_wrapper("".join(text_parts))

        if response is None:
            return "", "empty_response", "Completion returned no response object", "null_response"

        choices = _field(response, "choices")
        if not choices:
            return "", "format_error", "Completion response did not include choices", "malformed_choices"

        choice = choices[0]
        content_blocks = _field(choice, "content_blocks")
        message = _field(choice, "message")
        if content_blocks is None:
            if message is not None:
                content_blocks = _field(message, "content_blocks")
        if content_blocks is not None:
            content = _text_from_blocks(content_blocks)
            if content:
                return content, None, None, None

        if message is None:
            return "", "format_error", "Completion response did not include a message object", "malformed_choices"
        if isinstance(message, dict):
            has_content = "content" in message
        else:
            has_content = hasattr(message, "content")
        if not has_content:
            return "", "format_error", "Completion message did not include a content field", "malformed_choices"
        raw_content = _field(message, "content")
        if raw_content is None:
            return "", "empty_response", "Completion returned null message content", "null_content"
        content = (
            _text_from_blocks(raw_content)
            if isinstance(raw_content, list)
            else strip_leading_think_wrapper(str(raw_content))
        )
        if not content:
            return "", "empty_response", "Completion returned an empty message content", "empty_content"
        return content, None, None, None

    @staticmethod
    def _extract_llm_discovery_error(response: requests.Response) -> str:
        """Extract a concise error message from a failed model discovery response."""
        try:
            payload = response.json()
        except ValueError:
            payload = None

        if isinstance(payload, dict):
            error_payload = payload.get("error")
            if isinstance(error_payload, dict):
                message = str(
                    error_payload.get("message")
                    or error_payload.get("code")
                    or ""
                ).strip()
                if message:
                    return message

            message = str(payload.get("message") or payload.get("detail") or "").strip()
            if message:
                return message

        text = response.text.strip()
        if text:
            return text[:200]
        return f"HTTP {response.status_code}"

    @staticmethod
    def _extract_discovered_llm_models(payload: Any) -> List[str]:
        """Normalize common `/models` response shapes into a unique model ID list."""
        raw_models: List[Any] = []
        if isinstance(payload, dict):
            if isinstance(payload.get("data"), list):
                raw_models = payload["data"]
            elif isinstance(payload.get("models"), list):
                raw_models = payload["models"]
        elif isinstance(payload, list):
            raw_models = payload

        models: List[str] = []
        seen: Set[str] = set()
        for entry in raw_models:
            if isinstance(entry, str):
                model_id = entry.strip()
            elif isinstance(entry, dict):
                model_id = str(
                    entry.get("id") or entry.get("model") or entry.get("name") or ""
                ).strip()
            else:
                model_id = ""

            if not model_id or model_id in seen:
                continue

            seen.add(model_id)
            models.append(model_id)

        return models

    @staticmethod
    def _validate_cross_field(effective_map: Dict[str, str], updated_keys: Set[str]) -> List[Dict[str, Any]]:
        """Validate dependencies across multiple keys."""
        issues: List[Dict[str, Any]] = []

        token_value = (effective_map.get("TELEGRAM_BOT_TOKEN") or "").strip()
        chat_id_value = (effective_map.get("TELEGRAM_CHAT_ID") or "").strip()
        if token_value and not chat_id_value and (
            "TELEGRAM_BOT_TOKEN" in updated_keys or "TELEGRAM_CHAT_ID" in updated_keys
        ):
            issues.append(
                {
                    "key": "TELEGRAM_CHAT_ID",
                    "code": "missing_dependency",
                    "message": "TELEGRAM_CHAT_ID is required when TELEGRAM_BOT_TOKEN is set",
                    "severity": "error",
                    "expected": "non-empty TELEGRAM_CHAT_ID",
                    "actual": chat_id_value,
                }
            )

        feishu_relevant_keys = {
            "FEISHU_APP_ID",
            "FEISHU_APP_SECRET",
            "FEISHU_WEBHOOK_URL",
            "FEISHU_WEBHOOK_SECRET",
            "FEISHU_WEBHOOK_KEYWORD",
            "FEISHU_STREAM_ENABLED",
            "FEISHU_FOLDER_TOKEN",
            "FEISHU_CHAT_ID",
        }
        has_feishu_app_id = bool((effective_map.get("FEISHU_APP_ID") or "").strip())
        has_feishu_app_secret = bool((effective_map.get("FEISHU_APP_SECRET") or "").strip())
        has_feishu_app_credentials_complete = has_feishu_app_id and has_feishu_app_secret
        has_feishu_app_credentials = has_feishu_app_id or has_feishu_app_secret
        has_feishu_folder_token = bool((effective_map.get("FEISHU_FOLDER_TOKEN") or "").strip())
        has_feishu_full_cloud_doc_credentials = (
            has_feishu_app_credentials_complete
            and has_feishu_folder_token
        )
        # Match runtime semantics: Config.from_env only enables stream mode
        # when the value is exactly "true" (case-insensitive).
        feishu_stream_enabled = (
            (effective_map.get("FEISHU_STREAM_ENABLED") or "false")
            .strip()
            .lower()
            == "true"
        )
        has_feishu_stream_route = feishu_stream_enabled and has_feishu_app_credentials_complete
        has_feishu_app_bot_route = is_feishu_app_bot_env_configured(effective_map)
        if (
            has_feishu_app_credentials
            and not has_feishu_full_cloud_doc_credentials
            and not is_feishu_static_env_configured(effective_map)
            and not has_feishu_stream_route
            and not has_feishu_app_bot_route
            and (updated_keys & feishu_relevant_keys)
        ):
            issues.append(
                {
                    "key": "FEISHU_CHAT_ID",
                    "code": "feishu_mode_mismatch",
                    "message": (
                        "仅配置 FEISHU_APP_ID / FEISHU_APP_SECRET 不会开启飞书静态通知；"
                        "App Bot 主动推送需要同时配置 FEISHU_CHAT_ID，"
                        "Webhook 推送请填写 FEISHU_WEBHOOK_URL；"
                        "事件订阅请使用 FEISHU_STREAM_ENABLED=true 并完成应用发布与权限配置。"
                    ),
                    "severity": "warning",
                    "expected": (
                        "static notification: FEISHU_WEBHOOK_URL or "
                        "FEISHU_APP_ID + FEISHU_APP_SECRET + FEISHU_CHAT_ID; "
                        "event subscription: FEISHU_STREAM_ENABLED=true"
                    ),
                    "actual": "app credentials without notification target",
                }
            )

        # A partial update must not be blocked by existing, unrelated LLM
        # errors. Empty input remains a full LLM check for status diagnostics.
        if (
            not updated_keys
            or SystemConfigService._update_activates_agent_path(effective_map, updated_keys)
            or any(
                SystemConfigService._is_generation_backend_status_key(key)
                or key in {"AGENT_LITELLM_MODEL", "VISION_MODEL"}
                for key in updated_keys
            )
        ):
            issues.extend(
                SystemConfigService._validate_llm_channel_map(
                    effective_map=effective_map,
                    updated_keys=updated_keys,
                )
            )
            issues.extend(SystemConfigService._validate_llm_runtime_selection(effective_map=effective_map))

        if parse_env_bool(effective_map.get("NOTIFICATION_DAILY_DIGEST_ENABLED"), default=False):
            issues.append(
                {
                    "key": "NOTIFICATION_DAILY_DIGEST_ENABLED",
                    "code": "reserved_notification_daily_digest",
                    "message": (
                        "NOTIFICATION_DAILY_DIGEST_ENABLED is reserved; "
                        "the current P4 implementation does not send daily digests."
                    ),
                    "severity": "warning",
                    "expected": "reserved flag only",
                    "actual": effective_map.get("NOTIFICATION_DAILY_DIGEST_ENABLED", ""),
                }
            )

        return issues

    @staticmethod
    def _validate_llm_channel_map(effective_map: Dict[str, str], updated_keys: Set[str]) -> List[Dict[str, Any]]:
        """Validate channel-style LLM configuration stored in `.env`."""
        issues: List[Dict[str, Any]] = []
        if SystemConfigService._uses_litellm_yaml(effective_map):
            return issues

        raw_channels = resolve_llm_channel_names(effective_map)
        if not raw_channels:
            return issues

        normalized_names: List[str] = []
        seen_names: Set[str] = set()
        for raw_name in raw_channels.split(","):
            name = raw_name.strip()
            if not name:
                continue
            if not re.fullmatch(r"[A-Za-z0-9_]+", name):
                issues.append(
                    {
                        "key": "LLM_CHANNELS",
                        "code": "invalid_channel_name",
                        "message": f"LLM channel name '{name}' may only contain letters, numbers, and underscores",
                        "severity": "error",
                        "expected": "letters/numbers/underscores",
                        "actual": name,
                    }
                )
                continue

            normalized_upper = name.upper()
            if normalized_upper in seen_names:
                issues.append(
                    {
                        "key": "LLM_CHANNELS",
                        "code": "duplicate_channel_name",
                        "message": f"LLM channel '{name}' is declared more than once",
                        "severity": "error",
                        "expected": "unique channel names",
                        "actual": raw_channels,
                    }
                )
                continue

            seen_names.add(normalized_upper)
            normalized_names.append(name)

        validated_channels: List[Dict[str, Any]] = []
        for name in normalized_names:
            prefix = f"LLM_{name.upper()}"
            protocol_value = (effective_map.get(f"{prefix}_PROTOCOL") or "").strip()
            api_surface_value = (effective_map.get(f"{prefix}_API_SURFACE") or "").strip()
            if name.lower() == "anspire" and not protocol_value:
                protocol_value = "openai"
            base_url_value = resolve_llm_channel_base_url(name, effective_map.get(f"{prefix}_BASE_URL"))
            if name.lower() == "anspire" and not base_url_value:
                base_url_value = (
                    effective_map.get("ANSPIRE_LLM_BASE_URL")
                    or ANSPIRE_LLM_BASE_URL_DEFAULT
                ).strip()
            api_key_value = (
                (effective_map.get(f"{prefix}_API_KEYS") or "").strip()
                or (effective_map.get(f"{prefix}_API_KEY") or "").strip()
            )
            if name.lower() == "anspire" and not api_key_value:
                api_key_value = (effective_map.get("ANSPIRE_API_KEYS") or "").strip()
            api_key_value = ','.join(resolve_llm_channel_api_keys(
                name, SystemConfigService._split_csv(api_key_value), effective_map,
            ))
            models_value = [
                model.strip()
                for model in (effective_map.get(f"{prefix}_MODELS") or "").split(",")
                if model.strip()
            ]
            models_value = resolve_llm_channel_models(
                name, models_value, channel_names=resolve_llm_channel_names(effective_map),
                primary_model=effective_map.get("LITELLM_MODEL") or "",
                fallback_models=effective_map.get("LITELLM_FALLBACK_MODELS") or "",
            )
            if name.lower() == "anspire" and not models_value:
                models_value = [
                    (
                        effective_map.get("ANSPIRE_LLM_MODEL")
                        or ANSPIRE_LLM_MODEL_DEFAULT
                    ).strip()
                ]
            enabled_raw = effective_map.get(f"{prefix}_ENABLED")
            if name.lower() == "anspire" and not (enabled_raw or "").strip():
                enabled_raw = effective_map.get("ANSPIRE_LLM_ENABLED")
            enabled = parse_env_bool(enabled_raw, default=True)
            if not enabled:
                continue
            if is_reserved_hermes_name(name):
                if not is_supported_llm_channel_api_surface_value(api_surface_value):
                    issues.append(
                        {
                            "key": f"{prefix}_API_SURFACE",
                            "code": "invalid_api_surface",
                            "message": (
                                f"Unsupported LLM API surface '{api_surface_value}'. "
                                f"Supported: {', '.join(SUPPORTED_LLM_CHANNEL_API_SURFACES)}"
                            ),
                            "severity": "error",
                            "expected": ",".join(SUPPORTED_LLM_CHANNEL_API_SURFACES),
                            "actual": api_surface_value,
                        }
                    )
                    continue
                if normalize_llm_channel_api_surface(api_surface_value) == "responses":
                    issues.append(
                        {
                            "key": f"{prefix}_API_SURFACE",
                            "code": "hermes_responses_unsupported",
                            "message": "The reserved Hermes channel does not support the Responses API surface",
                            "severity": "error",
                            "expected": "chat_completions",
                            "actual": "responses",
                        }
                    )
                    continue
                result = parse_hermes_channel(
                    enabled=enabled,
                    protocol=protocol_value or HERMES_DEFAULT_PROTOCOL,
                    base_url=base_url_value or HERMES_DEFAULT_BASE_URL,
                    api_key=(effective_map.get(f"{prefix}_API_KEY") or "").strip(),
                    api_keys_raw=(effective_map.get(f"{prefix}_API_KEYS") or "").strip(),
                    extra_headers_raw=(effective_map.get(f"{prefix}_EXTRA_HEADERS") or "").strip(),
                    models=models_value or [HERMES_DEFAULT_MODEL],
                )
                for issue in result.issues:
                    issues.append(
                        {
                            "key": issue.field,
                            "code": issue.code,
                            "message": issue.message,
                            "severity": issue.severity,
                            "expected": "valid reserved Hermes channel",
                            "actual": "",
                        }
                    )
                if result.channel is not None and not result.issues:
                    validated_channels.append(result.channel)
                continue
            channel_issues = SystemConfigService._validate_llm_channel_definition(
                channel_name=name,
                protocol_value=protocol_value,
                api_surface_value=api_surface_value,
                base_url_value=base_url_value,
                api_key_value=api_key_value,
                model_values=models_value,
                enabled=enabled,
                field_prefix=prefix,
                require_complete=enabled,
            )
            issues.extend(channel_issues)
            if not any(issue.get("severity") == "error" for issue in channel_issues):
                resolved_protocol = resolve_llm_channel_protocol(
                    protocol_value,
                    base_url=base_url_value,
                    models=models_value,
                    channel_name=name,
                )
                validated_channels.append(
                    {
                        "name": name.lower(),
                        "protocol": resolved_protocol,
                        "api_surface": normalize_llm_channel_api_surface(api_surface_value),
                        "base_url": base_url_value,
                        "models": models_value,
                        "enabled": True,
                    }
                )

        for model, surfaces in find_llm_channel_surface_conflicts(validated_channels).items():
            issues.append(
                {
                    "key": "LLM_CHANNELS",
                    "code": "mixed_api_surfaces_for_route",
                    "message": (
                        f"LLM route alias '{model}' is declared with multiple API surfaces: "
                        f"{', '.join(surfaces)}"
                    ),
                    "severity": "error",
                    "expected": "one API surface per normalized route alias",
                    "actual": ",".join(surfaces),
                }
            )

        return issues

    @staticmethod
    def _collect_llm_channel_models_from_map(effective_map: Dict[str, str]) -> List[str]:
        """Collect normalized model names from channel-style env values."""
        raw_channels = resolve_llm_channel_names(effective_map)
        if not raw_channels:
            return []

        models: List[str] = []
        seen: Set[str] = set()
        for raw_name in raw_channels.split(","):
            name = raw_name.strip()
            if not name:
                continue

            prefix = f"LLM_{name.upper()}"
            enabled_raw = effective_map.get(f"{prefix}_ENABLED")
            if name.lower() == "anspire" and not (enabled_raw or "").strip():
                enabled_raw = effective_map.get("ANSPIRE_LLM_ENABLED")
            enabled = parse_env_bool(enabled_raw, default=True)
            if not enabled:
                continue

            base_url_value = resolve_llm_channel_base_url(name, effective_map.get(f"{prefix}_BASE_URL"))
            if name.lower() == "anspire" and not base_url_value:
                base_url_value = (
                    effective_map.get("ANSPIRE_LLM_BASE_URL")
                    or ANSPIRE_LLM_BASE_URL_DEFAULT
                ).strip()
            protocol_value = (effective_map.get(f"{prefix}_PROTOCOL") or "").strip()
            if name.lower() == "anspire" and not protocol_value:
                protocol_value = "openai"
            api_surface_value = (effective_map.get(f"{prefix}_API_SURFACE") or "").strip()
            raw_models = [
                model.strip()
                for model in (effective_map.get(f"{prefix}_MODELS") or "").split(",")
                if model.strip()
            ]
            raw_models = resolve_llm_channel_models(
                name, raw_models, channel_names=resolve_llm_channel_names(effective_map),
                primary_model=effective_map.get("LITELLM_MODEL") or "",
                fallback_models=effective_map.get("LITELLM_FALLBACK_MODELS") or "",
            )
            if name.lower() == "anspire" and not raw_models:
                raw_models = [
                    (
                        effective_map.get("ANSPIRE_LLM_MODEL")
                        or ANSPIRE_LLM_MODEL_DEFAULT
                    ).strip()
                ]
            if is_reserved_hermes_name(name):
                if (
                    not is_supported_llm_channel_api_surface_value(api_surface_value)
                    or normalize_llm_channel_api_surface(api_surface_value) == "responses"
                ):
                    continue
                result = parse_hermes_channel(
                    enabled=True,
                    protocol=protocol_value or HERMES_DEFAULT_PROTOCOL,
                    base_url=base_url_value or HERMES_DEFAULT_BASE_URL,
                    api_key=(effective_map.get(f"{prefix}_API_KEY") or "").strip(),
                    api_keys_raw=(effective_map.get(f"{prefix}_API_KEYS") or "").strip(),
                    extra_headers_raw=(effective_map.get(f"{prefix}_EXTRA_HEADERS") or "").strip(),
                    models=raw_models or [HERMES_DEFAULT_MODEL],
                )
                channel = result.channel or {}
                for model in channel.get("models") or []:
                    if model and model not in seen:
                        seen.add(model)
                        models.append(model)
                continue
            resolved_protocol = resolve_llm_channel_protocol(protocol_value, base_url=base_url_value, models=raw_models, channel_name=name)
            if (
                not is_supported_llm_channel_api_surface_value(api_surface_value)
                or find_incompatible_llm_channel_models(
                    raw_models,
                    resolved_protocol,
                    api_surface_value,
                    base_url_value,
                )
            ):
                continue
            for model in raw_models:
                normalized_model = normalize_llm_channel_model(model, resolved_protocol, base_url_value)
                if not normalized_model or normalized_model in seen:
                    continue
                seen.add(normalized_model)
                models.append(normalized_model)

        return models

    @staticmethod
    def _collect_hermes_channel_models_from_map(effective_map: Dict[str, str]) -> List[str]:
        """Collect valid reserved Hermes route aliases from channel-style env values."""
        raw_channels = resolve_llm_channel_names(effective_map)
        if not raw_channels:
            return []

        models: List[str] = []
        seen: Set[str] = set()
        for raw_name in raw_channels.split(","):
            name = raw_name.strip()
            if not is_reserved_hermes_name(name):
                continue

            prefix = f"LLM_{name.upper()}"
            enabled = parse_env_bool(effective_map.get(f"{prefix}_ENABLED"), default=True)
            if not enabled:
                continue

            api_surface_value = (effective_map.get(f"{prefix}_API_SURFACE") or "").strip()
            if (
                not is_supported_llm_channel_api_surface_value(api_surface_value)
                or normalize_llm_channel_api_surface(api_surface_value) == "responses"
            ):
                continue
            raw_models = SystemConfigService._split_csv(effective_map.get(f"{prefix}_MODELS") or "")
            result = parse_hermes_channel(
                enabled=True,
                protocol=(effective_map.get(f"{prefix}_PROTOCOL") or HERMES_DEFAULT_PROTOCOL).strip(),
                base_url=(effective_map.get(f"{prefix}_BASE_URL") or HERMES_DEFAULT_BASE_URL).strip(),
                api_key=(effective_map.get(f"{prefix}_API_KEY") or "").strip(),
                api_keys_raw=(effective_map.get(f"{prefix}_API_KEYS") or "").strip(),
                extra_headers_raw=(effective_map.get(f"{prefix}_EXTRA_HEADERS") or "").strip(),
                models=raw_models or [HERMES_DEFAULT_MODEL],
            )
            channel = result.channel or {}
            for model in channel.get("models") or []:
                if model and model not in seen:
                    seen.add(model)
                    models.append(model)
        return models

    @staticmethod
    def _collect_non_hermes_channel_models_from_map(effective_map: Dict[str, str]) -> List[str]:
        """Collect enabled non-Hermes channel route aliases from channel-style env values."""
        raw_channels = resolve_llm_channel_names(effective_map)
        if not raw_channels:
            return []
        models: List[str] = []
        seen: Set[str] = set()
        for raw_name in raw_channels.split(","):
            name = raw_name.strip()
            if not name or is_reserved_hermes_name(name):
                continue
            prefix = f"LLM_{name.upper()}"
            enabled_raw = effective_map.get(f"{prefix}_ENABLED")
            if name.lower() == "anspire" and not (enabled_raw or "").strip():
                enabled_raw = effective_map.get("ANSPIRE_LLM_ENABLED")
            if not parse_env_bool(enabled_raw, default=True):
                continue
            base_url_value = resolve_llm_channel_base_url(name, effective_map.get(f"{prefix}_BASE_URL"))
            if name.lower() == "anspire" and not base_url_value:
                base_url_value = (
                    effective_map.get("ANSPIRE_LLM_BASE_URL")
                    or ANSPIRE_LLM_BASE_URL_DEFAULT
                ).strip()
            protocol_value = (effective_map.get(f"{prefix}_PROTOCOL") or "").strip()
            if name.lower() == "anspire" and not protocol_value:
                protocol_value = "openai"
            api_surface_value = (effective_map.get(f"{prefix}_API_SURFACE") or "").strip()
            if not is_supported_llm_channel_api_surface_value(api_surface_value):
                continue
            raw_models = SystemConfigService._split_csv(effective_map.get(f"{prefix}_MODELS") or "")
            raw_models = resolve_llm_channel_models(
                name, raw_models, channel_names=resolve_llm_channel_names(effective_map),
                primary_model=effective_map.get("LITELLM_MODEL") or "",
                fallback_models=effective_map.get("LITELLM_FALLBACK_MODELS") or "",
            )
            if name.lower() == "anspire" and not raw_models:
                raw_models = [
                    (
                        effective_map.get("ANSPIRE_LLM_MODEL")
                        or ANSPIRE_LLM_MODEL_DEFAULT
                    ).strip()
                ]
            resolved_protocol = resolve_llm_channel_protocol(
                protocol_value,
                base_url=base_url_value,
                models=raw_models,
                channel_name=name,
            )
            if find_incompatible_llm_channel_models(
                raw_models,
                resolved_protocol,
                api_surface_value,
                base_url_value,
            ):
                continue
            for raw_model in raw_models:
                model = normalize_llm_channel_model(raw_model, resolved_protocol, base_url_value)
                if model and model not in seen:
                    seen.add(model)
                    models.append(model)
        return models

    @staticmethod
    def _collect_mixed_hermes_routes_from_map(effective_map: Dict[str, str]) -> Set[str]:
        hermes_routes = set(SystemConfigService._collect_hermes_channel_models_from_map(effective_map))
        non_hermes_routes = set(SystemConfigService._collect_non_hermes_channel_models_from_map(effective_map))
        return hermes_routes & non_hermes_routes

    @staticmethod
    def _matches_route_set(model: str, routes: Set[str]) -> bool:
        """Loose safety match for Hermes/provenance checks, not normal route availability."""
        return bool(route_identity_candidates(model) & set(routes or set()))

    @staticmethod
    def _matches_exact_route(model: str, routes: Set[str]) -> bool:
        """Match the Router's top-level model_name exactly for normal availability checks."""
        normalized_model = str(model or "").strip()
        return bool(normalized_model) and normalized_model in set(routes or set())

    @staticmethod
    def _uses_litellm_yaml(effective_map: Dict[str, str]) -> bool:
        """Return True when a usable LiteLLM YAML route takes precedence over channels."""
        config_path = (effective_map.get("LITELLM_CONFIG") or "").strip()
        if not config_path:
            return False
        return bool(get_configured_llm_models(Config._parse_litellm_yaml(config_path)))

    @staticmethod
    def _collect_yaml_models_from_map(effective_map: Dict[str, str]) -> List[str]:
        """Collect declared router model names from LiteLLM YAML config."""
        config_path = (effective_map.get("LITELLM_CONFIG") or "").strip()
        if not config_path:
            return []
        return get_configured_llm_models(Config._parse_litellm_yaml(config_path))

    @staticmethod
    def _has_legacy_key_for_provider(provider: str, effective_map: Dict[str, str]) -> bool:
        """Return True when legacy env config can still back the provider."""
        normalized_provider = canonicalize_llm_channel_protocol(provider)
        if normalized_provider == "gemini":
            return bool(
                (effective_map.get("GEMINI_API_KEYS") or "").strip()
                or (effective_map.get("GEMINI_API_KEY") or "").strip()
            )
        if normalized_provider == "vertex_ai":
            return bool(
                (effective_map.get("VERTEXAI_API_KEY") or "").strip()
                or (effective_map.get("VERTEXAI_PROJECT") or "").strip()
                or (effective_map.get("GOOGLE_CLOUD_PROJECT") or "").strip()
                or (effective_map.get("GCLOUD_PROJECT") or "").strip()
                or (effective_map.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
            )
        if normalized_provider == "anthropic":
            return bool(
                (effective_map.get("ANTHROPIC_API_KEYS") or "").strip()
                or (effective_map.get("ANTHROPIC_API_KEY") or "").strip()
            )
        if normalized_provider == "deepseek":
            return bool(
                (effective_map.get("DEEPSEEK_API_KEYS") or "").strip()
                or (effective_map.get("DEEPSEEK_API_KEY") or "").strip()
            )
        if normalized_provider == "openai":
            return bool(
                (effective_map.get("OPENAI_API_KEYS") or "").strip()
                or (effective_map.get("AIHUBMIX_KEY") or "").strip()
                or (effective_map.get("OPENAI_API_KEY") or "").strip()
                or (
                    SystemConfigService._anspire_legacy_llm_enabled(effective_map)
                    and (effective_map.get("ANSPIRE_API_KEYS") or "").strip()
                )
            )
        return False

    @staticmethod
    def _has_runtime_source_for_model(model: str, effective_map: Dict[str, str]) -> bool:
        """Whether the selected model still has a backing runtime source."""
        if not model or _uses_direct_env_provider(model):
            return True
        provider = _get_litellm_provider(model)
        return SystemConfigService._has_legacy_key_for_provider(provider, effective_map)

    @staticmethod
    def _validate_llm_runtime_selection(effective_map: Dict[str, str]) -> List[Dict[str, Any]]:
        """Validate selected primary/fallback/vision models against configured channels."""
        issues: List[Dict[str, Any]] = []

        available_models = (
            SystemConfigService._collect_yaml_models_from_map(effective_map)
            or SystemConfigService._collect_llm_channel_models_from_map(effective_map)
        )
        available_model_set = set(available_models)
        for key in ("LITELLM_MODEL", "LITELLM_FALLBACK_MODELS", "AGENT_LITELLM_MODEL", "VISION_MODEL"):
            for value in (effective_map.get(key) or "").split(","):
                model = value.strip()
                if model in available_model_set or model.partition("/")[0] not in BEDROCK_PROVIDERS:
                    continue
                with scoped_env_mapping({**os.environ, **effective_map}):
                    resolved = resolve_deployment(model)
                if isinstance(resolved, Unsupported) and resolved.reason == "endpoint_surface_mismatch":
                    issues.append({
                        "key": key, "code": resolved.reason, "message": resolved.detail,
                        "severity": "error", "expected": "compatible Bedrock model and API", "actual": model,
                    })
        hermes_route_set = set(SystemConfigService._collect_hermes_channel_models_from_map(effective_map))
        mixed_hermes_routes = SystemConfigService._collect_mixed_hermes_routes_from_map(effective_map)
        if not available_model_set:
            raw_channels = resolve_llm_channel_names(effective_map)
            if not raw_channels:
                return issues

            configured_agent_model_raw = (effective_map.get("AGENT_LITELLM_MODEL") or "").strip()
            configured_agent_model = normalize_agent_litellm_model(
                configured_agent_model_raw,
                configured_models=available_model_set,
            )
            primary_model = (effective_map.get("LITELLM_MODEL") or "").strip()
            if primary_model and not SystemConfigService._has_runtime_source_for_model(primary_model, effective_map):
                issues.append(
                    {
                        "key": "LITELLM_MODEL",
                        "code": "missing_runtime_source",
                        "message": (
                            "A primary model is selected, but no usable runtime source was found. "
                            "Enable at least one channel with available models, or provide the "
                            "matching provider API key so the model can be resolved."
                        ),
                        "severity": "error",
                        "expected": "enabled channel model or matching legacy API key",
                        "actual": primary_model,
                    }
                )

            if (
                configured_agent_model_raw
                and configured_agent_model
                and not SystemConfigService._has_runtime_source_for_model(
                    configured_agent_model,
                    effective_map,
                )
            ):
                issues.append(
                    {
                        "key": "AGENT_LITELLM_MODEL",
                        "code": "missing_runtime_source",
                        "message": (
                            "An Agent primary model is selected, but no usable runtime source was found. "
                            "Enable at least one channel with available models, or provide the "
                            "matching provider API key so the model can be resolved."
                        ),
                        "severity": "error",
                        "expected": "enabled channel model or matching legacy API key",
                        "actual": configured_agent_model,
                    }
                )
            elif (
                configured_agent_model_raw
                and configured_agent_model
                and SystemConfigService._matches_route_set(configured_agent_model, hermes_route_set)
                and not SystemConfigService._matches_route_set(configured_agent_model, mixed_hermes_routes)
            ):
                issues.append(
                    {
                        "key": "AGENT_LITELLM_MODEL",
                        "code": "explicit_agent_model_no_safe_deployment",
                        "message": (
                            "Hermes-only routes are not valid Agent models in Phase 3. "
                            "Choose a route with at least one non-Hermes deployment."
                        ),
                        "severity": "error",
                        "expected": "Agent-safe route with non-Hermes deployment",
                        "actual": configured_agent_model,
                    }
                )

            fallback_models = [
                model.strip()
                for model in (effective_map.get("LITELLM_FALLBACK_MODELS") or "").split(",")
                if model.strip()
            ]
            invalid_fallbacks = [
                model for model in fallback_models
                if not SystemConfigService._has_runtime_source_for_model(model, effective_map)
            ]
            if invalid_fallbacks:
                issues.append(
                    {
                        "key": "LITELLM_FALLBACK_MODELS",
                        "code": "missing_runtime_source",
                        "message": (
                            "Some fallback models do not have an enabled channel "
                            "or matching API key available"
                        ),
                        "severity": "error",
                        "expected": "enabled channel models or matching legacy API keys",
                        "actual": ", ".join(invalid_fallbacks[:3]),
                    }
                )

            vision_model = (effective_map.get("VISION_MODEL") or "").strip()
            if vision_model and SystemConfigService._matches_route_set(vision_model, hermes_route_set):
                issues.append(
                    {
                        "key": "VISION_MODEL",
                        "code": "hermes_vision_unsupported",
                        "message": (
                            "Hermes routes are not valid Vision models in Phase 3. "
                            "Choose a pure non-Hermes Vision-capable route."
                        ),
                        "severity": "error",
                        "expected": "pure non-Hermes Vision route",
                        "actual": vision_model,
                    }
                )
            elif vision_model and not SystemConfigService._has_runtime_source_for_model(vision_model, effective_map):
                issues.append(
                    {
                        "key": "VISION_MODEL",
                        "code": "missing_runtime_source",
                        "message": (
                            "A Vision model is selected, but there is no enabled channel "
                            "or matching API key available for it"
                        ),
                        "severity": "warning",
                        "expected": "enabled channel model or matching legacy API key",
                        "actual": vision_model,
                    }
                )

            return issues

        primary_model = (effective_map.get("LITELLM_MODEL") or "").strip()
        if SystemConfigService._matches_route_set(primary_model, mixed_hermes_routes):
            issues.append(
                {
                    "key": "LITELLM_MODEL",
                    "code": "mixed_hermes_route_unsupported",
                    "message": (
                        "Mixed Hermes/non-Hermes generation routes are not supported in Phase 3. "
                        "Choose a pure Hermes or pure non-Hermes route."
                    ),
                    "severity": "error",
                    "expected": "pure generation route",
                    "actual": primary_model,
                }
            )
        if (
            primary_model
            and not SystemConfigService._matches_exact_route(primary_model, available_model_set)
            and not _uses_direct_env_provider(primary_model)
        ):
            issues.append(
                {
                    "key": "LITELLM_MODEL",
                    "code": "unknown_model",
                    "message": (
                        "The selected primary model is not declared by the current enabled channels "
                        "or advanced model routing config. "
                        f"Available models: {', '.join(available_models[:6])}"
                    ),
                    "severity": "error",
                    "expected": "one configured channel model",
                    "actual": primary_model,
                }
            )

        configured_agent_model_raw = (effective_map.get("AGENT_LITELLM_MODEL") or "").strip()
        configured_agent_model = normalize_agent_litellm_model(
            configured_agent_model_raw,
            configured_models=available_model_set,
        )
        if (
            configured_agent_model_raw
            and configured_agent_model
            and not SystemConfigService._matches_exact_route(configured_agent_model, available_model_set)
            and not _uses_direct_env_provider(configured_agent_model)
        ):
            issues.append(
                {
                    "key": "AGENT_LITELLM_MODEL",
                    "code": "unknown_model",
                    "message": (
                        "The selected Agent primary model is not declared by the current enabled channels "
                        "or advanced model routing config. "
                        f"Available models: {', '.join(available_models[:6])}"
                    ),
                    "severity": "error",
                    "expected": "one configured channel model",
                    "actual": configured_agent_model,
                }
            )
        elif (
                configured_agent_model_raw
                and configured_agent_model
                and SystemConfigService._matches_route_set(configured_agent_model, hermes_route_set)
                and not SystemConfigService._matches_route_set(configured_agent_model, mixed_hermes_routes)
            ):
            issues.append(
                {
                    "key": "AGENT_LITELLM_MODEL",
                    "code": "explicit_agent_model_no_safe_deployment",
                    "message": (
                        "Hermes-only routes are not valid Agent models in Phase 3. "
                        "Choose a route with at least one non-Hermes deployment."
                    ),
                    "severity": "error",
                    "expected": "Agent-safe route with non-Hermes deployment",
                    "actual": configured_agent_model,
                }
            )

        fallback_models = [
            model.strip()
            for model in (effective_map.get("LITELLM_FALLBACK_MODELS") or "").split(",")
            if model.strip()
        ]
        mixed_fallbacks = [
            model for model in fallback_models
            if SystemConfigService._matches_route_set(model, mixed_hermes_routes)
        ]
        if mixed_fallbacks:
            issues.append(
                {
                    "key": "LITELLM_FALLBACK_MODELS",
                    "code": "mixed_hermes_route_unsupported",
                    "message": (
                        "Mixed Hermes/non-Hermes generation routes are not supported as fallback models in Phase 3."
                    ),
                    "severity": "error",
                    "expected": "pure generation fallback routes",
                    "actual": ", ".join(mixed_fallbacks[:3]),
                }
            )
        invalid_fallbacks = [
            model for model in fallback_models
            if not SystemConfigService._matches_exact_route(model, available_model_set)
            and not _uses_direct_env_provider(model)
        ]
        if invalid_fallbacks:
            issues.append(
                {
                    "key": "LITELLM_FALLBACK_MODELS",
                    "code": "unknown_model",
                    "message": (
                        "Fallback models include entries that are not declared by the current enabled channels "
                        "or advanced model routing config"
                    ),
                    "severity": "error",
                    "expected": ",".join(available_models[:6]),
                    "actual": ", ".join(invalid_fallbacks[:3]),
                }
            )

        vision_model = (effective_map.get("VISION_MODEL") or "").strip()
        if vision_model and SystemConfigService._matches_route_set(vision_model, hermes_route_set):
            issues.append(
                {
                    "key": "VISION_MODEL",
                    "code": "hermes_vision_unsupported",
                    "message": (
                        "Hermes routes are not valid Vision models in Phase 3. "
                        "Choose a pure non-Hermes Vision-capable route."
                    ),
                    "severity": "error",
                    "expected": "pure non-Hermes Vision route",
                    "actual": vision_model,
                }
            )
        elif (
            vision_model
            and not SystemConfigService._matches_exact_route(vision_model, available_model_set)
            and not _uses_direct_env_provider(vision_model)
        ):
            issues.append(
                {
                    "key": "VISION_MODEL",
                    "code": "unknown_model",
                    "message": (
                        "The selected Vision model is not declared by the current enabled channels "
                        "or advanced model routing config"
                    ),
                    "severity": "warning",
                    "expected": ",".join(available_models[:6]),
                    "actual": vision_model,
                }
            )

        return issues

    @staticmethod
    def _validate_llm_channel_definition(
        *,
        channel_name: str,
        protocol_value: str,
        api_surface_value: str,
        base_url_value: str,
        api_key_value: str,
        model_values: Sequence[str],
        enabled: bool,
        field_prefix: str,
        require_complete: bool,
    ) -> List[Dict[str, Any]]:
        """Validate one normalized LLM channel definition."""
        if not require_complete:
            return []

        issues, resolved_protocol = SystemConfigService._validate_llm_channel_connection(
            channel_name=channel_name,
            protocol_value=protocol_value,
            base_url_value=base_url_value,
            api_key_value=api_key_value,
            model_values=model_values,
            field_prefix=field_prefix,
            require_base_url=field_prefix == "test_channel" and any(
                model.partition("/")[0].lower() in BEDROCK_PROVIDERS for model in model_values
            ),
        )
        models_key = f"{field_prefix}_MODELS" if field_prefix != "test_channel" else "models"
        api_surface_key = (
            f"{field_prefix}_API_SURFACE"
            if field_prefix != "test_channel"
            else "api_surface"
        )
        canonical_api_surface = canonicalize_llm_channel_api_surface(api_surface_value)
        resolved_api_surface = normalize_llm_channel_api_surface(api_surface_value)
        if (
            canonical_api_surface
            and canonical_api_surface not in SUPPORTED_LLM_CHANNEL_API_SURFACES
        ):
            issues.append(
                {
                    "key": api_surface_key,
                    "code": "invalid_api_surface",
                    "message": (
                        f"Unsupported LLM API surface '{api_surface_value}'. "
                        f"Supported: {', '.join(SUPPORTED_LLM_CHANNEL_API_SURFACES)}"
                    ),
                    "severity": "error",
                    "expected": ",".join(SUPPORTED_LLM_CHANNEL_API_SURFACES),
                    "actual": api_surface_value,
                }
            )
        elif resolved_api_surface == "responses" and resolved_protocol != "openai":
            issues.append(
                {
                    "key": api_surface_key,
                    "code": "responses_requires_openai_protocol",
                    "message": "Responses API surface currently requires the openai protocol",
                    "severity": "error",
                    "expected": "openai",
                    "actual": resolved_protocol or protocol_value,
                }
            )
        elif resolved_api_surface == "responses" and is_reserved_hermes_name(channel_name):
            issues.append(
                {
                    "key": api_surface_key,
                    "code": "hermes_responses_unsupported",
                    "message": "The reserved Hermes channel does not support the Responses API surface",
                    "severity": "error",
                    "expected": "chat_completions",
                    "actual": resolved_api_surface,
                }
            )
        elif resolved_api_surface == "responses":
            incompatible_models = find_incompatible_llm_channel_models(
                list(model_values),
                resolved_protocol,
                resolved_api_surface,
                base_url_value,
            )
            if incompatible_models:
                issues.append(
                    {
                        "key": models_key,
                        "code": "responses_requires_openai_model_provider",
                        "message": (
                            "Responses requires a compatible OpenAI, Azure or Bedrock route. "
                            f"Incompatible models: {', '.join(incompatible_models[:3])}"
                        ),
                        "severity": "error",
                        "expected": "OpenAI-compatible model ID, Azure deployment or Bedrock Responses model",
                        "actual": ", ".join(incompatible_models[:3]),
                    }
                )

        if not issues and resolved_protocol == "openai":
            for raw_model in model_values:
                model = normalize_llm_channel_model(raw_model, resolved_protocol, base_url_value)
                if model.partition("/")[0] not in BEDROCK_PROVIDERS:
                    continue
                resolved = resolve_deployment(
                    model, api_base=base_url_value, api_surface=resolved_api_surface,
                    params={"_dsa_disable_env_expansion": True},
                )
                if isinstance(resolved, Unsupported):
                    issues.append({
                        "key": models_key, "code": resolved.reason, "message": resolved.detail,
                        "severity": "error", "expected": "compatible Bedrock model and endpoint",
                        "actual": raw_model,
                    })

        if not model_values:
            issues.append(
                {
                    "key": models_key,
                    "code": "missing_models",
                    "message": f"LLM channel '{channel_name}' requires at least one model",
                    "severity": "error",
                    "expected": "comma-separated model list",
                    "actual": "",
                }
            )
        elif not resolved_protocol:
            unresolved = [model for model in model_values if "/" not in model]
            if unresolved:
                issues.append(
                    {
                        "key": models_key,
                        "code": "missing_protocol",
                        "message": (
                            f"LLM channel '{channel_name}' uses bare model names. "
                            "Set PROTOCOL or add provider/model prefixes."
                        ),
                        "severity": "error",
                        "expected": "protocol or provider/model",
                        "actual": ", ".join(unresolved[:3]),
                    }
                )

        return issues

    @staticmethod
    def _validate_llm_channel_connection(
        *,
        channel_name: str,
        protocol_value: str,
        base_url_value: str,
        api_key_value: str,
        model_values: Sequence[str] = (),
        field_prefix: str,
        require_base_url: bool,
    ) -> Tuple[List[Dict[str, Any]], str]:
        """Validate connection-level fields shared by test and discovery flows."""
        issues: List[Dict[str, Any]] = []
        protocol_key = f"{field_prefix}_PROTOCOL" if field_prefix != "test_channel" else "protocol"
        base_url_key = f"{field_prefix}_BASE_URL" if field_prefix != "test_channel" else "base_url"
        api_key_key = f"{field_prefix}_API_KEY" if field_prefix != "test_channel" else "api_key"

        normalized_protocol = canonicalize_llm_channel_protocol(protocol_value)
        if normalized_protocol and normalized_protocol not in SUPPORTED_LLM_CHANNEL_PROTOCOLS:
            issues.append(
                {
                    "key": protocol_key,
                    "code": "invalid_protocol",
                    "message": (
                        f"Unsupported LLM channel protocol '{protocol_value}'. "
                        f"Supported: {', '.join(SUPPORTED_LLM_CHANNEL_PROTOCOLS)}"
                    ),
                    "severity": "error",
                    "expected": ",".join(SUPPORTED_LLM_CHANNEL_PROTOCOLS),
                    "actual": protocol_value,
                }
            )

        resolved_protocol = resolve_llm_channel_protocol(
            protocol_value,
            base_url=base_url_value,
            models=list(model_values) if model_values else None,
            channel_name=channel_name,
        )
        must_have_base_url = require_base_url or SystemConfigService._channel_requires_explicit_base_url(
            channel_name,
            resolved_protocol,
            models=model_values,
        )
        if must_have_base_url and not base_url_value.strip():
            issues.append(
                {
                    "key": base_url_key,
                    "code": "missing_base_url",
                    "message": (
                        f"LLM channel '{channel_name}' requires an explicit base URL "
                        "(e.g. https://your-relay/v1) so credentials are not sent to the wrong host"
                    ),
                    "severity": "error",
                    "expected": "http(s)://host/v1",
                    "actual": "",
                }
            )
        elif base_url_value and not SystemConfigService._is_valid_llm_base_url(base_url_value):
            issues.append(
                {
                    "key": base_url_key,
                    "code": "invalid_url",
                    "message": "LLM channel base URL must be a valid absolute URL",
                    "severity": "error",
                    "expected": "http(s)://host",
                    "actual": base_url_value,
                }
            )
        elif base_url_value and not SystemConfigService._is_safe_base_url(base_url_value):
            issues.append(
                {
                    "key": base_url_key,
                    "code": "ssrf_blocked",
                    "message": "LLM channel base URL points to a restricted address (cloud metadata services are not allowed)",
                    "severity": "error",
                    "expected": "publicly reachable or local LLM endpoint",
                    "actual": base_url_value,
                }
            )

        # Validate parsed key segments so that inputs like "," or " , " are
        # treated as empty (they produce zero usable keys after split+strip).
        _parsed_api_keys = [seg.strip() for seg in api_key_value.split(",") if seg.strip()]
        if not _parsed_api_keys and not channel_allows_empty_api_key(
            resolved_protocol, base_url_value, models=model_values or ()
        ):
            issues.append(
                {
                    "key": api_key_key,
                    "code": "missing_api_key",
                    "message": f"LLM channel '{channel_name}' requires an API key",
                    "severity": "error",
                    "expected": "non-empty API key",
                    "actual": api_key_value,
                }
            )
        return issues, resolved_protocol
