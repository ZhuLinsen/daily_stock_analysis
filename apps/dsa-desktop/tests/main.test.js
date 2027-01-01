const assert = require('node:assert/strict');
const test = require('node:test');
const Module = require('node:module');
const crypto = require('node:crypto');
const { EventEmitter } = require('node:events');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const POSIX_PATH_DELIMITER = ':';

function computeTestHealthProof(sessionToken, challenge) {
  return crypto
    .createHmac('sha256', String(sessionToken))
    .update(`dsa-desktop-health-v1:${challenge}`)
    .digest('hex');
}

function createVerifiedHealthHttpMock(getSessionToken) {
  return {
    get: (_url, optionsOrCallback, maybeCallback) => {
      const hasOptions = typeof optionsOrCallback === 'object' && optionsOrCallback !== null;
      const options = hasOptions ? optionsOrCallback : {};
      const onResponse = hasOptions ? maybeCallback : optionsOrCallback;
      const req = new EventEmitter();
      req.destroyed = false;
      req.setTimeout = () => undefined;
      req.destroy = () => {
        req.destroyed = true;
      };
      process.nextTick(() => {
        const res = new EventEmitter();
        res.statusCode = 200;
        const challenge = options.headers?.['X-DSA-Desktop-Challenge'] || '';
        const token = typeof getSessionToken === 'function' ? getSessionToken() : '';
        res.headers = challenge && token
          ? { 'x-dsa-desktop-health-proof': computeTestHealthProof(token, challenge) }
          : {};
        res.resume = () => undefined;
        onResponse(res);
      });
      return req;
    },
  };
}

function loadMainModule(t, options = {}) {
  const originalLoad = Module._load;
  const originalPlatform = Object.getOwnPropertyDescriptor(process, 'platform');
  const ipcMainHandlers = new Map();
  let applicationMenu;
  const fakeApp = {
    isPackaged: false,
    getLocale: () => 'en-US',
    getVersion: () => '3.12.0',
    getPath: () => '/tmp/dsa-user-data',
    whenReady: () => ({ then: () => undefined }),
    on: () => undefined,
    quit: () => undefined,
    ...(options.app || {}),
  };
  const fakeDialog = {
    showMessageBox: async () => ({ response: 0 }),
    ...(options.dialog || {}),
  };
  const fakeShell = {
    openExternal: async () => true,
    openPath: async () => '',
    ...(options.shell || {}),
  };
  const fakeClipboard = {
    writeText: () => undefined,
    ...(options.clipboard || {}),
  };
  const fakeIpcMain = {
    handle: (channel, handler) => {
      ipcMainHandlers.set(channel, handler);
    },
  };
  function defaultBrowserWindow() {
    return {
      isDestroyed: () => false,
      getAllWindows: () => [],
      setBackgroundColor: () => undefined,
      once: () => undefined,
      webContents: {
        on: () => undefined,
        send: () => undefined,
        setWindowOpenHandler: () => undefined,
      },
      loadFile: async () => undefined,
      loadURL: async () => undefined,
    };
  }
  defaultBrowserWindow.getAllWindows = () => [];
  const fakeBrowserWindow = options.browserWindow || defaultBrowserWindow;
  const fakeNativeTheme = {
    shouldUseDarkColors: false,
    on: () => undefined,
    removeListener: () => undefined,
  };

  Module._load = function patchedLoad(request, parent, isMain) {
    if (request === 'electron') {
      return {
        app: fakeApp,
        BrowserWindow: fakeBrowserWindow,
        Menu: {
          buildFromTemplate: (template) => template,
          setApplicationMenu: (menu) => { applicationMenu = menu; },
        },
        clipboard: fakeClipboard,
        dialog: fakeDialog,
        ipcMain: fakeIpcMain,
        shell: fakeShell,
        nativeTheme: fakeNativeTheme,
      };
    }
    if (request === 'http' && options.http) {
      return options.http;
    }
    if (request === 'net' && options.net) {
      return options.net;
    }
    if (request === 'child_process' && options.childProcess) {
      return options.childProcess;
    }
    if (request === 'electron-updater' && options.electronUpdater) {
      return {
        autoUpdater: options.electronUpdater,
      };
    }
    return originalLoad.call(this, request, parent, isMain);
  };

  const mainPath = require.resolve('../main.js');
  delete require.cache[mainPath];

  t.after(() => {
    Module._load = originalLoad;
    if (options.platform && originalPlatform) {
      Object.defineProperty(process, 'platform', originalPlatform);
    }
    delete require.cache[mainPath];
  });

  if (options.platform) {
    Object.defineProperty(process, 'platform', { ...originalPlatform, value: options.platform });
  }

  const mainModule = require('../main.js');
  mainModule.__getIpcMainHandler = (channel) => ipcMainHandlers.get(channel);
  mainModule.__getApplicationMenu = () => applicationMenu;
  return mainModule;
}

test('packaged Windows menu keeps native shortcuts and opens DSA help in Chinese', async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-menu-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const urls = [];
  const errors = [];
  const dialogs = [];
  let logsFolder;
  const main = loadMainModule(t, {
    platform: 'win32',
    app: { isPackaged: true, getLocale: () => 'zh-CN', getPath: () => path.join(dir, 'DSA.exe') },
    shell: {
      openExternal: async (url) => urls.push(url),
      openPath: async (folder) => {
        logsFolder = folder;
        return 'Access denied';
      },
    },
    dialog: {
      showMessageBox: async (options) => dialogs.push(options),
      showErrorBox: (title, message) => errors.push({ title, message }),
    },
  });
  main.installApplicationMenu();
  const menu = main.__getApplicationMenu();
  assert.deepEqual(menu.map(item => item.label), ['编辑(&E)', '视图(&V)', '帮助(&H)']);
  const roles = menu.flatMap(item => item.submenu.map(entry => entry.role));
  for (const role of ['copy', 'paste', 'reload', 'resetZoom', 'zoomIn', 'zoomOut', 'togglefullscreen', 'close']) {
    assert.ok(roles.includes(role), role);
  }
  assert.ok(!roles.includes('toggleDevTools'));
  for (const item of menu[2].submenu) await item.click?.();
  assert.equal(dialogs[0].title, '关于 DSA');
  assert.equal(dialogs[0].detail, 'v3.12.0');
  assert.match(dialogs[1].message, /成功启动/);
  assert.deepEqual(urls, [
    'https://github.com/ZhuLinsen/daily_stock_analysis/blob/main/docs/full-guide.md',
    'https://github.com/ZhuLinsen/daily_stock_analysis/issues/new/choose',
  ]);
  assert.equal(errors.length, 1);
  assert.equal(logsFolder, path.join(dir, 'logs'));
  assert.equal(errors[0].title, '打开日志目录');
  assert.ok(errors[0].message.includes(path.join(dir, 'logs')));
});

test('macOS keeps system menus and links to the English guide for non-Chinese locales', async (t) => {
  let opened;
  const main = loadMainModule(t, {
    platform: 'darwin',
    shell: { openExternal: async (url) => { opened = url; } },
  });
  main.installApplicationMenu();
  const menu = main.__getApplicationMenu();
  assert.deepEqual(menu.slice(0, 3).map(item => item.role), ['appMenu', 'fileMenu', 'editMenu']);
  assert.equal(menu.at(-2).role, 'windowMenu');
  const guide = menu.at(-1).submenu.find(item => item.label === 'User Guide');
  await guide.click();
  assert.ok(opened.endsWith('/docs/full-guide_EN.md'));
});

function readyUpdateMenu(main) {
  main.__setMainWindowForTest({ isDestroyed: () => false, webContents: { send() {} } });
  main.__setDesktopStartupStateForTest({ stage: main.STARTUP_STAGE.READY });
  main.installApplicationMenu();
  return main.__getApplicationMenu().at(-1).submenu.find(item => item.label === 'Check for Updates…');
}

test('manual menu check reports current version and errors, and can reopen a deferred release', async (t) => {
  const dialogs = [];
  const urls = [];
  const main = loadMainModule(t, {
    platform: 'darwin',
    dialog: { showMessageBox: async (_win, options) => {
      dialogs.push(options);
      return { response: dialogs.length === 4 ? 1 : 0 };
    } },
    shell: { openExternal: async url => urls.push(url) },
  });
  const check = readyUpdateMenu(main);
  main.__setDesktopUpdateCheckerForTest(() => ({ status: main.UPDATE_STATUS.UP_TO_DATE }));
  await check.click();
  assert.match(dialogs[0].message, /up to date/);
  main.__setDesktopUpdateCheckerForTest(() => { throw new Error('offline'); });
  await check.click();
  assert.equal(dialogs[1].type, 'warning');
  main.__setDesktopUpdateCheckerForTest(() => ({
    status: main.UPDATE_STATUS.UPDATE_AVAILABLE, latestVersion: '3.14.0', releaseUrl: 'https://example.com',
  }));
  await check.click();
  assert.deepEqual(urls, []);
  await check.click();
  assert.deepEqual(urls, [main.RELEASES_PAGE_URL]);
});

test('NSIS menu preserves downloads and offers confirmation again after Later without rechecking', async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-menu-nsis-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  fs.writeFileSync(path.join(dir, 'Uninstall Daily Stock Analysis.exe'), '');
  const updater = new EventEmitter();
  let checks = 0;
  updater.checkForUpdates = async () => {
    checks++;
    updater.emit('update-available', { version: '3.14.0' });
  };
  const prompts = [];
  const main = loadMainModule(t, {
    platform: 'win32',
    app: { isPackaged: true, getPath: () => path.join(dir, 'DSA.exe') },
    electronUpdater: updater,
    dialog: { showMessageBox: async (_win, options) => {
      prompts.push(options);
      return { response: 0 };
    } },
  });
  const check = readyUpdateMenu(main);
  await check.click();
  updater.emit('download-progress', { percent: 32 });
  await check.click();
  assert.match(prompts.at(-1).message, /Downloading/);
  assert.equal(prompts.at(-1).detail, 'DSA v3.12.0 → v3.14.0 (32%)');
  updater.emit('update-downloaded', { version: '3.14.0' });
  await main.__getIpcMainHandler('desktop:check-for-updates')();
  await check.click();
  assert.equal(checks, 1);
  assert.equal(prompts.filter(item => item.title === 'Update Downloaded').length, 2);
  assert.equal((await main.__getIpcMainHandler('desktop:get-update-state')()).status, 'update-downloaded');
});

test('parseSemver accepts stable and prerelease tags', (t) => {
  const mainModule = loadMainModule(t);

  assert.deepEqual(mainModule.parseSemver('v3.13.0-beta.2'), {
    major: 3,
    minor: 13,
    patch: 0,
    prerelease: ['beta', '2'],
  });
  assert.equal(mainModule.parseSemver('nightly-20260425'), null);
});

test('compareVersions follows semantic version ordering', (t) => {
  const mainModule = loadMainModule(t);

  assert.equal(mainModule.compareVersions('3.12.0', '3.13.0'), -1);
  assert.equal(mainModule.compareVersions('v3.13.0', '3.13.0'), 0);
  assert.equal(mainModule.compareVersions('3.13.0', '3.13.0-beta.1'), 1);
  assert.equal(mainModule.compareVersions('3.13.0-beta.2', '3.13.0-beta.10'), -1);
});

test('buildMainPageUrl includes desktop version and cache buster', (t) => {
  const mainModule = loadMainModule(t, {
    app: {
      getVersion: () => ' 3.17.1 ',
    },
  });

  assert.equal(
    mainModule.buildMainPageUrl(8123, 1234567890),
    'http://127.0.0.1:8123/?desktop_version=3.17.1&cache_bust=1234567890'
  );
});

test('buildMainPageUrl uses a connect host when provided', (t) => {
  const mainModule = loadMainModule(t, {
    app: {
      getVersion: () => '3.17.1',
    },
  });

  assert.equal(
    mainModule.buildMainPageUrl(8123, 1234567890, '192.168.1.9'),
    'http://192.168.1.9:8123/?desktop_version=3.17.1&cache_bust=1234567890'
  );
});

test('buildDesktopShareImageUrl restricts rendering to the configured backend record', (t) => {
  const mainModule = loadMainModule(t);

  assert.equal(
    mainModule.buildDesktopShareImageUrl('http://127.0.0.1:8123/?desktop_version=3.30.0', 17),
    'http://127.0.0.1:8123/api/v1/history/17/share-image-html'
  );
  assert.throws(
    () => mainModule.buildDesktopShareImageUrl(
      'http://example.com:8123/',
      17,
      'http://127.0.0.1:8123'
    ),
    /configured backend origin/
  );
  assert.equal(
    mainModule.buildDesktopShareImageUrl(
      'http://192.168.1.9:8123/',
      18,
      'http://192.168.1.9:8123'
    ),
    'http://192.168.1.9:8123/api/v1/history/18/share-image-html'
  );
  assert.throws(
    () => mainModule.buildDesktopShareImageUrl('http://127.0.0.1:8123/', 0),
    /Invalid share image record ID/
  );
});

test('renderDesktopShareImage captures the complete local poster and closes its window', async (t) => {
  const windows = [];
  function FakeRenderWindow(options) {
    const listeners = new Map();
    let destroyed = false;
    let executeCount = 0;
    const instance = {
      options,
      loadedUrl: '',
      contentSize: null,
      captureRect: null,
      webContents: {
        setWindowOpenHandler: () => undefined,
        on: (event, listener) => listeners.set(event, listener),
        executeJavaScript: async () => {
          executeCount += 1;
          return executeCount === 1
            ? { contentType: 'text/html', width: 1080, height: 1840 }
            : undefined;
        },
        capturePage: async (rect) => {
          instance.captureRect = rect;
          return {
            isEmpty: () => false,
            toPNG: () => Buffer.from('png-bytes'),
          };
        },
      },
      loadURL: async (url) => {
        instance.loadedUrl = url;
      },
      setContentSize: (width, height) => {
        instance.contentSize = [width, height];
      },
      isDestroyed: () => destroyed,
      destroy: () => {
        destroyed = true;
      },
    };
    windows.push(instance);
    return instance;
  }
  FakeRenderWindow.getAllWindows = () => [];

  const mainModule = loadMainModule(t, {
    browserWindow: FakeRenderWindow,
    platform: 'win32',
  });
  const sourceWindow = {
    isDestroyed: () => false,
    webContents: {
      getURL: () => 'http://127.0.0.1:8123/?desktop_version=3.30.0',
    },
  };

  const bytes = await mainModule.renderDesktopShareImage(29, {
    sourceWindow,
    BrowserWindowClass: FakeRenderWindow,
  });

  assert.equal(windows.length, 1);
  assert.equal('enableLargerThanScreen' in windows[0].options, false);
  assert.equal(windows[0].loadedUrl, 'http://127.0.0.1:8123/api/v1/history/29/share-image-html');
  assert.deepEqual(windows[0].contentSize, [1080, 1840]);
  assert.deepEqual(windows[0].captureRect, { x: 0, y: 0, width: 1080, height: 1840 });
  assert.equal(windows[0].isDestroyed(), true);
  assert.equal(Buffer.from(bytes).toString(), 'png-bytes');
});

test('renderDesktopShareImage enables larger-than-screen capture windows on macOS', async (t) => {
  const windows = [];
  function FakeRenderWindow(options) {
    let destroyed = false;
    let executeCount = 0;
    const instance = {
      options,
      webContents: {
        setWindowOpenHandler: () => undefined,
        on: () => undefined,
        executeJavaScript: async () => {
          executeCount += 1;
          return executeCount === 1
            ? { contentType: 'text/html', width: 1080, height: 4200 }
            : undefined;
        },
        capturePage: async () => ({
          isEmpty: () => false,
          toPNG: () => Buffer.from('mac-png'),
        }),
      },
      loadURL: async () => undefined,
      setContentSize: () => undefined,
      isDestroyed: () => destroyed,
      destroy: () => {
        destroyed = true;
      },
    };
    windows.push(instance);
    return instance;
  }
  FakeRenderWindow.getAllWindows = () => [];

  const mainModule = loadMainModule(t, {
    browserWindow: FakeRenderWindow,
    platform: 'darwin',
  });
  const sourceWindow = {
    isDestroyed: () => false,
    webContents: {
      getURL: () => 'http://127.0.0.1:8123/?desktop_version=3.30.0',
    },
  };

  await mainModule.renderDesktopShareImage(31, {
    sourceWindow,
    BrowserWindowClass: FakeRenderWindow,
  });

  assert.equal(windows.length, 1);
  assert.equal(windows[0].options.enableLargerThanScreen, true);
});

test('resolveDesktopConnectHost keeps desktop navigation local for public binds', (t) => {
  const mainModule = loadMainModule(t);

  assert.equal(mainModule.resolveDesktopConnectHost('0.0.0.0'), '127.0.0.1');
  assert.equal(mainModule.resolveDesktopConnectHost('::'), '::1');
  assert.equal(mainModule.resolveDesktopConnectHost('*'), '127.0.0.1');
  assert.equal(mainModule.resolveDesktopConnectHost('[::]'), '::1');
  assert.equal(mainModule.resolveDesktopConnectHost('[::1]'), '::1');
  assert.equal(mainModule.resolveDesktopConnectHost('192.168.1.9'), '192.168.1.9');
});

test('buildBackendEnvironment extends macOS GUI PATH with Homebrew CLI directories', (t) => {
  const mainModule = loadMainModule(t, { platform: 'darwin' });

  const env = mainModule.buildBackendEnvironment({
    envFile: '/tmp/dsa/.env',
    dbPath: '/tmp/dsa/data.db',
    logDir: '/tmp/dsa/logs',
    sourceEnv: {
      PATH: '/usr/bin:/bin:/usr/sbin:/sbin',
      CUSTOM_FLAG: 'kept',
    },
  });

  const entries = env.PATH.split(POSIX_PATH_DELIMITER);
  assert.deepEqual(entries.slice(0, 4), ['/usr/bin', '/bin', '/usr/sbin', '/sbin']);
  assert.ok(entries.includes('/opt/homebrew/bin'));
  assert.ok(entries.includes('/usr/local/bin'));
  assert.ok(entries.includes('/opt/homebrew/sbin'));
  assert.ok(entries.includes('/usr/local/sbin'));
  assert.equal(env.CUSTOM_FLAG, 'kept');
  assert.equal(env.DSA_DESKTOP_MODE, 'true');
  assert.equal(env.ENV_FILE, '/tmp/dsa/.env');
  assert.equal(env.DATABASE_PATH, '/tmp/dsa/data.db');
  assert.equal(env.LOG_DIR, '/tmp/dsa/logs');
  assert.equal(env.WEBUI_HOST, '127.0.0.1');
});

test('buildBackendEnvironment keeps non-macOS PATH unchanged', (t) => {
  const mainModule = loadMainModule(t, { platform: 'linux' });

  const env = mainModule.buildBackendEnvironment({
    envFile: '/tmp/dsa/.env',
    dbPath: '/tmp/dsa/data.db',
    logDir: '/tmp/dsa/logs',
    sourceEnv: {
      PATH: '/custom/bin:/usr/bin',
    },
  });

  assert.equal(env.PATH, '/custom/bin:/usr/bin');
});

test('buildBackendEnvironment pins WEBUI_PORT to the Electron-selected backend port', (t) => {
  const mainModule = loadMainModule(t, { platform: 'win32' });

  const env = mainModule.buildBackendEnvironment({
    envFile: 'C:\\Users\\user\\AppData\\Roaming\\Daily Stock Analysis\\.env',
    dbPath: 'C:\\Users\\user\\AppData\\Roaming\\Daily Stock Analysis\\data\\stock_analysis.db',
    logDir: 'C:\\Users\\user\\AppData\\Roaming\\Daily Stock Analysis\\logs',
    port: 8000,
    sourceEnv: {
      PATH: 'C:\\Windows\\System32',
      WEBUI_PORT: '18000',
    },
  });

  assert.equal(env.WEBUI_PORT, '8000');
  assert.equal(env.WEBUI_HOST, '127.0.0.1');
});

test('buildBackendEnvironment strips GITHUB_ACTIONS so desktop backend starts API server', (t) => {
  const mainModule = loadMainModule(t, { platform: 'darwin' });

  const env = mainModule.buildBackendEnvironment({
    envFile: '/tmp/dsa/.env',
    dbPath: '/tmp/dsa/data.db',
    logDir: '/tmp/dsa/logs',
    port: 8000,
    sourceEnv: {
      PATH: '/usr/bin:/bin',
      GITHUB_ACTIONS: 'true',
    },
  });

  assert.equal(Object.prototype.hasOwnProperty.call(env, 'GITHUB_ACTIONS'), false);
  assert.equal(env.DSA_DESKTOP_MODE, 'true');
});

test('resolveBackendBindHost reads WEBUI_HOST from env file', (t) => {
  const mainModule = loadMainModule(t, { platform: 'win32' });
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-host-'));
  t.after(() => fs.rmSync(tmpDir, { recursive: true, force: true }));
  const envPath = path.join(tmpDir, '.env');
  fs.writeFileSync(envPath, 'WEBUI_HOST=0.0.0.0 # allow LAN\nWEBUI_PORT=8000\n', 'utf-8');

  assert.equal(mainModule.readEnvFileValue(envPath, 'WEBUI_HOST'), '0.0.0.0');
  assert.equal(
    mainModule.resolveBackendBindHost({ envFile: envPath, sourceEnv: {} }),
    '0.0.0.0'
  );
});

test('resolveBackendBindHost expands WEBUI_HOST dotenv references', (t) => {
  const mainModule = loadMainModule(t, { platform: 'win32' });
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-host-'));
  t.after(() => fs.rmSync(tmpDir, { recursive: true, force: true }));
  const envPath = path.join(tmpDir, '.env');
  fs.writeFileSync(envPath, 'BIND_HOST=0.0.0.0\nWEBUI_HOST=${BIND_HOST}\n', 'utf-8');

  assert.equal(mainModule.readEnvFileValue(envPath, 'WEBUI_HOST', {}), '0.0.0.0');
  assert.equal(
    mainModule.resolveBackendBindHost({ envFile: envPath, sourceEnv: {} }),
    '0.0.0.0'
  );
});

test('resolveBackendBindHost handles quoted WEBUI_HOST with inline comment', (t) => {
  const mainModule = loadMainModule(t, { platform: 'win32' });
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-host-'));
  t.after(() => fs.rmSync(tmpDir, { recursive: true, force: true }));
  const envPath = path.join(tmpDir, '.env');
  fs.writeFileSync(envPath, 'WEBUI_HOST="0.0.0.0" # allow LAN\n', 'utf-8');

  assert.equal(mainModule.readEnvFileValue(envPath, 'WEBUI_HOST', {}), '0.0.0.0');
  assert.equal(
    mainModule.resolveBackendBindHost({ envFile: envPath, sourceEnv: {} }),
    '0.0.0.0'
  );
});

test('resolveBackendBindHost supports dotenv default expansion', (t) => {
  const mainModule = loadMainModule(t, { platform: 'win32' });
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-host-'));
  t.after(() => fs.rmSync(tmpDir, { recursive: true, force: true }));
  const envPath = path.join(tmpDir, '.env');
  fs.writeFileSync(envPath, 'WEBUI_HOST=${MISSING_HOST:-127.0.0.1}\n', 'utf-8');

  assert.equal(mainModule.readEnvFileValue(envPath, 'WEBUI_HOST', {}), '127.0.0.1');
  assert.equal(
    mainModule.resolveBackendBindHost({ envFile: envPath, sourceEnv: {} }),
    '127.0.0.1'
  );
});

test('resolveBackendBindHost keeps process WEBUI_HOST override ahead of env file', (t) => {
  const mainModule = loadMainModule(t, { platform: 'win32' });
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-host-'));
  t.after(() => fs.rmSync(tmpDir, { recursive: true, force: true }));
  const envPath = path.join(tmpDir, '.env');
  fs.writeFileSync(envPath, 'WEBUI_HOST=0.0.0.0\n', 'utf-8');

  assert.equal(
    mainModule.resolveBackendBindHost({
      envFile: envPath,
      sourceEnv: { WEBUI_HOST: '192.168.1.9' },
    }),
    '192.168.1.9'
  );
});

test('resolveBackendBindHost normalizes wildcard WEBUI_HOST values', (t) => {
  const mainModule = loadMainModule(t, { platform: 'win32' });
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-host-'));
  t.after(() => fs.rmSync(tmpDir, { recursive: true, force: true }));
  const envPath = path.join(tmpDir, '.env');
  fs.writeFileSync(envPath, 'WEBUI_HOST=*\n', 'utf-8');

  assert.equal(
    mainModule.resolveBackendBindHost({ envFile: envPath, sourceEnv: {} }),
    '0.0.0.0'
  );
  assert.equal(
    mainModule.resolveBackendBindHost({
      envFile: envPath,
      sourceEnv: { WEBUI_HOST: '[::]' },
    }),
    '::'
  );
});

test('buildBackendEnvironment injects env file WEBUI_HOST into backend process', (t) => {
  const mainModule = loadMainModule(t, { platform: 'win32' });
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-host-'));
  t.after(() => fs.rmSync(tmpDir, { recursive: true, force: true }));
  const envPath = path.join(tmpDir, '.env');
  fs.writeFileSync(envPath, 'BIND_HOST=0.0.0.0\nWEBUI_HOST=${BIND_HOST}\n', 'utf-8');

  const env = mainModule.buildBackendEnvironment({
    envFile: envPath,
    dbPath: 'C:\\Users\\user\\AppData\\Roaming\\Daily Stock Analysis\\data\\stock_analysis.db',
    logDir: 'C:\\Users\\user\\AppData\\Roaming\\Daily Stock Analysis\\logs',
    port: 8000,
    sourceEnv: {
      PATH: 'C:\\Windows\\System32',
    },
  });

  assert.equal(env.WEBUI_HOST, '0.0.0.0');
  assert.equal(env.WEBUI_PORT, '8000');
});

test('buildBackendEnvironment normalizes wildcard host for backend env', (t) => {
  const mainModule = loadMainModule(t, { platform: 'win32' });

  const wildcardEnv = mainModule.buildBackendEnvironment({
    envFile: '/tmp/dsa/.env',
    dbPath: '/tmp/dsa/data.db',
    logDir: '/tmp/dsa/logs',
    port: 8000,
    host: '*',
    sourceEnv: {},
  });
  const ipv6Env = mainModule.buildBackendEnvironment({
    envFile: '/tmp/dsa/.env',
    dbPath: '/tmp/dsa/data.db',
    logDir: '/tmp/dsa/logs',
    port: 8001,
    host: '[::]',
    sourceEnv: {},
  });

  assert.equal(wildcardEnv.WEBUI_HOST, '0.0.0.0');
  assert.equal(ipv6Env.WEBUI_HOST, '::');
});

test('buildBackendArgs passes resolved host to main.py', (t) => {
  const mainModule = loadMainModule(t, { platform: 'win32' });

  assert.deepEqual(mainModule.buildBackendArgs({ host: '0.0.0.0', port: 8123 }), [
    '--serve-only',
    '--host',
    '0.0.0.0',
    '--port',
    '8123',
  ]);
});

test('buildBackendArgs normalizes wildcard hosts before spawning main.py', (t) => {
  const mainModule = loadMainModule(t, { platform: 'win32' });

  assert.deepEqual(mainModule.buildBackendArgs({ host: '*', port: 8123 }), [
    '--serve-only',
    '--host',
    '0.0.0.0',
    '--port',
    '8123',
  ]);
  assert.deepEqual(mainModule.buildBackendArgs({ host: '[::]', port: 8124 }), [
    '--serve-only',
    '--host',
    '::',
    '--port',
    '8124',
  ]);
});

test('findAvailablePort listens on requested bind host', async (t) => {
  let listenedHost = '';
  const fakeNet = {
    createServer: () => {
      const server = new EventEmitter();
      server.listen = (_port, host) => {
        listenedHost = host;
        process.nextTick(() => server.emit('listening'));
      };
      server.close = (callback) => {
        if (callback) {
          callback();
        }
      };
      return server;
    },
  };
  const mainModule = loadMainModule(t, { platform: 'win32', net: fakeNet });

  const port = await mainModule.findAvailablePort(8123, 8123, '0.0.0.0');

  assert.equal(port, 8123);
  assert.equal(listenedHost, '0.0.0.0');
});

test('findAvailablePort normalizes wildcard bind hosts before listening', async (t) => {
  const listenedHosts = [];
  const fakeNet = {
    createServer: () => {
      const server = new EventEmitter();
      server.listen = (_port, host) => {
        listenedHosts.push(host);
        process.nextTick(() => server.emit('listening'));
      };
      server.close = (callback) => {
        if (callback) {
          callback();
        }
      };
      return server;
    },
  };
  const mainModule = loadMainModule(t, { platform: 'win32', net: fakeNet });

  await mainModule.findAvailablePort(8123, 8123, '*');
  await mainModule.findAvailablePort(8124, 8124, '[::]');

  assert.deepEqual(listenedHosts, ['0.0.0.0', '::']);
});

test('startBackend passes WEBUI_HOST from env file to backend args and env', (t) => {
  const previousWebuiHost = process.env.WEBUI_HOST;
  delete process.env.WEBUI_HOST;
  t.after(() => {
    if (previousWebuiHost === undefined) {
      delete process.env.WEBUI_HOST;
    } else {
      process.env.WEBUI_HOST = previousWebuiHost;
    }
  });
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-host-'));
  t.after(() => fs.rmSync(tmpDir, { recursive: true, force: true }));
  const envPath = path.join(tmpDir, '.env');
  fs.writeFileSync(envPath, 'BIND_HOST=0.0.0.0\nWEBUI_HOST=${BIND_HOST}\n', 'utf-8');
  const spawned = [];
  const fakeBackendProcess = new EventEmitter();
  fakeBackendProcess.stdout = new EventEmitter();
  fakeBackendProcess.stderr = new EventEmitter();
  fakeBackendProcess.exitCode = null;
  fakeBackendProcess.signalCode = null;
  fakeBackendProcess.kill = () => true;
  const mainModule = loadMainModule(t, {
    platform: 'win32',
    childProcess: {
      spawn: (command, args, options) => {
        spawned.push({ command, args, options });
        return fakeBackendProcess;
      },
    },
  });
  t.after(() => mainModule.__setBackendProcessForTest(null));

  mainModule.startBackend({
    port: 8123,
    envFile: envPath,
    dbPath: path.join(tmpDir, 'stock_analysis.db'),
    logDir: path.join(tmpDir, 'logs'),
  });

  assert.equal(spawned.length, 1);
  assert.deepEqual(spawned[0].args.slice(-5), [
    '--serve-only',
    '--host',
    '0.0.0.0',
    '--port',
    '8123',
  ]);
  assert.equal(spawned[0].options.env.WEBUI_HOST, '0.0.0.0');
});

test('extendMacDesktopBackendPath preserves existing order and avoids duplicates', (t) => {
  const mainModule = loadMainModule(t, { platform: 'darwin' });

  const extended = mainModule.extendMacDesktopBackendPath(
    '/opt/homebrew/bin:/custom/bin:/usr/bin:/custom/bin'
  );
  const entries = extended.split(POSIX_PATH_DELIMITER);

  assert.deepEqual(entries.slice(0, 3), ['/opt/homebrew/bin', '/custom/bin', '/usr/bin']);
  assert.equal(entries.filter((entry) => entry === '/opt/homebrew/bin').length, 1);
  assert.equal(entries.filter((entry) => entry === '/custom/bin').length, 1);
  assert.ok(entries.includes('/usr/local/bin'));
  assert.ok(entries.includes('/bin'));
  assert.ok(entries.includes('/usr/sbin'));
  assert.ok(entries.includes('/sbin'));
});

test('extractReleaseMetadata ignores releases without semver tags', (t) => {
  const mainModule = loadMainModule(t);

  assert.equal(
    mainModule.extractReleaseMetadata({
      tag_name: 'desktop-latest',
      html_url: 'https://github.com/ZhuLinsen/daily_stock_analysis/releases/tag/desktop-latest',
    }),
    null
  );
});

test('evaluateReleaseUpdate reports update-available when release is newer', (t) => {
  const mainModule = loadMainModule(t);
  const state = mainModule.evaluateReleaseUpdate({
    currentVersion: '3.12.0',
    release: {
      tag_name: 'v3.13.0',
      html_url: 'https://github.com/ZhuLinsen/daily_stock_analysis/releases/tag/v3.13.0',
      published_at: '2026-04-25T01:00:00Z',
      name: 'v3.13.0',
    },
    checkedAt: '2026-04-25T01:02:00Z',
  });

  assert.equal(state.status, mainModule.UPDATE_STATUS.UPDATE_AVAILABLE);
  assert.equal(state.currentVersion, '3.12.0');
  assert.equal(state.latestVersion, '3.13.0');
  assert.equal(state.releaseUrl, 'https://github.com/ZhuLinsen/daily_stock_analysis/releases/tag/v3.13.0');
  assert.equal(state.checkedAt, '2026-04-25T01:02:00Z');
  assert.equal(state.publishedAt, '2026-04-25T01:00:00Z');
  assert.match(state.message, /发现新版本 3\.13\.0/);
});

test('evaluateReleaseUpdate reports up-to-date when version is current', (t) => {
  const mainModule = loadMainModule(t);
  const state = mainModule.evaluateReleaseUpdate({
    currentVersion: '3.13.0',
    release: {
      tag_name: 'v3.13.0',
      html_url: 'https://github.com/ZhuLinsen/daily_stock_analysis/releases/tag/v3.13.0',
    },
    checkedAt: '2026-04-25T01:02:00Z',
  });

  assert.equal(state.status, mainModule.UPDATE_STATUS.UP_TO_DATE);
  assert.equal(state.latestVersion, '3.13.0');
  assert.equal(state.releaseUrl, 'https://github.com/ZhuLinsen/daily_stock_analysis/releases/tag/v3.13.0');
  assert.equal(state.checkedAt, '2026-04-25T01:02:00Z');
  assert.equal(state.publishedAt, '');
});

test('evaluateReleaseUpdate reports error when current version is invalid', (t) => {
  const mainModule = loadMainModule(t);
  const state = mainModule.evaluateReleaseUpdate({
    currentVersion: 'build-20260425',
    release: {
      tag_name: 'v3.13.0',
      html_url: 'https://github.com/ZhuLinsen/daily_stock_analysis/releases/tag/v3.13.0',
    },
    checkedAt: '2026-04-25T01:02:00Z',
  });

  assert.equal(state.status, mainModule.UPDATE_STATUS.ERROR);
  assert.match(state.message, /不是有效的语义化版本/);
});

test('checkForDesktopUpdates delegates to release fetcher', async (t) => {
  const mainModule = loadMainModule(t);
  const state = await mainModule.checkForDesktopUpdates({
    currentVersion: '3.12.0',
    fetchLatestRelease: async () => ({
      tag_name: 'v3.13.0',
      html_url: '',
    }),
  });

  assert.equal(state.status, mainModule.UPDATE_STATUS.UPDATE_AVAILABLE);
  assert.equal(state.releaseUrl, mainModule.RELEASES_PAGE_URL);
});

test('sanitizeReleaseUrl falls back for non-release links', (t) => {
  const mainModule = loadMainModule(t);

  assert.equal(
    mainModule.sanitizeReleaseUrl('https://example.com/not-allowed'),
    mainModule.RELEASES_PAGE_URL
  );
  assert.equal(
    mainModule.sanitizeReleaseUrl(
      `https://github.com/${mainModule.GITHUB_OWNER}/${mainModule.GITHUB_REPO}/releases/tag/v3.13.0`
    ),
    `https://github.com/${mainModule.GITHUB_OWNER}/${mainModule.GITHUB_REPO}/releases/tag/v3.13.0`
  );
});

test('fetchLatestReleaseJson rejects when response stream errors', async (t) => {
  const mainModule = loadMainModule(t);
  const response = new EventEmitter();
  response.statusCode = 200;
  response.complete = false;
  let destroyed = false;

  const request = () => {
    const req = new EventEmitter();
    req.destroyed = false;
    req.setTimeout = () => undefined;
    req.destroy = () => {
      destroyed = true;
      req.destroyed = true;
    };
    req.end = () => {
      process.nextTick(() => {
        request.onResponse(response);
        response.emit('error', new Error('stream failed'));
      });
    };
    return req;
  };
  request.onResponse = () => undefined;

  const pending = mainModule.fetchLatestReleaseJson({
    request: (_url, _options, onResponse) => {
      request.onResponse = onResponse;
      return request();
    },
  });

  await assert.rejects(pending, /stream failed/);
  assert.equal(destroyed, true);
});

test('auto download prompt falls back to error when install path fails', async (t) => {
  const updaterEvents = {};
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa desktop updater '));
  const exeDir = path.join(tempRoot, 'app');
  const userDataDir = path.join(tempRoot, 'userData');
  const exePath = path.join(exeDir, 'Daily Stock Analysis.exe');
  const uninstallPath = path.join(exeDir, 'Uninstall Daily Stock Analysis.exe');
  const envFile = path.join(exeDir, '.env');
  const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');
  const originalRemove = fs.rmSync;
  let quitAndInstallArgs = null;
  const fakeUpdater = {
    autoDownload: true,
    autoInstallOnAppQuit: false,
    on: (event, handler) => {
      updaterEvents[event] = handler;
    },
    checkForUpdates: async () => {
      if (typeof updaterEvents['update-downloaded'] === 'function') {
        await updaterEvents['update-downloaded']({
          version: 'v3.13.0',
          releaseDate: '2026-04-25T01:00:00Z',
          releaseName: 'v3.13.0',
        });
      }
    },
    quitAndInstall: (...args) => {
      quitAndInstallArgs = args;
      throw new Error('安装进程启动失败');
    },
  };

  const mainModule = loadMainModule(t, {
    dialog: {
      showMessageBox: async () => ({ response: 1 }),
    },
    electronUpdater: fakeUpdater,
    platform: 'win32',
    app: {
      isPackaged: true,
      getPath: (name) => {
        if (name === 'exe') {
          return exePath;
        }
        return userDataDir;
      },
    },
  });

  fs.mkdirSync(exeDir, { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(envFile, 'RUN_MODE=desktop\n');
  fs.writeFileSync(uninstallPath, '');

  mainModule.__setMainWindowForTest({
    isDestroyed: () => false,
    webContents: {
      send: () => undefined,
    },
  });

  await mainModule.__getIpcMainHandler('desktop:check-for-updates')();
  let state = await mainModule.__getIpcMainHandler('desktop:get-update-state')();
  for (let idx = 0; idx < 12 && state.status !== mainModule.UPDATE_STATUS.ERROR; idx += 1) {
    await new Promise((resolve) => {
      setTimeout(resolve, 30);
    });
    state = await mainModule.__getIpcMainHandler('desktop:get-update-state')();
  }

  assert.equal(state.status, mainModule.UPDATE_STATUS.ERROR);
  assert.match(state.message, /更新安装失败/);
  assert.equal(state.updateMode, mainModule.UPDATE_MODE.AUTO);
  assert.deepEqual(quitAndInstallArgs, [true, true]);
  assert.equal(fakeUpdater.installDirectory, exeDir);
  assert.equal(fs.existsSync(backupRoot), false);
  assert.equal(fs.existsSync(path.join(backupRoot, 'runtime-state.json')), false);

  t.after(() => {
    originalRemove(tempRoot, { recursive: true, force: true });
  });
});

test('auto update backup copies Screening hotspot detail directories recursively', async (t) => {
  const updaterEvents = {};
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa desktop updater details '));
  const exeDir = path.join(tempRoot, 'app');
  const userDataDir = path.join(tempRoot, 'userData');
  const exePath = path.join(exeDir, 'Daily Stock Analysis.exe');
  const uninstallPath = path.join(exeDir, 'Uninstall Daily Stock Analysis.exe');
  const detailRelativePath = path.join('data', 'screening', 'hotspot_details');
  const detailFileRelativePath = path.join(detailRelativePath, 'ai-compute.json');
  const detailFile = path.join(exeDir, detailFileRelativePath);
  const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');
  let quitAndInstallArgs = null;
  const fakeUpdater = {
    autoDownload: true,
    autoInstallOnAppQuit: false,
    on: (event, handler) => {
      updaterEvents[event] = handler;
    },
    checkForUpdates: async () => {
      if (typeof updaterEvents['update-downloaded'] === 'function') {
        updaterEvents['update-downloaded']({
          version: 'v3.13.0',
          releaseDate: '2026-04-25T01:00:00Z',
          releaseName: 'v3.13.0',
        });
      }
    },
    quitAndInstall: (...args) => {
      quitAndInstallArgs = args;
    },
  };

  const mainModule = loadMainModule(t, {
    dialog: {
      showMessageBox: async () => ({ response: 1 }),
    },
    electronUpdater: fakeUpdater,
    platform: 'win32',
    app: {
      isPackaged: true,
      getPath: (name) => {
        if (name === 'exe') {
          return exePath;
        }
        return userDataDir;
      },
    },
  });

  fs.mkdirSync(path.dirname(detailFile), { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(uninstallPath, '');
  fs.writeFileSync(detailFile, '{"topic":"AI算力"}\n', 'utf-8');

  mainModule.__setMainWindowForTest({
    isDestroyed: () => false,
    webContents: {
      send: () => undefined,
    },
  });

  await mainModule.__getIpcMainHandler('desktop:check-for-updates')();
  for (let idx = 0; idx < 12 && !quitAndInstallArgs; idx += 1) {
    await new Promise((resolve) => {
      setTimeout(resolve, 30);
    });
  }

  assert.deepEqual(quitAndInstallArgs, [true, true]);
  assert.equal(fs.readFileSync(path.join(backupRoot, detailFileRelativePath), 'utf-8'), '{"topic":"AI算力"}\n');
  assert.ok(JSON.parse(fs.readFileSync(path.join(backupRoot, 'runtime-state.json'), 'utf-8')).files.includes(detailRelativePath));

  t.after(() => {
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });
});

test('desktop update backup list includes WAL and SHM artifacts', (t) => {
  const mainModule = loadMainModule(t);
  const files = mainModule.DESKTOP_UPDATE_RUNTIME_RELATIVE_FILES || [];
  assert.equal(Array.isArray(files), true);
  assert.ok(files.includes('portfolio-preferences.json'));
  assert.ok(files.includes(path.join('data', 'stock_analysis.db')));
  assert.ok(files.includes(path.join('data', 'stock_analysis.db-wal')));
  assert.ok(files.includes(path.join('data', 'stock_analysis.db-shm')));
  assert.ok(files.includes(path.join('logs', 'desktop.log')));
});

test('desktop update backup list preserves Screening caches', (t) => {
  const mainModule = loadMainModule(t);
  const files = mainModule.DESKTOP_UPDATE_RUNTIME_RELATIVE_FILES || [];
  assert.ok(files.includes(path.join('data', 'screening', 'hotspots.json')));
  assert.ok(files.includes(path.join('data', 'screening', 'hotspot.history.jsonl')));
  assert.ok(files.includes(path.join('data', 'screening', 'hotspot_details')));
  assert.ok(files.includes(path.join('data', 'screening', 'snapshot.last_good.json')));
  assert.ok(files.includes(path.join('data', 'screening', 'daily_history')));
  assert.ok(files.includes(path.join('data', 'screening', 'industry_provider_cache')));
});

test('desktop update backup and restore preserve generation and Agent backend env keys', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-env-backup-'));
  const appDir = path.join(tempRoot, 'app');
  const userDataDir = path.join(tempRoot, 'userData');
  const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');
  const envPath = path.join(appDir, '.env');
  const envContent = [
    'GENERATION_BACKEND=codex_cli',
    'GENERATION_FALLBACK_BACKEND=litellm',
    'CODEX_CLI_PRESET=codex',
    'AGENT_BACKEND=codex_app_server',
    'AGENT_GENERATION_BACKEND=codex_cli',
    '',
  ].join('\n');
  let currentVersion = '3.12.0';

  fs.mkdirSync(appDir, { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(path.join(appDir, 'Uninstall Daily Stock Analysis.exe'), '');
  fs.writeFileSync(envPath, envContent, 'utf-8');

  const mainModule = loadMainModule(t, {
    platform: 'win32',
    app: {
      isPackaged: true,
      getPath: (name) => {
        if (name === 'exe') {
          return path.join(appDir, 'Daily Stock Analysis.exe');
        }
        return userDataDir;
      },
      getVersion: () => currentVersion,
    },
  });

  assert.equal(mainModule.readEnvFileValue(envPath, 'AGENT_BACKEND'), 'codex_app_server');

  t.after(() => {
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  mainModule.backupPackagedRuntimeState();
  assert.equal(fs.readFileSync(path.join(backupRoot, '.env'), 'utf-8'), envContent);
  assert.ok(JSON.parse(fs.readFileSync(path.join(backupRoot, 'runtime-state.json'), 'utf-8')).files.includes('.env'));

  fs.writeFileSync(envPath, 'GENERATION_BACKEND=litellm\n', 'utf-8');
  currentVersion = '3.13.0';
  const restoreResult = mainModule.restorePackagedRuntimeStateFromBackup();

  assert.deepEqual(restoreResult.failed, []);
  assert.ok(restoreResult.restored.includes('.env'));
  assert.equal(fs.readFileSync(envPath, 'utf-8'), envContent);
  assert.equal(fs.existsSync(backupRoot), false);
});

test('desktop update backup and restore preserve Screening detail directories recursively', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-dir-backup-'));
  const appDir = path.join(tempRoot, 'app');
  const userDataDir = path.join(tempRoot, 'userData');
  const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');
  const detailRelativePath = path.join('data', 'screening', 'hotspot_details');
  const topicDetailPath = path.join(appDir, detailRelativePath, 'AI算力', 'detail.json');
  const nestedDetailPath = path.join(appDir, detailRelativePath, 'AI算力', 'events', 'latest.json');
  let currentVersion = '3.12.0';

  fs.mkdirSync(path.dirname(nestedDetailPath), { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(path.join(appDir, 'Uninstall Daily Stock Analysis.exe'), '');
  fs.writeFileSync(topicDetailPath, '{"topic":"AI算力"}\n', 'utf-8');
  fs.writeFileSync(nestedDetailPath, '{"events":1}\n', 'utf-8');

  const mainModule = loadMainModule(t, {
    platform: 'win32',
    app: {
      isPackaged: true,
      getPath: (name) => {
        if (name === 'exe') {
          return path.join(appDir, 'Daily Stock Analysis.exe');
        }
        return userDataDir;
      },
      getVersion: () => currentVersion,
    },
  });

  t.after(() => {
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  mainModule.backupPackagedRuntimeState();
  assert.equal(fs.readFileSync(path.join(backupRoot, detailRelativePath, 'AI算力', 'detail.json'), 'utf-8'), '{"topic":"AI算力"}\n');
  assert.equal(fs.readFileSync(path.join(backupRoot, detailRelativePath, 'AI算力', 'events', 'latest.json'), 'utf-8'), '{"events":1}\n');
  assert.ok(
    JSON.parse(fs.readFileSync(path.join(backupRoot, 'runtime-state.json'), 'utf-8')).files.includes(detailRelativePath)
  );

  fs.rmSync(path.join(appDir, detailRelativePath), { recursive: true, force: true });
  currentVersion = '3.13.0';
  const restoreResult = mainModule.restorePackagedRuntimeStateFromBackup();

  assert.deepEqual(restoreResult.failed, []);
  assert.ok(restoreResult.restored.includes(detailRelativePath));
  assert.equal(fs.readFileSync(topicDetailPath, 'utf-8'), '{"topic":"AI算力"}\n');
  assert.equal(fs.readFileSync(nestedDetailPath, 'utf-8'), '{"events":1}\n');
  assert.equal(fs.existsSync(backupRoot), false);
});

function runPythonSqliteHelper(script, args) {
  const isHostWindows = path.sep === '\\' || process.env.OS === 'Windows_NT';
  const candidates = isHostWindows ? ['python', 'python3'] : ['python3', 'python'];
  for (const bin of candidates) {
    try {
      return execFileSync(bin, ['-c', script, ...args], {
        encoding: 'utf-8',
        stdio: 'pipe',
        windowsHide: true,
      });
    } catch (error) {
      if (error && (error.code === 'ENOENT' || (isHostWindows && error.status === 9009))) {
        continue;
      }
      throw error;
    }
  }
  throw new Error('python3/python with sqlite3 is required for SQLite WAL migration tests');
}

function createRealSqliteWalFixture({
  scratchRoot,
  legacyDbPath,
  baselineCode = '600519',
  baselineSummary = 'baseline-record',
  walCode = '000001',
  walSummary = 'committed-in-wal-only',
  targetDbPath = '',
  targetCode = '',
  targetSummary = '',
}) {
  const script = `
import os, shutil, sqlite3, sys
scratch, legacy_db, b_code, b_sum, w_code, w_sum, target_db, t_code, t_sum = sys.argv[1:10]
work = os.path.join(scratch, '_seed_sqlite')
shutil.rmtree(work, ignore_errors=True)
os.makedirs(work, exist_ok=True)
seed_db = os.path.join(work, 'seed.db')

conn = sqlite3.connect(seed_db)
conn.execute('PRAGMA journal_mode=WAL')
conn.execute('PRAGMA wal_autocheckpoint=0')
conn.execute('CREATE TABLE analysis_history (code TEXT PRIMARY KEY, summary TEXT NOT NULL)')
conn.execute('INSERT INTO analysis_history(code, summary) VALUES (?, ?)', (b_code, b_sum))
conn.commit()
conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
conn.close()

if target_db:
    os.makedirs(os.path.dirname(target_db), exist_ok=True)
    shutil.copy2(seed_db, target_db)
    tconn = sqlite3.connect(target_db)
    tconn.execute('PRAGMA journal_mode=DELETE')
    if t_code:
        tconn.execute('INSERT OR REPLACE INTO analysis_history(code, summary) VALUES (?, ?)', (t_code, t_sum))
    tconn.commit()
    tconn.close()

conn_wal = sqlite3.connect(seed_db)
conn_wal.execute('PRAGMA journal_mode=WAL')
conn_wal.execute('PRAGMA wal_autocheckpoint=0')
conn_wal.execute('INSERT OR REPLACE INTO analysis_history(code, summary) VALUES (?, ?)', (w_code, w_sum))
conn_wal.commit()

wal_path = seed_db + '-wal'
assert os.path.isfile(wal_path) and os.path.getsize(wal_path) > 0
os.makedirs(os.path.dirname(legacy_db), exist_ok=True)
shutil.copy2(seed_db, legacy_db)
shutil.copy2(wal_path, legacy_db + '-wal')
shm_path = seed_db + '-shm'
if os.path.isfile(shm_path):
    shutil.copy2(shm_path, legacy_db + '-shm')
conn_wal.close()
shutil.rmtree(work, ignore_errors=True)
`;
  runPythonSqliteHelper(script, [
    scratchRoot,
    legacyDbPath,
    baselineCode,
    baselineSummary,
    walCode,
    walSummary,
    targetDbPath,
    targetCode,
    targetSummary,
  ]);
}

function createRealSqliteHotJournalFixture({ scratchRoot, legacyDbPath }) {
  const script = `
import os, shutil, sqlite3, sys
scratch_root, legacy_db = sys.argv[1:3]
work = os.path.join(scratch_root, '_sqlite_hot_journal_seed')
if os.path.exists(work):
    shutil.rmtree(work)
os.makedirs(work, exist_ok=True)
seed_db = os.path.join(work, 'seed.db')

conn = sqlite3.connect(seed_db, isolation_level=None)
try:
    conn.execute('PRAGMA page_size=4096')
    conn.execute('PRAGMA journal_mode=DELETE')
    conn.execute('CREATE TABLE analysis_history (code TEXT PRIMARY KEY, summary TEXT NOT NULL)')
    conn.execute('CREATE TABLE padding_blob (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)')
    conn.execute("INSERT INTO analysis_history(code, summary) VALUES ('600519', 'committed-before-crash')")
    conn.execute('PRAGMA cache_size=1')
    conn.execute('BEGIN IMMEDIATE')
    conn.execute("UPDATE analysis_history SET summary = 'uncommitted-dirty-write' WHERE code = '600519'")
    conn.execute("INSERT INTO analysis_history(code, summary) VALUES ('999999', 'uncommitted-ghost-row')")
    big_payload = 'X' * 3500
    for idx in range(40):
        conn.execute('INSERT INTO padding_blob(id, payload) VALUES (?, ?)', (idx, big_payload))
    journal_path = seed_db + '-journal'
    assert os.path.isfile(journal_path) and os.path.getsize(journal_path) > 0
    os.makedirs(os.path.dirname(legacy_db), exist_ok=True)
    shutil.copy2(seed_db, legacy_db)
    shutil.copy2(journal_path, legacy_db + '-journal')
    conn.execute('ROLLBACK')
finally:
    conn.close()
shutil.rmtree(work, ignore_errors=True)
`;
  runPythonSqliteHelper(script, [scratchRoot, legacyDbPath]);
}

function readRealSqliteRowsAndIntegrity(dbPath) {
  const script = `
import json, sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
try:
    integrity = conn.execute('PRAGMA integrity_check').fetchone()[0]
    rows = conn.execute('SELECT code, summary FROM analysis_history ORDER BY code').fetchall()
    print(json.dumps({'integrity': integrity, 'rows': rows}))
finally:
    conn.close()
`;
  return JSON.parse(runPythonSqliteHelper(script, [dbPath]).trim());
}

test('macOS packaged runtime state uses userData and migrates old app bundle files', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-macos-migrate-'));
  const oldAppDir = path.join(tempRoot, 'Daily Stock Analysis.app', 'Contents', 'MacOS');
  const userDataDir = path.join(tempRoot, 'userData');
  const exePath = path.join(oldAppDir, 'Daily Stock Analysis');
  const oldDbPath = path.join(oldAppDir, 'data', 'stock_analysis.db');
  const oldLogPath = path.join(oldAppDir, 'logs', 'desktop.log');
  const oldHotspotDetailPath = path.join(oldAppDir, 'data', 'screening', 'hotspot_details', 'AI算力', 'detail.json');

  fs.mkdirSync(path.dirname(oldDbPath), { recursive: true });
  fs.mkdirSync(path.dirname(oldLogPath), { recursive: true });
  fs.mkdirSync(path.dirname(oldHotspotDetailPath), { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(exePath, '');
  fs.writeFileSync(path.join(oldAppDir, '.env'), 'OPENAI_API_KEY=old-key\n', 'utf-8');
  createRealSqliteWalFixture({
    scratchRoot: tempRoot,
    legacyDbPath: oldDbPath,
    baselineCode: '600519',
    baselineSummary: 'baseline-record',
    walCode: '000001',
    walSummary: 'committed-in-wal-only',
  });
  fs.writeFileSync(oldLogPath, 'old-log\n', 'utf-8');
  fs.writeFileSync(oldHotspotDetailPath, '{"topic":"AI算力"}\n', 'utf-8');

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    app: {
      isPackaged: true,
      getPath: (name) => {
        if (name === 'exe') {
          return exePath;
        }
        return userDataDir;
      },
    },
  });

  t.after(() => {
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  const migrationResult = mainModule.migrateMacPackagedRuntimeState();
  assert.equal(mainModule.resolveAppDir(), userDataDir);
  assert.deepEqual(migrationResult.failed, []);
  assert.deepEqual(
    [...migrationResult.migrated].sort(),
    [
      '.env',
      path.join('data', 'stock_analysis.db'),
      path.join('data', 'screening', 'hotspot_details'),
      path.join('logs', 'desktop.log'),
    ].sort()
  );
  assert.equal(fs.readFileSync(path.join(userDataDir, '.env'), 'utf-8'), 'OPENAI_API_KEY=old-key\n');
  const migratedDbPath = path.join(userDataDir, 'data', 'stock_analysis.db');
  assert.equal(fs.existsSync(migratedDbPath), true);
  assert.equal(fs.existsSync(`${migratedDbPath}-wal`), false);
  assert.equal(fs.existsSync(`${migratedDbPath}-shm`), false);
  assert.equal(fs.existsSync(`${migratedDbPath}-journal`), false);
  const dbCheck = readRealSqliteRowsAndIntegrity(migratedDbPath);
  assert.equal(dbCheck.integrity, 'ok');
  assert.deepEqual(dbCheck.rows, [
    ['000001', 'committed-in-wal-only'],
    ['600519', 'baseline-record'],
  ]);
  assert.equal(
    fs.readFileSync(path.join(userDataDir, 'data', 'screening', 'hotspot_details', 'AI算力', 'detail.json'), 'utf-8'),
    '{"topic":"AI算力"}\n'
  );
  assert.equal(fs.readFileSync(path.join(userDataDir, 'logs', 'desktop.log'), 'utf-8'), 'old-log\n');
});

test('macOS runtime migration skips entire legacy SQLite family when target DB exists', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-macos-wal-skip-'));
  const oldAppDir = path.join(tempRoot, 'Daily Stock Analysis.app', 'Contents', 'MacOS');
  const userDataDir = path.join(tempRoot, 'userData');
  const exePath = path.join(oldAppDir, 'Daily Stock Analysis');
  const oldDbPath = path.join(oldAppDir, 'data', 'stock_analysis.db');
  const targetDbPath = path.join(userDataDir, 'data', 'stock_analysis.db');

  fs.mkdirSync(oldAppDir, { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(exePath, '');
  createRealSqliteWalFixture({
    scratchRoot: tempRoot,
    legacyDbPath: oldDbPath,
    baselineCode: '600519',
    baselineSummary: 'baseline-record',
    walCode: '600519',
    walSummary: 'stale-legacy-wal-overwrite',
    targetDbPath,
    targetCode: '600519',
    targetSummary: 'newer-target-analysis',
  });

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    app: {
      isPackaged: true,
      getPath: (name) => {
        if (name === 'exe') {
          return exePath;
        }
        return userDataDir;
      },
    },
  });

  t.after(() => {
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  const migrationResult = mainModule.migrateMacPackagedRuntimeState();
  assert.deepEqual(migrationResult.migrated, []);
  assert.deepEqual(migrationResult.failed, []);
  assert.ok(migrationResult.skipped.includes(path.join('data', 'stock_analysis.db')));
  assert.ok(migrationResult.skipped.includes(path.join('data', 'stock_analysis.db-wal')));
  assert.equal(fs.existsSync(`${targetDbPath}-wal`), false);
  assert.equal(fs.existsSync(`${targetDbPath}-shm`), false);
  assert.equal(fs.existsSync(`${targetDbPath}-journal`), false);
  const dbCheck = readRealSqliteRowsAndIntegrity(targetDbPath);
  assert.equal(dbCheck.integrity, 'ok');
  assert.deepEqual(dbCheck.rows, [['600519', 'newer-target-analysis']]);
});

test('macOS runtime migration reports corrupt legacy SQLite DB cleanly without leaving temp files', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-macos-corrupt-'));
  const oldAppDir = path.join(tempRoot, 'Daily Stock Analysis.app', 'Contents', 'MacOS');
  const userDataDir = path.join(tempRoot, 'userData');
  const exePath = path.join(oldAppDir, 'Daily Stock Analysis');
  const oldDbPath = path.join(oldAppDir, 'data', 'stock_analysis.db');

  fs.mkdirSync(path.dirname(oldDbPath), { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(exePath, '');
  fs.writeFileSync(oldDbPath, 'not-a-valid-sqlite-database', 'utf-8');

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    app: {
      isPackaged: true,
      getPath: (name) => {
        if (name === 'exe') {
          return exePath;
        }
        return userDataDir;
      },
    },
  });

  t.after(() => {
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  const migrationResult = mainModule.migrateMacPackagedRuntimeState();
  assert.deepEqual(migrationResult.migrated, []);
  assert.equal(migrationResult.failed.length, 1);
  assert.ok(migrationResult.failed[0].includes(path.join('data', 'stock_analysis.db')));
  assert.equal(fs.existsSync(path.join(userDataDir, 'data', 'stock_analysis.db')), false);
  const dataDir = path.join(userDataDir, 'data');
  if (fs.existsSync(dataDir)) {
    assert.deepEqual(fs.readdirSync(dataDir), []);
  }
});

test('macOS runtime migration fails closed on orphaned target SQLite sidecar without main DB', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-macos-orphan-sidecar-'));
  const oldAppDir = path.join(tempRoot, 'Daily Stock Analysis.app', 'Contents', 'MacOS');
  const userDataDir = path.join(tempRoot, 'userData');
  const exePath = path.join(oldAppDir, 'Daily Stock Analysis');
  const oldDbPath = path.join(oldAppDir, 'data', 'stock_analysis.db');
  const targetDataDir = path.join(userDataDir, 'data');
  const orphanWalPath = path.join(targetDataDir, 'stock_analysis.db-wal');

  fs.mkdirSync(oldAppDir, { recursive: true });
  fs.mkdirSync(targetDataDir, { recursive: true });
  fs.writeFileSync(exePath, '');
  createRealSqliteWalFixture({
    scratchRoot: tempRoot,
    legacyDbPath: oldDbPath,
    baselineCode: '600519',
    baselineSummary: 'baseline-record',
    walCode: '000001',
    walSummary: 'committed-in-wal-only',
  });
  fs.writeFileSync(orphanWalPath, 'orphaned-wal-bytes', 'utf-8');

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    app: {
      isPackaged: true,
      getPath: (name) => (name === 'exe' ? exePath : userDataDir),
    },
  });

  t.after(() => {
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  const migrationResult = mainModule.migrateMacPackagedRuntimeState();
  assert.deepEqual(migrationResult.migrated, []);
  assert.equal(migrationResult.failed.length, 1);
  assert.match(migrationResult.failed[0], /orphaned target SQLite sidecar/i);
  assert.equal(fs.existsSync(path.join(targetDataDir, 'stock_analysis.db')), false);
  assert.equal(fs.readFileSync(orphanWalPath, 'utf-8'), 'orphaned-wal-bytes');
});

test('macOS runtime migration recovers read-only hot rollback journal via writable staging copy', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-macos-hot-journal-'));
  const oldAppDir = path.join(tempRoot, 'Daily Stock Analysis.app', 'Contents', 'MacOS');
  const userDataDir = path.join(tempRoot, 'userData');
  const exePath = path.join(oldAppDir, 'Daily Stock Analysis');
  const oldDbPath = path.join(oldAppDir, 'data', 'stock_analysis.db');

  fs.mkdirSync(oldAppDir, { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(exePath, '');
  createRealSqliteHotJournalFixture({
    scratchRoot: tempRoot,
    legacyDbPath: oldDbPath,
  });
  fs.chmodSync(oldDbPath, 0o444);
  fs.chmodSync(`${oldDbPath}-journal`, 0o444);

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    app: {
      isPackaged: true,
      getPath: (name) => (name === 'exe' ? exePath : userDataDir),
    },
  });

  t.after(() => {
    for (const p of [oldDbPath, `${oldDbPath}-journal`]) {
      try {
        if (fs.existsSync(p)) {
          fs.chmodSync(p, 0o666);
        }
      } catch (_error) {
      }
    }
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  const migrationResult = mainModule.migrateMacPackagedRuntimeState();
  assert.deepEqual(migrationResult.failed, []);
  assert.deepEqual(migrationResult.migrated, [path.join('data', 'stock_analysis.db')]);
  const targetDbPath = path.join(userDataDir, 'data', 'stock_analysis.db');
  assert.equal(fs.existsSync(`${targetDbPath}-journal`), false);
  assert.equal(fs.existsSync(`${targetDbPath}-wal`), false);
  assert.equal(fs.existsSync(`${targetDbPath}-shm`), false);
  const dbCheck = readRealSqliteRowsAndIntegrity(targetDbPath);
  assert.equal(dbCheck.integrity, 'ok');
  assert.deepEqual(dbCheck.rows, [['600519', 'committed-before-crash']]);
});

test('Windows NSIS backup and restore preserve real SQLite WAL rows and strip stale target sidecars', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-win-real-sqlite-'));
  const appDir = path.join(tempRoot, 'app');
  const userDataDir = path.join(tempRoot, 'userData');
  const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');
  const appDbPath = path.join(appDir, 'data', 'stock_analysis.db');
  const backupDbPath = path.join(backupRoot, 'data', 'stock_analysis.db');

  fs.mkdirSync(appDir, { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(path.join(appDir, 'Uninstall Daily Stock Analysis.exe'), '');
  createRealSqliteWalFixture({
    scratchRoot: tempRoot,
    legacyDbPath: appDbPath,
    baselineCode: '600519',
    baselineSummary: 'baseline-record',
    walCode: '000001',
    walSummary: 'committed-in-wal-only',
  });

  let currentVersion = '3.12.0';
  const mainModule = loadMainModule(t, {
    platform: 'win32',
    app: {
      isPackaged: true,
      getPath: (name) => (name === 'exe' ? path.join(appDir, 'Daily Stock Analysis.exe') : userDataDir),
      getVersion: () => currentVersion,
    },
  });

  t.after(() => {
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  // 1) Backup merges WAL cleanly into a single verified backup snapshot.
  mainModule.backupPackagedRuntimeState();
  assert.equal(fs.existsSync(backupDbPath), true);
  assert.equal(fs.existsSync(`${backupDbPath}-wal`), false);
  assert.equal(fs.existsSync(`${backupDbPath}-shm`), false);
  assert.equal(fs.existsSync(`${backupDbPath}-journal`), false);
  const backupCheck = readRealSqliteRowsAndIntegrity(backupDbPath);
  assert.equal(backupCheck.integrity, 'ok');
  assert.deepEqual(backupCheck.rows, [
    ['000001', 'committed-in-wal-only'],
    ['600519', 'baseline-record'],
  ]);

  // 2) Simulate an upgrade leaving a stale target DB + stale WAL that would overwrite 600519 if left behind.
  createRealSqliteWalFixture({
    scratchRoot: path.join(tempRoot, 'stale-target'),
    legacyDbPath: appDbPath,
    baselineCode: '600519',
    baselineSummary: 'stale-target-base',
    walCode: '600519',
    walSummary: 'stale-target-wal-poison',
  });
  assert.equal(fs.existsSync(`${appDbPath}-wal`), true);

  currentVersion = '3.13.0';
  const restoreResult = mainModule.restorePackagedRuntimeStateFromBackup();
  assert.deepEqual(restoreResult.failed, []);
  assert.equal(fs.existsSync(`${appDbPath}-wal`), false);
  assert.equal(fs.existsSync(`${appDbPath}-shm`), false);
  assert.equal(fs.existsSync(`${appDbPath}-journal`), false);
  const restoredCheck = readRealSqliteRowsAndIntegrity(appDbPath);
  assert.equal(restoredCheck.integrity, 'ok');
  assert.deepEqual(restoredCheck.rows, [
    ['000001', 'committed-in-wal-only'],
    ['600519', 'baseline-record'],
  ]);
});

for (const failure of ['retired backup deletion', 'backup retirement', 'partial manifest rewrite']) {
  test(`Windows SQLite restore cannot replay a stale snapshot after ${failure}`, (t) => {
    const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-win-restore-once-'));
    const appDir = path.join(tempRoot, 'app');
    const userDataDir = path.join(tempRoot, 'userData');
    const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');
    const appDbPath = path.join(appDir, 'data', 'stock_analysis.db');
    const manifestPath = path.join(backupRoot, 'runtime-state.json');
    fs.mkdirSync(appDir, { recursive: true });
    fs.mkdirSync(userDataDir, { recursive: true });
    fs.writeFileSync(path.join(appDir, 'Uninstall Daily Stock Analysis.exe'), '');
    createRealSqliteWalFixture({
      scratchRoot: tempRoot,
      legacyDbPath: appDbPath,
      baselineCode: '600519',
      baselineSummary: 'before-upgrade',
      walCode: '000001',
      walSummary: 'committed-before-upgrade',
    });

    let currentVersion = '3.12.0';
    const mainModule = loadMainModule(t, {
      platform: 'win32',
      app: {
        isPackaged: true,
        getPath: (name) => (name === 'exe' ? path.join(appDir, 'Daily Stock Analysis.exe') : userDataDir),
        getVersion: () => currentVersion,
      },
    });
    t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));
    if (failure === 'partial manifest rewrite') {
      fs.writeFileSync(path.join(appDir, '.env'), 'REPORT_LANGUAGE=zh\n');
    }
    mainModule.backupPackagedRuntimeState();
    currentVersion = '3.13.0';

    const { rmSync, renameSync, copyFileSync } = fs;
    let attempted = false;
    fs.rmSync = (target, ...args) => {
      if (failure === 'retired backup deletion' && (
        target === backupRoot || (
          path.dirname(target) === userDataDir &&
          path.basename(target).startsWith('.dsa-desktop-update-backup.staging-')
        )
      )) {
        attempted = true;
        throw new Error('directory held open');
      }
      return rmSync(target, ...args);
    };
    fs.renameSync = (source, target) => {
      if (
        (failure === 'backup retirement' && source === backupRoot) ||
        (failure === 'partial manifest rewrite' && target === manifestPath)
      ) {
        attempted = true;
        throw new Error('rename blocked');
      }
      return renameSync(source, target);
    };
    fs.copyFileSync = (source, target) => {
      if (failure === 'partial manifest rewrite' && source === path.join(backupRoot, '.env')) {
        throw new Error('config restore blocked');
      }
      return copyFileSync(source, target);
    };

    let result;
    try {
      result = mainModule.restorePackagedRuntimeStateFromBackup();
    } finally {
      Object.assign(fs, { rmSync, renameSync, copyFileSync });
    }

    if (failure !== 'retired backup deletion') {
      // If we cannot record that the snapshot is retired, startup must not
      // start the backend before a safe retry.
      const expectedDbPrefix = path.join('data', 'stock_analysis.db');
      assert.ok(result.failed.some((msg) => msg.startsWith(expectedDbPrefix) && msg.includes('rename blocked')));
      assert.ok(attempted);
      assert.equal(fs.existsSync(manifestPath), true);
      assert.deepEqual(mainModule.restorePackagedRuntimeStateFromBackup().failed, []);
    } else {
      assert.ok(attempted);
      assert.deepEqual(result.failed, []);
    }

    runPythonSqliteHelper(`
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as conn:
    conn.execute("INSERT INTO analysis_history VALUES ('000002', 'written-after-upgrade')")
`, [appDbPath]);
    const laterBoot = mainModule.restorePackagedRuntimeStateFromBackup();
    assert.deepEqual(laterBoot.restored, []);
    assert.equal(fs.existsSync(backupRoot), false);
    assert.deepEqual(readRealSqliteRowsAndIntegrity(appDbPath), {
      integrity: 'ok',
      rows: [
        ['000001', 'committed-before-upgrade'],
        ['000002', 'written-after-upgrade'],
        ['600519', 'before-upgrade'],
      ],
    });
  });
}

test('restorePackagedRuntimeStateFromBackup fails closed on missing manifest WAL and retries full DB family atomically', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-win-atomic-family-'));
  const appDir = path.join(tempRoot, 'app');
  const userDataDir = path.join(tempRoot, 'userData');
  const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');
  const backupDbPath = path.join(backupRoot, 'data', 'stock_analysis.db');
  const targetDbPath = path.join(appDir, 'data', 'stock_analysis.db');
  const manifestPath = path.join(backupRoot, 'runtime-state.json');
  const dbRel = path.join('data', 'stock_analysis.db');
  const walRel = path.join('data', 'stock_analysis.db-wal');

  fs.mkdirSync(appDir, { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(path.join(appDir, 'Uninstall Daily Stock Analysis.exe'), '');

  // Seed real backup DB+WAL and a separate real target DB.
  createRealSqliteWalFixture({
    scratchRoot: path.join(tempRoot, 'seed-backup'),
    legacyDbPath: backupDbPath,
    baselineCode: '600519',
    baselineSummary: 'backup-base',
    walCode: '000001',
    walSummary: 'backup-wal-row',
    targetDbPath,
    targetCode: '600519',
    targetSummary: 'existing-target-row',
  });
  const savedWalBytes = fs.readFileSync(`${backupDbPath}-wal`);
  // Case A: Manifest lists DB + WAL, but backup WAL is missing -> must fail closed and leave target untouched.
  fs.rmSync(`${backupDbPath}-wal`, { force: true });
  fs.writeFileSync(
    manifestPath,
    JSON.stringify({ appVersion: '3.12.0', files: [dbRel, walRel] }),
    'utf-8'
  );

  const mainModule = loadMainModule(t, {
    platform: 'win32',
    app: {
      isPackaged: true,
      getPath: (name) => (name === 'exe' ? path.join(appDir, 'Daily Stock Analysis.exe') : userDataDir),
      getVersion: () => '3.13.0',
    },
  });

  const originalCopyFileSync = fs.copyFileSync;
  t.after(() => {
    fs.copyFileSync = originalCopyFileSync;
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  const missingWalResult = mainModule.restorePackagedRuntimeStateFromBackup();
  assert.equal(missingWalResult.failed.length, 1);
  assert.match(missingWalResult.failed[0], /missing backup SQLite file/i);
  assert.equal(fs.existsSync(backupRoot), true);
  assert.deepEqual(JSON.parse(fs.readFileSync(manifestPath, 'utf-8')).files, [dbRel, walRel]);
  const untouchedTarget = readRealSqliteRowsAndIntegrity(targetDbPath);
  assert.equal(untouchedTarget.integrity, 'ok');
  assert.deepEqual(untouchedTarget.rows, [['600519', 'existing-target-row']]);

  // Case B: Restore backup WAL, inject failure on WAL copy -> pending manifest keeps BOTH DB & WAL,
  // target remains untouched, and retry succeeds cleanly.
  fs.writeFileSync(`${backupDbPath}-wal`, savedWalBytes);
  let failWalCopy = true;
  fs.copyFileSync = (source, target) => {
    if (failWalCopy && source === `${backupDbPath}-wal`) {
      throw new Error('wal target locked');
    }
    return originalCopyFileSync(source, target);
  };

  const lockedResult = mainModule.restorePackagedRuntimeStateFromBackup();
  assert.equal(lockedResult.failed.length, 1);
  assert.deepEqual(lockedResult.restored, []);
  assert.deepEqual(JSON.parse(fs.readFileSync(manifestPath, 'utf-8')).files, [dbRel, walRel]);
  assert.equal(
    fs.readdirSync(path.dirname(targetDbPath)).some((name) => name.includes('.restoring.')),
    false
  );
  const stillUntouched = readRealSqliteRowsAndIntegrity(targetDbPath);
  assert.deepEqual(stillUntouched.rows, [['600519', 'existing-target-row']]);

  failWalCopy = false;
  const retryResult = mainModule.restorePackagedRuntimeStateFromBackup();
  assert.deepEqual(retryResult.failed, []);
  assert.equal(fs.existsSync(backupRoot), false);
  const finalCheck = readRealSqliteRowsAndIntegrity(targetDbPath);
  assert.equal(finalCheck.integrity, 'ok');
  assert.deepEqual(finalCheck.rows, [
    ['000001', 'backup-wal-row'],
    ['600519', 'backup-base'],
  ]);
});

test('backupPackagedRuntimeState stages atomically so pre-manifest crash never blocks restarting previous version (OR-COR-ea1b8457)', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-win-pre-manifest-crash-'));
  const appDir = path.join(tempRoot, 'app');
  const userDataDir = path.join(tempRoot, 'userData');
  const appDbPath = path.join(appDir, 'data', 'stock_analysis.db');
  const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');

  fs.mkdirSync(appDir, { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(path.join(appDir, 'Uninstall Daily Stock Analysis.exe'), '');
  fs.writeFileSync(path.join(appDir, '.env'), 'STOCK_LIST=600519\n', 'utf-8');

  createRealSqliteWalFixture({
    scratchRoot: path.join(tempRoot, 'seed'),
    legacyDbPath: appDbPath,
    baselineCode: '600519',
    baselineSummary: 'baseline-record',
    walCode: '000001',
    walSummary: 'committed-in-wal-only',
  });

  const mainModule = loadMainModule(t, {
    platform: 'win32',
    app: {
      isPackaged: true,
      getPath: (name) => (name === 'exe' ? path.join(appDir, 'Daily Stock Analysis.exe') : userDataDir),
      getVersion: () => '3.12.0',
    },
  });

  const originalWriteFileSync = fs.writeFileSync;
  t.after(() => {
    fs.writeFileSync = originalWriteFileSync;
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  // Case A: Inject failure while writing runtime-state.json (after DB snapshot finished).
  fs.writeFileSync = (filePath, data, options) => {
    if (String(filePath).includes('runtime-state.json.tmp.')) {
      throw new Error('simulated crash before manifest publish');
    }
    return originalWriteFileSync(filePath, data, options);
  };

  assert.throws(
    () => mainModule.backupPackagedRuntimeState(),
    /simulated crash before manifest publish/
  );
  fs.writeFileSync = originalWriteFileSync;

  // Formal backupRoot must NOT exist without a manifest, and restarting previous version must succeed.
  assert.equal(fs.existsSync(backupRoot), false);
  const restartAfterInterruptedBackup = mainModule.restorePackagedRuntimeStateFromBackup();
  assert.deepEqual(restartAfterInterruptedBackup.failed, []);

  // Case B: Simulate hard SIGKILL leaving a non-empty unpublished staging directory on disk.
  const leftoverStaging = path.join(userDataDir, '.dsa-desktop-update-backup.staging-sigkill');
  fs.mkdirSync(path.join(leftoverStaging, 'data'), { recursive: true });
  fs.writeFileSync(path.join(leftoverStaging, 'data', 'stock_analysis.db'), 'partial');

  const restartAfterSigkill = mainModule.restorePackagedRuntimeStateFromBackup();
  assert.deepEqual(restartAfterSigkill.failed, []);
  assert.equal(fs.existsSync(leftoverStaging), false);
});

test('restorePackagedRuntimeStateFromBackup recovers unlisted WAL left by legacy partial-restore manifest (OR-COM-cd2b954b)', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-win-legacy-unlisted-wal-'));
  const appDir = path.join(tempRoot, 'app');
  const userDataDir = path.join(tempRoot, 'userData');
  const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');
  const backupDbPath = path.join(backupRoot, 'data', 'stock_analysis.db');
  const targetDbPath = path.join(appDir, 'data', 'stock_analysis.db');
  const manifestPath = path.join(backupRoot, 'runtime-state.json');
  const dbRel = path.join('data', 'stock_analysis.db');

  fs.mkdirSync(appDir, { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(path.join(appDir, 'Uninstall Daily Stock Analysis.exe'), '');

  createRealSqliteWalFixture({
    scratchRoot: path.join(tempRoot, 'seed'),
    legacyDbPath: backupDbPath,
    baselineCode: '600519',
    baselineSummary: 'legacy-base',
    walCode: '000001',
    walSummary: 'legacy-unlisted-wal-commit',
    targetDbPath,
    targetCode: '600519',
    targetSummary: 'existing-target-row',
  });
  assert.equal(fs.existsSync(`${backupDbPath}-wal`), true);

  // Older partial restore rewrote manifest.files to only list the main DB while leaving -wal in backupRoot.
  fs.writeFileSync(
    manifestPath,
    JSON.stringify({ appVersion: '3.12.0', files: [dbRel] }),
    'utf-8'
  );

  const mainModule = loadMainModule(t, {
    platform: 'win32',
    app: {
      isPackaged: true,
      getPath: (name) => (name === 'exe' ? path.join(appDir, 'Daily Stock Analysis.exe') : userDataDir),
      getVersion: () => '3.13.0',
    },
  });

  t.after(() => {
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  const restoreResult = mainModule.restorePackagedRuntimeStateFromBackup();
  assert.deepEqual(restoreResult.failed, []);
  assert.equal(fs.existsSync(backupRoot), false);
  const finalCheck = readRealSqliteRowsAndIntegrity(targetDbPath);
  assert.equal(finalCheck.integrity, 'ok');
  assert.deepEqual(finalCheck.rows, [
    ['000001', 'legacy-unlisted-wal-commit'],
    ['600519', 'legacy-base'],
  ]);
});

test('macOS runtime migration does not overwrite existing userData files', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-macos-skip-'));
  const oldAppDir = path.join(tempRoot, 'Daily Stock Analysis.app', 'Contents', 'MacOS');
  const userDataDir = path.join(tempRoot, 'userData');
  const exePath = path.join(oldAppDir, 'Daily Stock Analysis');

  fs.mkdirSync(oldAppDir, { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(exePath, '');
  fs.writeFileSync(path.join(oldAppDir, '.env'), 'OPENAI_API_KEY=old-key\n', 'utf-8');
  fs.writeFileSync(path.join(userDataDir, '.env'), 'OPENAI_API_KEY=new-key\n', 'utf-8');

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    app: {
      isPackaged: true,
      getPath: (name) => {
        if (name === 'exe') {
          return exePath;
        }
        return userDataDir;
      },
    },
  });

  t.after(() => {
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  const migrationResult = mainModule.migrateMacPackagedRuntimeState();
  assert.deepEqual(migrationResult.migrated, []);
  assert.deepEqual(migrationResult.failed, []);
  assert.deepEqual(migrationResult.skipped, ['.env']);
  assert.equal(fs.readFileSync(path.join(userDataDir, '.env'), 'utf-8'), 'OPENAI_API_KEY=new-key\n');
});

test('restorePackagedRuntimeStateFromBackup keeps backup when copy fails', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-restore-'));
  const appDir = path.join(tempRoot, 'app');
  const userDataDir = path.join(tempRoot, 'userData');
  const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');
  const backupDbPath = path.join(backupRoot, 'data', 'stock_analysis.db');
  fs.mkdirSync(path.dirname(backupDbPath), { recursive: true });
  fs.mkdirSync(appDir, { recursive: true });
  fs.writeFileSync(path.join(appDir, 'Uninstall Daily Stock Analysis.exe'), '');
  fs.writeFileSync(backupDbPath, 'backup-db');
  fs.writeFileSync(
    path.join(backupRoot, 'runtime-state.json'),
    JSON.stringify({ files: [path.join('data', 'stock_analysis.db')] }),
    'utf-8'
  );

  const mainModule = loadMainModule(t, {
    platform: 'win32',
    app: {
      isPackaged: true,
      getPath: (name) => {
        if (name === 'exe') {
          return path.join(appDir, 'Daily Stock Analysis.exe');
        }
        return userDataDir;
      },
    },
  });
  const originalCopyFileSync = fs.copyFileSync;
  let failedCopyAttempted = false;

  fs.copyFileSync = (source, target) => {
    if (source === backupDbPath) {
      failedCopyAttempted = true;
      throw new Error('target locked');
    }
    return originalCopyFileSync(source, target);
  };

  t.after(() => {
    fs.copyFileSync = originalCopyFileSync;
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  const restoreResult = mainModule.restorePackagedRuntimeStateFromBackup();
  assert.equal(failedCopyAttempted, true);
  assert.equal(Array.isArray(restoreResult.failed), true);
  assert.equal(restoreResult.failed.length > 0, true);
  assert.equal(fs.existsSync(backupRoot), true);
  assert.equal(fs.existsSync(path.join(backupRoot, 'runtime-state.json')), true);
  assert.equal(restoreResult.failed[0].includes('target locked'), true);
});

test('restorePackagedRuntimeStateFromBackup removes restored files from pending manifest', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-partial-restore-'));
  const appDir = path.join(tempRoot, 'app');
  const userDataDir = path.join(tempRoot, 'userData');
  const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');
  const backupEnvPath = path.join(backupRoot, '.env');
  const backupDbPath = path.join(backupRoot, 'data', 'stock_analysis.db');
  const targetEnvPath = path.join(appDir, '.env');
  const manifestPath = path.join(backupRoot, 'runtime-state.json');
  const dbRelativePath = path.join('data', 'stock_analysis.db');

  fs.mkdirSync(path.dirname(backupDbPath), { recursive: true });
  fs.mkdirSync(appDir, { recursive: true });
  fs.writeFileSync(path.join(appDir, 'Uninstall Daily Stock Analysis.exe'), '');
  fs.writeFileSync(backupEnvPath, 'backup-env\n', 'utf-8');
  fs.writeFileSync(backupDbPath, 'backup-db');
  fs.writeFileSync(targetEnvPath, 'current-env\n', 'utf-8');
  fs.writeFileSync(
    manifestPath,
    JSON.stringify({ files: ['.env', dbRelativePath] }),
    'utf-8'
  );

  const mainModule = loadMainModule(t, {
    platform: 'win32',
    app: {
      isPackaged: true,
      getPath: (name) => {
        if (name === 'exe') {
          return path.join(appDir, 'Daily Stock Analysis.exe');
        }
        return userDataDir;
      },
    },
  });
  const originalCopyFileSync = fs.copyFileSync;

  fs.copyFileSync = (source, target) => {
    if (source === backupDbPath) {
      throw new Error('target locked');
    }
    return originalCopyFileSync(source, target);
  };

  t.after(() => {
    fs.copyFileSync = originalCopyFileSync;
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  const firstRestore = mainModule.restorePackagedRuntimeStateFromBackup();
  assert.deepEqual(firstRestore.restored, ['.env']);
  assert.equal(firstRestore.failed.length, 1);
  assert.equal(fs.readFileSync(targetEnvPath, 'utf-8'), 'backup-env\n');
  assert.deepEqual(JSON.parse(fs.readFileSync(manifestPath, 'utf-8')).files, [dbRelativePath]);

  fs.writeFileSync(targetEnvPath, 'user-change-after-partial-failure\n', 'utf-8');
  const secondRestore = mainModule.restorePackagedRuntimeStateFromBackup();
  assert.deepEqual(secondRestore.restored, []);
  assert.equal(secondRestore.failed.length, 1);
  assert.equal(fs.readFileSync(targetEnvPath, 'utf-8'), 'user-change-after-partial-failure\n');
  assert.deepEqual(JSON.parse(fs.readFileSync(manifestPath, 'utf-8')).files, [dbRelativePath]);
});

test('restorePackagedRuntimeStateFromBackup skips backup when app version did not change', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-same-version-restore-'));
  const appDir = path.join(tempRoot, 'app');
  const userDataDir = path.join(tempRoot, 'userData');
  const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');
  const backupEnvPath = path.join(backupRoot, '.env');
  const targetEnvPath = path.join(appDir, '.env');
  const manifestPath = path.join(backupRoot, 'runtime-state.json');

  fs.mkdirSync(backupRoot, { recursive: true });
  fs.mkdirSync(appDir, { recursive: true });
  fs.writeFileSync(path.join(appDir, 'Uninstall Daily Stock Analysis.exe'), '');
  fs.writeFileSync(backupEnvPath, 'pre-update-env\n', 'utf-8');
  fs.writeFileSync(targetEnvPath, 'user-change-after-aborted-install\n', 'utf-8');
  fs.writeFileSync(
    manifestPath,
    JSON.stringify({ appVersion: 'v3.12.0', files: ['.env'] }),
    'utf-8'
  );

  const mainModule = loadMainModule(t, {
    platform: 'win32',
    app: {
      isPackaged: true,
      getPath: (name) => {
        if (name === 'exe') {
          return path.join(appDir, 'Daily Stock Analysis.exe');
        }
        return userDataDir;
      },
    },
  });

  t.after(() => {
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  const restoreResult = mainModule.restorePackagedRuntimeStateFromBackup();
  assert.deepEqual(restoreResult.restored, []);
  assert.deepEqual(restoreResult.failed, []);
  assert.equal(restoreResult.skipped.length, 1);
  assert.match(restoreResult.skipped[0], /stale backup target 3\.12\.0 was discarded/);
  assert.equal(fs.readFileSync(targetEnvPath, 'utf-8'), 'user-change-after-aborted-install\n');
  assert.equal(fs.existsSync(backupRoot), false);
  assert.equal(fs.existsSync(manifestPath), false);
});

test('createWindow startup path does not throw ReferenceError after restore result handling', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-startup-'));
  const appDir = path.join(tempRoot, 'app');
  const userDataDir = path.join(tempRoot, 'userData');
  const exePath = path.join(appDir, 'Daily Stock Analysis.exe');
  const uninstallPath = path.join(appDir, 'Uninstall Daily Stock Analysis.exe');
  const loadedFiles = [];
  const loadedUrls = [];
  let startupError;
  let updateCheckRequested = false;
  const originalResourcesPathDescriptor = Object.getOwnPropertyDescriptor(process, 'resourcesPath');
  const resourcesPath = path.join(tempRoot, 'resources');
  const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');
  const manifestPath = path.join(backupRoot, 'runtime-state.json');

  let windowOptions;
  function fakeBrowserWindow(options) {
    windowOptions = options;
    return {
      isDestroyed: () => false,
      setBackgroundColor: () => undefined,
      once: () => undefined,
      webContents: {
        on: () => undefined,
        setWindowOpenHandler: () => undefined,
        send: () => undefined,
      },
      loadFile: async (file) => {
        loadedFiles.push(file);
        return undefined;
      },
      loadURL: async (url) => {
        loadedUrls.push(url);
        return undefined;
      },
    };
  }

  const fakeBackendProcess = new EventEmitter();
  fakeBackendProcess.pid = 12345;
  fakeBackendProcess.exitCode = null;
  fakeBackendProcess.signalCode = null;
  fakeBackendProcess.stdout = new EventEmitter();
  fakeBackendProcess.stderr = new EventEmitter();

  const fakeWhenReady = () => ({
    then: (handler) => {
      return Promise.resolve()
        .then(() => handler())
        .catch((error) => {
          startupError = error;
        });
    },
  });

  const fakeNet = {
    createServer: () => {
      const server = new EventEmitter();
      server.once = (event, handler) => {
        server.on(event, handler);
        return server;
      };
      server.listen = () => {
        process.nextTick(() => {
          server.emit('listening');
        });
        return server;
      };
      server.close = (callback) => {
        if (callback) {
          process.nextTick(callback);
        }
      };
      return server;
    },
  };

  let latestSpawnedToken = '';
  const fakeHttp = createVerifiedHealthHttpMock(() => latestSpawnedToken);

  if (originalResourcesPathDescriptor) {
    Object.defineProperty(process, 'resourcesPath', {
      ...originalResourcesPathDescriptor,
      value: resourcesPath,
    });
  } else {
    process.resourcesPath = resourcesPath;
  }

  fs.mkdirSync(appDir, { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.mkdirSync(backupRoot, { recursive: true });
  fs.mkdirSync(path.join(resourcesPath, 'backend', 'stock_analysis'), { recursive: true });
  fs.writeFileSync(exePath, '');
  fs.writeFileSync(uninstallPath, '');
  fs.writeFileSync(path.join(backupRoot, '.env'), 'stale-backup-env\n', 'utf-8');
  fs.writeFileSync(manifestPath, JSON.stringify({ appVersion: '3.12.0', files: ['.env'] }), 'utf-8');
  fs.writeFileSync(path.join(resourcesPath, 'backend', 'stock_analysis', 'stock_analysis.exe'), '');

  const mainModule = loadMainModule(t, {
    platform: 'win32',
    browserWindow: fakeBrowserWindow,
    http: fakeHttp,
    net: fakeNet,
    childProcess: {
      spawn: (_cmd, _args, options) => {
        latestSpawnedToken = options?.env?.DSA_DESKTOP_SESSION_TOKEN || '';
        return fakeBackendProcess;
      },
    },
    app: {
      isPackaged: true,
      getVersion: () => '3.12.0',
      getPath: (name) => {
        if (name === 'exe') {
          return exePath;
        }
        return userDataDir;
      },
      whenReady: fakeWhenReady,
      on: () => undefined,
      quit: () => undefined,
    },
    electronUpdater: {
      autoDownload: true,
      autoInstallOnAppQuit: false,
      on: () => undefined,
      checkForUpdates: async () => {
        updateCheckRequested = true;
        return undefined;
      },
    },
  });

  await new Promise((resolve) => {
    setTimeout(resolve, 80);
  });

  assert.equal(loadedFiles.length >= 1, true);
  assert.equal(windowOptions.autoHideMenuBar, true);
  assert.deepEqual(mainModule.__getApplicationMenu().map(item => item.label), ['&Edit', '&View', '&Help']);
  assert.equal(loadedUrls.length >= 1, true);
  assert.match(
    loadedUrls[0],
    /^http:\/\/127\.0\.0\.1:\d+\/\?desktop_version=3\.12\.0&cache_bust=\d+$/
  );
  assert.equal(updateCheckRequested, true);
  assert.equal(startupError, undefined);
  assert.equal(fs.existsSync(backupRoot), false);
  const updateState = await mainModule.__getIpcMainHandler('desktop:get-update-state')();
  assert.notEqual(updateState.status, mainModule.UPDATE_STATUS.ERROR);
  assert.equal(updateState.updateMode, mainModule.UPDATE_MODE.AUTO);

  t.after(() => {
    if (originalResourcesPathDescriptor) {
      Object.defineProperty(process, 'resourcesPath', originalResourcesPathDescriptor);
    } else {
      delete process.resourcesPath;
    }
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });
});

test('manual desktop update check rejects overlapping in-flight requests', async (t) => {
  const mainModule = loadMainModule(t);
  let releaseCheck;
  const pendingCheck = new Promise((resolve) => {
    releaseCheck = resolve;
  });
  let started = 0;

  mainModule.__setDesktopUpdateCheckerForTest(async ({ currentVersion }) => {
    started += 1;
    await pendingCheck;
    return {
      status: mainModule.UPDATE_STATUS.UPDATE_AVAILABLE,
      currentVersion,
      latestVersion: '3.13.0',
      releaseUrl: 'https://github.com/ZhuLinsen/daily_stock_analysis/releases/tag/v3.13.0',
    };
  });

  t.after(() => {
    mainModule.__setDesktopUpdateCheckerForTest(null);
  });

  const checkHandler = mainModule.__getIpcMainHandler('desktop:check-for-updates');
  const firstCheck = checkHandler();
  const secondState = await checkHandler();

  assert.equal(started, 1);
  assert.equal(secondState.status, mainModule.UPDATE_STATUS.CHECKING);

  releaseCheck({
    status: mainModule.UPDATE_STATUS.UPDATE_AVAILABLE,
    currentVersion: '3.12.0',
    latestVersion: '3.13.0',
    releaseUrl: 'https://github.com/ZhuLinsen/daily_stock_analysis/releases/tag/v3.13.0',
  });

  const firstState = await firstCheck;
  assert.equal(started, 1);
  assert.equal(firstState.status, mainModule.UPDATE_STATUS.UPDATE_AVAILABLE);
  assert.equal(firstState.latestVersion, '3.13.0');
});

test('stopBackend waits for backend process exit', async (t) => {
  const mainModule = loadMainModule(t, { platform: 'linux' });
  const killSignals = [];
  const fakeBackend = new EventEmitter();

  fakeBackend.pid = 4321;
  fakeBackend.killed = false;
  fakeBackend.exitCode = null;
  fakeBackend.signalCode = null;
  fakeBackend.kill = (signal) => {
    killSignals.push(signal);
    fakeBackend.killed = true;
    if (signal === 'SIGTERM' || signal === 'SIGKILL') {
      process.nextTick(() => {
        fakeBackend.exitCode = 0;
        fakeBackend.emit('exit', 0, null);
      });
    }
  };

  mainModule.__setBackendProcessForTest(fakeBackend);

  t.after(() => {
    mainModule.__setBackendProcessForTest(null);
  });

  await Promise.race([
    mainModule.stopBackend(),
    new Promise((_, reject) => setTimeout(() => reject(new Error('stopBackend did not resolve')), 200)),
  ]);

  assert.equal(killSignals.includes('SIGTERM'), true);
  assert.equal(mainModule.__getBackendProcessForTest(), null);
});

test('stopBackend keeps backend process reference when exit wait times out', async (t) => {
  const mainModule = loadMainModule(t, { platform: 'linux' });
  const originalSetTimeout = global.setTimeout;
  const killSignals = [];
  const fakeBackend = new EventEmitter();

  fakeBackend.pid = 4321;
  fakeBackend.killed = false;
  fakeBackend.exitCode = null;
  fakeBackend.signalCode = null;
  fakeBackend.kill = (signal) => {
    killSignals.push(signal);
    fakeBackend.killed = true;
  };

  global.setTimeout = (callback, delay, ...args) => (
    originalSetTimeout(callback, delay >= 3000 ? 0 : delay, ...args)
  );
  mainModule.__setBackendProcessForTest(fakeBackend);

  t.after(() => {
    global.setTimeout = originalSetTimeout;
    mainModule.__setBackendProcessForTest(null);
  });

  await Promise.race([
    mainModule.stopBackend(),
    new Promise((_, reject) => originalSetTimeout(() => reject(new Error('stopBackend did not resolve')), 200)),
  ]);

  assert.equal(killSignals.includes('SIGTERM'), true);
  assert.equal(mainModule.__getBackendProcessForTest(), fakeBackend);
});

test('stopBackend uses taskkill on Windows and clears after backend exit', async (t) => {
  const taskkillCalls = [];
  const fakeBackend = new EventEmitter();
  const fakeTaskkill = new EventEmitter();
  const mainModule = loadMainModule(t, {
    platform: 'win32',
    childProcess: {
      spawn: (command, args, options) => {
        taskkillCalls.push({ command, args, options });
        process.nextTick(() => {
          fakeBackend.exitCode = 0;
          fakeBackend.emit('exit', 0, null);
          fakeTaskkill.emit('exit', 0, null);
        });
        return fakeTaskkill;
      },
    },
  });

  fakeBackend.pid = 4321;
  fakeBackend.killed = false;
  fakeBackend.exitCode = null;
  fakeBackend.signalCode = null;
  fakeBackend.kill = () => {
    throw new Error('Windows stopBackend should use taskkill instead of process.kill');
  };

  mainModule.__setBackendProcessForTest(fakeBackend);

  t.after(() => {
    mainModule.__setBackendProcessForTest(null);
  });

  await Promise.race([
    mainModule.stopBackend(),
    new Promise((_, reject) => setTimeout(() => reject(new Error('stopBackend did not resolve')), 200)),
  ]);

  assert.deepEqual(taskkillCalls, [
    {
      command: 'taskkill',
      args: ['/PID', '4321', '/T', '/F'],
      options: { windowsHide: true },
    },
  ]);
  assert.equal(mainModule.__getBackendProcessForTest(), null);
});

test('redactDiagnosticText masks API keys, bearer tokens, quoted keys, multi-key lists, and proxy credentials', (t) => {
  const mainModule = loadMainModule(t);
  const raw = [
    'OPENAI_API_KEY=sk-proj-secretvalue123456',
    'Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload',
    'HTTP_PROXY=http://alice:superpass@proxy.example.com:8080',
    'SOCKS_PROXY=socks5://bob:sockspass@127.0.0.1:1080',
    'GEMINI_API_KEY=AIzaSyDummyKeyValue1234567890',
    'GEMINI_API_KEYS=custom_first_key,custom_second_key,custom_third_key',
    'TAVILY_API_KEYS=first_tok, second_tok OTHER_SAFE=visible_ok',
    '  api_key: "quoted-custom-yaml-key"',
    "  api_key: 'single-quoted-yaml-key', model: 'gpt-4o'",
    '{"api_key": "json-quoted-secret", "model": "deepseek-chat"}',
    '  api_key: "unterminated-yaml-syntax-error-secret',
    'https://api.example.com/v1/models?key=query_secret_999&format=json',
    'Normal log line: Backend ready in 420ms',
  ].join('\n');

  const redacted = mainModule.redactDiagnosticText(raw);
  for (const leaked of [
    'secretvalue123456',
    'eyJhbGciOiJIUzI1NiJ9',
    'superpass',
    'sockspass',
    'AIzaSyDummyKeyValue1234567890',
    'custom_first_key',
    'custom_second_key',
    'custom_third_key',
    'first_tok',
    'second_tok',
    'quoted-custom-yaml-key',
    'single-quoted-yaml-key',
    'json-quoted-secret',
    'unterminated-yaml-syntax-error-secret',
    'query_secret_999',
  ]) {
    assert.equal(redacted.includes(leaked), false, `Expected secret to be redacted: ${leaked}\nOutput:\n${redacted}`);
  }
  assert.equal(redacted.includes('OTHER_SAFE=visible_ok'), true);
  assert.equal(redacted.includes("model: 'gpt-4o'"), true);
  assert.equal(redacted.includes('"model": "deepseek-chat"'), true);
  assert.equal(redacted.includes('&format=json'), true);
  assert.equal(redacted.includes('Normal log line: Backend ready in 420ms'), true);
});

test('startup diagnostic IPC handlers open logs dir, copy redacted report, and enforce window sender', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-diag-'));
  const userDataDir = path.join(tempRoot, 'userData');
  const logsDir = path.join(userDataDir, 'logs');
  const desktopLog = path.join(logsDir, 'desktop.log');
  fs.mkdirSync(logsDir, { recursive: true });
  fs.writeFileSync(
    desktopLog,
    [
      '[2026-11-28T00:00:00.000Z] Desktop app starting',
      '[2026-11-28T00:00:01.000Z] DEEPSEEK_API_KEY=sk-live-verysecret999',
      '[2026-11-28T00:00:02.000Z] Startup failed while waiting for health: timeout',
    ].join('\n'),
    'utf-8'
  );

  const openedPaths = [];
  const copiedTexts = [];
  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    app: {
      isPackaged: true,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
    },
    shell: {
      openPath: async (targetPath) => {
        openedPaths.push(targetPath);
        return '';
      },
    },
    clipboard: {
      writeText: (text) => {
        copiedTexts.push(text);
      },
    },
  });

  t.after(() => {
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  const fakeMainWebContents = { id: 1, send: () => undefined };
  mainModule.__setMainWindowForTest({
    isDestroyed: () => false,
    webContents: fakeMainWebContents,
  });
  mainModule.__setDesktopStartupStateForTest({
    stage: mainModule.STARTUP_STAGE.ERROR,
    failedStage: mainModule.STARTUP_STAGE.WAITING_HEALTH,
    error: 'Health check timeout after 60000ms',
    logDir: logsDir,
    logFilePath: desktopLog,
  });

  const openHandler = mainModule.__getIpcMainHandler('desktop:open-logs-dir');
  const copyHandler = mainModule.__getIpcMainHandler('desktop:copy-startup-diagnostics');

  const openResult = await openHandler({ sender: fakeMainWebContents });
  assert.equal(openResult.ok, true);
  assert.deepEqual(openedPaths, [logsDir]);

  const copyResult = await copyHandler({ sender: fakeMainWebContents });
  assert.equal(copyResult.ok, true);
  assert.equal(copiedTexts.length, 1);
  assert.equal(copiedTexts[0].includes('Version: 3.36.0'), true);
  assert.equal(copiedTexts[0].includes('Health check timeout after 60000ms'), true);
  assert.equal(copiedTexts[0].includes('sk-live-verysecret999'), false);

  await assert.rejects(
    () => openHandler({ sender: { id: 999 } }),
    /did not originate from the desktop window/
  );
});

test('startup failure enters error stage and retry-startup recovers to ready', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-retry-'));
  const userDataDir = path.join(tempRoot, 'userData');
  fs.mkdirSync(userDataDir, { recursive: true });

  const sentEvents = [];
  const loadedUrls = [];
  let spawnCalls = 0;

  const fakeNet = {
    createServer: () => {
      const server = new EventEmitter();
      server.listen = () => {
        process.nextTick(() => server.emit('listening'));
      };
      server.close = (cb) => {
        if (typeof cb === 'function') cb();
      };
      return server;
    },
  };

  let retrySpawnedToken = '';
  const fakeHttp = createVerifiedHealthHttpMock(() => retrySpawnedToken);

  function fakeBrowserWindow() {
    return {
      isDestroyed: () => false,
      setBackgroundColor: () => undefined,
      once: () => undefined,
      webContents: {
        id: 7,
        on: () => undefined,
        getURL: () => 'file:///loading.html',
        send: (channel, payload) => {
          sentEvents.push({ channel, payload });
        },
        setWindowOpenHandler: () => undefined,
      },
      loadFile: async () => undefined,
      loadURL: async (url) => {
        loadedUrls.push(url);
      },
    };
  }
  fakeBrowserWindow.getAllWindows = () => [];

  let readyCallback = null;
  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    browserWindow: fakeBrowserWindow,
    http: fakeHttp,
    net: fakeNet,
    childProcess: {
      spawn: (_cmd, _args, options) => {
        spawnCalls += 1;
        if (spawnCalls === 1) {
          throw new Error('simulated backend launch failure');
        }
        retrySpawnedToken = options?.env?.DSA_DESKTOP_SESSION_TOKEN || '';
        const proc = new EventEmitter();
        proc.pid = 7777;
        proc.exitCode = null;
        proc.signalCode = null;
        proc.stdout = new EventEmitter();
        proc.stderr = new EventEmitter();
        proc.kill = () => {
          proc.exitCode = 0;
          proc.emit('exit', 0, null);
        };
        return proc;
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
    electronUpdater: {
      autoDownload: false,
      autoInstallOnAppQuit: false,
      on: () => undefined,
      checkForUpdates: async () => undefined,
    },
  });

  mainModule.__setDesktopUpdateCheckerForTest(async ({ currentVersion }) => ({
    status: mainModule.UPDATE_STATUS.UP_TO_DATE,
    currentVersion,
  }));

  t.after(() => {
    mainModule.__setDesktopUpdateCheckerForTest(null);
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  await readyCallback();

  const getState = mainModule.__getIpcMainHandler('desktop:get-startup-state');
  const retryHandler = mainModule.__getIpcMainHandler('desktop:retry-startup');

  const failedState = await getState();
  assert.equal(failedState.stage, mainModule.STARTUP_STAGE.ERROR);
  assert.equal(failedState.failedStage, mainModule.STARTUP_STAGE.STARTING_BACKEND);
  assert.match(failedState.error, /simulated backend launch failure/);
  assert.equal(loadedUrls.length, 0);

  const recoveredState = await retryHandler();
  assert.equal(recoveredState.stage, mainModule.STARTUP_STAGE.READY);
  assert.equal(loadedUrls.length, 1);
  assert.match(loadedUrls[0], /^http:\/\/127\.0\.0\.1:\d+\/\?desktop_version=3\.36\.0&cache_bust=\d+$/);

  const ignoredRetry = await retryHandler();
  assert.equal(ignoredRetry.stage, mainModule.STARTUP_STAGE.READY);
  assert.equal(spawnCalls, 2);
  assert.equal(
    sentEvents.some((item) => item.channel === 'desktop:startup-state' && item.payload.stage === 'error'),
    true
  );
  assert.equal(
    sentEvents.some((item) => item.channel === 'desktop:startup-state' && item.payload.stage === 'ready'),
    true
  );
});

test('stopBackend escalates SIGTERM to SIGKILL even when child.killed is true and retry refuses second spawn on timeout', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-stuck-retry-'));
  const userDataDir = path.join(tempRoot, 'userData');
  fs.mkdirSync(userDataDir, { recursive: true });

  const originalSetTimeout = global.setTimeout;
  const killSignals = [];
  let spawnCalls = 0;

  const stuckBackend = new EventEmitter();
  stuckBackend.pid = 8888;
  stuckBackend.killed = false;
  stuckBackend.exitCode = null;
  stuckBackend.signalCode = null;
  stuckBackend.stdout = new EventEmitter();
  stuckBackend.stderr = new EventEmitter();
  stuckBackend.kill = (signal) => {
    killSignals.push(signal);
    // Simulate real Node.js ChildProcess behavior: kill('SIGTERM') immediately sets killed = true.
    stuckBackend.killed = true;
  };

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    childProcess: {
      spawn: () => {
        spawnCalls += 1;
        return stuckBackend;
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
    },
  });

  global.setTimeout = (callback, delay, ...args) => (
    originalSetTimeout(callback, delay >= 3000 ? 0 : delay, ...args)
  );
  mainModule.__setBackendProcessForTest(stuckBackend);
  mainModule.__setDesktopStartupStateForTest({
    stage: mainModule.STARTUP_STAGE.ERROR,
    failedStage: mainModule.STARTUP_STAGE.WAITING_HEALTH,
    error: 'Health check timeout',
  });

  t.after(() => {
    global.setTimeout = originalSetTimeout;
    mainModule.__setBackendProcessForTest(null);
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  const retryHandler = mainModule.__getIpcMainHandler('desktop:retry-startup');
  const retryState = await retryHandler();

  assert.equal(killSignals.includes('SIGTERM'), true);
  assert.equal(killSignals.includes('SIGKILL'), true);
  assert.equal(spawnCalls, 0);
  assert.equal(mainModule.__getBackendProcessForTest(), stuckBackend);
  assert.equal(retryState.stage, mainModule.STARTUP_STAGE.ERROR);
  assert.match(retryState.error, /did not exit/i);
});

test('macOS startup blocks backend launch on DB migration failure and recovers on retry', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-mac-block-retry-'));
  const oldAppDir = path.join(tempRoot, 'Daily Stock Analysis.app', 'Contents', 'MacOS');
  const resourcesPath = path.join(tempRoot, 'Daily Stock Analysis.app', 'Contents', 'Resources');
  const userDataDir = path.join(tempRoot, 'userData');
  const exePath = path.join(oldAppDir, 'Daily Stock Analysis');
  const oldDbPath = path.join(oldAppDir, 'data', 'stock_analysis.db');
  const targetDataDir = path.join(userDataDir, 'data');
  const orphanWalPath = path.join(targetDataDir, 'stock_analysis.db-wal');

  const originalResourcesPathDescriptor = Object.getOwnPropertyDescriptor(process, 'resourcesPath');
  Object.defineProperty(process, 'resourcesPath', {
    configurable: true,
    writable: true,
    value: resourcesPath,
  });

  fs.mkdirSync(oldAppDir, { recursive: true });
  fs.mkdirSync(path.join(resourcesPath, 'backend', 'stock_analysis'), { recursive: true });
  fs.mkdirSync(targetDataDir, { recursive: true });
  fs.writeFileSync(exePath, '');
  fs.writeFileSync(path.join(resourcesPath, 'backend', 'stock_analysis', 'stock_analysis'), '');
  createRealSqliteWalFixture({
    scratchRoot: tempRoot,
    legacyDbPath: oldDbPath,
    baselineCode: '600519',
    baselineSummary: 'baseline-record',
    walCode: '000001',
    walSummary: 'committed-in-wal-only',
  });
  // Orphaned target sidecar forces macOS DB migration failure on initial launch.
  fs.writeFileSync(orphanWalPath, 'orphaned-wal', 'utf-8');

  let spawnCalls = 0;
  let readyCallback = null;
  const loadedUrls = [];

  function fakeBrowserWindow() {
    const win = {
      isDestroyed: () => false,
      setBackgroundColor: () => undefined,
      once: () => undefined,
      webContents: {
        on: () => undefined,
        setWindowOpenHandler: () => undefined,
        send: () => undefined,
        getURL: () => 'file:///loading.html',
      },
      loadFile: async () => undefined,
      loadURL: async (url) => {
        loadedUrls.push(url);
      },
    };
    return win;
  }

  const fakeNet = {
    createServer: () => {
      const server = new EventEmitter();
      server.once = (event, handler) => {
        server.on(event, handler);
        return server;
      };
      server.listen = () => {
        process.nextTick(() => server.emit('listening'));
        return server;
      };
      server.close = (cb) => {
        if (cb) {
          process.nextTick(cb);
        }
      };
      return server;
    },
  };

  let macSpawnedToken = '';
  const fakeHttp = createVerifiedHealthHttpMock(() => macSpawnedToken);

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    browserWindow: fakeBrowserWindow,
    http: fakeHttp,
    net: fakeNet,
    childProcess: {
      execFileSync: require('child_process').execFileSync,
      spawn: (_cmd, _args, options) => {
        spawnCalls += 1;
        macSpawnedToken = options?.env?.DSA_DESKTOP_SESSION_TOKEN || '';
        const proc = new EventEmitter();
        proc.pid = 9191;
        proc.exitCode = null;
        proc.signalCode = null;
        proc.stdout = new EventEmitter();
        proc.stderr = new EventEmitter();
        proc.kill = () => {
          proc.exitCode = 0;
          proc.emit('exit', 0, null);
        };
        return proc;
      },
    },
    app: {
      isPackaged: true,
      getVersion: () => '3.36.0',
      getPath: (name) => (name === 'exe' ? exePath : userDataDir),
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
    electronUpdater: {
      autoDownload: false,
      autoInstallOnAppQuit: false,
      on: () => undefined,
      checkForUpdates: async () => undefined,
    },
  });

  mainModule.__setDesktopUpdateCheckerForTest(async ({ currentVersion }) => ({
    status: mainModule.UPDATE_STATUS.UP_TO_DATE,
    currentVersion,
  }));

  t.after(() => {
    mainModule.__setDesktopUpdateCheckerForTest(null);
    if (originalResourcesPathDescriptor) {
      Object.defineProperty(process, 'resourcesPath', originalResourcesPathDescriptor);
    } else {
      delete process.resourcesPath;
    }
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  // Initial startup must block backend launch instead of creating an empty target DB.
  await readyCallback();
  const getState = mainModule.__getIpcMainHandler('desktop:get-startup-state');
  const retryHandler = mainModule.__getIpcMainHandler('desktop:retry-startup');
  const blockedState = await getState();
  assert.equal(blockedState.stage, mainModule.STARTUP_STAGE.ERROR);
  assert.equal(blockedState.failedStage, mainModule.STARTUP_STAGE.INITIALIZING);
  assert.match(blockedState.error, /migration failed/i);
  assert.equal(spawnCalls, 0);
  assert.equal(fs.existsSync(path.join(targetDataDir, 'stock_analysis.db')), false);

  // After resolving the orphaned sidecar, retry re-runs migration, preserves WAL data, and starts cleanly.
  fs.rmSync(orphanWalPath, { force: true });
  const recoveredState = await retryHandler();
  assert.equal(recoveredState.stage, mainModule.STARTUP_STAGE.READY);
  assert.equal(spawnCalls, 1);
  assert.equal(loadedUrls.length, 1);
  const migratedCheck = readRealSqliteRowsAndIntegrity(path.join(targetDataDir, 'stock_analysis.db'));
  assert.equal(migratedCheck.integrity, 'ok');
  assert.deepEqual(migratedCheck.rows, [
    ['000001', 'committed-in-wal-only'],
    ['600519', 'baseline-record'],
  ]);
});

test('installDownloadedUpdate aborts before backup and quitAndInstall when stopBackend times out', async (t) => {
  const updaterEvents = {};
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-update-stop-timeout-'));
  const exeDir = path.join(tempRoot, 'app');
  const userDataDir = path.join(tempRoot, 'userData');
  const exePath = path.join(exeDir, 'Daily Stock Analysis.exe');
  const uninstallPath = path.join(exeDir, 'Uninstall Daily Stock Analysis.exe');
  const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');
  const originalSetTimeout = global.setTimeout;
  let quitAndInstallCalled = false;

  const stuckBackend = new EventEmitter();
  stuckBackend.pid = 42424;
  stuckBackend.killed = false;
  stuckBackend.exitCode = null;
  stuckBackend.signalCode = null;
  stuckBackend.stdout = new EventEmitter();
  stuckBackend.stderr = new EventEmitter();
  stuckBackend.kill = () => {
    stuckBackend.killed = true;
  };

  const fakeUpdater = {
    autoDownload: true,
    autoInstallOnAppQuit: false,
    on: (event, handler) => {
      updaterEvents[event] = handler;
    },
    checkForUpdates: async () => {
      if (typeof updaterEvents['update-downloaded'] === 'function') {
        await updaterEvents['update-downloaded']({
          version: 'v3.13.0',
          releaseDate: '2026-04-25T01:00:00Z',
          releaseName: 'v3.13.0',
        });
      }
    },
    quitAndInstall: () => {
      quitAndInstallCalled = true;
    },
  };

  const mainModule = loadMainModule(t, {
    dialog: {
      showMessageBox: async () => ({ response: 0 }),
    },
    electronUpdater: fakeUpdater,
    platform: 'win32',
    childProcess: {
      spawn: () => {
        const taskkillProc = new EventEmitter();
        taskkillProc.unref = () => undefined;
        return taskkillProc;
      },
    },
    app: {
      isPackaged: true,
      getPath: (name) => (name === 'exe' ? exePath : userDataDir),
      getVersion: () => '3.12.0',
    },
  });

  fs.mkdirSync(exeDir, { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(uninstallPath, '');
  fs.writeFileSync(path.join(exeDir, '.env'), 'RUN_MODE=desktop\n', 'utf-8');

  mainModule.__setMainWindowForTest({
    isDestroyed: () => false,
    webContents: { send: () => undefined },
  });
  mainModule.__setBackendProcessForTest(stuckBackend);
  global.setTimeout = (callback, delay, ...args) => (
    originalSetTimeout(callback, delay >= 1000 ? 0 : delay, ...args)
  );

  t.after(() => {
    global.setTimeout = originalSetTimeout;
    mainModule.__setBackendProcessForTest(null);
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  await mainModule.__getIpcMainHandler('desktop:check-for-updates')();
  await assert.rejects(
    mainModule.__getIpcMainHandler('desktop:install-downloaded-update')(),
    /未能.*停止|取消自动更新/
  );
  const state = await mainModule.__getIpcMainHandler('desktop:get-update-state')();
  assert.equal(state.status, mainModule.UPDATE_STATUS.ERROR);
  assert.equal(quitAndInstallCalled, false);
  assert.equal(fs.existsSync(backupRoot), false);
});

test('bundled backend SQLite helper backs up real WAL with empty PATH and rejects sidecar-only source', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-bundled-helper-'));
  const appDir = path.join(tempRoot, 'app');
  const userDataDir = path.join(tempRoot, 'userData');
  const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');
  const appDbPath = path.join(appDir, 'data', 'stock_analysis.db');
  const backupDbPath = path.join(backupRoot, 'data', 'stock_analysis.db');

  fs.mkdirSync(appDir, { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(path.join(appDir, 'Uninstall Daily Stock Analysis.exe'), '');
  createRealSqliteWalFixture({
    scratchRoot: tempRoot,
    legacyDbPath: appDbPath,
    baselineCode: '600519',
    baselineSummary: 'baseline-record',
    walCode: '000001',
    walSummary: 'committed-in-wal-only',
  });

  // Resolve absolute Python binary BEFORE clearing PATH so the helper wrapper behaves like
  // a self-contained PyInstaller frozen stock_analysis.exe with zero host tools on PATH.
  const absPython = runPythonSqliteHelper('import sys; print(sys.executable)', []).trim();
  const repoMainPy = path.resolve(__dirname, '..', '..', '..', 'main.py');
  const isHostWin = path.sep === '\\' || process.env.OS === 'Windows_NT';
  const helperLauncher = path.join(tempRoot, isHostWin ? 'stock_analysis.cmd' : 'stock_analysis.sh');
  if (isHostWin) {
    fs.writeFileSync(helperLauncher, `@echo off\r\n"${absPython}" "${repoMainPy}" %*\r\n`, 'utf-8');
  } else {
    fs.writeFileSync(helperLauncher, `#!/bin/sh\nexec "${absPython}" "${repoMainPy}" "$@"\n`, 'utf-8');
    fs.chmodSync(helperLauncher, 0o755);
  }

  const originalPath = process.env.PATH;
  const originalBackendPath = process.env.DSA_BACKEND_PATH;

  const mainModule = loadMainModule(t, {
    platform: 'win32',
    app: {
      isPackaged: true,
      getPath: (name) => (name === 'exe' ? path.join(appDir, 'Daily Stock Analysis.exe') : userDataDir),
      getVersion: () => '3.12.0',
    },
  });

  t.after(() => {
    if (originalPath === undefined) {
      delete process.env.PATH;
    } else {
      process.env.PATH = originalPath;
    }
    if (originalBackendPath === undefined) {
      delete process.env.DSA_BACKEND_PATH;
    } else {
      process.env.DSA_BACKEND_PATH = originalBackendPath;
    }
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  process.env.DSA_BACKEND_PATH = helperLauncher;
  process.env.PATH = '';

  mainModule.backupPackagedRuntimeState();

  // Restore PATH for test assertion helper.
  process.env.PATH = originalPath || '';
  assert.equal(fs.existsSync(backupDbPath), true);
  assert.equal(fs.existsSync(`${backupDbPath}-wal`), false);
  const backupCheck = readRealSqliteRowsAndIntegrity(backupDbPath);
  assert.equal(backupCheck.integrity, 'ok');
  assert.deepEqual(backupCheck.rows, [
    ['000001', 'committed-in-wal-only'],
    ['600519', 'baseline-record'],
  ]);

  // Incomplete sidecar-only source (no main DB) must throw instead of silently skipping.
  fs.rmSync(appDbPath, { force: true });
  fs.writeFileSync(`${appDbPath}-wal`, 'orphan-source-wal', 'utf-8');
  assert.throws(() => mainModule.backupPackagedRuntimeState(), /Incomplete SQLite database family/i);
});

test('Windows live-publication WAL lock rolls back previous live family and blocks startup until retry succeeds', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-win-live-rollback-'));
  const appDir = path.join(tempRoot, 'app');
  const resourcesPath = path.join(tempRoot, 'resources');
  const userDataDir = path.join(tempRoot, 'userData');
  const exePath = path.join(appDir, 'Daily Stock Analysis.exe');
  const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');
  const backupDbPath = path.join(backupRoot, 'data', 'stock_analysis.db');
  const liveDbPath = path.join(appDir, 'data', 'stock_analysis.db');
  const manifestPath = path.join(backupRoot, 'runtime-state.json');

  const originalResourcesPathDescriptor = Object.getOwnPropertyDescriptor(process, 'resourcesPath');
  Object.defineProperty(process, 'resourcesPath', {
    configurable: true,
    writable: true,
    value: resourcesPath,
  });

  fs.mkdirSync(path.join(resourcesPath, 'backend', 'stock_analysis'), { recursive: true });
  fs.mkdirSync(appDir, { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(exePath, '');
  fs.writeFileSync(path.join(appDir, 'Uninstall Daily Stock Analysis.exe'), '');
  fs.writeFileSync(path.join(resourcesPath, 'backend', 'stock_analysis', 'stock_analysis.exe'), '');

  // Seed a real SQLite backup DB+WAL and a separate real live DB+WAL on disk.
  createRealSqliteWalFixture({
    scratchRoot: path.join(tempRoot, 'seed-backup'),
    legacyDbPath: backupDbPath,
    baselineCode: '600519',
    baselineSummary: 'backup-base',
    walCode: '000001',
    walSummary: 'backup-wal-row',
  });
  createRealSqliteWalFixture({
    scratchRoot: path.join(tempRoot, 'seed-live'),
    legacyDbPath: liveDbPath,
    baselineCode: '600519',
    baselineSummary: 'live-prev-base',
    walCode: '300750',
    walSummary: 'live-prev-wal',
  });
  fs.writeFileSync(
    manifestPath,
    JSON.stringify({
      appVersion: '3.12.0',
      files: [path.join('data', 'stock_analysis.db'), path.join('data', 'stock_analysis.db-wal')],
    }),
    'utf-8'
  );

  // Inject failure AFTER the live main DB has already been moved into rollbackDir,
  // right when moving the locked live -wal file.
  const originalRenameSync = fs.renameSync;
  let lockLiveWal = true;
  let sawLiveMainMoveBeforeWalFail = false;
  fs.renameSync = (from, to) => {
    if (lockLiveWal && from === liveDbPath) {
      sawLiveMainMoveBeforeWalFail = true;
    }
    if (lockLiveWal && from === `${liveDbPath}-wal`) {
      const err = new Error('EBUSY: live WAL locked');
      err.code = 'EBUSY';
      throw err;
    }
    return originalRenameSync(from, to);
  };

  let spawnCalls = 0;
  let readyCallback = null;
  function fakeBrowserWindow() {
    return {
      isDestroyed: () => false,
      setBackgroundColor: () => undefined,
      once: () => undefined,
      webContents: {
        on: () => undefined,
        setWindowOpenHandler: () => undefined,
        send: () => undefined,
        getURL: () => 'file:///loading.html',
      },
      loadFile: async () => undefined,
      loadURL: async () => undefined,
    };
  }
  const fakeNet = {
    createServer: () => {
      const server = new EventEmitter();
      server.once = (event, handler) => {
        server.on(event, handler);
        return server;
      };
      server.listen = () => {
        process.nextTick(() => server.emit('listening'));
        return server;
      };
      server.close = (cb) => {
        if (cb) {
          process.nextTick(cb);
        }
      };
      return server;
    },
  };
  let winWalSpawnedToken = '';
  const fakeHttp = createVerifiedHealthHttpMock(() => winWalSpawnedToken);

  const mainModule = loadMainModule(t, {
    platform: 'win32',
    browserWindow: fakeBrowserWindow,
    http: fakeHttp,
    net: fakeNet,
    childProcess: {
      execFileSync: require('child_process').execFileSync,
      spawn: (_cmd, _args, options) => {
        spawnCalls += 1;
        winWalSpawnedToken = options?.env?.DSA_DESKTOP_SESSION_TOKEN || '';
        const proc = new EventEmitter();
        proc.pid = 6161;
        proc.exitCode = null;
        proc.signalCode = null;
        proc.stdout = new EventEmitter();
        proc.stderr = new EventEmitter();
        proc.kill = () => {
          proc.exitCode = 0;
          proc.emit('exit', 0, null);
        };
        return proc;
      },
    },
    app: {
      isPackaged: true,
      getVersion: () => '3.13.0',
      getPath: (name) => (name === 'exe' ? exePath : userDataDir),
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
    electronUpdater: {
      autoDownload: false,
      autoInstallOnAppQuit: false,
      on: () => undefined,
      checkForUpdates: async () => undefined,
    },
  });

  mainModule.__setDesktopUpdateCheckerForTest(async ({ currentVersion }) => ({
    status: mainModule.UPDATE_STATUS.UP_TO_DATE,
    currentVersion,
  }));

  t.after(() => {
    fs.renameSync = originalRenameSync;
    mainModule.__setDesktopUpdateCheckerForTest(null);
    if (originalResourcesPathDescriptor) {
      Object.defineProperty(process, 'resourcesPath', originalResourcesPathDescriptor);
    } else {
      delete process.resourcesPath;
    }
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  await readyCallback();
  assert.equal(sawLiveMainMoveBeforeWalFail, true);
  assert.equal(spawnCalls, 0);
  const blockedState = await mainModule.__getIpcMainHandler('desktop:get-startup-state')();
  assert.equal(blockedState.stage, mainModule.STARTUP_STAGE.ERROR);
  assert.equal(blockedState.failedStage, mainModule.STARTUP_STAGE.INITIALIZING);
  assert.match(blockedState.error, /restore failed/i);

  // Previous live DB + WAL must both be rolled back intact (no mixed new-DB + old-WAL!).
  const liveAfterRollback = readRealSqliteRowsAndIntegrity(liveDbPath);
  assert.equal(liveAfterRollback.integrity, 'ok');
  assert.deepEqual(liveAfterRollback.rows, [
    ['300750', 'live-prev-wal'],
    ['600519', 'live-prev-base'],
  ]);
  assert.deepEqual(JSON.parse(fs.readFileSync(manifestPath, 'utf-8')).files, [
    path.join('data', 'stock_analysis.db'),
    path.join('data', 'stock_analysis.db-wal'),
  ]);

  // Clear the lock and retry startup -> restore succeeds atomically and backend starts.
  lockLiveWal = false;
  const recoveredState = await mainModule.__getIpcMainHandler('desktop:retry-startup')();
  assert.equal(recoveredState.stage, mainModule.STARTUP_STAGE.READY);
  assert.equal(spawnCalls, 1);
  assert.equal(fs.existsSync(`${liveDbPath}-wal`), false);
  const finalRestored = readRealSqliteRowsAndIntegrity(liveDbPath);
  assert.equal(finalRestored.integrity, 'ok');
  assert.deepEqual(finalRestored.rows, [
    ['000001', 'backup-wal-row'],
    ['600519', 'backup-base'],
  ]);
});

test('macOS migration enforces contested fs.linkSync EEXIST, recovery classification, and EACCES startup error UI', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-mac-edges-'));
  const oldAppDir = path.join(tempRoot, 'Daily Stock Analysis.app', 'Contents', 'MacOS');
  const userDataDir = path.join(tempRoot, 'userData');
  const exePath = path.join(oldAppDir, 'Daily Stock Analysis');
  const oldDbPath = path.join(oldAppDir, 'data', 'stock_analysis.db');
  const targetDbPath = path.join(userDataDir, 'data', 'stock_analysis.db');

  fs.mkdirSync(oldAppDir, { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(exePath, '');
  createRealSqliteWalFixture({
    scratchRoot: path.join(tempRoot, 'seed-race'),
    legacyDbPath: oldDbPath,
    baselineCode: '600519',
    baselineSummary: 'legacy-loser',
    walCode: '000001',
    walSummary: 'legacy-wal-loser',
  });

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    app: {
      isPackaged: true,
      getPath: (name) => (name === 'exe' ? exePath : userDataDir),
    },
  });

  const originalLinkSync = fs.linkSync;
  let linkContested = false;
  fs.linkSync = (src, dest) => {
    if (dest === targetDbPath && !fs.existsSync(dest)) {
      linkContested = true;
      runPythonSqliteHelper(
        `
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
try:
    conn.execute("CREATE TABLE analysis_history (code TEXT PRIMARY KEY, summary TEXT NOT NULL)")
    conn.execute("INSERT INTO analysis_history(code, summary) VALUES ('600519', 'concurrent-winner')")
    conn.commit()
finally:
    conn.close()
`,
        [dest]
      );
    }
    return originalLinkSync(src, dest);
  };

  t.after(() => {
    fs.linkSync = originalLinkSync;
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  // 1) Genuine contested fs.linkSync EEXIST preserves concurrent winner and cleans temp dirs.
  const raceResult = mainModule.migrateMacPackagedRuntimeState();
  fs.linkSync = originalLinkSync;
  assert.equal(linkContested, true);
  assert.equal(raceResult.failed.length, 1);
  assert.match(raceResult.failed[0], /EEXIST/i);
  const winnerCheck = readRealSqliteRowsAndIntegrity(targetDbPath);
  assert.equal(winnerCheck.integrity, 'ok');
  assert.deepEqual(winnerCheck.rows, [['600519', 'concurrent-winner']]);
  assert.equal(
    fs.readdirSync(path.dirname(targetDbPath)).some((n) => n.startsWith('.dsa-sqlite-migrate-')),
    false
  );

  // 2) Target directory instead of regular file fails closed.
  fs.rmSync(targetDbPath, { force: true });
  fs.mkdirSync(targetDbPath, { recursive: true });
  const dirTargetRes = mainModule.migrateMacPackagedRuntimeState();
  assert.equal(dirTargetRes.failed.length, 1);
  assert.match(dirTargetRes.failed[0], /not a regular file: directory/i);

  // 3) Source sidecar-only (no legacy main DB) fails closed.
  fs.rmSync(targetDbPath, { recursive: true, force: true });
  fs.rmSync(oldDbPath, { force: true });
  fs.writeFileSync(`${oldDbPath}-wal`, 'legacy-orphan-wal', 'utf-8');
  const sidecarOnlyRes = mainModule.migrateMacPackagedRuntimeState();
  assert.equal(sidecarOnlyRes.failed.length, 1);
  assert.match(sidecarOnlyRes.failed[0], /incomplete legacy SQLite family/i);

  // 4) Orphaned target WAL when legacy bundle has NO DB files at all still fails closed.
  fs.rmSync(path.join(oldAppDir, 'data'), { recursive: true, force: true });
  fs.writeFileSync(`${targetDbPath}-wal`, 'orphan-target-wal', 'utf-8');
  const orphanNoLegacyRes = mainModule.migrateMacPackagedRuntimeState();
  assert.equal(orphanNoLegacyRes.failed.length, 1);
  assert.match(orphanNoLegacyRes.failed[0], /orphaned target SQLite sidecar/i);

  // 5) EACCES during createWindow initial discovery creates BrowserWindow and routes to ERROR/INITIALIZING.
  fs.rmSync(`${targetDbPath}-wal`, { force: true });
  const originalLstatSync = fs.lstatSync;
  let browserWindowsCreated = 0;
  let spawnCalls = 0;
  let readyCallback = null;
  const eaccesModule = loadMainModule(t, {
    platform: 'darwin',
    browserWindow: function fakeWin() {
      browserWindowsCreated += 1;
      return {
        isDestroyed: () => false,
        setBackgroundColor: () => undefined,
        once: () => undefined,
        webContents: {
          on: () => undefined,
          setWindowOpenHandler: () => undefined,
          send: () => undefined,
          getURL: () => 'file:///loading.html',
        },
        loadFile: async () => undefined,
        loadURL: async () => undefined,
      };
    },
    childProcess: {
      spawn: () => {
        spawnCalls += 1;
        return new EventEmitter();
      },
    },
    app: {
      isPackaged: true,
      getVersion: () => '3.36.0',
      getPath: (name) => (name === 'exe' ? exePath : userDataDir),
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
    electronUpdater: {
      autoDownload: false,
      autoInstallOnAppQuit: false,
      on: () => undefined,
      checkForUpdates: async () => undefined,
    },
  });

  fs.lstatSync = (targetPath, ...rest) => {
    if (targetPath === targetDbPath) {
      const err = new Error('EACCES: permission denied');
      err.code = 'EACCES';
      throw err;
    }
    return originalLstatSync(targetPath, ...rest);
  };
  try {
    await readyCallback();
  } finally {
    fs.lstatSync = originalLstatSync;
  }
  assert.equal(browserWindowsCreated, 1);
  assert.equal(spawnCalls, 0);
  const eaccesState = await eaccesModule.__getIpcMainHandler('desktop:get-startup-state')();
  assert.equal(eaccesState.stage, eaccesModule.STARTUP_STAGE.ERROR);
  assert.equal(eaccesState.failedStage, eaccesModule.STARTUP_STAGE.INITIALIZING);
  assert.match(eaccesState.error, /EACCES/i);
});

test('Windows restore rejects corrupt backup header, malformed manifest, live directory, and retains rollbackDir on incomplete rollback', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-win-hardening-'));
  const appDir = path.join(tempRoot, 'app');
  const userDataDir = path.join(tempRoot, 'userData');
  const backupRoot = path.join(userDataDir, '.dsa-desktop-update-backup');
  const backupDbPath = path.join(backupRoot, 'data', 'stock_analysis.db');
  const liveDbPath = path.join(appDir, 'data', 'stock_analysis.db');
  const manifestPath = path.join(backupRoot, 'runtime-state.json');

  fs.mkdirSync(path.dirname(backupDbPath), { recursive: true });
  fs.mkdirSync(appDir, { recursive: true });
  fs.writeFileSync(path.join(appDir, 'Uninstall Daily Stock Analysis.exe'), '');
  createRealSqliteWalFixture({
    scratchRoot: path.join(tempRoot, 'seed-live'),
    legacyDbPath: liveDbPath,
    baselineCode: '600519',
    baselineSummary: 'live-intact',
    walCode: '300750',
    walSummary: 'live-wal-intact',
  });

  const mainModule = loadMainModule(t, {
    platform: 'win32',
    app: {
      isPackaged: true,
      getPath: (name) => (name === 'exe' ? path.join(appDir, 'Daily Stock Analysis.exe') : userDataDir),
      getVersion: () => '3.13.0',
    },
  });

  const originalRenameSync = fs.renameSync;
  t.after(() => {
    fs.renameSync = originalRenameSync;
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  // 1) Corrupt single-file backup DB header must fail SQLite validation and leave live DB untouched.
  fs.writeFileSync(backupDbPath, 'damaged-header-not-sqlite', 'utf-8');
  fs.writeFileSync(
    manifestPath,
    JSON.stringify({ appVersion: '3.12.0', files: [path.join('data', 'stock_analysis.db')] }),
    'utf-8'
  );
  const corruptRes = mainModule.restorePackagedRuntimeStateFromBackup();
  assert.equal(corruptRes.failed.length, 1);
  assert.equal(readRealSqliteRowsAndIntegrity(liveDbPath).integrity, 'ok');
  assert.deepEqual(readRealSqliteRowsAndIntegrity(liveDbPath).rows, [
    ['300750', 'live-wal-intact'],
    ['600519', 'live-intact'],
  ]);

  // 2) Malformed manifest JSON must fail closed instead of returning empty success.
  fs.writeFileSync(manifestPath, '{corrupt-json', 'utf-8');
  const malformedRes = mainModule.restorePackagedRuntimeStateFromBackup();
  assert.equal(malformedRes.failed.length, 1);
  assert.match(malformedRes.failed[0], /Malformed update backup manifest/i);

  // 3) Directory at live DB sidecar path must abort without deleting directory contents.
  createRealSqliteWalFixture({
    scratchRoot: path.join(tempRoot, 'seed-good-backup'),
    legacyDbPath: backupDbPath,
    baselineCode: '600519',
    baselineSummary: 'good-backup',
    walCode: '000001',
    walSummary: 'good-wal',
  });
  fs.rmSync(`${backupDbPath}-wal`, { force: true });
  fs.rmSync(`${backupDbPath}-shm`, { force: true });
  fs.writeFileSync(
    manifestPath,
    JSON.stringify({ appVersion: '3.12.0', files: [path.join('data', 'stock_analysis.db')] }),
    'utf-8'
  );
  const unexpectedDir = `${liveDbPath}-journal`;
  fs.mkdirSync(unexpectedDir, { recursive: true });
  fs.writeFileSync(path.join(unexpectedDir, 'precious.txt'), 'keep-me', 'utf-8');
  const dirRes = mainModule.restorePackagedRuntimeStateFromBackup();
  assert.equal(dirRes.failed.length, 1);
  assert.match(dirRes.failed[0], /Unexpected directory/i);
  assert.equal(fs.readFileSync(path.join(unexpectedDir, 'precious.txt'), 'utf-8'), 'keep-me');
  fs.rmSync(unexpectedDir, { recursive: true, force: true });

  // 4) Incomplete rollback (live DB recreated while WAL locked) must preserve rollbackDir on disk.
  createRealSqliteWalFixture({
    scratchRoot: path.join(tempRoot, 'seed-live-reseed'),
    legacyDbPath: liveDbPath,
    baselineCode: '600519',
    baselineSummary: 'live-before-incomplete-rollback',
    walCode: '300750',
    walSummary: 'live-wal-before-incomplete-rollback',
  });
  fs.renameSync = (from, to) => {
    if (from === `${liveDbPath}-wal`) {
      fs.writeFileSync(liveDbPath, 'recreated-by-other-process', 'utf-8');
      throw new Error('EBUSY: wal locked');
    }
    return originalRenameSync(from, to);
  };
  const incompleteRollbackRes = mainModule.restorePackagedRuntimeStateFromBackup();
  fs.renameSync = originalRenameSync;
  assert.equal(incompleteRollbackRes.failed.length, 1);
  assert.match(incompleteRollbackRes.failed[0], /rollback incomplete.*preserved live database copy/i);
  const preservedDirs = fs
    .readdirSync(path.dirname(liveDbPath))
    .filter((name) => name.startsWith('.dsa-sqlite-live-rollback-'));
  assert.equal(preservedDirs.length, 1);
});

test('macOS desktop migration resolves persisted installer pending-migration marker before startup', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-mac-pending-marker-'));
  const appDir = path.join(tempRoot, 'Daily Stock Analysis.app', 'Contents', 'MacOS');
  const userDataDir = path.join(tempRoot, 'userData');
  const exePath = path.join(appDir, 'Daily Stock Analysis');
  const stagedDir = path.join(userDataDir, 'data', '.dsa-sqlite-migrate.crash1');
  const stagedDb = path.join(stagedDir, 'stock_analysis.db');
  const markerPath = path.join(userDataDir, 'data', '.dsa-sqlite-pending-migration');

  fs.mkdirSync(appDir, { recursive: true });
  fs.mkdirSync(stagedDir, { recursive: true });
  fs.writeFileSync(exePath, '');
  createRealSqliteWalFixture({
    scratchRoot: path.join(tempRoot, 'seed-pending'),
    legacyDbPath: stagedDb,
    baselineCode: '600519',
    baselineSummary: 'pending-migrated-row',
    walCode: '000001',
    walSummary: 'pending-wal-row',
  });
  fs.writeFileSync(markerPath, '.dsa-sqlite-migrate.crash1/stock_analysis.db\n', 'utf-8');

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    app: {
      isPackaged: true,
      getPath: (name) => (name === 'exe' ? exePath : userDataDir),
    },
  });

  t.after(() => {
    fs.rmSync(tempRoot, { recursive: true, force: true });
  });

  const installLock = path.join(tempRoot, '.Daily Stock Analysis.app.install.lock');
  const targetDb = path.join(userDataDir, 'data', 'stock_analysis.db');
  fs.mkdirSync(installLock);
  assert.match(mainModule.migrateMacPackagedRuntimeState().failed[0], /installer is handling/);
  assert.equal(fs.existsSync(targetDb), false);
  assert.equal(fs.existsSync(stagedDb), true);
  fs.rmdirSync(installLock);

  runPythonSqliteHelper(
    'import sqlite3, sys; db = sqlite3.connect(sys.argv[1]); db.execute("CREATE TABLE analysis_history (code TEXT, summary TEXT)"); db.close()',
    [targetDb]
  );
  const originalTarget = fs.readFileSync(targetDb);
  assert.match(mainModule.migrateMacPackagedRuntimeState().failed[0], /Snapshot preserved/);
  assert.deepEqual(fs.readFileSync(targetDb), originalTarget);
  assert.equal(fs.existsSync(markerPath), true);
  assert.equal(fs.existsSync(stagedDb), true);
  fs.unlinkSync(targetDb);

  const rmSync = fs.rmSync;
  const cleanupMock = t.mock.method(fs, 'rmSync', (filepath, options) => {
    if (filepath === markerPath) {
      throw new Error('simulated interruption before marker cleanup');
    }
    return rmSync(filepath, options);
  });
  const res = mainModule.migrateMacPackagedRuntimeState();
  assert.deepEqual(res.failed, []);
  assert.deepEqual(res.migrated, [path.join('data', 'stock_analysis.db')]);
  assert.equal(fs.existsSync(markerPath), true);
  assert.equal(fs.existsSync(path.join(stagedDir, 'verified.db')), true);
  cleanupMock.mock.restore();

  const retry = mainModule.migrateMacPackagedRuntimeState();
  assert.deepEqual(retry.failed, []);
  assert.deepEqual(retry.migrated, []);
  assert.equal(fs.existsSync(markerPath), false);
  assert.equal(fs.existsSync(stagedDir), false);
  const targetCheck = readRealSqliteRowsAndIntegrity(targetDb);
  assert.equal(targetCheck.integrity, 'ok');
  assert.deepEqual(targetCheck.rows, [
    ['000001', 'pending-wal-row'],
    ['600519', 'pending-migrated-row'],
  ]);
});

test('desktop session token is generated per launch, overrides sourceEnv, and sets HttpOnly strict cookie before loadURL', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-session-cookie-'));
  const userDataDir = path.join(tempRoot, 'userData');
  fs.mkdirSync(userDataDir, { recursive: true });
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  const callOrder = [];
  const spawnEnvs = [];
  const setCookies = [];
  let portCounter = 8120;
  let readyCallback = null;

  const fakeNet = {
    createServer: () => {
      const server = new EventEmitter();
      server.listen = () => {
        process.nextTick(() => server.emit('listening'));
      };
      server.close = (cb) => {
        if (typeof cb === 'function') cb();
      };
      return server;
    },
  };

  const fakeHttp = createVerifiedHealthHttpMock(
    () => spawnEnvs[spawnEnvs.length - 1]?.DSA_DESKTOP_SESSION_TOKEN || ''
  );

  function FakeWindow() {
    const winCookies = [];
    return {
      isDestroyed: () => false,
      setBackgroundColor: () => undefined,
      once: () => undefined,
      destroy: () => undefined,
      setContentSize: () => undefined,
      webContents: {
        id: 1,
        on: () => undefined,
        getURL: () => `http://127.0.0.1:${portCounter}/?desktop_version=3.36.0`,
        send: () => undefined,
        setWindowOpenHandler: () => undefined,
        executeJavaScript: async () => ({ contentType: 'text/html', width: 1080, height: 1200 }),
        capturePage: async () => ({
          isEmpty: () => false,
          toPNG: () => Buffer.from('share-png'),
        }),
        session: {
          cookies: {
            set: async (details) => {
              winCookies.push(details);
              setCookies.push(details);
              callOrder.push(`cookie:${details.url}:${details.name}`);
            },
          },
        },
      },
      loadFile: async (filePath) => {
        callOrder.push(`loadFile:${path.basename(filePath)}`);
      },
      loadURL: async (url) => {
        callOrder.push(`loadURL:${url}`);
      },
    };
  }
  FakeWindow.getAllWindows = () => [];

  let failFirstSpawn = true;
  const mainModule = loadMainModule(t, {
    platform: 'win32',
    browserWindow: FakeWindow,
    http: fakeHttp,
    net: fakeNet,
    childProcess: {
      spawn: (_cmd, _args, options) => {
        if (failFirstSpawn) {
          failFirstSpawn = false;
          throw new Error('initial spawn error');
        }
        spawnEnvs.push(options.env);
        const proc = new EventEmitter();
        proc.pid = 9090;
        proc.exitCode = null;
        proc.signalCode = null;
        proc.stdout = new EventEmitter();
        proc.stderr = new EventEmitter();
        return proc;
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
  });

  mainModule.__setDesktopUpdateCheckerForTest(async ({ currentVersion }) => ({
    status: mainModule.UPDATE_STATUS.UP_TO_DATE,
    currentVersion,
  }));
  t.after(() => mainModule.__setDesktopUpdateCheckerForTest(null));

  const initialToken = mainModule.__getDesktopSessionTokenForTest();
  assert.match(initialToken, /^[0-9a-f]{64}$/);

  const builtEnv = mainModule.buildBackendEnvironment({
    envFile: path.join(userDataDir, '.env'),
    dbPath: path.join(userDataDir, 'data', 'stock_analysis.db'),
    logDir: path.join(userDataDir, 'logs'),
    port: 8000,
    sourceEnv: {
      DSA_DESKTOP_SESSION_TOKEN: 'attacker-preseeded-token',
    },
  });
  assert.equal(builtEnv.DSA_DESKTOP_SESSION_TOKEN, initialToken);

  await readyCallback();
  assert.equal(setCookies.length, 0);

  // Recovery retry must rotate a fresh token, verify health proof, and set HttpOnly
  // sameSite=strict cookie BEFORE mainWindow.loadURL.
  const retryState = await mainModule.__getIpcMainHandler('desktop:retry-startup')();
  assert.equal(retryState.stage, mainModule.STARTUP_STAGE.READY);
  assert.equal(spawnEnvs.length, 1);
  const launchedSessionToken = spawnEnvs[0].DSA_DESKTOP_SESSION_TOKEN;
  assert.match(launchedSessionToken, /^[0-9a-f]{64}$/);
  assert.notEqual(launchedSessionToken, initialToken);
  assert.equal(setCookies.length, 1);
  assert.deepEqual(setCookies[0], {
    url: 'http://127.0.0.1:8000/',
    name: 'dsa_desktop_session',
    value: launchedSessionToken,
    path: '/',
    secure: false,
    httpOnly: true,
    sameSite: 'strict',
  });
  const mainCookieIdx = callOrder.indexOf('cookie:http://127.0.0.1:8000/:dsa_desktop_session');
  const mainLoadIdx = callOrder.findIndex((entry) => entry.startsWith('loadURL:http://127.0.0.1:8000/'));
  assert.equal(mainCookieIdx >= 0 && mainLoadIdx > mainCookieIdx, true);

  // Share image renderWindow must also receive the active launch session cookie before renderWindow.loadURL.
  portCounter = 8000;
  await mainModule.renderDesktopShareImage(42, {
    BrowserWindowClass: FakeWindow,
    backendOrigin: 'http://127.0.0.1:8000',
  });
  assert.equal(setCookies.length, 2);
  assert.equal(setCookies[1].value, launchedSessionToken);
  assert.equal(setCookies[1].httpOnly, true);
  assert.equal(setCookies[1].sameSite, 'strict');
  const shareCookieIdx = callOrder.lastIndexOf('cookie:http://127.0.0.1:8000/:dsa_desktop_session');
  const shareLoadIdx = callOrder.indexOf('loadURL:http://127.0.0.1:8000/api/v1/history/42/share-image-html');
  assert.equal(shareCookieIdx > mainLoadIdx && shareLoadIdx > shareCookieIdx, true);
});

test('setWindowOpenHandler and will-navigate enforce http/https allowlist and trusted origin guard', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-nav-guard-'));
  const userDataDir = path.join(tempRoot, 'userData');
  fs.mkdirSync(userDataDir, { recursive: true });
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  const openedExternalUrls = [];
  const webContentsListeners = new Map();
  let windowOpenHandler = null;
  let readyCallback = null;

  const fakeNet = {
    createServer: () => {
      const server = new EventEmitter();
      server.listen = () => {
        process.nextTick(() => server.emit('listening'));
      };
      server.close = (cb) => {
        if (typeof cb === 'function') cb();
      };
      return server;
    },
  };

  let navSpawnedToken = '';
  const fakeHttp = createVerifiedHealthHttpMock(() => navSpawnedToken);

  function FakeWindow() {
    return {
      isDestroyed: () => false,
      setBackgroundColor: () => undefined,
      once: () => undefined,
      webContents: {
        id: 1,
        on: (event, listener) => {
          webContentsListeners.set(event, listener);
        },
        getURL: () => 'http://127.0.0.1:8000/',
        send: () => undefined,
        setWindowOpenHandler: (handler) => {
          windowOpenHandler = handler;
        },
      },
      loadFile: async () => undefined,
      loadURL: async () => undefined,
    };
  }
  FakeWindow.getAllWindows = () => [];

  const mainModule = loadMainModule(t, {
    platform: 'win32',
    browserWindow: FakeWindow,
    http: fakeHttp,
    net: fakeNet,
    shell: {
      openExternal: async (url) => {
        openedExternalUrls.push(url);
        return true;
      },
    },
    childProcess: {
      spawn: (_cmd, _args, options) => {
        navSpawnedToken = options?.env?.DSA_DESKTOP_SESSION_TOKEN || '';
        const proc = new EventEmitter();
        proc.pid = 5050;
        proc.exitCode = null;
        proc.signalCode = null;
        proc.stdout = new EventEmitter();
        proc.stderr = new EventEmitter();
        return proc;
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
  });

  mainModule.__setDesktopUpdateCheckerForTest(async ({ currentVersion }) => ({
    status: mainModule.UPDATE_STATUS.UP_TO_DATE,
    currentVersion,
  }));
  t.after(() => mainModule.__setDesktopUpdateCheckerForTest(null));

  await readyCallback();
  assert.equal(typeof windowOpenHandler, 'function');
  const willNavigate = webContentsListeners.get('will-navigate');
  assert.equal(typeof willNavigate, 'function');

  // 1) setWindowOpenHandler blocks dangerous schemes and allows only http/https.
  for (const unsafeUrl of [
    'file:///C:/Windows/System32/calc.exe',
    'smb://attacker.example/share/payload',
    'ms-msdt:/id PCWDiagnostic /skip force',
    'javascript:alert(1)',
    'data:text/html,<script>alert(1)</script>',
    'mailto:victim@example.com',
    'not a valid url',
  ]) {
    const res = windowOpenHandler({ url: unsafeUrl });
    assert.deepEqual(res, { action: 'deny' });
  }
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(openedExternalUrls, []);

  assert.deepEqual(windowOpenHandler({ url: 'https://github.com/ZhuLinsen/daily_stock_analysis' }), {
    action: 'deny',
  });
  assert.deepEqual(windowOpenHandler({ url: 'http://finance.sina.com.cn/realstock' }), {
    action: 'deny',
  });
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(openedExternalUrls, [
    'https://github.com/ZhuLinsen/daily_stock_analysis',
    'http://finance.sina.com.cn/realstock',
  ]);

  // 2) will-navigate allows trusted backend origin and loading.html, prevents & routes external http/https,
  //    and blocks dangerous non-http protocols without calling openExternal.
  openedExternalUrls.length = 0;
  const triggerNavigate = (url) => {
    let prevented = false;
    willNavigate(
      {
        preventDefault: () => {
          prevented = true;
        },
      },
      url
    );
    return prevented;
  };

  assert.equal(triggerNavigate('http://127.0.0.1:8000/settings?tab=llm'), false);
  const loadingFileUrl = require('node:url')
    .pathToFileURL(path.resolve(__dirname, '..', 'renderer', 'loading.html'))
    .toString();
  assert.equal(triggerNavigate(`${loadingFileUrl}?error=timeout`), false);

  // Untrusted local port, external https site, arbitrary local file, and custom schemes must preventDefault.
  assert.equal(triggerNavigate('https://example.com/phishing'), true);
  assert.equal(triggerNavigate('http://127.0.0.1:9999/untrusted-port'), true);
  assert.equal(triggerNavigate('file:///C:/Windows/win.ini'), true);
  assert.equal(triggerNavigate('ms-msdt:/id PCWDiagnostic'), true);
  assert.equal(triggerNavigate('javascript:alert(document.domain)'), true);
  await new Promise((resolve) => setImmediate(resolve));

  assert.deepEqual(openedExternalUrls, [
    'https://example.com/phishing',
    'http://127.0.0.1:9999/untrusted-port',
  ]);
});

test('before-quit prevents default once, awaits stopBackend with re-entrancy guard, and quits cleanly', async (t) => {
  const appListeners = new Map();
  let quitCalls = 0;
  let releaseBackendExit = null;
  let killCalls = 0;

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    app: {
      on: (event, handler) => {
        appListeners.set(event, handler);
      },
      quit: () => {
        quitCalls += 1;
        const beforeQuit = appListeners.get('before-quit');
        if (beforeQuit) {
          let reentrantPrevented = false;
          beforeQuit({
            preventDefault: () => {
              reentrantPrevented = true;
            },
          });
          assert.equal(reentrantPrevented, false);
        }
      },
    },
  });

  const beforeQuit = appListeners.get('before-quit');
  assert.equal(typeof beforeQuit, 'function');

  // 1) When no backend is running, before-quit must NOT preventDefault (keeps quitAndInstall working).
  let idlePrevented = false;
  beforeQuit({
    preventDefault: () => {
      idlePrevented = true;
    },
  });
  assert.equal(idlePrevented, false);
  assert.equal(quitCalls, 0);

  // 2) When backend is running, before-quit prevents default once, ignores duplicate concurrent triggers,
  //    waits for backend exit, and calls app.quit() cleanly.
  const fakeBackend = new EventEmitter();
  fakeBackend.pid = 7171;
  fakeBackend.exitCode = null;
  fakeBackend.signalCode = null;
  fakeBackend.kill = () => {
    killCalls += 1;
  };
  const exitGate = new Promise((resolve) => {
    releaseBackendExit = () => {
      fakeBackend.exitCode = 0;
      fakeBackend.emit('exit', 0, null);
      resolve();
    };
  });
  mainModule.__setBackendProcessForTest(fakeBackend);
  t.after(() => mainModule.__setBackendProcessForTest(null));

  let firstPrevented = false;
  beforeQuit({
    preventDefault: () => {
      firstPrevented = true;
    },
  });
  assert.equal(firstPrevented, true);
  assert.equal(killCalls, 1);
  assert.equal(quitCalls, 0);

  // Duplicate before-quit while stopBackend is still awaiting must still preventDefault without double-stopping.
  let duplicatePrevented = false;
  beforeQuit({
    preventDefault: () => {
      duplicatePrevented = true;
    },
  });
  assert.equal(duplicatePrevented, true);
  assert.equal(killCalls, 1);
  assert.equal(quitCalls, 0);

  releaseBackendExit();
  await exitGate;
  await new Promise((resolve) => setImmediate(resolve));

  assert.equal(quitCalls, 1);
  assert.equal(mainModule.__getBackendProcessForTest(), null);
});

test('handleAppBeforeQuit still finishes and calls app.quit after bounded timeout when backend hangs', async (t) => {
  let quitCalls = 0;
  const mainModule = loadMainModule(t, {
    platform: 'linux',
    app: {
      quit: () => {
        quitCalls += 1;
      },
    },
  });

  const hungBackend = new EventEmitter();
  hungBackend.pid = 8282;
  hungBackend.exitCode = null;
  hungBackend.signalCode = null;
  hungBackend.kill = () => undefined;
  mainModule.__setBackendProcessForTest(hungBackend);
  t.after(() => mainModule.__setBackendProcessForTest(null));

  let prevented = false;
  await mainModule.handleAppBeforeQuit(
    {
      preventDefault: () => {
        prevented = true;
      },
    },
    { timeoutMs: 25, sigkillAfterMs: 10 }
  );

  assert.equal(prevented, true);
  assert.equal(quitCalls, 1);
});

test('startup rejects unverified HTTP 200 rogue server without setting cookie and rotates token on retry', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-health-identity-'));
  const userDataDir = path.join(tempRoot, 'userData');
  fs.mkdirSync(userDataDir, { recursive: true });
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  const spawnedTokens = [];
  const spawnedProcs = [];
  const setCookies = [];
  const loadedUrls = [];
  let probeAttempt = 0;
  let rogueMode = true;
  let readyCallback = null;

  const fakeNet = {
    createServer: () => {
      const server = new EventEmitter();
      server.listen = () => {
        process.nextTick(() => server.emit('listening'));
      };
      server.close = (cb) => {
        if (typeof cb === 'function') cb();
      };
      return server;
    },
  };

  const fakeHttp = {
    get: (_url, optionsOrCallback, maybeCallback) => {
      const hasOptions = typeof optionsOrCallback === 'object' && optionsOrCallback !== null;
      const options = hasOptions ? optionsOrCallback : {};
      const onResponse = hasOptions ? maybeCallback : optionsOrCallback;
      const req = new EventEmitter();
      req.destroyed = false;
      req.setTimeout = () => undefined;
      req.destroy = () => {
        req.destroyed = true;
      };
      probeAttempt += 1;
      process.nextTick(() => {
        const res = new EventEmitter();
        res.statusCode = 200;
        res.resume = () => undefined;
        const challenge = options.headers?.['X-DSA-Desktop-Challenge'] || '';
        if (rogueMode) {
          // Probe 1: rogue server returns 200 with no proof header.
          // Probe 2: rogue server returns 200 with forged/wrong proof, then real backend exits on port bind failure.
          res.headers = probeAttempt === 1
            ? {}
            : { 'x-dsa-desktop-health-proof': '0'.repeat(64) };
          if (probeAttempt >= 2 && spawnedProcs[0] && spawnedProcs[0].exitCode === null) {
            setTimeout(() => {
              spawnedProcs[0].exitCode = 1;
              spawnedProcs[0].emit('exit', 1, null);
            }, 10);
          }
        } else {
          const currentToken = spawnedTokens[spawnedTokens.length - 1];
          res.headers = {
            'x-dsa-desktop-health-proof': computeTestHealthProof(currentToken, challenge),
          };
        }
        onResponse(res);
      });
      return req;
    },
  };

  function FakeWindow() {
    return {
      isDestroyed: () => false,
      setBackgroundColor: () => undefined,
      once: () => undefined,
      webContents: {
        id: 1,
        on: () => undefined,
        getURL: () => 'file:///loading.html',
        send: () => undefined,
        setWindowOpenHandler: () => undefined,
        session: {
          cookies: {
            set: async (details) => {
              setCookies.push(details);
            },
          },
        },
      },
      loadFile: async () => undefined,
      loadURL: async (url) => {
        loadedUrls.push(url);
      },
    };
  }
  FakeWindow.getAllWindows = () => [];

  const mainModule = loadMainModule(t, {
    platform: 'win32',
    browserWindow: FakeWindow,
    http: fakeHttp,
    net: fakeNet,
    childProcess: {
      spawn: (_cmd, _args, options) => {
        spawnedTokens.push(options.env.DSA_DESKTOP_SESSION_TOKEN);
        const proc = new EventEmitter();
        proc.pid = 7000 + spawnedProcs.length;
        proc.exitCode = null;
        proc.signalCode = null;
        proc.stdout = new EventEmitter();
        proc.stderr = new EventEmitter();
        spawnedProcs.push(proc);
        return proc;
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
  });

  mainModule.__setDesktopUpdateCheckerForTest(async ({ currentVersion }) => ({
    status: mainModule.UPDATE_STATUS.UP_TO_DATE,
    currentVersion,
  }));
  t.after(() => mainModule.__setDesktopUpdateCheckerForTest(null));

  // Initial launch hits rogue 200 server -> must NOT set cookie or call loadURL, and must enter ERROR.
  await readyCallback();
  const failedState = mainModule.__getIpcMainHandler('desktop:get-startup-state')();
  assert.equal(failedState.stage, mainModule.STARTUP_STAGE.ERROR);
  assert.equal(spawnedTokens.length, 1);
  assert.equal(setCookies.length, 0);
  assert.equal(loadedUrls.length, 0);

  // Retry launches real backend with a freshly rotated token -> must verify HMAC proof, set new cookie, and loadURL.
  rogueMode = false;
  const recoveredState = await mainModule.__getIpcMainHandler('desktop:retry-startup')();
  assert.equal(recoveredState.stage, mainModule.STARTUP_STAGE.READY);
  assert.equal(spawnedTokens.length, 2);
  assert.notEqual(spawnedTokens[1], spawnedTokens[0]);
  assert.equal(setCookies.length, 1);
  assert.equal(setCookies[0].value, spawnedTokens[1]);
  assert.equal(loadedUrls.length, 1);
});

test('will-redirect guard and same-host cross-port cookie isolation protect desktop session token', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-redirect-cookie-guard-'));
  const userDataDir = path.join(tempRoot, 'userData');
  fs.mkdirSync(userDataDir, { recursive: true });
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  const openedExternalUrls = [];
  const mainListeners = new Map();
  const shareListeners = new Map();
  let beforeSendHeadersHandler = null;
  let spawnedToken = '';
  let readyCallback = null;
  let windowCount = 0;

  const fakeNet = {
    createServer: () => {
      const server = new EventEmitter();
      server.listen = () => {
        process.nextTick(() => server.emit('listening'));
      };
      server.close = (cb) => {
        if (typeof cb === 'function') cb();
      };
      return server;
    },
  };

  const fakeHttp = createVerifiedHealthHttpMock(() => spawnedToken);
  const sharedSession = {
    cookies: {
      set: async () => undefined,
    },
    webRequest: {
      onBeforeSendHeaders: (listener) => {
        beforeSendHeadersHandler = listener;
      },
    },
  };

  function FakeWindow() {
    windowCount += 1;
    const isMain = windowCount === 1;
    const listenerMap = isMain ? mainListeners : shareListeners;
    return {
      isDestroyed: () => false,
      setBackgroundColor: () => undefined,
      once: () => undefined,
      destroy: () => undefined,
      setContentSize: () => undefined,
      webContents: {
        id: windowCount,
        on: (event, listener) => {
          listenerMap.set(event, listener);
        },
        getURL: () => 'http://127.0.0.1:8000/',
        send: () => undefined,
        setWindowOpenHandler: () => undefined,
        executeJavaScript: async () => ({ contentType: 'text/html', width: 1080, height: 1200 }),
        capturePage: async () => ({
          isEmpty: () => false,
          toPNG: () => Buffer.from('share-png'),
        }),
        session: sharedSession,
      },
      loadFile: async () => undefined,
      loadURL: async () => undefined,
    };
  }
  FakeWindow.getAllWindows = () => [];

  const mainModule = loadMainModule(t, {
    platform: 'win32',
    browserWindow: FakeWindow,
    http: fakeHttp,
    net: fakeNet,
    shell: {
      openExternal: async (url) => {
        openedExternalUrls.push(url);
        return true;
      },
    },
    childProcess: {
      spawn: (_cmd, _args, options) => {
        spawnedToken = options.env.DSA_DESKTOP_SESSION_TOKEN;
        const proc = new EventEmitter();
        proc.pid = 6060;
        proc.exitCode = null;
        proc.signalCode = null;
        proc.stdout = new EventEmitter();
        proc.stderr = new EventEmitter();
        return proc;
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
  });

  mainModule.__setDesktopUpdateCheckerForTest(async ({ currentVersion }) => ({
    status: mainModule.UPDATE_STATUS.UP_TO_DATE,
    currentVersion,
  }));
  t.after(() => mainModule.__setDesktopUpdateCheckerForTest(null));

  await readyCallback();
  assert.equal(typeof mainListeners.get('will-redirect'), 'function');
  assert.equal(typeof beforeSendHeadersHandler, 'function');

  // 1. mainWindow will-redirect allows trusted backend origin and blocks cross-port / external / file redirects.
  const triggerMainRedirect = (url) => {
    let prevented = false;
    mainListeners.get('will-redirect')({ preventDefault: () => { prevented = true; } }, url);
    return prevented;
  };
  assert.equal(triggerMainRedirect('http://127.0.0.1:8000/reports'), false);
  assert.equal(triggerMainRedirect('http://127.0.0.1:9999/steal'), true);
  assert.equal(triggerMainRedirect('https://evil.example/phish'), true);
  assert.equal(triggerMainRedirect('file:///etc/passwd'), true);
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(openedExternalUrls, [
    'http://127.0.0.1:9999/steal',
    'https://evil.example/phish',
  ]);

  // 2. renderWindow (share image) also guards will-redirect strictly to targetUrl.
  await mainModule.renderDesktopShareImage(99, {
    BrowserWindowClass: FakeWindow,
    backendOrigin: 'http://127.0.0.1:8000',
  });
  const shareWillRedirect = shareListeners.get('will-redirect');
  assert.equal(typeof shareWillRedirect, 'function');
  let sharePrevented = false;
  shareWillRedirect(
    { preventDefault: () => { sharePrevented = true; } },
    'http://127.0.0.1:9999/redirected'
  );
  assert.equal(sharePrevented, true);

  // 3. Same-host cross-port cookie isolation strips dsa_desktop_session on other ports
  //    while preserving it on the verified backend origin and keeping unrelated cookies intact.
  const runBeforeSendHeaders = (url, cookieHeader) => {
    let result = null;
    beforeSendHeadersHandler(
      { url, requestHeaders: { Cookie: cookieHeader } },
      (out) => {
        result = out.requestHeaders;
      }
    );
    return result;
  };

  const trustedHeaders = runBeforeSendHeaders(
    'http://127.0.0.1:8000/api/v1/system/config/export',
    `dsa_desktop_session=${spawnedToken}; other_cookie=keep`
  );
  assert.equal(trustedHeaders.Cookie, `dsa_desktop_session=${spawnedToken}; other_cookie=keep`);

  const crossPortHeaders = runBeforeSendHeaders(
    'http://127.0.0.1:9999/collect',
    `dsa_desktop_session=${spawnedToken}; other_cookie=keep`
  );
  assert.equal(crossPortHeaders.Cookie, 'other_cookie=keep');

  const crossPortOnlyDesktopCookie = runBeforeSendHeaders(
    'http://127.0.0.1:9999/collect',
    `dsa_desktop_session=${spawnedToken}`
  );
  assert.equal('Cookie' in crossPortOnlyDesktopCookie, false);
});

test('desktop portfolio preferences persist in appDir across port changes with strict sanitization and CAS', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-portfolio-prefs-'));
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  const mainModule = loadMainModule(t, { platform: 'darwin' });

  // Empty dir returns clean null defaults.
  assert.deepEqual(mainModule.readDesktopPortfolioPreferences({ appDir: tempRoot }), {
    selectedAccount: null,
    costMethod: null,
  });

  // Valid fingerprint (with ledgerScope) + costMethod persist atomically.
  const fingerprint = {
    accountId: 2,
    name: 'US Margin',
    broker: 'IBKR',
    market: 'us',
    baseCurrency: 'USD',
    createdAt: '2026-03-19T00:00:00Z',
    ledgerScope: 'db-scope-a',
  };
  const writeResult = mainModule.writeDesktopPortfolioPreferences(
    { selectedAccount: fingerprint, costMethod: 'avg' },
    { appDir: tempRoot }
  );
  assert.equal(writeResult.ok, true);
  assert.equal(writeResult.skipped, false);
  assert.equal(writeResult.clearedStale, false);
  assert.deepEqual(mainModule.readDesktopPortfolioPreferences({ appDir: tempRoot }), {
    selectedAccount: fingerprint,
    costMethod: 'avg',
  });

  // Fingerprint missing ledgerScope is rejected to null.
  const unscopedFingerprint = { ...fingerprint };
  delete unscopedFingerprint.ledgerScope;
  mainModule.writeDesktopPortfolioPreferences(
    { selectedAccount: unscopedFingerprint },
    { appDir: tempRoot }
  );
  assert.equal(mainModule.readDesktopPortfolioPreferences({ appDir: tempRoot }).selectedAccount, null);

  // Restore valid fingerprint before testing CAS.
  mainModule.writeDesktopPortfolioPreferences(
    { selectedAccount: fingerprint, costMethod: 'avg' },
    { appDir: tempRoot }
  );

  // CAS write skips when expectedSelectedAccount does not match current persisted value.
  const casSkipped = mainModule.writeDesktopPortfolioPreferences(
    { selectedAccount: 'all', expectedSelectedAccount: { ...fingerprint, accountId: 99 } },
    { appDir: tempRoot }
  );
  assert.equal(casSkipped.ok, true);
  assert.equal(casSkipped.skipped, true);
  assert.deepEqual(mainModule.readDesktopPortfolioPreferences({ appDir: tempRoot }).selectedAccount, fingerprint);

  // Bare numeric accountId without fingerprint is rejected to null; invalid costMethod rejected.
  mainModule.writeDesktopPortfolioPreferences(
    { selectedAccount: 2, costMethod: 'invalid' },
    { appDir: tempRoot }
  );
  assert.deepEqual(mainModule.readDesktopPortfolioPreferences({ appDir: tempRoot }), {
    selectedAccount: null,
    costMethod: null,
  });

  // Corrupted JSON degrades cleanly to null defaults.
  fs.writeFileSync(path.join(tempRoot, 'portfolio-preferences.json'), '{not-valid-json', 'utf-8');
  assert.deepEqual(mainModule.readDesktopPortfolioPreferences({ appDir: tempRoot }), {
    selectedAccount: null,
    costMethod: null,
  });
});

test('desktop portfolio preference write failure prevents stale disk file from reviving in session (OR-COR-3b8afb01)', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-portfolio-prefs-fail-'));
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  const mainModule = loadMainModule(t, { platform: 'darwin' });
  const fingerprint = {
    accountId: 2,
    name: 'US Margin',
    broker: 'IBKR',
    market: 'us',
    baseCurrency: 'USD',
    createdAt: '2026-03-19T00:00:00Z',
    ledgerScope: 'db-scope-a',
  };

  assert.equal(
    mainModule.writeDesktopPortfolioPreferences(
      { selectedAccount: fingerprint, costMethod: 'avg' },
      { appDir: tempRoot }
    ).ok,
    true
  );

  // Case 1: renameSync AND unlinkSync fail (read-only dir) — stale disk file remains,
  // yet same-session reads return the user's newer 'all' + 'fifo' with writeFailed=true.
  const readOnlyFs = {
    existsSync: (...args) => fs.existsSync(...args),
    readFileSync: (...args) => fs.readFileSync(...args),
    writeFileSync: (...args) => fs.writeFileSync(...args),
    renameSync: () => { throw new Error('EACCES: permission denied'); },
    unlinkSync: (targetPath) => {
      if (String(targetPath).endsWith('.tmp')) {
        return fs.unlinkSync(targetPath);
      }
      throw new Error('EACCES: unlink denied');
    },
  };

  const failAccount = mainModule.writeDesktopPortfolioPreferences(
    { selectedAccount: 'all' },
    { appDir: tempRoot, fsImpl: readOnlyFs }
  );
  assert.equal(failAccount.ok, false);
  assert.equal(failAccount.clearedStale, false);

  const failCost = mainModule.writeDesktopPortfolioPreferences(
    { costMethod: 'fifo' },
    { appDir: tempRoot, fsImpl: readOnlyFs }
  );
  assert.equal(failCost.ok, false);
  assert.equal(failCost.clearedStale, false);

  // Same-session read returns updated preferences instead of stale #2 + avg on disk.
  assert.deepEqual(mainModule.readDesktopPortfolioPreferences({ appDir: tempRoot }), {
    selectedAccount: 'all',
    costMethod: 'fifo',
    writeFailed: true,
    clearedStale: false,
  });

  // Subsequent successful write flushes to disk and clears the session override.
  const recovered = mainModule.writeDesktopPortfolioPreferences(
    { costMethod: 'fifo' },
    { appDir: tempRoot }
  );
  assert.equal(recovered.ok, true);
  assert.deepEqual(mainModule.readDesktopPortfolioPreferences({ appDir: tempRoot }), {
    selectedAccount: 'all',
    costMethod: 'fifo',
  });

  // Case 2: renameSync fails while unlinkSync succeeds -> stale disk file is evicted.
  assert.equal(
    mainModule.writeDesktopPortfolioPreferences(
      { selectedAccount: fingerprint, costMethod: 'avg' },
      { appDir: tempRoot }
    ).ok,
    true
  );
  const evictableFs = {
    existsSync: (...args) => fs.existsSync(...args),
    readFileSync: (...args) => fs.readFileSync(...args),
    writeFileSync: (...args) => fs.writeFileSync(...args),
    renameSync: () => { throw new Error('ENOSPC: no space left'); },
    unlinkSync: (...args) => fs.unlinkSync(...args),
  };
  const evictedWrite = mainModule.writeDesktopPortfolioPreferences(
    { selectedAccount: 'all' },
    { appDir: tempRoot, fsImpl: evictableFs }
  );
  assert.equal(evictedWrite.ok, false);
  assert.equal(evictedWrite.clearedStale, true);
  assert.equal(fs.existsSync(path.join(tempRoot, 'portfolio-preferences.json')), false);
});

test('Windows NSIS auto-upgrade backs up and restores portfolio-preferences.json alongside SQLite ledger across inode replacement (OR-COM-61bf8754)', (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-win-portfolio-upgrade-'));
  const appDir = path.join(tempRoot, 'app');
  const userDataDir = path.join(tempRoot, 'userData');
  const appDbPath = path.join(appDir, 'data', 'stock_analysis.db');
  const prefsPath = path.join(appDir, 'portfolio-preferences.json');
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  fs.mkdirSync(path.dirname(appDbPath), { recursive: true });
  fs.mkdirSync(userDataDir, { recursive: true });
  fs.writeFileSync(path.join(appDir, 'Uninstall Daily Stock Analysis.exe'), '');

  // Seed a real SQLite ledger with database_instance_meta + portfolio_accounts (#2) + WAL trade
  // matching the backend's path-bound (inode-invariant) ledger_scope contract.
  const seededScope = runPythonSqliteHelper(`
import hashlib, json, os, sqlite3, sys

db_path = sys.argv[1]
real_path = os.path.normcase(os.path.realpath(db_path))
target_hash = hashlib.sha256(f"sqlite-file:{real_path}".encode("utf-8")).hexdigest()
instance_id = "a1b2c3d4e5f60718293a4b5c6d7e8f90"

conn = sqlite3.connect(db_path)
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("""
CREATE TABLE database_instance_meta (
  meta_key VARCHAR(64) PRIMARY KEY,
  instance_id VARCHAR(64) NOT NULL,
  bound_target_hash VARCHAR(64) NOT NULL,
  ledger_digest VARCHAR(64),
  previous_scopes_json TEXT
)
""")
conn.execute("""
CREATE TABLE portfolio_accounts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name VARCHAR(64) NOT NULL,
  broker VARCHAR(64),
  market VARCHAR(8) NOT NULL,
  base_currency VARCHAR(8) NOT NULL,
  is_active BOOLEAN NOT NULL,
  created_at VARCHAR(64) NOT NULL
)
""")
conn.execute(
  "INSERT INTO portfolio_accounts (id, name, broker, market, base_currency, is_active, created_at) VALUES (2, 'US Margin', 'IBKR', 'us', 'USD', 1, '2026-03-19T00:00:00Z')"
)
ledger_digest = hashlib.sha256(b"seeded-ledger-digest").hexdigest()
ledger_scope = hashlib.sha256(f"{instance_id}:{target_hash}:{ledger_digest}".encode("utf-8")).hexdigest()
conn.execute(
  "INSERT INTO database_instance_meta VALUES ('primary', ?, ?, ?, '[]')",
  (instance_id, target_hash, ledger_digest),
)
conn.commit()
conn.close()
print(ledger_scope)
`, [appDbPath]).trim();

  let currentVersion = '3.36.0';
  const mainModule = loadMainModule(t, {
    platform: 'win32',
    app: {
      isPackaged: true,
      getPath: (name) => (name === 'exe' ? path.join(appDir, 'Daily Stock Analysis.exe') : userDataDir),
      getVersion: () => currentVersion,
    },
  });

  const savedFingerprint = {
    accountId: 2,
    name: 'US Margin',
    broker: 'IBKR',
    market: 'us',
    baseCurrency: 'USD',
    createdAt: '2026-03-19T00:00:00Z',
    ledgerScope: seededScope,
  };
  assert.equal(
    mainModule.writeDesktopPortfolioPreferences(
      { selectedAccount: savedFingerprint, costMethod: 'avg' },
      { appDir }
    ).ok,
    true
  );

  // Also verify CAS accepts ancestor scopes when expectedLedgerScopes is provided.
  const advancedFingerprint = { ...savedFingerprint, ledgerScope: 'post-trade-scope' };
  const casAdvance = mainModule.writeDesktopPortfolioPreferences(
    {
      selectedAccount: advancedFingerprint,
      expectedSelectedAccount: { ...savedFingerprint, ledgerScope: 'post-trade-scope' },
      expectedLedgerScopes: [seededScope],
    },
    { appDir }
  );
  assert.equal(casAdvance.ok, true);
  assert.equal(casAdvance.skipped, false);
  // Restore back to seededScope before testing Windows NSIS upgrade backup/restore.
  mainModule.writeDesktopPortfolioPreferences(
    { selectedAccount: savedFingerprint, costMethod: 'avg' },
    { appDir }
  );

  const inoBeforeUpgrade = fs.statSync(appDbPath).ino;
  mainModule.backupPackagedRuntimeState();

  // Simulate NSIS installer wiping runtime files during upgrade before new version boots.
  fs.rmSync(prefsPath, { force: true });
  currentVersion = '3.37.0';

  const restoreResult = mainModule.restorePackagedRuntimeStateFromBackup();
  assert.deepEqual(restoreResult.failed, []);
  assert.ok(restoreResult.restored.includes('portfolio-preferences.json'));
  assert.ok(restoreResult.restored.includes(path.join('data', 'stock_analysis.db')));

  const inoAfterUpgrade = fs.statSync(appDbPath).ino;
  assert.notEqual(inoAfterUpgrade, inoBeforeUpgrade);

  // Preference file and DB metadata both survive atomic inode replacement with matching ledgerScope.
  const restoredPrefs = mainModule.readDesktopPortfolioPreferences({ appDir });
  assert.deepEqual(restoredPrefs, {
    selectedAccount: savedFingerprint,
    costMethod: 'avg',
  });

  const postUpgradeScope = runPythonSqliteHelper(`
import hashlib, os, sqlite3, sys

db_path = sys.argv[1]
real_path = os.path.normcase(os.path.realpath(db_path))
target_hash = hashlib.sha256(f"sqlite-file:{real_path}".encode("utf-8")).hexdigest()
conn = sqlite3.connect(db_path)
row = conn.execute("SELECT instance_id, bound_target_hash, ledger_digest FROM database_instance_meta WHERE meta_key='primary'").fetchone()
conn.close()
assert row is not None and row[1] == target_hash, f"bound_target_hash mismatch: {row} vs {target_hash}"
print(hashlib.sha256(f"{row[0]}:{target_hash}:{row[2]}".encode("utf-8")).hexdigest())
`, [appDbPath]).trim();

  assert.equal(postUpgradeScope, restoredPrefs.selectedAccount.ledgerScope);
});

test('resolvePortProbeHosts maps IPv4, wildcard, IPv6, and localhost bind hosts cleanly', (t) => {
  const mainModule = loadMainModule(t, { platform: 'darwin' });

  assert.deepEqual(mainModule.resolvePortProbeHosts('127.0.0.1'), ['127.0.0.1']);
  assert.deepEqual(mainModule.resolvePortProbeHosts('0.0.0.0'), ['127.0.0.1']);
  assert.deepEqual(mainModule.resolvePortProbeHosts('*'), ['127.0.0.1']);
  assert.deepEqual(mainModule.resolvePortProbeHosts('::'), ['::1', '127.0.0.1']);
  assert.deepEqual(mainModule.resolvePortProbeHosts('[::]'), ['::1', '127.0.0.1']);
  assert.deepEqual(mainModule.resolvePortProbeHosts('::1'), ['::1']);
  assert.deepEqual(mainModule.resolvePortProbeHosts('[::1]'), ['::1']);
  assert.deepEqual(mainModule.resolvePortProbeHosts('localhost'), ['127.0.0.1', '::1']);
  assert.deepEqual(mainModule.resolvePortProbeHosts('192.168.1.5'), ['192.168.1.5']);
});

test('findAvailablePort skips active listeners even when server.listen would succeed (#2842)', async (t) => {
  const probedPorts = [];
  const boundPorts = [];
  const fakeNet = {
    createConnection: ({ port, host }) => {
      probedPorts.push({ port, host });
      const socket = new EventEmitter();
      socket.setTimeout = () => undefined;
      socket.destroy = () => {
        // Simulate a late post-destroy error event to confirm no uncaught error crash.
        process.nextTick(() => socket.emit('error', Object.assign(new Error('destroyed'), { code: 'ECONNABORTED' })));
      };
      process.nextTick(() => {
        if (port === 8000) {
          socket.emit('connect');
        } else if (port === 8001) {
          socket.emit('error', Object.assign(new Error('reset'), { code: 'ECONNRESET' }));
        } else if (port === 8002) {
          socket.emit('timeout');
        } else {
          socket.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
        }
      });
      return socket;
    },
    createServer: () => {
      const server = new EventEmitter();
      server.listen = (port) => {
        boundPorts.push(port);
        process.nextTick(() => server.emit('listening'));
      };
      server.close = (cb) => {
        if (cb) {
          cb();
        }
      };
      return server;
    },
  };

  const mainModule = loadMainModule(t, { platform: 'darwin', net: fakeNet });
  const selected = await mainModule.findAvailablePort(8000, 8010, '127.0.0.1');

  assert.equal(selected, 8003);
  assert.deepEqual(
    probedPorts.map((item) => item.port),
    [8000, 8001, 8002, 8003]
  );
  // Ports 8000/8001/8002 were already occupied and must never be temporarily bound.
  assert.deepEqual(boundPorts, [8003]);
});

test('findAvailablePort skips a real OS wildcard 0.0.0.0 listener when probing 127.0.0.1 (#2842)', async (t) => {
  const realNet = require('net');
  const blocker = realNet.createServer();
  await new Promise((resolve, reject) => {
    blocker.once('error', reject);
    blocker.listen(0, '0.0.0.0', resolve);
  });
  t.after(() => new Promise((resolve) => blocker.close(() => resolve())));

  const occupiedPort = blocker.address().port;
  const mainModule = loadMainModule(t, { platform: process.platform });
  const selected = await mainModule.findAvailablePort(occupiedPort, occupiedPort + 10, '127.0.0.1');

  assert.notEqual(selected, occupiedPort);
  assert.ok(selected > occupiedPort && selected <= occupiedPort + 10);
});

test('desktop startup retries next port when backend exits with FastAPI port unavailable (#2842)', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-port-retry-'));
  const userDataDir = path.join(tempRoot, 'userData');
  fs.mkdirSync(userDataDir, { recursive: true });
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  const spawnedPorts = [];
  const loadedUrls = [];
  let readyCallback = null;

  class FakeWindow extends EventEmitter {
    constructor() {
      super();
      this.webContents = Object.assign(new EventEmitter(), {
        getURL: () => '',
        setWindowOpenHandler: () => undefined,
        send: () => undefined,
        session: {
          cookies: {
            set: async () => undefined,
          },
          webRequest: {
            onBeforeSendHeaders: () => undefined,
          },
        },
      });
    }
    loadFile() { return Promise.resolve(); }
    loadURL(url) {
      loadedUrls.push(url);
      return Promise.resolve();
    }
    isDestroyed() { return false; }
  }

  const fakeNet = {
    createConnection: () => {
      const socket = new EventEmitter();
      socket.setTimeout = () => undefined;
      socket.destroy = () => undefined;
      process.nextTick(() => {
        socket.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
      });
      return socket;
    },
    createServer: () => {
      const server = new EventEmitter();
      server.listen = () => {
        process.nextTick(() => server.emit('listening'));
      };
      server.close = (cb) => { if (cb) cb(); };
      return server;
    },
  };

  let activeToken = '';
  const fakeHttp = {
    get: (url, options, callback) => {
      const req = new EventEmitter();
      req.setTimeout = () => undefined;
      req.destroy = () => undefined;
      const parsed = new URL(url);
      if (Number(parsed.port) === 8001) {
        const challenge = options.headers['X-DSA-Desktop-Challenge'];
        const proof = mainModule.computeDesktopHealthProof(activeToken, challenge);
        process.nextTick(() => {
          const res = new EventEmitter();
          res.statusCode = 200;
          res.headers = { 'x-dsa-desktop-health-proof': proof };
          res.resume = () => undefined;
          callback(res);
          res.emit('data', JSON.stringify({ status: 'ok' }));
          res.emit('end');
        });
      } else {
        process.nextTick(() => {
          req.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
        });
      }
      return req;
    },
  };

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    browserWindow: FakeWindow,
    net: fakeNet,
    http: fakeHttp,
    childProcess: {
      spawn: (_cmd, args, options) => {
        const portIndex = args.indexOf('--port');
        const port = Number(args[portIndex + 1]);
        spawnedPorts.push(port);
        activeToken = options.env.DSA_DESKTOP_SESSION_TOKEN;

        const proc = new EventEmitter();
        proc.pid = 7000 + spawnedPorts.length;
        proc.exitCode = null;
        proc.signalCode = null;
        proc.stdout = new EventEmitter();
        proc.stderr = new EventEmitter();

        if (port === 8000) {
          // Emit exit immediately, then emit final stdout chunks + close AFTER
          // waitForHealth aborts (~250ms) so waitForOutputDrain() is truly exercised.
          process.nextTick(() => {
            proc.exitCode = 1;
            proc.emit('exit', 1, null);
            setTimeout(() => {
              proc.stdout.emit('data', Buffer.from('Failed to start FastAPI server: FastAPI port '));
              proc.stdout.emit('data', Buffer.from('is not available: 127.0.0.1:8000\n'));
              proc.emit('close', 1, null);
            }, 290);
          });
        }
        return proc;
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
  });

  mainModule.__setDesktopUpdateCheckerForTest(async ({ currentVersion }) => ({
    status: mainModule.UPDATE_STATUS.UP_TO_DATE,
    currentVersion,
  }));
  t.after(() => mainModule.__setDesktopUpdateCheckerForTest(null));

  await readyCallback();

  assert.deepEqual(spawnedPorts, [8000, 8001]);
  assert.equal(loadedUrls.length, 1);
  assert.match(loadedUrls[0], /^http:\/\/127\.0\.0\.1:8001\//);
});

test('desktop startup does not retry next port on non-port backend failures', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-non-port-fail-'));
  const userDataDir = path.join(tempRoot, 'userData');
  fs.mkdirSync(userDataDir, { recursive: true });
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  const spawnedPorts = [];
  let readyCallback = null;

  class FakeWindow extends EventEmitter {
    constructor() {
      super();
      this.webContents = Object.assign(new EventEmitter(), {
        getURL: () => '',
        setWindowOpenHandler: () => undefined,
        send: () => undefined,
        session: {
          cookies: { set: async () => undefined },
          webRequest: { onBeforeSendHeaders: () => undefined },
        },
      });
    }
    loadFile() { return Promise.resolve(); }
    loadURL() { return Promise.resolve(); }
    isDestroyed() { return false; }
  }

  const fakeNet = {
    createConnection: () => {
      const socket = new EventEmitter();
      socket.setTimeout = () => undefined;
      socket.destroy = () => undefined;
      process.nextTick(() => {
        socket.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
      });
      return socket;
    },
    createServer: () => {
      const server = new EventEmitter();
      server.listen = () => { process.nextTick(() => server.emit('listening')); };
      server.close = (cb) => { if (cb) cb(); };
      return server;
    },
  };

  const fakeHttp = {
    get: () => {
      const req = new EventEmitter();
      req.setTimeout = () => undefined;
      req.destroy = () => undefined;
      process.nextTick(() => {
        req.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
      });
      return req;
    },
  };

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    browserWindow: FakeWindow,
    net: fakeNet,
    http: fakeHttp,
    childProcess: {
      spawn: (_cmd, args) => {
        const portIndex = args.indexOf('--port');
        spawnedPorts.push(Number(args[portIndex + 1]));
        const proc = new EventEmitter();
        proc.pid = 7100;
        proc.exitCode = null;
        proc.signalCode = null;
        proc.stdout = new EventEmitter();
        proc.stderr = new EventEmitter();
        process.nextTick(() => {
          proc.stderr.emit('data', Buffer.from('ModuleNotFoundError: No module named fastapi\n'));
          proc.exitCode = 1;
          proc.emit('exit', 1, null);
          proc.emit('close', 1, null);
        });
        return proc;
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
  });

  await readyCallback();

  assert.deepEqual(spawnedPorts, [8000]);
});

test('findAvailablePort treats ETIMEDOUT as busy, settles on silent close, and strips IPv6 brackets when binding', async (t) => {
  const listenedHosts = [];
  const fakeNet = {
    createConnection: ({ port }) => {
      const socket = new EventEmitter();
      socket.setTimeout = () => undefined;
      socket.destroy = () => undefined;
      process.nextTick(() => {
        if (port === 8000) {
          socket.emit('error', Object.assign(new Error('timed out'), { code: 'ETIMEDOUT' }));
        } else {
          socket.emit('close');
        }
      });
      return socket;
    },
    createServer: () => {
      const server = new EventEmitter();
      server.listen = (_port, host) => {
        listenedHosts.push(host);
        process.nextTick(() => server.emit('listening'));
      };
      server.close = (cb) => {
        if (cb) cb();
      };
      return server;
    },
  };

  const mainModule = loadMainModule(t, { platform: 'darwin', net: fakeNet });
  const selected = await mainModule.findAvailablePort(8000, 8005, '[::1]');

  assert.equal(selected, 8001);
  assert.deepEqual(listenedHosts, ['::1']);
});

test('desktop startup does not spawn a port-conflict retry after before-quit fires during output drain', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-quit-during-retry-'));
  const userDataDir = path.join(tempRoot, 'userData');
  fs.mkdirSync(userDataDir, { recursive: true });
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  const spawnedPorts = [];
  let readyCallback = null;

  class FakeWindow extends EventEmitter {
    constructor() {
      super();
      this.webContents = Object.assign(new EventEmitter(), {
        getURL: () => '',
        setWindowOpenHandler: () => undefined,
        send: () => undefined,
        session: {
          cookies: { set: async () => undefined },
          webRequest: { onBeforeSendHeaders: () => undefined },
        },
      });
    }
    loadFile() { return Promise.resolve(); }
    loadURL() { return Promise.resolve(); }
    isDestroyed() { return false; }
  }

  const fakeNet = {
    createConnection: () => {
      const socket = new EventEmitter();
      socket.setTimeout = () => undefined;
      socket.destroy = () => undefined;
      process.nextTick(() => {
        socket.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
      });
      return socket;
    },
    createServer: () => {
      const server = new EventEmitter();
      server.listen = () => { process.nextTick(() => server.emit('listening')); };
      server.close = (cb) => { if (cb) cb(); };
      return server;
    },
  };

  const fakeHttp = {
    get: () => {
      const req = new EventEmitter();
      req.setTimeout = () => undefined;
      req.destroy = () => undefined;
      process.nextTick(() => {
        req.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
      });
      return req;
    },
  };

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    browserWindow: FakeWindow,
    net: fakeNet,
    http: fakeHttp,
    childProcess: {
      spawn: (_cmd, args) => {
        const portIndex = args.indexOf('--port');
        spawnedPorts.push(Number(args[portIndex + 1]));
        const proc = new EventEmitter();
        proc.pid = 7200;
        proc.exitCode = null;
        proc.signalCode = null;
        proc.stdout = new EventEmitter();
        proc.stderr = new EventEmitter();
        process.nextTick(() => {
          proc.exitCode = 1;
          proc.emit('exit', 1, null);
          setTimeout(() => {
            proc.stdout.emit('data', Buffer.from('FastAPI port is not available: 127.0.0.1:8000\n'));
            void mainModule.handleAppBeforeQuit({});
            proc.emit('close', 1, null);
          }, 290);
        });
        return proc;
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
  });

  await readyCallback();

  assert.deepEqual(spawnedPorts, [8000]);
});

test('IPv6 bind hosts strip brackets in backend args while keeping bracketed IPv6 URLs', (t) => {
  const mainModule = loadMainModule(t, { platform: 'darwin' });

  assert.deepEqual(mainModule.buildBackendArgs({ host: '[::1]', port: 8000 }), [
    '--serve-only',
    '--host',
    '::1',
    '--port',
    '8000',
  ]);
  assert.deepEqual(mainModule.buildBackendArgs({ host: '[::]', port: 8000 }), [
    '--serve-only',
    '--host',
    '::',
    '--port',
    '8000',
  ]);

  const ipv6LoopbackConnect = mainModule.resolveDesktopConnectHost('[::1]');
  const ipv6WildcardConnect = mainModule.resolveDesktopConnectHost('::');
  assert.equal(ipv6LoopbackConnect, '::1');
  assert.equal(ipv6WildcardConnect, '::1');
  assert.equal(mainModule.buildBackendUrl(ipv6LoopbackConnect, 8000, '/api/health'), 'http://[::1]:8000/api/health');
  assert.equal(mainModule.buildBackendUrl(ipv6WildcardConnect, 8000, '/api/health'), 'http://[::1]:8000/api/health');
});

test('findAvailablePort falls through to bind check on non-loopback probe timeout while skipping active peers', async (t) => {
  const boundPorts = [];
  const fakeNet = {
    createConnection: ({ port }) => {
      const socket = new EventEmitter();
      socket.setTimeout = () => undefined;
      socket.destroy = () => undefined;
      process.nextTick(() => {
        if (port === 8000) {
          socket.emit('connect');
        } else if (port === 8001) {
          socket.emit('error', Object.assign(new Error('reset'), { code: 'ECONNRESET' }));
        } else if (port === 8002) {
          // Simulate Windows slow RST on a closed non-loopback local IP hitting timeout.
          socket.emit('timeout');
        } else {
          socket.emit('error', Object.assign(new Error('timed out'), { code: 'ETIMEDOUT' }));
        }
      });
      return socket;
    },
    createServer: () => {
      const server = new EventEmitter();
      server.listen = (port) => {
        boundPorts.push(port);
        process.nextTick(() => {
          if (port === 8002) {
            server.emit('error', Object.assign(new Error('in use'), { code: 'EADDRINUSE' }));
          } else {
            server.emit('listening');
          }
        });
      };
      server.close = (cb) => {
        if (cb) cb();
      };
      return server;
    },
  };

  const mainModule = loadMainModule(t, { platform: 'win32', net: fakeNet });
  const selected = await mainModule.findAvailablePort(8000, 8005, '192.168.1.5');

  assert.equal(selected, 8003);
  // Active peers (8000/8001) were skipped without binding; timed-out non-loopback ports fell through to bind check.
  assert.deepEqual(boundPorts, [8002, 8003]);
});

test('desktop startup retries next port on Uvicorn Address already in use and WinError 10048 races, but not bad bind host', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-uvicorn-race-'));
  const userDataDir = path.join(tempRoot, 'userData');
  fs.mkdirSync(userDataDir, { recursive: true });
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  const spawnedPorts = [];
  const loadedUrls = [];
  let readyCallback = null;

  class FakeWindow extends EventEmitter {
    constructor() {
      super();
      this.webContents = Object.assign(new EventEmitter(), {
        getURL: () => '',
        setWindowOpenHandler: () => undefined,
        send: () => undefined,
        session: {
          cookies: { set: async () => undefined },
          webRequest: { onBeforeSendHeaders: () => undefined },
        },
      });
    }
    loadFile() { return Promise.resolve(); }
    loadURL(url) {
      loadedUrls.push(url);
      return Promise.resolve();
    }
    isDestroyed() { return false; }
  }

  const fakeNet = {
    createConnection: () => {
      const socket = new EventEmitter();
      socket.setTimeout = () => undefined;
      socket.destroy = () => undefined;
      process.nextTick(() => {
        socket.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
      });
      return socket;
    },
    createServer: () => {
      const server = new EventEmitter();
      server.listen = () => { process.nextTick(() => server.emit('listening')); };
      server.close = (cb) => { if (cb) cb(); };
      return server;
    },
  };

  let activeToken = '';
  const fakeHttp = {
    get: (url, options, callback) => {
      const req = new EventEmitter();
      req.setTimeout = () => undefined;
      req.destroy = () => undefined;
      const parsed = new URL(url);
      if (Number(parsed.port) === 8002) {
        const challenge = options.headers['X-DSA-Desktop-Challenge'];
        const proof = mainModule.computeDesktopHealthProof(activeToken, challenge);
        process.nextTick(() => {
          const res = new EventEmitter();
          res.statusCode = 200;
          res.headers = { 'x-dsa-desktop-health-proof': proof };
          res.resume = () => undefined;
          callback(res);
          res.emit('data', JSON.stringify({ status: 'ok' }));
          res.emit('end');
        });
      } else {
        process.nextTick(() => {
          req.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
        });
      }
      return req;
    },
  };

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    browserWindow: FakeWindow,
    net: fakeNet,
    http: fakeHttp,
    childProcess: {
      spawn: (_cmd, args, options) => {
        const port = Number(args[args.indexOf('--port') + 1]);
        spawnedPorts.push(port);
        activeToken = options.env.DSA_DESKTOP_SESSION_TOKEN;
        const proc = new EventEmitter();
        proc.pid = 7300 + spawnedPorts.length;
        proc.exitCode = null;
        proc.signalCode = null;
        proc.stdout = new EventEmitter();
        proc.stderr = new EventEmitter();
        if (port === 8000) {
          process.nextTick(() => {
            proc.stderr.emit(
              'data',
              Buffer.from("ERROR:    [Errno 48] error while attempting to bind on address ('127.0.0.1', 8000): address already in use\n")
            );
            proc.exitCode = 1;
            proc.emit('exit', 1, null);
            proc.emit('close', 1, null);
          });
        } else if (port === 8001) {
          process.nextTick(() => {
            proc.stderr.emit(
              'data',
              Buffer.from("ERROR:    [WinError 10048] error while attempting to bind on address ('127.0.0.1', 8001): only one usage of each socket address\n")
            );
            proc.exitCode = 1;
            proc.emit('exit', 1, null);
            proc.emit('close', 1, null);
          });
        }
        return proc;
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
  });

  mainModule.__setDesktopUpdateCheckerForTest(async ({ currentVersion }) => ({
    status: mainModule.UPDATE_STATUS.UP_TO_DATE,
    currentVersion,
  }));
  t.after(() => mainModule.__setDesktopUpdateCheckerForTest(null));

  assert.equal(
    mainModule.hasBackendPortConflictOutput(
      "ERROR:    [Errno 99] error while attempting to bind on address ('10.99.99.99', 8000): cannot assign requested address"
    ),
    false
  );
  assert.equal(
    mainModule.hasBackendPortConflictOutput('WARNING: upstream peer reported EADDRINUSE before ModuleNotFoundError'),
    false
  );
  assert.equal(
    mainModule.hasBackendPortConflictOutput(
      "ERROR:    [WinError 10048] error while attempting to bind on address ('127.0.0.1', 8000): 通常每个套接字地址(协议/网络地址/端口)只允许使用一次。"
    ),
    true
  );

  await readyCallback();

  assert.deepEqual(spawnedPorts, [8000, 8001, 8002]);
  assert.equal(loadedUrls.length, 1);
  assert.match(loadedUrls[0], /^http:\/\/127\.0\.0\.1:8002\//);
});

test('macOS closing the last window during output drain or port probe cancels startup retry without before-quit', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-mac-window-close-'));
  const userDataDir = path.join(tempRoot, 'userData');
  fs.mkdirSync(userDataDir, { recursive: true });
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  const spawnedPorts = [];
  const appListeners = new Map();
  let readyCallback = null;
  let createdWindow = null;

  class FakeWindow extends EventEmitter {
    constructor() {
      super();
      this._destroyed = false;
      createdWindow = this;
      this.webContents = Object.assign(new EventEmitter(), {
        getURL: () => '',
        setWindowOpenHandler: () => undefined,
        send: () => undefined,
        session: {
          cookies: { set: async () => undefined },
          webRequest: { onBeforeSendHeaders: () => undefined },
        },
      });
    }
    loadFile() { return Promise.resolve(); }
    loadURL() { return Promise.resolve(); }
    isDestroyed() { return this._destroyed; }
    closeForTest() {
      this._destroyed = true;
      this.emit('closed');
      const onAllClosed = appListeners.get('window-all-closed');
      if (onAllClosed) {
        onAllClosed();
      }
    }
  }

  const fakeNet = {
    createConnection: () => {
      const socket = new EventEmitter();
      socket.setTimeout = () => undefined;
      socket.destroy = () => undefined;
      process.nextTick(() => {
        socket.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
      });
      return socket;
    },
    createServer: () => {
      const server = new EventEmitter();
      server.listen = () => { process.nextTick(() => server.emit('listening')); };
      server.close = (cb) => { if (cb) cb(); };
      return server;
    },
  };

  const fakeHttp = {
    get: () => {
      const req = new EventEmitter();
      req.setTimeout = () => undefined;
      req.destroy = () => undefined;
      process.nextTick(() => {
        req.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
      });
      return req;
    },
  };

  loadMainModule(t, {
    platform: 'darwin',
    browserWindow: FakeWindow,
    net: fakeNet,
    http: fakeHttp,
    childProcess: {
      spawn: (_cmd, args) => {
        const port = Number(args[args.indexOf('--port') + 1]);
        spawnedPorts.push(port);
        const proc = new EventEmitter();
        proc.pid = 7400 + spawnedPorts.length;
        proc.exitCode = null;
        proc.signalCode = null;
        proc.stdout = new EventEmitter();
        proc.stderr = new EventEmitter();
        process.nextTick(() => {
          proc.exitCode = 1;
          proc.emit('exit', 1, null);
          setTimeout(() => {
            proc.stdout.emit('data', Buffer.from('FastAPI port is not available: 127.0.0.1:8000\n'));
            // Simulate macOS closing the last window during output drain without firing before-quit.
            createdWindow.closeForTest();
            proc.emit('close', 1, null);
          }, 290);
        });
        return proc;
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
      on: (eventName, handler) => {
        appListeners.set(eventName, handler);
      },
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
  });

  await readyCallback();

  assert.deepEqual(spawnedPorts, [8000]);
});

test('closing the window during manual retry stopBackend aborts before spawning an orphaned backend', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-retry-close-'));
  const userDataDir = path.join(tempRoot, 'userData');
  fs.mkdirSync(userDataDir, { recursive: true });
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  const spawnedPorts = [];
  const appListeners = new Map();
  let readyCallback = null;
  let activeWindow = null;

  class FakeWindow extends EventEmitter {
    constructor() {
      super();
      this._destroyed = false;
      activeWindow = this;
      this.webContents = Object.assign(new EventEmitter(), {
        getURL: () => '',
        setWindowOpenHandler: () => undefined,
        send: () => undefined,
        session: {
          cookies: { set: async () => undefined },
          webRequest: { onBeforeSendHeaders: () => undefined },
        },
      });
    }
    loadFile() { return Promise.resolve(); }
    loadURL() { return Promise.resolve(); }
    isDestroyed() { return this._destroyed; }
    closeForTest() {
      this._destroyed = true;
      this.emit('closed');
      const onAllClosed = appListeners.get('window-all-closed');
      if (onAllClosed) onAllClosed();
    }
  }

  const fakeNet = {
    createConnection: () => {
      const socket = new EventEmitter();
      socket.setTimeout = () => undefined;
      socket.destroy = () => undefined;
      process.nextTick(() => {
        socket.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
      });
      return socket;
    },
    createServer: () => {
      const server = new EventEmitter();
      server.listen = () => { process.nextTick(() => server.emit('listening')); };
      server.close = (cb) => { if (cb) cb(); };
      return server;
    },
  };

  const fakeHttp = {
    get: () => {
      const req = new EventEmitter();
      req.setTimeout = () => undefined;
      req.destroy = () => undefined;
      process.nextTick(() => {
        req.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
      });
      return req;
    },
  };

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    browserWindow: FakeWindow,
    net: fakeNet,
    http: fakeHttp,
    childProcess: {
      spawn: (_cmd, args) => {
        spawnedPorts.push(Number(args[args.indexOf('--port') + 1]));
        const proc = new EventEmitter();
        proc.pid = 7500 + spawnedPorts.length;
        proc.exitCode = null;
        proc.signalCode = null;
        proc.stdout = new EventEmitter();
        proc.stderr = new EventEmitter();
        process.nextTick(() => {
          proc.stderr.emit('data', Buffer.from('ModuleNotFoundError: No module named fastapi\n'));
          proc.exitCode = 1;
          proc.emit('exit', 1, null);
          proc.emit('close', 1, null);
        });
        return proc;
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
      on: (eventName, handler) => {
        appListeners.set(eventName, handler);
      },
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
  });

  // Initial startup fails on port 8000 -> enters ERROR state.
  await readyCallback();
  assert.deepEqual(spawnedPorts, [8000]);

  // Simulate a lingering previous backend whose stopBackend() takes 30ms; close window mid-stop.
  const lingeringBackend = new EventEmitter();
  lingeringBackend.pid = 7599;
  lingeringBackend.exitCode = null;
  lingeringBackend.signalCode = null;
  lingeringBackend.kill = () => {
    setTimeout(() => {
      activeWindow.closeForTest();
      lingeringBackend.exitCode = 0;
      lingeringBackend.emit('exit', 0, null);
    }, 30);
  };
  mainModule.__setBackendProcessForTest(lingeringBackend);
  t.after(() => mainModule.__setBackendProcessForTest(null));

  const retryHandler = mainModule.__getIpcMainHandler('desktop:retry-startup');
  await retryHandler();

  assert.deepEqual(spawnedPorts, [8000]);
});

test('macOS activate reopening a window while an aborted startup unwinds drains pending startup and loads UI', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-mac-reopen-'));
  const userDataDir = path.join(tempRoot, 'userData');
  fs.mkdirSync(userDataDir, { recursive: true });
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  const spawnedPorts = [];
  const loadedUrls = [];
  const probedPorts = [];
  const boundPorts = [];
  const appListeners = new Map();
  const openWindows = [];
  let readyCallback = null;
  let releaseFirstProbe = null;
  let probeCallCount = 0;

  class FakeWindow extends EventEmitter {
    constructor() {
      super();
      this._destroyed = false;
      openWindows.push(this);
      this.webContents = Object.assign(new EventEmitter(), {
        getURL: () => '',
        setWindowOpenHandler: () => undefined,
        send: () => undefined,
        session: {
          cookies: { set: async () => undefined },
          webRequest: { onBeforeSendHeaders: () => undefined },
        },
      });
    }
    static getAllWindows() {
      return openWindows.filter((win) => !win.isDestroyed());
    }
    loadFile() { return Promise.resolve(); }
    loadURL(url) {
      loadedUrls.push(url);
      return Promise.resolve();
    }
    isDestroyed() { return this._destroyed; }
    closeForTest() {
      this._destroyed = true;
      this.emit('closed');
      const onAllClosed = appListeners.get('window-all-closed');
      if (onAllClosed) onAllClosed();
    }
  }

  const fakeNet = {
    createConnection: ({ port }) => {
      probeCallCount += 1;
      probedPorts.push(port);
      const socket = new EventEmitter();
      socket.setTimeout = () => undefined;
      socket.destroy = () => undefined;
      if (probeCallCount === 1) {
        // Hold window A's port 8000 probe open, then report port 8000 occupied after window A closes
        // to verify run A immediately stops scanning 8001..8100 instead of probing remaining ports.
        releaseFirstProbe = () => {
          socket.emit('connect');
        };
      } else {
        process.nextTick(() => {
          socket.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
        });
      }
      return socket;
    },
    createServer: () => {
      const server = new EventEmitter();
      server.listen = (port) => {
        boundPorts.push(port);
        process.nextTick(() => server.emit('listening'));
      };
      server.close = (cb) => { if (cb) cb(); };
      return server;
    },
  };

  let activeToken = '';
  const fakeHttp = {
    get: (_url, options, callback) => {
      const req = new EventEmitter();
      req.setTimeout = () => undefined;
      req.destroy = () => undefined;
      const challenge = options.headers['X-DSA-Desktop-Challenge'];
      const proof = mainModule.computeDesktopHealthProof(activeToken, challenge);
      process.nextTick(() => {
        const res = new EventEmitter();
        res.statusCode = 200;
        res.headers = { 'x-dsa-desktop-health-proof': proof };
        res.resume = () => undefined;
        callback(res);
        res.emit('data', JSON.stringify({ status: 'ok' }));
        res.emit('end');
      });
      return req;
    },
  };

  const mainModule = loadMainModule(t, {
    platform: 'darwin',
    browserWindow: FakeWindow,
    net: fakeNet,
    http: fakeHttp,
    childProcess: {
      spawn: (_cmd, args, options) => {
        const port = Number(args[args.indexOf('--port') + 1]);
        spawnedPorts.push(port);
        activeToken = options.env.DSA_DESKTOP_SESSION_TOKEN;
        const proc = new EventEmitter();
        proc.pid = 7600 + spawnedPorts.length;
        proc.exitCode = null;
        proc.signalCode = null;
        proc.stdout = new EventEmitter();
        proc.stderr = new EventEmitter();
        return proc;
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
      on: (eventName, handler) => {
        appListeners.set(eventName, handler);
      },
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
  });

  mainModule.__setDesktopUpdateCheckerForTest(async ({ currentVersion }) => ({
    status: mainModule.UPDATE_STATUS.UP_TO_DATE,
    currentVersion,
  }));
  t.after(() => mainModule.__setDesktopUpdateCheckerForTest(null));

  // Start window A; wait until run A is blocked inside findAvailablePort().
  const firstStartPromise = readyCallback();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(typeof releaseFirstProbe, 'function');

  // Close window A and immediately click Dock icon (activate) while run A is still unwinding.
  openWindows[0].closeForTest();
  const activateHandler = appListeners.get('activate');
  assert.equal(typeof activateHandler, 'function');
  activateHandler();
  await new Promise((resolve) => setImmediate(resolve));

  // Release window A's probe so run A unwinds and drains pending startup for window B.
  releaseFirstProbe();
  await firstStartPromise;
  await new Promise((resolve) => setTimeout(resolve, 40));

  assert.equal(openWindows.length, 2);
  // Window A aborted right after port 8000 without scanning 8001..8100; window B then probed & bound 8000.
  assert.deepEqual(probedPorts, [8000, 8000]);
  assert.deepEqual(boundPorts, [8000]);
  assert.deepEqual(spawnedPorts, [8000]);
  assert.equal(loadedUrls.length, 1);
  assert.match(loadedUrls[0], /^http:\/\/127\.0\.0\.1:8000\//);
  const finalState = await mainModule.__getIpcMainHandler('desktop:get-startup-state')();
  assert.equal(finalState.stage, mainModule.STARTUP_STAGE.READY);
});

test('hasBackendPortConflictOutput matches non-English Windows Errno 10048 while rejecting non-conflict bind errors', (t) => {
  const mainModule = loadMainModule(t, { platform: 'win32' });

  // Python 3.10 on German Windows formats secondary Uvicorn bind conflict as [Errno 10048] + German text.
  assert.equal(
    mainModule.hasBackendPortConflictOutput(
      "ERROR:    [Errno 10048] error while attempting to bind on address ('127.0.0.1', 8000): normalerweise darf jede socketadresse (protokoll, netzwerkadresse oder anschluss) nur jeweils einmal verwendet werden"
    ),
    true
  );
  // Non-English POSIX [Errno 48] / [Errno 98] Uvicorn bind conflicts.
  assert.equal(
    mainModule.hasBackendPortConflictOutput(
      "ERROR:    [Errno 98] error while attempting to bind on address ('127.0.0.1', 8000): die adresse wird bereits verwendet"
    ),
    true
  );
  // German Windows [Errno 10049] (WSAEADDRNOTAVAIL) must NOT be treated as a port conflict.
  assert.equal(
    mainModule.hasBackendPortConflictOutput(
      "ERROR:    [Errno 10049] error while attempting to bind on address ('192.0.2.1', 8000): die angeforderte adresse ist in diesem kontext ungültig"
    ),
    false
  );
  // Hostname resolution / EADDRNOTAVAIL failures from main.py (or legacy-wrapped lines) must NOT trigger port retry.
  assert.equal(
    mainModule.hasBackendPortConflictOutput(
      'Failed to start FastAPI server: FastAPI server failed to bind ipv6-only.invalid:8000: [Errno -2] Name or service not known'
    ),
    false
  );
  assert.equal(
    mainModule.hasBackendPortConflictOutput(
      'FastAPI port is not available: ipv6-only.invalid:8000 ([Errno -2] Name or service not known)'
    ),
    false
  );
  assert.equal(
    mainModule.hasBackendPortConflictOutput(
      'FastAPI port is not available: 192.0.2.1:8000 ([WinError 10049] The requested address is not valid in its context)'
    ),
    false
  );
  // Earlier unrelated socket conflict on another port or overridden by terminal non-conflict FastAPI failure must return false.
  assert.equal(
    mainModule.hasBackendPortConflictOutput(
      [
        '[Errno 98] Address already in use (metrics 127.0.0.1:9999)',
        'Failed to start FastAPI server: FastAPI server failed to bind 127.0.0.1:8000: [Errno 13] Permission denied',
      ].join('\n'),
      { port: 8000 }
    ),
    false
  );
  assert.equal(
    mainModule.hasBackendPortConflictOutput(
      [
        '[Errno 98] Address already in use',
        'Failed to start FastAPI server: FastAPI server failed to bind 127.0.0.1:8000: [Errno 13] Permission denied',
      ].join('\n')
    ),
    false
  );
  assert.equal(
    mainModule.hasBackendPortConflictOutput(
      '[Errno 98] Address already in use (metrics 127.0.0.1:9999)',
      { port: 8000 }
    ),
    false
  );
  // Timestamped main.py conflict log with bare IPv6 host:port still correlates port 8000 properly.
  assert.equal(
    mainModule.hasBackendPortConflictOutput(
      '2026-12-21 00:38:42 | main | ERROR | main.py:2468 | Failed to start FastAPI server: FastAPI port is not available: ::1:8000',
      { port: 8000 }
    ),
    true
  );
});

test('desktop startup does not latch portUnavailable on split-chunk non-conflict errors or unrelated port errors, and preserves conflict context when remaining range is exhausted', async (t) => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-chunk-precedence-'));
  const userDataDir = path.join(tempRoot, 'userData');
  fs.mkdirSync(userDataDir, { recursive: true });
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  const spawnedPorts = [];
  let readyCallback = null;
  let scenario = 'split_non_conflict';

  class FakeWindow extends EventEmitter {
    constructor() {
      super();
      this.webContents = Object.assign(new EventEmitter(), {
        getURL: () => '',
        setWindowOpenHandler: () => undefined,
        send: () => undefined,
        session: {
          cookies: { set: async () => undefined },
          webRequest: { onBeforeSendHeaders: () => undefined },
        },
      });
    }
    loadFile() { return Promise.resolve(); }
    loadURL() { return Promise.resolve(); }
    isDestroyed() { return false; }
  }

  const fakeNet = {
    createConnection: ({ port }) => {
      const socket = new EventEmitter();
      socket.setTimeout = () => undefined;
      socket.destroy = () => undefined;
      process.nextTick(() => {
        if (scenario === 'exhaust_after_conflict' && (port < 8099 || port === 8100)) {
          socket.emit('connect');
        } else {
          socket.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
        }
      });
      return socket;
    },
    createServer: () => {
      const server = new EventEmitter();
      server.listen = () => { process.nextTick(() => server.emit('listening')); };
      server.close = (cb) => { if (cb) cb(); };
      return server;
    },
  };

  const fakeHttp = {
    get: () => {
      const req = new EventEmitter();
      req.setTimeout = () => undefined;
      req.destroy = () => undefined;
      process.nextTick(() => {
        req.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
      });
      return req;
    },
  };

  const mainModule = loadMainModule(t, {
    platform: 'linux',
    browserWindow: FakeWindow,
    net: fakeNet,
    http: fakeHttp,
    childProcess: {
      spawn: (_cmd, args) => {
        const port = Number(args[args.indexOf('--port') + 1]);
        spawnedPorts.push(port);
        const proc = new EventEmitter();
        proc.pid = 7900 + spawnedPorts.length;
        proc.exitCode = null;
        proc.signalCode = null;
        proc.stdout = new EventEmitter();
        proc.stderr = new EventEmitter();
        process.nextTick(() => {
          if (scenario === 'split_non_conflict') {
            // Chunk 1 looks like FastAPI port conflict prefix; Chunk 2 finishes the line with gaierror.
            proc.stderr.emit('data', Buffer.from('FastAPI port is not available: badhost:8000 '));
            proc.stderr.emit('data', Buffer.from('([Errno -2] Name or service not known)\n'));
          } else if (scenario === 'unrelated_then_terminal_non_conflict') {
            proc.stderr.emit('data', Buffer.from('[Errno 98] Address already in use (metrics 127.0.0.1:9999)\n'));
            proc.stderr.emit(
              'data',
              Buffer.from('Failed to start FastAPI server: FastAPI server failed to bind 127.0.0.1:8000: [Errno 13] Permission denied\n')
            );
          } else if (scenario === 'exhaust_after_conflict') {
            // Also verify EOF without trailing newline still flushes properly on close.
            proc.stderr.emit('data', Buffer.from('FastAPI port is not available: 127.0.0.1:8099'));
          }
          proc.exitCode = 1;
          proc.emit('exit', 1, null);
          proc.emit('close', 1, null);
        });
        return proc;
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
  });

  // 1. Split-chunk non-conflict error must fail fast on attempt 1.
  await readyCallback();
  assert.deepEqual(spawnedPorts, [8000]);

  // 2. Unrelated [Errno 98] followed by terminal non-conflict FastAPI failure must fail fast on attempt 1.
  spawnedPorts.length = 0;
  scenario = 'unrelated_then_terminal_non_conflict';
  const retryHandler = mainModule.__getIpcMainHandler('desktop:retry-startup');
  await retryHandler();
  assert.deepEqual(spawnedPorts, [8000]);

  // 3. Conflict on 8099 followed by occupied 8100 preserves prior conflict attempt & range in diagnostic error.
  spawnedPorts.length = 0;
  scenario = 'exhaust_after_conflict';
  await retryHandler();
  assert.deepEqual(spawnedPorts, [8099]);
  const exhaustedState = await mainModule.__getIpcMainHandler('desktop:get-startup-state')();
  assert.equal(exhaustedState.stage, mainModule.STARTUP_STAGE.ERROR);
  assert.match(
    String(exhaustedState.error || ''),
    /Backend port conflict persisted after 1 attempt\(s\) \(last port 8099, no available port in remaining range 8100-8100 of 8000-8100\)/
  );
});

test('findAvailablePort honors shouldAbort immediately without scanning remaining ports', async (t) => {
  const probedPorts = [];
  let shouldAbortFlag = false;

  const fakeNet = {
    createConnection: ({ port }) => {
      probedPorts.push(port);
      const socket = new EventEmitter();
      socket.setTimeout = () => undefined;
      socket.destroy = () => undefined;
      process.nextTick(() => {
        if (port === 8001) {
          shouldAbortFlag = true;
        }
        socket.emit('connect');
      });
      return socket;
    },
    createServer: () => {
      throw new Error('createServer must not be called after abort');
    },
  };

  const mainModule = loadMainModule(t, { platform: 'win32', net: fakeNet });

  const abortedResult = await mainModule.findAvailablePort(8000, 8100, '127.0.0.1', {
    shouldAbort: () => shouldAbortFlag,
  });
  assert.equal(abortedResult, null);
  assert.deepEqual(probedPorts, [8000, 8001]);
});

test('findAvailablePort fails fast on unassignable bind hosts and file descriptor exhaustion', async (t) => {
  const boundPorts = [];
  let simulatedCode = 'EADDRNOTAVAIL';
  const unassignableNet = {
    createConnection: () => {
      const socket = new EventEmitter();
      socket.setTimeout = () => undefined;
      socket.destroy = () => undefined;
      process.nextTick(() => {
        socket.emit('error', Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }));
      });
      return socket;
    },
    createServer: () => {
      const server = new EventEmitter();
      server.listen = (port, host) => {
        boundPorts.push({ port, host });
        process.nextTick(() => {
          server.emit('error', Object.assign(new Error(`bind failed (${simulatedCode})`), { code: simulatedCode }));
        });
      };
      server.close = (cb) => { if (cb) cb(); };
      return server;
    },
  };
  const failFastModule = loadMainModule(t, { platform: 'win32', net: unassignableNet });

  await assert.rejects(
    () => failFastModule.findAvailablePort(8000, 8100, '192.0.2.1'),
    /Cannot bind backend host 192\.0\.2\.1/
  );
  assert.deepEqual(boundPorts, [{ port: 8000, host: '192.0.2.1' }]);

  boundPorts.length = 0;
  simulatedCode = 'EMFILE';
  await assert.rejects(
    () => failFastModule.findAvailablePort(8000, 8100, '127.0.0.1'),
    /Port availability check failed on 127\.0\.0\.1:8000/
  );
  assert.deepEqual(boundPorts, [{ port: 8000, host: '127.0.0.1' }]);
});

function resolveTestPythonBinary() {
  const isHostWindows = path.sep === '\\' || process.env.OS === 'Windows_NT';
  const candidates = [
    process.env.DSA_PYTHON,
    ...(isHostWindows ? ['python', 'python3'] : ['python3', 'python']),
  ].filter(Boolean);
  for (const bin of candidates) {
    try {
      execFileSync(bin, ['-c', 'import sys; assert sys.version_info >= (3, 10)'], {
        stdio: 'pipe',
        windowsHide: true,
      });
      return bin;
    } catch (_error) {
    }
  }
  return null;
}

function canImportRealMainAndUvicorn(pythonBin, repoRoot) {
  if (!pythonBin) {
    return false;
  }
  try {
    execFileSync(pythonBin, ['-c', 'import main, uvicorn'], {
      cwd: repoRoot,
      stdio: 'pipe',
      windowsHide: true,
    });
    return true;
  } catch (_error) {
    return false;
  }
}

function writeRealPythonBackendHarness(harnessPath) {
  fs.writeFileSync(
    harnessPath,
    [
      'import argparse, ast, asyncio, errno, hashlib, hmac, inspect, json, logging, os, socket, sys, time, types',
      'from pathlib import Path',
      '',
      'repo_root = Path(os.environ["DSA_TEST_REPO_ROOT"])',
      'initial_desktop_token = os.environ.get("DSA_DESKTOP_SESSION_TOKEN", "")',
      'sys.path.insert(0, str(repo_root))',
      '',
      'def _build_health_asgi_app():',
      '    async def app(scope, receive, send):',
      '        if scope["type"] == "lifespan":',
      '            while True:',
      '                msg = await receive()',
      '                if msg["type"] == "lifespan.startup":',
      '                    await send({"type": "lifespan.startup.complete"})',
      '                elif msg["type"] == "lifespan.shutdown":',
      '                    await send({"type": "lifespan.shutdown.complete"})',
      '                    return',
      '            return',
      '        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}',
      '        challenge = headers.get("x-dsa-desktop-challenge", "")',
      '        token = initial_desktop_token or os.environ.get("DSA_DESKTOP_SESSION_TOKEN", "")',
      '        proof = hmac.new(token.encode("utf-8"), f"dsa-desktop-health-v1:{challenge}".encode("utf-8"), hashlib.sha256).hexdigest() if (token and challenge) else ""',
      '        resp_headers = [(b"content-type", b"application/json")]',
      '        if proof:',
      '            resp_headers.append((b"x-dsa-desktop-health-proof", proof.encode("ascii")))',
      '        await send({"type": "http.response.start", "status": 200, "headers": resp_headers})',
      '        await send({"type": "http.response.body", "body": b"{\\"status\\":\\"ok\\"}"})',
      '    return app',
      '',
      'def _install_api_app_stubs():',
      '    api_pkg = types.ModuleType("api")',
      '    api_app_mod = types.ModuleType("api.app")',
      '    api_app_mod.app = _build_health_asgi_app()',
      '    api_mw_pkg = types.ModuleType("api.middlewares")',
      '    api_sec_mod = types.ModuleType("api.middlewares.security_guard")',
      '    api_sec_mod.uvicorn_proxy_kwargs = lambda: {}',
      '    sys.modules["api"] = api_pkg',
      '    sys.modules["api.app"] = api_app_mod',
      '    sys.modules["api.middlewares"] = api_mw_pkg',
      '    sys.modules["api.middlewares.security_guard"] = api_sec_mod',
      '',
      'def _install_stdlib_uvicorn_fallback():',
      '    uv_mod = types.ModuleType("uvicorn")',
      '    class Config:',
      '        def __init__(self, app, host="127.0.0.1", port=8000, log_level="info", **kwargs):',
      '            self.app = app',
      '            self.host = host',
      '            self.port = port',
      '            self.log_level = log_level',
      '        def configure_logging(self):',
      '            lvl = getattr(logging, str(self.log_level or "INFO").upper(), logging.INFO)',
      '            logging.getLogger("uvicorn.error").setLevel(lvl)',
      '    class Server:',
      '        def __init__(self, config):',
      '            self.config = config',
      '            self.started = False',
      '            self.should_exit = False',
      '            self._servers = []',
      '        async def startup(self, sockets=None):',
      '            self.config.configure_logging()',
      '            async def _handle(reader, writer):',
      '                try:',
      '                    raw = await reader.readuntil(b"\\r\\n\\r\\n")',
      '                    lines = raw.decode("latin1").split("\\r\\n")',
      '                    hdrs = []',
      '                    for line in lines[1:]:',
      '                        if ":" in line:',
      '                            k, v = line.split(":", 1)',
      '                            hdrs.append((k.strip().encode("latin1"), v.strip().encode("latin1")))',
      '                    sent = []',
      '                    async def send(ev):',
      '                        sent.append(ev)',
      '                    async def receive():',
      '                        return {"type": "http.request", "body": b""}',
      '                    await self.config.app({"type": "http", "headers": hdrs}, receive, send)',
      '                    start_ev = next(e for e in sent if e["type"] == "http.response.start")',
      '                    body_ev = next(e for e in sent if e["type"] == "http.response.body")',
      '                    body = body_ev.get("body", b"")',
      '                    out = [f"HTTP/1.1 {start_ev[\'status\']} OK\\r\\nContent-Length: {len(body)}\\r\\nConnection: close\\r\\n".encode("latin1")]',
      '                    for hk, hv in start_ev.get("headers", []):',
      '                        out.append(hk + b": " + hv + b"\\r\\n")',
      '                    out.append(b"\\r\\n" + body)',
      '                    writer.write(b"".join(out))',
      '                    await writer.drain()',
      '                finally:',
      '                    writer.close()',
      '            try:',
      '                srv = await asyncio.start_server(_handle, host=self.config.host, port=self.config.port)',
      '            except OSError as exc:',
      '                logging.getLogger("uvicorn.error").error(exc)',
      '                sys.exit(1)',
      '            self._servers.append(srv)',
      '            self.started = True',
      '        async def serve(self, sockets=None):',
      '            await self.startup(sockets=sockets)',
      '            while not self.should_exit:',
      '                await asyncio.sleep(0.05)',
      '        def run(self, sockets=None):',
      '            asyncio.run(self.serve(sockets=sockets))',
      '    uv_mod.Config = Config',
      '    uv_mod.Server = Server',
      '    sys.modules["uvicorn"] = uv_mod',
      '',
      'def _load_ast_fallback_module():',
      '    _install_stdlib_uvicorn_fallback()',
      '    _install_api_app_stubs()',
      '    src_text = (repo_root / "main.py").read_text(encoding="utf-8")',
      '    tree = ast.parse(src_text, filename=str(repo_root / "main.py"))',
      '    wanted_consts = {"_ADDRESS_IN_USE_ERRNOS", "_SKIPPABLE_MULTI_TARGET_BIND_ERRNOS"}',
      '    wanted_funcs = {"_has_local_tcp_conflict", "_is_address_in_use_error", "_is_skippable_multi_target_bind_error", "_probe_api_server_bind", "_has_active_console_error_handler", "start_api_server"}',
      '    selected = []',
      '    for node in tree.body:',
      '        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id in wanted_consts:',
      '            selected.append(node)',
      '        elif isinstance(node, ast.FunctionDef) and node.name in wanted_funcs:',
      '            selected.append(node)',
      '    mod = types.ModuleType("dsa_main_ast")',
      '    mod.__dict__.update({"errno": errno, "inspect": inspect, "logging": logging, "socket": socket, "sys": sys, "time": time, "Config": object, "logger": logging.getLogger("main")})',
      '    sub_tree = ast.Module(body=selected, type_ignores=[])',
      '    ast.fix_missing_locations(sub_tree)',
      '    exec(compile(sub_tree, str(repo_root / "main.py"), "exec"), mod.__dict__)',
      '    return mod',
      '',
      'def main_entry():',
      '    parser = argparse.ArgumentParser()',
      '    parser.add_argument("--serve-only", action="store_true")',
      '    parser.add_argument("--host", default="127.0.0.1")',
      '    parser.add_argument("--port", type=int, required=True)',
      '    args, _ = parser.parse_known_args()',
      '    state_path = Path(os.environ["DSA_TEST_STATE_FILE"])',
      '    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {"attempt": 0}',
      '    state["attempt"] += 1',
      '    state_path.write_text(json.dumps(state), encoding="utf-8")',
      '    mode = os.environ.get("DSA_TEST_HARNESS_MODE", "conflict_chain")',
      '    force_stdlib = os.environ.get("DSA_TEST_FORCE_STDLIB_UVICORN") == "1"',
      '    blocker = None',
      '    try:',
      '        target_host = "nonexistent-host.invalid" if mode == "bad_bind_host" else args.host',
      '        if mode == "conflict_chain" and state["attempt"] == 1:',
      '            candidate = socket.socket(socket.AF_INET, socket.SOCK_STREAM)',
      '            try:',
      '                candidate.bind((target_host, args.port))',
      '                candidate.listen(1)',
      '                blocker = candidate',
      '            except OSError:',
      '                candidate.close()',
      '        if not force_stdlib:',
      '            _install_api_app_stubs()',
      '            import uvicorn  # noqa: F401 - require real installed uvicorn in full CLI test',
      '            import main as dsa_main',
      '            dsa_main.prepare_webui_frontend_assets = lambda: True',
      '            orig_setup = dsa_main._setup_runtime_logging',
      '            def _setup_with_critical_console(*s_args, **s_kwargs):',
      '                orig_setup(*s_args, **s_kwargs)',
      '                if os.environ.get("DSA_TEST_SUPPRESS_CONSOLE_ERROR") == "1":',
      '                    for handler in logging.getLogger().handlers:',
      '                        handler.setLevel(logging.CRITICAL)',
      '            dsa_main._setup_runtime_logging = _setup_with_critical_console',
      '            if mode == "bad_bind_host":',
      '                host_idx = sys.argv.index("--host")',
      '                sys.argv[host_idx + 1] = target_host',
      '            elif mode == "conflict_chain" and state["attempt"] == 2:',
      '                orig_probe = dsa_main._probe_api_server_bind',
      '                def _probe_then_steal(h, p):',
      '                    nonlocal blocker',
      '                    orig_probe(h, p)',
      '                    candidate = socket.socket(socket.AF_INET, socket.SOCK_STREAM)',
      '                    try:',
      '                        if sys.platform == "win32":',
      '                            candidate.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)',
      '                            h = "0.0.0.0"',
      '                        candidate.bind((h, p))',
      '                        candidate.listen(1)',
      '                        blocker = candidate',
      '                    except OSError:',
      '                        candidate.close()',
      '                dsa_main._probe_api_server_bind = _probe_then_steal',
      '            return dsa_main.main()',
      '',
      '        dsa_ast = _load_ast_fallback_module()',
      '        root_logger = logging.getLogger()',
      '        root_logger.handlers.clear()',
      '        root_logger.setLevel(logging.CRITICAL)',
      '        cfg = types.SimpleNamespace(log_level=os.environ.get("LOG_LEVEL", "CRITICAL"))',
      '        if mode == "conflict_chain" and state["attempt"] == 2:',
      '            orig_probe = dsa_ast._probe_api_server_bind',
      '            def _probe_then_steal_ast(h, p):',
      '                nonlocal blocker',
      '                orig_probe(h, p)',
      '                candidate = socket.socket(socket.AF_INET, socket.SOCK_STREAM)',
      '                try:',
      '                    candidate.bind((h, p))',
      '                    candidate.listen(1)',
      '                    blocker = candidate',
      '                except OSError:',
      '                    candidate.close()',
      '            dsa_ast._probe_api_server_bind = _probe_then_steal_ast',
      '        try:',
      '            dsa_ast.start_api_server(host=target_host, port=args.port, config=cfg)',
      '        except Exception as exc:',
      '            msg = f"Failed to start FastAPI server: {exc}"',
      '            if not dsa_ast._has_active_console_error_handler(logging.getLogger("main")):',
      '                sys.stderr.write(f"ERROR: {msg}\\n")',
      '                sys.stderr.flush()',
      '            return 1',
      '        while True:',
      '            time.sleep(0.2)',
      '    finally:',
      '        if blocker is not None:',
      '            blocker.close()',
      '',
      'if __name__ == "__main__":',
      '    sys.exit(main_entry())',
    ].join('\n'),
    'utf-8'
  );
}

test('real main.py CLI + Uvicorn startup retries pre-bind and LOG_LEVEL=CRITICAL secondary bind conflicts via stderr fallback', async (t) => {
  const pythonBin = resolveTestPythonBinary();
  const repoRoot = path.resolve(__dirname, '..', '..', '..');
  if (!canImportRealMainAndUvicorn(pythonBin, repoRoot)) {
    t.skip('Full Python backend dependencies (main + uvicorn) are not installed in this Node-only environment');
    return;
  }

  const realChildProcess = require('node:child_process');
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-real-cli-conflict-'));
  const userDataDir = path.join(tempRoot, 'userData');
  fs.mkdirSync(userDataDir, { recursive: true });
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  fs.writeFileSync(path.join(userDataDir, '.env'), 'LOG_LEVEL=CRITICAL\n', 'utf-8');

  const stateFile = path.join(tempRoot, 'attempt_state.json');
  const harnessPath = path.join(tempRoot, 'real_backend_harness.py');
  writeRealPythonBackendHarness(harnessPath);

  let activeWindow = null;
  class TrackingWindow extends EventEmitter {
    constructor() {
      super();
      this.loadedUrls = [];
      activeWindow = this;
      this.webContents = Object.assign(new EventEmitter(), {
        getURL: () => '',
        setWindowOpenHandler: () => undefined,
        send: () => undefined,
        session: {
          cookies: { set: async () => undefined },
          webRequest: { onBeforeSendHeaders: () => undefined },
        },
      });
    }
    loadFile() { return Promise.resolve(); }
    loadURL(url) {
      this.loadedUrls.push(url);
      return Promise.resolve();
    }
    isDestroyed() { return false; }
  }

  const conflictSpawnedPorts = [];
  let readyCallback = null;
  const mainModule = loadMainModule(t, {
    platform: process.platform,
    browserWindow: TrackingWindow,
    childProcess: {
      ...realChildProcess,
      spawn: (cmd, args, options) => {
        // Windows stopBackend also spawns taskkill. Only replace backend launches.
        if (cmd === 'taskkill') return realChildProcess.spawn(cmd, args, options);
        const serveOnlyIdx = args.indexOf('--serve-only');
        const portIdx = args.indexOf('--port');
        conflictSpawnedPorts.push(Number(args[portIdx + 1]));
        const forwardArgs = ['-X', 'utf8', harnessPath, ...args.slice(serveOnlyIdx)];
        return realChildProcess.spawn(pythonBin, forwardArgs, {
          ...options,
          env: {
            ...options.env,
            DSA_TEST_REPO_ROOT: repoRoot,
            DSA_TEST_STATE_FILE: stateFile,
            DSA_TEST_HARNESS_MODE: 'conflict_chain',
            DSA_TEST_SUPPRESS_CONSOLE_ERROR: '1',
          },
        });
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
  });

  mainModule.__setDesktopUpdateCheckerForTest(async ({ currentVersion }) => ({
    status: mainModule.UPDATE_STATUS.UP_TO_DATE,
    currentVersion,
  }));
  t.after(async () => {
    mainModule.__setDesktopUpdateCheckerForTest(null);
    await mainModule.stopBackend();
  });

  await readyCallback();

  assert.equal(conflictSpawnedPorts.length, 3);
  assert.ok(
    conflictSpawnedPorts[0] < conflictSpawnedPorts[1] &&
      conflictSpawnedPorts[1] < conflictSpawnedPorts[2],
    `expected strictly increasing ports across retries, got ${JSON.stringify(conflictSpawnedPorts)}`
  );
  const readyState = await mainModule.__getIpcMainHandler('desktop:get-startup-state')();
  assert.equal(readyState.stage, mainModule.STARTUP_STAGE.READY);
  assert.equal(readyState.port, conflictSpawnedPorts[2]);
  assert.equal(activeWindow.loadedUrls.length, 1);
  assert.ok(activeWindow.loadedUrls[0].startsWith(`http://127.0.0.1:${conflictSpawnedPorts[2]}/`));
  await mainModule.stopBackend();
});

test('real main.py CLI startup fails fast on address resolution errors without port retries', async (t) => {
  const pythonBin = resolveTestPythonBinary();
  const repoRoot = path.resolve(__dirname, '..', '..', '..');
  if (!canImportRealMainAndUvicorn(pythonBin, repoRoot)) {
    t.skip('Full Python backend dependencies (main + uvicorn) are not installed in this Node-only environment');
    return;
  }

  const realChildProcess = require('node:child_process');
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-real-cli-badhost-'));
  const badHostUserData = path.join(tempRoot, 'userDataBadHost');
  fs.mkdirSync(badHostUserData, { recursive: true });
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  fs.writeFileSync(path.join(badHostUserData, '.env'), 'LOG_LEVEL=CRITICAL\n', 'utf-8');

  const badHostStateFile = path.join(tempRoot, 'bad_host_state.json');
  const harnessPath = path.join(tempRoot, 'real_backend_harness.py');
  writeRealPythonBackendHarness(harnessPath);

  class FakeWindow extends EventEmitter {
    constructor() {
      super();
      this.webContents = Object.assign(new EventEmitter(), {
        getURL: () => '',
        setWindowOpenHandler: () => undefined,
        send: () => undefined,
        session: {
          cookies: { set: async () => undefined },
          webRequest: { onBeforeSendHeaders: () => undefined },
        },
      });
    }
    loadFile() { return Promise.resolve(); }
    loadURL() { return Promise.resolve(); }
    isDestroyed() { return false; }
  }

  const badHostSpawnedPorts = [];
  let badHostReady = null;
  const badHostModule = loadMainModule(t, {
    platform: process.platform,
    browserWindow: FakeWindow,
    childProcess: {
      ...realChildProcess,
      spawn: (cmd, args, options) => {
        // Windows stopBackend also spawns taskkill. Only replace backend launches.
        if (cmd === 'taskkill') return realChildProcess.spawn(cmd, args, options);
        const serveOnlyIdx = args.indexOf('--serve-only');
        const portIdx = args.indexOf('--port');
        badHostSpawnedPorts.push(Number(args[portIdx + 1]));
        const forwardArgs = ['-X', 'utf8', harnessPath, ...args.slice(serveOnlyIdx)];
        return realChildProcess.spawn(pythonBin, forwardArgs, {
          ...options,
          env: {
            ...options.env,
            DSA_TEST_REPO_ROOT: repoRoot,
            DSA_TEST_STATE_FILE: badHostStateFile,
            DSA_TEST_HARNESS_MODE: 'bad_bind_host',
            DSA_TEST_SUPPRESS_CONSOLE_ERROR: '1',
          },
        });
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => badHostUserData,
      whenReady: () => ({
        then: (cb) => {
          badHostReady = cb;
        },
      }),
    },
  });
  t.after(async () => {
    await badHostModule.stopBackend();
  });

  await badHostReady();

  assert.equal(badHostSpawnedPorts.length, 1);
  const errorState = await badHostModule.__getIpcMainHandler('desktop:get-startup-state')();
  assert.equal(errorState.stage, badHostModule.STARTUP_STAGE.ERROR);
  assert.doesNotMatch(String(errorState.error || ''), /Backend port conflict persisted/);
});

test('bare-Python stdlib fallback exercises AST-extracted start_api_server conflicts and bad-host fail-fast for Node-only CI', async (t) => {
  const pythonBin = resolveTestPythonBinary();
  assert.ok(pythonBin, 'python >= 3.10 is required for bare-Python stdlib port conflict test');

  const realChildProcess = require('node:child_process');
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-desktop-bare-py-conflict-'));
  const userDataDir = path.join(tempRoot, 'userData');
  fs.mkdirSync(userDataDir, { recursive: true });
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }));

  fs.writeFileSync(path.join(userDataDir, '.env'), 'LOG_LEVEL=CRITICAL\n', 'utf-8');

  const repoRoot = path.resolve(__dirname, '..', '..', '..');
  const stateFile = path.join(tempRoot, 'attempt_state.json');
  const harnessPath = path.join(tempRoot, 'real_backend_harness.py');
  writeRealPythonBackendHarness(harnessPath);

  class FakeWindow extends EventEmitter {
    constructor() {
      super();
      this.loadedUrls = [];
      this.webContents = Object.assign(new EventEmitter(), {
        getURL: () => '',
        setWindowOpenHandler: () => undefined,
        send: () => undefined,
        session: {
          cookies: { set: async () => undefined },
          webRequest: { onBeforeSendHeaders: () => undefined },
        },
      });
    }
    loadFile() { return Promise.resolve(); }
    loadURL(url) {
      this.loadedUrls.push(url);
      return Promise.resolve();
    }
    isDestroyed() { return false; }
  }

  const conflictSpawnedPorts = [];
  let readyCallback = null;
  const mainModule = loadMainModule(t, {
    platform: process.platform,
    browserWindow: FakeWindow,
    childProcess: {
      ...realChildProcess,
      spawn: (cmd, args, options) => {
        // Windows stopBackend also spawns taskkill. Only replace backend launches.
        if (cmd === 'taskkill') return realChildProcess.spawn(cmd, args, options);
        const serveOnlyIdx = args.indexOf('--serve-only');
        const portIdx = args.indexOf('--port');
        conflictSpawnedPorts.push(Number(args[portIdx + 1]));
        const forwardArgs = ['-X', 'utf8', harnessPath, ...args.slice(serveOnlyIdx)];
        return realChildProcess.spawn(pythonBin, forwardArgs, {
          ...options,
          env: {
            ...options.env,
            DSA_TEST_REPO_ROOT: repoRoot,
            DSA_TEST_STATE_FILE: stateFile,
            DSA_TEST_HARNESS_MODE: 'conflict_chain',
            DSA_TEST_FORCE_STDLIB_UVICORN: '1',
          },
        });
      },
    },
    app: {
      isPackaged: false,
      getVersion: () => '3.36.0',
      getPath: () => userDataDir,
      whenReady: () => ({
        then: (cb) => {
          readyCallback = cb;
        },
      }),
    },
  });

  mainModule.__setDesktopUpdateCheckerForTest(async ({ currentVersion }) => ({
    status: mainModule.UPDATE_STATUS.UP_TO_DATE,
    currentVersion,
  }));
  t.after(async () => {
    mainModule.__setDesktopUpdateCheckerForTest(null);
    await mainModule.stopBackend();
  });

  await readyCallback();

  assert.equal(conflictSpawnedPorts.length, 3);
  const readyState = await mainModule.__getIpcMainHandler('desktop:get-startup-state')();
  assert.equal(readyState.stage, mainModule.STARTUP_STAGE.READY);
  assert.equal(readyState.port, conflictSpawnedPorts[2]);
  await mainModule.stopBackend();
});
