import { StrictMode } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { historyApi } from '../../../api/history';
import type { AnalysisContextPackOverview, RunDiagnosticSummary } from '../../../types/analysis';
import { ReportDiagnostics } from '../ReportDiagnostics';

const inputs = (blocks: AnalysisContextPackOverview['blocks']): AnalysisContextPackOverview => ({
  packVersion: '1', subject: { code: 'EXAMPLE' }, blocks, warnings: [], metadata: {},
  counts: { available: 0, missing: 1, notSupported: 0, fallback: 0, stale: 0, estimated: 0, partial: 0, fetchFailed: 0 },
});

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
    expect(screen.getByText('已降级')).toBeInTheDocument();
    expect(screen.getByText('未配置')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '复制排障信息' }));

    await waitFor(() => {
      expect(navigator.clipboard.writeText).toHaveBeenCalledWith(diagnosticSummary.copyText);
    });
    await waitFor(() => {
      expect(screen.getByRole('button', { name: '已复制' })).toBeInTheDocument();
    });
  });

  it('keeps a saved report usable when the diagnostics response lacks a reason and status', async () => {
    vi.mocked(historyApi.getDiagnostics).mockResolvedValue({} as RunDiagnosticSummary);
    render(<ReportDiagnostics recordId={1} />);
    await waitFor(() => expect(screen.queryByText('诊断加载中...')).not.toBeInTheDocument());
    expect(screen.getByText('未知')).toBeInTheDocument();
    expect(screen.getByText('暂无组件诊断')).toBeInTheDocument();
  });

  it('distinguishes missing diagnostic records from missing inputs and keeps trace IDs collapsed', () => {
    render(<ReportDiagnostics
      summary={{
        ...diagnosticSummary, status: 'normal', statusLabel: '正常', reason: '正常',
        components: { news: { key: 'news', label: '新闻', status: 'unknown', message: '无检索记录' } },
      }}
      overview={inputs([{ key: 'news', label: '新闻', status: 'missing', warnings: [], missingReasons: [] }])}
    />);
    expect(screen.getByText('记录不完整')).toBeInTheDocument();
    expect(screen.getByText('缺少记录 1')).toBeInTheDocument();
    expect(screen.queryByText('正常')).not.toBeInTheDocument();
    fireEvent.click(screen.getByText('运行状态'));
    expect(screen.queryByText('未进入分析')).not.toBeInTheDocument();
    expect(screen.getByText('无检索记录')).toBeInTheDocument();
    expect(screen.getByText(/trace-1234567890abcdef/).closest('details')).not.toHaveAttribute('open');
  });

  it('keeps the only input record when there is no diagnostics endpoint', () => {
    render(<ReportDiagnostics overview={inputs([
      { key: 'news', label: '新闻', status: 'missing', warnings: [], missingReasons: [] },
    ])} />);
    fireEvent.click(screen.getByText('运行状态'));
    expect(screen.getByText(/初始输入中没有新闻/)).toBeVisible();
    expect(screen.getByText('运行诊断暂不可用')).toBeVisible();
  });

  it('preserves retrieval counts separately from the input status for historical reports', () => {
    render(<ReportDiagnostics summary={{
      ...diagnosticSummary, reason: '新闻检索返回 3 条结果',
      components: {
        news: { key: 'news', label: '新闻', status: 'degraded', message: '新闻检索返回 3 条结果',
          details: { analysisInputStatus: 'missing' } },
        daily: { key: 'daily_data', label: '日线', status: 'ok', message: '日线获取成功' },
      },
    }} />);
    expect(screen.getByText('异常 1')).toBeInTheDocument();
    expect(screen.getByText(/新闻检索返回 3 条结果.*后续是否补充未记录/)).toBeInTheDocument();
    expect(screen.queryByText('未进入分析')).not.toBeInTheDocument();
    expect(screen.getByText('未记录输入情况')).toBeInTheDocument();
  });

  it.each([
    ['ok', '新闻检索返回 3 条结果，本次分析已收到新闻证据', { recordCount: 3 }],
    ['degraded', '新闻检索返回 3 条结果，但新闻未进入本次分析输入',
      { recordCount: 3, analysisInputStatus: 'missing', evidenceScope: 'retrieval_vs_analysis_input' }],
    ['unknown', '新闻未进入本次分析输入',
      { analysis_input_status: 'missing', evidence_scope: 'analysis_input_only' }],
  ] as const)('shows one news diagnosis for %s even when the initial block is empty', (status, message, details) => {
    render(<ReportDiagnostics
      summary={{
        ...diagnosticSummary, reason: message,
        components: { news: { key: 'news', label: '新闻', status, message, details } },
      }}
      overview={inputs([{ key: 'news', label: '新闻', status: 'missing', warnings: [], missingReasons: [] }])}
    />);
    expect(screen.getByText(message)).toBeInTheDocument();
    expect(screen.queryByText('未进入分析')).not.toBeInTheDocument();
    expect(screen.queryByText(/后续是否补充未记录/)).not.toBeInTheDocument();
  });

  it('matches quotes and daily bars by block key and keeps the status separate from retrieval', () => {
    render(<ReportDiagnostics
      summary={{
        ...diagnosticSummary, status: 'normal', statusLabel: '正常', reason: '正常',
        components: {
          dailyData: { key: 'daily_data', label: '日线', status: 'ok', message: '日线已获取' },
          realtimeQuote: { key: 'realtime_quote', label: '行情', status: 'ok', message: '行情已获取' },
        },
      }}
      overview={inputs([
        { key: 'daily_bars', label: '日线', status: 'available', warnings: [], missingReasons: [] },
        { key: 'quote', label: '行情', status: 'missing', warnings: [], missingReasons: [] },
      ])}
    />);
    expect(screen.getByText('行情').parentElement).toHaveTextContent('未进入分析');
    expect(screen.getByText('日线').parentElement).toHaveTextContent('已进入分析');
    expect(screen.getAllByText('正常')).toHaveLength(3);
  });

  it('separates chip fallback success from a missing initial block', () => {
    render(<ReportDiagnostics
      summary={{
        ...diagnosticSummary,
        components: { chip: { key: 'chip', label: '筹码分布', status: 'degraded',
          message: 'Tushare 权限不足，AkShare 获取成功', details: { successfulSources: ['AkShare'] } } },
      }}
      overview={inputs([{ key: 'chip', label: '筹码', status: 'missing', warnings: [], missingReasons: [] }])}
    />);
    fireEvent.click(screen.getByText('运行状态'));
    expect(screen.getByText('已获取')).toBeVisible();
    expect(screen.getByText('初始输入无筹码')).toBeVisible();
    expect(screen.queryByText('未进入分析')).toBeNull();
    expect(screen.queryByText('筹码')).toBeNull();
  });

  it('keeps the input card order, replaces duplicate inputs and groups services separately', () => {
    render(<ReportDiagnostics summary={{
      ...diagnosticSummary,
      components: {
        realtime_quote: { key: 'realtime_quote', label: '实时行情', status: 'ok', message: '腾讯' },
        news: { key: 'news', label: '新闻搜索', status: 'ok', message: '检索到 3 条新闻' },
        history: { key: 'history', label: '历史保存', status: 'ok', message: '已保存' },
      },
    }} overview={inputs([
      { key: 'technical', label: '技术', status: 'available', warnings: [], missingReasons: [] },
      { key: 'quote', label: '行情', status: 'available', warnings: [], missingReasons: [] },
    ])} />);
    fireEvent.click(screen.getByText('运行状态'));
    const group = screen.getByTestId('analysis-context-summary');
    const cards = group.querySelectorAll('.home-subpanel');
    expect(cards).toHaveLength(3);
    expect(cards[0]).toHaveTextContent('技术');
    expect(cards[1]).toHaveTextContent('实时行情');
    expect(cards[2]).toHaveTextContent('新闻搜索');
    expect(group).not.toHaveTextContent('历史保存');
    expect(screen.queryByText('行情')).toBeNull();
  });

  it('distinguishes local estimates from retrieved provider data', () => {
    render(<ReportDiagnostics
      summary={{
        ...diagnosticSummary,
        components: { chip: { key: 'chip', label: '筹码分布', status: 'degraded',
          message: '本地估算（BaoStock 日线，2026-12-21）', details: { successfulSources: ['BaoStock'] } } },
      }}
      overview={inputs([{ key: 'chip', label: '筹码', status: 'estimated', source: 'local_estimate_baostock',
        warnings: [], missingReasons: [] }])}
    />);
    fireEvent.click(screen.getByText('运行状态'));
    expect(screen.getByText('本地估算')).toBeVisible();
    expect(screen.getByText('已进入分析')).toBeVisible();
    expect(screen.getByText('本地估算（BaoStock 日线，2026-12-21）')).toBeVisible();
    expect(screen.queryByText('已获取')).toBeNull();
    expect(screen.queryByText(/local_estimate_baostock/, { selector: 'p' })).toBeNull();
  });

  it('shows provider reasons when chip data is unavailable', () => {
    const message = 'Tushare 接口权限不足，AkShare 连接中断或超时，东方财富妙想 未配置 MX_APIKEY';
    render(<ReportDiagnostics summary={{
      ...diagnosticSummary,
      components: { chip: { key: 'chip', label: '筹码分布', status: 'degraded', message } },
    }} />);
    fireEvent.click(screen.getByText('运行状态'));
    expect(screen.getByText('筹码分布')).toBeInTheDocument();
    expect(screen.getByText(message)).toBeInTheDocument();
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
