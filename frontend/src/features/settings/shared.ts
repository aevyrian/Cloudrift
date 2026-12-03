import { useEffect, useRef, useState } from 'react';
import { ApiError } from '../../core/api/client.ts';

export function errorText(error: unknown) {
  return error instanceof Error && error.message ? error.message : '操作失败，请稍后重试。';
}
export function dateLabel(value?: string | number | null) {
  if (!value) return '暂无';
  const date = new Date(typeof value === 'number' && value < 1e12 ? value * 1000 : value);
  return Number.isNaN(date.getTime()) ? '暂无' : date.toLocaleString('zh-CN', {
    month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
  });
}
export function downloadBlob(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url; a.download = name;
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}
export function useAction() {
  const inFlight = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => () => { inFlight.current?.abort(); inFlight.current = null; }, []);
  return { busy, error, clear: () => setError(''), run: async (task: (signal: AbortSignal) => Promise<unknown>) => {
    if (inFlight.current) return;
    const abort = new AbortController(); inFlight.current = abort;
    setError(''); setBusy(true);
    try { await task(abort.signal); }
    catch (e) { if (!abort.signal.aborted) setError(errorText(e)); }
    finally {
      if (inFlight.current === abort) { inFlight.current = null; setBusy(false); }
    }
  } };
}
export function usePoll(active: boolean, interval: number, load: (signal: AbortSignal) => Promise<void>, deps: readonly unknown[], delay = 0) {
  const latest = useRef(load);
  latest.current = load;
  const [error, setError] = useState('');
  const [updatedAt, setUpdatedAt] = useState<number>();
  useEffect(() => {
    if (!active) return;
    setError('');
    let timer: ReturnType<typeof setTimeout>;
    let stopped = false;
    let request: AbortController | undefined;
    let oneShotComplete = false;
    let retryUntil = 0;
    async function tick() {
      if (stopped || document.hidden || request || oneShotComplete) return;
      if (retryUntil > Date.now()) { timer = setTimeout(tick, retryUntil - Date.now()); return; }
      const abort = new AbortController(); request = abort;
      let wait = interval;
      try {
        await latest.current(abort.signal);
        if (!abort.signal.aborted) { oneShotComplete = interval === 0; setError(''); setUpdatedAt(Date.now()); }
      } catch (e) {
        if (!abort.signal.aborted) {
          setError(errorText(e));
          if (e instanceof ApiError && e.status === 429 && interval) {
            wait = Math.max(wait, (e.retryAfterSeconds ?? 30) * 1000);
            retryUntil = Date.now() + wait;
          }
          if (e instanceof ApiError && e.status === 404 && !interval) oneShotComplete = true;
        }
      } finally {
        if (request === abort) request = undefined;
        if (wait && !stopped) timer = setTimeout(tick, wait);
      }
    }
    const onVisible = () => {
      clearTimeout(timer);
      if (!document.hidden) void tick();
    };
    document.addEventListener('visibilitychange', onVisible);
    if (delay) timer = setTimeout(tick, delay); else void tick();
    return () => {
      stopped = true; clearTimeout(timer); request?.abort();
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [active, interval, delay, ...deps]);
  return { error, updatedAt };
}
