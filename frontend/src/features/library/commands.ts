
import { ApiError, toAuthorIdentity, toLocalWorkId } from '../contracts.ts';
import type { CommandProvider, CommandResult } from '../contracts.ts';
import type { AuthorOverview } from '../authors/Authors.tsx';
import { buildLibraryPath, workIdFromQuery } from './model.ts';
import type { CursorPage, GalleryWork } from './model.ts';

export const packageBCatalog: CommandProvider = {
  // Replaces the shell's provisional catalog provider instead of doubling the backend calls.
  id: 'catalog',
  async search(query, { signal, context }) {
    const q = query.trim().slice(0, 200);
    if (!q) return [];
    const api = context.apiClient;
    const workId = workIdFromQuery(q);
    const workPath = buildLibraryPath({ view: 'gallery', limit: 6, ...(workId ? { work_id: workId } : { q, mode: 'search' }) });
    const authorPath = '/api/library/authors?' + new URLSearchParams({ q, limit: '5' });
    const [works, authors] = await Promise.allSettled([
      context.session.capabilities.library_v2 === false
        ? Promise.resolve({ items: [], next_cursor: null } as CursorPage<GalleryWork>)
        : api.request<CursorPage<GalleryWork>>(workPath, { signal }),
      workId ? Promise.resolve({ items: [], next_cursor: null } as CursorPage<AuthorOverview>)
        : api.request<CursorPage<AuthorOverview>>(authorPath, { signal }),
    ]);
    signal.throwIfAborted();
    if (api.authGeneration() !== context.authGeneration) return [];
    const hits: CommandResult[] = [];
    if (works.status === 'fulfilled') for (const item of works.value.items) {
      const id = toLocalWorkId(item.id);
      if (id) hits.push({ id, group: 'works', label: item.title || '未命名作品',
        description: item.author_name, route: { name: 'player', workId: id, query: {} } });
    }
    if (authors.status === 'fulfilled') for (const item of authors.value.items) {
      const authorKey = toAuthorIdentity(item.author_key);
      if (authorKey) hits.push({ id: authorKey, group: 'authors', label: item.name || '未命名博主',
        description: item.local_work_count.toLocaleString() + ' 部本地作品 · ' + authorKey,
        route: { name: 'author', authorKey, query: {} } });
    }
    if (!hits.length) for (const result of [works, authors]) {
      if (result.status === 'fulfilled' && (result.value.page_state === 'scan_pending' || result.value.page_state === 'index_pending')) {
        throw new Error('部分索引仍在准备，可以到视频库继续检索。');
      }
      if (result.status === 'rejected' && !(result.reason instanceof ApiError && result.reason.status === 404)) throw result.reason;
    }
    return hits;
  },
};
