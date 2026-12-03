import { useState } from 'react';
import type { FeatureContext } from '../contracts.ts';
import { Dialog, Progress } from '../../ui/index.ts';
import { useAction, usePoll } from '../settings/shared.ts';
import { PrimaryConfirmation } from './CommentsDrawer.tsx';
import { accountsReady, browserHandoff } from './model.ts';
import type { Accounts, Batch, BrowserJob, Channel } from './model.ts';

const labels: Record<Batch['status'], string> = {
  running: '正在补全', waiting_browser: '等待浏览器助手', paused: '已暂停', stopped: '已停止', completed: '本次补全完成',
};
const running = (batch?: Batch | null) => batch?.status === 'running' || batch?.status === 'waiting_browser';
type Author = { id: string; name: string };
interface Targets { matched: number; skipped: number; duplicates: number; identity_limited: boolean }
interface Result { batch: Batch | null }
type Request = { op: 'start'; channel: Channel } | { op: 'resume'; batch: Batch };

export function CommentBatch({ context, author, active = true }: { context: FeatureContext; author?: Author; active?: boolean }) {
  const api = context.apiClient;
  const [batch, setBatch] = useState<Batch | null>();
  const [browser, setBrowser] = useState<string>();
  const [targets, setTargets] = useState<Targets>();
  const [choice, setChoice] = useState<Channel>('browser');
  const [request, setRequest] = useState<Request>();
  const [confirmStop, setConfirmStop] = useState(false);
  const [revision, refresh] = useState(0);
  const action = useAction();
  const poll = usePoll(active, 5000, async signal => {
    const result = await api.request<Result>('/api/comment-batches/current', { signal });
    if (signal.aborted) return;
    setBatch(result.batch);
    if (result.batch?.channel !== 'browser' || !running(result.batch)) { setBrowser(undefined); return; }
    const data = await api.request<Result & { work?: Omit<BrowserJob, 'expires_at'> | null }>('/api/comment-batches/' + encodeURIComponent(result.batch.id) + '/browser', { signal });
    if (signal.aborted) return;
    const url = data.batch?.id === result.batch.id && data.work && !data.work.claimed
      ? browserHandoff(data.work.work_id, data.work.token, result.batch.id) : undefined;
    setBrowser(url);
  }, [api, revision]);
  const authorId = author?.id;
  const targetPoll = usePoll(active && Boolean(authorId), 0, async signal => {
    const result = await api.request<Targets>('/api/authors/' + encodeURIComponent(authorId!) + '/comment-targets', { signal });
    if (!signal.aborted) setTargets(result);
  }, [api, authorId]);


  function submit(req: Request, confirmed = false) {
    const primary = (req.op === 'start' ? req.channel : req.batch.channel) === 'core';
    if (primary && !confirmed) return;
    void action.run(async signal => {
      const accounts = await api.request<Accounts>('/api/comment-accounts', { signal });
      if (!accountsReady(accounts)) throw new Error(accounts.reason || '请先绑定大号和小号，并解除评论暂停。');
      const result = req.op === 'start'
        ? await api.request<Result>('/api/authors/' + encodeURIComponent(authorId!) + '/comment-batches', {
          method: 'POST', signal, body: { channel: req.channel, allow_primary: primary, request_id: randomId() },
        })
        : await api.request<Result>('/api/comment-batches/' + encodeURIComponent(req.batch.id) + '/resume', {
          method: 'POST', signal, body: { allow_primary: primary },
        });
      if (!signal.aborted) {
        setBatch(result.batch); setRequest(undefined); setChoice('browser'); refresh(n => n + 1);
      }
    });
  }
  function choose(req: Request) {
    action.clear(); setChoice('browser');
    if ((req.op === 'start' ? req.channel : req.batch.channel) === 'core') setRequest(req);
    else submit(req);
  }
  function control(op: 'pause' | 'stop') {
    if (!batch) return;
    void action.run(async signal => {
      const result = await api.request<Result>('/api/comment-batches/' + encodeURIComponent(batch.id) + '/' + op, { method: 'POST', signal });
      if (!signal.aborted) {
        setBatch(result.batch); setBrowser(undefined); setConfirmStop(false); refresh(n => n + 1);
      }
    });
  }
  return <section className={author ? 'pc-stack' : 'pc-panel pc-stack'} aria-label="离线评论批次">
    {!author && <h2>离线评论批次</h2>}
    <p className="muted">关闭本站不会停止服务端批次。浏览器通道需要保持抖音助手页，遇到验证请停下处理。</p>
    {poll.error && <p className="pc-error" role="alert">进度暂时无法读取 · {poll.error}</p>}
    {batch ? <div className="pc-stack pc-tight">
      <strong>{batch.author_name || '订阅博主'} · {labels[batch.status]}</strong>
      <p>{batch.channel === 'core' ? '软件自带 · 服务器后台' : '浏览器 · 小号'} · 已处理 {batch.completed} / {batch.total} 个作品</p>
      <Progress label="离线评论批次进度" value={batch.completed} max={batch.total || 1} />
      <p className="muted">新增 {batch.added} 条评论 · 跳过 {batch.skipped} · 重复 {batch.duplicates}
        {batch.identity_limited ? ' · 部分作品的博主身份未能确认' : ''}</p>
      {batch.reason && <p className="pc-wrap">{batch.reason}</p>}
      <div className="pc-tools">
        {running(batch) && <button className="btn" type="button" disabled={action.busy} onClick={() => control('pause')}>暂停批次</button>}
        {batch.status === 'paused' && <button className="btn" type="button" disabled={action.busy} onClick={() => choose({ op: 'resume', batch })}>继续批次</button>}
        {(running(batch) || batch.status === 'paused') && <button className="btn pc-danger" type="button" disabled={action.busy} onClick={() => {
          action.clear(); setConfirmStop(true);
        }}>停止批次</button>}
        {browser && !poll.error && <a className="btn primary" target="_blank" rel="noopener noreferrer" href={browser}>打开抖音继续补全</a>}
      </div>
    </div> : !poll.error && <p className="muted">{batch === null ? '暂无离线评论批次。' : '正在读取批次状态…'}</p>}
    {author && <div className="pc-stack">
      <h3>{author.name || '此博主'}的已收录作品</h3>
      {targets && <p>可处理 {targets.matched} 条 · 无法核验 {targets.skipped} 条 · 重复 {targets.duplicates} 条
        {targets.identity_limited ? ' · 仅纳入身份匹配的作品' : ''}</p>}
      {targetPoll.error && <p className="pc-error" role="alert">{targetPoll.error}</p>}
      <div className="pc-tools">
        <label className="pc-control">本次通道 <select className="select" value={choice} onChange={e => setChoice(e.target.value as Channel)}>
          <option value="browser">小号 · 浏览器助手（默认）</option><option value="core">大号 · 软件自带</option>
        </select></label>
        <button className="btn primary" type="button" disabled={!targets?.matched || action.busy || batch === undefined || running(batch) || batch?.status === 'paused'}
          onClick={() => choose({ op: 'start', channel: choice })}>开始补全</button>
      </div>
    </div>}
    {action.error && !request && !confirmStop && <p className="pc-error" role="alert">{action.error}</p>}
    {request && <PrimaryConfirmation title={request.op === 'start' ? '开始批次 · 本次使用大号' : '继续批次 · 本次使用大号'}
      busy={action.busy} error={action.error} onClose={() => { setRequest(undefined); action.clear(); }}
      onConfirm={() => submit(request, true)}><p>服务器将使用下载账号处理本批作品。此确认只用于本次开始或继续。</p></PrimaryConfirmation>}
    {confirmStop && <Dialog title="停止当前评论批次" onClose={() => { if (!action.busy) setConfirmStop(false); }}>
      <div className="pc-stack"><p>未完成的作品不会继续采集，已保存的评论保留。</p>
        {action.error && <p className="pc-error" role="alert">{action.error}</p>}
        <button type="button" className="btn primary pc-fit" disabled={action.busy} onClick={() => control('stop')}>确认停止批次</button></div>
    </Dialog>}
  </section>;
}
function randomId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
}
