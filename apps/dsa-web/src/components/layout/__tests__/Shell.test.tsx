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

describe('Shell', () => {
  afterEach(() => {
    delete (window as { dsaDesktop?: unknown }).dsaDesktop;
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
});
