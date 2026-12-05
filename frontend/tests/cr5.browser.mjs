// Run after npm run build. CR5_EVIDENCE selects a directory for the five Chrome captures.
import assert from 'node:assert/strict';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';
import { chromium } from 'playwright-core';
import { csp, fixture, titles, works } from './fixtures/visual.mjs';

const key = 'Ab!cDe';
const evidence = process.env.CR5_EVIDENCE;
const server = fixture(key, { cr5: true });
await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
const origin = 'http://127.0.0.1:' + server.address().port;
const app = origin + '/ui/#/';
const sizes = { 320: 640, 390: 844, 768: 950, 769: 950, 1440: 900 };
const active = page => page.locator('.cr5-slide[data-active]');
const selected = async (page, index) => {
  await page.waitForFunction(id => document.querySelector('.cr5-slide[data-active]')?.dataset.snapId === id, works[index].id);
  assert.equal(await active(page).getAttribute('data-snap-id'), works[index].id);
};
const noOverflow = async page => assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), page.viewportSize().width);
const waitVideo = page => page.waitForFunction(() => {
  const videos = [...document.querySelectorAll('.b-stage video')];
  return videos.length === 1 && !videos[0].paused && videos[0].videoHeight > videos[0].videoWidth;
});
const board = (page, route) => page.goto(app + route);
const shot = async (page, name, channel) => {
  if (channel === 'chrome' && evidence) await page.screenshot({ path: join(evidence, 'cr5-' + name + '.png'), animations: 'disabled' });
};
async function pageFor(browser, width, theme, { fallback = false } = {}) {
  const page = await browser.newPage({
    viewport: { width, height: sizes[width] }, isMobile: width <= 768, hasTouch: width <= 768,
    reducedMotion: 'reduce', colorScheme: theme, serviceWorkers: 'block',
  });
  const blocked = [], errors = [];
  page.setDefaultTimeout(6000);
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/*', route => {
    if (new URL(route.request().url()).origin === origin) return route.continue();
    blocked.push(route.request().url());
    return route.abort();
  });
  await page.addInitScript(({ theme, fallback }) => {
    window.violations = [];
    document.addEventListener('securitypolicyviolation', ev => window.violations.push(ev.violatedDirective));
    if (fallback) Object.defineProperty(window, 'IntersectionObserver', { value: undefined });
    localStorage.setItem('cloudrift.v2.device-preferences', JSON.stringify({
      theme: 'system', default_muted: true, loop: true, auto_next: false,
    }));
    window.fixtureExpectedTheme = theme;
  }, { theme, fallback });
  const response = await board(page, 'feed');
  assert.equal(response.headers()['content-security-policy'], csp);
  await page.getByLabel('管理员密钥', { exact: true }).fill(key);
  await page.getByRole('button', { name: '登录', exact: true }).click();
  await page.getByRole('navigation', { name: '主导航' }).waitFor();
  await page.waitForFunction(() => document.documentElement.dataset.theme === window.fixtureExpectedTheme);
  return { page, async finish() {
    await noOverflow(page);
    assert.equal(await page.locator('style,[style]:not([style="" i]),[onclick]').count(), 0);
    assert.deepEqual(await page.evaluate(() => window.violations), []);
    assert.deepEqual(errors, []);
    assert.deepEqual(blocked, []);
    await page.context().close();
  } };
}
async function recordArtwork(browser) {
  const page = await browser.newPage();
  try {
    await page.goto(origin + '/ui/');
    const bytes = await page.evaluate(async () => {
      const image = new Image();
      image.src = '/fixture-cover.svg';
      await image.decode();
      const canvas = document.createElement('canvas');
      canvas.width = 320;
      canvas.height = 570;
      const context = canvas.getContext('2d');
      const stream = canvas.captureStream(20);
      const recorder = new MediaRecorder(stream, { mimeType: 'video/webm;codecs=vp8' });
      const chunks = [];
      recorder.ondataavailable = event => chunks.push(event.data);
      const stop = new Promise(resolve => { recorder.onstop = resolve; });
      recorder.start();
      for (let i = 0; i < 21; i++) {
        context.drawImage(image, 52 - i * .3, 0, 225, 400, 0, 0, 320, 570);
        await new Promise(resolve => setTimeout(resolve, 55));
      }
      recorder.stop();
      await stop;
      stream.getTracks().forEach(track => track.stop());
      return Array.from(new Uint8Array(await new Blob(chunks).arrayBuffer()));
    });
    assert.ok(bytes.length > 1000);
    server.setClip(Buffer.from(bytes));
  } finally { await page.context().close(); }
}
async function swipe(page, direction = 'up') {
  const cdp = await page.context().newCDPSession(page);
  const x = 115;
  const start = direction === 'up' ? 622 : 180;
  const end = direction === 'up' ? 63 : 700;
  const send = (type, y) => cdp.send('Input.dispatchTouchEvent', {
    type, touchPoints: y == null ? [] : [{ x, y, id: 0, radiusX: 6, radiusY: 6 }],
  });
  await send('touchStart', start);
  for (let i = 1; i <= 13; i++) await send('touchMove', start + (end - start) * i / 13);
  await send('touchEnd');
  await cdp.detach();
}
async function assertWall(page, gallery, selector, mobile = true) {
  await page.locator(selector).nth(mobile ? 4 : 5).waitFor();
  await page.waitForFunction(selector => [...document.querySelectorAll(selector)].slice(0, 3)
    .every(card => card.querySelector('img')?.naturalWidth), selector);
  const details = await page.locator(gallery).evaluate((grid, selector) => {
    const style = getComputedStyle(grid);
    const cards = [...grid.querySelectorAll(selector)].slice(0, 7);
    const boxes = cards.map(card => card.getBoundingClientRect());
    return { ns: style.gridTemplateColumns.split(' ').length, gap: Number.parseFloat(style.columnGap), boxes: boxes.map((box, i) => {
      const media = cards[i].querySelector('.pc-cover,.b-cover');
      const img = media.querySelector('img');
      const fit = img && getComputedStyle(img).objectFit;
      return { x: box.x, y: box.y, ratio: media.clientWidth / media.clientHeight,
        clip: getComputedStyle(media).overflow, fit };
    }) };
  }, selector);
  assert.equal(details.ns, mobile ? 3 : 6);
  if (mobile) assert.equal(details.gap, 2);
  for (const item of details.boxes) {
    assert.ok(Math.abs(.75 - item.ratio) < .012, JSON.stringify(item));
    assert.equal(item.clip, 'hidden');
    if (item.fit) assert.equal(item.fit, 'contain');
  }
  assert.equal(details.boxes[0].y, details.boxes[2].y);
  if (mobile) {
    assert.ok(details.boxes[3].y > details.boxes[0].y && details.boxes[3].x === details.boxes[0].x);
    assert.ok(details.boxes[0].x < details.boxes[1].x && details.boxes[1].x < details.boxes[2].x);
  }
}
async function mobile(browser, channel) {
  const { page, finish } = await pageFor(browser, 390, 'dark');
  const nav = page.getByRole('navigation', { name: '主导航' });
  assert.deepEqual((await nav.locator('.nav-btn > span:first-of-type').allTextContents()).map(label => label.trim()), ['刷视频', '订阅', '库', '下载', '设置']);
  await selected(page, 0);
  await waitVideo(page);
  assert.equal(await page.locator('.cr5-snap').evaluate(el => getComputedStyle(el).scrollSnapType), 'y mandatory');
  assert.equal(await page.locator('.cr5-snap').evaluate(el => el.clientHeight), 844);
  assert.equal(await page.locator('.b-stage-video').evaluate(el => getComputedStyle(el).objectFit), 'contain');
  assert.equal(await page.locator('.b-stage').getAttribute('data-presentation'), 'normal');
  assert.ok(await active(page).locator('.b-stage-round').evaluateAll(nodes =>
    nodes.length === 4 && nodes.every(n => n.getBoundingClientRect().width >= 44 && n.getBoundingClientRect().height >= 44)));
  await shot(page, 'mobile-feed', channel);
  const old = await page.locator('video').elementHandle();
  await page.evaluate(() => {
    const scroller = document.querySelector('.cr5-snap');
    window.cr5Touch = [];
    for (const kind of ['touchstart','touchmove','pointercancel','scroll','scrollend'])
      scroller.addEventListener(kind, ev => window.cr5Touch.push([kind, scroller.scrollTop, ev.target.className]), { passive: true });
  });
  await swipe(page);
  await selected(page, 1).catch(async error => {
    console.error('touch evidence', await page.locator('.cr5-snap').evaluate(el => ({
      top: el.scrollTop, height: el.clientHeight, scrollHeight: el.scrollHeight,
      ids: [...el.querySelectorAll('[data-snap-id]')].map(n => [n.dataset.snapId, n.offsetTop, n.hasAttribute('data-active')]),
      point: document.elementFromPoint(115, 622)?.outerHTML.slice(0, 240), events: window.cr5Touch,
    })));
    throw error;
  });
  await waitVideo(page);
  assert.equal(await old.evaluate(el => el.paused && !el.getAttribute('src') && !el.isConnected), true);
  const more = page.getByRole('button', { name: '更多作品操作' });
  await more.click();
  const sheet = page.getByRole('dialog', { name: '作品操作' });
  await sheet.waitFor();
  await page.waitForFunction(() => document.querySelector('video')?.paused && !document.querySelector('video')?.getAttribute('src'));
  assert.equal(await sheet.getByRole('link', { name: '抖音原作' }).count(), 1);
  await page.keyboard.press('Escape');
  await sheet.waitFor({ state: 'hidden' });
  assert.equal(await more.evaluate(el => el === document.activeElement), true);
  await waitVideo(page);
  await page.getByRole('button', { name: '下一条', exact: true }).click();
  await selected(page, 2);
  await page.locator('.b-stage-image').waitFor();
  await page.getByRole('button', { name: '下一条', exact: true }).click();
  await selected(page, 3);
  if (channel === 'chrome') {
    await page.getByRole('heading', { name: '作品暂时无法打开' }).waitFor();
    await page.getByRole('button', { name: '重试', exact: true }).click();
  }
  await page.locator('.b-stage-image').waitFor();
  await page.getByRole('button', { name: '下一条', exact: true }).click();
  await selected(page, 4);
  await active(page).locator('.b-stage-empty .skeleton[role=status]').waitFor();
  await active(page).getByRole('button', { name: '下一条', exact: true }).click();
  await selected(page, 5);
  await page.locator('.b-stage-caption').getByText(titles[5]).waitFor();
  assert.equal(await page.locator('.b-stage-caption').getByText(titles[4]).count(), 0);

  await nav.getByRole('link', { name: '订阅', exact: true }).click();
  await assertWall(page, '.pc-feed', '.pc-feed-card');
  await shot(page, 'mobile-gallery', channel);
  const filters = page.getByRole('button', { name: /筛选.*全部作者/ });
  await filters.click();
  await page.getByLabel('筛选已确认作者').selectOption(works[0].author_key);
  await page.waitForURL('**/subscriptions?author_key=*');
  await page.locator('.pc-feed-card').last().waitFor();
  const member = page.locator('.pc-feed-card').nth(1);
  const memberId = await member.getAttribute('data-work-id');
  await member.click();
  await page.waitForURL(url => url.hash.includes('/work/' + memberId) && url.hash.includes('from=subscriptions'));
  await selected(page, 4);
  const memberTop = await active(page).evaluate(el => el.getBoundingClientRect().top - el.parentElement.getBoundingClientRect().top);
  assert.ok(Math.abs(memberTop) < 2);
  await page.getByRole('button', { name: '返回', exact: true }).click();
  await page.waitForURL('**/subscriptions?author_key=*');
  await page.waitForFunction(id => document.activeElement?.getAttribute('data-work-id') === id, memberId);

  // Open a sequence with only its first page loaded and swipe through its cursor.
  await board(page, 'subscriptions');
  const lastFirstPage = page.locator('.pc-feed-card').nth(8);
  await lastFirstPage.click();
  await selected(page, 8);
  await swipe(page);
  await selected(page, 9);
  await page.getByRole('button', { name: '返回', exact: true }).click();
  await page.getByRole('button', { name: '加载更多作品' }).click();
  const subItem = page.locator('.pc-feed-card').nth(9);
  await subItem.scrollIntoViewIfNeeded();
  const subScroll = await page.locator('[data-page=subscriptions]').evaluate(el => el.scrollTop);
  await subItem.click();
  await selected(page, 9);
  await swipe(page);
  await selected(page, 10);
  await page.getByRole('button', { name: '返回', exact: true }).click();
  await page.waitForFunction(id => document.activeElement?.getAttribute('data-work-id') === id, works[9].id);
  assert.ok(Math.abs(await page.locator('[data-page=subscriptions]').evaluate(el => el.scrollTop) - subScroll) < 3);
  assert.equal(await page.locator('.pc-feed-card').count(), works.length);

  await nav.getByRole('link', { name: '库', exact: true }).click();
  await assertWall(page, '.b-window-grid', '.b-tile');
  const libItem = page.locator('.b-tile-watch').nth(6);
  await libItem.click();
  await selected(page, 6);
  await page.getByRole('button', { name: '返回', exact: true }).click();
  await page.waitForFunction(id => document.activeElement?.closest('[data-work-id]')?.getAttribute('data-work-id') === id, works[6].id);

  await nav.getByRole('link', { name: /^下载/ }).click();
  const seg = page.getByRole('group', { name: '下载状态' });
  assert.deepEqual(await seg.getByRole('button').allTextContents(), ['全部', '进行中', '完成', '失败']);
  await page.locator('.pc-task').nth(3).waitFor();
  assert.equal(await page.getByRole('progressbar', { name: '任务进度' }).getAttribute('value'), '2');
  assert.equal(await page.getByRole('progressbar', { name: '任务进度' }).getAttribute('max'), '5');
  await shot(page, 'mobile-downloads', channel);
  await seg.getByRole('button', { name: '失败' }).click();
  await page.waitForFunction(() => document.querySelectorAll('.pc-task').length === 2);
  assert.equal(await page.locator('.pc-task').getByRole('button', { name: '重试', exact: true }).count(), 1);
  await seg.getByRole('button', { name: '完成' }).click();
  await page.waitForFunction(() => document.querySelectorAll('.pc-task').length === 1 && document.querySelector('.pc-task [data-task-state=completed]'));
  const advanced = page.getByRole('button', { name: '筛选与批量' });
  await advanced.click();
  const advancedSheet = page.getByRole('dialog', { name: '筛选与批量' });
  await advancedSheet.getByRole('button', { name: '全局暂停', exact: true }).waitFor();
  await page.keyboard.press('Escape');
  await advancedSheet.waitFor({ state: 'hidden' });
  assert.equal(await advanced.evaluate(el => el === document.activeElement), true);
  await page.getByLabel('抖音作品、作者或合集分享链接').fill('合成分享链接');
  await page.getByRole('button', { name: '提交下载' }).click();
  await page.getByText('任务已接收。').waitFor();
  await page.getByRole('button', { name: /查看任务详情/ }).click();
  await page.waitForURL('**/workbench?task_id=1000000000000003');
  await page.getByRole('dialog', { name: '任务详情' }).getByRole('heading', { name: titles[2], exact: true }).waitFor();
  await finish();
}
async function desktop(browser, channel) {
  const { page, finish } = await pageFor(browser, 1440, 'light');
  await waitVideo(page);
  assert.equal(await page.locator('.cr5-snap').count(), 0);
  const panel = page.getByRole('button', { name: '作品详情', exact: true });
  await panel.click();
  await page.getByRole('complementary', { name: '作品详情与下载' }).waitFor();
  await shot(page, 'desktop-theater', channel);
  const theaterPanel = page.getByRole('complementary', { name: '作品详情与下载' });
  await theaterPanel.getByRole('button', { name: '最近下载' }).click();
  await theaterPanel.getByText('下载中', { exact: true }).waitFor();
  await theaterPanel.getByRole('button', { name: '作品详情' }).click();
  const volume = page.getByRole('slider', { name: '音量' });
  await volume.focus();
  await page.keyboard.press('ArrowDown');
  assert.equal(await page.locator('.b-stage-caption p').textContent(), titles[0]);
  await page.getByRole('button', { name: '收起详情', exact: true }).click();
  await page.keyboard.press('ArrowDown');
  await page.locator('.b-stage-caption').getByText(titles[1]).waitFor();
  await page.keyboard.press('Control+k');
  const search = page.getByRole('combobox', { name: '搜索视频、博主、设置' });
  await search.waitFor();
  await search.fill('暂停队列');
  await page.getByRole('option', { name: '下载筛选与批量' }).waitFor();
  await page.keyboard.press('ArrowDown');
  assert.equal(await page.locator('.b-stage-caption p').textContent(), titles[1]);
  await page.keyboard.press('Escape');
  await search.waitFor({ state: 'hidden' });
  await board(page, 'library');
  await assertWall(page, '.b-window-grid', '.b-tile', false);
  await shot(page, 'desktop-gallery', channel);
  await board(page, 'work/' + works[4].id + '?from=subscriptions&author_key=' + encodeURIComponent(works[4].author_key));
  await page.locator('.b-stage-caption').getByText(titles[4]).waitFor();
  await page.getByRole('button', { name: '返回', exact: true }).click();
  await page.waitForURL('**/subscriptions?author_key=*');
  await board(page, 'work/legacy-00112233445566778899aabb');
  await page.locator('.b-stage-caption').getByText(titles[4]).waitFor();
  await page.locator('.b-stage-image').waitFor();
  await finish();
}
async function orientationSwitch(browser) {
  const { page, finish } = await pageFor(browser, 390, 'dark');
  await selected(page, 0);
  await waitVideo(page);
  await page.waitForFunction(() => {
    const v = document.querySelector('.b-stage video');
    return v && !v.paused && v.currentTime >= 0.7 && v.currentTime < 1.05;
  });
  await page.locator('.b-media-tap').click();
  await page.waitForFunction(() => document.querySelector('.b-stage video')?.paused === true);
  const pausedAt = await page.locator('.b-stage video').evaluate(v => v.currentTime);
  assert.ok(pausedAt >= 0.65, `expected pausedAt >= 0.65, got ${pausedAt}`);
  const videoEl = await page.locator('.b-stage video').elementHandle();

  // 390x844 -> 844x390: preserve video instance, progress, and paused state without autoplay.
  await page.setViewportSize({ width: 844, height: 390 });
  await page.waitForFunction(() => document.querySelectorAll('.cr5-snap').length === 0);
  await page.waitForTimeout(300);
  const landPaused = await videoEl.evaluate(el => ({
    same: el.isConnected && el === document.querySelector('.b-stage video'),
    paused: el.paused,
    time: el.currentTime,
    caption: document.querySelector('.b-stage-caption p')?.textContent ?? '',
  }));
  assert.equal(landPaused.same, true, '390x844 -> 844x390 recreated video element');
  assert.equal(landPaused.caption, titles[0]);
  assert.equal(landPaused.paused, true, '390x844 -> 844x390 lost paused state / auto-played');
  assert.ok(Math.abs(landPaused.time - pausedAt) < 0.08, `390x844 -> 844x390 time drift: ${pausedAt} -> ${landPaused.time}`);
  await noOverflow(page);

  // 844x390 -> 390x844: preserve video instance, progress, and paused state in reverse.
  await page.setViewportSize({ width: 390, height: 844 });
  await page.waitForFunction(() => document.querySelectorAll('.cr5-snap').length === 1);
  await page.waitForTimeout(300);
  const portPaused = await videoEl.evaluate(el => ({
    same: el.isConnected && el === document.querySelector('.b-stage video'),
    paused: el.paused,
    time: el.currentTime,
    caption: document.querySelector('.b-stage-caption p')?.textContent ?? '',
  }));
  assert.equal(portPaused.same, true, '844x390 -> 390x844 recreated video element');
  assert.equal(portPaused.caption, titles[0]);
  assert.equal(portPaused.paused, true, '844x390 -> 390x844 lost paused state');
  assert.ok(Math.abs(portPaused.time - pausedAt) < 0.08, `844x390 -> 390x844 time drift: ${pausedAt} -> ${portPaused.time}`);
  await selected(page, 0);
  await noOverflow(page);

  // Resume playback and verify playing state survives 390x844 <-> 844x390 without reset.
  await page.locator('.b-media-tap').click();
  await waitVideo(page);
  await page.setViewportSize({ width: 844, height: 390 });
  await page.waitForFunction(() => document.querySelectorAll('.cr5-snap').length === 0);
  await page.waitForTimeout(150);
  const landPlaying = await videoEl.evaluate(el => ({
    same: el.isConnected && el === document.querySelector('.b-stage video'),
    paused: el.paused,
    caption: document.querySelector('.b-stage-caption p')?.textContent ?? '',
  }));
  assert.equal(landPlaying.same, true, 'playing 390x844 -> 844x390 recreated video element');
  assert.equal(landPlaying.caption, titles[0]);
  assert.equal(landPlaying.paused, false, 'playing 390x844 -> 844x390 paused unexpectedly');
  await page.setViewportSize({ width: 390, height: 844 });
  await page.waitForFunction(() => document.querySelectorAll('.cr5-snap').length === 1);
  await page.waitForTimeout(150);
  const portPlaying = await videoEl.evaluate(el => ({
    same: el.isConnected && el === document.querySelector('.b-stage video'),
    paused: el.paused,
    caption: document.querySelector('.b-stage-caption p')?.textContent ?? '',
  }));
  assert.equal(portPlaying.same, true, 'playing 844x390 -> 390x844 recreated video element');
  assert.equal(portPlaying.caption, titles[0]);
  assert.equal(portPlaying.paused, false, 'playing 844x390 -> 390x844 paused unexpectedly');

  // Verify non-zero index (item #2 / index=1) also preserves paused state across 390x844 <-> 844x390.
  await swipe(page, 'up');
  await selected(page, 1);
  await waitVideo(page);
  await page.waitForFunction(() => {
    const v = document.querySelector('.b-stage video');
    return v && !v.paused && v.currentTime >= 0.45 && v.currentTime < 1.05;
  });
  await page.locator('.b-media-tap').click();
  await page.waitForFunction(() => document.querySelector('.b-stage video')?.paused === true);
  const secondPausedAt = await page.locator('.b-stage video').evaluate(v => v.currentTime);
  const secondVideo = await page.locator('.b-stage video').elementHandle();
  await page.setViewportSize({ width: 844, height: 390 });
  await page.waitForFunction(() => document.querySelectorAll('.cr5-snap').length === 0);
  await page.waitForTimeout(250);
  const secondLand = await secondVideo.evaluate(el => ({
    same: el.isConnected && el === document.querySelector('.b-stage video'),
    paused: el.paused,
    time: el.currentTime,
    caption: document.querySelector('.b-stage-caption p')?.textContent ?? '',
  }));
  assert.equal(secondLand.same, true, 'index=1 390x844 -> 844x390 recreated video element');
  assert.equal(secondLand.caption, titles[1]);
  assert.equal(secondLand.paused, true);
  assert.ok(Math.abs(secondLand.time - secondPausedAt) < 0.08);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.waitForFunction(() => document.querySelectorAll('.cr5-snap').length === 1);
  await page.waitForTimeout(250);
  const secondPort = await secondVideo.evaluate(el => ({
    same: el.isConnected && el === document.querySelector('.b-stage video'),
    paused: el.paused,
    time: el.currentTime,
    caption: document.querySelector('.b-stage-caption p')?.textContent ?? '',
  }));
  assert.equal(secondPort.same, true, 'index=1 844x390 -> 390x844 recreated video element');
  assert.equal(secondPort.caption, titles[1]);
  assert.equal(secondPort.paused, true);
  assert.ok(Math.abs(secondPort.time - secondPausedAt) < 0.08);
  await selected(page, 1);
  await finish();
}
async function swipeBackCancelsTailAdvance(browser) {
  const { page, finish } = await pageFor(browser, 390, 'dark');
  let releasePageTwo;
  let notifyPageTwo;
  const pageTwoRequested = new Promise(resolve => { notifyPageTwo = resolve; });
  const pageTwoGate = new Promise(resolve => { releasePageTwo = resolve; });
  let pageTwoFetches = 0;
  await page.route('**/api/subscriptions/feed*', async route => {
    const reqUrl = new URL(route.request().url());
    if (reqUrl.searchParams.get('cursor') === 'page-two') {
      pageTwoFetches++;
      notifyPageTwo();
      await pageTwoGate;
    }
    return route.continue();
  });

  await board(page, 'subscriptions');
  const ninthCard = page.locator('.pc-feed-card').nth(8);
  await ninthCard.waitFor();
  await ninthCard.click();
  await selected(page, 8);
  await page.locator('.b-stage-caption').getByText(titles[8]).waitFor();

  // Swipe up from item #9 onto the tail slide to trigger cursor=page-two fetch.
  await swipe(page, 'up');
  await pageTwoRequested;
  await page.locator('.cr5-snap-tail').getByText('正在载入下一条…').waitFor();

  // Swipe back down to item #9 and settle before page-two response returns.
  await swipe(page, 'down');
  await page.waitForFunction(() => {
    const scroller = document.querySelector('.cr5-snap');
    const slide = document.querySelector('.cr5-slide[data-active]');
    const tail = document.querySelector('.cr5-slide--tail');
    if (!scroller || !slide || !tail) return false;
    return Math.abs(scroller.scrollTop - 8 * scroller.clientHeight) <= 1 && !slide.inert && tail.inert;
  });
  await page.waitForFunction(() => !document.body.textContent?.includes('正在载入下一条…'));

  // Release delayed response: page-two data caches normally, but view stays on item #9.
  releasePageTwo();
  await page.waitForFunction(total =>
    document.querySelectorAll('.cr5-slide[data-snap-id]').length === total &&
    document.querySelectorAll('.cr5-slide--tail').length === 0, works.length);
  await page.waitForTimeout(300);
  await selected(page, 8);
  assert.equal(await page.locator('.b-stage-caption p').textContent(), titles[8]);
  assert.ok(Math.abs(await page.locator('.cr5-snap').evaluate(el => el.scrollTop - 8 * el.clientHeight)) <= 1);

  // Only a subsequent swipe up advances to item #10 from cached page-two items.
  await swipe(page, 'up');
  await selected(page, 9);
  assert.equal(await page.locator('.b-stage-caption p').textContent(), titles[9]);
  assert.equal(pageTwoFetches, 1);
  await finish();
}

try {
  if (evidence) await mkdir(evidence, { recursive: true });
  for (const channel of ['chrome', 'msedge']) {
    const browser = await chromium.launch({ channel, args: [
      '--disable-background-networking', '--disable-component-update', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
    ] });
    try {
      if (channel === 'chrome') await recordArtwork(browser);
      await mobile(browser, channel);
      await desktop(browser, channel);
      await orientationSwitch(browser);
      await swipeBackCancelsTailAdvance(browser);
      for (const width of [320, 768, 769]) {
        const compact = width <= 768;
        const { page, finish } = await pageFor(browser, width, width === 768 ? 'light' : 'dark', { fallback: width === 768 });
        await waitVideo(page);
        assert.equal(await page.locator('.cr5-snap').count(), Number(compact));
        if (width === 768) {
          await page.locator('.cr5-snap').evaluate(el => { el.scrollTop = el.clientHeight; });
          await selected(page, 1);
          await waitVideo(page);
        }
        await noOverflow(page);
        const priorVideo = await page.locator('video').elementHandle();
        for (const [route, selector] of [['subscriptions', '.pc-feed-card'], ['library', '.b-tile'], ['workbench', '.pc-task']]) {
          await board(page, route);
          await page.locator(selector).first().waitFor();
          await noOverflow(page);
        }
        assert.equal(await priorVideo.evaluate(el => el.paused && !el.getAttribute('src') && !el.isConnected), true);
        await finish();
      }
      console.log(channel, browser.version(), 'passed 390 touch, orientation switch, swipe-back tail cancel, 1440 theater and gallery, 320/768/769, both themes, IO fallback, CSP and loopback');
    } finally { await browser.close(); }
  }
  assert.ok(server.requests.some(row => row.search.includes('status_group=completed')));
  assert.ok(server.requests.some(row => row.search.includes('status_group=failed')));
  assert.ok(server.requests.some(row => row.search.includes('cursor=page-two')));
} finally {
  await new Promise(resolve => server.close(resolve));
}
