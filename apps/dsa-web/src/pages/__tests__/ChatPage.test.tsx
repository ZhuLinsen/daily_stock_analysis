import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { StrictMode, useState } from 'react';
import { createMemoryRouter, MemoryRouter, RouterProvider } from 'react-router-dom';
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { createParsedApiError } from '../../api/error';
import { UiLanguageProvider, useUiLanguage } from '../../contexts/UiLanguageContext';
import { historyApi } from '../../api/history';
import { chatgptApi } from '../../api/chatgpt';
import { useChatGPTStore } from '../../stores/chatgptStore';
import { agentApi, type ActiveStockContext } from '../../api/agent';
import type { Message, ProgressStep } from '../../stores/agentChatStore';
import type { StockIndexItem } from '../../types/stockIndex';
import { UI_LANGUAGE_STORAGE_KEY } from '../../utils/uiLanguage';
import ChatPage from '../ChatPage';
import { extractStockCodeFromMessage, extractStockCodesFromMessage } from '../../utils/chatStockCode';

function createDeferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const {
  mockGetSkills,
  mockGetStatus,
  mockDeleteChatSession,
  mockSendChat,
  mockGetSystemConfig,
  mockUpdateSystemConfig,
  mockGetWatchlist,
  mockAddToWatchlist,
  mockRemoveFromWatchlist,
  mockDownloadSession,
  mockFormatSessionAsMarkdown,
  mockFormatSessionForNotification,
  mockStockIndex,
  mockStockIndexState,
} = vi.hoisted(() => {
  const mockStockIndex = [
    { canonicalCode: '600519.SH', displayCode: '600519', nameZh: '贵州茅台', aliases: ['茅台'], market: 'CN', assetType: 'stock', active: true },
    { canonicalCode: '300750.SZ', displayCode: '300750', nameZh: '宁德时代', aliases: [], market: 'CN', assetType: 'stock', active: true },
    { canonicalCode: '000001.SZ', displayCode: '000001', nameZh: '平安银行', aliases: [], market: 'CN', assetType: 'stock', active: true },
    { canonicalCode: 'BABA', displayCode: 'BABA', nameZh: '阿里巴巴', aliases: [], market: 'US', assetType: 'stock', active: true },
    { canonicalCode: '09988.HK', displayCode: '09988', nameZh: '阿里巴巴', aliases: [], market: 'HK', assetType: 'stock', active: true },
    { canonicalCode: 'sh000001', displayCode: 'sh000001', nameZh: '上证指数', aliases: ['000001.SH'], market: 'CN', assetType: 'index', active: true },
    { canonicalCode: 'sh000016', displayCode: 'sh000016', nameZh: '上证50', aliases: ['000016.SH'], market: 'CN', assetType: 'index', active: true },
    { canonicalCode: 'sz399001', displayCode: 'sz399001', nameZh: '深证成指', aliases: ['399001.SZ'], market: 'CN', assetType: 'index', active: true },
    { canonicalCode: 'sh000300', displayCode: 'sh000300', nameZh: '沪深300', aliases: ['sz399300', '399300.SZ', '000300.SH', '000300.CSI'], market: 'CN', assetType: 'index', active: true },
    { canonicalCode: 'csi930955', displayCode: '930955.CSI', nameZh: '红利低波100', aliases: [], market: 'CN', assetType: 'index', active: true },
  ];
  return {
    mockGetSkills: vi.fn(),
    mockGetStatus: vi.fn(),
    mockDeleteChatSession: vi.fn(),
    mockSendChat: vi.fn(),
    mockGetSystemConfig: vi.fn(),
    mockUpdateSystemConfig: vi.fn(),
    mockGetWatchlist: vi.fn(),
    mockAddToWatchlist: vi.fn(),
    mockRemoveFromWatchlist: vi.fn(),
    mockDownloadSession: vi.fn(),
    mockFormatSessionAsMarkdown: vi.fn(),
    mockFormatSessionForNotification: vi.fn(),
    mockStockIndex,
    // Mutable registry-load state for the async window shared by every backend.
    mockStockIndexState: {
      index: mockStockIndex,
      loading: false,
      error: null as Error | null,
      fallback: false,
      loaded: true,
    },
  };
});

const mockLoadSessions = vi.fn();
const mockLoadInitialSession = vi.fn();
const mockSwitchSession = vi.fn();
const mockStartStream = vi.fn();
const mockStopStream = vi.fn();
const mockRefreshSession = vi.fn();
const mockClearCompletionBadge = vi.fn();
const mockStartNewChat = vi.fn();

const mockStoreState = {
  messages: [] as Message[],
  selectedSkillIds: null as string[] | null,
  activeStockContext: null as ActiveStockContext | null,
  stateContract: 'unbound' as 'unbound' | 'authoritative' | 'legacy',
  loading: false,
  progressSteps: [] as ProgressStep[],
  sessionId: 'session-1',
  sessions: [
    {
      session_id: 'session-1',
      title: '请简要分析 600519',
      message_count: 2,
      created_at: '2026-03-15T09:00:00Z',
      last_active: '2026-03-15T09:05:00Z',
    },
  ],
  sessionsLoading: false,
  chatError: null as ReturnType<typeof createParsedApiError> | null,
  terminalStatus: null as 'timeout' | null,
  loadSessions: mockLoadSessions,
  loadInitialSession: mockLoadInitialSession,
  switchSession: mockSwitchSession,
  stopStream: mockStopStream,
  refreshSession: mockRefreshSession,
  startStream: mockStartStream,
  clearCompletionBadge: mockClearCompletionBadge,
};

vi.mock('../../api/agent', () => ({
  agentApi: {
    getSkills: mockGetSkills,
    getStatus: mockGetStatus,
    getChatSessionMessages: async (session_id: string, opts: { chatgpt_connection_id: string }) => ({
      session_id, chatgpt_preview: { connection_id: opts.chatgpt_connection_id, snapshot_id: 'preview-' + opts.chatgpt_connection_id,
        account_label: 'Account ' + opts.chatgpt_connection_id, messages: [{ message_id: '61', role: 'assistant', content: '已收盘，成交量下降。' }], stock: null },
    }),
    deleteChatSession: mockDeleteChatSession,
    sendChat: mockSendChat,
  },
}));

vi.mock('../../api/systemConfig', () => ({
  systemConfigApi: {
    getConfig: mockGetSystemConfig,
    update: mockUpdateSystemConfig,
    getWatchlist: mockGetWatchlist,
    addToWatchlist: mockAddToWatchlist,
    removeFromWatchlist: mockRemoveFromWatchlist,
  },
}));

vi.mock('../../utils/chatExport', () => ({
  downloadSession: mockDownloadSession,
  formatSessionAsMarkdown: mockFormatSessionAsMarkdown,
  formatSessionForNotification: mockFormatSessionForNotification,
}));

vi.mock('../../api/history', () => ({
  historyApi: {
    getDetail: vi.fn().mockResolvedValue({}),
  },
}));

vi.mock('../../hooks/useStockIndex', () => ({
  useStockIndex: () => ({
    index: mockStockIndexState.index,
    loading: mockStockIndexState.loading,
    error: mockStockIndexState.error,
    fallback: mockStockIndexState.fallback,
    loaded: mockStockIndexState.loaded,
  }),
}));

vi.mock('../../stores/agentChatStore', () => {
  type MockStore = typeof mockStoreState & {
    setSelectedSkillIds: (skillIds: string[]) => void;
  };
  const useAgentChatStore = (
    selector?: (state: MockStore) => unknown
  ) => {
    const [selectedSkillIds, setSelectedSkillIdsState] = useState(
      mockStoreState.selectedSkillIds,
    );
    const state: MockStore = {
      ...mockStoreState,
      selectedSkillIds,
      setSelectedSkillIds: (skillIds) => {
        setSelectedSkillIdsState(skillIds);
      },
    };
    return typeof selector === 'function' ? selector(state) : state;
  };

  useAgentChatStore.getState = () => ({
    startNewChat: mockStartNewChat,
    chatError: mockStoreState.chatError,
  });

  return { useAgentChatStore };
});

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

  Object.defineProperty(window, 'requestAnimationFrame', {
    writable: true,
    value: (callback: FrameRequestCallback) => window.setTimeout(() => callback(0), 0),
  });

  Object.defineProperty(window, 'cancelAnimationFrame', {
    writable: true,
    value: (handle: number) => window.clearTimeout(handle),
  });

  Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', {
    writable: true,
    value: vi.fn(),
  });
});

beforeEach(() => {
  vi.clearAllMocks();
  window.localStorage.removeItem(UI_LANGUAGE_STORAGE_KEY);
  mockGetStatus.mockReset();
  mockStoreState.messages = [];
  mockStoreState.activeStockContext = null;
  mockStoreState.stateContract = 'unbound';
  mockStoreState.selectedSkillIds = null;
  mockStoreState.loading = false;
  mockStoreState.progressSteps = [];
  mockStoreState.chatError = null;
  mockStoreState.terminalStatus = null;
  mockStoreState.sessionsLoading = false;
  mockStoreState.sessionId = 'session-1';
  mockStoreState.sessions = [
    {
      session_id: 'session-1',
      title: '请简要分析 600519',
      message_count: 2,
      created_at: '2026-03-15T09:00:00Z',
      last_active: '2026-03-15T09:05:00Z',
    },
  ];
  mockGetSkills.mockResolvedValue({
    skills: [
      { id: 'bull_trend', name: '趋势分析', description: '测试技能' },
    ],
    default_skill_id: 'bull_trend',
  });
  mockGetStatus.mockResolvedValue({
    backend: 'litellm',
    available: true,
    experimental: false,
    errorCode: null,
    message: null,
  });
  mockStartStream.mockImplementation(async (_payload, meta) => {
    meta?.onAccepted?.({
      type: 'accepted',
      backend: 'litellm',
      request_id: 'request-test',
      session_id: 'session-1',
    });
  });
  mockDeleteChatSession.mockResolvedValue(undefined);
  mockSendChat.mockResolvedValue({ success: true });
  mockGetWatchlist.mockResolvedValue([]);
  mockGetSystemConfig.mockResolvedValue({
    configVersion: 'cfg-v1',
    maskToken: 'mask-token',
    items: [
      {
        key: 'AGENT_CONTEXT_COMPRESSION_ENABLED',
        value: 'false',
        rawValueExists: true,
        isMasked: false,
      },
    ],
  });
  mockUpdateSystemConfig.mockResolvedValue({
    success: true,
    configVersion: 'cfg-v2',
    appliedCount: 1,
    skippedMaskedCount: 0,
    reloadTriggered: true,
    updatedKeys: ['AGENT_CONTEXT_COMPRESSION_ENABLED'],
    warnings: [],
  });
  mockDownloadSession.mockImplementation(() => {});
  mockFormatSessionAsMarkdown.mockReturnValue('# exported session');
  mockFormatSessionForNotification.mockReturnValue('# exported session');
  mockStockIndexState.index = mockStockIndex;
  mockStockIndexState.loading = false;
  mockStockIndexState.error = null;
  mockStockIndexState.fallback = false;
  mockStockIndexState.loaded = true;
});

describe('ChatPage', () => {

  it('keeps the existing waiting state for LiteLLM without offering a false stop', async () => {
    mockStoreState.loading = true;

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>,
    );

    expect(await screen.findByRole('button', { name: '处理中...' })).toBeDisabled();
    expect(screen.queryByRole('button', { name: '停止分析' })).not.toBeInTheDocument();
    expect(mockStopStream).not.toHaveBeenCalled();
  });

  it('finishes the compatibility check when React Strict Mode remounts effects', async () => {
    render(
      <StrictMode>
        <MemoryRouter initialEntries={['/chat']}>
          <ChatPage />
        </MemoryRouter>
      </StrictMode>,
    );

    await waitFor(() => expect(screen.getByPlaceholderText(/分析 600519/)).toBeEnabled());
    expect(screen.queryByText('正在确认问股运行环境')).not.toBeInTheDocument();
  });

  it('preserves the draft and disables sending while the compatibility check is pending', async () => {
    const status = createDeferred<{
      backend: string;
      available: boolean;
      experimental: boolean;
      errorCode: null;
      message: null;
    }>();
    mockGetStatus.mockReturnValueOnce(status.promise);

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>,
    );

    expect(await screen.findByText('正在确认问股运行环境')).toBeInTheDocument();
    const input = screen.getByPlaceholderText(/分析 600519/);
    expect(input).toBeDisabled();
    expect(screen.getByRole('button', { name: '分析比亚迪趋势' })).toBeDisabled();
    expect(screen.getByText(/不会调用模型或读取股票数据/)).toBeInTheDocument();
    status.resolve({
      backend: 'litellm',
      available: true,
      experimental: false,
      errorCode: null,
      message: null,
    });

    await waitFor(() => expect(input).toBeEnabled());
    expect(screen.getByRole('button', { name: '分析比亚迪趋势' })).toBeEnabled();
    expect(mockGetStatus).toHaveBeenCalledTimes(1);
  });

  it('blocks sending only when backend status confirms unavailability and links to Agent settings', async () => {
    mockGetStatus.mockResolvedValueOnce({
      backend: 'codex_app_server',
      available: false,
      experimental: false,
      errorCode: 'backend_removed',
      message: 'Codex App Server has been removed',
    });
    const router = createMemoryRouter(
      [
        { path: '/chat', element: <ChatPage /> },
        { path: '/settings', element: <div>Agent settings destination</div> },
      ],
      { initialEntries: ['/chat'] },
    );
    render(<RouterProvider router={router} />);

    const input = await screen.findByPlaceholderText(/分析 600519/);
    const settingsButton = await screen.findByRole('button', { name: '前往 Agent 设置' });
    expect(input).toBeDisabled();
    fireEvent.click(settingsButton);
    expect(await screen.findByText('Agent settings destination')).toBeInTheDocument();
    // React Router v7 applies navigations asynchronously; waitFor keeps the
    // assertion in an act-wrapped retry loop instead of reading a stale router state.
    await waitFor(() => {
      expect(router.state.location.search).toBe('?category=agent');
    });
  });

  it('keeps sending disabled when backend status cannot be established', async () => {
    mockGetStatus.mockRejectedValueOnce(new Error('temporary status failure'));
    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>,
    );

    expect(await screen.findByText('暂时无法读取问股运行状态')).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/分析 600519/)).toBeDisabled();
    expect(mockGetStatus).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: '重新检查' }));
    await waitFor(() => expect(screen.getByPlaceholderText(/分析 600519/)).toBeEnabled());
    expect(mockGetStatus).toHaveBeenCalledTimes(2);
  });

  it('keeps the draft until the server accepts the turn', async () => {
    const stream = createDeferred<void>();
    let onAccepted: ((event: {
      type: 'accepted';
      backend: 'litellm';
      request_id: string;
      session_id: string;
    }) => void) | undefined;
    mockStartStream.mockImplementationOnce(async (_payload, meta) => {
      onAccepted = meta?.onAccepted;
      await stream.promise;
    });

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>,
    );

    const input = await screen.findByPlaceholderText(/分析 600519/);
    fireEvent.change(input, { target: { value: '分析 AAPL' } });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await waitFor(() => expect(mockStartStream).toHaveBeenCalledTimes(1));

    expect(input).toHaveValue('分析 AAPL');
    expect(onAccepted).toBeTypeOf('function');
    act(() => {
      onAccepted?.({
        type: 'accepted',
        backend: 'litellm',
        request_id: 'request-accepted',
        session_id: 'session-1',
      });
    });
    expect(input).toHaveValue('');

    stream.resolve();
    await act(async () => {
      await stream.promise;
    });
  });

  it.each(['litellm'] as const)(
    'delegates code and name resolution to the server under %s, without waiting for a client registry',
    async (backend) => {
      mockGetStatus.mockResolvedValueOnce({ backend, available: true, experimental: false, errorCode: null, message: null });
      mockStockIndexState.index = [];
      mockStockIndexState.loading = true;
      render(<MemoryRouter initialEntries={['/chat']}><ChatPage /></MemoryRouter>);
      const input = await screen.findByPlaceholderText(/分析 600519/);
      for (const message of ['分析上证指数', '分析 005930.KS', '换成 000001', '比较 sh000001 和 000001']) {
        fireEvent.change(input, { target: { value: message } });
        fireEvent.click(screen.getByRole('button', { name: '发送' }));
        await waitFor(() => expect(mockStartStream).toHaveBeenLastCalledWith(
          expect.objectContaining({ message, context: undefined }), expect.anything()));
      }
      expect(screen.getByLabelText('当前讨论对象')).toHaveTextContent('未确认');
    },
  );

  it.each([
    ['sh000001', 'index', '上证指数'],
    ['000001', 'stock', '平安银行'],
    ['005930.KS', 'stock', '三星电子'],
  ] as const)('shows the accepted server identity %s and uses its type for watchlist eligibility', async (code, type, name) => {
    mockStoreState.stateContract = 'authoritative';
    mockStoreState.activeStockContext = {
      stock_code: code, canonical_id: code, stock_name: name, asset_type: type,
    };
    mockStockIndexState.index = [];
    mockStockIndexState.loading = true;
    render(<MemoryRouter initialEntries={['/chat']}><ChatPage /></MemoryRouter>);
    expect(await screen.findByLabelText('当前讨论对象')).toHaveTextContent(name);
    if (type === 'index') expect(screen.queryByText('加入自选')).not.toBeInTheDocument();
    else expect(await screen.findByText('加入自选')).toBeInTheDocument();
    fireEvent.change(screen.getByPlaceholderText(/分析 600519/), { target: { value: '风险呢' } });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await waitFor(() => expect(mockStartStream).toHaveBeenLastCalledWith(
      expect.objectContaining({ message: '风险呢', context: undefined }), expect.anything()));
  });

  it('keeps input and explicit Skill draft on an acceptance conflict and provides manual refresh, not auto resend', async () => {
    mockStoreState.chatError = createParsedApiError({
      title: '会话已更新', message: '请刷新会话后重试', code: 'session_state_conflict', category: 'http_error',
    });
    mockStartStream.mockImplementationOnce(async () => undefined);
    render(<MemoryRouter initialEntries={['/chat']}><ChatPage /></MemoryRouter>);
    const input = await screen.findByPlaceholderText(/分析 600519/);
    fireEvent.change(input, { target: { value: '风险呢' } });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await waitFor(() => expect(mockStartStream).toHaveBeenCalledTimes(1));
    expect(input).toHaveValue('风险呢');
    fireEvent.click(screen.getByRole('button', { name: /刷新会话/ }));
    expect(mockRefreshSession).toHaveBeenCalledTimes(1);
    expect(input).toHaveValue('风险呢');
    expect(mockStartStream).toHaveBeenCalledTimes(1);
  });

  it('keeps the draft after backend_removed and links to settings without resending', async () => {
    mockStoreState.chatError = createParsedApiError({ title: 'Removed', message: 'Codex App Server 已移除',
      code: 'backend_removed', status: 400, category: 'http_error' });
    mockStartStream.mockImplementationOnce(async () => undefined);
    render(<MemoryRouter initialEntries={['/chat']}><ChatPage /></MemoryRouter>);
    const input = await screen.findByPlaceholderText(/分析 600519/);
    fireEvent.change(input, { target: { value: '风险呢' } });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await waitFor(() => expect(mockStartStream).toHaveBeenCalledTimes(1));
    expect(input).toHaveValue('风险呢');
    expect(screen.getByRole('button', { name: '前往 Agent 设置' })).toBeInTheDocument();
    expect(mockStartStream).toHaveBeenCalledTimes(1);
  });

  it('can display a historical Codex backend label without enabling that backend', async () => {
    mockStoreState.messages = [{ id: 'historical', role: 'assistant', content: '历史回答', backend: 'codex_app_server' }];
    render(<MemoryRouter initialEntries={['/chat']}><ChatPage /></MemoryRouter>);
    expect(await screen.findByText('Codex Agent · 历史记录')).toBeInTheDocument();
    expect(screen.getByText('历史回答')).toBeInTheDocument();
    expect(mockStartStream).not.toHaveBeenCalled();
  });

  it('renders authoritative object and manual conflict refresh in English', async () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');
    mockStoreState.activeStockContext = { stock_code: '005930.KS', canonical_id: '005930.KS',
      stock_name: 'Samsung', asset_type: 'stock' };
    mockStoreState.chatError = createParsedApiError({ title: 'Session changed', message: 'Refresh',
      code: 'session_state_conflict', category: 'http_error' });
    render(<UiLanguageProvider><MemoryRouter initialEntries={['/chat']}><ChatPage /></MemoryRouter></UiLanguageProvider>);
    expect(await screen.findByLabelText('Current discussion object')).toHaveTextContent('Discussing: Samsung · 005930.KS');
    expect(screen.getByRole('button', { name: 'Refresh session (keep your draft and retry)' })).toBeInTheDocument();
  });

  it('renders the new Codex status copy in English when the UI language is English', async () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');
    mockGetStatus.mockResolvedValueOnce({
      backend: 'codex_app_server',
      available: false,
      experimental: false,
      errorCode: 'backend_removed',
      message: 'Codex App Server has been removed',
    });

    render(
      <UiLanguageProvider>
        <MemoryRouter initialEntries={['/chat']}>
          <ChatPage />
        </MemoryRouter>
      </UiLanguageProvider>,
    );

    expect(await screen.findByText('Codex App Server (removed)')).toBeInTheDocument();
    expect(screen.getByText('The Codex App Server Chat backend has been removed. Choose Auto or Default model and save, then configure the required model source. Standalone Codex CLI reports are unaffected.')).toBeInTheDocument();
    expect(screen.queryByText(/当前不可用|前往 Agent 设置检查/)).not.toBeInTheDocument();
  });

  it('renders status-read failure copy in English', async () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');
    mockGetStatus.mockRejectedValueOnce(new Error('temporary status failure'));

    render(
      <UiLanguageProvider>
        <MemoryRouter initialEntries={['/chat']}>
          <ChatPage />
        </MemoryRouter>
      </UiLanguageProvider>,
    );

    expect(await screen.findByText('Ask-stock status is temporarily unavailable')).toBeInTheDocument();
    expect(screen.getByText('The ask-stock runtime cannot be confirmed, so sending is paused. You can check again manually; your question will be preserved.')).toBeInTheDocument();
    expect(screen.queryByText('暂时无法读取问股运行状态')).not.toBeInTheDocument();
  });

  it('renders a fixed workspace shell with independent session and message viewports', async () => {
    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    expect(await screen.findByTestId('chat-workspace')).toBeInTheDocument();
    expect(screen.getByTestId('chat-session-list-scroll')).toBeInTheDocument();
    expect(screen.getByTestId('chat-message-scroll')).toBeInTheDocument();
    expect(mockLoadInitialSession).toHaveBeenCalled();
    expect(mockClearCompletionBadge).toHaveBeenCalled();
  });

  it('loads and saves the global context compression setting from the chat input area', async () => {
    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    const compressionToggle = await screen.findByRole('checkbox', { name: /上下文压缩/ });

    await waitFor(() => {
      expect(compressionToggle).not.toBeDisabled();
    });

    expect(compressionToggle).not.toBeChecked();

    fireEvent.click(compressionToggle);

    await waitFor(() => {
      expect(mockUpdateSystemConfig).toHaveBeenCalledWith({
        configVersion: 'cfg-v1',
        maskToken: 'mask-token',
        reloadNow: true,
        items: [
          {
            key: 'AGENT_CONTEXT_COMPRESSION_ENABLED',
            value: 'true',
          },
        ],
      });
    });

    expect(compressionToggle).toBeChecked();
    expect(screen.getByText('已启用')).toBeInTheDocument();
  });

  it('rolls back the context compression switch when saving fails', async () => {
    mockGetSystemConfig.mockResolvedValue({
      configVersion: 'cfg-v1',
      maskToken: 'mask-token',
      items: [
        {
          key: 'AGENT_CONTEXT_COMPRESSION_ENABLED',
          value: 'true',
          rawValueExists: true,
          isMasked: false,
        },
      ],
    });
    mockUpdateSystemConfig.mockRejectedValue(
      createParsedApiError({
        title: '保存失败',
        message: '配置服务不可用',
        category: 'unknown',
      }),
    );

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    const compressionToggle = await screen.findByRole('checkbox', { name: /上下文压缩/ });

    await waitFor(() => {
      expect(compressionToggle).toBeChecked();
      expect(compressionToggle).not.toBeDisabled();
    });

    fireEvent.click(compressionToggle);

    await waitFor(() => {
      expect(mockUpdateSystemConfig).toHaveBeenCalledWith(expect.objectContaining({
        items: [
          {
            key: 'AGENT_CONTEXT_COMPRESSION_ENABLED',
            value: 'false',
          },
        ],
      }));
      expect(compressionToggle).toBeChecked();
    });
    expect(screen.getByText('配置服务不可用')).toBeInTheDocument();
  });

  it('does not switch when clicking the current session card', async () => {
    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    const sessionCard = await screen.findByRole('button', {
      name: /切换到对话 请简要分析 600519/,
    });

    fireEvent.click(sessionCard);
    expect(mockSwitchSession).not.toHaveBeenCalled();
    expect(sessionCard).toHaveAttribute('aria-current', 'page');
  });

  it('renders a separate delete button for each session and opens confirmation without switching', async () => {
    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    const deleteButton = await screen.findByRole('button', {
      name: /删除对话 请简要分析 600519/,
    });

    fireEvent.click(deleteButton);

    expect(mockSwitchSession).not.toHaveBeenCalled();
    expect(await screen.findByText('删除后，该对话将不可恢复，确认删除吗？')).toBeInTheDocument();
  });

  it('hides header actions when there are no messages', async () => {
    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    expect(await screen.findByRole('heading', { name: '问股' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '导出会话' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '发送到已配置的通知机器人/邮箱' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '历史对话' })).toBeInTheDocument();
  });

  it('exports the current session from the header action', async () => {
    mockStoreState.messages = [
      { id: 'user-1', role: 'user', content: '请分析 600519' },
      { id: 'assistant-1', role: 'assistant', content: '趋势偏强', skillName: '趋势分析' },
    ];

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    fireEvent.click(await screen.findByRole('button', { name: '导出会话为 Markdown 文件' }));

    expect(mockDownloadSession).toHaveBeenCalledWith(mockStoreState.messages, 'zh', expect.any(Array));
    expect(mockFormatSessionAsMarkdown).not.toHaveBeenCalled();
    expect(mockFormatSessionForNotification).not.toHaveBeenCalled();
  });

  it('renders assistant skill labels with shared badge semantics', async () => {
    mockStoreState.messages = [
      { id: 'assistant-1', role: 'assistant', content: '趋势偏强', skillName: '趋势分析' },
    ];

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    const skillBadge = await screen.findByLabelText('技能 趋势分析');
    expect(skillBadge).toBeInTheDocument();
    expect(skillBadge).toHaveTextContent('趋势分析');
  });

  it('renders assistant multi-skill labels with shared badge semantics', async () => {
    mockStoreState.messages = [
      {
        id: 'assistant-1',
        role: 'assistant',
        content: '趋势偏强',
        skills: ['bull_trend', 'ma_golden_cross'],
        skillNames: ['趋势分析', '均线金叉'],
      },
    ];

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    const skillBadge = await screen.findByLabelText('技能 趋势分析、均线金叉');
    expect(skillBadge).toBeInTheDocument();
    expect(skillBadge).toHaveTextContent('趋势分析、均线金叉');
  });

  it('renders failed stage_done progress as a non-success state', async () => {
    mockStoreState.loading = true;
    mockStoreState.progressSteps = [
      { type: 'stage_done', stage: 'risk', status: 'failed' },
    ];
    mockStoreState.messages = [
      {
        id: 'assistant-1',
        role: 'assistant',
        content: 'Partial answer',
        thinkingSteps: [
          { type: 'stage_done', stage: 'risk', status: 'failed' },
        ],
      },
    ];

    const { container } = render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    expect(await screen.findAllByText('risk failed')).toHaveLength(1);

    const thinkingToggle = container.querySelector('button[class*="mb-2"][class*="w-full"]') as HTMLButtonElement;
    fireEvent.click(thinkingToggle);

    const failedStage = screen.getAllByText('risk failed').find((node) =>
      node.closest('.chat-progress-item'),
    );
    expect(failedStage).toBeDefined();
    expect(failedStage?.closest('.chat-progress-item')).toHaveClass('chat-progress-item-danger');
    expect(failedStage?.closest('.chat-progress-item')).not.toHaveClass('chat-progress-item-success');
  });

  it('renders pipeline budget skip progress without timeout severity', async () => {
    mockStoreState.loading = true;
    mockStoreState.progressSteps = [
      { type: 'pipeline_budget_skipped', stage: 'decision' },
    ];
    mockStoreState.messages = [
      {
        id: 'assistant-1',
        role: 'assistant',
        content: 'Partial answer',
        thinkingSteps: [
          { type: 'pipeline_budget_skipped', stage: 'decision' },
        ],
      },
    ];

    const { container } = render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    expect(await screen.findAllByText('decision skipped: insufficient budget')).toHaveLength(1);
    expect(screen.queryByText('decision timed out')).not.toBeInTheDocument();

    const thinkingToggle = container.querySelector('button[class*="mb-2"][class*="w-full"]') as HTMLButtonElement;
    fireEvent.click(thinkingToggle);

    const budgetSkipped = screen.getAllByText('decision skipped: insufficient budget').find((node) =>
      node.closest('.chat-progress-item'),
    );
    expect(budgetSkipped).toBeDefined();
    expect(budgetSkipped?.closest('.chat-progress-item')).toHaveClass('chat-progress-item-muted');
    expect(budgetSkipped?.closest('.chat-progress-item')).not.toHaveClass('chat-progress-item-danger');
  });

  it('selects the default skill after loading skills', async () => {
    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    expect(await screen.findByRole('checkbox', { name: '趋势分析' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: '通用分析' })).not.toBeChecked();
  });

  it('keeps the restored session skills when the Skill catalog finishes loading', async () => {
    mockStoreState.selectedSkillIds = ['ma_golden_cross'];
    mockGetSkills.mockResolvedValue({
      skills: [
        { id: 'bull_trend', name: '趋势分析', description: '默认趋势' },
        { id: 'ma_golden_cross', name: '均线金叉', description: '均线交叉' },
      ],
      default_skill_id: 'bull_trend',
    });

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    expect(await screen.findByRole('checkbox', { name: '均线金叉' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: '趋势分析' })).not.toBeChecked();

    fireEvent.change(screen.getByPlaceholderText(/分析 600519/), {
      target: { value: '继续分析' },
    });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenCalledWith(
        expect.objectContaining({ skills: ['ma_golden_cross'] }),
        expect.any(Object),
      );
    });
  });

  it('omits skills for an untouched new session so the server resolves its default', async () => {
    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    expect(await screen.findByRole('checkbox', { name: '趋势分析' })).toBeChecked();
    fireEvent.change(screen.getByPlaceholderText(/分析 600519/), {
      target: { value: '分析 AAPL' },
    });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => expect(mockStartStream).toHaveBeenCalled());
    expect(mockStartStream.mock.calls.at(-1)?.[0]).not.toHaveProperty('skills');
  });

  it('omits skills when continuing a legacy session without persisted Skill state', async () => {
    mockStoreState.messages = [
      { id: 'legacy-user', role: 'user', content: '分析 AAPL' },
      { id: 'legacy-assistant', role: 'assistant', content: '历史分析结果' },
    ];
    mockStoreState.selectedSkillIds = null;

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    expect(await screen.findByRole('checkbox', { name: '趋势分析' })).toBeChecked();
    fireEvent.change(screen.getByPlaceholderText(/分析 600519/), {
      target: { value: '继续分析' },
    });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => expect(mockStartStream).toHaveBeenCalled());
    expect(mockStartStream.mock.calls.at(-1)?.[0]).toEqual(
      expect.objectContaining({
        message: '继续分析',
        session_id: 'session-1',
      }),
    );
    expect(mockStartStream.mock.calls.at(-1)?.[0]).not.toHaveProperty('skills');
  });

  it('sends multiple selected skills in order', async () => {
    mockGetSkills.mockResolvedValue({
      skills: [
        { id: 'bull_trend', name: '趋势分析', description: '默认趋势' },
        { id: 'ma_golden_cross', name: '均线金叉', description: '均线交叉' },
      ],
      default_skill_id: 'bull_trend',
    });

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    fireEvent.click(await screen.findByRole('checkbox', { name: '均线金叉' }));
    fireEvent.change(screen.getByPlaceholderText(/分析 600519/), {
      target: { value: '分析 600519' },
    });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenCalledWith(
        expect.objectContaining({
          message: '分析 600519',
          skills: ['bull_trend', 'ma_golden_cross'],
        }),
        expect.objectContaining({
          skillNames: ['趋势分析', '均线金叉'],
          skillName: '趋势分析、均线金叉',
        }),
      );
    });
  });

  it('sends shortcut hints without treating them as confirmed state', async () => {
    mockGetStatus.mockResolvedValueOnce({
      backend: 'litellm',
      available: true,
      experimental: false,
      errorCode: null,
      message: null,
    });
    mockGetSkills.mockResolvedValue({
      skills: [{ id: 'chan_theory', name: '缠论', description: '结构分析' }],
      default_skill_id: 'chan_theory',
    });

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );
    const shortcut = await screen.findByRole('button', { name: '用缠论分析茅台' });
    // Shortcuts stay disabled until the agent status has loaded.
    await waitFor(() => expect(shortcut).toBeEnabled());
    fireEvent.click(shortcut);

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenCalledWith(
        expect.objectContaining({
          context: { stock_code: '600519', stock_name: '贵州茅台' },
        }),
        expect.any(Object),
      );
    });
  });

  it('collapses the mobile skill picker by default and keeps selected skills when sending', async () => {
    mockGetSkills.mockResolvedValue({
      skills: [
        { id: 'bull_trend', name: '趋势分析', description: '默认趋势' },
        { id: 'ma_golden_cross', name: '均线金叉', description: '均线交叉' },
      ],
      default_skill_id: 'bull_trend',
    });

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    const mobileToggle = await screen.findByRole('button', { name: '展开策略选择' });
    const skillPanel = screen.getByTestId('chat-skill-picker-panel');
    expect(mobileToggle).toHaveAttribute('aria-expanded', 'false');
    expect(skillPanel).toHaveClass('hidden');

    fireEvent.click(mobileToggle);

    expect(screen.getByRole('button', { name: '收起策略选择' })).toHaveAttribute('aria-expanded', 'true');
    expect(skillPanel).not.toHaveClass('hidden');
    expect(skillPanel).toHaveClass('flex');

    fireEvent.click(screen.getByRole('checkbox', { name: '均线金叉' }));
    fireEvent.change(screen.getByPlaceholderText(/分析 600519/), {
      target: { value: '分析 600519' },
    });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenCalledWith(
        expect.objectContaining({
          message: '分析 600519',
          skills: ['bull_trend', 'ma_golden_cross'],
        }),
        expect.objectContaining({
          skillName: '趋势分析、均线金叉',
        }),
      );
    });

    expect(screen.getByRole('button', { name: '展开策略选择' })).toHaveAttribute('aria-expanded', 'false');
    expect(skillPanel).toHaveClass('hidden');
  });

  it('sends an explicit empty skills list when all concrete skills are cleared', async () => {
    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    fireEvent.click(await screen.findByRole('checkbox', { name: '趋势分析' }));
    expect(screen.getByRole('checkbox', { name: '通用分析' })).toBeChecked();

    fireEvent.change(screen.getByPlaceholderText(/分析 600519/), {
      target: { value: '分析 AAPL' },
    });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenCalled();
    });
    const lastCall = mockStartStream.mock.calls[mockStartStream.mock.calls.length - 1];
    expect(lastCall[0]).toEqual(expect.objectContaining({
      message: '分析 AAPL',
      skills: [],
    }));
    expect(lastCall[1]).toEqual(expect.objectContaining({
      skillNames: ['通用'],
      skillName: '通用',
    }));
  });

  it('caps concrete skill selection at three and re-enables choices after unselecting', async () => {
    mockGetSkills.mockResolvedValue({
      skills: [
        { id: 'bull_trend', name: '趋势分析', description: '默认趋势' },
        { id: 'ma_golden_cross', name: '均线金叉', description: '均线交叉' },
        { id: 'chan_theory', name: '缠论', description: '结构分析' },
        { id: 'wave_theory', name: '波浪理论', description: '波浪分析' },
      ],
      default_skill_id: 'bull_trend',
    });

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    fireEvent.click(await screen.findByRole('checkbox', { name: '均线金叉' }));
    fireEvent.click(screen.getByRole('checkbox', { name: '缠论' }));

    const wave = screen.getByRole('checkbox', { name: '波浪理论' });
    expect(wave).toBeDisabled();

    fireEvent.click(screen.getByRole('checkbox', { name: '均线金叉' }));
    expect(wave).not.toBeDisabled();
  });

  it('renders built-in strategy names and picker labels in English', async () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');
    mockGetSkills.mockResolvedValue({
      skills: [
        { id: 'chan_theory', name: '缠论', description: '基于缠论笔、线段、中枢结构，判断趋势级别、买卖点与背驰信号。' },
        { id: 'ma_golden_cross', name: '均线金叉', description: '检测均线金叉配合量能确认信号，经典的趋势反转/延续信号。' },
        { id: 'my_strategy', name: '我的策略', description: '自定义' },
        { id: 'constructor', name: '原型同名策略', description: '自定义' },
      ],
      default_skill_id: 'chan_theory',
    });

    render(
      <UiLanguageProvider>
        <MemoryRouter initialEntries={['/chat']}>
          <ChatPage />
        </MemoryRouter>
      </UiLanguageProvider>,
    );

    expect(await screen.findByRole('checkbox', { name: 'Chan Theory' })).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: 'MA Golden Cross' })).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: '我的策略' })).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: '原型同名策略' })).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: 'General analysis' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Expand strategy selection' })).toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: '缠论' })).not.toBeInTheDocument();
    expect(screen.queryByText('通用分析')).not.toBeInTheDocument();

    // Quick questions stay verbatim: the server confirms the target stock from
    // the Chinese message text, so only the strategy label is translated.
    fireEvent.click(screen.getByRole('button', { name: '用缠论分析茅台' }));

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenCalledWith(
        expect.objectContaining({
          message: '用缠论分析茅台',
          skills: ['chan_theory'],
        }),
        expect.objectContaining({
          skillNames: ['Chan Theory'],
        }),
      );
    });
  });

  it('quick questions override the current multi-skill selection', async () => {
    mockGetSkills.mockResolvedValue({
      skills: [
        { id: 'bull_trend', name: '趋势分析', description: '默认趋势' },
        { id: 'ma_golden_cross', name: '均线金叉', description: '均线交叉' },
        { id: 'chan_theory', name: '缠论', description: '结构分析' },
      ],
      default_skill_id: 'bull_trend',
    });

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    fireEvent.click(await screen.findByRole('checkbox', { name: '均线金叉' }));
    fireEvent.click(screen.getByRole('button', { name: '用缠论分析茅台' }));

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenCalledWith(
        expect.objectContaining({
          message: '用缠论分析茅台',
          skills: ['chan_theory'],
        }),
        expect.objectContaining({
          skillNames: ['缠论'],
          skillName: '缠论',
        }),
      );
    });
    expect(mockStartStream.mock.calls.at(-1)?.[0]?.context).toEqual({ stock_code: '600519', stock_name: '贵州茅台' });
  });

  it('guards text and shortcut sends with the confirmed ChatGPT connection', async () => {
    const account = { available: true, connected: true, connection_id: 'A', account_label: 'Account A' };
    const status = vi.spyOn(chatgptApi, 'status').mockResolvedValue(account);
    const catalog = [{ slug: 'model', display_name: 'Model' }, { slug: 'alternate', display_name: 'Alternate' }];
    const models = vi.spyOn(chatgptApi, 'models').mockResolvedValue(catalog);
    try {
      mockGetStatus.mockImplementation(async source => ({ backend: source?.provider ?? 'litellm', available: true }));
      useChatGPTStore.setState({ status: account, models: catalog, model: 'model' });
      mockGetSkills.mockResolvedValue({
        skills: [{ id: 'chan_theory', name: '缠论', description: '结构分析' }],
        default_skill_id: 'chan_theory',
      });
      const page = render(<MemoryRouter><ChatPage /></MemoryRouter>);
      await act(async () => {
        fireEvent.change(screen.getByRole('combobox', { name: '模型来源' }), { target: { value: 'chatgpt' } });
      });
      expect(await screen.findByText(/向 Account A 发送/)).toBeVisible();
      await act(async () => {
        useChatGPTStore.setState({ status: { ...account, connection_id: 'B', account_label: 'Account B' }, model: 'model' });
      });
      expect(await screen.findByText(/向 Account B 发送/)).toBeVisible();
      fireEvent.change(screen.getByRole('combobox', { name: 'ChatGPT 模型' }), { target: { value: 'alternate' } });
      expect(await screen.findByRole('heading', { level: 1 })).toHaveTextContent(/问股.*ChatGPT 授权/);
      expect(screen.getByText(/已收盘，成交量下降/)).toBeVisible();
      const input = screen.getByPlaceholderText(/分析 600519/);
      const quickQuestion = screen.getByRole('button', { name: '用缠论分析茅台' });
      await waitFor(() => expect(quickQuestion).toBeEnabled());
      fireEvent.change(input, { target: { value: '怎么看' } });
      fireEvent.click(quickQuestion);
      expect(mockStartStream).not.toHaveBeenCalled();
      await waitFor(() => expect(screen.getByRole('button', {name:'确认并发送'})).toBeEnabled());
      fireEvent.keyDown(input, { key: 'Enter' });
      await waitFor(() => expect(mockStartStream).toHaveBeenCalledWith(expect.objectContaining({
        session_id: 'session-1',
        model_source: { provider: 'chatgpt_siwc', connection_id: 'B', model: 'alternate' }, snapshot_id: 'preview-B',
      }), expect.anything()));
      mockStoreState.messages = [{ id: '61', role: 'assistant', content: '已有一条回复。' }];
      page.rerender(<MemoryRouter><ChatPage /></MemoryRouter>);
      expect(screen.getByRole('button', { name: '发送到已配置的通知机器人/邮箱' })).toHaveTextContent(/^发送$/);
    } finally {
      status.mockRestore();
      models.mockRestore();
      localStorage.removeItem('dsa.chatgpt.model');
      useChatGPTStore.setState({ status: null, model: '', models: [] });
    }
  });

  it.each([
    { code: 'chatgpt_target_changed', httpStatus: 409, statusReads: 1, catalogReads: 1, sessionReads: 0 },
    { code: 'session_state_conflict', httpStatus: 409, statusReads: 0, catalogReads: 0, sessionReads: 1 },
    { code: 'chatgpt_usage_limit_paused', httpStatus: 429, statusReads: 1, catalogReads: 0, sessionReads: 0 },
  ])('reconciles the correct scope after $code', async ({ code, httpStatus, statusReads, catalogReads, sessionReads }) => {
    const original = { available: true, connected: true, connection_id: 'A', account_label: 'Account A' };
    const newCatalog = [{ slug: 'new-model', display_name: 'New model' }];
    const status = vi.spyOn(chatgptApi, 'status').mockResolvedValue(original);
    const models = vi.spyOn(chatgptApi, 'models').mockResolvedValue(newCatalog);
    const previewReads = vi.spyOn(agentApi, 'getChatSessionMessages');
    const endingStream = createDeferred<void>();
    const loadingSessions = createDeferred<void>();
    try {
      useChatGPTStore.setState({ status: original, models: [{ slug: 'model', display_name: 'Model' }], model: 'model' });
      const page = render(<MemoryRouter><ChatPage /></MemoryRouter>);
      await act(async () => {
        fireEvent.change(screen.getByRole('combobox', { name: '模型来源' }), { target: { value: 'chatgpt' } });
      });
      const input = await screen.findByPlaceholderText(/分析 600519/);
      fireEvent.change(input, { target: { value: '风险呢' } });
      const send = screen.getByRole('button', { name: '确认并发送' });
      await waitFor(() => expect(send).toBeEnabled());

      status.mockClear();
      models.mockClear();
      previewReads.mockClear();
      if (code === 'chatgpt_target_changed') {
        status.mockResolvedValue({ ...original, connection_id: 'B', account_label: 'Account B' });
      } else if (code === 'chatgpt_usage_limit_paused') {
        status.mockResolvedValue({ ...original, usage_pause_id: 'pause' });
      }
      mockStartStream.mockImplementationOnce(async () => {
        if (catalogReads) {
          mockStoreState.loading = true;
          await endingStream.promise;
          mockStoreState.loading = false;
        }
        mockStoreState.chatError = createParsedApiError({
          title: 'Fixture error', message: code, category: 'http_error', code, status: httpStatus,
        });
        if (catalogReads) await loadingSessions.promise;
      });
      await act(async () => {
        fireEvent.click(send);
        if (catalogReads) page.rerender(<MemoryRouter><ChatPage /></MemoryRouter>);
      });
      if (catalogReads) {
        await act(async () => {
          endingStream.resolve(undefined);
          await endingStream.promise;
          page.rerender(<MemoryRouter><ChatPage /></MemoryRouter>);
        });
        expect(previewReads).not.toHaveBeenCalled();
        await act(async () => { loadingSessions.resolve(undefined); });
        expect(previewReads).toHaveBeenCalledTimes(1);
        expect(previewReads.mock.calls[0][1]?.chatgpt_connection_id).toBe('B');
      }

      expect(mockStartStream).toHaveBeenCalledTimes(1);
      expect(input).toHaveValue('风险呢');
      expect(status).toHaveBeenCalledTimes(statusReads);
      expect(models).toHaveBeenCalledTimes(catalogReads);
      expect(mockRefreshSession).toHaveBeenCalledTimes(sessionReads);
      if (catalogReads) {
        expect(models).toHaveBeenCalledWith('B', false);
        expect(useChatGPTStore.getState()).toMatchObject({ models: newCatalog, model: '' });
      }
    } finally {
      previewReads.mockRestore();
      status.mockRestore();
      models.mockRestore();
      act(() => { useChatGPTStore.setState({ status: null, models: [], model: '' }); });
    }
  });

  it('labels a ChatGPT assistant answer by its recorded source', async () => {
    mockStoreState.messages = [{ id: 'fixture', role: 'assistant', content: '已保存回答', backend: 'chatgpt_siwc' }];
    render(<MemoryRouter><ChatPage /></MemoryRouter>);
    const answer = await screen.findByText('已保存回答');
    const bubble = answer.closest('.group\\/message');
    expect(bubble).toHaveTextContent('ChatGPT 授权');
    expect(bubble).not.toHaveTextContent('默认模型');
  });

  it('keeps a quick question in the input until the server accepts it', async () => {
    mockGetSkills.mockResolvedValue({
      skills: [{ id: 'chan_theory', name: '缠论', description: '结构分析' }],
      default_skill_id: 'chan_theory',
    });
    mockStartStream.mockResolvedValueOnce(undefined);

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>,
    );

    const quickQuestion = await screen.findByRole('button', { name: '用缠论分析茅台' });
    await waitFor(() => expect(quickQuestion).toBeEnabled());
    fireEvent.click(quickQuestion);

    await waitFor(() => expect(mockStartStream).toHaveBeenCalledTimes(1));
    expect(screen.getByPlaceholderText(/分析 600519/)).toHaveValue('用缠论分析茅台');
  });

  it('submits the A-share SMIC quick question with an unambiguous stock context', async () => {
    mockGetStatus.mockResolvedValueOnce({
      backend: 'litellm',
      available: true,
      experimental: false,
      errorCode: null,
      message: null,
    });
    mockGetSkills.mockResolvedValue({
      skills: [{ id: 'box_oscillation', name: '箱体震荡', description: '震荡区间' }],
      default_skill_id: 'box_oscillation',
    });

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>,
    );

    await screen.findByText('默认模型');
    const shortcut = await screen.findByRole('button', { name: '用箱体震荡分析 A 股中芯国际 688981' });
    // Shortcuts stay disabled until the agent status has loaded.
    await waitFor(() => expect(shortcut).toBeEnabled());
    fireEvent.click(shortcut);

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenCalledWith(
        expect.objectContaining({
          message: '用箱体震荡分析 A 股中芯国际 688981',
          skills: ['box_oscillation'],
          context: {
            stock_code: '688981',
            stock_name: '中芯国际',
          },
        }),
        expect.objectContaining({
          skillNames: ['箱体震荡'],
          skillName: '箱体震荡',
        }),
      );
    });
  });

  it('does not send a client-selected identity for a name-only question', async () => {
    mockGetStatus.mockResolvedValueOnce({ backend: 'litellm', available: true, experimental: false, errorCode: null, message: null });
    render(<MemoryRouter initialEntries={['/chat']}><ChatPage /></MemoryRouter>);
    const input = await screen.findByPlaceholderText(/分析 600519/);
    fireEvent.change(input, { target: { value: '分析茅台' } });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await waitFor(() => expect(mockStartStream).toHaveBeenCalledWith(
      expect.objectContaining({ message: '分析茅台', context: undefined }), expect.anything()));
  });

  it('does not guess when one stock name maps to multiple markets', async () => {
    mockGetStatus.mockResolvedValueOnce({
      backend: 'litellm',
      available: true,
      experimental: false,
      errorCode: null,
      message: null,
    });
    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    fireEvent.change(await screen.findByPlaceholderText(/分析 600519/), {
      target: { value: '分析阿里巴巴' },
    });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenCalledWith(
        expect.objectContaining({ context: undefined }),
        expect.any(Object),
      );
    });
  });

  it('keeps assistant message actions directly activatable in the DOM', async () => {
    mockStoreState.messages = [
      { id: 'assistant-1', role: 'assistant', content: '趋势偏强', skillName: '趋势分析' },
    ];

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    const exportButton = await screen.findByRole('button', { name: '导出此条消息为 Markdown' });
    const actionGroup = exportButton.parentElement;

    expect(actionGroup).toHaveClass('chat-message-actions');
    expect(actionGroup?.className).not.toMatch(/pointer-events-none|opacity-0/);
  });

  it('sends exported markdown to notification channel and shows success feedback', async () => {
    mockStoreState.messages = [
      { id: 'user-1', role: 'user', content: '请分析 600519' },
      { id: 'assistant-1', role: 'assistant', content: '趋势偏强', skillName: '趋势分析' },
    ];
    mockGetStatus.mockResolvedValueOnce({
      backend: 'codex_app_server',
      available: false,
      experimental: false,
      errorCode: 'backend_removed',
      message: 'Codex App Server has been removed',
    });
    mockFormatSessionForNotification.mockReturnValue('# exported markdown');

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    fireEvent.click(await screen.findByRole('button', { name: '发送到已配置的通知机器人/邮箱' }));

    await waitFor(() => {
      expect(mockFormatSessionForNotification).toHaveBeenCalledWith(mockStoreState.messages, 'zh', expect.any(Array));
      expect(mockSendChat).toHaveBeenCalledWith('# exported markdown');
    });

    expect(await screen.findByText('已发送到通知渠道')).toBeInTheDocument();
  });

  it('shows parsed error feedback when notification delivery fails', async () => {
    mockStoreState.messages = [
      { id: 'user-1', role: 'user', content: '请分析 AAPL' },
      { id: 'assistant-1', role: 'assistant', content: '短线震荡', skillName: '趋势分析' },
    ];
    mockSendChat.mockRejectedValue(
      createParsedApiError({
        title: '发送失败',
        message: '通知渠道不可用',
        category: 'unknown',
      }),
    );

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    fireEvent.click(await screen.findByRole('button', { name: '发送到已配置的通知机器人/邮箱' }));

    expect(await screen.findByText('通知渠道不可用')).toBeInTheDocument();
  });

  it('prevents duplicate notification sends while the request is in flight', async () => {
    mockStoreState.messages = [
      { id: 'user-1', role: 'user', content: '请分析 TSLA' },
      { id: 'assistant-1', role: 'assistant', content: '波动较大', skillName: '趋势分析' },
    ];
    const deferred = createDeferred<{ success: boolean }>();
    mockSendChat.mockImplementation(() => deferred.promise);

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    const sendButton = await screen.findByRole('button', { name: '发送到已配置的通知机器人/邮箱' });
    fireEvent.click(sendButton);

    await waitFor(() => {
      expect(mockSendChat).toHaveBeenCalledTimes(1);
      expect(sendButton).toBeDisabled();
    });

    fireEvent.click(sendButton);
    expect(mockSendChat).toHaveBeenCalledTimes(1);

    deferred.resolve({ success: true });

    await waitFor(() => {
      expect(sendButton).not.toBeDisabled();
    });
  });

  it('allows sending with base follow-up context before report hydration completes', async () => {
    const deferred = createDeferred<Awaited<ReturnType<typeof historyApi.getDetail>>>();

    vi.mocked(historyApi.getDetail).mockImplementation(() => deferred.promise);

    render(
      <MemoryRouter initialEntries={['/chat?stock=600519&name=%E8%B4%B5%E5%B7%9E%E8%8C%85%E5%8F%B0&recordId=1']}>
        <ChatPage />
      </MemoryRouter>
    );

    expect(await screen.findByDisplayValue('请深入分析 贵州茅台(600519)')).toBeInTheDocument();

    const sendButton = screen.getByRole('button', { name: /发送|处理中\.\.\./ });
    expect(sendButton).not.toBeDisabled();
    expect(screen.getByText('正在加载历史分析上下文；现在可直接发送追问。')).toBeInTheDocument();

    fireEvent.click(sendButton);

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenCalledWith(
        expect.objectContaining({
          message: '请深入分析 贵州茅台(600519)',
          context: {
            stock_code: '600519',
            stock_name: '贵州茅台',
          },
        }),
        expect.objectContaining({
          skillName: '趋势分析',
        }),
      );
    });

    deferred.resolve({
      meta: {
        id: 1,
        queryId: 'q-1',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed',
        createdAt: '2026-03-18T08:00:00Z',
        currentPrice: 1523.6,
        changePct: 1.8,
      },
      summary: {
        analysisSummary: '趋势延续',
        operationAdvice: '继续观察',
        trendPrediction: '高位震荡',
        sentimentScore: 78,
      },
      strategy: {
        stopLoss: '1450',
      },
    });

    await waitFor(() => {
      expect(screen.queryByText('正在加载历史分析上下文；现在可直接发送追问。')).not.toBeInTheDocument();
    });

    fireEvent.change(screen.getByPlaceholderText(/分析 600519/), {
      target: { value: '继续分析成交量' },
    });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenLastCalledWith(
        expect.objectContaining({
          message: '继续分析成交量',
          context: undefined,
        }),
        expect.objectContaining({
          skillName: '趋势分析',
        }),
      );
    });

    fireEvent.change(screen.getByPlaceholderText(/分析 600519/), {
      target: { value: '如果不考虑 TTM 呢' },
    });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenLastCalledWith(
        expect.objectContaining({
          message: '如果不考虑 TTM 呢',
          context: undefined,
        }),
        expect.objectContaining({
          skillName: '趋势分析',
        }),
      );
    });
  });

  it('uses hydrated report context when it finishes before sending', async () => {
    vi.mocked(historyApi.getDetail).mockResolvedValue({
      meta: {
        id: 1,
        queryId: 'q-1',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed',
        createdAt: '2026-03-18T08:00:00Z',
        currentPrice: 1523.6,
        changePct: 1.8,
      },
      summary: {
        analysisSummary: '趋势延续',
        operationAdvice: '继续观察',
        trendPrediction: '高位震荡',
        sentimentScore: 78,
      },
      strategy: {
        stopLoss: '1450',
      },
    });

    render(
      <MemoryRouter initialEntries={['/chat?stock=600519&name=%E8%B4%B5%E5%B7%9E%E8%8C%85%E5%8F%B0&recordId=1']}>
        <ChatPage />
      </MemoryRouter>
    );

    expect(await screen.findByDisplayValue('请深入分析 贵州茅台(600519)')).toBeInTheDocument();

    await waitFor(() => {
      expect(screen.queryByText('正在加载历史分析上下文；现在可直接发送追问。')).not.toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenCalledWith(
        expect.objectContaining({
          message: '请深入分析 贵州茅台(600519)',
          context: expect.objectContaining({
            stock_code: '600519',
            stock_name: '贵州茅台',
            previous_price: 1523.6,
            previous_change_pct: 1.8,
            previous_strategy: expect.objectContaining({
              stopLoss: '1450',
            }),
          }),
        }),
        expect.objectContaining({
          skillName: '趋势分析',
        }),
      );
    });
  });

  it('falls back to base stock context when recordId is missing', async () => {
    render(
      <MemoryRouter initialEntries={['/chat?stock=AAPL']}>
        <ChatPage />
      </MemoryRouter>
    );

    expect(await screen.findByDisplayValue('请深入分析 AAPL')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenCalledWith(
        expect.objectContaining({
          message: '请深入分析 AAPL',
          context: {
            stock_code: 'AAPL',
            stock_name: null,
          },
        }),
        expect.objectContaining({
          skillName: '趋势分析',
        }),
      );
    });
    expect(historyApi.getDetail).not.toHaveBeenCalled();

    fireEvent.change(screen.getByPlaceholderText(/分析 600519/), {
      target: { value: '继续看估值' },
    });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenLastCalledWith(
        expect.objectContaining({
          message: '继续看估值',
          context: undefined,
        }),
        expect.objectContaining({
          skillName: '趋势分析',
        }),
      );
    });
  });

  it('never replays history or a prior report hint as authority after the first acceptance', async () => {
    mockStoreState.messages = [
      { id: '1', role: 'user', content: '分析600519' },
      { id: '2', role: 'user', content: '改看宁德时代' },
      { id: '3', role: 'assistant', content: '模型猜测正在讨论300750' },
    ];
    mockStoreState.stateContract = 'authoritative';
    render(<MemoryRouter initialEntries={['/chat?stock=AAPL&name=Apple']}><ChatPage /></MemoryRouter>);
    const input = await screen.findByDisplayValue('请深入分析 Apple(AAPL)');
    expect(screen.getByLabelText('当前讨论对象')).toHaveTextContent('未确认');
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await waitFor(() => expect(mockStartStream).toHaveBeenCalledTimes(1));
    expect(mockStartStream.mock.calls[0][0].context).toEqual({ stock_code: 'AAPL', stock_name: 'Apple' });
    fireEvent.change(input, { target: { value: '风险呢' } });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));
    await waitFor(() => expect(mockStartStream).toHaveBeenCalledTimes(2));
    expect(mockStartStream.mock.calls[1][0].context).toBeUndefined();
    expect(screen.getByLabelText('当前讨论对象')).toHaveTextContent('未确认');
  });

  it.each(['风险呢', '改看300750', '比较600519和AAPL', 'AAPL与600519哪个更好'])(
    'does not overwrite or retransmit server state when submitting %s', async (message) => {
      mockStoreState.activeStockContext = { stock_code: '600519', canonical_id: 'sh600519',
        stock_name: '贵州茅台', asset_type: 'stock' };
      mockStoreState.stateContract = 'authoritative';
      render(<MemoryRouter initialEntries={['/chat']}><ChatPage /></MemoryRouter>);
      const input = await screen.findByPlaceholderText(/分析 600519/);
      fireEvent.change(input, { target: { value: message } });
      fireEvent.click(screen.getByRole('button', { name: '发送' }));
      await waitFor(() => expect(mockStartStream).toHaveBeenCalledWith(
        expect.objectContaining({ message, context: undefined }), expect.anything()));
      expect(screen.getByLabelText('当前讨论对象')).toHaveTextContent('贵州茅台');
    },
  );

  it('ignores malformed follow-up query params', async () => {
    render(
      <MemoryRouter initialEntries={['/chat?stock=%3Cscript%3E&name=Bad%0AName&recordId=abc']}>
        <ChatPage />
      </MemoryRouter>
    );

    expect(await screen.findByRole('heading', { name: '问股' })).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/分析 600519/)).toHaveValue('');
    expect(historyApi.getDetail).not.toHaveBeenCalled();
  });

  it('reprocesses follow-up query params when navigating to the same chat route again', async () => {
    const firstDeferred = createDeferred<Awaited<ReturnType<typeof historyApi.getDetail>>>();
    const secondDeferred = createDeferred<Awaited<ReturnType<typeof historyApi.getDetail>>>();

    vi.mocked(historyApi.getDetail)
      .mockImplementationOnce(() => firstDeferred.promise)
      .mockImplementationOnce(() => secondDeferred.promise);

    const router = createMemoryRouter(
      [{ path: '/chat', element: <ChatPage /> }],
      {
        initialEntries: ['/chat?stock=600519&name=%E8%B4%B5%E5%B7%9E%E8%8C%85%E5%8F%B0&recordId=1'],
      },
    );

    render(<RouterProvider router={router} />);

    expect(await screen.findByDisplayValue('请深入分析 贵州茅台(600519)')).toBeInTheDocument();
    expect(screen.getByText('正在加载历史分析上下文；现在可直接发送追问。')).toBeInTheDocument();

    await act(async () => {
      await router.navigate('/chat?stock=AAPL&name=Apple&recordId=2');
    });

    expect(await screen.findByDisplayValue('请深入分析 Apple(AAPL)')).toBeInTheDocument();

    firstDeferred.resolve({
      meta: {
        id: 1,
        queryId: 'q-1',
        stockCode: '600519',
        stockName: '贵州茅台',
        reportType: 'detailed',
        createdAt: '2026-03-18T08:00:00Z',
        currentPrice: 1523.6,
        changePct: 1.8,
      },
      summary: {
        analysisSummary: '趋势延续',
        operationAdvice: '继续观察',
        trendPrediction: '高位震荡',
        sentimentScore: 78,
      },
      strategy: {
        stopLoss: '1450',
      },
    });

    secondDeferred.resolve({
      meta: {
        id: 2,
        queryId: 'q-2',
        stockCode: 'AAPL',
        stockName: 'Apple',
        reportType: 'detailed',
        createdAt: '2026-03-18T09:00:00Z',
        currentPrice: 211.5,
        changePct: 2.4,
      },
      summary: {
        analysisSummary: '趋势走强',
        operationAdvice: '继续持有',
        trendPrediction: '短线偏强',
        sentimentScore: 81,
      },
      strategy: {
        stopLoss: '205',
      },
    });

    await waitFor(() => {
      expect(screen.queryByText('正在加载历史分析上下文；现在可直接发送追问。')).not.toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenCalledWith(
        expect.objectContaining({
          message: '请深入分析 Apple(AAPL)',
          context: expect.objectContaining({
            stock_code: 'AAPL',
            stock_name: 'Apple',
            previous_price: 211.5,
            previous_change_pct: 2.4,
            previous_strategy: expect.objectContaining({
              stopLoss: '205',
            }),
          }),
        }),
        expect.objectContaining({
          skillName: '趋势分析',
        }),
      );
    });
  });

  it.each([
    ['sh000016', 'sh000016'],
    ['csi930955', 'csi930955'],
    ['000016.SH', 'sh000016'],
  ] as const)('restores the %s follow-up URL to the registry canonical and hides the stock-only watchlist action', async (stockParam, expectedCanonical) => {
    render(
      <MemoryRouter initialEntries={[`/chat?stock=${stockParam}`]}>
        <ChatPage />
      </MemoryRouter>,
    );

    const expectedPrompt = `请深入分析 ${expectedCanonical}`;
    expect(await screen.findByDisplayValue(expectedPrompt)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenLastCalledWith(
        expect.objectContaining({
          message: expectedPrompt,
          context: {
            stock_code: expectedCanonical,
            stock_name: null,
          },
        }),
        expect.any(Object),
      );
    });

    // The index canonical hides the stock-only watchlist action immediately.
    expect(screen.queryByText('加入自选')).not.toBeInTheDocument();
    expect(screen.queryByText('从自选删除')).not.toBeInTheDocument();
  });

  it('defers a default-backend index follow-up until the registry settles', async () => {
    mockStockIndexState.index = [];
    mockStockIndexState.loading = true;
    mockStockIndexState.loaded = false;

    const { rerender } = render(
      <MemoryRouter initialEntries={['/chat?stock=sh000016']}>
        <ChatPage />
      </MemoryRouter>,
    );
    expect(screen.queryByDisplayValue(/请深入分析/)).not.toBeInTheDocument();

    mockStockIndexState.index = mockStockIndex;
    mockStockIndexState.loading = false;
    mockStockIndexState.loaded = true;
    rerender(
      <MemoryRouter initialEntries={['/chat?stock=sh000016']}>
        <ChatPage />
      </MemoryRouter>,
    );

    expect(await screen.findByDisplayValue('请深入分析 sh000016')).toBeInTheDocument();
  });

  type RegistrySettleRow = [
    string,
    { index: typeof mockStockIndexState.index; error: Error | null; fallback: boolean },
    string,
  ];

  it.each<RegistrySettleRow>([
    [
      'success settle with index data',
      { index: mockStockIndex, error: null, fallback: false },
      '请深入分析 sh000016',
    ],
    [
      'explicit load failure fail-open',
      { index: [], error: new Error('registry unavailable'), fallback: true },
      '请深入分析 SH000016',
    ],
    [
      'successful-empty registry fail-open',
      { index: [], error: null, fallback: false },
      '请深入分析 SH000016',
    ],
  ])(
    'releases the default-backend index follow-up after the shared registry settles: %s',
    async (_scenario, finalRegistry, expectedPrompt) => {
      mockStockIndexState.index = [];
      mockStockIndexState.loading = true;
      mockStockIndexState.error = null;
      mockStockIndexState.fallback = false;
      mockStockIndexState.loaded = false;

      const { rerender } = render(
        <MemoryRouter initialEntries={['/chat?stock=sh000016']}>
          <ChatPage />
        </MemoryRouter>,
      );

      await waitFor(() => {
        expect(screen.queryByDisplayValue(/请深入分析 (SH000016|sh000016)/)).not.toBeInTheDocument();
      });

      // Settle regardless of outcome: success consumes the registry canonical;
      // failure and an empty registry fail open to the stock path.
      mockStockIndexState.index = finalRegistry.index;
      mockStockIndexState.loading = false;
      mockStockIndexState.error = finalRegistry.error;
      mockStockIndexState.fallback = finalRegistry.fallback;
      mockStockIndexState.loaded = true;
      rerender(
        <MemoryRouter initialEntries={['/chat?stock=sh000016']}>
          <ChatPage />
        </MemoryRouter>,
      );

      expect(await screen.findByDisplayValue(expectedPrompt)).toBeInTheDocument();
    },
  );

  it.each(['authoritative', 'legacy'] as const)(
    'does not restore a guessed stock from %s history when the store explicitly has no object', async (contract) => {
      mockStoreState.stateContract = contract;
      mockStoreState.messages = [{ id: 'm-1', role: 'user', content: '分析 sh000016' }];
      render(<MemoryRouter initialEntries={['/chat']}><ChatPage /></MemoryRouter>);
      const input = await screen.findByPlaceholderText(/分析 600519/);
      expect(screen.getByLabelText('当前讨论对象')).toHaveTextContent('未确认');
      expect(screen.queryByText('加入自选')).not.toBeInTheDocument();
      fireEvent.change(input, { target: { value: '继续看支撑位' } });
      fireEvent.click(screen.getByRole('button', { name: '发送' }));
      await waitFor(() => expect(mockStartStream).toHaveBeenLastCalledWith(
        expect.objectContaining({ context: undefined }), expect.anything()));
    },
  );

  it('shows a jump-to-latest action when new content arrives while the user is away from bottom', async () => {
    mockStoreState.messages = [
      { id: 'user-1', role: 'user', content: '请分析 600519' },
      { id: 'assistant-1', role: 'assistant', content: '趋势偏强', skillName: '趋势分析' },
    ];

    const { rerender } = render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    const viewport = await screen.findByTestId('chat-message-scroll');
    Object.defineProperty(viewport, 'scrollTop', { configurable: true, value: 0 });
    Object.defineProperty(viewport, 'clientHeight', { configurable: true, value: 400 });
    Object.defineProperty(viewport, 'scrollHeight', { configurable: true, value: 1200 });

    fireEvent.scroll(viewport);

    mockStoreState.messages = [
      ...mockStoreState.messages,
      { id: 'assistant-2', role: 'assistant', content: '新的补充分析', skillName: '趋势分析' },
    ];

    rerender(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>
    );

    const jumpButton = await screen.findByRole('button', { name: '查看最新消息' });
    expect(jumpButton).toBeInTheDocument();

    fireEvent.click(jumpButton);

    expect(HTMLElement.prototype.scrollIntoView).toHaveBeenCalled();
  });
});

describe('extractStockCodeFromMessage', () => {
  it('returns 6-digit A-share code', () => {
    expect(extractStockCodeFromMessage('分析 600519 趋势')).toBe('600519');
    expect(extractStockCodeFromMessage('002460')).toBe('002460');
  });

  it('returns HK prefixed code (normalized)', () => {
    expect(extractStockCodeFromMessage('分析 hk00700')).toBe('HK00700');
  });

  it('returns .HK suffix code (normalized to canonical)', () => {
    expect(extractStockCodeFromMessage('00700.HK')).toBe('HK00700');
    expect(extractStockCodeFromMessage('1810.HK')).toBe('HK01810');
  });

  it('returns code with .SH/.SZ suffix (normalized)', () => {
    expect(extractStockCodeFromMessage('看 600519.SH')).toBe('600519');
    expect(extractStockCodeFromMessage('000001.SZ')).toBe('000001');
  });

  it('returns US ticker like AAPL', () => {
    expect(extractStockCodeFromMessage('分析 AAPL 走势')).toBe('AAPL');
    expect(extractStockCodeFromMessage('TSLA')).toBe('TSLA');
    expect(extractStockCodeFromMessage('分析 BRK.B')).toBe('BRK.B');
  });

  it('does NOT return finance abbreviations as tickers', () => {
    expect(extractStockCodeFromMessage('如果不考虑 TTM 呢')).toBeNull();
    expect(extractStockCodeFromMessage('市盈率 TTM 怎么看')).toBeNull();
    expect(extractStockCodeFromMessage('PE 怎么看')).toBeNull();
    expect(extractStockCodeFromMessage('MACD 还没金叉吗')).toBeNull();
    expect(extractStockCodeFromMessage('RSI 怎么看')).toBeNull();
    expect(extractStockCodeFromMessage('WHAT IS PE')).toBeNull();
    expect(extractStockCodeFromMessage('PE IS HIGH')).toBeNull();
    expect(extractStockCodeFromMessage('WHAT IS TTM')).toBeNull();
  });

  it('does NOT return contextual moving-average MA as a ticker', () => {
    expect(extractStockCodeFromMessage('分析 MA 均线')).toBeNull();
    expect(extractStockCodeFromMessage('看看 MA 怎么排列')).toBeNull();
    expect(extractStockCodesFromMessage('MA 和 RSI 的指标怎么看')).toEqual([]);
    expect(extractStockCodeFromMessage('分析 KDJ 指标')).toBeNull();
    expect(extractStockCodeFromMessage('KDJ 怎么看')).toBeNull();
  });

  it('skips finance abbreviations before a real ticker', () => {
    expect(extractStockCodeFromMessage('PE AAPL 怎么看')).toBe('AAPL');
    expect(extractStockCodeFromMessage('TTM AAPL 怎么看')).toBe('AAPL');
    expect(extractStockCodeFromMessage('MACD AAPL 怎么看')).toBe('AAPL');
    expect(extractStockCodeFromMessage('WHAT IS PE AAPL')).toBe('AAPL');
  });

  it('does NOT return exchange prefixes as tickers', () => {
    expect(extractStockCodeFromMessage('分析 SH 走势')).toBeNull();
    expect(extractStockCodeFromMessage('看看 BJ')).toBeNull();
    expect(extractStockCodeFromMessage('HK')).toBeNull();
    expect(extractStockCodeFromMessage('买入 SZ')).toBeNull();
    expect(extractStockCodeFromMessage('US 市场')).toBeNull();
    expect(extractStockCodeFromMessage('SS')).toBeNull();
  });

  it('returns null for messages without stock codes', () => {
    expect(extractStockCodeFromMessage('茅台现在适合买入吗')).toBeNull();
    expect(extractStockCodeFromMessage('大盘走势如何')).toBeNull();
  });

  it('matches prefixed code like SH600519 (normalized)', () => {
    expect(extractStockCodeFromMessage('分析 SH600519')).toBe('600519');
  });

  it('returns SZ-prefixed code when standalone (normalized)', () => {
    expect(extractStockCodeFromMessage('SZ000001')).toBe('000001');
  });

  it('returns all stock codes in message order', () => {
    expect(extractStockCodesFromMessage('分析 600519 和 AAPL 的差异')).toEqual(['600519', 'AAPL']);
    expect(extractStockCodesFromMessage('分析 AAPL 和 600519 的差异')).toEqual(['AAPL', '600519']);
    expect(extractStockCodesFromMessage('AAPL 和 TSLA 哪个更值得买')).toEqual(['AAPL', 'TSLA']);
    expect(extractStockCodesFromMessage('比较 BRK.B 和 AAPL')).toEqual(['BRK.B', 'AAPL']);
  });

  it('extracts lowercase tickers only with explicit stock intent hints', () => {
    expect(extractStockCodesFromMessage('分析tsla')).toEqual(['TSLA']);
    expect(extractStockCodesFromMessage('看看 tsla')).toEqual(['TSLA']);
    expect(extractStockCodesFromMessage('aapl 和 tsla 哪个更值得买')).toEqual(['AAPL', 'TSLA']);
    expect(extractStockCodesFromMessage('hello tsla')).toEqual([]);
  });

  it('returns all HK and A-share variants without exchange affix tokens', () => {
    expect(extractStockCodesFromMessage('比较 01810 和 AAPL')).toEqual(['HK01810', 'AAPL']);
    expect(extractStockCodesFromMessage('比较 1810.HK 和 AAPL')).toEqual(['HK01810', 'AAPL']);
    expect(extractStockCodesFromMessage('比较 600519.SH 和 AAPL')).toEqual(['600519', 'AAPL']);
    expect(extractStockCodesFromMessage('比较 000001.SZ 和 SS')).toEqual(['000001']);
    expect(extractStockCodesFromMessage('比较 SH600519 和 AAPL')).toEqual(['600519', 'AAPL']);
    expect(extractStockCodesFromMessage('比较 SZ000001 和 AAPL')).toEqual(['000001', 'AAPL']);
    expect(extractStockCodesFromMessage('比较 BJ920748 和 AAPL')).toEqual(['920748', 'AAPL']);
    expect(extractStockCodesFromMessage('比较 HK01810 和 AAPL')).toEqual(['HK01810', 'AAPL']);
  });

  it('does not return denied abbreviations in multi-code extraction', () => {
    expect(extractStockCodesFromMessage('如果不考虑 TTM 和 PE')).toEqual([]);
    expect(extractStockCodesFromMessage('MACD AAPL 和 RSI')).toEqual(['AAPL']);
    expect(extractStockCodesFromMessage('KDJ AAPL 怎么看')).toEqual(['AAPL']);
  });
});

describe('extractStockCodesFromMessage with index registry', () => {
  // The hoisted mock widens market/assetType to plain strings; the extraction
  // parameter is StockIndexItem[], so a structural cast keeps the registry rows.
  const registeredIndex = mockStockIndex as unknown as StockIndexItem[];

  it('resolves explicit SH-prefixed index tokens to the registry canonical only', () => {
    expect(extractStockCodesFromMessage('分析 sh000016', registeredIndex)).toEqual(['sh000016']);
    expect(extractStockCodesFromMessage('分析 SH000016', registeredIndex)).toEqual(['sh000016']);
  });

  it('resolves dotted SH index aliases without leaking the inner bare digits', () => {
    expect(extractStockCodesFromMessage('分析 000016.SH', registeredIndex)).toEqual(['sh000016']);
    expect(extractStockCodesFromMessage('分析 000016.sh', registeredIndex)).toEqual(['sh000016']);
  });

  it('resolves CSI display and prefix forms to the single csi canonical', () => {
    expect(extractStockCodesFromMessage('分析 930955.CSI', registeredIndex)).toEqual(['csi930955']);
    expect(extractStockCodesFromMessage('分析 CSI930955', registeredIndex)).toEqual(['csi930955']);
    expect(extractStockCodesFromMessage('分析 csi930955', registeredIndex)).toEqual(['csi930955']);
  });

  it('resolves a registered SZ index code via its registry canonical', () => {
    expect(extractStockCodesFromMessage('分析 sz399001', registeredIndex)).toEqual(['sz399001']);
  });

  it('keeps the bare same-code stock distinct from a registered index', () => {
    expect(extractStockCodesFromMessage('分析 000016', registeredIndex)).toEqual(['000016']);
    expect(extractStockCodesFromMessage('SH000016 和 000016', registeredIndex)).toEqual(['sh000016', '000016']);
    expect(extractStockCodesFromMessage('000016 和 sh000016', registeredIndex)).toEqual(['000016', 'sh000016']);
  });

  it('keeps stock semantics for unregistered explicit forms when the registry is loaded', () => {
    expect(extractStockCodesFromMessage('分析 sh600519', registeredIndex)).toEqual(['600519']);
    expect(extractStockCodesFromMessage('分析 SZ000001', registeredIndex)).toEqual(['000001']);
  });

  it('fails open to the stock path when no registry is passed', () => {
    expect(extractStockCodesFromMessage('分析 sh000016')).toEqual(['000016']);
  });

  it('keeps the legacy no-registry baseline for dotted index forms without leaking the suffix token', () => {
    // Without a registry, `930955.CSI` must behave EXACTLY as before this
    // change: the dotted form is NOT a registered index hit, so only the bare
    // digits surface (the `.CSI` suffix never leaks as a separate token).
    expect(extractStockCodesFromMessage('分析 930955.CSI')).toEqual(['930955']);
  });

  it('keeps the legacy baseline for csi-prefixed forms without a registry (no output)', () => {
    expect(extractStockCodesFromMessage('CSI930955')).toEqual([]);
    expect(extractStockCodesFromMessage('csi930955')).toEqual([]);
  });

  it('keeps SH/SZ stock alias normalization unchanged when the registry miss falls through', () => {
    expect(extractStockCodesFromMessage('分析 000016.SH')).toEqual(['000016']);
    expect(extractStockCodesFromMessage('分析 SH600519')).toEqual(['600519']);
  });

  it('does NOT surface the whole dotted form for an UNREGISTERED index even when the registry is loaded', () => {
    // The shared mock registry DOES contain the `930955.CSI` alias (csi930955),
    // so build a registry WITHOUT it to exercise the genuinely unregistered
    // case: it must fall through to the legacy bare-digit behavior, not emit
    // the whole token nor suppress the legacy patterns.
    const registryWithoutCsi = mockStockIndex.filter(
      (item) => item.canonicalCode !== 'csi930955',
    ) as StockIndexItem[];
    expect(extractStockCodesFromMessage('分析 930955.CSI', registryWithoutCsi)).toEqual(['930955']);
  });
});

describe('watchlist button with code variants', () => {
  it('shows "从自选删除" when canonical code is in watchlist and user inputs variant', async () => {
    mockStoreState.activeStockContext = { stock_code: '600519', canonical_id: 'sh600519', stock_name: null, asset_type: 'stock' };
    mockGetWatchlist.mockResolvedValue(['600519', 'HK01810']);

    render(
      <MemoryRouter>
        <ChatPage />
      </MemoryRouter>,
    );

    const textarea = await screen.findByPlaceholderText(/例如/);
    fireEvent.change(textarea, { target: { value: '分析 600519.SH' } });
    fireEvent.keyDown(textarea, { key: 'Enter' });

    expect(await screen.findByText('从自选删除')).toBeInTheDocument();
  });

  it('shows "从自选删除" for HK variant codes', async () => {
    mockStoreState.activeStockContext = { stock_code: 'HK01810', canonical_id: 'hk01810', stock_name: null, asset_type: 'stock' };
    mockGetWatchlist.mockResolvedValue(['HK01810']);

    render(
      <MemoryRouter>
        <ChatPage />
      </MemoryRouter>,
    );

    const textarea = await screen.findByPlaceholderText(/例如/);
    fireEvent.change(textarea, { target: { value: '分析 1810.HK' } });
    fireEvent.keyDown(textarea, { key: 'Enter' });

    expect(await screen.findByText('从自选删除')).toBeInTheDocument();
  });

  it('matches raw HK watchlist entries before rendering the watchlist action', async () => {
    mockStoreState.activeStockContext = { stock_code: 'HK01810', canonical_id: 'hk01810', stock_name: null, asset_type: 'stock' };
    mockGetWatchlist.mockResolvedValue(['01810']);

    render(
      <MemoryRouter>
        <ChatPage />
      </MemoryRouter>,
    );

    const textarea = await screen.findByPlaceholderText(/例如/);
    fireEvent.change(textarea, { target: { value: '分析 1810.HK' } });
    fireEvent.keyDown(textarea, { key: 'Enter' });

    expect(await screen.findByText('从自选删除')).toBeInTheDocument();
  });

  it('removes an HK watchlist entry by the active stock code', async () => {
    mockStoreState.activeStockContext = { stock_code: 'HK00700', canonical_id: 'hk00700', stock_name: null, asset_type: 'stock' };
    mockGetWatchlist.mockResolvedValue(['00700']);
    mockRemoveFromWatchlist.mockResolvedValue([]);

    render(
      <MemoryRouter>
        <ChatPage />
      </MemoryRouter>,
    );

    const textarea = await screen.findByPlaceholderText(/例如/);
    fireEvent.change(textarea, { target: { value: '分析 00700.HK' } });
    fireEvent.keyDown(textarea, { key: 'Enter' });
    fireEvent.click(await screen.findByText('从自选删除'));

    await waitFor(() => {
      expect(mockRemoveFromWatchlist).toHaveBeenCalledWith('HK00700');
    });
    expect(mockAddToWatchlist).not.toHaveBeenCalled();
  });

  it.each([
    ['000016', '000016.SH'],
    ['000001', '000001.SS'],
  ])('adds stock %s when the watchlist only contains index %s', async (stock, index) => {
    mockStoreState.activeStockContext = { stock_code: stock, canonical_id: `sz${stock}`, stock_name: null, asset_type: 'stock' };
    mockGetWatchlist.mockResolvedValue([index]);
    mockAddToWatchlist.mockResolvedValue([index, stock]);

    await act(async () => {
      render(
        <MemoryRouter>
          <ChatPage />
        </MemoryRouter>,
      );
    });

    expect(mockGetWatchlist).toHaveBeenCalled();
    fireEvent.click(screen.getByText('加入自选'));
    await waitFor(() => expect(mockAddToWatchlist).toHaveBeenCalledWith(stock));
    expect(await screen.findByText(`已加入自选 ${stock}`)).toBeInTheDocument();
    expect(screen.getByText('从自选删除')).toBeInTheDocument();
    expect(mockRemoveFromWatchlist).not.toHaveBeenCalled();
  });

  it('copies assistant reply via legacy fallback when navigator.clipboard is unavailable', async () => {
    const originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
    const originalExecCommand = Object.getOwnPropertyDescriptor(document, 'execCommand');
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: undefined,
    });
    const execCommand = vi.fn().mockReturnValue(true);
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: execCommand,
    });
    mockStoreState.messages = [
      { id: 'assistant-copy', role: 'assistant', content: '测试 HTTP 回退复制内容' },
    ];

    try {
      render(
        <MemoryRouter initialEntries={['/chat']}>
          <ChatPage />
        </MemoryRouter>,
      );

      const copyButton = await screen.findByRole('button', { name: '复制' });
      await act(async () => {
        fireEvent.click(copyButton);
        await Promise.resolve();
      });

      expect(execCommand).toHaveBeenCalledWith('copy');
      expect(await screen.findByRole('button', { name: '已复制' })).toBeInTheDocument();
    } finally {
      if (originalClipboard) {
        Object.defineProperty(navigator, 'clipboard', originalClipboard);
      } else {
        Reflect.deleteProperty(navigator, 'clipboard');
      }
      if (originalExecCommand) {
        Object.defineProperty(document, 'execCommand', originalExecCommand);
      } else {
        Reflect.deleteProperty(document, 'execCommand');
      }
    }
  });

  it('surfaces copy failure and clears stale copied state on retry failure', async () => {
    vi.useFakeTimers();
    const consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
    const originalExecCommand = Object.getOwnPropertyDescriptor(document, 'execCommand');
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: undefined,
    });
    const execCommand = vi.fn().mockReturnValue(false);
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: execCommand,
    });
    mockStoreState.messages = [
      { id: 'assistant-copy-fail', role: 'assistant', content: '复制失败状态测试' },
    ];

    try {
      render(
        <MemoryRouter initialEntries={['/chat']}>
          <ChatPage />
        </MemoryRouter>,
      );

      // Initial failure shows '复制失败' and resets back to '复制' after 2000ms.
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '复制' }));
        await Promise.resolve();
      });
      expect(screen.getByRole('button', { name: '复制失败' })).toBeInTheDocument();

      act(() => {
        vi.advanceTimersByTime(2000);
      });
      expect(screen.getByRole('button', { name: '复制' })).toBeInTheDocument();

      // Succeed first -> '已复制', then retry and fail before timer expires -> immediately '复制失败'.
      execCommand.mockReturnValueOnce(true).mockReturnValueOnce(false);
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '复制' }));
        await Promise.resolve();
      });
      expect(screen.getByRole('button', { name: '已复制' })).toBeInTheDocument();

      act(() => {
        vi.advanceTimersByTime(500);
      });
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: '已复制' }));
        await Promise.resolve();
      });
      expect(screen.getByRole('button', { name: '复制失败' })).toBeInTheDocument();

      act(() => {
        vi.advanceTimersByTime(2000);
      });
      expect(screen.getByRole('button', { name: '复制' })).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
      consoleErrorSpy.mockRestore();
      if (originalClipboard) {
        Object.defineProperty(navigator, 'clipboard', originalClipboard);
      } else {
        Reflect.deleteProperty(navigator, 'clipboard');
      }
      if (originalExecCommand) {
        Object.defineProperty(document, 'execCommand', originalExecCommand);
      } else {
        Reflect.deleteProperty(document, 'execCommand');
      }
    }
  });

  it('skips execCommand fallback when an older message writeText rejects after copying a newer message', async () => {
    const originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
    const originalExecCommand = Object.getOwnPropertyDescriptor(document, 'execCommand');
    let rejectFirstMessage!: (reason?: unknown) => void;
    const writeText = vi
      .fn()
      .mockImplementationOnce(
        () => new Promise<void>((_resolve, reject) => {
          rejectFirstMessage = reject;
        }),
      )
      .mockResolvedValueOnce(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });
    const execCommand = vi.fn().mockReturnValue(true);
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: execCommand,
    });
    mockStoreState.messages = [
      { id: 'assistant-msg-a', role: 'assistant', content: '消息 A 内容' },
      { id: 'assistant-msg-b', role: 'assistant', content: '消息 B 内容' },
    ];

    try {
      render(
        <MemoryRouter initialEntries={['/chat']}>
          <ChatPage />
        </MemoryRouter>,
      );

      const copyButtons = await screen.findAllByRole('button', { name: '复制' });
      expect(copyButtons).toHaveLength(2);

      // Copy message A (pending), then copy message B (succeeds).
      fireEvent.click(copyButtons[0]);
      await act(async () => {
        fireEvent.click(copyButtons[1]);
        await Promise.resolve();
      });
      expect(screen.getByRole('button', { name: '已复制' })).toBeInTheDocument();

      // Message A's pending writeText rejects -> must NOT run execCommand or show failure.
      await act(async () => {
        rejectFirstMessage(new DOMException('Denied', 'NotAllowedError'));
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(execCommand).not.toHaveBeenCalled();
      expect(screen.getByRole('button', { name: '已复制' })).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: '复制失败' })).not.toBeInTheDocument();
    } finally {
      if (originalClipboard) {
        Object.defineProperty(navigator, 'clipboard', originalClipboard);
      } else {
        Reflect.deleteProperty(navigator, 'clipboard');
      }
      if (originalExecCommand) {
        Object.defineProperty(document, 'execCommand', originalExecCommand);
      } else {
        Reflect.deleteProperty(document, 'execCommand');
      }
    }
  });

  it('does not leave a retried message button stuck on copied when superseded by another message copy', async () => {
    vi.useFakeTimers();
    const originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
    const originalExecCommand = Object.getOwnPropertyDescriptor(document, 'execCommand');
    let rejectRetryA!: (reason?: unknown) => void;
    const writeText = vi
      .fn()
      .mockResolvedValueOnce(undefined)
      .mockImplementationOnce(
        () => new Promise<void>((_resolve, reject) => {
          rejectRetryA = reject;
        }),
      )
      .mockResolvedValueOnce(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });
    const execCommand = vi.fn().mockReturnValue(true);
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: execCommand,
    });
    mockStoreState.messages = [
      { id: 'assistant-msg-a', role: 'assistant', content: '消息 A 内容' },
      { id: 'assistant-msg-b', role: 'assistant', content: '消息 B 内容' },
    ];

    try {
      render(
        <MemoryRouter initialEntries={['/chat']}>
          <ChatPage />
        </MemoryRouter>,
      );

      const [btnA, btnB] = screen.getAllByRole('button', { name: '复制' });
      // 1) Copy A -> '已复制'
      await act(async () => {
        fireEvent.click(btnA);
        await Promise.resolve();
      });
      expect(screen.getByRole('button', { name: '已复制' })).toBeInTheDocument();

      // 2) Retry A (pending) -> immediately copy B (succeeds) -> A retry rejects
      fireEvent.click(screen.getByRole('button', { name: '已复制' }));
      await act(async () => {
        fireEvent.click(btnB);
        await Promise.resolve();
      });
      await act(async () => {
        rejectRetryA(new DOMException('Denied', 'NotAllowedError'));
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(execCommand).not.toHaveBeenCalled();
      expect(screen.getAllByRole('button', { name: '已复制' })).toHaveLength(1);
      expect(screen.getAllByRole('button', { name: '复制' })).toHaveLength(1);

      // 3) After 2000ms, both buttons reset cleanly to '复制' (no stuck '已复制').
      act(() => {
        vi.advanceTimersByTime(2000);
      });
      expect(screen.queryByRole('button', { name: '已复制' })).not.toBeInTheDocument();
      expect(screen.getAllByRole('button', { name: '复制' })).toHaveLength(2);
    } finally {
      vi.useRealTimers();
      if (originalClipboard) {
        Object.defineProperty(navigator, 'clipboard', originalClipboard);
      } else {
        Reflect.deleteProperty(navigator, 'clipboard');
      }
      if (originalExecCommand) {
        Object.defineProperty(document, 'execCommand', originalExecCommand);
      } else {
        Reflect.deleteProperty(document, 'execCommand');
      }
    }
  });

  it('filters strategies by quant category when catalog has 6 or more skills and keeps selection across category switches', async () => {
    mockStoreState.selectedSkillIds = [];
    mockGetSkills.mockResolvedValue({
      skills: [
        { id: 'bull_trend', name: '默认多头趋势', description: '趋势分析', category: 'trend' },
        { id: 'ma_golden_cross', name: '均线金叉', description: '均线交叉', category: 'trend' },
        { id: 'bottom_volume', name: '底部放量', description: '底部形态', category: 'pattern' },
        { id: 'growth_quality', name: '成长质量', description: '基本面成长', category: 'framework' },
        { id: 'vcp_breakout', name: 'VCP 波动收敛突破', description: 'VCP 量价策略', category: 'quant' },
        { id: 'turtle_donchian', name: '海龟唐奇安趋势', description: '海龟趋势策略', category: 'quant' },
      ],
      default_skill_id: 'bull_trend',
    });

    render(
      <MemoryRouter initialEntries={['/chat']}>
        <ChatPage />
      </MemoryRouter>,
    );

    const quantPill = await screen.findByRole('button', { name: '量化因子 (2)' });
    fireEvent.click(quantPill);

    expect(screen.queryByRole('checkbox', { name: '均线金叉' })).not.toBeInTheDocument();
    const vcpBox = screen.getByRole('checkbox', { name: 'VCP 波动收敛突破' });
    fireEvent.click(vcpBox);
    expect(vcpBox).toBeChecked();

    fireEvent.click(screen.getByRole('button', { name: '趋势顺势 (2)' }));
    const maBox = screen.getByRole('checkbox', { name: '均线金叉' });
    fireEvent.click(maBox);
    expect(maBox).toBeChecked();

    fireEvent.change(screen.getByPlaceholderText(/分析 600519/), {
      target: { value: '综合分析 600519' },
    });
    fireEvent.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => {
      expect(mockStartStream).toHaveBeenCalledWith(
        expect.objectContaining({
          skills: expect.arrayContaining(['vcp_breakout', 'ma_golden_cross']),
        }),
        expect.any(Object),
      );
    });
  });
});

const LanguageSwitchControl = () => {
  const { setLanguage } = useUiLanguage();
  return (
    <button type="button" onClick={() => setLanguage('zh')}>
      Switch to ZH
    </button>
  );
};

describe('ChatPage English UI localization', () => {
  it('renders Ask AI header, sidebar, empty state, composer, and context compression in English', async () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');

    render(
      <UiLanguageProvider>
        <MemoryRouter initialEntries={['/chat']}>
          <ChatPage />
        </MemoryRouter>
      </UiLanguageProvider>,
    );

    expect(document.title).toBe('Ask AI - DSA');
    expect(await screen.findByRole('heading', { name: 'Ask AI' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'History' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Start new chat' })).toBeInTheDocument();
    expect(screen.getByText('2 messages')).toBeInTheDocument();
    expect(screen.getByText('Start asking')).toBeInTheDocument();
    expect(
      screen.getByPlaceholderText('e.g. Analyze AAPL / Is Apple a buy now? (Enter to send, Shift+Enter for new line)'),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Send' })).toBeInTheDocument();
    expect(screen.getByText('Context compression')).toBeInTheDocument();
    expect(screen.getByText('Save tokens on long chats')).toBeInTheDocument();
    expect(screen.getByText('Disabled')).toBeInTheDocument();

    const compressionToggle = await screen.findByRole('checkbox', { name: /Context compression/ });
    await waitFor(() => expect(compressionToggle).not.toBeDisabled());
    fireEvent.click(compressionToggle);
    await waitFor(() => expect(screen.getByText('Enabled')).toBeInTheDocument());
  });

  it('renders message actions, thinking summary, delete modal, watchlist feedback, and markdown export in English', async () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');
    mockStoreState.messages = [
      { id: 'user-1', role: 'user', content: 'Analyze 600519' },
      {
        id: 'assistant-1',
        role: 'assistant',
        content: 'Strong uptrend.',
        skillName: 'Trend Analysis',
        thinkingSteps: [
          { type: 'thinking', step: 1 },
          { type: 'tool_done', tool: 'get_quote', display_name: 'Quote', duration: 1.2, success: true },
        ],
      },
    ];
    mockStoreState.activeStockContext = {
      stock_code: '600519',
      canonical_id: 'sh600519',
      stock_name: 'Kweichow Moutai',
      asset_type: 'stock',
    };
    mockAddToWatchlist.mockResolvedValue(['600519']);

    const capturedBlobs: Blob[] = [];
    const originalCreateObjectURL = URL.createObjectURL;
    const originalRevokeObjectURL = URL.revokeObjectURL;
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      writable: true,
      value: vi.fn((blob: Blob) => {
        capturedBlobs.push(blob);
        return 'blob:chat-msg-test';
      }),
    });
    Object.defineProperty(URL, 'revokeObjectURL', {
      configurable: true,
      writable: true,
      value: vi.fn(),
    });
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    try {
      render(
        <UiLanguageProvider>
          <MemoryRouter initialEntries={['/chat']}>
            <ChatPage />
          </MemoryRouter>
        </UiLanguageProvider>,
      );

      expect(await screen.findByRole('button', { name: 'Export session as Markdown' })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Send to configured notification bot/email' })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Copy' })).toBeInTheDocument();

      expect(screen.getByText('Thinking process')).toBeInTheDocument();
      expect(screen.getByText('1 tool call · 1.2s')).toBeInTheDocument();
      fireEvent.click(screen.getByText('Thinking process'));
      expect(await screen.findByText('Step 1: Thinking')).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Export message as Markdown' }));
      expect(capturedBlobs).toHaveLength(1);
      const exportedMarkdown = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result));
        reader.onerror = () => reject(reader.error);
        reader.readAsText(capturedBlobs[0]);
      });
      expect(exportedMarkdown).toContain('# AI Response · Trend Analysis');

      fireEvent.click(screen.getByRole('button', { name: 'Add to watchlist' }));
      await waitFor(() => expect(mockAddToWatchlist).toHaveBeenCalledWith('600519'));
      expect(await screen.findByText('Added 600519 to watchlist')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Remove from watchlist' })).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: /Delete conversation 请简要分析 600519/ }));
      expect(await screen.findByText('Once deleted, this conversation cannot be recovered. Delete it?')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Delete' })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Cancel' })).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    } finally {
      clickSpy.mockRestore();
      Object.defineProperty(URL, 'createObjectURL', {
        configurable: true,
        writable: true,
        value: originalCreateObjectURL,
      });
      Object.defineProperty(URL, 'revokeObjectURL', {
        configurable: true,
        writable: true,
        value: originalRevokeObjectURL,
      });
    }
  });

  it('renders empty sidebar and connecting stage in English and keeps context compression error localized across language toggle without refetching', async () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');
    mockStoreState.sessions = [];
    mockStoreState.loading = true;
    mockStoreState.progressSteps = [];
    mockGetSystemConfig.mockRejectedValue(createParsedApiError({ title: 'Error', message: '', category: 'unknown' }));

    render(
      <UiLanguageProvider>
        <MemoryRouter initialEntries={['/chat']}>
          <LanguageSwitchControl />
          <ChatPage />
        </MemoryRouter>
      </UiLanguageProvider>,
    );

    expect(await screen.findByText('No chat history yet')).toBeInTheDocument();
    expect(screen.getByText('Connecting...')).toBeInTheDocument();
    expect(await screen.findByText('Unable to load context compression setting')).toBeInTheDocument();
    expect(mockGetSystemConfig).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: 'Switch to ZH' }));
    expect(await screen.findByText('无法读取上下文压缩配置')).toBeInTheDocument();
    expect(mockGetSystemConfig).toHaveBeenCalledTimes(1);
  });

  it('localizes multi-skill badges with English delimiters, passes language to exports, and updates watchlist/send toast on language switch', async () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');
    mockStoreState.messages = [
      { id: 'user-1', role: 'user', content: 'Analyze 600519' },
      {
        id: 'assistant-1',
        role: 'assistant',
        content: 'Bullish alignment',
        skills: ['chan_theory', 'ma_golden_cross'],
        skillNames: ['缠论', '均线金叉'],
      },
    ];
    mockStoreState.activeStockContext = {
      stock_code: '600519',
      canonical_id: 'sh600519',
      stock_name: 'Kweichow Moutai',
      asset_type: 'stock',
    };
    mockAddToWatchlist.mockResolvedValue(['600519']);
    mockFormatSessionForNotification.mockReturnValue('# Ask AI Session');

    const capturedBlobs: Blob[] = [];
    const originalCreateObjectURL = URL.createObjectURL;
    const originalRevokeObjectURL = URL.revokeObjectURL;
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      writable: true,
      value: vi.fn((blob: Blob) => {
        capturedBlobs.push(blob);
        return 'blob:multi-skill-test';
      }),
    });
    Object.defineProperty(URL, 'revokeObjectURL', {
      configurable: true,
      writable: true,
      value: vi.fn(),
    });
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    try {
      render(
        <UiLanguageProvider>
          <MemoryRouter initialEntries={['/chat']}>
            <LanguageSwitchControl />
            <ChatPage />
          </MemoryRouter>
        </UiLanguageProvider>,
      );

      expect(await screen.findByText('Chan Theory, MA Golden Cross')).toBeInTheDocument();
      expect(screen.getByLabelText('Skill Chan Theory, MA Golden Cross')).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Export session as Markdown' }));
      expect(mockDownloadSession).toHaveBeenCalledWith(mockStoreState.messages, 'en', expect.any(Array));

      fireEvent.click(screen.getByRole('button', { name: 'Send to configured notification bot/email' }));
      await waitFor(() => {
        expect(mockFormatSessionForNotification).toHaveBeenCalledWith(mockStoreState.messages, 'en', expect.any(Array));
      });
      expect(await screen.findByText('Sent to notification channels')).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Export message as Markdown' }));
      const exportedMessage = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result));
        reader.onerror = () => reject(reader.error);
        reader.readAsText(capturedBlobs[0]);
      });
      expect(exportedMessage).toContain('# AI Response · Chan Theory, MA Golden Cross');

      fireEvent.click(screen.getByRole('button', { name: 'Add to watchlist' }));
      expect(await screen.findByText('Added 600519 to watchlist')).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Switch to ZH' }));
      expect(await screen.findByText('已发送到通知渠道')).toBeInTheDocument();
      expect(screen.getByText('已加入自选 600519')).toBeInTheDocument();
    } finally {
      clickSpy.mockRestore();
      Object.defineProperty(URL, 'createObjectURL', {
        configurable: true,
        writable: true,
        value: originalCreateObjectURL,
      });
      Object.defineProperty(URL, 'revokeObjectURL', {
        configurable: true,
        writable: true,
        value: originalRevokeObjectURL,
      });
    }
  });

  it('preserves custom skill names matching built-in IDs and caps EN notification length within 50000 chars', async () => {
    window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');
    mockGetSkills.mockResolvedValue({
      skills: [
        { id: 'ma_golden_cross', name: '均线金叉', description: 'Built-in' },
        { id: 'volume_custom', name: 'ma_golden_cross', description: 'Custom volume rule' },
      ],
      default_skill_id: 'ma_golden_cross',
      default_skill_ids: ['ma_golden_cross'],
    });
    const bodyChunk = 'a'.repeat(1239);
    const longMessages: Message[] = [];
    for (let i = 0; i < 20; i += 1) {
      longMessages.push({ id: `u-${i}`, role: 'user', content: `Q${i}:${bodyChunk.slice(0, 1239 - (`Q${i}:`).length)}` });
      longMessages.push({
        id: `a-${i}`,
        role: 'assistant',
        content: `A${i}:${bodyChunk.slice(0, 1239 - (`A${i}:`).length)}`,
        ...(i === 0 ? { skills: ['volume_custom'], skillNames: ['ma_golden_cross'] } : {}),
      });
    }
    mockStoreState.messages = longMessages;

    const actualExport = await vi.importActual<typeof import('../../utils/chatExport')>('../../utils/chatExport');
    mockFormatSessionForNotification.mockImplementation((msgs, lang, sks) =>
      actualExport.formatSessionForNotification(msgs, lang, sks),
    );

    const capturedBlobs: Blob[] = [];
    const originalCreateObjectURL = URL.createObjectURL;
    const originalRevokeObjectURL = URL.revokeObjectURL;
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      writable: true,
      value: vi.fn((blob: Blob) => {
        capturedBlobs.push(blob);
        return 'blob:custom-skill-test';
      }),
    });
    Object.defineProperty(URL, 'revokeObjectURL', {
      configurable: true,
      writable: true,
      value: vi.fn(),
    });
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    try {
      render(
        <UiLanguageProvider>
          <MemoryRouter initialEntries={['/chat']}>
            <ChatPage />
          </MemoryRouter>
        </UiLanguageProvider>,
      );

      expect(await screen.findByLabelText('Skill ma_golden_cross')).toBeInTheDocument();
      expect(screen.queryByLabelText('Skill MA Golden Cross')).not.toBeInTheDocument();

      fireEvent.click(screen.getAllByRole('button', { name: 'Export message as Markdown' })[0]);
      const exportedMessage = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result));
        reader.onerror = () => reject(reader.error);
        reader.readAsText(capturedBlobs[0]);
      });
      expect(exportedMessage).toContain('# AI Response · ma_golden_cross');
      expect(exportedMessage).not.toContain('MA Golden Cross');

      fireEvent.click(screen.getByRole('button', { name: 'Send to configured notification bot/email' }));
      await waitFor(() => {
        expect(mockSendChat).toHaveBeenCalledTimes(1);
      });
      const sentMarkdown = String(mockSendChat.mock.calls[0][0]);
      expect(sentMarkdown.length).toBeLessThanOrEqual(50_000);
      expect(sentMarkdown).not.toContain('MA Golden Cross');
    } finally {
      clickSpy.mockRestore();
      Object.defineProperty(URL, 'createObjectURL', {
        configurable: true,
        writable: true,
        value: originalCreateObjectURL,
      });
      Object.defineProperty(URL, 'revokeObjectURL', {
        configurable: true,
        writable: true,
        value: originalRevokeObjectURL,
      });
    }
  });
});
