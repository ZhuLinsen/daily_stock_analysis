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

preserve_legacy_bundle_runtime_state() {
  local legacy_macos_dir="${TARGET_APP}/Contents/MacOS"
  if [[ ! -d "${legacy_macos_dir}" ]]; then
    return 0
  fi

  local -a runtime_paths=(
    ".env"
    "data/stock_analysis.db"
    "data/stock_analysis.db-wal"
    "data/stock_analysis.db-shm"
    "data/screening/hotspots.json"
    "data/screening/hotspot.history.jsonl"
    "data/screening/hotspot_details"
    "data/screening/snapshot.last_good.json"
    "data/screening/daily_history"
    "data/screening/industry_provider_cache"
    "logs/desktop.log"
  )

  local user_data_dir=""
  local migrated_count=0
  local rel src dest dest_parent
  for rel in "${runtime_paths[@]}"; do
    src="${legacy_macos_dir}/${rel}"
    if [[ ! -e "${src}" ]]; then
      continue
    fi
    if [[ -z "${user_data_dir}" ]]; then
      user_data_dir="$(resolve_macos_user_data_dir)"
    fi
    dest="${user_data_dir}/${rel}"
    if [[ -e "${dest}" ]]; then
      continue
    fi
    dest_parent="$(dirname "${dest}")"
    mkdir -p "${dest_parent}" \
      || die "Failed to create macOS user data directory before upgrading: ${dest_parent}"
    cp -Rp "${src}" "${dest}" \
      || die "Failed to preserve legacy runtime state (${rel}) from ${TARGET_APP} into ${user_data_dir}. Upgrade aborted without modifying existing app."
    if [[ -n "${SUDO_USER:-}" ]] && [[ "${SUDO_USER}" != "root" ]] && command -v chown >/dev/null 2>&1; then
      chown -R "${SUDO_USER}" "${dest}" 2>/dev/null || true
    fi
    migrated_count=$((migrated_count + 1))
  done

  if [[ "${migrated_count}" -gt 0 ]]; then
    log "Preserved ${migrated_count} legacy in-bundle runtime item(s) into ${user_data_dir}"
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
SWAP_COMMITTED=0

cleanup() {
  if [[ "${BACKUP_MOVED}" -eq 1 ]] && [[ "${SWAP_COMMITTED}" -eq 0 ]]; then
    if [[ ! -e "${TARGET_APP}" ]] && [[ -n "${BACKUP_APP}" ]] && [[ -e "${BACKUP_APP}" ]]; then
      mv "${BACKUP_APP}" "${TARGET_APP}" >/dev/null 2>&1 || true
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

# Preserve any unmigrated legacy runtime files (.env, SQLite DB, caches) from old .app bundles
# before replacing TARGET_APP.
if [[ -e "${TARGET_APP}" ]]; then
  preserve_legacy_bundle_runtime_state
  mv "${TARGET_APP}" "${BACKUP_APP}"
  BACKUP_MOVED=1
fi

if [[ -e "${TARGET_APP}" ]]; then
  die "Target path unexpectedly exists during atomic swap: ${TARGET_APP}"
fi

if ! mv "${STAGING_APP}" "${TARGET_APP}"; then
  die "Failed to finalize installation at ${TARGET_APP}"
fi
SWAP_COMMITTED=1
STAGING_APP=""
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
