import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { extname } from 'node:path';
import { test } from 'node:test';
import { chromium } from 'playwright-core';

const credential = ['Cover', '!a9'].join('');
const id = i => String(7488888888888888800n + BigInt(i));
const path = i => '/api/subscriptions/feed/' + id(i) + '/video-preview';
const image = (i, work = i, exp = Math.floor(Date.now() / 1000) + 600) => ({
  url: '/api/media/' + id(work) + '/' + i + '?exp=' + exp + '&sig=' + 'A'.repeat(43), expires_at: exp, index: i,
});
const rows = Array.from({ length: 12 }, (_, i) => ({
  work_id: id(i), author_key: 'sec_uid:fixture', author_name: '合成博主',
  title: '合成作品 ' + i, media_type: i <= 1 ? '图集' : '视频', ingested_at: 1720000000,
  image_count: i <= 1 ? 1 : 0,
  cover: i <= 1 || i === 3 || i === 6 || i === 9 ? image(i)
    : i === 5 ? image(i, 0) : i === 11 ? { url: 'https://external.invalid/untrusted.jpg' }
    : i === 7 ? { ...image(i, i, 1720000000), index: 9 } : null,
  video_preview_url: i === 4 ? path(2) : i === 8 ? null : i > 1 ? path(i) : null,
}));
const csp = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; media-src 'self' blob:; connect-src 'self'; base-uri 'none'; form-action 'self'; object-src 'none'; frame-ancestors 'none'";
const types = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.css': 'text/css' };

function webmFixture(webp) {
  // The canvas encoder produces one real VP8 keyframe. Put it in a one-frame WebM.
  let frame;
  for (let offset = 12; offset + 8 < webp.length;) {
    const size = webp.readUInt32LE(offset + 4);
    if (webp.toString('ascii', offset, offset + 4) === 'VP8 ') {
      frame = webp.subarray(offset + 8, offset + 8 + size);
      break;
    }
    offset += 8 + size + size % 2;
  }
  assert.ok(frame?.length);
  const ebml = (id, ...parts) => {
    const data = Buffer.concat(parts.map(part => typeof part === 'string' ? Buffer.from(part) : Buffer.from(part)));
    assert.ok(data.length < 16383);
    const size = data.length < 127 ? [0x80 | data.length] : [0x40 | (data.length >> 8), data.length & 255];
    return Buffer.concat([Buffer.from(id, 'hex'), Buffer.from(size), data]);
  };
  const ebmlHeader = ebml('1a45dfa3', ebml('4286', [1]), ebml('42f7', [1]), ebml('42f2', [4]),
    ebml('42f3', [8]), ebml('4282', 'webm'), ebml('4287', [2]), ebml('4285', [2]));
  const duration = Buffer.alloc(8); duration.writeDoubleBE(100);
  const info = ebml('1549a966', ebml('2ad7b1', [0x0f, 0x42, 0x40]),
    ebml('4d80', 'fixture'), ebml('5741', 'fixture'), ebml('4489', duration));
  const track = ebml('1654ae6b', ebml('ae', ebml('d7', [1]), ebml('73c5', [1]),
    ebml('83', [1]), ebml('86', 'V_VP8'), ebml('e0', ebml('b0', [120]), ebml('ba', [64]))));
  const cluster = ebml('1f43b675', ebml('e7', [0]), ebml('a3', [0x81, 0, 0, 0x80], frame));
  return Buffer.concat([ebmlHeader, ebml('18538067', info, track, cluster)]);
}

test('production subscription cover cards on Chromium', { timeout: 90000 }, async t => {
  const browser = await chromium.launch(process.env.CLOUDRIFT_CHROMIUM
    ? { executablePath: process.env.CLOUDRIFT_CHROMIUM } : { channel: 'chrome' });
  t.after(() => browser.close());
  const encoder = await browser.newPage();
  // Generate the entire fixture in this offline browser, from a colored canvas.
  const assets = await encoder.evaluate(() => {
    const canvas = document.createElement('canvas');
    canvas.width = 120; canvas.height = 64;
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = 'seagreen'; ctx.fillRect(0, 0, 120, 64);
    ctx.fillStyle = 'orange'; ctx.fillRect(8, 8, 25, 25);
    const frame = canvas.toDataURL('image/webp', 0.7).split(',')[1];
    const png = (width, height) => {
      canvas.width = width; canvas.height = height;
      ctx.fillStyle = 'teal'; ctx.fillRect(0, 0, width, height);
      return canvas.toDataURL('image/png').split(',')[1];
    };
    return { frame, wide: png(16384, 96), tall: png(96, 16384) };
  });
  await encoder.close();
  const video = webmFixture(Buffer.from(assets.frame, 'base64'));
  const wide = Buffer.from(assets.wide, 'base64');
  const tall = Buffer.from(assets.tall, 'base64');
  assert.ok(video.length > 100);

  let feedRows = rows;
  let signTargets = [];
  const server = createServer(async (req, res) => {
    const request = new URL(req.url, 'http://fixture');
    const url = request.pathname;
    res.setHeader('Content-Security-Policy', csp);
    res.setHeader('X-Content-Type-Options', 'nosniff');
    const json = (value, status = 200) => res.writeHead(status, { 'Content-Type': 'application/json' }).end(JSON.stringify(value));
    if (url === '/api/auth') return json({ setup_required: false });
    if (url.startsWith('/api/media/') && url !== '/api/media/sign') {
      const i = Number(url.split('/').at(-1));
      if (![0, 1, 6, 9].includes(i)) return json({ detail: '测试封面不存在' }, 404);
      return res.writeHead(200, { 'Content-Type': 'image/png' }).end(i === 0 || i === 6 ? wide : tall);
    }
    if (url.startsWith('/api/')) {
      if (req.headers.authorization !== 'Bearer ' + credential) return json({ detail: '需管理员' }, 401);
      if (url === '/api/auth/session') return json({ version: 'cover-fixture', capabilities: {} });
      if (url === '/api/subscriptions/feed') return json({ items: feedRows, next_cursor: null, has_more: false });
      if (url === '/api/media/sign') {
        const chunks = [];
        for await (const chunk of req) chunks.push(chunk);
        signTargets.push(JSON.parse(Buffer.concat(chunks)));
        return json(image(9, 6)); // The signed response is for the right work, but the wrong slot.
      }
      if (url === '/api/subscriptions/authors') return json({ items: [], next_cursor: null, has_more: false });
      if (url === '/api/authors') return json([]);
      if (url === path(10)) return json({ detail: '本地视频不存在' }, 404);
      if (rows.some((_, i) => url === path(i))) {
        return res.writeHead(200, { 'Content-Type': 'video/webm', 'Content-Length': video.length }).end(video);
      }
      return json({ detail: '测试资源不存在' }, 404);
    }
    const name = url === '/' ? 'index.html' : /^\/ui\/assets\/[a-zA-Z0-9_.-]+$/.test(url) ? url.slice(4) : null;
    if (!name) return res.writeHead(404).end();
    try {
      res.writeHead(200, { 'Content-Type': types[extname(name)] });
      res.end(await readFile(new URL('../dist/' + name, import.meta.url)));
    } catch { res.end(); }
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => { server.closeAllConnections(); server.close(resolve); }));
  const origin = 'http://127.0.0.1:' + server.address().port;

  async function open(viewport, init) {
    const page = await browser.newPage({ viewport });
    if (init) await init(page);
    const requests = [];
    const errors = [];
    await page.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.origin !== origin && !['blob:', 'data:'].includes(url.protocol)) {
        errors.push('blocked foreign request ' + url.origin); return route.abort();
      }
      requests.push(url.pathname);
      return route.continue();
    });
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(() => {
      document.addEventListener('securitypolicyviolation', event => { window.violations.push(event.violatedDirective); });
      window.violations = [];
    });
    await page.goto(origin + '/#/subscriptions');
    await page.getByLabel('管理员密钥', { exact: true }).fill(credential);
    await page.getByRole('button', { name: '登录', exact: true }).click();
    await page.getByRole('button', { name: '新作品', exact: true }).waitFor();
    await page.locator('.pc-feed-card').last().waitFor();
    return { page, requests, errors, card: i => page.locator('[data-work-id="' + id(i) + '"]') };
  }
  for (const viewport of [{ width: 2000, height: 940 }, { width: 1440, height: 900 }, { width: 390, height: 844 }]) {
    await t.test('extreme intrinsic images stay in 3:4 media wells at ' + viewport.width, async () => {
      const { page, errors, card } = await open(viewport);
      try {
        for (const [i, width, height] of [[0, 16384, 96], [1, 96, 16384], [6, 16384, 96]]) {
          await card(i).scrollIntoViewIfNeeded();
          const dimensions = await card(i).locator('img').evaluate(async img => {
            await img.decode();
            return [img.naturalWidth, img.naturalHeight];
          });
          assert.deepEqual(dimensions, [width, height]);
        }
        const measurements = await page.locator('.pc-feed-card').evaluateAll(cards => {
          const rect = node => {
            const r = node.getBoundingClientRect();
            return { x: r.x, y: r.y, right: r.right, bottom: r.bottom, w: r.width, h: r.height };
          };
          return cards.map((card, i) => {
            const well = card.querySelector('.pc-cover');
            const img = well.querySelector('img');
            const bounds = rect(well);
            const x = bounds.x + bounds.w / 2, y = bounds.y + bounds.h / 2;
            return { card: rect(card), well: bounds, image: img ? rect(img) : null,
              fit: img ? getComputedStyle(img).objectFit : null, position: img ? getComputedStyle(img).position : null,
              offsetParent: img?.offsetParent === well,
              visibleNeighbor: [2, 7].includes(i) && y >= 0 && y < innerHeight - 60
                && y > (document.querySelector('.bar')?.getBoundingClientRect().bottom ?? 0)
                ? document.elementFromPoint(x, y)?.closest('.pc-feed-card') === card : true,
              clip: getComputedStyle(well).overflow,
            };
          });
        });
        console.log(JSON.stringify({ viewport, geometry: [0, 1, 6, 7].map(i => measurements[i]) }));
        for (const { card: bounds, well, image, fit, position, offsetParent, clip, visibleNeighbor } of measurements) {
          assert.ok(well.x >= bounds.x - 1 && well.right <= bounds.right + 1 && well.bottom <= bounds.bottom + 1 && well.y >= bounds.y - 1);
          assert.ok(well.x >= 0 && well.right <= viewport.width);
          assert.ok(Math.abs(well.h - well.w * 4 / 3) <= 1);
          assert.equal(visibleNeighbor, true);
          assert.match(clip, /^(hidden|clip)$/);
          if (image) {
            assert.deepEqual(image, well);
            assert.equal(offsetParent, true);
            assert.equal(fit, 'contain');
            assert.equal(position, 'absolute', 'media must not participate in intrinsic grid/flex sizing');
          }
        }
        assert.deepEqual(await page.evaluate(() => window.violations), []);
        assert.deepEqual(errors, []);
        assert.equal(await card(0).locator('strong').textContent(), '合成作品 0');
      } finally { await page.close(); }
    });
  }

  await t.test('local video frame, trusted identity, fail once and preserve native image priority', async () => {
    const { page, requests, errors, card } = await open({ width: 1440, height: 900 });
    try {
      for (const i of [2, 3, 5, 7, 11]) {
        await card(i).scrollIntoViewIfNeeded();
        await card(i).locator('.pc-cover img[src^="blob:"]').waitFor({ timeout: 3800 });
        const size = await card(i).locator('.pc-cover img').evaluate(async img => {
          await img.decode();
          return [img.naturalWidth, img.naturalHeight];
        });
        assert.deepEqual(size, [120, 64]);
      }
      for (const i of [8, 9, 10]) await card(i).scrollIntoViewIfNeeded();
      await page.waitForFunction(p => performance.getEntriesByName(location.origin + p).length === 1, path(10));
      assert.equal(await card(4).locator('.pc-cover').textContent(), '视频');
      assert.equal(await card(8).locator('.pc-cover').textContent(), '视频');
      assert.equal(await card(10).locator('.pc-cover').textContent(), '视频');
      assert.match(await card(9).locator('.pc-cover img').getAttribute('src'), /^\/api\/media\//);
      await page.getByRole('button', { name: '刷新', exact: true }).click();
      await page.waitForFunction(() => performance.getEntriesByType('resource')
        .filter(entry => new URL(entry.name).pathname === '/api/subscriptions/feed').length >= 2);
      for (const i of [2, 3, 5, 7, 10, 11]) assert.equal(requests.filter(r => r === path(i)).length, 1);
      for (const i of [4, 6, 8, 9]) assert.equal(requests.includes(path(i)), false);
      for (const i of [5, 7]) assert.equal(requests.includes(new URL(rows[i].cover.url, origin).pathname), false);
      assert.equal(requests.includes('/api/media/sign'), false);
      assert.equal(requests.some(r => r.endsWith('/playback')), false);
      assert.deepEqual(await page.evaluate(() => window.violations), []);
      assert.deepEqual(errors, []);
      await card(2).evaluate(el => el.click());
      await page.waitForURL('**/#/work/' + id(2) + '?from=subscriptions');
      console.log('offline local WebM decoded to cover, missing/bad assets settled without repeated requests');
    } catch (error) {
      console.log(JSON.stringify({ requests, errors, csp: await page.evaluate(() => window.violations) }));
      throw error;
    } finally { await page.close(); }
  });

  await t.test('reject wrong-work, wrong-index, foreign or noncanonical cover and wrong-index renewal response', async () => {
    const old = 1720000000;
    const gallery = (i, cover) => ({ ...rows[i], cover, video_preview_url: null, image_count: 1, media_type: '图集' });
    feedRows = [
      gallery(0, image(0, 1, old)),
      gallery(1, { ...image(9, 1, old), index: 1 }),
      gallery(3, { ...image(3, 3, old), url: 'https://external.invalid' + image(3, 3, old).url }),
      gallery(9, { ...image(9, 9, old), url: image(9, 9, old).url.replace('/9?', '/09?') }),
      gallery(6, image(6, 6, old)),
    ];
    signTargets = [];
    const { page, requests, errors } = await open({ width: 1440, height: 900 });
    try {
      await page.waitForFunction(() => performance.getEntriesByName(location.origin + '/api/media/sign').length === 1,
        undefined, { timeout: 3200 });
      assert.deepEqual(signTargets, [{ kind: 'work-original', work_id: id(6), index: 6 }]);
      assert.equal(requests.filter(r => r.startsWith('/api/media/') && r !== '/api/media/sign').length, 0);
      assert.equal(await page.locator('.pc-cover img').count(), 0);
      assert.deepEqual(await page.evaluate(() => window.violations), []);
      assert.deepEqual(errors, []);
    } finally { feedRows = rows; await page.close(); }
  });

  const videoOnly = i => ({ ...rows[i], cover: null, video_preview_url: path(i), image_count: 0 });
  const holdEncoder = async page => {
    await page.clock.install();
    await page.addInitScript(() => {
      const toBlob = HTMLCanvasElement.prototype.toBlob;
      const create = URL.createObjectURL;
      const revoke = URL.revokeObjectURL;
      window.coverProof = { made: [], revoked: [], calls: 0 };
      URL.createObjectURL = blob => {
        const url = create.call(URL, blob);
        window.coverProof.made.push({ type: blob.type, url });
        return url;
      };
      URL.revokeObjectURL = url => { window.coverProof.revoked.push(url); revoke.call(URL, url); };
      HTMLCanvasElement.prototype.toBlob = function(callback, ...options) {
        if (++window.coverProof.calls === 1) {
          window.releaseCover = () => callback(new Blob(['late fixture'], { type: 'image/webp' }));
          return;
        }
        return toBlob.call(this, callback, ...options);
      };
    });
  };
  async function assertAbandoned(page, card) {
    await page.waitForFunction(() => {
      const first = window.coverProof.made.find(entry => entry.type === 'video/webm');
      return first && window.coverProof.revoked.includes(first.url);
    }, undefined, { timeout: 2000 });
    const before = await page.evaluate(() => window.coverProof.made.length);
    await page.evaluate(async () => {
      window.releaseCover();
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    });
    assert.equal(await page.evaluate(() => window.coverProof.made.length), before, 'late encoder callback must not create a URL');
    assert.equal(await card(2).locator('img[src^="blob:"]').count(), 0);
  }

  await t.test('stalled canvas releases at 6 seconds, lets the next visible card decode, and ignores late output', async () => {
    feedRows = [videoOnly(2), videoOnly(5)];
    const { page, requests, card } = await open({ width: 1440, height: 900 }, holdEncoder);
    try {
      await page.waitForFunction(() => Boolean(window.releaseCover));
      await page.clock.fastForward(5000);
      assert.equal(requests.filter(p => p === path(5)).length, 0);
      await page.clock.fastForward(1200);
      await card(5).locator('img[src^="blob:"]').waitFor({ timeout: 3000 });
      assert.equal(requests.filter(p => p === path(5)).length, 1);
      await assertAbandoned(page, card);
    } finally { feedRows = rows; await page.close(); }
  });

  await t.test('leaving and unmounting a stalled card frees the decoder before its deadline', async () => {
    const fillers = rows.filter((_, i) => i !== 2 && i !== 5)
      .map(row => ({ ...row, cover: null, video_preview_url: null }));
    // The compact three-column layout needs more rows to move the first decoder fully offscreen.
    feedRows = [videoOnly(2), ...fillers, ...fillers.map((row, i) => ({ ...row, work_id: id(30 + i) })), videoOnly(5)];
    const { page, requests, card } = await open({ width: 390, height: 720 }, holdEncoder);
    try {
      await page.waitForFunction(() => Boolean(window.releaseCover));
      await card(5).scrollIntoViewIfNeeded();
      await card(2).evaluate(el => {
        if (el.getBoundingClientRect().bottom > el.closest('.view-scroll').getBoundingClientRect().top)
          throw new Error('Decoder test card must be outside the scroll viewport.');
      });
      await card(5).locator('img[src^="blob:"]').waitFor({ timeout: 3000 });
      await assertAbandoned(page, card);
      const second = await card(5).locator('img').getAttribute('src');
      await page.getByRole('button', { name: '博主管理', exact: true }).click();
      await page.waitForFunction(url => window.coverProof.revoked.includes(url), second, { timeout: 3000 });
      assert.equal(requests.filter(p => p === path(5)).length, 1);
    } finally { feedRows = rows; await page.close(); }
  });

  await t.test('unmount while encoding revokes the video and permits a newly mounted card', async () => {
    feedRows = [videoOnly(2)];
    const { page, requests, card } = await open({ width: 1440, height: 900 }, holdEncoder);
    try {
      await page.waitForFunction(() => Boolean(window.releaseCover));
      await page.getByRole('button', { name: '博主管理', exact: true }).click();
      await assertAbandoned(page, card);
      feedRows = [videoOnly(5)];
      await page.getByRole('button', { name: '新作品', exact: true }).click();
      await card(5).locator('img[src^="blob:"]').waitFor({ timeout: 3000 });
      assert.equal(requests.filter(p => p === path(5)).length, 1);
    } finally { feedRows = rows; await page.close(); }
  });
});
