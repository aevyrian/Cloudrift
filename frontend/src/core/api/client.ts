export type ApiFailure = 'http' | 'network' | 'invalid_request' | 'invalid_response';

export class ApiError extends Error {
  readonly kind: ApiFailure;
  readonly status?: number;
  readonly code?: string;
  readonly retryAfterSeconds?: number;
  readonly retryAt?: number;

  constructor(kind: ApiFailure, message: string, meta: {
    status?: number; code?: string; retryAfterSeconds?: number; retryAt?: number;
  } = {}) {
    super(message);
    this.name = 'ApiError';
    this.kind = kind;
    this.status = meta.status;
    this.code = meta.code;
    this.retryAfterSeconds = meta.retryAfterSeconds;
    this.retryAt = meta.retryAt;
  }
}

export interface ApiRequestOptions {
  readonly method?: 'GET' | 'HEAD' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';
  readonly body?: unknown;
  readonly signal?: AbortSignal;
  readonly headers?: HeadersInit;
  readonly authenticated?: boolean;
  readonly onUnauthorized?: 'logout' | 'ignore';
  readonly response?: 'json' | 'blob' | 'void';
}

export interface ApiClient {
  readonly origin: string;
  readonly authGeneration: () => number;
  request<T = void>(path: string, options?: ApiRequestOptions): Promise<T>;
}

export function parseRetryAfter(value: string | null, now = Date.now()): number | undefined {
  if (!value) return;
  const delta = /^\d+$/.test(value) ? Number(value) : (Date.parse(value) - now) / 1000;
  if (Number.isFinite(delta) && Number.isSafeInteger(Math.ceil(delta * 1000))) {
    return Math.max(0, Math.ceil(delta));
  }
}

export const staleRequest = () => new DOMException('登录状态已变化', 'AbortError');

function requestUrl(path: string, origin: string) {
  const rawPath = path.split(/[?#]/, 1)[0];
  if (!/^\/(?:api\/|health$)/.test(rawPath) || /[\\\x00-\x20\x7f]/.test(path) ||
      rawPath.split('/').some(segment => /^(?:\.|%2e){1,2}$/i.test(segment)) ||
      /%(?:2f|5c)/i.test(rawPath) || path.includes('#')) {
    throw new ApiError('invalid_request', '只能请求受控的同源 API');
  }
  const url = new URL(path, origin);
  if (url.origin !== origin || [...url.searchParams.keys()].some(key => /^token$/i.test(key))) {
    throw new ApiError('invalid_request', '请求地址不能包含访问密钥或外部域名');
  }
  return url;
}

interface ApiAuthority {
  current(): { readonly generation: number; readonly credential?: string; readonly signal: AbortSignal };
  expire(generation: number, error: ApiError): void;
}

export function createApiClient(origin: string, authority: ApiAuthority, fetcher = globalThis.fetch.bind(globalThis)) {
  origin = new URL(origin).origin;

  async function request<T = void>(path: string, options: ApiRequestOptions = {}, candidate?: string): Promise<T> {
    const url = requestUrl(path, origin);
    const { generation, credential, signal: sessionSignal } = authority.current();
    const headers = new Headers(options.headers);
    headers.delete('Authorization');
    const bearer = candidate ?? (options.authenticated === false ? undefined : credential);
    if (bearer) headers.set('Authorization', 'Bearer ' + bearer);
    if (options.body !== undefined) headers.set('Content-Type', 'application/json');
    const guard = () => {
      if (generation !== authority.current().generation) throw staleRequest();
      options.signal?.throwIfAborted();
      sessionSignal.throwIfAborted();
    };
    // Forward cancellation without needing AbortSignal.any on iOS 16.4.
    const aborter = new AbortController();
    const cancel = () => aborter.abort();
    options.signal?.addEventListener('abort', cancel, { once: true });
    sessionSignal.addEventListener('abort', cancel, { once: true });
    try {
      guard();
      let response: Response;
      try {
        response = await fetcher(url.href, {
          method: options.method ?? 'GET',
          headers,
          body: options.body === undefined ? undefined : JSON.stringify(options.body),
          cache: 'no-store',
          credentials: 'same-origin',
          redirect: 'error',
          signal: aborter.signal,
        });
      } catch {
        guard();
        throw new ApiError('network', '无法连接本站，请检查网络后重试。');
      }
      guard();
      if (!response.ok) {
        const data = await response.json().catch(() => null);
        guard();
        const now = Date.now();
        const retry = response.status === 429 ? parseRetryAfter(response.headers.get('Retry-After'), now) : undefined;
        const detail = typeof data?.detail === 'string' ? data.detail : undefined;
        const message = detail ?? ({
          401: '认证凭据无效或已失效。',
          403: '当前会话没有执行此操作的权限。',
          429: '请求过于频繁，请稍后重试。',
        }[response.status] || '请求失败（' + response.status + '）。');
        const error = new ApiError('http', message, {
          status: response.status,
          code: typeof data?.code === 'string' ? data.code : undefined,
          retryAfterSeconds: retry,
          retryAt: retry === undefined ? undefined : now + retry * 1000,
        });
        if (response.status === 401 && bearer && !candidate && url.pathname !== '/api/auth/setup' &&
            options.onUnauthorized !== 'ignore') authority.expire(generation, error);
        throw error;
      }
      if (response.status === 204 || options.method === 'HEAD' || options.response === 'void') return undefined as T;
      try {
        const data = options.response === 'blob' ? await response.blob() : await response.json();
        guard();
        return data as T;
      } catch {
        guard();
        throw new ApiError('invalid_response', '站点返回了无法识别的内容。');
      }
    } finally {
      options.signal?.removeEventListener('abort', cancel);
      sessionSignal.removeEventListener('abort', cancel);
    }
  }

  const api: ApiClient = { origin, authGeneration: () => authority.current().generation, request: (path, options) => request(path, options) };
  return { api, request };
}

