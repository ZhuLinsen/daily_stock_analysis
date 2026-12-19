# -*- coding: utf-8 -*-
"""Temperature omission for model families that reject sampling parameters."""

import json
import unittest

import httpx

from src.llm.generation_params import (
    apply_litellm_generation_params,
    clear_litellm_generation_param_recovery_cache,
    resolve_litellm_temperature_directive,
)
from src.llm.transport import NativeUnifiedRouter


class TemperatureOmissionTestCase(unittest.TestCase):
    def assert_omitted(self, model: str) -> None:
        directive = resolve_litellm_temperature_directive(model)
        self.assertTrue(directive.omit_temperature, model)
        self.assertEqual(directive.reason, "provider_default_temperature", model)

    def assert_kept(self, model: str) -> None:
        directive = resolve_litellm_temperature_directive(model)
        self.assertFalse(directive.omit_temperature, model)

    def test_openai_reasoning_families_omit_temperature(self) -> None:
        for model in (
            "openai/gpt-5.5",
            "openai/gpt-6.1-sol",
            "openai/gpt-6.1-terra",
            "openai/gpt-6.2-sol",
            "openai/gpt-6.3-astra",
            "gpt-6.1-sol",
            "gpt-6.3-astra",
            "openai/responses/gpt-6.1-sol",
            "openai/responses/gpt-6.3-astra",
            "o3-mini",
        ):
            self.assert_omitted(model)

    def test_anthropic_5_plus_families_omit_temperature(self) -> None:
        for model in (
            "anthropic/claude-sonnet-5-5",
            "anthropic/claude-opus-5-5",
            "anthropic/claude-haiku-5",
            "anthropic/claude-haiku-5-5",
            "anthropic/claude-fable-5-0",
            "anthropic/claude-fable-5-2",
            "anthropic/claude-mythos-5-2",
            "claude-sonnet-5-5",
            "claude-fable-5-2",
            "anthropic/claude-sonnet-5-5-20261001",
            "openrouter/anthropic/claude-sonnet-5.5",
            "vertex_ai/claude-sonnet-5-5@20261001",
            "vertex_ai/claude-fable-5-2@20261109",
            "bedrock/us.anthropic.claude-opus-5-5-20261001-v1:0",
            "anthropic/claude-sonnet-10-0",
            "anthropic/claude-5-sonnet",
        ):
            self.assert_omitted(model)

    def test_anthropic_pre_5_models_keep_temperature(self) -> None:
        for model in (
            "anthropic/claude-sonnet-4-6",
            "anthropic/claude-sonnet-4-5-20250929",
            "anthropic/claude-opus-4-6",
            "anthropic/claude-haiku-4-5",
            "anthropic/claude-4-sonnet",
            "anthropic/claude-3-7-sonnet-20250219",
            "anthropic/claude-3-5-sonnet-20241022",
            "anthropic/claude-sonnet-20250514",
        ):
            self.assert_kept(model)

    def test_minimax_m4_families_omit_temperature(self) -> None:
        for model in (
            "MiniMax-M4",
            "MiniMax-M4-Highspeed",
            "openai/MiniMax-M4",
            "openai/MiniMax-M4-Highspeed",
            "minimax/MiniMax-M4",
            "minimax/MiniMax-M4-Highspeed",
            "anthropic/MiniMax-M4",
            "anthropic/MiniMax-M4-Highspeed",
            "openai/responses/MiniMax-M4",
            "openai/responses/MiniMax-M4-Highspeed",
            "openrouter/minimax/minimax-m4:free",
            "openrouter/minimax/minimax-m4-highspeed:free",
            "openai/minimax/minimax-m4-discount",
            "openai/minimax/minimax-m4-highspeed-discount",
        ):
            self.assert_omitted(model)

    def test_other_models_keep_temperature(self) -> None:
        for model in (
            "openai/gpt-4o-mini",
            "openai/gpt-4.1",
            "gemini/gemini-3.6-flash",
            "gemini/gemini-4-neon",
            "gemini/gemini-4-carbon",
            "deepseek/deepseek-flash",
            "deepseek/deepseek-v4-flash",
            "openai/qwen3.6-plus",
            "openai/qwen4-max",
            "openai/glm-5.4",
            "openai/MiniMax-M3",
            "openai/MiniMax-M3.1-Flash",
        ):
            self.assert_kept(model)

    def test_claude_5_yaml_deployment_default_temperature_is_omitted(self) -> None:
        clear_litellm_generation_param_recovery_cache()
        captured_payloads = []

        def _handler(request: httpx.Request) -> httpx.Response:
            captured_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-5-5",
                    "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 2},
                },
            )

        model_list = [
            {
                "model_name": "claude5-yaml",
                "litellm_params": {
                    "model": "anthropic/claude-sonnet-5-5",
                    "api_key": "sk-ant-test",
                    "temperature": 0.4,
                },
            }
        ]
        router = NativeUnifiedRouter(
            model_list=model_list,
            http_transport=httpx.MockTransport(_handler),
            num_retries=0,
        )
        call_kwargs = apply_litellm_generation_params(
            {"model": "claude5-yaml", "messages": [{"role": "user", "content": "hi"}]},
            "claude5-yaml",
            1.0,
            model_list=model_list,
        )
        resp = router.completion(**call_kwargs)

        self.assertEqual(resp.choices[0].message.content, "ok")
        self.assertEqual(len(captured_payloads), 1)
        self.assertNotIn("temperature", captured_payloads[0])

    def test_mixed_provider_shared_alias_failover_preserves_backup_temperature(self) -> None:
        clear_litellm_generation_param_recovery_cache()
        captured = []

        def _handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured.append((str(request.url), body))
            if "anthropic" in str(request.url):
                return httpx.Response(
                    503,
                    json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}},
                )
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl_1",
                    "object": "chat.completion",
                    "model": "gpt-4o-mini",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "fallback ok"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                },
            )

        model_list = [
            {
                "model_name": "smart-mixed",
                "model_info": {"priority": 0},
                "litellm_params": {
                    "model": "anthropic/claude-sonnet-5-5",
                    "api_key": "sk-ant-test",
                    "temperature": 0.4,
                },
            },
            {
                "model_name": "smart-mixed",
                "model_info": {"priority": 1},
                "litellm_params": {
                    "model": "openai/gpt-4o-mini",
                    "api_key": "sk-openai-test",
                },
            },
        ]
        router = NativeUnifiedRouter(
            model_list=model_list,
            http_transport=httpx.MockTransport(_handler),
            num_retries=1,
            sleep_fn=lambda _s: None,
        )
        call_kwargs = apply_litellm_generation_params(
            {"model": "smart-mixed", "messages": [{"role": "user", "content": "hi"}]},
            "smart-mixed",
            0.2,
            model_list=model_list,
        )
        resp = router.completion(**call_kwargs)

        self.assertEqual(resp.choices[0].message.content, "fallback ok")
        self.assertEqual(len(captured), 2)
        self.assertNotIn("temperature", captured[0][1])
        self.assertAlmostEqual(captured[1][1]["temperature"], 0.2)

    def test_mixed_provider_shared_alias_reverse_failover_omits_claude5_temperature(self) -> None:
        clear_litellm_generation_param_recovery_cache()
        captured = []

        def _handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured.append((str(request.url), body))
            if "openai" in str(request.url):
                return httpx.Response(
                    503,
                    json={"error": {"message": "overloaded", "type": "server_error"}},
                )
            return httpx.Response(
                200,
                json={
                    "id": "msg_2",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-5-5",
                    "content": [{"type": "text", "text": "claude ok"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 5, "output_tokens": 2},
                },
            )

        model_list = [
            {
                "model_name": "smart-reverse",
                "model_info": {"priority": 0},
                "litellm_params": {
                    "model": "openai/gpt-4o-mini",
                    "api_key": "sk-openai-test",
                },
            },
            {
                "model_name": "smart-reverse",
                "model_info": {"priority": 1},
                "litellm_params": {
                    "model": "anthropic/claude-sonnet-5-5",
                    "api_key": "sk-ant-test",
                    "temperature": 0.4,
                },
            },
        ]
        router = NativeUnifiedRouter(
            model_list=model_list,
            http_transport=httpx.MockTransport(_handler),
            num_retries=1,
            sleep_fn=lambda _s: None,
        )
        call_kwargs = apply_litellm_generation_params(
            {"model": "smart-reverse", "messages": [{"role": "user", "content": "hi"}]},
            "smart-reverse",
            0.2,
            model_list=model_list,
        )
        resp = router.completion(**call_kwargs)

        self.assertEqual(resp.choices[0].message.content, "claude ok")
        self.assertEqual(len(captured), 2)
        self.assertAlmostEqual(captured[0][1]["temperature"], 0.2)
        self.assertNotIn("temperature", captured[1][1])

    def test_minimax_m4_failover_omits_sampling_params_and_preserves_m3_backup_temperature(self) -> None:
        clear_litellm_generation_param_recovery_cache()
        captured = []

        def _handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured.append(body)
            if body.get("model") == "MiniMax-M4-Highspeed":
                return httpx.Response(
                    503,
                    json={"error": {"message": "overloaded", "type": "server_error"}},
                )
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl_m3",
                    "object": "chat.completion",
                    "model": "MiniMax-M3",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "m3 ok"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                },
            )

        model_list = [
            {
                "model_name": "minimax-smart",
                "model_info": {"priority": 0},
                "litellm_params": {
                    "model": "openai/MiniMax-M4-Highspeed",
                    "api_base": "https://api.minimax.io/v1",
                    "api_key": "sk-minimax-test",
                    "temperature": 0.4,
                    "top_p": 0.85,
                },
            },
            {
                "model_name": "minimax-smart",
                "model_info": {"priority": 1},
                "litellm_params": {
                    "model": "openai/MiniMax-M3",
                    "api_base": "https://api.minimax.io/v1",
                    "api_key": "sk-minimax-test",
                },
            },
        ]
        router = NativeUnifiedRouter(
            model_list=model_list,
            http_transport=httpx.MockTransport(_handler),
            num_retries=1,
            sleep_fn=lambda _s: None,
        )
        call_kwargs = apply_litellm_generation_params(
            {"model": "minimax-smart", "messages": [{"role": "user", "content": "hi"}], "top_p": 0.9},
            "minimax-smart",
            0.7,
            model_list=model_list,
        )
        resp = router.completion(**call_kwargs)

        self.assertEqual(resp.choices[0].message.content, "m3 ok")
        self.assertEqual(len(captured), 2)
        self.assertNotIn("temperature", captured[0])
        self.assertNotIn("top_p", captured[0])
        self.assertAlmostEqual(captured[1]["temperature"], 0.7)
        self.assertAlmostEqual(captured[1]["top_p"], 0.9)


if __name__ == "__main__":
    unittest.main()
