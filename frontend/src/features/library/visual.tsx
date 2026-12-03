
import { useEffect, useMemo, useRef, useState } from 'react';
import type { RefObject } from 'react';
import { signedMediaFromUrl, useMediaUrl } from '../contracts.ts';
import type { FeatureContext, SignedMedia, MediaResource } from '../contracts.ts';
import { Icon } from '../../ui/index.ts';
import { mediaTime } from '../player/model.ts';
import type { GalleryWork } from './model.ts';

interface Observation {
  observer: IntersectionObserver;
  listeners: Map<Element, (near: boolean) => void>;
}
const observers = new Map<Element | null, Map<string, Observation>>();

function observeNear(node: Element, root: Element | null, margin: string, update: (near: boolean) => void) {
  const group = observers.get(root) ?? new Map<string, Observation>();
  if (!observers.has(root)) observers.set(root, group);
  let entry = group.get(margin);
  if (!entry) {
    const listeners = new Map<Element, (near: boolean) => void>();
    const observer = new IntersectionObserver(entries => {
      for (const record of entries) listeners.get(record.target)?.(record.isIntersecting);
    }, { root, rootMargin: margin });
    entry = { observer, listeners };
    group.set(margin, entry);
  }
  const { observer, listeners } = entry;
  listeners.set(node, update);
  observer.observe(node);
  return () => {
    listeners.delete(node);
    observer.unobserve(node);
    if (!listeners.size) { observer.disconnect(); group.delete(margin); }
    if (!group.size) observers.delete(root);
  };
}

export function useNearViewport(ref: RefObject<Element | null>, root: Element | null, active: boolean, margin = '240px 0px') {
  const [near, setNear] = useState(false);
  useEffect(() => {
    if (!active || !ref.current) { setNear(false); return; }
    if (typeof IntersectionObserver === 'undefined') { setNear(true); return; }
    return observeNear(ref.current, root, margin, setNear);
  }, [ref, root, active, margin]);
  return active && near;
}

function coverSource(work: GalleryWork, origin: string): { initial: SignedMedia; resource: MediaResource } | undefined {
  if (!work.cover) return;
  try {
    const initial = signedMediaFromUrl(work.cover, origin);
    const path = new URL(initial.url, origin);
    const [workId, index] = path.pathname.split('/').slice(3);
    if (workId === work.id && /^\d+$/.test(index ?? '') && !path.searchParams.has('compatible')) {
      return { initial, resource: { kind: 'work-original', workId, index: Number(index) } };
    }
  } catch { /* Keep the same reserved cover slot for an unsigned or external asset. */ }
}

export function Cover({ work, context, active, root }: { work: GalleryWork; context: FeatureContext; active: boolean; root: Element | null }) {
  const ref = useRef<HTMLSpanElement>(null);
  const candidate = useMemo(() => coverSource(work, context.apiClient.origin), [work, context.apiClient.origin]);
  const near = useNearViewport(ref, root, active && Boolean(candidate));
  const media = useMediaUrl(context.media, near ? candidate?.resource : undefined, candidate?.initial);
  const [failed, setFailed] = useState<string>();
  const url = media.source?.url;
  return <span ref={ref} className="b-cover">
    {near && url && url !== failed
      ? <img src={url} alt="" loading="lazy" decoding="async" onError={() => {
        setFailed(url);
        void media.recover(url);
      }} />
      : <Icon name={work.image_count ? 'grid' : 'play'} />}
    {work.image_count ? <span className="b-cover-meta">{work.image_count} 张</span>
      : (work.duration_s != null && work.duration_s > 0) ? <span className="b-cover-meta">{mediaTime(work.duration_s)}</span> : null}
  </span>;
}
