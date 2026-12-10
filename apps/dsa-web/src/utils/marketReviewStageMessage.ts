import { UI_TEXT, type UiLanguage, type UiTextKey } from '../i18n/uiText';

type MarketRegionTextKey =
  | 'home.marketRegionCn'
  | 'home.marketRegionHk'
  | 'home.marketRegionUs'
  | 'home.marketRegionJp'
  | 'home.marketRegionKr'
  | 'home.marketRegionTw'
  | 'home.marketRegionAu';

type MarketReviewStageTextKey = Extract<UiTextKey, `marketReview.stage.${string}`>;

const MARKET_PREFIX_KEY_MAP: Record<string, MarketRegionTextKey> = {
  'a股': 'home.marketRegionCn',
  'a 股': 'home.marketRegionCn',
  cn: 'home.marketRegionCn',
  'a-share': 'home.marketRegionCn',
  'a-shares': 'home.marketRegionCn',
  '港股': 'home.marketRegionHk',
  hk: 'home.marketRegionHk',
  'hong kong': 'home.marketRegionHk',
  '美股': 'home.marketRegionUs',
  us: 'home.marketRegionUs',
  '日股': 'home.marketRegionJp',
  jp: 'home.marketRegionJp',
  japan: 'home.marketRegionJp',
  '韩股': 'home.marketRegionKr',
  kr: 'home.marketRegionKr',
  korea: 'home.marketRegionKr',
  '台股': 'home.marketRegionTw',
  tw: 'home.marketRegionTw',
  taiwan: 'home.marketRegionTw',
  '澳股': 'home.marketRegionAu',
  au: 'home.marketRegionAu',
  asx: 'home.marketRegionAu',
  australia: 'home.marketRegionAu',
};

const STAGE_MESSAGE_KEY_MAP: Record<string, MarketReviewStageTextKey> = {
  '大盘复盘任务已提交': 'marketReview.stage.submitted',
  'market review task submitted': 'marketReview.stage.submitted',
  '任务执行中': 'marketReview.stage.running',
  'task running': 'marketReview.stage.running',
  '正在准备大盘复盘数据': 'marketReview.stage.prepare',
  'preparing market review data': 'marketReview.stage.prepare',
  '正在获取主要指数行情': 'marketReview.stage.indices',
  'fetching major market indices': 'marketReview.stage.indices',
  '正在获取市场涨跌与成交额统计': 'marketReview.stage.marketStats',
  'fetching market breadth and turnover stats': 'marketReview.stage.marketStats',
  '正在获取行业板块与概念题材榜': 'marketReview.stage.sectorRankings',
  'fetching sector and theme rankings': 'marketReview.stage.sectorRankings',
  '正在检索市场资讯与热点新闻': 'marketReview.stage.news',
  'searching market news and catalysts': 'marketReview.stage.news',
  '正在调用大模型生成复盘报告（等待模型响应）': 'marketReview.stage.llmGenerate',
  '正在调用大模型生成复盘报告(等待模型响应)': 'marketReview.stage.llmGenerate',
  '正在生成复盘文字，请等待模型返回': 'marketReview.stage.llmGenerate',
  'generating market review via llm (waiting for model response)': 'marketReview.stage.llmGenerate',
  '正在整理结构化复盘报告': 'marketReview.stage.finalize',
  'finalizing structured market review report': 'marketReview.stage.finalize',
  '正在保存大盘复盘报告与历史记录': 'marketReview.stage.save',
  'saving market review report and history': 'marketReview.stage.save',
  '正在发送大盘复盘推送通知': 'marketReview.stage.notify',
  'sending market review notification': 'marketReview.stage.notify',
  '任务执行完成': 'marketReview.stage.completed',
  'task completed': 'marketReview.stage.completed',
};

function normalizeLookupToken(raw: string): string {
  return raw
    .trim()
    .replace(/\s+/g, ' ')
    .replace(/(?:\.{3}|…)+$/, '')
    .trim()
    .toLowerCase();
}

/**
 * Localize known backend market-review stage messages into the active Web/Desktop
 * UI language while leaving unknown/custom messages untouched.
 */
export function localizeMarketReviewStageMessage(
  message: string | null | undefined,
  uiLanguage: UiLanguage,
): string {
  if (typeof message !== 'string') {
    return '';
  }

  const trimmed = message.trim();
  if (!trimmed) {
    return '';
  }

  const dictionary = UI_TEXT[uiLanguage];
  const prefixMatch = trimmed.match(/^\[([^\]]+)\]\s*(.+)$/);
  if (prefixMatch) {
    const rawPrefix = prefixMatch[1];
    const rawBody = prefixMatch[2].trim();
    const prefixKey = MARKET_PREFIX_KEY_MAP[normalizeLookupToken(rawPrefix)];
    const stageKey = STAGE_MESSAGE_KEY_MAP[normalizeLookupToken(rawBody)];

    if (prefixKey || stageKey) {
      const localizedPrefix = prefixKey ? dictionary[prefixKey] : rawPrefix.trim();
      const localizedBody = stageKey ? dictionary[stageKey] : rawBody;
      return `[${localizedPrefix}] ${localizedBody}`;
    }
    return trimmed;
  }

  const stageKey = STAGE_MESSAGE_KEY_MAP[normalizeLookupToken(trimmed)];
  if (stageKey) {
    return dictionary[stageKey];
  }

  return trimmed;
}
