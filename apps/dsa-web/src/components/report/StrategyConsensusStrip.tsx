import type React from 'react';
import { GitCompareArrows } from 'lucide-react';
import type {
  ReportLanguage,
  StrategyConsensusLevel,
  StrategyConsensusSummary,
} from '../../types/analysis';
import { getReportText, normalizeReportLanguage } from '../../utils/reportLanguage';
import { Badge, Card } from '../common';

interface StrategyConsensusStripProps {
  /** Compact multi-strategy consensus projection from the report API (issue #2071). */
  consensus?: StrategyConsensusSummary | null;
  language?: ReportLanguage;
}

type BadgeVariant = NonNullable<React.ComponentProps<typeof Badge>['variant']>;

const CONSENSUS_LEVEL_BADGE: Record<StrategyConsensusLevel, BadgeVariant> = {
  high: 'success',
  medium: 'info',
  low: 'warning',
  insufficient: 'default',
  unknown: 'default',
};

/**
 * 一行极简多策略共识摘要条（issue #2071）。
 *
 * 仅在多策略路径（AGENT_MODE）产出 synthesis 数据时渲染：
 * 多/空/中性观点分布 + 共识度 + 简要分歧提示；无数据时返回 null，
 * 默认部署的报告界面保持零变化。
 */
export const StrategyConsensusStrip: React.FC<StrategyConsensusStripProps> = ({
  consensus,
  language = 'zh',
}) => {
  // m2: a degraded payload (missing / non-finite counts) must render nothing
  // rather than "undefined 多".
  const countsAreFinite =
    !!consensus &&
    [
      consensus.bullCount,
      consensus.bearCount,
      consensus.neutralCount,
      consensus.totalCount,
      consensus.conflictCount,
    ].every((value) => Number.isFinite(value));
  if (!countsAreFinite || (consensus?.totalCount ?? 0) <= 0) {
    return null;
  }

  const text = getReportText(normalizeReportLanguage(language)).strategyConsensus;
  const distribution = [
    `${consensus.bullCount} ${text.bull}`,
    `${consensus.neutralCount} ${text.neutral}`,
    `${consensus.bearCount} ${text.bear}`,
  ].join(' / ');

  const levelLabel = text.consensusLevels[consensus.consensusLevel] ?? text.consensusLevels.unknown;
  const consensusLine = text.consensusLine.replace('{level}', levelLabel);

  const severityLabel =
    text.conflictSeverities[consensus.conflictSeverity] ?? text.conflictSeverities.unknown;
  const conflictLine = text.conflictLine
    .replace('{count}', String(consensus.conflictCount))
    .replace('{severity}', severityLabel)
    .replace('{plural}', consensus.conflictCount === 1 ? '' : 's');
  const hasConflicts = consensus.conflictCount > 0;
  const conflictSeverityBadge: BadgeVariant =
    consensus.conflictSeverity === 'high'
      ? 'danger'
      : consensus.conflictSeverity === 'medium' || consensus.conflictSeverity === 'low'
        ? 'warning'
        : 'default';

  return (
    <Card padding="none" className="flex flex-wrap items-center gap-x-3 gap-y-1.5 px-4 py-2.5">
      <span className="flex items-center gap-1.5 text-sm font-medium text-foreground">
        <GitCompareArrows className="h-4 w-4 text-cyan" aria-hidden="true" />
        {text.title}
      </span>
      <span className="text-sm text-secondary-text" data-testid="strategy-consensus-distribution">
        {distribution}
      </span>
      <Badge variant={CONSENSUS_LEVEL_BADGE[consensus.consensusLevel] ?? 'default'} size="sm">
        {consensusLine}
      </Badge>
      {hasConflicts && (
        <Badge variant={conflictSeverityBadge} size="sm">
          {conflictLine}
        </Badge>
      )}
    </Card>
  );
};
