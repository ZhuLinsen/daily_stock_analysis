# -*- coding: utf-8 -*-
"""Temperature omission for model families that reject sampling parameters."""

import unittest

from src.llm.generation_params import resolve_litellm_temperature_directive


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
            "gpt-6.1-sol",
            "openai/responses/gpt-6.1-sol",
            "o3-mini",
        ):
            self.assert_omitted(model)

    def test_anthropic_5_plus_families_omit_temperature(self) -> None:
        for model in (
            "anthropic/claude-sonnet-5-5",
            "anthropic/claude-opus-5-5",
            "anthropic/claude-haiku-5",
            "anthropic/claude-fable-5-0",
            "claude-sonnet-5-5",
            "anthropic/claude-sonnet-5-5-20261001",
            "openrouter/anthropic/claude-sonnet-5.5",
            "vertex_ai/claude-sonnet-5-5@20261001",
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

    def test_other_models_keep_temperature(self) -> None:
        for model in (
            "openai/gpt-4o-mini",
            "openai/gpt-4.1",
            "gemini/gemini-3.6-flash",
            "deepseek/deepseek-flash",
            "deepseek/deepseek-v4-flash",
            "openai/qwen3.6-plus",
        ):
            self.assert_kept(model)


if __name__ == "__main__":
    unittest.main()
