# -*- coding: utf-8 -*-
"""Backward-compatibility regression tests for configuration simplification (Phase 0+1)."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import yaml

from src.config import Config
from src.core.config_manager import ConfigManager
from src.core.config_registry import DESKTOP_SETTINGS_HIDDEN_FROM_UI
from src.services.system_config_service import SystemConfigService

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_slim_env_example_and_full_reference_exist() -> None:
    """Quick-start .env.example stays concise while docs/env-reference.md preserves full docs."""
    env_example = (ROOT_DIR / ".env.example").read_text(encoding="utf-8")
    env_reference = (ROOT_DIR / "docs" / "env-reference.md").read_text(encoding="utf-8")

    assert len(env_example.splitlines()) <= 150
    assert "STOCK_LIST=" in env_example
    assert "docs/env-reference.md" in env_example
    assert "LLM_CHANNELS=" in env_reference
    assert "SEARXNG_BASE_URLS" in env_reference


def test_dead_config_fields_removed_from_dataclass() -> None:
    """Verified zero-caller dead fields should not linger on Config."""
    cfg = Config()
    removed_fields = (
        "akshare_sleep_min",
        "akshare_sleep_max",
        "tushare_rate_limit_per_minute",
        "retry_base_delay",
        "retry_max_delay",
        "circuit_breaker_cooldown",
        "gemini_max_retries",
        "gemini_retry_delay",
        "telegram_webhook_secret",
        "discord_bot_status",
    )
    for field_name in removed_fields:
        assert not hasattr(cfg, field_name), f"Dead field still present on Config: {field_name}"


def test_legacy_env_vars_still_load_cleanly() -> None:
    """Existing user .env keys (legacy LLM keys, schedule aliases, etc.) keep working."""
    legacy_env = {
        "STOCK_LIST": "600519,AAPL",
        "GEMINI_API_KEY": "test-gemini-legacy-key",
        "SCHEDULE_ENABLED": "true",
        "SCHEDULE_TIME": "17:30",
        "RUN_IMMEDIATELY": "false",
        "DEBUG": "true",
    }
    with patch("src.config.setup_env"), patch.dict(os.environ, legacy_env, clear=True):
        cfg = Config._load_from_env()

    assert cfg.stock_list == ["600519", "AAPL"]
    assert cfg.gemini_api_key == "test-gemini-legacy-key"
    assert cfg.schedule_enabled is True
    assert cfg.schedule_time == "17:30"
    assert cfg.schedule_run_immediately is False
    assert cfg.debug is True


def test_desktop_mode_hides_electron_overridden_keys(tmp_path: Path) -> None:
    """Desktop runtime should not expose server/stream keys hard-overridden by Electron."""
    env_file = tmp_path / ".env"
    env_file.write_text("STOCK_LIST=600519\nWEBUI_PORT=8000\nLOG_DIR=./logs\n", encoding="utf-8")

    service = SystemConfigService(manager=ConfigManager(env_path=env_file))
    with patch.dict(os.environ, {"DSA_DESKTOP_MODE": "true"}, clear=False):
        desktop_payload = service.get_config(include_schema=True)
    desktop_keys = {item["key"] for item in desktop_payload["items"]}
    assert desktop_keys.isdisjoint(DESKTOP_SETTINGS_HIDDEN_FROM_UI)
    assert "STOCK_LIST" in desktop_keys
    assert "WEBUI_HOST" in desktop_keys

    with patch.dict(os.environ, {"DSA_DESKTOP_MODE": "false"}, clear=False):
        web_payload = service.get_config(include_schema=True)
    web_keys = {item["key"] for item in web_payload["items"]}
    assert "WEBUI_PORT" in web_keys


def test_docker_port_backward_compatibility() -> None:
    """Legacy API_PORT beats WEBUI_PORT in existing templates."""
    compose_text = (ROOT_DIR / "docker" / "docker-compose.yml").read_text(encoding="utf-8")
    dockerfile_text = (ROOT_DIR / "docker" / "Dockerfile").read_text(encoding="utf-8")

    assert "${API_PORT:-${WEBUI_PORT:-8000}}" in compose_text
    server = yaml.safe_load(compose_text)["services"]["server"]
    port = "${API_PORT:-${WEBUI_PORT:-8000}}"
    assert server["command"][-1] == port
    assert server["ports"] == [f"{port}:{port}"]
    assert f"localhost:{port}/api/health" in server["healthcheck"]["test"][1]
    assert "exit(0)" not in server["healthcheck"]["test"][1]
    assert "ENV WEBUI_PORT=8000" in dockerfile_text
    assert "${API_PORT:-${WEBUI_PORT:-8000}}" in dockerfile_text


def test_daily_analysis_workflow_supports_dsa_env_file() -> None:
    """GitHub Actions workflow supports unified DSA_ENV_FILE alongside legacy secret mappings."""
    workflow = yaml.safe_load((ROOT_DIR / ".github" / "workflows" / "00-daily-analysis.yml").read_text(encoding="utf-8"))
    analyze_step = next(
        step for step in workflow["jobs"]["analyze"]["steps"] if step.get("name") == "执行股票分析"
    )
    env = analyze_step["env"]
    assert env["DSA_ENV_FILE"] == "${{ secrets.DSA_ENV_FILE || vars.DSA_ENV_FILE }}"
    assert "vars.LOG_LEVEL" in env["LOG_LEVEL"]
    assert "DSA_ENV_FILE" in analyze_step["run"]


def test_actions_env_file_precedes_defaults_without_executing_dotenv(tmp_path):
    import json
    import shutil
    import subprocess

    import pytest

    bash = shutil.which("bash")
    if os.name == "nt":
        git = shutil.which("git")
        git_bash = Path(git).resolve().parents[1] / "bin" / "bash.exe" if git else None
        bash = str(git_bash) if git_bash and git_bash.is_file() else None
    if not bash:
        pytest.skip("Bash is required to exercise the Actions step")
    workflow = yaml.safe_load((ROOT_DIR / ".github/workflows/00-daily-analysis.yml").read_text(encoding="utf-8"))
    step = next(s for s in workflow["jobs"]["analyze"]["steps"] if s["name"] == "执行股票分析")
    setup = step["run"].split("# 判断运行模式", 1)[0]
    assert "python main.py" not in setup
    script = setup + """
python - <<'PY'
import json, os
keys = (
    "STOCK_LIST", "MAX_WORKERS", "REPORT_TYPE", "LOG_LEVEL", "GEMINI_MODEL",
    "CUSTOM_WEBHOOK_BODY_TEMPLATE", "REALTIME_SOURCE_PRIORITY", "NOTIFICATION_COOLDOWN_SECONDS",
)
print(json.dumps([os.environ.get(k, "") for k in keys]))
PY
"""
    file_config = (
        'STOCK_LIST=AAPL\nMAX_WORKERS=4\nREPORT_TYPE=full\nLOG_LEVEL=DEBUG\n'
        'GEMINI_MODEL="sample model"\nLITELLM_CONFIG=conf/routes.yaml\n'
        'LITELLM_CONFIG_YAML=\'model_list:\n  - model_name: example\'\n'
        'REALTIME_SOURCE_PRIORITY=tushare,tencent\nNOTIFICATION_COOLDOWN_SECONDS=45\n'
        'OPENAI_API_KEY=$(touch unexpected)\n'
    )
    env = {**os.environ, **dict.fromkeys(step["env"], ""), "PYTHONUTF8": "1"}
    env["PYTHONPATH"] = str(ROOT_DIR)
    env.pop("STOCK_LIST", None)

    def resolve(**overrides):
        completed = subprocess.run(
            [bash, "-e", "-c", script], check=True, cwd=tmp_path, env={**env, **overrides},
            capture_output=True, encoding="utf-8", timeout=20,
        )
        assert not (tmp_path / "unexpected").exists()
        return json.loads(completed.stdout.splitlines()[-1])

    defaults = resolve()
    assert defaults[:4] == ["600519", "1", "simple", "INFO"]
    assert defaults[6:] == ["", "0"]
    from_file = resolve(DSA_ENV_FILE=file_config)
    assert from_file[:5] == ["AAPL", "4", "full", "DEBUG", "sample model"]
    assert from_file[6:] == ["tushare,tencent", "45"]
    assert yaml.safe_load((tmp_path / "conf/routes.yaml").read_text(encoding="utf-8")) == {
        "model_list": [{"model_name": "example"}],
    }
    references = (
        'REPORT_TYPE=full\nGEMINI_MODEL=${REPORT_TYPE}-sample\n'
        'CUSTOM_WEBHOOK_BODY_TEMPLATE={"content":$${content_json}}\n'
    )
    assert resolve(DSA_ENV_FILE=references)[4:6] == ["full-sample", '{"content":${content_json}}']
    assert resolve(DSA_ENV_FILE=references, REPORT_TYPE="simple")[4] == "simple-sample"
    assert resolve(DSA_ENV_FILE=file_config, STOCK_LIST="MSFT")[0] == "MSFT"
    explicit = resolve(
        DSA_ENV_FILE=file_config, STOCK_LIST="MSFT", STOCK_LIST_CONFIG="TSLA",
        MAX_WORKERS="2", LOG_LEVEL="ERROR",
        REALTIME_SOURCE_PRIORITY="tencent", NOTIFICATION_COOLDOWN_SECONDS="0",
    )
    assert explicit[:4] == ["TSLA", "2", "full", "ERROR"]
    assert explicit[6:] == ["tencent", "0"]


def test_cli_debug_overrides_configured_console_level():
    import logging

    from main import _setup_runtime_logging

    with patch("main.setup_logging") as setup:
        for debug, level, expected in (
            (False, "warning", logging.WARNING), (True, "ERROR", logging.DEBUG),
            (False, "bad", logging.INFO),
        ):
            assert _setup_runtime_logging("logs", debug=debug, log_level=level)
            assert setup.call_args.kwargs["console_level"] == expected


def test_entrypoints_keep_process_aliases_ahead_of_template_defaults():
    import runpy
    import sys
    from types import SimpleNamespace

    import webui

    def load_template():
        os.environ.update(WEBUI_HOST="127.0.0.1", WEBUI_PORT="8000")

    with patch.dict(os.environ, {"API_HOST": "localhost", "API_PORT": "9321"}, clear=True), \
            patch("src.config.setup_env", side_effect=load_template), \
            patch("src.config.get_config", return_value=SimpleNamespace(log_level="INFO")), \
            patch("src.logging_config.setup_logging"), patch("uvicorn.run") as serve:
        webui.main()
        assert serve.call_args.kwargs["host"] == "localhost"
        assert serve.call_args.kwargs["port"] == 9321
        for key in ("WEBUI_HOST", "WEBUI_PORT"):
            os.environ.pop(key)
        with patch.dict(sys.modules, {"api.app": SimpleNamespace(app=object())}):
            runpy.run_path(str(ROOT_DIR / "server.py"), run_name="__main__")
        assert serve.call_args.kwargs["host"] == "localhost"
        assert serve.call_args.kwargs["port"] == 9321
