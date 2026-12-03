import { ApiError, staleRequest } from '../api/client.ts';
import type { ApiClient } from '../api/client.ts';

export type MediaResource =
  | { readonly kind: 'work-original' | 'work-compatible'; readonly workId: string; readonly index: number }
  | { readonly kind: 'comment-asset'; readonly workId: string; readonly assetId: string };

export interface SignedMedia {
  readonly url: string;
  /** Unix seconds, as returned by the backend. */
  readonly expires_at: number;
}

const workId = '(?:[0-9]{1,32}|legacy-[a-f0-9]{24})';
const assetId = '[a-f0-9]{32,64}';
const workPath = new RegExp('^/api/media/' + workId + '/(0|[1-9][0-9]{0,9})$');
const assetPath = new RegExp('^/api/comment-assets/' + assetId + '$');
const invalidUrl = () => new ApiError('invalid_response', '媒体地址无效或不属于本站。');
export const MEDIA_RENEW_LEAD_MS = 30_000;

export function validateMediaUrl(value: string, origin = location.origin): string {
  if (typeof value !== 'string' || /[\\\x00-\x20\x7f#]/.test(value) || value.startsWith('//') ||
      !/^(?:\/api\/|https?:\/\/)/i.test(value)) throw invalidUrl();
  const rawPath = value.replace(/^https?:\/\/[^/?#]+/i, '').split('?', 1)[0];
  const work = workPath.exec(rawPath);
  if ((!work && !assetPath.test(rawPath)) || (work && Number(work[1]) > 2 ** 31 - 1)) throw invalidUrl();
  const issuer = new URL(origin).origin;
  let url: URL;
  try { url = new URL(value, issuer); } catch { throw invalidUrl(); }
  if (url.origin !== issuer || url.username || url.password || url.pathname !== rawPath) throw invalidUrl();
  const params = [...url.searchParams];
  const exp = url.searchParams.get('exp') ?? '';
  const sig = url.searchParams.get('sig') ?? '';
  if (new Set(params.map(([key]) => key)).size !== params.length ||
      !/^[1-9][0-9]{0,15}$/.test(exp) || !Number.isSafeInteger(Number(exp) * 1000) ||
      !/^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$/.test(sig) ||
      params.some(([key, val]) => key !== 'exp' && key !== 'sig' && !(key === 'compatible' && work && val === 'true'))) {
    throw invalidUrl();
  }
  return url.pathname + url.search;
}

/** Use this with a gallery card's signed cover URL (which has no separate expires_at field). */
export function signedMediaFromUrl(value: string, origin = location.origin): SignedMedia {
  const url = validateMediaUrl(value, origin);
  return { url, expires_at: Number(new URL(url, origin).searchParams.get('exp')) };
}

function transferPath(resource: MediaResource) {
  if (!resource.workId || resource.workId.length > 128) {
    throw new ApiError('invalid_request', '作品编号无效。');
  }
  const path = resource.kind === 'comment-asset'
    ? '/api/comment-assets/' + resource.assetId
    : '/api/media/' + resource.workId + '/' + resource.index;
  if (!workPath.test(path) && !assetPath.test(path) ||
      (resource.kind !== 'comment-asset' && resource.index > 2 ** 31 - 1)) {
    throw new ApiError('invalid_request', '媒体资源编号无效。');
  }
  return path;
}

function verify(resource: MediaResource, signed: SignedMedia, origin: string): SignedMedia {
  const parsed = signedMediaFromUrl(signed?.url, origin);
  const url = new URL(parsed.url, origin);
  if (url.pathname !== transferPath(resource) || parsed.expires_at !== signed.expires_at ||
      url.searchParams.has('compatible') !== (resource.kind === 'work-compatible')) throw invalidUrl();
  return parsed;
}

interface Entry {
  signed?: SignedMedia;
  pending?: Promise<SignedMedia>;
  recovery?: Promise<SignedMedia | null>;
  recovered?: boolean;
}

function observe<T>(operation: Promise<T>, signal?: AbortSignal): Promise<T> {
  if (!signal) return operation;
  return new Promise<T>((resolve, reject) => {
    const cancel = () => reject(signal.reason ?? staleRequest());
    if (signal.aborted) cancel();
    else signal.addEventListener('abort', cancel, { once: true });
    operation.then(value => { if (!signal.aborted) resolve(value); }, reject)
      .finally(() => signal.removeEventListener('abort', cancel));
  });
}

export class MediaUrlManager {
  private readonly entries = new Map<string, Entry>();
  private authGeneration = -1;

  private readonly api: ApiClient;
  private readonly now: () => number;

  constructor(api: ApiClient, now = Date.now) {
    this.api = api;
    this.now = now;
  }

  private entry(resource: MediaResource): Entry {
    const current = this.api.authGeneration();
    if (current !== this.authGeneration) {
      this.entries.clear();
      this.authGeneration = current;
    }
    const key = JSON.stringify([resource.kind, resource.workId, transferPath(resource)]);
    const existing = this.entries.get(key);
    if (existing) {
      this.entries.delete(key);
      this.entries.set(key, existing);
      return existing;
    }
    const entry: Entry = {};
    this.entries.set(key, entry);
    if (this.entries.size > 256) {
      for (const [old, cached] of this.entries) {
        if (!cached.pending && old !== key) { this.entries.delete(old); break; }
      }
    }
    return entry;
  }

  private request(resource: MediaResource, entry: Entry): Promise<SignedMedia> {
    if (entry.pending) return entry.pending;
    const generation = this.api.authGeneration();
    entry.pending = this.api.request<SignedMedia>('/api/media/sign', {
      method: 'POST',
      body: {
        kind: resource.kind,
        work_id: resource.workId,
        index: resource.kind === 'comment-asset' ? resource.assetId : resource.index,
      },
      onUnauthorized: 'ignore',
    }).then(signed => {
      if (this.api.authGeneration() !== generation) throw staleRequest();
      const checked = verify(resource, signed, this.api.origin);
      if (checked.expires_at * 1000 <= this.now()) throw invalidUrl();
      return (entry.signed = checked);
    }).finally(() => { entry.pending = undefined; });
    return entry.pending;
  }

  async resolve(resource: MediaResource, initial?: SignedMedia, signal?: AbortSignal): Promise<SignedMedia> {
    signal?.throwIfAborted();
    const entry = this.entry(resource);
    if (initial) {
      const checked = verify(resource, initial, this.api.origin);
      if (!entry.signed || checked.expires_at > entry.signed.expires_at) entry.signed = checked;
    }
    if (entry.signed && entry.signed.expires_at * 1000 - this.now() > MEDIA_RENEW_LEAD_MS) return entry.signed;
    return observe(this.request(resource, entry), signal);
  }

  /** Explicit refresh, e.g. on a timer or when the user presses Retry. */
  async renew(resource: MediaResource, signal?: AbortSignal): Promise<SignedMedia> {
    signal?.throwIfAborted();
    const entry = this.entry(resource);
    const signed = await observe(this.request(resource, entry), signal);
    entry.recovered = false;
    return signed;
  }

  /** Called on a media element or transfer error, never retries a renewed URL in a loop. */
  async recover(resource: MediaResource, failedUrl: string, signal?: AbortSignal): Promise<SignedMedia | null> {
    signal?.throwIfAborted();
    const entry = this.entry(resource);
    const checked = verify(resource, signedMediaFromUrl(failedUrl, this.api.origin), this.api.origin);
    if (entry.recovery) return observe(entry.recovery, signal);
    if (entry.signed && checked.url !== entry.signed.url && entry.signed.expires_at * 1000 > this.now()) return entry.signed;
    if (entry.recovered) return null;
    entry.recovered = true;
    entry.recovery = this.request(resource, entry).then(signed => {
      if (signed.url === checked.url) return null;
      return signed;
    }).finally(() => { entry.recovery = undefined; });
    return observe(entry.recovery, signal);
  }
}

