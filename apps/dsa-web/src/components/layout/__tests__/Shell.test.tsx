import { createPortal } from 'react-dom';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { ThemeProvider } from '../../theme/ThemeProvider';
import { Shell } from '../Shell';

const mockLogout = vi.fn().mockResolvedValue(undefined);

vi.mock('../../../contexts/AuthContext', () => ({
  useAuth: () => ({
    authEnabled: true,
    logout: mockLogout,
  }),
}));

vi.mock('../../../stores/agentChatStore', () => ({
  useAgentChatStore: (selector: (state: { completionBadge: boolean }) => unknown) =>
    selector({ completionBadge: true }),
}));

vi.mock('../../../hooks/useStockIndex', () => ({
  useStockIndex: () => ({
    index: [],
    loading: false,
    error: null,
    fallback: true,
    loaded: false,
  }),
}));

beforeAll(() => {
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    value: vi.fn().mockImplementation((query: string) => ({
      matches: query === '(prefers-color-scheme: dark)',
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
});

function makeRect({
  top,
  bottom,
  left = 0,
  right = 400,
}: {
  top: number;
  bottom: number;
  left?: number;
  right?: number;
}): DOMRect {
  const width = right - left;
  const height = bottom - top;
  return {
    x: left,
    y: top,
    top,
    bottom,
    left,
    right,
    width,
    height,
    toJSON: () => ({ x: left, y: top, top, bottom, left, right, width, height }),
  } as DOMRect;
}

describe('Shell', () => {
  const originalScrollYDescriptor = Object.getOwnPropertyDescriptor(window, 'scrollY');
  const originalScrollBy = window.scrollBy;

  const setWindowScrollY = (value: number) => {
    Object.defineProperty(window, 'scrollY', {
      configurable: true,
      writable: true,
      value,
    });
  };

  afterEach(() => {
    delete (window as { dsaDesktop?: unknown }).dsaDesktop;
    if (originalScrollYDescriptor) {
      Object.defineProperty(window, 'scrollY', originalScrollYDescriptor);
    } else {
      Object.defineProperty(window, 'scrollY', {
        configurable: true,
        writable: true,
        value: 0,
      });
    }
    window.scrollBy = originalScrollBy;
    vi.restoreAllMocks();
  });
  it('closes the mobile navigation drawer after choosing a route', () => {
    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ThemeProvider>
          <Shell>
            <div>page content</div>
          </Shell>
        </ThemeProvider>
      </MemoryRouter>
    );

    expect(screen.queryByRole('dialog', { name: '导航菜单' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '打开导航菜单' }));

    const drawer = screen.getByRole('dialog', { name: '导航菜单' });
    fireEvent.click(within(drawer).getByRole('link', { name: '回测' }));

    expect(drawer).not.toBeInTheDocument();
    expect(screen.getByRole('link', { name: '回测' })).toHaveAttribute('aria-current', 'page');
  });

  it('hides the desktop update entry outside Electron runtime', () => {
    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ThemeProvider>
          <Shell>
            <div>page content</div>
          </Shell>
        </ThemeProvider>
      </MemoryRouter>
    );

    expect(screen.queryByRole('button', { name: '桌面端更新' })).not.toBeInTheDocument();
  });

  it('shows the desktop update entry in Electron runtime', async () => {
    (window as { dsaDesktop?: unknown }).dsaDesktop = {
      version: '3.30.0',
      getUpdateState: vi.fn().mockResolvedValue({ status: 'idle', currentVersion: '3.30.0' }),
      checkForUpdates: vi.fn(),
      openReleasePage: vi.fn(),
      onUpdateStateChange: vi.fn(() => () => undefined),
    };

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ThemeProvider>
          <Shell>
            <div>page content</div>
          </Shell>
        </ThemeProvider>
      </MemoryRouter>
    );

    expect(await screen.findByRole('button', { name: '桌面端更新' })).toBeInTheDocument();
  });

  it('renders the top utility bar in sticky column flow above main instead of a fixed overlay', () => {
    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ThemeProvider>
          <Shell>
            <div data-testid="page-body">page content</div>
          </Shell>
        </ThemeProvider>
      </MemoryRouter>
    );

    const utilityBar = screen.getByTestId('shell-utility-bar');
    const main = screen.getByRole('main');
    const quickJump = within(utilityBar).getByRole('button', { name: '打开全局快捷命令面板 (Ctrl/Cmd+K)' });

    expect(utilityBar.tagName).toBe('HEADER');
    expect(utilityBar.className).toContain('sticky');
    expect(utilityBar.className).toContain('top-0');
    expect(utilityBar.className).not.toContain('fixed');
    expect(utilityBar.className).not.toContain('inset-x-0');
    expect(utilityBar.parentElement).toBe(main.parentElement);
    expect(
      utilityBar.compareDocumentPosition(main) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(main.className).not.toContain('pt-14');
    expect(main.className).not.toContain('lg:pt-10');
    expect(quickJump).toBeInTheDocument();
  });

  it('opens the command palette from the quick-jump trigger and marks shell content inert', () => {
    render(
      <MemoryRouter initialEntries={['/']}>
        <ThemeProvider>
          <Shell>
            <div>page content</div>
          </Shell>
        </ThemeProvider>
      </MemoryRouter>
    );

    const utilityBar = screen.getByTestId('shell-utility-bar');
    const shellContentWrapper = utilityBar.closest('[class*="min-h-screen"][class*="bg-background"]');
    expect(shellContentWrapper).not.toBeNull();
    expect(shellContentWrapper).not.toHaveAttribute('aria-hidden');

    fireEvent.click(within(utilityBar).getByRole('button', { name: '打开全局快捷命令面板 (Ctrl/Cmd+K)' }));

    expect(screen.getByRole('dialog', { name: '快捷跳转' })).toBeInTheDocument();
    expect(shellContentWrapper).toHaveAttribute('aria-hidden', 'true');
    expect(shellContentWrapper).toHaveAttribute('inert');

    fireEvent.keyDown(window, { key: 'Escape' });

    expect(screen.queryByRole('dialog', { name: '快捷跳转' })).not.toBeInTheDocument();
    expect(shellContentWrapper).not.toHaveAttribute('aria-hidden');
    expect(shellContentWrapper).not.toHaveAttribute('inert');
  });

  it('scrolls window upward when keyboard focus lands on an element obscured by the sticky utility bar', () => {
    const scrollByMock = vi.fn();
    window.scrollBy = scrollByMock;
    setWindowScrollY(180);

    render(
      <MemoryRouter initialEntries={['/settings']}>
        <ThemeProvider>
          <Shell>
            <div>
              <input aria-label="settings search" type="search" />
              <input aria-label="partially occluded input" type="text" />
              <input aria-label="visible input" type="text" />
              <input aria-label="offscreen preventScroll input" type="text" />
            </div>
          </Shell>
        </ThemeProvider>
      </MemoryRouter>,
    );

    const utilityBar = screen.getByTestId('shell-utility-bar');
    vi.spyOn(utilityBar, 'getBoundingClientRect').mockReturnValue(makeRect({ top: 0, bottom: 56, right: 1100 }));

    // Fully inside [0, 56px] behind the sticky utility bar (WCAG 2.2 F110 Shift+Tab scenario)
    const searchInput = screen.getByRole('searchbox', { name: 'settings search' });
    vi.spyOn(searchInput, 'getBoundingClientRect').mockReturnValue(makeRect({ top: 10, bottom: 42 }));
    searchInput.focus();
    expect(scrollByMock).toHaveBeenCalledTimes(1);
    expect(scrollByMock).toHaveBeenCalledWith(0, -54);

    // Partially obscured by the sticky utility bar
    scrollByMock.mockClear();
    const partialInput = screen.getByRole('textbox', { name: 'partially occluded input' });
    vi.spyOn(partialInput, 'getBoundingClientRect').mockReturnValue(makeRect({ top: 40, bottom: 72 }));
    fireEvent.focus(partialInput);
    expect(scrollByMock).toHaveBeenCalledTimes(1);
    expect(scrollByMock).toHaveBeenCalledWith(0, -24);

    // Already clear below barBottom + 8px clearance -> no-op
    scrollByMock.mockClear();
    const visibleInput = screen.getByRole('textbox', { name: 'visible input' });
    vi.spyOn(visibleInput, 'getBoundingClientRect').mockReturnValue(makeRect({ top: 64, bottom: 96 }));
    visibleInput.focus();
    expect(scrollByMock).not.toHaveBeenCalled();

    // Completely offscreen above viewport (e.g. preventScroll) -> no-op
    scrollByMock.mockClear();
    const offscreenInput = screen.getByRole('textbox', { name: 'offscreen preventScroll input' });
    vi.spyOn(offscreenInput, 'getBoundingClientRect').mockReturnValue(makeRect({ top: -100, bottom: -68 }));
    offscreenInput.focus();
    expect(scrollByMock).not.toHaveBeenCalled();

    // Clamps upward scroll delta to available window.scrollY
    scrollByMock.mockClear();
    setWindowScrollY(20);
    searchInput.blur();
    searchInput.focus();
    expect(scrollByMock).toHaveBeenCalledWith(0, -20);
  });

  it('skips focus-reveal scroll at top of page, during pointer presses, and inside dialogs, sticky/fixed subtrees, portals, or inner scrollers', () => {
    const scrollByMock = vi.fn();
    window.scrollBy = scrollByMock;

    const PortalButton = () =>
      createPortal(
        <button type="button">portaled button</button>,
        document.body,
      );

    render(
      <MemoryRouter initialEntries={['/settings']}>
        <ThemeProvider>
          <Shell>
            <div>
              <input aria-label="main occluded input" type="search" />
              <div role="dialog" aria-modal="true">
                <button type="button">dialog button</button>
              </div>
              <aside style={{ position: 'sticky' }}>
                <button type="button">sticky sidebar button</button>
              </aside>
              <div style={{ position: 'fixed' }}>
                <button type="button">fixed drawer button</button>
              </div>
              <div data-testid="inner-scroller" style={{ overflowY: 'auto' }}>
                <button type="button">inner scroller button</button>
              </div>
              <PortalButton />
            </div>
          </Shell>
        </ThemeProvider>
      </MemoryRouter>,
    );

    const utilityBar = screen.getByTestId('shell-utility-bar');
    vi.spyOn(utilityBar, 'getBoundingClientRect').mockReturnValue(makeRect({ top: 0, bottom: 56, right: 1100 }));

    const mainInput = screen.getByRole('searchbox', { name: 'main occluded input' });
    vi.spyOn(mainInput, 'getBoundingClientRect').mockReturnValue(makeRect({ top: 12, bottom: 44 }));

    // 1. At window.scrollY === 0 (e.g. HomePage / ChatPage) -> no-op
    setWindowScrollY(0);
    mainInput.focus();
    expect(scrollByMock).not.toHaveBeenCalled();

    // 2. While pointer button is pressed -> do not shift target mid-click
    setWindowScrollY(160);
    mainInput.blur();
    fireEvent.pointerDown(window);
    mainInput.focus();
    expect(scrollByMock).not.toHaveBeenCalled();

    // After keydown (e.g. Shift+Tab), focus reveal is active again
    mainInput.blur();
    fireEvent.keyDown(window, { key: 'Tab', shiftKey: true });
    mainInput.focus();
    expect(scrollByMock).toHaveBeenCalledWith(0, -52);

    // 3. Dialog, sticky sidebar, fixed overlay, portal, and inner vertical scroller -> no-op
    scrollByMock.mockClear();
    const dialogButton = screen.getByRole('button', { name: 'dialog button' });
    const stickyButton = screen.getByRole('button', { name: 'sticky sidebar button' });
    const fixedButton = screen.getByRole('button', { name: 'fixed drawer button' });
    const portaledButton = screen.getByRole('button', { name: 'portaled button' });
    const innerScroller = screen.getByTestId('inner-scroller');
    const innerScrollerButton = screen.getByRole('button', { name: 'inner scroller button' });

    Object.defineProperty(innerScroller, 'scrollHeight', { configurable: true, value: 600 });
    Object.defineProperty(innerScroller, 'clientHeight', { configurable: true, value: 240 });
    vi.spyOn(innerScroller, 'getBoundingClientRect').mockReturnValue(makeRect({ top: 80, bottom: 320 }));

    for (const el of [dialogButton, stickyButton, fixedButton, portaledButton, innerScrollerButton]) {
      vi.spyOn(el, 'getBoundingClientRect').mockReturnValue(makeRect({ top: 12, bottom: 44 }));
      el.focus();
    }

    expect(scrollByMock).not.toHaveBeenCalled();
  });
});
