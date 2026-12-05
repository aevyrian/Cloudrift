
import { useEffect, useMemo, useState } from 'react';
import type { FeatureContext, LocalWorkId } from '../contracts.ts';
import { EmptyState } from '../../ui/index.ts';
import type { ListState } from '../library/useCursorList.ts';
import { errorText, pageHint } from '../library/model.ts';
import { toLocalWorkId } from '../contracts.ts';
import type { PlayableWork } from './model.ts';

export function useWorkDetail(context: FeatureContext, id: LocalWorkId | undefined, active: boolean) {
  const api = context.apiClient;
  const key = context.authGeneration + ':' + (id ?? '');
  const [result, setResult] = useState<{ key: string; item?: PlayableWork; error?: unknown }>();
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    if (!id || !active || (result?.key === key && result.item)) return;
    const abort = new AbortController();
    setResult({ key });
    void api.request<PlayableWork>('/api/works/' + encodeURIComponent(id), { signal: abort.signal }).then(
      item => {
        // The authenticated endpoint can resolve a legacy alias to its canonical work ID.
        if (!abort.signal.aborted && api.authGeneration() === context.authGeneration) setResult({ key, item });
      },
      error => { if (!abort.signal.aborted) setResult({ key, error }); },
    );
    return () => abort.abort();
  }, [api, key, id, active, retry, context.authGeneration]);

  const same = result?.key === key ? result : undefined;
  return {
    work: same?.item,
    message: same?.error ? <EmptyState title="作品暂时无法打开" detail={errorText(same.error)}
      action={<button type="button" className="btn" onClick={() => setRetry(x => x + 1)}>重试</button>} /> : undefined,
  };
}

export function useSequence<T extends { id: string }>({
  state, load, current, position, onChange, active, blocked, scope,
}: {
  state: ListState<T>;
  load: () => Promise<ListState<T> | undefined>;
  current?: LocalWorkId;
  position?: number;
  onChange: (id: LocalWorkId, index: number) => void;
  active: boolean;
  blocked: boolean;
  scope: string;
}) {
  const ids = useMemo(() => state.items.flatMap(item => toLocalWorkId(item.id) ?? []), [state.items]);
  const index = current ? position ?? ids.indexOf(current) : -1;
  const [pending, setPending] = useState<{ id: LocalWorkId; scope: string; attempts: number }>();
  const hasPrevious = index > 0;
  const available = index >= 0 && index + 1 < ids.length;
  const hasMore = Boolean(state.cursor && state.pageState !== 'end');
  const hasNext = available || hasMore;
  const canAdvance = Boolean(active && current && !blocked && pending && pending.id === current && pending.scope === scope);

  useEffect(() => {
    if (!pending) return;
    if (!canAdvance) { setPending(undefined); return; }
    if (available) { setPending(undefined); onChange(ids[index + 1], index + 1); return; }
    if (!hasNext || state.error || pending.attempts >= 3) { setPending(undefined); return; }
    if (state.loading) return;
    const delay = state.pageState === 'index_pending' ? 1000 * 2 ** pending.attempts : pending.attempts ? 300 : 0;
    const timer = setTimeout(() => {
      setPending({ ...pending, attempts: pending.attempts + 1 });
      void load();
    }, delay);
    return () => clearTimeout(timer);
  }, [pending, canAdvance, available, index, hasNext, state.loading, state.pageState, state.page, state.error, load, onChange, ids[index + 1]]);

  const onPrevious = () => {
    setPending(undefined);
    if (hasPrevious) onChange(ids[index - 1], index - 1);
  };
  const onNext = () => {
    if (!current || !active || blocked) return;
    if (available) { setPending(undefined); onChange(ids[index + 1], index + 1); }
    else if (hasNext) {
      setPending(previous => previous?.id === current && previous.scope === scope ? previous : { id: current, scope, attempts: 0 });
      if (state.error) void load();
    }
  };
  const message = (state.loading && pending) ? <span role="status">正在载入下一条…</span>
    : state.error ? <><p role="alert">{errorText(state.error)}</p> <button className="btn" type="button" onClick={() => void load()}>重试加载</button></>
    : state.pageState === 'index_pending' || state.pageState === 'scan_pending' ? <span role="status">{pageHint(state.pageState)}</span> : undefined;
  const cancelPending = () => setPending(undefined);
  const selectIndex = (next: number) => {
    if (!active || blocked || !ids[next] || next === index) return;
    setPending(undefined);
    onChange(ids[next], next);
  };
  const tailMessage = state.error ? <><p role="alert">{errorText(state.error)}</p>
    <button className="btn" type="button" onClick={onNext}>重试加载</button></> : message;
  return { onPrevious, onNext, cancelPending, hasPrevious, hasNext, message, tailMessage, ids, index, selectIndex, scope, hasMore };
}
