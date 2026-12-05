import { useEffect, useState } from 'react';
import { MEDIA_RENEW_LEAD_MS, signedMediaFromUrl } from '../../core/media/media.ts';
import type { MediaResource, MediaUrlManager, SignedMedia } from '../../core/media/media.ts';
import type { FeedWork } from './model.ts';

interface CoverTarget {
  readonly initial: SignedMedia;
  readonly resource: MediaResource;
}

/** Keep a verified transfer target even if its original capability has expired. */
export function coverTarget(work: FeedWork, origin: string): CoverTarget | undefined {
  const index = work.cover?.index;
  if (!work.cover || typeof index !== 'number' || !Number.isInteger(index) || index < 0 || index > 2 ** 31 - 1) return;
  try {
    const initial = signedMediaFromUrl(work.cover.url, origin);
    const url = new URL(initial.url, origin);
    if (url.pathname !== '/api/media/' + work.work_id + '/' + index
      || url.searchParams.has('compatible') || initial.expires_at !== work.cover.expires_at) return;
    return { initial, resource: { kind: 'work-original', workId: work.work_id, index } };
  } catch { /* No transfer or renewal for malformed or foreign capability URLs. */ }
}

const queue = new WeakMap<MediaUrlManager, Promise<unknown>>();
function resolveCover(manager: MediaUrlManager, target: CoverTarget, signal: AbortSignal) {
  // Many cards can share an expiry second. Let one visible card at a time ask the shared manager.
  const pending = (queue.get(manager) ?? Promise.resolve()).then(async () => {
    signal.throwIfAborted();
    // Stop waiting on a stalled sign without aborting the manager's shared request for other consumers.
    const observer = new AbortController();
    const cancel = () => observer.abort();
    signal.addEventListener('abort', cancel, { once: true });
    const deadline = setTimeout(cancel, 6000);
    try { return await manager.resolve(target.resource, target.initial, observer.signal); }
    finally {
      clearTimeout(deadline);
      signal.removeEventListener('abort', cancel);
    }
  });
  queue.set(manager, pending.catch(() => undefined));
  return pending;
}

interface Resolution {
  key: string;
  generation: number;
  signed: SignedMedia;
  failed?: boolean;
}

export function useSubscriptionCover(manager: MediaUrlManager, target: CoverTarget | undefined, near: boolean,
                                     generation: number, currentGeneration: () => number) {
  const [resolution, setResolution] = useState<Resolution>();
  const [broken, setBroken] = useState<{ url: string; generation: number }>();
  const key = target?.initial.url;
  const saved = resolution && resolution.key === key && resolution.generation === generation ? resolution : undefined;
  const signed = saved?.signed ?? target?.initial;
  const mayUseImage = Boolean(signed && !saved?.failed && !(broken?.generation === generation && broken.url === signed.url));
  const fresh = Boolean(signed && signed.expires_at * 1000 > Date.now());

  useEffect(() => {
    if (!target || !key || !signed || !near || !mayUseImage) return;
    let timer: ReturnType<typeof setTimeout>;
    let attempt: AbortController | undefined;
    const stop = () => {
      clearTimeout(timer);
      attempt?.abort();
    };
    const arm = () => {
      stop();
      if (document.visibilityState === 'hidden' || currentGeneration() !== generation) return;
      timer = setTimeout(() => {
        if (document.visibilityState === 'hidden' || currentGeneration() !== generation) return;
        if (signed.expires_at * 1000 > Date.now()) { arm(); return; }
        const owner = attempt = new AbortController();
        const current = () => !owner.signal.aborted && currentGeneration() === generation;
        const failed = () => { if (current()) setResolution({ key, generation, signed, failed: true }); };
        // Re-render now, before a potentially slow renewal, so the expired image is no longer mounted.
        setResolution({ key, generation, signed });
        void resolveCover(manager, target, owner.signal).then(next => {
          if (!current()) return;
          // The manager verifies the exact work, original asset type and index in the response.
          if (next.expires_at * 1000 - Date.now() <= MEDIA_RENEW_LEAD_MS) failed();
          else setResolution({ key, generation, signed: next });
        }, failed);
      }, Math.max(0, Math.min(2 ** 31 - 1, signed.expires_at * 1000 - Date.now())));
    };
    arm();
    document.addEventListener('visibilitychange', arm);
    return () => { stop(); document.removeEventListener('visibilitychange', arm); };
  }, [manager, key, signed?.url, signed?.expires_at, near, mayUseImage, generation, currentGeneration]);

  return {
    image: near && mayUseImage && fresh ? signed?.url : undefined,
    preferImage: mayUseImage,
    markBroken: (url: string) => {
      // A transfer started while fresh can fail at the expiry boundary. Let the expiry timer renew it.
      if (signed?.url === url && signed.expires_at * 1000 > Date.now() && currentGeneration() === generation) {
        setBroken({ url, generation });
      }
    },
  };
}
