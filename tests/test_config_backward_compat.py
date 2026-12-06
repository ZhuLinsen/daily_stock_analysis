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

    with patch.dict(os.environ, {"DSA_DESKTOP_MODE": "false"}, clear=False):
        web_payload = service.get_config(include_schema=True)
    web_keys = {item["key"] for item in web_payload["items"]}
    assert "WEBUI_PORT" in web_keys


def test_docker_port_backward_compatibility() -> None:
    """Docker Compose and Dockerfile honor WEBUI_PORT while falling back to legacy API_PORT."""
    compose_text = (ROOT_DIR / "docker" / "docker-compose.yml").read_text(encoding="utf-8")
    dockerfile_text = (ROOT_DIR / "docker" / "Dockerfile").read_text(encoding="utf-8")

    assert "${WEBUI_PORT:-${API_PORT:-8000}}" in compose_text
    assert "ENV WEBUI_PORT=8000" in dockerfile_text
    assert "${WEBUI_PORT:-${API_PORT:-8000}}" in dockerfile_text


def test_daily_analysis_workflow_supports_dsa_env_file() -> None:
    """GitHub Actions workflow supports unified DSA_ENV_FILE alongside legacy secret mappings."""
    workflow = yaml.safe_load((ROOT_DIR / ".github" / "workflows" / "00-daily-analysis.yml").read_text(encoding="utf-8"))
    analyze_step = next(
        step for step in workflow["jobs"]["analyze"]["steps"] if step.get("name") == "执行股票分析"
    )
    env = analyze_step["env"]
    assert env["DSA_ENV_FILE"] == "${{ secrets.DSA_ENV_FILE || vars.DSA_ENV_FILE }}"
    assert "vars.LOG_LEVEL" in env["LOG_LEVEL"]
    assert "secrets.REALTIME_SOURCE_PRIORITY" in env["REALTIME_SOURCE_PRIORITY"]
    assert "DSA_ENV_FILE" in analyze_step["run"]
