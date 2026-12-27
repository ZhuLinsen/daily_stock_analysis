import { useState } from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { UiLanguageProvider } from '../../../contexts/UiLanguageContext';
import { UI_LANGUAGE_STORAGE_KEY } from '../../../utils/uiLanguage';
import { UiLanguageToggle } from '../../i18n/UiLanguageToggle';
import { LLMChannelEditor } from '../LLMChannelEditor';

const {
  update,
  testLLMChannel,
  discoverLLMChannelModels,
} = vi.hoisted(() => ({
  update: vi.fn(),
  testLLMChannel: vi.fn(),
  discoverLLMChannelModels: vi.fn(),
}));

vi.mock('../../../api/systemConfig', () => ({
  systemConfigApi: {
    update: (...args: unknown[]) => update(...args),
    testLLMChannel: (...args: unknown[]) => testLLMChannel(...args),
    discoverLLMChannelModels: (...args: unknown[]) => discoverLLMChannelModels(...args),
  },
}));

describe('LLMChannelEditor', () => {
  beforeEach(() => {
    update.mockReset();
    testLLMChannel.mockReset();
    discoverLLMChannelModels.mockReset();
  });

  function selectOptionValues(label: string): string[] {
    const select = screen.getByLabelText(label) as HTMLSelectElement;
    return Array.from(select.options).map((option) => option.value);
  }

  const openAiItems = [
    { key: 'LLM_CHANNELS', value: 'openai' },
    { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' },
    { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.openai.com/v1' },
    { key: 'LLM_OPENAI_ENABLED', value: 'true' },
    { key: 'LLM_OPENAI_API_KEY', value: 'secret-key' },
    { key: 'LLM_OPENAI_MODELS', value: 'gpt-4o-mini' },
    { key: 'LITELLM_MODEL', value: 'openai/gpt-4o-mini' },
  ];

  function lastDraftCall(onDraftItemsChange: ReturnType<typeof vi.fn>) {
    const calls = onDraftItemsChange.mock.calls;
    return calls[calls.length - 1]?.[0] || [];
  }

  it.each(['success', 'failure'])('reports save activity until a %s settles, including the post-save refresh', async (outcome) => {
    let resolveUpdate!: (value: { warnings: string[] }) => void;
    let rejectUpdate!: (reason: Error) => void;
    let resolveRefresh!: () => void;
    update.mockReturnValue(new Promise<{ warnings: string[] }>((resolve, reject) => {
      resolveUpdate = resolve;
      rejectUpdate = reject;
    }));
    const onSaved = vi.fn(() => new Promise<void>((resolve) => { resolveRefresh = resolve; }));
    const onSavingChange = vi.fn();
    render(
      <LLMChannelEditor
        items={openAiItems}
        configVersion="v1"
        maskToken="******"
        onSaved={onSaved}
        onSavingChange={onSavingChange}
      />
    );
    expect(onSavingChange).toHaveBeenLastCalledWith(false);
    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    fireEvent.change(await screen.findByLabelText('Base URL'), { target: { value: 'https://draft.example.com/v1' } });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));
    await waitFor(() => expect(onSavingChange).toHaveBeenLastCalledWith(true));

    if (outcome === 'success') {
      await act(async () => resolveUpdate({ warnings: [] }));
      expect(onSaved).toHaveBeenCalledTimes(1);
      expect(onSavingChange).toHaveBeenLastCalledWith(true);
      await act(async () => resolveRefresh());
    } else {
      await act(async () => rejectUpdate(new Error('Save failed')));
      expect(onSaved).not.toHaveBeenCalled();
    }
    await waitFor(() => expect(onSavingChange).toHaveBeenLastCalledWith(false));
  });

  it('reports an empty generation backend draft when channel settings are unchanged', async () => {
    const onDraftItemsChange = vi.fn();
    const { rerender } = render(
      <LLMChannelEditor
        items={openAiItems}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
        onDraftItemsChange={onDraftItemsChange}
      />
    );

    await waitFor(() => expect(onDraftItemsChange).toHaveBeenCalledWith([]));
    expect(onDraftItemsChange).toHaveBeenCalledTimes(1);

    rerender(
      <LLMChannelEditor
        items={openAiItems}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
        onDraftItemsChange={onDraftItemsChange}
      />
    );

    expect(onDraftItemsChange).toHaveBeenCalledTimes(1);
  });

  it('reports unsaved channel edits as generation backend draft items', async () => {
    const onDraftItemsChange = vi.fn();
    render(
      <LLMChannelEditor
        items={openAiItems}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
        onDraftItemsChange={onDraftItemsChange}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    fireEvent.change(await screen.findByLabelText('Base URL'), {
      target: { value: 'https://proxy.example.com/v1' },
    });
    fireEvent.change(screen.getByLabelText('API Key'), {
      target: { value: 'sk-draft' },
    });
    fireEvent.change(screen.getByLabelText('模型（逗号分隔）'), {
      target: { value: 'gpt-4o-mini,gpt-4o' },
    });

    await waitFor(() => {
      const draft = lastDraftCall(onDraftItemsChange);
      expect(draft).toContainEqual({ key: 'LLM_OPENAI_BASE_URL', value: 'https://proxy.example.com/v1' });
      expect(draft).toContainEqual({ key: 'LLM_OPENAI_API_KEY', value: 'sk-draft' });
      expect(draft).toContainEqual({ key: 'LLM_OPENAI_MODELS', value: 'gpt-4o-mini,gpt-4o' });
    });
  });

  it('loads and tests a multi-model Responses API channel without changing public model names', async () => {
    testLLMChannel.mockResolvedValue({ success: true });
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'anspire' },
          { key: 'LLM_ANSPIRE_PROTOCOL', value: 'openai' },
          { key: 'LLM_ANSPIRE_API_SURFACE', value: 'responses' },
          { key: 'LLM_ANSPIRE_BASE_URL', value: 'https://open-gateway.anspire.cn/v6' },
          { key: 'LLM_ANSPIRE_ENABLED', value: 'true' },
          { key: 'LLM_ANSPIRE_API_KEY', value: 'sk-test' },
          { key: 'LLM_ANSPIRE_MODELS', value: 'gpt-5.6-sol,gpt-5.6-terra,gpt-5.6-luna' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /Anspire Open/i }));
    expect(await screen.findByLabelText('API Surface')).toHaveValue('responses');
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));

    await waitFor(() => expect(testLLMChannel).toHaveBeenCalledWith(expect.objectContaining({
      apiSurface: 'responses',
      models: ['gpt-5.6-sol', 'gpt-5.6-terra', 'gpt-5.6-luna'],
    })));
  });

  it.each(['response', 'responses_api', 'responses-api'])(
    'canonicalizes the saved %s API-surface alias before an unrelated save',
    async (apiSurfaceAlias) => {
      update.mockResolvedValue({
        success: true,
        configVersion: 'v2',
        appliedCount: 1,
        skippedMaskedCount: 0,
        reloadTriggered: true,
        updatedKeys: ['LLM_OPENAI_API_SURFACE', 'LLM_OPENAI_BASE_URL'],
        warnings: [],
      });

      render(
        <LLMChannelEditor
          items={[
            ...openAiItems,
            { key: 'LLM_OPENAI_API_SURFACE', value: apiSurfaceAlias },
          ]}
          configVersion="v1"
          maskToken="******"
          onSaved={() => {}}
        />
      );

      fireEvent.click(screen.getByRole('button', { name: /OpenAI/i }));
      expect(await screen.findByLabelText('API Surface')).toHaveValue('responses');
      fireEvent.change(screen.getByLabelText('Base URL'), {
        target: { value: 'https://proxy.example.com/v1' },
      });
      fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

      await waitFor(() => expect(update).toHaveBeenCalled());
      const updateItemMap = new Map(
        update.mock.calls[0][0].items.map((item: { key: string; value: string }) => [item.key, item.value]),
      );
      expect(updateItemMap.get('LLM_OPENAI_API_SURFACE')).toBe('responses');
    },
  );

  it('preserves an invalid saved API surface during an unrelated save', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_OPENAI_BASE_URL'],
      warnings: [],
    });

    render(
      <LLMChannelEditor
        items={[
          ...openAiItems,
          { key: 'LLM_OPENAI_API_SURFACE', value: 'respones' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI/i }));
    expect(await screen.findByLabelText('API Surface')).toHaveValue('respones');
    expect(screen.getByRole('option', { name: '无效配置：respones' })).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Base URL'), {
      target: { value: 'https://proxy.example.com/v1' },
    });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => expect(update).toHaveBeenCalled());
    const updateItemMap = new Map(
      update.mock.calls[0][0].items.map((item: { key: string; value: string }) => [item.key, item.value]),
    );
    expect(updateItemMap.get('LLM_OPENAI_API_SURFACE')).toBe('respones');
  });

  it('allows an invalid Hermes API surface to be repaired to chat completions', async () => {
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'hermes' },
          { key: 'LLM_HERMES_PROTOCOL', value: 'openai' },
          { key: 'LLM_HERMES_API_SURFACE', value: 'responses' },
          { key: 'LLM_HERMES_ENABLED', value: 'true' },
          { key: 'LLM_HERMES_API_KEY', value: 'sk-hermes-test-value' },
          { key: 'LLM_HERMES_MODELS', value: 'hermes-agent' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /Hermes/i }));
    const apiSurface = await screen.findByLabelText('API Surface');
    expect(apiSurface).toHaveValue('responses');
    expect(apiSurface).toBeEnabled();

    fireEvent.change(apiSurface, { target: { value: 'chat_completions' } });
    expect(apiSurface).toHaveValue('chat_completions');
  });

  it('returns to an empty generation backend draft after channel edits are restored', async () => {
    const onDraftItemsChange = vi.fn();
    const onDirtyChange = vi.fn();
    render(
      <LLMChannelEditor
        items={openAiItems}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
        onDraftItemsChange={onDraftItemsChange}
        onDirtyChange={onDirtyChange}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    const baseUrlInput = await screen.findByLabelText('Base URL');
    fireEvent.change(baseUrlInput, { target: { value: 'https://proxy.example.com/v1' } });
    await waitFor(() => expect(lastDraftCall(onDraftItemsChange)).toContainEqual({
      key: 'LLM_OPENAI_BASE_URL',
      value: 'https://proxy.example.com/v1',
    }));

    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    fireEvent.change(baseUrlInput, { target: { value: 'https://api.openai.com/v1' } });

    await waitFor(() => {
      expect(lastDraftCall(onDraftItemsChange)).toEqual([]);
      expect(onDirtyChange).toHaveBeenLastCalledWith(false);
    });
  });

  it('resets local channel drafts when the page reset token changes', async () => {
    const onDirtyChange = vi.fn();
    const props = { items: openAiItems, configVersion: 'v1', maskToken: '******', onSaved: () => {}, onDirtyChange };
    const { rerender } = render(<LLMChannelEditor {...props} draftResetToken={0} />);
    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    fireEvent.change(await screen.findByLabelText('渠道名称'), { target: { value: '' } });
    await waitFor(() => expect(onDirtyChange).toHaveBeenLastCalledWith(true));
    rerender(<LLMChannelEditor {...props} draftResetToken={1} />);
    await waitFor(() => expect(onDirtyChange).toHaveBeenLastCalledWith(false));
    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    expect(await screen.findByLabelText('渠道名称')).toHaveValue('openai');
  });

  it('does not emit invalid channel env keys while the channel name is empty', async () => {
    const onDraftItemsChange = vi.fn();
    const onDirtyChange = vi.fn();
    render(
      <LLMChannelEditor
        items={openAiItems}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
        onDraftItemsChange={onDraftItemsChange}
        onDirtyChange={onDirtyChange}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    fireEvent.change(await screen.findByLabelText('渠道名称'), { target: { value: '' } });

    await waitFor(() => {
      expect(lastDraftCall(onDraftItemsChange)).toEqual([]);
      expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    });
    expect(onDraftItemsChange.mock.calls.flatMap((call) => call[0]).some((item) => item.key.startsWith('LLM__'))).toBe(false);
  });

  it('renders API Key input with controlled visibility', async () => {
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'openai' },
          { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' },
          { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.openai.com/v1' },
          { key: 'LLM_OPENAI_ENABLED', value: 'true' },
          { key: 'LLM_OPENAI_API_KEY', value: 'secret-key' },
          { key: 'LLM_OPENAI_MODELS', value: 'gpt-4o-mini' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));

    const input = await screen.findByLabelText('API Key');
    expect(input).toHaveAttribute('type', 'password');

    fireEvent.click(screen.getByRole('button', { name: '显示内容' }));
    expect(input).toHaveAttribute('type', 'text');
  });

  it('shows help dialogs for channel editor fields', async () => {
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_PROTOCOL', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_BASE_URL', value: 'https://api.deepseek.com' },
          { key: 'LLM_DEEPSEEK_ENABLED', value: 'true' },
          { key: 'LLM_DEEPSEEK_API_KEY', value: 'sk-test' },
          { key: 'LLM_DEEPSEEK_MODELS', value: 'deepseek-v4-flash' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /DeepSeek 官方/i }));
    fireEvent.click(await screen.findByRole('button', { name: '查看 Base URL 配置说明' }));

    expect(screen.getByRole('dialog', { name: 'Base URL' })).toBeInTheDocument();
    expect(screen.getByText('该渠道的接口根地址。')).toBeInTheDocument();
    expect(screen.getByText('LLM_DEEPSEEK_BASE_URL=https://api.deepseek.com')).toBeInTheDocument();

    fireEvent.keyDown(document, { key: 'Escape' });
    fireEvent.click(await screen.findByRole('button', { name: '查看 Temperature 配置说明' }));

    expect(screen.getByRole('dialog', { name: 'Temperature' })).toBeInTheDocument();
    expect(screen.getByText('运行时统一采样温度。')).toBeInTheDocument();

    fireEvent.keyDown(document, { key: 'Escape' });
    fireEvent.click(await screen.findByRole('button', { name: '查看 运行时能力检测 配置说明' }));

    expect(screen.getByRole('dialog', { name: '运行时能力检测' })).toBeInTheDocument();
    expect(screen.getByText('选择能力后点击检测；检测会发起真实 LLM 请求。')).toBeInTheDocument();
  });

  it('hides LiteLLM wording when advanced YAML routing is enabled', () => {
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'openai' },
          { key: 'LITELLM_CONFIG', value: './litellm_config.yaml' },
          { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' },
          { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.openai.com/v1' },
          { key: 'LLM_OPENAI_ENABLED', value: 'true' },
          { key: 'LLM_OPENAI_API_KEY', value: 'secret-key' },
          { key: 'LLM_OPENAI_MODELS', value: 'gpt-4o-mini' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    expect(screen.getByText(/检测到已配置高级模型路由 YAML/i)).toBeInTheDocument();
    expect(screen.getByText(/运行时主模型 \/ 备选模型 \/ Vision \/ Temperature 仍由下方通用字段决定/i)).toBeInTheDocument();
    expect(screen.queryByText(/LiteLLM/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/LITELLM_CONFIG/i)).not.toBeInTheDocument();
  });

  it('excludes Hermes-only route from Agent and Vision runtime selects', () => {
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'hermes' },
          { key: 'LLM_HERMES_PROTOCOL', value: 'openai' },
          { key: 'LLM_HERMES_BASE_URL', value: 'http://127.0.0.1:8642/v1' },
          { key: 'LLM_HERMES_ENABLED', value: 'true' },
          { key: 'LLM_HERMES_API_KEY', value: '******' },
          { key: 'LLM_HERMES_MODELS', value: 'hermes-agent' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    expect(selectOptionValues('主模型')).toContain('openai/hermes-agent');
    expect(selectOptionValues('Agent 主模型')).not.toContain('openai/hermes-agent');
    expect(selectOptionValues('Vision 模型')).not.toContain('openai/hermes-agent');
  });

  it('keeps mixed Hermes route for Agent but excludes it from Vision', () => {
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'hermes,remote,pure' },
          { key: 'LLM_HERMES_PROTOCOL', value: 'openai' },
          { key: 'LLM_HERMES_BASE_URL', value: 'http://127.0.0.1:8642/v1' },
          { key: 'LLM_HERMES_ENABLED', value: 'true' },
          { key: 'LLM_HERMES_API_KEY', value: '******' },
          { key: 'LLM_HERMES_MODELS', value: 'shared-route' },
          { key: 'LLM_REMOTE_PROTOCOL', value: 'openai' },
          { key: 'LLM_REMOTE_BASE_URL', value: 'https://api.example.com/v1' },
          { key: 'LLM_REMOTE_ENABLED', value: 'true' },
          { key: 'LLM_REMOTE_API_KEY', value: 'sk-remote' },
          { key: 'LLM_REMOTE_MODELS', value: 'shared-route' },
          { key: 'LLM_PURE_PROTOCOL', value: 'openai' },
          { key: 'LLM_PURE_BASE_URL', value: 'https://api.example.com/v1' },
          { key: 'LLM_PURE_ENABLED', value: 'true' },
          { key: 'LLM_PURE_API_KEY', value: 'sk-pure' },
          { key: 'LLM_PURE_MODELS', value: 'pure-route' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    expect(selectOptionValues('主模型')).not.toContain('openai/shared-route');
    expect(selectOptionValues('主模型')).toContain('openai/pure-route');
    expect(selectOptionValues('Agent 主模型')).toContain('openai/shared-route');
    expect(selectOptionValues('Vision 模型')).not.toContain('openai/shared-route');
  });

  it('rejects bare mixed Hermes route before saving runtime generation config', async () => {
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'hermes,remote' },
          { key: 'LITELLM_MODEL', value: 'shared-route' },
          { key: 'LLM_HERMES_PROTOCOL', value: 'openai' },
          { key: 'LLM_HERMES_BASE_URL', value: 'http://127.0.0.1:8642/v1' },
          { key: 'LLM_HERMES_ENABLED', value: 'true' },
          { key: 'LLM_HERMES_API_KEY', value: 'sk-hermes' },
          { key: 'LLM_HERMES_MODELS', value: 'shared-route' },
          { key: 'LLM_REMOTE_PROTOCOL', value: 'openai' },
          { key: 'LLM_REMOTE_BASE_URL', value: 'https://api.example.com/v1' },
          { key: 'LLM_REMOTE_ENABLED', value: 'true' },
          { key: 'LLM_REMOTE_API_KEY', value: 'sk-remote' },
          { key: 'LLM_REMOTE_MODELS', value: 'shared-route' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.change(screen.getByRole('slider'), { target: { value: '0.2' } });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    expect(await screen.findByText(/Mixed Hermes\/non-Hermes route 暂不支持作为主生成或备选模型/i)).toBeInTheDocument();
    expect(update).not.toHaveBeenCalled();
  });

  it('does not test runtime-only masked Hermes secrets from the settings UI', async () => {
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'hermes' },
          { key: 'LLM_HERMES_PROTOCOL', value: 'openai' },
          { key: 'LLM_HERMES_BASE_URL', value: 'http://127.0.0.1:8642/v1' },
          { key: 'LLM_HERMES_ENABLED', value: 'true' },
          { key: 'LLM_HERMES_API_KEY', value: '******', rawValueExists: false },
          { key: 'LLM_HERMES_MODELS', value: 'hermes-agent' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /Hermes/i }));
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    fireEvent.click(screen.getByRole('button', { name: '获取模型' }));
    fireEvent.click(screen.getByLabelText('JSON'));
    fireEvent.click(screen.getByRole('button', { name: '检测能力' }));

    const messages = await screen.findAllByText(/运行时注入的 Hermes Key 不会回传/i);
    expect(messages.length).toBeGreaterThanOrEqual(3);
    expect(testLLMChannel).not.toHaveBeenCalled();
    expect(discoverLLMChannelModels).not.toHaveBeenCalled();
  });

  it('resets a saved Hermes key draft after the server masks it during a Base URL refresh', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 2,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_HERMES_API_KEY', 'LLM_HERMES_BASE_URL'],
      warnings: [],
    });
    const initialItems = [
      { key: 'LLM_CHANNELS', value: 'hermes' },
      { key: 'LLM_HERMES_PROTOCOL', value: 'openai' },
      { key: 'LLM_HERMES_BASE_URL', value: 'http://127.0.0.1:8642/v1' },
      { key: 'LLM_HERMES_ENABLED', value: 'true' },
      { key: 'LLM_HERMES_API_KEY', value: '******', rawValueExists: true },
      { key: 'LLM_HERMES_MODELS', value: 'hermes-agent' },
    ];
    const refreshedItems = [
      ...initialItems.map((item) => item.key === 'LLM_HERMES_BASE_URL'
        ? { ...item, value: 'http://127.0.0.1:8643/v1' }
        : item),
    ];
    const onSaved = vi.fn(async () => {
      rerender(
        <LLMChannelEditor
          items={refreshedItems}
          configVersion="v2"
          maskToken="******"
          onSaved={onSaved}
        />,
      );
    });
    const { rerender } = render(
      <LLMChannelEditor
        items={initialItems}
        configVersion="v1"
        maskToken="******"
        onSaved={onSaved}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Hermes/i }));
    fireEvent.change(screen.getByLabelText('Base URL'), {
      target: { value: 'http://127.0.0.1:8643/v1' },
    });
    fireEvent.change(screen.getByLabelText('API Key'), {
      target: { value: 'sk-hermes-rotated' },
    });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => expect(screen.getByText('AI 配置已保存')).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: /Hermes/i }));
    expect(screen.getByLabelText('API Key')).toHaveValue('******');
    expect(screen.getByLabelText('Base URL')).toHaveValue('http://127.0.0.1:8643/v1');
  });

  it('resets a rotated Hermes key when the refreshed masked fingerprint is unchanged', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_HERMES_API_KEY'],
      warnings: [],
    });
    const items = [
      { key: 'LLM_CHANNELS', value: 'hermes' },
      { key: 'LLM_HERMES_PROTOCOL', value: 'openai' },
      { key: 'LLM_HERMES_BASE_URL', value: 'http://127.0.0.1:8642/v1' },
      { key: 'LLM_HERMES_ENABLED', value: 'true' },
      { key: 'LLM_HERMES_API_KEY', value: '******', rawValueExists: true },
      { key: 'LLM_HERMES_MODELS', value: 'hermes-agent' },
    ];
    const onDirtyChange = vi.fn();
    const onSaved = vi.fn();
    const rendered = render(
      <LLMChannelEditor
        items={items}
        configVersion="v1"
        maskToken="******"
        onSaved={onSaved}
        onDirtyChange={onDirtyChange}
      />,
    );
    onSaved.mockImplementation(async () => {
      rendered.rerender(
        <LLMChannelEditor
          items={items}
          configVersion="v2"
          maskToken="******"
          onSaved={onSaved}
          onDirtyChange={onDirtyChange}
        />,
      );
    });

    fireEvent.click(screen.getByRole('button', { name: /Hermes/i }));
    fireEvent.change(screen.getByLabelText('API Key'), { target: { value: 'sk-hermes-rotated' } });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => {
      expect(screen.getByText('AI 配置已保存')).toBeInTheDocument();
      expect(onDirtyChange).toHaveBeenLastCalledWith(false);
    });
    expect(screen.getByLabelText('API Key')).toHaveValue('******');
    expect(screen.getByLabelText('API Key')).not.toHaveValue('sk-hermes-rotated');
  });

  it('does not submit YAML-owned runtime aliases when saving a fallback channel', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_FALLBACK_BASE_URL'],
      warnings: [],
    });
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'fallback', rawValueExists: false },
          { key: 'LITELLM_CONFIG', value: '/etc/dsa/litellm.yaml', rawValueExists: false },
          { key: 'LLM_FALLBACK_PROTOCOL', value: 'openai', rawValueExists: true },
          { key: 'LLM_FALLBACK_BASE_URL', value: 'https://old.example/v1', rawValueExists: true },
          { key: 'LLM_FALLBACK_ENABLED', value: 'true', rawValueExists: true },
          { key: 'LLM_FALLBACK_API_KEY', value: 'sk-fallback', rawValueExists: true },
          { key: 'LLM_FALLBACK_MODELS', value: 'openai/fallback', rawValueExists: true },
        ]}
        configVersion="v1"
        maskToken="******"
        llmYamlActive
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /fallback/i }));
    fireEvent.change(await screen.findByLabelText('Base URL'), { target: { value: 'https://new.example/v1' } });
    fireEvent.click(screen.getByRole('button', { name: '保存渠道配置' }));

    await waitFor(() => expect(update).toHaveBeenCalled());
    const keys = update.mock.calls[0][0].items.map((item: { key: string }) => item.key);
    expect(keys).toContain('LLM_FALLBACK_BASE_URL');
    expect(keys).not.toContain('LITELLM_MODEL');
    expect(keys).not.toContain('VISION_MODEL');
    expect(keys).not.toContain('AGENT_LITELLM_MODEL');
    expect(keys).not.toContain('LITELLM_FALLBACK_MODELS');
  });

  it('keeps pure non-Hermes route in Agent and Vision runtime selects', () => {
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'remote' },
          { key: 'LLM_REMOTE_PROTOCOL', value: 'openai' },
          { key: 'LLM_REMOTE_BASE_URL', value: 'https://api.example.com/v1' },
          { key: 'LLM_REMOTE_ENABLED', value: 'true' },
          { key: 'LLM_REMOTE_API_KEY', value: 'sk-remote' },
          { key: 'LLM_REMOTE_MODELS', value: 'gpt-4o-mini' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    expect(selectOptionValues('主模型')).toContain('openai/gpt-4o-mini');
    expect(selectOptionValues('Agent 主模型')).toContain('openai/gpt-4o-mini');
    expect(selectOptionValues('Vision 模型')).toContain('openai/gpt-4o-mini');
  });

  it('keeps minimax-prefixed models in runtime selections', () => {
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'openai' },
          { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' },
          { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.example.com/v1' },
          { key: 'LLM_OPENAI_ENABLED', value: 'true' },
          { key: 'LLM_OPENAI_API_KEY', value: 'secret-key' },
          { key: 'LLM_OPENAI_MODELS', value: 'minimax/MiniMax-M1' },
        ]}
        configVersion="v1"
        maskToken="******"
        modelProviderPrefixes={['minimax', 'openai']}
        onSaved={() => {}}
      />
    );

    const primaryModelSelect = screen.getByRole('combobox', { name: '主模型' });
    const agentModelSelect = screen.getByRole('combobox', { name: 'Agent 主模型' });
    const visionModelSelect = screen.getByRole('combobox', { name: 'Vision 模型' });

    expect(within(primaryModelSelect).getByRole('option', { name: 'minimax/MiniMax-M1' })).toBeInTheDocument();
    expect(within(agentModelSelect).getByRole('option', { name: 'minimax/MiniMax-M1' })).toBeInTheDocument();
    expect(within(visionModelSelect).getByRole('option', { name: 'minimax/MiniMax-M1' })).toBeInTheDocument();
  });

  it('starts with Modelflare and creates its OpenAI-compatible channel draft', async () => {
    render(
      <LLMChannelEditor
        items={[]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    const providerSelect = screen.getByRole('combobox', { name: '' });
    expect(providerSelect).toHaveValue('modelflare');
    expect(within(providerSelect).getAllByRole('option').filter((option) => (
      (option as HTMLOptionElement).value !== ''
    ))[0]).toHaveValue('modelflare');
    fireEvent.click(screen.getByRole('button', { name: '+ 添加渠道' }));

    await screen.findByRole('button', { name: /Modelflare（聚合平台）/i });
    expect(screen.getByLabelText('渠道名称')).toHaveValue('modelflare');
    expect(screen.getByLabelText('Base URL')).toHaveValue('https://modelflare.dev/v1');
    expect(screen.getByLabelText('模型（逗号分隔）')).toHaveValue('gpt-6.1-sol');
    expect(screen.getByLabelText('API Key')).toHaveValue('');
    expect(screen.getByRole('link', { name: 'Modelflare 专属注册' })).toHaveAttribute(
      'href', 'https://modelflare.dev/sign-up?utm_source=daily_stock_analysis&utm_campaign=app',
    );
  });

  it('shows inherited Modelflare models from existing global settings without auto-saving', async () => {
    render(<LLMChannelEditor items={[
      { key: 'LLM_CHANNELS', value: 'modelflare' },
      { key: 'LITELLM_MODEL', value: 'openai/account-model' },
      { key: 'LITELLM_FALLBACK_MODELS', value: 'openai/fallback-model' },
    ]} configVersion="v1" maskToken="******" onSaved={() => {}} />);
    fireEvent.click(await screen.findByRole('button', { name: /Modelflare（聚合平台）/i }));
    expect(screen.getByLabelText('模型（逗号分隔）')).toHaveValue('openai/account-model,openai/fallback-model');
    expect(update).not.toHaveBeenCalled();
  });

  it('shows the Modelflare default without requiring a primary model or auto-saving', async () => {
    render(<LLMChannelEditor items={[
      { key: 'LLM_CHANNELS', value: 'modelflare' },
    ]} configVersion="v1" maskToken="******" onSaved={() => {}} />);
    fireEvent.click(await screen.findByRole('button', { name: /Modelflare（聚合平台）/i }));
    expect(screen.getByLabelText('模型（逗号分隔）')).toHaveValue('openai/gpt-6.1-sol');
    expect(update).not.toHaveBeenCalled();
  });

  it('loads MODELFLARE_KEY alone and saves a key edit without persisting inferred defaults', async () => {
    update.mockResolvedValue({ success: true, configVersion: 'v2', appliedCount: 1,
      skippedMaskedCount: 0, reloadTriggered: true, updatedKeys: ['MODELFLARE_KEY'], warnings: [] });
    render(<LLMChannelEditor items={[
      { key: 'MODELFLARE_KEY', value: 'sk-existing', rawValueExists: true },
    ]} configVersion="v1" maskToken="******" onSaved={() => {}} />);
    fireEvent.click(await screen.findByRole('button', { name: /Modelflare（聚合平台）/i }));
    expect(screen.getByLabelText('API Key')).toHaveValue('sk-existing');
    expect(screen.getByLabelText('模型（逗号分隔）')).toHaveValue('openai/gpt-6.1-sol');
    expect(update).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText('API Key'), { target: { value: 'sk-new' } });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));
    await waitFor(() => expect(update).toHaveBeenCalled());
    expect(update.mock.calls[0][0].items).toEqual([{ key: 'MODELFLARE_KEY', value: 'sk-new' }]);
  });

  it('preserves a local channel draft when a generic shorthand key is cleared and re-entered', async () => {
    const initialItems = [
      { key: 'LLM_CHANNELS', value: 'modelflare' },
      { key: 'MODELFLARE_KEY', value: 'sk-existing', rawValueExists: true },
    ];
    const { rerender } = render(
      <LLMChannelEditor
        items={initialItems}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(await screen.findByRole('button', { name: /Modelflare（聚合平台）/i }));
    const baseUrl = screen.getByLabelText('Base URL');
    fireEvent.change(baseUrl, { target: { value: 'https://draft.example/v1' } });

    rerender(
      <LLMChannelEditor
        items={[
          { key: 'MODELFLARE_KEY', value: '', rawValueExists: true },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    rerender(
      <LLMChannelEditor
        items={[
          { key: 'MODELFLARE_KEY', value: 'sk-new', rawValueExists: true },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(await screen.findByRole('button', { name: /Modelflare（聚合平台）/i }));
    await waitFor(() => expect(screen.getByLabelText('Base URL')).toHaveValue('https://draft.example/v1'));
    expect(screen.getByLabelText('API Key')).toHaveValue('sk-new');
  });

  it('drops an unchanged inferred Modelflare row when its shorthand key is cleared externally', async () => {
    const { rerender } = render(
      <LLMChannelEditor
        items={[{ key: 'MODELFLARE_KEY', value: 'sk-existing', rawValueExists: true }]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    expect(screen.getByRole('button', { name: /Modelflare（聚合平台）/i })).toBeInTheDocument();
    rerender(
      <LLMChannelEditor
        items={[{ key: 'MODELFLARE_KEY', value: '', rawValueExists: true }]}
        configVersion="v2"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    await waitFor(() => {
      expect(screen.queryByRole('button', { name: /Modelflare（聚合平台）/i })).not.toBeInTheDocument();
    });
  });

  it('keeps a locally removed channel deleted when another channel draft changes', async () => {
    const initialItems = [
      { key: 'LLM_CHANNELS', value: 'modelflare,secondary' },
      { key: 'MODELFLARE_KEY', value: 'sk-modelflare', rawValueExists: true },
      { key: 'LLM_MODELFLARE_BASE_URL', value: 'https://modelflare.example/v1' },
      { key: 'LLM_MODELFLARE_MODELS', value: 'openai/model' },
      { key: 'LLM_SECONDARY_BASE_URL', value: 'https://secondary.example/v1' },
      { key: 'LLM_SECONDARY_API_KEY', value: 'sk-secondary', rawValueExists: true },
      { key: 'LLM_SECONDARY_MODELS', value: 'secondary/model' },
    ];
    const { rerender } = render(
      <LLMChannelEditor
        items={initialItems}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(await screen.findByRole('button', { name: /secondary/i }));
    const removeButtons = screen.getAllByRole('button', { name: '✕' });
    fireEvent.click(removeButtons[removeButtons.length - 1]);
    expect(screen.queryByRole('button', { name: /secondary/i })).not.toBeInTheDocument();

    rerender(
      <LLMChannelEditor
        items={initialItems.map((item) => item.key === 'MODELFLARE_KEY'
          ? { ...item, value: 'sk-new' }
          : item)}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    await waitFor(() => {
      expect(screen.queryByRole('button', { name: /secondary/i })).not.toBeInTheDocument();
    });
  });

  it('does not append Modelflare to explicitly declared channels when its shorthand key exists', () => {
    render(<LLMChannelEditor items={[
      ...openAiItems, { key: 'MODELFLARE_KEY', value: 'sk-existing' },
    ]} configVersion="v1" maskToken="******" onSaved={() => {}} />);
    expect(screen.queryByRole('button', { name: /Modelflare（聚合平台）/i })).not.toBeInTheDocument();
  });

  it('clears the shorthand key when removing its inferred channel', async () => {
    const onDraftItemsChange = vi.fn();
    render(<LLMChannelEditor items={[
      { key: 'MODELFLARE_KEY', value: 'sk-existing', rawValueExists: true },
    ]} configVersion="v1" maskToken="******" onSaved={() => {}} onDraftItemsChange={onDraftItemsChange} />);
    fireEvent.click(screen.getByRole('button', { name: '✕' }));
    await waitFor(() => expect(lastDraftCall(onDraftItemsChange)).toContainEqual({ key: 'MODELFLARE_KEY', value: '' }));
  });

  it('clears MODELFLARE_KEY when removing an explicitly declared Modelflare channel', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_CHANNELS', 'MODELFLARE_KEY'],
      warnings: [],
    });
    const initialItems = [
      { key: 'LLM_CHANNELS', value: 'modelflare' },
      { key: 'MODELFLARE_KEY', value: 'sk-existing', rawValueExists: true },
      { key: 'LLM_MODELFLARE_BASE_URL', value: 'https://custom.modelflare.example/v1' },
      { key: 'LLM_MODELFLARE_MODELS', value: 'openai/model' },
    ];
    const { rerender } = render(
      <LLMChannelEditor
        items={initialItems}
        configVersion="v1"
        maskToken="******"
        onSaved={async () => {
          rerender(
            <LLMChannelEditor
              items={[
                { key: 'LLM_CHANNELS', value: '', rawValueExists: true },
                { key: 'MODELFLARE_KEY', value: '', rawValueExists: true },
              ]}
              configVersion="v2"
              maskToken="******"
              onSaved={() => {}}
            />,
          );
        }}
      />,
    );

    fireEvent.click(await screen.findByRole('button', { name: /Modelflare（聚合平台）/i }));
    fireEvent.click(screen.getByRole('button', { name: '✕' }));
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => {
      expect(update).toHaveBeenCalled();
      expect(update.mock.calls[0][0].items).toContainEqual({ key: 'MODELFLARE_KEY', value: '' });
      expect(screen.queryByRole('button', { name: /Modelflare（聚合平台）/i })).not.toBeInTheDocument();
    });
  });

  it('does not clear a shared Modelflare key when deleting a fallback channel beside active YAML', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_CHANNELS'],
      warnings: [],
    });
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'modelflare', rawValueExists: true },
          { key: 'MODELFLARE_KEY', value: 'sk-shared', rawValueExists: true },
          { key: 'LITELLM_CONFIG', value: '/etc/dsa/litellm.yaml', rawValueExists: false },
          { key: 'LLM_MODELFLARE_MODELS', value: 'openai/fallback', rawValueExists: true },
        ]}
        configVersion="v1"
        maskToken="******"
        llmYamlActive
        onSaved={() => {}}
      />,
    );

    fireEvent.click(await screen.findByRole('button', { name: /Modelflare（聚合平台）/i }));
    fireEvent.click(screen.getByRole('button', { name: '✕' }));
    fireEvent.click(screen.getByRole('button', { name: '保存渠道配置' }));

    await waitFor(() => expect(update).toHaveBeenCalled());
    expect(update.mock.calls[0][0].items).not.toContainEqual({ key: 'MODELFLARE_KEY', value: '' });
  });

  it('shows the selected sponsor registration link beside the provider selection', () => {
    render(
      <LLMChannelEditor
        items={[]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    const providerSelect = screen.getByRole('combobox', { name: '' });
    const registrationLink = screen.getByRole('link', { name: '注册 Modelflare' });
    expect(registrationLink).toHaveAttribute(
      'href',
      'https://modelflare.dev/sign-up?utm_source=daily_stock_analysis&utm_campaign=app',
    );
    expect(registrationLink).toHaveAttribute('target', '_blank');
    expect(registrationLink).toHaveAttribute('rel', 'noopener noreferrer');
    expect(registrationLink.parentElement).toContainElement(providerSelect);

    fireEvent.change(providerSelect, { target: { value: 'x6ai' } });
    const x6Registration = screen.getByRole('link', { name: '注册 x6.ai' });
    expect(x6Registration).toHaveAttribute('href', 'https://console.x6pro.io/register?code=zJ2qSdns');
    expect(x6Registration).toHaveAttribute('target', '_blank');
    expect(x6Registration).toHaveAttribute('rel', 'noopener noreferrer');
    expect(x6Registration.parentElement).toContainElement(providerSelect);
    expect(screen.queryByRole('link', { name: '注册 Modelflare' })).not.toBeInTheDocument();

    for (const provider of ['anspire', 'aihubmix', 'deepseek', 'custom']) {
      fireEvent.change(providerSelect, { target: { value: provider } });
      expect(screen.queryByRole('link', { name: '注册 Modelflare' })).not.toBeInTheDocument();
      expect(screen.queryByRole('link', { name: '注册 x6.ai' })).not.toBeInTheDocument();
    }

    fireEvent.change(providerSelect, { target: { value: 'modelflare' } });
    expect(screen.getAllByRole('link', { name: '注册 Modelflare' })).toHaveLength(1);
  });

  it('preserves saved Anspire settings when selecting the new Modelflare preset', async () => {
    const onDraftItemsChange = vi.fn();
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'anspire' },
          { key: 'LLM_ANSPIRE_PROTOCOL', value: 'openai' },
          { key: 'LLM_ANSPIRE_BASE_URL', value: 'https://existing.example.com/v1' },
          { key: 'LLM_ANSPIRE_ENABLED', value: 'true' },
          { key: 'LLM_ANSPIRE_API_KEY', value: 'existing-key' },
          { key: 'LLM_ANSPIRE_MODELS', value: 'existing-model' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
        onDraftItemsChange={onDraftItemsChange}
      />
    );

    const providerSelect = screen.getByRole('combobox', { name: '' });
    fireEvent.change(providerSelect, { target: { value: 'anspire' } });
    expect(screen.queryByRole('link', { name: '注册 Modelflare' })).not.toBeInTheDocument();
    fireEvent.change(providerSelect, { target: { value: 'modelflare' } });
    fireEvent.click(screen.getByRole('button', { name: /Anspire Open/i }));

    expect(await screen.findByLabelText('渠道名称')).toHaveValue('anspire');
    expect(screen.getByLabelText('Base URL')).toHaveValue('https://existing.example.com/v1');
    expect(screen.getByLabelText('API Key')).toHaveValue('existing-key');
    expect(screen.getByLabelText('模型（逗号分隔）')).toHaveValue('existing-model');
    await waitFor(() => expect(onDraftItemsChange).toHaveBeenLastCalledWith([]));
    expect(update).not.toHaveBeenCalled();
  });

  it('uses DeepSeek Flash defaults when adding the official preset', async () => {
    render(
      <LLMChannelEditor
        items={[]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'deepseek' } });
    fireEvent.click(screen.getByRole('button', { name: '+ 添加渠道' }));

    await screen.findByRole('button', { name: /DeepSeek 官方/i });
    expect(screen.getByLabelText('Base URL')).toHaveValue('https://api.deepseek.com');
    expect(screen.getByLabelText('模型（逗号分隔）')).toHaveValue('deepseek-flash,deepseek-v4-pro');
    expect(screen.getByText(/推荐使用官方当前模型名 deepseek-flash/i)).toBeInTheDocument();
  });

  it.each([
    ['minimax', /MiniMax 官方/i, 'https://api.minimax.io/v1', 'MiniMax-M3.1-Flash,MiniMax-M3,MiniMax-M4'],
    ['volcengine', /火山方舟/i, 'https://ark.cn-beijing.volces.com/api/v3', 'doubao-seed-2-1-lite-260915,doubao-seed-2-1-pro-260915'],
  ])('uses %s OpenAI-compatible defaults when adding the official preset', async (preset, buttonName, baseUrl, models) => {
    render(
      <LLMChannelEditor
        items={[]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.change(screen.getByRole('combobox'), { target: { value: preset } });
    fireEvent.click(screen.getByRole('button', { name: '+ 添加渠道' }));

    await screen.findByRole('button', { name: buttonName });
    expect(screen.getAllByRole('combobox').some((select) => (
      select instanceof HTMLSelectElement && select.value === 'openai'
    ))).toBe(true);
    expect(screen.getByLabelText('Base URL')).toHaveValue(baseUrl);
    expect(screen.getByLabelText('模型（逗号分隔）')).toHaveValue(models);
  });

  it('shows provider capability badges, official sources, and config hints', async () => {
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'openrouter' },
          { key: 'LLM_OPENROUTER_PROTOCOL', value: 'openai' },
          { key: 'LLM_OPENROUTER_BASE_URL', value: 'https://openrouter.ai/api/v1' },
          { key: 'LLM_OPENROUTER_ENABLED', value: 'true' },
          { key: 'LLM_OPENROUTER_API_KEY', value: 'sk-or-test' },
          { key: 'LLM_OPENROUTER_MODELS', value: '~anthropic/claude-sonnet-latest' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenRouter/i }));

    expect(await screen.findByText('配置参考')).toBeInTheDocument();
    expect(screen.getByText('OpenAI 兼容')).toBeInTheDocument();
    expect(screen.getByText('聚合平台')).toBeInTheDocument();
    expect(screen.getByText('可获取模型')).toBeInTheDocument();
    expect(screen.getByText(/模型列表和模型可见性依赖账号权限与 API Key/i)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'OpenRouter Models API' })).toHaveAttribute(
      'href',
      'https://openrouter.ai/docs/api/api-reference/models/get-models',
    );
    expect(screen.getByText(/能力标签仅用于配置参考，不代表运行时能力已验证通过/i)).toBeInTheDocument();
  });

  it('shows model-discovery capability for SiliconFlow provider hints', async () => {
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'siliconflow' },
          { key: 'LLM_SILICONFLOW_PROTOCOL', value: 'openai' },
          { key: 'LLM_SILICONFLOW_BASE_URL', value: 'https://api.siliconflow.cn/v1' },
          { key: 'LLM_SILICONFLOW_ENABLED', value: 'true' },
          { key: 'LLM_SILICONFLOW_API_KEY', value: 'sk-test' },
          { key: 'LLM_SILICONFLOW_MODELS', value: 'deepseek-ai/DeepSeek-V3.2' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /SiliconFlow/i }));

    expect(await screen.findByText('可获取模型')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'SiliconFlow Models' })).toBeInTheDocument();
  });

  it('does not show provider metadata for custom or unknown channels', async () => {
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'my_proxy' },
          { key: 'LLM_MY_PROXY_PROTOCOL', value: 'openai' },
          { key: 'LLM_MY_PROXY_BASE_URL', value: 'https://proxy.example.com/v1' },
          { key: 'LLM_MY_PROXY_ENABLED', value: 'true' },
          { key: 'LLM_MY_PROXY_API_KEY', value: 'sk-test' },
          { key: 'LLM_MY_PROXY_MODELS', value: 'custom-model' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /my_proxy/i }));

    expect(screen.queryByText('配置参考')).not.toBeInTheDocument();
    expect(screen.queryByText(/官方来源/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/能力标签仅用于配置参考/i)).not.toBeInTheDocument();
  });

  it('preserves manually edited base URL and models when switching preset names', async () => {
    render(
      <LLMChannelEditor
        items={[]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'deepseek' } });
    fireEvent.click(screen.getByRole('button', { name: '+ 添加渠道' }));

    await screen.findByRole('button', { name: /DeepSeek 官方/i });
    fireEvent.change(screen.getByLabelText('Base URL'), {
      target: { value: 'https://proxy.example.com/v1' },
    });
    fireEvent.change(screen.getByLabelText('模型（逗号分隔）'), {
      target: { value: 'custom-model-a,custom-model-b' },
    });
    fireEvent.change(screen.getByLabelText('渠道名称'), {
      target: { value: 'minimax' },
    });

    await screen.findByRole('button', { name: /MiniMax 官方/i });
    expect(screen.getByLabelText('Base URL')).toHaveValue('https://proxy.example.com/v1');
    expect(screen.getByLabelText('模型（逗号分隔）')).toHaveValue('custom-model-a,custom-model-b');
  });

  it('uses the selected preset defaults when adding a duplicate provider channel', async () => {
    render(
      <LLMChannelEditor
        items={[]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'minimax' } });
    fireEvent.click(screen.getByRole('button', { name: '+ 添加渠道' }));
    await screen.findByRole('button', { name: /MiniMax 官方/i });
    fireEvent.click(screen.getByRole('button', { name: '+ 添加渠道' }));

    await screen.findByRole('button', { name: /minimax2/i });
    expect(screen.getAllByLabelText('渠道名称').map((input) => (input as HTMLInputElement).value)).toEqual([
      'minimax',
      'minimax2',
    ]);
    expect(screen.getAllByLabelText('Base URL').map((input) => (input as HTMLInputElement).value)).toEqual([
      'https://api.minimax.io/v1',
      'https://api.minimax.io/v1',
    ]);
    expect(screen.getAllByLabelText('模型（逗号分隔）').map((input) => (input as HTMLInputElement).value)).toEqual([
      'MiniMax-M3.1-Flash,MiniMax-M3,MiniMax-M4',
      'MiniMax-M3.1-Flash,MiniMax-M3,MiniMax-M4',
    ]);
    expect(screen.getAllByRole('link', { name: 'MiniMax OpenAI API' })).toHaveLength(1);
  });

  it('saves the MiniMax preset into LLM channel env keys', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_CHANNELS', 'LLM_MINIMAX_PROTOCOL', 'LLM_MINIMAX_BASE_URL', 'LLM_MINIMAX_MODELS'],
      warnings: [],
    });

    render(
      <LLMChannelEditor
        items={[]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'minimax' } });
    fireEvent.click(screen.getByRole('button', { name: '+ 添加渠道' }));
    await screen.findByRole('button', { name: /MiniMax 官方/i });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => {
      expect(update).toHaveBeenCalled();
    });

    const updatePayload = update.mock.calls[0][0];
    expect(updatePayload.items).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ key: 'LLM_CHANNELS', value: 'minimax' }),
        expect.objectContaining({ key: 'LLM_MINIMAX_PROTOCOL', value: 'openai' }),
        expect.objectContaining({ key: 'LLM_MINIMAX_BASE_URL', value: 'https://api.minimax.io/v1' }),
        expect.objectContaining({ key: 'LLM_MINIMAX_MODELS', value: 'MiniMax-M3.1-Flash,MiniMax-M3,MiniMax-M4' }),
      ]),
    );
  });

  it('clears active Hermes unsupported multi-key and extra-header env keys on save', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_HERMES_API_KEYS', 'LLM_HERMES_EXTRA_HEADERS'],
      warnings: [
        '检测到已清理 Hermes Phase 3 不支持的配置项：LLM_HERMES_API_KEYS, LLM_HERMES_EXTRA_HEADERS。Hermes reserved channel 只支持单个 LLM_HERMES_API_KEY，不支持多 Key 或额外 Header；如需恢复旧值，请从 .env 备份、Git 历史或桌面端导出备份手动还原，但非空 LLM_HERMES_API_KEYS / LLM_HERMES_EXTRA_HEADERS 仍会被后端校验拒绝。',
      ],
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'hermes' },
          { key: 'LLM_HERMES_PROTOCOL', value: 'openai' },
          { key: 'LLM_HERMES_BASE_URL', value: 'http://127.0.0.1:8642/v1' },
          { key: 'LLM_HERMES_ENABLED', value: 'true' },
          { key: 'LLM_HERMES_API_KEY', value: 'sk-hermes-test-value' },
          { key: 'LLM_HERMES_API_KEYS', value: 'sk-old-a,sk-old-b' },
          { key: 'LLM_HERMES_EXTRA_HEADERS', value: '{"X":"Y"}' },
          { key: 'LLM_HERMES_MODELS', value: 'hermes-agent' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Hermes/i }));
    fireEvent.change(screen.getByLabelText('模型（逗号分隔）'), { target: { value: 'hermes-agent,hermes-agent-2' } });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => {
      expect(update).toHaveBeenCalled();
    });

    const updatePayload = update.mock.calls[0][0];
    const updateItemMap = new Map(updatePayload.items.map((item: { key: string; value: string }) => [item.key, item.value]));

    expect(updateItemMap.get('LLM_HERMES_API_KEY')).toBe('sk-hermes-test-value');
    expect(updateItemMap.get('LLM_HERMES_API_KEYS')).toBe('');
    expect(updateItemMap.get('LLM_HERMES_EXTRA_HEADERS')).toBe('');
    expect(await screen.findByText(/已清理 Hermes Phase 3 不支持的配置项/i)).toBeInTheDocument();
    expect(screen.getByText(/如需恢复旧值，请从 \.env 备份/i)).toBeInTheDocument();
  });

  it('only persists edited values for runtime-only channel keys', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_CHANNELS', 'LLM_MY_PROXY_MODELS'],
      warnings: [],
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'my_proxy', rawValueExists: false },
          { key: 'LITELLM_MODEL', value: 'openai/gpt-4o', rawValueExists: false },
          { key: 'LLM_MY_PROXY_PROTOCOL', value: 'openai', rawValueExists: false },
          { key: 'LLM_MY_PROXY_BASE_URL', value: 'https://proxy.example.com/v1', rawValueExists: false },
          { key: 'LLM_MY_PROXY_ENABLED', value: 'true', rawValueExists: false },
          { key: 'LLM_MY_PROXY_API_KEYS', value: 'sk-runtime-only', rawValueExists: false },
          { key: 'LLM_MY_PROXY_MODELS', value: 'gpt-4o-mini', rawValueExists: false },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /my_proxy/i }));
    fireEvent.change(screen.getByLabelText('模型（逗号分隔）'), { target: { value: 'gpt-4o-mini,gpt-4o' } });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => {
      expect(update).toHaveBeenCalled();
    });

    const updatePayload = update.mock.calls[0][0];
    const updateItemMap = new Map(updatePayload.items.map((item: { key: string; value: string }) => [item.key, item.value]));

    expect(updateItemMap.get('LLM_MY_PROXY_MODELS')).toBe('gpt-4o-mini,gpt-4o');
    expect(updateItemMap.has('LITELLM_MODEL')).toBe(false);
    expect(updateItemMap.has('LLM_MY_PROXY_PROTOCOL')).toBe(false);
    expect(updateItemMap.has('LLM_MY_PROXY_BASE_URL')).toBe(false);
    expect(updateItemMap.has('LLM_MY_PROXY_API_KEY')).toBe(false);
    expect(updateItemMap.has('LLM_MY_PROXY_API_KEYS')).toBe(false);
  });

  it('renames a mixed raw/runtime channel and clears persisted API key field', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_MY_PROXY_API_KEY', 'LLM_MY_PROXY2_API_KEY', 'LLM_MY_PROXY2_BASE_URL', 'LLM_MY_PROXY2_MODELS'],
      warnings: [],
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'my_proxy' },
          { key: 'LLM_MY_PROXY_PROTOCOL', value: 'openai', rawValueExists: false },
          { key: 'LLM_MY_PROXY_BASE_URL', value: 'https://proxy.example.com/v1', rawValueExists: false },
          { key: 'LLM_MY_PROXY_ENABLED', value: 'true', rawValueExists: false },
          { key: 'LLM_MY_PROXY_API_KEY', value: 'sk-saved' },
          { key: 'LLM_MY_PROXY_MODELS', value: 'gpt-4o-mini', rawValueExists: false },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /my_proxy/i }));
    fireEvent.change(screen.getByLabelText('渠道名称'), { target: { value: 'my_proxy2' } });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => {
      expect(update).toHaveBeenCalled();
    });

    const updatePayload = update.mock.calls[0][0];
    const updateItemMap = new Map(updatePayload.items.map((item: { key: string; value: string }) => [item.key, item.value]));

    expect(updateItemMap.get('LLM_MY_PROXY_API_KEY')).toBe('');
    expect(updateItemMap.has('LLM_MY_PROXY_API_KEYS')).toBe(false);
    expect(updateItemMap.has('LLM_MY_PROXY_PROTOCOL')).toBe(false);
    expect(updateItemMap.has('LLM_MY_PROXY_BASE_URL')).toBe(false);
    expect(updateItemMap.has('LLM_MY_PROXY_MODELS')).toBe(false);
    expect(updateItemMap.get('LLM_MY_PROXY2_API_KEY')).toBe('sk-saved');
    expect(updateItemMap.get('LLM_MY_PROXY2_BASE_URL')).toBe('https://proxy.example.com/v1');
    expect(updateItemMap.get('LLM_MY_PROXY2_MODELS')).toBe('gpt-4o-mini');
  });

  it('uses runtime API_KEYS when both API_KEY and API_KEYS coexist', async () => {
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'my_proxy', rawValueExists: false },
          { key: 'LLM_MY_PROXY_PROTOCOL', value: 'openai', rawValueExists: false },
          { key: 'LLM_MY_PROXY_BASE_URL', value: 'https://proxy.example.com/v1', rawValueExists: false },
          { key: 'LLM_MY_PROXY_ENABLED', value: 'true', rawValueExists: false },
          { key: 'LLM_MY_PROXY_API_KEY', value: 'sk-saved' },
          { key: 'LLM_MY_PROXY_API_KEYS', value: 'sk-runtime-only', rawValueExists: false },
          { key: 'LLM_MY_PROXY_MODELS', value: 'gpt-4o-mini', rawValueExists: false },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /my_proxy/i }));
    expect(screen.getByLabelText('API Key')).toHaveValue('sk-runtime-only');
  });

  it('does not migrate conflicted API key data as API_KEY when renaming a channel', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_CHANNELS', 'LLM_MY_PROXY_API_KEY', 'LLM_MY_PROXY2_PROTOCOL', 'LLM_MY_PROXY2_BASE_URL', 'LLM_MY_PROXY2_MODELS'],
      warnings: [],
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'my_proxy', rawValueExists: false },
          { key: 'LLM_MY_PROXY_PROTOCOL', value: 'openai', rawValueExists: false },
          { key: 'LLM_MY_PROXY_BASE_URL', value: 'https://proxy.example.com/v1', rawValueExists: false },
          { key: 'LLM_MY_PROXY_ENABLED', value: 'true', rawValueExists: false },
          { key: 'LLM_MY_PROXY_API_KEY', value: 'sk-saved' },
          { key: 'LLM_MY_PROXY_API_KEYS', value: 'sk-runtime-only', rawValueExists: false },
          { key: 'LLM_MY_PROXY_MODELS', value: 'gpt-4o-mini', rawValueExists: false },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /my_proxy/i }));
    fireEvent.change(screen.getByLabelText('渠道名称'), { target: { value: 'my_proxy2' } });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => {
      expect(update).toHaveBeenCalled();
    });

    const updatePayload = update.mock.calls[0][0];
    const updateItemMap = new Map(updatePayload.items.map((item: { key: string; value: string }) => [item.key, item.value]));

    expect(updateItemMap.get('LLM_CHANNELS')).toBe('my_proxy2');
    expect(updateItemMap.has('LLM_MY_PROXY2_API_KEY')).toBe(false);
    expect(updateItemMap.has('LLM_MY_PROXY2_API_KEYS')).toBe(false);
    expect([...updateItemMap.values()]).not.toContain('sk-runtime-only');
    expect([...updateItemMap.values()]).not.toContain('sk-saved');
    expect(updateItemMap.get('LLM_MY_PROXY_API_KEY')).toBe('');
    expect(updateItemMap.get('LLM_MY_PROXY2_BASE_URL')).toBe('https://proxy.example.com/v1');
    expect(updateItemMap.get('LLM_MY_PROXY2_MODELS')).toBe('gpt-4o-mini');
  });

  it('does not migrate runtime-only API keys when renaming a startup-env channel', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_CHANNELS', 'LLM_MY_PROXY2_BASE_URL', 'LLM_MY_PROXY2_MODELS'],
      warnings: [],
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'my_proxy', rawValueExists: false },
          { key: 'LLM_MY_PROXY_PROTOCOL', value: 'openai', rawValueExists: false },
          { key: 'LLM_MY_PROXY_BASE_URL', value: 'https://proxy.example.com/v1', rawValueExists: false },
          { key: 'LLM_MY_PROXY_ENABLED', value: 'true', rawValueExists: false },
          { key: 'LLM_MY_PROXY_API_KEYS', value: 'sk-runtime-only', rawValueExists: false },
          { key: 'LLM_MY_PROXY_MODELS', value: 'gpt-4o-mini', rawValueExists: false },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /my_proxy/i }));
    fireEvent.change(screen.getByLabelText('渠道名称'), { target: { value: 'my_proxy2' } });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => {
      expect(update).toHaveBeenCalled();
    });

    const updatePayload = update.mock.calls[0][0];
    const updateItemMap = new Map(updatePayload.items.map((item: { key: string; value: string }) => [item.key, item.value]));

    expect(updateItemMap.get('LLM_CHANNELS')).toBe('my_proxy2');
    expect(updateItemMap.has('LLM_MY_PROXY_API_KEY')).toBe(false);
    expect(updateItemMap.has('LLM_MY_PROXY_API_KEYS')).toBe(false);
    expect(updateItemMap.has('LLM_MY_PROXY2_API_KEY')).toBe(false);
    expect(updateItemMap.has('LLM_MY_PROXY2_API_KEYS')).toBe(false);
    expect([...updateItemMap.values()]).not.toContain('sk-runtime-only');
  });

  it('sanitizes stale runtime models before saving DeepSeek V4 channel changes', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_DEEPSEEK_MODELS', 'LITELLM_MODEL'],
      warnings: [],
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_PROTOCOL', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_BASE_URL', value: 'https://api.deepseek.com' },
          { key: 'LLM_DEEPSEEK_ENABLED', value: 'true' },
          { key: 'LLM_DEEPSEEK_API_KEY', value: 'sk-test' },
          { key: 'LLM_DEEPSEEK_MODELS', value: 'deepseek-chat,deepseek-reasoner' },
          { key: 'LITELLM_MODEL', value: 'deepseek/deepseek-chat' },
          { key: 'AGENT_LITELLM_MODEL', value: 'deepseek/deepseek-reasoner' },
          { key: 'LITELLM_FALLBACK_MODELS', value: 'deepseek/deepseek-v4-pro,deepseek/deepseek-chat,cohere/command-r-plus' },
          { key: 'VISION_MODEL', value: 'deepseek/deepseek-reasoner' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /DeepSeek 官方/i }));
    fireEvent.change(screen.getByLabelText('模型（逗号分隔）'), {
      target: { value: 'deepseek-v4-flash,deepseek-v4-pro' },
    });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => {
      expect(update).toHaveBeenCalled();
    });

    const updatePayload = update.mock.calls[0][0];
    expect(updatePayload.items).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ key: 'LITELLM_MODEL', value: '' }),
        expect.objectContaining({ key: 'AGENT_LITELLM_MODEL', value: '' }),
        expect.objectContaining({ key: 'LITELLM_FALLBACK_MODELS', value: 'deepseek/deepseek-v4-pro,cohere/command-r-plus' }),
        expect.objectContaining({ key: 'VISION_MODEL', value: '' }),
        expect.objectContaining({ key: 'LLM_DEEPSEEK_MODELS', value: 'deepseek-v4-flash,deepseek-v4-pro' }),
      ]),
    );
  });

  it('prompts when bare runtime models loosely match canonical OpenAI route aliases', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_PRIMARY_BASE_URL', 'LITELLM_MODEL', 'LITELLM_FALLBACK_MODELS'],
      warnings: [],
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'primary' },
          { key: 'LLM_PRIMARY_PROTOCOL', value: 'openai' },
          { key: 'LLM_PRIMARY_BASE_URL', value: 'https://api.example.com/v1' },
          { key: 'LLM_PRIMARY_ENABLED', value: 'true' },
          { key: 'LLM_PRIMARY_API_KEY', value: 'sk-test' },
          { key: 'LLM_PRIMARY_MODELS', value: 'gpt-4o-mini' },
          { key: 'LITELLM_MODEL', value: 'gpt-4o-mini' },
          { key: 'LITELLM_FALLBACK_MODELS', value: 'gpt-4o-mini' },
          { key: 'AGENT_LITELLM_MODEL', value: '' },
          { key: 'VISION_MODEL', value: '' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /primary/i }));
    fireEvent.change(screen.getByLabelText('Base URL'), {
      target: { value: 'https://api.example.com/compatible/v1' },
    });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => {
      expect(screen.getByText('当前运行时模型使用非规范 route alias，请从下拉框重新选择规范模型。')).toBeInTheDocument();
    });

    expect(update).not.toHaveBeenCalled();
  });

  it('does not treat direct-env provider models as non-canonical route aliases', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_PRIMARY_BASE_URL', 'LITELLM_MODEL'],
      warnings: [],
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'primary' },
          { key: 'LLM_PRIMARY_PROTOCOL', value: 'openai' },
          { key: 'LLM_PRIMARY_BASE_URL', value: 'https://api.example.com/v1' },
          { key: 'LLM_PRIMARY_ENABLED', value: 'true' },
          { key: 'LLM_PRIMARY_API_KEY', value: 'sk-test' },
          { key: 'LLM_PRIMARY_MODELS', value: 'cohere/command-r-plus' },
          { key: 'LITELLM_MODEL', value: 'cohere/command-r-plus' },
          { key: 'AGENT_LITELLM_MODEL', value: '' },
          { key: 'LITELLM_FALLBACK_MODELS', value: '' },
          { key: 'VISION_MODEL', value: '' },
        ]}
        configVersion="v1"
        maskToken="******"
        modelProviderPrefixes={['cohere', 'openai']}
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /primary/i }));
    fireEvent.change(screen.getByLabelText('Base URL'), {
      target: { value: 'https://api.example.com/compatible/v1' },
    });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => {
      expect(update).toHaveBeenCalled();
    });

    const updatePayload = update.mock.calls[0][0];
    expect(updatePayload.items).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ key: 'LITELLM_MODEL', value: 'cohere/command-r-plus' }),
      ]),
    );
  });

  it('uses backend provider metadata to preserve direct provider routes in runtime selections', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LITELLM_MODEL'],
      warnings: [],
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'gateway' },
          { key: 'LLM_GATEWAY_PROTOCOL', value: 'openai' },
          { key: 'LLM_GATEWAY_BASE_URL', value: 'https://gateway.example.com/v1' },
          { key: 'LLM_GATEWAY_ENABLED', value: 'true' },
          { key: 'LLM_GATEWAY_API_KEY', value: 'sk-test' },
          { key: 'LLM_GATEWAY_MODELS', value: 'xai/grok-beta,deepseek-ai/DeepSeek-V3' },
          { key: 'LITELLM_MODEL', value: '' },
          { key: 'AGENT_LITELLM_MODEL', value: '' },
          { key: 'LITELLM_FALLBACK_MODELS', value: '' },
          { key: 'VISION_MODEL', value: '' },
        ]}
        configVersion="v1"
        maskToken="******"
        modelProviderPrefixes={['openai', 'xai']}
        onSaved={() => {}}
      />,
    );

    expect(selectOptionValues('\u4e3b\u6a21\u578b')).toEqual(expect.arrayContaining([
      'xai/grok-beta',
      'openai/deepseek-ai/DeepSeek-V3',
    ]));
    expect(selectOptionValues('\u4e3b\u6a21\u578b')).not.toContain('openai/xai/grok-beta');

    fireEvent.change(screen.getByLabelText('\u4e3b\u6a21\u578b'), {
      target: { value: 'xai/grok-beta' },
    });
    fireEvent.click(screen.getByRole('button', { name: /\u4fdd\u5b58 AI \u914d\u7f6e/ }));

    await waitFor(() => expect(update).toHaveBeenCalled());
    expect(update.mock.calls[0][0].items).toContainEqual({
      key: 'LITELLM_MODEL',
      value: 'xai/grok-beta',
    });
  });

  it('sanitizes stale runtime models when enabled channels have no available models', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_DEEPSEEK_BASE_URL', 'LITELLM_MODEL', 'AGENT_LITELLM_MODEL', 'LITELLM_FALLBACK_MODELS', 'VISION_MODEL'],
      warnings: [],
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_PROTOCOL', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_BASE_URL', value: 'https://api.deepseek.com' },
          { key: 'LLM_DEEPSEEK_ENABLED', value: 'false' },
          { key: 'LLM_DEEPSEEK_API_KEY', value: 'sk-test' },
          { key: 'LLM_DEEPSEEK_MODELS', value: 'deepseek-chat,deepseek-v4-pro' },
          { key: 'LITELLM_MODEL', value: 'deepseek/deepseek-chat' },
          { key: 'AGENT_LITELLM_MODEL', value: 'deepseek/deepseek-chat' },
          { key: 'LITELLM_FALLBACK_MODELS', value: 'deepseek/deepseek-v4-pro' },
          { key: 'VISION_MODEL', value: 'deepseek/deepseek-chat' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /DeepSeek 官方/i }));
    fireEvent.change(screen.getByLabelText('Base URL'), {
      target: { value: 'https://api.deepseek.com/v1' },
    });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => {
      expect(update).toHaveBeenCalled();
    });

    const updatePayload = update.mock.calls[0][0];
    expect(updatePayload.items).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ key: 'LITELLM_MODEL', value: '' }),
        expect.objectContaining({ key: 'AGENT_LITELLM_MODEL', value: '' }),
        expect.objectContaining({ key: 'LITELLM_FALLBACK_MODELS', value: '' }),
        expect.objectContaining({ key: 'VISION_MODEL', value: '' }),
      ]),
    );
  });

  it('keeps legacy-key-backed runtime models when enabled channels have no available models', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_PRIMARY_BASE_URL', 'LITELLM_MODEL', 'LITELLM_FALLBACK_MODELS'],
      warnings: [],
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'primary' },
          { key: 'LLM_PRIMARY_PROTOCOL', value: 'openai' },
          { key: 'LLM_PRIMARY_BASE_URL', value: 'https://api.example.com/v1' },
          { key: 'LLM_PRIMARY_ENABLED', value: 'false' },
          { key: 'LLM_PRIMARY_API_KEY', value: 'sk-test' },
          { key: 'LLM_PRIMARY_MODELS', value: 'gpt-4o-mini' },
          { key: 'OPENAI_API_KEY', value: 'sk-legacy-value' },
          { key: 'LITELLM_MODEL', value: 'openai/gpt-4o-mini' },
          { key: 'LITELLM_FALLBACK_MODELS', value: 'openai/gpt-4o' },
          { key: 'AGENT_LITELLM_MODEL', value: '' },
          { key: 'VISION_MODEL', value: '' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /primary/i }));
    fireEvent.change(screen.getByLabelText('Base URL'), {
      target: { value: 'https://api.example.com/compatible/v1' },
    });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => {
      expect(update).toHaveBeenCalled();
    });

    const updatePayload = update.mock.calls[0][0];
    expect(updatePayload.items).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ key: 'LITELLM_MODEL', value: 'openai/gpt-4o-mini' }),
        expect.objectContaining({ key: 'LITELLM_FALLBACK_MODELS', value: 'openai/gpt-4o' }),
      ]),
    );
  });

  it('shows cleanup warning and restore path after stale runtime models are removed on save', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_DEEPSEEK_MODELS', 'LITELLM_MODEL'],
      warnings: [
        '检测到已同步清理失效的运行时模型引用：主模型 / Agent 主模型 / Vision 模型 / 备选模型中的失效项。如需恢复，请先补回对应渠道模型列表后重新选择；也可用桌面端导出备份或手动 .env 还原之前的 LLM_* / LITELLM_MODEL / AGENT_LITELLM_MODEL / VISION_MODEL / LLM_TEMPERATURE。',
      ],
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_PROTOCOL', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_BASE_URL', value: 'https://api.deepseek.com' },
          { key: 'LLM_DEEPSEEK_ENABLED', value: 'true' },
          { key: 'LLM_DEEPSEEK_API_KEY', value: 'sk-test' },
          { key: 'LLM_DEEPSEEK_MODELS', value: 'deepseek-chat,deepseek-reasoner' },
          { key: 'LITELLM_MODEL', value: 'deepseek/deepseek-chat' },
          { key: 'AGENT_LITELLM_MODEL', value: 'deepseek/deepseek-reasoner' },
          { key: 'LITELLM_FALLBACK_MODELS', value: 'deepseek/deepseek-v4-pro,deepseek/deepseek-chat' },
          { key: 'VISION_MODEL', value: 'deepseek/deepseek-reasoner' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /DeepSeek 官方/i }));
    fireEvent.change(screen.getByLabelText('模型（逗号分隔）'), {
      target: { value: 'deepseek-v4-flash,deepseek-v4-pro' },
    });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    expect(await screen.findByText('保存后提示')).toBeInTheDocument();
    expect(screen.getByText(/已同步清理失效的运行时模型引用/i)).toBeInTheDocument();
    expect(screen.getByText(/桌面端导出备份或手动 \.env 还原/i)).toBeInTheDocument();
  });

  it('keeps save warnings visible after onSaved-driven refresh', async () => {
    const warningMessage = '检测到已同步清理失效的运行时模型引用：主模型 / Agent 主模型 / Vision 模型 / 备选模型中的失效项。';
    const initialItems = [
      { key: 'LLM_CHANNELS', value: 'deepseek' },
      { key: 'LLM_DEEPSEEK_PROTOCOL', value: 'deepseek' },
      { key: 'LLM_DEEPSEEK_BASE_URL', value: 'https://api.deepseek.com' },
      { key: 'LLM_DEEPSEEK_ENABLED', value: 'true' },
      { key: 'LLM_DEEPSEEK_API_KEY', value: 'sk-test' },
      { key: 'LLM_DEEPSEEK_MODELS', value: 'deepseek-chat,deepseek-reasoner' },
      { key: 'LITELLM_MODEL', value: 'deepseek/deepseek-chat' },
      { key: 'AGENT_LITELLM_MODEL', value: 'deepseek/deepseek-reasoner' },
      { key: 'LITELLM_FALLBACK_MODELS', value: 'deepseek/deepseek-v4-pro,cohere/command-r-plus' },
      { key: 'VISION_MODEL', value: 'deepseek/deepseek-reasoner' },
    ];
    const Component = () => {
      const [items, setItems] = useState(initialItems);

      return (
        <LLMChannelEditor
          items={items}
          configVersion="v1"
          maskToken="******"
          onSaved={async (updatedItems) => {
            setItems(updatedItems);
          }}
        />
      );
    };

    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_DEEPSEEK_MODELS', 'LITELLM_MODEL'],
      warnings: [warningMessage],
    });

    render(<Component />);

    fireEvent.click(screen.getByRole('button', { name: /DeepSeek 官方/i }));
    fireEvent.change(screen.getByLabelText('模型（逗号分隔）'), {
      target: { value: 'deepseek-v4-flash,deepseek-v4-pro' },
    });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    expect(await screen.findByText('保存后提示')).toBeInTheDocument();
    expect(screen.getByText(warningMessage)).toBeInTheDocument();
  });

  it('clears failed-save feedback after saved props refresh', async () => {
    const initialItems = [
      { key: 'LLM_CHANNELS', value: 'openai' },
      { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' },
      { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.openai.com/v1' },
      { key: 'LLM_OPENAI_ENABLED', value: 'true' },
      { key: 'LLM_OPENAI_API_KEY', value: 'secret-key' },
      { key: 'LLM_OPENAI_MODELS', value: 'gpt-4o-mini' },
    ];
    const onSaved = vi.fn(async () => {
      throw new Error('refresh failed');
    });

    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_OPENAI_BASE_URL'],
      warnings: [],
    });

    const renderResult = render(
      <LLMChannelEditor
        items={initialItems}
        configVersion="v1"
        maskToken="******"
        onSaved={onSaved}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    fireEvent.change(screen.getByLabelText('Base URL'), {
      target: { value: 'https://api.openai.com/v1/test' },
    });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    expect(await screen.findByText('refresh failed')).toBeInTheDocument();

    const savedItems = update.mock.calls[0][0].items;
    renderResult.rerender(
      <LLMChannelEditor
        items={savedItems}
        configVersion="v2"
        maskToken="******"
        onSaved={onSaved}
      />,
    );

    await waitFor(() => {
      expect(screen.queryByText('refresh failed')).not.toBeInTheDocument();
    });
  });

  it('keeps stale runtime fallback model available when user restores it in channel models', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_DEEPSEEK_MODELS', 'LITELLM_MODEL', 'LITELLM_FALLBACK_MODELS'],
      warnings: [],
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_PROTOCOL', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_BASE_URL', value: 'https://api.deepseek.com' },
          { key: 'LLM_DEEPSEEK_ENABLED', value: 'true' },
          { key: 'LLM_DEEPSEEK_API_KEY', value: 'sk-test' },
          { key: 'LLM_DEEPSEEK_MODELS', value: 'deepseek-chat' },
          { key: 'LITELLM_MODEL', value: 'deepseek/deepseek-chat' },
          { key: 'AGENT_LITELLM_MODEL', value: '' },
          { key: 'LITELLM_FALLBACK_MODELS', value: 'deepseek/deepseek-old' },
          { key: 'VISION_MODEL', value: '' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /DeepSeek 官方/i }));
    fireEvent.change(screen.getByLabelText('模型（逗号分隔）'), {
      target: { value: 'deepseek-chat,deepseek-old' },
    });

    expect(await screen.findByLabelText('deepseek/deepseek-old')).toBeChecked();

    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));
    await waitFor(() => {
      expect(update).toHaveBeenCalled();
    });

    const updatePayload = update.mock.calls[0][0];
    expect(updatePayload.items).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ key: 'LITELLM_FALLBACK_MODELS', value: 'deepseek/deepseek-old' }),
      ]),
    );
  });

  it('keeps runtime selections while channel models are edited temporarily', async () => {
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_PROTOCOL', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_BASE_URL', value: 'https://api.deepseek.com' },
          { key: 'LLM_DEEPSEEK_ENABLED', value: 'true' },
          { key: 'LLM_DEEPSEEK_API_KEY', value: 'sk-test' },
          { key: 'LLM_DEEPSEEK_MODELS', value: 'deepseek-chat,deepseek-reasoner,deepseek-v4-pro' },
          { key: 'LITELLM_MODEL', value: 'deepseek/deepseek-chat' },
          { key: 'AGENT_LITELLM_MODEL', value: 'deepseek/deepseek-reasoner' },
          { key: 'LITELLM_FALLBACK_MODELS', value: 'deepseek/deepseek-v4-pro' },
          { key: 'VISION_MODEL', value: 'deepseek/deepseek-reasoner' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    const primaryModelSelect = screen.getByRole('combobox', { name: '主模型' });
    const agentModelSelect = screen.getByRole('combobox', { name: 'Agent 主模型' });
    const visionModelSelect = screen.getByRole('combobox', { name: 'Vision 模型' });

    fireEvent.click(screen.getByRole('button', { name: /DeepSeek 官方/i }));
    const modelInput = screen.getByLabelText('模型（逗号分隔）');
    fireEvent.change(modelInput, {
      target: { value: 'deepseek-v4-flash' },
    });

    await waitFor(() => {
      expect(primaryModelSelect).toHaveValue('deepseek/deepseek-chat');
      expect(agentModelSelect).toHaveValue('deepseek/deepseek-reasoner');
      expect(visionModelSelect).toHaveValue('deepseek/deepseek-reasoner');
    });

    fireEvent.change(modelInput, {
      target: { value: 'deepseek-chat,deepseek-reasoner,deepseek-v4-pro' },
    });

    await waitFor(() => {
      expect(primaryModelSelect).toHaveValue('deepseek/deepseek-chat');
      expect(agentModelSelect).toHaveValue('deepseek/deepseek-reasoner');
      expect(visionModelSelect).toHaveValue('deepseek/deepseek-reasoner');
      expect(screen.getByLabelText('deepseek/deepseek-v4-pro')).toBeChecked();
    });
  });

  it('keeps direct-env provider runtime models (cohere / google / xai) while saving channel changes', async () => {
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_DEEPSEEK_BASE_URL', 'LITELLM_MODEL', 'AGENT_LITELLM_MODEL', 'LITELLM_FALLBACK_MODELS', 'VISION_MODEL'],
      warnings: [],
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_PROTOCOL', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_BASE_URL', value: 'https://api.deepseek.com/v1' },
          { key: 'LLM_DEEPSEEK_ENABLED', value: 'true' },
          { key: 'LLM_DEEPSEEK_API_KEY', value: 'sk-test' },
          { key: 'LLM_DEEPSEEK_MODELS', value: 'deepseek-v4-flash' },
          { key: 'LITELLM_MODEL', value: 'cohere/command-r-plus' },
          { key: 'AGENT_LITELLM_MODEL', value: 'google/gemini-2.5-flash' },
          { key: 'LITELLM_FALLBACK_MODELS', value: 'cohere/command-r-plus,google/gemini-2.5-flash,xai/grok-beta' },
          { key: 'VISION_MODEL', value: 'xai/grok-vision-beta' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /DeepSeek 官方/i }));
    fireEvent.change(screen.getByLabelText('Base URL'), {
      target: { value: 'https://api.deepseek.com' },
    });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => {
      expect(update).toHaveBeenCalled();
    });

    const updatePayload = update.mock.calls[0][0];
    expect(updatePayload.items).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ key: 'LITELLM_MODEL', value: 'cohere/command-r-plus' }),
        expect.objectContaining({ key: 'AGENT_LITELLM_MODEL', value: 'google/gemini-2.5-flash' }),
        expect.objectContaining({ key: 'LITELLM_FALLBACK_MODELS', value: 'cohere/command-r-plus,google/gemini-2.5-flash,xai/grok-beta' }),
        expect.objectContaining({ key: 'VISION_MODEL', value: 'xai/grok-vision-beta' }),
      ]),
    );
  });

  it.each([
    ['minimax', /MiniMax 官方/i, 'https://api.minimax.io/v1', 'MiniMax-M3.1-Flash,MiniMax-M3', 'deepseek-flash,deepseek-v4-pro', false],
    ['minimax', /MiniMax 官方/i, 'https://api.minimax.io/v1', 'MiniMax-M3.1-Flash,MiniMax-M3', 'deepseek-flash,deepseek-v4-pro', true],
    ['minimax', /MiniMax 官方/i, 'https://api.minimax.io/v1', 'MiniMax-M3.1-Flash,my-custom-model', 'MiniMax-M3.1-Flash,my-custom-model', false],
    ['zhipu', /智谱 GLM/i, 'https://open.bigmodel.cn/api/paas/v4', 'glm-5.3,glm-5.3-flash', 'deepseek-flash,deepseek-v4-pro', true],
  ])(
    'handles saved preset %s list (%s) when switching to deepseek (charByChar=%s)',
    (channelId, buttonName, baseUrl, savedModels, expectedModels, charByChar) => {
      const upper = channelId.toUpperCase();
      render(
        <LLMChannelEditor
          items={[
            { key: 'LLM_CHANNELS', value: channelId },
            { key: `LLM_${upper}_MODELS`, value: savedModels },
            { key: `LLM_${upper}_BASE_URL`, value: baseUrl },
            { key: `LLM_${upper}_PROTOCOL`, value: 'openai' },
          ]}
          configVersion="v1"
          maskToken="******"
          onSaved={() => {}}
        />,
      );
      fireEvent.click(screen.getByRole('button', { name: buttonName }));
      const nameInput = screen.getByLabelText('渠道名称');
      if (charByChar) {
        for (const partial of ['d', 'de', 'dee', 'deep', 'deeps', 'deepse', 'deepsee', 'deepseek']) {
          fireEvent.change(nameInput, { target: { value: partial } });
        }
      } else {
        fireEvent.change(nameInput, { target: { value: 'deepseek' } });
      }
      expect(screen.getByDisplayValue(expectedModels)).toBeInTheDocument();
      expect(screen.getByDisplayValue('https://api.deepseek.com')).toBeInTheDocument();
    },
  );

  it.each([false, true])(
    'preserves custom channel base URL and models that coincidentally match another preset when renaming (charByChar=%s)',
    (charByChar) => {
      render(
        <LLMChannelEditor
          items={[
            { key: 'LLM_CHANNELS', value: 'mini_team' },
            { key: 'LLM_MINI_TEAM_MODELS', value: 'MiniMax-M3.1-Flash,MiniMax-M3' },
            { key: 'LLM_MINI_TEAM_BASE_URL', value: 'https://api.minimax.io/v1' },
            { key: 'LLM_MINI_TEAM_PROTOCOL', value: 'openai' },
          ]}
          configVersion="v1"
          maskToken="******"
          onSaved={() => {}}
        />,
      );
      fireEvent.click(screen.getByRole('button', { name: /mini_team/i }));
      const nameInput = screen.getByLabelText('渠道名称');
      if (charByChar) {
        for (const partial of ['d', 'de', 'dee', 'deep', 'deeps', 'deepse', 'deepsee', 'deepseek']) {
          fireEvent.change(nameInput, { target: { value: partial } });
        }
      } else {
        fireEvent.change(nameInput, { target: { value: 'deepseek' } });
      }
      expect(screen.getByLabelText('Base URL')).toHaveValue('https://api.minimax.io/v1');
      expect(screen.getByLabelText('模型（逗号分隔）')).toHaveValue('MiniMax-M3.1-Flash,MiniMax-M3');
    },
  );

  it('keeps saved legacy and custom models while filtering MiniMax discovery recommendations', async () => {
    discoverLLMChannelModels.mockResolvedValue({
      success: true,
      message: 'LLM channel model discovery succeeded',
      error: null,
      latencyMs: 80,
      resolvedProtocol: 'openai',
      models: ['MiniMax-M2.7', 'MiniMax-M3', 'MiniMax-M3.1-Flash'],
    });
    const onDraftItemsChange = vi.fn();
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'minimax' },
          { key: 'LLM_MINIMAX_PROTOCOL', value: 'openai' },
          { key: 'LLM_MINIMAX_BASE_URL', value: 'https://api.minimax.io/v1' },
          { key: 'LLM_MINIMAX_API_KEY', value: 'test-only' },
          { key: 'LLM_MINIMAX_MODELS', value: 'MiniMax-M2.7,custom-model' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
        onDraftItemsChange={onDraftItemsChange}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /MiniMax 官方/i }));
    fireEvent.click(screen.getByRole('button', { name: '获取模型' }));
    await screen.findByLabelText('MiniMax-M3.1-Flash');
    expect(screen.queryByRole('checkbox', { name: 'MiniMax-M2.7' })).not.toBeInTheDocument();
    expect(screen.getByLabelText('手动模型（逗号分隔）')).toHaveValue('MiniMax-M2.7,custom-model');
    fireEvent.click(screen.getByLabelText('MiniMax-M3.1-Flash'));
    await waitFor(() => expect(lastDraftCall(onDraftItemsChange)).toContainEqual({
      key: 'LLM_MINIMAX_MODELS', value: 'MiniMax-M2.7,custom-model,MiniMax-M3.1-Flash',
    }));
  });

  it('checks protocol-prefixed selected model when discovery returns bare id', async () => {
    discoverLLMChannelModels.mockResolvedValue({
      success: true,
      message: 'LLM channel model discovery succeeded',
      error: null,
      resolvedProtocol: 'openai',
      models: ['MiniMax-M3'],
      latencyMs: 80,
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'dashscope' },
          { key: 'LLM_DASHSCOPE_PROTOCOL', value: 'openai' },
          { key: 'LLM_DASHSCOPE_BASE_URL', value: 'https://dashscope.aliyuncs.com/compatible-mode/v1' },
          { key: 'LLM_DASHSCOPE_ENABLED', value: 'true' },
          { key: 'LLM_DASHSCOPE_API_KEY', value: 'sk-test' },
          { key: 'LLM_DASHSCOPE_MODELS', value: 'openai/MiniMax-M3' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /通义千问/i }));
    fireEvent.click(screen.getByRole('button', { name: '获取模型' }));

    const checkbox = await screen.findByLabelText('MiniMax-M3');
    expect(checkbox).toBeChecked();

    fireEvent.click(checkbox);
    await waitFor(() => {
      expect(screen.getByLabelText('手动模型（逗号分隔）')).toHaveValue('');
    });
  });

  it('does not treat unknown-prefixed selected model as equivalent to bare discovered id', async () => {
    discoverLLMChannelModels.mockResolvedValue({
      success: true,
      message: 'LLM channel model discovery succeeded',
      error: null,
      resolvedProtocol: 'openai',
      models: ['MiniMax-M3'],
      latencyMs: 80,
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'dashscope' },
          { key: 'LLM_DASHSCOPE_PROTOCOL', value: 'openai' },
          { key: 'LLM_DASHSCOPE_BASE_URL', value: 'https://dashscope.aliyuncs.com/compatible-mode/v1' },
          { key: 'LLM_DASHSCOPE_ENABLED', value: 'true' },
          { key: 'LLM_DASHSCOPE_API_KEY', value: 'sk-test' },
          { key: 'LLM_DASHSCOPE_MODELS', value: 'minimax/MiniMax-M3' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /通义千问/i }));
    fireEvent.click(screen.getByRole('button', { name: '获取模型' }));

    const checkbox = await screen.findByLabelText('MiniMax-M3');
    expect(checkbox).not.toBeChecked();
    expect(screen.getByLabelText('手动模型（逗号分隔）')).toHaveValue('minimax/MiniMax-M3');
  });

  it.each([['requesty', 'https://router.eu.requesty.ai/v1', /Requesty/i], ['x6ai', 'https://api.x6.ai/v1', /x6.ai/i]] as const)('keeps the %s gateway route for discovered and hand-typed vendor models', async (channel, baseUrl, label) => {
    discoverLLMChannelModels.mockResolvedValue({
      success: true,
      message: 'LLM channel model discovery succeeded',
      error: null,
      resolvedProtocol: 'openai',
      models: ['openai/openai/gpt-4o-mini', 'openai/anthropic/claude-sonnet-4-6', 'openai/vertex/claude-sonnet-4-5'],
      latencyMs: 80,
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: channel },
          { key: `LLM_${channel.toUpperCase()}_PROTOCOL`, value: 'openai' },
          { key: `LLM_${channel.toUpperCase()}_BASE_URL`, value: baseUrl },
          { key: `LLM_${channel.toUpperCase()}_ENABLED`, value: 'true' },
          { key: `LLM_${channel.toUpperCase()}_API_KEY`, value: 'sk-test' },
          { key: `LLM_${channel.toUpperCase()}_MODELS`, value: 'anthropic/claude-sonnet-4-6' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    expect(selectOptionValues('主模型')).toContain('openai/anthropic/claude-sonnet-4-6');
    expect(selectOptionValues('主模型')).not.toContain('anthropic/claude-sonnet-4-6');

    fireEvent.click(screen.getByRole('button', { name: label }));
    fireEvent.click(screen.getByRole('button', { name: '获取模型' }));

    const gptCheckbox = await screen.findByLabelText('openai/openai/gpt-4o-mini');
    expect(gptCheckbox).not.toBeChecked();
    // Discovered labels equal the runtime route names, so the fallback model list
    // also renders the selected route; the discovery list comes first.
    const [claudeCheckbox] = screen.getAllByLabelText('openai/anthropic/claude-sonnet-4-6');
    expect(claudeCheckbox).toBeChecked();

    fireEvent.click(gptCheckbox);
    await waitFor(() => {
      expect(screen.getByLabelText('手动模型（逗号分隔）')).toHaveValue(
        'anthropic/claude-sonnet-4-6,openai/openai/gpt-4o-mini',
      );
    });
    expect(selectOptionValues('主模型')).toContain('openai/openai/gpt-4o-mini');
  });

  it.each([
    ['https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1', 'bedrock/us.amazon.nova-lite-v1:0', ''],
    ['https://bedrock-mantle.us-east-1.api.aws/v1', 'bedrock_mantle/openai.gpt-5.4', ''],
    ['https://relay.example/v1', 'bedrock/us.amazon.nova-lite-v1:0', 'openai/'],
    ['https://relay.example/v1', 'bedrock_mantle/openai.gpt-5.4', 'openai/'],
  ])('selects the runtime alias at %s for %s', (baseUrl: string, model: string, prefix: string) => {
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'custom' },
          { key: 'LLM_CUSTOM_PROTOCOL', value: 'openai' },
          { key: 'LLM_CUSTOM_BASE_URL', value: baseUrl },
          { key: 'LLM_CUSTOM_API_KEY', value: 'channel-key' },
          { key: 'LLM_CUSTOM_MODELS', value: model },
        ]}
        configVersion="v1"
        maskToken="******"
        modelProviderPrefixes={['openai', 'bedrock', 'bedrock_mantle']}
        onSaved={() => {}}
      />
    );

    expect(selectOptionValues('主模型').filter(Boolean)).toEqual([prefix + model]);
  });

  it('keeps discovered Mantle aliases when selecting a primary and saving', async () => {
    const primary = 'bedrock_mantle/openai.gpt-5.4';
    const fallback = 'bedrock_mantle/openai.gpt-oss-20b';
    discoverLLMChannelModels.mockResolvedValue({
      success: true, message: 'OK', resolvedProtocol: 'openai', models: [primary, fallback],
    });
    update.mockResolvedValue({
      success: true, configVersion: 'v2', appliedCount: 1, skippedMaskedCount: 0,
      reloadTriggered: true, updatedKeys: ['LLM_CUSTOM_MODELS'], warnings: [],
    });
    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'custom' },
          { key: 'LLM_CUSTOM_PROTOCOL', value: 'openai' },
          { key: 'LLM_CUSTOM_BASE_URL', value: 'https://bedrock-mantle.us-east-1.api.aws/openai/v1' },
          { key: 'LLM_CUSTOM_API_KEY', value: 'channel-key' },
          { key: 'LLM_CUSTOM_MODELS', value: fallback },
        ]}
        configVersion="v1"
        maskToken="******"
        modelProviderPrefixes={['openai', 'bedrock', 'bedrock_mantle']}
        onSaved={() => {}}
      />
    );
    fireEvent.click(screen.getByRole('button', { name: /自定义渠道/ }));
    fireEvent.click(screen.getByRole('button', { name: '获取模型' }));
    fireEvent.click(await screen.findByLabelText(primary));
    expect(selectOptionValues('主模型').filter(Boolean)).toEqual([fallback, primary]);
    fireEvent.change(screen.getByLabelText('主模型'), { target: { value: primary } });
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));
    await waitFor(() => expect(update).toHaveBeenCalled());
    expect(update.mock.calls[0][0].items).toEqual(expect.arrayContaining([
      expect.objectContaining({ key: 'LLM_CUSTOM_MODELS', value: `${fallback},${primary}` }),
      expect.objectContaining({ key: 'LITELLM_MODEL', value: primary }),
    ]));
  });

  it('discovers models and writes selected values back to channel config', async () => {
    discoverLLMChannelModels.mockResolvedValue({
      success: true,
      message: 'LLM channel model discovery succeeded',
      error: null,
      resolvedProtocol: 'openai',
      models: ['qwen-plus', 'qwen-turbo'],
      latencyMs: 88,
    });
    update.mockResolvedValue({
      success: true,
      configVersion: 'v2',
      appliedCount: 1,
      skippedMaskedCount: 0,
      reloadTriggered: true,
      updatedKeys: ['LLM_DASHSCOPE_MODELS'],
      warnings: [],
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'dashscope' },
          { key: 'LLM_DASHSCOPE_PROTOCOL', value: 'openai' },
          { key: 'LLM_DASHSCOPE_BASE_URL', value: 'https://dashscope.aliyuncs.com/compatible-mode/v1' },
          { key: 'LLM_DASHSCOPE_ENABLED', value: 'true' },
          { key: 'LLM_DASHSCOPE_API_KEY', value: 'sk-test' },
          { key: 'LLM_DASHSCOPE_MODELS', value: 'qwen-old' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /Dashscope/i }));
    fireEvent.click(screen.getByRole('button', { name: '获取模型' }));

    const qwenPlusCheckbox = await screen.findByLabelText('qwen-plus');
    fireEvent.click(qwenPlusCheckbox);

    await waitFor(() => {
      expect(screen.getByLabelText('手动模型（逗号分隔）')).toHaveValue('qwen-old,qwen-plus');
    });

    expect(discoverLLMChannelModels).toHaveBeenCalledWith(
      expect.objectContaining({
        name: 'dashscope',
        protocol: 'openai',
        baseUrl: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
        apiKey: 'sk-test',
        models: ['qwen-old'],
      }),
    );

    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => {
      expect(update).toHaveBeenCalled();
    });

    const updatePayload = update.mock.calls[0][0];
    expect(updatePayload.items).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ key: 'LLM_DASHSCOPE_MODELS', value: 'qwen-old,qwen-plus' }),
      ]),
    );
  });

  it('shows structured troubleshooting hint when channel auth fails', async () => {
    testLLMChannel.mockResolvedValue({ success: false, message: 'LLM authentication failed', error: '401 Unauthorized · Bearer [REDACTED]', errorCode: 'auth', stage: 'chat_completion', retryable: false, details: {}, resolvedProtocol: 'openai', resolvedModel: 'openai/gpt-4o-mini', latencyMs: null });

    render(
      <LLMChannelEditor
        items={[{ key: 'LLM_CHANNELS', value: 'openai' }, { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' }, { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.openai.com/v1' }, { key: 'LLM_OPENAI_ENABLED', value: 'true' }, { key: 'LLM_OPENAI_API_KEY', value: 'secret-key' }, { key: 'LLM_OPENAI_MODELS', value: 'gpt-4o-mini' }]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));

    expect(await screen.findByText(/聊天调用 · 鉴权失败：LLM authentication failed/i)).toBeInTheDocument();
    expect(screen.getByText(/请检查 API Key 是否正确/i)).toBeInTheDocument();
    expect(screen.queryByText(/调整模型顺序或移除不可用模型/i)).not.toBeInTheDocument();
  });

  it('shows tested model and model-availability hints when a model is disabled', async () => {
    testLLMChannel.mockResolvedValue({
      success: false,
      message: 'LLM channel test failed',
      error: 'litellm.APIError: APIError: OpenAIException - Model disabled.',
      errorCode: 'model_not_found',
      stage: 'chat_completion',
      retryable: false,
      details: { reason: 'model_access_denied', model: 'openai/deepseek-ai/DeepSeek-V3' },
      resolvedProtocol: 'openai',
      resolvedModel: 'openai/deepseek-ai/DeepSeek-V3',
      latencyMs: null,
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'siliconflow' },
          { key: 'LLM_SILICONFLOW_PROTOCOL', value: 'openai' },
          { key: 'LLM_SILICONFLOW_BASE_URL', value: 'https://api.siliconflow.cn/v1' },
          { key: 'LLM_SILICONFLOW_ENABLED', value: 'true' },
          { key: 'LLM_SILICONFLOW_API_KEY', value: 'secret-key' },
          { key: 'LLM_SILICONFLOW_MODELS', value: 'deepseek-ai/DeepSeek-V3,Qwen/Qwen3-Coder' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /SiliconFlow/i }));
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));

    expect(await screen.findByText(/聊天调用 · 模型不可用：LLM channel test failed/i)).toBeInTheDocument();
    expect(screen.getByText(/本次测试模型：openai\/deepseek-ai\/DeepSeek-V3/i)).toBeInTheDocument();
    expect(screen.getByText(/基础连接测试默认使用模型列表首项：deepseek-ai\/DeepSeek-V3/i)).toBeInTheDocument();
    expect(screen.getByText(/基础连接测试默认只测试模型列表中的第一个模型/i)).toBeInTheDocument();
    expect(screen.getByText(/调整模型顺序或移除不可用模型/i)).toBeInTheDocument();
    expect(screen.getByText(/模型是否已开通、账号是否可见/i)).toBeInTheDocument();
    expect(screen.queryByText(/Base URL、代理、TLS/i)).not.toBeInTheDocument();
    expect(testLLMChannel).toHaveBeenCalledWith(expect.objectContaining({
      models: ['deepseek-ai/DeepSeek-V3', 'Qwen/Qwen3-Coder'],
    }));
  });

  it('shows provider blocked troubleshooting without network or model-list hints', async () => {
    testLLMChannel.mockResolvedValue({
      success: false,
      message: 'LLM request was blocked by provider or gateway policy',
      error: 'litellm.APIError: APIError: OpenAIException - Your request was blocked.',
      errorCode: 'request_blocked',
      stage: 'chat_completion',
      retryable: false,
      details: { reason: 'provider_blocked', model: 'openai/gpt-6.1-sol' },
      resolvedProtocol: 'openai',
      resolvedModel: 'openai/gpt-6.1-sol',
      latencyMs: null,
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'proxy' },
          { key: 'LLM_PROXY_PROTOCOL', value: 'openai' },
          { key: 'LLM_PROXY_BASE_URL', value: 'https://gateway.example.com/v1' },
          { key: 'LLM_PROXY_ENABLED', value: 'true' },
          { key: 'LLM_PROXY_API_KEY', value: 'secret-key' },
          { key: 'LLM_PROXY_MODELS', value: 'gpt-6.1-sol,gpt-4o-mini' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /proxy/i }));
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));

    expect(await screen.findByText(/聊天调用 · 请求被拦截/i)).toBeInTheDocument();
    expect(screen.getByText(/本次测试模型：openai\/gpt-6\.1-sol/i)).toBeInTheDocument();
    expect(screen.getByText(/账号风控、地域限制、模型权限/i)).toBeInTheDocument();
    expect(screen.queryByText(/Base URL、代理、TLS/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/调整模型顺序或移除不可用模型/i)).not.toBeInTheDocument();
  });

  it('shows focused quota exceeded troubleshooting hints', async () => {
    testLLMChannel.mockResolvedValue({
      success: false,
      message: 'LLM request was rejected by quota or rate limiting',
      error: 'quota exceeded',
      errorCode: 'quota',
      stage: 'chat_completion',
      retryable: true,
      details: { reason: 'quota_exceeded' },
      resolvedProtocol: 'openai',
      resolvedModel: 'openai/gpt-4o-mini',
      latencyMs: null,
    });

    render(
      <LLMChannelEditor
        items={[{ key: 'LLM_CHANNELS', value: 'openai' }, { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' }, { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.openai.com/v1' }, { key: 'LLM_OPENAI_ENABLED', value: 'true' }, { key: 'LLM_OPENAI_API_KEY', value: 'secret-key' }, { key: 'LLM_OPENAI_MODELS', value: 'gpt-4o-mini' }]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));

    expect(await screen.findByText(/服务商返回配额已耗尽/i)).toBeInTheDocument();
    expect(screen.queryByText(/调整模型顺序或移除不可用模型/i)).not.toBeInTheDocument();
  });

  it('does not show model-list action hints for network failures', async () => {
    testLLMChannel.mockResolvedValue({
      success: false,
      message: 'LLM request failed before a valid response was returned',
      error: 'DNS lookup failed',
      errorCode: 'network_error',
      stage: 'chat_completion',
      retryable: true,
      details: { reason: 'dns_error' },
      resolvedProtocol: 'openai',
      resolvedModel: 'openai/gpt-4o-mini',
      latencyMs: null,
    });

    render(
      <LLMChannelEditor
        items={[{ key: 'LLM_CHANNELS', value: 'openai' }, { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' }, { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.openai.com/v1' }, { key: 'LLM_OPENAI_ENABLED', value: 'true' }, { key: 'LLM_OPENAI_API_KEY', value: 'secret-key' }, { key: 'LLM_OPENAI_MODELS', value: 'gpt-4o-mini' }]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));

    expect(await screen.findByText(/域名解析失败/i)).toBeInTheDocument();
    expect(screen.queryByText(/调整模型顺序或移除不可用模型/i)).not.toBeInTheDocument();
  });

  it('does not request runtime capabilities during the basic connection test', async () => {
    testLLMChannel.mockResolvedValue({
      success: true,
      message: 'LLM channel test succeeded',
      error: null,
      errorCode: null,
      stage: 'chat_completion',
      retryable: false,
      details: {},
      resolvedProtocol: 'openai',
      resolvedModel: 'openai/gpt-4o-mini',
      latencyMs: 80,
      capabilityResults: {},
    });

    render(
      <LLMChannelEditor
        items={[{ key: 'LLM_CHANNELS', value: 'openai' }, { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' }, { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.openai.com/v1' }, { key: 'LLM_OPENAI_ENABLED', value: 'true' }, { key: 'LLM_OPENAI_API_KEY', value: 'secret-key' }, { key: 'LLM_OPENAI_MODELS', value: 'gpt-4o-mini' }]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));

    await screen.findByText(/连接成功 · openai\/gpt-4o-mini/i);
    expect(testLLMChannel).toHaveBeenCalledWith(expect.not.objectContaining({ capabilityChecks: expect.anything() }));
  });

  it('runs explicit runtime capability checks and shows detailed hints', async () => {
    testLLMChannel.mockResolvedValue({
      success: true,
      message: 'LLM channel test succeeded',
      error: null,
      errorCode: null,
      stage: 'chat_completion',
      retryable: false,
      details: {},
      resolvedProtocol: 'openai',
      resolvedModel: 'openai/gpt-4o-mini',
      latencyMs: 80,
      capabilityResults: {
        json: {
          status: 'passed',
          message: 'JSON output capability check passed',
          errorCode: null,
          stage: 'capability_json',
          retryable: false,
          details: { reason: 'json_valid' },
        },
        tools: {
          status: 'failed',
          message: 'LLM channel does not support tools capability',
          errorCode: 'capability_unsupported',
          stage: 'capability_tools',
          retryable: false,
          details: { reason: 'capability_unsupported' },
        },
      },
    });

    render(
      <LLMChannelEditor
        items={[{ key: 'LLM_CHANNELS', value: 'openai' }, { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' }, { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.openai.com/v1' }, { key: 'LLM_OPENAI_ENABLED', value: 'true' }, { key: 'LLM_OPENAI_API_KEY', value: 'secret-key' }, { key: 'LLM_OPENAI_MODELS', value: 'gpt-4o-mini' }]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    fireEvent.click(screen.getByLabelText('JSON'));
    fireEvent.click(screen.getByLabelText('Tools'));
    fireEvent.click(screen.getByRole('button', { name: '检测能力' }));

    expect(await screen.findByText(/能力检测完成：1 通过 \/ 1 失败 \/ 0 跳过/i)).toBeInTheDocument();
    expect(screen.getByText('JSON 通过')).toBeInTheDocument();
    expect(screen.getByText('Tools 失败')).toBeInTheDocument();
    expect(screen.getByText(/当前模型或兼容层不支持该能力/i)).toBeInTheDocument();
    expect(testLLMChannel).toHaveBeenCalledWith(expect.objectContaining({ capabilityChecks: ['json', 'tools'] }));
  });

  it('shows skipped runtime capabilities when the base test fails', async () => {
    testLLMChannel.mockResolvedValue({
      success: false,
      message: 'LLM authentication failed',
      error: '401 Unauthorized',
      errorCode: 'auth',
      stage: 'chat_completion',
      retryable: false,
      details: { reason: 'api_key_rejected' },
      resolvedProtocol: 'openai',
      resolvedModel: 'openai/gpt-4o-mini',
      latencyMs: null,
      capabilityResults: {
        json: {
          status: 'skipped',
          message: 'Skipped because the base channel test did not pass',
          errorCode: 'skipped',
          stage: 'capability_json',
          retryable: false,
          details: { reason: 'base_test_failed' },
        },
      },
    });

    render(
      <LLMChannelEditor
        items={[{ key: 'LLM_CHANNELS', value: 'openai' }, { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' }, { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.openai.com/v1' }, { key: 'LLM_OPENAI_ENABLED', value: 'true' }, { key: 'LLM_OPENAI_API_KEY', value: 'bad-key' }, { key: 'LLM_OPENAI_MODELS', value: 'gpt-4o-mini' }]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    fireEvent.click(screen.getByLabelText('JSON'));
    fireEvent.click(screen.getByRole('button', { name: '检测能力' }));

    expect(await screen.findByText(/能力检测完成：0 通过 \/ 0 失败 \/ 1 跳过/i)).toBeInTheDocument();
    expect(screen.getByText('JSON 跳过')).toBeInTheDocument();
    expect(screen.getByText(/服务商拒绝了当前 API Key/i)).toBeInTheDocument();
    expect(screen.getByLabelText('模型（逗号分隔）')).toBeEnabled();
  });

  it('keeps manual model input available when discovery fails', async () => {
    discoverLLMChannelModels.mockResolvedValue({
      success: false,
      message: 'Model discovery is not supported for this protocol',
      error: 'LLM channel does not support /models discovery yet',
      errorCode: 'unsupported_protocol',
      stage: 'model_discovery',
      retryable: false,
      details: {},
      resolvedProtocol: 'gemini',
      models: [],
      latencyMs: null,
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'gemini' },
          { key: 'LLM_GEMINI_PROTOCOL', value: 'gemini' },
          { key: 'LLM_GEMINI_BASE_URL', value: '' },
          { key: 'LLM_GEMINI_ENABLED', value: 'true' },
          { key: 'LLM_GEMINI_API_KEY', value: 'sk-test' },
          { key: 'LLM_GEMINI_MODELS', value: '' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /Gemini 官方/i }));
    fireEvent.click(screen.getByRole('button', { name: '获取模型' }));

    await screen.findByText(/模型发现 · 协议暂不支持：Model discovery is not supported for this protocol/i);
    expect(screen.getByText(/当前仅对 OpenAI Compatible \/ DeepSeek 渠道提供自动模型发现/i)).toBeInTheDocument();

    const manualInput = screen.getByLabelText('模型（逗号分隔）');
    fireEvent.change(manualInput, { target: { value: 'gemini-2.5-flash' } });
    expect(manualInput).toHaveValue('gemini-2.5-flash');
  });

  it('maps discovery format errors to the /models troubleshooting hint', async () => {
    discoverLLMChannelModels.mockResolvedValue({
      success: false,
      message: 'Failed to parse /models response',
      error: 'Unexpected discovery payload',
      errorCode: 'format_error',
      stage: 'response_parse',
      retryable: false,
      details: {},
      resolvedProtocol: 'openai',
      models: [],
      latencyMs: null,
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'openai' },
          { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' },
          { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.openai.com/v1' },
          { key: 'LLM_OPENAI_ENABLED', value: 'true' },
          { key: 'LLM_OPENAI_API_KEY', value: 'secret-key' },
          { key: 'LLM_OPENAI_MODELS', value: '' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    fireEvent.click(screen.getByRole('button', { name: '获取模型' }));

    expect(await screen.findByText(/响应解析 · 格式异常：Failed to parse \/models response/i)).toBeInTheDocument();
    expect(screen.getByText(/该渠道返回的 \/models 响应格式不兼容，请改为手动填写模型列表。/i)).toBeInTheDocument();
  });

  it('maps discovery empty responses to the /models troubleshooting hint', async () => {
    discoverLLMChannelModels.mockResolvedValue({
      success: false,
      message: 'No model IDs returned from /models response',
      error: 'Empty model discovery response',
      errorCode: 'empty_response',
      stage: 'model_discovery',
      retryable: false,
      details: {},
      resolvedProtocol: 'openai',
      models: [],
      latencyMs: null,
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'openai' },
          { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' },
          { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.openai.com/v1' },
          { key: 'LLM_OPENAI_ENABLED', value: 'true' },
          { key: 'LLM_OPENAI_API_KEY', value: 'secret-key' },
          { key: 'LLM_OPENAI_MODELS', value: '' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    fireEvent.click(screen.getByRole('button', { name: '获取模型' }));

    expect(await screen.findByText(/模型发现 · 空响应：No model IDs returned from \/models response/i)).toBeInTheDocument();
    expect(screen.getByText(/该渠道的 \/models 接口未返回可用模型 ID/i)).toBeInTheDocument();
    expect(screen.queryByText(/切换兼容模型、关闭额外响应模式/i)).not.toBeInTheDocument();
  });

  it('does not apply stale discovery response after channel list re-sync', async () => {
    let resolvePendingFirst!: (value: unknown) => void;
    const pendingFirst = new Promise((resolve) => {
      resolvePendingFirst = resolve;
    });

    discoverLLMChannelModels
      .mockImplementationOnce(() => pendingFirst)
      .mockResolvedValueOnce({
        success: true,
        message: 'LLM channel model discovery succeeded',
        error: null,
        resolvedProtocol: 'openai',
        models: ['dashscope-plus'],
        latencyMs: 30,
      });

    const renderResult = render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'openai' },
          { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' },
          { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.openai.com/v1' },
          { key: 'LLM_OPENAI_ENABLED', value: 'true' },
          { key: 'LLM_OPENAI_API_KEY', value: 'open-key' },
          { key: 'LLM_OPENAI_MODELS', value: 'gpt-old' },
          { key: 'LLM_DASHSCOPE_PROTOCOL', value: 'openai' },
          { key: 'LLM_DASHSCOPE_BASE_URL', value: 'https://dashscope.aliyuncs.com/compatible-mode/v1' },
          { key: 'LLM_DASHSCOPE_ENABLED', value: 'true' },
          { key: 'LLM_DASHSCOPE_API_KEY', value: 'dash-key' },
          { key: 'LLM_DASHSCOPE_MODELS', value: 'dash-old' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    fireEvent.click(screen.getByRole('button', { name: '获取模型' }));

    renderResult.rerender(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'dashscope' },
          { key: 'LLM_DASHSCOPE_PROTOCOL', value: 'openai' },
          { key: 'LLM_DASHSCOPE_BASE_URL', value: 'https://dashscope.aliyuncs.com/compatible-mode/v1' },
          { key: 'LLM_DASHSCOPE_ENABLED', value: 'true' },
          { key: 'LLM_DASHSCOPE_API_KEY', value: 'dash-key' },
          { key: 'LLM_DASHSCOPE_MODELS', value: 'dash-old' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /通义千问/i }));
    fireEvent.click(screen.getByRole('button', { name: '获取模型' }));

    const dashModelCheckbox = await screen.findByLabelText('dashscope-plus');
    fireEvent.click(dashModelCheckbox);

    expect(screen.getByLabelText('手动模型（逗号分隔）')).toHaveValue('dash-old,dashscope-plus');

    resolvePendingFirst({
      success: true,
      message: 'LLM channel model discovery succeeded',
      error: null,
      resolvedProtocol: 'openai',
      models: ['stale-openai'],
      latencyMs: 20,
    });

    await waitFor(() => {
      expect(screen.getByLabelText('手动模型（逗号分隔）')).toHaveValue('dash-old,dashscope-plus');
    });
    expect(screen.queryByLabelText('stale-openai')).not.toBeInTheDocument();
  });

  it('does not apply stale discovery response after inline channel edit', async () => {
    let resolvePendingFirst!: (value: unknown) => void;
    const pendingFirst = new Promise((resolve) => {
      resolvePendingFirst = resolve;
    });

    discoverLLMChannelModels.mockImplementationOnce(() => pendingFirst);

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'dashscope' },
          { key: 'LLM_DASHSCOPE_PROTOCOL', value: 'openai' },
          { key: 'LLM_DASHSCOPE_BASE_URL', value: 'https://dashscope.aliyuncs.com/compatible-mode/v1' },
          { key: 'LLM_DASHSCOPE_ENABLED', value: 'true' },
          { key: 'LLM_DASHSCOPE_API_KEY', value: 'dash-key' },
          { key: 'LLM_DASHSCOPE_MODELS', value: 'qwen-old' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Dashscope/i }));
    fireEvent.click(screen.getByRole('button', { name: '获取模型' }));

    const baseUrlInput = screen.getByLabelText('Base URL');
    fireEvent.change(baseUrlInput, {
      target: { value: 'https://dashscope.aliyuncs.com/compatible-mode/v2' },
    });

    resolvePendingFirst({
      success: true,
      message: 'LLM channel model discovery succeeded',
      error: null,
      resolvedProtocol: 'openai',
      models: ['stale-openai'],
      latencyMs: 20,
    });

    await waitFor(() => {
      expect(screen.getByLabelText('模型（逗号分隔）')).toHaveValue('qwen-old');
      expect(screen.queryByLabelText('stale-openai')).not.toBeInTheDocument();
    });
  });

  it('keeps remaining channel test and expanded state isolated when another channel is deleted', async () => {
    let resolveOpenAITest!: (value: unknown) => void;
    const pendingOpenAITest = new Promise((resolve) => {
      resolveOpenAITest = resolve;
    });

    testLLMChannel
      .mockImplementationOnce(() => pendingOpenAITest)
      .mockResolvedValueOnce({
        success: true,
        resolvedModel: 'qwen-max',
        latencyMs: 42,
      });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'openai,dashscope' },
          { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' },
          { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.openai.com/v1' },
          { key: 'LLM_OPENAI_ENABLED', value: 'true' },
          { key: 'LLM_OPENAI_API_KEY', value: 'sk-openai' },
          { key: 'LLM_OPENAI_MODELS', value: 'gpt-4o' },
          { key: 'LLM_DASHSCOPE_PROTOCOL', value: 'openai' },
          { key: 'LLM_DASHSCOPE_BASE_URL', value: 'https://dashscope.aliyuncs.com/compatible-mode/v1' },
          { key: 'LLM_DASHSCOPE_ENABLED', value: 'true' },
          { key: 'LLM_DASHSCOPE_API_KEY', value: 'sk-dash' },
          { key: 'LLM_DASHSCOPE_MODELS', value: 'qwen-max' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    const openaiHeader = screen.getByRole('button', { name: /OpenAI 官方/i });
    const dashHeader = screen.getByRole('button', { name: /通义千问/i });
    fireEvent.click(openaiHeader);
    fireEvent.click(dashHeader);

    const testButtons = screen.getAllByRole('button', { name: '测试连接' });
    expect(testButtons).toHaveLength(2);

    fireEvent.click(testButtons[0]);
    fireEvent.click(testButtons[1]);

    expect(await screen.findByText('连接成功 · qwen-max · 42 ms')).toBeInTheDocument();

    fireEvent.click(within(openaiHeader).getByRole('button', { name: '✕' }));

    expect(screen.queryByRole('button', { name: /OpenAI 官方/i })).not.toBeInTheDocument();
    expect(screen.getByText('连接成功 · qwen-max · 42 ms')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: '测试连接' })).toHaveLength(1);

    resolveOpenAITest({
      success: false,
      message: 'openai timed out',
      errorCode: 'timeout',
    });

    await waitFor(() => {
      expect(screen.getByText('连接成功 · qwen-max · 42 ms')).toBeInTheDocument();
      expect(screen.queryByText(/openai timed out/i)).not.toBeInTheDocument();
      expect(screen.queryByText('连接失败')).not.toBeInTheDocument();
    });
  });

  it('ignores stale testLLMChannel settlement after editing a channel', async () => {
    let resolvePendingTest!: (value: unknown) => void;
    const pendingTest = new Promise((resolve) => {
      resolvePendingTest = resolve;
    });

    testLLMChannel.mockImplementationOnce(() => pendingTest);

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_PROTOCOL', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_BASE_URL', value: 'https://api.deepseek.com/v1' },
          { key: 'LLM_DEEPSEEK_ENABLED', value: 'true' },
          { key: 'LLM_DEEPSEEK_API_KEY', value: 'sk-ds' },
          { key: 'LLM_DEEPSEEK_MODELS', value: 'deepseek-chat' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /DeepSeek 官方/i }));
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    expect(screen.getByRole('button', { name: '测试中...' })).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Base URL'), {
      target: { value: 'https://proxy.example.com/v1' },
    });

    expect(screen.queryByText('测试中...')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '测试连接' })).toBeInTheDocument();

    resolvePendingTest({
      success: true,
      resolvedModel: 'stale-deepseek',
      latencyMs: 12,
    });

    await waitFor(() => {
      expect(screen.queryByText(/stale-deepseek/i)).not.toBeInTheDocument();
      expect(screen.queryByText('连接正常')).not.toBeInTheDocument();
    });
  });

  it('preserves existing channels test and discovery states when adding a channel', async () => {
    testLLMChannel.mockResolvedValueOnce({
      success: true,
      resolvedModel: 'deepseek-chat',
      latencyMs: 33,
    });
    discoverLLMChannelModels.mockResolvedValueOnce({
      success: true,
      models: ['deepseek-chat', 'deepseek-reasoner'],
      latencyMs: 44,
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_PROTOCOL', value: 'deepseek' },
          { key: 'LLM_DEEPSEEK_BASE_URL', value: 'https://api.deepseek.com/v1' },
          { key: 'LLM_DEEPSEEK_ENABLED', value: 'true' },
          { key: 'LLM_DEEPSEEK_API_KEY', value: 'sk-ds' },
          { key: 'LLM_DEEPSEEK_MODELS', value: 'deepseek-chat' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /DeepSeek 官方/i }));
    fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
    fireEvent.click(screen.getByRole('button', { name: '获取模型' }));

    expect(await screen.findByText('连接成功 · deepseek-chat · 33 ms')).toBeInTheDocument();
    expect(await screen.findByText('已获取 2 个模型 · 44 ms')).toBeInTheDocument();

    const presetSelect = screen.getAllByRole('combobox').find((element) => (
      Array.from((element as HTMLSelectElement).options).some((option) => option.value === 'minimax')
    ));
    expect(presetSelect).toBeDefined();
    fireEvent.change(presetSelect!, { target: { value: 'minimax' } });
    fireEvent.click(screen.getByRole('button', { name: '+ 添加渠道' }));

    await screen.findByRole('button', { name: /MiniMax 官方/i });
    expect(screen.getByText('连接成功 · deepseek-chat · 33 ms')).toBeInTheDocument();
    expect(screen.getByText('已获取 2 个模型 · 44 ms')).toBeInTheDocument();
    expect(screen.getByLabelText('deepseek-reasoner')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: '测试连接' })).toHaveLength(2);
    expect(screen.getAllByLabelText('Base URL').map((input) => (input as HTMLInputElement).value)).toEqual([
      'https://api.deepseek.com/v1',
      'https://api.minimax.io/v1',
    ]);
  });

  it('guards concurrent save re-entry and ignores post-unmount async settlements', async () => {
    let resolveSave!: (value: unknown) => void;
    let resolveTest!: (value: unknown) => void;
    let rejectDiscovery!: (reason?: unknown) => void;
    const pendingSave = new Promise((resolve) => {
      resolveSave = resolve;
    });
    const pendingTest = new Promise((resolve) => {
      resolveTest = resolve;
    });
    const pendingDiscovery = new Promise((_resolve, reject) => {
      rejectDiscovery = reject;
    });

    update.mockImplementationOnce(() => pendingSave);
    testLLMChannel.mockImplementationOnce(() => pendingTest);
    discoverLLMChannelModels.mockImplementationOnce(() => pendingDiscovery);

    const onSaved = vi.fn();
    const consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});

    try {
      const { unmount } = render(
        <LLMChannelEditor
          items={[
            { key: 'LLM_CHANNELS', value: 'deepseek' },
            { key: 'LLM_DEEPSEEK_PROTOCOL', value: 'deepseek' },
            { key: 'LLM_DEEPSEEK_BASE_URL', value: 'https://api.deepseek.com/v1' },
            { key: 'LLM_DEEPSEEK_ENABLED', value: 'true' },
            { key: 'LLM_DEEPSEEK_API_KEY', value: 'sk-ds' },
            { key: 'LLM_DEEPSEEK_MODELS', value: 'deepseek-chat' },
          ]}
          configVersion="v1"
          maskToken="******"
          onSaved={onSaved}
        />,
      );

      fireEvent.click(screen.getByRole('button', { name: /DeepSeek 官方/i }));
      fireEvent.change(screen.getByLabelText('模型（逗号分隔）'), {
        target: { value: 'deepseek-chat,deepseek-reasoner' },
      });

      fireEvent.click(screen.getByRole('button', { name: '测试连接' }));
      fireEvent.click(screen.getByRole('button', { name: '获取模型' }));

      const saveButton = screen.getByRole('button', { name: '保存 AI 配置' });
      fireEvent.click(saveButton);
      fireEvent.click(saveButton);

      expect(update).toHaveBeenCalledTimes(1);

      unmount();

      await act(async () => {
        resolveSave({
          success: true,
          configVersion: 'v2',
          appliedCount: 1,
          skippedMaskedCount: 0,
          reloadTriggered: true,
          updatedKeys: ['LLM_DEEPSEEK_MODELS'],
          warnings: [],
        });
        resolveTest({
          success: true,
          resolvedModel: 'deepseek-chat',
          latencyMs: 10,
        });
        rejectDiscovery(new Error('network aborted after unmount'));
        await Promise.resolve();
      });

      expect(onSaved).toHaveBeenCalledTimes(1);
      expect(onSaved).toHaveBeenCalledWith(expect.arrayContaining([
        expect.objectContaining({ key: 'LLM_CHANNELS', value: 'deepseek' }),
      ]));
      expect(consoleErrorSpy).not.toHaveBeenCalled();
    } finally {
      consoleErrorSpy.mockRestore();
    }
  });

  describe('localization (EN)', () => {
    afterEach(() => {
      window.localStorage.removeItem(UI_LANGUAGE_STORAGE_KEY);
      document.documentElement.lang = '';
    });

    it('renders channel manager, expanded provider metadata, runtime parameters, and async results in English without CJK leakage', async () => {
      window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'en');
      const cjkPattern = /[\u4e00-\u9fff]/;

      testLLMChannel
        .mockResolvedValueOnce({
          success: true,
          resolvedModel: 'gpt-6.1-sol',
          latencyMs: 42,
        })
        .mockResolvedValueOnce({
          success: false,
          stage: 'chat_completion',
          errorCode: 'model_not_found',
          message: 'Access denied',
          details: { reason: 'model_access_denied', model: 'gpt-6.1-sol' },
        })
        .mockResolvedValueOnce({
          success: false,
          capabilityResults: {
            json: { status: 'passed', message: 'JSON ok' },
            tools: { status: 'failed', message: 'Tools unsupported', errorCode: 'capability_unsupported', details: { reason: 'capability_unsupported' } },
          },
        });
      discoverLLMChannelModels
        .mockResolvedValueOnce({
          success: true,
          models: ['gpt-6.1-sol', 'gpt-6.1-terra'],
          latencyMs: 18,
        })
        .mockResolvedValueOnce({
          success: false,
          stage: 'model_discovery',
          errorCode: 'format_error',
          message: 'Bad JSON payload',
        });

      const { container } = render(
        <UiLanguageProvider>
          <LLMChannelEditor
            items={[
              { key: 'LLM_CHANNELS', value: 'modelflare' },
              { key: 'LLM_MODELFLARE_PROTOCOL', value: 'openai' },
              { key: 'LLM_MODELFLARE_API_SURFACE', value: 'chat_completions' },
              { key: 'LLM_MODELFLARE_BASE_URL', value: 'https://modelflare.dev/v1' },
              { key: 'LLM_MODELFLARE_ENABLED', value: 'true' },
              { key: 'LLM_MODELFLARE_API_KEY', value: 'sk-mf-test' },
              { key: 'LLM_MODELFLARE_MODELS', value: 'gpt-6.1-sol' },
              { key: 'LITELLM_MODEL', value: 'openai/gpt-6.1-sol' },
            ]}
            configVersion="v1"
            maskToken="******"
            onSaved={() => {}}
          />
        </UiLanguageProvider>
      );

      expect(screen.getByText('AI Model Configuration')).toBeInTheDocument();
      expect(screen.getByText('Channel Manager')).toBeInTheDocument();
      expect(screen.getByText('Quick Add Channel')).toBeInTheDocument();
      expect(screen.getByText('1 channel')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: '+ Add Channel' })).toBeInTheDocument();
      expect(screen.getByRole('link', { name: 'Sign up for Modelflare' })).toBeInTheDocument();
      expect(screen.getByText('Channels')).toBeInTheDocument();
      expect(screen.getByText('1/1 enabled')).toBeInTheDocument();
      expect(screen.getByText('1 model configured')).toBeInTheDocument();
      expect(screen.getByText('Runtime Parameters')).toBeInTheDocument();
      expect(screen.getByLabelText('Primary Model')).toBeInTheDocument();
      expect(screen.getByLabelText('Agent Primary Model')).toBeInTheDocument();
      expect(screen.getByText('Fallback Models')).toBeInTheDocument();
      expect(screen.getByLabelText('Vision Model')).toBeInTheDocument();
      expect(screen.getByRole('option', { name: 'Auto (use first available model)' })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Save AI Config' })).toBeInTheDocument();
      expect(screen.getByText('No unsaved changes')).toBeInTheDocument();
      expect(container.textContent).not.toMatch(cjkPattern);

      // Expand Modelflare row
      fireEvent.click(screen.getByRole('button', { name: /Modelflare \(Aggregator\)/i }));
      expect(await screen.findByLabelText('Channel Name')).toBeInTheDocument();
      expect(screen.getByLabelText('Protocol')).toBeInTheDocument();
      expect(screen.getByLabelText('API Surface')).toBeInTheDocument();
      expect(screen.getByLabelText('Base URL')).toBeInTheDocument();
      expect(screen.getByLabelText('API Key')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Fetch Models' })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Test Connection' })).toBeInTheDocument();
      expect(screen.getByText('Runtime Capability Checks (Optional)')).toBeInTheDocument();
      expect(screen.getByText('Config Reference')).toBeInTheDocument();
      expect(screen.getByText('Modelflare Exclusive Sign-up')).toBeInTheDocument();
      expect(container.textContent).not.toMatch(cjkPattern);

      // Test connection success & failure
      fireEvent.click(screen.getByRole('button', { name: 'Test Connection' }));
      expect(await screen.findByText('Connected · gpt-6.1-sol · 42 ms')).toBeInTheDocument();
      expect(screen.getByText('Basic connectivity test uses the first model in the list: gpt-6.1-sol')).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Test Connection' }));
      expect(await screen.findByText('Chat Completion · Model Unavailable: Access denied')).toBeInTheDocument();
      expect(screen.getByText(/Tested model: gpt-6\.1-sol\./)).toBeInTheDocument();
      expect(container.textContent).not.toMatch(cjkPattern);

      // Fetch models success & error
      fireEvent.click(screen.getByRole('button', { name: 'Fetch Models' }));
      expect(await screen.findByText('Fetched 2 models · 18 ms')).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Fetch Models' }));
      expect(await screen.findByText('Model Discovery · Format Error: Bad JSON payload')).toBeInTheDocument();
      expect(container.textContent).not.toMatch(cjkPattern);

      // Capability check
      fireEvent.click(screen.getByLabelText('JSON'));
      fireEvent.click(screen.getByLabelText('Tools'));
      fireEvent.click(screen.getByRole('button', { name: 'Check Capabilities' }));
      expect(await screen.findByText('Capability checks complete: 1 passed / 1 failed / 0 skipped')).toBeInTheDocument();
      expect(screen.getByText('JSON Passed')).toBeInTheDocument();
      expect(screen.getByText('Tools Failed')).toBeInTheDocument();
      expect(container.textContent).not.toMatch(cjkPattern);

      // Empty channel name validation error
      fireEvent.change(screen.getByLabelText('Channel Name'), { target: { value: '' } });
      fireEvent.click(screen.getByRole('button', { name: 'Save AI Config' }));
      expect(await screen.findByText('Channel name cannot be empty and may only contain lowercase letters, numbers, or underscores.')).toBeInTheDocument();
      expect(container.textContent).not.toMatch(cjkPattern);
    });

    it('re-localizes in-flight and settled channel async results when UI language switches', async () => {
      window.localStorage.setItem(UI_LANGUAGE_STORAGE_KEY, 'zh');
      const cjkPattern = /[\u4e00-\u9fff]/;

      let resolveTest!: (v: unknown) => void;
      let resolveDiscover!: (v: unknown) => void;
      let resolveCap!: (v: unknown) => void;
      let resolveSave!: (v: unknown) => void;
      testLLMChannel
        .mockImplementationOnce(() => new Promise((r) => { resolveTest = r; }))
        .mockImplementationOnce(() => new Promise((r) => { resolveCap = r; }));
      discoverLLMChannelModels.mockImplementationOnce(() => new Promise((r) => { resolveDiscover = r; }));
      update.mockImplementationOnce(() => new Promise((r) => { resolveSave = r; }));

      render(
        <UiLanguageProvider>
          <UiLanguageToggle />
          <div data-testid="channel-editor-surface">
            <LLMChannelEditor
              items={[
                { key: 'LLM_CHANNELS', value: 'modelflare' },
                { key: 'LLM_MODELFLARE_PROTOCOL', value: 'openai' },
                { key: 'LLM_MODELFLARE_API_SURFACE', value: 'chat_completions' },
                { key: 'LLM_MODELFLARE_BASE_URL', value: 'https://modelflare.dev/v1' },
                { key: 'LLM_MODELFLARE_ENABLED', value: 'true' },
                { key: 'LLM_MODELFLARE_API_KEY', value: 'sk-mf-test' },
                { key: 'LLM_MODELFLARE_MODELS', value: 'gpt-6.1-sol' },
                { key: 'LITELLM_MODEL', value: 'openai/gpt-6.1-sol' },
              ]}
              configVersion="v1"
              maskToken="******"
              onSaved={() => {}}
            />
          </div>
        </UiLanguageProvider>
      );

      // Expand row in ZH, modify temperature so Save button enables, then start all 4 async requests in ZH
      fireEvent.click(screen.getByRole('button', { name: /Modelflare（聚合平台）/i }));
      fireEvent.change(screen.getByRole('slider'), { target: { value: '0.5' } });
      fireEvent.click(await screen.findByRole('button', { name: '测试连接' }));
      fireEvent.click(screen.getByRole('button', { name: '获取模型' }));
      fireEvent.click(screen.getByLabelText('JSON'));
      fireEvent.click(screen.getByRole('button', { name: '检测能力' }));
      fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

      // Switch to EN while all 4 requests are still in flight -> loading labels update live to EN
      fireEvent.click(screen.getByRole('button', { name: '切换界面语言' }));
      expect(await screen.findByText('Fetching model list...')).toBeInTheDocument();
      expect(screen.getByText('Checking runtime capabilities...')).toBeInTheDocument();
      expect(screen.getByText('Testing')).toBeInTheDocument();

      // Resolve all 4 requests -> results must render cleanly in EN without ZH leakage
      await act(async () => {
        resolveTest({ success: true, resolvedModel: 'gpt-6.1-sol', latencyMs: 42 });
        resolveDiscover({ success: true, models: ['gpt-6.1-sol', 'gpt-6.1-terra'], latencyMs: 18 });
        resolveCap({
          success: true,
          capabilityResults: {
            json: { status: 'passed', message: 'JSON ok' },
          },
        });
        resolveSave({ warnings: [] });
      });

      expect(await screen.findByText('Connected · gpt-6.1-sol · 42 ms')).toBeInTheDocument();
      expect(screen.getByText('Fetched 2 models · 18 ms')).toBeInTheDocument();
      expect(screen.getByText('Capability checks complete: 1 passed / 0 failed / 0 skipped')).toBeInTheDocument();
      expect(screen.getByText('AI configuration saved')).toBeInTheDocument();
      expect(screen.getByTestId('channel-editor-surface').textContent).not.toMatch(cjkPattern);

      // Switch back to ZH after completion -> all 4 settled results must re-render in ZH
      fireEvent.click(screen.getByRole('button', { name: 'Switch UI language' }));
      expect(await screen.findByText('连接成功 · gpt-6.1-sol · 42 ms')).toBeInTheDocument();
      expect(screen.getByText('已获取 2 个模型 · 18 ms')).toBeInTheDocument();
      expect(screen.getByText('能力检测完成：1 通过 / 0 失败 / 0 跳过')).toBeInTheDocument();
      expect(screen.getByText('AI 配置已保存')).toBeInTheDocument();
    });
  });

  it('clears settled capability summary, hint, and badges when editing Base URL', async () => {
    testLLMChannel.mockResolvedValueOnce({
      success: true,
      message: 'LLM channel test succeeded',
      error: null,
      errorCode: null,
      stage: 'chat_completion',
      retryable: false,
      details: {},
      resolvedProtocol: 'openai',
      resolvedModel: 'openai/gpt-4o-mini',
      latencyMs: 80,
      capabilityResults: {
        json: {
          status: 'passed',
          message: 'JSON output capability check passed',
          errorCode: null,
          stage: 'capability_json',
          retryable: false,
          details: { reason: 'json_valid' },
        },
        tools: {
          status: 'failed',
          message: 'LLM channel does not support tools capability',
          errorCode: 'capability_unsupported',
          stage: 'capability_tools',
          retryable: false,
          details: { reason: 'capability_unsupported' },
        },
      },
    });

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'openai' },
          { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' },
          { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.openai.com/v1' },
          { key: 'LLM_OPENAI_ENABLED', value: 'true' },
          { key: 'LLM_OPENAI_API_KEY', value: 'secret-key' },
          { key: 'LLM_OPENAI_MODELS', value: 'gpt-4o-mini' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    fireEvent.click(screen.getByLabelText('JSON'));
    fireEvent.click(screen.getByLabelText('Tools'));
    fireEvent.click(screen.getByRole('button', { name: '检测能力' }));

    expect(await screen.findByText(/能力检测完成：1 通过 \/ 1 失败 \/ 0 跳过/i)).toBeInTheDocument();
    expect(screen.getByText('JSON 通过')).toBeInTheDocument();
    expect(screen.getByText('Tools 失败')).toBeInTheDocument();
    expect(screen.getByText(/当前模型或兼容层不支持该能力/i)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Base URL'), {
      target: { value: 'https://proxy.example.com/v1' },
    });

    expect(screen.queryByText(/能力检测完成：/i)).not.toBeInTheDocument();
    expect(screen.queryByText('JSON 通过')).not.toBeInTheDocument();
    expect(screen.queryByText('Tools 失败')).not.toBeInTheDocument();
    expect(screen.queryByText(/当前模型或兼容层不支持该能力/i)).not.toBeInTheDocument();
    expect(screen.getByLabelText('JSON')).toBeChecked();
    expect(screen.getByLabelText('Tools')).toBeChecked();
  });

  it('clears in-flight capability check loading text and ignores late response when editing models', async () => {
    let resolveCheck!: (value: Awaited<ReturnType<typeof testLLMChannel>>) => void;
    testLLMChannel.mockImplementationOnce(
      () => new Promise<Awaited<ReturnType<typeof testLLMChannel>>>((resolve) => {
        resolveCheck = resolve;
      }),
    );

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'openai' },
          { key: 'LLM_OPENAI_PROTOCOL', value: 'openai' },
          { key: 'LLM_OPENAI_BASE_URL', value: 'https://api.openai.com/v1' },
          { key: 'LLM_OPENAI_ENABLED', value: 'true' },
          { key: 'LLM_OPENAI_API_KEY', value: 'secret-key' },
          { key: 'LLM_OPENAI_MODELS', value: 'gpt-4o-mini' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /OpenAI 官方/i }));
    fireEvent.click(screen.getByLabelText('JSON'));
    fireEvent.click(screen.getByRole('button', { name: '检测能力' }));

    expect(screen.getByText('正在检测运行时能力...')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('模型（逗号分隔）'), {
      target: { value: 'gpt-4o-mini,gpt-4.1-mini' },
    });

    expect(screen.queryByText('正在检测运行时能力...')).not.toBeInTheDocument();

    await act(async () => {
      resolveCheck({
        success: true,
        message: 'LLM channel test succeeded',
        error: null,
        errorCode: null,
        stage: 'chat_completion',
        retryable: false,
        details: {},
        resolvedProtocol: 'openai',
        resolvedModel: 'openai/gpt-4o-mini',
        latencyMs: 50,
        capabilityResults: {
          json: {
            status: 'passed',
            message: 'JSON output capability check passed',
            errorCode: null,
            stage: 'capability_json',
            retryable: false,
            details: { reason: 'json_valid' },
          },
        },
      });
      await Promise.resolve();
    });

    expect(screen.queryByText(/能力检测完成：/i)).not.toBeInTheDocument();
    expect(screen.queryByText('JSON 通过')).not.toBeInTheDocument();
  });

  it('preserves pre-sanitization runtime model selections when card save fails', async () => {
    update.mockRejectedValueOnce(new Error('Validation failed on server'));

    render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'primary,backup' },
          { key: 'LLM_PRIMARY_PROTOCOL', value: 'openai' },
          { key: 'LLM_PRIMARY_BASE_URL', value: 'https://primary.example/v1' },
          { key: 'LLM_PRIMARY_ENABLED', value: 'true' },
          { key: 'LLM_PRIMARY_API_KEY', value: 'sk-primary' },
          { key: 'LLM_PRIMARY_MODELS', value: 'gpt-4o-mini,gpt-4.1-mini' },
          { key: 'LLM_BACKUP_PROTOCOL', value: 'anthropic' },
          { key: 'LLM_BACKUP_BASE_URL', value: '' },
          { key: 'LLM_BACKUP_ENABLED', value: 'true' },
          { key: 'LLM_BACKUP_API_KEY', value: 'sk-backup' },
          { key: 'LLM_BACKUP_MODELS', value: 'claude-sonnet-4' },
          { key: 'LITELLM_MODEL', value: 'openai/gpt-4o-mini' },
          { key: 'LITELLM_FALLBACK_MODELS', value: 'openai/gpt-4.1-mini' },
          { key: 'AGENT_LITELLM_MODEL', value: '' },
          { key: 'VISION_MODEL', value: '' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
      />,
    );

    const checkboxes = screen.getAllByRole('checkbox');
    // First checkbox enables/disables the primary channel.
    fireEvent.click(checkboxes[0]);
    fireEvent.click(screen.getByRole('button', { name: '保存 AI 配置' }));

    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));

    // Re-enable primary channel after save failure: original runtime selections must still be intact.
    fireEvent.click(screen.getAllByRole('checkbox')[0]);
    await waitFor(() => {
      expect(screen.getByLabelText('主模型')).toHaveValue('openai/gpt-4o-mini');
    });
    const fallbackCheckbox = screen.getByLabelText('openai/gpt-4.1-mini') as HTMLInputElement;
    expect(fallbackCheckbox.checked).toBe(true);
  });

  it('expands and displays server validation issues passed from unified SettingsPage save', async () => {
    const { rerender } = render(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'primary' },
          { key: 'LLM_PRIMARY_PROTOCOL', value: 'openai' },
          { key: 'LLM_PRIMARY_BASE_URL', value: 'https://primary.example/v1' },
          { key: 'LLM_PRIMARY_ENABLED', value: 'true' },
          { key: 'LLM_PRIMARY_API_KEY', value: 'sk-primary' },
          { key: 'LLM_PRIMARY_MODELS', value: 'gpt-4o-mini' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
        externalValidationIssues={[]}
      />,
    );

    // Collapse the editor first.
    fireEvent.click(screen.getByRole('button', { name: /AI 模型配置/i }));
    expect(screen.queryByRole('button', { name: '保存 AI 配置' })).not.toBeInTheDocument();

    rerender(
      <LLMChannelEditor
        items={[
          { key: 'LLM_CHANNELS', value: 'primary' },
          { key: 'LLM_PRIMARY_PROTOCOL', value: 'openai' },
          { key: 'LLM_PRIMARY_BASE_URL', value: 'https://primary.example/v1' },
          { key: 'LLM_PRIMARY_ENABLED', value: 'true' },
          { key: 'LLM_PRIMARY_API_KEY', value: 'sk-primary' },
          { key: 'LLM_PRIMARY_MODELS', value: 'gpt-4o-mini' },
        ]}
        configVersion="v1"
        maskToken="******"
        onSaved={() => {}}
        externalValidationIssues={[
          {
            key: 'LLM_CHANNELS',
            code: 'duplicate_channel_name',
            message: "LLM channel 'primary' is declared more than once",
            severity: 'error',
          },
        ]}
      />,
    );

    expect(await screen.findByText('服务端渠道配置校验未通过')).toBeInTheDocument();
    expect(screen.getByText(/LLM_CHANNELS: LLM channel 'primary' is declared more than once/)).toBeInTheDocument();
  });
});
