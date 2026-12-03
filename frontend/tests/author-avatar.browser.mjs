import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { existsSync } from 'node:fs';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';

const root = new URL('../../', import.meta.url);
const venvPython = fileURLToPath(new URL(process.platform === 'win32' ? '.venv/Scripts/python.exe' : '.venv/bin/python', root));
const python = process.env.CLOUDRIFT_PYTHON || (existsSync(venvPython) ? venvPython : 'python');
const fixture = spawn(python, ['-m', 'tests.author_avatar_fixture'], {
  cwd: fileURLToPath(root), stdio: ['pipe', 'pipe', 'inherit'],
});
const stopped = once(fixture, 'close');
const ready = createInterface({ input: fixture.stdout });
let browser;
try {
  const [port] = await Promise.race([once(ready, 'line'), stopped.then(([code]) => {
    throw new Error('Avatar API fixture exited before listening: ' + code);
  })]);
  assert.match(port, /^\d+$/);
  const origin = 'http://127.0.0.1:' + port;
  browser = await chromium.launch(process.env.CLOUDRIFT_CHROMIUM
    ? { executablePath: process.env.CLOUDRIFT_CHROMIUM } : { channel: 'chrome' });
  const page = await browser.newPage();
  const requests = [];
  page.on('request', request => requests.push(request.url()));
  await page.addInitScript(() => {
    window.cspViolations = [];
    document.addEventListener('securitypolicyviolation', event => window.cspViolations.push(event.violatedDirective));
  });
  const author = key => origin + '/ui/#/author/' + encodeURIComponent(key);
  await page.goto(author('sec_uid:AvatarAuthor'));
  await page.getByLabel('管理员密钥', { exact: true }).fill('TestAuthors!93');
  await page.getByRole('button', { name: '登录', exact: true }).click();
  await page.getByRole('heading', { name: '头像作者', exact: true }).waitFor();
  const avatar = page.locator('.b-author-profile .b-avatar');
  await page.waitForFunction(() => document.querySelector('.b-author-profile img')?.naturalWidth === 1,
    undefined, { timeout: 5000 });
  assert.match(await avatar.locator('img').getAttribute('src'), /^blob:/);
  assert.ok(requests.includes(origin + '/api/library/authors/sec_uid%3AAvatarAuthor/avatar'));
  assert.deepEqual(await page.evaluate(() => window.cspViolations), []);
  await page.goto(author('sec_uid:MissingAvatar'));
  await page.getByRole('heading', { name: '没有头像', exact: true }).waitFor();
  assert.equal(await avatar.textContent(), '没');
  assert.equal(await avatar.locator('img').count(), 0);
  assert.ok(requests.every(url => new URL(url).origin === origin));
  assert.deepEqual(await page.evaluate(() => window.cspViolations), []);
  console.log('Chromium decoded an external CDN avatar through the production same-origin API under CSP, with initial fallback.');
} finally {
  await browser?.close();
  ready.close();
  fixture.stdin.end();
  await stopped;
}
