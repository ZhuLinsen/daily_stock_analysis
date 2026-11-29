# -*- coding: utf-8 -*-
"""Tests for env-based LLM channel parsing."""

import os
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests.litellm_stub import ensure_litellm_stub

ensure_litellm_stub()

from src.config import (
    ANSPIRE_LLM_BASE_URL_DEFAULT,
    ANSPIRE_LLM_MODEL_DEFAULT,
    Config,
    apply_litellm_api_surface,
    get_configured_llm_models,
    get_effective_agent_models_to_try,
    get_effective_agent_primary_model,
    get_fixed_litellm_temperature,
    normalize_litellm_temperature,
    resolve_llm_channel_names,
    resolve_llm_channel_protocol,
)
from src.llm.backend_registry import GENERATION_ONLY_BACKEND_IDS
from src.llm.hermes import open_hermes_no_proxy_client, parse_hermes_channel, route_has_hermes
from src.llm.generation_params import (
    apply_litellm_generation_params,
    resolve_litellm_temperature_directive,
)
from src.services.system_config_service import SystemConfigService


class LLMChannelConfigTestCase(unittest.TestCase):
    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_modelflare_inherits_existing_primary_and_openai_fallback_routes(self, _yaml, _setup) -> None:
        with patch.dict(os.environ, {
            "LLM_CHANNELS": "Modelflare",
            "LLM_MODELFLARE_API_KEY": "sk-test",
            "LITELLM_MODEL": "openai/account-model",
            "LITELLM_FALLBACK_MODELS": "openai/fallback-model,openai/account-model",
        }, clear=True):
            config = Config._load_from_env()
            self.assertNotIn("LLM_MODELFLARE_MODELS", os.environ)
        self.assertEqual(config.llm_channels[0]["models"], ["openai/account-model", "openai/fallback-model"])
        self.assertEqual(config.litellm_model, "openai/account-model")
        self.assertEqual(config.litellm_fallback_models, ["openai/fallback-model", "openai/account-model"])
        self.assertEqual(config.llm_model_list[0]["litellm_params"]["api_base"], "https://modelflare.dev/v1")

    def test_modelflare_inheritance_keeps_explicit_lists_and_channel_ownership(self) -> None:
        base = {"LLM_MODELFLARE_API_KEY": "sk-test", "LITELLM_MODEL": "openai/account-model"}
        with patch.dict(os.environ, {**base, "LLM_MODELFLARE_MODELS": "explicit-model"}, clear=True):
            self.assertEqual(Config._parse_llm_channels("modelflare")[0]["models"], ["openai/explicit-model"])
        for names, primary in [("modelflare,other", "openai/account-model"),
                               ("modelflare,other", ""),
                               ("modelflare", "anthropic/account-model"),
                               ("modelflare", "router-alias")]:
            with self.subTest(names=names, primary=primary), patch.dict(
                os.environ, {**base, "LITELLM_MODEL": primary}, clear=True,
            ):
                self.assertEqual(Config._parse_llm_channels(names), [])

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_modelflare_channel_defaults_and_explicit_overrides(self, _yaml, _setup) -> None:
        for base_url in (None, "   ", "https://custom.example/v1"):
            with self.subTest(base_url=base_url):
                env = {
                    "LLM_CHANNELS": "Modelflare",
                    "LLM_MODELFLARE_API_KEY": "sk-test",
                    "LLM_MODELFLARE_MODELS": "account-model",
                }
                if base_url is not None:
                    env["LLM_MODELFLARE_BASE_URL"] = base_url
                with patch.dict(os.environ, env, clear=True):
                    config = Config._load_from_env()
                expected_url = (base_url or "").strip() or "https://modelflare.dev/v1"
                self.assertEqual(config.llm_models_source, "llm_channels")
                self.assertEqual(config.litellm_model, "openai/account-model")
                self.assertEqual(config.llm_channels[0]["api_surface"], "chat_completions")
                self.assertEqual(config.llm_model_list[0]["litellm_params"]["api_base"], expected_url)

    def test_modelflare_default_does_not_supply_credentials_or_enable_disabled_channels(self) -> None:
        for fields in ({},
                       {"LLM_MODELFLARE_MODELS": "account-model"},
                       {"LLM_MODELFLARE_API_KEY": "sk-test", "LLM_MODELFLARE_MODELS": "account-model",
                        "LLM_MODELFLARE_ENABLED": "false"}):
            with self.subTest(fields=fields), patch.dict(os.environ, fields, clear=True):
                self.assertEqual(Config._parse_llm_channels("modelflare"), [])

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_modelflare_two_field_config_uses_default_without_persisting(self, _yaml, _setup) -> None:
        for primary in (None, "   "):
            env = {"LLM_CHANNELS": "modelflare", "LLM_MODELFLARE_API_KEY": "sk-test"}
            if primary is not None:
                env["LITELLM_MODEL"] = primary
            with self.subTest(primary=primary), patch.dict(os.environ, env, clear=True):
                config = Config._load_from_env()
                self.assertEqual(dict(os.environ), env)
            self.assertEqual(config.litellm_model, "openai/gpt-6.1-sol")
            self.assertEqual(config.llm_channels[0]["models"], ["openai/gpt-6.1-sol"])

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_modelflare_one_key_uses_shared_channel_without_persisting(self, _yaml, _setup) -> None:
        for field in ("MODELFLARE_KEY", "LLM_MODELFLARE_API_KEY", "LLM_MODELFLARE_API_KEYS"):
            env = {field: "sk-test"}
            with self.subTest(field=field), patch.dict(os.environ, env, clear=True):
                config = Config._load_from_env()
                self.assertEqual(dict(os.environ), env)
            self.assertEqual(config.llm_models_source, "llm_channels")
            self.assertEqual(config.litellm_model, "openai/gpt-6.1-sol")
            self.assertEqual(config.llm_model_list[0]["litellm_params"]["api_base"], "https://modelflare.dev/v1")
            self.assertEqual(config.llm_model_list[0]["litellm_params"]["api_key"], "sk-test")

    def test_modelflare_one_key_does_not_append_to_explicit_channels_or_accept_blank_keys(self) -> None:
        self.assertEqual(resolve_llm_channel_names({"MODELFLARE_KEY": " ,  "}), "")
        self.assertEqual(resolve_llm_channel_names({"MODELFLARE_KEY": "sk-test", "LLM_CHANNELS": "other"}), "other")
        with patch.dict(os.environ, {
            "MODELFLARE_KEY": "sk-short", "LLM_MODELFLARE_API_KEY": "sk-explicit",
        }, clear=True):
            self.assertEqual(Config._parse_llm_channels("modelflare")[0]["api_keys"], ["sk-explicit"])
        with patch.dict(os.environ, {
            "MODELFLARE_KEY": "sk-short", "LLM_MODELFLARE_ENABLED": "false",
        }, clear=True):
            self.assertEqual(Config._parse_llm_channels("modelflare"), [])

    @patch("src.config.setup_env")
    def test_modelflare_one_key_does_not_override_yaml_or_explicit_other_channel(self, _setup) -> None:
        yaml_routes = [{"model_name": "openai/yaml-model", "litellm_params": {
            "model": "openai/yaml-model", "api_key": "sk-yaml", "api_base": "https://yaml.example/v1",
        }}]
        with tempfile.TemporaryDirectory() as temp:
            yaml_path = Path(temp) / "models.yaml"
            yaml_path.write_text(json.dumps({"model_list": yaml_routes}), encoding="utf-8")
            with patch.dict(os.environ, {"MODELFLARE_KEY": "sk-short", "LITELLM_CONFIG": str(yaml_path)}, clear=True):
                config = Config._load_from_env()
        self.assertEqual(config.llm_models_source, "litellm_config")
        self.assertEqual(config.litellm_model, "openai/yaml-model")
        with patch.dict(os.environ, {
            "MODELFLARE_KEY": "sk-short", "LLM_CHANNELS": "other",
            "LLM_OTHER_BASE_URL": "https://other.example/v1",
            "LLM_OTHER_API_KEY": "sk-other", "LLM_OTHER_MODELS": "other-model", "LLM_OTHER_PROTOCOL": "openai",
        }, clear=True), patch.object(Config, "_parse_litellm_yaml", return_value=[]):
            config = Config._load_from_env()
        self.assertEqual(config.litellm_model, "openai/other-model")
        self.assertEqual([channel["name"] for channel in config.llm_channels], ["other"])

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_modelflare_default_preserves_explicit_model_selection(self, _yaml, _setup) -> None:
        with patch.dict(os.environ, {
            "LLM_CHANNELS": "modelflare",
            "LLM_MODELFLARE_API_KEY": "sk-test",
            "LLM_MODELFLARE_MODELS": "first-model,chosen-model",
            "LITELLM_MODEL": "openai/chosen-model",
            "LITELLM_FALLBACK_MODELS": "openai/first-model",
        }, clear=True):
            config = Config._load_from_env()
        self.assertEqual(config.litellm_model, "openai/chosen-model")
        self.assertEqual(config.litellm_fallback_models, ["openai/first-model"])

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_anspire_key_enables_openai_compatible_legacy_model(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "ANSPIRE_API_KEYS": "sk-anspire-test-value",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.anspire_api_keys, ["sk-anspire-test-value"])
        self.assertEqual(config.openai_api_keys, ["sk-anspire-test-value"])
        self.assertEqual(config.openai_base_url, ANSPIRE_LLM_BASE_URL_DEFAULT)
        self.assertEqual(config.litellm_model, f"openai/{ANSPIRE_LLM_MODEL_DEFAULT}")
        self.assertEqual(config.llm_models_source, "legacy_env")
        params = config.llm_model_list[0]["litellm_params"]
        self.assertEqual(params["model"], "__legacy_openai__")
        self.assertEqual(params["api_base"], ANSPIRE_LLM_BASE_URL_DEFAULT)

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_anspire_legacy_overrides_stale_openai_base_url(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "ANSPIRE_API_KEYS": "sk-anspire-test-value",
            "OPENAI_BASE_URL": "https://stale-openai-compatible.example/v1",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.openai_api_keys, ["sk-anspire-test-value"])
        self.assertEqual(config.openai_base_url, ANSPIRE_LLM_BASE_URL_DEFAULT)
        params = config.llm_model_list[0]["litellm_params"]
        self.assertEqual(params["api_base"], ANSPIRE_LLM_BASE_URL_DEFAULT)

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_anspire_channel_reuses_shared_key_and_defaults(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "LLM_CHANNELS": "anspire",
            "ANSPIRE_API_KEYS": "sk-anspire-test-value",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.llm_models_source, "llm_channels")
        self.assertEqual(config.llm_channels[0]["protocol"], "openai")
        self.assertEqual(config.llm_channels[0]["api_keys"], ["sk-anspire-test-value"])
        self.assertEqual(config.llm_channels[0]["models"], [f"openai/{ANSPIRE_LLM_MODEL_DEFAULT}"])
        params = config.llm_model_list[0]["litellm_params"]
        self.assertEqual(params["api_base"], ANSPIRE_LLM_BASE_URL_DEFAULT)

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_anspire_responses_channel_supports_multiple_models_without_changing_aliases(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "anspire",
            "LLM_ANSPIRE_API_SURFACE": "responses",
            "LLM_ANSPIRE_MODELS": "gpt-5.6-sol,gpt-5.6-terra,gpt-5.6-luna",
            "ANSPIRE_API_KEYS": "sk-anspire-test-value",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.llm_channels[0]["api_surface"], "responses")
        deployments = {
            entry["model_name"]: entry
            for entry in config.llm_model_list
        }
        for model in ("gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"):
            alias = f"openai/{model}"
            self.assertEqual(
                deployments[alias]["litellm_params"]["model"],
                f"openai/responses/{model}",
            )
            self.assertEqual(
                deployments[alias]["model_info"]["dsa_api_surface"],
                "responses",
            )

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_non_openai_channel_rejects_responses_surface_from_env(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "anthropic",
            "LLM_ANTHROPIC_PROTOCOL": "anthropic",
            "LLM_ANTHROPIC_API_SURFACE": "responses",
            "LLM_ANTHROPIC_API_KEY": "sk-anthropic-test-value",
            "LLM_ANTHROPIC_MODELS": "claude-sonnet-4-6",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.llm_channels, [])
        self.assertEqual(config.llm_model_list, [])
        self.assertEqual(len(config.llm_channel_config_issues), 1)
        issue = config.llm_channel_config_issues[0]
        self.assertEqual(issue["field"], "LLM_ANTHROPIC_API_SURFACE")
        self.assertEqual(issue["code"], "responses_requires_openai_protocol")

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_openai_responses_channel_rejects_explicit_non_openai_model_provider(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "draft",
            "LLM_DRAFT_PROTOCOL": "openai",
            "LLM_DRAFT_API_SURFACE": "responses",
            "LLM_DRAFT_API_KEY": "sk-draft-test-value",
            "LLM_DRAFT_MODELS": "anthropic/claude-sonnet-4-6",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.llm_channels, [])
        self.assertEqual(config.llm_model_list, [])
        self.assertEqual(
            [issue["code"] for issue in config.llm_channel_config_issues],
            ["responses_requires_openai_model_provider"],
        )
        self.assertEqual(config.llm_channel_config_issues[0]["field"], "LLM_DRAFT_MODELS")

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_openai_responses_channel_rejects_litellm_direct_provider_prefix(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "draft",
            "LLM_DRAFT_PROTOCOL": "openai",
            "LLM_DRAFT_API_SURFACE": "responses",
            "LLM_DRAFT_API_KEY": "sk-draft-test-value",
            "LLM_DRAFT_MODELS": "xai/grok-beta",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.llm_channels, [])
        self.assertEqual(
            [issue["code"] for issue in config.llm_channel_config_issues],
            ["responses_requires_openai_model_provider"],
        )

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_openai_responses_channel_prefixes_gateway_owned_slash_model_id(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "draft",
            "LLM_DRAFT_PROTOCOL": "openai",
            "LLM_DRAFT_API_SURFACE": "responses",
            "LLM_DRAFT_BASE_URL": "https://draft.example/v1",
            "LLM_DRAFT_API_KEY": "sk-draft-test-value",
            "LLM_DRAFT_MODELS": "deepseek-ai/DeepSeek-V3",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.llm_channels[0]["models"], ["openai/deepseek-ai/DeepSeek-V3"])
        self.assertEqual(
            config.llm_model_list[0]["litellm_params"]["model"],
            "openai/responses/deepseek-ai/DeepSeek-V3",
        )

    def test_responses_wire_model_builder_rejects_non_openai_provider(self) -> None:
        with self.assertRaisesRegex(ValueError, "normalized openai"):
            apply_litellm_api_surface("anthropic/claude-sonnet-4-6", "responses")

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_duplicate_route_alias_rejects_mixed_api_surfaces(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "chat,responses",
            "LLM_CHAT_PROTOCOL": "openai",
            "LLM_CHAT_BASE_URL": "https://api.openai.com/v1",
            "LLM_CHAT_API_KEY": "sk-chat-test-value",
            "LLM_CHAT_MODELS": "gpt-5.6-sol",
            "LLM_RESPONSES_PROTOCOL": "openai",
            "LLM_RESPONSES_BASE_URL": "https://api.openai.com/v1",
            "LLM_RESPONSES_API_SURFACE": "responses",
            "LLM_RESPONSES_API_KEY": "sk-responses-test-value",
            "LLM_RESPONSES_MODELS": "gpt-5.6-sol",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.llm_channels, [])
        self.assertEqual(config.llm_model_list, [])
        self.assertTrue(
            any(
                issue["code"] == "mixed_api_surfaces_for_route"
                and "openai/gpt-5.6-sol" in issue["message"]
                for issue in config.llm_channel_config_issues
            )
        )

    def test_model_list_builder_defensively_rejects_mixed_surface_alias(self) -> None:
        channels = [
            {
                "name": "chat",
                "protocol": "openai",
                "api_surface": "chat_completions",
                "base_url": "https://chat.example.com/v1",
                "api_keys": ["sk-chat"],
                "models": ["openai/gpt-5.6-sol"],
            },
            {
                "name": "responses",
                "protocol": "openai",
                "api_surface": "responses",
                "base_url": "https://responses.example.com/v1",
                "api_keys": ["sk-responses"],
                "models": ["openai/gpt-5.6-sol"],
            },
        ]

        with self.assertRaisesRegex(ValueError, "cannot mix API surfaces"):
            Config._channels_to_model_list(channels)

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_duplicate_route_alias_allows_same_surface_deployments(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "primary,backup",
            "LLM_PRIMARY_PROTOCOL": "openai",
            "LLM_PRIMARY_BASE_URL": "https://api.openai.com/v1",
            "LLM_PRIMARY_API_KEY": "sk-primary-test-value",
            "LLM_PRIMARY_MODELS": "gpt-4o-mini",
            "LLM_BACKUP_PROTOCOL": "openai",
            "LLM_BACKUP_BASE_URL": "https://api.openai.com/v1",
            "LLM_BACKUP_API_KEY": "sk-backup-test-value",
            "LLM_BACKUP_MODELS": "gpt-4o-mini",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(len(config.llm_channels), 2)
        self.assertEqual(len(config.llm_model_list), 2)
        self.assertFalse(
            any(
                issue["code"] == "mixed_api_surfaces_for_route"
                for issue in config.llm_channel_config_issues
            )
        )

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_unknown_api_surface_from_env_is_rejected_instead_of_falling_back(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "draft",
            "LLM_DRAFT_PROTOCOL": "openai",
            "LLM_DRAFT_API_SURFACE": "respones",
            "LLM_DRAFT_API_KEY": "sk-draft-test-value",
            "LLM_DRAFT_MODELS": "gpt-5.6-sol",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.llm_channels, [])
        self.assertEqual(config.llm_model_list, [])
        self.assertEqual(len(config.llm_channel_config_issues), 1)
        issue = config.llm_channel_config_issues[0]
        self.assertEqual(issue["field"], "LLM_DRAFT_API_SURFACE")
        self.assertEqual(issue["code"], "invalid_api_surface")

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_invalid_anspire_surface_does_not_promote_shared_key_to_legacy(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "anspire",
            "LLM_ANSPIRE_API_SURFACE": "respones",
            "ANSPIRE_API_KEYS": "sk-anspire-test-value",
            "GEMINI_API_KEY": "sk-gemini-test-value",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertFalse(config.llm_blocks_legacy_fallback)
        self.assertEqual(config.openai_api_keys, [])
        self.assertEqual(config.llm_channels, [])
        self.assertEqual(config.llm_models_source, "legacy_env")
        self.assertEqual(config.litellm_model, "gemini/gemini-3.6-flash")
        self.assertTrue(config.llm_model_list)
        self.assertEqual(
            [issue["code"] for issue in config.llm_channel_config_issues],
            ["invalid_api_surface"],
        )

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_anspire_responses_protocol_mismatch_does_not_fall_back_to_chat(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "anspire",
            "LLM_ANSPIRE_API_SURFACE": "responses",
            "LLM_ANSPIRE_PROTOCOL": "anthropic",
            "ANSPIRE_API_KEYS": "sk-anspire-test-value",
            "GEMINI_API_KEY": "sk-gemini-test-value",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertFalse(config.llm_blocks_legacy_fallback)
        self.assertEqual(config.openai_api_keys, [])
        self.assertEqual(config.llm_channels, [])
        self.assertEqual(config.llm_models_source, "legacy_env")
        self.assertEqual(config.litellm_model, "gemini/gemini-3.6-flash")
        self.assertTrue(config.llm_model_list)
        self.assertEqual(
            [issue["code"] for issue in config.llm_channel_config_issues],
            ["responses_requires_openai_protocol"],
        )

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_hermes_responses_surface_is_rejected(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "hermes",
            "LLM_HERMES_API_SURFACE": "responses",
            "LLM_HERMES_API_KEY": "sk-hermes-test-value",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertTrue(config.llm_blocks_legacy_fallback)
        self.assertEqual(config.llm_channels, [])
        self.assertEqual(config.llm_model_list, [])
        self.assertIn("hermes-agent", config.llm_blocked_hermes_routes)
        self.assertIn("openai/hermes-agent", config.llm_blocked_hermes_routes)
        self.assertEqual(len(config.llm_channel_config_issues), 1)
        issue = config.llm_channel_config_issues[0]
        self.assertEqual(issue["field"], "LLM_HERMES_API_SURFACE")
        self.assertEqual(issue["code"], "hermes_responses_unsupported")

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_blank_anspire_channel_enabled_uses_shared_disable_flag(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "anspire",
            "LLM_ANSPIRE_ENABLED": "   ",
            "ANSPIRE_LLM_ENABLED": "false",
            "ANSPIRE_API_KEYS": "sk-anspire-test-value",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.openai_api_keys, [])
        self.assertEqual(config.llm_channels, [])
        self.assertEqual(config.llm_model_list, [])

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_disabled_anspire_channel_does_not_fall_back_to_legacy(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "anspire",
            "LLM_ANSPIRE_ENABLED": "false",
            "ANSPIRE_API_KEYS": "sk-anspire-test-value",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.openai_api_keys, [])
        self.assertEqual(config.llm_channels, [])
        self.assertEqual(config.llm_model_list, [])

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_protocol_prefixes_bare_model_names(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "LLM_CHANNELS": "primary",
            "LLM_PRIMARY_PROTOCOL": "deepseek",
            "LLM_PRIMARY_BASE_URL": "https://api.deepseek.com/v1",
            "LLM_PRIMARY_API_KEY": "sk-test-value",
            "LLM_PRIMARY_MODELS": "deepseek-chat",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.llm_models_source, "llm_channels")
        self.assertEqual(config.llm_channels[0]["protocol"], "deepseek")
        self.assertEqual(config.llm_channels[0]["models"], ["deepseek/deepseek-chat"])
        self.assertEqual(config.llm_model_list[0]["litellm_params"]["model"], "deepseek/deepseek-chat")

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_hermes_channel_adds_deployment_marker(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "LLM_CHANNELS": "hermes",
            "LLM_HERMES_API_KEY": "sk-hermes-test-value",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.llm_models_source, "llm_channels")
        self.assertEqual(config.litellm_model, "openai/hermes-agent")
        self.assertFalse(config.llm_blocks_legacy_fallback)
        self.assertEqual(
            config.llm_model_list[0]["model_info"],
            {"dsa_channel": "hermes", "dsa_display_model": "hermes-agent"},
        )
        self.assertEqual(config.llm_model_list[0]["model_name"], "openai/hermes-agent")
        self.assertEqual(config.llm_model_list[0]["litellm_params"]["model"], "openai/hermes-agent")
        self.assertNotIn("dsa_channel", config.llm_model_list[0]["litellm_params"])

    def test_hermes_no_proxy_client_does_not_create_transport_for_invalid_base_url(self) -> None:
        with patch("httpx.Client") as http_client_cls:
            with self.assertRaises(ValueError):
                with open_hermes_no_proxy_client(
                    api_key="sk-hermes-test-value",
                    base_url="http://127.0.0.1:8642/v1?token=bad",
                    timeout=5.0,
                ):
                    pass

        http_client_cls.assert_not_called()

    def test_hermes_parser_rejects_masked_secret_placeholder(self) -> None:
        result = parse_hermes_channel(
            enabled=True,
            protocol="openai",
            base_url="http://127.0.0.1:8642/v1",
            api_key="******",
            api_keys_raw="",
            extra_headers_raw="",
            models=["hermes-agent"],
        )

        self.assertIsNone(result.channel)
        self.assertTrue(result.blocks_legacy_fallback)
        self.assertTrue(
            any(issue.field == "LLM_HERMES_API_KEY" and issue.code == "masked_secret_not_reusable" for issue in result.issues)
        )

    def test_route_has_hermes_uses_bare_candidates_without_provider_aliasing(self) -> None:
        model_list = [
            {
                "model_name": "openai/hermes-agent",
                "litellm_params": {"model": "openai/hermes-agent"},
                "model_info": {"dsa_channel": "hermes"},
            },
            {
                "model_name": "openai/shared-route",
                "litellm_params": {"model": "openai/shared-route"},
                "model_info": {"dsa_channel": "hermes"},
            },
            {
                "model_name": "openai/shared-route",
                "litellm_params": {"model": "openai/gpt-4o-mini"},
            },
            {
                "model_name": "openai/anthropic/foo",
                "litellm_params": {"model": "openai/anthropic/foo"},
                "model_info": {"dsa_channel": "hermes"},
            },
            {
                "model_name": "anthropic/foo",
                "litellm_params": {"model": "anthropic/foo"},
            },
        ]

        self.assertTrue(route_has_hermes(model_list, "hermes-agent"))
        self.assertTrue(route_has_hermes(model_list, "openai/hermes-agent"))
        self.assertTrue(route_has_hermes(model_list, "shared-route"))
        self.assertTrue(route_has_hermes(model_list, "openai/shared-route"))
        self.assertFalse(route_has_hermes(model_list, "anthropic/foo"))
        self.assertTrue(route_has_hermes(model_list, "openai/anthropic/foo"))

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_hermes_models_use_canonical_openai_route_identity(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "LLM_CHANNELS": "hermes",
            "LLM_HERMES_API_KEY": "sk-hermes-test-value",
            "LLM_HERMES_MODELS": "hermes-agent,deepseek-ai/DeepSeek-V3,anthropic/foo,openai/foo",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        route_models = [entry["model_name"] for entry in config.llm_model_list]
        self.assertEqual(
            route_models,
            [
                "openai/hermes-agent",
                "openai/deepseek-ai/DeepSeek-V3",
                "openai/anthropic/foo",
                "openai/foo",
            ],
        )
        self.assertEqual(
            [entry["litellm_params"]["model"] for entry in config.llm_model_list],
            route_models,
        )
        self.assertEqual(config.llm_model_list[1]["model_info"]["dsa_display_model"], "deepseek-ai/DeepSeek-V3")

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_invalid_hermes_blocks_legacy_inference_even_with_legacy_key(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "hermes",
            "OPENAI_API_KEY": "sk-openai-test-value",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertTrue(config.llm_blocks_legacy_fallback)
        self.assertEqual(config.llm_model_list, [])
        self.assertEqual(config.litellm_model, "")
        self.assertEqual(config.openai_api_keys, ["sk-openai-test-value"])
        issue = config.llm_channel_config_issues[0]
        self.assertEqual(issue["field"], "LLM_HERMES_API_KEY")
        self.assertEqual(issue["code"], "missing_api_key")

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_hermes_api_keys_points_user_to_single_api_key(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "hermes",
            "LLM_HERMES_API_KEYS": "sk-hermes-test-value",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertTrue(config.llm_blocks_legacy_fallback)
        self.assertEqual(len(config.llm_channel_config_issues), 1)
        issue = config.llm_channel_config_issues[0]
        self.assertEqual(issue["field"], "LLM_HERMES_API_KEYS")
        self.assertEqual(issue["code"], "unsupported_api_keys")
        self.assertIn("LLM_HERMES_API_KEY", issue["message"])

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_agent_mode_true_does_not_enable_hermes_only_agent(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "AGENT_MODE": "true",
            "LLM_CHANNELS": "hermes",
            "LLM_HERMES_API_KEY": "sk-hermes-test-value",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertFalse(config.is_agent_available())

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_agent_mode_unset_does_not_enable_hermes_only_agent(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "hermes",
            "LLM_HERMES_API_KEY": "sk-hermes-test-value",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertFalse(config._agent_mode_explicit)
        self.assertFalse(config.is_agent_available())

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_agent_mode_true_enables_non_hermes_agent_route(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "AGENT_MODE": "true",
            "LLM_CHANNELS": "primary",
            "LLM_PRIMARY_PROTOCOL": "openai",
            "LLM_PRIMARY_BASE_URL": "https://api.example.com/v1",
            "LLM_PRIMARY_API_KEY": "sk-primary-test-value",
            "LLM_PRIMARY_MODELS": "gpt-4o-mini",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertTrue(config.is_agent_available())

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_agent_mode_false_disables_non_hermes_agent_route(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "AGENT_MODE": "false",
            "LLM_CHANNELS": "primary",
            "LLM_PRIMARY_PROTOCOL": "openai",
            "LLM_PRIMARY_BASE_URL": "https://api.example.com/v1",
            "LLM_PRIMARY_API_KEY": "sk-primary-test-value",
            "LLM_PRIMARY_MODELS": "gpt-4o-mini",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertFalse(config.is_agent_available())

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_agent_mode_true_allows_mixed_route_via_non_hermes_deployment(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "AGENT_MODE": "true",
            "LLM_CHANNELS": "hermes,remote",
            "LLM_HERMES_API_KEY": "sk-hermes-test-value",
            "LLM_HERMES_MODELS": "shared-route",
            "LLM_REMOTE_PROTOCOL": "openai",
            "LLM_REMOTE_BASE_URL": "https://api.example.com/v1",
            "LLM_REMOTE_API_KEY": "sk-remote-test-value",
            "LLM_REMOTE_MODELS": "shared-route",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertTrue(config.is_agent_available())

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_agent_generation_backend_local_cli_is_unavailable_even_with_safe_route(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        for backend in sorted(GENERATION_ONLY_BACKEND_IDS):
            with self.subTest(backend=backend):
                env = {
                    "AGENT_MODE": "true",
                    "AGENT_GENERATION_BACKEND": backend,
                    "LLM_CHANNELS": "remote",
                    "LLM_REMOTE_PROTOCOL": "openai",
                    "LLM_REMOTE_BASE_URL": "https://api.example.com/v1",
                    "LLM_REMOTE_API_KEY": "sk-remote-test-value",
                    "LLM_REMOTE_MODELS": "gpt-4o-mini",
                }

                with patch.dict(os.environ, env, clear=True):
                    config = Config._load_from_env()

                self.assertFalse(config.is_agent_available())

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_validate_structured_rejects_mixed_generation_route(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "hermes,remote",
            "LLM_HERMES_API_KEY": "sk-hermes-test-value",
            "LLM_HERMES_MODELS": "shared-route",
            "LLM_REMOTE_PROTOCOL": "openai",
            "LLM_REMOTE_BASE_URL": "https://api.example.com/v1",
            "LLM_REMOTE_API_KEY": "sk-remote-test-value",
            "LLM_REMOTE_MODELS": "shared-route",
            "LITELLM_MODEL": "openai/shared-route",
            "LITELLM_FALLBACK_MODELS": "openai/shared-route",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        issues = config.validate_structured()
        self.assertTrue(
            any(
                issue.field == "LITELLM_MODEL"
                and issue.code == "mixed_hermes_route_unsupported"
                for issue in issues
            )
        )
        self.assertTrue(
            any(
                issue.field == "LITELLM_FALLBACK_MODELS"
                and issue.code == "mixed_hermes_route_unsupported"
                for issue in issues
            )
        )

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_validate_structured_rejects_bare_mixed_generation_route(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "hermes,remote",
            "LLM_HERMES_API_KEY": "sk-hermes-test-value",
            "LLM_HERMES_MODELS": "shared-route",
            "LLM_REMOTE_PROTOCOL": "openai",
            "LLM_REMOTE_BASE_URL": "https://api.example.com/v1",
            "LLM_REMOTE_API_KEY": "sk-remote-test-value",
            "LLM_REMOTE_MODELS": "shared-route",
            "LITELLM_MODEL": "shared-route",
            "LITELLM_FALLBACK_MODELS": "shared-route",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        issues = config.validate_structured()
        self.assertTrue(
            any(
                issue.field == "LITELLM_MODEL"
                and issue.code == "mixed_hermes_route_unsupported"
                for issue in issues
            )
        )
        self.assertTrue(
            any(
                issue.field == "LITELLM_FALLBACK_MODELS"
                and issue.code == "mixed_hermes_route_unsupported"
                for issue in issues
            )
        )

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_validate_structured_requires_exact_primary_route_alias_for_channels(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "primary",
            "LLM_PRIMARY_PROTOCOL": "openai",
            "LLM_PRIMARY_BASE_URL": "https://api.example.com/v1",
            "LLM_PRIMARY_API_KEY": "sk-primary-test-value",
            "LLM_PRIMARY_MODELS": "gpt-4o-mini",
            "LITELLM_MODEL": "gpt-4o-mini",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertIn("openai/gpt-4o-mini", get_configured_llm_models(config.llm_model_list))
        issues = config.validate_structured()
        self.assertTrue(
            any(issue.field == "LITELLM_MODEL" for issue in issues),
            issues,
        )

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_validate_structured_requires_exact_fallback_route_alias_for_channels(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "primary",
            "LLM_PRIMARY_PROTOCOL": "openai",
            "LLM_PRIMARY_BASE_URL": "https://api.example.com/v1",
            "LLM_PRIMARY_API_KEY": "sk-primary-test-value",
            "LLM_PRIMARY_MODELS": "gpt-4o-mini",
            "LITELLM_MODEL": "openai/gpt-4o-mini",
            "LITELLM_FALLBACK_MODELS": "gpt-4o-mini",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        issues = config.validate_structured()
        self.assertTrue(
            any(issue.field == "LITELLM_FALLBACK_MODELS" for issue in issues),
            issues,
        )

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_validate_structured_does_not_apply_route_alias_check_to_legacy_env(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "OPENAI_API_KEY": "sk-openai-test-value",
            "LITELLM_MODEL": "gpt-4o-mini",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.llm_models_source, "legacy_env")
        issues = config.validate_structured()
        self.assertFalse(
            any(issue.field == "LITELLM_MODEL" and issue.severity == "error" for issue in issues),
            issues,
        )

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_validate_structured_rejects_explicit_hermes_only_agent_route(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "hermes",
            "LLM_HERMES_API_KEY": "sk-hermes-test-value",
            "LLM_HERMES_MODELS": "hermes-agent",
            "AGENT_LITELLM_MODEL": "openai/hermes-agent",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        issues = config.validate_structured()
        self.assertTrue(
            any(
                issue.field == "AGENT_LITELLM_MODEL"
                and issue.code == "explicit_agent_model_no_safe_deployment"
                for issue in issues
            )
        )

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_validate_structured_allows_explicit_mixed_agent_route(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "hermes,remote",
            "LLM_HERMES_API_KEY": "sk-hermes-test-value",
            "LLM_HERMES_MODELS": "shared-route",
            "LLM_REMOTE_PROTOCOL": "openai",
            "LLM_REMOTE_BASE_URL": "https://api.example.com/v1",
            "LLM_REMOTE_API_KEY": "sk-remote-test-value",
            "LLM_REMOTE_MODELS": "shared-route",
            "AGENT_LITELLM_MODEL": "openai/shared-route",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        issues = config.validate_structured()
        self.assertFalse(
            any(
                issue.field == "AGENT_LITELLM_MODEL"
                and issue.code == "explicit_agent_model_no_safe_deployment"
                for issue in issues
            ),
            issues,
        )

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_disabled_hermes_does_not_block_legacy_inference(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "hermes",
            "LLM_HERMES_ENABLED": "false",
            "LLM_HERMES_API_SURFACE": "responses",
            "OPENAI_API_KEY": "sk-openai-test-value",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertFalse(config.llm_blocks_legacy_fallback)
        self.assertEqual(config.llm_channel_config_issues, [])
        self.assertEqual(config.llm_models_source, "legacy_env")
        self.assertEqual(config.litellm_model, "openai/gpt-6.1-sol")
        self.assertTrue(config.llm_model_list)

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_invalid_hermes_with_valid_sibling_uses_sibling_not_legacy(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "hermes,primary",
            "LLM_PRIMARY_PROTOCOL": "openai",
            "LLM_PRIMARY_BASE_URL": "https://example.invalid/v1",
            "LLM_PRIMARY_API_KEY": "sk-primary-test-value",
            "LLM_PRIMARY_MODELS": "gpt-sibling",
            "OPENAI_API_KEY": "sk-openai-test-value",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertTrue(config.llm_blocks_legacy_fallback)
        self.assertEqual(config.llm_models_source, "llm_channels")
        self.assertEqual(config.litellm_model, "openai/gpt-sibling")
        self.assertEqual(config.llm_model_list[0]["model_name"], "openai/gpt-sibling")

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_invalid_hermes_raw_model_records_blocking_candidates(
        self,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "LLM_CHANNELS": "hermes,primary",
            "LLM_HERMES_API_KEY": "sk-hermes-test-value",
            "LLM_HERMES_MODELS": "bad model",
            "LLM_PRIMARY_PROTOCOL": "openai",
            "LLM_PRIMARY_BASE_URL": "https://example.invalid/v1",
            "LLM_PRIMARY_API_KEY": "sk-primary-test-value",
            "LLM_PRIMARY_MODELS": "gpt-sibling",
            "OPENAI_API_KEY": "sk-openai-test-value",
            "LITELLM_MODEL": "bad model",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertTrue(config.llm_blocks_legacy_fallback)
        self.assertIn("bad model", config.llm_blocked_hermes_routes)
        self.assertIn("openai/bad model", config.llm_blocked_hermes_routes)
        self.assertEqual(config.llm_model_list[0]["model_name"], "openai/gpt-sibling")

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_openai_compatible_channel_prefixes_non_provider_slash_models(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "LLM_CHANNELS": "siliconflow",
            "LLM_SILICONFLOW_PROTOCOL": "openai",
            "LLM_SILICONFLOW_BASE_URL": "https://api.siliconflow.cn/v1",
            "LLM_SILICONFLOW_API_KEY": "sk-test-value",
            "LLM_SILICONFLOW_MODELS": "Qwen/Qwen3-8B,deepseek-ai/DeepSeek-V3",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(
            config.llm_channels[0]["models"],
            ["openai/Qwen/Qwen3-8B", "openai/deepseek-ai/DeepSeek-V3"],
        )

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    @patch("src.services.system_config_service.requests.get")
    def test_gateway_discovered_models_save_and_route_through_gateway(
        self, mock_get, _mock_parse_yaml, _mock_setup_env
    ) -> None:
        # Works identically for known gateways AND any arbitrary custom relay URL (de-whitelisted).
        for channel, base_url in (
            ("requesty", "https://router.requesty.ai/v1"),
            ("x6ai", "https://api.x6.ai/v1"),
            ("custom", "https://my-oneapi.example.com/v1"),
        ):
            with self.subTest(channel=channel):
                mock_response = Mock(ok=True, status_code=200)
                mock_response.json.return_value = {
                    "data": [
                        {"id": "openai/gpt-4o-mini"},
                        {"id": "anthropic/claude-sonnet-4-6"},
                        {"id": "vertex/claude-sonnet-4-5"},
                        {"id": "Qwen/Qwen3-235B"},
                        {"id": "gpt-6.1-terra"},
                    ]
                }
                mock_get.return_value = mock_response

                payload = SystemConfigService(manager=Mock()).discover_llm_channel_models(
                    name=channel,
                    protocol="openai",
                    base_url=base_url,
                    api_key="sk-test-value",
                )

                self.assertTrue(payload["success"])
                expected_discovered = [
                    "openai/openai/gpt-4o-mini",
                    "anthropic/claude-sonnet-4-6",
                    "vertex/claude-sonnet-4-5",
                    "Qwen/Qwen3-235B",
                    "gpt-6.1-terra",
                ]
                expected_runtime = [
                    "openai/openai/gpt-4o-mini",
                    "openai/anthropic/claude-sonnet-4-6",
                    "openai/vertex/claude-sonnet-4-5",
                    "openai/Qwen/Qwen3-235B",
                    "openai/gpt-6.1-terra",
                ]
                self.assertEqual(payload["models"], expected_discovered)

                # Saving raw discovered model IDs AND already-saved openai/<model> IDs both route cleanly.
                for saved_models in (payload["models"], expected_runtime):
                    env = {
                        "LLM_CHANNELS": channel,
                        f"LLM_{channel.upper()}_PROTOCOL": "openai",
                        f"LLM_{channel.upper()}_BASE_URL": base_url,
                        f"LLM_{channel.upper()}_API_KEY": "sk-test-value",
                        f"LLM_{channel.upper()}_MODELS": ",".join(saved_models),
                    }
                    with patch.dict(os.environ, env, clear=True):
                        config = Config._load_from_env()

                    self.assertEqual(config.llm_channels[0]["models"], expected_runtime)
                    self.assertEqual(
                        [entry["litellm_params"]["model"] for entry in config.llm_model_list],
                        expected_runtime,
                    )
                    self.assertEqual(
                        {entry["litellm_params"]["api_base"] for entry in config.llm_model_list},
                        {base_url},
                    )

    def test_gateway_model_normalization_is_idempotent(self) -> None:
        from src.config import normalize_llm_channel_model

        cases = {
            # Raw opaque vendor IDs keep the OpenAI-compatible relay route on ANY custom base_url.
            "anthropic/claude-sonnet-4-6": "openai/anthropic/claude-sonnet-4-6",
            "vertex/claude-sonnet-4-5": "openai/vertex/claude-sonnet-4-5",
            "Qwen/Qwen3-235B": "openai/Qwen/Qwen3-235B",
            "claude-sonnet-4-6": "openai/claude-sonnet-4-6",
            "gpt-6.1-terra": "openai/gpt-6.1-terra",
            # Already routed openai/<model> values remain 100% backwards-compatible and idempotent.
            "openai/openai/gpt-4o-mini": "openai/openai/gpt-4o-mini",
            "openai/anthropic/claude-sonnet-4-6": "openai/anthropic/claude-sonnet-4-6",
            "openai/vertex/claude-sonnet-4-5": "openai/vertex/claude-sonnet-4-5",
        }
        for base_url in (
            "https://router.requesty.ai/v1",
            "https://router.eu.requesty.ai/v1",
            "https://api.x6.ai/v1",
            "https://requesty.ai.example.com/v1",
            "https://api.example.com/v1",
            "https://my-oneapi.internal/v1",
        ):
            for raw, expected in cases.items():
                with self.subTest(base_url=base_url, protocol="openai", model=raw):
                    once = normalize_llm_channel_model(raw, "openai", base_url)
                    self.assertEqual(once, expected)
                    self.assertEqual(normalize_llm_channel_model(once, "openai", base_url), expected)

        # P1-2: Blank-protocol reverse-proxy channels preserve canonical provider prefixes
        # (anthropic/..., gemini/..., deepseek/..., ollama/...) instead of forcing OpenAI.
        self.assertEqual(
            normalize_llm_channel_model("anthropic/claude-sonnet-4-6", "", "https://proxy.example.com/v1"),
            "anthropic/claude-sonnet-4-6",
        )
        self.assertEqual(
            normalize_llm_channel_model("gemini/gemini-2.5-flash", "", "https://proxy.example.com/v1beta"),
            "gemini/gemini-2.5-flash",
        )
        self.assertEqual(
            normalize_llm_channel_model("Qwen/Qwen3-235B", "", "https://my-oneapi.internal/v1"),
            "openai/Qwen/Qwen3-235B",
        )

        # Backward compatibility (OR-COR-6c2e91b4): legacy Requesty / x6.ai configs that omit
        # LLM_<NAME>_PROTOCOL keep OpenAI-compatible routing end-to-end under default auto mode.
        from src.llm.native_resolve import DeploymentSpec, resolve_deployment

        for channel, base_url in (
            ("requesty", "https://router.requesty.ai/v1"),
            ("requesty", "https://router.eu.requesty.ai/v1"),
            ("x6ai", "https://api.x6.ai/v1"),
            ("openrouter", "https://openrouter.ai/api/v1"),
        ):
            with self.subTest(legacy_blank_protocol_gateway=base_url):
                self.assertEqual(
                    normalize_llm_channel_model("anthropic/claude-sonnet-4-6", "", base_url),
                    "openai/anthropic/claude-sonnet-4-6",
                )
                self.assertEqual(
                    normalize_llm_channel_model("gemini/gemini-2.5-flash", "", base_url),
                    "openai/gemini/gemini-2.5-flash",
                )
                env = {
                    "LLM_CHANNELS": channel,
                    f"LLM_{channel.upper()}_BASE_URL": base_url,
                    f"LLM_{channel.upper()}_API_KEY": "sk-legacy-gateway-key",
                    f"LLM_{channel.upper()}_MODELS": "anthropic/claude-sonnet-4-6,gemini/gemini-2.5-flash",
                }
                with patch.dict(os.environ, env, clear=True):
                    cfg = Config._load_from_env()
                self.assertEqual(cfg.llm_channels[0]["protocol"], "openai")
                self.assertEqual(
                    cfg.llm_channels[0]["models"],
                    ["openai/anthropic/claude-sonnet-4-6", "openai/gemini/gemini-2.5-flash"],
                )
                self.assertEqual(
                    cfg.llm_model_list[0]["model_info"]["dsa_channel_protocol"],
                    "openai",
                )
                spec = resolve_deployment(cfg.llm_model_list[0])
                self.assertIsInstance(spec, DeploymentSpec)
                self.assertEqual(spec.protocol, "openai_chat")
                self.assertEqual(spec.wire_model, "anthropic/claude-sonnet-4-6")
                self.assertEqual(spec.endpoint_url, f"{base_url}/chat/completions")
                self.assertEqual(spec.auth_header_name, "Authorization")

        # Cloud channels (Azure with official/APIM base URL -> native Azure; Bedrock/SageMaker
        # with blank base URL -> gateway-required diagnostic) must never be wrapped into openai/...
        # or dropped as missing_base_url.
        from src.llm.native_resolve import Unsupported

        for cloud_case, env, expected_model, expected_kind in (
            (
                "azure_official_host",
                {
                    "LLM_CHANNELS": "primary",
                    "LLM_PRIMARY_BASE_URL": "https://myres.openai.azure.com",
                    "LLM_PRIMARY_API_KEY": "sk-azure-key",
                    "LLM_PRIMARY_MODELS": "azure/gpt-4o",
                },
                "azure/gpt-4o",
                "native_azure",
            ),
            (
                "azure_corporate_apim",
                {
                    "LLM_CHANNELS": "primary",
                    "LLM_PRIMARY_PROTOCOL": "openai",
                    "LLM_PRIMARY_BASE_URL": "https://apim.corp.example/openai",
                    "LLM_PRIMARY_API_KEY": "sk-azure-key",
                    "LLM_PRIMARY_MODELS": "azure/gpt-4o",
                },
                "azure/gpt-4o",
                "native_azure",
            ),
            (
                "bedrock_blank_base_url",
                {
                    "LLM_CHANNELS": "primary",
                    "LLM_PRIMARY_API_KEY": "sk-aws-key",
                    "LLM_PRIMARY_MODELS": "bedrock/anthropic.claude-3-5-sonnet",
                },
                "bedrock/anthropic.claude-3-5-sonnet",
                "gateway_required",
            ),
            (
                "sagemaker_blank_base_url",
                {
                    "LLM_CHANNELS": "primary",
                    "LLM_PRIMARY_API_KEY": "sk-aws-key",
                    "LLM_PRIMARY_MODELS": "sagemaker/my-endpoint",
                },
                "sagemaker/my-endpoint",
                "gateway_required",
            ),
        ):
            with self.subTest(cloud_iam_channel=cloud_case):
                with patch.dict(os.environ, env, clear=True):
                    cfg = Config._load_from_env()
                self.assertEqual(len(cfg.llm_model_list), 1, cloud_case)
                self.assertEqual(cfg.llm_model_list[0]["litellm_params"]["model"], expected_model)
                res = resolve_deployment(cfg.llm_model_list[0])
                if expected_kind == "native_azure":
                    self.assertIsInstance(res, DeploymentSpec)
                    self.assertEqual(res.provider, "azure")
                    self.assertEqual(res.protocol, "openai_chat")
                    self.assertEqual(res.auth_header_name, "api-key")
                    self.assertIn("/openai/deployments/gpt-4o/chat/completions", res.endpoint_url)
                else:
                    self.assertIsInstance(res, Unsupported)
                    self.assertEqual(res.reason, "unsupported_provider_requires_gateway")

        # Explicit protocol or native /messages path still wins over blank-PROTOCOL legacy fallback.
        self.assertEqual(
            resolve_llm_channel_protocol(
                "anthropic",
                base_url="https://router.requesty.ai/v1",
                models=["anthropic/claude-sonnet-4-6"],
                channel_name="requesty",
            ),
            "anthropic",
        )
        self.assertEqual(
            resolve_llm_channel_protocol(
                "",
                base_url="https://api.x6.ai/v1/messages",
                models=["anthropic/claude-sonnet-4-6"],
                channel_name="x6ai",
            ),
            "anthropic",
        )

        # P1-1: Official cloud provider hosts keep canonical provider routes unchanged.
        for official_base_url, raw, expected in (
            ("", "anthropic/claude-sonnet-4-6", "anthropic/claude-sonnet-4-6"),
            ("https://api.openai.com/v1", "vertex/claude-sonnet-4-5", "vertex_ai/claude-sonnet-4-5"),
            ("https://api.minimax.io/v1", "minimax/MiniMax-M3", "minimax/MiniMax-M3"),
            ("https://api.deepseek.com/v1", "deepseek/deepseek-chat", "deepseek/deepseek-chat"),
            ("https://openrouter.ai/api/v1", "openrouter/anthropic/claude-3.5-sonnet", "openrouter/anthropic/claude-3.5-sonnet"),
            ("https://dashscope.aliyuncs.com/compatible-mode/v1", "dashscope/qwen-max", "dashscope/qwen-max"),
            ("https://api.moonshot.ai/v1", "moonshot/kimi-k2", "moonshot/kimi-k2"),
        ):
            with self.subTest(official_base_url=official_base_url, model=raw):
                self.assertEqual(
                    normalize_llm_channel_model(raw, "openai", official_base_url),
                    expected,
                )

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_generation_backend_envs_do_not_change_channel_routing(
        self, _mock_parse_yaml, _mock_setup_env
    ) -> None:
        env = {
            "GENERATION_BACKEND": "litellm",
            "GENERATION_FALLBACK_BACKEND": "litellm",
            "AGENT_GENERATION_BACKEND": "auto",
            "LLM_CHANNELS": "primary",
            "LLM_PRIMARY_PROTOCOL": "openai",
            "LLM_PRIMARY_BASE_URL": "https://api.example.com/v1",
            "LLM_PRIMARY_API_KEY": "sk-test-value",
            "LLM_PRIMARY_MODELS": "gpt-4o-mini",
            "LITELLM_MODEL": "openai/gpt-4o-mini",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.generation_backend, "litellm")
        self.assertEqual(config.generation_fallback_backend, "litellm")
        self.assertEqual(config.agent_generation_backend, "auto")
        self.assertEqual(config.llm_models_source, "llm_channels")
        self.assertEqual(config.llm_channels[0]["models"], ["openai/gpt-4o-mini"])
        self.assertEqual(config.llm_model_list[0]["model_name"], "openai/gpt-4o-mini")
        self.assertEqual(
            config.llm_model_list[0]["litellm_params"]["api_base"],
            "https://api.example.com/v1",
        )

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_alias_prefixed_models_are_canonicalized_once(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "LLM_CHANNELS": "vertex",
            "LLM_VERTEX_PROTOCOL": "vertex_ai",
            "LLM_VERTEX_API_KEY": "sk-test-value",
            "LLM_VERTEX_MODELS": "vertexai/gemini-2.5-flash",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.llm_channels[0]["models"], ["vertex_ai/gemini-2.5-flash"])
        self.assertEqual(config.llm_model_list[0]["litellm_params"]["model"], "vertex_ai/gemini-2.5-flash")

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_minimax_prefixed_models_are_not_rewritten_for_openai_compatible_channels(self, _mock_parse_yaml, _mock_setup_env) -> None:
        # Official OpenAI (no custom relay base_url) preserves direct provider prefixes.
        env_official = {
            "LLM_CHANNELS": "primary",
            "LLM_PRIMARY_PROTOCOL": "openai",
            "LLM_PRIMARY_API_KEY": "sk-test-value",
            "LLM_PRIMARY_MODELS": "minimax/MiniMax-M1",
        }
        with patch.dict(os.environ, env_official, clear=True):
            config = Config._load_from_env()
        self.assertEqual(config.llm_channels[0]["models"], ["minimax/MiniMax-M1"])
        self.assertEqual(config.llm_model_list[0]["litellm_params"]["model"], "minimax/MiniMax-M1")

        # Custom OpenAI-compatible relay wraps opaque vendor-prefixed IDs under openai/.
        env_relay = {
            "LLM_CHANNELS": "primary",
            "LLM_PRIMARY_PROTOCOL": "openai",
            "LLM_PRIMARY_BASE_URL": "https://api.example.com/v1",
            "LLM_PRIMARY_API_KEY": "sk-test-value",
            "LLM_PRIMARY_MODELS": "minimax/MiniMax-M1",
        }
        with patch.dict(os.environ, env_relay, clear=True):
            relay_config = Config._load_from_env()
        self.assertEqual(relay_config.llm_channels[0]["models"], ["openai/minimax/MiniMax-M1"])
        self.assertEqual(relay_config.llm_model_list[0]["litellm_params"]["model"], "openai/minimax/MiniMax-M1")

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_disabled_channel_is_skipped(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "LLM_CHANNELS": "primary",
            "LLM_PRIMARY_PROTOCOL": "openai",
            "LLM_PRIMARY_ENABLED": "false",
            "LLM_PRIMARY_API_KEY": "sk-test-value",
            "LLM_PRIMARY_MODELS": "gpt-4o-mini",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.llm_channels, [])
        self.assertEqual(config.llm_model_list, [])

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_local_ollama_channel_can_skip_api_key(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "LLM_CHANNELS": "local",
            "LLM_LOCAL_PROTOCOL": "ollama",
            "LLM_LOCAL_BASE_URL": "http://127.0.0.1:11434",
            "LLM_LOCAL_API_KEY": "",
            "LLM_LOCAL_MODELS": "llama3.2",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.llm_models_source, "llm_channels")
        params = config.llm_model_list[0]["litellm_params"]
        self.assertEqual(params["model"], "ollama/llama3.2")
        self.assertNotIn("api_key", params)

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_llm_temperature_falls_back_to_legacy_provider_temperature(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "GEMINI_API_KEY": "secret-key-value",
            "GEMINI_TEMPERATURE": "0.15",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.litellm_model, "gemini/gemini-3.6-flash")
        self.assertAlmostEqual(config.llm_temperature, 0.15)

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    @patch("src.config.logger.warning")
    def test_deepseek_key_defaults_to_deepseek_flash_without_deprecation_warning(
        self,
        mock_warning,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "DEEPSEEK_API_KEY": "sk-test-value",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.litellm_model, "deepseek/deepseek-flash")
        mock_warning.assert_not_called()

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    @patch("src.config.logger.warning")
    def test_legacy_deepseek_v4_flash_explicit_model_is_preserved(
        self,
        mock_warning,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "DEEPSEEK_API_KEY": "sk-test-value",
            "LITELLM_MODEL": "deepseek/deepseek-v4-flash",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.litellm_model, "deepseek/deepseek-v4-flash")
        mock_warning.assert_not_called()

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    @patch("src.config.logger.warning")
    def test_explicit_deepseek_litellm_model_is_preserved(
        self,
        mock_warning,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "DEEPSEEK_API_KEY": "sk-test-value",
            "LITELLM_MODEL": "deepseek/deepseek-chat",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.litellm_model, "deepseek/deepseek-chat")
        mock_warning.assert_not_called()

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    @patch("src.config.logger.warning")
    def test_deepseek_key_does_not_warn_when_channels_take_precedence(
        self,
        mock_warning,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "DEEPSEEK_API_KEY": "sk-test-value",
            "LLM_CHANNELS": "primary",
            "LLM_PRIMARY_PROTOCOL": "deepseek",
            "LLM_PRIMARY_API_KEY": "sk-channel-value",
            "LLM_PRIMARY_MODELS": "deepseek-v4-flash",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.llm_models_source, "llm_channels")
        mock_warning.assert_not_called()

    @patch("src.config.setup_env")
    @patch.object(
        Config,
        "_parse_litellm_yaml",
        return_value=[
            {
                "model_name": "primary",
                "litellm_params": {
                    "model": "deepseek/deepseek-v4-flash",
                    "api_key": "sk-yaml-value",
                },
            }
        ],
    )
    @patch("src.config.logger.warning")
    def test_deepseek_key_does_not_warn_when_litellm_yaml_takes_precedence(
        self,
        mock_warning,
        _mock_parse_yaml,
        _mock_setup_env,
    ) -> None:
        env = {
            "DEEPSEEK_API_KEY": "sk-test-value",
            "LITELLM_CONFIG": "/tmp/litellm.yaml",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.llm_models_source, "litellm_config")
        mock_warning.assert_not_called()

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_llm_temperature_prefers_unified_setting_when_present(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "GEMINI_API_KEY": "secret-key-value",
            "GEMINI_TEMPERATURE": "0.15",
            "LLM_TEMPERATURE": "0.35",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertAlmostEqual(config.llm_temperature, 0.35)

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_llm_temperature_falls_back_to_openai_temperature(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "LLM_CHANNELS": "primary",
            "LLM_PRIMARY_PROTOCOL": "openai",
            "LLM_PRIMARY_API_KEY": "sk-test",
            "LLM_PRIMARY_MODELS": "gpt-4o",
            "LITELLM_MODEL": "openai/gpt-4o",
            "OPENAI_TEMPERATURE": "0.42",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertAlmostEqual(config.llm_temperature, 0.42)

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_llm_temperature_falls_back_to_any_legacy_when_provider_mismatch(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "LLM_CHANNELS": "primary",
            "LLM_PRIMARY_PROTOCOL": "openai",
            "LLM_PRIMARY_API_KEY": "sk-test",
            "LLM_PRIMARY_MODELS": "gpt-4o",
            "LITELLM_MODEL": "openai/gpt-4o",
            "ANTHROPIC_TEMPERATURE": "0.55",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertAlmostEqual(config.llm_temperature, 0.55)

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_llm_temperature_ignores_invalid_value(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "GEMINI_API_KEY": "secret-key-value",
            "LLM_TEMPERATURE": "high",
            "GEMINI_TEMPERATURE": "0.25",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertAlmostEqual(config.llm_temperature, 0.25)

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_kimi_k26_keeps_raw_configured_temperature(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "OPENAI_API_KEY": "sk-test-value",
            "OPENAI_MODEL": "kimi-k2.6",
            "LLM_TEMPERATURE": "0.7",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.litellm_model, "openai/kimi-k2.6")
        self.assertAlmostEqual(config.llm_temperature, 0.7)

    def test_kimi_k26_temperature_normalization_handles_provider_wrappers(self) -> None:
        self.assertAlmostEqual(get_fixed_litellm_temperature("moonshot/kimi-k2.6"), 1.0)
        self.assertAlmostEqual(normalize_litellm_temperature("openai/moonshot/kimi-k2.6", 0.2), 1.0)
        self.assertAlmostEqual(normalize_litellm_temperature("openai/kimi-k2.6-preview", 0.2), 1.0)
        self.assertAlmostEqual(
            normalize_litellm_temperature(
                "openai/kimi-k2.6-preview",
                0.2,
                request_overrides={"extra_body": {"thinking": {"type": "disabled"}}},
            ),
            0.6,
        )
        self.assertAlmostEqual(normalize_litellm_temperature("openai/gpt-4o-mini", 0.2), 0.2)

    def test_kimi_k26_temperature_normalization_resolves_litellm_yaml_alias(self) -> None:
        model_list = [
            {
                "model_name": "kimi_router",
                "litellm_params": {
                    "model": "openai/kimi-k2.6",
                    "api_key": "sk-yaml-value",
                },
            }
        ]

        self.assertAlmostEqual(get_fixed_litellm_temperature("kimi_router", model_list=model_list), 1.0)
        self.assertAlmostEqual(
            normalize_litellm_temperature("kimi_router", 0.2, model_list=model_list),
            1.0,
        )

    def test_kimi_k26_temperature_normalization_uses_non_thinking_yaml_alias_temperature(self) -> None:
        model_list = [
            {
                "model_name": "kimi_router",
                "litellm_params": {
                    "model": "openai/kimi-k2.6",
                    "api_key": "sk-yaml-value",
                    "extra_body": {"thinking": {"type": "disabled"}},
                },
            }
        ]

        self.assertAlmostEqual(
            get_fixed_litellm_temperature("kimi_router", model_list=model_list),
            0.6,
        )
        self.assertAlmostEqual(
            normalize_litellm_temperature("kimi_router", 0.2, model_list=model_list),
            0.6,
        )

    def test_kimi_k26_temperature_normalization_uses_non_thinking_yaml_wire_model_without_model_name(self) -> None:
        model_list = [
            {
                "litellm_params": {
                    "model": "openai/kimi-k2.6",
                    "api_key": "sk-yaml-value",
                    "extra_body": {"thinking": {"type": "disabled"}},
                },
            }
        ]

        self.assertAlmostEqual(
            get_fixed_litellm_temperature("openai/kimi-k2.6", model_list=model_list),
            0.6,
        )
        self.assertAlmostEqual(
            normalize_litellm_temperature("openai/kimi-k2.6", 0.2, model_list=model_list),
            0.6,
        )

    def test_gpt5_family_temperature_is_omitted_at_request_build_time(self) -> None:
        directive = resolve_litellm_temperature_directive("openai/gpt5.5-ferr")
        self.assertTrue(directive.omit_temperature)

        call_kwargs = apply_litellm_generation_params(
            {"model": "openai/gpt5.5-ferr", "messages": [], "temperature": 0.2},
            "openai/gpt5.5-ferr",
            0.2,
        )

        self.assertNotIn("temperature", call_kwargs)
        self.assertAlmostEqual(normalize_litellm_temperature("openai/gpt5.5-ferr", 0.2), 0.2)

    def test_gpt5_temperature_directive_resolves_litellm_yaml_alias(self) -> None:
        model_list = [
            {
                "model_name": "future_router",
                "litellm_params": {"model": "openai/gpt-6.1-sol"},
            }
        ]

        directive = resolve_litellm_temperature_directive("future_router", model_list=model_list)
        call_kwargs = apply_litellm_generation_params(
            {"model": "future_router", "messages": []},
            "future_router",
            0.2,
            model_list=model_list,
        )

        self.assertTrue(directive.omit_temperature)
        self.assertNotIn("temperature", call_kwargs)

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_local_openai_compatible_channel_defaults_to_openai_protocol(self, _mock_parse_yaml, _mock_setup_env) -> None:
        """Localhost channels without explicit protocol should default to openai, not ollama."""
        env = {
            "LLM_CHANNELS": "local",
            "LLM_LOCAL_BASE_URL": "http://127.0.0.1:8000/v1",
            "LLM_LOCAL_API_KEY": "not-needed",
            "LLM_LOCAL_MODELS": "my-model",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        params = config.llm_model_list[0]["litellm_params"]
        self.assertEqual(params["model"], "openai/my-model")
        self.assertEqual(config.llm_channels[0]["protocol"], "openai")

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_agent_model_empty_inherits_primary_model(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "OPENAI_API_KEY": "sk-test-value",
            "OPENAI_MODEL": "gpt-4o-mini",
            "AGENT_LITELLM_MODEL": "",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.agent_litellm_model, "")
        self.assertEqual(get_effective_agent_primary_model(config), "openai/gpt-4o-mini")

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_agent_model_without_provider_prefix_is_normalized(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "OPENAI_API_KEY": "sk-test-value",
            "OPENAI_MODEL": "gpt-4o-mini",
            "AGENT_LITELLM_MODEL": "deepseek-chat",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.agent_litellm_model, "openai/deepseek-chat")
        self.assertEqual(get_effective_agent_primary_model(config), "openai/deepseek-chat")

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_agent_models_to_try_are_deduped_in_order(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "OPENAI_API_KEY": "sk-test-value",
            "LITELLM_MODEL": "gemini/gemini-2.5-flash",
            "AGENT_LITELLM_MODEL": "openai/gpt-4o-mini",
            "LITELLM_FALLBACK_MODELS": "openai/gpt-4o-mini,openai/gpt-4o-mini,gemini/gemini-2.5-flash",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(
            get_effective_agent_models_to_try(config),
            ["openai/gpt-4o-mini", "gemini/gemini-2.5-flash"],
        )

    @patch("src.config.setup_env")
    @patch.object(Config, "_parse_litellm_yaml", return_value=[])
    def test_agent_models_to_try_dedupes_semantically_equivalent_openai_models(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "OPENAI_API_KEY": "sk-test-value",
            "LITELLM_MODEL": "gemini/gemini-2.5-flash",
            "AGENT_LITELLM_MODEL": "gpt-4o-mini",
            "LITELLM_FALLBACK_MODELS": "openai/gpt-4o-mini,gpt-4o-mini",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(
            get_effective_agent_models_to_try(config),
            ["openai/gpt-4o-mini"],
        )

    @patch("src.config.setup_env")
    @patch.object(
        Config,
        "_parse_litellm_yaml",
        return_value=[
            {
                "model_name": "gpt4o",
                "litellm_params": {
                    "model": "openai/gpt-4o-mini",
                    "api_key": "sk-test-value",
                },
            }
        ],
    )
    def test_agent_model_preserves_yaml_alias_without_provider_prefix(self, _mock_parse_yaml, _mock_setup_env) -> None:
        env = {
            "LITELLM_CONFIG": "/tmp/litellm.yaml",
            "AGENT_LITELLM_MODEL": "gpt4o",
            "LITELLM_FALLBACK_MODELS": "openai/gpt-4o-mini",
        }

        with patch.dict(os.environ, env, clear=True):
            config = Config._load_from_env()

        self.assertEqual(config.agent_litellm_model, "gpt4o")
        self.assertEqual(get_effective_agent_primary_model(config), "gpt4o")
        self.assertEqual(
            get_effective_agent_models_to_try(config),
            ["gpt4o", "openai/gpt-4o-mini"],
        )

    def test_llm_base_url_rejects_ambiguous_parser_syntax(self) -> None:
        invalid_urls = [
            "https://127.0.0.1:6666\\@1.1.1.1/",
            "https://user@example.com/v1",
            "https://api.example.com/v1 models",
            "https://api.example.com/v1\tmodels",
            "https://api.example.com/v1\x7fmodels",
        ]

        for value in invalid_urls:
            with self.subTest(value=repr(value)):
                self.assertFalse(SystemConfigService._is_valid_llm_base_url(value))

    def test_llm_base_url_rejects_legacy_numeric_ipv4_aliases(self) -> None:
        invalid_urls = [
            "http://2852039166/v1",
            "http://0xa9fea9fe/v1",
            "http://025177524776/v1",
            "http://0251.0376.0251.0376/v1",
            "http://169.254.0xa9fe/v1",
        ]

        for value in invalid_urls:
            with self.subTest(value=value):
                self.assertFalse(SystemConfigService._is_valid_llm_base_url(value))
                self.assertFalse(SystemConfigService._is_safe_base_url(value))

    def test_llm_base_url_blocks_unicode_idna_metadata_aliases(self) -> None:
        restricted_urls = [
            "http://169。254。169。254/v1",
            "http://①⑥⑨.254.169.254/v1",
            "http://metadata。google。internal/v1",
            "http://ｍetadata.google.internal/v1",
        ]

        for value in restricted_urls:
            with self.subTest(value=value):
                self.assertTrue(SystemConfigService._is_valid_llm_base_url(value))
                self.assertFalse(SystemConfigService._is_safe_base_url(value))

    def test_llm_base_url_accepts_common_openai_compatible_and_local_shapes(self) -> None:
        valid_urls = [
            "https://api.openai.com/v1",
            "https://api.deepseek.com/v1",
            "https://api.siliconflow.cn/v1",
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "http://127.0.0.1:11434",
            "http://127.0.0.1:11434/v1",
        ]

        for value in valid_urls:
            with self.subTest(value=value):
                self.assertTrue(SystemConfigService._is_valid_llm_base_url(value), msg=value)
                self.assertTrue(SystemConfigService._is_safe_base_url(value), msg=value)

    @patch("src.services.system_config_service.requests.get")
    def test_discover_llm_channel_models_blocks_parser_differential_url(self, mock_get) -> None:
        service = SystemConfigService(manager=Mock())

        payload = service.discover_llm_channel_models(
            name="primary",
            protocol="openai",
            base_url="https://127.0.0.1:6666\\@1.1.1.1/",
            api_key="sk-test-value",
        )

        self.assertFalse(payload["success"])
        self.assertEqual(payload["error_code"], "invalid_config")
        self.assertEqual(payload["details"]["reason"], "invalid_url")
        mock_get.assert_not_called()

    @patch("src.services.system_config_service.requests.get")
    def test_discover_llm_channel_models_blocks_unicode_metadata_alias(self, mock_get) -> None:
        service = SystemConfigService(manager=Mock())

        for value in (
            "http://169。254。169。254/v1",
            "http://①⑥⑨.254.169.254/v1",
        ):
            with self.subTest(value=value):
                payload = service.discover_llm_channel_models(
                    name="primary",
                    protocol="openai",
                    base_url=value,
                    api_key="sk-test-value",
                )

                self.assertFalse(payload["success"])
                self.assertEqual(payload["error_code"], "invalid_config")
                self.assertEqual(payload["details"]["reason"], "ssrf_blocked")
                mock_get.assert_not_called()

    @patch("src.services.system_config_service.requests.get")
    def test_discover_llm_channel_models_blocks_numeric_metadata_alias(self, mock_get) -> None:
        service = SystemConfigService(manager=Mock())

        payload = service.discover_llm_channel_models(
            name="primary",
            protocol="openai",
            base_url="http://2852039166/v1",
            api_key="sk-test-value",
        )

        self.assertFalse(payload["success"])
        self.assertEqual(payload["error_code"], "invalid_config")
        self.assertEqual(payload["details"]["reason"], "invalid_url")
        mock_get.assert_not_called()

    def test_llm_models_url_rechecks_restricted_and_valid_urls(self) -> None:
        restricted_urls = [
            "http://169.254.169.254/v1",
            "http://[::ffff:169.254.169.254]/v1",
            "http://[::ffff:100.100.100.200]/v1",
        ]
        for value in restricted_urls:
            with self.subTest(value=value):
                self.assertTrue(SystemConfigService._is_valid_llm_base_url(value))
                self.assertFalse(SystemConfigService._is_safe_base_url(value))
                with self.assertRaises(ValueError):
                    SystemConfigService._build_llm_models_url(value)

        self.assertEqual(
            SystemConfigService._build_llm_models_url(
                "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions?api-version=1#frag"
            ),
            "https://dashscope.aliyuncs.com/compatible-mode/v1/models",
        )

    def test_channel_requires_explicit_base_url_generic_slots_vs_relays(self) -> None:
        from src.config import channel_requires_explicit_base_url

        # Built-in primary/secondary slots with explicit official openai/<model> allow blank base_url.
        self.assertFalse(channel_requires_explicit_base_url("primary", "", models=["openai/gpt-4o-mini"]))
        self.assertFalse(channel_requires_explicit_base_url("primary", "openai", models=["openai/gpt-4o-mini"]))
        self.assertFalse(channel_requires_explicit_base_url("secondary", "", models=["openai/gpt-4o"]))

        # Bare models, empty model suffix, or nested relay models on primary/secondary still require explicit base_url.
        self.assertTrue(channel_requires_explicit_base_url("primary", "openai", models=["gpt-4o-mini"]))
        self.assertTrue(channel_requires_explicit_base_url("secondary", "openai", models=["gpt-4o"]))
        self.assertTrue(channel_requires_explicit_base_url("primary", "openai", models=["openai/"]))
        self.assertTrue(
            channel_requires_explicit_base_url("primary", "openai", models=["openai/anthropic/claude-sonnet"])
        )

        # Custom/relay/local/numbered slots ALWAYS require explicit base_url even with openai/ prefix.
        for relay_name in ("my_proxy", "openrouter2", "custom", "requesty2", "anspire2", "modelflare2", "local"):
            self.assertTrue(
                channel_requires_explicit_base_url(relay_name, "openai", models=["openai/gpt-4o-mini"]),
                relay_name,
            )

        # Runtime parsing honors raw_models: bare gpt-4o-mini on primary is skipped, explicit openai/gpt-4o-mini loads.
        with patch.dict(
            os.environ,
            {
                "LLM_CHANNELS": "primary",
                "LLM_PRIMARY_PROTOCOL": "openai",
                "LLM_PRIMARY_API_KEY": "sk-test",
                "LLM_PRIMARY_MODELS": "gpt-4o-mini",
            },
            clear=True,
        ):
            parsed_bare, issues_bare, _, _ = Config._parse_llm_channels_with_issues("primary")
            self.assertEqual(parsed_bare, [])
            self.assertTrue(any(i.code == "missing_base_url" for i in issues_bare))

        with patch.dict(
            os.environ,
            {
                "LLM_CHANNELS": "primary",
                "LLM_PRIMARY_API_KEY": "sk-test",
                "LLM_PRIMARY_MODELS": "openai/gpt-4o-mini",
            },
            clear=True,
        ):
            parsed_explicit, issues_explicit, _, _ = Config._parse_llm_channels_with_issues("primary")
            self.assertEqual(len(parsed_explicit), 1)
            self.assertEqual(parsed_explicit[0]["models"], ["openai/gpt-4o-mini"])
            self.assertFalse(any(i.code == "missing_base_url" for i in issues_explicit))


if __name__ == "__main__":
    unittest.main()
