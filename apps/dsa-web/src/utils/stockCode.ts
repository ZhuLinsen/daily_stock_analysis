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

export interface RegisteredStockCodeLookupItem extends RegisteredIndexIdentity {
  market?: string;
  active?: boolean;
  nameZh?: string;
  nameEn?: string;
}

/**
 * Bundled fallback snapshot of registered index identities from
 * `public/stocks.index.json` (used when `/stocks.index.json` fails to load so
 * cross-exchange registered aliases like `SZ399300` -> `sh000300` still
 * resolve deterministically without fabricating unregistered canonicals).
 */
export const FALLBACK_REGISTERED_INDICES: ReadonlyArray<RegisteredIndexIdentity> = [
  { canonicalCode: 'csi930606', displayCode: '930606.CSI', aliases: [], assetType: 'index' },
  { canonicalCode: 'csi930955', displayCode: '930955.CSI', aliases: [], assetType: 'index' },
  { canonicalCode: 'csi931052', displayCode: '931052.CSI', aliases: [], assetType: 'index' },
  { canonicalCode: 'csi931446', displayCode: '931446.CSI', aliases: [], assetType: 'index' },
  { canonicalCode: 'csi931643', displayCode: '931643.CSI', aliases: [], assetType: 'index' },
  { canonicalCode: 'csi932365', displayCode: '932365.CSI', aliases: [], assetType: 'index' },
  { canonicalCode: 'csi932366', displayCode: '932366.CSI', aliases: [], assetType: 'index' },
  { canonicalCode: 'sh000001', displayCode: 'sh000001', aliases: ['000001.SH'], assetType: 'index' },
  { canonicalCode: 'sh000009', displayCode: 'sh000009', aliases: ['000009.SH'], assetType: 'index' },
  { canonicalCode: 'sh000010', displayCode: 'sh000010', aliases: ['000010.SH'], assetType: 'index' },
  { canonicalCode: 'sh000015', displayCode: 'sh000015', aliases: ['000015.SH'], assetType: 'index' },
  { canonicalCode: 'sh000016', displayCode: 'sh000016', aliases: ['000016.SH'], assetType: 'index' },
  { canonicalCode: 'sh000300', displayCode: 'sh000300', aliases: ['sz399300', '000300.SH', '000300.CSI'], assetType: 'index' },
  { canonicalCode: 'sh000688', displayCode: 'sh000688', aliases: ['000688.SH'], assetType: 'index' },
  { canonicalCode: 'sh000852', displayCode: 'sh000852', aliases: ['000852.SH'], assetType: 'index' },
  { canonicalCode: 'sh000905', displayCode: 'sh000905', aliases: ['sz399905', '000905.SH', '000905.CSI'], assetType: 'index' },
  { canonicalCode: 'sh000906', displayCode: 'sh000906', aliases: ['000906.SH'], assetType: 'index' },
  { canonicalCode: 'sh000922', displayCode: 'sh000922', aliases: ['sz399922', '000922.SH', '000922.CSI'], assetType: 'index' },
  { canonicalCode: 'sh000941', displayCode: 'sh000941', aliases: ['000941.SH'], assetType: 'index' },
  { canonicalCode: 'sz399001', displayCode: 'sz399001', aliases: ['399001.SZ'], assetType: 'index' },
  { canonicalCode: 'sz399005', displayCode: 'sz399005', aliases: ['399005.SZ'], assetType: 'index' },
  { canonicalCode: 'sz399006', displayCode: 'sz399006', aliases: ['399006.SZ'], assetType: 'index' },
  { canonicalCode: 'sz399296', displayCode: 'sz399296', aliases: ['399296.SZ'], assetType: 'index' },
  { canonicalCode: 'sz399303', displayCode: 'sz399303', aliases: ['399303.SZ'], assetType: 'index' },
  { canonicalCode: 'sz399324', displayCode: 'sz399324', aliases: ['399324.SZ'], assetType: 'index' },
  { canonicalCode: 'sz399330', displayCode: 'sz399330', aliases: ['399330.SZ'], assetType: 'index' },
  { canonicalCode: 'sz399365', displayCode: 'sz399365', aliases: ['399365.SZ'], assetType: 'index' },
  { canonicalCode: 'sz399967', displayCode: 'sz399967', aliases: ['399967.SZ'], assetType: 'index' },
  { canonicalCode: 'sz399975', displayCode: 'sz399975', aliases: ['399975.SZ'], assetType: 'index' },
  { canonicalCode: 'sz399986', displayCode: 'sz399986', aliases: ['399986.SZ'], assetType: 'index' },
  { canonicalCode: 'sz399989', displayCode: 'sz399989', aliases: ['399989.SZ'], assetType: 'index' },
  { canonicalCode: 'sz399997', displayCode: 'sz399997', aliases: ['399997.SZ'], assetType: 'index' },
  { canonicalCode: 'sz980092', displayCode: 'sz980092', aliases: ['980092.SZ'], assetType: 'index' },
];

/**
 * Bundled fallback map of unambiguous bare JP/KR base codes from
 * `public/stocks.index.json`, used only when `/stocks.index.json` fails to load
 * in the browser while the backend still resolves against its bundled disk copy.
 */
export const FALLBACK_UNAMBIGUOUS_BARE_JPKR_CODES: Readonly<Record<string, string>> = {
  '000270': '000270.KS',
  '000660': '000660.KS',
  '003550': '003550.KS',
  '005380': '005380.KS',
  '005930': '005930.KS',
  '006400': '006400.KS',
  '009150': '009150.KS',
  '010130': '010130.KS',
  '011200': '011200.KS',
  '012330': '012330.KS',
  '017670': '017670.KS',
  '018260': '018260.KS',
  '028260': '028260.KS',
  '032830': '032830.KS',
  '033780': '033780.KS',
  '034730': '034730.KS',
  '035420': '035420.KS',
  '035720': '035720.KS',
  '051910': '051910.KS',
  '055550': '055550.KS',
  '066570': '066570.KS',
  '068270': '068270.KS',
  '086520': '086520.KQ',
  '086790': '086790.KS',
  '090430': '090430.KS',
  '096770': '096770.KS',
  '105560': '105560.KS',
  '247540': '247540.KQ',
  '2914': '2914.T',
  '373220': '373220.KS',
  '4063': '4063.T',
  '4452': '4452.T',
  '4502': '4502.T',
  '4568': '4568.T',
  '6367': '6367.T',
  '6501': '6501.T',
  '6758': '6758.T',
  '6861': '6861.T',
  '6902': '6902.T',
  '6954': '6954.T',
  '7203': '7203.T',
  '7267': '7267.T',
  '7741': '7741.T',
  '7974': '7974.T',
  '8001': '8001.T',
  '8058': '8058.T',
  '8306': '8306.T',
  '8766': '8766.T',
  '9432': '9432.T',
  '9433': '9433.T',
  '9434': '9434.T',
  '9984': '9984.T',
};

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
  const keys = new Set<string>([folded]);
  const shanghaiDigits = /^(?:sh\.?(\d{6})|ss\.(\d{6})|(\d{6})\.(?:sh|ss)|sh(\d{6})\.sh|ss(\d{6})\.ss)$/.exec(folded);
  if (shanghaiDigits) {
    const digits = (
      shanghaiDigits[1]
      ?? shanghaiDigits[2]
      ?? shanghaiDigits[3]
      ?? shanghaiDigits[4]
      ?? shanghaiDigits[5]
    );
    keys.add(`sh${digits}`);
    keys.add(`${digits}.sh`);
  }
  const shenzhenDigits = /^(?:sz\.?(\d{6})|(\d{6})\.sz|sz(\d{6})\.sz)$/.exec(folded);
  if (shenzhenDigits) {
    const digits = shenzhenDigits[1] ?? shenzhenDigits[2] ?? shenzhenDigits[3];
    keys.add(`sz${digits}`);
    keys.add(`${digits}.sz`);
  }
  const shCsiDigits = /^sh(000\d{3})\.csi$/.exec(folded)?.[1];
  const shCsiAliasKey = shCsiDigits ? `${shCsiDigits}.csi` : null;
  for (const item of index) {
    if (!item || item.assetType !== 'index') continue;
    const canonical = (item.canonicalCode ?? '').trim().toLowerCase();
    const allowShCsiAlias = Boolean(shCsiAliasKey && canonical.startsWith('sh'));
    const candidates = [item.canonicalCode, item.displayCode, ...(item.aliases ?? [])];
    for (const candidate of candidates) {
      if (!candidate) continue;
      const candidateFolded = candidate.trim().toLowerCase();
      if (keys.has(candidateFolded) || (allowShCsiAlias && candidateFolded === shCsiAliasKey)) {
        return canonical || null;
      }
    }
  }
  return null;
}

const stockCodeCandidatesCache = new WeakMap<
  ReadonlyArray<RegisteredStockCodeLookupItem>,
  Map<string, Set<string>>
>();

function detectIndexedStockMarket(code: string): 'cn' | 'hk' | 'jp' | 'kr' | null {
  const dotIndex = code.lastIndexOf('.');
  if (dotIndex <= 0) return null;
  const base = code.slice(0, dotIndex);
  const suffix = code.slice(dotIndex + 1);
  if (suffix === 'T' && (/^\d{4,5}$/.test(base) || (/^[A-Z0-9]{4,5}$/.test(base) && /\d/.test(base)))) {
    return 'jp';
  }
  if ((suffix === 'KS' || suffix === 'KQ') && /^\d{6}$/.test(base)) {
    return 'kr';
  }
  if (suffix === 'HK' && /^\d{1,5}$/.test(base)) {
    return 'hk';
  }
  if ((suffix === 'SH' || suffix === 'SS' || suffix === 'SZ' || suffix === 'BJ') && /^\d{5,6}$/.test(base)) {
    return 'cn';
  }
  return null;
}

function addCandidateLookup(lookup: Map<string, Set<string>>, key: string, canonicalCode: string): void {
  const normalizedKey = key.trim().toUpperCase();
  const normalizedCanonical = canonicalCode.trim().toUpperCase();
  if (!normalizedKey || !normalizedCanonical) return;
  let bucket = lookup.get(normalizedKey);
  if (!bucket) {
    bucket = new Set<string>();
    lookup.set(normalizedKey, bucket);
  }
  bucket.add(normalizedCanonical);
}

function getIndexedStockCodeCandidatesMap(
  index: ReadonlyArray<RegisteredStockCodeLookupItem>,
): Map<string, Set<string>> {
  const cached = stockCodeCandidatesCache.get(index);
  if (cached) return cached;

  const candidates = new Map<string, Set<string>>();
  for (const item of index) {
    if (!item || item.active === false || item.assetType === 'index') continue;
    const canonicalCode = (item.canonicalCode ?? '').trim().toUpperCase();
    const displayCode = (item.displayCode ?? '').trim().toUpperCase();
    if (!canonicalCode) continue;

    const rawMarket = (item.market ?? '').trim().toLowerCase();
    const indexedMarket = (rawMarket === 'cn' || rawMarket === 'hk' || rawMarket === 'jp' || rawMarket === 'kr')
      ? rawMarket
      : detectIndexedStockMarket(canonicalCode);
    if (!indexedMarket) continue;

    if (indexedMarket === 'jp' || indexedMarket === 'kr') {
      addCandidateLookup(candidates, canonicalCode, canonicalCode);
      if (displayCode) {
        addCandidateLookup(candidates, displayCode, canonicalCode);
      }
      const suffixMarket = detectIndexedStockMarket(canonicalCode);
      if (suffixMarket === 'jp' || suffixMarket === 'kr') {
        const base = canonicalCode.slice(0, canonicalCode.lastIndexOf('.'));
        if (/^\d+$/.test(base)) {
          addCandidateLookup(candidates, base, canonicalCode);
        }
      }
    } else if (indexedMarket === 'hk') {
      const base = canonicalCode.endsWith('.HK')
        ? canonicalCode.slice(0, -3)
        : (canonicalCode.startsWith('HK') ? canonicalCode.slice(2) : '');
      if (/^\d+$/.test(base)) {
        addCandidateLookup(candidates, base.replace(/^0+/, '') || '0', canonicalCode);
      }
    } else if (indexedMarket === 'cn') {
      const base = canonicalCode.split('.')[0];
      if (/^\d{6}$/.test(base)) {
        addCandidateLookup(candidates, base, canonicalCode);
      }
    }
  }

  stockCodeCandidatesCache.set(index, candidates);
  return candidates;
}

/**
 * Resolve an unambiguous bare JP/KR stock code against the loaded frontend
 * stock index (mirrors `src.data.stock_index_loader.resolve_index_stock_code`
 * in the backend, e.g. `005930` -> `005930.KS`, `7203` -> `7203.T`).
 */
export function resolveUnambiguousBareJpKrStockCode(
  index: ReadonlyArray<RegisteredStockCodeLookupItem>,
  query: string | null | undefined,
): string | null {
  const code = (query ?? '').trim().toUpperCase();
  if (!code || index.length === 0) return null;
  const matches = getIndexedStockCodeCandidatesMap(index).get(code);
  if (!matches || matches.size !== 1) return null;
  const [candidate] = matches;
  const suffixMarket = detectIndexedStockMarket(candidate);
  return suffixMarket === 'jp' || suffixMarket === 'kr' ? candidate : null;
}

export function normalizeStockNameForMatch(name: string | null | undefined): string {
  return (name ?? '').normalize('NFKC').replace(/\s+/g, '').toLowerCase();
}

export type StockNameIndexLookupResult =
  | { status: 'unique'; canonicalCode: string }
  | { status: 'ambiguous' }
  | { status: 'none' };

type StockNameBucket = {
  matchKeys: Set<string>;
  canonicalCode: string;
};

const stockNameLookupCache = new WeakMap<
  ReadonlyArray<RegisteredStockCodeLookupItem>,
  Map<string, StockNameBucket>
>();

function getStockNameLookupMap(
  index: ReadonlyArray<RegisteredStockCodeLookupItem>,
): Map<string, StockNameBucket> {
  const cached = stockNameLookupCache.get(index);
  if (cached) return cached;

  const lookup = new Map<string, StockNameBucket>();
  const addNameEntry = (rawName: string | undefined, canonicalCode: string, matchKey: string) => {
    const nameKey = normalizeStockNameForMatch(rawName);
    if (!nameKey) return;
    let bucket = lookup.get(nameKey);
    if (!bucket) {
      bucket = { matchKeys: new Set<string>(), canonicalCode };
      lookup.set(nameKey, bucket);
    }
    bucket.matchKeys.add(matchKey);
  };

  for (const item of index) {
    if (!item || item.active === false || item.assetType === 'index') continue;
    const canonicalCode = (item.canonicalCode ?? '').trim();
    if (!canonicalCode) continue;
    const matchKey = stockCodeMatchKey(canonicalCode);
    if (!matchKey) continue;
    addNameEntry(item.nameZh, canonicalCode, matchKey);
    addNameEntry(item.nameEn, canonicalCode, matchKey);
  }

  stockNameLookupCache.set(index, lookup);
  return lookup;
}

export function resolveStockNameFromIndex(
  index: ReadonlyArray<RegisteredStockCodeLookupItem>,
  query: string | null | undefined,
): StockNameIndexLookupResult {
  const nameKey = normalizeStockNameForMatch(query);
  if (!nameKey || index.length === 0) {
    return { status: 'none' };
  }
  const bucket = getStockNameLookupMap(index).get(nameKey);
  if (!bucket || bucket.matchKeys.size === 0) {
    return { status: 'none' };
  }
  if (bucket.matchKeys.size === 1) {
    return { status: 'unique', canonicalCode: bucket.canonicalCode };
  }
  return { status: 'ambiguous' };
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
