import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdir, readFile } from 'node:fs/promises';
import { extname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';

const csp = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; media-src 'self' blob:; connect-src 'self'; base-uri 'none'; form-action 'self'; object-src 'none'; frame-ancestors 'none'";
const dist = new URL('../dist/', import.meta.url);
const artifacts = new URL('../artifacts/', import.meta.url);
const credential = 'Ab!cDe';
const work = '7654321000012345678';
const author = 'sec_uid:cat-editor';
const pendingAuthor = 'sec_uid:pending-cat';
const pendingGalleryAuthor = 'sec_uid:pending-gallery';
const avatar = '/ui/assets/author-fixture.svg';
const calls = [];
let needsSetup = true;
let limited = false;
const types = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.css': 'text/css' };
const server = createServer(async (req, res) => {
  const request = new URL(req.url, 'http://localhost');
  const path = request.pathname;
  res.setHeader('X-Content-Type-Options', 'nosniff');
  res.setHeader('Content-Security-Policy', csp);
  function json(status, value) {
    res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
    res.end(JSON.stringify(value));
  }
  if (path.startsWith('/api/')) {
    calls.push({ path, search: request.search, authorization: req.headers.authorization });
    if (path === '/api/auth') return json(200, { setup_required: needsSetup });
    if (path === '/api/auth/setup' && req.method === 'POST') {
      let body = '';
      for await (const chunk of req) body += chunk;
      if (req.headers['x-cloudrift-setup-code'] || JSON.parse(body).key !== credential) {
        return json(422, { detail: '初始化请求格式不正确' });
      }
      needsSetup = false;
      return json(200, { ok: true });
    }
    if (path === '/api/auth/session' && limited) {
      res.setHeader('Retry-After', '2');
      return json(429, { detail: '认证尝试过多' });
    }
    if (req.headers.authorization !== 'Bearer ' + credential) return json(401, { detail: '凭据已失效' });
    if (path === '/api/auth/session') return json(200, { version: '1.5.0-fixture', capabilities: { history_thumbnails: true } });
    if (path === '/api/works/' + work) return json(200, {
      id: work, author: '喵星编辑部', description: '猫咪环游', favorite: false, files: [],
    });
    const query = request.searchParams.get('q');
    if (query && query !== '猫咪' && (path === '/api/library/v2' || path === '/api/library/authors')) {
      return json(200, { items: [], page_state: 'end' });
    }
    if (path === '/api/library/v2') {
      const key = request.searchParams.get('author_key');
      if (key === pendingAuthor || key === pendingGalleryAuthor) {
        return json(200, { items: [], page_state: 'index_pending', next_cursor: 'pending' });
      }
      return json(200, { items: [{
        id: work, title: '真实接口模拟 · 猫咪环游', author_name: '喵星编辑部',
      }], page_state: 'end' });
    }
    if (path === '/api/library/authors') return json(200, { items: [{
      author_key: author, name: '喵星编辑部', local_work_count: 1,
    }], page_state: 'end' });
    if (path.startsWith('/api/library/authors/')) {
      const key = decodeURIComponent(path.split('/').at(-1));
      if (key === pendingAuthor) return json(503, { code: 'index_pending', detail: '作者目录暂未就绪' });
      if (key === author || key === pendingGalleryAuthor) return json(200, {
        author_key: key, name: '喵星编辑部', registered: false, local_work_count: key === author ? 1 : 0,
        avatar_url: key === author ? avatar : null,
      });
    }
    if (path === '/api/legacy') return json(200, { configured: true, status: 'scanning', scanned_files: 1, indexed_works: 0 });
    return json(404, { detail: '未找到' });
  }
  if (path === avatar) {
    res.writeHead(200, { 'Content-Type': 'image/svg+xml' });
    return res.end('<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40"><circle cx="20" cy="20" r="20" fill="green"/></svg>');
  }
  const file = path === '/ui/' ? 'index.html' : /^\/ui\/assets\/[a-zA-Z0-9_.-]+$/.test(path) ? path.slice(4) : null;
  if (!file) { res.writeHead(404).end(); return; }
  try {
    const asset = await readFile(new URL(file, dist));
    res.writeHead(200, { 'Content-Type': types[extname(file)] });
    res.end(asset);
  } catch { res.writeHead(404).end(); }
});
await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
const origin = 'http://127.0.0.1:' + server.address().port;
const url = origin + '/ui/';
let browser;
const violations = [];
const pageErrors = [];
try {
  browser = await chromium.launch(process.env.CLOUDRIFT_CHROMIUM
    ? { executablePath: process.env.CLOUDRIFT_CHROMIUM } : { channel: 'chrome' });
  await mkdir(artifacts, { recursive: true });
  async function setupPage(viewport) {
    const page = await browser.newPage({ viewport });
    page.on('pageerror', error => pageErrors.push(error.message));
    page.on('request', request => assert.equal(new URL(request.url()).origin, origin));
    await page.addInitScript(() => {
      window.cspViolations = [];
      document.addEventListener('securitypolicyviolation', event => window.cspViolations.push(event.violatedDirective));
    });
    return page;
  }
  async function checkAuthorHome(page, theme) {
    const open = key => page.goto(url + '#/author/' + encodeURIComponent(key));
    await page.evaluate(theme => {
      localStorage.setItem('cloudrift.v2.device-preferences', JSON.stringify({ theme }));
      window.dispatchEvent(new Event('cloudrift:device-preferences'));
    }, theme);
    await open(author);
    const image = page.locator('.b-author-profile img');
    await image.waitFor({ timeout: 4000 });
    await page.waitForFunction(() => document.querySelector('.b-author-profile img')?.naturalWidth > 0);
    assert.equal(new URL(await image.evaluate(el => el.src)).pathname, avatar);
    assert.equal(await page.locator('.b-author-profile .b-avatar').textContent(), '');
    assert.equal(await page.getByText('开始只读扫描', { exact: false }).count(), 0);

    await open(pendingGalleryAuthor);
    await page.getByText('索引准备中，可稍后继续。', { exact: true }).waitFor();
    const guide = page.locator('.b-author-index-help');
    await guide.waitFor({ timeout: 4000 });
    assert.equal(await page.locator('.b-author-profile .b-avatar').textContent(), '喵');

    await open(pendingAuthor);
    await page.getByRole('heading', { name: '作者目录准备中' }).waitFor();
    await page.getByText('作者目录暂未就绪', { exact: true }).waitFor();
    await page.getByText('索引准备中，可稍后继续。', { exact: true }).waitFor();
    await guide.waitFor({ timeout: 4000 });
    assert.equal(await guide.count(), 1);
    assert.match(await guide.textContent(), /存储与诊断.*旧库扫描.*开始只读扫描.*扫描中.*不用再点.*等扫完再回到这个作者页/s);
    assert.doesNotMatch(await guide.textContent(), /展开进阶/);
    assert.equal(await guide.evaluate(el => {
      const style = getComputedStyle(el), secondary = getComputedStyle(document.querySelector('.b-author-key'));
      const rect = el.getBoundingClientRect();
      return style.color === secondary.color && style.fontSize === secondary.fontSize &&
        rect.left >= 0 && rect.right <= innerWidth && rect.bottom <= innerHeight;
    }), true);
    assert.equal(await page.locator('html').getAttribute('data-theme'), theme);
    assert.equal(await page.locator('[data-work-id]').count(), 0);
    await page.screenshot({ path: fileURLToPath(new URL(`author-pending-${page.viewportSize().width}-${theme}.png`, artifacts)) });
    await guide.getByRole('link', { name: '设置' }).click();
    await page.waitForURL('**/#/settings?group=storage&item=legacy');
    const legacy = page.locator('#pc-setting-legacy');
    await legacy.getByRole('heading', { name: '旧库扫描' }).waitFor();
    await legacy.getByText(/扫描中/).waitFor();
    assert.equal(await legacy.getByRole('button', { name: '开始只读扫描' }).isDisabled(), true);
  }
  if (process.argv.includes('--author-home')) {
    needsSetup = false;
    for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
      for (const theme of ['dark', 'light']) {
        const page = await setupPage(viewport);
        await page.goto(url);
        await page.getByLabel('管理员密钥', { exact: true }).fill(credential);
        await page.getByRole('button', { name: '登录', exact: true }).click();
        await page.getByRole('navigation', { name: '主导航' }).waitFor();
        await checkAuthorHome(page, theme);
        violations.push(...await page.evaluate(() => window.cspViolations));
        await page.close();
      }
    }
    assert.deepEqual(violations, []);
    assert.deepEqual(pageErrors, []);
    assert.equal(calls.some(call => call.path === '/api/legacy/scan'), false);
    console.log('Chromium author home: 1440×900 and 390×844 in both themes, same-origin avatar, index states and storage link passed.');
  } else await checkShell(setupPage, checkAuthorHome);
} finally {
  await browser?.close();
  await new Promise(resolve => server.close(resolve));
}

async function checkShell(setupPage, checkAuthorHome) {
  const desktop = await setupPage({ width: 1440, height: 900 });
  await desktop.goto(url);
  await desktop.getByRole('heading', { name: '初始化管理员' }).waitFor();
  assert.equal(await desktop.getByLabel('初始化引导码').count(), 0);
  assert.equal(await desktop.locator('input[type="password"]').count(), 2);
  await desktop.getByText(/6–20 位/).waitFor();
  await desktop.getByLabel('管理员密钥', { exact: true }).fill('Abcde1');
  await desktop.getByLabel('再输入一次密钥').fill('Abcde1');
  await desktop.getByRole('button', { name: '初始化并登录' }).click();
  await desktop.getByRole('alert').filter({ hasText: '特殊符号' }).waitFor();
  assert.equal(calls.some(call => call.path === '/api/auth/setup'), false);
  await desktop.getByLabel('管理员密钥', { exact: true }).fill(credential);
  await desktop.getByLabel('再输入一次密钥').fill(credential);
  await desktop.getByRole('button', { name: '初始化并登录' }).click();
  const desktopNav = desktop.getByRole('navigation', { name: '主导航' });
  await desktopNav.getByRole('link', { name: '视频库' }).waitFor();
  assert.deepEqual(await desktopNav.getByRole('link').allTextContents(), ['刷视频', '视频库', '历史', '收藏', '订阅']);
  assert.equal(await desktop.locator('.sidebar').evaluate(el => el.getBoundingClientRect().width), 208);
  await desktop.screenshot({ path: fileURLToPath(new URL('desktop-1440x900.png', artifacts)) });

  await desktop.locator('.b-clean').waitFor();
  await desktop.keyboard.press('h');
  assert.equal(await desktop.locator('.b-stage-rail').isVisible(), false);
  await desktop.getByRole('button', { name: '恢复', exact: true }).click();
  assert.equal(await desktop.locator('.b-stage-rail').isVisible(), true);
  await desktop.getByRole('link', { name: '下载', exact: true }).click();
  await desktop.getByRole('heading', { name: '队列概况' }).waitFor();
  assert.equal(await desktop.locator('.cr5-submit').count(), 1);

  const search = desktop.getByRole('button', { name: '搜索 Ctrl K', exact: true });
  await search.focus();
  await desktop.keyboard.press('Control+k');
  const box = desktop.getByRole('combobox', { name: '搜索视频、博主、设置', exact: true });
  await box.waitFor();
  assert.equal(await box.evaluate(el => document.activeElement === el), true);
  await box.fill('猫咪');
  await desktop.getByRole('option', { name: /猫咪环游/ }).waitFor();
  await desktop.getByRole('group', { name: '博主', exact: true }).getByRole('option', { name: /^喵星编辑部/ }).waitFor();
  await desktop.screenshot({ path: fileURLToPath(new URL('desktop-command-1440x900.png', artifacts)) });
  await desktop.keyboard.press('Escape');
  await box.waitFor({ state: 'hidden' });
  assert.equal(await search.evaluate(el => document.activeElement === el), true);
  await desktop.keyboard.press('Control+k');
  await box.fill('下载队列');
  await desktop.getByRole('option', { name: '下载队列', exact: true }).waitFor();
  await desktop.keyboard.press('Enter');
  await desktop.waitForURL('**/#/workbench?tab=downloads');
  violations.push(...await desktop.evaluate(() => window.cspViolations));
  await desktop.reload();
  await desktop.getByRole('main', { name: '任务' }).waitFor();
  assert.equal(await desktop.locator('[style], style, [onclick]').count(), 0);
  violations.push(...await desktop.evaluate(() => window.cspViolations));

  const mobile = await setupPage({ width: 390, height: 844 });
  limited = true;
  await mobile.goto(url + '#authors');
  await mobile.getByLabel('管理员密钥', { exact: true }).fill(credential);
  await mobile.getByRole('button', { name: '登录', exact: true }).click();
  await mobile.getByRole('button', { name: /秒后可再试/ }).waitFor();
  assert.equal(await mobile.getByRole('button', { name: /秒后可再试/ }).isDisabled(), true);
  limited = false;
  await mobile.getByRole('button', { name: '登录', exact: true }).click();
  const mobileNav = mobile.getByRole('navigation', { name: '主导航' });
  await mobileNav.getByRole('link', { name: '订阅' }).waitFor();
  assert.equal(await mobileNav.getByRole('link', { name: '订阅' }).getAttribute('aria-current'), 'page');
  const structure = await mobile.evaluate(() => ({
    rootWidth: document.documentElement.scrollWidth,
    viewport: innerWidth,
    bottom: document.querySelector('.sidebar').getBoundingClientRect().bottom,
    height: innerHeight,
    allTargets: [...document.querySelectorAll('.nav-list .nav-btn, .bar .iconbtn')].filter(el => el.getClientRects().length > 0).every(el => {
      const r = el.getBoundingClientRect();
      return r.width >= 44 && r.height >= 44;
    }),
  }));
  assert.equal(structure.rootWidth, structure.viewport);
  assert.equal(structure.bottom, structure.height);
  assert.equal(structure.allTargets, true);
  await mobile.screenshot({ path: fileURLToPath(new URL('mobile-390x844.png', artifacts)) });
  // Subscriptions keeps only its two tabs and filter/refresh; quick tools are on the library bar.
  await mobileNav.getByRole('link', { name: '库' }).click();
  await mobile.getByRole('button', { name: '筛选', exact: true }).click();
  await mobile.getByLabel('媒体类型', { exact: true }).selectOption('images');
  await mobile.waitForURL('**/#/library?media_type=images');
  if (!await mobile.getByRole('button', { name: '重置筛选' }).isVisible()) {
    await mobile.getByRole('button', { name: '已筛选' }).click();
  }
  await mobile.getByRole('button', { name: '重置筛选' }).click();
  await mobile.waitForURL('**/#/library');
  if (await mobile.getByRole('button', { name: '完成', exact: true }).isVisible()) {
    await mobile.getByRole('button', { name: '完成', exact: true }).click();
  }
  await mobile.getByRole('button', { name: '任务', exact: true }).click();
  await mobile.getByRole('dialog', { name: '最近任务' }).waitFor();
  await mobile.screenshot({ path: fileURLToPath(new URL('mobile-tasks-390x844.png', artifacts)) });
  await mobile.goBack();
  await mobile.getByRole('dialog', { name: '最近任务' }).waitFor({ state: 'hidden' });
  assert.equal(await mobileNav.getByRole('link', { name: '库' }).getAttribute('aria-current'), 'page');
  await mobile.getByRole('button', { name: '全局搜索' }).click();
  const mobileBox = mobile.getByRole('combobox', { name: '搜索视频、博主、设置', exact: true });
  await mobileBox.fill('猫咪');
  await mobile.getByRole('option', { name: /猫咪环游/ }).click();
  await mobile.waitForURL('**/#/work/' + work);
  await mobile.getByRole('button', { name: '返回', exact: true }).click();
  await mobile.waitForURL('**/#/library');
  // Chromium can attach an empty style attribute to native form controls after focus.
  assert.deepEqual(await mobile.locator('[style]:not([style=""]), style, [onclick]').evaluateAll(nodes =>
    nodes.map(el => [el.tagName, el.className, el.getAttribute('style')])), []);
  await checkAuthorHome(desktop, 'dark');
  await checkAuthorHome(mobile, 'light');
  violations.push(...await desktop.evaluate(() => window.cspViolations));
  violations.push(...await mobile.evaluate(() => window.cspViolations));
  assert.deepEqual(violations, []);
  assert.deepEqual(pageErrors, []);
  assert.equal(calls.some(({ search }) => new URLSearchParams(search).has('token')), false);
  console.log('Chromium strict CSP 1440×900 and 390×844: setup, Retry-After, auth reload, hash aliases, command search, focus, drawers/back, touch targets and author home all passed.');
}

