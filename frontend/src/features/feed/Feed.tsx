
import { useCallback, useMemo, useState } from 'react';
import { toLocalWorkId } from '../contracts.ts';
import type { FeatureContext, LocalWorkId, PageSlotProps } from '../contracts.ts';
import { EmptyState } from '../../ui/index.ts';
import { fetchGalleryPage } from '../library/catalog.ts';
import { byWorkId } from '../library/model.ts';
import type { GalleryWork, LibraryQuery } from '../library/model.ts';
import { useCursorList } from '../library/useCursorList.ts';
import type { ListState } from '../library/useCursorList.ts';
import { Stage } from '../player/Stage.tsx';
import type { PlaybackResume } from '../player/model.ts';
import { useSequence, useWorkDetail } from '../player/sequence.tsx';

interface FeedResume {
  generation: number;
  seed: number;
  mode: 'random' | 'latest';
  selected?: LocalWorkId;
  state: ListState<GalleryWork>;
  media?: { position?: PlaybackResume; item: number };
}
const resume = new WeakMap<FeatureContext['apiClient'], FeedResume>();
const seedValue = () => crypto.getRandomValues(new Uint32Array(1))[0];

export function FeedPage({ context, active, activePanel, Header, setPresentation }: PageSlotProps<'feed'>) {
  const api = context.apiClient;
  const saved = resume.get(api);
  const [first] = useState(() => {
    resume.delete(api);
    return saved?.generation === context.authGeneration ? saved : undefined;
  });
  const [mode, setMode] = useState<'random' | 'latest'>(first?.mode ?? 'random');
  const [seed, setSeed] = useState(() => first?.seed ?? seedValue());
  const [selected, setSelected] = useState<LocalWorkId | undefined>(first?.selected);
  const [initialMedia, setInitialMedia] = useState(first?.media);
  const query = useMemo<LibraryQuery>(() => ({ view: 'gallery', mode, limit: 12, ...(mode === 'random' ? { seed } : {}) }), [mode, seed]);
  const scope = JSON.stringify([context.authGeneration, query]);
  const fetchPage = useCallback((cursor: string | null, signal: AbortSignal) => fetchGalleryPage(api, query, cursor, signal), [api, query]);
  const { state, load } = useCursorList(scope, active, fetchPage, byWorkId, first?.state);
  const id = selected && state.items.some(work => work.id === selected) ? selected : toLocalWorkId(state.items[0]?.id ?? '');
  const { work, message } = useWorkDetail(context, id, active);
  const onChange = useCallback((id: LocalWorkId) => { setSelected(id); setInitialMedia(undefined); }, []);
  const sequence = useSequence({ state, load, current: id, onChange, active, blocked: Boolean(activePanel), scope });
  const shuffle = () => {
    setSelected(undefined);
    setInitialMedia(undefined);
    if (mode === 'latest') void load(true);
    else setSeed(seedValue());
  };
  const chrome = <div className="b-feed-chrome">
    <Header mediaStage />
    <div className="b-feed-actions">
      <select className="btn b-feed-order" aria-label="刷视频顺序" value={mode} onChange={event => {
        setSelected(undefined);
        setInitialMedia(undefined);
        setMode(event.target.value === 'latest' ? 'latest' : 'random');
      }}><option value="random">随机推荐</option><option value="latest">最近入库</option></select>
      <button className="btn" type="button" onClick={shuffle}>{mode === 'random' ? '换一批' : '刷新'}</button>
    </div>
  </div>;
  const empty = !id && state.started && state.pageState === 'end'
    ? <EmptyState title="还没有可刷的作品" action={<button className="btn" type="button" onClick={shuffle}>刷新</button>} />
    : !id && (state.pageState === 'scan_pending' || state.pageState === 'index_pending') && !state.loading
      ? <EmptyState title="暂未载入作品" detail="索引可能还在准备，可以继续检索。"
        action={<button className="btn" type="button" onClick={() => void load()}>继续检索</button>} /> : undefined;
  return <Stage {...sequence} context={context} active={active} activePanel={activePanel}
    message={message ?? empty ?? sequence.message} work={work} setPresentation={setPresentation} chrome={chrome}
    initialResume={initialMedia}
    saveAuthorResume={media => resume.set(api, { generation: context.authGeneration, seed, mode, selected: id,
      state: { ...state, loading: false }, media })} />;
}
