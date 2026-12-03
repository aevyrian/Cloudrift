import { useState } from 'react';
import type { FeatureContext } from '../contracts.ts';
import { Dialog } from '../../ui/index.ts';
import { dateLabel, useAction, usePoll } from '../settings/shared.ts';
import { bindingHandoff } from './model.ts';
import type { Accounts, Channel } from './model.ts';

export function CommentChannel({ context }: { context: FeatureContext }) {
  const api = context.apiClient;
  const [value, setValue] = useState<Channel>();
  const [draft, setDraft] = useState<Channel>();
  const action = useAction();
  const poll = usePoll(true, 0, async signal => {
    const result = await api.request<{ channel: Channel }>('/api/comment-channel', { signal });
    if (!signal.aborted) setValue(result.channel);
  }, [api]);
  return <div className="pc-stack pc-tight">
    <div className="pc-tools">
      <select className="select" aria-label="评论抓取方式" value={draft ?? value ?? ''} onChange={e => setDraft(e.target.value as Channel)} disabled={!value || action.busy}>
        <option value="" disabled>正在读取设置</option><option value="browser">浏览器助手</option><option value="core">软件自带</option>
      </select>
      <button type="button" className="btn" disabled={!draft || draft === value || action.busy} onClick={() => void action.run(async signal => {
        const result = await api.request<{ channel: Channel }>('/api/comment-channel', { method: 'PUT', body: { channel: draft }, signal });
        if (!signal.aborted) { setValue(result.channel); setDraft(undefined); context.showToast({ message: '评论抓取方式已保存。' }); }
      })}>保存抓取方式</button>
    </div>
    <p className="muted">默认只用小号。每次使用大号仍需单独确认。</p>
    {(action.error || poll.error) && <p className="pc-error" role="alert">{action.error || poll.error}</p>}
  </div>;
}

interface Bind { nonce: string; expires_at: number }
export function CommentAccounts({ context }: { context: FeatureContext }) {
  const api = context.apiClient;
  const [accounts, setAccounts] = useState<Accounts>();
  const [cookie, setCookie] = useState('');
  const [bind, setBind] = useState<Bind>();
  const [bound, setBound] = useState(false);
  const [unpause, setUnpause] = useState(false);
  const [ack, setAck] = useState(false);
  const [revision, refresh] = useState(0);
  const action = useAction();
  const poll = usePoll(true, 0, async signal => {
    const result = await api.request<Accounts>('/api/comment-accounts', { signal });
    if (!signal.aborted) setAccounts(result);
  }, [api, revision]);
  const handoff = usePoll(Boolean(bind && !bound), 2500, async signal => {
    const result = await api.request<{ status: string }>('/api/comment-accounts/bind/' + encodeURIComponent(bind!.nonce), { signal });
    if (!signal.aborted && result.status === 'bound') {
      setBound(true); refresh(n => n + 1);
    }
  }, [api, bind]);
  const resumeReady = accounts?.primary.bound && accounts.secondary.bound && accounts.paused;
  function pause(resume: boolean) {
    void action.run(async signal => {
      await api.request('/api/comment-accounts/' + (resume ? 'resume' : 'pause'), {
        method: 'POST', signal, body: resume ? { acknowledge: true } : {},
      });
      if (!signal.aborted) {
        setUnpause(false); refresh(n => n + 1);
        context.showToast({ message: resume ? '已解除暂停，不会自动开始采集。' : '评论采集已暂停。' });
      }
    });
  }
  const link = bind && !bound && !handoff.error && bind.expires_at * 1000 > Date.now() ? bindingHandoff(bind.nonce) : undefined;
  return <div className="pc-stack">
    <p>大号 · {accounts?.primary.bound ? '已使用下载账号' : accounts?.primary.reason || '状态待核验'}<br />
      小号 · {accounts ? accounts.secondary.bound ? '已绑定' : '未绑定' : '状态待核验'}<br />
      状态 · {accounts ? accounts.paused ? '已暂停' : '未暂停' : '正在读取'}</p>
    {accounts?.reason && <p className="pc-error">{accounts.reason}</p>}
    <div className="pc-tools">
      <button className="btn" type="button" onClick={() => refresh(n => n + 1)}>刷新账号状态</button>
      <button className="btn" type="button" disabled={!accounts?.can_bind_secondary || action.busy} onClick={() => void action.run(async signal => {
        const result = await api.request<Bind>('/api/comment-accounts/bind', { method: 'POST', body: { role: 'secondary' }, signal });
        if (!bindingHandoff(result.nonce)) throw new Error('小号交接地址无效。');
        if (!signal.aborted) { setBound(false); setBind(result); }
      })}>通过浏览器绑定小号</button>
      <button className="btn" type="button" disabled={!accounts || accounts.paused || action.busy} onClick={() => pause(false)}>暂停评论</button>
      <button className="btn" type="button" disabled={!resumeReady || action.busy} onClick={() => {
        action.clear(); setAck(false); setUnpause(true);
      }}>手动解除风控暂停</button>
    </div>
    <details><summary>用小号 Cookie 绑定</summary>
      <form className="pc-tools pc-inset" onSubmit={e => {
        e.preventDefault();
        const entered = cookie.trim(); setCookie('');
        if (!entered || !accounts?.can_bind_secondary) return;
        void action.run(async signal => {
          const result = await api.request<Accounts>('/api/comment-accounts/secondary-cookie', { method: 'POST', body: { cookie: entered }, signal });
          if (!result.secondary.bound) throw new Error('未确认小号绑定，请刷新账号状态。');
          if (!signal.aborted) {
            setAccounts(result);
            context.showToast({ message: '小号已绑定，请核验后手动解除暂停。', tone: 'success' });
          }
        });
      }}>
        <input className="field pc-flex" aria-label="小号 Cookie" placeholder="只在识别时使用" type="password" autoComplete="off" maxLength={30000}
          value={cookie} onChange={e => setCookie(e.target.value)} />
        <button className="btn" disabled={!accounts?.can_bind_secondary || !cookie.trim() || action.busy}>识别并绑定</button>
      </form>
    </details>
    {(poll.error || (action.error && !unpause)) && <p className="pc-error" role="alert">{poll.error || action.error}</p>}
    {bind && <Dialog title="评论小号绑定交接" onClose={() => setBind(undefined)}>
      <div className="pc-stack">
        {bound ? <p role="status">小号已绑定，核验后可手动解除暂停。</p> : <p>请使用安装了 Sender 的浏览器，以小号登录抖音后完成绑定。交接有效至 {dateLabel(bind.expires_at)}。</p>}
        {link && <a className="btn primary pc-fit" href={link} target="_blank" rel="noopener noreferrer">打开抖音助手页</a>}
        {handoff.error && <p className="pc-error" role="alert">{handoff.error}</p>}
      </div>
    </Dialog>}
    {unpause && <Dialog title="手动解除评论暂停" onClose={() => { if (!action.busy) setUnpause(false); }}>
      <div className="pc-stack">
        <p>请先在抖音处理验证并确认当前账号可用。解除暂停不会自动开始采集。</p>
        <label className="pc-control"><input type="checkbox" checked={ack} onChange={e => setAck(e.target.checked)} />已处理验证并核对大小号</label>
        {action.error && <p className="pc-error" role="alert">{action.error}</p>}
        <button className="btn primary pc-fit" type="button" disabled={!ack || action.busy} onClick={() => pause(true)}>确认解除暂停</button>
      </div>
    </Dialog>}
  </div>;
}
