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
DSA_WEB_SMOKE_PASSWORD=$("$python_bin" -c 'import secrets; print(secrets.token_urlsafe(24))')
export DSA_WEB_SMOKE_PASSWORD

env_file="$workspace/.env"
cat > "$env_file" <<'EOF'
ADMIN_AUTH_ENABLED=true
STOCK_INDEX_REMOTE_UPDATE_ENABLED=false
SCHEDULE_ENABLED=false
SCHEDULE_RUN_IMMEDIATELY=false
STOCK_LIST=600519
EOF

# Build an explicit allowlist environment for both the seed step and uvicorn
# backend so caller-exported scheduler, LLM, and notification channel settings
# cannot leak into the smoke server.
clean_env=(
  "TZ=Asia/Shanghai"
  "DATABASE_PATH=$workspace/smoke.db"
  "ENV_FILE=$env_file"
  "LOG_DIR=$workspace/logs"
  "ADMIN_AUTH_ENABLED=true"
  "STOCK_INDEX_REMOTE_UPDATE_ENABLED=false"
  "SCHEDULE_ENABLED=false"
  "SCHEDULE_RUN_IMMEDIATELY=false"
  "DSA_RUNTIME_SCHEDULER_SUPPRESS_START=true"
  "DSA_RUNTIME_SCHEDULER_FORCE_ENABLED=false"
  "DSA_RUNTIME_SCHEDULER_RUN_IMMEDIATELY=false"
  "DSA_AKSHARE_WARMUP_SUPPRESS=true"
  "DSA_AKSHARE_NAME_CACHE_PATH=$workspace/cache/akshare_name_map.json"
)

for var in \
  PATH HOME USER LOGNAME TMPDIR TEMP TMP LANG LC_ALL LC_CTYPE \
  LD_LIBRARY_PATH DYLD_LIBRARY_PATH DYLD_FALLBACK_LIBRARY_PATH \
  VIRTUAL_ENV CONDA_PREFIX PYTHONHOME PYTHONPATH PYTHONUTF8 PYTHONIOENCODING \
  SYSTEMROOT WINDIR COMSPEC PATHEXT USERPROFILE APPDATA LOCALAPPDATA; do
  if [[ -n "${!var:-}" ]]; then
    clean_env+=("$var=${!var}")
  fi
done

isolated_runner="$workspace/run_isolated.sh"
"$python_bin" - "$isolated_runner" "${clean_env[@]}" <<'PY'
import os
import shlex
import sys
from pathlib import Path

runner_path = Path(sys.argv[1])
env_items = sys.argv[2:]
env_args = " ".join(shlex.quote(item) for item in env_items)
runner_path.write_text(
    f"#!/bin/sh\nexec env -i {env_args} \"$@\"\n",
    encoding="utf-8",
    newline="\n",
)
os.chmod(runner_path, 0o700)
PY

DSA_WEB_SMOKE_BACKEND_CMD="$(
  "$python_bin" -c 'import shlex, sys; print(" ".join(shlex.quote(a) for a in sys.argv[1:]))' \
    "$isolated_runner" "$python_bin" -m uvicorn server:app --host 127.0.0.1 --port 8000
)"
export DSA_WEB_SMOKE_BACKEND_CMD

"$isolated_runner" \
  "DSA_WEB_SMOKE_PASSWORD=$DSA_WEB_SMOKE_PASSWORD" \
  "DSA_WEB_SMOKE_REPORT_DATE=$DSA_WEB_SMOKE_REPORT_DATE" \
  "$python_bin" - <<'PY'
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

# Submission itself may involve an external model. The fixture suite covers
# that interaction, while this lane exercises authenticated local reads.
CI=1 npm run --prefix apps/dsa-web test:smoke -- smoke.spec.ts report-markdown.spec.ts \
  --workers=1 --output=test-results/auth-smoke --grep-invert 'starts a request' "$@"
