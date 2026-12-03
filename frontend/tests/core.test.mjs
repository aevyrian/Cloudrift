import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createSession, validateNewKey } from '../src/core/session/session.ts';
import { ApiError, parseRetryAfter } from '../src/core/api/client.ts';
import { MediaUrlManager, validateMediaUrl } from '../src/core/media/media.ts';
import { parseHash, routeHref } from '../src/core/state/routes.ts';
import { createRouter } from '../src/core/state/router.ts';
import { captureReturnAnchor, restoreReturnAnchor } from '../src/core/state/returnAnchor.ts';

const origin = 'https://cloudrift.test';
const strong = 'u!T4x-2s.9LZ_q&NF8kw';
const signature = 'A'.repeat(43);
const signed = (path, exp, extra = '') => ({ url: path + '?exp=' + exp + '&sig=' + signature + extra, expires_at: exp });
const json = (value, status = 200, headers) => Response.json(value, { status, headers });
const validSession = { version: '1.5.0', capabilities: { history_thumbnails: true } };
const noStore = { getItem: () => null, removeItem() {}, setItem() {} };

test('legacy hashes resolve, deep links round-trip with isolated query parameters', () => {
  assert.equal(parseHash('#authors').name, 'subscriptions');
  assert.deepEqual(parseHash('#tasks'), { name: 'workbench', query: {} });
  assert.equal(parseHash('').name, 'feed');
  assert.equal(parseHash('#/%FF').name, 'feed');
  assert.equal(parseHash('#/library?__proto__=bad&token=secret&q=x').query.q, 'x');
  const author = { name: 'author', authorKey: 'sec_uid:unique-id', query: { filter: '图集' } };
  assert.deepEqual(parseHash(routeHref(author)), author);
  assert.equal(parseHash('#/work/legacy-00112233445566778899aabb').name, 'player');
});

test('setup sends just the new key and validates its Bearer before saving capabilities', async () => {
  const calls = [];
  const session = createSession({ origin, storage: noStore, fetcher: async (url, options) => {
    calls.push([new URL(url).pathname, options]);
    if (calls.length === 1) return json({ setup_required: true });
    if (calls.length === 2) return json({ ok: true });
    return json(validSession);
  } });
  await session.start();
  assert.equal(session.getSnapshot().phase, 'setup');
  for (const valid of ['Ab!cDe', 'Aa!Aa!', strong]) assert.equal(validateNewKey(valid), undefined);
  for (const invalid of ['Ab!cD', 'Ab!' + 'c'.repeat(18), 'ab!cde', 'AB!CDE', 'Abcde1', 'Ab!c D', 'Ab!cDe\n', 'Ab！cDe']) {
    assert.ok(validateNewKey(invalid), JSON.stringify(invalid));
  }
  assert.match(validateNewKey('Ab!cDe', 'Ab!cDf'), /不一致/);
  await session.setup(strong);
  assert.deepEqual(calls.map(([path]) => path), ['/api/auth', '/api/auth/setup', '/api/auth/session']);
  assert.equal(calls[1][1].headers.get('x-cloudrift-setup-code'), null);
  assert.equal(calls[1][1].headers.get('authorization'), null);
  assert.deepEqual(JSON.parse(calls[1][1].body), { key: strong });
  assert.equal(calls[2][1].headers.get('authorization'), 'Bearer ' + strong);
  assert.equal(session.getSnapshot().session.capabilities.history_thumbnails, true);
  assert.equal(JSON.stringify(session.getSnapshot()).includes(strong), false);
});

test('401, 403, 429, and signed transfer errors have separate behavior', async () => {
  const session = createSession({ origin, storage: noStore, fetcher: async (url) => {
    const path = new URL(url).pathname;
    if (path === '/api/auth/session') return json(validSession);
    if (path === '/api/auth/setup' || path === '/api/media/sign' || path === '/api/bad') return json({ detail: '未授权' }, 401);
    if (path === '/api/denied') return json({ detail: '权限不足' }, 403);
    return json({ code: 'auth_rate_limited' }, 429, { 'Retry-After': '12' });
  } });
  await session.login(strong);
  await assert.rejects(session.setup(strong), { status: 401 });
  await assert.rejects(session.apiClient.request('/api/denied'), { status: 403 });
  await assert.rejects(session.apiClient.request('/api/limited'), error => error instanceof ApiError && error.retryAfterSeconds === 12);
  await assert.rejects(new MediaUrlManager(session.apiClient).renew({ kind: 'work-original', workId: '10', index: 0 }), { status: 401 });
  assert.equal(session.getSnapshot().phase, 'ready');
  await assert.rejects(session.apiClient.request('/api/bad'), { status: 401 });
  assert.equal(session.getSnapshot().phase, 'login');
  assert.equal(parseRetryAfter('Thu, 01 Jan 1970 00:00:06 GMT', 1000), 5);
});

test('a stale response or abort cannot write into a different authenticated generation', async () => {
  const pending = [];
  const session = createSession({ origin, storage: noStore, fetcher: async (url) => {
    if (new URL(url).pathname === '/api/auth/session') return json(validSession);
    return new Promise(resolve => pending.push(resolve));
  } });
  await session.login(strong);
  const before = session.getSnapshot().authGeneration;
  const old = session.apiClient.request('/api/slow');
  session.logout();
  await session.login(strong);
  pending[0](json({ detail: 'old' }, 401));
  await assert.rejects(old, { name: 'AbortError' });
  assert.equal(session.getSnapshot().phase, 'ready');
  assert.ok(session.getSnapshot().authGeneration > before);
  for (const path of ['https://evil.test/api/asset', '/api/../settings', '/api/items?%74oken=private', '//cloudrift.test/api/items']) {
    await assert.rejects(session.apiClient.request(path), { kind: 'invalid_request' });
  }
  const aborter = new AbortController();
  const aborting = session.apiClient.request('/api/slow', { signal: aborter.signal });
  aborter.abort();
  pending[1](json({ unexpected: true }));
  await assert.rejects(aborting, { name: 'AbortError' });
});

test('media validates the origin and resource, coalesces and retries one failed URL', async () => {
  const path = '/api/media/10/0';
  const good = signed(path, 1000);
  assert.equal(validateMediaUrl(good.url, origin), good.url);
  for (const url of ['https://elsewhere.test' + good.url, '//' + new URL(origin).host + good.url, 'data:image/png,abc', '/api/settings', good.url + '&token=no', good.url + '&exp=123', good.url + '#frag', '/api/media/10/1/playback']) {
    assert.throws(() => validateMediaUrl(url, origin), { kind: 'invalid_response' });
  }
  const sent = [];
  const client = { origin, authGeneration: () => 1, request: async (url, options) => {
    assert.equal(url, '/api/media/sign');
    sent.push(options.body);
    const kind = options.body.kind;
    return kind === 'comment-asset'
      ? signed('/api/comment-assets/' + options.body.index, 1120)
      : signed(path, 1100 + sent.length * 20, kind === 'work-compatible' ? '&compatible=true' : '');
  } };
  const media = new MediaUrlManager(client, () => 980_000);
  const asset = { kind: 'work-original', workId: '10', index: 0 };
  const [one, two] = await Promise.all([media.resolve(asset, good), media.resolve(asset, good)]);
  assert.equal(one.url, two.url);
  assert.equal(sent.length, 1);
  const retry = await media.recover(asset, one.url);
  assert.ok(retry);
  assert.equal(await media.recover(asset, retry.url), null);
  assert.equal(sent.length, 2);
  const assetId = 'a'.repeat(32);
  await media.renew({ kind: 'comment-asset', workId: '10', assetId });
  await media.renew({ kind: 'work-compatible', workId: '10', index: 0 });
  assert.deepEqual(sent[2], { kind: 'comment-asset', work_id: '10', index: assetId });
  await assert.rejects(media.resolve(asset, signed('/api/media/11/0', 1300)), { kind: 'invalid_response' });
});

test('return anchor retains source, filters, pagination, scroll and focus with offset compensation', () => {
  const root = { scrollTop: 930, getBoundingClientRect: () => ({ top: 20 }) };
  const anchor = captureReturnAnchor({
    route: { name: 'library', query: { q: '猫' } },
    localWorkId: '10', queryKey: 'library-cats', filters: { type: 'video' },
    page: 4, cursor: 'page-four', scroller: root,
    card: { getBoundingClientRect: () => ({ top: 155 }) },
    focusKey: 'work-open', nearbyWorkIds: ['9', '11'],
  });
  assert.equal(anchor.viewportOffset, 135);
  assert.equal(anchor.scrollTop, 930);
  assert.equal(anchor.page, 4);
  const focused = [];
  root.scrollTop = 1000;
  root.querySelector = q => q.includes('data-work-id') && q.includes('"10"') ? {
    getBoundingClientRect: () => ({ top: 175 }),
    querySelector: () => ({ focus: options => focused.push(options) }),
  } : null;
  assert.equal(restoreReturnAnchor(root, anchor), 'exact');
  assert.equal(root.scrollTop, 1020);
  assert.deepEqual(focused, [{ preventScroll: true }]);
});

test('player preserves the original list anchor across work changes, authors, layers and history events', () => {
  const entries = [{ hash: '#library', state: null }];
  let at = 0;
  const browser = new EventTarget();
  browser.location = { get hash() { return entries[at].hash; } };
  browser.history = {
    get state() { return entries[at].state; },
    pushState(state, _title, hash) { entries.splice(++at, entries.length, { state, hash }); },
    replaceState(state, _title, hash) { entries[at] = { hash, state }; },
    back() {
      assert.ok(at > 0);
      --at;
      browser.dispatchEvent(new Event('popstate'));
      browser.dispatchEvent(new Event('hashchange'));
    },
  };
  const router = createRouter(browser);
  router.setScope('session-test');
  const route = router.getSnapshot().route;
  const anchor = { route, localWorkId: '10', queryKey: 'cats', filters: { q: '猫' }, scrollTop: 900, viewportOffset: 50 };
  router.openPlayer('10', { route, anchor, workIds: ['10', '11'] });
  const entry = router.getSnapshot().player.entry;
  router.replacePlayerWork('11');
  router.openOverlay({ kind: 'comments', workId: '11' });
  router.closeOverlay();
  assert.equal(router.getSnapshot().player.entry, entry);
  router.navigate({ name: 'author', authorKey: 'sec_uid:cat', query: {} });
  assert.equal(router.getSnapshot().route.name, 'author');
  assert.equal(router.getSnapshot().player.route.workId, '11');
  router.back();
  assert.equal(router.getSnapshot().route.workId, '11');
  router.closePlayer();
  assert.equal(router.getSnapshot().route.name, 'library');
  assert.deepEqual(router.getSnapshot().returnAnchor, anchor);
  router.acknowledgeReturnAnchor(anchor);
  assert.equal(router.getSnapshot().returnAnchor, undefined);
  router.dispose();
});

