import type React from 'react';
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { Activity, Check, ChevronDown, Copy, TriangleAlert, Workflow } from 'lucide-react';
import { historyApi } from '../../api/history';
import { formatUiText, UI_TEXT } from '../../i18n/uiText';
import type {
  AnalysisContextPackOverview,
  ReportLanguage,
  RunDiagnosticComponent,
  RunDiagnosticComponentStatus,
  RunDiagnosticStatus,
  RunDiagnosticSummary,
} from '../../types/analysis';
import { copyTextToClipboard } from '../../utils/clipboard';
import { normalizeReportLanguage } from '../../utils/reportLanguage';
import { Badge, Button, Card, StatusDot } from '../common';

interface ReportDiagnosticsProps {
  recordId?: number;
  summary?: RunDiagnosticSummary;
  overview?: AnalysisContextPackOverview | null;
  language?: ReportLanguage;
  onOpenRunFlow?: (recordId: number) => void;
}

type BadgeVariant = NonNullable<React.ComponentProps<typeof Badge>['variant']>;
type StatusTone = NonNullable<React.ComponentProps<typeof StatusDot>['tone']>;

const COMPONENT_ORDER = [
  'realtime_quote',
  'daily_data',
  'news',
  'llm',
  'notification',
  'history',
];

const DATA_LINK_ROWS = [
  { key: 'realtime_quote', blockKey: 'quote' },
  { key: 'daily_data', blockKey: 'daily_bars' },
  { key: 'news', blockKey: 'news' },
] as const;

const SERVICE_KEYS = ['llm', 'history', 'notification'] as const;

const TEXT = {
  zh: {
    eyebrow: '运行诊断',
    title: '运行状态',
    loading: '诊断加载中...',
    unavailable: '运行诊断暂不可用',
    noComponents: '暂无组件诊断',
    dataLinks: '数据与新闻',
    services: '生成与通知',
    fetchResult: '抓取结果',
    analysisUsage: '本次分析是否使用',
    traceDetails: 'Trace 与排障信息',
    advanced: '高级字段',
    copy: '复制排障信息',
    copied: '已复制',
    copyFailed: '复制失败',
    scope: '抓取 / LLM / 保存 / 通知链路',
    trace: 'Trace',
    task: 'Task',
    query: 'Query',
    trigger: '触发来源',
    overall: {
      normal: '正常',
      degraded: '部分降级',
      failed: '失败',
      unknown: '未知',
    },
    component: {
      ok: '正常',
      degraded: '最近失败后已降级',
      failed: '失败',
      unknown: '未知',
      not_configured: '未配置',
      skipped: '已跳过',
    },
    counts: {
      abnormal: '异常',
      missing: '缺记录',
    },
    fetchStatus: {
      ok: '成功',
      degraded: '降级',
      failed: '失败',
    },
    usage: {
      available: '已进入分析',
      missing: '未进入分析',
      partial: '部分进入分析',
      fallback: '使用降级数据',
      stale: '使用过期数据',
      estimated: '使用估算数据',
      fetchFailed: '抓取失败',
      notSupported: '不支持',
      unrecorded: '未记录',
    },
    newsCount: '检索到 {count} 条',
  },
  en: {
    eyebrow: 'RUN DIAGNOSTICS',
    title: 'Run Status',
    loading: 'Loading diagnostics...',
    unavailable: 'Diagnostics unavailable',
    noComponents: 'No component diagnostics',
    dataLinks: 'Data & News',
    services: 'LLM, Save & Notification',
    fetchResult: 'Fetch Result',
    analysisUsage: 'Used in Analysis',
    traceDetails: 'Trace & diagnostics',
    advanced: 'Advanced Fields',
    copy: 'Copy diagnostics',
    copied: 'Copied',
    copyFailed: 'Copy failed',
    scope: 'Fetch / LLM / save / notification path',
    trace: 'Trace',
    task: 'Task',
    query: 'Query',
    trigger: 'Trigger',
    overall: {
      normal: 'Normal',
      degraded: 'Degraded',
      failed: 'Failed',
      unknown: 'Unknown',
    },
    component: {
      ok: 'Normal',
      degraded: 'Recent failure',
      failed: 'Failed',
      unknown: 'Unknown',
      not_configured: 'Not configured',
      skipped: 'Skipped',
    },
    counts: {
      abnormal: 'Issues',
      missing: 'Missing records',
    },
    fetchStatus: {
      ok: 'Succeeded',
      degraded: 'Degraded',
      failed: 'Failed',
    },
    usage: {
      available: 'Used',
      missing: 'Not used',
      partial: 'Partially used',
      fallback: 'Fallback data used',
      stale: 'Stale data used',
      estimated: 'Estimated data used',
      fetchFailed: 'Fetch failed',
      notSupported: 'Not supported',
      unrecorded: 'Not recorded',
    },
    newsCount: '{count} results',
  },
  ko: {
    eyebrow: '실행 진단',
    title: '실행 상태',
    loading: '진단 불러오는 중...',
    unavailable: '실행 진단을 사용할 수 없음',
    noComponents: '컴포넌트 진단 없음',
    dataLinks: '데이터 및 뉴스',
    services: 'LLM · 저장 · 알림',
    fetchResult: '수집 결과',
    analysisUsage: '이번 분석 사용 여부',
    traceDetails: 'Trace 및 진단 정보',
    advanced: '고급 필드',
    copy: '진단 정보 복사',
    copied: '복사됨',
    copyFailed: '복사 실패',
    scope: '수집 / LLM / 저장 / 알림 경로',
    trace: 'Trace',
    task: 'Task',
    query: 'Query',
    trigger: '트리거',
    overall: {
      normal: '정상',
      degraded: '부분 강등',
      failed: '실패',
      unknown: '알 수 없음',
    },
    component: {
      ok: '정상',
      degraded: '최근 실패 후 강등',
      failed: '실패',
      unknown: '알 수 없음',
      not_configured: '미설정',
      skipped: '건너뜀',
    },
    counts: {
      abnormal: '이상',
      missing: '기록 누락',
    },
    fetchStatus: {
      ok: '성공',
      degraded: '강등',
      failed: '실패',
    },
    usage: {
      available: '분석에 포함됨',
      missing: '분석에 미포함',
      partial: '부분 포함됨',
      fallback: '대체 데이터 사용',
      stale: '만료 데이터 사용',
      estimated: '추정 데이터 사용',
      fetchFailed: '수집 실패',
      notSupported: '미지원',
      unrecorded: '기록 없음',
    },
    newsCount: '{count}건 검색됨',
  },
} as const;

const OVERALL_STATUS_STYLE: Record<RunDiagnosticStatus, { variant: BadgeVariant; tone: StatusTone }> = {
  normal: { variant: 'success', tone: 'success' },
  degraded: { variant: 'warning', tone: 'warning' },
  failed: { variant: 'danger', tone: 'danger' },
  unknown: { variant: 'default', tone: 'neutral' },
};

const COMPONENT_STATUS_STYLE: Record<RunDiagnosticComponentStatus, { variant: BadgeVariant; tone: StatusTone }> = {
  ok: { variant: 'success', tone: 'success' },
  degraded: { variant: 'warning', tone: 'warning' },
  failed: { variant: 'danger', tone: 'danger' },
  unknown: { variant: 'default', tone: 'neutral' },
  not_configured: { variant: 'default', tone: 'neutral' },
  skipped: { variant: 'default', tone: 'neutral' },
};

const compactId = (value?: string): string | null => {
  const text = (value || '').trim();
  if (!text) return null;
  if (text.length <= 28) return text;
  return `${text.slice(0, 10)}...${text.slice(-8)}`;
};

const getOrderedComponents = (
  components?: Record<string, RunDiagnosticComponent>,
): RunDiagnosticComponent[] => {
  const items = Object.values(components || {});
  const ordered = COMPONENT_ORDER
    .map((key) => items.find((component) => component.key === key))
    .filter((component): component is RunDiagnosticComponent => Boolean(component));
  const remaining = items.filter((component) => !COMPONENT_ORDER.includes(component.key));
  return [...ordered, ...remaining];
};

const getUsageStyle = (
  status: string | undefined,
  text: (typeof TEXT)[ReportLanguage],
): { label: string; variant: BadgeVariant; tone: StatusTone } => {
  switch (status) {
    case 'available':
      return { label: text.usage.available, variant: 'success', tone: 'success' };
    case 'missing':
      return { label: text.usage.missing, variant: 'warning', tone: 'warning' };
    case 'partial':
      return { label: text.usage.partial, variant: 'warning', tone: 'warning' };
    case 'fallback':
      return { label: text.usage.fallback, variant: 'warning', tone: 'warning' };
    case 'stale':
      return { label: text.usage.stale, variant: 'warning', tone: 'warning' };
    case 'estimated':
      return { label: text.usage.estimated, variant: 'info', tone: 'info' };
    case 'fetch_failed':
      return { label: text.usage.fetchFailed, variant: 'danger', tone: 'danger' };
    case 'not_supported':
      return { label: text.usage.notSupported, variant: 'default', tone: 'neutral' };
    default:
      return { label: text.usage.unrecorded, variant: 'default', tone: 'neutral' };
  }
};

const getFetchResult = (
  component: RunDiagnosticComponent,
  text: (typeof TEXT)[ReportLanguage],
): string => {
  const details = (component.details || {}) as Record<string, unknown>;
  if (component.key === 'news') {
    const recordCount = details.recordCount ?? details.record_count;
    if (typeof recordCount === 'number' && recordCount > 0) {
      return formatUiText(text.newsCount, { count: recordCount });
    }
  }
  if (component.key === 'daily_data' || component.key === 'realtime_quote') {
    const providerRunStatus = details.providerRunStatus ?? details.provider_run_status;
    if (typeof providerRunStatus === 'string' && providerRunStatus.trim()) {
      const providerRunMessage = details.providerRunMessage ?? details.provider_run_message;
      if (typeof providerRunMessage === 'string' && providerRunMessage.trim()) {
        return providerRunMessage;
      }
      const provider = details.provider;
      const statusLabel = (text.fetchStatus as Record<string, string>)[providerRunStatus]
        ?? providerRunStatus;
      return typeof provider === 'string' && provider.trim()
        ? `${component.label} ${provider.trim()} ${statusLabel}`
        : `${component.label}${statusLabel}`;
    }
  }
  return component.message;
};

/**
 * Collapsed report diagnostics for self-hosted troubleshooting.
 */
export const ReportDiagnostics: React.FC<ReportDiagnosticsProps> = ({
  recordId,
  summary,
  overview,
  language = 'zh',
  onOpenRunFlow,
}) => {
  const reportLanguage = normalizeReportLanguage(language);
  const text = TEXT[reportLanguage];
  const runFlowText = UI_TEXT[reportLanguage === 'ko' ? 'en' : reportLanguage];
  const [fetchState, setFetchState] = useState<{
    recordId?: number;
    summary: RunDiagnosticSummary | null;
    failed: boolean;
  }>({
    summary: null,
    failed: false,
  });
  const [copyState, setCopyState] = useState<{ key: string; status: 'idle' | 'copied' | 'failed' }>({
    key: '',
    status: 'idle',
  });
  const resetCopiedTimerRef = useRef<number | null>(null);
  const mountedRef = useRef(true);
  const copyTokenRef = useRef(0);

  useEffect(() => {
    if (summary || !recordId) {
      return undefined;
    }

    let active = true;
    void historyApi.getDiagnostics(recordId)
      .then((result) => {
        if (active) {
          setFetchState({
            recordId,
            summary: result,
            failed: false,
          });
        }
      })
      .catch(() => {
        if (active) {
          setFetchState({
            recordId,
            summary: null,
            failed: true,
          });
        }
      });

    return () => {
      active = false;
    };
  }, [recordId, summary]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      copyTokenRef.current += 1;
      if (resetCopiedTimerRef.current !== null) {
        window.clearTimeout(resetCopiedTimerRef.current);
        resetCopiedTimerRef.current = null;
      }
    };
  }, []);

  const fetchedForRecord = recordId !== undefined && fetchState.recordId === recordId
    ? fetchState
    : null;
  const loadedSummary = summary ?? fetchedForRecord?.summary ?? null;
  const loadFailed = !summary && Boolean(fetchedForRecord?.failed);
  const isLoading = Boolean(recordId && !summary && !fetchedForRecord);

  const visibleSummary = useMemo<RunDiagnosticSummary | null>(() => {
    if (loadedSummary) {
      return loadedSummary;
    }
    if (!recordId && !summary) {
      return null;
    }
    if (!isLoading && !loadFailed) {
      return null;
    }
    return {
      status: 'unknown',
      statusLabel: text.overall.unknown,
      reason: loadFailed ? text.unavailable : text.loading,
      components: {},
      copyText: '',
    };
  }, [isLoading, loadFailed, loadedSummary, recordId, summary, text]);

  const copyIdentity = `${recordId ?? ''}\u0000${visibleSummary?.copyText ?? ''}`;
  const [prevCopyIdentity, setPrevCopyIdentity] = useState(copyIdentity);
  if (prevCopyIdentity !== copyIdentity) {
    setPrevCopyIdentity(copyIdentity);
    setCopyState({ key: copyIdentity, status: 'idle' });
  }

  // Invalidate prior-content copy attempts synchronously on commit so a delayed
  // passive effect cannot cancel a click fired right after diagnostics load.
  useLayoutEffect(() => {
    copyTokenRef.current += 1;
    if (resetCopiedTimerRef.current !== null) {
      window.clearTimeout(resetCopiedTimerRef.current);
      resetCopiedTimerRef.current = null;
    }
  }, [copyIdentity]);

  if (!visibleSummary) {
    return null;
  }

  const statusStyle = OVERALL_STATUS_STYLE[visibleSummary.status] || OVERALL_STATUS_STYLE.unknown;
  const statusLabel = text.overall[visibleSummary.status] || visibleSummary.statusLabel;
  const components = getOrderedComponents(visibleSummary.components);
  const componentByKey = new Map(components.map((component) => [component.key, component]));
  const dataLinkComponents = DATA_LINK_ROWS
    .map((row) => ({ row, component: componentByKey.get(row.key) }))
    .filter((item): item is { row: (typeof DATA_LINK_ROWS)[number]; component: RunDiagnosticComponent } => Boolean(item.component));
  const serviceComponents = [
    ...SERVICE_KEYS
      .map((key) => componentByKey.get(key))
      .filter((component): component is RunDiagnosticComponent => Boolean(component)),
    ...components.filter(
      (component) => !DATA_LINK_ROWS.some((row) => row.key === component.key)
        && !SERVICE_KEYS.includes(component.key as (typeof SERVICE_KEYS)[number]),
    ),
  ];
  const abnormalCount = components.filter(
    (component) => component.status === 'failed' || component.status === 'degraded',
  ).length;
  const missingRecordCount = components.filter((component) => component.status === 'unknown').length;
  const overviewBlocks = overview?.blocks || [];
  const getAnalysisUsage = (component: RunDiagnosticComponent, blockKey: string) => {
    const details = (component.details || {}) as Record<string, unknown>;
    const rawUsed = details.analysisInputUsed ?? details.analysis_input_used;
    const block = overviewBlocks.find((item) => item.key === blockKey);
    const detailsStatus = details.analysisInputStatus ?? details.analysis_input_status;
    const status = block?.status || (typeof detailsStatus === 'string' ? detailsStatus : undefined);
    if (typeof rawUsed === 'boolean') {
      if (!rawUsed) {
        return { label: text.usage.missing, variant: 'warning' as BadgeVariant, tone: 'warning' as StatusTone };
      }
      if (status && status !== 'missing') {
        return getUsageStyle(status, text);
      }
      return { label: text.usage.available, variant: 'success' as BadgeVariant, tone: 'success' as StatusTone };
    }
    return getUsageStyle(status, text);
  };

  const traceId = compactId(visibleSummary.traceId);
  const taskId = compactId(visibleSummary.taskId);
  const queryId = compactId(visibleSummary.queryId);
  const hasCopyText = Boolean(visibleSummary.copyText && !isLoading);
  const advancedPayload = {
    traceId: visibleSummary.traceId,
    taskId: visibleSummary.taskId,
    queryId: visibleSummary.queryId,
    stockCode: visibleSummary.stockCode,
    triggerSource: visibleSummary.triggerSource,
    components: components.reduce<Record<string, Record<string, unknown>>>((payload, component) => {
      payload[component.key] = {
        status: component.status,
        message: component.message,
        details: component.details || {},
      };
      return payload;
    }, {}),
  };
  const hasAdvancedPayload = Boolean(
    visibleSummary.traceId
    || visibleSummary.taskId
    || visibleSummary.queryId
    || visibleSummary.stockCode
    || visibleSummary.triggerSource
    || components.some((component) => component.details && Object.keys(component.details).length > 0),
  );
  const hasTraceContent = Boolean(
    traceId
    || taskId
    || queryId
    || visibleSummary.triggerSource
    || hasAdvancedPayload,
  );
  const reasonText = visibleSummary.reason?.trim();
  const showReason = Boolean(reasonText) && reasonText !== statusLabel;

  const copyDiagnostics = async () => {
    if (!hasCopyText) {
      return;
    }

    const token = ++copyTokenRef.current;
    const targetIdentity = copyIdentity;
    const ok = await copyTextToClipboard(visibleSummary.copyText, {
      shouldFallback: () => mountedRef.current && copyTokenRef.current === token,
    });
    if (!mountedRef.current || copyTokenRef.current !== token) {
      return;
    }
    setCopyState({ key: targetIdentity, status: ok ? 'copied' : 'failed' });
    if (!ok) {
      console.error('Copy diagnostics failed: clipboard unavailable');
    }
    if (resetCopiedTimerRef.current !== null) {
      window.clearTimeout(resetCopiedTimerRef.current);
    }
    resetCopiedTimerRef.current = window.setTimeout(() => {
      resetCopiedTimerRef.current = null;
      if (!mountedRef.current || copyTokenRef.current !== token) {
        return;
      }
      setCopyState({ key: targetIdentity, status: 'idle' });
    }, 2000);
  };
  const copyStatus = copyState.key === copyIdentity ? copyState.status : 'idle';
  const copyButtonLabel =
    copyStatus === 'copied'
      ? text.copied
      : copyStatus === 'failed'
        ? text.copyFailed
        : text.copy;

  return (
    <Card variant="bordered" padding="none" className="home-panel-card text-left">
      <details data-testid="run-diagnostics" className="group">
        <summary className="flex cursor-pointer list-none items-center justify-between gap-3 px-4 py-3">
          <div className="flex min-w-0 items-center gap-3">
            <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-cyan/10 text-cyan">
              <Activity className="h-4 w-4" aria-hidden="true" />
            </span>
            <span className="min-w-0">
              <span className="label-uppercase">{text.eyebrow}</span>
              <span className="mt-0.5 block truncate text-base font-semibold text-foreground">
                {text.title}
              </span>
            </span>
          </div>
          <span className="flex shrink-0 items-center gap-2">
            {isLoading ? (
              <span className="home-spinner h-3.5 w-3.5 animate-spin border-2" aria-hidden="true" />
            ) : null}
            <Badge variant={statusStyle.variant} className="gap-1.5 shadow-none">
              <StatusDot tone={statusStyle.tone} className="h-1.5 w-1.5" />
              {statusLabel}
            </Badge>
            <span
              className={`home-accent-chip whitespace-nowrap px-2 py-0.5 text-xs ${
                abnormalCount > 0 ? 'text-danger' : 'text-muted-text'
              }`}
              data-testid="run-diagnostics-abnormal-count"
            >
              {text.counts.abnormal} {abnormalCount}
            </span>
            <span
              className={`home-accent-chip whitespace-nowrap px-2 py-0.5 text-xs ${
                missingRecordCount > 0 ? 'text-warning' : 'text-muted-text'
              }`}
              data-testid="run-diagnostics-missing-count"
            >
              {text.counts.missing} {missingRecordCount}
            </span>
            <span className="hidden home-accent-chip px-2 py-0.5 text-xs text-muted-text xl:inline-flex">
              {text.scope}
            </span>
            <ChevronDown className="h-4 w-4 text-muted-text transition-transform group-open:rotate-180" aria-hidden="true" />
          </span>
        </summary>

        <div className="home-divider space-y-4 border-t px-4 pb-4 pt-3">
          <div className="flex flex-col gap-3 md:flex-row md:items-start md:justify-between">
            <div className="min-w-0 space-y-2">
              {showReason ? (
                <p className="text-sm leading-6 text-foreground">
                  {visibleSummary.reason}
                </p>
              ) : null}
            </div>
            <div className="flex shrink-0 flex-wrap items-center gap-2">
              {recordId !== undefined && onOpenRunFlow ? (
                <Button
                  variant="ghost"
                  size="xsm"
                  onClick={() => onOpenRunFlow(recordId)}
                  aria-label={formatUiText(runFlowText['runFlow.openHistoryAria'], { recordId })}
                >
                  <Workflow className="h-3.5 w-3.5" aria-hidden="true" />
                  {runFlowText['runFlow.open']}
                </Button>
              ) : null}
              <Button
                variant="ghost"
                size="xsm"
                disabled={!hasCopyText}
                onClick={() => void copyDiagnostics()}
                aria-label={copyButtonLabel}
                className={`shrink-0 ${copyStatus === 'failed' ? 'text-danger' : ''}`}
              >
                {copyStatus === 'copied' ? (
                  <Check className="h-3.5 w-3.5" aria-hidden="true" />
                ) : copyStatus === 'failed' ? (
                  <TriangleAlert className="h-3.5 w-3.5" aria-hidden="true" />
                ) : (
                  <Copy className="h-3.5 w-3.5" aria-hidden="true" />
                )}
                {copyButtonLabel}
              </Button>
            </div>
          </div>

          {components.length > 0 ? (
            <div className="space-y-3">
              {dataLinkComponents.length > 0 ? (
                <div>
                  <span className="label-uppercase">{text.dataLinks}</span>
                  <div className="mt-2 space-y-2">
                    {dataLinkComponents.map(({ row, component }) => {
                      const componentStyle = COMPONENT_STATUS_STYLE[component.status] || COMPONENT_STATUS_STYLE.unknown;
                      const componentLabel = text.component[component.status] || component.status;
                      const usage = getAnalysisUsage(component, row.blockKey);
                      return (
                        <div
                          key={component.key}
                          className="home-subpanel p-3"
                          data-testid={`run-diagnostic-row-${component.key}`}
                        >
                          <div className="grid grid-cols-1 gap-2 md:grid-cols-[minmax(120px,0.8fr)_minmax(0,1.5fr)_minmax(0,1fr)] md:items-start md:gap-3">
                            <div className="flex items-center justify-between gap-2 md:justify-start">
                              <p className="text-sm font-medium text-foreground">
                                {component.label}
                              </p>
                              <Badge variant={componentStyle.variant} className="shrink-0 gap-1.5 shadow-none">
                                <StatusDot tone={componentStyle.tone} className="h-1.5 w-1.5" />
                                {componentLabel}
                              </Badge>
                            </div>
                            <div className="min-w-0">
                              <span className="label-uppercase block">{text.fetchResult}</span>
                              <p
                                className="mt-0.5 text-xs leading-5 text-secondary-text"
                                data-testid={`run-diagnostic-fetch-${component.key}`}
                              >
                                {getFetchResult(component, text)}
                              </p>
                            </div>
                            <div className="min-w-0">
                              <span className="label-uppercase block">{text.analysisUsage}</span>
                              <div className="mt-1" data-testid={`run-diagnostic-usage-${component.key}`}>
                                <Badge variant={usage.variant} className="gap-1.5 shadow-none">
                                  <StatusDot tone={usage.tone} className="h-1.5 w-1.5" />
                                  {usage.label}
                                </Badge>
                              </div>
                            </div>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </div>
              ) : null}

              {serviceComponents.length > 0 ? (
                <div>
                  <span className="label-uppercase">{text.services}</span>
                  <div className="mt-2 grid grid-cols-1 gap-2 md:grid-cols-2">
                    {serviceComponents.map((component) => {
                      const componentStyle = COMPONENT_STATUS_STYLE[component.status] || COMPONENT_STATUS_STYLE.unknown;
                      const componentLabel = text.component[component.status] || component.status;
                      return (
                        <div
                          key={component.key}
                          className="home-subpanel p-3"
                          data-testid={`run-diagnostic-row-${component.key}`}
                        >
                          <div className="flex items-start justify-between gap-3">
                            <div className="min-w-0">
                              <p className="text-sm font-medium text-foreground">
                                {component.label}
                              </p>
                              <p className="mt-1 text-xs leading-5 text-secondary-text">
                                {component.message}
                              </p>
                            </div>
                            <Badge variant={componentStyle.variant} className="shrink-0 gap-1.5 shadow-none">
                              <StatusDot tone={componentStyle.tone} className="h-1.5 w-1.5" />
                              {componentLabel}
                            </Badge>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </div>
              ) : null}
            </div>
          ) : (
            <p className="home-subpanel p-3 text-sm text-secondary-text">
              {text.noComponents}
            </p>
          )}

          {hasTraceContent ? (
            <details className="home-subpanel group/trace p-3" data-testid="run-diagnostics-trace">
              <summary className="flex cursor-pointer list-none items-center justify-between gap-3">
                <span className="text-sm font-medium text-foreground">{text.traceDetails}</span>
                <ChevronDown className="h-4 w-4 text-muted-text transition-transform group-open/trace:rotate-180" aria-hidden="true" />
              </summary>
              <div className="mt-3 space-y-3">
                {traceId || taskId || queryId || visibleSummary.triggerSource ? (
                  <div className="flex flex-wrap items-center gap-2 text-xs text-muted-text">
                    {traceId ? (
                      <span className="home-accent-chip px-2 py-0.5 font-mono">
                        {text.trace}: {traceId}
                      </span>
                    ) : null}
                    {taskId ? (
                      <span className="home-accent-chip px-2 py-0.5 font-mono">
                        {text.task}: {taskId}
                      </span>
                    ) : null}
                    {queryId ? (
                      <span className="home-accent-chip px-2 py-0.5 font-mono">
                        {text.query}: {queryId}
                      </span>
                    ) : null}
                    {visibleSummary.triggerSource ? (
                      <span className="home-accent-chip px-2 py-0.5">
                        {text.trigger}: {visibleSummary.triggerSource}
                      </span>
                    ) : null}
                  </div>
                ) : null}
                {hasAdvancedPayload ? (
                  <details className="group/advanced">
                    <summary className="flex cursor-pointer list-none items-center justify-between gap-3">
                      <span className="text-xs font-medium text-foreground">{text.advanced}</span>
                      <ChevronDown className="h-4 w-4 text-muted-text transition-transform group-open/advanced:rotate-180" aria-hidden="true" />
                    </summary>
                    <pre className="home-trace-pre home-trace-pre-content mt-3 max-h-80 overflow-auto rounded-lg bg-base p-3 text-left font-mono text-xs text-foreground">
                      {JSON.stringify(advancedPayload, null, 2)}
                    </pre>
                  </details>
                ) : null}
              </div>
            </details>
          ) : null}
        </div>
      </details>
    </Card>
  );
};
