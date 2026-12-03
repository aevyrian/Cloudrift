import type { ComponentType, RefObject } from 'react';
import type { ApiClient } from '../core/api/client.ts';
import type { MediaUrlManager } from '../core/media/media.ts';
import type { AuthenticatedSession, SessionController } from '../core/session/session.ts';
import type { AnchorRestoration, CaptureReturnAnchor, ReturnAnchor } from '../core/state/returnAnchor.ts';
import type { PlayerSource } from '../core/state/router.ts';
import type { AuthorRoute, LocalWorkId, PageRoute, PlayerRoute, PrimaryRoute, Route } from '../core/state/routes.ts';
import type { PageHeaderProps } from '../shell/Navigation.tsx';

export type { ApiClient, ApiRequestOptions } from '../core/api/client.ts';
export type { MediaResource, SignedMedia } from '../core/media/media.ts';
export type { AuthorIdentity, AuthorRoute, LocalWorkId, PageRoute, PlatformWorkId, PrimaryRoute, Route, RouteQuery, TaskId } from '../core/state/routes.ts';
export type { ReturnAnchor, FilterValue } from '../core/state/returnAnchor.ts';
export type { PlayerSource } from '../core/state/router.ts';
export { ApiError } from '../core/api/client.ts';
export { validateMediaUrl, signedMediaFromUrl } from '../core/media/media.ts';
export { useMediaUrl } from '../core/media/useMediaUrl.ts';
export { routeHref, section, toAuthorIdentity, toLocalWorkId, toPlatformWorkId, toTaskId } from '../core/state/routes.ts';

export interface TaskSummary {
  /** Unique active activities. Don't add both a download and its parent follow-up. */
  readonly running: number;
  readonly needsAttention: number;
  readonly diskLow?: boolean;
  readonly rateLimited?: boolean;
}

export interface ToastNotice { readonly message: string; readonly tone?: 'default' | 'success' | 'error'; }
export type ShellPresentation = 'normal' | 'immersive';

export interface FeatureContext {
  readonly apiClient: ApiClient;
  readonly session: AuthenticatedSession;
  readonly authGeneration: number;
  readonly media: MediaUrlManager;
  readonly sessionActions: Pick<SessionController, 'logout' | 'rotateKey'>;
  readonly navigate: (route: Route, options?: { replace?: boolean }) => void;
  readonly back: (fallback?: PageRoute) => void;
  readonly openPlayer: (id: LocalWorkId, source?: PlayerSource) => void;
  readonly openCommand: () => void;
  readonly openTasks: () => void;
  readonly openComments: (workId: LocalWorkId) => void;
  readonly showToast: (notice: ToastNotice) => void;
  readonly publishTaskSummary: (summary: TaskSummary | null) => void;
}

export type PageRouteFor<K extends PageRoute['name']> =
  K extends 'author' ? AuthorRoute : { readonly name: K; readonly query: PageRoute['query'] };

export interface PageSlotProps<K extends PageRoute['name'] = PageRoute['name']> {
  readonly route: PageRouteFor<K>;
  readonly context: FeatureContext;
  /** The shell's actual scroll container. */
  readonly viewportRef: RefObject<HTMLDivElement | null>;
  /** Retained list and feed panes must not continue audio, gestures or foreground polling when false. */
  readonly active: boolean;
  readonly activePanel: 'command' | 'tasks' | 'comments' | null;
  readonly Header: ComponentType<PageHeaderProps>;
  readonly returnAnchor?: ReturnAnchor;
  /** Capture the source before openPlayer(). Unmounted cards are owned by the feature's virtualizer. */
  readonly captureAnchor: (input: Omit<CaptureReturnAnchor, 'route' | 'scroller'>) => ReturnAnchor | undefined;
  /** Invoke after the source query/page and card DOM are ready, then acknowledge the anchor. */
  readonly restoreAnchor: (anchor: ReturnAnchor) => AnchorRestoration | undefined;
  readonly acknowledgeReturnAnchor: (anchor: ReturnAnchor) => void;
  readonly setPresentation: (presentation: ShellPresentation) => void;
}

export interface PlayerSlotProps {
  readonly route: PlayerRoute;
  readonly context: FeatureContext;
  readonly source?: PlayerSource;
  /** False while the same player is retained behind an author page. */
  readonly active: boolean;
  readonly activePanel: 'command' | 'tasks' | 'comments' | null;
  readonly onWorkChange: (id: LocalWorkId, index?: number) => void;
  readonly onClose: () => void;
  readonly setPresentation: (presentation: ShellPresentation) => void;
}

export interface PanelSlotProps { readonly context: FeatureContext; readonly onClose: () => void; }
export interface CommentsSlotProps extends PanelSlotProps { readonly workId: LocalWorkId; }

export type CommandGroup = 'navigation' | 'settings' | 'tasks' | 'works' | 'authors';
export interface CommandResult {
  readonly id: string;
  readonly group: CommandGroup;
  readonly label: string;
  readonly description?: string;
  readonly aliases?: readonly string[];
  /** Results only navigate. No destructive action, callback or foreign href. */
  readonly route: Route;
}

export interface CommandProvider {
  readonly id: string;
  search(query: string, options: { readonly signal: AbortSignal; readonly context: FeatureContext }): Promise<readonly CommandResult[]>;
}

export type FeaturePages = { readonly [K in PageRoute['name']]?: ComponentType<PageSlotProps<K>> };
export interface FeatureRegistry {
  readonly pages?: FeaturePages;
  readonly player?: ComponentType<PlayerSlotProps>;
  readonly comments?: ComponentType<CommentsSlotProps>;
  readonly taskQuickView?: ComponentType<PanelSlotProps>;
  readonly taskMonitor?: ComponentType<{ readonly context: FeatureContext }>;
  readonly commandProviders?: readonly CommandProvider[];
}

export interface PackageBSlots extends Pick<FeatureRegistry, 'player' | 'commandProviders'> {
  readonly pages?: Pick<FeaturePages, Exclude<PrimaryRoute, 'subscriptions'> | 'author'>;
}
export interface PackageCSlots extends Pick<FeatureRegistry, 'comments' | 'taskQuickView' | 'taskMonitor' | 'commandProviders'> {
  readonly pages?: Pick<FeaturePages, 'subscriptions' | 'workbench' | 'settings'>;
}

