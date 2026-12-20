import type React from 'react';
import { useEffect, useMemo, useState } from 'react';
import type { AnalysisReport, DecisionAction, HistoryItem, StockHistoryFilters, StockHistoryRange } from '../../types/analysis';
import { getSentimentColor } from '../../types/analysis';
import {
  buildDecisionActionLabelMap,
  getDecisionActionLabel,
  getDecisionActionTone,
  type DecisionActionLabelMap,
  type DecisionActionTone,
} from '../../utils/decisionAction';
import { formatDateTime, formatShortDateTime } from '../../utils/format';
import { areAssetAwareCodesEquivalent } from '../../utils/stockCode';
import { Badge, Button, Card } from '../common';
import { DashboardStateBlock } from '../dashboard';
import { useUiLanguage } from '../../contexts/UiLanguageContext';
import type { UiLanguage, UiTextKey } from '../../i18n/uiText';

interface StockHistoryTrendDrawerProps {
  report: AnalysisReport;
  items: HistoryItem[];
  deltaItems?: HistoryItem[];
  total: number;
  hasMore: boolean;
  isLoading: boolean;
  isLoadingMore: boolean;
  error?: unknown;
  filters: StockHistoryFilters;
  onClose: () => void;
  onRangeChange: (range: StockHistoryRange) => void;
  onLoadMore: () => void;
  onSelectRecord: (recordId: number) => void;
  onRetry: () => void;
}

const RANGE_OPTIONS: Array<{ value: StockHistoryRange; labelKey: UiTextKey }> = [
  { value: 'all', labelKey: 'stockTrend.allHistory' },
  { value: '30d', labelKey: 'stockTrend.window30' },
  { value: '90d', labelKey: 'stockTrend.window90' },
];

const isPresent = <T,>(value: T | null | undefined): value is T =>
  value !== undefined && value !== null && value !== '';

const formatNumber = (value?: number, digits = 2): string =>
  typeof value === 'number' && Number.isFinite(value) ? value.toFixed(digits) : '--';

const formatChangePct = (value?: number): string => {
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    return '--';
  }
  const sign = value > 0 ? '+' : '';
  return `${sign}${value.toFixed(2)}%`;
};

const formatHistoryTime = (value?: string | null, language?: UiLanguage): string =>
  formatShortDateTime(value, language);

const getPriceChangeStyle = (value?: number): React.CSSProperties | undefined => {
  if (typeof value !== 'number' || !Number.isFinite(value) || value === 0) {
    return undefined;
  }
  return { color: value > 0 ? 'var(--home-price-up)' : 'var(--home-price-down)' };
};

const formatModelName = (value: string | undefined, t: (key: UiTextKey, params?: Record<string, string | number>) => string): string => {
  const model = value?.trim();
  if (!model) {
    return t('stockTrend.neverRecorded');
  }
  const parts = model.split('/').filter(Boolean);
  return parts[parts.length - 1] || model;
};

type AdviceSource = Pick<HistoryItem, 'operationAdvice' | 'trendPrediction' | 'action' | 'actionLabel'>;

const formatAdviceParts = (item: AdviceSource, actionLabels: DecisionActionLabelMap): string[] => {
  const actionLabel = getDecisionActionLabel(item.action, item.actionLabel, null, null, actionLabels);
  const adviceText = actionLabel || item.operationAdvice?.trim();
  const parts = [actionLabel?.trim(), item.trendPrediction?.trim()]
    .filter((part): part is string => Boolean(part));
  if (!actionLabel && adviceText) {
    return [adviceText, ...(item.trendPrediction?.trim() ? [item.trendPrediction.trim()] : [])];
  }
  return parts.length ? parts : ['--'];
};

const formatAdvice = (item: AdviceSource, actionLabels: DecisionActionLabelMap): string =>
  formatAdviceParts(item, actionLabels)[0];

const MS_PER_DAY = 86_400_000;
const MARKET_REVIEW_HISTORY_CODE = 'MARKET';
const ISO_DATE_PREFIX_RE = /^(\d{4})-(\d{2})-(\d{2})(?:$|[T ])/;

const isMarketReviewReport = (report: AnalysisReport): boolean =>
  report.meta.reportType === 'market_review' ||
  (report.meta.stockCode ?? '').trim().toUpperCase() === MARKET_REVIEW_HISTORY_CODE;

const isMarketReviewItem = (item: HistoryItem): boolean =>
  item.reportType === 'market_review' ||
  (item.stockCode ?? '').trim().toUpperCase() === MARKET_REVIEW_HISTORY_CODE;

interface DatedHistoryEntry {
  item: HistoryItem;
  timestampMs: number;
  subMsMicros: number;
}

const getSortedValidEntries = (items: HistoryItem[]): DatedHistoryEntry[] => {
  const seenIds = new Set<number>();
  const validEntries: DatedHistoryEntry[] = [];

  for (const item of items) {
    if (seenIds.has(item.id)) {
      continue;
    }
    seenIds.add(item.id);
    const instant = parseCreatedAtInstant(item.createdAt);
    if (instant === null) {
      continue;
    }
    validEntries.push({
      item,
      timestampMs: instant.timestampMs,
      subMsMicros: instant.subMsMicros,
    });
  }

  validEntries.sort(
    (a, b) =>
      b.timestampMs - a.timestampMs ||
      b.subMsMicros - a.subMsMicros ||
      b.item.id - a.item.id,
  );
  return validEntries;
};

const getTargetEntries = (
  sortedEntries: DatedHistoryEntry[],
  report: AnalysisReport,
): DatedHistoryEntry[] => {
  if (isMarketReviewReport(report)) {
    return sortedEntries.filter((entry) => isMarketReviewItem(entry.item));
  }
  return sortedEntries.filter(
    (entry) =>
      !isMarketReviewItem(entry.item) &&
      areAssetAwareCodesEquivalent(
        entry.item.stockCode,
        entry.item.assetType,
        report.meta.stockCode,
        report.meta.assetType,
      ),
  );
};

interface ParsedInstant {
  timestampMs: number;
  subMsMicros: number;
}

const FRACTIONAL_SECONDS_RE = /[T ]\d{2}:\d{2}:\d{2}\.(\d+)/;

const parseCreatedAtInstant = (value?: string | null): ParsedInstant | null => {
  if (typeof value !== 'string') {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const datePrefix = ISO_DATE_PREFIX_RE.exec(trimmed);
  if (datePrefix) {
    const year = Number(datePrefix[1]);
    const month = Number(datePrefix[2]);
    const day = Number(datePrefix[3]);
    const check = new Date(Date.UTC(year, month - 1, day));
    if (
      check.getUTCFullYear() !== year ||
      check.getUTCMonth() !== month - 1 ||
      check.getUTCDate() !== day
    ) {
      return null;
    }
  }
  const fracMatch = FRACTIONAL_SECONDS_RE.exec(trimmed);
  const micros = fracMatch ? Number(fracMatch[1].slice(0, 6).padEnd(6, '0')) : 0;
  // Normalize fractional digits to 3-digit ms before Date.parse so engines never round >= .xxx500 up by 1ms.
  const normalizedForParse = fracMatch
    ? trimmed.replace(
        /\.\d+/,
        `.${String(Math.floor(micros / 1000)).padStart(3, '0')}`,
      )
    : trimmed;
  const ms = Date.parse(normalizedForParse);
  if (!Number.isFinite(ms)) {
    return null;
  }
  return {
    timestampMs: ms,
    subMsMicros: micros % 1000,
  };
};

interface ComparableAdvice {
  action: DecisionAction | null;
  label: string;
  tone: DecisionActionTone;
}

const resolveStandaloneInjectedId = (
  items: HistoryItem[],
  report: AnalysisReport,
  hasMore: boolean,
): number | null => {
  if (!hasMore) {
    return null;
  }
  // Standalone fallback when caller omits `deltaItems`: detect the prepended
  // older selected report pattern produced by `includeSelectedReport`.
  if (items.length >= 2 && items[0].id === report.meta.id) {
    const first = parseCreatedAtInstant(items[0].createdAt);
    const second = parseCreatedAtInstant(items[1].createdAt);
    if (
      first !== null &&
      second !== null &&
      (first.timestampMs < second.timestampMs ||
        (first.timestampMs === second.timestampMs && first.subMsMicros < second.subMsMicros))
    ) {
      return items[0].id;
    }
  }
  return null;
};

const resolveComparableAdvice = (
  item: AdviceSource,
  actionLabels: DecisionActionLabelMap,
): ComparableAdvice | null => {
  // Only compare structured `action` or explicit `actionLabel`; raw `operationAdvice`
  // can be ambiguous/unparsed across languages (e.g. "buy or sell" vs "买入或卖出").
  const structuredLabel = getDecisionActionLabel(item.action, item.actionLabel, null, null, actionLabels);
  const label = (structuredLabel || '').trim();
  if (!label) {
    return null;
  }
  return {
    action: item.action ?? null,
    label,
    tone: getDecisionActionTone(item.action, item.actionLabel, item.operationAdvice),
  };
};

interface LatestDelta {
  scoreDelta: number | null;
  scoreDeltaText: string | null;
  actionDelta: {
    changed: boolean;
    previousLabel: string;
    previousTone: DecisionActionTone;
    latestLabel: string;
    latestTone: DecisionActionTone;
  } | null;
  elapsedDays: number | null;
}

const normalizeScoreDelta = (latestScore?: number, previousScore?: number): number | null => {
  if (
    typeof latestScore !== 'number' ||
    !Number.isFinite(latestScore) ||
    typeof previousScore !== 'number' ||
    !Number.isFinite(previousScore)
  ) {
    return null;
  }
  const raw = latestScore - previousScore;
  const rounded = Number.isInteger(raw) ? raw : Number(raw.toFixed(1));
  return rounded === 0 ? 0 : rounded;
};

const computeLatestDelta = (
  targetEntries: DatedHistoryEntry[],
  report: AnalysisReport,
  actionLabels: DecisionActionLabelMap,
): LatestDelta | null => {
  // Market review history shares `MARKET` across regions/languages and stores a
  // placeholder score (50) plus localized "view review" copy, never a trading signal delta.
  if (isMarketReviewReport(report) || targetEntries.length < 2) {
    return null;
  }

  // `targetEntries` is already deduped by id, sorted newest-first by valid timestamp
  // (id desc tie-break), and filtered to records asset-aware equivalent to `report.meta`.
  const latest = targetEntries[0];
  const previous = targetEntries[1];

  const scoreDelta = normalizeScoreDelta(latest.item.sentimentScore, previous.item.sentimentScore);
  const scoreDeltaText = scoreDelta === null
    ? null
    : scoreDelta > 0
      ? `+${scoreDelta}`
      : `${scoreDelta}`;

  const latestAdvice = resolveComparableAdvice(latest.item, actionLabels);
  const previousAdvice = resolveComparableAdvice(previous.item, actionLabels);
  const actionDelta = latestAdvice && previousAdvice
    ? {
        changed:
          latestAdvice.action && previousAdvice.action
            ? latestAdvice.action !== previousAdvice.action
            : latestAdvice.label !== previousAdvice.label,
        previousLabel: previousAdvice.label,
        previousTone: previousAdvice.tone,
        latestLabel: latestAdvice.label,
        latestTone: latestAdvice.tone,
      }
    : null;

  if (scoreDelta === null && actionDelta === null) {
    return null;
  }

  const elapsedDays = latest.timestampMs >= previous.timestampMs
    ? Math.floor((latest.timestampMs - previous.timestampMs) / MS_PER_DAY)
    : null;

  return {
    scoreDelta,
    scoreDeltaText,
    actionDelta,
    elapsedDays,
  };
};

const getScoreDeltaClassName = (delta: number): string => {
  if (delta > 0) return 'text-success';
  if (delta < 0) return 'text-danger';
  return 'text-secondary-text';
};

const summarizeView = (
  items: HistoryItem[],
  report: AnalysisReport,
  t: (key: UiTextKey, params?: Record<string, string | number>) => string,
  actionLabels: DecisionActionLabelMap,
  language: UiLanguage,
  currentId?: number,
  latestItem?: HistoryItem,
) => {
  const scores = items
    .map((item) => item.sentimentScore)
    .filter((score): score is number => typeof score === 'number' && Number.isFinite(score));
  const current = items.find((item) => item.id === currentId) || items[0];
  const models = new Map<string, number>();
  items.forEach((item) => {
    const model = formatModelName(item.modelUsed, t);
    models.set(model, (models.get(model) || 0) + 1);
  });

  const averageScore = scores.length
    ? scores.reduce((sum, score) => sum + score, 0) / scores.length
    : undefined;
  const modelEntries = Array.from(models.entries()).sort((a, b) => b[1] - a[1]);
  const currentModel = formatModelName(current?.modelUsed || report.meta.modelUsed, t);

  return {
    currentScore: current?.sentimentScore ?? report.summary.sentimentScore,
    currentAdvice: current
      ? formatAdvice(current, actionLabels)
      : formatAdvice({
          operationAdvice: report.summary.operationAdvice,
          action: report.summary.action,
          actionLabel: report.summary.actionLabel,
          trendPrediction: report.summary.trendPrediction,
        }, actionLabels),
    averageScore,
    latestTime: formatDateTime(latestItem?.createdAt || report.meta.createdAt, language),
    modelSummary: modelEntries
      .map(([model, count]) => `${model} ${t('stockTrend.modelCountSuffix', { count })}`)
      .join(' / ') || t('stockTrend.neverRecorded'),
    currentModel,
    modelCount: modelEntries.length,
  };
};

const MetricCard: React.FC<{ label: string; value: React.ReactNode; hint?: string; title?: string }> = ({
  label,
  value,
  hint,
  title,
}) => (
  <div className="rounded-xl border border-border/70 bg-background/45 px-4 py-3">
    <p className="text-xs text-secondary-text">{label}</p>
    <p className="mt-1 truncate text-lg font-semibold text-foreground" title={title}>
      {value}
    </p>
    {hint ? <p className="mt-1 text-xs text-muted-text">{hint}</p> : null}
  </div>
);

const RangeControls: React.FC<{
  filters: StockHistoryFilters;
  onRangeChange: (range: StockHistoryRange) => void;
}> = ({ filters, onRangeChange }) => {
  const { t } = useUiLanguage();

  return (
    <div className="flex flex-wrap items-center gap-2">
      {RANGE_OPTIONS.map((option) => (
        <button
          key={option.value}
          type="button"
          onClick={() => onRangeChange(option.value)}
          className={`rounded-lg border px-3 py-1.5 text-xs font-medium transition-colors ${
            filters.range === option.value
              ? 'border-primary/50 bg-primary/10 text-primary'
              : 'border-border/70 bg-background/50 text-secondary-text hover:bg-hover hover:text-foreground'
          }`}
        >
          {t(option.labelKey)}
        </button>
      ))}
    </div>
  );
};

export const StockHistoryTrendDrawer: React.FC<StockHistoryTrendDrawerProps> = ({
  report,
  items,
  deltaItems,
  total,
  hasMore,
  isLoading,
  isLoadingMore,
  error,
  filters,
  onClose,
  onRangeChange,
  onLoadMore,
  onSelectRecord,
  onRetry,
}) => {
  const { language, t } = useUiLanguage();
  const currentRecordId = report.meta.id;
  const [selectedRecordId, setSelectedRecordId] = useState(currentRecordId);
  const actionLabels = useMemo(() => buildDecisionActionLabelMap(t), [t]);
  const targetEntries = useMemo(
    () => getTargetEntries(getSortedValidEntries(items), report),
    [items, report],
  );
  // Compute delta strictly from the single atomic page-1 snapshot when provided
  // so cross-page OFFSET drift (including count()-vs-OFFSET deletes) can never pair
  // non-adjacent records.
  const deltaEntries = useMemo(() => {
    if (deltaItems !== undefined) {
      return getTargetEntries(getSortedValidEntries(deltaItems), report);
    }
    const injectedId = resolveStandaloneInjectedId(items, report, hasMore);
    return injectedId === null
      ? targetEntries
      : targetEntries.filter((entry) => entry.item.id !== injectedId);
  }, [deltaItems, hasMore, items, report, targetEntries]);
  const summary = useMemo(
    () => summarizeView(items, report, t, actionLabels, language, currentRecordId, targetEntries[0]?.item),
    [actionLabels, currentRecordId, items, language, report, t, targetEntries],
  );
  const latestDelta = useMemo(
    () => computeLatestDelta(deltaEntries, report, actionLabels),
    [actionLabels, deltaEntries, report],
  );

  useEffect(() => {
    setSelectedRecordId(currentRecordId);
  }, [currentRecordId]);

  return (
    <div className="space-y-4 animate-fade-in">
      <Card variant="gradient" padding="md" className="home-panel-card">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="flex items-start gap-3">
            <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-primary/12 text-primary">
              <svg className="h-5 w-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.8} d="M4 19V5m0 14h16M8 17V9m4 8V7m4 10v-5" />
              </svg>
            </div>
            <div>
              <h2 className="text-2xl font-bold text-foreground">{t('stockTrend.title')}</h2>
              <p className="mt-1 text-sm text-secondary-text">
                {report.meta.stockName || report.meta.stockCode} · {report.meta.stockCode}
              </p>
            </div>
          </div>
          <Button variant="secondary" size="sm" onClick={onClose}>
            {t('stockTrend.backToCurrentReport')}
          </Button>
        </div>
      </Card>

      {isLoading ? (
        <DashboardStateBlock loading title={t('stockTrend.loading')} />
      ) : error ? (
        <DashboardStateBlock
          title={t('stockTrend.loadFailed')}
          description={t('common.retry')}
          action={(
            <Button variant="secondary" size="sm" onClick={onRetry}>
              {t('stockTrend.reload')}
            </Button>
          )}
        />
      ) : items.length === 0 ? (
        <Card variant="bordered" padding="md" className="home-panel-card">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <h3 className="text-base font-semibold text-foreground">{t('stockTrend.moreEmptyTitle')}</h3>
              <p className="mt-1 text-sm text-secondary-text">
                {t('stockTrend.moreEmptyDescription')}
              </p>
            </div>
            <RangeControls filters={filters} onRangeChange={onRangeChange} />
          </div>
        </Card>
      ) : (
        <>
          <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-4">
            <MetricCard
              label={t('stockTrend.records')}
              value={t('stockTrend.modelCountSuffix', { count: total || items.length })}
              hint={t('stockTrend.latestTime', { time: summary.latestTime })}
            />
            <MetricCard label={t('stockTrend.currentAdvice')} value={summary.currentAdvice} />
            <MetricCard
              label={t('stockTrend.currentScore')}
              value={formatNumber(summary.currentScore, 0)}
              hint={t('stockTrend.averageScore', { score: formatNumber(summary.averageScore, 1) })}
            />
            <MetricCard
              label={t('stockTrend.model')}
              value={summary.currentModel}
              hint={t('stockTrend.historyModelCount', { count: summary.modelCount })}
              title={summary.modelSummary}
            />
          </div>

          {latestDelta ? (
            <div
              role="region"
              aria-label={t('stockTrend.deltaLabel')}
              data-testid="stock-history-delta-strip"
              className="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-xl border border-border/70 bg-background/45 px-4 py-2.5 text-xs text-secondary-text"
            >
              <span className="font-medium text-foreground">{t('stockTrend.deltaLabel')}</span>
              {latestDelta.scoreDelta !== null && latestDelta.scoreDeltaText !== null ? (
                <span className="inline-flex items-center gap-1.5">
                  <span>{t('stockTrend.deltaScore')}</span>
                  <span className={`font-mono text-sm font-semibold ${getScoreDeltaClassName(latestDelta.scoreDelta)}`}>
                    {latestDelta.scoreDeltaText}
                  </span>
                </span>
              ) : null}
              {latestDelta.actionDelta ? (
                <span className="inline-flex flex-wrap items-center gap-1.5">
                  {latestDelta.actionDelta.changed ? (
                    <>
                      <Badge variant={latestDelta.actionDelta.previousTone} size="sm" className="shadow-none">
                        {latestDelta.actionDelta.previousLabel}
                      </Badge>
                      <span aria-hidden="true" className="text-muted-text">→</span>
                      <Badge variant={latestDelta.actionDelta.latestTone} size="sm" className="shadow-none">
                        {latestDelta.actionDelta.latestLabel}
                      </Badge>
                    </>
                  ) : (
                    <>
                      <Badge variant={latestDelta.actionDelta.latestTone} size="sm" className="shadow-none">
                        {latestDelta.actionDelta.latestLabel}
                      </Badge>
                      <span className="text-muted-text">{t('stockTrend.deltaActionUnchanged')}</span>
                    </>
                  )}
                </span>
              ) : null}
              {latestDelta.elapsedDays !== null ? (
                <span className="font-mono text-muted-text">
                  {latestDelta.elapsedDays === 0
                    ? t('stockTrend.deltaLessThanOneDay')
                    : t('stockTrend.deltaDays', { days: latestDelta.elapsedDays })}
                </span>
              ) : null}
            </div>
          ) : null}

          <Card variant="bordered" padding="md" className="home-panel-card">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <h3 className="text-base font-semibold text-foreground">{t('stockTrend.records')}</h3>
                <p className="mt-1 text-sm text-secondary-text">
                  {t('stockTrend.loadedSummary', { loaded: items.length, total: total || items.length })}
                </p>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <RangeControls filters={filters} onRangeChange={onRangeChange} />
                {hasMore ? (
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={onLoadMore}
                    isLoading={isLoadingMore}
                    loadingText={t('stockTrend.loadingMore')}
                  >
                    {t('stockTrend.loadMore')}
                  </Button>
                ) : null}
              </div>
            </div>

            <div className="mt-4 overflow-hidden rounded-xl border border-border/60 bg-card/30">
              <table className="w-full table-fixed text-left text-sm">
                <colgroup>
                  <col className="w-[15%]" />
                  <col className="w-[11%]" />
                  <col className="w-[7%]" />
                  <col className="w-[9%]" />
                  <col className="w-[9%]" />
                  <col className="w-[7%]" />
                  <col className="w-[9%]" />
                  <col className="w-[22%]" />
                  <col className="w-[11%]" />
                </colgroup>
                <thead className="border-b border-border/60 bg-background/35 text-xs text-secondary-text">
                  <tr>
                    <th className="whitespace-nowrap px-4 py-3 font-medium">{t('stockTrend.time')}</th>
                    <th className="whitespace-nowrap px-4 py-3 font-medium">{t('stockTrend.result')}</th>
                    <th className="whitespace-nowrap px-4 py-3 font-medium">{t('stockTrend.score')}</th>
                    <th className="whitespace-nowrap px-4 py-3 font-medium">{t('stockTrend.stockPrice')}</th>
                    <th className="whitespace-nowrap px-4 py-3 font-medium">{t('stockTrend.changePct')}</th>
                    <th className="whitespace-nowrap px-4 py-3 font-medium">{t('stockTrend.volumeRatio')}</th>
                    <th className="whitespace-nowrap px-4 py-3 font-medium">{t('stockTrend.turnoverRate')}</th>
                    <th className="whitespace-nowrap px-4 py-3 font-medium">{t('stockTrend.model')}</th>
                    <th className="whitespace-nowrap px-4 py-3 font-medium">{t('stockTrend.table.action')}</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border/55">
                  {items.map((item) => {
                    const isSelected = item.id === selectedRecordId;
                    const sentimentColor = isPresent(item.sentimentScore)
                      ? getSentimentColor(item.sentimentScore)
                      : undefined;
                    return (
                      <tr
                        key={item.id}
                        className={`cursor-pointer transition-colors ${
                          isSelected ? 'bg-primary/10 ring-1 ring-inset ring-primary/35' : 'hover:bg-hover/35'
                        }`}
                        onClick={() => setSelectedRecordId(item.id)}
                      >
                        <td className="whitespace-nowrap px-3 py-3 font-mono text-sm text-secondary-text">
                          {formatHistoryTime(item.createdAt, language)}
                        </td>
                        <td className="whitespace-nowrap px-3 py-3">
                          <Badge
                            variant={getDecisionActionTone(item.action, item.actionLabel, item.operationAdvice)}
                            size="sm"
                            className="shadow-none"
                          >
                            {formatAdvice(item, actionLabels)}
                          </Badge>
                        </td>
                        <td
                          className="px-3 py-3 font-mono text-lg font-semibold"
                          style={sentimentColor ? { color: sentimentColor } : undefined}
                        >
                          {formatNumber(item.sentimentScore, 0)}
                        </td>
                        <td className="px-3 py-3 font-mono text-secondary-text">
                          {formatNumber(item.currentPrice, 2)}
                        </td>
                        <td className="px-3 py-3 font-mono font-semibold" style={getPriceChangeStyle(item.changePct)}>
                          {formatChangePct(item.changePct)}
                        </td>
                        <td className="px-3 py-3 font-mono text-secondary-text">
                          {formatNumber(item.volumeRatio, 2)}
                        </td>
                        <td className="px-3 py-3 font-mono text-secondary-text">
                          {formatNumber(item.turnoverRate, 2)}{isPresent(item.turnoverRate) ? '%' : ''}
                        </td>
                        <td className="truncate px-3 py-3 text-secondary-text" title={item.modelUsed || t('stockTrend.noModelTitle')}>
                          {formatModelName(item.modelUsed, t)}
                        </td>
                        <td className="px-3 py-3">
                          <button
                            type="button"
                            className="rounded-lg border border-primary/35 bg-primary/8 px-2.5 py-1 text-xs font-medium text-primary transition-colors hover:bg-primary/14"
                            onClick={(event) => {
                              event.stopPropagation();
                              onSelectRecord(item.id);
                              onClose();
                            }}
                          >
                            {t('stockTrend.report')}
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </Card>
        </>
      )}
    </div>
  );
};
