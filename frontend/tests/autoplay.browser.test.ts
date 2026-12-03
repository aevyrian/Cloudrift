import assert from 'node:assert/strict';
import { existsSync } from 'node:fs';
import { test } from 'node:test';
import type { Page } from 'playwright-core';
import { chromium } from 'playwright-core';
import { build } from 'vite';

test('real video endings use only the current playback source', { timeout: 30_000 }, async t => {
  const bundle = await build({ logLevel: 'error', build: { write: false } });
  assert.ok('output' in bundle);
  const assets = new Map(bundle.output.map(asset => ['/ui/' + asset.fileName,
    asset.type === 'chunk' ? asset.code : Buffer.from(asset.source)]));
  const edge = 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe';
  const executablePath = process.env.CLOUDRIFT_CHROMIUM ?? (existsSync(edge) ? edge : undefined);
  const browser = await chromium.launch(executablePath ? { executablePath } : { channel: 'chrome' });
  t.after(() => browser.close());

  const recording = await browser.newPage();
  const bytes = await recording.evaluate(async () => {
    const canvas = document.createElement('canvas');
    const drawing = canvas.getContext('2d')!;
    const stream = canvas.captureStream(20);
    const recorder = new MediaRecorder(stream, { mimeType: 'video/webm;codecs=vp8' });
    const chunks: Blob[] = [];
    recorder.ondataavailable = event => chunks.push(event.data);
    const stopped = new Promise<void>(resolve => { recorder.onstop = () => resolve(); });
    recorder.start();
    for (let i = 0; i < 18; i++) {
      drawing.fillStyle = i % 2 ? '#111' : '#333';
      drawing.fillRect(0, 0, canvas.width, canvas.height);
      await new Promise(resolve => setTimeout(resolve, 60));
    }
    recorder.stop();
    await stopped;
    stream.getTracks().forEach(track => track.stop());
    return Array.from(new Uint8Array(await new Blob(chunks).arrayBuffer()));
  });
  await recording.close();
  const media = Buffer.from(bytes);
  assert.ok(media.length > 100);

  const origin = 'http://127.0.0.1:43129';
  const works = [
    { id: '7491234567890123400', title: '连播测试甲', author_name: '测试博主', type: '视频' },
    { id: '7491234567890123401', title: '连播测试乙', author_name: '测试博主', type: '视频' },
  ];
  const paths = (work: string) => '/api/media/' + work + '/0';
  const expiry = Math.floor(Date.now() / 1000) + 600;
  async function pageFor(hash: string, served = works) {
    const page = await browser.newPage();
    page.setDefaultTimeout(4000);
    page.setDefaultNavigationTimeout(4000);
    await page.addInitScript(() => {
      sessionStorage.setItem('cloudrift.ui.admin.v1', JSON.stringify({ key: 'fixture-key', scope: 'e'.repeat(32) }));
      localStorage.setItem('cloudrift.v2.device-preferences', JSON.stringify({ auto_next: true }));
    });
    await page.route(origin + '/**', async route => {
      const { pathname, searchParams } = new URL(route.request().url());
      const asset = assets.get(pathname === '/ui/' ? '/ui/index.html' : pathname);
      if (asset) return route.fulfill({
        body: asset,
        contentType: pathname.endsWith('.js') ? 'text/javascript' : pathname.endsWith('.css') ? 'text/css' : 'text/html',
      });
      const json = (value: unknown) => route.fulfill({ json: value });
      if (pathname === '/api/auth') return json({ setup_required: false });
      if (pathname === '/api/auth/session') return json({ version: 'fixture', capabilities: { library_v2: true, work_detail: true } });
      if (pathname === '/api/library/v2') return json({
        items: searchParams.has('q') ? works : served, next_cursor: null, page_state: 'end',
      });
      if (pathname === '/api/library/authors') return json({ items: [], next_cursor: null, page_state: 'end' });
      const work = works.find(item => pathname === '/api/works/' + item.id);
      if (work) return json({ ...work, description: work.title, author: work.author_name, favorite: false, files: [{
        name: 'clip.webm', playback_url: paths(work.id) + '/playback',
        url: paths(work.id) + '?exp=' + expiry + '&sig=' + 'A'.repeat(43), expires_at: expiry,
      }] });
      if (works.some(item => pathname === paths(item.id))) return route.fulfill({ body: media, contentType: 'video/webm' });
      return route.fulfill({ status: 404, json: { detail: 'not in fixture' } });
    });
    await page.goto(origin + '/ui/' + hash);
    return page;
  }

  function playing(page: Page, workId: string) {
    return page.waitForFunction(id => [...document.querySelectorAll('video')].some(video =>
      video.currentSrc.includes(id) && !video.paused && video.currentTime > 0.05), workId, { timeout: 4000 });
  }

  await t.test('feed continues to the next loaded video', async t => {
    const page = await pageFor('#/feed');
    t.after(() => page.close());
    await playing(page, works[0].id);
    await playing(page, works[1].id);
  });

  await t.test('global search continues through the displayed results', async t => {
    const page = await pageFor('#/feed', [works[1]]);
    t.after(() => page.close());
    await playing(page, works[1].id);
    await page.keyboard.press('Control+k');
    await page.getByRole('dialog').getByRole('combobox').fill('连播测试');
    await page.getByRole('option', { name: /连播测试乙/ }).waitFor();
    await page.getByRole('option', { name: /连播测试甲/ }).click();
    await page.waitForURL('**/#/work/' + works[0].id);
    await playing(page, works[0].id);
    await page.waitForURL('**/#/work/' + works[1].id);
    await playing(page, works[1].id);
  });

  await t.test('a direct link without a source stops at the real end', async t => {
    const page = await pageFor('#/work/' + works[0].id);
    t.after(() => page.close());
    await playing(page, works[0].id);
    await page.waitForFunction(() => document.querySelector('video')?.ended, undefined, { timeout: 4000 });
    assert.equal(new URL(page.url()).hash, '#/work/' + works[0].id);
  });
});
