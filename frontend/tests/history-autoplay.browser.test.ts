import assert from 'node:assert/strict';
import { existsSync } from 'node:fs';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { chromium } from 'playwright-core';
import { createServer } from 'vite';

test('history autoplay advances from the selected occurrence, not the first matching work', { timeout: 30_000 }, async t => {
  const cacheDir = await mkdtemp(join(tmpdir(), 'cloudrift-history-test-'));
  const server = await createServer({ cacheDir, logLevel: 'error', server: { host: '127.0.0.1', port: 0, hmr: false, watch: null } });
  t.after(async () => {
    await server.close();
    await rm(cacheDir, { recursive: true, force: true });
  });
  await server.listen(0);
  const address = server.httpServer?.address();
  assert.ok(address && typeof address !== 'string');

  const origin = 'http://127.0.0.1:' + address.port;
  const edge = 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe';
  const executablePath = process.env.CLOUDRIFT_CHROMIUM ?? (existsSync(edge) ? edge : undefined);
  const browser = await chromium.launch(executablePath ? { executablePath } : { channel: 'chrome' });
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(4000);
  await page.addInitScript(() => {
    sessionStorage.setItem('cloudrift.ui.admin.v1', JSON.stringify({ key: 'fixture-key', scope: 'e'.repeat(32) }));
    localStorage.setItem('cloudrift.v2.device-preferences', JSON.stringify({ auto_next: true }));
  });

  const [a, b, c] = ['7491234567890123400', '7491234567890123401', '7491234567890123402'];
  const expire = Math.floor(Date.now() / 1000) + 600;
  let order = [a, b, a, c];
  await page.route(origin + '/api/**', async route => {
    const { pathname } = new URL(route.request().url());
    const json = (value: unknown) => route.fulfill({ json: value });
    if (pathname === '/api/auth') return json({ setup_required: false });
    if (pathname === '/api/auth/session') return json({ version: 'fixture', capabilities: { work_availability: true } });
    if (pathname === '/api/browse-history') return json({ total: order.length, next_cursor: null, items: order.map((id, index) => ({
      event_id: '12345678-1234-4234-a234-' + String(index + 1).padStart(12, '0'),
      work_id: id, title: '历史记录 ' + (index + 1), author_name: '测试博主',
      url: 'https://www.douyin.com/video/' + id, viewed_at: new Date(Date.UTC(2026, 0, 1, 0, 0, 9 - index)).toISOString(),
    })) });
    if (pathname === '/api/works/availability') return json({
      items: [a, b, c].map(id => ({ id, status: 'saved', work_id: id })),
    });
    const id = [a, b, c].find(workId => pathname === '/api/works/' + workId);
    if (id) {
      const media = '/api/media/' + id + '/0';
      return json({ id, type: '视频', description: id, favorite: false, files: [{
        name: 'clip.webm', playback_url: media + '/playback',
        url: media + '?exp=' + expire + '&sig=' + 'A'.repeat(43), expires_at: expire,
      }] });
    }
    return route.fulfill({ status: 404, json: { detail: 'not in fixture' } });
  });

  const historyUrl = origin + '/ui/#/history';
  const stage = page.getByRole('region', { name: '作品播放器' });
  const video = stage.locator('video');
  const hash = () => new URL(page.url()).hash;
  const openRow = async (row: number) => {
    await page.goto(historyUrl);
    const record = page.getByRole('article').filter({ hasText: '历史记录 ' + row });
    await record.getByRole('button', { name: '在本站播放' }).click();
    await video.waitFor();
  };
  const endAt = async (current: string, next: string) => {
    assert.equal(hash(), '#/work/' + current);
    await video.dispatchEvent('ended');
    await page.waitForFunction(id => location.hash !== '#/work/' + id, current, { timeout: 4000 });
    assert.equal(hash(), '#/work/' + next);
    await stage.getByText(next, { exact: true }).waitFor();
    await video.waitFor();
  };

  await openRow(3);
  await endAt(a, c);

  await openRow(1);
  await endAt(a, b);
  await endAt(b, a);
  await endAt(a, c);

  order = [a, a, b];
  await page.reload();
  await openRow(1);
  const firstVideo = await video.elementHandle();
  assert.ok(firstVideo);
  await video.dispatchEvent('ended');
  await page.waitForFunction(previous => !previous.isConnected, firstVideo, { timeout: 4000 });
  await video.waitFor();
  await endAt(a, b);
});
