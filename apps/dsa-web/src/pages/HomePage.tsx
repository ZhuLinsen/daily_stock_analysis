import type React from 'react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  BarChart3,
  FileText,
  SlidersHorizontal,
  Sparkles,
  X,
} from 'lucide-react';
import { useLocation, useNavigate } from 'react-router-dom';
import { getParsedApiError, type ParsedApiError } from '../api/error';
import { analysisApi, DuplicateTaskError } from '../api/analysis';
import { historyApi } from '../api/history';
import { agentApi, type SkillInfo } from '../api/agent';
import { systemConfigApi } from '../api/systemConfig';
import { ApiErrorAlert, Button, Drawer, EmptyState, InlineAlert } from '../components/common';
import { DashboardStateBlock } from '../components/dashboard';
import { StockAutocomplete } from '../components/StockAutocomplete';
import { StockHistoryTrendDrawer } from '../components/history';
import { ReportMarkdownDrawer } from '../components/report/ReportMarkdownDrawer';
import { MarketReviewReportView } from '../components/report/MarketReviewReportView';
import { MarketReviewRegionSelector } from '../components/market-review/MarketReviewRegionSelector';
import { ReportSummary } from '../components/report/ReportSummary';
import { StrategyPickerMenu } from '../components/strategy';
import { RunFlowPanel } from '../components/run-flow';
import { TaskPanel } from '../components/tasks';
import {
  HomeStockWorkspace,
  type HomeWatchlistRow,
  type HomeWorkspaceTab,
  type WatchlistAnalyzeMode,
} from '../components/watchlist/HomeStockWorkspace';
import { isWatchlistRowPendingAnalysis } from '../components/watchlist/watchlistRowState';
import { useDashboardLifecycle, useHomeDashboardState } from '../hooks';
import {
  localizeStockPoolDuplicateError,
  localizeStockPoolInputError,
  useStockPoolStore,
} from '../stores/stockPoolStore';
import { useWatchlist } from '../hooks/useWatchlist';
import { useUiLanguage } from '../contexts/UiLanguageContext';
import { localizeSkill } from '../locales/strategyText';
import type { SetupStatusResponse } from '../types/systemConfig';
import { localizeSetupStatus } from '../utils/systemConfigI18n';
import { getSampleAnalysisReport } from '../data/sampleReport';
import { normalizeReportLanguage } from '../utils/reportLanguage';
import { localizeMarketReviewStageMessage } from '../utils/marketReviewStageMessage';
import type {
  AnalysisReport,
  AnalyzeAsyncResponse,
  HistoryItem,
  MarketReviewPayload,
  MarketReviewRegion,
  StockBarItem,
  TaskInfo,
} from '../types/analysis';
import type { RunFlowSnapshotSource } from '../types/runFlow';
import { getTodayInShanghai, shiftDateKey } from '../utils/format';
import { useStockIndex } from '../hooks/useStockIndex';
import {
  areStockCodesEquivalent,
  FALLBACK_REGISTERED_INDICES,
  FALLBACK_UNAMBIGUOUS_BARE_JPKR_CODES,
  normalizeStockCode,
  resolveRegisteredIndexCanonical,
  resolveStockNameFromIndex,
  resolveUnambiguousBareJpKrStockCode,
  toAssetAwareCodeKey,
  type AssetAwareAssetType,
  type RegisteredStockCodeLookupItem,
} from '../utils/stockCode';
import { looksLikeStockCode } from '../utils/validation';

type MarketReviewNotice = {
  variant: 'success' | 'warning' | 'danger';
  title: string;
  message: string;
} | null;

type RunFlowDrawerState =
  | { open: false }
  | { open: true; source: RunFlowSnapshotSource; title: string };

type StockAnalysisNavigationState = {
  stockCode?: string;
  stockName?: string;
  autoAnalyze?: boolean;
  selectionSource?: string;
  skills?: string[];
};

const DUPLICATE_BANNER_AUTO_DISMISS_MS = 5000;
const BATCH_ANALYSIS_CHUNK_SIZE = 50;
const TODAY_ANALYSIS_PAGE_SIZE = 100;
const WATCHLIST_HISTORY_LOOKUP_CONCURRENCY = 4;
const TASK_PANEL_COLLAPSED_STORAGE_KEY = 'dsa.home.taskPanelCollapsed';
const SERVER_LOCAL_DATE_TIME_PATTERN = /^\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/;
const FALLBACK_EXCHANGE_QUALIFIED_CODE_RE = /^(?:(?:sh|sz)\.?\d{5,6}|ss\.\d{6}|\d{5,6}\.(?:sh|ss|sz)|(?:sh\d{6}\.sh|ss\d{6}\.ss|sz\d{6}\.sz)|(?:csi\d{6}|\d{6}\.csi))$/i;
const FALLBACK_INDEX_ONLY_CODE_RE = /^(?:(?:sh\.?000\d{3}|ss\.000\d{3}|000\d{3}\.(?:sh|ss)|sh000\d{3}\.sh|ss000\d{3}\.ss)|(?:sz\.?(?:399|980)\d{3}|(?:399|980)\d{3}\.sz|sz(?:399|980)\d{3}\.sz)|(?:csi\d{6}|\d{6}\.csi))$/i;
const POSITIVE_RECORD_ID_RE = /^[1-9]\d*$/;
const ISO_OFFSET_TIMESTAMP_RE = /^(\d{4})-(\d{2})-(\d{2})[T\s](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:?\d{2})$/i;

type DeepLinkSnapshotExpectation = {
  expectedQueryId?: string;
  expectedCreatedAt?: string;
};

type PendingDeepLinkState = {
  code: string;
  recordId?: number;
  resolvedStockRecordId?: number;
  resolvedAllowSingleBackendMatch?: boolean;
  expectedQueryId?: string;
  expectedCreatedAt?: string;
  fallbackFromRecordId?: boolean;
  excludedRecordIds?: ReadonlyArray<number>;
  token: number;
};

type DeepLinkFallbackResolution = 'none' | 'loading' | 'resolved' | 'empty';

type DeepLinkFallbackNotice =
  | { kind: 'unavailable'; recordId: number; stockCode?: string; resolution: DeepLinkFallbackResolution }
  | { kind: 'stock_mismatch'; recordId: number; stockCode: string; resolution: DeepLinkFallbackResolution }
  | { kind: 'snapshot_mismatch'; recordId: number; stockCode?: string; resolution: DeepLinkFallbackResolution };

function parseDeepLinkRecordId(value: string | null): number | undefined {
  if (!value || !POSITIVE_RECORD_ID_RE.test(value)) {
    return undefined;
  }
  const parsed = Number(value);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : undefined;
}

function parseIsoInstantMicroseconds(value: string): bigint | null {
  const match = ISO_OFFSET_TIMESTAMP_RE.exec(value.trim());
  if (!match) {
    return null;
  }
  const [, year, month, day, hour, minute, second, fraction = '', rawOffset] = match;
  const yearNum = Number(year);
  const monthNum = Number(month);
  const dayNum = Number(day);
  const hourNum = Number(hour);
  const minuteNum = Number(minute);
  const secondNum = Number(second);
  if (
    monthNum < 1
    || monthNum > 12
    || dayNum < 1
    || dayNum > 31
    || hourNum > 23
    || minuteNum > 59
    || secondNum > 59
  ) {
    return null;
  }
  const utcSecondsMs = Date.UTC(yearNum, monthNum - 1, dayNum, hourNum, minuteNum, secondNum);
  if (Number.isNaN(utcSecondsMs)) {
    return null;
  }
  const utcDate = new Date(utcSecondsMs);
  if (
    utcDate.getUTCFullYear() !== yearNum
    || utcDate.getUTCMonth() !== monthNum - 1
    || utcDate.getUTCDate() !== dayNum
  ) {
    return null;
  }
  const microsFraction = BigInt(fraction.slice(0, 6).padEnd(6, '0'));
  let offsetMinutes = 0;
  if (rawOffset.toUpperCase() !== 'Z') {
    const sign = rawOffset.startsWith('-') ? -1 : 1;
    const digits = rawOffset.slice(1).replace(':', '');
    const offsetHours = Number(digits.slice(0, 2));
    const offsetMins = Number(digits.slice(2, 4));
    if (offsetHours > 23 || offsetMins > 59) {
      return null;
    }
    offsetMinutes = sign * (offsetHours * 60 + offsetMins);
  }
  return BigInt(utcSecondsMs) * 1000n + microsFraction - BigInt(offsetMinutes) * 60_000_000n;
}

function areSnapshotTimestampsEquivalent(expected: string, actual: string): boolean {
  const trimmedExpected = expected.trim();
  const trimmedActual = actual.trim();
  if (!trimmedExpected || !trimmedActual) {
    return false;
  }
  const expectedMicros = parseIsoInstantMicroseconds(trimmedExpected);
  const actualMicros = parseIsoInstantMicroseconds(trimmedActual);
  if (expectedMicros !== null && actualMicros !== null) {
    return expectedMicros === actualMicros;
  }
  return trimmedExpected === trimmedActual;
}

function doesReportMatchDeepLinkSnapshot(
  expectation: DeepLinkSnapshotExpectation,
  report: AnalysisReport,
): boolean {
  if (expectation.expectedQueryId !== undefined) {
    const actualQueryId = (report.meta.queryId ?? '').trim();
    if (actualQueryId !== expectation.expectedQueryId) {
      return false;
    }
  }
  if (expectation.expectedCreatedAt !== undefined) {
    const actualCreatedAt = (report.meta.createdAt ?? '').trim();
    if (!areSnapshotTimestampsEquivalent(expectation.expectedCreatedAt, actualCreatedAt)) {
      return false;
    }
  }
  return true;
}

function resolveBareJpKrStockCodeForDeepLink(
  code: string,
  stockIndex: ReadonlyArray<RegisteredStockCodeLookupItem>,
  useFallbackSnapshot: boolean,
): string | null {
  const fromLoadedIndex = resolveUnambiguousBareJpKrStockCode(stockIndex, code);
  if (fromLoadedIndex) {
    return fromLoadedIndex;
  }
  if (useFallbackSnapshot && stockIndex.length === 0) {
    return FALLBACK_UNAMBIGUOUS_BARE_JPKR_CODES[code.trim().toUpperCase()] ?? null;
  }
  return null;
}

function normalizeLegacyStockAliasForDeepLink(
  code: string,
  stockIndex: ReadonlyArray<RegisteredStockCodeLookupItem>,
  useFallbackSnapshot = false,
): string {
  const trimmed = code.trim();
  if (!trimmed) return '';
  const ssPrefixMatch = /^SS\.?(\d{5,6})$/i.exec(trimmed);
  if (ssPrefixMatch) {
    return ssPrefixMatch[1];
  }
  const dottedHkMatch = /^HK\.(\d{1,5})$/i.exec(trimmed);
  if (dottedHkMatch) {
    return `HK${dottedHkMatch[1].padStart(5, '0')}`;
  }
  const usSuffixMatch = /^([A-Z]{1,5}(?:[.-][A-Z]{1,2})?)\.US$/i.exec(trimmed);
  if (usSuffixMatch) {
    return usSuffixMatch[1].toUpperCase();
  }
  const usLowerPrefixMatch = /^us([A-Z]{1,5}(?:[.-][A-Z]{1,2})?)$/.exec(trimmed);
  if (usLowerPrefixMatch) {
    return usLowerPrefixMatch[1].toUpperCase();
  }
  const usDottedPrefixMatch = /^US\.([A-Za-z]{1,5}(?:[.-][A-Za-z]{1,2})?)$/i.exec(trimmed);
  if (usDottedPrefixMatch) {
    return usDottedPrefixMatch[1].toUpperCase();
  }
  const bareJpKr = resolveBareJpKrStockCodeForDeepLink(trimmed, stockIndex, useFallbackSnapshot);
  if (bareJpKr) {
    return bareJpKr;
  }
  return trimmed;
}

function canonicalizeStockLookupForDeepLink(
  code: string,
  stockIndex: ReadonlyArray<RegisteredStockCodeLookupItem>,
  useFallbackSnapshot = false,
): string {
  const normalizedAlias = normalizeLegacyStockAliasForDeepLink(code, stockIndex, useFallbackSnapshot);
  if (!normalizedAlias) return '';
  const normalized = normalizeStockCode(normalizedAlias);
  if (/^[a-z]{1,5}(?:[.-][a-z]{1,2})?$/i.test(normalized)) {
    return normalized.toUpperCase();
  }
  return normalized;
}

function parseCandidateTimestampMs(value?: string): number {
  if (!value) {
    return Number.NaN;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return Number.NaN;
  }
  const normalized = SERVER_LOCAL_DATE_TIME_PATTERN.test(trimmed)
    ? `${trimmed.replace(' ', 'T')}+08:00`
    : trimmed;
  return Date.parse(normalized);
}

function compareLocalCandidatesRecency(
  left: { id: number; timestamp?: string },
  right: { id: number; timestamp?: string },
): number {
  const leftMicros = left.timestamp ? parseIsoInstantMicroseconds(left.timestamp) : null;
  const rightMicros = right.timestamp ? parseIsoInstantMicroseconds(right.timestamp) : null;
  if (leftMicros !== null && rightMicros !== null && leftMicros !== rightMicros) {
    return rightMicros > leftMicros ? 1 : -1;
  }
  const leftMs = parseCandidateTimestampMs(left.timestamp);
  const rightMs = parseCandidateTimestampMs(right.timestamp);
  if (!Number.isNaN(leftMs) && !Number.isNaN(rightMs) && leftMs !== rightMs) {
    return rightMs - leftMs;
  }
  return right.id - left.id;
}

function buildDeepLinkHistoryQueryCodes(
  rawCode: string,
  lookupCode: string,
  options: { isIndex: boolean; includeCommonLegacyAliases?: boolean },
): string[] {
  const codes: string[] = [];
  const addCode = (candidate: string) => {
    const trimmed = candidate.trim();
    if (trimmed && !codes.includes(trimmed)) {
      codes.push(trimmed);
    }
  };

  addCode(lookupCode);
  if (rawCode !== lookupCode) {
    addCode(rawCode);
  }

  if (options.includeCommonLegacyAliases && !options.isIndex) {
    if (/^[A-Z]{1,5}(?:\.[A-Z]{1,2})?$/.test(lookupCode)) {
      addCode(`${lookupCode}.US`);
      addCode(`US.${lookupCode}`);
    } else if (/^HK\d{5}$/.test(lookupCode)) {
      const digits = lookupCode.slice(2);
      const unpadded = digits.replace(/^0+/, '');
      if (digits.startsWith('0') && unpadded.length > 0 && unpadded.length < 4) {
        addCode(`${digits.slice(1)}.HK`);
        addCode(`HK.${digits.slice(1)}`);
      }
      addCode(`HK.${digits}`);
      if (unpadded.length > 0 && unpadded !== digits) {
        addCode(`HK.${unpadded}`);
        addCode(`HK${unpadded}`);
      }
    }
  }

  return codes;
}

function canonicalizeFallbackIndexCode(value: string): string {
  const trimmed = value.trim().toLowerCase();
  const mixedMatch = /^(sh|ss|sz)(\d{6})\.\1$/.exec(trimmed);
  if (mixedMatch) {
    const market = mixedMatch[1] === 'ss' ? 'sh' : mixedMatch[1];
    return `${market}${mixedMatch[2]}`;
  }
  const prefixMatch = /^(?:(sh|sz)\.?|(ss)\.|(csi))(\d{5,6})$/.exec(trimmed);
  if (prefixMatch) {
    const rawMarket = prefixMatch[1] ?? prefixMatch[2] ?? prefixMatch[3];
    const market = rawMarket === 'ss' ? 'sh' : rawMarket;
    return `${market}${prefixMatch[4]}`;
  }
  const suffixMatch = /^(\d{5,6})\.(sh|ss|sz|csi)$/.exec(trimmed);
  if (suffixMatch) {
    const market = suffixMatch[2] === 'ss' ? 'sh' : suffixMatch[2];
    return `${market}${suffixMatch[1]}`;
  }
  return trimmed;
}

type BatchAnalyzeStatus = {
  variant: 'success' | 'warning' | 'danger';
  message: string;
} | null;

type WatchlistHistoryLookupState = {
  signature: string;
  settledKeys: Set<string>;
  failedKeys: Set<string>;
};

type WatchlistHistoryLookupResult = {
  code: string;
  item: HistoryItem | null;
  failed: boolean;
};

async function lookupWatchlistHistory(
  codes: string[],
  isCanceled: () => boolean,
  signal: AbortSignal,
): Promise<WatchlistHistoryLookupResult[]> {
  const results: Array<WatchlistHistoryLookupResult | undefined> = new Array(codes.length);
  let nextIndex = 0;

  const runWorker = async () => {
    while (!isCanceled()) {
      const index = nextIndex;
      if (index >= codes.length) {
        return;
      }
      nextIndex += 1;
      const code = codes[index];
      try {
        const response = await historyApi.getList(
          { stockCode: code, limit: 1 },
          { signal },
        );
        results[index] = { code, item: response.items[0] ?? null, failed: false };
      } catch {
        results[index] = { code, item: null, failed: true };
      }
    }
  };

  const workerCount = Math.min(WATCHLIST_HISTORY_LOOKUP_CONCURRENCY, codes.length);
  await Promise.all(Array.from({ length: workerCount }, () => runWorker()));
  return results.filter((entry): entry is WatchlistHistoryLookupResult => entry !== undefined);
}

function getShanghaiDateKey(value?: string | null): string {
  if (!value) return '';
  const trimmed = value.trim();
  const normalized = SERVER_LOCAL_DATE_TIME_PATTERN.test(trimmed)
    ? `${trimmed.replace(' ', 'T')}+08:00`
    : trimmed;
  const date = new Date(normalized);
  if (Number.isNaN(date.getTime())) return '';
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(date);
}

function getShanghaiTimeValue(value?: string | null): number {
  if (!value) return 0;
  const trimmed = value.trim();
  const normalized = SERVER_LOCAL_DATE_TIME_PATTERN.test(trimmed)
    ? `${trimmed.replace(' ', 'T')}+08:00`
    : trimmed;
  const date = new Date(normalized);
  return Number.isNaN(date.getTime()) ? 0 : date.getTime();
}

function getStockCodeKey(code?: string | null, assetType?: AssetAwareAssetType | null): string {
  // Direct delegation: `toAssetAwareCodeKey` already treats unknown/stock codes
  // with the existing stock normalization, so no extra branching is needed.
  return toAssetAwareCodeKey(code, assetType);
}

function chunkStockCodes(codes: string[]): string[][] {
  const chunks: string[][] = [];
  for (let index = 0; index < codes.length; index += BATCH_ANALYSIS_CHUNK_SIZE) {
    chunks.push(codes.slice(index, index + BATCH_ANALYSIS_CHUNK_SIZE));
  }
  return chunks;
}

function readTaskPanelCollapsedPreference(): boolean | null {
  if (typeof window === 'undefined') {
    return null;
  }
  try {
    const rawValue = window.sessionStorage.getItem(TASK_PANEL_COLLAPSED_STORAGE_KEY);
    if (rawValue === 'true') return true;
    if (rawValue === 'false') return false;
    return null;
  } catch {
    return null;
  }
}

function writeTaskPanelCollapsedPreference(collapsed: boolean): void {
  if (typeof window === 'undefined') {
    return;
  }
  try {
    window.sessionStorage.setItem(TASK_PANEL_COLLAPSED_STORAGE_KEY, String(collapsed));
  } catch {
    // Session storage is best-effort; keep the in-memory toggle state working.
  }
}

function countBatchAccepted(result: AnalyzeAsyncResponse): { accepted: number; duplicates: number; rejected: number } {
  if ('accepted' in result) {
    return {
      accepted: result.accepted.length,
      duplicates: result.duplicates.length,
      rejected: result.rejected?.length ?? 0,
    };
  }
  return { accepted: 1, duplicates: 0, rejected: 0 };
}

function toStockBarItemFromHistoryItem(item: HistoryItem): StockBarItem {
  return {
    id: item.id,
    stockCode: item.stockCode,
    stockName: item.stockName,
    reportType: item.reportType,
    sentimentScore: item.sentimentScore,
    operationAdvice: item.operationAdvice,
    action: item.action ?? null,
    actionLabel: item.actionLabel ?? null,
    analysisCount: 0,
    lastAnalysisTime: item.createdAt,
    modelUsed: item.modelUsed,
    marketPhaseSummary: item.marketPhaseSummary ?? null,
    assetType: item.assetType,
  };
}

async function getTodayAnalysisItems(dateKey: string): Promise<StockBarItem[]> {
  const items: StockBarItem[] = [];
  let loadedRecordCount = 0;
  let page = 1;

  while (true) {
    const response = await historyApi.getList({
      // History dates are filtered in the server's local timezone. Query the
      // adjacent dates too, then apply the exact Shanghai-day filter below.
      startDate: shiftDateKey(dateKey, -1),
      endDate: shiftDateKey(dateKey, 1),
      page,
      limit: TODAY_ANALYSIS_PAGE_SIZE,
    });

    loadedRecordCount += response.items.length;
    for (const item of response.items) {
      if (item.stockCode === 'MARKET' || item.reportType === 'market_review') {
        continue;
      }
      items.push(toStockBarItemFromHistoryItem(item));
    }

    if (
      response.items.length === 0
      || response.items.length < TODAY_ANALYSIS_PAGE_SIZE
      || loadedRecordCount >= response.total
    ) {
      break;
    }

    page += 1;
  }

  return items;
}

const HomePage: React.FC = () => {
  const navigate = useNavigate();
  const location = useLocation();
  const { language: uiLanguage, t } = useUiLanguage();
  const uiLanguageRef = useRef(uiLanguage);
  const translateRef = useRef(t);
  // Keep asynchronous market-review callbacks aligned with the latest render.
  // Updating during render avoids a language-switch race before an effect runs.
  uiLanguageRef.current = uiLanguage;
  translateRef.current = t;
  const {
    index: stockIndexItems,
    fallback: isStockIndexFallback,
    loaded: isStockIndexLoaded,
  } = useStockIndex();
  // Registry is "ready" once loaded — or once an explicit fallback happened
  // (load failure), which keeps the existing fail-open stock semantics.
  const isStockIndexReady = isStockIndexLoaded || isStockIndexFallback;

  // Raw watchlist strings use the index registry, then fall back to stock
  // normalization. Backend-tagged items already carry an explicit asset type.
  const getWatchlistCodeIdentity = useCallback(
    (code: string | null | undefined): { key: string; assetType: AssetAwareAssetType } => {
      const trimmed = (code ?? '').trim();
      if (!trimmed) {
        return { key: '', assetType: 'stock' };
      }
      const indexCanonical = resolveRegisteredIndexCanonical(stockIndexItems, trimmed);
      if (indexCanonical) {
        return { key: indexCanonical, assetType: 'index' };
      }
      return { key: getStockCodeKey(trimmed, 'stock'), assetType: 'stock' };
    },
    [stockIndexItems],
  );

  const getWatchlistCodeKey = useCallback(
    (code: string | null | undefined): string => getWatchlistCodeIdentity(code).key,
    [getWatchlistCodeIdentity],
  );

  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [samplePreviewOpen, setSamplePreviewOpen] = useState(false);
  // issue #1661（OR-COR-278fd558）：手机上点行会关闭并卸载历史抽屉，日期必须
  // 寄存在本组件（不随抽屉卸载），重开抽屉才能回到所选日期。
  // issue #2789：空串 = 默认不按日期筛选（全量历史倒序），日期变为可选过滤器。
  const [dailyHistoryDate, setDailyHistoryDate] = useState('');
  // 同理：各日期的滚动位置也寄存在这里，重开抽屉才能回到原位置（而非顶部）。
  const dailyHistoryScrollMemory = useRef<Record<string, number>>({});
  const [isSubmittingMarketReview, setIsSubmittingMarketReview] = useState(false);
  const [marketReviewNotice, setMarketReviewNotice] = useState<MarketReviewNotice>(null);
  const [marketReviewError, setMarketReviewError] = useState<ParsedApiError | null>(null);
  const [marketReviewCompletedTaskId, setMarketReviewCompletedTaskId] = useState<string | null>(null);
  const [marketReviewReport, setMarketReviewReport] = useState<string | null>(null);
  const [marketReviewPayload, setMarketReviewPayload] = useState<MarketReviewPayload | null>(null);
  const [marketReviewRegionOverride, setMarketReviewRegionOverride] = useState<MarketReviewRegion[] | undefined>();
  const [analysisSkills, setAnalysisSkills] = useState<SkillInfo[]>([]);
  const [selectedStrategyId, setSelectedStrategyId] = useState('');
  const [strategyMenuOpen, setStrategyMenuOpen] = useState(false);
  const [runFlowDrawer, setRunFlowDrawer] = useState<RunFlowDrawerState>({ open: false });
  const [duplicateBannerVisible, setDuplicateBannerVisible] = useState(false);
  const [sidebarWorkspaceTab, setSidebarWorkspaceTab] = useState<HomeWorkspaceTab>('history');
  const [isTaskPanelCollapsed, setIsTaskPanelCollapsed] = useState<boolean>(() => (
    readTaskPanelCollapsedPreference() ?? false
  ));
  const [isBatchAnalyzingWatchlist, setIsBatchAnalyzingWatchlist] = useState(false);
  const [batchAnalyzeStatus, setBatchAnalyzeStatus] = useState<BatchAnalyzeStatus>(null);
  const [watchlistHistoryItemsByCode, setWatchlistHistoryItemsByCode] = useState<Map<string, StockBarItem>>(new Map());
  const [watchlistHistoryLookupState, setWatchlistHistoryLookupState] = useState<WatchlistHistoryLookupState>({
    signature: '',
    settledKeys: new Set(),
    failedKeys: new Set(),
  });
  const [watchlistHistoryRetryVersion, setWatchlistHistoryRetryVersion] = useState(0);
  const [todayHistoryItems, setTodayHistoryItems] = useState<StockBarItem[]>([]);
  const [isLoadingTodayAnalysisItems, setIsLoadingTodayAnalysisItems] = useState(false);
  const [todayAnalysisLoadFailed, setTodayAnalysisLoadFailed] = useState(false);
  const [todayAnalysisRefreshVersion, setTodayAnalysisRefreshVersion] = useState(0);
  const [isHistoryInitialLoadSettled, setIsHistoryInitialLoadSettled] = useState(false);
  const [isStockBarInitialLoadSettled, setIsStockBarInitialLoadSettled] = useState(false);
  const [pendingDeepLink, setPendingDeepLink] = useState<PendingDeepLinkState | null>(null);
  const [deepLinkFallbackNotice, setDeepLinkFallbackNotice] = useState<DeepLinkFallbackNotice | null>(null);
  const [skipInitialAutoSelectFirst] = useState<boolean>(() => {
    const state = location.state as StockAnalysisNavigationState | null;
    const stateCode = typeof state?.stockCode === 'string' ? state.stockCode.trim() : '';
    if (stateCode) {
      return false;
    }
    return parseDeepLinkRecordId(new URLSearchParams(location.search).get('recordId')) !== undefined;
  });
  const [completedTaskRefreshPendingCounts, setCompletedTaskRefreshPendingCounts] = useState<Map<string, number>>(
    new Map(),
  );
  const [strategyInitialFocus, setStrategyInitialFocus] = useState<'selected' | 'first' | 'last' | null>(null);
  const duplicateBannerTimer = useRef<number | null>(null);
  const marketReviewPollTimer = useRef<number | null>(null);
  const marketReviewPollSessionRef = useRef(0);
  const marketReviewPollSeqRef = useRef(0);
  const marketReviewAppliedSeqRef = useRef(0);
  const marketReviewMaxProgressRef = useRef<number | null>(null);
  const historyLoadStartedRef = useRef(false);
  const stockBarLoadStartedRef = useRef(false);
  const lastHandledNavigationKeyRef = useRef<string | null>(null);
  const deepLinkRequestSeqRef = useRef(0);
  const deepLinkFetchSeqRef = useRef(0);
  const activeDeepLinkFetchIdRef = useRef<number | null>(null);
  const fallbackExcludedIdsByTokenRef = useRef<{ token: number; ids: Set<number> }>({
    token: 0,
    ids: new Set(),
  });
  const isHomePageMountedRef = useRef(true);
  const selectedReportIdRef = useRef<number | undefined>(undefined);
  const selectedReportRef = useRef<AnalysisReport | null>(null);
  const taskPanelPreferenceSettledRef = useRef(readTaskPanelCollapsedPreference() !== null);
  const dashboardScrollRef = useRef<HTMLElement | null>(null);
  const strategyMenuRef = useRef<HTMLDivElement | null>(null);
  const strategyButtonRef = useRef<HTMLButtonElement | null>(null);

  const stopMarketReviewPolling = useCallback(() => {
    marketReviewPollSessionRef.current += 1;
    marketReviewMaxProgressRef.current = null;
    if (marketReviewPollTimer.current !== null) {
      window.clearInterval(marketReviewPollTimer.current);
      marketReviewPollTimer.current = null;
    }
  }, []);

  const scrollMarketReviewFeedbackIntoView = useCallback(() => {
    const scrollContainer = dashboardScrollRef.current;
    if (!scrollContainer) {
      return;
    }

    if (typeof scrollContainer.scrollTo === 'function') {
      scrollContainer.scrollTo({ top: 0, behavior: 'smooth' });
      return;
    }

    scrollContainer.scrollTop = 0;
  }, []);

  useEffect(() => stopMarketReviewPolling, [stopMarketReviewPolling]);
  const [setupStatus, setSetupStatus] = useState<SetupStatusResponse | null>(null);

  const {
    query,
    inputError,
    inputErrorResolver,
    inputErrorResolvedValue,
    duplicateError,
    duplicateErrorResolver,
    duplicateErrorResolvedValue,
    error,
    isAnalyzing,
    historyItems,
    isLoadingHistory,
    selectedReport,
    isLoadingReport,
    isHistoryTrendOpen,
    marketReviewHistoryItems,
    stockHistoryItems,
    stockHistoryPage1Items,
    stockHistoryTotal,
    stockHistoryHasMore,
    isLoadingStockHistory,
    isLoadingMoreStockHistory,
    stockHistoryError,
    stockHistoryFilters,
    activeTasks,
    markdownDrawerOpen,
    setQuery,
    clearError,
    loadInitialHistory,
    refreshHistory,
    refreshHistoryForCompletedTask,
    loadMarketReviewHistory,
    refreshMarketReviewHistory,
    selectHistoryItem,
    cancelPendingReportSelection,
    clearSelectedReport,
    lockEmptyReportScope,
    unlockEmptyReportScope,
    submitAnalysis,
    notify,
    setNotify,
    syncTaskCreated,
    syncTaskUpdated,
    syncTaskFailed,
    refreshActiveTasks,
    removeTask,
    openMarkdownDrawer,
    closeMarkdownDrawer,
    openHistoryTrend,
    closeHistoryTrend,
    setStockHistoryRange,
    loadMoreStockHistory,
    stockBarItems,
    isLoadingStockBar,
    stockBarRefreshFailed,
    loadStockBar,
    refreshStockBar,
  } = useHomeDashboardState();
  selectedReportIdRef.current = selectedReport?.meta.id;
  selectedReportRef.current = selectedReport;

  const cancelPendingDeepLink = useCallback(
    (options?: { keepEmptyScopeLock?: boolean }) => {
      deepLinkRequestSeqRef.current += 1;
      if (activeDeepLinkFetchIdRef.current !== null) {
        activeDeepLinkFetchIdRef.current = null;
        cancelPendingReportSelection();
      }
      if (!options?.keepEmptyScopeLock) {
        unlockEmptyReportScope();
      }
      setDeepLinkFallbackNotice((prev) => (prev?.resolution === 'loading' ? null : prev));
      setPendingDeepLink(null);
    },
    [cancelPendingReportSelection, unlockEmptyReportScope],
  );

  useEffect(() => {
    isHomePageMountedRef.current = true;
    return () => {
      isHomePageMountedRef.current = false;
      if (activeDeepLinkFetchIdRef.current !== null) {
        activeDeepLinkFetchIdRef.current = null;
        cancelPendingReportSelection();
      }
      unlockEmptyReportScope();
    };
  }, [cancelPendingReportSelection, unlockEmptyReportScope]);

  const deepLinkFallbackMessage = useMemo(() => {
    if (!deepLinkFallbackNotice) {
      return '';
    }
    if (deepLinkFallbackNotice.kind === 'stock_mismatch') {
      if (deepLinkFallbackNotice.resolution === 'loading') {
        return t('home.deepLinkRecordStockMismatchLoading', {
          recordId: deepLinkFallbackNotice.recordId,
          stock: deepLinkFallbackNotice.stockCode,
        });
      }
      if (deepLinkFallbackNotice.resolution === 'empty') {
        return t('home.deepLinkRecordStockMismatchEmpty', {
          recordId: deepLinkFallbackNotice.recordId,
          stock: deepLinkFallbackNotice.stockCode,
        });
      }
      return t('home.deepLinkRecordStockMismatch', {
        recordId: deepLinkFallbackNotice.recordId,
        stock: deepLinkFallbackNotice.stockCode,
      });
    }
    if (deepLinkFallbackNotice.kind === 'snapshot_mismatch') {
      if (deepLinkFallbackNotice.stockCode) {
        if (deepLinkFallbackNotice.resolution === 'loading') {
          return t('home.deepLinkRecordSnapshotMismatchLoading', {
            recordId: deepLinkFallbackNotice.recordId,
            stock: deepLinkFallbackNotice.stockCode,
          });
        }
        if (deepLinkFallbackNotice.resolution === 'empty') {
          return t('home.deepLinkRecordSnapshotMismatchEmpty', {
            recordId: deepLinkFallbackNotice.recordId,
            stock: deepLinkFallbackNotice.stockCode,
          });
        }
        return t('home.deepLinkRecordSnapshotMismatchWithStock', {
          recordId: deepLinkFallbackNotice.recordId,
          stock: deepLinkFallbackNotice.stockCode,
        });
      }
      return t('home.deepLinkRecordSnapshotMismatch', {
        recordId: deepLinkFallbackNotice.recordId,
      });
    }
    if (deepLinkFallbackNotice.stockCode) {
      if (deepLinkFallbackNotice.resolution === 'loading') {
        return t('home.deepLinkRecordUnavailableLoading', {
          recordId: deepLinkFallbackNotice.recordId,
          stock: deepLinkFallbackNotice.stockCode,
        });
      }
      if (deepLinkFallbackNotice.resolution === 'empty') {
        return t('home.deepLinkRecordUnavailableEmpty', {
          recordId: deepLinkFallbackNotice.recordId,
          stock: deepLinkFallbackNotice.stockCode,
        });
      }
      return t('home.deepLinkRecordUnavailableWithStock', {
        recordId: deepLinkFallbackNotice.recordId,
        stock: deepLinkFallbackNotice.stockCode,
      });
    }
    return t('home.deepLinkRecordUnavailable', {
      recordId: deepLinkFallbackNotice.recordId,
    });
  }, [deepLinkFallbackNotice, t]);

  const effectiveIndexRegistry = useMemo(
    () => (stockIndexItems.length > 0 ? stockIndexItems : FALLBACK_REGISTERED_INDICES),
    [stockIndexItems],
  );

  const doesTargetMatchDeepLinkStock = useCallback(
    (
      rawCode: string,
      target: { stockCode?: string | null; reportType?: string | null; assetType?: AssetAwareAssetType | null },
    ): boolean => {
      const requestedCode = rawCode.trim();
      const targetCode = (target.stockCode ?? '').trim();
      if (
        !requestedCode
        || requestedCode.toUpperCase() === 'MARKET'
        || !targetCode
        || targetCode.toUpperCase() === 'MARKET'
        || target.reportType === 'market_review'
      ) {
        return false;
      }

      const requestedIndexCanonical = resolveRegisteredIndexCanonical(effectiveIndexRegistry, requestedCode);
      const targetIndexCanonical = resolveRegisteredIndexCanonical(effectiveIndexRegistry, targetCode);
      const isTargetIndex = target.assetType === 'index'
        || (target.assetType == null && (Boolean(targetIndexCanonical) || FALLBACK_INDEX_ONLY_CODE_RE.test(targetCode)));

      if (isTargetIndex) {
        const resolvedTargetIndexKey = targetIndexCanonical ?? canonicalizeFallbackIndexCode(targetCode);
        if (requestedIndexCanonical) {
          return requestedIndexCanonical === resolvedTargetIndexKey;
        }
        if (isStockIndexFallback && !targetIndexCanonical && FALLBACK_EXCHANGE_QUALIFIED_CODE_RE.test(requestedCode)) {
          return canonicalizeFallbackIndexCode(requestedCode) === resolvedTargetIndexKey;
        }
        return false;
      }

      if (requestedIndexCanonical || FALLBACK_INDEX_ONLY_CODE_RE.test(requestedCode)) {
        return false;
      }

      const normalizedRequestedStock = normalizeLegacyStockAliasForDeepLink(
        requestedCode,
        stockIndexItems,
        isStockIndexFallback,
      );
      const normalizedTargetStock = normalizeLegacyStockAliasForDeepLink(
        targetCode,
        stockIndexItems,
        isStockIndexFallback,
      );
      return areStockCodesEquivalent(normalizedRequestedStock, normalizedTargetStock);
    },
    [effectiveIndexRegistry, isStockIndexFallback, stockIndexItems],
  );

  const doesReportMatchDeepLinkStock = useCallback(
    (rawCode: string, report: AnalysisReport): boolean => doesTargetMatchDeepLinkStock(rawCode, report.meta),
    [doesTargetMatchDeepLinkStock],
  );

  const localizedInputError = useMemo(
    () => localizeStockPoolInputError(
      { inputError, inputErrorResolver, inputErrorResolvedValue },
      uiLanguage,
    ),
    [inputError, inputErrorResolver, inputErrorResolvedValue, uiLanguage],
  );
  const localizedDuplicateError = useMemo(
    () => localizeStockPoolDuplicateError(
      { duplicateError, duplicateErrorResolver, duplicateErrorResolvedValue },
      uiLanguage,
    ),
    [duplicateError, duplicateErrorResolver, duplicateErrorResolvedValue, uiLanguage],
  );

  const clearDuplicateBannerTimer = useCallback(() => {
    if (duplicateBannerTimer.current !== null) {
      window.clearTimeout(duplicateBannerTimer.current);
      duplicateBannerTimer.current = null;
    }
  }, []);

  const dismissDuplicateBanner = useCallback(() => {
    clearDuplicateBannerTimer();
    setDuplicateBannerVisible(false);
  }, [clearDuplicateBannerTimer]);

  useEffect(() => {
    if (!duplicateError) {
      clearDuplicateBannerTimer();
      setDuplicateBannerVisible(false);
      return undefined;
    }

    setDuplicateBannerVisible(true);
    clearDuplicateBannerTimer();
    duplicateBannerTimer.current = window.setTimeout(() => {
      duplicateBannerTimer.current = null;
      setDuplicateBannerVisible(false);
    }, DUPLICATE_BANNER_AUTO_DISMISS_MS);

    return clearDuplicateBannerTimer;
  }, [clearDuplicateBannerTimer, duplicateError]);

  useEffect(() => {
    if (taskPanelPreferenceSettledRef.current || activeTasks.length === 0) {
      return;
    }
    const nextCollapsed = activeTasks.length > 1;
    setIsTaskPanelCollapsed(nextCollapsed);
    writeTaskPanelCollapsedPreference(nextCollapsed);
    taskPanelPreferenceSettledRef.current = true;
  }, [activeTasks.length]);

  const handleTaskPanelCollapsedChange = useCallback((collapsed: boolean) => {
    setIsTaskPanelCollapsed(collapsed);
    taskPanelPreferenceSettledRef.current = true;
    writeTaskPanelCollapsedPreference(collapsed);
  }, []);

  useEffect(() => {
    document.title = t('home.pageTitle');
  }, [t]);

  useEffect(() => {
    let active = true;
    systemConfigApi.getSetupStatus()
      .then((status) => {
        if (active) {
          setSetupStatus(status);
        }
      })
      .catch(() => {
        if (active) {
          setSetupStatus(null);
        }
      });

    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    let active = true;
    agentApi.getSkills()
      .then((response) => {
        if (active) {
          setAnalysisSkills(response.skills);
        }
      })
      .catch(() => {
        if (active) {
          setAnalysisSkills([]);
        }
      });

    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    if (!strategyMenuOpen) {
      return;
    }

    const handlePointerDown = (event: MouseEvent) => {
      const target = event.target;
      if (target instanceof Node && strategyMenuRef.current?.contains(target)) {
        return;
      }
      setStrategyMenuOpen(false);
      setStrategyInitialFocus(null);
    };

    document.addEventListener('mousedown', handlePointerDown);
    return () => document.removeEventListener('mousedown', handlePointerDown);
  }, [strategyMenuOpen]);

  useEffect(() => {
    if (selectedStrategyId && !analysisSkills.some((skill) => skill.id === selectedStrategyId)) {
      setSelectedStrategyId('');
    }
  }, [analysisSkills, selectedStrategyId]);

  const reportLanguage = normalizeReportLanguage(selectedReport?.meta.reportLanguage);
  const liveMarketReviewLanguage = normalizeReportLanguage(marketReviewPayload?.language);
  const isMarketReviewHistoryReport = selectedReport?.meta.reportType === 'market_review';
  const isHistoryTrendUnavailable = !selectedReport || !selectedReport.meta.stockCode;

  useEffect(() => {
    if (!isHistoryTrendUnavailable || !isHistoryTrendOpen) {
      return;
    }
    closeHistoryTrend();
  }, [closeHistoryTrend, isHistoryTrendOpen, isHistoryTrendUnavailable]);

  const localizedAnalysisSkills = useMemo(
    () => analysisSkills.map((skill) => localizeSkill(skill, uiLanguage)),
    [analysisSkills, uiLanguage],
  );
  const selectedStrategy = useMemo(
    () => localizedAnalysisSkills.find((skill) => skill.id === selectedStrategyId),
    [localizedAnalysisSkills, selectedStrategyId],
  );
  const selectedAnalysisSkills = useMemo(
    () => (selectedStrategyId ? [selectedStrategyId] : undefined),
    [selectedStrategyId],
  );
  const strategyOptions = useMemo(
    () => [
      { id: '', name: t('home.defaultStrategyName'), description: t('home.defaultStrategyDescription') },
      ...localizedAnalysisSkills.map((skill) => ({
        id: skill.id,
        name: skill.name,
        description: skill.description,
        category: skill.category,
      })),
    ],
    [localizedAnalysisSkills, t],
  );
  const closeStrategyMenu = useCallback((restoreFocus = false) => {
    setStrategyMenuOpen(false);
    setStrategyInitialFocus(null);
    if (restoreFocus) {
      strategyButtonRef.current?.focus();
    }
  }, []);
  const selectStrategy = useCallback((strategyId: string) => {
    setSelectedStrategyId(strategyId);
    setStrategyMenuOpen(false);
    setStrategyInitialFocus(null);
  }, []);
  const handleStrategyButtonClick = useCallback(() => {
    setStrategyMenuOpen((open) => {
      const next = !open;
      setStrategyInitialFocus(next ? 'selected' : null);
      return next;
    });
  }, []);
  const handleStrategyButtonKeyDown = useCallback((event: React.KeyboardEvent<HTMLButtonElement>) => {
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') {
      return;
    }

    event.preventDefault();
    if (strategyMenuOpen) {
      const items = strategyMenuRef.current?.querySelectorAll<HTMLButtonElement>('[role="menuitemradio"]');
      if (items && items.length > 0) {
        const target = event.key === 'ArrowUp' ? items[items.length - 1] : items[0];
        target?.focus();
      }
      return;
    }
    setStrategyInitialFocus(event.key === 'ArrowUp' ? 'last' : 'first');
    setStrategyMenuOpen(true);
  }, [strategyMenuOpen]);
  const setupNeedsAction = setupStatus ? !setupStatus.isComplete : false;
  const setupSettingsHref = useMemo(() => {
    const nextStepKey = setupStatus?.nextStepKey?.trim();
    if (!nextStepKey || !Array.isArray(setupStatus?.checks)) {
      return '/settings';
    }
    const matchedCheck = setupStatus.checks.find((check) => check.key === nextStepKey);
    if (!matchedCheck || matchedCheck.key === 'storage') {
      return '/settings';
    }
    if (matchedCheck.key === 'llm_primary') {
      return '/settings?category=ai_model';
    }
    if (matchedCheck.key === 'llm_agent') {
      const needsHiddenAgentBackendReset = /text-only backend/i.test(matchedCheck.message ?? '');
      return needsHiddenAgentBackendReset ? '/settings' : '/settings?category=ai_model';
    }
    const category = matchedCheck.category?.trim();
    return category ? `/settings?category=${encodeURIComponent(category)}` : '/settings';
  }, [setupStatus]);
  const liveMarketReviewRecordId = useMemo(() => {
    const completedTaskId = marketReviewCompletedTaskId?.trim();
    if (!marketReviewReport || !completedTaskId) {
      return undefined;
    }
    return marketReviewHistoryItems.find(
      (item) => (item.queryId ?? '').trim() === completedTaskId,
    )?.id;
  }, [marketReviewCompletedTaskId, marketReviewHistoryItems, marketReviewReport]);
  const sampleReport = useMemo(() => getSampleAnalysisReport(uiLanguage), [uiLanguage]);
  const showSamplePreview = samplePreviewOpen && !selectedReport && !marketReviewReport;
  const setupMissingLabels = useMemo(() => {
    if (!setupStatus) {
      return '';
    }
    const requiredNeedsAction = localizeSetupStatus(setupStatus, uiLanguage)!.checks
      .filter((check) => check.required && check.status === 'needs_action')
      .map((check) => check.title);
    return requiredNeedsAction.slice(0, 3).join(uiLanguage === 'en' ? ', ' : '、');
  }, [setupStatus, uiLanguage]);

  const handleCompletedTaskDataRefreshStarted = useCallback((task: TaskInfo) => {
    if (task.reportType === 'market_review') {
      return;
    }
    const key = getStockCodeKey(task.stockCode, task.assetType);
    if (!key) {
      return;
    }
    setCompletedTaskRefreshPendingCounts((current) => {
      const next = new Map(current);
      next.set(key, (next.get(key) ?? 0) + 1);
      return next;
    });
  }, []);

  const handleCompletedTaskDataRefreshed = useCallback((task: TaskInfo) => {
    if (task.reportType === 'market_review') {
      return;
    }
    const key = getStockCodeKey(task.stockCode, task.assetType);
    if (key) {
      setCompletedTaskRefreshPendingCounts((current) => {
        const pendingCount = current.get(key) ?? 0;
        if (pendingCount === 0) {
          return current;
        }
        const next = new Map(current);
        if (pendingCount === 1) {
          next.delete(key);
        } else {
          next.set(key, pendingCount - 1);
        }
        return next;
      });
    }
    setTodayAnalysisRefreshVersion((version) => version + 1);
  }, []);

  const handleDashboardDataRefresh = useCallback(() => {
    setTodayAnalysisRefreshVersion((version) => version + 1);
  }, []);

  const handleLoadInitialHistory = useCallback(
    () => (skipInitialAutoSelectFirst ? refreshHistory(false) : loadInitialHistory()),
    [loadInitialHistory, refreshHistory, skipInitialAutoSelectFirst],
  );

  useDashboardLifecycle({
    loadInitialHistory: handleLoadInitialHistory,
    refreshHistory,
    refreshHistoryForCompletedTask,
    loadMarketReviewHistory,
    refreshMarketReviewHistory,
    loadStockBar,
    refreshStockBar,
    syncTaskCreated,
    syncTaskUpdated,
    syncTaskFailed,
    refreshActiveTasks,
    removeTask,
    onDashboardDataRefresh: handleDashboardDataRefresh,
    onCompletedTaskDataRefreshStarted: handleCompletedTaskDataRefreshStarted,
    onCompletedTaskDataRefreshed: handleCompletedTaskDataRefreshed,
  });

  useEffect(() => {
    if (isLoadingHistory) {
      historyLoadStartedRef.current = true;
      return;
    }
    if (historyLoadStartedRef.current || historyItems.length > 0) {
      setIsHistoryInitialLoadSettled(true);
    }
  }, [historyItems.length, isLoadingHistory]);

  useEffect(() => {
    if (isLoadingStockBar) {
      stockBarLoadStartedRef.current = true;
      return;
    }
    if (stockBarLoadStartedRef.current || stockBarItems.length > 0) {
      setIsStockBarInitialLoadSettled(true);
    }
  }, [isLoadingStockBar, stockBarItems.length]);

  const watchlistState = useWatchlist(getWatchlistCodeKey);
  const refreshWatchlist = watchlistState.refresh;
  const watchlistCodesByNormalized = useMemo(() => {
    const codesByNormalized = new Map<string, string>();
    for (const code of watchlistState.watchlistCodes) {
      const key = getWatchlistCodeKey(code);
      if (!key || key === 'MARKET' || codesByNormalized.has(key)) {
        continue;
      }
      codesByNormalized.set(key, code);
    }
    return Array.from(codesByNormalized.entries());
  }, [getWatchlistCodeKey, watchlistState.watchlistCodes]);

  const stockBarItemByCode = useMemo(() => {
    const itemsByCode = new Map<string, StockBarItem>();
    for (const item of stockBarItems) {
      if (item.stockCode === 'MARKET') {
        continue;
      }
      const key = getStockCodeKey(item.stockCode, item.assetType);
      if (key) {
        itemsByCode.set(key, item);
      }
    }
    return itemsByCode;
  }, [stockBarItems]);

  // Watchlist identity resolution must never run while the stock index registry
  // is still loading: a raw index string (`sh000016`) would transiently fall
  // into the stock bucket and cross-link with the same-code stock. The lookup
  // stays off until the registry is loaded (or an explicit fallback happened),
  // at which point the existing fail-open semantics apply.
  const canLookupWatchlistHistory = isStockIndexReady && !isLoadingStockBar && isStockBarInitialLoadSettled;

  const watchlistMissingHistoryEntries = useMemo(
    () => (
      canLookupWatchlistHistory
        ? watchlistCodesByNormalized.filter(([key]) => !stockBarItemByCode.has(key))
        : []
    ),
    [canLookupWatchlistHistory, stockBarItemByCode, watchlistCodesByNormalized],
  );

  const watchlistMissingHistorySignature = useMemo(
    () => watchlistMissingHistoryEntries.map(([key]) => key).join('\n'),
    [watchlistMissingHistoryEntries],
  );

  useEffect(() => {
    if (!canLookupWatchlistHistory) {
      setWatchlistHistoryItemsByCode(new Map());
      setWatchlistHistoryLookupState({ signature: '', settledKeys: new Set(), failedKeys: new Set() });
      return undefined;
    }

    const missingCodes = watchlistMissingHistoryEntries.map(([, code]) => code);
    const missingKeys = watchlistMissingHistoryEntries.map(([key]) => key);
    const currentSignature = watchlistMissingHistorySignature;

    if (missingCodes.length === 0) {
      setWatchlistHistoryItemsByCode(new Map());
      setWatchlistHistoryLookupState({ signature: '', settledKeys: new Set(), failedKeys: new Set() });
      return;
    }

    let isCanceled = false;
    const abortController = new AbortController();
    setWatchlistHistoryLookupState({ signature: currentSignature, settledKeys: new Set(), failedKeys: new Set() });
    void (async () => {
      try {
        const results = await lookupWatchlistHistory(
          missingCodes,
          () => isCanceled,
          abortController.signal,
        );

        if (isCanceled) {
          return;
        }

        const next = new Map<string, StockBarItem>();
        const failedKeys = new Set<string>();
        for (const entry of results) {
          const key = getWatchlistCodeKey(entry.code);
          if (!key) {
            continue;
          }
          if (entry.failed) {
            failedKeys.add(key);
            continue;
          }
          if (entry.item) {
            next.set(key, toStockBarItemFromHistoryItem(entry.item));
          }
        }
        setWatchlistHistoryItemsByCode(next);
        setWatchlistHistoryLookupState({
          signature: currentSignature,
          settledKeys: new Set(missingKeys),
          failedKeys,
        });
      } catch {
        if (!isCanceled) {
          setWatchlistHistoryItemsByCode(new Map());
          setWatchlistHistoryLookupState({
            signature: currentSignature,
            settledKeys: new Set(missingKeys),
            failedKeys: new Set(missingKeys),
          });
        }
      }
    })();

    return () => {
      isCanceled = true;
      abortController.abort();
    };
  }, [canLookupWatchlistHistory, getWatchlistCodeKey, watchlistHistoryRetryVersion, watchlistMissingHistoryEntries, watchlistMissingHistorySignature]);

  const clearMarketReviewState = useCallback(() => {
    stopMarketReviewPolling();
    setMarketReviewCompletedTaskId(null);
    setMarketReviewReport(null);
    setMarketReviewPayload(null);
    setMarketReviewNotice(null);
    setMarketReviewError(null);
  }, [stopMarketReviewPolling]);

  const handleHistoryItemClick = useCallback((recordId: number) => {
    cancelPendingDeepLink();
    setDeepLinkFallbackNotice(null);
    setSamplePreviewOpen(false);
    clearMarketReviewState();
    void selectHistoryItem(recordId);
    setSidebarOpen(false);
  }, [cancelPendingDeepLink, clearMarketReviewState, selectHistoryItem]);

  const handleRefreshWatchlist = useCallback(async () => {
    await Promise.all([
      refreshWatchlist(),
      refreshStockBar(),
    ]);
    setWatchlistHistoryRetryVersion((version) => version + 1);
  }, [refreshStockBar, refreshWatchlist]);

  // issue #1661（维护者 spec 2）：按日回看为只读视图，「删除该股票全部历史」
  // 的批量删除入口不再挂在历史区列表上（后端 deleteByCode API 保持向后兼容）。

  const handleSubmitAnalysis = useCallback(
    (
      stockCode?: string,
      stockName?: string,
      selectionSource?: 'manual' | 'autocomplete' | 'import' | 'image',
      analysisSkills?: string[],
      originalQueryOverride?: string,
    ) => {
      cancelPendingDeepLink();
      setDeepLinkFallbackNotice(null);
      setSamplePreviewOpen(false);
      const effectiveSelectionSource = selectionSource ?? 'manual';
      const targetCode = (stockCode ?? query).trim();
      const resolvedTargetIndexCanonical = targetCode
        ? resolveRegisteredIndexCanonical(effectiveIndexRegistry, targetCode)
        : null;
      const targetIsIndex = targetCode
        ? (
          Boolean(resolvedTargetIndexCanonical)
          || FALLBACK_INDEX_ONLY_CODE_RE.test(targetCode)
        )
        : false;
      const isCodeTarget = targetCode.length > 0 && (
        effectiveSelectionSource === 'autocomplete'
        || looksLikeStockCode(targetCode)
        || /^\d+$/.test(targetCode)
      );
      const nameLookup = targetCode && !targetIsIndex && !isCodeTarget
        ? resolveStockNameFromIndex(stockIndexItems, targetCode)
        : { status: 'none' as const };
      void submitAnalysis({
        stockCode,
        stockName,
        assetType: targetCode
          ? (targetIsIndex ? 'index' : (isCodeTarget || nameLookup.status === 'unique' ? 'stock' : undefined))
          : undefined,
        resolvedTargetCode: targetIsIndex
          ? (resolvedTargetIndexCanonical ?? undefined)
          : (nameLookup.status === 'unique' ? nameLookup.canonicalCode : undefined),
        isAmbiguousName: nameLookup.status === 'ambiguous',
        originalQuery: originalQueryOverride ?? (query.trim() ? query : (stockCode ?? '')),
        selectionSource: effectiveSelectionSource,
        skills: analysisSkills ?? selectedAnalysisSkills,
      });
    },
    [cancelPendingDeepLink, effectiveIndexRegistry, query, selectedAnalysisSkills, stockIndexItems, submitAnalysis],
  );

  useEffect(() => {
    const state = location.state as StockAnalysisNavigationState | null;
    const stateCode = typeof state?.stockCode === 'string' ? state.stockCode.trim() : '';
    const searchParams = !stateCode ? new URLSearchParams(location.search) : null;
    const queryCode = searchParams ? (searchParams.get('stock') || '').trim() : '';
    const queryRecordId = searchParams ? parseDeepLinkRecordId(searchParams.get('recordId')) : undefined;
    const expectedQueryId = searchParams && queryRecordId !== undefined && searchParams.has('queryId')
      ? (searchParams.get('queryId') ?? '').trim()
      : undefined;
    const rawExpectedCreatedAt = searchParams && queryRecordId !== undefined
      ? (searchParams.get('createdAt') ?? '').trim()
      : '';
    const expectedCreatedAt = rawExpectedCreatedAt || undefined;
    const stockCode = stateCode || queryCode;
    if (!stockCode && queryRecordId === undefined) {
      lastHandledNavigationKeyRef.current = null;
      return;
    }
    const navKey = `${location.key}:${location.pathname}:${location.search}:${stateCode}:${Boolean(state?.autoAnalyze)}`;
    if (lastHandledNavigationKeyRef.current === navKey) {
      return;
    }
    lastHandledNavigationKeyRef.current = navKey;
    setDeepLinkFallbackNotice(null);
    const stockName = typeof state?.stockName === 'string' ? state.stockName.trim() : '';
    if (stockCode) {
      setQuery(stockCode);
    }
    navigate(location.pathname, { replace: true, state: null });
    if (state?.autoAnalyze && stockCode) {
      cancelPendingDeepLink();
      handleSubmitAnalysis(stockCode, stockName || undefined, 'import', state.skills);
      return;
    }
    if (activeDeepLinkFetchIdRef.current !== null) {
      activeDeepLinkFetchIdRef.current = null;
      cancelPendingReportSelection();
    }
    if (queryRecordId !== undefined) {
      lockEmptyReportScope();
    } else {
      unlockEmptyReportScope();
    }
    const token = ++deepLinkRequestSeqRef.current;
    fallbackExcludedIdsByTokenRef.current = { token, ids: new Set() };
    setPendingDeepLink({
      code: stockCode,
      recordId: queryRecordId,
      expectedQueryId,
      expectedCreatedAt,
      token,
    });
  }, [
    cancelPendingDeepLink,
    cancelPendingReportSelection,
    handleSubmitAnalysis,
    location.key,
    location.pathname,
    location.search,
    location.state,
    lockEmptyReportScope,
    navigate,
    setQuery,
    unlockEmptyReportScope,
  ]);

  useEffect(() => {
    if (!pendingDeepLink || pendingDeepLink.recordId === undefined || !isStockIndexReady) {
      return undefined;
    }

    const {
      code: rawCode,
      recordId,
      expectedQueryId,
      expectedCreatedAt,
      token: requestToken,
    } = pendingDeepLink;
    const trimmedCode = rawCode.trim();
    const hasStockFilter = trimmedCode.length > 0;
    const hasValidFallbackStock = hasStockFilter && trimmedCode.toUpperCase() !== 'MARKET';
    let isCanceled = false;
    let localFetchId: number | null = null;

    setSamplePreviewOpen(false);
    clearMarketReviewState();
    const fetchId = ++deepLinkFetchSeqRef.current;
    localFetchId = fetchId;
    activeDeepLinkFetchIdRef.current = fetchId;

    void (async () => {
      let outcome: Awaited<ReturnType<typeof selectHistoryItem>>;
      try {
        outcome = await selectHistoryItem(recordId, {
          isUserInitiated: true,
          pinSnapshot: true,
          suppressError: true,
          shouldCommit: () => isHomePageMountedRef.current && !isCanceled && requestToken === deepLinkRequestSeqRef.current,
          validateReport: (report) => {
            if (report.meta.id !== recordId) {
              return false;
            }
            if (hasStockFilter && !doesReportMatchDeepLinkStock(trimmedCode, report)) {
              return false;
            }
            return doesReportMatchDeepLinkSnapshot({ expectedQueryId, expectedCreatedAt }, report);
          },
        });
      } finally {
        if (activeDeepLinkFetchIdRef.current === fetchId) {
          activeDeepLinkFetchIdRef.current = null;
        }
      }

      if (isCanceled || !isHomePageMountedRef.current || requestToken !== deepLinkRequestSeqRef.current) {
        return;
      }

      if (outcome.status === 'selected') {
        setDeepLinkFallbackNotice(null);
        setPendingDeepLink(null);
        return;
      }

      const startRecordFallback = (
        noticeKind: DeepLinkFallbackNotice['kind'],
        excludeRequestedRecordId: boolean,
      ) => {
        clearSelectedReport({ lockEmptyScope: true });
        if (excludeRequestedRecordId) {
          if (fallbackExcludedIdsByTokenRef.current.token !== requestToken) {
            fallbackExcludedIdsByTokenRef.current = { token: requestToken, ids: new Set([recordId]) };
          } else {
            fallbackExcludedIdsByTokenRef.current.ids.add(recordId);
          }
        }
        if (hasValidFallbackStock) {
          setDeepLinkFallbackNotice(
            noticeKind === 'stock_mismatch'
              ? { kind: 'stock_mismatch', recordId, stockCode: trimmedCode, resolution: 'loading' }
              : { kind: noticeKind, recordId, stockCode: trimmedCode, resolution: 'loading' },
          );
          setPendingDeepLink({
            code: trimmedCode,
            fallbackFromRecordId: true,
            excludedRecordIds: excludeRequestedRecordId ? [recordId] : undefined,
            token: requestToken,
          });
          return;
        }
        setDeepLinkFallbackNotice(
          noticeKind === 'stock_mismatch'
            ? { kind: 'stock_mismatch', recordId, stockCode: trimmedCode, resolution: 'none' }
            : { kind: noticeKind, recordId, resolution: 'none' },
        );
        setPendingDeepLink(null);
      };

      if (outcome.status === 'rejected') {
        if (outcome.report.meta.id !== recordId) {
          startRecordFallback('unavailable', true);
          return;
        }
        const isStockMismatch = hasStockFilter && !doesReportMatchDeepLinkStock(trimmedCode, outcome.report);
        if (isStockMismatch) {
          startRecordFallback('stock_mismatch', true);
          return;
        }
        startRecordFallback('snapshot_mismatch', false);
        return;
      }

      if (outcome.status === 'failed') {
        startRecordFallback('unavailable', true);
      }
    })();

    return () => {
      isCanceled = true;
      if (localFetchId !== null && activeDeepLinkFetchIdRef.current === localFetchId) {
        activeDeepLinkFetchIdRef.current = null;
        cancelPendingReportSelection();
      }
    };
  }, [
    cancelPendingReportSelection,
    clearMarketReviewState,
    clearSelectedReport,
    doesReportMatchDeepLinkStock,
    isStockIndexReady,
    pendingDeepLink,
    selectHistoryItem,
  ]);

  useEffect(() => {
    if (
      !pendingDeepLink
      || pendingDeepLink.recordId !== undefined
      || !pendingDeepLink.fallbackFromRecordId
      || !isStockIndexReady
    ) {
      return undefined;
    }

    const rawCode = pendingDeepLink.code.trim();
    const requestToken = pendingDeepLink.token;
    if (!rawCode || rawCode.toUpperCase() === 'MARKET') {
      clearSelectedReport({ lockEmptyScope: true });
      setPendingDeepLink(null);
      return undefined;
    }

    const resolvedIndexCanonical = resolveRegisteredIndexCanonical(effectiveIndexRegistry, rawCode);
    const isFallbackIndexOnly = isStockIndexFallback && FALLBACK_INDEX_ONLY_CODE_RE.test(rawCode);
    const isFallbackExchangeQualified = isStockIndexFallback && FALLBACK_EXCHANGE_QUALIFIED_CODE_RE.test(rawCode);
    const normalizedStockLookup = canonicalizeStockLookupForDeepLink(
      rawCode,
      stockIndexItems,
      isStockIndexFallback,
    );
    const lookupCode = resolvedIndexCanonical
      ?? (isFallbackIndexOnly ? canonicalizeFallbackIndexCode(rawCode) : (
        isFallbackExchangeQualified && !/^ss\.?\d{5,6}$/i.test(rawCode)
          ? rawCode
          : normalizedStockLookup
      ));
    if (!lookupCode || lookupCode.toUpperCase() === 'MARKET') {
      clearSelectedReport({ lockEmptyScope: true });
      setDeepLinkFallbackNotice((prev) => (prev ? { ...prev, resolution: 'empty' } : prev));
      setPendingDeepLink(null);
      return undefined;
    }

    if (fallbackExcludedIdsByTokenRef.current.token !== requestToken) {
      fallbackExcludedIdsByTokenRef.current = {
        token: requestToken,
        ids: new Set(pendingDeepLink.excludedRecordIds ?? []),
      };
    } else {
      for (const id of pendingDeepLink.excludedRecordIds ?? []) {
        fallbackExcludedIdsByTokenRef.current.ids.add(id);
      }
    }
    const excludedIds = fallbackExcludedIdsByTokenRef.current.ids;

    const doesFallbackIndexCandidateMatch = (candidateCode: string): boolean => {
      const requestedCanonical = resolvedIndexCanonical ?? canonicalizeFallbackIndexCode(rawCode);
      const candidateCanonical = resolveRegisteredIndexCanonical(effectiveIndexRegistry, candidateCode)
        ?? canonicalizeFallbackIndexCode(candidateCode);
      return Boolean(requestedCanonical) && requestedCanonical === candidateCanonical;
    };

    const matchesFallbackCandidate = (
      item: { stockCode: string; reportType?: string | null; assetType?: AssetAwareAssetType | null },
      allowSingleBackendMatch = false,
    ): boolean => {
      if (item.stockCode === 'MARKET' || item.reportType === 'market_review') {
        return false;
      }
      if (doesTargetMatchDeepLinkStock(rawCode, item)) {
        return true;
      }
      if (isFallbackIndexOnly) {
        return item.assetType === 'index' && doesFallbackIndexCandidateMatch(item.stockCode);
      }
      if (isFallbackExchangeQualified && !resolvedIndexCanonical) {
        if (item.assetType === 'index') {
          return doesFallbackIndexCandidateMatch(item.stockCode);
        }
        if (allowSingleBackendMatch) {
          return getStockCodeKey(item.stockCode, item.assetType) === getStockCodeKey(normalizedStockLookup, 'stock');
        }
      }
      return false;
    };

    let isCanceled = false;
    let localFetchId: number | null = null;
    const abortController = new AbortController();

    void (async () => {
      const candidatesById = new Map<number, { id: number; timestamp?: string }>();
      const mergeLocalFallbackCandidates = () => {
        const storeState = useStockPoolStore.getState();
        for (const item of storeState.historyItems) {
          if (!excludedIds.has(item.id) && !candidatesById.has(item.id) && matchesFallbackCandidate(item)) {
            candidatesById.set(item.id, { id: item.id, timestamp: item.createdAt });
          }
        }
        for (const item of storeState.stockBarItems) {
          if (!excludedIds.has(item.id) && !candidatesById.has(item.id) && matchesFallbackCandidate(item)) {
            candidatesById.set(item.id, { id: item.id, timestamp: item.lastAnalysisTime });
          }
        }
      };

      const queryCodes = buildDeepLinkHistoryQueryCodes(rawCode, lookupCode, {
        isIndex: Boolean(resolvedIndexCanonical) || isFallbackIndexOnly,
        includeCommonLegacyAliases: true,
      });
      const settledResponses = await Promise.allSettled(
        queryCodes.map((code) => historyApi.getList({ stockCode: code, limit: 20 }, { signal: abortController.signal })),
      );
      if (isCanceled || !isHomePageMountedRef.current || requestToken !== deepLinkRequestSeqRef.current) {
        return;
      }

      for (const result of settledResponses) {
        if (result.status !== 'fulfilled') {
          continue;
        }
        const responseItems = result.value.items;
        const singleReturnedItem = responseItems.length === 1;
        for (const item of responseItems) {
          if (excludedIds.has(item.id)) {
            continue;
          }
          if (!matchesFallbackCandidate(item, singleReturnedItem)) {
            continue;
          }
          const existing = candidatesById.get(item.id);
          if (!existing || (!existing.timestamp && item.createdAt)) {
            candidatesById.set(item.id, { id: item.id, timestamp: item.createdAt });
          }
        }
      }

      mergeLocalFallbackCandidates();
      const candidateIds = Array.from(candidatesById.values())
        .sort(compareLocalCandidatesRecency)
        .map((entry) => entry.id);

      for (const candidateId of candidateIds) {
        if (excludedIds.has(candidateId)) {
          continue;
        }
        if (isCanceled || !isHomePageMountedRef.current || requestToken !== deepLinkRequestSeqRef.current) {
          return;
        }
        setSamplePreviewOpen(false);
        clearMarketReviewState();
        const fetchId = ++deepLinkFetchSeqRef.current;
        localFetchId = fetchId;
        activeDeepLinkFetchIdRef.current = fetchId;
        let outcome: Awaited<ReturnType<typeof selectHistoryItem>>;
        try {
          outcome = await selectHistoryItem(candidateId, {
            isUserInitiated: true,
            suppressError: true,
            shouldCommit: () => isHomePageMountedRef.current && !isCanceled && requestToken === deepLinkRequestSeqRef.current,
            validateReport: (report) => (
              report.meta.id === candidateId
              && !excludedIds.has(report.meta.id)
              && doesReportMatchDeepLinkStock(rawCode, report)
            ),
          });
        } finally {
          if (activeDeepLinkFetchIdRef.current === fetchId) {
            activeDeepLinkFetchIdRef.current = null;
          }
          if (localFetchId === fetchId) {
            localFetchId = null;
          }
        }

        if (isCanceled || !isHomePageMountedRef.current || requestToken !== deepLinkRequestSeqRef.current) {
          return;
        }
        if (outcome.status === 'selected') {
          setDeepLinkFallbackNotice((prev) => (prev ? { ...prev, resolution: 'resolved' } : prev));
          setPendingDeepLink(null);
          return;
        }
        excludedIds.add(candidateId);
      }

      if (!isCanceled && isHomePageMountedRef.current && requestToken === deepLinkRequestSeqRef.current) {
        clearSelectedReport({ lockEmptyScope: true });
        setDeepLinkFallbackNotice((prev) => (prev ? { ...prev, resolution: 'empty' } : prev));
        setPendingDeepLink(null);
      }
    })();

    return () => {
      isCanceled = true;
      abortController.abort();
      if (localFetchId !== null && activeDeepLinkFetchIdRef.current === localFetchId) {
        activeDeepLinkFetchIdRef.current = null;
        cancelPendingReportSelection();
      }
    };
  }, [
    cancelPendingReportSelection,
    clearMarketReviewState,
    clearSelectedReport,
    doesReportMatchDeepLinkStock,
    doesTargetMatchDeepLinkStock,
    effectiveIndexRegistry,
    isStockIndexFallback,
    isStockIndexReady,
    pendingDeepLink,
    selectHistoryItem,
    stockIndexItems,
  ]);

  useEffect(() => {
    if (
      !pendingDeepLink
      || pendingDeepLink.recordId !== undefined
      || pendingDeepLink.fallbackFromRecordId
      || pendingDeepLink.resolvedStockRecordId !== undefined
      || !isStockIndexReady
      || !isHistoryInitialLoadSettled
      || !isStockBarInitialLoadSettled
      || isLoadingHistory
      || isLoadingStockBar
    ) {
      return undefined;
    }

    const rawCode = pendingDeepLink.code.trim();
    const requestToken = pendingDeepLink.token;
    if (!rawCode || rawCode.toUpperCase() === 'MARKET') {
      setPendingDeepLink(null);
      return undefined;
    }

    const foldedRawCode = rawCode.toLowerCase();
    const resolvedIndexCanonical = resolveRegisteredIndexCanonical(effectiveIndexRegistry, rawCode);
    const isFallbackExchangeQualified = isStockIndexFallback && FALLBACK_EXCHANGE_QUALIFIED_CODE_RE.test(rawCode);
    const isFallbackIndexOnly = isStockIndexFallback && FALLBACK_INDEX_ONLY_CODE_RE.test(rawCode);
    const normalizedStockLookup = canonicalizeStockLookupForDeepLink(
      rawCode,
      stockIndexItems,
      isStockIndexFallback,
    );
    const identity = isFallbackExchangeQualified && !resolvedIndexCanonical
      ? null
      : (
        resolvedIndexCanonical
          ? { key: resolvedIndexCanonical, assetType: 'index' as const }
          : getWatchlistCodeIdentity(normalizedStockLookup || rawCode)
      );
    const targetKey = identity?.key ?? '';
    if (!(isFallbackExchangeQualified && !resolvedIndexCanonical) && (!targetKey || targetKey === 'MARKET')) {
      setPendingDeepLink(null);
      return undefined;
    }

    const doesFallbackIndexCandidateMatch = (candidateCode: string): boolean => {
      const requestedCanonical = resolvedIndexCanonical ?? canonicalizeFallbackIndexCode(rawCode);
      const candidateCanonical = resolveRegisteredIndexCanonical(effectiveIndexRegistry, candidateCode)
        ?? canonicalizeFallbackIndexCode(candidateCode);
      return Boolean(requestedCanonical) && requestedCanonical === candidateCanonical;
    };

    const matchesDeepLinkRecord = (
      item: { stockCode: string; reportType?: string | null; assetType?: AssetAwareAssetType | null },
      allowSingleBackendMatch = false,
    ): boolean => {
      if (item.stockCode === 'MARKET' || item.reportType === 'market_review') {
        return false;
      }
      if (
        (!isFallbackExchangeQualified || Boolean(resolvedIndexCanonical))
        && doesTargetMatchDeepLinkStock(rawCode, item)
      ) {
        return true;
      }
      if (isFallbackIndexOnly) {
        if (item.assetType !== 'index') {
          return false;
        }
        return item.stockCode.trim().toLowerCase() === foldedRawCode || doesFallbackIndexCandidateMatch(item.stockCode);
      }
      if (isFallbackExchangeQualified) {
        if (item.assetType === 'index') {
          return item.stockCode.trim().toLowerCase() === foldedRawCode || doesFallbackIndexCandidateMatch(item.stockCode);
        }
        if (allowSingleBackendMatch) {
          return getStockCodeKey(item.stockCode, item.assetType) === getStockCodeKey(normalizedStockLookup || rawCode, 'stock');
        }
        return false;
      }
      return getStockCodeKey(item.stockCode, item.assetType) === targetKey;
    };

    let isCanceled = false;
    const abortController = new AbortController();

    const commitResolvedCandidate = (recordId: number | undefined, allowSingleBackendMatch = false) => {
      if (isCanceled || !isHomePageMountedRef.current || requestToken !== deepLinkRequestSeqRef.current) {
        return;
      }
      if (recordId === undefined) {
        setPendingDeepLink(null);
        return;
      }
      setSamplePreviewOpen(false);
      clearMarketReviewState();
      if (
        selectedReportIdRef.current === recordId
        && selectedReportRef.current
        && matchesDeepLinkRecord(
          {
            stockCode: selectedReportRef.current.meta.stockCode,
            reportType: selectedReportRef.current.meta.reportType,
            assetType: selectedReportRef.current.meta.assetType,
          },
          allowSingleBackendMatch,
        )
      ) {
        cancelPendingReportSelection();
        setPendingDeepLink(null);
        return;
      }
      setPendingDeepLink({
        code: rawCode,
        resolvedStockRecordId: recordId,
        resolvedAllowSingleBackendMatch: allowSingleBackendMatch,
        token: requestToken,
      });
    };

    let localBestCandidate: { id: number; timestamp?: string } | undefined;
    const considerLocalCandidate = (id: number, timestamp?: string) => {
      const candidate = { id, timestamp };
      if (!localBestCandidate || compareLocalCandidatesRecency(localBestCandidate, candidate) > 0) {
        localBestCandidate = candidate;
      }
    };

    for (const item of stockBarItems) {
      if (matchesDeepLinkRecord(item)) {
        considerLocalCandidate(item.id, item.lastAnalysisTime);
      }
    }
    for (const item of historyItems) {
      if (!matchesDeepLinkRecord(item)) {
        continue;
      }
      considerLocalCandidate(item.id, item.createdAt);
    }
    const localMatchedId = localBestCandidate?.id;

    const lookupCode = resolvedIndexCanonical
      ?? (
        isFallbackExchangeQualified && !/^ss\.?\d{5,6}$/i.test(rawCode)
          ? rawCode
          : (identity?.assetType === 'index' ? identity.key : (normalizedStockLookup || rawCode))
      );

    const queryCodes = buildDeepLinkHistoryQueryCodes(rawCode, lookupCode, {
      isIndex: Boolean(resolvedIndexCanonical) || identity?.assetType === 'index',
      includeCommonLegacyAliases: true,
    });

    if (localMatchedId !== undefined && !stockBarRefreshFailed && queryCodes.length === 1) {
      commitResolvedCandidate(localMatchedId, false);
      return () => {
        isCanceled = true;
        abortController.abort();
      };
    }

    void (async () => {
      const settledResponses = await Promise.allSettled(
        queryCodes.map((code) => historyApi.getList({ stockCode: code, limit: 1 }, { signal: abortController.signal })),
      );
      if (isCanceled || !isHomePageMountedRef.current || requestToken !== deepLinkRequestSeqRef.current) {
        return;
      }
      let hasFulfilled = false;
      let remoteBestCandidate: { id: number; timestamp?: string; allowSingleBackendMatch: boolean } | undefined;
      for (const result of settledResponses) {
        if (result.status !== 'fulfilled') {
          continue;
        }
        hasFulfilled = true;
        const responseItems = result.value.items;
        const singleReturnedItem = responseItems.length === 1;
        for (const item of responseItems) {
          if (!matchesDeepLinkRecord(item, singleReturnedItem)) {
            continue;
          }
          const candidate = {
            id: item.id,
            timestamp: item.createdAt,
            allowSingleBackendMatch: singleReturnedItem,
          };
          if (!remoteBestCandidate || compareLocalCandidatesRecency(remoteBestCandidate, candidate) > 0) {
            remoteBestCandidate = candidate;
          }
        }
      }
      if (!hasFulfilled) {
        commitResolvedCandidate(localMatchedId, false);
        return;
      }
      const resolvedCandidate = localBestCandidate && remoteBestCandidate
        ? (compareLocalCandidatesRecency(localBestCandidate, remoteBestCandidate) <= 0 ? localBestCandidate : remoteBestCandidate)
        : (remoteBestCandidate ?? localBestCandidate);
      commitResolvedCandidate(
        resolvedCandidate?.id,
        Boolean(
          remoteBestCandidate
          && resolvedCandidate === remoteBestCandidate
          && remoteBestCandidate.allowSingleBackendMatch,
        ),
      );
    })();

    return () => {
      isCanceled = true;
      abortController.abort();
    };
  }, [
    cancelPendingReportSelection,
    clearMarketReviewState,
    doesTargetMatchDeepLinkStock,
    effectiveIndexRegistry,
    getWatchlistCodeIdentity,
    historyItems,
    isHistoryInitialLoadSettled,
    isLoadingHistory,
    isLoadingStockBar,
    isStockBarInitialLoadSettled,
    isStockIndexFallback,
    isStockIndexReady,
    pendingDeepLink,
    stockBarItems,
    stockBarRefreshFailed,
    stockIndexItems,
  ]);

  useEffect(() => {
    if (
      !pendingDeepLink
      || pendingDeepLink.recordId !== undefined
      || pendingDeepLink.fallbackFromRecordId
      || pendingDeepLink.resolvedStockRecordId === undefined
      || !isStockIndexReady
    ) {
      return undefined;
    }

    const rawCode = pendingDeepLink.code.trim();
    const recordId = pendingDeepLink.resolvedStockRecordId;
    const allowSingleBackendMatch = Boolean(pendingDeepLink.resolvedAllowSingleBackendMatch);
    const requestToken = pendingDeepLink.token;
    const resolvedIndexCanonical = resolveRegisteredIndexCanonical(effectiveIndexRegistry, rawCode);
    const isFallbackExchangeQualified = isStockIndexFallback && FALLBACK_EXCHANGE_QUALIFIED_CODE_RE.test(rawCode);
    const isFallbackIndexOnly = isStockIndexFallback && FALLBACK_INDEX_ONLY_CODE_RE.test(rawCode);
    const normalizedStockLookup = canonicalizeStockLookupForDeepLink(
      rawCode,
      stockIndexItems,
      isStockIndexFallback,
    );

    let isCanceled = false;
    let localFetchId: number | null = null;
    setSamplePreviewOpen(false);
    clearMarketReviewState();

    const doesReportMatchResolvedTarget = (report: AnalysisReport): boolean => {
      if (doesReportMatchDeepLinkStock(rawCode, report)) {
        return true;
      }
      if (!allowSingleBackendMatch) {
        return false;
      }
      const doesReportMatchFallbackIndex = () => {
        if (report.meta.assetType !== 'index') {
          return false;
        }
        const requestedCanonical = resolvedIndexCanonical ?? canonicalizeFallbackIndexCode(rawCode);
        const candidateCanonical = resolveRegisteredIndexCanonical(effectiveIndexRegistry, report.meta.stockCode)
          ?? canonicalizeFallbackIndexCode(report.meta.stockCode);
        return Boolean(requestedCanonical) && requestedCanonical === candidateCanonical;
      };
      if (isFallbackIndexOnly) {
        return doesReportMatchFallbackIndex();
      }
      if (isFallbackExchangeQualified && !resolvedIndexCanonical) {
        if (report.meta.assetType === 'index') {
          return doesReportMatchFallbackIndex();
        }
        return getStockCodeKey(report.meta.stockCode, report.meta.assetType)
          === getStockCodeKey(normalizedStockLookup || rawCode, 'stock');
      }
      return false;
    };

    const fetchId = ++deepLinkFetchSeqRef.current;
    localFetchId = fetchId;
    activeDeepLinkFetchIdRef.current = fetchId;

    void (async () => {
      try {
        const outcome = await selectHistoryItem(recordId, {
          isUserInitiated: true,
          shouldCommit: () => isHomePageMountedRef.current && !isCanceled && requestToken === deepLinkRequestSeqRef.current,
          validateReport: (report) => report.meta.id === recordId && doesReportMatchResolvedTarget(report),
        });
        if (
          outcome.status === 'rejected'
          && !isCanceled
          && isHomePageMountedRef.current
          && requestToken === deepLinkRequestSeqRef.current
          && (
            !selectedReportRef.current
            || selectedReportIdRef.current === recordId
            || !doesReportMatchResolvedTarget(selectedReportRef.current)
          )
        ) {
          clearSelectedReport({ lockEmptyScope: true });
        }
      } finally {
        if (activeDeepLinkFetchIdRef.current === fetchId) {
          activeDeepLinkFetchIdRef.current = null;
        }
        if (localFetchId === fetchId) {
          localFetchId = null;
        }
      }
      if (!isCanceled && isHomePageMountedRef.current && requestToken === deepLinkRequestSeqRef.current) {
        setPendingDeepLink(null);
      }
    })();

    return () => {
      isCanceled = true;
      if (localFetchId !== null && activeDeepLinkFetchIdRef.current === localFetchId) {
        activeDeepLinkFetchIdRef.current = null;
        cancelPendingReportSelection();
      }
    };
  }, [
    cancelPendingReportSelection,
    clearMarketReviewState,
    clearSelectedReport,
    doesReportMatchDeepLinkStock,
    effectiveIndexRegistry,
    isStockIndexFallback,
    isStockIndexReady,
    pendingDeepLink,
    selectHistoryItem,
    stockIndexItems,
  ]);

  const handleAskFollowUp = useCallback(() => {
    if (selectedReport?.meta.id === undefined || selectedReport.meta.reportType === 'market_review') {
      return;
    }

    const code = selectedReport.meta.stockCode;
    const name = selectedReport.meta.stockName;
    const rid = selectedReport.meta.id;
    navigate(`/chat?stock=${encodeURIComponent(code)}&name=${encodeURIComponent(name)}&recordId=${rid}`);
  }, [navigate, selectedReport]);

  const handleReanalyze = useCallback(() => {
    if (!selectedReport || selectedReport.meta.reportType === 'market_review') {
      return;
    }

    cancelPendingDeepLink();
    setDeepLinkFallbackNotice(null);
    void submitAnalysis({
      stockCode: selectedReport.meta.stockCode,
      stockName: selectedReport.meta.stockName,
      assetType: selectedReport.meta.assetType,
      originalQuery: selectedReport.meta.stockCode,
      selectionSource: 'manual',
      forceRefresh: true,
      skills: selectedAnalysisSkills,
    });
  }, [cancelPendingDeepLink, selectedAnalysisSkills, selectedReport, submitAnalysis]);

  const openTaskRunFlow = useCallback((task: TaskInfo) => {
    const stock = task.stockName || task.stockCode || task.taskId;
    setRunFlowDrawer({
      open: true,
      source: { type: 'task', taskId: task.taskId },
      title: t('runFlow.taskDrawerTitle', { stock }),
    });
  }, [t]);

  const openHistoryRunFlow = useCallback((recordId: number) => {
    const meta = selectedReport?.meta.id === recordId ? selectedReport.meta : null;
    const stock = meta?.stockName || meta?.stockCode || String(recordId);
    setRunFlowDrawer({
      open: true,
      source: { type: 'history', recordId },
      title: t('runFlow.historyDrawerTitle', { stock }),
    });
  }, [selectedReport, t]);

  const closeRunFlowDrawer = useCallback(() => {
    setRunFlowDrawer({ open: false });
  }, []);

  const pollMarketReviewStatus = useCallback(
    async (taskId: string) => {
      stopMarketReviewPolling();
      setMarketReviewCompletedTaskId(null);
      const pollSessionId = marketReviewPollSessionRef.current;
      marketReviewPollSeqRef.current = 0;
      marketReviewAppliedSeqRef.current = 0;
      marketReviewMaxProgressRef.current = null;

      const maxAttempts = 120;
      const intervalMs = 2000;
      let attempts = 0;
      let inFlightRequests = 0;
      let attemptLimitReached = false;

      const isActivePollSession = () => pollSessionId === marketReviewPollSessionRef.current;

      const poll = async (): Promise<boolean> => {
        if (!isActivePollSession()) {
          return false;
        }

        if (attempts >= maxAttempts) {
          attemptLimitReached = true;
          if (inFlightRequests > 0) {
            return true;
          }
          stopMarketReviewPolling();
          setMarketReviewCompletedTaskId(null);
          setMarketReviewReport(null);
          setMarketReviewPayload(null);
          setMarketReviewNotice({
            variant: 'danger',
            title: translateRef.current('home.marketReviewTimeout'),
            message: translateRef.current('home.marketReviewTimeoutMessage'),
          });
          scrollMarketReviewFeedbackIntoView();
          return false;
        }

        attempts += 1;
        inFlightRequests += 1;
        const pollSeq = ++marketReviewPollSeqRef.current;
        try {
          const status = await analysisApi.getStatus(taskId);
          inFlightRequests -= 1;
          if (!isActivePollSession()) {
            return false;
          }
          const translate = translateRef.current;

          if (status.status === 'pending' || status.status === 'processing') {
            const responseProgress = typeof status.progress === 'number' && Number.isFinite(status.progress)
              ? status.progress
              : null;
            const maxProgress = marketReviewMaxProgressRef.current;
            if (
              pollSeq < marketReviewAppliedSeqRef.current
              || (responseProgress !== null && maxProgress !== null && responseProgress < maxProgress)
            ) {
              return true;
            }

            marketReviewAppliedSeqRef.current = pollSeq;
            if (responseProgress !== null) {
              marketReviewMaxProgressRef.current = maxProgress === null
                ? responseProgress
                : Math.max(maxProgress, responseProgress);
            }

            setMarketReviewCompletedTaskId(null);
            setMarketReviewReport(null);
            setMarketReviewPayload(null);
            const progress = responseProgress !== null
              ? `${responseProgress}%`
              : translate('home.progressActive');
            const stageMessage = localizeMarketReviewStageMessage(
              status.message,
              uiLanguageRef.current,
            );
            let noticeMessage: string;
            if (status.region && stageMessage) {
              noticeMessage = translate('home.taskStatusWithRegionAndMessage', {
                status: status.status,
                progress,
                message: stageMessage,
                region: status.region,
              });
            } else if (status.region) {
              noticeMessage = translate('home.taskStatusWithRegion', {
                status: status.status,
                progress,
                region: status.region,
              });
            } else if (stageMessage) {
              noticeMessage = translate('home.taskStatusWithMessage', {
                status: status.status,
                progress,
                message: stageMessage,
              });
            } else {
              noticeMessage = translate('home.taskStatus', { status: status.status, progress });
            }
            setMarketReviewNotice({
              variant: 'warning',
              title: translate('home.marketReviewInProgress'),
              message: noticeMessage,
            });
            return true;
          }

          if (status.status === 'completed') {
            stopMarketReviewPolling();
            const marketReviewText = typeof status.marketReviewReport === 'string'
              ? status.marketReviewReport.trim()
              : '';
            const normalizedTaskId = taskId.trim();
            setMarketReviewCompletedTaskId(marketReviewText && normalizedTaskId ? normalizedTaskId : null);
            setMarketReviewReport(marketReviewText || null);
            setMarketReviewPayload(status.marketReviewPayload ?? null);
            setMarketReviewNotice({
              variant: 'success',
              title: translate('home.marketReviewCompleted'),
              message: marketReviewText ? translate('home.marketReviewCompletedWithReport') : translate('home.marketReviewCompletedWithoutReport'),
            });
            setMarketReviewError(null);
            await refreshMarketReviewHistory(true);
            scrollMarketReviewFeedbackIntoView();
            return false;
          }

          if (status.status === 'failed') {
            stopMarketReviewPolling();
            setMarketReviewCompletedTaskId(null);
            setMarketReviewReport(null);
            setMarketReviewPayload(null);
            setMarketReviewError(
              getParsedApiError({
                response: {
                  status: 500,
                  data: {
                    error: 'market_review_failed',
                    message: status.error || translate('home.marketReviewFailed'),
                  },
                },
              }),
            );
            setMarketReviewNotice(null);
            scrollMarketReviewFeedbackIntoView();
            return false;
          }

          stopMarketReviewPolling();
          setMarketReviewCompletedTaskId(null);
          setMarketReviewReport(null);
          setMarketReviewPayload(null);
          setMarketReviewNotice({
            variant: 'danger',
            title: translate('home.marketReviewUnknownStatus'),
            message: translate('home.unknownTaskStatus', { status: status.status }),
          });
          scrollMarketReviewFeedbackIntoView();
          return false;
        } catch (err: unknown) {
          inFlightRequests -= 1;
          if (!isActivePollSession()) {
            return false;
          }
          const parsed = getParsedApiError(err);
          if (attemptLimitReached && inFlightRequests === 0) {
            stopMarketReviewPolling();
            setMarketReviewCompletedTaskId(null);
            setMarketReviewReport(null);
            setMarketReviewPayload(null);
            setMarketReviewError(parsed);
            setMarketReviewNotice(null);
            scrollMarketReviewFeedbackIntoView();
            return false;
          }
          return true;
        }
      };

      if (await poll()) {
        if (!isActivePollSession()) {
          return;
        }
        marketReviewPollTimer.current = window.setInterval(() => {
          if (!isActivePollSession()) {
            return;
          }
          void poll().then((shouldContinue) => {
            if (!shouldContinue && isActivePollSession()) {
              stopMarketReviewPolling();
            }
          });
        }, intervalMs);
      }
    },
    [refreshMarketReviewHistory, scrollMarketReviewFeedbackIntoView, stopMarketReviewPolling],
  );

  const handleTriggerMarketReview = useCallback(async () => {
    cancelPendingDeepLink();
    setDeepLinkFallbackNotice(null);
    setSamplePreviewOpen(false);
    setIsSubmittingMarketReview(true);
    setMarketReviewError(null);
    scrollMarketReviewFeedbackIntoView();
    try {
      const result = await analysisApi.triggerMarketReview({
        sendNotification: notify,
        regions: marketReviewRegionOverride,
      });
      stopMarketReviewPolling();
      setMarketReviewNotice(null);
      setMarketReviewCompletedTaskId(null);
      setMarketReviewReport(null);
      setMarketReviewPayload(null);
      setMarketReviewNotice({
        variant: 'success',
        title: translateRef.current('home.marketReviewSubmitted'),
        message: translateRef.current('home.marketReviewSubmittedWithRegion', {
          message: localizeMarketReviewStageMessage(result.message, uiLanguageRef.current),
          region: result.region,
        }),
      });
      scrollMarketReviewFeedbackIntoView();

      if (result.taskId) {
        await pollMarketReviewStatus(result.taskId);
      }
    } catch (err: unknown) {
      setMarketReviewError(getParsedApiError(err));
      scrollMarketReviewFeedbackIntoView();
    } finally {
      setIsSubmittingMarketReview(false);
    }
  }, [
    cancelPendingDeepLink,
    marketReviewRegionOverride,
    notify,
    pollMarketReviewStatus,
    scrollMarketReviewFeedbackIntoView,
    stopMarketReviewPolling,
  ]);

  const todayDateKey = getTodayInShanghai();
  useEffect(() => {
    if (sidebarWorkspaceTab !== 'today') {
      return undefined;
    }

    let active = true;
    setIsLoadingTodayAnalysisItems(true);
    setTodayAnalysisLoadFailed(false);
    void getTodayAnalysisItems(todayDateKey)
      .then((items) => {
        if (active) {
          setTodayHistoryItems(items);
          setTodayAnalysisLoadFailed(false);
        }
      })
      .catch(() => {
        if (active) {
          setTodayHistoryItems([]);
          setTodayAnalysisLoadFailed(true);
        }
      })
      .finally(() => {
        if (active) {
          setIsLoadingTodayAnalysisItems(false);
        }
      });

    return () => {
      active = false;
    };
  }, [sidebarWorkspaceTab, todayAnalysisRefreshVersion, todayDateKey]);

  const activeTaskByCode = useMemo(() => {
    const tasksByCode = new Map<string, TaskInfo>();
    for (const task of activeTasks) {
      if (!['pending', 'processing', 'cancel_requested'].includes(task.status)) {
        continue;
      }
      if (task.reportType === 'market_review') {
        continue;
      }
      const key = getStockCodeKey(task.stockCode, task.assetType);
      if (key) {
        tasksByCode.set(key, task);
      }
    }
    return tasksByCode;
  }, [activeTasks]);

  const watchlistRows = useMemo<HomeWatchlistRow[]>(() => (
    watchlistState.watchlistCodes.map((code) => {
      const identity = getWatchlistCodeIdentity(code);
      const key = identity.key;
      const latestItemCandidate = key
        ? stockBarItemByCode.get(key) ?? watchlistHistoryItemsByCode.get(key)
        : undefined;
      const isMissingFromStockBar = Boolean(key && !stockBarItemByCode.has(key));
      const hasPendingHistoryLookup = Boolean(
        isMissingFromStockBar
        && (
          !canLookupWatchlistHistory
          ||
          watchlistHistoryLookupState.signature !== watchlistMissingHistorySignature
          || !watchlistHistoryLookupState.settledKeys.has(key)
        ),
      );
      const hasFailedHistoryLookup = Boolean(
        isMissingFromStockBar
        && canLookupWatchlistHistory
        && watchlistHistoryLookupState.signature === watchlistMissingHistorySignature
        && watchlistHistoryLookupState.failedKeys.has(key)
      );
      const isTodayStatusLoading = Boolean(
        isLoadingStockBar
        || hasPendingHistoryLookup
        || (key && completedTaskRefreshPendingCounts.has(key))
      );
      const isTodayStatusUnknown = Boolean(
        hasFailedHistoryLookup
        || (stockBarRefreshFailed && !hasPendingHistoryLookup)
      );
      const latestItem = isTodayStatusLoading || isTodayStatusUnknown
        ? undefined
        : latestItemCandidate;
      return {
        code,
        assetType: identity.assetType,
        // Registry-derived canonical identity: lets the workspace match a
        // canonical selected report against an alias-form raw watchlist row
        // (e.g. `000016.SH` -> identityKey `sh000016`) without re-parsing.
        identityKey: identity.key,
        latestItem,
        analyzedToday: !isTodayStatusLoading && !isTodayStatusUnknown && getShanghaiDateKey(latestItem?.lastAnalysisTime) === todayDateKey,
        isTodayStatusLoading,
        isTodayStatusUnknown,
        activeTask: key ? activeTaskByCode.get(key) : undefined,
      };
    })
  ), [
    activeTaskByCode,
    canLookupWatchlistHistory,
    completedTaskRefreshPendingCounts,
    isLoadingStockBar,
    stockBarRefreshFailed,
    getWatchlistCodeIdentity,
    stockBarItemByCode,
    todayDateKey,
    watchlistHistoryItemsByCode,
    watchlistHistoryLookupState,
    watchlistMissingHistorySignature,
    watchlistState.watchlistCodes,
  ]);

  const watchlistAnalyzedTodayCount = useMemo(
    () => watchlistRows.filter((row) => row.analyzedToday).length,
    [watchlistRows],
  );

  const pendingWatchlistCodes = useMemo(
    () => watchlistRows
      .filter(isWatchlistRowPendingAnalysis)
      .map((row) => row.code),
    [watchlistRows],
  );

  const watchlistTodayStatusBlocked = useMemo(
    () => watchlistRows.some((row) => row.isTodayStatusLoading || row.isTodayStatusUnknown),
    [watchlistRows],
  );

  const todayAnalysisItems = useMemo(() => {
    const itemsById = new Map<number, StockBarItem>();
    const addItem = (item: StockBarItem) => {
      if (item.stockCode === 'MARKET' || item.reportType === 'market_review') {
        return;
      }
      if (getShanghaiDateKey(item.lastAnalysisTime) !== todayDateKey) {
        return;
      }
      itemsById.set(item.id, item);
    };

    for (const item of todayHistoryItems) {
      addItem(item);
    }

    return Array.from(itemsById.values())
      .sort((left, right) => {
        const leftScore = typeof left.sentimentScore === 'number' ? left.sentimentScore : -1;
        const rightScore = typeof right.sentimentScore === 'number' ? right.sentimentScore : -1;
        if (rightScore !== leftScore) {
          return rightScore - leftScore;
        }
        const leftTime = getShanghaiTimeValue(left.lastAnalysisTime);
        const rightTime = getShanghaiTimeValue(right.lastAnalysisTime);
        return rightTime - leftTime;
      });
  }, [todayDateKey, todayHistoryItems]);

  const handleAnalyzeWatchlist = useCallback(async (mode: WatchlistAnalyzeMode) => {
    // The workspace button is disabled while the registry loads, but keep this
    // guard at the action boundary so no alternate caller can dedupe an index
    // alias with a same-code stock using the temporary fail-open key.
    if (!isStockIndexReady) {
      return;
    }
    if (mode === 'pending' && watchlistTodayStatusBlocked) {
      setBatchAnalyzeStatus({
        variant: 'warning',
        message: t('watchlist.pendingStatusUnavailable'),
      });
      return;
    }

    const sourceCodes = mode === 'pending' ? pendingWatchlistCodes : watchlistState.watchlistCodes;
    const seen = new Set<string>();
    const targetCodes = sourceCodes.filter((code) => {
      const key = getWatchlistCodeKey(code);
      if (!key || seen.has(key)) {
        return false;
      }
      seen.add(key);
      return true;
    });

    if (targetCodes.length === 0) {
      setBatchAnalyzeStatus({
        variant: 'warning',
        message: mode === 'pending' ? t('watchlist.noPendingAnalyze') : t('watchlist.noStocksAnalyze'),
      });
      return;
    }

    setIsBatchAnalyzingWatchlist(true);
    setBatchAnalyzeStatus(null);
    let acceptedCount = 0;
    let duplicateCount = 0;
    let rejectedCount = 0;
    let rejectedReasons: string[] = [];
    let confirmedCodeCount = 0;
    let submissionError: ParsedApiError | null = null;
    const pinToken = useStockPoolStore.getState().captureSubmissionPinToken();
    try {
      for (const chunk of chunkStockCodes(targetCodes)) {
        try {
          const result = await analysisApi.analyzeAsync({
            stockCodes: chunk,
            reportType: 'detailed',
            notify,
            skills: selectedAnalysisSkills,
          });
          if ('accepted' in result) {
            await useStockPoolStore.getState().reconcileSubmissionPinToken(pinToken, [
              ...result.accepted.map((item) => ({
                stockCode: item.stockCode,
                assetType: item.assetType ?? null,
                taskId: item.taskId,
              })),
              ...result.duplicates.map((dup) => ({
                stockCode: dup.stockCode,
                taskId: dup.existingTaskId,
              })),
            ]);
          } else if (chunk.length > 0) {
            const queuedCode = typeof result.message === 'string'
              ? /^分析任务已加入队列:\s*(\S+)\s*$/.exec(result.message.trim())?.[1]
              : undefined;
            const targetCodeForPin = queuedCode ?? chunk[0];
            const isTargetIndex = Boolean(resolveRegisteredIndexCanonical(effectiveIndexRegistry, targetCodeForPin))
              || FALLBACK_INDEX_ONLY_CODE_RE.test(targetCodeForPin);
            await useStockPoolStore.getState().reconcileSubmissionPinToken(pinToken, [
              {
                stockCode: targetCodeForPin,
                assetType: isTargetIndex ? 'index' : 'stock',
                taskId: result.taskId,
              },
            ]);
          }
          const counts = countBatchAccepted(result);
          acceptedCount += counts.accepted;
          duplicateCount += counts.duplicates;
          rejectedCount += counts.rejected;
          if (counts.rejected > 0 && 'rejected' in result && result.rejected) {
            rejectedReasons = rejectedReasons.concat(
              result.rejected.map((entry) => `${entry.stockCode}: ${entry.message}`),
            );
          }
          // accepted + duplicates + rejected is the server's full disposition of
          // this chunk. Rejected entries are an explicit server response (not a
          // short/partial response), so they count toward "confirmed" and must
          // not be mistaken for an incomplete response that halts later chunks.
          const confirmedInChunk = counts.accepted + counts.duplicates + counts.rejected;
          confirmedCodeCount += Math.min(confirmedInChunk, chunk.length);
          if (confirmedInChunk !== chunk.length) {
            submissionError = getParsedApiError(new Error(t('watchlist.batchIncompleteResponse', {
              confirmed: confirmedInChunk,
              requested: chunk.length,
            })));
            break;
          }
        } catch (error: unknown) {
          if (error instanceof DuplicateTaskError && chunk.length === 1) {
            await useStockPoolStore.getState().reconcileSubmissionPinToken(pinToken, [
              { stockCode: error.stockCode, taskId: error.existingTaskId },
            ]);
            duplicateCount += 1;
            confirmedCodeCount += 1;
            continue;
          }
          submissionError = getParsedApiError(error);
          break;
        }
      }

      // Reconcile even after a failed request: a timeout or disconnect may occur
      // after the server has accepted tasks, and earlier chunks may be running.
      await refreshActiveTasks();
      setSidebarWorkspaceTab('watchlist');

      if (submissionError) {
        if (acceptedCount > 0 || duplicateCount > 0 || rejectedCount > 0) {
          const partialKey = rejectedCount > 0
            ? 'watchlist.batchPartiallySubmittedWithRejected'
            : 'watchlist.batchPartiallySubmitted';
          setBatchAnalyzeStatus({
            variant: 'warning',
            message: t(partialKey, {
              accepted: acceptedCount,
              duplicates: duplicateCount,
              rejected: rejectedCount,
              unconfirmed: targetCodes.length - confirmedCodeCount,
              error: submissionError.message || t('watchlist.batchFailed'),
            }),
          });
        } else {
          setBatchAnalyzeStatus({
            variant: 'danger',
            message: submissionError.message || t('watchlist.batchFailed'),
          });
        }
        return;
      }

      if (rejectedCount > 0) {
        setBatchAnalyzeStatus({
          variant: 'warning',
          message: t('watchlist.batchSubmittedWithRejected', {
            accepted: acceptedCount,
            duplicates: duplicateCount,
            rejected: rejectedCount,
            reason: rejectedReasons[0] ?? t('watchlist.batchFailed'),
          }),
        });
        return;
      }

      setBatchAnalyzeStatus({
        variant: acceptedCount > 0 ? 'success' : 'warning',
        message: t('watchlist.batchSubmitted', {
          accepted: acceptedCount,
          duplicates: duplicateCount,
        }),
      });
    } catch (error: unknown) {
      const parsed = getParsedApiError(error);
      setBatchAnalyzeStatus({
        variant: 'danger',
        message: parsed.message || t('watchlist.batchFailed'),
      });
    } finally {
      useStockPoolStore.getState().releaseSubmissionPinToken(pinToken);
      setIsBatchAnalyzingWatchlist(false);
    }
  }, [
    effectiveIndexRegistry,
    getWatchlistCodeKey,
    isStockIndexReady,
    notify,
    pendingWatchlistCodes,
    refreshActiveTasks,
    selectedAnalysisSkills,
    t,
    watchlistTodayStatusBlocked,
    watchlistState.watchlistCodes,
  ]);

  // issue #1661（OR-COM-91cc3feb）：旧个股栏把最近一份大盘复盘注入历史区
  // （MARKET 行），按日列表替换后由日期回看面板固定入口承接，入口不丢。
  const marketReviewEntry = useMemo(() => {
    const latestMarketReview = marketReviewHistoryItems[0];
    if (!latestMarketReview) {
      return null;
    }
    return {
      id: latestMarketReview.id,
      name: latestMarketReview.stockName || t('home.marketReview'),
      createdAt: latestMarketReview.createdAt,
    };
  }, [marketReviewHistoryItems, t]);

  // 合并保留（main #2578 × issue #1661）：#2578 的「快捷试用」以旧历史区为空为显示
  // 条件（原判据 mergedStockBarItems.length === 0）。本分支已用按日回看替换该栏、
  // mergedStockBarItems 不复存在，这里用同一判据的等价表达：非大盘个股栏为空，
  // 且没有可进入的大盘复盘。显示条件本身不变。
  const hasLegacyHistoryEntries = useMemo(
    () => marketReviewEntry !== null || stockBarItems.some((item) => item.stockCode !== 'MARKET'),
    [marketReviewEntry, stockBarItems],
  );

  const sidebarContent = useMemo(
    () => (
      <div className="flex h-full min-h-0 flex-col gap-2 overflow-hidden">
        <TaskPanel
          tasks={activeTasks}
          onOpenRunFlow={openTaskRunFlow}
          collapsed={isTaskPanelCollapsed}
          onCollapsedChange={handleTaskPanelCollapsedChange}
        />
        <HomeStockWorkspace
          activeTab={sidebarWorkspaceTab}
          onTabChange={setSidebarWorkspaceTab}
          watchlistRows={watchlistRows}
          watchlistLoading={watchlistState.isLoading || !isStockIndexReady}
          watchlistActioning={watchlistState.isActioning}
          watchlistMessage={watchlistState.actionMessage}
          onAddToWatchlist={watchlistState.addToWatchlist}
          onRemoveFromWatchlist={watchlistState.removeFromWatchlist}
          onRefreshWatchlist={handleRefreshWatchlist}
          onAnalyzeWatchlist={handleAnalyzeWatchlist}
          isBatchAnalyzing={isBatchAnalyzingWatchlist}
          batchStatus={batchAnalyzeStatus}
          todayItems={todayAnalysisItems}
          isLoadingTodayItems={isLoadingTodayAnalysisItems}
          todayLoadError={todayAnalysisLoadFailed}
          watchlistAnalyzedTodayCount={watchlistAnalyzedTodayCount}
          selectedStockCode={selectedReport?.meta.stockCode}
          selectedAssetType={selectedReport?.meta.assetType ?? null}
          selectedRecordId={selectedReport?.meta.id}
          onHistoryItemClick={handleHistoryItemClick}
          dailyHistoryDate={dailyHistoryDate}
          onDailyHistoryDateChange={setDailyHistoryDate}
          dailyHistoryScrollMemory={dailyHistoryScrollMemory}
          marketReviewEntry={marketReviewEntry}
          className="flex-1"
        />
      </div>
    ),
    [
      activeTasks,
      batchAnalyzeStatus,
      dailyHistoryDate,
      dailyHistoryScrollMemory,
      handleAnalyzeWatchlist,
      handleHistoryItemClick,
      handleRefreshWatchlist,
      handleTaskPanelCollapsedChange,
      isBatchAnalyzingWatchlist,
      isLoadingTodayAnalysisItems,
      isStockIndexReady,
      isTaskPanelCollapsed,
      marketReviewEntry,
      todayAnalysisLoadFailed,
      openTaskRunFlow,
      selectedReport?.meta.id,
      selectedReport?.meta.assetType,
      selectedReport?.meta.stockCode,
      sidebarWorkspaceTab,
      todayAnalysisItems,
      watchlistAnalyzedTodayCount,
      watchlistRows,
      watchlistState.actionMessage,
      watchlistState.addToWatchlist,
      watchlistState.isActioning,
      watchlistState.isLoading,
      watchlistState.removeFromWatchlist,
    ],
  );

  return (
    <div
      data-testid="home-dashboard"
      className="flex h-[calc(100vh-5rem)] w-full flex-col overflow-hidden md:flex-row sm:h-[calc(100vh-5.5rem)] lg:h-[calc(100vh-2rem)]"
    >
      <div className="flex-1 flex flex-col min-h-0 min-w-0 max-w-full lg:max-w-6xl mx-auto w-full">
        <header className="relative z-30 flex min-w-0 flex-shrink-0 items-center overflow-visible px-3 py-3 md:px-4 md:py-4">
          <div className="flex min-w-0 flex-1 flex-col gap-2.5 md:flex-row md:items-center">
            <div className="flex min-w-0 flex-1 items-center gap-2.5">
              <button
                onClick={() => setSidebarOpen(true)}
                className="md:hidden -ml-1 flex-shrink-0 rounded-lg p-1.5 text-secondary-text transition-colors hover:bg-hover hover:text-foreground"
                aria-label={t('home.historyButton')}
              >
                <svg className="h-5 w-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 6h16M4 12h16M4 18h16" />
                </svg>
              </button>
              <div className="relative min-w-0 flex-1">
                <StockAutocomplete
                  value={query}
                  onChange={(nextQuery) => {
                    cancelPendingDeepLink({ keepEmptyScopeLock: true });
                    setQuery(nextQuery);
                  }}
                  onSubmit={(stockCode, stockName, selectionSource) => {
                    handleSubmitAnalysis(stockCode, stockName, selectionSource);
                  }}
                  placeholder={t('home.placeholder')}
                  disabled={isAnalyzing}
                  className={localizedInputError ? 'border-danger/50' : undefined}
                />
              </div>
              {analysisSkills.length > 0 ? (
                <div ref={strategyMenuRef} className="relative flex-shrink-0">
                  <button
                    ref={strategyButtonRef}
                    id="strategy-menu-button"
                    type="button"
                    aria-haspopup="menu"
                    aria-expanded={strategyMenuOpen}
                    aria-controls={strategyMenuOpen ? 'strategy-menu' : undefined}
                    onClick={handleStrategyButtonClick}
                    onKeyDown={handleStrategyButtonKeyDown}
                    disabled={isAnalyzing}
                    className="home-surface-button flex h-10 max-w-[8.5rem] items-center gap-1.5 rounded-xl px-3 text-xs text-foreground disabled:cursor-not-allowed disabled:opacity-60 sm:max-w-[11rem]"
                  >
                    <SlidersHorizontal className="h-4 w-4 flex-shrink-0" aria-hidden="true" />
                    <span className="truncate">{selectedStrategy?.name || t('home.strategy')}</span>
                  </button>
                  {strategyMenuOpen ? (
                    <StrategyPickerMenu
                      options={strategyOptions}
                      selectedId={selectedStrategyId}
                      language={uiLanguage}
                      onSelect={selectStrategy}
                      onClose={() => closeStrategyMenu(true)}
                      onTabClose={() => {
                        setStrategyMenuOpen(false);
                        setStrategyInitialFocus(null);
                      }}
                      initialFocusTarget={strategyInitialFocus}
                      menuId="strategy-menu"
                      labelledBy="strategy-menu-button"
                      className="absolute right-0 top-11 z-[120]"
                    />
                  ) : null}
                </div>
              ) : null}
            </div>
            <div className="flex min-w-0 flex-wrap items-center gap-2.5">
              <MarketReviewRegionSelector
                value={marketReviewRegionOverride}
                disabled={isSubmittingMarketReview}
                onChange={setMarketReviewRegionOverride}
              />
              <label className="flex h-10 flex-shrink-0 cursor-pointer items-center gap-1.5 rounded-xl border border-subtle bg-surface/60 px-3 text-xs text-secondary-text select-none transition-colors hover:border-subtle-hover hover:text-foreground has-disabled:cursor-not-allowed has-disabled:opacity-50">
                <input
                  type="checkbox"
                  checked={notify}
                  disabled={isSubmittingMarketReview}
                  onChange={(e) => setNotify(e.target.checked)}
                  className="h-3.5 w-3.5 rounded border-border accent-primary"
                />
                {t('home.notify')}
              </label>
              <Button
                type="button"
                variant="secondary"
                size="md"
                isLoading={isSubmittingMarketReview}
                loadingText={t('home.submitMarketReview')}
                onClick={() => void handleTriggerMarketReview()}
                className="h-10 flex-1 whitespace-nowrap md:flex-none"
              >
                <BarChart3 className="h-4 w-4" aria-hidden="true" />
                {t('home.marketReview')}
              </Button>
              <button
                type="button"
                onClick={() => handleSubmitAnalysis()}
                disabled={!query || isAnalyzing}
                className="btn-primary flex h-10 flex-1 items-center justify-center gap-1.5 whitespace-nowrap md:flex-none"
              >
                {isAnalyzing ? (
                  <>
                    <svg className="h-3.5 w-3.5 animate-spin" fill="none" viewBox="0 0 24 24">
                      <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                      <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z" />
                    </svg>
                    {t('home.analyzing')}
                  </>
                ) : (
                  t('home.analyze')
                )}
              </button>
            </div>
          </div>
        </header>

        {localizedInputError || (localizedDuplicateError && duplicateBannerVisible) ? (
          <div className="px-3 pb-2 md:px-4">
            {localizedInputError ? (
              <InlineAlert
                variant="danger"
                title={t('home.inputInvalid')}
                message={localizedInputError}
                className="rounded-xl px-3 py-2 text-xs shadow-none"
              />
            ) : null}
            {!localizedInputError && localizedDuplicateError && duplicateBannerVisible ? (
              <InlineAlert
                variant="warning"
                title={t('home.duplicateTask')}
                message={localizedDuplicateError}
                action={(
                  <button
                    type="button"
                    onClick={dismissDuplicateBanner}
                    aria-label={t('common.close')}
                    className="-my-1 -mr-1 flex h-7 w-7 shrink-0 items-center justify-center rounded-lg opacity-70 transition-colors hover:bg-warning/15 hover:opacity-100"
                  >
                    <X className="h-4 w-4" aria-hidden="true" />
                  </button>
                )}
                className="rounded-xl px-3 py-2 text-xs shadow-none"
              />
            ) : null}
          </div>
        ) : null}

        {setupNeedsAction ? (
          <div className="px-3 pb-2 md:px-4">
            <InlineAlert
              variant="warning"
              title={t('home.setupIncomplete')}
              message={
                setupMissingLabels
                  ? t('home.setupMissingWithLabels', { labels: setupMissingLabels })
                  : t('home.setupMissingGeneric')
              }
              action={(
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  onClick={() => navigate(setupSettingsHref)}
                >
                  {t('home.goSettings')}
                </Button>
              )}
              className="rounded-xl px-3 py-2 text-xs shadow-none"
            />
          </div>
        ) : null}

        <div className="flex-1 flex min-h-0 overflow-hidden">
          <div className="hidden min-h-0 w-64 shrink-0 flex-col overflow-hidden pl-4 pb-4 md:flex lg:w-72">
            {sidebarContent}
          </div>

          {sidebarOpen ? (
            <div className="fixed inset-0 z-40 md:hidden" onClick={() => setSidebarOpen(false)}>
              <div className="page-drawer-overlay absolute inset-0" />
              <div
                className="dashboard-card absolute bottom-0 left-0 top-0 flex w-72 flex-col overflow-hidden !rounded-none !rounded-r-xl p-3 shadow-2xl"
                onClick={(event) => event.stopPropagation()}
              >
                {sidebarContent}
              </div>
            </div>
          ) : null}

          <section
            ref={dashboardScrollRef}
            data-testid="home-dashboard-scroll"
            className="flex-1 min-w-0 min-h-0 overflow-x-auto overflow-y-auto px-3 pb-4 md:px-6 touch-pan-y"
          >
            {deepLinkFallbackNotice ? (
              <div className="mb-3" data-testid="deep-link-fallback-notice">
                <InlineAlert
                  variant="warning"
                  title={t('home.deepLinkFallbackTitle')}
                  message={deepLinkFallbackMessage}
                  action={(
                    <button
                      type="button"
                      onClick={() => setDeepLinkFallbackNotice(null)}
                      aria-label={t('common.close')}
                      className="-my-1 -mr-1 flex h-7 w-7 shrink-0 items-center justify-center rounded-lg opacity-70 transition-colors hover:bg-warning/15 hover:opacity-100"
                    >
                      <X className="h-4 w-4" aria-hidden="true" />
                    </button>
                  )}
                  className="rounded-xl px-3 py-2 text-xs shadow-none"
                />
              </div>
            ) : null}

            {marketReviewNotice ? (
              <div className="mb-3">
                <InlineAlert
                  variant={marketReviewNotice.variant}
                  title={marketReviewNotice.title}
                  message={marketReviewNotice.message}
                  className="rounded-xl px-3 py-2 text-xs shadow-none"
                />
              </div>
            ) : null}

            {marketReviewError ? (
              <div className="mb-3">
                <ApiErrorAlert
                  error={marketReviewError}
                  className="mb-1"
                  onDismiss={() => setMarketReviewError(null)}
                />
              </div>
            ) : null}

            {marketReviewReport ? (
              <MarketReviewReportView
                content={marketReviewReport}
                payload={marketReviewPayload}
                recordId={liveMarketReviewRecordId}
                reportLanguage={liveMarketReviewLanguage}
                className="mb-3"
              />
            ) : null}

            {error ? (
              <ApiErrorAlert
                error={error}
                className="mb-3"
                onDismiss={clearError}
              />
            ) : null}
            {!marketReviewReport && isLoadingReport ? (
              <div className="flex h-full flex-col items-center justify-center">
                <DashboardStateBlock title={t('home.loadingReport')} loading />
              </div>
            ) : !marketReviewReport && selectedReport ? (
              <div className={isHistoryTrendOpen ? 'max-w-6xl space-y-4 pb-8' : 'max-w-4xl space-y-4 pb-8'}>
                <div className="flex flex-wrap items-center justify-end gap-2">
                  {!isMarketReviewHistoryReport ? (
                    <>
                      <Button
                        variant="home-action-ai"
                        size="sm"
                        disabled={isAnalyzing || selectedReport.meta.id === undefined}
                        onClick={handleReanalyze}
                      >
                        <svg className="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
                        </svg>
                        {t('home.reanalyze')}
                      </Button>
                      <Button
                        variant="home-action-ai"
                        size="sm"
                        disabled={selectedReport.meta.id === undefined}
                        onClick={handleAskFollowUp}
                      >
                        <svg className="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M8 12h.01M12 12h.01M16 12h.01M21 12c0 4.418-4.03 8-9 8a9.863 9.863 0 01-4.255-.949L3 20l1.395-3.72C3.512 15.042 3 13.574 3 12c0-4.418 4.03-8 9-8s9 3.582 9 8z" />
                        </svg>
                        {t('home.askAi')}
                      </Button>
                    </>
                  ) : (
                    <Button
                      variant="home-action-ai"
                      size="sm"
                      disabled={isSubmittingMarketReview}
                      isLoading={isSubmittingMarketReview}
                      loadingText={t('home.submitMarketReview')}
                      onClick={() => void handleTriggerMarketReview()}
                    >
                      <BarChart3 className="h-4 w-4" />
                      {t('home.rerunMarketReview')}
                    </Button>
                  )}
                  <Button
                    variant="home-action-ai"
                    size="sm"
                    disabled={selectedReport.meta.id === undefined || isHistoryTrendUnavailable}
                    className={isHistoryTrendOpen ? 'border-primary/70 bg-primary/15 text-primary shadow-glow-cyan' : undefined}
                    onClick={() => {
                      if (isHistoryTrendOpen) {
                        closeHistoryTrend();
                        return;
                      }
                      void openHistoryTrend();
                    }}
                  >
                    <BarChart3 className="h-4 w-4" />
                    {t('home.historyTrend')}
                  </Button>
                  <Button
                    variant="home-action-ai"
                    size="sm"
                    disabled={selectedReport.meta.id === undefined}
                    onClick={openMarkdownDrawer}
                  >
                    <svg className="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z" />
                    </svg>
                    {t('home.fullReport')}
                  </Button>
                </div>
                {isHistoryTrendOpen ? (
                  <StockHistoryTrendDrawer
                    key={`stock-history-${selectedReport.meta.id}`}
                    report={selectedReport}
                    items={stockHistoryItems}
                    deltaItems={stockHistoryPage1Items}
                    total={stockHistoryTotal}
                    hasMore={stockHistoryHasMore}
                    isLoading={isLoadingStockHistory}
                    isLoadingMore={isLoadingMoreStockHistory}
                    error={stockHistoryError}
                    filters={stockHistoryFilters}
                    onClose={closeHistoryTrend}
                    onRangeChange={(range) => void setStockHistoryRange(range)}
                    onLoadMore={() => void loadMoreStockHistory()}
                    onSelectRecord={handleHistoryItemClick}
                    onRetry={() => void openHistoryTrend()}
                  />
                ) : (
                  <ReportSummary
                    data={selectedReport}
                    isHistory
                    onOpenRunFlow={openHistoryRunFlow}
                    watchlist={{
                      isInWatchlist: watchlistState.isInWatchlist,
                      onToggle: watchlistState.toggleWatchlist,
                      isActioning: watchlistState.isActioning,
                      actionMessage: watchlistState.actionMessage,
                    }}
                  />
                )}
              </div>
            ) : !marketReviewReport && showSamplePreview ? (
              <div className="max-w-4xl space-y-4 pb-8">
                <InlineAlert
                  variant="info"
                  title={t('home.sampleBannerTitle')}
                  message={t('home.sampleBannerMessage')}
                  action={(
                    <div className="flex flex-wrap items-center gap-2">
                      {setupNeedsAction ? (
                        <Button
                          type="button"
                          variant="primary"
                          size="sm"
                          onClick={() => navigate(setupSettingsHref)}
                        >
                          {t('home.openSettings')}
                        </Button>
                      ) : null}
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        onClick={() => setSamplePreviewOpen(false)}
                      >
                        {t('home.closeSamplePreview')}
                      </Button>
                    </div>
                  )}
                  className="rounded-xl px-3 py-2 text-xs shadow-none"
                />
                <ReportSummary data={sampleReport} />
              </div>
            ) : !marketReviewReport ? (
              <div className="flex min-h-full flex-col items-center justify-center gap-6 py-6">
                <EmptyState
                  title={t('home.startAnalysisTitle')}
                  description={setupNeedsAction ? t('home.setupEmptyHint') : t('home.startAnalysisDescription')}
                  className="max-w-xl border-dashed"
                  icon={(
                    <svg className="h-6 w-6" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.5} d="M9 19v-6a2 2 0 00-2-2H5a2 2 0 00-2 2v6a2 2 0 002 2h2a2 2 0 002-2zm0 0V9a2 2 0 012-2h2a2 2 0 012 2v10m-6 0a2 2 0 002 2h2a2 2 0 002-2m0 0V5a2 2 0 012-2h2a2 2 0 012 2v14a2 2 0 01-2 2h-2a2 2 0 01-2-2z" />
                    </svg>
                  )}
                />
                {setupNeedsAction ? (
                  <div className="flex flex-wrap items-center justify-center gap-3">
                    <Button
                      type="button"
                      variant="primary"
                      size="md"
                      onClick={() => navigate(setupSettingsHref)}
                    >
                      {t('home.openSettings')}
                    </Button>
                    <Button
                      type="button"
                      variant="secondary"
                      size="md"
                      onClick={() => setSamplePreviewOpen(true)}
                    >
                      <FileText className="h-4 w-4" aria-hidden="true" />
                      {t('home.previewSampleReport')}
                    </Button>
                  </div>
                ) : (
                  <div className="w-full max-w-2xl space-y-4">
                    {!hasLegacyHistoryEntries ? (
                      <div className="flex flex-wrap items-center justify-center gap-2">
                        <span className="inline-flex items-center gap-1 text-xs text-muted-text">
                          <Sparkles className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
                          {t('home.quickTryLabel')}
                        </span>
                        {[
                          { code: '600519', label: t('home.quickTryMoutai') },
                          { code: 'hk00700', label: t('home.quickTryTencent') },
                          { code: 'AAPL', label: t('home.quickTryApple') },
                          { code: '2330.TW', label: t('home.quickTryTsmc') },
                        ].map((chip) => (
                          <button
                            key={chip.code}
                            type="button"
                            aria-label={`${chip.code} ${chip.label}`}
                            disabled={isAnalyzing}
                            onClick={() => {
                              setQuery(chip.code);
                              handleSubmitAnalysis(chip.code, chip.label, 'manual', undefined, chip.code);
                            }}
                            className="inline-flex items-center gap-1.5 rounded-full border border-subtle bg-surface/70 px-3 py-1 text-xs font-medium text-foreground transition-colors hover:border-primary/50 hover:bg-primary/10 hover:text-primary disabled:cursor-not-allowed disabled:opacity-50"
                          >
                            <span className="num font-mono">{chip.code}</span>
                            <span className="text-muted-text">{chip.label}</span>
                          </button>
                        ))}
                      </div>
                    ) : null}
                    <div className="flex justify-center">
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        onClick={() => setSamplePreviewOpen(true)}
                      >
                        <FileText className="h-3.5 w-3.5" aria-hidden="true" />
                        {t('home.previewSampleReport')}
                      </Button>
                    </div>
                  </div>
                )}
              </div>
            ) : null}
          </section>
        </div>
      </div>

      {markdownDrawerOpen && selectedReport?.meta.id ? (
        <ReportMarkdownDrawer
          key={selectedReport.meta.id}
          recordId={selectedReport.meta.id}
          stockName={selectedReport.meta.stockName || ''}
          stockCode={selectedReport.meta.stockCode}
          reportLanguage={reportLanguage}
          onClose={closeMarkdownDrawer}
        />
      ) : null}

      {runFlowDrawer.open ? (
        <Drawer
          isOpen={runFlowDrawer.open}
          onClose={closeRunFlowDrawer}
          title={t('runFlow.drawerTitle')}
          width="max-w-[96vw]"
          zIndex={80}
        >
          <RunFlowPanel
            key={`${runFlowDrawer.source.type}-${runFlowDrawer.source.type === 'task' ? runFlowDrawer.source.taskId : runFlowDrawer.source.recordId}`}
            source={runFlowDrawer.source}
            title={runFlowDrawer.title}
          />
        </Drawer>
      ) : null}

    </div>
  );
};

export default HomePage;
