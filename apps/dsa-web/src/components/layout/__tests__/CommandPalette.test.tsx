import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'react';
import type { StockIndexItem } from '../../../types/stockIndex';
import { CommandPalette } from '../CommandPalette';

let mockStockIndex: StockIndexItem[] = [];

vi.mock('../../../hooks/useStockIndex', () => ({
  useStockIndex: () => ({
    index: mockStockIndex,
    loading: false,
    error: null,
    fallback: mockStockIndex.length === 0,
    loaded: mockStockIndex.length > 0,
  }),
}));

const LocationDisplay = () => {
  const location = useLocation();
  return <div data-testid="current-route">{`${location.pathname}${location.search}`}</div>;
};

const PaletteHarness = () => {
  const [open, setOpen] = useState(false);
  return (
    <MemoryRouter initialEntries={['/']}>
      <LocationDisplay />
      <button type="button" data-testid="background-action" onClick={() => {}}>Background action</button>
      <CommandPalette
        isOpen={open}
        onClose={() => setOpen(false)}
        onToggle={() => setOpen((prev) => !prev)}
      />
    </MemoryRouter>
  );
};

const PaletteWithBlockingModalHarness = () => {
  const [open, setOpen] = useState(false);
  return (
    <MemoryRouter initialEntries={['/']}>
      <button type="button" onClick={() => setOpen(true)}>Open blocking modal</button>
      {open ? <div role="dialog" aria-modal="true" aria-label="Blocking modal">Blocking modal</div> : null}
      <CommandPalette
        isOpen={false}
        onClose={() => {}}
        onToggle={() => { throw new Error('palette should not open behind a modal'); }}
      />
    </MemoryRouter>
  );
};

describe('CommandPalette', () => {
  beforeEach(() => {
    mockStockIndex = [];
  });

  it('opens on Ctrl/Cmd+K, filters commands, jumps to route on Enter, and offers direct ticker shortcut', () => {
    render(<PaletteHarness />);

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    const dialog = screen.getByRole('dialog');
    expect(dialog).toBeInTheDocument();

    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'backtest' } });
    fireEvent.keyDown(input, { key: 'Enter' });

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByTestId('current-route')).toHaveTextContent('/backtest');

    // Re-open with Cmd+K and jump to a ticker
    fireEvent.keyDown(window, { key: 'k', metaKey: true });
    const input2 = screen.getByRole('textbox');
    fireEvent.change(input2, { target: { value: '600519' } });
    expect(screen.getByText('前往首页分析 600519')).toBeInTheDocument();
    fireEvent.keyDown(input2, { key: 'Enter' });
    expect(screen.getByTestId('current-route')).toHaveTextContent('/?stock=600519');

    // Escape closes when open
    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('ignores Enter and Escape during IME composition and executes after composition ends', () => {
    render(<PaletteHarness />);

    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    const input = screen.getByRole('textbox');

    fireEvent.compositionStart(input);
    fireEvent.keyDown(input, { key: 'Enter', keyCode: 229 });
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    expect(screen.getByTestId('current-route')).toHaveTextContent('/');
    fireEvent.keyDown(window, { key: 'Escape', isComposing: true });
    expect(screen.getByRole('dialog')).toBeInTheDocument();

    fireEvent.compositionEnd(input);
    fireEvent.change(input, { target: { value: 'backtest' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByTestId('current-route')).toHaveTextContent('/backtest');
  });

  it('keeps keyboard focus inside the modal and restores focus on close', () => {
    render(<PaletteHarness />);
    const backgroundAction = screen.getByTestId('background-action');
    backgroundAction.focus();

    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    const dialog = screen.getByRole('dialog');
    const input = screen.getByRole('textbox');
    input.focus();
    fireEvent.keyDown(input, { key: 'Tab', shiftKey: true });
    expect(dialog).toContainElement(document.activeElement as HTMLElement);

    backgroundAction.focus();
    expect(dialog).toContainElement(document.activeElement as HTMLElement);
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(document.activeElement).toBe(backgroundAction);
  });

  it('does not open behind another modal dialog', () => {
    render(<PaletteWithBlockingModalHarness />);
    fireEvent.click(screen.getByRole('button', { name: 'Open blocking modal' }));

    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });

    expect(screen.getByRole('dialog', { name: 'Blocking modal' })).toBeInTheDocument();
  });

  it('matches Chinese stock names, aliases, Pinyin abbreviations, and index canonicals with market badges', () => {
    mockStockIndex = [
      {
        canonicalCode: '600519.SH',
        displayCode: '600519',
        nameZh: '贵州茅台',
        pinyinFull: 'guizhoumaotai',
        pinyinAbbr: 'gzmt',
        aliases: ['茅台'],
        market: 'CN',
        assetType: 'stock',
        active: true,
        popularity: 100,
      },
      {
        canonicalCode: '00700.HK',
        displayCode: '00700',
        nameZh: '腾讯控股',
        pinyinFull: 'tengxunkonggu',
        pinyinAbbr: 'txkg',
        aliases: ['腾讯'],
        market: 'HK',
        assetType: 'stock',
        active: true,
        popularity: 98,
      },
      {
        canonicalCode: '300750.SZ',
        displayCode: '300750',
        nameZh: '宁德时代',
        pinyinFull: 'ningdeshidai',
        pinyinAbbr: 'ndsd',
        aliases: [],
        market: 'CN',
        assetType: 'stock',
        active: true,
        popularity: 96,
      },
      {
        canonicalCode: 'sh000300',
        displayCode: 'sh000300',
        nameZh: '沪深300',
        pinyinFull: 'hushen300',
        pinyinAbbr: 'hs300',
        aliases: ['sz399300', '000300.SH', '000300.CSI'],
        market: 'CN',
        assetType: 'index',
        active: true,
        popularity: 100,
      },
      {
        canonicalCode: 'csi930606',
        displayCode: '930606.CSI',
        nameZh: '中证钢铁',
        pinyinFull: 'zhongzhenggangtie',
        pinyinAbbr: 'zzgt',
        aliases: [],
        market: 'CN',
        assetType: 'index',
        active: true,
        popularity: 100,
      },
    ];

    render(<PaletteHarness />);

    // Chinese alias search: "茅台" -> 贵州茅台 (600519) with A股 badge
    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    let input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: '茅台' } });
    expect(screen.getByText('贵州茅台')).toBeInTheDocument();
    expect(screen.getByText('600519')).toBeInTheDocument();
    expect(screen.getByText('A股')).toBeInTheDocument();
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(screen.getByTestId('current-route')).toHaveTextContent('/?stock=600519');

    // Pinyin abbreviation search: "txkg" -> 腾讯控股 (00700) with 港股 badge
    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'txkg' } });
    expect(screen.getByText('腾讯控股')).toBeInTheDocument();
    expect(screen.getByText('港股')).toBeInTheDocument();
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(screen.getByTestId('current-route')).toHaveTextContent('/?stock=00700');

    // CN index rows (market: 'CN', assetType: 'index') show 指数 badge and navigate via canonicalCode
    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: '沪深300' } });
    expect(screen.getByText('指数')).toBeInTheDocument();
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(screen.getByTestId('current-route')).toHaveTextContent('/?stock=sh000300');

    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: '中证钢铁' } });
    expect(screen.getByText('指数')).toBeInTheDocument();
    expect(screen.getByText('930606.CSI')).toBeInTheDocument();
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(screen.getByTestId('current-route')).toHaveTextContent('/?stock=csi930606');

    // Unlisted valid ticker still gets raw fallback even when index is loaded
    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'BHP.AX' } });
    expect(screen.getByText('前往首页分析 BHP.AX')).toBeInTheDocument();
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(screen.getByTestId('current-route')).toHaveTextContent('/?stock=BHP.AX');
  });

  it('ranks direct ticker shortcut ahead of partial substring matches so Enter jumps to the typed unlisted code', () => {
    mockStockIndex = [
      {
        canonicalCode: 'EVXXF',
        displayCode: 'EVXXF',
        nameZh: 'EUROPEAN ELECTRIC (OTC) METALS',
        pinyinFull: 'EUROPEAN ELECTRIC (OTC) METALS',
        pinyinAbbr: 'EUROPEAN ELECTRIC (OTC) METALS',
        aliases: [],
        market: 'US',
        assetType: 'stock',
        active: true,
        popularity: 100,
      },
      {
        canonicalCode: 'GVXXF',
        displayCode: 'GVXXF',
        nameZh: 'GOVIEX URANIUM (OTC)',
        pinyinFull: 'GOVIEX URANIUM (OTC)',
        pinyinAbbr: 'GOVIEX URANIUM (OTC)',
        aliases: [],
        market: 'US',
        assetType: 'stock',
        active: true,
        popularity: 100,
      },
    ];

    render(<PaletteHarness />);

    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'VXX' } });

    expect(screen.getByText('前往首页分析 VXX')).toBeInTheDocument();
    expect(screen.getByText('EVXXF')).toBeInTheDocument();
    expect(screen.getByText('GVXXF')).toBeInTheDocument();

    // Pressing Enter without moving selection must jump to VXX, not EVXXF.
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(screen.getByTestId('current-route')).toHaveTextContent('/?stock=VXX');
  });
});
