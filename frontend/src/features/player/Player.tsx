
import { useCallback, useMemo } from 'react';
import type { PlayerSlotProps } from '../contracts.ts';
import { fetchGalleryPage } from '../library/catalog.ts';
import { byWorkId, galleryQuery } from '../library/model.ts';
import type { CursorPage } from '../library/model.ts';
import { useCursorList } from '../library/useCursorList.ts';
import type { ListState } from '../library/useCursorList.ts';
import { Stage } from './Stage.tsx';
import { useSequence, useWorkDetail } from './sequence.tsx';

export function Player({ route, source, context, active, activePanel, onWorkChange, onClose, setPresentation }: PlayerSlotProps) {
  const { work, message } = useWorkDetail(context, route.workId, active);
  const api = context.apiClient;
  const originRoute = source?.route;
  const query = useMemo(() => originRoute && galleryQuery(originRoute.query,
    originRoute.name === 'author' && 'authorKey' in originRoute ? originRoute.authorKey : undefined,
    originRoute.name === 'favorites'), [originRoute]);
  const tag = originRoute?.name === 'favorites' ? originRoute.query.tag : undefined;
  const initial = useMemo<ListState<{ id: string }>>(() => ({
    items: (source?.workIds?.length ? source.workIds : [route.workId]).map(id => ({ id })),
    cursor: source?.nextCursor ?? null, page: 0, started: true, loading: false,
    pageState: source?.nextCursor ? 'more' : 'end',
  }), [source, route.workId]);
  const scope = context.authGeneration + ':' + (source?.queryKey ?? originRoute?.name ?? 'direct');
  const fetchPage = useCallback(async (cursor: string | null, signal: AbortSignal): Promise<CursorPage<{ id: string }>> => {
    if (originRoute?.name === 'subscriptions') {
      const search = new URLSearchParams({ limit: '30' });
      if (cursor) search.set('cursor', cursor);
      if (originRoute.query.author_key) search.set('author_key', originRoute.query.author_key);
      const page = await api.request<CursorPage<{ work_id: string }>>('/api/subscriptions/feed?' + search, { signal });
      return { ...page, items: page.items.map(item => ({ id: item.work_id })) };
    }
    return query && (originRoute?.name === 'library' || originRoute?.name === 'favorites' || originRoute?.name === 'author')
      ? fetchGalleryPage(api, query, cursor, signal, tag) : { items: [], next_cursor: null, page_state: 'end' };
  }, [api, originRoute, query, tag]);

  const { state, load } = useCursorList(scope, active, fetchPage, byWorkId, initial);
  const sequence = useSequence({ state, load, current: route.workId, position: source?.historyIndex,
    onChange: onWorkChange, active, blocked: Boolean(activePanel), scope });
  return <Stage {...sequence} context={context} active={active} activePanel={activePanel}
    message={message ?? sequence.message} work={work} onClose={onClose} setPresentation={setPresentation}
    startFullscreen={source?.startFullscreen} historyIndex={source?.historyIndex} />;
}
