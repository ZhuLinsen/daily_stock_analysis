import type React from 'react';
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { Activity, Check, ChevronDown, Copy, TriangleAlert, Workflow } from 'lucide-react';
import { AnalysisContextSummary } from './AnalysisContextSummary';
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
  'chip',
  'llm',
  'notification',
  'history',
];

const TEXT = {
  zh: {
    eyebrow: '运行诊断',
    title: '运行状态',
    loading: '诊断加载中...',
    unavailable: '运行诊断暂不可用',
    noComponents: '暂无组件诊断',
    issues: '异常',
    gaps: '缺少记录',
    incomplete: '记录不完整',
    chip: { estimated: '本地估算', recovered: '已获取', unavailable: '未获取', later: '初始输入无筹码' },
    missingNews: '（初始输入没有新闻，后续是否补充未记录）',
    input: { available: '已进入分析', missing: '未进入分析', not_supported: '不支持此项', fetch_failed: '获取失败，未进入分析', partial: '部分输入', fallback: '备用数据', stale: '数据过期', estimated: '估算数据', unknown: '未记录输入情况' },
    advanced: '高级字段',
    copy: '复制排障信息',
    copied: '已复制',
    copyFailed: '复制失败',
    scope: '抓取 / LLM / 保存 / 通知链路',
    overall: {
      normal: '正常',
      degraded: '部分降级',
      failed: '失败',
      unknown: '未知',
    },
    component: {
      ok: '正常',
      degraded: '已降级',
      failed: '失败',
      unknown: '未知',
      not_configured: '未配置',
      skipped: '已跳过',
    },
  },
  en: {
    eyebrow: 'RUN DIAGNOSTICS',
    title: 'Run Status',
    loading: 'Loading diagnostics...',
    unavailable: 'Diagnostics unavailable',
    noComponents: 'No component diagnostics',
    issues: 'Issues',
    gaps: 'Missing records',
    incomplete: 'Incomplete records',
    chip: { estimated: 'Local estimate', recovered: 'Retrieved', unavailable: 'Unavailable', later: 'Absent from initial inputs' },
    missingNews: 'The initial input had no news. Later additions were not tracked.',
    input: { available: 'Included', missing: 'Not included', not_supported: 'Unsupported', fetch_failed: 'Fetch failed, not included', partial: 'Partial input', fallback: 'Fallback data', stale: 'Stale data', estimated: 'Estimated data', unknown: 'Input not recorded' },
    advanced: 'Advanced Fields',
    copy: 'Copy diagnostics',
    copied: 'Copied',
    copyFailed: 'Copy failed',
    scope: 'Fetch / LLM / save / notification path',
    overall: {
      normal: 'Normal',
      degraded: 'Degraded',
      failed: 'Failed',
      unknown: 'Unknown',
    },
    component: {
      ok: 'Normal',
      degraded: 'Reduced coverage',
      failed: 'Failed',
      unknown: 'Unknown',
      not_configured: 'Not configured',
      skipped: 'Skipped',
    },
  },
  ko: {
    eyebrow: '실행 진단',
    title: '실행 상태',
    loading: '진단 불러오는 중...',
    unavailable: '실행 진단을 사용할 수 없음',
    noComponents: '컴포넌트 진단 없음',
    issues: '이상',
    gaps: '기록 누락',
    incomplete: '기록 불완전',
    chip: { estimated: '로컬 추정치', recovered: '수집 완료', unavailable: '수집 불가', later: '초기 입력에 없음' },
    missingNews: '초기 입력에 뉴스가 없었으며 이후 추가 여부는 기록되지 않았습니다.',
    input: { available: '분석에 포함', missing: '분석에 미포함', not_supported: '지원 안 됨', fetch_failed: '수집 실패로 미포함', partial: '일부 입력', fallback: '대체 데이터', stale: '오래된 데이터', estimated: '추정 데이터', unknown: '입력 기록 없음' },
    advanced: '고급 필드',
    copy: '진단 정보 복사',
    copied: '복사됨',
    copyFailed: '복사 실패',
    scope: '수집 / LLM / 저장 / 알림 경로',
    overall: {
      normal: '정상',
      degraded: '부분 강등',
      failed: '실패',
      unknown: '알 수 없음',
    },
    component: {
      ok: '정상',
      degraded: '일부 제한',
      failed: '실패',
      unknown: '알 수 없음',
      not_configured: '미설정',
      skipped: '건너뜀',
    },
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

const INPUT_KEYS: Record<string, string> = {
  realtime_quote: 'quote',
  daily_data: 'daily_bars',
  chip: 'chip',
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

  const hasInputs = Boolean(overview?.blocks?.length);
  const visibleSummary = useMemo<RunDiagnosticSummary | null>(() => {
    if (loadedSummary) {
      return loadedSummary;
    }
    if (!hasInputs && !isLoading && !loadFailed) {
      return null;
    }
    return {
      status: 'unknown',
      statusLabel: text.overall.unknown,
      reason: isLoading ? text.loading : text.unavailable,
      components: {},
      copyText: '',
    };
  }, [hasInputs, isLoading, loadFailed, loadedSummary, text]);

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

  const components = getOrderedComponents(visibleSummary.components);
  const represented = new Set(components.map(({ key }) => INPUT_KEYS[key] ?? key));
  const inputIssues = overview?.blocks?.filter(block =>
    !represented.has(block.key) && ['missing', 'fetch_failed'].includes(block.status)).length ?? 0;
  const issues = inputIssues + components.filter(({ status }) => status === 'failed' || status === 'degraded').length;
  const gaps = components.filter(({ status }) => status === 'unknown').length;
  const incomplete = visibleSummary.status === 'normal' && (gaps > 0 || issues > 0);
  const statusStyle = OVERALL_STATUS_STYLE[incomplete ? 'unknown' : visibleSummary.status] || OVERALL_STATUS_STYLE.unknown;
  const statusLabel = incomplete ? text.incomplete : text.overall[visibleSummary.status] || visibleSummary.statusLabel || text.overall.unknown;
  const reason = typeof visibleSummary.reason === 'string' ? visibleSummary.reason.trim() : '';
  const showReason = reason && reason !== statusLabel && reason !== visibleSummary.statusLabel && reason !== text.overall[visibleSummary.status]
    && !components.some(({ message }) => message === reason);
  const hasCopyText = Boolean(visibleSummary.copyText && !isLoading);
  const advancedPayload = {
    initialInputs: hasInputs ? {
      counts: overview?.counts,
      newsResultCount: overview?.metadata?.newsResultCount,
      blocks: overview?.blocks.map(({ key, status, source, warnings, missingReasons }) =>
        ({ key, status, source, warnings, missingReasons })),
    } : undefined,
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
    hasInputs || visibleSummary.traceId
    || visibleSummary.taskId
    || visibleSummary.queryId
    || visibleSummary.stockCode
    || visibleSummary.triggerSource
    || components.some((component) => component.details && Object.keys(component.details).length > 0),
  );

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
        <summary className="flex cursor-pointer list-none items-center justify-between gap-2 px-3 py-3">
          <div className="flex min-w-0 items-center gap-3">
            <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-cyan/10 text-cyan">
              <Activity className="h-4 w-4" aria-hidden="true" />
            </span>
            <span className="min-w-0">
              <span className="sr-only">{text.eyebrow}</span>
              <span className="block text-base font-semibold text-foreground">
                {text.title}
              </span>
              {(issues > 0 || gaps > 0) && (
                <span className="block text-xs text-secondary-text">
                  {[issues && `${text.issues} ${issues}`, gaps && `${text.gaps} ${gaps}`].filter(Boolean).join(' · ')}
                </span>
              )}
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
            <span className="sr-only">
              {text.scope}
            </span>
            <ChevronDown className="h-4 w-4 text-muted-text transition-transform group-open:rotate-180" aria-hidden="true" />
          </span>
        </summary>

        <div className="home-divider space-y-4 border-t px-4 pb-4 pt-3">
          <div className="flex flex-col gap-3 md:flex-row md:items-start md:justify-between">
            {showReason && <p className="min-w-0 text-sm leading-6 text-foreground">{reason}</p>}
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

          <div>
            <div className="divide-y divide-current/10">
              {components.length > 0 ? components.map((component) => {
                const inputKey = INPUT_KEYS[component.key];
                const details = component.details;
                const recorded = details?.analysisInputStatus ?? details?.analysis_input_status;
                const block = overview?.blocks?.find(item => item.key === inputKey);
                const status = block?.status ?? recorded;
                // Agent searches can run after the input snapshot. Keep the run's news
                // diagnosis authoritative, including when it confirms later delivery.
                const missingNews = component.key === 'news' && component.status === 'degraded'
                  && recorded === 'missing' && !(details?.evidenceScope ?? details?.evidence_scope);
                const inputStatus = typeof status === 'string' && Object.hasOwn(text.input, status)
                  ? text.input[status as keyof typeof text.input] : text.input.unknown;
                const componentStyle = COMPONENT_STATUS_STYLE[component.status] || COMPONENT_STATUS_STYLE.unknown;
                const chipSources = component.key === 'chip' ? details?.successfulSources ?? details?.successful_sources : null;
                const chipOutcome = Array.isArray(chipSources) && component.status === 'degraded'
                  ? (chipSources.length ? text.chip.recovered : text.chip.unavailable) : null;
                const estimatedChip = component.key === 'chip' && (status === 'estimated' || recorded === 'estimated');
                const componentLabel = estimatedChip ? text.chip.estimated : chipOutcome ?? (text.component[component.status] || component.status);
                const showInput = inputKey && component.status !== 'skipped'
                  && (status || (component.status !== 'unknown' && !chipOutcome));
                return (
                  <div key={component.key} className="py-3">
                    <div className="flex items-start justify-between gap-3">
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
                          <span className="text-sm font-medium text-foreground">{component.label}</span>
                          {showInput && (
                            <span className="text-xs text-secondary-text">
                              {component.key === 'chip' && status === 'missing' && (component.status === 'ok' || chipOutcome === text.chip.recovered)
                                ? text.chip.later : estimatedChip && status === 'estimated' ? text.input.available : inputStatus}
                            </span>
                          )}
                        </div>
                        <p className="mt-1 break-words text-xs leading-5 text-secondary-text">
                          {!estimatedChip && block?.source && !component.message?.toLowerCase().includes(block.source.toLowerCase()) && `${block.source} · `}
                          {component.message}{missingNews && ` ${text.missingNews}`}
                        </p>
                      </div>
                      <Badge variant={componentStyle.variant} className="shrink-0 gap-1.5 shadow-none">
                        <StatusDot tone={componentStyle.tone} className="h-1.5 w-1.5" />
                        {componentLabel}
                      </Badge>
                    </div>
                  </div>
                );
              }) : hasInputs ? null : (
                <p className="home-subpanel p-3 text-sm text-secondary-text">
                  {text.noComponents}
                </p>
              )}
            </div>
          </div>

          <AnalysisContextSummary overview={overview} represented={represented} language={reportLanguage} />

          {hasAdvancedPayload ? (
            <details className="home-subpanel group/advanced p-3">
              <summary className="flex cursor-pointer list-none items-center justify-between gap-3">
                <span className="text-sm font-medium text-foreground">{text.advanced}</span>
                <ChevronDown className="h-4 w-4 text-muted-text transition-transform group-open/advanced:rotate-180" aria-hidden="true" />
              </summary>
              <pre className="home-trace-pre home-trace-pre-content mt-3 max-h-80 overflow-auto rounded-lg bg-base p-3 text-left font-mono text-xs text-foreground">
                {JSON.stringify(advancedPayload, null, 2)}
              </pre>
            </details>
          ) : null}
        </div>
      </details>
    </Card>
  );
};
