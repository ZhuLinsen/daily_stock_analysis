/**
 * Normalize stock code by stripping exchange prefixes/suffixes.
 *
 * Mirrors the behavior of data_provider.base.normalize_stock_code in the backend.
 *
 *   600519      → 600519     SH600519    → 600519
 *   600519.SH   → 600519     SH.600519   → 600519
 *   SZ000001    → 000001     000001.SZ   → 000001
 *   BJ920748    → 920748     920748.BJ   → 920748
 *   HK00700     → HK00700    00700       → HK00700
 *   00700.HK    → HK00700    HK.00700    → HK00700
 *   hk1810      → HK01810    1810.HK     → HK01810
 *   7203.T      → 7203.T     005930.KS   → 005930.KS
 *   AAPL        → AAPL       AAPL.US     → AAPL
 */
const US_INDEX_CANONICAL_MAP: Readonly<Record<string, string>> = {
  SPX: '^GSPC',
  '^GSPC': '^GSPC',
  GSPC: '^GSPC',
  DJI: '^DJI',
  '^DJI': '^DJI',
  DJIA: '^DJI',
  IXIC: '^IXIC',
  '^IXIC': '^IXIC',
  NASDAQ: '^IXIC',
  NDX: '^NDX',
  '^NDX': '^NDX',
  VIX: '^VIX',
  '^VIX': '^VIX',
  RUT: '^RUT',
  '^RUT': '^RUT',
};

export function normalizeStockCode(stockCode: string): string {
  const code = stockCode.trim();
  const upper = code.toUpperCase();

  // Normalize HK and dotted HK. prefix to a canonical 5-digit form (e.g. hk1810 / HK.01810 → HK01810)
  if (upper.startsWith('HK')) {
    const candidate = upper.startsWith('HK.') ? upper.slice(3) : upper.slice(2);
    if (/^\d{1,5}$/.test(candidate)) {
      return `HK${candidate.padStart(5, '0')}`;
    }
  }

  // Pure 5-digit HK stock codes start with 0 or 2 (matching backend stock_list_parser
  // _classify_bare_code so bare 80700 / 99999 never collide with HK80700 / HK99999).
  if (/^[02]\d{4}$/.test(upper)) {
    return `HK${upper}`;
  }

  // Strip SH/SZ/SS prefix (e.g. SH600519 → 600519, SS600519 → 600519)
  if (
    (upper.startsWith('SH') || upper.startsWith('SZ') || upper.startsWith('SS')) &&
    !upper.startsWith('SH.') &&
    !upper.startsWith('SZ.') &&
    !upper.startsWith('SS.')
  ) {
    const candidate = code.slice(2);
    if (/^\d{5,6}$/.test(candidate)) {
      return candidate;
    }
  }

  // Strip dotted SH/SZ/SS prefix (e.g. SH.600519 → 600519, SS.600519 → 600519)
  if (upper.startsWith('SH.') || upper.startsWith('SZ.') || upper.startsWith('SS.')) {
    const candidate = code.slice(3);
    if (/^\d{5,6}$/.test(candidate)) {
      return candidate;
    }
  }

  // Strip BJ prefix (e.g. BJ920748 → 920748)
  if (upper.startsWith('BJ') && !upper.startsWith('BJ.')) {
    const candidate = code.slice(2);
    if (/^\d{6}$/.test(candidate)) {
      return candidate;
    }
  }

  // Strip dotted BJ prefix (e.g. BJ.920748 → 920748)
  if (upper.startsWith('BJ.')) {
    const candidate = code.slice(3);
    if (/^\d{6}$/.test(candidate)) {
      return candidate;
    }
  }

  // Strip .SH/.SZ/.BJ suffix and .HK suffix with HK-prefix canonicalization
  if (code.includes('.')) {
    const dotIndex = code.lastIndexOf('.');
    const base = code.slice(0, dotIndex);
    const suffix = code.slice(dotIndex + 1).toUpperCase();

    // JP/KR Yahoo suffix-only codes are canonical as uppercase suffix forms.
    if (suffix === 'T' && /^\d{4,5}$/.test(base)) {
      return `${base}.${suffix}`;
    }
    if ((suffix === 'KS' || suffix === 'KQ') && /^\d{6}$/.test(base)) {
      return `${base}.${suffix}`;
    }
    // TW Yahoo suffix-only codes (TWSE `.TW` / TPEx `.TWO`), base 4-6 digits.
    if ((suffix === 'TW' || suffix === 'TWO') && /^\d{4,6}$/.test(base)) {
      return `${base}.${suffix}`;
    }

    // 00700.HK → HK00700
    if (suffix === 'HK' && /^\d{1,5}$/.test(base)) {
      return `HK${base.padStart(5, '0')}`;
    }

    // AAPL.US / aapl.us → AAPL (do not fold US index tickers via .US)
    if (suffix === 'US' && /^[A-Za-z]{1,5}$/.test(base) && !US_INDEX_CANONICAL_MAP[base.toUpperCase()]) {
      return base.toUpperCase();
    }

    // 600519.SH → 600519
    if ((suffix === 'SH' || suffix === 'SS' || suffix === 'SZ' || suffix === 'BJ') && /^\d+$/.test(base)) {
      return base;
    }
  }

  return code;
}

const NON_HK_FOUR_DIGIT_BASE_CODES: ReadonlySet<string> = new Set([
  '2914', '3382', '4063', '4452', '4502', '4568', '6098', '6367', '6501', '6758',
  '6861', '6902', '6954', '7203', '7267', '7741', '7974', '8001', '8031', '8035',
  '8058', '8306', '8316', '8411', '8766', '9432', '9433', '9434', '9983', '9984',
]);

function stockCodeMatchKey(stockCode: string): string {
  const trimmed = stockCode.trim();
  const trimmedUpper = trimmed.toUpperCase();
  const usIndexCanonical = US_INDEX_CANONICAL_MAP[trimmedUpper];
  if (usIndexCanonical) {
    return usIndexCanonical;
  }
  if (
    trimmed.length > 2 &&
    trimmed.slice(0, 2).toLowerCase() === 'us' &&
    trimmed.slice(0, 2) !== 'US' &&
    /^[A-Z]{1,5}(?:[.-][A-Z])?(?:\.US)?$/.test(trimmed.slice(2))
  ) {
    const usRest = trimmed.slice(2);
    const withoutUs = /^[A-Z]{1,5}\.US$/.test(usRest) ? usRest.slice(0, -3) : usRest;
    return /^[A-Z]{1,5}-[A-Z]$/.test(withoutUs) ? withoutUs.replace('-', '.') : withoutUs;
  }
  if (/^\d{4}$/.test(trimmedUpper) && !NON_HK_FOUR_DIGIT_BASE_CODES.has(trimmedUpper)) {
    return `HK0${trimmedUpper}`;
  }
  const key = normalizeStockCode(stockCode).toUpperCase();
  return /^[A-Z]{1,5}-[A-Z]$/.test(key) ? key.replace('-', '.') : key;
}

export function areStockCodesEquivalent(left: string, right: string): boolean {
  if (!left.trim() || !right.trim()) return false;
  return stockCodeMatchKey(left) === stockCodeMatchKey(right);
}

export function findMatchingStockCode(
  codes: string[],
  stockCode: string,
  getCodeKey: (code: string) => string = stockCodeMatchKey,
): string | undefined {
  if (!stockCode.trim()) return undefined;
  const targetKey = getCodeKey(stockCode);
  return codes.find((code) => code.trim() && getCodeKey(code) === targetKey);
}

export function includesStockCode(
  codes: string[],
  stockCode: string,
  getCodeKey?: (code: string) => string,
): boolean {
  return findMatchingStockCode(codes, stockCode, getCodeKey) !== undefined;
}

// ============ Asset-aware identity key (PR #2312) ============
//
// Dashboard grouping must not fold a registered index (`sh000016`) with the
// same-code bare stock (`000016`). The backend now exposes an optional
// `asset_type` on tasks / history items / stock-bar rows and reports; the Web
// trusts that field first and only falls back to the loaded stock index
// registry for raw watchlist strings that carry no type. `normalizeStockCode`
// is deliberately NOT changed and is NOT applied to index identities — it
// would strip the `sh`/`sz`/`csi` prefix and re-fold the index with its stock.

export type AssetAwareAssetType = 'stock' | 'index';

export interface RegisteredIndexIdentity {
  canonicalCode: string;
  displayCode: string;
  aliases?: string[];
  assetType?: string;
}

/**
 * Fold an already-identified index code into its lowercase identity namespace.
 *
 * The backend guarantees that any API/task/report code tagged ``assetType=index``
 * is already the parser canonical (``sh000016`` / ``csi930955``) — including
 * legacy uppercase persisted forms (``SH000016`` / ``CSI930955``, folded by
 * case). The frontend therefore only case-folds; it must NEVER derive a
 * canonical from prefixes/suffixes, because registry aliases such as
 * ``000300.CSI`` and ``sz399300`` belong to ``sh000300`` and would be
 * fabricated into ``csi000300`` / ``sz399300`` by a regex guess. Only
 * ``resolveRegisteredIndexCanonical`` (exact registry hit) maps aliases, and
 * it is used solely for raw watchlist strings that carry no asset type.
 */
function foldIndexKey(code: string): string {
  // Locale-independent: `toLocaleLowerCase()` under the Turkish locale maps
  // `I` to dotless `ı`, which would break `CSI930955` -> `csi930955`. The
  // canonical namespace is plain ASCII, so `toLowerCase()` is always correct.
  const trimmed = code.trim();
  const usIndexCanonical = US_INDEX_CANONICAL_MAP[trimmed.toUpperCase()];
  if (usIndexCanonical) {
    return usIndexCanonical.toLowerCase();
  }
  return trimmed.toLowerCase();
}

/**
 * Asset-aware identity key shared by stock-bar, watchlist fallback, active
 * task, completed-refresh and batch-dedupe grouping.
 *
 * - `assetType === 'index'` -> case-folded canonical bucket (never runs stock
 *   normalization, so `sh000016` stays distinct from stock `000016`; never
 *   regex-derives a canonical from an alias form).
 * - otherwise (stock or unknown) -> existing stock normalization semantics.
 */
export function toAssetAwareCodeKey(
  code: string | null | undefined,
  assetType?: AssetAwareAssetType | null,
): string {
  const trimmed = (code ?? '').trim();
  if (!trimmed) return '';
  if (assetType === 'index') {
    return foldIndexKey(trimmed);
  }
  return stockCodeMatchKey(trimmed);
}

/**
 * Registry lookup for raw codes without an asset type. Legacy Shanghai .SS
 * suffixes use the same registered identity as .SH. Returns the matched index
 * canonical in lowercase or null.
 */
export function resolveRegisteredIndexCanonical(
  index: ReadonlyArray<RegisteredIndexIdentity>,
  code: string | null | undefined,
): string | null {
  const trimmed = (code ?? '').trim();
  if (!trimmed) return null;
  const folded = trimmed.toLowerCase();
  const keys = new Set([folded]);
  const dottedPrefixMatch = /^(sh|ss|sz)\.(\d{6})$/.exec(folded);
  const suffixMatch = /^(\d{6})\.(sh|ss|sz)$/.exec(folded);
  const mixedMatch = /^(sh|ss|sz)(\d{6})\.\1$/.exec(folded);
  if (dottedPrefixMatch) {
    const exch = dottedPrefixMatch[1] === 'ss' ? 'sh' : dottedPrefixMatch[1];
    const digits = dottedPrefixMatch[2];
    keys.add(`${exch}${digits}`);
    keys.add(`${digits}.${exch}`);
  } else if (suffixMatch) {
    const digits = suffixMatch[1];
    const exch = suffixMatch[2] === 'ss' ? 'sh' : suffixMatch[2];
    keys.add(`${exch}${digits}`);
    keys.add(`${digits}.${exch}`);
  } else if (mixedMatch) {
    const exch = mixedMatch[1] === 'ss' ? 'sh' : mixedMatch[1];
    const digits = mixedMatch[2];
    keys.add(`${exch}${digits}`);
    keys.add(`${digits}.${exch}`);
  }
  for (const item of index) {
    if (!item || item.assetType !== 'index') continue;
    const candidates = [item.canonicalCode, item.displayCode, ...(item.aliases ?? [])];
    for (const candidate of candidates) {
      if (candidate && keys.has(candidate.trim().toLowerCase())) {
        const canonical = (item.canonicalCode ?? '').trim();
        return canonical ? canonical.toLowerCase() : null;
      }
    }
  }
  return null;
}

/**
 * Asset-aware equivalence used by row selection / notice matching: an index
 * row never matches a same-code stock row, because each side carries its own
 * asset type.
 */
export function areAssetAwareCodesEquivalent(
  left: string | null | undefined,
  leftAssetType: AssetAwareAssetType | null | undefined,
  right: string | null | undefined,
  rightAssetType: AssetAwareAssetType | null | undefined,
): boolean {
  const leftKey = toAssetAwareCodeKey(left, leftAssetType);
  const rightKey = toAssetAwareCodeKey(right, rightAssetType);
  return Boolean(leftKey && rightKey && leftKey === rightKey);
}
