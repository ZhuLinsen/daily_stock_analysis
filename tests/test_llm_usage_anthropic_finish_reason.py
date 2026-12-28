# -*- coding: utf-8 -*-
"""Regression tests for Issue #2699:
1. Retried, fallback, screening, and vision LLM calls persist usage rows once per provider response.
2. ANTHROPIC_MAX_TOKENS reaches outgoing Anthropic /v1/messages requests on analysis, agent, and vision paths.
3. Agent loop preserves finish_reason and treats length-truncated responses as failed without executing partial tool calls.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from fastapi.testclient import TestClient

from api.app import create_app
from api.deps import get_database_manager
from src.agent.executor import AgentExecutor
from src.agent.llm_adapter import LLMResponse, LLMToolAdapter, ToolCall
from src.agent.protocols import StageFailureReason
from src.agent.runner import run_agent_loop
from src.agent.tools.registry import ToolDefinition, ToolParameter, ToolRegistry
from src.analyzer import GeminiAnalyzer
from src.config import Config
from src.llm.generation_params import resolve_anthropic_max_tokens_for_route
from src.llm.native_types import (
    NativeChoice,
    NativeCompletionResponse,
    NativeFunctionCall,
    NativeMessage,
    NativeStreamChunk,
    NativeToolCall,
    NativeUsage,
)
from src.llm.transport import NativeUnifiedTransport, use_transport
from src.llm.usage import (
    extract_usage_payload,
    normalize_litellm_usage,
    should_persist_usage_telemetry,
)
from src.services.image_stock_extractor import (
    _call_litellm_vision,
    extract_stock_codes_from_image,
)
from src.services.screening.ranker import _call_llm
from src.storage import DatabaseManager


def _make_config(**overrides) -> Config:
    defaults = dict(
        stock_list=["600519"],
        tushare_token=None,
        llm_model_list=[],
        llm_channels=[],
        litellm_config_path=None,
        litellm_model="openai/primary-model",
        litellm_fallback_models=[],
        llm_temperature=0.3,
        gemini_request_delay=0.0,
        gemini_api_keys=[],
        anthropic_api_keys=[],
        anthropic_model="claude-sonnet-4-6",
        anthropic_max_tokens=8192,
        openai_api_keys=[],
        openai_model="gpt-6.1-sol",
        openai_base_url=None,
        openai_vision_model=None,
        vision_model="",
        vision_provider_priority="gemini,anthropic,openai",
        deepseek_api_keys=[],
        report_language="zh",
        report_integrity_enabled=True,
        report_integrity_retry=1,
        config_validate_mode="warn",
    )
    defaults.update(overrides)
    return Config(**defaults)


def _valid_analysis_json(one_sentence: str = "多头趋势延续，留意回踩买点") -> str:
    payload = {
        "sentiment_score": 78,
        "trend_prediction": "看多",
        "operation_advice": "买入",
        "decision_type": "buy",
        "confidence_level": "高",
        "analysis_summary": "量价配合良好，技术面占优。",
        "key_points": "趋势向上，筹码集中。",
        "risk_warning": "注意大盘回调风险。",
        "dashboard": {
            "core_conclusion": {
                "one_sentence": one_sentence,
                "signal_type": "🟢买入信号",
                "time_sensitivity": "本周内",
                "position_advice": {
                    "no_position": "分批低吸",
                    "has_position": "继续持有",
                },
            },
            "data_perspective": {
                "trend_status": {
                    "ma_alignment": "多头排列",
                    "is_bullish": True,
                    "trend_score": 80,
                },
                "price_position": {
                    "current_price": 1500.0,
                    "ma5": 1490.0,
                    "ma10": 1475.0,
                    "ma20": 1450.0,
                    "bias_ma5": 0.67,
                    "bias_status": "安全",
                    "support_level": 1470.0,
                    "resistance_level": 1550.0,
                },
                "volume_analysis": {
                    "volume_ratio": 1.2,
                    "volume_status": "温和放量",
                    "turnover_rate": 0.6,
                    "volume_meaning": "资金稳步流入",
                },
                "chip_structure": {
                    "profit_ratio": 0.72,
                    "avg_cost": 1460.0,
                    "concentration": 0.08,
                    "chip_health": "健康",
                },
            },
            "intelligence": {
                "latest_news": "业绩稳健增长",
                "risk_alerts": ["估值波动"],
                "positive_catalysts": ["旺季动销改善"],
                "earnings_outlook": "稳健",
                "sentiment_summary": "偏积极",
            },
            "battle_plan": {
                "sniper_points": {
                    "ideal_buy": "1480元",
                    "secondary_buy": "1460元",
                    "stop_loss": "1420元",
                    "take_profit": "1580元",
                },
                "position_strategy": {
                    "suggested_position": "30%",
                    "entry_plan": "回踩分批建仓",
                    "risk_control": "跌破1420元止损",
                },
                "action_checklist": [
                    "✅ 多头排列：均线多头",
                    "✅ 乖离安全：小于5%",
                    "✅ 量能配合：温和放量",
                    "✅ 无重大利空：公告正常",
                    "✅ 筹码健康：获利比例合理",
                    "✅ 刚性风控：严守止损",
                ],
            },
        },
    }
    return json.dumps(payload, ensure_ascii=False)


def _completion_response(
    content: str,
    *,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    finish_reason: str = "stop",
) -> NativeCompletionResponse:
    return NativeCompletionResponse(
        id="resp-test",
        model=model,
        choices=[
            NativeChoice(
                index=0,
                message=NativeMessage(role="assistant", content=content),
                finish_reason=finish_reason,
            )
        ],
        usage=NativeUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
    )


def _with_temp_usage_db(fn):
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "usage_test.sqlite"
        DatabaseManager.reset_instance()
        db = DatabaseManager(db_url=f"sqlite:///{db_path.as_posix()}")
        try:
            return fn(db, Path(tmpdir))
        finally:
            DatabaseManager.reset_instance()


def _query_usage_summary(db: DatabaseManager, static_dir: Path) -> dict:
    app = create_app(static_dir=static_dir)
    app.dependency_overrides[get_database_manager] = lambda: db
    client = TestClient(app)
    resp = client.get("/api/v1/usage/summary?period=all")
    assert resp.status_code == 200
    return resp.json()


# ============================================================
# 1. LLM usage persistence: retries, fallbacks, screening, vision
# ============================================================


class TestLLMUsagePersistenceCompleteness:
    def test_analyze_integrity_retry_persists_both_calls_without_double_counting(self):
        def _run(db: DatabaseManager, tmpdir: Path):
            cfg = _make_config(
                litellm_model="openai/primary-model",
                openai_api_keys=["sk-openai-test-123456"],
                report_integrity_enabled=True,
                report_integrity_retry=1,
            )
            analyzer = GeminiAnalyzer(config=cfg)
            responses = iter(
                [
                    _completion_response(
                        _valid_analysis_json(one_sentence=""),
                        model="openai/primary-model",
                        prompt_tokens=100,
                        completion_tokens=40,
                    ),
                    _completion_response(
                        _valid_analysis_json(one_sentence="补全后的完整一句话核心结论"),
                        model="openai/primary-model",
                        prompt_tokens=150,
                        completion_tokens=60,
                    ),
                ]
            )

            class _FakeTransport(NativeUnifiedTransport):
                def completion(self, **kwargs):
                    if kwargs.get("stream"):
                        raise RuntimeError("stream disabled for non-stream test")
                    return next(responses)

            with use_transport(_FakeTransport()):
                result = analyzer.analyze(
                    {"code": "600519", "stock_name": "贵州茅台", "today": {"close": 1500.0}}
                )

            assert result.success is True
            summary = _query_usage_summary(db, tmpdir)
            assert summary["total_calls"] == 2
            assert summary["total_prompt_tokens"] == 250
            assert summary["total_completion_tokens"] == 100
            assert summary["total_tokens"] == 350
            assert summary["by_call_type"] == [
                {
                    "call_type": "analysis",
                    "calls": 2,
                    "prompt_tokens": 250,
                    "completion_tokens": 100,
                    "total_tokens": 350,
                }
            ]

        _with_temp_usage_db(_run)

    def test_analyze_json_fallback_persists_both_primary_and_fallback_calls(self):
        def _run(db: DatabaseManager, tmpdir: Path):
            cfg = _make_config(
                litellm_model="openai/primary-model",
                litellm_fallback_models=["openai/fallback-model"],
                openai_api_keys=["sk-openai-test-123456"],
                report_integrity_enabled=False,
            )
            analyzer = GeminiAnalyzer(config=cfg)
            responses = {
                "openai/primary-model": _completion_response(
                    "not valid json output",
                    model="openai/primary-model",
                    prompt_tokens=120,
                    completion_tokens=50,
                ),
                "openai/fallback-model": _completion_response(
                    _valid_analysis_json(),
                    model="openai/fallback-model",
                    prompt_tokens=130,
                    completion_tokens=70,
                ),
            }

            class _FakeTransport(NativeUnifiedTransport):
                def completion(self, **kwargs):
                    if kwargs.get("stream"):
                        raise RuntimeError("stream disabled for non-stream test")
                    return responses[kwargs["model"]]

            with use_transport(_FakeTransport()):
                result = analyzer.analyze(
                    {"code": "600519", "stock_name": "贵州茅台", "today": {"close": 1500.0}}
                )

            assert result.success is True
            summary = _query_usage_summary(db, tmpdir)
            assert summary["total_calls"] == 2
            assert summary["total_prompt_tokens"] == 250
            assert summary["total_completion_tokens"] == 120
            assert summary["total_tokens"] == 370
            by_model = {item["model"]: item for item in summary["by_model"]}
            assert by_model["openai/primary-model"]["calls"] == 1
            assert by_model["openai/primary-model"]["total_tokens"] == 170
            assert by_model["openai/fallback-model"]["calls"] == 1
            assert by_model["openai/fallback-model"]["total_tokens"] == 200

        _with_temp_usage_db(_run)

    def test_analyze_streaming_json_fallback_persists_both_stream_and_fallback_calls(self):
        def _run(db: DatabaseManager, tmpdir: Path):
            cfg = _make_config(
                litellm_model="openai/stream-primary",
                litellm_fallback_models=["openai/stream-fallback"],
                openai_api_keys=["sk-openai-test-123456"],
                report_integrity_enabled=False,
            )
            analyzer = GeminiAnalyzer(config=cfg)

            class _FakeStreamTransport(NativeUnifiedTransport):
                def completion(self, **kwargs):
                    if kwargs["model"] == "openai/stream-primary" and kwargs.get("stream"):
                        return iter(
                            [
                                NativeStreamChunk(
                                    id="c1",
                                    model="openai/stream-primary",
                                    choices=[
                                        NativeChoice(
                                            index=0,
                                            delta=NativeMessage(role="assistant", content="plain non-json"),
                                            finish_reason="stop",
                                        )
                                    ],
                                    usage=NativeUsage(prompt_tokens=110, completion_tokens=30, total_tokens=140),
                                )
                            ]
                        )
                    if kwargs["model"] == "openai/stream-fallback" and kwargs.get("stream"):
                        return iter(
                            [
                                NativeStreamChunk(
                                    id="c2",
                                    model="openai/stream-fallback",
                                    choices=[
                                        NativeChoice(
                                            index=0,
                                            delta=NativeMessage(role="assistant", content=_valid_analysis_json()),
                                            finish_reason="stop",
                                        )
                                    ],
                                    usage=NativeUsage(prompt_tokens=125, completion_tokens=65, total_tokens=190),
                                )
                            ]
                        )
                    raise AssertionError(f"unexpected call: {kwargs}")

            with use_transport(_FakeStreamTransport()):
                result = analyzer.analyze(
                    {"code": "600519", "stock_name": "贵州茅台", "today": {"close": 1500.0}}
                )

            assert result.success is True
            summary = _query_usage_summary(db, tmpdir)
            assert summary["total_calls"] == 2
            assert summary["total_prompt_tokens"] == 235
            assert summary["total_completion_tokens"] == 95
            assert summary["total_tokens"] == 330

        _with_temp_usage_db(_run)

    def test_analyze_single_success_persists_exactly_once(self):
        def _run(db: DatabaseManager, tmpdir: Path):
            cfg = _make_config(
                litellm_model="openai/primary-model",
                openai_api_keys=["sk-openai-test-123456"],
                report_integrity_enabled=False,
            )
            analyzer = GeminiAnalyzer(config=cfg)

            class _FakeTransport(NativeUnifiedTransport):
                def completion(self, **kwargs):
                    if kwargs.get("stream"):
                        raise RuntimeError("stream disabled for non-stream test")
                    return _completion_response(
                        _valid_analysis_json(),
                        model="openai/primary-model",
                        prompt_tokens=80,
                        completion_tokens=30,
                    )

            with use_transport(_FakeTransport()):
                result = analyzer.analyze(
                    {"code": "600519", "stock_name": "贵州茅台", "today": {"close": 1500.0}}
                )

            assert result.success is True
            summary = _query_usage_summary(db, tmpdir)
            assert summary["total_calls"] == 1
            assert summary["total_tokens"] == 110

        _with_temp_usage_db(_run)

    def test_generate_text_empty_primary_fallback_persists_both_calls(self):
        def _run(db: DatabaseManager, tmpdir: Path):
            cfg = _make_config(
                litellm_model="openai/primary-model",
                litellm_fallback_models=["openai/fallback-model"],
                openai_api_keys=["sk-openai-test-123456"],
            )
            analyzer = GeminiAnalyzer(config=cfg)
            responses = {
                "openai/primary-model": _completion_response(
                    "",
                    model="openai/primary-model",
                    prompt_tokens=90,
                    completion_tokens=45,
                ),
                "openai/fallback-model": _completion_response(
                    "市场复盘报告正文",
                    model="openai/fallback-model",
                    prompt_tokens=95,
                    completion_tokens=55,
                ),
            }

            class _FakeTransport(NativeUnifiedTransport):
                def completion(self, **kwargs):
                    return responses[kwargs["model"]]

            with use_transport(_FakeTransport()):
                text = analyzer.generate_text("复盘今日行情")

            assert text == "市场复盘报告正文"
            summary = _query_usage_summary(db, tmpdir)
            assert summary["total_calls"] == 2
            assert summary["total_tokens"] == 285
            assert summary["by_call_type"][0]["call_type"] == "market_review"
            assert summary["by_call_type"][0]["calls"] == 2

        _with_temp_usage_db(_run)

    def test_screening_ranker_persists_usage_on_direct_and_router_paths(self):
        def _run(db: DatabaseManager, tmpdir: Path):
            class _FakeTransport:
                def completion(self, **kwargs):
                    return _completion_response(
                        '{"ranked": []}',
                        model=kwargs["model"],
                        prompt_tokens=60,
                        completion_tokens=20,
                    )

                def create_router(self, model_list, **kwargs):
                    return self

            yaml_path = tmpdir / "litellm_config.yaml"
            yaml_path.write_text(
                "model_list:\n"
                "  - model_name: openai/router-ranker\n"
                "    litellm_params:\n"
                "      model: openai/router-ranker\n"
                "      api_key: sk-router-key-12345\n",
                encoding="utf-8",
            )

            with use_transport(_FakeTransport()):
                direct_text = _call_llm(
                    "rank direct",
                    api_key="sk-direct-key-12345",
                    model="openai/direct-ranker",
                    base_url="",
                    json_mode=False,
                )
                router_text = _call_llm(
                    "rank router",
                    api_key="",
                    model="openai/router-ranker",
                    base_url="",
                    config_path=str(yaml_path),
                    json_mode=False,
                )

            assert direct_text == '{"ranked": []}'
            assert router_text == '{"ranked": []}'
            summary = _query_usage_summary(db, tmpdir)
            assert summary["total_calls"] == 2
            assert summary["total_tokens"] == 160
            assert summary["by_call_type"] == [
                {
                    "call_type": "screening",
                    "calls": 2,
                    "prompt_tokens": 120,
                    "completion_tokens": 40,
                    "total_tokens": 160,
                }
            ]

        _with_temp_usage_db(_run)

    def test_vision_extractor_persists_usage_including_retries(self):
        def _run(db: DatabaseManager, tmpdir: Path):
            cfg = _make_config(
                vision_model="openai/gpt-vision-test",
                openai_api_keys=["sk-openai-vision-123456"],
            )
            responses = iter(
                [
                    _completion_response(
                        "",
                        model="openai/gpt-vision-test",
                        prompt_tokens=70,
                        completion_tokens=10,
                    ),
                    _completion_response(
                        '[{"code":"600519","name":"贵州茅台","confidence":"high"}]',
                        model="openai/gpt-vision-test",
                        prompt_tokens=70,
                        completion_tokens=25,
                    ),
                ]
            )

            class _FakeTransport:
                def completion(self, **kwargs):
                    return next(responses)

            jpeg_bytes = b"\xff\xd8\xff" + b"\x00" * 20
            with patch("src.services.image_stock_extractor.get_config", return_value=cfg), \
                 patch("src.services.image_stock_extractor.time.sleep"), \
                 use_transport(_FakeTransport()):
                items, _raw = extract_stock_codes_from_image(jpeg_bytes, "image/jpeg")

            assert items == [("600519", "贵州茅台", "high")]
            summary = _query_usage_summary(db, tmpdir)
            assert summary["total_calls"] == 2
            assert summary["total_prompt_tokens"] == 140
            assert summary["total_completion_tokens"] == 35
            assert summary["total_tokens"] == 175
            assert summary["by_call_type"] == [
                {
                    "call_type": "vision",
                    "calls": 2,
                    "prompt_tokens": 140,
                    "completion_tokens": 35,
                    "total_tokens": 175,
                }
            ]

        _with_temp_usage_db(_run)

    def test_magicmock_response_without_usage_is_ignored_without_hanging(self):
        mock_resp = MagicMock()
        usage_payload = extract_usage_payload(mock_resp)
        normalized = normalize_litellm_usage(usage_payload, model="openai/test")
        assert should_persist_usage_telemetry(normalized) is False


# ============================================================
# 2. ANTHROPIC_MAX_TOKENS wiring across analysis, agent, vision
# ============================================================


class TestAnthropicMaxTokensWiring:
    def _mock_anthropic_http_transport(self, captured_bodies: list[dict], *, text: str):
        def _handler(request: httpx.Request) -> httpx.Response:
            captured_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "id": "msg_test_01",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": text}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 20, "output_tokens": 10},
                },
            )

        return NativeUnifiedTransport(http_transport=httpx.MockTransport(_handler))

    def test_analysis_path_sends_configured_anthropic_max_tokens(self):
        captured: list[dict] = []
        cfg = _make_config(
            litellm_model="anthropic/claude-sonnet-4-6",
            anthropic_api_keys=["sk-ant-test-key-123456"],
            anthropic_max_tokens=2048,
            report_integrity_enabled=False,
        )
        analyzer = GeminiAnalyzer(config=cfg)
        transport = self._mock_anthropic_http_transport(captured, text=_valid_analysis_json())

        with use_transport(transport), patch("src.analyzer.persist_llm_usage"):
            # Force non-stream so the HTTPX mock handles the /v1/messages JSON response directly
            text, _model, _usage = analyzer._call_litellm_impl(
                "analyze 600519",
                {"temperature": 0.3},
                stream=False,
            )

        assert json.loads(text)["decision_type"] == "buy"
        assert len(captured) == 1
        assert captured[0]["max_tokens"] == 2048

    def test_analysis_fallback_keeps_non_anthropic_cap_at_8192(self):
        seen_calls: list[dict] = []
        cfg = _make_config(
            litellm_model="anthropic/claude-sonnet-4-6",
            litellm_fallback_models=["openai/gpt-6.1-sol"],
            anthropic_api_keys=["sk-ant-test-key-123456"],
            openai_api_keys=["sk-openai-test-123456"],
            anthropic_max_tokens=2048,
        )
        analyzer = GeminiAnalyzer(config=cfg)

        class _RecordingTransport(NativeUnifiedTransport):
            def completion(self, **kwargs):
                seen_calls.append({"model": kwargs["model"], "max_tokens": kwargs.get("max_tokens")})
                if kwargs["model"].startswith("anthropic/"):
                    raise RuntimeError("anthropic unavailable")
                return _completion_response(
                    _valid_analysis_json(),
                    model="openai/gpt-6.1-sol",
                    prompt_tokens=10,
                    completion_tokens=10,
                )

        with use_transport(_RecordingTransport()):
            analyzer._call_litellm_impl("analyze 600519", {"temperature": 0.3}, stream=False)

        assert seen_calls == [
            {"model": "anthropic/claude-sonnet-4-6", "max_tokens": 2048},
            {"model": "openai/gpt-6.1-sol", "max_tokens": 8192},
        ]

    def test_agent_path_sends_configured_and_default_anthropic_max_tokens(self):
        for expected_cap in (2048, 8192):
            captured: list[dict] = []
            cfg = _make_config(
                litellm_model="anthropic/claude-sonnet-4-6",
                anthropic_api_keys=["sk-ant-test-key-123456"],
                anthropic_max_tokens=expected_cap,
            )
            transport = self._mock_anthropic_http_transport(captured, text="final agent answer")

            with use_transport(transport), patch("src.agent.runner._persist_usage"):
                adapter = LLMToolAdapter(cfg)
                loop_res = run_agent_loop(
                    messages=[{"role": "user", "content": "check 600519"}],
                    tool_registry=ToolRegistry(),
                    llm_adapter=adapter,
                    max_steps=2,
                )

            assert loop_res.success is True
            assert len(captured) == 1
            assert captured[0]["max_tokens"] == expected_cap

    def test_anthropic_channel_protocol_route_sends_configured_max_tokens(self):
        captured: list[dict] = []
        model_list = [
            {
                "model_name": "claude-channel-alias",
                "litellm_params": {
                    "model": "anthropic/claude-sonnet-4-6",
                    "api_key": "sk-ant-channel-123456",
                },
                "model_info": {"dsa_channel_protocol": "anthropic"},
            }
        ]
        cfg = _make_config(
            litellm_model="claude-channel-alias",
            llm_model_list=model_list,
            anthropic_max_tokens=2048,
        )
        transport = self._mock_anthropic_http_transport(captured, text="channel answer")

        with use_transport(transport), patch("src.agent.runner._persist_usage"):
            adapter = LLMToolAdapter(cfg)
            loop_res = run_agent_loop(
                messages=[{"role": "user", "content": "check 600519"}],
                tool_registry=ToolRegistry(),
                llm_adapter=adapter,
                max_steps=2,
            )

        assert loop_res.success is True
        assert len(captured) == 1
        assert captured[0]["max_tokens"] == 2048

    def test_openai_relay_serving_anthropic_model_is_not_capped_by_anthropic_max_tokens(self):
        cfg = _make_config(anthropic_max_tokens=2048)
        model_list = [
            {
                "model_name": "anthropic/claude-sonnet-4-6",
                "litellm_params": {
                    "model": "openai/anthropic/claude-sonnet-4-6",
                    "api_base": "https://openrouter.ai/api/v1",
                    "api_key": "sk-or-test-123456",
                },
                "model_info": {"dsa_channel_protocol": "openai"},
            }
        ]
        assert (
            resolve_anthropic_max_tokens_for_route(
                "anthropic/claude-sonnet-4-6",
                cfg,
                model_list=model_list,
                requested_max_tokens=None,
            )
            is None
        )

    def test_yaml_explicit_anthropic_deployment_max_tokens_is_preserved(self):
        cfg = _make_config(anthropic_max_tokens=8192)
        model_list = [
            {
                "model_name": "anthropic/claude-sonnet-4-6",
                "litellm_params": {
                    "model": "anthropic/claude-sonnet-4-6",
                    "api_key": "sk-ant-test-123456",
                    "max_output_tokens": 512,
                },
            }
        ]
        assert (
            resolve_anthropic_max_tokens_for_route(
                "anthropic/claude-sonnet-4-6",
                cfg,
                model_list=model_list,
                requested_max_tokens=None,
            )
            is None
        )

    def test_vision_path_respects_lower_anthropic_max_tokens(self):
        cfg = _make_config(
            vision_model="anthropic/claude-sonnet-4-6",
            anthropic_api_keys=["sk-ant-test-key-123456"],
            anthropic_max_tokens=512,
        )
        captured_kwargs: dict = {}

        def _fake_dispatch(**kwargs):
            captured_kwargs.update(kwargs)
            return _completion_response(
                '[{"code":"600519","name":"贵州茅台","confidence":"high"}]',
                model="anthropic/claude-sonnet-4-6",
                prompt_tokens=10,
                completion_tokens=10,
            )

        with patch("src.services.image_stock_extractor.get_config", return_value=cfg), \
             patch("src.services.image_stock_extractor.dispatch_completion", side_effect=_fake_dispatch), \
             patch("src.services.image_stock_extractor.persist_llm_usage"):
            _call_litellm_vision("b64", "image/jpeg")

        assert captured_kwargs["max_tokens"] == 512


# ============================================================
# 3. Agent loop finish_reason propagation & truncation guard
# ============================================================


class TestAgentFinishReasonTruncationGuard:
    def test_llm_adapter_parses_finish_reason_from_provider_response(self):
        cfg = _make_config(
            litellm_model="anthropic/claude-sonnet-4-6",
            anthropic_api_keys=["sk-ant-test-key-123456"],
        )
        adapter = LLMToolAdapter(cfg)

        truncated_raw = NativeCompletionResponse(
            id="msg_trunc",
            model="claude-sonnet-4-6",
            choices=[
                NativeChoice(
                    index=0,
                    message=NativeMessage(
                        role="assistant",
                        content='{"dashboard": {"core_conclusion":',
                        tool_calls=[
                            NativeToolCall(
                                id="tc_1",
                                function=NativeFunctionCall(
                                    name="get_realtime_quote",
                                    arguments='{"stock_code": "6005',
                                ),
                            )
                        ],
                    ),
                    finish_reason="length",
                )
            ],
            usage=NativeUsage(prompt_tokens=50, completion_tokens=2048, total_tokens=2098),
        )
        parsed = adapter._parse_litellm_response(truncated_raw, "anthropic/claude-sonnet-4-6")
        assert parsed.finish_reason == "length"
        assert parsed.tool_calls[0].arguments == {"raw": '{"stock_code": "6005'}

        # Non-string MagicMock finish_reason must normalize safely to None
        mock_choice = MagicMock()
        mock_choice.message.content = "ok"
        mock_choice.message.tool_calls = None
        mock_choice.message.reasoning_content = None
        mock_choice.content_blocks = None
        mock_choice.message.content_blocks = None
        mock_choice.message.provider_blocks = None
        mock_choice.message.thinking_blocks = None
        mock_raw = SimpleNamespace(choices=[mock_choice], usage=None)
        parsed_mock = adapter._parse_litellm_response(mock_raw, "openai/gpt-6.1-sol")
        assert parsed_mock.finish_reason is None

    def test_runner_rejects_truncated_final_answer_and_persists_usage(self):
        adapter = MagicMock()
        adapter.call_with_tools.return_value = LLMResponse(
            content='{"sentiment_score": 80, "dashboard": {"core_concl',
            tool_calls=[],
            usage={"prompt_tokens": 100, "completion_tokens": 4096, "total_tokens": 4196},
            provider="anthropic",
            model="anthropic/claude-sonnet-4-6",
            finish_reason="length",
        )
        with patch("src.agent.runner._persist_usage") as mock_persist:
            result = run_agent_loop(
                messages=[{"role": "user", "content": "analyze 600519"}],
                tool_registry=ToolRegistry(),
                llm_adapter=adapter,
                max_steps=3,
            )

        assert result.success is False
        assert result.content == ""
        assert result.finish_reason == "length"
        assert result.failure_reason == StageFailureReason.STAGE_FAILURE
        assert result.error is not None
        assert "truncated" in result.error.lower()
        assert result.total_steps == 1
        assert result.total_tokens == 4196
        mock_persist.assert_called_once()

    def test_runner_refuses_to_execute_partial_tool_call_on_length_stop(self):
        executed: list[dict] = []
        registry = ToolRegistry()
        registry.register(
            ToolDefinition(
                name="get_realtime_quote",
                description="Fetch quote",
                parameters=[
                    ToolParameter(name="stock_code", type="string", description="Stock code"),
                ],
                handler=lambda **kwargs: executed.append(kwargs) or {"ok": True},
            )
        )

        adapter = MagicMock()
        adapter.call_with_tools.return_value = LLMResponse(
            content=None,
            tool_calls=[
                ToolCall(
                    id="call_cut_1",
                    name="get_realtime_quote",
                    arguments={"raw": '{"stock_code": "6005'},
                )
            ],
            usage={"prompt_tokens": 80, "completion_tokens": 2048, "total_tokens": 2128},
            provider="anthropic",
            model="anthropic/claude-sonnet-4-6",
            finish_reason="length",
        )
        messages = [{"role": "user", "content": "check 600519"}]

        with patch("src.agent.runner._persist_usage") as mock_persist:
            result = run_agent_loop(
                messages=messages,
                tool_registry=registry,
                llm_adapter=adapter,
                max_steps=3,
            )

        assert executed == []
        assert result.tool_calls_log == []
        assert result.success is False
        assert result.content == ""
        assert result.finish_reason == "length"
        assert result.failure_reason == StageFailureReason.STAGE_FAILURE
        assert result.error is not None
        assert "partial tool call" in result.error.lower()
        # Messages must not be polluted with an unexecuted assistant tool_calls turn
        assert len(messages) == 1
        mock_persist.assert_called_once()

    def test_runner_treats_raw_max_tokens_finish_reason_as_truncated(self):
        adapter = MagicMock()
        adapter.call_with_tools.return_value = LLMResponse(
            content="partial response",
            tool_calls=[],
            usage={"prompt_tokens": 10, "completion_tokens": 100, "total_tokens": 110},
            provider="anthropic",
            model="anthropic/claude-sonnet-4-6",
            finish_reason="max_tokens",
        )
        with patch("src.agent.runner._persist_usage"):
            result = run_agent_loop(
                messages=[{"role": "user", "content": "hi"}],
                tool_registry=ToolRegistry(),
                llm_adapter=adapter,
                max_steps=2,
            )

        assert result.success is False
        assert result.finish_reason == "max_tokens"
        assert result.failure_reason == StageFailureReason.STAGE_FAILURE

    def test_anthropic_end_to_end_max_tokens_stop_reason_fails_agent_executor(self):
        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "id": "msg_cut",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": '{"sentiment_score": 70, "dashboard": {'}],
                    "stop_reason": "max_tokens",
                    "usage": {"input_tokens": 40, "output_tokens": 2048},
                },
            )

        cfg = _make_config(
            litellm_model="anthropic/claude-sonnet-4-6",
            anthropic_api_keys=["sk-ant-test-key-123456"],
            anthropic_max_tokens=2048,
        )
        transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(_handler))

        with use_transport(transport), patch("src.agent.runner._persist_usage"):
            adapter = LLMToolAdapter(cfg)
            executor = AgentExecutor(tool_registry=ToolRegistry(), llm_adapter=adapter, max_steps=2)
            agent_res = executor.run(task="analyze 600519", context={"stock_code": "600519"})

        assert agent_res.success is False
        assert agent_res.dashboard is None
        assert agent_res.error is not None
        assert "truncated" in agent_res.error.lower()

    def test_anthropic_end_to_end_context_window_stop_reason_fails_agent_executor(self):
        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "id": "msg_window_full",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": '{"sentiment_score": 70, "dashboard": {'}],
                    "stop_reason": "model_context_window_exceeded",
                    "usage": {"input_tokens": 199000, "output_tokens": 1000},
                },
            )

        cfg = _make_config(
            litellm_model="anthropic/claude-sonnet-4-6",
            anthropic_api_keys=["sk-ant-test-key-123456"],
        )
        transport = NativeUnifiedTransport(http_transport=httpx.MockTransport(_handler))

        with use_transport(transport), patch("src.agent.runner._persist_usage"):
            adapter = LLMToolAdapter(cfg)
            executor = AgentExecutor(tool_registry=ToolRegistry(), llm_adapter=adapter, max_steps=2)
            agent_res = executor.run(task="analyze 600519", context={"stock_code": "600519"})

        assert agent_res.success is False
        assert agent_res.dashboard is None
        assert agent_res.error is not None
        assert "truncated" in agent_res.error.lower()

    def test_anthropic_stream_context_window_stop_does_not_release_partial_tool_call(self):
        from src.llm.anthropic_transport import iter_anthropic_stream_chunks

        events = [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_w",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [],
                    "usage": {"input_tokens": 199000, "output_tokens": 1},
                },
            },
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "tool_use", "id": "toolu_cut", "name": "get_realtime_quote", "input": {}}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "input_json_delta", "partial_json": '{"stock_code": "6005'}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "model_context_window_exceeded"},
             "usage": {"output_tokens": 1000}},
            {"type": "message_stop"},
        ]
        sse = b"".join(f"data: {json.dumps(event)}\n\n".encode() for event in events)

        finish_reasons = [
            chunk.choices[0].finish_reason
            for chunk in iter_anthropic_stream_chunks([sse])
            if chunk.choices and chunk.choices[0].finish_reason
        ]

        assert finish_reasons == ["length"]
