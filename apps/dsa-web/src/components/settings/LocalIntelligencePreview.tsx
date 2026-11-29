import { useState } from 'react';
import apiClient from '../../api';
import { useUiLanguage } from '../../contexts/UiLanguageContext';
import { Button, Input } from '../common';

type Evidence = {
  file: string; section: string; text: string; urls: string[];
  document_date: string; published_date: string | null;
  evidence_type: string; author_commentary: string;
};
type Preview = { enabled: boolean; scanned_files: number; items: Evidence[]; excluded: { file: string; reason: string }[] };

/** Preview the saved backend directory; never send a client filesystem path. */
export function LocalIntelligencePreview() {
  const { language } = useUiLanguage();
  const zh = language === 'zh';
  const [code, setCode] = useState('');
  const [name, setName] = useState('');
  const [result, setResult] = useState<Preview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  async function preview() {
    setBusy(true); setError(false); setResult(null);
    try {
      const response = await apiClient.get<Preview>('/api/v1/intelligence/local-import', {
        params: { code: code.trim(), stock_name: name.trim() },
      });
      if (!Array.isArray(response.data.items) || !Array.isArray(response.data.excluded)) {
        throw new Error('Invalid local import response');
      }
      setResult(response.data);
    } catch {
      setError(true);
    } finally {
      setBusy(false);
    }
  }
  return <div className="mt-3 space-y-2 text-xs">
    <p className="text-muted-text">{zh ? '先保存目录，再预览补充材料；预览不会调用模型或修改文件。' : 'Save the directory first, then preview evidence. No model calls or file changes.'}</p>
    <div className="flex flex-wrap gap-2">
      <Input aria-label={zh ? '预览股票代码' : 'Preview symbol'} placeholder={zh ? '股票代码' : 'Symbol'} value={code} onChange={e => setCode(e.target.value)} />
      <Input aria-label={zh ? '预览公司名称' : 'Preview company name'} placeholder={zh ? '公司名称（可选）' : 'Company name (optional)'} value={name} onChange={e => setName(e.target.value)} />
      <Button type="button" disabled={busy || !code.trim()} onClick={() => void preview()}>{busy ? (zh ? '读取中…' : 'Reading…') : (zh ? '预览导入' : 'Preview import')}</Button>
    </div>
    {error && <p role="alert">{zh ? '读取失败，请检查目录设置和服务状态。' : 'Preview failed. Check the directory and server status.'}</p>}
    {result && <div className="space-y-2">
      <p role="status">{!result.enabled ? (zh ? '尚未配置目录。' : 'Directory is disabled.') : (zh ? `已读取 ${result.scanned_files} 个文件，选入 ${result.items.length} 条补充材料。` : `Read ${result.scanned_files} files; selected ${result.items.length} evidence items.`)}</p>
      <p className="text-warning">{zh ? '选入不代表事实已核实，也不保证最终报告引用。' : 'Selection does not mean verified or necessarily cited in the final report.'}</p>
      {result.items.map((item, index) => <details key={`${item.file}-${index}`} className="rounded border border-white/10 p-2">
        <summary>{item.file} · {item.section}</summary>
        <p>{zh ? '报告日期' : 'Report date'}: {item.document_date} · {zh ? '引用消息日期' : 'Attributed date'}: {item.published_date ?? (zh ? '未知，不能视为最新新闻' : 'Unknown; freshness unverified')}</p>
        <p>{item.evidence_type === 'author_opinion' ? (zh ? '作者观点' : 'Author opinion') : (zh ? '待核验的二手材料' : 'Unverified secondary report')}</p>
        <p className="whitespace-pre-wrap">{item.text}</p>
        {item.author_commentary && <p className="whitespace-pre-wrap">{zh ? '作者点评：' : 'Author commentary: '}{item.author_commentary}</p>}
        {item.urls.map(url => <p key={url}><a href={url} target="_blank" rel="noreferrer">{url}</a></p>)}
      </details>)}
      {result.excluded.length > 0 && <details><summary>{zh ? '排除和截断原因' : 'Exclusions and limits'}</summary><ul>{result.excluded.map((item, i) => <li key={i}>{item.file || '—'}: {item.reason}</li>)}</ul></details>}
    </div>}
  </div>;
}
