(function () {
  'use strict';
  function mediaURL(path, origin) {
    const url = new URL(path, origin);
    if (url.origin !== new URL(origin).origin || !/^\/api\/(media|comment-assets)\//.test(url.pathname) || url.searchParams.has('token')) throw new Error('媒体地址不属于此网站');
    return url.href;
  }
  function switchView(view, videos) {
    for (const video of videos) {video.playbackWarm=false;video.cancelPreparation?.();if(video.getAttribute)releasePlayback(video);else playVisible(video,false);}
    return ['library', 'favorites', 'tasks', 'authors', 'history', 'settings'].includes(view) ? view : 'library';
  }
  function moveGallery(index, change, count) { return Math.max(0, Math.min(Math.max(0, count - 1), index + change)); }
  function isVideoFile(file) { return /\.(mp4|webm|mov|m4v|mkv)(?:$|\?)/i.test(file.name || file.url || ''); }
  function authorInitial(name) { return Array.from((name || 'C').replace(/^@/, ''))[0] || 'C'; }
  function taskTitle(task) { const item=task.preview?.[0]; return task.kind==='author' ? item?.nickname || '正在识别博主' : item?.desc || (item?.nickname ? `${item.nickname}的作品` : '正在识别作品'); }
  function playVisible(video,active) { const wasActive=video.playbackActive;video.playbackActive=active;if(!active){video.pause();return;}if(video.userPaused)return;if(video.preparePlayback&&!video.playbackReady)return video.preparePlayback();if(wasActive&&!video.paused)return;video.preload='auto';return video.play().catch(()=>video.onAutoplayBlocked?.()); }
  function applySound(videos,muted) { for(const video of videos)video.muted=muted; }
  function preloadVideos(cards,index) { return cards.slice(index+1,index+3).map(card=>card.querySelector('video')).filter(Boolean); }
  function releasePlayback(video) { video.playbackWarm=false;playVisible(video,false);video.cancelPreparation?.();if(video.getAttribute('src')){video.removeAttribute('src');video.load();video.playbackReady=false;} }
  function keyError(key, repeat) {
    if (key.length < 6 || key.length > 20 || /[^!-~]/.test(key) ||
        !/[A-Z]/.test(key) || !/[a-z]/.test(key) || !/[^A-Za-z0-9]/.test(key)) return '管理员密钥需 6–20 位，至少包含一个大写英文字母、一个小写英文字母和一个特殊符号（英文标点），数字可选，不含空白。';
    return key === repeat ? '' : '两次输入的密钥不一致，请再检查一下。';
  }
  function createCommentsPanel({ document, element, api, binary, objectURL, formatDate, commentEntry = null, openSettings = null, openWindow = typeof globalThis.open === 'function' ? globalThis.open.bind(globalThis) : null }) {
    let active = null, generation = 0, timer = 0, urls = []; const browserJobs = new Map();
    function releaseImages() { for (const url of urls) objectURL.revokeObjectURL(url); urls = []; }
    const path = id => `/api/works/${encodeURIComponent(id)}/comments`;
    const button = (text, fn) => { const node = element('button', 'secondary', text); node.type = 'button'; node.addEventListener('click', fn); return node; };
    function close(focus = false) {
      generation++; clearTimeout(timer); timer = 0;
      releaseImages();
      if (active) { const previous = active; active = null; previous.panel.remove(); previous.trigger.setAttribute('aria-expanded', 'false'); if (focus) previous.trigger.focus(); }
    }
    function isOpenFor(card) { return Boolean(active && active.card === card); }
    function open(work, card, trigger) {
      close(); const serial = generation, current = () => active && active.serial === serial;
      const panel = element('section', 'comments-panel'); panel.setAttribute('role', 'region'); panel.setAttribute('aria-label', '离线评论'); panel.tabIndex = -1;
      const header = element('div', 'comments-header'), title = element('h2', '', '离线评论');
      const dismiss = button('×', () => close(true)); dismiss.setAttribute('aria-label', '关闭评论'); header.append(title, dismiss);
      const summary = element('p', 'comments-summary'), explanation = element('p', 'hint', '评论为本地累计保存，可能需要分次保存；打开面板不会自动采集。');
      const statusMessage = element('p', 'hint'); statusMessage.setAttribute('role', 'status'); statusMessage.setAttribute('aria-live', 'polite');
      const accountHint = element('p', 'hint');
      const channelBar = element('div', 'comment-channel-bar'), channelName = element('span', 'hint', '正在读取评论通道…');
      if (commentEntry) channelBar.append(channelName, button('通道设置', () => openSettings?.()));
      const source = element('select'); source.setAttribute('aria-label', '评论保存来源');
      for (const [value, label] of [['secondary', '小号浏览器'], ['primary-browser', '大号浏览器（仅本次）'], ['primary-core', '后台大号（仅本次）']]) { const option = element('option', '', label); option.value = value; source.append(option); }
      source.value = 'secondary';
      const controls = element('div', 'comments-actions'), exports = element('div', 'comments-actions'), list = element('div', 'comments-list');
      const more = button('加载更多评论', () => loadPage(active.retryReset)); more.hidden = true;
      panel.append(header, summary, explanation, channelBar, controls, statusMessage, accountHint, exports, list, more);
      panel.addEventListener('keydown', event => { if (event.key === 'Escape') { event.preventDefault(); close(true); } event.stopPropagation(); });
      active = { serial, card, trigger, panel, offset: 0, canSave: false, busy: false, state: null, accounts: null, pageSerial: 0, renderedSerial: 0, pageLoading: false, retryReset: false, revision: 0 };
      card.append(panel); trigger.setAttribute('aria-expanded', 'true'); panel.focus();
      const localPath = path(work.id); let exporting = false;
      function report(error) { if (current()) statusMessage.textContent = error?.message || '操作失败，请重试。'; }
      const allowed = () => Boolean(active.accounts && !active.accounts.paused && active.accounts.primary?.bound && active.accounts.secondary?.bound);
      const selection = (action, chosen) => ({ action, account_role: chosen === 'secondary' ? 'secondary' : 'primary', allow_primary: chosen !== 'secondary' });
      async function startSelected(action) {
        if (!current() || active.busy) return;
        if (commentEntry) {
          active.busy = true;
          try {
            const chosen = await commentEntry.selection('当前作品');
            if (!current()) return;
            active.busy = false;
            if (!chosen) return;
            source.value = chosen;
            channelName.textContent = chosen === 'primary-core' ? '当前通道：软件自带' : '当前通道：浏览器补全';
          } catch (error) { if (current()) active.busy = false; report(error); return; }
        }
        return source.value === 'primary-core' ? operation(action) : browserOperation(action);
      }
      async function operation(action) {
        if (!current() || active.busy || !active.canSave || !allowed() || source.value !== 'primary-core') return;
        const chosen = source.value; source.value = 'secondary';
        active.busy = true; active.revision++; active.pageSerial++; active.pageLoading = false;
        try { await api(localPath, 'POST', selection(action, chosen)); if (current()) await loadPage(true); }
        catch (error) { if (current() && active.state) paintStatus(active.state, active.canSave); report(error); }
        finally { if (current()) { active.busy = false; if (!active.pageLoading) more.disabled = false; } }
      }
      async function browserOperation(action) {
        if (!current() || active.busy || !active.canSave || !allowed() || source.value === 'primary-core' || ['queued', 'running', 'browser'].includes(active.state?.operation)) return;
        const chosen = source.value; source.value = 'secondary';
        let tab = null;
        try { tab = openWindow?.('about:blank', '_blank') || null; if (tab) tab.opener = null; } catch { tab = null; }
        active.busy = true; active.revision++; active.pageSerial++; active.pageLoading = false;
        try {
          const result = await api(`${localPath}/browser`, 'POST', selection(action, chosen));
          if (!/^\d{19}$/.test(result.work_id || '') || !/^[a-f0-9]{32}$/.test(result.token || '')) throw new Error('补抓任务返回异常，请停止保存后重试。');
          const job = { url: `https://www.douyin.com/video/${result.work_id}#library-comments=${result.token}`, tab, blocked: !tab };
          browserJobs.set(work.id, job);
          if (tab) { try { if (tab.closed) job.blocked = true; else tab.location.href = job.url; } catch { job.blocked = true; } }
          if (current()) await loadPage(true);
        } catch (error) {
          try { tab?.close(); } catch {}
          if (current()) { if (active.state) paintStatus(active.state, active.canSave); report(error); }
        } finally { if (current()) { active.busy = false; if (!active.pageLoading) more.disabled = false; } }
      }
      async function cancel() {
        if (!current() || active.busy) return;
        active.busy = true; active.revision++; active.pageSerial++; active.pageLoading = false;
        try { await api(`${localPath}/cancel`, 'POST'); if (current()) await loadPage(true); }
        catch (error) { if (current() && active.state) paintStatus(active.state, active.canSave); report(error); }
        finally { if (current()) { active.busy = false; if (!active.pageLoading) more.disabled = false; } }
      }
      async function exportData(format) {
        if (exporting) return;
        exporting = true; for (const node of exports.children) node.disabled = true;
        try {
          const data = await binary(`${localPath}/export?format=${format}`); if (!current()) return;
          const url = objectURL.createObjectURL(data);
          const link = element('a'); link.href = url; link.download = `comments-${work.id}.${format}`; document.body.append(link); link.click(); link.remove();
          const revokeTimer = setTimeout(() => objectURL.revokeObjectURL(url), 60000); revokeTimer?.unref?.();
        } catch (error) { report(error); }
        finally { exporting = false; if (current()) for (const node of exports.children) node.disabled = false; }
      }
      function paintStatus(status, canSave) {
        if (!current()) return;
        active.canSave = Boolean(canSave); active.state = status;
        const total = Number(status.total) || 0, replies = Number(status.replies) || 0;
        const integrity = status.integrity === 'finished-visible' ? '本次可见内容已遍历' : status.integrity === 'partial' ? '部分保存' : '尚未保存';
        summary.textContent = `已保存 ${total} 条评论 · 其中回复 ${replies} 条 · ${integrity}${status.saved_at ? ` · 保存于 ${formatDate(status.saved_at)}` : ''}${status.platform_total != null ? ` · 平台报告数量 ${status.platform_total}` : ''}`;
        const operations = { queued: '等待保存', running: '正在保存', browser: '正在浏览器补抓，请在抖音页打开评论区，验证码需手动处理；需助手 1.13.0', stopped: '已停止', failed: '保存失败', interrupted: '保存中断', finished: '本次保存结束', unsaved: '尚未保存评论' };
        const role = status.account_role === 'primary' ? '大号' : status.account_role === 'secondary' ? '小号' : '';
        statusMessage.textContent = `${operations[status.operation] || '状态未知'}${role ? ` · ${role}` : ''}${status.reason ? ` · ${status.reason}` : ''}${status.queue_paused ? ' · 评论队列已暂停' : ''}${!canSave ? ' · 暂时无法识别原作品，不能保存评论' : ''}`;
        accountHint.textContent = !active.accounts ? '正在读取评论账号设置…' : active.accounts.paused ? `评论已暂停，请到设置处理${active.accounts.reason ? `：${active.accounts.reason}` : ''}` : !active.accounts.primary?.bound || !active.accounts.secondary?.bound ? '请先到设置绑定大号和小号。' : '';
        controls.replaceChildren(); exports.replaceChildren();
        if (['queued', 'running', 'browser'].includes(status.operation)) {
          controls.append(button('停止保存', cancel));
          if (status.operation === 'browser') {
            const job = browserJobs.get(work.id);
            if (job) {
              const link = element('a', 'secondary', '打开抖音继续补抓 ↗'); link.href = job.url; link.target = '_blank'; link.rel = 'noopener noreferrer'; controls.append(link);
              if (job.blocked || job.tab?.closed) statusMessage.textContent += ' · 浏览器阻止或关闭了页面，请点击链接继续；请确认助手已安装并连接本网站。';
              else statusMessage.textContent += ' · 若没有进度，请确认助手已安装并连接本网站，或点击链接重新打开。';
            } else statusMessage.textContent += ' · 请回到已打开的抖音页；如无法继续，请停止保存后重新开始。';
          }
        }
        else if (canSave) {
          browserJobs.delete(work.id);
          const action = status.integrity === 'partial' || ['failed','interrupted','stopped'].includes(status.operation) ? 'continue' : status.integrity === 'unsaved' ? 'save' : 'update';
          const label = status.operation === 'failed' ? '重试' : action === 'save' ? '保存评论' : action === 'continue' ? '继续保存' : '更新评论';
          if (!commentEntry) controls.append(source);
          const roleLabel = source.value === 'secondary' ? '小号浏览器' : source.value === 'primary-browser' ? '大号浏览器' : '后台大号';
          const start = button(commentEntry ? '加载更新' : `${roleLabel}：${label}`, () => startSelected(commentEntry ? 'update' : action)); start.disabled = !allowed(); start.className = commentEntry ? 'primary' : 'secondary'; controls.append(start);
          if (commentEntry && action === 'continue') { const resume = button('继续补全', () => startSelected('continue')); resume.disabled = !allowed(); controls.append(resume); }
          if (commentEntry) {
            const advanced = element('details', 'comment-account-override'); advanced.append(element('summary', 'hint', '其他账号（仅本次）'));
            const primaryBrowser = button('本次用大号浏览器', () => { source.value = 'primary-browser'; return browserOperation('update'); }); primaryBrowser.disabled = !allowed(); advanced.append(primaryBrowser); controls.append(advanced);
          }
          if (!commentEntry && status.operation === 'failed') { const rescan = button(`从头重新扫描（${roleLabel}）`, () => startSelected('update')); rescan.disabled = !allowed(); rescan.title = '从头读取并保留已有评论'; controls.append(rescan); }
        }
        else if (commentEntry) { const unavailable = button('加载更新', () => {}); unavailable.disabled = true; controls.append(unavailable); }
        if (status.integrity !== 'unsaved' || total) for (const format of ['json', 'csv', 'zip']) { const exportButton = button(format === 'zip' ? '导出含图片 ZIP' : `导出 ${format.toUpperCase()}`, () => exportData(format)); exportButton.disabled = exporting; exports.append(exportButton); }
        clearTimeout(timer);
        if (['queued', 'running', 'browser'].includes(status.operation)) timer = setTimeout(poll, 5000);
      }
      async function poll() {
        const revision = active.revision;
        try {
          const result = await api(`${localPath}?offset=0&limit=50&root_id=`); if (!current() || revision !== active.revision) return;
          const wasActive = ['queued', 'running', 'browser'].includes(active.state?.operation);
          paintStatus(result.status, result.can_save);
          if (wasActive && !['queued', 'running', 'browser'].includes(result.status.operation)) await loadPage(true);
        } catch (error) { report(error); if (current()) timer = setTimeout(poll, 10000); }
      }
      function renderComment(item, parent, isReply = false) {
        const renderedSerial = active.renderedSerial, currentPage = () => current() && renderedSerial === active.renderedSerial;
        const row = element('article', 'comment-row'), text = element('p', 'comment-text', item.text || ''), meta = element('p', 'hint', `${item.nickname || '未知用户'}${item.reply_to_user ? ` 回复 ${item.reply_to_user}` : ''} · ${formatDate(item.created_at)} · ${Number(item.likes) || 0} 赞`);
        row.append(meta, text);
        if (item.reply_target_missing) row.append(element('p', 'hint', '上级评论未保存'));
        for (const attachment of item.attachments || []) {
          if (attachment.status !== 'saved') { row.append(element('p', 'hint', `图片未保存${attachment.error ? `：${attachment.error}` : ''}`)); continue; }
          const placeholder = element('span', 'hint', '正在读取本地图片…'); row.append(placeholder);
          const payload = {kind:'comment-asset', work_id:work.id, index:attachment.id};
          const loadImage = async () => {
            let info = attachment, refreshed = false;
            if (!info.url || (info.expires_at && info.expires_at * 1000 <= Date.now() + 30000)) {
              info = await api('/api/media/sign', 'POST', payload); refreshed = true;
            }
            try { return await binary(info.url, true); }
            catch (error) {
              if (refreshed || error.status !== 401 || !currentPage()) throw error;
              return binary((await api('/api/media/sign', 'POST', payload)).url, true);
            }
          };
          loadImage().then(blob => {
            if (!currentPage()) return; const url = objectURL.createObjectURL(blob); urls.push(url);
            const image = element('img', 'comment-image'); image.alt = attachment.kind === 'sticker' ? '评论图片表情' : '评论图片'; image.src = url; image.loading = 'lazy'; placeholder.replaceChildren(image);
          }).catch(() => { if (currentPage()) placeholder.textContent = '本地图片无法读取'; });
        }
        if (!isReply && item.reply_count > 0) {
          const replies = element('div', 'comment-replies'); let offset = 0, loading = false;
          const show = button(`查看 ${item.reply_count} 条回复`, async () => {
            if (loading || !currentPage()) return; loading = true; show.disabled = true;
            try {
              const result = await api(`${localPath}?offset=${offset}&limit=50&root_id=${encodeURIComponent(item.id)}`); if (!currentPage()) return;
              for (const reply of result.items) renderComment(reply, replies, true);
              offset = result.next_offset; if (offset == null) show.remove(); else show.textContent = '加载更多回复';
            } catch (error) { if (currentPage()) report(error); } finally { loading = false; show.disabled = false; }
          }); row.append(show, replies);
        }
        parent.append(row);
      }
      async function loadPage(reset) {
        if (!current() || (!reset && active.pageLoading)) return;
        const pageSerial = reset ? ++active.pageSerial : active.pageSerial, revision = active.revision;
        active.pageLoading = true;
        const offset = reset ? 0 : active.offset;
        more.disabled = true;
        try {
          const result = await api(`${localPath}?offset=${offset}&limit=50&root_id=`); if (!current() || pageSerial !== active.pageSerial || revision !== active.revision) return;
          if (reset) { active.renderedSerial++; releaseImages(); list.replaceChildren(); }
          paintStatus(result.status, result.can_save);
          for (const item of result.items) renderComment(item, list);
          active.offset = result.next_offset; active.retryReset = false; more.textContent = '加载更多评论'; more.hidden = result.next_offset == null;
          if (reset && !result.items.length) {
            const text = result.status.integrity === 'finished-visible' && result.status.operation === 'finished' ? '本次没有可见评论。' : '还没有本地评论内容。';
            list.append(element('p', 'hint', text));
          }
        } catch (error) { if (current() && pageSerial === active.pageSerial && revision === active.revision) { report(error); active.retryReset = reset; more.textContent = '重试读取评论'; more.hidden = false; } }
        finally { if (current() && pageSerial === active.pageSerial && revision === active.revision) { active.pageLoading = false; more.disabled = false; } }
      }
      source.addEventListener('change', () => { if (current() && active.state) paintStatus(active.state, active.canSave); });
      loadPage(true);
      if (commentEntry) commentEntry.readChannel().then(value => { if (current()) channelName.textContent = value.channel === 'core' ? '当前通道：软件自带' : '当前通道：浏览器补全'; }).catch(error => { if (current()) channelName.textContent = error.message; });
      api('/api/comment-accounts').then(accounts => { if (current()) { active.accounts = accounts; if (active.state) paintStatus(active.state, active.canSave); } }).catch(() => { if (current()) accountHint.textContent = '无法读取评论账号设置，请到设置重试。'; });
    }
    return { open, close, isOpenFor };
  }
  function createCommentAccountSettings({ nodes, api }) {
    let generation = 0, accounts = null, busy = false;
    function paint() {
      nodes.primary.textContent = accounts?.primary?.bound ? '大号：已使用视频下载账号' : `大号：${accounts?.primary?.reason || '正在读取视频下载账号…'}`;
      nodes.secondary.textContent = `小号：${accounts?.secondary?.bound ? '已绑定' : '未绑定'}`;
      nodes.state.textContent = !accounts ? '正在读取评论账号设置…' : accounts.paused ? `评论已暂停${accounts.reason ? `：${accounts.reason}` : ''}` : '评论未暂停';
      nodes.bindPrimary.disabled = busy || !accounts;
      nodes.cookie.disabled = busy;
      nodes.bindSecondary.disabled = busy || !accounts?.can_bind_secondary || !nodes.cookie.value.trim();
      nodes.resume.disabled = busy || !accounts?.paused || !accounts?.primary?.bound || !accounts?.secondary?.bound;
      nodes.pause.disabled = busy || !accounts || accounts.paused;
    }
    async function refresh() { const run = generation, value = await api('/api/comment-accounts'); if (run === generation) { accounts = value; paint(); } }
    function reset() { generation++; accounts = null; busy = false; nodes.cookie.value = ''; nodes.message.textContent = ''; paint(); }
    async function bind() {
      if (busy || !accounts?.can_bind_secondary) return;
      let cookie = nodes.cookie.value.trim();
      nodes.cookie.value = '';
      if (!cookie || cookie.length > 30000) { nodes.message.textContent = '请粘贴完整的小号 Cookie（最多 30000 字符）。'; paint(); return; }
      const run = ++generation; busy = true; paint(); nodes.message.textContent = '正在识别并绑定小号…';
      try {
        const result = await api('/api/comment-accounts/secondary-cookie', 'POST', { cookie });
        if (run !== generation) return;
        if (result?.secondary?.bound !== true) throw new Error('网站未确认小号绑定，请刷新账号状态查看。');
        accounts = result;
        nodes.message.textContent = '小号绑定成功。评论仍保持暂停，确认后可手动解除；浏览器补抓请登录这个小号。';
      } catch (error) { if (run === generation) nodes.message.textContent = error.message || '小号绑定失败，请重新粘贴 Cookie。'; }
      finally { cookie = ''; if (run === generation) { busy = false; paint(); } }
    }
    async function changePause(resume) {
      if (busy || !accounts || (resume && (!accounts.paused || !accounts.primary?.bound || !accounts.secondary?.bound))) return;
      const run = generation; busy = true; paint();
      try { await api(`/api/comment-accounts/${resume ? 'resume' : 'pause'}`, 'POST', resume ? { acknowledge: true } : {}); if (run === generation) { nodes.message.textContent = resume ? '已解除暂停，不会自动开始采集。' : '评论已暂停。'; await refresh(); } }
      catch (error) { if (run === generation) nodes.message.textContent = error.message || '操作失败，请重试。'; }
      finally { if (run === generation) { busy = false; paint(); } }
    }
    nodes.bindPrimary.addEventListener('click', async () => { if (busy) return; try { await refresh(); nodes.message.textContent = accounts.primary?.bound ? '大号已使用当前视频下载账号。' : accounts.primary?.reason || '请先更新下载设置中的 Cookie。'; } catch (error) { nodes.message.textContent = error.message || '读取账号状态失败，请重试。'; } });
    nodes.bindSecondary.addEventListener('click', bind);
    nodes.cookie.addEventListener('input', paint);
    nodes.cookie.addEventListener('keydown', event => { if (event.key === 'Enter') { event.preventDefault(); bind(); } });
    nodes.resume.addEventListener('click', () => changePause(true));
    nodes.pause.addEventListener('click', () => changePause(false));
    paint(); return { refresh, reset };
  }
  if (typeof module !== 'undefined' && module.exports) { module.exports = { mediaURL, switchView, moveGallery, isVideoFile, authorInitial, keyError, taskTitle, playVisible, applySound, releasePlayback, preloadVideos, createCommentsPanel, createCommentAccountSettings }; return; }
  const $ = id => document.getElementById(id);
  if (location.protocol === 'file:') { $('connect-form').hidden = true; $('local-preview').hidden = false; return; }
  const state = { token: localStorage.getItem('library_access_key') || '', muted:false, favoriteKind:'works', auth: null, view: 'library', items: [], generation: 0, authorsGeneration: 0, navigation: 0, busy: false, cookieSyncGeneration:0 };
  const frequencies={once:'不订阅',three_days:'每3天更新',weekly:'每7天更新',monthly:'每月更新',quarterly:'每季度更新',yearly:'每年更新'};
  const frequencyValues={1440:'three_days',4320:'three_days',10080:'weekly',43200:'monthly',129600:'quarterly',525600:'yearly'};
  const statusNames = { queued: '已排队', paused:'已暂停', parsing: '正在解析', awaiting_confirmation: '等待确认', rate_limited: '因限流或验证暂停', downloading: '正在下载', completed: '完整保存', no_update: '无新增下载', failed: '失败', interrupted: '已中断', cancelled: '已取消' };
  const titles = { library: ['作品库', 'FOR YOU'], favorites:['收藏','SAVED WORKS'], tasks: ['下载', 'DOWNLOADS'], authors: ['订阅', 'CREATORS'], history: ['历史', 'HISTORY'], settings: ['设置', 'LIBRARY SETTINGS'] };
  function element(tag, className, text) { const node = document.createElement(tag); if (className) node.className = className; if (text !== undefined) node.textContent = String(text); return node; }
  function notice(message, error = false) { $('notice').textContent = message; $('notice').className = `notice${error ? ' error' : ''}`; $('notice').hidden = !message; }
  function formatDate(value) {
    if (!value) return '暂无';
    const date = new Date(typeof value === 'number' ? (value < 1e12 ? value * 1000 : value) : value);
    return Number.isNaN(date.getTime()) ? '暂无' : date.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
  }
  async function api(path, method = 'GET', body, signal, extraHeaders = {}) {
    const token=state.token;
    const timeout = AbortSignal.timeout(60000);
    let response;
    try { response = await fetch(path, { method, headers: { ...(token ? { Authorization: `Bearer ${token}` } : {}), ...extraHeaders, ...(body === undefined ? {} : { 'Content-Type': 'application/json' }) }, body: body === undefined ? undefined : JSON.stringify(body), cache: 'no-store', signal: signal ? AbortSignal.any([timeout, signal]) : timeout }); }
    catch (error) { signal?.throwIfAborted(); throw new Error(error.name === 'TimeoutError' ? '请求超时，请刷新查看结果，避免重复提交。' : '无法连接网站，请检查 NAS 和网络连接。'); }
    if(response.status===204)return null;
    let data; try { data = await response.json(); } catch { signal?.throwIfAborted(); throw new Error('网站返回了无法识别的内容，请检查服务状态。'); }
    signal?.throwIfAborted();
    if (!response.ok) {
      if (response.status === 401 && token && token===state.token && path !== '/api/auth/setup') disconnect();
      throw new Error(typeof data.detail === 'string' ? data.detail : `请求失败（${response.status}），请检查输入或服务状态。`);
    }
    return data;
  }
  function empty(container, title, description) {
    const block = element('div', 'empty'); block.append(element('span', 'empty-symbol', '▧'), element('strong', '', title), element('p', '', description)); container.append(block);
  }
  state.commentAccounts = $('comment-account-primary') ? createCommentAccountSettings({ api, nodes: {
    primary: $('comment-account-primary'), secondary: $('comment-account-secondary'), state: $('comment-account-state'),
    bindPrimary: $('comment-bind-primary'), bindSecondary: $('comment-bind-secondary'), pause: $('comment-pause'), resume: $('comment-resume'),
    message: $('comment-account-message'), cookie: $('comment-secondary-cookie')
  } }) : null;
  state.commentEntry = globalThis.CloudriftCommentEntry.create({ api, document, element, notice });
  function action(text, operation, primary = false) {
    const button = element('button', primary ? 'primary' : 'secondary', text); button.type = 'button';
    button.addEventListener('click', async () => { button.disabled = true; try { await operation(); } catch (error) { notice(error.message, true); } finally { button.disabled = false; } }); return button;
  }
  function disconnect() {
    state.authEpoch = (state.authEpoch || 0) + 1;
    if ($('reveal-token')) $('reveal-token').disabled = true;
    state.librarySession?.cancel();
    state.comments?.close();
    state.commentAccounts?.reset();
    state.commentEntry?.reset();
    state.cookieSyncGeneration=(state.cookieSyncGeneration||0)+1;
    const syncButton=$('cookie-sync-button'),syncLink=$('cookie-sync-link'),syncStatus=$('cookie-sync-status');if(syncButton)syncButton.disabled=false;if(syncLink)syncLink.hidden=true;if(syncStatus)syncStatus.hidden=true;
    switchView('library', document.querySelectorAll('video'));
    if (localStorage.getItem('library_access_key') === state.token) localStorage.removeItem('library_access_key');
    state.token = ''; state.generation++; state.navigation++;
    $('application').hidden = true; $('connection').hidden = false;
    $('access-key').value = ''; $('script-token').value = ''; $('cookie').value = ''; $('feed').replaceChildren(); $('history-list')?.replaceChildren();
    $('confirm-key').value = ''; $('admin-key-form').reset();
    taskView.update([]);
    for (const id of ['task-detail', 'task-dialog-body']) $(id).replaceChildren();
    for (const dialog of document.querySelectorAll('dialog[open]')) dialog.close();
    connectionMode();
  }
  function connectionMode() {
    const setup = Boolean(state.auth?.setup_required);
    $('access-eyebrow').textContent = setup ? 'MAKE IT YOURS' : 'WELCOME BACK';
    $('access-title').textContent = setup ? '先设一把自己的密钥' : '进入抖音收藏库';
    $('access-description').textContent = setup ? '首次设置后，你就是这间媒体库的管理员。' : '登录抖音收藏库，继续上次没看完的喜欢。';
    $('access-key-label').textContent = setup ? '设置管理员密钥' : '管理员密钥';
    $('access-key').autocomplete = setup ? 'new-password' : 'current-password';
    $('access-key').minLength = setup ? 6 : 1;
    $('access-key').maxLength = setup ? 20 : 128;
    $('access-key').placeholder = setup ? '6–20 位' : '输入你设置的管理员密钥';
    $('confirm-key-field').hidden = !setup; $('confirm-key').required = setup;
    $('access-hint').textContent = setup ? '管理员密钥需 6–20 位，至少包含一个大写英文字母、一个小写英文字母和一个特殊符号（英文标点），数字可选，不含空白。' : '仅在自己的设备上登录。密钥会保存在当前浏览器。';
    $('connect-button').textContent = setup ? '设置密钥，进入媒体库 ↗' : '进入媒体库 ↗';
  }
  async function initializeConnection() {
    $('connect-button').disabled = true;
    try {
      if (state.token) {
        try {
          const session = await api('/api/auth/session');
          if (!session.setup_required) return await connect(undefined, session);
        } catch (error) {
          if (state.token) throw error;
        }
      }
      state.auth = await api('/api/auth');
      connectionMode(); $('connect-message').textContent = '';
    } catch (error) { $('connect-message').textContent = error.message; $('connect-button').textContent = '重新连接 ↗'; }
    finally { $('connect-button').disabled = false; }
  }
  async function connect(event, session) {
    event?.preventDefault();
    if (!state.auth && !session) return initializeConnection();
    const button = $('connect-button'); button.disabled = true; $('connect-message').textContent = '正在连接…';
    try {
      if (event && state.auth.setup_required) {
        const key = $('access-key').value, message = keyError(key, $('confirm-key').value);
        if (message) throw new Error(message);
        await api('/api/auth/setup', 'POST', { key });
        state.token = key; state.auth.setup_required = false; localStorage.setItem('library_access_key', key);
        $('confirm-key').value = ''; connectionMode();
      } else if (event) state.token = $('access-key').value;
      session ??= await api('/api/auth/session');
      state.auth = session;
      connectionMode();
      if (session.setup_required) { $('connect-message').textContent = ''; return; }
      localStorage.setItem('library_access_key', state.token);
      $('connection').hidden = true; $('application').hidden = false; $('access-key').value = ''; $('connect-message').textContent = '';
      $('connection-state').textContent = '已连接';
      await navigate(location.hash.slice(1) || 'library');
    } catch (error) { $('connect-message').textContent = error.message; $('connection').hidden = false; $('application').hidden = true; }
    finally { button.disabled = false; }
  }
  function showStatus(status) {
    $('connection-state').textContent = status.core_ready ? '下载核心就绪' : '核心需要检查';
    if (!status.core_ready) notice(status.core_error || '下载核心尚未就绪，请检查容器日志。', true);
    const values = [['版本', status.version], ['下载核心', status.core_ready ? '就绪' : status.core_error || '未就绪'], ['Cookie', status.cookie_configured ? (status.core_ready ? '配置生效中' : '配置待生效') : '尚未配置'], ['新媒体目录', status.media_root], ['已保存作品', status.stats?.works ?? 0]];
    $('system-status').replaceChildren();
    for (const [name, value] of values) $('system-status').append(element('dt', '', name), element('dd', '', value ?? '暂无'));
  }
  async function navigate(view) {
    state.librarySession?.cancel();
    state.comments?.close();
    state.commentEntry?.leave();
    if (state.view === 'settings' && view !== 'settings') showSenderToken();
    const navigation = ++state.navigation;
    if(view==='favorites'&&state.view!==view){$('search-query').value='';$('search-author').value='';}
    state.view = switchView(view, document.querySelectorAll('video'));
    if($('favorite-toolbar'))$('favorite-toolbar').hidden=state.view!=='favorites';
    if($('feed'))$('feed').hidden=state.view==='favorites'&&state.favoriteKind==='authors';
    if($('favorite-authors'))$('favorite-authors').hidden=state.view!=='favorites'||state.favoriteKind!=='authors';
    $('application').dataset.view = state.view;
    state.generation++;
    for (const panel of document.querySelectorAll('.view')) panel.hidden = panel.id !== `view-${state.view==='favorites'?'library':state.view}`;
    for (const button of document.querySelectorAll('[data-view]')) { const active = button.dataset.view === state.view; button.classList.toggle('active', active); button.setAttribute('aria-current', active ? 'page' : 'false'); }
    $('page-title').textContent = titles[state.view][0]; $('page-eyebrow').textContent = titles[state.view][1];
    history.replaceState(null, '', `#${state.view}`); notice('');
    try {
      if (['library','favorites'].includes(state.view)) { $('library-label').textContent=state.view==='favorites'?'我的收藏':'随机推荐';$('shuffle-library').hidden=state.view==='favorites';await Promise.all([loadLibrary(true), loadLegacy()]); }
      else if (state.view === 'tasks') await loadTasks();
      else if (state.view === 'authors') await loadAuthors();
      else if (state.view === 'history') await loadBrowseHistory(true);
      else await loadSettings();
    } catch (error) { if (navigation === state.navigation) notice(error.message, true); }
  }
  let playbackFrame=0,warmTimer=0,activeCard=null,fullscreenCard=null,restoringFullscreen=false,fullscreenRevision=0,playbackCards=new Set();
  async function fetchCommentBlob(path, signed = false) {
    const token = state.token; let response;
    try { response = await fetch(signed ? mediaURL(path, location.origin) : path, { headers: signed ? {} : { Authorization: `Bearer ${token}` }, cache: 'no-store', signal: AbortSignal.timeout(60000) }); }
    catch { throw new Error('无法连接网站，请检查 NAS 和网络连接。'); }
    if (!response.ok) { if (!signed && response.status === 401 && token === state.token) disconnect(); throw Object.assign(new Error('无法读取本地评论文件，请重试。'), {status:response.status}); }
    return response.blob();
  }
  state.comments = createCommentsPanel({ document, element, api, binary: fetchCommentBlob, objectURL: globalThis.URL, formatDate, commentEntry: state.commentEntry, openSettings: () => navigate('settings') });
  function syncPlayback(){
    playbackFrame=0;if(restoringFullscreen)return;const feed=$('feed'),cards=feed.children;
    const index=Math.max(0,Math.min(cards.length-1,Math.round(feed.scrollTop/feed.clientHeight)));
    const enabled=!document.hidden&&!feed.hidden&&['library','favorites'].includes(state.view);
    const visible=cards[index]?.dataset?.work!==undefined?cards[index]:null;
    let card=!feed.hidden&&['library','favorites'].includes(state.view)?(document.fullscreenElement?.closest('.work')||visible):null;
    const selected=card?(card===visible?index:Array.prototype.indexOf.call(cards,card)):-1;
    if(selected<0)card=null;
    if(document.fullscreenElement===feed&&card)fullscreenCard=card;
    if(card!==activeCard){if(activeCard)state.comments?.close();clearTimeout(warmTimer);activeCard=card;}
    const nearby=new Set();
    if(selected>=0)for(let i=Math.max(0,selected-1);i<=Math.min(cards.length-1,selected+2);i++)nearby.add(cards[i]);
    for(const item of new Set([...playbackCards,...nearby])){const v=item.querySelector('video');if(!v)continue;
      if(item!==card)v.autoAdvancePending=false;
      if(!enabled){v.playbackWarm=false;v.cancelPreparation?.();playVisible(v,false);if(selected>=0&&!nearby.has(item))releasePlayback(v);}
      else if(!nearby.has(item))releasePlayback(v);
      else {v.playbackWarm=v.playbackWarm&&item!==card&&item!==cards[selected-1];if(item!==card||!v.playbackActive||!v.playbackReady)playVisible(v,item===card);if(item===card&&v.autoAdvancePending)v.advancePlayback?.();}
    }
    if(enabled||selected>=0)playbackCards=nearby;
    clearTimeout(warmTimer);
    if(enabled&&card&&(!card.querySelector('video')||card.querySelector('video').playbackReady))warmTimer=setTimeout(()=>{
      if(activeCard!==card||cards[selected]!==card||document.hidden||feed.hidden||!['library','favorites'].includes(state.view))return;
      for(const next of preloadVideos([card,cards[selected+1],cards[selected+2]].filter(Boolean),0))if(!next.playbackReady){next.playbackWarm=true;next.preparePlayback?.();}
    },200);
  }
  function schedulePlayback(){if(!playbackFrame)playbackFrame=requestAnimationFrame(syncPlayback);}
  const feedObserver=new IntersectionObserver(schedulePlayback,{root:$('feed'),threshold:[.5]});
  document.addEventListener('fullscreenchange',()=>{
    const feed=$('feed'),entering=document.fullscreenElement===feed;
    if(document.fullscreenElement&&!entering){schedulePlayback();return;}
    if(!fullscreenCard){schedulePlayback();return;}
    const card=fullscreenCard,revision=++fullscreenRevision;if(!entering)fullscreenCard=null;
    restoringFullscreen=true;feed.style.scrollSnapType='none';
    requestAnimationFrame(()=>{if(revision!==fullscreenRevision)return;const index=[...feed.children].indexOf(card);if(card.isConnected&&index>=0)feed.scrollTop=index*feed.clientHeight;
      requestAnimationFrame(()=>{if(revision!==fullscreenRevision)return;feed.style.scrollSnapType='';restoringFullscreen=false;if(entering)feed.focus?.({preventScroll:true});schedulePlayback();});});
  });
  function toggleFullscreen(card){
    if(document.fullscreenElement){document.exitFullscreen()?.catch(()=>{});return;}
    const feed=$('feed');if(!feed.requestFullscreen){notice('当前浏览器不支持全屏。',true);return;}
    fullscreenCard=card;try{feed.requestFullscreen()?.catch(()=>{fullscreenCard=null;notice('无法进入全屏，请重试。',true);});}catch{fullscreenCard=null;notice('无法进入全屏，请重试。',true);}
  }
  function openLibraryAuthor(name, authorKey) {
    $('search-query').value = '';
    $('search-author').value = ensureLibraryAuthorOption(name, authorKey);
    return state.view === 'library' ? loadLibrary(true) : navigate('library');
  }
  function ensureLibraryAuthorOption(name, authorKey) {
    const key = typeof authorKey==='string' ? authorKey : '';
    const kind = key ? 'author_key' : 'author_name';
    const author = String(key || name || '');
    if (!author) return '';
    const value = JSON.stringify([kind, author]);
    const select = $('search-author');
    if (![...select.options].some(option => option.value === value)) {
      const option = new Option(name || author, value);
      option.libraryAuthor = Object.freeze({kind, value:author});
      select.append(option);
    }
    return value;
  }
  function renderWork(work, position) {
    const card = element('article', 'work'); card.dataset.work = String(work.id);
    const files = Array.isArray(work.files) ? work.files : [];
    if (!files.length) { empty(card, '媒体文件不可用', '请到下载任务查看原因并重试。'); return card; }
    const gallery = !['视频', 'video'].includes(work.type) && (files.length > 1 || !isVideoFile(files[0]));
    let media,advancing=false;
    function currentVideo(video){
      const feed=$('feed'),cards=feed.children;
      const visible=document.fullscreenElement?.closest('.work')||cards[Math.round(feed.scrollTop/feed.clientHeight)];
      return card.isConnected&&media===video&&activeCard===card&&visible===card&&!document.hidden&&!feed.hidden&&['library','favorites'].includes(state.view)&&video.playbackActive&&!video.userPaused&&video.ended&&!state.comments?.isOpenFor(card);
    }
    async function nextWork(video=null){
      if(video&&(advancing||!currentVideo(video))){if(!advancing)video.autoAdvancePending=false;return;}
      if(video&&!card.nextElementSibling&&state.loadingLibrary)return;
      if(video)advancing=true;
      try{
        if(!card.nextElementSibling&&state.hasMore)await loadLibrary();
        if(video&&!currentVideo(video))return;
        const next=card.nextElementSibling;
        if(video&&next&&document.fullscreenElement?.closest('.work')===card){const previous=fullscreenCard;fullscreenCard=null;try{await document.exitFullscreen();}catch(error){if(document.fullscreenElement?.closest('.work')===card)fullscreenCard=previous;throw error;}if(!currentVideo(video))return;}
        next?.scrollIntoView({behavior:'smooth',block:'start'});
      }finally{if(video){video.autoAdvancePending=false;advancing=false;}}
    }
    function showMedia(index) {
      if(media?.tagName==='VIDEO')releasePlayback(media);media?.remove();
      card.querySelector('.player-controls')?.remove();
      card.querySelector('.playback-state')?.remove();
      media = element(isVideoFile(files[index]) ? 'video' : 'img', 'work-media');
      if (media.tagName === 'VIDEO') {
        media.controls = false; media.playsInline = true; media.preload = 'none'; media.loop = gallery || work.type==='实况';media.muted=state.muted;
        const current=media, message=element('div','playback-state');message.setAttribute('role','status');
        let checking=false,poll=0,started=0;
        current.cancelPreparation=()=>{clearTimeout(poll);message.remove();};
        const controls=element('div','player-controls'),toggle=element('button','','▶'),clock=element('span','player-time','0:00 / 0:00'),seek=element('input','player-seek'),fullscreen=element('button','','⛶');
        seek.type='range';seek.min='0';seek.max='100';seek.step='.1';seek.value='0';seek.setAttribute('aria-label','播放进度');
        toggle.type=fullscreen.type='button';toggle.setAttribute('aria-label','播放');fullscreen.setAttribute('aria-label','全屏播放');
        const time=value=>`${Math.floor(value/60)}:${String(Math.floor(value%60)).padStart(2,'0')}`;
        function updateControls(){const duration=Number.isFinite(current.duration)?current.duration:0;clock.textContent=`${time(current.currentTime)} / ${time(duration)}`;seek.disabled=!duration;seek.value=duration?String(current.currentTime/duration*100):'0';toggle.textContent=current.paused?'▶':'Ⅱ';toggle.setAttribute('aria-label',current.paused?'播放':'暂停');}
        toggle.addEventListener('click',()=>{if(current.paused){current.userPaused=false;current.playbackActive=false;playVisible(current,true);}else {current.userPaused=true;current.pause();}});
        current.addEventListener('click',()=>toggle.click());
        seek.addEventListener('input',()=>{if(Number.isFinite(current.duration))current.currentTime=current.duration*Number(seek.value)/100;});
        fullscreen.addEventListener('click',()=>toggleFullscreen(card));
        for(const event of ['timeupdate','durationchange','play','pause'])current.addEventListener(event,updateControls);
        controls.append(toggle,clock,seek,fullscreen);card.append(controls);
        current.onAutoplayBlocked=()=>{message.textContent='点击画面播放';card.append(message);};
        message.addEventListener('click',()=>{if(!message.querySelector('button')){message.remove();current.userPaused=false;current.playbackActive=false;playVisible(current,true);}});
        function failed(text){
          if(!current.isConnected)return;
          message.replaceChildren(element('span','',text),action('重试播放',async()=>{message.replaceChildren();current.playbackReady=false;await current.preparePlayback(true);}));card.append(message);
        }
        current.preparePlayback=async(retry=false)=>{
          if(checking||(!current.playbackActive&&!current.playbackWarm)||!current.isConnected)return;
          clearTimeout(poll);if(!started)started=performance.now();
          checking=true;
          try{
            const query=new URLSearchParams();if(current.forceCompatibility)query.set('force','true');if(retry)query.set('retry','true');
            if(current.playbackWarm&&!current.playbackActive)query.set('warm','true');
            const result=await api(`${files[index].playback_url}?${query}`);
            if(!current.isConnected||current!==media||(!current.playbackActive&&!current.playbackWarm))return;
            if(result.status==='ready'){
              current.dataset.playbackMode=result.mode;current.expiresAt=result.expires_at;current.playbackStreaming=Boolean(result.streaming);current.playbackReady=true;message.remove();
              if(current.playbackActive){current.src=mediaURL(result.url,location.origin);playVisible(current,true);schedulePlayback();}
              else if(!result.streaming){current.src=mediaURL(result.url,location.origin);current.preload='auto';}
              else {current.playbackReady=false;poll=setTimeout(()=>current.preparePlayback(),800);}
            }else if(result.status==='failed')failed(result.message);
            else{
              if(current.playbackActive&&performance.now()-started>1200){message.textContent=result.status==='waiting'?'缓冲中…':`缓冲中${result.progress>0?` · ${Math.floor(result.progress)}%`:'…'}`;card.append(message);}
              poll=setTimeout(()=>current.preparePlayback(),800);
            }
          }catch(error){failed(error.message);}finally{checking=false;}
        };
        function fallback(){
          if(!current.forceCompatibility){current.forceCompatibility=true;current.playbackReady=false;current.removeAttribute('src');current.load();current.preparePlayback();}
          else failed('这个视频暂时无法播放，原文件已保留。');
        }
        let renewedExpiry=0, renewing=false, positionBeforeError=0;
        async function renewPlayback() {
          if (renewing || !current.expiresAt || renewedExpiry===current.expiresAt || !current.playbackActive) return false;
          renewing=true;renewedExpiry=current.expiresAt;
          const resumeAt=current.currentTime||positionBeforeError, wasPaused=current.userPaused;
          try {
            const kind=current.dataset.playbackMode==='compatible'?'work-compatible':'work-original';
            const signed=await api('/api/media/sign','POST',{kind,work_id:work.id,index});
            if(current!==media||!current.isConnected||!current.playbackActive)return true;
            current.expiresAt=signed.expires_at;
            current.addEventListener('loadedmetadata',()=>{if(resumeAt)current.currentTime=resumeAt;if(!wasPaused)playVisible(current,true);},{once:true});
            current.src=mediaURL(signed.url,location.origin);
            return true;
          } catch { return false; }
          finally { renewing=false; }
        }
        current.addEventListener('timeupdate',()=>{
          positionBeforeError=current.currentTime||positionBeforeError;
          if(current.expiresAt*1000<=Date.now()+30000&&!current.playbackStreaming)renewPlayback();
        });
        current.addEventListener('error',async()=>{
          if(renewing)return;
          if(current.expiresAt*1000<=Date.now()+30000&&await renewPlayback())return;
          fallback();
        });
        current.addEventListener('loadeddata',()=>{if(!current.videoWidth)fallback();});
        current.addEventListener('playing',()=>{message.remove();schedulePlayback();});
        current.advancePlayback=()=>{if(current.autoAdvancePending)nextWork(current).catch(error=>notice(error.message,true));};
        current.addEventListener('ended',()=>{if(!current.loop&&!state.comments?.isOpenFor(card)){current.autoAdvancePending=true;current.advancePlayback();}});
      } else { media.alt = work.description || '作品图集'; media.loading = position === 0 || index > 0 ? 'eager' : 'lazy'; }
      if(media.tagName!=='VIDEO'){
        const image=media, file=files[index];let renewed=false;
        async function renewImage(){
          if(renewed)return;renewed=true;
          try{const signed=await api('/api/media/sign','POST',{kind:'work-original',work_id:work.id,index});
            if(image===media&&image.isConnected)image.src=mediaURL(signed.url,location.origin);
          }catch(error){if(image===media)notice(error.message,true);}
        }
        image.addEventListener('error', () => { if(!renewed&&file.expires_at*1000<=Date.now()+30000)renewImage();
          else notice('图片无法打开，请检查原文件是否仍存在。', true); });
        try { if(file.expires_at && file.expires_at*1000<=Date.now()+30000)renewImage();else image.src=mediaURL(file.url,location.origin); }
        catch (error) { notice(error.message, true); }
      }
      card.prepend(media);
      if(media.tagName==='VIDEO'&&['library','favorites'].includes(state.view)){const r=card.getBoundingClientRect(),f=$('feed').getBoundingClientRect();if(r.height&&r.top<f.bottom&&r.bottom>f.top&&Math.min(r.bottom,f.bottom)-Math.max(r.top,f.top)>.6*r.height)playVisible(media,!document.hidden);}
    }
    showMedia(0);
    const count = element('span', 'work-index', gallery ? `1 / ${files.length}` : work.type === '实况' ? '实况' : '视频'); card.append(count);
    if (gallery && files.length > 1) {
      let index = 0;
      const previous = element('button', 'gallery-arrow prev', '‹'); previous.setAttribute('aria-label', '上一张');
      const next = element('button', 'gallery-arrow next', '›'); next.setAttribute('aria-label', '下一张');
      function move(change) {
        index = moveGallery(index, change, files.length);
        showMedia(index);
        count.textContent = `${index + 1} / ${files.length}`; previous.disabled = index === 0; next.disabled = index === files.length - 1;
      }
      previous.addEventListener('click', () => move(-1)); next.addEventListener('click', () => move(1)); previous.disabled = true;
      card.addEventListener('keydown', event => { if(event.target.closest?.('button,input,select,textarea,a,video,[contenteditable="true"],.comments-panel'))return;if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') { event.preventDefault(); move(event.key === 'ArrowLeft' ? -1 : 1); } });
      card.tabIndex = 0; card.append(previous, next);
    }
    const info = element('div', 'work-info'); const author = element('button', '', `@${work.author || '未知作者'}`);
    author.addEventListener('click', () => openLibraryAuthor(work.author, work.author_key).catch(error => notice(error.message, true)));
    info.append(author, element('p', '', work.description || '这条作品没有文字描述'), element('small', '', `${work.source === 'legacy' ? '原有收藏 · ' : ''}${work.type || '作品'} · ${formatDate(work.created_at)} · 抖音收藏库`)); card.append(info);
    const tools = element('div', 'work-tools');
    const avatar = action(authorInitial(work.author), () => author.click()); avatar.className = 'author-avatar'; avatar.setAttribute('aria-label', `查看${work.author || '作者'}的作品`);
    const original = element('a', 'work-tool', '↗'); original.href = `https://www.douyin.com/${work.type === '视频' ? 'video' : 'note'}/${work.id}`; original.target = '_blank'; original.rel = 'noopener noreferrer'; original.setAttribute('aria-label', '打开抖音原作'); original.title = '原作';
    original.hidden = work.source === 'legacy';
    const up = action('⌃', () => card.previousElementSibling?.scrollIntoView({ behavior: 'smooth', block: 'start' })); up.className = 'work-tool'; up.setAttribute('aria-label', '上一条作品');
    const down = action('⌄', () => nextWork()); down.className = 'work-tool'; down.setAttribute('aria-label', '下一条作品');
    const comment = action('☰', () => state.comments.open(work, card, comment)); comment.className = 'work-tool'; comment.setAttribute('aria-label', '查看离线评论'); comment.setAttribute('aria-expanded', 'false'); comment.title = '评论';
    const favorite=action('',async()=>{
      const value=!work.favorite, previous=state.librarySession;
      await api(`/api/favorites/${encodeURIComponent(work.id)}`,'PUT',{favorite:value});
      work.favorite=value;paintFavorite();
      if(state.view==='favorites'&&state.favoriteKind==='works'&&!value){
        const session=state.librarySession;
        if(card.isConnected){
          if(state.comments?.isOpenFor(card))state.comments.close();
          card.querySelector('video')?.pause();feedObserver.unobserve(card);card.remove();
          state.items=state.items.filter(w=>w.id!==work.id);
        }
        if(session?.controller||session!==previous||!state.items.length)await loadLibrary(true,session?.criteria);
      }
    });favorite.className='work-tool favorite-tool';
    function paintFavorite(){favorite.textContent=work.favorite?'♥':'♡';favorite.setAttribute('aria-label',work.favorite?'取消收藏作品':'收藏作品');favorite.setAttribute('aria-pressed',String(Boolean(work.favorite)));}paintFavorite();
    tools.append(avatar, favorite, comment, original, up, down);
    if(gallery){const fullscreen=action('⛶',()=>toggleFullscreen(card));fullscreen.className='work-tool';fullscreen.setAttribute('aria-label','全屏查看');tools.append(fullscreen);}
    card.append(tools);
    feedObserver.observe(card); return card;
  }
  async function loadLibrary(reset = false, criteria) {
    if(reset){state.librarySession?.cancel();state.generation++;}
    if(state.view==='favorites'&&state.favoriteKind==='authors')return reset ? loadAuthors(true) : undefined;
    if(reset){
      const select=$('search-author');
      const option=select.selectedOptions[0];
      criteria ??= Object.freeze({
        q:$('search-query').value.trim().slice(0,200), author:option?.libraryAuthor,
        authorLabel:option?.textContent, favorite:state.view==='favorites'
      });
      state.librarySession = {
        criteria, cursor:null, generation:state.generation, started:false,
        cancel(){ this.controller?.abort();clearTimeout(this.timer);state.librarySession=null;state.loadingLibrary=state.hasMore=false; }
      };
    }
    const session=state.librarySession;
    if(!session||(!reset&&(state.loadingLibrary||!state.hasMore)))return;
    const current=()=>state.librarySession===session&&state.generation===session.generation;
    const {q,author,authorLabel,favorite}=session.criteria;
    const feed=$('feed');
    if(reset){
      state.comments?.close();
      for(const video of feed.querySelectorAll('video'))releasePlayback(video);
      activeCard=null;fullscreenCard=null;playbackCards.clear();clearTimeout(warmTimer);feedObserver.disconnect();
      state.items=[];state.hasMore=false;
      const loading=element('p','empty','正在加载作品…');loading.setAttribute('role','status');
      feed.replaceChildren(loading);feed.scrollTop=0;
      $('library-label').textContent=author?`@${authorLabel.replace(/^@+/,'')}`:favorite?'我的收藏':q?'搜索结果':'随机推荐';
      $('back-recommendations').hidden=!author;$('shuffle-library').hidden=Boolean(author)||favorite;
      $('clear-search').hidden=!q&&!author;
    }
    const query=new URLSearchParams({q, favorite:String(favorite), mode:q||author?'search':favorite?'latest':'random', view:'feed', limit:'20'});
    if(author)query.set(author.kind==='author_key'?'author_key':'author',author.value.slice(0,200));
    if(session.cursor!==null)query.set('cursor',session.cursor);
    const controller=new AbortController();
    clearTimeout(session.timer);
    session.controller=controller;
    state.loadingLibrary=true;
    try {
      const data=await api(`/api/library/v2?${query}`,'GET',undefined,controller.signal);
      if(!current()||controller.signal.aborted)return;
      session.started=true;
      if(!state.items.length)feed.replaceChildren();
      const offset=state.items.length;
      state.items.push(...data.items);session.cursor=data.next_cursor;state.hasMore=Boolean(session.cursor);
      for (const [index, work] of data.items.entries()) {
        feed.append(renderWork(work, offset + index));
        ensureLibraryAuthorOption(work.author, work.author_key);
      }
      const indexing=data.page_state==='index_pending';
      const scanning=data.page_state==='scan_pending';
      if(!state.items.length){
        if(indexing||scanning)empty(feed,indexing?'正在建立作者索引':'正在继续搜索','当前结果还没查完。');
        else empty(feed,favorite?'还没有收藏作品':q||author?'没有找到这些作品':'把喜欢的内容收进来',favorite?'在作品右侧点爱心，喜欢的内容会保存在这里。':'添加一条作品链接，或从抖音网页发送。');
      }
      if(state.hasMore&&(indexing||scanning&&(!data.items.length||state.items.length<2))){
        session.timer=setTimeout(()=>{
          if(current())loadLibrary().catch(error=>{if(current())notice(error.message,true);});
        },indexing?3000:150);
      }
    } catch(error){
      if(!current()||controller.signal.aborted)return;
      if(state.items.length)throw error;
      state.hasMore=false;
      const failed=element('div','empty');failed.setAttribute('role','alert');
      failed.append(element('strong','','作品加载失败'),element('p','',error.message||'请稍后重试。'),
        action('重试',()=>loadLibrary(true,session.criteria)));
      feed.replaceChildren(failed);
    }
    finally{if(current()){session.controller=null;state.loadingLibrary=false;schedulePlayback();}}
  }
  function taskDeleteVersion(version) {
    if (!Number.isSafeInteger(version) || version < 0) throw new Error('任务版本不可用，请刷新列表后再删除。');
    return version;
  }
  function taskCard(task) {
    const card = element('article', 'record'); const content = element('div', 'record-content'); const heading = element('div', 'record-title');
    const stateClass = task.status === 'completed' ? 'good' : ['failed', 'interrupted'].includes(task.status) ? 'bad' : 'pending';
    heading.append(element('h2', '', taskTitle(task)), element('span', `badge ${stateClass}`, statusNames[task.status] || task.status));
    const source=element('a','source-link',task.kind==='author'?'查看博主主页 ↗':'查看作品链接 ↗');source.href=task.link.startsWith('https://')?task.link:`https://www.douyin.com/video/${task.link}`;source.target='_blank';source.rel='noopener noreferrer';
    const needsAttention = ['failed', 'interrupted'].includes(task.status);
    const summary = needsAttention && Number(task.total) > 0
      ? `已保存 ${task.completed} 个，${Math.max(0, Number(task.total) - Number(task.completed))} 个需要处理`
      : needsAttention ? '任务未完成，请展开查看原因' : task.message || '等待处理';
    if (task.status === 'cancelled' && task.retry_at && task.message?.startsWith('自动补跑仍失败')) {
      heading.append(element('span', 'badge bad', '自动补跑失败'));
    }
    content.append(heading,source,element('p', '', summary));
    if (task.retry_at > Date.now() / 1000 && ['queued','paused'].includes(task.status)) {
      content.append(element('p', 'hint', `自动补跑时间：${formatDate(new Date(task.retry_at * 1000).toISOString())}`));
    }
    if (needsAttention && task.message) { const reason=element('details');reason.append(element('summary','','查看原因'),element('p','',task.message));content.append(reason); }
    if (Number(task.total) > 0) {
      const bar = element('div', 'progress'); const fill = element('span'); fill.style.width = `${Math.min(100, Math.max(0, Number(task.completed) / Number(task.total) * 100))}%`; bar.append(fill);
      content.append(bar, element('p', 'muted', `已完整保存 ${task.completed} / ${task.total} 条`));
    }
    content.append(element('p', 'hint', `${task.kind==='author'?'博主全部作品':'单个作品'} · 更新于 ${formatDate(task.updated_at || task.created_at)} · 任务 ${task.id}`));
    const actions = element('div', 'record-actions');
    if (['queued','parsing','downloading'].includes(task.status)) actions.append(action('暂停', async () => { await api(`/api/tasks/${encodeURIComponent(task.id)}/pause`, 'POST'); await loadTasks(); }));
    if (['paused','rate_limited'].includes(task.status)) actions.append(action('继续', async () => { await api(`/api/tasks/${encodeURIComponent(task.id)}/resume`, 'POST'); await loadTasks(); }));
    if (['failed', 'interrupted', 'cancelled'].includes(task.status)) actions.append(action('重试', async () => { await api(`/api/tasks/${encodeURIComponent(task.id)}/retry`, 'POST'); await loadTasks(); }));
    if (task.status === 'awaiting_confirmation') {
      content.append(element('p', 'hint', '目标画质或无水印尚不能确认。接受仅适用于此任务，也可取消。'));
      if (Array.isArray(task.preview)) {
        for (const item of task.preview.slice(0, 5)) {
          const dimensions = item.width > 0 && item.height > 0 ? `${item.width} × ${item.height}` : '分辨率未确认';
          content.append(element('p', 'muted', `${item.nickname || '未知作者'} · ${item.desc || item.id} · ${dimensions}`));
        }
      }
      actions.append(action('接受此任务原项目优选', async () => { await api(`/api/tasks/${encodeURIComponent(task.id)}/confirm`, 'POST'); await loadTasks(); }, true));
    }
    if (!['completed','no_update','cancelled'].includes(task.status)) actions.append(action('取消', async () => { await api(`/api/tasks/${encodeURIComponent(task.id)}/cancel`, 'POST'); await loadTasks(); }));
    actions.append(action('删除', async () => {
      const terminal = window.CloudriftTaskView.isTerminal(task) ? 'terminal_only=true&' : '';
      const condition = `?${terminal}expected_version=${taskDeleteVersion(task.row_version)}`;
      await api(`/api/tasks/${encodeURIComponent(task.id)}${condition}`, 'DELETE');
      await loadTasks();
      notice('任务记录已删除，媒体文件保留。');
    }));
    card.append(content, actions); return card;
  }
  const taskView = window.CloudriftTaskView.create({ application: $('application'), makeTaskCard: taskCard, title: taskTitle, loadDetail:id=>api(`/api/tasks/${encodeURIComponent(id)}`), isActive:()=>state.view==='tasks', onBatch:async(action,ids,expectedVersions={})=>{
    if (['pause','resume'].includes(action)) { try { await api(`/api/queue/${action}`,'POST');await loadTasks();notice(action==='pause'?'全部任务已暂停，已保存内容保留。':'已继续，队列将按原顺序处理。'); } catch(error) { notice(error.message,true); } return; }
    const changed = new Set(), failed = [], errors = [];
    let skipped = 0;
    try {
      if (action === 'delete') ids.forEach(id => taskDeleteVersion(expectedVersions[id]));
      for (let i = 0; i < ids.length; i += 1000) {
        const chunk = ids.slice(i, i + 1000);
        const versions = action === 'delete'
          ? {expected_versions: Object.fromEntries(chunk.map(id => [id, expectedVersions[id]]))} : {};
        const result = await api('/api/tasks/batch', 'POST', {action, ids: chunk, ...versions});
        for (const id of result.changed) changed.add(id);
        skipped += result.skipped.length;
        failed.push(...(result.failed || []));
      }
    } catch (error) { errors.push(error.message); }
    try { await loadTasks(); } catch (error) { errors.push(error.message); }
    if (failed.length) {
      for (const item of failed) changed.delete(item.id);
      const details = failed.map(item => `任务 ${item.id}：${item.committed ? '状态已写入，' : ''}${item.reason}`);
      notice(`批量操作有失败 ${failed.length} 项，成功 ${changed.size} 项，跳过 ${skipped} 项。 ${[...details, ...errors].join('；')}`, true);
    } else if (errors.length) {
      notice(errors.join('；'), true);
    } else {
      notice(`已处理 ${changed.size} 个任务${skipped ? `，${skipped} 个因状态变化或同链接正在处理而跳过` : ''}。媒体文件保留。`);
    }
  } });
  async function loadBrowseHistory(reset = false) {
    if (!reset && state.historyBusy) return;
    if (reset) {
      state.historySerial = (state.historySerial || 0) + 1;
      state.historyCursor = null; state.historyDay = ''; state.historyBusy = false;
      $('history-list').replaceChildren(); $('history-count').textContent = '';
    }
    const serial = state.historySerial, navigation = state.navigation;
    const current = () => serial === state.historySerial && navigation === state.navigation && state.view === 'history';
    state.historyBusy = true; $('history-more').hidden = true; $('history-retry').hidden = true;
    $('history-status').textContent = '正在读取浏览历史…';
    try {
      const path = '/api/browse-history?limit=50' + (state.historyCursor ? `&before=${encodeURIComponent(state.historyCursor)}` : '');
      const result = await api(path);
      if (!current()) return;
      $('history-count').textContent = `共 ${Number(result.total).toLocaleString('zh-CN')} 条浏览记录`;
      for (const item of result.items) {
        const date = new Date(item.viewed_at), day = date.toLocaleDateString('zh-CN', { year: 'numeric', month: 'long', day: 'numeric' });
        if (day !== state.historyDay) { $('history-list').append(element('h2', 'history-day', day)); state.historyDay = day; }
        const card = element('article', 'record history-record'), content = element('div', 'record-content'), actions = element('div', 'record-actions');
        content.append(element('h2', '', item.title || '抖音作品'), element('p', 'muted', `${date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })} · ${item.author_name || '未知作者'}`));
        if (/^https:\/\/www\.douyin\.com\/(video|note)\/\d{19}$/.test(item.url)) {
          const link = element('a', 'secondary', '查看原作品 ↗'); link.href = item.url; link.target = '_blank'; link.rel = 'noopener noreferrer'; actions.append(link);
        }
        card.append(content, actions); $('history-list').append(card);
      }
      state.historyCursor = result.next_cursor;
      if (reset && !result.items.length) empty($('history-list'), '还没有浏览历史', '安装并连接抖音收藏库助手后，浏览的作品会自动记录；旧抖音历史不会自动补齐。');
      $('history-status').textContent = ''; $('history-more').hidden = !state.historyCursor;
    } catch (error) {
      if (current()) { $('history-status').textContent = error.message || '读取失败，请重试。'; $('history-retry').hidden = false; }
    } finally { if (serial === state.historySerial) state.historyBusy = false; }
  }
  async function loadTasks() {
    const navigation = state.navigation, serial = state.taskGeneration = (state.taskGeneration || 0) + 1, tasks = await api('/api/tasks?summary=true');
    if (navigation === state.navigation && serial === state.taskGeneration && state.view === 'tasks') taskView.update(tasks);
  }
  async function loadAuthors(favoritesOnly=false) {
    const generation = ++state.authorsGeneration, navigation = state.navigation, authors = await api('/api/authors/history');
    if (generation !== state.authorsGeneration || navigation !== state.navigation || state.view !== (favoritesOnly?'favorites':'authors')) return;
    const container=$(favoritesOnly?'favorite-author-list':'author-list');container.replaceChildren();
    if (!favoritesOnly) state.commentEntry.refreshBatch();
    const order=$('author-sort').value,visible=authors.filter(a=>!favoritesOnly||a.favorite);
    visible.sort((a,b)=>Number(Boolean(b.starred))-Number(Boolean(a.starred))||(order==='name'?(a.name||'').localeCompare(b.name||'','zh-CN'):order==='next'?(a.enabled?a.next_check:Infinity)-(b.enabled?b.next_check:Infinity):order==='last'?new Date(typeof b.last_checked==='number'?b.last_checked*1000:b.last_checked||0)-new Date(typeof a.last_checked==='number'?a.last_checked*1000:a.last_checked||0):Number(b.enabled)-Number(a.enabled)));
    container.append(element('h2','creator-heading',favoritesOnly?'收藏博主':`订阅中 · ${authors.filter(a=>a.enabled).length}　历史博主 · ${authors.filter(a=>!a.enabled).length}`));
    async function updateAuthor(author,values){let saved=author;if(!author.registered)saved=await api('/api/authors','POST',{url:author.url,name:author.name,frequency:'once'});await api(`/api/authors/${encodeURIComponent(saved.id)}`,'PATCH',values);await loadAuthors(favoritesOnly);}
    for (const author of visible) {
      const card = element('article', 'record'); const content = element('div', 'record-content'); const heading = element('div', 'record-title');
      const current = author.enabled ? (frequencyValues[author.interval_minutes] || 'quarterly') : 'once';
      const names = frequencies;
      heading.append(element('h2', '', author.name || '未命名博主'), element('span', `badge ${author.enabled ? 'good' : ''}`, names[current]));
      const link=element('a','source-link','查看博主主页 ↗');link.href=author.url;link.target='_blank';link.rel='noopener noreferrer';
      content.append(heading,link,element('p', 'muted', `上次下载／检查 ${formatDate(author.last_checked)}`), element('p', 'hint', author.enabled ? `下次更新 ${formatDate(author.next_check)}` : '已留在历史里，不会自动下载。'));
      if (author.last_error) content.append(element('p', 'error', author.last_error));
      else if (author.last_result) content.append(element('p', 'muted', author.last_result));
      const actions = element('div', 'record-actions');
      const star=action(author.starred?'★ 星标':'☆ 星标',()=>updateAuthor(author,{starred:!author.starred}));star.classList.toggle('is-starred',Boolean(author.starred));star.setAttribute('aria-pressed',String(Boolean(author.starred)));
      const favorite=action(author.favorite?'♥ 已收藏':'♡ 收藏博主',()=>updateAuthor(author,{favorite:!author.favorite}));favorite.setAttribute('aria-pressed',String(Boolean(author.favorite)));favorite.classList.toggle('is-favorite',Boolean(author.favorite));
      actions.append(star, favorite, action('查看已存作品', () => openLibraryAuthor(author.name, author.author_key)));
      const frequency = element('select'); frequency.setAttribute('aria-label', `${author.name || '此博主'}的后续更新`);
      for (const [value, label] of Object.entries(names)) if (value !== 'legacy' || current === 'legacy') frequency.append(new Option(label, value));
      frequency.value = current;
      actions.append(frequency, action('保存方式', async () => { if (frequency.value === 'legacy') return; if(author.registered)await api(`/api/authors/${encodeURIComponent(author.id)}`, 'PATCH', {frequency:frequency.value});else await api('/api/authors','POST',{url:author.url,name:author.name,frequency:frequency.value}); await loadAuthors(favoritesOnly); notice('后续更新方式已保存。'); }), action('现在补齐作品', async () => { if(author.registered)await api(`/api/authors/${encodeURIComponent(author.id)}/check`, 'POST');else await api('/api/tasks','POST',{link:author.url,kind:'author'}); await navigate('tasks'); notice('博主下载已提交，已有作品自动跳过。'); }));
      if (!favoritesOnly) actions.append(action('补全评论', () => state.commentEntry.batch(author)));
      card.append(content, actions); container.append(card);
    }
    if(!visible.length)empty(container,favoritesOnly?'还没有收藏博主':'还没有历史博主','在订阅页点“收藏博主”，或添加博主页。收藏不会自动开启下载。');
  }
  function paintCookieStatus(settings) {
    state.cookieConfigured=Boolean(settings.cookie_configured);
    const effective=Boolean(settings.cookie_effective);
    $('cookie-state').textContent=state.cookieConfigured?(effective?'配置生效中':'配置待生效'):'未配置';
    $('cookie-state').className=`badge ${effective?'good':state.cookieConfigured?'pending':''}`;
    const account=settings.cookie_account;
    $('cookie-account').textContent=account?[account.nickname,account.unique_id?`抖音号：${account.unique_id}`:''].filter(Boolean).join(' · '):state.cookieConfigured?(settings.cookie_account_loading?'正在读取账号…':'账号信息暂不可用'):'';
    $('clear-cookie').disabled=!state.cookieConfigured||Boolean(state.cookieClearing);
  }
  function pollCookieAccount(settings,serial,navigation,attempt=0) {
    clearTimeout(state.cookieAccountTimer);
    if(!settings.cookie_account_loading||attempt>=8)return;
    state.cookieAccountTimer=setTimeout(async()=>{
      if(serial!==state.cookieStatusSerial||navigation!==state.navigation||state.view!=='settings')return;
      try{const next=await api('/api/settings');if(serial!==state.cookieStatusSerial||navigation!==state.navigation||state.view!=='settings')return;paintCookieStatus(next);pollCookieAccount(next,serial,navigation,attempt+1);}catch{}
    },1000);
  }
  async function loadSettings() {
    const navigation = state.navigation;
    const serial=state.cookieStatusSerial=(state.cookieStatusSerial||0)+1;
    clearTimeout(state.cookieAccountTimer);
    await Promise.all([
      api('/api/settings').then(settings => {
        if (navigation !== state.navigation || state.view !== 'settings'||serial!==state.cookieStatusSerial) return;
        paintCookieStatus(settings);pollCookieAccount(settings,serial,navigation);
        $('cookie').value = ''; $('quality-policy').value = settings.quality_policy || 'upstream';
        $('request-delay-seconds').value = settings.request_delay_seconds ?? 6;
        $('download-concurrency').value = settings.download_concurrency ?? 4;
        state.downloadDir = $('download-dir').value = settings.download_dir; $('download-dir-hint').textContent = `可用范围：${settings.media_root} 及其子目录。修改不搬迁已有文件；更换 NAS 磁盘请修改 Compose 挂载。`;
        $('script-server').value = location.origin;
      }),
      api('/api/status').then(status => { if (navigation === state.navigation && state.view === 'settings') showStatus(status); }),
      state.commentAccounts?.refresh().catch(() => { $('comment-account-state').textContent = '无法读取评论账号设置，请刷新重试。'; }),
      state.commentEntry.refreshSettings(),
      loadSenderTokens(navigation),
      loadLegacy()
    ]);
  }
  async function loadLegacy() {
    const navigation = state.navigation, scan = await api('/api/legacy');
    if (navigation !== state.navigation) return;
    $('legacy-panel').hidden = !scan.configured;
    if (!scan.configured) return;
    const counts = `${Number(scan.scanned_files || 0).toLocaleString()} 个文件 · ${Number(scan.indexed_works || 0).toLocaleString()} 个作品`;
    const names = {idle:'等待扫描',scanning:'正在建立旧库目录',completed:'旧库目录已更新',interrupted:'扫描已中断，可继续',failed:'扫描遇到问题'};
    $('legacy-state').textContent = `${names[scan.status] || scan.status}：${counts}${scan.error ? '。'+scan.error : ''}`;
    $('scan-legacy').disabled = scan.status === 'scanning';
    const session=state.librarySession;
    if (state.view==='library'&&session?.started&&!session.criteria.q&&!session.criteria.author&&!state.items.length
        &&scan.indexed_works>0&&!state.loadingLibrary&&!state.hasMore) await loadLibrary(true,session.criteria);
  }
  $('scan-legacy').addEventListener('click', async () => {
    $('scan-legacy').disabled = true;
    try { await api('/api/legacy/scan', 'POST'); await loadLegacy(); notice('正在后台更新旧库目录，原文件保持原样。'); }
    catch (error) { notice(error.message, true); $('scan-legacy').disabled = false; }
  });
  $('connect-form').addEventListener('submit', connect); $('disconnect').addEventListener('click', disconnect);
  for (const button of document.querySelectorAll('[data-view]')) button.addEventListener('click', () => navigate(button.dataset.view));
  document.querySelector('.brand').addEventListener('click', event => { event.preventDefault(); navigate('library'); });
  $('search-form').addEventListener('submit', event => { event.preventDefault(); loadLibrary(true).catch(error => notice(error.message, true)); });
  $('search-author').addEventListener('change', () => loadLibrary(true).catch(error => notice(error.message, true)));
  $('clear-search').addEventListener('click', () => { $('search-query').value = ''; $('search-author').value = ''; loadLibrary(true).catch(error => notice(error.message, true)); });
  $('shuffle-library').addEventListener('click',()=>{$('search-query').value='';$('search-author').value='';loadLibrary(true).catch(error=>notice(error.message,true));});
  $('back-recommendations').addEventListener('click',()=>{$('search-query').value='';$('search-author').value='';loadLibrary(true).catch(error=>notice(error.message,true));});
  function showCookieSync(message,error=false,finished=false){clearTimeout(state.cookieNoticeTimer);const status=$('cookie-sync-status');$('cookie-sync-message').textContent=message;status.className=`notice${error?' error':''}`;status.hidden=!message;if(message&&(error||finished))state.cookieNoticeTimer=setTimeout(()=>{status.hidden=true;$('cookie-sync-message').textContent='';},2000);}
  async function syncBrowserCookie(){
    const button=$('cookie-sync-button'),link=$('cookie-sync-link');if(button.disabled)return;
    const token=state.token,run=++state.cookieSyncGeneration,current=()=>Boolean(token)&&state.token===token&&state.cookieSyncGeneration===run;
    if(!token){showCookieSync('请先连接收藏库。',true);return;}
    button.disabled=true;link.hidden=true;link.removeAttribute('href');let tab=null,opened=false,returned=false;
    const returnToLibrary=()=>{link.hidden=true;try{tab?.close();}catch{}if(!returned){returned=true;try{window.focus();}catch{}}};
    try{
      try{tab=window.open('about:blank','_blank');if(tab)tab.opener=null;}catch{try{tab?.close();}catch{}tab=null;}
      showCookieSync('正在准备同步…');
      const created=await api('/api/cookie-sync','POST');
      if(!current()){try{tab?.close();}catch{}return;}
      if(typeof created.id!=='string'||!/^[A-Za-z0-9_-]{43}$/.test(created.id))throw new Error('invalid request');
      const messages={waiting:'正在读取抖音登录信息…',validating:'正在同步…',waiting_apply:'正在优先更新登录信息…',applying:'正在保存…'};
      const needsOpen=created.status==='waiting';
      if(needsOpen){
        const url=`https://www.douyin.com/jingxuan#library-cookie-sync=${created.id}`;
        try{if(tab&&!tab.closed){tab.location.href=url;opened=true;}}catch{}
        if(!opened){try{tab?.close();}catch{}link.href=url;link.hidden=false;}
        showCookieSync(opened?messages.waiting:'浏览器阻止了弹窗，请点击链接继续。');
      }else{try{tab?.close();}catch{}showCookieSync(messages[created.status]||'同步任务正在进行…');}
      const deadline=Date.now()+35*60*1000;
      const failures={permission_denied:'未获得 Cookie 读取权限，请在脚本猫中允许后重试。',not_logged_in:'请先在当前浏览器登录抖音，再重试。',read_failed:'无法读取 Cookie，请确认已安装助手并允许读取。',invalid_cookie:'读取的 Cookie 不完整，请先登录抖音再试。',verify_failed:'无法验证 Cookie，请检查抖音登录状态及网络后重试。',expired:'等待超时，请重新同步。',changed:'Cookie 或管理员密钥已变更，请重新同步。',apply_failed:'保存失败，原 Cookie 保留；请检查下载服务后重试。',rollback_failed:'更新未完成，原设置或下载核心需要检查。'};
      while(current()&&Date.now()<deadline){
        await new Promise(resolve=>setTimeout(resolve,1200));if(!current())return;
        const result=await api(`/api/cookie-sync/${created.id}`);if(!current())return;
        if(result.status!=='waiting')returnToLibrary();
        if(result.status==='waiting'&&opened&&tab?.closed){returnToLibrary();showCookieSync('同步未完成，请确认助手已连接此收藏库并已允许读取抖音 Cookie。',true);return;}
        if(result.status==='success'){$('cookie-state').textContent='配置生效中';$('cookie-state').className='badge good';$('cookie-account').textContent='正在读取账号…';showCookieSync('更新成功。',false,true);loadSettings().catch(()=>{});return;}
        if(result.status==='failed'){showCookieSync('更新失败：'+(failures[result.reason]||'请检查抖音登录和助手权限后重试。'),true);return;}
        if(!messages[result.status])throw new Error('invalid status');
        showCookieSync(result.status==='waiting'&&needsOpen&&!opened?'浏览器阻止了弹窗，请点击链接继续。':messages[result.status]);
      }
      if(current()){returnToLibrary();showCookieSync('同步等待超时，请重试。',true);}
    }catch{returnToLibrary();if(current())showCookieSync('无法完成同步，请检查网站连接和助手设置后重试。',true);}
    finally{if(state.cookieSyncGeneration===run){button.disabled=false;link.hidden=true;}}
  }
  $('cookie-sync-button').addEventListener('click',syncBrowserCookie);
  $('clear-cookie').addEventListener('click',async()=>{
    if(state.cookieClearing||!state.cookieConfigured||!window.confirm('是否清除已保存的 Cookie？'))return;
    const token=state.token,epoch=state.authEpoch||0,current=()=>state.token===token&&(state.authEpoch||0)===epoch;
    state.cookieClearing=true;state.cookieSyncGeneration++;state.cookieStatusSerial=(state.cookieStatusSerial||0)+1;clearTimeout(state.cookieAccountTimer);
    $('clear-cookie').disabled=true;$('cookie-sync-button').disabled=true;showCookieSync('正在清除…');
    try{await api('/api/settings','PUT',{cookie:''});if(!current())return;$('cookie').value='';paintCookieStatus({cookie_configured:false});showCookieSync('已清除。',false,true);loadSettings().catch(()=>{});}
    catch(error){if(current())showCookieSync('清除失败：'+error.message,true);}
    finally{state.cookieClearing=false;if(current()){$('cookie-sync-button').disabled=false;$('clear-cookie').disabled=!state.cookieConfigured;}}
  });
  function paintSound(){const button=$('sound-toggle');button.textContent=state.muted?'声音：关':'声音：开';button.setAttribute('aria-pressed',String(!state.muted));button.title=state.muted?'打开所有视频声音':'关闭所有视频声音';}
  paintSound();
  $('sound-toggle').addEventListener('click',()=>{state.muted=!state.muted;applySound($('feed').querySelectorAll('video'),state.muted);paintSound();const v=activeCard?.querySelector('video');if(v){v.playbackActive=false;playVisible(v,true);}});
  $('refresh-tasks').addEventListener('click', () => loadTasks().catch(error => notice(error.message, true)));
  $('history-more').addEventListener('click', () => loadBrowseHistory());
  $('history-retry').addEventListener('click', () => loadBrowseHistory(!state.historyCursor));
  $('author-sort').addEventListener('change',()=>loadAuthors().catch(error=>notice(error.message,true)));
  for(const button of document.querySelectorAll('[data-favorite-kind]'))button.addEventListener('click',async()=>{
    state.favoriteKind=button.dataset.favoriteKind;
    for(const tab of document.querySelectorAll('[data-favorite-kind]'))tab.setAttribute('aria-pressed',String(tab===button));
    for(const video of $('feed').querySelectorAll('video'))playVisible(video,false);
    $('feed').hidden=state.favoriteKind==='authors';$('favorite-authors').hidden=state.favoriteKind!=='authors';
    try{await loadLibrary(true);}catch(error){notice(error.message,true);}
  });
  $('favorite-author-form').addEventListener('submit',async event=>{
    event.preventDefault();const button=event.target.querySelector('button');button.disabled=true;
    try{const url=$('favorite-author-url').value.trim();await api('/api/authors','POST',{url,favorite:true});event.target.reset();await loadAuthors(true);notice('博主已收藏，原订阅设置保留。');}catch(error){notice(error.message,true);}finally{button.disabled=false;}
  });
  $('open-submit').addEventListener('click', () => { $('submit-message').textContent = ''; $('submit-dialog').showModal(); });
  $('close-submit').addEventListener('click', () => $('submit-dialog').close());
  $('task-form').addEventListener('submit', async event => {
    event.preventDefault(); const button = event.target.querySelector('[type="submit"]'); button.disabled = true; $('submit-message').textContent = '正在提交…';
    try { const task = await api('/api/tasks', 'POST', { link: $('task-link').value.trim() }); event.target.reset(); $('submit-dialog').close(); await navigate('tasks'); notice(`网站已收到任务 #${task.id}，下载后到作品库观看。`); }
    catch (error) { $('submit-message').textContent = error.message; } finally { button.disabled = false; }
  });
  $('author-form').addEventListener('submit', async event => {
    event.preventDefault(); const button = event.target.querySelector('[type="submit"]'); button.disabled = true;
    try { const author = await api('/api/authors', 'POST', { url: $('author-url').value.trim(), name: $('author-name').value.trim(), frequency:$('author-frequency').value }); await api(`/api/authors/${encodeURIComponent(author.id)}/check`, 'POST'); event.target.reset(); await navigate('tasks'); notice('博主下载已提交，后续更新按你选择的方式执行。'); }
    catch (error) { notice(error.message, true); } finally { button.disabled = false; }
  });
  $('settings-form').addEventListener('submit', async event => {
    event.preventDefault(); const button = event.target.querySelector('[type="submit"]'); button.disabled = true;
    const body = { quality_policy: $('quality-policy').value,
      request_delay_seconds: Number($('request-delay-seconds').value), download_concurrency: Number($('download-concurrency').value) };
    const directory = $('download-dir').value.trim();
    if (directory !== state.downloadDir) body.download_dir = directory;
    if ($('cookie').value.trim()) body.cookie = $('cookie').value.trim();
    try { await api('/api/settings', 'PUT', body); $('cookie').value = ''; await loadSettings(); showCookieSync('保存成功。',false,true); }
    catch (error) { showCookieSync('保存失败：'+error.message,true); } finally { button.disabled = false; }
  });
  $('admin-key-form').addEventListener('submit', async event => {
    event.preventDefault(); const button = event.target.querySelector('[type="submit"]'); button.disabled = true;
    const key = $('new-admin-key').value, message = keyError(key, $('repeat-admin-key').value), token = state.token, epoch = state.authEpoch || 0;
    const current = () => (state.authEpoch || 0) === epoch && state.token === token;
    try {
      if (message) throw new Error(message);
      await api('/api/auth/key', 'PUT', { key });
      if (!current()) return;
      state.token = key; localStorage.setItem('library_access_key', key); state.auth.setup_required = false;
      event.target.reset(); await loadSettings();
      if ((state.authEpoch || 0) !== epoch || state.token !== key) return;
      $('admin-key-message').textContent = '已修改。当前浏览器保持登录，旧媒体链接已失效。';
      notice('管理员密钥已修改，旧密钥已失效。');
    } catch (error) { if (current() || ((state.authEpoch || 0) === epoch && state.token === key)) $('admin-key-message').textContent = error.message; }
    finally { button.disabled = false; }
  });
  function showSenderToken(result) {
    $('script-token').value=result?.token||'';
    $('reveal-token').disabled=!result?.token;
  }
  async function loadSenderTokens(navigation=state.navigation) {
    const items=[];let offset=0;
    do { const page=await api(`/api/auth/scoped-tokens?limit=50&offset=${offset}`);items.push(...page.items);offset=page.next_offset; } while(offset!=null&&navigation===state.navigation&&state.view==='settings');
    if(navigation!==state.navigation||state.view!=='settings')return;
    const list=$('sender-token-list');list.replaceChildren();
    for(const item of items) {
      const row=element('div','secret-row');
      row.append(element('span','hint',`${item.name} · ${item.display_prefix}${item.revoked_at?' · 已撤销':''}`));
      if(!item.revoked_at) row.append(action('轮换',async()=>{
        const result=await api(`/api/auth/scoped-tokens/${encodeURIComponent(item.id)}/rotate`,'POST');
        if(navigation!==state.navigation)return;showSenderToken(result);await loadSenderTokens(navigation);
      }),action('撤销',async()=>{
        await api(`/api/auth/scoped-tokens/${encodeURIComponent(item.id)}`,'DELETE');
        if(navigation!==state.navigation)return;showSenderToken();await loadSenderTokens(navigation);
      }));
      list.append(row);
    }
  }
  $('issue-sender-token').addEventListener('click', async () => {
    const name=$('sender-token-name').value.trim(),navigation=state.navigation,button=$('issue-sender-token');
    if(!name){notice('请填写 Sender 令牌名称。',true);return;}button.disabled=true;
    try{const result=await api('/api/auth/scoped-tokens','POST',{name,scope:'sender'});
      if(navigation===state.navigation){showSenderToken(result);$('sender-token-name').value='';await loadSenderTokens(navigation);}
    }catch(error){notice(error.message,true);}finally{button.disabled=false;}
  });
  $('reveal-token').addEventListener('click',async()=>{
    const input=$('script-token');if(!input.value)return;
    try{
      if(navigator.clipboard?.writeText)await navigator.clipboard.writeText(input.value);
      else{input.select();if(!document.execCommand('copy'))throw new Error();}
      showSenderToken();notice('Sender 令牌已复制。');
    }catch{input.select();notice('未能自动复制，请手动复制选中的令牌。',true);}
  });
  $('feed').addEventListener('keydown', event => {
    if (!['ArrowUp', 'ArrowDown'].includes(event.key) || event.target.closest?.('button,input,select,textarea,a,video,[contenteditable="true"],.comments-panel')) return;
    event.preventDefault(); $('feed').scrollBy({ top: $('feed').clientHeight * (event.key === 'ArrowUp' ? -1 : 1), behavior: 'smooth' });
  });
  $('feed').addEventListener('scroll',()=>{schedulePlayback();const f=$('feed');if(!restoringFullscreen&&document.fullscreenElement===f)fullscreenCard=f.children[Math.round(f.scrollTop/f.clientHeight)]||fullscreenCard;if(state.hasMore&&!state.loadingLibrary&&f.scrollHeight-f.scrollTop-f.clientHeight<f.clientHeight*2)loadLibrary().catch(error=>notice(error.message,true));},{passive:true});
  document.addEventListener('visibilitychange',syncPlayback);
  setInterval(() => {
    if (!state.token || document.hidden || state.busy) return;
    state.busy = true;
    const operation = state.view === 'tasks' ? loadTasks() : ['library','settings'].includes(state.view) ? loadLegacy() : Promise.resolve();
    operation.catch(error => notice(error.message, true)).finally(() => { state.busy = false; });
  }, 5000);
  initializeConnection();
})();
