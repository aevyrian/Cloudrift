// Run after npm run build. CR4_EVIDENCE points to a fresh evidence directory.
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { mkdir, readFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { extname, join } from 'node:path';
import { test } from 'node:test';
import { chromium } from 'playwright-core';

const dist = new URL('../dist/', import.meta.url);
const proof = process.env.CR4_EVIDENCE;
const types = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.css': 'text/css' };
const csp = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; media-src 'self' blob:; connect-src 'self'; base-uri 'none'; form-action 'self'; object-src 'none'; frame-ancestors 'none'";
const titles = [
  '山脊上的最后一道光', '港口蓝调时刻', '穿过秋天的河谷', '雨后的街角', '云层之外的雪线', '潮汐退去以后',
  '山间列车的午后', '在河流开始的地方', '夜幕下的旧车站', '雾里经过一片树林', '风吹开了海面', '远处的人家',
];
const names = ['山野笔记', '海岸观察', '慢行地图', '小城档案'];
const authors = names.map((name, i) => ({
  id: String(i + 1), name, author_key: 'sec_uid:fixture-artist-' + i, url: '',
  enabled: i !== 3, interval_minutes: 120, favorite: i === 0, starred: i === 1, last_checked: 1785528000,
}));
const exp = () => Math.floor(Date.now() / 1000) + 600;
const mediaPath = (id, expires = exp()) => '/api/media/' + id + '/0?exp=' + expires + '&sig=' + 'A'.repeat(43);
const works = titles.map((title, i) => {
  const id = String(7400000000000000000n + BigInt(i));
  const author = authors[i % authors.length];
  return { id, title, author_name: author.name, author_key: author.author_key, favorite: i < 4, duration_s: 38 + i * 13, image_count: i % 3 === 0 ? 3 : 0 };
});
const albums = works.map((row, i) => ({
  work_id: row.id, author_key: row.author_key, author_name: row.author_name, title: row.title, media_type: row.image_count ? 'images' : 'video',
  image_count: row.image_count, ingested_at: 1785528000 - i * 2400,
}));
const taskRows = [
  { id: '1000000000000001', status: 'downloading', display_bucket: 'active', display_label: '下载中', completed: 2, total: 5 },
  { id: '1000000000000002', status: 'failed', display_bucket: 'history', display_label: '失败', message: '示例文件暂不可用，可重试。', allowed_actions: ['retry'] },
].map((row, i) => ({
  kind: 'detail', row_version: 3, link: '作品链接（合成）', allowed_actions: [], preview: [{ desc: titles[i] }], ...row,
}));

// The only covers are illustrative fixtures. Their dimensions deliberately include both orientations.
function cover(i) {
  const palettes = [
    ['#e4ab76', '#edc991', '#af806d', '#77576a', '#383848', '#222832'],
    ['#536e8c', '#e0a983', '#5f718c', '#394f70', '#213d54', '#132c42'],
    ['#c2b38e', '#e9d59b', '#a78b74', '#81735d', '#634736', '#443730'],
    ['#7c867f', '#c7c2a4', '#81938b', '#546c68', '#374c4c', '#273c3f'],
    ['#6893a5', '#d3d9c9', '#92a8b1', '#65778f', '#435b72', '#31475d'],
    ['#a8bec1', '#f5e1c4', '#6f999c', '#4f8389', '#2b6469', '#28494e'],
  ];
  const [top, horizon, ...tones] = palettes[i % palettes.length];
  const width = i % 6 === 4 || i % 6 === 5 ? 448 : 320;
  const height = width === 448 ? 252 : 400;
  let seed = i + 2048;
  const rng = () => ((seed = (Math.imul(1664525, seed) + 1013904223) >>> 0) / 2 ** 32);
  const layers = tones.map((fill, level) => {
    const y = height * (.47 + level * .108);
    const steps = 22 - level * 3;
    const points = Array.from({ length: steps + 1 }, (_, j) => {
      const curve = Math.sin(j / steps * Math.PI * (1.8 + level * .46) + i * .7);
      const offset = curve * height * (.10 - level * .011) + (rng() - .5) * (i % 6 === 1 ? 7 : 24);
      return (j * width / steps).toFixed(1) + ',' + (y + offset).toFixed(1);
    }).join(' ');
    return '<polygon fill="' + fill + '" points="' + points + ' ' + width + ',' + height + ' 0,' + height + '"/>';
  }).join('');
  const touches = Array.from({ length: 48 }, () => {
    const x = rng() * width, y = height * (.82 + rng() * .18), r = 2 + rng() * 11;
    return '<path d="M' + x.toFixed(1) + ',' + y.toFixed(1) + 'l' + r.toFixed(1) + ',-2" stroke="' + (rng() > .4 ? horizon : tones[1]) + '" opacity=".16"/>';
  }).join('');
  return '<svg xmlns="http://www.w3.org/2000/svg" width="' + width + '" height="' + height + '" viewBox="0 0 ' + width + ' ' + height + '">' +
    '<defs><linearGradient id="sky" x2="0" y2="1"><stop stop-color="' + top + '"/><stop offset="1" stop-color="' + horizon + '"/></linearGradient></defs>' +
    '<rect width="100%" height="100%" fill="url(#sky)"/><circle cx="' + (width * (.33 + i % 4 * .1)) + '" cy="' + height * .3 +
    '" r="' + height * .075 + '" fill="' + horizon + '"/>' + layers + touches + '</svg>';
}

function fixture(key) {
  return createServer(async (request, response) => {
    const url = new URL(request.url, 'http://127.0.0.1');
    const path = url.pathname;
    response.setHeader('Content-Security-Policy', csp);
    response.setHeader('X-Content-Type-Options', 'nosniff');
    const send = (body, type, status = 200) => response.writeHead(status, { 'Content-Type': type }).end(body);
    const json = (data, status = 200) => send(JSON.stringify(data), 'application/json', status);
    if (path === '/favicon.ico') return response.writeHead(204).end();
    if (path === '/api/auth') return json({ setup_required: false });
    const artwork = /^\/api\/media\/(\d{19})\/0$/.exec(path);
    const drawing = artwork ? works.findIndex(work => work.id === artwork[1]) : -1;
    if (drawing >= 0) return send(cover(drawing), 'image/svg+xml');
    if (path === '/douyin-send.user.js') return send([
      '// ==UserScript==', '// @version 1.13.13', '// ==/UserScript==', '',
    ].join('\n'), 'text/javascript');
    const file = path === '/ui/' ? 'index.html' : /^\/ui\/assets\/[\w.-]+$/.test(path) ? path.slice(4) : null;
    if (file) {
      try { return send(await readFile(new URL(file, dist)), types[extname(file)]); }
      catch { return response.writeHead(404).end(); }
    }
    if (request.headers.authorization !== 'Bearer ' + key) return json({ detail: '未登录' }, 401);
    if (path === '/api/auth/session') return json({ version: '1.5.0-fixture', capabilities: {} });
    if (path === '/api/library/v2') {
      const q = url.searchParams.get('q');
      const author = url.searchParams.get('author_key');
      return json({ items: works.filter(work => (!q || work.title.includes(q)) && (!author || work.author_key === author)
        && (!url.searchParams.get('favorite') || work.favorite)).map(work => ({ ...work, cover: mediaPath(work.id) })), page_state: 'end' });
    }
    if (path === '/api/library/authors') return json({ items: [], page_state: 'end' });
    if (path.startsWith('/api/library/authors/')) return json({ ...authors[0], registered: true, local_work_count: 3 });
    if (path === '/api/subscriptions/authors') return json({ items: authors, next_cursor: null, has_more: false });
    if (path === '/api/authors') return json(authors);
    if (path === '/api/comment-batches/current') return json({ batch: null });
    if (path === '/api/subscriptions/feed') {
      const selected = url.searchParams.get('author_key');
      const expires = exp();
      return json({ items: albums.filter(work => !selected || work.author_key === selected).map(work =>
        ({ ...work, cover: { url: mediaPath(work.work_id, expires), expires_at: expires, index: 0 } })), next_cursor: null, has_more: false });
    }
    if (path === '/api/browse-history') return json({ items: works.slice(0, 3).map((work, i) => ({
      event_id: 'fixture-' + i, work_id: work.id, title: work.title, author_name: work.author_name, url: '',
      viewed_at: new Date((1785528000 - i * 1200) * 1000).toISOString(),
    })), page_state: 'end', total: 3, next_cursor: null });
    if (path === '/api/works/availability') return json({ items: works.map(work => ({ id: work.id, work_id: work.id, status: 'saved' })) });
    if (path === '/api/favorites/tags') return json({ tags: [] });
    if (path === '/api/tasks/v2') return json({ items: taskRows, version: 'fixture', total: taskRows.length, next_offset: null,
      queue_paused: false, bucket_counts: { active: 1, queued: 0, scheduled: 0, confirmation: 0, paused: 0, history: 1 } });
    if (path.startsWith('/api/tasks/v2/')) return json(taskRows[0]);
    if (path === '/api/diagnostics') return json({ queue: {}, capabilities: {} });
    if (path === '/api/settings') return json({ download_concurrency: 4, request_delay_seconds: 6, quality_policy: 'upstream', cookie_configured: false });
    const work = works.find(item => path === '/api/works/' + item.id);
    if (work) {
      const expires = exp();
      return json({ ...work, description: work.title, author: work.author_name, type: 'images',
        files: [{ name: 'fixture.jpg', url: mediaPath(work.id, expires), playback_url: '/api/media/' + work.id + '/0/playback', expires_at: expires }] });
    }
    return json({ detail: '合成资源未提供' }, 404);
  });
}

const shapes = [
  { width: 1440, height: 900 }, { width: 1024, height: 900 }, { width: 390, height: 844 },
];
const screens = [
  ['library', '.b-tile-watch'],
  ['subscriptions', '.pc-feed-card'],
  ['subscriptions?tab=authors', '.pc-record'],
  ['settings', '.pc-settings-nav'],
  ['settings?group=appearance', '#pc-setting-theme'],
  ['settings?group=about', '#pc-setting-about_changes'],
  ['settings?group=download', '#pc-setting-download_concurrency'],
  ['history', '.b-history-row'],
  ['favorites', '.b-tile-watch'],
  ['author/' + encodeURIComponent(authors[0].author_key), '.b-author-profile'],
  ['workbench', '.pc-task'],
  ['feed', '.b-stage-image'],
];

async function fits(page, label) {
  const layout = await page.evaluate(() => {
    const scroller = document.querySelector('.view-scroll:not([hidden]), .player-pane:not([hidden])');
    const candidates = scroller?.querySelectorAll('.bar, .stage-top, .b-feed-actions, .pc-page, .pc-panel, .pc-tools, .pc-settings-nav, .pc-settings-group, .pc-task, .pc-feed, .pc-feed-card, .b-list-line, .b-wall, .b-gallery-grid, .b-filters, .b-transport-row, .b-stage-rail, input:not([type=hidden]), button, select');
    const outside = [...(candidates ?? [])].filter(el => {
      const r = el.getBoundingClientRect();
      if (!r.width || !r.height || getComputedStyle(el).visibility === 'hidden') return false;
      const bounds = scroller.getBoundingClientRect();
      const horizontalOverflow = el.scrollWidth - el.clientWidth > 2 && el.matches('.pc-tools, .pc-settings-group, .pc-task, .pc-feed, .pc-feed-card, .b-gallery-grid, .b-filters, .b-transport-row');
      return r.left < bounds.left - 1 || r.right > bounds.right + 1 || horizontalOverflow;
    }).map(el => el.tagName + '.' + [...el.classList].join('.'));
    return { root: document.documentElement.scrollWidth - innerWidth, scroll: scroller?.scrollWidth - scroller?.clientWidth, outside };
  });
  assert.deepEqual(layout, { root: 0, scroll: 0, outside: [] }, label);
}

for (const channel of ['chrome', 'msedge']) {
  test(channel + ' / production CR-4 at desktop, tablet and mobile', { timeout: 180000 }, async t => {
    const key = randomUUID();
    const server = fixture(key);
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    t.after(() => new Promise(resolve => { server.closeAllConnections(); server.close(resolve); }));
    const origin = 'http://127.0.0.1:' + server.address().port;
    const app = origin + '/ui/#/';
    const browser = await chromium.launch({ channel, headless: true, args: [
      '--disable-background-networking', '--disable-component-update', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
      '--proxy-server=http://127.0.0.1:9', '--proxy-bypass-list=127.0.0.1',
    ] });
    t.after(() => browser.close());
    if (proof) await mkdir(proof, { recursive: true });
    for (const viewport of shapes) for (const theme of ['light', 'dark']) {
      await t.test(viewport.width + ' / ' + theme, async () => {
        const context = await browser.newContext({ viewport, hasTouch: viewport.width === 390, serviceWorkers: 'block', colorScheme: theme, locale: 'zh-CN', timezoneId: 'UTC' });
        try {
          const blocked = [];
          await context.route('**/*', route => {
            if (new URL(route.request().url()).origin === origin) return route.continue();
            blocked.push(route.request().resourceType());
            return route.abort('blockedbyclient');
          });
          await context.addInitScript(() => {
            if (location.protocol !== 'http:') return;
            localStorage.setItem('cloudrift.v2.device-preferences', JSON.stringify({ theme: 'system' }));
            window.violations = [];
            document.addEventListener('securitypolicyviolation', e => window.violations.push(e.violatedDirective));
          });
          const page = await context.newPage();
          page.setDefaultTimeout(5000);
          const errors = [];
          page.on('pageerror', error => errors.push(error.name));
          const goto = async (route, selector) => {
            const response = await page.goto(app + route);
            if (response) assert.equal(response.headers()['content-security-policy'], csp);
            await page.locator(selector).first().waitFor();
            assert.equal(await page.locator('html').getAttribute('data-theme'), theme);
            await fits(page, route);
          };
          const safeShot = async (name, directory = proof) => {
            if (!directory || channel !== 'chrome') return;
            const visible = await page.locator('body').innerText();
            assert.doesNotMatch(visible, /(?:https?:\/\/|\b(?:10\.\d+|192\.168|172\.(?:1[6-9]|2\d|3[01])|127\.0)|[a-z]:[\\/]|\/(?:home|Users|vol\d)\/)/i);
            assert.ok(!visible.includes(key));
            await page.screenshot({ path: join(directory, name + '.png'), animations: 'disabled' });
          };
          const loginResponse = await page.goto(app + 'library');
          assert.equal(loginResponse.headers()['content-security-policy'], csp);
          const login = page.locator('.auth-form');
          await login.waitFor();
          const input = login.locator('input[type=password]');
          const [panelBox, fieldBox] = await Promise.all([page.locator('.auth-panel').boundingBox(), input.boundingBox()]);
          assert.ok(panelBox.x >= 0 && panelBox.x + panelBox.width <= viewport.width && fieldBox.height >= 44);
          if ((viewport.width === 1440 && theme === 'light') || (viewport.width === 390 && theme === 'dark')) {
            await safeShot('login-' + viewport.width + '-' + theme);
          }
          await input.fill(key);
          await input.press('Enter');
          await page.locator('.b-tile-watch').first().waitFor();
          const colorPairs = await page.evaluate(() => {
            const style = getComputedStyle(document.documentElement);
            const luminance = token => {
              const hex = style.getPropertyValue(token).trim().slice(1);
              return (hex.length === 3 ? [...hex].map(s => s + s) : hex.match(/../g)).map(s => Number.parseInt(s, 16) / 255)
                .map(x => x <= .04045 ? x / 12.92 : ((x + .055) / 1.055) ** 2.4)
                .reduce((sum, channel, i) => sum + channel * [.2126, .7152, .0722][i], 0);
            };
            return [['--fg', '--bg'], ['--muted', '--panel'], ['--accent', '--accent-bg'], ['--accent-text', '--accent'],
              ['--control-line', '--panel']].map(pair => {
              const sorted = pair.map(luminance).sort((a, b) => b - a);
              return (sorted[0] + .05) / (sorted[1] + .05);
            });
          });
          assert.ok(colorPairs.slice(0, -1).every(ratio => ratio >= 4.5) && colorPairs.at(-1) >= 3);
          for (const [route, selector] of screens) {
            await goto(route, selector);
            if (route === 'library' || route === 'subscriptions') {
              const media = route === 'library' ? '.b-cover img' : '.pc-cover img';
              await page.waitForFunction(selector => [...document.querySelectorAll(selector)].slice(0, 4).filter(img => img.complete && img.naturalWidth).length >= 4, media);
              assert.equal(await page.locator(media).first().evaluate(img => getComputedStyle(img).objectFit), 'contain');
            }
            if (route === 'settings?group=about') {
              assert.match(await page.locator('#pc-setting-about_changes').innerText(), /CR-4[\s\S]*CR-3[\s\S]*CR-2[\s\S]*CR-1/);
              await page.getByText('1.13.13', { exact: true }).waitFor();
            }
            if ((viewport.width === 1440 && theme === 'light') || (viewport.width === 390 && theme === 'dark')) {
              await safeShot(route.replace(/[^a-z-]+/gi, '-') + '-' + viewport.width + '-' + theme);
            }
          }
          await goto('library', '.b-tile-watch');
          assert.equal(await page.locator('.bar h1').evaluate(el => getComputedStyle(el).lineHeight), '34px');
          const nav = page.getByRole('navigation', { name: '主导航' });
          assert.equal(await nav.getByRole('link', { name: '视频库' }).getAttribute('aria-current'), 'page');
          assert.ok((await nav.getByRole('link', { name: '视频库' }).boundingBox()).height >= 44);
          await page.keyboard.press('Control+k');
          const command = page.getByRole('dialog');
          await command.waitFor();
          assert.ok(await command.locator('input').evaluate(el => document.activeElement === el && getComputedStyle(el).outlineStyle === 'solid'));
          await page.keyboard.press('Escape');
          await command.waitFor({ state: 'hidden' });
          const first = page.locator('.b-tile-watch').first();
          await first.click();
          await page.locator('.b-stage-image').waitFor();
          await page.getByRole('button', { name: '返回', exact: true }).click();
          await first.waitFor();
          await page.waitForFunction(() => document.activeElement?.classList.contains('b-tile-watch'));
          await goto('subscriptions', '.pc-feed-card');
          await page.getByRole('button', { name: '博主管理', exact: true }).click();
          await page.locator('.pc-record').first().waitFor();
          assert.equal(await page.getByRole('button', { name: '博主管理', exact: true }).getAttribute('aria-pressed'), 'true');
          await page.getByRole('button', { name: '新作品', exact: true }).click();
          await page.locator('.pc-feed-card').first().waitFor();
          await goto('workbench', '.pc-task');
          await page.locator('.pc-task').first().getByText('操作', { exact: true }).click();
          await page.getByRole('button', { name: '查看详情' }).first().click();
          const taskDialog = page.getByRole('dialog', { name: '任务详情' });
          await taskDialog.getByText(titles[0], { exact: true }).first().waitFor();
          await taskDialog.getByRole('button', { name: '关闭' }).click();
          await goto('settings?group=appearance', '#pc-setting-theme');
          const opposite = theme === 'light' ? 'dark' : 'light';
          const selector = page.locator('#pc-setting-theme select');
          await selector.selectOption(opposite);
          await page.waitForFunction(value => document.documentElement.dataset.theme === value, opposite);
          await selector.selectOption('system');
          await page.waitForFunction(value => document.documentElement.dataset.theme === value, theme);
          const cdp = await context.newCDPSession(page);
          await cdp.send('Emulation.setEmulatedMedia', { features: [
            { name: 'prefers-reduced-transparency', value: 'reduce' }, { name: 'prefers-reduced-motion', value: 'reduce' },
            { name: 'prefers-color-scheme', value: theme },
          ] });
          await page.waitForFunction(() => getComputedStyle(document.querySelector('.bar')).backdropFilter === 'none');
          await page.waitForFunction(() => matchMedia('(prefers-reduced-motion: reduce)').matches &&
            Number.parseFloat(getComputedStyle(document.querySelector('.pc-control input[role=switch]'), '::before').transitionDuration) < .001);
          assert.deepEqual(await page.evaluate(() => window.violations), []);
          assert.deepEqual(errors, []);
          assert.deepEqual(blocked, []);
        } finally { await context.close(); }
      });
    }
  });
}
