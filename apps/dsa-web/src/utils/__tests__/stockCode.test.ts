import { describe, expect, it } from 'vitest';
import {
  areAssetAwareCodesEquivalent,
  areStockCodesEquivalent,
  FALLBACK_REGISTERED_INDICES,
  findMatchingStockCode,
  includesStockCode,
  normalizeStockCode,
  normalizeStockNameForMatch,
  resolveRegisteredIndexCanonical,
  resolveStockNameFromIndex,
  resolveUnambiguousBareJpKrStockCode,
  toAssetAwareCodeKey,
} from '../stockCode';

describe('normalizeStockCode', () => {
  it('keeps clean A-share codes as-is', () => {
    expect(normalizeStockCode('600519')).toBe('600519');
    expect(normalizeStockCode('000001')).toBe('000001');
    expect(normalizeStockCode('920748')).toBe('920748');
  });

  it('strips SH/SZ prefix', () => {
    expect(normalizeStockCode('SH600519')).toBe('600519');
    expect(normalizeStockCode('SZ000001')).toBe('000001');
    expect(normalizeStockCode('BJ920748')).toBe('920748');
  });

  it('strips dotted SH/SZ/BJ prefix', () => {
    expect(normalizeStockCode('SH.600519')).toBe('600519');
    expect(normalizeStockCode('SZ.000001')).toBe('000001');
    expect(normalizeStockCode('BJ.920748')).toBe('920748');
  });

  it('strips .SH/.SZ/.BJ suffix', () => {
    expect(normalizeStockCode('600519.SH')).toBe('600519');
    expect(normalizeStockCode('000001.SZ')).toBe('000001');
    expect(normalizeStockCode('920748.BJ')).toBe('920748');
  });

  it('normalizes HK prefix (including dotted HK.) to 5-digit form', () => {
    expect(normalizeStockCode('HK00700')).toBe('HK00700');
    expect(normalizeStockCode('HK1810')).toBe('HK01810');
    expect(normalizeStockCode('HK700')).toBe('HK00700');
    expect(normalizeStockCode('HK.01810')).toBe('HK01810');
    expect(normalizeStockCode('HK.00700')).toBe('HK00700');
    expect(normalizeStockCode('HK.700')).toBe('HK00700');
    expect(normalizeStockCode('hk.1810')).toBe('HK01810');
    expect(normalizeStockCode('hk00700')).toBe('HK00700');
    expect(normalizeStockCode('hk1810')).toBe('HK01810');
  });

  it('normalizes pure 5-digit HK codes (0xxxx / 2xxxx) while keeping non-HK 5-digit codes isolated', () => {
    expect(normalizeStockCode('00700')).toBe('HK00700');
    expect(normalizeStockCode('01810')).toBe('HK01810');
    expect(normalizeStockCode('20000')).toBe('HK20000');
    expect(normalizeStockCode('80700')).toBe('80700');
    expect(normalizeStockCode('99999')).toBe('99999');
    expect(areStockCodesEquivalent('80700', 'HK80700')).toBe(false);
    expect(areStockCodesEquivalent('99999', 'HK99999')).toBe(false);
    expect(areStockCodesEquivalent('2330', 'HK02330')).toBe(false);
    expect(areStockCodesEquivalent('02800', 'HK02800')).toBe(true);
    expect(areStockCodesEquivalent('2800.HK', 'HK02800')).toBe(true);
    expect(areStockCodesEquivalent('8035', 'HK08035')).toBe(false);
    expect(areStockCodesEquivalent('7203', 'HK07203')).toBe(false);
    expect(areStockCodesEquivalent('usO', 'O')).toBe(true);
    expect(areStockCodesEquivalent('usO', 'USO')).toBe(false);
    expect(areStockCodesEquivalent('usFD', 'USFD')).toBe(false);
    expect(areStockCodesEquivalent('usb', 'B')).toBe(false);
  });

  it('normalizes HK suffix to canonical prefix form', () => {
    expect(normalizeStockCode('00700.HK')).toBe('HK00700');
    expect(normalizeStockCode('1810.HK')).toBe('HK01810');
    expect(normalizeStockCode('700.HK')).toBe('HK00700');
  });

  it('keeps US tickers canonical and strips .US suffix', () => {
    expect(normalizeStockCode('AAPL')).toBe('AAPL');
    expect(normalizeStockCode('AAPL.US')).toBe('AAPL');
    expect(normalizeStockCode('aapl.us')).toBe('AAPL');
    expect(normalizeStockCode('HKD.US')).toBe('HKD');
    expect(normalizeStockCode('SHOP.US')).toBe('SHOP');
    expect(normalizeStockCode('BJRI.US')).toBe('BJRI');
    expect(normalizeStockCode('SSNC.US')).toBe('SSNC');
    expect(normalizeStockCode('TSLA')).toBe('TSLA');
    expect(normalizeStockCode('GOOGL')).toBe('GOOGL');
    expect(normalizeStockCode('BRK.B')).toBe('BRK.B');
    expect(normalizeStockCode('BHP.AX')).toBe('BHP.AX');
    expect(areStockCodesEquivalent('AAPL', 'AAPL.US')).toBe(true);
    expect(areStockCodesEquivalent('HK01810', 'HK.01810')).toBe(true);
    expect(areStockCodesEquivalent('DJI', 'DJIA')).toBe(true);
    expect(areStockCodesEquivalent('DJI', '^DJI')).toBe(true);
    expect(areStockCodesEquivalent('DJIA', '^DJI')).toBe(true);
    expect(areStockCodesEquivalent('SPX', 'GSPC')).toBe(true);
    expect(areStockCodesEquivalent('SPX', '^GSPC')).toBe(true);
    expect(areStockCodesEquivalent('IXIC', 'NASDAQ')).toBe(true);
    expect(areStockCodesEquivalent('IXIC', '^IXIC')).toBe(true);
    expect(areStockCodesEquivalent('DJI', 'DJI.US')).toBe(false);
    expect(areAssetAwareCodesEquivalent('DJI', 'stock', '^DJI', undefined)).toBe(true);
  });

  it('keeps JP/KR Yahoo suffix codes in canonical uppercase suffix form', () => {
    expect(normalizeStockCode('7203.T')).toBe('7203.T');
    expect(normalizeStockCode('6758.t')).toBe('6758.T');
    expect(normalizeStockCode('005930.KS')).toBe('005930.KS');
    expect(normalizeStockCode('247540.kq')).toBe('247540.KQ');
    expect(normalizeStockCode('005930')).toBe('005930');
  });

  it('keeps TW Yahoo suffix codes (.TW / .TWO) in canonical uppercase suffix form', () => {
    expect(normalizeStockCode('2330.tw')).toBe('2330.TW');
    expect(normalizeStockCode('0050.TW')).toBe('0050.TW');
    expect(normalizeStockCode('006208.tw')).toBe('006208.TW');
    expect(normalizeStockCode('6505.two')).toBe('6505.TWO');
    expect(normalizeStockCode('2330')).toBe('2330');
  });

  it('is case-insensitive for prefixes', () => {
    expect(normalizeStockCode('sh600519')).toBe('600519');
    expect(normalizeStockCode('sz000001')).toBe('000001');
  });

  it('handles same-stock variants as equivalent', () => {
    const codes = ['600519', 'SH600519', '600519.SH', 'SH.600519'];
    const normalized = codes.map(normalizeStockCode);
    expect(new Set(normalized).size).toBe(1);
    expect(normalized[0]).toBe('600519');
  });

  it('handles HK variants as equivalent', () => {
    const codes = ['00700', 'HK00700', '00700.HK', '0700.HK', '700.HK', 'HK0700', 'hk00700'];
    const normalized = codes.map(normalizeStockCode);
    expect(new Set(normalized).size).toBe(1);
    expect(normalized[0]).toBe('HK00700');
    expect(areStockCodesEquivalent('HK00001', '0001.HK')).toBe(true);
  });

  it('compares stock-code variants with both sides normalized', () => {
    expect(areStockCodesEquivalent('00700', 'HK00700')).toBe(true);
    expect(areStockCodesEquivalent('01810', '1810.HK')).toBe(true);
    expect(areStockCodesEquivalent('aapl', 'AAPL')).toBe(true);
    expect(areStockCodesEquivalent('7203.t', '7203.T')).toBe(true);
    expect(areStockCodesEquivalent('005930.ks', '005930.KS')).toBe(true);
    expect(areStockCodesEquivalent('005930', '005930.KS')).toBe(false);
    expect(areStockCodesEquivalent('00700', 'HK01810')).toBe(false);
    expect(areStockCodesEquivalent('', 'HK00700')).toBe(false);
  });

  it('finds raw watchlist entries that match normalized current codes', () => {
    const codes = ['600519', '00700', 'aapl'];

    expect(includesStockCode(codes, '600519.SH')).toBe(true);
    expect(includesStockCode(codes, 'HK00700')).toBe(true);
    expect(includesStockCode(codes, '00700.HK')).toBe(true);
    expect(includesStockCode(codes, 'AAPL')).toBe(true);
    expect(includesStockCode(codes, 'HK01810')).toBe(false);
    expect(findMatchingStockCode(codes, 'HK00700')).toBe('00700');
    expect(findMatchingStockCode(codes, 'AAPL')).toBe('aapl');
  });
});

describe('asset-aware identity keys (PR #2312)', () => {
  const indexRows = [
    { canonicalCode: 'sh000016', displayCode: 'sh000016', aliases: ['000016.SH'], assetType: 'index' },
    { canonicalCode: 'csi930955', displayCode: '930955.CSI', aliases: ['930955.CSI'], assetType: 'index' },
    { canonicalCode: 'sh000300', displayCode: 'sh000300', aliases: ['sz399300', '000300.SH', '000300.CSI'], assetType: 'index' },
    { canonicalCode: '600519.SH', displayCode: '600519', aliases: [], assetType: 'stock' },
  ];

  it('buckets registered indices by lowercase canonical without stock folding', () => {
    expect(toAssetAwareCodeKey('sh000016', 'index')).toBe('sh000016');
    expect(toAssetAwareCodeKey('000016', 'stock')).toBe('000016');
    expect(toAssetAwareCodeKey('sh000016', 'index')).not.toBe(toAssetAwareCodeKey('000016', 'stock'));
  });

  it('case-folds legacy uppercase index codes only and never regex-derives a canonical from aliases', () => {
    // Backend guarantees API/task/report codes tagged assetType=index are
    // already the parser canonical. The frontend only case-folds; it must not
    // fabricate a canonical from prefixes/suffixes (000300.CSI -> csi000300 or
    // sz399300 -> sz399300 would violate the registry single source of truth).
    expect(toAssetAwareCodeKey('SH000016', 'index')).toBe('sh000016');
    expect(toAssetAwareCodeKey('CSI930955', 'index')).toBe('csi930955');
    expect(toAssetAwareCodeKey('000016.SH', 'index')).toBe('000016.sh');
    expect(toAssetAwareCodeKey('000016.SH', 'index')).not.toBe('sh000016');
    expect(toAssetAwareCodeKey('930955.CSI', 'index')).toBe('930955.csi');
    expect(toAssetAwareCodeKey('930955.CSI', 'index')).not.toBe('csi930955');
    expect(toAssetAwareCodeKey('sz399300', 'index')).toBe('sz399300');
    expect(toAssetAwareCodeKey('sz399300', 'index')).not.toBe('sh000300');
    expect(toAssetAwareCodeKey('000300.CSI', 'index')).toBe('000300.csi');
    expect(toAssetAwareCodeKey('000300.CSI', 'index')).not.toBe('csi000300');
    expect(toAssetAwareCodeKey('000300.CSI', 'index')).not.toBe('sh000300');
  });

  it('keeps legacy stock normalization for stock/unknown codes', () => {
    expect(toAssetAwareCodeKey('SH600519', 'stock')).toBe('600519');
    expect(toAssetAwareCodeKey('SS600519', 'stock')).toBe('600519');
    expect(toAssetAwareCodeKey('ss600519', undefined)).toBe('600519');
    expect(toAssetAwareCodeKey('SS.600519', undefined)).toBe('600519');
    expect(toAssetAwareCodeKey('SSNC', undefined)).toBe('SSNC');
    expect(toAssetAwareCodeKey('600519.SH', undefined)).toBe('600519');
    expect(toAssetAwareCodeKey('00700.HK', undefined)).toBe('HK00700');
    expect(toAssetAwareCodeKey('sh600519', undefined)).toBe('600519');
    expect(areAssetAwareCodesEquivalent('SS600519', 'stock', '600519', 'stock')).toBe(true);
  });

  it('resolves registered aliases and legacy Shanghai/Shenzhen dotted or .SS forms', () => {
    expect(resolveRegisteredIndexCanonical(indexRows, 'sh000016')).toBe('sh000016');
    expect(resolveRegisteredIndexCanonical(indexRows, 'SH000016')).toBe('sh000016');
    expect(resolveRegisteredIndexCanonical(indexRows, 'SH.000016')).toBe('sh000016');
    expect(resolveRegisteredIndexCanonical(indexRows, 'SS.000016')).toBe('sh000016');
    expect(resolveRegisteredIndexCanonical(indexRows, '000016.SH')).toBe('sh000016');
    expect(resolveRegisteredIndexCanonical(indexRows, '000016.ss')).toBe('sh000016');
    expect(resolveRegisteredIndexCanonical(indexRows, 'SH000016.SH')).toBe('sh000016');
    expect(resolveRegisteredIndexCanonical(indexRows, 'SS000016.SS')).toBe('sh000016');
    expect(resolveRegisteredIndexCanonical(indexRows, 'sz399300')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(indexRows, 'SZ.399300')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(indexRows, '399300.SZ')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(indexRows, 'SZ399300.SZ')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(indexRows, '000300.CSI')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(indexRows, '000300.SH')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(indexRows, 'csi000300')).toBeNull();
    expect(resolveRegisteredIndexCanonical(indexRows, '000016')).toBeNull();
    expect(resolveRegisteredIndexCanonical(indexRows, '600519')).toBeNull();
    expect(resolveRegisteredIndexCanonical(indexRows, '600519.SS')).toBeNull();
    expect(resolveRegisteredIndexCanonical(indexRows, 'SS.600519')).toBeNull();
    expect(resolveRegisteredIndexCanonical(indexRows, 'SH.600519')).toBeNull();
    expect(resolveRegisteredIndexCanonical(indexRows, 'sh600519')).toBeNull();
    expect(resolveRegisteredIndexCanonical([], 'sh000016')).toBeNull();
  });

  it('never folds an index with the same-code stock in equivalence', () => {
    expect(areAssetAwareCodesEquivalent('sh000016', 'index', 'sh000016', 'index')).toBe(true);
    expect(areAssetAwareCodesEquivalent('SH000016', 'index', 'sh000016', 'index')).toBe(true);
    // Alias-form index codes are not canonicalized by the frontend — the backend
    // guarantees canonical output — so an alias form never self-equates to the
    // canonical and never folds with the bare stock either.
    expect(areAssetAwareCodesEquivalent('000016.SH', 'index', 'sh000016', 'index')).toBe(false);
    expect(areAssetAwareCodesEquivalent('000016.SH', 'index', '000016', 'stock')).toBe(false);
    expect(areAssetAwareCodesEquivalent('sh000016', 'index', '000016', 'stock')).toBe(false);
    expect(areAssetAwareCodesEquivalent('SH600519', 'stock', '600519', 'stock')).toBe(true);
    expect(areAssetAwareCodesEquivalent('', 'index', 'sh000016', 'index')).toBe(false);
  });

  it('folds case independently of the host locale (Turkish dotless-i safe)', () => {
    // Simulate the Turkish locale where `toLocaleLowerCase()` maps `I` to
    // dotless `ı` — `CSI930955` would become `csı930955` and never match the
    // registry canonical. The asset-aware helpers must use locale-independent
    // `toLowerCase()` (plain ASCII namespace), so they keep working even when
    // `toLocaleLowerCase` is poisoned.
    const original = String.prototype.toLocaleLowerCase;
    String.prototype.toLocaleLowerCase = function (this: string) {
      return this.replace(/I/g, 'ı').replace(/İ/g, 'i');
    };
    try {
      expect(toAssetAwareCodeKey('CSI930955', 'index')).toBe('csi930955');
      expect(toAssetAwareCodeKey('SH000016', 'index')).toBe('sh000016');
      expect(resolveRegisteredIndexCanonical(indexRows, 'CSI930955')).toBe('csi930955');
      expect(resolveRegisteredIndexCanonical(indexRows, '000300.CSI')).toBe('sh000300');
    } finally {
      String.prototype.toLocaleLowerCase = original;
    }
  });

  it('resolves legacy cross-exchange registered index aliases via FALLBACK_REGISTERED_INDICES when index fetch fails (OR-COM-7c1034cc)', () => {
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'SZ399300')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, '399300.SZ')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'SZ.399300')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, '000300.CSI')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'SZ399905')).toBe('sh000905');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'SZ399922')).toBe('sh000922');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, '930955.CSI')).toBe('csi930955');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, '399300')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, '000300')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, '000016')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'csi000300')).toBeNull();
  });

  it('resolves mixed prefix+suffix index aliases aligned with backend parse_analysis_target while rejecting malformed/stock shapes (OR-COM-7c1034cc)', () => {
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sz399001.SZ')).toBe('sz399001');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'SZ399001.SZ')).toBe('sz399001');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sz399001.sz')).toBe('sz399001');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sz399006.SZ')).toBe('sz399006');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sz399300.SZ')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'SZ399300.SZ')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sh000300.SH')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'SH000300.SH')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'ss000300.SS')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'SS000300.SS')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sh000016.SH')).toBe('sh000016');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'ss000016.SS')).toBe('sh000016');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'SS.000300')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'SH.000300')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sh000300.CSI')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'SH000300.CSI')).toBe('sh000300');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sh000905.CSI')).toBe('sh000905');
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sh000922.CSI')).toBe('sh000922');

    // Unsupported or stock-degraded forms on backend must return null
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sh930955.CSI')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sh931052.CSI')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'ss000300.CSI')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sz399300.CSI')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sh000016.CSI')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sz399001.CSI')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sh.000300.CSI')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sh000300.SS')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'ss000300.SH')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sh000300.SZ')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sz399001.SH')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sh.000300.SH')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sz.399001.SZ')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sh0x00300.SH')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'SS000300')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'CSI.930955')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'csi930955.CSI')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, '399001')).toBeNull();
    expect(resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, 'sh600519.SH')).toBeNull();
  });

  it('normalizes stock names with NFKC/whitespace folding and distinguishes unique vs multi-market ambiguous names (OR-COR-f8fac834)', () => {
    const sampleIndex = [
      { canonicalCode: '600519.SH', displayCode: '600519', nameZh: '贵州茅台', market: 'CN', assetType: 'stock', active: true },
      { canonicalCode: '000725.SZ', displayCode: '000725', nameZh: '京东方A', market: 'CN', assetType: 'stock', active: true },
      { canonicalCode: '002594.SZ', displayCode: '002594', nameZh: '比亚迪', market: 'CN', assetType: 'stock', active: true },
      { canonicalCode: '01211.HK', displayCode: '01211', nameZh: '比亚迪', market: 'HK', assetType: 'stock', active: true },
      { canonicalCode: 'sh000016', displayCode: 'sh000016', nameZh: '上证50', market: 'CN', assetType: 'index', active: true },
    ];

    expect(normalizeStockNameForMatch(' 贵州 茅台 ')).toBe('贵州茅台');
    expect(normalizeStockNameForMatch('京东方Ａ')).toBe('京东方a');
    expect(resolveStockNameFromIndex(sampleIndex, '贵州茅台')).toEqual({
      status: 'unique',
      canonicalCode: '600519.SH',
    });
    expect(resolveStockNameFromIndex(sampleIndex, '京东方Ａ')).toEqual({
      status: 'unique',
      canonicalCode: '000725.SZ',
    });
    expect(resolveStockNameFromIndex(sampleIndex, '比亚迪')).toEqual({ status: 'ambiguous' });
    expect(resolveStockNameFromIndex(sampleIndex, '上证50')).toEqual({ status: 'none' });
    expect(resolveStockNameFromIndex(sampleIndex, '不存在的公司')).toEqual({ status: 'none' });
  });

  it('resolves unambiguous bare JP/KR stock codes against the loaded stock index while rejecting cross-market collisions (OR-COM-e2866dce)', () => {
    const sampleStockIndex = [
      { canonicalCode: '005930.KS', displayCode: '005930.KS', market: 'kr', assetType: 'stock', active: true },
      { canonicalCode: '7203.T', displayCode: '7203.T', market: 'jp', assetType: 'stock', active: true },
      { canonicalCode: '002460.SZ', displayCode: '002460', market: 'cn', assetType: 'stock', active: true },
      { canonicalCode: '002460.KS', displayCode: '002460.KS', market: 'kr', assetType: 'stock', active: true },
      { canonicalCode: '09988.HK', displayCode: '09988', market: 'hk', assetType: 'stock', active: true },
      { canonicalCode: '9988.T', displayCode: '9988.T', market: 'jp', assetType: 'stock', active: true },
      { canonicalCode: '600519.SH', displayCode: '600519', market: 'cn', assetType: 'stock', active: true },
    ];

    expect(resolveUnambiguousBareJpKrStockCode(sampleStockIndex, '005930')).toBe('005930.KS');
    expect(resolveUnambiguousBareJpKrStockCode(sampleStockIndex, '7203')).toBe('7203.T');
    expect(resolveUnambiguousBareJpKrStockCode(sampleStockIndex, '002460')).toBeNull();
    expect(resolveUnambiguousBareJpKrStockCode(sampleStockIndex, '9988')).toBeNull();
    expect(resolveUnambiguousBareJpKrStockCode(sampleStockIndex, '600519')).toBeNull();
    expect(resolveUnambiguousBareJpKrStockCode([], '005930')).toBeNull();
  });
});
