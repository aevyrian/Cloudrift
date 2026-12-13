import { useEffect, useId, useMemo, useRef, useState } from 'react';
import type { KeyboardEvent } from 'react';
import { ApiError } from '../core/api/client.ts';
import { primaryRoutes, routeHref, routeLabels, section, toAuthorIdentity, toLocalWorkId } from '../core/state/routes.ts';
import type { LocalWorkId, Route } from '../core/state/routes.ts';
import type { CommandGroup, CommandProvider, CommandResult, FeatureContext } from '../features/contracts.ts';
import { settingGroups } from '../features/settings/model.ts';
import { Icon } from '../ui/Icon.tsx';
import { CommandDialog, IconButton } from '../ui/primitives.tsx';
import { routeIcon } from './Navigation.tsx';

const names: Readonly<Record<CommandGroup, string>> = {
  navigation: '导航', works: '作品', authors: '博主', settings: '设置', tasks: '任务',
};
const order: readonly CommandGroup[] = ['navigation', 'works', 'authors', 'settings', 'tasks'];
const aliases = {
  feed: ['刷', '随手看', '随机', '连播'],
  library: ['作品库', '找作品', '封面', '视频'],
  history: ['浏览记录', '已看', '观看记录'],
  favorites: ['收藏作品', '收藏博主', '喜欢'],
  subscriptions: ['追更', '订阅', '新作品', '关注'],
};
const shortcuts: readonly CommandResult[] = [
  ...primaryRoutes.map(name => ({ id: name, group: 'navigation' as const, label: routeLabels[name], aliases: aliases[name], route: section(name) })),
  { id: 'creators', group: 'navigation', label: '博主管理', aliases: ['作者管理', '登记博主', '添加订阅'], route: section('subscriptions', { tab: 'authors' }) },
  { id: 'settings', group: 'navigation', label: '设置', route: section('settings') },
  { id: 'workbench', group: 'tasks', label: '进入工作台', aliases: ['任务', '查看任务', '下载'], route: section('workbench') },
  { id: 'download', group: 'tasks', label: '下载队列', aliases: ['添加下载', '下载链接', '作品下载'], route: section('workbench', { tab: 'downloads' }) },
  { id: 'download-advanced', group: 'tasks', label: '下载筛选与批量',
    aliases: ['精确任务状态', '暂停队列', '全局暂停', '批量任务', '删除任务', '取消任务'],
    route: section('workbench', { tab: 'advanced' }) },
  { id: 'follow', group: 'tasks', label: '追更进度', aliases: ['订阅任务', '补齐'], route: section('workbench', { tab: 'follow' }) },
  { id: 'comments', group: 'tasks', label: '批量补评论', aliases: ['评论任务', '继续补评论', '停止评论'], route: section('workbench', { tab: 'comments' }) },
  ...settingGroups.map(group => ({
    id: 'setting:' + group.id, group: 'settings' as const, label: group.label,
    aliases: 'aliases' in group ? [group.aliases] : undefined, route: section('settings', { group: group.id }),
  })),
];

interface SearchPage<T> { readonly items: readonly T[]; readonly page_state?: string; }
interface WorkResult { readonly id: string; readonly title: string; readonly author_name: string; }
interface AuthorResult { readonly author_key: string; readonly name: string; }

function platformId(query: string) {
  if (/^\d{19}$/.test(query)) return query;
  try {
    const url = new URL(query);
    if (url.protocol === 'https:' && ['www.douyin.com', 'www.iesdouyin.com'].includes(url.host)) {
      return /^\/(?:share\/)?(?:video|note)\/(\d{19})\/?$/.exec(url.pathname)?.[1];
    }
  } catch { /* A regular search term. */ }
}

export const catalogSearch: CommandProvider = {
  id: 'catalog',
  async search(query, { signal, context }) {
    const id = platformId(query);
    const workQuery = new URLSearchParams(id
      ? { view: 'gallery', work_id: id, limit: '6' }
      : { view: 'gallery', mode: 'search', q: query, limit: '6' });
    const authorQuery = new URLSearchParams({ q: query, limit: '5' });
    const [work, authors] = await Promise.allSettled([
      context.session.capabilities.library_v2 === false ? Promise.resolve({ items: [] } as SearchPage<WorkResult>)
        : context.apiClient.request<SearchPage<WorkResult>>('/api/library/v2?' + workQuery, { signal }),
      id ? Promise.resolve({ items: [] } as SearchPage<AuthorResult>)
        : context.apiClient.request<SearchPage<AuthorResult>>('/api/library/authors?' + authorQuery, { signal }),
    ]);
    signal.throwIfAborted();
    const hits: CommandResult[] = [];
    if (work.status === 'fulfilled') {
      for (const item of work.value.items ?? []) {
        const workId = toLocalWorkId(item.id);
        if (workId) hits.push({
          group: 'works', id: item.id, label: item.title || '未命名作品', description: item.author_name,
          route: { name: 'player', workId, query: {} },
        });
      }
    }
    if (authors.status === 'fulfilled') {
      for (const item of authors.value.items ?? []) {
        const key = toAuthorIdentity(item.author_key);
        if (key) hits.push({ group: 'authors', id: key, label: item.name || '未命名博主', route: { name: 'author', authorKey: key, query: {} } });
      }
    }
    if (!hits.length && (work.status === 'fulfilled' && /pending/.test(work.value.page_state ?? '') ||
                         authors.status === 'fulfilled' && authors.value.page_state === 'index_pending')) {
      throw new Error('部分索引尚未就绪，可以先到视频库搜索。');
    }
    if (!hits.length) {
      for (const result of [work, authors]) {
        if (result.status === 'rejected' && !(result.reason instanceof ApiError && result.reason.status === 404)) throw result.reason;
      }
    }
    return hits;
  },
};

export function CommandPalette({ providers, context, onClose, onSelect }: {
  readonly providers: readonly CommandProvider[];
  readonly context: FeatureContext;
  readonly onClose: () => void;
  readonly onSelect: (route: Route, workIds?: readonly LocalWorkId[]) => void;
}) {
  const [query, setQuery] = useState('');
  const [active, setActive] = useState(0);
  const [remote, setRemote] = useState<{ term: string; items: readonly CommandResult[]; error?: string }>();
  const input = useRef<HTMLInputElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const id = useId();
  const value = query.trim().slice(0, 200);
  const current = remote?.term === value ? remote : undefined;
  const searching = Boolean(value && providers.length && !current);
  const matches = useMemo(() => {
    const normalized = value.toLocaleLowerCase();
    const local = shortcuts.filter(item => !normalized || [item.label, ...(item.aliases ?? [])].some(term => term.toLocaleLowerCase().includes(normalized)));
    const candidates = [...local, ...current?.items ?? []];
    const seen = new Set<string>();
    return order.flatMap(group => candidates.filter(item => {
      if (item.group !== group) return false;
      const key = routeHref(item.route);
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    }));
  }, [value, current]);
  const index = Math.min(active, Math.max(0, matches.length - 1));

  useEffect(() => {
    if (!value || !providers.length) return;
    const controller = new AbortController();
    const timer = setTimeout(async () => {
      const statuses = await Promise.allSettled(providers.map(async provider => provider.search(value, { signal: controller.signal, context })));
      if (controller.signal.aborted) return;
      const problem = statuses.find(result => result.status === 'rejected');
      const failure = problem?.status === 'rejected' ? problem.reason : undefined;
      const error = failure instanceof ApiError && failure.status === 429 && failure.retryAfterSeconds
        ? '搜索过于频繁，请在 ' + failure.retryAfterSeconds + ' 秒后重试。'
        : failure instanceof Error ? failure.message : failure ? '部分搜索暂不可用。' : undefined;
      setRemote({ term: value, items: statuses.flatMap(result => result.status === 'fulfilled' ? result.value : []), error });
    }, 180);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [value, providers, context]);

  useEffect(() => {
    if (!matches.length) return;
    const option = list.current?.querySelector('[data-selected=true]');
    option?.scrollIntoView({ block: 'nearest' });
  }, [index, matches]);

  function select(route: Route) {
    onSelect(route, route.name === 'player'
      ? matches.flatMap(item => item.route.name === 'player' ? [item.route.workId] : [])
      : undefined);
  }

  function keydown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.nativeEvent.isComposing) return;
    if (matches.length && (event.key === 'PageUp' || event.key === 'PageDown')) {
      event.preventDefault();
      setActive(Math.max(0, Math.min(matches.length - 1, index + (event.key === 'PageUp' ? -6 : 6))));
      return;
    }
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      if (!matches.length) return;
      event.preventDefault();
      const step = event.key === 'ArrowDown' ? 1 : -1;
      setActive((index + step + matches.length) % matches.length);
    } else if (event.key === 'Enter' && matches[index]) {
      event.preventDefault();
      select(matches[index].route);
    }
  }

  return <CommandDialog title="全局搜索" onClose={onClose} initialFocus={input}>
    <header className="drawer-top command-top">
      <Icon name="search" />
      <input ref={input} className="field grow" type="search" role="combobox" aria-label="搜索视频、博主、设置"
        aria-controls={id + '-list'} aria-expanded="true" aria-autocomplete="list"
        aria-activedescendant={matches.length ? id + '-' + index : undefined}
        maxLength={200} placeholder="搜索视频、博主、设置" value={query} onKeyDown={keydown}
        onChange={event => { setQuery(event.target.value); setActive(0); setRemote(undefined); }} />
      <IconButton label="关闭搜索" icon="close" onClick={onClose} />
    </header>
    <div id={id + '-list'} className="cmd-list" ref={list} role="listbox" aria-label="搜索结果" aria-busy={searching}>
      {order.map(group => {
        const grouped = matches.map((item, resultIndex) => ({ item, resultIndex })).filter(row => row.item.group === group);
        if (!grouped.length) return null;
        return <div key={group} role="group" aria-label={names[group]}>
          <div className="cmd-group" aria-hidden="true">{names[group]}</div>
          {grouped.map(({ item, resultIndex }) => <div key={item.id + ':' + routeHref(item.route)} id={id + '-' + resultIndex}
            role="option" aria-selected={index === resultIndex} data-selected={index === resultIndex} className="cmd-item"
            title={item.label} onMouseDown={event => event.preventDefault()} onClick={() => select(item.route)}>
            <Icon name={routeIcon(item.route)} /><span className="grow ell">{item.label}</span>
            {item.description && <small className="cmd-description ell">{item.description}</small>}
            <Icon name="right" />
          </div>)}
        </div>;
      })}
    </div>
    <div className="cmd-status" role="status">
      {searching ? '正在搜索…' : current?.error ?? (!matches.length ? '没有匹配结果' : '')}
    </div>
    <footer className="cmd-foot">↑ ↓ 选择 · Enter 打开 · Esc 关闭</footer>
  </CommandDialog>;
}

