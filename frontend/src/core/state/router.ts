import { parseHash, routeHref, section, toAuthorIdentity } from './routes.ts';
import type { LocalWorkId, PageRoute, PlayerRoute, Route } from './routes.ts';
import type { ReturnAnchor } from './returnAnchor.ts';

export interface PlayerSource {
  readonly route: PageRoute;
  readonly anchor?: ReturnAnchor;
  readonly queryKey?: string;
  readonly workIds?: readonly LocalWorkId[];
  readonly historyIndex?: number;
  readonly nextCursor?: string | null;
  readonly seed?: number;
  readonly startFullscreen?: boolean;
}

export interface PlayerNavigation {
  readonly route: PlayerRoute;
  readonly source?: PlayerSource;
  readonly entry: string;
}

export type OverlayRoute =
  | { readonly kind: 'command' | 'tasks' }
  | { readonly kind: 'comments'; readonly workId: LocalWorkId };

export interface RouterState {
  readonly route: Route;
  readonly player?: PlayerNavigation;
  readonly returnAnchor?: ReturnAnchor;
  readonly overlay?: OverlayRoute;
  readonly depth: number;
}

type Entry = { readonly scope: string; readonly href: string; readonly id: number; readonly state: RouterState };

export function createRouter(browser: Window) {
  const subscribers = new Set<() => void>();
  let scope: string | undefined;
  let serial = 0;
  const direct = (): RouterState => {
    const route = parseHash(browser.location.hash);
    if (route.name !== 'player') return { route, depth: 0 };
    const author = route.query.author_key && toAuthorIdentity(route.query.author_key);
    const source = route.query.from === 'subscriptions'
      ? { route: section('subscriptions', author ? { author_key: author } : {}) } : undefined;
    return { route, depth: 0, player: { route, entry: 'direct', source } };
  };
  let state = direct();
  const locationKey = () => String(scope) + '|' + browser.location.hash + '|' + (browser.history.state?.cloudriftUi?.id ?? '');
  let lastLocation = locationKey();
  const publish = (next: RouterState) => {
    state = next;
    for (const listener of subscribers) listener();
  };
  function fromBrowser(): RouterState {
    const stored: Entry | undefined = browser.history.state?.cloudriftUi;
    const href = browser.location.hash;
    if (scope && stored?.scope === scope && stored.href === href) return stored.state;
    return direct();
  }
  function change() {
    const currentLocation = locationKey();
    if (lastLocation === currentLocation) return;
    lastLocation = currentLocation;
    const before = state;
    const next = fromBrowser();
    const anchor = before.player?.source?.anchor;
    if (anchor && before.route.name === 'player' && routeHref(anchor.route) === routeHref(next.route)) {
      publish({ ...next, returnAnchor: anchor });
    } else publish(next);
  }
  function set(next: RouterState, replace: boolean) {
    const href = routeHref(next.route);
    // A fullscreen start belongs to this click, not to a restored history entry.
    const player = next.player;
    const saved = player?.source?.startFullscreen
      ? { ...next, player: { ...player, source: { ...player.source, startFullscreen: undefined } } } : next;
    const metadata = scope ? { cloudriftUi: { scope, href, id: ++serial, state: saved } satisfies Entry } : null;
    if (replace) browser.history.replaceState(metadata, '', href);
    else browser.history.pushState(metadata, '', href);
    lastLocation = locationKey();
    publish(next);
  }

  browser.addEventListener('popstate', change);
  browser.addEventListener('hashchange', change);
  return {
    getSnapshot: () => state,
    subscribe(listener: () => void) { subscribers.add(listener); return () => { subscribers.delete(listener); }; },
    setScope(next: string | undefined) {
      if (scope === next) return;
      scope = next;
      lastLocation = locationKey();
      publish(fromBrowser());
    },
    navigate(route: Route, options: { replace?: boolean } = {}) {
      if (routeHref(state.route) === routeHref(route) && !options.replace) {
        if (state.overlay) browser.history.back();
        return;
      }
      const replace = options.replace === true || Boolean(state.overlay);
      const depth = state.depth + (replace ? 0 : 1);
      const player = route.name === 'player'
        ? { route, entry: String(Date.now()) + ':' + (++serial) }
        : route.name === 'author' ? state.player : undefined;
      set({ route, depth, player }, replace);
    },
    openPlayer(id: LocalWorkId, source?: PlayerSource) {
      const author = source?.route.query.author_key;
      const query = source?.route.name === 'subscriptions'
        ? { from: 'subscriptions', ...(author ? { author_key: author } : {}) } : {};
      const route: PlayerRoute = { name: 'player', workId: id, query };
      const base = state.route.name === 'player' ? state.player?.source : { route: state.route };
      set({
        route,
        depth: state.depth + (state.overlay ? 0 : 1),
        player: { route, source: source ?? base, entry: String(Date.now()) + ':' + (++serial) },
      }, Boolean(state.overlay));
    },
    openOverlay(overlay: OverlayRoute) {
      if (state.overlay?.kind === overlay.kind &&
          (overlay.kind !== 'comments' || state.overlay.kind === 'comments' && state.overlay.workId === overlay.workId)) return;
      set({ ...state, overlay, depth: state.depth + (state.overlay ? 0 : 1) }, Boolean(state.overlay));
    },
    closeOverlay() {
      if (state.overlay && state.depth > 0) browser.history.back();
    },
    replacePlayerWork(id: LocalWorkId, index?: number) {
      if (state.route.name !== 'player') return;
      const source = state.player?.source;
      const movedInHistory = source?.historyIndex !== undefined && index !== undefined && index !== source.historyIndex;
      if (state.route.workId === id && !movedInHistory) return;
      const route: PlayerRoute = { ...state.route, workId: id };
      set({ ...state, route, player: { ...state.player, route, entry: state.player?.entry ?? 'direct',
        source: movedInHistory ? { ...source, historyIndex: index } : source,
      } }, true);
    },
    back(fallback: PageRoute = section('feed')) {
      if (state.depth > 0) browser.history.back();
      else set({ route: fallback, depth: 0 }, true);
    },
    closePlayer() {
      if (state.route.name !== 'player') return;
      if (state.depth > 0) browser.history.back();
      else set({ route: state.player?.source?.route ?? section('feed'), depth: 0 }, true);
    },
    acknowledgeReturnAnchor(anchor: ReturnAnchor) {
      if (state.returnAnchor === anchor) publish({ ...state, returnAnchor: undefined });
    },
    dispose() {
      browser.removeEventListener('popstate', change);
      browser.removeEventListener('hashchange', change);
      subscribers.clear();
    },
  };
}

