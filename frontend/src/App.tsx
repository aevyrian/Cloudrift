import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import type { ComponentType } from 'react';
import { MediaUrlManager } from './core/media/media.ts';
import type { SessionController, SessionSnapshot } from './core/session/session.ts';
import { captureReturnAnchor, restoreReturnAnchor } from './core/state/returnAnchor.ts';
import type { ReturnAnchor } from './core/state/returnAnchor.ts';
import type { createRouter, RouterState } from './core/state/router.ts';
import { routeHref, routeLabels, section } from './core/state/routes.ts';
import type { PageRoute } from './core/state/routes.ts';
import type { FeatureContext, FeatureRegistry, PageSlotProps, PlayerSlotProps, ShellPresentation, TaskSummary, ToastNotice } from './features/contracts.ts';
import { featureRegistry } from './features/registry.ts';
import { AuthScreen } from './shell/AuthScreen.tsx';
import { catalogSearch, CommandPalette } from './shell/CommandPalette.tsx';
import { PageHeader, PlayerChrome, ShellToolsContext, Sidebar } from './shell/Navigation.tsx';
import { Drawer, EmptyState, Toast } from './ui/primitives.tsx';

export interface AppProps {
  readonly controller: SessionController;
  readonly router: ReturnType<typeof createRouter>;
  readonly registry?: FeatureRegistry;
}

function Placeholder({ route }: PageSlotProps) {
  const feed = route.name === 'feed';
  return <>
    <PageHeader back={route.name === 'author'} mediaStage={feed} />
    <div className={feed ? 'placeholder-stage' : 'placeholder-page'}>
      <EmptyState title={feed ? '刷视频' : '此页面尚未接入'}
        detail={feed ? '播放器尚未接入。' : '当前可试用导航和全局搜索。'}
        action={<a className="btn" href="/">返回旧版</a>} />
    </div>
  </>;
}

function PlaceholderPlayer({ route }: PlayerSlotProps) {
  return <div className="placeholder-stage">
    <EmptyState title="播放器尚未接入" detail={'作品 ' + route.workId} />
  </div>;
}

function pageKey(route: PageRoute) {
  return route.name !== 'author' ? route.name
    : 'author:' + ('authorKey' in route ? route.authorKey : route.unresolvedWorkId);
}

function PagePane({ route, context, active, activePanel, returnAnchor, acknowledgeReturnAnchor, setPresentation, registry }: {
  readonly route: PageRoute;
  readonly context: FeatureContext;
  readonly active: boolean;
  readonly activePanel: PageSlotProps['activePanel'];
  readonly returnAnchor?: ReturnAnchor;
  readonly acknowledgeReturnAnchor: PageSlotProps['acknowledgeReturnAnchor'];
  readonly setPresentation: PageSlotProps['setPresentation'];
  readonly registry: FeatureRegistry;
}) {
  const viewportRef = useRef<HTMLDivElement>(null);
  const captureAnchor: PageSlotProps['captureAnchor'] = useCallback(input => viewportRef.current
    ? captureReturnAnchor({ ...input, route, scroller: viewportRef.current }) : undefined, [route]);
  const restoreAnchor: PageSlotProps['restoreAnchor'] = useCallback(anchor => viewportRef.current && active
    ? restoreReturnAnchor(viewportRef.current, anchor) : undefined, [active]);
  // The registry key and the supplied route are selected from the same discriminant.
  const Page = (registry.pages?.[route.name] ?? Placeholder) as ComponentType<PageSlotProps>;
  return <div className="view-scroll" data-page={route.name} hidden={!active} inert={!active} tabIndex={-1} ref={viewportRef}>
    <Page route={route} context={context} active={active} activePanel={activePanel} Header={PageHeader} viewportRef={viewportRef}
      captureAnchor={captureAnchor} restoreAnchor={restoreAnchor} returnAnchor={active ? returnAnchor : undefined}
      acknowledgeReturnAnchor={acknowledgeReturnAnchor} setPresentation={setPresentation} />
  </div>;
}

function TaskPanelPlaceholder({ context }: { readonly context: FeatureContext }) {
  return <div className="task-panel-placeholder">
    <p className="muted">任务摘要尚未接入。</p>
    <button className="btn primary" type="button" onClick={() => context.navigate(section('workbench'))}>进入工作台</button>
  </div>;
}

function Workspace({ controller, router, registry = featureRegistry, auth, navigation }: AppProps & {
  readonly auth: SessionSnapshot & { session: NonNullable<SessionSnapshot['session']> };
  readonly navigation: RouterState;
}) {
  const { route, player, overlay, returnAnchor } = navigation;
  const playerActive = route.name === 'player';
  const [taskSummary, setTasks] = useState<TaskSummary | null>(null);
  const [toast, setToast] = useState<ToastNotice>();
  const [presentation, setPresentation] = useState<{ owner: string; mode: ShellPresentation }>();
  const media = useMemo(() => new MediaUrlManager(controller.apiClient), [controller]);
  const visualOwner = playerActive ? 'player:' + (player?.entry ?? 'direct') : route.name;
  const immersive = presentation?.owner === visualOwner && presentation.mode === 'immersive';
  const changePresentation = useCallback((mode: ShellPresentation) => setPresentation({ owner: visualOwner, mode }), [visualOwner]);
  const providers = useMemo(() => {
    const items = new Map([[catalogSearch.id, catalogSearch]]);
    for (const provider of registry.commandProviders ?? []) items.set(provider.id, provider);
    return [...items.values()];
  }, [registry]);

  const context: FeatureContext = useMemo(() => ({
    apiClient: controller.apiClient,
    session: auth.session,
    authGeneration: auth.authGeneration,
    sessionActions: { logout: controller.logout, rotateKey: controller.rotateKey },
    media,
    navigate: router.navigate,
    back: router.back,
    openPlayer: router.openPlayer,
    openCommand: () => router.openOverlay({ kind: 'command' }),
    openTasks: () => router.openOverlay({ kind: 'tasks' }),
    openComments: workId => router.openOverlay({ kind: 'comments', workId }),
    publishTaskSummary: setTasks,
    showToast: notice => setToast({ ...notice }),
  }), [auth.session, auth.authGeneration, controller, media, router]);

  useEffect(() => {
    if (!toast) return;
    const timer = setTimeout(() => setToast(undefined), toast.tone === 'error' ? 6500 : 3200);
    return () => clearTimeout(timer);
  }, [toast]);

  useEffect(() => {
    document.title = 'Cloudrift · ' + routeLabels[route.name];
  }, [route.name]);

  useEffect(() => {
    function keydown(event: KeyboardEvent) {
      if (event.defaultPrevented || event.isComposing || event.repeat) return;
      if ((event.ctrlKey || event.metaKey) && !event.altKey && event.key.toLowerCase() === 'k') {
        event.preventDefault();
        if (overlay?.kind === 'command') router.closeOverlay();
        else context.openCommand();
      } else if (event.key === 'Escape' && playerActive && !overlay && !document.fullscreenElement && !document.querySelector('dialog[open]')) {
        router.closePlayer();
      }
    }
    window.addEventListener('keydown', keydown);
    return () => window.removeEventListener('keydown', keydown);
  }, [context, overlay, playerActive, router]);

  const sourcePage = player?.source?.route;
  const currentPage = route.name === 'player' ? undefined : route;
  const pages = sourcePage && (!currentPage || pageKey(sourcePage) !== pageKey(currentPage))
    ? [sourcePage, ...(currentPage ? [currentPage] : [])] : currentPage ? [currentPage] : [];
  const Player = registry.player ?? PlaceholderPlayer;
  const Monitor = registry.taskMonitor;
  const TaskQuickView = registry.taskQuickView ?? TaskPanelPlaceholder;
  const Comments = registry.comments;
  const activePanel = overlay?.kind ?? null;

  return <ShellToolsContext.Provider value={{ context, route, tasks: taskSummary ?? undefined }}>
    <div className={'shell' + (immersive ? ' shell--immersive' : '')}>
      <div className="shell-layout">
        <Sidebar active={playerActive ? sourcePage?.name ?? 'player' : route.name} />
        <main className="shell-main" aria-label={routeLabels[route.name]}>
          {pages.map(page => {
            const active = Boolean(currentPage && pageKey(currentPage) === pageKey(page));
            return <PagePane key={pageKey(page)} route={page} context={context} active={active} activePanel={activePanel}
              registry={registry} returnAnchor={returnAnchor} acknowledgeReturnAnchor={router.acknowledgeReturnAnchor}
              setPresentation={active ? changePresentation : ignorePresentation} />;
          })}
          {player && <div className="player-pane" key={player.entry} hidden={!playerActive} inert={!playerActive}>
            <Player route={player.route} source={player.source} context={context} active={playerActive} activePanel={activePanel}
              onClose={router.closePlayer} onWorkChange={router.replacePlayerWork} setPresentation={playerActive ? changePresentation : ignorePresentation} />
            <PlayerChrome onClose={router.closePlayer} />
          </div>}
        </main>
      </div>
      {Monitor && <Monitor context={context} />}
      {overlay?.kind === 'command' && <CommandPalette context={context} providers={providers} onClose={router.closeOverlay}
        onSelect={(selected, workIds) => {
          if (selected.name !== 'player') return router.navigate(selected);
          router.openPlayer(selected.workId, {
            route: currentPage ?? sourcePage ?? section('feed'),
            anchor: playerActive ? player?.source?.anchor : undefined,
            workIds,
          });
        }} />}
      {overlay?.kind === 'tasks' && <Drawer title="最近任务" onClose={router.closeOverlay} modal={false}>
        <TaskQuickView context={context} onClose={router.closeOverlay} />
      </Drawer>}
      {overlay?.kind === 'comments' && <Drawer title="评论" onClose={router.closeOverlay}>
        {Comments ? <Comments context={context} workId={overlay.workId} onClose={router.closeOverlay} /> : <EmptyState title="评论尚未接入" />}
      </Drawer>}
      <Toast notice={toast} />
    </div>
  </ShellToolsContext.Provider>;
}

const ignorePresentation = () => {};

export function App(props: AppProps) {
  const auth = useSyncExternalStore(props.controller.subscribe, props.controller.getSnapshot);
  const navigation = useSyncExternalStore(props.router.subscribe, props.router.getSnapshot);
  useEffect(() => { void props.controller.start(); }, [props.controller]);
  useLayoutEffect(() => { props.router.setScope(auth.navigationScope); }, [auth.navigationScope, props.router]);

  if (auth.phase !== 'ready' || !auth.session) return <AuthScreen snapshot={auth} controller={props.controller} />;
  return <Workspace {...props} key={auth.authGeneration} auth={{ ...auth, session: auth.session }} navigation={navigation} />;
}

