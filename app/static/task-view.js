(function () {
  'use strict';
  const ACTIVE = ['queued', 'parsing', 'downloading'];
  const ATTENTION = ['failed', 'interrupted', 'awaiting_confirmation', 'rate_limited'];
  const FILTERS = [['all', '全部任务'], ['active', '进行中'], ['paused', '已暂停'], ['attention', '需处理'], ['completed', '已完成'], ['cancelled', '已取消']];
  function groupMatches(task, filter) {
    return filter === 'all' || (filter === 'active' ? ACTIVE.includes(task.status) : filter === 'attention' ? ATTENTION.includes(task.status) : task.status === filter);
  }
  function filterTasks(tasks, filter, query, title) {
    const search = query.trim().toLocaleLowerCase();
    return tasks.filter(task => groupMatches(task, filter) && [title(task), task.id, ...(task.preview_nicknames || (task.preview || []).map(item => item.nickname || ''))].join(' ').toLocaleLowerCase().includes(search));
  }
  function selectedTask(tasks, id) {
    return tasks.find(task => String(task.id) === String(id)) || tasks.find(task => ATTENTION.includes(task.status)) || tasks[0];
  }
  function taskCounts(tasks) { return Object.fromEntries(FILTERS.map(([filter]) => [filter, tasks.filter(task => groupMatches(task, filter)).length])); }
  function isTerminal(task) {
    return ['completed', 'no_update', 'failed', 'interrupted', 'cancelled'].includes(task.status);
  }
  function bulkEligible(task, action) {
    return action === 'pause' ? ACTIVE.includes(task.status) : action === 'resume' ? task.status === 'paused' : action === 'retry' ? ['failed','interrupted','cancelled'].includes(task.status) : action === 'cancel' ? !['completed','no_update','cancelled'].includes(task.status) : true;
  }
  function create({ application, makeTaskCard, title, onBatch = async () => {}, loadDetail, isActive = () => true }) {
    const byId = id => document.getElementById(id);
    const node = (tag, className, text) => { const result = document.createElement(tag); if (className) result.className = className; if (text !== undefined) result.textContent = String(text); return result; };
    const list = byId('task-list'), detail = byId('task-detail'), dialog = byId('task-detail-dialog'), dialogBody = byId('task-dialog-body');
    const query = byId('task-query'), filters = byId('task-filters'), summary = byId('task-summary');
    const filterButtons = new Map(), summaryButtons = new Map();
    const cards = new Map();
    let tasks = [], filter = 'all', selected = null, lastData = null, batching = false, detailSerial = 0, detailSignature = null;
    const bulkButtons = new Map();
    if (byId('task-bulk-actions')) for (const [value,label] of [['pause','全部暂停'],['resume','全部继续'],['retry','全部重试'],['cancel','全部取消'],['delete','全部删除']]) {
      const button=node('button','secondary',label);button.type='button';
      button.title=['pause','resume'].includes(value)?'对全部符合状态的任务生效，不受当前筛选影响':'仅处理当前筛选和搜索结果；删除只移除任务记录，保留媒体文件';
      button.addEventListener('click',async()=>{
        if (batching) return;
        const selection=['pause','resume'].includes(value)?tasks:filterTasks(tasks,filter,query.value,title);
        const ids=selection.filter(task=>bulkEligible(task,value)).map(task=>task.id);
        const expectedVersions=value==='delete'?Object.fromEntries(selection.map(task=>[task.id,task.row_version])):undefined;
        batching=true;render();try{await onBatch(value,ids,expectedVersions);}finally{batching=false;render();}
      });byId('task-bulk-actions').append(button);bulkButtons.set(value,button);
    }
    application.dataset.taskLayout = 'a';
    for (const [value, label] of FILTERS) {
      const button = node('button', 'task-filter'); button.type = 'button'; button.dataset.filter = value;
      button.append(node('span', '', label), node('span', 'task-filter-count', '0'));
      button.addEventListener('click', () => { filter = value; render(); }); filters.append(button); filterButtons.set(value, button);
    }
    for (const [value, label, help] of [['active', '进行中', '下载与排队'], ['attention', '需要处理', '重试、确认或处理限流'], ['completed', '完整保存', '已进入作品库']]) {
      const button = node('button', 'task-summary-item'); button.type = 'button';
      button.append(node('span', '', label), node('strong', '', '0'), node('small', '', help));
      button.addEventListener('click', () => { filter = value; render(); }); summary.append(button); summaryButtons.set(value, button);
    }
    summary.append(byId('open-submit'));
    query.addEventListener('input', render);
    byId('task-dialog-close').addEventListener('click', () => dialog.close());
    dialog.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
    function detailedCard(task) {
      const card = makeTaskCard(task); card.classList.add('task-detailed-card'); card.dataset.status = task.status;
      const mark = node('span', 'task-letter', title(task).slice(0, 1)); mark.setAttribute('aria-hidden', 'true'); card.prepend(mark); return card;
    }
    function showDetail(task, openDialog) {
      if (!task) { detailSerial++; detailSignature = null; detail.replaceChildren(); detail.hidden = true; if (dialog.open) dialog.close(); return; }
      const signature = JSON.stringify(task);
      if (!openDialog && String(selected) === String(task.id) && detailSignature === signature) return;
      detailSignature = signature;
      selected = task.id; detail.hidden = true;
      detail.replaceChildren(node('p', 'task-detail-label', '任务详情'), detailedCard(task));
      if (openDialog || dialog.open) {
        dialogBody.replaceChildren(detailedCard(task));
        if (!dialog.open) dialog.showModal();
        if (loadDetail) {
          const serial = ++detailSerial, current = () => serial === detailSerial && dialog.open && isActive() && String(selected) === String(task.id);
          Promise.resolve().then(() => loadDetail(task.id)).then(full => {
            if (current()) dialogBody.replaceChildren(detailedCard(full));
          }).catch(error => {
            if (current()) dialogBody.append(node('p', 'error', error.message || '读取详情失败，请稍后重试。'));
          });
        }
      }
    }
    function render() {
      const counts = taskCounts(tasks), visible = filterTasks(tasks, filter, query.value, title);
      for(const [value,button] of bulkButtons)button.disabled=batching||!(['pause','resume'].includes(value)?tasks:visible).some(task=>bulkEligible(task,value));
      for (const [value, button] of filterButtons) { button.setAttribute('aria-pressed', String(filter === value)); button.lastElementChild.textContent = counts[value]; }
      for (const [value, button] of summaryButtons) button.querySelector('strong').textContent = String(counts[value]).padStart(2, '0');
      byId('task-result-count').textContent = `${visible.length} 个任务`;
      const chosen = selectedTask(visible, selected);
      if (!visible.length) {
        cards.clear(); list.replaceChildren();
        const empty = node('div', 'empty task-empty'), filtered = Boolean(query.value.trim() || filter !== 'all');
        empty.append(node('span', 'empty-symbol', '↓'), node('strong', '', filtered ? '没有匹配的任务' : '还没有下载任务'), node('p', '', filtered ? '换个关键词，或查看全部任务。' : '添加作品链接，或在抖音网页点击抖音收藏库助手发送。'));
        const button = node('button', 'secondary', filtered ? '查看全部任务' : '添加下载'); button.type = 'button';
        button.addEventListener('click', () => { if (filtered) { filter = 'all'; query.value = ''; render(); } else byId('open-submit').click(); });
        empty.append(button); list.append(empty);
      }
      const desired = [];
      for (const task of visible) {
        const key = String(task.id), signature = JSON.stringify(task); let entry = cards.get(key);
        if (!entry || entry.signature !== signature) {
          const card = detailedCard(task), button = node('button', 'secondary task-open-detail', '查看详情 →'); button.type = 'button';
          button.addEventListener('click', () => showDetail(task, true)); card.querySelector('.record-actions').append(button);
          if (entry?.card.parentNode === list) entry.card.replaceWith(card);
          entry = { card, signature }; cards.set(key, entry);
        }
        desired.push(entry.card);
      }
      if (visible.length) {
        const keep = new Set(desired);
        for (const child of [...list.children]) if (!keep.has(child)) child.remove();
        for (const [index, card] of desired.entries()) if (list.children[index] !== card) list.insertBefore(card, list.children[index] || null);
        const keys = new Set(visible.map(task => String(task.id)));
        for (const key of cards.keys()) if (!keys.has(key)) cards.delete(key);
      }
      if (dialog.open) showDetail(chosen, false);
      detail.hidden = true;
    }
    return {
      update(nextTasks) {
        if (!Array.isArray(nextTasks)) throw new Error('任务列表格式不正确，请刷新重试。');
        const data = JSON.stringify(nextTasks); if (data === lastData) return;
        lastData = data; tasks = nextTasks; render();
      }
    };
  }
  const exports = { groupMatches, filterTasks, selectedTask, taskCounts, bulkEligible, isTerminal, create };
  if (typeof module !== 'undefined' && module.exports) module.exports = exports;
  else window.CloudriftTaskView = exports;
})();
