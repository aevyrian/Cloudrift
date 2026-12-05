import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';
import type { Locator, Page } from 'playwright-core';
import { build } from 'vite';

const root = fileURLToPath(new URL('../', import.meta.url));
const src = (p: string) => JSON.stringify(fileURLToPath(new URL('../src/' + p, import.meta.url)).replaceAll('\\', '/'));
const fixture = [
  "import { createElement as h } from 'react';",
  "import { createRoot } from 'react-dom/client';",
  'import { App } from ' + src('App.tsx') + ';',
  'import { createRouter } from ' + src('core/state/router.ts') + ';',
  'import { createApiClient } from ' + src('core/api/client.ts') + ';',
  'import { composeFeatureRegistry } from ' + src('features/registry.ts') + ';',
  'import { packageCSlots } from ' + src('features/packageC.ts') + ';',
  ...['base', 'shell', 'ui'].map(p => 'import ' + src('styles/' + p + '.css') + ';'),
  "const ready = { phase: 'ready', authGeneration: 1, navigationScope: 'cr2', session: { version: 'synthetic', capabilities: {} } };",
  'const keep = new AbortController();',
  "const { api } = createApiClient(location.origin, { current: () => ({ generation: 1, credential: 'synthetic-cr2-admin', signal: keep.signal }), expire() {} });",
  "const stubborn = new URLSearchParams(location.search).get('stubborn');",
  "const client = stubborn ? { ...api, request: (path, opts) => api.request(path, path === stubborn ? { ...opts, signal: undefined } : opts) } : api;",
  "const controller = { apiClient: client, getSnapshot: () => ready, subscribe: () => () => {}, async start() {}, async rotateKey() {}, logout() {} };",
  "const router = createRouter(window);",
  "createRoot(document.getElementById('root')).render(h(App, { controller, router, registry: composeFeatureRegistry({}, packageCSlots) }));",
].join('\n');
const origin = 'http://cloudrift-cr2.test';
const idA = '000000000000000a', idB = '000000000000000b', idC = '000000000000000c';
const missingId = '000000000000000d';
const authorId = 'synthetic-author';
const author = { id: authorId, name: '合成博主', url: 'https://www.douyin.com/user/cr2', interval_minutes: 4320, enabled: true };
const detailPath = (id: string) => '/api/tasks/v2/' + id;
const authorCheckPath = '/api/authors/' + authorId + '/check';
const taskRoute = (id: string) => '#/workbench?task_id=' + id;
const share = 'https://www.douyin.com/video/7000000000000000011';
const task = (id: string, changes: Record<string, unknown> = {}) => ({
  id, link: share, kind: 'detail', row_version: 2, status: 'queued', display_bucket: 'queued',
  display_state: 'queued', display_label: '排队中', allowed_actions: [], preview: [{ desc: '测试目标 ' + id }], ...changes,
});
type Call = { method: string; url: URL; body: unknown };
const callPaths = (calls: Call[], method: string) => calls.filter(c => c.method === method).map(c => c.url.pathname);
const detailReads = (calls: Call[]) => callPaths(calls, 'GET').filter(p => p.startsWith('/api/tasks/v2/'));
const button = (scope: Page | Locator, name: string) => scope.getByRole('button', { name, exact: true });
const click = (locator: Locator) => locator.evaluate(el => (el as HTMLElement).click());
const enter = (locator: Locator, value: string) => locator.evaluate((el, value) => {
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(el, value);
  el.dispatchEvent(new Event('input', { bubbles: true }));
}, value);
const visible = (locator: Locator) => locator.waitFor({ state: 'visible', timeout: 2300 });
const dialog = (page: Page) => page.getByRole('dialog', { name: '任务详情' });
async function opened(page: Page, id: string) {
  await visible(dialog(page).getByRole('heading', { name: '测试目标 ' + id }));
  assert.equal(new URL(page.url()).searchParams.get('task_id'), null); // ID stays in the existing hash.
  assert.equal(new URLSearchParams(new URL(page.url()).hash.split('?')[1]).get('task_id'), id);
}
async function submit(page: Page, root: Page | Locator = page) {
  await enter(root.getByRole('textbox', { name: '抖音作品、作者或合集分享链接' }), share);
  await click(button(root, '提交下载'));
}
const receipt = (scope: Page | Locator) => button(scope, '查看任务详情');

test('CR-2 合成 API、真实路由和任务工作台', async t => {
  const bundle = await build({
    root, configFile: false, logLevel: 'silent', esbuild: { jsx: 'automatic' },
    plugins: [{ name: 'cr2-fixture', resolveId(id) { if (id === 'cr2') return '\0cr2'; },
      load(id) { if (id === '\0cr2') return fixture; } }],
    build: { write: false, assetsInlineLimit: 0, rollupOptions: { input: 'cr2' } },
  });
  assert.ok(!Array.isArray(bundle) && 'output' in bundle);
  const assets = new Map(bundle.output.map(asset => ['/' + asset.fileName, 'code' in asset ? asset.code : asset.source]));
  const script = [...assets.keys()].find(p => p.endsWith('.js'));
  const css = [...assets.keys()].find(p => p.endsWith('.css'));
  const browser = await chromium.launch(process.env.CLOUDRIFT_CHROMIUM
    ? { executablePath: process.env.CLOUDRIFT_CHROMIUM } : { channel: 'chrome' });
  t.after(() => browser.close());

  async function open(path = '#/workbench', options: {
    width?: number; result?: unknown; list?: (u: URL) => unknown[]; rows?: Map<string, unknown>;
    detailGate?: (id: string) => Promise<void>; stubborn?: string; taskPage?: object;
  } = {}) {
    const page = await browser.newPage({ viewport: { width: options.width ?? 1280, height: 820 } });
    page.setDefaultTimeout(2400);
    const calls: Call[] = [];
    const errors: Error[] = [];
    page.on('pageerror', error => errors.push(error));
    await page.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url());
      if (url.origin !== origin) return route.abort();
      if (url.pathname === '/') return route.fulfill({ contentType: 'text/html',
        body: '<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="' + css
          + '"><div id="root"></div><script type="module" src="' + script + '"></script>' });
      const asset = assets.get(url.pathname);
      if (asset) return route.fulfill({ contentType: url.pathname.endsWith('.css') ? 'text/css' : 'application/javascript',
        body: typeof asset === 'string' ? asset : Buffer.from(asset) });
      if (!url.pathname.startsWith('/api/')) return route.fulfill({ status: 204 });
      const method = request.method(), p = url.pathname;
      calls.push({ method, url, body: request.postDataJSON() });
      const json = (value: unknown) => route.fulfill({ json: value });
      if (p === '/api/tasks' || p === authorCheckPath || p === '/api/tasks/' + idA + '/retry') {
        return json(options.result ?? { id: idB });
      }
      if (p === '/api/tasks/v2/batch/preview') return json({ total_matched: 1, eligible_count: 1,
        preview_digest: 'a'.repeat(64), truncated: false, items: [{ id: idA, status: 'failed', version: 2 }] });
      if (p === '/api/tasks/v2/batch') return json({ applied: [idA], stopped: [], skipped: [], failed: [],
        retry_tasks: [{ source_id: idA, task_id: idB }] });
      if (p === '/api/tasks/v2') {
        if (options.taskPage) return json(options.taskPage);
        const items = options.list?.(url) ?? [];
        return json({ items, total: items.length ? 61 : 0, next_offset: items.length && url.searchParams.get('offset') === '0' ? 50 : null,
          bucket_counts: { active: 0, queued: 0, scheduled: 0, confirmation: 0, paused: 0, history: items.length },
          queue_paused: false, queue_resume_at: Date.now() / 1000 + 3600, disk: { disk_low: false }, version: 'cr2' });
      }
      if (p.startsWith('/api/tasks/v2/')) {
        const id = p.split('/').at(-1)!;
        await options.detailGate?.(id);
        if (id === missingId) return route.fulfill({ status: 404, json: { detail: 'fixture API not found' } });
        return json(options.rows?.get(id) ?? task(id));
      }
      if (p === '/api/authors') return json(method === 'POST' ? author : [author]);
      if (p === '/api/subscriptions/authors') return json({ items: [author], next_cursor: null, has_more: false });
      if (p === '/api/subscriptions/feed') return json({ items: [], next_cursor: null, has_more: false });
      if (p === '/api/comment-batches/current') return json({ batch: null });
      if (p === '/api/diagnostics') return json({ queue: { rate_limit_429_remaining_s: 0 } });
      return route.fulfill({ status: 404, json: { detail: 'unexpected fixture API: ' + p } });
    });
    await page.goto(origin + '/' + (options.stubborn ? '?stubborn=' + encodeURIComponent(options.stubborn) : '') + path);
    return { page, calls, close: async () => { await page.close(); assert.deepEqual(errors, []); } };
  }

  await t.test('首次登记在 390px 持续显示回执，点击才 GET 精确详情', async tt => {
    const app = await open('#/workbench', { width: 390, result: { id: idA, status: 'queued' } });
    tt.after(app.close);
    await submit(app.page);
    const link = receipt(app.page);
    await visible(link);
    await link.evaluate(el => el.scrollIntoView({ block: 'center' }));
    const bounds = (await link.boundingBox())!;
    assert.ok(bounds.x >= 0 && bounds.x + bounds.width <= 390 && bounds.y >= 0 && bounds.y + bounds.height <= 820);
    await visible(app.page.getByText('任务已接收。', { exact: true }));
    assert.equal(await dialog(app.page).count(), 0);
    assert.deepEqual(detailReads(app.calls), []);
    await click(link);
    await opened(app.page, idA);
    assert.deepEqual(app.calls.filter(c => c.method === 'POST').map(c => [c.url.pathname, c.body]),
      [['/api/tasks', { link: share, kind: 'auto' }]]);
    assert.deepEqual(detailReads(app.calls), [detailPath(idA)]);
  });

  await t.test('相同链接复用旧 ID，两次回执不说新建，关详情后同 hash 能重开', async tt => {
    const app = await open('#/workbench', { result: { id: idB, status: 'downloading' } });
    tt.after(app.close);
    await submit(app.page);
    await visible(app.page.getByText('任务已接收。', { exact: true }));
    await click(receipt(app.page));
    await opened(app.page, idB);
    await click(button(dialog(app.page), '关闭'));
    await submit(app.page);
    await visible(app.page.getByText('任务已接收。', { exact: true }));
    await click(receipt(app.page));
    await opened(app.page, idB);
    assert.deepEqual(callPaths(app.calls, 'POST'), ['/api/tasks', '/api/tasks']);
    assert.deepEqual(detailReads(app.calls), [detailPath(idB), detailPath(idB)]);
  });

  await t.test('最近任务抽屉沿用原回执位，不从列表猜 ID', async tt => {
    const app = await open('#/workbench', { result: { id: idC }, list: () => [task(idA)] });
    tt.after(app.close);
    await click(button(app.page, '任务'));
    const quick = app.page.getByRole('dialog', { name: '最近任务' });
    await submit(app.page, quick);
    await click(receipt(quick));
    await opened(app.page, idC);
    assert.equal(await quick.count(), 0);
    assert.deepEqual(detailReads(app.calls), [detailPath(idC)]);
    assert.deepEqual(callPaths(app.calls, 'POST'), ['/api/tasks']);
  });

  await t.test('立即检查补齐回执使用复用任务 ID，原作者筛选入口不被替换', async tt => {
    const app = await open('#/subscriptions?tab=authors', { width: 390, result: { id: idA, author_id: null } });
    tt.after(app.close);
    const row = app.page.locator('article').filter({ hasText: author.name });
    await click(row.getByText('管理博主', { exact: true }));
    await click(button(row, '立即检查补齐'));
    await visible(row.getByText('检查已接收。', { exact: true }));
    await visible(button(row, '查看任务'));
    await click(receipt(row));
    await opened(app.page, idA);
    assert.deepEqual(callPaths(app.calls, 'POST'), [authorCheckPath]);
    assert.deepEqual(detailReads(app.calls), [detailPath(idA)]);
    assert.equal(new URL(app.page.url()).hash, taskRoute(idA));
  });

  await t.test('添加订阅博主的首次检查用检查回执，不把博主 ID 当任务 ID', async tt => {
    const app = await open('#/subscriptions?tab=authors', { result: { id: idC } });
    tt.after(app.close);
    await enter(app.page.getByRole('textbox', { name: '博主分享链接或主页链接' }), author.url);
    await click(button(app.page, '添加博主'));
    await visible(app.page.getByText('博主已登记，检查已接收。', { exact: true }));
    await click(receipt(app.page));
    await opened(app.page, idC);
    assert.deepEqual(callPaths(app.calls, 'POST'), ['/api/authors', authorCheckPath]);
    assert.deepEqual(detailReads(app.calls), [detailPath(idC)]);
  });

  const failed = task(idA, { status: 'failed', display_bucket: 'history', display_label: '失败', allowed_actions: ['retry'] });
  await t.test('单项重试读取响应后继，而非重试请求中的原任务', async tt => {
    const app = await open('#/workbench', { result: { id: idB }, list: () => [failed] });
    tt.after(app.close);
    const row = app.page.locator('article.pc-task').filter({ hasText: idA });
    await click(row.getByText('操作', { exact: true }));
    await click(button(row, '重试'));
    await visible(app.page.getByText('重试已接收。', { exact: true }));
    await click(receipt(app.page));
    await opened(app.page, idB);
    assert.deepEqual(callPaths(app.calls, 'POST'), ['/api/tasks/' + idA + '/retry']);
    assert.deepEqual(detailReads(app.calls), [detailPath(idB)]);
  });

  await t.test('冻结批量重试从原回执位打开后继，已提交计数仍表示原记录', async tt => {
    const app = await open('#/workbench', { list: () => [failed] });
    tt.after(app.close);
    await click(app.page.getByRole('checkbox', { name: '选择 测试目标 ' + idA }));
    await click(button(app.page.locator('.pc-batch-strip'), '重试'));
    await click(button(app.page.getByRole('dialog', { name: '核对批量范围' }), '确认提交'));
    const results = app.page.getByRole('region', { name: '批量处理结果' });
    await visible(results.getByText(/^已提交 1/));
    await click(results.getByText('查看重试回执', { exact: true }));
    await click(receipt(results));
    await opened(app.page, idB);
    assert.deepEqual(callPaths(app.calls, 'POST'), ['/api/tasks/v2/batch/preview', '/api/tasks/v2/batch']);
    assert.deepEqual(detailReads(app.calls), [detailPath(idB)]);
  });

  const now = Math.floor(Date.now() / 1000);
  for (const [title, props, expected] of [
    ['真实队列冷却', { status: 'queued', display_state: 'queue_cooldown', display_label: '队列冷却中', auto_resume_at: now + 120 }, true],
    ['未来自动补跑', { status: 'queued', display_bucket: 'scheduled', display_label: '等待补跑', auto_resume_at: now + 3600 }, true],
    ['人工暂停', { status: 'paused', display_bucket: 'paused', display_label: '人工暂停', pause_source: 'manual' }, false],
    ['低盘等待', { status: 'queued', display_label: '队列冷却中', pause_source: null, disk_blocked: true }, false],
    ['待确认', { status: 'awaiting_confirmation', display_bucket: 'confirmation', display_label: '待确认' }, false],
    ['过期风控人工恢复', { status: 'rate_limited', display_bucket: 'paused', display_label: '风控暂停', pause_source: 'rate_limit', auto_resume_at: null }, false],
    ['时间已到但尚未刷新队列', { status: 'queued', display_label: '排队中', auto_resume_at: now - 15 }, false],
  ] as const) {
    await t.test(title, async tt => {
      const row = task(idA, { retry_at: now + 150, queue_resume_at: now + 300, ...props });
      const app = await open(taskRoute(idA), { rows: new Map([[idA, row]]), list: () => [row] });
      tt.after(app.close);
      await opened(app.page, idA);
      const eta = dialog(app.page).getByText(/^预计 /);
      assert.equal(await eta.count(), Number(expected));
      if (expected && 'auto_resume_at' in props && props.auto_resume_at) {
        const date = new Date(props.auto_resume_at * 1000).toLocaleString('zh-CN',
          { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
        assert.equal(await eta.textContent(), '预计 ' + date);
      }
      const label = title === '低盘等待' ? title : props.display_label;
      assert.equal(await dialog(app.page).getByText(label, { exact: true }).count(), 1);
      assert.equal(await app.page.getByText(/^队列预计 /).count(), 0);
      assert.deepEqual(detailReads(app.calls), [detailPath(idA)]);
      assert.deepEqual(callPaths(app.calls, 'POST'), []);
    });
  }

  type RetryPlanSnapshot = { list: object; detail: { id: string; message: string; retry_at: number } };
  const snapshots = JSON.parse(execFileSync(process.env.CLOUDRIFT_PYTHON || 'python',
    ['-X', 'utf8', '-B', '-m', 'tests.test_cr2_retry_plan_payload'],
    { cwd: fileURLToPath(new URL('../../', import.meta.url)), encoding: 'utf8' })) as Record<string, RetryPlanSnapshot>;
  const plan = snapshots.failed_then_scheduled.detail.message;
  const errorStart = plan.indexOf('原错误：');
  assert.ok(errorStart > 0);
  const originalError = plan.slice(errorStart);
  assert.ok(originalError.includes('合成解析失败（应保留释义）') && originalError.includes('[REDACTED]'));
  for (const [name, label, source, expected] of [
    ['failed_then_scheduled', '等待补跑', '', plan],
    ['manual', '人工暂停', '手动', originalError],
    ['manual_resumed', '等待补跑', '', plan],
    ['global', '全局暂停', '全局', originalError],
    ['disk_blocked', '低盘等待', '', originalError],
    ['disk_paused', '低盘暂停', '低盘', originalError],
    ['disk_resumed', '等待补跑', '', plan],
    ['ordinary', '人工暂停', '手动', snapshots.ordinary.detail.message],
  ] as const) {
    await t.test('后端补跑回放：' + name + '，列表／详情／抽屉', async tt => {
      const snap = snapshots[name];
      const id = snap.detail.id;
      assert.equal(snap.detail.retry_at, snapshots.failed_then_scheduled.detail.retry_at);
      if (expected === originalError) assert.equal(snap.detail.message, plan, 'API 仍返回原始计划与脱敏错误');
      const app = await open('#/workbench', { taskPage: snap.list, rows: new Map([[id, snap.detail]]) });
      tt.after(app.close);
      async function displayed(scope: Locator) {
        const message = scope.locator('.pc-stack.pc-tight > p.pc-wrap').first();
        await visible(message);
        const state = scope.locator('.pc-tag[class*="pc-state--"]');
        await visible(state);
        return {
          message: await message.innerText(), label: await state.innerText(),
          source: source ? await scope.getByText('来源 · ' + source, { exact: true }).isVisible() : true,
          hasEta: await scope.getByText(/^预计 /).isVisible(),
        };
      }
      const card = app.page.locator('article.pc-task');
      const actual = { list: await displayed(card), detail: {}, drawer: {} };
      await click(card.getByText('操作', { exact: true }));
      await click(button(card, '查看详情'));
      actual.detail = await displayed(dialog(app.page));
      await click(button(dialog(app.page), '关闭'));
      await click(app.page.locator('.sidebar').getByRole('button', { name: /^任务/ }));
      const drawer = app.page.getByRole('dialog', { name: '最近任务' });
      actual.drawer = await displayed(drawer.locator('article'));
      const wanted = { message: expected, label, source: true, hasEta: expected === plan };
      assert.deepEqual(actual, { list: wanted, detail: wanted, drawer: wanted });
      assert.deepEqual(detailReads(app.calls), [detailPath(id)]);
      assert.deepEqual(callPaths(app.calls, 'POST'), []);
    });
  }

  await t.test('当前筛选和第 2 页不含目标，提交后仍按 ID 直达并保留筛选/分页', async tt => {
    const app = await open('#/workbench?author_id=' + authorId, { result: { id: idB }, list: () => [task(idC)] });
    tt.after(app.close);
    await click(button(app.page, '筛选与批量'));
    await enter(app.page.getByRole('textbox', { name: '搜索任务关键词' }), '无关');
    await click(app.page.getByRole('dialog', { name: '筛选与批量' }).getByRole('button', { name: '关闭', exact: true }));
    await click(button(app.page, '下一页'));
    await visible(app.page.getByText(/第 2 页/));
    await submit(app.page);
    await click(receipt(app.page));
    await opened(app.page, idB);
    assert.deepEqual(detailReads(app.calls), [detailPath(idB)]);
    assert.equal(new URL(app.page.url()).hash, '#/workbench?author_id=' + authorId + '&task_id=' + idB);
    await click(button(dialog(app.page), '关闭'));
    await click(button(app.page, '筛选与批量'));
    assert.equal(await app.page.getByRole('textbox', { name: '搜索任务关键词' }).inputValue(), '无关');
    await click(app.page.getByRole('dialog', { name: '筛选与批量' }).getByRole('button', { name: '关闭', exact: true }));
    await visible(app.page.getByText(/第 2 页/));
    assert.ok(app.calls.some(c => c.url.searchParams.get('offset') === '50' && c.url.searchParams.get('q') === '无关'
      && c.url.searchParams.get('author_id') === authorId));
    assert.deepEqual(callPaths(app.calls, 'POST'), ['/api/tasks']);
  });

  await t.test('无效目标提示友好并停止详情轮询，历史回到原详情，不猜任务或创建', async tt => {
    const app = await open(taskRoute(idA), { list: () => [task(idC)] });
    tt.after(app.close);
    await opened(app.page, idA);
    await app.page.evaluate(hash => { location.hash = hash; }, taskRoute(missingId));
    await visible(dialog(app.page).getByRole('alert').getByText(/^这条任务已不存在/));
    await app.page.clock.install();
    await app.page.clock.runFor(13000);
    assert.deepEqual(detailReads(app.calls), [detailPath(idA), detailPath(missingId)]);
    await app.page.goBack();
    await opened(app.page, idA);
    assert.deepEqual(detailReads(app.calls), [detailPath(idA), detailPath(missingId), detailPath(idA)]);
    assert.deepEqual(callPaths(app.calls, 'POST'), []);
  });

  await t.test('没有有效的响应 ID 时保留回执但不猜目标', async tt => {
    const app = await open('#/workbench', { result: { status: 'queued', author_id: idC }, list: () => [task(idC)] });
    tt.after(app.close);
    await submit(app.page);
    await visible(app.page.getByText('任务已接收。', { exact: true }));
    assert.equal(await receipt(app.page).count(), 0);
    assert.deepEqual(detailReads(app.calls), []);
    assert.deepEqual(callPaths(app.calls, 'POST'), ['/api/tasks']);
  });

  await t.test('详情 A 响应迟于 B，不覆盖当前目标', async tt => {
    let release!: () => void, markA!: () => void;
    const gate = new Promise<void>(resolve => { release = resolve; });
    const first = new Promise<void>(resolve => { markA = resolve; });
    const app = await open(taskRoute(idA), { stubborn: detailPath(idA),
      detailGate: async id => { if (id === idA) { markA(); await gate; } } });
    tt.after(app.close);
    try {
      await first;
      await app.page.evaluate(hash => { location.hash = hash; }, taskRoute(idB));
      await opened(app.page, idB);
      const late = app.page.waitForResponse(res => new URL(res.url()).pathname === detailPath(idA));
      release();
      assert.equal((await late).status(), 200);
      await app.page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
      assert.equal(await dialog(app.page).getByRole('heading', { name: '测试目标 ' + idB }).count(), 1);
      assert.equal(await dialog(app.page).getByRole('heading', { name: '测试目标 ' + idA }).count(), 0);
      assert.deepEqual(detailReads(app.calls), [detailPath(idA), detailPath(idB)]);
      assert.deepEqual(callPaths(app.calls, 'POST'), []);
    } finally { release(); }
  });
});
