
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import { fetchGalleryPage } from '../src/features/library/catalog.ts';
import { buildLibraryPath, galleryQuery, workIdFromQuery, appendUnique } from '../src/features/library/model.ts';
import { availabilityFor, taskRequestFor } from '../src/features/history/model.ts';
import { optimisticChange } from '../src/features/favorites/model.ts';
import { requestStageFullscreen, stageIsFullscreen, replaceMediaSource, restorePlayback, restoreSourceAnchor } from '../src/features/player/model.ts';
import { MediaUrlManager } from '../src/core/media/media.ts';

const id = '7491234567890123456';
const legacy = 'legacy-012345678901234567890123';
const sign = (exp: number) => ({ url: '/api/media/' + id + '/0?exp=' + exp + '&sig=' + 'A'.repeat(43), expires_at: exp });

test('uses a container only and trusts the observed browser fullscreen element', async () => {
  const node = {} as HTMLElement;
  const other = {} as HTMLElement;
  const document = { fullscreenEnabled: true, fullscreenElement: null as Element | null };
  let receiver: HTMLElement | undefined;
  node.requestFullscreen = async function () { receiver = this; document.fullscreenElement = this; };
  assert.equal(await requestStageFullscreen(node, document), true);
  assert.equal(receiver, node);
  assert.equal(stageIsFullscreen(node, document), true);
  assert.equal(stageIsFullscreen(other, document), false);
  document.fullscreenElement = null;
  assert.equal(stageIsFullscreen(node, document), false);
  node.requestFullscreen = async () => { throw new Error('not allowed'); };
  assert.equal(await requestStageFullscreen(node, document), false);
  node.requestFullscreen = async () => {};
  assert.equal(await requestStageFullscreen(node, document), false);
});

test('renews an expired URL once across observers and retains position and play intent', async () => {
  const now = 1_860_000_000;
  let calls = 0;
  const manager = new MediaUrlManager({
    origin: 'https://example.test', authGeneration: () => 1,
    async request<T>(path: string) { assert.equal(path, '/api/media/sign'); calls++; return sign(now + 3600) as T; },
  }, () => now * 1000);
  const resource = { kind: 'work-original', workId: id, index: 0 } as const;
  const [renewed] = await Promise.all([manager.resolve(resource, sign(now - 10)), manager.resolve(resource)]);
  assert.equal(calls, 1);
  const video = { currentTime: 34, duration: 110, readyState: 2, paused: false, src: sign(now - 10).url } as HTMLVideoElement;
  const resume = replaceMediaSource(video, renewed.url, true);
  assert.deepEqual(resume, { time: 34, playing: true });
  video.currentTime = 0;
  assert.equal(restorePlayback(video, resume), true);
  assert.equal(video.currentTime, 34);
  video.currentTime = 40;
  assert.equal(replaceMediaSource(video, renewed.url, false).playing, false);
});

test('restores the original anchor before acknowledging, never while hidden or missing a cursor page', () => {
  const anchor = { localWorkId: id } as Parameters<typeof restoreSourceAnchor>[0]['anchor'];
  const steps: string[] = [];
  const args = { anchor, active: true, ready: true,
    restore: (value: unknown) => { assert.equal(value, anchor); steps.push('restore'); return 'exact' as const; },
    acknowledge: () => { steps.push('ack'); } };
  restoreSourceAnchor({ ...args, ready: false });
  restoreSourceAnchor({ ...args, active: false });
  assert.deepEqual(steps, []);
  restoreSourceAnchor(args);
  assert.deepEqual(steps, ['restore', 'ack']);
});

test('keeps all gallery filters on opaque cursor continuation and resolves only standard work links', () => {
  const q = galleryQuery({ q: 'https://www.douyin.com/note/' + id + '?share=1', media_type: 'images', sort: 'duration_desc', favorite: 'true' });
  const url = new URL(buildLibraryPath(q, 'opaque'), 'https://example.test');
  assert.equal(url.searchParams.get('view'), 'gallery');
  assert.equal(url.searchParams.get('work_id'), id);
  assert.equal(url.searchParams.get('media_type'), 'images');
  assert.equal(url.searchParams.get('sort'), 'duration_desc');
  assert.equal(url.searchParams.get('favorite'), 'true');
  assert.equal(url.searchParams.get('cursor'), 'opaque');
  assert.equal(workIdFromQuery('https://evil.test/video/' + id), undefined);
  assert.equal(workIdFromQuery('https://v.douyin.com/abc'), undefined);
  assert.deepEqual(appendUnique([{ id, page: 1 }], [{ id, page: 2 }, { id: legacy, page: 2 }], x => x.id),
    [{ id, page: 1 }, { id: legacy, page: 2 }]);
});

test('favorite tag checks are limited to the current cursor page', async () => {
  const calls: string[] = [];
  const api = {
    origin: 'https://example.test', authGeneration: () => 1,
    async request<T>(path: string) {
      calls.push(path);
      if (path.startsWith('/api/library/v2?')) {
        return { items: [{ id }, { id: legacy }], page_state: 'more', next_cursor: 'next' } as T;
      }
      return { tags: path === '/api/works/' + id + '/tags' ? ['收藏'] : [] } as T;
    },
  };
  const page = await fetchGalleryPage(api, galleryQuery({}, undefined, true), 'here', new AbortController().signal, '收藏');
  assert.equal(new URL(calls[0], api.origin).searchParams.get('cursor'), 'here');
  assert.deepEqual(calls.slice(1), ['/api/works/' + id + '/tags', '/api/works/' + legacy + '/tags']);
  assert.deepEqual(page.items, [{ id }]);
  assert.equal(page.next_cursor, 'next');
});

test('history never substitutes a platform ID for local playback or queues an unverified work', () => {
  const event = { work_id: id, url: 'https://www.douyin.com/video/' + id };
  const saved = availabilityFor(id, { id, status: 'saved', work_id: legacy });
  assert.deepEqual(saved, { status: 'saved', localId: legacy });
  assert.equal(taskRequestFor(event, saved), undefined);
  const waiting = availabilityFor(id, { id, status: 'needs_verification', reason: 'legacy_index_pending' });
  assert.deepEqual(waiting, { status: 'needs_verification', reason: 'legacy_index_pending' });
  assert.equal(taskRequestFor(event, waiting), undefined);
  assert.equal(availabilityFor(id, { id, status: 'saved' }).status, 'needs_verification');
  const missing = availabilityFor(id, { id, status: 'not_downloaded' });
  assert.deepEqual(taskRequestFor(event, missing), { kind: 'detail', link: event.url });
  assert.equal(taskRequestFor({ ...event, url: 'https://other.test/video/' + id }, missing), undefined);
});

test('tag mutation and removing favorites roll back optimistic state on failure', async () => {
  const tags = ['原标签'];
  const seen: (string[] | null)[] = [];
  await assert.rejects(optimisticChange(tags, ['新标签'], value => seen.push(value), async () => { throw new Error('offline'); }));
  assert.deepEqual(seen, [['新标签'], tags]);
  const removed: boolean[] = [];
  await assert.rejects(optimisticChange(true, false, value => removed.push(value), async () => { throw new Error('offline'); }));
  assert.deepEqual(removed, [false, true]);
});

test('Package B attaches no inline style, data image or URL access token', () => {
  const base = new URL('../src/features/', import.meta.url);
  for (const folder of ['feed', 'player', 'library', 'history', 'favorites', 'authors']) {
    const dir = new URL(folder + '/', base);
    for (const name of readdirSync(dir)) {
      const source = readFileSync(new URL(name, dir), 'utf8');
      assert.doesNotMatch(source, /\bstyle\s*=|\.style\.|data:image|[?&]token=/i, name);
    }
  }
});
