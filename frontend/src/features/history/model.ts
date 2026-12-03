
import type { LocalWorkId } from '../contracts.ts';

export interface HistoryEvent {
  event_id: string;
  work_id: string;
  url: string;
  title: string;
  author_name: string;
  author_url?: string;
  viewed_at: string;
}
export interface AvailabilityItem {
  id: string;
  status: string;
  work_id?: string | null;
  reason?: string | null;
}
export type Availability =
  | { status: 'saved'; localId: LocalWorkId }
  | { status: 'not_downloaded' }
  | { status: 'needs_verification'; reason?: string }
  | { status: 'checking' | 'unavailable' };

export function availabilityFor(id: string, item?: AvailabilityItem): Availability {
  if (/^[0-9]{19}$/.test(id) && item?.id === id) {
    if (item.status === 'saved' && typeof item.work_id === 'string' && /^(?:[0-9]{1,32}|legacy-[a-f0-9]{24})$/.test(item.work_id)) {
      return { status: 'saved', localId: item.work_id as LocalWorkId };
    }
    if (item.status === 'not_downloaded') return { status: 'not_downloaded' };
    if (item.reason) return { status: 'needs_verification', reason: item.reason };
  }
  return { status: 'needs_verification' };
}

export function originalWorkUrl(id: string, url: string): string | undefined {
  if (!/^[0-9]{19}$/.test(id)) return;
  if (url === 'https://www.douyin.com/video/' + id || url === 'https://www.douyin.com/note/' + id) return url;
}

export function taskRequestFor(event: Pick<HistoryEvent, 'work_id' | 'url'>, result: Availability) {
  const link = originalWorkUrl(event.work_id, event.url);
  return result.status === 'not_downloaded' && link ? { kind: 'detail' as const, link } : undefined;
}

export const reasonLabels: Readonly<Record<string, string>> = {
  legacy_index_pending: '旧库索引准备中', legacy_record_only: '只有旧下载记录', legacy_alias_ambiguous: '存在多个本地候选',
  legacy_alias_unverifiable: '旧库别名尚无法确认', media_mount_unavailable: '媒体目录暂不可用',
  media_missing: '本地文件缺失', media_count_mismatch: '本地媒体数量未核对', expected_count_unknown: '媒体清单不完整',
  manifest_invalid: '媒体清单需要核对', unsafe_media_path: '媒体路径无法核验', empty_media_file: '本地文件为空',
  check_budget_exceeded: '核验尚未完成',
};
