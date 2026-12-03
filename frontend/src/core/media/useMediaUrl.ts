import { useCallback, useEffect, useRef, useState } from 'react';
import { MEDIA_RENEW_LEAD_MS } from './media.ts';
import type { MediaResource, MediaUrlManager, SignedMedia } from './media.ts';

interface MediaState {
  readonly source?: SignedMedia;
  readonly error?: unknown;
  readonly loading: boolean;
}

export function useMediaUrl(manager: MediaUrlManager, resource: MediaResource | undefined, initial?: SignedMedia) {
  const key = resource && JSON.stringify(resource);
  const [state, setState] = useState<(MediaState & { key: typeof key })>({ key, loading: Boolean(key) });
  const controller = useRef<{ key: typeof key; recover: (failedUrl: string) => Promise<SignedMedia | null> } | null>(null);
  useEffect(() => {
    if (!resource) return;
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const error = (value: unknown) => {
      if (!abort.signal.aborted) setState(previous => ({ key, source: previous.key === key ? previous.source : undefined, error: value, loading: false }));
    };
    const ready = (source: SignedMedia) => {
      if (abort.signal.aborted) return;
      setState({ key, source, loading: false });
      clearTimeout(timer);
      timer = setTimeout(() => {
        void manager.renew(resource, abort.signal).then(ready, error);
      }, Math.min(2 ** 31 - 1, Math.max(1000, source.expires_at * 1000 - Date.now() - MEDIA_RENEW_LEAD_MS)));
    };
    setState({ key, loading: true });
    void manager.resolve(resource, initial, abort.signal).then(ready, error);
    controller.current = { key, recover: async failedUrl => {
      clearTimeout(timer);
      try {
        const source = await manager.recover(resource, failedUrl, abort.signal);
        if (source) ready(source);
        else error(new Error('媒体续签后仍无法加载，请重试或切换播放方式。'));
        return source;
      } catch (failure) {
        error(failure);
        return null;
      }
    } };
    return () => {
      abort.abort();
      clearTimeout(timer);
      controller.current = null;
    };
  }, [manager, key, initial?.url, initial?.expires_at]);

  // Pass the failed element's actual URL to avoid renewing any stale onError event.
  const recover = useCallback((failedUrl: string) => controller.current?.key === key
    ? controller.current?.recover(failedUrl) ?? Promise.resolve(null) : Promise.resolve(null), [key]);
  const visible: MediaState = state.key === key ? state : { loading: Boolean(key) };
  return { ...visible, recover };
}

