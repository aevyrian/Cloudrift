import { useEffect, useRef, useState } from 'react';
import type { FeatureContext } from '../contracts.ts';
import { ADMIN_KEY_RULES, validateNewKey } from '../../core/session/session.ts';
import { Dialog } from '../../ui/index.ts';
import { readIssue } from './model.ts';
import { dateLabel, useAction, usePoll } from './shared.ts';

export function AdminKey({ context }: { context: FeatureContext }) {
  const [open, setOpen] = useState(false);
  const [key, setKey] = useState('');
  const [repeat, setRepeat] = useState('');
  const [checking, setChecking] = useState(false);
  const action = useAction();
  function close() { setKey(''); setRepeat(''); setChecking(false); action.clear(); setOpen(false); }
  const validation = checking ? validateNewKey(key, repeat) : undefined;
  return <>
    <button type="button" className="btn" onClick={() => setOpen(true)}>更换管理员密钥</button>
    {open && <Dialog title="更换管理员密钥" onClose={() => { if (!action.busy) close(); }}>
      <form className="pc-stack" onSubmit={e => {
        e.preventDefault(); setChecking(true);
        if (validateNewKey(key, repeat)) return;
        void action.run(async () => { await context.sessionActions.rotateKey(key); close(); });
      }}>
        <p>{ADMIN_KEY_RULES}成功后本站会用新密钥重新验证会话，旧密钥失效。其他设备及仍使用旧密钥的 Sender 需要重新连接。</p>
        <label className="pc-stack pc-tight">新管理员密钥 <input className="field" type="password" autoComplete="new-password" required maxLength={20} value={key}
          onChange={e => setKey(e.target.value)} disabled={action.busy} /></label>
        <label className="pc-stack pc-tight">再次输入 <input className="field" type="password" autoComplete="new-password" required maxLength={20} value={repeat}
          onChange={e => setRepeat(e.target.value)} disabled={action.busy} /></label>
        {(action.error || validation) && <p className="pc-error" role="alert">{action.error || validation}</p>}
        <button className="btn primary pc-fit" disabled={action.busy}>确认更换</button>
      </form>
    </Dialog>}
  </>;
}

interface SenderToken { id: string; display_prefix: string; name: string; scope: string; last_used_at: number | null; revoked_at: number | null }
interface TokenPage { items: SenderToken[]; next_offset: number | null }
const path = '/api/auth/scoped-tokens';
export function SenderTokens({ context }: { context: FeatureContext }) {
  const api = context.apiClient;
  const [list, setList] = useState<SenderToken[]>([]);
  const [next, setNext] = useState<number | null>(null);
  const [revision, refresh] = useState(0);
  const [name, setName] = useState('');
  const [reveal, setReveal] = useState<string>();
  const [copyFailed, setCopyFailed] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [confirm, setConfirm] = useState<{ item: SenderToken; op: 'rotate' | 'revoke' }>();
  const input = useRef<HTMLInputElement>(null);
  const action = useAction();
  const pageAction = useAction();
  const poll = usePoll(true, 0, signal => load(0, signal), [api, revision]);
  async function load(offset: number, signal: AbortSignal) {
    const data = await api.request<TokenPage>(path + '?limit=50&offset=' + offset, { signal });
    if (signal.aborted) return;
    const meta = data.items.filter(item => item.scope === 'sender').map(({ id, display_prefix, name, scope, last_used_at, revoked_at }) =>
      ({ id, display_prefix, name, scope, last_used_at, revoked_at }));
    setList(previous => offset ? [...new Map([...previous, ...meta].map(item => [item.id, item])).values()] : meta);
    setNext(data.next_offset); setLoaded(true);
  }
  function issue(id?: string) {
    setReveal(undefined); setCopyFailed(false);
    void action.run(async signal => {
      const result = await api.request<{ token?: unknown }>(id ? path + '/' + encodeURIComponent(id) + '/rotate' : path, {
        method: 'POST', signal, ...(id ? {} : { body: { name: name.trim(), scope: 'sender' } }),
      });
      if (signal.aborted) return;
      setReveal(readIssue(result)); setName(''); setConfirm(undefined); refresh(n => n + 1);
    });
  }
  function revoke(id: string) {
    setReveal(undefined);
    void action.run(async signal => {
      await api.request(path + '/' + encodeURIComponent(id), { method: 'DELETE', signal });
      if (!signal.aborted) { setConfirm(undefined); refresh(n => n + 1); context.showToast({ message: '已撤销 Sender 令牌。' }); }
    });
  }
  const clear = () => { setReveal(undefined); setCopyFailed(false); };
  useEffect(() => {
    if (!reveal) return;
    const timer = setTimeout(clear, 120000);
    return () => clearTimeout(timer);
  }, [reveal]);
  async function copy() {
    if (!reveal) return;
    try {
      if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(reveal);
      else {
        input.current?.select();
        if (!document.execCommand('copy')) throw new Error('clipboard unavailable');
      }
      clear(); context.showToast({ message: '令牌已复制，明文已关闭。', tone: 'success' });
    } catch {
      input.current?.select(); setCopyFailed(true);
    }
  }

  return <div className="pc-stack">
    <form className="pc-tools" onSubmit={e => { e.preventDefault(); if (name.trim()) issue(); }}>
      <input className="field pc-flex" value={name} onChange={e => setName(e.target.value)} maxLength={64}
        required aria-label="Sender 令牌名称" placeholder="例如：桌面浏览器" />
      <button className="btn primary" disabled={action.busy || !name.trim()}>签发 Sender 令牌</button>
    </form>
    {!loaded && !poll.error && <p role="status">正在读取令牌元数据…</p>}
    {loaded && !list.length && <p className="muted">还没有独立 Sender 令牌。</p>}
    <ul className="pc-clean-list">{list.map(item => <li key={item.id} className="pc-record pc-tools">
      <div className="pc-flex"><strong className="pc-wrap">{item.name}</strong><p className="small muted">
        {item.display_prefix} · 最近使用 {dateLabel(item.last_used_at)}{item.revoked_at ? ' · 已撤销' : ''}</p></div>
      {!item.revoked_at && <>
        <button className="btn" type="button" disabled={action.busy} onClick={() => { action.clear(); setConfirm({ item, op: 'rotate' }); }}>轮换</button>
        <button className="btn pc-danger" type="button" disabled={action.busy} onClick={() => { action.clear(); setConfirm({ item, op: 'revoke' }); }}>撤销</button>
      </>}
    </li>)}</ul>
    {next !== null && <button className="btn pc-fit" type="button" disabled={pageAction.busy} onClick={() => void pageAction.run(signal => load(next, signal))}>加载更多令牌</button>}
    {(poll.error || pageAction.error || (action.error && !confirm)) &&
      <p className="pc-error" role="alert">{poll.error || pageAction.error || action.error}</p>}
    {confirm && <Dialog title={confirm.op === 'rotate' ? '轮换 Sender 令牌' : '撤销 Sender 令牌'} onClose={() => { if (!action.busy) setConfirm(undefined); }}>
      <div className="pc-stack">
        <p>{confirm.item.name} · {confirm.item.display_prefix}</p>
        <p>旧令牌会失效。{confirm.op === 'rotate' ? '请立刻将新令牌更新到关联的 Sender。' : '关联的 Sender 将无法使用此令牌连接。'}</p>
        {action.error && <p className="pc-error" role="alert">{action.error}</p>}
        <button className="btn primary pc-fit" type="button" disabled={action.busy} onClick={() =>
          confirm.op === 'rotate' ? issue(confirm.item.id) : revoke(confirm.item.id)}>确认{confirm.op === 'rotate' ? '轮换' : '撤销'}</button>
      </div>
    </Dialog>}
    {reveal && <Dialog title="只展示一次的 Sender 令牌" onClose={clear}>
      <div className="pc-stack">
        <p>请立即复制并填到 Sender。成功复制、关闭或两分钟后，本站将不再显示明文。</p>
        <input className="field" ref={input} readOnly autoComplete="off" value={reveal} aria-label="本次 Sender 令牌明文" />
        {copyFailed && <p role="alert" className="pc-error">自动复制未成功，可手动复制当前选中的内容。</p>}
        <button className="btn primary pc-fit" type="button" onClick={() => void copy()}>复制并关闭</button>
      </div>
    </Dialog>}
  </div>;
}
