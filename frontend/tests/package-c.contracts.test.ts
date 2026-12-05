import assert from 'node:assert/strict';
import { test } from 'node:test';
import { readFileSync, readdirSync } from 'node:fs';
import { feedPath, findManagementAuthor, mergeFeed } from '../src/features/subscriptions/model.ts';
import { previewInput, frozenInput, deleteInput, taskSummary } from '../src/features/workbench/model.ts';
import { commentRequest, browserHandoff } from '../src/features/comments/model.ts';
import { settingGroups, settingRows, findSettings, downloadPatch, readIssue } from '../src/features/settings/model.ts';

test('订阅流按可信作者及其游标分页，按本地作品去重', () => {
  assert.equal(feedPath('sec_uid:author_123', 'next'), '/api/subscriptions/feed?limit=30&author_key=sec_uid%3Aauthor_123&cursor=next');
  assert.throws(() => feedPath('昵称', 'next'));
  const a = { work_id: '1', title: '原条目' };
  assert.deepEqual(mergeFeed([a], [{ ...a, title: '重复' }, { work_id: '2', title: '新增' }]), [a, { work_id: '2', title: '新增' }]);
});

const items = [{ id: '1234567890abcdef', version: 7 }];
test('博主页交接优先定位登记编号，不按昵称猜测或覆盖已确认身份', () => {
  const registered = [
    { id: 'registered', name: '同名博主', author_key: 'sec_uid:confirmed' },
    { id: 'alias', name: '同名博主' },
  ];
  const locate = (query: Parameters<typeof findManagementAuthor>[0], verified = new Map<string, string>()) =>
    findManagementAuthor(query, registered, verified)?.id;
  assert.equal(locate({ author_id: 'alias', author_key: 'sec_uid:canonical' }), 'alias');
  assert.equal(locate({ author_key: 'sec_uid:confirmed' }), 'registered');
  assert.equal(locate({ author_key: 'uid:123' }, new Map([['alias', 'uid:123']])), 'alias');
  assert.equal(locate({ author_id: 'registered', author_key: 'sec_uid:other' }), undefined);
  assert.equal(locate({ author_key: '同名博主' }), undefined);
});
const preview = { items, total_matched: 1, eligible_count: 1, truncated: false, preview_digest: 'a'.repeat(64) };
test('全局与条件严格预览，条件提交只带冻结编号、版本和摘要', () => {
  assert.deepEqual(previewInput('global', 'resume'), { scope: 'global', action: 'resume' });
  assert.deepEqual(previewInput('filter', 'retry', { status: 'failed', q: '关键字' }), { scope: 'filter', action: 'retry', filter: { status: 'failed', q: '关键字' } });
  assert.deepEqual(frozenInput('filter', 'retry', preview), { scope: 'filter', action: 'retry', items, preview_digest: preview.preview_digest });
  assert.throws(() => frozenInput('filter', 'retry', { ...preview, truncated: true }));
  assert.throws(() => previewInput('filter', 'delete', { status: 'failed' }));
  assert.throws(() => frozenInput('filter', 'delete', preview));
  assert.throws(() => previewInput('filter', 'retry', {}));
});
test('显式版本化选择，终态删除与取消并删除分别提交', () => {
  assert.deepEqual(previewInput('selected', 'retry', undefined, items), { scope: 'selected', action: 'retry', items });
  assert.deepEqual(deleteInput(items, true), { action: 'delete', ids: [items[0].id], expected_versions: { [items[0].id]: 7 }, terminal_only: true });
  assert.equal('terminal_only' in deleteInput(items, false), false);
  assert.throws(() => deleteInput([{ ...items[0], version: -1 }], false));
});
test('低盘与 429 是监控告警，不是运行任务', () => {
  const lowDisk = taskSummary({ disk: { disk_low: true }, items: [{ display_state: 'queue_cooldown' }] });
  assert.equal(lowDisk.diskLow, true);
  assert.equal(lowDisk.rateLimited, false);
  const rateLimited = taskSummary({ items: [{ display_state: 'rate_limit_cooldown' }] });
  assert.equal(rateLimited.diskLow, false);
  assert.equal(rateLimited.rateLimited, true);
  assert.deepEqual(taskSummary({ bucket_counts: { active: 2, confirmation: 1, paused: 3 }, disk: { disk_low: true }, items: [{ display_state: 'rate_limit_cooldown' }] }), {
    running: 2, needsAttention: 6, diskLow: true, rateLimited: true,
  });
});
test('评论默认小号，大号仅当前提交确认，交接仅使用已验证片段', () => {
  assert.deepEqual(commentRequest('continue', 'secondary'), { action: 'continue', account_role: 'secondary', allow_primary: false });
  assert.throws(() => commentRequest('save', 'primary'));
  assert.equal(commentRequest('save', 'primary', true).allow_primary, true);
  assert.throws(() => commentRequest('update', 'primary'));
  assert.match(browserHandoff('1234567890123456789', 'c'.repeat(32))!, /^https:\/\/www\.douyin\.com\/video\/[0-9]+#library-comments=/);
  assert.equal(browserHandoff('bad', 'c'.repeat(32)), undefined);
});
test('统一设置目录支持名称、别名和字段搜索，空 Cookie 不提交', () => {
  assert.equal(settingGroups.length, 8);
  assert.equal(settingRows.length, 35);
  assert.deepEqual(findSettings('download_concurrency').map(row => row.key), ['download_concurrency']);
  assert.ok(findSettings('浏览器登录').some(row => row.key === 'cookie_sync'));
  assert.deepEqual(downloadPatch({ quality_policy: 'confirm', cookie: ' ' }), { quality_policy: 'confirm' });
  assert.throws(() => downloadPatch({ request_delay_seconds: 1 }));
});
test('旧设置名称和常用关键词仍能找到改名后的设置', () => {
  const cases = [
    ['低水位', 'disk', '磁盘空间保护'],
    ['脱敏', 'diagnostics', '导出诊断信息'],
    ['追更周期', 'author_frequency', '博主更新频率'],
    ['Sender', 'sender_tokens', '浏览器助手令牌'],
    ['安全与 Sender 令牌', 'sender_tokens', '浏览器助手令牌'],
    ['倍速', 'speed', '默认播放速度'],
    ['沉浸', 'fullscreen', '默认全屏方式'],
    ['默认全屏偏好', 'fullscreen', '默认全屏方式'],
    ['评论采集通道', 'comment_channel', '评论抓取方式'],
    ['恢复设备显示偏好', 'reset_device', '恢复默认外观与快捷键'],
    ['版本号', 'about_versions', '当前版本'],
    ['使用指引', 'about_help', '快速使用'],
    ['更新日志', 'about_changes', '更新说明'],
  ];
  for (const [query, key, label] of cases) {
    assert.equal(findSettings(query).find(row => row.key === key)?.label, label, query);
  }
});
test('Sender 明文只接受签发结果，不从列表字段提取', () => {
  assert.equal(readIssue({ token: 'one-time-secret' }), 'one-time-secret');
  assert.throws(() => readIssue({ item: { display_prefix: 'xxxx' } }));
});
test('下载标题右侧有 Cookie 同步，包 C 无内联样式和 URL 管理密钥', () => {
  const root = new URL('../src/features/', import.meta.url);
  const settings = readFileSync(new URL('settings/SettingsPage.tsx', root), 'utf8');
  assert.match(settings, /<header className="pc-group-heading">[\s\S]*?<h2[^>]*>\{group\.label\}<\/h2>[\s\S]*?\{group\.id === 'download' && <CookieSync/);
  for (const dir of ['subscriptions', 'workbench', 'comments', 'settings']) {
    for (const entry of readdirSync(new URL(dir + '/', root)).filter(name => /\.tsx?$/.test(name))) {
      const source = readFileSync(new URL(dir + '/' + entry, root), 'utf8');
      assert.doesNotMatch(source, /\bstyle\s*=|[?&]token=|["']data:image\//);
    }
  }
});
