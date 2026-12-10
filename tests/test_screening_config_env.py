# -*- coding: utf-8 -*-
"""Env parsing for the screening runtime ``Config.from_env``."""

import json
import os
import sys
import threading
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import pandas as pd

from src.config import Config as DsaConfig
from src.llm.transport import create_native_transport, set_default_transport
from src.services import screening_service
from src.services.screening import daily as screening_daily
from src.services.screening import industry as screening_industry
from src.services.screening import pipeline as screening_pipeline
from src.services.screening import snapshot as screening_snapshot
from src.services.screening import snapshot_us as screening_snapshot_us
from src.services.screening import source_guard as screening_source_guard
from src.services.screening.config import (
    DEFAULT_RANKING_MAX_TOKENS,
    Config as ScreeningPipelineConfig,
    get_screening_env_value,
    screening_runtime_env,
)
from src.services.screening.strategy import list_strategies


class _ConcurrentKeyRemovalEnviron:
    """Test double that deletes a key right after iteration enumerates it."""

    def __init__(self, initial: dict[str, str], *, vanish_key: str) -> None:
        self._data = dict(initial)
        self._vanish_key = vanish_key

    def __iter__(self):
        keys = list(self._data)
        self._data.pop(self._vanish_key, None)
        return iter(keys)

    def keys(self):
        return self._data.keys()

    def get(self, key: str, default=None):
        return self._data.get(key, default)

    def __getitem__(self, key: str) -> str:
        return self._data[key]

    def __contains__(self, key: object) -> bool:
        return key in self._data


class ScreeningConfigIntEnvTestCase(unittest.TestCase):
    def _from_env(self, env: dict) -> ScreeningPipelineConfig:
        with patch.dict(os.environ, env, clear=True):
            return ScreeningPipelineConfig.from_env()

    def test_request_overrides_do_not_install_dotenv_or_request_values(self) -> None:
        with TemporaryDirectory() as directory:
            env_file = Path(directory) / "screening.env"
            env_file.write_text("LLM_CONTEXT=from file\nDAILY_FETCH_RETRIES=8\n", encoding="utf-8")
            baseline = {"SCREENING_ENV_FILE": str(env_file), "DAILY_FETCH_RETRIES": "4"}
            with patch.dict(os.environ, baseline, clear=True):
                config = ScreeningPipelineConfig.from_env(overrides={"DAILY_FETCH_RETRIES": "1"})
                self.assertEqual(dict(os.environ), baseline)
            self.assertEqual(config.llm_context, "from file")
            self.assertEqual(config.daily_fetch_retries, 1)

    def test_no_overrides_from_env_and_strategy_probe_never_mutate_os_environ(self) -> None:
        with TemporaryDirectory() as directory:
            env_file = Path(directory) / "screening.env"
            env_file.write_text(
                "LLM_CONTEXT=initial file context\n"
                "SCREENING_SNAPSHOT_CALL_TIMEOUT_SEC=12\n",
                encoding="utf-8",
            )
            baseline = {"SCREENING_ENV_FILE": str(env_file)}
            with patch.dict(os.environ, baseline, clear=True):
                strategies = list_strategies()
                self.assertGreater(len(strategies), 0)
                self.assertEqual(dict(os.environ), baseline)

                first = ScreeningPipelineConfig.from_env()
                self.assertEqual(first.llm_context, "initial file context")
                self.assertEqual(dict(os.environ), baseline)

                # Removing a key from dotenv takes effect on the next read without touching os.environ.
                env_file.write_text("LLM_CONTEXT=updated file context without timeout\n", encoding="utf-8")
                second = ScreeningPipelineConfig.from_env()
                self.assertEqual(second.llm_context, "updated file context without timeout")
                self.assertNotIn("SCREENING_SNAPSHOT_CALL_TIMEOUT_SEC", second.runtime_env or {})
                self.assertEqual(dict(os.environ), baseline)

    def test_from_env_survives_concurrent_os_environ_key_removal_in_both_branches(self) -> None:
        # Deterministic repro of the CPython os.environ.copy() KeyError race (OR-COR-5747206b & OR-COR-1da834cb).
        for overrides in (None, {"DAILY_FETCH_RETRIES": "1"}):
            racing_env = _ConcurrentKeyRemovalEnviron(
                {
                    "SCREENING_SNAPSHOT_CALL_TIMEOUT_SEC": "15",
                    "DAILY_FETCH_RETRIES": "4",
                },
                vanish_key="SCREENING_SNAPSHOT_CALL_TIMEOUT_SEC",
            )
            with patch("src.services.screening.config.os.environ", racing_env):
                cfg = ScreeningPipelineConfig.from_env(overrides=overrides)
            expected_retries = 1 if overrides else 4
            self.assertEqual(cfg.daily_fetch_retries, expected_retries)
            self.assertNotIn("SCREENING_SNAPSHOT_CALL_TIMEOUT_SEC", cfg.runtime_env or {})

        # Real multi-threaded stress: parallel strategy probes + request from_env + external env key churn.
        with TemporaryDirectory() as directory:
            env_file = Path(directory) / "screening.env"
            env_file.write_text("LLM_CONTEXT=stress-v1\n", encoding="utf-8")
            errors: list[BaseException] = []
            stop_event = threading.Event()

            def churn_env() -> None:
                try:
                    for idx in range(200):
                        key = f"SCREENING_TRANSIENT_KEY_{idx % 5}"
                        os.environ[key] = str(idx)
                        os.environ.pop(key, None)
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)
                finally:
                    stop_event.set()

            def probe_and_build(with_overrides: bool) -> None:
                try:
                    while not stop_event.is_set():
                        if with_overrides:
                            ScreeningPipelineConfig.from_env(overrides={"DAILY_FETCH_RETRIES": "2"})
                        else:
                            list_strategies()
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            with patch.dict(os.environ, {"SCREENING_ENV_FILE": str(env_file)}, clear=True):
                threads = [
                    threading.Thread(target=churn_env),
                    threading.Thread(target=probe_and_build, args=(False,)),
                    threading.Thread(target=probe_and_build, args=(True,)),
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=15)

            self.assertEqual(errors, [])

    def test_screening_service_tushare_snapshot_and_daily_fallback_honor_rotated_dotenv(self) -> None:
        # End-to-end regression for OR-COM-8ec25042 & OR-COM-e15410c0 without mocking out the pipeline.
        with TemporaryDirectory() as directory:
            tmp_dir = Path(directory)
            env_file = tmp_dir / "screening.env"
            old_token = "old-denied-tushare-token"
            old_url = "https://old-tushare.example/v1"
            new_token = "new-rotated-tushare-token-999"
            new_url = "https://new-tushare.example/v2/pro"

            def write_env(*, token: str, http_url: str, snapshot_priority: str) -> None:
                env_file.write_text(
                    "\n".join([
                        f"SNAPSHOT_SOURCE_PRIORITY={snapshot_priority}",
                        f"TUSHARE_TOKEN={token}",
                        f"TUSHARE_HTTP_URL={http_url}",
                        "TUSHARE_TRADE_DATE=20260320",
                        "TUSHARE_DAILY_ADJ=none",
                        "DAILY_ENRICH_ENABLED=true",
                        "DAILY_SOURCE=tushare",
                        "DAILY_FETCH_RETRIES=0",
                        "DAILY_FETCH_MAX_WORKERS=2",
                        f"SCREENING_DATA_DIR={tmp_dir / 'data'}",
                        "SCREENING_FALLBACK_SNAPSHOT_PATH=none",
                        "SCREENING_SNAPSHOT_CACHE_TTL_SEC=0",
                        "SCREENING_SNAPSHOT_CALL_TIMEOUT_SEC=5",
                        "SCREENING_DAILY_CALL_TIMEOUT_SEC=5",
                    ])
                    + "\n",
                    encoding="utf-8",
                )

            recorded_calls: list[tuple[str, str, str]] = []

            class FakeProApi:
                def __init__(self, token: str) -> None:
                    self._DataApi__token = token
                    self._DataApi__http_url = ""

                def _current_pair(self) -> tuple[str, str]:
                    return str(self._DataApi__token), str(self._DataApi__http_url)

                def daily(self, **kwargs):
                    token, http_url = self._current_pair()
                    kind = "snapshot_daily" if "trade_date" in kwargs else "history_daily"
                    recorded_calls.append((kind, token, http_url))
                    if token != new_token or http_url != new_url:
                        raise RuntimeError("抱歉，您没有访问该接口的权限，积分不足")
                    if "trade_date" in kwargs:
                        return pd.DataFrame([
                            {
                                "ts_code": "600036.SH",
                                "trade_date": "20260320",
                                "close": 32.0,
                                "pct_chg": 1.2,
                                "amount": 180000.0,
                            },
                            {
                                "ts_code": "601166.SH",
                                "trade_date": "20260320",
                                "close": 18.0,
                                "pct_chg": 0.9,
                                "amount": 150000.0,
                            },
                        ])
                    dates = pd.date_range(end="2026-03-20", periods=40, freq="B")
                    return pd.DataFrame({
                        "ts_code": [kwargs["ts_code"]] * len(dates),
                        "trade_date": [d.strftime("%Y%m%d") for d in dates],
                        "open": [20.0 + i * 0.1 for i in range(len(dates))],
                        "high": [20.5 + i * 0.1 for i in range(len(dates))],
                        "low": [19.8 + i * 0.1 for i in range(len(dates))],
                        "close": [20.2 + i * 0.1 for i in range(len(dates))],
                        "vol": [100000.0] * len(dates),
                        "amount": [200000.0] * len(dates),
                    })

                def daily_basic(self, **_kwargs):
                    return pd.DataFrame([
                        {
                            "ts_code": "600036.SH",
                            "turnover_rate": 1.8,
                            "volume_ratio": 1.2,
                            "pe": 7.5,
                            "pb": 1.0,
                            "total_mv": 2_000_000.0,
                            "circ_mv": 1_800_000.0,
                        },
                        {
                            "ts_code": "601166.SH",
                            "turnover_rate": 1.5,
                            "volume_ratio": 1.1,
                            "pe": 6.5,
                            "pb": 0.8,
                            "total_mv": 1_500_000.0,
                            "circ_mv": 1_400_000.0,
                        },
                    ])

                def stock_basic(self, **_kwargs):
                    return pd.DataFrame([
                        {"ts_code": "600036.SH", "symbol": "600036", "name": "招行样本", "industry": "银行"},
                        {"ts_code": "601166.SH", "symbol": "601166", "name": "兴业样本", "industry": "银行"},
                    ])

            fake_tushare = types.ModuleType("tushare")
            fake_tushare.pro_api = lambda token: FakeProApi(token)  # type: ignore[attr-defined]

            write_env(token=old_token, http_url=old_url, snapshot_priority="tushare")
            baseline = {"SCREENING_ENV_FILE": str(env_file)}
            dsa_config = DsaConfig(screening_enabled=True)

            saved_snap_health = dict(screening_snapshot._SOURCE_HEALTH)
            saved_daily_health = dict(screening_daily._SOURCE_HEALTH)
            screening_snapshot._SOURCE_HEALTH.clear()
            screening_daily._SOURCE_HEALTH.clear()
            try:
                with (
                    patch.dict(os.environ, baseline, clear=True),
                    patch.dict(sys.modules, {"tushare": fake_tushare}),
                    patch.object(
                        screening_service,
                        "get_dsa_daily_history",
                        side_effect=RuntimeError("dsa daily unavailable"),
                    ),
                    patch.object(
                        screening_service,
                        "_enrich_candidates_with_dsa",
                        side_effect=lambda items, **_kwargs: (items, {"enriched": False}),
                    ),
                    patch.object(
                        screening_service,
                        "get_dsa_realtime_quote",
                        return_value={},
                    ),
                    patch.object(
                        screening_service,
                        "get_dsa_candidate_context",
                        return_value={},
                    ),
                    patch(
                        "data_provider.base.DataFetcherManager.get_realtime_quote",
                        return_value=None,
                    ),
                    patch.object(
                        screening_daily,
                        "daily_history_is_stale",
                        return_value=False,
                    ),
                ):
                    # Preflight + first run with old dotenv triggers Tushare permission cooldown.
                    self.assertGreater(len(list_strategies()), 0)
                    self.assertEqual(dict(os.environ), baseline)

                    old_cfg = ScreeningPipelineConfig.from_env()
                    with screening_runtime_env(old_cfg.runtime_env):
                        with self.assertRaises(RuntimeError):
                            screening_snapshot.fetch_snapshot_with_fallback(["tushare"])
                        with self.assertRaises(RuntimeError):
                            screening_daily.fetch_daily_history("600036", source="tushare", retries=0)

                    # Status health check must NOT accidentally clear dotenv-scoped permission cooldown.
                    health_before = screening_service._get_screening_source_health_snapshot()
                    self.assertTrue(health_before["snapshot"]["tushare"]["disabled"])
                    self.assertTrue(health_before["daily"]["tushare"]["disabled"])
                    self.assertEqual(dict(os.environ), baseline)

                    # Rotate dotenv credentials + endpoint after preflight and cooldown.
                    write_env(token=new_token, http_url=new_url, snapshot_priority="tushare")
                    service = screening_service.ScreeningService(config=dsa_config, db_manager=None)
                    result = service.screen(strategy="dual_low", market="cn", max_results=2)

                    self.assertEqual(result["snapshot_source"], "tushare")
                    self.assertTrue(result["daily_enriched"])
                    self.assertEqual(result["daily_enrich_count"], 2)
                    self.assertEqual(result["candidate_count"], 2)
                    self.assertEqual(dict(os.environ), baseline)

                    # Verify actual client calls used rotated token + URL in both snapshot and daily fallback.
                    self.assertIn(("snapshot_daily", new_token, new_url), recorded_calls)
                    self.assertIn(("history_daily", new_token, new_url), recorded_calls)

                    health_after = screening_service._get_screening_source_health_snapshot()
                    self.assertFalse(health_after["snapshot"]["tushare"]["disabled"])
                    self.assertFalse(health_after["daily"]["tushare"]["disabled"])
            finally:
                screening_snapshot._SOURCE_HEALTH.clear()
                screening_snapshot._SOURCE_HEALTH.update(saved_snap_health)
                screening_daily._SOURCE_HEALTH.clear()
                screening_daily._SOURCE_HEALTH.update(saved_daily_health)

    def test_screening_yaml_router_expands_rotated_dotenv_without_mutating_os_environ(self) -> None:
        # End-to-end regression for OR-COM-e0440148: YAML os.environ/VAR references resolve from rotated dotenv.
        with TemporaryDirectory() as directory:
            tmp_dir = Path(directory)
            yaml_path = tmp_dir / "litellm.yaml"
            yaml_path.write_text(
                "\n".join([
                    "model_list:",
                    "  - model_name: openai/rotated-ranker",
                    "    litellm_params:",
                    "      model: openai/gpt-4o-mini",
                    "      api_base: os.environ/SCREENING_YAML_BASE",
                    "      api_key: os.environ/SCREENING_YAML_KEY",
                ])
                + "\n",
                encoding="utf-8",
            )
            env_file = tmp_dir / "screening.env"
            env_file.write_text(
                "\n".join([
                    f"LITELLM_CONFIG={yaml_path}",
                    "LITELLM_MODEL=openai/rotated-ranker",
                    "SCREENING_YAML_BASE=https://old-yaml-endpoint.example/v1",
                    "SCREENING_YAML_KEY=sk-old-yaml-key",
                    f"SCREENING_DATA_DIR={tmp_dir / 'data'}",
                ])
                + "\n",
                encoding="utf-8",
            )

            seen_requests: list[tuple[str, str]] = []

            def handler(request: httpx.Request) -> httpx.Response:
                auth = request.headers.get("authorization", "")
                seen_requests.append((str(request.url), auth))
                if "new-yaml-endpoint.example" in str(request.url) and auth == "Bearer sk-new-yaml-key-rotated":
                    body = {
                        "id": "chatcmpl-test",
                        "object": "chat.completion",
                        "model": "gpt-4o-mini",
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {
                                    "role": "assistant",
                                    "content": json.dumps(
                                        {
                                            "market_view": "中性偏稳",
                                            "selection_logic": "低估值优先",
                                            "portfolio_risk": "控制银行集中度",
                                            "ranked": [
                                                {
                                                    "code": "600036",
                                                    "score": 88,
                                                    "reason": "估值低且流动性好",
                                                    "confidence": 0.85,
                                                    "sector": "银行",
                                                }
                                            ],
                                        },
                                        ensure_ascii=False,
                                    ),
                                },
                            }
                        ],
                    }
                    return httpx.Response(200, json=body)
                return httpx.Response(503, json={"error": {"message": "retired endpoint"}})

            snapshot_df = pd.DataFrame([
                {
                    "code": "600036",
                    "name": "招行样本",
                    "price": 32.0,
                    "change_pct": 1.2,
                    "amount": 180_000_000.0,
                    "total_mv": 20_000_000_000.0,
                    "circ_mv": 18_000_000_000.0,
                    "pe_ratio": 7.5,
                    "pb_ratio": 1.0,
                    "volume_ratio": 1.2,
                    "turnover_rate": 1.8,
                    "industry": "银行",
                }
            ])
            snapshot_df.attrs["snapshot_source"] = "mock"
            baseline = {"SCREENING_ENV_FILE": str(env_file)}
            dsa_config = DsaConfig(screening_enabled=True)
            mock_transport = create_native_transport(http_transport=httpx.MockTransport(handler))
            set_default_transport(mock_transport)
            try:
                with (
                    patch.dict(os.environ, baseline, clear=True),
                    patch.object(
                        screening_pipeline,
                        "fetch_snapshot_with_fallback",
                        return_value=snapshot_df.copy(),
                    ),
                    patch.object(
                        screening_service,
                        "_enrich_candidates_with_dsa",
                        side_effect=lambda items, **_kwargs: (items, {"enriched": False}),
                    ),
                    patch.object(
                        screening_service,
                        "_build_screening_context",
                        return_value={},
                    ),
                ):
                    # Preflight runs with old dotenv; os.environ must stay clean.
                    self.assertGreater(len(list_strategies()), 0)
                    self.assertEqual(dict(os.environ), baseline)

                    # Rotate YAML endpoint + key in dotenv before running screening.
                    env_file.write_text(
                        "\n".join([
                            f"LITELLM_CONFIG={yaml_path}",
                            "LITELLM_MODEL=openai/rotated-ranker",
                            "SCREENING_YAML_BASE=https://new-yaml-endpoint.example/v1",
                            "SCREENING_YAML_KEY=sk-new-yaml-key-rotated",
                            f"SCREENING_DATA_DIR={tmp_dir / 'data'}",
                        ])
                        + "\n",
                        encoding="utf-8",
                    )

                    service = screening_service.ScreeningService(config=dsa_config, db_manager=None)
                    result = service.screen(strategy="dual_low", market="cn", max_results=1)

                    self.assertTrue(result["llm_ranked"])
                    self.assertEqual(result["ranking_mode"], "llm")
                    self.assertEqual(
                        seen_requests,
                        [("https://new-yaml-endpoint.example/v1/chat/completions", "Bearer sk-new-yaml-key-rotated")],
                    )
                    self.assertEqual(dict(os.environ), baseline)
            finally:
                set_default_transport(None)

    def test_dotenv_propagates_us_tickers_timeouts_and_industry_cache_through_real_helpers(self) -> None:
        with TemporaryDirectory() as directory:
            tmp_dir = Path(directory)
            env_file = tmp_dir / "screening.env"
            env_file.write_text(
                "\n".join([
                    "SCREENING_US_TICKERS=AAPL, MSFT, NVDA",
                    "SCREENING_SNAPSHOT_CALL_TIMEOUT_SEC=3.5",
                    "SCREENING_DAILY_CALL_TIMEOUT_SEC=4.5",
                    "SCREENING_EASTMONEY_MIN_INTERVAL_SEC=0.25",
                    "SCREENING_EASTMONEY_JITTER_SEC=0.0",
                    "SCREENING_INDUSTRY_PROVIDER_CACHE_TTL_HOURS=12",
                    f"SCREENING_INDUSTRY_PROVIDER_CACHE_DIR={tmp_dir / 'ind_cache'}",
                ])
                + "\n",
                encoding="utf-8",
            )
            baseline = {"SCREENING_ENV_FILE": str(env_file)}
            with patch.dict(os.environ, baseline, clear=True):
                cfg = ScreeningPipelineConfig.from_env()
                self.assertEqual(dict(os.environ), baseline)

                with screening_runtime_env(cfg.runtime_env):
                    self.assertEqual(
                        screening_snapshot_us.fetch_us_universe("env"),
                        ["AAPL", "MSFT", "NVDA"],
                    )
                    self.assertEqual(screening_snapshot._snapshot_call_timeout_seconds(), 3.5)
                    self.assertEqual(screening_daily._daily_call_timeout_seconds(), 4.5)
                    self.assertAlmostEqual(screening_snapshot._eastmoney_request_interval_seconds(), 0.25)
                    self.assertEqual(
                        screening_industry._default_akshare_board_cache_dir(),
                        tmp_dir / "ind_cache",
                    )
                    self.assertEqual(
                        screening_industry._resolve_cache_ttl_seconds(
                            cache_ttl_seconds=None,
                            cache_ttl_hours=None,
                        ),
                        12.0 * 3600.0,
                    )
                    # Verify call_with_timeout propagates the active screening env into worker threads.
                    observed_in_worker = screening_source_guard.call_with_timeout(
                        lambda: get_screening_env_value("SCREENING_US_TICKERS"),
                        timeout_sec=2.0,
                        label="env-propagation-check",
                    )
                    self.assertEqual(observed_in_worker, "AAPL, MSFT, NVDA")
                self.assertEqual(dict(os.environ), baseline)

    def test_blank_int_env_uses_default(self) -> None:
        # ``LLM_MAX_TOKENS=`` in a dotenv / docker env_file reaches os.environ as "".
        config = self._from_env(
            {
                "LLM_MAX_TOKENS": "",
                "LLM_MAX_RETRIES": "  ",
                "DAILY_LOOKBACK_DAYS": "",
                "DSA_TIMEOUT_SEC": "",
                "POST_ANALYZER_TIMEOUT_SEC": "",
            }
        )

        self.assertEqual(config.llm_max_tokens, DEFAULT_RANKING_MAX_TOKENS)
        self.assertEqual(config.llm_max_retries, 2)
        self.assertEqual(config.daily_lookback_days, 120)
        self.assertEqual(config.dsa_timeout_sec, 120.0)
        self.assertEqual(config.post_analyzer_timeout_sec, 120.0)

    def test_invalid_int_env_warns_and_uses_default(self) -> None:
        with self.assertLogs("src.config", level="WARNING") as logs:
            config = self._from_env({"LLM_MAX_TOKENS": "4k"})

        self.assertEqual(config.llm_max_tokens, DEFAULT_RANKING_MAX_TOKENS)
        self.assertIn("LLM_MAX_TOKENS", "\n".join(logs.output))

    def test_valid_int_env_and_minimum_clamp_unchanged(self) -> None:
        config = self._from_env({"LLM_MAX_TOKENS": "4096", "LLM_CONTEXT_MAX_CHARS": "100"})

        self.assertEqual(config.llm_max_tokens, 4096)
        self.assertEqual(config.llm_context_max_chars, 500)

    def test_blank_post_analysis_max_picks_falls_back_to_dsa_max_picks(self) -> None:
        config = self._from_env({"POST_ANALYSIS_MAX_PICKS": "", "DSA_MAX_PICKS": "5"})

        self.assertEqual(config.post_analysis_max_picks, 5)

    def test_deepseek_api_keys_infers_deepseek_flash_and_first_key_priority(self) -> None:
        multi_only = self._from_env({"DEEPSEEK_API_KEYS": "sk-ds-1, sk-ds-2"})
        self.assertEqual(multi_only.llm_model, "deepseek/deepseek-flash")
        self.assertEqual(multi_only.llm_api_key, "sk-ds-1")

        both = self._from_env({"DEEPSEEK_API_KEYS": "sk-ds-multi", "DEEPSEEK_API_KEY": "sk-ds-single"})
        self.assertEqual(both.llm_model, "deepseek/deepseek-flash")
        self.assertEqual(both.llm_api_key, "sk-ds-multi")

        legacy_alias = self._from_env(
            {"DEEPSEEK_API_KEYS": "sk-ds-multi", "LITELLM_MODEL": "deepseek/deepseek-v4-flash"}
        )
        self.assertEqual(legacy_alias.llm_model, "deepseek/deepseek-v4-flash")
        self.assertEqual(legacy_alias.llm_api_key, "sk-ds-multi")

        single_only = self._from_env({"DEEPSEEK_API_KEY": "  sk-ds-single  "})
        self.assertEqual(single_only.llm_model, "deepseek/deepseek-flash")
        self.assertEqual(single_only.llm_api_key, "sk-ds-single")


if __name__ == "__main__":
    unittest.main()
