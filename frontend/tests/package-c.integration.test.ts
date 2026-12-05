import assert from 'node:assert/strict';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'vite';
import { chromium } from 'playwright-core';
import type { Page, Route } from 'playwright-core';

const root = fileURLToPath(new URL('../', import.meta.url));
const modulePath = (name: string) => JSON.stringify(fileURLToPath(new URL('../src/' + name, import.meta.url)).replaceAll('\\', '/'));
const origin = 'http://cloudrift-package-c.test';
const workId = '7654321000012345678';
const secondWork = '7654321000012345679';
const authorKey = 'sec_uid:trusted-creator';
const taskId = '0123456789abcdef';
const digest = 'a'.repeat(64);
const admin = 'synthetic-admin-for-package-c';
const issued = 'synthetic-sender-secret-only-from-create';
const handoff = 'a'.repeat(43);
const assetId = 'a'.repeat(32);
const sig = 'A'.repeat(43);
const batchId = 'b'.repeat(32);
const browserJob = 'c'.repeat(32);
const csp = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; media-src 'self' blob:; connect-src 'self'; form-action 'self'; base-uri 'none';";

const fixture = `
import { createElement as h } from 'react';
import { createRoot } from 'react-dom/client';
import { App } from ${modulePath('App.tsx')};
import { createRouter } from ${modulePath('core/state/router.ts')};
import { createApiClient } from ${modulePath('core/api/client.ts')};
import { composeFeatureRegistry } from ${modulePath('features/registry.ts')};
import { packageCSlots } from ${modulePath('features/packageC.ts')};
import ${modulePath('styles/base.css')};
import ${modulePath('styles/shell.css')};
import ${modulePath('styles/ui.css')};
const auth = { phase:'ready', authGeneration:1, navigationScope:'fixture', session:{ version:'1.5.0-test', capabilities:{} } };
const keep = new AbortController();
const { api } = createApiClient(location.origin, { current:() => ({ generation:1, credential:${JSON.stringify(admin)}, signal:keep.signal }), expire(){} });
const controller = { apiClient:api, getSnapshot:() => auth, subscribe:() => () => {}, async start(){}, async rotateKey(){}, logout(){} };
const Player = ({ route, context }) => h('article',null,
  h('label',null, '播放器实例', h('input', { defaultValue:'保留' })),
  h('button',{ onClick:() => context.openComments(route.workId) }, '展开离线评论'));
const registry = composeFeatureRegistry({ player:Player }, packageCSlots);
createRoot(document.getElementById('root')).render(h(App, { controller, router:createRouter(window), registry }));
`;

function taskPage() {
  return {
    version: 'fixture-version', not_modified: false, queue_paused: false, total: 1, next_offset: null,
    bucket_counts: { active: 0, queued: 0, scheduled: 0, confirmation: 0, paused: 0, history: 1 }, disk: { disk_low: false },
    items: [{ id: taskId, row_version: 4, status: 'failed', display_bucket: 'history', display_state: 'failed',
      display_label: '下载失败', allowed_actions: ['retry', 'delete'], kind: 'detail', link: '合成任务', message: '合成失败说明' }],
  };
}
const saved = { operation: 'finished', integrity: 'finished-visible', total: 2, replies: 1, account_role: 'secondary' };
const status = { work_id: workId, can_save: true, status: saved };
const commentBase = '/api/works/' + workId + '/comments';
const account = { primary: { bound: true }, secondary: { bound: true }, paused: false, can_bind_secondary: true };
const author = { id: 'registered-author', name: '可信作者', url: 'https://www.douyin.com/user/trusted-creator', author_key: authorKey,
  interval_minutes: 4320, enabled: true, starred: false, favorite: true };
type Call = { path: string; method: string; search: string; body: Record<string, unknown> | null; authorization?: string };

test('包 C 加入真实外壳后的双端交互与 CSP', async t => {
  const bundle = await build({
    configFile: false, root, base: '/ui/', logLevel: 'silent',
    plugins: [{ name: 'package-c-fixture', resolveId(id) { if (id === 'package-c-fixture') return '\0' + id; },
      load(id) { if (id === '\0package-c-fixture') return fixture; } }],
    build: { write: false, sourcemap: false, assetsInlineLimit: 0, rollupOptions: { input: 'package-c-fixture' } },
  });
  assert.ok(!Array.isArray(bundle) && 'output' in bundle);
  const assets = new Map(bundle.output.map(asset => ['/ui/' + asset.fileName, 'code' in asset ? asset.code : asset.source]));
  const script = [...assets.keys()].find(path => path.endsWith('.js'));
  const css = [...assets.keys()].find(path => path.endsWith('.css'));
  assert.ok(script && css);
  const html = '<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="' + css +
    '"></head><body><div id="root"></div><script type="module" src="' + script + '"></script></body></html>';
  const browser = await chromium.launch(process.env.CLOUDRIFT_CHROMIUM
    ? { executablePath: process.env.CLOUDRIFT_CHROMIUM } : { channel: 'chrome' });
  t.after(() => browser.close());

  async function open(hash: string, width: number, health?: { remaining: number; lowDisk: boolean }, sender = {
    status: 206,
    body: '// ==UserScript==\n// @version 8.7.6\n// ==/UserScript==\nwindow.syntheticSenderExecuted = true;\n',
  }) {
    const page = await browser.newPage({ viewport: { width, height: width === 390 ? 844 : 900 } });
    const calls: Call[] = [];
    const errors: string[] = [];
    const senderHeaders: Record<string, string>[] = [];
    page.on('pageerror', error => errors.push(error.message));
    let truncated = false;
    let conflict = false;
    let hardwareAcceleration = true;
    let archiveState = status;
    let batch: { status: string } | null = null;
    function publicBatch() {
      return batch && { ...batch, id: batchId, author_id: author.id, author_name: author.name,
        completed: 0, total: 1, added: 0, skipped: 0, duplicates: 0, channel: 'browser' };
    }
    async function serve(route: Route) {
      const request = route.request();
      const url = new URL(request.url());
      if (url.pathname === '/ui/') return route.fulfill({ contentType: 'text/html', body: html, headers: { 'Content-Security-Policy': csp } });
      const asset = assets.get(url.pathname);
      if (asset) return route.fulfill({ contentType: url.pathname.endsWith('.css') ? 'text/css' : 'application/javascript',
        body: typeof asset === 'string' ? asset : Buffer.from(asset) });
      if (url.pathname === '/favicon.ico') return route.fulfill({ status: 204 });
      if (url.pathname === '/douyin-send.user.js') {
        senderHeaders.push(await request.allHeaders());
        return route.fulfill({ ...sender, contentType: 'application/javascript',
          headers: sender.status === 206 ? { 'Content-Range': `bytes 0-${sender.body.length - 1}/${sender.body.length}` } : {} });
      }
      const method = request.method(), path = url.pathname;
      if (path === '/api/comment-assets/' + assetId) return route.fulfill({
        contentType: 'image/png', body: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j2ioAAAAASUVORK5CYII=', 'base64'),
      });
      const auth = request.headers().authorization;
      const body = request.postDataJSON() as Record<string, unknown> | null;
      calls.push({ path, method, body, search: url.search, authorization: auth });
      if (auth !== 'Bearer ' + admin) return route.fulfill({ status: 401, json: { detail: 'mock auth required' } });
      const json = (value: object) => route.fulfill({ json: value });
      if (path === '/api/authors') return json([author]);
      if (path === '/api/subscriptions/authors') return json({ items: [author], next_cursor: null, has_more: false });
      if (path === '/api/subscriptions/feed') {
        const second = url.searchParams.get('cursor') === 'next-here';
        return json({ items: [{ work_id: second ? secondWork : workId, author_key: authorKey, author_name: author.name,
          title: second ? '已确认第二条' : '已确认第一条', media_type: 'video', image_count: 0, ingested_at: 1700000000 }],
          next_cursor: second ? null : 'next-here', has_more: !second });
      }
      if (path === '/api/tasks/v2') return json(health ? {
        ...taskPage(), bucket_counts: { active: 0, queued: 0, scheduled: 0, confirmation: 0, paused: 0, history: 1 },
        disk: { disk_low: health.lowDisk }, items: url.searchParams.get('bucket') === 'queued' ? []
          : [{ ...taskPage().items[0], status: 'cancelled', display_state: 'cancelled' }],
      } : taskPage());
      if (path === '/api/diagnostics') return json({
        queue: { rate_limit_429_remaining_s: health?.remaining ?? 0 },
        capabilities: { vaapi: true, qsv: false },
      });
      if (path === '/api/tasks/v2/batch/preview') return json({ items: [{ id: taskId, version: 4, status: 'failed' }],
        eligible_count: 1, total_matched: truncated ? 1001 : 1, truncated, preview_digest: digest });
      if (path === '/api/tasks/v2/batch' && conflict) {
        conflict = false;
        return route.fulfill({ status: 409, json: { detail: '队列已变化' } });
      }
      if (path === '/api/tasks/batch' || path === '/api/tasks/v2/batch') {
        return json({ applied: [taskId], stopped: [], skipped: [], failed: [] });
      }
      if (path === '/api/comment-batches/current') return json({ batch: publicBatch() });
      if (path === '/api/authors/' + author.id + '/comment-targets') return json({ matched: 1, skipped: 0, duplicates: 0, identity_limited: false });
      if (path === '/api/authors/' + author.id + '/comment-batches') {
        batch = { status: 'waiting_browser' };
        return json({ batch: publicBatch() });
      }
      if (path === '/api/comment-batches/' + batchId + '/browser') {
        return json({ batch: publicBatch(), work: { work_id: workId, token: browserJob, claimed: false } });
      }
      if (path === '/api/comment-batches/' + batchId + '/pause') {
        batch = { status: 'paused' };
        return json({ batch: publicBatch() });
      }
      if (path === '/api/comment-accounts') return json(account);
      if (path === '/api/comment-channel') return json({ channel: 'core' });
      if (path === commentBase + '/status') return json(archiveState);
      if (path === '/api/media/sign') {
        const expires_at = Math.floor(Date.now() / 1000) + 300;
        return json({ url: '/api/comment-assets/' + assetId + '?exp=' + expires_at + '&sig=' + sig, expires_at });
      }
      if (path === commentBase && method === 'GET') return json({ ...archiveState, next_offset: null, items: [
        url.searchParams.get('root_id')
          ? { id: '91', text: '我的楼中楼', reply_count: 0, attachments: [] }
          : { id: '9', text: '已保存的根评论', reply_count: 1, attachments: [{ id: assetId, status: 'saved',
              kind: 'image', url: '/api/comment-assets/' + assetId + '?exp=1&sig=' + sig, expires_at: 1 }] },
      ] });
      if (path === commentBase && method === 'POST') {
        const next = { ...saved, operation: 'queued', account_role: 'primary' };
        archiveState = { ...status, status: next };
        return json(next);
      }
      if (path === commentBase + '/export') return route.fulfill({ contentType: 'text/csv', body: 'id,text\n9,example\n' });
      if (path === '/api/settings') {
        if (method === 'PUT' && typeof body?.playback_hardware_acceleration === 'boolean') {
          hardwareAcceleration = body.playback_hardware_acceleration;
        }
        return json({ cookie_configured: true, cookie_effective: true, quality_policy: 'upstream',
          cookie_account: { nickname: '下载账号' }, download_concurrency: 4, request_delay_seconds: 6, download_dir: '/media',
          media_root: '/media', playback_hardware_acceleration: hardwareAcceleration });
      }
      if (path === '/api/cookie-sync' || path.startsWith('/api/cookie-sync/')) {
        return json({ id: handoff, status: 'waiting', message: '等待读取', expires_in: 600 });
      }
      if (path === '/api/auth/scoped-tokens' && method === 'GET') return json({
        items: [{ id: 'list-item', name: '旧设备', scope: 'sender', display_prefix: '只读前缀', last_used_at: 1700000000, token: '不应回显的列表字段' }],
        next_offset: null,
      });
      if (path === '/api/auth/scoped-tokens' && method === 'POST') return json({ token: issued });
      return route.fulfill({ status: 404, json: { detail: '未配置的测试路由：' + path } });
    }
    await page.route('**/*', route => new URL(route.request().url()).origin === origin ? serve(route) : route.abort());
    await page.addInitScript(() => {
      document.addEventListener('securitypolicyviolation', e => document.documentElement.setAttribute('data-csp-violation', e.violatedDirective));
      Object.defineProperty(navigator, 'clipboard', { value: { async writeText(s: string) {
        document.documentElement.setAttribute('data-copied-once', s ? 'yes' : 'no');
      } } });
    });
    await page.goto(origin + '/ui/#/' + hash);
    return { page, calls, errors, senderHeaders, truncate: () => { truncated = true; }, conflict: () => { conflict = true; } };
  }

  async function checkCsp(page: Page, errors: string[]) {
    assert.deepEqual(errors, []);
    assert.equal(await page.locator('[style]').count(), 0);
    assert.equal(await page.locator('html').getAttribute('data-csp-violation'), null);
    assert.equal(await page.evaluate(() => {
      const pane = document.querySelector('.view-scroll:not([hidden]), .player-pane:not([hidden])');
      return Boolean(pane && pane.scrollWidth <= pane.clientWidth + 1);
    }), true);
  }

  await t.test('全局 429 与低盘分别显示，即使任务已经取消且队列为空', async () => {
    for (const [remaining, lowDisk] of [[90, false], [0, true], [90, true]] as const) {
      const { page, calls } = await open('subscriptions', 1440, { remaining, lowDisk });
      try {
        const warnings = page.locator('.sidebar .task-warnings:visible');
        await warnings.getByText(remaining ? '429' : '低盘', { exact: true }).waitFor({ timeout: 4000 });
        assert.equal(await warnings.getByText('429', { exact: true }).count(), Number(remaining > 0));
        assert.equal(await warnings.getByText('低盘', { exact: true }).count(), Number(lowDisk));
        assert.ok(calls.some(call => call.path === '/api/diagnostics' && call.authorization === 'Bearer ' + admin));
      } finally { await page.close(); }
    }
  });

  await t.test('桌面订阅分页、可信作者筛选、播放与原播放器上的评论抽屉', async () => {
    const { page, calls, errors } = await open('subscriptions', 1440);
    try {
      await page.getByRole('button', { name: /已确认第一条/ }).waitFor();
      const loaded = page.waitForResponse(res => res.url().includes('author_key='));
      await page.getByRole('button', { name: /^筛选 ·/ }).click();
      await page.getByLabel('筛选已确认作者').selectOption(authorKey);
      await loaded;
      await page.getByRole('button', { name: /已确认第一条/ }).waitFor();
      await page.getByRole('button', { name: '加载更多作品' }).click();
      await page.getByRole('button', { name: /已确认第二条/ }).waitFor();
      assert.ok(calls.some(call => call.path === '/api/subscriptions/feed' && call.search.includes('cursor=next-here') && call.search.includes('author_key=')));
      await page.getByRole('button', { name: /已确认第一条/ }).click();
      await page.getByLabel('播放器实例').fill('此实例未重建');
      await page.getByRole('button', { name: '展开离线评论' }).click();
      const drawer = page.getByRole('dialog');
      await drawer.getByText('已保存的根评论').waitFor();
      await drawer.getByRole('img', { name: '评论图片' }).waitFor();
      assert.deepEqual(calls.find(call => call.path === '/api/media/sign')?.body,
        { kind: 'comment-asset', work_id: workId, index: assetId });
      assert.equal(calls.findIndex(call => call.path === commentBase + '/status') < calls.findIndex(call => call.path === commentBase), true);
      await drawer.getByRole('button', { name: '查看 1 条回复' }).click();
      await drawer.getByText('我的楼中楼').waitFor();
      const download = page.waitForEvent('download');
      await drawer.getByRole('button', { name: '导出 CSV' }).click();
      assert.equal((await download).suggestedFilename(), 'comments-' + workId + '.csv');
      assert.ok(calls.some(call => call.path === commentBase + '/export' && call.authorization === 'Bearer ' + admin));
      assert.equal(await drawer.getByLabel('本次通道').inputValue(), 'small');
      await drawer.getByLabel('本次通道').selectOption('large-core');
      await drawer.getByRole('button', { name: '更新评论' }).click();
      const confirmation = page.getByRole('dialog', { name: '更新评论 · 本次使用大号' });
      assert.equal(await confirmation.getByRole('button', { name: '确认使用大号' }).isDisabled(), true);
      assert.equal(calls.filter(call => call.path === commentBase && call.method === 'POST').length, 0);
      await confirmation.getByLabel('我确认仅本次使用大号').check();
      await confirmation.getByRole('button', { name: '确认使用大号' }).click();
      await drawer.getByText('等待保存').waitFor();
      assert.deepEqual(calls.find(call => call.path === commentBase && call.method === 'POST')?.body,
        { action: 'update', account_role: 'primary', allow_primary: true });
      await drawer.getByRole('button', { name: '关闭', exact: true }).click();
      assert.equal(await page.getByLabel('播放器实例').inputValue(), '此实例未重建');
      await checkCsp(page, errors);
    } finally { await page.close(); }
  });

  await t.test('任务抽屉入口、三类范围、条件超限、409 与独立删除语义', async () => {
    const { page, calls, errors, truncate, conflict } = await open('subscriptions', 1440);
    try {
      await page.getByRole('button', { name: '任务', exact: true }).click();
      const quickView = page.getByRole('dialog');
      await quickView.getByText('最近活动', { exact: true }).waitFor();
      await quickView.getByRole('button', { name: '完整工作台' }).click();
      await quickView.waitFor({ state: 'detached' });
      await page.getByText('合成失败说明').waitFor();
      const openAdvanced = () => page.getByRole('button', { name: '筛选与批量' }).click();
      const advanced = page.getByRole('dialog', { name: '筛选与批量' });
      await openAdvanced();
      await advanced.getByRole('button', { name: '全局恢复 · 仅解除 global' }).click();
      let dialog = page.getByRole('dialog', { name: '核对批量范围' });
      await dialog.getByText('只解除 global，不改变其他暂停来源。').waitFor();
      conflict();
      await dialog.getByRole('button', { name: '确认提交' }).click();
      await page.getByRole('alert').getByText(/任务版本或预览已变化/).waitFor();
      assert.deepEqual(calls.find(call => call.path.endsWith('/batch/preview'))?.body, { scope: 'global', action: 'resume' });
      await page.getByLabel('精确任务状态').selectOption('failed');
      assert.deepEqual(await page.getByLabel('条件批量操作').locator('option').allTextContents(), ['重试', '取消', '暂停', '恢复']);
      await page.getByRole('button', { name: '预览匹配任务' }).click();
      await dialog.getByText(/命中 1 条/).waitFor();
      await dialog.getByRole('button', { name: '确认提交' }).click();
      await page.getByText(/已提交 1 · 实际停止/).waitFor();
      assert.deepEqual(calls.filter(call => call.path === '/api/tasks/v2/batch').at(-1)?.body,
        { scope: 'filter', action: 'retry', items: [{ id: taskId, version: 4 }], preview_digest: digest });
      truncate();
      await openAdvanced();
      await advanced.getByRole('button', { name: '预览匹配任务' }).click();
      await dialog.getByText(/超过 1000 条/).waitFor();
      assert.equal(await dialog.getByRole('button', { name: '确认提交' }).isDisabled(), true);
      await dialog.getByRole('button', { name: '关闭' }).click();
      await advanced.getByRole('button', { name: '关闭' }).click();
      await page.getByLabel('选择本页').check();
      await page.getByRole('button', { name: '删除所选终态记录' }).click();
      await dialog.getByText(/不删已保存媒体/).waitFor();
      await dialog.getByRole('button', { name: '确认提交' }).click();
      await page.getByText(/已提交 1 · 实际停止/).waitFor();
      assert.deepEqual(calls.find(call => call.path === '/api/tasks/batch')?.body,
        { action: 'delete', ids: [taskId], expected_versions: { [taskId]: 4 }, terminal_only: true });
      await page.getByLabel('选择本页').check();
      await page.getByRole('button', { name: '取消并删除任务记录' }).filter({ visible: true }).click();
      dialog = page.getByRole('dialog', { name: '取消并删除任务记录' });
      await dialog.getByText(/其中未结束 0 条/).waitFor();
      await dialog.getByRole('button', { name: '确认提交' }).click();
      await page.getByText(/已提交 1 · 实际停止/).waitFor();
      assert.equal('terminal_only' in calls.filter(call => call.path === '/api/tasks/batch').at(-1)!.body!, false);
      await checkCsp(page, errors);
    } finally { await page.close(); }
  });

  await t.test('博主批量补评默认小号，兼容助手交接字段并可暂停', async () => {
    const { page, calls, errors } = await open('subscriptions?tab=authors', 390);
    try {
      await page.getByText('管理博主', { exact: true }).click();
      await page.getByRole('button', { name: '批量补评' }).click();
      const dialog = page.getByRole('dialog', { name: '补全博主离线评论' });
      await dialog.getByText(/可处理 1 条/).waitFor();
      const start = dialog.getByRole('button', { name: '开始补全' });
      await start.click();
      assert.equal(await dialog.getByRole('link', { name: '打开抖音继续补全' }).getAttribute('href'),
        'https://www.douyin.com/video/' + workId + '#library-comments=' + browserJob + '&library-comment-batch=' + batchId);
      const posted = calls.find(call => call.path.endsWith('/comment-batches') && call.method === 'POST')?.body;
      assert.equal(posted?.channel, 'browser');
      assert.equal(posted?.allow_primary, false);
      assert.match(String(posted?.request_id), /^[a-f0-9]{32}$/);
      await dialog.getByRole('button', { name: '暂停批次' }).click();
      await dialog.getByRole('button', { name: '继续批次' }).waitFor();
      assert.equal(await dialog.getByRole('link', { name: '打开抖音继续补全' }).count(), 0);
      await checkCsp(page, errors);
    } finally { await page.close(); }
  });

  await t.test('转码开关在双端深浅色保存，刷新后回读服务端', async () => {
    for (const width of [1440, 390]) {
      const { page, calls, errors } = await open('settings?group=playback&item=transcode', width);
      try {
        const card = page.locator('#pc-setting-transcode');
        const switchAt = (checked: boolean) => card.getByRole('switch', { name: '使用硬件加速', checked });
        for (const theme of ['dark', 'light']) {
          await page.evaluate(value => {
            localStorage.setItem('cloudrift.v2.device-preferences', JSON.stringify({ theme: value }));
            window.dispatchEvent(new Event('cloudrift:device-preferences'));
          }, theme);
          await page.locator('html[data-theme="' + theme + '"]').waitFor({ state: 'attached' });
          await card.getByText('VAAPI 可用 · QSV 未就绪').waitFor();
          await card.getByText(/转码并发 · 1 路/).waitFor();
          assert.equal(await card.getByRole('combobox').count(), 0);
          await switchAt(true).press('Space', { timeout: 5000 });
          await switchAt(false).waitFor();
          assert.deepEqual(calls.filter(call => call.path === '/api/settings' && call.method === 'PUT').at(-1)?.body,
            { playback_hardware_acceleration: false });
          await page.reload();
          await switchAt(false).waitFor();
          const box = await switchAt(false).boundingBox();
          assert.ok(box && box.width >= 36 && box.height >= 24 && box.x + box.width <= width);
          await switchAt(false).click();
          await switchAt(true).waitFor();
          await checkCsp(page, errors);
          if (process.env.CLOUDRIFT_TEST_ARTIFACTS) {
            await card.evaluate(el => el.scrollIntoView({ block: 'center' }));
            await page.screenshot({
              animations: 'disabled', path: process.env.CLOUDRIFT_TEST_ARTIFACTS + '/transcode-' + width + '-' + theme + '.png',
            });
          }
        }
      } finally { await page.close(); }
    }
  });

  await t.test('全局搜索按真实设置分组跳转', async () => {
    const { page } = await open('feed', 1440);
    try {
      for (const [query, id, label] of [
        ['追更', 'subscriptions', '订阅与更新'],
        ['安全', 'security', '安全与浏览器助手'],
        ['Sender 令牌', 'security', '安全与浏览器助手'],
      ]) {
        await page.getByRole('button', { name: '搜索 Ctrl K', exact: true }).click();
        await page.getByRole('combobox', { name: '搜索视频、博主、设置' }).fill(query);
        const group = page.getByRole('group', { name: '设置', exact: true });
        const option = group.getByRole('option').first();
        await option.waitFor();
        const result = await option.textContent();
        await option.click();
        await page.waitForURL('**/#/settings?group=*');
        assert.equal(new URL(page.url()).hash, '#/settings?group=' + id, query);
        assert.equal(result?.trim(), label, query);
        await page.getByRole('region', { name: label, exact: true }).waitFor();
      }
    } finally { await page.close(); }
  });

  await t.test('CR-3 关于：从双端设置打开双版本、用法及原 Sender 更新入口', async () => {
    const screenshots = process.env.CLOUDRIFT_ABOUT_SCREENSHOTS;
    if (screenshots) await mkdir(screenshots, { recursive: true });
    for (const width of [1440, 390]) {
      const { page, calls, errors, senderHeaders } = await open('workbench', width);
      try {
        const playbackRead = page.waitForResponse(r => new URL(r.url()).pathname === '/api/settings', { timeout: 4000 });
        if (width === 390) await page.getByRole('button', { name: '设置', exact: true }).click();
        else await page.getByRole('link', { name: '设置', exact: true }).click();
        await playbackRead;
        assert.equal(senderHeaders.length, 0);
        const trigger = page.getByRole('button', { name: '版本说明 / 关于', exact: true });
        await trigger.waitFor({ timeout: 3000 });
        const aboutStart = calls.length;
        await trigger.click();
        await page.waitForURL('**/#/settings?group=about');
        const about = page.getByRole('region', { name: '版本说明 / 关于', exact: true });
        await about.getByRole('heading', { level: 2, name: '版本说明 / 关于', exact: true }).waitFor();
        const versions = about.getByRole('article', { name: '当前版本' });
        await versions.getByText('1.5.0-test', { exact: true }).waitFor();
        await versions.getByText('8.7.6', { exact: true }).waitFor({ timeout: 3000 });
        assert.match(await versions.innerText(), /网站版本.*1\.5\.0-test.*Sender 版本（本站提供）.*8\.7\.6/s);
        assert.doesNotMatch(await versions.innerText(), /1\.13\.13|\br3\b/);
        assert.equal(await page.evaluate(() => Reflect.has(window, 'syntheticSenderExecuted')), false);
        assert.equal(senderHeaders.length, 1);
        assert.equal(senderHeaders[0]?.range, 'bytes=0-2047');
        assert.equal(senderHeaders[0]?.authorization, undefined);
        assert.equal(senderHeaders[0]?.cookie, undefined);
        assert.equal(calls.slice(aboutStart).some(({ path }) => ['/api/settings', '/api/auth/scoped-tokens'].includes(path)), false);
        const help = about.getByRole('article', { name: '快速使用' });
        assert.match(await help.innerText(), /视频库.*下载队列.*订阅/s);
        const notes = about.getByRole('article', { name: '更新说明' });
        assert.match(await notes.innerText(), /CR-4.*CR-3.*CR-2.*CR-1/s);
        assert.match(await notes.innerText(), /本地预览补封面.*保留已翻页的内容/s);
        assert.doesNotMatch(await notes.innerText(), /已上线|修复上游遗漏/);
        assert.equal(await about.locator('.primary').count(), 0);
        assert.equal(await page.getByRole('navigation', { name: '主导航' }).getByText('版本说明 / 关于').count(), 0);
        await checkCsp(page, errors);
        if (screenshots) await page.screenshot({ path: join(screenshots, `about-${width}.png`) });
        await help.getByRole('link', { name: '安装或更新浏览器助手' }).click();
        await page.waitForURL('**/#/settings?group=security&item=sender_install');
        const installer = page.getByRole('link', { name: '打开 Sender 安装脚本' });
        await installer.waitFor();
        assert.equal(await installer.getAttribute('href'), '/douyin-send.user.js');
      } finally { await page.close(); }
    }
  });

  await t.test('CR-3 关于：现有两种搜索可达，缩放等效宽度下内容不溢出', async () => {
    const longVersion = '9.8.7-' + 'test'.repeat(24);
    const { page, errors } = await open('settings', 1440, undefined, {
      status: 200, body: `// ==UserScript==\r\n// @version ${longVersion}\r\n// ==/UserScript==\r\n${'// data\n'.repeat(500)}`,
    });
    try {
      await page.getByRole('button', { name: '搜索 Ctrl K', exact: true }).waitFor({ timeout: 4000 });
      await page.keyboard.press('Control+k');
      const globalSearch = page.getByRole('combobox', { name: '搜索视频、博主、设置' });
      await globalSearch.fill('关于', { timeout: 3000 });
      await page.getByRole('option', { name: '版本说明 / 关于', exact: true }).click({ timeout: 3000 });
      await page.waitForURL('**/#/settings?group=about');
      const search = page.getByRole('searchbox', { name: '搜索设置项' });
      await search.fill('版本号');
      await page.getByRole('button', { name: '当前版本', exact: true }).click();
      await page.waitForURL('**/#/settings?group=about&item=about_versions');
      const versions = page.getByRole('article', { name: '当前版本' });
      await page.waitForFunction(() => document.activeElement?.id === 'pc-setting-about_versions');
      await versions.getByText(longVersion, { exact: true }).waitFor({ timeout: 3000 });
      for (const width of [720, 320]) {
        await page.setViewportSize({ width, height: 500 });
        const about = page.getByRole('region', { name: '版本说明 / 关于', exact: true });
        assert.equal(await about.evaluate(el => el.scrollWidth <= el.clientWidth + 1), true);
        const visibleVersion = versions.getByText(longVersion, { exact: true });
        assert.equal(await visibleVersion.evaluate(el => el.scrollWidth <= el.clientWidth + 1), true);
        const update = about.getByRole('link', { name: '安装或更新浏览器助手' });
        await update.scrollIntoViewIfNeeded();
        assert.equal(await update.evaluate(el => {
          const rect = el.getBoundingClientRect();
          return rect.left >= 0 && rect.right <= innerWidth && rect.top >= 0 && rect.bottom <= innerHeight;
        }), true);
        await checkCsp(page, errors);
      }
    } finally { await page.close(); }
  });

  await t.test('CR-3 关于：脚本不可读或版本不合法时不猜测、不误显示脚本正文', async () => {
    for (const sender of [
      { status: 404, body: 'synthetic-private-path' },
      { status: 200, body: '// ==UserScript==\n// @version /synthetic-private-path\n// ==/UserScript==\n// @version 8.7.6\n' },
      { status: 200, body: '// ==UserScript==\n' + ' '.repeat(2100) + '\n// @version 8.7.6\n// ==/UserScript==\n' },
    ]) {
      const { page, errors } = await open('settings?group=about', 390, undefined, sender);
      try {
        const versions = page.getByRole('article', { name: '当前版本' });
        await versions.getByText('1.5.0-test', { exact: true }).waitFor({ timeout: 3000 });
        await versions.getByText('暂无法读取', { exact: true }).waitFor({ timeout: 3000 });
        assert.doesNotMatch(await versions.innerText(), /synthetic-private-path|8\.7\.6/);
        assert.equal(await page.getByRole('link', { name: '安装或更新浏览器助手' }).isVisible(), true);
        await checkCsp(page, errors);
      } finally { await page.close(); }
    }
  });

  await t.test('桌面和手机直接显示全部 35 项设置，不需要展开', async () => {
    const groups = [
      ['播放与手势', 8, ['loop', 'gallery_swipe', 'transcode']],
      ['下载设置', 6, ['download_concurrency', 'request_delay_seconds', 'download_rules']],
      ['订阅与更新', 1, []],
      ['评论与账号', 3, ['comment_images']],
      ['安全与浏览器助手', 4, ['sender_install', 'logout']],
      ['存储与诊断', 4, ['diagnostics']],
      ['外观与快捷键', 6, ['dense', 'motion', 'reset_device']],
      ['版本说明 / 关于', 3, []],
    ] as const;
    for (const width of [1440, 390]) {
      const { page, errors } = await open('settings', width);
      try {
        const nav = page.getByRole('navigation', { name: '设置分组' });
        await nav.waitFor({ timeout: 4000 });
        for (const [name, count, formerlyHidden] of groups) {
          await nav.getByRole('button', { name, exact: true }).click();
          const group = page.getByRole('region', { name, exact: true });
          await group.waitFor();
          assert.equal(await group.getByRole('heading', { level: 3 }).count(), count, name);
          assert.equal(await group.getByRole('button', { name: /^(展开|收起)进阶$/ }).count(), 0);
          for (const key of formerlyHidden) assert.ok(await group.locator('#pc-setting-' + key).isVisible(), key);
          await checkCsp(page, errors);
          if (width === 390) await page.getByRole('button', { name: '返回分组' }).click();
        }
      } finally { await page.close(); }
    }
  });

  await t.test('手机设置分组、旧词搜索精确落位、Cookie 标题交接、Sender 明文只出现一次', async () => {
    const { page, calls, errors } = await open('settings', 390);
    try {
      assert.equal(await page.getByRole('navigation', { name: '设置分组' }).getByRole('button').count(), 8);
      const search = page.getByRole('searchbox', { name: '搜索设置项' });
      await search.fill('下载并发');
      await page.getByRole('button', { name: '同时下载的文件数', exact: true }).click();
      const control = page.getByRole('slider', { name: '同时下载的文件数' });
      await control.waitFor();
      assert.equal(await page.locator('#pc-setting-download_concurrency').getAttribute('data-setting-match'), 'true');
      const heading = page.locator('.pc-group-heading').filter({ has: page.getByRole('heading', { name: '下载设置', exact: true }) });
      await heading.getByRole('button', { name: 'Cookie 同步' }).click();
      const sync = page.getByRole('dialog', { name: '从浏览器同步下载 Cookie' });
      assert.equal(await sync.getByRole('link', { name: '打开抖音同步' }).getAttribute('href'),
        'https://www.douyin.com/jingxuan#library-cookie-sync=' + handoff);
      await sync.getByRole('button', { name: '关闭' }).click();
      const cookie = page.getByRole('textbox', { name: '下载 Cookie', exact: true });
      assert.equal(await cookie.getAttribute('type'), 'password');
      assert.equal(await cookie.inputValue(), '');
      await page.getByRole('button', { name: '返回分组' }).click();
      await page.waitForFunction(() => document.querySelector<HTMLInputElement>('.pc-settings-search')?.value === '下载并发');
      await page.getByRole('button', { name: '清除', exact: true }).click();
      await page.getByRole('navigation', { name: '设置分组' }).getByRole('button', { name: '安全与浏览器助手' }).click();
      await page.getByText(/只读前缀/).waitFor();
      assert.equal(await page.getByText('不应回显的列表字段').count(), 0);
      await page.getByRole('textbox', { name: 'Sender 令牌名称' }).fill('临时测试');
      await page.getByRole('button', { name: '签发 Sender 令牌' }).click();
      const reveal = page.getByRole('dialog', { name: '只展示一次的 Sender 令牌' });
      const plaintext = reveal.getByLabel('本次 Sender 令牌明文');
      await plaintext.waitFor();
      assert.equal(await plaintext.inputValue(), issued);
      await reveal.getByRole('button', { name: '复制并关闭' }).click();
      await reveal.waitFor({ state: 'detached' });
      assert.equal(await page.locator('html').getAttribute('data-copied-once'), 'yes');
      assert.equal(await page.getByLabel('本次 Sender 令牌明文').count(), 0);
      assert.deepEqual(calls.find(call => call.path === '/api/auth/scoped-tokens' && call.method === 'POST')?.body,
        { name: '临时测试', scope: 'sender' });
      await checkCsp(page, errors);
    } finally { await page.close(); }
  });
});
