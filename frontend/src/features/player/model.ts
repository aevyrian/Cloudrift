
import type { AnchorRestoration, ReturnAnchor } from '../../core/state/returnAnchor.ts';
import type { SignedMedia } from '../contracts.ts';

export interface WorkFile extends SignedMedia { name: string; playback_url: string; }
export interface PlayableWork {
  id: string;
  description?: string;
  author?: string;
  author_key?: string | null;
  type?: string;
  created_at?: string;
  files: WorkFile[];
  favorite: boolean;
}

export function stageIsFullscreen(node: HTMLElement | null, doc: Pick<Document, 'fullscreenElement'>) {
  return node != null && doc.fullscreenElement === node;
}

export async function requestStageFullscreen(node: HTMLElement, doc: Pick<Document, 'fullscreenEnabled' | 'fullscreenElement'>) {
  if (doc.fullscreenEnabled === false || doc.fullscreenElement || typeof node.requestFullscreen !== 'function') return false;
  try {
    await node.requestFullscreen();
    return stageIsFullscreen(node, doc);
  } catch { return false; }
}

export interface PlaybackResume { time: number; playing: boolean; }
export function replaceMediaSource(video: HTMLVideoElement, url: string, playing: boolean, fallbackTime = 0): PlaybackResume {
  const time = video.readyState >= 1 ? video.currentTime : fallbackTime;
  video.src = url;
  return { time, playing };
}

export function restorePlayback(video: HTMLVideoElement, state: PlaybackResume) {
  const time = Number.isFinite(video.duration) ? Math.min(state.time, video.duration) : state.time;
  if (time > 0) {
    try {
      if (video.seekable?.length && time > video.seekable.end(video.seekable.length - 1)) return false;
      video.currentTime = time;
    } catch { return false; }
  }
  return true;
}

export function restoreSourceAnchor({ anchor, active, ready, restore, acknowledge }: {
  anchor: ReturnAnchor; active: boolean; ready: boolean;
  restore: (anchor: ReturnAnchor) => AnchorRestoration | undefined;
  acknowledge: (anchor: ReturnAnchor) => void;
}) {
  if (active && ready && restore(anchor)) acknowledge(anchor);
}

export const videoFile = (file: WorkFile) => /\.(?:mp4|m4v|mov|webm|mkv|avi|ts|flv)$/i.test(file.name);
export const imageFile = (file: WorkFile) => /\.(?:jpe?g|png|webp|gif|avif|heic|bmp)$/i.test(file.name);

export function workManifest(work: PlayableWork) {
  return work.files.flatMap<{ file: WorkFile; index: number; kind: 'video' | 'image' }>(file => {
    const match = /^\/api\/media\/([^/]+)\/(\d+)\/playback$/.exec(file.playback_url);
    if (!match || match[1] !== work.id) return [];
    const index = Number(match[2]);
    if (!Number.isSafeInteger(index) || index < 0 || index > 2 ** 31 - 1) return [];
    if (videoFile(file)) return [{ file, index, kind: 'video' as const }];
    if (imageFile(file)) return [{ file, index, kind: 'image' as const }];
    return [];
  });
}

export const mediaTime = (seconds: number) => {
  const value = Math.max(0, Math.floor(Number.isFinite(seconds) ? seconds : 0));
  const tail = String(value % 60).padStart(2, '0');
  return value >= 3600 ? Math.floor(value / 3600) + ':' + String(Math.floor(value / 60) % 60).padStart(2, '0') + ':' + tail : Math.floor(value / 60) + ':' + tail;
};
