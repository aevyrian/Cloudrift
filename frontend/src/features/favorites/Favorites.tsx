
import { useCallback, useEffect, useRef, useState } from 'react';
import { section, toAuthorIdentity, toLocalWorkId } from '../contracts.ts';
import type { FeatureContext, PageSlotProps } from '../contracts.ts';
import { Dialog, EmptyState, Icon, IconButton, Skeleton } from '../../ui/index.ts';
import { Gallery } from '../library/Gallery.tsx';
import { errorText } from '../library/model.ts';
import type { CursorPage, GalleryWork } from '../library/model.ts';
import { useCursorList } from '../library/useCursorList.ts';
import { authorKeyFromProfile, optimisticChange } from './model.ts';
import type { FavoriteAuthor, FavoriteTag } from './model.ts';
import { updateWorkFavorite } from './workState.ts';
import './favorites.css';

interface TagPicker { work: GalleryWork; }
const emptyExclusions = new Set<string>();

export function FavoritesPage(page: PageSlotProps<'favorites'>) {
  const { context, route, active } = page;
  const isPeople = route.query.tab === 'authors';
  const tag = route.query.tag;
  const [editing, setEditing] = useState<TagPicker>();
  const [tags, setTags] = useState<FavoriteTag[]>([]);
  const [tagError, setTagError] = useState('');
  const [revision, refresh] = useState(0);
  const [exclusions, setExclusions] = useState<ReadonlyMap<string, ReadonlySet<string>>>(new Map());
  const [knownTags, setKnownTags] = useState<ReadonlyMap<string, string[]>>(new Map());
  const api = context.apiClient;
  useEffect(() => {
    if (!active || isPeople) return;
    const controller = new AbortController();
    void api.request<{ tags: FavoriteTag[] }>('/api/favorites/tags', { signal: controller.signal }).then(result => {
      if (!controller.signal.aborted) { setTags(result.tags); setTagError(''); }
    }, error => { if (!controller.signal.aborted) setTagError(errorText(error)); });
    return () => controller.abort();
  }, [active, isPeople, api, revision, context.authGeneration]);

  const noteTags = (work: GalleryWork, next: string[], previous: string[]) => {
    setKnownTags(prior => new Map(prior).set(work.id, next));
    setExclusions(prior => {
      const result = new Map(prior);
      for (const label of new Set([...next, ...previous])) {
        const ids = new Set(result.get(label));
        if (next.includes(label)) ids.delete(work.id);
        else ids.add(work.id);
        result.set(label, ids);
      }
      return result;
    });
  };
  return <>
    <page.Header title="收藏" />
    <div className="b-gallery-tools" aria-label="收藏类别">
      <button className="chip" type="button" aria-pressed={!isPeople} onClick={() => context.navigate(section('favorites'))}>作品</button>
      <button className="chip" type="button" aria-pressed={isPeople}
        onClick={() => context.navigate(section('favorites', { tab: 'authors' }))}>博主</button>
    </div>
    {isPeople ? <FavoritePeople page={page} /> : <Gallery page={page} favorites tag={tag} excluded={tag ? exclusions.get(tag) ?? emptyExclusions : undefined}
      toolbar={<>
        <select className="select" aria-label="按收藏标签筛选" value={tag ?? ''} onChange={event => {
          context.navigate(section('favorites', event.target.value ? { tag: event.target.value } : {}), { replace: true });
        }}>
          <option value="">全部标签</option>
          {tag && !tags.some(item => item.tag === tag) && <option value={tag}>{tag}</option>}
          {tags.map(item => <option key={item.tag} value={item.tag}>{item.tag}（{item.count}）</option>)}
        </select>
        {tag && <span className="small muted">按原收藏顺序逐页筛选</span>}
        {tagError && <><span role="alert" className="b-inline-error">{tagError}</span>
          <button className="btn" type="button" onClick={() => refresh(n => n + 1)}>重读标签</button></>}
      </>}
      renderAction={work => <IconButton label="管理作品收藏与标签" icon="gear" className="b-fav-tile-action"
        disabled={!toLocalWorkId(work.id)} onClick={() => setEditing({ work })} />} />}
    {editing && <WorkCollection key={editing.work.id} context={context} work={editing.work} cached={knownTags.get(editing.work.id)}
      onTags={(next, previous) => noteTags(editing.work, next, previous)}
      onChanged={() => refresh(n => n + 1)} onClose={() => setEditing(undefined)} />}
  </>;
}

function WorkCollection({ context, work, cached, onTags, onChanged, onClose }: {
  context: FeatureContext; work: GalleryWork; cached?: string[];
  onTags: (next: string[], previous: string[]) => void; onChanged: () => void; onClose: () => void;
}) {
  const [tags, setTags] = useState(cached);
  const [ready, setReady] = useState(false);
  const [name, setName] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  const busy = useRef(false);
  const api = context.apiClient;
  const path = '/api/works/' + encodeURIComponent(work.id) + '/tags';
  useEffect(() => {
    const request = new AbortController();
    void api.request<{ tags: string[] }>(path, { signal: request.signal }).then(
      result => { if (!request.signal.aborted && !busy.current) { setTags(result.tags); setReady(true); setError(''); } },
      error => { if (!request.signal.aborted) setError(errorText(error)); },
    );
    return () => request.abort();
  }, [path, api, revision, context.authGeneration]);

  const change = async (next: string[]) => {
    if (!tags || !ready || busy.current) return;
    busy.current = true;
    setSaving(true); setError('');
    const original = tags;
    try {
      await optimisticChange(original, next, value => {
        if (api.authGeneration() !== context.authGeneration) return;
        setTags(value);
        onTags(value, [...original, ...next]);
      }, async () => {
        const result = await api.request<{ tags: string[] }>(path, { method: 'PUT', body: { tags: next } });
        return result.tags;
      });
      setName(''); onChanged();
    } catch (error) { setError(errorText(error)); }
    finally { busy.current = false; setSaving(false); }
  };
  return <Dialog title="管理作品收藏" onClose={() => { if (!saving) onClose(); }}>
    <div className="b-compact-form">
      <strong>{work.title || '未命名作品'}</strong>
      {tags ? <><div className="row wrap" aria-label="现有标签">
        {tags.length === 0 && <span className="muted">暂无标签</span>}
        {tags.map(tag => <button type="button" key={tag} className="chip" aria-label={'移除标签 ' + tag} disabled={saving || !ready}
          onClick={() => void change(tags.filter(value => value !== tag))}>{tag}<Icon name="close" /></button>)}
      </div>
      <form className="row wrap" onSubmit={event => {
        event.preventDefault();
        const tag = name.trim();
        if (tag && !tags.includes(tag)) void change([...tags, tag]);
      }}>
        <input className="field" aria-label="新收藏标签" placeholder="输入新标签" value={name} maxLength={64}
          onChange={event => setName(event.target.value)} />
        <button type="submit" className="btn primary" disabled={saving || !ready || !name.trim() || tags.includes(name.trim()) || tags.length >= 100}>添加标签</button>
      </form></> : error ? <button className="btn" type="button" onClick={() => setRevision(n => n + 1)}>重试读取标签</button>
        : <p role="status">正在读取标签…</p>}
      {error && tags && !ready && <button className="btn" type="button" onClick={() => setRevision(n => n + 1)}>重试读取标签</button>}
      {error && <p className="b-inline-error" role="alert">{error}</p>}
      <div className="row">
        <button type="button" className="btn" disabled={saving} onClick={async () => {
          if (busy.current) return;
          busy.current = true;
          setSaving(true); setError('');
          try { await updateWorkFavorite(context, work.id, true, false); onChanged(); onClose(); }
          catch (error) { setError(errorText(error)); }
          finally { busy.current = false; setSaving(false); }
        }}>取消收藏作品</button>
      </div>
    </div>
  </Dialog>;
}

function FavoritePeople({ page }: { page: PageSlotProps<'favorites'> }) {
  const { context, active } = page;
  const api = context.apiClient;
  const [add, setAdd] = useState(false);
  const [url, setUrl] = useState('');
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState('');
  const [revision, setRevision] = useState(0);
  const [starred, setStarred] = useState(false);
  const [hidden, setHidden] = useState(() => new Set<string>());
  const [picked, setPicked] = useState<FavoriteAuthor>();
  const key = JSON.stringify([context.authGeneration, starred, revision]);
  const identify = useCallback((item: FavoriteAuthor) => item.id, []);
  const fetchPage = useCallback((cursor: string | null, signal: AbortSignal) => {
    const query = new URLSearchParams({ limit: '40' });
    if (starred) query.set('starred', 'true');
    if (cursor) query.set('cursor', cursor);
    return api.request<CursorPage<FavoriteAuthor>>('/api/subscriptions/authors?' + query, { signal });
  }, [api, starred]);
  const { state, load } = useCursorList(key, active, fetchPage, identify);
  const authors = state.items.filter(author => !hidden.has(author.id));
  const close = () => { if (!busy) { setAdd(false); setPicked(undefined); setFailure(''); } };
  const platformKey = picked && authorKeyFromProfile(picked.url);

  return <>
    <div className="b-gallery-tools">
      <button type="button" className="btn primary" onClick={() => { setFailure(''); setAdd(true); }}>添加收藏博主</button>
      <label className="b-check"><input type="checkbox" checked={starred} onChange={event => setStarred(event.target.checked)} />仅星标</label>
    </div>
    <div className="b-list">
      {authors.map(author => {
        const identity = toAuthorIdentity(author.author_key ?? '');
        return <article className="b-list-line" key={author.id}>
          <span className="b-avatar" aria-hidden="true">{Array.from(author.name || '博')[0]}</span>
          <div className="grow">
            {identity ? <button type="button" className="b-author-link" onClick={() => context.navigate({ name: 'author', authorKey: identity, query: {} })}>
              {author.name || identity}</button> : <h3>{author.name || '身份待核实'}</h3>}
            <p className="small muted">已收藏 · {author.starred ? '已星标' : '未星标'} · {author.enabled ? '追更中' : '未开启追更'}</p>
          </div>
          <IconButton label="管理收藏博主" icon="gear" onClick={() => { setFailure(''); setPicked(author); }} />
        </article>;
      })}
      {!state.started && !state.error && <Skeleton variant="row" label="正在加载收藏博主" />}
      {state.pageState === 'end' && !authors.length && <EmptyState title={starred ? '暂无星标收藏博主' : '还没有收藏博主'} />}
    </div>
    <div className="b-list-tail">
      {Boolean(state.error) && <p role="alert">{errorText(state.error)}</p>}
      {state.loading && state.started && <span role="status">正在加载博主…</span>}
      {!state.loading && (state.cursor || Boolean(state.error)) &&
        <button className="btn" type="button" onClick={() => void load()}>{state.error ? '重试' : '加载更多博主'}</button>}
    </div>
    {add && <Dialog title="添加收藏博主" onClose={close}>
      <form className="b-compact-form" onSubmit={async event => {
        event.preventDefault();
        if (busy || !url.trim()) return;
        setBusy(true); setFailure('');
        try {
          const author = await api.request<FavoriteAuthor>('/api/authors', {
            method: 'POST', body: { url: url.trim(), favorite: true, enabled: false },
          });
          setHidden(prior => { const next = new Set(prior); next.delete(author.id); return next; });
          setStarred(false);
          setRevision(n => n + 1);
          setAdd(false); setUrl('');
          context.showToast({ message: '已收藏博主，未更改追更状态。', tone: 'success' });
        } catch (error) { setFailure(errorText(error)); }
        finally { setBusy(false); }
      }}>
        <label>抖音博主主页或分享链接<input className="field" required value={url} maxLength={2000}
          onChange={event => setUrl(event.target.value)} /></label>
        <p className="muted small">收藏和星标、定期追更独立。添加收藏不会开启追更。</p>
        {failure && <p role="alert" className="b-inline-error">{failure}</p>}
        <div className="row"><button className="btn primary" type="submit" disabled={busy}>{busy ? '添加中…' : '收藏博主'}</button></div>
      </form>
    </Dialog>}
    {picked && <Dialog title="管理收藏博主" onClose={close}>
      <div className="b-compact-form">
        <strong>{picked.name || '未命名博主'}</strong>
        {failure && <p role="alert" className="b-inline-error">{failure}</p>}
        <div className="row wrap">
          <button className="btn" type="button" disabled={busy} onClick={async () => {
            setBusy(true); setFailure('');
            try {
              await api.request('/api/authors/' + encodeURIComponent(picked.id), { method: 'PATCH', body: { favorite: false } });
              setHidden(prior => new Set(prior).add(picked.id)); setPicked(undefined);
            } catch (error) { setFailure(errorText(error)); }
            finally { setBusy(false); }
          }}>取消收藏博主</button>
          <button className="btn" type="button" disabled={busy} onClick={() => {
            const key = toAuthorIdentity(picked.author_key ?? '');
            context.navigate(section('subscriptions', { tab: 'authors', author_id: picked.id, ...(key ? { author_key: key } : {}) }));
          }}>管理追更和星标</button>
          {platformKey && <a className="btn" href={'https://www.douyin.com/user/' + encodeURIComponent(platformKey.slice(8))}
            target="_blank" rel="noreferrer">打开抖音主页</a>}
        </div>
      </div>
    </Dialog>}
  </>;
}
