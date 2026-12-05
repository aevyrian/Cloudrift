import { useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import type { ReactNode } from 'react';
import { Skeleton } from '../../ui/index.ts';

const compactQuery = '(max-width: 768px)';
function subscribeCompact(listener: () => void) {
  const query = window.matchMedia(compactQuery);
  query.addEventListener('change', listener);
  return () => query.removeEventListener('change', listener);
}
export function useCompactStage() {
  return useSyncExternalStore(subscribeCompact, () => window.matchMedia(compactQuery).matches, () => false);
}

export function SnapStage({ compact, ids, index, active, blocked, scope, onSelect, tail, onTail, onTailCancel, children }: {
  compact: boolean;
  ids: readonly string[];
  index: number;
  active: boolean;
  blocked: boolean;
  scope: string;
  onSelect(index: number): void;
  tail?: ReactNode;
  onTail(): void;
  onTailCancel?: () => void;
  children(visible: boolean): ReactNode;
}) {
  const scroller = useRef<HTMLDivElement>(null);
  const reached = useRef<number | null>(null);
  const lastScope = useRef<string | undefined>(undefined);
  const live = useRef({ index, blocked, onSelect, onTail, onTailCancel });
  const tailReached = useRef(false);
  const hasTail = Boolean(compact && ids.length && tail);
  const [visibleSlot, setVisibleSlot] = useState<{ scope: string; index: number; visible: number | null } | null>(null);
  useLayoutEffect(() => {
    live.current = { index, blocked, onSelect, onTail, onTailCancel };
  }, [index, blocked, onSelect, onTail, onTailCancel]);

  const visible = !compact ? (index >= 0 ? index : null)
    : visibleSlot && visibleSlot.scope === scope && visibleSlot.index === index ? visibleSlot.visible
    : index >= 0 ? index : null;

  useLayoutEffect(() => {
    const node = scroller.current;
    if (!compact) {
      if (node && node.scrollTop !== 0) node.scrollTo({ top: 0, behavior: 'instant' });
      tailReached.current = false;
      reached.current = null;
      lastScope.current = undefined;
      setVisibleSlot(prev => prev === null ? prev : null);
      return;
    }
    if (!active || !node || index < 0) return;
    if (lastScope.current !== scope || reached.current !== index) {
      // Route, next button and keyboard changes align before enabling their media.
      node.scrollTo({ top: index * node.clientHeight, behavior: 'instant' });
      tailReached.current = false;
      reached.current = index;
      lastScope.current = scope;
      setVisibleSlot(prev => prev && prev.scope === scope && prev.index === index && prev.visible === index
        ? prev : { scope, index, visible: index });
    }
  }, [compact, active, index, scope]);

  useLayoutEffect(() => {
    const node = scroller.current;
    if (!compact || !active || !node || !ids.length) return;
    let height = node.clientHeight;
    const sync = () => {
      if (!height || node.clientHeight !== height) return;
      // Uniform CSS-sized snap slots mean no per-card geometry reads or scroll-frame renders.
      const position = node.scrollTop / height;
      const candidate = Math.max(0, Math.min(ids.length - 1 + Number(hasTail), Math.round(position)));
      const centered = Math.abs(position - candidate) < 0.45;
      const current = live.current;
      const nextVisible = centered ? candidate : null;
      setVisibleSlot(prev => prev && prev.scope === scope && prev.index === current.index && prev.visible === nextVisible
        ? prev : { scope, index: current.index, visible: nextVisible });
      if (candidate < ids.length && centered && tailReached.current) {
        tailReached.current = false;
        if (candidate <= current.index) current.onTailCancel?.();
      }
      if (candidate === ids.length) {
        if (centered && !current.blocked && current.index === ids.length - 1 && !tailReached.current) {
          tailReached.current = true;
          current.onTail();
        }
        return;
      }
      if (centered && !current.blocked && candidate !== current.index && reached.current !== candidate) {
        reached.current = candidate;
        current.onSelect(candidate);
      }
    };
    const observer = typeof IntersectionObserver !== 'undefined'
      ? new IntersectionObserver(sync, { root: node, threshold: [0.55] }) : undefined;
    if (observer) for (const child of node.children) observer.observe(child);
    // Fallback for browsers without IntersectionObserver. Modern browsers use threshold changes.
    let fallback: ReturnType<typeof setTimeout> | undefined;
    const onScroll = () => { fallback ??= setTimeout(() => { fallback = undefined; sync(); }, 65); };
    if (!observer) node.addEventListener('scroll', onScroll, { passive: true });
    node.addEventListener('scrollend', sync);
    const resize = new ResizeObserver(() => {
      const next = node.clientHeight;
      if (!next || height === next) return;
      height = next;
      if (live.current.index >= 0) node.scrollTo({ top: live.current.index * height, behavior: 'instant' });
      sync();
    });
    resize.observe(node);
    sync();
    return () => {
      observer?.disconnect();
      resize.disconnect();
      clearTimeout(fallback);
      node.removeEventListener('scroll', onScroll);
      node.removeEventListener('scrollend', sync);
    };
  }, [compact, active, ids, scope, hasTail]);

  const activeSlotKey = ids.length && index >= 0 && index < ids.length ? ids[index] + ':' + index : 'cr5-empty';
  const slots = compact
    ? (ids.length ? ids.map((id, i) => <div key={id + ':' + i} className="cr5-slide" data-snap-id={id}
        data-active={i === index || undefined} aria-hidden={i !== index || visible === ids.length || undefined}
        inert={i !== index || visible === ids.length}>
        {i === index ? children(active && visible === index) : <Skeleton variant="card" />}
      </div>) : [<div key="cr5-empty" className="cr5-slide">{children(false)}</div>])
    : [<div key={activeSlotKey} className="cr5-stage-slot">{children(active)}</div>];

  return <div className={compact ? 'cr5-snap' : 'cr5-stage-flat'} ref={scroller}
    aria-label={compact ? '上下滑动浏览作品' : undefined}>
    {slots}
    {hasTail && <div className="cr5-slide cr5-slide--tail" inert={visible !== ids.length}
      aria-hidden={visible !== ids.length || undefined}>{tail}</div>}
  </div>;
}
