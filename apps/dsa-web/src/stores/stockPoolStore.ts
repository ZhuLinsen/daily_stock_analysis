import { create } from 'zustand';
import { analysisApi, DuplicateTaskError } from '../api/analysis';
import type { ParsedApiError } from '../api/error';
import { createLocalizedParsedApiError, getParsedApiError } from '../api/error';
import { historyApi } from '../api/history';
import type { UiLanguage } from '../i18n/uiText';
import type { AnalysisReport, HistoryItem, HistoryListResponse, ReportLanguage, StockBarItem, StockHistoryFilters, StockHistoryRange, TaskInfo } from '../types/analysis';
import { getRecentStartDate, getTodayInShanghai, resolveActiveUiLanguage } from '../utils/format';
import {
  areStockCodesEquivalent,
  FALLBACK_REGISTERED_INDICES,
  FALLBACK_UNAMBIGUOUS_BARE_JPKR_CODES,
  normalizeStockNameForMatch,
  resolveRegisteredIndexCanonical,
  toAssetAwareCodeKey,
  type AssetAwareAssetType,
} from '../utils/stockCode';
import { isObviouslyInvalidStockQuery, looksLikeStockCode, validateStockCode } from '../utils/validation';

const PAGE_SIZE = 20;
const STOCK_HISTORY_PAGE_SIZE = 20;
const MARKET_REVIEW_HISTORY_PAGE_SIZE = 10;
const MARKET_REVIEW_HISTORY_CODE = 'MARKET';

type SelectionSource = 'manual' | 'autocomplete' | 'import' | 'image';

type FetchHistoryOptions = {
  autoSelectFirst?: boolean;
  reset?: boolean;
  silent?: boolean;
  selectLatestForStockCode?: string;
  selectLatestForStockAssetType?: AssetAwareAssetType | null;
  onSuperseded?: () => void;
};

type SubmitAnalysisOptions = {
  stockCode?: string;
  stockName?: string;
  assetType?: AssetAwareAssetType | null;
  resolvedTargetCode?: string;
  isAmbiguousName?: boolean;
  originalQuery?: string;
  selectionSource?: SelectionSource;
  notify?: boolean;
  forceRefresh?: boolean;
  skills?: string[];
  reportLanguage?: ReportLanguage;
};

type CompletedTaskSelectionIntent = {
  manualSelectionSeq: number;
  selectedReportId: number | undefined;
};

type PendingSnapshotUnpinIntent = {
  pinReportId: number;
  pinRevision: number;
};

export type SubmissionPinToken = {
  id: number;
  pinReportId: number | null;
  pinRevision: number;
  reportAtSubmit: AnalysisReport | null;
  emptyLockAtSubmit: boolean;
  emptyLockRevisionAtSubmit: number;
  manualSelectionSeqAtSubmit: number;
};

export type SubmittedTargetRef = {
  stockCode: string;
  assetType?: AssetAwareAssetType | null;
  taskId?: string;
};

type DeferredCompletedPinTask = {
  key: string;
  task: TaskInfo;
  pinReportId: number;
  pinRevision: number;
  preRefreshLatest?: Pick<HistoryItem, 'id' | 'queryId' | 'createdAt'>;
  refreshSettled: boolean;
};

let reportRequestSeq = 0;
let analyzeRequestSeq = 0;
let historyRequestSeq = 0;
let marketReviewHistoryRequestSeq = 0;
let stockHistoryRequestSeq = 0;
let stockBarRequestSeq = 0;
let activeTaskRequestSeq = 0;
let activeTaskLocalRevision = 0;
let manualSelectionRequestSeq = 0;
let manualSelectionRequestId = 0;
let pinnedSnapshotReportId: number | null = null;
let pinnedSnapshotRevision = 0;
let pinnedEmptyScopeLocked = false;
let pinnedEmptyScopeRevision = 0;
let submissionPinTokenSeq = 0;
let deferredCompletedTaskSeq = 0;
const dismissedTaskIds = new Set<string>();
const activeTaskRevisions = new Map<string, number>();
const pendingCompletedTaskSelectionKeys = new Map<string, CompletedTaskSelectionIntent>();
const pendingUnpinByTaskId = new Map<string, PendingSnapshotUnpinIntent>();
const inFlightPinTokens = new Map<number, SubmissionPinToken>();
const completedTasksDuringPinSubmit = new Map<string, DeferredCompletedPinTask>();

const QUEUED_TASK_MESSAGE_CODE_RE = /^分析任务已加入队列:\s*(\S+)\s*$/;

function normalizeStockForPinMatch(value: string): string {
  const trimmed = value.trim();
  const ssMatch = /^ss\.?(\d{5,6})$/i.exec(trimmed);
  if (ssMatch) return ssMatch[1];
  const hkDotMatch = /^hk\.(\d{1,5})$/i.exec(trimmed);
  if (hkDotMatch) return `HK${hkDotMatch[1].padStart(5, '0')}`;
  const usSuffixMatch = /^([a-z]{1,5}(?:[.-][a-z]{1,2})?)\.us$/i.exec(trimmed);
  if (usSuffixMatch) return usSuffixMatch[1].toUpperCase();
  const usLowerPrefixMatch = /^us([A-Z]{1,5}(?:[.-][A-Z]{1,2})?)$/.exec(trimmed);
  if (usLowerPrefixMatch) {
    return usLowerPrefixMatch[1].toUpperCase();
  }
  const usDottedPrefixMatch = /^US\.([A-Za-z]{1,5}(?:[.-][A-Za-z]{1,2})?)$/i.exec(trimmed);
  if (usDottedPrefixMatch) {
    return usDottedPrefixMatch[1].toUpperCase();
  }
  return FALLBACK_UNAMBIGUOUS_BARE_JPKR_CODES[trimmed.toUpperCase()] ?? trimmed;
}

function doesTargetMatchPinnedReport(
  targetCode: string,
  targetAssetType: AssetAwareAssetType | null | undefined,
  report: AnalysisReport,
): boolean {
  const currentStockCode = (report.meta.stockCode ?? '').trim();
  const candidateCode = targetCode.trim();
  if (
    !currentStockCode
    || !candidateCode
    || currentStockCode.toUpperCase() === 'MARKET'
    || candidateCode.toUpperCase() === 'MARKET'
    || report.meta.reportType === 'market_review'
  ) {
    return false;
  }

  const submittedIndexCanonical = resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, candidateCode);
  const submittedIsIndex = targetAssetType === 'index'
    || (targetAssetType == null && (
      Boolean(submittedIndexCanonical)
      || /^(?:csi\d{6}|\d{6}\.csi)$/i.test(candidateCode)
    ));
  const pinnedIndexCanonical = resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, currentStockCode);
  const pinnedIsIndex = report.meta.assetType === 'index'
    || (report.meta.assetType == null && Boolean(pinnedIndexCanonical));

  if (pinnedIsIndex !== submittedIsIndex) {
    return false;
  }
  if (pinnedIsIndex) {
    return (pinnedIndexCanonical ?? currentStockCode.toLowerCase())
      === (submittedIndexCanonical ?? candidateCode.toLowerCase());
  }
  return areStockCodesEquivalent(
    normalizeStockForPinMatch(currentStockCode),
    normalizeStockForPinMatch(candidateCode),
  );
}

function unpinCurrentSnapshot(): void {
  pinnedSnapshotRevision += 1;
  pinnedSnapshotReportId = null;
  pendingUnpinByTaskId.clear();
}

function isSameHistoryItemSnapshot(
  a: Pick<HistoryItem, 'id' | 'queryId' | 'createdAt'> | undefined,
  b: Pick<HistoryItem, 'id' | 'queryId' | 'createdAt'> | undefined,
): boolean {
  if (!a || !b || a.id !== b.id) {
    return false;
  }
  return (a.queryId ?? '').trim() === (b.queryId ?? '').trim()
    && (a.createdAt ?? '').trim() === (b.createdAt ?? '').trim();
}

function isSameReportSnapshot(
  item: Pick<HistoryItem, 'id' | 'queryId' | 'createdAt'>,
  report: AnalysisReport | null | undefined,
): boolean {
  if (!report || report.meta.id === undefined || item.id !== report.meta.id) {
    return false;
  }
  const itemQueryId = (item.queryId ?? '').trim();
  const reportQueryId = (report.meta.queryId ?? '').trim();
  if (itemQueryId && reportQueryId && itemQueryId !== reportQueryId) {
    return false;
  }
  const itemCreatedAt = (item.createdAt ?? '').trim();
  const reportCreatedAt = (report.meta.createdAt ?? '').trim();
  if (itemCreatedAt && reportCreatedAt && itemCreatedAt !== reportCreatedAt) {
    return false;
  }
  return true;
}

function createSubmissionPinToken(selectedReport: AnalysisReport | null): SubmissionPinToken {
  const token: SubmissionPinToken = {
    id: ++submissionPinTokenSeq,
    pinReportId: pinnedSnapshotReportId,
    pinRevision: pinnedSnapshotRevision,
    reportAtSubmit: selectedReport,
    emptyLockAtSubmit: pinnedEmptyScopeLocked,
    emptyLockRevisionAtSubmit: pinnedEmptyScopeRevision,
    manualSelectionSeqAtSubmit: manualSelectionRequestSeq,
  };
  inFlightPinTokens.set(token.id, token);
  return token;
}

function releaseSubmissionPinTokenInternal(tokenId: number): void {
  inFlightPinTokens.delete(tokenId);
  if (inFlightPinTokens.size === 0) {
    completedTasksDuringPinSubmit.clear();
  }
}

function unlockEmptyScopeForToken(token: SubmissionPinToken): void {
  if (
    token.emptyLockAtSubmit
    && pinnedEmptyScopeLocked
    && pinnedEmptyScopeRevision === token.emptyLockRevisionAtSubmit
  ) {
    pinnedEmptyScopeLocked = false;
    pinnedEmptyScopeRevision += 1;
  }
}

function findDeferredCompletedTaskForToken(
  token: SubmissionPinToken,
  candidateTaskIds: ReadonlyArray<string>,
): DeferredCompletedPinTask | undefined {
  if (token.pinReportId === null || !token.reportAtSubmit) {
    return undefined;
  }
  if (candidateTaskIds.length > 0) {
    for (const taskId of candidateTaskIds) {
      const entry = completedTasksDuringPinSubmit.get(`task:${taskId}`);
      if (
        entry
        && entry.pinReportId === token.pinReportId
        && entry.pinRevision === token.pinRevision
        && doesTargetMatchPinnedReport(entry.task.stockCode, entry.task.assetType ?? null, token.reportAtSubmit)
      ) {
        return entry;
      }
    }
    return undefined;
  }
  for (const entry of completedTasksDuringPinSubmit.values()) {
    if (
      entry.pinReportId === token.pinReportId
      && entry.pinRevision === token.pinRevision
      && doesTargetMatchPinnedReport(entry.task.stockCode, entry.task.assetType ?? null, token.reportAtSubmit)
    ) {
      return entry;
    }
  }
  return undefined;
}

async function unpinAndReplayForToken(
  get: () => StockPoolState,
  token: SubmissionPinToken,
  candidateTaskIds: ReadonlyArray<string>,
): Promise<void> {
  const matchedDeferred = findDeferredCompletedTaskForToken(token, candidateTaskIds);
  unpinCurrentSnapshot();
  if (
    !matchedDeferred
    || manualSelectionRequestId !== 0
    || manualSelectionRequestSeq !== token.manualSelectionSeqAtSubmit
  ) {
    return;
  }
  completedTasksDuringPinSubmit.delete(matchedDeferred.key);
  const expectedStockKey = normalizeStockCodeKey(
    matchedDeferred.task.stockCode,
    matchedDeferred.task.assetType ?? null,
  );
  if (!expectedStockKey) {
    return;
  }
  const latestItem = get().historyItems.find(
    (item) => (
      item.reportType !== 'market_review'
      && normalizeStockCodeKey(item.stockCode, item.assetType) === expectedStockKey
    ),
  );
  const hasFreshSnapshotInHistory = Boolean(
    latestItem
    && !isSameReportSnapshot(latestItem, token.reportAtSubmit)
    && (
      matchedDeferred.refreshSettled
      || !isSameHistoryItemSnapshot(latestItem, matchedDeferred.preRefreshLatest)
    ),
  );
  if (latestItem && hasFreshSnapshotInHistory) {
    await get().selectHistoryItem(latestItem.id, {
      isUserInitiated: false,
      suppressError: true,
      validateReport: (report) => (
        report.meta.id === latestItem.id
        && normalizeStockCodeKey(report.meta.stockCode, report.meta.assetType) === expectedStockKey
      ),
    });
    return;
  }
  if (!matchedDeferred.refreshSettled) {
    queueCompletedTaskSelection(
      matchedDeferred.task.stockCode,
      get().selectedReport,
      matchedDeferred.task.assetType ?? null,
    );
  }
}

function resolvePendingUnpinForTask(task: TaskInfo, selectedReport: AnalysisReport | null): void {
  if (!task.taskId) {
    return;
  }
  const intent = pendingUnpinByTaskId.get(task.taskId);
  if (!intent) {
    return;
  }
  pendingUnpinByTaskId.delete(task.taskId);
  if (task.reportType === 'market_review') {
    return;
  }
  if (
    pinnedSnapshotReportId === intent.pinReportId
    && pinnedSnapshotRevision === intent.pinRevision
    && selectedReport?.meta.id === intent.pinReportId
    && doesTargetMatchPinnedReport(task.stockCode, task.assetType ?? null, selectedReport)
  ) {
    unpinCurrentSnapshot();
  }
}

const TASK_STATUS_RANK: Record<TaskInfo['status'], number> = {
  pending: 0,
  processing: 1,
  cancel_requested: 2,
  completed: 3,
  failed: 3,
  cancelled: 3,
};

function isTerminalTaskStatus(status: TaskInfo['status']): boolean {
  return status === 'completed' || status === 'failed' || status === 'cancelled';
}

function normalizeTaskProgress(progress: number | undefined): number {
  return typeof progress === 'number' && Number.isFinite(progress) ? progress : 0;
}

function mergeTaskUpdate(
  local: TaskInfo,
  incoming: TaskInfo,
  options: { incomingMayBeStale: boolean },
): TaskInfo {
  const localTerminal = isTerminalTaskStatus(local.status);
  const incomingTerminal = isTerminalTaskStatus(incoming.status);
  if (localTerminal && !incomingTerminal) {
    return local;
  }
  if (!localTerminal && incomingTerminal) {
    return incoming;
  }
  if (localTerminal && incomingTerminal) {
    return options.incomingMayBeStale ? local : incoming;
  }

  const localRank = TASK_STATUS_RANK[local.status];
  const incomingRank = TASK_STATUS_RANK[incoming.status];
  if (incomingRank < localRank) {
    return local;
  }
  if (incomingRank > localRank) {
    return incoming;
  }

  const localProgress = normalizeTaskProgress(local.progress);
  const incomingProgress = normalizeTaskProgress(incoming.progress);
  if (incomingProgress < localProgress) {
    return local;
  }
  if (incomingProgress > localProgress) {
    return incoming;
  }

  return options.incomingMayBeStale ? local : incoming;
}

export type InlineErrorResolver = (language: UiLanguage) => string;

export type SelectHistoryItemOptions = {
  isUserInitiated?: boolean;
  pinSnapshot?: boolean;
  shouldCommit?: () => boolean;
  validateReport?: (report: AnalysisReport) => boolean;
  suppressError?: boolean;
};

export type SelectHistoryItemOutcome =
  | { status: 'selected'; report: AnalysisReport }
  | { status: 'rejected'; report: AnalysisReport }
  | { status: 'failed'; error: unknown }
  | { status: 'stale' };

const clearInlineInputErrorState = {
  inputError: undefined,
  inputErrorResolver: null as InlineErrorResolver | null,
  inputErrorResolvedValue: undefined as string | undefined,
};

const clearInlineDuplicateErrorState = {
  duplicateError: null as string | null,
  duplicateErrorResolver: null as InlineErrorResolver | null,
  duplicateErrorResolvedValue: null as string | null,
};

function buildInlineInputErrorState(resolver: InlineErrorResolver) {
  const resolved = resolver(resolveActiveUiLanguage());
  return {
    inputError: resolved,
    inputErrorResolver: resolver,
    inputErrorResolvedValue: resolved,
    ...clearInlineDuplicateErrorState,
  };
}

function buildDuplicateErrorState(stockCode: string) {
  const resolver: InlineErrorResolver = (language) => (
    language === 'en'
      ? `Stock ${stockCode} is already being analyzed; please wait for it to finish`
      : `股票 ${stockCode} 正在分析中，请等待完成`
  );
  const resolved = resolver(resolveActiveUiLanguage());
  return {
    duplicateError: resolved,
    duplicateErrorResolver: resolver,
    duplicateErrorResolvedValue: resolved,
  };
}

export function localizeStockPoolInputError(
  state: Pick<StockPoolState, 'inputError' | 'inputErrorResolver' | 'inputErrorResolvedValue'>,
  language: UiLanguage,
): string | undefined {
  if (!state.inputError) {
    return undefined;
  }
  if (state.inputErrorResolver && state.inputError === state.inputErrorResolvedValue) {
    return state.inputErrorResolver(language);
  }
  return state.inputError;
}

export function localizeStockPoolDuplicateError(
  state: Pick<StockPoolState, 'duplicateError' | 'duplicateErrorResolver' | 'duplicateErrorResolvedValue'>,
  language: UiLanguage,
): string | null {
  if (!state.duplicateError) {
    return null;
  }
  if (state.duplicateErrorResolver && state.duplicateError === state.duplicateErrorResolvedValue) {
    return state.duplicateErrorResolver(language);
  }
  return state.duplicateError;
}

export interface StockPoolState {
  query: string;
  selectionSource: SelectionSource;
  notify: boolean;
  inputError?: string;
  inputErrorResolver: InlineErrorResolver | null;
  inputErrorResolvedValue?: string;
  duplicateError: string | null;
  duplicateErrorResolver: InlineErrorResolver | null;
  duplicateErrorResolvedValue: string | null;
  error: ParsedApiError | null;
  isAnalyzing: boolean;
  historyItems: HistoryItem[];
  selectedHistoryIds: number[];
  isDeletingHistory: boolean;
  isLoadingHistory: boolean;
  isLoadingMore: boolean;
  hasMore: boolean;
  currentPage: number;
  marketReviewHistoryItems: HistoryItem[];
  selectedMarketReviewHistoryIds: number[];
  isLoadingMarketReviewHistory: boolean;
  isLoadingMoreMarketReviewHistory: boolean;
  isDeletingMarketReviewHistory: boolean;
  marketReviewHistoryHasMore: boolean;
  marketReviewHistoryPage: number;
  selectedReport: AnalysisReport | null;
  isLoadingReport: boolean;
  isHistoryTrendOpen: boolean;
  stockHistoryItems: HistoryItem[];
  stockHistoryPage1Items: HistoryItem[];
  stockHistoryTotal: number;
  stockHistoryPage: number;
  stockHistoryHasMore: boolean;
  stockHistoryInjectedReportId: number | null;
  isLoadingStockHistory: boolean;
  isLoadingMoreStockHistory: boolean;
  stockHistoryError: ParsedApiError | null;
  stockHistoryFilters: StockHistoryFilters;
  activeTasks: TaskInfo[];
  markdownDrawerOpen: boolean;
  stockBarItems: StockBarItem[];
  isLoadingStockBar: boolean;
  stockBarRefreshFailed: boolean;
  setQuery: (query: string) => void;
  clearError: () => void;
  clearInlineMessages: () => void;
  openMarkdownDrawer: () => void;
  closeMarkdownDrawer: () => void;
  openHistoryTrend: () => Promise<void>;
  closeHistoryTrend: () => void;
  setStockHistoryRange: (range: StockHistoryRange) => Promise<void>;
  loadMoreStockHistory: () => Promise<void>;
  loadInitialHistory: () => Promise<void>;
  refreshHistory: (silent?: boolean) => Promise<void>;
  refreshHistoryForCompletedTask: (task: TaskInfo) => Promise<void>;
  loadMoreHistory: () => Promise<void>;
  loadMarketReviewHistory: () => Promise<void>;
  refreshMarketReviewHistory: (silent?: boolean) => Promise<void>;
  loadMoreMarketReviewHistory: () => Promise<void>;
  selectHistoryItem: (
    recordId: number,
    options?: boolean | SelectHistoryItemOptions,
  ) => Promise<SelectHistoryItemOutcome>;
  cancelPendingReportSelection: () => void;
  clearSelectedReport: (options?: { lockEmptyScope?: boolean }) => void;
  lockEmptyReportScope: () => void;
  unlockEmptyReportScope: () => void;
  toggleHistorySelection: (recordId: number) => void;
  toggleSelectAllVisible: () => void;
  deleteSelectedHistory: () => Promise<void>;
  toggleMarketReviewHistorySelection: (recordId: number) => void;
  toggleSelectAllVisibleMarketReviewHistory: () => void;
  deleteSelectedMarketReviewHistory: () => Promise<void>;
  submitAnalysis: (options?: SubmitAnalysisOptions) => Promise<void>;
  captureSubmissionPinToken: () => SubmissionPinToken;
  reconcileSubmissionPinToken: (
    token: SubmissionPinToken,
    targets: ReadonlyArray<SubmittedTargetRef>,
  ) => Promise<void>;
  releaseSubmissionPinToken: (token: SubmissionPinToken) => void;
  setNotify: (notify: boolean) => void;
  syncTaskCreated: (task: TaskInfo) => void;
  syncTaskUpdated: (task: TaskInfo) => void;
  syncTaskFailed: (task: TaskInfo) => void;
  refreshActiveTasks: () => Promise<void>;
  removeTask: (taskId: string) => void;
  resetDashboardState: () => void;
  loadStockBar: () => Promise<void>;
  refreshStockBar: () => Promise<void>;
}

const initialState = {
  query: '',
  selectionSource: 'manual' as SelectionSource,
  notify: true,
  ...clearInlineInputErrorState,
  ...clearInlineDuplicateErrorState,
  error: null,
  isAnalyzing: false,
  historyItems: [] as HistoryItem[],
  selectedHistoryIds: [] as number[],
  isDeletingHistory: false,
  isLoadingHistory: false,
  isLoadingMore: false,
  hasMore: true,
  currentPage: 1,
  marketReviewHistoryItems: [] as HistoryItem[],
  selectedMarketReviewHistoryIds: [] as number[],
  isLoadingMarketReviewHistory: false,
  isLoadingMoreMarketReviewHistory: false,
  isDeletingMarketReviewHistory: false,
  marketReviewHistoryHasMore: false,
  marketReviewHistoryPage: 1,
  selectedReport: null as AnalysisReport | null,
  isLoadingReport: false,
  isHistoryTrendOpen: false,
  stockHistoryItems: [] as HistoryItem[],
  stockHistoryPage1Items: [] as HistoryItem[],
  stockHistoryTotal: 0,
  stockHistoryPage: 1,
  stockHistoryHasMore: false,
  stockHistoryInjectedReportId: null as number | null,
  isLoadingStockHistory: false,
  isLoadingMoreStockHistory: false,
  stockHistoryError: null as ParsedApiError | null,
  stockHistoryFilters: {
    range: 'all' as StockHistoryRange,
    model: 'all',
    sort: 'desc' as const,
  },
  activeTasks: [] as TaskInfo[],
  markdownDrawerOpen: false,
  stockBarItems: [] as StockBarItem[],
  isLoadingStockBar: false,
  stockBarRefreshFailed: false,
};

function buildHistoryParams(page: number) {
  return {
    startDate: getRecentStartDate(30),
    endDate: getTodayInShanghai(),
    page,
    limit: PAGE_SIZE,
  };
}

function buildMarketReviewHistoryParams(page: number) {
  return {
    stockCode: MARKET_REVIEW_HISTORY_CODE,
    reportType: 'market_review' as const,
    page,
    limit: MARKET_REVIEW_HISTORY_PAGE_SIZE,
  };
}

function buildStockHistoryParams(stockCode: string, page: number, filters: StockHistoryFilters) {
  const params: {
    stockCode: string;
    reportType?: 'market_review';
    startDate?: string;
    endDate?: string;
    page: number;
    limit: number;
  } = {
    stockCode,
    page,
    limit: STOCK_HISTORY_PAGE_SIZE,
  };

  if (stockCode === MARKET_REVIEW_HISTORY_CODE) {
    params.reportType = 'market_review';
  }

  if (filters.range === '30d') {
    params.startDate = getRecentStartDate(30);
    params.endDate = getTodayInShanghai();
  } else if (filters.range === '90d') {
    params.startDate = getRecentStartDate(90);
    params.endDate = getTodayInShanghai();
  }

  return params;
}

function reportToHistoryItem(report: AnalysisReport): HistoryItem | null {
  if (report.meta.id === undefined) {
    return null;
  }

  return {
    id: report.meta.id,
    queryId: report.meta.queryId,
    stockCode: report.meta.stockCode,
    stockName: report.meta.stockName,
    reportType: report.meta.reportType,
    trendPrediction: report.summary.trendPrediction,
    analysisSummary: report.summary.analysisSummary,
    sentimentScore: report.summary.sentimentScore,
    operationAdvice: report.summary.operationAdvice,
    action: report.summary.action,
    actionLabel: report.summary.actionLabel,
    currentPrice: report.meta.currentPrice,
    changePct: report.meta.changePct,
    modelUsed: report.meta.modelUsed,
    assetType: report.meta.assetType,
    createdAt: report.meta.createdAt,
  };
}

function normalizeSelectedReport(report: AnalysisReport): AnalysisReport {
  if (report.meta.reportType !== 'market_review' || report.meta.stockCode) {
    return report;
  }
  return {
    ...report,
    meta: {
      ...report.meta,
      stockCode: MARKET_REVIEW_HISTORY_CODE,
    },
  };
}

function normalizeStockCodeKey(
  stockCode: string | undefined,
  assetType?: AssetAwareAssetType | null,
): string {
  const trimmed = (stockCode ?? '').trim();
  if (!trimmed) {
    return '';
  }
  if (trimmed.toUpperCase() === MARKET_REVIEW_HISTORY_CODE) {
    return MARKET_REVIEW_HISTORY_CODE;
  }
  const indexCanonical = resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, trimmed);
  if (assetType === 'index' || (assetType == null && Boolean(indexCanonical))) {
    return indexCanonical ? `index:${indexCanonical}` : toAssetAwareCodeKey(trimmed, 'index');
  }
  return toAssetAwareCodeKey(normalizeStockForPinMatch(trimmed), 'stock');
}

function queueCompletedTaskSelection(
  stockCode: string | undefined,
  selectedReport: AnalysisReport | null,
  assetType?: AssetAwareAssetType | null,
): void {
  const key = normalizeStockCodeKey(stockCode, assetType);
  if (key) {
    // Matching only consumes the already-constructed identity key; the stored
    // intent carries no assetType (it was only ever used to build the key).
    pendingCompletedTaskSelectionKeys.set(key, {
      manualSelectionSeq: manualSelectionRequestSeq,
      selectedReportId: selectedReport?.meta.id,
    });
  }
}

function consumeCompletedTaskSelection(items: HistoryItem[], selectedReport: AnalysisReport | null): HistoryItem | undefined {
  if (pendingCompletedTaskSelectionKeys.size === 0) {
    return undefined;
  }
  if (manualSelectionRequestId !== 0) {
    pendingCompletedTaskSelectionKeys.clear();
    return undefined;
  }
  if (pinnedSnapshotReportId !== null && selectedReport?.meta.id === pinnedSnapshotReportId) {
    pendingCompletedTaskSelectionKeys.clear();
    return undefined;
  }
  if (pinnedEmptyScopeLocked) {
    pendingCompletedTaskSelectionKeys.clear();
    return undefined;
  }

  if (selectedReport?.meta.reportType === 'market_review') {
    pendingCompletedTaskSelectionKeys.clear();
    return undefined;
  }

  if (selectedReport) {
    const selectedStockCode = normalizeStockCodeKey(
      selectedReport.meta.stockCode,
      selectedReport.meta.assetType,
    );
    const pendingSelectionIntent = selectedStockCode
      ? pendingCompletedTaskSelectionKeys.get(selectedStockCode)
      : undefined;
    if (!selectedStockCode || pendingSelectionIntent === undefined) {
      pendingCompletedTaskSelectionKeys.clear();
      return undefined;
    }
    if (pendingSelectionIntent.manualSelectionSeq !== manualSelectionRequestSeq) {
      pendingCompletedTaskSelectionKeys.clear();
      return undefined;
    }
    if (pendingSelectionIntent.selectedReportId !== selectedReport.meta.id) {
      pendingCompletedTaskSelectionKeys.clear();
      return undefined;
    }

    for (const key of Array.from(pendingCompletedTaskSelectionKeys.keys())) {
      if (key !== selectedStockCode) {
        pendingCompletedTaskSelectionKeys.delete(key);
      }
    }

    const latestItem = items.find(
      (item) =>
        item.reportType !== 'market_review' &&
        normalizeStockCodeKey(item.stockCode, item.assetType) === selectedStockCode,
    );
    if (latestItem) {
      pendingCompletedTaskSelectionKeys.delete(selectedStockCode);
    }
    return latestItem;
  }

  const latestItem = items.find((item) => {
    if (item.reportType === 'market_review') {
      return false;
    }
    const stockCode = normalizeStockCodeKey(item.stockCode, item.assetType);
    const pendingSelectionIntent = pendingCompletedTaskSelectionKeys.get(stockCode);
    return stockCode.length > 0 && pendingSelectionIntent?.manualSelectionSeq === manualSelectionRequestSeq;
  });
  if (latestItem) {
    pendingCompletedTaskSelectionKeys.clear();
  }
  return latestItem;
}

function isDateInHistoryRange(createdAt: string | undefined, range: StockHistoryRange): boolean {
  if (range === 'all') {
    return true;
  }
  if (!createdAt) {
    return false;
  }

  const reportDate = createdAt.slice(0, 10);
  const startDate = range === '30d' ? getRecentStartDate(30) : getRecentStartDate(90);
  const endDate = getTodayInShanghai();

  return reportDate >= startDate && reportDate <= endDate;
}

function includeSelectedReport(
  items: HistoryItem[],
  report: AnalysisReport,
  range: StockHistoryRange,
): { items: HistoryItem[]; injectedReportId: number | null } {
  const current = reportToHistoryItem(report);
  if (!current || !isDateInHistoryRange(current.createdAt, range) || items.some((item) => item.id === current.id)) {
    return { items, injectedReportId: null };
  }
  return { items: [current, ...items], injectedReportId: current.id };
}

function dedupeHistoryItems(items: HistoryItem[]): HistoryItem[] {
  const seen = new Set<number>();
  return items.filter((item) => {
    if (seen.has(item.id)) {
      return false;
    }
    seen.add(item.id);
    return true;
  });
}

function resetStockHistoryState(set: (partial: Partial<StockPoolState>) => void) {
  set({
    stockHistoryItems: [],
    stockHistoryPage1Items: [],
    stockHistoryTotal: 0,
    stockHistoryPage: 1,
    stockHistoryHasMore: false,
    stockHistoryInjectedReportId: null,
    isLoadingStockHistory: false,
    isLoadingMoreStockHistory: false,
    stockHistoryError: null,
  });
}

async function fetchStockHistory(
  get: () => StockPoolState,
  set: (partial: Partial<StockPoolState>) => void,
  options: { reset?: boolean } = {},
): Promise<HistoryListResponse | null> {
  const { reset = true } = options;
  const state = get();
  const report = state.selectedReport;

  if (!report || !report.meta.stockCode) {
    resetStockHistoryState(set);
    set({
      isHistoryTrendOpen: false,
    });
    return null;
  }

  const page = reset ? 1 : state.stockHistoryPage + 1;
  const requestId = ++stockHistoryRequestSeq;
  set(
    reset
      ? { isLoadingStockHistory: true, isLoadingMoreStockHistory: false, stockHistoryError: null }
      : { isLoadingMoreStockHistory: true, stockHistoryError: null },
  );

  try {
    const response = await historyApi.getList(
      buildStockHistoryParams(report.meta.stockCode, page, state.stockHistoryFilters),
    );
    if (requestId !== stockHistoryRequestSeq) {
      return null;
    }

    const prevItems = reset ? [] : get().stockHistoryItems;
    const prevInjectedId = reset ? null : get().stockHistoryInjectedReportId;
    const mergedReset = reset
      ? includeSelectedReport(response.items, report, state.stockHistoryFilters.range)
      : null;
    const nextItems = mergedReset
      ? dedupeHistoryItems(mergedReset.items)
      : dedupeHistoryItems([...prevItems, ...response.items]);
    const nextInjectedReportId = mergedReset
      ? mergedReset.injectedReportId
      : (prevInjectedId !== null && response.items.some((item) => item.id === prevInjectedId)
          ? null
          : prevInjectedId);
    const loadedServerCount = nextInjectedReportId !== null ? nextItems.length - 1 : nextItems.length;
    const nextTotal = Math.max(response.total, nextItems.length);
    set({
      stockHistoryItems: nextItems,
      // Keep the raw atomic page-1 server response untouched by injected rows
      // or later OFFSET pages so delta computation is immune to count()/OFFSET drift.
      stockHistoryPage1Items: reset ? dedupeHistoryItems(response.items) : get().stockHistoryPage1Items,
      stockHistoryTotal: nextTotal,
      stockHistoryPage: page,
      stockHistoryHasMore: response.items.length > 0 && (
        nextInjectedReportId !== null
          ? loadedServerCount < response.total
          : nextItems.length < nextTotal
      ),
      stockHistoryInjectedReportId: nextInjectedReportId,
    });
    return response;
  } catch (error) {
    if (requestId !== stockHistoryRequestSeq) {
      return null;
    }
    set({ stockHistoryError: getParsedApiError(error) });
    return null;
  } finally {
    if (requestId === stockHistoryRequestSeq) {
      set({
        isLoadingStockHistory: false,
        isLoadingMoreStockHistory: false,
      });
    }
  }
}

async function fetchHistory(
  get: () => StockPoolState,
  set: (partial: Partial<StockPoolState>) => void,
  options: FetchHistoryOptions = {},
): Promise<HistoryListResponse | null> {
  const {
    autoSelectFirst = false,
    reset = true,
    silent = false,
    selectLatestForStockCode,
    selectLatestForStockAssetType,
    onSuperseded,
  } = options;
  const currentState = get();
  const page = reset ? 1 : currentState.currentPage + 1;
  if (reset) {
    queueCompletedTaskSelection(
      selectLatestForStockCode,
      currentState.selectedReport,
      selectLatestForStockAssetType,
    );
  }
  const requestId = ++historyRequestSeq;

  if (!silent) {
    set(
      reset
        ? { isLoadingHistory: true, isLoadingMore: false, currentPage: 1 }
        : { isLoadingMore: true },
    );
  }

  try {
    const response = await historyApi.getList(buildHistoryParams(page));
    if (requestId !== historyRequestSeq) {
      onSuperseded?.();
      return null;
    }

    if (silent && reset) {
      const currentItems = get().historyItems;
      const incomingById = new Map(response.items.map((item) => [item.id, item]));
      const existingIds = new Set(currentItems.map((item) => item.id));
      const newItems = response.items.filter((item) => !existingIds.has(item.id));
      let didReplaceExisting = false;
      const updatedExisting = currentItems.map((existing) => {
        const incoming = incomingById.get(existing.id);
        if (
          incoming
          && (
            (incoming.queryId ?? '') !== (existing.queryId ?? '')
            || (incoming.createdAt ?? '') !== (existing.createdAt ?? '')
          )
        ) {
          didReplaceExisting = true;
          return incoming;
        }
        return existing;
      });
      if (didReplaceExisting) {
        const pageOneIds = new Set(response.items.map((item) => item.id));
        const remaining = updatedExisting.filter((item) => !pageOneIds.has(item.id));
        set({ historyItems: [...response.items, ...remaining] });
      } else if (newItems.length > 0) {
        set({ historyItems: [...newItems, ...currentItems] });
      }
    } else if (reset) {
      set({
        historyItems: response.items,
        currentPage: 1,
      });
    } else {
      set({
        historyItems: [...get().historyItems, ...response.items],
        currentPage: page,
      });
    }

    if (!silent) {
      const totalLoaded = reset ? response.items.length : get().historyItems.length;
      set({ hasMore: totalLoaded < response.total });
    }

    const visibleIds = new Set(get().historyItems.map((item) => item.id));
    set({
      selectedHistoryIds: get().selectedHistoryIds.filter((id) => visibleIds.has(id)),
    });

    if (reset) {
      const latestCompletedTaskItem = consumeCompletedTaskSelection(response.items, get().selectedReport);
      const selectedReport = get().selectedReport;
      if (latestCompletedTaskItem && !isSameReportSnapshot(latestCompletedTaskItem, selectedReport)) {
        const expectedStockKey = normalizeStockCodeKey(
          latestCompletedTaskItem.stockCode,
          latestCompletedTaskItem.assetType,
        );
        await get().selectHistoryItem(latestCompletedTaskItem.id, {
          isUserInitiated: false,
          suppressError: true,
          validateReport: (report) => (
            report.meta.id === latestCompletedTaskItem.id
            && Boolean(expectedStockKey)
            && normalizeStockCodeKey(report.meta.stockCode, report.meta.assetType) === expectedStockKey
          ),
        });
      } else if (
        autoSelectFirst
        && response.items.length > 0
        && !selectedReport
        && manualSelectionRequestId === 0
        && !pinnedEmptyScopeLocked
        && pinnedSnapshotReportId === null
      ) {
        const firstItem = response.items[0];
        const expectedFirstKey = firstItem.reportType === 'market_review'
          ? ''
          : normalizeStockCodeKey(firstItem.stockCode, firstItem.assetType);
        await get().selectHistoryItem(firstItem.id, {
          isUserInitiated: false,
          validateReport: (report) => (
            report.meta.id === firstItem.id
            && (!expectedFirstKey || normalizeStockCodeKey(report.meta.stockCode, report.meta.assetType) === expectedFirstKey)
          ),
        });
      }
    }

    return response;
  } catch (error) {
    if (requestId !== historyRequestSeq) {
      onSuperseded?.();
      return null;
    }
    set({ error: getParsedApiError(error) });
    return null;
  } finally {
    if (requestId === historyRequestSeq) {
      set({
        isLoadingHistory: false,
        isLoadingMore: false,
      });
    }
  }
}

async function fetchMarketReviewHistory(
  get: () => StockPoolState,
  set: (partial: Partial<StockPoolState>) => void,
  options: FetchHistoryOptions = {},
): Promise<HistoryListResponse | null> {
  const { reset = true, silent = false } = options;
  const currentState = get();
  const page = reset ? 1 : currentState.marketReviewHistoryPage + 1;
  const requestId = ++marketReviewHistoryRequestSeq;

  if (!silent) {
    set(
      reset
        ? { isLoadingMarketReviewHistory: true, isLoadingMoreMarketReviewHistory: false, marketReviewHistoryPage: 1 }
        : { isLoadingMoreMarketReviewHistory: true },
    );
  }

  try {
    const response = await historyApi.getList(buildMarketReviewHistoryParams(page));
    if (requestId !== marketReviewHistoryRequestSeq) {
      return null;
    }

    if (silent && reset) {
      const existingIds = new Set(get().marketReviewHistoryItems.map((item) => item.id));
      const newItems = response.items.filter((item) => !existingIds.has(item.id));
      if (newItems.length > 0) {
        set({ marketReviewHistoryItems: [...newItems, ...get().marketReviewHistoryItems] });
      }
    } else if (reset) {
      set({
        marketReviewHistoryItems: response.items,
        marketReviewHistoryPage: 1,
      });
    } else {
      set({
        marketReviewHistoryItems: dedupeHistoryItems([...get().marketReviewHistoryItems, ...response.items]),
        marketReviewHistoryPage: page,
      });
    }

    const totalLoaded = reset ? response.items.length : get().marketReviewHistoryItems.length;
    set({ marketReviewHistoryHasMore: totalLoaded < response.total });

    const visibleIds = new Set(get().marketReviewHistoryItems.map((item) => item.id));
    set({
      selectedMarketReviewHistoryIds: get().selectedMarketReviewHistoryIds.filter((id) => visibleIds.has(id)),
    });

    return response;
  } catch (error) {
    if (requestId !== marketReviewHistoryRequestSeq) {
      return null;
    }
    set({ error: getParsedApiError(error) });
    return null;
  } finally {
    if (requestId === marketReviewHistoryRequestSeq) {
      set({
        isLoadingMarketReviewHistory: false,
        isLoadingMoreMarketReviewHistory: false,
      });
    }
  }
}

export const useStockPoolStore = create<StockPoolState>((set, get) => ({
  ...initialState,

  setQuery: (query) => {
    set({
      query,
      selectionSource: 'manual',
      ...clearInlineInputErrorState,
      ...clearInlineDuplicateErrorState,
    });
  },

  clearError: () => set({ error: null }),

  clearInlineMessages: () => set({ ...clearInlineInputErrorState, ...clearInlineDuplicateErrorState }),

  setNotify: (notify) => set({ notify }),

  openMarkdownDrawer: () => set({ markdownDrawerOpen: true }),

  closeMarkdownDrawer: () => set({ markdownDrawerOpen: false }),

  openHistoryTrend: async () => {
    if (!get().selectedReport || !get().selectedReport?.meta.stockCode) {
      return;
    }
    set({ isHistoryTrendOpen: true });
    await fetchStockHistory(get, set, { reset: true });
  },

  closeHistoryTrend: () => {
    stockHistoryRequestSeq += 1;
    resetStockHistoryState(set);
    set({
      isHistoryTrendOpen: false,
    });
  },

  setStockHistoryRange: async (range) => {
    set({
      stockHistoryFilters: {
        ...get().stockHistoryFilters,
        range,
      },
    });
    if (get().isHistoryTrendOpen) {
      await fetchStockHistory(get, set, { reset: true });
    }
  },

  loadMoreStockHistory: async () => {
    const state = get();
    if (!state.isHistoryTrendOpen || state.isLoadingMoreStockHistory || !state.stockHistoryHasMore) {
      return;
    }
    await fetchStockHistory(get, set, { reset: false });
  },

  loadInitialHistory: async () => {
    await fetchHistory(get, set, { autoSelectFirst: true, reset: true });
  },

  refreshHistory: async (silent = false) => {
    await fetchHistory(get, set, { reset: true, silent });
  },

  refreshHistoryForCompletedTask: async (task) => {
    resolvePendingUnpinForTask(task, get().selectedReport);
    let deferredEntry: DeferredCompletedPinTask | null = null;
    if (
      task.reportType !== 'market_review'
      && pinnedSnapshotReportId !== null
      && inFlightPinTokens.size > 0
    ) {
      const taskStockKey = normalizeStockCodeKey(task.stockCode, task.assetType ?? null);
      const preRefreshLatest = taskStockKey
        ? get().historyItems.find(
          (item) => (
            item.reportType !== 'market_review'
            && normalizeStockCodeKey(item.stockCode, item.assetType) === taskStockKey
          ),
        )
        : undefined;
      const key = task.taskId ? `task:${task.taskId}` : `anon:${++deferredCompletedTaskSeq}`;
      deferredEntry = {
        key,
        task,
        pinReportId: pinnedSnapshotReportId,
        pinRevision: pinnedSnapshotRevision,
        preRefreshLatest,
        refreshSettled: false,
      };
      completedTasksDuringPinSubmit.set(key, deferredEntry);
    }
    let wasSuperseded = false;
    const freshPage = await fetchHistory(get, set, {
      reset: true,
      silent: true,
      selectLatestForStockCode: task.reportType === 'market_review' ? undefined : task.stockCode,
      selectLatestForStockAssetType: task.reportType === 'market_review' ? null : (task.assetType ?? null),
      onSuperseded: () => {
        wasSuperseded = true;
      },
    });
    if (deferredEntry) {
      if (freshPage !== null) {
        deferredEntry.refreshSettled = true;
      } else if (!wasSuperseded) {
        completedTasksDuringPinSubmit.delete(deferredEntry.key);
      }
    }
  },

  loadMoreHistory: async () => {
    const state = get();
    if (state.isLoadingMore || !state.hasMore) {
      return;
    }
    await fetchHistory(get, set, { reset: false });
  },

  loadMarketReviewHistory: async () => {
    await fetchMarketReviewHistory(get, set, { reset: true });
  },

  refreshMarketReviewHistory: async (silent = false) => {
    await fetchMarketReviewHistory(get, set, { reset: true, silent });
  },

  loadMoreMarketReviewHistory: async () => {
    const state = get();
    if (state.isLoadingMoreMarketReviewHistory || !state.marketReviewHistoryHasMore) {
      return;
    }
    await fetchMarketReviewHistory(get, set, { reset: false });
  },

  selectHistoryItem: async (recordId, optionsOrIsUserInitiated = true) => {
    const options: SelectHistoryItemOptions = typeof optionsOrIsUserInitiated === 'boolean'
      ? { isUserInitiated: optionsOrIsUserInitiated }
      : optionsOrIsUserInitiated;
    const isUserInitiated = options.isUserInitiated ?? true;
    const requestId = ++reportRequestSeq;
    if (isUserInitiated) {
      manualSelectionRequestSeq += 1;
      manualSelectionRequestId = requestId;
    }
    const shouldShowInitialLoading = !get().selectedReport;

    if (shouldShowInitialLoading) {
      set({ isLoadingReport: true });
    }

    try {
      const report = normalizeSelectedReport(await historyApi.getDetail(recordId));
      if (requestId !== reportRequestSeq || (options.shouldCommit && !options.shouldCommit())) {
        if (requestId === reportRequestSeq && get().isLoadingReport) {
          set({ isLoadingReport: false });
        }
        return { status: 'stale' };
      }

      if (options.validateReport && !options.validateReport(report)) {
        set({ isLoadingReport: false });
        return { status: 'rejected', report };
      }

      if (options.pinSnapshot) {
        pinnedSnapshotRevision += 1;
        pinnedSnapshotReportId = report.meta.id ?? recordId;
        pendingUnpinByTaskId.clear();
      } else if (isUserInitiated) {
        unpinCurrentSnapshot();
      }
      if (pinnedEmptyScopeLocked) {
        pinnedEmptyScopeLocked = false;
        pinnedEmptyScopeRevision += 1;
      }
      set({
        selectedReport: report,
        error: null,
        isLoadingReport: false,
      });

      if (!report.meta.stockCode) {
        stockHistoryRequestSeq += 1;
        resetStockHistoryState(set);
        set({ isHistoryTrendOpen: false });
        return { status: 'selected', report };
      }

      if (get().isHistoryTrendOpen) {
        await fetchStockHistory(get, set, { reset: true });
      }
      return { status: 'selected', report };
    } catch (error) {
      if (requestId !== reportRequestSeq || (options.shouldCommit && !options.shouldCommit())) {
        if (requestId === reportRequestSeq && get().isLoadingReport) {
          set({ isLoadingReport: false });
        }
        return { status: 'stale' };
      }

      set({
        ...(options.suppressError ? {} : { error: getParsedApiError(error) }),
        isLoadingReport: false,
      });
      return { status: 'failed', error };
    } finally {
      if (isUserInitiated && manualSelectionRequestId === requestId) {
        manualSelectionRequestId = 0;
      }
    }
  },

  cancelPendingReportSelection: () => {
    reportRequestSeq += 1;
    manualSelectionRequestSeq += 1;
    manualSelectionRequestId = 0;
    if (get().isLoadingReport) {
      set({ isLoadingReport: false });
    }
  },

  clearSelectedReport: (options) => {
    reportRequestSeq += 1;
    manualSelectionRequestSeq += 1;
    manualSelectionRequestId = 0;
    unpinCurrentSnapshot();
    pinnedEmptyScopeRevision += 1;
    pinnedEmptyScopeLocked = Boolean(options?.lockEmptyScope);
    stockHistoryRequestSeq += 1;
    resetStockHistoryState(set);
    set({
      selectedReport: null,
      isLoadingReport: false,
      isHistoryTrendOpen: false,
    });
  },

  lockEmptyReportScope: () => {
    manualSelectionRequestSeq += 1;
    pinnedEmptyScopeLocked = true;
    pinnedEmptyScopeRevision += 1;
  },

  unlockEmptyReportScope: () => {
    if (pinnedEmptyScopeLocked) {
      pinnedEmptyScopeLocked = false;
      pinnedEmptyScopeRevision += 1;
    }
  },

  toggleHistorySelection: (recordId) => {
    const selected = new Set(get().selectedHistoryIds);
    if (selected.has(recordId)) {
      selected.delete(recordId);
    } else {
      selected.add(recordId);
    }

    set({ selectedHistoryIds: Array.from(selected) });
  },

  toggleSelectAllVisible: () => {
    const visibleIds = get().historyItems.map((item) => item.id);
    const selectedIds = get().selectedHistoryIds;
    const visibleSet = new Set(visibleIds);
    const allSelected = visibleIds.length > 0 && visibleIds.every((id) => selectedIds.includes(id));

    set({
      selectedHistoryIds: allSelected
        ? selectedIds.filter((id) => !visibleSet.has(id))
        : Array.from(new Set([...selectedIds, ...visibleIds])),
    });
  },

  deleteSelectedHistory: async () => {
    const state = get();
    const recordIds = Array.from(new Set(state.selectedHistoryIds));
    if (recordIds.length === 0 || state.isDeletingHistory) {
      return;
    }

    set({ isDeletingHistory: true });
    try {
      await historyApi.deleteRecords(recordIds);

      const deletedIds = new Set(recordIds);
      const selectedWasDeleted = state.selectedReport?.meta.id !== undefined
        && deletedIds.has(state.selectedReport.meta.id);

      set({ selectedHistoryIds: [] });

      const freshPage = await fetchHistory(get, set, { reset: true });

      if (selectedWasDeleted) {
        unpinCurrentSnapshot();
        const nextItem = freshPage?.items?.[0];
        if (nextItem) {
          await get().selectHistoryItem(nextItem.id, false);
        } else {
          stockHistoryRequestSeq += 1;
          resetStockHistoryState(set);
          set({
            isHistoryTrendOpen: false,
            selectedReport: null,
          });
        }
      }
    } catch (error) {
      set({ error: getParsedApiError(error) });
    } finally {
      set({ isDeletingHistory: false });
    }
  },

  toggleMarketReviewHistorySelection: (recordId) => {
    const selected = new Set(get().selectedMarketReviewHistoryIds);
    if (selected.has(recordId)) {
      selected.delete(recordId);
    } else {
      selected.add(recordId);
    }

    set({ selectedMarketReviewHistoryIds: Array.from(selected) });
  },

  toggleSelectAllVisibleMarketReviewHistory: () => {
    const visibleIds = get().marketReviewHistoryItems.map((item) => item.id);
    const selectedIds = get().selectedMarketReviewHistoryIds;
    const visibleSet = new Set(visibleIds);
    const allSelected = visibleIds.length > 0 && visibleIds.every((id) => selectedIds.includes(id));

    set({
      selectedMarketReviewHistoryIds: allSelected
        ? selectedIds.filter((id) => !visibleSet.has(id))
        : Array.from(new Set([...selectedIds, ...visibleIds])),
    });
  },

  deleteSelectedMarketReviewHistory: async () => {
    const state = get();
    const recordIds = Array.from(new Set(state.selectedMarketReviewHistoryIds));
    if (recordIds.length === 0 || state.isDeletingMarketReviewHistory) {
      return;
    }

    set({ isDeletingMarketReviewHistory: true });
    try {
      await historyApi.deleteRecords(recordIds);

      const deletedIds = new Set(recordIds);
      const selectedWasDeleted = state.selectedReport?.meta.id !== undefined
        && state.selectedReport.meta.reportType === 'market_review'
        && deletedIds.has(state.selectedReport.meta.id);

      set({ selectedMarketReviewHistoryIds: [] });

      const freshPage = await fetchMarketReviewHistory(get, set, { reset: true });

      if (selectedWasDeleted) {
        unpinCurrentSnapshot();
        const nextItem = freshPage?.items?.[0];
        if (nextItem) {
          await get().selectHistoryItem(nextItem.id, false);
        } else {
          set({ selectedReport: null });
        }
      }
    } catch (error) {
      set({ error: getParsedApiError(error) });
    } finally {
      set({ isDeletingMarketReviewHistory: false });
    }
  },

  submitAnalysis: async (options) => {
    const state = get();
    const rawStockCode = options?.stockCode ?? state.query;
    const stockCodeInput = rawStockCode.trim();
    const stockName = options?.stockName;
    const selectionSource = options?.selectionSource ?? state.selectionSource;
    const originalQuery = (options?.originalQuery ?? state.query).trim();
    const notify = options?.notify ?? state.notify;
    const forceRefresh = options?.forceRefresh ?? false;
    const skills = options?.skills;

    const language = resolveActiveUiLanguage();

    if (!stockCodeInput) {
      set(buildInlineInputErrorState((lang) => (lang === 'en' ? 'Please enter a stock code' : '请输入股票代码')));
      return;
    }

    const registeredIndexCanonical = resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, stockCodeInput)
      ?? (options?.assetType === 'index' && options?.resolvedTargetCode ? options.resolvedTargetCode : null);
    const validationCandidate = !looksLikeStockCode(stockCodeInput) && registeredIndexCanonical
      ? registeredIndexCanonical
      : stockCodeInput;

    if (selectionSource !== 'autocomplete' && isObviouslyInvalidStockQuery(validationCandidate)) {
      set(
        buildInlineInputErrorState((lang) => (
          lang === 'en' ? 'Please enter a valid stock code or stock name' : '请输入有效的股票代码或股票名称'
        )),
      );
      return;
    }

    let normalizedStockCode = validationCandidate;
    if (selectionSource === 'autocomplete' || looksLikeStockCode(validationCandidate)) {
      const { valid, normalized } = validateStockCode(validationCandidate, language);
      if (!valid) {
        set(
          buildInlineInputErrorState((lang) => (
            validateStockCode(validationCandidate, lang).message
            ?? (lang === 'en' ? 'Invalid stock code format' : '股票代码格式不正确')
          )),
        );
        return;
      }
      normalizedStockCode = normalized;
    }

    set({
      ...clearInlineInputErrorState,
      ...clearInlineDuplicateErrorState,
      error: null,
      isAnalyzing: true,
    });

    const pinToken = createSubmissionPinToken(state.selectedReport);
    const requestId = ++analyzeRequestSeq;
    try {
      const analyzeResponse = await analysisApi.analyzeAsync({
        stockCode: normalizedStockCode,
        reportType: 'detailed',
        stockName,
        originalQuery: originalQuery || stockCodeInput,
        selectionSource,
        notify,
        forceRefresh,
        skills,
        ...(options?.reportLanguage !== undefined && { reportLanguage: options.reportLanguage }),
      });

      if (requestId !== analyzeRequestSeq) {
        return;
      }

      if ('accepted' in analyzeResponse) {
        const batchTargets: SubmittedTargetRef[] = [
          ...(Array.isArray(analyzeResponse.accepted)
            ? analyzeResponse.accepted.map((item) => ({
                stockCode: item.stockCode,
                assetType: item.assetType ?? null,
                taskId: item.taskId,
              }))
            : []),
          ...(Array.isArray(analyzeResponse.duplicates)
            ? analyzeResponse.duplicates.map((dup) => ({
                stockCode: dup.stockCode,
                taskId: dup.existingTaskId,
              }))
            : []),
        ];
        await get().reconcileSubmissionPinToken(pinToken, batchTargets);
      } else {
        unlockEmptyScopeForToken(pinToken);
        const reportAtSubmit = pinToken.reportAtSubmit;
        if (
          pinToken.pinReportId !== null
          && pinnedSnapshotReportId === pinToken.pinReportId
          && pinnedSnapshotRevision === pinToken.pinRevision
          && reportAtSubmit?.meta.id === pinToken.pinReportId
          && get().selectedReport?.meta.id === pinToken.pinReportId
        ) {
          const acceptedTaskId = typeof analyzeResponse?.taskId === 'string'
            ? analyzeResponse.taskId.trim()
            : '';
          const candidateTaskIds = acceptedTaskId ? [acceptedTaskId] : [];
          const existingTask = acceptedTaskId
            ? (
              get().activeTasks.find((task) => task.taskId === acceptedTaskId)
              ?? completedTasksDuringPinSubmit.get(`task:${acceptedTaskId}`)?.task
            )
            : undefined;
          const queuedCode = typeof analyzeResponse?.message === 'string'
            ? QUEUED_TASK_MESSAGE_CODE_RE.exec(analyzeResponse.message.trim())?.[1]
            : undefined;
          const isCodeLikeSubmission = selectionSource === 'autocomplete'
            || options?.assetType === 'index'
            || Boolean(registeredIndexCanonical)
            || /^(?:csi\d{6}|\d{6}\.csi)$/i.test(stockCodeInput)
            || looksLikeStockCode(stockCodeInput)
            || /^\d+$/.test(stockCodeInput);

          if (existingTask) {
            if (
              existingTask.reportType !== 'market_review'
              && doesTargetMatchPinnedReport(existingTask.stockCode, existingTask.assetType ?? null, reportAtSubmit)
            ) {
              await unpinAndReplayForToken(get, pinToken, candidateTaskIds);
            }
          } else if (queuedCode) {
            if (doesTargetMatchPinnedReport(queuedCode, undefined, reportAtSubmit)) {
              await unpinAndReplayForToken(get, pinToken, candidateTaskIds);
            }
          } else if (options?.resolvedTargetCode) {
            if (doesTargetMatchPinnedReport(options.resolvedTargetCode, options.assetType ?? 'stock', reportAtSubmit)) {
              await unpinAndReplayForToken(get, pinToken, candidateTaskIds);
            }
          } else if (isCodeLikeSubmission) {
            if (doesTargetMatchPinnedReport(stockCodeInput, options?.assetType, reportAtSubmit)) {
              await unpinAndReplayForToken(get, pinToken, candidateTaskIds);
            }
          } else {
            const currentStockCode = (reportAtSubmit.meta.stockCode ?? '').trim();
            const pinnedIndexCanonical = resolveRegisteredIndexCanonical(FALLBACK_REGISTERED_INDICES, currentStockCode);
            const pinnedIsIndex = reportAtSubmit.meta.assetType === 'index'
              || (reportAtSubmit.meta.assetType == null && Boolean(pinnedIndexCanonical));
            let unpinnedImmediately = false;
            if (!pinnedIsIndex && !options?.isAmbiguousName) {
              const submittedNameKey = normalizeStockNameForMatch(stockCodeInput);
              const pinnedNameKey = normalizeStockNameForMatch(reportAtSubmit.meta.stockName);
              if (submittedNameKey.length > 0 && submittedNameKey === pinnedNameKey) {
                await unpinAndReplayForToken(get, pinToken, candidateTaskIds);
                unpinnedImmediately = true;
              }
            }
            if (!unpinnedImmediately && acceptedTaskId) {
              pendingUnpinByTaskId.set(acceptedTaskId, {
                pinReportId: pinToken.pinReportId,
                pinRevision: pinToken.pinRevision,
              });
            }
          }
        }
      }
      set({
        query: '',
        selectionSource: 'manual',
      });
    } catch (error) {
      if (requestId !== analyzeRequestSeq) {
        return;
      }

      if (error instanceof DuplicateTaskError) {
        await get().reconcileSubmissionPinToken(pinToken, [
          { stockCode: error.stockCode, taskId: error.existingTaskId },
        ]);
        set(buildDuplicateErrorState(error.stockCode));
        return;
      }

      set({ error: getParsedApiError(error, resolveActiveUiLanguage()) });
    } finally {
      releaseSubmissionPinTokenInternal(pinToken.id);
      if (requestId === analyzeRequestSeq) {
        set({ isAnalyzing: false });
      }
    }
  },

  captureSubmissionPinToken: () => createSubmissionPinToken(get().selectedReport),

  reconcileSubmissionPinToken: async (token, targets) => {
    unlockEmptyScopeForToken(token);
    const reportAtSubmit = token.reportAtSubmit;
    if (
      token.pinReportId === null
      || pinnedSnapshotReportId !== token.pinReportId
      || pinnedSnapshotRevision !== token.pinRevision
      || reportAtSubmit?.meta.id !== token.pinReportId
      || get().selectedReport?.meta.id !== token.pinReportId
    ) {
      return;
    }
    const matchingTargets = targets.filter((target) => (
      doesTargetMatchPinnedReport(target.stockCode, target.assetType ?? null, reportAtSubmit)
    ));
    if (matchingTargets.length === 0) {
      return;
    }
    const candidateTaskIds = matchingTargets
      .map((target) => (target.taskId ?? '').trim())
      .filter((taskId) => taskId.length > 0);
    await unpinAndReplayForToken(get, token, candidateTaskIds);
  },

  releaseSubmissionPinToken: (token) => {
    releaseSubmissionPinTokenInternal(token.id);
  },

  syncTaskCreated: (task) => {
    resolvePendingUnpinForTask(task, get().selectedReport);
    if (dismissedTaskIds.has(task.taskId)) {
      return;
    }
    if (get().activeTasks.some((item) => item.taskId === task.taskId)) {
      return;
    }
    activeTaskLocalRevision += 1;
    activeTaskRevisions.set(task.taskId, activeTaskLocalRevision);
    set({ activeTasks: [...get().activeTasks, task] });
  },

  syncTaskUpdated: (task) => {
    resolvePendingUnpinForTask(task, get().selectedReport);
    if (dismissedTaskIds.has(task.taskId)) {
      return;
    }
    const currentTasks = get().activeTasks;
    const index = currentTasks.findIndex((item) => item.taskId === task.taskId);
    if (index >= 0) {
      const merged = mergeTaskUpdate(currentTasks[index], task, { incomingMayBeStale: false });
      if (merged === currentTasks[index]) {
        return;
      }
      const nextTasks = [...currentTasks];
      nextTasks[index] = merged;
      activeTaskLocalRevision += 1;
      activeTaskRevisions.set(task.taskId, activeTaskLocalRevision);
      set({ activeTasks: nextTasks });
    }
  },

  syncTaskFailed: (task) => {
    get().syncTaskUpdated(task);
    const error = task.error
      ? getParsedApiError(task.error)
      : createLocalizedParsedApiError((language) => getParsedApiError(
          language === 'en' ? 'Analysis failed' : '分析失败',
          language,
        ));
    set({ error });
  },

  refreshActiveTasks: async () => {
    const requestId = ++activeTaskRequestSeq;
    const localRevisionAtRequest = activeTaskLocalRevision;
    try {
      const response = await analysisApi.getTasks({
        status: 'pending,processing,cancel_requested',
        limit: 100,
      });
      if (requestId !== activeTaskRequestSeq) {
        return;
      }

      const remoteTasks = response.tasks.filter(
        (task) => !dismissedTaskIds.has(task.taskId),
      );
      for (const task of remoteTasks) {
        resolvePendingUnpinForTask(task, get().selectedReport);
      }
      const remoteTaskIds = new Set(remoteTasks.map((task) => task.taskId));
      const remoteTaskById = new Map(remoteTasks.map((task) => [task.taskId, task]));
      const activeTaskCount = response.pending
        + response.processing
        + response.tasks.filter((task) => task.status === 'cancel_requested').length;
      const isCompleteSnapshot = response.tasks.length === activeTaskCount;
      const canPruneLocalTasks = isCompleteSnapshot && activeTaskLocalRevision === localRevisionAtRequest;

      const currentTasks = get().activeTasks;
      const retainedTasks = currentTasks
        .filter((task) => !dismissedTaskIds.has(task.taskId))
        .filter((task) => !canPruneLocalTasks || remoteTaskIds.has(task.taskId));

      const nextTasks = retainedTasks.map((task) => {
        const remoteTask = remoteTaskById.get(task.taskId);
        if (!remoteTask) {
          return task;
        }
        const updatedLocallyAfterRequest = (activeTaskRevisions.get(task.taskId) ?? 0) > localRevisionAtRequest;
        return mergeTaskUpdate(task, remoteTask, { incomingMayBeStale: updatedLocallyAfterRequest });
      });

      const localTaskIds = new Set(nextTasks.map((task) => task.taskId));
      for (const task of remoteTasks) {
        if (!localTaskIds.has(task.taskId)) {
          nextTasks.push(task);
        }
      }

      const hasActiveTaskChanges = nextTasks.length !== currentTasks.length
        || nextTasks.some((task, index) => task !== currentTasks[index]);
      if (hasActiveTaskChanges) {
        activeTaskLocalRevision += 1;
        const nextTaskIds = new Set(nextTasks.map((task) => task.taskId));
        for (const taskId of activeTaskRevisions.keys()) {
          if (!nextTaskIds.has(taskId)) {
            activeTaskRevisions.delete(taskId);
          }
        }
        for (const task of nextTasks) {
          if (!activeTaskRevisions.has(task.taskId)) {
            activeTaskRevisions.set(task.taskId, activeTaskLocalRevision);
          }
        }
        set({ activeTasks: nextTasks });
      }
    } catch {
      // Keep the current task panel when reconciliation cannot reach the API.
    }
  },

  removeTask: (taskId) => {
    dismissedTaskIds.add(taskId);
    activeTaskRevisions.delete(taskId);
    const currentTasks = get().activeTasks;
    const nextTasks = currentTasks.filter((task) => task.taskId !== taskId);
    if (nextTasks.length !== currentTasks.length) {
      activeTaskLocalRevision += 1;
    }
    set({ activeTasks: nextTasks });
  },

  resetDashboardState: () => {
    historyRequestSeq += 1;
    marketReviewHistoryRequestSeq += 1;
    stockHistoryRequestSeq += 1;
    reportRequestSeq += 1;
    analyzeRequestSeq += 1;
    manualSelectionRequestSeq += 1;
    manualSelectionRequestId = 0;
    unpinCurrentSnapshot();
    pinnedEmptyScopeLocked = false;
    pinnedEmptyScopeRevision += 1;
    stockBarRequestSeq += 1;
    activeTaskRequestSeq += 1;
    activeTaskLocalRevision += 1;
    dismissedTaskIds.clear();
    activeTaskRevisions.clear();
    pendingCompletedTaskSelectionKeys.clear();
    inFlightPinTokens.clear();
    completedTasksDuringPinSubmit.clear();
    set({ ...initialState });
  },

  loadStockBar: async () => {
    const state = get();
    if (state.isLoadingStockBar) return;
    const requestSeq = ++stockBarRequestSeq;
    set({ isLoadingStockBar: true });
    try {
      const response = await historyApi.getStockBarList({
        startDate: getRecentStartDate(90),
        endDate: getTodayInShanghai(),
      });
      if (requestSeq !== stockBarRequestSeq) {
        return;
      }
      set({ stockBarItems: response.items, stockBarRefreshFailed: false });
    } catch {
      if (requestSeq !== stockBarRequestSeq) {
        return;
      }
      set({ stockBarRefreshFailed: true });
    } finally {
      if (requestSeq === stockBarRequestSeq) {
        set({ isLoadingStockBar: false });
      }
    }
  },

  refreshStockBar: async () => {
    const requestSeq = ++stockBarRequestSeq;
    set({ isLoadingStockBar: true });
    try {
      const response = await historyApi.getStockBarList({
        startDate: getRecentStartDate(90),
        endDate: getTodayInShanghai(),
      });
      if (requestSeq !== stockBarRequestSeq) {
        return;
      }
      set({ stockBarItems: response.items, stockBarRefreshFailed: false });
    } catch {
      if (requestSeq !== stockBarRequestSeq) {
        return;
      }
      set({ stockBarRefreshFailed: true });
    } finally {
      if (requestSeq === stockBarRequestSeq) {
        set({ isLoadingStockBar: false });
      }
    }
  },
}));
