import { isAxiosError } from 'axios';
import { create } from 'zustand';
import { chatgptApi, type DisconnectTarget, type ChatGPTModel, type ChatGPTStatus } from '../api/chatgpt';
import { extractErrorCode, getParsedApiError } from '../api/error';
import type { ChatGPTModelSource } from '../types/modelSource';

interface ChatGPTState {
  status: ChatGPTStatus | null;
  models: ChatGPTModel[];
  model: string;
  error: string | null;
  refresh: (refreshModels?: boolean) => Promise<void>;
  recheckStatus: () => Promise<void>;
  selectModel: (model: string) => void;
  disconnect: (target: DisconnectTarget) => Promise<boolean | null | undefined>;
}

const connectionErrors = new Set([
  'chatgpt_target_changed',
  'chatgpt_plan_permission_required',
  'chatgpt_reauthorization_required',
]);
const statusReadbackErrors = new Set(['chatgpt_protocol_error', 'chatgpt_refresh_unavailable', 'chatgpt_store_unavailable']);

const MODEL_SELECTION_KEY = 'dsa.chatgpt.model';

function rememberedSelection(): { connection_id: string; model: string } | null {
  try {
    return JSON.parse(window.localStorage.getItem(MODEL_SELECTION_KEY) ?? 'null');
  } catch {
    return null;
  }
}

function rememberSelection(connectionId: string | undefined, model = '') {
  try {
    if (connectionId && model) {
      window.localStorage.setItem(MODEL_SELECTION_KEY, JSON.stringify({ connection_id: connectionId, model }));
    } else {
      window.localStorage.removeItem(MODEL_SELECTION_KEY);
    }
  } catch {
    // Browsers can disable persistent storage. The current tab still has its selection.
  }
}

let readSequence = 0;

export const useChatGPTStore = create<ChatGPTState>((set, get) => {
  function applyStatus(status: ChatGPTStatus) {
    if (rememberedSelection()?.connection_id !== status.connection_id || !status.connected) {
      rememberSelection(undefined);
    }
    const changed = status.connection_id !== get().status?.connection_id;
    set({
      status, error: null,
      ...(changed || !status.connected ? { models: [], model: '' } : {}),
    });
  }

  async function syncConnection(read: number, refreshModels = false) {
    let failedConnection: string | undefined;
    let catalogError: unknown;
    while (read === readSequence) {
      const status = await chatgptApi.status();
      if (read !== readSequence) return;
      applyStatus(status);
      const id = status.connection_id;
      if (!status.connected || !id) return status;
      if (id === failedConnection) {
        if (catalogError) throw catalogError;
        return status;
      }
      if (!refreshModels && get().models.length) return status;
      try {
        const models = await chatgptApi.models(id, refreshModels);
        if (read !== readSequence) return;
        const remembered = rememberedSelection();
        const requested = get().model || (remembered?.connection_id === id ? remembered.model : '');
        const model = models.some(({ slug }) => slug === requested) ? requested : '';
        rememberSelection(id, model);
        set({ models, model });
        return status;
      } catch (error) {
        if (read !== readSequence) return;
        const code = isAxiosError(error) && extractErrorCode(error.response?.data);
        if (code && connectionErrors.has(code)) {
          // The old selection is invalid even if the next status read fails.
          rememberSelection(undefined);
          set({ status: null, model: '', models: [] });
        } else if (code && statusReadbackErrors.has(code)) {
          catalogError = error;
        } else {
          throw error;
        }
        failedConnection = id;
        refreshModels = false;
      }
    }
  }

  return {
    status: null, models: [], model: '', error: null,
    selectModel: (model) => {
      const { status, models } = get();
      if (!status?.connected || !status.connection_id || (model && !models.some(({ slug }) => slug === model))) return;
      rememberSelection(status.connection_id, model);
      set({ model });
    },
    recheckStatus: async () => {
      const read = ++readSequence;
      try {
        const status = await chatgptApi.status();
        if (read === readSequence) applyStatus(status);
      } catch (error) {
        if (read === readSequence) set({ error: getParsedApiError(error).message });
      }
    },
    refresh: async (refreshModels = false) => {
      const read = ++readSequence;
      try {
        await syncConnection(read, refreshModels);
      } catch (error) {
        if (read === readSequence) set({ error: getParsedApiError(error).message });
      }
    },
    disconnect: async (target) => {
      const connectionId = 'connection_id' in target ? target.connection_id : undefined;
      const signingOut = 'identity_id' in target;
      const readStatus = signingOut ? get().recheckStatus : get().refresh;
      ++readSequence;
      let result;
      try {
        result = await chatgptApi.disconnect(target);
      } catch (error) {
        if (!isAxiosError(error)) throw error;
        if (error.response) {
          const code = extractErrorCode(error.response.data);
          if (code === 'chatgpt_target_changed' || code === 'chatgpt_connection_busy' || code === 'chatgpt_store_unavailable') await readStatus();
          throw error;
        }
        if (signingOut) {
          await readStatus();
          return undefined;
        }
        const status = await syncConnection(++readSequence).catch(() => undefined);
        if (status?.available && !status.connected && status.pending === false && !status.disconnect_retry_connection_id) return false;
        return undefined;
      }

      const status = get().status;
      if (connectionId && rememberedSelection()?.connection_id === connectionId) rememberSelection(undefined);
      if (connectionId && status?.connection_id === connectionId) {
        set({ status: null, models: [], model: '' });
      }
      await readStatus();
      return result.revocation_confirmed;
    },
  };
});

export function currentChatGPTSource(status: ChatGPTStatus | null, model: string): ChatGPTModelSource | undefined {
  if (status?.connected && status.connection_id && model && !status.usage_pause_id) {
    return { provider: 'chatgpt_siwc', connection_id: status.connection_id, model };
  }
}
