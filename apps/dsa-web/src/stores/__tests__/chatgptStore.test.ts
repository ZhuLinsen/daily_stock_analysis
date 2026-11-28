import { afterEach, expect, it, vi } from 'vitest';
import { chatgptApi } from '../../api/chatgpt';
import { useChatGPTStore } from '../chatgptStore';

const key = 'dsa.chatgpt.model';
const connected = { available: true, connected: true, connection_id: 'current' };
const model = { slug: 'selected-model', display_name: 'Selected model' };

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.removeItem(key);
  useChatGPTStore.setState({ status: null, model: '', models: [] });
});

it.each([
  { connectionId: 'current', catalog: [model], expected: model.slug },
  { connectionId: 'another-connection', catalog: [model], expected: '' },
  { connectionId: 'current', catalog: [{ slug: 'another-model', display_name: 'Another model' }], expected: '' },
])('restores only a model in the current connection catalog ($connectionId, $expected)', async ({
  connectionId, catalog, expected,
}) => {
  const status = vi.spyOn(chatgptApi, 'status').mockResolvedValue({ ...connected, connection_id: connectionId });
  const models = vi.spyOn(chatgptApi, 'models').mockResolvedValue([model]);
  const { selectModel, refresh, recheckStatus } = useChatGPTStore.getState();
  await refresh();
  selectModel(model.slug);
  const recorded = JSON.stringify({ connection_id: connectionId, model: model.slug });
  expect(localStorage.getItem(key)).toBe(recorded);

  useChatGPTStore.setState({ status: null, model: '', models: [] });
  status.mockResolvedValue(connected);
  models.mockResolvedValue(catalog);
  await recheckStatus();
  expect(useChatGPTStore.getState().model).toBe('');

  await refresh();
  expect(models).toHaveBeenLastCalledWith(connected.connection_id, false);
  expect(useChatGPTStore.getState().model).toBe(expected);
  expect(localStorage.getItem(key)).toBe(expected ? recorded : null);
});
