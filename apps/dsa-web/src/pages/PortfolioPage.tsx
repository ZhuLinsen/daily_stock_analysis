import type React from 'react';
import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Pie, PieChart, ResponsiveContainer, Tooltip, Legend, Cell } from 'recharts';
import { decisionSignalsApi } from '../api/decisionSignals';
import { portfolioApi } from '../api/portfolio';
import type { ParsedApiError } from '../api/error';
import { getParsedApiError } from '../api/error';
import { Tabs } from 'antd';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { ApiErrorAlert, Card, ConfirmDialog, EChart, EmptyState, InlineAlert } from '../components/common';
import type { EChartOption } from '../components/common';
import { PortfolioTrendTab } from '../components/portfolio/PortfolioTrendTab';
import { WeeklyReviewTab } from '../components/portfolio/WeeklyReviewTab';
import { PortfolioSignalSummary } from '../components/decision-signals/DecisionSignalDisplay';
import { useUiLanguage } from '../contexts/UiLanguageContext';
import { formatUiText } from '../i18n/uiText';
import { PORTFOLIO_TEXT } from '../locales/featureText';
import {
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
  PortfolioIndicatorItem,
  PortfolioQmtSyncResponse,
  PortfolioRiskResponse,
  PortfolioSide,
  PortfolioSnapshotResponse,
  PortfolioTradeListItem,
} from '../types/portfolio';
import { areStockCodesEquivalent, normalizeStockCode } from '../utils/stockCode';
import { parseDecisionSignalDate } from '../utils/decisionSignalTime';
import { buildDecisionActionLabelMap, getDecisionActionLabel } from '../utils/decisionAction';

const PIE_COLORS = ['#00d4ff', '#00ff88', '#ffaa00', '#ff7a45', '#7f8cff', '#ff4466'];
const DEFAULT_PAGE_SIZE = 20;
const PORTFOLIO_SIGNAL_LOOKUP_CONCURRENCY = 6;
const FALLBACK_BROKERS: PortfolioImportBrokerItem[] = [
  { broker: 'huatai', aliases: [], displayName: '华泰' },
  { broker: 'citic', aliases: ['zhongxin'], displayName: '中信' },
  { broker: 'cmb', aliases: ['cmbchina', 'zhaoshang'], displayName: '招商' },
];

type AccountOption = 'all' | number;
type EventType = 'trade' | 'cash' | 'corporate';

type FlatPosition = PortfolioPositionItem & {
  accountId: number;
  accountName: string;
};

/** 行展开详情的 60 日收盘迷你曲线（无 text 依赖，组件外构建）。 */
const buildSparklineOption = (points: { date: string; close: number }[]): EChartOption => ({
  backgroundColor: 'transparent',
  grid: { left: 48, right: 8, top: 8, bottom: 20 },
  tooltip: { trigger: 'axis' },
  xAxis: { type: 'category', data: points.map((point) => point.date) },
  yAxis: { type: 'value', scale: true },
  series: [
    {
      type: 'line',
      showSymbol: false,
      data: points.map((point) => point.close),
      lineStyle: { width: 1.5, color: '#22d3ee' },
      areaStyle: { color: 'rgba(34, 211, 238, 0.10)' },
    },
  ],
});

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

const PORTFOLIO_INPUT_CLASS =
  'input-surface input-focus-glow h-11 w-full rounded-xl border bg-transparent px-4 text-sm transition-all focus:outline-none disabled:cursor-not-allowed disabled:opacity-60';
const PORTFOLIO_SELECT_CLASS = `${PORTFOLIO_INPUT_CLASS} appearance-none pr-10`;
const PORTFOLIO_FILTER_SELECT_CLASS =
  'input-surface input-focus-glow h-8 w-auto min-w-[7rem] appearance-none rounded-lg border bg-transparent px-2 pr-7 text-xs transition-all focus:outline-none disabled:cursor-not-allowed disabled:opacity-60';
const PORTFOLIO_FILE_PICKER_CLASS =
  'input-surface input-focus-glow flex h-11 w-full cursor-pointer items-center justify-center rounded-xl border bg-transparent px-4 text-sm transition-all focus:outline-none disabled:cursor-not-allowed disabled:opacity-60';

// 饼图扇区内标注占比；小于 4% 的扇区不标注（避免小扇区文字重叠，占比仍可在悬浮提示查看）
const PIE_PERCENT_LABEL_MIN_PCT = 4;

type PieLabelProps = {
  cx?: number;
  cy?: number;
  midAngle?: number;
  innerRadius?: number;
  outerRadius?: number;
  percent?: number;
};

function renderPiePercentLabel({ cx = 0, cy = 0, midAngle = 0, innerRadius = 0, outerRadius = 0, percent = 0 }: PieLabelProps) {
  const pct = percent * 100;
  if (pct < PIE_PERCENT_LABEL_MIN_PCT) return null;
  const radius = innerRadius + (outerRadius - innerRadius) * 0.55;
  const rad = (-midAngle * Math.PI) / 180;
  return (
    <text
      x={cx + radius * Math.cos(rad)}
      y={cy + radius * Math.sin(rad)}
      fill="#e5e7eb"
      textAnchor="middle"
      dominantBaseline="central"
      fontSize={10}
    >
      {`${pct.toFixed(0)}%`}
    </text>
  );
}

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

const DECISION_SIGNAL_MARKETS = new Set<DecisionSignalMarket>(['cn', 'hk', 'us', 'jp', 'kr', 'tw']);
type PortfolioAccountMarket = 'cn' | 'hk' | 'us' | 'jp' | 'kr' | 'tw';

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
  const decisionActionLabels = useMemo(() => buildDecisionActionLabelMap(t), [t]);

  // Set page title
  useEffect(() => {
    document.title = text.documentTitle;
  }, [text.documentTitle]);

  const [accounts, setAccounts] = useState<PortfolioAccountItem[]>([]);
  const [selectedAccount, setSelectedAccount] = useState<AccountOption>('all');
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
  const [costMethod, setCostMethod] = useState<PortfolioCostMethod>('fifo');
  const [snapshot, setSnapshot] = useState<PortfolioSnapshotResponse | null>(null);
  const [risk, setRisk] = useState<PortfolioRiskResponse | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<ParsedApiError | null>(null);
  const [riskWarning, setRiskWarning] = useState<string | null>(null);
  const [writeWarning, setWriteWarning] = useState<string | null>(null);
  const [portfolioSignals, setPortfolioSignals] = useState<DecisionSignalItem[]>([]);
  const [portfolioSignalsLoading, setPortfolioSignalsLoading] = useState(false);
  const [portfolioSignalsWarning, setPortfolioSignalsWarning] = useState<string | null>(null);
  const [portfolioSignalsRefreshKey, setPortfolioSignalsRefreshKey] = useState(0);
  const portfolioSignalsRequestRef = useRef(0);
  const [positionAnalysisLoadingKey, setPositionAnalysisLoadingKey] = useState<string | null>(null);
  const [positionAnalysisMessage, setPositionAnalysisMessage] = useState<string | null>(null);

  const [brokers, setBrokers] = useState<PortfolioImportBrokerItem[]>([]);
  const [selectedBroker, setSelectedBroker] = useState('huatai');
  const [csvFile, setCsvFile] = useState<File | null>(null);
  const [csvDryRun, setCsvDryRun] = useState(true);
  const [csvParsing, setCsvParsing] = useState(false);
  const [csvCommitting, setCsvCommitting] = useState(false);
  const [csvParseResult, setCsvParseResult] = useState<PortfolioImportParseResponse | null>(null);
  const [csvCommitResult, setCsvCommitResult] = useState<PortfolioImportCommitResponse | null>(null);
  const [brokerLoadWarning, setBrokerLoadWarning] = useState<string | null>(null);
  const [qmtSyncTarget, setQmtSyncTarget] = useState<'auto' | number>('auto');
  const [qmtSyncLoading, setQmtSyncLoading] = useState<'dry' | 'run' | null>(null);
  const [qmtSyncResult, setQmtSyncResult] = useState<PortfolioQmtSyncResponse | null>(null);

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
  const [tradeEvents, setTradeEvents] = useState<PortfolioTradeListItem[]>([]);
  const [cashEvents, setCashEvents] = useState<PortfolioCashLedgerListItem[]>([]);
  const [corporateEvents, setCorporateEvents] = useState<PortfolioCorporateActionListItem[]>([]);
  const [pendingDelete, setPendingDelete] = useState<PendingDelete | null>(null);
  const [deleteLoading, setDeleteLoading] = useState(false);
  const [pendingAccountDelete, setPendingAccountDelete] = useState<PendingAccountDelete | null>(null);
  const [accountDeleteArmed, setAccountDeleteArmed] = useState(false);
  const [accountDeleteLoading, setAccountDeleteLoading] = useState(false);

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
  const hasAccounts = accounts.length > 0;
  const writableAccount = selectedAccount === 'all' ? undefined : accounts.find((item) => item.id === selectedAccount);
  const writableAccountId = writableAccount?.id;
  const writeBlocked = !writableAccountId;
  const canDeleteSelectedAccount = Boolean(writableAccountId) && !isLoading && !accountDeleteLoading;
  const totalEventPages = Math.max(1, Math.ceil(eventTotal / DEFAULT_PAGE_SIZE));
  const currentEventCount = eventType === 'trade'
    ? tradeEvents.length
    : eventType === 'cash'
      ? cashEvents.length
      : corporateEvents.length;

  const loadAccounts = useCallback(async () => {
    try {
      const response = await portfolioApi.getAccounts(false);
      const items = response.accounts || [];
      setAccounts(items);
      setSelectedAccount((prev) => {
        if (items.length === 0) return 'all';
        if (prev !== 'all' && !items.some((item) => item.id === prev)) return items[0].id;
        return prev;
      });
      if (items.length === 0) setShowCreateAccount(true);
    } catch (err) {
      setError(getParsedApiError(err));
    }
  }, []);

  const loadBrokers = useCallback(async () => {
    try {
      const response = await portfolioApi.listImportBrokers();
      const brokerItems = response.brokers || [];
      if (brokerItems.length === 0) {
        setBrokers(FALLBACK_BROKERS);
        setBrokerLoadWarning('券商列表接口返回为空，已回退为内置券商列表（华泰/中信/招商）。');
        if (!FALLBACK_BROKERS.some((item) => item.broker === selectedBroker)) {
          setSelectedBroker(FALLBACK_BROKERS[0].broker);
        }
        return;
      }
      setBrokers(brokerItems);
      setBrokerLoadWarning(null);
      if (!brokerItems.some((item) => item.broker === selectedBroker)) {
        setSelectedBroker(brokerItems[0].broker);
      }
    } catch {
      setBrokers(FALLBACK_BROKERS);
      setBrokerLoadWarning('券商列表接口不可用，已回退为内置券商列表（华泰/中信/招商）。');
      if (!FALLBACK_BROKERS.some((item) => item.broker === selectedBroker)) {
        setSelectedBroker(FALLBACK_BROKERS[0].broker);
      }
    }
  }, [selectedBroker]);

  const loadSnapshotAndRisk = useCallback(async () => {
    setIsLoading(true);
    setRiskWarning(null);
    try {
      const snapshotData = await portfolioApi.getSnapshot({
        accountId: queryAccountId,
        costMethod,
        includeRealtime: false,
      });
      setSnapshot(snapshotData);
      setError(null);

      try {
        const riskData = await portfolioApi.getRisk({
          accountId: queryAccountId,
          costMethod,
          includeRealtime: false,
        });
        setRisk(riskData);
      } catch (riskErr) {
        setRisk(null);
        const parsed = getParsedApiError(riskErr);
        setRiskWarning(parsed.message || '风险数据获取失败，已降级为仅展示快照数据。');
      }
    } catch (err) {
      setSnapshot(null);
      setRisk(null);
      setError(getParsedApiError(err));
    } finally {
      setIsLoading(false);
    }
  }, [queryAccountId, costMethod]);

  const loadEventsPage = useCallback(async (page: number) => {
    setEventLoading(true);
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
        setCorporateEvents(response.items || []);
        setEventTotal(response.total || 0);
      }
    } catch (err) {
      setError(getParsedApiError(err));
    } finally {
      setEventLoading(false);
    }
  }, [
    eventActionType,
    eventDateFrom,
    eventDateTo,
    eventDirection,
    eventSide,
    eventSymbol,
    eventType,
    queryAccountId,
  ]);

  const loadEvents = useCallback(async () => {
    await loadEventsPage(eventPage);
  }, [eventPage, loadEventsPage]);

  // ---- 持仓技术指标（总览增强列 + 行展开详情；失败只降级为 -- 不阻塞快照） ----
  const [indicatorMap, setIndicatorMap] = useState<Map<string, PortfolioIndicatorItem>>(new Map());
  const [expandedRowKeys, setExpandedRowKeys] = useState<Set<string>>(new Set());

  const loadIndicators = useCallback(async () => {
    try {
      const response = await portfolioApi.getHoldingIndicators({ accountId: queryAccountId });
      setIndicatorMap(new Map((response.items || []).map((item) => [item.symbol, item])));
    } catch {
      setIndicatorMap(new Map());
    }
  }, [queryAccountId]);

  const togglePositionRow = (rowKey: string) => {
    setExpandedRowKeys((prev) => {
      const next = new Set(prev);
      if (next.has(rowKey)) {
        next.delete(rowKey);
      } else {
        next.add(rowKey);
      }
      return next;
    });
  };

  const renderMetricCell = (label: string, value: React.ReactNode) => (
    <div className="flex items-baseline justify-between gap-3">
      <span className="text-xs text-secondary">{label}</span>
      <span className="text-sm text-foreground">{value}</span>
    </div>
  );

  const isCbRow = (row: FlatPosition) => row.category === 'convertible_bond';

  const renderPositionDetail = (row: FlatPosition, indicator?: PortfolioIndicatorItem) => {
    const cb = indicator?.cb;
    const holdingDays = indicator?.holdingDaysByAccount?.[String(row.accountId)];
    const detailLine = (label: string, value: string) => (
      <p className="text-sm">
        <span className="mr-2 text-xs uppercase tracking-wider text-secondary">{label}</span>
        <span className="text-foreground">{value}</span>
      </p>
    );
    return (
      <div className="grid gap-4 lg:grid-cols-[minmax(0,320px)_1fr]">
        <div>
          <p className="mb-1 text-xs text-secondary">
            {text.closeTrend}
            {indicator?.lastBarDate
              ? ` · ${formatUiText(text.indicatorStale, { date: indicator.lastBarDate })}`
              : ''}
          </p>
          {indicator && indicator.sparkline.length > 1 ? (
            <EChart option={buildSparklineOption(indicator.sparkline)} height={140} aria-label={`${row.symbol} ${text.closeTrend}`} />
          ) : (
            <p className="text-xs text-secondary">--</p>
          )}
        </div>
        <div className="space-y-3">
          <div className="grid gap-x-8 gap-y-1.5 sm:grid-cols-2 xl:grid-cols-3">
            {renderMetricCell(text.account, row.accountName)}
            {renderMetricCell(text.quantity, row.quantity.toFixed(2))}
            {renderMetricCell(text.industry, row.industry || text.unclassified)}
            {renderMetricCell(text.category, categoryLabels[row.category || 'stock'] || row.category || '--')}
            {renderMetricCell(text.buyLogic, buyLogicLabels[row.buyLogic || 'undefined'] || row.buyLogic || '--')}
            {renderMetricCell(text.biasMa5, indicator?.biasMa5Pct != null ? formatSignedPct(indicator.biasMa5Pct) : '--')}
            {renderMetricCell(text.biasMa10, indicator?.biasMa10Pct != null ? formatSignedPct(indicator.biasMa10Pct) : '--')}
            {renderMetricCell(text.biasMa20, indicator?.biasMa20Pct != null ? formatSignedPct(indicator.biasMa20Pct) : '--')}
            {renderMetricCell(text.weekChange, indicator?.weekChangePct != null ? formatSignedPct(indicator.weekChangePct) : '--')}
            {renderMetricCell(text.monthChange, indicator?.monthChangePct != null ? formatSignedPct(indicator.monthChangePct) : '--')}
            {renderMetricCell(text.pos52w, indicator?.pos52wPct != null ? `${indicator.pos52wPct}` : '--')}
            {renderMetricCell(text.holdingDaysCol, holdingDays != null ? `${holdingDays}` : '--')}
            {renderMetricCell(
              text.stopLossPrice,
              row.stopLossPrice != null ? String(row.stopLossPrice) : text.noStopLoss,
            )}
            {isCbRow(row)
              ? renderMetricCell(text.cbPremium, cb?.premiumRate != null ? `${cb.premiumRate}%` : '--')
              : renderMetricCell(
                  text.volumeRatio,
                  indicator?.volumeRatio != null ? indicator.volumeRatio.toFixed(2) : '--',
                )}
          </div>
          {isCbRow(row) && cb ? (
            <div className="grid gap-x-8 gap-y-1.5 border-t border-white/10 pt-2 sm:grid-cols-2 xl:grid-cols-3">
              {renderMetricCell(text.cbPriceBand, cb.priceBand || '--')}
              {renderMetricCell(
                text.cbRemainingSize,
                cb.remainingSize != null ? `${cb.remainingSize}` : '--',
              )}
              {renderMetricCell(
                text.daysToMaturityCol,
                cb.daysToMaturity != null ? `${cb.daysToMaturity}` : '--',
              )}
              {cb.forceRedeemCountdown
                ? renderMetricCell(text.cbRedeem, cb.forceRedeemCountdown)
                : null}
            </div>
          ) : null}
          <div className="space-y-1 border-t border-white/10 pt-2">
            {row.buyLogicText ? detailLine(text.buyLogicText, row.buyLogicText) : null}
            {row.note ? detailLine(text.note, row.note) : null}
          </div>
        </div>
      </div>
    );
  };

  const refreshPortfolioData = useCallback(async (page = eventPage) => {
    await Promise.all([loadSnapshotAndRisk(), loadEventsPage(page), loadIndicators()]);
  }, [eventPage, loadEventsPage, loadSnapshotAndRisk, loadIndicators]);

  useEffect(() => {
    void loadAccounts();
    void loadBrokers();
  }, [loadAccounts, loadBrokers]);

  useEffect(() => {
    void loadSnapshotAndRisk();
  }, [loadSnapshotAndRisk]);

  useEffect(() => {
    void loadIndicators();
  }, [loadIndicators]);

  useEffect(() => {
    void loadEvents();
  }, [loadEvents]);

  useEffect(() => {
    void loadIndicators();
  }, [loadIndicators]);

  useEffect(() => {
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

  // 持仓盈亏 = 已实现 + 浮动；比例 = 总盈亏 / 当前持仓总成本
  const positionPnlTotal = Number(snapshot?.realizedPnl ?? 0) + Number(snapshot?.unrealizedPnl ?? 0);
  const positionCostTotal = positionRows.reduce((sum, row) => sum + Number(row.totalCost || 0), 0);
  const positionPnlPct = positionCostTotal > 0 ? (positionPnlTotal / positionCostTotal) * 100 : null;

  // 仓位 = 持仓市值 ÷ 总权益；现金占比与仓位互补
  const totalEquityNum = Number(snapshot?.totalEquity ?? 0);
  const positionRatioPct = totalEquityNum > 0 ? (Number(snapshot?.totalMarketValue ?? 0) / totalEquityNum) * 100 : null;
  const cashRatioPct = totalEquityNum > 0 ? (Number(snapshot?.totalCash ?? 0) / totalEquityNum) * 100 : null;

  // ---- 持仓展示元数据（行业 / 分类 / 买入逻辑 / 备注，支持人工编辑） ----
  const [editingMetaRow, setEditingMetaRow] = useState<FlatPosition | null>(null);
  const [metaSaving, setMetaSaving] = useState(false);
  const [metaMessage, setMetaMessage] = useState<string | null>(null);
  const [metaForm, setMetaForm] = useState({ industry: '', category: 'stock', buyLogic: 'undefined', buyLogicText: '', stopLossPrice: '', note: '' });
  const [autofillRunning, setAutofillRunning] = useState(false);
  const autofillAttemptedRef = useRef(false);

  const categoryLabels: Record<string, string> = useMemo(() => ({
    stock: text.categoryStock,
    etf: text.categoryEtf,
    fund: text.categoryFund,
    convertible_bond: text.categoryConvertibleBond,
  }), [text]);
  const buyLogicLabels: Record<string, string> = useMemo(() => ({
    dividend: text.logicDividend,
    index_tracking: text.logicIndexTracking,
    automated: text.logicAutomated,
    undefined: text.logicUndefined,
    value: text.logicValue,
  }), [text]);
  const categoryOptions = ['stock', 'etf', 'fund', 'convertible_bond'];
  const buyLogicOptions = ['dividend', 'index_tracking', 'automated', 'undefined', 'value'];

  const handleEditMeta = (row: FlatPosition) => {
    setEditingMetaRow(row);
    setMetaMessage(null);
    setMetaForm({
      industry: row.industry || '',
      category: row.category || 'stock',
      buyLogic: row.buyLogic || 'undefined',
      buyLogicText: row.buyLogicText || '',
      stopLossPrice: row.stopLossPrice != null ? String(row.stopLossPrice) : '',
      note: row.note || '',
    });
  };

  const handleSaveMeta = async () => {
    if (!editingMetaRow) return;
    const stopLossText = metaForm.stopLossPrice.trim();
    let stopLossValue: number | null = null;
    if (stopLossText !== '') {
      const parsed = Number(stopLossText);
      if (!Number.isFinite(parsed) || parsed <= 0) {
        setMetaMessage(text.positiveStopLossRequired);
        return;
      }
      stopLossValue = parsed;
    }
    setMetaSaving(true);
    try {
      await portfolioApi.updatePositionMeta({
        accountId: editingMetaRow.accountId,
        symbol: editingMetaRow.symbol,
        industry: metaForm.industry.trim(),
        category: metaForm.category,
        buyLogic: metaForm.buyLogic,
        buyLogicText: metaForm.buyLogicText.trim(),
        stopLossPrice: stopLossValue,
        note: metaForm.note.trim(),
      });
      setEditingMetaRow(null);
      await loadSnapshotAndRisk();
    } catch (err) {
      setError(getParsedApiError(err));
    } finally {
      setMetaSaving(false);
    }
  };

  const handleAutofillMeta = useCallback(async () => {
    setAutofillRunning(true);
    try {
      const result = await portfolioApi.autofillPositionMeta(queryAccountId);
      if (result.industryFilled > 0) {
        await loadSnapshotAndRisk();
      }
      setMetaMessage(formatUiText(text.autofillDone, {
        filled: result.industryFilled,
        candidates: result.industryCandidates,
      }));
    } catch (err) {
      setError(getParsedApiError(err));
    } finally {
      setAutofillRunning(false);
    }
  }, [loadSnapshotAndRisk, queryAccountId, text]);

  // 首次进入页面时，对缺行业的股票/转债自动补全一次（人工值不覆盖）
  useEffect(() => {
    if (autofillAttemptedRef.current || positionRows.length === 0) return;
    const needsIndustry = positionRows.some(
      (row) => !row.industry && (row.category === 'stock' || row.category === 'convertible_bond'),
    );
    if (!needsIndustry) return;
    autofillAttemptedRef.current = true;
    void handleAutofillMeta();
  }, [positionRows, handleAutofillMeta]);

  // ---- 持仓明细筛选（行业 / 分类 / 买入逻辑，纯前端过滤快照数据） ----
  const [industryFilter, setIndustryFilter] = useState('');
  const [categoryFilter, setCategoryFilter] = useState('');
  const [buyLogicFilter, setBuyLogicFilter] = useState('');

  const industryFilterOptions = useMemo(() => {
    const names = new Set<string>();
    for (const row of positionRows) {
      names.add(row.industry || text.unclassified);
    }
    if (industryFilter) {
      names.add(industryFilter); // 数据刷新后保留当前选择，避免选项消失导致显示异常
    }
    return Array.from(names).sort((a, b) => a.localeCompare(b, 'zh-Hans-CN'));
  }, [positionRows, text, industryFilter]);

  const filteredPositionRows = useMemo(() => (
    positionRows.filter((row) =>
      (industryFilter === '' || (row.industry || text.unclassified) === industryFilter)
      && (categoryFilter === '' || (row.category || 'stock') === categoryFilter)
      && (buyLogicFilter === '' || (row.buyLogic || 'undefined') === buyLogicFilter))
  ), [positionRows, industryFilter, categoryFilter, buyLogicFilter, text]);

  const hasPositionFilter = industryFilter !== '' || categoryFilter !== '' || buyLogicFilter !== '';
  const resetPositionFilters = () => {
    setIndustryFilter('');
    setCategoryFilter('');
    setBuyLogicFilter('');
  };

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
    setPositionAnalysisLoadingKey(key);
    setPositionAnalysisMessage(null);
    setError(null);
    try {
      const task = await portfolioApi.analyzePosition(row.symbol, {
        accountId: row.accountId,
        analysisPhase: 'auto',
        force: false,
      });
      setPositionAnalysisMessage(`已提交 ${row.symbol} 分析任务：${task.taskId}`);
    } catch (err) {
      setError(getParsedApiError(err));
    } finally {
      setPositionAnalysisLoadingKey(null);
    }
  };

  const industryPieData = useMemo(() => {
    const buckets = new Map<string, number>();
    for (const row of positionRows) {
      const name = row.industry || text.unclassified;
      buckets.set(name, (buckets.get(name) || 0) + Number(row.marketValueBase || 0));
    }
    return Array.from(buckets.entries())
      .map(([name, value]) => ({ name, value }))
      .filter((item) => item.value > 0)
      .sort((a, b) => b.value - a.value)
      .slice(0, 8);
  }, [positionRows, text]);

  const categoryPieData = useMemo(() => {
    const buckets = new Map<string, number>();
    for (const row of positionRows) {
      const name = categoryLabels[row.category || 'stock'] || row.category || text.unclassified;
      buckets.set(name, (buckets.get(name) || 0) + Number(row.marketValueBase || 0));
    }
    return Array.from(buckets.entries())
      .map(([name, value]) => ({ name, value }))
      .filter((item) => item.value > 0)
      .sort((a, b) => b.value - a.value);
  }, [positionRows, categoryLabels, text]);

  const buyLogicPieData = useMemo(() => {
    const buckets = new Map<string, number>();
    for (const row of positionRows) {
      const name = buyLogicLabels[row.buyLogic || 'undefined'] || row.buyLogic || text.unclassified;
      buckets.set(name, (buckets.get(name) || 0) + Number(row.marketValueBase || 0));
    }
    return Array.from(buckets.entries())
      .map(([name, value]) => ({ name, value }))
      .filter((item) => item.value > 0)
      .sort((a, b) => b.value - a.value);
  }, [positionRows, buyLogicLabels, text]);

  const makePieTooltipFormatter = (data: Array<{ value: number }>) => {
    const total = data.reduce((sum, item) => sum + Number(item.value || 0), 0);
    return (value: unknown): string => {
      const amount = Number(value ?? 0);
      const pct = total > 0 ? (amount / total) * 100 : 0;
      return `${formatMoney(amount, snapshot?.currency || 'CNY')}（${pct.toFixed(1)}%）`;
    };
  };

  const handleTradeSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!writableAccountId) {
      setWriteWarning('请先在右上角选择具体账户，再进行录入或导入提交。');
      return;
    }
    try {
      setWriteWarning(null);
      await portfolioApi.createTrade({
        accountId: writableAccountId,
        symbol: tradeForm.symbol,
        tradeDate: tradeForm.tradeDate,
        side: tradeForm.side,
        quantity: Number(tradeForm.quantity),
        price: Number(tradeForm.price),
        fee: Number(tradeForm.fee || 0),
        tax: Number(tradeForm.tax || 0),
        tradeUid: tradeForm.tradeUid || undefined,
        note: tradeForm.note || undefined,
      });
      await refreshPortfolioData();
      setTradeForm((prev) => ({ ...prev, symbol: '', tradeUid: '', note: '' }));
    } catch (err) {
      setError(getParsedApiError(err));
    }
  };

  const handleCashSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!writableAccountId) {
      setWriteWarning('请先在右上角选择具体账户，再进行录入或导入提交。');
      return;
    }
    try {
      setWriteWarning(null);
      await portfolioApi.createCashLedger({
        accountId: writableAccountId,
        eventDate: cashForm.eventDate,
        direction: cashForm.direction,
        amount: Number(cashForm.amount),
        currency: cashForm.currency || undefined,
        note: cashForm.note || undefined,
      });
      await refreshPortfolioData();
      setCashForm((prev) => ({ ...prev, note: '' }));
    } catch (err) {
      setError(getParsedApiError(err));
    }
  };

  const handleCorporateSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!writableAccountId) {
      setWriteWarning('请先在右上角选择具体账户，再进行录入或导入提交。');
      return;
    }
    try {
      setWriteWarning(null);
      await portfolioApi.createCorporateAction({
        accountId: writableAccountId,
        symbol: corpForm.symbol,
        effectiveDate: corpForm.effectiveDate,
        actionType: corpForm.actionType,
        cashDividendPerShare: corpForm.cashDividendPerShare ? Number(corpForm.cashDividendPerShare) : undefined,
        splitRatio: corpForm.splitRatio ? Number(corpForm.splitRatio) : undefined,
        note: corpForm.note || undefined,
      });
      await refreshPortfolioData();
      setCorpForm((prev) => ({ ...prev, symbol: '', note: '' }));
    } catch (err) {
      setError(getParsedApiError(err));
    }
  };

  const handleParseCsv = async () => {
    if (!csvFile) return;
    try {
      setCsvParsing(true);
      const parsed = await portfolioApi.parseCsvImport(selectedBroker, csvFile);
      setCsvParseResult(parsed);
      setCsvCommitResult(null);
    } catch (err) {
      setError(getParsedApiError(err));
    } finally {
      setCsvParsing(false);
    }
  };

  const handleCommitCsv = async () => {
    if (!csvFile) return;
    if (!writableAccountId) {
      setWriteWarning('请先在右上角选择具体账户，再进行录入或导入提交。');
      return;
    }
    try {
      setWriteWarning(null);
      setCsvCommitting(true);
      const committed = await portfolioApi.commitCsvImport(writableAccountId, selectedBroker, csvFile, csvDryRun);
      setCsvCommitResult(committed);
      if (!csvDryRun) {
        await refreshPortfolioData();
      }
    } catch (err) {
      setError(getParsedApiError(err));
    } finally {
      setCsvCommitting(false);
    }
  };

  // QMT 持仓同步：快照差额生成交易事件，dry_run 预演不落库；手动触发不影响 QMT 上报链路
  const handleQmtSync = async (dryRun: boolean) => {
    try {
      setQmtSyncLoading(dryRun ? 'dry' : 'run');
      setError(null);
      const result = await portfolioApi.syncQmtPositions({
        accountId: qmtSyncTarget === 'auto' ? undefined : qmtSyncTarget,
        dryRun,
      });
      setQmtSyncResult(result);
      if (!dryRun) {
        await refreshPortfolioData();
      }
    } catch (err) {
      setError(getParsedApiError(err));
    } finally {
      setQmtSyncLoading(null);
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
    if (!pendingAccountDelete || accountDeleteLoading) return;

    try {
      setAccountDeleteLoading(true);
      setWriteWarning(null);
      await portfolioApi.deleteAccount(pendingAccountDelete.accountId);
      const nextAccount = accounts.find((item) => item.id !== pendingAccountDelete.accountId);
      setSelectedAccount(nextAccount?.id ?? 'all');
      setPendingAccountDelete(null);
      setAccountDeleteArmed(false);
      setShowCreateAccount(!nextAccount);
      await loadAccounts();
      setEventPage(1);
    } catch (err) {
      setError(getParsedApiError(err));
    } finally {
      setAccountDeleteLoading(false);
    }
  };

  const handleConfirmDelete = async () => {
    if (!pendingDelete || deleteLoading) return;
    if (!writableAccountId) {
      setWriteWarning('请先在右上角选择具体账户，再进行删除修正。');
      setPendingDelete(null);
      return;
    }

    const nextPage = currentEventCount === 1 && eventPage > 1 ? eventPage - 1 : eventPage;
    try {
      setDeleteLoading(true);
      setWriteWarning(null);
      if (pendingDelete.eventType === 'trade') {
        await portfolioApi.deleteTrade(pendingDelete.id);
      } else if (pendingDelete.eventType === 'cash') {
        await portfolioApi.deleteCashLedger(pendingDelete.id);
      } else {
        await portfolioApi.deleteCorporateAction(pendingDelete.id);
      }
      setPendingDelete(null);
      if (nextPage !== eventPage) {
        setEventPage(nextPage);
      }
      await refreshPortfolioData(nextPage);
    } catch (err) {
      setError(getParsedApiError(err));
    } finally {
      setDeleteLoading(false);
    }
  };

  const handleCreateAccount = async (e: React.FormEvent) => {
    e.preventDefault();
    const name = accountForm.name.trim();
    if (!name) {
      setAccountCreateError('账户名称不能为空。');
      setAccountCreateSuccess(null);
      return;
    }
    try {
      setAccountCreating(true);
      setAccountCreateError(null);
      setAccountCreateSuccess(null);
      const created = await portfolioApi.createAccount({
        name,
        broker: accountForm.broker.trim() || undefined,
        market: accountForm.market,
        baseCurrency: accountForm.baseCurrency.trim() || 'CNY',
      });
      await loadAccounts();
      setSelectedAccount(created.id);
      setShowCreateAccount(false);
      setWriteWarning(null);
      setAccountForm({
        name: '',
        broker: 'Demo',
        market: accountForm.market,
        baseCurrency: accountForm.baseCurrency,
      });
      setAccountCreateSuccess('账户创建成功，已自动切换到该账户。');
    } catch (err) {
      const parsed = getParsedApiError(err);
      setAccountCreateError(parsed.message || '创建账户失败，请稍后重试。');
      setAccountCreateSuccess(null);
    } finally {
      setAccountCreating(false);
    }
  };

  const handleRefresh = async () => {
    await Promise.all([loadAccounts(), loadSnapshotAndRisk(), loadEvents(), loadBrokers()]);
    setPortfolioSignalsRefreshKey((current) => current + 1);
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
                  onChange={(e) => setSelectedAccount(e.target.value === 'all' ? 'all' : Number(e.target.value))}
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
                  onChange={(e) => setCostMethod(e.target.value as PortfolioCostMethod)}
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
                  disabled={isLoading}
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
        ) : (
          <InlineAlert
            variant="warning"
            className="inline-block rounded-lg px-3 py-2 text-xs shadow-none"
            message={text.noAccounts}
          />
        )}
      </section>

      <Tabs
        className="mt-2"
        defaultActiveKey="overview"
        items={[
          {
            key: 'overview',
            label: '持仓总览',
            children: (
              <>
      {error ? <ApiErrorAlert error={error} onDismiss={() => setError(null)} /> : null}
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
            <h2 className="text-sm font-semibold text-foreground">新建账户</h2>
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
                收起
              </button>
            ) : (
              <span className="text-xs text-secondary">创建后自动切换到该账户</span>
            )}
          </div>
          {accountCreateError ? (
            <InlineAlert
              variant="danger"
              className="mt-2 rounded-lg px-2 py-1 text-xs shadow-none"
              title="创建账户失败"
              message={accountCreateError}
            />
          ) : null}
          {accountCreateSuccess ? (
            <InlineAlert
              variant="success"
              className="mt-2 rounded-lg px-2 py-1 text-xs shadow-none"
              title="创建账户成功"
              message={accountCreateSuccess}
            />
          ) : null}
          <form className="mt-3 grid grid-cols-1 md:grid-cols-2 gap-2" onSubmit={handleCreateAccount}>
            <input
              className={`${PORTFOLIO_INPUT_CLASS} md:col-span-2`}
              placeholder="账户名称（必填）"
              value={accountForm.name}
              onChange={(e) => setAccountForm((prev) => ({ ...prev, name: e.target.value }))}
            />
            <input
              className={PORTFOLIO_INPUT_CLASS}
              placeholder="券商（可选，如 Demo/华泰）"
              value={accountForm.broker}
              onChange={(e) => setAccountForm((prev) => ({ ...prev, broker: e.target.value }))}
            />
            <input
              className={PORTFOLIO_INPUT_CLASS}
              placeholder="基准币（如 CNY/USD/HKD）"
              value={accountForm.baseCurrency}
              onChange={(e) => setAccountForm((prev) => ({ ...prev, baseCurrency: e.target.value.toUpperCase() }))}
            />
            <select
              className={PORTFOLIO_SELECT_CLASS}
              value={accountForm.market}
              onChange={(e) => setAccountForm((prev) => ({ ...prev, market: e.target.value as PortfolioAccountMarket }))}
            >
              <option value="cn">市场：A 股（cn）</option>
              <option value="hk">市场：港股（hk）</option>
              <option value="us">市场：美股（us）</option>
              <option value="jp">市场：日股（jp）</option>
              <option value="kr">市场：韩股（kr）</option>
              <option value="tw">市场：台股（tw）</option>
            </select>
            <button type="submit" className="btn-secondary text-sm" disabled={accountCreating}>
              {accountCreating ? '创建中...' : '创建账户'}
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
          <p className="mt-0.5 text-xs font-medium text-secondary">{`${text.positionRatio} ${positionRatioPct === null ? '--' : `${positionRatioPct.toFixed(1)}%`}`}</p>
        </Card>
        <Card variant="gradient" padding="md">
          <p className="text-xs text-secondary">{text.totalCash}</p>
          <p className="mt-1 text-xl font-semibold text-foreground">{formatMoney(snapshot?.totalCash, snapshot?.currency || 'CNY')}</p>
          <p className="mt-0.5 text-xs font-medium text-secondary">{`${text.cashRatioLabel} ${cashRatioPct === null ? '--' : `${cashRatioPct.toFixed(1)}%`}`}</p>
        </Card>
        <Card variant="gradient" padding="md">
          <p className="text-xs text-secondary">{text.positionPnl}</p>
          <p className={`mt-1 text-xl font-semibold ${positionPnlTotal >= 0 ? 'text-success' : 'text-danger'}`}>
            {positionPnlTotal >= 0 ? '+' : ''}
            {formatMoney(positionPnlTotal, snapshot?.currency || 'CNY')}
          </p>
          <p className={`mt-0.5 text-xs font-medium ${positionPnlTotal >= 0 ? 'text-success' : 'text-danger'}`}>
            {positionPnlPct === null ? '--' : formatSignedPct(positionPnlPct)}
          </p>
        </Card>
      </section>

      <section className="grid grid-cols-1 gap-3">
        <Card padding="md">
          <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
            <h2 className="text-sm font-semibold text-foreground">{text.positionsTitle}</h2>
            <div className="flex items-center gap-2">
              <span className="text-xs text-secondary">
                {hasPositionFilter
                  ? formatUiText(text.filteredItems, {
                      shown: filteredPositionRows.length,
                      total: positionRows.length,
                    })
                  : formatUiText(text.countItems, { count: positionRows.length })}
              </span>
              <button
                type="button"
                className="btn-secondary px-2 py-1 text-xs disabled:cursor-wait disabled:opacity-60"
                onClick={() => void handleAutofillMeta()}
                disabled={autofillRunning || positionRows.length === 0}
              >
                {autofillRunning ? text.autofillRunning : text.autofillIndustry}
              </button>
            </div>
          </div>
          {positionRows.length > 0 ? (
            <div className="mb-3 flex flex-wrap items-center gap-2">
              <select
                aria-label={text.industry}
                className={PORTFOLIO_FILTER_SELECT_CLASS}
                value={industryFilter}
                onChange={(e) => setIndustryFilter(e.target.value)}
              >
                <option value="">{`${text.industry}: ${text.filterAll}`}</option>
                {industryFilterOptions.map((name) => (
                  <option key={name} value={name}>{name}</option>
                ))}
              </select>
              <select
                aria-label={text.category}
                className={PORTFOLIO_FILTER_SELECT_CLASS}
                value={categoryFilter}
                onChange={(e) => setCategoryFilter(e.target.value)}
              >
                <option value="">{`${text.category}: ${text.filterAll}`}</option>
                {categoryOptions.map((value) => (
                  <option key={value} value={value}>{categoryLabels[value]}</option>
                ))}
              </select>
              <select
                aria-label={text.buyLogic}
                className={PORTFOLIO_FILTER_SELECT_CLASS}
                value={buyLogicFilter}
                onChange={(e) => setBuyLogicFilter(e.target.value)}
              >
                <option value="">{`${text.buyLogic}: ${text.filterAll}`}</option>
                {buyLogicOptions.map((value) => (
                  <option key={value} value={value}>{buyLogicLabels[value]}</option>
                ))}
              </select>
              {hasPositionFilter ? (
                <button
                  type="button"
                  className="btn-secondary px-2 py-1 text-xs"
                  onClick={resetPositionFilters}
                >
                  {text.clearFilters}
                </button>
              ) : null}
            </div>
          ) : null}
          {metaMessage ? (
            <p className="mb-2 text-xs text-secondary">{metaMessage}</p>
          ) : null}
          {portfolioSignalsWarning ? (
            <InlineAlert
              variant="warning"
              title={t('decisionSignals.portfolioWarningTitle')}
              message={portfolioSignalsWarning}
              className="mb-3 rounded-xl px-3 py-2 text-xs shadow-none"
            />
          ) : null}
          {positionRows.length === 0 ? (
            <EmptyState
              title={text.noPositionsTitle}
              description={text.noPositionsDescription}
              className="border-none bg-transparent px-4 py-8 shadow-none"
            />
          ) : filteredPositionRows.length === 0 ? (
            <p className="py-6 text-center text-xs text-secondary">{text.noFilteredPositions}</p>
          ) : (
            <div className="overflow-x-auto">
              <table className="min-w-[1180px] w-full text-sm">
                <thead className="text-xs text-secondary border-b border-white/10">
                  <tr>
                    <th className="w-8 py-2" aria-label={text.expandDetail} />
                    <th className="text-left py-2 pr-2">{text.code}</th>
                    <th className="text-left py-2 pr-2">{text.note}</th>
                    <th className="text-right py-2 pr-2">{text.avgCost}</th>
                    <th className="text-right py-2 pr-2">{text.lastPrice}</th>
                    <th className="text-right py-2 pr-2">{text.marketValue}</th>
                    <th className="text-right py-2 pr-3">{text.unrealizedPnl}</th>
                    <th className="text-right py-2 pr-3">{text.returnPct}</th>
                    <th className="text-right py-2 pr-2">{text.trendPattern}</th>
                    <th className="text-right py-2 pr-2">{text.streakUp}/{text.streakDown}</th>
                    <th className="text-right py-2 pr-2">{text.volumeRatio}</th>
                    <th className="text-right py-2 pr-3">{text.distToStop}</th>
                    <th className="min-w-[9rem] text-right py-2 pr-3">{t('decisionSignals.portfolioColumn')}</th>
                    <th className="w-28 text-right py-2">{text.action}</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredPositionRows.map((row) => {
                    const rowKey = `${row.accountId}-${row.symbol}-${row.market}`;
                    const analyzing = positionAnalysisLoadingKey === rowKey;
                    const signal = signalByPositionKey.get(rowKey);
                    const indicator = indicatorMap.get(row.symbol);
                    const isCb = row.category === 'convertible_bond';
                    const expanded = expandedRowKeys.has(rowKey);
                    const stopDistancePct =
                      row.stopLossPrice != null && row.stopLossPrice > 0 && hasPositionPrice(row)
                        ? (row.lastPrice / row.stopLossPrice - 1) * 100
                        : null;
                    return (
                    <Fragment key={rowKey}>
                    <tr className="border-b border-white/5">
                      <td className="py-2 text-center">
                        <button
                          type="button"
                          className="text-secondary hover:text-foreground"
                          aria-label={text.expandDetail}
                          onClick={() => togglePositionRow(rowKey)}
                        >
                          {expanded ? <ChevronDown className="h-4 w-4" /> : <ChevronRight className="h-4 w-4" />}
                        </button>
                      </td>
                      <td className="py-2 pr-2 font-mono text-foreground">
                        {row.symbolName ? `${row.symbolName}（${row.symbol}）` : row.symbol}
                      </td>
                      <td className="py-2 pr-2 max-w-[10rem] truncate text-secondary" title={row.note || undefined}>
                        {row.note || '--'}
                      </td>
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
                            ? row.unrealizedPnlBase >= 0
                              ? 'text-success'
                              : 'text-danger'
                            : 'text-secondary'
                        }`}
                      >
                        {formatPositionMoney(row.unrealizedPnlBase, row)}
                      </td>
                      <td
                        className={`py-2 pr-3 text-right ${
                          hasPositionPrice(row) && row.unrealizedPnlPct !== null && row.unrealizedPnlPct !== undefined
                            ? row.unrealizedPnlPct >= 0
                              ? 'text-success'
                              : 'text-danger'
                            : 'text-secondary'
                        }`}
                      >
                        {formatSignedPct(row.unrealizedPnlPct)}
                      </td>
                      <td className="py-2 pr-2 text-right whitespace-nowrap">
                        {isCb ? (
                          indicator?.cb?.premiumRate != null ? (
                            <span className="text-secondary" title={text.cbPremium}>
                              {formatSignedPct(indicator.cb.premiumRate)}
                            </span>
                          ) : (
                            '--'
                          )
                        ) : !indicator || !indicator.trendPattern || indicator.trendPattern === 'unknown' ? (
                          <span className="text-secondary">{text.trendUnknown}</span>
                        ) : indicator.trendPattern === 'bull' ? (
                          <span className="text-success">{text.trendBull}</span>
                        ) : indicator.trendPattern === 'bear' ? (
                          <span className="text-danger">{text.trendBear}</span>
                        ) : (
                          <span className="text-secondary">{text.trendMixed}</span>
                        )}
                      </td>
                      <td className="py-2 pr-2 text-right whitespace-nowrap">
                        {indicator?.streakDays == null ? (
                          '--'
                        ) : (
                          <span
                            className={
                              indicator.streakDays > 0
                                ? 'text-success'
                                : indicator.streakDays < 0
                                  ? 'text-danger'
                                  : 'text-secondary'
                            }
                          >
                            {indicator.streakDays > 0
                              ? `↑${indicator.streakDays}`
                              : indicator.streakDays < 0
                                ? `↓${Math.abs(indicator.streakDays)}`
                                : '0'}
                          </span>
                        )}
                      </td>
                      <td className="py-2 pr-2 text-right whitespace-nowrap" title={indicator?.cb?.forceRedeemCountdown || undefined}>
                        {isCb ? (
                          indicator?.cb?.daysToMaturity != null && indicator.cb.daysToMaturity <= 90 ? (
                            <span className="text-warning font-medium">
                              {indicator.cb.daysToMaturity}{text.daysToMaturityShort}
                            </span>
                          ) : (
                            '--'
                          )
                        ) : indicator?.volumeRatio != null ? (
                          indicator.volumeRatio.toFixed(2)
                        ) : (
                          '--'
                        )}
                      </td>
                      <td className="py-2 pr-3 text-right whitespace-nowrap">
                        {stopDistancePct == null ? (
                          <span className="text-secondary" title={text.noStopLoss}>--</span>
                        ) : (
                          <span className={stopDistancePct <= 5 ? 'text-danger font-medium' : 'text-secondary'}>
                            {formatSignedPct(stopDistancePct)}
                          </span>
                        )}
                      </td>
                      <td className="py-2 pr-3 text-right align-top">
                        <PortfolioSignalSummary item={signal} loading={portfolioSignalsLoading} />
                      </td>
                      <td className="py-2 text-right whitespace-nowrap">
                        <button
                          type="button"
                          onClick={() => void handleAnalyzePosition(row)}
                          disabled={analyzing}
                          className="btn-secondary px-2 py-1 text-xs disabled:cursor-wait disabled:opacity-60"
                        >
                          {analyzing ? text.submitting : text.analyze}
                        </button>
                        <button
                          type="button"
                          onClick={() => handleEditMeta(row)}
                          className="btn-secondary ml-1 px-2 py-1 text-xs"
                        >
                          {text.edit}
                        </button>
                      </td>
                    </tr>
                    {expanded ? (
                      <tr className="border-b border-white/5 bg-black/10">
                        <td colSpan={14} className="px-4 py-3">
                          {renderPositionDetail(row, indicator)}
                        </td>
                      </tr>
                    ) : null}
                    </Fragment>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </Card>
      </section>

      <section className="grid grid-cols-1 xl:grid-cols-3 gap-3">
        <Card padding="md">
          <h2 className="text-sm font-semibold text-foreground mb-3">{text.sectorConcentration}</h2>
          {industryPieData.length > 0 ? (
            <div className="h-64">
              <ResponsiveContainer width="100%" height="100%">
                <PieChart>
                  <Pie data={industryPieData} dataKey="value" nameKey="name" cx="50%" cy="50%" outerRadius={70} label={renderPiePercentLabel} labelLine={false}>
                    {industryPieData.map((entry, index) => (
                      <Cell key={`cell-${entry.name}`} fill={PIE_COLORS[index % PIE_COLORS.length]} />
                    ))}
                  </Pie>
                  <Tooltip formatter={makePieTooltipFormatter(industryPieData)} />
                  <Legend wrapperStyle={{ fontSize: 11 }} />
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
            <div>{text.industryScopeNote}</div>
            <div>{text.sectorAlert}: {risk?.sectorConcentration?.alert ? text.yes : text.no}</div>
            <div>{text.topWeight}: {formatPct(risk?.sectorConcentration?.topWeightPct ?? risk?.concentration?.topWeightPct)}</div>
          </div>
        </Card>

        <Card padding="md">
          <h2 className="text-sm font-semibold text-foreground mb-3">{text.categoryPieTitle}</h2>
          {categoryPieData.length > 0 ? (
            <div className="h-64">
              <ResponsiveContainer width="100%" height="100%">
                <PieChart>
                  <Pie data={categoryPieData} dataKey="value" nameKey="name" cx="50%" cy="50%" outerRadius={70} label={renderPiePercentLabel} labelLine={false}>
                    {categoryPieData.map((entry, index) => (
                      <Cell key={`cell-${entry.name}`} fill={PIE_COLORS[index % PIE_COLORS.length]} />
                    ))}
                  </Pie>
                  <Tooltip formatter={makePieTooltipFormatter(categoryPieData)} />
                  <Legend wrapperStyle={{ fontSize: 11 }} />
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
        </Card>

        <Card padding="md">
          <h2 className="text-sm font-semibold text-foreground mb-3">{text.buyLogicPieTitle}</h2>
          {buyLogicPieData.length > 0 ? (
            <div className="h-64">
              <ResponsiveContainer width="100%" height="100%">
                <PieChart>
                  <Pie data={buyLogicPieData} dataKey="value" nameKey="name" cx="50%" cy="50%" outerRadius={70} label={renderPiePercentLabel} labelLine={false}>
                    {buyLogicPieData.map((entry, index) => (
                      <Cell key={`cell-${entry.name}`} fill={PIE_COLORS[index % PIE_COLORS.length]} />
                    ))}
                  </Pie>
                  <Tooltip formatter={makePieTooltipFormatter(buyLogicPieData)} />
                  <Legend wrapperStyle={{ fontSize: 11 }} />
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
            <div>{text.maxDrawdown}: {formatPct(risk?.drawdown?.maxDrawdownPct)}</div>
            <div>{text.currentDrawdown}: {formatPct(risk?.drawdown?.currentDrawdownPct)}</div>
            <div>{text.alert}: {risk?.drawdown?.alert ? text.yes : text.no}</div>
          </div>
        </Card>
        <Card padding="md">
          <h3 className="text-sm font-semibold text-foreground mb-2">{text.stopLossWarning}</h3>
          <div className="text-xs text-secondary space-y-1">
            <div>{text.triggeredCount}: {risk?.stopLoss?.triggeredCount ?? 0}</div>
            <div>{text.nearCount}: {risk?.stopLoss?.nearCount ?? 0}</div>
            <div>{text.alert}: {risk?.stopLoss?.nearAlert ? text.yes : text.no}</div>
          </div>
        </Card>
        <Card padding="md">
          <h3 className="text-sm font-semibold text-foreground mb-2">{text.scope}</h3>
          <div className="text-xs text-secondary space-y-1">
            <div>{text.accountCount}: {snapshot?.accountCount ?? 0}</div>
            <div>{text.currency}: {snapshot?.currency || 'CNY'}</div>
            <div>{text.costMethodShort}: {(snapshot?.costMethod || costMethod).toUpperCase()}</div>
          </div>
        </Card>
        <Card padding="md">
          <h3 className="text-sm font-semibold text-foreground mb-2">{text.aiRiskSignals}</h3>
          <div className="text-xs text-secondary space-y-1">
            {risk?.decisionSignalRisk?.available === false ? (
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
              onChange={(e) => setTradeForm((prev) => ({ ...prev, symbol: e.target.value }))} required />
            <div className="grid grid-cols-2 gap-2">
              <input className={PORTFOLIO_INPUT_CLASS} type="date" value={tradeForm.tradeDate}
                onChange={(e) => setTradeForm((prev) => ({ ...prev, tradeDate: e.target.value }))} required />
              <select className={PORTFOLIO_SELECT_CLASS} value={tradeForm.side}
                onChange={(e) => setTradeForm((prev) => ({ ...prev, side: e.target.value as PortfolioSide }))}>
                <option value="buy">买入</option>
                <option value="sell">卖出</option>
              </select>
            </div>
            <div className="grid grid-cols-2 gap-2">
              <input className={PORTFOLIO_INPUT_CLASS} type="number" min="0" step="0.0001" placeholder="数量（必填）" value={tradeForm.quantity}
                onChange={(e) => setTradeForm((prev) => ({ ...prev, quantity: e.target.value }))} required />
              <input className={PORTFOLIO_INPUT_CLASS} type="number" min="0" step="0.0001" placeholder="成交价（必填）" value={tradeForm.price}
                onChange={(e) => setTradeForm((prev) => ({ ...prev, price: e.target.value }))} required />
            </div>
            <div className="grid grid-cols-2 gap-2">
              <input className={PORTFOLIO_INPUT_CLASS} type="number" min="0" step="0.0001" placeholder="手续费（可选）" value={tradeForm.fee}
                onChange={(e) => setTradeForm((prev) => ({ ...prev, fee: e.target.value }))} />
              <input className={PORTFOLIO_INPUT_CLASS} type="number" min="0" step="0.0001" placeholder="税费（可选）" value={tradeForm.tax}
                onChange={(e) => setTradeForm((prev) => ({ ...prev, tax: e.target.value }))} />
            </div>
            <p className="text-xs text-secondary">手续费和税费可留空，系统将按 0 处理。</p>
            <button type="submit" className="btn-secondary w-full" disabled={!writableAccountId}>提交交易</button>
          </form>
        </Card>

        <Card padding="md">
          <h3 className="text-sm font-semibold text-foreground mb-3">手工录入：资金流水</h3>
          <form className="space-y-2" onSubmit={handleCashSubmit}>
            <div className="grid grid-cols-2 gap-2">
              <input className={PORTFOLIO_INPUT_CLASS} type="date" value={cashForm.eventDate}
                onChange={(e) => setCashForm((prev) => ({ ...prev, eventDate: e.target.value }))} required />
              <select className={PORTFOLIO_SELECT_CLASS} value={cashForm.direction}
                onChange={(e) => setCashForm((prev) => ({ ...prev, direction: e.target.value as PortfolioCashDirection }))}>
                <option value="in">流入</option>
                <option value="out">流出</option>
              </select>
            </div>
            <input className={PORTFOLIO_INPUT_CLASS} type="number" min="0" step="0.0001" placeholder="金额"
              value={cashForm.amount} onChange={(e) => setCashForm((prev) => ({ ...prev, amount: e.target.value }))} required />
            <input className={PORTFOLIO_INPUT_CLASS} placeholder={`币种（可选，默认 ${writableAccount?.baseCurrency || '账户基准币'}）`} value={cashForm.currency}
              onChange={(e) => setCashForm((prev) => ({ ...prev, currency: e.target.value }))} />
            <button type="submit" className="btn-secondary w-full" disabled={!writableAccountId}>提交资金流水</button>
          </form>
        </Card>

        <Card padding="md">
          <h3 className="text-sm font-semibold text-foreground mb-3">手工录入：公司行为</h3>
          <form className="space-y-2" onSubmit={handleCorporateSubmit}>
            <input className={PORTFOLIO_INPUT_CLASS} placeholder="股票代码" value={corpForm.symbol}
              onChange={(e) => setCorpForm((prev) => ({ ...prev, symbol: e.target.value }))} required />
            <div className="grid grid-cols-2 gap-2">
              <input className={PORTFOLIO_INPUT_CLASS} type="date" value={corpForm.effectiveDate}
                onChange={(e) => setCorpForm((prev) => ({ ...prev, effectiveDate: e.target.value }))} required />
              <select className={PORTFOLIO_SELECT_CLASS} value={corpForm.actionType}
                onChange={(e) => setCorpForm((prev) => ({ ...prev, actionType: e.target.value as PortfolioCorporateActionType }))}>
                <option value="cash_dividend">现金分红</option>
                <option value="split_adjustment">拆并股调整</option>
              </select>
            </div>
            {corpForm.actionType === 'cash_dividend' ? (
              <input className={PORTFOLIO_INPUT_CLASS} type="number" min="0" step="0.000001" placeholder="每股分红"
                value={corpForm.cashDividendPerShare}
                onChange={(e) => setCorpForm((prev) => ({ ...prev, cashDividendPerShare: e.target.value, splitRatio: '' }))} required />
            ) : (
              <input className={PORTFOLIO_INPUT_CLASS} type="number" min="0" step="0.000001" placeholder="拆并股比例"
                value={corpForm.splitRatio}
                onChange={(e) => setCorpForm((prev) => ({ ...prev, splitRatio: e.target.value, cashDividendPerShare: '' }))} required />
            )}
            <button type="submit" className="btn-secondary w-full" disabled={!writableAccountId}>提交企业行为</button>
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
            {csvCommitResult ? (
              <InlineAlert
                variant={getCsvCommitVariant(csvCommitResult, csvDryRun)}
                title={csvDryRun ? 'CSV 预演结果' : 'CSV 提交结果'}
                message={`${csvDryRun ? '预演检查' : '实际写入'}：写入 ${csvCommitResult.insertedCount} 条，重复 ${csvCommitResult.duplicateCount} 条，失败 ${csvCommitResult.failedCount} 条。`}
                className="rounded-lg px-3 py-2 text-xs shadow-none"
              />
            ) : null}
          </div>
        </Card>

        <Card padding="md">
          <h3 className="text-sm font-semibold text-foreground mb-3">QMT 持仓同步</h3>
          <div className="space-y-2">
            <p className="text-[11px] leading-relaxed text-secondary">
              数据来自 QMT 每日收盘上报的持仓快照（实盘-持仓页），按快照差额生成交易事件；仅手动点击时同步，不影响 QMT 上报链路。
            </p>
            <select
              aria-label="QMT 同步目标账户"
              className={PORTFOLIO_SELECT_CLASS}
              value={qmtSyncTarget === 'auto' ? 'auto' : String(qmtSyncTarget)}
              onChange={(e) => setQmtSyncTarget(e.target.value === 'auto' ? 'auto' : Number(e.target.value))}
            >
              <option value="auto">自动（按 QMT 资金账号匹配/新建账户）</option>
              {accounts.map((item) => (
                <option key={item.id} value={String(item.id)}>{item.name}</option>
              ))}
            </select>
            <div className="flex gap-2">
              <button type="button" className="btn-secondary flex-1" disabled={qmtSyncLoading !== null} onClick={() => void handleQmtSync(true)}>
                {qmtSyncLoading === 'dry' ? '预演中...' : '预演同步'}
              </button>
              <button type="button" className="btn-secondary flex-1" disabled={qmtSyncLoading !== null} onClick={() => void handleQmtSync(false)}>
                {qmtSyncLoading === 'run' ? '同步中...' : '执行同步'}
              </button>
            </div>
            {qmtSyncResult ? (
              <InlineAlert
                variant={qmtSyncResult.accounts.some((item) => item.failedCount > 0 || item.error) ? 'warning' : 'success'}
                title={qmtSyncResult.dryRun ? 'QMT 同步预演结果' : 'QMT 同步结果'}
                message={
                  qmtSyncResult.accounts.length === 0
                    ? '没有可同步的 QMT 持仓（QMT 尚未上报数据，或已清仓且无同步基线）。'
                    : qmtSyncResult.accounts.map((item) => {
                        const target = item.accountName
                          ? `${item.qmtAccount} → ${item.accountName}${item.accountCreated ? '（新建）' : ''}`
                          : item.qmtAccount;
                        const counts = `${qmtSyncResult.dryRun ? '将写入' : '写入'} ${item.insertedCount} 条，重复 ${item.duplicateCount} 条，失败 ${item.failedCount} 条`;
                        const cash = item.cashEntries > 0 ? `，现金配平 ${item.cashEntries} 笔` : '';
                        return `${target}：${item.error ?? counts + cash}`;
                      }).join('；')
                }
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
              <button type="button" className="btn-secondary text-sm" onClick={() => void loadEvents()} disabled={eventLoading}>
                {eventLoading ? '加载中...' : '刷新流水'}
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
              </>
            ),
          },
          {
            key: 'trend',
            label: '趋势',
            children: (
              <PortfolioTrendTab accountId={queryAccountId} costMethod={costMethod} />
            ),
          },
          {
            key: 'weekly-review',
            label: '周复盘',
            children: <WeeklyReviewTab />,
          },
        ]}
      />
      {editingMetaRow ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm transition-all"
          onClick={() => {
            if (!metaSaving) {
              setEditingMetaRow(null);
            }
          }}
        >
          <div
            className="mx-4 w-full max-w-md rounded-xl border border-border/70 bg-elevated p-6 shadow-2xl animate-in fade-in zoom-in duration-200"
            onClick={(e) => e.stopPropagation()}
          >
            <h3 className="mb-1 text-lg font-medium text-foreground">{text.editMetaTitle}</h3>
            <p className="mb-4 text-xs text-secondary">
              {editingMetaRow.accountName} ·{' '}
              {editingMetaRow.symbolName
                ? `${editingMetaRow.symbolName}（${editingMetaRow.symbol}）`
                : editingMetaRow.symbol}
            </p>
            <div className="space-y-3">
              <label className="block text-xs text-secondary">
                {text.industry}
                <input
                  className={`${PORTFOLIO_INPUT_CLASS} mt-1`}
                  value={metaForm.industry}
                  onChange={(e) => setMetaForm((form) => ({ ...form, industry: e.target.value }))}
                  maxLength={64}
                />
              </label>
              <label className="block text-xs text-secondary">
                {text.category}
                <select
                  className={`${PORTFOLIO_SELECT_CLASS} mt-1`}
                  value={metaForm.category}
                  onChange={(e) => setMetaForm((form) => ({ ...form, category: e.target.value }))}
                >
                  {categoryOptions.map((value) => (
                    <option key={value} value={value}>
                      {categoryLabels[value]}
                    </option>
                  ))}
                </select>
              </label>
              <label className="block text-xs text-secondary">
                {text.buyLogic}
                <select
                  className={`${PORTFOLIO_SELECT_CLASS} mt-1`}
                  value={metaForm.buyLogic}
                  onChange={(e) => setMetaForm((form) => ({ ...form, buyLogic: e.target.value }))}
                >
                  {buyLogicOptions.map((value) => (
                    <option key={value} value={value}>
                      {buyLogicLabels[value]}
                    </option>
                  ))}
                </select>
              </label>
              <label className="block text-xs text-secondary">
                {text.buyLogicText}
                <textarea
                  className="input-surface input-focus-glow mt-1 w-full resize-y rounded-xl border bg-transparent px-4 py-2.5 text-sm transition-all focus:outline-none disabled:cursor-not-allowed disabled:opacity-60"
                  rows={3}
                  value={metaForm.buyLogicText}
                  onChange={(e) => setMetaForm((form) => ({ ...form, buyLogicText: e.target.value }))}
                  maxLength={500}
                  placeholder={text.buyLogicTextPlaceholder}
                />
              </label>
              <label className="block text-xs text-secondary">
                {text.stopLossPrice}
                <input
                  className={`${PORTFOLIO_INPUT_CLASS} mt-1`}
                  value={metaForm.stopLossPrice}
                  onChange={(e) => setMetaForm((form) => ({ ...form, stopLossPrice: e.target.value }))}
                  inputMode="decimal"
                  placeholder={text.stopLossPlaceholder}
                />
              </label>
              <label className="block text-xs text-secondary">
                {text.note}
                <input
                  className={`${PORTFOLIO_INPUT_CLASS} mt-1`}
                  value={metaForm.note}
                  onChange={(e) => setMetaForm((form) => ({ ...form, note: e.target.value }))}
                  maxLength={255}
                />
              </label>
            </div>
            <div className="mt-5 flex justify-end gap-2">
              <button
                type="button"
                className="btn-secondary px-3 py-1.5 text-sm"
                onClick={() => setEditingMetaRow(null)}
                disabled={metaSaving}
              >
                {text.cancel}
              </button>
              <button
                type="button"
                className="btn-primary px-3 py-1.5 text-sm disabled:cursor-wait disabled:opacity-60"
                onClick={() => void handleSaveMeta()}
                disabled={metaSaving}
              >
                {metaSaving ? text.submitting : text.save}
              </button>
            </div>
          </div>
        </div>
      ) : null}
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
        isOpen={Boolean(pendingAccountDelete) && !accountDeleteArmed}
        title={text.deleteAccountTitle}
        message={
          pendingAccountDelete
            ? formatUiText(text.deleteAccountMessage, {
                name: pendingAccountDelete.accountName,
                id: pendingAccountDelete.accountId,
              })
            : ''
        }
        confirmText={text.deleteAccountConfirm}
        isDanger
        onConfirm={() => setAccountDeleteArmed(true)}
        onCancel={() => {
          if (!accountDeleteLoading) {
            setPendingAccountDelete(null);
          }
        }}
      />
      <ConfirmDialog
        isOpen={Boolean(pendingAccountDelete) && accountDeleteArmed}
        title={text.deleteAccountFinalTitle}
        message={
          pendingAccountDelete
            ? formatUiText(text.deleteAccountFinalMessage, {
                name: pendingAccountDelete.accountName,
                id: pendingAccountDelete.accountId,
              })
            : ''
        }
        confirmText={accountDeleteLoading ? text.deletingAccount : text.deleteAccountFinalConfirm}
        isDanger
        onConfirm={() => void handleConfirmAccountDelete()}
        onCancel={() => {
          if (!accountDeleteLoading) {
            setPendingAccountDelete(null);
            setAccountDeleteArmed(false);
          }
        }}
      />
    </div>
  );
};

export default PortfolioPage;
