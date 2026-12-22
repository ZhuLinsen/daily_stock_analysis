import { StrictMode } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { historyApi } from '../../../api/history';
import type { AnalysisContextPackOverview, RunDiagnosticSummary } from '../../../types/analysis';
import { ReportDiagnostics } from '../ReportDiagnostics';

vi.mock('../../../api/history', () => ({
  historyApi: {
    getDiagnostics: vi.fn(),
  },
}));

const diagnosticSummary: RunDiagnosticSummary = {
  traceId: 'trace-1234567890abcdef',
  taskId: 'task-1',
  queryId: 'query-1',
  stockCode: '600519',
  triggerSource: 'web',
  status: 'degraded',
  statusLabel: '部分降级',
  reason: '实时行情 baostock 成功，前置数据源失败后已继续',
  copyText: 'trace_id: trace-1234567890abcdef\ndata_status: degraded',
  components: {
    realtimeQuote: {
      key: 'realtime_quote',
      label: '实时行情',
      status: 'degraded',
      message: '实时行情 baostock 成功，前置数据源失败后已继续',
      details: {
        provider: 'baostock',
        attempts: 2,
      },
    },
    notification: {
      key: 'notification',
      label: '通知',
      status: 'not_configured',
      message: '通知未配置或本次跳过',
    },
  },
};

describe('ReportDiagnostics', () => {
  let originalClipboard: PropertyDescriptor | undefined;
  let originalExecCommand: PropertyDescriptor | undefined;

  beforeEach(() => {
    vi.clearAllMocks();
    originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
    originalExecCommand = Object.getOwnPropertyDescriptor(document, 'execCommand');
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: vi.fn().mockResolvedValue(undefined),
      },
    });
  });

  afterEach(() => {
    if (originalClipboard) {
      Object.defineProperty(navigator, 'clipboard', originalClipboard);
    } else {
      Reflect.deleteProperty(navigator, 'clipboard');
    }
    if (originalExecCommand) {
      Object.defineProperty(document, 'execCommand', originalExecCommand);
    } else {
      Reflect.deleteProperty(document, 'execCommand');
    }
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it('loads historical diagnostics in a collapsed panel and copies sanitized text', async () => {
    vi.mocked(historyApi.getDiagnostics).mockResolvedValue(diagnosticSummary);

    render(<ReportDiagnostics recordId={1} />);

    expect(historyApi.getDiagnostics).toHaveBeenCalledWith(1);
    expect(await screen.findByText('运行状态')).toBeInTheDocument();
    const panel = screen.getByTestId('run-diagnostics');
    expect(panel).not.toHaveAttribute('open');
    expect(screen.getByText('部分降级')).toBeInTheDocument();

    fireEvent.click(screen.getByText('运行状态'));

    expect(panel).toHaveAttribute('open');
    expect(screen.getByText('最近失败后已降级')).toBeInTheDocument();
    expect(screen.getByText('未配置')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '复制排障信息' }));

    await waitFor(() => {
      expect(navigator.clipboard.writeText).toHaveBeenCalledWith(diagnosticSummary.copyText);
    });
    await waitFor(() => {
      expect(screen.getByRole('button', { name: '已复制' })).toBeInTheDocument();
    });
  });

  it('uses the provided summary without fetching history diagnostics', () => {
    render(<ReportDiagnostics summary={diagnosticSummary} language="en" />);

    expect(historyApi.getDiagnostics).not.toHaveBeenCalled();
    expect(screen.getByText('Run Status')).toBeInTheDocument();
    expect(screen.getByText('Degraded')).toBeInTheDocument();
    expect(screen.getByText('Fetch / LLM / save / notification path')).toBeInTheDocument();
  });

  it('opens historical run flow from the diagnostics body', async () => {
    const onOpenRunFlow = vi.fn();
    vi.mocked(historyApi.getDiagnostics).mockResolvedValue(diagnosticSummary);

    render(<ReportDiagnostics recordId={1} onOpenRunFlow={onOpenRunFlow} />);

    fireEvent.click(await screen.findByText('运行状态'));
    fireEvent.click(screen.getByRole('button', { name: '查看历史记录 1 运行流' }));

    expect(onOpenRunFlow).toHaveBeenCalledWith(1);
  });

  it('refetches diagnostics after StrictMode cleans up the first effect run', async () => {
    vi.mocked(historyApi.getDiagnostics).mockResolvedValue(diagnosticSummary);

    render(
      <StrictMode>
        <ReportDiagnostics recordId={1} />
      </StrictMode>,
    );

    await waitFor(() => {
      expect(historyApi.getDiagnostics).toHaveBeenCalledTimes(2);
    });
    expect(await screen.findByText('运行状态')).toBeInTheDocument();
  });

  it('copies diagnostics via execCommand fallback on HTTP and shows copyFailed when unavailable', async () => {
    vi.useFakeTimers();
    const consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: undefined,
    });
    const execCommand = vi.fn().mockReturnValue(true);
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: execCommand,
    });

    render(<ReportDiagnostics summary={diagnosticSummary} />);
    fireEvent.click(screen.getByText('运行状态'));

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '复制排障信息' }));
      await Promise.resolve();
    });
    expect(screen.getByRole('button', { name: '已复制' })).toBeInTheDocument();
    expect(execCommand).toHaveBeenCalledWith('copy');

    act(() => {
      vi.advanceTimersByTime(2000);
    });
    expect(screen.getByRole('button', { name: '复制排障信息' })).toBeInTheDocument();

    execCommand.mockReturnValue(false);
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '复制排障信息' }));
      await Promise.resolve();
    });

    expect(screen.getByRole('button', { name: '复制失败' })).toBeInTheDocument();
    expect(consoleErrorSpy).toHaveBeenCalled();

    act(() => {
      vi.advanceTimersByTime(2000);
    });
    expect(screen.getByRole('button', { name: '复制排障信息' })).toBeInTheDocument();
  });

  it('resets copy feedback on summary change and ignores stale async clipboard resolutions', async () => {
    let resolveClipboard!: () => void;
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: vi
          .fn()
          .mockImplementationOnce(
            () => new Promise<void>((resolve) => {
              resolveClipboard = resolve;
            }),
          )
          .mockResolvedValue(undefined),
      },
    });

    const summaryA = { ...diagnosticSummary, copyText: 'trace-A-copy' };
    const summaryB = { ...diagnosticSummary, copyText: 'trace-B-copy' };

    const { rerender } = render(<ReportDiagnostics recordId={1} summary={summaryA} />);
    fireEvent.click(screen.getByText('运行状态'));
    fireEvent.click(screen.getByRole('button', { name: '复制排障信息' }));

    rerender(<ReportDiagnostics recordId={2} summary={summaryB} />);
    expect(screen.getByRole('button', { name: '复制排障信息' })).toBeInTheDocument();

    await act(async () => {
      resolveClipboard();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByRole('button', { name: '复制排障信息' })).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '复制排障信息' }));
      await Promise.resolve();
    });
    expect(screen.getByRole('button', { name: '已复制' })).toBeInTheDocument();

    rerender(<ReportDiagnostics recordId={1} summary={summaryA} />);
    expect(screen.getByRole('button', { name: '复制排障信息' })).toBeInTheDocument();
  });

  it('skips execCommand fallback when a stale summary writeText rejects after switching and copying summary B', async () => {
    let rejectSummaryA!: (reason?: unknown) => void;
    const writeText = vi
      .fn()
      .mockImplementationOnce(
        () => new Promise<void>((_resolve, reject) => {
          rejectSummaryA = reject;
        }),
      )
      .mockResolvedValueOnce(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });
    const execCommand = vi.fn().mockReturnValue(true);
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: execCommand,
    });

    const summaryA = { ...diagnosticSummary, copyText: 'trace-A-copy' };
    const summaryB = { ...diagnosticSummary, copyText: 'trace-B-copy' };

    const { rerender } = render(<ReportDiagnostics recordId={1} summary={summaryA} />);
    fireEvent.click(screen.getByText('运行状态'));
    fireEvent.click(screen.getByRole('button', { name: '复制排障信息' }));

    rerender(<ReportDiagnostics recordId={2} summary={summaryB} />);
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '复制排障信息' }));
      await Promise.resolve();
    });
    expect(screen.getByRole('button', { name: '已复制' })).toBeInTheDocument();

    await act(async () => {
      rejectSummaryA(new DOMException('Denied', 'NotAllowedError'));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(execCommand).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '已复制' })).toBeInTheDocument();
  });
});

const mergedSummary: RunDiagnosticSummary = {
  traceId: 'trace-news-2894',
  taskId: 'task-news-2894',
  queryId: 'query-news-2894',
  stockCode: '600519',
  triggerSource: 'web',
  status: 'degraded',
  statusLabel: '部分降级',
  reason: '新闻检索返回 3 条结果，但新闻未进入本次分析输入；报告页相关资讯可能来自后续检索或历史持久化',
  copyText: 'trace_id: trace-news-2894\ndata_status: degraded',
  components: {
    realtimeQuote: {
      key: 'realtime_quote',
      label: '实时行情',
      status: 'ok',
      message: '实时行情 QuoteFetcher 成功',
    },
    dailyData: {
      key: 'daily_data',
      label: '日线数据',
      status: 'ok',
      message: '日线数据 DailyFetcher 成功',
    },
    news: {
      key: 'news',
      label: '新闻搜索',
      status: 'degraded',
      message: '新闻检索返回 3 条结果，但新闻未进入本次分析输入；报告页相关资讯可能来自后续检索或历史持久化',
      details: { recordCount: 3, analysisInputUsed: false },
    },
    llm: {
      key: 'llm',
      label: 'LLM',
      status: 'ok',
      message: 'LLM deepseek-chat 成功',
    },
    history: {
      key: 'history',
      label: '历史保存',
      status: 'ok',
      message: '报告历史已保存',
    },
    notification: {
      key: 'notification',
      label: '通知',
      status: 'skipped',
      message: '通知未配置或本次跳过',
    },
  },
};

const mergedOverview: AnalysisContextPackOverview = {
  packVersion: '1.0',
  subject: { code: '600519', stockName: '贵州茅台', market: 'cn' },
  blocks: [
    {
      key: 'quote',
      label: '行情',
      status: 'available',
      source: 'QuoteFetcher',
      warnings: [],
      missingReasons: [],
    },
    {
      key: 'daily_bars',
      label: '日线',
      status: 'available',
      source: 'DailyFetcher',
      warnings: [],
      missingReasons: [],
    },
    {
      key: 'news',
      label: '新闻',
      status: 'missing',
      source: null,
      warnings: [],
      missingReasons: ['news_context_missing'],
    },
  ],
  counts: {
    available: 2,
    missing: 1,
    notSupported: 0,
    fallback: 0,
    stale: 0,
    estimated: 0,
    partial: 0,
    fetchFailed: 0,
  },
  warnings: ['news_context_missing'],
  metadata: { triggerSource: 'web', newsResultCount: 3 },
};

describe('ReportDiagnostics merged key-path panel (issue #2894)', () => {
  it('shows one overall status, issue/missing counts, and per-row fetch vs analysis usage', () => {
    render(
      <ReportDiagnostics summary={mergedSummary} overview={mergedOverview} />,
    );

    expect(screen.getAllByText('部分降级')).toHaveLength(1);
    expect(screen.getByTestId('run-diagnostics-abnormal-count')).toHaveTextContent('异常 1');
    expect(screen.getByTestId('run-diagnostics-missing-count')).toHaveTextContent('缺记录 0');

    fireEvent.click(screen.getByText('运行状态'));

    expect(screen.getByText('数据与新闻')).toBeInTheDocument();
    expect(screen.getByText('生成与通知')).toBeInTheDocument();
    expect(screen.getByTestId('run-diagnostic-fetch-realtime_quote')).toHaveTextContent('实时行情 QuoteFetcher 成功');
    expect(screen.getByTestId('run-diagnostic-usage-realtime_quote')).toHaveTextContent('已进入分析');
    expect(screen.getByTestId('run-diagnostic-fetch-daily_data')).toHaveTextContent('日线数据 DailyFetcher 成功');
    expect(screen.getByTestId('run-diagnostic-usage-daily_data')).toHaveTextContent('已进入分析');
    expect(screen.getByTestId('run-diagnostic-fetch-news')).toHaveTextContent('检索到 3 条');
    expect(screen.getByTestId('run-diagnostic-usage-news')).toHaveTextContent('未进入分析');
    expect(screen.getByTestId('run-diagnostic-row-llm')).toHaveTextContent('LLM deepseek-chat 成功');
    expect(screen.getByTestId('run-diagnostic-row-history')).toHaveTextContent('报告历史已保存');
    expect(screen.getByTestId('run-diagnostic-row-notification')).toHaveTextContent('通知未配置或本次跳过');
    expect(screen.getByTestId('run-diagnostic-row-notification')).toHaveTextContent('已跳过');

    const tracePanel = screen.getByTestId('run-diagnostics-trace');
    expect(tracePanel).not.toHaveAttribute('open');
  });

  it('counts unknown components as missing records and marks usage as unrecorded without overview', () => {
    const unknownSummary: RunDiagnosticSummary = {
      ...mergedSummary,
      status: 'unknown',
      statusLabel: '未知',
      reason: '新闻搜索未记录诊断信息',
      components: {
        ...mergedSummary.components,
        news: {
          key: 'news',
          label: '新闻搜索',
          status: 'unknown',
          message: '新闻搜索未记录诊断信息',
        },
      },
    };

    render(<ReportDiagnostics summary={unknownSummary} />);

    expect(screen.getAllByText('未知')).toHaveLength(2);
    expect(screen.getByTestId('run-diagnostics-abnormal-count')).toHaveTextContent('异常 0');
    expect(screen.getByTestId('run-diagnostics-missing-count')).toHaveTextContent('缺记录 1');

    fireEvent.click(screen.getByText('运行状态'));

    expect(screen.getByTestId('run-diagnostic-fetch-news')).toHaveTextContent('新闻搜索未记录诊断信息');
    expect(screen.getByTestId('run-diagnostic-usage-news')).toHaveTextContent('未记录');
    expect(screen.getByTestId('run-diagnostic-usage-daily_data')).toHaveTextContent('未记录');
  });

  it('shows agent tool news as used even when the pre-analysis overview block is missing', () => {
    const agentSummary: RunDiagnosticSummary = {
      ...mergedSummary,
      status: 'normal',
      statusLabel: '正常',
      reason: '核心链路未发现异常',
      components: {
        ...mergedSummary.components,
        news: {
          key: 'news',
          label: '新闻搜索',
          status: 'ok',
          message: '新闻检索返回 3 条结果',
          details: {
            recordCount: 3,
            analysisInputUsed: true,
            analysisInputSource: 'agent_tool_results',
            analysisInputStatus: 'missing',
          },
        },
      },
    };

    render(<ReportDiagnostics summary={agentSummary} overview={mergedOverview} />);

    expect(screen.getByTestId('run-diagnostics-abnormal-count')).toHaveTextContent('异常 0');
    fireEvent.click(screen.getByText('运行状态'));

    expect(screen.getByTestId('run-diagnostic-fetch-news')).toHaveTextContent('检索到 3 条');
    expect(screen.getByTestId('run-diagnostic-usage-news')).toHaveTextContent('已进入分析');
  });

  it('does not treat legacy placeholder news text as used when details mark it unused', () => {
    const legacySummary: RunDiagnosticSummary = {
      ...mergedSummary,
      components: {
        ...mergedSummary.components,
        news: {
          key: 'news',
          label: '新闻搜索',
          status: 'degraded',
          message: '新闻搜索无结果',
          details: {
            recordCount: 0,
            analysisInputUsed: false,
            analysisInputStatus: 'available',
          },
        },
      },
    };
    const legacyOverview: AnalysisContextPackOverview = {
      ...mergedOverview,
      blocks: mergedOverview.blocks.map((block) => (
        block.key === 'news'
          ? { ...block, status: 'available', source: null, missingReasons: [] }
          : block
      )),
      counts: { ...mergedOverview.counts, available: 3, missing: 0 },
    };

    render(<ReportDiagnostics summary={legacySummary} overview={legacyOverview} />);
    fireEvent.click(screen.getByText('运行状态'));

    expect(screen.getByTestId('run-diagnostic-fetch-news')).toHaveTextContent('新闻搜索无结果');
    expect(screen.getByTestId('run-diagnostic-usage-news')).toHaveTextContent('未进入分析');
  });

  it('reads camelCase analysisInputStatus details when overview is unavailable', () => {
    const summaryWithStatus: RunDiagnosticSummary = {
      ...mergedSummary,
      components: {
        ...mergedSummary.components,
        dailyData: {
          ...mergedSummary.components.dailyData,
          details: { analysisInputStatus: 'missing' },
        },
      },
    };

    render(<ReportDiagnostics summary={summaryWithStatus} />);
    fireEvent.click(screen.getByText('运行状态'));

    expect(screen.getByTestId('run-diagnostic-usage-daily_data')).toHaveTextContent('未进入分析');
    expect(screen.getByTestId('run-diagnostic-usage-realtime_quote')).toHaveTextContent('未记录');
  });

  it('uses providerRunStatus for the daily fetch column without mixing in analysis usage', () => {
    const dailySummary: RunDiagnosticSummary = {
      ...mergedSummary,
      components: {
        ...mergedSummary.components,
        dailyData: {
          key: 'daily_data',
          label: '日线数据',
          status: 'degraded',
          message: '日线数据 DailyFetcher 成功，但日线未进入本次分析输入',
          details: {
            providerRunStatus: 'ok',
            provider: 'DailyFetcher',
            analysisInputStatus: 'missing',
          },
        },
        notification: {
          ...mergedSummary.components.notification,
          status: 'ok',
          message: '通知发送成功',
        },
      },
    };
    const dailyOverview: AnalysisContextPackOverview = {
      ...mergedOverview,
      blocks: mergedOverview.blocks.map((block) => (
        block.key === 'daily_bars'
          ? { ...block, status: 'missing', source: null, missingReasons: ['daily_bars_missing'] }
          : block
      )),
      counts: { ...mergedOverview.counts, available: 1, missing: 2 },
    };

    render(<ReportDiagnostics summary={dailySummary} overview={dailyOverview} />);
    fireEvent.click(screen.getByText('运行状态'));

    const fetchCell = screen.getByTestId('run-diagnostic-fetch-daily_data');
    expect(fetchCell).toHaveTextContent('日线数据 DailyFetcher 成功');
    expect(fetchCell).not.toHaveTextContent('未进入本次分析输入');
    expect(screen.getByTestId('run-diagnostic-usage-daily_data')).toHaveTextContent('未进入分析');
  });

  it('treats session-isolated quote metadata as fetch success but analysis usage missing', () => {
    const isolatedQuoteSummary: RunDiagnosticSummary = {
      ...mergedSummary,
      components: {
        ...mergedSummary.components,
        realtimeQuote: {
          key: 'realtime_quote',
          label: '实时行情',
          status: 'degraded',
          message: '实时行情 QuoteFetcher 成功，但实时行情未进入本次分析输入',
          details: {
            providerRunStatus: 'ok',
            providerRunMessage: '实时行情 QuoteFetcher 成功',
            provider: 'QuoteFetcher',
            analysisInputUsed: false,
            analysisInputStatus: 'missing',
            analysisInputIsolatedForSession: true,
          },
        },
        notification: {
          ...mergedSummary.components.notification,
          status: 'ok',
          message: '通知发送成功',
        },
      },
    };
    const isolatedQuoteOverview: AnalysisContextPackOverview = {
      ...mergedOverview,
      blocks: mergedOverview.blocks.map((block) => (
        block.key === 'quote'
          ? {
              ...block,
              status: 'missing',
              source: 'futu',
              warnings: ['realtime_quote_ineligible_for_session'],
              missingReasons: ['realtime_quote_missing'],
            }
          : block
      )),
      counts: { ...mergedOverview.counts, available: 1, missing: 2 },
      warnings: ['realtime_quote_ineligible_for_session'],
    };

    render(<ReportDiagnostics summary={isolatedQuoteSummary} overview={isolatedQuoteOverview} />);
    fireEvent.click(screen.getByText('运行状态'));

    const fetchCell = screen.getByTestId('run-diagnostic-fetch-realtime_quote');
    expect(fetchCell).toHaveTextContent('实时行情 QuoteFetcher 成功');
    expect(fetchCell).not.toHaveTextContent('未进入本次分析输入');
    const usageCell = screen.getByTestId('run-diagnostic-usage-realtime_quote');
    expect(usageCell).toHaveTextContent('未进入分析');
    expect(usageCell).not.toHaveTextContent('已进入分析');
    expect(usageCell).not.toHaveTextContent('使用过期数据');
  });

  it('renders normal skipped fetch paths as skipped rows without unknown record counts', () => {
    const skippedSummary: RunDiagnosticSummary = {
      ...mergedSummary,
      status: 'normal',
      statusLabel: '正常',
      reason: '核心链路未发现异常',
      components: {
        ...mergedSummary.components,
        realtimeQuote: {
          key: 'realtime_quote',
          label: '实时行情',
          status: 'skipped',
          message: '实时行情已禁用，未发起抓取',
          details: {
            providerRunStatus: 'skipped',
            providerRunMessage: '实时行情已禁用，未发起抓取',
            analysisInputUsed: false,
            analysisInputStatus: 'missing',
            realtimeQuoteDisabled: true,
          },
        },
        dailyData: {
          key: 'daily_data',
          label: '日线数据',
          status: 'skipped',
          message: '日线数据使用本地已有数据，未发起外部抓取',
          details: {
            providerRunStatus: 'skipped',
            providerRunMessage: '日线数据使用本地已有数据，未发起外部抓取',
            analysisInputUsed: true,
            analysisInputStatus: 'available',
          },
        },
        news: {
          ...mergedSummary.components.news,
          status: 'ok',
          message: '新闻检索返回 3 条结果',
          details: { recordCount: 3, analysisInputUsed: true },
        },
        notification: {
          ...mergedSummary.components.notification,
          status: 'skipped',
          message: '通知未配置或本次跳过',
        },
      },
    };
    const skippedOverview: AnalysisContextPackOverview = {
      ...mergedOverview,
      blocks: mergedOverview.blocks.map((block) => {
        if (block.key === 'quote') {
          return {
            ...block,
            status: 'missing',
            source: null,
            warnings: [],
            missingReasons: ['realtime_quote_missing'],
          };
        }
        if (block.key === 'news') {
          return { ...block, status: 'available', missingReasons: [] };
        }
        return block;
      }),
      counts: { ...mergedOverview.counts, available: 2, missing: 1 },
      warnings: [],
    };

    render(<ReportDiagnostics summary={skippedSummary} overview={skippedOverview} />);
    fireEvent.click(screen.getByText('运行状态'));

    expect(screen.getByTestId('run-diagnostic-fetch-realtime_quote')).toHaveTextContent('实时行情已禁用，未发起抓取');
    expect(screen.getByTestId('run-diagnostic-usage-realtime_quote')).toHaveTextContent('未进入分析');
    expect(screen.getByTestId('run-diagnostic-fetch-daily_data')).toHaveTextContent('日线数据使用本地已有数据，未发起外部抓取');
    expect(screen.getByTestId('run-diagnostic-usage-daily_data')).toHaveTextContent('已进入分析');
    expect(screen.getByTestId('run-diagnostic-row-realtime_quote')).toHaveTextContent('已跳过');
    expect(screen.getByTestId('run-diagnostic-row-daily_data')).toHaveTextContent('已跳过');
  });

  it('keeps stale usage label for a real stale quote that entered analysis', () => {
    const staleQuoteSummary: RunDiagnosticSummary = {
      ...mergedSummary,
      components: {
        ...mergedSummary.components,
        realtimeQuote: {
          key: 'realtime_quote',
          label: '实时行情',
          status: 'ok',
          message: '实时行情 QuoteFetcher 成功',
          details: {
            provider: 'QuoteFetcher',
            analysisInputUsed: true,
            analysisInputStatus: 'stale',
          },
        },
        notification: {
          ...mergedSummary.components.notification,
          status: 'ok',
          message: '通知发送成功',
        },
      },
    };
    const staleQuoteOverview: AnalysisContextPackOverview = {
      ...mergedOverview,
      blocks: mergedOverview.blocks.map((block) => (
        block.key === 'quote'
          ? { ...block, status: 'stale', warnings: ['quote_stale'] }
          : block
      )),
      counts: { ...mergedOverview.counts, available: 1, stale: 1 },
    };

    render(<ReportDiagnostics summary={staleQuoteSummary} overview={staleQuoteOverview} />);
    fireEvent.click(screen.getByText('运行状态'));

    expect(screen.getByTestId('run-diagnostic-fetch-realtime_quote')).toHaveTextContent('实时行情 QuoteFetcher 成功');
    const usageCell = screen.getByTestId('run-diagnostic-usage-realtime_quote');
    expect(usageCell).toHaveTextContent('使用过期数据');
    expect(usageCell).not.toHaveTextContent('已进入分析');
  });
});
