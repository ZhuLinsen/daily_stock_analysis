# -*- coding: utf-8 -*-
"""Offline isolation tests for scripts/web_auth_smoke.sh and API smoke startup."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from src.config import Config
from src.services import name_to_code_resolver as ntc
from src.services.runtime_scheduler import (
    RUNTIME_SCHEDULER_FORCE_ENABLED_ENV,
    RUNTIME_SCHEDULER_RUN_IMMEDIATELY_ENV,
    RUNTIME_SCHEDULER_SUPPRESS_START_ENV,
)
from src.storage import DatabaseManager

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_AKSHARE_CACHE = REPO_ROOT / "data" / "cache" / "akshare_name_map.json"


def _find_posix_bash() -> str | None:
    if os.name == "posix":
        return shutil.which("bash")
    # On Windows, avoid C:\Windows\System32\bash.exe (WSL stub) and locate Git Bash.
    candidates = [
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Git" / "bin" / "bash.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Git" / "bin" / "bash.exe",
    ]
    git_bin = shutil.which("git")
    if git_bin:
        git_root = Path(git_bin).resolve().parents[1]
        candidates.insert(0, git_root / "bin" / "bash.exe")
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def test_app_lifespan_respects_smoke_isolation_flags(monkeypatch, tmp_path) -> None:
    """API startup with smoke flags must not reconcile scheduler or warm AkShare."""
    from fastapi.testclient import TestClient
    from api.app import create_app

    env_file = tmp_path / ".env"
    env_file.write_text(
        "ADMIN_AUTH_ENABLED=false\n"
        "STOCK_INDEX_REMOTE_UPDATE_ENABLED=false\n"
        "SCHEDULE_ENABLED=false\n"
        "SCHEDULE_RUN_IMMEDIATELY=false\n",
        encoding="utf-8",
    )
    isolated_cache = tmp_path / "cache" / "akshare_name_map.json"

    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "smoke.db"))
    monkeypatch.setenv("ENV_FILE", str(env_file))
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("ADMIN_AUTH_ENABLED", "false")
    monkeypatch.setenv("STOCK_INDEX_REMOTE_UPDATE_ENABLED", "false")
    monkeypatch.setenv("SCHEDULE_ENABLED", "false")
    monkeypatch.setenv("SCHEDULE_RUN_IMMEDIATELY", "false")
    monkeypatch.setenv(RUNTIME_SCHEDULER_SUPPRESS_START_ENV, "true")
    monkeypatch.setenv(RUNTIME_SCHEDULER_FORCE_ENABLED_ENV, "false")
    monkeypatch.setenv(RUNTIME_SCHEDULER_RUN_IMMEDIATELY_ENV, "false")
    monkeypatch.setenv(ntc.AKSHARE_WARMUP_SUPPRESS_ENV, "true")
    monkeypatch.setenv(ntc.AKSHARE_NAME_CACHE_PATH_ENV, str(isolated_cache))

    DatabaseManager.reset_instance()
    Config.reset_instance()

    saved = (
        ntc._akshare_cache,
        ntc._akshare_failure_cache,
        ntc._akshare_merged,
        ntc._akshare_inflight,
        ntc._akshare_disk_checked,
    )
    ntc._akshare_cache = None
    ntc._akshare_failure_cache = None
    ntc._akshare_merged = None
    ntc._akshare_inflight = None
    ntc._akshare_disk_checked = False

    def _forbid(*args, **kwargs):
        raise AssertionError("network/scheduler side effect must not run during isolated startup")

    try:
        with patch(
            "src.services.runtime_scheduler.RuntimeSchedulerService.reconcile_from_config",
            side_effect=_forbid,
        ), patch.object(
            ntc,
            "_fetch_akshare_df",
            side_effect=_forbid,
        ), patch(
            "src.services.stock_index_remote_service._download_remote_stock_index",
            side_effect=_forbid,
        ):
            app = create_app(static_dir=tmp_path / "no-static")
            with TestClient(app) as client:
                resp = client.get("/health")
                assert resp.status_code == 200
        assert ntc._akshare_inflight is None
        assert not isolated_cache.exists()
    finally:
        ntc._akshare_cache, ntc._akshare_failure_cache, ntc._akshare_merged = saved[:3]
        ntc._akshare_inflight, ntc._akshare_disk_checked = saved[3:]
        DatabaseManager.reset_instance()
        Config.reset_instance()


def test_web_auth_smoke_script_scrubs_env_and_isolates_akshare_end_to_end(tmp_path) -> None:
    """Running scripts/web_auth_smoke.sh under poisoned env vars must isolate backend & cache."""
    bash_bin = _find_posix_bash()
    if bash_bin is None:
        pytest.skip("POSIX bash is unavailable on this host")

    cache_existed_before = REPO_AKSHARE_CACHE.exists()
    cache_mtime_before = REPO_AKSHARE_CACHE.stat().st_mtime_ns if cache_existed_before else None

    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    probe_report = tmp_path / "probe_report.json"
    probe_script = tmp_path / "backend_probe.py"
    probe_script.write_text(
        """
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.getcwd())

from fastapi.testclient import TestClient

from src.services import name_to_code_resolver as ntc

POISON_KEYS = [
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "ANTHROPIC_API_KEY",
    "CUSTOM_WEBHOOK_URLS",
    "FEISHU_WEBHOOK_URL",
    "WECHAT_WEBHOOK_URL",
    "TELEGRAM_BOT_TOKEN",
    "DSA_CLI_SCHEDULER_OWNS_SCHEDULE",
    "DSA_RUNTIME_SCHEDULER_ARGS",
]
leaked = {k: os.environ[k] for k in POISON_KEYS if k in os.environ}

env_snapshot = {
    "DATABASE_PATH": os.environ.get("DATABASE_PATH"),
    "ENV_FILE": os.environ.get("ENV_FILE"),
    "LOG_DIR": os.environ.get("LOG_DIR"),
    "ADMIN_AUTH_ENABLED": os.environ.get("ADMIN_AUTH_ENABLED"),
    "STOCK_INDEX_REMOTE_UPDATE_ENABLED": os.environ.get("STOCK_INDEX_REMOTE_UPDATE_ENABLED"),
    "SCHEDULE_ENABLED": os.environ.get("SCHEDULE_ENABLED"),
    "SCHEDULE_RUN_IMMEDIATELY": os.environ.get("SCHEDULE_RUN_IMMEDIATELY"),
    "DSA_RUNTIME_SCHEDULER_SUPPRESS_START": os.environ.get("DSA_RUNTIME_SCHEDULER_SUPPRESS_START"),
    "DSA_RUNTIME_SCHEDULER_FORCE_ENABLED": os.environ.get("DSA_RUNTIME_SCHEDULER_FORCE_ENABLED"),
    "DSA_RUNTIME_SCHEDULER_RUN_IMMEDIATELY": os.environ.get("DSA_RUNTIME_SCHEDULER_RUN_IMMEDIATELY"),
    "DSA_AKSHARE_WARMUP_SUPPRESS": os.environ.get("DSA_AKSHARE_WARMUP_SUPPRESS"),
    "DSA_AKSHARE_NAME_CACHE_PATH": os.environ.get("DSA_AKSHARE_NAME_CACHE_PATH"),
    "resolved_akshare_cache_path": str(ntc._get_akshare_disk_cache_path()),
}

side_effects = []


def _record(label):
    def _inner(*args, **kwargs):
        side_effects.append(label)
        raise AssertionError(f"forbidden side effect triggered: {label}")
    return _inner


with patch(
    "src.services.runtime_scheduler.RuntimeSchedulerService.reconcile_from_config",
    side_effect=_record("scheduler.reconcile_from_config"),
), patch.object(
    ntc,
    "_fetch_akshare_df",
    side_effect=_record("akshare._fetch_akshare_df"),
), patch(
    "src.services.stock_index_remote_service._download_remote_stock_index",
    side_effect=_record("stock_index._download_remote_stock_index"),
):
    import server

    password = sys.argv[1]
    report_path = Path(sys.argv[2])
    with TestClient(server.app) as client:
        status_resp = client.get("/api/v1/auth/status")
        login_resp = client.post("/api/v1/auth/login", json={"password": password})
        history_resp = client.get("/api/v1/history")
        items = history_resp.json().get("items", []) if history_resp.status_code == 200 else []
        markdown_status = None
        markdown_content = ""
        if items:
            first_id = items[0]["id"]
            md_resp = client.get(f"/api/v1/history/{first_id}/markdown")
            markdown_status = md_resp.status_code
            if md_resp.status_code == 200:
                markdown_content = md_resp.json().get("content", "")

    payload = {
        "leaked": leaked,
        "env": env_snapshot,
        "side_effects": side_effects,
        "akshare_inflight": ntc._akshare_inflight is not None,
        "isolated_cache_created": Path(env_snapshot["resolved_akshare_cache_path"]).exists(),
        "auth_status_code": status_resp.status_code,
        "auth_enabled": status_resp.json().get("authEnabled") if status_resp.status_code == 200 else None,
        "login_status_code": login_resp.status_code,
        "history_status_code": history_resp.status_code,
        "history_count": len(items),
        "markdown_status_code": markdown_status,
        "markdown_has_stock": ("600519" in markdown_content or "贵州茅台" in markdown_content),
    }
    report_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
""".lstrip(),
        encoding="utf-8",
        newline="\n",
    )

    npm_args_file = tmp_path / "npm_capture.json"
    npm_shim = fake_bin / "npm"
    npm_shim.write_text(
        f"""#!/bin/sh
set -eu
"{sys.executable}" - "$0" "$@" <<'PY'
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

capture_path = Path({str(npm_args_file)!r})
probe_script = {str(probe_script)!r}
probe_report = {str(probe_report)!r}
backend_cmd = os.environ["DSA_WEB_SMOKE_BACKEND_CMD"]
backend_argv = shlex.split(backend_cmd)
isolated_runner = backend_argv[0]
python_bin = backend_argv[1]

capture_path.write_text(
    json.dumps(
        {{
            "npm_args": sys.argv[2:],
            "backend_argv": backend_argv,
            "workspace_dir": str(Path(isolated_runner).parent),
            "report_date": os.environ.get("DSA_WEB_SMOKE_REPORT_DATE"),
            "has_password": bool(os.environ.get("DSA_WEB_SMOKE_PASSWORD")),
        }},
        ensure_ascii=False,
    ),
    encoding="utf-8",
)

cmd = (
    [isolated_runner, python_bin, probe_script, os.environ["DSA_WEB_SMOKE_PASSWORD"], probe_report]
    if os.name == "posix"
    else [{bash_bin!r}, isolated_runner, python_bin, probe_script, os.environ["DSA_WEB_SMOKE_PASSWORD"], probe_report]
)
subprocess.run(cmd, check=True)
PY
""",
        encoding="utf-8",
        newline="\n",
    )
    os.chmod(npm_shim, 0o755)

    # Poison caller environment with real-looking scheduler, LLM, and webhook variables.
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env["DSA_WEB_SMOKE_PYTHON"] = sys.executable
    env.update(
        {
            "SCHEDULE_ENABLED": "true",
            "SCHEDULE_RUN_IMMEDIATELY": "true",
            "DSA_RUNTIME_SCHEDULER_FORCE_ENABLED": "true",
            "DSA_RUNTIME_SCHEDULER_RUN_IMMEDIATELY": "true",
            "DSA_CLI_SCHEDULER_OWNS_SCHEDULE": "true",
            "DSA_RUNTIME_SCHEDULER_ARGS": '{"no_notify": false}',
            "STOCK_INDEX_REMOTE_UPDATE_ENABLED": "true",
            "OPENAI_API_KEY": "sk-poison-should-never-leak",
            "GEMINI_API_KEY": "gemini-poison-should-never-leak",
            "ANTHROPIC_API_KEY": "anthropic-poison-should-never-leak",
            "CUSTOM_WEBHOOK_URLS": "https://poison.invalid/webhook",
            "FEISHU_WEBHOOK_URL": "https://poison.invalid/feishu",
            "WECHAT_WEBHOOK_URL": "https://poison.invalid/wechat",
            "TELEGRAM_BOT_TOKEN": "12345:poison-token",
        }
    )

    completed = subprocess.run(
        [bash_bin, "scripts/web_auth_smoke.sh"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, (
        f"web_auth_smoke.sh failed (rc={completed.returncode})\n"
        f"STDOUT:\n{completed.stdout}\nSTDERR:\n{completed.stderr}"
    )

    npm_capture = json.loads(npm_args_file.read_text(encoding="utf-8"))
    probe = json.loads(probe_report.read_text(encoding="utf-8"))

    # 1. Playwright invocation keeps dedicated auth-smoke output dir and skips live submission.
    assert "--output=test-results/auth-smoke" in npm_capture["npm_args"]
    assert "smoke.spec.ts" in npm_capture["npm_args"]
    assert "report-markdown.spec.ts" in npm_capture["npm_args"]
    assert "--grep-invert" in npm_capture["npm_args"]
    assert "starts a request" in npm_capture["npm_args"]
    assert npm_capture["has_password"] is True
    assert npm_capture["backend_argv"][2:] == [
        "-m",
        "uvicorn",
        "server:app",
        "--host",
        "127.0.0.1",
        "--port",
        "8000",
    ]

    # 2. All caller-exported LLM/notification/scheduler secrets are scrubbed.
    assert probe["leaked"] == {}
    assert probe["env"]["SCHEDULE_ENABLED"] == "false"
    assert probe["env"]["SCHEDULE_RUN_IMMEDIATELY"] == "false"
    assert probe["env"]["DSA_RUNTIME_SCHEDULER_SUPPRESS_START"] == "true"
    assert probe["env"]["DSA_RUNTIME_SCHEDULER_FORCE_ENABLED"] == "false"
    assert probe["env"]["DSA_RUNTIME_SCHEDULER_RUN_IMMEDIATELY"] == "false"
    assert probe["env"]["STOCK_INDEX_REMOTE_UPDATE_ENABLED"] == "false"
    assert probe["env"]["DSA_AKSHARE_WARMUP_SUPPRESS"] == "true"

    workspace_dir = Path(npm_capture["workspace_dir"]).resolve()
    resolved_cache = Path(probe["env"]["resolved_akshare_cache_path"]).resolve()
    assert resolved_cache.is_relative_to(workspace_dir)
    assert resolved_cache != REPO_AKSHARE_CACHE.resolve()

    # 3. Real auth, history, and Markdown APIs work with zero background network/scheduler calls.
    assert probe["side_effects"] == []
    assert probe["akshare_inflight"] is False
    assert probe["isolated_cache_created"] is False
    assert probe["auth_status_code"] == 200
    assert probe["auth_enabled"] is True
    assert probe["login_status_code"] == 200
    assert probe["history_status_code"] == 200
    assert probe["history_count"] == 1
    assert probe["markdown_status_code"] == 200
    assert probe["markdown_has_stock"] is True

    # 4. Temporary workspace is cleaned up and shared worktree AkShare cache is untouched.
    assert not workspace_dir.exists()
    if cache_existed_before:
        assert REPO_AKSHARE_CACHE.stat().st_mtime_ns == cache_mtime_before
    else:
        assert not REPO_AKSHARE_CACHE.exists()
