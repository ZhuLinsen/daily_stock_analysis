import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import {
  PORTFOLIO_COST_METHOD_STORAGE_KEY,
  PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY,
  buildPortfolioAccountFingerprint,
  matchesPortfolioAccountFingerprint,
  normalizePortfolioAccountOption,
  normalizeStoredPortfolioCostMethod,
  parseStoredPortfolioAccountRaw,
  readStoredPortfolioAccountSnapshot,
  readStoredPortfolioCostMethodSnapshot,
  serializeStoredPortfolioAccount,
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
};

describe('portfolioPreferences', () => {
  const originalLocalStorageDescriptor = Object.getOwnPropertyDescriptor(window, 'localStorage');

  beforeEach(() => {
    window.localStorage.clear();
  });

  afterEach(() => {
    if (originalLocalStorageDescriptor) {
      Object.defineProperty(window, 'localStorage', originalLocalStorageDescriptor);
    }
    window.localStorage.clear();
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

  it('builds, serializes, and strictly verifies account fingerprints against cross-DB ID collisions', () => {
    const fingerprint = buildPortfolioAccountFingerprint(SAMPLE_ACCOUNT);
    expect(fingerprint).toEqual({
      accountId: 2,
      name: 'US Margin',
      broker: 'IBKR',
      market: 'us',
      baseCurrency: 'USD',
      createdAt: '2026-03-19T00:00:00Z',
    });

    expect(matchesPortfolioAccountFingerprint(SAMPLE_ACCOUNT, fingerprint!)).toBe(true);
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

    // Bare legacy numeric string without fingerprint is rejected to null.
    expect(parseStoredPortfolioAccountRaw('2')).toBeNull();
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
