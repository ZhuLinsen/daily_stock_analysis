import type React from 'react';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { BarChart3, Clipboard, FileText, Gauge, Layers, ShieldAlert, TrendingUp, TriangleAlert, WalletCards, Workflow } from 'lucide-react';
import { historyApi } from '../../api/history';
import { formatUiText, UI_TEXT } from '../../i18n/uiText';
import type {
  AnalysisReport,
  MarketReviewPayload,
  MarketReviewPayloadSection,
  ReportLanguage,
} from '../../types/analysis';
import { copyTextToClipboard } from '../../utils/clipboard';
import { markdownToPlainText } from '../../utils/markdown';
import { getReportText, normalizeReportLanguage } from '../../utils/reportLanguage';
import { Card } from '../common';
import { Tooltip } from '../common/Tooltip';
import { ReportMarkdownBody } from './ReportMarkdownBody';
import { ShareImageButton } from './ShareImageButton';

interface MarketReviewReportViewProps {
  report?: AnalysisReport;
  recordId?: number;
  content?: string;
  payload?: MarketReviewPayload | null;
  reportLanguage?: ReportLanguage;
  className?: string;
  onOpenRunFlow?: (recordId: number) => void;
}

type CopyType = 'markdown' | 'text';
type CopyStatus = 'copied' | 'failed';
type CopyFeedback = {
  type: CopyType;
  status: CopyStatus;
  contentKey: string;
};
type LoadedMarkdown = {
  recordId: number;
  content: string;
};
type LoadError = {
  recordId: number;
  message: string;
};
type MarketReviewSection = {
  id: string;
  title: string;
  content: string;
  icon: typeof FileText;
};
type StructuredMarketData = {
  id: string;
  title?: string;
  breadth?: MarketReviewPayload['breadth'];
  indices: NonNullable<MarketReviewPayload['indices']>;
  sectors?: MarketReviewPayload['sectors'];
  concepts?: MarketReviewPayload['concepts'];
  summary?: MarketReviewPayload['summary'];
  styleRotation?: MarketReviewPayload['styleRotation'];
  catalysts?: MarketReviewPayload['catalysts'];
  nextDayPlan?: MarketReviewPayload['nextDayPlan'];
  crossMarketNote?: MarketReviewPayload['crossMarketNote'];
};

const isMarketReviewPayload = (value: unknown): value is MarketReviewPayload =>
  Boolean(value && typeof value === 'object');

const TOP_HEADING_PATTERN = /^\s*#\s+(.+?)\s*(?:\n+|$)/;
const SECTION_HEADING_PATTERN = /^(#{2,3})\s+(.+?)\s*$/gm;

const normalizeHeading = (value: string): string =>
  value.trim().replace(/\s+/g, ' ').toLowerCase();

const stripTopHeading = (markdown: string, title?: string): string => {
  const match = markdown.match(TOP_HEADING_PATTERN);
  if (!match) {
    return markdown.trim();
  }

  const heading = normalizeHeading(match[1]);
  const reportTitle = normalizeHeading(title || '');
  const genericTitles = new Set([
    'market review',
    '大盘复盘',
    '大盘复盘详情',
    'a股市场复盘',
    'a 股市场复盘',
  ]);

  if (heading === reportTitle || genericTitles.has(heading)) {
    return markdown.slice(match[0].length).trim();
  }

  return markdown.trim();
};

const getSectionIcon = (title: string): typeof FileText => {
  const normalized = normalizeHeading(title);
  if (/指数|index|overview|大盘/.test(normalized)) {
    return BarChart3;
  }
  if (/情绪|赚钱|sentiment|breadth|temperature/.test(normalized)) {
    return Gauge;
  }
  if (/行业|板块|主题|轮动|sector|theme|rotation/.test(normalized)) {
    return TrendingUp;
  }
  if (/资金|成交|量能|flow|turnover|volume|capital/.test(normalized)) {
    return WalletCards;
  }
  if (/风险|机会|观察|risk|watch|next/.test(normalized)) {
    return ShieldAlert;
  }
  return FileText;
};

const splitMarketReviewSections = (
  markdown: string,
  fallbackTitles: { fullReview: string; overview: string } = {
    fullReview: MARKET_REVIEW_TEXT.zh.fullReview,
    overview: MARKET_REVIEW_TEXT.zh.overview,
  },
): MarketReviewSection[] => {
  const matches = Array.from(markdown.matchAll(SECTION_HEADING_PATTERN));
  if (matches.length === 0) {
    return [{
      id: 'full-review',
      title: fallbackTitles.fullReview,
      content: markdown,
      icon: FileText,
    }];
  }

  const intro = markdown.slice(0, matches[0].index).trim();
  const sections: MarketReviewSection[] = intro
    ? [{
        id: 'overview',
        title: fallbackTitles.overview,
        content: intro,
        icon: FileText,
      }]
    : [];

  matches.forEach((match, index) => {
    const start = (match.index ?? 0) + match[0].length;
    const end = index + 1 < matches.length ? matches[index + 1].index ?? markdown.length : markdown.length;
    const title = match[2].trim();
    const content = markdown.slice(start, end).trim();
    if (!content) {
      return;
    }
    sections.push({
      id: `${index}-${normalizeHeading(title).replace(/[^a-z0-9\u4e00-\u9fa5]+/g, '-').replace(/^-|-$/g, '') || 'section'}`,
      title,
      content,
      icon: getSectionIcon(title),
    });
  });

  return sections;
};

const getPayloadSections = (payload?: MarketReviewPayload | null): MarketReviewSection[] => {
  if (!payload) {
    return [];
  }

  if (payload.markets) {
    return Object.entries(payload.markets).flatMap(([region, marketPayload]) => {
      const marketTitle = marketPayload.title || region.toUpperCase();
      return getPayloadSections(marketPayload).map((section) => ({
        ...section,
        id: `${region}-${section.id}`,
        title: `${marketTitle} / ${section.title}`,
      }));
    });
  }

  const payloadTitle = normalizeHeading(payload.title || '');
  return (payload.sections || [])
    .filter((section: MarketReviewPayloadSection) => section.markdown?.trim())
    .filter((section: MarketReviewPayloadSection) => normalizeHeading(section.title || '') !== payloadTitle)
    .map((section, index) => ({
      id: `${section.key || index}-${normalizeHeading(section.title).replace(/[^a-z0-9\u4e00-\u9fa5]+/g, '-') || 'section'}`,
      title: section.title || 'Review',
      content: stripInvalidSavedRankingTables(section.markdown, payload.concepts),
      icon: getSectionIcon(section.title || ''),
    }))
    .filter((section) => section.content.trim());
};

const hasRankingRows = (rankings?: MarketReviewPayload['sectors']): boolean =>
  Boolean(rankings?.top?.length || rankings?.bottom?.length);

// Keep in sync with the board-name exclusions in data_provider/board_rankings.py.
const broadBoardKeywords = [
  '融资融券', '深股通', '沪股通', '创业板', '昨日', '机构重仓', '富时罗素', 'MSCI',
  '标普', '上证', '深证', '中证', 'HS300', '证金', 'QFII', '基金', '转融券', '预增',
  '预盈', '亏损', '低价', '小盘股', '中盘股', '百元股', '破发', '破增发', '趋势股',
  '广东板块', '江苏板块', '浙江板块', '上海板块', '深圳特区', '央国企', '国企改革',
  '专精特新', '其他', 'Ⅱ', 'Ⅲ',
];

const filterConceptRankings = (concepts?: MarketReviewPayload['concepts']): MarketReviewPayload['concepts'] => {
  if (!concepts) {
    return undefined;
  }
  const filterSide = (rows: typeof concepts.top, direction: number) =>
    (Array.isArray(rows) ? rows : []).filter((row) => {
      const name = row?.name;
      const change = coerceFiniteNumber(row?.changePct);
      return typeof name === 'string' && Boolean(name.trim())
        && !broadBoardKeywords.some((keyword) => name.includes(keyword))
        && change !== null && direction * change > 0;
    });
  return { top: filterSide(concepts.top, 1), bottom: filterSide(concepts.bottom, -1) };
};

const stripInvalidSavedRankingTables = (markdown: string, concepts: MarketReviewPayload['concepts']): string => {
  const filtered = filterConceptRankings(concepts);
  const hasInvalidRows = (['top', 'bottom'] as const).some((side) =>
    Array.isArray(concepts?.[side]) && concepts[side].length !== filtered?.[side]?.length);
  if (!hasInvalidRows) {
    return markdown;
  }

  const conceptHeading = '(?:概念板块领[涨跌]|领[涨跌](?:概念|题材)|(?:Leading|Lagging) (?:Concept|Theme))';
  const hasThemes = hasRankingRows(filtered);
  const headings = hasThemes
    ? `${conceptHeading}|领[涨跌]板块|行业板块领[涨跌]|(?:Leading|Lagging) (?:Industry )?Sectors`
    : conceptHeading;
  const labels = hasThemes
    ? '概念板块|概念|题材|Concept|Theme|行业板块|板块|Sector'
    : '概念板块|概念|题材|Concept|Theme';
  const headingSuffix = String.raw`[^\r\n]*\r?\n(?:[ \t]*\r?\n)*`;
  const tableHeader = String.raw`\|[ \t]*(?:排名|Rank)[ \t]*\|[ \t]*`;
  const rankingTable = new RegExp(
    String.raw`^(?:(?:####[ \t]+(?:${headings})${headingSuffix})?${tableHeader}(?:${labels})`
    + String.raw`|####[ \t]+${conceptHeading}${headingSuffix}${tableHeader}Sector)`
    + String.raw`[ \t]*\|[ \t]*(?:涨跌幅|Change)[ \t]*\|[ \t]*\r?\n`
    + String.raw`\|[ \t:|\-]+\|[ \t]*(?:\r?\n|$)(?:\|[^\r\n]+(?:\r?\n|$))*`,
    'gim',
  );
  return markdown.replace(rankingTable, '');
};

/** Issue #1584: optional enhanced structured fields (summary/rotation/catalysts/plan). */
const hasEnhancedInsightData = (payload?: MarketReviewPayload | null): boolean =>
  Boolean(
    payload?.summary
    || payload?.styleRotation
    || payload?.catalysts?.length
    || payload?.nextDayPlan
    || payload?.crossMarketNote,
  );

const hasStructuredMarketData = (payload?: MarketReviewPayload | null): boolean =>
  Boolean(
    payload?.breadth
    || payload?.indices?.length
    || hasRankingRows(payload?.sectors)
    || hasRankingRows(payload?.concepts)
    || hasEnhancedInsightData(payload),
  );

const getStructuredMarketData = (payload?: MarketReviewPayload | null): StructuredMarketData[] => {
  if (!payload) {
    return [];
  }

  if (payload.markets) {
    return Object.entries(payload.markets)
      .map(([region, marketPayload]) => ({
        id: region,
        title: marketPayload.title || region.toUpperCase(),
        breadth: marketPayload.breadth,
        indices: marketPayload.indices || [],
        sectors: marketPayload.sectors,
        concepts: filterConceptRankings(marketPayload.concepts),
        summary: marketPayload.summary,
        styleRotation: marketPayload.styleRotation,
        catalysts: marketPayload.catalysts,
        nextDayPlan: marketPayload.nextDayPlan,
        crossMarketNote: marketPayload.crossMarketNote,
      }))
      .filter(hasStructuredMarketData);
  }

  const concepts = filterConceptRankings(payload.concepts);
  if (!hasStructuredMarketData({ ...payload, concepts })) {
    return [];
  }

  return [{
    id: payload.region || 'market',
    title: payload.title,
    breadth: payload.breadth,
    indices: payload.indices || [],
    sectors: payload.sectors,
    concepts,
    summary: payload.summary,
    styleRotation: payload.styleRotation,
    catalysts: payload.catalysts,
    nextDayPlan: payload.nextDayPlan,
    crossMarketNote: payload.crossMarketNote,
  }];
};

const coerceFiniteNumber = (value: unknown): number | null => {
  if (typeof value === 'number') {
    return Number.isFinite(value) ? value : null;
  }

  if (typeof value === 'string' && value.trim()) {
    const normalizedValue = value.trim().replace(/,/g, '');
    const numericText = normalizedValue.endsWith('%')
      ? normalizedValue.slice(0, -1).trim()
      : normalizedValue;
    const parsed = Number(numericText);
    return Number.isFinite(parsed) ? parsed : null;
  }

  return null;
};

const formatMarketNumber = (value: unknown, options?: { zeroAsMissing?: boolean }): string => {
  const numericValue = coerceFiniteNumber(value);
  if (numericValue === null || (options?.zeroAsMissing && numericValue === 0)) {
    return '-';
  }
  return numericValue.toFixed(2);
};

const formatMarketCount = (value: unknown): string => {
  const numericValue = coerceFiniteNumber(value);
  return numericValue === null ? '-' : numericValue.toFixed(0);
};

const formatMarketAmount = (value: unknown, unit?: string): string => {
  const formattedValue = formatMarketNumber(value);
  if (formattedValue === '-') {
    return '-';
  }
  return unit ? `${formattedValue} ${unit}` : formattedValue;
};

const formatMarketPercent = (value: unknown): string => {
  const formattedValue = formatMarketNumber(value);
  return formattedValue === '-' ? '-' : `${formattedValue}%`;
};

const formatMarketHighLow = (high: unknown, low: unknown): string => {
  const highText = formatMarketNumber(high, { zeroAsMissing: true });
  const lowText = formatMarketNumber(low, { zeroAsMissing: true });
  return highText === '-' && lowText === '-' ? '-' : `${highText} / ${lowText}`;
};

type MarketReviewCatalystItem = NonNullable<MarketReviewPayload['catalysts']>[number];

const formatCatalystDirection = (
  direction: MarketReviewCatalystItem['direction'],
  text: { catalystDirection: Record<string, string> },
): string | null => {
  if (!direction || typeof direction !== 'string') {
    return null;
  }
  return text.catalystDirection[direction] || null;
};

const MARKET_REVIEW_TEXT: Record<ReportLanguage, {
  fullReview: string;
  overview: string;
  reviewSummary: string;
  noReviewSummary: string;
  noSentimentScore: string;
  rotationAndFunds: string;
  noRotationView: string;
  riskAndWatch: string;
  noRiskWatch: string;
  structuredMarketData: string;
  noBreadthData: string;
  advancers: string;
  decliners: string;
  limitUpDown: string;
  turnover: string;
  index: string;
  last: string;
  change: string;
  highLow: string;
  industryBoards: string;
  conceptBoards: string;
  sampledThemes: string;
  leading: string;
  lagging: string;
  /** ---- Issue #1584 optional structured fields ---- */
  temperature: string;
  marketStatus: string;
  positionAdvice: string;
  coreConclusion: string;
  divergenceDiagnosis: string;
  styleRotation: string;
  catalysts: string;
  nextDayPlan: string;
  invalidation: string;
  notes: string;
  crossMarketNote: string;
  catalystDirection: Record<string, string>;
  digestedLabel: string;
  notDigestedLabel: string;
}> = {
  zh: {
    fullReview: '复盘正文',
    overview: '复盘概览',
    reviewSummary: '复盘摘要',
    noReviewSummary: '暂无摘要',
    noSentimentScore: '暂无评分',
    rotationAndFunds: '轮动与资金',
    noRotationView: '暂无轮动观点',
    riskAndWatch: '风险与观察',
    noRiskWatch: '暂无观察重点',
    structuredMarketData: '结构化大盘数据',
    noBreadthData: '暂无数据',
    advancers: '上涨家数',
    decliners: '下跌家数',
    limitUpDown: '涨停/跌停',
    turnover: '成交额',
    index: '指数',
    last: '最新',
    change: '涨跌幅',
    highLow: '高/低',
    industryBoards: '行业板块',
    conceptBoards: '题材',
    sampledThemes: '东方财富板块异动样本，按涨跌幅排序。',
    leading: '领涨',
    lagging: '领跌',
    temperature: '市场温度',
    marketStatus: '市场状态',
    positionAdvice: '建议仓位',
    coreConclusion: '核心结论',
    divergenceDiagnosis: '宽度分化诊断',
    styleRotation: '风格轮动',
    catalysts: '消息催化',
    nextDayPlan: '明日计划',
    invalidation: '失效条件',
    notes: '备注',
    crossMarketNote: '跨市场参考',
    catalystDirection: { bullish: '利好', bearish: '利空', neutral: '中性' },
    digestedLabel: '已消化',
    notDigestedLabel: '未消化',
  },
  en: {
    fullReview: 'Review Body',
    overview: 'Review Overview',
    reviewSummary: 'Review Summary',
    noReviewSummary: 'No review summary yet',
    noSentimentScore: 'No score yet',
    rotationAndFunds: 'Rotation & Funds',
    noRotationView: 'No rotation view yet',
    riskAndWatch: 'Risks & Watchlist',
    noRiskWatch: 'No key observations yet',
    structuredMarketData: 'Structured Market Data',
    noBreadthData: 'No data',
    advancers: 'Advancers',
    decliners: 'Decliners',
    limitUpDown: 'Limit Up/Down',
    turnover: 'Turnover',
    index: 'Index',
    last: 'Last',
    change: 'Change',
    highLow: 'High/Low',
    industryBoards: 'Industry Sectors',
    conceptBoards: 'Themes',
    sampledThemes: 'Eastmoney board-movers sample, ranked by price change.',
    leading: 'Leading',
    lagging: 'Lagging',
    temperature: 'Market Temperature',
    marketStatus: 'Market Status',
    positionAdvice: 'Position Advice',
    coreConclusion: 'Core Conclusion',
    divergenceDiagnosis: 'Breadth Divergence',
    styleRotation: 'Style Rotation',
    catalysts: 'News Catalysts',
    nextDayPlan: 'Next-Day Plan',
    invalidation: 'Invalidation',
    notes: 'Notes',
    crossMarketNote: 'Cross-Market Note',
    catalystDirection: { bullish: 'Bullish', bearish: 'Bearish', neutral: 'Neutral' },
    digestedLabel: 'Digested',
    notDigestedLabel: 'Not digested',
  },
  ko: {
    fullReview: '리뷰 본문',
    overview: '리뷰 개요',
    reviewSummary: '리뷰 요약',
    noReviewSummary: '요약 없음',
    noSentimentScore: '점수 없음',
    rotationAndFunds: '순환과 자금',
    noRotationView: '순환 관점 없음',
    riskAndWatch: '리스크와 관찰',
    noRiskWatch: '관찰 포인트 없음',
    structuredMarketData: '구조화 시장 데이터',
    noBreadthData: '데이터 없음',
    advancers: '상승 종목 수',
    decliners: '하락 종목 수',
    limitUpDown: '상한가/하한가',
    turnover: '거래대금',
    index: '지수',
    last: '현재',
    change: '등락률',
    highLow: '고가/저가',
    industryBoards: '업종 섹터',
    conceptBoards: '테마 섹터',
    sampledThemes: '이스트머니 업종·테마 변동 표본을 등락률순으로 정렬했습니다.',
    leading: '강세',
    lagging: '약세',
    temperature: '시장 온도',
    marketStatus: '시장 상태',
    positionAdvice: '포지션 권고',
    coreConclusion: '핵심 결론',
    divergenceDiagnosis: '지수-개별주 괴리 진단',
    styleRotation: '스타일 로테이션',
    catalysts: '뉴스 촉매',
    nextDayPlan: '익일 계획',
    invalidation: '무효 조건',
    notes: '메모',
    crossMarketNote: '교차 시장 참고',
    catalystDirection: { bullish: '강세', bearish: '약세', neutral: '중립' },
    digestedLabel: '소화됨',
    notDigestedLabel: '미소화',
  },
};

const formatRankingChange = (value: unknown): string => {
  const numeric = typeof value === 'number' ? value : Number(String(value ?? '').replace(/%$/, ''));
  if (!Number.isFinite(numeric)) {
    return '-';
  }
  const sign = numeric > 0 ? '+' : '';
  return `${sign}${numeric.toFixed(2)}%`;
};

export const MarketReviewReportView: React.FC<MarketReviewReportViewProps> = ({
  report,
  recordId,
  content: providedContent,
  payload: providedPayload,
  reportLanguage = 'zh',
  className = '',
  onOpenRunFlow,
}) => {
  const normalizedReportLanguage = normalizeReportLanguage(reportLanguage);
  const text = getReportText(normalizedReportLanguage);
  const runFlowText = UI_TEXT[normalizedReportLanguage === 'ko' ? 'en' : normalizedReportLanguage];
  const marketReviewText = MARKET_REVIEW_TEXT[normalizedReportLanguage];
  const [loadedMarkdown, setLoadedMarkdown] = useState<LoadedMarkdown | null>(null);
  const [loadError, setLoadError] = useState<LoadError | null>(null);
  const [copyFeedback, setCopyFeedback] = useState<CopyFeedback | null>(null);
  const mountedRef = useRef(true);
  const copyTokenRef = useRef(0);
  const copyResetTimerRef = useRef<number | null>(null);
  const summary = report?.summary;
  const meta = report?.meta;
  const contextPayload = report?.details?.contextSnapshot?.marketReviewPayload;
  const marketReviewPayload = providedPayload ?? (isMarketReviewPayload(contextPayload) ? contextPayload : null);
  const loadedContent = loadedMarkdown && loadedMarkdown.recordId === recordId ? loadedMarkdown.content : '';
  const content = providedContent ?? marketReviewPayload?.markdownReport ?? loadedContent;
  const error = loadError && loadError.recordId === recordId ? loadError.message : null;
  const hasStructuredContent = Boolean(marketReviewPayload?.sections?.length || marketReviewPayload?.markets);
  const isLoading = Boolean(recordId && !providedContent && !hasStructuredContent && loadedMarkdown?.recordId !== recordId && !error);
  const displayTitle = marketReviewPayload?.rootTitle || marketReviewPayload?.title || meta?.stockName || 'Market Review';
  const structuredContent = useMemo(
    () => stripTopHeading(content, displayTitle),
    [content, displayTitle],
  );
  const sections = useMemo(
    () => {
      const payloadSections = getPayloadSections(marketReviewPayload);
      return payloadSections.length > 0
        ? payloadSections
        : splitMarketReviewSections(
          stripInvalidSavedRankingTables(
            structuredContent,
            marketReviewPayload?.markets?.cn?.concepts ?? marketReviewPayload?.concepts,
          ),
          marketReviewText,
        );
    },
    [marketReviewPayload, marketReviewText, structuredContent],
  );
  const structuredMarketData = useMemo(
    () => getStructuredMarketData(marketReviewPayload),
    [marketReviewPayload],
  );
  const showStructuredMarketTitles = Boolean(marketReviewPayload?.markets);
  const canOpenRunFlow = recordId !== undefined && onOpenRunFlow;

  useEffect(() => {
    if (!recordId || providedContent || hasStructuredContent) {
      return undefined;
    }

    let isMounted = true;

    historyApi.getMarkdown(recordId)
      .then((markdownContent) => {
        if (isMounted) {
          setLoadedMarkdown({ recordId, content: markdownContent });
          setLoadError(null);
        }
      })
      .catch((err: unknown) => {
        if (isMounted) {
          setLoadError({
            recordId,
            message: err instanceof Error ? err.message : text.loadReportFailed,
          });
        }
      });

    return () => {
      isMounted = false;
    };
  }, [hasStructuredContent, providedContent, recordId, text.loadReportFailed]);

  const [copyScopeState, setCopyScopeState] = useState<{
    epoch: number;
    recordId: number | undefined;
    content: string;
  }>({
    epoch: 0,
    recordId,
    content,
  });
  if (copyScopeState.recordId !== recordId || copyScopeState.content !== content) {
    const isRecordIdBackfillOnly =
      copyScopeState.content === content
      && copyScopeState.recordId === undefined
      && recordId !== undefined;
    const nextEpoch = isRecordIdBackfillOnly ? copyScopeState.epoch : copyScopeState.epoch + 1;
    setCopyScopeState({
      epoch: nextEpoch,
      recordId,
      content,
    });
    if (!isRecordIdBackfillOnly) {
      setCopyFeedback(null);
    }
  }
  const contentKey = String(copyScopeState.epoch);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      copyTokenRef.current += 1;
      if (copyResetTimerRef.current !== null) {
        window.clearTimeout(copyResetTimerRef.current);
        copyResetTimerRef.current = null;
      }
    };
  }, []);

  // Invalidate prior-content copy attempts synchronously on commit so a delayed
  // passive effect cannot cancel a click fired right after content renders.
  useLayoutEffect(() => {
    copyTokenRef.current += 1;
    if (copyResetTimerRef.current !== null) {
      window.clearTimeout(copyResetTimerRef.current);
      copyResetTimerRef.current = null;
    }
  }, [contentKey]);

  const handleCopy = useCallback(async (type: CopyType) => {
    if (!content) {
      return;
    }
    const token = ++copyTokenRef.current;
    if (copyResetTimerRef.current !== null) {
      window.clearTimeout(copyResetTimerRef.current);
      copyResetTimerRef.current = null;
    }
    setCopyFeedback(null);

    const isAttemptCurrent = () =>
      mountedRef.current && copyTokenRef.current === token;

    let ok = false;
    try {
      const value = type === 'markdown' ? content : markdownToPlainText(content);
      ok = await copyTextToClipboard(value, {
        shouldFallback: isAttemptCurrent,
      });
      if (!ok && isAttemptCurrent()) {
        console.error('Copy failed: clipboard unavailable');
      }
    } catch (err) {
      if (isAttemptCurrent()) {
        console.error('Copy failed:', err);
      }
      ok = false;
    }

    if (!isAttemptCurrent()) {
      return;
    }

    setCopyFeedback({
      type,
      status: ok ? 'copied' : 'failed',
      contentKey,
    });

    copyResetTimerRef.current = window.setTimeout(() => {
      copyResetTimerRef.current = null;
      if (!mountedRef.current || copyTokenRef.current !== token) {
        return;
      }
      setCopyFeedback(null);
    }, 2000);
  }, [content, contentKey]);

  const activeCopyFeedback =
    copyFeedback && copyFeedback.contentKey === contentKey ? copyFeedback : null;
  const markdownCopyStatus =
    activeCopyFeedback?.type === 'markdown' ? activeCopyFeedback.status : 'idle';
  const plainTextCopyStatus =
    activeCopyFeedback?.type === 'text' ? activeCopyFeedback.status : 'idle';
  const markdownButtonLabel =
    markdownCopyStatus === 'copied'
      ? text.copied
      : markdownCopyStatus === 'failed'
        ? text.copyFailed
        : text.copyMarkdownSource;
  const plainTextButtonLabel =
    plainTextCopyStatus === 'copied'
      ? text.copied
      : plainTextCopyStatus === 'failed'
        ? text.copyFailed
        : text.copyPlainText;

  const insightCards = useMemo(() => [
    {
      icon: FileText,
      label: marketReviewText.reviewSummary,
      value: summary?.analysisSummary || marketReviewText.noReviewSummary,
    },
    {
      icon: Gauge,
      label: text.marketSentiment,
      value: summary?.sentimentScore !== undefined
        ? `${summary.sentimentScore} / 100`
        : marketReviewText.noSentimentScore,
    },
    {
      icon: Layers,
      label: marketReviewText.rotationAndFunds,
      value: summary?.operationAdvice || marketReviewText.noRotationView,
    },
    {
      icon: ShieldAlert,
      label: marketReviewText.riskAndWatch,
      value: summary?.trendPrediction || marketReviewText.noRiskWatch,
    },
  ], [marketReviewText, summary, text.marketSentiment]);

  return (
    <div className={`animate-fade-in space-y-4 pb-8 ${className}`}>
      <Card variant="gradient" padding="md" className="home-report-hero text-left">
        <div className="flex flex-col gap-3 sm:flex-row sm:flex-wrap sm:items-start sm:justify-between">
          <div className="min-w-0 sm:flex-1">
            <div className="mb-2 inline-flex items-center gap-2 text-xs font-semibold text-secondary-text">
              <BarChart3 className="h-4 w-4" aria-hidden="true" />
              <span>MARKET REVIEW</span>
            </div>
            <h2 className="text-[26px] font-bold leading-tight text-foreground sm:text-[30px]">
              {displayTitle}
            </h2>
            <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-muted-text">
              {meta?.stockCode ? (
                <span className="home-accent-chip px-2 py-0.5 font-mono">{meta.stockCode}</span>
              ) : null}
              {meta?.createdAt ? <span>{new Date(meta.createdAt).toLocaleString()}</span> : null}
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2 sm:shrink-0">
            <ShareImageButton
              recordId={recordId}
              reportTitle={displayTitle}
              reportLanguage={reportLanguage}
            />
            {canOpenRunFlow ? (
              <Tooltip content={runFlowText['runFlow.open']}>
                <span className="inline-flex">
                  <button
                    type="button"
                    onClick={() => onOpenRunFlow(recordId)}
                    className="home-surface-button flex h-10 w-10 items-center justify-center rounded-lg text-secondary-text hover:text-foreground"
                    aria-label={formatUiText(runFlowText['runFlow.openHistoryAria'], { recordId })}
                  >
                    <Workflow className="h-5 w-5" aria-hidden="true" />
                  </button>
                </span>
              </Tooltip>
            ) : null}
            <Tooltip content={markdownButtonLabel}>
              <span className="inline-flex">
                <button
                  type="button"
                  onClick={() => void handleCopy('markdown')}
                  disabled={isLoading || !content}
                  className={`home-surface-button flex h-10 w-10 items-center justify-center rounded-lg disabled:opacity-50 ${
                    markdownCopyStatus === 'failed'
                      ? 'text-danger hover:text-danger'
                      : 'text-secondary-text hover:text-foreground'
                  }`}
                  aria-label={markdownButtonLabel}
                >
                  {markdownCopyStatus === 'copied' ? (
                    <svg className="h-5 w-5 text-success" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" />
                    </svg>
                  ) : markdownCopyStatus === 'failed' ? (
                    <TriangleAlert className="h-5 w-5 text-danger" aria-hidden="true" />
                  ) : (
                    <Clipboard className="h-5 w-5" aria-hidden="true" />
                  )}
                </button>
              </span>
            </Tooltip>
            <Tooltip content={plainTextButtonLabel}>
              <span className="inline-flex">
                <button
                  type="button"
                  onClick={() => void handleCopy('text')}
                  disabled={isLoading || !content}
                  className={`home-surface-button flex h-10 w-10 items-center justify-center rounded-lg disabled:opacity-50 ${
                    plainTextCopyStatus === 'failed'
                      ? 'text-danger hover:text-danger'
                      : 'text-secondary-text hover:text-foreground'
                  }`}
                  aria-label={plainTextButtonLabel}
                >
                  {plainTextCopyStatus === 'copied' ? (
                    <svg className="h-5 w-5 text-success" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" />
                    </svg>
                  ) : plainTextCopyStatus === 'failed' ? (
                    <TriangleAlert className="h-5 w-5 text-danger" aria-hidden="true" />
                  ) : (
                    <FileText className="h-5 w-5" aria-hidden="true" />
                  )}
                </button>
              </span>
            </Tooltip>
          </div>
        </div>
      </Card>

      {summary ? (
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-4">
          {insightCards.map(({ icon: Icon, label, value }) => (
            <Card key={label} variant="bordered" padding="sm" className="home-panel-card text-left">
              <div className="flex items-start gap-3">
                <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-primary/10 text-primary">
                  <Icon className="h-4 w-4" aria-hidden="true" />
                </div>
                <div className="min-w-0">
                  <p className="label-uppercase">{label}</p>
                  <p className="mt-2 line-clamp-4 text-sm leading-6 text-foreground">{value}</p>
                </div>
              </div>
            </Card>
          ))}
        </div>
      ) : null}

      {structuredMarketData.length > 0 ? (
        <Card variant="bordered" padding="md" className="home-panel-card text-left">
          <div className="mb-3 flex items-center gap-2">
            <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-primary/10 text-primary">
              <BarChart3 className="h-4 w-4" aria-hidden="true" />
            </span>
            <h3 className="text-base font-semibold text-foreground">{marketReviewText.structuredMarketData}</h3>
          </div>
          <div className="space-y-4">
            {structuredMarketData.map((marketData) => (
              <div key={marketData.id} className="space-y-3">
                {showStructuredMarketTitles ? (
                  <h4 className="text-sm font-semibold text-foreground">{marketData.title}</h4>
                ) : null}
                {(() => {
                  // Issue #1584: optional market summary chips (all fields may be null).
                  const summary = marketData.summary;
                  if (!summary) {
                    return null;
                  }
                  const summaryChips = [
                    {
                      label: marketReviewText.temperature,
                      value: summary.temperature !== null && summary.temperature !== undefined
                        ? String(summary.temperature)
                        : null,
                    },
                    { label: marketReviewText.marketStatus, value: summary.marketStatus || null },
                    { label: marketReviewText.positionAdvice, value: summary.positionAdvice || null },
                    { label: marketReviewText.coreConclusion, value: summary.coreConclusion || null },
                  ].filter((chip) => chip.value);
                  if (summaryChips.length === 0) {
                    return null;
                  }
                  return (
                    <div className="grid grid-cols-2 gap-2 text-sm md:grid-cols-4">
                      {summaryChips.map((chip) => (
                        <div key={chip.label} className="rounded-lg border border-subtle px-3 py-2.5">
                          <p className="label-uppercase">{chip.label}</p>
                          <p className="mt-0.5 break-words font-semibold leading-5 text-foreground">{chip.value}</p>
                        </div>
                      ))}
                    </div>
                  );
                })()}
                {marketData.breadth ? (
                  <div className="grid grid-cols-2 gap-2 text-sm md:grid-cols-4">
                    <div className="rounded-lg border border-subtle px-3 py-2.5">
                      <p className="label-uppercase">{marketReviewText.advancers}</p>
                      <p className="mt-0.5 font-semibold leading-5 text-foreground">
                        {formatMarketCount(marketData.breadth.upCount)}
                      </p>
                    </div>
                    <div className="rounded-lg border border-subtle px-3 py-2.5">
                      <p className="label-uppercase">{marketReviewText.decliners}</p>
                      <p className="mt-0.5 font-semibold leading-5 text-foreground">
                        {formatMarketCount(marketData.breadth.downCount)}
                      </p>
                    </div>
                    <div className="rounded-lg border border-subtle px-3 py-2.5">
                      <p className="label-uppercase">{marketReviewText.limitUpDown}</p>
                      <p className="mt-0.5 font-semibold leading-5 text-foreground">
                        {formatMarketCount(marketData.breadth.limitUpCount)} /{' '}
                        {formatMarketCount(marketData.breadth.limitDownCount)}
                      </p>
                    </div>
                    <div className="rounded-lg border border-subtle px-3 py-2.5">
                      <p className="label-uppercase">{marketReviewText.turnover}</p>
                      <p className="mt-0.5 font-semibold leading-5 text-foreground">
                        {formatMarketAmount(marketData.breadth.totalAmount, marketData.breadth.turnoverUnit)}
                      </p>
                    </div>
                  </div>
                ) : (
                  <p className="text-sm text-secondary-text">{marketReviewText.noBreadthData}</p>
                )}
                {marketData.breadth?.divergenceDiagnosis ? (
                  <p className="rounded-lg border border-subtle bg-primary/5 px-3 py-2.5 text-sm leading-5 text-secondary-text">
                    <span className="font-semibold text-foreground">{marketReviewText.divergenceDiagnosis}</span>
                    {': '}
                    <span>{marketData.breadth.divergenceDiagnosis}</span>
                  </p>
                ) : null}
                {(() => {
                  if (marketData.indices.length === 0) {
                    return null;
                  }
                  return (
                    <div className="overflow-x-auto">
                      <table className="min-w-full text-sm">
                        <thead className="text-left text-xs uppercase text-muted-text">
                          <tr>
                            <th className="px-2 py-1.5">{marketReviewText.index}</th>
                            <th className="px-2 py-1.5">{marketReviewText.last}</th>
                            <th className="px-2 py-1.5">{marketReviewText.change}</th>
                            <th className="px-2 py-1.5">{marketReviewText.highLow}</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-subtle">
                          {marketData.indices.map((index) => (
                            <tr key={index.code || index.name}>
                              <td className="px-2 py-1.5">
                                <div className="font-medium text-foreground">{index.name}</div>
                                {index.comment ? (
                                  <div className="mt-0.5 text-xs text-muted-text">{index.comment}</div>
                                ) : null}
                              </td>
                              <td className="px-2 py-1.5 text-secondary-text">{formatMarketNumber(index.current)}</td>
                              <td className="px-2 py-1.5 text-secondary-text">{formatMarketPercent(index.changePct)}</td>
                              <td className="px-2 py-1.5 text-secondary-text">{formatMarketHighLow(index.high, index.low)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  );
                })()}
                {(() => {
                  const hasThemes = hasRankingRows(marketData.concepts);
                  const rankings = hasThemes ? marketData.concepts : marketData.sectors;
                  if (!hasRankingRows(rankings)) {
                    return null;
                  }
                  const title = hasThemes ? marketReviewText.conceptBoards : marketReviewText.industryBoards;
                  const sampledThemes = hasThemes && [...(rankings?.top || []), ...(rankings?.bottom || [])]
                    .some((item) => item.source === 'eastmoney_board_movers_sample');
                  const panels = (['top', 'bottom'] as const).map((side) => {
                    const rows = rankings?.[side] || [];
                    if (rows.length === 0) {
                      return null;
                    }
                    return (
                      <div key={side} className="rounded-lg border border-subtle p-3">
                        <div className="mb-2 flex items-center justify-between gap-2">
                          <p className="label-uppercase">{title}</p>
                          <span className="text-xs text-secondary-text">
                            {side === 'top' ? marketReviewText.leading : marketReviewText.lagging}
                          </span>
                        </div>
                        <div className="space-y-1.5">
                          {rows.slice(0, 5).map((item, index) => (
                            <div key={`${item.name}-${index}`} className="flex items-center justify-between gap-3 text-sm">
                              <span className="min-w-0 truncate text-foreground">{item.name}</span>
                              <span className="shrink-0 font-mono text-secondary-text">
                                {formatRankingChange(item.changePct)}
                              </span>
                            </div>
                          ))}
                        </div>
                      </div>
                    );
                  });
                  return (
                    <div className="space-y-2">
                      {sampledThemes ? <p className="text-xs text-secondary-text">{marketReviewText.sampledThemes}</p> : null}
                      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                        {panels}
                      </div>
                    </div>
                  );
                })()}
                {/* 叙述型板块：轮动/跨市场为通栏细条；催化与明日计划（两个高面板）并排，信息架构不变。 */}
                {(() => {
                  // Issue #1584: optional style rotation (slim bar, full width).
                  const rotation = marketData.styleRotation;
                  const rotationSignal = rotation?.signal || null;
                  const rotationComment = rotation?.comment || null;
                  if (!rotationSignal && !rotationComment) {
                    return null;
                  }
                  return (
                    <p className="break-words rounded-lg border border-subtle px-3 py-2.5 text-sm leading-5">
                      <span className="font-semibold text-foreground">{marketReviewText.styleRotation}</span>
                      {': '}
                      {rotationSignal ? <span className="font-semibold text-foreground">{rotationSignal}</span> : null}
                      {rotationSignal && rotationComment ? <span className="text-muted-text"> · </span> : null}
                      {rotationComment ? <span className="text-secondary-text">{rotationComment}</span> : null}
                    </p>
                  );
                })()}
                {(() => {
                  // Catalysts and the next-day plan are the two tall panels: side by side when both exist,
                  // full width when only one of them does.
                  const catalysts = (marketData.catalysts || []).filter((item) => item?.title);
                  const plan = marketData.nextDayPlan;
                  const watchlist = (plan?.watchlist || []).filter((item) => item);
                  const hasCatalysts = catalysts.length > 0;
                  const hasPlan = watchlist.length > 0 || Boolean(plan?.positionAdvice || plan?.invalidation || plan?.notes);
                  if (!hasCatalysts && !hasPlan) {
                    return null;
                  }
                  const panelClassName = [
                    'rounded-lg border border-subtle p-3',
                    hasCatalysts && hasPlan ? '' : 'md:col-span-2',
                  ].filter(Boolean).join(' ');
                  return (
                    <div className="grid grid-cols-1 items-start gap-3 md:grid-cols-2">
                      {hasCatalysts ? (
                        <div className={panelClassName}>
                          <p className="label-uppercase">{marketReviewText.catalysts}</p>
                          <div className="mt-1.5 space-y-1.5">
                            {catalysts.slice(0, 8).map((catalyst, index) => {
                              const directionText = formatCatalystDirection(catalyst.direction, marketReviewText);
                              const directionTone = catalyst.direction === 'bullish'
                                ? 'text-success'
                                : catalyst.direction === 'bearish'
                                  ? 'text-danger'
                                  : 'text-secondary-text';
                              const catalystMeta = [catalyst.scope, catalyst.persistence].filter(Boolean).join(' · ');
                              return (
                                <div
                                  key={`${catalyst.title}-${index}`}
                                  className="flex items-start justify-between gap-3 text-sm"
                                >
                                  <div className="min-w-0">
                                    <span className="font-medium text-foreground">{catalyst.title}</span>
                                    {catalystMeta ? (
                                      <span className="ml-2 text-xs text-muted-text">{catalystMeta}</span>
                                    ) : null}
                                  </div>
                                  <div className="flex shrink-0 items-center gap-1.5 text-xs">
                                    {directionText ? (
                                      <span className={`font-medium ${directionTone}`}>{directionText}</span>
                                    ) : null}
                                    {catalyst.digested === true ? (
                                      <span className="rounded bg-primary/10 px-1.5 py-0.5 text-secondary-text">
                                        {marketReviewText.digestedLabel}
                                      </span>
                                    ) : null}
                                    {catalyst.digested === false ? (
                                      <span className="rounded bg-primary/10 px-1.5 py-0.5 text-muted-text">
                                        {marketReviewText.notDigestedLabel}
                                      </span>
                                    ) : null}
                                  </div>
                                </div>
                              );
                            })}
                          </div>
                        </div>
                      ) : null}
                      {hasPlan && plan ? (
                        <div className={`${panelClassName} text-sm`}>
                          <p className="label-uppercase">{marketReviewText.nextDayPlan}</p>
                          <div className="mt-1.5 space-y-1">
                            {watchlist.map((item, index) => (
                              <div key={`${item}-${index}`} className="flex items-start gap-2 text-secondary-text">
                                <span className="text-primary">·</span>
                                <span className="min-w-0 break-words">{item}</span>
                              </div>
                            ))}
                            {plan.positionAdvice ? (
                              <p className="break-words text-secondary-text">{plan.positionAdvice}</p>
                            ) : null}
                            {plan.invalidation ? (
                              <p className="break-words text-xs text-muted-text">
                                <span>{marketReviewText.invalidation}</span>
                                <span>{': '}</span>
                                <span>{plan.invalidation}</span>
                              </p>
                            ) : null}
                            {plan.notes ? (
                              <p className="break-words text-xs text-muted-text">
                                <span>{marketReviewText.notes}</span>
                                <span>{': '}</span>
                                <span>{plan.notes}</span>
                              </p>
                            ) : null}
                          </div>
                        </div>
                      ) : null}
                    </div>
                  );
                })()}
                {marketData.crossMarketNote ? (
                  <p className="break-words rounded-lg border border-subtle px-3 py-2.5 text-sm leading-5 text-secondary-text">
                    <span className="font-semibold text-foreground">{marketReviewText.crossMarketNote}</span>
                    {': '}
                    <span>{marketData.crossMarketNote}</span>
                  </p>
                ) : null}
              </div>
            ))}
          </div>
        </Card>
      ) : null}

      {isLoading ? (
        <Card variant="bordered" padding="md" className="home-panel-card text-left">
          <div className="flex h-64 flex-col items-center justify-center">
            <div className="home-spinner h-10 w-10 animate-spin border-[3px]" />
            <p className="mt-4 text-sm text-secondary-text">{text.loadingReport}</p>
          </div>
        </Card>
      ) : error ? (
        <Card variant="bordered" padding="md" className="home-panel-card text-left">
          <div className="flex h-64 flex-col items-center justify-center">
            <div className="mb-3 flex h-12 w-12 items-center justify-center rounded-xl bg-danger/10">
              <ShieldAlert className="h-6 w-6 text-danger" aria-hidden="true" />
            </div>
            <p className="text-sm text-danger">{error}</p>
          </div>
        </Card>
      ) : (
        <div data-testid="market-review-report" className="space-y-4">
          {sections.map(({ id, title, content: sectionContent, icon: Icon }) => (
            <Card key={id} variant="bordered" padding="md" className="home-panel-card text-left">
              <div className="mb-3 flex items-center gap-2">
                <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-primary/10 text-primary">
                  <Icon className="h-4 w-4" aria-hidden="true" />
                </span>
                <h3 className="text-base font-semibold text-foreground">{title}</h3>
              </div>
              <ReportMarkdownBody
                content={sectionContent}
                className="market-review-markdown"
              />
            </Card>
          ))}
        </div>
      )}
    </div>
  );
};
