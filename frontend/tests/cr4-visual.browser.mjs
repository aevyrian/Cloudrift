// Run after npm run build. CR4_EVIDENCE points to a fresh evidence directory.
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';
import { test } from 'node:test';
import { chromium } from 'playwright-core';

import { authors, csp, fixture, titles } from './fixtures/visual.mjs';

const proof = process.env.CR4_EVIDENCE;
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
          assert.equal(await nav.getByRole('link', { name: viewport.width <= 768 ? '库' : '视频库' }).getAttribute('aria-current'), 'page');
          assert.ok((await nav.getByRole('link', { name: viewport.width <= 768 ? '库' : '视频库' }).boundingBox()).height >= 44);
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
