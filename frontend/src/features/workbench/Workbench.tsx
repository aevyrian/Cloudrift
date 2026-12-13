import { useEffect, useMemo, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { ApiError, section, toTaskId } from '../contracts.ts';
import type { FeatureContext, PageSlotProps, PanelSlotProps } from '../contracts.ts';
import { Dialog, Drawer, EmptyState, Progress, Skeleton } from '../../ui/index.ts';
import { dateLabel, errorText, useAction, usePoll } from '../settings/shared.ts';
import { CommentBatch } from '../comments/CommentBatch.tsx';
import { TaskReceipt } from './TaskReceipt.tsx';
import { actions, autoResumeAt, buckets, deleteInput, downloadGroups, frozenInput, pauseLabels, previewInput, reasonLabels, statuses, taskDisplayMessage, taskPath, taskSummary, terminal } from './model.ts';
import type { Action, BatchAction, BatchResult, Bucket, DownloadGroup, FrozenItem, Preview, Scope, Status, Task, TaskFilter, TaskPage } from './model.ts';

export function TaskMonitor({ context }: { context: FeatureContext }) {
  const { apiClient: api, publishTaskSummary } = context;
  useEffect(() => {
    let version: string | undefined;
    let rateVersion: string | undefined;
    let current: TaskPage | undefined;
    let rateRow: TaskPage['items'] = [];
    let timer: ReturnType<typeof setTimeout>;
    let request: AbortController | undefined;
    let stopped = false;
    async function poll() {
      if (stopped || document.hidden || request) return;
      const abort = new AbortController(); request = abort;
      let wait = 12000;
      try {
        const next = await api.request<TaskPage>(taskPath({ bucket: 'queued' }, 0, 1, version), { signal: abort.signal });
        if (!next.not_modified) { current = next; version = next.version; }
        if (!current || stopped || abort.signal.aborted) return;
        if (current.bucket_counts.paused && !taskSummary(current).rateLimited &&
            current.rate_limit_429_until === undefined && current.queue_rate_limit_until === undefined) {
          const rate = await api.request<TaskPage>(taskPath({ status: 'rate_limited' }, 0, 1, rateVersion), { signal: abort.signal });
          if (!rate.not_modified) { rateRow = rate.items; rateVersion = rate.version; }
        } else { rateVersion = undefined; rateRow = []; }
        const summary = taskSummary({ ...current, items: [...current.items, ...rateRow] });
        // A canceled trigger or an empty queue can hide a still-active global cooldown.
        const diagnostic = summary.rateLimited ? undefined : await api.request<{
          queue?: { rate_limit_429_remaining_s?: number };
        }>('/api/diagnostics', { signal: abort.signal, onUnauthorized: 'ignore' }).catch(() => undefined);
        const seconds = diagnostic?.queue?.rate_limit_429_remaining_s ?? 0;
        const globalCooldown = Number.isFinite(seconds) && seconds > 0;
        if (globalCooldown) wait = Math.min(wait, Math.max(1000, seconds * 1000));
        if (!stopped && !abort.signal.aborted) publishTaskSummary(globalCooldown
          ? { ...summary, rateLimited: true, needsAttention: summary.needsAttention + 1 }
          : summary);
      } catch (e) {
        wait = e instanceof ApiError && e.status === 429 ? Math.max(20000, (e.retryAfterSeconds ?? 30) * 1000) : 25000;
      } finally {
        if (request === abort) request = undefined;
        if (!stopped) timer = setTimeout(poll, wait);
      }
    }
    const visible = () => {
      clearTimeout(timer);
      if (!document.hidden) void poll();
    };
    document.addEventListener('visibilitychange', visible); void poll();
    return () => {
      stopped = true; request?.abort(); clearTimeout(timer);
      document.removeEventListener('visibilitychange', visible); publishTaskSummary(null);
    };
  }, [api, publishTaskSummary, context.authGeneration]);
  return null;
}

export function SubmitTask({ context, onSuccess, open }: {
  context: FeatureContext; onSuccess(): void; open?(id: string): void;
}) {
  const action = useAction();
  const [link, setLink] = useState('');
  const [accepted, setAccepted] = useState<{ id?: unknown }>();
  function submit(e: FormEvent) {
    e.preventDefault();
    if (!link.trim()) return;
    void action.run(async signal => {
      const result = await context.apiClient.request<Task>('/api/tasks', { method: 'POST', signal, body: { link: link.trim(), kind: 'auto' } });
      if (signal.aborted) return;
      setLink(''); setAccepted({ id: result?.id }); onSuccess();
    });
  }
  return <form className="pc-panel pc-stack cr5-submit" onSubmit={submit}>
    <h2>添加下载</h2>
    <div className="pc-tools"><input className="field pc-flex" maxLength={5000} required readOnly={action.busy} value={link}
      aria-label="抖音作品、作者或合集分享链接" placeholder="粘贴抖音作品、作者或合集分享链接"
      onChange={e => { setLink(e.target.value); setAccepted(undefined); }} />
      <button className="btn primary" disabled={action.busy || !link.trim()}>{action.busy ? '提交中…' : '提交下载'}</button></div>
    <p className="muted">相同链接会复用已有活动任务，已保存作品由下载器去重。</p>
    {accepted && <TaskReceipt context={context} id={accepted.id} message="任务已接收。" open={open} />}
    {action.error && <p className="pc-error" role="alert">{action.error}</p>}
  </form>;
}

function taskTitle(task: Task) {
  return task.preview?.[0]?.desc || task.preview?.[0]?.nickname || task.link || task.id;
}
function TaskState({ task }: { task: Task }) {
  const progress = task.total && task.total > 0 ? task.completed ?? 0 : undefined;
  const deadline = autoResumeAt(task);
  const message = taskDisplayMessage(task, deadline);
  return <div className="pc-stack pc-tight">
    <div className="pc-tools">
      <span className={'pc-tag pc-state--' + task.display_bucket} data-task-state={task.disk_blocked ? 'disk-low' : task.status}>
        {task.disk_blocked ? '低盘等待' : task.display_label || statuses[task.status] || '未知状态'}
      </span>
      {task.pause_source && <span className="muted">来源 · {pauseLabels[task.pause_source] ?? '未知'}</span>}
      {task.task_reason && reasonLabels[task.task_reason] && <span className="muted">{reasonLabels[task.task_reason]}</span>}
      {deadline !== undefined && <span className="muted">预计 {dateLabel(deadline)}</span>}
    </div>
    {task.display_bucket === 'active' && <div className="pc-tools pc-progress">
      <Progress value={progress} max={task.total || undefined} label={progress === undefined ? '处理中，总量未知' : '任务进度'} />
      <span className="small muted">{progress === undefined ? '总量未知' : progress + ' / ' + task.total + ' · ' + Math.min(100, Math.round(progress * 100 / task.total!)) + '%'}</span>
    </div>}
    {message && <p className="pc-wrap">{message}</p>}
  </div>;
}

export function TaskQuickView({ context, compact = false }: PanelSlotProps & { compact?: boolean }) {
  const api = context.apiClient;
  const [page, setPage] = useState<TaskPage>();
  const load = async (signal: AbortSignal) => {
    const result = await api.request<TaskPage>(taskPath({}, 0, compact ? 4 : 8), { signal });
    if (!signal.aborted) setPage(result);
  };
  const poll = usePoll(true, 15000, load, [api, compact]);
  const showWorkbench = (id?: string) => {
    context.navigate(section('workbench', id ? { task_id: id } : {}));
  };
  const recent = page?.items ?? [];
  const reading = page ? taskSummary(page) : undefined;
  return <>
    <div className="pc-stack">
      <div className="pc-tools"><h3 className="grow">最近活动</h3><button className="btn" type="button" onClick={() => showWorkbench()}>完整工作台</button></div>
      {reading?.diskLow && <p className="pc-error" role="status">低盘保护正在限制下载。</p>}
      {reading?.rateLimited && <p className="pc-error" role="status">平台 429 冷却中，请等待队列恢复。</p>}
      {poll.error && <p className="pc-error" role="alert">{poll.error}</p>}
      {!page && !poll.error && <div className="pc-stack" role="status" aria-label="正在读取任务…">
        {Array.from({ length: 3 }, (_, i) => <Skeleton key={i} variant="row" />)}
      </div>}
      <div className="pc-list">{recent.map(task => <article key={task.id} className="pc-record pc-stack pc-tight">
        <button type="button" className="pc-text-button" onClick={() => showWorkbench(task.id)}>{taskTitle(task)}</button><TaskState task={task} />
      </article>)}</div>
      {page && !recent.length && !poll.error && <EmptyState title="暂无任务" />}
    </div>
  </>;
}

interface Pending { scope: Scope; action: BatchAction; items?: FrozenItem[]; preview?: Preview; cancelDelete?: boolean; unfinished?: number }
type Selection = Map<string, { id: string; version: number; status: Status }>;

export function WorkbenchPage({ context, route, Header, active }: PageSlotProps<'workbench'>) {
  const api = context.apiClient;
  const authorId = route.query.author_id?.slice(0, 128) ?? '';
  const [group, setGroup] = useState<DownloadGroup>();
  const [advanced, setAdvanced] = useState(false);
  const [commentTools, setCommentTools] = useState(false);
  const [selecting, setSelecting] = useState(false);
  const [bucket, setBucket] = useState<Bucket>();
  const [status, setStatus] = useState<Status>();
  const [kind, setKind] = useState<TaskFilter['kind']>(route.query.tab === 'follow' ? 'author' : undefined);
  const [authorFilter, setAuthorFilter] = useState(authorId);
  const [q, setQ] = useState('');
  const [offset, setOffset] = useState(0);
  const [rowData, setRowData] = useState<{ view: string; page: TaskPage }>();
  const [revision, reload] = useState(0);
  const [selected, setSelected] = useState<Selection>(() => new Map());
  const [pending, setPending] = useState<Pending>();
  const [result, setResult] = useState<BatchResult>();
  const [retryReceipt, setRetryReceipt] = useState<{ id: unknown }>();
  const [detailOverride, setDetailOverride] = useState<{ route: typeof route; id?: string }>();
  const detail = detailOverride?.route === route ? detailOverride.id : route.query.task_id;
  const detailId = detail && toTaskId(detail);
  const [filterAction, setFilterAction] = useState<BatchAction>('retry');
  const [opening, setOpening] = useState(false);
  const action = useAction();
  useEffect(() => {
    if (!active) { setAdvanced(false); setCommentTools(false); return; }
    setAdvanced(route.query.tab === 'advanced');
    setCommentTools(route.query.tab === 'comments');
  }, [active, route.query.tab]);
  const filter = useMemo<TaskFilter>(() => ({ bucket, status_group: group, status, kind, q: q.trim() || undefined, author_id: authorFilter.trim() || undefined }), [bucket, group, status, kind, q, authorFilter]);
  const view = taskPath(filter, offset);
  const currentFilter = useRef(taskPath(filter));
  currentFilter.current = taskPath(filter);
  const page = rowData?.view === view ? rowData.page : undefined;
  const list = page?.items ?? [];
  useEffect(() => {
    setKind(route.query.tab === 'follow' ? 'author' : undefined);
    setAuthorFilter(authorId);
    setOffset(0);
    setSelected(new Map());
    setPending(undefined);
  }, [authorId, route.query.tab]);
  const load = async (signal: AbortSignal) => {
    const response = await api.request<TaskPage>(taskPath(filter, offset, 50, page?.version), { signal });
    if (!response.not_modified && !signal.aborted) setRowData({ view, page: response });
  };
  const poll = usePoll(active, 14000, load, [api, view, revision], 180);

  function showReceiptTask(id: string) {
    // Clear a local close/row selection even when this is the same hash as before.
    setDetailOverride(undefined);
    context.navigate(section('workbench', { ...route.query, task_id: id }));
  }

  function update(reset: () => void) {
    reset(); setOffset(0); setSelected(new Map()); setPending(undefined); setResult(undefined); action.clear();
  }
  function clearFilters() {
    update(() => {
      setKind(undefined); setBucket(undefined); setGroup(undefined); setStatus(undefined);
      setQ(''); setAuthorFilter('');
      if (authorId || route.query.tab === 'follow') context.navigate(section('workbench'), { replace: true });
    });
  }
  function toggle(row: Task) {
    setSelected(previous => {
      const next = new Map(previous);
      if (next.has(row.id)) next.delete(row.id);
      else next.set(row.id, { id: row.id, version: row.row_version, status: row.status });
      return next;
    });
  }
  function selectPage() {
    setSelected(previous => {
      const next = new Map(previous);
      const all = list.every(row => next.has(row.id));
      for (const row of list) {
        if (all) next.delete(row.id);
        else next.set(row.id, { id: row.id, version: row.row_version, status: row.status });
      }
      return next;
    });
  }
  function batch(scope: Scope, operation: BatchAction, specific?: Selection, cancelDelete = false) {
    if (opening || action.busy) return;
    setResult(undefined);
    const choice = [...(specific ?? selected).values()];
    if (operation === 'delete' && scope === 'selected') {
      const usable = cancelDelete ? choice : choice.filter(row => terminal.has(row.status));
      if (!usable.length) return;
      action.clear();
      setPending({ scope, action: operation, items: usable, cancelDelete,
        unfinished: choice.filter(row => !terminal.has(row.status)).length });
      return;
    }
    setOpening(true);
    const filterAtPreview = currentFilter.current;
    void action.run(async signal => {
      const body = previewInput(scope, operation, filter, choice);
      const preview = await api.request<Preview>('/api/tasks/v2/batch/preview', { method: 'POST', body, signal });
      if (!signal.aborted && (scope !== 'filter' || currentFilter.current === filterAtPreview)) {
        setPending({ scope, action: operation, preview });
      }
    }).finally(() => setOpening(false));
  }
  function commit(p: Pending) {
    void action.run(async () => {
      try {
        const outcome = p.items && p.action === 'delete'
          ? await api.request<BatchResult>('/api/tasks/batch', { method: 'POST', body: deleteInput(p.items, !p.cancelDelete) })
          : await api.request<BatchResult>('/api/tasks/v2/batch', { method: 'POST', body: frozenInput(p.scope, p.action, p.preview!) });
        setPending(undefined);
        setAdvanced(false);
        setResult(outcome); setSelected(new Map()); reload(n => n + 1);
      } catch (e) {
        if (e instanceof ApiError && (e.status === 409 || (p.preview && e.status === 422))) {
          setPending(undefined); setSelected(new Map()); reload(n => n + 1);
          throw new Error('任务版本或预览已变化，请查看刷新后的列表并重新预览。');
        }
        throw e;
      }
    });
  }
  function itemAction(task: Task, op: Action) {
    if (op === 'delete') {
      batch('selected', op, new Map([[task.id, { id: task.id, version: task.row_version, status: task.status }]]));
      return;
    }
    if (op === 'confirm' && !window.confirm('确认按下载引擎当前优选画质继续？')) return;
    void action.run(async signal => {
      if (op === 'retry') setRetryReceipt(undefined);
      const response = await api.request<Task>('/api/tasks/' + encodeURIComponent(task.id) + '/' + op, { method: 'POST', signal });
      if (signal.aborted) return;
      if (op === 'retry') setRetryReceipt({ id: response?.id });
      reload(n => n + 1);
    });
  }

  return <>
    <Header title="下载" />
    <section className={'pc-page pc-stack cr5-workbench' + (selecting ? ' cr5-workbench--selecting' : '')}>
      <div className="queue-overview">
        <section className="pc-panel pc-stack">
          <h2>队列概况</h2>
          <dl>{(['active', 'queued', 'confirmation', 'paused'] as const).map(key =>
            <div key={key}><dt>{buckets[key]}</dt><dd>{page?.bucket_counts?.[key] ?? '—'}</dd></div>)}</dl>
        </section>
        <SubmitTask context={context} onSuccess={() => reload(n => n + 1)} open={showReceiptTask} />
      </div>
      <div className="cr5-queue-heading">
        <h2>下载队列</h2>
        <button className="btn" type="button" aria-haspopup="dialog" onClick={() => setAdvanced(true)}>筛选与批量</button>
      </div>
      <div className="pc-segments cr5-download-segments" role="group" aria-label="下载状态">
        <button className="chip" type="button" aria-pressed={!group} onClick={() => update(() => { setGroup(undefined); setBucket(undefined); setStatus(undefined); })}>全部</button>
        {Object.entries(downloadGroups).map(([value, label]) => <button className="chip" type="button" key={value}
          title={value === 'ongoing' ? '包含排队、待确认与暂停' : undefined} aria-pressed={group === value}
          onClick={() => update(() => { setGroup(value as DownloadGroup); setBucket(undefined); setStatus(undefined); })}>{label}</button>)}
      </div>
      {(kind || bucket || status || filter.q || filter.author_id) && <div className="pc-tools">
        <span className="muted">{[kind === 'author' ? '博主追更' : kind ? '单个作品' : '', bucket && buckets[bucket],
          status && statuses[status], filter.q, filter.author_id].filter(Boolean).join(' · ')}</span>
        <button type="button" className="btn" onClick={clearFilters}>清除筛选</button>
      </div>}
      {page?.queue_paused && <p className="pc-tag pc-fit" role="status">全局已暂停</p>}
      {page?.disk?.disk_low && <p className="pc-error" role="status">低盘保护已启用，释放空间后再恢复。</p>}
      {advanced && <Drawer title="筛选与批量" onClose={() => setAdvanced(false)}>
        <div className="pc-stack">
          <section className="pc-panel pc-stack">
            <div className="pc-tools"><h2 className="grow">下载队列</h2><span className="pc-tag">{page ? page.queue_paused ? '全局已暂停' : '队列未全局暂停' : '等待状态'}</span></div>
            <div className="pc-tools">
              <button type="button" className="btn" disabled={action.busy || opening} onClick={() => batch('global', 'pause')}>全局暂停</button>
              <button type="button" className="btn" disabled={action.busy || opening} onClick={() => batch('global', 'resume')}>全局恢复 · 仅解除 global</button>
            </div>
            <p className="muted">全局操作与当前筛选无关，不解除手动、限流、配置或旧来源的暂停。</p>
          </section>
          <div className="pc-segments" role="group" aria-label="任务状态桶">
            <button className="chip" type="button" aria-pressed={!bucket} onClick={() => update(() => setBucket(undefined))}>全部</button>
            {Object.entries(buckets).map(([value, label]) => <button className="chip" type="button" key={value} aria-pressed={bucket === value}
              onClick={() => update(() => setBucket(value as Bucket))}>{label}{page ? ' · ' + (page.bucket_counts[value as Bucket] ?? 0) : ''}</button>)}
          </div>
          <div className="pc-tools" aria-label="任务筛选">
            <input className="field pc-flex" aria-label="搜索任务关键词" placeholder="搜索任务关键词" value={q} maxLength={200} onChange={e => update(() => setQ(e.target.value))} />
            <select className="select" aria-label="任务类型" value={kind ?? ''} onChange={e => update(() => setKind((e.target.value || undefined) as TaskFilter['kind']))}>
              <option value="">所有类型</option><option value="detail">作品／合集</option><option value="author">博主／追更</option>
            </select>
            <select className="select" aria-label="精确任务状态" value={status ?? ''} onChange={e => update(() => setStatus((e.target.value || undefined) as Status | undefined))}>
              <option value="">所有精确状态</option>{Object.entries(statuses).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
            <input className="field" aria-label="按博主登记编号筛选" placeholder="博主登记编号" value={authorFilter} maxLength={128}
              onChange={e => update(() => setAuthorFilter(e.target.value))} />
            {Object.values(filter).some(Boolean) && <button className="btn" type="button" onClick={clearFilters}>清除筛选</button>}
            <button className="btn" type="button" onClick={() => reload(n => n + 1)}>刷新</button>
          </div>
          {Object.values(filter).some(Boolean) && <div className="pc-tools">
            <strong>按当前条件</strong>
            <select className="select" aria-label="条件批量操作" value={filterAction} onChange={e => setFilterAction(e.target.value as BatchAction)}>
              {(['retry', 'cancel', 'pause', 'resume'] as const).map(op => <option key={op} value={op}>{actions[op]}</option>)}
            </select>
            <button className="btn" type="button" disabled={action.busy || opening} onClick={() => batch('filter', filterAction)}>预览匹配任务</button>
            <span className="muted">最多 1000 条 · 不可按条件删除</span>
          </div>}
          <div className="pc-tools">
            <button className="btn" type="button" onClick={() => { setSelecting(value => !value); setAdvanced(false); }}>
              {selecting ? '结束选择任务' : '选择任务进行批量处理'}
            </button>
            <button className="btn" type="button" onClick={() => { setAdvanced(false); setCommentTools(true); }}>批量补评论</button>
          </div>
            {opening && <p role="status">正在冻结批量预览…</p>}
            {action.error && !pending && <p role="alert" className="pc-error">{action.error}</p>}
        </div>
      </Drawer>}
      {commentTools && <Drawer title="评论任务" onClose={() => setCommentTools(false)}>
        <CommentBatch context={context} active={active} />
      </Drawer>}
      {poll.error && <p role="alert" className="pc-error">{poll.error}{page && poll.updatedAt ? ' · 保留 ' + dateLabel(poll.updatedAt / 1000) + ' 快照' : ''}</p>}
      {!advanced && opening && <p role="status">正在冻结批量预览…</p>}
      {!advanced && action.error && !pending && <p role="alert" className="pc-error">{action.error}</p>}
      {retryReceipt && <TaskReceipt context={context} id={retryReceipt.id} message="重试已接收。" open={showReceiptTask} />}
      {!page && !poll.error && <div className="pc-stack" role="status" aria-label="正在读取任务…">
        {Array.from({ length: 3 }, (_, i) => <Skeleton key={i} variant="row" />)}
      </div>}
      {!!list.length && <label className="pc-control cr5-select-page"><input type="checkbox" checked={list.every(row => selected.has(row.id))} onChange={selectPage} />选择本页</label>}
      {!!selected.size && <div className="pc-batch-strip pc-tools">
        <strong>已选 {selected.size} 条{selected.size > list.filter(t => selected.has(t.id)).length ? '（含其他页）' : ''}</strong>
        {(['pause', 'resume', 'retry', 'cancel', 'delete'] as const).map(op =>
          <button className="btn" type="button" key={op} disabled={action.busy || opening || (op === 'delete' && ![...selected.values()].some(row => terminal.has(row.status)))}
            onClick={() => batch('selected', op)}>{op === 'delete' ? '删除所选终态记录' : actions[op]}</button>)}
        <button className="btn pc-danger" type="button" disabled={action.busy || opening} onClick={() => batch('selected', 'delete', undefined, true)}>取消并删除任务记录</button>
        <button className="btn" type="button" onClick={() => setSelected(new Map())}>清空选择</button>
      </div>}
      {result && <section className="pc-panel pc-stack" aria-label="批量处理结果">
        <p role="status">已提交 {result.applied.length} · 实际停止 {result.stopped.length} · 跳过 {result.skipped.length} · 失败 {result.failed.length}</p>
        {!!result.retry_tasks?.length && <details><summary>查看重试回执</summary>
          <div className="pc-stack pc-inset">{result.retry_tasks.map(row => <TaskReceipt key={row.source_id}
            context={context} id={row.task_id} source={row.source_id} message="重试已接收。" open={showReceiptTask} />)}</div>
        </details>}
        {[...result.skipped, ...result.failed].map((row, index) => <p key={row.id + index} className="pc-wrap muted">
          {row.id} · {row.reason === 'version_mismatch' ? '任务版本冲突，请刷新后重新选择' : row.reason}
          {'committed' in row && 'stop_status' in row && row.stop_status === 'timeout' ? ' · ' + (row.committed === 'cancel' ? '取消已登记，仍在等待停止' : '暂停已登记，仍在等待停止') : ''}
        </p>)}
      </section>}
      <div className="pc-list">{list.map(task => <article className="pc-record pc-task" key={task.id}>
        <label className="pc-task-select">
          <input type="checkbox" checked={selected.has(task.id)} aria-label={'选择 ' + taskTitle(task)} onChange={() => toggle(task)} />
        </label>
        <div className="pc-stack pc-tight"><strong className="pc-wrap">{taskTitle(task)}</strong>
          <span className="small muted cr5-task-meta">{task.kind === 'author' ? '博主／追更' : '作品／合集'} · {dateLabel(task.updated_at || task.created_at)}</span>
          <TaskState task={task} /></div>
        <div className="cr5-task-actions">
        {task.allowed_actions?.includes('retry') && <button className="btn" type="button" disabled={action.busy} onClick={() => itemAction(task, 'retry')}>重试</button>}
        <details>
          <summary>操作</summary><div className="pc-tools pc-inset">
            <button className="btn" type="button" onClick={() => setDetailOverride({ route, id: task.id })}>查看详情</button>
            {(task.allowed_actions ?? []).filter(op => op !== 'retry').map(op => <button className="btn" type="button" disabled={action.busy} key={op}
              onClick={() => itemAction(task, op)}>{actions[op]}</button>)}
            <button className="btn pc-danger" type="button" disabled={action.busy} onClick={() => batch('selected', 'delete',
              new Map([[task.id, { id: task.id, version: task.row_version, status: task.status }]]), true)}>取消并删除任务记录</button>
          </div>
        </details>
        </div>
      </article>)}</div>
      {page && !list.length && <EmptyState title={Object.values(filter).some(Boolean) ? '没有符合筛选的任务' : '还没有任务'}
        action={group ? <button type="button" className="btn" onClick={clearFilters}>查看全部任务</button> : undefined} />}
      {page && <div className="pc-tools">
        <button className="btn" type="button" disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 50))}>上一页</button>
        <span className="muted">第 {Math.floor(offset / 50) + 1} 页 · 共 {page.total} 条</span>
        <button className="btn" type="button" disabled={page.next_offset == null} onClick={() => setOffset(page.next_offset ?? offset)}>下一页</button>
      </div>}
    </section>
    {detailId ? <TaskDetail key={detailId} id={detailId} context={context} close={() => setDetailOverride({ route })} />
      : detail && <Dialog title="任务详情" onClose={() => setDetailOverride({ route })}>
        <p role="alert" className="pc-error">任务编号无效，请返回原处查看回执。</p>
      </Dialog>}
    {pending && <Dialog title={pending.cancelDelete ? '取消并删除任务记录' : '核对批量范围'} onClose={() => { if (!action.busy) setPending(undefined); }}>
      <div className="pc-stack">
        <p>{pending.scope === 'global' ? '全局队列 · 不受筛选影响' : pending.scope === 'filter' ? '当前筛选条件的冻结快照' : '仅对明确选择的任务'} · {actions[pending.action]}</p>
        {pending.scope === 'global' && pending.action === 'resume' && <p>只解除 global，不改变其他暂停来源。</p>}
        {pending.items && <p>将处理 {pending.items.length} 条{pending.cancelDelete ? '，其中未结束 ' + pending.unfinished + ' 条' : pending.unfinished ? '，另有 ' + pending.unfinished + ' 条未结束记录不会删除' : ''}。不删已保存媒体或断点文件。</p>}
        {pending.preview && <p>命中 {pending.preview.total_matched} 条 · 可操作 {pending.preview.eligible_count} 条
          {pending.preview.truncated ? ' · 超过 1000 条，请缩小范围后重新预览。' : ' · 提交范围已冻结。'}</p>}
        {(pending.items ?? pending.preview?.items)?.length ? <details><summary>核对冻结编号与行版本</summary>
          <ol className="pc-preview-list">{(pending.items ?? pending.preview?.items)!.map(row => <li key={row.id}>{row.id} · v{row.version}</li>)}</ol>
        </details> : null}
        {action.error && <p role="alert" className="pc-error">{action.error}</p>}
        <button className="btn primary pc-fit" type="button" disabled={action.busy || Boolean(pending.preview && (pending.preview.truncated ||
          (!pending.preview.eligible_count && pending.scope !== 'global')))} onClick={() => commit(pending)}>确认提交</button>
      </div>
    </Dialog>}
  </>;
}

function TaskDetail({ id, context, close }: { id: string; context: FeatureContext; close(): void }) {
  const [task, setTask] = useState<Task>();
  const [missing, setMissing] = useState(false);
  const poll = usePoll(!missing, 12000, async signal => {
    try {
      const data = await context.apiClient.request<Task>('/api/tasks/v2/' + encodeURIComponent(id), { signal });
      if (!signal.aborted) setTask(data);
    } catch (e) {
      if (!(e instanceof ApiError) || e.status !== 404) throw e;
      if (!signal.aborted) setMissing(true);
    }
  }, [context.apiClient, id]);
  return <Dialog title="任务详情" onClose={close}>
    <div className="pc-stack">
      {missing ? <p role="alert" className="pc-error">这条任务已不存在，可能已被删除。关闭后可继续查看原列表。</p>
        : poll.error && <p role="alert" className="pc-error">{poll.error}</p>}
      {!missing && (task ? <><h3 className="pc-wrap">{taskTitle(task)}</h3><TaskState task={task} />
        <p className="pc-wrap muted">任务 {task.id} · 行版本 {task.row_version}</p>
        <p className="pc-wrap">{task.link}</p>
        {task.preview?.map((item, index) => <p className="pc-wrap muted" key={index}>{item.desc || item.nickname || item.type}{item.width && item.height ? ' · ' + item.width + ' × ' + item.height : ''}</p>)}
      </> : !poll.error && <p role="status">正在读取任务详情…</p>)}
    </div>
  </Dialog>;
}
