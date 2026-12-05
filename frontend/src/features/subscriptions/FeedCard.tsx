import { useEffect, useRef, useState } from 'react';
import type { ApiClient } from '../../core/api/client.ts';
import type { MediaUrlManager } from '../../core/media/media.ts';
import { Icon } from '../../ui/index.ts';
import { useNearViewport } from '../library/visual.tsx';
import { dateLabel } from '../settings/shared.ts';
import { loadVideoFrame, videoPreviewPath } from './cardPreview.ts';
import { coverTarget, useSubscriptionCover } from './useSubscriptionCover.ts';
import type { FeedWork } from './model.ts';

export function FeedCard({ work, api, manager, generation, active, root, play }: {
  work: FeedWork; api: ApiClient; manager: MediaUrlManager; generation: number;
  active: boolean; root: Element | null; play(): void;
}) {
  const ref = useRef<HTMLSpanElement>(null);
  const target = coverTarget(work, api.origin);
  const video = videoPreviewPath(work);
  const near = useNearViewport(ref, root, active && Boolean(target || video), '0px');
  const { image, preferImage, markBroken } = useSubscriptionCover(manager, target, near, generation, api.authGeneration);
  const preview = preferImage ? undefined : video;
  const [frame, setFrame] = useState<{ url: string; path: string; generation: number }>();
  useEffect(() => {
    if (!near || !preview) return;
    const abort = new AbortController();
    let url: string | undefined;
    void loadVideoFrame(api, preview, abort.signal).then(blob => {
      if (abort.signal.aborted || !blob || api.authGeneration() !== generation) return;
      url = URL.createObjectURL(blob);
      setFrame({ url, path: preview, generation });
    }).catch(() => {});
    return () => {
      abort.abort();
      if (url) {
        URL.revokeObjectURL(url);
        setFrame(current => current?.url === url ? undefined : current);
      }
    };
  }, [api, near, preview, generation]);

  return <button type="button" className="pc-feed-card" data-work-id={work.work_id} onClick={play}>
    <span className="pc-cover" ref={ref}>
      {image ? <img src={image} loading="lazy" decoding="async" alt="" onError={() => markBroken(image)} />
        : (near && frame && frame.path === preview && frame.generation === generation) ? <img src={frame.url} decoding="async" alt="" />
        : <><Icon name={work.image_count ? 'grid' : 'play'} /><span>{work.image_count ? '图集' : '视频'}</span></>}
    </span>
    <strong>{work.title || '未命名作品'}</strong><span className="muted">{work.author_name || '未署名'}</span>
    <span className="small muted">入库 {dateLabel(work.ingested_at)}</span>
  </button>;
}
