import { useState } from 'react';
import type { FeatureContext } from '../contracts.ts';
import { Dialog } from '../../ui/index.ts';
import { downloadPatch } from './model.ts';
import type { DownloadDraft, DownloadState } from './model.ts';
import { useAction, usePoll } from './shared.ts';

interface Sync { id: string; status: 'waiting' | 'validating' | 'waiting_apply' | 'applying' | 'success' | 'failed'; message: string; expires_in: number }
export function CookieSync({ context, updated, marked }: { context: FeatureContext; updated(): void; marked: boolean }) {
  const api = context.apiClient;
  const [open, setOpen] = useState(false);
  const [sync, setSync] = useState<Sync>();
  const action = useAction();
  const active = sync && !['success', 'failed'].includes(sync.status);
  const poll = usePoll(Boolean(open && active), 2000, async signal => {
    const result = await api.request<Sync>('/api/cookie-sync/' + encodeURIComponent(sync!.id), { signal });
    if (!signal.aborted) { setSync(result); if (result.status === 'success') updated(); }
  }, [api, sync?.id]);
  function start() {
    setOpen(true);
    void action.run(async signal => {
      const result = await api.request<Sync>('/api/cookie-sync', { method: 'POST', signal });
      if (!/^[A-Za-z0-9_-]{43}$/.test(result.id)) throw new Error('Cookie 交接标识无效。');
      if (!signal.aborted) setSync(result);
    });
  }
  return <>
    <button className="btn pc-cookie-trigger" id="pc-setting-cookie_sync" tabIndex={0} data-setting-match={marked || undefined}
      type="button" disabled={action.busy} onClick={() => { setSync(undefined); start(); }}>Cookie 同步</button>
    {open && <Dialog title="从浏览器同步下载 Cookie" onClose={() => { if (!action.busy) { setOpen(false); setSync(undefined); action.clear(); } }}>
      <div className="pc-stack">
        <p>用安装了 Sender 且已授权本站的浏览器打开抖音，选择当前用于下载的账号。本站不会显示 Cookie 原文。</p>
        {sync && <p role="status">{sync.message}{sync.status === 'waiting' ? ' · 剩余 ' + sync.expires_in + ' 秒' : ''}</p>}
        {sync?.status === 'waiting' && sync.expires_in > 0 && !poll.error && <a className="btn primary pc-fit"
          href={'https://www.douyin.com/jingxuan#library-cookie-sync=' + sync.id} target="_blank" rel="noopener noreferrer">打开抖音同步</a>}
        {(action.error || poll.error) && <p role="alert" className="pc-error">{action.error || poll.error}</p>}
        {!sync && action.busy && <p role="status">正在创建一次性交接…</p>}
        {(sync?.status === 'failed' || action.error) && <button className="btn pc-fit" type="button" disabled={action.busy} onClick={() => { setSync(undefined); start(); }}>重新创建交接</button>}
        {sync?.status === 'success' && <button className="btn pc-fit" type="button" onClick={() => { setOpen(false); setSync(undefined); }}>完成</button>}
      </div>
    </Dialog>}
  </>;
}
export interface DownloadPanel {
  current?: DownloadState; draft: DownloadDraft; error: string; busy: boolean; changed: boolean;
  set<K extends keyof DownloadDraft>(key: K, val: DownloadDraft[K]): void;
  load(): void; save(clear?: boolean): void;
}
export function useDownload(context: FeatureContext, active: boolean) : DownloadPanel {
  const api = context.apiClient;
  const [current, setCurrent] = useState<DownloadState>();
  const [draft, setDraft] = useState<DownloadDraft>({});
  const [revision, refresh] = useState(0);
  const action = useAction();
  const poll = usePoll(active, current?.cookie_account_loading ? 4000 : 0, async signal => {
    const result = await api.request<DownloadState>('/api/settings', { signal });
    if (!signal.aborted) setCurrent(result);
  }, [api, revision]);
  function set<K extends keyof DownloadDraft>(key: K, val: DownloadDraft[K]) {
    setDraft(prev => {
      const next = { ...prev };
      if (key === 'cookie' ? !val : val === current?.[key as keyof DownloadState]) delete next[key];
      else next[key] = val;
      return next;
    });
  }
  function save(clear = false) {
    void action.run(async signal => {
      const body = clear ? { cookie: '' } : downloadPatch(draft);
      if (!Object.keys(body).length) return;
      const result = await api.request<DownloadState>('/api/settings', { method: 'PUT', body, signal });
      if (signal.aborted) return;
      setCurrent(result);
      setDraft(previous => clear ? { ...previous, cookie: undefined } : {});
      context.showToast({ message: clear ? '下载 Cookie 已清除。' : '下载设置已保存。', tone: 'success' });
      refresh(n => n + 1);
    });
  }
  return { current, draft, error: action.error || poll.error, busy: action.busy,
    changed: Object.entries(draft).some(([key, value]) => key === 'cookie' ? Boolean(String(value ?? '').trim()) : value !== undefined),
    set, load: () => refresh(n => n + 1), save };
}
export function DownloadControl({ id, panel }: { id: string; panel: DownloadPanel }) {
  const [clear, setClear] = useState(false);
  const { current, draft, busy, set, save } = panel;
  if (id === 'cookie_sync') return <p className="muted">助手验证通过后才会更新下载账号。</p>;
  if (id === 'cookie') return <div className="pc-stack pc-tight">
    <p>{!current ? '正在读取配置状态…' : !current.cookie_configured ? '未配置' : current.cookie_effective ? '已生效' : '已配置，下载核心未就绪'}
      {(current?.cookie_account?.nickname || current?.cookie_account?.unique_id) ? ' · ' + [current.cookie_account.nickname, current.cookie_account.unique_id].filter(Boolean).join(' / ') : ''}
      {current?.cookie_account_loading ? ' · 正在核验账号' : current?.cookie_account_status === 'unavailable' ? ' · 账号身份暂无' : ''}</p>
    <div className="pc-tools">
      <input className="field pc-flex" aria-label="下载 Cookie" placeholder="粘贴新 Cookie，留空保留" autoComplete="off" type="password" maxLength={30000}
        value={draft.cookie ?? ''} onChange={e => set('cookie', e.target.value)} disabled={!current || busy} />
      <button className="btn pc-danger" type="button" disabled={!current?.cookie_configured || busy} onClick={() => setClear(true)}>清除 Cookie</button>
    </div>
    {clear && <Dialog title="清除下载 Cookie" onClose={() => setClear(false)}>
      <div className="pc-stack"><p>将清除服务器保存的下载 Cookie，可能影响下载和评论账号。不会删除已保存媒体。</p>
        <button className="btn primary pc-fit" type="button" onClick={() => { setClear(false); save(true); }}>确认清除 Cookie</button></div>
    </Dialog>}
  </div>;
  if (id === 'quality_policy') return <select className="select" aria-label="下载画质" value={draft.quality_policy ?? current?.quality_policy ?? ''}
    disabled={!current || busy} onChange={e => set('quality_policy', e.target.value as DownloadDraft['quality_policy'])}>
    <option value="" disabled>等待读取</option><option value="upstream">自动选择画质</option><option value="confirm">每次下载前确认</option>
  </select>;
  if (id === 'download_concurrency' || id === 'request_delay_seconds') {
    const concurrency = id === 'download_concurrency';
    const value = draft[id] ?? current?.[id];
    return <label className="pc-control">
      <input type="range" min={concurrency ? 1 : 1.5} max={concurrency ? 4 : 33.3} step={concurrency ? 1 : 0.1}
        aria-label={concurrency ? '同时下载的文件数' : '请求间隔'} disabled={!current || busy}
        value={value ?? (concurrency ? 4 : 6)} onChange={e => set(id, e.target.valueAsNumber)} />
      <output>{value ?? '—'} {concurrency ? '个文件' : '秒'}</output>
    </label>;
  }
  return <p className="muted">超过 300 件时，一次最多下载 2 个文件。超过 1000 件可能延后。失败后次日会在随机时间重试一次。平台限制不能关闭。</p>;
}
