import { useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { ApiError, section, useMediaUrl } from '../contracts.ts';
import type { ApiClient, CommentsSlotProps, FeatureContext, SignedMedia } from '../contracts.ts';
import { Dialog, EmptyState } from '../../ui/index.ts';
import { dateLabel, downloadBlob, errorText, useAction, usePoll } from '../settings/shared.ts';
import { useDevicePreferences } from '../settings/preferences.ts';
import { accountsReady, browserHandoff, commentActive, commentRequest, commentsPath, commentStatus } from './model.ts';
import type { Accounts, Attachment, BrowserJob, Channel, Comment, CommentAction, CommentPage, StatusResponse } from './model.ts';

type RouteChoice = 'small' | 'large-browser' | 'large-core';
type Command = { action: CommentAction; route: RouteChoice; label: string };
type Handoff = { url: string; expiresAt: number; generation: number };
const handoffs = new WeakMap<ApiClient, Map<string, Handoff>>();

export function PrimaryConfirmation({ title, children, busy, error, onClose, onConfirm }: {
  title: string; children: ReactNode; busy: boolean; error?: string; onClose(): void; onConfirm(): void;
}) {
  const [confirmed, setConfirmed] = useState(false);
  return <Dialog title={title} onClose={() => { if (!busy) onClose(); }}>
    <div className="pc-stack">
      {children}
      <label className="pc-control"><input type="checkbox" checked={confirmed} disabled={busy} onChange={e => setConfirmed(e.target.checked)} />我确认仅本次使用大号</label>
      {error && <p className="pc-error" role="alert">{error}</p>}
      <button className="btn primary pc-fit" type="button" disabled={!confirmed || busy} onClick={() => { setConfirmed(false); onConfirm(); }}>确认使用大号</button>
    </div>
  </Dialog>;
}

export function CommentsDrawer(props: CommentsSlotProps) {
  return <CommentContent key={props.workId} {...props} />;
}
function CommentContent({ context, workId }: CommentsSlotProps) {
  const api = context.apiClient;
  const [status, setStatus] = useState<StatusResponse>();
  const [accounts, setAccounts] = useState<Accounts>();
  const [siteChannel, setSiteChannel] = useState<Channel>();
  const mutation = useRef(0);
  const { comment_images: showImages } = useDevicePreferences();
  const [choice, setChoice] = useState<RouteChoice>('small');
  const [primary, setPrimary] = useState<Command>();
  const [handoff, setHandoff] = useState<Handoff | undefined>(() => {
    const saved = handoffs.get(api)?.get(workId);
    return saved?.generation === context.authGeneration && saved.expiresAt * 1000 > Date.now() ? saved : undefined;
  });
  const [revision, reset] = useState(0);
  const [items, setItems] = useState<Comment[]>([]);
  const [unavailable, setUnavailable] = useState('');
  const [offset, setOffset] = useState<number | null>(0);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [readError, setReadError] = useState('');
  const [accountsError, setAccountsError] = useState('');
  const [exportHint, setExportHint] = useState('');
  const [retryExportAt, setRetryExportAt] = useState(0);
  const lastOperation = useRef<StatusResponse['status']['operation'] | undefined>(undefined);
  const pagination = useRef<AbortController | null>(null);
  const action = useAction();
  const exporter = useAction();
  const path = '/api/works/' + encodeURIComponent(workId) + '/comments';
  const poll = usePoll(true, 5000, async signal => {
    try {
      const stamp = mutation.current;
      const response = await api.request<StatusResponse>(path + '/status', { signal });
      if (signal.aborted || stamp !== mutation.current) return;
      setUnavailable('');
      if (commentActive(lastOperation.current) && !commentActive(response.status.operation)) reset(n => n + 1);
      lastOperation.current = response.status.operation;
      if (response.status.operation !== 'browser') {
        handoffs.get(api)?.delete(workId);
        setHandoff(undefined);
      }
      setStatus(response);
    } catch (e) {
      if (!signal.aborted && e instanceof ApiError && e.status === 404) setUnavailable('未找到作品或离线评论记录。');
      throw e;
    }
  }, [api, path]);
  usePoll(true, 0, async signal => {
    const response = await api.request<{ channel: Channel }>('/api/comment-channel', { signal });
    if (!signal.aborted) setSiteChannel(response.channel);
  }, [api]);
  useEffect(() => {
    const abort = new AbortController();
    void api.request<Accounts>('/api/comment-accounts', { signal: abort.signal })
      .then(result => { if (!abort.signal.aborted) { setAccounts(result); setAccountsError(''); } })
      .catch(e => { if (!abort.signal.aborted) setAccountsError(errorText(e)); });
    return () => abort.abort();
  }, [api, revision]);

  async function loadPage(next: number) {
    if (pagination.current) return;
    const abort = new AbortController();
    pagination.current = abort; setLoading(true); setReadError('');
    try {
      const page = await api.request<CommentPage>(commentsPath(workId, next), { signal: abort.signal });
      if (abort.signal.aborted) return;
      setItems(old => mergeComments(next ? old : [], page.items));
      setOffset(page.next_offset); setLoaded(true);
    } catch (e) {
      if (!abort.signal.aborted) setReadError(errorText(e));
    } finally {
      if (pagination.current === abort) pagination.current = null;
      if (!abort.signal.aborted) setLoading(false);
    }
  }
  const ready = Boolean(status);
  useEffect(() => {
    if (!ready) return;
    void loadPage(0);
    return () => { pagination.current?.abort(); pagination.current = null; };
  }, [ready, api, workId, revision]);
  useEffect(() => {
    if (!handoff) return;
    const timer = setTimeout(() => { handoffs.get(api)?.delete(workId); setHandoff(undefined); }, Math.max(0, handoff.expiresAt * 1000 - Date.now()));
    return () => clearTimeout(timer);
  }, [api, workId, handoff]);
  useEffect(() => {
    if (!retryExportAt) return;
    const timer = setTimeout(() => setRetryExportAt(0), Math.max(0, retryExportAt - Date.now()));
    return () => clearTimeout(timer);
  }, [retryExportAt]);

  function start(command: Command, confirmed = false) {
    void action.run(async signal => {
      mutation.current++;
      const body = commentRequest(command.action, command.route === 'small' ? 'secondary' : 'primary', confirmed);
      if (command.route === 'large-core') {
        const result = await api.request<StatusResponse['status']>(path, { method: 'POST', body, signal });
        if (!signal.aborted) {
          lastOperation.current = result.operation;
          setStatus(previous => previous && { ...previous, status: result });
        }
      } else {
        const result = await api.request<BrowserJob & { status: StatusResponse['status'] }>(path + '/browser', { method: 'POST', body, signal });
        const url = browserHandoff(result.work_id, result.token);
        if (!url || !Number.isFinite(result.expires_at) || result.expires_at * 1000 <= Date.now()) {
          throw new Error('浏览器交接已失效。请停止保存后重新提交。');
        }
        if (!signal.aborted) {
          const job = { url, expiresAt: result.expires_at, generation: context.authGeneration };
          const jobs = handoffs.get(api) ?? new Map<string, Handoff>();
          if (jobs.size >= 20) jobs.delete(jobs.keys().next().value!);
          jobs.set(workId, job); handoffs.set(api, jobs);
          lastOperation.current = result.status.operation;
          setHandoff(job);
          setStatus(previous => previous && { ...previous, status: result.status });
        }
      }
      mutation.current++;
      if (!signal.aborted) { setPrimary(undefined); setChoice('small'); }
    });
  }
  function select(op: CommentAction, label: string) {
    action.clear();
    const command = { action: op, label, route: choice };
    setChoice('small');
    if (choice === 'small') start(command);
    else setPrimary(command);
  }
  function stop() {
    void action.run(async signal => {
      mutation.current++;
      const next = await api.request<StatusResponse['status']>(path + '/cancel', { method: 'POST', signal });
      mutation.current++;
      if (signal.aborted) return;
      handoffs.get(api)?.delete(workId); setHandoff(undefined);
      lastOperation.current = next.operation; setStatus(previous => previous && { ...previous, status: next }); reset(n => n + 1);
    });
  }
  function exportFormat(format: 'json' | 'csv' | 'zip') {
    if (retryExportAt) return;
    setExportHint('');
    void exporter.run(async signal => {
      try {
        const blob = await api.request<Blob>(path + '/export?format=' + format, { response: 'blob', signal });
        if (!signal.aborted) downloadBlob(blob, 'comments-' + workId + '.' + format);
      } catch (e) {
        if (e instanceof ApiError && e.status === 429) {
          if (e.retryAt) setRetryExportAt(e.retryAt);
          setExportHint('导出并发已满，请等其他导出完成再重试。');
        } else if (e instanceof ApiError && e.status === 503) {
          setExportHint('服务忙、可用空间不足或导出超过限制。请检查磁盘，或先试 JSON／CSV。');
        }
        throw e;
      }
    });
  }

  const op = status?.status.operation;
  const state = status?.status;
  const visibleTask = commentActive(op);
  const pendingAction = state?.integrity === 'partial' || op === 'failed' || op === 'interrupted' || op === 'stopped';
  const enabled = accountsReady(accounts) && !state?.queue_paused;
  return <>
    <div className="pc-stack">
      <section className="pc-panel pc-stack">
        {!state && !poll.error && <p role="status">正在读取评论状态…</p>}
        {state && <>
          <h3>{commentStatus[state.operation] ?? '状态未知'}</h3>
          <p>已保存 {state.total} 条，含回复 {state.replies} 条 · {state.integrity === 'finished-visible' ? '已遍历本次可见评论' : state.integrity === 'partial' ? '部分保存' : '尚无完整记录'}</p>
          <p className="muted">{[state.account_role && (state.account_role === 'primary' ? '本次使用大号' : '本次使用小号'),
            state.saved_at && '上次保存 ' + dateLabel(state.saved_at),
            state.platform_total != null && '平台报告 ' + state.platform_total + ' 条',
            state.queue_paused && '评论队列已暂停'].filter(Boolean).join(' · ')}</p>
          {state.reason && <p className="pc-error">{state.reason}</p>}
        </>}
        {(poll.error || unavailable) && <p role="alert" className="pc-error">{unavailable || poll.error}</p>}
        {status && !status.can_save && <p className="muted">无法确认原作品，只能读取已有存档。</p>}
        {visibleTask ? <div className="pc-tools">
          <button type="button" className="btn pc-danger" disabled={action.busy} onClick={stop}>停止保存</button>
          {op === 'browser' && (handoff
            ? <a className="btn primary" href={handoff.url} target="_blank" rel="noopener noreferrer">打开抖音助手页</a>
            : <p className="muted">请回到已打开的抖音助手页。如无法继续，请停止后重新提交。</p>)}
        </div> : status?.can_save && <>
          {!enabled && <p className="muted">{accountsError || accounts?.reason || (accounts ? '请绑定账号并解除评论暂停。' : '正在读取账号状态…')}</p>}
          <div className="pc-tools">
            <label className="pc-control">本次通道 <select className="select" value={choice} onChange={e => setChoice(e.target.value as RouteChoice)}>
              <option value="small">小号 · 浏览器助手（默认）</option>
              <option value="large-browser">大号 · 浏览器助手</option>
              <option value="large-core">大号 · 软件自带</option>
            </select></label>
            {pendingAction && <button className="btn primary" type="button" disabled={!enabled || action.busy}
              onClick={() => select('continue', op === 'failed' ? '重试' : '继续保存')}>{op === 'failed' ? '重试' : '继续保存'}</button>}
            <button className={'btn' + (!pendingAction ? ' primary' : '')} type="button" disabled={!enabled || action.busy}
              onClick={() => select(pendingAction ? 'save' : state?.integrity === 'unsaved' ? 'save' : 'update',
                pendingAction ? '从头读取' : state?.integrity === 'unsaved' ? '保存评论' : '更新评论')}>
              {pendingAction ? '从头读取' : state?.integrity === 'unsaved' ? '保存评论' : '更新评论'}
            </button>
          </div>
          <p className="muted">小号需要保持抖音助手页。软件自带任务在服务器运行，关闭本站不会停止。
            {siteChannel === 'core' && ' 站点通道设为软件自带，本次仍优先小号，需手动选择并确认大号。'}</p>
          <button type="button" className="btn pc-fit" onClick={() => context.navigate(section('settings', { group: 'comments', item: 'comment_accounts' }))}>评论账号设置</button>
        </>}
        {action.error && !primary && <p className="pc-error" role="alert">{action.error}</p>}
      </section>
      {!!state?.total && <details><summary>导出评论</summary><div className="pc-tools">
        {(['json', 'csv', 'zip'] as const).map(format => <button type="button" key={format} className="btn" disabled={exporter.busy || Boolean(retryExportAt)}
          onClick={() => exportFormat(format)}>{format === 'zip' ? '导出含附件 ZIP' : '导出 ' + format.toUpperCase()}</button>)}
      </div></details>}
      {(exporter.error || exportHint) && <p role="alert" className="pc-error">{[exportHint, exporter.error].filter(Boolean).join(' ')}</p>}
      {loading && <p role="status">正在读取本地评论…</p>}
      {readError && <p className="pc-error" role="alert">{readError}</p>}
      <div className="pc-list">{items.map(item => <CommentRow key={item.id} item={item} workId={workId} context={context} showImages={showImages} />)}</div>
      {loaded && !items.length && !loading && !readError && <EmptyState title="尚无可读的离线评论" />}
      {(offset !== null || readError) && ready && <button type="button" className="btn pc-fit" disabled={loading}
        onClick={() => void loadPage(offset ?? 0)}>{readError ? '重试读取' : '加载更多评论'}</button>}
    </div>
    {primary && <PrimaryConfirmation title={primary.label + ' · 本次使用大号'} busy={action.busy} error={action.error}
      onClose={() => { setPrimary(undefined); action.clear(); }} onConfirm={() => start(primary, true)}>
      <p>{primary.route === 'large-core' ? '这一次将由服务器使用下载账号采集。关闭本站不会停止。' : '这一次需要在已登录大号的抖音助手页中采集。'}</p>
    </PrimaryConfirmation>}
  </>;
}

function mergeComments(previous: Comment[], incoming: Comment[]) {
  const byId = new Map(previous.map(item => [item.id, item]));
  for (const item of incoming) byId.set(item.id, item);
  return [...byId.values()];
}

function CommentRow({ item, workId, context, showImages, nested = false }: { item: Comment; workId: string; context: FeatureContext; showImages: boolean; nested?: boolean }) {
  const [replies, setReplies] = useState<Comment[]>([]);
  const [offset, setOffset] = useState<number | null>(0);
  const action = useAction();
  const load = () => void action.run(async signal => {
    const page = await context.apiClient.request<CommentPage>(commentsPath(workId, offset ?? 0, item.id), { signal });
    if (!signal.aborted) { setReplies(previous => mergeComments(previous, page.items)); setOffset(page.next_offset); }
  });
  return <article className="pc-record pc-stack pc-tight comment-entry">
    <p className="muted"><strong>{item.nickname || '未知用户'}</strong>{item.reply_to_user ? ' 回复 ' + item.reply_to_user : ''} · {dateLabel(item.created_at)} · {item.likes ?? 0} 赞</p>
    <p className="pc-wrap">{item.text}</p>
    {item.reply_target_missing && <p className="muted">上级评论未保存</p>}
    {!showImages && !!item.attachments?.length && <span className="small muted">图片由本机偏好隐藏</span>}{showImages && !!item.attachments?.length && <div className="pc-tools">{item.attachments.map(asset => <CommentImage key={asset.id} asset={asset} workId={workId} context={context} />)}</div>}
    {!nested && item.reply_count > 0 && <div className="pc-replies pc-stack pc-tight">
      {replies.map(reply => <CommentRow key={reply.id} item={reply} workId={workId} context={context} showImages={showImages} nested />)}
      {offset !== null && <button className="btn pc-fit" type="button" disabled={action.busy} onClick={load}>
        {action.error ? '重试加载回复' : offset ? '更多回复' : '查看 ' + item.reply_count + ' 条回复'}
      </button>}
      {offset === null && !replies.length && <p className="muted">本地未保存回复。</p>}
      {action.error && <p role="alert" className="pc-error">{action.error}</p>}
    </div>}
  </article>;
}
function CommentImage({ asset, workId, context }: { asset: Attachment; workId: string; context: FeatureContext }) {
  const saved = asset.status === 'saved' && /^[a-f0-9]{32,64}$/.test(asset.id);
  const initial: SignedMedia | undefined = asset.url && asset.expires_at ? { url: asset.url, expires_at: asset.expires_at } : undefined;
  const media = useMediaUrl(context.media, saved ? { kind: 'comment-asset', workId, assetId: asset.id } : undefined, initial);
  if (!saved) return <span className="small muted">图片未保存{asset.error ? ' · ' + asset.error : ''}</span>;
  if (media.error) return <span className="small muted">本地图片无法读取</span>;
  return media.source
    ? <img className="pc-comment-image" loading="lazy" src={media.source.url} alt={asset.kind === 'sticker' ? '评论图片表情' : '评论图片'}
        onError={e => { void media.recover(e.currentTarget.currentSrc || e.currentTarget.src); }} />
    : <span className="small muted">正在读取图片…</span>;
}
