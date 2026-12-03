
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { section, toTaskId } from '../contracts.ts';
import type { FeatureContext, PageSlotProps } from '../contracts.ts';
import { Dialog, EmptyState, Icon, Skeleton } from '../../ui/index.ts';
import { errorText } from '../library/model.ts';
import { useCursorList } from '../library/useCursorList.ts';
import { useNearViewport } from '../library/visual.tsx';
import { restoreSourceAnchor } from '../player/model.ts';
import { availabilityFor, originalWorkUrl, reasonLabels, taskRequestFor } from './model.ts';
import type { Availability, AvailabilityItem, HistoryEvent } from './model.ts';
import './history.css';

interface HistoryResult { items: HistoryEvent[]; total: number; next_cursor: string | null; }
const pageSize = 50;
const checkTTL = 30_000;
const eventKey = (event: HistoryEvent) => event.event_id;
const statuses = [
  ['all', '全部'], ['saved', '已存'], ['not_downloaded', '未存'], ['needs_verification', '待核验'],
] as const;
const eventIdSchema = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const requestedIds = (eventIds: string[]) => [...new Set(eventIds)].filter(id => /^[0-9]{19}$/.test(id)).slice(0, 100);

function useChecks(context: FeatureContext, active: boolean, requested: string[]) {
  const api = context.apiClient;
  const eligible = context.session.capabilities.work_availability !== false;
  type Entry = { at: number; result: Availability };
  const [cache, setCache] = useState({ generation: context.authGeneration, values: new Map<string, Entry>() });
  const current = cache.generation === context.authGeneration ? cache.values : new Map<string, Entry>();
  const ref = useRef(current);
  ref.current = current;
  const pending = useRef(new Map<string, AbortController>());
  const run = useCallback(async (ids: string[], force = false) => {
    if (!active || !eligible) return;
    const selected = requestedIds(ids).filter(id => {
      const at = ref.current.get(id)?.at;
      return !pending.current.has(id) && (force || at === undefined || Date.now() - at > checkTTL);
    });
    if (!selected.length) return;
    const request = new AbortController();
    selected.forEach(id => pending.current.set(id, request));
    const update = (entries: Map<string, Entry>) => {
      if (request.signal.aborted || api.authGeneration() !== context.authGeneration) return;
      setCache(prior => ({
        generation: context.authGeneration,
        values: new Map([...(prior.generation === context.authGeneration ? prior.values : []), ...entries]),
      }));
    };
    update(new Map(selected.map(id => [id, { at: Date.now(), result: { status: 'checking' } }])));
    try {
      const { items } = await api.request<{ items: AvailabilityItem[] }>('/api/works/availability', {
        method: 'POST', body: { ids: selected }, signal: request.signal,
      });
      const byId = new Map(items.map(item => [item.id, item]));
      update(new Map(selected.map(id => [id, { at: Date.now(), result: availabilityFor(id, byId.get(id)) }])));
    } catch {
      update(new Map(selected.map(id => [id, { at: Date.now(), result: { status: 'unavailable' } }])));
    } finally {
      selected.forEach(id => { if (pending.current.get(id) === request) pending.current.delete(id); });
    }
  }, [active, api, context.authGeneration, eligible]);

  useEffect(() => () => {
    const ids = [...pending.current.keys()];
    new Set(pending.current.values()).forEach(request => request.abort());
    pending.current.clear();
    if (ids.length) setCache(prior => {
      const values = new Map(prior.values);
      ids.forEach(id => { if (values.get(id)?.result.status === 'checking') values.delete(id); });
      return { ...prior, values };
    });
  }, [active, context.authGeneration]);
  const requestKey = requested.join(',');
  useEffect(() => {
    if (!requestKey || !active) return;
    const refresh = () => { if (!document.hidden) void run(requestKey.split(',')); };
    refresh();
    const timer = setInterval(refresh, checkTTL + 1000);
    document.addEventListener('visibilitychange', refresh);
    return () => { clearInterval(timer); document.removeEventListener('visibilitychange', refresh); };
  }, [requestKey, active, run]);

  const get = (id: string): Availability => {
    if (!eligible) return { status: 'unavailable' };
    if (!/^[0-9]{19}$/.test(id)) return { status: 'needs_verification' };
    return current.get(id)?.result ?? { status: requested.includes(id) ? 'checking' : 'needs_verification' };
  };
  return { get, run, eligible };
}

function HistoryThumbnail({ event, context, active, root }: {
  event: HistoryEvent; context: FeatureContext; active: boolean; root: HTMLElement | null;
}) {
  const ref = useRef<HTMLSpanElement>(null);
  // The session capability describes uploads, not access to existing thumbnails.
  const canLoad = eventIdSchema.test(event.event_id);
  const near = useNearViewport(ref, root, active && canLoad);
  const [image, setImage] = useState<{ generation: number; url: string }>();
  useEffect(() => {
    if (!near) return;
    const abort = new AbortController();
    let url: string | undefined;
    void context.apiClient.request<Blob>('/api/browse-history/' + event.event_id + '/thumbnail', {
      response: 'blob', signal: abort.signal, onUnauthorized: 'ignore',
    }).then(blob => {
      if (abort.signal.aborted || context.apiClient.authGeneration() !== context.authGeneration
          || !/^image\/(?:webp|jpeg|png)$/.test(blob.type)) return;
      url = URL.createObjectURL(blob);
      setImage({ generation: context.authGeneration, url });
    }).catch(() => {});
    return () => { abort.abort(); if (url) URL.revokeObjectURL(url); setImage(undefined); };
  }, [near, context.apiClient, context.authGeneration, event.event_id]);
  return <span ref={ref} className="b-history-thumb">
    {near && image?.generation === context.authGeneration ? <img src={image.url} alt="" decoding="async" /> : <Icon name="clock" />}
  </span>;
}

function statusLabel(result: Availability) {
  switch (result.status) {
    case 'saved': return '已存';
    case 'not_downloaded': return '未存';
    case 'checking': return '待核验 · 核验中';
    case 'unavailable': return '待核验 · 暂时查不到';
    case 'needs_verification': return result.reason ? '待核验 · ' + (reasonLabels[result.reason] ?? '需要再次检查存档') : '待核验';
  }
}
function dayLabel(value: string) {
  const date = new Date(value);
  return Number.isFinite(date.getTime()) ? date.toLocaleDateString('zh-CN', { year: 'numeric', month: 'long', day: 'numeric' }) : '时间未知';
}

export function HistoryPage(page: PageSlotProps<'history'>) {
  const { context, route, active, viewportRef, returnAnchor, captureAnchor, restoreAnchor, acknowledgeReturnAnchor } = page;
  const api = context.apiClient;
  const [reset, setReset] = useState(0);
  const scope = 'history:' + context.authGeneration + ':' + reset;
  const filter = statuses.find(([value]) => value === route.query.status)?.[0] ?? 'all';
  const [total, setTotal] = useState<number>();
  const [screened, setScreened] = useState<string[]>([]);
  const [deleted, setDeleted] = useState(() => new Set<string>());
  const [confirm, setConfirm] = useState<HistoryEvent | 'all'>();
  const [saving, setSaving] = useState(false);
  const [cutoff, setCutoff] = useState('');
  const [purgeScope, setPurgeScope] = useState<'before' | 'all'>('before');
  const [failure, setFailure] = useState<string>();
  const [queue, setQueue] = useState<Record<string, string>>({});
  const queued = useRef(new Map<string, string>());
  const fetchPage = useCallback(async (cursor: string | null, signal: AbortSignal) => {
    const params = new URLSearchParams({ limit: String(pageSize) });
    if (cursor) params.set('before', cursor);
    const result = await api.request<HistoryResult>('/api/browse-history?' + params, { signal });
    if (!signal.aborted && api.authGeneration() === context.authGeneration) {
      setTotal(result.total);
      setScreened(requestedIds(result.items.map(item => item.work_id)));
    }
    return result;
  }, [api, context.authGeneration]);
  const { state, load } = useCursorList(scope, active, fetchPage, eventKey);
  const check = useChecks(context, active, screened);

  const events = state.items.filter(event => !deleted.has(event.event_id));
  const shown = events.filter(event => {
    const status = check.get(event.work_id).status;
    return filter === 'all' || (filter === 'needs_verification' ? status !== 'saved' && status !== 'not_downloaded' : status === filter);
  });
  const playableRows = shown.flatMap(event => {
    const stored = check.get(event.work_id);
    return stored.status === 'saved' ? [{ eventId: event.event_id, localId: stored.localId }] : [];
  });

  useLayoutEffect(() => {
    if (!returnAnchor || returnAnchor.queryKey !== scope) return;
    restoreSourceAnchor({
      anchor: returnAnchor, active, ready: state.started && !state.loading, restore: restoreAnchor, acknowledge: acknowledgeReturnAnchor,
    });
  }, [returnAnchor, scope, active, state.started, state.loading, restoreAnchor, acknowledgeReturnAnchor]);

  const enqueue = async (event: HistoryEvent, result: Availability) => {
    const body = taskRequestFor(event, result);
    if (!body || queued.current.has(event.work_id)) return;
    const update = (status: string) => {
      if (status) queued.current.set(event.work_id, status);
      else queued.current.delete(event.work_id);
      if (api.authGeneration() === context.authGeneration) setQueue(prior => ({ ...prior, [event.work_id]: status }));
    };
    update('pending');
    try {
      const task = await api.request<{ id: string }>('/api/tasks', { method: 'POST', body });
      update(task.id || 'queued');
      context.showToast({ message: '已加入下载队列或已有同一任务。', tone: 'success' });
    } catch (error) {
      update('');
      if (api.authGeneration() === context.authGeneration) context.showToast({ message: errorText(error), tone: 'error' });
    }
  };

  const removeHistory = async () => {
    if (!confirm || saving) return;
    setSaving(true); setFailure(undefined);
    try {
      if (confirm === 'all') {
        const before = cutoff ? new Date(cutoff + 'T00:00:00') : undefined;
        if (purgeScope === 'before' && (!before || !Number.isFinite(before.valueOf()))) throw new Error('请选择有效日期。');
        const payload = purgeScope === 'all' ? { clear_all: true } : { before_ts: before!.toISOString() };
        await api.request('/api/browse-history/purge', { method: 'POST', body: payload });
        setReset(value => value + 1);
        setDeleted(new Set());
        setScreened([]);
        setTotal(undefined);
      } else {
        if (!eventIdSchema.test(confirm.event_id)) throw new Error('历史记录编号无效。');
        const result = await api.request<{ deleted: number | boolean }>('/api/browse-history/' + confirm.event_id, { method: 'DELETE' });
        setDeleted(prior => new Set(prior).add(confirm.event_id));
        if (result.deleted) setTotal(count => count == null ? count : Math.max(0, count - 1));
      }
      setConfirm(undefined);
    } catch (error) { setFailure(errorText(error)); }
    finally { setSaving(false); }
  };

  let recentDate = '';
  return <><page.Header title="历史" />
    <div className="b-gallery-tools b-history-tools">
      <select className="select" aria-label="存档筛选" value={filter} onChange={event => {
        context.navigate(section('history', event.target.value === 'all' ? {} : { status: event.target.value }), { replace: true });
      }}>{statuses.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select>
      {check.eligible && <button className="btn" type="button" disabled={!screened.length}
        onClick={() => void check.run(screened, true)}>复核最近一页</button>}
      <span className="small muted" role="status">{total == null ? '' : total.toLocaleString() + ' 条记录 · '}
        已加载 {events.length} 条{filter !== 'all' ? ' · 仅筛选已加载记录' : ''}</span>
      <div className="grow" />
      <button className="btn" type="button" disabled={!total} onClick={() => { setFailure(undefined); setPurgeScope('before'); setCutoff(''); setConfirm('all'); }}>批量清理</button>
    </div>
    {!check.eligible && <p className="b-history-note muted">本站暂不支持存档核验，仍可查看抖音原作。</p>}
    <div className="b-list">
      {shown.map(event => {
        const day = dayLabel(event.viewed_at);
        const newDay = day !== recentDate;
        recentDate = day;
        const result = check.get(event.work_id);
        const localId = result.status === 'saved' ? result.localId : undefined;
        const needsSpecificEvent = returnAnchor?.localWorkId === localId && returnAnchor?.focusKey?.startsWith('history-');
        const matching = !needsSpecificEvent || returnAnchor?.focusKey === 'history-' + event.event_id;
        const original = originalWorkUrl(event.work_id, event.url);
        const submitted = queue[event.work_id];
        return <div key={event.event_id}>
          {newDay && <h2 className="b-history-day">{day}</h2>}
          <article className="b-list-line b-history-row" data-work-id={matching ? localId : undefined} data-history-event={event.event_id}>
            <HistoryThumbnail event={event} context={context} active={active} root={viewportRef.current} />
            <div className="grow">
              <h3>{event.title || '未命名作品'}</h3>
              <p className="muted small">{event.author_name || '未知博主'} · <time dateTime={event.viewed_at}>
                {new Date(event.viewed_at).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })}</time></p>
              <p className="b-history-status" data-status={result.status}>{statusLabel(result)}</p>
            </div>
            <div className="b-history-actions">
              {localId && <button className="btn primary" type="button" data-focus-key={'history-' + event.event_id} onClick={click => {
                const card = click.currentTarget.closest('article');
                if (!card) return;
                const ids = playableRows.map(row => row.localId);
                const i = playableRows.findIndex(row => row.eventId === event.event_id);
                const anchor = captureAnchor({ card, localWorkId: localId, queryKey: scope, filters: { ...route.query },
                  page: state.page, cursor: state.cursor, focusKey: 'history-' + event.event_id,
                  nearbyWorkIds: ids.slice(Math.max(0, i - 2), i).reverse().concat(ids.slice(i + 1, i + 3)) });
                context.openPlayer(localId, { route, anchor, queryKey: scope, workIds: ids, historyIndex: i });
              }}>在本站播放</button>}
              {result.status === 'not_downloaded' && original && (submitted && submitted !== 'pending'
                ? <button type="button" className="btn" onClick={() => {
                  const task = submitted === 'queued' ? undefined : toTaskId(submitted);
                  context.navigate(section('workbench', task ? { task_id: task } : {}));
                }}>已入队 · 查看</button>
                : <button className="btn primary" type="button" disabled={submitted === 'pending'} onClick={() => void enqueue(event, result)}>
                  {submitted === 'pending' ? '提交中…' : '下载到库'}</button>)}
              {(result.status === 'needs_verification' || result.status === 'unavailable') && check.eligible &&
                <button className="btn" type="button" onClick={() => void check.run([event.work_id], true)}>重查</button>}
              <details className="b-history-more">
                <summary aria-label="更多历史操作">更多</summary>
                <div className="b-history-menu">
                  {original && <a href={original} target="_blank" rel="noreferrer">查看抖音原作</a>}
                  <button type="button" onClick={() => { setFailure(undefined); setConfirm(event); }}>删除记录</button>
                </div>
              </details>
            </div>
          </article>
        </div>;
      })}
      {!state.started && !state.error && <Skeleton variant="row" label="正在读取历史" />}
      {shown.length === 0 && state.started && !state.loading && !state.error &&
        <EmptyState title={events.length ? '已加载记录中没有符合条件的结果' : '没有浏览记录'} />}
    </div>
    <div className="b-list-tail">
      {state.error != null && <p role="alert">{errorText(state.error)}</p>}
      {state.loading && state.started && <span role="status">正在读取历史…</span>}
      {!state.loading && (state.cursor || state.error != null) &&
        <button className="btn" type="button" onClick={() => void load()}>{state.error ? '重试' : '加载更早记录'}</button>}
    </div>
    {confirm && <Dialog title={confirm === 'all' ? '批量清理浏览历史' : '删除这条浏览记录？'} onClose={() => { if (!saving) setConfirm(undefined); }}>
      <div className="b-compact-form">
        <p>仅清理浏览记录及关联截图，不会删除已下载作品。</p>
        {confirm === 'all' && <>
          <label>清理范围<select className="select" value={purgeScope}
            onChange={event => setPurgeScope(event.target.value === 'all' ? 'all' : 'before')}>
            <option value="before">清理指定日期以前</option><option value="all">清空全部浏览记录</option>
          </select></label>
          {purgeScope === 'before' && <label>日期（本地时间）<input className="field" type="date" value={cutoff}
            onChange={event => setCutoff(event.target.value)} /></label>}
        </>}
        {failure && <p className="b-inline-error" role="alert">{failure}</p>}
        <div className="row wrap">
          <button className="btn" type="button" disabled={saving} onClick={() => setConfirm(undefined)}>取消</button>
          <button className="btn primary" type="button" disabled={saving || (confirm === 'all' && purgeScope === 'before' && !cutoff)} onClick={() => void removeHistory()}>{saving ? '处理中…' : '确认清理'}</button>
        </div>
      </div>
    </Dialog>}
  </>;
}
