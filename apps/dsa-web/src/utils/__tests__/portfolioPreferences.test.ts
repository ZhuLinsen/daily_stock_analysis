import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  PORTFOLIO_COST_METHOD_STORAGE_KEY,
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

  it('builds, serializes, and strictly verifies account fingerprints against cross-DB and backup-clone collisions', () => {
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
    // Cloned backup database with identical account row fields but different ledgerScope must NOT match.
    expect(
      matchesPortfolioAccountFingerprint({ ...SAMPLE_ACCOUNT, ledgerScope: 'db-scope-b' }, fingerprint!),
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

  it('supports compare-and-swap writes so concurrent tabs are not overwritten', () => {
    const fingerprint = buildPortfolioAccountFingerprint(SAMPLE_ACCOUNT)!;
    const rawFingerprint = serializeStoredPortfolioAccount(fingerprint);
    window.localStorage.setItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY, rawFingerprint);

    // Another tab switches to 'all' before stale fallback runs.
    window.localStorage.setItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY, 'all');

    const skipped = writeStoredPortfolioAccount('all', window.localStorage, {
      expectedRaw: rawFingerprint,
    });
    expect(skipped).toEqual({ ok: true, skipped: true, clearedStale: false });
    expect(window.localStorage.getItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY)).toBe('all');

    // CAS write succeeds when storage still matches expectedRaw.
    window.localStorage.setItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY, rawFingerprint);
    const written = writeStoredPortfolioAccount('all', window.localStorage, {
      expectedRaw: rawFingerprint,
    });
    expect(written).toEqual({ ok: true, skipped: false, clearedStale: false });
    expect(window.localStorage.getItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY)).toBe('all');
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
