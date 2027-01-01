import { StrictMode } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Router } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { analysisApi, DuplicateTaskError } from '../../api/analysis';
import { agentApi } from '../../api/agent';
import { historyApi } from '../../api/history';
import { systemConfigApi } from '../../api/systemConfig';
import { UiLanguageProvider } from '../../contexts/UiLanguageContext';
import { UiLanguageToggle } from '../../components/i18n/UiLanguageToggle';
import { useTaskStream } from '../../hooks/useTaskStream';
import { useStockPoolStore } from '../../stores';
import type { TaskStatus } from '../../types/analysis';
import type { RunFlowSnapshot } from '../../types/runFlow';
import { getReportText, normalizeReportLanguage } from '../../utils/reportLanguage';
import { UI_LANGUAGE_STORAGE_KEY } from '../../utils/uiLanguage';
import HomePage from '../HomePage';

const navigateMock = vi.fn();

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return {
    ...actual,
    useNavigate: () => navigateMock,
  };
});

vi.mock('../../api/history', () => ({
  historyApi: {
    getList: vi.fn(),
    getDetail: vi.fn(),
    getNews: vi.fn().mockResolvedValue({ total: 0, items: [] }),
    getMarkdown: vi.fn().mockResolvedValue('# report'),
    getShareImage: vi.fn(),
    getDiagnostics: vi.fn(),
    getRecordFlow: vi.fn(),
    getStockBarList: vi.fn().mockResolvedValue({ total: 0, items: [] }),
    // issue #1661：历史区日期回看面板的当日列表接口
    getDaily: vi.fn().mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] }),
    deleteByCode: vi.fn(),
  },
}));

vi.mock('../../api/analysis', async () => {
  const actual = await vi.importActual<typeof import('../../api/analysis')>('../../api/analysis');
  return {
    ...actual,
    analysisApi: {
      analyzeAsync: vi.fn(),
      triggerMarketReview: vi.fn(),
      getStatus: vi.fn(),
      getTasks: vi.fn(),
      getTaskFlow: vi.fn(),
    },
  };
});

vi.mock('../../api/systemConfig', () => ({
  systemConfigApi: {
    getConfig: vi.fn(),
    getSetupStatus: vi.fn(),
    getWatchlist: vi.fn().mockResolvedValue([]),
    addToWatchlist: vi.fn().mockResolvedValue([]),
    removeFromWatchlist: vi.fn().mockResolvedValue([]),
  },
}));

vi.mock('../../api/agent', () => ({
  agentApi: {
    getSkills: vi.fn(),
  },
}));

vi.mock('../../hooks/useTaskStream', () => ({
  useTaskStream: vi.fn(),
}));

let stockIndexItems: Array<{
  canonicalCode: string;
  displayCode: string;
  nameZh?: string;
  nameEn?: string;
  aliases?: string[];
  market?: string;
  active?: boolean;
  assetType: string;
}> = [];
let stockIndexLoading = false;
let stockIndexFallback = false;
let stockIndexLoaded = true;

vi.mock('../../hooks/useStockIndex', () => ({
  useStockIndex: () => ({
    index: stockIndexItems,
    loading: stockIndexLoading,
    error: null,
    fallback: stockIndexFallback,
    loaded: stockIndexLoaded,
  }),
}));

const historyItem = {
  id: 1,
  queryId: 'q-1',
  stockCode: '600519',
  stockName: '贵州茅台',
  sentimentScore: 82,
  operationAdvice: '买入',
  createdAt: '2026-03-18T08:00:00Z',
};

const historyReport = {
  meta: {
    id: 1,
    queryId: 'q-1',
    stockCode: '600519',
    stockName: '贵州茅台',
    reportType: 'detailed' as const,
    reportLanguage: 'zh' as const,
    createdAt: '2026-03-18T08:00:00Z',
  },
  summary: {
    analysisSummary: '趋势维持强势',
    operationAdvice: '继续观察买点',
    trendPrediction: '短线震荡偏强',
    sentimentScore: 78,
  },
};

function configureWatchlistBatch(count: number): string[] {
  const codes = Array.from({ length: count }, (_, index) => `T${String(index + 1).padStart(3, '0')}`);
  vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(codes);
  vi.mocked(historyApi.getStockBarList).mockResolvedValue({
    total: codes.length,
    items: codes.map((code, index) => ({
      id: 500 + index,
      stockCode: code,
      stockName: code,
      reportType: 'detailed',
      sentimentScore: 60,
      operationAdvice: '观察',
      analysisCount: 1,
      lastAnalysisTime: '2026-01-01T09:00:00+08:00',
    })),
  });
  vi.mocked(historyApi.getList).mockResolvedValue({
    total: 0,
    page: 1,
    limit: 20,
    items: [],
  });
  return codes;
}

const marketReviewHistoryItem = {
  id: 2,
  queryId: 'market-review-q-1',
  stockCode: 'MARKET',
  stockName: '大盘复盘',
  reportType: 'market_review' as const,
  createdAt: '2026-03-18T08:00:00Z',
};

const marketReviewHistoryReport = {
  meta: {
    id: 2,
    queryId: 'market-review-q-1',
    stockCode: 'MARKET',
    stockName: '大盘复盘',
    reportType: 'market_review' as const,
    reportLanguage: 'zh' as const,
    createdAt: '2026-03-18T08:00:00Z',
  },
  summary: {
    analysisSummary: '大盘复盘摘要',
    operationAdvice: '查看复盘',
    trendPrediction: '大盘复盘',
    sentimentScore: 50,
  },
};

const runFlowSnapshot: RunFlowSnapshot = {
  taskId: 'task-1',
  traceId: 'trace-1',
  stockCode: '600519',
  stockName: '贵州茅台',
  status: 'running',
  generatedAt: '2026-06-08T08:00:00Z',
  summary: {
    elapsedMs: 1200,
    failedAttempts: 0,
    fallbackCount: 0,
    dataSourceCount: 1,
    eventCount: 1,
  },
  lanes: [
    { id: 'entry', label: '入口', order: 1 },
    { id: 'analysis', label: '分析引擎', order: 2 },
  ],
  nodes: [
    {
      id: 'request',
      lane: 'entry',
      kind: 'entry',
      label: '用户请求',
      status: 'success',
    },
    {
      id: 'analysis',
      lane: 'analysis',
      kind: 'analysis',
      label: '分析流程',
      status: 'running',
    },
  ],
  edges: [
    {
      id: 'request-analysis',
      from: 'request',
      to: 'analysis',
      kind: 'control',
      status: 'running',
      label: '调度',
    },
  ],
  events: [
    {
      id: 'evt-1',
      timestamp: '2026-06-08T08:00:00Z',
      severity: 'info',
      type: 'task_started',
      nodeId: 'analysis',
      title: '任务开始',
    },
  ],
};

describe('HomePage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    navigateMock.mockReset();
    stockIndexItems = [];
    stockIndexLoading = false;
    stockIndexFallback = false;
    stockIndexLoaded = true;
    window.localStorage.clear();
    window.sessionStorage.clear();
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');
    useStockPoolStore.getState().resetDashboardState();
    vi.mocked(analysisApi.getTasks).mockResolvedValue({
      total: 0,
      pending: 0,
      processing: 0,
      tasks: [],
    });
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue([]);
    vi.mocked(agentApi.getSkills).mockResolvedValue({ skills: [], default_skill_id: '' });
    vi.mocked(historyApi.getDiagnostics).mockResolvedValue({
      status: 'unknown',
      statusLabel: '未知',
      reason: '旧报告或诊断证据不足，无法判断本次运行状态',
      components: {},
      copyText: 'data_status: unknown',
    });
    vi.mocked(historyApi.getRecordFlow).mockResolvedValue(runFlowSnapshot);
    // issue #1661：vi.clearAllMocks 不重置 mockResolvedValue，按日列表的共享 mock
    // 需在每个用例前回到空列表，避免上一用例设置的当日行泄漏到后续用例。
    vi.mocked(historyApi.getDaily).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(analysisApi.getTaskFlow).mockResolvedValue(runFlowSnapshot);
    vi.mocked(systemConfigApi.getSetupStatus).mockResolvedValue({
      isComplete: true,
      readyForSmoke: true,
      requiredMissingKeys: [],
      nextStepKey: null,
      checks: [],
    });
  });

  it('renders the dashboard workspace and auto-loads the first report', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [historyItem],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(historyReport);
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValue({
      taskId: 'task-1',
      status: 'pending',
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    const dashboard = await screen.findByTestId('home-dashboard');
    expect(dashboard).toBeInTheDocument();
    expect(dashboard.className).toContain('h-[calc(100vh-5rem)]');
    expect(dashboard.className).toContain('lg:h-[calc(100vh-2rem)]');
    expect(dashboard.firstElementChild?.className).toContain('min-h-0');
    expect(dashboard.querySelector('.flex-1.flex.min-h-0.overflow-hidden')).toBeTruthy();
    expect(screen.getByTestId('home-dashboard-scroll')).toBeInTheDocument();
    expect(screen.getByPlaceholderText('输入股票代码或名称，如 600519、贵州茅台、AAPL')).toBeInTheDocument();
    expect(await screen.findByText('趋势维持强势')).toBeInTheDocument();
    expect(
      screen.getByRole('button', {
        name: getReportText(normalizeReportLanguage(historyReport.meta.reportLanguage)).fullReport,
      }),
    ).toBeInTheDocument();
    expect(historyApi.getMarkdown).not.toHaveBeenCalled();
  });

  it('loads markdown only after opening the full report drawer', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [historyItem],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(historyReport);
    vi.mocked(historyApi.getMarkdown).mockResolvedValue('# Full Markdown Report');

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    const fullReportButton = await screen.findByRole('button', {
      name: getReportText(normalizeReportLanguage(historyReport.meta.reportLanguage)).fullReport,
    });
    expect(historyApi.getMarkdown).not.toHaveBeenCalled();

    fireEvent.click(fullReportButton);

    await waitFor(() => {
      expect(historyApi.getMarkdown).toHaveBeenCalledWith(historyReport.meta.id);
    });
    expect(await screen.findByRole('heading', { name: 'Full Markdown Report' })).toBeInTheDocument();
  });

  it('shows the empty report workspace when history is empty', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    expect(await screen.findByText('开始分析')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '开始分析', level: 3 })).toBeInTheDocument();
    expect(screen.getByText('输入股票代码进行分析，或从左侧选择历史报告查看。')).toBeInTheDocument();
    // issue #1661/#2789：历史区空态来自日期回看面板；默认不按日期筛选 → 全量空态
    expect(screen.getByText('还没有分析记录')).toBeInTheDocument();
  });

  it('opens the run-flow drawer from an active task in TaskPanel', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(analysisApi.getTasks).mockResolvedValue({
      total: 1,
      pending: 0,
      processing: 1,
      tasks: [
        {
          taskId: 'task-1',
          traceId: 'trace-1',
          stockCode: '600519',
          stockName: '贵州茅台',
          status: 'processing',
          progress: 35,
          message: '分析中',
          reportType: 'detailed',
          createdAt: '2026-06-08T08:00:00Z',
        },
      ],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '查看 贵州茅台 运行流' }));

    await waitFor(() => {
      expect(analysisApi.getTaskFlow).toHaveBeenCalledWith('task-1');
    });
    expect(await screen.findByTestId('run-flow-panel')).toBeInTheDocument();
    expect(screen.getByText('贵州茅台 运行流')).toBeInTheDocument();
  });

  it('opens the run-flow drawer from completed report diagnostics', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [historyItem],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(historyReport);

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByText('运行状态'));
    fireEvent.click(screen.getByRole('button', { name: '查看历史记录 1 运行流' }));

    await waitFor(() => {
      expect(historyApi.getRecordFlow).toHaveBeenCalledWith(1);
    });
    expect(await screen.findByTestId('run-flow-panel')).toBeInTheDocument();
    expect(screen.getByText('贵州茅台 历史运行流')).toBeInTheDocument();
  });

  it('opens a daily history report by record id from the date view (issue #1661)', async () => {
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 10,
          items: [marketReviewHistoryItem],
        });
      }
      return Promise.resolve({
        total: 0,
        page: 1,
        limit: 20,
        items: [],
      });
    });
    vi.mocked(historyApi.getDaily).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [{
        id: 11,
        code: '600519',
        name: '贵州茅台',
        reportType: 'detailed',
        sentimentScore: 82,
        sentimentLabel: '极度乐观',
        operationAdvice: '持有',
        action: 'hold' as const,
        actionLabel: '持有',
        trendPrediction: null,
        isLatest: true,
        analysisCount: 1,
        createdAt: '2026-03-18T08:00:00Z',
      }],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(historyReport);

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    // 日期回看列表展示当日每股最新结果
    const row = await screen.findByTestId('daily-history-row-11');
    expect(row.textContent).toContain('贵州茅台');

    // 点击行 → 按记录 ID 加载当时那份报告（spec 2）
    fireEvent.click(row);
    expect(await screen.findByText('趋势维持强势')).toBeInTheDocument();
    expect(historyApi.getDetail).toHaveBeenCalledWith(11);
  });

  it('keeps the saved market review reachable from the daily history view (issue #1661)', async () => {
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 10,
          items: [marketReviewHistoryItem],
        });
      }
      return Promise.resolve({
        total: 0,
        page: 1,
        limit: 20,
        items: [],
      });
    });
    vi.mocked(historyApi.getDaily).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(historyApi.getDetail).mockResolvedValue(marketReviewHistoryReport);

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    // OR-COM-91cc3feb：首页历史区不再注入 MARKET 行后，大盘复盘入口必须
    // 迁移到日期回看面板，最近一份复盘仍可一键打开
    const entry = await screen.findByTestId('daily-history-market-entry-2');
    fireEvent.click(entry);
    expect(await screen.findByText('大盘复盘摘要')).toBeInTheDocument();
    expect(historyApi.getDetail).toHaveBeenCalledWith(2);
  });

  it('preserves the selected daily date across mobile drawer close/reopen (issue #1661)', async () => {
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(historyApi.getDaily).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [{
        id: 11,
        code: '600519',
        name: '贵州茅台',
        reportType: 'detailed',
        sentimentScore: 82,
        sentimentLabel: '极度乐观',
        operationAdvice: '持有',
        action: 'hold' as const,
        actionLabel: '持有',
        trendPrediction: null,
        isLatest: true,
        analysisCount: 1,
        createdAt: '2026-03-18T08:00:00Z',
      }],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(historyReport);

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    // 选择昨天并等待列表加载
    fireEvent.change(screen.getAllByTestId('daily-history-date-input')[0], { target: { value: '2026-05-18' } });
    await screen.findByTestId('daily-history-row-11');

    // 打开手机抽屉：第二实例受控同步同一日期
    fireEvent.click(screen.getByRole('button', { name: '历史记录' }));
    const inputsWhileOpen = screen.getAllByTestId('daily-history-date-input');
    expect(inputsWhileOpen).toHaveLength(2);
    expect(inputsWhileOpen.every((input) => (input as HTMLInputElement).value === '2026-05-18')).toBe(true);

    // 点击抽屉中的行打开报告 → 抽屉关闭卸载
    const drawerRows = screen.getAllByTestId('daily-history-row-11');
    fireEvent.click(drawerRows[drawerRows.length - 1]);
    await waitFor(() => expect(screen.getAllByTestId('daily-history-date-input')).toHaveLength(1));

    // 重新打开抽屉：日期必须仍是所选日期（修复前回到今天，OR-COR-278fd558）
    fireEvent.click(screen.getByRole('button', { name: '历史记录' }));
    const inputsAfterReopen = screen.getAllByTestId('daily-history-date-input');
    expect(inputsAfterReopen.every((input) => (input as HTMLInputElement).value === '2026-05-18')).toBe(true);
  });

  it('restores the daily list scroll position and scrolls the drawer own row on mobile reopen (issue #1661)', async () => {
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(historyApi.getDaily).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [{
        id: 11,
        code: '600519',
        name: '贵州茅台',
        reportType: 'detailed',
        sentimentScore: 82,
        sentimentLabel: '极度乐观',
        operationAdvice: '持有',
        action: 'hold' as const,
        actionLabel: '持有',
        trendPrediction: null,
        isLatest: true,
        analysisCount: 1,
        createdAt: '2026-03-18T08:00:00Z',
      }],
    });
    // 报告详情的 id 与当日行一致，抽屉重开后才有「当前报告行」可定位
    vi.mocked(historyApi.getDetail).mockResolvedValue({ ...historyReport, meta: { ...historyReport.meta, id: 11 } });

    // 记录每次 scrollIntoView 的调用目标（this），不依赖 mock.instances 的版本语义
    const scrolledTargets: Element[] = [];
    Element.prototype.scrollIntoView = function scrollIntoView(this: Element) {
      scrolledTargets.push(this);
    };

    try {
      render(
        <MemoryRouter>
          <HomePage />
        </MemoryRouter>,
      );

      // 选择昨天并等待列表加载，然后打开手机抽屉（DOM 中桌面实例在前、抽屉实例在后）
      fireEvent.change(screen.getAllByTestId('daily-history-date-input')[0], { target: { value: '2026-05-18' } });
      await screen.findByTestId('daily-history-row-11');
      fireEvent.click(screen.getByRole('button', { name: '历史记录' }));
      await waitFor(() => expect(screen.getAllByTestId('daily-history-list')).toHaveLength(2));
      const drawerList = screen.getAllByTestId('daily-history-list')[1];

      // 在抽屉里滚到首屏之外
      drawerList.scrollTop = 480;
      fireEvent.scroll(drawerList);

      // 点行打开报告 → 抽屉关闭卸载
      fireEvent.click(drawerList.querySelector('[data-testid="daily-history-row-11"]') as Element);
      expect(await screen.findByText('趋势维持强势')).toBeInTheDocument();
      await waitFor(() => expect(screen.getAllByTestId('daily-history-date-input')).toHaveLength(1));
      scrolledTargets.length = 0;

      // 重新打开历史抽屉：可见列表回到原滚动位置（OR-COR-278fd558，修复前回到顶部）
      fireEvent.click(screen.getByRole('button', { name: '历史记录' }));
      await waitFor(() => expect(screen.getAllByTestId('daily-history-list')).toHaveLength(2));
      const reopenedDrawerList = screen.getAllByTestId('daily-history-list')[1];
      await waitFor(() => expect(reopenedDrawerList.scrollTop).toBe(480));

      // 滚动定位命中抽屉内的选中行，而不是 DOM 中排在前面的隐藏桌面列表那一行
      const reopenedRow = reopenedDrawerList.querySelector('[data-testid="daily-history-row-11"]');
      await waitFor(() => expect(scrolledTargets.length).toBeGreaterThan(0));
      expect(scrolledTargets[scrolledTargets.length - 1]).toBe(reopenedRow);
    } finally {
      delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    }
  });

  it('treats timezone-less stock-bar timestamps as Shanghai local time for watchlist pending state', async () => {
    const todayInShanghai = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(new Date());
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['600519']);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [{
        id: 11,
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed',
        sentimentScore: 72,
        operationAdvice: '观察',
        analysisCount: 2,
        lastAnalysisTime: `${todayInShanghai}T23:30:00`,
      }],
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));

    expect(await screen.findByLabelText('今日已分析')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '仅未分析' })).toBeDisabled();
    expect(analysisApi.analyzeAsync).not.toHaveBeenCalled();
  });

  it('opens the latest report when clicking a watchlist row and marks it selected', async () => {
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['600519']);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [{
        id: 21,
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed',
        sentimentScore: 88,
        operationAdvice: '买入',
        analysisCount: 1,
        lastAnalysisTime: '2026-03-19T09:00:00+08:00',
      }],
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue({
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 21,
      },
      summary: {
        ...historyReport.summary,
        analysisSummary: '自选股详情已打开',
      },
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));

    const rowButton = await screen.findByRole('button', { name: '打开 600519 最新分析详情' });
    fireEvent.click(rowButton);

    await waitFor(() => {
      expect(historyApi.getDetail).toHaveBeenCalledWith(21);
    });
    expect(await screen.findByText('自选股详情已打开')).toBeInTheDocument();
    expect(rowButton).toHaveAttribute('aria-pressed', 'true');
  });

  it('keeps index and same-code stock watchlist rows independent when stock-bar and active tasks coexist (PR #2312)', async () => {
    stockIndexItems = [
      { canonicalCode: 'sh000016', displayCode: 'sh000016', aliases: ['000016.SH'], assetType: 'index' },
    ];
    // The index watchlist input is the raw ALIAS form (`000016.SH`) while the
    // stock-bar items and active tasks stay on the parser canonical
    // (`sh000016`) — the registry-resolved identity must bridge them without
    // crossing into the bare `000016` stock row.
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['000016.SH', '000016']);
    vi.mocked(systemConfigApi.removeFromWatchlist).mockResolvedValue(['000016.SH']);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 2,
      items: [
        {
          id: 61,
          stockCode: 'sh000016',
          stockName: '上证50',
          reportType: 'detailed',
          sentimentScore: 70,
          operationAdvice: '观察',
          analysisCount: 3,
          lastAnalysisTime: '2026-03-19T09:00:00+08:00',
          assetType: 'index',
        },
        {
          id: 62,
          stockCode: '000016',
          stockName: '深康佳A',
          reportType: 'detailed',
          sentimentScore: 75,
          operationAdvice: '买入',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-19T09:00:00+08:00',
          assetType: 'stock',
        },
      ],
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(analysisApi.getTasks).mockResolvedValue({
      total: 2,
      pending: 1,
      processing: 1,
      tasks: [
        {
          taskId: 'task-index',
          stockCode: 'sh000016',
          stockName: '上证50',
          status: 'processing',
          progress: 40,
          reportType: 'detailed',
          createdAt: '2026-03-19T08:00:00Z',
          assetType: 'index',
        },
        {
          taskId: 'task-stock',
          stockCode: '000016',
          stockName: '深康佳A',
          status: 'pending',
          progress: 0,
          reportType: 'detailed',
          createdAt: '2026-03-19T08:00:00Z',
          assetType: 'stock',
        },
      ],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));

    // The alias-form watchlist row (`000016.SH`) must pair with the INDEX
    // stock-bar row and the INDEX task through the registry-resolved identity;
    // the bare `000016` row must pair with the STOCK row/task. Before the fix
    // the shared stock-normalization key folded both rows to the stock identity.
    const indexRow = await screen.findByTestId('watchlist-row-000016.SH');
    const stockRow = screen.getByTestId('watchlist-row-000016');

    expect(indexRow).toHaveTextContent('上证50');
    expect(indexRow).not.toHaveTextContent('深康佳A');
    await waitFor(() => expect(indexRow).toHaveTextContent('任务分析中'));
    expect(indexRow).not.toHaveTextContent('任务等待中');

    expect(stockRow).toHaveTextContent('深康佳A');
    expect(stockRow).not.toHaveTextContent('上证50');
    expect(stockRow).toHaveTextContent('任务等待中');
    expect(stockRow).not.toHaveTextContent('任务分析中');

    fireEvent.click(screen.getByRole('button', { name: '从自选股移除 000016' }));
    await waitFor(() => expect(screen.queryByTestId('watchlist-row-000016')).not.toBeInTheDocument());
    expect(systemConfigApi.removeFromWatchlist).toHaveBeenCalledWith('000016');
    expect(screen.getByTestId('watchlist-row-000016.SH')).toHaveTextContent('上证50');
  });

  it('keeps the watchlist workspace loading and defers history lookup until the index registry is ready (PR #2312)', async () => {
    stockIndexItems = [
      { canonicalCode: 'sh000016', displayCode: 'sh000016', aliases: ['000016.SH'], assetType: 'index' },
    ];
    stockIndexLoading = true;
    stockIndexLoaded = false;
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['000016.SH']);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });

    const view = render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));

    // Registry still loading: the watchlist stays in the loading state, rows
    // are not rendered, and no per-code history lookup runs — no transient
    // fallback stock bucketing inside the load window.
    expect(screen.getByTestId('home-stock-workspace')).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.queryByTestId('watchlist-row-000016.SH')).not.toBeInTheDocument();
    });
    const analyzeAllButton = screen.getByRole('button', { name: '分析全部' });
    expect(analyzeAllButton).toBeDisabled();
    fireEvent.click(analyzeAllButton);
    expect(analysisApi.analyzeAsync).not.toHaveBeenCalled();

    stockIndexLoading = false;
    stockIndexLoaded = true;
    view.rerender(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    // Ready: the alias row renders through the registry-resolved canonical
    // identity, and the deferred missing-history lookup now runs for the raw
    // watchlist code (the backend resolves the alias to the index record and
    // the result is keyed by the canonical identity).
    await waitFor(() => expect(screen.getByTestId('watchlist-row-000016.SH')).toBeInTheDocument());
    expect(historyApi.getList).toHaveBeenCalledWith(
      expect.objectContaining({ stockCode: '000016.SH', limit: 1 }),
      expect.anything(),
    );
  });

  it('fails open to stock identity after the index registry load fails (PR #2312)', async () => {
    stockIndexItems = [];
    stockIndexLoading = false;
    stockIndexLoaded = false;
    stockIndexFallback = true;
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['000016.SH']);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [{
        id: 63,
        stockCode: '000016',
        stockName: '深康佳A',
        reportType: 'detailed',
        sentimentScore: 75,
        operationAdvice: '买入',
        analysisCount: 1,
        lastAnalysisTime: '2026-03-19T09:00:00+08:00',
        assetType: 'stock',
      }],
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));

    const row = await screen.findByTestId('watchlist-row-000016.SH');
    expect(row).toHaveTextContent('深康佳A');
    expect(screen.getByRole('button', { name: '分析全部' })).toBeEnabled();
  });

  it('does not open details when removing a watchlist row', async () => {
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['600519']);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [{
        id: 21,
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed',
        sentimentScore: 88,
        operationAdvice: '买入',
        analysisCount: 1,
        lastAnalysisTime: '2026-03-19T09:00:00+08:00',
      }],
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(systemConfigApi.removeFromWatchlist).mockResolvedValue([]);

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    fireEvent.click(await screen.findByRole('button', { name: '从自选股移除 600519' }));

    await waitFor(() => {
      expect(systemConfigApi.removeFromWatchlist).toHaveBeenCalledWith('600519');
    });
    expect(historyApi.getDetail).not.toHaveBeenCalled();
  });

  it('shows explicit feedback when a watchlist row has no report details yet', async () => {
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['AAPL']);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 0,
      items: [],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { stockCode?: string; limit?: number } = {}) => {
      if (params.stockCode === 'AAPL' && params.limit === 1) {
        return Promise.resolve({
          total: 0,
          page: 1,
          limit: 1,
          items: [],
        });
      }

      return Promise.resolve({
        total: 0,
        page: 1,
        limit: params.limit ?? 20,
        items: [],
      });
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    const rowButton = await screen.findByRole('button', { name: '暂无 AAPL 的分析详情，可先分析' });
    fireEvent.click(rowButton);

    expect(await screen.findByRole('alert')).toHaveTextContent('暂无分析详情，可先分析。');
    expect(historyApi.getDetail).not.toHaveBeenCalled();
  });

  it('blocks pending watchlist submission when the stock-bar refresh after completion fails', async () => {
    const todayInShanghai = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(new Date());
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['600519']);
    vi.mocked(historyApi.getStockBarList)
      .mockResolvedValueOnce({
        total: 1,
        items: [{
          id: 11,
          stockCode: '600519',
          stockName: '贵州茅台',
          reportType: 'detailed',
          sentimentScore: 72,
          operationAdvice: '观察',
          analysisCount: 1,
          lastAnalysisTime: '2026-01-01T09:00:00+08:00',
        }],
      })
      .mockRejectedValueOnce(new Error('temporary stock-bar failure'))
      .mockResolvedValueOnce({
        total: 1,
        items: [{
          id: 13,
          stockCode: '600519',
          stockName: '贵州茅台',
          reportType: 'detailed',
          sentimentScore: 80,
          operationAdvice: '观察',
          analysisCount: 2,
          lastAnalysisTime: `${todayInShanghai}T10:00:00+08:00`,
        }],
      });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    expect(await screen.findByLabelText('今日未分析')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '仅未分析' })).toBeEnabled();

    const taskStreamOptions = vi.mocked(useTaskStream).mock.calls.at(-1)?.[0];
    act(() => {
      taskStreamOptions?.onTaskCompleted?.({
        taskId: 'task-600519',
        stockCode: '600519',
        stockName: '贵州茅台',
        status: 'completed',
        progress: 100,
        reportType: 'detailed',
        createdAt: '2026-03-18T08:00:00Z',
      });
    });

    expect(await screen.findByLabelText('今日状态未知')).toBeInTheDocument();
    const analyzePendingButton = screen.getByRole('button', { name: '仅未分析' });
    expect(analyzePendingButton).toBeDisabled();
    fireEvent.click(analyzePendingButton);
    expect(analysisApi.analyzeAsync).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: '刷新自选股列表' }));

    expect(await screen.findByLabelText('今日已分析')).toBeInTheDocument();
    expect(historyApi.getStockBarList).toHaveBeenCalledTimes(3);
  });

  it('keeps a stale fallback row unknown when the completion stock-bar refresh fails', async () => {
    let rejectCompletionStockBar!: (reason?: unknown) => void;
    const completionStockBarPromise = new Promise<Awaited<ReturnType<typeof historyApi.getStockBarList>>>((_, reject) => {
      rejectCompletionStockBar = reject;
    });
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['AAPL']);
    vi.mocked(historyApi.getStockBarList)
      .mockResolvedValueOnce({
        total: 1,
        items: [{
          id: 11,
          stockCode: '600519',
          stockName: '贵州茅台',
          reportType: 'detailed',
          sentimentScore: 72,
          operationAdvice: '观察',
          analysisCount: 1,
          lastAnalysisTime: '2026-01-01T09:00:00+08:00',
        }],
      })
      .mockReturnValueOnce(completionStockBarPromise);
    vi.mocked(historyApi.getList).mockImplementation((params: { stockCode?: string; limit?: number } = {}) => {
      if (params.stockCode === 'AAPL') {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 1,
          items: [{
            id: 12,
            queryId: 'q-aapl-old',
            stockCode: 'AAPL',
            stockName: 'Apple',
            reportType: 'detailed' as const,
            sentimentScore: 68,
            operationAdvice: '中性',
            createdAt: '2026-01-01T09:20:00+08:00',
          }],
        });
      }
      return Promise.resolve({
        total: 0,
        page: 1,
        limit: params.limit ?? 20,
        items: [],
      });
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    expect(await screen.findByLabelText('今日未分析')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '仅未分析' })).toBeEnabled();

    const taskStreamOptions = vi.mocked(useTaskStream).mock.calls.at(-1)?.[0];
    act(() => {
      taskStreamOptions?.onTaskCompleted?.({
        taskId: 'task-aapl',
        stockCode: 'AAPL',
        stockName: 'Apple',
        status: 'completed',
        progress: 100,
        reportType: 'detailed',
        createdAt: '2026-03-18T08:00:00Z',
      });
    });

    expect(await screen.findByLabelText('确认今日状态中')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '打开 AAPL 最新分析详情' })).not.toBeInTheDocument();

    await act(async () => {
      rejectCompletionStockBar(new Error('temporary stock-bar failure'));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(await screen.findByLabelText('今日状态未知')).toBeInTheDocument();
    const unavailableDetailButton = screen.getByRole('button', {
      name: 'AAPL 的最新分析详情暂时无法确认，请稍后重试',
    });
    expect(screen.queryByRole('button', { name: '打开 AAPL 最新分析详情' })).not.toBeInTheDocument();
    fireEvent.click(unavailableDetailButton);
    expect(await screen.findByRole('alert')).toHaveTextContent('最新分析详情暂时无法确认，请稍后重试。');
    expect(historyApi.getDetail).not.toHaveBeenCalled();
    const analyzePendingButton = screen.getByRole('button', { name: '仅未分析' });
    expect(analyzePendingButton).toBeDisabled();
    fireEvent.click(analyzePendingButton);
    expect(analysisApi.analyzeAsync).not.toHaveBeenCalled();
  });

  it('blocks a stale stock-bar detail while a manual refresh is pending', async () => {
    let resolveStockBarRefresh!: (response: Awaited<ReturnType<typeof historyApi.getStockBarList>>) => void;
    const stockBarRefreshPromise = new Promise<Awaited<ReturnType<typeof historyApi.getStockBarList>>>((resolve) => {
      resolveStockBarRefresh = resolve;
    });
    const staleStockBarItem = {
      id: 11,
      stockCode: '600519',
      stockName: '贵州茅台',
      reportType: 'detailed' as const,
      sentimentScore: 72,
      operationAdvice: '观察',
      analysisCount: 1,
      lastAnalysisTime: '2026-01-01T09:00:00+08:00',
    };
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['600519']);
    vi.mocked(historyApi.getStockBarList)
      .mockResolvedValueOnce({ total: 1, items: [staleStockBarItem] })
      .mockReturnValueOnce(stockBarRefreshPromise);
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    expect(await screen.findByRole('button', { name: '打开 600519 最新分析详情' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '刷新自选股列表' }));

    expect(await screen.findByLabelText('确认今日状态中')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '打开 600519 最新分析详情' })).not.toBeInTheDocument();
    expect(historyApi.getDetail).not.toHaveBeenCalled();

    await act(async () => {
      resolveStockBarRefresh({
        total: 1,
        items: [{ ...staleStockBarItem, id: 13 }],
      });
      await stockBarRefreshPromise;
    });

    expect(await screen.findByRole('button', { name: '打开 600519 最新分析详情' })).toBeInTheDocument();
  });

  it('stays unsettled when a completion refresh is superseded by a manual refresh', async () => {
    let resolveCompletionRefresh!: (response: Awaited<ReturnType<typeof historyApi.getStockBarList>>) => void;
    let resolveManualRefresh!: (response: Awaited<ReturnType<typeof historyApi.getStockBarList>>) => void;
    const completionRefreshPromise = new Promise<Awaited<ReturnType<typeof historyApi.getStockBarList>>>((resolve) => {
      resolveCompletionRefresh = resolve;
    });
    const manualRefreshPromise = new Promise<Awaited<ReturnType<typeof historyApi.getStockBarList>>>((resolve) => {
      resolveManualRefresh = resolve;
    });
    const oldFallbackItem = {
      id: 12,
      queryId: 'q-aapl-old',
      stockCode: 'AAPL',
      stockName: 'Apple',
      reportType: 'detailed' as const,
      sentimentScore: 68,
      operationAdvice: '中性',
      createdAt: '2026-01-01T09:20:00+08:00',
    };
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['AAPL']);
    vi.mocked(historyApi.getStockBarList)
      .mockResolvedValueOnce({ total: 0, items: [] })
      .mockReturnValueOnce(completionRefreshPromise)
      .mockReturnValueOnce(manualRefreshPromise);
    vi.mocked(historyApi.getList).mockImplementation((params: { stockCode?: string; limit?: number } = {}) => (
      Promise.resolve({
        total: params.stockCode === 'AAPL' ? 1 : 0,
        page: 1,
        limit: params.limit ?? 20,
        items: params.stockCode === 'AAPL' ? [oldFallbackItem] : [],
      })
    ));

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    expect(await screen.findByRole('button', { name: '打开 AAPL 最新分析详情' })).toBeInTheDocument();

    const taskStreamOptions = vi.mocked(useTaskStream).mock.calls.at(-1)?.[0];
    act(() => {
      taskStreamOptions?.onTaskCompleted?.({
        taskId: 'task-aapl-overlap',
        stockCode: 'AAPL',
        stockName: 'Apple',
        status: 'completed',
        progress: 100,
        reportType: 'detailed',
        createdAt: '2026-03-18T08:00:00Z',
      });
    });
    expect(await screen.findByLabelText('确认今日状态中')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '刷新自选股列表' }));

    await act(async () => {
      resolveCompletionRefresh({ total: 0, items: [] });
      await completionRefreshPromise;
      await Promise.resolve();
    });

    expect(screen.getByLabelText('确认今日状态中')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '打开 AAPL 最新分析详情' })).not.toBeInTheDocument();

    await act(async () => {
      resolveManualRefresh({
        total: 1,
        items: [{
          id: 13,
          stockCode: 'AAPL',
          stockName: 'Apple',
          reportType: 'detailed',
          sentimentScore: 80,
          operationAdvice: '观察',
          analysisCount: 2,
          lastAnalysisTime: '2026-03-18T10:00:00+08:00',
        }],
      });
      await manualRefreshPromise;
    });

    expect(await screen.findByRole('button', { name: '打开 AAPL 最新分析详情' })).toBeInTheDocument();
  });

  it('falls back to watchlist history lookup when watchlist code is outside stock-bar window', async () => {
    const todayInShanghai = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(new Date());
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['AAPL']);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [{
        id: 11,
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed',
        sentimentScore: 72,
        operationAdvice: '观察',
        analysisCount: 2,
        lastAnalysisTime: `${todayInShanghai}T22:00:00`,
      }],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { stockCode?: string } = {}) => {
      if (params.stockCode === 'AAPL') {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 1,
          items: [{
            id: 12,
            queryId: 'q-aapl',
            stockCode: 'AAPL',
            stockName: 'Apple',
            reportType: 'detailed' as const,
            sentimentScore: 68,
            operationAdvice: '中性',
            createdAt: `${todayInShanghai}T09:20:00`,
          }],
        });
      }
      if (params.stockCode) {
        return Promise.resolve({
          total: 0,
          page: 1,
          limit: 1,
          items: [],
        });
      }
      if ('startDate' in params) {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 100,
          items: [{
            id: 12,
            queryId: 'q-aapl',
            stockCode: 'AAPL',
            stockName: 'Apple',
            reportType: 'detailed' as const,
            sentimentScore: 68,
            operationAdvice: '中性',
            createdAt: `${todayInShanghai}T09:20:00`,
          }],
        });
      }

      return Promise.resolve({
        total: 0,
        page: 1,
        limit: 20,
        items: [],
      });
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));

    expect(await screen.findByLabelText('今日已分析')).toBeInTheDocument();
    const analyzePendingButton = screen.getByRole('button', { name: '仅未分析' });
    expect(analyzePendingButton).toBeDisabled();
    fireEvent.click(analyzePendingButton);
    expect(analysisApi.analyzeAsync).not.toHaveBeenCalled();
    expect(screen.queryByText('今天还没有分析结果')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '今日' }));
    expect(await screen.findByRole('button', { name: /Apple/ })).toBeInTheDocument();
  });

  it('limits concurrent fallback history lookups for large watchlists', async () => {
    const codes = Array.from({ length: 10 }, (_, index) => `T${String(index + 1).padStart(3, '0')}`);
    type HistoryListResponse = Awaited<ReturnType<typeof historyApi.getList>>;
    const pending = new Map<string, (response: HistoryListResponse) => void>();
    let inFlight = 0;
    let maxInFlight = 0;

    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(codes);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockImplementation((
      params: { stockCode?: string; limit?: number } = {},
      options: { signal?: AbortSignal } = {},
    ) => {
      if (!params.stockCode || !codes.includes(params.stockCode)) {
        return Promise.resolve({
          total: 0,
          page: 1,
          limit: params.limit ?? 20,
          items: [],
        });
      }

      inFlight += 1;
      maxInFlight = Math.max(maxInFlight, inFlight);
      return new Promise<HistoryListResponse>((resolve) => {
        const stockCode = params.stockCode!;
        const settle = (response: HistoryListResponse) => {
          if (!pending.delete(stockCode)) {
            return;
          }
          inFlight -= 1;
          resolve(response);
        };
        pending.set(stockCode, settle);
        options.signal?.addEventListener('abort', () => {
          settle({ total: 0, page: 1, limit: 1, items: [] });
        }, { once: true });
      });
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    await waitFor(() => expect(pending.size).toBe(4));
    expect(maxInFlight).toBe(4);
    expect(vi.mocked(historyApi.getList).mock.calls
      .filter(([params]) => Boolean(params?.stockCode && codes.includes(params.stockCode)))
      .every(([, options]) => options?.signal instanceof AbortSignal)).toBe(true);

    for (let index = 0; index < codes.length; index += 1) {
      await waitFor(() => expect(pending.size).toBeGreaterThan(0));
      const nextPending = pending.entries().next().value as [string, (response: HistoryListResponse) => void];
      await act(async () => {
        nextPending[1]({
          total: 0,
          page: 1,
          limit: 1,
          items: [],
        });
      });
    }

    await waitFor(() => {
      const stockCodeCalls = vi.mocked(historyApi.getList).mock.calls
        .filter(([params]) => Boolean(params?.stockCode && codes.includes(params.stockCode)));
      expect(stockCodeCalls).toHaveLength(codes.length);
    });
    expect(maxInFlight).toBe(4);
  });

  it('keeps pending watchlist submission disabled while fallback history lookup is unresolved', async () => {
    const todayInShanghai = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(new Date());
    let resolveAaplHistory!: (response: Awaited<ReturnType<typeof historyApi.getList>>) => void;
    const aaplHistoryPromise = new Promise<Awaited<ReturnType<typeof historyApi.getList>>>((resolve) => {
      resolveAaplHistory = resolve;
    });

    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['AAPL']);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [{
        id: 11,
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed',
        sentimentScore: 72,
        operationAdvice: '观察',
        analysisCount: 2,
        lastAnalysisTime: `${todayInShanghai}T22:00:00`,
      }],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { stockCode?: string; limit?: number } = {}) => {
      if (params.stockCode === 'AAPL') {
        return aaplHistoryPromise;
      }

      return Promise.resolve({
        total: 0,
        page: 1,
        limit: params.limit ?? 20,
        items: [],
      });
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));

    await waitFor(() => {
      expect(historyApi.getList).toHaveBeenCalledWith(
        { stockCode: 'AAPL', limit: 1 },
        { signal: expect.any(AbortSignal) },
      );
    });
    expect(await screen.findByLabelText('确认今日状态中')).toBeInTheDocument();

    const analyzePendingButton = screen.getByRole('button', { name: '仅未分析' });
    expect(analyzePendingButton).toBeDisabled();
    fireEvent.click(analyzePendingButton);
    expect(analysisApi.analyzeAsync).not.toHaveBeenCalled();

    await act(async () => {
      resolveAaplHistory({
        total: 1,
        page: 1,
        limit: 1,
        items: [{
          id: 12,
          queryId: 'q-aapl',
          stockCode: 'AAPL',
          stockName: 'Apple',
          reportType: 'detailed',
          sentimentScore: 68,
          operationAdvice: '中性',
          createdAt: `${todayInShanghai}T09:20:00`,
        }],
      });
      await aaplHistoryPromise;
    });
    expect(await screen.findByLabelText('今日已分析')).toBeInTheDocument();
  });

  it('does not show no-detail feedback while watchlist fallback history lookup is still pending', async () => {
    const todayInShanghai = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(new Date());
    let resolveAaplHistory!: (response: Awaited<ReturnType<typeof historyApi.getList>>) => void;
    const aaplHistoryPromise = new Promise<Awaited<ReturnType<typeof historyApi.getList>>>((resolve) => {
      resolveAaplHistory = resolve;
    });

    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['AAPL']);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [{
        id: 11,
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed',
        sentimentScore: 72,
        operationAdvice: '观察',
        analysisCount: 2,
        lastAnalysisTime: `${todayInShanghai}T22:00:00`,
      }],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { stockCode?: string; limit?: number } = {}) => {
      if (params.stockCode === 'AAPL') {
        return aaplHistoryPromise;
      }

      return Promise.resolve({
        total: 0,
        page: 1,
        limit: params.limit ?? 20,
        items: [],
      });
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue({
      meta: {
        id: 12,
        queryId: 'q-aapl',
        stockCode: 'AAPL',
        stockName: 'Apple',
        reportType: 'detailed',
        reportLanguage: 'zh',
        createdAt: `${todayInShanghai}T09:20:00`,
      },
      summary: {
        analysisSummary: 'Apple 分析摘要',
        operationAdvice: '继续观察',
        trendPrediction: '短线震荡',
        sentimentScore: 68,
      },
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    await waitFor(() => {
      expect(historyApi.getList).toHaveBeenCalledWith(
        { stockCode: 'AAPL', limit: 1 },
        { signal: expect.any(AbortSignal) },
      );
    });

    const loadingRow = await screen.findByRole('button', { name: '正在查找 AAPL 的最新分析详情' });
    fireEvent.click(loadingRow);

    expect(await screen.findByRole('alert')).toHaveTextContent('正在查找最新分析详情，请稍候。');
    expect(screen.queryByText('暂无分析详情，可先分析。')).not.toBeInTheDocument();
    expect(historyApi.getDetail).not.toHaveBeenCalled();

    await act(async () => {
      resolveAaplHistory({
        total: 1,
        page: 1,
        limit: 1,
        items: [{
          id: 12,
          queryId: 'q-aapl',
          stockCode: 'AAPL',
          stockName: 'Apple',
          reportType: 'detailed',
          sentimentScore: 68,
          operationAdvice: '中性',
          createdAt: `${todayInShanghai}T09:20:00`,
        }],
      });
      await aaplHistoryPromise;
    });

    const readyRow = await screen.findByRole('button', { name: '打开 AAPL 最新分析详情' });
    fireEvent.click(readyRow);
    await waitFor(() => {
      expect(historyApi.getDetail).toHaveBeenCalledWith(12);
    });
  });

  it('keeps watchlist fallback rows loading while stock-bar refresh has failed but history lookup is still pending', async () => {
    let resolveAaplHistory!: (response: Awaited<ReturnType<typeof historyApi.getList>>) => void;
    const aaplHistoryPromise = new Promise<Awaited<ReturnType<typeof historyApi.getList>>>((resolve) => {
      resolveAaplHistory = resolve;
    });

    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['AAPL']);
    vi.mocked(historyApi.getStockBarList).mockRejectedValue(new Error('stock-bar unavailable'));
    vi.mocked(historyApi.getList).mockImplementation((params: { stockCode?: string; limit?: number } = {}) => {
      if (params.stockCode === 'AAPL') {
        return aaplHistoryPromise;
      }

      return Promise.resolve({
        total: 0,
        page: 1,
        limit: params.limit ?? 20,
        items: [],
      });
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));

    await waitFor(() => {
      expect(historyApi.getList).toHaveBeenCalledWith(
        { stockCode: 'AAPL', limit: 1 },
        { signal: expect.any(AbortSignal) },
      );
    });

    const loadingRow = await screen.findByRole('button', { name: '正在查找 AAPL 的最新分析详情' });
    expect(screen.getByLabelText('确认今日状态中')).toBeInTheDocument();
    fireEvent.click(loadingRow);

    expect(await screen.findByRole('alert')).toHaveTextContent('正在查找最新分析详情，请稍候。');
    expect(screen.queryByText('暂无分析详情，可先分析。')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '仅未分析' })).toBeDisabled();

    await act(async () => {
      resolveAaplHistory({
        total: 0,
        page: 1,
        limit: 1,
        items: [],
      });
      await aaplHistoryPromise;
    });

    expect(await screen.findByLabelText('今日状态未知')).toBeInTheDocument();
  });

  it('does not show no-detail feedback while a failed stock-bar refresh still has a pending fallback detail lookup', async () => {
    const todayInShanghai = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(new Date());
    let resolveAaplHistory!: (response: Awaited<ReturnType<typeof historyApi.getList>>) => void;
    const aaplHistoryPromise = new Promise<Awaited<ReturnType<typeof historyApi.getList>>>((resolve) => {
      resolveAaplHistory = resolve;
    });

    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['AAPL']);
    vi.mocked(historyApi.getStockBarList).mockRejectedValue(new Error('stock-bar unavailable'));
    vi.mocked(historyApi.getList).mockImplementation((params: { stockCode?: string; limit?: number } = {}) => {
      if (params.stockCode === 'AAPL') {
        return aaplHistoryPromise;
      }

      return Promise.resolve({
        total: 0,
        page: 1,
        limit: params.limit ?? 20,
        items: [],
      });
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue({
      meta: {
        id: 12,
        queryId: 'q-aapl',
        stockCode: 'AAPL',
        stockName: 'Apple',
        reportType: 'detailed',
        reportLanguage: 'zh',
        createdAt: `${todayInShanghai}T09:20:00`,
      },
      summary: {
        analysisSummary: 'Apple 分析摘要',
        operationAdvice: '继续观察',
        trendPrediction: '短线震荡',
        sentimentScore: 68,
      },
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    await waitFor(() => {
      expect(historyApi.getList).toHaveBeenCalledWith(
        { stockCode: 'AAPL', limit: 1 },
        { signal: expect.any(AbortSignal) },
      );
    });

    const loadingRow = await screen.findByRole('button', { name: '正在查找 AAPL 的最新分析详情' });
    fireEvent.click(loadingRow);

    expect(await screen.findByRole('alert')).toHaveTextContent('正在查找最新分析详情，请稍候。');
    expect(screen.queryByText('暂无分析详情，可先分析。')).not.toBeInTheDocument();

    await act(async () => {
      resolveAaplHistory({
        total: 1,
        page: 1,
        limit: 1,
        items: [{
          id: 12,
          queryId: 'q-aapl',
          stockCode: 'AAPL',
          stockName: 'Apple',
          reportType: 'detailed',
          sentimentScore: 68,
          operationAdvice: '中性',
          createdAt: `${todayInShanghai}T09:20:00`,
        }],
      });
      await aaplHistoryPromise;
    });

    expect(await screen.findByRole('button', {
      name: 'AAPL 的最新分析详情暂时无法确认，请稍后重试',
    })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '打开 AAPL 最新分析详情' })).not.toBeInTheDocument();
    expect(historyApi.getDetail).not.toHaveBeenCalled();
    expect(screen.getByLabelText('今日状态未知')).toBeInTheDocument();
  });

  it('retries a failed per-code lookup but keeps detail blocked while upstream state is unknown', async () => {
    let aaplLookupCount = 0;
    vi.mocked(systemConfigApi.getWatchlist)
      .mockResolvedValueOnce(['AAPL'])
      .mockRejectedValue(new Error('watchlist unavailable'));
    vi.mocked(historyApi.getStockBarList).mockRejectedValue(new Error('stock-bar unavailable'));
    vi.mocked(historyApi.getList).mockImplementation((params: { stockCode?: string; limit?: number } = {}) => {
      if (params.stockCode === 'AAPL') {
        aaplLookupCount += 1;
        if (aaplLookupCount === 1) {
          return Promise.reject(new Error('detail unavailable'));
        }
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 1,
          items: [{
            id: 12,
            queryId: 'q-aapl-recovered',
            stockCode: 'AAPL',
            stockName: 'Apple',
            reportType: 'detailed' as const,
            sentimentScore: 68,
            operationAdvice: 'neutral',
            createdAt: '2026-03-18T09:20:00+08:00',
          }],
        });
      }
      return Promise.resolve({
        total: 0,
        page: 1,
        limit: params.limit ?? 20,
        items: [],
      });
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    expect(await screen.findByRole('button', { name: 'AAPL 的最新分析详情暂时无法确认，请稍后重试' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '刷新自选股列表' }));

    await waitFor(() => expect(aaplLookupCount).toBe(2));
    expect(await screen.findByRole('button', {
      name: 'AAPL 的最新分析详情暂时无法确认，请稍后重试',
    })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '打开 AAPL 最新分析详情' })).not.toBeInTheDocument();
  });

  it('waits for stock-bar load before launching watchlist fallback lookups', async () => {
    let resolveStockBar!: (response: Awaited<ReturnType<typeof historyApi.getStockBarList>>) => void;
    const stockBarPromise = new Promise<Awaited<ReturnType<typeof historyApi.getStockBarList>>>((resolve) => {
      resolveStockBar = resolve;
    });

    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['AAPL']);
    vi.mocked(historyApi.getStockBarList).mockReturnValue(stockBarPromise);
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));

    expect(await screen.findByLabelText('确认今日状态中')).toBeInTheDocument();
    expect(
      vi.mocked(historyApi.getList).mock.calls.some(([params]) => params?.stockCode === 'AAPL'),
    ).toBe(false);

    await act(async () => {
      resolveStockBar({
        total: 0,
        items: [],
      });
      await stockBarPromise;
    });

    await waitFor(() => {
      expect(historyApi.getList).toHaveBeenCalledWith(
        { stockCode: 'AAPL', limit: 1 },
        { signal: expect.any(AbortSignal) },
      );
    });
  });

  it('keeps failed fallback history lookups out of pending submission', async () => {
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['AAPL']);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [{
        id: 11,
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed',
        sentimentScore: 72,
        operationAdvice: '观察',
        analysisCount: 2,
        lastAnalysisTime: '2026-03-18T22:00:00',
      }],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { stockCode?: string; limit?: number } = {}) => {
      if (params.stockCode === 'AAPL') {
        return Promise.reject(new Error('temporary history failure'));
      }

      return Promise.resolve({
        total: 0,
        page: 1,
        limit: params.limit ?? 20,
        items: [],
      });
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));

    expect(await screen.findByLabelText('今日状态未知')).toBeInTheDocument();
    const analyzePendingButton = screen.getByRole('button', { name: '仅未分析' });
    expect(analyzePendingButton).toBeDisabled();
    fireEvent.click(analyzePendingButton);
    expect(analysisApi.analyzeAsync).not.toHaveBeenCalled();
  });

  it('loads the Today ranking from paginated history instead of the capped stock bar', async () => {
    const todayInShanghai = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(new Date());
    const rangeStart = new Date(`${todayInShanghai}T12:00:00Z`);
    rangeStart.setUTCDate(rangeStart.getUTCDate() - 1);
    const rangeEnd = new Date(`${todayInShanghai}T12:00:00Z`);
    rangeEnd.setUTCDate(rangeEnd.getUTCDate() + 1);
    const startDate = rangeStart.toISOString().slice(0, 10);
    const endDate = rangeEnd.toISOString().slice(0, 10);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [{
        id: 11,
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed',
        sentimentScore: 72,
        operationAdvice: '观察',
        analysisCount: 2,
        lastAnalysisTime: `${todayInShanghai}T10:00:00`,
      }],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: {
      startDate?: string;
      endDate?: string;
      reportType?: string;
      page?: number;
      limit?: number;
    } = {}) => {
      if (params.startDate === startDate && params.endDate === endDate && params.limit === 100) {
        if (params.page === 1) {
          return Promise.resolve({
            total: 101,
            page: 1,
            limit: 100,
            items: Array.from({ length: 100 }, (_, index) => ({
              id: 31 + index,
              queryId: `q-today-${index}`,
              stockCode: index === 0 ? 'AAPL' : `T${index.toString().padStart(3, '0')}`,
              stockName: index === 0 ? 'Apple' : `Stock ${index}`,
              reportType: 'detailed' as const,
              sentimentScore: index === 0 ? 61 : 50,
              operationAdvice: '观察',
              createdAt: `${todayInShanghai}T09:${String(index % 60).padStart(2, '0')}:00`,
            })),
          });
        }

        return Promise.resolve({
          total: 101,
          page: 2,
          limit: 100,
          items: [{
            id: 32,
            queryId: 'q-nvda-today',
            stockCode: 'NVDA',
            stockName: 'NVIDIA',
            reportType: 'detailed' as const,
            sentimentScore: 93,
            operationAdvice: '买入',
            createdAt: `${todayInShanghai}T11:00:00`,
          }],
        });
      }

      return Promise.resolve({
        total: 0,
        page: params.page ?? 1,
        limit: params.limit ?? 20,
        items: [],
      });
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '今日' }));

    await waitFor(() => {
      expect(historyApi.getList).toHaveBeenCalledWith({
        startDate,
        endDate,
        page: 2,
        limit: 100,
      });
    });

    const highScoreButton = await screen.findByRole('button', { name: /NVIDIA/ });
    const lowerScoreButton = screen.getByRole('button', { name: /Apple/ });
    expect(highScoreButton).toBeInTheDocument();
    expect(
      highScoreButton.compareDocumentPosition(lowerScoreButton) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it('keeps the task panel collapsed after task stream updates', async () => {
    window.sessionStorage.setItem('dsa.home.taskPanelCollapsed', 'false');
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(analysisApi.getTasks).mockResolvedValue({
      total: 2,
      pending: 1,
      processing: 1,
      tasks: [
        {
          taskId: 'task-1',
          traceId: 'trace-1',
          stockCode: '600519',
          stockName: '贵州茅台',
          status: 'processing',
          progress: 35,
          message: '分析中',
          reportType: 'detailed',
          createdAt: '2026-06-08T08:00:00Z',
        },
        {
          taskId: 'task-2',
          stockCode: 'AAPL',
          stockName: 'Apple',
          status: 'pending',
          progress: 0,
          message: '等待中',
          reportType: 'detailed',
          createdAt: '2026-06-08T08:01:00Z',
        },
      ],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    const collapseButton = await screen.findByRole('button', { name: '折叠任务面板' });
    fireEvent.click(collapseButton);

    expect(await screen.findByTestId('task-panel-collapsed-summary')).toHaveTextContent('1 进行中');
    expect(screen.queryByTestId('task-panel-item')).not.toBeInTheDocument();

    const taskStreamOptions = vi.mocked(useTaskStream).mock.calls.at(-1)?.[0];
    act(() => {
      taskStreamOptions?.onTaskProgress?.({
        taskId: 'task-1',
        traceId: 'trace-1',
        stockCode: '600519',
        stockName: '贵州茅台',
        status: 'processing',
        progress: 72,
        message: '分析进度更新',
        reportType: 'detailed',
        createdAt: '2026-06-08T08:00:00Z',
      });
    });

    expect(await screen.findByRole('button', { name: '展开任务面板' })).toHaveAttribute('aria-expanded', 'false');
    expect(screen.getByTestId('task-panel-collapsed-summary')).toHaveTextContent('1 进行中');
    expect(screen.getByTestId('task-panel-collapsed-summary')).toHaveTextContent('1 等待中');
    expect(screen.queryByTestId('task-panel-item')).not.toBeInTheDocument();
  });

  it('keeps the task panel usable when sessionStorage access is blocked', async () => {
    const sessionGetItemSpy = vi.spyOn(window.sessionStorage, 'getItem').mockImplementation((key: string) => {
      if (key === 'dsa.home.taskPanelCollapsed') {
        throw new DOMException('Access denied', 'SecurityError');
      }
      return null;
    });
    const sessionSetItemSpy = vi.spyOn(window.sessionStorage, 'setItem').mockImplementation((key: string, value: string) => {
      void value;
      if (key === 'dsa.home.taskPanelCollapsed') {
        throw new DOMException('Access denied', 'SecurityError');
      }
    });
    try {
      vi.mocked(historyApi.getList).mockResolvedValue({
        total: 0,
        page: 1,
        limit: 20,
        items: [],
      });
      vi.mocked(analysisApi.getTasks).mockResolvedValue({
        total: 2,
        pending: 1,
        processing: 1,
        tasks: [
          {
            taskId: 'task-1',
            traceId: 'trace-1',
            stockCode: '600519',
            stockName: '贵州茅台',
            status: 'processing',
            progress: 35,
            message: '分析中',
            reportType: 'detailed',
            createdAt: '2026-06-08T08:00:00Z',
          },
          {
            taskId: 'task-2',
            stockCode: 'AAPL',
            stockName: 'Apple',
            status: 'pending',
            progress: 0,
            message: '等待中',
            reportType: 'detailed',
            createdAt: '2026-06-08T08:01:00Z',
          },
        ],
      });

      render(
        <MemoryRouter>
          <HomePage />
        </MemoryRouter>,
      );

      expect(await screen.findByTestId('task-panel-collapsed-summary')).toHaveTextContent('1 进行中');

      fireEvent.click(screen.getByRole('button', { name: '展开任务面板' }));

      expect(await screen.findByRole('button', { name: '折叠任务面板' })).toHaveAttribute('aria-expanded', 'true');
    } finally {
      sessionGetItemSpy.mockRestore();
      sessionSetItemSpy.mockRestore();
    }
  });

  it('keeps Shanghai-day records that fall on the previous server date', async () => {
    const todayInShanghai = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(new Date());
    const rangeStart = new Date(`${todayInShanghai}T12:00:00Z`);
    rangeStart.setUTCDate(rangeStart.getUTCDate() - 1);
    const rangeEnd = new Date(`${todayInShanghai}T12:00:00Z`);
    rangeEnd.setUTCDate(rangeEnd.getUTCDate() + 1);
    const startDate = rangeStart.toISOString().slice(0, 10);
    const endDate = rangeEnd.toISOString().slice(0, 10);

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockImplementation((params: {
      startDate?: string;
      endDate?: string;
      page?: number;
      limit?: number;
    } = {}) => {
      if (params.startDate === startDate && params.endDate === endDate) {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 100,
          items: [{
            id: 71,
            queryId: 'q-shanghai-boundary',
            stockCode: 'AAPL',
            stockName: 'Apple',
            reportType: 'detailed' as const,
            sentimentScore: 88,
            operationAdvice: '买入',
            createdAt: `${startDate}T16:30:00Z`,
          }],
        });
      }

      return Promise.resolve({
        total: 0,
        page: params.page ?? 1,
        limit: params.limit ?? 20,
        items: [],
      });
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '今日' }));

    expect(await screen.findByRole('button', { name: /Apple/ })).toBeInTheDocument();
  });

  it('shows an error instead of capped stock-bar fallback when Today ranking load fails', async () => {
    const todayInShanghai = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(new Date());
    const rangeStart = new Date(`${todayInShanghai}T12:00:00Z`);
    rangeStart.setUTCDate(rangeStart.getUTCDate() - 1);
    const rangeEnd = new Date(`${todayInShanghai}T12:00:00Z`);
    rangeEnd.setUTCDate(rangeEnd.getUTCDate() + 1);
    const startDate = rangeStart.toISOString().slice(0, 10);
    const endDate = rangeEnd.toISOString().slice(0, 10);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [{
        id: 11,
        stockCode: 'AAPL',
        stockName: 'Apple',
        reportType: 'detailed',
        sentimentScore: 72,
        operationAdvice: '观察',
        analysisCount: 2,
        lastAnalysisTime: `${todayInShanghai}T10:00:00`,
      }],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { startDate?: string; endDate?: string } = {}) => {
      if (params.startDate === startDate && params.endDate === endDate) {
        return Promise.reject(new Error('today history failed'));
      }

      return Promise.resolve({
        total: 0,
        page: 1,
        limit: 20,
        items: [],
      });
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '今日' }));

    expect(await screen.findByText('今日排行加载失败')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Apple/ })).not.toBeInTheDocument();
  });

  it('refreshes the Today ranking after a stock analysis task completes', async () => {
    const todayInShanghai = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(new Date());
    const rangeStart = new Date(`${todayInShanghai}T12:00:00Z`);
    rangeStart.setUTCDate(rangeStart.getUTCDate() - 1);
    const rangeEnd = new Date(`${todayInShanghai}T12:00:00Z`);
    rangeEnd.setUTCDate(rangeEnd.getUTCDate() + 1);
    const startDate = rangeStart.toISOString().slice(0, 10);
    const endDate = rangeEnd.toISOString().slice(0, 10);
    let taskCompleted = false;
    vi.mocked(historyApi.getStockBarList).mockImplementation(() => Promise.resolve({
      total: 1,
      items: [{
        id: taskCompleted ? 12 : 11,
        stockCode: taskCompleted ? 'NVDA' : 'AAPL',
        stockName: taskCompleted ? 'NVIDIA' : 'Apple',
        reportType: 'detailed',
        sentimentScore: taskCompleted ? 93 : 72,
        operationAdvice: taskCompleted ? '买入' : '观察',
        analysisCount: 1,
        lastAnalysisTime: `${todayInShanghai}T${taskCompleted ? '11' : '10'}:00:00`,
      }],
    }));
    vi.mocked(historyApi.getList).mockImplementation((params: {
      startDate?: string;
      endDate?: string;
      page?: number;
      limit?: number;
    } = {}) => {
      if (params.startDate === startDate && params.endDate === endDate) {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 100,
          items: [{
            id: taskCompleted ? 12 : 11,
            queryId: taskCompleted ? 'q-nvda-today' : 'q-aapl-today',
            stockCode: taskCompleted ? 'NVDA' : 'AAPL',
            stockName: taskCompleted ? 'NVIDIA' : 'Apple',
            reportType: 'detailed' as const,
            sentimentScore: taskCompleted ? 93 : 72,
            operationAdvice: taskCompleted ? '买入' : '观察',
            createdAt: `${todayInShanghai}T${taskCompleted ? '11' : '10'}:00:00`,
          }],
        });
      }

      return Promise.resolve({
        total: 0,
        page: params.page ?? 1,
        limit: params.limit ?? 20,
        items: [],
      });
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '今日' }));
    expect(await screen.findByRole('button', { name: /Apple/ })).toBeInTheDocument();

    const taskStreamOptions = vi.mocked(useTaskStream).mock.calls.at(-1)?.[0];
    expect(taskStreamOptions).toBeDefined();
    taskCompleted = true;
    act(() => {
      taskStreamOptions?.onTaskCompleted?.({
        taskId: 'task-nvda',
        stockCode: 'NVDA',
        stockName: 'NVIDIA',
        status: 'completed',
        progress: 100,
        reportType: 'detailed',
        createdAt: `${todayInShanghai}T10:59:00`,
        completedAt: `${todayInShanghai}T11:00:00`,
      });
    });

    expect(await screen.findByRole('button', { name: /NVIDIA/ })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Apple/ })).not.toBeInTheDocument();
  });

  it('refreshes the Today ranking when the dashboard becomes visible', async () => {
    const todayInShanghai = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(new Date());
    let refreshed = false;
    vi.mocked(historyApi.getList).mockImplementation((params: { startDate?: string } = {}) => {
      if (params.startDate) {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 100,
          items: [{
            id: refreshed ? 42 : 41,
            queryId: refreshed ? 'q-nvda-visible' : 'q-aapl-visible',
            stockCode: refreshed ? 'NVDA' : 'AAPL',
            stockName: refreshed ? 'NVIDIA' : 'Apple',
            reportType: 'detailed' as const,
            sentimentScore: refreshed ? 93 : 72,
            operationAdvice: refreshed ? '买入' : '观察',
            createdAt: `${todayInShanghai}T10:00:00`,
          }],
        });
      }

      return Promise.resolve({ total: 0, page: 1, limit: 20, items: [] });
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '今日' }));
    expect(await screen.findByRole('button', { name: /Apple/ })).toBeInTheDocument();

    refreshed = true;
    act(() => {
      Object.defineProperty(document, 'visibilityState', {
        configurable: true,
        value: 'visible',
      });
      document.dispatchEvent(new Event('visibilitychange'));
    });

    expect(await screen.findByRole('button', { name: /NVIDIA/ })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Apple/ })).not.toBeInTheDocument();
  });

  it('submits a watchlist in multiple chunks and reports the confirmed totals', async () => {
    configureWatchlistBatch(51);
    vi.mocked(analysisApi.analyzeAsync).mockImplementation(async ({ stockCodes = [] }) => ({
      accepted: stockCodes.map((stockCode, index) => ({
        taskId: `task-${stockCode}-${index}`,
        stockCode,
        status: 'pending' as const,
      })),
      duplicates: [],
      message: 'accepted',
    }));

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    const taskRefreshCallsBeforeSubmit = vi.mocked(analysisApi.getTasks).mock.calls.length;
    fireEvent.click(screen.getByRole('button', { name: '分析全部' }));

    expect(await screen.findByText('已提交 51 个任务，0 个正在运行')).toBeInTheDocument();
    expect(analysisApi.analyzeAsync).toHaveBeenCalledTimes(2);
    expect(vi.mocked(analysisApi.analyzeAsync).mock.calls[0]?.[0].stockCodes).toHaveLength(50);
    expect(vi.mocked(analysisApi.analyzeAsync).mock.calls[1]?.[0].stockCodes).toHaveLength(1);
    expect(vi.mocked(analysisApi.getTasks).mock.calls.length).toBeGreaterThan(taskRefreshCallsBeforeSubmit);
  });

  it('analyzes a watchlist with a legacy class share and removes a Yahoo preferred share', async () => {
    configureWatchlistBatch(0);
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['BRK-B', 'AAPL', 'BAC-PL']);
    vi.mocked(analysisApi.analyzeAsync).mockImplementation(async () => {
      const accepted = ['BRK.B', 'AAPL', 'BAC-PL'].map((stockCode) => ({
        taskId: `task-${stockCode}`,
        stockCode,
        status: 'pending' as const,
        progress: 0,
        reportType: 'detailed',
        createdAt: '2026-03-19T08:00:00Z',
      }));
      vi.mocked(analysisApi.getTasks).mockResolvedValue({
        total: accepted.length,
        pending: accepted.length,
        processing: 0,
        tasks: accepted,
      });
      return { accepted, duplicates: [], message: 'accepted' };
    });
    vi.mocked(systemConfigApi.removeFromWatchlist).mockResolvedValue(['BRK-B', 'AAPL']);

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    fireEvent.click(await screen.findByRole('button', { name: '分析全部' }));
    expect(await screen.findByText('已提交 3 个任务，0 个正在运行')).toBeInTheDocument();
    expect(screen.getByTestId('watchlist-row-BRK-B')).toHaveTextContent('任务等待中');
    expect(analysisApi.analyzeAsync).toHaveBeenCalledWith(expect.objectContaining({
      stockCodes: ['BRK-B', 'AAPL', 'BAC-PL'],
    }));

    fireEvent.click(screen.getByRole('button', { name: '从自选股移除 BAC-PL' }));
    await waitFor(() => expect(screen.queryByTestId('watchlist-row-BAC-PL')).not.toBeInTheDocument());
    expect(systemConfigApi.removeFromWatchlist).toHaveBeenCalledWith('BAC-PL');
    expect(screen.getByTestId('watchlist-row-BRK-B')).toBeInTheDocument();
    expect(screen.getByTestId('watchlist-row-AAPL')).toBeInTheDocument();
  });

  it('deduplicates index aliases while keeping the same-code stock in analyze-all (PR #2312)', async () => {
    stockIndexItems = [
      { canonicalCode: 'sh000016', displayCode: 'sh000016', aliases: ['000016.SH'], assetType: 'index' },
    ];
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['000016.SH', 'sh000016', '000016']);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 2,
      items: [
        {
          id: 71,
          stockCode: 'sh000016',
          stockName: '上证50',
          reportType: 'detailed',
          sentimentScore: 70,
          operationAdvice: '观察',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-19T09:00:00+08:00',
          assetType: 'index',
        },
        {
          id: 72,
          stockCode: '000016',
          stockName: '深康佳A',
          reportType: 'detailed',
          sentimentScore: 75,
          operationAdvice: '买入',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-19T09:00:00+08:00',
          assetType: 'stock',
        },
      ],
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(analysisApi.analyzeAsync).mockImplementation(async ({ stockCodes = [] }) => ({
      accepted: stockCodes.map((stockCode, index) => ({
        taskId: `task-${index}`,
        stockCode,
        status: 'pending' as const,
      })),
      duplicates: [],
      message: 'accepted',
    }));

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    fireEvent.click(await screen.findByRole('button', { name: '分析全部' }));

    await waitFor(() => expect(analysisApi.analyzeAsync).toHaveBeenCalledTimes(1));
    expect(vi.mocked(analysisApi.analyzeAsync).mock.calls[0]?.[0].stockCodes).toEqual([
      '000016.SH',
      '000016',
    ]);
  });

  it('reports partial watchlist submission and refreshes accepted tasks after a later chunk fails', async () => {
    configureWatchlistBatch(51);
    vi.mocked(analysisApi.analyzeAsync)
      .mockImplementationOnce(async ({ stockCodes = [] }) => ({
        accepted: stockCodes.slice(0, 45).map((stockCode, index) => ({
          taskId: `task-${stockCode}-${index}`,
          stockCode,
          status: 'pending' as const,
        })),
        duplicates: stockCodes.slice(45).map((stockCode, index) => ({
          stockCode,
          existingTaskId: `existing-${index}`,
          message: 'already running',
        })),
        message: 'accepted',
      }))
      .mockRejectedValueOnce(new Error('gateway timeout'));

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    const taskRefreshCallsBeforeSubmit = vi.mocked(analysisApi.getTasks).mock.calls.length;
    fireEvent.click(screen.getByRole('button', { name: '分析全部' }));

    const status = await screen.findByText(/已确认提交 45 个任务，5 个正在运行；另有 1 只未确认/);
    expect(status).toHaveTextContent('已停止后续提交并刷新任务列表');
    expect(status).toHaveTextContent('服务端访问外部依赖时超时');
    expect(analysisApi.analyzeAsync).toHaveBeenCalledTimes(2);
    expect(vi.mocked(analysisApi.getTasks).mock.calls.length).toBeGreaterThan(taskRefreshCallsBeforeSubmit);
  });

  it('stops when a successful batch response does not account for every requested stock', async () => {
    configureWatchlistBatch(51);
    vi.mocked(analysisApi.analyzeAsync).mockImplementationOnce(async ({ stockCodes = [] }) => ({
      accepted: stockCodes.slice(0, 40).map((stockCode, index) => ({
        taskId: `task-${stockCode}-${index}`,
        stockCode,
        status: 'pending' as const,
      })),
      duplicates: [],
      message: 'incomplete response',
    }));

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    const taskRefreshCallsBeforeSubmit = vi.mocked(analysisApi.getTasks).mock.calls.length;
    fireEvent.click(screen.getByRole('button', { name: '分析全部' }));

    const status = await screen.findByText(/已确认提交 40 个任务，0 个正在运行；另有 11 只未确认/);
    expect(status).toHaveTextContent('本组请求 50 只，仅确认 40 只');
    expect(analysisApi.analyzeAsync).toHaveBeenCalledTimes(1);
    expect(vi.mocked(analysisApi.getTasks).mock.calls.length).toBeGreaterThan(taskRefreshCallsBeforeSubmit);
  });

  it('refreshes the task list and reports a full failure when the first chunk fails', async () => {
    configureWatchlistBatch(51);
    vi.mocked(analysisApi.analyzeAsync).mockRejectedValueOnce(new Error('gateway timeout'));

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    const taskRefreshCallsBeforeSubmit = vi.mocked(analysisApi.getTasks).mock.calls.length;
    fireEvent.click(screen.getByRole('button', { name: '分析全部' }));

    expect(await screen.findByText(/服务端访问外部依赖时超时/)).toBeInTheDocument();
    expect(screen.queryByText(/已确认提交/)).not.toBeInTheDocument();
    expect(analysisApi.analyzeAsync).toHaveBeenCalledTimes(1);
    expect(vi.mocked(analysisApi.getTasks).mock.calls.length).toBeGreaterThan(taskRefreshCallsBeforeSubmit);
  });

  it('counts a single-stock duplicate as a confirmed running task', async () => {
    configureWatchlistBatch(1);
    vi.mocked(analysisApi.analyzeAsync).mockRejectedValueOnce(
      new DuplicateTaskError('T001', 'existing-task', 'T001 is already running'),
    );

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    fireEvent.click(screen.getByRole('button', { name: '分析全部' }));

    expect(await screen.findByText('已提交 0 个任务，1 个正在运行')).toBeInTheDocument();
    expect(analysisApi.analyzeAsync).toHaveBeenCalledTimes(1);
  });

  it('continues to the next chunk when a full chunk is accepted+duplicate+rejected', async () => {
    configureWatchlistBatch(51);
    vi.mocked(analysisApi.analyzeAsync)
      .mockImplementationOnce(async ({ stockCodes = [] }) => ({
        accepted: stockCodes.slice(0, 40).map((stockCode, index) => ({
          taskId: `task-${stockCode}-${index}`,
          stockCode,
          status: 'pending' as const,
        })),
        duplicates: stockCodes.slice(40, 45).map((stockCode, index) => ({
          stockCode,
          existingTaskId: `existing-${index}`,
          message: 'already running',
        })),
        rejected: stockCodes.slice(45).map((stockCode) => ({
          stockCode,
          message: 'unregistered CSI index',
        })),
        message: 'accepted',
      }))
      .mockImplementationOnce(async ({ stockCodes = [] }) => ({
        accepted: stockCodes.map((stockCode, index) => ({
          taskId: `task-${stockCode}-${index}`,
          stockCode,
          status: 'pending' as const,
        })),
        duplicates: [],
        message: 'accepted',
      }));

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    const taskRefreshCallsBeforeSubmit = vi.mocked(analysisApi.getTasks).mock.calls.length;
    fireEvent.click(screen.getByRole('button', { name: '分析全部' }));

    // 40 accepted + 5 duplicates + 5 rejected = 50 = full chunk, so the next
    // chunk is submitted (2 analyzeAsync calls), not reported as incomplete.
    expect(await screen.findByText(/已提交 41 个任务，5 个正在运行，5 个被拒绝/)).toBeInTheDocument();
    expect(analysisApi.analyzeAsync).toHaveBeenCalledTimes(2);
    expect(vi.mocked(analysisApi.getTasks).mock.calls.length).toBeGreaterThan(taskRefreshCallsBeforeSubmit);
  });

  it('keeps the daily date view read-only without delete entries (issue #1661)', async () => {
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getDaily).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [{
        id: 11,
        code: '600519',
        name: '贵州茅台',
        reportType: 'detailed',
        sentimentScore: 82,
        sentimentLabel: '极度乐观',
        operationAdvice: '持有',
        action: 'hold' as const,
        actionLabel: '持有',
        trendPrediction: null,
        isLatest: true,
        analysisCount: 1,
        createdAt: '2026-03-18T08:00:00Z',
      }],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    await screen.findByTestId('daily-history-row-11');
    // 维护者 spec 2：按日回看只读，不提供「删除该股票全部历史」等写操作入口
    expect(screen.queryByRole('button', { name: /删除 .* 历史记录/ })).not.toBeInTheDocument();
    expect(historyApi.deleteByCode).not.toHaveBeenCalled();
  });

  it('surfaces duplicate task warnings from dashboard submission', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(analysisApi.analyzeAsync).mockRejectedValue(
      new DuplicateTaskError('600519', 'task-1', '股票 600519 正在分析中'),
    );

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    const input = await screen.findByPlaceholderText('输入股票代码或名称，如 600519、贵州茅台、AAPL');
    fireEvent.change(input, { target: { value: '600519' } });
    fireEvent.click(screen.getByRole('button', { name: '分析' }));

    await waitFor(() => {
      expect(screen.getByText(/股票 600519 正在分析中/)).toBeInTheDocument();
    });
    expect(screen.getByText(/股票 600519 正在分析中/).closest('[role="alert"]')).toBeInTheDocument();
  });

  it('dismisses the duplicate task banner when its close button is clicked', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    await screen.findByPlaceholderText('输入股票代码或名称，如 600519、贵州茅台、AAPL');

    act(() => {
      useStockPoolStore.setState({ duplicateError: '股票 600519 正在分析中，请等待完成' });
    });

    expect(screen.getByText(/股票 600519 正在分析中/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '关闭' }));

    expect(screen.queryByText(/股票 600519 正在分析中/)).not.toBeInTheDocument();
  });

  it('auto-dismisses the duplicate task banner after 5 seconds', async () => {
    vi.useFakeTimers();
    try {
      vi.mocked(historyApi.getList).mockResolvedValue({
        total: 0,
        page: 1,
        limit: 20,
        items: [],
      });

      render(
        <MemoryRouter>
          <HomePage />
        </MemoryRouter>,
      );

      await act(async () => {
        await Promise.resolve();
      });

      act(() => {
        useStockPoolStore.setState({ duplicateError: '股票 600519 正在分析中，请等待完成' });
      });

      expect(screen.getByText(/股票 600519 正在分析中/)).toBeInTheDocument();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(4999);
      });
      expect(screen.getByText(/股票 600519 正在分析中/)).toBeInTheDocument();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(1);
      });
      expect(screen.queryByText(/股票 600519 正在分析中/)).not.toBeInTheDocument();
    } finally {
      vi.runOnlyPendingTimers();
      vi.useRealTimers();
    }
  });

  it('restarts the auto-dismiss countdown when a duplicate task is triggered again', async () => {
    vi.useFakeTimers();
    try {
      vi.mocked(historyApi.getList).mockResolvedValue({
        total: 0,
        page: 1,
        limit: 20,
        items: [],
      });

      render(
        <MemoryRouter>
          <HomePage />
        </MemoryRouter>,
      );

      await act(async () => {
        await Promise.resolve();
      });

      act(() => {
        useStockPoolStore.setState({ duplicateError: '股票 600519 正在分析中，请等待完成' });
      });

      await act(async () => {
        await vi.advanceTimersByTimeAsync(4000);
      });
      expect(screen.getByText(/股票 600519 正在分析中/)).toBeInTheDocument();

      // Trigger the duplicate prompt again (the store clears then re-sets the message).
      act(() => {
        useStockPoolStore.setState({ duplicateError: null });
      });
      act(() => {
        useStockPoolStore.setState({ duplicateError: '股票 600519 正在分析中，请等待完成' });
      });

      // 4s after the restart: still within the fresh 5s window because the countdown reset.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(4000);
      });
      expect(screen.getByText(/股票 600519 正在分析中/)).toBeInTheDocument();

      // Crossing the fresh 5s threshold finally closes the banner.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(screen.queryByText(/股票 600519 正在分析中/)).not.toBeInTheDocument();
    } finally {
      vi.runOnlyPendingTimers();
      vi.useRealTimers();
    }
  });

  it('submits market review from the home toolbar', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
      status: 'accepted',
      sendNotification: true,
      message: '大盘复盘任务已提交',
      region: 'cn',
      taskId: 'task-1',
    });
    vi.mocked(analysisApi.getStatus).mockResolvedValue({
      taskId: 'task-1',
      status: 'completed',
      marketReviewReport: '市场复盘报告示例文本',
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    const regionSelector = await screen.findByRole('button', { name: '选择大盘复盘市场' });
    expect(regionSelector).toHaveTextContent('服务器默认');
    expect(regionSelector).not.toHaveTextContent('A 股');
    expect(systemConfigApi.getConfig).not.toHaveBeenCalled();

    fireEvent.click(await screen.findByRole('button', { name: '大盘复盘' }));

    await waitFor(() => {
      expect(analysisApi.triggerMarketReview).toHaveBeenCalledWith({
        sendNotification: true,
        regions: undefined,
      });
    });
    expect(await screen.findByText('大盘复盘已完成')).toBeInTheDocument();
    expect(await screen.findByText('市场复盘报告示例文本')).toBeInTheDocument();
    expect(analysisApi.getStatus).toHaveBeenCalledWith('task-1');
  });

  it('keeps a completed report when the final poll resolves after the attempt limit timer', async () => {
    let resolveFinalPoll!: (value: TaskStatus) => void;
    const finalPoll = new Promise<TaskStatus>((resolve) => {
      resolveFinalPoll = resolve;
    });

    vi.useFakeTimers();
    try {
      vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
      vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
        status: 'accepted',
        sendNotification: true,
        message: '大盘复盘任务已提交',
        region: 'cn',
        taskId: 'task-final-poll',
      });
      vi.mocked(analysisApi.getStatus).mockImplementation(() => {
        if (vi.mocked(analysisApi.getStatus).mock.calls.length === 120) {
          return finalPoll;
        }
        return Promise.resolve({
          taskId: 'task-final-poll',
          status: 'processing',
          progress: 70,
          region: 'cn',
        });
      });

      render(
        <MemoryRouter>
          <HomePage />
        </MemoryRouter>,
      );
      await act(async () => {
        await Promise.resolve();
      });
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '大盘复盘' }));
        await Promise.resolve();
        await Promise.resolve();
      });

      for (let poll = 1; poll < 120; poll += 1) {
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2000);
        });
      }
      expect(analysisApi.getStatus).toHaveBeenCalledTimes(120);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      resolveFinalPoll({
        taskId: 'task-final-poll',
        status: 'completed',
        progress: 100,
        marketReviewReport: '临界轮询完成报告',
        region: 'cn',
      });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(screen.getByText('大盘复盘已完成')).toBeInTheDocument();
      expect(screen.getByText('临界轮询完成报告')).toBeInTheDocument();
      expect(screen.queryByText('大盘复盘超时')).not.toBeInTheDocument();
    } finally {
      vi.clearAllTimers();
      vi.useRealTimers();
    }
  });

  it('keeps waiting for a completed poll when an earlier final poll fails', async () => {
    let rejectPenultimatePoll!: (error: Error) => void;
    let resolveFinalPoll!: (value: TaskStatus) => void;
    const penultimatePoll = new Promise<TaskStatus>((_, reject) => {
      rejectPenultimatePoll = reject;
    });
    const finalPoll = new Promise<TaskStatus>((resolve) => {
      resolveFinalPoll = resolve;
    });

    vi.useFakeTimers();
    try {
      vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
      vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
        status: 'accepted',
        sendNotification: true,
        message: '大盘复盘任务已提交',
        region: 'cn',
        taskId: 'task-final-poll-after-error',
      });
      vi.mocked(analysisApi.getStatus).mockImplementation(() => {
        const callCount = vi.mocked(analysisApi.getStatus).mock.calls.length;
        if (callCount === 119) {
          return penultimatePoll;
        }
        if (callCount === 120) {
          return finalPoll;
        }
        return Promise.resolve({
          taskId: 'task-final-poll-after-error',
          status: 'processing',
          progress: 70,
          region: 'cn',
        });
      });

      render(
        <MemoryRouter>
          <HomePage />
        </MemoryRouter>,
      );
      await act(async () => {
        await Promise.resolve();
      });
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '大盘复盘' }));
        await Promise.resolve();
        await Promise.resolve();
      });

      for (let poll = 1; poll < 119; poll += 1) {
        await act(async () => {
          await vi.advanceTimersByTimeAsync(2000);
        });
      }
      expect(analysisApi.getStatus).toHaveBeenCalledTimes(119);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      expect(analysisApi.getStatus).toHaveBeenCalledTimes(120);

      await act(async () => {
        rejectPenultimatePoll(new Error('temporary status failure'));
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(screen.queryByText('大盘复盘超时')).not.toBeInTheDocument();

      resolveFinalPoll({
        taskId: 'task-final-poll-after-error',
        status: 'completed',
        progress: 100,
        marketReviewReport: '失败请求后的完成报告',
        region: 'cn',
      });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(screen.getByText('大盘复盘已完成')).toBeInTheDocument();
      expect(screen.getByText('失败请求后的完成报告')).toBeInTheDocument();
      expect(screen.queryByText('大盘复盘超时')).not.toBeInTheDocument();
    } finally {
      vi.clearAllTimers();
      vi.useRealTimers();
    }
  });

  it('displays polled market review stage message and falls back gracefully when message is absent', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
      status: 'accepted',
      sendNotification: true,
      message: '大盘复盘任务已提交',
      region: 'cn',
      taskId: 'task-stage-1',
    });
    vi.mocked(analysisApi.getStatus).mockResolvedValue({
      taskId: 'task-stage-1',
      status: 'processing',
      progress: 70,
      message: '正在调用大模型生成复盘报告（等待模型响应）...',
      region: 'cn',
    });

    const { unmount } = render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '大盘复盘' }));

    expect(await screen.findByText('大盘复盘进行中')).toBeInTheDocument();
    expect(
      await screen.findByText(
        '任务状态：processing（70%）· 正在调用大模型生成复盘报告（等待模型响应）...；实际市场：cn',
      ),
    ).toBeInTheDocument();

    unmount();

    vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
      status: 'accepted',
      sendNotification: true,
      message: '大盘复盘任务已提交',
      region: 'cn',
      taskId: 'task-stage-fallback',
    });
    vi.mocked(analysisApi.getStatus).mockResolvedValue({
      taskId: 'task-stage-fallback',
      status: 'processing',
      progress: 10,
      region: 'cn',
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '大盘复盘' }));

    expect(await screen.findByText('大盘复盘进行中')).toBeInTheDocument();
    expect(
      await screen.findByText('任务状态：processing（10%）；实际市场：cn'),
    ).toBeInTheDocument();
  });

  it('ignores out-of-order overlapping market review poll responses so progress never regresses (OR-COR-7b0e3e60)', async () => {
    const createDeferredStatus = () => {
      let resolve!: (value: TaskStatus) => void;
      const promise = new Promise<TaskStatus>((res) => {
        resolve = res;
      });
      return { promise, resolve };
    };

    vi.useFakeTimers();
    try {
      vi.mocked(historyApi.getList).mockResolvedValue({
        total: 0,
        page: 1,
        limit: 20,
        items: [],
      });
      vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
        status: 'accepted',
        sendNotification: true,
        message: '大盘复盘任务已提交',
        region: 'cn',
        taskId: 'task-ooo-progress',
      });

      const slowPoll58 = createDeferredStatus();
      const fastPoll70 = createDeferredStatus();
      vi.mocked(analysisApi.getStatus)
        .mockResolvedValueOnce({
          taskId: 'task-ooo-progress',
          status: 'processing',
          progress: 45,
          message: '正在获取行业板块与概念题材榜...',
          region: 'cn',
        })
        .mockReturnValueOnce(slowPoll58.promise)
        .mockReturnValueOnce(fastPoll70.promise);

      const { unmount } = render(
        <MemoryRouter>
          <HomePage />
        </MemoryRouter>,
      );

      await act(async () => {
        await Promise.resolve();
      });

      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '大盘复盘' }));
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(
        screen.getByText('任务状态：processing（45%）· 正在获取行业板块与概念题材榜...；实际市场：cn'),
      ).toBeInTheDocument();

      // Trigger poll #2 (58%, slow) then poll #3 (70%, fast) while poll #2 is still in flight.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      expect(analysisApi.getStatus).toHaveBeenCalledTimes(3);

      // Newer 70% response resolves first.
      await act(async () => {
        fastPoll70.resolve({
          taskId: 'task-ooo-progress',
          status: 'processing',
          progress: 70,
          message: '正在调用大模型生成复盘报告（等待模型响应）...',
          region: 'cn',
        });
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(
        screen.getByText('任务状态：processing（70%）· 正在调用大模型生成复盘报告（等待模型响应）...；实际市场：cn'),
      ).toBeInTheDocument();

      // Older 58% response resolves late -> must NOT regress progress or message.
      await act(async () => {
        slowPoll58.resolve({
          taskId: 'task-ooo-progress',
          status: 'processing',
          progress: 58,
          message: '正在检索市场资讯与热点新闻...',
          region: 'cn',
        });
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(
        screen.getByText('任务状态：processing（70%）· 正在调用大模型生成复盘报告（等待模型响应）...；实际市场：cn'),
      ).toBeInTheDocument();
      expect(screen.queryByText(/58%/)).not.toBeInTheDocument();

      unmount();
    } finally {
      vi.clearAllTimers();
      vi.useRealTimers();
    }
  });

  it('keeps completed market review report intact when a late processing poll resolves afterward (OR-COR-7b0e3e60)', async () => {
    const createDeferredStatus = () => {
      let resolve!: (value: TaskStatus) => void;
      const promise = new Promise<TaskStatus>((res) => {
        resolve = res;
      });
      return { promise, resolve };
    };

    vi.useFakeTimers();
    try {
      vi.mocked(historyApi.getList).mockResolvedValue({
        total: 0,
        page: 1,
        limit: 20,
        items: [],
      });
      vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
        status: 'accepted',
        sendNotification: true,
        message: '大盘复盘任务已提交',
        region: 'cn',
        taskId: 'task-late-after-complete',
      });

      const slowProcessingPoll = createDeferredStatus();
      const fastCompletedPoll = createDeferredStatus();
      vi.mocked(analysisApi.getStatus)
        .mockResolvedValueOnce({
          taskId: 'task-late-after-complete',
          status: 'processing',
          progress: 45,
          message: '正在获取行业板块与概念题材榜...',
          region: 'cn',
        })
        .mockReturnValueOnce(slowProcessingPoll.promise)
        .mockReturnValueOnce(fastCompletedPoll.promise);

      const { unmount } = render(
        <MemoryRouter>
          <HomePage />
        </MemoryRouter>,
      );

      await act(async () => {
        await Promise.resolve();
      });

      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '大盘复盘' }));
        await Promise.resolve();
        await Promise.resolve();
      });

      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });

      await act(async () => {
        fastCompletedPoll.resolve({
          taskId: 'task-late-after-complete',
          status: 'completed',
          progress: 100,
          marketReviewReport: '最终大盘复盘报告正文',
          region: 'cn',
        });
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(screen.getByText('大盘复盘已完成')).toBeInTheDocument();
      expect(screen.getByText('最终大盘复盘报告正文')).toBeInTheDocument();

      // Late processing poll resolves after completion -> must NEVER clear report or overwrite notice.
      await act(async () => {
        slowProcessingPoll.resolve({
          taskId: 'task-late-after-complete',
          status: 'processing',
          progress: 58,
          message: '正在检索市场资讯与热点新闻...',
          region: 'cn',
        });
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(screen.getByText('大盘复盘已完成')).toBeInTheDocument();
      expect(screen.getByText('最终大盘复盘报告正文')).toBeInTheDocument();
      expect(screen.queryByText(/58%/)).not.toBeInTheDocument();

      unmount();
    } finally {
      vi.clearAllTimers();
      vi.useRealTimers();
    }
  });

  it('localizes Chinese backend market review stage messages into English when UI language is en (OR-COM-6c19fb80)', async () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');
    try {
      vi.mocked(historyApi.getList).mockResolvedValue({
        total: 0,
        page: 1,
        limit: 20,
        items: [],
      });
      vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
        status: 'accepted',
        sendNotification: true,
        message: '大盘复盘任务已提交',
        region: 'cn',
        taskId: 'task-i18n-single',
      });
      vi.mocked(analysisApi.getStatus).mockResolvedValue({
        taskId: 'task-i18n-single',
        status: 'processing',
        progress: 70,
        message: '正在生成复盘文字，请等待模型返回',
        region: 'cn',
      });

      const { unmount } = render(
        <UiLanguageProvider>
          <MemoryRouter>
            <HomePage />
          </MemoryRouter>
        </UiLanguageProvider>,
      );

      fireEvent.click(await screen.findByRole('button', { name: 'Market review' }));

      expect(await screen.findByText('Market review in progress')).toBeInTheDocument();
      expect(
        await screen.findByText(
          'Task status: processing (70%) · Generating market review via LLM (waiting for model response)...; effective region: cn',
        ),
      ).toBeInTheDocument();
      expect(screen.queryByText(/正在生成复盘文字/)).not.toBeInTheDocument();

      unmount();

      vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
        status: 'accepted',
        sendNotification: true,
        message: '大盘复盘任务已提交',
        region: 'cn,us',
        taskId: 'task-i18n-multi',
      });
      vi.mocked(analysisApi.getStatus).mockResolvedValue({
        taskId: 'task-i18n-multi',
        status: 'processing',
        progress: 22,
        message: '[A股] 正在获取主要指数行情',
        region: 'cn,us',
      });

      render(
        <UiLanguageProvider>
          <MemoryRouter>
            <HomePage />
          </MemoryRouter>
        </UiLanguageProvider>,
      );

      fireEvent.click(await screen.findByRole('button', { name: 'Market review' }));

      expect(
        await screen.findByText(
          'Task status: processing (22%) · [A-shares] Fetching major market indices...; effective region: cn,us',
        ),
      ).toBeInTheDocument();
      expect(screen.queryByText(/正在获取主要指数行情/)).not.toBeInTheDocument();
    } finally {
      window.localStorage.removeItem(UI_LANGUAGE_STORAGE_KEY);
    }
  });

  it('uses the current UI language for later market review polls after switching languages', async () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');
    try {
      vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
      vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
        status: 'accepted',
        sendNotification: true,
        message: '大盘复盘任务已提交',
        region: 'cn',
        taskId: 'task-i18n-switch',
      });
      vi.mocked(analysisApi.getStatus)
        .mockResolvedValueOnce({
          taskId: 'task-i18n-switch',
          status: 'processing',
          progress: 70,
          message: '正在生成复盘文字，请等待模型返回',
          region: 'cn',
        })
        .mockResolvedValueOnce({
          taskId: 'task-i18n-switch',
          status: 'processing',
          progress: 72,
          message: '正在生成复盘文字，请等待模型返回',
          region: 'cn',
        });

      render(
        <UiLanguageProvider>
          <MemoryRouter>
            <UiLanguageToggle />
            <HomePage />
          </MemoryRouter>
        </UiLanguageProvider>,
      );

      fireEvent.click(await screen.findByRole('button', { name: '大盘复盘' }));
      expect(await screen.findByText(/任务状态：processing（70%）/)).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: /切换界面语言|Switch UI language/ }));
      expect(await screen.findByText(/Task status: processing \(72%\)/, {}, { timeout: 4000 })).toBeInTheDocument();
      expect(screen.queryByText(/任务状态：processing（72%）/)).not.toBeInTheDocument();
    } finally {
      window.localStorage.removeItem(UI_LANGUAGE_STORAGE_KEY);
    }
  });

  it('continues tracking the original market review when a duplicate submission is rejected', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(analysisApi.triggerMarketReview)
      .mockResolvedValueOnce({
        status: 'accepted',
        sendNotification: true,
        message: '大盘复盘任务已提交',
        region: 'cn',
        taskId: 'task-original',
      })
      .mockRejectedValueOnce(new Error('大盘复盘正在执行中，请稍后再试'));
    vi.mocked(analysisApi.getStatus)
      .mockResolvedValueOnce({
        taskId: 'task-original',
        status: 'processing',
        progress: 70,
        message: '正在生成复盘文字，请等待模型返回',
        region: 'cn',
      })
      .mockResolvedValueOnce({
        taskId: 'task-original',
        status: 'completed',
        progress: 100,
        marketReviewReport: '原任务最终报告',
        region: 'cn',
      });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '大盘复盘' }));
    expect(await screen.findByText('大盘复盘进行中')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '大盘复盘' }));
    await waitFor(() => expect(analysisApi.triggerMarketReview).toHaveBeenCalledTimes(2));

    expect(await screen.findByText('大盘复盘已完成')).toBeInTheDocument();
    expect(await screen.findByText('原任务最终报告')).toBeInTheDocument();
  });

  it('submits a one-time multi-market override without saving system config', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
      status: 'accepted',
      sendNotification: true,
      message: '大盘复盘任务已提交',
      region: 'cn,us',
      taskId: 'task-region',
    });
    vi.mocked(analysisApi.getStatus).mockResolvedValue({
      taskId: 'task-region',
      status: 'completed',
      marketReviewReport: '多市场复盘',
      marketReviewPayload: { kind: 'market_review', region: 'cn,us', sections: [] },
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '选择大盘复盘市场' }));
    fireEvent.click(screen.getByRole('checkbox', { name: /A 股/ }));
    fireEvent.click(screen.getByRole('checkbox', { name: /美股/ }));
    fireEvent.click(screen.getByRole('button', { name: '大盘复盘' }));

    await waitFor(() => {
      expect(analysisApi.triggerMarketReview).toHaveBeenCalledWith({
        sendNotification: true,
        regions: ['cn', 'us'],
      });
    });
    expect(systemConfigApi.getConfig).not.toHaveBeenCalled();
  });

  it('keeps report language unset when only the UI language is English', async () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValue({
      taskId: 'task-1',
      status: 'pending',
    });
    vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
      status: 'accepted',
      sendNotification: true,
      message: 'Market review task submitted',
      region: 'us',
      taskId: 'market-task-1',
    });
    vi.mocked(analysisApi.getStatus).mockResolvedValue({
      taskId: 'market-task-1',
      status: 'completed',
      marketReviewReport: 'Market review report',
      marketReviewPayload: {
        kind: 'market_review',
        language: 'en',
        title: 'Market review',
        sections: [],
      },
    });

    render(
      <UiLanguageProvider>
        <MemoryRouter>
          <HomePage />
        </MemoryRouter>
      </UiLanguageProvider>,
    );

    fireEvent.change(await screen.findByPlaceholderText('Enter a stock code or name, e.g. 600519, Kweichow Moutai, AAPL'), {
      target: { value: 'AAPL' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Analyze' }));
    fireEvent.click(screen.getByRole('button', { name: 'Market review' }));

    await waitFor(() => {
      expect(analysisApi.analyzeAsync).toHaveBeenCalled();
      expect(analysisApi.triggerMarketReview).toHaveBeenCalledWith({
        sendNotification: true,
        regions: undefined,
      });
    });
    expect(vi.mocked(analysisApi.analyzeAsync).mock.calls[0]?.[0]).not.toHaveProperty('reportLanguage');
  });

  it('uses the payload language for live market review controls', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
      status: 'accepted',
      sendNotification: true,
      message: 'Market review task submitted',
      region: 'us',
      taskId: 'task-1',
    });
    vi.mocked(analysisApi.getStatus).mockResolvedValue({
      taskId: 'task-1',
      status: 'completed',
      marketReviewReport: '# US Market Recap\n\n## Summary\n\nUS market review body',
      marketReviewPayload: {
        kind: 'market_review',
        region: 'us',
        language: 'en',
        title: 'US Market Recap',
        sections: [
          {
            key: 'summary',
            title: 'Summary',
            markdown: 'US market review body',
          },
        ],
      },
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '大盘复盘' }));

    expect(await screen.findByRole('button', { name: 'Copy Markdown Source' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Copy Plain Text' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '复制 Markdown 源码' })).not.toBeInTheDocument();
  });

  it('scrolls the dashboard to market review feedback after toolbar clicks', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [historyItem],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(historyReport);
    vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
      status: 'accepted',
      sendNotification: true,
      message: '大盘复盘任务已提交',
      region: 'cn',
      taskId: 'task-1',
    });
    vi.mocked(analysisApi.getStatus).mockResolvedValue({
      taskId: 'task-1',
      status: 'completed',
      marketReviewReport: '市场复盘报告示例文本',
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    await screen.findByText('趋势维持强势');
    const dashboardScroll = screen.getByTestId('home-dashboard-scroll');
    const scrollToMock = vi.fn(function scrollTo(this: HTMLElement, options?: ScrollToOptions) {
      if (typeof options?.top === 'number') {
        this.scrollTop = options.top;
      }
    });
    Object.defineProperty(dashboardScroll, 'scrollTo', {
      configurable: true,
      value: scrollToMock,
    });
    dashboardScroll.scrollTop = 480;

    fireEvent.click(screen.getByRole('button', { name: '大盘复盘' }));

    await waitFor(() => {
      expect(scrollToMock).toHaveBeenCalledWith({ top: 0, behavior: 'smooth' });
    });
    expect(dashboardScroll.scrollTop).toBe(0);
    expect(await screen.findByText('大盘复盘已完成')).toBeInTheDocument();
  });

  it('keeps market review results in the main dashboard scroll area', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
      status: 'accepted',
      sendNotification: true,
      message: '大盘复盘任务已提交',
      region: 'cn',
      taskId: 'task-1',
    });
    vi.mocked(analysisApi.getStatus).mockResolvedValue({
      taskId: 'task-1',
      status: 'completed',
      marketReviewReport: [
        '# A股市场复盘',
        '',
        '> 市场情绪修复',
        '',
        '## 指数概览',
        '',
        '| 指数 | 表现 |',
        '| --- | --- |',
        '| 上证指数 | 震荡走强 |',
        '',
        '## 风险提示',
        '',
        '- 资金回流核心资产',
      ].join('\n'),
      marketReviewPayload: {
        kind: 'market_review',
        region: 'cn',
        title: 'A股市场复盘',
        breadth: {
          upCount: 3200,
          downCount: 1700,
          limitUpCount: 60,
          limitDownCount: 8,
          totalAmount: 9800,
          turnoverUnit: '亿',
        },
        indices: [
          {
            code: '000001',
            name: '上证指数',
            current: 3150.2,
            changePct: 0.62,
            high: 3168.4,
            low: 3120.8,
          },
        ],
        sections: [
          {
            key: 'index_overview',
            title: '指数概览',
            markdown: '| 指数 | 表现 |\n| --- | --- |\n| 上证指数 | 震荡走强 |',
          },
          {
            key: 'risk',
            title: '风险提示',
            markdown: '- 资金回流核心资产',
          },
        ],
      },
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '大盘复盘' }));

    const dashboardScroll = screen.getByTestId('home-dashboard-scroll');
    const marketReviewReport = await screen.findByTestId('market-review-report');
    expect(dashboardScroll).toContainElement(marketReviewReport);
    expect(marketReviewReport.className).not.toContain('max-h-64');
    expect(marketReviewReport.className).not.toContain('overflow-y-auto');
    expect(screen.getByRole('heading', { name: '结构化大盘数据' })).toBeInTheDocument();
    expect(screen.getByText('3200')).toBeInTheDocument();
    expect(screen.getByText('3150.20')).toBeInTheDocument();
    expect(marketReviewReport.querySelector('h2, h3')?.textContent).not.toBe('A股市场复盘');
    expect(screen.getByRole('heading', { name: '指数概览' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '风险提示' })).toBeInTheDocument();
    expect(screen.getAllByRole('table').length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByText('# A股市场复盘')).not.toBeInTheDocument();
    expect(screen.queryByText('开始分析')).not.toBeInTheDocument();
  });

  it('shows first-run setup gaps and links to settings', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(systemConfigApi.getSetupStatus).mockResolvedValue({
      isComplete: false,
      readyForSmoke: false,
      requiredMissingKeys: ['llm_primary', 'stock_list'],
      nextStepKey: 'llm_primary',
      checks: [
        {
          key: 'llm_primary',
          title: 'LLM 主渠道',
          category: 'ai_model',
          required: true,
          status: 'needs_action',
          message: '缺少主模型配置',
        },
        {
          key: 'stock_list',
          title: '自选股',
          category: 'base',
          required: true,
          status: 'needs_action',
          message: '缺少自选股',
        },
      ],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    expect(await screen.findByText('基础配置未完成')).toBeInTheDocument();
    expect(screen.getByText(/LLM 主渠道、自选股/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '去配置' }));
    expect(navigateMock).toHaveBeenCalledWith('/settings?category=ai_model');
  });

  it('navigates to chat with report context when asking a follow-up question', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [historyItem],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(historyReport);

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    const followUpButton = await screen.findByRole('button', { name: '追问 AI' });
    fireEvent.click(followUpButton);

    expect(navigateMock).toHaveBeenCalledWith(
      '/chat?stock=600519&name=%E8%B4%B5%E5%B7%9E%E8%8C%85%E5%8F%B0&recordId=1',
    );
  });

  it('opens and closes the mobile history drawer without changing dashboard styles', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });

    const { container } = render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    const trigger = await screen.findByRole('button', { name: '历史记录' });
    fireEvent.click(trigger);

    expect(container.querySelector('.page-drawer-overlay')).toBeTruthy();
    expect(container.querySelector('.dashboard-card')).toBeTruthy();

    fireEvent.click(container.querySelector('.fixed.inset-0.z-40') as HTMLElement);

    await waitFor(() => {
      expect(container.querySelector('.page-drawer-overlay')).toBeFalsy();
    });
  });

  it('keeps same-stock history range controls in empty result state and allows switching back', async () => {
    const staleReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        createdAt: '2020-01-01T08:00:00Z',
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [
        {
          id: 1,
          stockCode: '600519',
          stockName: '贵州茅台',
          reportType: 'detailed',
          sentimentScore: 58,
          operationAdvice: '继续观察买点',
          analysisCount: 2,
          lastAnalysisTime: '2026-03-21T08:00:00Z',
        },
      ],
    });

    vi.mocked(historyApi.getList).mockImplementation((params: { stockCode?: string; startDate?: string } = {}) => {
      if (!Object.prototype.hasOwnProperty.call(params, 'stockCode')) {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 20,
          items: [historyItem],
        });
      }

      return Promise.resolve({
        total: 0,
        page: 1,
        limit: 20,
        items: [],
      });
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(staleReport);

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    const historyTrendButton = await screen.findByRole('button', { name: '历史趋势' });
    fireEvent.click(historyTrendButton);

    const range30Button = await screen.findByRole('button', { name: '近30天' });
    fireEvent.click(range30Button);

    await waitFor(() => {
      expect(screen.getByText('暂无更多同股历史分析')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: '全部历史' })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: '全部历史' }));

    await waitFor(() => {
      expect(screen.queryByText('暂无更多同股历史分析')).not.toBeInTheDocument();
    });
    // issue #1661：历史区已由日期回看面板承载（StockBar 行内“2次”计数不再渲染）
    expect(screen.getByTestId('daily-history-panel')).toBeInTheDocument();

    const historyCalls = vi.mocked(historyApi.getList).mock.calls.filter((call) => call[0]?.stockCode === '600519');
    expect(historyCalls).toHaveLength(3);
    expect(historyCalls[1][0]).toHaveProperty('startDate');
    expect(historyCalls[2][0]).not.toHaveProperty('startDate');
  });

  it('renders active task panel content from dashboard state', async () => {
    const activeTask = {
      taskId: 'task-1',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'processing' as const,
      progress: 45,
      message: '正在抓取最新行情',
      reportType: 'detailed',
      createdAt: '2026-03-18T08:00:00Z',
    };
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(analysisApi.getTasks).mockResolvedValue({
      total: 1,
      pending: 0,
      processing: 1,
      tasks: [activeTask],
    });

    useStockPoolStore.setState({
      activeTasks: [activeTask],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    expect(await screen.findByText('分析任务')).toBeInTheDocument();
    expect(screen.getByText('正在抓取最新行情')).toBeInTheDocument();
  });

  it('excludes watchlist rows with active tasks from pending batch submissions', async () => {
    const activeTask = {
      taskId: 'task-600519',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'processing' as const,
      progress: 45,
      message: '正在抓取最新行情',
      reportType: 'detailed' as const,
      createdAt: '2026-03-18T08:00:00Z',
    };
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['600519', 'AAPL']);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 2,
      items: [
        {
          id: 11,
          stockCode: '600519',
          stockName: '贵州茅台',
          reportType: 'detailed',
          sentimentScore: 72,
          operationAdvice: '观察',
          analysisCount: 1,
          lastAnalysisTime: '2026-01-01T09:00:00+08:00',
        },
        {
          id: 12,
          stockCode: 'AAPL',
          stockName: 'Apple',
          reportType: 'detailed',
          sentimentScore: 68,
          operationAdvice: '中性',
          analysisCount: 1,
          lastAnalysisTime: '2026-01-01T09:20:00+08:00',
        },
      ],
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(analysisApi.getTasks).mockResolvedValue({
      total: 1,
      pending: 0,
      processing: 1,
      tasks: [activeTask],
    });
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValue({
      taskId: 'task-aapl',
      status: 'pending',
    });

    useStockPoolStore.setState({
      activeTasks: [activeTask],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));

    const analyzePendingButton = screen.getByRole('button', { name: '仅未分析' });
    expect(analyzePendingButton).toBeEnabled();
    fireEvent.click(analyzePendingButton);

    await waitFor(() => {
      expect(analysisApi.analyzeAsync).toHaveBeenCalledWith(expect.objectContaining({
        stockCodes: ['AAPL'],
      }));
    });
    expect(analysisApi.analyzeAsync).toHaveBeenCalledTimes(1);
    expect(vi.mocked(analysisApi.analyzeAsync).mock.calls[0]?.[0].stockCodes).not.toContain('600519');
  });

  it('triggers reanalyze for the current report even if the search input has other text', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [historyItem],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(historyReport);
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValue({
      taskId: 'task-re-1',
      status: 'pending',
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    // Wait for the report to load
    await screen.findByText('趋势维持强势');

    // Type something else in the search box
    const input = screen.getByPlaceholderText('输入股票代码或名称，如 600519、贵州茅台、AAPL');
    fireEvent.change(input, { target: { value: 'AAPL' } });

    // Click "Reanalyze"
    const reanalyzeButton = screen.getByRole('button', { name: '重新分析' });
    fireEvent.click(reanalyzeButton);

    // Verify that analyzeAsync is called with the report's stock code, not the search box text
    expect(analysisApi.analyzeAsync).toHaveBeenCalledWith(expect.objectContaining({
      stockCode: '600519',
      originalQuery: '600519',
      forceRefresh: true,
    }));
    expect(vi.mocked(analysisApi.analyzeAsync).mock.calls[0]?.[0]).not.toHaveProperty('reportLanguage');
  });

  it('passes the selected strategy when submitting stock analysis', async () => {
    vi.mocked(agentApi.getSkills).mockResolvedValue({
      default_skill_id: 'bull_trend',
      skills: [
        { id: 'bull_trend', name: '默认多头趋势', description: '趋势分析' },
        { id: 'growth_quality', name: '成长质量', description: '成长股分析' },
      ],
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValue({
      taskId: 'task-strategy-1',
      status: 'pending',
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '策略' }));
    fireEvent.click(screen.getByRole('menuitemradio', { name: /成长质量/ }));

    const input = screen.getByPlaceholderText('输入股票代码或名称，如 600519、贵州茅台、AAPL');
    fireEvent.change(input, { target: { value: '600519' } });
    fireEvent.click(screen.getByRole('button', { name: '分析' }));

    await waitFor(() => {
      expect(analysisApi.analyzeAsync).toHaveBeenCalledWith(expect.objectContaining({
        stockCode: '600519',
        skills: ['growth_quality'],
      }));
    });
  });

  it('renders built-in strategy names in English when the UI language is English', async () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');
    vi.mocked(agentApi.getSkills).mockResolvedValue({
      default_skill_id: 'bull_trend',
      skills: [
        { id: 'bull_trend', name: '默认多头趋势', description: '默认个股分析优先策略，识别多头排列、趋势延续与回踩低吸机会。' },
        { id: 'growth_quality', name: '成长质量', description: '结合收入利润增长、ROE、现金流和行业空间，识别高质量成长股与成长失速风险。' },
      ],
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });

    render(
      <UiLanguageProvider>
        <MemoryRouter>
          <HomePage />
        </MemoryRouter>
      </UiLanguageProvider>,
    );

    fireEvent.click(await screen.findByRole('button', { name: 'Strategy' }));
    expect(screen.getByRole('menuitemradio', { name: /Default Bull Trend/ })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('menuitemradio', { name: /Growth Quality/ }));

    expect(await screen.findByRole('button', { name: 'Growth Quality' })).toBeInTheDocument();
    expect(screen.queryByText('成长质量')).not.toBeInTheDocument();
    expect(screen.queryByText('默认多头趋势')).not.toBeInTheDocument();
  });

  it('supports keyboard navigation in the strategy menu', async () => {
    vi.mocked(agentApi.getSkills).mockResolvedValue({
      default_skill_id: 'bull_trend',
      skills: [
        { id: 'bull_trend', name: '默认多头趋势', description: '趋势分析' },
        { id: 'growth_quality', name: '成长质量', description: '成长股分析' },
      ],
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    const trigger = await screen.findByRole('button', { name: '策略' });
    fireEvent.keyDown(trigger, { key: 'ArrowDown' });

    const defaultOption = await screen.findByRole('menuitemradio', { name: /默认策略/ });
    await waitFor(() => {
      expect(defaultOption).toHaveFocus();
    });

    const menu = screen.getByRole('menu');
    fireEvent.keyDown(menu, { key: 'ArrowDown' });
    expect(screen.getByRole('menuitemradio', { name: /默认多头趋势/ })).toHaveFocus();

    fireEvent.keyDown(menu, { key: 'End' });
    expect(screen.getByRole('menuitemradio', { name: /成长质量/ })).toHaveFocus();

    fireEvent.keyDown(menu, { key: 'Escape' });
    await waitFor(() => {
      expect(screen.queryByRole('menu')).not.toBeInTheDocument();
    });
    expect(trigger).toHaveFocus();
  });

  it('renders market review history reports with a dedicated markdown view', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [marketReviewHistoryItem],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(marketReviewHistoryReport);
    vi.mocked(historyApi.getMarkdown).mockResolvedValue([
      '# 大盘复盘详情',
      '',
      '## 市场情绪与赚钱效应',
      '',
      '**赚钱效应** 改善',
      '',
      '## 行业/主题轮动',
      '',
      '| 方向 | 状态 |',
      '| --- | --- |',
      '| 半导体 | 轮动增强 |',
    ].join('\n'));

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    await screen.findByText('大盘复盘摘要');
    expect(screen.queryByRole('heading', { name: '大盘复盘详情' })).not.toBeInTheDocument();
    expect(await screen.findByRole('heading', { name: '市场情绪与赚钱效应' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '行业/主题轮动' })).toBeInTheDocument();
    expect(screen.getByText('赚钱效应')).toBeInTheDocument();
    expect(screen.getByRole('table')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '重新分析' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '追问 AI' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '重新复盘' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '历史趋势' })).toBeInTheDocument();
    expect(historyApi.getMarkdown).toHaveBeenCalledWith(marketReviewHistoryReport.meta.id);

    expect(analysisApi.analyzeAsync).not.toHaveBeenCalled();
    expect(navigateMock).not.toHaveBeenCalled();
  });

  it('clears live market review output when switching to a history report', async () => {
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 10,
          items: [marketReviewHistoryItem],
        });
      }
      return Promise.resolve({
        total: 1,
        page: 1,
        limit: 20,
        items: [historyItem],
      });
    });
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getDaily).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [{
        id: 1,
        code: '600519',
        name: '贵州茅台',
        reportType: 'detailed',
        sentimentScore: 82,
        sentimentLabel: '极度乐观',
        operationAdvice: '买入',
        action: 'buy' as const,
        actionLabel: '买入',
        trendPrediction: null,
        isLatest: true,
        analysisCount: 1,
        createdAt: '2026-03-18T08:00:00Z',
      }],
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 2) {
        return Promise.resolve(marketReviewHistoryReport);
      }
      return Promise.resolve(historyReport);
    });
    vi.mocked(historyApi.getMarkdown).mockResolvedValue([
      '# 大盘复盘详情',
      '',
      '## 市场情绪与赚钱效应',
      '',
      '**赚钱效应** 改善',
      '',
      '## 行业/主题轮动',
      '',
      '| 方向 | 状态 |',
      '| --- | --- |',
      '| 半导体 | 轮动增强 |',
    ].join('\n'));
    vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
      status: 'accepted',
      sendNotification: true,
      message: '大盘复盘任务已提交',
      region: 'cn',
      taskId: 'task-1',
    });
    vi.mocked(analysisApi.getStatus).mockResolvedValue({
      taskId: 'task-1',
      status: 'completed',
      marketReviewReport: '市场复盘报告示例文本',
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    await screen.findByText('趋势维持强势');

    fireEvent.click(screen.getByRole('button', { name: '大盘复盘' }));

    await waitFor(() => {
      expect(screen.getByText('大盘复盘已完成')).toBeInTheDocument();
      expect(screen.getByText('市场复盘报告示例文本')).toBeInTheDocument();
    });

    // issue #1661：从日期回看行切换到个股历史报告，实时大盘复盘输出被清除
    const dailyRow = await screen.findByTestId('daily-history-row-1');
    fireEvent.click(dailyRow);

    await waitFor(() => {
      expect(screen.queryByText('市场复盘报告示例文本')).not.toBeInTheDocument();
      expect(screen.queryByText('大盘复盘已完成')).not.toBeInTheDocument();
    });
    expect(await screen.findByText('趋势维持强势')).toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(1);
  });

  it('shows sample preview when setup is incomplete and hides quick-try chips', async () => {
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 0,
      items: [],
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(systemConfigApi.getSetupStatus).mockResolvedValue({
      isComplete: false,
      readyForSmoke: false,
      requiredMissingKeys: ['llm_primary'],
      nextStepKey: 'llm_primary',
      checks: [
        {
          key: 'llm_primary',
          title: 'LLM 主渠道',
          category: 'ai_model',
          required: true,
          status: 'needs_action',
          message: '缺少主模型配置',
        },
      ],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    const settingsButton = await screen.findByRole('button', { name: '前往系统设置' });
    expect(screen.queryByRole('button', { name: /600519/ })).not.toBeInTheDocument();

    fireEvent.click(settingsButton);
    expect(navigateMock).toHaveBeenCalledWith('/settings?category=ai_model');

    fireEvent.click(screen.getByRole('button', { name: '预览示例报告' }));
    expect(await screen.findByText('当前为内置示例报告（非实时行情）')).toBeInTheDocument();
    expect(screen.getByText('贵州茅台（示例报告）')).toBeInTheDocument();
    expect(vi.mocked(analysisApi.analyzeAsync)).not.toHaveBeenCalled();
    expect(vi.mocked(historyApi.getNews)).not.toHaveBeenCalled();
    expect(vi.mocked(historyApi.getDiagnostics)).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: '收起示例' }));
    expect(await screen.findByRole('button', { name: '预览示例报告' })).toBeInTheDocument();
  });

  it('triggers analysis from quick-try ticker chips including Taiwan .TW codes in empty state', async () => {
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 0,
      items: [],
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValue({
      taskId: 'quick-task-1',
      status: 'pending',
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    const tsmcChip = await screen.findByRole('button', { name: /2330\.TW\s*台积电/ });
    expect(screen.getByRole('button', { name: /600519\s*贵州茅台/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /hk00700\s*腾讯控股/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /AAPL\s*苹果/ })).toBeInTheDocument();

    fireEvent.click(tsmcChip);
    await waitFor(() => {
      expect(vi.mocked(analysisApi.analyzeAsync)).toHaveBeenCalledWith(
        expect.objectContaining({
          stockCode: '2330.TW',
          stockName: '台积电',
          originalQuery: '2330.TW',
          selectionSource: 'manual',
        }),
      );
    });
  });

  it('pre-fills stock query input from ?stock= query param without auto-submitting analysis', async () => {
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });

    render(
      <MemoryRouter initialEntries={['/?stock=600519']}>
        <HomePage />
      </MemoryRouter>,
    );

    const input = await screen.findByPlaceholderText(/输入股票代码/);
    await waitFor(() => expect((input as HTMLInputElement).value).toBe('600519'));
    expect(navigateMock).toHaveBeenCalledWith('/', { replace: true, state: null });
    expect(vi.mocked(analysisApi.analyzeAsync)).not.toHaveBeenCalled();
  });

  it('auto-selects matching saved report for ?stock= deep-link using canonical code matching', async () => {
    const tencentReport = {
      meta: {
        id: 22,
        queryId: 'q-22',
        stockCode: 'HK00700',
        stockName: '腾讯控股',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-19T08:00:00Z',
      },
      summary: {
        analysisSummary: '腾讯游戏与广告稳健增长',
        operationAdvice: '逢低布局',
        trendPrediction: '震荡上行',
        sentimentScore: 84,
      },
    };
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 2,
      items: [
        {
          id: 10,
          stockCode: '600519',
          stockName: '贵州茅台',
          reportType: 'detailed',
          sentimentScore: 78,
          operationAdvice: '持有',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-19T09:00:00+08:00',
        },
        {
          id: 22,
          stockCode: 'HK00700',
          stockName: '腾讯控股',
          reportType: 'detailed',
          sentimentScore: 84,
          operationAdvice: '买入',
          analysisCount: 2,
          lastAnalysisTime: '2026-03-19T08:00:00+08:00',
        },
      ],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      return Promise.resolve({
        total: 2,
        page: 1,
        limit: 20,
        items: [
          { ...historyItem, id: 10 },
          {
            id: 22,
            queryId: 'q-22',
            stockCode: 'HK00700',
            stockName: '腾讯控股',
            sentimentScore: 84,
            operationAdvice: '买入',
            createdAt: '2026-03-19T08:00:00Z',
          },
        ],
      });
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 22
        ? Promise.resolve(tencentReport)
        : Promise.resolve({ ...historyReport, meta: { ...historyReport.meta, id: recordId } })
    ));

    // Bare 5-digit "00700" canonicalizes to "HK00700" and must select record 22 over first item 10.
    render(
      <MemoryRouter initialEntries={['/?stock=00700']}>
        <HomePage />
      </MemoryRouter>,
    );

    const input = await screen.findByPlaceholderText(/输入股票代码/);
    await waitFor(() => expect((input as HTMLInputElement).value).toBe('00700'));
    expect(await screen.findByText('腾讯游戏与广告稳健增长')).toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(22);
    expect(vi.mocked(analysisApi.analyzeAsync)).not.toHaveBeenCalled();
  });

  it('does not cross-link an index deep-link (sh000016) to same-code stock (000016) when stock index load falls back', async () => {
    stockIndexItems = [];
    stockIndexFallback = true;
    stockIndexLoaded = false;

    const indexReport = {
      meta: {
        id: 32,
        queryId: 'q-idx-32',
        stockCode: 'sh000016',
        stockName: '上证50',
        assetType: 'index' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-19T08:00:00Z',
      },
      summary: {
        analysisSummary: '上证50权重企稳反弹',
        operationAdvice: '观望',
        trendPrediction: '震荡',
        sentimentScore: 68,
      },
    };
    const sameCodeStockReport = {
      meta: {
        id: 31,
        queryId: 'q-stk-31',
        stockCode: '000016',
        stockName: '*ST康佳A',
        assetType: 'stock' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-19T09:00:00Z',
      },
      summary: {
        analysisSummary: '康佳个股风险提示',
        operationAdvice: '卖出',
        trendPrediction: '看空',
        sentimentScore: 30,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 2,
      items: [
        {
          id: 31,
          stockCode: '000016',
          stockName: '*ST康佳A',
          assetType: 'stock',
          reportType: 'detailed',
          sentimentScore: 30,
          operationAdvice: '卖出',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-19T09:00:00+08:00',
        },
        {
          id: 32,
          stockCode: 'sh000016',
          stockName: '上证50',
          assetType: 'index',
          reportType: 'detailed',
          sentimentScore: 68,
          operationAdvice: '观望',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-19T08:00:00+08:00',
        },
      ],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string; stockCode?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      return Promise.resolve({
        total: 2,
        page: 1,
        limit: 20,
        items: [
          {
            id: 31,
            queryId: 'q-stk-31',
            stockCode: '000016',
            stockName: '*ST康佳A',
            assetType: 'stock',
            sentimentScore: 30,
            operationAdvice: '卖出',
            createdAt: '2026-03-19T09:00:00Z',
          },
          {
            id: 32,
            queryId: 'q-idx-32',
            stockCode: 'sh000016',
            stockName: '上证50',
            assetType: 'index',
            sentimentScore: 68,
            operationAdvice: '观望',
            createdAt: '2026-03-19T08:00:00Z',
          },
        ],
      });
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 32 ? Promise.resolve(indexReport) : Promise.resolve(sameCodeStockReport)
    ));

    render(
      <MemoryRouter initialEntries={['/?stock=sh000016']}>
        <HomePage />
      </MemoryRouter>,
    );

    expect(await screen.findByText('上证50权重企稳反弹')).toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(32);
  });

  it('refuses to open same-code stock (000016) for /?stock=sh000016 when index fallback has no index report', async () => {
    stockIndexItems = [];
    stockIndexFallback = true;
    stockIndexLoaded = false;

    const otherReport = {
      meta: {
        id: 40,
        queryId: 'q-40',
        stockCode: '600519',
        stockName: '贵州茅台',
        assetType: 'stock' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-19T10:00:00Z',
      },
      summary: {
        analysisSummary: '茅台默认首页报告',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 80,
      },
    };
    const stock000016Report = {
      meta: {
        id: 41,
        queryId: 'q-41',
        stockCode: '000016',
        stockName: '*ST康佳A',
        assetType: 'stock' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-19T09:00:00Z',
      },
      summary: {
        analysisSummary: '绝不应被上证50深链打开的股票报告',
        operationAdvice: '卖出',
        trendPrediction: '看空',
        sentimentScore: 25,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 2,
      items: [
        {
          id: 40,
          stockCode: '600519',
          stockName: '贵州茅台',
          assetType: 'stock',
          reportType: 'detailed',
          sentimentScore: 80,
          operationAdvice: '买入',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-19T10:00:00+08:00',
        },
        {
          id: 41,
          stockCode: '000016',
          stockName: '*ST康佳A',
          assetType: 'stock',
          reportType: 'detailed',
          sentimentScore: 25,
          operationAdvice: '卖出',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-19T09:00:00+08:00',
        },
      ],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string; stockCode?: string } = {}) => {
      if (params.reportType === 'market_review' || params.stockCode === 'sh000016') {
        return Promise.resolve({ total: 0, page: 1, limit: 1, items: [] });
      }
      return Promise.resolve({
        total: 2,
        page: 1,
        limit: 20,
        items: [
          { ...historyItem, id: 40, stockCode: '600519', stockName: '贵州茅台', assetType: 'stock' },
          { ...historyItem, id: 41, stockCode: '000016', stockName: '*ST康佳A', assetType: 'stock' },
        ],
      });
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 41 ? Promise.resolve(stock000016Report) : Promise.resolve(otherReport)
    ));

    render(
      <MemoryRouter initialEntries={['/?stock=sh000016']}>
        <HomePage />
      </MemoryRouter>,
    );

    expect(await screen.findByText('茅台默认首页报告')).toBeInTheDocument();
    await waitFor(() => {
      expect(vi.mocked(historyApi.getList)).toHaveBeenCalledWith(
        { stockCode: 'sh000016', limit: 1 },
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      );
    });
    expect(vi.mocked(historyApi.getDetail)).not.toHaveBeenCalledWith(41);
    expect(screen.queryByText('绝不应被上证50深链打开的股票报告')).not.toBeInTheDocument();
  });

  it('invalidates in-flight TSLA detail request when deep-link switches quickly AAPL -> TSLA -> AAPL', async () => {
    const aaplReport = {
      meta: {
        id: 101,
        queryId: 'q-aapl',
        stockCode: 'AAPL',
        stockName: 'Apple',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-19T09:00:00Z',
      },
      summary: {
        analysisSummary: '苹果主报告内容',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 86,
      },
    };
    const tslaReport = {
      meta: {
        id: 102,
        queryId: 'q-tsla',
        stockCode: 'TSLA',
        stockName: 'Tesla',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-19T08:00:00Z',
      },
      summary: {
        analysisSummary: '迟到的特斯拉报告不应覆盖苹果',
        operationAdvice: '持有',
        trendPrediction: '震荡',
        sentimentScore: 65,
      },
    };

    let resolveTslaDetail!: (report: typeof tslaReport) => void;
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 2,
      items: [
        {
          id: 101,
          stockCode: 'AAPL',
          stockName: 'Apple',
          reportType: 'detailed',
          sentimentScore: 86,
          operationAdvice: '买入',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-19T09:00:00+08:00',
        },
        {
          id: 102,
          stockCode: 'TSLA',
          stockName: 'Tesla',
          reportType: 'detailed',
          sentimentScore: 65,
          operationAdvice: '持有',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-19T08:00:00+08:00',
        },
      ],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      return Promise.resolve({
        total: 2,
        page: 1,
        limit: 20,
        items: [
          { ...historyItem, id: 101, stockCode: 'AAPL', stockName: 'Apple' },
          { ...historyItem, id: 102, stockCode: 'TSLA', stockName: 'Tesla' },
        ],
      });
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 102) {
        return new Promise((resolve) => {
          resolveTslaDetail = resolve;
        });
      }
      return Promise.resolve(aaplReport);
    });

    const dummyNavigator = {
      createHref: () => '/',
      go: vi.fn(),
      push: vi.fn(),
      replace: vi.fn(),
    };
    const { rerender } = render(
      <Router location={{ pathname: '/', search: '', hash: '', state: null, key: 'k-0' }} navigator={dummyNavigator}>
        <HomePage />
      </Router>,
    );

    expect(await screen.findByText('苹果主报告内容')).toBeInTheDocument();

    // Jump to TSLA (starts slow detail request 102)
    rerender(
      <Router location={{ pathname: '/', search: '?stock=TSLA', hash: '', state: null, key: 'k-1' }} navigator={dummyNavigator}>
        <HomePage />
      </Router>,
    );
    await waitFor(() => expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(102));

    // Jump back to AAPL before TSLA resolves
    rerender(
      <Router location={{ pathname: '/', search: '?stock=AAPL', hash: '', state: null, key: 'k-2' }} navigator={dummyNavigator}>
        <HomePage />
      </Router>,
    );
    const input = await screen.findByPlaceholderText(/输入股票代码/);
    await waitFor(() => expect((input as HTMLInputElement).value).toBe('AAPL'));

    // Late TSLA detail response must be discarded and NOT overwrite AAPL
    await act(async () => {
      resolveTslaDetail(tslaReport);
    });
    expect(screen.getByText('苹果主报告内容')).toBeInTheDocument();
    expect(screen.queryByText('迟到的特斯拉报告不应覆盖苹果')).not.toBeInTheDocument();
  });

  it('cancels pending deep-link when user selects a report from StockHistoryTrendDrawer or starts Market Review', async () => {
    const initialReport = {
      meta: {
        id: 201,
        queryId: 'q-201',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-19T09:00:00Z',
      },
      summary: {
        analysisSummary: '茅台当前报告',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 80,
      },
    };
    const trendReport = {
      meta: {
        id: 202,
        queryId: 'q-202',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-15T09:00:00Z',
      },
      summary: {
        analysisSummary: '趋势抽屉手选的历史报告',
        operationAdvice: '持有',
        trendPrediction: '震荡',
        sentimentScore: 72,
      },
    };
    const deepLinkReport = {
      meta: {
        id: 203,
        queryId: 'q-203',
        stockCode: 'AAPL',
        stockName: 'Apple',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-19T08:00:00Z',
      },
      summary: {
        analysisSummary: '不应劫持的苹果深链报告',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 88,
      },
    };

    // Part A: Trend drawer selection cancels pending deep-link while stock bar is still loading
    useStockPoolStore.setState({ selectedReport: initialReport });
    type StockBarListResult = Awaited<ReturnType<typeof historyApi.getStockBarList>>;
    let resolveStockBar!: (res: StockBarListResult) => void;
    vi.mocked(historyApi.getStockBarList).mockImplementation(
      () => new Promise<StockBarListResult>((resolve) => {
        resolveStockBar = resolve;
      }),
    );
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string; stockCode?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      if (params.stockCode === '600519') {
        return Promise.resolve({
          total: 2,
          page: 1,
          limit: 20,
          items: [
            { ...historyItem, id: 201, stockCode: '600519', stockName: '贵州茅台' },
            { ...historyItem, id: 202, stockCode: '600519', stockName: '贵州茅台', createdAt: '2026-03-15T09:00:00Z' },
          ],
        });
      }
      return Promise.resolve({
        total: 1,
        page: 1,
        limit: 20,
        items: [{ ...historyItem, id: 201, stockCode: '600519', stockName: '贵州茅台' }],
      });
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 202) return Promise.resolve(trendReport);
      if (recordId === 203) return Promise.resolve(deepLinkReport);
      return Promise.resolve(initialReport);
    });

    const { unmount } = render(
      <MemoryRouter initialEntries={['/?stock=AAPL']}>
        <HomePage />
      </MemoryRouter>,
    );

    // Open StockHistoryTrendDrawer and click report 202 while stock bar is still loading
    fireEvent.click(await screen.findByRole('button', { name: /历史趋势/ }));
    const reportButtons = await screen.findAllByRole('button', { name: '查看报告' });
    fireEvent.click(reportButtons[1]);
    expect(await screen.findByText('趋势抽屉手选的历史报告')).toBeInTheDocument();

    // Now stock bar resolves with AAPL (203); deep-link must stay cancelled
    await act(async () => {
      resolveStockBar({
        total: 2,
        items: [
          {
            id: 201,
            stockCode: '600519',
            stockName: '贵州茅台',
            reportType: 'detailed',
            sentimentScore: 80,
            operationAdvice: '买入',
            analysisCount: 2,
            lastAnalysisTime: '2026-03-19T09:00:00+08:00',
          },
          {
            id: 203,
            stockCode: 'AAPL',
            stockName: 'Apple',
            reportType: 'detailed',
            sentimentScore: 88,
            operationAdvice: '买入',
            analysisCount: 1,
            lastAnalysisTime: '2026-03-19T08:00:00+08:00',
          },
        ],
      });
    });
    expect(screen.getByText('趋势抽屉手选的历史报告')).toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).not.toHaveBeenCalledWith(203);
    unmount();

    // Part B: Starting Market Review cancels pending deep-link so feedback/polling is preserved
    useStockPoolStore.getState().resetDashboardState();
    vi.mocked(historyApi.getDetail).mockClear();
    let resolveStockBarB!: (res: StockBarListResult) => void;
    vi.mocked(historyApi.getStockBarList).mockImplementation(
      () => new Promise<StockBarListResult>((resolve) => {
        resolveStockBarB = resolve;
      }),
    );
    vi.mocked(analysisApi.triggerMarketReview).mockResolvedValue({
      taskId: 'mr-task-1',
      status: 'accepted',
      message: 'Market review queued',
      region: 'cn',
      sendNotification: true,
    });
    vi.mocked(analysisApi.getStatus).mockResolvedValue({
      taskId: 'mr-task-1',
      status: 'processing',
      progress: 35,
      message: 'Collecting market stats',
    });

    render(
      <MemoryRouter initialEntries={['/?stock=AAPL']}>
        <HomePage />
      </MemoryRouter>,
    );

    const marketReviewBtn = await screen.findByRole('button', { name: '大盘复盘' });
    fireEvent.click(marketReviewBtn);
    await waitFor(() => expect(vi.mocked(analysisApi.triggerMarketReview)).toHaveBeenCalledTimes(1));
    expect(await screen.findByText(/35%/)).toBeInTheDocument();

    await act(async () => {
      resolveStockBarB({
        total: 1,
        items: [
          {
            id: 203,
            stockCode: 'AAPL',
            stockName: 'Apple',
            reportType: 'detailed',
            sentimentScore: 88,
            operationAdvice: '买入',
            analysisCount: 1,
            lastAnalysisTime: '2026-03-19T08:00:00+08:00',
          },
        ],
      });
    });
    expect(screen.getByText(/35%/)).toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).not.toHaveBeenCalledWith(203);
  });

  it('waits for stock-bar refresh instead of selecting stale cached report and falls back to per-code lookup for reports outside 90d window', async () => {
    const staleAaplReport = {
      meta: {
        id: 301,
        queryId: 'q-aapl-old',
        stockCode: 'AAPL',
        stockName: 'Apple',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-02-01T08:00:00Z',
      },
      summary: {
        analysisSummary: '旧缓存中的苹果报告',
        operationAdvice: '观望',
        trendPrediction: '震荡',
        sentimentScore: 60,
      },
    };
    const freshAaplReport = {
      meta: {
        id: 302,
        queryId: 'q-aapl-new',
        stockCode: 'AAPL',
        stockName: 'Apple',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-19T08:00:00Z',
      },
      summary: {
        analysisSummary: '刷新后的最新苹果报告',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 90,
      },
    };

    // Seed stale cached stockBarItems before HomePage remounts with ?stock=AAPL
    useStockPoolStore.setState({
      stockBarItems: [
        {
          id: 301,
          stockCode: 'AAPL',
          stockName: 'Apple',
          reportType: 'detailed',
          sentimentScore: 60,
          operationAdvice: '观望',
          analysisCount: 1,
          lastAnalysisTime: '2026-02-01T08:00:00+08:00',
        },
      ],
    });
    type StockBarListResult = Awaited<ReturnType<typeof historyApi.getStockBarList>>;
    let resolveFreshStockBar!: (res: StockBarListResult) => void;
    vi.mocked(historyApi.getStockBarList).mockImplementation(
      () => new Promise<StockBarListResult>((resolve) => {
        resolveFreshStockBar = resolve;
      }),
    );
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      // Page 1 of history does not contain AAPL (beyond top 20)
      return Promise.resolve({
        total: 1,
        page: 1,
        limit: 20,
        items: [{ ...historyItem, id: 300, stockCode: '600519', stockName: '贵州茅台' }],
      });
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 301) return Promise.resolve(staleAaplReport);
      if (recordId === 302) return Promise.resolve(freshAaplReport);
      return Promise.resolve({ ...historyReport, meta: { ...historyReport.meta, id: recordId } });
    });

    const { unmount } = render(
      <MemoryRouter initialEntries={['/?stock=AAPL']}>
        <HomePage />
      </MemoryRouter>,
    );

    // Wait for initial history load to finish while stock bar is still loading
    await waitFor(() => expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(300));
    expect(vi.mocked(historyApi.getDetail)).not.toHaveBeenCalledWith(301);

    // Resolve fresh stock bar with newer AAPL report 302
    await act(async () => {
      resolveFreshStockBar({
        total: 1,
        items: [
          {
            id: 302,
            stockCode: 'AAPL',
            stockName: 'Apple',
            reportType: 'detailed',
            sentimentScore: 90,
            operationAdvice: '买入',
            analysisCount: 2,
            lastAnalysisTime: '2026-03-19T08:00:00+08:00',
          },
        ],
      });
    });
    expect(await screen.findByText('刷新后的最新苹果报告')).toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(302);
    expect(vi.mocked(historyApi.getDetail)).not.toHaveBeenCalledWith(301);
    unmount();

    // Part B: Report saved > 90 days ago (absent from both historyItems and stockBarItems)
    useStockPoolStore.getState().resetDashboardState();
    vi.mocked(historyApi.getDetail).mockClear();
    const oldSavedReport = {
      meta: {
        id: 405,
        queryId: 'q-old-405',
        stockCode: 'MSFT',
        stockName: 'Microsoft',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2025-10-01T08:00:00Z',
      },
      summary: {
        analysisSummary: '90天前保存的微软历史报告',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 83,
      },
    };
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string; stockCode?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      if (params.stockCode === 'MSFT') {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 1,
          items: [
            {
              id: 405,
              queryId: 'q-old-405',
              stockCode: 'MSFT',
              stockName: 'Microsoft',
              sentimentScore: 83,
              operationAdvice: '买入',
              createdAt: '2025-10-01T08:00:00Z',
            },
          ],
        });
      }
      return Promise.resolve({ total: 0, page: 1, limit: 20, items: [] });
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(oldSavedReport);

    render(
      <MemoryRouter initialEntries={['/?stock=MSFT']}>
        <HomePage />
      </MemoryRouter>,
    );

    expect(await screen.findByText('90天前保存的微软历史报告')).toBeInTheDocument();
    expect(vi.mocked(historyApi.getList)).toHaveBeenCalledWith(
      { stockCode: 'MSFT', limit: 1 },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(405);
  });

  it('filters strategies by quant category and keyword before submitting stock analysis', async () => {
    vi.mocked(agentApi.getSkills).mockResolvedValue({
      default_skill_id: 'bull_trend',
      skills: [
        { id: 'bull_trend', name: '默认多头趋势', description: '趋势分析', category: 'trend' },
        { id: 'bollinger_squeeze', name: '布林带收口突破', description: '布林缩口策略', category: 'quant' },
        { id: 'vcp_breakout', name: 'VCP 波动收敛突破', description: 'VCP 收敛策略', category: 'quant' },
        { id: 'growth_quality', name: '成长质量', description: '成长股分析', category: 'framework' },
      ],
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValue({
      taskId: 'task-quant-1',
      status: 'pending',
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '策略' }));

    const quantTab = screen.getByRole('button', { name: '量化因子 (2)' });
    fireEvent.click(quantTab);
    expect(screen.queryByRole('menuitemradio', { name: /成长质量/ })).not.toBeInTheDocument();
    expect(screen.getByRole('menuitemradio', { name: /布林带收口突破/ })).toBeInTheDocument();

    const searchInput = screen.getByRole('textbox', { name: '搜索分析策略' });
    fireEvent.change(searchInput, { target: { value: 'VCP' } });
    expect(screen.queryByRole('menuitemradio', { name: /布林带收口突破/ })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('menuitemradio', { name: /VCP 波动收敛突破/ }));
    expect(screen.queryByRole('menu')).not.toBeInTheDocument();

    const input = screen.getByPlaceholderText(/输入股票代码/);
    fireEvent.change(input, { target: { value: '600519' } });
    fireEvent.click(screen.getByRole('button', { name: '分析' }));

    await waitFor(() => {
      expect(analysisApi.analyzeAsync).toHaveBeenCalledWith(expect.objectContaining({
        stockCode: '600519',
        skills: ['vcp_breakout'],
      }));
    });
  });

  it('re-localizes rendered inputError and duplicateError banners immediately when switching UI language (OR-COR-2f91c84a)', async () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(analysisApi.analyzeAsync).mockRejectedValueOnce(new DuplicateTaskError('600519', 'task-dup-ui'));

    try {
      render(
        <MemoryRouter>
          <UiLanguageProvider>
            <UiLanguageToggle />
            <HomePage />
          </UiLanguageProvider>
        </MemoryRouter>,
      );

      const input = await screen.findByPlaceholderText(/输入股票代码/);
      fireEvent.change(input, { target: { value: '   ' } });
      fireEvent.click(screen.getByRole('button', { name: '分析' }));
      expect(await screen.findByText('请输入股票代码')).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: /切换界面语言|Switch UI language/ }));
      expect(await screen.findByText('Please enter a stock code')).toBeInTheDocument();
      expect(screen.queryByText('请输入股票代码')).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: /切换界面语言|Switch UI language/ }));
      expect(await screen.findByText('请输入股票代码')).toBeInTheDocument();

      fireEvent.change(input, { target: { value: '600519' } });
      fireEvent.click(screen.getByRole('button', { name: '分析' }));
      expect(await screen.findByText('股票 600519 正在分析中，请等待完成')).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: /切换界面语言|Switch UI language/ }));
      expect(await screen.findByText('Stock 600519 is already being analyzed; please wait for it to finish')).toBeInTheDocument();
      expect(screen.queryByText('股票 600519 正在分析中，请等待完成')).not.toBeInTheDocument();
    } finally {
      window.localStorage.removeItem(UI_LANGUAGE_STORAGE_KEY);
    }
  });

  it('loads and highlights the exact evaluated historical report for /?stock=<code>&recordId=<id> instead of the latest report', async () => {
    const latestMoutaiReport = {
      meta: {
        id: 205,
        queryId: 'q-205',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-25T08:00:00Z',
      },
      summary: {
        analysisSummary: '茅台最新报告（不应被精确深链抢先加载）',
        operationAdvice: '持有',
        trendPrediction: '高位震荡',
        sentimentScore: 71,
      },
    };
    const evaluatedMoutaiReport = {
      meta: {
        id: 101,
        queryId: 'q-101',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-10T08:00:00Z',
      },
      summary: {
        analysisSummary: '回测命中的那份茅台历史快照 #101',
        operationAdvice: '买入',
        trendPrediction: '放量突破',
        sentimentScore: 88,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [
        {
          id: 205,
          stockCode: '600519',
          stockName: '贵州茅台',
          reportType: 'detailed',
          sentimentScore: 71,
          operationAdvice: '持有',
          analysisCount: 2,
          lastAnalysisTime: '2026-03-25T16:00:00+08:00',
        },
      ],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      return Promise.resolve({
        total: 2,
        page: 1,
        limit: 20,
        items: [
          { ...historyItem, id: 205, createdAt: '2026-03-25T08:00:00Z', sentimentScore: 71 },
          { ...historyItem, id: 101, createdAt: '2026-03-10T08:00:00Z', sentimentScore: 88 },
        ],
      });
    });
    vi.mocked(historyApi.getDaily).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 100,
      items: [
        {
          id: 205,
          code: '600519',
          name: '贵州茅台',
          sentimentScore: 71,
          operationAdvice: '持有',
          trendPrediction: '高位震荡',
          analysisCount: 1,
          isLatest: true,
          createdAt: '2026-03-25T16:00:00+08:00',
        },
        {
          id: 101,
          code: '600519',
          name: '贵州茅台',
          sentimentScore: 88,
          operationAdvice: '买入',
          trendPrediction: '放量突破',
          analysisCount: 1,
          isLatest: false,
          createdAt: '2026-03-10T16:00:00+08:00',
        },
      ],
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 101 ? Promise.resolve(evaluatedMoutaiReport) : Promise.resolve(latestMoutaiReport)
    ));

    render(
      <MemoryRouter initialEntries={['/?stock=600519&recordId=101']}>
        <HomePage />
      </MemoryRouter>,
    );

    const input = await screen.findByPlaceholderText(/输入股票代码/);
    await waitFor(() => expect((input as HTMLInputElement).value).toBe('600519'));
    expect(navigateMock).toHaveBeenCalledWith('/', { replace: true, state: null });
    expect(await screen.findByText('回测命中的那份茅台历史快照 #101')).toBeInTheDocument();
    expect(screen.queryByText('茅台最新报告（不应被精确深链抢先加载）')).not.toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(101);
    expect(screen.queryByTestId('deep-link-fallback-notice')).not.toBeInTheDocument();

    const exactRow = await screen.findByTestId('daily-history-row-101');
    const latestRow = screen.getByTestId('daily-history-row-205');
    expect(exactRow).toHaveAttribute('aria-pressed', 'true');
    expect(exactRow).toHaveClass('home-subpanel-selected');
    expect(latestRow).toHaveAttribute('aria-pressed', 'false');
    expect(latestRow).not.toHaveClass('home-subpanel-selected');
  });

  it('supports /?recordId=<id> without stock param and shows localized empty-state fallback on 404', async () => {
    const standaloneReport = {
      meta: {
        id: 77,
        queryId: 'q-77',
        stockCode: 'AAPL',
        stockName: 'Apple',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-12T08:00:00Z',
      },
      summary: {
        analysisSummary: '仅凭 recordId 打开的苹果历史快照',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 85,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [{ ...historyItem, id: 10, stockCode: '600519', stockName: '贵州茅台' }],
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 77) {
        return Promise.resolve(standaloneReport);
      }
      return Promise.reject({ response: { status: 404, data: { message: 'Not found' } } });
    });

    const { unmount } = render(
      <MemoryRouter initialEntries={['/?recordId=77']}>
        <HomePage />
      </MemoryRouter>,
    );

    expect(await screen.findByText('仅凭 recordId 打开的苹果历史快照')).toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(77);
    expect(screen.queryByTestId('deep-link-fallback-notice')).not.toBeInTheDocument();
    unmount();

    useStockPoolStore.getState().resetDashboardState();
    vi.mocked(historyApi.getDetail).mockClear();
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');

    try {
      render(
        <MemoryRouter initialEntries={['/?recordId=999']}>
          <UiLanguageProvider>
            <UiLanguageToggle />
            <HomePage />
          </UiLanguageProvider>
        </MemoryRouter>,
      );

      expect(await screen.findByText('无法加载历史报告 #999（可能已被删除）。')).toBeInTheDocument();
      expect(screen.getByText('开始分析')).toBeInTheDocument();
      expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledTimes(1);
      expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(999);

      fireEvent.click(screen.getByRole('button', { name: /切换界面语言|Switch UI language/ }));
      expect(
        await screen.findByText('Could not load historical report #999 (it may have been deleted).'),
      ).toBeInTheDocument();
    } finally {
      window.localStorage.removeItem(UI_LANGUAGE_STORAGE_KEY);
    }
  });

  it.each(['0', '-1', 'abc', '01', '1.5'])(
    'ignores invalid recordId=%s and preserves existing /?stock=<code> behavior identically',
    async (invalidRecordId) => {
      const latestReport = {
        meta: {
          id: 205,
          queryId: 'q-205',
          stockCode: '600519',
          stockName: '贵州茅台',
          reportType: 'detailed' as const,
          reportLanguage: 'zh' as const,
          createdAt: '2026-03-25T08:00:00Z',
        },
        summary: {
          analysisSummary: '非法 recordId 回退至茅台最新报告',
          operationAdvice: '买入',
          trendPrediction: '看多',
          sentimentScore: 81,
        },
      };

      vi.mocked(historyApi.getStockBarList).mockResolvedValue({
        total: 1,
        items: [
          {
            id: 205,
            stockCode: '600519',
            stockName: '贵州茅台',
            reportType: 'detailed',
            sentimentScore: 81,
            operationAdvice: '买入',
            analysisCount: 1,
            lastAnalysisTime: '2026-03-25T09:00:00+08:00',
          },
        ],
      });
      vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string } = {}) => {
        if (params.reportType === 'market_review') {
          return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
        }
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 20,
          items: [{ ...historyItem, id: 205 }],
        });
      });
      vi.mocked(historyApi.getDetail).mockResolvedValue(latestReport);

      render(
        <MemoryRouter initialEntries={[`/?stock=600519&recordId=${encodeURIComponent(invalidRecordId)}`]}>
          <HomePage />
        </MemoryRouter>,
      );

      expect(await screen.findByText('非法 recordId 回退至茅台最新报告')).toBeInTheDocument();
      expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(205);
      expect(screen.queryByTestId('deep-link-fallback-notice')).not.toBeInTheDocument();
    },
  );

  it('falls back to latest report for stock (or empty state if none) with localized notice when recordId returns 404', async () => {
    const latestMoutaiReport = {
      meta: {
        id: 205,
        queryId: 'q-205',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-25T08:00:00Z',
      },
      summary: {
        analysisSummary: '原快照已删后回退加载的茅台最新报告',
        operationAdvice: '持有',
        trendPrediction: '震荡',
        sentimentScore: 74,
      },
    };
    const unrelatedAaplReport = {
      meta: {
        id: 40,
        queryId: 'q-40',
        stockCode: 'AAPL',
        stockName: 'Apple',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-25T09:00:00Z',
      },
      summary: {
        analysisSummary: '绝不应在茅台回退空状态时显示的苹果报告',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 86,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [
        {
          id: 205,
          stockCode: '600519',
          stockName: '贵州茅台',
          reportType: 'detailed',
          sentimentScore: 74,
          operationAdvice: '持有',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-25T16:00:00+08:00',
        },
      ],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      return Promise.resolve({
        total: 1,
        page: 1,
        limit: 20,
        items: [{ ...historyItem, id: 205 }],
      });
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 205) {
        return Promise.resolve(latestMoutaiReport);
      }
      return Promise.reject({ response: { status: 404, data: { message: 'Record deleted' } } });
    });

    const { unmount } = render(
      <MemoryRouter initialEntries={['/?stock=600519&recordId=999']}>
        <HomePage />
      </MemoryRouter>,
    );

    expect(
      await screen.findByText('无法加载历史报告 #999（可能已被删除），已回退至 600519 的最新报告。'),
    ).toBeInTheDocument();
    expect(await screen.findByText('原快照已删后回退加载的茅台最新报告')).toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(999);
    expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(205);
    unmount();

    // Part B: 600519 has NO remaining reports while AAPL (#40) exists in historyItems
    useStockPoolStore.getState().resetDashboardState();
    vi.mocked(historyApi.getDetail).mockClear();
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [
        {
          id: 40,
          stockCode: 'AAPL',
          stockName: 'Apple',
          reportType: 'detailed',
          sentimentScore: 86,
          operationAdvice: '买入',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-25T17:00:00+08:00',
        },
      ],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string; stockCode?: string } = {}) => {
      if (params.reportType === 'market_review' || params.stockCode === '600519') {
        return Promise.resolve({ total: 0, page: 1, limit: 1, items: [] });
      }
      return Promise.resolve({
        total: 1,
        page: 1,
        limit: 20,
        items: [{ ...historyItem, id: 40, stockCode: 'AAPL', stockName: 'Apple' }],
      });
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 40) {
        return Promise.resolve(unrelatedAaplReport);
      }
      return Promise.reject({ response: { status: 404, data: { message: 'Record deleted' } } });
    });

    try {
      render(
        <MemoryRouter initialEntries={['/?stock=600519&recordId=999']}>
          <UiLanguageProvider>
            <HomePage />
          </UiLanguageProvider>
        </MemoryRouter>,
      );

      expect(
        await screen.findByText(
          'Could not load historical report #999 (it may have been deleted), and no valid historical report was found for 600519.',
        ),
      ).toBeInTheDocument();
      await waitFor(() => {
        expect(vi.mocked(historyApi.getList)).toHaveBeenCalledWith(
          { stockCode: '600519', limit: 20 },
          expect.objectContaining({ signal: expect.any(AbortSignal) }),
        );
      });
      expect(screen.getByText('Start analysis')).toBeInTheDocument();
      expect(screen.queryByText('绝不应在茅台回退空状态时显示的苹果报告')).not.toBeInTheDocument();
      expect(vi.mocked(historyApi.getDetail)).not.toHaveBeenCalledWith(40);
    } finally {
      window.localStorage.removeItem(UI_LANGUAGE_STORAGE_KEY);
    }
  });

  it('accepts equivalent HK/US code aliases for recordId deep-links while blocking mismatched stocks and index/stock collisions', async () => {
    const hkReport = {
      meta: {
        id: 22,
        queryId: 'q-hk-22',
        stockCode: 'HK00700',
        stockName: '腾讯控股',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-10T08:00:00Z',
      },
      summary: {
        analysisSummary: '0700.HK 别名匹配的腾讯历史快照',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 86,
      },
    };
    const aaplReport = {
      meta: {
        id: 55,
        queryId: 'q-us-55',
        stockCode: 'AAPL',
        stockName: 'Apple',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-11T08:00:00Z',
      },
      summary: {
        analysisSummary: '小写 aapl 别名匹配的苹果历史快照',
        operationAdvice: '持有',
        trendPrediction: '震荡偏多',
        sentimentScore: 79,
      },
    };
    const reusedPkTslaReport = {
      meta: {
        id: 999,
        queryId: 'q-reused-999',
        stockCode: 'TSLA',
        stockName: 'Tesla',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-25T08:00:00Z',
      },
      summary: {
        analysisSummary: 'SQLite 主键复用后的特斯拉报告（严禁误展示）',
        operationAdvice: '卖出',
        trendPrediction: '看空',
        sentimentScore: 32,
      },
    };
    const latestMoutaiReport = {
      meta: {
        id: 205,
        queryId: 'q-205',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-24T08:00:00Z',
      },
      summary: {
        analysisSummary: '拦截主键复用后回退展示的茅台最新报告',
        operationAdvice: '买入',
        trendPrediction: '稳健',
        sentimentScore: 82,
      },
    };
    const sameDigitsBareStockReport = {
      meta: {
        id: 41,
        queryId: 'q-41',
        stockCode: '000016',
        stockName: '*ST康佳A',
        assetType: 'stock' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-19T08:00:00Z',
      },
      summary: {
        analysisSummary: '同数字个股 000016 报告（严禁被指数 sh000016 深链打开）',
        operationAdvice: '回避',
        trendPrediction: '看空',
        sentimentScore: 25,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 22) return Promise.resolve(hkReport);
      if (recordId === 55) return Promise.resolve(aaplReport);
      if (recordId === 999) return Promise.resolve(reusedPkTslaReport);
      if (recordId === 41) return Promise.resolve(sameDigitsBareStockReport);
      return Promise.resolve(latestMoutaiReport);
    });

    // 1. HK alias: /?stock=0700.HK&recordId=22 matches report.meta.stockCode === 'HK00700'
    const { unmount: unmountHk } = render(
      <MemoryRouter initialEntries={['/?stock=0700.HK&recordId=22']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(await screen.findByText('0700.HK 别名匹配的腾讯历史快照')).toBeInTheDocument();
    expect(screen.queryByTestId('deep-link-fallback-notice')).not.toBeInTheDocument();
    unmountHk();

    // 2. US case alias: /?stock=aapl&recordId=55 matches report.meta.stockCode === 'AAPL'
    useStockPoolStore.getState().resetDashboardState();
    const { unmount: unmountUs } = render(
      <MemoryRouter initialEntries={['/?stock=aapl&recordId=55']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(await screen.findByText('小写 aapl 别名匹配的苹果历史快照')).toBeInTheDocument();
    expect(screen.queryByTestId('deep-link-fallback-notice')).not.toBeInTheDocument();
    unmountUs();

    // 3. Reused PK mismatch: /?stock=600519&recordId=999 rejects TSLA (#999) and falls back to 600519 (#205)
    useStockPoolStore.getState().resetDashboardState();
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 2,
      items: [
        {
          id: 999,
          stockCode: 'TSLA',
          stockName: 'Tesla',
          reportType: 'detailed',
          sentimentScore: 32,
          operationAdvice: '卖出',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-25T16:00:00+08:00',
        },
        {
          id: 205,
          stockCode: '600519',
          stockName: '贵州茅台',
          reportType: 'detailed',
          sentimentScore: 82,
          operationAdvice: '买入',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-24T16:00:00+08:00',
        },
      ],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      return Promise.resolve({
        total: 2,
        page: 1,
        limit: 20,
        items: [
          { ...historyItem, id: 999, stockCode: 'TSLA', stockName: 'Tesla' },
          { ...historyItem, id: 205, stockCode: '600519', stockName: '贵州茅台' },
        ],
      });
    });

    const { unmount: unmountMismatch } = render(
      <MemoryRouter initialEntries={['/?stock=600519&recordId=999']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(
      await screen.findByText('历史报告 #999 的标的与 600519 不匹配，已拦截并回退至 600519 的最新报告。'),
    ).toBeInTheDocument();
    expect(await screen.findByText('拦截主键复用后回退展示的茅台最新报告')).toBeInTheDocument();
    expect(screen.queryByText('SQLite 主键复用后的特斯拉报告（严禁误展示）')).not.toBeInTheDocument();
    unmountMismatch();

    // 4. Index vs bare stock mismatch: /?stock=sh000016&recordId=41 rejects bare stock 000016 (#41)
    useStockPoolStore.getState().resetDashboardState();
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 1, items: [] });
    render(
      <MemoryRouter initialEntries={['/?stock=sh000016&recordId=41']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(
      await screen.findByText('历史报告 #41 的标的与 sh000016 不匹配（已拦截），且当前暂无 sh000016 的可用历史报告。'),
    ).toBeInTheDocument();
    expect(screen.queryByText('同数字个股 000016 报告（严禁被指数 sh000016 深链打开）')).not.toBeInTheDocument();
    expect(screen.getByText('开始分析')).toBeInTheDocument();
  });

  it('cancels in-flight recordId deep-link fetch on rapid URL switch or manual action without overwriting newer state', async () => {
    const slowTslaReport = {
      meta: {
        id: 102,
        queryId: 'q-tsla-102',
        stockCode: 'TSLA',
        stockName: 'Tesla',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-10T08:00:00Z',
      },
      summary: {
        analysisSummary: '迟到的特斯拉精确快照不应覆盖新选择',
        operationAdvice: '观望',
        trendPrediction: '震荡',
        sentimentScore: 60,
      },
    };
    const fastAaplReport = {
      meta: {
        id: 101,
        queryId: 'q-aapl-101',
        stockCode: 'AAPL',
        stockName: 'Apple',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-12T08:00:00Z',
      },
      summary: {
        analysisSummary: '后发起但先返回的苹果精确快照 #101',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 89,
      },
    };

    let resolveSlowTsla!: (report: typeof slowTslaReport) => void;
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 102) {
        return new Promise((resolve) => {
          resolveSlowTsla = resolve;
        });
      }
      return Promise.resolve(fastAaplReport);
    });

    const dummyNavigator = {
      createHref: () => '/',
      go: vi.fn(),
      push: vi.fn(),
      replace: vi.fn(),
    };
    const { rerender, unmount } = render(
      <Router
        location={{ pathname: '/', search: '?stock=TSLA&recordId=102', hash: '', state: null, key: 'rk-1' }}
        navigator={dummyNavigator}
      >
        <HomePage />
      </Router>,
    );

    await waitFor(() => expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(102));

    // Rapidly navigate to /?stock=AAPL&recordId=101 before 102 settles
    rerender(
      <Router
        location={{ pathname: '/', search: '?stock=AAPL&recordId=101', hash: '', state: null, key: 'rk-2' }}
        navigator={dummyNavigator}
      >
        <HomePage />
      </Router>,
    );

    expect(await screen.findByText('后发起但先返回的苹果精确快照 #101')).toBeInTheDocument();

    // Now slow 102 resolves; it must NOT overwrite AAPL #101 or show a mismatch banner
    await act(async () => {
      resolveSlowTsla(slowTslaReport);
    });
    expect(screen.getByText('后发起但先返回的苹果精确快照 #101')).toBeInTheDocument();
    expect(screen.queryByText('迟到的特斯拉精确快照不应覆盖新选择')).not.toBeInTheDocument();
    expect(screen.queryByTestId('deep-link-fallback-notice')).not.toBeInTheDocument();
    unmount();

    // Part B: Unmounting while getDetail(102) rejects with 404 leaves store completely clean
    useStockPoolStore.getState().resetDashboardState();
    let rejectSlow404!: (reason?: unknown) => void;
    vi.mocked(historyApi.getDetail).mockImplementationOnce(
      () => new Promise((_, reject) => {
        rejectSlow404 = reject;
      }),
    );

    const { unmount: unmountInFlight } = render(
      <MemoryRouter initialEntries={['/?stock=TSLA&recordId=102']}>
        <HomePage />
      </MemoryRouter>,
    );
    await waitFor(() => expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(102));
    unmountInFlight();

    await act(async () => {
      rejectSlow404({ response: { status: 404 } });
    });
    expect(useStockPoolStore.getState().selectedReport).toBeNull();
    expect(useStockPoolStore.getState().isLoadingReport).toBe(false);
    expect(useStockPoolStore.getState().error).toBeNull();
  });

  it('detects same-stock SQLite reused primary key via queryId/createdAt snapshot identity and shows localized warning instead of silent display (OR-COR-0af2eb71)', async () => {
    const replacementSameStockReport = {
      meta: {
        id: 101,
        queryId: 'q-moutai-new',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-25T15:00:00.654321+08:00',
      },
      summary: {
        analysisSummary: '删旧后复用 #101 主键的茅台最新报告（必须带替换警告展示，不能静默冒充旧回测快照）',
        operationAdvice: '减仓',
        trendPrediction: '高位回调',
        sentimentScore: 45,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [
        {
          id: 101,
          stockCode: '600519',
          stockName: '贵州茅台',
          reportType: 'detailed',
          sentimentScore: 45,
          operationAdvice: '减仓',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-25T15:00:00+08:00',
        },
      ],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      return Promise.resolve({
        total: 1,
        page: 1,
        limit: 20,
        items: [
          {
            ...historyItem,
            id: 101,
            queryId: 'q-moutai-new',
            createdAt: '2026-03-25T15:00:00.654321+08:00',
          },
        ],
      });
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(replacementSameStockReport);
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');

    try {
      render(
        <MemoryRouter
          initialEntries={[
            '/?stock=600519&recordId=101&queryId=q-moutai-old&createdAt=2026-03-10T15%3A00%3A00.123456%2B08%3A00',
          ]}
        >
          <UiLanguageProvider>
            <UiLanguageToggle />
            <HomePage />
          </UiLanguageProvider>
        </MemoryRouter>,
      );

      expect(
        await screen.findByText(
          '历史报告 #101 的原始回测快照已不存在（主键已被新报告复用），已回退展示 600519 的当前最新报告。',
        ),
      ).toBeInTheDocument();
      expect(
        await screen.findByText('删旧后复用 #101 主键的茅台最新报告（必须带替换警告展示，不能静默冒充旧回测快照）'),
      ).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: /切换界面语言|Switch UI language/ }));
      expect(
        await screen.findByText(
          'The original evaluated snapshot for report #101 no longer exists (its ID was reused by a newer report). Showing the current latest report for 600519 instead.',
        ),
      ).toBeInTheDocument();
    } finally {
      window.localStorage.removeItem(UI_LANGUAGE_STORAGE_KEY);
    }
  });

  it('skips deleted or cross-stock rejected recordId during fallback even when stale local lists still advertise it (OR-COR-994db4f7)', async () => {
    const validOlderMoutaiReport90 = {
      meta: {
        id: 90,
        queryId: 'q-90',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-08T08:00:00Z',
      },
      summary: {
        analysisSummary: '跳过已删/异股 #101 后正确回退到的茅台有效报告 #90',
        operationAdvice: '持有',
        trendPrediction: '稳健',
        sentimentScore: 76,
      },
    };
    const reusedTslaReport101 = {
      meta: {
        id: 101,
        queryId: 'q-tsla-101',
        stockCode: 'TSLA',
        stockName: 'Tesla',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-25T08:00:00Z',
      },
      summary: {
        analysisSummary: '绝不能在回退链路中被二次加载提交的特斯拉报告 #101',
        operationAdvice: '卖出',
        trendPrediction: '看空',
        sentimentScore: 30,
      },
    };

    // Part A: Initial local lists contain stale #101 + valid #90; #101 then 404s on detail
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [
        {
          id: 101,
          stockCode: '600519',
          stockName: '贵州茅台',
          reportType: 'detailed',
          sentimentScore: 80,
          operationAdvice: '买入',
          analysisCount: 2,
          lastAnalysisTime: '2026-03-20T16:00:00+08:00',
        },
      ],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      // Even if a stale/cached list response still includes 101 alongside 90, 101 must be excluded
      return Promise.resolve({
        total: 2,
        page: 1,
        limit: 20,
        items: [
          { ...historyItem, id: 101, stockCode: '600519', stockName: '贵州茅台' },
          { ...historyItem, id: 90, stockCode: '600519', stockName: '贵州茅台' },
        ],
      });
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 90) {
        return Promise.resolve(validOlderMoutaiReport90);
      }
      return Promise.reject({ response: { status: 404, data: { message: 'Deleted' } } });
    });

    const { unmount: unmount404 } = render(
      <MemoryRouter initialEntries={['/?stock=600519&recordId=101']}>
        <HomePage />
      </MemoryRouter>,
    );

    expect(
      await screen.findByText('无法加载历史报告 #101（可能已被删除），已回退至 600519 的最新报告。'),
    ).toBeInTheDocument();
    expect(await screen.findByText('跳过已删/异股 #101 后正确回退到的茅台有效报告 #90')).toBeInTheDocument();
    expect(useStockPoolStore.getState().error).toBeNull();
    unmount404();

    // Part B: Stale local list still claims #101 is 600519, while DB reused #101 for TSLA
    useStockPoolStore.getState().resetDashboardState();
    vi.mocked(historyApi.getDetail).mockClear();
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 101) {
        return Promise.resolve(reusedTslaReport101);
      }
      return Promise.resolve(validOlderMoutaiReport90);
    });

    render(
      <MemoryRouter initialEntries={['/?stock=600519&recordId=101']}>
        <HomePage />
      </MemoryRouter>,
    );

    expect(
      await screen.findByText('历史报告 #101 的标的与 600519 不匹配，已拦截并回退至 600519 的最新报告。'),
    ).toBeInTheDocument();
    expect(await screen.findByText('跳过已删/异股 #101 后正确回退到的茅台有效报告 #90')).toBeInTheDocument();
    expect(screen.queryByText('绝不能在回退链路中被二次加载提交的特斯拉报告 #101')).not.toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail).mock.calls.filter(([id]) => id === 101)).toHaveLength(1);
    expect(useStockPoolStore.getState().error).toBeNull();
  });

  it('invalidates in-flight fallback detail request on HomePage unmount so late success or failure never writes global store state (OR-COR-5da9ccd4)', async () => {
    const fallbackReport90 = {
      meta: {
        id: 90,
        queryId: 'q-90',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-08T08:00:00Z',
      },
      summary: {
        analysisSummary: '离页后才返回的回退报告 #90（不应污染全局状态）',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 80,
      },
    };
    const defaultFirstReport500 = {
      meta: {
        id: 500,
        queryId: 'q-500',
        stockCode: 'AAPL',
        stockName: 'Apple',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-26T08:00:00Z',
      },
      summary: {
        analysisSummary: '重新进入普通首页后正常自动选中的首条报告 #500',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 88,
      },
    };

    let resolveFallbackDetail90!: (report: typeof fallbackReport90) => void;
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string; stockCode?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      if (params.stockCode === '600519') {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 20,
          items: [{ ...historyItem, id: 90, stockCode: '600519', stockName: '贵州茅台' }],
        });
      }
      return Promise.resolve({
        total: 1,
        page: 1,
        limit: 20,
        items: [{ ...historyItem, id: 500, stockCode: 'AAPL', stockName: 'Apple' }],
      });
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 101) {
        return Promise.reject({ response: { status: 404 } });
      }
      if (recordId === 90) {
        return new Promise((resolve) => {
          resolveFallbackDetail90 = resolve;
        });
      }
      return Promise.resolve(defaultFirstReport500);
    });

    const { unmount } = render(
      <MemoryRouter initialEntries={['/?stock=600519&recordId=101']}>
        <HomePage />
      </MemoryRouter>,
    );

    // Wait until 101 fails with 404 and fallback starts getDetail(90)
    await waitFor(() => expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(90));

    // User leaves HomePage before fallback getDetail(90) resolves
    unmount();

    await act(async () => {
      resolveFallbackDetail90(fallbackReport90);
    });
    expect(useStockPoolStore.getState().selectedReport).toBeNull();
    expect(useStockPoolStore.getState().isLoadingReport).toBe(false);
    expect(useStockPoolStore.getState().error).toBeNull();

    // User later enters normal HomePage ('/') — must auto-select first item #500 cleanly
    const { unmount: unmountNormalHome } = render(
      <MemoryRouter initialEntries={['/']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(await screen.findByText('重新进入普通首页后正常自动选中的首条报告 #500')).toBeInTheDocument();
    unmountNormalHome();

    // Part B: Late fallback detail rejection after unmount must NOT write global store.error
    useStockPoolStore.getState().resetDashboardState();
    let rejectFallbackDetail90!: (reason?: unknown) => void;
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 101) {
        return Promise.reject({ response: { status: 404 } });
      }
      return new Promise((_, reject) => {
        rejectFallbackDetail90 = reject;
      });
    });

    const { unmount: unmountBeforeError } = render(
      <MemoryRouter initialEntries={['/?stock=600519&recordId=101']}>
        <HomePage />
      </MemoryRouter>,
    );
    await waitFor(() => expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(90));
    unmountBeforeError();

    await act(async () => {
      rejectFallbackDetail90({ response: { status: 500, data: { message: 'Late fallback error' } } });
    });
    expect(useStockPoolStore.getState().selectedReport).toBeNull();
    expect(useStockPoolStore.getState().isLoadingReport).toBe(false);
    expect(useStockPoolStore.getState().error).toBeNull();
  });

  it('preserves exact backtest snapshot in HomePage when a pre-existing same-stock SSE task completes (OR-COR-5f9c52a1)', async () => {
    const pinnedReport101 = {
      meta: {
        id: 101,
        queryId: 'q-101',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-10T08:00:00Z',
      },
      summary: {
        analysisSummary: '复盘期间必须保持不被覆盖的茅台历史快照 #101',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 87,
      },
    };
    const newerTaskReport206 = {
      meta: {
        id: 206,
        queryId: 'q-206',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-26T10:00:00Z',
      },
      summary: {
        analysisSummary: '后台任务生成的新茅台报告 #206（不应自动覆盖回测快照）',
        operationAdvice: '观望',
        trendPrediction: '震荡',
        sentimentScore: 62,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [{ ...historyItem, id: 101, queryId: 'q-101' }],
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 101 ? Promise.resolve(pinnedReport101) : Promise.resolve(newerTaskReport206)
    ));

    render(
      <MemoryRouter initialEntries={['/?stock=600519&recordId=101']}>
        <HomePage />
      </MemoryRouter>,
    );

    expect(await screen.findByText('复盘期间必须保持不被覆盖的茅台历史快照 #101')).toBeInTheDocument();

    // Background pre-existing Moutai task completes and puts #206 at top of history list
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 206, queryId: 'q-206', createdAt: '2026-03-26T10:00:00Z' },
        { ...historyItem, id: 101, queryId: 'q-101', createdAt: '2026-03-10T08:00:00Z' },
      ],
    });
    const taskStreamOptions = vi.mocked(useTaskStream).mock.calls.at(-1)?.[0];
    await act(async () => {
      taskStreamOptions?.onTaskCompleted?.({
        taskId: 'bg-task-600519',
        stockCode: '600519',
        stockName: '贵州茅台',
        status: 'completed',
        progress: 100,
        reportType: 'detailed',
        createdAt: '2026-03-26T10:00:00Z',
      });
    });

    expect(screen.getByText('复盘期间必须保持不被覆盖的茅台历史快照 #101')).toBeInTheDocument();
    expect(screen.queryByText('后台任务生成的新茅台报告 #206（不应自动覆盖回测快照）')).not.toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).not.toHaveBeenCalledWith(206);
  });

  it('loads exact report for legacy cross-exchange index alias SZ399300 -> sh000300 even when stock index fails to load (OR-COM-7c1034cc)', async () => {
    stockIndexItems = [];
    stockIndexFallback = true;
    stockIndexLoaded = false;

    const csi300Report = {
      meta: {
        id: 300,
        queryId: 'q-csi300',
        stockCode: 'sh000300',
        stockName: '沪深300',
        assetType: 'index' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-15T08:00:00Z',
      },
      summary: {
        analysisSummary: '前端索引超时场景下通过 SZ399300 打开的沪深300精确快照',
        operationAdvice: '持有',
        trendPrediction: '震荡上行',
        sentimentScore: 73,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(historyApi.getDetail).mockResolvedValue(csi300Report);

    render(
      <MemoryRouter initialEntries={['/?stock=SZ399300&recordId=300']}>
        <HomePage />
      </MemoryRouter>,
    );

    expect(await screen.findByText('前端索引超时场景下通过 SZ399300 打开的沪深300精确快照')).toBeInTheDocument();
    expect(screen.queryByTestId('deep-link-fallback-notice')).not.toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(300);
  });

  it('loads exact report for legacy bare JP/KR stock codes (005930 -> 005930.KS, 7203 -> 7203.T) using unambiguous stock index lookup (OR-COM-e2866dce)', async () => {
    stockIndexItems = [
      {
        canonicalCode: '005930.KS',
        displayCode: '005930.KS',
        market: 'kr',
        assetType: 'stock',
        active: true,
      },
      {
        canonicalCode: '7203.T',
        displayCode: '7203.T',
        market: 'jp',
        assetType: 'stock',
        active: true,
      },
    ];
    stockIndexFallback = false;
    stockIndexLoaded = true;

    const samsungReport = {
      meta: {
        id: 593,
        queryId: 'q-samsung-593',
        stockCode: '005930.KS',
        stockName: 'Samsung Electronics',
        assetType: 'stock' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'en' as const,
        createdAt: '2026-03-14T08:00:00Z',
      },
      summary: {
        analysisSummary: 'Samsung legacy bare-code backtest snapshot #593',
        operationAdvice: 'Buy',
        trendPrediction: 'Bullish',
        sentimentScore: 84,
      },
    };
    const toyotaReport = {
      meta: {
        id: 720,
        queryId: 'q-toyota-720',
        stockCode: '7203.T',
        stockName: 'Toyota Motor',
        assetType: 'stock' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'en' as const,
        createdAt: '2026-03-14T09:00:00Z',
      },
      summary: {
        analysisSummary: 'Toyota legacy bare-code backtest snapshot #720',
        operationAdvice: 'Hold',
        trendPrediction: 'Sideways',
        sentimentScore: 70,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 593 ? Promise.resolve(samsungReport) : Promise.resolve(toyotaReport)
    ));

    const { unmount: unmountSamsung } = render(
      <MemoryRouter initialEntries={['/?stock=005930&recordId=593']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(await screen.findByText('Samsung legacy bare-code backtest snapshot #593')).toBeInTheDocument();
    expect(screen.queryByTestId('deep-link-fallback-notice')).not.toBeInTheDocument();
    unmountSamsung();

    useStockPoolStore.getState().resetDashboardState();
    render(
      <MemoryRouter initialEntries={['/?stock=7203&recordId=720']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(await screen.findByText('Toyota legacy bare-code backtest snapshot #720')).toBeInTheDocument();
    expect(screen.queryByTestId('deep-link-fallback-notice')).not.toBeInTheDocument();
  });

  it('also resolves legacy bare JP/KR stock codes when /stocks.index.json fails to load (OR-COM-7c1034cc + OR-COM-e2866dce)', async () => {
    stockIndexItems = [];
    stockIndexFallback = true;
    stockIndexLoaded = false;

    const samsungReport = {
      meta: {
        id: 594,
        queryId: 'q-samsung-594',
        stockCode: '005930.KS',
        stockName: 'Samsung Electronics',
        assetType: 'stock' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'en' as const,
        createdAt: '2026-03-14T08:00:00Z',
      },
      summary: {
        analysisSummary: 'Samsung bare-code snapshot #594 under stock index fallback',
        operationAdvice: 'Buy',
        trendPrediction: 'Bullish',
        sentimentScore: 84,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(historyApi.getDetail).mockResolvedValue(samsungReport);

    render(
      <MemoryRouter initialEntries={['/?stock=005930&recordId=594']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(await screen.findByText('Samsung bare-code snapshot #594 under stock index fallback')).toBeInTheDocument();
    expect(screen.queryByTestId('deep-link-fallback-notice')).not.toBeInTheDocument();
  });

  it('loads exact deep-linked snapshot cleanly on first mount under React <StrictMode> and rejects invalid rollover timestamps', async () => {
    const strictReport = {
      meta: {
        id: 101,
        queryId: 'q-strict-101',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-02T10:00:00Z',
      },
      summary: {
        analysisSummary: 'StrictMode 下首次挂载成功打开的精确快照 #101',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 88,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(historyApi.getDetail).mockResolvedValue(strictReport);

    const { unmount } = render(
      <StrictMode>
        <MemoryRouter initialEntries={['/?stock=600519&recordId=101&queryId=q-strict-101&createdAt=2026-03-02T18%3A00%3A00%2B08%3A00']}>
          <HomePage />
        </MemoryRouter>
      </StrictMode>,
    );

    expect(await screen.findByText('StrictMode 下首次挂载成功打开的精确快照 #101')).toBeInTheDocument();
    expect(screen.queryByTestId('deep-link-fallback-notice')).not.toBeInTheDocument();
    unmount();

    // Invalid calendar rollover date 2026-02-30T10:00:00Z must NOT match 2026-03-02T10:00:00Z
    useStockPoolStore.getState().resetDashboardState();
    render(
      <MemoryRouter initialEntries={['/?stock=600519&recordId=101&createdAt=2026-02-30T10%3A00%3A00Z']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(
      await screen.findByText('历史报告 #101 的原始回测快照已不存在（主键已被新报告复用），且当前暂无 600519 的可用历史报告。'),
    ).toBeInTheDocument();
  });

  it('rejects backend query_id fallback when report.meta.id !== recordId, preserves backend created_at DESC fallback order, and blocks unrelated SSE hijacks on empty fallback', async () => {
    const queryIdCollisionReport = {
      meta: {
        id: 1,
        queryId: '101',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-25T10:00:00Z',
      },
      summary: {
        analysisSummary: '按后端 created_at 倒序排在首位的茅台三月最新报告 #1',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 86,
      },
    };
    const olderHigherIdReport = {
      meta: {
        id: 2,
        queryId: 'q-jan-2',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-01-10T10:00:00Z',
      },
      summary: {
        analysisSummary: '主键更大但创建时间更早的一月旧报告 #2（回退不应优先选它）',
        operationAdvice: '观望',
        trendPrediction: '震荡',
        sentimentScore: 55,
      },
    };
    const unrelatedTslaReport = {
      meta: {
        id: 777,
        queryId: 'q-tsla-777',
        stockCode: 'TSLA',
        stockName: 'Tesla',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-26T12:00:00Z',
      },
      summary: {
        analysisSummary: '绝不应在茅台空回退横幅下自动抢选的特斯拉报告 #777',
        operationAdvice: '卖出',
        trendPrediction: '看空',
        sentimentScore: 30,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string; stockCode?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      if (params.stockCode === '600519') {
        // Backend returns created_at DESC: #1 (March) BEFORE #2 (January)
        return Promise.resolve({
          total: 2,
          page: 1,
          limit: 20,
          items: [
            { ...historyItem, id: 1, queryId: '101', stockCode: '600519', createdAt: '2026-03-25T10:00:00Z' },
            { ...historyItem, id: 2, queryId: 'q-jan-2', stockCode: '600519', createdAt: '2026-01-10T10:00:00Z' },
          ],
        });
      }
      return Promise.resolve({ total: 0, page: 1, limit: 20, items: [] });
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      // Backend _resolve_record(101) falls back to query_id="101" and returns meta.id = 1!
      if (recordId === 101 || recordId === 1) return Promise.resolve(queryIdCollisionReport);
      if (recordId === 2) return Promise.resolve(olderHigherIdReport);
      return Promise.resolve(unrelatedTslaReport);
    });

    const { unmount } = render(
      <MemoryRouter initialEntries={['/?stock=SS600519&recordId=101']}>
        <HomePage />
      </MemoryRouter>,
    );

    // Must NOT accept meta.id=1 silently as #101; must show #101 unavailable notice and pick #1 (March, first in backend order) over #2 (January) via normalized lookupCode '600519'
    expect(
      await screen.findByText('无法加载历史报告 #101（可能已被删除），已回退至 SS600519 的最新报告。'),
    ).toBeInTheDocument();
    expect(
      await screen.findByText('按后端 created_at 倒序排在首位的茅台三月最新报告 #1'),
    ).toBeInTheDocument();
    expect(vi.mocked(historyApi.getList)).toHaveBeenCalledWith(
      { stockCode: '600519', limit: 20 },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(vi.mocked(historyApi.getDetail)).not.toHaveBeenCalledWith(2);
    unmount();

    // Empty fallback scope with legacy alias AAPL.US: normalizes lookupCode to 'AAPL' and blocks unrelated TSLA SSE completion
    useStockPoolStore.getState().resetDashboardState();
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string; stockCode?: string } = {}) => {
      if (params.reportType === 'market_review' || params.stockCode === 'AAPL') {
        return Promise.resolve({ total: 0, page: 1, limit: 20, items: [] });
      }
      return Promise.resolve({
        total: 1,
        page: 1,
        limit: 20,
        items: [{ ...historyItem, id: 777, stockCode: 'TSLA', stockName: 'Tesla' }],
      });
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 777
        ? Promise.resolve(unrelatedTslaReport)
        : Promise.reject({ response: { status: 404, data: { message: 'Not found' } } })
    ));

    render(
      <MemoryRouter initialEntries={['/?stock=AAPL.US&recordId=888']}>
        <HomePage />
      </MemoryRouter>,
    );

    expect(
      await screen.findByText('无法加载历史报告 #888（可能已被删除），且当前暂无 AAPL.US 的可用历史报告。'),
    ).toBeInTheDocument();
    expect(vi.mocked(historyApi.getList)).toHaveBeenCalledWith(
      { stockCode: 'AAPL', limit: 20 },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );

    const taskStreamOptions = vi.mocked(useTaskStream).mock.calls.at(-1)?.[0];
    await act(async () => {
      taskStreamOptions?.onTaskCompleted?.({
        taskId: 'bg-tsla-777',
        stockCode: 'TSLA',
        stockName: 'Tesla',
        status: 'completed',
        progress: 100,
        reportType: 'detailed',
        createdAt: '2026-03-26T12:00:00Z',
      });
    });
    expect(screen.queryByText('绝不应在茅台空回退横幅下自动抢选的特斯拉报告 #777')).not.toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).not.toHaveBeenCalledWith(777);
  });

  it('keeps active fetch cancellation intact when stale request A settles during request B and does not restart fallback on background refresh', async () => {
    let resolveStaleA!: (value: typeof defaultHomeReport) => void;
    let resolvePendingB!: (value: typeof defaultHomeReport) => void;
    const defaultHomeReport = {
      meta: {
        id: 50,
        queryId: 'q-50',
        stockCode: 'MSFT',
        stockName: 'Microsoft',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-26T09:00:00Z',
      },
      summary: {
        analysisSummary: '卸载回退请求后重新进入普通首页自动选中的首条微软报告 #50',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 83,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string; stockCode?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      if (params.stockCode === 'HK00700') {
        return Promise.resolve({
          total: 2,
          page: 1,
          limit: 20,
          items: [
            { ...historyItem, id: 5, stockCode: 'HK00700', stockName: '腾讯控股' },
            { ...historyItem, id: 4, stockCode: 'HK00700', stockName: '腾讯控股' },
          ],
        });
      }
      return Promise.resolve({
        total: 1,
        page: 1,
        limit: 20,
        items: [{ ...historyItem, id: 50, stockCode: 'MSFT', stockName: 'Microsoft' }],
      });
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 10) {
        return new Promise((resolve) => {
          resolveStaleA = resolve;
        });
      }
      if (recordId === 101) {
        return Promise.reject({ response: { status: 404, data: { message: 'Deleted' } } });
      }
      if (recordId === 5) {
        return Promise.reject({ response: { status: 404, data: { message: 'Candidate 5 deleted' } } });
      }
      if (recordId === 4) {
        return new Promise((resolve) => {
          resolvePendingB = resolve;
        });
      }
      return Promise.resolve(defaultHomeReport);
    });

    const history = {
      index: 0,
      entries: ['/?stock=MSFT&recordId=10', '/?stock=HK.00700&recordId=101'],
    };
    const { rerender, unmount } = render(
      <Router
        location={history.entries[0]}
        navigator={{
          createHref: (to) => (typeof to === 'string' ? to : `${to.pathname ?? ''}${to.search ?? ''}`),
          push: vi.fn(),
          replace: vi.fn(),
          go: vi.fn(),
        }}
      >
        <HomePage />
      </Router>,
    );

    await waitFor(() => {
      expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(10);
    });

    // Navigate to request B (`/?stock=HK.00700&recordId=101`), which 404s -> tries #5 (404) -> waits on #4
    rerender(
      <Router
        location={history.entries[1]}
        navigator={{
          createHref: (to) => (typeof to === 'string' ? to : `${to.pathname ?? ''}${to.search ?? ''}`),
          push: vi.fn(),
          replace: vi.fn(),
          go: vi.fn(),
        }}
      >
        <HomePage />
      </Router>,
    );

    await waitFor(() => {
      expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(4);
    });
    expect(vi.mocked(historyApi.getList)).toHaveBeenCalledWith(
      { stockCode: 'HK00700', limit: 20 },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );

    // Stale request A (#10) settles while B (#4) is still pending, AND a background refresh runs
    await act(async () => {
      resolveStaleA(defaultHomeReport);
      await useStockPoolStore.getState().refreshHistory(true);
    });

    // Candidate #5 must NOT be retried after background refresh
    expect(vi.mocked(historyApi.getDetail).mock.calls.filter(([id]) => id === 5)).toHaveLength(1);
    expect(vi.mocked(historyApi.getDetail).mock.calls.filter(([id]) => id === 4)).toHaveLength(1);

    // Unmount HomePage while #4 is still in-flight -> must clear manualSelectionRequestId so plain `/` auto-selects #50!
    unmount();

    render(
      <MemoryRouter initialEntries={['/']}>
        <HomePage />
      </MemoryRouter>,
    );

    expect(
      await screen.findByText('卸载回退请求后重新进入普通首页自动选中的首条微软报告 #50'),
    ).toBeInTheDocument();

    // Even if orphaned #4 resolves afterward, it never overwrites #50
    await act(async () => {
      resolvePendingB({
        ...defaultHomeReport,
        meta: { ...defaultHomeReport.meta, id: 4, stockCode: 'HK00700' },
        summary: { ...defaultHomeReport.summary, analysisSummary: '已取消的迟到腾讯报告 #4' },
      });
    });
    expect(screen.queryByText('已取消的迟到腾讯报告 #4')).not.toBeInTheDocument();
  });

  it('rejects ticker B for lowercase usb, preserves empty-scope lock on typing, guards pre-index-ready SSE completions, and detaches stock-only detail fetch from stock-bar refreshes', async () => {
    const tickerBReport = {
      meta: {
        id: 1,
        queryId: 'q-b-1',
        stockCode: 'B',
        stockName: 'Barnes Group',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-25T10:00:00Z',
      },
      summary: {
        analysisSummary: '绝不应被小写 usb 误当成 us 前缀匹配的 B 报告',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 80,
      },
    };
    const tslaReport = {
      meta: {
        id: 777,
        queryId: 'q-tsla-777',
        stockCode: 'TSLA',
        stockName: 'Tesla',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-26T10:00:00Z',
      },
      summary: {
        analysisSummary: '输入字符或索引未就绪时绝不应自动抢选的特斯拉报告 #777',
        operationAdvice: '卖出',
        trendPrediction: '看空',
        sentimentScore: 30,
      },
    };

    // 1. /?stock=usb&recordId=1 rejects ticker B -> enters empty fallback -> typing in search input keeps empty-scope lock against TSLA SSE
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string; stockCode?: string } = {}) => {
      if (params.reportType === 'market_review' || params.stockCode === 'USB' || params.stockCode === 'usb') {
        return Promise.resolve({ total: 0, page: 1, limit: 20, items: [] });
      }
      return Promise.resolve({
        total: 1,
        page: 1,
        limit: 20,
        items: [{ ...historyItem, id: 777, stockCode: 'TSLA', stockName: 'Tesla' }],
      });
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 1 ? Promise.resolve(tickerBReport) : Promise.resolve(tslaReport)
    ));

    const { unmount: unmountUsb } = render(
      <MemoryRouter initialEntries={['/?stock=usb&recordId=1']}>
        <HomePage />
      </MemoryRouter>,
    );

    expect(
      await screen.findByText('历史报告 #1 的标的与 usb 不匹配（已拦截），且当前暂无 usb 的可用历史报告。'),
    ).toBeInTheDocument();
    expect(screen.queryByText('绝不应被小写 usb 误当成 us 前缀匹配的 B 报告')).not.toBeInTheDocument();

    // User types a character without submitting -> must NOT unlock empty scope!
    const input = screen.getByRole('combobox');
    fireEvent.change(input, { target: { value: 'NVDA' } });

    const taskStreamOptions = vi.mocked(useTaskStream).mock.calls.at(-1)?.[0];
    await act(async () => {
      taskStreamOptions?.onTaskCompleted?.({
        taskId: 'bg-tsla-typing',
        stockCode: 'TSLA',
        stockName: 'Tesla',
        status: 'completed',
        progress: 100,
        reportType: 'detailed',
        createdAt: '2026-03-26T10:00:00Z',
      });
    });
    expect(screen.queryByText('输入字符或索引未就绪时绝不应自动抢选的特斯拉报告 #777')).not.toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).not.toHaveBeenCalledWith(777);
    unmountUsb();

    // 2. Pre-isStockIndexReady SSE completion must NOT render TSLA before exact recordId validation runs
    useStockPoolStore.getState().resetDashboardState();
    stockIndexLoading = true;
    stockIndexLoaded = false;
    stockIndexFallback = false;

    const moutaiExact = {
      meta: {
        id: 101,
        queryId: 'q-101',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-10T10:00:00Z',
      },
      summary: {
        analysisSummary: '索引就绪后才开始校验的茅台精确快照 #101',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 88,
      },
    };
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 101 ? Promise.resolve(moutaiExact) : Promise.resolve(tslaReport)
    ));

    const { rerender: rerenderPreIndex, unmount: unmountPreIndex } = render(
      <MemoryRouter initialEntries={['/?stock=600519&recordId=101']}>
        <HomePage />
      </MemoryRouter>,
    );

    const preIndexStreamOptions = vi.mocked(useTaskStream).mock.calls.at(-1)?.[0];
    await act(async () => {
      preIndexStreamOptions?.onTaskCompleted?.({
        taskId: 'bg-tsla-pre-index',
        stockCode: 'TSLA',
        stockName: 'Tesla',
        status: 'completed',
        progress: 100,
        reportType: 'detailed',
        createdAt: '2026-03-26T10:00:00Z',
      });
    });
    expect(vi.mocked(historyApi.getDetail)).not.toHaveBeenCalledWith(777);

    stockIndexLoading = false;
    stockIndexLoaded = true;
    rerenderPreIndex(
      <MemoryRouter initialEntries={['/?stock=600519&recordId=101']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(await screen.findByText('索引就绪后才开始校验的茅台精确快照 #101')).toBeInTheDocument();
    unmountPreIndex();

    // 3. Stock-only deep link (`/?stock=AAPL&recordId=01`) does NOT restart detail #2 on stock-bar refresh
    useStockPoolStore.getState().resetDashboardState();
    vi.mocked(historyApi.getDetail).mockClear();
    let resolveSlowAapl!: (value: typeof aaplReport2) => void;
    const defaultMoutai1 = {
      meta: {
        id: 1,
        queryId: 'q-moutai-1',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-26T12:00:00Z',
      },
      summary: {
        analysisSummary: '初始列表首条茅台报告 #1',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 85,
      },
    };
    const aaplReport2 = {
      meta: {
        id: 2,
        queryId: 'q-aapl-2',
        stockCode: 'AAPL',
        stockName: 'Apple',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-26T11:00:00Z',
      },
      summary: {
        analysisSummary: '不受侧栏刷新重复打断的苹果最新报告 #2',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 84,
      },
    };
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 2,
      items: [
        {
          id: 1,
          stockCode: '600519',
          stockName: '贵州茅台',
          reportType: 'detailed',
          sentimentScore: 85,
          operationAdvice: '买入',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-26T12:00:00Z',
        },
        {
          id: 2,
          stockCode: 'AAPL',
          stockName: 'Apple',
          reportType: 'detailed',
          sentimentScore: 84,
          operationAdvice: '买入',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-26T11:00:00Z',
        },
      ],
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 1, stockCode: '600519', stockName: '贵州茅台', createdAt: '2026-03-26T12:00:00Z' },
        { ...historyItem, id: 2, stockCode: 'AAPL', stockName: 'Apple', createdAt: '2026-03-26T11:00:00Z' },
      ],
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 2) {
        return new Promise((resolve) => {
          resolveSlowAapl = resolve;
        });
      }
      return Promise.resolve(defaultMoutai1);
    });

    render(
      <MemoryRouter initialEntries={['/?stock=AAPL&recordId=01']}>
        <HomePage />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(vi.mocked(historyApi.getDetail).mock.calls.filter(([id]) => id === 2)).toHaveLength(1);
    });

    await act(async () => {
      await useStockPoolStore.getState().refreshStockBar();
      await useStockPoolStore.getState().refreshHistory(true);
    });

    // Must NOT restart getDetail(2) on background stock-bar / history refresh!
    expect(vi.mocked(historyApi.getDetail).mock.calls.filter(([id]) => id === 2)).toHaveLength(1);

    await act(async () => {
      resolveSlowAapl(aaplReport2);
    });
    expect(await screen.findByText('不受侧栏刷新重复打断的苹果最新报告 #2')).toBeInTheDocument();
  });

  it('loads exact index snapshot for mixed prefix+suffix aliases like sz399001.SZ both with loaded index and index fallback while rejecting bare stock 399001 (OR-COM-7c1034cc)', async () => {
    const szComponentIndexReport = {
      meta: {
        id: 101,
        queryId: 'q-sz399001-101',
        stockCode: 'sz399001',
        stockName: '深证成指',
        assetType: 'index' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-18T08:00:00Z',
      },
      summary: {
        analysisSummary: '通过 sz399001.SZ 打开的深证成指精确历史快照 #101',
        operationAdvice: '持有',
        trendPrediction: '震荡偏强',
        sentimentScore: 71,
      },
    };
    const bareStock399001Report = {
      meta: {
        id: 401,
        queryId: 'q-bare-399001',
        stockCode: '399001',
        stockName: '同号裸码股票',
        assetType: 'stock' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-19T08:00:00Z',
      },
      summary: {
        analysisSummary: '绝不应被 sz399001.SZ 打开的同号裸码股票报告 #401',
        operationAdvice: '回避',
        trendPrediction: '看空',
        sentimentScore: 28,
      },
    };

    // 1. Browser stock index loaded normally
    stockIndexItems = [
      {
        canonicalCode: 'sz399001',
        displayCode: 'sz399001',
        nameZh: '深证成指',
        aliases: ['399001.SZ'],
        market: 'CN',
        assetType: 'index',
        active: true,
      },
    ];
    stockIndexFallback = false;
    stockIndexLoaded = true;

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 101 ? Promise.resolve(szComponentIndexReport) : Promise.resolve(bareStock399001Report)
    ));

    const { unmount: unmountLoaded } = render(
      <MemoryRouter initialEntries={['/?stock=sz399001.SZ&recordId=101']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(await screen.findByText('通过 sz399001.SZ 打开的深证成指精确历史快照 #101')).toBeInTheDocument();
    expect(screen.queryByTestId('deep-link-fallback-notice')).not.toBeInTheDocument();
    unmountLoaded();

    // 2. Browser stock index failed to load (fallback snapshot active)
    useStockPoolStore.getState().resetDashboardState();
    stockIndexItems = [];
    stockIndexFallback = true;
    stockIndexLoaded = false;

    const { unmount: unmountFallback } = render(
      <MemoryRouter initialEntries={['/?stock=sz399001.SZ&recordId=101']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(await screen.findByText('通过 sz399001.SZ 打开的深证成指精确历史快照 #101')).toBeInTheDocument();
    expect(screen.queryByTestId('deep-link-fallback-notice')).not.toBeInTheDocument();
    unmountFallback();

    // 3. Bare stock 399001 (#401) is still strictly rejected for /?stock=sz399001.SZ&recordId=401
    useStockPoolStore.getState().resetDashboardState();
    render(
      <MemoryRouter initialEntries={['/?stock=sz399001.SZ&recordId=401']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(
      await screen.findByText('历史报告 #401 的标的与 sz399001.SZ 不匹配（已拦截），且当前暂无 sz399001.SZ 的可用历史报告。'),
    ).toBeInTheDocument();
    expect(screen.queryByText('绝不应被 sz399001.SZ 打开的同号裸码股票报告 #401')).not.toBeInTheDocument();
  });

  it('merges canonical and raw/legacy alias fallback queries by recency so a newer AAPL.US report is selected over an older AAPL report (OR-COR-8417e0fe)', async () => {
    const olderAaplReport100 = {
      meta: {
        id: 100,
        queryId: 'q-aapl-100',
        stockCode: 'AAPL',
        stockName: 'Apple',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-01T10:00:00Z',
      },
      summary: {
        analysisSummary: '较旧的规范代码 AAPL 报告 #100（绝不应压过更新的 AAPL.US 报告）',
        operationAdvice: '观望',
        trendPrediction: '震荡',
        sentimentScore: 52,
      },
    };
    const newerAaplUsReport105 = {
      meta: {
        id: 105,
        queryId: 'q-aapl-us-105',
        stockCode: 'AAPL.US',
        stockName: 'Apple',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-25T10:00:00Z',
      },
      summary: {
        analysisSummary: '更新的旧代码 AAPL.US 报告 #105（回退必须选这份最新报告）',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 88,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string; stockCode?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      // Simulate backend _history_code_filter_candidates: 'AAPL' only returns 'AAPL' rows, 'AAPL.US' only returns 'AAPL.US' rows
      if (params.stockCode === 'AAPL') {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 20,
          items: [
            {
              ...historyItem,
              id: 100,
              queryId: 'q-aapl-100',
              stockCode: 'AAPL',
              stockName: 'Apple',
              createdAt: '2026-03-01T10:00:00Z',
            },
          ],
        });
      }
      if (params.stockCode === 'AAPL.US') {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 20,
          items: [
            {
              ...historyItem,
              id: 105,
              queryId: 'q-aapl-us-105',
              stockCode: 'AAPL.US',
              stockName: 'Apple',
              createdAt: '2026-03-25T10:00:00Z',
            },
          ],
        });
      }
      return Promise.resolve({ total: 0, page: 1, limit: 20, items: [] });
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 105) return Promise.resolve(newerAaplUsReport105);
      if (recordId === 100) return Promise.resolve(olderAaplReport100);
      return Promise.reject({ response: { status: 404, data: { message: 'Deleted exact report' } } });
    });

    const { unmount } = render(
      <MemoryRouter initialEntries={['/?stock=AAPL.US&recordId=999']}>
        <HomePage />
      </MemoryRouter>,
    );

    expect(
      await screen.findByText('无法加载历史报告 #999（可能已被删除），已回退至 AAPL.US 的最新报告。'),
    ).toBeInTheDocument();
    expect(
      await screen.findByText('更新的旧代码 AAPL.US 报告 #105（回退必须选这份最新报告）'),
    ).toBeInTheDocument();
    expect(
      screen.queryByText('较旧的规范代码 AAPL 报告 #100（绝不应压过更新的 AAPL.US 报告）'),
    ).not.toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(105);
    expect(vi.mocked(historyApi.getDetail)).not.toHaveBeenCalledWith(100);
    unmount();

    // Stock-only legacy alias link /?stock=AAPL.US (without recordId) also picks newer AAPL.US (#105) over older AAPL (#100)
    useStockPoolStore.getState().resetDashboardState();
    vi.mocked(historyApi.getDetail).mockClear();
    render(
      <MemoryRouter initialEntries={['/?stock=AAPL.US']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(
      await screen.findByText('更新的旧代码 AAPL.US 报告 #105（回退必须选这份最新报告）'),
    ).toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(105);
    expect(vi.mocked(historyApi.getDetail)).not.toHaveBeenCalledWith(100);
  });

  it('unpins exact backtest snapshot and auto-switches to the newly completed report when user types stock name 贵州茅台 and submits directly (OR-COR-f8fac834)', async () => {
    stockIndexItems = [
      {
        canonicalCode: '600519.SH',
        displayCode: '600519',
        nameZh: '贵州茅台',
        market: 'CN',
        assetType: 'stock',
        active: true,
      },
      {
        canonicalCode: '000858.SZ',
        displayCode: '000858',
        nameZh: '五粮液',
        market: 'CN',
        assetType: 'stock',
        active: true,
      },
    ];
    stockIndexFallback = false;
    stockIndexLoaded = true;

    const pinnedSnapshot101 = {
      meta: {
        id: 101,
        queryId: 'q-101',
        stockCode: '600519',
        stockName: '贵州茅台',
        assetType: 'stock' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-10T08:00:00Z',
      },
      summary: {
        analysisSummary: '从回测打开的茅台旧精确快照 #101',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 85,
      },
    };
    const newlyCompletedReport206 = {
      meta: {
        id: 206,
        queryId: 'q-206',
        stockCode: '600519',
        stockName: '贵州茅台',
        assetType: 'stock' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-26T11:00:00Z',
      },
      summary: {
        analysisSummary: '键入贵州茅台直接提交后自动切换的最新茅台报告 #206',
        operationAdvice: '加仓',
        trendPrediction: '强势突破',
        sentimentScore: 92,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [{ ...historyItem, id: 101, queryId: 'q-101', stockCode: '600519', stockName: '贵州茅台' }],
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 101 ? Promise.resolve(pinnedSnapshot101) : Promise.resolve(newlyCompletedReport206)
    ));

    render(
      <MemoryRouter initialEntries={['/?stock=600519&recordId=101']}>
        <HomePage />
      </MemoryRouter>,
    );

    expect(await screen.findByText('从回测打开的茅台旧精确快照 #101')).toBeInTheDocument();

    // 1. User submits a DIFFERENT stock by name (`五粮液`) -> background 600519 completion must NOT unpin #101
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValueOnce({
      taskId: 'task-name-000858',
      status: 'pending',
    });
    const input = screen.getByRole('combobox');
    fireEvent.change(input, { target: { value: '五粮液' } });
    fireEvent.keyDown(input, { key: 'Enter' });

    await waitFor(() => {
      expect(vi.mocked(analysisApi.analyzeAsync)).toHaveBeenCalledWith(
        expect.objectContaining({ stockCode: '五粮液', selectionSource: 'manual' }),
      );
    });

    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 206, queryId: 'q-206', stockCode: '600519', stockName: '贵州茅台', createdAt: '2026-03-26T11:00:00Z' },
        { ...historyItem, id: 101, queryId: 'q-101', stockCode: '600519', stockName: '贵州茅台', createdAt: '2026-03-10T08:00:00Z' },
      ],
    });
    const taskStreamOptions = vi.mocked(useTaskStream).mock.calls.at(-1)?.[0];
    await act(async () => {
      taskStreamOptions?.onTaskCompleted?.({
        taskId: 'bg-task-600519',
        stockCode: '600519',
        stockName: '贵州茅台',
        status: 'completed',
        progress: 100,
        reportType: 'detailed',
        createdAt: '2026-03-26T10:59:00Z',
      });
    });
    expect(screen.getByText('从回测打开的茅台旧精确快照 #101')).toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).not.toHaveBeenCalledWith(206);

    // 2. User types `贵州茅台` into StockAutocomplete and presses Enter directly -> task completes -> switches to #206!
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValueOnce({
      taskId: 'task-name-600519',
      status: 'pending',
    });
    fireEvent.change(input, { target: { value: '贵州茅台' } });
    fireEvent.keyDown(input, { key: 'Enter' });

    await waitFor(() => {
      expect(vi.mocked(analysisApi.analyzeAsync)).toHaveBeenCalledWith(
        expect.objectContaining({ stockCode: '贵州茅台', selectionSource: 'manual' }),
      );
    });

    const latestStreamOptions = vi.mocked(useTaskStream).mock.calls.at(-1)?.[0];
    await act(async () => {
      latestStreamOptions?.onTaskCompleted?.({
        taskId: 'task-name-600519',
        stockCode: '600519',
        stockName: '贵州茅台',
        status: 'completed',
        progress: 100,
        reportType: 'detailed',
        createdAt: '2026-03-26T11:00:00Z',
      });
    });

    expect(
      await screen.findByText('键入贵州茅台直接提交后自动切换的最新茅台报告 #206'),
    ).toBeInTheDocument();
    expect(screen.queryByText('从回测打开的茅台旧精确快照 #101')).not.toBeInTheDocument();
  });

  it('supports sh000300.CSI, canonical-URL legacy alias fallback (AAPL -> AAPL.US, HK00700 -> HK.00700/0700.HK), fallback-index reused-ID isolation, and watchlist batch unpinning', async () => {
    // 1. sh000300.CSI loads sh000300 exact snapshot while sh000016.CSI rejects index sh000016
    const csi300Report = {
      meta: {
        id: 300,
        queryId: 'q-csi300',
        stockCode: 'sh000300',
        stockName: '沪深300',
        assetType: 'index' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-18T08:00:00Z',
      },
      summary: {
        analysisSummary: '通过 sh000300.CSI 打开的沪深300精确快照 #300',
        operationAdvice: '持有',
        trendPrediction: '震荡',
        sentimentScore: 70,
      },
    };
    const sse50IndexReport = {
      meta: {
        id: 32,
        queryId: 'q-sse50',
        stockCode: 'sh000016',
        stockName: '上证50',
        assetType: 'index' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-18T08:00:00Z',
      },
      summary: {
        analysisSummary: '绝不应被未注册 .CSI 别名 sh000016.CSI 打开的上证50报告 #32',
        operationAdvice: '观望',
        trendPrediction: '震荡',
        sentimentScore: 60,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 300 ? Promise.resolve(csi300Report) : Promise.resolve(sse50IndexReport)
    ));

    const { unmount: unmountShCsi } = render(
      <MemoryRouter initialEntries={['/?stock=sh000300.CSI&recordId=300']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(await screen.findByText('通过 sh000300.CSI 打开的沪深300精确快照 #300')).toBeInTheDocument();
    expect(screen.queryByTestId('deep-link-fallback-notice')).not.toBeInTheDocument();
    unmountShCsi();

    useStockPoolStore.getState().resetDashboardState();
    const { unmount: unmountBadShCsi } = render(
      <MemoryRouter initialEntries={['/?stock=sh000016.CSI&recordId=32']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(
      await screen.findByText('历史报告 #32 的标的与 sh000016.CSI 不匹配（已拦截），且当前暂无 sh000016.CSI 的可用历史报告。'),
    ).toBeInTheDocument();
    expect(screen.queryByText('绝不应被未注册 .CSI 别名 sh000016.CSI 打开的上证50报告 #32')).not.toBeInTheDocument();
    unmountBadShCsi();

    // 2. Canonical URL /?stock=AAPL with older AAPL in stockBar and newer AAPL.US on backend, plus /?stock=HK00700&recordId=999 with newer HK.00700
    useStockPoolStore.getState().resetDashboardState();
    const olderAapl100 = {
      meta: {
        id: 100,
        queryId: 'q-aapl-100',
        stockCode: 'AAPL',
        stockName: 'Apple',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-01T10:00:00Z',
      },
      summary: {
        analysisSummary: '侧栏旧 AAPL 报告 #100',
        operationAdvice: '观望',
        trendPrediction: '震荡',
        sentimentScore: 55,
      },
    };
    const newerAaplUs105 = {
      meta: {
        id: 105,
        queryId: 'q-aapl-us-105',
        stockCode: 'AAPL.US',
        stockName: 'Apple',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-26T10:00:00Z',
      },
      summary: {
        analysisSummary: '规范 URL /?stock=AAPL 也必须命中的最新 AAPL.US 报告 #105',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 89,
      },
    };
    const newerHkDotReport208 = {
      meta: {
        id: 208,
        queryId: 'q-hk-dot-208',
        stockCode: 'HK.00700',
        stockName: '腾讯控股',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-26T12:00:00Z',
      },
      summary: {
        analysisSummary: '规范 URL /?stock=HK00700&recordId=999 回退命中的最新 HK.00700 报告 #208',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 90,
      },
    };

    vi.mocked(historyApi.getStockBarList).mockResolvedValue({
      total: 1,
      items: [
        {
          id: 100,
          stockCode: 'AAPL',
          stockName: 'Apple',
          reportType: 'detailed',
          sentimentScore: 55,
          operationAdvice: '观望',
          analysisCount: 1,
          lastAnalysisTime: '2026-03-01T10:00:00Z',
        },
      ],
    });
    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string; stockCode?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      if (params.stockCode === 'AAPL') {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 20,
          items: [{ ...historyItem, id: 100, stockCode: 'AAPL', stockName: 'Apple', createdAt: '2026-03-01T10:00:00Z' }],
        });
      }
      if (params.stockCode === 'AAPL.US') {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 20,
          items: [{ ...historyItem, id: 105, stockCode: 'AAPL.US', stockName: 'Apple', createdAt: '2026-03-26T10:00:00Z' }],
        });
      }
      if (params.stockCode === 'HK00700') {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 20,
          items: [{ ...historyItem, id: 200, stockCode: 'HK00700', stockName: '腾讯控股', createdAt: '2026-03-01T10:00:00Z' }],
        });
      }
      if (params.stockCode === 'HK.00700') {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 20,
          items: [{ ...historyItem, id: 208, stockCode: 'HK.00700', stockName: '腾讯控股', createdAt: '2026-03-26T12:00:00Z' }],
        });
      }
      if (params.stockCode === 'HK700') {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 20,
          items: [{ ...historyItem, id: 209, stockCode: 'HK700', stockName: '腾讯控股', createdAt: '2026-03-26T13:00:00Z' }],
        });
      }
      return Promise.resolve({ total: 0, page: 1, limit: 20, items: [] });
    });
    const newerHk700Report209 = {
      meta: {
        id: 209,
        queryId: 'q-hk700-209',
        stockCode: 'HK700',
        stockName: '腾讯控股',
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-26T13:00:00Z',
      },
      summary: {
        analysisSummary: '规范 URL /?stock=HK00700&recordId=999 回退命中的最新 HK700 报告 #209',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 91,
      },
    };
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 105) return Promise.resolve(newerAaplUs105);
      if (recordId === 100) return Promise.resolve(olderAapl100);
      if (recordId === 209) return Promise.resolve(newerHk700Report209);
      if (recordId === 208) return Promise.resolve(newerHkDotReport208);
      return Promise.reject({ response: { status: 404, data: { message: 'Not found' } } });
    });

    const { unmount: unmountCanonicalAapl } = render(
      <MemoryRouter initialEntries={['/?stock=AAPL']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(await screen.findByText('规范 URL /?stock=AAPL 也必须命中的最新 AAPL.US 报告 #105')).toBeInTheDocument();
    unmountCanonicalAapl();

    useStockPoolStore.getState().resetDashboardState();
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    const { unmount: unmountCanonicalHk } = render(
      <MemoryRouter initialEntries={['/?stock=HK00700&recordId=999']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(
      await screen.findByText('规范 URL /?stock=HK00700&recordId=999 回退命中的最新 HK700 报告 #209'),
    ).toBeInTheDocument();
    unmountCanonicalHk();

    // 3. Fallback index mode never silently renders a DIFFERENT index (`sh000300`) even when initial unfiltered list auto-selects `sh000300 #9` before Effect C rejects reused-ID `#10` (`sz399001` -> `sh000300`)
    useStockPoolStore.getState().resetDashboardState();
    stockIndexItems = [];
    stockIndexFallback = true;
    stockIndexLoaded = false;

    vi.mocked(historyApi.getList).mockImplementation((params: { reportType?: string; stockCode?: string } = {}) => {
      if (params.reportType === 'market_review') {
        return Promise.resolve({ total: 0, page: 1, limit: 10, items: [] });
      }
      if (params.stockCode) {
        return Promise.resolve({
          total: 1,
          page: 1,
          limit: 1,
          items: [{ ...historyItem, id: 10, stockCode: 'sz399001', stockName: '深证成指', assetType: 'index' }],
        });
      }
      return Promise.resolve({
        total: 2,
        page: 1,
        limit: 20,
        items: [
          { ...historyItem, id: 9, stockCode: 'sh000300', stockName: '沪深300', assetType: 'index' },
          { ...historyItem, id: 10, stockCode: 'sz399001', stockName: '深证成指', assetType: 'index' },
        ],
      });
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 9) {
        return Promise.resolve({
          ...csi300Report,
          meta: { ...csi300Report.meta, id: 9 },
          summary: { ...csi300Report.summary, analysisSummary: '首页初始自动选中的异指数 sh000300 #9（候选 #10 校验失败后必须清空）' },
        });
      }
      if (recordId === 10) {
        return Promise.resolve({
          ...csi300Report,
          meta: { ...csi300Report.meta, id: 10 },
          summary: { ...csi300Report.summary, analysisSummary: '主键复用后的异指数 sh000300（严禁被 sz399001.SZ 误展示）' },
        });
      }
      return Promise.reject({ response: { status: 404 } });
    });

    const { unmount: unmountFallbackIndexReuse } = render(
      <MemoryRouter initialEntries={['/?stock=sz399001.SZ']}>
        <HomePage />
      </MemoryRouter>,
    );
    await waitFor(() => expect(vi.mocked(historyApi.getDetail)).toHaveBeenCalledWith(10));
    await waitFor(() => expect(useStockPoolStore.getState().selectedReport).toBeNull());
    expect(screen.queryByText('首页初始自动选中的异指数 sh000300 #9（候选 #10 校验失败后必须清空）')).not.toBeInTheDocument();
    expect(screen.queryByText('主键复用后的异指数 sh000300（严禁被 sz399001.SZ 误展示）')).not.toBeInTheDocument();
    unmountFallbackIndexReuse();

    // 3b. Single-item watchlist `sh000016` under `/stocks.index.json` fallback does NOT unpin or replace pinned stock `000016` (#301)
    useStockPoolStore.getState().resetDashboardState();
    stockIndexItems = [];
    stockIndexFallback = true;
    stockIndexLoaded = false;
    const pinnedStock000016Report = {
      meta: {
        id: 301,
        queryId: 'q-stk-301',
        stockCode: '000016',
        stockName: '深康佳A',
        assetType: 'stock' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-10T08:00:00Z',
      },
      summary: {
        analysisSummary: '索引失败时也绝不能被单条指数自选 sh000016 解锁覆盖的个股 000016 快照 #301',
        operationAdvice: '观望',
        trendPrediction: '震荡',
        sentimentScore: 60,
      },
    };
    const newerStock000016Report302 = {
      meta: {
        id: 302,
        queryId: 'q-stk-302',
        stockCode: '000016',
        stockName: '深康佳A',
        assetType: 'stock' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-26T15:00:00Z',
      },
      summary: {
        analysisSummary: '后台完成的个股 000016 新报告 #302（不应覆盖 #301）',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 81,
      },
    };
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['sh000016']);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [{ ...historyItem, id: 301, stockCode: '000016', stockName: '深康佳A', assetType: 'stock' }],
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 301 ? Promise.resolve(pinnedStock000016Report) : Promise.resolve(newerStock000016Report302)
    ));
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValueOnce({
      taskId: 'single-watchlist-sh000016',
      status: 'pending',
    });

    const { unmount: unmountSingleWatchlistIndex } = render(
      <MemoryRouter initialEntries={['/?stock=000016&recordId=301']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(
      await screen.findByText('索引失败时也绝不能被单条指数自选 sh000016 解锁覆盖的个股 000016 快照 #301'),
    ).toBeInTheDocument();

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    const analyzeSingleIndexBtn = await screen.findByRole('button', { name: '分析全部' });
    await waitFor(() => expect(analyzeSingleIndexBtn).not.toBeDisabled());
    fireEvent.click(analyzeSingleIndexBtn);
    await waitFor(() => expect(vi.mocked(analysisApi.analyzeAsync)).toHaveBeenCalled());

    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 302, stockCode: '000016', stockName: '深康佳A', assetType: 'stock', createdAt: '2026-03-26T15:00:00Z' },
        { ...historyItem, id: 301, stockCode: '000016', stockName: '深康佳A', assetType: 'stock', createdAt: '2026-03-10T08:00:00Z' },
      ],
    });
    const fallbackWatchlistStream = vi.mocked(useTaskStream).mock.calls.at(-1)?.[0];
    await act(async () => {
      fallbackWatchlistStream?.onTaskCompleted?.({
        taskId: 'bg-stk-000016',
        stockCode: '000016',
        stockName: '深康佳A',
        assetType: 'stock',
        status: 'completed',
        progress: 100,
        reportType: 'detailed',
        createdAt: '2026-03-26T15:00:00Z',
      });
    });
    expect(
      screen.getByText('索引失败时也绝不能被单条指数自选 sh000016 解锁覆盖的个股 000016 快照 #301'),
    ).toBeInTheDocument();
    expect(vi.mocked(historyApi.getDetail)).not.toHaveBeenCalledWith(302);
    unmountSingleWatchlistIndex();

    // 4. Watchlist batch analyze unpins matching pinned snapshot #101 (`600519`) so completed task auto-selects #206
    useStockPoolStore.getState().resetDashboardState();
    stockIndexFallback = false;
    stockIndexLoaded = true;
    const pinnedMoutai101 = {
      meta: {
        id: 101,
        queryId: 'q-101',
        stockCode: '600519',
        stockName: '贵州茅台',
        assetType: 'stock' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-10T08:00:00Z',
      },
      summary: {
        analysisSummary: '自选批量分析前的茅台锁定快照 #101',
        operationAdvice: '买入',
        trendPrediction: '看多',
        sentimentScore: 84,
      },
    };
    const batchCompletedMoutai206 = {
      meta: {
        id: 206,
        queryId: 'q-206',
        stockCode: '600519',
        stockName: '贵州茅台',
        assetType: 'stock' as const,
        reportType: 'detailed' as const,
        reportLanguage: 'zh' as const,
        createdAt: '2026-03-26T14:00:00Z',
      },
      summary: {
        analysisSummary: '自选批量分析完成后自动切换的茅台新报告 #206',
        operationAdvice: '加仓',
        trendPrediction: '看多',
        sentimentScore: 91,
      },
    };
    vi.mocked(systemConfigApi.getWatchlist).mockResolvedValue(['600519', 'AAPL']);
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [{ ...historyItem, id: 101, stockCode: '600519', stockName: '贵州茅台' }],
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 101 ? Promise.resolve(pinnedMoutai101) : Promise.resolve(batchCompletedMoutai206)
    ));
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValueOnce({
      accepted: [
        { taskId: 'batch-600519', stockCode: '600519', status: 'pending', assetType: 'stock' },
        { taskId: 'batch-aapl', stockCode: 'AAPL', status: 'pending', assetType: 'stock' },
      ],
      duplicates: [],
      message: '已提交 2 个任务',
    });

    render(
      <MemoryRouter initialEntries={['/?stock=600519&recordId=101']}>
        <HomePage />
      </MemoryRouter>,
    );
    expect(await screen.findByText('自选批量分析前的茅台锁定快照 #101')).toBeInTheDocument();

    fireEvent.click(await screen.findByRole('button', { name: '自选' }));
    const analyzeAllBtn = await screen.findByRole('button', { name: '分析全部' });
    await waitFor(() => expect(analyzeAllBtn).not.toBeDisabled());
    fireEvent.click(analyzeAllBtn);

    await waitFor(() => expect(vi.mocked(analysisApi.analyzeAsync)).toHaveBeenCalled());

    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 206, stockCode: '600519', stockName: '贵州茅台', createdAt: '2026-03-26T14:00:00Z' },
        { ...historyItem, id: 101, stockCode: '600519', stockName: '贵州茅台', createdAt: '2026-03-10T08:00:00Z' },
      ],
    });
    const batchStreamOptions = vi.mocked(useTaskStream).mock.calls.at(-1)?.[0];
    await act(async () => {
      batchStreamOptions?.onTaskCompleted?.({
        taskId: 'batch-600519',
        stockCode: '600519',
        stockName: '贵州茅台',
        status: 'completed',
        progress: 100,
        reportType: 'detailed',
        createdAt: '2026-03-26T14:00:00Z',
      });
    });

    expect(await screen.findByText('自选批量分析完成后自动切换的茅台新报告 #206')).toBeInTheDocument();
  });

  it('deep-links all first-run setup CTAs to the nextStepKey category and falls back to /settings', async () => {
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(systemConfigApi.getSetupStatus).mockResolvedValueOnce({
      isComplete: false,
      readyForSmoke: false,
      requiredMissingKeys: ['stock_list'],
      nextStepKey: 'stock_list',
      checks: [
        {
          key: 'llm_primary',
          title: 'LLM 主渠道',
          category: 'ai_model',
          required: true,
          status: 'configured',
          message: '已配置主模型',
        },
        {
          key: 'stock_list',
          title: '自选股',
          category: 'base',
          required: true,
          status: 'needs_action',
          message: '缺少自选股',
        },
      ],
    });

    const { unmount } = render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '去配置' }));
    expect(navigateMock).toHaveBeenLastCalledWith('/settings?category=base');

    fireEvent.click(screen.getByRole('button', { name: '前往系统设置' }));
    expect(navigateMock).toHaveBeenLastCalledWith('/settings?category=base');

    fireEvent.click(screen.getByRole('button', { name: '预览示例报告' }));
    expect(await screen.findByText('当前为内置示例报告（非实时行情）')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '前往系统设置' }));
    expect(navigateMock).toHaveBeenLastCalledWith('/settings?category=base');
    expect(navigateMock).toHaveBeenCalledTimes(3);

    unmount();
    navigateMock.mockReset();

    vi.mocked(systemConfigApi.getSetupStatus).mockResolvedValueOnce({
      isComplete: false,
      readyForSmoke: false,
      requiredMissingKeys: ['custom_step'],
      nextStepKey: 'unmatched_step',
      checks: [
        {
          key: 'llm_primary',
          title: 'LLM 主渠道',
          category: 'ai_model',
          required: true,
          status: 'needs_action',
          message: '缺少主模型配置',
        },
      ],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '去配置' }));
    expect(navigateMock).toHaveBeenCalledWith('/settings');
  });

  it('routes llm_agent model setup to ai_model and non-web-editable storage checks to base /settings', async () => {
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(systemConfigApi.getSetupStatus).mockResolvedValueOnce({
      isComplete: false,
      readyForSmoke: true,
      requiredMissingKeys: ['llm_agent'],
      nextStepKey: 'llm_agent',
      checks: [
        {
          key: 'llm_agent',
          title: 'Agent 渠道',
          category: 'agent',
          required: true,
          status: 'needs_action',
          message: 'Agent 工具调用需要 LiteLLM 模型配置；local CLI 主生成方式不会被自动继承。',
        },
      ],
    });

    const { unmount } = render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '去配置' }));
    expect(navigateMock).toHaveBeenLastCalledWith('/settings?category=ai_model');

    unmount();
    navigateMock.mockReset();

    vi.mocked(systemConfigApi.getSetupStatus).mockResolvedValueOnce({
      isComplete: false,
      readyForSmoke: true,
      requiredMissingKeys: ['storage'],
      nextStepKey: 'storage',
      checks: [
        {
          key: 'storage',
          title: '数据库 / 本地存储',
          category: 'system',
          required: true,
          status: 'needs_action',
          message: '数据库文件或所在目录不可写',
        },
      ],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '去配置' }));
    expect(navigateMock).toHaveBeenLastCalledWith('/settings');
  });

  it('falls back to base /settings guidance when llm_agent fails due to hidden text-only AGENT_GENERATION_BACKEND', async () => {
    vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
    vi.mocked(historyApi.getList).mockResolvedValue({ total: 0, page: 1, limit: 20, items: [] });
    vi.mocked(systemConfigApi.getSetupStatus).mockResolvedValueOnce({
      isComplete: false,
      readyForSmoke: true,
      requiredMissingKeys: ['llm_agent'],
      nextStepKey: 'llm_agent',
      checks: [
        {
          key: 'llm_agent',
          title: 'Agent 渠道',
          category: 'agent',
          required: true,
          status: 'needs_action',
          message: 'Agent 工具调用暂不支持 codex_cli text-only backend。',
        },
      ],
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '去配置' }));
    expect(navigateMock).toHaveBeenLastCalledWith('/settings');
  });

  it('wires live market review share button to the history record matching completed taskId and clears on rerun or unmatched history', async () => {
    const createObjectUrlSpy = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mr-share');
    const revokeObjectUrlSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined);
    const anchorClickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);

    try {
      vi.mocked(historyApi.getStockBarList).mockResolvedValue({ total: 0, items: [] });
      let marketHistoryItems = [
        {
          ...marketReviewHistoryItem,
          id: 999,
          queryId: 'mr-concurrent-other',
          createdAt: '2026-03-18T10:00:00Z',
        },
      ];
      vi.mocked(historyApi.getList).mockImplementation(async (params) => {
        if (params?.stockCode === 'MARKET') {
          return {
            total: marketHistoryItems.length,
            page: 1,
            limit: params.limit ?? 20,
            items: marketHistoryItems,
          };
        }
        return { total: 0, page: 1, limit: 20, items: [] };
      });
      vi.mocked(historyApi.getShareImage).mockResolvedValue(new Blob(['png'], { type: 'image/png' }));

      vi.mocked(analysisApi.triggerMarketReview)
        .mockResolvedValueOnce({
          status: 'accepted',
          sendNotification: true,
          message: '大盘复盘任务已提交',
          region: 'cn',
          taskId: 'mr-live-42',
        })
        .mockResolvedValueOnce({
          status: 'accepted',
          sendNotification: true,
          message: '大盘复盘任务已提交',
          region: 'cn',
          taskId: 'mr-unpersisted',
        })
        .mockResolvedValueOnce({
          status: 'accepted',
          sendNotification: true,
          message: '大盘复盘任务已提交',
          region: 'cn',
          taskId: 'mr-rerun-failed',
        });

      vi.mocked(analysisApi.getStatus).mockImplementation(async (taskId: string) => {
        if (taskId === 'mr-live-42') {
          marketHistoryItems = [
            {
              ...marketReviewHistoryItem,
              id: 999,
              queryId: 'mr-concurrent-other',
              createdAt: '2026-03-18T10:00:00Z',
            },
            {
              ...marketReviewHistoryItem,
              id: 42,
              queryId: 'mr-live-42',
              createdAt: '2026-03-18T09:59:00Z',
            },
          ];
          return {
            taskId: 'mr-live-42',
            status: 'completed',
            marketReviewReport: '实时大盘复盘正文 #42',
          };
        }
        if (taskId === 'mr-unpersisted') {
          return {
            taskId: 'mr-unpersisted',
            status: 'completed',
            marketReviewReport: '未持久化的大盘复盘正文',
          };
        }
        return {
          taskId,
          status: 'failed',
          error: '复盘生成失败',
        };
      });

      render(
        <MemoryRouter>
          <HomePage />
        </MemoryRouter>,
      );

      fireEvent.click(await screen.findByRole('button', { name: '大盘复盘' }));
      expect(await screen.findByText('实时大盘复盘正文 #42')).toBeInTheDocument();

      const shareButton = await screen.findByRole('button', { name: '分享' });
      fireEvent.click(shareButton);
      await waitFor(() => expect(historyApi.getShareImage).toHaveBeenCalledWith(42));
      expect(historyApi.getShareImage).not.toHaveBeenCalledWith(999);

      // Rerun whose taskId does not match any persisted history record hides Share instead of reusing id 999 or 42.
      fireEvent.click(screen.getByRole('button', { name: '大盘复盘' }));
      expect(await screen.findByText('未持久化的大盘复盘正文')).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: '分享' })).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: '已生成' })).not.toBeInTheDocument();

      // Rerun failure clears live report and association completely.
      fireEvent.click(screen.getByRole('button', { name: '大盘复盘' }));
      expect(await screen.findByText(/复盘生成失败/)).toBeInTheDocument();
      expect(screen.queryByText('未持久化的大盘复盘正文')).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: '分享' })).not.toBeInTheDocument();
    } finally {
      createObjectUrlSpy.mockRestore();
      revokeObjectUrlSpy.mockRestore();
      anchorClickSpy.mockRestore();
    }
  });
});
