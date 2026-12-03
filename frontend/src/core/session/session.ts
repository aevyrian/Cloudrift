import { ApiError, createApiClient, staleRequest } from '../api/client.ts';
import type { ApiClient } from '../api/client.ts';

export interface SessionCapabilities {
  readonly [key: string]: boolean | undefined;
  readonly history_thumbnails?: boolean;
  readonly library_v2?: boolean;
  readonly work_detail?: boolean;
  readonly work_availability?: boolean;
}

export interface AuthenticatedSession {
  readonly version: string;
  readonly capabilities: SessionCapabilities;
}

export interface SessionSnapshot {
  readonly phase: 'checking' | 'setup' | 'login' | 'ready' | 'unavailable';
  readonly authGeneration: number;
  readonly navigationScope?: string;
  readonly session?: AuthenticatedSession;
  readonly error?: ApiError;
}

export interface SessionController {
  readonly apiClient: ApiClient;
  readonly getSnapshot: () => SessionSnapshot;
  subscribe(listener: () => void): () => void;
  start(): Promise<void>;
  login(key: string): Promise<void>;
  setup(key: string): Promise<void>;
  rotateKey(key: string): Promise<void>;
  logout(): void;
}

const SESSION_KEY = 'cloudrift.ui.admin.v1';
export const ADMIN_KEY_RULES = '管理员密钥需 6–20 位，至少包含一个大写英文字母、一个小写英文字母和一个特殊符号（英文标点），数字可选，不含空白。';

export function validateNewKey(key: string, repeat = key): string | undefined {
  if (key.length < 6 || key.length > 20 || /[^!-~]/.test(key) ||
      !/[A-Z]/.test(key) || !/[a-z]/.test(key) || !/[^A-Za-z0-9]/.test(key)) return ADMIN_KEY_RULES;
  if (key !== repeat) return '两次输入的管理员密钥不一致。';
}

function readSession(raw: unknown): AuthenticatedSession {
  const obj = raw as { version?: unknown; capabilities?: unknown; setup_required?: unknown } | null;
  if (typeof obj?.version !== 'string' || !obj.version || obj.setup_required === true) {
    throw new ApiError('invalid_response', '无法确认管理员会话。');
  }
  const caps = obj.capabilities;
  return Object.freeze({
    version: obj.version,
    capabilities: Object.freeze(Object.fromEntries(
      Object.entries(caps && typeof caps === 'object' && !Array.isArray(caps) ? caps : {})
        .filter((entry): entry is [string, boolean] => typeof entry[1] === 'boolean')
    )),
  });
}

export function createSession(options: {
  origin?: string;
  fetcher?: typeof fetch;
  storage?: Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>;
} = {}): SessionController {
  const listeners = new Set<() => void>();
  let snapshot: SessionSnapshot = { phase: 'checking', authGeneration: 0 };
  let cred: string | undefined;
  let epochSignal = new AbortController();
  let operation = 0;
  let starting: Promise<void> | undefined;
  const storage = () => options.storage ?? globalThis.sessionStorage;
  const saved = (): { key: string; scope: string } | undefined => {
    try {
      const raw = storage()?.getItem(SESSION_KEY);
      if (!raw) return;
      const item = JSON.parse(raw);
      if (typeof item?.key === 'string' && /^[!-~]{1,4096}$/.test(item.key) &&
          typeof item.scope === 'string' && /^[a-f0-9]{32}$/.test(item.scope)) return item;
    } catch { /* The in-memory session remains usable. */ }
  };
  const persist = (key?: string, scope?: string) => {
    try {
      if (key && scope) storage()?.setItem(SESSION_KEY, JSON.stringify({ key, scope }));
      else storage()?.removeItem(SESSION_KEY);
    } catch { /* The in-memory session remains usable. */ }
  };
  const emit = (patch: Omit<SessionSnapshot, 'authGeneration'>, change = false) => {
    const previous = epochSignal;
    if (change) epochSignal = new AbortController();
    snapshot = { ...patch, authGeneration: snapshot.authGeneration + Number(change) };
    if (change) previous.abort();
    for (const listener of listeners) listener();
  };
  const disconnect = (error?: ApiError) => {
    operation++;
    cred = undefined;
    persist();
    emit({ phase: 'login', error }, true);
  };
  const { api, request } = createApiClient(options.origin ?? location.origin, {
    current: () => ({ generation: snapshot.authGeneration, credential: cred, signal: epochSignal.signal }),
    expire: (generation, error) => { if (generation === snapshot.authGeneration) disconnect(error); },
  }, options.fetcher);
  const verify = async (key: string) => readSession(await request('/api/auth/session', { onUnauthorized: 'ignore' }, key));
  const confirmOperation = (id: number) => { if (id !== operation) throw staleRequest(); };
  const connect = (key: string, session: AuthenticatedSession, scope?: string) => {
    const navigationScope = scope ?? Array.from(crypto.getRandomValues(new Uint32Array(4)), value => value.toString(16).padStart(8, '0')).join('');
    cred = key;
    persist(key, navigationScope);
    emit({ phase: 'ready', session, navigationScope }, true);
  };
  const start = () => {
    if (starting) return starting;
    if (snapshot.phase === 'ready') return Promise.resolve();
    const id = ++operation;
    emit({ phase: 'checking' });
    starting = (async () => {
      try {
        const status = await api.request<{ setup_required?: boolean }>('/api/auth', { authenticated: false });
        confirmOperation(id);
        if (typeof status?.setup_required !== 'boolean') throw new ApiError('invalid_response', '无法确认站点初始化状态。');
        if (status.setup_required) {
          persist();
          emit({ phase: 'setup' });
          return;
        }
        const stored = saved();
        if (stored) {
          try {
            const session = await verify(stored.key);
            confirmOperation(id);
            connect(stored.key, session, stored.scope);
            return;
          } catch (error) {
            confirmOperation(id);
            if (!(error instanceof ApiError) || ![401, 403].includes(error.status ?? 0)) throw error;
            persist();
          }
        }
        emit({ phase: 'login' });
      } catch (error) {
        if (id === operation) emit({ phase: 'unavailable', error: error instanceof ApiError ? error : undefined });
      } finally {
        starting = undefined;
      }
    })();
    return starting;
  };
  async function login(key: string) {
    if (!/^[!-~]{1,4096}$/.test(key)) throw new ApiError('invalid_request', '请输入管理员密钥。');
    const id = ++operation;
    const session = await verify(key);
    confirmOperation(id);
    connect(key, session);
  }
  function assertStrong(key: string) {
    const reason = validateNewKey(key);
    if (reason) throw new ApiError('invalid_request', reason);
  }

  return {
    apiClient: api,
    getSnapshot: () => snapshot,
    subscribe: listener => { listeners.add(listener); return () => listeners.delete(listener); },
    start,
    login,
    async setup(key) {
      assertStrong(key);
      const id = ++operation;
      await api.request('/api/auth/setup', {
        method: 'POST', body: { key }, authenticated: false,
      });
      confirmOperation(id);
      if (!cred) emit({ phase: 'login' });
      const session = await verify(key);
      confirmOperation(id);
      connect(key, session);
    },
    async rotateKey(key) {
      assertStrong(key);
      if (!cred) throw new ApiError('invalid_request', '请先登录。');
      const id = ++operation;
      await api.request('/api/auth/key', { method: 'PUT', body: { key } });
      confirmOperation(id);
      try {
        const session = await verify(key);
        confirmOperation(id);
        connect(key, session);
      } catch (error) {
        if (id === operation) disconnect(error instanceof ApiError ? error : undefined);
        throw error;
      }
    },
    logout: () => disconnect(),
  };
}

