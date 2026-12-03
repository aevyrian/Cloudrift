
import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError } from '../contracts.ts';
import { appendUnique } from './model.ts';
import type { CursorPage, PageState } from './model.ts';

export interface ListState<T> {
  items: T[];
  cursor: string | null;
  pageState?: PageState;
  reason?: string;
  page: number;
  started: boolean;
  loading: boolean;
  error?: unknown;
}

const empty = <T,>(): ListState<T> => ({ items: [], cursor: null, page: 0, started: false, loading: false });

export function useCursorList<T>(
  key: string, active: boolean, fetchPage: (cursor: string | null, signal: AbortSignal) => Promise<CursorPage<T>>,
  identify: (item: T) => string, initial?: ListState<T>,
) {
  const store = useRef({ key, value: initial ?? empty<T>(), request: undefined as AbortController | undefined });
  const [, redraw] = useState(0);
  const current = store.current;
  const state = current.key === key ? current.value : empty<T>();

  const load = useCallback(async (reset = false): Promise<ListState<T> | undefined> => {
    if (!active) return;
    const bucket = store.current;
    if (bucket.key !== key || bucket.request) return;
    const before = reset ? empty<T>() : bucket.value;
    if (before.started && before.pageState === 'end') return before;

    const request = new AbortController();
    bucket.request = request;
    const valid = () => !request.signal.aborted && store.current === bucket;
    const set = (value: ListState<T>) => {
      bucket.value = value;
      redraw(n => n + 1);
      return value;
    };
    set({ ...before, loading: true, error: undefined });
    try {
      let scope = before;
      let packet: CursorPage<T>;
      try { packet = await fetchPage(scope.cursor, request.signal); }
      catch (error) {
        if (!(scope.cursor && valid() && error instanceof ApiError && error.code === 'cursor_mismatch')) throw error;
        scope = empty<T>();
        packet = await fetchPage(null, request.signal);
      }
      if (!valid()) return;
      const pageState = packet.page_state ?? (packet.next_cursor ? 'more' : 'end');
      if (pageState !== 'end' && (!packet.next_cursor || (packet.next_cursor === scope.cursor && pageState !== 'index_pending'))) {
        throw new Error('分页游标没有推进，请重试。');
      }
      return set({
        items: appendUnique(scope.items, packet.items, identify), cursor: packet.next_cursor,
        pageState, reason: packet.index_reason, page: scope.page + (pageState === 'index_pending' ? 0 : 1),
        loading: false, started: true,
      });
    } catch (error) {
      if (valid()) set({ ...before, loading: false, error });
    } finally {
      if (bucket.request === request) bucket.request = undefined;
    }
  }, [active, key, fetchPage, identify]);

  useEffect(() => {
    if (store.current.key !== key) {
      store.current.request?.abort();
      store.current = { key, value: empty<T>(), request: undefined };
      redraw(n => n + 1);
    }
    const bucket = store.current;
    if (active && !bucket.value.started && !bucket.value.error) void load();
    return () => {
      if (!bucket.request) return;
      bucket.request.abort();
      bucket.request = undefined;
      bucket.value = { ...bucket.value, loading: false };
    };
  }, [key, active, load]); // Initial values only seed a new query, never overwrite a retained page.

  return { state, load };
}
