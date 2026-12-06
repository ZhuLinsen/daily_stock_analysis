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


def _prepare_spaced_python(tmp_path: Path) -> tuple[str, Path | None]:
    """Return a Python executable inside a path containing spaces when possible.

    On Windows this uses an unprivileged directory junction so the real native
    Python runtime is exercised through a spaced executable path (matching
    `C:\\Program Files\\...`). Returns ``(python_path, junction_to_cleanup)``.
    """
    current_py = Path(sys.executable)
    if os.name == "nt":
        # Preserve venv layout if running inside a Scripts/ virtualenv directory.
        is_venv = (current_py.parent.name.lower() == "scripts" and (current_py.parents[1] / "pyvenv.cfg").is_file())
        link_target = current_py.parents[1] if is_venv else current_py.parent
        junction_dir = tmp_path / "Program Files (Smoke) & Py"
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction_dir), str(link_target)],
            capture_output=True,
            text=True,
        )
        if created.returncode == 0:
            candidate = (
                junction_dir / current_py.parent.name / current_py.name
                if is_venv
                else junction_dir / current_py.name
            )
            probe = subprocess.run(
                [str(candidate), "-c", "import fastapi, uvicorn"],
                capture_output=True,
                text=True,
            )
            if probe.returncode == 0:
                return str(candidate), junction_dir
            subprocess.run(["cmd", "/c", "rmdir", str(junction_dir)], capture_output=True)
    return sys.executable, None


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


def test_playwright_config_pins_vite_webserver_to_same_origin_api() -> None:
    """Playwright auth smoke Vite webServer must override VITE_API_URL and disable local .env files."""
    playwright_cfg = (REPO_ROOT / "apps" / "dsa-web" / "playwright.config.ts").read_text(
        encoding="utf-8"
    )
    assert "VITE_API_URL: ''" in playwright_cfg
    assert "DSA_WEB_SMOKE_SAME_ORIGIN_API: 'true'" in playwright_cfg


def test_web_auth_smoke_script_scrubs_env_and_isolates_akshare_end_to_end(tmp_path) -> None:
    """Running scripts/web_auth_smoke.sh under poisoned env & spaced paths must isolate backend, Vite env, and shell startup."""
    bash_bin = _find_posix_bash()
    if bash_bin is None:
        pytest.skip("POSIX bash is unavailable on this host")

    node_bin = shutil.which("node")

    cache_existed_before = REPO_AKSHARE_CACHE.exists()
    cache_mtime_before = REPO_AKSHARE_CACHE.stat().st_mtime_ns if cache_existed_before else None

    spaced_tmp = tmp_path / "dsa smoke (space & tmp)"
    spaced_tmp.mkdir()
    smoke_python, junction_to_cleanup = _prepare_spaced_python(tmp_path)

    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    probe_report = spaced_tmp / "probe report.json"
    probe_script = spaced_tmp / "backend probe.py"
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
    "VITE_API_URL",
    "DSA_WEB_SMOKE_PYTHON_EXE",
    "DSA_WEB_SMOKE_RUNNER",
    "DSA_WEB_SMOKE_BACKEND_CMD",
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
node_bin = {node_bin!r}

backend_cmd = os.environ["DSA_WEB_SMOKE_BACKEND_CMD"]
uvicorn_suffix = " -m uvicorn server:app --host 127.0.0.1 --port 8000"
if not backend_cmd.endswith(uvicorn_suffix):
    raise AssertionError(f"unexpected backend command suffix: {{backend_cmd!r}}")


def run_via_playwright_shell(cmd_str: str) -> subprocess.CompletedProcess:
    # Mirror Playwright's webServerPlugin: child_process.spawn(command, {{ shell: true }})
    # which invokes cmd.exe /d /s /c on Windows and /bin/sh -c on POSIX.
    if node_bin:
        node_script = (
            "const cp = require('child_process');"
            "const r = cp.spawnSync(process.env.DSA_TEST_SHELL_CMD, {{ shell: true, encoding: 'utf8' }});"
            "process.stdout.write(r.stdout || '');"
            "process.stderr.write(r.stderr || '');"
            "if (r.error) {{ console.error(r.error); process.exit(127); }}"
            "process.exit(r.status === null ? 1 : r.status);"
        )
        run_env = os.environ.copy()
        run_env["DSA_TEST_SHELL_CMD"] = cmd_str
        return subprocess.run(
            [node_bin, "-e", node_script],
            env=run_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    return subprocess.run(
        cmd_str,
        shell=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def quote_for_host_shell(arg: str) -> str:
    if os.name == "nt":
        escaped = arg.replace('"', '\\\\"')
        if escaped.endswith("\\\\"):
            escaped += "\\\\"
        return f'"{{escaped}}"'
    return shlex.quote(arg)


# 1. Execute the unmodified generated command with --help via real shell: true.
help_res = run_via_playwright_shell(backend_cmd + " --help")
if help_res.returncode != 0:
    raise AssertionError(
        f"backend command failed under shell:true (rc={{help_res.returncode}})\\n"
        f"CMD: {{backend_cmd}}\\nSTDOUT: {{help_res.stdout}}\\nSTDERR: {{help_res.stderr}}"
    )

# 2. Execute the backend isolation probe through the exact same launcher prefix & shell: true.
runner_prefix = backend_cmd[: -len(uvicorn_suffix)]
probe_cmd = " ".join(
    [
        runner_prefix,
        quote_for_host_shell(probe_script),
        quote_for_host_shell(os.environ["DSA_WEB_SMOKE_PASSWORD"]),
        quote_for_host_shell(probe_report),
    ]
)
probe_res = run_via_playwright_shell(probe_cmd)
if probe_res.returncode != 0:
    raise AssertionError(
        f"backend probe failed under shell:true (rc={{probe_res.returncode}})\\n"
        f"CMD: {{probe_cmd}}\\nSTDOUT: {{probe_res.stdout}}\\nSTDERR: {{probe_res.stderr}}"
    )

capture_path.write_text(
    json.dumps(
        {{
            "npm_args": sys.argv[2:],
            "backend_cmd": backend_cmd,
            "python_exe": os.environ.get("DSA_WEB_SMOKE_PYTHON_EXE", ""),
            "runner_path": os.environ.get("DSA_WEB_SMOKE_RUNNER", ""),
            "used_node_shell": bool(node_bin),
            "help_stdout_has_uvicorn": ("uvicorn" in help_res.stdout.lower()),
            "vite_api_url_present": ("VITE_API_URL" in os.environ),
            "same_origin_api_flag": os.environ.get("DSA_WEB_SMOKE_SAME_ORIGIN_API"),
            "report_date": os.environ.get("DSA_WEB_SMOKE_REPORT_DATE"),
            "has_password": bool(os.environ.get("DSA_WEB_SMOKE_PASSWORD")),
        }},
        ensure_ascii=False,
    ),
    encoding="utf-8",
)
PY
""",
        encoding="utf-8",
        newline="\n",
    )
    os.chmod(npm_shim, 0o755)

    # Poison caller environment with real-looking scheduler, LLM, webhook, and frontend API variables,
    # and force temp workspace creation under a path with spaces & cmd.exe metacharacters.
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env["DSA_WEB_SMOKE_PYTHON"] = smoke_python
    env["TMPDIR"] = str(spaced_tmp)
    env["TEMP"] = str(spaced_tmp)
    env["TMP"] = str(spaced_tmp)
    env.update(
        {
            "VITE_API_URL": "https://poison-caller-api.invalid",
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

    try:
        completed = subprocess.run(
            [bash_bin, "scripts/web_auth_smoke.sh"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    finally:
        if junction_to_cleanup is not None and junction_to_cleanup.exists():
            subprocess.run(["cmd", "/c", "rmdir", str(junction_to_cleanup)], capture_output=True)

    assert completed.returncode == 0, (
        f"web_auth_smoke.sh failed (rc={completed.returncode})\n"
        f"STDOUT:\n{completed.stdout}\nSTDERR:\n{completed.stderr}"
    )

    npm_capture = json.loads(npm_args_file.read_text(encoding="utf-8"))
    probe = json.loads(probe_report.read_text(encoding="utf-8"))

    # 1. Playwright invocation keeps dedicated auth-smoke output dir, skips live submission,
    #    clears caller VITE_API_URL, pins same-origin API, and uses the cross-platform Python launcher.
    assert "--output=test-results/auth-smoke" in npm_capture["npm_args"]
    assert "smoke.spec.ts" in npm_capture["npm_args"]
    assert "report-markdown.spec.ts" in npm_capture["npm_args"]
    assert "--grep-invert" in npm_capture["npm_args"]
    assert "starts a request" in npm_capture["npm_args"]
    assert npm_capture["has_password"] is True
    assert npm_capture["vite_api_url_present"] is False
    assert npm_capture["same_origin_api_flag"] == "true"
    assert "DSA_WEB_SMOKE_PYTHON_EXE" in npm_capture["backend_cmd"]
    assert "DSA_WEB_SMOKE_RUNNER" in npm_capture["backend_cmd"]
    assert npm_capture["runner_path"].endswith("run_isolated.py")
    assert "run_isolated.sh" not in npm_capture["backend_cmd"]
    assert npm_capture["help_stdout_has_uvicorn"] is True
    if node_bin:
        assert npm_capture["used_node_shell"] is True

    # 2. All caller-exported LLM/notification/scheduler/frontend secrets are scrubbed.
    assert probe["leaked"] == {}
    assert probe["env"]["SCHEDULE_ENABLED"] == "false"
    assert probe["env"]["SCHEDULE_RUN_IMMEDIATELY"] == "false"
    assert probe["env"]["DSA_RUNTIME_SCHEDULER_SUPPRESS_START"] == "true"
    assert probe["env"]["DSA_RUNTIME_SCHEDULER_FORCE_ENABLED"] == "false"
    assert probe["env"]["DSA_RUNTIME_SCHEDULER_RUN_IMMEDIATELY"] == "false"
    assert probe["env"]["STOCK_INDEX_REMOTE_UPDATE_ENABLED"] == "false"
    assert probe["env"]["DSA_AKSHARE_WARMUP_SUPPRESS"] == "true"

    workspace_dir = Path(probe["env"]["DATABASE_PATH"]).resolve().parent
    resolved_cache = Path(probe["env"]["resolved_akshare_cache_path"]).resolve()
    assert resolved_cache.is_relative_to(workspace_dir)
    assert workspace_dir.is_relative_to(spaced_tmp.resolve())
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


@pytest.mark.parametrize(
    "caller_encoding_mode",
    [
        "unset",
        "cp1252",
    ],
)
def test_web_auth_smoke_script_handles_non_ascii_temp_path_without_utf8_mode(
    tmp_path: Path, caller_encoding_mode: str
) -> None:
    """scripts/web_auth_smoke.sh must survive non-ASCII Chinese temp paths without PYTHONUTF8 pre-set."""
    bash_bin = _find_posix_bash()
    if bash_bin is None:
        pytest.skip("POSIX bash is unavailable on this host")

    node_bin = shutil.which("node")

    non_ascii_tmp = tmp_path / "中文 冒烟 & 路径"
    non_ascii_tmp.mkdir()

    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    probe_report = non_ascii_tmp / "探针 结果.json"
    probe_script = non_ascii_tmp / "探针 脚本.py"
    probe_script.write_text(
        """
import json
import os
import sqlite3
import sys
from pathlib import Path

db_path = Path(os.environ["DATABASE_PATH"])
env_file = Path(os.environ["ENV_FILE"])
akshare_cache = Path(os.environ["DSA_AKSHARE_NAME_CACHE_PATH"])

# Emit Chinese text to piped stdout to verify the isolated backend runs in UTF-8 mode.
sys.stdout.write("探针输出: 股票 冒烟 贵州茅台\\n")
sys.stdout.flush()

with sqlite3.connect(str(db_path)) as conn:
    row = conn.execute(
        "SELECT code, name, analysis_summary FROM analysis_history WHERE query_id = 'browser-smoke'"
    ).fetchone()

payload = {
    "utf8_mode": sys.flags.utf8_mode,
    "stdout_encoding": sys.stdout.encoding,
    "pythonutf8_env": os.environ.get("PYTHONUTF8"),
    "pythonioencoding_env": os.environ.get("PYTHONIOENCODING"),
    "database_path": str(db_path),
    "database_exists": db_path.is_file(),
    "env_file_exists": env_file.is_file(),
    "akshare_cache_path": str(akshare_cache),
    "seeded_row": list(row) if row else None,
}
Path(sys.argv[1]).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
""".lstrip(),
        encoding="utf-8",
        newline="\n",
    )

    npm_args_file = tmp_path / f"npm_capture_{caller_encoding_mode}.json"
    npm_shim = fake_bin / "npm"
    npm_shim.write_text(
        f"""#!/bin/sh
set -eu
"{sys.executable}" -X utf8 - "$0" "$@" <<'PY'
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

capture_path = Path({str(npm_args_file)!r})
probe_script = {str(probe_script)!r}
probe_report = {str(probe_report)!r}
node_bin = {node_bin!r}

backend_cmd = os.environ["DSA_WEB_SMOKE_BACKEND_CMD"]
uvicorn_suffix = " -m uvicorn server:app --host 127.0.0.1 --port 8000"
if not backend_cmd.endswith(uvicorn_suffix):
    raise AssertionError(f"unexpected backend command suffix: {{backend_cmd!r}}")


def run_via_playwright_shell(cmd_str: str) -> subprocess.CompletedProcess:
    # Mirror Playwright's webServerPlugin: child_process.spawn(command, {{ shell: true }})
    if node_bin:
        node_script = (
            "const cp = require('child_process');"
            "const r = cp.spawnSync(process.env.DSA_TEST_SHELL_CMD, {{ shell: true, encoding: 'utf8' }});"
            "process.stdout.write(r.stdout || '');"
            "process.stderr.write(r.stderr || '');"
            "if (r.error) {{ console.error(r.error); process.exit(127); }}"
            "process.exit(r.status === null ? 1 : r.status);"
        )
        run_env = os.environ.copy()
        run_env["DSA_TEST_SHELL_CMD"] = cmd_str
        return subprocess.run(
            [node_bin, "-e", node_script],
            env=run_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    return subprocess.run(
        cmd_str,
        shell=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def quote_for_host_shell(arg: str) -> str:
    if os.name == "nt":
        escaped = arg.replace('"', '\\\\"')
        if escaped.endswith("\\\\"):
            escaped += "\\\\"
        return f'"{{escaped}}"'
    return shlex.quote(arg)


help_res = run_via_playwright_shell(backend_cmd + " --help")
if help_res.returncode != 0:
    raise AssertionError(
        f"backend command failed under shell:true (rc={{help_res.returncode}})\\n"
        f"CMD: {{backend_cmd}}\\nSTDOUT: {{help_res.stdout}}\\nSTDERR: {{help_res.stderr}}"
    )

runner_prefix = backend_cmd[: -len(uvicorn_suffix)]
probe_cmd = " ".join(
    [
        runner_prefix,
        quote_for_host_shell(probe_script),
        quote_for_host_shell(probe_report),
    ]
)
probe_res = run_via_playwright_shell(probe_cmd)
if probe_res.returncode != 0:
    raise AssertionError(
        f"backend probe failed under shell:true (rc={{probe_res.returncode}})\\n"
        f"CMD: {{probe_cmd}}\\nSTDOUT: {{probe_res.stdout}}\\nSTDERR: {{probe_res.stderr}}"
    )

capture_path.write_text(
    json.dumps(
        {{
            "backend_cmd": backend_cmd,
            "runner_path": os.environ.get("DSA_WEB_SMOKE_RUNNER", ""),
            "used_node_shell": bool(node_bin),
            "help_stdout_has_uvicorn": ("uvicorn" in help_res.stdout.lower()),
            "probe_stdout": probe_res.stdout,
            "caller_pythonutf8": os.environ.get("PYTHONUTF8"),
            "caller_pythonioencoding": os.environ.get("PYTHONIOENCODING"),
        }},
        ensure_ascii=False,
    ),
    encoding="utf-8",
)
PY
""",
        encoding="utf-8",
        newline="\n",
    )
    os.chmod(npm_shim, 0o755)

    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env["DSA_WEB_SMOKE_PYTHON"] = sys.executable
    env["TMPDIR"] = str(non_ascii_tmp)
    env["TEMP"] = str(non_ascii_tmp)
    env["TMP"] = str(non_ascii_tmp)
    env.pop("PYTHONUTF8", None)
    env.pop("PYTHONIOENCODING", None)
    if caller_encoding_mode == "cp1252":
        env["PYTHONUTF8"] = "0"
        env["PYTHONIOENCODING"] = "cp1252"

    completed = subprocess.run(
        [bash_bin, "scripts/web_auth_smoke.sh"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )

    assert completed.returncode == 0, (
        f"web_auth_smoke.sh failed under non-ASCII temp path "
        f"(mode={caller_encoding_mode}, rc={completed.returncode})\n"
        f"STDOUT:\n{completed.stdout}\nSTDERR:\n{completed.stderr}"
    )

    npm_capture = json.loads(npm_args_file.read_text(encoding="utf-8"))
    probe = json.loads(probe_report.read_text(encoding="utf-8"))

    if caller_encoding_mode == "unset":
        assert npm_capture["caller_pythonutf8"] is None
        assert npm_capture["caller_pythonioencoding"] is None
    else:
        assert npm_capture["caller_pythonutf8"] == "0"
        assert npm_capture["caller_pythonioencoding"] == "cp1252"

    assert "中文 冒烟 & 路径" in npm_capture["runner_path"]
    assert npm_capture["runner_path"].endswith("run_isolated.py")
    assert "中文 冒烟 & 路径" not in npm_capture["backend_cmd"]
    assert "DSA_WEB_SMOKE_RUNNER" in npm_capture["backend_cmd"]
    assert npm_capture["help_stdout_has_uvicorn"] is True
    assert "股票 冒烟 贵州茅台" in npm_capture["probe_stdout"]
    if node_bin:
        assert npm_capture["used_node_shell"] is True

    assert probe["utf8_mode"] == 1
    assert probe["pythonutf8_env"] == "1"
    assert probe["pythonioencoding_env"] == "utf-8"
    assert probe["database_exists"] is True
    assert probe["env_file_exists"] is True
    assert probe["seeded_row"] == ["600519", "贵州茅台", "浏览器冒烟测试报告"]

    workspace_dir = Path(probe["database_path"]).resolve().parent
    assert workspace_dir.is_relative_to(non_ascii_tmp.resolve())
    assert "中文 冒烟 & 路径" in str(workspace_dir)
    assert not workspace_dir.exists()


def test_web_auth_smoke_script_handles_percent_env_var_temp_path(tmp_path: Path) -> None:
    """scripts/web_auth_smoke.sh must not let Windows cmd.exe expand literal %USERNAME% in temp paths."""
    bash_bin = _find_posix_bash()
    if bash_bin is None:
        pytest.skip("POSIX bash is unavailable on this host")

    node_bin = shutil.which("node")

    percent_tmp = tmp_path / "qa %USERNAME% & 中文"
    percent_tmp.mkdir()

    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    probe_report = percent_tmp / "probe_report.json"
    probe_script = percent_tmp / "probe_percent.py"
    probe_script.write_text(
        """
import json
import os
import sqlite3
import sys
from pathlib import Path

db_path = Path(os.environ["DATABASE_PATH"])
env_file = Path(os.environ["ENV_FILE"])

with sqlite3.connect(str(db_path)) as conn:
    row = conn.execute(
        "SELECT code, name, analysis_summary FROM analysis_history WHERE query_id = 'browser-smoke'"
    ).fetchone()

leaked_launcher_keys = {
    k: os.environ[k]
    for k in ("DSA_WEB_SMOKE_PYTHON_EXE", "DSA_WEB_SMOKE_RUNNER", "DSA_WEB_SMOKE_BACKEND_CMD")
    if k in os.environ
}

payload = {
    "database_path": str(db_path),
    "database_exists": db_path.is_file(),
    "env_file_exists": env_file.is_file(),
    "seeded_row": list(row) if row else None,
    "leaked_launcher_keys": leaked_launcher_keys,
}
Path(sys.argv[1]).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
""".lstrip(),
        encoding="utf-8",
        newline="\n",
    )

    npm_args_file = tmp_path / "npm_capture_percent.json"
    npm_shim = fake_bin / "npm"
    npm_shim.write_text(
        f"""#!/bin/sh
set -eu
"{sys.executable}" -X utf8 - "$0" "$@" <<'PY'
import json
import os
import subprocess
import sys
from pathlib import Path

capture_path = Path({str(npm_args_file)!r})
probe_script = {str(probe_script)!r}
probe_report = {str(probe_report)!r}
node_bin = {node_bin!r}

backend_cmd = os.environ["DSA_WEB_SMOKE_BACKEND_CMD"]
uvicorn_suffix = " -m uvicorn server:app --host 127.0.0.1 --port 8000"
if not backend_cmd.endswith(uvicorn_suffix):
    raise AssertionError(f"unexpected backend command suffix: {{backend_cmd!r}}")


def run_via_playwright_shell(cmd_str: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    run_env = os.environ.copy()
    if extra_env:
        run_env.update(extra_env)
    if node_bin:
        node_script = (
            "const cp = require('child_process');"
            "const r = cp.spawnSync(process.env.DSA_TEST_SHELL_CMD, {{ shell: true, encoding: 'utf8' }});"
            "process.stdout.write(r.stdout || '');"
            "process.stderr.write(r.stderr || '');"
            "if (r.error) {{ console.error(r.error); process.exit(127); }}"
            "process.exit(r.status === null ? 1 : r.status);"
        )
        run_env["DSA_TEST_SHELL_CMD"] = cmd_str
        return subprocess.run(
            [node_bin, "-e", node_script],
            env=run_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    return subprocess.run(
        cmd_str,
        shell=True,
        env=run_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


help_res = run_via_playwright_shell(backend_cmd + " --help")
if help_res.returncode != 0:
    raise AssertionError(
        f"backend command failed under shell:true (rc={{help_res.returncode}})\\n"
        f"CMD: {{backend_cmd}}\\nSTDOUT: {{help_res.stdout}}\\nSTDERR: {{help_res.stderr}}"
    )

runner_prefix = backend_cmd[: -len(uvicorn_suffix)]
if os.name == "nt":
    probe_cmd = f'{{runner_prefix}} "%DSA_TEST_PROBE_SCRIPT%" "%DSA_TEST_PROBE_REPORT%"'
else:
    probe_cmd = f'{{runner_prefix}} "$DSA_TEST_PROBE_SCRIPT" "$DSA_TEST_PROBE_REPORT"'

probe_res = run_via_playwright_shell(
    probe_cmd,
    extra_env={{
        "DSA_TEST_PROBE_SCRIPT": probe_script,
        "DSA_TEST_PROBE_REPORT": probe_report,
    }},
)
if probe_res.returncode != 0:
    raise AssertionError(
        f"backend probe failed under shell:true (rc={{probe_res.returncode}})\\n"
        f"CMD: {{probe_cmd}}\\nSTDOUT: {{probe_res.stdout}}\\nSTDERR: {{probe_res.stderr}}"
    )

capture_path.write_text(
    json.dumps(
        {{
            "backend_cmd": backend_cmd,
            "python_exe": os.environ.get("DSA_WEB_SMOKE_PYTHON_EXE", ""),
            "runner_path": os.environ.get("DSA_WEB_SMOKE_RUNNER", ""),
            "used_node_shell": bool(node_bin),
            "help_stdout_has_uvicorn": ("uvicorn" in help_res.stdout.lower()),
        }},
        ensure_ascii=False,
    ),
    encoding="utf-8",
)
PY
""",
        encoding="utf-8",
        newline="\n",
    )
    os.chmod(npm_shim, 0o755)

    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env["DSA_WEB_SMOKE_PYTHON"] = sys.executable
    env["USERNAME"] = "expanded_user_should_not_appear"
    env["TMPDIR"] = str(percent_tmp)
    env["TEMP"] = str(percent_tmp)
    env["TMP"] = str(percent_tmp)

    completed = subprocess.run(
        [bash_bin, "scripts/web_auth_smoke.sh"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )

    assert completed.returncode == 0, (
        f"web_auth_smoke.sh failed under literal %USERNAME% temp path "
        f"(rc={completed.returncode})\nSTDOUT:\n{completed.stdout}\nSTDERR:\n{completed.stderr}"
    )

    npm_capture = json.loads(npm_args_file.read_text(encoding="utf-8"))
    probe = json.loads(probe_report.read_text(encoding="utf-8"))

    assert "%USERNAME%" not in npm_capture["backend_cmd"]
    assert "DSA_WEB_SMOKE_RUNNER" in npm_capture["backend_cmd"]
    assert "DSA_WEB_SMOKE_PYTHON_EXE" in npm_capture["backend_cmd"]
    assert "qa %USERNAME% & 中文" in npm_capture["runner_path"]
    assert npm_capture["runner_path"].endswith("run_isolated.py")
    assert npm_capture["help_stdout_has_uvicorn"] is True
    if node_bin:
        assert npm_capture["used_node_shell"] is True

    assert probe["database_exists"] is True
    assert probe["env_file_exists"] is True
    assert probe["seeded_row"] == ["600519", "贵州茅台", "浏览器冒烟测试报告"]
    assert probe["leaked_launcher_keys"] == {}

    workspace_dir = Path(probe["database_path"]).resolve().parent
    assert workspace_dir.is_relative_to(percent_tmp.resolve())
    assert "qa %USERNAME% & 中文" in str(workspace_dir)
    assert "expanded_user_should_not_appear" not in str(workspace_dir)
    assert not workspace_dir.exists()


def test_web_auth_smoke_script_rejects_question_mark_temp_path_before_db_write(tmp_path: Path) -> None:
    """On POSIX, TMPDIR containing '?' must fail fast before any SQLite file is created inside or outside workspace."""
    if os.name == "nt":
        pytest.skip("Windows NTFS forbids '?' in directory names")

    bash_bin = _find_posix_bash()
    if bash_bin is None:
        pytest.skip("POSIX bash is unavailable on this host")

    question_tmp = tmp_path / "dsa?smoke"
    question_tmp.mkdir()
    outside_truncated_target = tmp_path / "dsa"
    outside_truncated_target.write_bytes(b"preexisting-sentinel-outside-workspace")

    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    npm_invoked_marker = tmp_path / "npm_was_called"
    npm_shim = fake_bin / "npm"
    npm_shim.write_text(
        f"#!/bin/sh\necho called > '{npm_invoked_marker}'\nexit 99\n",
        encoding="utf-8",
        newline="\n",
    )
    os.chmod(npm_shim, 0o755)

    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
    env["DSA_WEB_SMOKE_PYTHON"] = sys.executable
    env["TMPDIR"] = str(question_tmp)
    env["TEMP"] = str(question_tmp)
    env["TMP"] = str(question_tmp)

    completed = subprocess.run(
        [bash_bin, "scripts/web_auth_smoke.sh"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )

    assert completed.returncode != 0
    assert "unsafe SQLite workspace path" in completed.stderr
    assert not npm_invoked_marker.exists()
    assert outside_truncated_target.read_bytes() == b"preexisting-sentinel-outside-workspace"
    assert list(question_tmp.iterdir()) == []


def test_web_auth_smoke_launcher_generator_rejects_sqlalchemy_truncated_db_path(tmp_path: Path) -> None:
    """The launcher generator in scripts/web_auth_smoke.sh must reject paths SQLAlchemy would truncate."""
    script_text = (REPO_ROOT / "scripts" / "web_auth_smoke.sh").read_text(encoding="utf-8")
    start_marker = 'PYTHONUTF8=1 PYTHONIOENCODING=utf-8 "$python_bin" -X utf8 - "$workspace" "$isolated_runner" <<\'PY\'\n'
    end_marker = "\nPY\n)"
    start = script_text.index(start_marker) + len(start_marker)
    end = script_text.index(end_marker, start)
    generator_code = script_text[start:end]

    runner_target = tmp_path / "should_not_be_written.py"
    for bad_workspace in ("/tmp/dsa?smoke/tmp.ABC123", "/tmp/dsa?mode=ro/tmp.ABC123"):
        completed = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", generator_code, bad_workspace, str(runner_target)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        assert completed.returncode != 0
        assert "unsafe SQLite workspace path" in completed.stderr
        assert not runner_target.exists()
