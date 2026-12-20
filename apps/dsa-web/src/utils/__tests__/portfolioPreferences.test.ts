import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  PORTFOLIO_ADVANCED_ACCOUNT_STORAGE_KEY,
  PORTFOLIO_COST_METHOD_STORAGE_KEY,
  PORTFOLIO_RETIRED_ACCOUNT_STORAGE_KEY,
  PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY,
  buildPortfolioAccountFingerprint,
  matchesPortfolioAccountFingerprint,
  normalizePortfolioAccountOption,
  normalizeStoredPortfolioCostMethod,
  parseStoredPortfolioAccountRaw,
  readDesktopPortfolioPreferences,
  readStoredPortfolioAccountSnapshot,
  readStoredPortfolioCostMethodSnapshot,
  resetDesktopPortfolioPreferencesSessionState,
  serializeStoredPortfolioAccount,
  writeDesktopPortfolioPreferences,
  writeStoredPortfolioAccount,
  writeStoredPortfolioCostMethod,
} from '../portfolioPreferences';

const SAMPLE_ACCOUNT = {
  id: 2,
  name: 'US Margin',
  broker: 'IBKR',
  market: 'us' as const,
  baseCurrency: 'USD',
  isActive: true,
  ownerId: null,
  createdAt: '2026-03-19T00:00:00Z',
  updatedAt: '2026-03-19T00:00:00Z',
  ledgerScope: 'db-scope-a',
  previousLedgerScopes: [] as string[],
};

describe('portfolioPreferences', () => {
  const originalLocalStorageDescriptor = Object.getOwnPropertyDescriptor(window, 'localStorage');

  beforeEach(() => {
    window.localStorage.clear();
    resetDesktopPortfolioPreferencesSessionState();
    delete (window as { dsaDesktop?: unknown }).dsaDesktop;
  });

  afterEach(() => {
    if (originalLocalStorageDescriptor) {
      Object.defineProperty(window, 'localStorage', originalLocalStorageDescriptor);
    }
    window.localStorage.clear();
    resetDesktopPortfolioPreferencesSessionState();
    delete (window as { dsaDesktop?: unknown }).dsaDesktop;
  });

  it('normalizes dropdown account options and cost methods safely', () => {
    expect(normalizePortfolioAccountOption('all')).toBe('all');
    expect(normalizePortfolioAccountOption('1')).toBe(1);
    expect(normalizePortfolioAccountOption('42')).toBe(42);
    expect(normalizePortfolioAccountOption('0')).toBe('all');
    expect(normalizePortfolioAccountOption('-3')).toBe('all');
    expect(normalizePortfolioAccountOption('01')).toBe('all');
    expect(normalizePortfolioAccountOption('1.5')).toBe('all');
    expect(normalizePortfolioAccountOption('9007199254740992')).toBe('all');
    expect(normalizePortfolioAccountOption('abc')).toBe('all');

    expect(normalizeStoredPortfolioCostMethod('fifo')).toBe('fifo');
    expect(normalizeStoredPortfolioCostMethod('avg')).toBe('avg');
    expect(normalizeStoredPortfolioCostMethod('lifo')).toBe('fifo');
    expect(normalizeStoredPortfolioCostMethod(null)).toBe('fifo');
  });

  it('builds, serializes, and verifies fingerprints across linear lineage while rejecting cross-DB or diverged clones (OR-COR-a30105fc)', () => {
    const fingerprint = buildPortfolioAccountFingerprint(SAMPLE_ACCOUNT);
    expect(fingerprint).toEqual({
      accountId: 2,
      name: 'US Margin',
      broker: 'IBKR',
      market: 'us',
      baseCurrency: 'USD',
      createdAt: '2026-03-19T00:00:00Z',
      ledgerScope: 'db-scope-a',
    });

    expect(matchesPortfolioAccountFingerprint(SAMPLE_ACCOUNT, fingerprint!)).toBe(true);
    // Linear tracked write on the SAME ledger advances ledgerScope while keeping db-scope-a in previousLedgerScopes.
    expect(
      matchesPortfolioAccountFingerprint(
        {
          ...SAMPLE_ACCOUNT,
          ledgerScope: 'db-scope-a-after-trade',
          previousLedgerScopes: ['db-scope-a'],
        },
        fingerprint!,
      ),
    ).toBe(true);
    // Diverged backup clone or in-place legacy overwrite rotates ledgerScope and clears previousLedgerScopes.
    expect(
      matchesPortfolioAccountFingerprint(
        {
          ...SAMPLE_ACCOUNT,
          ledgerScope: 'db-scope-b-diverged',
          previousLedgerScopes: [],
        },
        fingerprint!,
      ),
    ).toBe(false);
    // Missing ledgerScope is rejected so unscoped accounts cannot collide across DBs.
    expect(buildPortfolioAccountFingerprint({ ...SAMPLE_ACCOUNT, ledgerScope: null })).toBeNull();
    // Same numeric ID in a new database with different createdAt or metadata must NOT match.
    expect(
      matchesPortfolioAccountFingerprint({ ...SAMPLE_ACCOUNT, createdAt: '2026-12-16T00:00:00Z' }, fingerprint!),
    ).toBe(false);
    expect(
      matchesPortfolioAccountFingerprint({ ...SAMPLE_ACCOUNT, name: 'Different Account' }, fingerprint!),
    ).toBe(false);
    expect(
      matchesPortfolioAccountFingerprint({ ...SAMPLE_ACCOUNT, baseCurrency: 'CNY' }, fingerprint!),
    ).toBe(false);

    // Bare legacy numeric string or legacy 6-field JSON without ledgerScope is rejected to null.
    expect(parseStoredPortfolioAccountRaw('2')).toBeNull();
    expect(parseStoredPortfolioAccountRaw(JSON.stringify({
      accountId: 2,
      name: 'US Margin',
      broker: 'IBKR',
      market: 'us',
      baseCurrency: 'USD',
      createdAt: '2026-03-19T00:00:00Z',
    }))).toBeNull();
    expect(parseStoredPortfolioAccountRaw('all')).toBe('all');
    expect(parseStoredPortfolioAccountRaw(serializeStoredPortfolioAccount(fingerprint!))).toEqual(fingerprint);
  });

  it('only retires a matching selection without overwriting its primary key', () => {
    const acc3 = buildPortfolioAccountFingerprint({ ...SAMPLE_ACCOUNT, id: 3, name: 'To Archive' })!;
    const raw3 = serializeStoredPortfolioAccount(acc3);

    // Case 1: Window B already wrote 'all' before Window A checks.
    window.localStorage.setItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY, 'all');
    const skipped = writeStoredPortfolioAccount('all', window.localStorage, {
      expectedRaw: raw3,
    });
    expect(skipped).toEqual({ ok: true, skipped: true, clearedStale: false });
    expect(readStoredPortfolioAccountSnapshot(window.localStorage).value).toBe('all');

    // Case 2: Single-window retirement resolves effective snapshot to 'all' without clobbering primary key.
    window.localStorage.setItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY, raw3);
    const retired = writeStoredPortfolioAccount('all', window.localStorage, {
      expectedRaw: raw3,
    });
    expect(retired).toEqual({ ok: true, skipped: false, clearedStale: false });
    expect(readStoredPortfolioAccountSnapshot(window.localStorage)).toEqual({
      raw: 'all',
      value: 'all',
    });
    expect(window.localStorage.getItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY)).toBe(raw3);
  });

  it.each(['getItem', 'setItem'])('preserves a concurrent selection during %s (OR-COR-b39a9a6c)', (step) => {
    const acc3 = buildPortfolioAccountFingerprint({ ...SAMPLE_ACCOUNT, id: 3, name: 'To Archive' })!;
    const acc5 = buildPortfolioAccountFingerprint({ ...SAMPLE_ACCOUNT, id: 5, name: 'Window B Choice' })!;
    const raw3 = serializeStoredPortfolioAccount(acc3);
    const raw5 = serializeStoredPortfolioAccount(acc5);
    window.localStorage.setItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY, raw3);

    let injectedConcurrentWindowBWrite = false;
    const racingStorage = {
      get length() { return window.localStorage.length; },
      clear: () => window.localStorage.clear(),
      key: (index: number) => window.localStorage.key(index),
      removeItem: (key: string) => window.localStorage.removeItem(key),
      getItem: (key: string) => {
        const value = window.localStorage.getItem(key);
        if (step === 'getItem' && key === PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY && !injectedConcurrentWindowBWrite) {
          // A has read #3. B selects #5 before A can resolve the effective snapshot.
          injectedConcurrentWindowBWrite = true;
          writeStoredPortfolioAccount(acc5, window.localStorage);
        }
        return value;
      },
      setItem: (key: string, value: string) => {
        if (step === 'setItem' && !injectedConcurrentWindowBWrite) {
          injectedConcurrentWindowBWrite = true;
          // Window B writes #5 right after Window A finished getItem and right before Window A's setItem!
          writeStoredPortfolioAccount(acc5, window.localStorage);
        }
        window.localStorage.setItem(key, value);
      },
    } as Storage;

    const raceOutcome = writeStoredPortfolioAccount('all', racingStorage, {
      expectedRaw: raw3,
    });
    expect(raceOutcome).toEqual({ ok: true, skipped: false, clearedStale: false });
    expect(injectedConcurrentWindowBWrite).toBe(true);
    expect(window.localStorage.getItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY)).toBe(raw5);
    expect(readStoredPortfolioAccountSnapshot(window.localStorage)).toEqual({
      raw: raw5,
      value: acc5,
    });
  });

  it('advances stored account ledgerScope via sidecar without clobbering concurrent window selections', () => {
    const acc2V1 = buildPortfolioAccountFingerprint(SAMPLE_ACCOUNT)!;
    const acc2V2 = { ...acc2V1, ledgerScope: 'db-scope-a-v2' };
    const acc5 = buildPortfolioAccountFingerprint({ ...SAMPLE_ACCOUNT, id: 5, name: 'Other Window' })!;

    writeStoredPortfolioAccount(acc2V1, window.localStorage);
    const advanced = writeStoredPortfolioAccount(acc2V2, window.localStorage, {
      expectedRaw: serializeStoredPortfolioAccount(acc2V1),
      expectedAccount: acc2V1,
    });
    expect(advanced).toEqual({ ok: true, skipped: false, clearedStale: false });
    expect(window.localStorage.getItem(PORTFOLIO_ADVANCED_ACCOUNT_STORAGE_KEY)).toBeTruthy();
    expect(readStoredPortfolioAccountSnapshot(window.localStorage).value).toEqual(acc2V2);

    // A stale window still sees the original primary key, but the effective scope has advanced.
    const staleRetirement = writeStoredPortfolioAccount('all', window.localStorage, {
      expectedRaw: serializeStoredPortfolioAccount(acc2V1),
      expectedAccount: acc2V1,
    });
    expect(staleRetirement.skipped).toBe(true);
    expect(readStoredPortfolioAccountSnapshot(window.localStorage).value).toEqual(acc2V2);

    // Retiring acc2V2 afterwards retires both base raw and advanced raw cleanly.
    writeStoredPortfolioAccount('all', window.localStorage, {
      expectedRaw: serializeStoredPortfolioAccount(acc2V2),
      expectedAccount: acc2V2,
    });
    expect(readStoredPortfolioAccountSnapshot(window.localStorage).value).toBe('all');
    expect(window.localStorage.getItem(PORTFOLIO_RETIRED_ACCOUNT_STORAGE_KEY)).toBeTruthy();

    // Selecting #5 ignores old sidecars for #2.
    writeStoredPortfolioAccount(acc5, window.localStorage);
    expect(readStoredPortfolioAccountSnapshot(window.localStorage).value).toEqual(acc5);
  });

  it('evicts stale keys when storage is readable but setItem throws QuotaExceededError', () => {
    const fingerprint = buildPortfolioAccountFingerprint(SAMPLE_ACCOUNT)!;
    const store = new Map<string, string>([
      [PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY, serializeStoredPortfolioAccount(fingerprint)],
      [PORTFOLIO_COST_METHOD_STORAGE_KEY, 'avg'],
    ]);
    const quotaFullStorage = {
      get length() { return store.size; },
      clear: () => store.clear(),
      key: (i: number) => Array.from(store.keys())[i] ?? null,
      getItem: (k: string) => store.get(k) ?? null,
      removeItem: (k: string) => { store.delete(k); },
      setItem: () => { throw new Error('QuotaExceededError'); },
    } as Storage;

    const accResult = writeStoredPortfolioAccount('all', quotaFullStorage);
    const costResult = writeStoredPortfolioCostMethod('fifo', quotaFullStorage);

    expect(accResult).toEqual({ ok: false, skipped: false, clearedStale: true });
    expect(costResult).toEqual({ ok: false, skipped: false, clearedStale: true });
    // Stale keys must be evicted so next mount cannot silently revive #2 or avg.
    expect(readStoredPortfolioAccountSnapshot(quotaFullStorage).value).toBeNull();
    expect(readStoredPortfolioCostMethodSnapshot(quotaFullStorage).value).toBeNull();
  });

  it('overlays in-session desktop preferences when desktop IPC writes fail and flushes on recovery', async () => {
    const fingerprint = buildPortfolioAccountFingerprint(SAMPLE_ACCOUNT)!;
    const getPortfolioPreferences = vi.fn().mockResolvedValue({
      selectedAccount: fingerprint,
      costMethod: 'avg',
    });
    const setPortfolioPreferences = vi.fn()
      .mockResolvedValueOnce({ ok: false, skipped: false, clearedStale: false })
      .mockResolvedValueOnce({ ok: false, skipped: false, clearedStale: false })
      .mockResolvedValueOnce({ ok: true, skipped: false, clearedStale: false });

    (window as { dsaDesktop?: unknown }).dsaDesktop = {
      version: '3.36.0',
      getPortfolioPreferences,
      setPortfolioPreferences,
    };

    const failAcc = await writeDesktopPortfolioPreferences({ selectedAccount: 'all' });
    const failCost = await writeDesktopPortfolioPreferences({ costMethod: 'fifo' });
    expect(failAcc).toEqual({ ok: false, skipped: false, clearedStale: false });
    expect(failCost).toEqual({ ok: false, skipped: false, clearedStale: false });

    // Reading while desktop file remained stale must still return the session's newer 'all' + 'fifo'.
    expect(await readDesktopPortfolioPreferences()).toEqual({
      selectedAccount: 'all',
      costMethod: 'fifo',
      writeFailed: true,
      clearedStale: false,
    });

    // When writes recover, pending failed fields are flushed together.
    const recovered = await writeDesktopPortfolioPreferences({ costMethod: 'avg' });
    expect(recovered).toEqual({ ok: true, skipped: false, clearedStale: false });
    expect(setPortfolioPreferences).toHaveBeenLastCalledWith({
      selectedAccount: 'all',
      costMethod: 'avg',
    });
  });

  it('serializes desktop reads behind in-flight queued writes so remounts never read stale pre-queue account (OR-COR-3b8afb01)', async () => {
    const fingerprint = buildPortfolioAccountFingerprint(SAMPLE_ACCOUNT)!;
    let resolveFirstWrite!: (value: { ok: boolean; skipped: boolean; clearedStale: boolean }) => void;
    const delayedFirstWrite = new Promise<{ ok: boolean; skipped: boolean; clearedStale: boolean }>((resolve) => {
      resolveFirstWrite = resolve;
    });

    const persistedAccount: unknown = fingerprint;
    let persistedCost = 'avg';
    const getPortfolioPreferences = vi.fn().mockImplementation(async () => ({
      selectedAccount: persistedAccount,
      costMethod: persistedCost,
    }));
    const setPortfolioPreferences = vi.fn()
      .mockImplementationOnce(async (payload: { costMethod?: string }) => {
        const res = await delayedFirstWrite;
        if (res.ok && payload.costMethod) {
          persistedCost = payload.costMethod;
        }
        return res;
      })
      .mockImplementationOnce(async () => ({
        ok: false,
        skipped: false,
        clearedStale: false,
      }));

    (window as { dsaDesktop?: unknown }).dsaDesktop = {
      version: '3.36.0',
      getPortfolioPreferences,
      setPortfolioPreferences,
    };

    // 1. Cost method IPC is still in flight; 2. User switches account to 'all' (queued behind #1);
    // 3. Remount calls readDesktopPortfolioPreferences() BEFORE #1 resolves.
    const costWritePromise = writeDesktopPortfolioPreferences({ costMethod: 'fifo' });
    const accountWritePromise = writeDesktopPortfolioPreferences({ selectedAccount: 'all' });
    const remountReadPromise = readDesktopPortfolioPreferences();

    expect(getPortfolioPreferences).not.toHaveBeenCalled();

    resolveFirstWrite({ ok: true, skipped: false, clearedStale: false });
    await Promise.all([costWritePromise, accountWritePromise]);

    expect(await remountReadPromise).toEqual({
      selectedAccount: 'all',
      costMethod: 'fifo',
      writeFailed: true,
      clearedStale: false,
    });
  });

  it('falls back safely when localStorage accessor or all methods throw', () => {
    Object.defineProperty(window, 'localStorage', {
      configurable: true,
      get() {
        throw new Error('storage disabled');
      },
    });

    expect(readStoredPortfolioAccountSnapshot()).toEqual({ raw: null, value: null });
    expect(readStoredPortfolioCostMethodSnapshot()).toEqual({ raw: null, value: null });
    expect(writeStoredPortfolioAccount('all')).toEqual({ ok: false, skipped: false, clearedStale: false });
    expect(writeStoredPortfolioCostMethod('avg')).toEqual({ ok: false, skipped: false, clearedStale: false });
  });
});
