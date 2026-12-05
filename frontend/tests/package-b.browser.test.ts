
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { existsSync } from 'node:fs';
import { join } from 'node:path';
import type { AddressInfo } from 'node:net';
import { chromium } from 'playwright-core';
import type { Page } from 'playwright-core';
import { build } from 'vite';

const csp = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; media-src 'self' blob:; connect-src 'self'; base-uri 'none'; form-action 'self'; object-src 'none'; frame-ancestors 'none'";
const works = Array.from({ length: 72 }, (_, i) => ({
  id: String(7491234567890123400n + BigInt(i)), author_name: '本地博主',
  title: '本地作品 ' + (i + 1), author_key: 'sec_uid:example-test', type: '视频', favorite: true,
}));
const expired = works[29].id;
const album = works[4].id;
const capture = async (page: Page, name: string) => {
  const directory = process.env.PACKAGE_B_SCREENSHOTS;
  if (directory) await page.screenshot({ path: join(directory, name + '.png') });
};
const incompatible = works[30].id;
const saved = 'legacy-012345678901234567890123';
const authorAvatarPath = '/api/library/authors/sec_uid%3Aexample-test/avatar';
const event = (i: number, title: string) => ({
  work_id: works[i].id, event_id: '12345678-1234-4234-a234-' + (i + 1).toString().padStart(12, '0'),
  url: 'https://www.douyin.com/video/' + works[i].id, title, author_name: '抖音博主',
  viewed_at: new Date(Date.UTC(2024, 10, 6, 10, 0, 9 - i)).toISOString(),
});
const historyItems = [event(0, '历史已存'), event(1, '历史未存'), event(2, '历史待核验'), event(3, '同一存档的另一次浏览')];

test('package B through App on Chromium under production CSP', { timeout: 60_000 }, async () => {
  const bundle = await build({
    configFile: false, logLevel: 'error',
    plugins: [{
      name: 'package-b-fixture',
      resolveId(id) { if (id === 'virtual:package-b') return '\0' + id; },
      load(id) {
        if (id !== '\0virtual:package-b') return;
        return [
          "import { createRoot } from 'react-dom/client';",
          "import { createElement } from 'react';",
          "import { App } from '/src/App.tsx';",
          "import { createSession } from '/src/core/session/session.ts';",
          "import { createRouter } from '/src/core/state/router.ts';",
          "import { packageBSlots } from '/src/features/packageB.ts';",
          "import '/src/styles/index.css';",
          "const Comments = () => createElement('p', null, '包 C 评论抽屉测试桩');",
          "createRoot(document.getElementById('root')).render(createElement(App, { controller: createSession(), router: createRouter(window), registry: { ...packageBSlots, comments: Comments } }));",
        ].join('\n');
      },
    }],
    build: { write: false, assetsInlineLimit: 0, rollupOptions: { input: 'virtual:package-b' } },
  });
  assert.ok('output' in bundle);
  const script = bundle.output.find(asset => asset.type === 'chunk');
  const css = bundle.output.find(asset => asset.type === 'asset' && asset.fileName.endsWith('.css'));
  assert.ok(script && css);
  let media = Buffer.alloc(0);
  let compatible = 0;
  let signs = 0;
  let tasks = 0;
  let failedTag = false;
  let avatarRequests = 0;
  const observation: URL[] = [];
  const image = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aC4kAAAAASUVORK5CYII=', 'base64');
  const sign = (work: string, exp: number, compat = false) => ({
    url: '/api/media/' + work + '/0?exp=' + exp + '&sig=' + 'A'.repeat(43) + (compat ? '&compatible=true' : ''),
    expires_at: exp,
  });
  const now = () => Math.floor(Date.now() / 1000);
  const server = createServer(async (req, res) => {
    const url = new URL(req.url ?? '/', 'http://fixture');
    const path = url.pathname;
    observation.push(url);
    res.setHeader('Content-Security-Policy', csp);
    const json = (value: unknown, status = 200) => {
      res.writeHead(status, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(value));
    };
    const body = async () => {
      const chunks: Buffer[] = [];
      for await (const chunk of req) chunks.push(chunk);
      return JSON.parse(Buffer.concat(chunks).toString());
    };
    if (path === '/') return res.writeHead(200, { 'Content-Type': 'text/html' }).end(
      '<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"><link rel="stylesheet" href="/fixture.css"></head><body><div id="root"></div><script src="/fixture.js" type="module"></script></body></html>',
    );
    if (path === '/fixture.js') return res.writeHead(200, { 'Content-Type': 'text/javascript' }).end(script.code);
    if (path === '/fixture.css') return res.writeHead(200, { 'Content-Type': 'text/css' }).end(css.source);
    if (path === '/api/auth') return json({ setup_required: false });
    if (path === '/api/auth/session') return json({
      version: 'fixture', capabilities: { library_v2: true, work_detail: true, work_availability: true, history_thumbnails: false },
    });
    if (path === '/api/library/v2') {
      const cursor = url.searchParams.get('cursor');
      const id = url.searchParams.get('work_id');
      const query = url.searchParams.get('q');
      const offset = cursor ? Number(cursor) : 0;
      const limit = Number(url.searchParams.get('limit') || 36);
      const matches = works.filter(work => (!id || work.id === id) && (!query || work.title.includes(query)));
      const next = offset + limit < matches.length ? String(offset + limit) : null;
      return json({ items: matches.slice(offset, offset + limit).map((item, i) => ({
        ...item, cover: i % 3 ? sign(item.id, now() + 600).url.replace('/0?', '/1?') : null,
        duration_s: 32 + (offset + i) * 7,
      })), next_cursor: next, page_state: next ? 'more' : 'end' });
    }
    if (path === '/api/library/authors') return json({
      items: [{ author_key: 'sec_uid:example-test', name: '本地博主', local_work_count: works.length }], next_cursor: null, page_state: 'end',
    });
    if (path === authorAvatarPath) {
      return res.writeHead(200, { 'Content-Type': 'image/png' }).end(++avatarRequests === 1 ? 'broken PNG' : image);
    }
    if (path.startsWith('/api/library/authors/')) return json({
      author_key: 'sec_uid:example-test', name: '本地博主', registered: false, local_work_count: works.length, avatar_url: authorAvatarPath,
    });
    if (path === '/api/works/availability') {
      const payload = await body();
      assert.equal(new Set(payload.ids).size, payload.ids.length);
      return json({ items: [
        { id: works[0].id, status: 'saved', work_id: saved }, { id: works[1].id, status: 'not_downloaded' },
        { id: works[2].id, status: 'needs_verification', reason: 'legacy_index_pending' },
        { id: works[3].id, status: 'saved', work_id: saved },
      ] });
    }
    if (/^\/api\/works\/[^/]+\/tags$/.test(path)) {
      if (req.method === 'PUT') { failedTag = true; return json({ detail: '标签暂时无法保存' }, 503); }
      return json({ tags: ['原标签'] });
    }
    if (path === '/api/favorites/tags') return json({ tags: [{ tag: '原标签', count: 1 }] });
    if (path.startsWith('/api/works/')) {
      const id = path.split('/').at(-1)!;
      const work = works.find(work => work.id === id);
      return json({ id, description: work?.title ?? '本地存档', author: '本地博主', favorite: true, author_key: 'sec_uid:example-test', type: '视频',
        files: [{ name: 'video.webm', playback_url: '/api/media/' + id + '/0/playback', ...sign(id, id === expired ? now() - 3 : now() + 600) },
          ...(id === album ? [{ name: 'image.png', playback_url: '/api/media/' + id + '/1/playback', url: sign(id, now() + 600).url.replace('/0?', '/1?'), expires_at: now() + 600 }] : [])],
      });
    }
    if (path === '/api/media/sign') {
      const payload = await body();
      if (payload.work_id === expired) signs++;
      return json(sign(payload.work_id, now() + 1000, payload.kind === 'work-compatible'));
    }
    if (path.endsWith('/playback')) {
      compatible++;
      return json({ status: 'ready', mode: 'compatible', ...sign(path.split('/')[3], now() + 600, true) });
    }
    if (path.startsWith('/api/media/')) {
      if (path.endsWith('/1')) return res.writeHead(200, { 'Content-Type': 'image/png' }).end(image);
      if (path.includes(incompatible) && !url.searchParams.has('compatible')) return res.writeHead(200, { 'Content-Type': 'video/webm' }).end('invalid');
      return res.writeHead(200, { 'Content-Type': 'video/webm', 'Content-Length': media.length }).end(media);
    }
    if (path === '/api/browse-history') return json({ items: historyItems, total: historyItems.length, next_cursor: null });
    if (path.endsWith('/thumbnail')) {
      assert.equal(req.headers.authorization, 'Bearer fixture-key');
      return res.writeHead(200, { 'Content-Type': 'image/png' }).end(image);
    }
    if (path === '/api/tasks' && req.method === 'POST') {
      const payload = await body();
      assert.deepEqual(payload, { kind: 'detail', link: historyItems[1].url });
      tasks++;
      return json({ id: '0123456789abcdef' });
    }
    return json({ detail: 'Not found' }, 404);
  });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  const base = 'http://127.0.0.1:' + (server.address() as AddressInfo).port + '/';
  const edge = 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe';
  const browser = await chromium.launch({
    ...(process.env.CLOUDRIFT_CHROMIUM ? { executablePath: process.env.CLOUDRIFT_CHROMIUM } : existsSync(edge) ? { executablePath: edge } : { channel: 'chrome' }),
    args: ['--autoplay-policy=no-user-gesture-required'],
  }).catch(error => { server.close(); throw error; });
  try {
    const desktop = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    desktop.setDefaultTimeout(8000);
    const errors: string[] = [];
    desktop.on('pageerror', error => errors.push(error.message));
    const init = () => {
      try {
        sessionStorage.setItem('cloudrift.ui.admin.v1', JSON.stringify({ key: 'fixture-key', scope: 'e'.repeat(32) }));
        localStorage.setItem('cloudrift.v2.device-preferences', JSON.stringify({
          auto_next: false, fullscreen: 'system', default_muted: false, volume: 60, speed: '1.25',
        }));
      } catch { /* initial blank frame */ }
      document.addEventListener('securitypolicyviolation', event => {
        (window as any).violations = [...((window as any).violations ?? []), event.violatedDirective];
      });
    };
    await desktop.addInitScript(init);
    const bytes = await desktop.evaluate(async () => {
      const canvas = document.createElement('canvas');
      canvas.width = 192; canvas.height = 341;
      const drawing = canvas.getContext('2d')!;
      const stream = canvas.captureStream(24);
      const recorder = new MediaRecorder(stream, { mimeType: 'video/webm;codecs=vp8' });
      const chunks: Blob[] = [];
      recorder.ondataavailable = event => chunks.push(event.data);
      const stop = new Promise<void>(resolve => { recorder.onstop = () => resolve(); });
      recorder.start();
      for (let i = 0; i < 20; i++) {
        drawing.fillStyle = '#252c35'; drawing.fillRect(0, 0, 192, 341);
        drawing.fillStyle = '#ef9e52'; drawing.fillRect(10 + i * 4, 110, 62, 62);
        await new Promise(resolve => setTimeout(resolve, 65));
      }
      recorder.stop(); await stop;
      stream.getTracks().forEach(track => track.stop());
      return Array.from(new Uint8Array(await new Blob(chunks).arrayBuffer()));
    });
    media = Buffer.from(bytes);
    assert.ok(media.length > 100);

    await desktop.goto(base + '#/library?media_type=video');
    const original = desktop.locator('[data-work-id="' + expired + '"]');
    await original.waitFor();
    await capture(desktop, 'desktop-library');
    await original.scrollIntoViewIfNeeded();
    const source = desktop.locator('.view-scroll[data-page=library]');
    const savedScroll = await source.evaluate(node => node.scrollTop);
    assert.ok(savedScroll > 0);
    await original.getByRole('button', { name: '本地作品 30' }).click();
    const stage = desktop.locator('.b-stage');
    await stage.locator('video').waitFor();
    await desktop.waitForFunction(() => document.querySelector('video')!.readyState >= 2);
    assert.equal(signs, 1);
    assert.equal(await stage.locator('video').evaluate((video: HTMLVideoElement) => video.muted), false);
    assert.equal(await stage.locator('video').evaluate((video: HTMLVideoElement) => video.volume), 0.6);
    assert.equal(await stage.locator('video').evaluate((video: HTMLVideoElement) => video.playbackRate), 1.25);
    await desktop.waitForFunction(() => (document.querySelector('video')?.currentTime ?? 0) >= 0.2);
    await stage.getByRole('button', { name: '暂停', exact: true }).click();
    const held = await stage.locator('video').evaluate((video: HTMLVideoElement) => video.currentTime);
    assert.ok(held >= 0.2);
    await stage.getByRole('button', { name: '全屏', exact: true }).click();
    await desktop.waitForFunction(() => document.fullscreenElement?.matches('.b-stage'));
    const sameStage = await stage.elementHandle();
    const firstVideo = await stage.locator('video').elementHandle();
    await desktop.keyboard.press('Control+k');
    const fullSearch = desktop.getByRole('dialog').getByRole('combobox');
    await fullSearch.waitFor();
    assert.equal(await fullSearch.evaluate(node => document.activeElement === node), true);
    assert.equal(await sameStage!.evaluate(node => node === document.fullscreenElement), true);
    await desktop.keyboard.press('Control+k');
    await fullSearch.waitFor({ state: 'hidden' });
    await stage.getByRole('button', { name: '展开评论' }).click();
    await desktop.getByText('包 C 评论抽屉测试桩').waitFor();
    assert.equal(await firstVideo!.evaluate((video: HTMLVideoElement, time) => video.paused && Math.abs(video.currentTime - time) < 0.1, held), true);
    assert.equal(await firstVideo!.evaluate(node => node === document.querySelector('.b-stage video')), true);
    await desktop.getByRole('dialog').getByRole('button', { name: '关闭' }).click();
    await desktop.getByRole('dialog').waitFor({ state: 'hidden' });
    await desktop.keyboard.press('ArrowDown');
    await stage.getByText('本地作品 31').waitFor();
    await desktop.waitForFunction(() => document.querySelector<HTMLVideoElement>('.b-stage video')?.src.includes('compatible=true'));
    assert.equal(compatible, 1);
    assert.equal(await sameStage!.evaluate(node => node === document.fullscreenElement), true);
    const fullWork = desktop.url();
    await desktop.keyboard.press('Escape');
    await desktop.waitForFunction(() => document.fullscreenElement === null);
    assert.equal(desktop.url(), fullWork);
    await desktop.waitForFunction(() => document.querySelector('.b-stage')?.getAttribute('data-presentation') === 'normal');
    await stage.getByText('本地作品 31').waitFor();
    await stage.getByRole('button', { name: '全屏', exact: true }).click();
    await desktop.waitForFunction(() => document.fullscreenElement?.matches('.b-stage'));
    await stage.getByRole('button', { name: '退出全屏', exact: true }).click();
    await desktop.waitForFunction(() => document.fullscreenElement === null);
    assert.equal(desktop.url(), fullWork);
    await desktop.getByRole('button', { name: '返回', exact: true }).click();
    await original.waitFor();
    assert.equal(await original.evaluate(node => node.contains(document.activeElement)), true);
    assert.ok(Math.abs(await source.evaluate(node => node.scrollTop) - savedScroll) < 3);
    assert.ok(observation.some(url => url.pathname === '/api/library/v2' && url.searchParams.get('media_type') === 'video'));
    await source.evaluate(el => { el.scrollTop = el.scrollHeight; });
    await desktop.getByText('已到底', { exact: true }).waitFor({ state: 'attached' });
    await source.evaluate(el => { el.scrollTop = el.scrollHeight; });
    await desktop.waitForFunction(() => Array.from(document.querySelectorAll('.b-tile')).some(tile => tile.textContent?.includes('本地作品 72')));
    assert.ok(await desktop.locator('.b-tile').count() < 72);
    assert.ok(observation.some(url => url.pathname === '/api/library/v2' && url.searchParams.get('cursor') === '36' && url.searchParams.get('media_type') === 'video'));
    await desktop.keyboard.press('Control+k');
    await desktop.getByRole('dialog').getByRole('combobox').fill('本地作品 31');
    await desktop.getByRole('option', { name: /本地作品 31/ }).waitFor();
    await desktop.keyboard.press('Escape');

    await desktop.goto(base + '#/history');
    await desktop.getByText('待核验 · 旧库索引准备中').waitFor();
    await capture(desktop, 'desktop-history');
    await desktop.waitForFunction(() => Array.from(document.images).some(img => img.src.startsWith('blob:')));
    await desktop.getByRole('button', { name: '下载到库' }).click();
    await desktop.getByRole('button', { name: '已入队 · 查看' }).waitFor();
    assert.equal(tasks, 1);
    const repeat = desktop.getByRole('article').filter({ hasText: '同一存档的另一次浏览' });
    await repeat.getByRole('button', { name: '在本站播放' }).click();
    await desktop.waitForURL('**/#/work/' + saved);
    await desktop.getByRole('button', { name: '返回', exact: true }).click();
    assert.equal(await repeat.evaluate(node => node.contains(document.activeElement)), true);

    await desktop.goto(base + '#/favorites');
    await desktop.getByRole('button', { name: '管理作品收藏与标签' }).first().waitFor();
    await capture(desktop, 'desktop-favorites');
    await desktop.getByRole('button', { name: '管理作品收藏与标签' }).first().click();
    const dialog = desktop.getByRole('dialog');
    await dialog.getByRole('button', { name: '移除标签 原标签' }).click();
    await dialog.getByText('标签暂时无法保存').waitFor();
    await dialog.getByRole('button', { name: '移除标签 原标签' }).waitFor();
    assert.equal(failedTag, true);
    await dialog.getByRole('button', { name: '关闭' }).click();
    await desktop.evaluate(() => document.addEventListener('error', event => {
      if (event.target instanceof HTMLImageElement && event.target.closest('.b-author-profile')) {
        console.info('author avatar decode failed');
      }
    }, true));
    await Promise.all([
      desktop.waitForEvent('console', { predicate: message => message.text() === 'author avatar decode failed' }),
      desktop.goto(base + '#/author/sec_uid%3Aexample-test'),
    ]);
    const authorAvatar = desktop.locator('.b-author-profile .b-avatar');
    await authorAvatar.getByText('本', { exact: true }).waitFor();
    assert.equal(await authorAvatar.locator('img').count(), 0);
    await desktop.getByText('72 部本地作品', { exact: false }).waitFor();
    await desktop.getByRole('button', { name: '从头连播' }).waitFor();
    await capture(desktop, 'desktop-author');
    await desktop.getByRole('button', { name: '从头连播' }).click();
    await desktop.waitForFunction(() => document.fullscreenElement?.matches('.b-stage'));
    await desktop.keyboard.press('Escape');
    await desktop.waitForFunction(() => document.fullscreenElement === null);
    await desktop.waitForURL('**/#/work/' + works[0].id);
    assert.equal(avatarRequests, 1);
    await desktop.getByRole('button', { name: '返回', exact: true }).click();
    await desktop.waitForFunction(() => {
      const avatar = document.querySelector<HTMLImageElement>('.view-scroll[data-page=author]:not([hidden]) .b-author-profile .b-avatar img');
      return avatar?.complete && avatar.naturalWidth > 0;
    });
    assert.equal(avatarRequests, 2);
    await desktop.goto(base + '#/work/' + album);
    await desktop.getByText('1 / 2 · 实况').waitFor();
    await desktop.keyboard.press('ArrowRight');
    await desktop.getByText('2 / 2', { exact: true }).waitFor();
    await desktop.locator('.b-stage-image').waitFor();
    await desktop.goto(base);
    assert.equal(await desktop.getByRole('link', { name: '刷视频', exact: true }).getAttribute('aria-current'), 'page');
    await desktop.locator('.b-stage video').waitFor();
    assert.equal(await desktop.locator('.b-stage video').evaluate(node => getComputedStyle(node).objectFit), 'contain');
    await capture(desktop, 'desktop-feed');

    const mobileNative = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
    mobileNative.setDefaultTimeout(8000);
    await mobileNative.addInitScript(init);
    await mobileNative.goto(base + '#/feed');
    const mobileTitle = mobileNative.locator('.b-stage-caption p');
    const title = await mobileTitle.textContent();
    await mobileNative.getByRole('button', { name: '更多作品操作' }).click();
    await mobileNative.getByRole('button', { name: '全屏', exact: true }).click();
    await mobileNative.waitForFunction(() => document.fullscreenElement?.matches('.b-stage'));
    await mobileNative.keyboard.press('Control+k');
    await mobileNative.getByRole('dialog').getByRole('combobox').waitFor();
    await mobileNative.keyboard.press('Control+k');
    await mobileNative.getByRole('dialog').waitFor({ state: 'hidden' });
    await mobileNative.keyboard.press('Escape');
    await mobileNative.waitForFunction(() => document.fullscreenElement === null);
    assert.equal(await mobileTitle.textContent(), title);
    await mobileNative.close();

    const mobile = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
    mobile.setDefaultTimeout(8000);
    mobile.on('pageerror', error => errors.push(error.message));
    await mobile.addInitScript(init);
    await mobile.addInitScript(() => Object.defineProperty(document, 'fullscreenEnabled', { value: false }));
    await mobile.goto(base + '#/feed');
    await mobile.locator('.b-stage video').waitFor();
    await mobile.waitForFunction(() => document.querySelector<HTMLVideoElement>('.b-stage video')?.videoHeight === 341);
    assert.equal(await mobile.locator('.b-stage video').evaluate(node => getComputedStyle(node).objectFit), 'contain');
    assert.equal(await mobile.locator('.b-stage').evaluate(stage => {
      const rect = (selector: string) => stage.querySelector(selector)!.getBoundingClientRect();
      const video = rect('video'), bounds = stage.getBoundingClientRect();
      const corner = getComputedStyle(stage.querySelector('.b-stage-round')!).borderRadius;
      return video.width === bounds.width && video.height === bounds.height &&
        rect('.b-stage-caption').bottom <= rect('.b-scrub').top && corner === '50%';
    }), true);
    await capture(mobile, 'mobile-feed');
    await mobile.getByRole('button', { name: '更多作品操作' }).click();
    await mobile.getByRole('button', { name: '站内沉浸', exact: true }).click();
    await mobile.getByText('站内沉浸 · 浏览器未进入全屏').waitFor();
    assert.equal(await mobile.evaluate(() => document.fullscreenElement), null);
    const touch = await mobile.context().newCDPSession(mobile);
    await touch.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x: 175, y: 622 }] });
    for (let i = 1; i <= 13; i++) await touch.send('Input.dispatchTouchEvent', {
      type: 'touchMove', touchPoints: [{ x: 175, y: 622 - i * 42 }],
    });
    await touch.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await mobile.locator('.b-stage').getByText('本地作品 2', { exact: true }).waitFor();
    await touch.detach();
    await mobile.keyboard.press('Escape');
    await mobile.waitForFunction(() => document.querySelector('.b-stage')?.getAttribute('data-presentation') === 'normal');
    await mobile.goto(base + '#/author/sec_uid%3Aexample-test');
    await mobile.getByRole('button', { name: '从头连播' }).click();
    await mobile.getByRole('button', { name: '退出沉浸' }).waitFor();
    assert.equal(await mobile.evaluate(() => document.fullscreenElement), null);
    await mobile.getByRole('button', { name: '退出沉浸' }).click();
    await mobile.waitForURL('**/#/work/' + works[0].id);
    await mobile.goto(base + '#/library');
    await mobile.locator('.b-tile').first().waitFor();
    await capture(mobile, 'mobile-library');
    await mobile.goto(base + '#/history');
    await mobile.getByText('待核验 · 旧库索引准备中').waitFor();
    await capture(mobile, 'mobile-history');
    await mobile.goto(base + '#/favorites');
    await mobile.locator('.b-tile').first().waitFor();
    await capture(mobile, 'mobile-favorites');
    await mobile.goto(base + '#/author/sec_uid%3Aexample-test');
    await mobile.getByText('72 部本地作品', { exact: false }).waitFor();
    await capture(mobile, 'mobile-author');
    await mobile.locator('.b-tile').first().waitFor();
    assert.equal(await mobile.locator('.b-gallery-grid').evaluate(el => getComputedStyle(el).gridTemplateColumns.split(' ').length), 2);
    assert.equal(await mobile.evaluate(() => document.querySelector('.view-scroll')!.scrollWidth <= document.querySelector('.view-scroll')!.clientWidth), true);
    assert.deepEqual(errors, []);
    assert.deepEqual(await desktop.evaluate(() => (window as any).violations ?? []), []);
    assert.deepEqual(await mobile.evaluate(() => (window as any).violations ?? []), []);
    assert.equal(observation.some(url => url.searchParams.has('token')), false);
  } finally {
    await browser.close();
    await new Promise<void>(resolve => server.close(() => resolve()));
  }
});
