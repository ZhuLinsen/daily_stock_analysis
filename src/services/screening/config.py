# -*- coding: utf-8 -*-
# Derived from AlphaSift revision 9f522747caafd3c0b1ddb7e14d5cf44c8580b6cf.
# Licensed under Apache-2.0 and modified for daily_stock_analysis.
"""Configuration."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from src.config import (
    is_supported_llm_channel_api_surface_value,
    find_incompatible_llm_channel_models,
    find_llm_channel_surface_conflicts,
    normalize_llm_channel_api_surface,
    normalize_llm_channel_model,
    resolve_llm_channel_base_url,
    resolve_llm_channel_models,
    resolve_llm_channel_api_keys,
    resolve_llm_channel_names,
    resolve_llm_channel_protocol,
    parse_env_int,
)
from src.llm.hermes import is_reserved_hermes_name

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_POST_ANALYZERS = ["scorecard"]
DEFAULT_LLM_MODEL = "gemini/gemini-4-hydrogen"
DEFAULT_SNAPSHOT_SOURCE_PRIORITY = ["sina", "efinance", "akshare_em", "em_datacenter"]
TUSHARE_FIRST_SOURCE_PRIORITY = ["tushare", "sina", "efinance", "akshare_em", "em_datacenter"]
_ENV_FILE_CACHE: dict[Path, tuple[tuple[int, int], dict[str, str]]] = {}
_APPLIED_ENV_FILE_VALUES: dict[str, str] = {}


def _load_env_file_values() -> dict[str, str]:
    """Collect .env values from the configured paths in priority order."""
    candidates = [
        *_env_file_candidates_from_env(),
        Path.cwd() / ".env",
        _PROJECT_ROOT / ".env",
    ]
    seen: set[Path] = set()
    file_values: dict[str, str] = {}
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen or not path.is_file():
            continue
        seen.add(resolved)
        for key, value in _read_env_file_values(path).items():
            file_values.setdefault(key, value)
    return file_values


def _read_env_file_values(path: Path) -> dict[str, str]:
    resolved = path.resolve()
    stat = path.stat()
    signature = (stat.st_mtime_ns, stat.st_size)
    cached = _ENV_FILE_CACHE.get(resolved)
    if cached is not None and cached[0] == signature:
        return dict(cached[1])

    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        cleaned = value.strip().strip("'\"")
        if cleaned == "":
            continue
        values.setdefault(key.strip(), cleaned)
    _ENV_FILE_CACHE[resolved] = (signature, dict(values))
    return values


def _apply_env_file_values(file_values: dict[str, str]) -> None:
    for key, old_value in list(_APPLIED_ENV_FILE_VALUES.items()):
        if os.environ.get(key) == old_value and file_values.get(key) != old_value:
            os.environ.pop(key, None)
        if os.environ.get(key) != old_value:
            _APPLIED_ENV_FILE_VALUES.pop(key, None)

    for key, value in file_values.items():
        if key not in os.environ:
            os.environ[key] = value
            _APPLIED_ENV_FILE_VALUES[key] = value


def _env_file_candidates_from_env() -> list[Path]:
    raw_values = [
        os.getenv("SCREENING_ENV_FILE", ""),
        os.getenv("SCREENING_ENV_FILES", ""),
    ]
    paths: list[Path] = []
    for raw in raw_values:
        for item in raw.replace(os.pathsep, ",").split(","):
            value = item.strip()
            if value:
                paths.append(Path(value))
    return paths


def _parse_bool_env(env: Mapping[str, str], name: str, default: bool) -> bool:
    value = env.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_csv_env(env: Mapping[str, str], name: str, default: list[str] | None = None) -> list[str]:
    value = env.get(name)
    if value is None:
        return list(default or [])
    if value.strip().lower() in {"", "0", "false", "none", "off"}:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _parse_optional_path_env(env: Mapping[str, str], name: str) -> Path | None:
    value = env.get(name, "").strip()
    return Path(value) if value else None


def _has_tushare_token(env: Mapping[str, str]) -> bool:
    return bool(
        env.get("TUSHARE_TOKEN", "").strip()
        or env.get("TUSHARE_API_TOKEN", "").strip()
    )


def _resolve_snapshot_source_priority(env: Mapping[str, str]) -> list[str]:
    explicit = env.get("SNAPSHOT_SOURCE_PRIORITY")
    if explicit is not None:
        return [s.strip() for s in explicit.split(",") if s.strip()]
    if _has_tushare_token(env):
        return list(TUSHARE_FIRST_SOURCE_PRIORITY)
    return list(DEFAULT_SNAPSHOT_SOURCE_PRIORITY)


def _resolve_fallback_snapshot_path(env: Mapping[str, str], data_dir: Path) -> Path | None:
    for name in ("SCREENING_FALLBACK_SNAPSHOT_PATH", "FALLBACK_SNAPSHOT_PATH"):
        raw = env.get(name)
        if raw is None:
            continue
        value = raw.strip()
        if value.lower() in {"", "0", "false", "none", "off"}:
            return None
        return Path(value)
    return data_dir / "snapshot.last_good.json"


def _default_strategies_dir() -> Path:
    """Use the strategies versioned with the built-in screening engine."""
    return _PACKAGE_DIR / "strategies"


def _resolve_strategies_dir(env: Mapping[str, str]) -> Path:
    return _parse_optional_path_env(env, "STRATEGIES_DIR") or _default_strategies_dir()


@dataclass
class Config:
    """Runtime configuration, loaded from env vars."""

    # LLM
    llm_api_key: str = ""
    llm_model: str = DEFAULT_LLM_MODEL
    llm_base_url: str = ""
    llm_config_path: Path | None = None
    llm_fallback_models: list[str] = field(default_factory=list)
    llm_channels: list[dict[str, object]] = field(default_factory=list)
    llm_context: str = ""
    llm_candidate_context_enabled: bool = False
    llm_candidate_context_max_candidates: int = 8
    llm_candidate_context_providers: list[str] = field(default_factory=lambda: ["news", "fund_flow", "announcement", "quote"])
    llm_candidate_context_news_limit: int = 3
    llm_candidate_context_announcement_limit: int = 3
    llm_candidate_context_cache_enabled: bool = True
    llm_candidate_context_cache_ttl_hours: int = 24
    llm_temperature: float = 0.2
    llm_json_mode: bool = True
    llm_silent: bool = True
    llm_rank_weight: float = 0.40
    llm_candidate_multiplier: int = 6
    llm_max_candidates: int = 30
    llm_max_retries: int = 1
    llm_min_coverage: float = 0.60
    llm_context_max_chars: int = 4000
    llm_timeout_sec: float = 60.0
    llm_max_tokens: int = 2048

    # Snapshot data source priority
    snapshot_source_priority: list[str] = field(
        default_factory=lambda: list(DEFAULT_SNAPSHOT_SOURCE_PRIORITY)
    )
    fallback_snapshot_path: Path | None = (
        _PROJECT_ROOT / "data" / "snapshot.last_good.json"
    )
    snapshot_cache_ttl_seconds: float = 300.0

    # Strategy directory
    strategies_dir: Path = field(default_factory=_default_strategies_dir)

    # Optional deterministic industry/concept enrichment.
    industry_map_files: list[Path] = field(default_factory=list)
    industry_provider: str = "none"
    industry_provider_max_boards: int = 80
    industry_provider_cache_dir: Path | None = (
        _PROJECT_ROOT / "data" / "industry_provider_cache"
    )
    industry_provider_cache_ttl_hours: int = 24

    # Optional: DSA API for L3 deep analysis
    dsa_api_url: str = ""
    dsa_report_type: str = "detailed"
    dsa_max_picks: int = 3
    dsa_timeout_sec: float = 120.0
    dsa_force_refresh: bool = False
    dsa_notify: bool = False

    # L3/post-ranking analyzers. scorecard is the default local scorer; DSA is
    # one optional backend, not the pipeline's default or only final stage.
    post_analyzers: list[str] = field(default_factory=lambda: list(DEFAULT_POST_ANALYZERS))
    post_analysis_max_picks: int = 3
    post_analyzer_url: str = ""
    post_analyzer_timeout_sec: float = 120.0

    # Optional daily K-line enrichment after snapshot hard filters.
    daily_enrich_enabled: bool = False
    daily_enrich_max_candidates: int = 100
    daily_lookback_days: int = 120
    daily_source: str = "auto"
    daily_fetch_retries: int = 2
    daily_fetch_max_workers: int = 1
    daily_history_cache_dir: Path | None = None
    daily_history_cache_ttl_hours: int = 24

    # Independent risk layer.
    risk_enabled: bool = True
    risk_max_penalty: float = 12.0
    risk_veto_high: bool = False

    # Portfolio diversity layer driven by LLM sector/theme risk buckets.
    portfolio_diversity_enabled: bool = True
    portfolio_max_same_llm_sector: int = 1
    portfolio_concentration_penalty: float = 4.0

    # Evaluation overlay.
    evaluation_cost_bps: float = 0.0
    evaluation_follow_through_pct: float = 3.0
    evaluation_failed_breakout_pct: float = -3.0
    evaluation_price_path_enabled: bool = False
    evaluation_price_path_lookback_days: int = 90

    # Data directory
    data_dir: Path = _PROJECT_ROOT / "data"

    # Optional guardrail for last-good snapshot fallback freshness.
    snapshot_fallback_max_age_hours: float | None = None

    def has_llm_config(self) -> bool:
        """Return whether any supported LLM configuration is present (including direct-env native providers)."""
        if any([
            bool(self.llm_api_key),
            bool(self.llm_base_url and self.llm_model.startswith("ollama/")),
            bool(self.llm_config_path),
            bool(self.llm_channels),
            self.llm_model.startswith("ollama/"),
        ]):
            return True
        from src.llm.native_resolve import check_deployment_auth_readiness, resolve_deployment
        from src.llm.native_types import Unsupported as _ScreeningUnsupported

        for idx, candidate in enumerate([self.llm_model, *(self.llm_fallback_models or [])]):
            cand = str(candidate or "").strip()
            if not cand:
                continue
            if idx == 0:
                cand_base = str(self.llm_base_url or "").strip()
                cand_key = str(self.llm_api_key or "").strip()
            else:
                cand_base = _resolve_llm_base_url(cand, allow_generic_override=False)
                cand_key = _resolve_llm_api_key(
                    cand,
                    allow_generic_override=False,
                    base_url=cand_base,
                )
            res = resolve_deployment(
                cand,
                alias=cand,
                api_key=(cand_key or None),
                api_base=(cand_base or None),
            )
            if not isinstance(res, _ScreeningUnsupported) and check_deployment_auth_readiness(res) is None:
                return True
        return False

    @classmethod
    def from_env(cls, *, overrides: Mapping[str, str] | None = None) -> "Config":
        file_values = _load_env_file_values()
        if overrides is None:
            # Standalone jobs still expose dotenv defaults to their data providers.
            _apply_env_file_values(file_values)
            env = dict(os.environ)
        else:
            # The API never installs request settings in the process environment.
            process_values = {
                key: value for key, value in os.environ.copy().items()
                if _APPLIED_ENV_FILE_VALUES.get(key) != value or file_values.get(key) == value
            }
            env = {**file_values, **process_values, **overrides}
        boolean = partial(_parse_bool_env, env)
        csv = partial(_parse_csv_env, env)
        path = partial(_parse_optional_path_env, env)
        integer = partial(_parse_int_env, env)
        floating = partial(_parse_float_env, env)
        optional_float = partial(_parse_optional_float_env, env)
        channels = _parse_llm_channels_env(env)
        llm_model = _resolve_llm_model(channels, env=env)
        data_dir = Path(env.get("SCREENING_DATA_DIR", str(_PROJECT_ROOT / "data")))
        fallback_snapshot_path = _resolve_fallback_snapshot_path(env, data_dir)
        daily_history_cache_dir = (
            path("SCREENING_DAILY_HISTORY_CACHE_DIR")
            or path("DAILY_HISTORY_CACHE_DIR")
            or data_dir / "daily_history"
        )
        industry_provider_cache_dir = (
            path("SCREENING_INDUSTRY_PROVIDER_CACHE_DIR")
            or path("INDUSTRY_PROVIDER_CACHE_DIR")
            or data_dir / "industry_provider_cache"
        )
        llm_base_url = _resolve_llm_base_url(llm_model, allow_generic_override=True, env=env)
        return cls(
            llm_api_key=_resolve_llm_api_key(
                llm_model,
                allow_generic_override=True,
                base_url=llm_base_url,
                env=env,
            ),
            llm_model=llm_model,
            llm_base_url=llm_base_url,
            llm_config_path=path("LITELLM_CONFIG"),
            llm_fallback_models=csv("LITELLM_FALLBACK_MODELS", []),
            llm_channels=channels,
            llm_context=env.get("LLM_CONTEXT", ""),
            llm_candidate_context_enabled=boolean("LLM_CANDIDATE_CONTEXT_ENABLED", False),
            llm_candidate_context_max_candidates=max(
                1,
                integer("LLM_CANDIDATE_CONTEXT_MAX_CANDIDATES", 8),
            ),
            llm_candidate_context_providers=csv(
                "LLM_CANDIDATE_CONTEXT_PROVIDERS",
                ["news", "fund_flow", "announcement", "quote"],
            ),
            llm_candidate_context_news_limit=max(1, integer("LLM_CANDIDATE_CONTEXT_NEWS_LIMIT", 3)),
            llm_candidate_context_announcement_limit=max(
                1,
                integer("LLM_CANDIDATE_CONTEXT_ANNOUNCEMENT_LIMIT", 3),
            ),
            llm_candidate_context_cache_enabled=boolean("LLM_CANDIDATE_CONTEXT_CACHE_ENABLED", True),
            llm_candidate_context_cache_ttl_hours=max(
                0,
                integer("LLM_CANDIDATE_CONTEXT_CACHE_TTL_HOURS", 24),
            ),
            llm_temperature=floating("LLM_TEMPERATURE", 0.2),
            llm_json_mode=boolean("LLM_JSON_MODE", True),
            llm_silent=boolean("LLM_SILENT", True),
            llm_rank_weight=floating("LLM_RANK_WEIGHT", 0.40),
            llm_candidate_multiplier=max(1, integer("LLM_CANDIDATE_MULTIPLIER", 6)),
            llm_max_candidates=max(1, integer("LLM_MAX_CANDIDATES", 30)),
            llm_max_retries=max(0, integer("LLM_MAX_RETRIES", 1)),
            llm_min_coverage=floating("LLM_MIN_COVERAGE", 0.60),
            llm_context_max_chars=max(500, integer("LLM_CONTEXT_MAX_CHARS", 4000)),
            llm_timeout_sec=max(1.0, floating("LLM_TIMEOUT_SEC", 60.0)),
            llm_max_tokens=max(1, integer("LLM_MAX_TOKENS", 2048)),
            snapshot_source_priority=_resolve_snapshot_source_priority(env),
            fallback_snapshot_path=fallback_snapshot_path,
            snapshot_cache_ttl_seconds=max(
                0.0,
                floating("SCREENING_SNAPSHOT_CACHE_TTL_SEC", 300.0),
            ),
            snapshot_fallback_max_age_hours=optional_float(
                "SNAPSHOT_FALLBACK_MAX_AGE_HOURS"
            ),
            strategies_dir=_resolve_strategies_dir(env),
            industry_map_files=[
                Path(item)
                for item in csv("INDUSTRY_MAP_FILES", [])
            ],
            industry_provider=env.get("INDUSTRY_PROVIDER", "none"),
            industry_provider_max_boards=max(1, integer("INDUSTRY_PROVIDER_MAX_BOARDS", 80)),
            industry_provider_cache_dir=industry_provider_cache_dir,
            industry_provider_cache_ttl_hours=max(
                0,
                integer(
                    "SCREENING_INDUSTRY_PROVIDER_CACHE_TTL_HOURS",
                    integer("INDUSTRY_PROVIDER_CACHE_TTL_HOURS", 24),
                ),
            ),
            dsa_api_url=env.get("DSA_API_URL", ""),
            dsa_report_type=env.get("DSA_REPORT_TYPE", "detailed"),
            dsa_max_picks=max(1, integer("DSA_MAX_PICKS", 3)),
            dsa_timeout_sec=floating("DSA_TIMEOUT_SEC", 120.0),
            dsa_force_refresh=boolean("DSA_FORCE_REFRESH", False),
            dsa_notify=boolean("DSA_NOTIFY", False),
            post_analyzers=csv("POST_ANALYZERS", DEFAULT_POST_ANALYZERS),
            post_analysis_max_picks=max(
                1,
                integer("POST_ANALYSIS_MAX_PICKS", integer("DSA_MAX_PICKS", 3)),
            ),
            post_analyzer_url=env.get("POST_ANALYZER_URL", ""),
            post_analyzer_timeout_sec=floating("POST_ANALYZER_TIMEOUT_SEC", 120.0),
            daily_enrich_enabled=boolean("DAILY_ENRICH_ENABLED", False),
            daily_enrich_max_candidates=max(1, integer("DAILY_ENRICH_MAX_CANDIDATES", 100)),
            daily_lookback_days=max(30, integer("DAILY_LOOKBACK_DAYS", 120)),
            daily_source=env.get("DAILY_SOURCE", "auto"),
            daily_fetch_retries=max(0, integer("DAILY_FETCH_RETRIES", 2)),
            daily_fetch_max_workers=max(1, integer("DAILY_FETCH_MAX_WORKERS", 1)),
            daily_history_cache_dir=daily_history_cache_dir,
            daily_history_cache_ttl_hours=max(
                0,
                integer(
                    "SCREENING_DAILY_HISTORY_CACHE_TTL_HOURS",
                    integer("DAILY_HISTORY_CACHE_TTL_HOURS", 24),
                ),
            ),
            risk_enabled=boolean("RISK_ENABLED", True),
            risk_max_penalty=floating("RISK_MAX_PENALTY", 12.0),
            risk_veto_high=boolean("RISK_VETO_HIGH", False),
            portfolio_diversity_enabled=boolean("PORTFOLIO_DIVERSITY_ENABLED", True),
            portfolio_max_same_llm_sector=max(
                1,
                integer("PORTFOLIO_MAX_SAME_LLM_SECTOR", 1),
            ),
            portfolio_concentration_penalty=floating("PORTFOLIO_CONCENTRATION_PENALTY", 4.0),
            evaluation_cost_bps=floating("EVALUATION_COST_BPS", 0.0),
            evaluation_follow_through_pct=floating("EVALUATION_FOLLOW_THROUGH_PCT", 3.0),
            evaluation_failed_breakout_pct=floating("EVALUATION_FAILED_BREAKOUT_PCT", -3.0),
            evaluation_price_path_enabled=boolean("EVALUATION_PRICE_PATH_ENABLED", False),
            evaluation_price_path_lookback_days=max(
                30,
                integer("EVALUATION_PRICE_PATH_LOOKBACK_DAYS", 90),
            ),
            data_dir=data_dir,
        )


def _parse_int_env(env: Mapping[str, str], name: str, default: int) -> int:
    """Blank -> default; non-integer -> warning + default (same as the main Config)."""
    return parse_env_int(env.get(name), default, field_name=name)


def _parse_float_env(env: Mapping[str, str], name: str, default: float) -> float:
    value = env.get(name)
    if value is None or value == "":
        return default
    return float(value)


def _parse_optional_float_env(env: Mapping[str, str], name: str) -> float | None:
    value = env.get(name)
    if value is None:
        return None
    cleaned = value.strip()
    if cleaned.lower() in {"", "none", "off", "false"}:
        return None
    return float(cleaned)


def _parse_llm_channels_env(env: Mapping[str, str] = os.environ) -> list[dict[str, object]]:
    channels = []
    for raw_name in resolve_llm_channel_names(env).split(","):
        name = raw_name.strip()
        if not name:
            continue
        key = name.upper()
        enabled = _parse_bool_env(env, f"LLM_{key}_ENABLED", True)
        base_url = resolve_llm_channel_base_url(name, env.get(f"LLM_{key}_BASE_URL", ""))
        protocol = env.get(f"LLM_{key}_PROTOCOL", "").strip().lower()
        api_surface_raw = env.get(f"LLM_{key}_API_SURFACE", "")
        api_surface = normalize_llm_channel_api_surface(api_surface_raw)
        api_keys = (
            _parse_csv_env(env, f"LLM_{key}_API_KEYS", [])
            or _parse_csv_env(env, f"LLM_{key}_API_KEY", [])
        )
        api_keys = resolve_llm_channel_api_keys(name, api_keys, env)
        models = resolve_llm_channel_models(
            name, _parse_csv_env(env, f"LLM_{key}_MODELS", []),
            channel_names=resolve_llm_channel_names(env),
            primary_model=env.get("LITELLM_MODEL", ""),
            fallback_models=env.get("LITELLM_FALLBACK_MODELS", ""),
        )
        resolved_protocol = resolve_llm_channel_protocol(
            protocol,
            base_url=base_url,
            models=models,
            channel_name=name,
        )
        if not is_supported_llm_channel_api_surface_value(api_surface_raw):
            continue
        effective_protocol = resolved_protocol or "openai"
        if api_surface == "responses" and effective_protocol != "openai":
            continue
        if is_reserved_hermes_name(name) and api_surface == "responses":
            continue
        if find_incompatible_llm_channel_models(models, effective_protocol, api_surface, base_url):
            continue
        normalized_models = [
            normalize_llm_channel_model(model, effective_protocol, base_url)
            for model in models
        ]
        channels.append({
            "name": name.lower(),
            "protocol": effective_protocol,
            "api_surface": api_surface,
            "base_url": base_url,
            "api_keys": api_keys,
            "models": normalized_models,
            "enabled": enabled,
        })
    enabled_channels = [channel for channel in channels if channel["enabled"]]
    surface_conflicts = set(find_llm_channel_surface_conflicts(enabled_channels))
    if not surface_conflicts:
        return enabled_channels
    return [
        channel
        for channel in enabled_channels
        if not set(channel.get("models", [])).intersection(surface_conflicts)
    ]


def _resolve_llm_model(channels: list[dict[str, object]], *, env: Mapping[str, str] = os.environ) -> str:
    explicit = (
        env.get("LITELLM_MODEL")
        or env.get("LLM_MODEL")
        or env.get("AGENT_LITELLM_MODEL")
        or ""
    ).strip()
    if explicit:
        return _normalize_litellm_model(explicit)

    for channel in channels:
        models = channel.get("models", [])
        if isinstance(models, list) and models:
            return _normalize_litellm_model(str(models[0]), str(channel.get("protocol", "openai")))

    if env.get("OLLAMA_API_BASE"):
        ollama_model = env.get("OLLAMA_MODEL", "").strip()
        return f"ollama/{ollama_model}" if ollama_model else DEFAULT_LLM_MODEL
    if _parse_csv_env(env, "DEEPSEEK_API_KEYS", []) or (env.get("DEEPSEEK_API_KEY") or "").strip():
        return "deepseek/deepseek-flash"
    if env.get("GEMINI_API_KEY") or env.get("GEMINI_API_KEYS"):
        return _normalize_litellm_model(env.get("GEMINI_MODEL", DEFAULT_LLM_MODEL), "gemini")
    if env.get("OPENAI_API_KEY"):
        return _normalize_litellm_model(env.get("OPENAI_MODEL", "gpt-6.2-sol"), "openai")
    if env.get("AIHUBMIX_KEY"):
        return _normalize_litellm_model(env.get("OPENAI_MODEL", "gpt-6.2-sol"), "openai")
    return DEFAULT_LLM_MODEL


def _normalize_litellm_model(model: str, protocol: str = "openai") -> str:
    model = model.strip()
    if "/" in model:
        return model
    if protocol == "ollama":
        return f"ollama/{model}"
    if protocol == "gemini":
        return f"gemini/{model}"
    if protocol == "deepseek":
        return f"deepseek/{model}"
    return f"openai/{model}"


def _resolve_screening_model_target(
    model: str,
    *,
    base_url: str = "",
) -> tuple[str, tuple[str, str, int] | None]:
    """Return ``(effective_provider, target_origin)`` via the shared native resolver."""
    from src.llm.native_resolve import resolve_deployment, url_origin
    from src.llm.native_types import Unsupported

    cand = str(model or "").strip()
    if not cand:
        return "", None
    res = resolve_deployment(
        cand,
        alias=cand,
        api_base=(str(base_url or "").strip() or None),
    )
    if isinstance(res, Unsupported):
        return str(res.provider or "").strip().lower(), None
    return str(res.provider or "").strip().lower(), url_origin(res.api_base)


def _resolve_screening_provider(model: str, *, base_url: str = "") -> str:
    """Return the effective screening provider without misclassifying opaque relay IDs like ``Qwen/Qwen3``."""
    from src.config import get_explicit_llm_channel_model_provider

    cand = str(model or "").strip()
    if not cand:
        return ""
    explicit = get_explicit_llm_channel_model_provider(cand)
    if explicit:
        return explicit
    if "/" in cand:
        # Opaque org/model ID (e.g. Qwen/Qwen3, meta-llama/Llama-3.3-70B) for OpenAI-compatible relays.
        return "openai"
    provider, _origin = _resolve_screening_model_target(cand, base_url=base_url)
    return provider or "openai"


def _resolve_llm_api_key(
    model: str,
    *,
    allow_generic_override: bool = True,
    base_url: str = "",
    env: Mapping[str, str] = os.environ,
) -> str:
    if allow_generic_override:
        explicit = env.get("LLM_API_KEY", "").strip()
        if explicit:
            return explicit
    provider = _resolve_screening_provider(model, base_url=base_url)
    if provider == "gemini":
        keys = _parse_csv_env(env, "GEMINI_API_KEYS", [])
        return keys[0] if keys else env.get("GEMINI_API_KEY", "").strip()
    if provider == "deepseek":
        keys = _parse_csv_env(env, "DEEPSEEK_API_KEYS", [])
        return keys[0] if keys else (env.get("DEEPSEEK_API_KEY") or "").strip()
    if provider == "anthropic":
        keys = _parse_csv_env(env, "ANTHROPIC_API_KEYS", [])
        return keys[0] if keys else env.get("ANTHROPIC_API_KEY", "").strip()
    # Only bind OPENAI_API_KEY / AIHUBMIX_KEY when the model targets OpenAI or an opaque
    # OpenAI-compatible relay ID (e.g. Qwen/Qwen3). Direct-env providers (including bare
    # deepseek-*/claude-*/gemini-* and explicit huggingface/*, azure/*, cohere/*, vertex_ai/*)
    # resolve their own origin-bound credentials inside the shared native resolver.
    if provider and provider != "openai":
        return ""
    if env.get("AIHUBMIX_KEY"):
        return env.get("AIHUBMIX_KEY", "").strip()
    openai_keys = _parse_csv_env(env, "OPENAI_API_KEYS", [])
    return openai_keys[0] if openai_keys else env.get("OPENAI_API_KEY", "").strip()


def _resolve_llm_base_url(
    model: str, *, allow_generic_override: bool = True, env: Mapping[str, str] = os.environ,
) -> str:
    if allow_generic_override:
        explicit = env.get("LLM_BASE_URL", "").strip()
        if explicit:
            return explicit
    provider = _resolve_screening_provider(model)
    if provider in {"ollama", "ollama_chat"}:
        return env.get("OLLAMA_API_BASE", "").strip()
    if provider and provider != "openai":
        return ""
    if env.get("AIHUBMIX_KEY"):
        return env.get("AIHUBMIX_BASE_URL", "https://api.aihubmix.com/v1").strip()
    return env.get("OPENAI_BASE_URL", "").strip()
