
import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { useMediaUrl } from '../contracts.ts';
import type { FeatureContext, MediaResource, SignedMedia } from '../contracts.ts';
import { Icon, IconButton } from '../../ui/index.ts';
import { errorText } from '../library/model.ts';
import type { Preferences } from '../settings/preferences.ts';
import { mediaTime, replaceMediaSource, restorePlayback } from './model.ts';
import type { PlaybackResume, WorkFile } from './model.ts';

export interface ManifestEntry { file: WorkFile; index: number; kind: 'video' | 'image'; }
interface AssetProps {
  context: FeatureContext;
  workId: string;
  item: ManifestEntry;
  active: boolean;
}

export function ImageAsset({ context, workId, item, active }: AssetProps) {
  const resource: MediaResource = { kind: 'work-original', workId, index: item.index };
  const [retry, setRetry] = useState<SignedMedia>();
  const media = useMediaUrl(context.media, active ? resource : undefined, retry ?? item.file);
  const [renewing, setRenewing] = useState(false);
  const [reload, setReload] = useState(0);
  const [loaded, setLoaded] = useState<string>();
  const [failure, setFailure] = useState<unknown>();
  const alive = useRef<AbortController | null>(null);
  useEffect(() => {
    const abort = new AbortController();
    alive.current = abort;
    return () => abort.abort();
  }, [context.authGeneration, item.index, workId]);
  const fail = failure ?? (loaded !== media.source?.url || !loaded ? media.error : undefined);
  return <>
    {media.source && <img key={reload} className="b-stage-image" src={media.source.url} alt="" draggable={false}
      onLoad={({ currentTarget: img }) => {
        img.toggleAttribute('data-portrait', img.naturalHeight > img.naturalWidth);
        setLoaded(media.source?.url); setFailure(undefined);
      }}
      onError={event => {
        setLoaded(undefined);
        void media.recover(event.currentTarget.currentSrc || event.currentTarget.src);
      }} />}
    {active && media.loading && !media.source && <p className="b-stage-notice" role="status">正在加载图片…</p>}
    {Boolean(fail) && <div className="b-stage-notice" role="alert"><p>{errorText(fail)}</p>
      <button className="btn" disabled={renewing} type="button" onClick={async () => {
        const abort = alive.current;
        if (!abort) return;
        setRenewing(true);
        setFailure(undefined);
        try {
          const source = await context.media.renew(resource, abort.signal);
          if (abort.signal.aborted || context.apiClient.authGeneration() !== context.authGeneration) return;
          setRetry(source);
          setReload(n => n + 1);
        }
        catch (error) { if (!abort.signal.aborted) setFailure(error); }
        finally { if (!abort.signal.aborted) setRenewing(false); }
      }}>{renewing ? '重试中…' : '重试'}</button>
    </div>}
  </>;
}

interface PreparedMedia extends SignedMedia {
  status: 'ready' | 'preparing' | 'waiting' | 'failed';
  mode?: 'original' | 'compatible';
  progress?: number | null;
  streaming?: boolean;
  message?: string;
}
interface Compatibility {
  initial?: SignedMedia;
  status: 'preparing' | 'waiting' | 'ready' | 'failed';
  progress?: number | null;
  streaming?: boolean;
  error?: string;
}

export function VideoAsset({ context, workId, item, active, releaseWhenInactive, prefs, onEnded, transport, initialResume, onPosition }: AssetProps & {
  releaseWhenInactive?: boolean;
  prefs: Pick<Preferences, 'default_muted' | 'volume' | 'speed' | 'loop'>;
  onEnded: () => void;
  transport: (controls: ReactNode) => ReactNode;
  initialResume?: PlaybackResume;
  onPosition: (position: PlaybackResume) => void;
}) {
  const video = useRef<HTMLVideoElement>(null);
  const loadedUrl = useRef('');
  const sourceState = useRef<PlaybackResume | undefined>(initialResume);
  const intent = useRef(initialResume?.playing ?? true);
  const playAttempt = useRef(0);
  const [playing, setPlaying] = useState(false);
  const [blocked, setBlocked] = useState<'muted' | 'manual'>();
  const defaultVolume = prefs.volume / 100;
  const defaultMuted = prefs.default_muted || defaultVolume === 0;
  const [muted, setMuted] = useState(defaultMuted);
  const [volume, setVolume] = useState(defaultVolume);
  const rememberedVolume = useRef(defaultVolume || 1);
  const [visible, setVisible] = useState(() => !document.hidden);
  const enabled = active && visible;
  const isEnabled = useRef(enabled);
  isEnabled.current = enabled;
  const [clock, setClock] = useState({ at: 0, duration: 0 });
  const [failure, setFailure] = useState<string>();
  const [revision, setRevision] = useState(0);
  const appliedRevision = useRef(0);
  const [prepared, setPrepared] = useState<Compatibility>();
  const [compat, setCompat] = useState<{ retry: boolean; nonce: number }>();
  const [fresh, setFresh] = useState<SignedMedia>();
  const [retrying, setRetrying] = useState(false);
  const life = useRef<AbortController | null>(null);
  const compatibility = Boolean(prepared?.initial);
  const resource: MediaResource = { kind: compatibility ? 'work-compatible' : 'work-original', workId, index: item.index };
  const signed = useMediaUrl(context.media, enabled && (!compat || compatibility) ? resource : undefined,
    compatibility ? prepared?.initial : fresh ?? item.file);
  const url = signed.source?.url;
  const generation = context.authGeneration;
  const api = context.apiClient;

  function report(node: HTMLVideoElement) {
    const at = Number.isFinite(node.currentTime) ? node.currentTime : 0;
    const duration = Number.isFinite(node.duration) ? node.duration : 0;
    setClock({ at, duration });
    onPosition({ time: sourceState.current?.time ?? at, playing: intent.current });
  }

  async function tryPlay(node: HTMLVideoElement, interactive = false) {
    if (!isEnabled.current || !intent.current || !loadedUrl.current) return;
    const attempt = ++playAttempt.current;
    const current = () => isEnabled.current && video.current === node && playAttempt.current === attempt && api.authGeneration() === generation;
    try {
      await node.play();
      if (!isEnabled.current) node.pause();
      if (current() && interactive) setBlocked(undefined);
    } catch (error) {
      if (!current() || !intent.current || (error as Error).name !== 'NotAllowedError') return;
      if (!interactive && !node.muted) {
        node.muted = true;
        setMuted(true);
        try {
          await node.play();
          if (!isEnabled.current) node.pause();
          if (current()) setBlocked('muted');
          return;
        } catch { /* A user gesture may also be required for muted media. */ }
      }
      if (current()) setBlocked('manual');
    }
  }

  useEffect(() => {
    const abort = new AbortController();
    life.current = abort;
    const visibility = () => setVisible(!document.hidden);
    document.addEventListener('visibilitychange', visibility);
    return () => {
      abort.abort();
      playAttempt.current++;
      document.removeEventListener('visibilitychange', visibility);
    };
  }, [generation, workId, item.index]);

  useEffect(() => {
    if (!compat || !enabled || (compatibility && prepared?.streaming !== true)) return;
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let attempts = 0;
    const poll = async () => {
      const params = new URLSearchParams({ force: 'true' });
      if (attempts === 0 && compat.retry && !compatibility) params.set('retry', 'true');
      attempts++;
      try {
        const packet = await api.request<PreparedMedia>(item.file.playback_url + '?' + params, { signal: abort.signal });
        if (abort.signal.aborted || api.authGeneration() !== generation) return;
        if (packet.status === 'ready') {
          if (packet.mode !== 'compatible') throw new Error('服务端未返回兼容播放副本。');
          setPrepared(current => ({
            status: 'ready', initial: current?.initial ?? { url: packet.url, expires_at: packet.expires_at },
            streaming: packet.streaming,
          }));
          if (compatibility && packet.streaming && attempts < 90) timer = setTimeout(() => void poll(), 3500);
        } else if (compatibility) {
          if (attempts < 90) timer = setTimeout(() => void poll(), 3500);
        } else if (packet.status === 'preparing' || packet.status === 'waiting') {
          if (attempts >= 120) throw new Error('兼容副本仍在准备，请稍后重试。');
          setPrepared({ status: packet.status, progress: packet.progress });
          timer = setTimeout(() => void poll(), packet.status === 'waiting' ? 3000 : 1500);
        } else {
          throw new Error(packet.message || '无法准备兼容视频。');
        }
      } catch (error) {
        if (!abort.signal.aborted && !compatibility) setPrepared({ status: 'failed', error: errorText(error) });
      }
    };
    if (compatibility) timer = setTimeout(() => void poll(), 3500);
    else void poll();
    return () => { abort.abort(); clearTimeout(timer); };
  }, [api, enabled, generation, item.file.playback_url, compat, compatibility, prepared?.streaming]);

  useLayoutEffect(() => {
    const node = video.current;
    if (!node) return;
    node.volume = defaultVolume;
    node.muted = defaultMuted;
    setVolume(defaultVolume);
    setMuted(defaultMuted);
    rememberedVolume.current = defaultVolume || 1;
  }, [defaultVolume, defaultMuted]);

  useLayoutEffect(() => {
    const node = video.current;
    if (node) node.playbackRate = node.defaultPlaybackRate = Number(prefs.speed);
  }, [prefs.speed]);

  useLayoutEffect(() => {
    const node = video.current;
    return () => {
      playAttempt.current++;
      loadedUrl.current = '';
      node?.pause();
      node?.removeAttribute('src');
      node?.load();
    };
  }, []);

  useLayoutEffect(() => {
    const node = video.current;
    if (!node) return;
    if (!enabled) {
      playAttempt.current++;
      node.pause();
      if (releaseWhenInactive && loadedUrl.current) {
        sourceState.current ??= { time: node.currentTime, playing: intent.current };
        loadedUrl.current = '';
        node.removeAttribute('src');
        node.load();
      }
      return;
    }
    if (!url) return;
    if (loadedUrl.current === url && appliedRevision.current === revision) {
      if (node.readyState >= 1) {
        if (sourceState.current) {
          if (restorePlayback(node, sourceState.current)) sourceState.current = undefined;
        }
        if (intent.current) void tryPlay(node);
      }
      return;
    }
    appliedRevision.current = revision;
    if (loadedUrl.current !== url) {
      playAttempt.current++;
      const from = sourceState.current?.time ?? 0;
      const snapshot = replaceMediaSource(node, url, intent.current, from);
      sourceState.current = { ...snapshot, time: sourceState.current?.time ?? snapshot.time };
      loadedUrl.current = url;
      setFailure(undefined);
    } else {
      sourceState.current = { time: sourceState.current?.time ?? node.currentTime, playing: intent.current };
      node.load();
    }
  }, [enabled, url, revision, releaseWhenInactive]);

  function end() {
    intent.current = false;
    setPlaying(false);
    if (video.current) report(video.current);
    onEnded();
  }

  function syncMedia(node: HTMLVideoElement) {
    if (sourceState.current && restorePlayback(node, sourceState.current)) sourceState.current = undefined;
    report(node);
  }

  function startCompatible(retry = false) {
    const node = video.current;
    if (node) {
      sourceState.current ??= { time: node.currentTime, playing: intent.current };
      node.pause();
    }
    setFresh(undefined);
    setFailure(undefined);
    setPrepared({ status: 'preparing' });
    setCompat(current => ({ retry, nonce: (current?.nonce ?? 0) + 1 }));
  }

  async function onError(node: HTMLVideoElement) {
    const errorCode = node.error?.code;
    const signal = life.current?.signal;
    if (!errorCode || !enabled || !url || !signal || signal.aborted || loadedUrl.current !== url || api.authGeneration() !== generation
        || (node.currentSrc && node.currentSrc !== new URL(url, api.origin).href)) return;
    const expiresSoon = (signed.source?.expires_at ?? 0) * 1000 - Date.now() <= 30_000;
    if (expiresSoon || errorCode === 2 || compatibility) {
      const recovered = await signed.recover(node.currentSrc || url);
      if (signal.aborted || !isEnabled.current || url !== loadedUrl.current || api.authGeneration() !== generation || recovered) return;
    }
    if (!compatibility && errorCode !== 1) startCompatible();
    else if (errorCode !== 1) setFailure('无法播放兼容视频，请重试。');
  }

  const toggle = () => {
    const node = video.current;
    if (!node) return;
    if (!node.paused) {
      intent.current = false;
      playAttempt.current++;
      node.pause();
    } else {
      intent.current = true;
      void tryPlay(node, true);
    }
    report(node);
  };

  const setSound = (value: number) => {
    const node = video.current;
    setVolume(value);
    if (!node) return;
    setMuted(value === 0);
    node.volume = value;
    node.muted = value === 0;
    if (value > 0) {
      rememberedVolume.current = value;
      if (blocked && intent.current) void tryPlay(node, true);
      else setBlocked(undefined);
    }
  };
  const enableSound = () => {
    const node = video.current;
    if (!node) return;
    intent.current = true;
    setSound(rememberedVolume.current);
    if (!blocked) void tryPlay(node, true);
  };
  const fail = failure ?? prepared?.error ?? (signed.error && !url ? errorText(signed.error) : undefined);
  return <>
    <video className="b-stage-video" ref={video} playsInline muted={muted} loop={prefs.loop} preload="metadata"
      onLoadedMetadata={({ currentTarget: node }) => {
        node.toggleAttribute('data-portrait', node.videoHeight > node.videoWidth);
        syncMedia(node);
      }}
      onCanPlay={event => { syncMedia(event.currentTarget); if (event.currentTarget.paused) void tryPlay(event.currentTarget); }}
      onProgress={event => { if (sourceState.current) syncMedia(event.currentTarget); }}
      onTimeUpdate={event => report(event.currentTarget)} onDurationChange={event => report(event.currentTarget)}
      onPlay={() => setPlaying(true)} onPause={() => setPlaying(false)} onEnded={end}
      onError={event => void onError(event.currentTarget)} />
    <button className="b-media-tap" type="button" aria-label={playing ? '暂停视频' : '播放视频'} onClick={toggle}>
      {!playing && !blocked && !fail && (!compat || compatibility) && <span className="b-tap-glyph" aria-hidden="true"><Icon name="play" /></span>}
    </button>
    {blocked && !fail && (!compat || compatibility) && <div className="b-stage-notice">
      <button type="button" className="btn primary" onClick={enableSound}>{blocked === 'muted' ? '浏览器已静音 · 点此开启声音' : '点此播放并开启声音'}</button>
    </div>}
    {compat && !compatibility && !fail && <div className="b-stage-notice" role="status">
      <p>{prepared?.status === 'waiting' ? '兼容任务正在排队' : '正在准备兼容视频，原文件不变'}</p>
      {typeof prepared?.progress === 'number' && <progress max={100} value={prepared.progress} aria-label="兼容视频准备进度" />}
    </div>}
    {!compat && !url && !fail && <p className="b-stage-notice" role="status">正在加载视频…</p>}
    {fail && <div className="b-stage-notice" role="alert"><p>{fail}</p>
      <button type="button" className="btn" disabled={retrying} onClick={async () => {
        if (compat) { startCompatible(true); return; }
        const signal = life.current?.signal;
        if (!signal) return;
        setRetrying(true);
        setFailure(undefined);
        try {
          const next = await context.media.renew(resource, signal);
          if (!signal.aborted && api.authGeneration() === generation) {
            setFresh(next);
            if (next.url === loadedUrl.current) setRevision(n => n + 1);
          }
        } catch (error) { if (!signal.aborted) setFailure(errorText(error)); }
        finally { if (!signal.aborted) setRetrying(false); }
      }}>{retrying ? '重试中…' : '重试播放'}</button>
    </div>}
    {transport(<>
      <input type="range" className="b-scrub" aria-label="播放进度" min={0} max={clock.duration || 1} step={0.1}
        aria-valuetext={mediaTime(clock.at) + ' / ' + mediaTime(clock.duration)}
        disabled={!clock.duration || prepared?.streaming} value={Math.min(clock.at, clock.duration)} onChange={event => {
          const node = video.current;
          if (node) { node.currentTime = Number(event.target.value); sourceState.current = undefined; report(node); }
        }} />
      <div className="b-transport-row">
        <IconButton className="b-transport-button" label={playing ? '暂停' : '播放'} icon={playing ? 'pause' : 'play'} onClick={toggle} />
        <span className="b-time">{mediaTime(clock.at)} / {clock.duration ? mediaTime(clock.duration) : '–:––'}</span>
        {prepared?.streaming && <span className="b-time b-stream-status">兼容流生成中</span>}
        <IconButton className="b-transport-button b-transport-mute" label={muted ? '开声音' : '静音'}
          icon={muted ? 'mute' : 'sound'} aria-pressed={muted} onClick={() => setSound(muted ? rememberedVolume.current : 0)} />
        <input className="b-volume" aria-label="音量" type="range" min={0} max={1} step={0.05} value={muted ? 0 : volume}
          onChange={event => setSound(Number(event.target.value))} />
      </div>
    </>)}
  </>;
}
