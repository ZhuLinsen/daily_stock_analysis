import { getDesktopRuntimeApi } from '../desktop/runtime';
import type { PortfolioAccountItem, PortfolioCostMethod } from '../types/portfolio';

export const PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY = 'dsa.portfolio.selectedAccount';
export const PORTFOLIO_COST_METHOD_STORAGE_KEY = 'dsa.portfolio.costMethod';

export type PortfolioAccountSelection = 'all' | number;

export type StoredPortfolioAccountFingerprint = {
  accountId: number;
  name: string;
  broker: string | null;
  market: string;
  baseCurrency: string;
  createdAt: string;
};

export type StoredPortfolioAccountPreference = 'all' | StoredPortfolioAccountFingerprint;

export type StoredPortfolioAccountSnapshot = {
  raw: string | null;
  value: StoredPortfolioAccountPreference | null;
};

export type StoredPortfolioCostMethodSnapshot = {
  raw: string | null;
  value: PortfolioCostMethod | null;
};

export type PortfolioPreferenceWriteResult = {
  ok: boolean;
  skipped: boolean;
  clearedStale: boolean;
};

export type DesktopPortfolioPreferences = {
  selectedAccount: StoredPortfolioAccountPreference | null;
  costMethod: PortfolioCostMethod | null;
};

const POSITIVE_INTEGER_PATTERN = /^[1-9]\d*$/;

export function getPortfolioPreferencesStorage(): Storage | null {
  if (typeof window === 'undefined') {
    return null;
  }

  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

export function normalizePortfolioAccountOption(value?: string | null): PortfolioAccountSelection {
  if (!value || value === 'all') {
    return 'all';
  }
  if (!POSITIVE_INTEGER_PATTERN.test(value)) {
    return 'all';
  }
  const parsed = Number(value);
  if (!Number.isSafeInteger(parsed) || parsed <= 0) {
    return 'all';
  }
  return parsed;
}

export function normalizeStoredPortfolioCostMethod(value?: string | null): PortfolioCostMethod {
  if (value === 'avg' || value === 'fifo') {
    return value;
  }
  return 'fifo';
}

export function buildPortfolioAccountFingerprint(
  account: Partial<PortfolioAccountItem> | null | undefined,
): StoredPortfolioAccountFingerprint | null {
  if (!account || typeof account.id !== 'number' || !Number.isSafeInteger(account.id) || account.id <= 0) {
    return null;
  }
  const name = typeof account.name === 'string' ? account.name.trim() : '';
  const market = typeof account.market === 'string' ? account.market.trim() : '';
  const baseCurrency = typeof account.baseCurrency === 'string' ? account.baseCurrency.trim() : '';
  const createdAt = typeof account.createdAt === 'string' ? account.createdAt.trim() : '';
  const broker = typeof account.broker === 'string' ? (account.broker.trim() || null) : null;
  if (!name || !market || !baseCurrency || !createdAt) {
    return null;
  }
  return {
    accountId: account.id,
    name,
    broker,
    market,
    baseCurrency,
    createdAt,
  };
}

export function matchesPortfolioAccountFingerprint(
  account: PortfolioAccountItem,
  saved: StoredPortfolioAccountFingerprint,
): boolean {
  if (!saved.createdAt) {
    return false;
  }
  const current = buildPortfolioAccountFingerprint(account);
  if (!current) {
    return false;
  }
  return (
    current.accountId === saved.accountId
    && current.name === saved.name
    && current.broker === saved.broker
    && current.market === saved.market
    && current.baseCurrency === saved.baseCurrency
    && current.createdAt === saved.createdAt
  );
}

export function parseStoredPortfolioAccountObject(raw: unknown): StoredPortfolioAccountPreference | null {
  if (raw === 'all') {
    return 'all';
  }
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return null;
  }
  const record = raw as Record<string, unknown>;
  const accountId = typeof record.accountId === 'number'
    ? record.accountId
    : typeof record.accountId === 'string' && POSITIVE_INTEGER_PATTERN.test(record.accountId)
      ? Number(record.accountId)
      : NaN;
  if (!Number.isSafeInteger(accountId) || accountId <= 0) {
    return null;
  }
  const name = typeof record.name === 'string' ? record.name.trim() : '';
  const market = typeof record.market === 'string' ? record.market.trim() : '';
  const baseCurrency = typeof record.baseCurrency === 'string' ? record.baseCurrency.trim() : '';
  const createdAt = typeof record.createdAt === 'string' ? record.createdAt.trim() : '';
  const broker = typeof record.broker === 'string'
    ? (record.broker.trim() || null)
    : record.broker === null || record.broker === undefined
      ? null
      : null;

  if (!name || !market || !baseCurrency || !createdAt) {
    return null;
  }
  return {
    accountId,
    name,
    broker,
    market,
    baseCurrency,
    createdAt,
  };
}

export function serializeStoredPortfolioAccount(preference: StoredPortfolioAccountPreference): string {
  return preference === 'all' ? 'all' : JSON.stringify(preference);
}

export function parseStoredPortfolioAccountRaw(raw?: string | null): StoredPortfolioAccountPreference | null {
  if (!raw) {
    return null;
  }
  if (raw === 'all') {
    return 'all';
  }
  try {
    return parseStoredPortfolioAccountObject(JSON.parse(raw));
  } catch {
    return null;
  }
}

export function readStoredPortfolioAccountSnapshot(
  storage: Storage | null = getPortfolioPreferencesStorage(),
): StoredPortfolioAccountSnapshot {
  if (!storage) {
    return { raw: null, value: null };
  }
  try {
    const raw = storage.getItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY);
    return {
      raw,
      value: parseStoredPortfolioAccountRaw(raw),
    };
  } catch {
    return { raw: null, value: null };
  }
}

export function readStoredPortfolioCostMethodSnapshot(
  storage: Storage | null = getPortfolioPreferencesStorage(),
): StoredPortfolioCostMethodSnapshot {
  if (!storage) {
    return { raw: null, value: null };
  }
  try {
    const raw = storage.getItem(PORTFOLIO_COST_METHOD_STORAGE_KEY);
    if (raw === 'fifo' || raw === 'avg') {
      return { raw, value: raw };
    }
    return { raw, value: null };
  } catch {
    return { raw: null, value: null };
  }
}

function evictStaleStorageKey(storage: Storage, key: string): boolean {
  try {
    storage.removeItem(key);
    return storage.getItem(key) === null;
  } catch {
    return false;
  }
}

export function writeStoredPortfolioAccount(
  preference: StoredPortfolioAccountPreference,
  storage: Storage | null = getPortfolioPreferencesStorage(),
  options: { expectedRaw?: string | null } = {},
): PortfolioPreferenceWriteResult {
  if (!storage) {
    return { ok: false, skipped: false, clearedStale: false };
  }

  if ('expectedRaw' in options) {
    try {
      const currentRaw = storage.getItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY);
      if (currentRaw !== options.expectedRaw) {
        return { ok: true, skipped: true, clearedStale: false };
      }
    } catch {
      return { ok: false, skipped: false, clearedStale: false };
    }
  }

  try {
    storage.setItem(
      PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY,
      serializeStoredPortfolioAccount(preference),
    );
    return { ok: true, skipped: false, clearedStale: false };
  } catch {
    // Evict any stale selection so a previously saved single account cannot
    // silently revive on the next mount when storage quota rejects writes.
    const clearedStale = evictStaleStorageKey(storage, PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY);
    return { ok: false, skipped: false, clearedStale };
  }
}

export function writeStoredPortfolioCostMethod(
  costMethod: PortfolioCostMethod,
  storage: Storage | null = getPortfolioPreferencesStorage(),
): PortfolioPreferenceWriteResult {
  if (!storage) {
    return { ok: false, skipped: false, clearedStale: false };
  }
  try {
    storage.setItem(PORTFOLIO_COST_METHOD_STORAGE_KEY, costMethod);
    return { ok: true, skipped: false, clearedStale: false };
  } catch {
    const clearedStale = evictStaleStorageKey(storage, PORTFOLIO_COST_METHOD_STORAGE_KEY);
    return { ok: false, skipped: false, clearedStale };
  }
}

export function hasDesktopPortfolioPreferencesBridge(): boolean {
  const runtime = getDesktopRuntimeApi();
  return Boolean(
    runtime
    && typeof runtime.getPortfolioPreferences === 'function'
    && typeof runtime.setPortfolioPreferences === 'function',
  );
}

export async function readDesktopPortfolioPreferences(): Promise<DesktopPortfolioPreferences | null> {
  const runtime = getDesktopRuntimeApi();
  if (!runtime || typeof runtime.getPortfolioPreferences !== 'function') {
    return null;
  }
  try {
    const raw = await runtime.getPortfolioPreferences();
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
      return { selectedAccount: null, costMethod: null };
    }
    const record = raw as Record<string, unknown>;
    return {
      selectedAccount: parseStoredPortfolioAccountObject(record.selectedAccount),
      costMethod: record.costMethod === 'avg' || record.costMethod === 'fifo'
        ? record.costMethod
        : null,
    };
  } catch {
    return null;
  }
}

export async function writeDesktopPortfolioPreferences(payload: {
  selectedAccount?: StoredPortfolioAccountPreference;
  expectedSelectedAccount?: StoredPortfolioAccountPreference | null;
  costMethod?: PortfolioCostMethod;
}): Promise<boolean> {
  const runtime = getDesktopRuntimeApi();
  if (!runtime || typeof runtime.setPortfolioPreferences !== 'function') {
    return false;
  }
  try {
    const result = await runtime.setPortfolioPreferences(payload);
    if (result && typeof result === 'object' && 'ok' in result) {
      return Boolean(result.ok);
    }
    return result !== false;
  } catch {
    return false;
  }
}
