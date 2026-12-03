import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const require = createRequire(import.meta.url);
const view = require('../app/static/task-view.js');
const webSource = readFileSync(new URL('../app/static/app.js', import.meta.url), 'utf8');
const html = readFileSync(new URL('../app/static/index.html', import.meta.url), 'utf8');
const { taskTitle, switchView } = require('../app/static/app.js');
const casHelper = webSource.slice(webSource.indexOf('  function taskDeleteVersion('), webSource.indexOf('  function taskCard('));
const tasks = [
  { id: 'running', row_version: 4, kind: 'author', status: 'downloading', total: 20, completed: 6, preview: [{ nickname: '山野慢镜头' }] },
  { id: 'failed', kind: 'author', status: 'failed', row_version: 8, total: 10, completed: 2, preview: [{ nickname: '城市漫游' }] },
  { id: 'confirm', row_version: 5, kind: 'detail', status: 'awaiting_confirmation', total: 1, completed: 0, preview: [{ desc: '海边' }] },
  { id: 'done', kind: 'author', status: 'completed', total: 2, completed: 2, preview: [{ nickname: '摄影笔记' }] },
  { id: 'paused', row_version: 9, kind: 'detail', status: 'paused', total: 2, completed: 1, preview: [{ desc: '稍后继续' }] }
];
assert.deepEqual(view.filterTasks(tasks, 'attention', '', taskTitle).map(t => t.id), ['failed', 'confirm']);
assert.deepEqual(view.filterTasks(tasks, 'active', '稍后', taskTitle).map(t => t.id), []);
assert.deepEqual(view.filterTasks(tasks, 'paused', '稍后', taskTitle).map(t => t.id), ['paused']);
assert.equal(view.selectedTask(view.filterTasks(tasks, 'all', '山野', taskTitle), 'failed').id, 'running');
assert.equal(view.selectedTask([], 'failed'), undefined);
assert.deepEqual(view.filterTasks([{ ...tasks[0], preview_nicknames: ['山野慢镜头', '旧作者名'] }], 'all', '旧作者名', taskTitle).map(t => t.id), ['running'], '摘要仍可搜索所有预览昵称');

class Element {
  constructor(tag = 'div', text = '') { this.tagName = tag; this.textContent = text; this.className = ''; this.children = []; this.dataset = {}; this.style = {}; this.attributes = {}; this.events = {}; this.value = ''; this.hidden = false; this.open = false; this.classList = { add: name => { this.className += ` ${name}`; } }; }
  append(...items) { for (const item of items) { item.parentNode?.removeChild(item); item.parentNode = this; this.children.push(item); } }
  prepend(...items) { this.children.unshift(...items); }
  replaceChildren(...items) { for (const child of this.children) child.parentNode = null; this.children = []; this.append(...items); }
  removeChild(item) { this.children.splice(this.children.indexOf(item), 1); item.parentNode = null; }
  remove() { this.parentNode?.removeChild(this); }
  insertBefore(item, other) { item.parentNode?.removeChild(item); item.parentNode = this; const index = other ? this.children.indexOf(other) : this.children.length; this.children.splice(index, 0, item); }
  replaceWith(item) { const parent = this.parentNode; parent.insertBefore(item, this); parent.removeChild(this); }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(name, callback) { this.events[name] = callback; }
  get lastElementChild() { return this.children.at(-1); }
  querySelector(selector) { return this.children.find(n => selector.startsWith('.') ? n.className.split(' ').includes(selector.slice(1)) : n.tagName === selector) || this.children.map(n => n.querySelector?.(selector)).find(Boolean); }
  click() { return this.events.click?.({ target: this }); }
  showModal() { this.open = true; }
  close() { this.open = false; }
}

function fixture({ saved = null, readError = false, writeError = false, onBatch, loadDetail, onTaskAction } = {}) {
  const ids = Object.fromEntries(['task-list', 'task-detail', 'task-detail-dialog', 'task-dialog-body', 'task-query', 'task-filters', 'task-summary', 'task-layout-note', 'task-dialog-close', 'task-result-count', 'task-table-heading', 'open-submit'].map(id => [id, new Element()]));
  const choices = ['a', 'b'].map(value => { const button = new Element('button'); button.dataset.taskLayoutChoice = value; return button; });
  const writes = [];
  ids['task-bulk-actions']=new Element();
  globalThis.document = { getElementById: id => ids[id], createElement: tag => new Element(tag) };
  globalThis.localStorage = { getItem() { if (readError) throw Error('Storage unavailable'); return saved; }, setItem(key, value) { if (writeError) throw Error('Storage unavailable'); saved = value; writes.push([key, value]); } };
  globalThis.matchMedia = () => ({ matches: false });
  let requests = 0;
  globalThis.fetch = () => { requests++; throw Error('A layout change must not call the network'); };
  const application = new Element();
  let builtCards = 0;
  const makeTaskCard = task => { builtCards++; const card = new Element('article'); card.task = task; const actions = new Element('div'); actions.className = 'record-actions'; if (onTaskAction) { const button = new Element('button', '操作'); button.addEventListener('click', () => onTaskAction(task)); actions.append(button); } card.append(actions); return card; };
  const controller = view.create({ root: { querySelectorAll: () => choices }, application, makeTaskCard, title: taskTitle, statusNames: {}, formatDate: () => '刚刚', onBatch, loadDetail });
  return { ids, choices, application, controller, writes, requests: () => requests, builtCards: () => builtCards };
}

{
  const notices = [], requests = [];
  let onBatch, refreshError;
  const context = vm.createContext({
    window: {CloudriftTaskView: {create: options => { onBatch = options.onBatch; }}},
    $: () => new Element(), taskCard() {}, taskTitle, loadTasks: async () => { if (refreshError) throw refreshError; },
    api: async (_url, _method, body) => {
      requests.push(JSON.parse(JSON.stringify(body)));
      return body.action === 'delete' ? {changed: body.ids, skipped: [], failed: []} :
        {changed: ['ok', 'slow'], applied: ['ok', 'slow'], stopped: [], skipped: [{id: 'stale'}],
          failed: [{id: 'slow', stage: 'stop', committed: 'cancel', stop_status: 'timeout', reason: '下载器尚未停止，请稍后重试'},
            {id: 'locked', stage: 'write', reason: '数据暂时无法写入'}]};
    },
    notice: (...args) => notices.push(args),
  });
  vm.runInContext(casHelper + webSource.slice(webSource.indexOf('  const taskView ='), webSource.indexOf('  async function loadBrowseHistory')), context);
  await onBatch('cancel', ['ok', 'slow', 'stale', 'locked']);
  assert.equal(notices.length, 1);
  assert.equal(notices[0][1], true, '批量部分失败必须使用错误提示');
  assert.match(notices[0][0], /失败.*2/);
  assert.match(notices[0][0], /slow.*状态已写入.*下载器尚未停止/);
  assert.match(notices[0][0], /locked.*数据暂时无法写入/);
  assert.doesNotMatch(notices[0][0], /已处理 2 个/);
  refreshError = new Error('无法刷新列表');
  await onBatch('cancel', ['ok', 'slow', 'stale', 'locked']);
  assert.match(notices.at(-1)[0], /slow.*下载器尚未停止/);
  assert.match(notices.at(-1)[0], /无法刷新列表/);
  refreshError = null;
  await onBatch('delete', ['terminal', 'other', 'open'], {terminal: 0, other: 17, open: 2});
  assert.deepEqual(requests.at(-1),
    {action: 'delete', ids: ['terminal', 'other', 'open'], expected_versions: {terminal: 0, other: 17, open: 2}});
  const versions = Object.fromEntries(Array.from({length: 1001}, (_, i) => [`terminal-${i}`, i]));
  await onBatch('delete', Object.keys(versions), versions);
  for (const request of requests.slice(-2)) {
    assert.deepEqual(request.expected_versions, Object.fromEntries(request.ids.map(id => [id, versions[id]])));
  }
  const sent = requests.length;
  await onBatch('delete', ['unversioned'], {unversioned: undefined});
  assert.equal(requests.length, sent, '版本缺失时前端不能降级为无 CAS 删除');
}

try {
  const operations=[];const bulk=fixture({onBatch:async(action,ids,versions)=>operations.push({action,ids,...(versions && {versions})})});bulk.controller.update(tasks);
  bulk.ids['task-filters'].children.find(b=>b.dataset.filter==='attention').click();
  const bulkButton = name => bulk.ids['task-bulk-actions'].children.find(button => button.textContent === name);
  await bulkButton('全部重试').click();assert.deepEqual(operations.at(-1),{action:'retry',ids:['failed']});
  await bulkButton('全部删除').click();assert.deepEqual(operations.at(-1),{action:'delete',ids:['failed','confirm'],versions:{failed:8,confirm:5}});
  await bulkButton('全部暂停').click();assert.deepEqual(operations.at(-1),{action:'pause',ids:['running']},'暂停全部任务不能被筛选限制');
  await bulkButton('全部继续').click();assert.deepEqual(operations.at(-1),{action:'resume',ids:['paused']},'继续全部任务不能被筛选限制');
  let finishBatch;
  const pending = fixture({ onBatch: () => new Promise(resolve => { finishBatch = resolve; }) });
  pending.controller.update(tasks);
  const retry = pending.ids['task-bulk-actions'].children.find(button => button.textContent === '全部重试');
  const request = retry.click();
  assert.ok(pending.ids['task-bulk-actions'].children.every(button => button.disabled), '批量操作期间应阻止其他批量操作');
  pending.controller.update(tasks.map(task => task.id === 'running' ? { ...task, completed: 7 } : task));
  assert.equal(retry.disabled, true, '任务进度刷新期间，正在进行的批量操作必须保持禁用');
  await pending.ids['task-bulk-actions'].children.find(button => button.textContent === '全部删除').click();
  pending.ids['task-filters'].children.find(button => button.dataset.filter === 'attention').click();
  assert.equal(retry.disabled, true, '切换筛选期间，正在进行的批量操作必须保持禁用');
  finishBatch(); await request;
  assert.equal(retry.disabled, false, '批量操作结束后可再次操作');
  const normal = fixture();
  assert.equal(normal.application.dataset.taskLayout, 'a');
  normal.controller.update(tasks);
  assert.deepEqual(normal.writes, []);
  normal.ids['task-list'].children[0].querySelector('.record-actions').children.at(-1).click();
  assert.equal(normal.requests(), 0);
  normal.ids['task-query'].value = '山野';
  normal.ids['task-query'].events.input();
  assert.equal(normal.ids['task-detail'].children[1].task.id, 'running', '详情必须跟随可见搜索结果');
  normal.ids['task-query'].value = '';
  normal.ids['task-filters'].children.find(button => button.dataset.filter === 'completed').click();
  assert.equal(normal.ids['task-detail'].children[1].task.id, 'done', '筛选后不能继续显示已隐藏任务');
  const row = normal.ids['task-list'].children[0];
  normal.controller.update(structuredClone(tasks));
  assert.equal(normal.ids['task-list'].children[0], row, '重复轮询保留当前渲染与选择');
  const incremental = fixture(); incremental.controller.update(tasks);
  const first = incremental.ids['task-list'].children[0], second = incremental.ids['task-list'].children[1];
  incremental.controller.update(tasks.map(task => task.id === 'failed' ? { ...task, completed: 3 } : task));
  assert.equal(incremental.ids['task-list'].children[0], first, '另一任务变化时不得重建未变化的卡片');
  assert.notEqual(incremental.ids['task-list'].children[1], second, '任务本身变化时卡片应更新');
  const afterChange = [...incremental.ids['task-list'].children];
  incremental.controller.update([tasks[4], tasks[0], tasks[2]]);
  assert.deepEqual(incremental.ids['task-list'].children, [afterChange[4], afterChange[0], afterChange[2]], '删除及顺序变化应保留未变化的卡片');
  const large = fixture(), many = Array.from({length: 2000}, (_, i) => ({id: String(i), kind:'detail', status:'queued', preview:[]}));
  large.controller.update(many);
  const beforeChange = large.builtCards();
  large.controller.update(many.map(task => task.id === '1000' ? {...task, status:'paused'} : task));
  assert.equal(large.builtCards() - beforeChange, 1, '2000条记录中一条变化时只构建一张卡片');
  let completeDetail;
  const detailFixture = fixture({loadDetail: () => new Promise(resolve => { completeDetail = resolve; })});
  detailFixture.controller.update(tasks);
  detailFixture.ids['task-list'].children[0].querySelector('.record-actions').children.at(-1).click();
  await Promise.resolve();
  assert.equal(typeof completeDetail, 'function', '打开详情必须按需获取完整记录');
  detailFixture.ids['task-dialog-close'].click();
  completeDetail({...tasks[0], preview: [{nickname: '不应显示的迟到详情'}]});
  await Promise.resolve(); await Promise.resolve();
  assert.equal(detailFixture.ids['task-detail-dialog'].open, false, '关闭后迟到的详情不能重新显示');
  const pendingDetails = [];
  const selectedFixture = fixture({loadDetail: id => new Promise(resolve => pendingDetails.push({id, resolve}))});
  selectedFixture.controller.update(tasks);
  assert.equal(pendingDetails.length, 0, '只浏览任务列表时不请求详情');
  selectedFixture.ids['task-list'].children[0].querySelector('.record-actions').children.at(-1).click();
  await Promise.resolve();
  selectedFixture.ids['task-list'].children[1].querySelector('.record-actions').children.at(-1).click();
  await Promise.resolve();
  pendingDetails[0].resolve({...tasks[0], message:'旧详情'});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(selectedFixture.ids['task-dialog-body'].children[0].task.id, 'failed', '前一任务的迟到详情不能覆盖当前选择');
  pendingDetails[1].resolve({...tasks[1], message:'完整详情'});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(selectedFixture.ids['task-dialog-body'].children[0].task.message, '完整详情', '当前任务详情应显示完整数据');
  const pendingChanges = [];
  const clickedChanges = [];
  const changing = fixture({loadDetail: id => new Promise((resolve, reject) => pendingChanges.push({id, resolve, reject})), onTaskAction: task => clickedChanges.push(task.status)});
  changing.controller.update(tasks);
  changing.ids['task-list'].children[0].querySelector('.record-actions').children.at(-1).click();
  await Promise.resolve();
  changing.controller.update(tasks.map(task => task.id === 'running' ? {...task, status:'paused'} : task));
  await Promise.resolve();
  pendingChanges[0].resolve({...tasks[0], status:'downloading'});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(changing.ids['task-dialog-body'].children[0].task.status, 'paused', '状态变化后旧详情不能恢复已过期的按钮');
  pendingChanges[1].reject(new Error('网络中断'));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(changing.ids['task-dialog-body'].children[0].task.status, 'paused', '请求失败后保留当前状态的按钮');
  assert.equal(changing.ids['task-dialog-body'].children.at(-1).textContent, '网络中断', '详情失败应提示用户');
  changing.ids['task-dialog-body'].children[0].querySelector('.record-actions').children[0].click();
  assert.deepEqual(clickedChanges, ['paused'], '断线后按钮闭包必须使用最新状态');
  changing.ids['task-list'].children[0].querySelector('.record-actions').children.at(-1).click();
  await Promise.resolve(); pendingChanges[2].resolve({...tasks[0], status:'paused', message:'已重新读取'});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(changing.ids['task-dialog-body'].children[0].task.message, '已重新读取', '网络恢复后重新打开可加载详情');
  normal.ids['task-query'].value = '不存在'; normal.ids['task-query'].events.input();
  assert.equal(normal.ids['task-detail'].hidden, true);
  assert.equal(fixture({ saved: 'b' }).application.dataset.taskLayout, 'a', '旧B偏好必须回到A');
  assert.equal(fixture({ saved: 'invalid' }).application.dataset.taskLayout, 'a');
  const unavailable = fixture({ readError: true, writeError: true });
  assert.equal(unavailable.application.dataset.taskLayout, 'a');
  assert.equal(unavailable.requests(), 0);
} finally {
  delete globalThis.document; delete globalThis.localStorage; delete globalThis.matchMedia; delete globalThis.fetch;
}

// A rejected request must dismiss private dialogs before the login screen returns.
try {
  for (const status of [401, 403]) {
    const session = fixture({ saved: 'b' });
    session.controller.update(tasks);
    session.ids['task-list'].children[0].querySelector('.record-actions').children.at(-1).click();
    assert.equal(session.ids['task-detail-dialog'].open, true);
    assert.doesNotMatch(html, /\bid\s*=\s*["']setup-code(?:-field)?["']/i, '测试控件应与当前页面对应');
    const inputs = ['access-key', 'script-token', 'cookie', 'confirm-key', 'new-admin-key', 'repeat-admin-key'];
    for (const id of [...inputs, 'connection', 'feed', 'admin-key-form', 'submit-dialog', 'access-eyebrow', 'access-title', 'access-description', 'access-key-label', 'confirm-key-field', 'access-hint', 'connect-button']) session.ids[id] = new Element();
    session.ids.application = session.application;
    session.ids.connection.hidden = true;
    session.ids['submit-dialog'].showModal();
    for (const id of inputs) session.ids[id].value = 'synthetic-private-input';
    session.ids['admin-key-form'].reset = () => { for (const id of ['new-admin-key', 'repeat-admin-key']) session.ids[id].value = ''; };
    const state = { token: 'synthetic-session', generation: 0, navigation: 0, auth: { setup_required: false } };
    const stored = new Map([['library_access_key', state.token]]);
    const context = vm.createContext({
      $: id => session.ids[id], state, switchView, taskView: session.controller, AbortSignal,
      CloudriftCommentEntry: { create: () => ({reset() {}}) }, element: () => new Element(), notice() {},
      document: { querySelectorAll: selector => selector === 'dialog[open]' ? [session.ids['task-detail-dialog'], session.ids['submit-dialog']].filter(dialog => dialog.open) : [] },
      localStorage: { getItem: key => stored.get(key), removeItem: key => stored.delete(key) },
      fetch: async () => ({ ok: false, status, json: async () => ({ detail: '请重新登录' }) })
    });
    vm.runInContext(webSource.slice(webSource.indexOf('  async function api('), webSource.indexOf('  async function initializeConnection(')), context);
    await assert.rejects(vm.runInContext("api('/api/tasks')", context), /请重新登录/);
    if (status === 403) {
      assert.equal(state.token, 'synthetic-session', '403 是权限不足，不能退出当前会话');
      assert.equal(session.ids['task-detail-dialog'].open, true);
      continue;
    }
    for (const id of ['task-detail-dialog', 'submit-dialog']) assert.equal(session.ids[id].open, false, `${status} 后必须关闭 ${id}`);
    for (const id of inputs) assert.equal(session.ids[id].value, '', `${status} 后必须清空 ${id}`);
    assert.equal(state.token, '');
    assert.equal(stored.has('library_access_key'), false);
    assert.equal(session.ids.application.hidden, true);
    assert.equal(session.ids.connection.hidden, false);
    assert.notEqual(session.ids['connect-button'].disabled, true);
    assert.equal(session.ids['task-detail'].children.length, 0);
    assert.equal(session.ids['task-dialog-body'].children.length, 0);
    session.controller.update(tasks);
    assert.equal(session.ids['task-list'].children.length, tasks.length, '重新登录后相同任务仍须正常渲染');
  }
} finally {
  delete globalThis.document; delete globalThis.localStorage; delete globalThis.matchMedia; delete globalThis.fetch;
}

// Exercise the existing action callbacks rather than duplicating their routing rules.
const calls = [];
const cardContext = vm.createContext({
  element: (tag, className, text) => { const node = new Element(tag, text); node.className = className; return node; },
  taskTitle, statusNames: {}, formatDate: () => '刚刚', window: {CloudriftTaskView: view},
  action: (label, callback) => { const node = new Element('button', label); node.invoke = callback; return node; },
  api: async (url, method) => { calls.push({ url, method }); }, loadTasks: async () => {}, notice:()=>{}
});
const cardFunction = webSource.slice(webSource.indexOf('  function taskCard(task)'), webSource.indexOf('  const taskView ='));
assert.ok(cardFunction.startsWith('  function taskCard(task)'));
vm.runInContext(`${casHelper}${cardFunction}\nglobalThis.makeCard = taskCard;`, cardContext);
const quality = cardContext.makeCard({ id: 'quality', status: 'awaiting_confirmation', kind: 'detail', link: 'https://example.test', preview: Array.from({length: 6}, (_, i) => ({id: `${i}`, nickname: `用户${i}`, desc: `作品${i}`, width: 1080, height: 1920})) });
const qualityContent = quality.children[0].children.map(child => child.textContent);
assert.ok(qualityContent.includes('用户4 · 作品4 · 1080 × 1920'), '画质确认列表显示前五条预览');
assert.ok(!qualityContent.includes('用户5 · 作品5 · 1080 × 1920'), '画质确认预览限制仍为五条');
for (const [status, label, suffix] of [['failed', '重试', 'retry'], ['queued', '取消', 'cancel'], ['awaiting_confirmation', '接受此任务原项目优选', 'confirm'], ['awaiting_confirmation', '取消', 'cancel']]) {
  const card = cardContext.makeCard({ id: 'task/a', status, kind: 'detail', link: 'https://www.douyin.com/video/123', preview: [] });
  await card.querySelector('.record-actions').children.find(node => node.textContent === label).invoke();
  assert.deepEqual(calls.at(-1), { url: `/api/tasks/task%2Fa/${suffix}`, method: 'POST' });
}
for (const status of ['downloading', 'queued', 'paused']) {
  const deleting=cardContext.makeCard({id:'remove/a',status,row_version:7,kind:'detail',link:'https://www.douyin.com/video/123',preview:[]});
  await deleting.querySelector('.record-actions').children.find(n=>n.textContent==='删除').invoke();
  assert.deepEqual(calls.at(-1),{url:'/api/tasks/remove%2Fa?expected_version=7',method:'DELETE'});
}
const terminalCard=cardContext.makeCard({id:'terminal',status:'failed',row_version:0,kind:'detail',link:'https://www.douyin.com/video/123',preview:[]});
await terminalCard.querySelector('.record-actions').children.find(n=>n.textContent==='删除').invoke();
assert.deepEqual(calls.at(-1),{url:'/api/tasks/terminal?terminal_only=true&expected_version=0',method:'DELETE'});
const unversioned=cardContext.makeCard({id:'unversioned',status:'failed',kind:'detail',link:'https://www.douyin.com/video/123',preview:[]});
await assert.rejects(unversioned.querySelector('.record-actions').children.find(n=>n.textContent==='删除').invoke(), /版本/);
assert.equal(view.bulkEligible({status:'failed'},'retry'),true);
assert.equal(view.bulkEligible({status:'completed'},'retry'),false);
assert.equal(view.bulkEligible({status:'downloading'},'cancel'),true);
const taskScript = html.indexOf('src="/static/task-view.js?'), appScript = html.indexOf('src="app.js?');
assert.ok(taskScript >= 0 && appScript > taskScript, '任务模块必须走静态目录并先于app初始化');
console.log('Task view checks passed: fixed A, legacy B preference, dialog selection, polling, and shared API actions.');
