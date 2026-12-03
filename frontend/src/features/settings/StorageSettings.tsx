import { useState } from 'react';
import { section } from '../contracts.ts';
import type { FeatureContext } from '../contracts.ts';
import { toAuthorIdentity } from '../../core/state/routes.ts';
import type { Author } from '../subscriptions/model.ts';
import { frequencies, frequencyOf } from '../subscriptions/model.ts';
import type { Disk, TaskPage } from '../workbench/model.ts';
import { dateLabel, downloadBlob, useAction, usePoll } from './shared.ts';
import type { DownloadState } from './model.ts';

export function AuthorSchedule({ context }: { context: FeatureContext }) {
  const api = context.apiClient;
  const [authors, setAuthors] = useState<Author[]>();
  const [all, setAll] = useState(false);
  const poll = usePoll(true, 0, async signal => {
    const rows = await api.request<Author[]>('/api/authors', { signal });
    if (!signal.aborted) setAuthors(rows);
  }, [api]);
  return <div className="pc-stack">
    <button className="btn primary pc-fit" type="button" onClick={() => context.navigate(section('subscriptions', { tab: 'authors' }))}>前往订阅博主管理</button>
    {poll.error && <p role="alert" className="pc-error">{poll.error}</p>}
    {!authors && !poll.error && <p role="status">正在读取博主更新频率…</p>}
    {authors?.length === 0 && <p className="muted">尚未登记博主。</p>}
    {authors?.length ? <ul className="pc-clean-list">
      {(all ? authors : authors.slice(0, 8)).map(author => {
        const key = toAuthorIdentity(author.author_key || '');
        return <li className="pc-record" key={author.id}>
          {key ? <button type="button" className="pc-text-button" onClick={() => context.navigate({ name: 'author', authorKey: key, query: {} })}>
            {author.name || '未命名博主'}</button> : <strong>{author.name || '未命名博主'}</strong>}
          <p className="muted">{frequencies.find(([name]) => name === frequencyOf(author))?.[1] ?? author.interval_minutes + ' 分钟'} · 最近检查 {dateLabel(author.last_checked)}
            {author.enabled && ' · 下次 ' + dateLabel(author.next_check)}</p>
        </li>;
      })}
    </ul> : null}
    {(authors?.length ?? 0) > 8 && <button type="button" className="btn pc-fit" onClick={() => setAll(!all)}>{all ? '收起' : '查看所有博主的更新频率'}</button>}
  </div>;
}

export function DownloadDirectory({ context, current, refresh }: { context: FeatureContext; current?: DownloadState; refresh(): void }) {
  const [value, setValue] = useState<string>();
  const action = useAction();
  return <form className="pc-stack pc-tight" onSubmit={e => {
    e.preventDefault();
    if (value === undefined || value === current?.download_dir) return;
    void action.run(async signal => {
      await context.apiClient.request('/api/settings', { method: 'PUT', body: { download_dir: value.trim() }, signal });
      if (!signal.aborted) {
        setValue(undefined); refresh();
        context.showToast({ message: '下载目录已保存，已有文件不会搬移。', tone: 'success' });
      }
    });
  }}>
    <p className="muted pc-wrap">媒体根目录 · {current?.media_root || '正在读取'}</p>
    <div className="pc-tools">
      <input className="field pc-flex" value={value ?? current?.download_dir ?? ''} onChange={e => setValue(e.target.value)} maxLength={1000}
        aria-label="下载目录" placeholder="媒体根目录下的绝对或相对路径" disabled={!current || action.busy} />
      <button className="btn primary" disabled={!current || action.busy || value === undefined || value === current.download_dir}>保存目录</button>
    </div>
    {action.error && <p className="pc-error" role="alert">{action.error}</p>}
  </form>;
}

export function DiskStatus({ context }: { context: FeatureContext }) {
  const api = context.apiClient;
  const [disk, setDisk] = useState<Disk>();
  const poll = usePoll(true, 12000, async signal => {
    const data = await api.request<TaskPage>('/api/tasks/v2?limit=1', { signal });
    if (!signal.aborted) setDisk(data.disk);
  }, [api]);
  return <div className="pc-stack pc-tight">
    <p className={disk?.disk_low ? 'pc-error' : ''} role="status">{disk ? disk.disk_low ? '磁盘空间保护已触发' : '磁盘空间保护未触发' : '正在读取磁盘状态'}</p>
    {(['data', 'media', 'legacy'] as const).map(key => {
      const mount = disk?.[key];
      const labels = { data: '数据', media: '媒体', legacy: '旧库' };
      return mount && <p className="muted" key={key}>{labels[key]} · 可用 {amount(mount.free_mib)} / {amount(mount.total_mib)}
        {' · 暂停阈值 ' + amount(mount.low_mib) + ' · 恢复阈值 ' + amount(mount.resume_mib)}</p>;
    })}
    {poll.error && <p className="pc-error" role="alert">{poll.error}</p>}
  </div>;
}
function amount(value: number | null) {
  return value == null || !Number.isFinite(value) ? '未上报' : value >= 1024 ? (value / 1024).toFixed(1) + ' GiB' : Math.round(value) + ' MiB';
}

interface Legacy { configured: boolean; root: string; status: string; scanned_files: number; indexed_works: number; skipped_files?: number; error?: string }
export function LegacyScan({ context }: { context: FeatureContext }) {
  const api = context.apiClient;
  const [scan, setScan] = useState<Legacy>();
  const [stopping, setStopping] = useState(false);
  const [revision, reload] = useState(0);
  const action = useAction();
  const poll = usePoll(true, scan?.status === 'scanning' ? 2500 : 12000, async signal => {
    const status = await api.request<Legacy>('/api/legacy', { signal });
    if (!signal.aborted) { setScan(status); if (status.status !== 'scanning') setStopping(false); }
  }, [api, revision]);
  const labels: Record<string, string> = { scanning: '扫描中', idle: '未开始', completed: '已完成', interrupted: '已中断', failed: '扫描失败' };
  function run(method: 'POST' | 'DELETE') {
    void action.run(async signal => {
      const status = await api.request<Legacy>('/api/legacy/scan', { method, signal });
      if (!signal.aborted) {
        setScan(status); setStopping(method === 'DELETE' && status.status === 'scanning'); reload(n => n + 1);
      }
    });
  }
  return <div className="pc-stack pc-tight">
    <p className="pc-wrap">{scan ? !scan.configured ? '旧库未挂载' : (labels[scan.status] ?? scan.status) + ' · ' + scan.root : '正在读取扫描状态…'}</p>
    {scan?.configured && <p className="muted">已读 {scan.scanned_files} 个文件 · 已索引 {scan.indexed_works} 个作品
      {scan.skipped_files != null && ' · 跳过 ' + scan.skipped_files}</p>}
    {stopping && <p role="status">停止已请求，等待扫描器退出。</p>}
    {(scan?.error || poll.error || action.error) && <p className="pc-error" role="alert">{action.error || poll.error || scan?.error}</p>}
    <div className="pc-tools">
      <button className="btn" type="button" disabled={!scan?.configured || scan.status === 'scanning' || action.busy} onClick={() => run('POST')}>开始只读扫描</button>
      <button className="btn pc-danger" type="button" disabled={scan?.status !== 'scanning' || action.busy || stopping} onClick={() => run('DELETE')}>停止扫描</button>
    </div>
  </div>;
}

export function DiagnosticsDownload({ context }: { context: FeatureContext }) {
  const action = useAction();
  return <div className="pc-stack pc-tight">
    <p className="muted">服务端版本 · {context.session.version}</p>
    <button className="btn pc-fit" type="button" disabled={action.busy} onClick={() => void action.run(async signal => {
      const blob = await context.apiClient.request<Blob>('/api/diagnostics', { response: 'blob', signal });
      if (!signal.aborted) downloadBlob(blob, 'cloudrift-diagnostics.json');
    })}>导出诊断信息</button>
    {action.error && <p className="pc-error" role="alert">{action.error}</p>}
  </div>;
}
export function TranscodeStatus({ context }: { context: FeatureContext }) {
  type Diagnostics = { capabilities?: { vaapi?: boolean | string; qsv?: boolean | string }; playback?: { transcode_concurrency?: number } };
  type Settings = { playback_hardware_acceleration?: boolean };
  const [data, setData] = useState<Diagnostics>();
  const [enabled, setEnabled] = useState<boolean>();
  const poll = usePoll(true, 0, async signal => {
    const state = await context.apiClient.request<Diagnostics>('/api/diagnostics', { signal });
    if (!signal.aborted) setData(state);
  }, [context.apiClient]);
  const settings = usePoll(true, 0, async signal => {
    const value = await context.apiClient.request<Settings>('/api/settings', { signal });
    if (!signal.aborted) setEnabled(value.playback_hardware_acceleration);
  }, [context.apiClient]);
  const action = useAction();
  const available = (value: string | boolean | undefined) => value === true || value === 'ready' || value === 'available' ? '可用' :
    value === undefined ? '未上报' : '未就绪';
  return <div className="pc-stack pc-tight">
    {typeof enabled === 'boolean' ? <button className="pc-control pc-fit pc-transcode-toggle" type="button"
      role="switch" aria-checked={enabled} aria-disabled={action.busy}
      onClick={() => void action.run(async signal => {
        const value = await context.apiClient.request<Settings>('/api/settings', {
          method: 'PUT', body: { playback_hardware_acceleration: !enabled }, signal,
        });
        if (typeof value.playback_hardware_acceleration !== 'boolean') throw new Error('服务端未返回硬件加速设置，请刷新后重试。');
        if (!signal.aborted) setEnabled(value.playback_hardware_acceleration);
      })}>使用硬件加速<span className="pc-transcode-switch" aria-hidden="true" /></button> :
      !settings.error && <p className="muted" role="status">{settings.updatedAt ? '此服务端版本不支持切换硬件加速。' : '正在读取硬件加速设置…'}</p>}
    <p>{data ? '转码并发 · ' + (data.playback?.transcode_concurrency ?? '1 路（当前版本兼容转码串行）') : '等待转码状态'}</p>
    {data && <p className="muted">VAAPI {available(data.capabilities?.vaapi)} · QSV {available(data.capabilities?.qsv)}</p>}
    {(action.error || settings.error) && <p className="pc-error" role="alert">{action.error || settings.error}</p>}
    {poll.error && <p className="pc-error" role="alert">{poll.error}</p>}
  </div>;
}
