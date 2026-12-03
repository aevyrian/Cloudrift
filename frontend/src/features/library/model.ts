
import type { AuthorIdentity, LocalWorkId, RouteQuery } from '../contracts.ts';

export type MediaFilter = 'all' | 'video' | 'images';
export type GallerySort = 'newest' | 'duration_desc' | 'title_asc';
export type PageState = 'more' | 'scan_pending' | 'index_pending' | 'end';
export interface CursorPage<T> {
  items: T[];
  next_cursor: string | null;
  page_state?: PageState;
  index_reason?: string;
}
export interface LibraryQuery {
  view: 'gallery' | 'feed';
  q?: string;
  author_key?: AuthorIdentity;
  work_id?: string;
  favorite?: boolean;
  mode?: 'latest' | 'random' | 'search';
  media_type?: MediaFilter;
  sort?: GallerySort;
  seed?: number;
  limit?: number;
}
export interface GalleryWork {
  id: string;
  title: string;
  author_name: string;
  author_key?: string | null;
  platform_work_id?: string | null;
  type?: string | null;
  cover?: string | null;
  duration_s?: number | null;
  image_count?: number;
  favorite: boolean;
}
const local = /^(?:[0-9]{1,32}|legacy-[a-f0-9]{24})$/;
export function workIdFromQuery(query: string): string | undefined {
  if (local.test(query)) return query;
  try {
    const url = new URL(query);
    if (url.protocol !== 'https:' || url.port || url.username || url.password
        || (url.hostname !== 'www.douyin.com' && url.hostname !== 'douyin.com')) return;
    return /^\/(?:share\/)?(?:video|note)\/([0-9]{19})\/?$/.exec(url.pathname)?.[1];
  } catch { return; }
}

export function galleryQuery(input: RouteQuery, authorKey?: AuthorIdentity, favorites = false): LibraryQuery {
  const q = (input.q ?? '').trim().slice(0, 200);
  const workId = workIdFromQuery(q);
  return {
    view: 'gallery',
    ...(workId ? { work_id: workId } : q ? { q, mode: 'search' } : {}),
    ...(authorKey ? { author_key: authorKey } : {}),
    ...(favorites || input.favorite === 'true' ? { favorite: true } : {}),
    media_type: input.media_type === 'video' || input.media_type === 'images' ? input.media_type : 'all',
    sort: input.sort === 'duration_desc' || input.sort === 'title_asc' ? input.sort : 'newest',
    limit: 36,
  };
}

export function buildLibraryPath(query: LibraryQuery, cursor?: string | null): string {
  const values = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined && value !== '') values.set(key, String(value));
  }
  if (cursor) values.set('cursor', cursor);
  return '/api/library/v2?' + values;
}

export function appendUnique<T>(prior: T[], next: T[], key: (item: T) => string): T[] {
  const ids = new Set(prior.map(key)), merged = [...prior];
  for (const item of next) {
    const id = key(item);
    if (!ids.has(id)) { ids.add(id); merged.push(item); }
  }
  return merged;
}

export const byWorkId = (item: { id: string }) => item.id;
export const usableIds = <T extends { id: string }>(items: T[]) =>
  items.flatMap(item => local.test(item.id) ? [item.id as LocalWorkId] : []);

export function pageHint(state?: PageState) {
  if (state === 'index_pending') return '索引准备中，可稍后继续。';
  if (state === 'scan_pending') return '仍在分段检索，当前结果尚未检索完。';
  if (state === 'end') return '已到底';
  return '';
}

export const errorText = (error: unknown) => error instanceof Error ? error.message : '请求失败，请重试。';
