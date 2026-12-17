# -*- coding: utf-8 -*-
# Derived from AlphaSift revision 9f522747caafd3c0b1ddb7e14d5cf44c8580b6cf.
# Licensed under Apache-2.0 and modified for daily_stock_analysis.
"""Main pipeline — orchestrates L1 → L2 → result."""

import copy
import logging
import math
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable

import pandas as pd

from src.services.screening.config import Config, screening_runtime_env
from src.services.screening.candidate_context import collect_candidate_context
from src.services.screening.context import build_llm_context
from src.services.screening.daily import enrich_daily_features
from src.services.screening.dsa_provider import apply_dsa_provider_context
from src.services.screening.filter import (
    apply_hard_filters,
    filters_for_market,
    hard_filter_rejection_summary,
    hard_filter_waterfall,
    requires_daily_features,
    without_daily_filters,
)
from src.services.screening.industry import enrich_industry_concepts
from src.services.screening.models import Pick, ScreenResult
from src.services.screening.normalize import (
    normalize_analysis_skills,
    normalize_code,
    safe_bool as _safe_bool,
    safe_float as _safe_float,
    safe_int as _safe_int,
    safe_text,
)
from src.services.screening.post_analysis import normalize_post_analyzers, run_post_analyzers
from src.services.screening.ranker import rank_candidates_with_metadata
from src.services.screening.risk import apply_portfolio_overlay, apply_risk_overlay
from src.services.screening.scorer import (
    compute_screen_scores,
    factor_score_columns,
    normalized_factor_weights,
)
from src.services.screening.selection_variant import apply_seeded_selection_variant
from src.services.screening.snapshot import fetch_snapshot_with_fallback
from src.services.screening.strategy import load_all_strategies
from src.utils.sanitize import sanitize_diagnostic_text

logger = logging.getLogger(__name__)


def screen(
    strategy: str,
    *,
    market: str = "cn",
    max_output: int | None = None,
    use_llm: bool = True,
    llm_context: str | None = None,
    llm_context_files: list[str | Path] | None = None,
    candidate_context_files: list[str | Path] | None = None,
    collect_llm_candidate_context: bool | None = None,
    candidate_context_max_candidates: int | None = None,
    candidate_context_providers: list[str] | None = None,
    industry_map_files: list[str | Path] | None = None,
    industry_provider: str | None = None,
    post_analyzers: list[str] | None = None,
    post_analysis_max_picks: int | None = None,
    daily_enrich: bool | None = None,
    daily_enrich_max_candidates: int | None = None,
    explain_filters: bool = False,
    deep_analysis: bool = False,
    deep_analysis_max_picks: int | None = None,
    selection_seed: str = "",
    context: dict[str, object] | None = None,
    config: Config | None = None,
    progress_callback: Callable[[int, str], None] | None = None,
    daily_history_fetcher: Callable[..., pd.DataFrame] | None = None,
) -> ScreenResult:
    """Execute stock screening with the given strategy.

    Args:
        strategy: Strategy name (matches a YAML file in strategies/).
        market: Market scope ("cn" or "us").
        max_output: Override max output count from strategy.
        use_llm: Whether to use LLM for L2 ranking.
        llm_context: Optional market/news/theme context supplied to the LLM ranker.
        llm_context_files: Optional text files appended to LLM context.
        candidate_context_files: Optional CSV/JSON/JSONL files keyed by code with candidate-level context.
        collect_llm_candidate_context: Whether to fetch Top-K candidate news/fund-flow context for LLM.
        candidate_context_max_candidates: Max candidates to fetch external context for.
        candidate_context_providers: Optional provider names: news, fund_flow, announcement.
        industry_map_files: Optional code->industry/concepts files used before L1/L2.
        industry_provider: Optional provider for board mapping, e.g. "akshare".
        post_analyzers: Optional L3 analyzers, e.g. ["scorecard", "dsa"].
        post_analysis_max_picks: Override the remote post-analyzer candidate
            cap. The local scorecard always evaluates the shortlisted pool.
        daily_enrich: Whether to enrich shortlisted candidates with daily K-line features.
        daily_enrich_max_candidates: Max candidates to enrich after snapshot filtering.
        explain_filters: Whether to include sequential hard-filter waterfall diagnostics.
        deep_analysis: Backward-compatible alias for post_analyzers=["dsa"].
        deep_analysis_max_picks: Backward-compatible max-picks alias for DSA.
        selection_seed: Optional opaque client seed used for bounded per-run
            sampling among near-score candidates. The seed is never persisted.
        context: Optional host runtime context. DSA may provide LLM settings and
            callable data providers under context["dsa"].
        config: Runtime config. Defaults to Config.from_env().
        daily_history_fetcher: Optional request-scoped daily-history provider.
            It is tried in place of the bundled fetcher without global patching.

    Returns:
        ScreenResult with ranked picks.
    """
    if config is None:
        config = Config.from_env()

    with screening_runtime_env(config.runtime_env):
        return _screen_with_config(
            strategy,
            market=market,
            max_output=max_output,
            use_llm=use_llm,
            llm_context=llm_context,
            llm_context_files=llm_context_files,
            candidate_context_files=candidate_context_files,
            collect_llm_candidate_context=collect_llm_candidate_context,
            candidate_context_max_candidates=candidate_context_max_candidates,
            candidate_context_providers=candidate_context_providers,
            industry_map_files=industry_map_files,
            industry_provider=industry_provider,
            post_analyzers=post_analyzers,
            post_analysis_max_picks=post_analysis_max_picks,
            daily_enrich=daily_enrich,
            daily_enrich_max_candidates=daily_enrich_max_candidates,
            explain_filters=explain_filters,
            deep_analysis=deep_analysis,
            deep_analysis_max_picks=deep_analysis_max_picks,
            selection_seed=selection_seed,
            context=context,
            config=config,
            progress_callback=progress_callback,
            daily_history_fetcher=daily_history_fetcher,
        )


def _screen_with_config(
    strategy: str,
    *,
    market: str = "cn",
    max_output: int | None = None,
    use_llm: bool = True,
    llm_context: str | None = None,
    llm_context_files: list[str | Path] | None = None,
    candidate_context_files: list[str | Path] | None = None,
    collect_llm_candidate_context: bool | None = None,
    candidate_context_max_candidates: int | None = None,
    candidate_context_providers: list[str] | None = None,
    industry_map_files: list[str | Path] | None = None,
    industry_provider: str | None = None,
    post_analyzers: list[str] | None = None,
    post_analysis_max_picks: int | None = None,
    daily_enrich: bool | None = None,
    daily_enrich_max_candidates: int | None = None,
    explain_filters: bool = False,
    deep_analysis: bool = False,
    deep_analysis_max_picks: int | None = None,
    selection_seed: str = "",
    context: dict[str, object] | None = None,
    config: Config,
    progress_callback: Callable[[int, str], None] | None = None,
    daily_history_fetcher: Callable[..., pd.DataFrame] | None = None,
) -> ScreenResult:
    if market not in ("cn", "us"):
        raise ValueError(f"Unsupported market: {market!r} (supported: cn, us)")

    run_id = uuid.uuid4().hex[:12]
    degradation: list[str] = []

    # 1. Load strategy
    strategies = load_all_strategies(config.strategies_dir)
    if strategy not in strategies:
        available = ", ".join(strategies.keys()) or "(none)"
        raise ValueError(f"Strategy '{strategy}' not found. Available: {available}")

    snapshot_options = dict(
        fallback_snapshot_path=config.fallback_snapshot_path,
        fallback_max_age_hours=config.snapshot_fallback_max_age_hours,
        cache_ttl_seconds=config.snapshot_cache_ttl_seconds,
        market=market,
    )
    snapshot_df = None
    switched_strategy = False
    if market == "us" and strategy == "us_momentum_quality":
        _emit_progress(progress_callback, 20, "正在扫描美股行业行情")
        try:
            snapshot_df = fetch_snapshot_with_fallback(
                config.snapshot_source_priority,
                required_columns=["total_mv", "industry", "price", "amount", "change_pct"],
                us_sector_scan=True,
                **snapshot_options,
            )
        except RuntimeError as exc:
            if "us_liquid_momentum" not in strategies:
                raise
            # History-only pools lack market caps. Switch filters, scoring and result labels together.
            strategy = "us_liquid_momentum"
            switched_strategy = True
            degradation.append(f"US sector scan switched to us_liquid_momentum: {sanitize_diagnostic_text(exc)}")
    strat = strategies[strategy]
    effective_analysis_skills = normalize_analysis_skills(strat.analysis_skills)
    screening = strat.screening
    if market not in screening.market_scope:
        raise ValueError(
            f"Strategy '{strategy}' does not support market '{market}'. "
            f"Supported: {', '.join(screening.market_scope)}"
        )
    effective_hard_filters = filters_for_market(screening.hard_filters, market)
    effective_portfolio_diversity_enabled = bool(
        config.portfolio_diversity_enabled and market == "cn"
    )
    output_count = max_output or screening.max_output
    analyzer_names = normalize_post_analyzers(
        post_analyzers if post_analyzers is not None else config.post_analyzers
    )
    if deep_analysis and "dsa" not in analyzer_names:
        analyzer_names.append("dsa")
    analyzer_max_picks = (
        post_analysis_max_picks
        or deep_analysis_max_picks
    )
    daily_needed = requires_daily_features(effective_hard_filters)
    daily_requested = config.daily_enrich_enabled if daily_enrich is None else daily_enrich
    daily_limit = daily_enrich_max_candidates or config.daily_enrich_max_candidates
    snapshot_filters = without_daily_filters(effective_hard_filters) if daily_needed else effective_hard_filters

    # 2. Fetch snapshot
    _emit_progress(
        progress_callback,
        25,
        "正在读取美股样本快照" if market == "us" else "正在读取全市场快照",
    )
    if snapshot_df is None:
        snapshot_df = fetch_snapshot_with_fallback(
            config.snapshot_source_priority,
            required_columns=_required_snapshot_columns(snapshot_filters),
            **snapshot_options,
        )
    effective_industry_map_files = (
        list(industry_map_files)
        if industry_map_files is not None
        else (list(config.industry_map_files) if market == "cn" else [])
    )
    effective_industry_provider = (
        industry_provider
        if industry_provider is not None
        else config.industry_provider
    )
    effective_industry_provider = (
        "none"
        if market != "cn"
        else str(effective_industry_provider or "none").strip().lower()
    )
    if effective_industry_map_files or effective_industry_provider not in {"", "none", "off", "false"}:
        snapshot_df, industry_notes = enrich_industry_concepts(
            snapshot_df,
            map_files=effective_industry_map_files,
            provider=effective_industry_provider,
            max_boards=config.industry_provider_max_boards,
            provider_cache_dir=config.industry_provider_cache_dir,
            provider_cache_ttl_hours=config.industry_provider_cache_ttl_hours,
        )
        degradation.extend(f"Industry/concepts enrichment: {item}" for item in industry_notes)
    snapshot_count = len(snapshot_df)
    snapshot_source = str(snapshot_df.attrs.get("snapshot_source", ""))
    snapshot_meta = (
        dict(snapshot_df.attrs.get("snapshot_meta"))
        if isinstance(snapshot_df.attrs.get("snapshot_meta"), dict)
        else {}
    )
    if switched_strategy:
        snapshot_meta["strategy_fallback"] = strategy
    source_errors = [
        sanitize_diagnostic_text(item)
        for item in snapshot_df.attrs.get("source_errors", [])
        if str(item).strip()
    ]
    degradation.extend(f"Snapshot source fallback: {item}" for item in source_errors)
    degradation.extend(
        sanitize_diagnostic_text(item)
        for item in snapshot_df.attrs.get("us_coverage_warnings", [])
        if str(item).strip()
    )
    if bool(snapshot_df.attrs.get("fallback_used")):
        stale_age = snapshot_df.attrs.get("stale_age_hours")
        if stale_age is None:
            degradation.append("Snapshot source fallback: last_good_cache stale")
        else:
            degradation.append(
                f"Snapshot source fallback: last_good_cache stale_age_hours={stale_age}"
            )

    # 3. L1 hard filter. If a strategy needs daily features, first apply only
    # snapshot-safe filters, then enrich a narrowed candidate pool.
    if explain_filters:
        snapshot_waterfall = hard_filter_waterfall(snapshot_df, snapshot_filters)
        if snapshot_waterfall:
            degradation.append(
                "Snapshot hard-filter waterfall: "
                + _format_filter_waterfall(snapshot_waterfall)
            )
    df = apply_hard_filters(snapshot_df, snapshot_filters)
    after_filter_count = len(df)
    _emit_progress(
        progress_callback,
        42,
        f"快照筛选完成，保留 {after_filter_count} 条候选",
    )

    if df.empty:
        return ScreenResult(
            strategy=strategy,
            market=market,
            snapshot_count=snapshot_count,
            after_filter_count=0,
            run_id=run_id,
            degradation=[*degradation, "No candidates after hard filter"],
            snapshot_source=snapshot_source,
            snapshot_meta=snapshot_meta,
            source_errors=source_errors,
            strategy_version=strat.version,
            strategy_category=strat.category,
            analysis_skills=list(effective_analysis_skills),
            effective_factor_weights=normalized_factor_weights(screening),
            post_analyzers=analyzer_names,
            daily_enriched=False,
            risk_enabled=config.risk_enabled,
            portfolio_diversity_enabled=effective_portfolio_diversity_enabled,
        )

    daily_enriched = False
    daily_enrich_count = 0
    if daily_needed or daily_requested:
        provisional = _sort_screened_candidates(compute_screen_scores(df, screening), screening)
        enrich_count = min(daily_limit, len(provisional))
        daily_candidates = provisional.head(enrich_count)
        effective_daily_source = "yfinance" if market == "us" else config.daily_source
        us_max_bar_date: date | None = None
        if market == "us":
            raw_as_of = str(snapshot_meta.get("as_of") or "").strip()[:10]
            if raw_as_of:
                try:
                    us_max_bar_date = date.fromisoformat(raw_as_of)
                except ValueError:
                    us_max_bar_date = None
        try:
            enriched = enrich_daily_features(
                daily_candidates,
                max_rows=enrich_count,
                lookback_days=config.daily_lookback_days,
                source=effective_daily_source,
                fetch_retries=config.daily_fetch_retries,
                cache_dir=config.daily_history_cache_dir,
                cache_ttl_seconds=config.daily_history_cache_ttl_hours * 3600,
                max_workers=config.daily_fetch_max_workers,
                history_fetcher=daily_history_fetcher,
                max_bar_date=us_max_bar_date,
            )
            daily_enriched = True
            daily_errors = [str(item) for item in enriched.attrs.get("daily_errors", [])]
            daily_enrich_count = int(enriched.attrs.get("daily_success_count", len(enriched)))
            daily_source_counts = dict(enriched.attrs.get("daily_source_counts", {}) or {})
            daily_quality_flag_counts = dict(enriched.attrs.get("daily_quality_flag_counts", {}) or {})
            daily_source_order_notes = [str(item) for item in enriched.attrs.get("daily_source_order_notes", [])]
            daily_source_health_notes = _daily_source_health_notes(
                dict(enriched.attrs.get("daily_source_health", {}) or {})
            )
            degradation.append(
                f"Daily K-line enrichment attempted {enrich_count} candidates, "
                f"succeeded {daily_enrich_count} of {after_filter_count} snapshot-filtered candidates"
            )
            if daily_source_counts:
                source_summary = ", ".join(
                    f"{name}={count}" for name, count in sorted(daily_source_counts.items())
                )
                degradation.append(f"Daily K-line sources: {source_summary}")
            if daily_quality_flag_counts:
                flag_summary = ", ".join(
                    f"{name}={count}" for name, count in sorted(daily_quality_flag_counts.items())
                )
                degradation.append(f"Daily K-line quality flags: {flag_summary}")
            if daily_source_order_notes:
                degradation.append("Daily K-line source ordering: " + " | ".join(daily_source_order_notes[:3]))
            if daily_source_health_notes:
                degradation.append("Daily K-line source health: " + "; ".join(daily_source_health_notes))
            if daily_errors:
                sample = " | ".join(daily_errors[:5])
                suffix = f" | +{len(daily_errors) - 5} more" if len(daily_errors) > 5 else ""
                degradation.append(f"Daily K-line enrichment row errors: {sample}{suffix}")
            if daily_needed:
                if explain_filters:
                    daily_waterfall = hard_filter_waterfall(enriched, effective_hard_filters)
                    if daily_waterfall:
                        degradation.append(
                            "Daily hard-filter waterfall: "
                            + _format_filter_waterfall(daily_waterfall)
                        )
                daily_filter_rejections = hard_filter_rejection_summary(
                    enriched,
                    effective_hard_filters,
                    limit=6,
                )
                df = apply_hard_filters(enriched, effective_hard_filters)
                after_filter_count = len(df)
                if daily_filter_rejections:
                    degradation.append(
                        "Daily hard-filter rejections: "
                        + "; ".join(daily_filter_rejections)
                    )
            else:
                df = enriched
        except Exception as exc:
            if daily_needed:
                raise RuntimeError(
                    "Daily K-line enrichment is required by this strategy but failed: "
                    f"{exc}"
                ) from exc
            degradation.append(f"Daily K-line enrichment skipped: {exc}")

    if df.empty:
        return ScreenResult(
            strategy=strategy,
            market=market,
            strategy_version=strat.version,
            strategy_category=strat.category,
            analysis_skills=list(effective_analysis_skills),
            effective_factor_weights=normalized_factor_weights(screening),
            snapshot_count=snapshot_count,
            after_filter_count=0,
            run_id=run_id,
            degradation=[*degradation, "No candidates after daily hard filter"],
            snapshot_source=snapshot_source,
            snapshot_meta=snapshot_meta,
            source_errors=source_errors,
            post_analyzers=analyzer_names,
            daily_enriched=daily_enriched,
            daily_enrich_count=daily_enrich_count,
            risk_enabled=config.risk_enabled,
            portfolio_diversity_enabled=effective_portfolio_diversity_enabled,
        )

    # 4. Compute screen_score
    df = _sort_screened_candidates(compute_screen_scores(df, screening), screening)

    # 5. Take Top K for LLM ranking
    top_k = min(
        max(output_count * config.llm_candidate_multiplier, output_count),
        config.llm_max_candidates,
        len(df),
    )
    df_top = df.head(top_k)

    # 6. Build Pick list
    effective_weights = normalized_factor_weights(screening)
    picks = _df_to_picks(df_top, market=market, factor_weights=effective_weights)

    # 6.5. Host-provided candidate context, e.g. DSA realtime quote,
    # fundamentals, and news. This runs before LLM ranking so L2 can use it.
    _emit_progress(progress_callback, 52, "正在补充候选行情与基本面")
    degradation.extend(apply_dsa_provider_context(picks, context))
    llm_fallback_picks = [copy.deepcopy(pick) for pick in picks]

    # 7. L2 LLM ranking
    llm_ranked = False
    llm_market_view = ""
    llm_selection_logic = ""
    llm_portfolio_risk = ""
    llm_coverage: float | None = None
    llm_parse_errors: list[str] = []
    llm_model_used = ""
    llm_attempted_models: list[str] = []
    llm_failure_reason = ""
    if use_llm and config.has_llm_config():
        _emit_progress(progress_callback, 66, "正在执行 LLM 候选重排")
        candidate_context_rows: list[dict[str, object]] = []
        event_source_weights = _event_source_weights(screening.event_profile)
        should_collect_candidate_context = (
            config.llm_candidate_context_enabled
            if collect_llm_candidate_context is None
            else collect_llm_candidate_context
        )
        if should_collect_candidate_context and market == "cn":
            candidate_context_rows, candidate_context_errors = collect_candidate_context(
                df_top,
                max_rows=(
                    candidate_context_max_candidates
                    or config.llm_candidate_context_max_candidates
                ),
                providers=(
                    candidate_context_providers
                    if candidate_context_providers is not None
                    else config.llm_candidate_context_providers
                ),
                news_limit=config.llm_candidate_context_news_limit,
                announcement_limit=config.llm_candidate_context_announcement_limit,
                cache_dir=(
                    config.data_dir / "candidate_context"
                    if config.llm_candidate_context_cache_enabled
                    else None
                ),
                cache_ttl_hours=config.llm_candidate_context_cache_ttl_hours,
                source_weights=event_source_weights,
            )
            degradation.append(
                f"Candidate context collected rows={len(candidate_context_rows)}"
            )
            if candidate_context_errors:
                sample = " | ".join(candidate_context_errors[:5])
                suffix = (
                    f" | +{len(candidate_context_errors) - 5} more"
                    if len(candidate_context_errors) > 5
                    else ""
                )
                degradation.append(f"Candidate context row errors: {sample}{suffix}")
        llm_context_degradation: list[str] = []
        effective_context = build_llm_context(
            base_context=llm_context if llm_context is not None else config.llm_context,
            context_files=llm_context_files,
            candidate_context_files=candidate_context_files,
            candidate_context_rows=candidate_context_rows,
            snapshot_df=snapshot_df,
            candidate_df=df_top,
            event_profile=screening.event_profile,
            max_chars=config.llm_context_max_chars,
            degradation=llm_context_degradation,
            market=market,
            factor_weights=effective_weights,
        )
        degradation.extend(llm_context_degradation)
        llm_prompt_degradation: list[str] = []
        llm_result = rank_candidates_with_metadata(
            picks,
            screening.ranking_hints,
            config.llm_api_key,
            config.llm_model,
            config.llm_base_url,
            context=effective_context,
            rank_weight=config.llm_rank_weight,
            max_retries=config.llm_max_retries,
            min_coverage=config.llm_min_coverage,
            fallback_models=config.llm_fallback_models,
            temperature=config.llm_temperature,
            json_mode=config.llm_json_mode,
            silent=config.llm_silent,
            channels=config.llm_channels,
            config_path=str(config.llm_config_path or ""),
            timeout_sec=config.llm_timeout_sec,
            max_tokens=config.llm_max_tokens,
            degradation=llm_prompt_degradation,
        )
        degradation.extend(llm_prompt_degradation)
        picks = llm_result.picks
        llm_market_view = llm_result.market_view
        llm_selection_logic = llm_result.selection_logic
        llm_portfolio_risk = llm_result.portfolio_risk
        llm_coverage = llm_result.coverage
        llm_parse_errors = llm_result.errors
        llm_model_used = getattr(llm_result, "model_used", "")
        llm_attempted_models = list(getattr(llm_result, "attempted_models", None) or [])
        llm_failure_reason = getattr(llm_result, "failure_reason", "")
        llm_ranked = llm_result.ranked
        if not llm_ranked:
            picks = llm_fallback_picks
            degradation.append("LLM ranking failed: fell back to screen_score")
            for i, p in enumerate(picks):
                p.rank = i + 1
                p.final_score = p.screen_score
    else:
        if use_llm and not config.has_llm_config():
            degradation.append("LLM ranking skipped: no LLM config")
        for i, p in enumerate(picks):
            p.rank = i + 1
            p.final_score = p.screen_score

    # 8. Independent risk overlay
    if config.risk_enabled:
        picks, risk_degradation = apply_risk_overlay(
            picks,
            max_penalty=config.risk_max_penalty,
            veto_high_risk=config.risk_veto_high,
            profile=screening.risk_profile,
        )
        degradation.extend(risk_degradation)

    # 9. LLM-driven portfolio overlay. This runs before trimming so an
    # over-crowded sector can make room for a comparable candidate elsewhere.
    portfolio_concentration_notes: list[str] = []
    if effective_portfolio_diversity_enabled and screening.portfolio_profile.get("mode") != "hard_cap":
        picks, portfolio_concentration_notes = apply_portfolio_overlay(
            picks,
            max_same_sector=config.portfolio_max_same_llm_sector,
            concentration_penalty=config.portfolio_concentration_penalty,
            profile=screening.portfolio_profile,
        )

    # 10. Selection variant application moved below so rotation occurs after
    # final post-analysis scoring. See PR feedback: preserve final-ranking invariants.

    # 11. Optional L3 post-analysis, DSA is only one possible analyzer.
    if analyzer_names:
        _emit_progress(progress_callback, 82, "正在执行最终评分与风险校验")
        # The local scorecard covers the complete shortlist. Remote analyzers
        # retain their configured operational cap; the variant stage below
        # admits only candidates that completed every configured analyzer.
        post_max_picks = (
            analyzer_max_picks
            if analyzer_max_picks is not None
            else config.post_analysis_max_picks
        )
        # Do not silently raise the remote cap to output_count. If it is lower
        # than the requested page size, record why rotation may be constrained.
        try:
            post_max_picks = int(post_max_picks)
        except Exception:
            post_max_picks = int(config.post_analysis_max_picks or 3)
        capped_analyzers = [
            name for name in analyzer_names if name in {"dsa", "external_http"}
        ]
        if capped_analyzers and int(post_max_picks) < int(output_count):
            degradation.append(
                f"Remote post-analysis cap {post_max_picks} < requested output {output_count}; "
                "rotation eligibility constrained to remotely analyzed picks"
            )
        picks, post_degradation = run_post_analyzers(
            picks,
            analyzer_names=analyzer_names,
            run_id=run_id,
            config=config,
            max_picks=post_max_picks,
            scorecard_profile=screening.scorecard_profile,
            analysis_skills=list(effective_analysis_skills),
        )
        degradation.extend(post_degradation)

    if screening.portfolio_profile.get("mode") == "hard_cap":
        # Apply after post-analysis re-ranking and before rotation, even without an LLM.
        picks, portfolio_concentration_notes = apply_portfolio_overlay(
            picks, profile=screening.portfolio_profile,
        )
        effective_portfolio_diversity_enabled = True

    # Apply selection variant after post-analyzers to ensure rotation respects
    # final_score adjustments made by L3 analyzers (e.g. scorecard/dsa).
    selection_variant = apply_seeded_selection_variant(
        picks,
        max_output=output_count,
        seed=selection_seed,
        period=(
            f"{datetime.now(timezone.utc).date().isoformat()}"
            f":{market}:{strategy}:{run_id}"
        ),
        analyzer_names=analyzer_names,
    )
    picks = selection_variant.picks
    _emit_progress(progress_callback, 88, "选股核心流程完成")

    return ScreenResult(
        strategy=strategy,
        market=market,
        strategy_version=strat.version,
        strategy_category=strat.category,
        analysis_skills=list(effective_analysis_skills),
        effective_factor_weights=normalized_factor_weights(screening),
        snapshot_count=snapshot_count,
        after_filter_count=after_filter_count,
        picks=picks,
        run_id=run_id,
        llm_ranked=llm_ranked,
        llm_market_view=llm_market_view,
        llm_selection_logic=llm_selection_logic,
        llm_portfolio_risk=llm_portfolio_risk,
        llm_coverage=llm_coverage,
        llm_parse_errors=llm_parse_errors,
        llm_model_used=llm_model_used,
        llm_attempted_models=llm_attempted_models,
        llm_failure_reason=llm_failure_reason,
        ranking_mode="llm" if llm_ranked else "factor",
        degradation=degradation,
        snapshot_source=snapshot_source,
        snapshot_meta=snapshot_meta,
        source_errors=source_errors,
        deep_analysis_requested=("dsa" in analyzer_names),
        post_analyzers=analyzer_names,
        daily_enriched=daily_enriched,
        daily_enrich_count=daily_enrich_count,
        risk_enabled=config.risk_enabled,
        portfolio_diversity_enabled=effective_portfolio_diversity_enabled,
        portfolio_concentration_notes=portfolio_concentration_notes,
        result_variant_applied=selection_variant.applied,
        result_variant_pool_size=selection_variant.pool_size,
        result_variant_rotated_slots=selection_variant.rotated_slots,
    )


def _emit_progress(
    callback: Callable[[int, str], None] | None,
    progress: int,
    message: str,
) -> None:
    if callback is None:
        return
    try:
        callback(progress, message)
    except Exception as exc:  # noqa: BLE001 - progress reporting must not fail screening.
        logger.debug("Screening progress callback failed: %s", exc)


def _is_us_factor_supported(
    factor: str,
    row: pd.Series,
    factor_weights: dict[str, float] | None,
) -> bool:
    if factor_weights and factor_weights.get(factor, 0.0) > 0:
        return True
    if factor == "value":
        return _safe_float(row.get("pe_ratio")) is not None or _safe_float(row.get("pb_ratio")) is not None
    if factor == "size":
        return _safe_float(row.get("total_mv")) is not None
    if factor == "activity":
        return _safe_float(row.get("turnover_rate")) is not None or _safe_float(row.get("volume_ratio")) is not None
    if factor in {"theme_heat", "topic_alignment"}:
        return bool(_safe_text(row.get("industry")) or _safe_text(row.get("concepts")))
    return True


def _df_to_picks(
    df: pd.DataFrame,
    *,
    market: str = "cn",
    factor_weights: dict[str, float] | None = None,
) -> list[Pick]:
    """Convert DataFrame rows to Pick objects."""
    picks = []
    factor_cols = factor_score_columns()
    for i, (_, row) in enumerate(df.iterrows()):
        factor_scores = {
            factor: _safe_float(row.get(col)) or 0.0
            for factor, col in factor_cols.items()
            if col in df.columns
            and (market != "us" or _is_us_factor_supported(factor, row, factor_weights))
        }
        picks.append(Pick(
            rank=i + 1,
            code=normalize_code(row.get("code", row.get("代码", "")), allow_ticker=True),
            name=str(row.get("name", row.get("名称", row.get("股票名称", "")))),
            screen_score=float(row.get("screen_score", 0)),
            final_score=float(row.get("screen_score", 0)),
            price=float(row.get("price", row.get("最新价", 0)) or 0),
            change_pct=float(row.get("change_pct", row.get("涨跌幅", 0)) or 0),
            amount=float(row.get("amount", row.get("成交额", 0)) or 0),
            total_mv=_safe_float(row.get("total_mv", row.get("总市值"))),
            turnover_rate=_safe_float(row.get("turnover_rate", row.get("换手率"))),
            volume_ratio=_safe_float(row.get("volume_ratio", row.get("量比"))),
            pe_ratio=_safe_float(row.get("pe_ratio", row.get("市盈率"))),
            pb_ratio=_safe_float(row.get("pb_ratio", row.get("市净率"))),
            industry=_safe_text(row.get("industry", row.get("行业", row.get("所属行业", "")))),
            concepts=_safe_text(row.get("concepts", row.get("概念", row.get("概念题材", "")))),
            industry_rank=_safe_int(row.get("industry_rank")),
            industry_change_pct=_safe_float(row.get("industry_change_pct")),
            industry_heat_score=_safe_float(row.get("industry_heat_score")),
            concept_heat_score=_safe_float(row.get("concept_heat_score")),
            board_heat_score=_safe_float(row.get("board_heat_score")),
            board_heat_latest_score=_safe_float(row.get("board_heat_latest_score")),
            board_heat_trend_score=_safe_float(row.get("board_heat_trend_score")),
            board_heat_persistence_score=_safe_float(row.get("board_heat_persistence_score")),
            board_heat_cooling_score=_safe_float(row.get("board_heat_cooling_score")),
            board_heat_observations=_safe_int(row.get("board_heat_observations")),
            board_heat_state=_safe_text(row.get("board_heat_state")),
            board_heat_summary=_safe_text(row.get("board_heat_summary")),
            change_60d=_safe_float(row.get("change_60d")),
            signal_score=_safe_float(row.get("signal_score")),
            ma_bullish=_safe_bool(row.get("ma_bullish")),
            price_above_ma20=_safe_bool(row.get("price_above_ma20")),
            macd_status=str(row.get("macd_status", "") or ""),
            rsi_status=str(row.get("rsi_status", "") or ""),
            breakout_20d_pct=_safe_float(row.get("breakout_20d_pct")),
            range_20d_pct=_safe_float(row.get("range_20d_pct")),
            volume_ratio_20d=_safe_float(row.get("volume_ratio_20d")),
            body_pct=_safe_float(row.get("body_pct")),
            pullback_to_ma20_pct=_safe_float(row.get("pullback_to_ma20_pct")),
            consolidation_days_20d=_safe_int(row.get("consolidation_days_20d")),
            volatility_20d_pct=_safe_float(row.get("volatility_20d_pct")),
            max_drawdown_20d_pct=_safe_float(row.get("max_drawdown_20d_pct")),
            atr_20_pct=_safe_float(row.get("atr_20_pct")),
            daily_quality_score=_safe_float(row.get("daily_quality_score")),
            daily_quality_flags=_safe_text(row.get("daily_quality_flags")),
            daily_source=_safe_text(row.get("daily_source")),
            factor_scores=factor_scores,
        ))
    return picks


def _sort_screened_candidates(df: pd.DataFrame, screening=None) -> pd.DataFrame:
    """Sort scored candidates deterministically with factor-aware tie breakers."""
    factor_order = ["stability", "activity", "momentum", "value"]
    recognized = factor_score_columns()
    if screening is not None and screening.factor_weights:
        weighted_factors: list[tuple[str, float]] = []
        for factor, weight in screening.factor_weights.items():
            if not isinstance(factor, str) or factor not in recognized:
                continue
            try:
                numeric_weight = float(weight)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(numeric_weight) and numeric_weight > 0:
                weighted_factors.append((factor, numeric_weight))
        factor_order = [
            factor
            for factor, _weight in sorted(
                weighted_factors,
                key=lambda item: (-item[1], item[0]),
            )
        ]
    sort_columns = [
        column
        for column in ["screen_score"] + [f"factor_{factor}_score" for factor in factor_order]
        if column in df.columns
    ]
    ascending = [False] * len(sort_columns)
    if "code" in df.columns:
        sort_columns.append("code")
        ascending.append(True)
    if not sort_columns:
        return df
    return df.sort_values(sort_columns, ascending=ascending, kind="mergesort")


def _required_snapshot_columns(filters) -> list[str]:
    columns: list[str] = []
    if filters.exclude_st:
        columns.append("name")
    if filters.amount_min is not None:
        columns.append("amount")
    if filters.price_min is not None or filters.price_max is not None:
        columns.append("price")
    if filters.market_cap_min is not None or filters.market_cap_max is not None:
        columns.append("total_mv")
    if filters.pe_ttm_min is not None or filters.pe_ttm_max is not None:
        columns.append("pe_ratio")
    if filters.pb_min is not None or filters.pb_max is not None:
        columns.append("pb_ratio")
    if filters.volume_ratio_min is not None:
        columns.append("volume_ratio")
    if filters.turnover_rate_min is not None:
        columns.append("turnover_rate")
    if filters.change_pct_min is not None or filters.change_pct_max is not None:
        columns.append("change_pct")
    return list(dict.fromkeys(columns))


def _event_source_weights(event_profile: dict[str, object]) -> dict[str, float] | None:
    value = (event_profile or {}).get("source_weights")
    if not isinstance(value, dict):
        return None
    result: dict[str, float] = {}
    for key, raw in value.items():
        try:
            result[str(key)] = float(raw)
        except (TypeError, ValueError):
            continue
    return result or None


def _daily_source_health_notes(health: dict[str, object], *, limit: int = 4) -> list[str]:
    source_states: list[tuple[tuple[int, float, float, str], str, dict[object, object]]] = []
    for source, raw_state in health.items():
        if not isinstance(raw_state, dict):
            continue
        failures = _safe_float(raw_state.get("failures")) or 0.0
        total_failures = _safe_float(raw_state.get("total_failures")) or 0.0
        disabled = bool(raw_state.get("disabled"))
        if not disabled and failures <= 0 and total_failures <= 0:
            continue
        severity_key = (
            0 if disabled else 1 if failures > 0 else 2,
            -failures,
            -total_failures,
            str(source),
        )
        source_states.append((severity_key, str(source), raw_state))

    notes: list[str] = []
    for _severity_key, source, raw_state in sorted(source_states):
        failures = _safe_float(raw_state.get("failures")) or 0.0
        total_failures = _safe_float(raw_state.get("total_failures")) or 0.0
        disabled = bool(raw_state.get("disabled"))
        last_rows = _safe_float(raw_state.get("last_rows")) or 0.0
        parts: list[str] = []
        if disabled:
            parts.append("disabled")
        if failures > 0:
            parts.append(f"failures={failures:g}")
        elif total_failures > 0:
            parts.append(f"total_failures={total_failures:g}")
        if last_rows > 0:
            parts.append(f"last_rows={last_rows:g}")
        if parts:
            notes.append(f"{source} " + ",".join(parts))
        if len(notes) >= limit:
            break
    hidden_count = len(source_states) - len(notes)
    if hidden_count > 0:
        notes.append(f"+{hidden_count} more")
    return notes


def _format_filter_waterfall(steps: list[dict[str, object]], *, limit: int = 8) -> str:
    parts: list[str] = []
    for step in steps[:limit]:
        text = (
            f"{step.get('filter')} {step.get('before')}->{step.get('after')} "
            f"removed={step.get('removed')}"
        )
        samples = step.get("samples")
        if isinstance(samples, list) and samples:
            sample_names = [
                str(item.get("name") or item.get("code") or item.get("value") or "")
                for item in samples
                if isinstance(item, dict)
            ]
            sample_names = [item for item in sample_names if item]
            if sample_names:
                text += f" samples={','.join(sample_names[:3])}"
        if step.get("suggestion"):
            text += f" next={step.get('suggestion')}"
        parts.append(text)
    hidden = len(steps) - len(parts)
    if hidden > 0:
        parts.append(f"+{hidden} more")
    return "; ".join(parts)


def _safe_text(v: object) -> str:
    return safe_text(v, max_len=120)
