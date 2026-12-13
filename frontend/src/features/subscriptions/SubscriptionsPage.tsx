import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { section, toAuthorIdentity, toLocalWorkId } from '../contracts.ts';
import type { FeatureContext, PageSlotProps } from '../contracts.ts';
import { Dialog, Drawer, EmptyState, Icon, Skeleton } from '../../ui/index.ts';
import { dateLabel, errorText, useAction } from '../settings/shared.ts';
import { CommentBatch } from '../comments/CommentBatch.tsx';
import { TaskReceipt } from '../workbench/TaskReceipt.tsx';
import { FeedCard } from './FeedCard.tsx';
import { feedPath, findManagementAuthor, frequencies, frequencyOf, mergeFeed } from './model.ts';
import type { Author, CursorPage, FeedWork } from './model.ts';

const initialFeed = {
  scope: '', items: [] as FeedWork[], cursor: null as string | null,
  error: '', loading: true, refreshAvailable: false,
};

export function SubscriptionsPage(props: PageSlotProps<'subscriptions'>) {
  const { Header, context, route, active } = props;
  const api = context.apiClient;
  const management = route.query.tab === 'authors';
  const author = toAuthorIdentity(route.query.author_key ?? '') ?? '';
  const [authors, setAuthors] = useState<Author[]>([]);
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [registered, setRegistered] = useState<Author[]>([]);
  const [authorsError, setAuthorsError] = useState('');
  const [authorLoading, setAuthorLoading] = useState(true);
  const [watermarks, setWatermarks] = useState<Author[]>([]);
  const [watermarkError, setWatermarkError] = useState('');
  const [revision, refresh] = useState(0);
  const scope = author + ':' + revision;
  const [feed, setFeed] = useState(initialFeed);
  const currentFeed = useRef(feed);
  const { items, cursor, error: feedError, loading, refreshAvailable } = feed.scope === scope ? feed : initialFeed;
  function showFeed(value: typeof feed) {
    currentFeed.current = value;
    setFeed(value);
  }
  const [authorRevision, refreshAuthors] = useState(0);
  const [starred, setStarred] = useState(false);
  const [query, setQuery] = useState('');
  const request = useRef<AbortController | null>(null);
  const [watermarkCursor, setWatermarkCursor] = useState<string | null>(null);
  const [watermarkLoading, setWatermarkLoading] = useState(false);
  const watermarkRequest = useRef<AbortController | null>(null);
  const addedByFeed = items.flatMap(work => {
    const identity = toAuthorIdentity(work.author_key);
    return identity ? [[identity, work.author_name || identity] as const] : [];
  });
  const trustedAuthors = new Map([...addedByFeed, ...[...watermarks, ...registered].flatMap(item => {
    const identity = toAuthorIdentity(item.author_key ?? '');
    return identity ? [[identity, item.name || identity] as const] : [];
  })]);
  if (author && !trustedAuthors.has(author)) trustedAuthors.set(author, author);

  useEffect(() => {
    if (!active) return;
    const abort = new AbortController();
    setAuthorLoading(true);
    void api.request<Author[]>('/api/authors', { signal: abort.signal }).then(result => {
      if (!abort.signal.aborted) { setRegistered(result); setAuthors(result); setAuthorsError(''); }
    }).catch(e => { if (!abort.signal.aborted) setAuthorsError(errorText(e)); }).finally(() => {
      if (!abort.signal.aborted) setAuthorLoading(false);
    });
    return () => abort.abort();
  }, [api, active, authorRevision]);

  async function loadWatermarks(next?: string) {
    watermarkRequest.current?.abort();
    const abort = new AbortController();
    watermarkRequest.current = abort;
    setWatermarkLoading(true);
    try {
      const params = new URLSearchParams({ limit: '100' });
      if (next) params.set('cursor', next);
      const result = await api.request<CursorPage<Author>>('/api/subscriptions/authors?' + params, { signal: abort.signal });
      if (!abort.signal.aborted) {
        setWatermarks(previous => next ? [...previous, ...result.items] : result.items);
        setWatermarkCursor(result.next_cursor);
        setWatermarkError('');
      }
    } catch (e) {
      if (!abort.signal.aborted) setWatermarkError(errorText(e));
    } finally {
      if (!abort.signal.aborted) setWatermarkLoading(false);
    }
  }
  useEffect(() => {
    if (!active) return;
    void loadWatermarks();
    return () => { watermarkRequest.current?.abort(); };
  }, [api, active, authorRevision]);

  async function loadFeed(next?: string, background = false) {
    if (background && (document.visibilityState === 'hidden' || request.current)) return;
    request.current?.abort();
    const abort = new AbortController();
    request.current = abort;
    if (!background) showFeed({ ...currentFeed.current, loading: true });
    try {
      const page = await api.request<CursorPage<FeedWork>>(feedPath(author, next), { signal: abort.signal });
      if (abort.signal.aborted || currentFeed.current.scope !== scope) return;
      const before = currentFeed.current;
      if (page.has_more && (!page.next_cursor || page.next_cursor === next)) {
        throw new Error('分页游标没有推进，请重试。');
      }
      const verified = page.items.filter(work => toLocalWorkId(work.work_id) && toAuthorIdentity(work.author_key)
        && (!author || work.author_key === author));
      const priorIds = new Set(before.items.map(work => work.work_id));
      const overlap = background && verified.some(work => priorIds.has(work.work_id));
      if (background && before.items.length && page.has_more && !overlap) {
        // Joining disjoint windows can skip the works in between. Keep the current cursor until refresh.
        showFeed({ ...before, error: '', refreshAvailable: true });
        return;
      }
      showFeed({
        scope, loading: false, error: '', refreshAvailable: Boolean(next) && before.refreshAvailable,
        items: next ? mergeFeed(before.items, verified) : overlap ? mergeFeed(verified, before.items) : mergeFeed([], verified),
        cursor: overlap ? before.cursor : page.has_more ? page.next_cursor : null,
      });
    } catch (e) {
      if (!abort.signal.aborted && currentFeed.current.scope === scope) {
        showFeed({ ...currentFeed.current, loading: false, error: errorText(e) });
      }
    } finally {
      if (request.current === abort) request.current = null;
    }
  }
  useEffect(() => {
    if (!active || management) return;
    request.current = null;
    const before = currentFeed.current;
    const retain = before.scope === scope && before.items.length > 0 && props.returnAnchor?.queryKey === feedPath(author);
    showFeed(retain ? { ...before, loading: false } : { ...initialFeed, scope });
    void loadFeed(undefined, retain);
    const timer = setInterval(() => void loadFeed(undefined, true), 30000);
    return () => { request.current?.abort(); clearInterval(timer); };
  }, [api, active, management, author, revision]);

  const anchor = props.returnAnchor;
  useLayoutEffect(() => {
    if (active && !management && anchor && items.some(row => row.work_id === anchor.localWorkId)) {
      props.restoreAnchor(anchor);
      props.acknowledgeReturnAnchor(anchor);
    }
  }, [active, anchor, items, management]);

  const select = (tab: string, key = author) => context.navigate(section('subscriptions', {
    ...(tab === 'authors' ? { tab } : {}), ...(key ? { author_key: key } : {}),
  }));
  const play = (work: FeedWork) => {
    const id = toLocalWorkId(work.work_id);
    if (!id) return;
    const card = props.viewportRef.current?.querySelector<HTMLElement>('[data-work-id="' + id + '"]');
    const backAnchor = card && props.captureAnchor({
      card, localWorkId: id, queryKey: feedPath(author), filters: author ? { author_key: author } : {}, cursor, focusKey: 'play',
      nearbyWorkIds: items.slice(Math.max(0, items.indexOf(work) - 1), items.indexOf(work) + 2)
        .map(row => toLocalWorkId(row.work_id)).filter((value): value is NonNullable<typeof value> => value !== undefined && value !== id),
    });
    context.openPlayer(id, { route, queryKey: feedPath(author), anchor: backAnchor ?? undefined, workIds: items.flatMap(row => {
      const local = toLocalWorkId(row.work_id); return local ? [local] : [];
    }), nextCursor: cursor });
  };
  const changed = () => refreshAuthors(n => n + 1);
  const verified = new Map(watermarks.map(row => [row.id, row.author_key]));
  const located = management ? findManagementAuthor(route.query, authors, verified) : undefined;
  const needsRegistration = !located && !authorLoading && !authorsError && Boolean(author || route.query.author_id);
  const suggestedUrl = needsRegistration && author.startsWith('sec_uid:') ? 'https://www.douyin.com/user/' + author.slice(8) : undefined;
  const visible = authors.filter(a => a.id === located?.id || ((!starred || a.starred) &&
    (!query.trim() || (a.name + ' ' + a.url).toLowerCase().includes(query.trim().toLowerCase()))));
  return <>
    <Header title="订阅" />
    <section className={'pc-page pc-stack cr5-subscription' + (management ? ' cr5-subscription--manage' : '')}>
      <div className="pc-segments pc-segments--subscription" role="group" aria-label="订阅视图">
        <button type="button" className="chip" aria-pressed={!management} onClick={() => select('feed')}>新作品</button>
        <button type="button" className="chip" aria-pressed={management} onClick={() => select('authors')}>博主管理</button>
      </div>
      {management ? <>
        {needsRegistration && <p className="muted">尚未找到对应的博主登记，可在下方添加。</p>}
        <AddAuthor key={author} context={context} changed={changed} suggestedUrl={suggestedUrl} />
        <div className="pc-tools">
          <input className="field" aria-label="搜索已登记博主" placeholder="搜索已登记博主" value={query} onChange={e => setQuery(e.target.value)} />
          <button className="chip" type="button" aria-pressed={starred} onClick={() => setStarred(!starred)}>仅星标</button>
          <button className="btn" type="button" onClick={changed}>刷新博主</button>
        </div>
        {authorsError && <p role="alert" className="pc-error">{authorsError}</p>}
        {watermarkError && <p className="muted">收藏博主的确认身份暂不可用 · {watermarkError}</p>}
        {authorLoading && <p role="status">正在读取已登记博主…</p>}
        <div className="pc-list">{visible.map(item => <AuthorRow key={item.id} author={item}
          identity={item.author_key ?? verified.get(item.id)} located={active && item.id === located?.id}
          context={context} changed={changed} />)}</div>
        {!visible.length && !authorsError && !authorLoading && <EmptyState title={query || starred ? '没有匹配的博主' : '还没有登记博主'}
          action={query || starred ? <button type="button" className="btn" onClick={() => {
            setQuery(''); setStarred(false);
          }}>清除筛选</button> : undefined} />}
        <CommentBatch context={context} active={active} />
      </> : <>
        <div className="pc-tools cr5-subscription-filter">
          <button type="button" className="btn ell" aria-haspopup="dialog" onClick={() => setFiltersOpen(true)}>
            筛选 · {(author && trustedAuthors.get(author)) || '全部作者'}
          </button>
          <button className="btn" type="button" disabled={loading} onClick={() => refresh(n => n + 1)}>刷新</button>
        </div>
        {filtersOpen && <Drawer title="筛选订阅作品" onClose={() => setFiltersOpen(false)}>
          <div className="pc-stack">
            <select aria-label="筛选已确认作者" className="select" value={author} onChange={e => {
              setFiltersOpen(false); select('feed', e.target.value);
            }}>
              <option value="">全部已确认作者</option>
              {[...trustedAuthors].map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select>
            {watermarkCursor && <button className="btn" type="button" disabled={watermarkLoading} onClick={() => void loadWatermarks(watermarkCursor)}>加载更多作者筛选项</button>}
            {watermarkError && <p role="alert" className="pc-error">{watermarkError}</p>}
            <p className="muted">按本站入库时间排列，只包含已确认的订阅作品。</p>
          </div>
        </Drawer>}
        {feedError && <p role="alert" className="pc-error">{feedError}</p>}
        {loading && (items.length ? <p role="status">正在读取订阅新作品…</p>
          : <div className="pc-feed" role="status" aria-label="正在读取订阅新作品…">
            {Array.from({ length: 6 }, (_, i) => <Skeleton key={i} variant="card" />)}
          </div>)}
        {refreshAvailable && <p role="status" className="muted">有更新，刷新后从最新作品开始。</p>}
        {!!items.length && <div className="pc-feed">{items.map(work => <FeedCard key={work.work_id} work={work} api={api}
          manager={context.media} generation={context.authGeneration}
          active={active} root={props.viewportRef.current} play={() => play(work)} />)}</div>}
        {!items.length && !loading && !feedError && <EmptyState title="暂时没有已确认的新作品" detail="任务完成或手动补齐不会计入订阅动态。" />}
        {cursor && <button type="button" className="btn pc-fit" disabled={loading} onClick={() => void loadFeed(cursor)}>加载更多作品</button>}
      </>}
    </section>
  </>;
}

function AddAuthor({ context, changed, suggestedUrl }: { context: FeatureContext; changed(): void; suggestedUrl?: string }) {
  const [editedUrl, setUrl] = useState<string>();
  const url = editedUrl ?? suggestedUrl ?? '';
  const [frequency, setFrequency] = useState('once');
  const [receipt, setReceipt] = useState<{ id?: unknown; message: string }>();
  const action = useAction();
  function submit(e: FormEvent) {
    e.preventDefault();
    if (!url.trim()) return;
    void action.run(async signal => {
      setReceipt(undefined);
      const author = await context.apiClient.request<Author>('/api/authors', { method: 'POST', body: { url: url.trim(), frequency } });
      if (!signal.aborted) { setUrl(''); changed(); }
      // Keep the existing registration + first check sequence even if the form unmounts.
      const result = await context.apiClient.request<{ id?: unknown }>('/api/authors/' + encodeURIComponent(author.id) + '/check', { method: 'POST' });
      if (signal.aborted) return;
      changed();
      setReceipt({ id: result?.id, message: frequency === 'once' ? '博主已登记，检查已接收。' : '订阅已保存，首次检查已接收。' });
    });
  }
  return <form className="pc-panel pc-stack" onSubmit={submit}>
    <h2>添加订阅博主</h2>
    <div className="pc-tools">
      <input className="field pc-flex" required aria-label="博主分享链接或主页链接" placeholder="粘贴博主分享链接或主页链接" value={url} onChange={e => setUrl(e.target.value)} maxLength={2000} />
      <select className="select" aria-label="新增博主的检查周期" value={frequency} onChange={e => setFrequency(e.target.value)}>
        {frequencies.map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select>
      <button className="btn primary" disabled={action.busy}>添加博主</button>
    </div>
    {receipt && <TaskReceipt context={context} id={receipt.id} message={receipt.message} />}
    {action.error && <p className="pc-error" role="alert">{action.error}</p>}
  </form>;
}
function AuthorRow({ author, identity, located, context, changed }: {
  author: Author; identity?: string | null; located: boolean; context: FeatureContext; changed(): void;
}) {
  const [confirm, setConfirm] = useState(false);
  const [batch, setBatch] = useState(false);
  const [checkReceipt, setCheckReceipt] = useState<{ id?: unknown }>();
  const summary = useRef<HTMLElement>(null);
  const action = useAction();
  useEffect(() => {
    if (!located) return;
    summary.current?.scrollIntoView({ block: 'center' });
    summary.current?.focus({ preventScroll: true });
  }, [located]);
  const key = toAuthorIdentity(identity ?? '');
  const path = '/api/authors/' + encodeURIComponent(author.id);
  const patch = (body: object) => void action.run(async () => {
    await context.apiClient.request(path, { method: 'PATCH', body }); changed();
  });
  return <article className="pc-record pc-stack">
    <div className="pc-tools">
      {key ? <button type="button" className="pc-text-button" onClick={() => context.navigate({ name: 'author', authorKey: key, query: {} })}>{author.name || '未命名博主'}</button>
        : <strong>{author.name || '博主身份待确认'}</strong>}
      <span className="pc-tag">{author.enabled ? '追更中' : '仅一次 · 未定期追更'}</span>
      <button type="button" className="chip" aria-pressed={author.starred} disabled={action.busy} onClick={() => patch({ starred: !author.starred })}>星标</button>
      <button type="button" className="chip" aria-pressed={author.favorite} disabled={action.busy} onClick={() => patch({ favorite: !author.favorite })}>收藏</button>
    </div>
    <p className="muted">最近检查 {dateLabel(author.last_checked)} · 下次检查 {author.enabled ? dateLabel(author.next_check) : '无定期检查'}</p>
    {author.last_error ? <p className="pc-error">{author.last_error}</p> : author.last_result && <p className="muted">{author.last_result}</p>}
    <details open={located || undefined}>
      <summary ref={summary}>管理博主</summary>
      <div className="pc-tools pc-inset">
        <label className="pc-control">订阅周期 <select className="select" value={frequencyOf(author)} disabled={action.busy} onChange={e => patch({ frequency: e.target.value })}>
          {frequencies.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          {frequencyOf(author) === 'custom' && <option value="custom">既有周期 · {author.interval_minutes} 分钟</option>}
        </select></label>
        <button className="btn" type="button" disabled={action.busy} onClick={() => patch({ enabled: !author.enabled })}>{author.enabled ? '暂停追更' : '启用原周期'}</button>
        <button className="btn" type="button" disabled={action.busy} onClick={() => void action.run(async signal => {
          setCheckReceipt(undefined);
          const result = await context.apiClient.request<{ id?: unknown }>(path + '/check', { method: 'POST', signal });
          if (signal.aborted) return;
          changed();
          setCheckReceipt({ id: result?.id });
        })}>立即检查补齐</button>
        <button className="btn" type="button" onClick={() => context.navigate(section('workbench', { author_id: author.id }))}>查看任务</button>
        <button className="btn" type="button" onClick={() => setBatch(true)}>批量补评</button>
        <button className="btn pc-danger" type="button" onClick={() => setConfirm(true)}>删除博主登记</button>
      </div>
    </details>
    {checkReceipt && <TaskReceipt context={context} id={checkReceipt.id} message="检查已接收。" />}
    {action.error && <p role="alert" className="pc-error">{action.error}</p>}
    {confirm && <Dialog title="删除博主登记" onClose={() => { if (!action.busy) setConfirm(false); }}>
      <div className="pc-stack"><p>移除该博主的登记和追更设置，不删除本地媒体。</p>
        {action.error && <p role="alert" className="pc-error">{action.error}</p>}
        <button type="button" className="btn primary pc-fit" disabled={action.busy} onClick={() => void action.run(async () => {
          await context.apiClient.request(path, { method: 'DELETE' }); setConfirm(false); changed();
        })}>确认删除登记</button></div>
    </Dialog>}
    {batch && <Dialog title="补全博主离线评论" onClose={() => setBatch(false)}><CommentBatch context={context} author={author} /></Dialog>}
  </article>;
}
