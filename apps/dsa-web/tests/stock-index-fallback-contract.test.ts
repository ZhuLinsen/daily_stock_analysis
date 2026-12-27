// @vitest-environment node

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import {
  FALLBACK_REGISTERED_INDICES,
  FALLBACK_UNAMBIGUOUS_BARE_JPKR_CODES,
  resolveUnambiguousBareJpKrStockCode,
  type RegisteredStockCodeLookupItem,
} from '../src/utils/stockCode';

type RawIndexTuple = [
  string,
  string,
  string,
  string,
  string,
  string[],
  string,
  string,
  boolean,
  number,
];

describe('stocks.index.json fallback snapshot contract', () => {
  it('keeps FALLBACK_REGISTERED_INDICES and FALLBACK_UNAMBIGUOUS_BARE_JPKR_CODES in exact sync with public/stocks.index.json', () => {
    const rawJson = readFileSync(resolve(__dirname, '..', 'public', 'stocks.index.json'), 'utf8');
    const rawTuples = JSON.parse(rawJson) as RawIndexTuple[];

    const unpackedItems: RegisteredStockCodeLookupItem[] = rawTuples.map((tuple) => ({
      canonicalCode: tuple[0],
      displayCode: tuple[1],
      aliases: tuple[5],
      market: tuple[6],
      assetType: tuple[7],
      active: tuple[8],
    }));

    const expectedIndices = unpackedItems
      .filter((item) => item.active !== false && item.assetType === 'index')
      .map((item) => ({
        canonicalCode: item.canonicalCode,
        displayCode: item.displayCode,
        aliases: item.aliases ?? [],
        assetType: 'index',
      }));

    expect(FALLBACK_REGISTERED_INDICES).toEqual(expectedIndices);

    const candidateBareBases = new Set<string>();
    for (const item of unpackedItems) {
      if (item.active === false || item.assetType === 'index') continue;
      const market = (item.market ?? '').toLowerCase();
      if (market !== 'jp' && market !== 'kr') continue;
      const dotIdx = item.canonicalCode.lastIndexOf('.');
      if (dotIdx > 0) {
        const base = item.canonicalCode.slice(0, dotIdx).toUpperCase();
        if (/^\d+$/.test(base)) {
          candidateBareBases.add(base);
        }
      }
    }

    const expectedBareJpKrMap: Record<string, string> = {};
    for (const base of Array.from(candidateBareBases).sort()) {
      const resolved = resolveUnambiguousBareJpKrStockCode(unpackedItems, base);
      if (resolved) {
        expectedBareJpKrMap[base] = resolved;
      }
    }

    expect(FALLBACK_UNAMBIGUOUS_BARE_JPKR_CODES).toEqual(expectedBareJpKrMap);
  });
});
