
import { useEffect, useState } from 'react';
import { ApiError, routeHref, section, toAuthorIdentity, toLocalWorkId } from '../contracts.ts';
import type { AuthorIdentity, FeatureContext, PageSlotProps } from '../contracts.ts';
import { Dialog, EmptyState, Icon, Skeleton } from '../../ui/index.ts';
import { Gallery } from '../library/Gallery.tsx';
import { errorText } from '../library/model.ts';
import { useWorkDetail } from '../player/sequence.tsx';
import './authors.css';

export interface AuthorOverview {
  author_key: string;
  name: string;
  avatar_url?: string | null;
  local_work_count: number;
  latest_at?: string | null;
  registered: boolean;
  author_id?: string | null;
  subscription_enabled?: boolean | null;
}

export function authorManagementRoute(key: AuthorIdentity, authorId?: string | null) {
  return section('subscriptions', { tab: 'authors', author_key: key, ...(authorId ? { author_id: authorId } : {}) });
}

function UnresolvedAuthor({ page }: { page: PageSlotProps<'author'> }) {
  const workId = 'unresolvedWorkId' in page.route ? page.route.unresolvedWorkId : undefined;
  const { work, message } = useWorkDetail(page.context, workId, page.active);
  const known = toAuthorIdentity(work?.author_key ?? '');
  const navigate = page.context.navigate;
  useEffect(() => { if (known && page.active) navigate({ name: 'author', authorKey: known, query: {} }, { replace: true }); }, [known, page.active, navigate]);
  if (known) return null;
  return <section className="b-author-unresolved">
    {!work ? message ?? <Skeleton variant="row" label="正在核对作者身份" /> : <>
      <h2>身份待核实</h2>
      <p className="muted">这条作品没有可靠的作者身份，不会按昵称合并同名博主。</p>
      <div className="b-list-line">
        <Icon name="play" />
        <strong className="grow">{work.description || '未命名作品'}</strong>
        <button className="btn primary" type="button" disabled={!workId} onClick={() => {
          if (workId) page.context.openPlayer(workId, { route: page.route, workIds: [workId] });
        }}>播放这条</button>
      </div>
      {work.author && <button className="btn" type="button" onClick={() => navigate(section('library', { q: work.author ?? '' }))}>
        在视频库搜同名（非身份确认）
      </button>}
    </>}
  </section>;
}

function profileHref(key: AuthorIdentity) {
  return key.startsWith('sec_uid:') ? 'https://www.douyin.com/user/' + encodeURIComponent(key.slice(8)) : undefined;
}

function avatarSource(value?: string | null) {
  if (typeof value !== 'string' || !value.trim()) return undefined;
  try {
    const url = new URL(value, window.location.href);
    if (url.origin === window.location.origin && url.protocol === window.location.protocol && !url.username && !url.password) {
      return url.href;
    }
  } catch { /* No usable avatar address. */ }
  return undefined;
}

function AuthorAvatar({ source, name, context }: {
  source?: string; name?: string; context: FeatureContext;
}) {
  const path = source && new URL(source).pathname;
  const proxy = path && /^\/api\/library\/authors\/[^/]+\/avatar$/.test(path) ? path : undefined;
  const { apiClient: api, authGeneration: generation } = context;
  const [image, setImage] = useState<string>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!proxy) return;
    const abort = new AbortController();
    let objectUrl: string | undefined;
    void api.request<Blob>(proxy, { response: 'blob', signal: abort.signal, onUnauthorized: 'ignore' }).then(blob => {
      if (abort.signal.aborted || api.authGeneration() !== generation ||
          !/^image\/(?:jpeg|png|webp|gif|avif)$/.test(blob.type)) return;
      objectUrl = URL.createObjectURL(blob);
      setImage(objectUrl);
    }).catch(() => {});
    return () => { abort.abort(); if (objectUrl) URL.revokeObjectURL(objectUrl); setImage(undefined); };
  }, [api, generation, proxy]);
  const src = proxy ? image : source;
  return <span className="b-avatar b-avatar--large" aria-hidden="true">{src && !failed
    ? <img src={src} alt="" onError={() => setFailed(true)} /> : Array.from(name || '博')[0]}</span>;
}

function LegacyIndexHelp() {
  return <p className="b-author-index-help small muted">
    从「<a href={routeHref(section('settings', { group: 'storage', item: 'legacy' }))}>设置</a>」直达「存储与诊断」里的「旧库扫描」。
    还没开始就点「开始只读扫描」。如果显示「扫描中」，不用再点，等扫完再回到这个作者页。
  </p>;
}

function ProfileManagement({ context, identity, overview, onClose }: {
  context: FeatureContext; identity: AuthorIdentity; overview: AuthorOverview; onClose: () => void;
}) {
  const href = profileHref(identity);
  return <Dialog title="管理博主" onClose={onClose}>
    <div className="b-compact-form">
      <strong>{overview.name || '未命名博主'}</strong>
      <p className="muted">{overview.registered
        ? (overview.subscription_enabled ? '已登记 · 追更中' : '已登记 · 未开启追更')
        : '尚未登记。浏览主页不会自动登记或开启追更。'}</p>
      <div className="row wrap">
        <button className="btn primary" type="button" onClick={() => {
          onClose();
          context.navigate(authorManagementRoute(identity, overview.author_id));
        }}>{overview.registered ? '打开追更管理' : '前往登记博主'}</button>
        {href && <a className="btn" href={href} target="_blank" rel="noreferrer">打开抖音主页</a>}
      </div>
    </div>
  </Dialog>;
}

function KnownAuthor({ page, authorKey }: { page: PageSlotProps<'author'>; authorKey: AuthorIdentity }) {
  const { active, context } = page;
  const [state, setState] = useState<{ key: string; overview?: AuthorOverview; error?: unknown }>();
  const [revision, retry] = useState(0);
  const [manage, setManage] = useState(false);
  const key = context.authGeneration + ':' + authorKey;
  const api = context.apiClient;
  useEffect(() => {
    if (!active) return;
    const request = new AbortController();
    setState(current => current?.key === key && current.overview ? current : { key });
    void api.request<AuthorOverview>('/api/library/authors/' + encodeURIComponent(authorKey), { signal: request.signal }).then(
      overview => { if (!request.signal.aborted && api.authGeneration() === context.authGeneration) setState({ key, overview }); },
      error => { if (!request.signal.aborted) setState({ key, error }); },
    );
    return () => request.abort();
  }, [active, api, authorKey, context.authGeneration, key, revision]);

  const overview = state?.key === key ? state.overview : undefined;
  const failure = state?.key === key ? state.error : undefined;
  const identity = toAuthorIdentity(overview?.author_key ?? '') ?? authorKey;
  const avatar = avatarSource(overview?.avatar_url);
  const indexPending = failure instanceof ApiError && failure.code === 'index_pending';
  const unavailable = failure instanceof ApiError && failure.status === 404;
  return <>
    <div className="b-author-profile">
      {active && <AuthorAvatar key={key + ':' + (avatar ?? '')} source={avatar} name={overview?.name} context={context} />}
      <div className="grow">
        <h2>{overview?.name || (unavailable ? '暂无本地博主页' : '博主主页')}</h2>
        <p className="muted small b-author-key">可信身份 {identity}</p>
        {overview && <p className="muted small">{overview.local_work_count.toLocaleString()} 部本地作品 ·
          {overview.registered ? (overview.subscription_enabled ? ' 已登记，追更中' : ' 已登记，未开启追更') : ' 未登记'}</p>}
      </div>
      {overview && <button className="btn" type="button" onClick={() => setManage(true)}>管理博主</button>}
    </div>
    {!overview && !failure && <Skeleton variant="row" label="正在读取博主资料" />}
    {Boolean(failure) && <EmptyState title={indexPending ? '作者目录准备中' : '暂时无法读取博主资料'} detail={errorText(failure)}
      action={<>{indexPending && <LegacyIndexHelp />}
        <button className="btn" type="button" onClick={() => retry(x => x + 1)}>重试</button></>} />}
    <Gallery page={page} authorKey={authorKey} showStart indexPendingHelp={indexPending ? undefined : <LegacyIndexHelp />} />
    {manage && overview && <ProfileManagement context={context} identity={identity} overview={overview} onClose={() => setManage(false)} />}
  </>;
}

export function AuthorsPage(page: PageSlotProps<'author'>) {
  return <><page.Header title="博主主页" back />
    {'authorKey' in page.route ? <KnownAuthor key={page.route.authorKey} page={page} authorKey={page.route.authorKey} /> : <UnresolvedAuthor page={page} />}
  </>;
}
