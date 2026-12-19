import type React from 'react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AlertTriangle, Layers3, ShieldCheck } from 'lucide-react';
import { Pie, PieChart, ResponsiveContainer, Tooltip, Legend, Cell } from 'recharts';
import { decisionSignalsApi } from '../api/decisionSignals';
import { portfolioApi } from '../api/portfolio';
import type { ParsedApiError } from '../api/error';
import { getParsedApiError } from '../api/error';
import { ApiErrorAlert, Card, Badge, ConfirmDialog, EmptyState, InlineAlert, StatusDot } from '../components/common';
import { PortfolioSignalSummary } from '../components/decision-signals/DecisionSignalDisplay';
import { useUiLanguage } from '../contexts/UiLanguageContext';
import { formatUiText } from '../i18n/uiText';
import { PORTFOLIO_TEXT } from '../locales/featureText';
import type { FxRefreshFeedback } from '../utils/portfolioFormat';
import {
  buildFxRefreshFeedback,
  formatBrokerLabel,
  formatCashDirectionLabel,
  formatCorporateActionLabel,
  formatMoney,
  formatPct,
  formatPositionMoney,
  formatPositionPrice,
  formatSideLabel,
  formatSignedPct,
  getCsvCommitVariant,
  getCsvParseVariant,
  getFxRefreshFeedbackVariant,
  getPositionPriceLabel,
  getTodayIso,
  hasPositionPrice,
} from '../utils/portfolioFormat';
import type {
  DecisionSignalItem,
  DecisionSignalMarket,
} from '../types/decisionSignals';
import type {
  PortfolioAccountItem,
  PortfolioCashDirection,
  PortfolioCashLedgerListItem,
  PortfolioCorporateActionListItem,
  PortfolioCorporateActionType,
  PortfolioCostMethod,
  PortfolioImportBrokerItem,
  PortfolioImportCommitResponse,
  PortfolioImportParseResponse,
  PortfolioPositionItem,
  PortfolioRiskResponse,
  PortfolioSide,
  PortfolioSnapshotResponse,
  PortfolioTradeListItem,
} from '../types/portfolio';
import { areStockCodesEquivalent, normalizeStockCode } from '../utils/stockCode';
import { parseDecisionSignalDate } from '../utils/decisionSignalTime';
import { buildDecisionActionLabelMap, getDecisionActionLabel } from '../utils/decisionAction';
import {
  buildPortfolioAccountFingerprint,
  hasDesktopPortfolioPreferencesBridge,
  matchesPortfolioAccountFingerprint,
  normalizePortfolioAccountOption,
  normalizeStoredPortfolioCostMethod,
  readDesktopPortfolioPreferences,
  readStoredPortfolioAccountSnapshot,
  readStoredPortfolioCostMethodSnapshot,
  serializeStoredPortfolioAccount,
  subscribeDesktopPortfolioPreferenceWriteOutcome,
  writeDesktopPortfolioPreferences,
  writeStoredPortfolioAccount,
  writeStoredPortfolioCostMethod,
} from '../utils/portfolioPreferences';
import type {
  PortfolioAccountSelection,
  PortfolioPreferenceWriteResult,
  StoredPortfolioAccountFingerprint,
  StoredPortfolioAccountPreference,
  StoredPortfolioAccountSnapshot,
  StoredPortfolioCostMethodSnapshot,
} from '../utils/portfolioPreferences';

const PIE_COLORS = ['#00d4ff', '#00ff88', '#ffaa00', '#ff7a45', '#7f8cff', '#ff4466'];
const UNCLASSIFIED_SECTOR = 'UNCLASSIFIED';
const DEFAULT_PAGE_SIZE = 20;
const PORTFOLIO_SIGNAL_LOOKUP_CONCURRENCY = 6;
const FALLBACK_BROKERS: PortfolioImportBrokerItem[] = [
  { broker: 'huatai', aliases: [], displayName: '华泰' },
  { broker: 'citic', aliases: ['zhongxin'], displayName: '中信' },
  { broker: 'cmb', aliases: ['cmbchina', 'zhaoshang'], displayName: '招商' },
];

/** 收益/收益率沿用 A 股习惯：红涨绿跌，0 保持中性。 */
function getPnlToneClass(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value) || value === 0) {
    return '';
  }
  return value > 0 ? 'text-price-up' : 'text-price-down';
}

type AccountOption = PortfolioAccountSelection;
type EventType = 'trade' | 'cash' | 'corporate';

type FlatPosition = PortfolioPositionItem & {
  accountId: number;
  accountName: string;
};

type PortfolioSignalLookup = {
  stockCode: string;
  market?: DecisionSignalMarket;
};

type PortfolioSignalLookupResult = {
  items: DecisionSignalItem[];
  error: string | null;
};

type PortfolioPageLanguage = 'zh' | 'en';

const PORTFOLIO_LIMITATION_LABELS: Record<string, Record<PortfolioPageLanguage, string>> = {
  realtime_quote_best_effort: {
    zh: '实时行情为尽力获取',
    en: 'Realtime quotes are best-effort',
  },
  fx_and_cost_basis_partial: {
    zh: '汇率与成本基础为部分口径',
    en: 'FX and cost basis are partial',
  },
  sector_and_risk_metrics_limited: {
    zh: '行业与风险指标覆盖有限',
    en: 'Sector and risk metrics are limited',
  },
};

type PendingDelete =
  | { eventType: 'trade'; id: number; message: string }
  | { eventType: 'cash'; id: number; message: string }
  | { eventType: 'corporate'; id: number; message: string };

type PendingAccountDelete = {
  accountId: number;
  accountName: string;
};

type FxRefreshContext = {
  viewKey: string;
  requestId: number;
};

type CsvCommitResultEntry = {
  result: PortfolioImportCommitResponse;
  dryRun: boolean;
  seq: number;
};

const PORTFOLIO_INPUT_CLASS =
  'input-surface input-focus-glow h-11 w-full rounded-xl border bg-transparent px-4 text-sm transition-all focus:outline-none disabled:cursor-not-allowed disabled:opacity-60';
const PORTFOLIO_SELECT_CLASS = `${PORTFOLIO_INPUT_CLASS} appearance-none pr-10`;
const PORTFOLIO_FILE_PICKER_CLASS =
  'input-surface input-focus-glow flex h-11 w-full cursor-pointer items-center justify-center rounded-xl border bg-transparent px-4 text-sm transition-all focus:outline-none disabled:cursor-not-allowed disabled:opacity-60';
const PORTFOLIO_RISK_DASHBOARD_TEXT = {
  zh: {
    title: '风险与暴露看板',
    riskFlags: '风险旗标',
    marketExposure: '市场暴露',
    currencyExposure: '币种暴露',
    noExposure: '暂无暴露数据',
    exposureUnavailable: '暴露不可用',
    concentration: '个股集中',
    sector: '行业集中',
    drawdown: '回撤',
    stopLoss: '止损',
    aiSignal: 'AI 信号',
    priceQuality: '价格质量',
    active: '需处理',
    stable: '正常',
    unavailable: '不可用',
    maxDrawdown: '最大回撤',
    topPosition: 'Top1',
    topSector: 'Top1',
    triggered: '触发',
    near: '接近',
    missingPrice: '缺价',
    stalePrice: '过期价',
    positions: '持仓',
    snapshotUnavailable: '持仓快照不可用',
    snapshotUnavailableDescription: '无法确认持仓数量或估值，请刷新重试。',
  },
  en: {
    title: 'Risk and exposure dashboard',
    riskFlags: 'Risk flags',
    marketExposure: 'Market exposure',
    currencyExposure: 'Currency exposure',
    noExposure: 'No exposure data',
    exposureUnavailable: 'Exposure unavailable',
    concentration: 'Position concentration',
    sector: 'Sector concentration',
    drawdown: 'Drawdown',
    stopLoss: 'Stop loss',
    aiSignal: 'AI signals',
    priceQuality: 'Price quality',
    active: 'Needs action',
    stable: 'Normal',
    unavailable: 'Unavailable',
    maxDrawdown: 'Max drawdown',
    topPosition: 'Top1',
    topSector: 'Top1',
    triggered: 'Triggered',
    near: 'Near',
    missingPrice: 'Missing price',
    stalePrice: 'Stale price',
    positions: 'Positions',
    snapshotUnavailable: 'Portfolio snapshot unavailable',
    snapshotUnavailableDescription: 'Holdings and valuation are unknown. Refresh to try again.',
  },
} as const;

type RiskDashboardText = typeof PORTFOLIO_RISK_DASHBOARD_TEXT[PortfolioPageLanguage];
type PortfolioRiskFlagTone = 'success' | 'warning' | 'danger' | 'neutral';

type PortfolioRiskFlag = {
  key: string;
  label: string;
  value: string;
  detail: string;
  tone: PortfolioRiskFlagTone;
};

type PortfolioRiskAvailability = {
  concentration: boolean;
  sectorConcentration: boolean;
  drawdown: boolean;
  stopLoss: boolean;
  decisionSignalRisk: boolean;
};

type PortfolioExposureRow = {
  key: string;
  label: string;
  value: number;
  weightPct: number;
  count: number;
};

function getSignalTime(item: DecisionSignalItem): number {
  return parseDecisionSignalDate(item.createdAt)?.getTime()
    ?? parseDecisionSignalDate(item.updatedAt)?.getTime()
    ?? 0;
}

function isNewerSignal(left: DecisionSignalItem | undefined, right: DecisionSignalItem): boolean {
  if (!left) return true;
  return getSignalTime(right) > getSignalTime(left);
}

function formatPortfolioLimitation(limitation: string, language: PortfolioPageLanguage): string {
  return PORTFOLIO_LIMITATION_LABELS[limitation]?.[language] ?? limitation;
}

function sumPositionMarketValue(positions: PortfolioPositionItem[]): number {
  return positions.reduce((sum, position) => sum + Number(position.marketValueBase || 0), 0);
}

function hasRiskBlockField(value: unknown, field: string): value is Record<string, unknown> {
  return value != null && typeof value === 'object' && field in value;
}

function hasBooleanField(value: unknown, field: string): value is Record<string, boolean> {
  if (!hasRiskBlockField(value, field)) return false;
  return typeof value[field] === 'boolean';
}

function hasNumberField(value: unknown, field: string): value is Record<string, number> {
  if (!hasRiskBlockField(value, field)) return false;
  return typeof value[field] === 'number' && Number.isFinite(value[field]);
}

function hasFreshFxEvidence(snapshot: PortfolioSnapshotResponse | null): boolean {
  return snapshot !== null
    && snapshot.fxStale === false
    && Array.isArray(snapshot.accounts)
    && snapshot.accounts.every((account) => account.fxStale === false);
}

function hasUsablePositionQuote(position: PortfolioPositionItem): boolean {
  return position.priceAvailable === true
    && hasPositionPrice(position)
    && Number.isFinite(position.lastPrice)
    && position.lastPrice > 0;
}

function hasCompletePositionPriceCoverage(snapshot: PortfolioSnapshotResponse | null): boolean {
  return snapshot !== null
    && Array.isArray(snapshot.accounts)
    && snapshot.accounts.every((account) => (
      Array.isArray(account.positions)
        && account.positions.every(hasUsablePositionQuote)
    ));
}

function getValidTopPositionRows(risk: PortfolioRiskResponse | null) {
  const concentration = risk?.concentration;
  const rows = concentration?.topPositions;
  if (!Array.isArray(rows) || rows.length === 0) return [];
  // Keep the summary, Top1 label and chart on the same complete evidence.
  // Filtering malformed rows could silently promote a different holding to Top1.
  const valid = rows.every((item, index) => (
    typeof item?.symbol === 'string'
      && item.symbol.trim().length > 0
      && typeof item.weightPct === 'number'
      && Number.isFinite(item.weightPct)
      && item.weightPct >= 0
      && item.weightPct <= 100
      && (index === 0 || item.weightPct <= rows[index - 1].weightPct)
  ));
  return valid && rows[0].weightPct > 0 && rows[0].weightPct === concentration?.topWeightPct ? rows : [];
}

function getClassifiedSectorRows(risk: PortfolioRiskResponse | null) {
  const rows = risk?.sectorConcentration?.topSectors;
  if (!Array.isArray(rows) || rows.length === 0) return [];
  // Sector flags, Top1 and pie charts must obey the same ordering/summary
  // contract as position concentration, without silently filtering bad rows.
  const valid = rows.every((item, index) => (
    typeof item?.sector === 'string'
      && item.sector.trim().length > 0
      && item.sector.trim().toUpperCase() !== UNCLASSIFIED_SECTOR
      && typeof item.weightPct === 'number'
      && Number.isFinite(item.weightPct)
      && item.weightPct >= 0
      && item.weightPct <= 100
      && (index === 0 || item.weightPct <= rows[index - 1].weightPct)
  ));
  return valid && rows[0].weightPct > 0 && rows[0].weightPct === risk?.sectorConcentration?.topWeightPct ? rows : [];
}

function hasCompleteSectorCoverage(risk: PortfolioRiskResponse | null) {
  const sectorConcentration = risk?.sectorConcentration;
  if (!sectorConcentration) return false;
  if (!Array.isArray(sectorConcentration.topSectors)) return false;
  if (!Array.isArray(sectorConcentration.errors)) return false;
  const coverage = sectorConcentration.coverage || {};
  if (
    !hasNumberField(coverage, 'classifiedCount')
    || !hasNumberField(coverage, 'unclassifiedCount')
    || !hasNumberField(coverage, 'failedCount')
  ) return false;
  const hasUnclassifiedRows = (sectorConcentration.topSectors || []).some((item) => (
    typeof item?.sector === 'string'
      && item.sector.trim().toUpperCase() === UNCLASSIFIED_SECTOR
      && Number.isFinite(Number(item.weightPct))
      && Number(item.weightPct) > 0
  ));
  const hasInvalidRows = (sectorConcentration.topSectors || []).some((item) => (
    typeof item?.sector !== 'string'
      || item.sector.trim().length === 0
      || typeof item.weightPct !== 'number'
      || !Number.isFinite(item.weightPct)
      || item.weightPct < 0
  ));
  return !hasUnclassifiedRows
    && !hasInvalidRows
    && coverage.classifiedCount > 0
    && coverage.unclassifiedCount === 0
    && coverage.failedCount === 0
    && sectorConcentration.errors.length === 0;
}

function getPortfolioRiskAvailability(
  risk: PortfolioRiskResponse | null,
  snapshot: PortfolioSnapshotResponse | null,
): PortfolioRiskAvailability {
  const concentration = risk?.concentration;
  const sectorConcentration = risk?.sectorConcentration;
  const drawdown = risk?.drawdown;
  const stopLoss = risk?.stopLoss;
  const decisionSignalRisk = risk?.decisionSignalRisk;

  const fxQualityAvailable = hasFreshFxEvidence(snapshot);
  const priceCoverageAvailable = hasCompletePositionPriceCoverage(snapshot);

  return {
    concentration: fxQualityAvailable
      && priceCoverageAvailable
      && hasNumberField(concentration, 'topWeightPct')
      && hasBooleanField(concentration, 'alert')
      && getValidTopPositionRows(risk).length > 0,
    sectorConcentration: fxQualityAvailable
      && priceCoverageAvailable
      && hasNumberField(sectorConcentration, 'topWeightPct')
      && hasBooleanField(sectorConcentration, 'alert')
      && hasCompleteSectorCoverage(risk)
      && getClassifiedSectorRows(risk).length > 0,
    drawdown: hasNumberField(drawdown, 'currentDrawdownPct')
      && hasNumberField(drawdown, 'maxDrawdownPct')
      && hasNumberField(drawdown, 'seriesPoints')
      && drawdown.seriesPoints > 1
      && hasBooleanField(drawdown, 'fxStale')
      && drawdown.fxStale === false
      && hasBooleanField(drawdown, 'alert'),
    stopLoss: priceCoverageAvailable
      && hasNumberField(stopLoss, 'triggeredCount')
      && hasNumberField(stopLoss, 'nearCount')
      && hasBooleanField(stopLoss, 'nearAlert'),
    decisionSignalRisk: hasBooleanField(decisionSignalRisk, 'available')
      && decisionSignalRisk.available === true
      && hasNumberField(decisionSignalRisk, 'total'),
  };
}

function buildExposureRows(
  snapshot: PortfolioSnapshotResponse | null,
  groupBy: 'market' | 'currency',
): PortfolioExposureRow[] {
  if (!snapshot) return [];
  if (!hasFreshFxEvidence(snapshot)) return [];
  if (!hasCompletePositionPriceCoverage(snapshot)) return [];
  const accounts = snapshot.accounts || [];
  const totalMarketValue = Number(snapshot.totalMarketValue || 0);
  if (!Number.isFinite(totalMarketValue) || totalMarketValue <= 0) return [];
  const snapshotCurrency = String(snapshot.currency || 'CNY').toUpperCase();
  const rawPortfolioValue = accounts.reduce(
    (sum, account) => sum + sumPositionMarketValue(account.positions || []),
    0,
  );
  const valuationCurrencies = new Set<string>();
  for (const account of accounts) {
    for (const position of account.positions || []) {
      const rawValue = position.marketValueBase;
      if (typeof rawValue !== 'number' || !Number.isFinite(rawValue) || rawValue < 0) return [];
      if (rawValue === 0) continue;
      const valuationCurrency = String(position.valuationCurrency || account.baseCurrency || snapshotCurrency).toUpperCase();
      valuationCurrencies.add(valuationCurrency);
    }
  }
  const mixedValuationCurrencies = valuationCurrencies.size > 1;
  const [valuationCurrency = snapshotCurrency] = Array.from(valuationCurrencies);
  const scale = valuationCurrency === snapshotCurrency
    ? 1
    : rawPortfolioValue > 0
      ? totalMarketValue / rawPortfolioValue
      : 0;
  if (!Number.isFinite(scale)) return [];

  const groups = new Map<string, { value: number; count: number }>();
  for (const account of accounts) {
    let accountScale = scale;
    if (mixedValuationCurrencies) {
      const baseCurrency = String(account.baseCurrency).toUpperCase();
      const rawValue = sumPositionMarketValue(account.positions || []);
      if (rawValue === 0 && account.positions.length === 0) continue;
      if (account.positions.some((position) => (
        String(position.valuationCurrency || baseCurrency).toUpperCase() !== baseCurrency
      ))) return [];
      const convertedValue = baseCurrency === snapshotCurrency
        ? rawValue
        : account.totalMarketValueAggregate;
      if (typeof convertedValue !== 'number' || !Number.isFinite(convertedValue)
        || convertedValue < 0) return [];
      if (rawValue === 0 && convertedValue !== 0) return [];
      accountScale = rawValue > 0 ? convertedValue / rawValue : 0;
    }
    for (const position of account.positions || []) {
      const key = String(groupBy === 'market' ? position.market : position.currency || position.valuationCurrency || 'unknown').toUpperCase();
      const current = groups.get(key) ?? { value: 0, count: 0 };
      current.value += Number(position.marketValueBase || 0) * accountScale;
      current.count += 1;
      groups.set(key, current);
    }
  }
  return Array.from(groups.entries())
    .map(([key, item]) => ({
      key,
      label: key,
      value: item.value,
      weightPct: totalMarketValue > 0 ? (item.value / totalMarketValue) * 100 : 0,
      count: item.count,
    }))
    .filter((item) => item.value > 0)
    .sort((a, b) => b.value - a.value);
}

function buildPortfolioRiskFlags(
  risk: PortfolioRiskResponse | null,
  positions: FlatPosition[],
  snapshot: PortfolioSnapshotResponse | null,
  text: RiskDashboardText,
): PortfolioRiskFlag[] {
  const missingPriceCount = positions.filter((position) => !hasUsablePositionQuote(position)).length;
  const stalePriceCount = positions.filter((position) => hasUsablePositionQuote(position) && position.priceStale).length;
  const priceIssueCount = missingPriceCount + stalePriceCount;
  const concentration = risk?.concentration;
  const topPosition = getValidTopPositionRows(risk)[0];
  const sectorConcentration = risk?.sectorConcentration;
  const topClassifiedSector = getClassifiedSectorRows(risk)[0];
  const drawdown = risk?.drawdown;
  const stopLoss = risk?.stopLoss;
  const decisionSignalRisk = risk?.decisionSignalRisk;
  const availability = getPortfolioRiskAvailability(risk, snapshot);
  const snapshotAvailable = snapshot !== null;
  const defensiveSignalCount = availability.decisionSignalRisk ? (decisionSignalRisk?.total ?? 0) : 0;

  return [
    {
      key: 'concentration',
      label: text.concentration,
      value: availability.concentration ? formatPct(concentration?.topWeightPct) : '--',
      detail: availability.concentration ? `${text.topPosition}: ${topPosition?.symbol}` : text.unavailable,
      tone: availability.concentration ? (concentration?.alert ? 'danger' : 'success') : 'neutral',
    },
    {
      key: 'sector',
      label: text.sector,
      value: availability.sectorConcentration ? formatPct(topClassifiedSector?.weightPct) : '--',
      detail: availability.sectorConcentration ? `${text.topSector}: ${topClassifiedSector?.sector ?? '--'}` : text.unavailable,
      tone: availability.sectorConcentration ? (sectorConcentration?.alert ? 'danger' : 'success') : 'neutral',
    },
    {
      key: 'drawdown',
      label: text.drawdown,
      value: availability.drawdown ? formatPct(drawdown?.currentDrawdownPct) : '--',
      detail: availability.drawdown ? `${text.maxDrawdown}: ${formatPct(drawdown?.maxDrawdownPct)}` : text.unavailable,
      tone: availability.drawdown ? (drawdown?.alert ? 'danger' : 'success') : 'neutral',
    },
    {
      key: 'stop-loss',
      label: text.stopLoss,
      value: availability.stopLoss ? String(stopLoss?.triggeredCount ?? 0) : '--',
      detail: availability.stopLoss ? `${text.triggered}: ${stopLoss?.triggeredCount ?? 0} · ${text.near}: ${stopLoss?.nearCount ?? 0}` : text.unavailable,
      tone: availability.stopLoss ? (stopLoss?.nearAlert ? 'danger' : 'success') : 'neutral',
    },
    {
      key: 'ai-signal',
      label: text.aiSignal,
      value: availability.decisionSignalRisk ? String(defensiveSignalCount) : '--',
      detail: availability.decisionSignalRisk ? `${text.active}: ${defensiveSignalCount}` : text.unavailable,
      tone: availability.decisionSignalRisk ? (defensiveSignalCount > 0 ? 'warning' : 'success') : 'neutral',
    },
    {
      key: 'price-quality',
      label: text.priceQuality,
      value: snapshotAvailable ? String(priceIssueCount) : '--',
      detail: snapshotAvailable
        ? `${text.missingPrice}: ${missingPriceCount} · ${text.stalePrice}: ${stalePriceCount}`
        : text.unavailable,
      tone: snapshotAvailable
        ? missingPriceCount > 0 ? 'danger' : stalePriceCount > 0 ? 'warning' : 'success'
        : 'neutral',
    },
  ];
}

function riskFlagBadgeVariant(tone: PortfolioRiskFlagTone): 'success' | 'warning' | 'danger' | 'default' {
  if (tone === 'success') return 'success';
  if (tone === 'warning') return 'warning';
  if (tone === 'danger') return 'danger';
  return 'default';
}

const PortfolioRiskFlagCard: React.FC<{
  flag: PortfolioRiskFlag;
  text: RiskDashboardText;
}> = ({ flag, text }) => (
  <div className="rounded-xl border border-border/70 bg-surface/55 px-3 py-2.5">
    <div className="flex min-w-0 items-center justify-between gap-2">
      <div className="flex min-w-0 items-center gap-2">
        <StatusDot tone={flag.tone} className="h-2 w-2" />
        <span className="truncate text-sm font-semibold text-foreground">{flag.label}</span>
      </div>
      <Badge variant={riskFlagBadgeVariant(flag.tone)}>
        {flag.tone === 'success' ? text.stable : flag.tone === 'neutral' ? text.unavailable : text.active}
      </Badge>
    </div>
    <div className="mt-2 text-lg font-semibold text-foreground">{flag.value}</div>
    <div className="mt-1 truncate text-xs text-secondary">{flag.detail}</div>
  </div>
);

const PortfolioExposureList: React.FC<{
  title: string;
  rows: PortfolioExposureRow[];
  currency: string;
  emptyLabel: string;
  positionLabel: string;
}> = ({ title, rows, currency, emptyLabel, positionLabel }) => (
  <div className="rounded-xl border border-border/70 bg-surface/45 p-3">
    <h3 className="text-sm font-semibold text-foreground">{title}</h3>
    {rows.length === 0 ? (
      <div className="mt-3 rounded-lg border border-dashed border-border px-3 py-6 text-center text-xs text-secondary">
        {emptyLabel}
      </div>
    ) : (
      <div className="mt-3 space-y-3">
        {rows.map((row) => (
          <div key={row.key}>
            <div className="flex items-center justify-between gap-3 text-xs">
              <span className="font-mono font-semibold text-foreground">{row.label}</span>
              <span className="text-secondary">{formatPct(row.weightPct)}</span>
            </div>
            <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-border/60">
              <div
                className="h-full rounded-full bg-cyan"
                style={{ width: `${Math.min(100, Math.max(0, row.weightPct))}%` }}
              />
            </div>
            <div className="mt-1 flex justify-between gap-2 text-[11px] text-muted-text">
              <span>{formatMoney(row.value, currency)}</span>
              <span>{positionLabel} {row.count}</span>
            </div>
          </div>
        ))}
      </div>
    )}
  </div>
);

const DECISION_SIGNAL_MARKETS = new Set<DecisionSignalMarket>(['cn', 'hk', 'us', 'jp', 'kr', 'tw', 'au']);
type PortfolioAccountMarket = 'cn' | 'hk' | 'us' | 'jp' | 'kr' | 'tw' | 'au';

const ACCOUNT_MARKETS: Array<{ code: PortfolioAccountMarket; label: 'marketCn' | 'marketHk' | 'marketUs' | 'marketJp' | 'marketKr' | 'marketTw' | 'marketAu'; currency: string }> = [
  { code: 'cn', label: 'marketCn', currency: 'CNY' },
  { code: 'hk', label: 'marketHk', currency: 'HKD' },
  { code: 'us', label: 'marketUs', currency: 'USD' },
  { code: 'jp', label: 'marketJp', currency: 'JPY' },
  { code: 'kr', label: 'marketKr', currency: 'KRW' },
  { code: 'tw', label: 'marketTw', currency: 'TWD' },
  { code: 'au', label: 'marketAu', currency: 'AUD' },
];

function defaultCurrencyForMarket(market: PortfolioAccountMarket): string {
  return ACCOUNT_MARKETS.find((item) => item.code === market)?.currency ?? 'CNY';
}

function toDecisionSignalMarket(value: string | null | undefined): DecisionSignalMarket | undefined {
  const normalized = String(value || '').toLowerCase();
  return DECISION_SIGNAL_MARKETS.has(normalized as DecisionSignalMarket)
    ? normalized as DecisionSignalMarket
    : undefined;
}

function toPositionSignalLookupKey(stockCode: string, market?: DecisionSignalMarket): string {
  return `${market || ''}:${normalizeStockCode(stockCode).toUpperCase()}`;
}

async function mapWithConcurrency<T, R>(
  items: T[],
  concurrency: number,
  mapper: (item: T) => Promise<R>,
): Promise<R[]> {
  const results = new Array<R>(items.length);
  let nextIndex = 0;
  const workerCount = Math.min(Math.max(1, concurrency), items.length);

  await Promise.all(Array.from({ length: workerCount }, async () => {
    while (nextIndex < items.length) {
      const currentIndex = nextIndex;
      nextIndex += 1;
      results[currentIndex] = await mapper(items[currentIndex]);
    }
  }));

  return results;
}

async function loadPortfolioSignalLookup(lookup: PortfolioSignalLookup): Promise<PortfolioSignalLookupResult> {
  try {
    const response = await decisionSignalsApi.getLatest(lookup.stockCode, {
      market: lookup.market,
      limit: 1,
    });
    return { items: response.items, error: null };
  } catch (err) {
    return { items: [], error: getParsedApiError(err).message };
  }
}

const PortfolioPage: React.FC = () => {
  const { language, t } = useUiLanguage();
  const text = PORTFOLIO_TEXT[language];
  const riskDashboardText = PORTFOLIO_RISK_DASHBOARD_TEXT[language];
  const decisionActionLabels = useMemo(() => buildDecisionActionLabelMap(t), [t]);

  // Set page title
  useEffect(() => {
    document.title = text.documentTitle;
  }, [text.documentTitle]);

  const hasDesktopPrefsRef = useRef<boolean>(hasDesktopPortfolioPreferencesBridge());
  const initialAccountSnapshotRef = useRef<StoredPortfolioAccountSnapshot | null>(null);
  if (initialAccountSnapshotRef.current === null) {
    initialAccountSnapshotRef.current = hasDesktopPrefsRef.current
      ? { raw: null, value: null }
      : readStoredPortfolioAccountSnapshot();
  }
  const initialCostSnapshotRef = useRef<StoredPortfolioCostMethodSnapshot | null>(null);
  if (initialCostSnapshotRef.current === null) {
    initialCostSnapshotRef.current = hasDesktopPrefsRef.current
      ? { raw: null, value: null }
      : readStoredPortfolioCostMethodSnapshot();
  }
  const needsInitialAccountRestore = hasDesktopPrefsRef.current
    || (initialAccountSnapshotRef.current.value !== null && initialAccountSnapshotRef.current.value !== 'all');
  const initialRestoreDoneRef = useRef<boolean>(!needsInitialAccountRestore);
  const userModifiedAccountRef = useRef<boolean>(false);
  const userModifiedCostMethodRef = useRef<boolean>(false);

  const [accounts, setAccounts] = useState<PortfolioAccountItem[]>([]);
  const [selectedAccount, setSelectedAccount] = useState<AccountOption>('all');
  const [accountSelectionReady, setAccountSelectionReady] = useState<boolean>(() => !needsInitialAccountRestore);
  const [accountsLoading, setAccountsLoading] = useState<boolean>(() => needsInitialAccountRestore);
  const [accountsLoadError, setAccountsLoadError] = useState<ParsedApiError | null>(null);
  const [restoredAccountFallback, setRestoredAccountFallback] = useState(false);
  const [preferenceSaveFailureKind, setPreferenceSaveFailureKind] = useState<null | 'cleared' | 'readonly'>(null);
  const [showCreateAccount, setShowCreateAccount] = useState(false);
  const [accountCreating, setAccountCreating] = useState(false);
  const [accountCreateError, setAccountCreateError] = useState<string | null>(null);
  const [accountCreateSuccess, setAccountCreateSuccess] = useState<string | null>(null);
  const [accountForm, setAccountForm] = useState({
    name: '',
    broker: 'Demo',
    market: 'cn' as PortfolioAccountMarket,
    baseCurrency: 'CNY',
  });
  const [costMethod, setCostMethod] = useState<PortfolioCostMethod>(
    () => initialCostSnapshotRef.current?.value ?? 'fifo',
  );
  const [snapshot, setSnapshot] = useState<PortfolioSnapshotResponse | null>(null);
  const [risk, setRisk] = useState<PortfolioRiskResponse | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [fxRefreshing, setFxRefreshing] = useState(false);
  const [fxRefreshFeedback, setFxRefreshFeedback] = useState<FxRefreshFeedback | null>(null);
  const [error, setError] = useState<ParsedApiError | null>(null);
  const [riskWarning, setRiskWarning] = useState<string | null>(null);
  const [writeWarning, setWriteWarning] = useState<string | null>(null);
  const [portfolioSignals, setPortfolioSignals] = useState<DecisionSignalItem[]>([]);
  const [portfolioSignalsLoading, setPortfolioSignalsLoading] = useState(false);
  const [portfolioSignalsWarning, setPortfolioSignalsWarning] = useState<string | null>(null);
  const [portfolioSignalsRefreshKey, setPortfolioSignalsRefreshKey] = useState(0);
  const portfolioSignalsRequestRef = useRef(0);
  const [positionAnalysisMessage, setPositionAnalysisMessage] = useState<string | null>(null);

  const [brokers, setBrokers] = useState<PortfolioImportBrokerItem[]>([]);
  const [selectedBroker, setSelectedBroker] = useState('huatai');
  const [csvFile, setCsvFile] = useState<File | null>(null);
  const [csvDryRun, setCsvDryRun] = useState(true);
  const [csvParsing, setCsvParsing] = useState(false);
  const [csvCommittingAccounts, setCsvCommittingAccounts] = useState<Record<number, boolean>>({});
  const [csvParseResult, setCsvParseResult] = useState<PortfolioImportParseResponse | null>(null);
  const [csvCommitResultsByAccount, setCsvCommitResultsByAccount] = useState<Record<number, CsvCommitResultEntry>>({});
  const [brokerLoadWarning, setBrokerLoadWarning] = useState<string | null>(null);

  const [eventType, setEventType] = useState<EventType>('trade');
  const [eventDateFrom, setEventDateFrom] = useState('');
  const [eventDateTo, setEventDateTo] = useState('');
  const [eventSymbol, setEventSymbol] = useState('');
  const [eventSide, setEventSide] = useState<'' | PortfolioSide>('');
  const [eventDirection, setEventDirection] = useState<'' | PortfolioCashDirection>('');
  const [eventActionType, setEventActionType] = useState<'' | PortfolioCorporateActionType>('');
  const [eventPage, setEventPage] = useState(1);
  const [eventTotal, setEventTotal] = useState(0);
  const [eventLoading, setEventLoading] = useState(false);
  const [eventsError, setEventsError] = useState<ParsedApiError | null>(null);
  const [tradeEvents, setTradeEvents] = useState<PortfolioTradeListItem[]>([]);
  const [cashEvents, setCashEvents] = useState<PortfolioCashLedgerListItem[]>([]);
  const [corporateEvents, setCorporateEvents] = useState<PortfolioCorporateActionListItem[]>([]);
  const [pendingDelete, setPendingDelete] = useState<PendingDelete | null>(null);
  const [deleteLoading, setDeleteLoading] = useState(false);
  const [pendingAccountDelete, setPendingAccountDelete] = useState<PendingAccountDelete | null>(null);
  const [accountDeleteLoading, setAccountDeleteLoading] = useState(false);
  const [tradeSubmittingAccounts, setTradeSubmittingAccounts] = useState<Record<number, boolean>>({});
  const [cashSubmittingAccounts, setCashSubmittingAccounts] = useState<Record<number, boolean>>({});
  const [corpSubmittingAccounts, setCorpSubmittingAccounts] = useState<Record<number, boolean>>({});

  const [tradeForm, setTradeForm] = useState({
    symbol: '',
    tradeDate: getTodayIso(),
    side: 'buy' as PortfolioSide,
    quantity: '',
    price: '',
    fee: '',
    tax: '',
    tradeUid: '',
    note: '',
  });
  const [cashForm, setCashForm] = useState({
    eventDate: getTodayIso(),
    direction: 'in' as PortfolioCashDirection,
    amount: '',
    currency: '',
    note: '',
  });
  const [corpForm, setCorpForm] = useState({
    symbol: '',
    effectiveDate: getTodayIso(),
    actionType: 'cash_dividend' as PortfolioCorporateActionType,
    cashDividendPerShare: '',
    splitRatio: '',
    note: '',
  });

  const queryAccountId = selectedAccount === 'all' ? undefined : selectedAccount;
  const snapshotScopeKey = `${queryAccountId ?? 'all'}:${costMethod}`;
  const eventsScopeKey = `${queryAccountId ?? 'all'}:${eventType}:${eventDateFrom}:${eventDateTo}:${eventSymbol}:${eventSide}:${eventDirection}:${eventActionType}`;
  const eventsPageScopeKey = `${eventsScopeKey}:page:${eventPage}`;
  const refreshViewKey = `${selectedAccount === 'all' ? 'all' : `account:${selectedAccount}`}:cost:${costMethod}`;
  const refreshContextRef = useRef<FxRefreshContext>({ viewKey: refreshViewKey, requestId: 0 });
  const mountedRef = useRef(true);
  const accountsRequestRef = useRef(0);
  const accountsCommittedSeqRef = useRef(0);
  const brokersRequestRef = useRef(0);
  const snapshotRequestRef = useRef(0);
  const snapshotCommittedSeqRef = useRef(0);
  const riskCommittedSeqRef = useRef(0);
  const snapshotLoadingRequestRef = useRef(0);
  const eventsRequestRef = useRef(0);
  const eventsCommittedSeqRef = useRef(0);
  const activeQueryAccountIdRef = useRef<number | undefined>(queryAccountId);
  const accountsRef = useRef<PortfolioAccountItem[]>(accounts);
  const activeSnapshotScopeKeyRef = useRef(snapshotScopeKey);
  const activeEventsScopeKeyRef = useRef(eventsScopeKey);
  const activeEventPageRef = useRef(eventPage);
  const refreshPortfolioDataRef = useRef<(page?: number) => Promise<void>>(async () => undefined);
  activeQueryAccountIdRef.current = queryAccountId;
  accountsRef.current = accounts;
  activeSnapshotScopeKeyRef.current = snapshotScopeKey;
  activeEventsScopeKeyRef.current = eventsScopeKey;
  activeEventPageRef.current = eventPage;
  const tradeSubmitInFlightRef = useRef<Set<number>>(new Set());
  const cashSubmitInFlightRef = useRef<Set<number>>(new Set());
  const corpSubmitInFlightRef = useRef<Set<number>>(new Set());
  const tradeFormRevisionRef = useRef(0);
  const cashFormRevisionRef = useRef(0);
  const corpFormRevisionRef = useRef(0);
  const csvParseInFlightRef = useRef(false);
  const csvCommitInFlightRef = useRef<Set<number>>(new Set());
  const csvCommitSeqRef = useRef(0);
  const deleteInFlightRef = useRef(false);
  const accountDeleteInFlightRef = useRef(false);
  const accountCreateInFlightRef = useRef(false);
  const analyzingPositionKeysRef = useRef<Set<string>>(new Set());
  const [analyzingPositionKeys, setAnalyzingPositionKeys] = useState<Record<string, boolean>>({});
  const hasAccounts = accounts.length > 0;
  const writableAccount = selectedAccount === 'all' ? undefined : accounts.find((item) => item.id === selectedAccount);
  const writableAccountId = writableAccount?.id;
  const tradeSubmitting = writableAccountId != null && Boolean(tradeSubmittingAccounts[writableAccountId]);
  const cashSubmitting = writableAccountId != null && Boolean(cashSubmittingAccounts[writableAccountId]);
  const corpSubmitting = writableAccountId != null && Boolean(corpSubmittingAccounts[writableAccountId]);
  const csvCommitting = writableAccountId != null && Boolean(csvCommittingAccounts[writableAccountId]);
  const activeCsvCommitEntry = writableAccountId != null
    ? (csvCommitResultsByAccount[writableAccountId] ?? null)
    : null;
  const writeBlocked = !writableAccountId;
  const canDeleteSelectedAccount = Boolean(writableAccountId) && !isLoading && !fxRefreshing && !accountDeleteLoading;
  const totalEventPages = Math.max(1, Math.ceil(eventTotal / DEFAULT_PAGE_SIZE));
  const currentEventCount = eventType === 'trade'
    ? tradeEvents.length
    : eventType === 'cash'
      ? cashEvents.length
      : corporateEvents.length;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      accountsRequestRef.current += 1;
      accountsCommittedSeqRef.current = accountsRequestRef.current;
      brokersRequestRef.current += 1;
      snapshotRequestRef.current += 1;
      snapshotCommittedSeqRef.current = snapshotRequestRef.current;
      riskCommittedSeqRef.current = snapshotRequestRef.current;
      snapshotLoadingRequestRef.current += 1;
      eventsRequestRef.current += 1;
      eventsCommittedSeqRef.current = eventsRequestRef.current;
      refreshContextRef.current.requestId += 1;
    };
  }, []);

  const setAccountBusy = useCallback((
    setter: React.Dispatch<React.SetStateAction<Record<number, boolean>>>,
    accountId: number,
    busy: boolean,
  ) => {
    setter((prev) => {
      if (busy) {
        return prev[accountId] ? prev : { ...prev, [accountId]: true };
      }
      if (!prev[accountId]) return prev;
      const next = { ...prev };
      delete next[accountId];
      return next;
    });
  }, []);

  const updateTradeForm = useCallback((updater: (prev: typeof tradeForm) => typeof tradeForm) => {
    tradeFormRevisionRef.current += 1;
    setTradeForm(updater);
  }, []);

  const updateCashForm = useCallback((updater: (prev: typeof cashForm) => typeof cashForm) => {
    cashFormRevisionRef.current += 1;
    setCashForm(updater);
  }, []);

  const updateCorpForm = useCallback((updater: (prev: typeof corpForm) => typeof corpForm) => {
    corpFormRevisionRef.current += 1;
    setCorpForm(updater);
  }, []);

  const isActiveRefreshContext = (requestedViewKey: string, requestedRequestId: number) => {
    return (
      mountedRef.current
      && refreshContextRef.current.viewKey === requestedViewKey
      && refreshContextRef.current.requestId === requestedRequestId
    );
  };

  const applyStorageWriteOutcome = useCallback((result: PortfolioPreferenceWriteResult) => {
    if (result.ok) {
      setPreferenceSaveFailureKind(null);
      return;
    }
    setPreferenceSaveFailureKind(result.clearedStale ? 'cleared' : 'readonly');
  }, []);

  useEffect(() => {
    if (!hasDesktopPrefsRef.current) {
      return undefined;
    }
    return subscribeDesktopPortfolioPreferenceWriteOutcome((outcome) => {
      if (!mountedRef.current) return;
      applyStorageWriteOutcome(outcome);
    });
  }, [applyStorageWriteOutcome]);

  const persistSelectedAccountPreference = useCallback((
    preference: StoredPortfolioAccountPreference,
    options: {
      expectedRaw?: string | null;
      expectedAccount?: StoredPortfolioAccountFingerprint | null;
      expectedDesktopAccount?: StoredPortfolioAccountPreference | null;
      expectedLedgerScopes?: string[];
      isRestoreFallback?: boolean;
    } = {},
  ) => {
    const cleanScopes = Array.isArray(options.expectedLedgerScopes)
      ? options.expectedLedgerScopes.filter((item): item is string => typeof item === 'string' && Boolean(item.trim()))
      : [];
    if (hasDesktopPrefsRef.current) {
      const payload: {
        selectedAccount: StoredPortfolioAccountPreference;
        expectedSelectedAccount?: StoredPortfolioAccountPreference | null;
        expectedLedgerScopes?: string[];
      } = { selectedAccount: preference };
      if ('expectedDesktopAccount' in options) {
        payload.expectedSelectedAccount = options.expectedDesktopAccount ?? null;
      }
      if (cleanScopes.length > 0 && 'expectedDesktopAccount' in options) {
        payload.expectedLedgerScopes = cleanScopes;
      }
      void writeDesktopPortfolioPreferences(
        payload,
        { silentOutcome: Boolean(options.isRestoreFallback) },
      );
      return;
    }
    const localOptions: {
      expectedRaw?: string | null;
      expectedAccount?: StoredPortfolioAccountFingerprint | null;
      expectedLedgerScopes?: string[];
    } = {};
    if ('expectedRaw' in options) {
      localOptions.expectedRaw = options.expectedRaw;
    }
    if ('expectedAccount' in options) {
      localOptions.expectedAccount = options.expectedAccount;
    }
    if (cleanScopes.length > 0) {
      localOptions.expectedLedgerScopes = cleanScopes;
    }
    const localWrite = writeStoredPortfolioAccount(
      preference,
      undefined,
      localOptions,
    );
    if (options.isRestoreFallback) {
      return;
    }
    applyStorageWriteOutcome(localWrite);
  }, [applyStorageWriteOutcome]);

  const persistCostMethodPreference = useCallback((nextCostMethod: PortfolioCostMethod) => {
    if (hasDesktopPrefsRef.current) {
      void writeDesktopPortfolioPreferences({ costMethod: nextCostMethod });
      return;
    }
    const localWrite = writeStoredPortfolioCostMethod(nextCostMethod);
    applyStorageWriteOutcome(localWrite);
  }, [applyStorageWriteOutcome]);

  const syncLedgerScopeAfterMutation = useCallback((nextLedgerScope?: string | null) => {
    const cleanScope = typeof nextLedgerScope === 'string' ? nextLedgerScope.trim() : '';
    if (!cleanScope) return;
    const prevAccounts = accountsRef.current;
    if (prevAccounts.length === 0) return;

    const currentSelectedId = activeQueryAccountIdRef.current;
    const prevSelectedAccount = currentSelectedId !== undefined
      ? prevAccounts.find((item) => item.id === currentSelectedId)
      : undefined;
    const prevFingerprint = buildPortfolioAccountFingerprint(prevSelectedAccount);

    const updatedAccounts = prevAccounts.map((item) => {
      if (item.ledgerScope === cleanScope) return item;
      const prevScopes = Array.isArray(item.previousLedgerScopes) ? item.previousLedgerScopes : [];
      const nextPrevScopes = item.ledgerScope && !prevScopes.includes(item.ledgerScope)
        ? [...prevScopes, item.ledgerScope]
        : prevScopes;
      return {
        ...item,
        ledgerScope: cleanScope,
        previousLedgerScopes: nextPrevScopes,
      };
    });
    accountsRef.current = updatedAccounts;
    if (mountedRef.current) {
      setAccounts(updatedAccounts);
    }

    if (prevSelectedAccount && prevFingerprint && prevFingerprint.ledgerScope !== cleanScope) {
      const updatedSelected = updatedAccounts.find((item) => item.id === prevSelectedAccount.id);
      const nextFingerprint = buildPortfolioAccountFingerprint(updatedSelected);
      if (nextFingerprint) {
        const allowedScopes = [
          prevFingerprint.ledgerScope,
          ...(Array.isArray(prevSelectedAccount.previousLedgerScopes) ? prevSelectedAccount.previousLedgerScopes : []),
        ];
        persistSelectedAccountPreference(nextFingerprint, {
          expectedRaw: serializeStoredPortfolioAccount(prevFingerprint),
          expectedAccount: prevFingerprint,
          expectedDesktopAccount: prevFingerprint,
          expectedLedgerScopes: allowedScopes,
          isRestoreFallback: true,
        });
      }
    }
  }, [persistSelectedAccountPreference]);

  const loadAccounts = useCallback(async () => {
    const requestId = accountsRequestRef.current + 1;
    accountsRequestRef.current = requestId;
    if (!initialRestoreDoneRef.current) {
      setAccountsLoading(true);
    }
    setAccountsLoadError(null);
    try {
      const [response, desktopPrefs] = await Promise.all([
        portfolioApi.getAccounts(false),
        !initialRestoreDoneRef.current && hasDesktopPrefsRef.current
          ? readDesktopPortfolioPreferences()
          : Promise.resolve(null),
      ]);
      if (!mountedRef.current || requestId < accountsCommittedSeqRef.current) return;
      accountsCommittedSeqRef.current = requestId;
      const items = response.accounts || [];
      const previousAccounts = accountsRef.current;
      accountsRef.current = items;
      setAccounts(items);
      setAccountsLoadError(null);

      if (!initialRestoreDoneRef.current) {
        initialRestoreDoneRef.current = true;
        const localAccountSnapshot = initialAccountSnapshotRef.current;
        const desktopAccountPref = desktopPrefs?.selectedAccount ?? null;
        const desktopCostMethod = desktopPrefs?.costMethod ?? null;

        if (hasDesktopPrefsRef.current) {
          if (desktopCostMethod && !userModifiedCostMethodRef.current) {
            setCostMethod(desktopCostMethod);
          }
          if (desktopPrefs?.writeFailed) {
            setPreferenceSaveFailureKind(desktopPrefs.clearedStale ? 'cleared' : 'readonly');
          }
        }

        const candidateAccountPref = hasDesktopPrefsRef.current
          ? desktopAccountPref
          : (localAccountSnapshot?.value ?? null);
        if (!userModifiedAccountRef.current) {
          if (candidateAccountPref && candidateAccountPref !== 'all') {
            const matched = items.find((item) => matchesPortfolioAccountFingerprint(item, candidateAccountPref));
            if (matched) {
              activeQueryAccountIdRef.current = matched.id;
              setSelectedAccount(matched.id);
              setRestoredAccountFallback(false);
              const matchedFingerprint = buildPortfolioAccountFingerprint(matched);
              if (matchedFingerprint && matchedFingerprint.ledgerScope !== candidateAccountPref.ledgerScope) {
                persistSelectedAccountPreference(matchedFingerprint, {
                  expectedRaw: localAccountSnapshot?.raw ?? null,
                  expectedAccount: candidateAccountPref,
                  expectedDesktopAccount: desktopAccountPref,
                  expectedLedgerScopes: [
                    candidateAccountPref.ledgerScope,
                    ...(Array.isArray(matched.previousLedgerScopes) ? matched.previousLedgerScopes : []),
                  ],
                  isRestoreFallback: true,
                });
              }
            } else {
              // Archived, deleted, or cross-DB mismatched account: fall back safely to read-only 'all'.
              activeQueryAccountIdRef.current = undefined;
              setSelectedAccount('all');
              setRestoredAccountFallback(true);
              persistSelectedAccountPreference('all', {
                expectedRaw: localAccountSnapshot?.raw ?? null,
                expectedAccount: candidateAccountPref,
                expectedDesktopAccount: desktopAccountPref,
                isRestoreFallback: true,
              });
            }
          } else {
            activeQueryAccountIdRef.current = undefined;
            setSelectedAccount('all');
            setRestoredAccountFallback(false);
          }
        }
        setAccountSelectionReady(true);
        setAccountsLoading(false);
      } else {
        const currentAccountId = activeQueryAccountIdRef.current;
        if (currentAccountId !== undefined && !items.some((item) => item.id === currentAccountId)) {
          const vanishedAccount = previousAccounts.find((item) => item.id === currentAccountId);
          const vanishedFingerprint = buildPortfolioAccountFingerprint(vanishedAccount);
          activeQueryAccountIdRef.current = undefined;
          setSelectedAccount('all');
          setRestoredAccountFallback(true);
          if (vanishedFingerprint) {
            persistSelectedAccountPreference('all', {
              expectedRaw: serializeStoredPortfolioAccount(vanishedFingerprint),
              expectedAccount: vanishedFingerprint,
              expectedDesktopAccount: vanishedFingerprint,
              expectedLedgerScopes: Array.isArray(vanishedAccount?.previousLedgerScopes)
                ? vanishedAccount.previousLedgerScopes
                : undefined,
              isRestoreFallback: true,
            });
          }
        } else if (items.length === 0) {
          activeQueryAccountIdRef.current = undefined;
          setSelectedAccount('all');
        }
        setAccountSelectionReady(true);
        setAccountsLoading(false);
      }

      if (items.length === 0) setShowCreateAccount(true);
    } catch (err) {
      if (
        !mountedRef.current
        || requestId < accountsCommittedSeqRef.current
        || requestId !== accountsRequestRef.current
      ) {
        return;
      }
      accountsCommittedSeqRef.current = requestId;
      const parsed = getParsedApiError(err);
      setAccountsLoading(false);
      setAccountsLoadError(parsed);
      setError(parsed);
    }
  }, [persistSelectedAccountPreference]);

  const loadBrokers = useCallback(async () => {
    const requestId = brokersRequestRef.current + 1;
    brokersRequestRef.current = requestId;
    const isActiveRequest = () => mountedRef.current && brokersRequestRef.current === requestId;
    const selectSupportedBroker = (items: PortfolioImportBrokerItem[]) => {
      setSelectedBroker((prev) => (
        items.some((item) => item.broker === prev) ? prev : items[0].broker
      ));
    };
    try {
      const response = await portfolioApi.listImportBrokers();
      if (!isActiveRequest()) return;
      const brokerItems = response.brokers || [];
      if (brokerItems.length === 0) {
        setBrokers(FALLBACK_BROKERS);
        setBrokerLoadWarning('券商列表接口返回为空，已回退为内置券商列表（华泰/中信/招商）。');
        selectSupportedBroker(FALLBACK_BROKERS);
        return;
      }
      setBrokers(brokerItems);
      setBrokerLoadWarning(null);
      selectSupportedBroker(brokerItems);
    } catch {
      if (!isActiveRequest()) return;
      setBrokers(FALLBACK_BROKERS);
      setBrokerLoadWarning('券商列表接口不可用，已回退为内置券商列表（华泰/中信/招商）。');
      selectSupportedBroker(FALLBACK_BROKERS);
    }
  }, []);

  const loadSnapshotAndRisk = useCallback(async () => {
    const scopeKey = snapshotScopeKey;
    const requestId = snapshotRequestRef.current + 1;
    snapshotRequestRef.current = requestId;
    const loadingRequestId = snapshotLoadingRequestRef.current + 1;
    snapshotLoadingRequestRef.current = loadingRequestId;
    const canCommitSnapshot = () => (
      mountedRef.current
      && activeSnapshotScopeKeyRef.current === scopeKey
      && requestId >= snapshotCommittedSeqRef.current
    );
    const canCommitRisk = () => (
      mountedRef.current
      && activeSnapshotScopeKeyRef.current === scopeKey
      && requestId >= riskCommittedSeqRef.current
    );
    setIsLoading(true);
    setRiskWarning(null);
    try {
      const snapshotData = await portfolioApi.getSnapshot({
        accountId: queryAccountId,
        costMethod,
        includeRealtime: false,
      });
      if (!canCommitSnapshot()) return;
      snapshotCommittedSeqRef.current = requestId;
      setSnapshot(snapshotData);
      setError(null);

      try {
        const riskData = await portfolioApi.getRisk({
          accountId: queryAccountId,
          costMethod,
          includeRealtime: false,
        });
        if (!canCommitRisk()) return;
        riskCommittedSeqRef.current = requestId;
        setRisk(riskData);
        setRiskWarning(null);
      } catch (riskErr) {
        if (!canCommitRisk() || requestId !== snapshotRequestRef.current) return;
        riskCommittedSeqRef.current = requestId;
        setRisk(null);
        const parsed = getParsedApiError(riskErr);
        setRiskWarning(parsed.message || '风险数据获取失败，已降级为仅展示快照数据。');
      }
    } catch (err) {
      if (!canCommitSnapshot() || requestId !== snapshotRequestRef.current) return;
      snapshotCommittedSeqRef.current = requestId;
      riskCommittedSeqRef.current = Math.max(riskCommittedSeqRef.current, requestId);
      setSnapshot(null);
      setRisk(null);
      setRiskWarning(null);
      setError(getParsedApiError(err));
    } finally {
      if (mountedRef.current && snapshotLoadingRequestRef.current === loadingRequestId) {
        setIsLoading(false);
      }
    }
  }, [queryAccountId, costMethod, snapshotScopeKey]);

  const loadEventsPage = useCallback(async (page: number) => {
    const scopeKey = eventsScopeKey;
    const requestId = eventsRequestRef.current + 1;
    eventsRequestRef.current = requestId;
    const canCommitEvents = () => (
      mountedRef.current
      && activeEventsScopeKeyRef.current === scopeKey
      && activeEventPageRef.current === page
      && requestId >= eventsCommittedSeqRef.current
    );
    setEventLoading(true);
    setEventsError(null);
    try {
      if (eventType === 'trade') {
        const response = await portfolioApi.listTrades({
          accountId: queryAccountId,
          dateFrom: eventDateFrom || undefined,
          dateTo: eventDateTo || undefined,
          symbol: eventSymbol || undefined,
          side: eventSide || undefined,
          page,
          pageSize: DEFAULT_PAGE_SIZE,
        });
        if (!canCommitEvents()) return;
        eventsCommittedSeqRef.current = requestId;
        setEventsError(null);
        setTradeEvents(response.items || []);
        setEventTotal(response.total || 0);
      } else if (eventType === 'cash') {
        const response = await portfolioApi.listCashLedger({
          accountId: queryAccountId,
          dateFrom: eventDateFrom || undefined,
          dateTo: eventDateTo || undefined,
          direction: eventDirection || undefined,
          page,
          pageSize: DEFAULT_PAGE_SIZE,
        });
        if (!canCommitEvents()) return;
        eventsCommittedSeqRef.current = requestId;
        setEventsError(null);
        setCashEvents(response.items || []);
        setEventTotal(response.total || 0);
      } else {
        const response = await portfolioApi.listCorporateActions({
          accountId: queryAccountId,
          dateFrom: eventDateFrom || undefined,
          dateTo: eventDateTo || undefined,
          symbol: eventSymbol || undefined,
          actionType: eventActionType || undefined,
          page,
          pageSize: DEFAULT_PAGE_SIZE,
        });
        if (!canCommitEvents()) return;
        eventsCommittedSeqRef.current = requestId;
        setEventsError(null);
        setCorporateEvents(response.items || []);
        setEventTotal(response.total || 0);
      }
    } catch (err) {
      if (!canCommitEvents() || requestId !== eventsRequestRef.current) return;
      eventsCommittedSeqRef.current = requestId;
      setTradeEvents([]);
      setCashEvents([]);
      setCorporateEvents([]);
      setEventsError(getParsedApiError(err));
    } finally {
      if (mountedRef.current && requestId === eventsRequestRef.current) {
        setEventLoading(false);
      }
    }
  }, [
    eventActionType,
    eventDateFrom,
    eventDateTo,
    eventDirection,
    eventSide,
    eventSymbol,
    eventType,
    eventsScopeKey,
    queryAccountId,
  ]);

  const loadEvents = useCallback(async () => {
    await loadEventsPage(eventPage);
  }, [eventPage, loadEventsPage]);

  const refreshPortfolioData = useCallback(async (page = eventPage) => {
    await Promise.all([loadSnapshotAndRisk(), loadEventsPage(page)]);
  }, [eventPage, loadEventsPage, loadSnapshotAndRisk]);
  refreshPortfolioDataRef.current = refreshPortfolioData;

  useEffect(() => {
    const scopeBaselineSeq = snapshotRequestRef.current;
    snapshotCommittedSeqRef.current = scopeBaselineSeq;
    riskCommittedSeqRef.current = scopeBaselineSeq;
    setRisk(null);
    setRiskWarning(null);
  }, [snapshotScopeKey]);

  useEffect(() => {
    setEventTotal(0);
  }, [eventsScopeKey]);

  useEffect(() => {
    eventsCommittedSeqRef.current = eventsRequestRef.current;
    setEventsError(null);
    setTradeEvents([]);
    setCashEvents([]);
    setCorporateEvents([]);
  }, [eventsPageScopeKey]);

  useEffect(() => {
    void loadAccounts();
    void loadBrokers();
  }, [loadAccounts, loadBrokers]);

  useEffect(() => {
    if (!accountSelectionReady) return;
    void loadSnapshotAndRisk();
  }, [accountSelectionReady, loadSnapshotAndRisk]);

  useEffect(() => {
    if (!accountSelectionReady) return;
    void loadEvents();
  }, [accountSelectionReady, loadEvents]);

  useEffect(() => {
    refreshContextRef.current = {
      viewKey: refreshViewKey,
      requestId: refreshContextRef.current.requestId + 1,
    };
    setFxRefreshing(false);
    setFxRefreshFeedback(null);
  }, [refreshViewKey]);

  useEffect(() => {
    activeEventPageRef.current = 1;
    setEventPage(1);
  }, [eventType, queryAccountId, eventDateFrom, eventDateTo, eventSymbol, eventSide, eventDirection, eventActionType]);

  useEffect(() => {
    if (!writeBlocked) {
      setWriteWarning(null);
    }
  }, [writeBlocked]);

  const positionRows: FlatPosition[] = useMemo(() => {
    if (!snapshot) return [];
    const rows: FlatPosition[] = [];
    for (const account of snapshot.accounts || []) {
      for (const position of account.positions || []) {
        rows.push({
          ...position,
          accountId: account.accountId,
          accountName: account.accountName,
        });
      }
    }
    rows.sort((a, b) => Number(b.marketValueBase || 0) - Number(a.marketValueBase || 0));
    return rows;
  }, [snapshot]);
  // A missing snapshot is unknown, not a successfully loaded empty portfolio.
  const positionCount = snapshot === null ? '--' : positionRows.length;
  const exposureTotal = snapshot?.totalMarketValue;
  const exposureEmptyLabel = snapshot !== null && positionRows.length === 0 && hasFreshFxEvidence(snapshot)
    ? riskDashboardText.noExposure
    : riskDashboardText.exposureUnavailable;
  const marketExposureRows = useMemo(
    () => buildExposureRows(snapshot, 'market'),
    [snapshot],
  );
  const currencyExposureRows = useMemo(
    () => buildExposureRows(snapshot, 'currency'),
    [snapshot],
  );
  const portfolioRiskFlags = useMemo(
    () => buildPortfolioRiskFlags(risk, positionRows, snapshot, riskDashboardText),
    [positionRows, risk, riskDashboardText, snapshot],
  );
  const riskAvailability = useMemo(
    () => getPortfolioRiskAvailability(risk, snapshot),
    [risk, snapshot],
  );
  const topClassifiedSector = useMemo(() => getClassifiedSectorRows(risk)[0], [risk]);
  const concentrationTopWeight = riskAvailability.sectorConcentration
    ? topClassifiedSector?.weightPct
    : riskAvailability.concentration
      ? risk?.concentration?.topWeightPct
      : null;

  const snapshotMatchesAccountScope = useMemo(() => {
    if (!snapshot) return false;
    const snapshotAccountIds = new Set((snapshot.accounts || []).map((account) => account.accountId));
    if (queryAccountId !== undefined) {
      return snapshotAccountIds.size === 1 && snapshotAccountIds.has(queryAccountId);
    }
    return accounts.length === 0 || Number(snapshot.accountCount || 0) === accounts.length;
  }, [accounts.length, queryAccountId, snapshot]);

  const positionSignalLookups = useMemo(() => {
    const lookups = new Map<string, PortfolioSignalLookup>();
    for (const row of positionRows) {
      const stockCode = String(row.symbol || '').trim();
      if (!stockCode) continue;
      const market = toDecisionSignalMarket(row.market);
      const key = toPositionSignalLookupKey(stockCode, market);
      if (!lookups.has(key)) {
        lookups.set(key, { stockCode, market });
      }
    }
    return Array.from(lookups.values());
  }, [positionRows]);

  useEffect(() => {
    const requestId = portfolioSignalsRequestRef.current + 1;
    portfolioSignalsRequestRef.current = requestId;

    if (positionSignalLookups.length === 0 || !snapshotMatchesAccountScope) {
      setPortfolioSignals([]);
      setPortfolioSignalsWarning(null);
      setPortfolioSignalsLoading(false);
      return;
    }

    const isActiveRequest = () => portfolioSignalsRequestRef.current === requestId;

    const loadPortfolioSignals = async () => {
      setPortfolioSignalsLoading(true);
      setPortfolioSignalsWarning(null);
      const results = await mapWithConcurrency(
        positionSignalLookups,
        PORTFOLIO_SIGNAL_LOOKUP_CONCURRENCY,
        loadPortfolioSignalLookup,
      );
      if (!isActiveRequest()) return;
      const collected = results.flatMap((result) => result.items);
      const failures = results.flatMap((result) => (result.error ? [result.error] : []));
      setPortfolioSignals(collected);
      setPortfolioSignalsWarning(
        failures.length > 0
          ? (
              collected.length > 0
                ? formatUiText(t('decisionSignals.portfolioPartialWarning'), { message: failures[0] })
                : failures[0]
            )
          : null,
      );
      if (isActiveRequest()) {
        setPortfolioSignalsLoading(false);
      }
    };

    void loadPortfolioSignals();

    return () => {
      portfolioSignalsRequestRef.current += 1;
    };
  }, [portfolioSignalsRefreshKey, positionSignalLookups, snapshotMatchesAccountScope, t]);

  const signalByPositionKey = useMemo(() => {
    const mapped = new Map<string, DecisionSignalItem>();
    for (const row of positionRows) {
      const rowMarket = String(row.market || '').toLowerCase();
      for (const signal of portfolioSignals) {
        const signalMarket = String(signal.market || '').toLowerCase();
        if (rowMarket && signalMarket && rowMarket !== signalMarket) {
          continue;
        }
        if (!areStockCodesEquivalent(row.symbol, signal.stockCode)) {
          continue;
        }
        const key = `${row.accountId}-${row.symbol}-${row.market}`;
        const existing = mapped.get(key);
        if (isNewerSignal(existing, signal)) {
          mapped.set(key, signal);
        }
      }
    }
    return mapped;
  }, [portfolioSignals, positionRows]);

  const handleAnalyzePosition = async (row: FlatPosition) => {
    const key = `${row.accountId}-${row.symbol}-${row.market}`;
    if (analyzingPositionKeysRef.current.has(key)) return;
    analyzingPositionKeysRef.current.add(key);
    setAnalyzingPositionKeys((prev) => ({ ...prev, [key]: true }));
    setPositionAnalysisMessage(null);
    setError(null);
    try {
      const task = await portfolioApi.analyzePosition(row.symbol, {
        accountId: row.accountId,
        analysisPhase: 'auto',
        force: false,
      });
      if (!mountedRef.current) return;
      setPositionAnalysisMessage(`已提交 ${row.symbol} 分析任务：${task.taskId}`);
    } catch (err) {
      if (!mountedRef.current) return;
      setError(getParsedApiError(err));
    } finally {
      analyzingPositionKeysRef.current.delete(key);
      if (mountedRef.current) {
        setAnalyzingPositionKeys((prev) => {
          if (!prev[key]) return prev;
          const next = { ...prev };
          delete next[key];
          return next;
        });
      }
    }
  };

  const sectorPieData = useMemo(() => {
    if (!riskAvailability.sectorConcentration) return [];
    return getClassifiedSectorRows(risk)
      .slice(0, 6)
      .map((item) => ({
        name: item.sector,
        value: Number(item.weightPct || 0),
      }))
      .filter((item) => item.value > 0);
  }, [risk, riskAvailability.sectorConcentration]);

  const positionFallbackPieData = useMemo(() => {
    if (!riskAvailability.concentration) {
      return [];
    }
    return getValidTopPositionRows(risk)
      .slice(0, 6)
      .map((item) => ({
        name: item.symbol,
        value: Number(item.weightPct || 0),
      }))
      .filter((item) => item.value > 0);
  }, [risk, riskAvailability.concentration]);

  const concentrationPieData = sectorPieData.length > 0 ? sectorPieData : positionFallbackPieData;
  const concentrationMode = sectorPieData.length > 0 ? 'sector' : 'position';

  const handleTradeSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!writableAccountId) {
      setWriteWarning('请先在右上角选择具体账户，再进行录入或导入提交。');
      return;
    }
    const submittedAccountId = writableAccountId;
    if (tradeSubmitInFlightRef.current.has(submittedAccountId)) return;
    const submittedRevision = tradeFormRevisionRef.current;
    const submittedSymbol = tradeForm.symbol;
    const submittedTradeUid = tradeForm.tradeUid;
    const submittedNote = tradeForm.note;
    tradeSubmitInFlightRef.current.add(submittedAccountId);
    setAccountBusy(setTradeSubmittingAccounts, submittedAccountId, true);
    try {
      setWriteWarning(null);
      const createdTrade = await portfolioApi.createTrade({
        accountId: submittedAccountId,
        symbol: submittedSymbol,
        tradeDate: tradeForm.tradeDate,
        side: tradeForm.side,
        quantity: Number(tradeForm.quantity),
        price: Number(tradeForm.price),
        fee: Number(tradeForm.fee || 0),
        tax: Number(tradeForm.tax || 0),
        tradeUid: submittedTradeUid || undefined,
        note: submittedNote || undefined,
      });
      syncLedgerScopeAfterMutation(createdTrade?.ledgerScope);
      if (!mountedRef.current) return;
      if (tradeFormRevisionRef.current === submittedRevision) {
        tradeFormRevisionRef.current += 1;
        setTradeForm((prev) => ({
          ...prev,
          symbol: '',
          tradeUid: '',
          note: '',
        }));
      }
      if (activeQueryAccountIdRef.current === submittedAccountId || activeQueryAccountIdRef.current === undefined) {
        await refreshPortfolioDataRef.current();
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setError(getParsedApiError(err));
    } finally {
      tradeSubmitInFlightRef.current.delete(submittedAccountId);
      if (mountedRef.current) {
        setAccountBusy(setTradeSubmittingAccounts, submittedAccountId, false);
      }
    }
  };

  const handleCashSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!writableAccountId) {
      setWriteWarning('请先在右上角选择具体账户，再进行录入或导入提交。');
      return;
    }
    const submittedAccountId = writableAccountId;
    if (cashSubmitInFlightRef.current.has(submittedAccountId)) return;
    const submittedRevision = cashFormRevisionRef.current;
    const submittedNote = cashForm.note;
    cashSubmitInFlightRef.current.add(submittedAccountId);
    setAccountBusy(setCashSubmittingAccounts, submittedAccountId, true);
    try {
      setWriteWarning(null);
      const createdCash = await portfolioApi.createCashLedger({
        accountId: submittedAccountId,
        eventDate: cashForm.eventDate,
        direction: cashForm.direction,
        amount: Number(cashForm.amount),
        currency: cashForm.currency || undefined,
        note: submittedNote || undefined,
      });
      syncLedgerScopeAfterMutation(createdCash?.ledgerScope);
      if (!mountedRef.current) return;
      if (cashFormRevisionRef.current === submittedRevision) {
        cashFormRevisionRef.current += 1;
        setCashForm((prev) => ({
          ...prev,
          amount: '',
          note: '',
        }));
      }
      if (activeQueryAccountIdRef.current === submittedAccountId || activeQueryAccountIdRef.current === undefined) {
        await refreshPortfolioDataRef.current();
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setError(getParsedApiError(err));
    } finally {
      cashSubmitInFlightRef.current.delete(submittedAccountId);
      if (mountedRef.current) {
        setAccountBusy(setCashSubmittingAccounts, submittedAccountId, false);
      }
    }
  };

  const handleCorporateSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!writableAccountId) {
      setWriteWarning('请先在右上角选择具体账户，再进行录入或导入提交。');
      return;
    }
    const submittedAccountId = writableAccountId;
    if (corpSubmitInFlightRef.current.has(submittedAccountId)) return;
    const submittedRevision = corpFormRevisionRef.current;
    const submittedSymbol = corpForm.symbol;
    const submittedNote = corpForm.note;
    corpSubmitInFlightRef.current.add(submittedAccountId);
    setAccountBusy(setCorpSubmittingAccounts, submittedAccountId, true);
    try {
      setWriteWarning(null);
      const createdCorp = await portfolioApi.createCorporateAction({
        accountId: submittedAccountId,
        symbol: submittedSymbol,
        effectiveDate: corpForm.effectiveDate,
        actionType: corpForm.actionType,
        cashDividendPerShare: corpForm.cashDividendPerShare ? Number(corpForm.cashDividendPerShare) : undefined,
        splitRatio: corpForm.splitRatio ? Number(corpForm.splitRatio) : undefined,
        note: submittedNote || undefined,
      });
      syncLedgerScopeAfterMutation(createdCorp?.ledgerScope);
      if (!mountedRef.current) return;
      if (corpFormRevisionRef.current === submittedRevision) {
        corpFormRevisionRef.current += 1;
        setCorpForm((prev) => ({
          ...prev,
          symbol: '',
          note: '',
        }));
      }
      if (activeQueryAccountIdRef.current === submittedAccountId || activeQueryAccountIdRef.current === undefined) {
        await refreshPortfolioDataRef.current();
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setError(getParsedApiError(err));
    } finally {
      corpSubmitInFlightRef.current.delete(submittedAccountId);
      if (mountedRef.current) {
        setAccountBusy(setCorpSubmittingAccounts, submittedAccountId, false);
      }
    }
  };

  const handleParseCsv = async () => {
    if (!csvFile || csvParseInFlightRef.current) return;
    csvParseInFlightRef.current = true;
    const parseAccountId = activeQueryAccountIdRef.current;
    const parseStartedSeq = csvCommitSeqRef.current;
    try {
      setCsvParsing(true);
      const parsed = await portfolioApi.parseCsvImport(selectedBroker, csvFile);
      if (!mountedRef.current) return;
      setCsvParseResult(parsed);
      if (parseAccountId !== undefined) {
        setCsvCommitResultsByAccount((prev) => {
          const existing = prev[parseAccountId];
          if (!existing || existing.seq > parseStartedSeq) {
            return prev;
          }
          const next = { ...prev };
          delete next[parseAccountId];
          return next;
        });
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setError(getParsedApiError(err));
    } finally {
      csvParseInFlightRef.current = false;
      if (mountedRef.current) {
        setCsvParsing(false);
      }
    }
  };

  const handleCommitCsv = async () => {
    if (!csvFile) return;
    if (!writableAccountId) {
      setWriteWarning('请先在右上角选择具体账户，再进行录入或导入提交。');
      return;
    }
    const submittedAccountId = writableAccountId;
    if (csvCommitInFlightRef.current.has(submittedAccountId)) return;
    const submittedBroker = selectedBroker;
    const submittedFile = csvFile;
    const submittedDryRun = csvDryRun;
    csvCommitInFlightRef.current.add(submittedAccountId);
    try {
      setWriteWarning(null);
      setAccountBusy(setCsvCommittingAccounts, submittedAccountId, true);
      const committed = await portfolioApi.commitCsvImport(
        submittedAccountId,
        submittedBroker,
        submittedFile,
        submittedDryRun,
      );
      const effectiveDryRun = typeof committed.dryRun === 'boolean' ? committed.dryRun : submittedDryRun;
      if (!effectiveDryRun) {
        syncLedgerScopeAfterMutation(committed?.ledgerScope);
      }
      if (!mountedRef.current) return;
      const commitSeq = csvCommitSeqRef.current + 1;
      csvCommitSeqRef.current = commitSeq;
      setCsvCommitResultsByAccount((prev) => ({
        ...prev,
        [submittedAccountId]: {
          result: committed,
          dryRun: effectiveDryRun,
          seq: commitSeq,
        },
      }));
      if (
        !effectiveDryRun
        && (activeQueryAccountIdRef.current === submittedAccountId || activeQueryAccountIdRef.current === undefined)
      ) {
        await refreshPortfolioDataRef.current();
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setError(getParsedApiError(err));
    } finally {
      csvCommitInFlightRef.current.delete(submittedAccountId);
      if (mountedRef.current) {
        setAccountBusy(setCsvCommittingAccounts, submittedAccountId, false);
      }
    }
  };

  const openDeleteDialog = (item: PendingDelete) => {
    if (!writableAccountId) {
      setWriteWarning('请先在右上角选择具体账户，再进行删除修正。');
      return;
    }
    setPendingDelete(item);
  };

  const openAccountDeleteDialog = () => {
    if (!writableAccount) {
      setWriteWarning('请先选择具体账户，再删除持仓账户。');
      return;
    }
    setPendingAccountDelete({
      accountId: writableAccount.id,
      accountName: writableAccount.name,
    });
  };

  const handleConfirmAccountDelete = async () => {
    if (!pendingAccountDelete || accountDeleteLoading || accountDeleteInFlightRef.current) return;

    accountDeleteInFlightRef.current = true;
    try {
      setAccountDeleteLoading(true);
      setWriteWarning(null);
      const deletedAccountId = pendingAccountDelete.accountId;
      const deletedAccount = accounts.find((item) => item.id === deletedAccountId);
      const deletedFingerprint = buildPortfolioAccountFingerprint(deletedAccount);
      const expectedRaw = deletedFingerprint
        ? serializeStoredPortfolioAccount(deletedFingerprint)
        : null;
      await portfolioApi.deleteAccount(deletedAccountId);
      if (!mountedRef.current) return;
      setCsvCommitResultsByAccount((prev) => {
        if (!(deletedAccountId in prev)) return prev;
        const next = { ...prev };
        delete next[deletedAccountId];
        return next;
      });
      const hasRemainingAccounts = accounts.some((item) => item.id !== deletedAccountId);
      userModifiedAccountRef.current = true;
      activeQueryAccountIdRef.current = undefined;
      setSelectedAccount('all');
      setRestoredAccountFallback(false);
      if (deletedFingerprint && expectedRaw !== null) {
        // Fall back to read-only 'all' with lock-free retirement/CAS so we neither auto-enable another
        // unchosen write target nor clobber a newer explicit selection in another window/tab.
        persistSelectedAccountPreference('all', {
          expectedRaw,
          expectedAccount: deletedFingerprint,
          expectedDesktopAccount: deletedFingerprint,
          expectedLedgerScopes: Array.isArray(deletedAccount?.previousLedgerScopes)
            ? deletedAccount.previousLedgerScopes
            : undefined,
        });
      }
      setPendingAccountDelete(null);
      setShowCreateAccount(!hasRemainingAccounts);
      await loadAccounts();
      if (!mountedRef.current) return;
      activeEventPageRef.current = 1;
      setEventPage(1);
    } catch (err) {
      if (!mountedRef.current) return;
      setError(getParsedApiError(err));
    } finally {
      accountDeleteInFlightRef.current = false;
      if (mountedRef.current) {
        setAccountDeleteLoading(false);
      }
    }
  };

  const handleConfirmDelete = async () => {
    if (!pendingDelete || deleteLoading || deleteInFlightRef.current) return;
    if (!writableAccountId) {
      setWriteWarning('请先在右上角选择具体账户，再进行删除修正。');
      setPendingDelete(null);
      return;
    }

    const submittedAccountId = writableAccountId;
    const submittedEventsScopeKey = eventsScopeKey;
    deleteInFlightRef.current = true;
    const nextPage = currentEventCount === 1 && eventPage > 1 ? eventPage - 1 : eventPage;
    try {
      setDeleteLoading(true);
      setWriteWarning(null);
      let deleteResult;
      if (pendingDelete.eventType === 'trade') {
        deleteResult = await portfolioApi.deleteTrade(pendingDelete.id);
      } else if (pendingDelete.eventType === 'cash') {
        deleteResult = await portfolioApi.deleteCashLedger(pendingDelete.id);
      } else {
        deleteResult = await portfolioApi.deleteCorporateAction(pendingDelete.id);
      }
      syncLedgerScopeAfterMutation(deleteResult?.ledgerScope);
      if (!mountedRef.current) return;
      setPendingDelete(null);
      if (activeEventsScopeKeyRef.current === submittedEventsScopeKey && nextPage !== eventPage) {
        activeEventPageRef.current = nextPage;
        setEventPage(nextPage);
      }
      if (activeQueryAccountIdRef.current === submittedAccountId || activeQueryAccountIdRef.current === undefined) {
        await refreshPortfolioDataRef.current(
          activeEventsScopeKeyRef.current === submittedEventsScopeKey ? nextPage : undefined,
        );
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setError(getParsedApiError(err));
    } finally {
      deleteInFlightRef.current = false;
      if (mountedRef.current) {
        setDeleteLoading(false);
      }
    }
  };

  const handleCreateAccount = async (e: React.FormEvent) => {
    e.preventDefault();
    if (accountCreating || accountCreateInFlightRef.current) return;
    const name = accountForm.name.trim();
    if (!name) {
      setAccountCreateError(text.accountNameRequired);
      setAccountCreateSuccess(null);
      return;
    }
    accountCreateInFlightRef.current = true;
    try {
      setAccountCreating(true);
      setAccountCreateError(null);
      setAccountCreateSuccess(null);
      const created = await portfolioApi.createAccount({
        name,
        broker: accountForm.broker.trim() || undefined,
        market: accountForm.market,
        baseCurrency: accountForm.baseCurrency.trim() || defaultCurrencyForMarket(accountForm.market),
      });
      if (!mountedRef.current) return;
      accountsRequestRef.current += 1;
      accountsCommittedSeqRef.current = accountsRequestRef.current;
      userModifiedAccountRef.current = true;
      initialRestoreDoneRef.current = true;
      activeQueryAccountIdRef.current = created.id;
      setAccounts((prev) => (prev.some((item) => item.id === created.id) ? prev : [...prev, created]));
      setSelectedAccount(created.id);
      setAccountSelectionReady(true);
      setAccountsLoading(false);
      setAccountsLoadError(null);
      setRestoredAccountFallback(false);
      const createdFingerprint = buildPortfolioAccountFingerprint(created);
      persistSelectedAccountPreference(createdFingerprint ?? 'all');
      setShowCreateAccount(false);
      setWriteWarning(null);
      setAccountForm({
        name: '',
        broker: 'Demo',
        market: accountForm.market,
        baseCurrency: accountForm.baseCurrency,
      });
      setAccountCreateSuccess(text.createAccountSucceeded);
      await loadAccounts();
      if (!mountedRef.current) return;
    } catch (err) {
      if (!mountedRef.current) return;
      const parsed = getParsedApiError(err);
      setAccountCreateError(parsed.message || text.createAccountFailed);
      setAccountCreateSuccess(null);
    } finally {
      accountCreateInFlightRef.current = false;
      if (mountedRef.current) {
        setAccountCreating(false);
      }
    }
  };

  const handleRefresh = async () => {
    await Promise.all([loadAccounts(), loadSnapshotAndRisk(), loadEvents(), loadBrokers()]);
    if (!mountedRef.current) return;
    setPortfolioSignalsRefreshKey((current) => current + 1);
  };

  const reloadSnapshotAndRiskForScope = useCallback(async (
    requestedViewKey: string,
    requestedRequestId: number,
    requestedAccountId: number | undefined,
    requestedCostMethod: PortfolioCostMethod,
  ): Promise<boolean> => {
    if (!isActiveRefreshContext(requestedViewKey, requestedRequestId)) {
      return false;
    }
    const snapReqId = snapshotRequestRef.current + 1;
    snapshotRequestRef.current = snapReqId;

    setRiskWarning(null);

    try {
      const snapshotData = await portfolioApi.getSnapshot({
        accountId: requestedAccountId,
        costMethod: requestedCostMethod,
        includeRealtime: false,
      });
      if (!isActiveRefreshContext(requestedViewKey, requestedRequestId)) {
        return false;
      }
      if (snapReqId < snapshotCommittedSeqRef.current) {
        return true;
      }
      snapshotCommittedSeqRef.current = snapReqId;
      setSnapshot(snapshotData);
      setError(null);

      try {
        const riskData = await portfolioApi.getRisk({
          accountId: requestedAccountId,
          costMethod: requestedCostMethod,
          includeRealtime: false,
        });
        if (!isActiveRefreshContext(requestedViewKey, requestedRequestId)) {
          return false;
        }
        if (snapReqId < riskCommittedSeqRef.current) {
          return true;
        }
        riskCommittedSeqRef.current = snapReqId;
        setRisk(riskData);
        setRiskWarning(null);
      } catch (riskErr) {
        if (!isActiveRefreshContext(requestedViewKey, requestedRequestId)) {
          return false;
        }
        if (snapReqId < riskCommittedSeqRef.current || snapReqId !== snapshotRequestRef.current) {
          return true;
        }
        riskCommittedSeqRef.current = snapReqId;
        setRisk(null);
        const parsed = getParsedApiError(riskErr);
        setRiskWarning(parsed.message || '风险数据获取失败，已降级为仅展示快照数据。');
      }
      return true;
    } catch (err) {
      if (!isActiveRefreshContext(requestedViewKey, requestedRequestId)) {
        return false;
      }
      if (snapReqId < snapshotCommittedSeqRef.current || snapReqId !== snapshotRequestRef.current) {
        return true;
      }
      snapshotCommittedSeqRef.current = snapReqId;
      riskCommittedSeqRef.current = Math.max(riskCommittedSeqRef.current, snapReqId);
      setSnapshot(null);
      setRisk(null);
      setRiskWarning(null);
      setError(getParsedApiError(err));
      return false;
    }
  }, []);

  const handleRefreshFx = async () => {
    if (!hasAccounts || isLoading || fxRefreshing) {
      return;
    }

    const requestedViewKey = refreshViewKey;
    const requestedAccountId = queryAccountId;
    const requestedCostMethod = costMethod;
    const requestedRequestId = refreshContextRef.current.requestId + 1;
    refreshContextRef.current = {
      viewKey: requestedViewKey,
      requestId: requestedRequestId,
    };

    try {
      setFxRefreshing(true);
      setFxRefreshFeedback(null);
      const result = await portfolioApi.refreshFx({
        accountId: requestedAccountId,
      });
      if (!isActiveRefreshContext(requestedViewKey, requestedRequestId)) {
        return;
      }
      const reloaded = await reloadSnapshotAndRiskForScope(
        requestedViewKey,
        requestedRequestId,
        requestedAccountId,
        requestedCostMethod,
      );
      if (!reloaded || !isActiveRefreshContext(requestedViewKey, requestedRequestId)) {
        return;
      }
      setFxRefreshFeedback(buildFxRefreshFeedback(result));
    } catch (err) {
      if (!isActiveRefreshContext(requestedViewKey, requestedRequestId)) {
        return;
      }
      setError(getParsedApiError(err));
    } finally {
      if (isActiveRefreshContext(requestedViewKey, requestedRequestId)) {
        setFxRefreshing(false);
      }
    }
  };

  const decisionSignalRiskPreviewItems = (risk?.decisionSignalRisk?.items ?? []).slice(0, 3);
  const formatDecisionSignalRiskAction = (signal: Partial<DecisionSignalItem>): string => (
    getDecisionActionLabel(
      signal.action,
      signal.actionLabel,
      null,
      text.alert,
      decisionActionLabels,
    ) ?? text.alert
  );
  const snapshotQualityMessage = snapshot?.dataQuality === 'partial' && snapshot.limitations?.length
    ? snapshot.limitations
      .map((limitation) => formatPortfolioLimitation(limitation, language))
      .join(language === 'en' ? '; ' : '；')
    : null;

  const handleSelectAccount = (rawValue: string) => {
    const next = normalizePortfolioAccountOption(rawValue);
    userModifiedAccountRef.current = true;
    setRestoredAccountFallback(false);
    activeQueryAccountIdRef.current = next === 'all' ? undefined : next;
    setSelectedAccount(next);
    if (next === 'all') {
      persistSelectedAccountPreference('all');
      return;
    }
    const matched = accounts.find((item) => item.id === next);
    const fingerprint = buildPortfolioAccountFingerprint(matched);
    persistSelectedAccountPreference(fingerprint ?? 'all');
  };

  const handleSelectCostMethod = (rawValue: string) => {
    const next = normalizeStoredPortfolioCostMethod(rawValue);
    userModifiedCostMethodRef.current = true;
    setCostMethod(next);
    persistCostMethodPreference(next);
  };

  return (
    <div className="portfolio-page min-h-screen space-y-4 p-4 md:p-6">
      <section className="space-y-3">
        <div className="space-y-2">
          <h1 className="text-xl md:text-2xl font-semibold text-foreground">{text.title}</h1>
          <p className="text-xs md:text-sm text-secondary">
            {text.description}
          </p>
        </div>
        {hasAccounts ? (
          <div className="rounded-xl border border-white/10 bg-white/[0.02] p-3">
            <div className="grid grid-cols-1 xl:grid-cols-[minmax(0,1fr)_220px_280px] gap-2 items-end">
              <div>
                <p className="text-xs text-secondary mb-1">{text.accountView}</p>
                <select
                  value={String(selectedAccount)}
                  onChange={(e) => handleSelectAccount(e.target.value)}
                  className={PORTFOLIO_SELECT_CLASS}
                >
                  <option value="all">{text.allAccounts}</option>
                  {accounts.map((account) => (
                    <option key={account.id} value={account.id}>
                      {account.name} (#{account.id})
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <p className="text-xs text-secondary mb-1">{text.costMethod}</p>
                <select
                  value={costMethod}
                  onChange={(e) => handleSelectCostMethod(e.target.value)}
                  className={PORTFOLIO_SELECT_CLASS}
                >
                  <option value="fifo">{text.fifo}</option>
                  <option value="avg">{text.avg}</option>
                </select>
              </div>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  className="btn-secondary text-sm flex-1"
                  onClick={() => {
                    setShowCreateAccount((prev) => !prev);
                    setAccountCreateError(null);
                    setAccountCreateSuccess(null);
                  }}
                >
                  {showCreateAccount ? text.collapseCreate : text.createAccount}
                </button>
                <button
                  type="button"
                  onClick={() => void handleRefresh()}
                  disabled={isLoading || fxRefreshing}
                  className="btn-secondary text-sm flex-1"
                >
                  {isLoading ? text.refreshing : text.refreshData}
                </button>
                <button
                  type="button"
                  onClick={openAccountDeleteDialog}
                  disabled={!canDeleteSelectedAccount}
                  className="btn-secondary text-sm flex-1 border-red-400/40 text-red-100 hover:bg-red-500/15 disabled:border-white/10 disabled:text-secondary"
                >
                  {accountDeleteLoading ? text.deletingAccount : text.deleteAccount}
                </button>
              </div>
            </div>
          </div>
        ) : accountsLoadError ? (
          <div className="flex flex-wrap items-center gap-2">
            <InlineAlert
              variant="warning"
              className="inline-block rounded-lg px-3 py-2 text-xs shadow-none"
              message={accountsLoadError.message || text.noAccounts}
            />
            <button
              type="button"
              className="btn-secondary text-xs px-3 py-2"
              disabled={accountsLoading}
              onClick={() => void loadAccounts()}
            >
              {accountsLoading ? text.refreshing : text.retryLoadAccounts}
            </button>
          </div>
        ) : (
          <InlineAlert
            variant="warning"
            className="inline-block rounded-lg px-3 py-2 text-xs shadow-none"
            message={text.noAccounts}
          />
        )}
      </section>

      {error ? <ApiErrorAlert error={error} onDismiss={() => setError(null)} /> : null}
      {restoredAccountFallback ? (
        <InlineAlert
          variant="warning"
          title={text.restoredAccountFallbackTitle}
          message={text.restoredAccountFallbackMessage}
        />
      ) : null}
      {preferenceSaveFailureKind ? (
        <InlineAlert
          variant="warning"
          title={text.preferenceSaveWarningTitle}
          message={
            preferenceSaveFailureKind === 'cleared'
              ? text.preferenceSaveWarningCleared
              : text.preferenceSaveWarningReadOnly
          }
        />
      ) : null}
      {riskWarning ? (
        <InlineAlert
          variant="warning"
          title={text.riskDegraded}
          message={riskWarning}
        />
      ) : null}
      {writeWarning ? (
        <InlineAlert
          variant="warning"
          title={text.operationHint}
          message={writeWarning}
        />
      ) : null}
      {positionAnalysisMessage ? (
        <InlineAlert
          variant="success"
          title={text.analysisTask}
          message={positionAnalysisMessage}
        />
      ) : null}

      {(showCreateAccount || !hasAccounts) ? (
        <Card padding="md">
          <div className="flex items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-foreground">{text.createAccount}</h2>
            {hasAccounts ? (
              <button
                type="button"
                className="btn-secondary text-xs px-3 py-1"
                onClick={() => {
                  setShowCreateAccount(false);
                  setAccountCreateError(null);
                  setAccountCreateSuccess(null);
                }}
              >
                {text.collapse}
              </button>
            ) : (
              <span className="text-xs text-secondary">{text.createAccountAutoSwitch}</span>
            )}
          </div>
          {accountCreateError ? (
            <InlineAlert
              variant="danger"
              className="mt-2 rounded-lg px-2 py-1 text-xs shadow-none"
              title={text.createAccountFailedTitle}
              message={accountCreateError}
            />
          ) : null}
          {accountCreateSuccess ? (
            <InlineAlert
              variant="success"
              className="mt-2 rounded-lg px-2 py-1 text-xs shadow-none"
              title={text.createAccountSucceededTitle}
              message={accountCreateSuccess}
            />
          ) : null}
          <form className="mt-3 grid grid-cols-1 md:grid-cols-2 gap-2" onSubmit={handleCreateAccount}>
            <input
              className={`${PORTFOLIO_INPUT_CLASS} md:col-span-2`}
              placeholder={text.accountNamePlaceholder}
              value={accountForm.name}
              onChange={(e) => setAccountForm((prev) => ({ ...prev, name: e.target.value }))}
            />
            <input
              className={PORTFOLIO_INPUT_CLASS}
              placeholder={text.brokerPlaceholder}
              value={accountForm.broker}
              onChange={(e) => setAccountForm((prev) => ({ ...prev, broker: e.target.value }))}
            />
            <input
              className={PORTFOLIO_INPUT_CLASS}
              placeholder={text.baseCurrencyPlaceholder}
              value={accountForm.baseCurrency}
              onChange={(e) => setAccountForm((prev) => ({ ...prev, baseCurrency: e.target.value.toUpperCase() }))}
            />
            <select
              className={PORTFOLIO_SELECT_CLASS}
              value={accountForm.market}
              onChange={(e) => {
                const market = e.target.value as PortfolioAccountMarket;
                setAccountForm((prev) => ({
                  ...prev,
                  market,
                  // Follow the market's currency unless the user typed a different one.
                  baseCurrency: prev.baseCurrency === defaultCurrencyForMarket(prev.market)
                    ? defaultCurrencyForMarket(market)
                    : prev.baseCurrency,
                }));
              }}
            >
              {ACCOUNT_MARKETS.map(({ code, label }) => (
                <option key={code} value={code}>
                  {text.marketOption.replace('{market}', text[label]).replace('{code}', code)}
                </option>
              ))}
            </select>
            <button type="submit" className="btn-secondary text-sm" disabled={accountCreating}>
              {accountCreating ? text.creatingAccount : text.createAccountSubmit}
            </button>
          </form>
        </Card>
      ) : null}

      {snapshotQualityMessage ? (
        <InlineAlert
          variant="warning"
          title={text.snapshotPartialTitle}
          message={snapshotQualityMessage}
          className="rounded-xl px-3 py-2 text-xs shadow-none"
        />
      ) : null}

      <section className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-3">
        <Card variant="gradient" padding="md">
          <p className="text-xs text-secondary">{text.totalEquity}</p>
          <p className="mt-1 text-xl font-semibold text-foreground">{formatMoney(snapshot?.totalEquity, snapshot?.currency || 'CNY')}</p>
        </Card>
        <Card variant="gradient" padding="md">
          <p className="text-xs text-secondary">{text.totalMarketValue}</p>
          <p className="mt-1 text-xl font-semibold text-foreground">{formatMoney(snapshot?.totalMarketValue, snapshot?.currency || 'CNY')}</p>
        </Card>
        <Card variant="gradient" padding="md">
          <p className="text-xs text-secondary">{text.totalCash}</p>
          <p className="mt-1 text-xl font-semibold text-foreground">{formatMoney(snapshot?.totalCash, snapshot?.currency || 'CNY')}</p>
        </Card>
        <Card variant="gradient" padding="md">
          <div className="flex items-start justify-between gap-3">
            <p className="text-xs text-secondary">{text.fxStatus}</p>
            <button
              type="button"
              className="btn-secondary !px-3 !py-1 !text-xs shrink-0"
              onClick={() => void handleRefreshFx()}
              disabled={!hasAccounts || isLoading || fxRefreshing}
            >
              {fxRefreshing ? text.refreshing : text.refreshFx}
            </button>
          </div>
          <div className="mt-2">{snapshot?.fxStale === true
            ? <Badge variant="warning">{text.stale}</Badge>
            : snapshot?.fxStale === false
              ? <Badge variant="success">{text.latest}</Badge>
              : <Badge variant="default">{riskDashboardText.unavailable}</Badge>}</div>
          {fxRefreshFeedback ? (
            <InlineAlert
              variant={getFxRefreshFeedbackVariant(fxRefreshFeedback.tone)}
              title={text.fxRefreshResult}
              message={fxRefreshFeedback.text}
              className="mt-3 rounded-xl px-3 py-2 text-xs shadow-none"
            />
          ) : null}
        </Card>
      </section>

      <section>
        <Card padding="md">
          <div className="mb-4 flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
            <div className="flex items-center gap-2">
              <ShieldCheck className="h-4 w-4 text-cyan" />
              <h2 className="text-sm font-semibold text-foreground">{riskDashboardText.title}</h2>
            </div>
            <div className="flex flex-wrap items-center gap-2 text-xs text-secondary">
              <span>{riskDashboardText.positions}: {positionCount}</span>
              <span>{text.totalMarketValue}: {formatMoney(exposureTotal, snapshot?.currency || 'CNY')}</span>
            </div>
          </div>
          <div className="grid gap-4 xl:grid-cols-[minmax(0,1.25fr)_minmax(0,0.75fr)]">
            <div className="min-w-0">
              <div className="mb-2 flex items-center gap-2 text-xs font-semibold text-secondary">
                <AlertTriangle className="h-3.5 w-3.5 text-warning" />
                {riskDashboardText.riskFlags}
              </div>
              <div className="grid gap-2 md:grid-cols-2 xl:grid-cols-3">
                {portfolioRiskFlags.map((flag) => (
                  <PortfolioRiskFlagCard key={flag.key} flag={flag} text={riskDashboardText} />
                ))}
              </div>
            </div>
            <div className="grid min-w-0 gap-3 md:grid-cols-2 xl:grid-cols-1">
              <div className="mb-[-0.25rem] hidden items-center gap-2 text-xs font-semibold text-secondary xl:flex">
                <Layers3 className="h-3.5 w-3.5 text-cyan" />
                {riskDashboardText.marketExposure} / {riskDashboardText.currencyExposure}
              </div>
              <PortfolioExposureList
                title={riskDashboardText.marketExposure}
                rows={marketExposureRows}
                currency={snapshot?.currency || 'CNY'}
                emptyLabel={exposureEmptyLabel}
                positionLabel={riskDashboardText.positions}
              />
              <PortfolioExposureList
                title={riskDashboardText.currencyExposure}
                rows={currencyExposureRows}
                currency={snapshot?.currency || 'CNY'}
                emptyLabel={exposureEmptyLabel}
                positionLabel={riskDashboardText.positions}
              />
            </div>
          </div>
        </Card>
      </section>

      <section className="grid grid-cols-1 xl:grid-cols-3 gap-3">
        <Card className="xl:col-span-2" padding="md">
          <div className="flex items-center justify-between mb-3">
            <h2 className="text-sm font-semibold text-foreground">{text.positionsTitle}</h2>
            <span className="text-xs text-secondary">{formatUiText(text.countItems, { count: positionCount })}</span>
          </div>
          {portfolioSignalsWarning ? (
            <InlineAlert
              variant="warning"
              title={t('decisionSignals.portfolioWarningTitle')}
              message={portfolioSignalsWarning}
              className="mb-3 rounded-xl px-3 py-2 text-xs shadow-none"
            />
          ) : null}
          {snapshot === null ? (
            <EmptyState
              title={isLoading || (!accountSelectionReady && accountsLoading) ? text.refreshing : riskDashboardText.snapshotUnavailable}
              description={riskDashboardText.snapshotUnavailableDescription}
              className="border-none bg-transparent px-4 py-8 shadow-none"
            />
          ) : positionRows.length === 0 ? (
            <EmptyState
              title={text.noPositionsTitle}
              description={text.noPositionsDescription}
              className="border-none bg-transparent px-4 py-8 shadow-none"
            />
          ) : (
            <div className="overflow-x-auto">
              <table className="min-w-[860px] w-full text-sm">
                <thead className="text-xs text-secondary border-b border-white/10">
                  <tr>
                    <th className="text-left py-2 pr-2">{text.account}</th>
                    <th className="text-left py-2 pr-2">{text.code}</th>
                    <th className="text-right py-2 pr-2">{text.quantity}</th>
                    <th className="text-right py-2 pr-2">{text.avgCost}</th>
                    <th className="text-right py-2 pr-2">{text.lastPrice}</th>
                    <th className="text-right py-2 pr-2">{text.marketValue}</th>
                    <th className="text-right py-2 pr-3">{text.unrealizedPnl}</th>
                    <th className="text-right py-2 pr-3">{text.returnPct}</th>
                    <th className="min-w-[9rem] text-right py-2 pr-3">{t('decisionSignals.portfolioColumn')}</th>
                    <th className="w-20 text-right py-2">{text.action}</th>
                  </tr>
                </thead>
                <tbody>
                  {positionRows.map((row) => {
                    const rowKey = `${row.accountId}-${row.symbol}-${row.market}`;
                    const analyzing = Boolean(analyzingPositionKeys[rowKey]);
                    const signal = signalByPositionKey.get(rowKey);
                    return (
                    <tr key={rowKey} className="border-b border-white/5">
                      <td className="py-2 pr-2 text-secondary">{row.accountName}</td>
                      <td className="py-2 pr-2 font-mono text-foreground">{row.symbol}</td>
                      <td className="py-2 pr-2 text-right">{row.quantity.toFixed(2)}</td>
                      <td className="py-2 pr-2 text-right">{row.avgCost.toFixed(4)}</td>
                      <td className="py-2 pr-2 text-right">
                        <div>{formatPositionPrice(row)}</div>
                        <div className={`text-[11px] ${hasPositionPrice(row) ? 'text-secondary' : 'text-warning'}`}>
                          {getPositionPriceLabel(row)}
                        </div>
                      </td>
                      <td className="py-2 pr-2 text-right">{formatPositionMoney(row.marketValueBase, row)}</td>
                      <td
                        className={`py-2 pr-3 text-right ${
                          hasPositionPrice(row)
                            ? getPnlToneClass(row.unrealizedPnlBase)
                            : 'text-secondary'
                        }`}
                      >
                        {formatPositionMoney(row.unrealizedPnlBase, row)}
                      </td>
                      <td
                        className={`py-2 pr-3 text-right ${
                          hasPositionPrice(row) && row.unrealizedPnlPct !== null && row.unrealizedPnlPct !== undefined
                            ? getPnlToneClass(row.unrealizedPnlPct)
                            : 'text-secondary'
                        }`}
                      >
                        {formatSignedPct(row.unrealizedPnlPct)}
                      </td>
                      <td className="py-2 pr-3 text-right align-top">
                        <PortfolioSignalSummary item={signal} loading={portfolioSignalsLoading} />
                      </td>
                      <td className="py-2 text-right">
                        <button
                          type="button"
                          onClick={() => void handleAnalyzePosition(row)}
                          disabled={analyzing}
                          className="btn-secondary px-2 py-1 text-xs disabled:cursor-wait disabled:opacity-60"
                        >
                          {analyzing ? text.submitting : text.analyze}
                        </button>
                      </td>
                    </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </Card>

        <Card padding="md">
          <h2 className="text-sm font-semibold text-foreground mb-3">
            {concentrationMode === 'sector' ? text.sectorConcentration : text.positionConcentrationFallback}
          </h2>
          {concentrationPieData.length > 0 ? (
            <div className="h-64">
              <ResponsiveContainer width="100%" height="100%">
                <PieChart>
                  <Pie data={concentrationPieData} dataKey="value" nameKey="name" cx="50%" cy="50%" outerRadius={90}>
                    {concentrationPieData.map((entry, index) => (
                      <Cell key={`cell-${entry.name}`} fill={PIE_COLORS[index % PIE_COLORS.length]} />
                    ))}
                  </Pie>
                  <Tooltip formatter={(value) => `${Number(value).toFixed(2)}%`} />
                  <Legend />
                </PieChart>
              </ResponsiveContainer>
            </div>
          ) : (
            <EmptyState
              title={text.noConcentrationTitle}
              description={text.noConcentrationDescription}
              className="border-none bg-transparent px-4 py-10 shadow-none"
            />
          )}
          <div className="mt-3 text-xs text-secondary space-y-1">
            <div>{text.displayScope}: {concentrationMode === 'sector' ? text.sectorDimension : text.positionDimensionFallback}</div>
            <div>{text.sectorAlert}: {riskAvailability.sectorConcentration ? (risk?.sectorConcentration?.alert ? text.yes : text.no) : riskDashboardText.unavailable}</div>
            <div>{text.topWeight}: {formatPct(concentrationTopWeight)}</div>
          </div>
        </Card>
      </section>

      {writeBlocked && hasAccounts ? (
        <InlineAlert
          variant="warning"
          className="rounded-lg px-3 py-2 text-xs shadow-none"
          message={text.writeBlocked}
        />
      ) : null}

      <section className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-3">
        <Card padding="md">
          <h3 className="text-sm font-semibold text-foreground mb-2">{text.drawdownMonitor}</h3>
          <div className="text-xs text-secondary space-y-1">
            <div>{text.maxDrawdown}: {riskAvailability.drawdown ? formatPct(risk?.drawdown?.maxDrawdownPct) : '--'}</div>
            <div>{text.currentDrawdown}: {riskAvailability.drawdown ? formatPct(risk?.drawdown?.currentDrawdownPct) : '--'}</div>
            <div>{text.alert}: {riskAvailability.drawdown ? (risk?.drawdown?.alert ? text.yes : text.no) : riskDashboardText.unavailable}</div>
          </div>
        </Card>
        <Card padding="md">
          <h3 className="text-sm font-semibold text-foreground mb-2">{text.stopLossWarning}</h3>
          <div className="text-xs text-secondary space-y-1">
            <div>{text.triggeredCount}: {riskAvailability.stopLoss ? (risk?.stopLoss?.triggeredCount ?? 0) : '--'}</div>
            <div>{text.nearCount}: {riskAvailability.stopLoss ? (risk?.stopLoss?.nearCount ?? 0) : '--'}</div>
            <div>{text.alert}: {riskAvailability.stopLoss ? (risk?.stopLoss?.nearAlert ? text.yes : text.no) : riskDashboardText.unavailable}</div>
          </div>
        </Card>
        <Card padding="md">
          <h3 className="text-sm font-semibold text-foreground mb-2">{text.scope}</h3>
          <div className="text-xs text-secondary space-y-1">
            <div>{text.accountCount}: {snapshot?.accountCount ?? '--'}</div>
            <div>{text.currency}: {snapshot?.currency || '--'}</div>
            <div>{text.costMethodShort}: {(snapshot?.costMethod || costMethod).toUpperCase()}</div>
          </div>
        </Card>
        <Card padding="md">
          <h3 className="text-sm font-semibold text-foreground mb-2">{text.aiRiskSignals}</h3>
          <div className="text-xs text-secondary space-y-1">
            {!riskAvailability.decisionSignalRisk ? (
              <div className="text-warning">{text.aiRiskUnavailable}</div>
            ) : (
              <>
                <div>{text.aiRiskTotal}: {risk?.decisionSignalRisk?.total ?? 0}</div>
                <div>
                  {text.sellSignals}: {risk?.decisionSignalRisk?.actions?.sell ?? 0} · {text.reduceSignals}: {risk?.decisionSignalRisk?.actions?.reduce ?? 0} · {text.alertSignals}: {risk?.decisionSignalRisk?.actions?.alert ?? 0}
                </div>
                {decisionSignalRiskPreviewItems.length > 0 ? (
                  <div className="space-y-1 pt-1">
                    {decisionSignalRiskPreviewItems.map((item) => (
                      <div key={`${item.accountId ?? 'all'}-${item.market}-${item.symbol}-${item.signal.id ?? item.signal.action}`} className="truncate text-foreground">
                        {item.symbol} · {formatDecisionSignalRiskAction(item.signal)}
                      </div>
                    ))}
                  </div>
                ) : (
                  <div>{text.noAiRiskSignals}</div>
                )}
              </>
            )}
          </div>
        </Card>
      </section>

      <section className="grid grid-cols-1 xl:grid-cols-3 gap-3">
        <Card padding="md">
          <h3 className="text-sm font-semibold text-foreground mb-3">手工录入：交易</h3>
          <form className="space-y-2" onSubmit={handleTradeSubmit}>
            <input className={PORTFOLIO_INPUT_CLASS} placeholder="股票代码（例如 600519）" value={tradeForm.symbol}
              onChange={(e) => updateTradeForm((prev) => ({ ...prev, symbol: e.target.value }))} required />
            <div className="grid grid-cols-2 gap-2">
              <input className={PORTFOLIO_INPUT_CLASS} type="date" value={tradeForm.tradeDate}
                onChange={(e) => updateTradeForm((prev) => ({ ...prev, tradeDate: e.target.value }))} required />
              <select className={PORTFOLIO_SELECT_CLASS} value={tradeForm.side}
                onChange={(e) => updateTradeForm((prev) => ({ ...prev, side: e.target.value as PortfolioSide }))}>
                <option value="buy">买入</option>
                <option value="sell">卖出</option>
              </select>
            </div>
            <div className="grid grid-cols-2 gap-2">
              <input className={PORTFOLIO_INPUT_CLASS} type="number" min="0" step="0.0001" placeholder="数量（必填）" value={tradeForm.quantity}
                onChange={(e) => updateTradeForm((prev) => ({ ...prev, quantity: e.target.value }))} required />
              <input className={PORTFOLIO_INPUT_CLASS} type="number" min="0" step="0.0001" placeholder="成交价（必填）" value={tradeForm.price}
                onChange={(e) => updateTradeForm((prev) => ({ ...prev, price: e.target.value }))} required />
            </div>
            <div className="grid grid-cols-2 gap-2">
              <input className={PORTFOLIO_INPUT_CLASS} type="number" min="0" step="0.0001" placeholder="手续费（可选）" value={tradeForm.fee}
                onChange={(e) => updateTradeForm((prev) => ({ ...prev, fee: e.target.value }))} />
              <input className={PORTFOLIO_INPUT_CLASS} type="number" min="0" step="0.0001" placeholder="税费（可选）" value={tradeForm.tax}
                onChange={(e) => updateTradeForm((prev) => ({ ...prev, tax: e.target.value }))} />
            </div>
            <p className="text-xs text-secondary">手续费和税费可留空，系统将按 0 处理。</p>
            <button type="submit" className="btn-secondary w-full" disabled={!writableAccountId || tradeSubmitting}>提交交易</button>
          </form>
        </Card>

        <Card padding="md">
          <h3 className="text-sm font-semibold text-foreground mb-3">手工录入：资金流水</h3>
          <form className="space-y-2" onSubmit={handleCashSubmit}>
            <div className="grid grid-cols-2 gap-2">
              <input className={PORTFOLIO_INPUT_CLASS} type="date" value={cashForm.eventDate}
                onChange={(e) => updateCashForm((prev) => ({ ...prev, eventDate: e.target.value }))} required />
              <select className={PORTFOLIO_SELECT_CLASS} value={cashForm.direction}
                onChange={(e) => updateCashForm((prev) => ({ ...prev, direction: e.target.value as PortfolioCashDirection }))}>
                <option value="in">流入</option>
                <option value="out">流出</option>
              </select>
            </div>
            <input className={PORTFOLIO_INPUT_CLASS} type="number" min="0" step="0.0001" placeholder="金额"
              value={cashForm.amount} onChange={(e) => updateCashForm((prev) => ({ ...prev, amount: e.target.value }))} required />
            <input className={PORTFOLIO_INPUT_CLASS} placeholder={`币种（可选，默认 ${writableAccount?.baseCurrency || '账户基准币'}）`} value={cashForm.currency}
              onChange={(e) => updateCashForm((prev) => ({ ...prev, currency: e.target.value }))} />
            <button type="submit" className="btn-secondary w-full" disabled={!writableAccountId || cashSubmitting}>提交资金流水</button>
          </form>
        </Card>

        <Card padding="md">
          <h3 className="text-sm font-semibold text-foreground mb-3">手工录入：公司行为</h3>
          <form className="space-y-2" onSubmit={handleCorporateSubmit}>
            <input className={PORTFOLIO_INPUT_CLASS} placeholder="股票代码" value={corpForm.symbol}
              onChange={(e) => updateCorpForm((prev) => ({ ...prev, symbol: e.target.value }))} required />
            <div className="grid grid-cols-2 gap-2">
              <input className={PORTFOLIO_INPUT_CLASS} type="date" value={corpForm.effectiveDate}
                onChange={(e) => updateCorpForm((prev) => ({ ...prev, effectiveDate: e.target.value }))} required />
              <select className={PORTFOLIO_SELECT_CLASS} value={corpForm.actionType}
                onChange={(e) => updateCorpForm((prev) => ({ ...prev, actionType: e.target.value as PortfolioCorporateActionType }))}>
                <option value="cash_dividend">现金分红</option>
                <option value="split_adjustment">拆并股调整</option>
              </select>
            </div>
            {corpForm.actionType === 'cash_dividend' ? (
              <input className={PORTFOLIO_INPUT_CLASS} type="number" min="0" step="0.000001" placeholder="每股分红"
                value={corpForm.cashDividendPerShare}
                onChange={(e) => updateCorpForm((prev) => ({ ...prev, cashDividendPerShare: e.target.value, splitRatio: '' }))} required />
            ) : (
              <input className={PORTFOLIO_INPUT_CLASS} type="number" min="0" step="0.000001" placeholder="拆并股比例"
                value={corpForm.splitRatio}
                onChange={(e) => updateCorpForm((prev) => ({ ...prev, splitRatio: e.target.value, cashDividendPerShare: '' }))} required />
            )}
            <button type="submit" className="btn-secondary w-full" disabled={!writableAccountId || corpSubmitting}>提交企业行为</button>
          </form>
        </Card>
      </section>

      <section className="grid grid-cols-1 xl:grid-cols-2 gap-3">
        <Card padding="md">
          <h3 className="text-sm font-semibold text-foreground mb-3">券商 CSV 导入</h3>
          <div className="space-y-2">
            {brokerLoadWarning ? (
              <InlineAlert
                variant="warning"
                className="rounded-lg px-2 py-1 text-xs shadow-none"
                message={brokerLoadWarning}
              />
            ) : null}
            <div className="grid grid-cols-2 gap-2">
              <select className={PORTFOLIO_SELECT_CLASS} value={selectedBroker} onChange={(e) => setSelectedBroker(e.target.value)}>
                {brokers.length > 0 ? (
                  brokers.map((item) => <option key={item.broker} value={item.broker}>{formatBrokerLabel(item.broker, item.displayName)}</option>)
                ) : (
                  <option value="huatai">huatai（华泰）</option>
                )}
              </select>
              <label className={PORTFOLIO_FILE_PICKER_CLASS}>
                选择 CSV
                <input type="file" accept=".csv" className="hidden"
                  onChange={(e) => setCsvFile(e.target.files && e.target.files[0] ? e.target.files[0] : null)} />
              </label>
            </div>
            <div className="flex items-center gap-2 text-xs text-secondary">
              <input id="csv-dry-run" type="checkbox" checked={csvDryRun} onChange={(e) => setCsvDryRun(e.target.checked)} />
              <label htmlFor="csv-dry-run">仅预演（不写入）</label>
            </div>
            <div className="flex gap-2">
              <button type="button" className="btn-secondary flex-1" disabled={!csvFile || csvParsing} onClick={() => void handleParseCsv()}>
                {csvParsing ? '解析中...' : '解析文件'}
              </button>
              <button type="button" className="btn-secondary flex-1"
                disabled={!csvFile || !writableAccountId || csvCommitting} onClick={() => void handleCommitCsv()}>
                {csvCommitting ? '提交中...' : '提交导入'}
              </button>
            </div>
            {csvParseResult ? (
              <InlineAlert
                variant={getCsvParseVariant(csvParseResult)}
                title="CSV 解析结果"
                message={`有效 ${csvParseResult.recordCount} 条，跳过 ${csvParseResult.skippedCount} 条，错误 ${csvParseResult.errorCount} 条。`}
                className="rounded-lg px-3 py-2 text-xs shadow-none"
              />
            ) : null}
            {activeCsvCommitEntry ? (
              <InlineAlert
                variant={getCsvCommitVariant(activeCsvCommitEntry.result, activeCsvCommitEntry.dryRun)}
                title={activeCsvCommitEntry.dryRun ? 'CSV 预演结果' : 'CSV 提交结果'}
                message={`${activeCsvCommitEntry.dryRun ? '预演检查' : '实际写入'}：写入 ${activeCsvCommitEntry.result.insertedCount} 条，重复 ${activeCsvCommitEntry.result.duplicateCount} 条，失败 ${activeCsvCommitEntry.result.failedCount} 条。`}
                className="rounded-lg px-3 py-2 text-xs shadow-none"
              />
            ) : null}
          </div>
        </Card>

        <Card padding="md">
          <h3 className="text-sm font-semibold text-foreground mb-3">事件记录</h3>
          <div className="space-y-2">
            <div className="grid grid-cols-2 gap-2">
              <select className={PORTFOLIO_SELECT_CLASS} value={eventType} onChange={(e) => setEventType(e.target.value as EventType)}>
                <option value="trade">交易流水</option>
                <option value="cash">资金流水</option>
                <option value="corporate">公司行为</option>
              </select>
              <button
                type="button"
                className="btn-secondary text-sm"
                onClick={() => void loadEvents()}
                disabled={eventLoading || !accountSelectionReady}
              >
                {eventLoading || (!accountSelectionReady && accountsLoading) ? '加载中...' : '刷新流水'}
              </button>
            </div>
            <div className="grid grid-cols-2 gap-2">
              <input className={PORTFOLIO_INPUT_CLASS} type="date" value={eventDateFrom} onChange={(e) => setEventDateFrom(e.target.value)} />
              <input className={PORTFOLIO_INPUT_CLASS} type="date" value={eventDateTo} onChange={(e) => setEventDateTo(e.target.value)} />
            </div>
            {(eventType === 'trade' || eventType === 'corporate') ? (
              <input className={PORTFOLIO_INPUT_CLASS} placeholder="按股票代码筛选" value={eventSymbol}
                onChange={(e) => setEventSymbol(e.target.value)} />
            ) : null}
            {eventType === 'trade' ? (
              <select className={PORTFOLIO_SELECT_CLASS} value={eventSide} onChange={(e) => setEventSide(e.target.value as '' | PortfolioSide)}>
                <option value="">全部买卖方向</option>
                <option value="buy">买入</option>
                <option value="sell">卖出</option>
              </select>
            ) : null}
            {eventType === 'cash' ? (
              <select className={PORTFOLIO_SELECT_CLASS} value={eventDirection}
                onChange={(e) => setEventDirection(e.target.value as '' | PortfolioCashDirection)}>
                <option value="">全部资金方向</option>
                <option value="in">流入</option>
                <option value="out">流出</option>
              </select>
            ) : null}
            {eventType === 'corporate' ? (
              <select className={PORTFOLIO_SELECT_CLASS} value={eventActionType}
                onChange={(e) => setEventActionType(e.target.value as '' | PortfolioCorporateActionType)}>
                <option value="">全部公司行为</option>
                <option value="cash_dividend">现金分红</option>
                <option value="split_adjustment">拆并股调整</option>
              </select>
            ) : null}
            <div className="text-[11px] text-secondary">
              {writeBlocked ? '删除修正仅在单账户视图可用。请先选择具体账户后再删除错误流水。' : '如有错误流水，可直接删除后重新录入。'}
            </div>
            <div className="max-h-64 overflow-auto rounded-lg border border-white/10 p-2">
              {!accountSelectionReady ? (
                accountsLoading ? (
                  <EmptyState
                    title={text.ledgerAwaitingAccountsTitle}
                    description={text.ledgerAwaitingAccountsDescription}
                    className="border-none bg-transparent px-3 py-6 shadow-none"
                  />
                ) : (
                  <InlineAlert
                    variant="warning"
                    title={text.ledgerAccountsFailedTitle}
                    message={text.ledgerAccountsFailedMessage}
                    className="rounded-lg px-3 py-2 text-xs shadow-none"
                  />
                )
              ) : eventsError ? (
                <InlineAlert
                  variant="danger"
                  title="流水加载失败"
                  message={eventsError.message || '无法加载事件流水，请刷新重试。'}
                  className="rounded-lg px-3 py-2 text-xs shadow-none"
                />
              ) : (
                <>
                  {eventType === 'trade' && tradeEvents.map((item) => (
                    <div key={`t-${item.id}`} className="flex items-start justify-between gap-3 border-b border-white/5 py-2 text-xs text-secondary">
                      <div className="min-w-0">
                        {item.tradeDate} {formatSideLabel(item.side)} {item.symbol} 数量={item.quantity} 价格={item.price}
                      </div>
                      {!writeBlocked ? (
                        <button
                          type="button"
                          className="btn-secondary shrink-0 !px-3 !py-1 !text-[11px]"
                          onClick={() => openDeleteDialog({
                            eventType: 'trade',
                            id: item.id,
                            message: `确认删除 ${item.tradeDate} 的${formatSideLabel(item.side)}流水 ${item.symbol}（数量 ${item.quantity}，价格 ${item.price}）吗？`,
                          })}
                        >
                          删除
                        </button>
                      ) : null}
                    </div>
                  ))}
                  {eventType === 'cash' && cashEvents.map((item) => (
                    <div key={`c-${item.id}`} className="flex items-start justify-between gap-3 border-b border-white/5 py-2 text-xs text-secondary">
                      <div className="min-w-0">
                        {item.eventDate} {formatCashDirectionLabel(item.direction)} {item.amount} {item.currency}
                      </div>
                      {!writeBlocked ? (
                        <button
                          type="button"
                          className="btn-secondary shrink-0 !px-3 !py-1 !text-[11px]"
                          onClick={() => openDeleteDialog({
                            eventType: 'cash',
                            id: item.id,
                            message: `确认删除 ${item.eventDate} 的资金流水（${formatCashDirectionLabel(item.direction)} ${item.amount} ${item.currency}）吗？`,
                          })}
                        >
                          删除
                        </button>
                      ) : null}
                    </div>
                  ))}
                  {eventType === 'corporate' && corporateEvents.map((item) => (
                    <div key={`ca-${item.id}`} className="flex items-start justify-between gap-3 border-b border-white/5 py-2 text-xs text-secondary">
                      <div className="min-w-0">
                        {item.effectiveDate} {formatCorporateActionLabel(item.actionType)} {item.symbol}
                      </div>
                      {!writeBlocked ? (
                        <button
                          type="button"
                          className="btn-secondary shrink-0 !px-3 !py-1 !text-[11px]"
                          onClick={() => openDeleteDialog({
                            eventType: 'corporate',
                            id: item.id,
                            message: `确认删除 ${item.effectiveDate} 的公司行为 ${formatCorporateActionLabel(item.actionType)}（${item.symbol}）吗？`,
                          })}
                        >
                          删除
                        </button>
                      ) : null}
                    </div>
                  ))}
                  {!eventLoading
                    && ((eventType === 'trade' && tradeEvents.length === 0)
                      || (eventType === 'cash' && cashEvents.length === 0)
                      || (eventType === 'corporate' && corporateEvents.length === 0)) ? (
                        <EmptyState
                          title="暂无流水"
                          description="调整筛选条件或先录入一笔交易、资金流水或公司行为。"
                          className="border-none bg-transparent px-3 py-6 shadow-none"
                        />
                      ) : null}
                </>
              )}
            </div>
            <div className="flex items-center justify-between text-xs text-secondary">
              <span>第 {eventPage} / {totalEventPages} 页</span>
              <div className="flex gap-2">
                <button type="button" className="btn-secondary text-xs px-3 py-1" disabled={eventPage <= 1}
                  onClick={() => setEventPage((prev) => Math.max(1, prev - 1))}>
                  上一页
                </button>
                <button type="button" className="btn-secondary text-xs px-3 py-1" disabled={eventPage >= totalEventPages}
                  onClick={() => setEventPage((prev) => Math.min(totalEventPages, prev + 1))}>
                  下一页
                </button>
              </div>
            </div>
          </div>
        </Card>
      </section>
      <ConfirmDialog
        isOpen={Boolean(pendingDelete)}
        title="删除错误流水"
        message={pendingDelete?.message || '确认删除这条流水吗？'}
        confirmText={deleteLoading ? '删除中...' : '确认删除'}
        cancelText="取消"
        isDanger
        onConfirm={() => void handleConfirmDelete()}
        onCancel={() => {
          if (!deleteLoading) {
            setPendingDelete(null);
          }
        }}
      />
      <ConfirmDialog
        isOpen={Boolean(pendingAccountDelete)}
        title={text.deleteAccountTitle}
        message={
          pendingAccountDelete
            ? formatUiText(text.deleteAccountMessage, {
              name: pendingAccountDelete.accountName,
              id: pendingAccountDelete.accountId,
            })
            : ''
        }
        confirmText={accountDeleteLoading ? text.deletingAccount : text.deleteAccountConfirm}
        isDanger
        onConfirm={() => void handleConfirmAccountDelete()}
        onCancel={() => {
          if (!accountDeleteLoading) {
            setPendingAccountDelete(null);
          }
        }}
      />
    </div>
  );
};

export default PortfolioPage;
