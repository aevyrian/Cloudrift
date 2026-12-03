
export async function optimisticChange<T>(
  previous: T, next: T, apply: (value: T) => void, write: () => Promise<T>,
): Promise<void> {
  apply(next);
  try { apply(await write()); }
  catch (error) { apply(previous); throw error; }
}

export interface FavoriteTag { tag: string; count: number; }
export interface FavoriteAuthor {
  id: string;
  name: string;
  url: string;
  favorite: boolean;
  starred: boolean;
  enabled: boolean;
  author_key?: string | null;
}

export function authorKeyFromProfile(value: string): string | undefined {
  try {
    const url = new URL(value.trim());
    if (url.protocol !== 'https:' || url.hostname !== 'www.douyin.com' || url.port || url.username || url.password) return;
    const target = /^\/user\/([A-Za-z0-9_-]{6,128})\/?$/.exec(url.pathname)?.[1];
    if (target) return 'sec_uid:' + target;
  } catch { return; }
}
