import { useEffect, useRef, useState } from 'react';
import { section } from '../contracts.ts';
import type { CommandProvider, FeatureContext, PageSlotProps } from '../contracts.ts';
import { EmptyState, Icon } from '../../ui/index.ts';
import type { IconName } from '../../ui/index.ts';
import { CommentAccounts, CommentChannel } from '../comments/CommentSettings.tsx';
import { AboutChanges, AboutHelp, AboutVersions } from './AboutSettings.tsx';
import { CookieSync, DownloadControl, useDownload } from './DownloadSettings.tsx';
import type { DownloadPanel } from './DownloadSettings.tsx';
import { findSettings, senderScriptPath, settingGroups, settingRows } from './model.ts';
import type { Group, Setting } from './model.ts';
import { deviceDefaults, updateDevicePreferences, useDevicePreferences } from './preferences.ts';
import type { PreferenceKey, Preferences } from './preferences.ts';
import { AdminKey, SenderTokens } from './SecuritySettings.tsx';
import { AuthorSchedule, DiagnosticsDownload, DiskStatus, DownloadDirectory, LegacyScan, TranscodeStatus } from './StorageSettings.tsx';

const icons: Record<Group, IconName> = {
  playback: 'play', download: 'queue', subscriptions: 'people', comments: 'chat', security: 'gear', storage: 'grid', appearance: 'gear', about: 'clock',
};
type SettingRoute = PageSlotProps<'settings'>['route'];
export const settingsCommands: CommandProvider = {
  id: 'package-c.settings',
  async search(query, { signal }) {
    signal.throwIfAborted();
    if (!query.trim()) return [];
    return findSettings(query).slice(0, 16).map(row => ({
      id: 'setting-' + row.key, group: 'settings', label: row.label, description: settingGroups.find(g => g.id === row.group)?.label,
      route: section('settings', { group: row.group, item: row.key }),
    }));
  },
};

export function SettingsPage({ route, Header, context, viewportRef, active }: PageSlotProps<'settings'>) {
  const requestedGroup = settingGroups.find(g => g.id === route.query.group)?.id;
  const selected = requestedGroup ?? 'playback';
  const [text, setText] = useState('');
  const [highlight, setHighlight] = useState('');
  const search = useRef<HTMLInputElement>(null);
  const matching = text.trim() ? findSettings(text) : [];
  const groups = text.trim() ? settingGroups.filter(g => matching.some(row => row.group === g.id)) : settingGroups.filter(g => g.id === selected);
  const panel = useDownload(context, active && groups.some(g => g.id === 'download' || g.id === 'storage'));
  const prefs = useDevicePreferences();
  const item = settingRows.find(r => r.key === route.query.item && r.group === selected);
  const savedScroll = useRef(0);
  const savedSearch = useRef('');

  function navigate(group?: Group, key?: string) {
    if (group && (!requestedGroup || (key && text.trim()))) {
      savedScroll.current = viewportRef.current?.scrollTop ?? 0;
      savedSearch.current = text;
    }
    if (!group) setText(savedSearch.current);
    const query: SettingRoute['query'] = group ? { group, ...(key ? { item: key } : {}) } : {};
    context.navigate(section('settings', query));
  }
  useEffect(() => {
    if (!active) return;
    if (item) {
      setText(''); setHighlight(item.key);
    } else {
      setHighlight('');
      if (!requestedGroup) setText(savedSearch.current);
    }
    const frame = requestAnimationFrame(() => {
      if (item) {
        const target = document.getElementById('pc-setting-' + item.key);
        target?.scrollIntoView({ block: 'nearest' });
        target?.focus({ preventScroll: true });
      } else if (viewportRef.current) {
        viewportRef.current.scrollTop = requestedGroup ? 0 : savedScroll.current;
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [active, requestedGroup, item, viewportRef]);

  return <>
    <Header title="设置" />
    <section className="pc-page pc-stack">
      <div className="pc-tools">
        {requestedGroup && <button className="btn pc-settings-back" type="button" onClick={() => navigate()}>返回分组</button>}
        <input className="field pc-flex pc-settings-search" type="search" ref={search} value={text}
          aria-label="搜索设置项" placeholder="搜索设置项或关键词" onChange={e => { setText(e.target.value); setHighlight(''); }} />
        {text && <button className="btn" type="button" onClick={() => { setText(''); search.current?.focus(); }}>清除</button>}
      </div>
      <div className={'pc-settings-layout' + (requestedGroup ? ' pc-settings-open' : '') + (text.trim() ? ' pc-settings-matches' : '')}>
        <nav className="pc-settings-nav" aria-label="设置分组">
          {settingGroups.map(group => <button type="button" key={group.id} className="pc-settings-category"
            aria-current={!text.trim() && selected === group.id ? 'page' : undefined} onClick={() => { setText(''); navigate(group.id); }}>
            <Icon name={icons[group.id]} /><span>{group.label}</span><Icon name="right" />
          </button>)}
        </nav>
        <div className="pc-settings-content pc-stack">
          {text.trim() && !!matching.length && <div className="pc-tools" aria-label="匹配设置定位">
            <span className="muted" role="status">找到 {matching.length} 项</span>
            {matching.slice(0, 9).map(hit => <button key={hit.key} type="button" className="chip" onClick={() => {
              if (requestedGroup === hit.group && item?.key === hit.key) {
                setText(''); setHighlight(hit.key);
                requestAnimationFrame(() => { const row = document.getElementById('pc-setting-' + hit.key); row?.scrollIntoView({ block: 'nearest' }); row?.focus({ preventScroll: true }); });
              } else navigate(hit.group, hit.key);
            }}>{hit.label}</button>)}
          </div>}
          {groups.map(group => {
            const rows = (text.trim() ? matching : settingRows).filter(row => row.group === group.id);
            return <section key={group.id} className="pc-settings-group" aria-labelledby={'pc-settings-group-' + group.id}>
              <header className="pc-group-heading">
                <h2 id={'pc-settings-group-' + group.id}>{group.label}</h2>
                {group.id === 'download' && <CookieSync context={context} updated={panel.load} marked={highlight === 'cookie_sync'} />}
              </header>
              <p className="pc-group-intro muted">{group.description}</p>
              <div>{rows.map(row => <SettingRow key={row.key}
                row={row} context={context} prefs={prefs} panel={panel} marked={highlight === row.key} />)}</div>
              {(group.id === 'download' || group.id === 'storage') && panel.error && <div className="pc-tools pc-group-foot">
                <p role="alert" className="pc-error">{panel.error}</p>
                {!panel.current && <button className="btn" type="button" onClick={panel.load}>重新读取设置</button>}
              </div>}
              {group.id === 'download' && rows.some(row => ['cookie', 'quality_policy', 'download_concurrency', 'request_delay_seconds'].includes(row.key)) &&
                <div className="pc-tools pc-group-foot">
                  <button className="btn primary" type="button" disabled={!panel.current || !panel.changed || panel.busy} onClick={() => panel.save()}>保存下载设置</button>
                  <p className="muted">仅保存已修改的项。</p>
                </div>}
            </section>;
          })}
          {!groups.length && <EmptyState title="没有匹配的设置" detail="试试设置名称或换个关键词。" />}
        </div>
      </div>
    </section>
  </>;
}

function SettingRow({ row, context, prefs, panel, marked }: { row: Setting; context: FeatureContext; prefs: Preferences; panel: DownloadPanel; marked: boolean }) {
  const key = row.key;
  const headingId = 'pc-setting-heading-' + key;
  const body = key in deviceDefaults ? <DeviceControl row={row} prefs={prefs} /> :
    row.group === 'download' ? <DownloadControl id={key} panel={panel} /> :
    key === 'author_frequency' ? <AuthorSchedule context={context} /> :
    key === 'comment_channel' ? <CommentChannel context={context} /> :
    key === 'comment_accounts' ? <CommentAccounts context={context} /> :
    key === 'admin_key' ? <AdminKey context={context} /> :
    key === 'sender_tokens' ? <SenderTokens context={context} /> :
    key === 'sender_install' ? <a className="btn" href={senderScriptPath} target="_blank" rel="noopener noreferrer">打开 Sender 安装脚本</a> :
    key === 'about_versions' ? <AboutVersions siteVersion={context.session.version} /> :
    key === 'about_help' ? <AboutHelp /> :
    key === 'about_changes' ? <AboutChanges /> :
    key === 'logout' ? <button className="btn" type="button" onClick={context.sessionActions.logout}>退出登录</button> :
    key === 'download_dir' ? <DownloadDirectory context={context} current={panel.current} refresh={panel.load} /> :
    key === 'disk' ? <DiskStatus context={context} /> :
    key === 'legacy' ? <LegacyScan context={context} /> :
    key === 'diagnostics' ? <DiagnosticsDownload context={context} /> :
    key === 'transcode' ? <TranscodeStatus context={context} /> :
    key === 'shortcuts' ? <ShortcutList /> :
    key === 'reset_device' ? <button className="btn" type="button" onClick={() => {
      const { theme, dense, motion, hotkeys } = deviceDefaults;
      updateDevicePreferences({ theme, dense, motion, hotkeys });
      context.showToast({ message: '已恢复本机外观与快捷键默认值。' });
    }}>恢复外观与快捷键</button> : null;
  return <article className={'pc-setting-row' + (key in deviceDefaults ? ' pc-setting-row--device' : '')}
    id={key === 'cookie_sync' ? undefined : 'pc-setting-' + key} tabIndex={-1}
    data-setting-match={marked || undefined} aria-labelledby={headingId}>
    <div><h3 id={headingId}>{row.label}</h3><p className="muted">{row.description}</p></div>
    {body && <div className="pc-setting-body">{body}</div>}
  </article>;
}
const options = {
  speed: [['0.75', '0.75 倍'], ['1', '1 倍'], ['1.25', '1.25 倍'], ['1.5', '1.5 倍'], ['2', '2 倍']],
  fullscreen: [['immersive', '站内沉浸'], ['system', '优先系统全屏']],
  theme: [['dark', '深色'], ['light', '浅色'], ['system', '跟随系统']],
} as const;
function DeviceControl({ row, prefs }: { row: Setting; prefs: Preferences }) {
  const key = row.key as PreferenceKey;
  const value = prefs[key];
  if (typeof value === 'boolean') return <label className="pc-control">
    <input type="checkbox" role="switch" checked={value} aria-label={row.label} onChange={e => updateDevicePreferences({ [key]: e.target.checked })} />
    <span>{value ? '已启用' : '已关闭'}</span>
  </label>;
  if (key === 'volume') return <label className="pc-control">
    <input type="range" min={0} max={100} step={1} value={prefs.volume} aria-label={row.label}
      onChange={e => updateDevicePreferences({ volume: e.target.valueAsNumber })} /><output>{prefs.volume}%</output>
  </label>;
  if (key === 'speed' || key === 'fullscreen' || key === 'theme') return <select className="select" value={String(value)} aria-label={row.label}
    onChange={e => updateDevicePreferences({ [key]: e.target.value })}>
    {options[key].map(([id, label]) => <option key={id} value={id}>{label}</option>)}
  </select>;
  return null;
}

function ShortcutList() {
  return <ul className="pc-clean-list pc-shortcuts">
    <li><span>全局搜索</span><span><kbd>Ctrl</kbd> / <kbd>⌘</kbd> + <kbd>K</kbd></span></li>
    <li><span>播放或暂停</span><kbd>空格</kbd></li>
    <li><span>清屏或恢复</span><kbd>H</kbd></li>
    <li><span>切换作品</span><span><kbd>↑</kbd> <kbd>↓</kbd></span></li>
    <li><span>图集翻页</span><span><kbd>←</kbd> <kbd>→</kbd></span></li>
    <li><span>关闭面板、退出全屏或返回</span><kbd>Esc</kbd></li>
  </ul>;
}
