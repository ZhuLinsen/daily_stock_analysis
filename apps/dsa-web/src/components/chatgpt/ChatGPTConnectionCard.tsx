import { useUiLanguage } from '../../contexts/UiLanguageContext';
import { useEffect, useState } from 'react';
import { chatgptApi, type DisconnectTarget, type ConnectTarget } from '../../api/chatgpt';
import { isAxiosError } from 'axios';
import { extractErrorCode, getParsedApiError } from '../../api/error';
import type { UiTextKey } from '../../i18n/uiText';
import { useChatGPTStore } from '../../stores/chatgptStore';

const messages: Record<string, UiTextKey> = {
  chatgpt_deployment_unsupported: 'chat.localSourceRequired',
  chatgpt_store_unavailable: 'chat.fixStorageBeforeRecheck',
  chatgpt_admin_auth_required: 'chat.adminAuthRequired',
  chatgpt_reauthorization_required: 'chat.reauthInvalid',
  chatgpt_refresh_unavailable: 'chat.refreshUnconfirmed',
  chatgpt_consent_declined: 'chat.authorizationDeclined',
  chatgpt_authorization_timeout: 'chat.authorizationTimedOut',
  chatgpt_invalid_identity: 'chat.authorizationAccountMismatch',
};

type Notice = { key: UiTextKey; message?: never } | { key?: never; message: string };

export function ChatGPTConnectionCard() {
  const { status, models, model, error, refresh, recheckStatus, selectModel, disconnect } = useChatGPTStore();
  const { t } = useUiLanguage();
  const [working, setWorking] = useState(false);
  const [manualRead, setManualRead] = useState<'status' | 'models' | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const disconnectRetryId = status?.disconnect_retry_connection_id;

  const storagePaused = status?.available === false && status.error === 'chatgpt_store_unavailable';
  const authorizationPending = status?.pending && !storagePaused;
  const revocationPending = status?.revocations?.some(record => record.state === 'pending');

  useEffect(() => { void refresh(); }, [refresh]);
  useEffect(() => {
    if (manualRead || (!authorizationPending && !revocationPending)) return;
    const poll = authorizationPending ? refresh : recheckStatus;
    let reading = false;
    const timer = window.setInterval(async () => {
      if (reading) return;
      reading = true;
      try {
        if (storagePaused) setNotice(null);
        await poll();
      } finally {
        reading = false;
      }
    }, 1000);
    return () => window.clearInterval(timer);
  }, [authorizationPending, manualRead, recheckStatus, refresh, revocationPending, storagePaused]);

  async function readFromButton(target: 'status' | 'models') {
    setManualRead(target);
    setNotice(null);
    try {
      if (target === 'status') await recheckStatus();
      else await refresh(true);
    } finally {
      setManualRead(null);
    }
  }

  async function connect(target: ConnectTarget) {
    const tab = window.open('about:blank', '_blank');
    if (!tab) {
      setNotice({ key: 'chat.authorizationPopupBlocked' });
      return;
    }
    tab.opener = null;
    setWorking(true);
    setNotice(null);
    try {
      const result = await chatgptApi.connect(target);
      tab.location.replace(result.authorization_url);
      await refresh();
    } catch (error) {
      tab.close();
      const code = isAxiosError(error) && extractErrorCode(error.response?.data);
      if (code === 'chatgpt_target_changed' || code === 'chatgpt_connection_busy') await refresh();
      if (code !== 'chatgpt_connection_busy' || !useChatGPTStore.getState().status?.disconnect_retry_connection_id) {
        setNotice({ message: getParsedApiError(error).message });
      }
    } finally {
      setWorking(false);
    }
  }

  async function disconnectCurrent(target: DisconnectTarget) {
    setWorking(true);
    setNotice(null);
    try {
      const confirmed = await disconnect(target);
      if (confirmed === undefined && !useChatGPTStore.getState().status?.disconnect_retry_connection_id) {
        setNotice({ key: 'chat.disconnectStatusUnknown' });
      }
      if (confirmed === false) setNotice({ key: 'attempt_id' in target ? 'chat.cancelledLocally' : 'chat.disconnectedLocally' });
    } catch (error) {
      const code = isAxiosError(error) && extractErrorCode(error.response?.data);
      if (code === 'chatgpt_store_unavailable' && useChatGPTStore.getState().status?.disconnect_retry_connection_id) return;
      setNotice(code === 'chatgpt_target_changed'
        ? { key: 'chat.chatGPTConnectionChanged' } : { message: getParsedApiError(error).message });
    } finally {
      setWorking(false);
    }
  }

  async function resumeUsage(connectionId: string, pauseId: string) {
    setWorking(true);
    setNotice(null);
    try {
      await chatgptApi.resumeUsage(connectionId, pauseId);
    } catch (error) {
      setNotice({ message: getParsedApiError(error).message });
    } finally {
      await recheckStatus();
      setWorking(false);
    }
  }

  const connectionId = status?.connection_id;
  const pauseId = status?.usage_pause_id;
  const retryId = status?.retry_id;
  const currentLabel = status?.account_label;
  const identityOnly = status?.actions?.some(action => action.kind === 'sign_out');
  const statusMessage = status?.error === 'chatgpt_plan_permission_required'
    ? identityOnly
      ? t('chat.planPermissionForSignedInAccount', { account: currentLabel || 'ChatGPT' })
      : t('chat.reauthorizeForPlanPermission')
    : status?.error === 'chatgpt_dependency_missing' ? t('chat.installChatGPTDependencies')
      : status?.error ? t(messages[status.error] ?? 'chat.authorizationIncomplete')
        : status?.reauth_reason === 'credential_invalid' ? t('chat.reauthInvalid') : null;
  const pendingMessage = status?.cancelling || !status?.attempt_id
    ? t('chat.finishingAuthorization')
    : t('chat.completeAuthorizationInChatGPT');
  const feedback = storagePaused ? error : notice?.key ? t(notice.key) : notice?.message ?? error;
  const button = 'rounded-lg border border-subtle bg-surface px-3 py-1.5 text-sm disabled:opacity-50';

  return (
    <section aria-labelledby="chatgpt-connection-title" className="space-y-3 border-t border-subtle pt-4">
      <h3 id="chatgpt-connection-title" className="text-sm font-semibold">{t('chat.chatgptBackendBadge')}</h3>
      <p aria-live="polite" className="text-sm text-secondary-text">
        {status?.error === 'chatgpt_restart_required' ? t('chat.restartAfterEnablingAdminAuth')
          : storagePaused ? t(status.restart_required ? 'chat.restartBeforeRecheck' : 'chat.fixStorageBeforeRecheck')
          : disconnectRetryId ? t('chat.fixStorageBeforeRetryingDisconnect') : notice?.key === 'chat.disconnectStatusUnknown' ? null : status?.pending ? pendingMessage : status?.connected
          ? t('chat.authorizedAccount', { account: currentLabel || 'ChatGPT' })
          : statusMessage || (status?.available ? t('chat.authorizationAvailable') : null)}
      </p>
      {storagePaused && (
        <button type="button" className={button} disabled={working || manualRead !== null} onClick={() => void readFromButton('status')}>
          {t(manualRead === 'status' ? 'chat.checkingConnection' : 'chat.recheckConnection')}
        </button>
      )}
      {status?.available && (
        <div className="flex flex-wrap items-center gap-2">
          {status.connected ? (
            <>
              {pauseId && connectionId && (
                <div role="status" className="flex w-full flex-wrap items-center gap-2 text-sm">
                  <span>{t('chat.usagePaused')}</span>
                  <a href="https://chatgpt.com/settings/usage" target="_blank" rel="noreferrer" className="underline">
                    {t('chat.manageUsage')}
                  </a>
                  <button type="button" className={button} disabled={working || manualRead !== null}
                    onClick={() => void resumeUsage(connectionId, pauseId)}>
                    {t('chat.resumeUsage')}
                  </button>
                </div>
              )}
              <label className="flex flex-wrap items-center gap-2 text-sm">
                {t('common.model')}
                <select className="max-w-full rounded-lg border border-subtle bg-surface px-2 py-1.5" value={model} onChange={(event) => selectModel(event.target.value)}>
                  <option value="">{t('chat.choosePlanModel')}</option>
                  {models.map(({ slug, display_name }) => <option key={slug} value={slug}>{display_name}</option>)}
                </select>
              </label>
              <button type="button" className={button} disabled={working || manualRead !== null} onClick={() => void readFromButton('models')}>{t('chat.refreshPlanModels')}</button>
            </>
          ) : null}
          {status.actions?.map(action => {
            switch (action.kind) {
              case 'cancel':
              case 'retry_disconnect':
              case 'disconnect':
              case 'sign_out':
                return <button key={action.kind} type="button" className={button} disabled={working}
                  onClick={() => void disconnectCurrent(action.target)}>
                  {action.kind === 'cancel' ? t('chat.cancelAuthorization')
                    : action.kind === 'disconnect' ? t('chat.disconnectChatGPT')
                      : t(action.kind === 'sign_out' ? 'chat.signOutChatGPT' : 'chat.retryDisconnect')}
                </button>;
              default:
                return <button key={JSON.stringify(action.target)} type="button" className={button} disabled={working}
                  onClick={() => void connect(action.target)}>
                  {action.kind === 'continue' ? t('chat.continueAuthorization')
                    : action.kind === 'new' ? (retryId ? t('chat.restartAuthorization') : t('chat.newAuthorization'))
                    : action.kind === 'grant_plan' ? t('chat.grantChatGPTPlan', { account: action.label ?? 'ChatGPT' })
                    : retryId ? t('chat.abandonRetryForSavedAccount', { account: action.label ?? 'ChatGPT' })
                    : t('chat.reauthorizeRegistration', { account: action.label ?? 'ChatGPT' })}
                </button>;
            }
          })}
          {!status.usage_pause_id && (
            <a href="https://chatgpt.com/settings/usage" target="_blank" rel="noreferrer" className="text-sm underline">
              {t('chat.manageUsage')}
            </a>
          )}
        </div>
      )}
      {status?.revocations?.map(record => (
        <p role="status" key={record.operation_id ?? JSON.stringify([record.owner_kind, record.label])}>
          {record.state === 'pending' ? t('chat.revokingAccount', { account: record.label ?? t('chat.unverifiedAccount') }) : record.label
            ? t('chat.checkRemoteAccountAuthorization', { account: record.label })
            : t('chat.unverifiedRevocation')}
        </p>
      ))}
      {feedback && <p role="status" className="break-words text-sm text-secondary-text">{feedback}</p>}
    </section>
  );
}
