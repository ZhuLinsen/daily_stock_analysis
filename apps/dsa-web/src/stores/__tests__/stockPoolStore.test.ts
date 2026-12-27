import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { analysisApi, DuplicateTaskError } from '../../api/analysis';
import { localizeParsedApiError } from '../../api/error';
import { historyApi } from '../../api/history';
import type {
  AnalysisReport,
  HistoryListResponse,
  StockBarResponse,
  TaskInfo,
  TaskListResponse,
} from '../../types/analysis';
import { getRecentStartDate, getTodayInShanghai } from '../../utils/format';
import { UI_LANGUAGE_STORAGE_KEY } from '../../utils/uiLanguage';
import {
  localizeStockPoolDuplicateError,
  localizeStockPoolInputError,
  useStockPoolStore,
} from '../stockPoolStore';

vi.mock('../../api/history', () => ({
  historyApi: {
    getList: vi.fn(),
    getDetail: vi.fn(),
    deleteRecords: vi.fn(),
    getStockBarList: vi.fn(),
  },
}));

vi.mock('../../api/analysis', async () => {
  const actual = await vi.importActual<typeof import('../../api/analysis')>('../../api/analysis');
  return {
    ...actual,
    analysisApi: {
      analyzeAsync: vi.fn(),
      getTasks: vi.fn(),
    },
  };
});

const historyItem = {
  id: 1,
  queryId: 'q-1',
  stockCode: '600519',
  stockName: '贵州茅台',
  sentimentScore: 82,
  operationAdvice: '买入',
  createdAt: '2026-03-18T08:00:00Z',
};

const stockBarItem = {
  id: 1,
  stockCode: '600519',
  stockName: '贵州茅台',
  sentimentScore: 82,
  operationAdvice: '买入',
  analysisCount: 1,
  lastAnalysisTime: '2026-03-18T08:00:00Z',
};

const historyReport = {
  meta: {
    id: 1,
    queryId: 'q-1',
    stockCode: '600519',
    stockName: '贵州茅台',
    reportType: 'detailed' as const,
    createdAt: '2026-03-18T08:00:00Z',
  },
  summary: {
    analysisSummary: '趋势维持强势',
    operationAdvice: '继续观察买点',
    trendPrediction: '短线震荡偏强',
    sentimentScore: 78,
  },
};

const marketReviewHistoryReport = {
  ...historyReport,
  meta: {
    ...historyReport.meta,
    id: 10,
    queryId: 'q-10',
    stockCode: '',
    stockName: '大盘复盘',
    reportType: 'market_review' as const,
  },
};

function createTask(overrides: Partial<TaskInfo> = {}): TaskInfo {
  return {
    taskId: 'task-1',
    stockCode: '600519',
    stockName: '贵州茅台',
    status: 'processing',
    progress: 50,
    reportType: 'detailed',
    createdAt: '2026-03-18T08:00:00Z',
    ...overrides,
  };
}

function createTaskListResponse(
  tasks: TaskInfo[],
  counts: Partial<Pick<TaskListResponse, 'pending' | 'processing' | 'total'>> = {},
): TaskListResponse {
  const pending = counts.pending ?? tasks.filter((task) => task.status === 'pending').length;
  const processing = counts.processing ?? tasks.filter((task) => task.status === 'processing').length;
  return {
    total: counts.total ?? tasks.length,
    pending,
    processing,
    tasks,
  };
}

function createDeferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe('stockPoolStore', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useStockPoolStore.getState().resetDashboardState();
    vi.mocked(analysisApi.getTasks).mockResolvedValue(createTaskListResponse([]));
  });

  it('loads initial history and auto-selects the first report', async () => {
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [historyItem],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(historyReport);

    await useStockPoolStore.getState().loadInitialHistory();

    const state = useStockPoolStore.getState();
    expect(state.historyItems).toHaveLength(1);
    expect(state.selectedReport?.meta.stockCode).toBe('600519');
    expect(state.isLoadingHistory).toBe(false);
    expect(state.isLoadingReport).toBe(false);
  });

  it('opens same-stock history trend and loads more records', async () => {
    const olderItem = {
      ...historyItem,
      id: 2,
      queryId: 'q-2',
      modelUsed: 'gemini/gemini-2.5-pro',
    };

    useStockPoolStore.setState({ selectedReport: historyReport });
    vi.mocked(historyApi.getList)
      .mockResolvedValueOnce({
        total: 2,
        page: 1,
        limit: 20,
        items: [historyItem],
      })
      .mockResolvedValueOnce({
        total: 2,
        page: 2,
        limit: 20,
        items: [olderItem],
      });

    await useStockPoolStore.getState().openHistoryTrend();

    let state = useStockPoolStore.getState();
    expect(state.isHistoryTrendOpen).toBe(true);
    expect(state.stockHistoryItems).toEqual([historyItem]);
    expect(state.stockHistoryHasMore).toBe(true);
    expect(historyApi.getList).toHaveBeenLastCalledWith({
      stockCode: '600519',
      page: 1,
      limit: 20,
    });

    await useStockPoolStore.getState().loadMoreStockHistory();

    state = useStockPoolStore.getState();
    expect(state.stockHistoryItems.map((item) => item.id)).toEqual([1, 2]);
    expect(state.stockHistoryHasMore).toBe(false);
    expect(historyApi.getList).toHaveBeenLastCalledWith({
      stockCode: '600519',
      page: 2,
      limit: 20,
    });
  });

  it('tracks injected selected report id across pagination and clears it once returned by server', async () => {
    const oldestSelectedReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 1,
        stockCode: '000660.SZ',
        createdAt: '2026-05-01T08:00:00Z',
      },
    };
    const page1Sz = {
      ...historyItem,
      id: 20,
      queryId: 'q-20',
      stockCode: '000660.SZ',
      sentimentScore: 70,
      createdAt: '2026-05-10T08:00:00Z',
    };
    const page2Sz = {
      ...historyItem,
      id: 19,
      queryId: 'q-19',
      stockCode: '000660.SZ',
      sentimentScore: 62,
      createdAt: '2026-05-09T08:00:00Z',
    };
    const page2Selected = {
      ...historyItem,
      id: 1,
      queryId: 'q-1',
      stockCode: '000660.SZ',
      sentimentScore: 40,
      createdAt: '2026-05-01T08:00:00Z',
    };

    useStockPoolStore.setState({ selectedReport: oldestSelectedReport });
    vi.mocked(historyApi.getList)
      .mockResolvedValueOnce({
        total: 3,
        page: 1,
        limit: 20,
        items: [page1Sz],
      })
      .mockResolvedValueOnce({
        total: 3,
        page: 2,
        limit: 20,
        items: [page2Sz, page2Selected],
      });

    await useStockPoolStore.getState().openHistoryTrend();

    let state = useStockPoolStore.getState();
    expect(state.stockHistoryInjectedReportId).toBe(1);
    expect(state.stockHistoryHasMore).toBe(true);
    expect(state.stockHistoryItems.map((item) => item.id)).toEqual([1, 20]);
    expect(state.stockHistoryPage1Items.map((item) => item.id)).toEqual([20]);

    await useStockPoolStore.getState().loadMoreStockHistory();

    state = useStockPoolStore.getState();
    expect(state.stockHistoryInjectedReportId).toBeNull();
    expect(state.stockHistoryHasMore).toBe(false);
    expect(state.stockHistoryItems.map((item) => item.id)).toEqual([1, 20, 19]);
    // Page-1 snapshot remains pinned to the raw page-1 server response.
    expect(state.stockHistoryPage1Items.map((item) => item.id)).toEqual([20]);
  });

  it('keeps page-1 delta snapshot isolated from count()-vs-OFFSET deletion races on page 2', async () => {
    const oldestSelectedReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 1,
        stockCode: '000660.SZ',
        createdAt: '2026-05-01T08:00:00Z',
      },
    };
    const page1Sz = {
      ...historyItem,
      id: 20,
      queryId: 'q-20',
      stockCode: '000660.SZ',
      sentimentScore: 70,
      createdAt: '2026-05-10T08:00:00Z',
    };
    const page2StaleSelected = {
      ...historyItem,
      id: 1,
      queryId: 'q-1',
      stockCode: '000660.SZ',
      sentimentScore: 40,
      createdAt: '2026-05-01T08:00:00Z',
    };
    const reloadedSzPrev = {
      ...historyItem,
      id: 19,
      queryId: 'q-19',
      stockCode: '000660.SZ',
      sentimentScore: 62,
      createdAt: '2026-05-09T08:00:00Z',
    };

    useStockPoolStore.setState({ selectedReport: oldestSelectedReport });
    vi.mocked(historyApi.getList)
      .mockResolvedValueOnce({
        total: 3,
        page: 1,
        limit: 20,
        items: [page1Sz],
      })
      // Simulate delete committed between count() (still 3) and OFFSET 20 (skips id 19).
      .mockResolvedValueOnce({
        total: 3,
        page: 2,
        limit: 20,
        items: [page2StaleSelected],
      })
      // If a subsequent page returns empty despite stale/higher total, stop offering Load More.
      .mockResolvedValueOnce({
        total: 3,
        page: 3,
        limit: 20,
        items: [],
      })
      .mockResolvedValueOnce({
        total: 2,
        page: 1,
        limit: 20,
        items: [page1Sz, reloadedSzPrev],
      });

    await useStockPoolStore.getState().openHistoryTrend();
    expect(useStockPoolStore.getState().stockHistoryPage1Items.map((item) => item.id)).toEqual([20]);

    await useStockPoolStore.getState().loadMoreStockHistory();
    let state = useStockPoolStore.getState();
    expect(state.stockHistoryInjectedReportId).toBeNull();
    // Stale total=3 with only 2 distinct loaded items ([1, 20]) keeps hasMore=true,
    // and page-1 snapshot must NOT absorb the shifted page-2 record (id 1).
    expect(state.stockHistoryHasMore).toBe(true);
    expect(state.stockHistoryPage1Items.map((item) => item.id)).toEqual([20]);

    await useStockPoolStore.getState().loadMoreStockHistory();
    state = useStockPoolStore.getState();
    expect(state.stockHistoryHasMore).toBe(false);
    expect(state.stockHistoryPage1Items.map((item) => item.id)).toEqual([20]);

    await useStockPoolStore.getState().openHistoryTrend();
    state = useStockPoolStore.getState();
    expect(state.stockHistoryPage1Items.map((item) => item.id)).toEqual([20, 19]);
  });

  it('deduplicates same-stock trend records when loading more pages', async () => {
    const duplicateCurrentItem = {
      ...historyItem,
      id: 1,
      queryId: 'q-1',
    };
    const olderPageItem = {
      ...historyItem,
      id: 2,
      queryId: 'q-2',
      modelUsed: 'gemini/gemini-2.5-pro',
    };
    const thirdItem = {
      ...historyItem,
      id: 3,
      queryId: 'q-3',
      modelUsed: 'gemini/gemini-2.5-flash',
    };

    useStockPoolStore.setState({ selectedReport: historyReport });
    vi.mocked(historyApi.getList)
      .mockResolvedValueOnce({
        total: 3,
        page: 1,
        limit: 20,
        items: [olderPageItem],
      })
      .mockResolvedValueOnce({
        total: 3,
        page: 2,
        limit: 20,
        items: [duplicateCurrentItem, thirdItem],
      });

    await useStockPoolStore.getState().openHistoryTrend();
    await useStockPoolStore.getState().loadMoreStockHistory();

    const state = useStockPoolStore.getState();
    expect(state.stockHistoryItems.map((item) => item.id)).toEqual([1, 2, 3]);
  });

  it('does not inject the current report when it is outside the selected history time range', async () => {
    const oldSelectedReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 5,
        queryId: 'q-old',
        createdAt: '2020-01-01T08:00:00Z',
      },
    };

    useStockPoolStore.setState({
      selectedReport: oldSelectedReport,
      stockHistoryFilters: {
        range: '30d',
        model: 'all',
        sort: 'desc',
      },
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [
        {
          ...historyItem,
          id: 6,
          queryId: 'q-in-range',
          createdAt: '2026-03-18T08:00:00Z',
        },
      ],
    });

    await useStockPoolStore.getState().openHistoryTrend();

    const state = useStockPoolStore.getState();
    expect(state.stockHistoryItems).toHaveLength(1);
    expect(state.stockHistoryItems[0].id).toBe(6);
    expect(state.stockHistoryItems[0].id).not.toBe(5);
    expect(historyApi.getList).toHaveBeenCalledWith({
      stockCode: '600519',
      startDate: getRecentStartDate(30),
      endDate: getTodayInShanghai(),
      page: 1,
      limit: 20,
    });
  });

  it('loads market-review trend history when selecting a market-review report', async () => {
    const marketItem = {
      ...historyItem,
      id: 10,
      queryId: 'market-review-q-10',
      stockCode: 'MARKET',
      stockName: '大盘复盘',
      reportType: 'market_review' as const,
    };
    useStockPoolStore.setState({
      selectedReport: historyReport,
      isHistoryTrendOpen: true,
      stockHistoryItems: [{ ...historyItem, modelUsed: 'gemini/gemini-2.5-pro' }],
      stockHistoryTotal: 12,
      stockHistoryPage: 3,
      stockHistoryHasMore: true,
    });

    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [marketItem],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(marketReviewHistoryReport);

    await useStockPoolStore.getState().selectHistoryItem(1);

    const state = useStockPoolStore.getState();
    expect(state.selectedReport?.meta.reportType).toBe('market_review');
    expect(state.isHistoryTrendOpen).toBe(true);
    expect(state.stockHistoryItems).toEqual([marketItem]);
    expect(state.stockHistoryTotal).toBe(1);
    expect(state.stockHistoryPage).toBe(1);
    expect(state.stockHistoryHasMore).toBe(false);
    expect(state.isLoadingStockHistory).toBe(false);
    expect(state.isLoadingMoreStockHistory).toBe(false);
    expect(historyApi.getList).toHaveBeenCalledWith({
      stockCode: 'MARKET',
      reportType: 'market_review',
      page: 1,
      limit: 20,
    });
  });

  it('loads market review history through the dedicated MARKET filter', async () => {
    const marketItem = {
      ...historyItem,
      id: 10,
      queryId: 'market-review-q-10',
      stockCode: 'MARKET',
      stockName: '大盘复盘',
      reportType: 'market_review' as const,
      operationAdvice: '查看复盘',
      sentimentScore: 50,
    };
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 10,
      items: [marketItem],
    });

    await useStockPoolStore.getState().loadMarketReviewHistory();

    const state = useStockPoolStore.getState();
    expect(state.marketReviewHistoryItems).toEqual([marketItem]);
    expect(state.marketReviewHistoryHasMore).toBe(false);
    expect(historyApi.getList).toHaveBeenCalledWith({
      stockCode: 'MARKET',
      reportType: 'market_review',
      page: 1,
      limit: 10,
    });
  });

  it('deduplicates market review history after silent refresh shifts pagination', async () => {
    const createMarketReviewItem = (id: number) => ({
      ...historyItem,
      id,
      queryId: `market-review-q-${id}`,
      stockCode: 'MARKET',
      stockName: '大盘复盘',
      reportType: 'market_review' as const,
    });
    const loadedItems = Array.from({ length: 20 }, (_, index) => createMarketReviewItem(index + 1));
    const newlyCompletedItem = createMarketReviewItem(21);

    useStockPoolStore.setState({
      marketReviewHistoryItems: loadedItems,
      marketReviewHistoryPage: 2,
      marketReviewHistoryHasMore: true,
    });
    vi.mocked(historyApi.getList)
      .mockResolvedValueOnce({
        total: 21,
        page: 1,
        limit: 10,
        items: [newlyCompletedItem, ...loadedItems.slice(0, 9)],
      })
      .mockResolvedValueOnce({
        total: 21,
        page: 3,
        limit: 10,
        items: [loadedItems[19]],
      });

    await useStockPoolStore.getState().refreshMarketReviewHistory(true);
    await useStockPoolStore.getState().loadMoreMarketReviewHistory();

    const state = useStockPoolStore.getState();
    expect(state.marketReviewHistoryItems.map((item) => item.id)).toEqual([
      21,
      ...Array.from({ length: 20 }, (_, index) => index + 1),
    ]);
    expect(state.marketReviewHistoryHasMore).toBe(false);
    expect(historyApi.getList).toHaveBeenLastCalledWith({
      stockCode: 'MARKET',
      reportType: 'market_review',
      page: 3,
      limit: 10,
    });
  });

  it('deletes the selected market review history record and clears the open market report', async () => {
    const marketItem = {
      ...historyItem,
      id: 10,
      queryId: 'market-review-q-10',
      stockCode: 'MARKET',
      stockName: '大盘复盘',
      reportType: 'market_review' as const,
    };
    useStockPoolStore.setState({
      marketReviewHistoryItems: [marketItem],
      selectedMarketReviewHistoryIds: [10],
      selectedReport: marketReviewHistoryReport,
    });

    vi.mocked(historyApi.deleteRecords).mockResolvedValue({ deleted: 1 });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 10,
      items: [],
    });

    await useStockPoolStore.getState().deleteSelectedMarketReviewHistory();

    const state = useStockPoolStore.getState();
    expect(historyApi.deleteRecords).toHaveBeenCalledWith([10]);
    expect(state.marketReviewHistoryItems).toEqual([]);
    expect(state.selectedMarketReviewHistoryIds).toEqual([]);
    expect(state.selectedReport).toBeNull();
  });

  it('deletes selected history and clears the selected report when nothing remains', async () => {
    useStockPoolStore.setState({
      historyItems: [historyItem],
      selectedHistoryIds: [1],
      selectedReport: historyReport,
    });

    vi.mocked(historyApi.deleteRecords).mockResolvedValue({ deleted: 1 });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 0,
      page: 1,
      limit: 20,
      items: [],
    });

    await useStockPoolStore.getState().deleteSelectedHistory();

    const state = useStockPoolStore.getState();
    expect(state.historyItems).toHaveLength(0);
    expect(state.selectedHistoryIds).toHaveLength(0);
    expect(state.selectedReport).toBeNull();
    expect(historyApi.getList).toHaveBeenCalledTimes(1);
  });

  it('falls back to the next history report after deleting the currently selected item', async () => {
    const nextHistoryItem = {
      ...historyItem,
      id: 2,
      queryId: 'q-2',
      stockCode: 'AAPL',
      stockName: 'Apple',
    };
    const nextHistoryReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 2,
        queryId: 'q-2',
        stockCode: 'AAPL',
        stockName: 'Apple',
      },
    };

    useStockPoolStore.setState({
      historyItems: [historyItem, nextHistoryItem],
      selectedHistoryIds: [1],
      selectedReport: historyReport,
    });

    vi.mocked(historyApi.deleteRecords).mockResolvedValue({ deleted: 1 });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [nextHistoryItem],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(nextHistoryReport);

    await useStockPoolStore.getState().deleteSelectedHistory();

    const state = useStockPoolStore.getState();
    expect(state.historyItems).toHaveLength(1);
    expect(state.historyItems[0].id).toBe(2);
    expect(state.selectedReport?.meta.id).toBe(2);
    expect(state.selectedReport?.meta.stockCode).toBe('AAPL');
  });

  it('surfaces duplicate task errors without replacing the dashboard error state', async () => {
    vi.mocked(analysisApi.analyzeAsync).mockRejectedValue(
      new DuplicateTaskError('600519', 'task-1', '股票 600519 正在分析中'),
    );

    useStockPoolStore.getState().setQuery('600519');
    await useStockPoolStore.getState().submitAnalysis();

    const state = useStockPoolStore.getState();
    expect(state.duplicateError).toContain('600519');
    expect(state.error).toBeNull();
    expect(state.isAnalyzing).toBe(false);
  });

  it('rejects obviously invalid mixed alphanumeric input before calling the API', async () => {
    useStockPoolStore.getState().setQuery('00aaaaa');

    await useStockPoolStore.getState().submitAnalysis();

    const state = useStockPoolStore.getState();
    expect(state.inputError).toBe('请输入有效的股票代码或股票名称');
    expect(state.isAnalyzing).toBe(false);
    expect(analysisApi.analyzeAsync).not.toHaveBeenCalled();
  });

  it('accepts typed ASX suffix codes and normalizes them to upper case', async () => {
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValue({
      taskId: 'task-au-1',
      stockCode: 'A2M.AX',
      status: 'pending',
      message: 'accepted',
    } as never);

    useStockPoolStore.getState().setQuery('a2m.ax');
    await useStockPoolStore.getState().submitAnalysis();

    const state = useStockPoolStore.getState();
    expect(state.inputError).toBeUndefined();
    expect(analysisApi.analyzeAsync).toHaveBeenCalledWith(expect.objectContaining({
      stockCode: 'A2M.AX',
    }));
  });

  it('rejects malformed ASX-like input before calling the API', async () => {
    useStockPoolStore.getState().setQuery('TOOLONG7.AX');

    await useStockPoolStore.getState().submitAnalysis();

    expect(useStockPoolStore.getState().inputError).toBe('请输入有效的股票代码或股票名称');
    expect(analysisApi.analyzeAsync).not.toHaveBeenCalled();
  });

  it('accepts HK suffix codes from autocomplete without local validation errors', async () => {
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValue({
      taskId: 'task-hk-1',
      stockCode: '00700.HK',
      status: 'pending',
      message: 'accepted',
    } as never);

    await useStockPoolStore.getState().submitAnalysis({
      stockCode: '00700.HK',
      stockName: '腾讯控股',
      originalQuery: '00700',
      selectionSource: 'autocomplete',
    });

    const state = useStockPoolStore.getState();
    expect(state.inputError).toBeUndefined();
    expect(state.isAnalyzing).toBe(false);
    expect(analysisApi.analyzeAsync).toHaveBeenCalledWith(expect.objectContaining({
      stockCode: '00700.HK',
      reportType: 'detailed',
      stockName: '腾讯控股',
      originalQuery: '00700',
      selectionSource: 'autocomplete',
      notify: true,
    }));
  });

  it('accepts a registered SH index canonical from autocomplete without local validation errors', async () => {
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValue({
      taskId: 'task-index-1',
      stockCode: 'sh000016',
      status: 'pending',
      message: 'accepted',
    } as never);

    await useStockPoolStore.getState().submitAnalysis({
      stockCode: 'sh000016',
      stockName: '上证50',
      originalQuery: 'sh000016',
      selectionSource: 'autocomplete',
    });

    const state = useStockPoolStore.getState();
    expect(state.inputError).toBeUndefined();
    expect(state.isAnalyzing).toBe(false);
    expect(analysisApi.analyzeAsync).toHaveBeenCalledWith(expect.objectContaining({
      stockCode: 'SH000016',
      reportType: 'detailed',
      stockName: '上证50',
      originalQuery: 'sh000016',
      selectionSource: 'autocomplete',
      notify: true,
    }));
  });

  it('accepts a registered CSI index canonical from autocomplete', async () => {
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValue({
      taskId: 'task-csi-1',
      stockCode: 'csi930955',
      status: 'pending',
      message: 'accepted',
    } as never);

    await useStockPoolStore.getState().submitAnalysis({
      stockCode: 'csi930955',
      stockName: '红利低波100',
      originalQuery: 'csi930955',
      selectionSource: 'autocomplete',
    });

    const state = useStockPoolStore.getState();
    expect(state.inputError).toBeUndefined();
    expect(state.isAnalyzing).toBe(false);
    expect(analysisApi.analyzeAsync).toHaveBeenCalledWith(expect.objectContaining({
      stockCode: 'CSI930955',
      reportType: 'detailed',
      stockName: '红利低波100',
      originalQuery: 'csi930955',
      selectionSource: 'autocomplete',
      notify: true,
    }));
  });

  it('merges newly discovered history items during silent refresh', async () => {
    useStockPoolStore.setState({
      historyItems: [historyItem],
      currentPage: 1,
      hasMore: true,
    });

    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 2, queryId: 'q-2', stockCode: 'AAPL', stockName: 'Apple' },
        historyItem,
      ],
    });

    await useStockPoolStore.getState().refreshHistory(true);

    const state = useStockPoolStore.getState();
    expect(state.historyItems.map((item) => item.id)).toEqual([2, 1]);
    expect(state.currentPage).toBe(1);
  });

  it('selects the newest report for the completed task stock during silent refresh', async () => {
    const latestItem = {
      ...historyItem,
      id: 2,
      queryId: 'q-2',
      createdAt: '2026-03-18T09:00:00Z',
    };
    const latestReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 2,
        queryId: 'q-2',
        createdAt: '2026-03-18T09:00:00Z',
      },
    };

    useStockPoolStore.setState({
      historyItems: [historyItem],
      selectedReport: historyReport,
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [latestItem, historyItem],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(latestReport);

    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      status: 'completed',
      progress: 100,
    }));

    const state = useStockPoolStore.getState();
    expect(historyApi.getDetail).toHaveBeenCalledWith(2);
    expect(state.historyItems.map((item) => item.id)).toEqual([2, 1]);
    expect(state.selectedReport?.meta.id).toBe(2);
  });

  it('selects the completed-task report after an overlapping refresh supersedes the original request', async () => {
    const latestItem = {
      ...historyItem,
      id: 2,
      queryId: 'q-2',
      createdAt: '2026-03-18T09:00:00Z',
    };
    const latestReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 2,
        queryId: 'q-2',
        createdAt: '2026-03-18T09:00:00Z',
      },
    };
    const completedRefresh = createDeferred<HistoryListResponse>();
    const overlappingRefresh = createDeferred<HistoryListResponse>();

    useStockPoolStore.setState({
      historyItems: [historyItem],
      selectedReport: historyReport,
    });
    vi.mocked(historyApi.getList)
      .mockReturnValueOnce(completedRefresh.promise)
      .mockReturnValueOnce(overlappingRefresh.promise);
    vi.mocked(historyApi.getDetail).mockResolvedValue(latestReport);

    const completedRefreshPromise = useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      status: 'completed',
      progress: 100,
    }));
    const overlappingRefreshPromise = useStockPoolStore.getState().refreshHistory(true);

    overlappingRefresh.resolve({
      total: 2,
      page: 1,
      limit: 20,
      items: [latestItem, historyItem],
    });
    await overlappingRefreshPromise;

    completedRefresh.resolve({
      total: 2,
      page: 1,
      limit: 20,
      items: [latestItem, historyItem],
    });
    await completedRefreshPromise;

    const state = useStockPoolStore.getState();
    expect(historyApi.getDetail).toHaveBeenCalledTimes(1);
    expect(historyApi.getDetail).toHaveBeenCalledWith(2);
    expect(state.historyItems.map((item) => item.id)).toEqual([2, 1]);
    expect(state.selectedReport?.meta.id).toBe(2);
  });

  it('selects the newest completed-task report when stock codes use equivalent aliases', async () => {
    const olderTencentItem = {
      ...historyItem,
      id: 10,
      queryId: 'q-10',
      stockCode: 'HK00700',
      stockName: '腾讯控股',
    };
    const olderTencentReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 10,
        queryId: 'q-10',
        stockCode: 'HK00700',
        stockName: '腾讯控股',
      },
    };
    const latestTencentItem = {
      ...olderTencentItem,
      id: 11,
      queryId: 'q-11',
      stockCode: '00700.HK',
      createdAt: '2026-03-18T09:00:00Z',
    };
    const latestTencentReport = {
      ...olderTencentReport,
      meta: {
        ...olderTencentReport.meta,
        id: 11,
        queryId: 'q-11',
        stockCode: '00700.HK',
        createdAt: '2026-03-18T09:00:00Z',
      },
    };

    useStockPoolStore.setState({
      historyItems: [olderTencentItem],
      selectedReport: olderTencentReport,
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [latestTencentItem, olderTencentItem],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(latestTencentReport);

    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      stockCode: '00700.HK',
      stockName: '腾讯控股',
      status: 'completed',
      progress: 100,
    }));

    const state = useStockPoolStore.getState();
    expect(historyApi.getDetail).toHaveBeenCalledWith(11);
    expect(state.historyItems.map((item) => item.id)).toEqual([11, 10]);
    expect(state.selectedReport?.meta.id).toBe(11);
  });

  it('auto-selects the same-code index report, not the bare stock report, on index task completion', async () => {
    const indexItem = {
      ...historyItem,
      id: 20,
      queryId: 'q-20',
      stockCode: 'sh000016',
      stockName: '上证50',
      assetType: 'index' as const,
    };
    const stockItem = {
      ...historyItem,
      id: 21,
      queryId: 'q-21',
      stockCode: '000016',
      stockName: '深康佳A',
      assetType: 'stock' as const,
    };
    const indexReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 20,
        queryId: 'q-20',
        stockCode: 'sh000016',
        stockName: '上证50',
        assetType: 'index' as const,
      },
    };

    useStockPoolStore.setState({
      historyItems: [],
      selectedReport: null,
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [indexItem, stockItem],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValue(indexReport);

    // The completed index task carries its parser asset type; the bare
    // same-code stock row must not capture the selection.
    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      stockCode: 'sh000016',
      status: 'completed',
      progress: 100,
      assetType: 'index',
    }));

    const state = useStockPoolStore.getState();
    expect(historyApi.getDetail).toHaveBeenCalledWith(20);
    expect(historyApi.getDetail).not.toHaveBeenCalledWith(21);
    expect(state.selectedReport?.meta.stockCode).toBe('sh000016');
    expect(state.selectedReport?.meta.assetType).toBe('index');
  });

  it('carries report.meta.assetType into the history-trend item derived from the selected report (PR #2312)', async () => {
    const indexReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 30,
        queryId: 'q-30',
        stockCode: 'sh000016',
        stockName: '上证50',
        assetType: 'index' as const,
      },
    };
    useStockPoolStore.setState({ selectedReport: indexReport });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [historyItem],
    });

    await useStockPoolStore.getState().openHistoryTrend();

    const state = useStockPoolStore.getState();
    expect(state.stockHistoryItems).toHaveLength(2);
    const derived = state.stockHistoryItems.find((item) => item.stockCode === 'sh000016');
    expect(derived).toBeDefined();
    expect(derived?.assetType).toBe('index');
  });

  it('does not replace the selected report when another stock task completes', async () => {
    const otherReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 3,
        queryId: 'q-3',
        stockCode: 'AAPL',
        stockName: 'Apple',
      },
    };
    const latestItem = {
      ...historyItem,
      id: 2,
      queryId: 'q-2',
      createdAt: '2026-03-18T09:00:00Z',
    };

    useStockPoolStore.setState({
      historyItems: [historyItem],
      selectedReport: otherReport,
    });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [latestItem, historyItem],
    });

    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      status: 'completed',
      progress: 100,
    }));

    const state = useStockPoolStore.getState();
    expect(historyApi.getDetail).not.toHaveBeenCalled();
    expect(state.historyItems.map((item) => item.id)).toEqual([2, 1]);
    expect(state.selectedReport?.meta.stockCode).toBe('AAPL');
  });

  it('does not auto-switch to completed-task latest when the selected report changed before the refresh response returns', async () => {
    const latestItem = {
      ...historyItem,
      id: 2,
      queryId: 'q-2',
      createdAt: '2026-03-18T09:00:00Z',
    };
    const latestCompletedReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 2,
        queryId: 'q-2',
        createdAt: '2026-03-18T09:00:00Z',
      },
    };
    const switchedReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 3,
        queryId: 'q-3',
      },
    };
    const completedRefreshResponse = createDeferred<HistoryListResponse>();

    useStockPoolStore.setState({
      historyItems: [historyItem],
      selectedReport: historyReport,
    });
    vi.mocked(historyApi.getList).mockReturnValue(completedRefreshResponse.promise);
    vi.mocked(historyApi.getDetail).mockResolvedValue(latestCompletedReport);

    const completedRefreshPromise = useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      status: 'completed',
      progress: 100,
    }));

    useStockPoolStore.setState({
      selectedReport: switchedReport,
    });

    completedRefreshResponse.resolve({
      total: 2,
      page: 1,
      limit: 20,
      items: [latestItem, historyItem],
    });
    await completedRefreshPromise;

    const state = useStockPoolStore.getState();
    expect(state.historyItems.map((item) => item.id)).toEqual([2, 1]);
    expect(state.selectedReport?.meta.id).toBe(3);
    expect(historyApi.getDetail).not.toHaveBeenCalled();
  });

  it('does not auto-switch report when user selection is pending during completed-task refresh', async () => {
    const latestItem = {
      ...historyItem,
      id: 2,
      queryId: 'q-2',
      createdAt: '2026-03-18T09:00:00Z',
    };
    const completedRefreshResponse = createDeferred<HistoryListResponse>();
    const userSelectionDetail = createDeferred<AnalysisReport>();
    const userSelectionReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 3,
        queryId: 'q-3',
        stockCode: 'AAPL',
        stockName: 'Apple',
        createdAt: '2026-03-18T07:00:00Z',
      },
    };
    const latestCompletedReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 2,
        queryId: 'q-2',
        createdAt: '2026-03-18T09:00:00Z',
      },
    };

    useStockPoolStore.setState({
      historyItems: [
        historyItem,
        {
          ...historyItem,
          id: 3,
          queryId: 'q-3',
          stockCode: 'AAPL',
          stockName: 'Apple',
          createdAt: '2026-03-18T07:00:00Z',
        },
      ],
      selectedReport: historyReport,
    });
    vi.mocked(historyApi.getList).mockReturnValueOnce(completedRefreshResponse.promise);
    vi.mocked(historyApi.getDetail)
      .mockReturnValueOnce(userSelectionDetail.promise)
      .mockResolvedValue(latestCompletedReport);

    const completedRefreshPromise = useStockPoolStore.getState().refreshHistoryForCompletedTask(
      createTask({
        status: 'completed',
        progress: 100,
      }),
    );
    const manualSelectionPromise = useStockPoolStore.getState().selectHistoryItem(3);

    completedRefreshResponse.resolve({
      total: 2,
      page: 1,
      limit: 20,
      items: [latestItem, historyItem],
    });
    await completedRefreshPromise;

    const midState = useStockPoolStore.getState();
    expect(midState.selectedReport?.meta.id).toBe(historyReport.meta.id);
    expect(historyApi.getDetail).toHaveBeenCalledWith(3);
    expect(historyApi.getDetail).toHaveBeenCalledTimes(1);

    userSelectionDetail.resolve(userSelectionReport);
    await manualSelectionPromise;

    const state = useStockPoolStore.getState();
    expect(state.selectedReport?.meta.id).toBe(3);
    expect(state.selectedReport?.meta.stockCode).toBe('AAPL');
    expect(state.historyItems.map((item) => item.id)).toEqual([2, 1, 3]);
  });

  it('ignores late history responses after dashboard reset', async () => {
    const deferred = createDeferred<{
      total: number;
      page: number;
      limit: number;
      items: typeof historyItem[];
    }>();

    vi.mocked(historyApi.getList).mockImplementation(() => deferred.promise);

    const loadPromise = useStockPoolStore.getState().loadInitialHistory();
    useStockPoolStore.getState().resetDashboardState();

    deferred.resolve({
      total: 1,
      page: 1,
      limit: 20,
      items: [historyItem],
    });

    await loadPromise;

    const state = useStockPoolStore.getState();
    expect(state.historyItems).toHaveLength(0);
    expect(state.isLoadingHistory).toBe(false);
    expect(state.currentPage).toBe(1);
  });

  it('tracks task lifecycle updates and resets all dashboard state', () => {
    const pendingTask = {
      taskId: 'task-1',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'pending' as const,
      progress: 0,
      reportType: 'detailed',
      createdAt: '2026-03-18T08:00:00Z',
    };

    useStockPoolStore.getState().syncTaskCreated(pendingTask);
    useStockPoolStore.getState().syncTaskUpdated({
      ...pendingTask,
      status: 'processing',
      progress: 60,
    });

    let state = useStockPoolStore.getState();
    expect(state.activeTasks).toHaveLength(1);
    expect(state.activeTasks[0].status).toBe('processing');

    useStockPoolStore.getState().removeTask('task-1');
    state = useStockPoolStore.getState();
    expect(state.activeTasks).toHaveLength(0);

    useStockPoolStore.setState({
      query: 'AAPL',
      selectedHistoryIds: [1],
      selectedReport: historyReport,
      markdownDrawerOpen: true,
      activeTasks: [
        {
          ...pendingTask,
          taskId: 'task-2',
          status: 'processing',
          progress: 80,
        },
      ],
    });

    useStockPoolStore.getState().resetDashboardState();
    state = useStockPoolStore.getState();
    expect(state.activeTasks).toHaveLength(0);
    expect(state.query).toBe('');
    expect(state.selectedHistoryIds).toHaveLength(0);
    expect(state.selectedReport).toBeNull();
    expect(state.markdownDrawerOpen).toBe(false);
  });

  it('ignores late task updates after a task has been removed', () => {
    const pendingTask = {
      taskId: 'task-1',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'pending' as const,
      progress: 0,
      reportType: 'detailed',
      createdAt: '2026-03-18T08:00:00Z',
    };

    useStockPoolStore.getState().syncTaskCreated(pendingTask);
    useStockPoolStore.getState().removeTask('task-1');
    useStockPoolStore.getState().syncTaskUpdated({
      ...pendingTask,
      status: 'processing',
      progress: 35,
    });
    useStockPoolStore.getState().syncTaskCreated(pendingTask);

    expect(useStockPoolStore.getState().activeTasks).toHaveLength(0);
  });

  it('ignores unknown task updates after dashboard reset', () => {
    const pendingTask = {
      taskId: 'task-1',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'pending' as const,
      progress: 0,
      reportType: 'detailed',
      createdAt: '2026-03-18T08:00:00Z',
    };

    useStockPoolStore.getState().syncTaskCreated(pendingTask);
    useStockPoolStore.getState().resetDashboardState();
    useStockPoolStore.getState().syncTaskUpdated({
      ...pendingTask,
      status: 'processing',
      progress: 35,
    });

    const state = useStockPoolStore.getState();
    expect(state.activeTasks).toHaveLength(0);
  });

  it('does not backfill unknown failed tasks from SSE updates', () => {
    useStockPoolStore.getState().syncTaskFailed({
      taskId: 'task-404',
      stockCode: 'AAPL',
      stockName: 'Apple',
      status: 'failed',
      progress: 100,
      reportType: 'detailed',
      createdAt: '2026-03-18T08:00:00Z',
      error: '分析失败',
    });

    const state = useStockPoolStore.getState();
    expect(state.activeTasks).toHaveLength(0);
    expect(state.error).toBeTruthy();
  });

  it('reconciles active tasks from a complete empty backend snapshot without dismissing them', async () => {
    const staleTask = createTask();
    useStockPoolStore.getState().syncTaskCreated(staleTask);
    vi.mocked(analysisApi.getTasks).mockResolvedValue(createTaskListResponse([]));

    await useStockPoolStore.getState().refreshActiveTasks();

    expect(analysisApi.getTasks).toHaveBeenCalledWith({
      status: 'pending,processing,cancel_requested',
      limit: 100,
    });
    expect(useStockPoolStore.getState().activeTasks).toHaveLength(0);

    useStockPoolStore.getState().syncTaskCreated(staleTask);
    expect(useStockPoolStore.getState().activeTasks).toEqual([staleTask]);
  });

  it('does not prune tasks created after an active-task refresh request started', async () => {
    const emptySnapshot = createDeferred<TaskListResponse>();
    const createdTask = createTask({
      taskId: 'task-created-after-request',
      status: 'pending',
      progress: 0,
    });
    const updatedTask = {
      ...createdTask,
      status: 'processing' as const,
      progress: 35,
    };
    vi.mocked(analysisApi.getTasks).mockReturnValue(emptySnapshot.promise);

    const refreshPromise = useStockPoolStore.getState().refreshActiveTasks();
    useStockPoolStore.getState().syncTaskCreated(createdTask);

    emptySnapshot.resolve(createTaskListResponse([]));
    await refreshPromise;

    expect(useStockPoolStore.getState().activeTasks).toEqual([createdTask]);

    useStockPoolStore.getState().syncTaskUpdated(updatedTask);
    expect(useStockPoolStore.getState().activeTasks).toEqual([updatedTask]);
  });

  it('upserts pending and processing tasks from the backend snapshot', async () => {
    const existingTask = createTask({ taskId: 'task-existing', progress: 30 });
    const updatedTask = createTask({ taskId: 'task-existing', progress: 80, message: 'LLM 正在生成分析结果' });
    const newTask = createTask({
      taskId: 'task-new',
      stockCode: '000001',
      stockName: '平安银行',
      status: 'pending',
      progress: 0,
    });
    useStockPoolStore.getState().syncTaskCreated(existingTask);
    vi.mocked(analysisApi.getTasks).mockResolvedValue(
      createTaskListResponse([updatedTask, newTask]),
    );

    await useStockPoolStore.getState().refreshActiveTasks();

    expect(useStockPoolStore.getState().activeTasks).toEqual([updatedTask, newTask]);
  });

  it('does not let a stale active-task snapshot regress SSE progress or overwrite its stage message (OR-COR-d7087714)', async () => {
    const staleSnapshot = createDeferred<TaskListResponse>();
    const initialTask = createTask({
      taskId: 'task-mr-progress',
      stockCode: 'market_review',
      stockName: '大盘复盘',
      reportType: 'market_review',
      status: 'processing',
      progress: 58,
      message: '正在检索市场资讯与热点新闻...',
    });
    const sseAdvancedTask = createTask({
      taskId: 'task-mr-progress',
      stockCode: 'market_review',
      stockName: '大盘复盘',
      reportType: 'market_review',
      status: 'processing',
      progress: 70,
      message: '正在调用大模型生成复盘报告（等待模型响应）...',
    });

    useStockPoolStore.getState().syncTaskCreated(initialTask);
    vi.mocked(analysisApi.getTasks).mockReturnValueOnce(staleSnapshot.promise);

    const refreshPromise = useStockPoolStore.getState().refreshActiveTasks();

    // SSE advances the task while the task-list snapshot request is in flight.
    useStockPoolStore.getState().syncTaskUpdated(sseAdvancedTask);
    expect(useStockPoolStore.getState().activeTasks).toEqual([sseAdvancedTask]);

    // Stale snapshot resolves later with the older 58% state.
    staleSnapshot.resolve(createTaskListResponse([initialTask]));
    await refreshPromise;

    expect(useStockPoolStore.getState().activeTasks).toEqual([sseAdvancedTask]);
  });

  it('preserves terminal status and newer same-progress SSE message against stale task-list snapshots (OR-COR-d7087714)', async () => {
    const staleSnapshot = createDeferred<TaskListResponse>();
    const processingTask = createTask({
      taskId: 'task-mr-terminal',
      stockCode: 'market_review',
      stockName: '大盘复盘',
      reportType: 'market_review',
      status: 'processing',
      progress: 58,
      message: '正在检索市场资讯与热点新闻...',
    });
    const completedTask = createTask({
      taskId: 'task-mr-terminal',
      stockCode: 'market_review',
      stockName: '大盘复盘',
      reportType: 'market_review',
      status: 'completed',
      progress: 100,
      message: '任务执行完成',
    });
    const sameProgressInitial = createTask({
      taskId: 'task-mr-same-progress',
      stockCode: 'market_review',
      stockName: '大盘复盘',
      reportType: 'market_review',
      status: 'processing',
      progress: 70,
      message: '正在检索市场资讯与热点新闻...',
    });
    const sameProgressNewer = createTask({
      taskId: 'task-mr-same-progress',
      stockCode: 'market_review',
      stockName: '大盘复盘',
      reportType: 'market_review',
      status: 'processing',
      progress: 70,
      message: '正在调用大模型生成复盘报告（等待模型响应）...',
    });

    useStockPoolStore.getState().syncTaskCreated(processingTask);
    useStockPoolStore.getState().syncTaskCreated(sameProgressInitial);
    vi.mocked(analysisApi.getTasks).mockReturnValueOnce(staleSnapshot.promise);

    const refreshPromise = useStockPoolStore.getState().refreshActiveTasks();
    useStockPoolStore.getState().syncTaskUpdated(completedTask);
    useStockPoolStore.getState().syncTaskUpdated(sameProgressNewer);

    staleSnapshot.resolve(createTaskListResponse([processingTask, sameProgressInitial]));
    await refreshPromise;

    expect(useStockPoolStore.getState().activeTasks).toEqual([completedTask, sameProgressNewer]);
  });

  it('does not re-add dismissed tasks from backend reconciliation', async () => {
    const dismissedTask = createTask();
    useStockPoolStore.getState().syncTaskCreated(dismissedTask);
    useStockPoolStore.getState().removeTask(dismissedTask.taskId);
    vi.mocked(analysisApi.getTasks).mockResolvedValue(
      createTaskListResponse([dismissedTask]),
    );

    await useStockPoolStore.getState().refreshActiveTasks();

    expect(useStockPoolStore.getState().activeTasks).toHaveLength(0);
  });

  it('ignores late active-task snapshots from older refreshes', async () => {
    const staleSnapshot = createDeferred<TaskListResponse>();
    const freshSnapshot = createDeferred<TaskListResponse>();
    const staleTask = createTask({ taskId: 'task-stale' });
    const freshTask = createTask({ taskId: 'task-fresh', stockCode: '000001', stockName: '平安银行' });
    vi.mocked(analysisApi.getTasks)
      .mockReturnValueOnce(staleSnapshot.promise)
      .mockReturnValueOnce(freshSnapshot.promise);

    const staleRefresh = useStockPoolStore.getState().refreshActiveTasks();
    const freshRefresh = useStockPoolStore.getState().refreshActiveTasks();

    freshSnapshot.resolve(createTaskListResponse([freshTask]));
    await freshRefresh;
    expect(useStockPoolStore.getState().activeTasks).toEqual([freshTask]);

    staleSnapshot.resolve(createTaskListResponse([staleTask]));
    await staleRefresh;
    expect(useStockPoolStore.getState().activeTasks).toEqual([freshTask]);
  });

  it('does not prune local tasks when the backend active-task snapshot is incomplete', async () => {
    const localTask = createTask({ taskId: 'task-local' });
    const remoteTask = createTask({ taskId: 'task-remote', stockCode: '000001', stockName: '平安银行' });
    useStockPoolStore.getState().syncTaskCreated(localTask);
    vi.mocked(analysisApi.getTasks).mockResolvedValue(
      createTaskListResponse([remoteTask], { processing: 2, total: 2 }),
    );

    await useStockPoolStore.getState().refreshActiveTasks();

    expect(useStockPoolStore.getState().activeTasks).toEqual([localTask, remoteTask]);
  });

  it('prunes stale local tasks when a complete backend snapshot contains cancel-requested tasks', async () => {
    const staleTask = createTask({ taskId: 'task-stale', status: 'processing' });
    const cancelRequestedTask = createTask({
      taskId: 'task-cancel-requested',
      status: 'cancel_requested',
      progress: 60,
      message: '正在取消任务',
    });
    useStockPoolStore.getState().syncTaskCreated(staleTask);
    vi.mocked(analysisApi.getTasks).mockResolvedValue(
      createTaskListResponse([cancelRequestedTask]),
    );

    await useStockPoolStore.getState().refreshActiveTasks();

    expect(useStockPoolStore.getState().activeTasks).toEqual([cancelRequestedTask]);
  });

  it('keeps active tasks unchanged when backend reconciliation fails', async () => {
    const activeTask = createTask();
    useStockPoolStore.getState().syncTaskCreated(activeTask);
    vi.mocked(analysisApi.getTasks).mockRejectedValue(new Error('network failed'));

    await useStockPoolStore.getState().refreshActiveTasks();

    expect(useStockPoolStore.getState().activeTasks).toEqual([activeTask]);
  });

  it('triggers an analysis with the forceRefresh flag', async () => {
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValue({
      taskId: 'task-force-1',
      status: 'pending',
    } as never);

    await useStockPoolStore.getState().submitAnalysis({
      stockCode: '600519',
      forceRefresh: true,
    });

    expect(analysisApi.analyzeAsync).toHaveBeenCalledWith(expect.objectContaining({
      stockCode: '600519',
      forceRefresh: true,
    }));
  });

  it('clears stock-bar loading when a refresh supersedes the initial load', async () => {
    const initialStockBarRequest = createDeferred<StockBarResponse>();
    const refreshStockBarRequest = createDeferred<StockBarResponse>();

    vi.mocked(historyApi.getStockBarList)
      .mockReturnValueOnce(initialStockBarRequest.promise)
      .mockReturnValueOnce(refreshStockBarRequest.promise);

    const initialPromise = useStockPoolStore.getState().loadStockBar();
    expect(useStockPoolStore.getState().isLoadingStockBar).toBe(true);

    const refreshPromise = useStockPoolStore.getState().refreshStockBar();
    expect(useStockPoolStore.getState().isLoadingStockBar).toBe(true);
    refreshStockBarRequest.resolve({
      total: 1,
      items: [stockBarItem],
    });
    await refreshPromise;

    expect(useStockPoolStore.getState().isLoadingStockBar).toBe(false);

    initialStockBarRequest.resolve({
      total: 0,
      items: [],
    });
    await initialPromise;

    expect(useStockPoolStore.getState().stockBarItems).toEqual([stockBarItem]);
    expect(useStockPoolStore.getState().isLoadingStockBar).toBe(false);
  });

  it('keeps stock-bar failure state when a stale older request succeeds after a newer failure', async () => {
    const staleStockBarRequest = createDeferred<StockBarResponse>();
    const latestStockBarRequest = createDeferred<StockBarResponse>();

    vi.mocked(historyApi.getStockBarList)
      .mockReturnValueOnce(staleStockBarRequest.promise)
      .mockReturnValueOnce(latestStockBarRequest.promise);

    const stalePromise = useStockPoolStore.getState().refreshStockBar();
    const latestPromise = useStockPoolStore.getState().refreshStockBar();

    latestStockBarRequest.reject(new Error('latest failed'));
    staleStockBarRequest.resolve({
      total: 1,
      items: [stockBarItem],
    });

    await Promise.all([stalePromise, latestPromise]);

    const stateAfterLatest = useStockPoolStore.getState();
    expect(stateAfterLatest.stockBarRefreshFailed).toBe(true);

    expect(stateAfterLatest.stockBarItems).toEqual([]);
  });

  it('keeps newer stock-bar results when a stale earlier request fails after newer success', async () => {
    const staleStockBarRequest = createDeferred<StockBarResponse>();
    const latestStockBarRequest = createDeferred<StockBarResponse>();

    const latestItems = [
      {
        ...stockBarItem,
        id: 8,
      },
    ];
    const staleItems = [
      {
        ...stockBarItem,
        id: 9,
      },
    ];

    vi.mocked(historyApi.getStockBarList)
      .mockReturnValueOnce(staleStockBarRequest.promise)
      .mockReturnValueOnce(latestStockBarRequest.promise);

    const stalePromise = useStockPoolStore.getState().refreshStockBar();
    const latestPromise = useStockPoolStore.getState().refreshStockBar();

    latestStockBarRequest.resolve({
      total: latestItems.length,
      items: latestItems,
    });
    await latestPromise;

    staleStockBarRequest.resolve({
      total: staleItems.length,
      items: staleItems,
    });
    await stalePromise;

    const finalState = useStockPoolStore.getState();
    expect(finalState.stockBarItems).toEqual(latestItems);
    expect(finalState.stockBarRefreshFailed).toBe(false);
  });

  describe('localization (EN)', () => {
    afterEach(() => {
      window.localStorage.removeItem(UI_LANGUAGE_STORAGE_KEY);
      document.documentElement.lang = '';
    });

    it('localizes validation, duplicate task, and failed task errors in English', async () => {
      window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');

      await useStockPoolStore.getState().submitAnalysis({ stockCode: '' });
      expect(useStockPoolStore.getState().inputError).toBe('Please enter a stock code');

      await useStockPoolStore.getState().submitAnalysis({ stockCode: 'AAPL??' });
      expect(useStockPoolStore.getState().inputError).toBe('Please enter a valid stock code or stock name');

      vi.mocked(analysisApi.analyzeAsync).mockRejectedValueOnce(new DuplicateTaskError('AAPL', 'task-dup'));
      await useStockPoolStore.getState().submitAnalysis({ stockCode: 'AAPL' });
      expect(useStockPoolStore.getState().duplicateError).toBe(
        'Stock AAPL is already being analyzed; please wait for it to finish',
      );

      useStockPoolStore.getState().syncTaskFailed({
        taskId: 'task-fail-en',
        stockCode: 'AAPL',
        stockName: 'Apple',
        status: 'failed',
        progress: 100,
        reportType: 'detailed',
        createdAt: '2026-03-18T08:00:00Z',
        error: '',
      });
      expect(useStockPoolStore.getState().error).toMatchObject({
        title: 'Request Failed',
        message: 'Analysis failed',
      });
      expect(localizeParsedApiError(useStockPoolStore.getState().error!, 'zh')).toMatchObject({
        title: '请求失败',
        message: '分析失败',
      });
    });

    it('uses the active language when DuplicateTaskError resolves after an in-flight switch', async () => {
      window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');
      document.documentElement.lang = 'zh-CN';
      const deferred = createDeferred<never>();
      vi.mocked(analysisApi.analyzeAsync).mockReturnValueOnce(deferred.promise);

      const pending = useStockPoolStore.getState().submitAnalysis({ stockCode: '600519' });
      document.documentElement.lang = 'en';
      deferred.reject(new DuplicateTaskError('600519', 'task-dup-switch'));
      await pending;

      expect(useStockPoolStore.getState().duplicateError).toBe(
        'Stock 600519 is already being analyzed; please wait for it to finish',
      );
    });

    it('re-localizes settled inputError and duplicateError across UI language changes (OR-COR-2f91c84a)', async () => {
      window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');

      await useStockPoolStore.getState().submitAnalysis({ stockCode: '' });
      expect(useStockPoolStore.getState().inputError).toBe('请输入股票代码');
      expect(localizeStockPoolInputError(useStockPoolStore.getState(), 'en')).toBe('Please enter a stock code');

      await useStockPoolStore.getState().submitAnalysis({ stockCode: '600519??' });
      expect(useStockPoolStore.getState().inputError).toBe('请输入有效的股票代码或股票名称');
      expect(localizeStockPoolInputError(useStockPoolStore.getState(), 'en')).toBe(
        'Please enter a valid stock code or stock name',
      );

      await useStockPoolStore.getState().submitAnalysis({ stockCode: '1234567', selectionSource: 'autocomplete' });
      expect(useStockPoolStore.getState().inputError).toBe('股票代码格式不正确');
      expect(localizeStockPoolInputError(useStockPoolStore.getState(), 'en')).toBe(
        'Invalid stock code format',
      );

      vi.mocked(analysisApi.analyzeAsync).mockRejectedValueOnce(new DuplicateTaskError('600519', 'task-dup-settled'));
      await useStockPoolStore.getState().submitAnalysis({ stockCode: '600519' });
      expect(useStockPoolStore.getState().duplicateError).toBe('股票 600519 正在分析中，请等待完成');
      expect(localizeStockPoolDuplicateError(useStockPoolStore.getState(), 'en')).toBe(
        'Stock 600519 is already being analyzed; please wait for it to finish',
      );

      // Direct manual overrides bypass the stored resolver safely.
      useStockPoolStore.setState({ duplicateError: 'Custom banner message' });
      expect(localizeStockPoolDuplicateError(useStockPoolStore.getState(), 'en')).toBe('Custom banner message');

      useStockPoolStore.getState().clearInlineMessages();
      expect(useStockPoolStore.getState().inputError).toBeUndefined();
      expect(useStockPoolStore.getState().duplicateError).toBeNull();
    });
  });

  it('keeps pinned exact historical snapshot when a background same-stock task completes and unpins after explicit user reanalysis (OR-COR-5f9c52a1)', async () => {
    const pinnedSnapshot = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 101,
        queryId: 'q-101',
        stockCode: '600519',
        stockName: '贵州茅台',
      },
      summary: {
        ...historyReport.summary,
        analysisSummary: '回测锁定的茅台历史快照 #101',
      },
    };
    const newerBackgroundReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 206,
        queryId: 'q-206',
        stockCode: '600519',
        stockName: '贵州茅台',
      },
      summary: {
        ...historyReport.summary,
        analysisSummary: '后台刚完成的茅台新报告 #206',
      },
    };

    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 101 ? Promise.resolve(pinnedSnapshot) : Promise.resolve(newerBackgroundReport)
    ));
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 206, queryId: 'q-206', createdAt: '2026-03-25T10:00:00Z' },
        { ...historyItem, id: 101, queryId: 'q-101', createdAt: '2026-03-10T10:00:00Z' },
      ],
    });

    await useStockPoolStore.getState().selectHistoryItem(101, {
      isUserInitiated: true,
      pinSnapshot: true,
    });
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(101);

    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'completed',
      progress: 100,
    }));

    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(101);
    expect(historyApi.getDetail).not.toHaveBeenCalledWith(206);

    // Submitting analysis for an unrelated stock keeps the pinned Moutai snapshot protected
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValueOnce({
      taskId: 'task-analyze-aapl',
      status: 'pending',
    });
    await useStockPoolStore.getState().submitAnalysis({
      stockCode: 'AAPL',
      stockName: 'Apple',
    });
    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'completed',
      progress: 100,
    }));
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(101);
    expect(historyApi.getDetail).not.toHaveBeenCalledWith(206);

    // Explicit user reanalysis of the pinned stock unpins the snapshot so the user's new task auto-selects when it completes
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValueOnce({
      taskId: 'task-reanalyze-600519',
      status: 'pending',
    });
    await useStockPoolStore.getState().submitAnalysis({
      stockCode: '600519',
      stockName: '贵州茅台',
      forceRefresh: true,
    });

    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'task-reanalyze-600519',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'completed',
      progress: 100,
    }));

    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(206);
  });

  it('does not unpin snapshot when a pre-pin in-flight analyzeAsync resolves or when submitting same-digits index sh000016 against stock 000016', async () => {
    const delayedAnalyze = createDeferred<{ taskId: string; status: 'pending' }>();
    vi.mocked(analysisApi.analyzeAsync).mockReturnValueOnce(delayedAnalyze.promise);

    // 1. User initiates Moutai analysis BEFORE navigating to backtest snapshot #101
    const inFlightSubmit = useStockPoolStore.getState().submitAnalysis({
      stockCode: '600519',
      stockName: '贵州茅台',
    });

    const pinnedMoutai = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 101,
        queryId: 'q-101',
        stockCode: '600519',
        stockName: '贵州茅台',
        assetType: 'stock' as const,
      },
    };
    const newerMoutai = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 206,
        queryId: 'q-206',
        stockCode: '600519',
        stockName: '贵州茅台',
        assetType: 'stock' as const,
      },
    };
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 101 ? Promise.resolve(pinnedMoutai) : Promise.resolve(newerMoutai)
    ));
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 206, queryId: 'q-206', createdAt: '2026-03-25T10:00:00Z' },
        { ...historyItem, id: 101, queryId: 'q-101', createdAt: '2026-03-10T10:00:00Z' },
      ],
    });

    await useStockPoolStore.getState().selectHistoryItem(101, {
      isUserInitiated: true,
      pinSnapshot: true,
    });
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(101);

    // Pre-pin analyzeAsync now resolves AFTER #101 was pinned — must NOT unpin #101!
    delayedAnalyze.resolve({ taskId: 'task-pre-pin-600519', status: 'pending' });
    await inFlightSubmit;

    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'task-pre-pin-600519',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'completed',
      progress: 100,
    }));
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(101);

    // 2. Pin bare stock 000016 (#301) and submit index sh000016 — must NOT unpin stock 000016!
    const pinnedStock000016 = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 301,
        queryId: 'q-301',
        stockCode: '000016',
        stockName: '*ST康佳A',
        assetType: 'stock' as const,
      },
    };
    const newerStock000016 = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 302,
        queryId: 'q-302',
        stockCode: '000016',
        stockName: '*ST康佳A',
        assetType: 'stock' as const,
      },
    };
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 301 ? Promise.resolve(pinnedStock000016) : Promise.resolve(newerStock000016)
    ));
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 302, stockCode: '000016', assetType: 'stock', createdAt: '2026-03-26T10:00:00Z' },
        { ...historyItem, id: 301, stockCode: '000016', assetType: 'stock', createdAt: '2026-03-10T10:00:00Z' },
      ],
    });
    await useStockPoolStore.getState().selectHistoryItem(301, {
      isUserInitiated: true,
      pinSnapshot: true,
    });
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValueOnce({
      taskId: 'task-index-sh000016',
      status: 'pending',
    });
    await useStockPoolStore.getState().submitAnalysis({
      stockCode: 'sh000016',
      stockName: '上证50',
      assetType: 'index',
    });
    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      stockCode: '000016',
      stockName: '*ST康佳A',
      assetType: 'stock',
      status: 'completed',
      progress: 100,
    }));
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(301);

    // 3. Locked empty deep-link scope blocks unrelated SSE auto-selection while selectedReport is null
    useStockPoolStore.getState().clearSelectedReport({ lockEmptyScope: true });
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 1,
      page: 1,
      limit: 20,
      items: [{ ...historyItem, id: 404, stockCode: 'TSLA', stockName: 'Tesla' }],
    });
    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      stockCode: 'TSLA',
      stockName: 'Tesla',
      status: 'completed',
      progress: 100,
    }));
    expect(useStockPoolStore.getState().selectedReport).toBeNull();
  });

  it('preserves monotonic sequence isolation across resetDashboardState, protects ticker B from lowercase usb, guards autoSelectFirst, and validates SSE detail matches', async () => {
    // 1. Pre-reset delayed request (requestId N) must NOT collide with post-reset selection
    const preResetTslaDetail = createDeferred<typeof historyReport>();
    vi.mocked(historyApi.getDetail).mockReturnValueOnce(preResetTslaDetail.promise);
    const stalePreResetPromise = useStockPoolStore.getState().selectHistoryItem(99);

    useStockPoolStore.getState().resetDashboardState();

    const pinnedBReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 1,
        queryId: 'q-b-1',
        stockCode: 'B',
        stockName: 'Barnes Group',
        assetType: 'stock' as const,
      },
    };
    const tslaReuseReport = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 91,
        queryId: 'q-tsla-91',
        stockCode: 'TSLA',
        stockName: 'Tesla',
        assetType: 'stock' as const,
      },
    };
    vi.mocked(historyApi.getDetail).mockResolvedValueOnce(pinnedBReport);
    await useStockPoolStore.getState().selectHistoryItem(1, {
      isUserInitiated: true,
      pinSnapshot: true,
    });
    expect(useStockPoolStore.getState().selectedReport?.meta.stockCode).toBe('B');

    preResetTslaDetail.resolve(tslaReuseReport);
    const staleOutcome = await stalePreResetPromise;
    expect(staleOutcome.status).toBe('stale');
    expect(useStockPoolStore.getState().selectedReport?.meta.stockCode).toBe('B');

    // 2. Submitting lowercase `usb` (U.S. Bancorp) must NOT unpin ticker `B`!
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValueOnce({
      taskId: 'task-usb',
      status: 'pending',
    });
    await useStockPoolStore.getState().submitAnalysis({
      stockCode: 'usb',
      stockName: 'U.S. Bancorp',
      assetType: 'stock',
    });
    vi.mocked(historyApi.getList).mockResolvedValueOnce({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 2, stockCode: 'B', stockName: 'Barnes Group' },
        { ...historyItem, id: 1, stockCode: 'B', stockName: 'Barnes Group' },
      ],
    });
    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      stockCode: 'B',
      stockName: 'Barnes Group',
      status: 'completed',
      progress: 100,
    }));
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(1);

    // 3. lockEmptyReportScope blocks delayed loadInitialHistory (autoSelectFirst)
    useStockPoolStore.getState().resetDashboardState();
    const delayedInitialList = createDeferred<{
      total: number;
      page: number;
      limit: number;
      items: typeof historyItem[];
    }>();
    vi.mocked(historyApi.getList).mockReturnValueOnce(delayedInitialList.promise);
    const initialLoadPromise = useStockPoolStore.getState().loadInitialHistory();
    useStockPoolStore.getState().lockEmptyReportScope();
    delayedInitialList.resolve({
      total: 1,
      page: 1,
      limit: 20,
      items: [{ ...historyItem, id: 50, stockCode: 'TSLA', stockName: 'Tesla' }],
    });
    await initialLoadPromise;
    expect(useStockPoolStore.getState().selectedReport).toBeNull();

    // 4. Same-stock SSE auto-selection validates meta.id & stockCode so reused-PK TSLA detail on #91 is rejected
    const fallbackMoutai90 = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 90,
        queryId: 'q-90',
        stockCode: '600519',
        stockName: '贵州茅台',
        assetType: 'stock' as const,
      },
    };
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 90 ? Promise.resolve(fallbackMoutai90) : Promise.resolve(tslaReuseReport)
    ));
    await useStockPoolStore.getState().selectHistoryItem(90, { isUserInitiated: true });
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(90);

    vi.mocked(historyApi.getList).mockResolvedValueOnce({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 91, stockCode: '600519', stockName: '贵州茅台' },
        { ...historyItem, id: 90, stockCode: '600519', stockName: '贵州茅台' },
      ],
    });
    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'completed',
      progress: 100,
    }));
    // #91 detail returned TSLA -> rejected cleanly, keeping 600519 #90 selected and error null!
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(90);
    expect(useStockPoolStore.getState().error).toBeNull();
  });

  it('unpins backtest snapshot when same stock is submitted by stock name or fuzzy name while keeping pin on different/ambiguous stock names (OR-COR-f8fac834)', async () => {
    const pinnedMoutai101 = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 101,
        queryId: 'q-101',
        stockCode: '600519',
        stockName: '贵州茅台',
        assetType: 'stock' as const,
      },
      summary: {
        ...historyReport.summary,
        analysisSummary: '回测锁定的茅台快照 #101',
      },
    };
    const newerMoutai206 = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 206,
        queryId: 'q-206',
        stockCode: '600519',
        stockName: '贵州茅台',
        assetType: 'stock' as const,
      },
      summary: {
        ...historyReport.summary,
        analysisSummary: '按名称提交分析后完成的茅台新报告 #206',
      },
    };

    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 101 ? Promise.resolve(pinnedMoutai101) : Promise.resolve(newerMoutai206)
    ));
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 206, queryId: 'q-206', stockCode: '600519', stockName: '贵州茅台', createdAt: '2026-03-26T10:00:00Z' },
        { ...historyItem, id: 101, queryId: 'q-101', stockCode: '600519', stockName: '贵州茅台', createdAt: '2026-03-10T10:00:00Z' },
      ],
    });

    // 1. Pin #101, submit a DIFFERENT stock name (`五粮液` -> 000858), and let a background 600519 task complete -> #101 MUST stay pinned!
    await useStockPoolStore.getState().selectHistoryItem(101, {
      isUserInitiated: true,
      pinSnapshot: true,
    });
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(101);

    vi.mocked(analysisApi.analyzeAsync).mockResolvedValueOnce({
      taskId: 'task-name-wuliangye',
      status: 'pending',
    });
    await useStockPoolStore.getState().submitAnalysis({
      stockCode: '五粮液',
      selectionSource: 'manual',
    });

    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'bg-task-600519',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'completed',
      progress: 100,
    }));
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(101);
    expect(historyApi.getDetail).not.toHaveBeenCalledWith(206);

    // 2. Submit exact stock name `贵州茅台` -> unpins #101 so completed 600519 task auto-selects #206
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValueOnce({
      taskId: 'task-name-moutai',
      status: 'pending',
    });
    await useStockPoolStore.getState().submitAnalysis({
      stockCode: '贵州茅台',
      selectionSource: 'manual',
    });
    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'task-name-moutai',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'completed',
      progress: 100,
    }));
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(206);

    // 3. Re-pin #101 and submit 4-char fuzzy name (`贵州茅苔`, different from `report.meta.stockName`) -> unpins via taskId correlation when task completes
    await useStockPoolStore.getState().selectHistoryItem(101, {
      isUserInitiated: true,
      pinSnapshot: true,
    });
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(101);

    vi.mocked(analysisApi.analyzeAsync).mockResolvedValueOnce({
      taskId: 'task-fuzzy-maotai',
      status: 'pending',
    });
    await useStockPoolStore.getState().submitAnalysis({
      stockCode: '贵州茅苔',
      selectionSource: 'manual',
    });
    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'task-fuzzy-maotai',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'completed',
      progress: 100,
    }));
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(206);

    // 4. Dual-listed A+H name (`比亚迪`, isAmbiguousName=true) resolving to CN 002594 must NOT unpin HK01211 when background HK01211 completes
    const pinnedBydHk = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 501,
        queryId: 'q-byd-hk-501',
        stockCode: 'HK01211',
        stockName: '比亚迪',
        assetType: 'stock' as const,
      },
    };
    const newerBydHk = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 502,
        queryId: 'q-byd-hk-502',
        stockCode: 'HK01211',
        stockName: '比亚迪',
        assetType: 'stock' as const,
      },
    };
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 501 ? Promise.resolve(pinnedBydHk) : Promise.resolve(newerBydHk)
    ));
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 502, stockCode: 'HK01211', stockName: '比亚迪', createdAt: '2026-03-26T10:00:00Z' },
        { ...historyItem, id: 501, stockCode: 'HK01211', stockName: '比亚迪', createdAt: '2026-03-10T10:00:00Z' },
      ],
    });
    await useStockPoolStore.getState().selectHistoryItem(501, {
      isUserInitiated: true,
      pinSnapshot: true,
    });
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValueOnce({
      taskId: 'task-byd-cn',
      status: 'pending',
    });
    await useStockPoolStore.getState().submitAnalysis({
      stockCode: '比亚迪',
      isAmbiguousName: true,
      selectionSource: 'manual',
    });
    useStockPoolStore.getState().syncTaskCreated(createTask({
      taskId: 'task-byd-cn',
      stockCode: '002594',
      stockName: '比亚迪',
      status: 'pending',
      progress: 0,
    }));
    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'bg-byd-hk',
      stockCode: 'HK01211',
      stockName: '比亚迪',
      status: 'completed',
      progress: 100,
    }));
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(501);
  });

  it('replays fast SSE completions arriving before analyzeAsync settles, auto-selects across legacy aliases (AAPL.US -> AAPL), unpins on same-stock 409 DuplicateTaskError, and accepts direct mixed index alias submits', async () => {
    // 1. Fast SSE completion arrives BEFORE analyzeAsync HTTP settles
    const pinnedMoutai101 = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 101,
        queryId: 'q-101',
        stockCode: '600519',
        stockName: '贵州茅台',
        assetType: 'stock' as const,
      },
    };
    const newerMoutai206 = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 206,
        queryId: 'q-206',
        stockCode: '600519',
        stockName: '贵州茅台',
        assetType: 'stock' as const,
      },
    };
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 101 ? Promise.resolve(pinnedMoutai101) : Promise.resolve(newerMoutai206)
    ));
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 206, queryId: 'q-206', stockCode: '600519', stockName: '贵州茅台', createdAt: '2026-03-26T10:00:00Z' },
        { ...historyItem, id: 101, queryId: 'q-101', stockCode: '600519', stockName: '贵州茅台', createdAt: '2026-03-10T10:00:00Z' },
      ],
    });

    await useStockPoolStore.getState().selectHistoryItem(101, {
      isUserInitiated: true,
      pinSnapshot: true,
    });

    const delayedSubmit = createDeferred<{ taskId: string; status: 'pending' }>();
    vi.mocked(analysisApi.analyzeAsync).mockReturnValueOnce(delayedSubmit.promise);
    const submitPromise = useStockPoolStore.getState().submitAnalysis({
      stockCode: '贵州茅苔',
      selectionSource: 'manual',
    });

    // SSE completion runs completely BEFORE analyzeAsync resolves
    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'task-fast-600519',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'completed',
      progress: 100,
    }));
    // Still #101 while analyzeAsync hasn't confirmed target
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(101);

    // analyzeAsync now settles -> confirms taskId 'task-fast-600519', unpins, and replays selection to #206!
    delayedSubmit.resolve({ taskId: 'task-fast-600519', status: 'pending' });
    await submitPromise;
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(206);

    // 2. Legacy alias pinned (`AAPL.US` #301) -> submit canonical `AAPL` -> unpins AND auto-selects new `AAPL` #302
    const pinnedAaplUs301 = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 301,
        queryId: 'q-aapl-us-301',
        stockCode: 'AAPL.US',
        stockName: 'Apple',
        assetType: 'stock' as const,
      },
    };
    const newerAapl302 = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 302,
        queryId: 'q-aapl-302',
        stockCode: 'AAPL',
        stockName: 'Apple',
        assetType: 'stock' as const,
      },
    };
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 301 ? Promise.resolve(pinnedAaplUs301) : Promise.resolve(newerAapl302)
    ));
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 302, stockCode: 'AAPL', stockName: 'Apple', createdAt: '2026-03-26T10:00:00Z' },
        { ...historyItem, id: 301, stockCode: 'AAPL.US', stockName: 'Apple', createdAt: '2026-03-10T10:00:00Z' },
      ],
    });
    await useStockPoolStore.getState().selectHistoryItem(301, {
      isUserInitiated: true,
      pinSnapshot: true,
    });
    vi.mocked(analysisApi.analyzeAsync).mockResolvedValueOnce({
      taskId: 'task-aapl-new',
      status: 'pending',
    });
    await useStockPoolStore.getState().submitAnalysis({
      stockCode: 'AAPL',
      selectionSource: 'manual',
    });
    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'task-aapl-new',
      stockCode: 'AAPL',
      stockName: 'Apple',
      status: 'completed',
      progress: 100,
    }));
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(302);

    // 3. Single-stock 409 DuplicateTaskError on same stock unpins so completing duplicate task auto-selects, while unrelated 409 keeps pin
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => (
      recordId === 101 ? Promise.resolve(pinnedMoutai101) : Promise.resolve(newerMoutai206)
    ));
    vi.mocked(historyApi.getList).mockResolvedValue({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 206, stockCode: '600519', stockName: '贵州茅台', createdAt: '2026-03-26T10:00:00Z' },
        { ...historyItem, id: 101, stockCode: '600519', stockName: '贵州茅台', createdAt: '2026-03-10T10:00:00Z' },
      ],
    });
    await useStockPoolStore.getState().selectHistoryItem(101, {
      isUserInitiated: true,
      pinSnapshot: true,
    });
    vi.mocked(analysisApi.analyzeAsync).mockRejectedValueOnce(new DuplicateTaskError('AAPL', 'dup-aapl'));
    await useStockPoolStore.getState().submitAnalysis({ stockCode: 'AAPL' });
    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'bg-600519',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'completed',
      progress: 100,
    }));
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(101);

    vi.mocked(analysisApi.analyzeAsync).mockRejectedValueOnce(new DuplicateTaskError('600519', 'dup-600519'));
    await useStockPoolStore.getState().submitAnalysis({ stockCode: '贵州茅台' });
    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'dup-600519',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'completed',
      progress: 100,
    }));
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(206);

    // 4. Direct manual submission of mixed/dotted index aliases passes frontend validation and submits canonical index code
    for (const [alias, expectedUpper] of [
      ['sz399001.SZ', 'SZ399001'],
      ['sz399300.SZ', 'SH000300'],
      ['sh000300.SH', 'SH000300'],
      ['ss000300.SS', 'SH000300'],
      ['SS.000300', 'SH000300'],
      ['sh000300.CSI', 'SH000300'],
    ] as const) {
      vi.mocked(analysisApi.analyzeAsync).mockClear();
      vi.mocked(analysisApi.analyzeAsync).mockResolvedValueOnce({
        taskId: `task-${alias}`,
        status: 'pending',
      });
      await useStockPoolStore.getState().submitAnalysis({
        stockCode: alias,
        selectionSource: 'manual',
      });
      expect(useStockPoolStore.getState().inputError).toBeUndefined();
      expect(analysisApi.analyzeAsync).toHaveBeenCalledWith(
        expect.objectContaining({
          stockCode: expectedUpper,
          originalQuery: alias,
        }),
      );
    }
  });

  it('selects newest #206 when analyzeAsync settles mid-refresh, respects newer in-flight manual selections, and switches on same-stock max-ID reuse', async () => {
    const report101Old = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 101,
        queryId: 'q-101-old',
        stockCode: '600519',
        stockName: '贵州茅台',
        createdAt: '2026-03-10T10:00:00Z',
        assetType: 'stock' as const,
      },
    };
    const report205Cached = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 205,
        queryId: 'q-205',
        stockCode: '600519',
        stockName: '贵州茅台',
        createdAt: '2026-03-20T10:00:00Z',
        assetType: 'stock' as const,
      },
    };
    const report206Newest = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 206,
        queryId: 'q-206',
        stockCode: '600519',
        stockName: '贵州茅台',
        createdAt: '2026-03-26T10:00:00Z',
        assetType: 'stock' as const,
      },
    };
    const manualAapl501 = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 501,
        queryId: 'q-aapl-501',
        stockCode: 'AAPL',
        stockName: 'Apple',
        createdAt: '2026-03-26T11:00:00Z',
        assetType: 'stock' as const,
      },
    };
    const report101Recreated = {
      ...historyReport,
      meta: {
        ...historyReport.meta,
        id: 101,
        queryId: 'q-101-recreated',
        stockCode: '600519',
        stockName: '贵州茅台',
        createdAt: '2026-03-26T12:00:00Z',
        assetType: 'stock' as const,
      },
    };

    // 1. analyzeAsync settles WHILE refreshHistoryForCompletedTask's getList is still in-flight -> must select #206 (NOT cached #205!)
    useStockPoolStore.setState({
      historyItems: [
        { ...historyItem, id: 205, queryId: 'q-205', stockCode: '600519', createdAt: '2026-03-20T10:00:00Z' },
        { ...historyItem, id: 101, queryId: 'q-101-old', stockCode: '600519', createdAt: '2026-03-10T10:00:00Z' },
      ],
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 101) return Promise.resolve(report101Old);
      if (recordId === 205) return Promise.resolve(report205Cached);
      if (recordId === 206) return Promise.resolve(report206Newest);
      return Promise.resolve(manualAapl501);
    });
    await useStockPoolStore.getState().selectHistoryItem(101, {
      isUserInitiated: true,
      pinSnapshot: true,
    });

    const delayedAnalyze = createDeferred<{ taskId: string; status: 'pending' }>();
    const delayedRefreshList = createDeferred<{
      total: number;
      page: number;
      limit: number;
      items: typeof historyItem[];
    }>();
    vi.mocked(analysisApi.analyzeAsync).mockReturnValueOnce(delayedAnalyze.promise);
    vi.mocked(historyApi.getList).mockReturnValueOnce(delayedRefreshList.promise);

    const inFlightSubmit = useStockPoolStore.getState().submitAnalysis({
      stockCode: '贵州茅台',
      selectionSource: 'manual',
    });
    const inFlightRefresh = useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'task-mid-refresh-206',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'completed',
      progress: 100,
    }));

    // analyzeAsync settles while fetchHistory is still waiting for getList
    delayedAnalyze.resolve({ taskId: 'task-mid-refresh-206', status: 'pending' });
    await inFlightSubmit;
    expect(historyApi.getDetail).not.toHaveBeenCalledWith(205);

    delayedRefreshList.resolve({
      total: 3,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 206, queryId: 'q-206', stockCode: '600519', createdAt: '2026-03-26T10:00:00Z' },
        { ...historyItem, id: 205, queryId: 'q-205', stockCode: '600519', createdAt: '2026-03-20T10:00:00Z' },
        { ...historyItem, id: 101, queryId: 'q-101-old', stockCode: '600519', createdAt: '2026-03-10T10:00:00Z' },
      ],
    });
    await inFlightRefresh;
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(206);
    expect(historyApi.getDetail).not.toHaveBeenCalledWith(205);

    // 2. Deferred replay does NOT override a newer in-flight manual selection (#501)
    await useStockPoolStore.getState().selectHistoryItem(101, {
      isUserInitiated: true,
      pinSnapshot: true,
    });
    const delayedSubmit2 = createDeferred<{ taskId: string; status: 'pending' }>();
    const delayedManual501 = createDeferred<typeof manualAapl501>();
    vi.mocked(analysisApi.analyzeAsync).mockReturnValueOnce(delayedSubmit2.promise);
    vi.mocked(historyApi.getList).mockResolvedValueOnce({
      total: 2,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 206, queryId: 'q-206', stockCode: '600519', createdAt: '2026-03-26T10:00:00Z' },
        { ...historyItem, id: 101, queryId: 'q-101-old', stockCode: '600519', createdAt: '2026-03-10T10:00:00Z' },
      ],
    });

    const submit2Promise = useStockPoolStore.getState().submitAnalysis({
      stockCode: '600519',
      selectionSource: 'manual',
    });
    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'task-before-manual',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'completed',
      progress: 100,
    }));

    // User manually clicks AAPL #501 (detail in-flight) BEFORE delayedSubmit2 settles
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 501) return delayedManual501.promise;
      if (recordId === 206) return Promise.resolve(report206Newest);
      return Promise.resolve(report101Old);
    });
    const manualClickPromise = useStockPoolStore.getState().selectHistoryItem(501, { isUserInitiated: true });

    delayedSubmit2.resolve({ taskId: 'task-before-manual', status: 'pending' });
    await submit2Promise;

    delayedManual501.resolve(manualAapl501);
    const manualOutcome = await manualClickPromise;
    expect(manualOutcome.status).toBe('selected');
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(501);

    // 3. Same-stock SQLite max-ID reuse (#101 deleted & recreated with new queryId) updates historyItems and switches selectedReport
    useStockPoolStore.getState().resetDashboardState();
    useStockPoolStore.setState({
      historyItems: [
        { ...historyItem, id: 101, queryId: 'q-101-old', stockCode: '600519', createdAt: '2026-03-10T10:00:00Z' },
      ],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValueOnce(report101Old);
    await useStockPoolStore.getState().selectHistoryItem(101, {
      isUserInitiated: true,
      pinSnapshot: true,
    });
    expect(useStockPoolStore.getState().selectedReport?.meta.queryId).toBe('q-101-old');

    vi.mocked(analysisApi.analyzeAsync).mockResolvedValueOnce({
      taskId: 'task-reuse-101',
      status: 'pending',
    });
    await useStockPoolStore.getState().submitAnalysis({
      stockCode: '600519',
      selectionSource: 'manual',
    });

    vi.mocked(historyApi.getList).mockResolvedValueOnce({
      total: 1,
      page: 1,
      limit: 20,
      items: [
        { ...historyItem, id: 101, queryId: 'q-101-recreated', stockCode: '600519', createdAt: '2026-03-26T12:00:00Z' },
      ],
    });
    vi.mocked(historyApi.getDetail).mockResolvedValueOnce(report101Recreated);
    await useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'task-reuse-101',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'completed',
      progress: 100,
    }));

    expect(useStockPoolStore.getState().historyItems[0]?.queryId).toBe('q-101-recreated');
    expect(useStockPoolStore.getState().selectedReport?.meta.queryId).toBe('q-101-recreated');

    // 4. Concurrent SSE completion (600519 #206) whose fetchHistory is superseded by another task's refresh (AAPL #207) still selects #206 (both when superseding refresh finishes before and after analyzeAsync)
    useStockPoolStore.getState().resetDashboardState();
    useStockPoolStore.setState({
      historyItems: [
        { ...historyItem, id: 205, queryId: 'q-205', stockCode: '600519', createdAt: '2026-03-20T10:00:00Z' },
        { ...historyItem, id: 101, queryId: 'q-101-old', stockCode: '600519', createdAt: '2026-03-10T10:00:00Z' },
      ],
    });
    vi.mocked(historyApi.getDetail).mockImplementation((recordId: number) => {
      if (recordId === 101) return Promise.resolve(report101Old);
      if (recordId === 206) return Promise.resolve(report206Newest);
      return Promise.resolve(report205Cached);
    });
    await useStockPoolStore.getState().selectHistoryItem(101, {
      isUserInitiated: true,
      pinSnapshot: true,
    });
    vi.mocked(historyApi.getDetail).mockClear();

    // 4a. Superseding AAPL refresh resolves BEFORE 600519's delayed analyzeAsync settles
    const delayedSubmitSupersededA = createDeferred<{ taskId: string; status: 'pending' }>();
    const supersededRefresh600519A = createDeferred<{
      total: number;
      page: number;
      limit: number;
      items: typeof historyItem[];
    }>();
    const supersedingRefreshAaplA = createDeferred<{
      total: number;
      page: number;
      limit: number;
      items: typeof historyItem[];
    }>();
    vi.mocked(analysisApi.analyzeAsync).mockReturnValueOnce(delayedSubmitSupersededA.promise);
    vi.mocked(historyApi.getList)
      .mockReturnValueOnce(supersededRefresh600519A.promise)
      .mockReturnValueOnce(supersedingRefreshAaplA.promise);

    const submitPromiseA = useStockPoolStore.getState().submitAnalysis({
      stockCode: '600519',
      selectionSource: 'manual',
    });
    const refresh600519PromiseA = useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'task-superseded-600519-a',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'completed',
      progress: 100,
    }));
    const refreshAaplPromiseA = useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'task-superseding-aapl-a',
      stockCode: 'AAPL',
      stockName: 'Apple',
      status: 'completed',
      progress: 100,
    }));

    const combinedItems = [
      { ...historyItem, id: 207, queryId: 'q-aapl-207', stockCode: 'AAPL', stockName: 'Apple', createdAt: '2026-03-26T10:01:00Z' },
      { ...historyItem, id: 206, queryId: 'q-206', stockCode: '600519', createdAt: '2026-03-26T10:00:00Z' },
      { ...historyItem, id: 205, queryId: 'q-205', stockCode: '600519', createdAt: '2026-03-20T10:00:00Z' },
      { ...historyItem, id: 101, queryId: 'q-101-old', stockCode: '600519', createdAt: '2026-03-10T10:00:00Z' },
    ];
    supersedingRefreshAaplA.resolve({ total: 4, page: 1, limit: 20, items: combinedItems });
    supersededRefresh600519A.resolve({ total: 3, page: 1, limit: 20, items: combinedItems.slice(1) });
    await Promise.all([refresh600519PromiseA, refreshAaplPromiseA]);
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(101);

    delayedSubmitSupersededA.resolve({ taskId: 'task-superseded-600519-a', status: 'pending' });
    await submitPromiseA;
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(206);
    expect(historyApi.getDetail).not.toHaveBeenCalledWith(205);

    // 4b. Superseding AAPL refresh is STILL in-flight when 600519's delayed analyzeAsync settles
    useStockPoolStore.getState().resetDashboardState();
    useStockPoolStore.setState({
      historyItems: [
        { ...historyItem, id: 205, queryId: 'q-205', stockCode: '600519', createdAt: '2026-03-20T10:00:00Z' },
        { ...historyItem, id: 101, queryId: 'q-101-old', stockCode: '600519', createdAt: '2026-03-10T10:00:00Z' },
      ],
    });
    await useStockPoolStore.getState().selectHistoryItem(101, {
      isUserInitiated: true,
      pinSnapshot: true,
    });
    vi.mocked(historyApi.getDetail).mockClear();

    const delayedSubmitSupersededB = createDeferred<{ taskId: string; status: 'pending' }>();
    const supersededRefresh600519B = createDeferred<{
      total: number;
      page: number;
      limit: number;
      items: typeof historyItem[];
    }>();
    const supersedingRefreshAaplB = createDeferred<{
      total: number;
      page: number;
      limit: number;
      items: typeof historyItem[];
    }>();
    vi.mocked(analysisApi.analyzeAsync).mockReturnValueOnce(delayedSubmitSupersededB.promise);
    vi.mocked(historyApi.getList)
      .mockReturnValueOnce(supersededRefresh600519B.promise)
      .mockReturnValueOnce(supersedingRefreshAaplB.promise);

    const submitPromiseB = useStockPoolStore.getState().submitAnalysis({
      stockCode: '600519',
      selectionSource: 'manual',
    });
    const refresh600519PromiseB = useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'task-superseded-600519-b',
      stockCode: '600519',
      stockName: '贵州茅台',
      status: 'completed',
      progress: 100,
    }));
    const refreshAaplPromiseB = useStockPoolStore.getState().refreshHistoryForCompletedTask(createTask({
      taskId: 'task-superseding-aapl-b',
      stockCode: 'AAPL',
      stockName: 'Apple',
      status: 'completed',
      progress: 100,
    }));

    // Superseded 600519 refresh finishes (returns null due to supersession) while superseding AAPL refresh is still in-flight
    supersededRefresh600519B.resolve({ total: 3, page: 1, limit: 20, items: combinedItems.slice(1) });
    await refresh600519PromiseB;

    delayedSubmitSupersededB.resolve({ taskId: 'task-superseded-600519-b', status: 'pending' });
    await submitPromiseB;
    expect(historyApi.getDetail).not.toHaveBeenCalledWith(205);

    supersedingRefreshAaplB.resolve({ total: 4, page: 1, limit: 20, items: combinedItems });
    await refreshAaplPromiseB;
    expect(useStockPoolStore.getState().selectedReport?.meta.id).toBe(206);
    expect(historyApi.getDetail).not.toHaveBeenCalledWith(205);
  });
});
