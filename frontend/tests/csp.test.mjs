import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFile, readdir, stat } from 'node:fs/promises';
import { relative, dirname, extname } from 'node:path';
import { parse } from 'parse5';

const dist = new URL('../dist/', import.meta.url);
const base = new URL('https://cloudrift.test/ui/');
const isSameOrigin = (value, from) => {
  const url = new URL(value, from);
  return url.origin === base.origin && !url.username && !url.password &&
    ['https:', 'http:'].includes(url.protocol) && !value.startsWith('//');
};
const stripQuotes = value => value.trim().replace(/^(['"])(.*)\1$/, '$2');

function inspectHtml(html) {
  const resources = new Set();
  function visit(node) {
    const attributes = Object.fromEntries((node.attrs ?? []).map(({ name, value }) => [name, value]));
    for (const [name, value] of Object.entries(attributes)) {
      assert.ok(name !== 'style' && !/^on[a-z]/i.test(name), 'forbidden inline attribute ' + name);
      assert.doesNotMatch(value, /^\s*(?:data:|javascript:)/i);
      if (name === 'srcset') {
        for (const entry of value.split(',')) {
          const resource = entry.trim().split(/\s/, 1)[0];
          assert.ok(resource && isSameOrigin(resource, base), 'unexpected srcset resource ' + resource);
          resources.add(resource);
        }
      }
      if (['src', 'poster', 'action', 'formaction', 'xlink:href'].includes(name) ||
          name === 'href' && !['a', 'use'].includes(node.tagName)) {
        assert.ok(isSameOrigin(value, base), 'external resource ' + value);
        resources.add(value);
      }
    }
    assert.ok(!['style', 'base', 'iframe', 'object', 'embed'].includes(node.tagName), 'forbidden tag ' + node.tagName);
    assert.notEqual(attributes['http-equiv']?.toLowerCase(), 'refresh');
    if (node.tagName === 'script') {
      assert.ok(attributes.src && /^\/ui\/assets\/[^/]+\.js$/.test(attributes.src), 'script must be a bundled external asset');
      assert.ok((node.childNodes ?? []).every(child => !child.value?.trim()), 'inline script content');
    }
    for (const child of node.childNodes ?? []) visit(child);
    if (node.content) visit(node.content);
  }
  visit(parse(html));
  return resources;
}

function inspectAsset(name, payload) {
  assert.doesNotMatch(payload, /data:(?:image|font|application\/(?:font|x-font))/i, name + ' uses an inline asset');
  if (name.endsWith('.css')) {
    const urls = [...payload.matchAll(/url\(\s*([^)]*?)\s*\)/gi), ...payload.matchAll(/@import\s+(['"][^'"]+['"])/gi)];
    for (const [, raw] of urls) {
      const url = stripQuotes(raw);
      assert.ok(!url.includes('\\') && (url.startsWith('#') || isSameOrigin(url, new URL(name, base))), name + ' references ' + url);
    }
  }
  if (/\.(js|svg)$/i.test(name)) {
    // React constructs an inert empty element for its generic script renderer.
    const markup = name.endsWith('.js') ? payload.replace(/\.innerHTML="<script><\\\/script>"/g, '') : payload;
    assert.ok(!/(?:<\s*style\b|<\s*script\b(?![^>]*\bsrc=)|<\w[^>]*\sstyle\s*=)/i.test(markup), name + ' has inline markup');
    assert.doesNotMatch(payload, /https?:\/\/[^ "'<>]+\.(?:js|css|woff2?|ttf|otf)(?:[?'"\s]|$)/i, name + ' has external script, stylesheet or font');
  }
}

async function inventory(dir) {
  const entries = await readdir(dir, { withFileTypes: true });
  return (await Promise.all(entries.map(entry => {
    const child = new URL(entry.name + (entry.isDirectory() ? '/' : ''), dir);
    return entry.isDirectory() ? inventory(child) : [child];
  }))).flat();
}

test('CSP checker rejects inline script/style, data images, and external fonts and scripts', () => {
  for (const html of [
    '<script>alert(1)</script>', '<script src="https://cdn.test/main.js"></script>',
    '<style>body{color:red}</style>', '<button onclick="go()" style="color:red">hello</button>',
    '<link rel="stylesheet" href="https://fonts.test/style.css">',
    '<img src="data:image/gif;base64,AAA">', '<img srcset="/local.png 1x, https://cdn.test/p.png 2x">',
  ]) assert.throws(() => inspectHtml(html));
  assert.throws(() => inspectAsset('assets/main.css', '@font-face{src:url(https://cdn.test/font.woff2)}'));
});

test('production HTML and bundled assets conform to strict CSP and /ui/ layout', async () => {
  const files = await inventory(dist);
  const html = await readFile(new URL('index.html', dist), 'utf8');
  const resources = inspectHtml(html);
  assert.ok([...resources].some(path => /^\/ui\/assets\/[^/]+\.js$/.test(path)));
  assert.ok([...resources].some(path => /^\/ui\/assets\/[^/]+\.css$/.test(path)));
  for (const path of resources) {
    const url = new URL(path, base);
    assert.ok(url.pathname.startsWith('/ui/assets/'), 'asset must stay beneath /ui/assets/');
    const child = new URL(url.pathname.slice(4), dist);
    assert.ok((await stat(child)).isFile());
  }
  for (const file of files) {
    if (['.js', '.css', '.svg'].includes(extname(file.pathname))) {
      inspectAsset(relative(dirname(dist.pathname), file.pathname), await readFile(file, 'utf8'));
    }
  }
});

