#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
workspace=$(mktemp -d)
if command -v cygpath >/dev/null 2>&1; then
  workspace=$(cygpath -m "$workspace")
fi
trap 'rm -rf -- "$workspace"' EXIT

python_bin="${DSA_WEB_SMOKE_PYTHON:-}"
if [[ -z "$python_bin" ]]; then
  if command -v python >/dev/null 2>&1; then
    python_bin="$(command -v python)"
  else
    python_bin="$(command -v python3)"
  fi
fi

export TZ=Asia/Shanghai
export DSA_WEB_SMOKE_REPORT_DATE=2026-01-02
DSA_WEB_SMOKE_PASSWORD=$(PYTHONUTF8=1 PYTHONIOENCODING=utf-8 "$python_bin" -c 'import secrets, sys; sys.stdout.write(secrets.token_urlsafe(24))')
DSA_WEB_SMOKE_PASSWORD="${DSA_WEB_SMOKE_PASSWORD%$'\r'}"
export DSA_WEB_SMOKE_PASSWORD

env_file="$workspace/.env"
cat > "$env_file" <<'EOF'
ADMIN_AUTH_ENABLED=true
STOCK_INDEX_REMOTE_UPDATE_ENABLED=false
SCHEDULE_ENABLED=false
SCHEDULE_RUN_IMMEDIATELY=false
STOCK_LIST=600519
EOF

# Generate a cross-platform Python launcher that builds an explicit allowlist
# environment (preserving native Windows/POSIX PATH and runtime variables) and
# outputs a shell-ready command compatible with both POSIX /bin/sh and Windows
# cmd.exe (used by Playwright webServer with shell: true).
isolated_runner="$workspace/run_isolated.py"
DSA_WEB_SMOKE_BACKEND_CMD="$(
  PYTHONUTF8=1 PYTHONIOENCODING=utf-8 "$python_bin" -X utf8 - "$workspace" "$isolated_runner" <<'PY'
import json
import os
import shlex
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

workspace_dir = os.path.abspath(sys.argv[1])
runner_path = os.path.abspath(sys.argv[2])

allowlist_keys = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "LD_LIBRARY_PATH",
    "DYLD_LIBRARY_PATH",
    "DYLD_FALLBACK_LIBRARY_PATH",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "PYTHONHOME",
    "PYTHONPATH",
    "PYTHONUTF8",
    "PYTHONIOENCODING",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
)

clean_env = {}
for key in allowlist_keys:
    value = os.environ.get(key)
    if value:
        clean_env[key] = value

clean_env.update(
    {
        "TZ": "Asia/Shanghai",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "DATABASE_PATH": os.path.join(workspace_dir, "smoke.db"),
        "ENV_FILE": os.path.join(workspace_dir, ".env"),
        "LOG_DIR": os.path.join(workspace_dir, "logs"),
        "ADMIN_AUTH_ENABLED": "true",
        "STOCK_INDEX_REMOTE_UPDATE_ENABLED": "false",
        "SCHEDULE_ENABLED": "false",
        "SCHEDULE_RUN_IMMEDIATELY": "false",
        "DSA_RUNTIME_SCHEDULER_SUPPRESS_START": "true",
        "DSA_RUNTIME_SCHEDULER_FORCE_ENABLED": "false",
        "DSA_RUNTIME_SCHEDULER_RUN_IMMEDIATELY": "false",
        "DSA_AKSHARE_WARMUP_SUPPRESS": "true",
        "DSA_AKSHARE_NAME_CACHE_PATH": os.path.join(
            workspace_dir, "cache", "akshare_name_map.json"
        ),
    }
)

runner_source = f"""# -*- coding: utf-8 -*-
import os
import subprocess
import sys

CLEAN_ENV = {json.dumps(clean_env, ensure_ascii=False)}


def main() -> int:
    env = dict(CLEAN_ENV)
    args = sys.argv[1:]
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token == "--":
            idx += 1
            break
        if "=" in token and not token.startswith("-"):
            key, value = token.split("=", 1)
            if key.isidentifier():
                env[key] = value
                idx += 1
                continue
        break
    cmd = args[idx:]
    if not cmd:
        raise SystemExit("run_isolated.py requires Python arguments to execute")
    full_cmd = [sys.executable, *cmd]
    if os.name == "posix":
        os.execve(sys.executable, full_cmd, env)
    completed = subprocess.run(full_cmd, env=env)
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
"""

Path(runner_path).write_text(runner_source, encoding="utf-8", newline="\n")
try:
    os.chmod(runner_path, 0o700)
except OSError:
    pass


def format_shell_command(args: list[str]) -> str:
    if os.name == "nt":
        def quote_cmd(arg: str, force: bool = False) -> str:
            if (
                force
                or not arg
                or not arg.isascii()
                or any(ch in arg for ch in ' \t&|<>()^;,"')
            ):
                escaped = arg.replace('"', '\\"')
                if escaped.endswith("\\"):
                    escaped += "\\"
                return f'"{escaped}"'
            return arg

        return " ".join(
            quote_cmd(arg, force=(idx == 0 or os.path.sep in arg or "/" in arg))
            for idx, arg in enumerate(args)
        )
    return " ".join(shlex.quote(arg) for arg in args)


python_exe = os.path.abspath(sys.executable)
backend_cmd = format_shell_command(
    [
        python_exe,
        "-X",
        "utf8",
        runner_path,
        "-m",
        "uvicorn",
        "server:app",
        "--host",
        "127.0.0.1",
        "--port",
        "8000",
    ]
)
sys.stdout.write(backend_cmd)
PY
)"
DSA_WEB_SMOKE_BACKEND_CMD="${DSA_WEB_SMOKE_BACKEND_CMD%$'\r'}"
export DSA_WEB_SMOKE_BACKEND_CMD

PYTHONUTF8=1 PYTHONIOENCODING=utf-8 "$python_bin" -X utf8 "$isolated_runner" \
  "DSA_WEB_SMOKE_PASSWORD=$DSA_WEB_SMOKE_PASSWORD" \
  "DSA_WEB_SMOKE_REPORT_DATE=$DSA_WEB_SMOKE_REPORT_DATE" \
  -- - <<'PY'
import json
import os
from datetime import datetime

from src.auth import set_initial_password
from src.storage import AnalysisHistory, DatabaseManager

error = set_initial_password(os.environ["DSA_WEB_SMOKE_PASSWORD"])
if error:
    raise RuntimeError(error)
with DatabaseManager.get_instance().get_session() as session:
    session.add(AnalysisHistory(
        query_id="browser-smoke", code="600519", name="贵州茅台",
        report_type="detailed", sentiment_score=75, operation_advice="持有",
        trend_prediction="看多", analysis_summary="浏览器冒烟测试报告",
        raw_result=json.dumps({"analysis_summary": "浏览器冒烟测试报告"}, ensure_ascii=False),
        created_at=datetime.fromisoformat(os.environ["DSA_WEB_SMOKE_REPORT_DATE"] + "T12:00:00"),
    ))
    session.commit()
PY

# Pin the Vite dev server to same-origin API requests so caller-exported
# VITE_API_URL or apps/dsa-web/.env.local cannot redirect browser traffic away
# from the isolated smoke backend.
unset VITE_API_URL
export DSA_WEB_SMOKE_SAME_ORIGIN_API=true

# Submission itself may involve an external model. The fixture suite covers
# that interaction, while this lane exercises authenticated local reads.
CI=1 npm run --prefix apps/dsa-web test:smoke -- smoke.spec.ts report-markdown.spec.ts \
  --workers=1 --output=test-results/auth-smoke --grep-invert 'starts a request' "$@"
