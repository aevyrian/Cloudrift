import type { ApiClient } from '../../core/api/client.ts';
import type { FeedWork } from './model.ts';

const MAX_BYTES = 2 * 1024 * 1024;
const FRAME_CACHE_LIMIT = 96;
const FRAME_TTL = 5 * 60_000;
const DEADLINE = 6000;

export function videoPreviewPath(work: FeedWork) {
  if (!/^[0-9]{1,32}$/.test(work.work_id)) return;
  const expected = '/api/subscriptions/feed/' + work.work_id + '/video-preview';
  if (work.video_preview_url === expected) return expected;
}

interface FrameEntry { frame: Blob | null; expires: number }
interface Queue {
  generation: number;
  tail: Promise<unknown>;
  frames: Map<string, FrameEntry>;
}
const queues = new WeakMap<ApiClient, Queue>();

function encodeFrame(canvas: HTMLCanvasElement, signal: AbortSignal): Promise<Blob | null> {
  return new Promise((resolve, reject) => {
    signal.throwIfAborted();
    let settled = false;
    const settle = (complete: () => void) => {
      if (settled) return;
      settled = true;
      signal.removeEventListener('abort', abort);
      complete();
    };
    const abort = () => settle(() => reject(signal.reason));
    signal.addEventListener('abort', abort, { once: true });
    try { canvas.toBlob(blob => settle(() => resolve(blob)), 'image/webp', 0.76); }
    catch (failure) { settle(() => reject(failure)); }
  });
}

async function firstFrame(blob: Blob, signal: AbortSignal): Promise<Blob | null> {
  if (!blob || !/^video\/(?:mp4|quicktime|webm)$/.test(blob.type) || blob.size < 1 || blob.size > MAX_BYTES) return null;
  signal.throwIfAborted();
  const url = URL.createObjectURL(blob);
  const video = document.createElement('video');
  video.muted = true;
  video.playsInline = true;
  video.preload = 'auto';
  try {
    await new Promise<void>((resolve, reject) => {
      const abort = () => finish(() => reject(signal.reason));
      const finish = (settle: () => void) => {
        signal.removeEventListener('abort', abort);
        video.onloadeddata = video.onerror = null;
        settle();
      };
      video.onloadeddata = () => finish(resolve);
      video.onerror = () => finish(() => reject(new Error('Video preview decode failed')));
      signal.addEventListener('abort', abort, { once: true });
      video.src = url;
    });
    signal.throwIfAborted();
    if (!video.videoWidth || !video.videoHeight) return null;
    const scale = Math.min(1, 320 / Math.max(video.videoWidth, video.videoHeight));
    const canvas = document.createElement('canvas');
    canvas.width = Math.max(1, Math.round(video.videoWidth * scale));
    canvas.height = Math.max(1, Math.round(video.videoHeight * scale));
    const drawing = canvas.getContext('2d');
    if (!drawing) return null;
    drawing.drawImage(video, 0, 0, canvas.width, canvas.height);
    const frame = await encodeFrame(canvas, signal);
    signal.throwIfAborted();
    return frame && frame.size <= 64 * 1024 ? frame : null;
  } finally {
    video.removeAttribute('src');
    video.load();
    URL.revokeObjectURL(url);
  }
}

/** Serial, viewport-gated decoding. Failures are cached too, without storing media on disk. */
export function loadVideoFrame(api: ApiClient, path: string, signal: AbortSignal): Promise<Blob | null> {
  const generation = api.authGeneration();
  let queue = queues.get(api);
  if (!queue || queue.generation !== generation) {
    queue = { generation, tail: Promise.resolve(), frames: new Map() };
    queues.set(api, queue);
  }
  const { frames } = queue;
  const current = () => !signal.aborted && generation === api.authGeneration();
  const pending = queue.tail.then(async () => {
    if (!current()) return null;
    const hit = frames.get(path);
    frames.delete(path);
    if (hit && hit.expires > Date.now()) {
      frames.set(path, hit);
      return hit.frame;
    }
    const abort = new AbortController();
    const cancel = () => abort.abort();
    const timer = setTimeout(cancel, DEADLINE);
    signal.addEventListener('abort', cancel, { once: true });
    let frame = null;
    try {
      const blob = await api.request<Blob>(path, {
        response: 'blob', signal: abort.signal, onUnauthorized: 'ignore',
      });
      frame = await firstFrame(blob, abort.signal);
    } catch { /* Leave the same-sized placeholder, and do not repeat the failed load. */ }
    finally {
      clearTimeout(timer);
      signal.removeEventListener('abort', cancel);
    }
    if (!current()) return null;
    frames.set(path, { frame, expires: Date.now() + FRAME_TTL });
    if (frames.size > FRAME_CACHE_LIMIT) {
      const oldest = frames.keys().next().value;
      if (oldest !== undefined) frames.delete(oldest);
    }
    return frame;
  });
  queue.tail = pending.catch(() => null);
  return pending;
}
