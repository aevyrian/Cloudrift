
import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import type { PointerEvent, ReactNode, RefObject } from 'react';
import { toLocalWorkId, toPlatformWorkId } from '../contracts.ts';
import type { FeatureContext, ShellPresentation } from '../contracts.ts';
import { Drawer, Icon, IconButton, Skeleton } from '../../ui/index.ts';
import { errorText } from '../library/model.ts';
import { goToAuthor } from '../library/Gallery.tsx';
import { updateWorkFavorite, useFavoriteOverrides } from '../favorites/workState.ts';
import { updateDevicePreferences, useDevicePreferences } from '../settings/preferences.ts';
import type { Preferences } from '../settings/preferences.ts';
import { TaskQuickView } from '../workbench/Workbench.tsx';
import { ImageAsset, VideoAsset } from './MediaAsset.tsx';
import { requestStageFullscreen, stageIsFullscreen, workManifest } from './model.ts';
import type { PlayableWork, PlaybackResume } from './model.ts';
import { SnapStage, useCompactStage } from './SnapStage.tsx';
import './player.css';

interface StageProps {
  context: FeatureContext;
  active: boolean;
  activePanel: 'command' | 'tasks' | 'comments' | null;
  work?: PlayableWork;
  historyIndex?: number;
  message?: ReactNode;
  chrome?: ReactNode;
  startFullscreen?: boolean;
  onClose?: () => void;
  setPresentation: (mode: ShellPresentation) => void;
  onPrevious: () => void;
  onNext: () => void;
  cancelPending?: () => void;
  hasPrevious: boolean;
  hasNext: boolean;
  hasMore: boolean;
  tailMessage?: ReactNode;
  ids: readonly string[];
  index: number;
  scope: string;
  selectIndex: (index: number) => void;
  initialResume?: { position?: PlaybackResume; item: number };
  saveAuthorResume?: (value: { position?: PlaybackResume; item: number }) => void;
}

export function Stage(props: StageProps) {
  const { context, active, activePanel, work, message, setPresentation, onPrevious, onNext, hasPrevious, hasNext } = props;
  const node = useRef<HTMLElement>(null);
  const detailsId = useId();
  const compact = useCompactStage();
  const [details, setDetails] = useState(false);
  const [showDownloads, setShowDownloads] = useState(false);
  const [more, setMore] = useState(false);
  const [native, setNative] = useState(false);
  const [immersive, setImmersive] = useState(false);
  const initiallyUnsupported = typeof document.documentElement.requestFullscreen !== 'function' || document.fullscreenEnabled === false;
  const nativeBefore = useRef(false);
  const nativeExit = useRef(0);
  const freshness = useRef(0);
  const startedFullscreen = useRef(false);
  const exitButton = useRef<HTMLButtonElement>(null);
  const wheel = useRef({ at: 0, moved: 0 });
  const prefs = useDevicePreferences();

  useLayoutEffect(() => {
    const element = node.current;
    const sync = () => {
      const full = stageIsFullscreen(element, document);
      if (nativeBefore.current && !full) nativeExit.current = performance.now();
      nativeBefore.current = full;
      setNative(full);
    };
    document.addEventListener('fullscreenchange', sync);
    return () => {
      freshness.current++;
      document.removeEventListener('fullscreenchange', sync);
      if (stageIsFullscreen(element, document)) void document.exitFullscreen().catch(() => {});
    };
  }, []);

  useLayoutEffect(() => {
    if (!active) {
      freshness.current++;
      if (stageIsFullscreen(node.current, document)) void document.exitFullscreen().catch(() => {});
      setImmersive(false);
      setMore(false);
      return;
    }
    setPresentation(immersive ? 'immersive' : 'normal');
  }, [immersive, active, setPresentation]);

  async function toggleFullscreen(forceSystem = false) {
    const element = node.current;
    if (!element || !active) return;
    if (stageIsFullscreen(element, document)) {
      try { await document.exitFullscreen(); }
      catch { context.showToast({ message: '未能退出全屏，可按 Esc 退出。', tone: 'error' }); }
      return;
    }
    if (immersive) { setImmersive(false); return; }
    if (!forceSystem && prefs.fullscreen === 'immersive') { setImmersive(true); return; }
    const generation = ++freshness.current;
    const full = await requestStageFullscreen(element, document);
    if (generation !== freshness.current || node.current !== element || context.apiClient.authGeneration() !== context.authGeneration) {
      if (stageIsFullscreen(element, document)) void document.exitFullscreen().catch(() => {});
      return;
    }
    if (!full) setImmersive(true);
  }

  useLayoutEffect(() => {
    if (!active || !props.startFullscreen || startedFullscreen.current) return;
    startedFullscreen.current = true;
    void toggleFullscreen(true);
  }, [active, props.startFullscreen]);

  const inFullscreen = native || immersive;
  useLayoutEffect(() => {
    if (active && inFullscreen) exitButton.current?.focus({ preventScroll: true });
  }, [active, inFullscreen]);

  useEffect(() => {
    if (!active || activePanel || more) return;
    const keydown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing || document.querySelector('dialog[open]')) return;
      const full = stageIsFullscreen(node.current, document);
      if (!full && !immersive && (!nativeExit.current || performance.now() - nativeExit.current >= 350)) return;
      if (full && !event.repeat) void toggleFullscreen();
      else if (immersive) setImmersive(false);
      event.preventDefault();
      event.stopPropagation();
    };
    window.addEventListener('keydown', keydown, true);
    return () => window.removeEventListener('keydown', keydown, true);
  }, [active, activePanel, immersive, context, more]);

  const stageBody = (visible: boolean) => <>
    {work ? <StageWork key={work.id + ':' + context.authGeneration + ':' + (props.historyIndex ?? '')} {...props}
      work={work} wheel={wheel} enabled={active && visible && !activePanel && !more} compact={compact}
      more={more} setMore={setMore} fullscreen={inFullscreen} toggleFullscreen={() => void toggleFullscreen()}
      fullLabel={prefs.fullscreen === 'immersive' || initiallyUnsupported ? '站内沉浸' : '全屏'} prefs={prefs} />
      : <div className="b-stage-empty">{message ?? <Skeleton variant="card" label="正在加载作品…" />}</div>}
    {!work && <div className="b-stage-steps b-stage-steps--empty">
      <button type="button" className="btn" disabled={!hasPrevious} onClick={onPrevious}>上一条</button>
      <button type="button" className="btn" disabled={!hasNext} onClick={onNext}>下一条</button>
    </div>}
  </>;
  const panel = details && !compact && !inFullscreen;
  return <section ref={node} className={'b-stage' + (immersive ? ' b-stage--immersive' : '')}
    aria-label="作品播放器" data-presentation={native ? 'fullscreen' : immersive ? 'immersive' : 'normal'}
    data-cr5-compact={compact || undefined}>
    {!inFullscreen && props.chrome}
    <div className="b-stage-full-controls">
      {inFullscreen && <button type="button" ref={exitButton} className="btn b-full-toggle" onClick={() => void toggleFullscreen()}>
        <Icon name="back" />{native ? '退出全屏' : '退出沉浸'}
      </button>}
      {immersive && <span className="b-stage-mode-label" role="status">站内沉浸 · 浏览器未进入全屏</span>}
    </div>
    {!compact && !inFullscreen && <button type="button" className="btn cr5-theater-toggle"
      aria-expanded={panel} aria-controls={detailsId} onClick={() => setDetails(value => !value)}>
      <Icon name="queue" />{panel ? '收起详情' : '作品详情'}
    </button>}
    <div className={'cr5-theater' + (panel ? ' cr5-theater--panel' : '')}>
      <div className="cr5-theater-screen">
        <SnapStage compact={compact} ids={props.ids} index={props.index} scope={props.scope} active={active}
          blocked={Boolean(activePanel || more)} onSelect={props.selectIndex} onTail={onNext} onTailCancel={props.cancelPending}
          tail={compact && props.hasMore ? <div className="cr5-snap-tail">
            <Skeleton variant="card" />
            <div>{props.tailMessage ?? <button className="btn" type="button" onClick={onNext}>继续载入</button>}</div>
          </div> : undefined}>{stageBody}</SnapStage>
      </div>
      <aside id={detailsId} className="cr5-theater-panel" aria-label="作品详情与下载" hidden={!panel}>
        {panel && <>
        <div className="pc-segments" role="group" aria-label="剧场面板">
          <button type="button" className="chip" aria-pressed={!showDownloads} onClick={() => setShowDownloads(false)}>作品详情</button>
          <button type="button" className="chip" aria-pressed={showDownloads} onClick={() => setShowDownloads(true)}>最近下载</button>
        </div>
        {showDownloads ? active && <TaskQuickView context={context} onClose={() => setDetails(false)} compact /> : <>
          <h2>作品详情</h2>
          {work?.author && <p>@{work.author}</p>}
          <p>{work?.description || '暂无作品说明'}</p>
        </>}
        </>}
      </aside>
    </div>
  </section>;
}

function StageWork({ context, activePanel, work, onPrevious, onNext, hasPrevious, hasNext, enabled, fullscreen, toggleFullscreen,
  fullLabel, prefs, initialResume, saveAuthorResume, message, wheel, compact, more, setMore }: StageProps & {
  work: PlayableWork; enabled: boolean; fullscreen: boolean; toggleFullscreen: () => void; fullLabel: string;
  compact: boolean; more: boolean; setMore: (open: boolean) => void;
  prefs: Preferences; wheel: RefObject<{ at: number; moved: number }>;
}) {
  const [clean, setClean] = useState(false);
  const mediaZone = useRef<HTMLDivElement>(null);
  const manifest = workManifest(work);
  const [page, setPage] = useState(() => Math.max(0, Math.min(initialResume?.item ?? 0, manifest.length - 1)));
  const item = manifest[page];
  const position = useRef<PlaybackResume | undefined>(initialResume?.position);
  const gesture = useRef<{ id: number; x: number; y: number } | undefined>(undefined);
  const suppressClick = useRef(0);
  const favorites = useFavoriteOverrides(context);
  const saved = favorites.get(work.id);
  const favorite = saved?.favorite ?? Boolean(work.favorite);
  const id = toLocalWorkId(work.id);
  const platform = toPlatformWorkId(work.id);
  const type = /^(?:video|视频)$/i.test(work.type ?? '') ? 'video'
    : /^(?:images?|live|图集|实况)$/i.test(work.type ?? '') ? 'note' : undefined;
  const isAlbum = manifest.length > 1 || type === 'note';
  const original = type && platform ? 'https://www.douyin.com/' + type + '/' + platform : undefined;
  const stepImage = (direction: number) => {
    setPage(current => Math.max(0, Math.min(manifest.length - 1, current + direction)));
  };
  const stepWork = (direction: number) => {
    if (!enabled || activePanel || document.hidden) return;
    if (direction > 0 && hasNext) onNext();
    else if (direction < 0 && hasPrevious) onPrevious();
  };

  useEffect(() => {
    if (!enabled || activePanel || !prefs.hotkeys) return;
    const key = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || event.repeat || event.altKey || event.ctrlKey || event.metaKey ||
        document.querySelector('dialog[open]') ||
        (event.target instanceof Element && event.target.closest('input,textarea,select,[contenteditable]:not([contenteditable=false]),video,audio,dialog,[role=slider],[role=spinbutton],[role=combobox]'))) return;
      if (event.key.toLowerCase() === 'h') {
        event.preventDefault();
        setClean(value => !value);
      }
      if (event.key === ' ' && !event.shiftKey &&
        !(event.target instanceof Element && event.target.closest('button,a,summary,[role=button]'))) {
        const tap = mediaZone.current?.querySelector<HTMLButtonElement>('.b-media-tap');
        if (tap) { event.preventDefault(); tap.click(); }
      }
      if (event.key === 'ArrowUp' || event.key === 'ArrowDown') {
        event.preventDefault();
        stepWork(event.key === 'ArrowUp' ? -1 : 1);
      }
      if (isAlbum && (event.key === 'ArrowLeft' || event.key === 'ArrowRight')) {
        event.preventDefault();
        stepImage(event.key === 'ArrowLeft' ? -1 : 1);
      }
    };
    window.addEventListener('keydown', key);
    return () => window.removeEventListener('keydown', key);
  }, [enabled, activePanel, prefs.hotkeys, hasNext, hasPrevious, isAlbum, onNext, onPrevious, manifest.length]);

  function begin(event: PointerEvent) {
    if (event.pointerType === 'mouse' || !event.isPrimary || (compact && !isAlbum)) return;
    gesture.current = { id: event.pointerId, x: event.clientX, y: event.clientY };
    const target = event.target as Element;
    try { target.setPointerCapture?.(event.pointerId); } catch { /* A canceled pointer no longer owns capture. */ }
  }
  function end(event: PointerEvent) {
    const start = gesture.current;
    gesture.current = undefined;
    if (!start || start.id !== event.pointerId || !enabled || activePanel || document.hidden) return;
    const x = event.clientX - start.x, y = event.clientY - start.y;
    if (!compact && Math.abs(y) > 50 && Math.abs(y) > Math.abs(x) * 1.25) {
      suppressClick.current = performance.now() + 350;
      stepWork(y < 0 ? 1 : -1);
    } else if (isAlbum && prefs.gallery_swipe && Math.abs(x) > 42 && Math.abs(x) > Math.abs(y) * 1.2) {
      suppressClick.current = performance.now() + 350;
      stepImage(x < 0 ? 1 : -1);
    }
  }

  const openAuthor = () => {
    saveAuthorResume?.({ item: page, position: item?.kind === 'video' ? position.current : undefined });
    goToAuthor(context, work.id, work.author_key);
  };

  const footer = (controls: ReactNode) => <div className="b-stage-transport">
    {manifest.length > 1 && <div className="b-album-steps">
      <button className="btn" type="button" disabled={page === 0} onClick={() => stepImage(-1)}>上一张</button>
      <span aria-live="polite">{page + 1} / {manifest.length}{item?.kind === 'video' ? ' · 实况' : ''}</span>
      <button className="btn" type="button" disabled={page >= manifest.length - 1} onClick={() => stepImage(1)}>下一张</button>
    </div>}
    {controls}
    <button type="button" className="chip b-autonext" aria-label="自动下一条" aria-pressed={prefs.auto_next}
      onClick={() => updateDevicePreferences({ auto_next: !prefs.auto_next })}>连播</button>
  </div>;

  return <>
    <div ref={mediaZone} className={'b-media-zone' + (isAlbum ? ' b-media-zone--album' : '')}
      onPointerDown={begin} onPointerUp={end} onPointerCancel={() => { gesture.current = undefined; }}
      onWheel={event => {
        if (compact || !enabled || activePanel || event.ctrlKey || event.metaKey || Math.abs(event.deltaX) > Math.abs(event.deltaY)) return;
        const now = performance.now();
        if (wheel.current.at && now - wheel.current.at < 420) return;
        wheel.current.moved += (event.deltaMode === 1 ? 18 : event.deltaMode === 2 ? 350 : 1) * event.deltaY;
        if (Math.abs(wheel.current.moved) < 28) return;
        const direction = wheel.current.moved > 0 ? 1 : -1;
        wheel.current = { at: now, moved: 0 };
        stepWork(direction);
      }}
      onClickCapture={event => {
        if (performance.now() < suppressClick.current) { event.preventDefault(); event.stopPropagation(); }
      }}>
      {!item && <div className="b-stage-notice" role="alert">这条作品没有可播放的本地媒体。</div>}
      {item?.kind === 'image' && <ImageAsset key={item.index} context={context} workId={work.id} item={item} active={enabled} />}
      {item?.kind === 'video' && <VideoAsset key={item.index} context={context} workId={work.id} item={item} active={enabled} releaseWhenInactive={compact} prefs={prefs}
        initialResume={page === initialResume?.item ? initialResume.position : undefined}
        onPosition={value => { position.current = value; }} onEnded={() => {
          if (prefs.auto_next && !prefs.loop && !isAlbum && !activePanel && enabled && !document.hidden && hasNext) onNext();
        }} transport={controls => <div className="b-media-footer" onPointerDown={event => event.stopPropagation()}
          onPointerUp={event => event.stopPropagation()} onWheel={event => event.stopPropagation()}>{footer(controls)}</div>} />}
    </div>
    {item?.kind !== 'video' && footer(null)}
    <button className="b-clean" type="button" aria-pressed={clean}
      onClick={() => setClean(value => !value)} title={prefs.hotkeys ? '切换清屏 (H)' : '切换清屏'}>
      <Icon name="clean" />{clean ? '恢复' : '清屏'}
    </button>
    <div className="b-stage-caption">
      <button type="button" className="b-stage-author ell" disabled={!id} onClick={openAuthor}>{work.author ? '@' + work.author : '身份待核实'}</button>
      {work.description && <details className="b-caption-copy">
        <summary title="展开或收起文案"><span>{work.description}</span></summary>
      </details>}
    </div>
    <div className="b-stage-rail" aria-label="作品操作">
      <div className="b-stage-actions">
        {!compact && <IconButton className="b-stage-round b-stage-owner" label="打开博主主页" icon="people" disabled={!id} onClick={openAuthor} />}
        <div className="b-stage-action">
          <IconButton className="b-stage-round" label={favorite ? '取消收藏' : '收藏作品'} icon="heart" aria-pressed={favorite}
            disabled={!id || saved?.pending} onClick={() => {
              void updateWorkFavorite(context, work.id, favorite, !favorite).catch(error => context.showToast({ message: errorText(error), tone: 'error' }));
            }} />
          <span>{favorite ? '已收藏' : '收藏'}</span>
        </div>
        <div className="b-stage-action">
          <IconButton className="b-stage-round" label="展开评论" icon="chat" disabled={!id} aria-haspopup="dialog"
            onClick={() => { if (id) context.openComments(id); }} /><span>评论</span>
        </div>
        {!compact && original && <a className="iconbtn b-stage-round b-stage-original" href={original} target="_blank" rel="noreferrer"
          aria-label="抖音原作" title="抖音原作"><Icon name="source" /></a>}
        {!compact && !fullscreen && <IconButton className="b-stage-round" label={fullLabel} icon="expand" onClick={toggleFullscreen} />}
        {compact && <IconButton className="b-stage-round" label="更多作品操作" icon="more" aria-haspopup="dialog" onClick={() => setMore(true)} />}
      </div>
      <div className="b-stage-steps">
        {!compact && <IconButton className="b-stage-round b-stage-step" label="上一条" icon="up" disabled={!hasPrevious} onClick={() => stepWork(-1)} />}
        <IconButton className="b-stage-round b-stage-step" label="下一条" icon="down" disabled={!hasNext} onClick={() => stepWork(1)} />
      </div>
    </div>
    {more && <Drawer title="作品操作" onClose={() => setMore(false)}>
      <div className="pc-stack">
        <button className="btn" type="button" disabled={!id} onClick={() => { setMore(false); openAuthor(); }}>打开博主主页</button>
        {original && <a className="btn" href={original} target="_blank" rel="noreferrer">抖音原作</a>}
        {!fullscreen && <button className="btn" type="button" onClick={() => { setMore(false); toggleFullscreen(); }}>{fullLabel}</button>}
        <button className="btn" type="button" disabled={!hasPrevious} onClick={() => { setMore(false); onPrevious(); }}>上一条</button>
      </div>
    </Drawer>}
    {message && <div className="b-stage-paging">{message}</div>}
  </>;
}
