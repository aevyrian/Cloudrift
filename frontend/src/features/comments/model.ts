export type CommentAction = 'save' | 'update' | 'continue';
export type Role = 'secondary' | 'primary';
export type Channel = 'browser' | 'core';
export const commentStatus = {
  queued: '等待保存', running: '正在保存', browser: '浏览器补抓中', stopped: '已停止', failed: '保存失败',
  interrupted: '保存中断', finished: '本次保存结束', unsaved: '尚未保存',
} as const;
export type Operation = keyof typeof commentStatus;
export const commentActive = (op?: Operation) => op === 'queued' || op === 'running' || op === 'browser';
export interface CommentState {
  operation: Operation; integrity: 'finished-visible' | 'partial' | 'unsaved'; account_role: Role | '';
  reason?: string; total: number; replies: number; saved_at?: string; platform_total?: number | null; queue_paused?: boolean;
}
export interface StatusResponse { work_id: string | null; can_save: boolean; status: CommentState }
export interface Attachment { id: string; error?: string; kind: string; status: string; url?: string; expires_at?: number }
export interface Comment {
  id: string; text: string; nickname?: string; reply_to_user?: string; created_at?: number | string;
  likes?: number; reply_count: number; attachments: Attachment[]; reply_target_missing?: boolean;
}
export interface CommentPage extends StatusResponse { items: Comment[]; next_offset: number | null }
export interface Accounts { paused: boolean; reason?: string; can_bind_secondary: boolean; primary: { bound: boolean; reason?: string }; secondary: { bound: boolean } }
export const accountsReady = (accounts?: Accounts) => Boolean(accounts && !accounts.paused && accounts.primary.bound && accounts.secondary.bound);
export interface BrowserJob { work_id: string; token: string; expires_at: number; claimed?: boolean }
export interface Batch {
  id: string; author_id: string; author_name: string; channel: Channel;
  status: 'running' | 'waiting_browser' | 'paused' | 'stopped' | 'completed';
  total: number; completed: number; added: number; skipped: number; duplicates: number;
  reason?: string; identity_limited?: boolean;
}
export function commentRequest(action: CommentAction, role: Role, explicit = false) {
  if (role === 'primary' && explicit !== true) throw new Error('每次使用大号都需要再次确认。');
  return { action, account_role: role, allow_primary: role === 'primary' };
}
export function browserHandoff(workId: string, handoff: string, batchId?: string) {
  if (!/^\d{19}$/.test(workId) || !/^[a-f0-9]{32}$/.test(handoff) ||
      (batchId !== undefined && !/^[a-f0-9]{32}$/.test(batchId))) return undefined;
  return 'https://www.douyin.com/video/' + workId + '#library-comments=' + handoff +
    (batchId ? '&library-comment-batch=' + batchId : '');
}
export function bindingHandoff(nonce: string) {
  return /^[A-Za-z0-9_-]{43}$/.test(nonce) ? 'https://www.douyin.com/jingxuan#library-comment-account=' + nonce : undefined;
}
export function commentsPath(id: string, offset = 0, rootId = '') {
  return '/api/works/' + encodeURIComponent(id) + '/comments?' + new URLSearchParams({ offset: String(offset), root_id: rootId, limit: '50' });
}
