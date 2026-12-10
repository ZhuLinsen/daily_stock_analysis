import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type { StrategyConsensusSummary } from '../../../types/analysis';
import { StrategyConsensusStrip } from '../StrategyConsensusStrip';

const consensus: StrategyConsensusSummary = {
  bullCount: 2,
  bearCount: 1,
  neutralCount: 1,
  totalCount: 4,
  consensusLevel: 'medium',
  conflictCount: 1,
  conflictSeverity: 'medium',
};

describe('StrategyConsensusStrip', () => {
  it('renders nothing when consensus data is missing', () => {
    const { container } = render(
      <StrategyConsensusStrip consensus={undefined} language="zh" />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it('renders nothing when total count is zero', () => {
    const { container } = render(
      <StrategyConsensusStrip
        consensus={{ ...consensus, bullCount: 0, bearCount: 0, neutralCount: 0, totalCount: 0 }}
        language="zh"
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it('renders nothing when counts are missing or non-finite (m2)', () => {
    // A degraded/malformed payload must never render "undefined 多".
    const { container } = render(
      <StrategyConsensusStrip
        consensus={
          { ...consensus, totalCount: undefined, bullCount: undefined } as unknown as StrategyConsensusSummary
        }
        language="zh"
      />,
    );
    expect(container).toBeEmptyDOMElement();

    const nonFinite = render(
      <StrategyConsensusStrip
        consensus={
          { ...consensus, totalCount: Number.NaN } as unknown as StrategyConsensusSummary
        }
        language="zh"
      />,
    );
    expect(nonFinite.container).toBeEmptyDOMElement();
  });

  it('renders distribution counts and consensus line in Chinese', () => {
    render(<StrategyConsensusStrip consensus={consensus} language="zh" />);
    expect(screen.getByText('多策略共识')).toBeTruthy();
    // distribution: 2 多 / 1 中性 / 1 空
    expect(screen.getByText('2 多 / 1 中性 / 1 空')).toBeTruthy();
    // consensus level + conflict brief
    expect(screen.getByText('共识度：中')).toBeTruthy();
    expect(screen.getByText('分歧 1 处（中）')).toBeTruthy();
  });

  it('renders localized labels in English', () => {
    render(<StrategyConsensusStrip consensus={consensus} language="en" />);
    expect(screen.getByText('Multi-Strategy Consensus')).toBeTruthy();
    expect(screen.getByText('2 Bull / 1 Neutral / 1 Bear')).toBeTruthy();
    expect(screen.getByText('Consensus: medium')).toBeTruthy();
    expect(screen.getByText('1 conflict (medium)')).toBeTruthy();
  });

  it('renders localized labels in Korean', () => {
    render(<StrategyConsensusStrip consensus={consensus} language="ko" />);
    expect(screen.getByText('다중 전략 컨센서스')).toBeTruthy();
    expect(screen.getByText('2 매수 / 1 중립 / 1 매도')).toBeTruthy();
  });

  it('omits conflict note when there are no conflicts', () => {
    render(
      <StrategyConsensusStrip
        consensus={{ ...consensus, conflictCount: 0, conflictSeverity: 'none' }}
        language="zh"
      />,
    );
    expect(screen.getByText('共识度：中')).toBeTruthy();
    expect(screen.queryByText(/分歧/)).toBeNull();
  });

  it('degrades unknown consensus level without crashing', () => {
    render(
      <StrategyConsensusStrip
        consensus={{ ...consensus, consensusLevel: 'unknown', conflictSeverity: 'unknown' }}
        language="zh"
      />,
    );
    expect(screen.getByText('共识度：未知')).toBeTruthy();
    expect(screen.getByText('分歧 1 处（未知）')).toBeTruthy();
  });
});
