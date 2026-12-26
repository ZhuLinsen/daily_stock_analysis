import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { UiLanguageProvider, useUiLanguage } from '../../../contexts/UiLanguageContext';
import { formatDateTime, formatShortDateTime } from '../../../utils/format';
import { UI_LANGUAGE_STORAGE_KEY } from '../../../utils/uiLanguage';
import { StockHistoryTrendDrawer } from '../StockHistoryTrendDrawer';
import type { AnalysisReport, HistoryItem } from '../../../types/analysis';

const report: AnalysisReport = {
  meta: {
    id: 1,
    queryId: 'q-1',
    stockCode: '600519',
    stockName: '贵州茅台',
    reportType: 'detailed',
    createdAt: '2026-03-20T08:00:00Z',
  },
  summary: {
    analysisSummary: '等待确认',
    operationAdvice: '买入',
    action: 'avoid',
    actionLabel: '回避',
    trendPrediction: '震荡',
    sentimentScore: 35,
  },
};

const items: HistoryItem[] = [
  {
    id: 1,
    queryId: 'q-1',
    stockCode: '600519',
    stockName: '贵州茅台',
    sentimentScore: 35,
    operationAdvice: '买入',
    action: 'avoid',
    actionLabel: '回避',
    trendPrediction: '震荡',
    createdAt: '2026-03-20T08:00:00Z',
  },
];

describe('StockHistoryTrendDrawer', () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  it('uses structured action in summary and rows', () => {
    render(
      <StockHistoryTrendDrawer
        report={report}
        items={items}
        total={1}
        hasMore={false}
        isLoading={false}
        isLoadingMore={false}
        filters={{ range: 'all', model: 'all', sort: 'desc' }}
        onClose={vi.fn()}
        onRangeChange={vi.fn()}
        onLoadMore={vi.fn()}
        onSelectRecord={vi.fn()}
        onRetry={vi.fn()}
      />,
    );

    expect(screen.getAllByText('回避').length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByText('买入')).not.toBeInTheDocument();
  });

  it('keeps full legacy operation advice when structured action is absent', () => {
    render(
      <StockHistoryTrendDrawer
        report={{
          ...report,
          summary: {
            ...report.summary,
            operationAdvice: '继续持有，等待突破',
            action: null,
            actionLabel: null,
          },
        }}
        items={[
          {
            ...items[0],
            operationAdvice: '继续持有，等待突破',
            action: null,
            actionLabel: null,
          },
        ]}
        total={1}
        hasMore={false}
        isLoading={false}
        isLoadingMore={false}
        filters={{ range: 'all', model: 'all', sort: 'desc' }}
        onClose={vi.fn()}
        onRangeChange={vi.fn()}
        onLoadMore={vi.fn()}
        onSelectRecord={vi.fn()}
        onRetry={vi.fn()}
      />,
    );

    expect(screen.getAllByText('继续持有，等待突破').length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByText('持有')).not.toBeInTheDocument();
  });

  it('keeps multi-guard legacy advice as full text when structured action is absent', () => {
    render(
      <StockHistoryTrendDrawer
        report={{
          ...report,
          summary: {
            ...report.summary,
            operationAdvice: 'risk alert, avoid buying',
            action: null,
            actionLabel: null,
          },
        }}
        items={[
          {
            ...items[0],
            operationAdvice: 'risk alert, avoid buying',
            action: null,
            actionLabel: null,
          },
        ]}
        total={1}
        hasMore={false}
        isLoading={false}
        isLoadingMore={false}
        filters={{ range: 'all', model: 'all', sort: 'desc' }}
        onClose={vi.fn()}
        onRangeChange={vi.fn()}
        onLoadMore={vi.fn()}
        onSelectRecord={vi.fn()}
        onRetry={vi.fn()}
      />,
    );

    expect(screen.getAllByText('risk alert, avoid buying').length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByText('回避')).not.toBeInTheDocument();
    expect(screen.queryByText('预警')).not.toBeInTheDocument();
  });

  it('uses localized taxonomy labels before server labels in English UI mode', () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');

    render(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={{
            ...report,
            summary: {
              ...report.summary,
              action: 'sell',
              actionLabel: '买入',
            },
          }}
          items={[
            {
              ...items[0],
              action: 'sell',
              actionLabel: '买入',
            },
          ]}
          total={1}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    expect(screen.getAllByText('Sell').length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByText('买入')).not.toBeInTheDocument();
  });

  it('keeps month and day intact in EN rows and immediately re-formats latest and row timestamps on language switch', () => {
    const iso = '2026-05-18T09:30:00Z';
    const zhLatest = formatDateTime(iso, 'zh');
    const enLatest = formatDateTime(iso, 'en');
    const zhShort = formatShortDateTime(iso, 'zh');
    const enShort = formatShortDateTime(iso, 'en');

    const WrapperDrawer = () => {
      const { setLanguage } = useUiLanguage();
      return (
        <>
          <button type="button" onClick={() => setLanguage('en')}>
            switch-en
          </button>
          <StockHistoryTrendDrawer
            report={{
              ...report,
              meta: { ...report.meta, createdAt: iso },
            }}
            items={[{ ...items[0], createdAt: iso }]}
            total={1}
            hasMore={false}
            isLoading={false}
            isLoadingMore={false}
            filters={{ range: 'all', model: 'all', sort: 'desc' }}
            onClose={vi.fn()}
            onRangeChange={vi.fn()}
            onLoadMore={vi.fn()}
            onSelectRecord={vi.fn()}
            onRetry={vi.fn()}
          />
        </>
      );
    };

    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');
    render(
      <UiLanguageProvider>
        <WrapperDrawer />
      </UiLanguageProvider>,
    );

    expect(screen.getByText(`最近一次 ${zhLatest}`)).toBeInTheDocument();
    expect(screen.getByText(zhShort)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'switch-en' }));

    expect(screen.getByText(`Latest ${enLatest}`)).toBeInTheDocument();
    expect(screen.getByText(enShort)).toBeInTheDocument();
    expect(enShort).toMatch(/^05\/18/);
    expect(screen.queryByText(/^\/2026/)).not.toBeInTheDocument();
  });

  it('sorts items descending by createdAt before computing positive delta and action switch', () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');

    const older: HistoryItem = {
      id: 10,
      queryId: 'q-10',
      stockCode: 'SH600519',
      sentimentScore: 62,
      action: 'watch',
      actionLabel: '观望',
      operationAdvice: 'Watch',
      createdAt: '2026-05-15T08:00:00Z',
    };
    const newest: HistoryItem = {
      id: 12,
      queryId: 'q-12',
      stockCode: '600519.SH',
      sentimentScore: 70,
      action: 'buy',
      actionLabel: '买入',
      operationAdvice: 'Buy',
      createdAt: '2026-05-18T08:00:00Z',
    };
    const oldestSelected: HistoryItem = {
      id: 5,
      queryId: 'q-5',
      stockCode: '600519',
      sentimentScore: 40,
      action: 'avoid',
      actionLabel: '回避',
      operationAdvice: 'Avoid',
      createdAt: '2026-05-01T08:00:00Z',
    };

    render(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={{
            ...report,
            meta: { ...report.meta, id: 5, createdAt: oldestSelected.createdAt },
          }}
          items={[oldestSelected, older, newest]}
          total={3}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    const strip = screen.getByTestId('stock-history-delta-strip');
    expect(screen.getByText(`Latest ${formatDateTime(newest.createdAt, 'en')}`)).toBeInTheDocument();
    expect(screen.queryByText(`Latest ${formatDateTime(oldestSelected.createdAt, 'en')}`)).not.toBeInTheDocument();
    expect(strip).toHaveTextContent('Latest vs previous');
    expect(strip).toHaveTextContent('+8');
    expect(strip.querySelector('.text-success')).toHaveTextContent('+8');
    expect(strip).toHaveTextContent('Watch');
    expect(strip).toHaveTextContent('→');
    expect(strip).toHaveTextContent('Buy');
    expect(strip).toHaveTextContent('3d apart');
  });

  it('shows negative score delta, unchanged advice across structured and explicit actionLabel records, and sub-day interval', () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');

    render(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={report}
          items={[
            {
              id: 21,
              queryId: 'q-21',
              stockCode: '600519',
              sentimentScore: 0,
              action: 'hold',
              actionLabel: '持有',
              operationAdvice: '卖出',
              createdAt: '2026-05-18T10:00:00Z',
            },
            {
              id: 20,
              queryId: 'q-20',
              stockCode: '600519',
              sentimentScore: 5,
              action: null,
              actionLabel: '持有',
              operationAdvice: '观望',
              createdAt: '2026-05-18T02:00:00Z',
            },
          ]}
          total={2}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    const strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip).toHaveTextContent('-5');
    expect(strip.querySelector('.text-danger')).toHaveTextContent('-5');
    expect(strip).toHaveTextContent('持有');
    expect(strip).toHaveTextContent('未变');
    expect(strip).not.toHaveTextContent('→');
    expect(strip).toHaveTextContent('不足 1 天');
  });

  it('shows zero score delta when both records have identical finite scores', () => {
    render(
      <StockHistoryTrendDrawer
        report={report}
        items={[
          {
            id: 31,
            queryId: 'q-31',
            stockCode: '600519',
            sentimentScore: 60,
            action: 'hold',
            createdAt: '2026-05-18T08:00:00Z',
          },
          {
            id: 30,
            queryId: 'q-30',
            stockCode: '600519',
            sentimentScore: 60,
            action: 'hold',
            createdAt: '2026-05-17T08:00:00Z',
          },
        ]}
        total={2}
        hasMore={false}
        isLoading={false}
        isLoadingMore={false}
        filters={{ range: 'all', model: 'all', sort: 'desc' }}
        onClose={vi.fn()}
        onRangeChange={vi.fn()}
        onLoadMore={vi.fn()}
        onSelectRecord={vi.fn()}
        onRetry={vi.fn()}
      />,
    );

    const strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip.querySelector('.text-secondary-text')).toHaveTextContent('0');
    expect(strip).toHaveTextContent('间隔 1 天');
  });

  it('omits missing score delta without fabricating 0', () => {
    render(
      <StockHistoryTrendDrawer
        report={report}
        items={[
          {
            id: 41,
            queryId: 'q-41',
            stockCode: '600519',
            sentimentScore: undefined,
            action: 'buy',
            createdAt: '2026-05-18T08:00:00Z',
          },
          {
            id: 40,
            queryId: 'q-40',
            stockCode: '600519',
            sentimentScore: 55,
            action: 'watch',
            createdAt: '2026-05-16T08:00:00Z',
          },
        ]}
        total={2}
        hasMore={false}
        isLoading={false}
        isLoadingMore={false}
        filters={{ range: 'all', model: 'all', sort: 'desc' }}
        onClose={vi.fn()}
        onRangeChange={vi.fn()}
        onLoadMore={vi.fn()}
        onSelectRecord={vi.fn()}
        onRetry={vi.fn()}
      />,
    );

    const strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip).not.toHaveTextContent('分数');
    expect(strip).toHaveTextContent('观望');
    expect(strip).toHaveTextContent('→');
    expect(strip).toHaveTextContent('买入');
    expect(strip).toHaveTextContent('间隔 2 天');
  });

  it('hides delta strip for single record, duplicate ids, mismatched codes/asset types, invalid dates, or empty fields', () => {
    const baseProps = {
      report,
      total: 2,
      hasMore: false,
      isLoading: false,
      isLoadingMore: false,
      filters: { range: 'all' as const, model: 'all', sort: 'desc' as const },
      onClose: vi.fn(),
      onRangeChange: vi.fn(),
      onLoadMore: vi.fn(),
      onSelectRecord: vi.fn(),
      onRetry: vi.fn(),
    };

    const { rerender } = render(<StockHistoryTrendDrawer {...baseProps} items={items} total={1} />);
    expect(screen.queryByTestId('stock-history-delta-strip')).not.toBeInTheDocument();

    // Duplicate IDs must not compare a record with itself
    rerender(<StockHistoryTrendDrawer {...baseProps} items={[items[0], items[0]]} />);
    expect(screen.queryByTestId('stock-history-delta-strip')).not.toBeInTheDocument();

    // Mismatched stock codes
    rerender(
      <StockHistoryTrendDrawer
        {...baseProps}
        items={[
          { ...items[0], id: 2, stockCode: '600519', createdAt: '2026-05-18T08:00:00Z' },
          { ...items[0], id: 1, stockCode: '000001', createdAt: '2026-05-17T08:00:00Z' },
        ]}
      />,
    );
    expect(screen.queryByTestId('stock-history-delta-strip')).not.toBeInTheDocument();

    // Same digits but different asset types (index vs stock)
    rerender(
      <StockHistoryTrendDrawer
        {...baseProps}
        items={[
          { ...items[0], id: 2, stockCode: 'sh000016', assetType: 'index', createdAt: '2026-05-18T08:00:00Z' },
          { ...items[0], id: 1, stockCode: '000016', assetType: 'stock', createdAt: '2026-05-17T08:00:00Z' },
        ]}
      />,
    );
    expect(screen.queryByTestId('stock-history-delta-strip')).not.toBeInTheDocument();

    // Invalid calendar rollover date leaves only 1 valid record
    rerender(
      <StockHistoryTrendDrawer
        {...baseProps}
        items={[
          { ...items[0], id: 2, createdAt: '2026-02-30T08:00:00Z' },
          { ...items[0], id: 1, createdAt: '2026-05-17T08:00:00Z' },
        ]}
      />,
    );
    expect(screen.queryByTestId('stock-history-delta-strip')).not.toBeInTheDocument();

    // Both score and advice missing
    rerender(
      <StockHistoryTrendDrawer
        {...baseProps}
        items={[
          {
            id: 2,
            queryId: 'q-2',
            stockCode: '600519',
            sentimentScore: undefined,
            operationAdvice: '',
            action: null,
            actionLabel: null,
            createdAt: '2026-05-18T08:00:00Z',
          },
          {
            id: 1,
            queryId: 'q-1',
            stockCode: '600519',
            sentimentScore: undefined,
            operationAdvice: '',
            action: null,
            actionLabel: null,
            createdAt: '2026-05-17T08:00:00Z',
          },
        ]}
      />,
    );
    expect(screen.queryByTestId('stock-history-delta-strip')).not.toBeInTheDocument();
  });

  it('ignores invalid-dated rows when two valid records exist and handles decimal score rounding', () => {
    render(
      <StockHistoryTrendDrawer
        report={report}
        items={[
          {
            id: 99,
            queryId: 'q-99',
            stockCode: '600519',
            sentimentScore: 99,
            action: 'sell',
            createdAt: 'invalid-date',
          },
          {
            id: 51,
            queryId: 'q-51',
            stockCode: '600519',
            sentimentScore: 70.3,
            action: null,
            actionLabel: null,
            operationAdvice: undefined,
            createdAt: '2026-05-18',
          },
          {
            id: 50,
            queryId: 'q-50',
            stockCode: '600519',
            sentimentScore: 70.1,
            action: 'watch',
            createdAt: '2026-05-15',
          },
        ]}
        total={3}
        hasMore={false}
        isLoading={false}
        isLoadingMore={false}
        filters={{ range: 'all', model: 'all', sort: 'desc' }}
        onClose={vi.fn()}
        onRangeChange={vi.fn()}
        onLoadMore={vi.fn()}
        onSelectRecord={vi.fn()}
        onRetry={vi.fn()}
      />,
    );

    const strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip).toHaveTextContent('+0.2');
    expect(strip).toHaveTextContent('间隔 3 天');
    expect(strip).not.toHaveTextContent('卖出');
    expect(strip).not.toHaveTextContent('→');
  });

  it('excludes cross-market alias records that do not match the drawer target stock', () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');

    const szReport: AnalysisReport = {
      ...report,
      meta: {
        ...report.meta,
        id: 1,
        stockCode: '000660.SZ',
        stockName: '深市示例',
        assetType: 'stock',
        createdAt: '2026-05-10T08:00:00Z',
      },
    };
    const krOlder: HistoryItem = {
      id: 10,
      queryId: 'q-10',
      stockCode: '000660.KS',
      region: 'kr',
      sentimentScore: 55,
      action: 'watch',
      createdAt: '2026-05-15T08:00:00Z',
    };
    const krNewer: HistoryItem = {
      id: 11,
      queryId: 'q-11',
      stockCode: '000660.KS',
      region: 'kr',
      sentimentScore: 73,
      action: 'buy',
      createdAt: '2026-05-18T08:00:00Z',
    };
    const szOlder: HistoryItem = {
      id: 1,
      queryId: 'q-1',
      stockCode: '000660.SZ',
      region: 'cn',
      sentimentScore: 42,
      action: 'watch',
      createdAt: '2026-05-10T08:00:00Z',
    };
    const szNewer: HistoryItem = {
      id: 2,
      queryId: 'q-2',
      stockCode: '000660.SZ',
      region: 'cn',
      sentimentScore: 50,
      action: 'hold',
      createdAt: '2026-05-13T08:00:00Z',
    };

    const { rerender } = render(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={szReport}
          items={[szOlder, krNewer, krOlder]}
          total={3}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    expect(screen.queryByTestId('stock-history-delta-strip')).not.toBeInTheDocument();
    expect(screen.getByText(`最近一次 ${formatDateTime(szOlder.createdAt, 'zh')}`)).toBeInTheDocument();
    expect(screen.queryByText(`最近一次 ${formatDateTime(krNewer.createdAt, 'zh')}`)).not.toBeInTheDocument();

    rerender(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={szReport}
          items={[szOlder, krNewer, krOlder, szNewer]}
          total={4}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    const strip = screen.getByTestId('stock-history-delta-strip');
    expect(screen.getByText(`最近一次 ${formatDateTime(szNewer.createdAt, 'zh')}`)).toBeInTheDocument();
    expect(strip).toHaveTextContent('+8');
    expect(strip).toHaveTextContent('观望');
    expect(strip).toHaveTextContent('持有');
    expect(strip).toHaveTextContent('间隔 3 天');
    expect(strip).not.toHaveTextContent('+18');
    expect(strip).not.toHaveTextContent('买入');
  });

  it('hides delta strip for market review history while keeping latest summary date sorted', () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');

    const olderZhReview: HistoryItem = {
      id: 1,
      queryId: 'mr-1',
      stockCode: 'MARKET',
      reportType: 'market_review',
      region: 'cn',
      sentimentScore: 50,
      operationAdvice: '查看复盘',
      action: null,
      actionLabel: null,
      createdAt: '2026-05-01T08:00:00Z',
    };
    const newerEnReview: HistoryItem = {
      id: 2,
      queryId: 'mr-2',
      stockCode: 'MARKET',
      reportType: 'market_review',
      region: 'us',
      sentimentScore: 50,
      operationAdvice: 'View review',
      action: null,
      actionLabel: null,
      createdAt: '2026-05-20T08:00:00Z',
    };

    render(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={{
            ...report,
            meta: {
              ...report.meta,
              id: 1,
              stockCode: 'MARKET',
              stockName: '大盘复盘',
              reportType: 'market_review',
              createdAt: olderZhReview.createdAt,
            },
          }}
          items={[olderZhReview, newerEnReview]}
          total={2}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    expect(screen.queryByTestId('stock-history-delta-strip')).not.toBeInTheDocument();
    expect(screen.getByText(`最近一次 ${formatDateTime(newerEnReview.createdAt, 'zh')}`)).toBeInTheDocument();
    expect(screen.queryByText(`最近一次 ${formatDateTime(olderZhReview.createdAt, 'zh')}`)).not.toBeInTheDocument();
  });

  it('hides delta when hasMore leaves an injected older report as the only second record until load more fills the gap', () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');

    const szOldest: HistoryItem = {
      id: 1,
      queryId: 'q-1',
      stockCode: '000660.SZ',
      region: 'cn',
      sentimentScore: 40,
      action: 'watch',
      createdAt: '2026-05-01T08:00:00Z',
    };
    const krNewer: HistoryItem = {
      id: 30,
      queryId: 'q-30',
      stockCode: '000660.KS',
      region: 'kr',
      sentimentScore: 80,
      action: 'buy',
      createdAt: '2026-05-15T08:00:00Z',
    };
    const szLatest: HistoryItem = {
      id: 20,
      queryId: 'q-20',
      stockCode: '000660.SZ',
      region: 'cn',
      sentimentScore: 70,
      action: 'buy',
      createdAt: '2026-05-10T08:00:00Z',
    };
    const szPrevPage2: HistoryItem = {
      id: 19,
      queryId: 'q-19',
      stockCode: '000660.SZ',
      region: 'cn',
      sentimentScore: 62,
      action: 'hold',
      createdAt: '2026-05-09T08:00:00Z',
    };
    const szReport: AnalysisReport = {
      ...report,
      meta: {
        ...report.meta,
        id: 1,
        stockCode: '000660.SZ',
        assetType: 'stock',
        createdAt: szOldest.createdAt,
      },
    };

    const baseProps = {
      report: szReport,
      isLoading: false,
      isLoadingMore: false,
      filters: { range: 'all' as const, model: 'all', sort: 'desc' as const },
      onClose: vi.fn(),
      onRangeChange: vi.fn(),
      onLoadMore: vi.fn(),
      onSelectRecord: vi.fn(),
      onRetry: vi.fn(),
    };

    const { rerender } = render(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          {...baseProps}
          items={[szOldest, krNewer, szLatest]}
          deltaItems={[krNewer, szLatest]}
          total={4}
          hasMore={true}
        />
      </UiLanguageProvider>,
    );

    // Must not compare May 10 against injected May 1 (+30 / 9d) when page 1 only has May 10
    expect(screen.queryByTestId('stock-history-delta-strip')).not.toBeInTheDocument();
    expect(screen.getByText(`最近一次 ${formatDateTime(szLatest.createdAt, 'zh')}`)).toBeInTheDocument();

    // Even after page 2 loads May 1 (e.g. count()-vs-OFFSET race skipped May 9), delta stays hidden
    rerender(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          {...baseProps}
          items={[szOldest, krNewer, szLatest]}
          deltaItems={[krNewer, szLatest]}
          total={3}
          hasMore={false}
        />
      </UiLanguageProvider>,
    );
    expect(screen.queryByTestId('stock-history-delta-strip')).not.toBeInTheDocument();

    // Standalone fallback when deltaItems prop is omitted still skips injected older row while hasMore=true
    rerender(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          {...baseProps}
          items={[szOldest, krNewer, szLatest]}
          total={4}
          hasMore={true}
        />
      </UiLanguageProvider>,
    );
    expect(screen.queryByTestId('stock-history-delta-strip')).not.toBeInTheDocument();

    // On fresh atomic page-1 snapshot containing both May 10 and May 9, delta shows +8 / 1d
    rerender(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          {...baseProps}
          items={[szOldest, krNewer, szLatest, szPrevPage2]}
          deltaItems={[krNewer, szLatest, szPrevPage2]}
          total={3}
          hasMore={false}
        />
      </UiLanguageProvider>,
    );
    const strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip).toHaveTextContent('+8');
    expect(strip).toHaveTextContent('持有');
    expect(strip).toHaveTextContent('买入');
    expect(strip).toHaveTextContent('间隔 1 天');
    expect(strip).not.toHaveTextContent('+30');
    expect(strip).not.toHaveTextContent('9 天');
  });

  it('matches legacy SS-prefixed Shanghai codes with canonical numeric codes from either entry', () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');

    const legacySsOlder: HistoryItem = {
      id: 1,
      queryId: 'ss-1',
      stockCode: 'SS600519',
      sentimentScore: 62,
      action: 'watch',
      createdAt: '2026-05-15T08:00:00Z',
    };
    const canonicalNewer: HistoryItem = {
      id: 2,
      queryId: 'ss-2',
      stockCode: '600519',
      sentimentScore: 70,
      action: 'buy',
      createdAt: '2026-05-18T08:00:00Z',
    };

    const { rerender } = render(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={{
            ...report,
            meta: {
              ...report.meta,
              id: 1,
              stockCode: 'SS600519',
              createdAt: legacySsOlder.createdAt,
            },
          }}
          items={[legacySsOlder, canonicalNewer]}
          total={2}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    let strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip).toHaveTextContent('+8');
    expect(strip).toHaveTextContent('观望');
    expect(strip).toHaveTextContent('买入');
    expect(screen.getByText(`最近一次 ${formatDateTime(canonicalNewer.createdAt, 'zh')}`)).toBeInTheDocument();

    rerender(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={{
            ...report,
            meta: {
              ...report.meta,
              id: 2,
              stockCode: '600519',
              createdAt: canonicalNewer.createdAt,
            },
          }}
          items={[canonicalNewer, legacySsOlder]}
          total={2}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip).toHaveTextContent('+8');
    expect(screen.getByText(`最近一次 ${formatDateTime(canonicalNewer.createdAt, 'zh')}`)).toBeInTheDocument();
  });

  it('omits action delta when both records lack structured action and actionLabel', () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');

    const { rerender } = render(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={report}
          items={[
            {
              id: 62,
              queryId: 'q-62',
              stockCode: '600519',
              sentimentScore: 60,
              action: null,
              actionLabel: null,
              operationAdvice: '买入或卖出',
              createdAt: '2026-05-18T08:00:00Z',
            },
            {
              id: 61,
              queryId: 'q-61',
              stockCode: '600519',
              sentimentScore: 60,
              action: null,
              actionLabel: null,
              operationAdvice: 'buy or sell',
              createdAt: '2026-05-17T08:00:00Z',
            },
          ]}
          total={2}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    const strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip.querySelector('.text-secondary-text')).toHaveTextContent('0');
    expect(strip).not.toHaveTextContent('→');
    expect(strip).not.toHaveTextContent('buy or sell');
    expect(strip).not.toHaveTextContent('买入或卖出');

    rerender(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={report}
          items={[
            {
              id: 62,
              queryId: 'q-62',
              stockCode: '600519',
              sentimentScore: undefined,
              action: null,
              actionLabel: null,
              operationAdvice: '买入或卖出',
              createdAt: '2026-05-18T08:00:00Z',
            },
            {
              id: 61,
              queryId: 'q-61',
              stockCode: '600519',
              sentimentScore: undefined,
              action: null,
              actionLabel: null,
              operationAdvice: 'buy or sell',
              createdAt: '2026-05-17T08:00:00Z',
            },
          ]}
          total={2}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    expect(screen.queryByTestId('stock-history-delta-strip')).not.toBeInTheDocument();
  });

  it('matches canonical HK00700 and legacy bare 00700 records identically from either entry', () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');

    const hkHistory: HistoryItem[] = [
      { id: 1, queryId: 'hk-1', stockCode: 'HK00700', sentimentScore: 40, action: 'avoid', createdAt: '2026-05-15T08:00:00Z' },
      { id: 2, queryId: 'hk-2', stockCode: '00700', sentimentScore: 62, action: 'watch', createdAt: '2026-05-16T08:00:00Z' },
      { id: 3, queryId: 'hk-3', stockCode: 'HK00700', sentimentScore: 70, action: 'buy', createdAt: '2026-05-17T08:00:00Z' },
    ];

    const { rerender } = render(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={{
            ...report,
            meta: { ...report.meta, id: 3, stockCode: 'HK00700', createdAt: '2026-05-17T08:00:00Z' },
          }}
          items={hkHistory}
          deltaItems={hkHistory}
          total={3}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    let strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip).toHaveTextContent('+8');
    expect(strip).toHaveTextContent('观望');
    expect(strip).toHaveTextContent('买入');
    expect(strip).toHaveTextContent('间隔 1 天');

    rerender(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={{
            ...report,
            meta: { ...report.meta, id: 2, stockCode: '00700', createdAt: '2026-05-16T08:00:00Z' },
          }}
          items={hkHistory}
          deltaItems={hkHistory}
          total={3}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip).toHaveTextContent('+8');
    expect(strip).toHaveTextContent('观望');
    expect(strip).toHaveTextContent('买入');
    expect(strip).toHaveTextContent('间隔 1 天');
  });

  it('matches canonical HK00700 and 4-digit suffix 0700.HK neighbors identically and keeps sz399001 index isolated from bare stock 399001', () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');

    const hkFourDigitHistory: HistoryItem[] = [
      { id: 3, queryId: 'hk4-3', stockCode: 'HK00700', assetType: 'stock', sentimentScore: 70, action: 'buy', createdAt: '2026-05-17T08:00:00Z' },
      { id: 2, queryId: 'hk4-2', stockCode: '0700.HK', assetType: 'stock', sentimentScore: 62, action: 'hold', createdAt: '2026-05-16T08:00:00Z' },
      { id: 1, queryId: 'hk4-1', stockCode: 'HK00700', assetType: 'stock', sentimentScore: 40, action: 'watch', createdAt: '2026-05-15T08:00:00Z' },
    ];

    const { rerender } = render(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={{
            ...report,
            meta: { ...report.meta, id: 3, stockCode: 'HK00700', assetType: 'stock', createdAt: '2026-05-17T08:00:00Z' },
          }}
          items={hkFourDigitHistory}
          deltaItems={hkFourDigitHistory}
          total={3}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    let strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip).toHaveTextContent('+8');
    expect(strip).toHaveTextContent('间隔 1 天');
    expect(strip).not.toHaveTextContent('+30');

    rerender(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={{
            ...report,
            meta: { ...report.meta, id: 2, stockCode: '0700.HK', assetType: 'stock', createdAt: '2026-05-16T08:00:00Z' },
          }}
          items={hkFourDigitHistory}
          deltaItems={hkFourDigitHistory}
          total={3}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip).toHaveTextContent('+8');
    expect(strip).toHaveTextContent('间隔 1 天');

    // Registered index sz399001 (including rows persisted as SZ.399001 surfaced as sz399001/index)
    // computes +8 / 1d and ignores any same-number bare stock 399001 row.
    const indexHistory: HistoryItem[] = [
      { id: 13, queryId: 'idx-3', stockCode: 'sz399001', assetType: 'index', sentimentScore: 70, action: 'buy', createdAt: '2026-05-17T08:00:00Z' },
      { id: 14, queryId: 'stk-bare', stockCode: '399001', assetType: 'stock', sentimentScore: 95, action: 'sell', createdAt: '2026-05-16T12:00:00Z' },
      { id: 12, queryId: 'idx-2', stockCode: 'sz399001', assetType: 'index', sentimentScore: 62, action: 'hold', createdAt: '2026-05-16T08:00:00Z' },
      { id: 11, queryId: 'idx-1', stockCode: 'sz399001', assetType: 'index', sentimentScore: 40, action: 'watch', createdAt: '2026-05-15T08:00:00Z' },
    ];

    rerender(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={{
            ...report,
            meta: { ...report.meta, id: 12, stockCode: 'sz399001', assetType: 'index', createdAt: '2026-05-16T08:00:00Z' },
          }}
          items={indexHistory}
          deltaItems={indexHistory}
          total={3}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip).toHaveTextContent('+8');
    expect(strip).toHaveTextContent('间隔 1 天');
    expect(strip).not.toHaveTextContent('-25');
  });

  it('matches dotted HK.01810 with HK01810 and AAPL.US with AAPL identically from either entry', () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');

    const hkDottedHistory: HistoryItem[] = [
      { id: 23, queryId: 'xm-3', stockCode: 'HK01810', assetType: 'stock', sentimentScore: 70, action: 'buy', createdAt: '2026-05-17T08:00:00Z' },
      { id: 22, queryId: 'xm-2', stockCode: 'HK.01810', assetType: 'stock', sentimentScore: 62, action: 'hold', createdAt: '2026-05-16T08:00:00Z' },
      { id: 21, queryId: 'xm-1', stockCode: 'HK01810', assetType: 'stock', sentimentScore: 40, action: 'watch', createdAt: '2026-05-15T08:00:00Z' },
    ];

    const { rerender } = render(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={{
            ...report,
            meta: { ...report.meta, id: 23, stockCode: 'HK01810', assetType: 'stock', createdAt: '2026-05-17T08:00:00Z' },
          }}
          items={hkDottedHistory}
          deltaItems={hkDottedHistory}
          total={3}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    let strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip).toHaveTextContent('+8');
    expect(strip).toHaveTextContent('间隔 1 天');
    expect(strip).not.toHaveTextContent('+30');

    rerender(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={{
            ...report,
            meta: { ...report.meta, id: 22, stockCode: 'HK.01810', assetType: 'stock', createdAt: '2026-05-16T08:00:00Z' },
          }}
          items={hkDottedHistory}
          deltaItems={hkDottedHistory}
          total={3}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip).toHaveTextContent('+8');
    expect(strip).toHaveTextContent('间隔 1 天');

    const usHistory: HistoryItem[] = [
      { id: 33, queryId: 'us-3', stockCode: 'AAPL', assetType: 'stock', sentimentScore: 70, action: 'buy', createdAt: '2026-05-17T08:00:00Z' },
      { id: 32, queryId: 'us-2', stockCode: 'AAPL.US', assetType: 'stock', sentimentScore: 62, action: 'hold', createdAt: '2026-05-16T08:00:00Z' },
      { id: 31, queryId: 'us-1', stockCode: 'AAPL', assetType: 'stock', sentimentScore: 40, action: 'watch', createdAt: '2026-05-15T08:00:00Z' },
    ];

    for (const activeMeta of [
      { id: 33, stockCode: 'AAPL', createdAt: '2026-05-17T08:00:00Z' },
      { id: 32, stockCode: 'AAPL.US', createdAt: '2026-05-16T08:00:00Z' },
    ]) {
      rerender(
        <UiLanguageProvider>
          <StockHistoryTrendDrawer
            report={{
              ...report,
              meta: { ...report.meta, ...activeMeta, assetType: 'stock' },
            }}
            items={usHistory}
            deltaItems={usHistory}
            total={3}
            hasMore={false}
            isLoading={false}
            isLoadingMore={false}
            filters={{ range: 'all', model: 'all', sort: 'desc' }}
            onClose={vi.fn()}
            onRangeChange={vi.fn()}
            onLoadMore={vi.fn()}
            onSelectRecord={vi.fn()}
            onRetry={vi.fn()}
          />
        </UiLanguageProvider>,
      );

      strip = screen.getByTestId('stock-history-delta-strip');
      expect(strip).toHaveTextContent('+8');
      expect(strip).toHaveTextContent('间隔 1 天');
      expect(strip).not.toHaveTextContent('+30');
    }
  });

  it('matches US index aliases (DJI / DJIA / ^DJI) and lowercase persisted aliases while isolating bare 80700 from HK80700', () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');

    const djiHistory: HistoryItem[] = [
      { id: 43, queryId: 'dji-3', stockCode: '^DJI', sentimentScore: 70, action: 'buy', createdAt: '2026-05-17T08:00:00Z' },
      { id: 42, queryId: 'dji-2', stockCode: 'DJIA', assetType: 'stock', sentimentScore: 62, action: 'hold', createdAt: '2026-05-16T08:00:00Z' },
      { id: 41, queryId: 'dji-1', stockCode: 'DJI', assetType: 'stock', sentimentScore: 40, action: 'watch', createdAt: '2026-05-15T08:00:00Z' },
    ];

    const { rerender } = render(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={{
            ...report,
            meta: { ...report.meta, id: 43, stockCode: 'DJI', assetType: 'stock', createdAt: '2026-05-17T08:00:00Z' },
          }}
          items={djiHistory}
          deltaItems={djiHistory}
          total={3}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    let strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip).toHaveTextContent('+8');
    expect(strip).toHaveTextContent('间隔 1 天');

    const lowercaseUsHistory: HistoryItem[] = [
      { id: 53, queryId: 'lc-3', stockCode: 'AAPL', assetType: 'stock', sentimentScore: 70, action: 'buy', createdAt: '2026-05-17T08:00:00Z' },
      { id: 52, queryId: 'lc-2', stockCode: 'aapl.us', assetType: 'stock', sentimentScore: 62, action: 'hold', createdAt: '2026-05-16T08:00:00Z' },
      { id: 51, queryId: 'lc-1', stockCode: 'AAPL', assetType: 'stock', sentimentScore: 40, action: 'watch', createdAt: '2026-05-15T08:00:00Z' },
    ];

    rerender(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={{
            ...report,
            meta: { ...report.meta, id: 53, stockCode: 'AAPL', assetType: 'stock', createdAt: '2026-05-17T08:00:00Z' },
          }}
          items={lowercaseUsHistory}
          deltaItems={lowercaseUsHistory}
          total={3}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip).toHaveTextContent('+8');
    expect(strip).toHaveTextContent('间隔 1 天');

    // Non-HK 5-digit bare 80700 must not fold into HK80700
    const mixed80700: HistoryItem[] = [
      { id: 62, queryId: 'hk-80700', stockCode: 'HK80700', assetType: 'stock', sentimentScore: 70, action: 'buy', createdAt: '2026-05-17T08:00:00Z' },
      { id: 61, queryId: 'bare-80700', stockCode: '80700', assetType: 'stock', sentimentScore: 62, action: 'hold', createdAt: '2026-05-16T08:00:00Z' },
    ];

    rerender(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={{
            ...report,
            meta: { ...report.meta, id: 62, stockCode: 'HK80700', assetType: 'stock', createdAt: '2026-05-17T08:00:00Z' },
          }}
          items={mixed80700}
          deltaItems={mixed80700}
          total={2}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    expect(screen.queryByTestId('stock-history-delta-strip')).not.toBeInTheDocument();

    // 5-digit bare HK 02800 matches HK02800 while 4-digit bare 2330 stays isolated from HK02330, and sub-ms ISO microseconds order deterministically
    const hk2800Micros: HistoryItem[] = [
      { id: 71, queryId: 'hk2800-old', stockCode: 'HK02800', assetType: 'stock', sentimentScore: 40, action: 'watch', createdAt: '2026-05-15T08:00:00.123100+08:00' },
      { id: 73, queryId: 'hk2800-mid', stockCode: '02800', assetType: 'stock', sentimentScore: 62, action: 'hold', createdAt: '2026-05-16T08:00:00.123100+08:00' },
      { id: 72, queryId: 'hk2800-new', stockCode: 'HK02800', assetType: 'stock', sentimentScore: 70, action: 'buy', createdAt: '2026-05-16T08:00:00.123900+08:00' },
    ];

    rerender(
      <UiLanguageProvider>
        <StockHistoryTrendDrawer
          report={{
            ...report,
            meta: { ...report.meta, id: 72, stockCode: 'HK02800', assetType: 'stock', createdAt: '2026-05-16T08:00:00.123900+08:00' },
          }}
          items={hk2800Micros}
          deltaItems={hk2800Micros}
          total={3}
          hasMore={false}
          isLoading={false}
          isLoadingMore={false}
          filters={{ range: 'all', model: 'all', sort: 'desc' }}
          onClose={vi.fn()}
          onRangeChange={vi.fn()}
          onLoadMore={vi.fn()}
          onSelectRecord={vi.fn()}
          onRetry={vi.fn()}
        />
      </UiLanguageProvider>,
    );

    strip = screen.getByTestId('stock-history-delta-strip');
    expect(strip).toHaveTextContent('+8');
    expect(strip).toHaveTextContent('不足 1 天');
  });
});
