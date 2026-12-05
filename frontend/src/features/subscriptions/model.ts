import { toAuthorIdentity } from '../../core/state/routes.ts';
import type { SignedMedia } from '../../core/media/media.ts';

export interface CursorPage<T> { items: T[]; next_cursor: string | null; has_more: boolean }
export interface FeedWork {
  work_id: string; author_key: string; title: string; author_name: string; ingested_at: number;
  media_type: string; duration_ms?: number | null; image_count: number;
  cover?: (SignedMedia & { readonly index: number }) | null;
  video_preview_url?: string | null;
}
export interface Author {
  id: string; name: string; url: string; enabled: boolean; starred: boolean; favorite: boolean;
  interval_minutes: number; last_checked?: number | string | null; next_check?: number | string | null;
  last_error?: string; last_result?: string; author_key?: string | null;
}

export function findManagementAuthor<T extends Pick<Author, 'id' | 'author_key'>>(
  query: { readonly author_id?: string; readonly author_key?: string },
  authors: readonly T[],
  verified: ReadonlyMap<string, string | null | undefined>,
): T | undefined {
  const key = toAuthorIdentity(query.author_key ?? '');
  if (query.author_key && !key) return undefined;
  const identity = (author: T) => toAuthorIdentity(author.author_key ?? verified.get(author.id) ?? '');
  const registered = query.author_id ? authors.find(author => author.id === query.author_id) : undefined;
  if (registered && (!key || !identity(registered) || identity(registered) === key)) return registered;
  return key ? authors.find(author => identity(author) === key) : undefined;
}
export const frequencies = [
  ['once', '仅一次', 129600], ['daily', '每天', 1440], ['three_days', '每 3 天', 4320],
  ['weekly', '每周', 10080], ['monthly', '每月', 43200], ['quarterly', '每季度', 129600], ['yearly', '每年', 525600],
] as const;
export function frequencyOf(author: Author) {
  if (!author.enabled) return 'once';
  return frequencies.find(([key, , minutes]) => key !== 'once' && author.interval_minutes === minutes)?.[0] ?? 'custom';
}
export function feedPath(authorKey?: string, cursor?: string | null) {
  const params = new URLSearchParams({ limit: '30' });
  if (authorKey) {
    if (!toAuthorIdentity(authorKey)) throw new Error('只能按已确认的作者身份筛选。');
    params.set('author_key', authorKey);
  }
  if (cursor) params.set('cursor', cursor);
  return '/api/subscriptions/feed?' + params;
}
export function mergeFeed<T extends { work_id: string }>(existing: T[], incoming: T[]): T[] {
  const seen = new Set(existing.map(row => row.work_id));
  return [...existing, ...incoming.filter(row => !seen.has(row.work_id) && Boolean(seen.add(row.work_id)))];
}
