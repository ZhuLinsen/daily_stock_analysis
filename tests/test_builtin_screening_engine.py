# -*- coding: utf-8 -*-
"""Regression contracts for the DSA-owned screening implementation."""

import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import call, patch

import pandas as pd
from fastapi import FastAPI
from fastapi.testclient import TestClient as FastAPITestClient

from api.v1.router import router
from src.services.screening import REFERENCE_REVISION
from src.services.screening.dsa_provider import apply_dsa_provider_context
from src.services.screening import pipeline as screening_pipeline
from src.services.screening import post_analysis as screening_post_analysis
from src.services.screening.filter import apply_hard_filters
from src.services.screening.config import (
    DEFAULT_RANKING_MAX_TOKENS,
    DEFAULT_RANKING_TIMEOUT_SEC,
    DEFAULT_RANKING_TOTAL_BUDGET_SEC,
    Config as ScreeningRuntimeConfig,
)
from src.services.screening.models import HardFilterConfig, Pick, ScreeningConfig, Strategy
from src.services.screening.scorer import compute_screen_scores
from src.services.screening import snapshot as screening_snapshot
from src.services.screening.strategy import list_strategies, load_all_strategies


REPO_ROOT = Path(__file__).resolve().parents[1]
SCREENING_ROOT = REPO_ROOT / "src" / "services" / "screening"

# Original code written for this repo, not derived from AlphaSift: the
# bundled-engine derivation notice does not apply to these files. Keep
# this list explicit — anything not listed here is still checked.
ORIGINAL_SCREENING_FILES = frozenset({"factor_mapping.py"})


def test_screening_modelflare_channel_uses_shared_default_endpoint() -> None:
    from src.services.screening.config import _parse_llm_channels_env

    with patch.dict(os.environ, {
        "MODELFLARE_KEY": "sk-test",
    }, clear=True):
        channels = _parse_llm_channels_env()
    assert channels[0]["base_url"] == "https://modelflare.dev/v1"
    assert channels[0]["models"] == ["openai/gpt-6.1-sol"]


def test_screening_modelflare_inherits_existing_global_model() -> None:
    from src.services.screening.config import _parse_llm_channels_env

    with patch.dict(os.environ, {
        "LLM_CHANNELS": "modelflare", "LLM_MODELFLARE_API_KEY": "sk-test",
        "LITELLM_MODEL": "openai/account-model",
    }, clear=True):
        channels = _parse_llm_channels_env()
    assert channels[0]["models"] == ["openai/account-model"]


def test_screening_engine_is_collected_from_the_internal_package() -> None:
    requirements = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    dockerfile = (REPO_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")

    assert "alphasift.git" not in requirements
    assert "#egg=alphasift" not in requirements
    assert "import src.services.screening.pipeline" in dockerfile


def test_screening_routes_have_a_primary_prefix_and_no_install_endpoint() -> None:
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")

    schema_paths = app.openapi()["paths"]
    assert "/api/v1/screening/status" in schema_paths
    assert "/api/v1/alphasift/status" not in schema_paths

    client = FastAPITestClient(app)
    assert client.request("OPTIONS", "/api/v1/screening/status").status_code != 404
    assert client.request("OPTIONS", "/api/v1/alphasift/status").status_code == 404
    assert client.request("POST", "/api/v1/screening/install").status_code == 404


def test_bundled_engine_keeps_source_and_license_notices() -> None:
    notice = (REPO_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    license_text = (SCREENING_ROOT / "LICENSE").read_text(encoding="utf-8")

    assert REFERENCE_REVISION in notice
    assert "Apache License" in license_text
    derived_files = [
        *SCREENING_ROOT.glob("*.py"),
        *(SCREENING_ROOT / "strategies").glob("*.yaml"),
    ]
    assert derived_files
    for name in ORIGINAL_SCREENING_FILES:
        original_path = SCREENING_ROOT / name
        assert original_path.is_file()
        assert (
            f"Derived from AlphaSift revision {REFERENCE_REVISION}."
            not in original_path.read_text(encoding="utf-8")
        )
    for path in derived_files:
        if path.name in ORIGINAL_SCREENING_FILES:
            continue
        source = path.read_text(encoding="utf-8")
        assert f"Derived from AlphaSift revision {REFERENCE_REVISION}." in source


def test_bundled_strategies_are_loaded_from_the_internal_package() -> None:
    strategies = load_all_strategies(SCREENING_ROOT / "strategies")

    assert set(strategies) == {
        "balanced_alpha",
        "blue_chip_income",
        "capital_heat",
        "dual_low",
        "low_volatility_quality",
        "momentum_quality",
        "oversold_reversal",
        "quality_value",
        "shrink_pullback",
        "volume_breakout",
    }
    assert strategies["dual_low"].screening.factor_weights["value"] < 0.40


def test_list_strategies_preserves_legacy_strategies_dir_override() -> None:
    strategy_yaml = """
name: custom_demo
display_name: 自定义策略
description: custom strategy
screening:
  enabled: true
  market_scope: [cn]
  hard_filters: {}
  factor_weights:
    value: 1.0
  max_output: 3
""".strip()

    with tempfile.TemporaryDirectory() as temp_dir:
        strategy_path = Path(temp_dir) / "custom_demo.yaml"
        strategy_path.write_text(strategy_yaml, encoding="utf-8")

        with patch.dict(os.environ, {"STRATEGIES_DIR": temp_dir}, clear=False):
            config = ScreeningRuntimeConfig.from_env()
            strategies = list_strategies()

    assert config.strategies_dir == Path(temp_dir)
    assert [item.name for item in strategies] == ["custom_demo"]


def test_screening_ranking_timeout_default_covers_slow_reasoning_models() -> None:
    # 推理型模型输出完整排名 JSON 需要 40-80 秒，超时路径不重试，60 秒会把正常完成判死。
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("LLM_TIMEOUT_SEC", None)
        config = ScreeningRuntimeConfig.from_env()

    assert config.llm_timeout_sec == DEFAULT_RANKING_TIMEOUT_SEC
    assert config.llm_timeout_sec >= 120


def test_screening_rerank_total_budget_stays_below_sync_client_timeout() -> None:
    # 同步选股客户端只等 180 秒（apps/dsa-web/src/api/screening.ts），
    # 整轮重排的总预算必须留出余量，否则同步入口拿不到结果。
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("LLM_RERANK_TOTAL_BUDGET_SEC", None)
        config = ScreeningRuntimeConfig.from_env()

    assert config.llm_total_budget_sec == DEFAULT_RANKING_TOTAL_BUDGET_SEC
    assert 0 < config.llm_total_budget_sec <= 170


def test_screening_ranking_retries_default_allows_one_recovery_attempt() -> None:
    # 推理型模型偶发返回空响应，重试次数为 1 时一次失败就直接降级为纯因子排序。
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("LLM_MAX_RETRIES", None)
        config = ScreeningRuntimeConfig.from_env()

    assert config.llm_max_retries >= 2


def test_screening_ranking_max_tokens_default_fits_full_ranking_json() -> None:
    # 30 个候选取值的完整排名 JSON 约需 6-7k 输出 token，推理型模型还要额外消耗
    # reasoning token；默认值过小会把响应截断成非法 JSON，导致整轮 LLM 重排降级。
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("LLM_MAX_TOKENS", None)
        config = ScreeningRuntimeConfig.from_env()

    assert config.llm_max_tokens == DEFAULT_RANKING_MAX_TOKENS
    assert config.llm_max_tokens >= 16384


def test_screening_config_reads_snapshot_cache_ttl() -> None:
    with patch.dict(
        os.environ,
        {"SCREENING_SNAPSHOT_CACHE_TTL_SEC": "120"},
        clear=False,
    ):
        config = ScreeningRuntimeConfig.from_env()

    assert config.snapshot_cache_ttl_seconds == 120.0


def test_pipeline_passes_daily_history_cache_settings_to_enrichment(monkeypatch) -> None:
    snapshot_df = pd.DataFrame(
        [
            {
                "code": "000001",
                "name": "Ping An",
                "price": 10.0,
                "change_pct": 1.2,
                "amount": 200_000_000.0,
            }
        ]
    )
    snapshot_df.attrs.update({
        "snapshot_source": "sina",
        "source_errors": [],
        "fallback_used": False,
    })
    strategy = Strategy(
        name="demo",
        display_name="Demo",
        description="demo",
        screening=ScreeningConfig(
            enabled=True,
            market_scope=["cn"],
            hard_filters=HardFilterConfig(),
            factor_weights={"value": 1.0},
            max_output=3,
        ),
    )
    config = ScreeningRuntimeConfig(
        strategies_dir=SCREENING_ROOT / "strategies",
        daily_enrich_enabled=True,
        daily_history_cache_dir=Path("/tmp/daily-history-cache"),
        daily_history_cache_ttl_hours=6,
        post_analyzers=[],
        risk_enabled=False,
        portfolio_diversity_enabled=False,
    )
    captured: dict[str, object] = {}

    def fake_enrich_daily_features(df: pd.DataFrame, **kwargs):
        captured.update(kwargs)
        enriched = df.copy()
        enriched["daily_source"] = "cache"
        enriched.attrs["daily_errors"] = []
        enriched.attrs["daily_success_count"] = len(enriched)
        enriched.attrs["daily_source_counts"] = {"cache": len(enriched)}
        enriched.attrs["daily_quality_flag_counts"] = {}
        enriched.attrs["daily_source_order_notes"] = []
        enriched.attrs["daily_source_health"] = {}
        return enriched

    monkeypatch.setattr(screening_pipeline, "load_all_strategies", lambda _path: {"demo": strategy})
    monkeypatch.setattr(screening_pipeline, "fetch_snapshot_with_fallback", lambda *args, **kwargs: snapshot_df.copy())
    monkeypatch.setattr(screening_pipeline, "apply_hard_filters", lambda df, _filters: df.copy())
    monkeypatch.setattr(
        screening_pipeline,
        "compute_screen_scores",
        lambda df, _screening: df.assign(screen_score=88.0),
    )
    monkeypatch.setattr(screening_pipeline, "enrich_daily_features", fake_enrich_daily_features)
    monkeypatch.setattr(screening_pipeline, "apply_dsa_provider_context", lambda picks, _context: [])
    monkeypatch.setattr(screening_pipeline, "apply_risk_overlay", lambda picks, **kwargs: (picks, []))
    monkeypatch.setattr(screening_pipeline, "apply_portfolio_overlay", lambda picks, **kwargs: (picks, []))
    monkeypatch.setattr(screening_pipeline, "run_post_analyzers", lambda picks, **kwargs: (picks, []))

    history_fetcher = lambda *_args, **_kwargs: pd.DataFrame()
    result = screening_pipeline.screen(
        "demo",
        use_llm=False,
        config=config,
        daily_history_fetcher=history_fetcher,
    )

    assert captured["cache_dir"] == Path("/tmp/daily-history-cache")
    assert captured["cache_ttl_seconds"] == 6 * 60 * 60
    assert captured["history_fetcher"] is history_fetcher
    assert result.daily_enriched is True
    assert result.effective_factor_weights == {"value": 1.0}


def test_dsa_post_analyzer_records_attempted_and_capped_statuses(monkeypatch) -> None:
    picks = [
        Pick(
            rank=index,
            code=f"00000{index}",
            name=f"Stock {index}",
            final_score=90.0 - index,
            screen_score=90.0 - index,
        )
        for index in range(1, 5)
    ]
    config = ScreeningRuntimeConfig(
        strategies_dir=SCREENING_ROOT / "strategies",
        dsa_api_url="https://dsa.example",
    )

    def fake_analyze(candidates, **_kwargs):
        candidates[0].deep_analysis_status = "completed"
        candidates[0].deep_analysis_summary = "completed"
        candidates[1].deep_analysis_status = "failed"
        candidates[1].deep_analysis_summary = "failed"
        return candidates, ["one failure"]

    monkeypatch.setattr(screening_post_analysis, "analyze_picks_with_dsa", fake_analyze)
    # A completed remote overlay can move an attempted pick below an
    # unattempted one. Status ownership must follow the original attempted
    # objects, not the post-overlay list positions.
    monkeypatch.setattr(
        screening_post_analysis,
        "apply_dsa_overlay",
        lambda candidates: [candidates[2], candidates[0], candidates[3], candidates[1]],
    )

    analyzed, degradation = screening_post_analysis.run_post_analyzers(
        picks,
        analyzer_names=["dsa"],
        run_id="run-1",
        config=config,
        max_picks=2,
    )

    status_by_code = {
        pick.code: pick.post_analysis_status.get("dsa")
        for pick in analyzed
    }
    assert status_by_code == {
        "000001": "completed",
        "000002": "failed",
        "000003": "skipped",
        "000004": "skipped",
    }
    assert degradation == ["one failure"]


def test_scorecard_reranks_before_capped_dsa_analyzer(monkeypatch) -> None:
    picks = [
        Pick(
            rank=index,
            code=f"00000{index}",
            name=f"Stock {index}",
            final_score=91.0 - index,
            screen_score=91.0 - index,
            factor_scores={"value": 50.0, "stability": 50.0},
        )
        for index in range(1, 5)
    ]
    # The original fourth candidate crosses the remote Top-3 cutoff after the
    # full-pool scorecard applies its value/quality bonus.
    picks[3].factor_scores = {"value": 100.0, "stability": 100.0}
    config = ScreeningRuntimeConfig(
        strategies_dir=SCREENING_ROOT / "strategies",
        dsa_api_url="https://dsa.example",
    )
    attempted_codes: list[str] = []

    def fake_analyze(candidates, *, max_picks, **_kwargs):
        attempted = candidates[:max_picks]
        attempted_codes.extend(pick.code for pick in attempted)
        for pick in attempted:
            pick.deep_analysis_status = "completed"
        return candidates, []

    monkeypatch.setattr(screening_post_analysis, "analyze_picks_with_dsa", fake_analyze)
    monkeypatch.setattr(screening_post_analysis, "apply_dsa_overlay", lambda candidates: candidates)

    analyzed, degradation = screening_post_analysis.run_post_analyzers(
        picks,
        analyzer_names=["scorecard", "dsa"],
        run_id="run-1",
        config=config,
        max_picks=3,
    )

    assert attempted_codes == ["000001", "000004", "000002"]
    assert {
        pick.code: pick.post_analysis_status.get("dsa")
        for pick in analyzed
    } == {
        "000004": "completed",
        "000001": "completed",
        "000002": "completed",
        "000003": "skipped",
    }
    assert degradation == []


def test_external_post_analyzer_rejects_results_beyond_remote_cap(monkeypatch) -> None:
    picks = [
        Pick(
            rank=index,
            code=f"00000{index}",
            name=f"Stock {index}",
            final_score=90.0 - index,
            screen_score=90.0 - index,
        )
        for index in range(1, 4)
    ]
    config = ScreeningRuntimeConfig(
        strategies_dir=SCREENING_ROOT / "strategies",
        post_analyzer_url="https://analyzer.example/rank",
    )
    captured = {}

    def fake_post(_url, *, json, timeout):
        captured["payload"] = json
        captured["timeout"] = timeout
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: [
                {"code": "000001", "score_delta": 1.0, "risk_flags": ["submitted"]},
                {"code": "000001", "score_delta": 50.0, "risk_flags": ["duplicate"]},
                {"code": "000003", "score_delta": 50.0, "risk_flags": ["not-submitted"]},
            ],
        )

    monkeypatch.setattr(screening_post_analysis.requests, "post", fake_post)

    analyzed, degradation = screening_post_analysis.run_post_analyzers(
        picks,
        analyzer_names=["external_http"],
        run_id="run-1",
        config=config,
        max_picks=2,
    )

    by_code = {pick.code: pick for pick in analyzed}
    assert [item["code"] for item in captured["payload"]["candidates"]] == ["000001", "000002"]
    assert by_code["000001"].final_score == 90.0
    assert by_code["000001"].risk_flags == ["submitted"]
    assert by_code["000001"].post_analysis_status["external_http"] == "completed"
    assert by_code["000002"].post_analysis_status["external_http"] == "failed"
    assert by_code["000003"].final_score == 87.0
    assert by_code["000003"].risk_flags == []
    assert by_code["000003"].post_analysis_status["external_http"] == "skipped"
    assert degradation == []


def test_pipeline_uses_ranker_success_flag_instead_of_partial_llm_scores(monkeypatch) -> None:
    snapshot_df = pd.DataFrame(
        [
            {
                "code": "000001",
                "name": "Ping An",
                "price": 10.0,
                "change_pct": 1.2,
                "amount": 200_000_000.0,
            }
        ]
    )
    snapshot_df.attrs.update({
        "snapshot_source": "sina",
        "source_errors": [],
        "fallback_used": False,
    })
    strategy = Strategy(
        name="demo",
        display_name="Demo",
        description="demo",
        screening=ScreeningConfig(
            enabled=True,
            market_scope=["cn"],
            hard_filters=HardFilterConfig(),
            factor_weights={"value": 1.0},
            max_output=3,
        ),
    )
    config = ScreeningRuntimeConfig(
        strategies_dir=SCREENING_ROOT / "strategies",
        llm_model="openai/gpt-5-mini",
        llm_api_key="test-key",
        post_analyzers=[],
        risk_enabled=False,
        portfolio_diversity_enabled=False,
    )

    def fake_ranker(picks, *_args, **_kwargs):
        leaked_pick = picks[0]
        leaked_pick.llm_score = 99.0
        return SimpleNamespace(
            picks=picks,
            ranked=False,
            market_view="",
            selection_logic="",
            portfolio_risk="",
            coverage=0.5,
            errors=["coverage below threshold"],
        )

    monkeypatch.setattr(screening_pipeline, "load_all_strategies", lambda _path: {"demo": strategy})
    monkeypatch.setattr(screening_pipeline, "fetch_snapshot_with_fallback", lambda *args, **kwargs: snapshot_df.copy())
    monkeypatch.setattr(screening_pipeline, "apply_hard_filters", lambda df, _filters: df.copy())
    monkeypatch.setattr(
        screening_pipeline,
        "compute_screen_scores",
        lambda df, _screening: df.assign(screen_score=88.0),
    )
    monkeypatch.setattr(screening_pipeline, "apply_dsa_provider_context", lambda picks, _context: [])
    monkeypatch.setattr(screening_pipeline, "rank_candidates_with_metadata", fake_ranker)
    monkeypatch.setattr(screening_pipeline, "apply_risk_overlay", lambda picks, **kwargs: (picks, []))
    monkeypatch.setattr(screening_pipeline, "apply_portfolio_overlay", lambda picks, **kwargs: (picks, []))
    monkeypatch.setattr(screening_pipeline, "run_post_analyzers", lambda picks, **kwargs: (picks, []))

    result = screening_pipeline.screen("demo", use_llm=True, config=config)

    assert result.llm_ranked is False
    assert result.picks[0].llm_score is None
    assert result.picks[0].final_score == result.picks[0].screen_score
    assert "LLM ranking failed: fell back to screen_score" in result.degradation


def test_default_scorecard_scores_full_pool_before_seeded_rotation(monkeypatch) -> None:
    snapshot_df = pd.DataFrame([
        {
            "code": f"00000{index}",
            "name": f"Stock {index}",
            "price": 10.0,
            "change_pct": 1.0,
            "amount": 200_000_000.0,
            "raw_score": score,
        }
        for index, score in enumerate([84.2, 84.1, 84.0, 83.9, 83.8], start=1)
    ])
    snapshot_df.attrs.update({
        "snapshot_source": "sina",
        "source_errors": [],
        "fallback_used": False,
    })
    strategy = Strategy(
        name="demo",
        display_name="Demo",
        description="demo",
        screening=ScreeningConfig(
            enabled=True,
            market_scope=["cn"],
            hard_filters=HardFilterConfig(),
            factor_weights={"value": 1.0},
            max_output=3,
        ),
    )
    config = ScreeningRuntimeConfig(
        strategies_dir=SCREENING_ROOT / "strategies",
        post_analyzers=["scorecard"],
        post_analysis_max_picks=3,
        llm_candidate_multiplier=2,
        llm_max_candidates=10,
        risk_enabled=False,
        portfolio_diversity_enabled=False,
    )
    observed_statuses: list[list[str | None]] = []
    original_variant = screening_pipeline.apply_seeded_selection_variant

    def capture_variant(picks, **kwargs):
        observed_statuses.append([
            pick.post_analysis_status.get("scorecard") for pick in picks
        ])
        return original_variant(picks, **kwargs)

    run_ids = iter(f"{index:012d}" for index in range(20))
    monkeypatch.setattr(screening_pipeline, "load_all_strategies", lambda _path: {"demo": strategy})
    monkeypatch.setattr(screening_pipeline, "fetch_snapshot_with_fallback", lambda *args, **kwargs: snapshot_df.copy())
    monkeypatch.setattr(screening_pipeline, "apply_hard_filters", lambda df, _filters: df.copy())
    monkeypatch.setattr(
        screening_pipeline,
        "compute_screen_scores",
        lambda df, _screening: df.assign(screen_score=df["raw_score"]),
    )
    monkeypatch.setattr(screening_pipeline, "apply_dsa_provider_context", lambda picks, _context: [])
    monkeypatch.setattr(screening_pipeline, "apply_seeded_selection_variant", capture_variant)
    monkeypatch.setattr(screening_pipeline.uuid, "uuid4", lambda: SimpleNamespace(hex=next(run_ids)))

    variants = {
        tuple(
            pick.code
            for pick in screening_pipeline.screen(
                "demo",
                max_output=3,
                use_llm=False,
                selection_seed="browser-a",
                config=config,
            ).picks
        )
        for _ in range(20)
    }

    assert all(statuses == ["completed"] * 5 for statuses in observed_statuses)
    assert len(variants) >= 2


def test_dsa_provider_context_respects_host_max_candidates_setting() -> None:
    picks = [
        Pick(rank=index + 1, code=f"00000{index + 1}", name=f"Stock {index + 1}", final_score=90.0, screen_score=90.0)
        for index in range(5)
    ]
    requested_codes: list[str] = []

    def get_candidate_context(code: str, _name: str) -> dict[str, object]:
        requested_codes.append(code)
        return {"enriched": True, "quote": {"price": 10.0}}

    notes = apply_dsa_provider_context(
        picks,
        {"dsa": {"max_candidates": 3, "get_candidate_context": get_candidate_context}},
    )

    assert requested_codes == ["000001", "000002", "000003"]
    assert all(pick.dsa_context.get("enriched") is True for pick in picks[:3])
    assert all(pick.dsa_context == {} for pick in picks[3:])
    assert notes == ["DSA provider context applied 3 of 3 candidates"]


def test_hard_filter_and_factor_scoring_keep_core_semantics() -> None:
    frame = pd.DataFrame(
        [
            {
                "code": "low_value",
                "name": "Low Value",
                "price": 10.0,
                "amount": 200_000_000,
                "pe_ratio": 5.0,
                "pb_ratio": 0.6,
                "turnover_rate": 2.0,
                "volume_ratio": 1.2,
                "change_pct": 0.0,
            },
            {
                "code": "high_value",
                "name": "High Value",
                "price": 10.0,
                "amount": 20_000_000,
                "pe_ratio": 15.0,
                "pb_ratio": 2.0,
                "turnover_rate": 2.0,
                "volume_ratio": 1.2,
                "change_pct": 0.0,
            },
        ]
    )

    filtered = apply_hard_filters(frame, HardFilterConfig(amount_min=100_000_000))
    assert filtered["code"].tolist() == ["low_value"]

    scored = compute_screen_scores(
        frame,
        ScreeningConfig(factor_weights={"value": 1.0}),
    ).set_index("code")
    assert scored.loc["low_value", "screen_score"] > scored.loc["high_value", "screen_score"]


def test_snapshot_schema_mismatch_counts_toward_source_circuit_breaker(
    monkeypatch,
) -> None:
    bad_snapshot = pd.DataFrame([{"code": "000001", "name": "Ping An", "price": 10.0}])
    good_snapshot = pd.DataFrame(
        [{"code": "000001", "name": "Ping An", "price": 10.0, "volume_ratio": 1.5}]
    )
    source_health: dict[str, dict[str, object]] = {}
    calls: list[str] = []

    def fake_fetch(source: str) -> pd.DataFrame:
        calls.append(source)
        if source == "sina":
            return bad_snapshot
        if source == "efinance":
            return good_snapshot.copy()
        raise AssertionError(f"unexpected source {source}")

    monkeypatch.setattr(screening_snapshot, "_SOURCE_HEALTH", source_health)
    monkeypatch.setattr(screening_snapshot, "fetch_cn_snapshot", fake_fetch)

    for _ in range(3):
        result = screening_snapshot.fetch_snapshot_with_fallback(
            ["sina", "efinance"],
            required_columns=["volume_ratio"],
        )
        assert result.attrs["snapshot_source"] == "efinance"

    health = screening_snapshot.snapshot_source_health_snapshot(["sina"])
    assert health["sina"]["failures"] == 3
    assert health["sina"]["disabled"] is True

    calls.clear()
    result = screening_snapshot.fetch_snapshot_with_fallback(
        ["sina", "efinance"],
        required_columns=["volume_ratio"],
    )

    assert calls == ["efinance"]
    assert result.attrs["snapshot_source"] == "efinance"
    assert "temporarily disabled" in result.attrs["source_errors"][0]


def test_sina_snapshot_uses_timeout_wrapper(monkeypatch) -> None:
    expected = pd.DataFrame([{"code": "000001"}])
    captured: dict[str, object] = {}

    def fake_wrapper(fetcher, *, source: str) -> pd.DataFrame:
        captured["fetcher"] = fetcher
        captured["source"] = source
        return expected

    monkeypatch.setattr(screening_snapshot, "_call_snapshot_wrapper", fake_wrapper)
    monkeypatch.setattr(screening_snapshot, "_fetch_sina", lambda: expected)

    result = screening_snapshot.fetch_cn_snapshot("sina")

    assert result is expected
    assert captured["source"] == "sina"
    assert captured["fetcher"] is screening_snapshot._fetch_sina


def test_em_datacenter_snapshot_uses_timeout_wrapper(monkeypatch) -> None:
    expected = pd.DataFrame([{"code": "000001"}])
    captured: dict[str, object] = {}

    def fake_wrapper(fetcher, *, source: str) -> pd.DataFrame:
        captured["fetcher"] = fetcher
        captured["source"] = source
        return expected

    monkeypatch.setattr(screening_snapshot, "_call_snapshot_wrapper", fake_wrapper)
    monkeypatch.setattr(screening_snapshot, "_fetch_em_datacenter", lambda: expected)

    result = screening_snapshot.fetch_cn_snapshot("em_datacenter")

    assert result is expected
    assert captured["source"] == "em_datacenter"
    assert captured["fetcher"] is screening_snapshot._fetch_em_datacenter


def test_em_datacenter_timeout_falls_back_to_last_good_snapshot(tmp_path, monkeypatch) -> None:
    cached = pd.DataFrame(
        [{"code": "000001", "name": "Ping An", "price": 10.0, "volume_ratio": 1.5}]
    )
    cached.attrs["snapshot_source"] = "cached:last_good"
    cache_path = tmp_path / "snapshot-cache.json"
    screening_snapshot._write_last_good_snapshot(cache_path, cached)

    def fake_wrapper(fetcher, *, source: str) -> pd.DataFrame:
        assert source == "em_datacenter"
        assert fetcher is screening_snapshot._fetch_em_datacenter
        raise RuntimeError("snapshot source em_datacenter timed out")

    monkeypatch.setattr(screening_snapshot, "_call_snapshot_wrapper", fake_wrapper)

    result = screening_snapshot.fetch_snapshot_with_fallback(
        ["em_datacenter"],
        required_columns=["volume_ratio"],
        fallback_snapshot_path=cache_path,
    )

    assert result.attrs["fallback_used"] is True
    assert result.attrs["snapshot_source"] == "last_good_cache"
    assert result.loc[0, "code"] == "000001"


def test_fresh_snapshot_cache_skips_live_sources(tmp_path, monkeypatch) -> None:
    cached = pd.DataFrame(
        [{"code": "000001", "name": "Ping An", "price": 10.0, "volume_ratio": 1.5}]
    )
    cached.attrs["snapshot_source"] = "sina"
    cache_path = tmp_path / "snapshot-cache.json"
    screening_snapshot._write_last_good_snapshot(cache_path, cached)
    live_fetch = patch.object(
        screening_snapshot,
        "fetch_cn_snapshot",
        side_effect=AssertionError("fresh cache should avoid live snapshot calls"),
    )

    with live_fetch as fetch_mock:
        result = screening_snapshot.fetch_snapshot_with_fallback(
            ["sina"],
            required_columns=["volume_ratio"],
            fallback_snapshot_path=cache_path,
            cache_ttl_seconds=300,
        )

    fetch_mock.assert_not_called()
    assert result.attrs["snapshot_source"] == "last_good_cache"
    assert result.attrs["cache_used"] is True
    assert result.attrs["fallback_used"] is False
    assert result.attrs["stale"] is False
    assert result.attrs["last_good_snapshot_source"] == "sina"


def test_fresh_snapshot_cache_ignores_mismatched_source(tmp_path, monkeypatch) -> None:
    cached = pd.DataFrame(
        [{"code": "000001", "name": "Ping An", "price": 10.0, "volume_ratio": 1.5}]
    )
    cached.attrs["snapshot_source"] = "sina"
    cache_path = tmp_path / "snapshot-cache.json"
    screening_snapshot._write_last_good_snapshot(cache_path, cached)

    live = pd.DataFrame(
        [{"code": "000002", "name": "Vanke", "price": 11.0, "volume_ratio": 2.0}]
    )
    live.attrs["snapshot_source"] = "tushare"
    live_fetch = patch.object(
        screening_snapshot,
        "fetch_cn_snapshot",
        autospec=True,
        return_value=live,
    )

    with live_fetch as fetch_mock:
        result = screening_snapshot.fetch_snapshot_with_fallback(
            ["tushare"],
            required_columns=["volume_ratio"],
            fallback_snapshot_path=cache_path,
            cache_ttl_seconds=300,
        )

    fetch_mock.assert_called_once_with("tushare")
    assert result.loc[0, "code"] == "000002"
    assert result.attrs["snapshot_source"] == "tushare"
    assert result.attrs["fallback_used"] is False
    assert result.attrs["stale"] is False


def test_fresh_snapshot_cache_ignores_non_primary_source(tmp_path, monkeypatch) -> None:
    cached = pd.DataFrame(
        [{"code": "000001", "name": "Ping An", "price": 10.0, "volume_ratio": 1.5}]
    )
    cached.attrs["snapshot_source"] = "sina"
    cache_path = tmp_path / "snapshot-cache.json"
    screening_snapshot._write_last_good_snapshot(cache_path, cached)

    live = pd.DataFrame(
        [{"code": "000002", "name": "Vanke", "price": 11.0, "volume_ratio": 2.0}]
    )
    live.attrs["snapshot_source"] = "tushare"
    live_fetch = patch.object(
        screening_snapshot,
        "fetch_cn_snapshot",
        autospec=True,
        return_value=live,
    )

    with live_fetch as fetch_mock:
        result = screening_snapshot.fetch_snapshot_with_fallback(
            ["tushare", "sina"],
            required_columns=["volume_ratio"],
            fallback_snapshot_path=cache_path,
            cache_ttl_seconds=300,
        )

    fetch_mock.assert_called_once_with("tushare")
    assert result.loc[0, "code"] == "000002"
    assert result.attrs["snapshot_source"] == "tushare"
    assert result.attrs["fallback_used"] is False
    assert result.attrs["stale"] is False


def test_fresh_snapshot_cache_reuses_fallback_from_same_source_chain(tmp_path, monkeypatch) -> None:
    cache_path = tmp_path / "snapshot-cache.json"
    live = pd.DataFrame(
        [{"code": "000002", "name": "Vanke", "price": 11.0, "volume_ratio": 2.0}]
    )
    live.attrs["snapshot_source"] = "sina"

    first_fetch = patch.object(
        screening_snapshot,
        "fetch_cn_snapshot",
        autospec=True,
        side_effect=[RuntimeError("tushare unavailable"), live],
    )
    with first_fetch as fetch_mock:
        first = screening_snapshot.fetch_snapshot_with_fallback(
            ["tushare", "sina"],
            required_columns=["volume_ratio"],
            fallback_snapshot_path=cache_path,
            cache_ttl_seconds=300,
        )

    assert fetch_mock.call_args_list == [call("tushare"), call("sina")]
    assert first.attrs["snapshot_source"] == "sina"

    second_fetch = patch.object(
        screening_snapshot,
        "fetch_cn_snapshot",
        side_effect=AssertionError("same-chain fresh cache should avoid live calls"),
    )
    with second_fetch as fetch_mock:
        second = screening_snapshot.fetch_snapshot_with_fallback(
            ["tushare", "sina"],
            required_columns=["volume_ratio"],
            fallback_snapshot_path=cache_path,
            cache_ttl_seconds=300,
        )

    fetch_mock.assert_not_called()
    assert second.attrs["snapshot_source"] == "last_good_cache"
    assert second.attrs["last_good_snapshot_source"] == "sina"
    assert second.attrs["fallback_used"] is False
