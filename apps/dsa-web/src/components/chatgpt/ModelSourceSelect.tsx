import { Link } from 'react-router-dom';
import { useUiLanguage } from '../../contexts/UiLanguageContext';
import { useChatGPTStore } from '../../stores/chatgptStore';

export function ModelSourceSelect({ selected, onChange }: { selected: boolean; onChange: (selected: boolean) => void }) {
  const { t } = useUiLanguage();
  const status = useChatGPTStore((state) => state.status);
  const model = useChatGPTStore((state) => state.model);
  const models = useChatGPTStore((state) => state.models);
  const selectModel = useChatGPTStore((state) => state.selectModel);
  const selectClass = 'min-w-0 max-w-52 rounded-lg border border-subtle bg-surface px-2 py-1.5';
  if (!selected && !status?.available) return null;
  return (
    <div className="flex flex-wrap items-center gap-2 text-xs text-secondary-text">
      <label className="flex items-center gap-2">
        {t('chat.modelSource')}
        <select className={selectClass} value={selected ? 'chatgpt' : 'default'} onChange={(event) => onChange(event.target.value === 'chatgpt')}>
          <option value="default">{t('chat.configuredModels')}</option>
          <option value="chatgpt">{t('chat.chatgptBackendBadge')}</option>
        </select>
      </label>
      {selected && (status?.connected && models.length > 0 ? (
        <label className="flex min-w-0 items-center gap-2">
          {t('chat.planModel')}
          <select className={selectClass} value={model} onChange={(event) => selectModel(event.target.value)}>
            <option value="">{t('chat.choosePlanModel')}</option>
            {models.map(({ slug, display_name }) => <option key={slug} value={slug}>{display_name || slug}</option>)}
          </select>
        </label>
      ) : (
        <Link to="/settings" className="underline">{t('chat.connectInSettings')}</Link>
      ))}
      {selected && status?.usage_pause_id && (
        <span role="status">
          {t('chat.usagePaused')}{' '}
          <a href="https://chatgpt.com/settings/usage" target="_blank" rel="noreferrer" className="underline">
            {t('chat.manageUsage')}
          </a>{' '}
          <Link to="/settings" className="underline">{t('chat.resumeUsageInSettings')}</Link>
        </span>
      )}
    </div>
  );
}
