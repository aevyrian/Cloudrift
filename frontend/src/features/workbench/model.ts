export const buckets = {
  active: '进行中', queued: '排队中', scheduled: '计划中', confirmation: '等确认', paused: '已暂停', history: '历史终态',
} as const;
export const statuses = {
  parsing: '解析中', downloading: '下载中', queued: '排队中', paused: '已暂停', rate_limited: '风控暂停',
  awaiting_confirmation: '待确认画质', completed: '已完成', no_update: '无新增下载', failed: '失败', interrupted: '已中断', cancelled: '已取消',
} as const;
export const actions = { pause: '暂停', resume: '恢复', retry: '重试', cancel: '取消', delete: '删除任务记录', confirm: '确认画质' } as const;
export const pauseLabels: Record<string, string> = {
  global: '全局', manual: '手动', configuration: '配置更新', disk_low: '低盘', rate_limit: '平台限流', legacy: '旧版或未知来源',
};
export const reasonLabels: Record<string, string> = {
  retry_scheduled: '自动补跑', global_pause: '全局队列暂停', queue_cooldown: '队列冷却',
  large_deferred: '大任务延期', disk_low: '可用空间不足',
};
export type Bucket = keyof typeof buckets;
export type Status = keyof typeof statuses;
export type Action = keyof typeof actions;
export type BatchAction = Exclude<Action, 'confirm'>;
export type Scope = 'global' | 'selected' | 'filter';
export type TaskFilter = { bucket?: Bucket; status?: Status; kind?: 'author' | 'detail'; q?: string; author_id?: string };
export interface Task {
  id: string; row_version: number; kind: 'author' | 'detail'; author_id?: string | null; link: string; status: Status;
  display_bucket: Bucket; display_state?: string; display_label?: string; task_reason?: string; pause_source?: string | null;
  allowed_actions: Action[]; message?: string; completed?: number; total?: number; queue_resume_at?: number; retry_at?: number;
  created_at?: string; updated_at?: string; preview?: { desc?: string; nickname?: string; type?: string; width?: number; height?: number }[];
}
export interface DiskMount { free_mib: number | null; total_mib: number | null; low_mib: number; resume_mib: number }
export interface Disk { disk_low?: boolean; data?: DiskMount; media?: DiskMount; legacy?: DiskMount }
export interface TaskPage {
  items: Task[]; bucket_counts: Record<Bucket, number>; total: number; next_offset: number | null;
  version: string; not_modified: boolean; queue_paused: boolean; queue_resume_at?: number; disk?: Disk;
  rate_limit_429_until?: number; queue_rate_limit_until?: number;
}
export interface FrozenItem { id: string; version: number }
export interface Preview {
  items: (FrozenItem & { status?: Status })[]; total_matched: number; eligible_count: number; truncated: boolean; preview_digest: string;
}
export interface BatchResult {
  applied: string[]; stopped: string[];
  skipped: { id: string; reason: string }[];
  failed: { id: string; reason: string; committed?: 'pause' | 'cancel'; stop_status?: string }[];
}
export const terminal = new Set<Status>(['completed', 'no_update', 'failed', 'interrupted', 'cancelled']);
export function taskPath(filter: TaskFilter, offset = 0, limit = 50, version?: string) {
  const params = new URLSearchParams({ offset: String(offset), limit: String(limit) });
  for (const [key, value] of Object.entries(filter)) if (value) params.set(key, value);
  if (version) params.set('since_version', version);
  return '/api/tasks/v2?' + params;
}
function rows(items: FrozenItem[], allowEmpty = false): FrozenItem[] {
  if ((!allowEmpty && !items.length) || items.length > 1000 || new Set(items.map(row => row.id)).size !== items.length ||
      items.some(row => !/^[0-9a-f]{16}$/.test(row.id) || !Number.isSafeInteger(row.version) || row.version < 0)) {
    throw new Error('任务编号或行版本无效，请刷新后重新选择（最多 1000 项）。');
  }
  return items.map(({ id, version }) => ({ id, version }));
}
export function previewInput(scope: Scope, action: BatchAction, filter?: TaskFilter, items?: FrozenItem[]) {
  if (scope === 'global') {
    if (action !== 'pause' && action !== 'resume') throw new Error('全局队列只支持暂停或恢复。');
    return { scope, action };
  }
  if (scope === 'selected') return { scope, action, items: rows(items ?? []) };
  if (action === 'delete') throw new Error('禁止按条件删除。');
  if (!filter || !Object.values(filter).some(Boolean)) throw new Error('请先选择至少一个筛选条件。');
  return { scope, action, filter };
}
export function frozenInput(scope: Scope, action: BatchAction, preview: Preview) {
  if (action === 'delete' && scope !== 'selected') throw new Error('禁止按条件删除。');
  if (preview.truncated || preview.total_matched > 1000) throw new Error('命中超过 1000 项，请缩小条件后重新预览。');
  if (!/^[0-9a-f]{64}$/.test(preview.preview_digest) || preview.eligible_count !== preview.items.length) {
    throw new Error('预览范围不完整，请重新预览。');
  }
  return { scope, action, items: rows(preview.items, scope === 'global'), preview_digest: preview.preview_digest,
    ...(action === 'delete' ? { terminal_only: true } : {}) };
}
export function deleteInput(items: FrozenItem[], terminalOnly: boolean) {
  const checked = rows(items);
  return { action: 'delete', ids: checked.map(row => row.id), expected_versions: Object.fromEntries(checked.map(row => [row.id, row.version])),
    ...(terminalOnly ? { terminal_only: true } : {}) };
}
type SummaryInput = {
  bucket_counts?: Partial<Record<Bucket, number>>;
  disk?: Disk; items?: { display_state?: string }[];
  rate_limit_429_until?: number; queue_rate_limit_until?: number;
};
export function taskSummary(page: SummaryInput, now = Date.now()) {
  const count = page.bucket_counts ?? {};
  const diskLow = page.disk?.disk_low === true;
  const deadline = page.rate_limit_429_until ?? page.queue_rate_limit_until;
  const rateLimited = deadline !== undefined ? deadline * 1000 > now : Boolean(page.items?.some(row =>
    row.display_state === 'rate_limit_cooldown'));
  return { running: count.active ?? 0, needsAttention: (count.confirmation ?? 0) + (count.paused ?? 0) + Number(diskLow) + Number(rateLimited), diskLow, rateLimited };
}
