const assert = require('node:assert/strict');
const test = require('node:test');
const Module = require('node:module');

test('preload exposes desktop version from BrowserWindow additionalArguments', (t) => {
  const originalLoad = Module._load;
  const originalArgv = [...process.argv];
  const exposeInMainWorldCalls = [];
  const expectedVersion = '3.12.0';
  const ipcRenderer = {
    invoke: () => Promise.resolve(),
    on: () => undefined,
    removeListener: () => undefined,
  };

  Module._load = function patchedLoad(request, parent, isMain) {
    if (request === 'electron') {
      return {
        contextBridge: {
          exposeInMainWorld: (...args) => {
            exposeInMainWorldCalls.push(args);
          },
        },
        ipcRenderer,
      };
    }
    return originalLoad.call(this, request, parent, isMain);
  };

  const preloadPath = require.resolve('../preload.js');
  delete require.cache[preloadPath];
  process.argv = [...originalArgv, `--dsa-desktop-version=${expectedVersion}`];

  t.after(() => {
    Module._load = originalLoad;
    process.argv = originalArgv;
    delete require.cache[preloadPath];
  });

  const preloadModule = require('../preload.js');

  assert.equal(exposeInMainWorldCalls.length, 1);
  assert.equal(exposeInMainWorldCalls[0][0], 'dsaDesktop');
  assert.equal(exposeInMainWorldCalls[0][1].version, expectedVersion);
  assert.equal(typeof exposeInMainWorldCalls[0][1].getUpdateState, 'function');
  assert.equal(typeof exposeInMainWorldCalls[0][1].checkForUpdates, 'function');
  assert.equal(typeof exposeInMainWorldCalls[0][1].installDownloadedUpdate, 'function');
  assert.equal(typeof exposeInMainWorldCalls[0][1].openReleasePage, 'function');
  assert.equal(typeof exposeInMainWorldCalls[0][1].renderShareImage, 'function');
  assert.equal(typeof exposeInMainWorldCalls[0][1].getStartupState, 'function');
  assert.equal(typeof exposeInMainWorldCalls[0][1].retryStartup, 'function');
  assert.equal(typeof exposeInMainWorldCalls[0][1].openLogsDir, 'function');
  assert.equal(typeof exposeInMainWorldCalls[0][1].copyStartupDiagnostics, 'function');
  assert.equal(typeof exposeInMainWorldCalls[0][1].getPortfolioPreferences, 'function');
  assert.equal(typeof exposeInMainWorldCalls[0][1].setPortfolioPreferences, 'function');
  assert.equal(typeof exposeInMainWorldCalls[0][1].onUpdateStateChange, 'function');
  assert.equal(typeof exposeInMainWorldCalls[0][1].onStartupStateChange, 'function');
  assert.equal(
    preloadModule.readDesktopVersion([`--dsa-desktop-version=${expectedVersion}`]),
    expectedVersion
  );
});

test('preload falls back to empty version when BrowserWindow does not pass one', (t) => {
  const originalLoad = Module._load;
  const originalArgv = [...process.argv];
  const exposeInMainWorldCalls = [];
  const ipcRenderer = {
    invoke: () => Promise.resolve(),
    on: () => undefined,
    removeListener: () => undefined,
  };

  Module._load = function patchedLoad(request, parent, isMain) {
    if (request === 'electron') {
      return {
        contextBridge: {
          exposeInMainWorld: (...args) => {
            exposeInMainWorldCalls.push(args);
          },
        },
        ipcRenderer,
      };
    }
    return originalLoad.call(this, request, parent, isMain);
  };

  const preloadPath = require.resolve('../preload.js');
  delete require.cache[preloadPath];
  process.argv = originalArgv.filter((value) => !value.startsWith('--dsa-desktop-version='));

  t.after(() => {
    Module._load = originalLoad;
    process.argv = originalArgv;
    delete require.cache[preloadPath];
  });

  const preloadModule = require('../preload.js');

  assert.equal(exposeInMainWorldCalls.length, 1);
  assert.equal(exposeInMainWorldCalls[0][0], 'dsaDesktop');
  assert.equal(exposeInMainWorldCalls[0][1].version, '');
  assert.equal(preloadModule.readDesktopVersion(['--unrelated=1']), '');
});

test('createDesktopBridge delegates update actions to ipcRenderer', async (t) => {
  const originalLoad = Module._load;
  const listeners = new Map();
  const ipcRenderer = {
    invoke: async (channel, payload) => ({ channel, payload }),
    on: (channel, listener) => {
      listeners.set(channel, listener);
    },
    removeListener: (channel, listener) => {
      const current = listeners.get(channel);
      if (current === listener) {
        listeners.delete(channel);
      }
    },
  };

  const preloadPath = require.resolve('../preload.js');
  t.after(() => {
    Module._load = originalLoad;
    delete require.cache[preloadPath];
  });

  Module._load = function patchedLoad(request, parent, isMain) {
    if (request === 'electron') {
      return {
        contextBridge: {
          exposeInMainWorld: () => undefined,
        },
        ipcRenderer,
      };
    }
    return originalLoad.call(this, request, parent, isMain);
  };

  delete require.cache[preloadPath];
  const preloadModule = require('../preload.js');
  const desktopBridge = preloadModule.createDesktopBridge({
    version: '3.12.0',
    renderer: ipcRenderer,
  });

  assert.deepEqual(await desktopBridge.getUpdateState(), {
    channel: preloadModule.DESKTOP_GET_UPDATE_STATE_CHANNEL,
    payload: undefined,
  });
  assert.deepEqual(await desktopBridge.checkForUpdates(), {
    channel: preloadModule.DESKTOP_CHECK_FOR_UPDATES_CHANNEL,
    payload: undefined,
  });
  assert.deepEqual(await desktopBridge.installDownloadedUpdate(), {
    channel: preloadModule.DESKTOP_INSTALL_DOWNLOADED_UPDATE_CHANNEL,
    payload: undefined,
  });
  assert.deepEqual(await desktopBridge.openReleasePage('https://github.com/ZhuLinsen/daily_stock_analysis/releases/tag/v3.13.0'), {
    channel: preloadModule.DESKTOP_OPEN_RELEASE_PAGE_CHANNEL,
    payload: 'https://github.com/ZhuLinsen/daily_stock_analysis/releases/tag/v3.13.0',
  });
  assert.deepEqual(await desktopBridge.renderShareImage(17), {
    channel: preloadModule.DESKTOP_RENDER_SHARE_IMAGE_CHANNEL,
    payload: 17,
  });
  assert.deepEqual(await desktopBridge.getStartupState(), {
    channel: preloadModule.DESKTOP_GET_STARTUP_STATE_CHANNEL,
    payload: undefined,
  });
  assert.deepEqual(await desktopBridge.retryStartup(), {
    channel: preloadModule.DESKTOP_RETRY_STARTUP_CHANNEL,
    payload: undefined,
  });
  assert.deepEqual(await desktopBridge.openLogsDir(), {
    channel: preloadModule.DESKTOP_OPEN_LOGS_DIR_CHANNEL,
    payload: undefined,
  });
  assert.deepEqual(await desktopBridge.copyStartupDiagnostics(), {
    channel: preloadModule.DESKTOP_COPY_STARTUP_DIAGNOSTICS_CHANNEL,
    payload: undefined,
  });
  assert.deepEqual(await desktopBridge.getPortfolioPreferences(), {
    channel: preloadModule.DESKTOP_GET_PORTFOLIO_PREFERENCES_CHANNEL,
    payload: undefined,
  });
  const prefPayload = { selectedAccount: 'all', costMethod: 'avg' };
  assert.deepEqual(await desktopBridge.setPortfolioPreferences(prefPayload), {
    channel: preloadModule.DESKTOP_SET_PORTFOLIO_PREFERENCES_CHANNEL,
    payload: prefPayload,
  });

  const receivedPayloads = [];
  const unsubscribe = desktopBridge.onUpdateStateChange((payload) => {
    receivedPayloads.push(payload);
  });
  listeners.get(preloadModule.DESKTOP_UPDATE_STATE_EVENT)(null, { status: 'update-available' });
  unsubscribe();

  assert.deepEqual(receivedPayloads, [{ status: 'update-available' }]);
  assert.equal(listeners.has(preloadModule.DESKTOP_UPDATE_STATE_EVENT), false);

  const startupPayloads = [];
  const unsubscribeStartup = desktopBridge.onStartupStateChange((payload) => {
    startupPayloads.push(payload);
  });
  listeners.get(preloadModule.DESKTOP_STARTUP_STATE_EVENT)(null, { stage: 'waiting_health' });
  unsubscribeStartup();

  assert.deepEqual(startupPayloads, [{ stage: 'waiting_health' }]);
  assert.equal(listeners.has(preloadModule.DESKTOP_STARTUP_STATE_EVENT), false);
});
