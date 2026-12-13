import type React from 'react';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { History, X } from 'lucide-react';
import { historyApi } from '../../api/history';
import { Badge } from '../common';
import { DashboardStateBlock } from '../dashboard';
import { useUiLanguage } from '../../contexts/UiLanguageContext';
import type { DailyHistoryItem } from '../../types/analysis';
import { getSentimentColor } from '../../types/analysis';
import {
  buildDecisionActionLabelMap,
  getDecisionActionLabel,
  getDecisionActionTone,
} from '../../utils/decisionAction';
import { truncateStockName } from '../../utils/stockName';

/** 各日期列表上次滚动到的位置（issue #1661 OR-COR-278fd558）。 */
interface DailyHistoryScrollMemory {
  current: Record<string, number>;
}

interface DailyHistoryPanelProps {
  selectedRecordId?: number | null;
  onSelectRecord: (recordId: number) => void;
  /**
   * 受控日期（issue #1661 OR-COR-278fd558）：首页历史抽屉在手机上随行点击关闭
   * 卸载，日期状态必须寄存在不卸载的父级（HomePage），重开抽屉才不回跳今天。
   * 空串 = 未选日期（issue #2789 默认态：全量历史倒序）。
   * 缺省时退回组件内部状态（独立使用/测试）。
   */
  dateKey?: string;
  onDateKeyChange?: (dateKey: string) => void;
  /**
   * 滚动位置存储（issue #1661 OR-COR-278fd558）：与日期同理，抽屉卸载会连带丢掉
   * 列表的滚动位置，须寄存在不卸载的父级（HomePage），重开抽屉才能回到原位置。
   * 隐藏的桌面实例与抽屉实例共享同一份。缺省时退回组件内部存储（独立使用/测试）。
   */
  scrollMemory?: DailyHistoryScrollMemory;
  /**
   * 最近一份大盘复盘入口（OR-COM-91cc3feb）：旧个股栏把 MARKET 行注入历史区，
   * 换成按日列表后由 HomePage 传入最新复盘，保住「重开已保存复盘」的入口。
   */
  marketReviewEntry?: { id: number; name: string; createdAt?: string } | null;
  className?: string;
}

/** 单页条数：面板自动翻页取满 total（OR-COR-899887df），仅超长日才发后续请求 */
const DAILY_PAGE_SIZE = 100;
/** 单日视图自动翻页上限，超出后由用户继续加载 */
const DAILY_MAX_PAGES = 50;
/**
 * 自动翻页重取上限（OR-COR-e9d99614）：后端每次请求重新排序并按偏移量切页，翻页
 * 期间有新报告写入/删除时页边界会移动（后一页重复前一页末尾的行、新报告无入口）。
 * 检测到边界移动即从第 1 页重取；持续写入时收尾于按记录去重后的结果。
 */
const DAILY_MAX_RESYNC_ATTEMPTS = 2;

// SQLite 删除最大 ID 后可能复用它。复查完整的轻量行，连同股票、时间和建议一起比较。
const dailyFirstPageToken = (items: DailyHistoryItem[]): string => JSON.stringify(items);

/**
 * 断点续拉进度（OR-COR-368b42cb）：分页/复查中途失败时保留已取记录与失败位置，
 * 重试只补失败的那一步（复查失败只重发复查；页失败从失败页续拉），不整批重来。
 */
interface DailyHistoryLoadProgress {
  collectedById: Map<number, DailyHistoryItem>;
  snapshotTotal: number | null;
  firstPageToken: string | null;
  nextPage: number;
  stage: 'pages' | 'recheck';
  // 重取超时后仍需恢复到用户原先请求的页。
  resyncThrough?: number;
}

// 与日期键互斥，抽屉卸载后可恢复已加载的历史范围和滚动位置。
const ARCHIVE_PAGE_KEY = 'archive-pages';
const newHistoryProgress = (): DailyHistoryLoadProgress => ({
  collectedById: new Map(),
  snapshotTotal: null,
  firstPageToken: null,
  nextPage: 1,
  stage: 'pages',
});

/**
 * 首页历史区「日期回看」面板（issue #1661，G1a 方案一）。
 * 日期口径 = 北京时间（Asia/Shanghai）的分析生成日期；同股同日多份取最新一份
 * （analysis_count 标注份数，逐份下钻留待下期）；列表按日期 key 重挂载 +
 * AbortController 守卫竞态；只读，无删除/写操作入口。
 */
const DailyHistoryPanel: React.FC<DailyHistoryPanelProps> = ({
  selectedRecordId = null,
  onSelectRecord,
  dateKey: controlledDateKey,
  onDateKeyChange,
  scrollMemory: controlledScrollMemory,
  marketReviewEntry = null,
  className = '',
}) => {
  const { t } = useUiLanguage();
  // issue #2789：默认不按日期筛选（空串 = 全量历史倒序），日期变为可选过滤器
  const [internalDateKey, setInternalDateKey] = useState('');
  const dateKey = controlledDateKey ?? internalDateKey;
  const internalScrollMemory = useRef<Record<string, number>>({});
  const scrollMemory = controlledScrollMemory ?? internalScrollMemory;

  const changeDate = (nextDateKey: string) => {
    setInternalDateKey(nextDateKey);
    onDateKeyChange?.(nextDateKey);
  };

  return (
    <div data-testid="daily-history-panel" className={`flex min-h-0 flex-col gap-2 ${className}`}>
      <div className="flex items-center justify-between gap-2">
        <label className="flex min-w-0 items-center gap-1.5 text-xs font-medium text-secondary-text">
          <History className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
          {t('historyDaily.dateLabel')}
        </label>
        <div className="flex items-center gap-1">
          <input
            type="date"
            data-testid="daily-history-date-input"
            value={dateKey}
            onChange={(event) => {
              // 空值（浏览器日期控件清除）同样回到全量视图
              changeDate(event.target.value);
            }}
            aria-label={t('historyDaily.dateLabel')}
            className="h-8 rounded-lg border border-subtle bg-base/40 px-2 text-xs text-foreground focus:border-primary/50 focus:outline-none"
          />
          {dateKey ? (
            <button
              type="button"
              data-testid="daily-history-date-clear"
              onClick={() => changeDate('')}
              aria-label={t('historyDaily.clearDate')}
              title={t('historyDaily.clearDate')}
              className="h-8 shrink-0 cursor-pointer rounded-lg border border-subtle bg-base/40 px-2 text-xs text-muted-text transition-colors hover:text-foreground focus:border-primary/50 focus:outline-none"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          ) : null}
        </div>
      </div>
      <p className="text-[10px] leading-snug text-muted-text">{t('historyDaily.tzHint')}</p>
      {marketReviewEntry ? (
        <button
          type="button"
          data-testid={`daily-history-market-entry-${marketReviewEntry.id}`}
          aria-pressed={selectedRecordId === marketReviewEntry.id}
          className={`home-subpanel flex min-w-0 w-full cursor-pointer items-center gap-2 px-3 py-2 text-left transition-colors ${
            selectedRecordId === marketReviewEntry.id ? 'home-subpanel-selected' : ''
          }`}
          onClick={() => onSelectRecord(marketReviewEntry.id)}
        >
          <span className="min-w-0 flex-1 truncate text-sm font-semibold text-foreground">
            {marketReviewEntry.name}
          </span>
          {marketReviewEntry.createdAt ? (
            <span className="shrink-0 font-mono text-[11px] text-muted-text">
              {marketReviewEntry.createdAt.slice(0, 10)}
            </span>
          ) : null}
        </button>
      ) : null}
      <DailyHistoryList
        // 按日期 key 重挂载：状态初始化即重置，旧日期的迟到响应落在新挂载之外，天然隔离
        key={dateKey}
        dateKey={dateKey}
        selectedRecordId={selectedRecordId}
        onSelectRecord={onSelectRecord}
        scrollMemory={scrollMemory}
        className="flex-1"
      />
    </div>
  );
};

const DailyHistoryList: React.FC<{
  dateKey: string;
  selectedRecordId?: number | null;
  onSelectRecord: (recordId: number) => void;
  scrollMemory: DailyHistoryScrollMemory;
  className?: string;
}> = ({ dateKey, selectedRecordId = null, onSelectRecord, scrollMemory, className = '' }) => {
  const { t } = useUiLanguage();
  const [items, setItems] = useState<DailyHistoryItem[]>([]);
  const [knownTotal, setKnownTotal] = useState(0);
  const [isLoading, setIsLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [snapshotStale, setSnapshotStale] = useState(false);
  const [isLoadingMore, setIsLoadingMore] = useState(false);
  const total = items.length;
  const partialError = loadFailed && total > 0;
  const truncated = total < knownTotal && !partialError;
  const hasVisibleRows = useRef(false);
  const abortRef = useRef<AbortController | null>(null);
  const progressRef = useRef<DailyHistoryLoadProgress | null>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const didRestoreScrollRef = useRef(false);
  const didScrollToSelectedRef = useRef(false);

  // 全量视图首次只加载一页，恢复抽屉时才取回已浏览的页。选定日期沿用当日自动翻页。
  const load = useCallback(async () => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const { signal } = controller;
    const fetchPage = (page: number) =>
      historyApi.getDaily(dateKey || null, { signal, page, limit: DAILY_PAGE_SIZE });
    let progress = progressRef.current ?? newHistoryProgress();
    const pageLimit = Math.max(progress.nextPage, progress.resyncThrough ?? 1, dateKey
      ? DAILY_MAX_PAGES
      : scrollMemory.current[ARCHIVE_PAGE_KEY] ?? 1);
    let publish = true;
    try {
      for (let attempt = 0; attempt < DAILY_MAX_RESYNC_ATTEMPTS; attempt += 1) {
        const { collectedById } = progress;
        let moved = false;
        while (progress.stage === 'pages') {
          const page = await fetchPage(progress.nextPage);
          if (signal.aborted) return;
          if (progress.snapshotTotal === null) {
            progress.snapshotTotal = page.total;
            progress.firstPageToken = dailyFirstPageToken(page.items);
          } else if (page.total !== progress.snapshotTotal) {
            moved = true;
            break;
          }
          const previousSize = collectedById.size;
          for (const item of page.items) collectedById.set(item.id, item);
          if (collectedById.size !== previousSize + page.items.length ||
              (page.items.length === 0 && collectedById.size < page.total)) {
            moved = true;
            break;
          }
          if (collectedById.size >= page.total || progress.nextPage >= pageLimit) {
            progress.stage = 'recheck';
            break;
          }
          progress.nextPage += 1;
        }
        // 翻页期间可能删一份又新增一份，单看 total 无法发现首页已移动。
        if (!moved && progress.nextPage > 1) {
          const check = await fetchPage(1);
          if (signal.aborted) return;
          moved = check.total !== progress.snapshotTotal ||
            dailyFirstPageToken(check.items) !== progress.firstPageToken;
        }
        if (!moved) {
          setSnapshotStale(false);
          if (!dateKey) scrollMemory.current[ARCHIVE_PAGE_KEY] = progress.nextPage;
          progressRef.current = collectedById.size < (progress.snapshotTotal ?? 0)
            ? { ...progress, resyncThrough: undefined, nextPage: progress.nextPage + 1, stage: 'pages' }
            : null;
          return;
        }
        // 旧 ID 可能已指向其他股票，保留可见行，但仅在新快照通过校验后恢复下钻。
        setSnapshotStale(true);
        if (attempt + 1 < DAILY_MAX_RESYNC_ATTEMPTS) {
          progress = { ...newHistoryProgress(), resyncThrough: pageLimit };
        }
      }
      // 连续写入时停止自动重取，显示已去重记录，允许用户重新同步。
      progressRef.current = { ...newHistoryProgress(), resyncThrough: pageLimit };
      publish = !hasVisibleRows.current;
      setLoadFailed(true);
    } catch {
      if (signal.aborted) return;
      // 保留失败步骤，复查超时只重试复查，分页超时从失败页继续。
      progressRef.current = progress;
      // 重取是一份新快照，完整校验前保留上次已展示的记录及计数。
      publish = !progress.resyncThrough || !hasVisibleRows.current;
      setLoadFailed(true);
    } finally {
      if (!signal.aborted) {
        if (publish) {
          hasVisibleRows.current = progress.collectedById.size > 0;
          setItems(Array.from(progress.collectedById.values()));
          setKnownTotal(progress.snapshotTotal ?? 0);
        }
        setIsLoading(false);
        setIsLoadingMore(false);
      }
    }
  }, [dateKey, scrollMemory]);

  useEffect(() => {
    void load();
    return () => abortRef.current?.abort();
  }, [load]);

  const handleRetry = () => {
    if (isLoadingMore) return;
    setLoadFailed(false);
    if (total === 0) setIsLoading(true);
    else setIsLoadingMore(true);
    void load();
  };

  // 重开抽屉/换日期重挂载后，回到该日期上次滚动到的位置（OR-COR-278fd558）。手机上
  // 点行会关闭并卸载抽屉，位置由不卸载的父级存储；绘制前恢复，避免先闪一下顶部。
  useLayoutEffect(() => {
    if (didRestoreScrollRef.current || items.length === 0) {
      return;
    }
    const container = listRef.current;
    if (!container) {
      return;
    }
    didRestoreScrollRef.current = true;
    const rememberedScrollTop = scrollMemory.current[dateKey];
    if (rememberedScrollTop !== undefined) {
      container.scrollTop = rememberedScrollTop;
    }
  }, [items, dateKey, scrollMemory]);

  // 让当前报告所在行可见（OR-COR-278fd558 的滚动定位部分）。行查找限定在本列表容器
  // 内：手机上隐藏的桌面实例与新挂载的抽屉实例在 DOM 中并存且桌面在前，全局
  // document.querySelector 会先命中桌面那份，抽屉自己的选中行反而没有滚动。
  // block: 'nearest'——行已在恢复的位置里可见时不改动滚动位置。
  useEffect(() => {
    if (didScrollToSelectedRef.current || selectedRecordId == null || items.length === 0) {
      return;
    }
    const container = listRef.current;
    if (!container) {
      return;
    }
    const selectedRow = container.querySelector<HTMLElement>(
      `[data-testid="daily-history-row-${selectedRecordId}"]`,
    );
    if (selectedRow && typeof selectedRow.scrollIntoView === 'function') {
      didScrollToSelectedRef.current = true;
      selectedRow.scrollIntoView({ block: 'nearest' });
    }
  }, [items, selectedRecordId]);

  const actionLabels = useMemo(() => buildDecisionActionLabelMap(t), [t]);

  if (isLoading) {
    return <DashboardStateBlock loading compact title={t('common.loading')} className={className} />;
  }
  if (loadFailed && total === 0) {
    return (
      <div data-testid="daily-history-load-error" className={className}>
        <DashboardStateBlock
          compact
          title={t('historyDaily.loadErrorTitle')}
          description={t('historyDaily.loadErrorDescription')}
        />
        <button
          type="button"
          data-testid="daily-history-retry"
          onClick={handleRetry}
          className="mt-2 cursor-pointer rounded-lg border border-subtle bg-base/40 px-3 py-1.5 text-xs text-foreground transition-colors hover:border-primary/50 focus:border-primary/50 focus:outline-none"
        >
          {t('historyDaily.retry')}
        </button>
      </div>
    );
  }
  if (total === 0) {
    // issue #2789：空态区分「没有任何历史」与「所选日期无记录」
    return (
      <div data-testid="daily-history-empty" className={className}>
        <DashboardStateBlock
          compact
          title={dateKey ? t('historyDaily.emptyTitle') : t('historyDaily.emptyAllTitle')}
          description={
            dateKey ? t('historyDaily.emptyDescription') : t('historyDaily.emptyAllDescription')
          }
        />
      </div>
    );
  }

  return (
    <div
      ref={listRef}
      data-testid="daily-history-list"
      className={`min-h-0 space-y-1.5 overflow-y-auto ${className}`}
      onScroll={(event) => {
        scrollMemory.current[dateKey] = event.currentTarget.scrollTop;
      }}
    >
      <p className="text-[11px] text-muted-text" data-testid={truncated ? 'daily-history-truncated' : undefined}>
        {truncated
          ? t('historyDaily.truncatedHint', { total: knownTotal, shown: total })
          : t(dateKey ? 'common.itemsCount' : 'historyDaily.reportCount', { count: total })}
      </p>
      {snapshotStale ? (
        <p role="status" className="text-[11px] text-warning">{t('historyDaily.stale')}</p>
      ) : null}
      {items.map((item) => {
        const stockName = item.name || item.code;
        const score =
          typeof item.sentimentScore === 'number' && Number.isFinite(item.sentimentScore)
            ? item.sentimentScore
            : null;
        const color = score !== null ? getSentimentColor(score) : null;
        const operationLabel = getDecisionActionLabel(
          item.action,
          item.actionLabel,
          item.operationAdvice,
          t('history.sentiment'),
          actionLabels,
        );
        // OR-COR-6ce8b6d4：后端独立返回操作建议（action / actionLabel / operationAdvice），
        // 即使 sentimentScore 缺失也不能一并隐藏风险动作；仅在分数与建议均缺失时省略徽标。
        const explicitDecisionLabel =
          getDecisionActionLabel(
            item.action,
            item.actionLabel,
            item.operationAdvice,
            null,
            actionLabels,
          ) || item.operationAdvice?.trim() || null;
        const decisionTone = getDecisionActionTone(
          item.action,
          item.actionLabel,
          item.operationAdvice,
        );
        const isSelected = selectedRecordId === item.id;
        return (
          <button
            key={`${item.code}-${item.id}`}
            type="button"
            data-testid={`daily-history-row-${item.id}`}
            disabled={snapshotStale}
            aria-pressed={isSelected}
            aria-label={t('history.itemAria', { name: stockName, code: item.code })}
            className={`home-subpanel flex min-w-0 w-full cursor-pointer disabled:cursor-not-allowed disabled:opacity-60 items-center px-3 py-2 text-left transition-colors ${
              // 选中态用非分层专用类：Tailwind 分层工具类会被 .home-subpanel 的
              // 同属性非分层规则覆盖（OR-COR-3a68c9f3）
              isSelected ? 'home-subpanel-selected' : ''
            }`}
            onClick={() => onSelectRecord(item.id)}
          >
            <div className="min-w-0 flex-1">
              <div className="flex min-w-0 items-center gap-2">
                <span className="min-w-0 flex-1 truncate text-sm font-semibold text-foreground">
                  {truncateStockName(stockName)}
                </span>
                <Badge
                  variant="default"
                  size="sm"
                  className={`shrink-0 text-[10px] font-semibold leading-none shadow-none ${
                    item.isLatest
                      ? 'border-success/30 bg-success/10 text-success'
                      : 'border-warning/30 bg-warning/10 text-warning'
                  }`}
                >
                  {item.isLatest ? t('historyDaily.isLatest') : t('historyDaily.superseded')}
                </Badge>
                {color ? (
                  <Badge
                    variant="default"
                    size="sm"
                    className="shrink-0 shadow-none text-[11px] font-semibold leading-none"
                    style={{ color, borderColor: `${color}30`, backgroundColor: `${color}10` }}
                  >
                    {operationLabel} {score}
                  </Badge>
                ) : explicitDecisionLabel ? (
                  <Badge
                    variant={decisionTone}
                    size="sm"
                    className="max-w-[10rem] shrink-0 shadow-none text-[11px] font-semibold leading-none"
                    title={explicitDecisionLabel}
                  >
                    <span className="truncate">{explicitDecisionLabel}</span>
                  </Badge>
                ) : null}
              </div>
              <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[11px] text-muted-text">
                <span className="font-mono">{item.code}</span>
                {/*
                  次级信息（维护者 spec 1：分析时间、趋势放次级位置）：字段缺失自适应精简。
                */}
                {[
                  // 全量视图保留时分，区分同一只股票同一天的多份报告
                  item.createdAt ? (dateKey ? item.createdAt.slice(11, 16) : item.createdAt.slice(0, 16).replace('T', ' ')) : '',
                  item.trendPrediction || '',
                  item.analysisCount > 1 ? t('historyDaily.dayCount', { count: item.analysisCount }) : '',
                ]
                  .filter(Boolean)
                  .map((meta, metaIndex) => (
                    <span key={`${item.id}-${metaIndex}`} className="min-w-0 truncate">
                      {meta}
                    </span>
                  ))}
              </div>
            </div>
          </button>
        );
      })}
      {/* 部分失败（OR-COR-368b42cb）：已取记录保留展示，重试只补失败步骤 */}
      {partialError ? (
        <div data-testid="daily-history-partial-error" className="flex items-center justify-between gap-2">
          <p className="text-[11px] text-warning">{t('historyDaily.partialErrorHint')}</p>
          <button
            type="button"
            data-testid="daily-history-retry"
            onClick={handleRetry}
            className="shrink-0 cursor-pointer rounded-lg border border-subtle bg-base/40 px-2 py-1 text-[11px] text-foreground transition-colors hover:border-primary/50 focus:border-primary/50 focus:outline-none"
          >
            {t('historyDaily.retry')}
          </button>
        </div>
      ) : null}
      {truncated ? (
        <div className="flex justify-center py-1">
          <button
            type="button"
            data-testid="daily-history-load-more"
            onClick={handleRetry}
            disabled={isLoadingMore}
            className="shrink-0 cursor-pointer rounded-lg border border-subtle bg-base/40 px-2 py-1 text-[11px] text-foreground transition-colors hover:border-primary/50 focus:border-primary/50 focus:outline-none disabled:cursor-wait disabled:opacity-60"
          >
            {t('historyDaily.loadMore')}
          </button>
        </div>
      ) : null}
    </div>
  );
};

export default DailyHistoryPanel;
