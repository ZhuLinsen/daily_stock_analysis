#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

log() {
  echo "$1"
}

PYTHON_BIN="${PYTHON_BIN:-}"
if [[ -z "${PYTHON_BIN}" ]]; then
  if command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="python3"
  else
    PYTHON_BIN="python"
  fi
fi

if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
  echo "Python not found. Please install Python 3.10+ and retry."
  exit 1
fi

log "Building React UI (static assets)..."
pushd "${ROOT_DIR}/apps/dsa-web" >/dev/null
if [[ ! -d node_modules ]]; then
  npm install
fi
npm run build
popd >/dev/null

log "Verifying static asset references (source)..."
"${PYTHON_BIN}" "${SCRIPT_DIR}/check_static_assets.py" "${ROOT_DIR}/static"

log "Building backend executable..."
if ! "${PYTHON_BIN}" -m PyInstaller --version >/dev/null 2>&1; then
  "${PYTHON_BIN}" -m pip install pyinstaller
fi

log "Installing backend dependencies..."
if ! "${PYTHON_BIN}" -m pip install -r "${ROOT_DIR}/requirements.txt"; then
  log "Backend dependency installation failed. Retrying without the pip cache."
  "${PYTHON_BIN}" -m pip install --no-cache-dir -r "${ROOT_DIR}/requirements.txt"
fi

log "Checking python-multipart availability..."
"${PYTHON_BIN}" -c "import multipart, multipart.multipart"

log "Checking built-in screening engine availability..."
"${PYTHON_BIN}" -c "import src.services.screening.pipeline"

log "Checking Futu SDK availability..."
"${PYTHON_BIN}" -c "import futu"

log "Checking fin_primitives availability..."
"${PYTHON_BIN}" -c "import fin_primitives"

log "Checking MiniRacer JavaScript runtime..."
"${PYTHON_BIN}" -c "from py_mini_racer import MiniRacer; assert MiniRacer().eval('1 + 1') == 2"

if [[ -d "${ROOT_DIR}/dist/backend" ]]; then
  rm -rf "${ROOT_DIR}/dist/backend"
fi
mkdir -p "${ROOT_DIR}/dist/backend"

if [[ -d "${ROOT_DIR}/dist/stock_analysis" ]]; then
  rm -rf "${ROOT_DIR}/dist/stock_analysis"
fi

if [[ -d "${ROOT_DIR}/build/stock_analysis" ]]; then
  rm -rf "${ROOT_DIR}/build/stock_analysis"
fi

hidden_imports=(
  "multipart"
  "multipart.multipart"
  "json_repair"
  # Transitive runtime dependency of tavily-python (Issue #537)
  "tiktoken"
  "tiktoken_ext"
  "tiktoken_ext.openai_public"
  "api"
  "api.app"
  "api.deps"
  "api.v1"
  "api.v1.router"
  "api.v1.endpoints"
  "api.v1.endpoints.analysis"
  "api.v1.endpoints.history"
  "api.v1.endpoints.stocks"
  "api.v1.endpoints.health"
  "api.v1.endpoints.screening"
  "api.v1.schemas"
  "api.v1.schemas.analysis"
  "api.v1.schemas.history"
  "api.v1.schemas.stocks"
  "api.v1.schemas.common"
  "api.middlewares"
  "api.middlewares.error_handler"
  "src.services"
  "src.services.task_queue"
  "src.services.analysis_service"
  "src.services.history_service"
  "src.services.screening_service"
  "src.services.screening"
  "src.services.screening.pipeline"
  "fin_primitives"
  "uvicorn.logging"
  "uvicorn.loops"
  "uvicorn.loops.auto"
  "uvicorn.protocols"
  "uvicorn.protocols.http"
  "uvicorn.protocols.http.auto"
  "uvicorn.protocols.websockets"
  "uvicorn.protocols.websockets.auto"
  "uvicorn.lifespan"
  "uvicorn.lifespan.on"
)

hidden_import_args=()
for module in "${hidden_imports[@]}"; do
  hidden_import_args+=("--hidden-import=${module}")
done

pushd "${ROOT_DIR}" >/dev/null
cmd=("${PYTHON_BIN}" -m PyInstaller --name stock_analysis --onedir --noconfirm --noconsole --runtime-hook "${SCRIPT_DIR}/pyinstaller_runtime_compat.py" --add-data "static:static" --add-data "strategies:strategies" --add-data "templates:templates" --add-data "src/assets/share_image:src/assets/share_image" --collect-data tiktoken --collect-data akshare --collect-data fxmacrodata_public)
cmd+=("--collect-all" "src.services.screening")
cmd+=("--collect-all" "futu")
cmd+=("--collect-all" "py_mini_racer")
cmd+=("--collect-all" "fin_primitives")
cmd+=("--exclude-module" "litellm" "--exclude-module" "openai" "--exclude-module" "orjson")
cmd+=("--add-data" "src/services/screening/strategies:src/services/screening/strategies")
cmd+=("${hidden_import_args[@]}" "main.py")

echo "Running: ${cmd[*]}"
"${cmd[@]}"
popd >/dev/null

cp -R "${ROOT_DIR}/dist/stock_analysis" "${ROOT_DIR}/dist/backend/stock_analysis"

packaged_root="${ROOT_DIR}/dist/backend/stock_analysis"

log "Normalizing macOS ad-hoc signatures before the packaged backend is executed..."
bash "${SCRIPT_DIR}/macos-signature-audit.sh" normalize "${packaged_root}"
bash "${SCRIPT_DIR}/macos-signature-audit.sh" check "${packaged_root}"

log "Verifying packaged runtime imports..."
packaged_entry="${packaged_root}/stock_analysis"
if [[ ! -x "${packaged_entry}" ]]; then
  echo "ERROR: packaged backend entrypoint not found or not executable: ${packaged_entry}."
  exit 1
fi

# 先校验可执行文件可启动（不进入业务流程的参数），再检查冻结产物中的关键依赖。
if ! "${packaged_entry}" --help >/tmp/dsa-packaged-help.log 2>&1; then
  echo "ERROR: packaged backend help startup check failed."
  cat /tmp/dsa-packaged-help.log
  exit 1
fi

for module in src.services.screening.pipeline futu py_mini_racer; do
  if DSA_PACKAGED_IMPORT_PROBE="${module}" "${packaged_entry}" >/tmp/dsa-packaged-import.log 2>&1; then
    cat /tmp/dsa-packaged-import.log
  else
    echo "ERROR: packaged backend artifact cannot import ${module}."
    cat /tmp/dsa-packaged-import.log
    exit 1
  fi
done

# Building the agent tool registry reads the FXMacroData operation catalogue
# bundled via --collect-data, so probe it in the packaged artifact as well.
if DSA_PACKAGED_IMPORT_PROBE="src.agent.factory" "${packaged_entry}" >/tmp/dsa-packaged-import.log 2>&1; then
  cat /tmp/dsa-packaged-import.log
else
  echo "ERROR: packaged backend artifact cannot build the agent tool registry."
  cat /tmp/dsa-packaged-import.log
  exit 1
fi

if DSA_PACKAGED_IMPORT_PROBE="fin_primitives" "${packaged_entry}" >/tmp/dsa-packaged-import.log 2>&1; then
  cat /tmp/dsa-packaged-import.log
else
  echo "ERROR: packaged backend artifact cannot import fin_primitives."
  cat /tmp/dsa-packaged-import.log
  exit 1
fi

log "Verifying packaged SQLite WAL backup helper..."
wal_smoke_dir="$(mktemp -d "${TMPDIR:-/tmp}/dsa-wal-smoke.XXXXXX")"
if ! "${PYTHON_BIN}" - "${wal_smoke_dir}/src.db" "${wal_smoke_dir}/empty.db" <<'PY'
import os, shutil, sqlite3, sys
src_db, empty_db = sys.argv[1], sys.argv[2]
raw_db = src_db + ".seed"
conn = sqlite3.connect(raw_db)
try:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE items (code TEXT PRIMARY KEY, note TEXT)")
    conn.execute("INSERT INTO items VALUES ('600519', 'base')")
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("INSERT INTO items VALUES ('000001', 'wal-only')")
    conn.commit()
    wal_path = raw_db + "-wal"
    if not os.path.exists(wal_path) or os.path.getsize(wal_path) <= 0:
        raise RuntimeError("Expected non-empty WAL file for smoke fixture")
    shutil.copyfile(raw_db, src_db)
    shutil.copyfile(wal_path, src_db + "-wal")
finally:
    conn.close()
conn2 = sqlite3.connect(empty_db)
try:
    conn2.execute("CREATE TABLE items (code TEXT PRIMARY KEY, note TEXT)")
    conn2.commit()
finally:
    conn2.close()
PY
then
  rm -rf "${wal_smoke_dir}"
  echo "ERROR: failed to create macOS SQLite WAL smoke fixture."
  exit 1
fi

if ! DSA_SQLITE_BACKUP_HELPER=1 \
  DSA_SQLITE_BACKUP_SRC="${wal_smoke_dir}/src.db" \
  DSA_SQLITE_BACKUP_DST="${wal_smoke_dir}/dst.db" \
  DSA_SQLITE_BACKUP_READONLY=0 \
  "${packaged_entry}" --dsa-internal-sqlite-helper >/tmp/dsa-packaged-wal-helper.log 2>&1; then
  rm -rf "${wal_smoke_dir}"
  echo "ERROR: packaged SQLite WAL backup helper failed."
  cat /tmp/dsa-packaged-wal-helper.log
  exit 1
fi

empty_out="$(DSA_SQLITE_EMPTY_CHECK_HELPER=1 DSA_SQLITE_CHECK_DB="${wal_smoke_dir}/empty.db" "${packaged_entry}" --dsa-internal-sqlite-helper 2>&1)"
if [[ "${empty_out}" != "DSA_SQLITE_EMPTY_CHECK_OK:empty" ]]; then
  rm -rf "${wal_smoke_dir}"
  echo "ERROR: packaged SQLite empty-check helper failed on empty DB: ${empty_out}"
  exit 1
fi
non_empty_rc=0
non_empty_out="$(DSA_SQLITE_EMPTY_CHECK_HELPER=1 DSA_SQLITE_CHECK_DB="${wal_smoke_dir}/dst.db" "${packaged_entry}" --dsa-internal-sqlite-helper 2>&1)" || non_empty_rc=$?
if [[ "${non_empty_rc}" -ne 10 || "${non_empty_out}" != "DSA_SQLITE_EMPTY_CHECK_OK:non_empty" ]]; then
  rm -rf "${wal_smoke_dir}"
  echo "ERROR: packaged SQLite empty-check helper expected rc=10/non_empty, got rc=${non_empty_rc} out=${non_empty_out}"
  exit 1
fi

if ! "${PYTHON_BIN}" - "${wal_smoke_dir}/dst.db" <<'PY'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
try:
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    rows = conn.execute("SELECT code, note FROM items ORDER BY code").fetchall()
    assert rows == [("000001", "wal-only"), ("600519", "base")], f"unexpected rows: {rows}"
finally:
    conn.close()
PY
then
  rm -rf "${wal_smoke_dir}"
  echo "ERROR: packaged SQLite WAL backup helper output verification failed."
  exit 1
fi
rm -rf "${wal_smoke_dir}"

log "Verifying packaged AkShare calendar data..."
packaged_akshare_calendar="${packaged_root}/_internal/akshare/file_fold/calendar.json"
if [[ ! -f "${packaged_akshare_calendar}" ]]; then
  packaged_akshare_calendar="${packaged_root}/akshare/file_fold/calendar.json"
fi
if [[ ! -f "${packaged_akshare_calendar}" ]]; then
  echo "ERROR: packaged AkShare calendar data not found under ${packaged_root}."
  exit 1
fi

log "Verifying static asset references (packaged)..."
packaged_static="${ROOT_DIR}/dist/backend/stock_analysis/_internal/static"
if [[ ! -d "${packaged_static}" ]]; then
  packaged_static="${ROOT_DIR}/dist/backend/stock_analysis/static"
fi
if [[ -d "${packaged_static}" ]]; then
  "${PYTHON_BIN}" "${SCRIPT_DIR}/check_static_assets.py" "${packaged_static}"
else
  log "WARNING: could not locate packaged static directory under dist/backend/stock_analysis; skipping post-package check."
fi

log "Verifying packaged built-in strategies..."
source_strategy_count="$(find "${ROOT_DIR}/strategies" -maxdepth 1 -type f -name '*.yaml' | wc -l | tr -d '[:space:]')"
packaged_strategies="${ROOT_DIR}/dist/backend/stock_analysis/_internal/strategies"
if [[ ! -d "${packaged_strategies}" ]]; then
  packaged_strategies="${ROOT_DIR}/dist/backend/stock_analysis/strategies"
fi
if [[ ! -d "${packaged_strategies}" ]]; then
  echo "ERROR: packaged strategies directory not found under dist/backend/stock_analysis."
  exit 1
fi
packaged_strategy_count="$(find "${packaged_strategies}" -maxdepth 1 -type f -name '*.yaml' | wc -l | tr -d '[:space:]')"
if [[ "${packaged_strategy_count}" != "${source_strategy_count}" ]]; then
  echo "ERROR: packaged strategies count mismatch: expected ${source_strategy_count}, got ${packaged_strategy_count}."
  exit 1
fi

log "Verifying packaged screening strategies..."
source_screening_strategy_count="$(find "${ROOT_DIR}/src/services/screening/strategies" -maxdepth 1 -type f -name '*.yaml' | wc -l | tr -d '[:space:]')"
packaged_screening_strategies="${ROOT_DIR}/dist/backend/stock_analysis/_internal/src/services/screening/strategies"
if [[ ! -d "${packaged_screening_strategies}" ]]; then
  packaged_screening_strategies="${ROOT_DIR}/dist/backend/stock_analysis/src/services/screening/strategies"
fi
if [[ ! -d "${packaged_screening_strategies}" ]]; then
  echo "ERROR: packaged screening strategies directory not found under dist/backend/stock_analysis."
  exit 1
fi
packaged_screening_strategy_count="$(find "${packaged_screening_strategies}" -maxdepth 1 -type f -name '*.yaml' | wc -l | tr -d '[:space:]')"
if [[ "${packaged_screening_strategy_count}" != "${source_screening_strategy_count}" ]]; then
  echo "ERROR: packaged screening strategies count mismatch: expected ${source_screening_strategy_count}, got ${packaged_screening_strategy_count}."
  exit 1
fi

log "Verifying packaged Jinja2 templates..."
packaged_templates="${ROOT_DIR}/dist/backend/stock_analysis/_internal/templates"
if [[ ! -d "${packaged_templates}" ]]; then
  packaged_templates="${ROOT_DIR}/dist/backend/stock_analysis/templates"
fi
if [[ ! -d "${packaged_templates}" ]]; then
  echo "ERROR: packaged templates directory not found under dist/backend/stock_analysis."
  exit 1
fi
for required_template in email_report.html.j2 report_markdown.j2; do
  if [[ ! -f "${packaged_templates}/${required_template}" ]]; then
    echo "ERROR: packaged template missing under dist/backend/stock_analysis: templates/${required_template}."
    exit 1
  fi
done

log "Backend build completed."
