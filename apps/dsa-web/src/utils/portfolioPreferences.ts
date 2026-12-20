import { getDesktopRuntimeApi, type DesktopRuntimeApi } from '../desktop/runtime';
import type { PortfolioAccountItem, PortfolioCostMethod } from '../types/portfolio';

export const PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY = 'dsa.portfolio.selectedAccount';
export const PORTFOLIO_COST_METHOD_STORAGE_KEY = 'dsa.portfolio.costMethod';
export const PORTFOLIO_RETIRED_ACCOUNT_STORAGE_KEY = 'dsa.portfolio.retiredAccount';
export const PORTFOLIO_ADVANCED_ACCOUNT_STORAGE_KEY = 'dsa.portfolio.advancedAccount';

export type PortfolioAccountSelection = 'all' | number;

export type StoredPortfolioAccountFingerprint = {
  accountId: number;
  name: string;
  broker: string | null;
  market: string;
  baseCurrency: string;
  createdAt: string;
  ledgerScope: string;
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
  writeFailed?: boolean;
  clearedStale?: boolean;
};

export type DesktopPortfolioPreferenceWriteListener = (result: PortfolioPreferenceWriteResult) => void;

type DesktopSessionFallback = {
  runtime: DesktopRuntimeApi;
  selectedAccount?: StoredPortfolioAccountPreference;
  costMethod?: PortfolioCostMethod;
  clearedStale: boolean;
};

type StoredAdvancedAccountEntry = {
  baseRaw: string;
  fingerprint: StoredPortfolioAccountFingerprint;
};

const POSITIVE_INTEGER_PATTERN = /^[1-9]\d*$/;
const MAX_RETIRED_ACCOUNT_TOKENS = 16;

let desktopSessionFallback: DesktopSessionFallback | null = null;
let desktopQueueByRuntime = new WeakMap<DesktopRuntimeApi, Promise<unknown>>();
const desktopWriteListeners = new Set<DesktopPortfolioPreferenceWriteListener>();

export function resetDesktopPortfolioPreferencesSessionState(): void {
  desktopSessionFallback = null;
  desktopQueueByRuntime = new WeakMap<DesktopRuntimeApi, Promise<unknown>>();
  desktopWriteListeners.clear();
}

export function subscribeDesktopPortfolioPreferenceWriteOutcome(
  listener: DesktopPortfolioPreferenceWriteListener,
): () => void {
  desktopWriteListeners.add(listener);
  return () => {
    desktopWriteListeners.delete(listener);
  };
}

function enqueueDesktopOperation<T>(
  runtime: DesktopRuntimeApi,
  operation: () => Promise<T>,
): Promise<T> {
  const previous = desktopQueueByRuntime.get(runtime) ?? Promise.resolve();
  const next = previous.then(operation, operation);
  desktopQueueByRuntime.set(
    runtime,
    next.then(() => undefined, () => undefined),
  );
  return next;
}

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
  const ledgerScope = typeof account.ledgerScope === 'string' ? account.ledgerScope.trim() : '';
  const broker = typeof account.broker === 'string' ? (account.broker.trim() || null) : null;
  if (!name || !market || !baseCurrency || !createdAt || !ledgerScope) {
    return null;
  }
  return {
    accountId: account.id,
    name,
    broker,
    market,
    baseCurrency,
    createdAt,
    ledgerScope,
  };
}

function isSameAccountStaticIdentity(
  left: StoredPortfolioAccountFingerprint,
  right: StoredPortfolioAccountFingerprint,
): boolean {
  return (
    left.accountId === right.accountId
    && left.name === right.name
    && left.broker === right.broker
    && left.market === right.market
    && left.baseCurrency === right.baseCurrency
    && left.createdAt === right.createdAt
  );
}

export function matchesPortfolioAccountFingerprint(
  account: PortfolioAccountItem,
  saved: StoredPortfolioAccountFingerprint,
): boolean {
  if (!saved.createdAt || !saved.ledgerScope) {
    return false;
  }
  const current = buildPortfolioAccountFingerprint(account);
  if (!current) {
    return false;
  }
  const scopeMatches = current.ledgerScope === saved.ledgerScope
    || (
      Array.isArray(account.previousLedgerScopes)
      && account.previousLedgerScopes.some(
        (item) => typeof item === 'string' && item.trim() === saved.ledgerScope,
      )
    );
  return isSameAccountStaticIdentity(current, saved) && scopeMatches;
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
  const ledgerScope = typeof record.ledgerScope === 'string' ? record.ledgerScope.trim() : '';
  const broker = typeof record.broker === 'string'
    ? (record.broker.trim() || null)
    : record.broker === null || record.broker === undefined
      ? null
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

function readRetiredAccountTokens(storage: Storage): string[] {
  try {
    const raw = storage.getItem(PORTFOLIO_RETIRED_ACCOUNT_STORAGE_KEY);
    if (!raw) {
      return [];
    }
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      return parsed.filter((item): item is string => typeof item === 'string' && item.length > 0 && item !== 'all');
    }
    if (typeof parsed === 'string' && parsed.length > 0 && parsed !== 'all') {
      return [parsed];
    }
  } catch {
    // Ignore malformed sidecar state.
  }
  return [];
}

function readAdvancedAccountEntry(storage: Storage): StoredAdvancedAccountEntry | null {
  try {
    const raw = storage.getItem(PORTFOLIO_ADVANCED_ACCOUNT_STORAGE_KEY);
    if (!raw) {
      return null;
    }
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return null;
    }
    const record = parsed as Record<string, unknown>;
    const baseRaw = typeof record.baseRaw === 'string' ? record.baseRaw : '';
    const fingerprint = parseStoredPortfolioAccountObject(record.fingerprint);
    if (!baseRaw || baseRaw === 'all' || !fingerprint || fingerprint === 'all') {
      return null;
    }
    return { baseRaw, fingerprint };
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
    return resolveAccountSnapshot(storage, storage.getItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY));
  } catch {
    return { raw: null, value: null };
  }
}

function resolveAccountSnapshot(storage: Storage, raw: string | null): StoredPortfolioAccountSnapshot {
  if (!raw) {
    return { raw: null, value: null };
  }
  if (raw === 'all') {
    return { raw: 'all', value: 'all' };
  }
  const retiredTokens = readRetiredAccountTokens(storage);
  if (retiredTokens.includes(raw)) {
    return { raw: 'all', value: 'all' };
  }
  const baseValue = parseStoredPortfolioAccountRaw(raw);
  if (!baseValue || baseValue === 'all') {
    return { raw, value: baseValue };
  }
  const advanced = readAdvancedAccountEntry(storage);
  if (
    advanced
    && advanced.baseRaw === raw
    && isSameAccountStaticIdentity(advanced.fingerprint, baseValue)
  ) {
    const advancedRaw = serializeStoredPortfolioAccount(advanced.fingerprint);
    if (retiredTokens.includes(advancedRaw)) {
      return { raw: 'all', value: 'all' };
    }
    return { raw: advancedRaw, value: advanced.fingerprint };
  }
  return { raw, value: baseValue };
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

function matchesExpectedAccountPreference(
  current: StoredPortfolioAccountPreference | null,
  expected: StoredPortfolioAccountPreference | null,
  expectedLedgerScopes?: string[],
): boolean {
  if (JSON.stringify(current) === JSON.stringify(expected)) {
    return true;
  }
  if (
    !current
    || current === 'all'
    || !expected
    || expected === 'all'
    || !Array.isArray(expectedLedgerScopes)
  ) {
    return false;
  }
  const allowedScopes = new Set(
    expectedLedgerScopes
      .filter((item): item is string => typeof item === 'string' && Boolean(item.trim()))
      .map((item) => item.trim()),
  );
  allowedScopes.add(expected.ledgerScope);
  return isSameAccountStaticIdentity(current, expected) && allowedScopes.has(current.ledgerScope);
}

export function writeStoredPortfolioAccount(
  preference: StoredPortfolioAccountPreference,
  storage: Storage | null = getPortfolioPreferencesStorage(),
  options: {
    expectedRaw?: string | null;
    expectedAccount?: StoredPortfolioAccountFingerprint | null;
    expectedLedgerScopes?: string[];
  } = {},
): PortfolioPreferenceWriteResult {
  if (!storage) {
    return { ok: false, skipped: false, clearedStale: false };
  }

  const hasConditionalGuard = 'expectedRaw' in options || 'expectedAccount' in options;
  if (hasConditionalGuard) {
    // Web Storage has no cross-process lock between getItem and setItem (HTML Standard).
    // Conditional fallbacks and scope advances NEVER overwrite PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY;
    // they write only to disjoint sidecar keys keyed to the exact retired/base raw token so a
    // concurrent explicit selection written to PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY in another
    // window/process can never be clobbered.
    let rawSelected: string | null;
    let currentSnapshot: StoredPortfolioAccountSnapshot;
    try {
      // A second primary-key read could pick up another tab's new selection and retire both.
      rawSelected = storage.getItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY);
      currentSnapshot = resolveAccountSnapshot(storage, rawSelected);
    } catch {
      return { ok: false, skipped: false, clearedStale: false };
    }

    const expectedRawMatches = (
      'expectedRaw' in options
      && options.expectedRaw !== undefined
      && currentSnapshot.raw === options.expectedRaw
    );
    const expectedAccountMatches = Boolean(
      options.expectedAccount
      && matchesExpectedAccountPreference(
        currentSnapshot.value,
        options.expectedAccount,
        options.expectedLedgerScopes,
      ),
    );

    if (!expectedRawMatches && !expectedAccountMatches) {
      return { ok: true, skipped: true, clearedStale: false };
    }

    if (preference === 'all') {
      const tokensToRetire = [...new Set([rawSelected, currentSnapshot.raw])]
        .filter((token): token is string => typeof token === 'string' && token.length > 0 && token !== 'all');
      if (tokensToRetire.length === 0) {
        return { ok: true, skipped: false, clearedStale: false };
      }
      try {
        const existing = readRetiredAccountTokens(storage);
        const merged = [...existing.filter((item) => !tokensToRetire.includes(item)), ...tokensToRetire]
          .slice(-MAX_RETIRED_ACCOUNT_TOKENS);
        storage.setItem(PORTFOLIO_RETIRED_ACCOUNT_STORAGE_KEY, JSON.stringify(merged));
        return { ok: true, skipped: false, clearedStale: false };
      } catch {
        return { ok: false, skipped: false, clearedStale: false };
      }
    }

    if (!rawSelected || rawSelected === 'all') {
      return { ok: true, skipped: true, clearedStale: false };
    }
    try {
      const entry: StoredAdvancedAccountEntry = {
        baseRaw: rawSelected,
        fingerprint: preference,
      };
      storage.setItem(PORTFOLIO_ADVANCED_ACCOUNT_STORAGE_KEY, JSON.stringify(entry));
      return { ok: true, skipped: false, clearedStale: false };
    } catch {
      return { ok: false, skipped: false, clearedStale: false };
    }
  }

  const serialized = serializeStoredPortfolioAccount(preference);
  try {
    storage.setItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY, serialized);
    if (serialized !== 'all') {
      const retired = readRetiredAccountTokens(storage);
      if (retired.includes(serialized)) {
        const filtered = retired.filter((item) => item !== serialized);
        if (filtered.length === 0) {
          storage.removeItem(PORTFOLIO_RETIRED_ACCOUNT_STORAGE_KEY);
        } else {
          storage.setItem(PORTFOLIO_RETIRED_ACCOUNT_STORAGE_KEY, JSON.stringify(filtered));
        }
      }
      const advanced = readAdvancedAccountEntry(storage);
      if (advanced && advanced.baseRaw === serialized && serializeStoredPortfolioAccount(advanced.fingerprint) !== serialized) {
        storage.removeItem(PORTFOLIO_ADVANCED_ACCOUNT_STORAGE_KEY);
      }
    }
    return { ok: true, skipped: false, clearedStale: false };
  } catch {
    // Evict any stale selection so a previously saved single account cannot
    // silently revive on the next mount when storage quota rejects writes.
    const clearedStale = evictStaleStorageKey(storage, PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY);
    try {
      storage.removeItem(PORTFOLIO_RETIRED_ACCOUNT_STORAGE_KEY);
      storage.removeItem(PORTFOLIO_ADVANCED_ACCOUNT_STORAGE_KEY);
    } catch {
      // Best-effort cleanup of sidecar keys.
    }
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
  const getPortfolioPreferences = runtime?.getPortfolioPreferences;
  if (!runtime || typeof getPortfolioPreferences !== 'function') {
    return null;
  }

  // Serialize reads behind queued writes on the same runtime so remounting
  // /portfolio while preference writes are still in flight never reads pre-queue stale values.
  return enqueueDesktopOperation(runtime, async () => {
    let base: DesktopPortfolioPreferences = {
      selectedAccount: null,
      costMethod: null,
      writeFailed: false,
      clearedStale: false,
    };
    try {
      const raw = await getPortfolioPreferences.call(runtime);
      if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
        const record = raw as Record<string, unknown>;
        base = {
          selectedAccount: parseStoredPortfolioAccountObject(record.selectedAccount),
          costMethod: record.costMethod === 'avg' || record.costMethod === 'fifo'
            ? record.costMethod
            : null,
          writeFailed: record.writeFailed === true,
          clearedStale: record.clearedStale === true,
        };
      }
    } catch {
      if (!desktopSessionFallback || desktopSessionFallback.runtime !== runtime) {
        return null;
      }
    }

    if (desktopSessionFallback && desktopSessionFallback.runtime === runtime) {
      return {
        selectedAccount: desktopSessionFallback.selectedAccount !== undefined
          ? desktopSessionFallback.selectedAccount
          : base.selectedAccount,
        costMethod: desktopSessionFallback.costMethod !== undefined
          ? desktopSessionFallback.costMethod
          : base.costMethod,
        writeFailed: true,
        clearedStale: desktopSessionFallback.clearedStale,
      };
    }
    return base;
  });
}

export async function writeDesktopPortfolioPreferences(
  payload: {
    selectedAccount?: StoredPortfolioAccountPreference;
    expectedSelectedAccount?: StoredPortfolioAccountPreference | null;
    expectedLedgerScopes?: string[];
    costMethod?: PortfolioCostMethod;
  },
  options: { silentOutcome?: boolean } = {},
): Promise<PortfolioPreferenceWriteResult> {
  const runtime = getDesktopRuntimeApi();
  const setPortfolioPreferences = runtime?.setPortfolioPreferences;
  if (!runtime || typeof setPortfolioPreferences !== 'function') {
    return { ok: false, skipped: false, clearedStale: false };
  }

  const notifyOutcome = (outcome: PortfolioPreferenceWriteResult) => {
    if (options.silentOutcome || outcome.skipped) {
      return;
    }
    desktopWriteListeners.forEach((listener) => {
      try {
        listener(outcome);
      } catch {
        // Ignore listener errors.
      }
    });
  };

  const execute = async (): Promise<PortfolioPreferenceWriteResult> => {
    const activeFallback = desktopSessionFallback && desktopSessionFallback.runtime === runtime
      ? desktopSessionFallback
      : null;

    const hasCasAccountGuard = 'expectedSelectedAccount' in payload;
    if (
      hasCasAccountGuard
      && activeFallback
      && activeFallback.selectedAccount !== undefined
      && !matchesExpectedAccountPreference(
        activeFallback.selectedAccount,
        payload.expectedSelectedAccount ?? null,
        payload.expectedLedgerScopes,
      )
    ) {
      return { ok: true, skipped: true, clearedStale: false };
    }

    const effectivePayload: Record<string, unknown> = { ...payload };
    if (activeFallback) {
      if (
        !hasCasAccountGuard
        && !('selectedAccount' in payload)
        && activeFallback.selectedAccount !== undefined
      ) {
        effectivePayload.selectedAccount = activeFallback.selectedAccount;
      }
      if (!('costMethod' in payload) && activeFallback.costMethod !== undefined) {
        effectivePayload.costMethod = activeFallback.costMethod;
      }
    }

    try {
      const result = await setPortfolioPreferences.call(runtime, effectivePayload);
      const ok = result && typeof result === 'object' && 'ok' in result
        ? Boolean(result.ok)
        : result !== false;
      const skipped = Boolean(result && typeof result === 'object' && 'skipped' in result && result.skipped);
      const clearedStale = Boolean(
        result && typeof result === 'object' && 'clearedStale' in result && result.clearedStale,
      );

      if (ok && !skipped) {
        if (activeFallback) {
          const remainingAccount = 'selectedAccount' in effectivePayload
            ? undefined
            : activeFallback.selectedAccount;
          const remainingCost = 'costMethod' in effectivePayload
            ? undefined
            : activeFallback.costMethod;
          if (remainingAccount === undefined && remainingCost === undefined) {
            desktopSessionFallback = null;
          } else {
            desktopSessionFallback = {
              runtime,
              selectedAccount: remainingAccount,
              costMethod: remainingCost,
              clearedStale: activeFallback.clearedStale,
            };
          }
        }
      } else if (!ok) {
        desktopSessionFallback = {
          runtime,
          selectedAccount: 'selectedAccount' in effectivePayload
            ? (effectivePayload.selectedAccount as StoredPortfolioAccountPreference)
            : activeFallback?.selectedAccount,
          costMethod: 'costMethod' in effectivePayload
            ? (effectivePayload.costMethod as PortfolioCostMethod)
            : activeFallback?.costMethod,
          clearedStale,
        };
      }
      const outcome = { ok, skipped, clearedStale };
      notifyOutcome(outcome);
      return outcome;
    } catch {
      desktopSessionFallback = {
        runtime,
        selectedAccount: 'selectedAccount' in effectivePayload
          ? (effectivePayload.selectedAccount as StoredPortfolioAccountPreference)
          : activeFallback?.selectedAccount,
        costMethod: 'costMethod' in effectivePayload
          ? (effectivePayload.costMethod as PortfolioCostMethod)
          : activeFallback?.costMethod,
        clearedStale: false,
      };
      const outcome = { ok: false, skipped: false, clearedStale: false };
      notifyOutcome(outcome);
      return outcome;
    }
  };

  return enqueueDesktopOperation(runtime, execute);
}
