declare const idBrand: unique symbol;
type BrandedId<T extends string> = string & { readonly [idBrand]: T };
export type LocalWorkId = BrandedId<'local-work'>;
export type PlatformWorkId = BrandedId<'platform-work'>;
export type AuthorIdentity = BrandedId<'author-identity'>;
export type TaskId = BrandedId<'task'>;

const segment = /^[A-Za-z0-9_:-]{1,136}$/;
export const toLocalWorkId = (value: string): LocalWorkId | undefined =>
  /^(?:[0-9]{1,32}|legacy-[a-f0-9]{24})$/.test(value) ? value as LocalWorkId : undefined;
export const toPlatformWorkId = (value: string): PlatformWorkId | undefined =>
  /^[0-9]{19}$/.test(value) ? value as PlatformWorkId : undefined;
export const toAuthorIdentity = (value: string): AuthorIdentity | undefined =>
  /^(?:uid:[0-9]{1,32}|sec_uid:[A-Za-z0-9_-]{1,128})$/.test(value) ? value as AuthorIdentity : undefined;
export const toTaskId = (value: string): TaskId | undefined =>
  segment.test(value) ? value as TaskId : undefined;

export const primaryRoutes = ['feed', 'library', 'history', 'favorites', 'subscriptions'] as const;
export type PrimaryRoute = typeof primaryRoutes[number];
export type SectionRoute = PrimaryRoute | 'workbench' | 'settings';
export type RouteQuery = Readonly<Record<string, string>>;
export type Route =
  | { readonly name: SectionRoute; readonly query: RouteQuery }
  | { readonly name: 'author'; readonly authorKey: AuthorIdentity; readonly query: RouteQuery }
  | { readonly name: 'author'; readonly unresolvedWorkId: LocalWorkId; readonly query: RouteQuery }
  | { readonly name: 'player'; readonly workId: LocalWorkId; readonly query: RouteQuery };
export type PageRoute = Exclude<Route, { name: 'player' }>;
export type PlayerRoute = Extract<Route, { name: 'player' }>;
export type AuthorRoute = Extract<Route, { name: 'author' }>;

export const routeLabels: Readonly<Record<Route['name'], string>> = {
  feed: '刷视频', library: '视频库', history: '历史', favorites: '收藏', subscriptions: '订阅',
  author: '博主主页', player: '播放作品', workbench: '任务', settings: '设置',
};
export function section(name: SectionRoute, query: RouteQuery = {}): PageRoute { return { name, query }; }

const legacy = new Map<string, SectionRoute>([
  ['tasks', 'workbench'], ['authors', 'subscriptions'], ['downloads', 'workbench'],
]);
const queryKey = /^(?!(?:token|key|authorization|password|credential|secret|constructor|prototype)$)[a-z][a-z0-9_.-]{0,39}$/i;

export function parseHash(hash: string): Route {
  const [path, rawQuery = ''] = hash.replace(/^#\/?/, '').split(/\?(.*)/s, 2);
  const parts = path.replace(/\/$/, '').split('/');
  const query = Object.fromEntries([...new URLSearchParams(rawQuery)].filter(([name, value]) => queryKey.test(name) && value.length <= 1024));
  try {
    const name = parts[0].toLowerCase();
    if (parts.length === 2 && (name === 'work' || name === 'player')) {
      const id = toLocalWorkId(decodeURIComponent(parts[1]));
      if (id) return { name: 'player', workId: id, query };
    } else if (parts.length === 2 && name === 'author') {
      const value = decodeURIComponent(parts[1]);
      const identity = toAuthorIdentity(value);
      if (identity) return { name: 'author', authorKey: identity, query };
      const work = value.startsWith('work:') && toLocalWorkId(value.slice(5));
      if (work) return { name: 'author', unresolvedWorkId: work, query };
    } else if (parts.length === 1) {
      const alias = legacy.get(name);
      if (alias) return section(alias, query);
      if (name === 'workbench' || name === 'settings' || primaryRoutes.some(route => route === name)) {
        return section(name as SectionRoute, query);
      }
    }
  } catch { /* Invalid encoded links fall back to the default screen. */ }
  return section('feed');
}

export function routeHref(route: Route): string {
  const query = new URLSearchParams(Object.entries(route.query).filter(([name, value]) => queryKey.test(name) && value.length <= 1024));
  const path = route.name === 'player' ? 'work/' + encodeURIComponent(route.workId)
    : route.name === 'author' ? 'author/' + encodeURIComponent('authorKey' in route ? route.authorKey : 'work:' + route.unresolvedWorkId)
    : route.name;
  const search = query.toString();
  return '#/' + path + (search ? '?' + search : '');
}

