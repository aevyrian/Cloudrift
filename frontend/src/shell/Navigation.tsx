import { createContext, useContext } from 'react';
import type { MouseEvent, ReactNode } from 'react';
import { BrandMark, Icon } from '../ui/Icon.tsx';
import type { IconName } from '../ui/Icon.tsx';
import { IconButton } from '../ui/primitives.tsx';
import { primaryRoutes, routeHref, routeLabels, section } from '../core/state/routes.ts';
import type { Route } from '../core/state/routes.ts';
import type { FeatureContext, TaskSummary } from '../features/contracts.ts';

const icons: Record<Route['name'], IconName> = {
  feed: 'play', library: 'grid', history: 'clock', favorites: 'heart', subscriptions: 'people',
  workbench: 'download', settings: 'gear', author: 'people', player: 'play',
};
export const routeIcon = (route: Route) => icons[route.name];

interface ShellTools {
  readonly context: FeatureContext;
  readonly route: Route;
  readonly tasks?: TaskSummary;
}
export const ShellToolsContext = createContext<ShellTools | null>(null);
function useTools() {
  const value = useContext(ShellToolsContext);
  if (!value) throw new Error('Shell toolbar requires Cloudrift App');
  return value;
}

function follow(event: MouseEvent<HTMLAnchorElement>, action: () => void) {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
  event.preventDefault();
  action();
}

function TaskBadge({ tasks }: { readonly tasks?: TaskSummary }) {
  if (!tasks) return null;
  return <>
    {(tasks.running > 0 || tasks.needsAttention > 0) && <span className="badges">
      {tasks.running > 0 && <span className="badge"><span className="sr-only">运行中 </span>{tasks.running}</span>}
      {tasks.needsAttention > 0 && <span className="badge badge--attention"><span className="sr-only">待处理 </span>{tasks.needsAttention}</span>}
    </span>}
    {(tasks.diskLow || tasks.rateLimited) && <span className="task-warnings">
      {tasks.diskLow && <span className="badge badge--disk" title="低盘保护">低盘</span>}
      {tasks.rateLimited && <span className="badge badge--attention" title="平台 429 冷却">429</span>}
    </span>}
  </>;
}

const taskLabel = (tasks?: TaskSummary) =>
  '任务' + (tasks?.diskLow ? ' · 低盘保护' : '') + (tasks?.rateLimited ? ' · 平台 429 冷却' : '');

export function Sidebar({ active }: { readonly active: Route['name'] }) {
  const { context, tasks } = useTools();
  return <aside className="sidebar">
    <a className="brand" href={routeHref(section('feed'))} aria-label="Cloudrift 刷视频"
      onClick={event => follow(event, () => context.navigate(section('feed')))}><BrandMark />Cloudrift</a>
      <button className="nav-btn nav-search" type="button" onClick={context.openCommand} aria-keyshortcuts="Control+k Meta+k">
        <Icon name="search" /><span>搜索</span><kbd>Ctrl K</kbd>
      </button>
    <nav className="nav-list cr5-desktop-nav" aria-label="主导航">
      <span className="nav-caption" aria-hidden="true">浏览</span>
      {primaryRoutes.map(name => <a className="nav-btn" key={name} href={routeHref(section(name))} aria-current={name === active || (name === 'library' && active === 'author') ? 'page' : undefined}
        onClick={event => follow(event, () => context.navigate(section(name)))}><Icon name={icons[name]} /><span>{routeLabels[name]}</span></a>)}
    </nav>
    <nav className="nav-list cr5-mobile-nav" aria-label="主导航">
      {([['feed', '刷视频'], ['subscriptions', '订阅'], ['library', '库'], ['workbench', '下载'], ['settings', '设置']] as const)
        .map(([name, label]) => <a className="nav-btn" key={name} href={routeHref(section(name))}
          aria-current={name === active || (name === 'library' && (active === 'history' || active === 'favorites' || active === 'author')) ? 'page' : undefined}
          onClick={event => follow(event, () => context.navigate(section(name)))}>
          <Icon name={icons[name]} /><span>{label}</span>{name === 'workbench' && <TaskBadge tasks={tasks} />}
        </a>)}
    </nav>
    <nav className="nav-foot" aria-label="工具">
      <span className="nav-caption" aria-hidden="true">管理</span>
      <a className="nav-btn" href={routeHref(section('workbench'))} aria-current={active === 'workbench' ? 'page' : undefined}
        onClick={event => follow(event, () => context.navigate(section('workbench')))}>
        <Icon name="download" /><span>下载</span>
      </a>
      <button className="nav-btn" type="button" onClick={context.openTasks} aria-haspopup="dialog">
        <Icon name="queue" /><span>任务</span><TaskBadge tasks={tasks} />
      </button>
      <a className="nav-btn" href={routeHref(section('settings'))} aria-current={active === 'settings' ? 'page' : undefined}
        onClick={event => follow(event, () => context.navigate(section('settings')))}><Icon name="gear" /><span>设置</span></a>
    </nav>
  </aside>;
}

export interface PageHeaderProps {
  readonly title?: string;
  readonly children?: ReactNode;
  readonly back?: boolean;
  readonly mediaStage?: boolean;
}
export function PageHeader({ title, children, back, mediaStage }: PageHeaderProps) {
  const { context, route, tasks } = useTools();
  return <header className={mediaStage ? 'stage-top stage-top--feed' : 'bar' + (route.name === 'subscriptions' ? ' cr5-subscription-header' : '')}>
    {back && <IconButton label="返回" icon="back" onClick={() => context.back()} />}
    {!mediaStage && <h1 className="ell">{title ?? routeLabels[route.name]}</h1>}
    {children}
    <div className="grow" />
    <IconButton className="bar-mobile bar-search stage-expandable" label="全局搜索" icon="search" onClick={context.openCommand} />
    <button className="iconbtn bar-mobile task-control" type="button" aria-label={taskLabel(tasks)} aria-haspopup="dialog" onClick={context.openTasks}>
      <Icon name="queue" /><TaskBadge tasks={tasks} />
    </button>
    <IconButton className="bar-mobile stage-expandable" label="设置" icon="gear" onClick={() => context.navigate(section('settings'))} />
  </header>;
}

export function PlayerChrome({ onClose }: { readonly onClose: () => void }) {
  const { context, tasks } = useTools();
  return <header className="stage-top">
    <button className="btn stage-back" type="button" onClick={onClose}><Icon name="back" />返回</button>
    <div className="grow" />
    <IconButton className="stage-expandable" label="全局搜索" icon="search" onClick={context.openCommand} />
    <button className="iconbtn task-control" type="button" aria-label={taskLabel(tasks)} aria-haspopup="dialog" onClick={context.openTasks}>
      <Icon name="queue" /><TaskBadge tasks={tasks} />
    </button>
    <IconButton className="stage-expandable" label="设置" icon="gear" onClick={() => context.navigate(section('settings'))} />
  </header>;
}

