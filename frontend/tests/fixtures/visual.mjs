import { readFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { extname } from 'node:path';

const dist = new URL('../../dist/', import.meta.url);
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
const mediaPath = (id, expires = exp(), index = 0) => '/api/media/' + id + '/' + index + '?exp=' + expires + '&sig=' + 'A'.repeat(43);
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

function fixture(key, { cr5 = false } = {}) {
  const requests = [];
  let clip;
  let detailFailed = false;
  const good = { ...taskRows[0], id: '1000000000000003', status: 'completed', display_bucket: 'history',
    display_label: '已完成', completed: 1, total: 1, preview: [{ desc: titles[2] }] };
  const stopped = { ...taskRows[1], id: '1000000000000004', status: 'interrupted', display_label: '已中断',
    message: '合成任务已中断，请查看详情。', allowed_actions: [], preview: [{ desc: titles[3] }] };
  const queue = cr5 ? [taskRows[0], taskRows[1], good, stopped].map((row, i) => ({
    ...row, updated_at: new Date((1785528000 - i * 2400) * 1000).toISOString(),
  })) : taskRows;
  const server = createServer(async (request, response) => {
    const url = new URL(request.url, 'http://127.0.0.1');
    const path = url.pathname;
    requests.push({ path, search: url.search, method: request.method });
    response.setHeader('Content-Security-Policy', csp);
    response.setHeader('X-Content-Type-Options', 'nosniff');
    const send = (body, type, status = 200) => response.writeHead(status, { 'Content-Type': type }).end(body);
    const json = (data, status = 200) => send(JSON.stringify(data), 'application/json', status);
    if (path === '/favicon.ico') return response.writeHead(204).end();
    if (path === '/api/auth') return json({ setup_required: false });
    const artwork = /^\/api\/media\/(\d{19})\/([01])$/.exec(path);
    const drawing = artwork ? works.findIndex(work => work.id === artwork[1]) : -1;
    if (cr5 && drawing >= 0 && Number(artwork[2]) === 0 && drawing < 2)
      return clip ? send(clip, 'video/webm') : json({ detail: '未载入视频样本' }, 503);
    if (drawing >= 0) return send(cover(drawing), 'image/svg+xml');
    if (cr5 && path === '/fixture-cover.svg') return send(cover(0), 'image/svg+xml');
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
        && (!url.searchParams.get('favorite') || work.favorite)).map(work => ({ ...work, ...(cr5 && works.indexOf(work) < 2 ? { image_count: 0 } : {}), cover: mediaPath(work.id, exp(), cr5 ? 1 : 0) })), page_state: 'end' });
    }
    if (path === '/api/library/authors') return json({ items: [], page_state: 'end' });
    if (path.startsWith('/api/library/authors/')) return json({ ...authors[0], registered: true, local_work_count: 3 });
    if (path === '/api/subscriptions/authors') return json({ items: authors, next_cursor: null, has_more: false });
    if (path === '/api/authors') return json(authors);
    if (path === '/api/comment-batches/current') return json({ batch: null });
    if (path === '/api/subscriptions/feed') {
      const selected = url.searchParams.get('author_key');
      const expires = exp();
      const source = albums.filter(work => !selected || work.author_key === selected);
      const offset = cr5 && url.searchParams.get('cursor') ? 9 : 0;
      const end = cr5 && !offset ? 9 : source.length;
      const index = cr5 ? 1 : 0;
      return json({ items: source.slice(offset, end).map(work =>
        ({ ...work, ...(cr5 && works.slice(0, 2).some(row => row.id === work.work_id) ? { image_count: 0, media_type: 'video' } : {}),
          cover: { url: mediaPath(work.work_id, expires, index), expires_at: expires, index } })),
        next_cursor: end < source.length ? 'page-two' : null, has_more: end < source.length });
    }
    if (path === '/api/browse-history') return json({ items: works.slice(0, 3).map((work, i) => ({
      event_id: 'fixture-' + i, work_id: work.id, title: work.title, author_name: work.author_name, url: '',
      viewed_at: new Date((1785528000 - i * 1200) * 1000).toISOString(),
    })), page_state: 'end', total: 3, next_cursor: null });
    if (path === '/api/works/availability') return json({ items: works.map(work => ({ id: work.id, work_id: work.id, status: 'saved' })) });
    if (path === '/api/favorites/tags') return json({ tags: [] });
    if (cr5 && path === '/api/tasks' && request.method === 'POST') return json(good);
    if (path === '/api/tasks/v2') {
      const group = url.searchParams.get('status_group');
      const ids = { ongoing: ['downloading'], completed: ['completed'], failed: ['failed', 'interrupted'] };
      const items = cr5 && ids[group] ? queue.filter(row => ids[group].includes(row.status)) : queue;
      return json({ items, version: 'fixture', total: items.length, next_offset: null,
        queue_paused: false, bucket_counts: { active: 1, queued: 0, scheduled: 0, confirmation: 0, paused: 0, history: queue.length - 1 } });
    }
    if (path.startsWith('/api/tasks/v2/')) return json(cr5 ? queue.find(row => row.id === path.split('/').at(-1)) || taskRows[0] : taskRows[0]);
    if (path === '/api/diagnostics') return json({ queue: {}, capabilities: {} });
    if (path === '/api/settings') return json({ download_concurrency: 4, request_delay_seconds: 6, quality_policy: 'upstream', cookie_configured: false });
    const work = cr5 && path === '/api/works/legacy-00112233445566778899aabb' ? works[4]
      : works.find(item => path === '/api/works/' + item.id);
    if (work) {
      const expires = exp();
      const position = works.indexOf(work);
      if (cr5 && position === 3 && !detailFailed) {
        detailFailed = true;
        return json({ detail: '合成媒体暂不可用' }, 503);
      }
      if (cr5 && position === 4) await new Promise(resolve => setTimeout(resolve, 450));
      const video = cr5 && position < 2;
      return json({ ...work, description: work.title, author: work.author_name, type: video ? 'video' : 'images',
        files: [{ name: video ? 'fixture.webm' : 'fixture.jpg', url: mediaPath(work.id, expires), playback_url: '/api/media/' + work.id + '/0/playback', expires_at: expires }] });
    }
    return json({ detail: '合成资源未提供' }, 404);
  });
  return Object.assign(server, { requests, setClip: value => { clip = value; } });
}

export { authors, csp, fixture, titles, works };
