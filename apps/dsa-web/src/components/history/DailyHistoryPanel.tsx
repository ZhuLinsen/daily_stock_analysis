import type React from 'react';
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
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
/** 防御上限：超过该页数视为异常响应，停止翻页避免死循环 */
const DAILY_MAX_PAGES = 50;
/**
 * 自动翻页重取上限（OR-COR-e9d99614）：后端每次请求重新排序并按偏移量切页，翻页
 * 期间有新报告写入/删除时页边界会移动（后一页重复前一页末尾的行、新报告无入口）。
 * 检测到边界移动即从第 1 页重取；持续写入时收尾于按记录去重后的结果。
 */
const DAILY_MAX_RESYNC_ATTEMPTS = 2;

/**
 * 第 1 页快照令牌（OR-COR-e9d99614 总数恒定的替换竞态）：按序拼接的记录 ID 串。
 * 翻页期间「删一条 + 新增一条」不改变 total，只有首页内容（ID 序列）能证明
 * 各页是否取自同一快照。
 */
const dailyFirstPageToken = (items: DailyHistoryItem[]): string =>
  items.map((item) => item.id).join(',');

/**
 * 断点续拉进度（OR-COR-368b42cb）：分页/复查中途失败时保留已取记录与失败位置，
 * 重试只补失败的那一步（复查失败只重发复查；页失败从失败页续拉），不整批重来。
 */
interface DailyHistoryLoadProgress {
  collectedById: Map<number, DailyHistoryItem>;
  snapshotTotal: number | null;
  firstPageToken: string | null;
  nextPage: number;
  attempts: number;
  stage: 'pages' | 'recheck';
}

/**
 * 首页历史区「日期回看」面板（issue #1661，G1a 方案一）。
 * 日期口径 = 北京时间（Asia/Shanghai）的分析生成日期；同股同日多份取最新一份
 * （analysis_count 标注份数，逐份下钻留待下期）；列表按日期 key 重挂载 +
 * 请求序号/AbortController 守卫竞态；只读，无删除/写操作入口。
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
  // 初始态即重置态（配合按日期 key 重挂载）
  const [items, setItems] = useState<DailyHistoryItem[]>([]);
  const [total, setTotal] = useState(0);
  const [knownTotal, setKnownTotal] = useState(0);
  const [isLoading, setIsLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  // OR-COR-368b42cb：已有记录后中途失败不清空列表，改为部分错误横幅 + 断点续拉
  const [partialError, setPartialError] = useState(false);
  // OR-COR-c5b18a4e：触达页上限时展示「共 N 条，仅显示最新 M 条」+ 加载更多入口
  const [truncated, setTruncated] = useState(false);
  const [isLoadingMore, setIsLoadingMore] = useState(false);
  const requestSeqRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const progressRef = useRef<DailyHistoryLoadProgress | null>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const didRestoreScrollRef = useRef(false);
  const didScrollToSelectedRef = useRef(false);

  // 可续拉的装载状态机（OR-COR-368b42cb）：分页或快照复查中途失败时保留已取记录并
  // 记录断点，重试只补失败的那一步；触达页上限（OR-COR-c5b18a4e）转为可感知截断态。
  const runLoad = async (
    progress: DailyHistoryLoadProgress,
    seq: number,
    signal: AbortSignal,
  ) => {
    const { collectedById } = progress;
    let { snapshotTotal, firstPageToken, nextPage, attempts, stage } = progress;
    const isStale = () => seq !== requestSeqRef.current;
    try {
      let boundaryMoved = false;
      if (stage === 'pages') {
        // 自动翻页取满当日全集（OR-COR-899887df/adc0d89a）：面板展示 total 只股票，
        // 就必须提供 total 个报告入口，不能停留在默认第一页
        while (true) {
          const response = await historyApi.getDaily(dateKey || null, {
            signal,
            page: nextPage,
            limit: DAILY_PAGE_SIZE,
          });
          if (isStale()) return;
          if (snapshotTotal === null) {
            snapshotTotal = response.total;
            firstPageToken = dailyFirstPageToken(response.items);
          } else if (response.total !== snapshotTotal) {
            boundaryMoved = true;
            break;
          }
          // 按记录去重：页边界移动时后一页会重复前一页末尾的行
          for (const item of response.items) {
            if (!collectedById.has(item.id)) {
              collectedById.set(item.id, item);
            }
          }
          if (
            response.items.length === 0 ||
            collectedById.size >= (snapshotTotal ?? 0) ||
            nextPage >= DAILY_MAX_PAGES
          ) {
            break;
          }
          nextPage += 1;
        }
      }

      const collected = Array.from(collectedById.values());
      // 截断态（OR-COR-c5b18a4e）：页上限先于总数到达——不得静默丢弃，展示真实
      // total 提示 + 「加载更多」。此刻不做首页复查（首屏请求数保持页上限），
      // 继续加载完成时统一复查快照。
      if (
        stage === 'pages' &&
        !boundaryMoved &&
        collected.length < (snapshotTotal ?? 0) &&
        nextPage >= DAILY_MAX_PAGES
      ) {
        setItems(collected);
        setTotal(collected.length);
        setKnownTotal(snapshotTotal ?? collected.length);
        setTruncated(true);
        setPartialError(false);
        setLoadFailed(false);
        setIsLoading(false);
        setIsLoadingMore(false);
        progressRef.current = {
          collectedById,
          snapshotTotal,
          firstPageToken,
          nextPage: nextPage + 1,
          attempts,
          stage: 'pages',
        };
        return;
      }

      let complete = !boundaryMoved && collected.length >= (snapshotTotal ?? 0);
      // 多页完成前的首页快照复查（OR-COR-e9d99614）：翻页期间「删一条 + 新增一条」
      // 不改变 total，只有首页 ID 序列能证明各页取自同一快照；内容漂移即从第 1 页
      // 有界重取，而不是把偏移过的页直接拼上去。
      if (complete && nextPage > 1 && attempts < DAILY_MAX_RESYNC_ATTEMPTS && firstPageToken !== null) {
        stage = 'recheck';
        progressRef.current = {
          collectedById,
          snapshotTotal,
          firstPageToken,
          nextPage,
          attempts,
          stage,
        };
        const recheck = await historyApi.getDaily(dateKey || null, {
          signal,
          page: 1,
          limit: DAILY_PAGE_SIZE,
        });
        if (isStale()) return;
        if (recheck.total !== snapshotTotal || dailyFirstPageToken(recheck.items) !== firstPageToken) {
          complete = false;
        }
      }
      if (!complete) {
        attempts += 1;
        if (attempts < DAILY_MAX_RESYNC_ATTEMPTS) {
          await runLoad(
            {
              collectedById: new Map(),
              snapshotTotal: null,
              firstPageToken: null,
              nextPage: 1,
              attempts,
              stage: 'pages',
            },
            seq,
            signal,
          );
          return;
        }
      }
      setItems(collected);
      // 计数标签与实际展示的行数一致（去重后不足 total 时不虚报）
      setTotal(collected.length);
      setKnownTotal(snapshotTotal ?? collected.length);
      setTruncated(false);
      setPartialError(false);
      setLoadFailed(false);
      setIsLoading(false);
      setIsLoadingMore(false);
      progressRef.current = null;
    } catch {
      if (isStale()) return;
      const partial = Array.from(collectedById.values());
      setIsLoadingMore(false);
      if (partial.length > 0) {
        // 已有记录不清空（OR-COR-368b42cb）：保留已取行 + 部分错误横幅 + 断点
        setItems(partial);
        setTotal(partial.length);
        setKnownTotal(snapshotTotal ?? partial.length);
        setPartialError(true);
        setIsLoading(false);
        progressRef.current = {
          collectedById,
          snapshotTotal,
          firstPageToken,
          nextPage,
          attempts,
          stage,
        };
      } else {
        setItems([]);
        setTotal(0);
        setKnownTotal(0);
        setLoadFailed(true);
        setPartialError(false);
        setIsLoading(false);
        progressRef.current = {
          collectedById: new Map(),
          snapshotTotal: null,
          firstPageToken: null,
          nextPage: 1,
          attempts: 0,
          stage: 'pages',
        };
      }
    }
  };

  useEffect(() => {
    const seq = ++requestSeqRef.current;
    const controller = new AbortController();
    abortRef.current = controller;
    const fresh: DailyHistoryLoadProgress = {
      collectedById: new Map(),
      snapshotTotal: null,
      firstPageToken: null,
      nextPage: 1,
      attempts: 0,
      stage: 'pages',
    };
    progressRef.current = fresh;
    void runLoad(fresh, seq, controller.signal);
    return () => {
      // 卸载/换日期重挂载：作废本序号并中止在飞请求
      requestSeqRef.current += 1;
      controller.abort();
    };
    // runLoad 依赖 dateKey 与稳定 setter，随 dateKey 重挂载重新装载即可
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dateKey]);

  // 重试（OR-COR-368b42cb）：首请求失败从零重来；已有记录则从断点续拉——
  // 复查失败只重发复查，页失败从失败页续拉，不整批重来。
  const handleRetry = () => {
    const seq = ++requestSeqRef.current;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setPartialError(false);
    setLoadFailed(false);
    const progress = progressRef.current;
    if (!progress || progress.collectedById.size === 0) {
      setIsLoading(true);
      const fresh: DailyHistoryLoadProgress = {
        collectedById: new Map(),
        snapshotTotal: null,
        firstPageToken: null,
        nextPage: 1,
        attempts: 0,
        stage: 'pages',
      };
      progressRef.current = fresh;
      void runLoad(fresh, seq, controller.signal);
      return;
    }
    void runLoad(progress, seq, controller.signal);
  };

  // 加载更多（OR-COR-c5b18a4e）：从页上限处续拉剩余页，完成后统一复查快照。
  const handleLoadMore = () => {
    if (isLoadingMore) return;
    const progress = progressRef.current;
    if (!progress) return;
    const seq = ++requestSeqRef.current;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setIsLoadingMore(true);
    void runLoad({ ...progress, stage: 'pages' }, seq, controller.signal);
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
  if (loadFailed) {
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
      {/* 截断（OR-COR-c5b18a4e）：展示真实 total + 已显示行数 + 继续加载入口，
          不得把已收集数伪装成总数；全量加载完成后回到常规计数标签。 */}
      {truncated ? (
        <div className="flex items-center justify-between gap-2">
          <p data-testid="daily-history-truncated" className="text-[11px] text-muted-text">
            {t('historyDaily.truncatedHint', { total: knownTotal, shown: total })}
          </p>
          <button
            type="button"
            data-testid="daily-history-load-more"
            onClick={handleLoadMore}
            disabled={isLoadingMore}
            className="shrink-0 cursor-pointer rounded-lg border border-subtle bg-base/40 px-2 py-1 text-[11px] text-foreground transition-colors hover:border-primary/50 focus:border-primary/50 focus:outline-none disabled:cursor-wait disabled:opacity-60"
          >
            {t('historyDaily.loadMore')}
          </button>
        </div>
      ) : (
        <p className="text-[11px] text-muted-text">{t('common.itemsCount', { count: total })}</p>
      )}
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
            aria-pressed={isSelected}
            aria-label={t('history.itemAria', { name: stockName, code: item.code })}
            className={`home-subpanel flex min-w-0 w-full cursor-pointer items-center px-3 py-2 text-left transition-colors ${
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
                  // 日期视图展示行内钟点（OR-COR-71b5736f）；全量视图跨多天，改显日期
                  item.createdAt ? (dateKey ? item.createdAt.slice(11, 16) : item.createdAt.slice(0, 10)) : '',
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
    </div>
  );
};

export default DailyHistoryPanel;
