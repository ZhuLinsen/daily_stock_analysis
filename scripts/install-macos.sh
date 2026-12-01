#!/usr/bin/env bash
set -euo pipefail

REPO="ZhuLinsen/daily_stock_analysis"
APP_NAME="Daily Stock Analysis"
APP_BUNDLE="${APP_NAME}.app"
INSTALL_DIR="/Applications"
REQUESTED_VERSION=""
REQUESTED_ARCH=""
NO_OPEN=0
DRY_RUN=0
RELEASE_JSON=""

usage() {
  cat <<'EOF'
Usage: install-macos.sh [options]

Download, SHA-256 verify, and install the official macOS Desktop DMG from GitHub Releases.
Downloading via curl avoids browser com.apple.quarantine prompts and auto-selects arm64 vs x64.

Options:
  --version <tag>   Install a specific release tag (for example v3.36.0; default: latest)
  --arch <arch>     Force target architecture: arm64 or x64 (default: auto-detect)
  --dir <path>      Destination directory for the .app bundle (default: /Applications)
  --no-open         Do not launch the app after installation
  --dry-run         Resolve release metadata and print the install plan without downloading
  -h, --help        Show this help message
EOF
}

log() {
  echo "[dsa-install] $*"
}

die() {
  echo "[dsa-install] ERROR: $*" >&2
  exit 1
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version)
      [[ $# -ge 2 ]] || die "--version requires a value"
      REQUESTED_VERSION="$2"
      shift 2
      ;;
    --version=*)
      REQUESTED_VERSION="${1#*=}"
      shift
      ;;
    --arch)
      [[ $# -ge 2 ]] || die "--arch requires a value (arm64 or x64)"
      REQUESTED_ARCH="$2"
      shift 2
      ;;
    --arch=*)
      REQUESTED_ARCH="${1#*=}"
      shift
      ;;
    --dir)
      [[ $# -ge 2 ]] || die "--dir requires a directory path"
      INSTALL_DIR="$2"
      shift 2
      ;;
    --dir=*)
      INSTALL_DIR="${1#*=}"
      shift
      ;;
    --no-open)
      NO_OPEN=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[dsa-install] ERROR: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

ensure_macos() {
  local os_name
  os_name="$(uname -s)"
  if [[ "${os_name}" != "Darwin" ]]; then
    die "This installer only supports macOS (detected: ${os_name})."
  fi
}

ensure_app_not_running() {
  if command -v pgrep >/dev/null 2>&1 && pgrep -x "${APP_NAME}" >/dev/null 2>&1; then
    die "${APP_NAME} is currently running. Please quit the app first and re-run this installer."
  fi
}

detect_arch() {
  if [[ -n "${REQUESTED_ARCH}" ]]; then
    case "${REQUESTED_ARCH}" in
      arm64|x64)
        echo "${REQUESTED_ARCH}"
        return 0
        ;;
      *)
        die "Unsupported --arch '${REQUESTED_ARCH}'. Use arm64 or x64."
        ;;
    esac
  fi

  local machine translated
  machine="$(uname -m)"
  case "${machine}" in
    arm64|aarch64)
      echo "arm64"
      ;;
    x86_64)
      translated="$(sysctl -n sysctl.proc_translated 2>/dev/null || echo 0)"
      if [[ "${translated}" == "1" ]]; then
        echo "[dsa-install] Detected Rosetta 2 on Apple Silicon; selecting native arm64 build." >&2
        echo "arm64"
      else
        echo "x64"
      fi
      ;;
    *)
      die "Unsupported macOS architecture: ${machine}"
      ;;
  esac
}

fetch_release_json() {
  local api_url="$1"
  command -v curl >/dev/null 2>&1 || die "curl is required."
  curl -fsSL --retry 3 --connect-timeout 15 \
    -H "Accept: application/vnd.github+json" \
    -H "User-Agent: daily-stock-analysis-macos-installer" \
    "${api_url}"
}

resolve_release_tag() {
  local tag=""
  if [[ -n "${REQUESTED_VERSION}" ]]; then
    tag="v${REQUESTED_VERSION#v}"
  else
    local api_url="https://api.github.com/repos/${REPO}/releases/latest"
    RELEASE_JSON="$(fetch_release_json "${api_url}")" \
      || die "Failed to query latest GitHub Release from ${api_url}."

    tag="$(printf '%s' "${RELEASE_JSON}" \
      | grep -oE '"tag_name"[[:space:]]*:[[:space:]]*"[^"]+"' \
      | head -n 1 \
      | sed -E 's/.*"([^"]+)"$/\1/')"
    [[ -n "${tag}" ]] || die "Could not parse tag_name from GitHub Release API response."
  fi

  if [[ ! "${tag}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$ ]]; then
    die "Invalid release tag format: ${tag}"
  fi
  RELEASE_TAG="${tag}"
}

extract_expected_sha256() {
  local sums_file="$1"
  local target_name="$2"
  awk -v target="${target_name}" '
    {
      gsub(/\r$/, "", $0)
      hash = $1
      sub(/^[^[:space:]]+[[:space:]]+/, "", $0)
      sub(/^\*/, "", $0)
      if ($0 == target) {
        print tolower(hash)
        exit
      }
    }
  ' "${sums_file}"
}

extract_release_asset_sha256() {
  local json_file="$1"
  local target_name="$2"
  awk -v target="${target_name}" '
    function flush_asset() {
      if (cur_name == target) {
        d = tolower(cur_digest)
        if (substr(d, 1, 7) == "sha256:") {
          h = substr(d, 8)
          if (h ~ /^[0-9a-f]{64}$/) {
            print h
            found = 1
            exit
          }
        }
      }
    }
    BEGIN {
      in_str = 0
      esc = 0
      tok = ""
      brace = 0
      bracket = 0
      in_assets = 0
      assets_bracket = 0
      asset_brace = 0
      await_assets_array = 0
      expect_val = 0
      last_key = ""
      cur_name = ""
      cur_digest = ""
      found = 0
    }
    {
      line = $0 "\n"
      n = length(line)
      for (i = 1; i <= n; i++) {
        c = substr(line, i, 1)
        if (in_str) {
          if (esc) {
            tok = tok c
            esc = 0
          } else if (c == "\\") {
            esc = 1
          } else if (c == "\"") {
            in_str = 0
            if (!in_assets && brace == 1 && !expect_val) {
              last_key = tok
            } else if (in_assets && brace == asset_brace) {
              if (!expect_val) {
                last_key = tok
              } else {
                if (last_key == "name") cur_name = tok
                else if (last_key == "digest") cur_digest = tok
                expect_val = 0
                last_key = ""
              }
            } else if (expect_val && !in_assets && brace == 1) {
              expect_val = 0
              last_key = ""
            }
            tok = ""
          } else {
            tok = tok c
          }
          continue
        }

        if (c == "\"") {
          in_str = 1
          tok = ""
          continue
        }
        if (c == ":") {
          if (!in_assets && brace == 1 && last_key == "assets") {
            await_assets_array = 1
          }
          if ((!in_assets && brace == 1) || (in_assets && brace == asset_brace)) {
            expect_val = 1
          }
          continue
        }
        if (c == "[") {
          bracket++
          if (await_assets_array) {
            in_assets = 1
            assets_bracket = bracket
            asset_brace = brace + 1
            await_assets_array = 0
            expect_val = 0
            last_key = ""
          }
          continue
        }
        if (c == "]") {
          if (in_assets && bracket == assets_bracket) {
            in_assets = 0
            assets_bracket = 0
            asset_brace = 0
          }
          bracket--
          continue
        }
        if (c == "{") {
          brace++
          if (in_assets && brace == asset_brace) {
            cur_name = ""
            cur_digest = ""
            last_key = ""
            expect_val = 0
          }
          continue
        }
        if (c == "}") {
          if (in_assets && brace == asset_brace) {
            flush_asset()
            cur_name = ""
            cur_digest = ""
            last_key = ""
            expect_val = 0
          }
          brace--
          continue
        }
        if (c == ",") {
          if ((!in_assets && brace == 1) || (in_assets && brace == asset_brace)) {
            expect_val = 0
            last_key = ""
            await_assets_array = 0
          }
          continue
        }
      }
    }
  ' "${json_file}"
}

resolve_target_user_home() {
  if [[ -n "${SUDO_USER:-}" ]] && [[ "${SUDO_USER}" != "root" ]] && [[ "${SUDO_USER}" =~ ^[A-Za-z0-9._-]+$ ]]; then
    local sudo_home=""
    if command -v dscl >/dev/null 2>&1; then
      sudo_home="$(dscl . -read "/Users/${SUDO_USER}" NFSHomeDirectory 2>/dev/null | awk '{print $2}' || true)"
    fi
    if [[ -z "${sudo_home}" ]] && [[ -d "/Users/${SUDO_USER}" ]]; then
      sudo_home="/Users/${SUDO_USER}"
    fi
    if [[ -n "${sudo_home}" ]] && [[ -d "${sudo_home}" ]]; then
      printf '%s\n' "${sudo_home}"
      return 0
    fi
  fi
  printf '%s\n' "${HOME}"
}

resolve_macos_user_data_dir() {
  if [[ -n "${DSA_MACOS_USER_DATA_DIR:-}" ]]; then
    printf '%s\n' "${DSA_MACOS_USER_DATA_DIR}"
    return 0
  fi
  local user_home primary legacy_pkg
  user_home="$(resolve_target_user_home)"
  primary="${user_home}/Library/Application Support/${APP_NAME}"
  legacy_pkg="${user_home}/Library/Application Support/daily-stock-analysis-desktop"
  if [[ ! -d "${primary}" ]] && [[ -d "${legacy_pkg}" ]]; then
    printf '%s\n' "${legacy_pkg}"
  else
    printf '%s\n' "${primary}"
  fi
}

resolve_python3_sqlite_bin() {
  local py_bin
  py_bin="$(command -v python3 2>/dev/null || true)"
  [[ -n "${py_bin}" ]] || return 1
  # On real macOS without Xcode Command Line Tools, /usr/bin/python3 is a stub
  # shim that opens a GUI install prompt instead of executing Python.
  if [[ "${py_bin}" == "/usr/bin/python3" && -x /usr/bin/xcode-select ]]; then
    /usr/bin/xcode-select -p >/dev/null 2>&1 || return 1
  fi
  printf '%s\n' "${py_bin}"
  return 0
}

should_run_as_sudo_user() {
  [[ -n "${SUDO_USER:-}" ]] \
    && [[ "${SUDO_USER}" != "root" ]] \
    && [[ "$(id -u)" -eq 0 ]] \
    && command -v sudo >/dev/null 2>&1
}

run_as_target_user() {
  if should_run_as_sudo_user; then
    sudo -u "${SUDO_USER}" -- "$@"
  else
    "$@"
  fi
}

has_symlink_ancestor_under() {
  local base="$1"
  local target="$2"
  local cur="${target}"
  while true; do
    if [[ -L "${cur}" ]]; then
      return 0
    fi
    if [[ "${cur}" == "${base}" ]] || [[ "${cur}" == "/" ]] || [[ "${cur}" == "." ]]; then
      break
    fi
    cur="$(dirname "${cur}")"
  done
  return 1
}

file_stat_sig() {
  local target="$1"
  if [[ ! -e "${target}" ]]; then
    printf 'MISSING\n'
    return 0
  fi
  local out=""
  # Try GNU stat (-c) first because BSD stat rejects -c cleanly with empty stdout,
  # whereas GNU stat treats -f as --file-system and prints live free-block counts.
  if out="$(stat -c '%i:%s:%Y' "${target}" 2>/dev/null)" && [[ -n "${out}" ]]; then
    printf '%s\n' "${out}"
  elif out="$(stat -f '%i:%z:%m' "${target}" 2>/dev/null)" && [[ -n "${out}" ]]; then
    printf '%s\n' "${out}"
  else
    printf 'UNKNOWN\n'
  fi
}

snapshot_sqlite_family_sig() {
  local db_path="$1"
  printf '%s|%s|%s\n' \
    "$(file_stat_sig "${db_path}")" \
    "$(file_stat_sig "${db_path}-wal")" \
    "$(file_stat_sig "${db_path}-journal")"
}

resolve_abs_path() {
  local p="$1"
  local dir base
  dir="$(dirname "${p}")"
  base="$(basename "${p}")"
  printf '%s/%s\n' "$(cd -- "${dir}" && pwd -P)" "${base}"
}

list_bundled_sqlite_helpers() {
  local -a candidates=()
  if [[ -n "${DSA_SQLITE_BACKUP_HELPER_BIN:-}" ]]; then
    candidates+=("${DSA_SQLITE_BACKUP_HELPER_BIN}")
  fi
  if [[ -n "${STAGING_APP:-}" ]]; then
    candidates+=("${STAGING_APP}/Contents/Resources/backend/stock_analysis/stock_analysis")
  fi
  if [[ -n "${TARGET_APP:-}" ]]; then
    candidates+=("${TARGET_APP}/Contents/Resources/backend/stock_analysis/stock_analysis")
  fi
  if [[ -n "${BACKUP_APP:-}" ]]; then
    candidates+=("${BACKUP_APP}/Contents/Resources/backend/stock_analysis/stock_analysis")
  fi
  local candidate
  for candidate in "${candidates[@]}"; do
    if [[ -n "${candidate}" && ! -L "${candidate}" && -f "${candidate}" ]] \
      && run_as_target_user test -x "${candidate}" 2>/dev/null; then
      printf '%s\n' "${candidate}"
    fi
  done
}

run_sqlite_online_backup_cmd() {
  local input_db="$1"
  local out_dir="$2"
  local out_name="$3"
  local read_only="${4:-0}"
  local abs_input_db abs_out_dir out_db
  abs_input_db="$(resolve_abs_path "${input_db}")"
  abs_out_dir="$(cd -- "${out_dir}" && pwd -P)"
  out_db="${abs_out_dir}/${out_name}"

  # Prefer the bundled frozen backend helper (zero host sqlite3/python3 dependency).
  # Passing --dsa-internal-sqlite-helper ensures older binaries that predate
  # DSA_SQLITE_BACKUP_HELPER exit immediately via argparse instead of starting the app.
  local helper_bin=""
  while IFS= read -r helper_bin; do
    [[ -n "${helper_bin}" ]] || continue
    run_as_target_user rm -f "${out_db}" "${out_db}-wal" "${out_db}-shm" "${out_db}-journal" >/dev/null 2>&1 || true
    if run_as_target_user env \
      DSA_SQLITE_BACKUP_HELPER=1 \
      DSA_SQLITE_BACKUP_SRC="${abs_input_db}" \
      DSA_SQLITE_BACKUP_DST="${out_db}" \
      DSA_SQLITE_BACKUP_READONLY="${read_only}" \
      "${helper_bin}" --dsa-internal-sqlite-helper >/dev/null 2>&1 \
      && [[ -f "${out_db}" && -s "${out_db}" ]]; then
      return 0
    fi
    run_as_target_user rm -f "${out_db}" "${out_db}-wal" "${out_db}-shm" "${out_db}-journal" >/dev/null 2>&1 || true
  done < <(list_bundled_sqlite_helpers)

  local sqlite_bin=""
  if command -v sqlite3 >/dev/null 2>&1; then
    sqlite_bin="$(command -v sqlite3)"
  elif [[ -x /usr/bin/sqlite3 ]]; then
    sqlite_bin="/usr/bin/sqlite3"
  fi

  if [[ -n "${sqlite_bin}" ]]; then
    local check_out=""
    local sqlite_ok=0
    if [[ "${read_only}" == "1" ]]; then
      if run_as_target_user env SQLITE_BIN="${sqlite_bin}" INPUT_DB="${abs_input_db}" OUT_DIR="${abs_out_dir}" OUT_NAME="${out_name}" \
        bash -c 'cd -- "${OUT_DIR}" && "${SQLITE_BIN}" -readonly "${INPUT_DB}" ".timeout 5000" ".backup ./${OUT_NAME}"' >/dev/null 2>&1; then
        sqlite_ok=1
      fi
    else
      if run_as_target_user env SQLITE_BIN="${sqlite_bin}" INPUT_DB="${abs_input_db}" OUT_DIR="${abs_out_dir}" OUT_NAME="${out_name}" \
        bash -c 'cd -- "${OUT_DIR}" && "${SQLITE_BIN}" "${INPUT_DB}" ".timeout 5000" ".backup ./${OUT_NAME}"' >/dev/null 2>&1; then
        sqlite_ok=1
      fi
    fi
    if [[ "${sqlite_ok}" -eq 1 ]]; then
      check_out="$(run_as_target_user "${sqlite_bin}" "${out_db}" "PRAGMA integrity_check;" 2>/dev/null || true)"
      if [[ "${check_out}" == "ok" ]]; then
        return 0
      fi
    fi
    return 1
  fi

  local py_bin=""
  if py_bin="$(resolve_python3_sqlite_bin)"; then
    if run_as_target_user "${py_bin}" -c '
import os, sqlite3, sys
from pathlib import Path
src_path, dst_path, ro_flag = sys.argv[1], sys.argv[2], sys.argv[3]
if ro_flag == "1":
    src_uri = f"{Path(os.path.abspath(src_path)).as_uri()}?mode=ro"
    src = sqlite3.connect(src_uri, uri=True, timeout=5.0)
else:
    src = sqlite3.connect(src_path, timeout=5.0)
dst = sqlite3.connect(dst_path, timeout=5.0)
try:
    src.backup(dst)
    dst.commit()
    row = dst.execute("PRAGMA integrity_check").fetchone()
    if not row or row[0] != "ok":
        raise RuntimeError(f"integrity_check failed: {row}")
finally:
    dst.close()
    src.close()
' "${abs_input_db}" "${out_db}" "${read_only}" >/dev/null 2>&1; then
      return 0
    fi
  fi
  return 1
}

stage_sqlite_database_backup() {
  local src_db="$1"
  local dest_db="$2"

  SQLITE_PENDING_DB_SRC=""
  SQLITE_PENDING_DB_DEST=""

  if [[ -L "${src_db}" ]] || [[ ! -f "${src_db}" ]]; then
    return 1
  fi
  local sidecar_suffix
  for sidecar_suffix in "-wal" "-shm" "-journal"; do
    if [[ -L "${src_db}${sidecar_suffix}" ]] || [[ -d "${src_db}${sidecar_suffix}" ]]; then
      return 1
    fi
  done

  # Under sudo, require SUDO_USER to be able to read the source files so root
  # never copies or chowns pathname-addressed files on behalf of an unprivileged user.
  if ! run_as_target_user test -r "${src_db}" 2>/dev/null; then
    return 1
  fi
  for sidecar_suffix in "-wal" "-journal"; do
    if [[ -f "${src_db}${sidecar_suffix}" ]] && ! run_as_target_user test -r "${src_db}${sidecar_suffix}" 2>/dev/null; then
      return 1
    fi
  done

  local dest_parent user_root
  dest_parent="$(dirname "${dest_db}")"
  user_root="$(dirname "${dest_parent}")"
  if has_symlink_ancestor_under "${user_root}" "${dest_parent}" || [[ -L "${dest_db}" ]]; then
    return 1
  fi

  # Create destination directory and private same-filesystem temp directory strictly as
  # target user so sudo never writes or deletes in user-controlled paths as root.
  run_as_target_user mkdir -p "${dest_parent}" || return 1
  if [[ -L "${dest_parent}" ]]; then
    return 1
  fi

  local tmp_dir tmp_name tmp_dest stage_dir="" rc=1
  tmp_dir="$(run_as_target_user mktemp -d "${dest_parent}/.dsa-sqlite-migrate.XXXXXX")" || return 1
  run_as_target_user chmod 700 "${tmp_dir}" >/dev/null 2>&1 || true
  SQLITE_MIGRATE_TMP_DIR="${tmp_dir}"
  tmp_name="stock_analysis.db"
  tmp_dest="${tmp_dir}/${tmp_name}"

  local src_dir
  src_dir="$(dirname "${src_db}")"
  local can_direct_rw=0
  if run_as_target_user test -r "${src_db}" -a -w "${src_db}" -a -w "${src_dir}" 2>/dev/null; then
    can_direct_rw=1
    for sidecar_suffix in "-wal" "-journal"; do
      if [[ -f "${src_db}${sidecar_suffix}" ]] && ! run_as_target_user test -r "${src_db}${sidecar_suffix}" -a -w "${src_db}${sidecar_suffix}" 2>/dev/null; then
        can_direct_rw=0
      fi
    done
  fi

  if [[ "${can_direct_rw}" -eq 1 ]]; then
    # Writable source: run SQLite Online Backup API directly under SQLite's lock.
    if run_sqlite_online_backup_cmd "${src_db}" "${tmp_dir}" "${tmp_name}" "0"; then
      rc=0
    fi
  else
    # Read-only source: prefer a direct read-only SQLite Online Backup connection first
    # (which still uses SQLite locking and avoids raw file-copy races).
    if run_sqlite_online_backup_cmd "${src_db}" "${tmp_dir}" "${tmp_name}" "1"; then
      rc=0
    elif [[ -f "${src_db}-journal" || -f "${src_db}-wal" ]]; then
      # Read-only hot rollback journal or WAL needing recovery requires writable copies.
      # Re-check quiescence and verify file stat signatures remain unchanged across staging.
      run_as_target_user rm -f "${tmp_dest}" "${tmp_dest}-wal" "${tmp_dest}-shm" "${tmp_dest}-journal" >/dev/null 2>&1 || true
      ensure_app_not_running
      stage_dir="$(run_as_target_user mktemp -d "${tmp_dir}/stage.XXXXXX")" || {
        run_as_target_user rm -rf "${tmp_dir}" >/dev/null 2>&1 || true
        SQLITE_MIGRATE_TMP_DIR=""
        return 1
      }
      run_as_target_user chmod 700 "${stage_dir}" >/dev/null 2>&1 || true

      local sig_before sig_after stage_ok=1
      sig_before="$(snapshot_sqlite_family_sig "${src_db}")"
      if ! run_as_target_user cp "${src_db}" "${stage_dir}/stock_analysis.db" \
        || ! run_as_target_user chmod u+rw "${stage_dir}/stock_analysis.db"; then
        stage_ok=0
      fi
      if [[ "${stage_ok}" -eq 1 ]]; then
        for sidecar_suffix in "-wal" "-journal"; do
          if [[ -f "${src_db}${sidecar_suffix}" ]]; then
            if ! run_as_target_user cp "${src_db}${sidecar_suffix}" "${stage_dir}/stock_analysis.db${sidecar_suffix}" \
              || ! run_as_target_user chmod u+rw "${stage_dir}/stock_analysis.db${sidecar_suffix}"; then
              stage_ok=0
              break
            fi
          fi
        done
      fi
      sig_after="$(snapshot_sqlite_family_sig "${src_db}")"
      if [[ "${sig_before}" != "${sig_after}" ]]; then
        stage_ok=0
      fi

      if [[ "${stage_ok}" -eq 1 ]] && run_sqlite_online_backup_cmd "${stage_dir}/stock_analysis.db" "${tmp_dir}" "${tmp_name}" "0"; then
        rc=0
      fi

      run_as_target_user rm -rf "${stage_dir}" >/dev/null 2>&1 || true
    fi
  fi

  run_as_target_user rm -f "${tmp_dest}-wal" "${tmp_dest}-shm" "${tmp_dest}-journal" >/dev/null 2>&1 || true

  if [[ "${rc}" -ne 0 ]] || [[ ! -f "${tmp_dest}" ]]; then
    run_as_target_user rm -rf "${tmp_dir}" >/dev/null 2>&1 || true
    SQLITE_MIGRATE_TMP_DIR=""
    return 1
  fi

  SQLITE_PENDING_DB_SRC="${tmp_dest}"
  SQLITE_PENDING_DB_DEST="${dest_db}"

  # Persist a pending-migration marker atomically as target user before any bundle swap
  # so a SIGKILL/power-loss between bundle swap and DB publish is recovered on next
  # installer run OR desktop launch instead of creating an empty DB.
  local marker_path="${dest_parent}/.dsa-sqlite-pending-migration"
  local marker_tmp="${tmp_dir}/.marker.tmp"
  local pending_rel="$(basename "${tmp_dir}")/${tmp_name}"
  if ! run_as_target_user env MARKER_TMP="${marker_tmp}" PENDING_REL="${pending_rel}" \
    bash -c 'printf "%s\n" "${PENDING_REL}" > "${MARKER_TMP}"' 2>/dev/null \
    || ! run_as_target_user mv "${marker_tmp}" "${marker_path}" 2>/dev/null; then
    run_as_target_user rm -rf "${tmp_dir}" >/dev/null 2>&1 || true
    SQLITE_MIGRATE_TMP_DIR=""
    SQLITE_PENDING_DB_SRC=""
    SQLITE_PENDING_DB_DEST=""
    return 1
  fi
  SQLITE_PENDING_MARKER="${marker_path}"
  return 0
}

has_sqlite_sidecars() {
  local db="$1" suffix
  for suffix in -wal -shm -journal; do
    if [[ -e "${db}${suffix}" || -L "${db}${suffix}" ]]; then
      return 0
    fi
  done
  return 1
}

query_migration_sqlite_readonly() {
  local db="$1" query="$2" sqlite_bin py_bin
  if sqlite_bin="$(command -v sqlite3)" || [[ -x /usr/bin/sqlite3 ]]; then
    run_as_target_user "${sqlite_bin:-/usr/bin/sqlite3}" -batch -bail -init /dev/null -readonly "${db}" "${query}"
  elif py_bin="$(resolve_python3_sqlite_bin)"; then
    run_as_target_user "${py_bin}" -c '
import sqlite3, sys
from pathlib import Path
conn = sqlite3.connect(Path(sys.argv[1]).absolute().as_uri() + "?mode=ro", uri=True)
try:
    for (value,) in conn.execute(sys.argv[2]):
        print(value)
finally:
    conn.close()
' "${db}" "${query}"
  else
    return 1
  fi
}

is_empty_sqlite_database() {
  local db="$1" check row_query rows abs_db helper_bin helper_out helper_rc
  if [[ ! -f "${db}" || -L "${db}" ]] || has_sqlite_sidecars "${db}"; then
    return 1
  fi
  abs_db="$(resolve_abs_path "${db}")"
  while IFS= read -r helper_bin; do
    [[ -n "${helper_bin}" ]] || continue
    helper_rc=0
    helper_out="$(run_as_target_user env \
      DSA_SQLITE_EMPTY_CHECK_HELPER=1 \
      DSA_SQLITE_CHECK_DB="${abs_db}" \
      "${helper_bin}" --dsa-internal-sqlite-helper 2>/dev/null)" || helper_rc=$?
    helper_out="${helper_out%$'\r'}"
    if [[ "${helper_rc}" -eq 0 && "${helper_out}" == "DSA_SQLITE_EMPTY_CHECK_OK:empty" ]]; then
      return 0
    fi
    if [[ "${helper_rc}" -eq 10 && "${helper_out}" == "DSA_SQLITE_EMPTY_CHECK_OK:non_empty" ]]; then
      return 1
    fi
  done < <(list_bundled_sqlite_helpers)

  check="$(query_migration_sqlite_readonly "${db}" 'PRAGMA quick_check;' 2>/dev/null)" || return 1
  [[ "${check}" == "ok" ]] || return 1
  # Include all tables, even internal tables, so an unfamiliar schema is never
  # assumed to be empty. Quoting identifiers also handles custom table names.
  row_query="$(query_migration_sqlite_readonly "${db}" "
    SELECT coalesce('SELECT 1 FROM (' || group_concat(
      printf('SELECT 1 FROM (SELECT 1 FROM \"%w\" LIMIT 1)', name),
      ' UNION ALL ') || ') LIMIT 1;', 'SELECT 1 WHERE 0;')
    FROM sqlite_master WHERE type = 'table';" 2>/dev/null)" || return 1
  [[ -n "${row_query}" ]] || return 1
  rows="$(query_migration_sqlite_readonly "${db}" "${row_query}" 2>/dev/null)" || return 1
  [[ -z "${rows}" ]]
}

clear_pending_sqlite_migration() {
  local marker="$1" stage="$2"
  run_as_target_user rm -f "${marker}" >/dev/null 2>&1 \
    && run_as_target_user rm -rf "${stage}" >/dev/null 2>&1
}

recover_interrupted_install_state() {
  local restored_previous=0
  # Before the swap, the previous bundle is still the source of truth.
  if [[ ! -e "${TARGET_APP}" && ! -L "${TARGET_APP}" ]]; then
    local prev_match=""
    local prev_count=0
    local candidate
    for candidate in "${INSTALL_DIR}/.${APP_BUNDLE}.previous."*; do
      if [[ -e "${candidate}" ]]; then
        prev_match="${candidate}"
        prev_count=$((prev_count + 1))
      fi
    done
    if [[ "${prev_count}" -gt 1 ]]; then
      die "Multiple interrupted upgrade backup bundles found in ${INSTALL_DIR}; resolve them manually before retrying."
    elif [[ "${prev_count}" -eq 1 ]]; then
      mv "${prev_match}" "${TARGET_APP}" \
        || die "Failed to restore interrupted upgrade backup bundle ${prev_match} to ${TARGET_APP}."
      restored_previous=1
      log "Restored interrupted upgrade backup bundle before continuing: ${TARGET_APP}"
    fi
  fi

  local user_data_dir data_dir marker_path target_db
  user_data_dir="$(resolve_macos_user_data_dir)"
  data_dir="${user_data_dir}/data"
  marker_path="${data_dir}/.dsa-sqlite-pending-migration"
  target_db="${data_dir}/stock_analysis.db"
  if [[ ! -e "${marker_path}" && ! -L "${marker_path}" ]]; then
    return 0
  fi
  if has_symlink_ancestor_under "${user_data_dir}" "${data_dir}" || [[ -L "${marker_path}" || ! -f "${marker_path}" ]]; then
    die "Invalid pending SQLite migration marker at ${marker_path}; upgrade aborted."
  fi
  local pending_rel
  pending_rel="$(run_as_target_user cat "${marker_path}" 2>/dev/null || true)"
  pending_rel="${pending_rel%$'\r'}"
  if [[ ! "${pending_rel}" =~ ^\.dsa-sqlite-migrate\.[^/]+/stock_analysis\.db$ ]] || [[ "${pending_rel}" == *".."* ]]; then
    die "Malformed pending SQLite migration marker at ${marker_path}; upgrade aborted."
  fi
  local staged_db="${data_dir}/${pending_rel}"
  local staged_dir="${staged_db%/*}"
  local saved_target="${staged_dir}/pre-migration.db"
  local desktop_snapshot="${staged_dir}/verified.db"
  if [[ -L "${staged_dir}" || -L "${staged_db}" || ! -f "${staged_db}" ]]; then
    die "Pending SQLite migration snapshot is missing or invalid at ${staged_db}; upgrade aborted."
  fi

  if [[ -f "${target_db}" && ! -L "${target_db}" ]] \
    && { [[ "${target_db}" -ef "${staged_db}" ]] \
      || [[ -f "${desktop_snapshot}" && ! -L "${desktop_snapshot}" && "${target_db}" -ef "${desktop_snapshot}" ]]; }; then
    clear_pending_sqlite_migration "${marker_path}" "${staged_dir}" \
      || die "Failed to clean up committed SQLite migration at ${marker_path}."
    return 0
  fi
  if has_sqlite_sidecars "${target_db}"; then
    die "Target SQLite sidecar file(s) exist while migration is pending. Preserved the target and snapshot at ${staged_db}."
  fi
  if [[ "${restored_previous}" -eq 1 && ! -e "${target_db}" && ! -L "${target_db}" \
        && ! -e "${saved_target}" && ! -L "${saved_target}" \
        && -f "${TARGET_APP}/Contents/MacOS/data/stock_analysis.db" && ! -L "${TARGET_APP}/Contents/MacOS/data/stock_analysis.db" ]]; then
    clear_pending_sqlite_migration "${marker_path}" "${staged_dir}" \
      || die "Failed to clear the pre-swap migration snapshot at ${marker_path}."
    return 0
  fi

  if [[ -e "${target_db}" || -L "${target_db}" ]]; then
    ensure_app_not_running
    if [[ -e "${saved_target}" || -L "${saved_target}" ]] || ! is_empty_sqlite_database "${target_db}"; then
      die "Target SQLite database could not be confirmed empty. Preserved ${target_db} and pending snapshot ${staged_db}."
    fi
    run_as_target_user mv "${target_db}" "${saved_target}" \
      || die "Failed to set aside empty SQLite database at ${target_db}; snapshot preserved at ${staged_db}."
  fi

  # Recheck the isolated file in case the target changed before it was moved.
  # Keep all recovery files if publication or its rollback is contested.
  local saved_exists=0
  if [[ -e "${saved_target}" || -L "${saved_target}" ]]; then
    saved_exists=1
  fi
  if { [[ "${saved_exists}" -eq 1 ]] && ! is_empty_sqlite_database "${saved_target}"; } \
    || ! publish_staged_sqlite_database "${staged_db}" "${target_db}"; then
    if [[ -f "${saved_target}" && ! -L "${saved_target}" ]] \
      && publish_staged_sqlite_database "${saved_target}" "${target_db}"; then
      run_as_target_user rm -f "${saved_target}" >/dev/null 2>&1 || true
    fi
    die "Failed to publish pending SQLite migration into ${target_db}. Recovery files preserved in ${staged_dir}."
  fi
  clear_pending_sqlite_migration "${marker_path}" "${staged_dir}" \
    || die "Failed to clean up committed SQLite migration at ${marker_path}."
  log "Recovered pending SQLite database migration into ${target_db}"
}

publish_staged_sqlite_database() {
  local tmp_dest="$1"
  local dest_db="$2"
  local tmp_name
  tmp_name="$(basename "${tmp_dest}")"

  # Atomic no-replace publish via hard link (fails with EEXIST if target DB appeared concurrently).
  if [[ -d "${dest_db}" ]] || has_sqlite_sidecars "${dest_db}"; then
    return 1
  fi
  if ! run_as_target_user ln "${tmp_dest}" "${dest_db}" 2>/dev/null; then
    return 1
  fi
  if [[ -d "${dest_db}" ]]; then
    run_as_target_user rm -f "${dest_db}/${tmp_name}" >/dev/null 2>&1 || true
    return 1
  fi
  return 0
}

prepare_legacy_bundle_runtime_state() {
  local legacy_macos_dir="$1"
  local user_data_dir
  user_data_dir="$(resolve_macos_user_data_dir)"
  local migrated_count=0

  # Independently inspect target SQLite DB family BEFORE touching anything, even if
  # the legacy bundle has no DB files, so dangling symlinks, directories, or orphaned
  # target sidecars always fail closed as recovery errors.
  local db_rel="data/stock_analysis.db"
  local -a db_sidecars=(
    "${db_rel}-wal"
    "${db_rel}-shm"
    "${db_rel}-journal"
  )
  local -a db_family=(
    "${db_rel}"
    "${db_sidecars[@]}"
  )
  local target_main="${user_data_dir}/${db_rel}"
  local target_has_usable_main=0
  local target_has_invalid_main=0
  if [[ -L "${target_main}" || -d "${target_main}" ]]; then
    target_has_invalid_main=1
  elif [[ -f "${target_main}" ]]; then
    target_has_usable_main=1
  elif [[ -e "${target_main}" ]]; then
    target_has_invalid_main=1
  fi

  local target_has_sidecar=0
  local p
  for p in "${db_sidecars[@]}"; do
    if [[ -e "${user_data_dir}/${p}" || -L "${user_data_dir}/${p}" ]]; then
      target_has_sidecar=1
      break
    fi
  done

  if [[ "${target_has_invalid_main}" -eq 1 ]]; then
    die "Refusing to upgrade: target SQLite database path (${target_main}) is not a regular file (symlink or directory). Upgrade aborted without modifying existing app."
  fi
  if [[ "${target_has_usable_main}" -eq 0 ]] && [[ "${target_has_sidecar}" -eq 1 ]]; then
    die "Refusing to upgrade: orphaned SQLite sidecar file(s) exist in ${user_data_dir}/data without ${db_rel}. Upgrade aborted without modifying existing app."
  fi

  if [[ ! -d "${legacy_macos_dir}" ]]; then
    return 0
  fi

  local legacy_main="${legacy_macos_dir}/${db_rel}"
  local legacy_has_main=0
  local legacy_has_sidecar=0
  if [[ -e "${legacy_main}" || -L "${legacy_main}" ]]; then
    legacy_has_main=1
  fi
  for p in "${db_sidecars[@]}"; do
    if [[ -e "${legacy_macos_dir}/${p}" || -L "${legacy_macos_dir}/${p}" ]]; then
      legacy_has_sidecar=1
      break
    fi
  done

  if [[ "${legacy_has_main}" -eq 1 || "${legacy_has_sidecar}" -eq 1 ]]; then
    if [[ "${target_has_usable_main}" -eq 1 ]]; then
      : # Target main DB already exists as a usable regular file; skip entire legacy DB family.
    elif [[ "${legacy_has_main}" -eq 0 ]]; then
      die "Refusing to upgrade: incomplete legacy SQLite database family (sidecar file(s) exist in ${legacy_macos_dir}/data without ${db_rel}). Upgrade aborted without modifying existing app."
    else
      stage_sqlite_database_backup "${legacy_main}" "${target_main}" \
        || die "Failed to preserve legacy SQLite database (${db_rel}) from ${TARGET_APP} into ${user_data_dir}. Upgrade aborted without modifying existing app."
      migrated_count=$((migrated_count + 1))
    fi
  fi

  local -a runtime_paths=(
    ".env"
    "data/screening/hotspots.json"
    "data/screening/hotspot.history.jsonl"
    "data/screening/hotspot_details"
    "data/screening/snapshot.last_good.json"
    "data/screening/daily_history"
    "data/screening/industry_provider_cache"
    "logs/desktop.log"
  )

  local rel src dest dest_parent
  for rel in "${runtime_paths[@]}"; do
    src="${legacy_macos_dir}/${rel}"
    if [[ ! -e "${src}" ]]; then
      continue
    fi
    dest="${user_data_dir}/${rel}"
    if [[ -e "${dest}" || -L "${dest}" ]]; then
      continue
    fi
    dest_parent="$(dirname "${dest}")"
    if has_symlink_ancestor_under "${user_data_dir}" "${dest_parent}"; then
      die "Refusing to preserve legacy runtime state (${rel}): symlink detected in destination path ${dest_parent}. Upgrade aborted without modifying existing app."
    fi
    if ! run_as_target_user test -r "${src}" 2>/dev/null; then
      die "Refusing to preserve legacy runtime state (${rel}): source is not readable by target user. Upgrade aborted without modifying existing app."
    fi
    run_as_target_user mkdir -p "${dest_parent}" \
      || die "Failed to create macOS user data directory before upgrading: ${dest_parent}"
    run_as_target_user cp -Rp "${src}" "${dest}" \
      || die "Failed to preserve legacy runtime state (${rel}) from ${TARGET_APP} into ${user_data_dir}. Upgrade aborted without modifying existing app."
    migrated_count=$((migrated_count + 1))
  done

  if [[ "${migrated_count}" -gt 0 ]]; then
    log "Prepared ${migrated_count} legacy in-bundle runtime item(s) for ${user_data_dir}"
  fi
}

ensure_macos
TARGET_ARCH="$(detect_arch)"
RELEASE_TAG=""
resolve_release_tag
DMG_NAME="daily-stock-analysis-macos-${TARGET_ARCH}-${RELEASE_TAG}.dmg"
RELEASE_BASE_URL="https://github.com/${REPO}/releases/download/${RELEASE_TAG}"
DMG_URL="${RELEASE_BASE_URL}/${DMG_NAME}"
SUMS_URL="${RELEASE_BASE_URL}/SHA256SUMS.txt"
TARGET_APP="${INSTALL_DIR}/${APP_BUNDLE}"

if [[ "${DRY_RUN}" -eq 1 ]]; then
  log "Dry run summary:"
  echo "  Release tag:  ${RELEASE_TAG}"
  echo "  Architecture: ${TARGET_ARCH}"
  echo "  DMG URL:      ${DMG_URL}"
  echo "  SHA256 URL:   ${SUMS_URL}"
  echo "  Target path:  ${TARGET_APP}"
  exit 0
fi

for tool in curl shasum hdiutil ditto mktemp; do
  command -v "${tool}" >/dev/null 2>&1 || die "Required macOS tool not found: ${tool}"
done

ensure_app_not_running

if [[ ! -d "${INSTALL_DIR}" ]]; then
  mkdir -p "${INSTALL_DIR}" || die "Cannot create install directory: ${INSTALL_DIR}"
fi
INSTALL_DIR="$(cd -- "${INSTALL_DIR}" && pwd -P)"
TARGET_APP="${INSTALL_DIR}/${APP_BUNDLE}"
if [[ ! -w "${INSTALL_DIR}" ]]; then
  die "Install directory is not writable: ${INSTALL_DIR}. Re-run with --dir \"\$HOME/Applications\" or run with sudo."
fi

LOCK_DIR="${INSTALL_DIR}/.${APP_BUNDLE}.install.lock"
LOCK_ACQUIRED=0
WORK_DIR=""
MOUNT_DIR=""
MOUNTED=0
STAGING_APP=""
BACKUP_APP=""
BACKUP_MOVED=0
NEW_APP_MOVED=0
SWAP_COMMITTED=0
SQLITE_MIGRATE_TMP_DIR=""
SQLITE_PENDING_DB_SRC=""
SQLITE_PENDING_DB_DEST=""
SQLITE_PENDING_MARKER=""

cleanup() {
  if [[ "${NEW_APP_MOVED}" -eq 1 ]] && [[ "${SWAP_COMMITTED}" -eq 0 ]]; then
    if [[ -e "${TARGET_APP}" ]] && [[ -n "${STAGING_APP}" ]] && [[ ! -e "${STAGING_APP}" ]]; then
      mv "${TARGET_APP}" "${STAGING_APP}" >/dev/null 2>&1 || true
    fi
  fi
  local backup_restored=1
  if [[ "${BACKUP_MOVED}" -eq 1 ]] && [[ "${SWAP_COMMITTED}" -eq 0 ]]; then
    backup_restored=0
    if [[ ! -e "${TARGET_APP}" ]] && [[ -n "${BACKUP_APP}" ]] && [[ -e "${BACKUP_APP}" ]]; then
      if mv "${BACKUP_APP}" "${TARGET_APP}" >/dev/null 2>&1; then
        backup_restored=1
      fi
    elif [[ -e "${TARGET_APP}" ]]; then
      backup_restored=1
    fi
  fi
  # On rollback, clear the pending marker + temp dir ONLY if the legacy app was restored
  # safely; otherwise leave them persisted so the next launch or installer run recovers them.
  if [[ "${SWAP_COMMITTED}" -eq 1 ]] || [[ "${backup_restored}" -eq 1 ]]; then
    if [[ -n "${SQLITE_PENDING_MARKER}" ]]; then
      run_as_target_user rm -f "${SQLITE_PENDING_MARKER}" >/dev/null 2>&1 || true
    fi
    if [[ -n "${SQLITE_MIGRATE_TMP_DIR}" ]]; then
      run_as_target_user rm -rf "${SQLITE_MIGRATE_TMP_DIR}" >/dev/null 2>&1 || true
    fi
  fi
  if [[ "${MOUNTED}" -eq 1 ]] && [[ -n "${MOUNT_DIR}" ]]; then
    hdiutil detach "${MOUNT_DIR}" >/dev/null 2>&1 || true
  fi
  if [[ "${SWAP_COMMITTED}" -eq 0 ]] && [[ -n "${STAGING_APP}" ]] && [[ -d "${STAGING_APP}" ]]; then
    rm -rf "${STAGING_APP}" >/dev/null 2>&1 || true
  fi
  if [[ -n "${WORK_DIR}" ]] && [[ -d "${WORK_DIR}" ]]; then
    rm -rf "${WORK_DIR}" >/dev/null 2>&1 || true
  fi
  if [[ "${LOCK_ACQUIRED}" -eq 1 ]] && [[ -d "${LOCK_DIR}" ]]; then
    rm -rf "${LOCK_DIR}" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

if ! mkdir "${LOCK_DIR}" 2>/dev/null; then
  die "Another installation of ${APP_NAME} into ${INSTALL_DIR} is already in progress (lock: ${LOCK_DIR}). If a previous install crashed unexpectedly, remove the lock directory and retry."
fi
LOCK_ACQUIRED=1
printf '%s\n' "$$" > "${LOCK_DIR}/pid" 2>/dev/null || true

recover_interrupted_install_state

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/dsa-macos-install.XXXXXX")"
MOUNT_DIR="${WORK_DIR}/mount"
mkdir -p "${MOUNT_DIR}"

SUMS_PATH="${WORK_DIR}/SHA256SUMS.txt"
RELEASE_JSON_PATH="${WORK_DIR}/release.json"
DMG_PATH="${WORK_DIR}/${DMG_NAME}"

log "Installing ${APP_NAME} ${RELEASE_TAG} (${TARGET_ARCH}) into ${INSTALL_DIR}"
EXPECTED_SHA=""
SHA_SOURCE=""
log "Downloading checksum manifest..."
if curl -fsSL --retry 3 --connect-timeout 15 -o "${SUMS_PATH}" "${SUMS_URL}" 2>/dev/null; then
  EXPECTED_SHA="$(extract_expected_sha256 "${SUMS_PATH}" "${DMG_NAME}")"
  if [[ "${EXPECTED_SHA}" =~ ^[0-9a-f]{64}$ ]]; then
    SHA_SOURCE="SHA256SUMS.txt"
  fi
fi

if [[ ! "${EXPECTED_SHA}" =~ ^[0-9a-f]{64}$ ]]; then
  log "SHA256SUMS.txt unavailable for ${RELEASE_TAG}; querying official GitHub Release asset digest..."
  if [[ -z "${RELEASE_JSON}" ]]; then
    RELEASE_API_URL="https://api.github.com/repos/${REPO}/releases/tags/${RELEASE_TAG}"
    RELEASE_JSON="$(fetch_release_json "${RELEASE_API_URL}")" \
      || die "Failed to download ${SUMS_URL} and failed to query ${RELEASE_API_URL}."
  fi
  printf '%s' "${RELEASE_JSON}" > "${RELEASE_JSON_PATH}"
  EXPECTED_SHA="$(extract_release_asset_sha256 "${RELEASE_JSON_PATH}" "${DMG_NAME}")"
  if [[ "${EXPECTED_SHA}" =~ ^[0-9a-f]{64}$ ]]; then
    SHA_SOURCE="GitHub Release API digest"
  fi
fi

if [[ ! "${EXPECTED_SHA}" =~ ^[0-9a-f]{64}$ ]]; then
  die "No valid SHA-256 checksum for ${DMG_NAME} found in SHA256SUMS.txt or GitHub Release metadata."
fi

log "Downloading ${DMG_NAME}..."
curl -fSL --retry 3 --connect-timeout 15 -o "${DMG_PATH}" "${DMG_URL}" \
  || die "Failed to download ${DMG_URL}"

log "Verifying SHA-256 checksum (${SHA_SOURCE})..."
ACTUAL_SHA="$(shasum -a 256 "${DMG_PATH}" | awk '{print tolower($1)}')"
if [[ "${ACTUAL_SHA}" != "${EXPECTED_SHA}" ]]; then
  die "SHA-256 mismatch for ${DMG_NAME} (expected ${EXPECTED_SHA}, got ${ACTUAL_SHA})"
fi
log "SHA-256 verified: ${ACTUAL_SHA}"

log "Mounting DMG..."
hdiutil attach "${DMG_PATH}" -nobrowse -readonly -mountpoint "${MOUNT_DIR}" >/dev/null
MOUNTED=1

MOUNTED_APP="${MOUNT_DIR}/${APP_BUNDLE}"
[[ -d "${MOUNTED_APP}" ]] || die "Application bundle not found inside DMG: ${MOUNTED_APP}"

STAGING_APP="${INSTALL_DIR}/.${APP_BUNDLE}.installing.$$"
BACKUP_APP="${INSTALL_DIR}/.${APP_BUNDLE}.previous.$$"

log "Copying ${APP_BUNDLE} to ${INSTALL_DIR}..."
rm -rf "${STAGING_APP}" "${BACKUP_APP}"
ditto "${MOUNTED_APP}" "${STAGING_APP}"
[[ -e "${STAGING_APP}/Contents/MacOS/${APP_NAME}" ]] \
  || die "Staged application bundle is missing main executable: ${STAGING_APP}/Contents/MacOS/${APP_NAME}"

# Re-check right before mutating TARGET_APP in case the user launched the app during download.
ensure_app_not_running

# Move legacy TARGET_APP out of the way FIRST so the old app cannot be relaunched
# while legacy SQLite state is staged, then commit bundle swap + atomic DB publish
# together (rolling both back cleanly if either step fails).
if [[ -e "${TARGET_APP}" ]]; then
  mv "${TARGET_APP}" "${BACKUP_APP}"
  BACKUP_MOVED=1
  ensure_app_not_running
  prepare_legacy_bundle_runtime_state "${BACKUP_APP}/Contents/MacOS"
fi

if [[ -e "${TARGET_APP}" ]]; then
  die "Target path unexpectedly exists during atomic swap: ${TARGET_APP}"
fi

if ! mv "${STAGING_APP}" "${TARGET_APP}"; then
  die "Failed to finalize installation at ${TARGET_APP}"
fi
NEW_APP_MOVED=1

if [[ -n "${SQLITE_PENDING_DB_SRC}" ]]; then
  if ! publish_staged_sqlite_database "${SQLITE_PENDING_DB_SRC}" "${SQLITE_PENDING_DB_DEST}"; then
    die "Failed to publish migrated SQLite database to ${SQLITE_PENDING_DB_DEST} (target may already exist). Rolling back upgrade."
  fi
fi

SWAP_COMMITTED=1
NEW_APP_MOVED=0
STAGING_APP=""
if [[ -n "${SQLITE_PENDING_MARKER}" ]]; then
  run_as_target_user rm -f "${SQLITE_PENDING_MARKER}" >/dev/null 2>&1 || true
  SQLITE_PENDING_MARKER=""
fi
if [[ -n "${SQLITE_MIGRATE_TMP_DIR}" ]]; then
  run_as_target_user rm -rf "${SQLITE_MIGRATE_TMP_DIR}" >/dev/null 2>&1 || true
  SQLITE_MIGRATE_TMP_DIR=""
fi
if [[ "${BACKUP_MOVED}" -eq 1 ]] && [[ -e "${BACKUP_APP}" ]]; then
  rm -rf "${BACKUP_APP}"
fi

if command -v xattr >/dev/null 2>&1; then
  xattr -dr com.apple.quarantine "${TARGET_APP}" 2>/dev/null || true
fi

hdiutil detach "${MOUNT_DIR}" >/dev/null 2>&1 || true
MOUNTED=0

log "Installed successfully: ${TARGET_APP}"
if [[ "${NO_OPEN}" -eq 0 ]] && command -v open >/dev/null 2>&1; then
  log "Launching ${APP_NAME}..."
  open "${TARGET_APP}"
fi
