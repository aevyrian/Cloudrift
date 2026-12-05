import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createInterface } from 'node:readline';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';
import type { Page } from 'playwright-core';

const repo = fileURLToPath(new URL('../../', import.meta.url));
const authorA = 'sec_uid:CR3Fixture_A';
const authorB = 'sec_uid:CR3Fixture_B';
const prefix = '/api/subscriptions/feed';
const id = (i: number) => (7000000000000000000n + BigInt(i)).toString();
const descending = (top: number, length: number) => Array.from({ length }, (_, i) => id(top - i));
const pathWith = (url: string, key?: string, next = false) => {
  const parsed = new URL(url);
  return parsed.pathname === prefix && parsed.searchParams.get('author_key') === (key ?? null)
    && parsed.searchParams.has('cursor') === next;
};

async function assertMediaWell(page: Page, serial: number, source: 'blob:' | '/api/media/', dimensions: [number, number]) {
  const card = page.locator('.pc-feed [data-work-id="' + id(serial) + '"]');
  await card.scrollIntoViewIfNeeded();
  const image = card.locator('.pc-cover > img[src^="' + source + '"]');
  const actual = await image.evaluate(async img => {
    const element = img as HTMLImageElement;
    await element.decode();
    const parent = element.parentElement!;
    const getBox = (node: Element) => {
      const { x, y, width, height } = node.getBoundingClientRect();
      return { x, y, width, height };
    };
    return { well: getBox(parent), image: getBox(element), fit: getComputedStyle(element).objectFit,
      clip: getComputedStyle(parent).overflow, sameContainingBlock: element.offsetParent === parent,
      natural: [element.naturalWidth, element.naturalHeight] };
  }, undefined, { timeout: 9000 });
  assert.deepEqual(actual.natural, dimensions);
  assert.deepEqual(actual.image, actual.well);
  assert.equal(actual.fit, 'contain');
  assert.equal(actual.clip, 'hidden');
  assert.equal(actual.sameContainingBlock, true);
  assert.ok(Math.abs(actual.well.height - actual.well.width * 4 / 3) < 1);
  assert.ok(actual.well.x >= 0 && actual.well.x + actual.well.width <= page.viewportSize()!.width + 1);
}

test('Vite 新作品通过真实本机 API 翻页、换作者、取消迟到响应及保留已翻页窗口', { timeout: 90000 }, async t => {
  const fixture = spawn(process.env.CLOUDRIFT_PYTHON || 'python', ['-X', 'utf8', '-m', 'tests.cr3_subscription_fixture'],
    { cwd: repo, stdio: ['pipe', 'pipe', 'inherit'] });
  const stopped = once(fixture, 'close');
  let browser: Awaited<ReturnType<typeof chromium.launch>> | undefined;
  t.after(async () => {
    // Close the Chromium clients before waiting for the ASGI server's keep-alive connections.
    try { await browser?.close(); }
    finally {
      fixture.stdin.end();
      const [code, signal] = await stopped;
      assert.equal(code, 0, 'synthetic server must exit cleanly, signal: ' + signal);
    }
  });
  const lines = createInterface({ input: fixture.stdout });
  const [port] = await Promise.race([once(lines, 'line'), stopped.then(([code]) => {
    throw new Error('Synthetic API exited before listening: ' + code);
  })]);
  assert.match(port, /^\d+$/);
  const origin = 'http://127.0.0.1:' + port;
  browser = await chromium.launch(process.env.CLOUDRIFT_CHROMIUM
    ? { executablePath: process.env.CLOUDRIFT_CHROMIUM, args: ['--disable-background-networking'] }
    : { channel: 'chrome', args: ['--disable-background-networking'] });
  t.diagnostic('headless Chromium ' + browser.version() + ', loopback FastAPI, Vite dist');
  for (const width of [390, 1360]) {
    const page = await browser.newPage({ viewport: { width, height: 840 } });
    try {
      const external: string[] = [];
      const errors: string[] = [];
      page.on('pageerror', error => errors.push(error.message));
      await page.route('**/*', route => {
        if (new URL(route.request().url()).origin === origin) return route.continue();
        external.push(route.request().url());
        return route.abort();
      });
      const rows = page.locator('.pc-feed [data-work-id]');
      const visibleIds = () => rows.evaluateAll(elements => elements.map(el => el.getAttribute('data-work-id')));
      const waitRows = (length: number, first: string) => page.waitForFunction(({ length, first }) => {
        const nodes = document.querySelectorAll('.pc-feed [data-work-id]');
        return nodes.length === length && nodes[0]?.getAttribute('data-work-id') === first;
      }, { length, first }, { timeout: 5000 });
      const more = page.getByRole('button', { name: '加载更多作品', exact: true });
      const filter = page.getByLabel('筛选已确认作者', { exact: true });
      const pickAuthor = async (key: string) => {
        await page.getByRole('button', { name: /^筛选 ·/ }).click();
        await filter.selectOption(key);
      };
      await page.clock.install();
      await page.goto(origin + '/ui/#/subscriptions');
      await page.getByLabel('管理员密钥', { exact: true }).fill(['LocalFix', 'CrThree', '!29Q'].join(''));
      await page.getByRole('button', { name: '登录', exact: true }).click();
      await waitRows(30, id(32));
      assert.deepEqual(await visibleIds(), descending(32, 30));
      await assertMediaWell(page, 32, 'blob:', [120, 64]);
      await assertMediaWell(page, 31, '/api/media/', [96, 16384]);
      await more.click();
      await waitRows(32, id(32));
      assert.deepEqual(await visibleIds(), descending(32, 32));
      await assertMediaWell(page, 2, 'blob:', [120, 64]);
      await assertMediaWell(page, 1, '/api/media/', [16384, 96]);
      assert.equal(await more.count(), 0);

      await pickAuthor(authorA);
      await waitRows(30, id(31));
      let release!: () => void;
      let received!: () => void;
      const responseHeld = new Promise<void>(resolve => { received = resolve; });
      const sendResponse = new Promise<void>(resolve => { release = resolve; });
      let status: number | undefined;
      const requestFinished = page.waitForEvent('requestfinished', {
        predicate: request => pathWith(request.url(), authorB), timeout: 5000,
      });
      await page.route(url => pathWith(url.href, authorA, true), async route => {
        const response = await route.fetch();
        status = response.status();
        received();
        await sendResponse;
        await route.fulfill({ response }).catch(() => {}); // Already cancelled by the real ApiClient.
      }, { times: 1 });
      const oldPageCancelled = page.waitForEvent('requestfailed', {
        predicate: request => pathWith(request.url(), authorA, true), timeout: 5000,
      });
      try {
        await more.click();
        await responseHeld;
        await pickAuthor(authorB);
        await requestFinished;
        await oldPageCancelled;
        await waitRows(1, id(32));
      } finally {
        release();
      }
      assert.equal(status, 200);
      assert.deepEqual(await visibleIds(), [id(32)]);
      assert.equal(await more.count(), 0);

      const [reset] = await Promise.all([
        page.waitForResponse(r => pathWith(r.url())), pickAuthor(''),
      ]);
      assert.equal(new URL(reset.url()).searchParams.get('limit'), '30');
      await waitRows(30, id(32));
      await more.click();
      await waitRows(32, id(32));
      assert.deepEqual(await visibleIds(), descending(32, 32));

      if (width === 1360) {
        await assertMediaWell(page, 1, '/api/media/', [16384, 96]);
        // Settle the fixture's intentionally undecodable filler pictures before observing renewal.
        await page.waitForFunction(() => [...document.querySelectorAll<HTMLImageElement>('.pc-cover img')].every(img => {
          const root = img.closest('.view-scroll')?.getBoundingClientRect();
          const item = img.getBoundingClientRect();
          return (root && (item.bottom < root.top || item.top > root.bottom)) || (img.complete && img.naturalWidth > 0);
        }), undefined, { timeout: 5000 });
        const image = page.locator('[data-work-id="' + id(1) + '"] .pc-cover img');
        const original = new URL((await image.getAttribute('src'))!, origin);
        const requests: string[] = [];
        const signTargets: object[] = [];
        const transfers: string[] = [];
        page.on('request', request => {
          const url = new URL(request.url());
          if (url.pathname === prefix) requests.push(url.search);
          if (url.pathname === '/api/media/sign') signTargets.push(request.postDataJSON());
          if (url.pathname === original.pathname) transfers.push(url.href);
        });
        const clockChanged = once(lines, 'line');
        fixture.stdin.write('expire-signatures\n');
        assert.deepEqual(await clockChanged, ['media-time-advanced']);
        const ordinaryPoll = page.waitForResponse(r => pathWith(r.url()), { timeout: 5000 });
        const renewStatuses: number[] = [];
        page.on('response', response => {
          if (new URL(response.url()).pathname === '/api/media/sign') renewStatuses.push(response.status());
        });
        await page.clock.fastForward(601000);
        await ordinaryPoll;
        try {
          await page.waitForFunction(({ target, original }) => {
            const img = document.querySelector<HTMLImageElement>('[data-work-id="' + target + '"] .pc-cover img');
            return Boolean(img && img.src !== original && img.complete && img.naturalWidth === 16384);
          }, { target: id(1), original: original.href }, { timeout: 4500 });
        } catch (error) {
          t.diagnostic(JSON.stringify({ requests, signTargets, renewStatuses, currentImages: await image.count() }));
          throw error;
        }
        const renewed = new URL((await image.getAttribute('src'))!, origin);
        assert.equal(renewed.pathname, original.pathname);
        assert.ok(Number(renewed.searchParams.get('exp')) > Number(original.searchParams.get('exp')));
        assert.ok(await page.evaluate(() => Date.now()) >= Number(original.searchParams.get('exp')) * 1000);
        assert.deepEqual(renewStatuses, [200]);
        assert.deepEqual(signTargets, [{ kind: 'work-original', work_id: id(1), index: 0 }]);
        assert.deepEqual(transfers, [renewed.href], 'only the structurally bound fresh URL is requested after expiration');
        assert.deepEqual(requests, ['?limit=30'], 'only the existing background poll, no new feed or cursor request for signing');
        assert.deepEqual(await visibleIds(), descending(32, 32));
        assert.equal(await more.count(), 0);
        t.diagnostic('Clock +601s, actual same-slot /api/media/sign, unchanged 32 rows and paging');

        const advanced = once(lines, 'line');
        fixture.stdin.write('advance\n');
        assert.deepEqual(await advanced, ['advanced']);
        const polled = page.waitForResponse(r => pathWith(r.url()));
        await page.clock.fastForward(31000);
        const packet = await (await polled).json();
        assert.deepEqual(packet.items.map((row: {work_id: string}) => row.work_id), descending(131, 30));
        // Let the production ApiClient parse and React paint the already-received response.
        await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
        assert.deepEqual(await visibleIds(), descending(32, 32), '不相交的自动刷新不能覆盖已经翻过的窗口');
        await page.getByText('有更新，刷新后从最新作品开始。', { exact: true }).waitFor({ timeout: 5000 });
        await page.getByRole('button', { name: '刷新', exact: true }).click();
        await waitRows(30, id(131));
        await more.click();
        await waitRows(60, id(131));
        await more.click();
        await waitRows(63, id(131));
        assert.deepEqual(await visibleIds(), [...descending(131, 31), ...descending(32, 32)]);
        assert.equal(await more.count(), 0);
      }
      assert.deepEqual(external, []);
      assert.deepEqual(errors, []);
    } finally {
      await page.close();
    }
  }
});
