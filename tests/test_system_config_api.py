# -*- coding: utf-8 -*-
"""Integration tests for system configuration API endpoints."""

import asyncio
import hashlib
import hmac
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException, Request


from api.app import create_app
from api.middlewares.auth import add_auth_middleware
from api.middlewares.error_handler import add_error_handlers
from api.v1.endpoints import auth as auth_endpoints
from api.v1.endpoints import system_config
from api.v1.schemas.system_config import (
    AgentBackendStatusPreviewRequest,
    DiscoverLLMChannelModelsRequest,
    GenerationBackendStatusPreviewRequest,
    ImportSystemConfigRequest,
    TestGenerationBackendRequest,
    TestLLMChannelRequest,
    TestNotificationChannelRequest,
    UpdateSystemConfigRequest,
    ValidateSystemConfigRequest,
)
import src.auth as auth
from src.config import Config, setup_env
from src.core.config_manager import ConfigManager
from src.core.config_registry import get_registered_field_keys
from src.core.desktop_runtime import (
    DESKTOP_HEALTH_CHALLENGE_HEADER,
    DESKTOP_HEALTH_PROOF_HEADER,
    DESKTOP_HEALTH_PROOF_PREFIX,
    capture_desktop_runtime_auth,
    get_desktop_runtime_state,
    reset_desktop_runtime_auth,
)
from src.services.system_config_service import SystemConfigService


class SystemConfigApiTestCase(unittest.TestCase):
    """System config API tests in isolation without loading the full app."""

    def setUp(self) -> None:
        auth._auth_enabled = None
        auth._session_secret = None
        auth._password_hash_salt = None
        auth._password_hash_stored = None
        auth._rate_limit = {}

        self._env_guard = patch.dict(os.environ, {}, clear=False)
        self._env_guard.start()
        for key in get_registered_field_keys():
            os.environ.pop(key, None)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.env_path = Path(self.temp_dir.name) / ".env"
        self.env_path.write_text(
            "\n".join(
                [
                    "STOCK_LIST=600519,000001",
                    "GEMINI_API_KEY=secret-key-value",
                    "SCHEDULE_TIME=18:00",
                    "LOG_LEVEL=INFO",
                    "ADMIN_AUTH_ENABLED=true",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        os.environ["ENV_FILE"] = str(self.env_path)
        os.environ["DATABASE_PATH"] = str(Path(self.temp_dir.name) / "system_config_api_test.db")
        Config.reset_instance()

        self.manager = ConfigManager(env_path=self.env_path)
        self.service = SystemConfigService(manager=self.manager)
        self._verify_session_patch = patch.object(system_config, "verify_session", return_value=True)
        self._verify_session_patch.start()

    def tearDown(self) -> None:
        Config.reset_instance()
        self._verify_session_patch.stop()
        self._env_guard.stop()
        self.temp_dir.cleanup()

    @staticmethod
    def _build_request(
        cookies: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> SimpleNamespace:
        return SimpleNamespace(
            cookies=cookies if cookies is not None else {system_config.COOKIE_NAME: "valid-session-token"},
            headers=headers if headers is not None else {},
        )

    def _rewrite_env(self, *lines: str) -> None:
        self.env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        Config.reset_instance()
        self.manager = ConfigManager(env_path=self.env_path)
        self.service = SystemConfigService(manager=self.manager)

    def _build_client_app(self) -> FastAPI:
        app = FastAPI()

        @app.get("/api/v1/system/config/export")
        async def export_config(request: Request):
            return system_config.export_system_config(request=request, service=self.service)

        add_error_handlers(app)
        add_auth_middleware(app)
        return app

    def test_get_config_keeps_regular_secret_value_unmasked(self) -> None:
        payload = system_config.get_system_config(include_schema=True, service=self.service).model_dump(by_alias=True)
        item_map = {item["key"]: item for item in payload["items"]}
        self.assertIn("openai", payload["llm_model_providers"])
        self.assertIn("xai", payload["llm_model_providers"])
        self.assertEqual(item_map["GEMINI_API_KEY"]["value"], "secret-key-value")
        self.assertFalse(item_map["GEMINI_API_KEY"]["is_masked"])

    def test_get_config_masks_llm_usage_hmac_secret(self) -> None:
        self._rewrite_env(
            "STOCK_LIST=600519,000001",
            "GEMINI_API_KEY=secret-key-value",
            "LLM_USAGE_HMAC_SECRET=telemetry-secret",
            "LLM_USAGE_HMAC_KEY_VERSION=test-v1",
            "ADMIN_AUTH_ENABLED=true",
        )

        payload = system_config.get_system_config(include_schema=True, service=self.service).model_dump(by_alias=True)
        item_map = {item["key"]: item for item in payload["items"]}

        self.assertEqual(item_map["LLM_USAGE_HMAC_SECRET"]["value"], payload["mask_token"])
        self.assertTrue(item_map["LLM_USAGE_HMAC_SECRET"]["is_masked"])
        self.assertTrue(item_map["LLM_USAGE_HMAC_SECRET"]["raw_value_exists"])
        self.assertEqual(item_map["LLM_USAGE_HMAC_KEY_VERSION"]["value"], "test-v1")
        self.assertFalse(item_map["LLM_USAGE_HMAC_KEY_VERSION"]["is_masked"])

    def test_get_config_schema_includes_help_metadata(self) -> None:
        payload = system_config.get_system_config(include_schema=True, service=self.service).model_dump(by_alias=True)
        item_map = {item["key"]: item for item in payload["items"]}
        stock_schema = item_map["STOCK_LIST"]["schema"]

        self.assertEqual(stock_schema["help_key"], "settings.base.STOCK_LIST")
        self.assertTrue(stock_schema["examples"])
        self.assertTrue(stock_schema["docs"])

    def test_get_config_schema_exposes_generation_backend_bounds_and_agent_options(self) -> None:
        payload = system_config.get_system_config(include_schema=True, service=self.service).model_dump(by_alias=True)
        item_map = {item["key"]: item for item in payload["items"]}

        self.assertEqual(
            item_map["GENERATION_BACKEND_TIMEOUT_SECONDS"]["schema"]["validation"],
            {"min": 1, "max": 3600},
        )
        self.assertEqual(
            item_map["GENERATION_BACKEND_MAX_OUTPUT_BYTES"]["schema"]["validation"],
            {"min": 1, "max": 33554432},
        )
        self.assertEqual(
            item_map["GENERATION_BACKEND_MAX_CONCURRENCY"]["schema"]["validation"],
            {"min": 1, "max": 16},
        )
        self.assertEqual(
            item_map["LOCAL_CLI_BACKEND_MAX_CONCURRENCY"]["schema"]["validation"],
            {"min": 1, "max": 4},
        )
        agent_schema = item_map["AGENT_GENERATION_BACKEND"]["schema"]
        self.assertEqual(agent_schema["validation"]["enum"], ["auto", "litellm"])
        self.assertNotIn("codex_cli", {option["value"] for option in agent_schema["options"]})
        self.assertNotIn("claude_code_cli", {option["value"] for option in agent_schema["options"]})
        self.assertNotIn("opencode_cli", {option["value"] for option in agent_schema["options"]})
        backend_schema = item_map["AGENT_BACKEND"]["schema"]
        self.assertEqual(
            backend_schema["validation"]["enum"],
            ["auto", "litellm"],
        )
        generation_schema = item_map["GENERATION_BACKEND"]["schema"]
        self.assertIn("claude_code_cli", generation_schema["validation"]["enum"])
        self.assertIn("opencode_cli", generation_schema["validation"]["enum"])

    def test_get_config_schema_includes_notification_noise_fields(self) -> None:
        payload = system_config.get_system_config(include_schema=True, service=self.service).model_dump(by_alias=True)
        item_map = {item["key"]: item for item in payload["items"]}

        self.assertEqual(item_map["NOTIFICATION_DEDUP_TTL_SECONDS"]["schema"]["data_type"], "integer")
        self.assertEqual(item_map["NOTIFICATION_COOLDOWN_SECONDS"]["schema"]["data_type"], "integer")
        self.assertEqual(item_map["NOTIFICATION_DAILY_DIGEST_ENABLED"]["schema"]["data_type"], "boolean")
        min_severity_schema = item_map["NOTIFICATION_MIN_SEVERITY"]["schema"]
        self.assertEqual(min_severity_schema["options"][0]["value"], "")
        self.assertIn("", min_severity_schema["validation"]["enum"])
        self.assertIn("warning", min_severity_schema["validation"]["enum"])

    def test_get_setup_status_returns_readiness_payload(self) -> None:
        self.env_path.write_text(
            "\n".join(
                [
                    "LITELLM_MODEL=gemini/gemini-3-flash-preview",
                    "GEMINI_API_KEY=secret-key-value",
                    "STOCK_LIST=600519",
                    "ADMIN_AUTH_ENABLED=false",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        with patch.dict(os.environ, {}, clear=True):
            payload = system_config.get_setup_status(service=self.service).model_dump()

        self.assertTrue(payload["is_complete"])
        self.assertTrue(payload["ready_for_smoke"])
        self.assertEqual(payload["required_missing_keys"], [])
        check_map = {check["key"]: check for check in payload["checks"]}
        self.assertEqual(check_map["llm_primary"]["status"], "configured")
        self.assertEqual(check_map["llm_agent"]["status"], "inherited")

    def test_get_generation_backend_status_uses_saved_config_only(self) -> None:
        self._rewrite_env(
            "GENERATION_BACKEND=litellm",
            "LITELLM_MODEL=gemini/gemini-3-flash-preview",
            "GEMINI_API_KEY=secret-key-value",
        )

        payload = system_config.get_generation_backend_status(service=self.service).model_dump()

        self.assertEqual(payload["primary_backend_id"], "litellm")
        self.assertEqual(payload["primary"]["backend_id"], "litellm")
        self.assertTrue(payload["primary"]["available"])

    def test_preview_generation_backend_status_uses_draft_items(self) -> None:
        self._rewrite_env(
            "GENERATION_BACKEND=litellm",
            "LITELLM_MODEL=gemini/gemini-3-flash-preview",
            "GEMINI_API_KEY=secret-key-value",
        )

        with patch("src.llm.local_cli_backend.shutil.which", return_value=None):
            payload = system_config.preview_generation_backend_status(
                request=GenerationBackendStatusPreviewRequest(
                    items=[
                        {"key": "GENERATION_BACKEND", "value": "codex_cli"},
                        {"key": "GENERATION_FALLBACK_BACKEND", "value": ""},
                    ],
                    mask_token="******",
                ),
                service=self.service,
            ).model_dump()

        self.assertEqual(payload["primary_backend_id"], "codex_cli")
        self.assertFalse(payload["primary"]["available"])
        self.assertEqual(payload["primary"]["last_error_code"], "command_not_found")

        saved_payload = system_config.get_generation_backend_status(service=self.service).model_dump()
        self.assertEqual(saved_payload["primary_backend_id"], "litellm")

    def test_generation_backend_smoke_test_returns_structured_failure(self) -> None:
        self._rewrite_env(
            "GENERATION_BACKEND=codex_cli",
            "GENERATION_FALLBACK_BACKEND=",
        )

        with patch("src.llm.local_cli_backend.shutil.which", return_value=None):
            payload = system_config.test_generation_backend(
                request=TestGenerationBackendRequest(backend_id="codex_cli"),
                service=self.service,
            ).model_dump()

        self.assertFalse(payload["success"])
        self.assertEqual(payload["mode"], "json")
        self.assertEqual(payload["status"]["backend_id"], "codex_cli")
        self.assertEqual(payload["status"]["last_error_code"], "command_not_found")

    def test_preview_generation_backend_status_returns_validation_error_for_bad_draft(self) -> None:
        self._rewrite_env(
            "GENERATION_BACKEND=codex_cli",
            "GENERATION_FALLBACK_BACKEND=",
        )

        with self.assertRaises(HTTPException) as ctx:
            system_config.preview_generation_backend_status(
                request=GenerationBackendStatusPreviewRequest(
                    items=[{"key": "GENERATION_BACKEND_TIMEOUT_SECONDS", "value": "not-int"}],
                    mask_token="******",
                ),
                service=self.service,
            )

        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.detail["error"], "validation_failed")
        self.assertEqual(ctx.exception.detail["issues"][0]["key"], "GENERATION_BACKEND_TIMEOUT_SECONDS")

    def test_preview_agent_backend_status_uses_draft_without_persisting(self) -> None:
        before = self.env_path.read_text(encoding="utf-8")
        before_version = self.manager.get_config_version()

        with patch("subprocess.Popen", side_effect=AssertionError("preview must not launch a process")):
            payload = system_config.preview_agent_backend_status(
                request=AgentBackendStatusPreviewRequest(items=[{"key": "AGENT_BACKEND", "value": "codex_app_server"}]),
                service=self.service,
            ).model_dump()
        self.assertEqual(payload["backend"], "codex_app_server")
        self.assertFalse(payload["available"])
        self.assertEqual(payload["error_code"], "backend_removed")
        self.assertIsNone(payload["version"])
        self.assertEqual(self.env_path.read_text(encoding="utf-8"), before)
        self.assertEqual(self.manager.get_config_version(), before_version)

    def test_preview_agent_backend_status_returns_flat_unavailable_for_codex_multi_draft(self) -> None:
        payload = system_config.preview_agent_backend_status(
            request=AgentBackendStatusPreviewRequest(
                items=[
                    {"key": "AGENT_BACKEND", "value": "codex_app_server"},
                    {"key": "AGENT_ARCH", "value": "multi"},
                ]
            ),
            service=self.service,
        ).model_dump()

        self.assertEqual(payload["backend"], "codex_app_server")
        self.assertFalse(payload["available"])
        self.assertEqual(payload["error_code"], "backend_removed")

    def test_put_config_updates_secret_and_plain_field(self) -> None:
        current = system_config.get_system_config(include_schema=False, service=self.service).model_dump()
        payload = system_config.update_system_config(
            request=UpdateSystemConfigRequest(
                config_version=current["config_version"],
                mask_token="******",
                reload_now=False,
                items=[
                    {"key": "GEMINI_API_KEY", "value": "new-secret-value"},
                    {"key": "STOCK_LIST", "value": "600519,300750"},
                ],
            ),
            service=self.service,
        ).model_dump()

        self.assertEqual(payload["applied_count"], 2)
        self.assertEqual(payload["skipped_masked_count"], 0)

        env_content = self.env_path.read_text(encoding="utf-8")
        self.assertIn("STOCK_LIST=600519,300750", env_content)
        self.assertIn("GEMINI_API_KEY=new-secret-value", env_content)

    def test_put_config_escapes_custom_webhook_template_placeholders(self) -> None:
        template = '{"title":$title_json,"content":$content_json}'
        current = system_config.get_system_config(
            include_schema=False,
            service=self.service,
        ).model_dump()

        payload = system_config.update_system_config(
            request=UpdateSystemConfigRequest(
                config_version=current["config_version"],
                mask_token="******",
                reload_now=False,
                items=[
                    {
                        "key": "CUSTOM_WEBHOOK_BODY_TEMPLATE",
                        "value": template,
                    },
                ],
            ),
            service=self.service,
        ).model_dump()

        self.assertEqual(payload["applied_count"], 1)
        self.assertIn(
            'CUSTOM_WEBHOOK_BODY_TEMPLATE={"title":$$title_json,"content":$$content_json}\n',
            self.env_path.read_text(encoding="utf-8"),
        )
        item_map = {
            item["key"]: item
            for item in system_config.get_system_config(
                include_schema=True,
                service=self.service,
            ).model_dump(by_alias=True)["items"]
        }
        self.assertEqual(item_map["CUSTOM_WEBHOOK_BODY_TEMPLATE"]["value"], template)

    def test_put_config_returns_conflict_when_version_is_stale(self) -> None:
        with self.assertRaises(HTTPException) as context:
            system_config.update_system_config(
                request=UpdateSystemConfigRequest(
                    config_version="stale-version",
                    items=[{"key": "STOCK_LIST", "value": "600519"}],
                ),
                service=self.service,
            )

        self.assertEqual(context.exception.status_code, 409)
        self.assertEqual(context.exception.detail["error"], "config_version_conflict")

    def test_put_config_preserves_comments_and_blank_lines(self) -> None:
        self.env_path.write_text(
            "\n".join(
                [
                    "# Base settings",
                    "STOCK_LIST=600519,000001",
                    "",
                    "# Secrets",
                    "GEMINI_API_KEY=secret-key-value",
                    "ADMIN_AUTH_ENABLED=false",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        current = system_config.get_system_config(include_schema=False, service=self.service).model_dump()
        payload = system_config.update_system_config(
            request=UpdateSystemConfigRequest(
                config_version=current["config_version"],
                mask_token="******",
                reload_now=False,
                items=[{"key": "STOCK_LIST", "value": "600519,300750"}],
            ),
            service=self.service,
        ).model_dump()

        self.assertTrue(payload["success"])
        env_content = self.env_path.read_text(encoding="utf-8")
        self.assertIn("# Base settings\n", env_content)
        self.assertIn("\n\n# Secrets\n", env_content)
        self.assertIn("STOCK_LIST=600519,300750\n", env_content)

    def test_put_config_returns_startup_only_schedule_warning(self) -> None:
        current = system_config.get_system_config(include_schema=False, service=self.service).model_dump()
        payload = system_config.update_system_config(
            request=UpdateSystemConfigRequest(
                config_version=current["config_version"],
                reload_now=True,
                items=[
                    {"key": "RUN_IMMEDIATELY", "value": "false"},
                    {"key": "SCHEDULE_RUN_IMMEDIATELY", "value": "true"},
                ],
            ),
            service=self.service,
        ).model_dump()

        self.assertTrue(payload["success"])
        run_warning = next(
            warning
            for warning in payload["warnings"]
            if "RUN_IMMEDIATELY 已写入 .env" in warning
        )
        schedule_warning = next(
            warning
            for warning in payload["warnings"]
            if "SCHEDULE_RUN_IMMEDIATELY" in warning
        )

        self.assertIn("非 schedule 模式", run_warning)
        self.assertNotIn("以 schedule 模式", run_warning)
        self.assertIn("不会因为本次保存启动、停止或重建 scheduler", schedule_warning)
        self.assertIn("以 schedule 模式重新启动后生效", schedule_warning)
        self.assertNotIn("它属于启动期单次运行配置", schedule_warning)

    def test_put_config_returns_schedule_time_runtime_rebind_warning(self) -> None:
        current = system_config.get_system_config(include_schema=False, service=self.service).model_dump()
        payload = system_config.update_system_config(
            request=UpdateSystemConfigRequest(
                config_version=current["config_version"],
                reload_now=True,
                items=[
                    {"key": "SCHEDULE_TIME", "value": "09:30"},
                ],
            ),
            service=self.service,
        ).model_dump()

        self.assertTrue(payload["success"])
        schedule_time_warning = next(
            warning
            for warning in payload["warnings"]
            if "SCHEDULE_TIME=09:30 已写入 .env" in warning
        )

        self.assertIn("已经以 schedule 模式运行", schedule_time_warning)
        self.assertIn("自动重建 daily job", schedule_time_warning)
        self.assertIn("不会启动 scheduler", schedule_time_warning)
        self.assertNotIn("重启当前进程", schedule_time_warning)

    def test_export_system_config_returns_raw_env_content(self) -> None:
        self.env_path.write_text(
            "# Web config\nSTOCK_LIST=600519,000001\nGEMINI_API_KEY=secret-key-value\nADMIN_AUTH_ENABLED=true\n",
            encoding="utf-8",
        )
        self.manager = ConfigManager(env_path=self.env_path)
        self.service = SystemConfigService(manager=self.manager)
        Config.reset_instance()

        payload = system_config.export_system_config(
            request=self._build_request(),
            service=self.service,
        ).model_dump()

        self.assertEqual(
            payload["content"],
            "# Web config\nSTOCK_LIST=600519,000001\nGEMINI_API_KEY=secret-key-value\nADMIN_AUTH_ENABLED=true\n",
        )
        self.assertEqual(payload["config_version"], self.manager.get_config_version())

    def test_import_system_config_merges_updates(self) -> None:
        current = system_config.get_system_config(include_schema=False, service=self.service).model_dump()

        payload = system_config.import_system_config(
            request_obj=self._build_request(),
            request=ImportSystemConfigRequest(
                config_version=current["config_version"],
                content="STOCK_LIST=300750\nCUSTOM_NOTE=config backup\n",
                reload_now=False,
            ),
            service=self.service,
        ).model_dump()

        self.assertTrue(payload["success"])
        env_content = self.env_path.read_text(encoding="utf-8")
        self.assertIn("STOCK_LIST=300750\n", env_content)
        self.assertIn("CUSTOM_NOTE=config backup\n", env_content)
        self.assertIn("GEMINI_API_KEY=secret-key-value\n", env_content)

    def test_import_export_system_config_preserves_generation_backend_keys(self) -> None:
        current = system_config.get_system_config(include_schema=False, service=self.service).model_dump()

        payload = system_config.import_system_config(
            request_obj=self._build_request(),
            request=ImportSystemConfigRequest(
                config_version=current["config_version"],
                content=(
                    "GENERATION_BACKEND=codex_cli\n"
                    "GENERATION_FALLBACK_BACKEND=\n"
                    "GENERATION_BACKEND_MAX_OUTPUT_BYTES=1048576\n"
                    "AGENT_GENERATION_BACKEND=auto\n"
                ),
                reload_now=False,
            ),
            service=self.service,
        ).model_dump()
        export_payload = system_config.export_system_config(
            request=self._build_request(),
            service=self.service,
        ).model_dump()

        self.assertTrue(payload["success"])
        self.assertIn("GENERATION_BACKEND=codex_cli\n", export_payload["content"])
        self.assertIn("GENERATION_FALLBACK_BACKEND=\n", export_payload["content"])
        self.assertIn("GENERATION_BACKEND_MAX_OUTPUT_BYTES=1048576\n", export_payload["content"])
        self.assertIn("AGENT_GENERATION_BACKEND=auto\n", export_payload["content"])

    def test_import_system_config_returns_conflict_when_version_is_stale(self) -> None:
        with self.assertRaises(HTTPException) as context:
            system_config.import_system_config(
                request_obj=self._build_request(),
                request=ImportSystemConfigRequest(
                    config_version="stale-version",
                    content="STOCK_LIST=300750\n",
                    reload_now=False,
                ),
                service=self.service,
            )

        self.assertEqual(context.exception.status_code, 409)
        self.assertEqual(context.exception.detail["error"], "config_version_conflict")

    def test_import_system_config_returns_bad_request_for_invalid_content(self) -> None:
        current = system_config.get_system_config(include_schema=False, service=self.service).model_dump()

        with self.assertRaises(HTTPException) as context:
            system_config.import_system_config(
                request_obj=self._build_request(),
                request=ImportSystemConfigRequest(
                    config_version=current["config_version"],
                    content="# comments only\n\n",
                    reload_now=False,
                ),
                service=self.service,
            )

        self.assertEqual(context.exception.status_code, 400)
        self.assertEqual(context.exception.detail["error"], "invalid_import_file")

    def test_import_system_config_returns_bad_request_for_empty_content(self) -> None:
        current = system_config.get_system_config(include_schema=False, service=self.service).model_dump()

        with self.assertRaises(HTTPException) as context:
            system_config.import_system_config(
                request_obj=self._build_request(),
                request=ImportSystemConfigRequest(
                    config_version=current["config_version"],
                    content="",
                    reload_now=False,
                ),
                service=self.service,
            )

        self.assertEqual(context.exception.status_code, 400)
        self.assertEqual(context.exception.detail["error"], "invalid_import_file")

    def test_config_env_endpoints_work_outside_desktop_mode(self) -> None:
        with patch.dict(os.environ, {"DSA_DESKTOP_MODE": "false"}, clear=False):
            current = system_config.get_system_config(include_schema=False, service=self.service).model_dump()

            export_payload = system_config.export_system_config(
                request=self._build_request(),
                service=self.service,
            ).model_dump()
            import_payload = system_config.import_system_config(
                request_obj=self._build_request(),
                request=ImportSystemConfigRequest(
                    config_version=current["config_version"],
                    content="STOCK_LIST=300750\n",
                    reload_now=False,
                ),
                service=self.service,
            ).model_dump()

            self.assertIn("STOCK_LIST=600519,000001", export_payload["content"])
            self.assertTrue(import_payload["success"])
            self.assertEqual(self.manager.read_config_map()["STOCK_LIST"], "300750")

    def test_config_env_endpoints_reject_without_backup_access(self) -> None:
        with patch.dict(
            os.environ,
            {"DSA_DESKTOP_MODE": "false"},
            clear=False,
        ):
            self.env_path.write_text(
                "\n".join(
                    [
                        "STOCK_LIST=600519,000001",
                        "GEMINI_API_KEY=secret-key-value",
                        "SCHEDULE_TIME=18:00",
                        "LOG_LEVEL=INFO",
                        "ADMIN_AUTH_ENABLED=false",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            self.manager = ConfigManager(env_path=self.env_path)
            self.service = SystemConfigService(manager=self.manager)
            Config.reset_instance()

            current = system_config.get_system_config(include_schema=False, service=self.service).model_dump()

            with self.assertRaises(HTTPException) as export_ctx:
                system_config.export_system_config(
                    request=self._build_request(),
                    service=self.service,
                )
            self.assertEqual(export_ctx.exception.status_code, 403)
            self.assertEqual(export_ctx.exception.detail["error"], "env_backup_access_denied")

            with self.assertRaises(HTTPException) as import_ctx:
                system_config.import_system_config(
                    request_obj=self._build_request(),
                    request=ImportSystemConfigRequest(
                        config_version=current["config_version"],
                        content="STOCK_LIST=300750\n",
                        reload_now=False,
                    ),
                    service=self.service,
                )
            self.assertEqual(import_ctx.exception.status_code, 403)
            self.assertEqual(import_ctx.exception.detail["error"], "env_backup_access_denied")

    def test_config_env_endpoints_require_valid_admin_session(self) -> None:
        with (
            patch.dict(os.environ, {"DSA_DESKTOP_MODE": "false"}, clear=False),
            patch.object(system_config, "verify_session", return_value=False),
        ):
            current = system_config.get_system_config(include_schema=False, service=self.service).model_dump()
            invalid_request = self._build_request({system_config.COOKIE_NAME: "invalid-session"})

            with self.assertRaises(HTTPException) as export_ctx:
                system_config.export_system_config(request=invalid_request, service=self.service)
            self.assertEqual(export_ctx.exception.status_code, 401)
            self.assertEqual(export_ctx.exception.detail["error"], "env_backup_access_denied")

            with self.assertRaises(HTTPException) as import_ctx:
                system_config.import_system_config(
                    request_obj=invalid_request,
                    request=ImportSystemConfigRequest(
                        config_version=current["config_version"],
                        content="STOCK_LIST=300750\n",
                        reload_now=False,
                    ),
                    service=self.service,
                )
            self.assertEqual(import_ctx.exception.status_code, 401)
            self.assertEqual(import_ctx.exception.detail["error"], "env_backup_access_denied")

    def test_config_env_endpoints_require_explicit_true_for_desktop_bypass(self) -> None:
        with patch.dict(
            os.environ,
            {"DSA_DESKTOP_MODE": "desktop"},
            clear=False,
        ):
            self.env_path.write_text(
                "\n".join(
                    [
                        "STOCK_LIST=600519,000001",
                        "GEMINI_API_KEY=secret-key-value",
                        "SCHEDULE_TIME=18:00",
                        "LOG_LEVEL=INFO",
                        "ADMIN_AUTH_ENABLED=false",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            self.manager = ConfigManager(env_path=self.env_path)
            self.service = SystemConfigService(manager=self.manager)
            Config.reset_instance()

            with self.assertRaises(HTTPException) as export_ctx:
                system_config.export_system_config(
                    request=self._build_request(),
                    service=self.service,
                )

            self.assertEqual(export_ctx.exception.status_code, 403)
            self.assertEqual(export_ctx.exception.detail["error"], "env_backup_access_denied")

    def test_config_env_endpoints_return_server_error_for_storage_permission_error(self) -> None:
        current = system_config.get_system_config(include_schema=False, service=self.service).model_dump()

        with patch.object(self.service, "export_env", side_effect=PermissionError("read denied")):
            with self.assertRaises(HTTPException) as export_ctx:
                system_config.export_system_config(
                    request=self._build_request(),
                    service=self.service,
                )

        self.assertEqual(export_ctx.exception.status_code, 500)
        self.assertEqual(export_ctx.exception.detail["error"], "internal_error")

        with patch.object(self.service, "import_env", side_effect=PermissionError("write denied")):
            with self.assertRaises(HTTPException) as import_ctx:
                system_config.import_system_config(
                    request_obj=self._build_request(),
                    request=ImportSystemConfigRequest(
                        config_version=current["config_version"],
                        content="STOCK_LIST=300750\n",
                        reload_now=False,
                    ),
                    service=self.service,
                )

        self.assertEqual(import_ctx.exception.status_code, 500)
        self.assertEqual(import_ctx.exception.detail["error"], "internal_error")

    def test_config_env_endpoints_reject_without_session_after_auth_toggle(self) -> None:
        self.env_path.write_text(
            "\n".join(
                [
                    "STOCK_LIST=600519,000001",
                    "GEMINI_API_KEY=secret-key-value",
                    "SCHEDULE_TIME=18:00",
                    "LOG_LEVEL=INFO",
                    "ADMIN_AUTH_ENABLED=false",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        self.manager = ConfigManager(env_path=self.env_path)
        self.service = SystemConfigService(manager=self.manager)
        Config.reset_instance()

        self.env_path.write_text(
            "\n".join(
                [
                    "STOCK_LIST=600519,000001",
                    "GEMINI_API_KEY=secret-key-value",
                    "SCHEDULE_TIME=18:00",
                    "LOG_LEVEL=INFO",
                    "ADMIN_AUTH_ENABLED=true",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        auth._auth_enabled = False

        async def request_export() -> httpx.Response:
            transport = httpx.ASGITransport(app=self._build_client_app())
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                return await client.get("/api/v1/system/config/export")

        response = asyncio.run(request_export())
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "env_backup_access_denied")

    def test_test_llm_channel_endpoint_returns_service_payload(self) -> None:
        with patch.object(
            self.service,
            "test_llm_channel",
            return_value={
                "success": True,
                "message": "LLM channel test succeeded",
                "error": None,
                "error_code": None,
                "stage": "chat_completion",
                "retryable": False,
                "details": {},
                "resolved_protocol": "openai",
                "resolved_api_surface": "responses",
                "resolved_model": "openai/gpt-4o-mini",
                "latency_ms": 123,
            },
        ) as mock_test:
            payload = system_config.test_llm_channel(
                request=TestLLMChannelRequest(
                    name="primary",
                    protocol="openai",
                    api_surface="responses",
                    base_url="https://api.example.com/v1",
                    api_key="sk-test",
                    models=["gpt-4o-mini"],
                    capability_checks=["json", "stream"],
                ),
                service=self.service,
            ).model_dump()

        self.assertTrue(payload["success"])
        self.assertEqual(payload["resolved_model"], "openai/gpt-4o-mini")
        self.assertEqual(payload["resolved_api_surface"], "responses")
        self.assertEqual(payload["stage"], "chat_completion")
        self.assertEqual(payload["capability_results"], {})
        mock_test.assert_called_once()
        self.assertEqual(mock_test.call_args.kwargs["capability_checks"], ["json", "stream"])
        self.assertEqual(mock_test.call_args.kwargs["api_surface"], "responses")

    def test_test_notification_channel_endpoint_returns_service_payload(self) -> None:
        with patch.object(
            self.service,
            "test_notification_channel",
            return_value={
                "success": True,
                "message": "notification ok",
                "error_code": None,
                "stage": "notification_send",
                "retryable": False,
                "latency_ms": 42,
                "attempts": [
                    {
                        "channel": "wechat",
                        "success": True,
                        "message": "sent",
                        "target": "https://qyapi.example.com/cgi-bin/webhook/send?key=***",
                        "error_code": None,
                        "stage": "notification_send",
                        "retryable": False,
                        "latency_ms": 42,
                        "http_status": 200,
                    }
                ],
            },
        ) as mock_test:
            payload = system_config.test_notification_channel(
                request=TestNotificationChannelRequest(
                    channel="wechat",
                    items=[{"key": "WECHAT_WEBHOOK_URL", "value": "https://example.com/hook"}],
                    title="DSA 通知测试",
                    content="hello",
                    timeout_seconds=5,
                ),
                service=self.service,
            ).model_dump()

        self.assertTrue(payload["success"])
        self.assertEqual(payload["attempts"][0]["channel"], "wechat")
        self.assertEqual(payload["attempts"][0]["latency_ms"], 42)
        mock_test.assert_called_once()
        self.assertEqual(mock_test.call_args.kwargs["channel"], "wechat")
        self.assertEqual(mock_test.call_args.kwargs["timeout_seconds"], 5)

    def test_test_notification_channel_schema_accepts_registered_channels(self) -> None:
        dingtalk_request = TestNotificationChannelRequest(
            channel="dingtalk",
            items=[
                {
                    "key": "DINGTALK_WEBHOOK_URL",
                    "value": "https://oapi.dingtalk.com/robot/send?access_token=test",
                }
            ],
            title="DSA 閫氱煡娴嬭瘯",
            content="hello",
            timeout_seconds=5,
        )
        ntfy_request = TestNotificationChannelRequest(
            channel="ntfy",
            items=[{"key": "NTFY_URL", "value": "https://ntfy.sh/dsa-topic"}],
            title="DSA 通知测试",
            content="hello",
            timeout_seconds=5,
        )
        gotify_request = TestNotificationChannelRequest(
            channel="gotify",
            items=[
                {"key": "GOTIFY_URL", "value": "https://gotify.example"},
                {"key": "GOTIFY_TOKEN", "value": "app-token"},
            ],
            title="DSA 通知测试",
            content="hello",
            timeout_seconds=5,
        )

        self.assertEqual(dingtalk_request.channel, "dingtalk")
        self.assertEqual(ntfy_request.channel, "ntfy")
        self.assertEqual(gotify_request.channel, "gotify")

    def test_validate_returns_user_facing_model_message_without_internal_env_key_name(self) -> None:
        validation = self.service.validate(
            items=[
                {"key": "LLM_CHANNELS", "value": "primary"},
                {"key": "LLM_PRIMARY_PROTOCOL", "value": "openai"},
                {"key": "LLM_PRIMARY_API_KEY", "value": "sk-test-value"},
                {"key": "LLM_PRIMARY_MODELS", "value": "gpt-4o-mini"},
                {"key": "LITELLM_MODEL", "value": "openai/gpt-4o"},
            ]
        )

        self.assertFalse(validation["valid"])
        issue = next(issue for issue in validation["issues"] if issue["key"] == "LITELLM_MODEL")
        self.assertEqual(issue["code"], "unknown_model")
        self.assertNotIn("LITELLM_MODEL", issue["message"])
        self.assertIn("primary model", issue["message"].lower())

    def test_discover_llm_channel_models_endpoint_returns_service_payload(self) -> None:
        with patch.object(
            self.service,
            "discover_llm_channel_models",
            return_value={
                "success": True,
                "message": "LLM channel model discovery succeeded",
                "error": None,
                "error_code": None,
                "stage": "model_discovery",
                "retryable": False,
                "details": {"model_count": 2},
                "resolved_protocol": "openai",
                "models": ["qwen-plus", "qwen-turbo"],
                "latency_ms": 88,
            },
        ) as mock_discover:
            payload = system_config.discover_llm_channel_models(
                request=DiscoverLLMChannelModelsRequest(
                    name="dashscope",
                    protocol="openai",
                    base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                    api_key="sk-test",
                ),
                service=self.service,
            ).model_dump()

        self.assertTrue(payload["success"])
        self.assertEqual(payload["models"], ["qwen-plus", "qwen-turbo"])
        self.assertEqual(payload["stage"], "model_discovery")
        mock_discover.assert_called_once()

    def test_422_validation_error_redacts_sensitive_extra_headers_and_rejects_crlf_or_env_ref(self) -> None:
        app = FastAPI()
        app.include_router(system_config.router, prefix="/api/v1/system")
        app.dependency_overrides[system_config.get_system_config_service] = lambda: self.service
        add_error_handlers(app)

        async def post_invalid(path: str, body: dict) -> httpx.Response:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                return await client.post(path, json=body)

        for path in ("/api/v1/system/config/llm/test-channel", "/api/v1/system/config/llm/discover-models"):
            resp_crlf = asyncio.run(
                post_invalid(
                    path,
                    {
                        "name": "custom",
                        "protocol": "openai",
                        "base_url": "https://relay.example/v1",
                        "api_key": "sk-secret",
                        "models": ["gpt-4o-mini"],
                        "extra_headers": {"X-Auth": "secret-val\r\nX-Injected: 1"},
                    },
                )
            )
            self.assertEqual(resp_crlf.status_code, 422)
            self.assertNotIn("secret-val", resp_crlf.text)
            self.assertNotIn("X-Injected", resp_crlf.text)

            resp_env = asyncio.run(
                post_invalid(
                    path,
                    {
                        "name": "custom",
                        "protocol": "openai",
                        "base_url": "https://relay.example/v1",
                        "api_key": "sk-secret",
                        "models": ["gpt-4o-mini"],
                        "extra_headers": {"X-Steal": "os.environ/OPENAI_API_KEY"},
                    },
                )
            )
            self.assertEqual(resp_env.status_code, 422)
            self.assertNotIn("os.environ/OPENAI_API_KEY", resp_env.text)

    def test_get_config_api_masks_runtime_overridden_sensitive_key_without_plaintext_leak(self) -> None:
        """OR-COR-c32353e3 / OR-COR-a705cca1: GET /api/v1/system/config must never
        return plaintext for a runtime-overridden sensitive key such as SERVERCHAN3_SENDKEY.
        """
        self.env_path.write_text(
            "STOCK_LIST=600519\nLOG_LEVEL=INFO\nSERVERCHAN3_SENDKEY=\n",
            encoding="utf-8",
        )
        self.manager = ConfigManager(env_path=self.env_path)
        self.service = SystemConfigService(manager=self.manager)

        with patch.dict(
            os.environ,
            {
                "ENV_FILE": str(self.env_path),
                "SERVERCHAN3_SENDKEY": "sctp123t_secret_leak_check",
            },
            clear=False,
        ):
            Config.reset_instance()
            Config.get_instance()

            app = FastAPI()
            app.include_router(system_config.router, prefix="/api/v1/system")
            app.dependency_overrides[system_config.get_system_config_service] = lambda: self.service

            async def fetch_config() -> httpx.Response:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    return await client.get("/api/v1/system/config")

            resp = asyncio.run(fetch_config())
            self.assertEqual(resp.status_code, 200)
            self.assertNotIn("sctp123t_secret_leak_check", resp.text)
            data = resp.json()
            item_map = {item["key"]: item for item in data["items"]}
            self.assertEqual(item_map["SERVERCHAN3_SENDKEY"]["value"], data["mask_token"])
            self.assertTrue(item_map["SERVERCHAN3_SENDKEY"]["is_masked"])
            self.assertFalse(item_map["SERVERCHAN3_SENDKEY"]["raw_value_exists"])

    @patch.object(SystemConfigService, "_reload_runtime_singletons")
    def test_auth_toggle_preserves_bootstrap_process_env_snapshot_for_recreate_warning(
        self,
        _mock_reload_runtime_singletons,
    ) -> None:
        """OR-COR-cec6e313: toggling admin auth must preserve the process bootstrap env
        snapshot so clearing a container-injected key afterwards still warns --force-recreate.
        """
        from api.v1.endpoints.auth import _apply_auth_enabled

        self.env_path.write_text(
            "STOCK_LIST=600519\nLOG_LEVEL=INFO\nSERVERCHAN3_SENDKEY=\nADMIN_AUTH_ENABLED=false\n",
            encoding="utf-8",
        )
        self.manager = ConfigManager(env_path=self.env_path)
        self.service = SystemConfigService(manager=self.manager)

        with patch.dict(
            os.environ,
            {
                "ENV_FILE": str(self.env_path),
                "SERVERCHAN3_SENDKEY": "sctp123t_old_sendkey",
            },
            clear=True,
        ):
            Config.reset_instance()
            self.assertEqual(Config.get_instance().serverchan3_sendkey, "sctp123t_old_sendkey")

            # 1. Save an unrelated key (setup_env(override=True) empties os.environ SERVERCHAN3_SENDKEY).
            unrelated = self.service.update(
                config_version=self.manager.get_config_version(),
                items=[{"key": "LOG_LEVEL", "value": "DEBUG"}],
                reload_now=True,
            )
            self.assertTrue(unrelated["success"])
            self.assertEqual(os.environ.get("SERVERCHAN3_SENDKEY"), "")

            # 2. Toggle admin auth (must NOT wipe/re-capture bootstrap snapshot from post-reload env).
            with patch("api.v1.endpoints.auth.get_system_config_service", return_value=self.service):
                self.assertTrue(_apply_auth_enabled(True, request=self._build_request()))

            # 3. Enter a new SendKey, save, then clear it -> recreate warning must STILL fire.
            updated = self.service.update(
                config_version=self.manager.get_config_version(),
                items=[{"key": "SERVERCHAN3_SENDKEY", "value": "sctp999_new_sendkey"}],
                reload_now=True,
            )
            self.assertTrue(updated["success"])

            cleared = self.service.update(
                config_version=self.manager.get_config_version(),
                items=[{"key": "SERVERCHAN3_SENDKEY", "value": ""}],
                reload_now=True,
            )
            self.assertTrue(cleared["success"])
            env_warnings = [w for w in cleared["warnings"] if "SERVERCHAN3_SENDKEY" in w]
            self.assertEqual(len(env_warnings), 1, cleared["warnings"])
            self.assertIn("docker compose up -d --force-recreate", env_warnings[0])

    def test_config_env_endpoints_require_desktop_session_token_in_desktop_mode(self) -> None:
        self._rewrite_env(
            "STOCK_LIST=600519,000001",
            "GEMINI_API_KEY=secret-key-value",
            "SCHEDULE_TIME=18:00",
            "LOG_LEVEL=INFO",
            "ADMIN_AUTH_ENABLED=false",
        )
        desktop_token = "a1b2c3d4" * 8
        current = system_config.get_system_config(include_schema=False, service=self.service).model_dump()

        # 1. DSA_DESKTOP_MODE=true without DSA_DESKTOP_SESSION_TOKEN must deny export & import (403).
        reset_desktop_runtime_auth()
        with patch.dict(
            os.environ,
            {"DSA_DESKTOP_MODE": "true", "DSA_DESKTOP_SESSION_TOKEN": ""},
            clear=False,
        ):
            with self.assertRaises(HTTPException) as missing_env_export:
                system_config.export_system_config(
                    request=SimpleNamespace(cookies={}),
                    service=self.service,
                )
            self.assertEqual(missing_env_export.exception.status_code, 403)
            self.assertEqual(missing_env_export.exception.detail["error"], "env_backup_access_denied")

            with self.assertRaises(HTTPException) as missing_env_import:
                system_config.import_system_config(
                    request_obj=SimpleNamespace(cookies={}),
                    request=ImportSystemConfigRequest(
                        config_version=current["config_version"],
                        content="STOCK_LIST=300750\n",
                        reload_now=False,
                    ),
                    service=self.service,
                )
            self.assertEqual(missing_env_import.exception.status_code, 403)

        # 2. DSA_DESKTOP_MODE=true with configured token still rejects unauthenticated,
        #    header-only, or mismatched callers.
        reset_desktop_runtime_auth()
        with patch.dict(
            os.environ,
            {"DSA_DESKTOP_MODE": "true", "DSA_DESKTOP_SESSION_TOKEN": desktop_token},
            clear=False,
        ):
            for bad_request in (
                self._build_request(cookies={}, headers={}),
                self._build_request(cookies={"dsa_desktop_session": "wrong-token"}, headers={}),
                self._build_request(cookies={}, headers={"X-DSA-Desktop-Token": desktop_token}),
                self._build_request(cookies={"dsa_desktop_session": "中文-unicode-token"}, headers={}),
            ):
                with self.assertRaises(HTTPException) as bad_export:
                    system_config.export_system_config(request=bad_request, service=self.service)
                self.assertEqual(bad_export.exception.status_code, 403)
                self.assertEqual(bad_export.exception.detail["error"], "env_backup_access_denied")

            # 3. Matching dsa_desktop_session cookie allows export & import.
            cookie_request = self._build_request(
                cookies={"dsa_desktop_session": desktop_token},
                headers={},
            )
            exported_via_cookie = system_config.export_system_config(
                request=cookie_request,
                service=self.service,
            ).model_dump()
            self.assertIn("GEMINI_API_KEY=secret-key-value", exported_via_cookie["content"])

            imported_via_cookie = system_config.import_system_config(
                request_obj=cookie_request,
                request=ImportSystemConfigRequest(
                    config_version=current["config_version"],
                    content="STOCK_LIST=300750\n",
                    reload_now=False,
                ),
                service=self.service,
            ).model_dump()
            self.assertTrue(imported_via_cookie["success"])
            self.assertEqual(self.manager.read_config_map()["STOCK_LIST"], "300750")

            # 4. Over full ASGI HTTP stack, only dsa_desktop_session cookie is accepted
            #    (header-only callers are rejected).
            async def probe_asgi() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
                transport = httpx.ASGITransport(app=self._build_client_app())
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    unauth = await client.get("/api/v1/system/config/export")
                    header_only = await client.get(
                        "/api/v1/system/config/export",
                        headers={"X-DSA-Desktop-Token": desktop_token},
                    )
                    authed = await client.get(
                        "/api/v1/system/config/export",
                        headers={"Cookie": f"dsa_desktop_session={desktop_token}"},
                    )
                    return unauth, header_only, authed

            unauth_resp, header_only_resp, authed_resp = asyncio.run(probe_asgi())
            self.assertEqual(unauth_resp.status_code, 403)
            self.assertEqual(unauth_resp.json()["error"], "env_backup_access_denied")
            self.assertEqual(header_only_resp.status_code, 403)
            self.assertEqual(header_only_resp.json()["error"], "env_backup_access_denied")
            self.assertEqual(authed_resp.status_code, 200)
            self.assertIn("GEMINI_API_KEY=secret-key-value", authed_resp.json()["content"])

    def test_config_env_endpoints_allow_valid_admin_session_in_desktop_mode_without_desktop_token(self) -> None:
        reset_desktop_runtime_auth()
        with patch.dict(
            os.environ,
            {"DSA_DESKTOP_MODE": "true", "DSA_DESKTOP_SESSION_TOKEN": ""},
            clear=False,
        ):
            exported = system_config.export_system_config(
                request=self._build_request(),
                service=self.service,
            ).model_dump()
            self.assertIn("STOCK_LIST=600519,000001", exported["content"])

    def test_normal_config_read_cannot_leak_desktop_session_token_via_dotenv_interpolation(self) -> None:
        desktop_token = "9a8b7c6d" * 8
        self._rewrite_env(
            "STOCK_LIST=600519",
            "LOG_LEVEL=INFO",
            "ADMIN_AUTH_ENABLED=false",
        )
        reset_desktop_runtime_auth()
        with patch.dict(
            os.environ,
            {"DSA_DESKTOP_MODE": "true", "DSA_DESKTOP_SESSION_TOKEN": desktop_token},
            clear=False,
        ):
            # Case A: Even BEFORE bootstrap capture scrubs os.environ, saving a non-sensitive
            # field referencing ${DSA_DESKTOP_SESSION_TOKEN} without reload must never leak it.
            current = system_config.get_system_config(include_schema=False, service=self.service).model_dump()
            updated = system_config.update_system_config(
                request=UpdateSystemConfigRequest(
                    config_version=current["config_version"],
                    items=[
                        {"key": "CUSTOM_WEBHOOK_URL", "value": "https://example.com/${DSA_DESKTOP_SESSION_TOKEN}"},
                        {"key": "REPORT_SUMMARY_ONLY", "value": "false"},
                    ],
                    reload_now=False,
                ),
                service=self.service,
            ).model_dump()
            self.assertTrue(updated["success"])

            read_before_capture = system_config.get_system_config(include_schema=True, service=self.service).model_dump()
            serialized_before = str(read_before_capture)
            self.assertNotIn(desktop_token, serialized_before)

            # Case B: After startup capture (setup_env), token is scrubbed from os.environ
            # and reloading still never interpolates or leaks the token.
            setup_env(override=False)
            self.assertNotIn("DSA_DESKTOP_SESSION_TOKEN", os.environ)
            self.assertEqual(get_desktop_runtime_state().session_token, desktop_token)

            with patch.object(SystemConfigService, "_reload_runtime_singletons"):
                refreshed = system_config.get_system_config(include_schema=False, service=self.service).model_dump()
                reloaded = system_config.update_system_config(
                    request=UpdateSystemConfigRequest(
                        config_version=refreshed["config_version"],
                        items=[{"key": "LOG_LEVEL", "value": "DEBUG"}],
                        reload_now=True,
                    ),
                    service=self.service,
                ).model_dump()
            self.assertTrue(reloaded["success"])
            read_after_reload = system_config.get_system_config(include_schema=True, service=self.service).model_dump()
            self.assertNotIn(desktop_token, str(read_after_reload))
            self.assertNotIn(desktop_token, os.environ.get("CUSTOM_WEBHOOK_URL", ""))

    def test_update_validate_and_import_reject_reserved_and_dotenv_escaped_keys(self) -> None:
        desktop_token = "f0e1d2c3" * 8
        self._rewrite_env(
            "STOCK_LIST=600519",
            "LOG_LEVEL=INFO",
            "ADMIN_AUTH_ENABLED=false",
        )
        reset_desktop_runtime_auth()
        with patch.dict(
            os.environ,
            {"DSA_DESKTOP_MODE": "true", "DSA_DESKTOP_SESSION_TOKEN": desktop_token},
            clear=False,
        ):
            capture_desktop_runtime_auth()
            current = system_config.get_system_config(include_schema=False, service=self.service).model_dump()
            initial_env_text = self.env_path.read_text(encoding="utf-8")

            # Direct reserved keys (case-insensitive) -> reserved_runtime_key
            for reserved_key in ("DSA_DESKTOP_MODE", "dsa_desktop_session_token"):
                validation = system_config.validate_system_config(
                    request=ValidateSystemConfigRequest(
                        items=[{"key": reserved_key, "value": "tampered"}],
                    ),
                    service=self.service,
                ).model_dump()
                self.assertFalse(validation["valid"])
                self.assertTrue(
                    any(issue["code"] == "reserved_runtime_key" for issue in validation["issues"]),
                    validation["issues"],
                )

                with self.assertRaises(HTTPException) as update_ctx:
                    system_config.update_system_config(
                        request=UpdateSystemConfigRequest(
                            config_version=current["config_version"],
                            items=[{"key": reserved_key, "value": "tampered"}],
                            reload_now=True,
                        ),
                        service=self.service,
                    )
                self.assertEqual(update_ctx.exception.status_code, 400)
                self.assertEqual(update_ctx.exception.detail["error"], "validation_failed")

            # Dotenv-quoted, export-prefixed, whitespace-padded, and newline-injected keys -> invalid_key
            for crafted_key in (
                "'DSA_DESKTOP_SESSION_TOKEN'",
                '"DSA_DESKTOP_SESSION_TOKEN"',
                "export DSA_DESKTOP_SESSION_TOKEN",
                " DSA_DESKTOP_SESSION_TOKEN ",
                "STOCK_LIST=600519\nDSA_DESKTOP_SESSION_TOKEN",
            ):
                validation = system_config.validate_system_config(
                    request=ValidateSystemConfigRequest(
                        items=[{"key": crafted_key, "value": "forged"}],
                    ),
                    service=self.service,
                ).model_dump()
                self.assertFalse(validation["valid"])
                self.assertTrue(
                    any(issue["code"] == "invalid_key" for issue in validation["issues"]),
                    validation["issues"],
                )

                with self.assertRaises(HTTPException) as crafted_ctx:
                    system_config.update_system_config(
                        request=UpdateSystemConfigRequest(
                            config_version=current["config_version"],
                            items=[{"key": crafted_key, "value": "forged"}],
                            reload_now=False,
                        ),
                        service=self.service,
                    )
                self.assertEqual(crafted_ctx.exception.status_code, 400)
                self.assertEqual(crafted_ctx.exception.detail["error"], "validation_failed")

            # Import endpoint must also reject plain, single-quoted, and export-prefixed reserved keys.
            cookie_req = self._build_request(cookies={"dsa_desktop_session": desktop_token}, headers={})
            for malicious_import in (
                "STOCK_LIST=300750\nDSA_DESKTOP_SESSION_TOKEN=forged\n",
                "STOCK_LIST=300750\n'DSA_DESKTOP_SESSION_TOKEN'=forged\n",
                "STOCK_LIST=300750\nexport DSA_DESKTOP_MODE=false\n",
            ):
                with self.assertRaises(HTTPException) as import_ctx:
                    system_config.import_system_config(
                        request_obj=cookie_req,
                        request=ImportSystemConfigRequest(
                            config_version=current["config_version"],
                            content=malicious_import,
                            reload_now=True,
                        ),
                        service=self.service,
                    )
                self.assertEqual(import_ctx.exception.status_code, 400)
                self.assertEqual(import_ctx.exception.detail["error"], "validation_failed")

            self.assertEqual(self.env_path.read_text(encoding="utf-8"), initial_env_text)

    def test_reloads_and_auth_settings_cannot_clobber_immutable_desktop_auth_state(self) -> None:
        desktop_token = "13579bdf" * 8
        self._rewrite_env(
            "STOCK_LIST=600519",
            "DSA_DESKTOP_MODE=false",
            "DSA_DESKTOP_SESSION_TOKEN=forged-from-dotenv",
            "LOG_LEVEL=INFO",
            "ADMIN_AUTH_ENABLED=true",
        )
        reset_desktop_runtime_auth()
        with patch.dict(
            os.environ,
            {"DSA_DESKTOP_MODE": "true", "DSA_DESKTOP_SESSION_TOKEN": desktop_token},
            clear=False,
        ):
            # Simulate process startup capturing desktop auth before any .env reload.
            setup_env(override=False)
            self.assertNotIn("DSA_DESKTOP_SESSION_TOKEN", os.environ)
            self.assertEqual(os.environ.get("DSA_DESKTOP_MODE"), "true")

            # 1. Toggling auth settings off calls setup_env(override=True) independently;
            #    stray .env desktop keys must not overwrite runtime desktop auth state.
            applied = auth_endpoints._apply_auth_enabled(False)
            self.assertTrue(applied)
            self.assertNotIn("DSA_DESKTOP_SESSION_TOKEN", os.environ)
            self.assertEqual(os.environ.get("DSA_DESKTOP_MODE"), "true")
            self.assertTrue(get_desktop_runtime_state().desktop_mode)
            self.assertEqual(get_desktop_runtime_state().session_token, desktop_token)

            valid_cookie_req = self._build_request(cookies={"dsa_desktop_session": desktop_token}, headers={})
            forged_cookie_req = self._build_request(cookies={"dsa_desktop_session": "forged-from-dotenv"}, headers={})
            exported = system_config.export_system_config(request=valid_cookie_req, service=self.service).model_dump()
            self.assertIn("STOCK_LIST=600519", exported["content"])
            with self.assertRaises(HTTPException) as forged_ctx:
                system_config.export_system_config(request=forged_cookie_req, service=self.service)
            self.assertEqual(forged_ctx.exception.status_code, 403)

            # 2. Concurrent full config reloads must not cause transient 403s or accept forged tokens.
            errors: list[Exception] = []
            reload_entered = threading.Event()
            allow_reload_continue = threading.Event()
            original_setup_env = setup_env

            def paused_setup_env(override: bool = False) -> None:
                original_setup_env(override=override)
                reload_entered.set()
                allow_reload_continue.wait(timeout=5)

            def reload_worker() -> None:
                try:
                    refreshed = system_config.get_system_config(
                        include_schema=False,
                        service=self.service,
                    ).model_dump()
                    system_config.update_system_config(
                        request=UpdateSystemConfigRequest(
                            config_version=refreshed["config_version"],
                            items=[{"key": "LOG_LEVEL", "value": "DEBUG"}],
                            reload_now=True,
                        ),
                        service=self.service,
                    )
                except Exception as exc:  # pragma: no cover - surfaced via assertion below
                    errors.append(exc)
                    reload_entered.set()

            with (
                patch.object(SystemConfigService, "_reload_runtime_singletons"),
                patch("src.services.system_config_service.setup_env", side_effect=paused_setup_env),
            ):
                worker = threading.Thread(target=reload_worker)
                worker.start()
                self.assertTrue(reload_entered.wait(timeout=5))
                try:
                    # Mid-reload, BEFORE update_system_config has returned, auth must already be
                    # unaffected by stray .env desktop keys.
                    system_config._allow_env_backup_access(valid_cookie_req)
                    with self.assertRaises(system_config.EnvBackupAccessDenied) as mid_forged:
                        system_config._allow_env_backup_access(forged_cookie_req)
                    self.assertEqual(mid_forged.exception.status_code, 403)
                    self.assertNotIn("DSA_DESKTOP_SESSION_TOKEN", os.environ)
                    self.assertEqual(os.environ.get("DSA_DESKTOP_MODE"), "true")
                finally:
                    allow_reload_continue.set()
                    worker.join(timeout=10)

            self.assertEqual(errors, [])
            self.assertNotIn("DSA_DESKTOP_SESSION_TOKEN", os.environ)
            self.assertEqual(get_desktop_runtime_state().session_token, desktop_token)

    def test_health_endpoint_returns_hmac_identity_proof_only_in_desktop_mode(self) -> None:
        desktop_token = "2468ace0" * 8
        challenge = "0123456789abcdef0123456789abcdef"
        expected_proof = hmac.new(
            desktop_token.encode("utf-8"),
            f"{DESKTOP_HEALTH_PROOF_PREFIX}{challenge}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        # Desktop mode: create_app() captures & scrubs token and /api/health returns valid HMAC proof.
        reset_desktop_runtime_auth()
        with patch.dict(
            os.environ,
            {"DSA_DESKTOP_MODE": "true", "DSA_DESKTOP_SESSION_TOKEN": desktop_token},
            clear=False,
        ):
            desktop_app = create_app(static_dir=Path(self.temp_dir.name) / "nonexistent-static")
            self.assertNotIn("DSA_DESKTOP_SESSION_TOKEN", os.environ)

            async def probe_desktop_health() -> tuple[httpx.Response, httpx.Response]:
                transport = httpx.ASGITransport(app=desktop_app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    plain = await client.get("/api/health")
                    challenged = await client.get(
                        "/api/health",
                        headers={DESKTOP_HEALTH_CHALLENGE_HEADER: challenge},
                    )
                    return plain, challenged

            plain_resp, challenged_resp = asyncio.run(probe_desktop_health())
            self.assertEqual(plain_resp.status_code, 200)
            self.assertNotIn(DESKTOP_HEALTH_PROOF_HEADER, plain_resp.headers)
            self.assertEqual(challenged_resp.status_code, 200)
            self.assertEqual(challenged_resp.headers.get(DESKTOP_HEALTH_PROOF_HEADER), expected_proof)
            self.assertEqual(challenged_resp.headers.get("cache-control"), "no-store")

        # Non-desktop mode: /api/health never emits desktop proof header.
        reset_desktop_runtime_auth()
        with patch.dict(
            os.environ,
            {"DSA_DESKTOP_MODE": "false", "DSA_DESKTOP_SESSION_TOKEN": desktop_token},
            clear=False,
        ):
            non_desktop_app = create_app(static_dir=Path(self.temp_dir.name) / "nonexistent-static")

            async def probe_non_desktop_health() -> httpx.Response:
                transport = httpx.ASGITransport(app=non_desktop_app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    return await client.get(
                        "/api/health",
                        headers={DESKTOP_HEALTH_CHALLENGE_HEADER: challenge},
                    )

            non_desktop_resp = asyncio.run(probe_non_desktop_health())
            self.assertEqual(non_desktop_resp.status_code, 200)
            self.assertNotIn(DESKTOP_HEALTH_PROOF_HEADER, non_desktop_resp.headers)

    def test_generation_backend_smoke_timeout_entry_rejects_bool_and_accepts_int(self) -> None:
        from pydantic import ValidationError
        captured_timeouts = []
        def _capture_run_smoke(_service, request) -> None:
            captured_timeouts.append(request.timeout_seconds)
        self._rewrite_env("GENERATION_BACKEND=codex_cli", "GENERATION_FALLBACK_BACKEND=")
        with patch("src.services.generation_backend_status_service.GenerationBackendStatusService._run_smoke", new=_capture_run_smoke):
            for invalid in (True, False):
                with self.assertRaises(ValidationError):
                    TestGenerationBackendRequest(mode="text", timeout_seconds=invalid)
            self.assertEqual(captured_timeouts, [])
            for raw_timeout, expected in ((30, 30), (30.0, 30), (None, 300)):
                request = TestGenerationBackendRequest(backend_id="codex_cli", mode="text", timeout_seconds=raw_timeout)
                payload = system_config.test_generation_backend(request=request, service=self.service).model_dump()
                self.assertTrue(payload["success"], payload)
                self.assertEqual(captured_timeouts[-1], expected)
            payload = system_config.test_generation_backend(request=TestGenerationBackendRequest(backend_id="codex_cli", mode="text", timeout_seconds=30.5), service=self.service).model_dump()
            self.assertFalse(payload["success"])
            self.assertEqual(payload["status"]["last_error_code"], "unsafe_config")
            self.assertEqual(captured_timeouts, [30, 30, 300])


if __name__ == "__main__":
    unittest.main()
