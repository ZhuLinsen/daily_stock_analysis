import apiClient from './index';
import { toCamelCase } from './utils';
import type {
  HistoryListResponse,
  HistoryItem,
  HistoryFilters,
  AnalysisReport,
  NewsIntelResponse,
  NewsIntelItem,
  RunDiagnosticSummary,
  StockBarResponse,
  DailyHistoryListResponse,
  DailyHistoryItem,
} from '../types/analysis';
import type { RunFlowSnapshot } from '../types/runFlow';

// ============ API 接口 ============

export interface GetHistoryListParams extends HistoryFilters {
  page?: number;
  limit?: number;
}

export interface GetHistoryListOptions {
  signal?: AbortSignal;
}

export const historyApi = {
  /** One slot per requested code. A failed request is distinct from a missing report. */
  async getLatestBatch(stockCodes: string[], options: GetHistoryListOptions = {}): Promise<(HistoryItem | null)[]> {
    const response = await apiClient.post('/api/v1/history/latest', { stock_codes: stockCodes }, {
      signal: options.signal,
    });
    if (!Array.isArray(response.data) || response.data.length !== stockCodes.length) {
      throw new Error('Incomplete watchlist history response');
    }
    return toCamelCase<(HistoryItem | null)[]>(response.data);
  },


  /**
   * 获取历史分析列表
   * @param params 筛选和分页参数
   */
  getList: async (
    params: GetHistoryListParams = {},
    options: GetHistoryListOptions = {},
  ): Promise<HistoryListResponse> => {
    const { stockCode, reportType, startDate, endDate, page = 1, limit = 20 } = params;

    const queryParams: Record<string, string | number> = { page, limit };
    if (stockCode) queryParams.stock_code = stockCode;
    if (reportType) queryParams.report_type = reportType;
    if (startDate) queryParams.start_date = startDate;
    if (endDate) queryParams.end_date = endDate;

    const response = await apiClient.get<Record<string, unknown>>('/api/v1/history', {
      params: queryParams,
      signal: options.signal,
    });

    const data = toCamelCase<{ total: number; page: number; limit: number; items: HistoryItem[] }>(response.data);
    return {
      total: data.total,
      page: data.page,
      limit: data.limit,
      items: data.items.map(item => toCamelCase<HistoryItem>(item)),
    };
  },

  /**
   * 获取历史报告详情
   * @param recordId 分析历史记录主键 ID（使用 ID 而非 query_id，因为 query_id 在批量分析时可能重复）
   */
  getDetail: async (recordId: number): Promise<AnalysisReport> => {
    const response = await apiClient.get<Record<string, unknown>>(`/api/v1/history/${recordId}`);
    return toCamelCase<AnalysisReport>(response.data);
  },

  /**
   * 获取历史报告关联新闻
   * @param recordId 分析历史记录主键 ID
   * @param limit 返回数量限制
   */
  getNews: async (recordId: number, limit = 20): Promise<NewsIntelResponse> => {
    const response = await apiClient.get<Record<string, unknown>>(`/api/v1/history/${recordId}/news`, {
      params: { limit },
    });

    const data = toCamelCase<NewsIntelResponse>(response.data);
    return {
      total: data.total,
      items: (data.items || []).map(item => toCamelCase<NewsIntelItem>(item)),
    };
  },

  /**
   * 获取历史报告的 Markdown 格式内容
   * @param recordId 分析历史记录主键 ID
   * @returns Markdown 格式的完整报告内容
   */
  getMarkdown: async (recordId: number): Promise<string> => {
    const response = await apiClient.get<{ content: string }>(`/api/v1/history/${recordId}/markdown`);
    return response.data.content;
  },

  /**
   * 生成历史报告分享图片
   * @param recordId 分析历史记录主键 ID
   */
  getShareImage: async (recordId: number): Promise<Blob> => {
    const response = await apiClient.get<Blob>(`/api/v1/history/${recordId}/share-image`, {
      responseType: 'blob',
    });
    return response.data;
  },

  /**
   * 获取历史报告运行诊断摘要
   * @param recordId 分析历史记录主键 ID
   */
  getDiagnostics: async (recordId: number): Promise<RunDiagnosticSummary> => {
    const response = await apiClient.get<Record<string, unknown>>(`/api/v1/history/${recordId}/diagnostics`);
    return toCamelCase<RunDiagnosticSummary>(response.data);
  },

  /**
   * 获取历史报告运行流快照
   * @param recordId 分析历史记录主键 ID
   */
  getRecordFlow: async (recordId: number): Promise<RunFlowSnapshot> => {
    const response = await apiClient.get<Record<string, unknown>>(`/api/v1/history/${recordId}/flow`);
    return toCamelCase<RunFlowSnapshot>(response.data);
  },

  /**
   * 批量删除历史记录
   * @param recordIds 分析历史记录主键 ID 列表
   */
  deleteRecords: async (recordIds: number[]): Promise<{ deleted: number }> => {
    const response = await apiClient.delete<Record<string, unknown>>('/api/v1/history', {
      data: { record_ids: recordIds },
    });

    return toCamelCase<{ deleted: number }>(response.data);
  },

  /**
   * 按股票代码删除所有历史记录
   * @param stockCode 股票代码
   */
  deleteByCode: async (stockCode: string): Promise<{ deleted: number }> => {
    const response = await apiClient.delete<Record<string, unknown>>(`/api/v1/history/by-code/${encodeURIComponent(stockCode)}`);
    return toCamelCase<{ deleted: number }>(response.data);
  },

  /**
   * 获取个股栏列表（不重复个股，不包含大盘复盘）
   */
  getStockBarList: async (params: {
    startDate?: string;
    endDate?: string;
    limit?: number;
  } = {}): Promise<StockBarResponse> => {
    const queryParams: Record<string, string | number> = {};
    if (params.startDate) queryParams.start_date = params.startDate;
    if (params.endDate) queryParams.end_date = params.endDate;
    if (params.limit) queryParams.limit = params.limit;

    const response = await apiClient.get<Record<string, unknown>>('/api/v1/history/stocks', {
      params: queryParams,
    });

    const data = toCamelCase<{ total: number; items: unknown[] }>(response.data);
    return {
      total: data.total,
      items: data.items.map(item => toCamelCase<Record<string, unknown>>(item) as unknown as typeof data.items[0]),
    } as StockBarResponse;
  },

  /**
   * 按日期获取各股当日最新分析（issue #1661 首页历史区日期回看）
   * @param date 北京时间（Asia/Shanghai）的分析生成日期 YYYY-MM-DD；
   *              缺省/空串时不按日期筛选，返回全部历史记录倒序（issue #2789）
   */
  getDaily: async (
    date: string | null | undefined,
    options: { signal?: AbortSignal; language?: string; page?: number; limit?: number } = {},
  ): Promise<DailyHistoryListResponse> => {
    const queryParams: Record<string, string | number> = {
      language: options.language ?? 'zh',
      page: options.page ?? 1,
      limit: options.limit ?? 20,
    };
    if (date) queryParams.date = date;
    const response = await apiClient.get<Record<string, unknown>>('/api/v1/history/daily', {
      params: queryParams,
      signal: options.signal,
    });

    const data = toCamelCase<{ total: number; page: number; limit: number; items: DailyHistoryItem[] }>(response.data);
    return { total: data.total, page: data.page, limit: data.limit, items: data.items.map(item => toCamelCase<DailyHistoryItem>(item)) };
  },
};
