import type {
  CandlestickPatternEvidence,
  CandlestickPatternId,
  ReportLanguage,
} from '../types/analysis';

export const normalizeReportLanguage = (value?: string | null): ReportLanguage =>
  value === 'en' ? 'en' : value === 'ko' ? 'ko' : 'zh';

const REPORT_TEXT = {
  zh: {
    keyInsights: '核心洞察',
    noAnalysisSummary: '暂无分析结论',
    actionAdvice: '操作建议',
    noAdvice: '暂无建议',
    trendPrediction: '趋势预测',
    noPrediction: '暂无预测',
    marketSentiment: '市场情绪',
    strategyPoints: '策略点位',
    sniperLevels: '狙击点位',
    idealBuy: '理想买入',
    secondaryBuy: '二次买入',
    stopLoss: '止损价位',
    takeProfit: '止盈目标',
    priceLevelsChart: {
      toggle: '价格点位图',
      loading: '加载行情...',
      empty: '暂无可用的日线历史行情数据。',
      failed: '日线行情加载失败。',
      retry: '重新加载',
      latestClose: '最新收盘',
      close: '收盘',
      idealBuy: '理想买点',
      secondaryBuy: '次优买点',
      stopLoss: '止损位',
      takeProfit: '止盈目标',
      idealBuyLine: '买',
      secondaryBuyLine: '次',
      stopLossLine: '损',
      takeProfitLine: '盈',
      reportDateLine: '报告日',
      detailTitle: '价位细节（最新收盘及策略价位）',
      showDetail: '显示价位细节',
      fullRangeOnly: '仅显示全范围',
      hideDetail: '隐藏价位细节',
      showFullPriceRange: '显示完整价格范围',
      focusPriceRange: '聚焦主要价格范围',
      focusedRangeNotice: '线性聚焦轴 · 超出范围的价格以箭头标记。',
      clippedOverlays: '超出范围的均线值',
      fullRangeForOverlays: '为保留已显示指标的可读性，使用完整线性价格轴。',
      fullRangeNotice: '完整线性价格轴',
      offScalePrices: '超出范围的价格',
      offScaleHigh: '最高',
      offScaleLow: '最低',
      highLow: '高/低',
      historicalOverlayHint: '历史报告（{date}）点位叠加于最新 {days} 日行情，供复盘参考。',
      priceScaleMismatch: '报告点位与当前行情价格口径不一致，暂不叠加参考线。',
    },
    noValue: '—',
    newsFeed: '资讯动态',
    relatedNews: '相关资讯',
    refresh: '刷新',
    retry: '重试',
    dismiss: '关闭',
    details: '查看详情',
    loadingNews: '加载资讯中...',
    noNews: '暂无相关资讯',
    noNewsDescription: '可稍后刷新以获取最新资讯。',
    openLink: '跳转',
    transparency: '透明度',
    traceability: '数据追溯',
    rawResult: '原始分析结果',
    analysisSnapshot: '分析快照',
    copy: '复制',
    copied: '已复制',
    copyFailed: '复制失败',
    recordId: '记录 ID',
    fullReport: '完整分析报告',
    loadingReport: '加载报告中...',
    loadReportFailed: '加载报告失败',
    copyMarkdownSource: '复制 Markdown 源码',
    copyPlainText: '复制纯文本',
    generateShareImage: '分享',
    generatingShareImage: '生成中...',
    shareImageReadyToShare: '再次点击分享',
    shareImageReady: '已生成',
    shareImageFailed: '重试',
    shareImageUnavailableHint: '分享图服务暂不可用（渲染失败、缺少渲染组件或内容超长）',
    analysisModel: '分析模型',
    fearGreedIndex: '恐惧贪婪指数',
    boardLinkage: '板块联动',
    relatedBoards: '关联板块',
    leadingBoard: '领涨',
    laggingBoard: '领跌',
    neutralBoard: '中性',
    reanalyze: '重新分析',
    candlestickPatterns: '近期 K 线形态',
    strategyConsensus: {
      title: '多策略共识',
      bull: '多',
      neutral: '中性',
      bear: '空',
      consensusLine: '共识度：{level}',
      conflictLine: '分歧 {count} 处（{severity}）',
      consensusLevels: {
        high: '高',
        medium: '中',
        low: '低',
        insufficient: '不足',
        unknown: '未知',
      },
      conflictSeverities: {
        none: '无',
        low: '低',
        medium: '中',
        high: '高',
        unknown: '未知',
      },
    },
  },
  en: {
    keyInsights: 'KEY INSIGHTS',
    noAnalysisSummary: 'No analysis summary yet',
    actionAdvice: 'Action Advice',
    noAdvice: 'No advice yet',
    trendPrediction: 'Trend Outlook',
    noPrediction: 'No forecast yet',
    marketSentiment: 'Market Sentiment',
    strategyPoints: 'STRATEGY POINTS',
    sniperLevels: 'Action Levels',
    idealBuy: 'Ideal Entry',
    secondaryBuy: 'Secondary Entry',
    stopLoss: 'Stop Loss',
    takeProfit: 'Take Profit',
    priceLevelsChart: {
      toggle: 'Levels Chart',
      loading: 'Loading Chart...',
      empty: 'No daily K-line history available for price overlay.',
      failed: 'Could not load daily price history.',
      retry: 'Retry',
      latestClose: 'Close',
      close: 'Close',
      idealBuy: 'Ideal Buy',
      secondaryBuy: 'Secondary Buy',
      stopLoss: 'Stop Loss',
      takeProfit: 'Target',
      idealBuyLine: 'Buy',
      secondaryBuyLine: '2nd',
      stopLossLine: 'SL',
      takeProfitLine: 'TP',
      reportDateLine: 'Report',
      detailTitle: 'Price detail (latest close and strategy levels)',
      showDetail: 'Show price detail',
      fullRangeOnly: 'Full range only',
      hideDetail: 'Hide price detail',
      showFullPriceRange: 'Show full price range',
      focusPriceRange: 'Focus price range',
      focusedRangeNotice: 'Focused linear scale · Arrows mark off-scale prices.',
      clippedOverlays: 'Off-scale moving-average values',
      fullRangeForOverlays: 'Full linear scale keeps the displayed indicators readable.',
      fullRangeNotice: 'Full linear price scale',
      offScalePrices: 'Off-scale prices',
      offScaleHigh: 'High',
      offScaleLow: 'Low',
      highLow: 'H/L',
      historicalOverlayHint: 'Historical report ({date}) levels overlaid on the latest {days}D bars for review.',
      priceScaleMismatch: 'Report levels do not match the current price scale, so reference lines are hidden.',
    },
    noValue: '—',
    newsFeed: 'NEWS FEED',
    relatedNews: 'Related News',
    refresh: 'Refresh',
    retry: 'Retry',
    dismiss: 'Close',
    details: 'View details',
    loadingNews: 'Loading news...',
    noNews: 'No related news',
    noNewsDescription: 'Refresh later to check for the latest updates.',
    openLink: 'Open',
    transparency: 'TRANSPARENCY',
    traceability: 'Data Traceability',
    rawResult: 'Raw Analysis Result',
    analysisSnapshot: 'Analysis Snapshot',
    copy: 'Copy',
    copied: 'Copied!',
    copyFailed: 'Copy failed',
    recordId: 'Record ID',
    fullReport: 'Full Analysis Report',
    loadingReport: 'Loading report...',
    loadReportFailed: 'Failed to load report',
    copyMarkdownSource: 'Copy Markdown Source',
    copyPlainText: 'Copy Plain Text',
    generateShareImage: 'Share',
    generatingShareImage: 'Preparing...',
    shareImageReadyToShare: 'Share now',
    shareImageReady: 'Ready',
    shareImageFailed: 'Retry',
    shareImageUnavailableHint: 'Share image service unavailable (render failed, renderer missing, or report too long)',
    analysisModel: 'Model',
    fearGreedIndex: 'Fear & Greed Index',
    boardLinkage: 'BOARD LINKAGE',
    relatedBoards: 'Related Boards',
    leadingBoard: 'Leading',
    laggingBoard: 'Lagging',
    neutralBoard: 'Neutral',
    reanalyze: 'Reanalyze',
    candlestickPatterns: 'Recent candlestick patterns',
    strategyConsensus: {
      title: 'Multi-Strategy Consensus',
      bull: 'Bull',
      neutral: 'Neutral',
      bear: 'Bear',
      consensusLine: 'Consensus: {level}',
      conflictLine: '{count} conflict{plural} ({severity})',
      consensusLevels: {
        high: 'high',
        medium: 'medium',
        low: 'low',
        insufficient: 'insufficient',
        unknown: 'unknown',
      },
      conflictSeverities: {
        none: 'none',
        low: 'low',
        medium: 'medium',
        high: 'high',
        unknown: 'unknown',
      },
    },
  },
  ko: {
    keyInsights: '핵심 인사이트',
    noAnalysisSummary: '분석 결론 없음',
    actionAdvice: '대응 전략',
    noAdvice: '제안 없음',
    trendPrediction: '추세 전망',
    noPrediction: '예측 없음',
    marketSentiment: '시장 심리',
    strategyPoints: '전략 가격대',
    sniperLevels: '대응 가격대',
    idealBuy: '이상적 매수가',
    secondaryBuy: '추가 매수가',
    stopLoss: '손절가',
    takeProfit: '목표가',
    priceLevelsChart: {
      toggle: '가격대 차트',
      loading: '시세 불러오는 중...',
      empty: '사용할 수 있는 일봉 시세가 없습니다.',
      failed: '일봉 시세를 불러오지 못했습니다.',
      retry: '다시 시도',
      latestClose: '최근 종가',
      close: '종가',
      idealBuy: '이상적 매수가',
      secondaryBuy: '추가 매수가',
      stopLoss: '손절가',
      takeProfit: '목표가',
      idealBuyLine: '매수',
      secondaryBuyLine: '추가 매수',
      stopLossLine: '손절',
      takeProfitLine: '목표',
      reportDateLine: '리포트',
      detailTitle: '가격대 상세 (최근 종가 및 전략 가격대)',
      showDetail: '가격대 상세 표시',
      fullRangeOnly: '전체 범위만 표시',
      hideDetail: '가격대 상세 숨기기',
      showFullPriceRange: '전체 가격 범위 표시',
      focusPriceRange: '주요 가격 범위 확대',
      focusedRangeNotice: '선형 확대 축 · 범위 밖 가격은 화살표로 표시됩니다.',
      clippedOverlays: '범위 밖 이동평균 값',
      fullRangeForOverlays: '표시 중인 지표를 읽을 수 있도록 전체 선형 가격 축을 사용합니다.',
      fullRangeNotice: '전체 선형 가격 축',
      offScalePrices: '범위 밖 가격',
      offScaleHigh: '고가',
      offScaleLow: '저가',
      highLow: '고/저',
      historicalOverlayHint: '과거 리포트({date}) 가격대가 최근 {days}일 차트에 표시됩니다.',
      priceScaleMismatch: '보고서 가격대와 현재 시세의 가격 기준이 달라 참고선을 표시하지 않습니다.',
    },
    noValue: '—',
    newsFeed: '뉴스 피드',
    relatedNews: '관련 뉴스',
    refresh: '새로고침',
    retry: '다시 시도',
    dismiss: '닫기',
    details: '상세 보기',
    loadingNews: '뉴스 불러오는 중...',
    noNews: '관련 뉴스 없음',
    noNewsDescription: '잠시 후 새로고침하여 최신 소식을 확인하세요.',
    openLink: '열기',
    transparency: '투명성',
    traceability: '데이터 추적',
    rawResult: '원본 분석 결과',
    analysisSnapshot: '분석 스냅샷',
    copy: '복사',
    copied: '복사됨!',
    copyFailed: '복사 실패',
    recordId: '레코드 ID',
    fullReport: '전체 분석 리포트',
    loadingReport: '리포트 불러오는 중...',
    loadReportFailed: '리포트 불러오기 실패',
    copyMarkdownSource: 'Markdown 소스 복사',
    copyPlainText: '일반 텍스트 복사',
    generateShareImage: '공유',
    generatingShareImage: '생성 중...',
    shareImageReadyToShare: '지금 공유',
    shareImageReady: '완료',
    shareImageFailed: '다시 시도',
    shareImageUnavailableHint: '공유 이미지 서비스를 사용할 수 없습니다 (렌더링 실패, 렌더러 미설치 또는 보고서 길이 초과)',
    analysisModel: '분석 모델',
    fearGreedIndex: '공포·탐욕 지수',
    boardLinkage: '섹터 연동',
    relatedBoards: '관련 섹터',
    leadingBoard: '강세',
    laggingBoard: '약세',
    neutralBoard: '중립',
    reanalyze: '재분석',
    candlestickPatterns: '최근 캔들 패턴',
    strategyConsensus: {
      title: '다중 전략 컨센서스',
      bull: '매수',
      neutral: '중립',
      bear: '매도',
      consensusLine: '컨센서스: {level}',
      conflictLine: '이견 {count}건({severity})',
      consensusLevels: {
        high: '높음',
        medium: '중간',
        low: '낮음',
        insufficient: '불충분',
        unknown: '알 수 없음',
      },
      conflictSeverities: {
        none: '없음',
        low: '낮음',
        medium: '중간',
        high: '높음',
        unknown: '미상',
      },
    },
  },
} as const;

export const getReportText = (language?: string | null) => REPORT_TEXT[normalizeReportLanguage(language)];

interface CandlestickCatalogEntry {
  direction: 'bullish' | 'bearish';
  strength: 'medium' | 'strong';
  formationRank: number;
  names: Record<ReportLanguage, string>;
}

const CANDLESTICK_CATALOG: Record<CandlestickPatternId, CandlestickCatalogEntry> = {
  morning_star: {
    direction: 'bullish',
    strength: 'strong',
    formationRank: 3,
    names: { zh: '早晨之星', en: 'Morning Star', ko: '샛별형' },
  },
  evening_star: {
    direction: 'bearish',
    strength: 'strong',
    formationRank: 3,
    names: { zh: '黄昏之星', en: 'Evening Star', ko: '저녁별형' },
  },
  bullish_engulfing: {
    direction: 'bullish',
    strength: 'strong',
    formationRank: 2,
    names: { zh: '看涨吞没', en: 'Bullish Engulfing', ko: '상승 장악형' },
  },
  bearish_engulfing: {
    direction: 'bearish',
    strength: 'strong',
    formationRank: 2,
    names: { zh: '看跌吞没', en: 'Bearish Engulfing', ko: '하락 장악형' },
  },
  three_white_soldiers: {
    direction: 'bullish',
    strength: 'strong',
    formationRank: 3,
    names: { zh: '红三兵', en: 'Three White Soldiers', ko: '적삼병' },
  },
  three_black_crows: {
    direction: 'bearish',
    strength: 'strong',
    formationRank: 3,
    names: { zh: '三只乌鸦', en: 'Three Black Crows', ko: '흑삼병' },
  },
  hammer: {
    direction: 'bullish',
    strength: 'medium',
    formationRank: 1,
    names: { zh: '锤子线', en: 'Hammer', ko: '망치형' },
  },
  hanging_man: {
    direction: 'bearish',
    strength: 'medium',
    formationRank: 1,
    names: { zh: '上吊线', en: 'Hanging Man', ko: '교수형' },
  },
  inverted_hammer: {
    direction: 'bullish',
    strength: 'medium',
    formationRank: 1,
    names: { zh: '倒锤子', en: 'Inverted Hammer', ko: '역망치형' },
  },
  shooting_star: {
    direction: 'bearish',
    strength: 'medium',
    formationRank: 1,
    names: { zh: '流星线', en: 'Shooting Star', ko: '유성형' },
  },
  double_bottom: {
    direction: 'bullish',
    strength: 'strong',
    formationRank: 4,
    names: { zh: '双底突破', en: 'Confirmed Double Bottom', ko: '이중 바닥 돌파' },
  },
};

const CANDLESTICK_DIRECTION_LABELS: Record<ReportLanguage, Record<'bullish' | 'bearish', string>> = {
  zh: { bullish: '偏多', bearish: '偏空' },
  en: { bullish: 'Bullish', bearish: 'Bearish' },
  ko: { bullish: '상승 우세', bearish: '하락 우세' },
};

const STRICT_ISO_DATE_RE = /^(\d{4})-(\d{2})-(\d{2})$/;

const isStrictIsoCalendarDate = (value: unknown): value is string => {
  if (typeof value !== 'string') {
    return false;
  }
  const match = STRICT_ISO_DATE_RE.exec(value);
  if (!match) {
    return false;
  }
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const utc = new Date(Date.UTC(year, month - 1, day));
  return (
    utc.getUTCFullYear() === year &&
    utc.getUTCMonth() === month - 1 &&
    utc.getUTCDate() === day
  );
};

export const getCandlestickRows = (
  patterns: readonly CandlestickPatternEvidence[] | null | undefined,
  language?: string | null,
) => {
  if (!Array.isArray(patterns) || patterns.length === 0) {
    return [];
  }
  const lang = normalizeReportLanguage(language);
  const byId = new Map<CandlestickPatternId, CandlestickPatternEvidence>();

  for (const item of patterns) {
    if (!item || typeof item !== 'object') {
      continue;
    }
    const { patternId, direction, strength, confirmedDate } = item as Partial<CandlestickPatternEvidence>;
    if (
      typeof patternId !== 'string' ||
      !Object.prototype.hasOwnProperty.call(CANDLESTICK_CATALOG, patternId)
    ) {
      continue;
    }
    const id = patternId as CandlestickPatternId;
    const spec = CANDLESTICK_CATALOG[id];
    if (direction !== spec.direction || strength !== spec.strength) {
      continue;
    }
    if (!isStrictIsoCalendarDate(confirmedDate)) {
      continue;
    }
    const existing = byId.get(id);
    if (!existing || confirmedDate > existing.confirmedDate) {
      byId.set(id, {
        patternId: id,
        direction: spec.direction,
        strength: spec.strength,
        confirmedDate,
      });
    }
  }

  if (byId.size === 0) {
    return [];
  }

  const strengthRank = (s: 'medium' | 'strong') => (s === 'strong' ? 3 : 2);
  const validItems = Array.from(byId.values())
    .sort((a, b) => {
      if (a.confirmedDate !== b.confirmedDate) {
        return a.confirmedDate > b.confirmedDate ? -1 : 1;
      }
      const sDiff = strengthRank(b.strength) - strengthRank(a.strength);
      if (sDiff !== 0) {
        return sDiff;
      }
      const fDiff = CANDLESTICK_CATALOG[b.patternId].formationRank - CANDLESTICK_CATALOG[a.patternId].formationRank;
      if (fDiff !== 0) {
        return fDiff;
      }
      return a.patternId.localeCompare(b.patternId);
    })
    .slice(0, 2);
  return validItems.map((item) => ({
    ...item,
    name: CANDLESTICK_CATALOG[item.patternId].names[lang],
    label: CANDLESTICK_DIRECTION_LABELS[lang][item.direction],
  }));
};
