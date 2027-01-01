/**
 * Backtest API type definitions
 * Mirrors api/v1/schemas/backtest.py
 */
import type { DecisionAction, MarketPhaseSummary } from './analysis';

// ============ Request / Response ============

export type BacktestAnalysisPhase = 'premarket' | 'intraday' | 'postmarket' | 'unknown';
export type BacktestPhaseFilter = BacktestAnalysisPhase | 'all';

export interface BacktestRunRequest {
  code?: string;
  force?: boolean;
  evalWindowDays?: number;
  minAgeDays?: number;
  analysisDateFrom?: string;
  analysisDateTo?: string;
  limit?: number;
}

export interface BacktestRunResponse {
  processed: number;
  saved: number;
  completed: number;
  insufficient: number;
  errors: number;
  appliedEvalWindowDays?: number;
  message?: string | null;
  diagnostics?: Record<string, unknown>;
}

// ============ Result Item ============

export interface BacktestResultItem {
  analysisHistoryId: number;
  analysisQueryId?: string | null;
  analysisCreatedAt?: string | null;
  code: string;
  stockName?: string;
  analysisDate?: string;
  evalWindowDays: number;
  engineVersion: string;
  evalStatus: string;
  evaluatedAt?: string;
  operationAdvice?: string;
  action?: DecisionAction | null;
  actionLabel?: string | null;
  trendPrediction?: string;
  marketPhase?: string | null;
  marketPhaseSummary?: MarketPhaseSummary | null;
  positionRecommendation?: string;
  startPrice?: number;
  endClose?: number;
  maxHigh?: number;
  minLow?: number;
  stockReturnPct?: number;
  actualReturnPct?: number;
  actualMovement?: string;
  directionExpected?: string;
  directionCorrect?: boolean;
  outcome?: string;
  stopLoss?: number;
  takeProfit?: number;
  hitStopLoss?: boolean;
  hitTakeProfit?: boolean;
  firstHit?: string;
  firstHitDate?: string;
  firstHitTradingDays?: number;
  simulatedEntryPrice?: number | null;
  simulatedExitPrice?: number | null;
  simulatedExitReason?: string | null;
  simulatedReturnPct?: number | null;
}

export interface BacktestResultsResponse {
  total: number;
  page: number;
  limit: number;
  items: BacktestResultItem[];
}

// ============ Performance Metrics ============

export interface BacktestEquityPoint {
  index: number;
  date?: string | null;
  code?: string | null;
  returnPct?: number | null;
  equityPct?: number | null;
  outcome?: string | null;
}

export interface BacktestQuantMetrics {
  sampleCount?: number;
  activeTradeCount?: number;
  profitFactor?: number | null;
  expectancyPct?: number | null;
  payoffRatio?: number | null;
  avgWinPct?: number | null;
  avgLossPct?: number | null;
  cumulativeReturnPct?: number | null;
  maxDrawdownPct?: number | null;
  sharpeRatio?: number | null;
  sortinoRatio?: number | null;
  calmarRatio?: number | null;
  bestTradePct?: number | null;
  worstTradePct?: number | null;
  maxConsecutiveWins?: number;
  maxConsecutiveLosses?: number;
  exitReasonBreakdown?: Record<string, number>;
  equityCurve?: BacktestEquityPoint[];
}

export interface BacktestBenchmarkMetrics {
  status: string;
  symbols: string[];
  completedCount: number;
  alignedCount: number;
  excessCount: number;
  avgBenchmarkReturnPct?: number | null;
  avgAlignedSimulatedReturnPct?: number | null;
  avgExcessReturnPct?: number | null;
}

export interface PerformanceMetrics {
  scope: string;
  code?: string;
  evalWindowDays: number;
  engineVersion: string;
  computedAt?: string;

  totalEvaluations: number;
  completedCount: number;
  insufficientCount: number;
  longCount: number;
  cashCount: number;
  winCount: number;
  lossCount: number;
  neutralCount: number;

  directionAccuracyPct?: number;
  winRatePct?: number;
  neutralRatePct?: number;
  avgStockReturnPct?: number;
  avgSimulatedReturnPct?: number;

  stopLossTriggerRate?: number;
  takeProfitTriggerRate?: number;
  ambiguousRate?: number;
  avgDaysToFirstHit?: number;

  adviceBreakdown: Record<string, unknown>;
  diagnostics: Record<string, unknown>;
  quantMetrics?: BacktestQuantMetrics | null;
  benchmark?: BacktestBenchmarkMetrics | null;
}
