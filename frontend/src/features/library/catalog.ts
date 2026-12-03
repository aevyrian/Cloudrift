
import type { ApiClient } from '../contracts.ts';
import { buildLibraryPath } from './model.ts';
import type { CursorPage, GalleryWork, LibraryQuery } from './model.ts';

export async function fetchGalleryPage(api: ApiClient, query: LibraryQuery, cursor: string | null, signal: AbortSignal, tag?: string) {
  const page = await api.request<CursorPage<GalleryWork>>(buildLibraryPath(query, cursor), { signal });
  if (!tag || !page.items.length) return page;

  // The current API exposes tags per work, not a server-side tag-paginated query.
  // Filter the requested page with bounded concurrency and keep its original opaque cursor.
  const matched = [];
  for (let start = 0; start < page.items.length; start += 4) {
    signal.throwIfAborted();
    const rows = await Promise.all(page.items.slice(start, start + 4).map(async item => {
      const { tags } = await api.request<{ tags: string[] }>('/api/works/' + encodeURIComponent(item.id) + '/tags', { signal });
      return tags.includes(tag) ? item : null;
    }));
    matched.push(...rows.filter((item): item is GalleryWork => item !== null));
  }
  return { ...page, items: matched };
}
