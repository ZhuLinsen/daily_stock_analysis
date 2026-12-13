import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import {
  PORTFOLIO_COST_METHOD_STORAGE_KEY,
  PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY,
  normalizeStoredPortfolioAccount,
  normalizeStoredPortfolioCostMethod,
  readStoredPortfolioAccount,
  readStoredPortfolioCostMethod,
  writeStoredPortfolioAccount,
  writeStoredPortfolioCostMethod,
} from '../portfolioPreferences';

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

  it('normalizes valid account selections and rejects malformed or unsafe values', () => {
    expect(normalizeStoredPortfolioAccount('all')).toBe('all');
    expect(normalizeStoredPortfolioAccount('1')).toBe(1);
    expect(normalizeStoredPortfolioAccount('42')).toBe(42);

    expect(normalizeStoredPortfolioAccount(null)).toBe('all');
    expect(normalizeStoredPortfolioAccount(undefined)).toBe('all');
    expect(normalizeStoredPortfolioAccount('')).toBe('all');
    expect(normalizeStoredPortfolioAccount('0')).toBe('all');
    expect(normalizeStoredPortfolioAccount('-3')).toBe('all');
    expect(normalizeStoredPortfolioAccount('01')).toBe('all');
    expect(normalizeStoredPortfolioAccount('1.5')).toBe('all');
    expect(normalizeStoredPortfolioAccount(' 2 ')).toBe('all');
    expect(normalizeStoredPortfolioAccount('NaN')).toBe('all');
    expect(normalizeStoredPortfolioAccount('abc')).toBe('all');
    expect(normalizeStoredPortfolioAccount('9007199254740992')).toBe('all');
  });

  it('normalizes valid cost methods and falls back to fifo', () => {
    expect(normalizeStoredPortfolioCostMethod('fifo')).toBe('fifo');
    expect(normalizeStoredPortfolioCostMethod('avg')).toBe('avg');
    expect(normalizeStoredPortfolioCostMethod('lifo')).toBe('fifo');
    expect(normalizeStoredPortfolioCostMethod('')).toBe('fifo');
    expect(normalizeStoredPortfolioCostMethod(null)).toBe('fifo');
  });

  it('reads and writes account and cost method in localStorage', () => {
    writeStoredPortfolioAccount(7);
    writeStoredPortfolioCostMethod('avg');

    expect(window.localStorage.getItem(PORTFOLIO_SELECTED_ACCOUNT_STORAGE_KEY)).toBe('7');
    expect(window.localStorage.getItem(PORTFOLIO_COST_METHOD_STORAGE_KEY)).toBe('avg');
    expect(readStoredPortfolioAccount()).toBe(7);
    expect(readStoredPortfolioCostMethod()).toBe('avg');

    writeStoredPortfolioAccount('all');
    expect(readStoredPortfolioAccount()).toBe('all');
  });

  it('falls back safely when the localStorage accessor or methods throw', () => {
    Object.defineProperty(window, 'localStorage', {
      configurable: true,
      get() {
        throw new Error('storage disabled');
      },
    });

    expect(readStoredPortfolioAccount()).toBe('all');
    expect(readStoredPortfolioCostMethod()).toBe('fifo');
    expect(() => writeStoredPortfolioAccount(5)).not.toThrow();
    expect(() => writeStoredPortfolioCostMethod('avg')).not.toThrow();

    const throwingStorage = {
      length: 0,
      clear: () => undefined,
      key: () => null,
      removeItem: () => undefined,
      getItem: () => {
        throw new Error('read blocked');
      },
      setItem: () => {
        throw new Error('quota exceeded');
      },
    } as Storage;

    expect(readStoredPortfolioAccount(throwingStorage)).toBe('all');
    expect(readStoredPortfolioCostMethod(throwingStorage)).toBe('fifo');
    expect(() => writeStoredPortfolioAccount(5, throwingStorage)).not.toThrow();
    expect(() => writeStoredPortfolioCostMethod('avg', throwingStorage)).not.toThrow();
  });
});
