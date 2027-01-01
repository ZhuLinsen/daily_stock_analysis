const { app, BrowserWindow, clipboard, dialog, ipcMain, Menu, shell, nativeTheme } = require('electron');
const path = require('path');
const fs = require('fs');
const os = require('os');
const crypto = require('crypto');
const { fileURLToPath } = require('url');
const childProcess = require('child_process');
const { spawn } = childProcess;
const net = require('net');
const http = require('http');
const https = require('https');
const { TextDecoder } = require('util');

let mainWindow = null;
let backendProcess = null;
let logFilePath = null;
let backendStartError = null;
let desktopUpdateState = null;
let desktopStartupState = null;
let startupLaunchInFlight = false;
let lastStartupRestoreFailed = false;
const MAX_RECENT_STARTUP_LOGS = 40;
let recentStartupLogs = [];
let lastNotifiedUpdateVersion = '';
let lastPromptedInstallVersion = '';
let electronAutoUpdater = undefined;
let electronAutoUpdaterConfigured = false;
let electronUpdateCheckInFlight = false;
let desktopUpdateCheckInFlight = false;
let desktopBackendOrigin = '';
let desktopSessionToken = '';
let isQuittingAfterBackendStop = false;
let quitBackendStopInFlight = false;
let startupLifecycleGeneration = 0;
let activeStartupAbortCheck = null;
let pendingStartupOptions = null;
let pendingStartupPromise = null;
let resolvePendingStartup = null;
const guardedDesktopSessions = new WeakSet();

const STARTUP_STAGE = {
  INITIALIZING: 'initializing',
  STARTING_BACKEND: 'starting_backend',
  WAITING_HEALTH: 'waiting_health',
  LOADING_UI: 'loading_ui',
  READY: 'ready',
  ERROR: 'error',
};

function resolveWindowBackgroundColor() {
  return nativeTheme.shouldUseDarkColors ? '#08080c' : '#f4f7fb';
}

const isWindows = process.platform === 'win32';
const isMac = process.platform === 'darwin';
const appRootDev = path.resolve(__dirname, '..', '..');
const GITHUB_OWNER = 'ZhuLinsen';
const GITHUB_REPO = 'daily_stock_analysis';
const PROJECT_URL = `https://github.com/${GITHUB_OWNER}/${GITHUB_REPO}`;
const RELEASES_PAGE_URL = `${PROJECT_URL}/releases`;
const LATEST_RELEASE_API_URL = `https://api.github.com/repos/${GITHUB_OWNER}/${GITHUB_REPO}/releases/latest`;
const DEFAULT_REQUEST_TIMEOUT_MS = 5000;
const DESKTOP_UPDATE_BACKUP_DIR = '.dsa-desktop-update-backup';
const DESKTOP_UPDATE_BACKUP_STAGING_PREFIX = `${DESKTOP_UPDATE_BACKUP_DIR}.staging-`;
const DESKTOP_UPDATE_BACKUP_MANIFEST_FILE = 'runtime-state.json';
const DESKTOP_PORTFOLIO_PREFERENCES_FILE = 'portfolio-preferences.json';
const DESKTOP_BACKEND_DEFAULT_HOST = '127.0.0.1';
const DESKTOP_SESSION_COOKIE_NAME = 'dsa_desktop_session';
const DESKTOP_SESSION_ENV_VAR = 'DSA_DESKTOP_SESSION_TOKEN';
const DESKTOP_HEALTH_CHALLENGE_HEADER = 'X-DSA-Desktop-Challenge';
const DESKTOP_HEALTH_PROOF_HEADER = 'x-dsa-desktop-health-proof';
const DESKTOP_HEALTH_PROOF_PREFIX = 'dsa-desktop-health-v1:';
const ALLOWED_EXTERNAL_PROTOCOLS = Object.freeze(new Set(['http:', 'https:']));
const DESKTOP_QUIT_STOP_TIMEOUT_MS = 5000;
const DESKTOP_QUIT_SIGKILL_AFTER_MS = 2000;
const DESKTOP_PORT_PROBE_TIMEOUT_MS = 150;
const DESKTOP_STARTUP_PORT_RETRY_LIMIT = 5;
const LOOPBACK_PROBE_HOSTS = Object.freeze(new Set(['127.0.0.1', '::1', 'localhost']));
const DESKTOP_FATAL_BIND_HOST_ERROR_CODES = Object.freeze(
  new Set([
    'EADDRNOTAVAIL',
    'EAFNOSUPPORT',
    'EAI_AGAIN',
    'EAI_FAIL',
    'EAI_NODATA',
    'EAI_NONAME',
    'EINVAL',
    'ENOTFOUND',
  ])
);
const DESKTOP_FATAL_PORT_CHECK_ERROR_CODES = Object.freeze(new Set(['EMFILE', 'ENFILE']));
const DESKTOP_BACKEND_TERMINAL_NON_CONFLICT_PATTERN =
  /FastAPI server (?:failed to (?:bind|start:?)|exited during startup:)|Failed to start FastAPI server:(?!\s*FastAPI port is not available:)/i;
const DESKTOP_BACKEND_NON_CONFLICT_BIND_PATTERN =
  /\b(?:gaierror|getaddrinfo\s+failed|name or service not known|nodename nor servname provided|temporary failure in name resolution|address family for hostname not supported|cannot assign requested address|eaddrnotavail|permission denied|eacces)\b|(?:winerror|errno)\s*(?:13|49|99|10013|10049|11001|11002|11004|-2|-3|-5|-8|-9)\b/i;
const DESKTOP_BACKEND_EXPLICIT_PORT_CONFLICT_PATTERN = /FastAPI port is not available:/i;
const DESKTOP_BACKEND_PORT_CONFLICT_PATTERNS = Object.freeze([
  DESKTOP_BACKEND_EXPLICIT_PORT_CONFLICT_PATTERN,
  /\[(?:errno|winerror)\s*(?:48|98|10048)\b\][^\r\n]*error while attempting to bind on address/i,
  /error while attempting to bind on address[^\r\n]*(?:address already in use|(?:winerror|errno)\s*(?:48|98|10048)\b|eaddrinuse|only one usage of each socket address|通常每个套接字地址)/i,
  /\[(?:errno\s*(?:48|98)|(?:errno|winerror)\s*10048)\b\][^\r\n]*(?:address already in use|eaddrinuse|only one usage of each socket address|通常每个套接字地址)/i,
]);
const DESKTOP_SHARE_IMAGE_WIDTH = 1080;
const DESKTOP_SHARE_IMAGE_INITIAL_HEIGHT = 720;
const DESKTOP_SHARE_IMAGE_MAX_HEIGHT = 20000;
const PUBLIC_BIND_HOSTS = Object.freeze(new Set(['0.0.0.0', '::', '[::]', '*']));
const MAC_DESKTOP_CLI_PATH_ENTRIES = Object.freeze([
  '/opt/homebrew/bin',
  '/usr/local/bin',
  '/opt/homebrew/sbin',
  '/usr/local/sbin',
]);
const MAC_DESKTOP_SYSTEM_PATH_ENTRIES = Object.freeze([
  '/usr/bin',
  '/bin',
  '/usr/sbin',
  '/sbin',
]);
const DESKTOP_BACKEND_PATH_DELIMITER = isWindows ? ';' : ':';
const DESKTOP_UPDATE_RUNTIME_RELATIVE_FILES = Object.freeze([
  '.env',
  DESKTOP_PORTFOLIO_PREFERENCES_FILE,
  path.join('data', 'stock_analysis.db'),
  path.join('data', 'stock_analysis.db-wal'),
  path.join('data', 'stock_analysis.db-shm'),
  path.join('data', 'stock_analysis.db-journal'),
  path.join('data', 'screening', 'hotspots.json'),
  path.join('data', 'screening', 'hotspot.history.jsonl'),
  path.join('data', 'screening', 'hotspot_details'),
  path.join('data', 'screening', 'snapshot.last_good.json'),
  path.join('data', 'screening', 'daily_history'),
  path.join('data', 'screening', 'industry_provider_cache'),
  path.join('logs', 'desktop.log'),
]);
const SQLITE_MAIN_DB_RELATIVE_PATH = path.join('data', 'stock_analysis.db');
const SQLITE_MAIN_DB_CANONICAL_PATH = 'data/stock_analysis.db';
const SQLITE_SIDECAR_SUFFIXES = Object.freeze(['-wal', '-shm', '-journal']);
const SQLITE_DB_FAMILY_RELATIVE_PATHS = Object.freeze([
  SQLITE_MAIN_DB_RELATIVE_PATH,
  ...SQLITE_SIDECAR_SUFFIXES.map((suffix) => `${SQLITE_MAIN_DB_RELATIVE_PATH}${suffix}`),
]);
const SQLITE_DB_FAMILY_CANONICAL_SET = new Set([
  SQLITE_MAIN_DB_CANONICAL_PATH,
  ...SQLITE_SIDECAR_SUFFIXES.map((suffix) => `${SQLITE_MAIN_DB_CANONICAL_PATH}${suffix}`),
]);
const SQLITE_DB_FAMILY_SET = new Set(SQLITE_DB_FAMILY_RELATIVE_PATHS);
const SQLITE_BACKUP_TIMEOUT_MS = 30000;

function toCanonicalRelativePath(relativePath) {
  return String(relativePath || '').trim().replace(/\\/g, '/');
}

function isSqliteDbFamilyRelativePath(relativePath) {
  return SQLITE_DB_FAMILY_CANONICAL_SET.has(toCanonicalRelativePath(relativePath));
}

const UPDATE_STATUS = Object.freeze({
  IDLE: 'idle',
  CHECKING: 'checking',
  UP_TO_DATE: 'up-to-date',
  UPDATE_AVAILABLE: 'update-available',
  DOWNLOADING: 'downloading',
  UPDATE_DOWNLOADED: 'update-downloaded',
  INSTALLING: 'installing',
  ERROR: 'error',
});

const UPDATE_MODE = Object.freeze({
  AUTO: 'auto',
  MANUAL: 'manual',
});

function normalizeVersionString(version) {
  return String(version || '')
    .trim()
    .replace(/^v/i, '')
    .replace(/\+.*$/, '');
}

function parseSemver(version) {
  const normalized = normalizeVersionString(version);
  const match = normalized.match(/^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$/);
  if (!match) {
    return null;
  }

  return {
    major: Number.parseInt(match[1], 10),
    minor: Number.parseInt(match[2], 10),
    patch: Number.parseInt(match[3], 10),
    prerelease: match[4] ? match[4].split('.') : [],
  };
}

function comparePrereleaseIdentifiers(left, right) {
  const leftIsNumeric = /^\d+$/.test(left);
  const rightIsNumeric = /^\d+$/.test(right);

  if (leftIsNumeric && rightIsNumeric) {
    const leftNumber = Number.parseInt(left, 10);
    const rightNumber = Number.parseInt(right, 10);
    if (leftNumber === rightNumber) {
      return 0;
    }
    return leftNumber > rightNumber ? 1 : -1;
  }

  if (leftIsNumeric !== rightIsNumeric) {
    return leftIsNumeric ? -1 : 1;
  }

  if (left === right) {
    return 0;
  }
  return left > right ? 1 : -1;
}

function compareVersions(leftVersion, rightVersion) {
  const left = parseSemver(leftVersion);
  const right = parseSemver(rightVersion);
  if (!left || !right) {
    return null;
  }

  for (const key of ['major', 'minor', 'patch']) {
    if (left[key] !== right[key]) {
      return left[key] > right[key] ? 1 : -1;
    }
  }

  if (!left.prerelease.length && !right.prerelease.length) {
    return 0;
  }
  if (!left.prerelease.length) {
    return 1;
  }
  if (!right.prerelease.length) {
    return -1;
  }

  const length = Math.max(left.prerelease.length, right.prerelease.length);
  for (let index = 0; index < length; index += 1) {
    const leftPart = left.prerelease[index];
    const rightPart = right.prerelease[index];
    if (leftPart === undefined) {
      return -1;
    }
    if (rightPart === undefined) {
      return 1;
    }

    const compared = comparePrereleaseIdentifiers(leftPart, rightPart);
    if (compared !== 0) {
      return compared;
    }
  }

  return 0;
}

function normalizeFiniteNumber(value, fallback = null) {
  if (value === null || value === undefined || value === '') {
    return fallback;
  }
  const numberValue = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(numberValue) ? numberValue : fallback;
}

function normalizeDownloadPercent(value) {
  const percent = normalizeFiniteNumber(value);
  if (percent === null) {
    return null;
  }
  return Math.min(100, Math.max(0, Math.round(percent * 10) / 10));
}

function buildUpdateState(state = {}) {
  return {
    status: state.status || UPDATE_STATUS.IDLE,
    updateMode: state.updateMode === UPDATE_MODE.AUTO ? UPDATE_MODE.AUTO : UPDATE_MODE.MANUAL,
    currentVersion: normalizeVersionString(state.currentVersion),
    latestVersion: normalizeVersionString(state.latestVersion),
    releaseUrl:
      typeof state.releaseUrl === 'string' && state.releaseUrl.trim()
        ? state.releaseUrl.trim()
        : RELEASES_PAGE_URL,
    checkedAt: typeof state.checkedAt === 'string' ? state.checkedAt : '',
    publishedAt: typeof state.publishedAt === 'string' ? state.publishedAt : '',
    message: typeof state.message === 'string' ? state.message : '',
    releaseName: typeof state.releaseName === 'string' ? state.releaseName : '',
    tagName: typeof state.tagName === 'string' ? state.tagName : '',
    downloadPercent: normalizeDownloadPercent(state.downloadPercent),
    downloadedBytes: normalizeFiniteNumber(state.downloadedBytes),
    totalBytes: normalizeFiniteNumber(state.totalBytes),
  };
}

function extractReleaseMetadata(release) {
  if (!release || typeof release !== 'object') {
    return null;
  }

  const tagName = typeof release.tag_name === 'string' ? release.tag_name.trim() : '';
  const version = normalizeVersionString(tagName);
  if (!parseSemver(version)) {
    return null;
  }

  return {
    tagName,
    version,
    releaseName: typeof release.name === 'string' ? release.name.trim() : '',
    releaseUrl:
      typeof release.html_url === 'string' && release.html_url.trim()
        ? release.html_url.trim()
        : RELEASES_PAGE_URL,
    publishedAt: typeof release.published_at === 'string' ? release.published_at : '',
  };
}

function evaluateReleaseUpdate({ currentVersion, release, checkedAt = new Date().toISOString() }) {
  const normalizedCurrentVersion = normalizeVersionString(currentVersion);
  if (!parseSemver(normalizedCurrentVersion)) {
    return buildUpdateState({
      status: UPDATE_STATUS.ERROR,
      currentVersion: normalizedCurrentVersion,
      checkedAt,
      message: '当前桌面端版本不是有效的语义化版本，无法检查更新。',
    });
  }

  const releaseMetadata = extractReleaseMetadata(release);
  if (!releaseMetadata) {
    return buildUpdateState({
      status: UPDATE_STATUS.ERROR,
      currentVersion: normalizedCurrentVersion,
      checkedAt,
      message: 'GitHub Release 未返回可识别的语义化版本标签。',
    });
  }

  const compared = compareVersions(normalizedCurrentVersion, releaseMetadata.version);
  if (compared === null) {
    return buildUpdateState({
      status: UPDATE_STATUS.ERROR,
      currentVersion: normalizedCurrentVersion,
      latestVersion: releaseMetadata.version,
      releaseUrl: releaseMetadata.releaseUrl,
      checkedAt,
      releaseName: releaseMetadata.releaseName,
      tagName: releaseMetadata.tagName,
      message: '版本比较失败，无法判断是否存在可用更新。',
    });
  }

  if (compared < 0) {
    return buildUpdateState({
      status: UPDATE_STATUS.UPDATE_AVAILABLE,
      currentVersion: normalizedCurrentVersion,
      latestVersion: releaseMetadata.version,
      releaseUrl: releaseMetadata.releaseUrl,
      checkedAt,
      publishedAt: releaseMetadata.publishedAt,
      releaseName: releaseMetadata.releaseName,
      tagName: releaseMetadata.tagName,
      message: `发现新版本 ${releaseMetadata.version}，可前往 GitHub Releases 下载更新。`,
    });
  }

  return buildUpdateState({
    status: UPDATE_STATUS.UP_TO_DATE,
    currentVersion: normalizedCurrentVersion,
    latestVersion: releaseMetadata.version,
    releaseUrl: releaseMetadata.releaseUrl,
    checkedAt,
    publishedAt: releaseMetadata.publishedAt,
    releaseName: releaseMetadata.releaseName,
    tagName: releaseMetadata.tagName,
    message: '当前桌面端已是最新版本。',
  });
}

function fetchLatestReleaseJson({
  requestUrl = LATEST_RELEASE_API_URL,
  timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS,
  request = https.request,
} = {}) {
  return new Promise((resolve, reject) => {
    let settled = false;
    let response = null;

    const cleanupResponseListeners = () => {
      if (!response) {
        return;
      }
      response.removeAllListeners('data');
      response.removeAllListeners('end');
      response.removeAllListeners('error');
      response.removeAllListeners('aborted');
      response.removeAllListeners('close');
    };

    const finishWithError = (error) => {
      if (settled) {
        return;
      }
      settled = true;
      cleanupResponseListeners();
      if (!req.destroyed) {
        req.destroy();
      }
      reject(error instanceof Error ? error : new Error(String(error)));
    };

    const finishWithResult = (value) => {
      if (settled) {
        return;
      }
      settled = true;
      cleanupResponseListeners();
      resolve(value);
    };

    const req = request(
      requestUrl,
      {
        method: 'GET',
        headers: {
          Accept: 'application/vnd.github+json',
          'User-Agent': 'daily-stock-analysis-desktop',
        },
      },
      (incomingResponse) => {
        response = incomingResponse;
        const chunks = [];

        response.on('data', (chunk) => {
          chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(String(chunk)));
        });

        response.on('end', () => {
          if (settled) {
            return;
          }
          const body = Buffer.concat(chunks).toString('utf-8');
          if (response.statusCode !== 200) {
            finishWithError(new Error(`GitHub API responded with status ${response.statusCode || 'unknown'}`));
            return;
          }

          try {
            finishWithResult(JSON.parse(body));
          } catch (_error) {
            finishWithError(new Error('Failed to parse GitHub release response.'));
          }
        });

        response.on('error', (error) => {
          finishWithError(error);
        });
        response.on('aborted', () => {
          finishWithError(new Error('GitHub API response was aborted.'));
        });
        response.on('close', () => {
          if (!response.complete) {
            finishWithError(new Error('GitHub API response closed before completion.'));
          }
        });
      }
    );

    req.setTimeout(timeoutMs, () => {
      req.destroy(new Error(`GitHub API timeout after ${timeoutMs}ms`));
    });
    req.on('error', finishWithError);
    req.end();
  });
}

async function checkForDesktopUpdates({
  currentVersion,
  timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS,
  fetchLatestRelease = fetchLatestReleaseJson,
} = {}) {
  const release = await fetchLatestRelease({ timeoutMs });
  return evaluateReleaseUpdate({ currentVersion, release });
}

desktopUpdateState = buildUpdateState();
let desktopUpdateChecker = checkForDesktopUpdates;

function resolveEnvExamplePath() {
  if (app.isPackaged) {
    return path.join(process.resourcesPath, '.env.example');
  }
  return path.join(appRootDev, '.env.example');
}

function resolvePackagedExeDir() {
  return path.dirname(app.getPath('exe'));
}

function resolveAppDir() {
  if (app.isPackaged && !isMac) {
    return resolvePackagedExeDir();
  }
  return app.getPath('userData');
}

function resolveUpdateBackupRoot() {
  return path.join(app.getPath('userData'), DESKTOP_UPDATE_BACKUP_DIR);
}

function resolveUpdateBackupManifestPath() {
  return path.join(resolveUpdateBackupRoot(), DESKTOP_UPDATE_BACKUP_MANIFEST_FILE);
}

function resolveRuntimeFileEntries(baseDir = resolveAppDir()) {
  return DESKTOP_UPDATE_RUNTIME_RELATIVE_FILES.map((relativePath) => ({
    relativePath,
    absolutePath: path.join(baseDir, relativePath),
    backupPath: path.join(resolveUpdateBackupRoot(), relativePath),
  }));
}

function readUpdateBackupManifest() {
  const backupRoot = resolveUpdateBackupRoot();
  const manifestPath = resolveUpdateBackupManifestPath();
  const hasManifest = pathExistsOrSymlinkSync(manifestPath);
  const hasBackupRoot = pathExistsOrSymlinkSync(backupRoot);

  if (!hasManifest) {
    if (!hasBackupRoot) {
      return null;
    }
    const entries = fs.readdirSync(backupRoot);
    if (!entries.length) {
      return null;
    }
    throw new Error(
      `Pending update backup directory exists at ${backupRoot} without ${DESKTOP_UPDATE_BACKUP_MANIFEST_FILE}`
    );
  }

  let manifestText = '';
  try {
    manifestText = fs.readFileSync(manifestPath, 'utf-8');
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    throw new Error(`Failed to read update backup manifest at ${manifestPath}: ${message}`);
  }

  let manifest = null;
  try {
    manifest = JSON.parse(manifestText);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    throw new Error(`Malformed update backup manifest at ${manifestPath}: ${message}`);
  }

  if (!manifest || typeof manifest !== 'object' || Array.isArray(manifest)) {
    throw new Error(`Invalid update backup manifest structure at ${manifestPath}`);
  }
  return manifest;
}

function writeUpdateBackupManifest(manifest, targetDir = resolveUpdateBackupRoot()) {
  ensureDirectory(targetDir);
  const manifestPath = path.join(targetDir, DESKTOP_UPDATE_BACKUP_MANIFEST_FILE);
  const tmpManifestPath = `${manifestPath}.tmp.${process.pid}.${Date.now()}`;
  fs.writeFileSync(tmpManifestPath, JSON.stringify(manifest, null, 2), 'utf-8');
  fs.renameSync(tmpManifestPath, manifestPath);
}

function cleanupUpdateBackupStagingDirs() {
  try {
    const userDataDir = app.getPath('userData');
    if (!fs.existsSync(userDataDir)) {
      return;
    }
    fs.readdirSync(userDataDir, { withFileTypes: true }).forEach((entry) => {
      if (!entry.name.startsWith(DESKTOP_UPDATE_BACKUP_STAGING_PREFIX)) {
        return;
      }
      try {
        fs.rmSync(path.join(userDataDir, entry.name), { recursive: true, force: true });
      } catch (_entryErr) {
      }
    });
  } catch (_error) {
  }
}

function cleanupUpdateBackupRoot() {
  try {
    fs.rmSync(resolveUpdateBackupRoot(), { recursive: true, force: true });
  } catch (_error) {
  }
  cleanupUpdateBackupStagingDirs();
}

function retireRestoredUpdateBackup(backupRoot) {
  // Removing an active backup in place can fail (e.g. a locked child file).
  // First make the snapshot undiscoverable by restore, in one same-volume rename.
  // Leftovers under the staging prefix are only eligible for cleanup, never replay.
  const retiredRoot = fs.mkdtempSync(path.join(path.dirname(backupRoot), DESKTOP_UPDATE_BACKUP_STAGING_PREFIX));
  try {
    fs.renameSync(backupRoot, path.join(retiredRoot, 'retired'));
  } finally {
    try {
      fs.rmSync(retiredRoot, { recursive: true, force: true });
    } catch (error) {
      logLine(`[update] deferred cleanup of retired runtime backup at ${retiredRoot}: ${error.message}`);
    }
  }
}

function normalizeBackupFileList(manifest) {
  if (manifest && Array.isArray(manifest.files) && manifest.files.length) {
    return manifest.files.filter((item) => typeof item === 'string' && item.trim()).map((item) => item.trim());
  }
  return DESKTOP_UPDATE_RUNTIME_RELATIVE_FILES.slice();
}

function copyRuntimeStatePathSync(source, target) {
  const stats = fs.statSync(source);
  if (stats.isDirectory()) {
    fs.rmSync(target, { recursive: true, force: true });
    fs.mkdirSync(target, { recursive: true });
    fs.readdirSync(source, { withFileTypes: true }).forEach((entry) => {
      copyRuntimeStatePathSync(path.join(source, entry.name), path.join(target, entry.name));
    });
    return;
  }

  if (!stats.isFile()) {
    throw new Error(`unsupported runtime state path type: ${source}`);
  }

  ensureDirectory(path.dirname(target));
  fs.rmSync(target, { recursive: true, force: true });
  fs.copyFileSync(source, target);
}

function isSqliteDatabaseFileSync(filePath) {
  let fd = null;
  try {
    const stat = fs.lstatSync(filePath);
    if (stat.isSymbolicLink() || !stat.isFile() || stat.size < 16) {
      return false;
    }
    const header = Buffer.alloc(16);
    fd = fs.openSync(filePath, 'r');
    const bytesRead = fs.readSync(fd, header, 0, 16, 0);
    return bytesRead === 16 && header.toString('utf-8') === 'SQLite format 3\0';
  } catch (_error) {
    return false;
  } finally {
    if (fd !== null) {
      try {
        fs.closeSync(fd);
      } catch (_error) {
      }
    }
  }
}

function inspectPathKindSync(targetPath) {
  try {
    const stat = fs.lstatSync(targetPath);
    if (stat.isSymbolicLink()) {
      return 'symlink';
    }
    if (stat.isFile()) {
      return 'file';
    }
    if (stat.isDirectory()) {
      return 'directory';
    }
    return 'other';
  } catch (error) {
    if (error && error.code === 'ENOENT') {
      return 'missing';
    }
    throw error;
  }
}

function snapshotSqliteFamilySignatureSync(dbPath) {
  const parts = [];
  for (const suffix of ['', '-wal', '-journal']) {
    const filePath = `${dbPath}${suffix}`;
    try {
      const stat = fs.lstatSync(filePath);
      parts.push(`${stat.ino}:${stat.size}:${stat.mtimeMs}`);
    } catch (error) {
      if (error && error.code === 'ENOENT') {
        parts.push('MISSING');
      } else {
        throw error;
      }
    }
  }
  return parts.join('|');
}

function backupPackagedRuntimeState() {
  if (!isWindowsNsisInstalledApp()) {
    return;
  }

  const runtimeEntries = resolveRuntimeFileEntries();
  const backedUpFiles = [];
  const backupRoot = resolveUpdateBackupRoot();
  const userDataDir = path.dirname(backupRoot);

  // Stage all runtime backup files and runtime-state.json inside an unpublished
  // sibling staging directory, then atomically publish backupRoot via rename so an
  // interruption before manifest publication never leaves a manifest-less backupRoot
  // that blocks restarting the still-installed previous version (OR-COR-ea1b8457).
  ensureDirectory(userDataDir);
  cleanupUpdateBackupStagingDirs();
  const stagingRoot = fs.mkdtempSync(path.join(userDataDir, DESKTOP_UPDATE_BACKUP_STAGING_PREFIX));

  try {
    const mainDbEntry = runtimeEntries.find((entry) => entry.relativePath === SQLITE_MAIN_DB_RELATIVE_PATH);
    if (mainDbEntry) {
      const mainDbKind = inspectPathKindSync(mainDbEntry.absolutePath);
      const hasSidecar = SQLITE_SIDECAR_SUFFIXES.some((suffix) =>
        pathExistsOrSymlinkSync(`${mainDbEntry.absolutePath}${suffix}`)
      );

      if (mainDbKind === 'missing') {
        if (hasSidecar) {
          throw new Error(
            `Incomplete SQLite database family in ${path.dirname(mainDbEntry.absolutePath)}: sidecar file(s) exist without ${SQLITE_MAIN_DB_RELATIVE_PATH}`
          );
        }
      } else if (mainDbKind !== 'file') {
        throw new Error(
          `Unsupported SQLite database path (${mainDbKind}) at ${mainDbEntry.absolutePath}`
        );
      } else {
        // Always use SQLite Online Backup API + integrity_check so WAL/hot-journal commits
        // are merged cleanly and corrupt headers are never silently copied as valid backups.
        const stagedDbBackupPath = path.join(stagingRoot, SQLITE_MAIN_DB_RELATIVE_PATH);
        backupSqliteDatabaseSync(mainDbEntry.absolutePath, stagedDbBackupPath, {
          allowOverwrite: true,
        });
        backedUpFiles.push(SQLITE_MAIN_DB_RELATIVE_PATH);
      }
    }

    runtimeEntries.forEach(({ relativePath, absolutePath }) => {
      if (SQLITE_DB_FAMILY_SET.has(relativePath)) {
        return;
      }
      if (!fs.existsSync(absolutePath)) {
        return;
      }
      copyRuntimeStatePathSync(absolutePath, path.join(stagingRoot, relativePath));
      backedUpFiles.push(relativePath);
    });

    if (!backedUpFiles.length) {
      fs.rmSync(stagingRoot, { recursive: true, force: true });
      cleanupUpdateBackupRoot();
      return;
    }

    writeUpdateBackupManifest(
      {
        backedAt: new Date().toISOString(),
        appVersion: resolveDesktopVersion(),
        files: backedUpFiles,
      },
      stagingRoot
    );

    // Replace any previous backupRoot only after stagingRoot is complete with manifest.
    if (pathExistsOrSymlinkSync(backupRoot)) {
      fs.rmSync(backupRoot, { recursive: true, force: true });
    }
    fs.renameSync(stagingRoot, backupRoot);
  } catch (error) {
    try {
      fs.rmSync(stagingRoot, { recursive: true, force: true });
    } catch (_cleanupErr) {
    }
    throw error;
  }
}

function restorePackagedRuntimeStateFromBackup() {
  const result = {
    backupRoot: null,
    restored: [],
    failed: [],
    skipped: [],
  };

  if (!isWindowsNsisInstalledApp()) {
    return result;
  }

  // Discard any unpublished staging directories left behind by an interrupted backup
  // before manifest publication (the backup never finished and NSIS never started).
  cleanupUpdateBackupStagingDirs();

  let manifest = null;
  let backupRoot = null;
  try {
    manifest = readUpdateBackupManifest();
    if (!manifest) {
      return result;
    }

    backupRoot = resolveUpdateBackupRoot();
    result.backupRoot = backupRoot;
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    result.failed.push(`${SQLITE_MAIN_DB_RELATIVE_PATH} (${message})`);
    return result;
  }

  const backupAppVersion = normalizeVersionString(manifest.appVersion);
  const currentAppVersion = normalizeVersionString(resolveDesktopVersion());
  const versionComparison = backupAppVersion && currentAppVersion
    ? compareVersions(backupAppVersion, currentAppVersion)
    : null;
  const isSameAppVersion = Boolean(
    backupAppVersion &&
    currentAppVersion &&
    (versionComparison === 0 || (versionComparison === null && backupAppVersion === currentAppVersion))
  );
  if (isSameAppVersion) {
    const reason = `stale backup target ${backupAppVersion} was discarded because current version did not change`;
    try {
      retireRestoredUpdateBackup(backupRoot);
      result.skipped.push(reason);
      logLine(`[update] discarded runtime restore backup because app version did not change after update attempt: ${currentAppVersion}`);
    } catch (error) {
      result.failed.push(`${SQLITE_MAIN_DB_RELATIVE_PATH} (could not retire stale update backup: ${error.message})`);
    }
    return result;
  }

  const appDir = resolveAppDir();
  const runtimeEntries = resolveRuntimeFileEntries(appDir);
  const hasExplicitManifestFiles = Boolean(manifest && Array.isArray(manifest.files) && manifest.files.length);
  const relativeFiles = normalizeBackupFileList(manifest);
  const rawDbFamilyManifestFiles = relativeFiles.filter((rel) => isSqliteDbFamilyRelativePath(rel));
  const dbFamilyManifestFiles = hasExplicitManifestFiles
    ? rawDbFamilyManifestFiles
    : rawDbFamilyManifestFiles.filter((rel) => fs.existsSync(path.join(backupRoot, rel)));
  const otherManifestFiles = relativeFiles.filter((rel) => !isSqliteDbFamilyRelativePath(rel));
  const failedRelativeFiles = [];

  try {
    // Validate, consolidate (via SQLite Online Backup API + integrity_check), and atomically
    // publish the SQLite DB family while preserving a live-family rollback snapshot so a
    // locked live WAL can never leave a mismatched new-DB + old-WAL pair.
    if (dbFamilyManifestFiles.length > 0) {
      const dbFamilyCanonicalSet = new Set(dbFamilyManifestFiles.map((rel) => toCanonicalRelativePath(rel)));
      const missingBackupDbFiles = dbFamilyManifestFiles.filter(
        (rel) => !fs.existsSync(path.join(backupRoot, rel))
      );
      if (!dbFamilyCanonicalSet.has(SQLITE_MAIN_DB_CANONICAL_PATH)) {
        failedRelativeFiles.push(...dbFamilyManifestFiles);
        result.failed.push(`${SQLITE_MAIN_DB_RELATIVE_PATH} (backup manifest lists SQLite sidecar without main database)`);
      } else if (missingBackupDbFiles.length > 0) {
        const missingMsg = `missing backup SQLite file(s): ${missingBackupDbFiles.join(', ')}`;
        failedRelativeFiles.push(...dbFamilyManifestFiles);
        result.failed.push(`${SQLITE_MAIN_DB_RELATIVE_PATH} (${missingMsg})`);
      } else {
        const mainTargetPath = path.join(appDir, SQLITE_MAIN_DB_RELATIVE_PATH);
        const targetDataDir = path.dirname(mainTargetPath);
        let stageDir = null;
        let rollbackDir = null;
        const movedLiveFiles = [];
        let publishedNewMain = false;
        let rollbackIncomplete = false;
        const dbFamilyFilesToStage = dbFamilyManifestFiles.slice();

        try {
          // Compatibility guard (OR-COM-cd2b954b): an older version's partial restore may
          // have rewritten manifest.files to only list stock_analysis.db while leaving
          // stock_analysis.db-wal or -journal in backupRoot. Always include physically
          // present backup sidecars in staging so WAL/journal commits are never discarded.
          for (const suffix of ['-wal', '-journal']) {
            const sidecarRel = `${SQLITE_MAIN_DB_RELATIVE_PATH}${suffix}`;
            const sidecarCanonical = `${SQLITE_MAIN_DB_CANONICAL_PATH}${suffix}`;
            if (dbFamilyCanonicalSet.has(sidecarCanonical)) {
              continue;
            }
            const sidecarAbs = path.join(backupRoot, sidecarRel);
            const sidecarKind = inspectPathKindSync(sidecarAbs);
            if (sidecarKind === 'missing') {
              continue;
            }
            if (sidecarKind !== 'file') {
              throw new Error(`Unexpected ${sidecarKind} at backup SQLite sidecar path: ${sidecarAbs}`);
            }
            dbFamilyFilesToStage.push(sidecarRel);
          }

          ensureDirectory(targetDataDir);
          stageDir = fs.mkdtempSync(path.join(targetDataDir, '.dsa-sqlite-restore-stage-'));
          const stagedMainDbPath = path.join(stageDir, 'stock_analysis.db');

          dbFamilyFilesToStage.forEach((relativePath) => {
            const canonicalRel = toCanonicalRelativePath(relativePath);
            // Omit -shm from staging so SQLite rebuilds the WAL index cleanly.
            if (canonicalRel === `${SQLITE_MAIN_DB_CANONICAL_PATH}-shm`) {
              return;
            }
            const source = path.join(backupRoot, relativePath);
            const suffix = canonicalRel.slice(SQLITE_MAIN_DB_CANONICAL_PATH.length);
            const stagedDest = `${stagedMainDbPath}${suffix}`;
            fs.copyFileSync(source, stagedDest);
            try {
              fs.chmodSync(stagedDest, 0o600);
            } catch (_chmodErr) {
            }
          });

          // Always recover and integrity-check the staged backup DB via SQLite Online Backup
          // API before touching the live target family (a damaged header must never publish).
          const stagedVerifiedDbPath = path.join(stageDir, 'stock_analysis.verified.db');
          backupSqliteDatabaseSync(stagedMainDbPath, stagedVerifiedDbPath, {
            allowOverwrite: true,
          });

          // Validate every existing live SQLite family path is a regular file BEFORE moving
          // anything so an unexpected directory or symlink is never moved or deleted.
          const liveFamilyPaths = [
            mainTargetPath,
            ...SQLITE_SIDECAR_SUFFIXES.map((suffix) => `${mainTargetPath}${suffix}`),
          ];
          const existingLivePaths = [];
          liveFamilyPaths.forEach((livePath) => {
            const liveKind = inspectPathKindSync(livePath);
            if (liveKind === 'missing') {
              return;
            }
            if (liveKind !== 'file') {
              throw new Error(`Unexpected ${liveKind} at live SQLite path: ${livePath}`);
            }
            existingLivePaths.push(livePath);
          });

          // Move all existing live SQLite family files into a same-filesystem rollback
          // directory before publishing the consolidated DB. If any live file (e.g. -wal)
          // is locked, rollback restores the exact previous live family (or preserves rollbackDir).
          rollbackDir = fs.mkdtempSync(path.join(targetDataDir, '.dsa-sqlite-live-rollback-'));
          existingLivePaths.forEach((livePath, idx) => {
            const rollbackPath = path.join(rollbackDir, `live-${idx}-${path.basename(livePath)}`);
            fs.renameSync(livePath, rollbackPath);
            movedLiveFiles.push({ livePath, rollbackPath });
          });

          fs.renameSync(stagedVerifiedDbPath, mainTargetPath);
          publishedNewMain = true;
          result.restored.push(...dbFamilyFilesToStage);
        } catch (error) {
          const rollbackErrors = [];
          if (publishedNewMain) {
            try {
              fs.rmSync(mainTargetPath, { force: true });
            } catch (rmErr) {
              rollbackIncomplete = true;
              rollbackErrors.push(rmErr instanceof Error ? rmErr.message : String(rmErr));
            }
          }
          for (let idx = movedLiveFiles.length - 1; idx >= 0; idx -= 1) {
            const { livePath, rollbackPath } = movedLiveFiles[idx];
            if (!pathExistsOrSymlinkSync(rollbackPath)) {
              continue;
            }
            if (pathExistsOrSymlinkSync(livePath)) {
              rollbackIncomplete = true;
              rollbackErrors.push(`cannot restore ${livePath} because path was recreated`);
              continue;
            }
            try {
              fs.renameSync(rollbackPath, livePath);
            } catch (rollbackErr) {
              rollbackIncomplete = true;
              rollbackErrors.push(
                rollbackErr instanceof Error ? rollbackErr.message : String(rollbackErr)
              );
            }
          }
          let message = error instanceof Error ? error.message : String(error);
          if (rollbackIncomplete && rollbackDir) {
            message = `${message}; rollback incomplete (${rollbackErrors.join('; ')}); preserved live database copy at ${rollbackDir}`;
          }
          failedRelativeFiles.push(...dbFamilyFilesToStage);
          result.failed.push(`${SQLITE_MAIN_DB_RELATIVE_PATH} (${message})`);
        } finally {
          if (stageDir) {
            try {
              fs.rmSync(stageDir, { recursive: true, force: true });
            } catch (_cleanupErr) {
            }
          }
          if (rollbackDir && !rollbackIncomplete) {
            try {
              fs.rmSync(rollbackDir, { recursive: true, force: true });
            } catch (_cleanupErr) {
            }
          }
        }
      }
    }

    otherManifestFiles.forEach((relativePath) => {
      try {
        const entry = runtimeEntries.find((candidate) => candidate.relativePath === relativePath);
        const source = path.join(backupRoot, relativePath);
        const target = entry ? entry.absolutePath : path.join(appDir, relativePath);
        if (!fs.existsSync(source)) {
          return;
        }
        copyRuntimeStatePathSync(source, target);
        result.restored.push(relativePath);
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error);
        failedRelativeFiles.push(relativePath);
        result.failed.push(`${relativePath} (${message})`);
      }
    });
  } finally {
    if (!result.failed.length) {
      try {
        retireRestoredUpdateBackup(backupRoot);
      } catch (error) {
        // Do not admit writes while a later startup could still replay this backup.
        result.failed.push(`${SQLITE_MAIN_DB_RELATIVE_PATH} (could not retire update backup: ${error.message})`);
      }
    } else {
      try {
        writeUpdateBackupManifest({
          ...manifest,
          files: failedRelativeFiles,
          lastRestoreFailedAt: new Date().toISOString(),
        });
      } catch (error) {
        logLine(`[update] failed to rewrite pending restore manifest: ${error instanceof Error ? error.message : String(error)}`);
        if (dbFamilyManifestFiles.length > 0) {
          // The old manifest still permits SQLite replay, even when only a
          // non-database restore failed. Block writes until a safe retry.
          result.failed.push(`${SQLITE_MAIN_DB_RELATIVE_PATH} (could not persist restore progress: ${error.message})`);
        }
      }
    }
  }

  if (result.restored.length) {
    console.log(`[update] restored runtime files from backup: ${result.restored.join(', ')}`);
  }
  if (result.failed.length) {
    logLine(`[update] skipped runtime restore files after copy failure: ${result.failed.join(', ')}`);
  }
  if (result.skipped.length) {
    logLine(`[update] skipped runtime restore: ${result.skipped.join(', ')}`);
  }

  return result;
}

function pathExistsOrSymlinkSync(targetPath) {
  try {
    fs.lstatSync(targetPath);
    return true;
  } catch (error) {
    if (error && error.code === 'ENOENT') {
      return false;
    }
    throw error;
  }
}

function resolveExecutableOnPath(binName) {
  if (path.isAbsolute(binName)) {
    return binName;
  }
  const pathEntries = String(process.env.PATH || '').split(path.delimiter).filter(Boolean);
  for (const dir of pathEntries) {
    const candidate = path.join(dir, binName);
    try {
      const stat = fs.statSync(candidate);
      if (stat.isFile()) {
        return candidate;
      }
    } catch (_error) {
    }
  }
  return null;
}

function isRealMacXcodeCltPythonStub(pyBin, execFileSyncFn) {
  if (path.sep !== '/' || os.platform() !== 'darwin') {
    return false;
  }
  const resolved = resolveExecutableOnPath(pyBin);
  if (resolved !== '/usr/bin/python3') {
    return false;
  }
  if (!fs.existsSync('/usr/bin/xcode-select')) {
    return false;
  }
  try {
    execFileSyncFn('/usr/bin/xcode-select', ['-p'], {
      stdio: 'pipe',
      timeout: 5000,
    });
    return false;
  } catch (_error) {
    return true;
  }
}

function isPathReadableAndWritableSync(targetPath) {
  try {
    fs.accessSync(targetPath, fs.constants.R_OK | fs.constants.W_OK);
    return true;
  } catch (_error) {
    return false;
  }
}

function runBundledBackendSqliteBackupSync(inputDbPath, tmpTargetPath, execFileSyncFn, { readOnly = false } = {}) {
  let backendPath = null;
  try {
    backendPath = resolveBackendPath();
  } catch (_error) {
    return false;
  }
  if (!backendPath) {
    return false;
  }
  try {
    const stat = fs.statSync(backendPath);
    if (!stat.isFile() || stat.size === 0) {
      return false;
    }
  } catch (_error) {
    return false;
  }

  const isHostWindows = path.sep === '\\' || process.env.OS === 'Windows_NT';
  const helperEnv = {
    ...process.env,
    DSA_SQLITE_BACKUP_HELPER: '1',
    DSA_SQLITE_BACKUP_SRC: inputDbPath,
    DSA_SQLITE_BACKUP_DST: tmpTargetPath,
    DSA_SQLITE_BACKUP_READONLY: readOnly ? '1' : '0',
  };

  try {
    if (isHostWindows && /\.(cmd|bat)$/i.test(backendPath)) {
      execFileSyncFn(process.env.ComSpec || 'cmd.exe', ['/d', '/s', '/c', backendPath], {
        env: helperEnv,
        stdio: 'pipe',
        timeout: SQLITE_BACKUP_TIMEOUT_MS,
        windowsHide: true,
      });
    } else {
      execFileSyncFn(backendPath, [], {
        env: helperEnv,
        stdio: 'pipe',
        timeout: SQLITE_BACKUP_TIMEOUT_MS,
        windowsHide: true,
      });
    }
    return true;
  } catch (error) {
    const stderrText = error && error.stderr ? String(error.stderr) : '';
    if (stderrText.includes('DSA_SQLITE_BACKUP_ERROR:')) {
      throw new Error(stderrText.trim());
    }
    if (
      error &&
      ['ENOENT', 'EACCES', 'ENOEXEC', 'EINVAL', 'UNKNOWN'].includes(error.code)
    ) {
      return false;
    }
    throw error;
  }
}

function runSqliteOnlineBackupSync(
  inputDbPath,
  tmpTargetDir,
  tmpFileName,
  execFileSyncFn,
  { readOnly = false } = {}
) {
  const tmpTargetPath = path.join(tmpTargetDir, tmpFileName);

  // 1) Prefer the bundled frozen backend's built-in SQLite Online Backup helper
  //    so packaged Windows/macOS apps work on clean machines with no host sqlite3/python.
  if (runBundledBackendSqliteBackupSync(inputDbPath, tmpTargetPath, execFileSyncFn, { readOnly })) {
    return;
  }

  // 2) Host sqlite3 CLI (always available on macOS at /usr/bin/sqlite3).
  const sqliteCandidates = [];
  if (path.sep === '/' && os.platform() === 'darwin' && fs.existsSync('/usr/bin/sqlite3')) {
    sqliteCandidates.push('/usr/bin/sqlite3');
  }
  sqliteCandidates.push('sqlite3');

  for (const sqliteBin of sqliteCandidates) {
    try {
      const cliArgs = readOnly
        ? ['-readonly', inputDbPath, '.timeout 5000', `.backup ./${tmpFileName}`]
        : [inputDbPath, '.timeout 5000', `.backup ./${tmpFileName}`];
      execFileSyncFn(sqliteBin, cliArgs, {
        cwd: tmpTargetDir,
        stdio: 'pipe',
        timeout: SQLITE_BACKUP_TIMEOUT_MS,
        windowsHide: true,
      });
      const checkOutput = execFileSyncFn(
        sqliteBin,
        [tmpTargetPath, 'PRAGMA integrity_check;'],
        {
          cwd: tmpTargetDir,
          encoding: 'utf-8',
          stdio: 'pipe',
          timeout: SQLITE_BACKUP_TIMEOUT_MS,
          windowsHide: true,
        }
      );
      if (String(checkOutput || '').trim() !== 'ok') {
        throw new Error(`SQLite backup integrity_check failed: ${String(checkOutput || '').trim()}`);
      }
      return;
    } catch (error) {
      if (error && error.code === 'ENOENT') {
        continue;
      }
      throw error;
    }
  }

  // 3) Host Python stdlib sqlite3 fallback (dev / test environments).
  const isHostWindows = path.sep === '\\' || process.env.OS === 'Windows_NT';
  const pythonCandidates = isHostWindows
    ? ['python', 'python3']
    : ['python3', 'python'];
  const pyScript = [
    'import os, sqlite3, sys',
    'from pathlib import Path',
    'src_path, dst_path, ro_flag = sys.argv[1], sys.argv[2], sys.argv[3]',
    'if ro_flag == "1":',
    '    src_uri = f"{Path(os.path.abspath(src_path)).as_uri()}?mode=ro"',
    '    src = sqlite3.connect(src_uri, uri=True, timeout=5.0)',
    'else:',
    '    src = sqlite3.connect(src_path, timeout=5.0)',
    'dst = sqlite3.connect(dst_path, timeout=5.0)',
    'try:',
    '    src.backup(dst)',
    '    dst.commit()',
    '    row = dst.execute("PRAGMA integrity_check").fetchone()',
    '    if not row or row[0] != "ok":',
    '        raise RuntimeError(f"integrity_check failed: {row}")',
    'finally:',
    '    dst.close()',
    '    src.close()',
  ].join('\n');

  for (const pyBin of pythonCandidates) {
    if (isRealMacXcodeCltPythonStub(pyBin, execFileSyncFn)) {
      continue;
    }
    try {
      execFileSyncFn(pyBin, ['-c', pyScript, inputDbPath, tmpTargetPath, readOnly ? '1' : '0'], {
        stdio: 'pipe',
        timeout: SQLITE_BACKUP_TIMEOUT_MS,
        windowsHide: true,
      });
      return;
    } catch (error) {
      if (error && (error.code === 'ENOENT' || (isHostWindows && error.status === 9009))) {
        continue;
      }
      throw error;
    }
  }

  throw new Error('No SQLite backup engine available (bundled backend, sqlite3, and python3 unavailable)');
}

function backupSqliteDatabaseSync(sourceDbPath, targetDbPath, { allowOverwrite = false } = {}) {
  const execFileSyncFn = childProcess.execFileSync;
  if (typeof execFileSyncFn !== 'function') {
    throw new Error('SQLite backup unavailable: child_process.execFileSync is missing');
  }

  const sourceStat = fs.lstatSync(sourceDbPath);
  if (sourceStat.isSymbolicLink() || !sourceStat.isFile()) {
    throw new Error(`unsupported SQLite database source path: ${sourceDbPath}`);
  }

  for (const suffix of SQLITE_SIDECAR_SUFFIXES) {
    const sidecarPath = `${sourceDbPath}${suffix}`;
    if (pathExistsOrSymlinkSync(sidecarPath)) {
      const sidecarStat = fs.lstatSync(sidecarPath);
      if (sidecarStat.isSymbolicLink() || !sidecarStat.isFile()) {
        throw new Error(`unsupported SQLite sidecar path: ${sidecarPath}`);
      }
    }
  }

  const targetDir = path.dirname(targetDbPath);
  ensureDirectory(targetDir);

  const tmpTargetDir = fs.mkdtempSync(path.join(targetDir, '.dsa-sqlite-migrate-'));
  try {
    fs.chmodSync(tmpTargetDir, 0o700);
  } catch (_error) {
  }
  const tmpFileName = 'stock_analysis.db';
  const tmpTargetPath = path.join(tmpTargetDir, tmpFileName);
  let stagingDir = null;

  try {
    const sourceDir = path.dirname(sourceDbPath);
    let canOpenDirectlyRw = isPathReadableAndWritableSync(sourceDbPath) && isPathReadableAndWritableSync(sourceDir);
    if (canOpenDirectlyRw) {
      for (const suffix of ['-wal', '-journal']) {
        const sidecarPath = `${sourceDbPath}${suffix}`;
        if (fs.existsSync(sidecarPath) && !isPathReadableAndWritableSync(sidecarPath)) {
          canOpenDirectlyRw = false;
          break;
        }
      }
    }

    if (canOpenDirectlyRw) {
      // Writable source: run SQLite Online Backup API directly under SQLite's lock.
      runSqliteOnlineBackupSync(sourceDbPath, tmpTargetDir, tmpFileName, execFileSyncFn, {
        readOnly: false,
      });
    } else {
      // Read-only source: prefer a direct read-only SQLite connection first (real SQLite
      // lock, zero copy-race window). Only fall back to writable staging when recovery of
      // a hot rollback journal or read-only WAL requires write access.
      let directRoSucceeded = false;
      let directRoError = null;
      try {
        runSqliteOnlineBackupSync(sourceDbPath, tmpTargetDir, tmpFileName, execFileSyncFn, {
          readOnly: true,
        });
        directRoSucceeded = true;
      } catch (error) {
        directRoError = error;
      }

      if (!directRoSucceeded) {
        const hasRecoverySidecar =
          fs.existsSync(`${sourceDbPath}-journal`) || fs.existsSync(`${sourceDbPath}-wal`);
        if (!hasRecoverySidecar) {
          throw directRoError;
        }
        for (const suffix of ['', ...SQLITE_SIDECAR_SUFFIXES]) {
          try {
            fs.rmSync(`${tmpTargetPath}${suffix}`, { force: true });
          } catch (_rmErr) {
          }
        }
        stagingDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-sqlite-stage-'));
        const stagedDbPath = path.join(stagingDir, 'stock_analysis.db');
        const sigBefore = snapshotSqliteFamilySignatureSync(sourceDbPath);
        fs.copyFileSync(sourceDbPath, stagedDbPath);
        try {
          fs.chmodSync(stagedDbPath, 0o600);
        } catch (_error) {
        }
        for (const suffix of ['-wal', '-journal']) {
          const sidecarPath = `${sourceDbPath}${suffix}`;
          if (fs.existsSync(sidecarPath)) {
            const stagedSidecar = `${stagedDbPath}${suffix}`;
            fs.copyFileSync(sidecarPath, stagedSidecar);
            try {
              fs.chmodSync(stagedSidecar, 0o600);
            } catch (_error) {
            }
          }
        }
        const sigAfter = snapshotSqliteFamilySignatureSync(sourceDbPath);
        if (sigBefore !== sigAfter) {
          throw new Error('SQLite source database changed during read-only recovery staging');
        }
        runSqliteOnlineBackupSync(stagedDbPath, tmpTargetDir, tmpFileName, execFileSyncFn, {
          readOnly: false,
        });
      }
    }

    for (const suffix of SQLITE_SIDECAR_SUFFIXES) {
      try {
        fs.rmSync(`${tmpTargetPath}${suffix}`, { force: true });
      } catch (_error) {
      }
    }
    if (!fs.existsSync(tmpTargetPath)) {
      throw new Error('SQLite backup completed without producing target database file');
    }

    if (allowOverwrite) {
      fs.rmSync(targetDbPath, { force: true });
      fs.renameSync(tmpTargetPath, targetDbPath);
    } else {
      // Atomic no-replace publish: fails with EEXIST if targetDbPath appeared concurrently.
      fs.linkSync(tmpTargetPath, targetDbPath);
    }
  } finally {
    if (stagingDir) {
      try {
        fs.rmSync(stagingDir, { recursive: true, force: true });
      } catch (_error) {
      }
    }
    try {
      fs.rmSync(tmpTargetDir, { recursive: true, force: true });
    } catch (_error) {
    }
  }
}

function getMacDbMigrationFailureMessage(migrationResult) {
  if (!migrationResult || !Array.isArray(migrationResult.failed) || !migrationResult.failed.length) {
    return '';
  }
  const dbFailure = migrationResult.failed.find((entry) =>
    String(entry || '').startsWith(SQLITE_MAIN_DB_RELATIVE_PATH)
  );
  if (!dbFailure) {
    return '';
  }
  return `Legacy macOS SQLite database migration failed (${dbFailure}); backend startup was blocked to avoid creating an empty database over existing data.`;
}

function getWindowsDbRestoreFailureMessage(restoreResult) {
  if (!restoreResult || !Array.isArray(restoreResult.failed) || !restoreResult.failed.length) {
    return '';
  }
  const dbFailure = restoreResult.failed.find((entry) =>
    String(entry || '').startsWith(SQLITE_MAIN_DB_RELATIVE_PATH)
  );
  if (!dbFailure) {
    return '';
  }
  return `Windows SQLite database restore failed after update (${dbFailure}); backend startup was blocked to protect your database backup at ${restoreResult.backupRoot || 'backup directory'}.`;
}

function migrateMacPackagedRuntimeState() {
  const result = {
    sourceDir: null,
    targetDir: null,
    migrated: [],
    skipped: [],
    failed: [],
  };

  if (!app.isPackaged || !isMac) {
    return result;
  }

  let sourceDir = null;
  let targetDir = null;
  try {
    sourceDir = resolvePackagedExeDir();
    targetDir = resolveAppDir();
    result.sourceDir = sourceDir;
    result.targetDir = targetDir;

    if (sourceDir === targetDir) {
      return result;
    }

    // Independently inspect target SQLite DB state even when no legacy DB exists,
    // so orphaned target sidecars, dangling symlinks, or directories always fail closed.
    const targetMainDbPath = path.join(targetDir, SQLITE_MAIN_DB_RELATIVE_PATH);
    const targetMainKind = inspectPathKindSync(targetMainDbPath);
    const targetHasSidecar = SQLITE_SIDECAR_SUFFIXES.some((suffix) =>
      pathExistsOrSymlinkSync(`${targetMainDbPath}${suffix}`)
    );

    if (targetMainKind !== 'missing' && targetMainKind !== 'file') {
      result.failed.push(
        `${SQLITE_MAIN_DB_RELATIVE_PATH} (target SQLite database path is not a regular file: ${targetMainKind})`
      );
      return result;
    }
    if (targetMainKind === 'missing' && targetHasSidecar) {
      result.failed.push(
        `${SQLITE_MAIN_DB_RELATIVE_PATH} (orphaned target SQLite sidecar file exists without main database)`
      );
      return result;
    }

    // Resolve any pending macOS installer SQLite migration marker persisted before swap
    // (protects against SIGKILL/power-loss between installer bundle swap and DB publish).
    const targetDataDir = path.dirname(targetMainDbPath);
    const pendingMarkerPath = path.join(targetDataDir, '.dsa-sqlite-pending-migration');
    if (pathExistsOrSymlinkSync(pendingMarkerPath)) {
      const bundlePath = path.resolve(sourceDir, '..', '..');
      const installLock = path.join(path.dirname(bundlePath), '.' + path.basename(bundlePath) + '.install.lock');
      if (pathExistsOrSymlinkSync(installLock)) {
        throw new Error('macOS installer is handling a pending SQLite migration. Finish or retry the installer first.');
      }

      const markerKind = inspectPathKindSync(pendingMarkerPath);
      if (markerKind !== 'file') {
        throw new Error('Invalid pending macOS migration marker: ' + markerKind);
      }
      const pendingRel = fs.readFileSync(pendingMarkerPath, 'utf-8').trimEnd();
      if (!/^\.dsa-sqlite-migrate\.[^/\r\n]+\/stock_analysis\.db$/.test(pendingRel) || pendingRel.includes('..')) {
        throw new Error('Malformed pending macOS migration marker at ' + pendingMarkerPath);
      }

      const pendingStagedDb = path.join(targetDataDir, pendingRel);
      const pendingStagedDir = path.dirname(pendingStagedDb);
      if (inspectPathKindSync(pendingStagedDir) !== 'directory' || inspectPathKindSync(pendingStagedDb) !== 'file') {
        throw new Error('Pending macOS migration snapshot is missing or invalid at ' + pendingStagedDb);
      }
      if (pathExistsOrSymlinkSync(path.join(pendingStagedDir, 'pre-migration.db'))) {
        throw new Error('Retry the macOS installer to finish SQLite recovery at ' + pendingStagedDir);
      }
      // Keep the verified image's hard link until cleanup so either entry point can finish a retry.
      const verifiedDb = path.join(pendingStagedDir, 'verified.db');
      const verifiedKind = inspectPathKindSync(verifiedDb);
      if (verifiedKind !== 'missing' && verifiedKind !== 'file') {
        throw new Error('Invalid verified SQLite migration file at ' + verifiedDb);
      }
      if (targetMainKind === 'file') {
        const targetStat = fs.statSync(targetMainDbPath, { bigint: true });
        const committed = [pendingStagedDb, ...(verifiedKind === 'file' ? [verifiedDb] : [])].some((file) => {
          const stat = fs.statSync(file, { bigint: true });
          return targetStat.dev === stat.dev && targetStat.ino === stat.ino;
        });
        if (!committed) {
          throw new Error('Retry the macOS installer to resolve the existing SQLite database. Snapshot preserved at ' + pendingStagedDb);
        }
      } else {
        if (verifiedKind === 'missing') {
          backupSqliteDatabaseSync(pendingStagedDb, verifiedDb);
        }
        if (SQLITE_SIDECAR_SUFFIXES.some((suffix) => pathExistsOrSymlinkSync(targetMainDbPath + suffix))) {
          throw new Error('Orphaned target SQLite sidecar appeared during pending migration');
        }
        fs.linkSync(verifiedDb, targetMainDbPath);
        result.migrated.push(SQLITE_MAIN_DB_RELATIVE_PATH);
      }
      try {
        fs.rmSync(pendingMarkerPath, { force: true });
        fs.rmSync(pendingStagedDir, { recursive: true, force: true });
      } catch (_cleanupErr) {
      }
      if (targetMainKind === 'missing') {
        return result;
      }
    }

    if (!fs.existsSync(sourceDir)) {
      return result;
    }

    const existingSourceDbFamily = SQLITE_DB_FAMILY_RELATIVE_PATHS.filter((relativePath) =>
      pathExistsOrSymlinkSync(path.join(sourceDir, relativePath))
    );
    if (existingSourceDbFamily.length > 0) {
      const sourceMainDbPath = path.join(sourceDir, SQLITE_MAIN_DB_RELATIVE_PATH);
      const sourceMainKind = inspectPathKindSync(sourceMainDbPath);

      if (targetMainKind === 'file') {
        existingSourceDbFamily.forEach((relativePath) => {
          result.skipped.push(relativePath);
        });
      } else if (sourceMainKind === 'missing') {
        result.failed.push(
          `${SQLITE_MAIN_DB_RELATIVE_PATH} (incomplete legacy SQLite family: sidecar file(s) exist without main database)`
        );
      } else if (sourceMainKind !== 'file') {
        result.failed.push(
          `${SQLITE_MAIN_DB_RELATIVE_PATH} (unsupported legacy SQLite database path: ${sourceMainKind})`
        );
      } else {
        try {
          backupSqliteDatabaseSync(sourceMainDbPath, targetMainDbPath);
          result.migrated.push(SQLITE_MAIN_DB_RELATIVE_PATH);
        } catch (error) {
          const message = error instanceof Error ? error.message : String(error);
          result.failed.push(`${SQLITE_MAIN_DB_RELATIVE_PATH} (${message})`);
        }
      }
    }
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    result.failed.push(`${SQLITE_MAIN_DB_RELATIVE_PATH} (${message})`);
    return result;
  }

  DESKTOP_UPDATE_RUNTIME_RELATIVE_FILES.forEach((relativePath) => {
    if (SQLITE_DB_FAMILY_SET.has(relativePath)) {
      return;
    }
    const source = path.join(sourceDir, relativePath);
    const target = path.join(targetDir, relativePath);

    if (!fs.existsSync(source)) {
      return;
    }
    if (fs.existsSync(target)) {
      result.skipped.push(relativePath);
      return;
    }

    try {
      copyRuntimeStatePathSync(source, target);
      result.migrated.push(relativePath);
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      result.failed.push(`${relativePath} (${message})`);
    }
  });

  return result;
}

function resolveBackendPath() {
  if (process.env.DSA_BACKEND_PATH) {
    return process.env.DSA_BACKEND_PATH;
  }

  if (app.isPackaged) {
    const backendDir = path.join(process.resourcesPath, 'backend');
    const exeName = isWindows ? 'stock_analysis.exe' : 'stock_analysis';
    const oneDirPath = path.join(backendDir, 'stock_analysis', exeName);
    if (fs.existsSync(oneDirPath)) {
      return oneDirPath;
    }
    return path.join(backendDir, exeName);
  }

  return null;
}

function extendMacDesktopBackendPath(rawPath) {
  if (!isMac) {
    return rawPath;
  }

  const seen = new Set();
  const entries = String(rawPath || '')
    .split(DESKTOP_BACKEND_PATH_DELIMITER)
    .map((entry) => entry.trim())
    .filter(Boolean)
    .filter((entry) => {
      if (seen.has(entry)) {
        return false;
      }
      seen.add(entry);
      return true;
    });

  [...MAC_DESKTOP_CLI_PATH_ENTRIES, ...MAC_DESKTOP_SYSTEM_PATH_ENTRIES].forEach((entry) => {
    if (!seen.has(entry)) {
      entries.push(entry);
      seen.add(entry);
    }
  });

  return entries.join(DESKTOP_BACKEND_PATH_DELIMITER);
}

function normalizeBackendHost(value, fallback = '') {
  const normalized = String(value || '').trim();
  return normalized || fallback;
}

function stripIpv6Brackets(host) {
  const normalized = normalizeBackendHost(host);
  if (normalized.startsWith('[') && normalized.endsWith(']')) {
    return normalized.slice(1, -1).trim();
  }
  return normalized;
}

function normalizeBackendBindHost(value, fallback = DESKTOP_BACKEND_DEFAULT_HOST) {
  const rawHost = normalizeBackendHost(value, fallback);
  const host = stripIpv6Brackets(rawHost) || fallback;
  const lowerHost = host.toLowerCase();
  if (lowerHost === '*') {
    return '0.0.0.0';
  }
  if (lowerHost === '::') {
    return '::';
  }
  return host;
}

function hasOwnValue(object, key) {
  return Object.prototype.hasOwnProperty.call(object || {}, key);
}

function parseQuotedEnvValue(value, quote) {
  let result = '';
  for (let index = 1; index < value.length; index += 1) {
    const char = value[index];
    if (char === quote) {
      if (quote === '"') {
        return result.replace(/\\([nrt"\\$])/g, (_match, escaped) => {
          if (escaped === 'n') {
            return '\n';
          }
          if (escaped === 'r') {
            return '\r';
          }
          if (escaped === 't') {
            return '\t';
          }
          return escaped;
        });
      }
      return result.replace(/\\'/g, "'").replace(/\\\\/g, '\\');
    }
    result += char;
  }

  return value.trim();
}

function parseEnvScalarValue(rawValue) {
  const value = String(rawValue || '').trimStart();
  if (!value) {
    return '';
  }

  const quote = value[0];
  if (quote === '"' || quote === "'") {
    return parseQuotedEnvValue(value, quote);
  }

  for (let index = 0; index < value.length; index += 1) {
    if (value[index] === '#' && (index === 0 || /\s/.test(value[index - 1]))) {
      return value.slice(0, index).trim();
    }
  }

  return value.trim();
}

function expandEnvReferences(value, values = {}, sourceEnv = process.env) {
  return String(value || '').replace(
    /\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}/g,
    (_match, name, defaultValue) => {
      if (hasOwnValue(sourceEnv, name)) {
        return String(sourceEnv[name]);
      }
      if (hasOwnValue(values, name)) {
        return String(values[name]);
      }
      return defaultValue === undefined ? '' : defaultValue;
    }
  );
}

function readEnvFileValues(envFile, sourceEnv = process.env) {
  if (!envFile || !fs.existsSync(envFile)) {
    return {};
  }

  let content = '';
  try {
    content = fs.readFileSync(envFile, 'utf-8');
  } catch (_error) {
    return {};
  }

  const values = {};
  for (const line of content.split(/\r?\n/)) {
    const match = line.match(/^\uFEFF?\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$/);
    if (!match) {
      continue;
    }
    values[match[1]] = expandEnvReferences(
      parseEnvScalarValue(match[2]),
      values,
      sourceEnv
    );
  }

  return values;
}

function readEnvFileValue(envFile, key, sourceEnv = process.env) {
  const values = readEnvFileValues(envFile, sourceEnv);
  return hasOwnValue(values, key) ? values[key] : null;
}

function resolveBackendBindHost({
  envFile,
  sourceEnv = process.env,
  fallback = DESKTOP_BACKEND_DEFAULT_HOST,
} = {}) {
  const sourceHost = normalizeBackendHost(sourceEnv.WEBUI_HOST);
  if (sourceHost) {
    return normalizeBackendBindHost(sourceHost, fallback);
  }

  const envFileHost = normalizeBackendHost(readEnvFileValue(envFile, 'WEBUI_HOST', sourceEnv));
  return normalizeBackendBindHost(envFileHost || fallback, fallback);
}

function resolveDesktopConnectHost(bindHost) {
  const host = normalizeBackendBindHost(bindHost, DESKTOP_BACKEND_DEFAULT_HOST);
  const lowerHost = host.toLowerCase();
  if (lowerHost === '::') {
    return '::1';
  }
  if (PUBLIC_BIND_HOSTS.has(lowerHost)) {
    return DESKTOP_BACKEND_DEFAULT_HOST;
  }
  return host;
}

function formatUrlHost(host) {
  const normalized = normalizeBackendHost(host, DESKTOP_BACKEND_DEFAULT_HOST);
  if (normalized.startsWith('[') && normalized.endsWith(']')) {
    return normalized;
  }
  return normalized.includes(':') ? `[${normalized}]` : normalized;
}

function buildBackendUrl(host, port, pathname = '/') {
  const url = new URL(`http://${formatUrlHost(host)}:${port}/`);
  url.pathname = pathname;
  return url.toString();
}

function buildBackendArgs({ host, port }) {
  return [
    '--serve-only',
    '--host',
    normalizeBackendBindHost(host, DESKTOP_BACKEND_DEFAULT_HOST),
    '--port',
    String(port),
  ];
}

function rotateDesktopSessionToken() {
  desktopSessionToken = crypto.randomBytes(32).toString('hex');
  return desktopSessionToken;
}

function ensureDesktopSessionToken() {
  if (typeof desktopSessionToken !== 'string' || !desktopSessionToken.trim()) {
    return rotateDesktopSessionToken();
  }
  return desktopSessionToken;
}

function computeDesktopHealthProof(sessionToken, challenge) {
  if (typeof sessionToken !== 'string' || !sessionToken.trim()) {
    return '';
  }
  if (typeof challenge !== 'string' || !challenge.trim()) {
    return '';
  }
  return crypto
    .createHmac('sha256', sessionToken.trim())
    .update(`${DESKTOP_HEALTH_PROOF_PREFIX}${challenge.trim()}`)
    .digest('hex');
}

function verifyDesktopHealthProof(sessionToken, challenge, receivedProof) {
  const normalizedReceived = Array.isArray(receivedProof)
    ? String(receivedProof[0] || '').trim()
    : typeof receivedProof === 'string'
      ? receivedProof.trim()
      : '';
  if (!normalizedReceived) {
    return false;
  }
  const expectedProof = computeDesktopHealthProof(sessionToken, challenge);
  if (!expectedProof) {
    return false;
  }
  const receivedBuf = Buffer.from(normalizedReceived, 'utf-8');
  const expectedBuf = Buffer.from(expectedProof, 'utf-8');
  if (receivedBuf.length !== expectedBuf.length) {
    return false;
  }
  return crypto.timingSafeEqual(receivedBuf, expectedBuf);
}

function stripDesktopSessionCookieHeader(cookieHeader) {
  if (typeof cookieHeader !== 'string' || !cookieHeader) {
    return cookieHeader;
  }
  const filtered = cookieHeader
    .split(';')
    .map((part) => part.trim())
    .filter((part) => {
      if (!part) {
        return false;
      }
      const eqIdx = part.indexOf('=');
      const name = (eqIdx >= 0 ? part.slice(0, eqIdx) : part).trim();
      return name !== DESKTOP_SESSION_COOKIE_NAME;
    });
  return filtered.join('; ');
}

function attachDesktopSessionOriginGuard(targetWindow) {
  const sessionObj = targetWindow?.webContents?.session;
  const webRequest = sessionObj?.webRequest;
  if (!sessionObj || !webRequest || typeof webRequest.onBeforeSendHeaders !== 'function') {
    return false;
  }
  if (guardedDesktopSessions.has(sessionObj)) {
    return true;
  }
  guardedDesktopSessions.add(sessionObj);
  webRequest.onBeforeSendHeaders((details, callback) => {
    const headers = { ...(details?.requestHeaders || {}) };
    let requestOrigin = '';
    try {
      requestOrigin = new URL(details?.url || '').origin;
    } catch (_error) {
      requestOrigin = '';
    }
    let expectedOrigin = '';
    if (desktopBackendOrigin) {
      try {
        expectedOrigin = new URL(desktopBackendOrigin).origin;
      } catch (_error) {
        expectedOrigin = '';
      }
    }
    if (!expectedOrigin || requestOrigin !== expectedOrigin) {
      for (const headerName of Object.keys(headers)) {
        if (headerName.toLowerCase() !== 'cookie') {
          continue;
        }
        const stripped = stripDesktopSessionCookieHeader(headers[headerName]);
        if (stripped) {
          headers[headerName] = stripped;
        } else {
          delete headers[headerName];
        }
      }
    }
    callback({ requestHeaders: headers });
  });
  return true;
}

async function configureDesktopSessionCookie(
  targetWindow,
  targetUrl,
  { token = ensureDesktopSessionToken() } = {}
) {
  if (!targetWindow || (typeof targetWindow.isDestroyed === 'function' && targetWindow.isDestroyed())) {
    return false;
  }
  attachDesktopSessionOriginGuard(targetWindow);
  const cookiesApi = targetWindow.webContents?.session?.cookies;
  if (!cookiesApi || typeof cookiesApi.set !== 'function') {
    return false;
  }

  let parsedUrl;
  try {
    parsedUrl = new URL(targetUrl);
  } catch (_error) {
    throw new Error(`Invalid backend URL for desktop session cookie: ${targetUrl}`);
  }
  if (parsedUrl.protocol !== 'http:' && parsedUrl.protocol !== 'https:') {
    throw new Error(`Unsupported backend protocol for desktop session cookie: ${parsedUrl.protocol}`);
  }

  const originUrl = new URL('/', parsedUrl.origin).toString();
  await cookiesApi.set({
    url: originUrl,
    name: DESKTOP_SESSION_COOKIE_NAME,
    value: token,
    path: '/',
    secure: parsedUrl.protocol === 'https:',
    httpOnly: true,
    sameSite: 'strict',
  });
  return true;
}

function normalizeSafeExternalUrl(candidateUrl) {
  if (typeof candidateUrl !== 'string') {
    return null;
  }
  const trimmed = candidateUrl.trim();
  if (!trimmed) {
    return null;
  }
  try {
    const parsed = new URL(trimmed);
    if (!ALLOWED_EXTERNAL_PROTOCOLS.has(parsed.protocol) || !parsed.hostname) {
      return null;
    }
    return parsed.toString();
  } catch (_error) {
    return null;
  }
}

async function openSafeExternalUrl(candidateUrl) {
  const safeUrl = normalizeSafeExternalUrl(candidateUrl);
  if (!safeUrl) {
    logLine(`[security] blocked unsafe external URL: ${redactDiagnosticText(String(candidateUrl || ''))}`);
    return false;
  }
  try {
    await shell.openExternal(safeUrl);
    return true;
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    logLine(`[security] failed to open external URL: ${redactDiagnosticText(message)}`);
    return false;
  }
}

function isTrustedMainWindowNavigationUrl(
  candidateUrl,
  {
    backendOrigin = desktopBackendOrigin,
    loadingFilePath = path.join(__dirname, 'renderer', 'loading.html'),
  } = {}
) {
  if (typeof candidateUrl !== 'string' || !candidateUrl.trim()) {
    return false;
  }

  let parsed;
  try {
    parsed = new URL(candidateUrl.trim());
  } catch (_error) {
    return false;
  }

  if (parsed.protocol === 'file:') {
    if (!loadingFilePath) {
      return false;
    }
    try {
      const targetFilePath = path.resolve(fileURLToPath(parsed));
      const expectedLoadingPath = path.resolve(loadingFilePath);
      return isWindows
        ? targetFilePath.toLowerCase() === expectedLoadingPath.toLowerCase()
        : targetFilePath === expectedLoadingPath;
    } catch (_error) {
      return false;
    }
  }

  if ((parsed.protocol === 'http:' || parsed.protocol === 'https:') && backendOrigin) {
    try {
      const expectedOrigin = new URL(backendOrigin).origin;
      return parsed.origin === expectedOrigin;
    } catch (_error) {
      return false;
    }
  }

  return false;
}

function buildBackendEnvironment({
  envFile,
  dbPath,
  logDir,
  port = null,
  host = null,
  sessionToken = undefined,
  sourceEnv = process.env,
}) {
  const selectedPort = Number(port);
  const selectedHost = normalizeBackendBindHost(
    normalizeBackendHost(host) || resolveBackendBindHost({ envFile, sourceEnv }),
    DESKTOP_BACKEND_DEFAULT_HOST
  );
  const resolvedSessionToken =
    typeof sessionToken === 'string' && sessionToken.trim()
      ? sessionToken.trim()
      : ensureDesktopSessionToken();
  const env = {
    ...sourceEnv,
    DSA_DESKTOP_MODE: 'true',
    [DESKTOP_SESSION_ENV_VAR]: resolvedSessionToken,
    ENV_FILE: envFile,
    DATABASE_PATH: dbPath,
    LOG_DIR: logDir,
    PYTHONUTF8: '1',
    PYTHONIOENCODING: 'utf-8',
    WEBUI_HOST: selectedHost,
    WEBUI_ENABLED: 'false',
    BOT_ENABLED: 'false',
    DINGTALK_STREAM_ENABLED: 'false',
    FEISHU_STREAM_ENABLED: 'false',
  };
  delete env.GITHUB_ACTIONS;

  if (Number.isInteger(selectedPort) && selectedPort >= 1 && selectedPort <= 65535) {
    env.WEBUI_PORT = String(selectedPort);
  }

  if (isMac) {
    env.PATH = extendMacDesktopBackendPath(sourceEnv.PATH);
  }

  return env;
}

function sleep(ms) {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

function ensureDirectory(dirPath) {
  if (!fs.existsSync(dirPath)) {
    fs.mkdirSync(dirPath, { recursive: true });
  }
}

function initLogging() {
  try {
    const appDir = resolveAppDir();
    const candidateLogFile = path.join(appDir, 'logs', 'desktop.log');
    ensureDirectory(path.dirname(candidateLogFile));
    logFilePath = candidateLogFile;
  } catch (error) {
    // Keep file logging best-effort so EACCES on userData never prevents
    // BrowserWindow from opening to render the startup diagnostics error UI.
    logFilePath = null;
    console.error(`[logging] failed to initialize log directory: ${error instanceof Error ? error.message : String(error)}`);
  }

  logLine('Desktop app starting');
}

function logLine(message) {
  const timestamp = new Date().toISOString();
  const formatted = `[${timestamp}] ${message}`;
  const line = `${formatted}\n`;
  recentStartupLogs.push(formatted.slice(0, 1000));
  if (recentStartupLogs.length > MAX_RECENT_STARTUP_LOGS) {
    recentStartupLogs = recentStartupLogs.slice(-MAX_RECENT_STARTUP_LOGS);
  }
  try {
    if (logFilePath) {
      fs.appendFileSync(logFilePath, line, 'utf-8');
    }
  } catch (error) {
    console.error(error);
  }
  console.log(formatted);
}

function decodeBackendOutputRaw(data, decoder) {
  if (typeof data === 'string') {
    return data;
  }
  if (!Buffer.isBuffer(data)) {
    return String(data);
  }

  let decoded = decoder.decode(data, { stream: true });

  // Windows 控制台 / 子进程有时仍会吐出本地代码页字节，优先在明显乱码时回退到 GBK。
  if (isWindows && decoded.includes('\uFFFD')) {
    try {
      decoded = new TextDecoder('gbk', { fatal: false }).decode(data, { stream: true });
    } catch (_error) {
    }
  }

  return decoded;
}

function decodeBackendOutput(data, decoder) {
  return decodeBackendOutputRaw(data, decoder).trim();
}

function formatCommand(command, args = []) {
  return [command, ...args]
    .map((part) => {
      const value = String(part);
      return value.includes(' ') ? `"${value}"` : value;
    })
    .join(' ');
}

function resolvePythonPath() {
  return process.env.DSA_PYTHON || 'python';
}

function ensureEnvFile(envPath) {
  if (fs.existsSync(envPath)) {
    return;
  }

  const envExample = resolveEnvExamplePath();
  if (fs.existsSync(envExample)) {
    fs.copyFileSync(envExample, envPath);
    return;
  }

  fs.writeFileSync(envPath, '# Configure your API keys and stock list here.\n', 'utf-8');
}

function isLoopbackProbeHost(host) {
  return LOOPBACK_PROBE_HOSTS.has(stripIpv6Brackets(host).toLowerCase());
}

function extractReferencedSocketPorts(line) {
  const ports = new Set();
  const patterns = [
    /FastAPI (?:port is not available:|server failed to (?:bind|start:?)|server exited during startup:)\s*\S+:(\d{1,5})\b/gi,
    /\(\s*['"][^'"]*['"]\s*,\s*(\d{1,5})\s*[,)]/g,
    /(?:\b(?:\d{1,3}\.){3}\d{1,3}|\[[0-9a-fA-F:%]+\]|\blocalhost):(\d{1,5})\b/gi,
  ];
  for (const pattern of patterns) {
    let match = pattern.exec(line);
    while (match) {
      const parsed = Number(match[1]);
      if (Number.isInteger(parsed) && parsed > 0 && parsed <= 65535) {
        ports.add(parsed);
      }
      match = pattern.exec(line);
    }
  }
  return Array.from(ports);
}

function hasMismatchedReferencedPort(line, expectedPort) {
  if (!Number.isInteger(expectedPort) || expectedPort <= 0) {
    return false;
  }
  const referencedPorts = extractReferencedSocketPorts(line);
  return referencedPorts.length > 0 && !referencedPorts.includes(expectedPort);
}

function createBackendPortConflictTracker({ port = null } = {}) {
  const expectedPort = Number.isInteger(port) && port > 0 ? port : null;
  let sawGenericConflict = false;
  let terminalOutcome = null;
  const lineBuffers = { stdout: '', stderr: '' };

  const observeLine = (rawLine) => {
    const line = String(rawLine || '').trim();
    if (!line) {
      return;
    }
    const mismatchedPort = hasMismatchedReferencedPort(line, expectedPort);
    if (DESKTOP_BACKEND_TERMINAL_NON_CONFLICT_PATTERN.test(line)) {
      if (!mismatchedPort) {
        terminalOutcome = 'non_conflict';
      }
      return;
    }
    const hasNonConflictMarker = DESKTOP_BACKEND_NON_CONFLICT_BIND_PATTERN.test(line);
    if (hasNonConflictMarker) {
      if (
        !mismatchedPort &&
        (DESKTOP_BACKEND_EXPLICIT_PORT_CONFLICT_PATTERN.test(line) ||
          /error while attempting to bind on address/i.test(line))
      ) {
        terminalOutcome = 'non_conflict';
      }
      return;
    }
    if (mismatchedPort) {
      return;
    }
    if (DESKTOP_BACKEND_EXPLICIT_PORT_CONFLICT_PATTERN.test(line)) {
      terminalOutcome = 'conflict';
      return;
    }
    if (DESKTOP_BACKEND_PORT_CONFLICT_PATTERNS.some((pattern) => pattern.test(line))) {
      sawGenericConflict = true;
    }
  };

  const pushChunk = (chunkText, streamKey = 'stdout') => {
    if (!chunkText) {
      return;
    }
    const key = streamKey === 'stderr' ? 'stderr' : 'stdout';
    const combined = `${lineBuffers[key]}${chunkText}`;
    const parts = combined.split(/\r?\n/);
    lineBuffers[key] = parts.pop() ?? '';
    for (const part of parts) {
      observeLine(part);
    }
  };

  const flush = () => {
    for (const key of ['stdout', 'stderr']) {
      if (lineBuffers[key]) {
        const trailing = lineBuffers[key];
        lineBuffers[key] = '';
        observeLine(trailing);
      }
    }
  };

  const isPortUnavailable = () => {
    if (terminalOutcome === 'conflict') {
      return true;
    }
    if (terminalOutcome === 'non_conflict') {
      return false;
    }
    return sawGenericConflict;
  };

  return {
    observeLine,
    pushChunk,
    flush,
    isPortUnavailable,
  };
}

function hasBackendPortConflictOutput(text, { port = null } = {}) {
  if (!text) {
    return false;
  }
  const tracker = createBackendPortConflictTracker({ port });
  tracker.pushChunk(String(text), 'stdout');
  tracker.flush();
  return tracker.isPortUnavailable();
}

function resolvePortProbeHosts(bindHost) {
  const normalized = normalizeBackendBindHost(bindHost, DESKTOP_BACKEND_DEFAULT_HOST);
  const lowerHost = normalized.toLowerCase();
  if (lowerHost === '0.0.0.0' || lowerHost === '127.0.0.1') {
    return ['127.0.0.1'];
  }
  if (lowerHost === '::') {
    return ['::1', '127.0.0.1'];
  }
  if (lowerHost === 'localhost') {
    return ['127.0.0.1', '::1'];
  }
  return [stripIpv6Brackets(normalized) || DESKTOP_BACKEND_DEFAULT_HOST];
}

function isPortAcceptingConnection(port, probeHost, timeoutMs = DESKTOP_PORT_PROBE_TIMEOUT_MS) {
  if (typeof net.createConnection !== 'function') {
    return Promise.resolve(false);
  }
  const treatTimeoutAsBusy = isLoopbackProbeHost(probeHost);

  return new Promise((resolve) => {
    let settled = false;
    let socket = null;

    const finish = (busy) => {
      if (settled) {
        return;
      }
      settled = true;
      if (socket && typeof socket.destroy === 'function') {
        socket.destroy();
      }
      resolve(busy);
    };

    try {
      socket = net.createConnection({ port, host: probeHost });
    } catch (_error) {
      finish(false);
      return;
    }

    // Keep an error listener attached for the lifetime of the socket so
    // destroying it after connect/timeout never raises an unhandled error event.
    socket.on('error', (error) => {
      const code = error && typeof error.code === 'string' ? error.code : '';
      if (code === 'ECONNRESET') {
        finish(true);
        return;
      }
      if (code === 'ETIMEDOUT') {
        finish(treatTimeoutAsBusy);
        return;
      }
      finish(false);
    });
    if (typeof socket.setTimeout === 'function') {
      socket.setTimeout(timeoutMs);
    }
    socket.once('connect', () => finish(true));
    socket.once('timeout', () => finish(treatTimeoutAsBusy));
    socket.once('close', () => finish(false));
  });
}

function canBindPort(port, bindHost) {
  const listenHost = stripIpv6Brackets(bindHost) || DESKTOP_BACKEND_DEFAULT_HOST;
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    let settled = false;
    const finish = (available, fatalError = null) => {
      if (settled) {
        return;
      }
      settled = true;
      if (fatalError) {
        reject(fatalError);
        return;
      }
      resolve(available);
    };
    const buildFatalBindCheckError = (error) => {
      const code = error && typeof error.code === 'string' ? error.code : '';
      if (code && DESKTOP_FATAL_BIND_HOST_ERROR_CODES.has(code)) {
        const hostError = new Error(
          `Cannot bind backend host ${listenHost}: ${error.message || code}`
        );
        hostError.code = code;
        return hostError;
      }
      if (code && DESKTOP_FATAL_PORT_CHECK_ERROR_CODES.has(code)) {
        const resourceError = new Error(
          `Port availability check failed on ${listenHost}:${port}: ${error.message || code}`
        );
        resourceError.code = code;
        return resourceError;
      }
      return null;
    };
    server.once('error', (error) => {
      const fatalError = buildFatalBindCheckError(error);
      if (fatalError) {
        finish(false, fatalError);
        return;
      }
      finish(false);
    });
    server.once('listening', () => {
      server.close(() => finish(true));
    });
    try {
      server.listen(port, listenHost);
    } catch (error) {
      const fatalError = buildFatalBindCheckError(error);
      if (fatalError) {
        finish(false, fatalError);
        return;
      }
      finish(false);
    }
  });
}

async function findAvailablePort(
  startPort = 8000,
  endPort = 8100,
  host = DESKTOP_BACKEND_DEFAULT_HOST,
  { shouldAbort = null } = {}
) {
  const bindHost = normalizeBackendBindHost(host, DESKTOP_BACKEND_DEFAULT_HOST);
  const probeHosts = resolvePortProbeHosts(bindHost);
  const isAborted = () => typeof shouldAbort === 'function' && Boolean(shouldAbort());

  for (let port = startPort; port <= endPort; port += 1) {
    if (isAborted()) {
      return null;
    }
    let occupied = false;
    for (const probeHost of probeHosts) {
      if (isAborted()) {
        return null;
      }
      if (await isPortAcceptingConnection(port, probeHost)) {
        occupied = true;
        break;
      }
    }
    if (isAborted()) {
      return null;
    }
    if (occupied) {
      continue;
    }
    if (await canBindPort(port, bindHost)) {
      return port;
    }
  }

  if (isAborted()) {
    return null;
  }
  throw new Error('No available port');
}

function waitForHealth(
  url,
  timeoutMs = 60000,
  intervalMs = 250,
  requestTimeoutMs = 1500,
  shouldAbort = null,
  onProgress = null,
  { expectedSessionToken = '' } = {}
) {
  const start = Date.now();
  let attempts = 0;

  return new Promise((resolve, reject) => {
    let settled = false;
    let retryTimer = null;
    let activeRequest = null;

    const emitProgress = (payload) => {
      if (typeof onProgress !== 'function') {
        return;
      }
      try {
        onProgress(payload);
      } catch (_error) {
      }
    };

    const finish = (error, result) => {
      if (settled) {
        return;
      }
      settled = true;

      if (retryTimer) {
        clearTimeout(retryTimer);
        retryTimer = null;
      }

      if (activeRequest && !activeRequest.destroyed) {
        activeRequest.destroy();
      }

      if (error) {
        emitProgress({
          type: 'final_error',
          elapsedMs: Date.now() - start,
          attempts,
          message: error.message,
        });
      }

      if (error) {
        reject(error);
      } else {
        resolve(result);
      }
    };

    const scheduleNext = () => {
      if (settled) {
        return;
      }
      retryTimer = setTimeout(attempt, intervalMs);
    };

    const attempt = () => {
      if (settled) {
        return;
      }

      if (typeof shouldAbort === 'function') {
        const abortReason = shouldAbort();
        if (abortReason) {
          emitProgress({
            type: 'aborted',
            elapsedMs: Date.now() - start,
            attempts,
            reason: abortReason,
          });
          finish(new Error(`Health check aborted: ${abortReason}`));
          return;
        }
      }

      const elapsedMs = Date.now() - start;
      if (elapsedMs > timeoutMs) {
        emitProgress({
          type: 'total_timeout',
          elapsedMs,
          attempts,
          timeoutMs,
        });
        finish(new Error(`Health check timeout after ${elapsedMs}ms`));
        return;
      }

      attempts += 1;
      emitProgress({
        type: 'probe_start',
        elapsedMs,
        attempts,
      });

      const challenge = expectedSessionToken
        ? crypto.randomBytes(16).toString('hex')
        : '';
      const onResponse = (res) => {
        if (settled) {
          return;
        }

        res.resume();
        if (res.statusCode === 200) {
          if (expectedSessionToken) {
            const proofHeader = res.headers?.[DESKTOP_HEALTH_PROOF_HEADER]
              ?? res.headers?.['X-DSA-Desktop-Health-Proof'];
            if (!verifyDesktopHealthProof(expectedSessionToken, challenge, proofHeader)) {
              emitProgress({
                type: 'probe_identity_mismatch',
                elapsedMs: Date.now() - start,
                attempts,
                statusCode: res.statusCode,
              });
              scheduleNext();
              return;
            }
          }
          const readyElapsedMs = Date.now() - start;
          emitProgress({
            type: 'ready',
            elapsedMs: readyElapsedMs,
            attempts,
          });
          finish(null, { elapsedMs: readyElapsedMs, attempts });
          return;
        }

        emitProgress({
          type: 'probe_status',
          elapsedMs: Date.now() - start,
          attempts,
          statusCode: res.statusCode,
        });
        scheduleNext();
      };

      activeRequest = expectedSessionToken
        ? http.get(
          url,
          { headers: { [DESKTOP_HEALTH_CHALLENGE_HEADER]: challenge } },
          onResponse
        )
        : http.get(url, onResponse);

      activeRequest.setTimeout(requestTimeoutMs, () => {
        emitProgress({
          type: 'probe_timeout',
          elapsedMs: Date.now() - start,
          attempts,
          requestTimeoutMs,
        });
        activeRequest.destroy(new Error(`Health probe request timeout after ${requestTimeoutMs}ms`));
      });

      activeRequest.on('error', (error) => {
        if (settled) {
          return;
        }

        emitProgress({
          type: 'probe_error',
          elapsedMs: Date.now() - start,
          attempts,
          errorCode: error.code || 'unknown',
          errorMessage: error.message,
        });
        scheduleNext();
      });
    };

    attempt();
  });
}

function startBackend({ port, envFile, dbPath, logDir, host = null, sessionToken = undefined }) {
  const backendPath = resolveBackendPath();
  backendStartError = null;
  isQuittingAfterBackendStop = false;
  const launchStartedAt = Date.now();
  const bindHost = normalizeBackendBindHost(
    normalizeBackendHost(host) || resolveBackendBindHost({ envFile }),
    DESKTOP_BACKEND_DEFAULT_HOST
  );
  const launchSessionToken =
    typeof sessionToken === 'string' && sessionToken.trim()
      ? sessionToken.trim()
      : rotateDesktopSessionToken();
  desktopSessionToken = launchSessionToken;

  const env = buildBackendEnvironment({
    envFile,
    dbPath,
    logDir,
    port,
    host: bindHost,
    sessionToken: launchSessionToken,
  });

  const args = buildBackendArgs({ host: bindHost, port });
  let launchMode = '';
  let launchCommand = '';
  let launchCwd = '';

  if (backendPath) {
    if (!fs.existsSync(backendPath)) {
      throw new Error(`Backend executable not found: ${backendPath}`);
    }
    launchMode = 'packaged';
    launchCommand = formatCommand(backendPath, args);
    launchCwd = path.dirname(backendPath);
    backendProcess = spawn(backendPath, args, {
      env,
      cwd: launchCwd,
      stdio: 'pipe',
      windowsHide: true,
    });
  } else {
    const pythonPath = resolvePythonPath();
    const scriptPath = path.join(appRootDev, 'main.py');
    const pythonArgs = ['-X', 'utf8', scriptPath, ...args];
    launchMode = 'development';
    launchCommand = formatCommand(pythonPath, pythonArgs);
    launchCwd = appRootDev;
    backendProcess = spawn(pythonPath, pythonArgs, {
      env,
      cwd: launchCwd,
      stdio: 'pipe',
      windowsHide: true,
    });
  }

  const portConflictTracker = createBackendPortConflictTracker({ port: Number(port) });
  let stdoutDecoder = null;
  let stderrDecoder = null;

  let outputDrained = !backendProcess;
  let resolveOutputDrain = null;
  const outputDrainPromise = new Promise((resolve) => {
    if (outputDrained) {
      resolve();
      return;
    }
    resolveOutputDrain = resolve;
  });
  const flushRemainingDecoders = () => {
    if (stdoutDecoder) {
      const tail = stdoutDecoder.decode();
      if (tail) {
        portConflictTracker.pushChunk(tail, 'stdout');
      }
    }
    if (stderrDecoder) {
      const tail = stderrDecoder.decode();
      if (tail) {
        portConflictTracker.pushChunk(tail, 'stderr');
      }
    }
    portConflictTracker.flush();
  };
  const markOutputDrained = () => {
    flushRemainingDecoders();
    if (outputDrained) {
      return;
    }
    outputDrained = true;
    if (resolveOutputDrain) {
      resolveOutputDrain();
    }
  };
  const waitForOutputDrain = (timeoutMs = 200) => {
    if (outputDrained) {
      return Promise.resolve();
    }
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        portConflictTracker.flush();
        resolve();
      }, timeoutMs);
      outputDrainPromise.then(() => {
        clearTimeout(timer);
        resolve();
      });
    });
  };

  if (backendProcess) {
    let firstStdoutLogged = false;
    let firstStderrLogged = false;
    stdoutDecoder = new TextDecoder('utf-8', { fatal: false });
    stderrDecoder = new TextDecoder('utf-8', { fatal: false });

    backendProcess.once('spawn', () => {
      logLine(`[backend] spawned pid=${backendProcess.pid} in ${Date.now() - launchStartedAt}ms`);
    });
    backendProcess.on('error', (error) => {
      backendStartError = error;
      logLine(`[backend] failed to start: ${error.message}`);
      markOutputDrained();
    });
    backendProcess.stdout.on('data', (data) => {
      if (!firstStdoutLogged) {
        firstStdoutLogged = true;
        logLine(`[backend] first stdout after ${Date.now() - launchStartedAt}ms`);
      }
      const rawDecoded = decodeBackendOutputRaw(data, stdoutDecoder);
      portConflictTracker.pushChunk(rawDecoded, 'stdout');
      logLine(`[backend] ${rawDecoded.trim()}`);
    });
    backendProcess.stderr.on('data', (data) => {
      if (!firstStderrLogged) {
        firstStderrLogged = true;
        logLine(`[backend] first stderr after ${Date.now() - launchStartedAt}ms`);
      }
      const rawDecoded = decodeBackendOutputRaw(data, stderrDecoder);
      portConflictTracker.pushChunk(rawDecoded, 'stderr');
      logLine(`[backend] ${rawDecoded.trim()}`);
    });
    backendProcess.on('exit', (code, signal) => {
      logLine(`[backend] exited with code ${code}, signal ${signal || 'none'}`);
    });
    if (typeof backendProcess.once === 'function') {
      backendProcess.once('close', markOutputDrained);
    } else {
      markOutputDrained();
    }
  }

  return {
    mode: launchMode,
    command: launchCommand,
    cwd: launchCwd,
    sessionToken: launchSessionToken,
    isPortUnavailable: () => portConflictTracker.isPortUnavailable(),
    waitForOutputDrain,
  };
}

function waitForBackendExit(processRef, timeoutMs = 5000) {
  if (!processRef || processRef.exitCode !== null || processRef.signalCode) {
    return Promise.resolve(true);
  }

  return new Promise((resolve) => {
    let settled = false;
    let timer = null;
    let onExit = null;

    const done = (exited) => {
      if (settled) {
        return;
      }
      settled = true;
      clearTimeout(timer);
      if (onExit) {
        processRef.removeListener('exit', onExit);
      }
      resolve(exited || processRef.exitCode !== null || Boolean(processRef.signalCode));
    };

    onExit = () => done(true);

    timer = setTimeout(() => {
      done(false);
    }, timeoutMs);

    processRef.once('exit', onExit);
  });
}

function __setBackendProcessForTest(processRef = null) {
  backendProcess = processRef;
}

function clearBackendProcessIfCurrent(processRef) {
  if (backendProcess === processRef) {
    backendProcess = null;
  }
}

function stopBackend({ timeoutMs = 10000, sigkillAfterMs = 3000 } = {}) {
  if (!backendProcess) {
    return Promise.resolve(true);
  }
  const processToStop = backendProcess;
  if (processToStop.exitCode !== null || processToStop.signalCode) {
    clearBackendProcessIfCurrent(processToStop);
    return Promise.resolve(true);
  }

  let sigkillTimer = null;
  const clearSigkillTimer = () => {
    if (sigkillTimer !== null) {
      clearTimeout(sigkillTimer);
      sigkillTimer = null;
    }
  };

  const waitAndClear = () => waitForBackendExit(processToStop, timeoutMs)
    .then((exited) => {
      clearSigkillTimer();
      if (!exited) {
        return false;
      }
      clearBackendProcessIfCurrent(processToStop);
      return true;
    });

  if (isWindows) {
    spawn('taskkill', ['/PID', String(processToStop.pid), '/T', '/F'], { windowsHide: true }).on('error', () => {
    });
    return waitAndClear();
  }

  try {
    processToStop.kill('SIGTERM');
  } catch (_error) {
  }
  // Note: child.kill('SIGTERM') immediately sets child.killed = true in Node.js even while
  // the child is still running, so only exitCode / signalCode indicates actual termination.
  sigkillTimer = setTimeout(() => {
    sigkillTimer = null;
    if (processToStop.exitCode !== null || processToStop.signalCode) {
      return;
    }
    try {
      processToStop.kill('SIGKILL');
    } catch (_error) {
    }
  }, sigkillAfterMs);
  if (sigkillTimer && typeof sigkillTimer.unref === 'function') {
    sigkillTimer.unref();
  }

  return waitAndClear();
}

function resolveDesktopVersion() {
  return String(app.getVersion() || '').trim();
}

function buildMainPageUrl(port, timestamp = Date.now(), host = DESKTOP_BACKEND_DEFAULT_HOST) {
  const url = new URL(buildBackendUrl(host, port, '/'));
  url.searchParams.set('desktop_version', resolveDesktopVersion() || 'unknown');
  url.searchParams.set('cache_bust', String(timestamp));
  return url.toString();
}

function buildDesktopShareImageUrl(pageUrl, recordId, expectedBackendOrigin = '') {
  if (!Number.isSafeInteger(recordId) || recordId <= 0) {
    throw new Error('Invalid share image record ID');
  }

  let page;
  try {
    page = new URL(pageUrl);
  } catch (_error) {
    throw new Error('Desktop backend URL is unavailable');
  }

  let expectedOrigin = page.origin;
  if (expectedBackendOrigin) {
    try {
      expectedOrigin = new URL(expectedBackendOrigin).origin;
    } catch (_error) {
      throw new Error('Desktop backend origin is invalid');
    }
  }
  if (page.protocol !== 'http:' || !page.port || page.origin !== expectedOrigin) {
    throw new Error('Desktop share images require the configured backend origin');
  }

  return new URL(
    `/api/v1/history/${recordId}/share-image-html`,
    page.origin
  ).toString();
}

async function renderDesktopShareImage(
  recordId,
  {
    sourceWindow = mainWindow,
    BrowserWindowClass = BrowserWindow,
    backendOrigin = '',
  } = {}
) {
  if (!sourceWindow || sourceWindow.isDestroyed() || !sourceWindow.webContents) {
    throw new Error('Desktop window is unavailable');
  }

  const targetUrl = buildDesktopShareImageUrl(
    sourceWindow.webContents.getURL(),
    recordId,
    backendOrigin
  );
  let renderWindow = null;
  try {
    renderWindow = new BrowserWindowClass({
      show: false,
      width: DESKTOP_SHARE_IMAGE_WIDTH,
      height: DESKTOP_SHARE_IMAGE_INITIAL_HEIGHT,
      ...(isMac ? { enableLargerThanScreen: true } : {}),
      useContentSize: true,
      backgroundColor: '#eef4fd',
      webPreferences: {
        nodeIntegration: false,
        contextIsolation: true,
        sandbox: true,
        backgroundThrottling: false,
      },
    });
    renderWindow.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
    const blockUntrustedShareNavigation = (event, navigationUrl) => {
      if (navigationUrl !== targetUrl) {
        event.preventDefault();
      }
    };
    renderWindow.webContents.on('will-navigate', blockUntrustedShareNavigation);
    renderWindow.webContents.on('will-redirect', blockUntrustedShareNavigation);

    await configureDesktopSessionCookie(renderWindow, targetUrl);
    await renderWindow.loadURL(targetUrl);
    const pageMetrics = await renderWindow.webContents.executeJavaScript(`({
      contentType: document.contentType,
      width: Math.ceil(Math.max(document.documentElement.scrollWidth, document.body.scrollWidth)),
      height: Math.ceil(Math.max(document.documentElement.scrollHeight, document.body.scrollHeight))
    })`);
    if (!pageMetrics || pageMetrics.contentType !== 'text/html') {
      throw new Error('Desktop share image source did not return HTML');
    }
    if (
      !Number.isFinite(pageMetrics.width)
      || pageMetrics.width !== DESKTOP_SHARE_IMAGE_WIDTH
      || !Number.isFinite(pageMetrics.height)
      || pageMetrics.height < 1
      || pageMetrics.height > DESKTOP_SHARE_IMAGE_MAX_HEIGHT
    ) {
      throw new Error(`Desktop share image has invalid dimensions: ${pageMetrics.width}x${pageMetrics.height}`);
    }

    renderWindow.setContentSize(DESKTOP_SHARE_IMAGE_WIDTH, pageMetrics.height);
    await renderWindow.webContents.executeJavaScript(
      'new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))'
    );
    const image = await renderWindow.webContents.capturePage({
      x: 0,
      y: 0,
      width: DESKTOP_SHARE_IMAGE_WIDTH,
      height: pageMetrics.height,
    });
    if (!image || image.isEmpty()) {
      throw new Error('Desktop share image capture returned an empty image');
    }

    const png = image.toPNG();
    return png.buffer.slice(png.byteOffset, png.byteOffset + png.byteLength);
  } finally {
    if (renderWindow && !renderWindow.isDestroyed()) {
      renderWindow.destroy();
    }
  }
}

function isWindowsNsisInstalledApp() {
  if (!isWindows || !app.isPackaged) {
    return false;
  }

  const appDir = path.dirname(app.getPath('exe'));
  return fs.existsSync(path.join(appDir, 'Uninstall Daily Stock Analysis.exe'));
}

function getElectronAutoUpdater() {
  if (electronAutoUpdater !== undefined) {
    return electronAutoUpdater;
  }

  if (!isWindowsNsisInstalledApp()) {
    electronAutoUpdater = null;
    return electronAutoUpdater;
  }

  try {
    electronAutoUpdater = require('electron-updater').autoUpdater;
  } catch (error) {
    electronAutoUpdater = null;
    logLine(`[update] electron-updater unavailable: ${error instanceof Error ? error.message : String(error)}`);
  }

  return electronAutoUpdater;
}

function canUseElectronAutoUpdater() {
  return Boolean(getElectronAutoUpdater());
}

function resolveReleasePageUrlForVersion(version) {
  const normalizedVersion = normalizeVersionString(version);
  if (!normalizedVersion) {
    return RELEASES_PAGE_URL;
  }
  return `${RELEASES_PAGE_URL}/tag/v${normalizedVersion}`;
}

function resolveUpdaterLatestVersion(updateInfo = {}) {
  return normalizeVersionString(updateInfo.version || updateInfo.tag || updateInfo.releaseName);
}

function buildElectronUpdaterState(status, updateInfo = {}, extraState = {}) {
  const latestVersion = normalizeVersionString(extraState.latestVersion || resolveUpdaterLatestVersion(updateInfo));
  return buildUpdateState({
    status,
    updateMode: UPDATE_MODE.AUTO,
    currentVersion: resolveDesktopVersion(),
    latestVersion,
    releaseUrl: resolveReleasePageUrlForVersion(latestVersion),
    publishedAt: typeof updateInfo.releaseDate === 'string' ? updateInfo.releaseDate : '',
    releaseName: typeof updateInfo.releaseName === 'string' ? updateInfo.releaseName : '',
    tagName: latestVersion ? `v${latestVersion}` : '',
    ...extraState,
  });
}

function sanitizeReleaseUrl(candidateUrl) {
  if (typeof candidateUrl !== 'string' || !candidateUrl.trim()) {
    return RELEASES_PAGE_URL;
  }

  try {
    const parsed = new URL(candidateUrl.trim());
    const allowedReleasePathPrefix = `/${GITHUB_OWNER}/${GITHUB_REPO}/releases`;
    const isGithubHost = parsed.origin === 'https://github.com';
    const isRepositoryReleasePath =
      parsed.pathname === allowedReleasePathPrefix ||
      parsed.pathname.startsWith(`${allowedReleasePathPrefix}/`);
    return isGithubHost && isRepositoryReleasePath ? parsed.toString() : RELEASES_PAGE_URL;
  } catch (_error) {
    return RELEASES_PAGE_URL;
  }
}

function broadcastDesktopUpdateState() {
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  mainWindow.webContents.send('desktop:update-state', desktopUpdateState);
}

function setDesktopUpdateState(nextState) {
  desktopUpdateState = buildUpdateState({
    currentVersion: resolveDesktopVersion(),
    ...nextState,
  });
  broadcastDesktopUpdateState();
  return desktopUpdateState;
}

function desktopText(zh, en) {
  return app.getLocale().toLowerCase().startsWith('zh') ? zh : en;
}

async function maybePromptDesktopUpdate(state, { manual = false } = {}) {
  if (!state || state.status !== UPDATE_STATUS.UPDATE_AVAILABLE) {
    return;
  }
  if (state.updateMode === UPDATE_MODE.AUTO) {
    return;
  }
  if (!state.latestVersion || (!manual && state.latestVersion === lastNotifiedUpdateVersion)) {
    return;
  }
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }

  lastNotifiedUpdateVersion = state.latestVersion;
  const currentVersion = state.currentVersion || resolveDesktopVersion() || '当前版本';
  const result = await dialog.showMessageBox(mainWindow, {
    type: 'info',
    buttons: [desktopText('稍后', 'Later'), desktopText('前往下载', 'Download')],
    defaultId: 1,
    cancelId: 0,
    title: desktopText('发现新版本', 'Update Available'),
    message: desktopText(`检测到桌面端新版本 ${state.latestVersion}`, `DSA ${state.latestVersion} is available`),
    detail: desktopText(
      `当前版本 ${currentVersion}。点击“前往下载”将在浏览器中打开 GitHub 发布页，需手动安装。`,
      `Current version: ${currentVersion}. Download opens GitHub Releases for manual installation.`
    ),
    noLink: true,
  });

  if (result.response === 1) {
    const url = sanitizeReleaseUrl(state.releaseUrl);
    if (!await openSafeExternalUrl(url)) {
      dialog.showErrorBox(desktopText('请手动打开下载页', 'Open the download page manually'), url);
    }
  }
}

async function installDownloadedUpdate() {
  const updater = getElectronAutoUpdater();
  if (!updater) {
    throw new Error('当前运行模式不支持自动安装更新。');
  }
  if (desktopUpdateState?.status !== UPDATE_STATUS.UPDATE_DOWNLOADED) {
    throw new Error('更新尚未下载完成，无法自动安装。');
  }

  setDesktopUpdateState({
    status: UPDATE_STATUS.INSTALLING,
    updateMode: UPDATE_MODE.AUTO,
    latestVersion: desktopUpdateState?.latestVersion || '',
    releaseUrl: desktopUpdateState?.releaseUrl || RELEASES_PAGE_URL,
    message: '正在重启并安装更新...',
  });
  let backupRoot = null;
  try {
    logLine('[update] stop backend and backup runtime data before install');
    const stopped = await stopBackend();
    const stillRunning = Boolean(
      backendProcess && backendProcess.exitCode === null && !backendProcess.signalCode
    );
    if (!stopped || stillRunning) {
      const stopErr = new Error('后端服务未能在超时内停止，已取消自动更新以避免在写入状态下备份数据库。');
      setDesktopUpdateState({
        status: UPDATE_STATUS.ERROR,
        updateMode: UPDATE_MODE.AUTO,
        currentVersion: resolveDesktopVersion(),
        latestVersion: desktopUpdateState?.latestVersion || '',
        releaseUrl: desktopUpdateState?.releaseUrl || RELEASES_PAGE_URL,
        checkedAt: new Date().toISOString(),
        message: `更新安装准备失败：${stopErr.message}`,
      });
      throw stopErr;
    }
    backupRoot = resolveUpdateBackupRoot();
    cleanupUpdateBackupRoot();

    for (let attempt = 1; attempt <= 3; attempt += 1) {
      try {
        backupPackagedRuntimeState();
        break;
      } catch (error) {
        if (attempt === 3) {
          setDesktopUpdateState({
            status: UPDATE_STATUS.ERROR,
            updateMode: UPDATE_MODE.AUTO,
            currentVersion: resolveDesktopVersion(),
            latestVersion: desktopUpdateState?.latestVersion || '',
            releaseUrl: desktopUpdateState?.releaseUrl || RELEASES_PAGE_URL,
            checkedAt: new Date().toISOString(),
            message: `更新安装准备失败：${error instanceof Error ? error.message : String(error)}`,
          });
          throw error;
        }

        await sleep(300 * attempt);
      }
    }

    logLine('[update] silent quit and install requested');
    updater.quitAndInstall(true, true);
    return true;
  } catch (error) {
    if (backupRoot) {
      cleanupUpdateBackupRoot();
    }
    logLine(`[update] install downloaded update failed: ${error instanceof Error ? error.message : String(error)}`);
    throw error;
  }
}

async function maybePromptInstallDownloadedUpdate(state, { manual = false } = {}) {
  if (!state || state.status !== UPDATE_STATUS.UPDATE_DOWNLOADED || state.updateMode !== UPDATE_MODE.AUTO) {
    return;
  }
  if (!state.latestVersion || (!manual && state.latestVersion === lastPromptedInstallVersion)) {
    return;
  }
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }

  lastPromptedInstallVersion = state.latestVersion;
  const result = await dialog.showMessageBox(mainWindow, {
    type: 'info',
    buttons: [desktopText('稍后', 'Later'), desktopText('立即重启安装', 'Restart and Install')],
    defaultId: 1,
    cancelId: 0,
    title: desktopText('更新已下载', 'Update Downloaded'),
    message: desktopText(`桌面端新版本 ${state.latestVersion} 已下载`, `DSA ${state.latestVersion} has been downloaded`),
    detail: desktopText('重启应用后会自动完成安装。未保存的设置草稿请先保存。', 'Save your changes before restarting to install the update.'),
    noLink: true,
  });

  if (result.response === 1) {
    try {
      await installDownloadedUpdate();
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      logLine(`[update] auto install prompt failed: ${message}`);
      setDesktopUpdateState({
        status: UPDATE_STATUS.ERROR,
        updateMode: UPDATE_MODE.AUTO,
        currentVersion: resolveDesktopVersion(),
        latestVersion: state.latestVersion || desktopUpdateState?.latestVersion || '',
        releaseUrl: state.releaseUrl || desktopUpdateState?.releaseUrl || RELEASES_PAGE_URL,
        checkedAt: new Date().toISOString(),
        message: `更新安装失败：${message}。可先保存草稿并前往下载页，或稍后重试。`,
      });
    }
  }
}

function configureElectronAutoUpdater() {
  const updater = getElectronAutoUpdater();
  if (!updater || electronAutoUpdaterConfigured) {
    return updater;
  }

  updater.autoDownload = true;
  updater.autoInstallOnAppQuit = false;
  if (isWindows && app.isPackaged) {
    const installDirectory = path.dirname(app.getPath('exe'));
    if (installDirectory) {
      updater.installDirectory = installDirectory;
      logLine(`[update] auto updater install directory set to ${updater.installDirectory}`);
    }
  }

  updater.on('checking-for-update', () => {
    setDesktopUpdateState({
      status: UPDATE_STATUS.CHECKING,
      updateMode: UPDATE_MODE.AUTO,
      currentVersion: resolveDesktopVersion(),
      message: '正在检查桌面端更新...',
    });
  });

  updater.on('update-available', (info = {}) => {
    const latestVersion = resolveUpdaterLatestVersion(info) || '最新版本';
    const nextState = buildElectronUpdaterState(UPDATE_STATUS.UPDATE_AVAILABLE, info, {
      message: `发现新版本 ${latestVersion}，正在后台下载更新...`,
    });
    setDesktopUpdateState(nextState);
    logLine(`[update] auto update available latest=${nextState.latestVersion || 'unknown'}`);
  });

  updater.on('update-not-available', (info = {}) => {
    const nextState = buildElectronUpdaterState(UPDATE_STATUS.UP_TO_DATE, info, {
      message: '当前桌面端已是最新版本。',
    });
    setDesktopUpdateState(nextState);
    logLine(`[update] auto update not available current=${nextState.currentVersion || 'unknown'}`);
  });

  updater.on('download-progress', (progress = {}) => {
    const percent = normalizeDownloadPercent(progress.percent);
    const nextState = setDesktopUpdateState({
      status: UPDATE_STATUS.DOWNLOADING,
      updateMode: UPDATE_MODE.AUTO,
      latestVersion: desktopUpdateState?.latestVersion || '',
      releaseUrl: desktopUpdateState?.releaseUrl || RELEASES_PAGE_URL,
      downloadPercent: percent,
      downloadedBytes: progress.transferred,
      totalBytes: progress.total,
      message:
        percent === null
          ? '正在下载桌面端更新...'
          : `正在下载桌面端更新（${percent.toFixed(percent % 1 === 0 ? 0 : 1)}%）...`,
    });
    logLine(`[update] download progress percent=${nextState.downloadPercent ?? 'unknown'}`);
  });

  updater.on('update-downloaded', (info = {}) => {
    const latestVersion = resolveUpdaterLatestVersion(info) || desktopUpdateState?.latestVersion || '';
    const nextState = buildElectronUpdaterState(UPDATE_STATUS.UPDATE_DOWNLOADED, info, {
      latestVersion,
      downloadPercent: 100,
      message: latestVersion
        ? `新版本 ${latestVersion} 已下载，可重启应用完成安装。`
        : '新版本已下载，可重启应用完成安装。',
    });
    setDesktopUpdateState(nextState);
    logLine(`[update] downloaded latest=${nextState.latestVersion || 'unknown'}`);
    void maybePromptInstallDownloadedUpdate(nextState);
  });

  updater.on('error', (error) => {
    const message = error instanceof Error ? error.message : String(error);
    logLine(`[update] auto updater failed: ${message}`);
    setDesktopUpdateState({
      status: UPDATE_STATUS.ERROR,
      updateMode: UPDATE_MODE.AUTO,
      currentVersion: resolveDesktopVersion(),
      latestVersion: desktopUpdateState?.latestVersion || '',
      releaseUrl: desktopUpdateState?.releaseUrl || RELEASES_PAGE_URL,
      checkedAt: new Date().toISOString(),
      message: `自动更新失败：${message}`,
    });
  });

  electronAutoUpdaterConfigured = true;
  return updater;
}

async function performElectronUpdaterCheck({ manual = false } = {}) {
  const updater = configureElectronAutoUpdater();
  if (!updater) {
    throw new Error('当前平台不支持自动安装更新。');
  }
  if (electronUpdateCheckInFlight) {
    return desktopUpdateState;
  }

  electronUpdateCheckInFlight = true;
  setDesktopUpdateState({
    status: UPDATE_STATUS.CHECKING,
    updateMode: UPDATE_MODE.AUTO,
    currentVersion: resolveDesktopVersion(),
    message: manual ? '正在检查桌面端更新...' : '正在后台检查桌面端更新...',
  });

  try {
    await updater.checkForUpdates();
    return desktopUpdateState;
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    logLine(`[update] auto updater check failed: ${message}`);
    const nextState = setDesktopUpdateState({
      status: manual ? UPDATE_STATUS.ERROR : UPDATE_STATUS.IDLE,
      updateMode: UPDATE_MODE.AUTO,
      currentVersion: resolveDesktopVersion(),
      checkedAt: new Date().toISOString(),
      message: manual ? `检查更新失败：${message}` : '',
    });
    return nextState;
  } finally {
    electronUpdateCheckInFlight = false;
  }
}

async function performDesktopUpdateCheck({ manual = false, notify = false } = {}) {
  // Keep a pending download or installation intact across all manual entry points.
  if (manual && desktopUpdateState.updateMode === UPDATE_MODE.AUTO && [
    UPDATE_STATUS.UPDATE_AVAILABLE,
    UPDATE_STATUS.DOWNLOADING,
    UPDATE_STATUS.UPDATE_DOWNLOADED,
    UPDATE_STATUS.INSTALLING,
  ].includes(desktopUpdateState.status)) {
    return desktopUpdateState;
  }
  if (canUseElectronAutoUpdater()) {
    return performElectronUpdaterCheck({ manual, notify });
  }

  if (desktopUpdateCheckInFlight) {
    return desktopUpdateState;
  }

  desktopUpdateCheckInFlight = true;
  const currentVersion = resolveDesktopVersion();
  setDesktopUpdateState({
    status: UPDATE_STATUS.CHECKING,
    currentVersion,
    message: manual ? '正在检查桌面端更新...' : '正在后台检查桌面端更新...',
  });

  try {
    const nextState = await desktopUpdateChecker({ currentVersion });
    const resolvedState = setDesktopUpdateState(nextState);
    logLine(
      `[update] status=${resolvedState.status} current=${resolvedState.currentVersion || 'unknown'} latest=${resolvedState.latestVersion || 'unknown'}`
    );
    if (notify) {
      await maybePromptDesktopUpdate(resolvedState);
    }
    return resolvedState;
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    logLine(`[update] check failed: ${message}`);

    if (manual) {
      return setDesktopUpdateState({
        status: UPDATE_STATUS.ERROR,
        currentVersion,
        checkedAt: new Date().toISOString(),
        message: `检查更新失败：${message}`,
      });
    }

    return setDesktopUpdateState({
      status: UPDATE_STATUS.IDLE,
      currentVersion,
      checkedAt: new Date().toISOString(),
      message: '',
    });
  } finally {
    desktopUpdateCheckInFlight = false;
  }
}

function resolveLogsDirPath() {
  if (logFilePath) {
    return path.dirname(logFilePath);
  }
  return path.join(resolveAppDir(), 'logs');
}

function buildStartupState(overrides = {}) {
  const resolvedLogDir = resolveLogsDirPath();
  const resolvedLogFile = logFilePath || path.join(resolvedLogDir, 'desktop.log');
  return {
    stage: STARTUP_STAGE.INITIALIZING,
    failedStage: null,
    error: null,
    elapsedMs: 0,
    attempts: 0,
    port: null,
    host: null,
    platform: process.platform,
    arch: process.arch,
    version: resolveDesktopVersion(),
    ...(desktopStartupState || {}),
    logDir: overrides.logDir || resolvedLogDir,
    logFilePath: overrides.logFilePath || resolvedLogFile,
    ...overrides,
  };
}

function broadcastDesktopStartupState(state) {
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  try {
    mainWindow.webContents.send('desktop:startup-state', state);
  } catch (error) {
    console.error(error);
  }
}

function setDesktopStartupState(overrides = {}) {
  desktopStartupState = buildStartupState(overrides);
  broadcastDesktopStartupState(desktopStartupState);
  return desktopStartupState;
}

function redactDiagnosticText(text) {
  if (typeof text !== 'string' || !text) {
    return '';
  }
  const sensitiveKeyPattern = '[A-Z0-9_]*(?:API_KEY|API_KEYS|SECRET|TOKEN|PASSWORD|PASSWD|WEBHOOK_URL|AUTH_HEADER|PRIVATE_KEY|ACCESS_KEY)[A-Z0-9_]*';
  const quotedKeyValRe = new RegExp(
    `(["']?)(\\b${sensitiveKeyPattern})\\1(\\s*[:=]\\s*)(["'])(?:(?:\\\\.|(?!\\4)[^\\r\\n])*(\\4)|[^\\r\\n]*)`,
    'gi'
  );
  const unquotedKeyValRe = new RegExp(
    `(["']?)(\\b${sensitiveKeyPattern})\\1(\\s*[:=]\\s*)([^\\s'"#;}\\],]+(?:\\s*,\\s*(?![A-Za-z0-9_"'-]+\\s*[:=])[^\\s'"#;}\\],]+)*)`,
    'gi'
  );
  return text
    .replace(/\b((?:Bearer|Basic)\s+)(['"]?)[^\s,'";}\]]+\2/gi, '$1$2***$2')
    .replace(/([a-z][a-z0-9+.-]*:\/\/)[^@\s/]+:[^@\s/]+@/gi, '$1***:***@')
    .replace(/([?&](?:key|api_key|token|access_token|secret)=)[^&\s'"]+/gi, '$1***')
    .replace(quotedKeyValRe, (_match, kq, key, sep, vq, closeQ = '') => `${kq}${key}${kq}${sep}${vq}***${closeQ}`)
    .replace(unquotedKeyValRe, '$1$2$1$3***')
    .replace(/\b(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{12,}|AIza[A-Za-z0-9_-]{12,}|tvly-[A-Za-z0-9_-]{8,}|gsk_[A-Za-z0-9_-]{8,})\b/g, '***');
}

function readRecentLogLines(filePath, maxLines = 30) {
  if (filePath && fs.existsSync(filePath)) {
    try {
      const content = fs.readFileSync(filePath, 'utf-8');
      const lines = content
        .split(/\r?\n/)
        .map((line) => line.trimEnd())
        .filter(Boolean);
      if (lines.length > 0) {
        return lines.slice(-maxLines);
      }
    } catch (_error) {
    }
  }
  return recentStartupLogs.slice(-maxLines);
}

function buildStartupDiagnosticReport({
  startupState = desktopStartupState || buildStartupState(),
  logLines = null,
  maxLines = 30,
} = {}) {
  const effectiveState = buildStartupState(startupState);
  const rawLines = Array.isArray(logLines)
    ? logLines.slice(-maxLines)
    : readRecentLogLines(effectiveState.logFilePath, maxLines);
  const sanitizedLines = rawLines.map((line) => redactDiagnosticText(String(line)));

  const headerLines = [
    'Daily Stock Analysis Desktop Startup Diagnostics',
    `Version: ${effectiveState.version || 'unknown'}`,
    `Platform: ${effectiveState.platform} (${effectiveState.arch})`,
    `OS Release: ${os.release()}`,
    `Packaged: ${Boolean(app.isPackaged)}`,
    `Stage: ${effectiveState.stage}${effectiveState.failedStage ? ` (failed at: ${effectiveState.failedStage})` : ''}`,
    `Elapsed: ${effectiveState.elapsedMs}ms (health probes: ${effectiveState.attempts})`,
    `Backend Target: ${effectiveState.host || 'n/a'}:${effectiveState.port || 'n/a'}`,
    `Error: ${redactDiagnosticText(effectiveState.error || 'none')}`,
    `Log File: ${effectiveState.logFilePath}`,
    `--- Recent Logs (last ${sanitizedLines.length} lines) ---`,
  ];

  return [...headerLines, ...(sanitizedLines.length ? sanitizedLines : ['(no log entries captured)'])].join('\n');
}

function assertMainWindowSender(event, actionName) {
  if (event && event.sender && mainWindow && !mainWindow.isDestroyed() && event.sender !== mainWindow.webContents) {
    throw new Error(`${actionName} request did not originate from the desktop window`);
  }
}

async function openDesktopLogsDir() {
  const logDir = resolveLogsDirPath();
  ensureDirectory(logDir);
  if (shell && typeof shell.openPath === 'function') {
    const openError = await shell.openPath(logDir);
    if (openError) {
      return { ok: false, path: logDir, error: String(openError) };
    }
    return { ok: true, path: logDir, error: '' };
  }
  return { ok: false, path: logDir, error: 'shell.openPath is unavailable' };
}

function copyDesktopStartupDiagnostics() {
  const report = buildStartupDiagnosticReport();
  if (clipboard && typeof clipboard.writeText === 'function') {
    clipboard.writeText(report);
    return { ok: true, text: report, error: '' };
  }
  return { ok: false, text: report, error: 'clipboard.writeText is unavailable' };
}

function formatStartupError(error) {
  if (error instanceof Error) {
    return error.message || String(error);
  }
  return String(error || 'Unknown startup error');
}

function isWindowOnLoadingPage() {
  if (!mainWindow || mainWindow.isDestroyed() || !mainWindow.webContents) {
    return false;
  }
  if (typeof mainWindow.webContents.getURL !== 'function') {
    return true;
  }
  const currentUrl = String(mainWindow.webContents.getURL() || '');
  return !currentUrl || currentUrl.includes('loading.html');
}

async function runDesktopStartupSequence({
  restoreFailed = lastStartupRestoreFailed,
  restoreResult = null,
  macMigrationResult = null,
  isRetry = false,
} = {}) {
  if (startupLaunchInFlight) {
    if (
      !isQuittingAfterBackendStop &&
      !quitBackendStopInFlight &&
      typeof activeStartupAbortCheck === 'function' &&
      activeStartupAbortCheck()
    ) {
      pendingStartupOptions = {
        restoreFailed,
        restoreResult,
        macMigrationResult,
        isRetry,
      };
      if (!pendingStartupPromise) {
        pendingStartupPromise = new Promise((resolve) => {
          resolvePendingStartup = resolve;
        });
      }
      return pendingStartupPromise;
    }
    return desktopStartupState || buildStartupState();
  }
  startupLaunchInFlight = true;
  lastStartupRestoreFailed = Boolean(restoreFailed);

  const startupWindow = mainWindow;
  const startupGeneration = startupLifecycleGeneration;
  const isStartupAborted = () =>
    isQuittingAfterBackendStop ||
    quitBackendStopInFlight ||
    startupGeneration !== startupLifecycleGeneration ||
    Boolean(
      startupWindow &&
        ((typeof startupWindow.isDestroyed === 'function' && startupWindow.isDestroyed()) ||
          mainWindow !== startupWindow)
    );
  activeStartupAbortCheck = isStartupAborted;

  const loadingPath = path.join(__dirname, 'renderer', 'loading.html');
  const startupStartedAt = Date.now();
  const logStartup = (message) => {
    logLine(`[startup +${Date.now() - startupStartedAt}ms] ${message}`);
  };

  let currentPhase = STARTUP_STAGE.INITIALIZING;

  try {
    let activeRestoreResult = restoreResult;
    let activeMacMigrationResult = macMigrationResult;
    if (isRetry) {
      logStartup('Retrying desktop startup sequence');
      const previousStopped = await stopBackend();
      if (isStartupAborted()) {
        return desktopStartupState;
      }
      const previousStillRunning = Boolean(
        backendProcess && backendProcess.exitCode === null && !backendProcess.signalCode
      );
      if (!previousStopped || previousStillRunning) {
        const stopError = 'Previous backend process did not exit in time; please quit and reopen the app before retrying.';
        logStartup(`Aborting retry: ${stopError}`);
        setDesktopStartupState({
          stage: STARTUP_STAGE.ERROR,
          failedStage: STARTUP_STAGE.STARTING_BACKEND,
          error: stopError,
          elapsedMs: Date.now() - startupStartedAt,
        });
        if (mainWindow && !mainWindow.isDestroyed() && !isWindowOnLoadingPage()) {
          await mainWindow.loadFile(loadingPath);
        }
        return desktopStartupState;
      }
      backendStartError = null;
      if (mainWindow && !mainWindow.isDestroyed() && !isWindowOnLoadingPage()) {
        await mainWindow.loadFile(loadingPath);
      }
      if (isWindowsNsisInstalledApp()) {
        activeRestoreResult = restorePackagedRuntimeStateFromBackup();
        const retryRestoreFailed = Boolean(activeRestoreResult && activeRestoreResult.failed.length);
        lastStartupRestoreFailed = retryRestoreFailed;
        const retryIssueDetails = activeRestoreResult ? activeRestoreResult.failed.join('；') : '';
        setDesktopUpdateState({
          status: retryRestoreFailed ? UPDATE_STATUS.ERROR : UPDATE_STATUS.IDLE,
          currentVersion: resolveDesktopVersion(),
          updateMode: retryRestoreFailed ? UPDATE_MODE.MANUAL : UPDATE_MODE.AUTO,
          message: retryRestoreFailed
            ? `上次更新安装未完成或恢复运行时文件失败，已保留备份目录 ${activeRestoreResult.backupRoot}，请确认后手动恢复并重启应用。明细：${retryIssueDetails}`
            : '',
        });
      }
      activeMacMigrationResult = migrateMacPackagedRuntimeState();
      if (activeMacMigrationResult.migrated.length) {
        logLine(`[migration] migrated macOS runtime files on retry: ${activeMacMigrationResult.migrated.join(', ')}`);
      }
      if (activeMacMigrationResult.failed.length) {
        logLine(`[migration] failed to migrate macOS runtime files on retry: ${activeMacMigrationResult.failed.join(', ')}`);
      }
    }

    const dbBlockingError =
      getWindowsDbRestoreFailureMessage(activeRestoreResult) ||
      getMacDbMigrationFailureMessage(activeMacMigrationResult);
    if (dbBlockingError) {
      logStartup(`Blocking backend startup: ${dbBlockingError}`);
      setDesktopStartupState({
        stage: STARTUP_STAGE.ERROR,
        failedStage: STARTUP_STAGE.INITIALIZING,
        error: dbBlockingError,
        elapsedMs: Date.now() - startupStartedAt,
      });
      if (mainWindow && !mainWindow.isDestroyed() && !isWindowOnLoadingPage()) {
        await mainWindow.loadFile(loadingPath);
      }
      return desktopStartupState;
    }

    setDesktopStartupState({
      stage: STARTUP_STAGE.INITIALIZING,
      failedStage: null,
      error: null,
      elapsedMs: 0,
      attempts: 0,
      port: null,
      host: null,
    });

    const appDir = resolveAppDir();
    const envPath = path.join(appDir, '.env');
    ensureEnvFile(envPath);
    logStartup(`Env file ready: ${envPath}`);

    const backendBindHost = resolveBackendBindHost({ envFile: envPath });
    const backendConnectHost = resolveDesktopConnectHost(backendBindHost);
    logStartup(`Backend bind host=${backendBindHost}; desktop connect host=${backendConnectHost}`);

    const dbPath = path.join(appDir, 'data', 'stock_analysis.db');
    const logDir = path.join(appDir, 'logs');
    logStartup(`App directory=${appDir}`);

    const startPortMin = 8000;
    const startPortMax = 8100;
    let nextStartPort = startPortMin;
    let port = startPortMin;
    let launchSessionToken = '';
    let healthInfo = null;
    let lastBackendPortConflict = null;

    const buildExhaustedAfterConflictError = () =>
      new Error(
        `Backend port conflict persisted after ${lastBackendPortConflict.attempt} attempt(s) (last port ${lastBackendPortConflict.port}, no available port in remaining range ${nextStartPort}-${startPortMax} of ${startPortMin}-${startPortMax}): ${lastBackendPortConflict.message}`
      );

    for (let portAttempt = 1; portAttempt <= DESKTOP_STARTUP_PORT_RETRY_LIMIT; portAttempt += 1) {
      if (isStartupAborted()) {
        return desktopStartupState;
      }
      currentPhase = STARTUP_STAGE.INITIALIZING;
      if (portAttempt > 1) {
        setDesktopStartupState({
          stage: STARTUP_STAGE.INITIALIZING,
          failedStage: null,
          error: null,
          port: null,
          host: backendConnectHost,
          elapsedMs: Date.now() - startupStartedAt,
          attempts: 0,
        });
      }
      const portFindStartedAt = Date.now();
      desktopBackendOrigin = '';
      desktopSessionToken = '';
      try {
        port = await findAvailablePort(nextStartPort, startPortMax, backendBindHost, {
          shouldAbort: isStartupAborted,
        });
      } catch (portFindError) {
        if (
          lastBackendPortConflict &&
          portFindError &&
          portFindError.message === 'No available port'
        ) {
          throw buildExhaustedAfterConflictError();
        }
        throw portFindError;
      }
      if (isStartupAborted()) {
        return desktopStartupState;
      }
      if (!Number.isInteger(port)) {
        if (lastBackendPortConflict) {
          throw buildExhaustedAfterConflictError();
        }
        throw new Error('No available port');
      }
      logStartup(`Using port ${port} (selected in ${Date.now() - portFindStartedAt}ms)`);

      currentPhase = STARTUP_STAGE.STARTING_BACKEND;
      setDesktopStartupState({
        stage: STARTUP_STAGE.STARTING_BACKEND,
        failedStage: null,
        error: null,
        port,
        host: backendConnectHost,
        logDir,
        logFilePath: logFilePath || path.join(logDir, 'desktop.log'),
      });

      let launchInfo = null;
      let launchedProcess = null;
      try {
        launchInfo = startBackend({ port, envFile: envPath, dbPath, logDir, host: backendBindHost });
        launchedProcess = backendProcess;
        launchSessionToken = launchInfo.sessionToken;
        logStartup(`Backend launch mode=${launchInfo.mode}`);
        logStartup(`Backend launch command=${launchInfo.command}`);
        logStartup(`Backend launch cwd=${launchInfo.cwd}`);
        logStartup('Waiting for backend health check');
      } catch (error) {
        desktopBackendOrigin = '';
        desktopSessionToken = '';
        logStartup(`Backend launch failed: ${String(error)}`);
        setDesktopStartupState({
          stage: STARTUP_STAGE.ERROR,
          failedStage: STARTUP_STAGE.STARTING_BACKEND,
          error: formatStartupError(error),
          elapsedMs: Date.now() - startupStartedAt,
        });
        if (mainWindow && !mainWindow.isDestroyed() && !isWindowOnLoadingPage()) {
          await mainWindow.loadFile(loadingPath);
        }
        return desktopStartupState;
      }

      if (isStartupAborted()) {
        if (launchedProcess && backendProcess === launchedProcess && hasRunningBackendProcess()) {
          await stopBackend();
        }
        desktopBackendOrigin = '';
        desktopSessionToken = '';
        return desktopStartupState;
      }

      currentPhase = STARTUP_STAGE.WAITING_HEALTH;
      setDesktopStartupState({
        stage: STARTUP_STAGE.WAITING_HEALTH,
        failedStage: null,
        error: null,
        elapsedMs: Date.now() - startupStartedAt,
        attempts: 0,
      });

      const healthUrl = buildBackendUrl(backendConnectHost, port, '/api/health');
      let lastHealthProgressLogAt = 0;
      const healthProgressLogIntervalMs = 2000;

      const onHealthProgress = (event) => {
        if (!event || event.type === 'probe_start') {
          return;
        }

        if (event.type === 'ready') {
          logStartup(`Health ready in ${event.elapsedMs}ms (attempts=${event.attempts})`);
          setDesktopStartupState({
            stage: STARTUP_STAGE.WAITING_HEALTH,
            elapsedMs: event.elapsedMs,
            attempts: event.attempts,
          });
          return;
        }

        if (event.type === 'aborted' || event.type === 'total_timeout' || event.type === 'final_error') {
          const details = event.reason || event.message || '';
          logStartup(`Health ${event.type} after ${event.elapsedMs}ms (attempts=${event.attempts}) ${details}`.trim());
          setDesktopStartupState({
            elapsedMs: event.elapsedMs,
            attempts: event.attempts,
          });
          return;
        }

        const now = Date.now();
        if (now - lastHealthProgressLogAt < healthProgressLogIntervalMs) {
          return;
        }

        lastHealthProgressLogAt = now;
        let detail = '';
        if (event.type === 'probe_status') {
          detail = `status=${event.statusCode}`;
        } else if (event.type === 'probe_identity_mismatch') {
          detail = 'identity=mismatch';
        } else if (event.type === 'probe_timeout') {
          detail = `probeTimeout=${event.requestTimeoutMs}ms`;
        } else if (event.type === 'probe_error') {
          detail = `error=${event.errorCode}:${event.errorMessage}`;
        }

        logStartup(
          `Waiting for backend health... elapsed=${event.elapsedMs}ms attempts=${event.attempts}${detail ? ` ${detail}` : ''}`
        );
        setDesktopStartupState({
          stage: STARTUP_STAGE.WAITING_HEALTH,
          elapsedMs: event.elapsedMs,
          attempts: event.attempts,
        });
      };

      try {
        healthInfo = await waitForHealth(
          healthUrl,
          60000,
          250,
          1500,
          () => {
            if (isStartupAborted()) {
              return 'desktop window closed or app quitting';
            }
            if (backendStartError) {
              return `backend start error: ${backendStartError.message}`;
            }
            if (!backendProcess) {
              return 'backend process is unavailable';
            }
            if (backendProcess.exitCode !== null) {
              return `backend exited with code ${backendProcess.exitCode}`;
            }
            if (backendProcess.signalCode) {
              return `backend exited by signal ${backendProcess.signalCode}`;
            }
            return null;
          },
          onHealthProgress,
          { expectedSessionToken: launchSessionToken }
        );
        break;
      } catch (healthError) {
        if (isStartupAborted()) {
          if (launchedProcess && backendProcess === launchedProcess && hasRunningBackendProcess()) {
            await stopBackend();
          }
          desktopBackendOrigin = '';
          desktopSessionToken = '';
          return desktopStartupState;
        }
        const backendExited = !backendProcess || backendProcess.exitCode !== null || Boolean(backendProcess.signalCode);
        if (backendExited && launchInfo && typeof launchInfo.waitForOutputDrain === 'function') {
          await launchInfo.waitForOutputDrain();
        }
        if (isStartupAborted()) {
          if (launchedProcess && backendProcess === launchedProcess && hasRunningBackendProcess()) {
            await stopBackend();
          }
          desktopBackendOrigin = '';
          desktopSessionToken = '';
          return desktopStartupState;
        }
        const reportedPortConflict =
          backendExited &&
          launchInfo &&
          typeof launchInfo.isPortUnavailable === 'function' &&
          launchInfo.isPortUnavailable();
        const canRetryNextPort =
          reportedPortConflict &&
          port < startPortMax &&
          portAttempt < DESKTOP_STARTUP_PORT_RETRY_LIMIT;

        if (canRetryNextPort) {
          lastBackendPortConflict = {
            attempt: portAttempt,
            port,
            message: healthError.message,
          };
          logStartup(
            `Backend reported port ${port} unavailable; retrying on port >= ${port + 1} (attempt ${portAttempt + 1}/${DESKTOP_STARTUP_PORT_RETRY_LIMIT})`
          );
          backendProcess = null;
          nextStartPort = port + 1;
          continue;
        }
        if (reportedPortConflict) {
          throw new Error(
            `Backend port conflict persisted after ${portAttempt} attempt(s) (last port ${port}, range ${startPortMin}-${startPortMax}): ${healthError.message}`
          );
        }
        throw healthError;
      }
    }
    if (isStartupAborted()) {
      if (hasRunningBackendProcess()) {
        await stopBackend();
      }
      desktopBackendOrigin = '';
      desktopSessionToken = '';
      return desktopStartupState;
    }
    logStartup(`Backend ready in ${healthInfo.elapsedMs}ms (${healthInfo.attempts} probes)`);

    currentPhase = STARTUP_STAGE.LOADING_UI;
    setDesktopStartupState({
      stage: STARTUP_STAGE.LOADING_UI,
      failedStage: null,
      error: null,
      elapsedMs: healthInfo.elapsedMs,
      attempts: healthInfo.attempts,
    });

    const mainPageStartedAt = Date.now();
    const mainPageUrl = buildMainPageUrl(port, Date.now(), backendConnectHost);
    desktopBackendOrigin = new URL(mainPageUrl).origin;
    await configureDesktopSessionCookie(mainWindow, mainPageUrl, { token: launchSessionToken });
    if (isStartupAborted()) {
      if (hasRunningBackendProcess()) {
        await stopBackend();
      }
      desktopBackendOrigin = '';
      desktopSessionToken = '';
      return desktopStartupState;
    }
    await mainWindow.loadURL(mainPageUrl);
    logStartup(`Main page loadURL resolved in ${Date.now() - mainPageStartedAt}ms url=${mainPageUrl}`);
    logStartup(`Main UI loaded in ${Date.now() - startupStartedAt}ms`);
    setDesktopStartupState({
      stage: STARTUP_STAGE.READY,
      failedStage: null,
      error: null,
      elapsedMs: Date.now() - startupStartedAt,
      attempts: healthInfo.attempts,
    });
    if (!restoreFailed) {
      void performDesktopUpdateCheck({ notify: true });
    }
    return desktopStartupState;
  } catch (error) {
    desktopBackendOrigin = '';
    desktopSessionToken = '';
    logStartup(`Startup failed while waiting for health: ${String(error)}`);
    setDesktopStartupState({
      stage: STARTUP_STAGE.ERROR,
      failedStage: currentPhase,
      error: formatStartupError(error),
      elapsedMs: Date.now() - startupStartedAt,
    });
    if (mainWindow && !mainWindow.isDestroyed() && !isWindowOnLoadingPage()) {
      await mainWindow.loadFile(loadingPath);
    }
    return desktopStartupState;
  } finally {
    startupLaunchInFlight = false;
    activeStartupAbortCheck = null;
    if (pendingStartupOptions) {
      const nextOptions = pendingStartupOptions;
      const resolveQueued = resolvePendingStartup;
      pendingStartupOptions = null;
      pendingStartupPromise = null;
      resolvePendingStartup = null;
      if (
        !isQuittingAfterBackendStop &&
        !quitBackendStopInFlight &&
        mainWindow &&
        (typeof mainWindow.isDestroyed !== 'function' || !mainWindow.isDestroyed())
      ) {
        const nextStatePromise = runDesktopStartupSequence(nextOptions);
        if (resolveQueued) {
          nextStatePromise.then(
            resolveQueued,
            () => resolveQueued(desktopStartupState || buildStartupState())
          );
        }
      } else if (resolveQueued) {
        resolveQueued(desktopStartupState || buildStartupState());
      }
    }
  }
}

async function retryDesktopStartup() {
  if (startupLaunchInFlight) {
    return desktopStartupState || buildStartupState();
  }
  if (!desktopStartupState || desktopStartupState.stage !== STARTUP_STAGE.ERROR) {
    return desktopStartupState || buildStartupState();
  }
  return runDesktopStartupSequence({ restoreFailed: lastStartupRestoreFailed, isRetry: true });
}

ipcMain.handle('desktop:get-update-state', () => desktopUpdateState);
ipcMain.handle('desktop:check-for-updates', () => performDesktopUpdateCheck({ manual: true }));
ipcMain.handle('desktop:install-downloaded-update', () => installDownloadedUpdate());
ipcMain.handle('desktop:open-release-page', async (_event, releaseUrl) => {
  return openSafeExternalUrl(sanitizeReleaseUrl(releaseUrl));
});
ipcMain.handle('desktop:render-share-image', async (event, recordId) => {
  if (!mainWindow || mainWindow.isDestroyed() || event.sender !== mainWindow.webContents) {
    throw new Error('Share image request did not originate from the desktop window');
  }
  try {
    return await renderDesktopShareImage(recordId, { backendOrigin: desktopBackendOrigin });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    logLine(`[share-image] desktop render failed for record=${recordId}: ${message}`);
    throw error;
  }
});
ipcMain.handle('desktop:get-startup-state', () => desktopStartupState || buildStartupState());
ipcMain.handle('desktop:retry-startup', async (event) => {
  assertMainWindowSender(event, 'Startup retry');
  return retryDesktopStartup();
});
ipcMain.handle('desktop:open-logs-dir', async (event) => {
  assertMainWindowSender(event, 'Open logs directory');
  return openDesktopLogsDir();
});
function sanitizePortfolioAccountFingerprint(raw) {
  if (raw === 'all') {
    return 'all';
  }
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return null;
  }
  const accountId = Number(raw.accountId);
  if (!Number.isSafeInteger(accountId) || accountId <= 0) {
    return null;
  }
  const name = typeof raw.name === 'string' ? raw.name.trim().slice(0, 200) : '';
  const market = typeof raw.market === 'string' ? raw.market.trim().slice(0, 32) : '';
  const baseCurrency = typeof raw.baseCurrency === 'string' ? raw.baseCurrency.trim().slice(0, 16) : '';
  const createdAt = typeof raw.createdAt === 'string' ? raw.createdAt.trim().slice(0, 64) : '';
  const ledgerScope = typeof raw.ledgerScope === 'string' ? raw.ledgerScope.trim().slice(0, 128) : '';
  const broker = typeof raw.broker === 'string'
    ? (raw.broker.trim().slice(0, 200) || null)
    : null;
  if (!name || !market || !baseCurrency || !createdAt || !ledgerScope) {
    return null;
  }
  return {
    accountId,
    name,
    broker,
    market,
    baseCurrency,
    createdAt,
    ledgerScope,
  };
}

function sanitizePortfolioCostMethod(raw) {
  if (raw === 'fifo' || raw === 'avg') {
    return raw;
  }
  return null;
}

function sanitizeDesktopPortfolioPreferences(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return { selectedAccount: null, costMethod: null };
  }
  return {
    selectedAccount: sanitizePortfolioAccountFingerprint(raw.selectedAccount),
    costMethod: sanitizePortfolioCostMethod(raw.costMethod),
  };
}

const desktopPortfolioPreferencesSessionOverrides = new Map();

function resolveDesktopPortfolioPreferencesPath(appDir = resolveAppDir()) {
  return path.join(appDir, DESKTOP_PORTFOLIO_PREFERENCES_FILE);
}

function readDesktopPortfolioPreferences({ appDir = resolveAppDir(), fsImpl = fs } = {}) {
  const filePath = resolveDesktopPortfolioPreferencesPath(appDir);
  const resolvedPath = path.resolve(filePath);
  const sessionOverride = desktopPortfolioPreferencesSessionOverrides.get(resolvedPath);
  if (sessionOverride) {
    return {
      selectedAccount: sessionOverride.preferences.selectedAccount,
      costMethod: sessionOverride.preferences.costMethod,
      writeFailed: true,
      clearedStale: Boolean(sessionOverride.clearedStale),
    };
  }
  try {
    if (!fsImpl.existsSync(filePath)) {
      return { selectedAccount: null, costMethod: null };
    }
    const content = fsImpl.readFileSync(filePath, 'utf-8');
    return sanitizeDesktopPortfolioPreferences(JSON.parse(content));
  } catch (_error) {
    return { selectedAccount: null, costMethod: null };
  }
}

function matchesDesktopExpectedPortfolioAccount(currentAccount, expectedAccount, rawAllowedScopes) {
  if (JSON.stringify(currentAccount) === JSON.stringify(expectedAccount)) {
    return true;
  }
  if (
    !currentAccount
    || currentAccount === 'all'
    || !expectedAccount
    || expectedAccount === 'all'
    || !Array.isArray(rawAllowedScopes)
  ) {
    return false;
  }
  const allowedScopes = new Set(
    rawAllowedScopes
      .filter((item) => typeof item === 'string' && item.trim())
      .map((item) => item.trim().slice(0, 128))
  );
  allowedScopes.add(expectedAccount.ledgerScope);
  return (
    currentAccount.accountId === expectedAccount.accountId
    && currentAccount.name === expectedAccount.name
    && currentAccount.broker === expectedAccount.broker
    && currentAccount.market === expectedAccount.market
    && currentAccount.baseCurrency === expectedAccount.baseCurrency
    && currentAccount.createdAt === expectedAccount.createdAt
    && allowedScopes.has(currentAccount.ledgerScope)
  );
}

function writeDesktopPortfolioPreferences(payload, { appDir = resolveAppDir(), fsImpl = fs } = {}) {
  const filePath = resolveDesktopPortfolioPreferencesPath(appDir);
  const resolvedPath = path.resolve(filePath);
  const current = readDesktopPortfolioPreferences({ appDir, fsImpl });
  const currentPrefs = {
    selectedAccount: current.selectedAccount,
    costMethod: current.costMethod,
  };
  const input = payload && typeof payload === 'object' && !Array.isArray(payload) ? payload : {};

  if (Object.prototype.hasOwnProperty.call(input, 'expectedSelectedAccount')) {
    const expected = sanitizePortfolioAccountFingerprint(input.expectedSelectedAccount);
    if (!matchesDesktopExpectedPortfolioAccount(currentPrefs.selectedAccount, expected, input.expectedLedgerScopes)) {
      return { ok: true, skipped: true, clearedStale: false, preferences: currentPrefs };
    }
  }

  const next = {
    selectedAccount: Object.prototype.hasOwnProperty.call(input, 'selectedAccount')
      ? sanitizePortfolioAccountFingerprint(input.selectedAccount)
      : currentPrefs.selectedAccount,
    costMethod: Object.prototype.hasOwnProperty.call(input, 'costMethod')
      ? sanitizePortfolioCostMethod(input.costMethod)
      : currentPrefs.costMethod,
  };

  const tempPath = `${filePath}.${process.pid}.${crypto.randomBytes(6).toString('hex')}.tmp`;
  try {
    ensureDirectory(appDir);
    fsImpl.writeFileSync(tempPath, `${JSON.stringify(next, null, 2)}\n`, 'utf-8');
    fsImpl.renameSync(tempPath, filePath);
    desktopPortfolioPreferencesSessionOverrides.delete(resolvedPath);
    return { ok: true, skipped: false, clearedStale: false, preferences: next };
  } catch (error) {
    try {
      if (fsImpl.existsSync(tempPath)) {
        fsImpl.unlinkSync(tempPath);
      }
    } catch (_cleanupError) {
    }
    let clearedStale = false;
    try {
      if (fsImpl.existsSync(filePath)) {
        fsImpl.unlinkSync(filePath);
      }
      clearedStale = !fsImpl.existsSync(filePath);
    } catch (_evictError) {
      try {
        clearedStale = !fsImpl.existsSync(filePath);
      } catch (_statError) {
        clearedStale = false;
      }
    }
    desktopPortfolioPreferencesSessionOverrides.set(resolvedPath, {
      preferences: next,
      clearedStale,
    });
    return {
      ok: false,
      skipped: false,
      clearedStale,
      error: String(error),
      preferences: next,
    };
  }
}

ipcMain.handle('desktop:copy-startup-diagnostics', (event) => {
  assertMainWindowSender(event, 'Copy startup diagnostics');
  return copyDesktopStartupDiagnostics();
});
ipcMain.handle('desktop:get-portfolio-preferences', (event) => {
  assertMainWindowSender(event, 'Portfolio preferences read');
  return readDesktopPortfolioPreferences();
});
ipcMain.handle('desktop:set-portfolio-preferences', (event, payload) => {
  assertMainWindowSender(event, 'Portfolio preferences write');
  return writeDesktopPortfolioPreferences(payload);
});

async function checkForUpdatesFromMenu() {
  const win = mainWindow;
  const title = desktopText('检查更新', 'Check for Updates');
  if (!win || win.isDestroyed() || desktopStartupState?.stage !== STARTUP_STAGE.READY || lastStartupRestoreFailed) {
    return dialog.showMessageBox({
      type: 'info', title,
      message: desktopText('请在客户端成功启动后再检查更新。', 'Finish starting DSA before checking for updates.'),
    });
  }
  if (desktopUpdateState.status === UPDATE_STATUS.UPDATE_DOWNLOADED) {
    return maybePromptInstallDownloadedUpdate(desktopUpdateState, { manual: true });
  }

  const state = await performDesktopUpdateCheck({ manual: true });
  if (win !== mainWindow || win.isDestroyed()) return;
  // A download that finished during the check already triggered its own prompt.
  if (state.status === UPDATE_STATUS.UPDATE_DOWNLOADED) return;
  if (state.status === UPDATE_STATUS.UPDATE_AVAILABLE && state.updateMode === UPDATE_MODE.MANUAL) {
    return maybePromptDesktopUpdate(state, { manual: true });
  }
  const messages = {
    [UPDATE_STATUS.CHECKING]: desktopText('正在检查更新…', 'Checking for updates…'),
    [UPDATE_STATUS.UP_TO_DATE]: desktopText('已是最新版本。', 'DSA is up to date.'),
    [UPDATE_STATUS.UPDATE_AVAILABLE]: desktopText('发现新版本，正在后台下载。', 'An update is downloading in the background.'),
    [UPDATE_STATUS.DOWNLOADING]: desktopText('正在后台下载更新。', 'Downloading the update in the background.'),
    [UPDATE_STATUS.INSTALLING]: desktopText('正在重启并安装更新。', 'Restarting to install the update.'),
  };
  const details = [`DSA v${resolveDesktopVersion()}`];
  if (state.status === UPDATE_STATUS.DOWNLOADING || state.status === UPDATE_STATUS.UPDATE_AVAILABLE) {
    if (state.latestVersion) details.push(`→ v${state.latestVersion}`);
    if (state.downloadPercent != null) details.push(`(${Math.floor(state.downloadPercent)}%)`);
  }
  return dialog.showMessageBox(win, {
    title,
    type: state.status === UPDATE_STATUS.ERROR ? 'warning' : 'info',
    message: messages[state.status] || desktopText('检查更新失败，请稍后重试或查看日志。', 'Update check failed. Try again later or check the logs.'),
    detail: details.join(' '),
  });
}

function installApplicationMenu() {
  const label = desktopText;
  const nativeItem = (role, zh, en) => ({ role, label: label(zh, en) });
  const helpItem = (title, open, fallback) => ({
    label: title,
    async click() {
      try {
        if (await open()) return;
      } catch (error) {
        logLine(`[menu] failed to open help resource: ${redactDiagnosticText(String(error))}`);
      }
      const message = label('无法自动打开，请手动访问下方地址。', 'Could not open automatically. Open this location manually.');
      dialog.showErrorBox(title, `${message}\n${fallback()}`);
    },
  });

  const link = (title, url) => helpItem(title, () => openSafeExternalUrl(url), () => url);
  const template = isMac
    ? [{ role: 'appMenu' }, { role: 'fileMenu' }, { role: 'editMenu' }]
    : [{
      label: label('编辑(&E)', '&Edit'),
      submenu: [
        nativeItem('undo', '撤销', 'Undo'),
        nativeItem('redo', '重做', 'Redo'),
        { type: 'separator' },
        nativeItem('cut', '剪切', 'Cut'),
        nativeItem('copy', '复制', 'Copy'),
        nativeItem('paste', '粘贴', 'Paste'),
        nativeItem('selectAll', '全选', 'Select All'),
      ],
    }];
  template.push({
    label: isMac ? label('视图', 'View') : label('视图(&V)', '&View'),
    submenu: [
      nativeItem('reload', '刷新页面', 'Reload'),
      nativeItem('forceReload', '强制刷新', 'Force Reload'),
      ...(!app.isPackaged ? [nativeItem('toggleDevTools', '开发者工具', 'Toggle Developer Tools')] : []),
      { type: 'separator' },
      nativeItem('resetZoom', '恢复默认缩放', 'Actual Size'),
      nativeItem('zoomIn', '放大', 'Zoom In'),
      nativeItem('zoomOut', '缩小', 'Zoom Out'),
      { type: 'separator' },
      nativeItem('togglefullscreen', '切换全屏', 'Toggle Full Screen'),
      ...(!isMac ? [nativeItem('close', '关闭窗口', 'Close Window')] : []),
    ],
  });
  if (isMac) template.push({ role: 'windowMenu' });
  template.push({
    role: 'help',
    label: isMac ? label('帮助', 'Help') : label('帮助(&H)', '&Help'),
    submenu: [
      ...(!isMac ? [{
        label: label('关于 DSA', 'About DSA'),
        click: () => dialog.showMessageBox({
          title: label('关于 DSA', 'About DSA'),
          message: 'Daily Stock Analysis',
          detail: `v${resolveDesktopVersion()}`,
        }),
      }] : []),
      { label: label('检查更新…', 'Check for Updates…'), click: checkForUpdatesFromMenu },
      { type: 'separator' },
      link(label('使用指南', 'User Guide'), `${PROJECT_URL}/blob/main/docs/${label('full-guide.md', 'full-guide_EN.md')}`),
      helpItem(label('打开日志目录', 'Open Logs Folder'), async () => (await openDesktopLogsDir()).ok, resolveLogsDirPath),
      link(label('反馈问题', 'Report an Issue'), `${PROJECT_URL}/issues/new/choose`),
    ],
  });
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

async function createWindow() {
  desktopBackendOrigin = '';
  let restoreResult = null;
  if (isWindowsNsisInstalledApp()) {
    try {
      restoreResult = restorePackagedRuntimeStateFromBackup();
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      restoreResult = {
        backupRoot: resolveUpdateBackupRoot(),
        restored: [],
        failed: [`${SQLITE_MAIN_DB_RELATIVE_PATH} (${message})`],
        skipped: [],
      };
    }
  }
  let macMigrationResult = {
    sourceDir: null,
    targetDir: null,
    migrated: [],
    skipped: [],
    failed: [],
  };
  try {
    macMigrationResult = migrateMacPackagedRuntimeState();
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    macMigrationResult.failed.push(`${SQLITE_MAIN_DB_RELATIVE_PATH} (${message})`);
  }
  initLogging();
  if (macMigrationResult.migrated.length) {
    logLine(`[migration] migrated macOS runtime files from ${macMigrationResult.sourceDir} to ${macMigrationResult.targetDir}: ${macMigrationResult.migrated.join(', ')}`);
  }
  if (macMigrationResult.skipped.length) {
    logLine(`[migration] skipped existing macOS runtime files: ${macMigrationResult.skipped.join(', ')}`);
  }
  if (macMigrationResult.failed.length) {
    logLine(`[migration] failed to migrate macOS runtime files: ${macMigrationResult.failed.join(', ')}`);
  }
  const restoreFailed = Boolean(restoreResult && restoreResult.failed.length);
  const restoreIssueDetails = restoreResult
    ? restoreResult.failed.join('；')
    : '';
  const restoreErrorMessage = restoreFailed
    ? `上次更新安装未完成或恢复运行时文件失败，已保留备份目录 ${restoreResult.backupRoot}，请确认后手动恢复并重启应用。明细：${restoreIssueDetails}`
    : '';
  setDesktopUpdateState({
    status: restoreFailed ? UPDATE_STATUS.ERROR : UPDATE_STATUS.IDLE,
    currentVersion: resolveDesktopVersion(),
    updateMode: restoreFailed ? UPDATE_MODE.MANUAL : UPDATE_MODE.AUTO,
    message: restoreErrorMessage,
  });
  const startupStartedAt = Date.now();
  const logStartup = (message) => {
    logLine(`[startup +${Date.now() - startupStartedAt}ms] ${message}`);
  };

  logStartup('createWindow started');

  mainWindow = new BrowserWindow({
    autoHideMenuBar: !isMac,
    width: 1200,
    height: 800,
    minWidth: 960,
    minHeight: 640,
    backgroundColor: resolveWindowBackgroundColor(),
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      nodeIntegration: false,
      contextIsolation: true,
      additionalArguments: [`--dsa-desktop-version=${app.getVersion()}`],
    },
  });
  logStartup('BrowserWindow created');

  const loadingPath = path.join(__dirname, 'renderer', 'loading.html');
  const loadingPageStartedAt = Date.now();
  await mainWindow.loadFile(loadingPath);
  logStartup(`Loading page rendered in ${Date.now() - loadingPageStartedAt}ms`);

  const createdWindow = mainWindow;
  const applyThemeBackground = () => {
    if (!mainWindow || mainWindow.isDestroyed()) {
      return;
    }
    mainWindow.setBackgroundColor(resolveWindowBackgroundColor());
  };
  nativeTheme.on('updated', applyThemeBackground);
  createdWindow.once('closed', () => {
    nativeTheme.removeListener('updated', applyThemeBackground);
    if (mainWindow === createdWindow) {
      mainWindow = null;
    }
    startupLifecycleGeneration += 1;
  });

  const webViewStartedAt = Date.now();
  mainWindow.webContents.on('did-start-loading', () => {
    logStartup('WebContents did-start-loading');
  });
  mainWindow.webContents.on('dom-ready', () => {
    logStartup(`WebContents dom-ready (+${Date.now() - webViewStartedAt}ms after events attached)`);
  });
  mainWindow.webContents.on('did-finish-load', () => {
    logStartup(`WebContents did-finish-load (+${Date.now() - webViewStartedAt}ms after events attached)`);
  });
  mainWindow.webContents.on(
    'did-fail-load',
    (_event, errorCode, errorDescription, validatedURL, isMainFrame) => {
      logStartup(
        `WebContents did-fail-load code=${errorCode} mainFrame=${isMainFrame} url=${validatedURL} reason=${errorDescription}`
      );
    }
  );

  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    void openSafeExternalUrl(url);
    return { action: 'deny' };
  });

  attachDesktopSessionOriginGuard(mainWindow);

  const guardMainWindowNavigation = (event, navigationUrl) => {
    if (
      isTrustedMainWindowNavigationUrl(navigationUrl, {
        backendOrigin: desktopBackendOrigin,
        loadingFilePath: loadingPath,
      })
    ) {
      return;
    }
    event.preventDefault();
    if (normalizeSafeExternalUrl(navigationUrl)) {
      void openSafeExternalUrl(navigationUrl);
    } else {
      logLine(
        `[security] blocked untrusted mainWindow navigation: ${redactDiagnosticText(String(navigationUrl || ''))}`
      );
    }
  };
  mainWindow.webContents.on('will-navigate', guardMainWindowNavigation);
  mainWindow.webContents.on('will-redirect', guardMainWindowNavigation);

  await runDesktopStartupSequence({
    restoreFailed,
    restoreResult,
    macMigrationResult,
    isRetry: false,
  });
}

function hasRunningBackendProcess() {
  return Boolean(
    backendProcess && backendProcess.exitCode === null && !backendProcess.signalCode
  );
}

async function handleAppBeforeQuit(
  event,
  {
    timeoutMs = DESKTOP_QUIT_STOP_TIMEOUT_MS,
    sigkillAfterMs = DESKTOP_QUIT_SIGKILL_AFTER_MS,
  } = {}
) {
  if (isQuittingAfterBackendStop) {
    return true;
  }
  if (!hasRunningBackendProcess()) {
    if (backendProcess) {
      clearBackendProcessIfCurrent(backendProcess);
    }
    isQuittingAfterBackendStop = true;
    return true;
  }

  if (event && typeof event.preventDefault === 'function') {
    event.preventDefault();
  }
  if (quitBackendStopInFlight) {
    return false;
  }

  quitBackendStopInFlight = true;
  try {
    const stopped = await stopBackend({ timeoutMs, sigkillAfterMs });
    if (!stopped) {
      logLine(`[shutdown] backend process did not exit within ${timeoutMs}ms; continuing app quit`);
    }
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    logLine(`[shutdown] stopBackend failed during before-quit: ${redactDiagnosticText(message)}`);
  } finally {
    quitBackendStopInFlight = false;
    isQuittingAfterBackendStop = true;
    app.quit();
  }
  return false;
}

app.whenReady().then(() => {
  installApplicationMenu();
  return createWindow();
});

app.on('activate', () => {
  if (BrowserWindow.getAllWindows().length === 0) {
    createWindow();
  }
});

app.on('window-all-closed', () => {
  startupLifecycleGeneration += 1;
  if (process.platform !== 'darwin') {
    app.quit();
    return;
  }
  void stopBackend();
});

app.on('before-quit', (event) => {
  void handleAppBeforeQuit(event);
});

module.exports = {
  installApplicationMenu,
  ALLOWED_EXTERNAL_PROTOCOLS,
  DEFAULT_REQUEST_TIMEOUT_MS,
  DESKTOP_QUIT_SIGKILL_AFTER_MS,
  DESKTOP_QUIT_STOP_TIMEOUT_MS,
  DESKTOP_HEALTH_CHALLENGE_HEADER,
  DESKTOP_HEALTH_PROOF_HEADER,
  DESKTOP_SESSION_COOKIE_NAME,
  DESKTOP_SESSION_ENV_VAR,
  GITHUB_OWNER,
  GITHUB_REPO,
  LATEST_RELEASE_API_URL,
  RELEASES_PAGE_URL,
  DESKTOP_UPDATE_RUNTIME_RELATIVE_FILES,
  STARTUP_STAGE,
  UPDATE_MODE,
  UPDATE_STATUS,
  buildStartupDiagnosticReport,
  buildStartupState,
  buildUpdateState,
  backupPackagedRuntimeState,
  backupSqliteDatabaseSync,
  attachDesktopSessionOriginGuard,
  buildBackendArgs,
  checkForDesktopUpdates,
  compareVersions,
  computeDesktopHealthProof,
  configureDesktopSessionCookie,
  copyDesktopStartupDiagnostics,
  evaluateReleaseUpdate,
  buildBackendUrl,
  buildBackendEnvironment,
  extendMacDesktopBackendPath,
  extractReleaseMetadata,
  fetchLatestReleaseJson,
  findAvailablePort,
  hasBackendPortConflictOutput,
  resolvePortProbeHosts,
  buildMainPageUrl,
  buildDesktopShareImageUrl,
  handleAppBeforeQuit,
  isTrustedMainWindowNavigationUrl,
  migrateMacPackagedRuntimeState,
  normalizeSafeExternalUrl,
  normalizeVersionString,
  openDesktopLogsDir,
  openSafeExternalUrl,
  parseSemver,
  readEnvFileValue,
  readDesktopPortfolioPreferences,
  redactDiagnosticText,
  resolveAppDir,
  resolveBackendBindHost,
  resolveDesktopConnectHost,
  renderDesktopShareImage,
  restorePackagedRuntimeStateFromBackup,
  retryDesktopStartup,
  rotateDesktopSessionToken,
  sanitizeReleaseUrl,
  startBackend,
  stopBackend,
  stripDesktopSessionCookieHeader,
  verifyDesktopHealthProof,
  waitForHealth,
  writeDesktopPortfolioPreferences,
  __getDesktopSessionTokenForTest() {
    return ensureDesktopSessionToken();
  },
  __getBackendProcessForTest() {
    return backendProcess;
  },
  __setBackendProcessForTest(processRef = null) {
    isQuittingAfterBackendStop = false;
    quitBackendStopInFlight = false;
    return __setBackendProcessForTest(processRef);
  },
  __setMainWindowForTest(mainWindowRef = null) {
    mainWindow = mainWindowRef;
  },
  __setDesktopUpdateCheckerForTest(checker) {
    desktopUpdateChecker = typeof checker === 'function' ? checker : checkForDesktopUpdates;
  },
  __setDesktopStartupStateForTest(state = null) {
    desktopStartupState = state ? buildStartupState(state) : null;
  },
  waitForBackendExit,
};
