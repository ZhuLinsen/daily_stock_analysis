# -*- coding: utf-8 -*-
"""System configuration API schemas."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


_HTTP_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,128}$")
_MAX_EXTRA_HEADERS_COUNT = 20
_MAX_EXTRA_HEADERS_TOTAL_BYTES = 8192


def _validate_api_extra_headers(value: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
    """Validate API-submitted extra HTTP headers strictly without echoing secret values."""
    if value is None:
        return None
    if len(value) > _MAX_EXTRA_HEADERS_COUNT:
        raise ValueError(f"extra_headers may contain at most {_MAX_EXTRA_HEADERS_COUNT} headers")
    validated: Dict[str, str] = {}
    total_bytes = 0
    for raw_name, raw_val in value.items():
        if not isinstance(raw_name, str) or not isinstance(raw_val, str):
            raise ValueError("extra_headers keys and values must be strings")
        if any(ch in raw_name for ch in ("\r", "\n", "\x00")):
            raise ValueError("extra_headers contains invalid control characters in header name")
        clean_name = raw_name.strip()
        if not _HTTP_HEADER_NAME_RE.fullmatch(clean_name):
            raise ValueError("extra_headers contains an invalid HTTP header name")
        if any(ch in raw_val for ch in ("\r", "\n", "\x00")):
            raise ValueError(
                f"extra_headers header '{clean_name}' contains invalid control characters"
            )
        if raw_val.strip().lower().startswith("os.environ/"):
            raise ValueError(
                f"extra_headers header '{clean_name}' cannot use os.environ/ references in API requests"
            )
        total_bytes += len(clean_name.encode("utf-8")) + len(raw_val.encode("utf-8"))
        if total_bytes > _MAX_EXTRA_HEADERS_TOTAL_BYTES:
            raise ValueError(
                f"extra_headers total size exceeds {_MAX_EXTRA_HEADERS_TOTAL_BYTES} bytes"
            )
        validated[clean_name] = raw_val
    return validated

LLMCapabilityCheck = Literal["json", "tools", "vision", "stream"]
GenerationBackendSmokeMode = Literal["text", "json"]
GenerationBackendHealthStatus = Literal["not_tested", "passed", "failed", "skipped"]
NotificationTestChannel = Literal[
    "wechat",
    "feishu",
    "dingtalk",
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
]


class SystemConfigOption(BaseModel):
    """Select option metadata for frontend rendering."""

    label: str
    value: str


class SystemConfigDocLink(BaseModel):
    """Documentation link metadata for field help panels."""

    label: str
    href: str


class SystemConfigFieldSchema(BaseModel):
    """Metadata schema for a single config field."""

    key: str = Field(..., description="Configuration key name")
    title: Optional[str] = Field(None, description="Display title")
    description: Optional[str] = Field(None, description="Field description")
    category: Literal["base", "data_source", "ai_model", "notification", "system", "agent", "backtest", "uncategorized"]
    data_type: Literal["string", "integer", "number", "boolean", "array", "json", "time"]
    ui_control: Literal["text", "password", "number", "select", "textarea", "switch", "time"]
    is_sensitive: bool
    is_required: bool
    is_editable: bool
    default_value: Optional[str] = None
    options: List[str | SystemConfigOption] = Field(default_factory=list)
    validation: Dict[str, Any] = Field(default_factory=dict)
    display_order: int
    help_key: Optional[str] = Field(None, description="Stable localization key for detailed help content")
    examples: List[str] = Field(default_factory=list, description="Safe example values for help panels")
    docs: List[SystemConfigDocLink] = Field(default_factory=list, description="Related documentation links")
    warning_codes: List[str] = Field(default_factory=list, description="Stable warning identifiers for help panels")


class SystemConfigCategorySchema(BaseModel):
    """Category grouping metadata."""

    category: str
    title: str
    description: Optional[str] = None
    display_order: int
    fields: List[SystemConfigFieldSchema]


class SystemConfigSchemaResponse(BaseModel):
    """Metadata response for dynamic frontend rendering."""

    schema_version: str
    categories: List[SystemConfigCategorySchema]


class SystemConfigItem(BaseModel):
    """Config value entry with optional schema metadata."""

    model_config = ConfigDict(populate_by_name=True)

    key: str
    value: str
    raw_value_exists: bool
    is_masked: bool
    schema_: Optional[SystemConfigFieldSchema] = Field(default=None, alias="schema")


class SystemConfigResponse(BaseModel):
    """Read response for current configuration values."""

    config_version: str
    mask_token: str
    items: List[SystemConfigItem]
    llm_yaml_active: bool = False
    llm_model_providers: List[str] = Field(default_factory=list)
    updated_at: Optional[str] = None


class SetupStatusCheck(BaseModel):
    """One first-run setup readiness check."""

    key: str
    title: str
    category: Literal["base", "ai_model", "agent", "notification", "system"]
    required: bool
    status: Literal["configured", "inherited", "optional", "needs_action"]
    message: str
    next_step: Optional[str] = None
    title_en: Optional[str] = None
    message_en: Optional[str] = None
    next_step_en: Optional[str] = None


class SetupStatusResponse(BaseModel):
    """Read-only first-run setup status."""

    is_complete: bool
    ready_for_smoke: bool
    required_missing_keys: List[str] = Field(default_factory=list)
    next_step_key: Optional[str] = None
    checks: List[SetupStatusCheck] = Field(default_factory=list)


class GenerationBackendStatus(BaseModel):
    """Cheap status for one generation backend.

    ``health_status`` and ``last_error_*`` describe the current status request
    or the explicit smoke-test request only; they are not persisted history.
    """

    backend_id: str
    backend_type: Literal["litellm", "local_cli"]
    provider_id: str
    available: bool
    health_status: GenerationBackendHealthStatus = "not_tested"
    supports_json: bool
    supports_tools: bool
    supports_stream: bool
    supports_vision: bool
    is_primary: bool
    fallback_target: Optional[str] = None
    max_concurrency: int
    usage_available: bool
    last_error_code: Optional[str] = None
    last_error_message: Optional[str] = None


class GenerationBackendStatusResponse(BaseModel):
    """Generation backend status payload."""

    primary_backend_id: str
    fallback_backend_id: Optional[str] = None
    primary: GenerationBackendStatus
    fallback: Optional[GenerationBackendStatus] = None
    backends: List[GenerationBackendStatus] = Field(default_factory=list)


class AgentBackendStatusResponse(BaseModel):
    """Compatibility status for the selected Agent Chat backend."""

    backend: str
    available: bool
    experimental: bool
    version: Optional[str] = None
    error_code: Optional[str] = None
    message: Optional[str] = None


class ExportSystemConfigResponse(BaseModel):
    """Export payload for raw `.env` backups."""

    content: str
    config_version: str
    updated_at: Optional[str] = None


class SystemConfigUpdateItem(BaseModel):
    """Single key-value update item."""

    key: str
    value: str


class GenerationBackendStatusPreviewRequest(BaseModel):
    """Unsaved-draft preview request for generation backend status."""

    items: List[SystemConfigUpdateItem] = Field(default_factory=list)
    mask_token: str = "******"


class AgentBackendStatusPreviewRequest(BaseModel):
    """Unsaved-draft preview request for Agent Chat backend status."""

    items: List[SystemConfigUpdateItem] = Field(default_factory=list)
    mask_token: str = "******"


class TestGenerationBackendRequest(BaseModel):
    """Explicit generation backend smoke-test request."""

    backend_id: Optional[str] = None
    mode: GenerationBackendSmokeMode = "json"
    items: List[SystemConfigUpdateItem] = Field(default_factory=list)
    mask_token: str = "******"
    timeout_seconds: Optional[float] = Field(default=None, ge=1.0, le=3600.0)

    @field_validator("timeout_seconds", mode="before")
    @classmethod
    def _reject_bool_timeout(cls, value: Any) -> Any:
        # bool is an int subclass: without this guard True would be coerced
        # to 1.0 and silently become a 1-second timeout (#2966 review).
        if isinstance(value, bool):
            raise ValueError("timeout_seconds must be a number, not a boolean")
        return value


class TestGenerationBackendResponse(BaseModel):
    """Generation backend smoke-test result."""

    success: bool
    mode: GenerationBackendSmokeMode
    message: str
    status: GenerationBackendStatus


class UpdateSystemConfigRequest(BaseModel):
    """Update request payload."""

    config_version: str
    mask_token: str = "******"
    reload_now: bool = True
    items: List[SystemConfigUpdateItem] = Field(..., min_length=1)


class UpdateSystemConfigResponse(BaseModel):
    """Update operation result payload."""

    success: bool
    config_version: str
    applied_count: int
    skipped_masked_count: int
    reload_triggered: bool
    updated_keys: List[str]
    warnings: List[str] = Field(default_factory=list)


class ValidateSystemConfigRequest(BaseModel):
    """Validation request payload."""

    items: List[SystemConfigUpdateItem] = Field(..., min_length=1)


class ImportSystemConfigRequest(BaseModel):
    """Import request payload for raw `.env` backups."""

    config_version: str
    content: str
    reload_now: bool = True


class ConfigValidationIssue(BaseModel):
    """Validation issue details."""

    key: str
    code: str
    message: str
    severity: Literal["error", "warning"]
    expected: Optional[str] = None
    actual: Optional[str] = None


class ValidateSystemConfigResponse(BaseModel):
    """Validation result payload."""

    valid: bool
    issues: List[ConfigValidationIssue]


class TestLLMChannelRequest(BaseModel):
    """Request payload for testing one LLM channel."""

    name: str = "channel"
    protocol: str = "openai"
    api_surface: Literal["chat_completions", "responses"] = "chat_completions"
    base_url: str = ""
    api_key: str = ""
    models: List[str] = Field(default_factory=list)
    enabled: bool = True
    timeout_seconds: float = 20.0
    capability_checks: List[LLMCapabilityCheck] = Field(default_factory=list)
    use_saved_secret: bool = False
    extra_headers: Optional[Dict[str, str]] = None

    @field_validator("extra_headers")
    @classmethod
    def _validate_extra_headers(cls, value: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
        return _validate_api_extra_headers(value)


class LLMCapabilityCheckResult(BaseModel):
    """Runtime capability smoke result for one requested check."""

    status: Literal["passed", "failed", "skipped"]
    message: str
    error_code: Optional[str] = None
    stage: str
    retryable: bool = False
    latency_ms: Optional[int] = None
    details: Dict[str, Any] = Field(default_factory=dict)


class TestLLMChannelResponse(BaseModel):
    """Response payload for one LLM channel connectivity test."""

    success: bool
    message: str
    error: Optional[str] = None
    error_code: Optional[str] = None
    stage: Optional[str] = None
    retryable: Optional[bool] = None
    details: Dict[str, Any] = Field(default_factory=dict)
    resolved_protocol: Optional[str] = None
    resolved_api_surface: Optional[str] = None
    resolved_model: Optional[str] = None
    latency_ms: Optional[int] = None
    capability_results: Dict[str, LLMCapabilityCheckResult] = Field(default_factory=dict)


class NotificationTestAttempt(BaseModel):
    """One notification delivery attempt result."""

    channel: NotificationTestChannel
    success: bool
    message: str
    target: Optional[str] = None
    error_code: Optional[str] = None
    stage: str = "notification_send"
    retryable: bool = False
    latency_ms: Optional[int] = None
    http_status: Optional[int] = None


class TestNotificationChannelRequest(BaseModel):
    """Request payload for testing one notification channel."""

    channel: NotificationTestChannel
    items: List[SystemConfigUpdateItem] = Field(default_factory=list)
    mask_token: str = "******"
    title: str = Field(default="DSA 通知测试", min_length=1, max_length=80)
    content: str = Field(default="这是一条来自 DSA Web 设置页的通知测试消息。", min_length=1, max_length=1000)
    timeout_seconds: float = Field(default=20.0, ge=1.0, le=120.0)


class TestNotificationChannelResponse(BaseModel):
    """Response payload for one notification channel connectivity test."""

    success: bool
    message: str
    error_code: Optional[str] = None
    stage: Optional[str] = None
    retryable: bool = False
    latency_ms: Optional[int] = None
    attempts: List[NotificationTestAttempt] = Field(default_factory=list)


class DiscoverLLMChannelModelsRequest(BaseModel):
    """Request payload for discovering models from one LLM channel."""

    name: str = "channel"
    protocol: str = "openai"
    base_url: str = ""
    api_key: str = ""
    models: List[str] = Field(default_factory=list)
    timeout_seconds: float = 20.0
    use_saved_secret: bool = False
    extra_headers: Optional[Dict[str, str]] = None

    @field_validator("extra_headers")
    @classmethod
    def _validate_extra_headers(cls, value: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
        return _validate_api_extra_headers(value)


class DiscoverLLMChannelModelsResponse(BaseModel):
    """Response payload for one LLM channel model discovery request."""

    success: bool
    message: str
    error: Optional[str] = None
    error_code: Optional[str] = None
    stage: Optional[str] = None
    retryable: Optional[bool] = None
    details: Dict[str, Any] = Field(default_factory=dict)
    resolved_protocol: Optional[str] = None
    models: List[str] = Field(default_factory=list)
    latency_ms: Optional[int] = None


class SystemConfigValidationErrorResponse(BaseModel):
    """Error payload for failed update validation."""

    error: str
    message: str
    issues: List[ConfigValidationIssue]


class SystemConfigConflictResponse(BaseModel):
    """Error payload for optimistic lock conflict."""

    error: str
    message: str
    current_config_version: str
