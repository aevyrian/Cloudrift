
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { section, routeHref, toAuthorIdentity, toLocalWorkId } from '../contracts.ts';
import type { AuthorIdentity, FeatureContext, PageSlotProps } from '../contracts.ts';
import { Drawer, EmptyState, Icon, Skeleton } from '../../ui/index.ts';
import { restoreSourceAnchor } from '../player/model.ts';
import { useFavoriteOverrides } from '../favorites/workState.ts';
import { fetchGalleryPage } from './catalog.ts';
import { byWorkId, errorText, galleryQuery, pageHint, usableIds } from './model.ts';
import type { GalleryWork } from './model.ts';
import { Cover, useNearViewport } from './visual.tsx';
import { useCursorList } from './useCursorList.ts';
import { GridSpacer, useGridWindow } from './Window.tsx';
import './gallery.css';

export function goToAuthor(context: FeatureContext, rawId: string, rawAuthorKey?: string | null) {
  const authorKey = toAuthorIdentity(rawAuthorKey ?? '');
  const unresolvedWorkId = toLocalWorkId(rawId);
  if (authorKey) context.navigate({ name: 'author', authorKey, query: {} });
  else if (unresolvedWorkId) context.navigate({ name: 'author', unresolvedWorkId, query: {} });
}

export function Gallery({ page, authorKey, favorites = false, tag, toolbar, renderAction, excluded, showStart, indexPendingHelp }: {
  page: PageSlotProps;
  authorKey?: AuthorIdentity;
  favorites?: boolean;
  tag?: string;
  toolbar?: ReactNode;
  renderAction?: (work: GalleryWork) => ReactNode;
  excluded?: ReadonlySet<string>;
  showStart?: boolean;
  indexPendingHelp?: ReactNode;
}) {
  const { route, context, viewportRef, active, returnAnchor, restoreAnchor, acknowledgeReturnAnchor, captureAnchor } = page;
  const query = useMemo(() => galleryQuery(route.query, authorKey, favorites), [route.query, authorKey, favorites]);
  const key = JSON.stringify([context.authGeneration, query, tag ?? '']);
  const fetchPage = useCallback((cursor: string | null, signal: AbortSignal) =>
    fetchGalleryPage(context.apiClient, query, cursor, signal, tag), [context.apiClient, query, tag]);
  const { state, load } = useCursorList(key, active, fetchPage, byWorkId);
  const override = useFavoriteOverrides(context);
  const works = useMemo(() => state.items.filter(work => !excluded?.has(work.id)
    && (!query.favorite || (override.get(work.id)?.favorite ?? work.favorite))), [state.items, excluded, override, query.favorite]);
  const ids = useMemo(() => usableIds(works), [works]);
  const wall = useRef<HTMLDivElement>(null);
  const anchorCandidates = returnAnchor?.queryKey === key
    ? [returnAnchor.localWorkId, ...returnAnchor.nearbyWorkIds ?? []] : [];
  const target = anchorCandidates.map(id => works.findIndex(work => work.id === id)).find(index => index >= 0) ?? -1;
  const window = useGridWindow(wall, viewportRef, active, works.length, target, returnAnchor?.viewportOffset ?? 0, key);
  const targetRendered = target >= window.start && target < window.end;
  const sentinel = useRef<HTMLDivElement>(null);
  const near = useNearViewport(sentinel, viewportRef.current, active, '440px 0px');
  const auto = useRef({ key, pendingRetries: 0 });
  const recovered = useRef<{ anchor?: typeof returnAnchor; loads: number }>({ loads: 0 });
  const previousKey = useRef(key);

  useLayoutEffect(() => {
    if (previousKey.current !== key && active && viewportRef.current && !returnAnchor) viewportRef.current.scrollTop = 0;
    previousKey.current = key;
  }, [key, active, viewportRef, returnAnchor]);

  useLayoutEffect(() => {
    if (!returnAnchor || returnAnchor.queryKey !== key || !active) return;
    if (recovered.current.anchor !== returnAnchor) recovered.current = { anchor: returnAnchor, loads: 0 };
    const exact = ids.includes(returnAnchor.localWorkId);
    const needsPage = !exact && state.started && !state.error && state.pageState !== 'end'
      && state.page <= (returnAnchor.page ?? 0) && recovered.current.loads < 8;
    if (needsPage && state.pageState !== 'index_pending' && !state.loading) {
      recovered.current.loads++;
      void load();
      return;
    }
    if (target >= 0 && !targetRendered) return;
    restoreSourceAnchor({
      anchor: returnAnchor, active, ready: exact ? targetRendered : (state.started && !state.loading && !needsPage) || Boolean(state.error),
      restore: restoreAnchor, acknowledge: acknowledgeReturnAnchor,
    });
  }, [returnAnchor, key, ids, active, state, restoreAnchor, acknowledgeReturnAnchor, load, target, targetRendered]);

  useEffect(() => {
    if (auto.current.key !== key) auto.current = { key, pendingRetries: 0 };
    if (!active || !near || !state.started || state.loading || state.error || state.pageState === 'end') return;
    const pending = state.pageState === 'index_pending' || state.pageState === 'scan_pending' || Boolean(tag);
    if (pending && auto.current.pendingRetries >= 3) return;
    const delay = state.pageState === 'index_pending' ? Math.min(8000, 1000 * 2 ** auto.current.pendingRetries)
      : pending ? 350 : 0;
    const timer = setTimeout(() => {
      if (pending) auto.current.pendingRetries++;
      void load();
    }, delay);
    return () => clearTimeout(timer);
  }, [active, near, key, state, load, tag]);

  const play = (work: GalleryWork, card: HTMLElement | null, startFullscreen = false) => {
    const id = toLocalWorkId(work.id);
    if (!id || !card) return;
    const i = ids.indexOf(id);
    const anchor = captureAnchor({
      card, localWorkId: id, queryKey: key, filters: { ...route.query }, cursor: state.cursor, page: state.page,
      focusKey: 'play', nearbyWorkIds: ids.slice(Math.max(0, i - 4), i).reverse().concat(ids.slice(i + 1, i + 5)),
    });
    context.openPlayer(id, { route, anchor, queryKey: key, workIds: ids, nextCursor: state.cursor, startFullscreen });
  };

  const resetFilters = !authorKey && !favorites && Object.keys(route.query).length > 0
    ? <button className="btn" type="button" onClick={() => context.navigate(section('library'))}>清除筛选</button> : undefined;
  const first = works.find(work => toLocalWorkId(work.id));
  return <div className={'b-gallery' + (route.name === 'library' ? ' cr5-library' : '')}>
    {(toolbar || (showStart && first)) && <div className="b-gallery-tools">
      {toolbar}
      {showStart && first && <button className="btn primary" type="button" onClick={() => {
        play(first, viewportRef.current?.querySelector<HTMLElement>('[data-work-id="' + first.id + '"]') ?? null, true);
      }}>从头连播</button>}
    </div>}
    {works.length > 0 && <div className="b-wall" ref={wall}>
      <GridSpacer rows={window.skippedBefore} />
      <div className="b-gallery-grid b-window-grid" aria-label="作品封面">
      {works.slice(window.start, window.end).map(work => <article className="b-tile" key={work.id} data-work-id={work.id}>
        <button type="button" className="b-tile-watch" data-focus-key="play" disabled={!toLocalWorkId(work.id)}
          aria-label={work.title || '未命名作品'} title={work.title || '未命名作品'} onClick={event => play(work, event.currentTarget.closest('article'))}>
          <Cover work={work} context={context} root={viewportRef.current} active={active} />
          <span className="b-tile-title ell">{work.title || '未命名作品'}</span>
        </button>
        <div className="b-tile-sub">
          <button type="button" className="b-tile-author ell" disabled={!toLocalWorkId(work.id)}
            aria-label={work.author_name || '身份待核实'} title={work.author_name || '身份待核实'} onClick={() => goToAuthor(context, work.id, work.author_key)}>
            <Icon name="people" /><span>{work.author_name ? '@' + work.author_name : '身份待核实'}</span>
          </button>
          {renderAction?.(work)}
        </div>
      </article>)}
      </div>
      <GridSpacer rows={window.skippedAfter} />
    </div>}
    {!state.started && !state.error && <div className="b-gallery-grid" role="status" aria-label="正在加载作品">
      {Array.from({ length: 9 }, (_, i) => <Skeleton key={i} variant="card" />)}
    </div>}
    {!works.length && state.pageState === 'end' && <EmptyState title={favorites ? '没有匹配的收藏作品' : '没有匹配的作品'} action={resetFilters} />}
    <div className="b-list-tail" ref={sentinel}>
      {state.error ? <><p role="alert">{errorText(state.error)}</p><button type="button" className="btn" onClick={() => void load()}>重试</button></>
        : <>{state.loading && state.started && <span role="status">正在加载…</span>}
          {!state.loading && (works.length > 0 || state.pageState !== 'end') && pageHint(state.pageState) &&
            <span role="status">{pageHint(state.pageState)}</span>}
          {!state.loading && state.pageState && state.pageState !== 'end' && <button className="btn" type="button" onClick={() => {
            auto.current.pendingRetries = 0;
            void load();
          }}>{state.pageState === 'more' ? '加载更多' : '继续检索'}</button>}</>}
      {!state.error && state.pageState === 'index_pending' && indexPendingHelp}
    </div>
  </div>;
}

function SearchFilters({ page }: { page: PageSlotProps<'library'> }) {
  const query = page.route.query;
  const filtered = Boolean(query.favorite || query.sort || query.media_type);
  const [filterOpen, setFilterOpen] = useState(false);
  const [draft, setDraft] = useState(query.q ?? '');
  useEffect(() => setDraft(query.q ?? ''), [query.q]);
  const set = (key: string, value: string) => {
    const next = { ...query };
    if (value) next[key] = value;
    else delete next[key];
    page.context.navigate(section('library', next), { replace: true });
  };
  return <div className="b-filters">
    <form className="b-search" role="search" onSubmit={event => { event.preventDefault(); set('q', draft.trim()); }}>
      <Icon name="search" />
      <input type="search" className="field" aria-label="搜索作品或博主" placeholder="标题、博主、作品号或抖音链接"
        maxLength={200} value={draft} onChange={event => setDraft(event.target.value)} />
      <button type="submit" className="btn">搜索</button>
    </form>
    <button type="button" className="btn cr5-library-filter" aria-haspopup="dialog" aria-expanded={filterOpen}
      data-filtered={filtered} onClick={() => setFilterOpen(true)}><Icon name="filter" />{filtered ? '已筛选' : '筛选'}</button>
    {filterOpen && <Drawer title="作品筛选" onClose={() => setFilterOpen(false)}>
    <div className="b-filters-row">
      <label>媒体类型
      <select className="select" aria-label="媒体类型" value={query.media_type ?? 'all'} onChange={event => set('media_type', event.target.value === 'all' ? '' : event.target.value)}>
        <option value="all">全部</option><option value="video">视频</option><option value="images">图集 / 实况</option>
      </select></label>
      <label>作品排序<select className="select" aria-label="作品排序" value={query.sort ?? 'newest'} onChange={event => set('sort', event.target.value === 'newest' ? '' : event.target.value)}>
        <option value="newest">最新入库</option><option value="duration_desc">时长最长</option><option value="title_asc">按标题</option>
      </select></label>
      <label className="b-check"><input type="checkbox" checked={query.favorite === 'true'} onChange={event => set('favorite', event.target.checked ? 'true' : '')} />仅收藏</label>
      <div className="row">
        <button type="button" className="btn" disabled={!filtered} onClick={() => {
          page.context.navigate(section('library', query.q ? { q: query.q } : {}), { replace: true });
        }}>重置筛选</button>
        <button type="button" className="btn primary grow" onClick={() => setFilterOpen(false)}>完成</button>
      </div>
    </div>
    </Drawer>}

  </div>;
}

export function LibraryPage(page: PageSlotProps<'library'>) {
  return <><page.Header title="视频库">
    <nav className="cr5-library-links" aria-label="库内浏览">
      {(['history', 'favorites'] as const).map(name => <a key={name} className="chip" href={routeHref(section(name))}
        onClick={event => {
          if (event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
          event.preventDefault(); page.context.navigate(section(name));
        }}>{name === 'history' ? '历史' : '收藏'}</a>)}
    </nav>
  </page.Header><Gallery page={page} toolbar={<SearchFilters page={page} />} /></>;
}
