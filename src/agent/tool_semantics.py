# -*- coding: utf-8 -*-
"""Agent P5 Tool Failure Context & DataQuality Semantic Layer (Issue #1655).

Runtime-neutral, stdlib-only semantic module owning:
- Five-dimensional ``DataQuality`` and generic ``DataValue[T]``
- Deterministic outcome classification (before serialization loses type info)
- Immutable 16-field ``ToolFailure`` and low-sensitivity ``ToolFailureFact``
- Ephemeral per-run HMAC-SHA256 ``failure_fingerprint`` over strictly allowlisted
  ``redacted_param_signature`` (zero raw stock codes, queries, holdings, or URLs)
- Fail-closed ``sanitize_failure_reason`` (<= 160 chars, anti-injection)
- Closed ``TrustedModelHintCode`` enum with static internal templates
- Deterministic ``DataDomain x TaskType -> DataImpact`` matrix
- Per-run ``ToolFailureLedger`` separating coarse fingerprint aggregation from
  exact-key retry budgets, cooldowns, and bounded LLM advisory projection
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
import hashlib
import hmac
import json
import math
import re
import secrets
import time
from typing import Any, Callable, Dict, Generic, Iterable, List, Mapping, Optional, Sequence, Tuple, TypeVar

T = TypeVar("T")

MAX_SANITIZED_REASON_CHARS = 160
MAX_ADVISORY_ENTRIES = 4
MAX_ADVISORY_CHARS = 1200
MAX_HANDOFF_FACTS = 16

ADVISORY_TOOL_FIELD = "_dsa_evidence_limitations"

# ---------------------------------------------------------------------------
# 1. Five-Dimensional DataQuality & DataValue[T]
# ---------------------------------------------------------------------------


class RetrievalStatus(str, Enum):
    OK = "ok"
    PROVIDER_FAILURE = "provider_failure"
    TIMEOUT = "timeout"
    RATE_LIMITED = "rate_limited"
    PARSE_ERROR = "parse_error"
    UNKNOWN = "unknown"


class DataAvailability(str, Enum):
    PRESENT = "present"
    MISSING = "missing"
    EMPTY = "empty"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


class DataFreshness(str, Enum):
    FRESH = "fresh"
    STALE = "stale"
    UNKNOWN = "unknown"


class DataProvenance(str, Enum):
    PRIMARY = "primary"
    FALLBACK = "fallback"
    CACHED = "cached"
    SYNTHETIC = "synthetic"
    MANUAL = "manual"
    UNKNOWN = "unknown"


class ConfidenceLevel(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class DataQuality:
    """Five independent dimensions describing observed tool/data quality."""

    retrieval_status: RetrievalStatus = RetrievalStatus.UNKNOWN
    availability: DataAvailability = DataAvailability.UNKNOWN
    freshness: DataFreshness = DataFreshness.UNKNOWN
    provenance: DataProvenance = DataProvenance.UNKNOWN
    confidence_level: ConfidenceLevel = ConfidenceLevel.UNKNOWN

    def to_dict(self) -> Dict[str, str]:
        return {
            "retrieval_status": self.retrieval_status.value,
            "availability": self.availability.value,
            "freshness": self.freshness.value,
            "provenance": self.provenance.value,
            "confidence_level": self.confidence_level.value,
        }


@dataclass(frozen=True)
class DataValue(Generic[T]):
    """Typed value wrapper pairing an observed result with its ``DataQuality``."""

    quality: DataQuality
    value: Optional[T] = None
    source: Optional[str] = None
    observed_at: Optional[str] = None
    freshness_seconds: Optional[int] = None
    error_ref: Optional[str] = None


# ---------------------------------------------------------------------------
# 2. Error Types, Impact Matrix & Trusted Model Hints
# ---------------------------------------------------------------------------


class ToolErrorType(str, Enum):
    SCOPE_VIOLATION = "scope_violation"
    VALIDATION_ERROR = "validation_error"
    UNKNOWN_TOOL = "unknown_tool"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"
    RATE_LIMITED = "rate_limited"
    PROVIDER_FAILURE = "provider_failure"
    PARSE_ERROR = "parse_error"
    UNKNOWN = "unknown"


class DataImpact(str, Enum):
    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    BLOCKING = "blocking"


_IMPACT_RANK: Dict[DataImpact, int] = {
    DataImpact.BLOCKING: 4,
    DataImpact.HIGH: 3,
    DataImpact.MEDIUM: 2,
    DataImpact.LOW: 1,
    DataImpact.NONE: 0,
}


class DataDomain(str, Enum):
    REALTIME_QUOTE = "realtime_quote"
    NEWS = "news"
    FINANCIALS = "financials"
    HISTORY_TECHNICAL = "history_technical"
    OTHER = "other"


class TaskType(str, Enum):
    INTRADAY_TRADING = "intraday_trading"
    SHORT_TERM_PRICE = "short_term_price"
    PURE_TECHNICAL = "pure_technical"
    EVENT_DRIVEN = "event_driven"
    LONG_TERM_FUNDAMENTAL = "long_term_fundamental"
    VALUATION = "valuation"
    GENERAL = "general"


class TrustedModelHintCode(str, Enum):
    DO_NOT_INFER_INTRADAY_TREND = "DO_NOT_INFER_INTRADAY_TREND"
    DISCLOSE_FALLBACK_SOURCE = "DISCLOSE_FALLBACK_SOURCE"
    LOWER_CONFIDENCE_FOR_STALE_DATA = "LOWER_CONFIDENCE_FOR_STALE_DATA"
    AVOID_PRECISE_VALUATION_WITH_MISSING_FINANCIALS = "AVOID_PRECISE_VALUATION_WITH_MISSING_FINANCIALS"
    REPORT_PROVIDER_FAILURE_NOT_NO_DATA = "REPORT_PROVIDER_FAILURE_NOT_NO_DATA"
    WAIT_FOR_CONFIRMATION_UNDER_CONFLICT = "WAIT_FOR_CONFIRMATION_UNDER_CONFLICT"
    DO_NOT_RETRY_NON_RETRIABLE = "DO_NOT_RETRY_NON_RETRIABLE"
    QUALIFY_PARTIAL_DATA = "QUALIFY_PARTIAL_DATA"


# Immutable internal templates — provider prose is NEVER interpolated here.
_TRUSTED_HINT_TEMPLATES: Mapping[TrustedModelHintCode, str] = {
    TrustedModelHintCode.DO_NOT_INFER_INTRADAY_TREND: (
        "Realtime quote evidence is unavailable; do not infer intraday price trend."
    ),
    TrustedModelHintCode.DISCLOSE_FALLBACK_SOURCE: (
        "Data came from a fallback source; disclose the fallback provenance and limitations."
    ),
    TrustedModelHintCode.LOWER_CONFIDENCE_FOR_STALE_DATA: (
        "Observed data is stale; lower conviction and avoid high-confidence short-term calls."
    ),
    TrustedModelHintCode.AVOID_PRECISE_VALUATION_WITH_MISSING_FINANCIALS: (
        "Financial data is unavailable or incomplete; avoid precise valuation claims."
    ),
    TrustedModelHintCode.REPORT_PROVIDER_FAILURE_NOT_NO_DATA: (
        "Retrieval failed due to a tool/provider error; report retrieval failure rather than claiming no data exists."
    ),
    TrustedModelHintCode.WAIT_FOR_CONFIRMATION_UNDER_CONFLICT: (
        "Observed evidence contains unresolved conflicts; qualify the view and wait for confirmation."
    ),
    TrustedModelHintCode.DO_NOT_RETRY_NON_RETRIABLE: (
        "This tool failure is non-retriable or exhausted its retry budget; do not repeat the same call."
    ),
    TrustedModelHintCode.QUALIFY_PARTIAL_DATA: (
        "Observed data is partial or incomplete; qualify conclusions and disclose missing fields."
    ),
}


def render_trusted_model_hint(code: TrustedModelHintCode) -> str:
    """Return the immutable internal prompt guidance for ``code``."""
    return _TRUSTED_HINT_TEMPLATES[code]


_TOOL_DOMAIN_MAP: Mapping[str, DataDomain] = {
    "get_realtime_quote": DataDomain.REALTIME_QUOTE,
    "search_stock_news": DataDomain.NEWS,
    "search_comprehensive_intel": DataDomain.NEWS,
    "get_stock_info": DataDomain.FINANCIALS,
    "get_daily_history": DataDomain.HISTORY_TECHNICAL,
    "analyze_trend": DataDomain.HISTORY_TECHNICAL,
    "analyze_pattern": DataDomain.HISTORY_TECHNICAL,
    "get_volume_analysis": DataDomain.HISTORY_TECHNICAL,
    "calculate_ma": DataDomain.HISTORY_TECHNICAL,
    "calculate_quant_factors": DataDomain.HISTORY_TECHNICAL,
    "get_chip_distribution": DataDomain.OTHER,
    "get_market_indices": DataDomain.OTHER,
    "get_sector_rankings": DataDomain.OTHER,
    "get_capital_flow": DataDomain.OTHER,
    "get_portfolio_snapshot": DataDomain.OTHER,
    "get_portfolio_risk_report": DataDomain.OTHER,
}

_TOOL_DEFAULT_AFFECTED_FIELDS: Mapping[str, Tuple[str, ...]] = {
    "get_realtime_quote": ("quote", "price", "intraday"),
    "search_stock_news": ("news",),
    "search_comprehensive_intel": ("news", "intelligence"),
    "get_stock_info": ("financials", "valuation"),
    "get_daily_history": ("daily_bars",),
    "analyze_trend": ("trend", "technical_indicators"),
    "analyze_pattern": ("candlestick_patterns",),
    "get_volume_analysis": ("volume",),
    "calculate_ma": ("moving_averages",),
    "calculate_quant_factors": ("quant_factors",),
    "get_chip_distribution": ("chip_distribution",),
    "get_market_indices": ("market_indices",),
    "get_sector_rankings": ("sector_rankings",),
    "get_capital_flow": ("capital_flow",),
    "get_portfolio_snapshot": ("portfolio",),
}

_DATA_IMPACT_MATRIX: Mapping[Tuple[DataDomain, TaskType], DataImpact] = {
    # Realtime quote
    (DataDomain.REALTIME_QUOTE, TaskType.INTRADAY_TRADING): DataImpact.BLOCKING,
    (DataDomain.REALTIME_QUOTE, TaskType.SHORT_TERM_PRICE): DataImpact.HIGH,
    (DataDomain.REALTIME_QUOTE, TaskType.PURE_TECHNICAL): DataImpact.HIGH,
    (DataDomain.REALTIME_QUOTE, TaskType.EVENT_DRIVEN): DataImpact.MEDIUM,
    (DataDomain.REALTIME_QUOTE, TaskType.LONG_TERM_FUNDAMENTAL): DataImpact.MEDIUM,
    (DataDomain.REALTIME_QUOTE, TaskType.VALUATION): DataImpact.MEDIUM,
    (DataDomain.REALTIME_QUOTE, TaskType.GENERAL): DataImpact.MEDIUM,
    # News
    (DataDomain.NEWS, TaskType.INTRADAY_TRADING): DataImpact.MEDIUM,
    (DataDomain.NEWS, TaskType.SHORT_TERM_PRICE): DataImpact.MEDIUM,
    (DataDomain.NEWS, TaskType.PURE_TECHNICAL): DataImpact.LOW,
    (DataDomain.NEWS, TaskType.EVENT_DRIVEN): DataImpact.HIGH,
    (DataDomain.NEWS, TaskType.LONG_TERM_FUNDAMENTAL): DataImpact.MEDIUM,
    (DataDomain.NEWS, TaskType.VALUATION): DataImpact.LOW,
    (DataDomain.NEWS, TaskType.GENERAL): DataImpact.MEDIUM,
    # Financials
    (DataDomain.FINANCIALS, TaskType.INTRADAY_TRADING): DataImpact.LOW,
    (DataDomain.FINANCIALS, TaskType.SHORT_TERM_PRICE): DataImpact.MEDIUM,
    (DataDomain.FINANCIALS, TaskType.PURE_TECHNICAL): DataImpact.LOW,
    (DataDomain.FINANCIALS, TaskType.EVENT_DRIVEN): DataImpact.MEDIUM,
    (DataDomain.FINANCIALS, TaskType.LONG_TERM_FUNDAMENTAL): DataImpact.HIGH,
    (DataDomain.FINANCIALS, TaskType.VALUATION): DataImpact.BLOCKING,
    (DataDomain.FINANCIALS, TaskType.GENERAL): DataImpact.MEDIUM,
    # Historical / technical
    (DataDomain.HISTORY_TECHNICAL, TaskType.INTRADAY_TRADING): DataImpact.HIGH,
    (DataDomain.HISTORY_TECHNICAL, TaskType.SHORT_TERM_PRICE): DataImpact.HIGH,
    (DataDomain.HISTORY_TECHNICAL, TaskType.PURE_TECHNICAL): DataImpact.BLOCKING,
    (DataDomain.HISTORY_TECHNICAL, TaskType.EVENT_DRIVEN): DataImpact.LOW,
    (DataDomain.HISTORY_TECHNICAL, TaskType.LONG_TERM_FUNDAMENTAL): DataImpact.MEDIUM,
    (DataDomain.HISTORY_TECHNICAL, TaskType.VALUATION): DataImpact.MEDIUM,
    (DataDomain.HISTORY_TECHNICAL, TaskType.GENERAL): DataImpact.MEDIUM,
    # Other required data
    (DataDomain.OTHER, TaskType.INTRADAY_TRADING): DataImpact.MEDIUM,
    (DataDomain.OTHER, TaskType.SHORT_TERM_PRICE): DataImpact.MEDIUM,
    (DataDomain.OTHER, TaskType.PURE_TECHNICAL): DataImpact.MEDIUM,
    (DataDomain.OTHER, TaskType.EVENT_DRIVEN): DataImpact.MEDIUM,
    (DataDomain.OTHER, TaskType.LONG_TERM_FUNDAMENTAL): DataImpact.MEDIUM,
    (DataDomain.OTHER, TaskType.VALUATION): DataImpact.MEDIUM,
    (DataDomain.OTHER, TaskType.GENERAL): DataImpact.MEDIUM,
}


def resolve_tool_domain(tool_name: str) -> DataDomain:
    return _TOOL_DOMAIN_MAP.get(str(tool_name or "").strip(), DataDomain.OTHER)


def normalize_task_type(value: Any, *, agent_name: Optional[str] = None) -> TaskType:
    """Resolve a validated internal ``TaskType`` deterministically (never guesses from market-open clock)."""
    if isinstance(value, TaskType):
        return value
    if isinstance(value, str):
        cleaned = value.strip().lower()
        for member in TaskType:
            if member.value == cleaned:
                return member
    role = str(agent_name or "").strip().lower()
    if role == "technical":
        return TaskType.PURE_TECHNICAL
    if role in {"intel", "intelligence", "news"}:
        return TaskType.EVENT_DRIVEN
    if role == "valuation":
        return TaskType.VALUATION
    return TaskType.GENERAL


def resolve_data_impact(
    tool_name: str,
    task_type: TaskType = TaskType.GENERAL,
    *,
    optional_field_only: bool = False,
) -> DataImpact:
    """Deterministically map ``(tool_name, task_type)`` to ``DataImpact``."""
    if optional_field_only:
        return DataImpact.NONE
    domain = resolve_tool_domain(tool_name)
    resolved_task = normalize_task_type(task_type)
    return _DATA_IMPACT_MATRIX.get((domain, resolved_task), DataImpact.MEDIUM)


# ---------------------------------------------------------------------------
# 3. Fail-Closed Reason Sanitization & Trusted Hint Selection
# ---------------------------------------------------------------------------

_STATIC_ERROR_REASONS: Mapping[ToolErrorType, str] = {
    ToolErrorType.SCOPE_VIOLATION: "Tool call rejected by stock scope guard",
    ToolErrorType.VALIDATION_ERROR: "Tool arguments failed validation",
    ToolErrorType.UNKNOWN_TOOL: "Tool not found in registry",
    ToolErrorType.CANCELLED: "Tool execution cancelled",
    ToolErrorType.TIMEOUT: "Provider request timed out",
    ToolErrorType.RATE_LIMITED: "Provider rate limit reached",
    ToolErrorType.PROVIDER_FAILURE: "Provider request failed",
    ToolErrorType.PARSE_ERROR: "Provider response could not be parsed",
    ToolErrorType.UNKNOWN: "Tool execution failed",
}

_STATIC_SCOPE_ERRORS = frozenset(
    {
        "stock_scope_violation",
        "stock_identity_unavailable",
        "stock_tool_contract_unknown",
        "stock_tool_unsupported",
    }
)

_SAFE_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SAFE_FIELD_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_SAFE_STOCK_ID_RE = re.compile(r"^[A-Za-z0-9._^-]{1,24}$")
_RESERVED_GUIDANCE_KEYS = frozenset(
    {
        ADVISORY_TOOL_FIELD,
        "trusted_model_hint_code",
        "model_hint",
        "hint_code",
    }
)
_DIAGNOSTIC_KEYS = frozenset(
    {
        "error",
        "error_message",
        "errors",
        "traceback",
        "exception",
        "diagnostic",
        "diagnostics",
    }
)
_RUNNER_TIMEOUT_RE = re.compile(r"^Tool execution timed out after \d+(?:\.\d+)?s$")


def safe_semantic_tool_name(tool_name: Any, *, is_known_tool: bool = True) -> str:
    """Return a validated registry tool identifier or the fixed ``unknown_tool`` sentinel."""
    if not is_known_tool or not isinstance(tool_name, str):
        return "unknown_tool"
    cleaned = tool_name.strip()
    if _SAFE_TOOL_NAME_RE.match(cleaned):
        return cleaned
    return "unknown_tool"


def _normalize_nonfinite(value: Any, *, _depth: int = 0) -> Any:
    """Recursively replace non-finite floats (NaN/+Inf/-Inf) with None for strict RFC 8259 JSON."""
    if _depth > 32:
        return None
    if isinstance(value, float):
        return None if (math.isnan(value) or math.isinf(value)) else value
    if isinstance(value, Mapping):
        return {
            str(k): _normalize_nonfinite(v, _depth=_depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_normalize_nonfinite(item, _depth=_depth + 1) for item in value]
    return value


def static_reason_for_error(error_type: ToolErrorType) -> str:
    return _STATIC_ERROR_REASONS.get(error_type, _STATIC_ERROR_REASONS[ToolErrorType.UNKNOWN])


def sanitize_failure_reason(
    raw_reason: Any,
    *,
    error_type: ToolErrorType = ToolErrorType.PROVIDER_FAILURE,
    allow_trusted_internal: bool = False,
    max_length: int = MAX_SANITIZED_REASON_CHARS,
) -> str:
    """Strictly fail-closed failure reason sanitizer capped at ``max_length`` (default 160 chars).

    Untrusted provider text ALWAYS maps to static internal category reasons.
    Even when ``allow_trusted_internal=True``, only the exact internal runner
    timeout grammar and fixed scope error codes pass through; every other input
    fails closed to ``static_reason_for_error(error_type)``.
    """
    cap = max(32, min(int(max_length), MAX_SANITIZED_REASON_CHARS))
    fallback = static_reason_for_error(error_type)[:cap]

    if not allow_trusted_internal or not isinstance(raw_reason, str):
        return fallback

    cleaned = raw_reason.strip()
    if not cleaned:
        return fallback

    if _RUNNER_TIMEOUT_RE.match(cleaned) or cleaned in _STATIC_SCOPE_ERRORS:
        return cleaned[:cap]
    return fallback


def select_trusted_model_hint_code(
    *,
    domain: DataDomain,
    quality: DataQuality,
    error_type: Optional[ToolErrorType],
    fallback_used: Optional[bool],
    retriable: bool,
    has_conflict: bool = False,
) -> TrustedModelHintCode:
    """Select an internal ``TrustedModelHintCode`` purely from internal enums/booleans."""
    if has_conflict:
        return TrustedModelHintCode.WAIT_FOR_CONFIRMATION_UNDER_CONFLICT

    if error_type is not None:
        if domain == DataDomain.REALTIME_QUOTE:
            return TrustedModelHintCode.DO_NOT_INFER_INTRADAY_TREND
        if domain == DataDomain.FINANCIALS:
            return TrustedModelHintCode.AVOID_PRECISE_VALUATION_WITH_MISSING_FINANCIALS
        if quality.retrieval_status in {
            RetrievalStatus.PROVIDER_FAILURE,
            RetrievalStatus.TIMEOUT,
            RetrievalStatus.RATE_LIMITED,
            RetrievalStatus.PARSE_ERROR,
        }:
            return TrustedModelHintCode.REPORT_PROVIDER_FAILURE_NOT_NO_DATA
        if not retriable:
            return TrustedModelHintCode.DO_NOT_RETRY_NON_RETRIABLE
        return TrustedModelHintCode.REPORT_PROVIDER_FAILURE_NOT_NO_DATA

    # Non-failure quality limitations
    if quality.freshness == DataFreshness.STALE:
        return TrustedModelHintCode.LOWER_CONFIDENCE_FOR_STALE_DATA
    if fallback_used is True or quality.provenance == DataProvenance.FALLBACK:
        return TrustedModelHintCode.DISCLOSE_FALLBACK_SOURCE
    if domain == DataDomain.FINANCIALS and quality.availability in {
        DataAvailability.MISSING,
        DataAvailability.PARTIAL,
    }:
        return TrustedModelHintCode.AVOID_PRECISE_VALUATION_WITH_MISSING_FINANCIALS
    if quality.availability in {DataAvailability.PARTIAL, DataAvailability.MISSING}:
        return TrustedModelHintCode.QUALIFY_PARTIAL_DATA
    return TrustedModelHintCode.QUALIFY_PARTIAL_DATA


def derive_quality_hint_codes(
    *,
    primary: TrustedModelHintCode,
    quality: DataQuality,
    fallback_used: Optional[bool],
    retriable: bool,
) -> Tuple[TrustedModelHintCode, ...]:
    """Derive deterministic ordered hint codes (primary + applicable secondary hints)."""
    codes: List[TrustedModelHintCode] = [primary]
    if quality.freshness == DataFreshness.STALE and TrustedModelHintCode.LOWER_CONFIDENCE_FOR_STALE_DATA not in codes:
        codes.append(TrustedModelHintCode.LOWER_CONFIDENCE_FOR_STALE_DATA)
    if (
        (fallback_used is True or quality.provenance == DataProvenance.FALLBACK)
        and TrustedModelHintCode.DISCLOSE_FALLBACK_SOURCE not in codes
    ):
        codes.append(TrustedModelHintCode.DISCLOSE_FALLBACK_SOURCE)
    if not retriable and TrustedModelHintCode.DO_NOT_RETRY_NON_RETRIABLE not in codes and quality.retrieval_status != RetrievalStatus.OK:
        codes.append(TrustedModelHintCode.DO_NOT_RETRY_NON_RETRIABLE)
    return tuple(codes)


# ---------------------------------------------------------------------------
# 4. Redacted Parameter Signature & Ephemeral HMAC-SHA256 Fingerprint
# ---------------------------------------------------------------------------

_ALLOWED_PROVIDERS = frozenset(
    {
        "akshare",
        "tushare",
        "efinance",
        "baostock",
        "yfinance",
        "pytdx",
        "longbridge",
        "tavily",
        "bocha",
        "serpapi",
        "brave",
        "searxng",
        "anspire",
        "minimax",
        "db_cache",
        "realtime_cache",
        "internal",
        "unknown",
    }
)


def normalize_provider_label(raw_provider: Any) -> str:
    if not isinstance(raw_provider, str):
        return "unknown"
    cleaned = raw_provider.strip().lower()
    if cleaned in _ALLOWED_PROVIDERS:
        return cleaned
    for known in _ALLOWED_PROVIDERS:
        if known != "unknown" and (cleaned.startswith(f"{known}_") or cleaned.startswith(f"{known}:")):
            return known
    return "unknown"


def _coarse_value_class(value: Any) -> str:
    # Always check bool BEFORE int!
    if isinstance(value, bool):
        return "bool"
    if value is None:
        return "none"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "dict"
    return "other"


def _coarse_market_group(stock_code: Any, resolved_identity: Any = None) -> str:
    if resolved_identity is not None:
        asset_type = getattr(resolved_identity, "asset_type", None)
        if str(asset_type or "").strip().lower() == "index":
            return "INDEX"
        market = str(getattr(resolved_identity, "market", "") or "").strip().upper()
        if market in {"CN", "A_SHARE"}:
            return "A_SHARE"
        if market in {"HK", "US", "JP", "KR", "TW"}:
            return market

    if not isinstance(stock_code, str):
        return "UNKNOWN"
    raw = stock_code.strip().upper()
    if not raw:
        return "UNKNOWN"
    if raw.startswith(("SH000", "SZ399", "CSI", "^")):
        return "INDEX"
    if raw.endswith(".HK") or (raw.startswith("HK") and raw[2:].isdigit()) or (raw.isdigit() and len(raw) == 5):
        return "HK"
    if raw.endswith((".SH", ".SZ", ".BJ", ".SS")) or (raw.isdigit() and len(raw) == 6):
        return "A_SHARE"
    if raw.endswith(".T"):
        return "JP"
    if raw.endswith((".KS", ".KQ")):
        return "KR"
    if raw.endswith((".TW", ".TWO")):
        return "TW"
    if re.fullmatch(r"[A-Z]{1,5}(?:[.-][A-Z]{1,2})?", raw):
        return "US"
    return "UNKNOWN"


def _coarse_time_bucket(arguments: Mapping[str, Any], registered_params: Optional[Iterable[str]]) -> str:
    allowed = set(registered_params) if registered_params is not None else {"days", "lookback_days", "period_days"}
    for key in ("days", "lookback_days", "period_days"):
        if key not in allowed or key not in arguments:
            continue
        raw = arguments.get(key)
        if isinstance(raw, bool):
            continue
        try:
            days = int(raw)
        except (TypeError, ValueError):
            continue
        if days <= 0:
            continue
        if days <= 10:
            return "1_10d"
        if days <= 60:
            return "11_60d"
        return "61_plus_d"
    return "unknown"


def build_redacted_param_signature(
    tool_name: str,
    arguments: Any,
    *,
    registered_param_names: Optional[Iterable[str]] = None,
    resolved_identity: Any = None,
) -> Dict[str, Any]:
    """Build a strictly allowlisted parameter signature containing ZERO raw user/stock/secret values."""
    args_map = arguments if isinstance(arguments, Mapping) else {}
    if registered_param_names is not None:
        allowed_keys = {str(k) for k in registered_param_names if isinstance(k, str)}
    else:
        allowed_keys = set()

    params: List[List[str]] = []
    for key in sorted(k for k in args_map.keys() if isinstance(k, str) and k in allowed_keys):
        params.append([key, _coarse_value_class(args_map.get(key))])

    stock_arg = args_map.get("stock_code") if "stock_code" in allowed_keys else None
    market_group = _coarse_market_group(stock_arg, resolved_identity=resolved_identity)
    time_bucket = _coarse_time_bucket(args_map, allowed_keys)
    return {
        "parameters": params,
        "market_group": market_group,
        "request_type": resolve_tool_domain(tool_name).value,
        "time_bucket": time_bucket,
    }


def compute_failure_fingerprint(
    secret: bytes,
    *,
    tool_name: str,
    provider: str,
    error_type: ToolErrorType,
    redacted_param_signature: Mapping[str, Any],
    is_known_tool: bool = True,
) -> str:
    """Compute HMAC-SHA256 digest over canonical redacted failure metadata."""
    if not isinstance(secret, (bytes, bytearray)) or len(secret) < 16:
        raise ValueError("HMAC fingerprint secret must be at least 16 bytes")
    canonical = json.dumps(
        [
            safe_semantic_tool_name(tool_name, is_known_tool=is_known_tool),
            normalize_provider_label(provider),
            error_type.value,
            dict(redacted_param_signature),
        ],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")
    return hmac.new(bytes(secret), canonical, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# 5. Deterministic Outcome Classification (Typed, Pre-Serialization)
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _classify_exception_type(
    exc_type_name: Optional[str],
    *,
    is_known_tool: bool = True,
) -> ToolErrorType:
    name = str(exc_type_name or "").strip().lower()
    if not name:
        return ToolErrorType.PROVIDER_FAILURE
    if "timeout" in name:
        return ToolErrorType.TIMEOUT
    if "cancel" in name:
        return ToolErrorType.CANCELLED
    if "jsondecode" in name or "parse" in name:
        return ToolErrorType.PARSE_ERROR
    if "ratelimit" in name or "toomanyrequests" in name:
        return ToolErrorType.RATE_LIMITED
    if name in {"keyerror"} and not is_known_tool:
        return ToolErrorType.UNKNOWN_TOOL
    if name in {"typeerror", "valueerror", "validationerror"}:
        return ToolErrorType.VALIDATION_ERROR
    return ToolErrorType.PROVIDER_FAILURE


def _extract_structured_error_type(payload: Mapping[str, Any]) -> ToolErrorType:
    # Check strictly structured flags/codes — never regex-guess from arbitrary provider prose,
    # and guard scalar types so dict/list-valued provider fields never crash membership checks.
    if payload.get("timeout") is True:
        return ToolErrorType.TIMEOUT
    raw_code = payload.get("error_type")
    if not isinstance(raw_code, str) or not raw_code.strip():
        raw_code = payload.get("error_code")
    explicit_code = raw_code.strip().lower() if isinstance(raw_code, str) else ""
    if explicit_code in {"timeout", "timed_out"}:
        return ToolErrorType.TIMEOUT
    status_code = payload.get("status_code")
    if explicit_code in {"rate_limited", "rate_limit", "http_429", "429"} or (
        not isinstance(status_code, bool) and status_code == 429
    ):
        return ToolErrorType.RATE_LIMITED
    if explicit_code in {"parse_error", "decode_error"}:
        return ToolErrorType.PARSE_ERROR
    if explicit_code in {"validation_error", "invalid_arguments"}:
        return ToolErrorType.VALIDATION_ERROR
    if explicit_code in {"unknown_tool", "tool_not_found"}:
        return ToolErrorType.UNKNOWN_TOOL
    raw_err = payload.get("error")
    if explicit_code in _STATIC_SCOPE_ERRORS or (
        isinstance(raw_err, str) and raw_err in _STATIC_SCOPE_ERRORS
    ):
        return ToolErrorType.SCOPE_VIOLATION
    if isinstance(raw_err, str) and raw_err.startswith("Tool '") and "not found" in raw_err:
        return ToolErrorType.UNKNOWN_TOOL
    return ToolErrorType.PROVIDER_FAILURE


def _error_type_to_retrieval_status(error_type: ToolErrorType) -> RetrievalStatus:
    return {
        ToolErrorType.TIMEOUT: RetrievalStatus.TIMEOUT,
        ToolErrorType.RATE_LIMITED: RetrievalStatus.RATE_LIMITED,
        ToolErrorType.PARSE_ERROR: RetrievalStatus.PARSE_ERROR,
        ToolErrorType.PROVIDER_FAILURE: RetrievalStatus.PROVIDER_FAILURE,
        ToolErrorType.SCOPE_VIOLATION: RetrievalStatus.UNKNOWN,
        ToolErrorType.VALIDATION_ERROR: RetrievalStatus.UNKNOWN,
        ToolErrorType.UNKNOWN_TOOL: RetrievalStatus.UNKNOWN,
        ToolErrorType.CANCELLED: RetrievalStatus.UNKNOWN,
        ToolErrorType.UNKNOWN: RetrievalStatus.UNKNOWN,
    }.get(error_type, RetrievalStatus.UNKNOWN)


def classify_tool_outcome(
    *,
    tool_name: str,
    raw_result: Any,
    ok: bool,
    timed_out: bool = False,
    guard_result: Optional[Mapping[str, Any]] = None,
    exception_type_name: Optional[str] = None,
    observed_at: Optional[str] = None,
    is_known_tool: bool = True,
) -> Tuple[DataValue[Any], Optional[ToolErrorType], Optional[bool], Tuple[str, ...]]:
    """Classify a tool execution outcome before serialization into ``DataValue`` & failure metadata.

    Returns ``(data_value, error_type, fallback_used, affected_fields)``.
    Conservative policy: requires affirmative structured metadata for freshness and provenance;
    failed retrieval leaves availability ``unknown`` rather than claiming missing/empty data.
    """
    obs_at = observed_at or _utc_now_iso()
    safe_tool = safe_semantic_tool_name(tool_name, is_known_tool=is_known_tool)
    default_fields = _TOOL_DEFAULT_AFFECTED_FIELDS.get(
        safe_tool,
        ("tool",) if safe_tool == "unknown_tool" else (safe_tool,),
    )
    payload = raw_result if isinstance(raw_result, Mapping) else None
    raw_source = payload.get("source") if payload else None
    provider = normalize_provider_label(raw_source or (payload.get("provider") if payload else None))

    # 1. Guard rejection
    if guard_result is not None:
        quality = DataQuality(
            retrieval_status=RetrievalStatus.UNKNOWN,
            availability=DataAvailability.UNKNOWN,
            freshness=DataFreshness.UNKNOWN,
            provenance=DataProvenance.UNKNOWN,
            confidence_level=ConfidenceLevel.UNKNOWN,
        )
        return (
            DataValue(quality=quality, value=None, source="internal", observed_at=obs_at),
            ToolErrorType.SCOPE_VIOLATION,
            None,
            default_fields,
        )

    # 2. Runner-enforced timeout
    if timed_out:
        prov = DataProvenance.PRIMARY if provider != "unknown" else DataProvenance.UNKNOWN
        quality = DataQuality(
            retrieval_status=RetrievalStatus.TIMEOUT,
            availability=DataAvailability.UNKNOWN,
            freshness=DataFreshness.UNKNOWN,
            provenance=prov,
            confidence_level=ConfidenceLevel.UNKNOWN,
        )
        return (
            DataValue(quality=quality, value=None, source=provider, observed_at=obs_at),
            ToolErrorType.TIMEOUT,
            False,
            default_fields,
        )

    # 3. Uncaught exception or explicit failure (ok=False)
    if not ok:
        if exception_type_name:
            error_type = _classify_exception_type(
                exception_type_name,
                is_known_tool=is_known_tool,
            )
        elif payload is not None:
            error_type = _extract_structured_error_type(payload)
        else:
            error_type = ToolErrorType.PROVIDER_FAILURE

        retrieval = _error_type_to_retrieval_status(error_type)
        provenance = DataProvenance.UNKNOWN
        raw_prov = payload.get("provenance") if payload is not None else None
        if isinstance(raw_prov, str) and raw_prov in {p.value for p in DataProvenance}:
            provenance = DataProvenance(raw_prov)
        elif provider not in {"unknown", "internal"}:
            provenance = DataProvenance.PRIMARY

        fallback_used: Optional[bool] = (
            payload.get("fallback_used")
            if payload is not None and isinstance(payload.get("fallback_used"), bool)
            else None
        )
        quality = DataQuality(
            retrieval_status=retrieval,
            availability=DataAvailability.UNKNOWN,
            freshness=DataFreshness.UNKNOWN,
            provenance=provenance,
            confidence_level=ConfidenceLevel.UNKNOWN,
        )
        return (
            DataValue(quality=quality, value=None, source=provider, observed_at=obs_at),
            error_type,
            fallback_used,
            default_fields,
        )

    # 4. Successful retrieval (ok=True) — inspect structured quality metadata conservatively
    if payload is None:
        if raw_result is None:
            availability = DataAvailability.UNKNOWN
        elif isinstance(raw_result, list) and len(raw_result) == 0:
            availability = DataAvailability.EMPTY
        else:
            availability = DataAvailability.PRESENT
        quality = DataQuality(
            retrieval_status=RetrievalStatus.OK,
            availability=availability,
            freshness=DataFreshness.UNKNOWN,
            provenance=DataProvenance.UNKNOWN,
            confidence_level=ConfidenceLevel.UNKNOWN,
        )
        return (
            DataValue(quality=quality, value=raw_result, source="unknown", observed_at=obs_at),
            None,
            None,
            (),
        )

    # Provenance (affirmative metadata only)
    fallback_used_opt: Optional[bool] = (
        payload.get("fallback_used") if isinstance(payload.get("fallback_used"), bool) else None
    )
    explicit_prov = payload.get("provenance")
    source_lower = str(raw_source or "").strip().lower()
    if isinstance(explicit_prov, str) and explicit_prov in {p.value for p in DataProvenance}:
        provenance = DataProvenance(explicit_prov)
    elif fallback_used_opt is True or "fallback" in source_lower:
        provenance = DataProvenance.FALLBACK
        fallback_used_opt = True
    elif payload.get("cache_hit") is True or "cache" in source_lower:
        provenance = DataProvenance.CACHED
    elif provider not in {"unknown", "internal"}:
        provenance = DataProvenance.PRIMARY
    else:
        provenance = DataProvenance.UNKNOWN

    # Freshness (affirmative metadata only)
    explicit_fresh = payload.get("freshness")
    is_stale_flag = any(
        payload.get(k) is True for k in ("is_stale", "price_stale", "fx_stale", "stale", "is_stale_for_session")
    ) or "stale" in source_lower
    is_fresh_flag = any(
        payload.get(k) is False for k in ("is_stale", "price_stale", "stale")
    ) or payload.get("is_fresh") is True
    if isinstance(explicit_fresh, str) and explicit_fresh in {f.value for f in DataFreshness}:
        freshness = DataFreshness(explicit_fresh)
    elif is_stale_flag:
        freshness = DataFreshness.STALE
    elif is_fresh_flag:
        freshness = DataFreshness.FRESH
    else:
        freshness = DataFreshness.UNKNOWN

    # Availability & partial markers (preserve numeric 0 and False as valid values!)
    affected: List[str] = []
    explicit_avail = payload.get("availability")
    fund_ctx = payload.get("fundamental_context")
    fund_status = fund_ctx.get("status") if isinstance(fund_ctx, Mapping) else None
    fund_degraded = fund_status in {"partial", "failed"}
    is_partial = (
        payload.get("partial_cache") is True
        or payload.get("status") == "partial"
        or bool(payload.get("errors"))
        or (isinstance(payload.get("risk"), Mapping) and bool(payload["risk"].get("error")))
        or fund_degraded
    )
    if is_partial:
        if isinstance(payload.get("risk"), Mapping) and payload["risk"].get("error"):
            affected.append("risk")
        if fund_degraded:
            affected.extend(["financials", "valuation"])
        if not affected:
            affected.extend(default_fields)

    meta_keys = {
        "success",
        "source",
        "provider",
        "provenance",
        "freshness",
        "freshness_seconds",
        "is_stale",
        "is_fresh",
        "stale",
        "price_stale",
        "fx_stale",
        "fallback_used",
        "cache_hit",
        "status",
        "availability",
        "partial_cache",
        "errors",
    }
    substantive_values = [v for k, v in payload.items() if k not in meta_keys and k != "fundamental_context"]
    has_substantive_data = any(v is not None for v in substantive_values)

    results_count = payload.get("results_count")
    actual_records = payload.get("actual_records")
    is_zero_count = (
        (not isinstance(results_count, bool) and results_count == 0)
        or (not isinstance(actual_records, bool) and actual_records == 0)
    )

    if isinstance(explicit_avail, str) and explicit_avail in {a.value for a in DataAvailability}:
        availability = DataAvailability(explicit_avail)
    elif fund_status == "failed" and not has_substantive_data:
        availability = DataAvailability.MISSING
    elif is_partial:
        availability = DataAvailability.PARTIAL
    elif "results" in payload and isinstance(payload["results"], list):
        availability = DataAvailability.EMPTY if len(payload["results"]) == 0 else DataAvailability.PRESENT
    elif "data" in payload and isinstance(payload["data"], list):
        availability = DataAvailability.EMPTY if len(payload["data"]) == 0 else DataAvailability.PRESENT
    elif is_zero_count:
        availability = DataAvailability.EMPTY
    elif not payload:
        availability = DataAvailability.UNKNOWN
    elif has_substantive_data or (isinstance(fund_ctx, Mapping) and bool(fund_ctx)):
        availability = DataAvailability.PRESENT
    else:
        availability = DataAvailability.UNKNOWN

    # Conservative confidence derivation (stale always caps to low; unknown availability stays unknown)
    if freshness == DataFreshness.STALE:
        confidence = ConfidenceLevel.LOW
    elif availability == DataAvailability.MISSING:
        confidence = ConfidenceLevel.LOW
    elif availability == DataAvailability.PARTIAL or provenance == DataProvenance.FALLBACK:
        confidence = ConfidenceLevel.MEDIUM
    elif (
        availability in {DataAvailability.PRESENT, DataAvailability.EMPTY}
        and freshness == DataFreshness.FRESH
        and provenance == DataProvenance.PRIMARY
    ):
        confidence = ConfidenceLevel.HIGH
    elif availability in {DataAvailability.PRESENT, DataAvailability.EMPTY} and provenance == DataProvenance.CACHED:
        confidence = ConfidenceLevel.MEDIUM
    else:
        confidence = ConfidenceLevel.UNKNOWN

    raw_freshness_s = payload.get("freshness_seconds")
    freshness_seconds: Optional[int] = None
    if isinstance(raw_freshness_s, (int, float)) and not isinstance(raw_freshness_s, bool):
        try:
            fs_float = float(raw_freshness_s)
            if math.isfinite(fs_float) and fs_float >= 0:
                freshness_seconds = int(min(fs_float, 315360000.0))
        except (TypeError, ValueError, OverflowError):
            freshness_seconds = None

    quality = DataQuality(
        retrieval_status=RetrievalStatus.OK,
        availability=availability,
        freshness=freshness,
        provenance=provenance,
        confidence_level=confidence,
    )
    return (
        DataValue(
            quality=quality,
            value=raw_result,
            source=provider,
            observed_at=obs_at,
            freshness_seconds=freshness_seconds,
        ),
        None,
        fallback_used_opt,
        tuple(dict.fromkeys(affected)),
    )


# ---------------------------------------------------------------------------
# 6. Immutable ToolFailure, ToolFailureFact & Safe Model Envelopes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolFailure:
    """Immutable 16-field structured failure record (Issue #1655 P5)."""

    tool_name: str
    provider: str
    error_type: ToolErrorType
    sanitized_reason: str
    affected_fields: Tuple[str, ...]
    data_freshness: DataFreshness
    fallback_used: Optional[bool]
    data_impact: DataImpact
    trusted_model_hint_code: TrustedModelHintCode
    failure_fingerprint: str
    retry_count: int
    retry_budget: int
    first_seen_at: str
    last_seen_at: str
    suppressed_duplicates_count: int
    next_retry_after: Optional[str]

    def to_fact(
        self,
        *,
        quality: DataQuality = DataQuality(),
        resolved: bool = False,
    ) -> "ToolFailureFact":
        return ToolFailureFact(
            tool_name=safe_semantic_tool_name(self.tool_name),
            error_type=self.error_type.value,
            data_impact=self.data_impact.value,
            affected_fields=self.affected_fields,
            availability=quality.availability.value,
            freshness=self.data_freshness.value,
            provenance=quality.provenance.value,
            trusted_model_hint_code=self.trusted_model_hint_code.value,
            retry_count=self.retry_count,
            retry_budget=self.retry_budget,
            suppressed_duplicates_count=self.suppressed_duplicates_count,
            fallback_used=self.fallback_used,
            resolved=resolved,
        )


@dataclass(frozen=True)
class ToolFailureFact:
    """Low-sensitivity cross-stage fact carried inside ``AgentRuntimeFacts``.

    Contains ZERO HMAC fingerprints, exact cache keys, provider reasons,
    timestamps, raw stock codes, or raw arguments.
    """

    tool_name: str
    error_type: Optional[str]
    data_impact: str
    affected_fields: Tuple[str, ...] = ()
    availability: str = DataAvailability.UNKNOWN.value
    freshness: str = DataFreshness.UNKNOWN.value
    provenance: str = DataProvenance.UNKNOWN.value
    trusted_model_hint_code: str = TrustedModelHintCode.REPORT_PROVIDER_FAILURE_NOT_NO_DATA.value
    retry_count: int = 0
    retry_budget: int = 0
    suppressed_duplicates_count: int = 0
    fallback_used: Optional[bool] = None
    resolved: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.tool_name, str) or not _SAFE_TOOL_NAME_RE.match(self.tool_name.strip()):
            raise ValueError("tool_name must be a valid snake_case tool identifier")
        if self.error_type is not None and self.error_type not in {e.value for e in ToolErrorType}:
            raise ValueError(f"invalid error_type: {self.error_type!r}")
        if self.data_impact not in {i.value for i in DataImpact}:
            raise ValueError(f"invalid data_impact: {self.data_impact!r}")
        if self.availability not in {a.value for a in DataAvailability}:
            raise ValueError(f"invalid availability: {self.availability!r}")
        if self.freshness not in {f.value for f in DataFreshness}:
            raise ValueError(f"invalid freshness: {self.freshness!r}")
        if self.provenance not in {p.value for p in DataProvenance}:
            raise ValueError(f"invalid provenance: {self.provenance!r}")
        if self.trusted_model_hint_code not in {h.value for h in TrustedModelHintCode}:
            raise ValueError(f"invalid trusted_model_hint_code: {self.trusted_model_hint_code!r}")
        if isinstance(self.affected_fields, (str, bytes)) or not isinstance(self.affected_fields, (tuple, list)):
            raise ValueError("affected_fields must be a tuple or list of field names")
        if not isinstance(self.resolved, bool):
            raise ValueError("resolved must be a bool")
        if self.fallback_used is not None and not isinstance(self.fallback_used, bool):
            raise ValueError("fallback_used must be a bool or None")
        for count_name in ("retry_count", "retry_budget", "suppressed_duplicates_count"):
            val = getattr(self, count_name)
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"{count_name} must be an int")
        clean_fields_list: List[str] = []
        for field_item in self.affected_fields:
            if not isinstance(field_item, str) or not _SAFE_FIELD_NAME_RE.match(field_item.strip()):
                raise ValueError(f"invalid affected_field identifier: {field_item!r}")
            clean_fields_list.append(field_item.strip())
        object.__setattr__(self, "tool_name", self.tool_name.strip())
        object.__setattr__(self, "affected_fields", tuple(dict.fromkeys(clean_fields_list))[:8])
        object.__setattr__(self, "retry_count", max(0, self.retry_count))
        object.__setattr__(self, "retry_budget", max(0, self.retry_budget))
        object.__setattr__(self, "suppressed_duplicates_count", max(0, self.suppressed_duplicates_count))

    def semantic_key(self) -> Tuple[str, Optional[str], str, str, str, str, str]:
        return (
            self.tool_name,
            self.error_type,
            self.data_impact,
            self.availability,
            self.freshness,
            self.provenance,
            self.trusted_model_hint_code,
        )


def _safe_stock_identifier(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if _SAFE_STOCK_ID_RE.match(cleaned):
        return cleaned
    return None


def _sanitize_success_tree(value: Any, *, _depth: int = 0) -> Tuple[Any, bool]:
    """Recursively strip reserved guidance keys and sanitize non-empty nested diagnostic fields.

    Returns ``(sanitized_value, changed)``. Legitimate data and news URLs pass through untouched.
    """
    if _depth > 24:
        return value, False
    if isinstance(value, Mapping):
        changed = False
        out: Dict[Any, Any] = {}
        for k, v in value.items():
            key_str = k if isinstance(k, str) else str(k)
            if key_str in _RESERVED_GUIDANCE_KEYS:
                changed = True
                continue
            if key_str in _DIAGNOSTIC_KEYS:
                if isinstance(v, list):
                    if v:
                        out[k] = [static_reason_for_error(ToolErrorType.PROVIDER_FAILURE)]
                        changed = True
                    else:
                        out[k] = []
                elif v not in (None, "", False, {}):
                    out[k] = static_reason_for_error(ToolErrorType.PROVIDER_FAILURE)
                    changed = True
                else:
                    out[k] = v
                continue
            child, child_changed = _sanitize_success_tree(v, _depth=_depth + 1)
            if child_changed:
                changed = True
            out[k] = child
        return out, changed
    if isinstance(value, list):
        changed = False
        items: List[Any] = []
        for elem in value:
            child, child_changed = _sanitize_success_tree(elem, _depth=_depth + 1)
            if child_changed:
                changed = True
            items.append(child)
        return items, changed
    return value, False


def build_safe_model_tool_result(
    *,
    raw_result: Any,
    raw_result_str: str,
    ok: bool,
    error_type: Optional[ToolErrorType],
    retriable: bool,
    timed_out: bool = False,
    guard_result: Optional[Mapping[str, Any]] = None,
) -> str:
    """Build a model-safe ``role="tool"`` content string without leaking raw provider errors.

    - For failures (``ok is False``): constructs a brand-new controlled JSON object
      (never copies arbitrary provider error fields, notes, URLs, credentials, or tracebacks).
    - For successes / partial successes (``ok is True``): recursively strips reserved model
      guidance keys and sanitizes non-empty diagnostic fields while preserving all valid data
      and legitimate news URLs.
    """
    if not ok:
        if guard_result is not None:
            envelope: Dict[str, Any] = {
                "error": sanitize_failure_reason(
                    guard_result.get("error"),
                    error_type=ToolErrorType.SCOPE_VIOLATION,
                    allow_trusted_internal=True,
                ),
                "retriable": False,
                "success": False,
            }
            for single_key in ("expected_stock_code", "requested_stock_code"):
                safe_code = _safe_stock_identifier(guard_result.get(single_key))
                if safe_code is not None:
                    envelope[single_key] = safe_code
            raw_allowed = guard_result.get("allowed_stock_codes")
            if isinstance(raw_allowed, (list, tuple)):
                safe_allowed = [
                    code
                    for item in raw_allowed
                    if (code := _safe_stock_identifier(item)) is not None
                ]
                envelope["allowed_stock_codes"] = safe_allowed
            return json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

        err_t = error_type or ToolErrorType.PROVIDER_FAILURE
        if timed_out:
            # Preserve internal runner timeout phrasing ("Tool execution timed out after X.XXs").
            raw_msg = None
            try:
                parsed = json.loads(raw_result_str)
                if isinstance(parsed, dict):
                    raw_msg = parsed.get("error")
            except (TypeError, ValueError):
                pass
            safe_error = sanitize_failure_reason(
                raw_msg,
                error_type=ToolErrorType.TIMEOUT,
                allow_trusted_internal=True,
            )
            envelope = {
                "error": safe_error,
                "retriable": False,
                "success": False,
                "timeout": True,
            }
            return json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

        envelope = {
            "error": static_reason_for_error(err_t),
            "retriable": bool(retriable),
            "success": False,
        }
        if err_t == ToolErrorType.TIMEOUT:
            envelope["timeout"] = True
        return json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    # Success path: recursively strip reserved guidance keys & sanitize non-empty diagnostic fields.
    if isinstance(raw_result, (Mapping, list)):
        cleaned, changed = _sanitize_success_tree(raw_result)
        if changed:
            try:
                normalized = _normalize_nonfinite(cleaned)
                return json.dumps(normalized, ensure_ascii=False, default=str, allow_nan=False)
            except (TypeError, ValueError, OverflowError):
                return json.dumps(
                    {"status": "partial", "warning": "Diagnostic fields sanitized"},
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )

    return raw_result_str


# ---------------------------------------------------------------------------
# 7. Per-Run ToolFailureLedger (Two-Key Separation & Bounded Advisory)
# ---------------------------------------------------------------------------

_NON_RETRIABLE_ERROR_TYPES = frozenset(
    {
        ToolErrorType.SCOPE_VIOLATION,
        ToolErrorType.VALIDATION_ERROR,
        ToolErrorType.UNKNOWN_TOOL,
        ToolErrorType.PARSE_ERROR,
        ToolErrorType.CANCELLED,
    }
)


def _extract_retry_after_seconds(raw_result: Any) -> Optional[float]:
    if not isinstance(raw_result, Mapping):
        return None
    val = raw_result.get("retry_after_seconds")
    if val is None:
        val = raw_result.get("retry_after")
    if val is None or isinstance(val, bool):
        return None
    try:
        secs = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(secs) or secs <= 0:
        return None
    return min(secs, 300.0)


@dataclass
class _ExactRetryState:
    attempts_failed: int = 0  # initial failure = 1; first failed retry = 2
    retry_budget: int = 1
    terminal: bool = False
    next_retry_mono: Optional[float] = None
    last_fingerprint: Optional[str] = None
    fingerprints: Tuple[str, ...] = ()
    last_raw_result_str: str = ""
    last_model_result_str: str = ""
    last_error_type: ToolErrorType = ToolErrorType.PROVIDER_FAILURE


@dataclass
class _LedgerFailureEntry:
    """Internal ledger wrapper keeping lifecycle metadata outside the 16-field ``ToolFailure``."""

    failure: ToolFailure
    quality: DataQuality
    resolved: bool = False


class ToolFailureLedger:
    """Per-run coordinator-owned ledger for P5 failure semantics and retry budgets.

    Separates:
    - Coarse HMAC ``failure_fingerprint`` (aggregates related failures & deduplicates advisories)
    - Exact request ``cache_key`` (controls per-request retry admission, cooldown, budget, and
      per-key quality limitation retirement)
    """

    def __init__(
        self,
        *,
        task_type: TaskType = TaskType.GENERAL,
        hmac_secret: Optional[bytes] = None,
        monotonic_fn: Optional[Callable[[], float]] = None,
        now_utc_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.task_type = normalize_task_type(task_type)
        self._secret = bytes(hmac_secret) if hmac_secret is not None else secrets.token_bytes(32)
        if len(self._secret) < 16:
            raise ValueError("hmac_secret must be at least 16 bytes")
        self._monotonic = monotonic_fn if monotonic_fn is not None else (lambda: time.monotonic())
        self._now_utc = now_utc_fn if now_utc_fn is not None else (lambda: datetime.now(timezone.utc))
        self._entries_by_fp: Dict[str, _LedgerFailureEntry] = {}
        self._unkeyed_active_fps: set[str] = set()
        self._quality_facts_by_key: Dict[str, ToolFailureFact] = {}
        self._unkeyed_quality_facts: Dict[Tuple[str, Optional[str], str, str, str, str, str], ToolFailureFact] = {}
        self._retry_by_key: Dict[str, _ExactRetryState] = {}

    def _all_active_quality_facts(self) -> List[ToolFailureFact]:
        facts = list(self._quality_facts_by_key.values())
        facts.extend(self._unkeyed_quality_facts.values())
        return facts

    def _project_fp_retry_counters(self, fingerprint: str, fallback_count: int, fallback_budget: int) -> Tuple[int, int]:
        """Project retry_count / retry_budget from active exact-key states sharing ``fingerprint``.

        Prevents one exhausted/terminal stock from showing ``retry=1/0`` while another stock
        sharing the same coarse fingerprint still has remaining retry eligibility.
        """
        matching = [
            st
            for st in self._retry_by_key.values()
            if fingerprint == st.last_fingerprint or fingerprint in st.fingerprints
        ]
        if not matching:
            return fallback_count, fallback_budget
        # Pick the most-eligible active state (if any can still retry, reflect its remaining budget);
        # otherwise reflect the active exhausted state cleanly without mixing count/budget across keys.
        eligible = [
            st
            for st in matching
            if not st.terminal and max(0, st.attempts_failed - 1) < st.retry_budget
        ]
        chosen = eligible[0] if eligible else matching[-1]
        return min(max(0, chosen.attempts_failed - 1), chosen.retry_budget), chosen.retry_budget

    @property
    def has_active_limitations(self) -> bool:
        if any(not entry.resolved for entry in self._entries_by_fp.values()):
            return True
        return bool(self._quality_facts_by_key or self._unkeyed_quality_facts)

    def is_resolved(self, fingerprint: str) -> bool:
        entry = self._entries_by_fp.get(fingerprint)
        return bool(entry is not None and entry.resolved)

    def _iso_from_offset(self, offset_seconds: float) -> str:
        ts = self._now_utc().timestamp() + offset_seconds
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _now_iso(self) -> str:
        return self._now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def default_retry_budget(
        *,
        error_type: ToolErrorType,
        timed_out_by_runner: bool,
        explicit_retriable: Optional[bool],
        is_side_effecting: bool,
    ) -> int:
        if timed_out_by_runner or explicit_retriable is False or is_side_effecting:
            return 0
        if error_type in _NON_RETRIABLE_ERROR_TYPES:
            return 0
        return 1

    def check_admission(
        self,
        cache_key: Optional[str],
    ) -> Tuple[bool, Optional[str], Optional[str], Optional[str]]:
        """Check whether an exact ``cache_key`` may execute now.

        Returns ``(allowed, suppressed_raw_str, suppressed_model_str, reason)``.
        Does NOT mutate retry counters; call :meth:`record_suppressed` if suppressed.
        """
        if not cache_key:
            return True, None, None, None
        state = self._retry_by_key.get(cache_key)
        if state is None:
            return True, None, None, None
        if state.terminal:
            return False, state.last_raw_result_str, state.last_model_result_str, "terminal"
        retries_used = max(0, state.attempts_failed - 1)
        if retries_used >= state.retry_budget:
            return False, state.last_raw_result_str, state.last_model_result_str, "budget_exhausted"
        if state.next_retry_mono is not None and self._monotonic() < state.next_retry_mono:
            return False, state.last_raw_result_str, state.last_model_result_str, "cooldown"
        return True, None, None, None

    def has_prior_active_failure(self, cache_key: Optional[str]) -> bool:
        if not cache_key:
            return False
        state = self._retry_by_key.get(cache_key)
        return state is not None and state.attempts_failed > 0

    def record_suppressed(self, cache_key: Optional[str]) -> Optional[ToolFailure]:
        """Increment ``suppressed_duplicates_count`` without consuming retry budget."""
        if not cache_key:
            return None
        state = self._retry_by_key.get(cache_key)
        if state is None or not state.last_fingerprint:
            return None
        entry = self._entries_by_fp.get(state.last_fingerprint)
        if entry is None:
            return None
        updated_failure = replace(
            entry.failure,
            last_seen_at=self._now_iso(),
            suppressed_duplicates_count=entry.failure.suppressed_duplicates_count + 1,
        )
        entry.failure = updated_failure
        return updated_failure

    def record_outcome(
        self,
        *,
        tool_name: str,
        arguments: Any,
        raw_result: Any,
        raw_result_str: str,
        ok: bool,
        timed_out: bool = False,
        cached: bool = False,
        guard_result: Optional[Mapping[str, Any]] = None,
        exception_type_name: Optional[str] = None,
        cache_key: Optional[str] = None,
        registered_param_names: Optional[Iterable[str]] = None,
        resolved_identity: Any = None,
        is_side_effecting: bool = False,
        is_known_tool: bool = True,
    ) -> Tuple[DataValue[Any], str, Optional[ToolFailure]]:
        """Record an accepted execution outcome on the coordinator thread.

        Returns ``(data_value, model_result_str, tool_failure_or_none)``.
        """
        now_iso = self._now_iso()
        safe_tool = safe_semantic_tool_name(tool_name, is_known_tool=is_known_tool)
        data_value, error_type, fallback_used, affected_fields = classify_tool_outcome(
            tool_name=safe_tool,
            raw_result=raw_result,
            ok=ok,
            timed_out=timed_out,
            guard_result=guard_result,
            exception_type_name=exception_type_name,
            observed_at=now_iso,
            is_known_tool=is_known_tool,
        )

        # Success path: clear active retry restriction on exact key, retain resolved negative sample,
        # retire prior quality limitation for this exact key, and record current quality limitations.
        if ok and error_type is None:
            if cache_key and cache_key in self._retry_by_key:
                prev_state = self._retry_by_key.pop(cache_key)
                candidate_fps = prev_state.fingerprints or (
                    (prev_state.last_fingerprint,) if prev_state.last_fingerprint else ()
                )
                for fp in candidate_fps:
                    entry = self._entries_by_fp.get(fp)
                    if entry is None:
                        continue
                    still_active = (fp in self._unkeyed_active_fps) or any(
                        fp == st.last_fingerprint or fp in st.fingerprints
                        for st in self._retry_by_key.values()
                    )
                    if not still_active:
                        entry.failure = replace(entry.failure, last_seen_at=now_iso)
                        entry.resolved = True
                    else:
                        proj_count, proj_budget = self._project_fp_retry_counters(
                            fp,
                            entry.failure.retry_count,
                            entry.failure.retry_budget,
                        )
                        entry.failure = replace(
                            entry.failure,
                            retry_count=proj_count,
                            retry_budget=proj_budget,
                        )

            quality = data_value.quality
            is_quality_limited = (
                quality.freshness == DataFreshness.STALE
                or quality.provenance == DataProvenance.FALLBACK
                or quality.availability in {DataAvailability.PARTIAL, DataAvailability.MISSING}
            )
            if is_quality_limited:
                domain = resolve_tool_domain(safe_tool)
                impact = resolve_data_impact(safe_tool, self.task_type)
                hint = select_trusted_model_hint_code(
                    domain=domain,
                    quality=quality,
                    error_type=None,
                    fallback_used=fallback_used,
                    retriable=True,
                )
                q_fact = ToolFailureFact(
                    tool_name=safe_tool,
                    error_type=None,
                    data_impact=impact.value,
                    affected_fields=affected_fields or _TOOL_DEFAULT_AFFECTED_FIELDS.get(safe_tool, ()),
                    availability=quality.availability.value,
                    freshness=quality.freshness.value,
                    provenance=quality.provenance.value,
                    trusted_model_hint_code=hint.value,
                    fallback_used=fallback_used,
                    resolved=False,
                )
                if cache_key:
                    self._quality_facts_by_key[cache_key] = q_fact
                else:
                    self._unkeyed_quality_facts[q_fact.semantic_key()] = q_fact
            elif cache_key:
                # Clean fresh/non-limited recovery retires prior quality limitation for this exact key.
                self._quality_facts_by_key.pop(cache_key, None)

            model_str = build_safe_model_tool_result(
                raw_result=raw_result,
                raw_result_str=raw_result_str,
                ok=True,
                error_type=None,
                retriable=True,
            )
            return data_value, model_str, None

        # Failure path
        err_t = error_type or ToolErrorType.PROVIDER_FAILURE
        explicit_retriable: Optional[bool] = None
        if isinstance(raw_result, Mapping) and isinstance(raw_result.get("retriable"), bool):
            explicit_retriable = raw_result.get("retriable")

        budget = self.default_retry_budget(
            error_type=err_t,
            timed_out_by_runner=timed_out,
            explicit_retriable=explicit_retriable,
            is_side_effecting=is_side_effecting,
        )

        # Preserve exact-key budget across alternating error categories (never reset budget on error switch).
        prev_exact = self._retry_by_key.get(cache_key) if cache_key else None
        effective_budget = min(prev_exact.retry_budget, budget) if prev_exact is not None else budget

        if cached:
            attempts_failed = prev_exact.attempts_failed if prev_exact is not None else 1
            retries_used = max(0, attempts_failed - 1)
        else:
            attempts_failed = (prev_exact.attempts_failed + 1) if prev_exact is not None else 1
            retries_used = max(0, attempts_failed - 1)

        effective_retriable = (
            not timed_out
            and explicit_retriable is not False
            and effective_budget > 0
            and retries_used < effective_budget
        )

        retry_after_s = _extract_retry_after_seconds(raw_result) if effective_retriable else None
        next_retry_mono = (self._monotonic() + retry_after_s) if retry_after_s is not None else None
        next_retry_iso = self._iso_from_offset(retry_after_s) if retry_after_s is not None else None

        if cached and prev_exact is not None and prev_exact.last_model_result_str:
            model_str = prev_exact.last_model_result_str
        else:
            model_str = build_safe_model_tool_result(
                raw_result=raw_result,
                raw_result_str=raw_result_str,
                ok=False,
                error_type=err_t,
                retriable=effective_retriable,
                timed_out=timed_out,
                guard_result=guard_result,
            )

        provider = normalize_provider_label(data_value.source)
        param_sig = build_redacted_param_signature(
            safe_tool,
            arguments,
            registered_param_names=registered_param_names,
            resolved_identity=resolved_identity,
        )
        fingerprint = compute_failure_fingerprint(
            self._secret,
            tool_name=safe_tool,
            provider=provider,
            error_type=err_t,
            redacted_param_signature=param_sig,
            is_known_tool=is_known_tool,
        )

        if cache_key:
            prior_fps = prev_exact.fingerprints if prev_exact is not None else ()
            all_fps = tuple(dict.fromkeys((*prior_fps, fingerprint)))
            self._retry_by_key[cache_key] = _ExactRetryState(
                attempts_failed=attempts_failed,
                retry_budget=effective_budget,
                terminal=(timed_out or explicit_retriable is False or effective_budget == 0),
                next_retry_mono=next_retry_mono,
                last_fingerprint=fingerprint,
                fingerprints=all_fps,
                last_raw_result_str=raw_result_str,
                last_model_result_str=model_str,
                last_error_type=err_t,
            )
        else:
            self._unkeyed_active_fps.add(fingerprint)

        domain = resolve_tool_domain(safe_tool)
        impact = resolve_data_impact(safe_tool, self.task_type)
        hint_code = select_trusted_model_hint_code(
            domain=domain,
            quality=data_value.quality,
            error_type=err_t,
            fallback_used=fallback_used,
            retriable=effective_retriable,
        )
        trusted_raw_reason: Any = None
        if guard_result is not None:
            trusted_raw_reason = guard_result.get("error")
        elif timed_out:
            try:
                parsed_timeout = json.loads(raw_result_str)
                if isinstance(parsed_timeout, dict):
                    trusted_raw_reason = parsed_timeout.get("error")
            except (TypeError, ValueError):
                trusted_raw_reason = None
        sanitized_reason = sanitize_failure_reason(
            trusted_raw_reason,
            error_type=err_t,
            allow_trusted_internal=(timed_out or guard_result is not None),
        )

        proj_count, proj_budget = self._project_fp_retry_counters(
            fingerprint,
            min(retries_used, effective_budget),
            effective_budget,
        )

        existing_entry = self._entries_by_fp.get(fingerprint)
        if existing_entry is None:
            record = ToolFailure(
                tool_name=safe_tool,
                provider=provider,
                error_type=err_t,
                sanitized_reason=sanitized_reason,
                affected_fields=affected_fields,
                data_freshness=data_value.quality.freshness,
                fallback_used=fallback_used,
                data_impact=impact,
                trusted_model_hint_code=hint_code,
                failure_fingerprint=fingerprint,
                retry_count=proj_count,
                retry_budget=proj_budget,
                first_seen_at=now_iso,
                last_seen_at=now_iso,
                suppressed_duplicates_count=1 if cached else 0,
                next_retry_after=next_retry_iso,
            )
            self._entries_by_fp[fingerprint] = _LedgerFailureEntry(
                failure=record,
                quality=data_value.quality,
                resolved=False,
            )
        else:
            existing = existing_entry.failure
            record = replace(
                existing,
                last_seen_at=now_iso,
                sanitized_reason=existing.sanitized_reason if cached else sanitized_reason,
                data_impact=impact,
                trusted_model_hint_code=hint_code,
                retry_count=proj_count,
                retry_budget=proj_budget,
                suppressed_duplicates_count=existing.suppressed_duplicates_count + (1 if cached else 0),
                next_retry_after=next_retry_iso,
            )
            existing_entry.failure = record
            existing_entry.quality = data_value.quality
            existing_entry.resolved = False

        linked_value = replace(data_value, error_ref=fingerprint)
        return linked_value, model_str, record

    def snapshot_failures(self) -> Tuple[ToolFailure, ...]:
        """Return all recorded 16-field ``ToolFailure`` snapshots (including resolved observations)."""
        return tuple(entry.failure for entry in self._entries_by_fp.values())

    def snapshot_facts(self) -> Tuple[ToolFailureFact, ...]:
        """Return bounded, low-sensitivity ``ToolFailureFact`` tuple for cross-stage handoff."""
        facts: List[ToolFailureFact] = [
            entry.failure.to_fact(quality=entry.quality, resolved=entry.resolved)
            for entry in self._entries_by_fp.values()
        ]
        facts.extend(self._all_active_quality_facts())
        return rank_and_bound_failure_facts(facts, limit=MAX_HANDOFF_FACTS)

    def format_advisory(
        self,
        *,
        upstream_facts: Sequence[ToolFailureFact] = (),
        max_entries: int = MAX_ADVISORY_ENTRIES,
        max_chars: int = MAX_ADVISORY_CHARS,
    ) -> str:
        """Render a bounded, prompt-safe advisory (<=4 entries, <=1,200 chars, zero fingerprints/raw args)."""
        active_facts: List[ToolFailureFact] = [
            entry.failure.to_fact(quality=entry.quality, resolved=False)
            for entry in self._entries_by_fp.values()
            if not entry.resolved
        ]
        active_facts.extend(self._all_active_quality_facts())
        active_facts.extend(
            f for f in upstream_facts if type(f) is ToolFailureFact and not f.resolved
        )
        return format_failure_facts_advisory(
            active_facts,
            max_entries=max_entries,
            max_chars=max_chars,
        )


def rank_and_bound_failure_facts(
    facts: Sequence[ToolFailureFact],
    *,
    limit: int = MAX_HANDOFF_FACTS,
) -> Tuple[ToolFailureFact, ...]:
    """Deduplicate by semantic key, rank by active/blocking/impact, and bound to ``limit``."""
    merged: Dict[Tuple[str, Optional[str], str, str, str, str, str], ToolFailureFact] = {}
    order: Dict[Tuple[str, Optional[str], str, str, str, str, str], int] = {}

    for idx, fact in enumerate(facts):
        if type(fact) is not ToolFailureFact:
            continue
        key = fact.semantic_key()
        prev = merged.get(key)
        if prev is None:
            merged[key] = fact
        else:
            merged_budget = min(prev.retry_budget, fact.retry_budget)
            merged_count = min(max(prev.retry_count, fact.retry_count), merged_budget)
            merged[key] = ToolFailureFact(
                tool_name=fact.tool_name,
                error_type=fact.error_type,
                data_impact=fact.data_impact,
                affected_fields=tuple(dict.fromkeys((*prev.affected_fields, *fact.affected_fields)))[:8],
                availability=fact.availability,
                freshness=fact.freshness,
                provenance=fact.provenance,
                trusted_model_hint_code=fact.trusted_model_hint_code,
                retry_count=merged_count,
                retry_budget=merged_budget,
                suppressed_duplicates_count=prev.suppressed_duplicates_count + fact.suppressed_duplicates_count,
                fallback_used=fact.fallback_used if fact.fallback_used is not None else prev.fallback_used,
                resolved=prev.resolved and fact.resolved,
            )
        order[key] = idx  # latest observation wins recency

    def _sort_key(item: ToolFailureFact) -> Tuple[int, int, int, str, str]:
        impact = DataImpact(item.data_impact)
        return (
            1 if item.resolved else 0,
            0 if impact == DataImpact.BLOCKING else 1,
            -_IMPACT_RANK.get(impact, 0),
            -order.get(item.semantic_key(), 0),
            item.tool_name,
        )

    ranked = sorted(merged.values(), key=_sort_key)
    return tuple(ranked[: max(0, min(int(limit), MAX_HANDOFF_FACTS))])


def format_failure_facts_advisory(
    facts: Sequence[ToolFailureFact],
    *,
    max_entries: int = MAX_ADVISORY_ENTRIES,
    max_chars: int = MAX_ADVISORY_CHARS,
) -> str:
    """Format active ``ToolFailureFact`` items into a bounded advisory with static hint templates."""
    active = [f for f in facts if type(f) is ToolFailureFact and not f.resolved]
    if not active:
        return ""

    bounded_entries = max(1, min(int(max_entries), MAX_ADVISORY_ENTRIES))
    ranked = rank_and_bound_failure_facts(active, limit=bounded_entries)
    if not ranked:
        return ""

    cap = max(120, min(int(max_chars), MAX_ADVISORY_CHARS))
    header = "[Tool evidence limitations]"
    blocks: List[str] = [header]
    total_len = len(header)

    for fact in ranked:
        hint_enum = TrustedModelHintCode(fact.trusted_model_hint_code)
        hint_text = render_trusted_model_hint(hint_enum)
        parts = [fact.tool_name]
        if fact.error_type:
            parts.append(fact.error_type)
        parts.append(f"availability={fact.availability}")
        if fact.freshness != DataFreshness.UNKNOWN.value:
            parts.append(f"freshness={fact.freshness}")
        if fact.provenance != DataProvenance.UNKNOWN.value:
            parts.append(f"provenance={fact.provenance}")
        line1 = " | ".join(parts)

        meta_parts = [f"impact={fact.data_impact}"]
        if fact.error_type:
            meta_parts.append(f"retry={fact.retry_count}/{fact.retry_budget}")
            if fact.suppressed_duplicates_count:
                meta_parts.append(f"suppressed={fact.suppressed_duplicates_count}")
        elif fact.affected_fields:
            meta_parts.append(f"affected={','.join(fact.affected_fields[:4])}")
        line2 = " | ".join(meta_parts)

        block = f"{line1}\n{line2}\n{hint_enum.value}: {hint_text}"
        sep = "\n\n"
        if total_len + len(sep) + len(block) > cap:
            # Drop lower-priority whole entries rather than truncating mid-instruction.
            break
        blocks.append(block)
        total_len += len(sep) + len(block)

    if len(blocks) <= 1:
        return ""
    return "\n\n".join(blocks)


def inject_advisory_into_call_messages(
    messages: Sequence[Dict[str, Any]],
    advisory: str,
) -> List[Dict[str, Any]]:
    """Build a temporary shallow-copied request view carrying ``advisory`` safely across all adapters.

    - Never mutates ``messages`` or its elements.
    - When ``advisory`` is empty, returns ``list(messages)`` unchanged.
    - If the last message has ``role == "tool"``, attaches ``ADVISORY_TOOL_FIELD`` on a copy of
      that final tool JSON payload (preserving parsed non-dict JSON types and normalizing NaN/Inf).
    - If the last message has ``role == "user"``, appends ``advisory`` to a copy of that user turn.
    """
    if not advisory or not messages:
        return list(messages)

    call_messages = list(messages)
    last = dict(call_messages[-1])
    role = last.get("role")

    if role == "tool":
        raw_content = last.get("content")
        parsed_ok = False
        parsed: Any = None
        if isinstance(raw_content, str):
            try:
                parsed = json.loads(raw_content)
                parsed_ok = True
            except (TypeError, ValueError):
                parsed_ok = False
        if parsed_ok and isinstance(parsed, dict):
            updated_payload = dict(parsed)
            updated_payload[ADVISORY_TOOL_FIELD] = advisory
        elif parsed_ok:
            updated_payload = {
                "result": parsed,
                ADVISORY_TOOL_FIELD: advisory,
            }
        else:
            updated_payload = {
                "result": raw_content,
                ADVISORY_TOOL_FIELD: advisory,
            }
        normalized_payload = _normalize_nonfinite(updated_payload)
        last["content"] = json.dumps(
            normalized_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        call_messages[-1] = last
        return call_messages

    if role == "user":
        content = last.get("content")
        if isinstance(content, str):
            last["content"] = f"{content}\n\n{advisory}" if content else advisory
            call_messages[-1] = last
            return call_messages
        if isinstance(content, list):
            last["content"] = [*content, {"type": "text", "text": f"\n\n{advisory}"}]
            call_messages[-1] = last
            return call_messages

    call_messages.append({"role": "user", "content": advisory})
    return call_messages
