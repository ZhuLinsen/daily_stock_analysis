import type { PortfolioCostMethod } from '../types/portfolio';

export const PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY = 'dsa.portfolio.selectedAccount';
export const PORTFOLIO_COST_METHOD_STORAGE_KEY = 'dsa.portfolio.costMethod';

export type PortfolioAccountSelection = 'all' | number;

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

export function normalizeStoredPortfolioAccount(value?: string | null): PortfolioAccountSelection {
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

export function readStoredPortfolioAccount(
  storage: Storage | null = getPortfolioPreferencesStorage(),
): PortfolioAccountSelection {
  if (!storage) {
    return 'all';
  }
  try {
    return normalizeStoredPortfolioAccount(storage.getItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY));
  } catch {
    return 'all';
  }
}

export function writeStoredPortfolioAccount(
  selection: PortfolioAccountSelection,
  storage: Storage | null = getPortfolioPreferencesStorage(),
): void {
  if (!storage) {
    return;
  }
  try {
    storage.setItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY, String(selection));
  } catch {
    // Ignore storage failures (e.g. private mode or quota exceeded); in-memory selection still updates.
  }
}

export function readStoredPortfolioCostMethod(
  storage: Storage | null = getPortfolioPreferencesStorage(),
): PortfolioCostMethod {
  if (!storage) {
    return 'fifo';
  }
  try {
    return normalizeStoredPortfolioCostMethod(storage.getItem(PORTFOLIO_COST_METHOD_STORAGE_KEY));
  } catch {
    return 'fifo';
  }
}

export function writeStoredPortfolioCostMethod(
  costMethod: PortfolioCostMethod,
  storage: Storage | null = getPortfolioPreferencesStorage(),
): void {
  if (!storage) {
    return;
  }
  try {
    storage.setItem(PORTFOLIO_COST_METHOD_STORAGE_KEY, costMethod);
  } catch {
    // Ignore storage failures; in-memory selection still updates.
  }
}
