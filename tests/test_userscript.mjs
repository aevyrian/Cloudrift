import assert from 'node:assert/strict';
import {webcrypto} from 'node:crypto';
import { createRequire } from 'node:module';
import { existsSync, readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import { fileURLToPath } from 'node:url';
const require = createRequire(import.meta.url);
const script = new URL('../userscripts/douyin-send.user.js', import.meta.url);
const web = new URL('../app/static/app.js', import.meta.url);
assert.ok(existsSync(script), '发送脚本尚未实现');
const { resolveTargets, normalizeServer, togglePanel, defaultKind, senderPosition, pageTargets, subscriptionState } = require(fileURLToPath(script));
const subscribedURL='https://www.douyin.com/user/MS4wLjABAAAA_fixture_10_synthetic';
const authorB='https://www.douyin.com/user/MS4wLjABAAAA_fixture_09_synthetic';
for(const [minutes,frequency] of [[4320,'three_days'],[10080,'weekly'],[43200,'monthly'],[129600,'quarterly'],[525600,'yearly']]){const found=subscriptionState([{id:'creator',url:subscribedURL,enabled:true,interval_minutes:minutes}],subscribedURL);assert.equal(found.enabled,true);assert.equal(found.frequency,frequency);}
assert.equal(subscriptionState([{url:subscribedURL,enabled:false}],subscribedURL).enabled,false);
assert.equal(subscriptionState([{url:subscribedURL,enabled:true}],authorB).author,null,'切换博主后不能沿用上一个红心');
assert.equal(defaultKind(undefined),'author','首次默认下载博主全部作品');
assert.equal(defaultKind('weekly'),'author','不从旧值启用订阅或不明模式');
assert.equal(defaultKind('detail'),'detail','默认按钮可在设置中改为当前作品');
let placement=senderPosition({left:1200,top:300,width:50},{width:1600,height:900},380);
assert.deepEqual([placement.width,placement.height,placement.radius],[44,44,11],'无 AI 时采用原版尺寸');
assert.equal(placement.left+22,1225,'方形下载入口与操作栏中心对齐');
assert.equal(placement.top+44+12,300,'入口与下方操作栏保持12px间距');
assert.ok(placement.panelLeft+placement.panelWidth<placement.left,'面板向左展开');
assert.ok(placement.panelTop>=12 && placement.panelTop+380<=888);
placement=senderPosition({left:18,top:50,width:42},{width:390,height:640},600);
assert.ok(placement.panelLeft>=12 && placement.panelLeft+placement.panelWidth<=378,'窄窗口面板不溢出');
assert.ok(placement.top>=12 && placement.panelTop>=12 && placement.panelTop+600<=628);
const topNative={left:253,top:18,width:50,height:50,radius:14};
const topPlacement=senderPosition(topNative,{width:320,height:568},430);
assert.ok(topPlacement.left+topPlacement.width<=topNative.left || topPlacement.left>=topNative.left+topNative.width ||
  topPlacement.top+topPlacement.height<=topNative.top || topPlacement.top>=topNative.top+topNative.height,
  '原生按钮上方空间不足时不能直接压盖它');
const overlaps=(a,b)=>a.left<b.left+b.width&&a.left+a.width>b.left&&a.top<b.top+b.height&&a.top+a.height>b.top;
for (const top of [20,120]){
  const ai={left:337,top:top+100,width:48,height:48,radius:14};
  const nav={left:341,top,width:40,height:90};
  const avatar={left:341,top:top+160,width:40,height:40};
  const shifted=senderPosition(ai,{width:390,height:640},390,[nav,ai,avatar]);
  assert.ok([nav,ai,avatar].every(rect=>!overlaps(shifted,rect)),'必须腾出原生上下切换、AI 与头像的点击区');
}
placement=senderPosition(null,{width:390,height:640},350);
assert.ok(placement.left>=12 && placement.left+placement.width<=378,'没有操作栏的博主页保留方形入口');
for(const viewport of [{width:320,height:568},{width:390,height:844},{width:1440,height:900}]){
  const position=senderPosition({left:viewport.width-70,top:80,width:44},viewport,430);
  assert.ok(position.left>=12&&position.left+position.width<=viewport.width-12,'下载按钮不能超出屏幕');
  assert.ok(position.panelLeft>=12&&position.panelLeft+position.panelWidth<=viewport.width-12,'加宽后的面板不能超出屏幕');
}
for(const left of [250,138]){
  const position=senderPosition({left,top:80,width:44},{width:320,height:568},480);
  const panelBottom=position.panelTop+Math.min(480,position.panelMaxHeight??544);
  assert.ok(position.panelLeft+position.panelWidth<=position.left || position.panelLeft>=position.left+position.width ||
    panelBottom<=position.top || position.panelTop>=position.top+position.height,
    '320px 窗口中侧栏或居中入口都不能被展开的面板盖住');
  assert.ok(position.panelWidth>=210&&position.panelTop>=12&&panelBottom<=556,'窄屏面板仍有可用宽度并留在视口内');
}
const panel = { hidden: true }, attributes = {};
const toggle = { setAttribute(name, value) { attributes[name] = value; } };
togglePanel(panel, toggle);
assert.equal(panel.hidden, false, '三点按钮打开发送菜单');
assert.equal(attributes['aria-expanded'], 'true');
togglePanel(panel, toggle);
assert.equal(panel.hidden, true, '再次点击收起菜单');
assert.equal(attributes['aria-expanded'], 'false');
const sample = '7000000000000000002';
const creator = {href:'https://www.douyin.com/user/MS4wLjABAAAA_fixture_02_synthetic'};
const detailScope = {
  matches: selector => selector === '[data-e2e="video-detail"], [data-e2e="note-detail"]',
  querySelector: selector => selector === '[data-e2e="user-info"] a[href*="/user/"]' ? creator
    : selector === 'a[href*="/user/"]' ? {href:'https://www.douyin.com/user/MS4wLjABAAAA_fixture_07_synthetic'}
    : selector === 'a[href*="/video/"], a[href*="/note/"]' ? {href:'https://www.douyin.com/video/7000000000000000003'}
    : selector === '[data-e2e-vid], [data-e2e-aweme-id]' ? {getAttribute:()=> '7000000000000000003'} : null,
};
assert.deepEqual(pageTargets(detailScope, `https://www.douyin.com/video/${sample}`).targets,
  {detail:`https://www.douyin.com/video/${sample}`,author:creator.href}, '独立作品页识别本人，不能抓到推荐作品或作者');
assert.deepEqual(pageTargets(detailScope, `https://www.douyin.com/note/${sample}`).targets,
  {detail:`https://www.douyin.com/note/${sample}`,author:creator.href}, '独立图集页保留当前图集链接与博主');
assert.deepEqual(pageTargets(null,creator.href).targets,{detail:null,author:creator.href},'博主页没有播放器时也能发送');
const awemeScope={matches:selector=>selector==='[data-e2e-vid], [data-e2e-aweme-id]',querySelector:()=>null,getAttribute:name=>name==='data-e2e-aweme-id'?sample:null};
assert.equal(pageTargets(awemeScope,'https://www.douyin.com/?recommend=1').targets.detail,`https://www.douyin.com/video/${sample}`,'识别当前容器自身的作品标识');
assert.deepEqual(resolveTargets(`https://www.douyin.com/video/${sample}`), {
  detail: `https://www.douyin.com/video/${sample}`, author: null,
});
assert.equal(resolveTargets(`https://www.douyin.com/?modal_id=${sample}`).detail, `https://www.douyin.com/video/${sample}`);
assert.equal(resolveTargets('https://www.douyin.com/', `https://www.douyin.com/note/${sample}`).detail, `https://www.douyin.com/note/${sample}`);
assert.equal(resolveTargets('https://www.douyin.com/user/MS4wLjABAAAA_fixture_01_synthetic').author, 'https://www.douyin.com/user/MS4wLjABAAAA_fixture_01_synthetic');
for (const invalid of ['https://www.douyin.com.evil.test/video/' + sample, 'https://evil.test/video/' + sample, 'https://www.douyin.com/video/123', 'https://www.douyin.com/video/' + sample + '0', 'javascript:alert(1)']) {
  assert.equal(resolveTargets(invalid).detail, null, invalid);
}
assert.equal(resolveTargets('https://www.douyin.com/', null, 'https://evil.test/user/abc123').author, null);
assert.equal(resolveTargets(`https://www.douyin.com/video/${sample}`, 'https://www.douyin.com/video/7000000000000000003').detail, 'https://www.douyin.com/video/7000000000000000003', '当前弹层作品优先于旧地址');
assert.equal(resolveTargets('https://www.douyin.com/jingxuan/search/风景', null, null, '7000000000000000013').detail, 'https://www.douyin.com/video/7000000000000000013', '没有作品链接的图集弹层仍能从当前作品标识发送');
assert.equal(resolveTargets(`https://www.douyin.com/video/${sample}`, null, null, '7000000000000000013').detail, 'https://www.douyin.com/video/7000000000000000013', '当前卡片标识优先于旧页面地址');
assert.equal(resolveTargets('https://www.douyin.com/', null, null, sample + '0').detail, null);
assert.equal(normalizeServer('http://nas.example:8765/'), 'http://nas.example:8765');
assert.throws(() => normalizeServer('https://user:password@example.com/'));
assert.throws(() => normalizeServer('javascript:alert(1)'));
assert.ok(existsSync(web), '网页尚未实现');
const { mediaURL, switchView, moveGallery, isVideoFile, authorInitial, keyError, taskTitle, playVisible, applySound, releasePlayback, preloadVideos } = require(fileURLToPath(web));
const neighbors=[null,{id:'one'},{id:'two'},{id:'far'}].map(video=>({querySelector:()=>video}));
assert.deepEqual(preloadVideos(neighbors,0),[{id:'one'},{id:'two'}],'只预备后两条，远处视频不能持续占用缓冲');
assert.deepEqual(preloadVideos(neighbors,3),[],'末页不越界');
assert.deepEqual(preloadVideos([neighbors[1],neighbors[0],neighbors[2]],0),[{id:'two'}],'图片页不建立视频准备任务');
assert.equal(taskTitle({kind:'author',id:'random-task-id',preview:[{nickname:'真实博主'}]}),'真实博主');
assert.equal(taskTitle({kind:'author',preview:[]}),'正在识别博主');
assert.equal(taskTitle({kind:'detail',preview:[{desc:'作品标题'}]}),'作品标题');
const playing={plays:0,pauses:0,play(){this.plays++;return Promise.resolve()},pause(){this.pauses++}};
await playVisible(playing,true);playVisible(playing,false);
assert.equal(playing.plays,1);assert.equal(playing.pauses,1);assert.equal(playing.preload,'auto');
await playVisible({play:()=>Promise.reject(new Error('浏览器阻止自动播放'))},true);
const preparing={calls:0,pauses:0,preparePlayback(){this.calls++;return Promise.resolve()},pause(){this.pauses++}};
playVisible(preparing,false);assert.equal(preparing.calls,0);
await playVisible(preparing,true);assert.equal(preparing.calls,1);assert.equal(preparing.playbackActive,true);
const live={playbackStreaming:true,playbackReady:true,paused:0,cleared:0,reloaded:0,pause(){this.paused++},getAttribute(){return 'stream'},removeAttribute(name){assert.equal(name,'src');this.cleared++},load(){this.reloaded++}};
playVisible(live,false);assert.equal(live.paused,1);assert.equal(live.cleared,0);assert.equal(live.playbackReady,true,'邻近视频切走保留缓冲，不反复准备');
releasePlayback(live);assert.equal(live.cleared,1);assert.equal(live.reloaded,1);assert.equal(live.playbackReady,false,'远离画面才释放连接');
const videos=[{muted:true},{muted:true}];applySound(videos,false);assert.ok(videos.every(v=>v.muted===false));applySound(videos,true);assert.ok(videos.every(v=>v.muted===true));
const manuallyPaused={userPaused:true,paused:true,plays:0,play(){this.plays++;return Promise.resolve()},pause(){}};playVisible(manuallyPaused,true);assert.equal(manuallyPaused.plays,0,'手动暂停后，切标签返回保持暂停');manuallyPaused.userPaused=false;await playVisible(manuallyPaused,true);assert.equal(manuallyPaused.plays,1,'本人点播放后才继续');
let blocked=false;await playVisible({play:()=>Promise.reject(new Error()),onAutoplayBlocked(){blocked=true}},true);assert.ok(blocked,'浏览器禁止有声自动播放时提示点击，不擅自改回静音');
assert.equal(mediaURL('/api/media/a/0?exp=234&sig=fixture&compatible=true','http://nas:8765'),'http://nas:8765/api/media/a/0?exp=234&sig=fixture&compatible=true');
assert.equal(switchView('favorites',[]),'favorites');
assert.equal(keyError('Ab!cDe', 'Ab!cDe'), '');
assert.match(keyError('Ab!cDe', 'different-key'), /不一致/);
for (const invalid of ['Ab!cD', 'Ab!' + 'c'.repeat(18), 'ab!cde', 'AB!CDE', 'Abcde1', 'Ab!c D', 'Ab！cDe', 'Ab!cDe\n']) assert.ok(keyError(invalid, invalid));
assert.equal(authorInitial('𝓢𝓲𝓵𝓮𝓷𝓽'), '𝓢', '头像不拆开 Unicode 字符');
assert.equal(authorInitial('@山野'), '山');
assert.equal(isVideoFile({ name: 'live_1.mp4', url: '/api/media/work/0' }), true, '实况动态页使用播放器');
assert.equal(isVideoFile({ name: 'live_2.jpeg', url: '/api/media/work/1' }), false, '实况静态页使用图片');
assert.equal(isVideoFile({ name: 'live_3.MOV' }), true);
assert.throws(() => mediaURL('/api/media/a/0?token=', 'http://nas:8765'));
assert.throws(() => mediaURL('https://evil.test/api/media/a/0', 'http://nas:8765'));
assert.throws(() => mediaURL('/api/settings', 'http://nas:8765'));
const a = { pauses: 0, pause() { this.pauses++; } };
const b = { pauses: 0, pause() { this.pauses++; } };
assert.equal(switchView('tasks', [a, b]), 'tasks');
assert.equal(a.pauses, 1);
assert.equal(a.playbackActive,false);
assert.equal(b.pauses, 1);
assert.equal(switchView('unknown', []), 'library');
assert.equal(moveGallery(0, -1, 3), 0);
assert.equal(moveGallery(1, 1, 3), 2);
assert.equal(moveGallery(2, 1, 3), 2);
assert.equal(moveGallery(0, 1, 0), 0);
// Execute the Sender in a small browser stub, exercising the actual request and UI flow.
function browser(url = subscribedURL, {feed = null, preview = null, nativeControls = [], pageDocument = null, profileFetch = () => Promise.reject(new Error('profile unavailable')), pageContext = null, captcha = null, onCommentClaim = null, storage = {library_server:'http://nas.example:8090',library_sender_token:'test-token'}, localStorage, sessionStorage, failCacheStorage=false, now} = {}) {
  const elements = [], requests = [], profileRequests = [], callbacks = {}, frame = [], timers = new Map(), delays=[];
  let timerId=0;
  const fetchProfile=(url,options)=>{profileRequests.push({url,options});return profileFetch(url,options)};
  function element(tag) {
    const listeners = {}, attrs = {};
    const el = {tag, style:{}, dataset:{}, classList:{toggle(){},add(){},remove(){}}, children:[], hidden:false, open:false,
      textContent:'', value:'', disabled:false, parentElement:null, offsetHeight:300,
      append(...items){for(const item of items){item.parentElement=this;this.children.push(item)}},
      replaceChildren(...items){this.children=[];this.append(...items)},
      setAttribute(name,value){attrs[name]=String(value)},getAttribute(name){return attrs[name]??null},
      addEventListener(name,fn){(listeners[name]??=[]).push(fn)},
      dispatch(name,props={}){for(const fn of listeners[name]||[])fn({target:this,preventDefault(){},...props})},
      click(){if(!this.disabled)this.dispatch('click')},submit(){this.dispatch('submit')},focus(){},
      contains(node){return this===node||this.children.some(child=>child.contains?.(node))},
      matches(){return false},closest(){return null},querySelector(){return null},querySelectorAll(){return []},
      getBoundingClientRect(){return {width:0,height:0,top:0,bottom:0,left:0}},
      attachShadow(){return element('shadow')},
      get selectedOptions(){return this.children.filter(child=>child.value===this.value)}
    };
    elements.push(el);return el;
  }
  const page = new URL(url);let commentFixture=null;
  const doc={body:element('body'),createElement:element,
    querySelector(selector){return selector==='h1'?{textContent:page.href===authorB?'乙博主':'甲博主'}:null},
    querySelectorAll(selector){if(selector==='#captcha_container, [class*=captcha_verify_container]')return captcha?.visible?[captcha]:[];if(selector==='[data-e2e="feed-active-video"]')return feed?[feed]:[];if(selector==='[data-e2e="video-detail"], [data-e2e="note-detail"]')return preview?[preview]:[];if(selector.endsWith(',svg'))return nativeControls;return []},addEventListener(name,fn){callbacks['document:'+name]=fn}};
  const observer=class {constructor(fn){callbacks.mutation=fn}observe(){}disconnect(){}};
  if(pageContext)pageContext.document=doc;
  runInNewContext(readFileSync(script,'utf8'),{URL,URLSearchParams,localStorage,sessionStorage,...(now?{Date:class extends Date{static now(){return now()}}}:{}),document:doc,unsafeWindow:pageContext|| (pageDocument?{document:pageDocument,fetch:fetchProfile}:undefined),fetch:fetchProfile,AbortSignal,location:page,innerWidth:1200,innerHeight:800,crypto:webcrypto,TextEncoder,
    GM_getValue(key,fallback){return storage[key]??fallback}, GM_setValue(key,value){if(failCacheStorage&&key==='library_sender_author_cache_v1')throw Error('cache unavailable');storage[key]=value},
    GM_listValues(){return Object.keys(storage)}, GM_deleteValue(key){delete storage[key]},
    GM_registerMenuCommand(){},GM_cookie(_method,_options,callback){callback([{name:'uid_tt',value:'test-uid',domain:'.douyin.com'},{name:'sessionid',value:'test-session',domain:'.douyin.com'}]);},
    GM_xmlhttpRequest(request){requests.push(request);const path=new URL(request.url).pathname;
      let value;if(path==='/api/comment-accounts'&&request.method==='GET')value={identity_salt:'ab'.repeat(32),paused:false,default_role:'secondary',primary:{bound:true},secondary:{bound:true}};
      else if(path.endsWith('/claim')&&commentFixture){onCommentClaim?.();value=commentFixture;}
      else if(/\/comments\/browser\/[a-f0-9]{32}$/.test(path)&&request.method==='GET'&&commentFixture)value=commentFixture;
      else if(path.endsWith('/permit')&&commentFixture)value={ready:true,permit:'c'.repeat(32)};
      else if(path==='/api/comment-accounts/blocked')value={paused:true};
      if(value)queueMicrotask(()=>request.onload({status:200,responseText:JSON.stringify(value)}));
      return {abort(){request.aborted=true;request.onabort?.()}};},
    DOMParser:class{parseFromString(text){return {title:text.startsWith('<title>验证码中间页</title>')?'验证码中间页':'',scripts:[{textContent:text}]}}},ResizeObserver:class{observe(){}disconnect(){}},MutationObserver:observer,
    addEventListener(name,fn){callbacks[name]=fn},getComputedStyle(el){return {display:'block',visibility:'visible',opacity:'1',...el.computedStyle}},
    requestAnimationFrame(fn){frame.push(fn);return frame.length},cancelAnimationFrame(){},
    setInterval(fn,delay){if(delay===250){callbacks.watchCaptcha=fn;return 250;}if(delay===1000){callbacks.watchIdentity=fn;return 1000;}callbacks.detect=fn;return 1500},clearInterval(id){if(id===250)delete callbacks.watchCaptcha;if(id===1000)delete callbacks.watchIdentity},setTimeout(fn,delay){if(onCommentClaim)return setTimeout(fn,delay);const id=++timerId;const call=()=>{timers.delete(id);fn()};delays.push(delay);timers.set(id,call);frame.push(call);return id},clearTimeout(id){if(onCommentClaim)return clearTimeout(id);const i=frame.indexOf(timers.get(id));if(i>=0)frame.splice(i,1);timers.delete(id)}});
  const find=(value,prop='textContent')=>elements.find(el=>el[prop]===value);
  const byClass=value=>elements.find(el=>el.className?.split(/\s+/).includes(value));
  function go(next){page.href=next;callbacks.detect();while(frame.length)frame.shift()()}
  function respond(request,data,status=200){assert.ok(request,'预期请求不存在');if(data?.work_id&&data?.token)commentFixture=data;request.onload({status,responseText:JSON.stringify(data)})}
  return {elements,requests,profileRequests,callbacks,frame,storage,page,find,byClass,go,respond,delays,
    host:elements.find(el=>el.id==='douyin-library-sender')};
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const until=async(fn)=>{for(let i=0;i<1500&&!fn();i++)await new Promise(resolve=>setTimeout(resolve,2));assert.ok(fn(),'模拟操作未完成');};
const authorA={id:'a',url:subscribedURL,name:'甲博主',enabled:true,interval_minutes:129600,next_check:1793448000};
const knownB={id:'b',url:authorB,name:'乙博主',enabled:true,interval_minutes:10080,next_check:1793534400};
const request=(b,method,path)=>b.requests.findLast(r=>r.method===method&&new URL(r.url).pathname===path);
const body=r=>JSON.parse(r.data);
const activate=b=>b.find('抖音收藏库 · 下载到媒体库','title').click();
const select=(b,value)=>{const el=b.elements.find(e=>e.getAttribute('aria-label')==='博主更新周期');el.value=value;el.dispatch('change');return el};
const stateRequest=b=>request(b,'GET','/api/sender/author-state');
const stateReply=(b,author=null,tasks=[],count,req=stateRequest(b))=>b.respond(req,{matched:author!==null,author,tasks,...(count===undefined?{}:{author_count:{count,source:count===null?null:'cache',cached:count!==null}}),server_ts:1793448000});
const compactState=browser();
assert.equal(stateRequest(compactState),undefined,'collapsed badge makes no task-state request');
activate(compactState);
assert.ok(stateRequest(compactState),'opening immediately queries author-state');
assert.equal(new URL(stateRequest(compactState).url).searchParams.get('url'),subscribedURL);
assert.equal(new URL(stateRequest(compactState).url).searchParams.get('sec_uid'),subscribedURL.split('/').pop());
assert.equal(request(compactState,'GET','/api/tasks'),undefined);
stateReply(compactState,authorA,[],42);
await tick();
assert.equal(compactState.byClass('work-count').textContent,'· 共 42 个作品');
assert.equal(request(compactState,'GET','/api/author-count'),undefined,'author-state count skips standalone request');
const beforeReopen=stateRequest(compactState);
activate(compactState);activate(compactState);
assert.equal(compactState.byClass('subscription-state').textContent,'已订阅 · 每季度更新');
assert.notEqual(stateRequest(compactState),beforeReopen,'cached state renders while revalidating');

assert.equal(new URL(stateRequest(compactState).url).searchParams.get('author_id'),'a','fresh verified ID may be sent as a hint');
const reloaded=browser(subscribedURL,{storage:compactState.storage});
activate(reloaded);
assert.equal(reloaded.byClass('subscription-state').textContent,'已订阅 · 每季度更新','GM-backed state renders synchronously after navigation');
assert.equal(reloaded.byClass('work-count').textContent,'· 共 42 个作品');
stateReply(reloaded,null,[],null);await tick();
assert.equal(request(reloaded,'GET','/api/author-count'),undefined,'valid persisted count skips standalone count even when server has none');
const tasksOnly=browser();activate(tasksOnly);
tasksOnly.respond(stateRequest(tasksOnly),{matched:true,author:null,tasks:[{kind:'author',status:'queued'}],author_count:{count:null},server_ts:1793448000});
await tick();
assert.equal(tasksOnly.byClass('subscription-state').textContent,'未订阅');
assert.equal(tasksOnly.byClass('state-note').textContent,'更新任务已在队列中。','matched may be true for tasks without a subscription record');



const feedId='7000000000000000016';
const feedAuthor={...creator,textContent:'',parentElement:null,getBoundingClientRect:()=>({width:40,height:40,top:100,bottom:140,left:100})};
const feed={matches:s=>s==='[data-e2e-vid], [data-e2e-aweme-id]',getAttribute:name=>name==='data-e2e-vid'?feedId:null,
  querySelector:s=>s==='a[data-e2e="video-author-name"], a[data-e2e="video-avatar"]'||s==='[data-e2e="video-avatar"]'?feedAuthor:s==='[data-e2e="feed-video-nickname"]'?{textContent:'推荐博主'}:null,
  querySelectorAll:s=>s==='[data-e2e="video-avatar"]'?[feedAuthor]:[],contains:()=>false,getBoundingClientRect:()=>({width:1000,height:700,top:0,bottom:700,left:0})};
const hiddenRail={...feedAuthor,computedStyle:{visibility:'hidden'},getBoundingClientRect:()=>({width:40,height:40,top:95,bottom:135,left:510})};
const outsideRail={...feedAuthor,getBoundingClientRect:()=>({width:40,height:40,top:100,bottom:140,left:-100})};
const otherAuthorRail={...feedAuthor,href:authorB};
const laterFeed={...feed,querySelector:s=>s==='[data-e2e="video-avatar"]'?hiddenRail:feed.querySelector(s),
  querySelectorAll:s=>s==='[data-e2e="video-avatar"]'?[hiddenRail]:s==='[data-e2e="user-info"] a[href*="/user/"]'?[outsideRail,otherAuthorRail,feedAuthor]:s==='[data-e2e="video-avatar"], [data-e2e="user-info"] a[href*="/user/"]'?[hiddenRail,outsideRail,otherAuthorRail,feedAuthor]:[]};
const laterPosition=browser('https://www.douyin.com/?recommend=1',{feed:laterFeed});
assert.equal(laterPosition.host.style.left,'98px','略过隐藏、屏幕外和其他博主的头像，跟随当前可见头像');
assert.equal(laterPosition.host.style.top,'44px');
const infoRail={...feedAuthor,getBoundingClientRect:()=>({width:40,height:40,top:80,bottom:120,left:300})};
const videoRail={...feedAuthor,getBoundingClientRect:()=>({width:40,height:40,top:200,bottom:240,left:800})};
const priorityFeed={...feed,querySelectorAll:s=>s==='[data-e2e="video-avatar"]'?[videoRail]:s==='[data-e2e="user-info"] a[href*="/user/"]'?[infoRail]:s==='[data-e2e="video-avatar"], [data-e2e="user-info"] a[href*="/user/"]'?[infoRail,videoRail]:[]};
const priorityPosition=browser('https://www.douyin.com/?recommend=1',{feed:priorityFeed});
assert.equal(priorityPosition.host.style.left,'798px','视频侧栏头像优先于信息栏头像');
let nativeBox={left:798.5,top:160,width:50,height:46};
const nativeButton=(box,computedStyle)=>({computedStyle,getBoundingClientRect(){const r=box();return {...r,bottom:r.top+r.height}}});
const nativeAI=nativeButton(()=>nativeBox,{borderRadius:'16px',backgroundColor:'rgba(0, 0, 0, 0)',borderColor:'rgba(255, 255, 255, 0.12)',borderWidth:'1px',borderStyle:'solid',boxSizing:'border-box',width:'50px',height:'46px'});
nativeAI.matches=s=>s.includes('.ai-douyin-entry');
const nativeFill=nativeButton(()=>({left:nativeBox.left+1,top:nativeBox.top+1,width:nativeBox.width-2,height:nativeBox.height-2}),
  {backgroundColor:'rgba(0, 0, 0, 0.3)'});
nativeFill.parentElement=nativeAI;nativeAI.querySelectorAll=()=>[nativeFill];
const lowerAI=nativeButton(()=>({left:795,top:225,width:50,height:48}),{borderRadius:'12px'});
const hiddenAI=nativeButton(()=>({left:795,top:70,width:50,height:50}),{visibility:'hidden',borderRadius:'14px'});
const strayAI=nativeButton(()=>({left:950,top:90,width:50,height:50}),{borderRadius:'14px'});
const offRailAI=nativeButton(()=>({left:795,top:75,width:50,height:42}),{borderRadius:'14px'});
const concealedAI=nativeButton(()=>({left:795,top:146,width:50,height:42}),{borderRadius:'14px'});
const circle=nativeButton(()=>({left:795,top:105,width:50,height:50}),{borderRadius:'50%'});
const nativeAvatar={...feedAuthor,getBoundingClientRect:()=>({left:800,top:300,bottom:340,width:40,height:40})};
const nativeDigg={};
const nativeColumn={querySelector:s=>s.includes('video-player-digg')?nativeDigg:null,
  querySelectorAll:s=>s.includes('button')?[lowerAI,circle,nativeAI]:[],
  contains(el){for(let n=el;n;n=n.parentElement)if(n===this)return true;return false;},
  getBoundingClientRect:()=>({left:780,top:160,bottom:540,width:80,height:380})};
nativeAvatar.parentElement=nativeDigg.parentElement=nativeAI.parentElement=lowerAI.parentElement=circle.parentElement=nativeColumn;
const concealedBranch={parentElement:nativeColumn};
concealedAI.parentElement={parentElement:concealedBranch};
concealedAI.matches=nativeAI.matches;
let aiNodes=[hiddenAI,strayAI,nativeAI,lowerAI];
const nativeFeed={...feed,contains:n=>n===nativeColumn,
  querySelectorAll:s=>s==='[data-e2e="video-avatar"]'?[nativeAvatar]:s.includes('video-player-ai')?aiNodes:s.includes('video-player-digg')?[nativeDigg]:[]};
const nativePosition=browser('https://www.douyin.com/?recommend=1',{feed:nativeFeed});
const toggleGeometry=b=>[b.host.style.left,b.host.style.top,b.host.style.width,b.host.style.height,b.byClass('toggle').style.borderRadius];
assert.deepEqual(toggleGeometry(nativePosition),['798.5px','102px','50px','46px','16px'],'选当前操作栏最上方可见圆角方框，同轴且间距12px');
assert.equal(nativePosition.byClass('toggle').style.backgroundColor,'rgba(0, 0, 0, 0.3)','采样 AI 内层实际画出的底色');
assert.equal(nativePosition.byClass('toggle').style.borderColor,'rgba(255, 255, 255, 0.12)','保留 AI 外层画出的边框');
let pillTop=48;
const nativePill=nativeButton(()=>({left:801,top:pillTop,width:45,height:89}),{borderRadius:'100px'});
nativePill.querySelector=()=>({});
const pillArrow=nativeButton(()=>({left:804,top:pillTop+4,width:36,height:34}),{cursor:'pointer'});
pillArrow.parentElement=nativePill;
const collision=browser('https://www.douyin.com/?recommend=1',{feed:nativeFeed,nativeControls:[pillArrow]});
const toggleBox=b=>Object.fromEntries(['left','top','width','height'].map(k=>[k,parseFloat(b.host.style[k])]));
assert.ok(collision.byClass('toggle').style.visibility==='hidden'||!overlaps(toggleBox(collision),nativePill.getBoundingClientRect()),'无标签单控件不得被可点击入口压盖');
pillTop=260;collision.callbacks.resize();while(collision.frame.length)collision.frame.shift()();
assert.equal(collision.host.style.top,'102px','药丸移开后自动回到原定位');
pillTop=48;

// Each drawer gets a distinct player width and x-offset. Drawer names must not select the rule.
function drawerScene(label, x, {unlabelled=false, capsule=true, top=145, modal=false,
  playerWidth=x+88, drawerLeft=x+88, drawerRight=1180, drawerTop=0, drawerHeight=700, drawerOpen=true, playerBackdrop=false}={}) {
  let pillTop=top, shown=capsule, fullPair=true, drawerVisible=drawerOpen, paneLeft=drawerLeft;
  const box=(rect,style={},attrs={})=>{
    const parent=nativeButton(rect,style);
    parent.getAttribute=key=>attrs[key]??null;
    parent.contains=el=>{for(let n=el;n;n=n.parentElement)if(n===parent)return true;return false;};
    parent.getClientRects=()=>[parent.getBoundingClientRect()];
    return parent;
  };
  const player=box(()=>({left:0,top:0,width:playerWidth,height:700}));
  const drawer=box(()=>({left:paneLeft,top:drawerTop,width:drawerRight-paneLeft,height:drawerHeight}),{}, {'aria-label':label});
  if(playerBackdrop){
    const backdrop=box(()=>({left:0,top:0,width:playerWidth,height:700}));
    const video=box(()=>({left:playerWidth/2,top:0,width:playerWidth/2,height:700}));
    video.matches=s=>s.includes('video');
    player.children=[backdrop,video];backdrop.parentElement=video.parentElement=player;
  }
  const shell=box(()=>({left:0,top:0,width:1200,height:800}));
  shell.children=[player,drawer];player.parentElement=drawer.parentElement=shell;
  drawer.computedStyle={get visibility(){return drawerVisible?'visible':'hidden'}};
  player.closest=s=>s.includes('dialog')?shell:null;
  const ai=box(()=>({left:x,top:pillTop+122,width:50,height:48}),{borderRadius:'13px'});
  ai.matches=s=>s.includes('.ai-douyin-entry');
  const avatar=box(()=>({left:x+5,top:pillTop+188,width:40,height:40}));avatar.href=creator.href;
  const pill=box(()=>({left:x+5.5,top:pillTop,width:40,height:104}),{borderRadius:'24px',get visibility(){return shown?'visible':'hidden'}});
  const upWrap=box(()=>({left:x+6,top:pillTop+1,width:39,height:50}));
  const downWrap=box(()=>({left:x+6,top:pillTop+52,width:39,height:51}));
  const up=box(()=>({left:x+9,top:pillTop+5,width:32,height:39}),{cursor:'pointer'},unlabelled?{}:{'aria-label':'上一个视频'});
  const down=box(()=>({left:x+9,top:pillTop+60,width:32,height:39}),{cursor:'pointer'},unlabelled?{}:{title:'下一个视频'});
  const svgUp=box(()=>({left:x+16,top:pillTop+17,width:18,height:12}));
  const svgDown=box(()=>({left:x+16,top:pillTop+71,width:18,height:12}));
  ai.parentElement=avatar.parentElement=pill.parentElement=player;
  upWrap.parentElement=downWrap.parentElement=pill;
  up.parentElement=upWrap;down.parentElement=downWrap;
  svgUp.parentElement=up;svgDown.parentElement=down;
  pill.querySelector=s=>s.includes('svg')?svgUp:null;
  const query=s=>{
    const result=[];
    if(s.includes('video-player-ai'))result.push(ai);
    if(s==='[data-e2e="video-avatar"]')result.push(avatar);
    if(!unlabelled&&s.includes('上一'))result.push(...(fullPair?[up,down]:[up]));
    if(s.includes('svg'))result.push(...(fullPair?[svgUp,svgDown]:[svgUp]));
    return result;
  };
  pill.querySelectorAll=query;
  const distant=box(()=>({left:1110,top:340,width:40,height:104}),{borderRadius:'24px'});
  const remoteUp=box(()=>({left:1114,top:345,width:32,height:39}),{}, {'aria-label':'上一个视频'});
  const remoteDown=box(()=>({left:1114,top:390,width:32,height:39}),{}, {'aria-label':'下一个视频'});
  remoteUp.parentElement=remoteDown.parentElement=distant;distant.parentElement=drawer;
  distant.querySelectorAll=()=>[remoteUp,remoteDown];
  player.querySelectorAll=query;
  shell.querySelectorAll=s=>[...query(s),...(s.includes('上一')?[remoteUp,remoteDown]:[])];
  player.matches=s=>modal&&s==='[data-e2e="video-detail"], [data-e2e="note-detail"]'||feed.matches(s);
  player.getAttribute=feed.getAttribute;
  player.querySelector=s=>s==='a[data-e2e="video-author-name"], a[data-e2e="video-avatar"]'?avatar:null;
  shell.querySelector=()=>null;
  const url=modal?`https://www.douyin.com/?modal_id=${feedId}`:'https://www.douyin.com/?recommend=1';
  const b=browser(url,{feed:player,preview:modal?player:null,nativeControls:[up,down,svgUp,svgDown]});
  const assertedAnchor=(rect,message)=>{
    const cloud=toggleBox(b);
    assert.equal(b.byClass('toggle').style.visibility,'',message+' 可见');
    assert.ok(Math.abs(cloud.left+cloud.width/2-rect.left-rect.width/2)<=1,message+' 中心误差≤1 CSS px');
    assert.equal(cloud.top+cloud.height+12,rect.top,message+' 正上方间距12px');
  };
  return {b,drawer,pill,ai,assertedAnchor,
    move(top){pillTop=top;b.callbacks.resize();while(b.frame.length)b.frame.shift()()},
    showCapsule(value){shown=value;b.callbacks.detect()},
    showPair(value){fullPair=value;b.callbacks.detect()},
    showDrawer(value){drawerVisible=value;b.callbacks.detect()},
    moveDrawer(left){paneLeft=left;b.callbacks.detect()}};
}
for (const [label,x] of [['TA的作品',508],['评论',340],['AI',617],['私信',530],['其他抽屉',630]]) {
  const s=drawerScene(label,x,{unlabelled:label==='AI',modal:label==='私信'});
  s.assertedAnchor(s.pill.getBoundingClientRect(),label);
  assert.ok(toggleBox(s.b).left+toggleBox(s.b).width<=s.drawer.getBoundingClientRect().left,label+' 不能进入抽屉');
  s.showDrawer(false);
  s.assertedAnchor(s.pill.getBoundingClientRect(),label+' 抽屉关闭仍与胶囊同轴');
  s.showCapsule(false);
  s.assertedAnchor(s.ai.getBoundingClientRect(),label+' 胶囊移除后回到 AI 正上方');
}
const noRailTrap=drawerScene('评论',520,{capsule:false}); // 图 4：旁侧存在其他控件也不应吸附
noRailTrap.assertedAnchor(noRailTrap.ai.getBoundingClientRect(),'同列无胶囊时忽略右侧较低的切换胶囊');
const fitsThenHides=drawerScene('私信',510);
activate(fitsThenHides.b);
const railButton=fitsThenHides.b.byClass('toggle');
assert.equal(railButton.getAttribute('aria-expanded'),'true');
fitsThenHides.move(44);
assert.equal(railButton.style.visibility,'hidden','空间不足不向左右迁移');
assert.equal(railButton.getAttribute('aria-expanded'),'false','空间不足应收起原有下载面板');
fitsThenHides.move(145);
fitsThenHides.assertedAnchor(fitsThenHides.pill.getBoundingClientRect(),'空间恢复');
assert.equal(railButton.getAttribute('aria-expanded'),'false','空间恢复不自动撑开面板');
const drawerOverRail=drawerScene('覆盖视频的右抽屉',620,{playerWidth:900,drawerLeft:610,drawerRight:900,drawerOpen:false,playerBackdrop:true});
const overlaidToggle=drawerOverRail.b.byClass('toggle');
drawerOverRail.assertedAnchor(drawerOverRail.pill.getBoundingClientRect(),'背景不构成右抽屉');
for(let cycle=0;cycle<2;cycle++){
  activate(drawerOverRail.b);
  assert.equal(overlaidToggle.getAttribute('aria-expanded'),'true');
  drawerOverRail.moveDrawer(610);
  drawerOverRail.showDrawer(true);
  for(const drawerLeft of [610,450,449]){
    drawerOverRail.moveDrawer(drawerLeft);
    assert.equal(overlaidToggle.style.visibility,'hidden',`抽屉在 ${drawerLeft} 覆盖云朵时始终隐藏`);
    assert.equal(overlaidToggle.getAttribute('aria-expanded'),'false','覆盖时收起已开的面板');
  }
  drawerOverRail.showDrawer(false);
  drawerOverRail.assertedAnchor(drawerOverRail.pill.getBoundingClientRect(),'关闭抽屉后恢复同轴');
  assert.equal(overlaidToggle.getAttribute('aria-expanded'),'false','关闭抽屉后不自动重开面板');
}
const slotOnly=drawerScene('只挡住云朵槽位的右抽屉',620,{playerWidth:900,drawerLeft:610,drawerRight:900,drawerHeight:170});
assert.equal(slotOnly.b.byClass('toggle').style.visibility,'hidden','抽屉只挡云朵没挡 AI 也应隐藏');
const aiOnly=drawerScene('在云朵槽位下方的右抽屉',620,{playerWidth:900,drawerLeft:610,drawerRight:900,drawerTop:200});
aiOnly.assertedAnchor(aiOnly.pill.getBoundingClientRect(),'槽位未被覆盖时仍保留云朵');
const wideScope=drawerScene('分栏边界',340,{playerWidth:900,drawerLeft:380});
assert.equal(wideScope.b.byClass('toggle').style.visibility,'hidden','播放器作用域包含抽屉时仍保留原有右边界');
const singleArrow=drawerScene('其他抽屉',510);
singleArrow.showPair(false);
assert.notEqual(toggleBox(singleArrow.b).top+toggleBox(singleArrow.b).height+12,singleArrow.pill.getBoundingClientRect().top,'单个箭头不是上下胶囊');

const collisionWithoutAI={...nativeFeed,querySelectorAll:s=>s.includes('video-player-ai')?[]:nativeFeed.querySelectorAll(s)};
const pillOnly=browser('https://www.douyin.com/?recommend=1',{feed:collisionWithoutAI,nativeControls:[pillArrow]});
assert.ok(!overlaps(toggleBox(pillOnly),nativePill.getBoundingClientRect()),'没有 AI 时也须避让原生切换键');
for(const computedStyle of [{opacity:'0'},{display:'none'},{visibility:'hidden'}]){
  concealedBranch.computedStyle=computedStyle;
  aiNodes.unshift(concealedAI);
  nativePosition.callbacks.detect();
  aiNodes.shift();
  assert.equal(nativePosition.host.style.top,'102px','即使元素自身可见也应跳过隐藏祖先下的 AI 按钮');
}
const offRailFeed={...nativeFeed,querySelectorAll:s=>s.includes('video-player-ai')?[offRailAI,...aiNodes]:nativeFeed.querySelectorAll(s)};
const offRailPosition=browser('https://www.douyin.com/?recommend=1',{feed:offRailFeed});
assert.equal(offRailPosition.host.style.top,'102px','同轴但不在操作栏附近的 AI 元素不能抢占锚点');
nativeBox={left:790,top:150,width:62,height:58};nativeAI.computedStyle.borderRadius='21px';
nativePosition.callbacks.resize();while(nativePosition.frame.length)nativePosition.frame.shift()();
assert.deepEqual(toggleGeometry(nativePosition),['790px','80px','62px','58px','21px'],'布局改变后采样最新尺寸和圆角');
nativeBox={left:790,top:150,width:38,height:36};nativeAI.computedStyle.borderRadius='6px';
nativePosition.callbacks.detect();
assert.deepEqual(toggleGeometry(nativePosition),['790px','102px','38px','36px','6px'],'不修改原生尺寸与圆角');
nativeAI.computedStyle.visibility=lowerAI.computedStyle.visibility='hidden';nativePosition.callbacks.detect();
assert.deepEqual(toggleGeometry(nativePosition),['798px','104px','44px','44px','11px'],'原生方框消失时回退头像轴线与原版样式');
assert.equal(nativePosition.byClass('toggle').style.backgroundColor,'','AI 消失后清除采样样式');
const namedOnly={...feed,querySelectorAll:s=>s.includes('video-player-ai')?[strayAI,offRailAI]:s.includes('aria-label')?[offRailAI]:[]};
const namedPosition=browser('https://www.douyin.com/?recommend=1',{feed:namedOnly});
assert.deepEqual(toggleGeometry(namedPosition),['950px','28px','50px','50px','14px'],'头像未绘制时仍能定位当前视频的有标记 AI 按钮');
const genericOnly={...feed,querySelectorAll:s=>s.includes('aria-label')?[strayAI]:[]};
const genericPosition=browser('https://www.douyin.com/?recommend=1',{feed:genericOnly});
assert.deepEqual(toggleGeometry(genericPosition),['1136px','150px','44px','44px','11px'],'没有操作栏证据时不能只靠泛 AI 标签吸附');
nativeDigg.getBoundingClientRect=()=>({left:800,top:400,bottom:440,width:40,height:40});
const diggOnly={...nativeFeed,querySelectorAll:s=>s.includes('video-player-digg')?[nativeDigg]:[]};
const diggPosition=browser('https://www.douyin.com/?recommend=1',{feed:diggOnly});
assert.deepEqual(toggleGeometry(diggPosition),['798px','104px','44px','44px','11px'],'没有头像或 AI 时仍沿操作栏轴线定位');
const toggleCSS=nativePosition.elements.find(el=>el.tag==='style').textContent;
assert.match(toggleCSS,/\.toggle\[data-subscribed=true\] svg\{color:#f29ab7}/);
assert.match(nativePosition.byClass('toggle').innerHTML,/stroke-linecap="round" stroke-linejoin="round"/);
assert.match(nativePosition.byClass('toggle').innerHTML,/stroke-width="2\.3".*stroke-width="2\.7"/);
let railRect={width:40,height:40,top:200,bottom:240,left:600};
const changingRail={...feedAuthor,getBoundingClientRect:()=>railRect};
const changingFeed={...feed,querySelector:s=>s==='a[data-e2e="video-author-name"], a[data-e2e="video-avatar"]'||s==='[data-e2e="video-avatar"]'?changingRail:feed.querySelector(s),
  querySelectorAll:s=>s==='[data-e2e="video-avatar"]'||s==='[data-e2e="video-avatar"], [data-e2e="user-info"] a[href*="/user/"]'?[changingRail]:[]};
const positioning=browser('https://www.douyin.com/?recommend=1',{feed:changingFeed});
assert.equal(positioning.host.style.left,'598px');assert.equal(positioning.host.style.top,'144px');
railRect={width:0,height:0,top:0,bottom:0,left:0};positioning.callbacks.detect();
assert.equal(positioning.host.style.left,'598px','切作品时操作栏暂未绘制，不能跳到窗口右侧');
assert.equal(positioning.host.style.top,'144px','操作栏暂未绘制时保留原高度');
railRect={width:40,height:40,top:220,bottom:260,left:750};positioning.callbacks.detect();
assert.equal(positioning.host.style.left,'748px','新操作栏绘制后跟随它的位置');
assert.equal(positioning.host.style.top,'164px');
const temporaryInfo={...feedAuthor,getBoundingClientRect:()=>({width:40,height:40,top:80,bottom:120,left:300})};
const fallbackFeed={...changingFeed,querySelectorAll:s=>s==='[data-e2e="video-avatar"]'?[changingRail]:s==='[data-e2e="user-info"] a[href*="/user/"]'?[temporaryInfo]:[]};
const stablePosition=browser('https://www.douyin.com/?recommend=1',{feed:fallbackFeed});
railRect={width:0,height:0,top:0,bottom:0,left:0};stablePosition.callbacks.detect();
assert.equal(stablePosition.host.style.left,'748px','侧栏暂时隐藏时不能跳到可见的作者信息栏');
assert.equal(stablePosition.host.style.top,'164px');
railRect={width:40,height:40,top:240,bottom:280,left:780};stablePosition.callbacks.detect();
assert.equal(stablePosition.host.style.left,'778px','侧栏恢复后跟随新位置');
assert.equal(stablePosition.host.style.top,'184px');
stablePosition.go(subscribedURL);
railRect={width:0,height:0,top:0,bottom:0,left:0};stablePosition.go('https://www.douyin.com/?recommend=1');
assert.equal(stablePosition.host.style.left,'298px','离开作品页后重置侧栏状态，允许首次使用作者信息栏');
let liveLeft=840, railTop=160;
const liveAvatar={href:'https://live.douyin.com/123',getBoundingClientRect:()=>({width:40,height:40,top:railTop+40,bottom:railTop+80,left:liveLeft})};
const liveRail={parentElement:null,getBoundingClientRect:()=>({width:60,height:300,top:railTop,bottom:railTop+300,left:liveLeft-10}),querySelector:s=>s==='[data-e2e="video-player-digg"]'?digg:null,querySelectorAll:s=>s==='a[href*="live.douyin.com"]'?[liveAvatar]:[]};
const digg={parentElement:liveRail};liveAvatar.parentElement=liveRail;
const liveFeed={...feed,contains:n=>n===liveRail,querySelectorAll:s=>s==='[data-e2e="video-player-digg"]'?[digg]:[]};
const livePosition=browser('https://www.douyin.com/?recommend=1',{feed:liveFeed});
assert.equal(livePosition.host.style.left,'838px','直播头像可作为操作栏定位，不要求作品作者链接');
assert.equal(livePosition.host.style.top,'104px');
liveLeft=620;railTop=120;livePosition.callbacks.detect();
assert.equal(livePosition.host.style.left,'618px','评论布局变化时跟随操作栏');
assert.equal(livePosition.host.style.top,'64px');
positioning.go(subscribedURL);
assert.equal(positioning.host.style.left,'1136px','进入博主页时不能沿用原视频的位置');
const recommendation=browser('https://www.douyin.com/?recommend=1',{feed});
assert.equal(recommendation.host.hidden,false,'推荐流播放作品时显示入口');
assert.equal(recommendation.byClass('creator').textContent,'推荐博主','显示当前推荐作品的博主');
activate(recommendation);
recommendation.find('下载当前作品').click();
assert.equal(body(request(recommendation,'POST','/api/tasks')).link,`https://www.douyin.com/video/${feedId}`,'下载当前推荐作品而不是其他作品');
const hover=browser('https://www.douyin.com/jingxuan',{preview:feed});
assert.equal(hover.host.hidden,true,'首页网格悬停预览不能显示入口');
const invalidFeed=browser('https://www.douyin.com/?recommend=1',{feed:{...feed,getAttribute:()=> '123'}});
assert.equal(invalidFeed.host.hidden,true,'没有有效作品标识的推荐流不能显示入口');
const profileWithBackground=browser(subscribedURL,{feed});
assert.equal(profileWithBackground.host.hidden,false);
assert.equal(profileWithBackground.byClass('creator').textContent,'甲博主','博主页不能识别背景推荐流的博主');
assert.equal(profileWithBackground.find('下载当前作品').disabled,true,'博主页不能下载背景推荐流作品');

const home=browser('https://www.douyin.com/jingxuan');
assert.equal(home.host.hidden,true,'首页网格无作品详情时隐藏入口');
home.go(subscribedURL);
assert.equal(home.host.hidden,false,'博主页显示入口');
assert.equal(home.byClass('creator').textContent,'甲博主','博主页显示真实名字');
activate(home);
assert.ok(request(home,'GET','/api/authors'),'collapsed toggle prefetches author badges only');
const oldHomeState=stateRequest(home);
home.go(authorB);
assert.ok(oldHomeState.aborted,'changing author aborts the previous author-state XHR');
stateReply(home,knownB,[{kind:'author',status:'completed',link:authorB,updated_at:'2026-05-06T07:08:09Z'}]);
stateReply(home,authorA,[{kind:'author',status:'completed',author_id:'a',updated_at:'2025-01-02T03:04:05Z'}],999,oldHomeState);
home.respond(request(home,'GET','/api/authors'),[authorA,knownB]);
await tick();
assert.equal(home.requests.filter(r=>new URL(r.url).pathname==='/api/sender/author-state').length,2,'one state request per author');
assert.equal(home.byClass('creator').textContent,'乙博主','旧请求返回后仍显示当前博主');
assert.ok(home.find('更新当前订阅'),'已订阅的博主显示更新当前订阅');
assert.equal(home.byClass('subscription-state').textContent,'已订阅 · 每7天更新','订阅状态应明确显示已订阅和更新频率');
assert.match(home.byClass('last-success').textContent,/2026/,'最后成功时间匹配当前博主');
assert.doesNotMatch(home.byClass('last-success').textContent,/2025/,'旧博主完成时间不得污染当前状态');
assert.ok(home.byClass('next-check').textContent,'显示下次检查信息');
assert.equal(home.find('查看归档 ↗').href,'http://nas.example:8090/#tasks');
assert.deepEqual(home.elements.find(e=>e.getAttribute('aria-label')==='博主更新周期').children.map(e=>e.value),
  ['once','three_days','weekly','monthly','quarterly','yearly']);
home.page.href=subscribedURL;
home.callbacks['document:click']();home.callbacks.popstate();
assert.equal(home.frame.length,1,'连续事件合并为一帧检测');
home.frame.shift()();
assert.equal(home.byClass('creator').textContent,'甲博主','事件驱动更新当前博主');
home.page.href=authorB;
home.callbacks.mutation([{target:{matches:()=>true},addedNodes:[],removedNodes:[]}]);
assert.equal(home.frame.length,1,'相关页面变化安排检测');
home.frame.shift()();
assert.equal(home.byClass('creator').textContent,'乙博主','页面变化后更新当前博主');

const retry=browser();
activate(retry);
stateRequest(retry).onerror();
await tick();
retry.callbacks.detect();retry.callbacks.detect();retry.callbacks.detect();
assert.equal(retry.requests.filter(r=>new URL(r.url).pathname==='/api/sender/author-state').length,1,'失败后不自动反复请求');
retry.byClass('refresh-state').click();
assert.equal(retry.requests.filter(r=>new URL(r.url).pathname==='/api/sender/author-state').length,2,'失败后手动刷新');
stateReply(retry,authorA);
await tick();

const memoryStorage=()=>{const values=new Map();return {getItem:key=>values.get(key)??null,setItem:(key,value)=>values.set(key,value),removeItem:key=>values.delete(key)}};

const countCacheKey='library_sender_author_cache_v1',standaloneCount=b=>request(b,'GET','/api/author-count');
for(const staleAuthor of [null, {...authorA,enabled:false}, authorA]){
  const now=Date.now(),storage={library_server:'http://nas.example:8090',library_sender_token:'test-token',
    [countCacheKey]:{at:now,rows:[[JSON.stringify(['http://nas.example:8090',subscribedURL]),{state:{author:staleAuthor,at:now-3600000}}]]}};
  const badge=browser(subscribedURL,{storage,now:()=>now}),authorsRequest=request(badge,'GET','/api/authors');
  assert.ok(authorsRequest,'24 小时预览缓存不得阻止折叠态订阅列表请求');
  assert.equal(badge.byClass('toggle').dataset.subscribed,'false','无实时结果前不引用旧缓存点亮');
  badge.respond(authorsRequest,staleAuthor?.enabled?[]:[authorA,knownB]);await tick();
  assert.equal(badge.byClass('toggle').dataset.subscribed,String(!staleAuthor?.enabled),'实时订阅列表优先于持久预览');
  assert.equal(stateRequest(badge),undefined,'折叠态不发送状态查询');
  activate(badge);assert.ok(stateRequest(badge),'展开后保留单博主快速查询');
}
let badgeTime=Date.now();
const racingBadge=browser(subscribedURL,{now:()=>badgeTime});
const earlyBadgeList=request(racingBadge,'GET','/api/authors');
activate(racingBadge);stateReply(racingBadge,authorA);await tick();
racingBadge.respond(earlyBadgeList,[]);await tick();
assert.equal(racingBadge.byClass('toggle').dataset.subscribed,'true','晚到的旧请求不能覆盖新的单博主结果');
activate(racingBadge);badgeTime+=61000;racingBadge.callbacks.detect();
racingBadge.respond(request(racingBadge,'GET','/api/authors'),[]);await tick();
assert.equal(racingBadge.byClass('toggle').dataset.subscribed,'false','稍后刷到的名单可以反映在别处的退订');
const switchedNAS=browser();activate(switchedNAS);
const oldNASState=stateRequest(switchedNAS),oldNASAuthors=request(switchedNAS,'GET','/api/authors');
const settingsTab=browser(subscribedURL,{storage:switchedNAS.storage});
settingsTab.elements.find(el=>el.type==='url').value='https://other.example';
settingsTab.elements.find(el=>el.tag==='form').submit();
stateReply(switchedNAS,authorA,[],99,oldNASState);
switchedNAS.respond(oldNASAuthors,[authorA]);await tick();
assert.equal(switchedNAS.storage[countCacheKey],undefined,'迟到的旧 NAS 响应不得写入共享缓存');
assert.notEqual(switchedNAS.byClass('work-count').textContent,'· 共 99 个作品');
assert.notEqual(switchedNAS.byClass('subscription-state').textContent,'已订阅 · 每季度更新');
switchedNAS.callbacks.detect();
assert.equal(new URL(stateRequest(switchedNAS).url).origin,'https://other.example','另一标签切换 NAS 后自动查询新连接');
stateReply(switchedNAS,null,[],23);await tick();
assert.equal(switchedNAS.byClass('subscription-state').textContent,'未订阅');
assert.equal(switchedNAS.byClass('work-count').textContent,'· 共 23 个作品');

for(const count of [{count:43,source:'stale_cache',cached:true},{count:43,source:'cache',cached:true,stale:true}]){
  const staleCount=browser();activate(staleCount);
  staleCount.respond(stateRequest(staleCount),{matched:false,author:null,tasks:[],author_count:count,server_ts:1793448000});await tick();
  assert.equal(staleCount.byClass('work-count').textContent,'· 共 43 个作品','旧数量可即时兜底显示');
  assert.ok(staleCount.storage[countCacheKey].rows.every(([,row])=>!row.count),'状态接口旧数量不写入本地新鲜缓存');
  const update=standaloneCount(staleCount);
  assert.ok(update,'旧数量不能阻止独立计数请求');
  staleCount.respond(update,{sec_uid:subscribedURL.split('/').pop(),count:43,source:'stale_cache',cached:true,stale:true});await tick();
  assert.ok(staleCount.storage[countCacheKey].rows.every(([,row])=>!row.count),'独立接口返回旧数量也不续期');
  const recheck=browser(subscribedURL,{storage:staleCount.storage});activate(recheck);
  stateReply(recheck,null,[],null);await tick();
  assert.ok(standaloneCount(recheck),'新标签不复用旧数量的本地 TTL');
}

const manualCount=browser();activate(manualCount);
const initialCountState=stateRequest(manualCount);
stateReply(manualCount,authorA,[],44);await tick();
assert.equal(standaloneCount(manualCount),undefined);
manualCount.byClass('refresh-state').click();
assert.notEqual(stateRequest(manualCount),initialCountState,'手动刷新重新核对订阅状态');
stateReply(manualCount,authorA,[],44);await tick();
const manualRequest=standaloneCount(manualCount);
assert.ok(manualRequest,'手动刷新绕过本地新鲜计数');
assert.equal(new URL(manualRequest.url).searchParams.get('refresh'),'1');
manualCount.respond(manualRequest,{sec_uid:subscribedURL.split('/').pop(),count:45,source:'upstream',cached:false,stale:false});await tick();
assert.equal(manualCount.byClass('work-count').textContent,'· 共 45 个作品');

const noUpdate=browser();activate(noUpdate);
stateReply(noUpdate,authorA,[
  {kind:'author',status:'completed',updated_at:'2025-01-02T03:04:05Z'},
  {kind:'author',status:'no_update',updated_at:'2026-05-06T07:08:09Z'}
]);await tick();
assert.match(noUpdate.byClass('last-success').textContent,/2026/,'无新增检查是最近一次成功');

const baseTime=1793448000000;
let clock=baseTime;
const fallbackStorage=memoryStorage(),noGM=browser(subscribedURL,{localStorage:fallbackStorage,failCacheStorage:true,now:()=>clock});
activate(noGM);stateReply(noGM,authorA,[],55);await tick();
assert.equal(noGM.storage[countCacheKey],undefined);
assert.ok(fallbackStorage.getItem(countCacheKey),'localStorage fallback when GM write fails');
clock+=11*60*1000;
const noGMReload=browser(subscribedURL,{localStorage:fallbackStorage,failCacheStorage:true,now:()=>clock});
activate(noGMReload);
assert.equal(noGMReload.byClass('subscription-state').textContent,'已订阅 · 每季度更新','stale state remains visible while revalidating');
assert.equal(noGMReload.byClass('work-count').textContent,'· 共 55 个作品');
noGMReload.find('更新当前订阅').click();
assert.equal(request(noGMReload,'POST','/api/authors/a/check'),undefined,'persisted fallback state cannot authorize writes before revalidation');
stateReply(noGMReload,authorA,[],null);await tick();
assert.ok(request(noGMReload,'POST','/api/authors/a/check'));
clock=baseTime+6*60*60*1000+1;
const countExpired=browser(subscribedURL,{localStorage:fallbackStorage,failCacheStorage:true,now:()=>clock});
activate(countExpired);stateReply(countExpired,authorA,[],null);await tick();
assert.ok(standaloneCount(countExpired),'successful count expires after six hours');
clock+=24*60*60*1000+1;
const oldCached=browser(subscribedURL,{localStorage:fallbackStorage,failCacheStorage:true,now:()=>clock});
activate(oldCached);
assert.equal(oldCached.byClass('subscription-state').textContent,'核对中…','state never survives more than 24 hours');
const seedRows=Array.from({length:300},(_,i)=>[JSON.stringify(['http://nas.example:8090','https://www.douyin.com/user/seed_'+i]),{count:{value:i,expires:baseTime+60000}}]);
const boundedStore={library_server:'http://nas.example:8090',library_sender_token:'test-token',[countCacheKey]:{at:baseTime,rows:seedRows}};
const bounded=browser(subscribedURL,{storage:boundedStore,now:()=>baseTime});
activate(bounded);stateReply(bounded,authorA,[],60);await tick();
assert.equal(boundedStore[countCacheKey].rows.length,300);
assert.equal(boundedStore[countCacheKey].rows[0][0],seedRows[1][0],'persistent LRU evicts the least recent author');
const accessedStore={...boundedStore,[countCacheKey]:{at:baseTime,rows:seedRows}};
const accessed=browser('https://www.douyin.com/user/seed_0',{storage:accessedStore,now:()=>baseTime});
accessed.go(subscribedURL);
activate(accessed);stateReply(accessed,authorA,[],60);await tick();
assert.equal(accessedStore[countCacheKey].rows[0][0],seedRows[2][0],'durable LRU preserves an entry read from cache before the next save');


const legacyStorage=memoryStorage(),legacy=browser(subscribedURL,{sessionStorage:legacyStorage});
activate(legacy);
stateRequest(legacy).onload({status:404,responseText:'not found'});
await tick();
const legacyAuthors=request(legacy,'GET','/api/authors'), legacyTasks=request(legacy,'GET','/api/tasks');
assert.equal(new URL(legacyTasks.url).search,'?summary=true','legacy fallback never fetches the full task list');
legacy.respond(legacyAuthors,[authorA,knownB]);legacy.respond(legacyTasks,[]);
await tick();
assert.equal(legacy.byClass('subscription-state').textContent,'已订阅 · 每季度更新');
const legacyFirst=stateRequest(legacy);
legacy.go(authorB);
assert.equal(stateRequest(legacy),legacyFirst,'404 is remembered for later authors');
legacy.respond(request(legacy,'GET','/api/authors'),[authorA,knownB]);
legacy.respond(request(legacy,'GET','/api/tasks'),[]);
await tick();
assert.equal(legacy.byClass('subscription-state').textContent,'已订阅 · 每7天更新');
const legacyReload=browser(subscribedURL,{sessionStorage:legacyStorage});
activate(legacyReload);
assert.equal(stateRequest(legacyReload),undefined,'legacy capability survives navigation in the same tab');
assert.equal(new URL(request(legacyReload,'GET','/api/tasks').url).search,'?summary=true');

const once=browser();
activate(once);
select(once,'once');
stateReply(once,authorA);
await tick();
assert.equal(once.elements.find(e=>e.getAttribute('aria-label')==='博主更新周期').value,'once','载入结果不能覆盖用户已选择的周期');
const onceButton=once.byClass('submit-plan');
assert.equal(onceButton.textContent,'下载博主一次');
onceButton.click();
await tick();
const oncePatch=request(once,'PATCH','/api/authors/a');
assert.equal(body(oncePatch).frequency,'once');
assert.equal(request(once,'POST','/api/authors/a/check'),undefined,'保存周期成功前不能提交检查');
once.respond(oncePatch,{...authorA,enabled:false});
await tick();
once.respond(request(once,'POST','/api/authors/a/check'),{id:'task-a'});
await tick();
assert.equal(onceButton.dataset.state,'submitted');
assert.equal(onceButton.textContent,'已提交');
once.go(authorB);
assert.notEqual(onceButton.dataset.state,'submitted','切作者清除提交状态');

const scheduled=browser(authorB);
activate(scheduled);
stateReply(scheduled,null);
await tick();
select(scheduled,'weekly');
const plan=scheduled.byClass('submit-plan');
assert.equal(plan.textContent,'下载博主并订阅');
plan.click();
await tick();
const create=request(scheduled,'POST','/api/authors');
assert.equal(body(create).url,authorB);
assert.equal(body(create).name,'乙博主');
assert.equal(body(create).frequency,'weekly');
assert.equal(request(scheduled,'POST','/api/authors/b/check'),undefined);
scheduled.respond(create,knownB);
await tick();
const check=request(scheduled,'POST','/api/authors/b/check');
assert.ok(check,'创建成功后提交检查');
check.onerror();
await tick();
assert.notEqual(plan.dataset.state,'submitted','检查失败不能把部分成功显示为已提交');

const moving=browser();
activate(moving);
stateReply(moving,authorA);
await tick();
select(moving,'weekly');
const movingPlan=moving.byClass('submit-plan');
movingPlan.click();
await tick();
const oldPatch=request(moving,'PATCH','/api/authors/a');
const movingServer=moving.elements.find(el=>el.type==='url');
movingServer.value='https://new.example';moving.elements.find(el=>el.tag==='form').submit();
moving.respond(oldPatch,authorA);
await tick();
const oldCheck=request(moving,'POST','/api/authors/a/check');
assert.equal(new URL(oldCheck.url).origin,'http://nas.example:8090','处理中切换网站不会把检查发送到新网站');
moving.respond(oldCheck,{id:'old-task'});
await tick();
assert.notEqual(movingPlan.dataset.state,'submitted','旧网站的结果不能显示为新网站已提交');

const direct=browser(authorB);
activate(direct);
stateReply(direct,knownB);
await tick();
direct.find('更新当前订阅').click();
assert.ok(request(direct,'POST','/api/authors/b/check'),'已登记博主直接提交检查，不改订阅');
assert.equal(request(direct,'PATCH','/api/authors/b'),undefined);
assert.equal(request(direct,'POST','/api/authors'),undefined,'更新当前订阅不能创建或修改订阅');
direct.respond(request(direct,'POST','/api/authors/b/check'),{id:'task-b'});
await tick();
assert.equal(direct.byClass('creator-status').dataset.state,'submitted','提交反馈不等待状态刷新');
assert.equal(direct.requests.filter(r=>new URL(r.url).pathname==='/api/sender/author-state').length,2,'提交后重新获取下次检查时间');
stateReply(direct,{...knownB,next_check:1924992000});
await tick();
assert.match(direct.byClass('next-check').textContent,/2031/,'显示网站重新安排的检查时间');
direct.byClass('refresh-state').click();
stateReply(direct,knownB);
await tick();
direct.find('更新当前订阅').click();
assert.equal(direct.requests.filter(r=>r.method==='POST'&&r.url.endsWith('/api/authors/b/check')).length,2,'手动刷新后可再次提交');
direct.respond(request(direct,'POST','/api/authors/b/check'),{id:'task-b2'});
await tick();
const serverInput=direct.elements.find(el=>el.type==='url'), form=direct.elements.find(el=>el.tag==='form');
serverInput.value='https://other.example';form.submit();
direct.find('下载全部作品').click();
stateReply(direct,knownB);
await tick();
const directOther=direct.requests.findLast(r=>r.method==='POST'&&r.url.startsWith('https://other.example'));
assert.ok(directOther,'切换网站后同一博主仍可提交');

const changedToken=browser();
activate(changedToken);
stateReply(changedToken,authorA);
await tick();
changedToken.find('更新当前订阅').click();
const oldTokenCheck=request(changedToken,'POST','/api/authors/a/check');
changedToken.elements.find(el=>el.type==='password').value='new-test-token';
changedToken.elements.find(el=>el.tag==='form').submit();
changedToken.respond(oldTokenCheck,{id:'old-token-task'});
await tick();
assert.notEqual(changedToken.byClass('creator-status').dataset.state,'submitted','同网站更换密钥后旧响应不能显示提交成功');
assert.doesNotMatch(changedToken.byClass('status').textContent,/已提交/);

const staleState=browser();
activate(staleState);
stateReply(staleState,authorA);
await tick();
staleState.byClass('refresh-state').click();
const oldState=stateRequest(staleState);
staleState.find('更新当前订阅').click();
staleState.respond(request(staleState,'POST','/api/authors/a/check'),{id:'new-task'});
await tick();
assert.ok(oldState.aborted,'write confirmation cancels the older revalidation');
stateReply(staleState,{...authorA,next_check:1924992000},[{kind:'author',status:'queued'}]);
await tick();
stateReply(staleState,authorA,[],undefined,oldState);
await tick();
assert.match(staleState.byClass('next-check').textContent,/2031/,'较早的状态请求不能覆盖提交后的新计划');

const missingAuthor=browser();
activate(missingAuthor);
stateReply(missingAuthor,null,[]);
await tick();
missingAuthor.go(`https://www.douyin.com/video/${sample}`);
assert.equal(missingAuthor.byClass('last-success').textContent,'暂无记录','未识别作者时不能把短链接任务当作当前作者');

const inactive=browser(authorB);
activate(inactive);
stateReply(inactive,{...knownB,enabled:false});
await tick();
assert.equal(inactive.byClass('subscription-state').textContent,'未订阅','已登记但未启用的博主显示未订阅');
assert.ok(inactive.find('下载全部作品'),'已登记但未订阅时显示下载全部作品');
inactive.find('下载全部作品').click();
assert.ok(request(inactive,'POST','/api/authors/b/check'),'已登记未订阅博主可直接提交下载');
assert.equal(request(inactive,'PATCH','/api/authors/b'),undefined,'下载全部作品不能启用订阅');
assert.equal(request(inactive,'POST','/api/authors'),undefined,'下载全部作品不能创建订阅');

const unknown=browser(authorB);
activate(unknown);
stateReply(unknown,null);
await tick();
assert.ok(unknown.find('下载全部作品'),'未知博主显示下载全部作品');
unknown.find('下载全部作品').click();
const authorTask=request(unknown,'POST','/api/tasks');
assert.equal(body(authorTask).kind,'author');
assert.equal(body(authorTask).link,authorB);
assert.equal(request(unknown,'POST','/api/authors'),undefined,'直接更新不改变订阅');
assert.equal(request(unknown,'PATCH','/api/authors/b'),undefined,'未订阅博主下载全部作品不能开启订阅');

const detail=browser(`https://www.douyin.com/video/${sample}`);
activate(detail);
detail.find('下载当前作品').click();
const detailTask=request(detail,'POST','/api/tasks');
assert.equal(body(detailTask).kind,'detail');
assert.equal(body(detailTask).link,`https://www.douyin.com/video/${sample}`);

const feedDetail=browser('https://www.douyin.com/?recommend=1',{feed});
activate(feedDetail);stateReply(feedDetail);await tick();
const beforeDetailWrite=stateRequest(feedDetail);
feedDetail.find('下载当前作品').click();
feedDetail.respond(request(feedDetail,'POST','/api/tasks'),{id:'feed-detail'});
await tick();
assert.notEqual(stateRequest(feedDetail),beforeDetailWrite,'提交单条作品同样核对当前作者状态');
const detailCache=browser('https://www.douyin.com/?recommend=1',{feed,storage:{...compactState.storage,
  [countCacheKey]:{at:Date.now(),rows:[[JSON.stringify(['http://nas.example:8090',creator.href]),{state:{author:{...authorA,id:'unverified',url:creator.href},at:Date.now()}}]]}}});
activate(detailCache);
detailCache.find('下载当前作品').click();
detailCache.respond(request(detailCache,'POST','/api/tasks'),{id:'cached-detail'});
await tick();
assert.equal(new URL(stateRequest(detailCache).url).searchParams.get('author_id'),null,'detail writes cannot promote an unverified persisted author ID');


let liveWorkId=feedId;
const liveNode={textContent:'直播博主',__reactFiber$test:{memoizedProps:{awemeInfo:{awemeId:feedId,authorInfo:{secUid:'MS4wLjABAAAA_fixture_05_synthetic'}}}}};
const liveCard={...feed,getAttribute:()=>liveWorkId,querySelector:s=>s==='[data-e2e="feed-video-nickname"]'?{textContent:'直播博主'}:null,querySelectorAll:()=>[]};
const liveBrowser=()=>browser('https://www.douyin.com/?recommend=1',{feed:liveCard,pageDocument:{querySelector:()=>({querySelector:()=>liveNode})}});
const liveAuthor='https://www.douyin.com/user/MS4wLjABAAAA_fixture_05_synthetic';
const liveDownload=liveBrowser();activate(liveDownload);
stateReply(liveDownload,null);await tick();
assert.equal(liveDownload.find('下载全部作品').disabled,false,'直播头像无主页链接时仍可下载作者作品');
liveDownload.find('下载全部作品').click();
assert.equal(body(request(liveDownload,'POST','/api/tasks')).link,liveAuthor,'detect通过页面环境读取当前作品作者后提交主页，不能发直播间');
liveDownload.respond(request(liveDownload,'POST','/api/tasks'),{id:'live-once'});await tick();
const livePlan=liveBrowser();activate(livePlan);
stateReply(livePlan,null);await tick();
select(livePlan,'weekly');livePlan.find('下载博主并订阅').click();
assert.equal(body(request(livePlan,'POST','/api/authors')).url,liveAuthor);
assert.equal(body(request(livePlan,'POST','/api/authors')).frequency,'weekly');
livePlan.respond(request(livePlan,'POST','/api/authors'),{id:'live-author',url:liveAuthor,enabled:true,interval_minutes:10080});await tick();
assert.ok(request(livePlan,'POST','/api/authors/live-author/check'),'直播博主订阅保存后仍会提交一次更新');
livePlan.respond(request(livePlan,'POST','/api/authors/live-author/check'),{id:'live-weekly'});await tick();
liveWorkId=sample;liveDownload.callbacks.detect();
assert.equal(liveDownload.find('下载全部作品').disabled,true,'切到另一作品时不能复用旧React作者');
assert.equal(liveDownload.find('下载博主一次').disabled,true);
const countBrowser=options=>{
  let workId=feedId;
  const authorNode={...feedAuthor,href:subscribedURL};
  const scope={...feed,getAttribute:name=>name==='data-e2e-vid'?workId:null,querySelector:s=>s==='a[data-e2e="video-author-name"], a[data-e2e="video-avatar"]'?authorNode:feed.querySelector(s)};
  const b=browser('https://www.douyin.com/?recommend=1',{feed:scope,...options});
  return {...b,setAuthor(link){authorNode.href=link;b.callbacks.detect();},setVideo(id){workId=id;b.callbacks.detect();}};
};
const countRequest=b=>request(b,'GET','/api/author-count');
const countReply=(b,r,count,author=subscribedURL)=>b.respond(r,{sec_uid:author.split('/').pop(),count});

const sameAuthor=countBrowser();
sameAuthor.setVideo(sample);
assert.equal(sameAuthor.delays.filter(ms=>ms===150).length,1,'同一博主的下一条作品不能重置 150ms 防抖');
sameAuthor.frame.shift()();
const sameAuthorCount=countRequest(sameAuthor);
sameAuthor.setVideo(feedId);
assert.equal(countRequest(sameAuthor),sameAuthorCount,'同作者切作品不重复发计数请求');
assert.equal(sameAuthorCount.aborted,undefined);
assert.equal(stateRequest(sameAuthor),undefined,'收起面板不读取任务状态');

const counts=countBrowser();
assert.equal(countRequest(counts),undefined,'面板关闭时先等作者稳定');counts.frame.shift()();assert.ok(countRequest(counts),'面板关闭时后台预读作品数量');activate(counts);countReply(counts,countRequest(counts),1234);await tick();
assert.equal(counts.byClass('work-count').textContent,'· 共 1,234 个作品');
assert.equal(counts.profileRequests.length,0,'推荐页不能抓博主页或要求跳转主页');
assert.equal(new URL(countRequest(counts).url).origin,'http://nas.example:8090');
assert.equal(new URL(countRequest(counts).url).searchParams.get('sec_uid'),subscribedURL.split('/').pop());
assert.equal(countRequest(counts).headers.Authorization,'Bearer test-token','计数请求只向已配置收藏库发送认证');
assert.equal(countRequest(counts).timeout,10000,'超时后及时显示不可用');
counts.callbacks.detect();counts.callbacks.detect();await tick();assert.equal(counts.requests.filter(r=>new URL(r.url).pathname==='/api/author-count').length,1,'重复检测复用当前博主数量');
let feedVisible=true;
const transitionFeed={...feed,getBoundingClientRect:()=>feedVisible?{width:1000,height:700,top:0,bottom:700,left:0}:{width:0,height:0,top:0,bottom:0,left:0}};
const transitionCount=browser('https://www.douyin.com/?recommend=1',{feed:transitionFeed});activate(transitionCount);
feedVisible=false;transitionCount.callbacks.detect();
assert.equal(transitionCount.elements.find(el=>el.getAttribute('aria-label')==='抖音收藏库下载面板').hidden,false,'刷到下一条的空帧不能收起已打开的面板');
assert.equal(transitionCount.find('下载当前作品').disabled,true,'切换中不能提交上一条作品');
feedVisible=true;transitionCount.callbacks.detect();
stateReply(transitionCount);await tick();
countReply(transitionCount,countRequest(transitionCount),321,creator.href);await tick();
assert.equal(transitionCount.byClass('work-count').textContent,'· 共 321 个作品','新作品就绪后继续读取，无需重开面板');
const switching=countBrowser();activate(switching);stateReply(switching);await tick();const oldCount=countRequest(switching);
switching.setAuthor(authorB);assert.equal(switching.byClass('work-count').textContent,'· 数量读取中…','换作者立即清除前一位数量');
assert.ok(oldCount.aborted,'changing author aborts the old standalone count XHR');
countReply(switching,oldCount,999);await tick();assert.equal(switching.byClass('work-count').textContent,'· 数量读取中…','前一博主的迟到响应不能覆盖当前博主');
stateReply(switching);await tick();
countReply(switching,countRequest(switching),47,authorB);await tick();assert.equal(switching.byClass('work-count').textContent,'· 共 47 个作品');
switching.setAuthor(subscribedURL);
assert.equal(switching.byClass('work-count').textContent,'· 数量读取中…','aborted response must not be stored for a later visit');
stateReply(switching,null,[],0);await tick();
assert.equal(switching.byClass('work-count').textContent,'· 共 0 个作品','资料明确返回零作品可显示0');
const unavailable=countBrowser();activate(unavailable);stateReply(unavailable);await tick();
unavailable.respond(countRequest(unavailable),{detail:'暂时无法读取'},503);await tick();
assert.equal(unavailable.byClass('work-count').textContent,'· 数量暂不可用');
assert.equal(unavailable.find('下载全部作品').disabled,false,'数量读取失败不能阻止下载');
const freshFailure=countBrowser({storage:unavailable.storage});activate(freshFailure);stateReply(freshFailure);await tick();
assert.ok(countRequest(freshFailure),'failure cooldown is not persisted');
const refreshedCount=countBrowser();activate(refreshedCount);stateReply(refreshedCount);await tick();
const beforeRefresh=countRequest(refreshedCount);
refreshedCount.byClass('refresh-state').click();
assert.ok(beforeRefresh.aborted,'manual refresh cancels the superseded count');
stateReply(refreshedCount,null,[],48);await tick();
countReply(refreshedCount,beforeRefresh,47);await tick();
assert.equal(refreshedCount.byClass('work-count').textContent,'· 共 48 个作品','同一作者的旧请求不能覆盖刷新后的新数量');
assert.notEqual(countRequest(refreshedCount),beforeRefresh,'手动刷新发起新的独立计数请求');
let localInfo=null;
const localDoc={querySelector(){return null},querySelectorAll(){return localInfo?[{__reactFiber$test:{memoizedProps:{userInfo:localInfo,currentTab:'post',setCurrentTab(){}}}}]:[]}};
const localCount=browser(subscribedURL,{pageDocument:localDoc});activate(localCount);await tick();
assert.equal(localCount.profileRequests.length,0,'当前主页尚未就绪时也不能另抓一次主页');
localInfo={secUid:subscribedURL.split('/').pop(),awemeCount:70};localCount.callbacks.detect();
assert.equal(localCount.byClass('work-count').textContent,'· 共 70 个作品','资料稍后渲染成功时自动恢复，不被空缓存锁住');
assert.equal(localCount.profileRequests.length,0,'当前主页直接读取已有数据');

stateReply(localCount,null,[],12);await tick();
assert.equal(localCount.byClass('work-count').textContent,'· 共 70 个作品','本页 Fiber 优先于服务端缓存');
assert.equal(countRequest(localCount),undefined,'本页已有作品数则跳过独立请求');

localCount.go(authorB);assert.equal(localCount.byClass('work-count').textContent,'· 数量读取中…','切换URL先于资料更新时不能借用旧作者');
localInfo={secUid:authorB.split('/').pop(),awemeCount:71};localCount.callbacks.detect();
assert.equal(localCount.byClass('work-count').textContent,'· 共 71 个作品');
assert.equal(localCount.profileRequests.length,0);
for(const bad of [{sec_uid:authorB.split('/').pop(),count:7},{sec_uid:subscribedURL.split('/').pop(),count:-1},{sec_uid:subscribedURL.split('/').pop(),count:'1.2万'}]){
 const invalidCount=countBrowser();activate(invalidCount);stateReply(invalidCount);await tick();invalidCount.respond(countRequest(invalidCount),bad);await tick();
 assert.equal(invalidCount.byClass('work-count').textContent,'· 数量暂不可用','拒绝错误作者或无效数量');
 invalidCount.callbacks.detect();assert.equal(invalidCount.requests.filter(r=>new URL(r.url).pathname==='/api/author-count').length,1,'失败不自动循环请求');
}
const commentsError=browser(`https://www.douyin.com/video/${sample}`);activate(commentsError);
const scriptVersion=readFileSync(script,'utf8').match(/^\/\/ @version\s+(\S+)/m)?.[1];
assert.equal(scriptVersion,'1.13.13');
assert.ok(scriptVersion&&commentsError.find(`助手 ${scriptVersion}`),'面板显示当前助手版本');
commentsError.find('保存评论').click();
await until(()=>request(commentsError,'POST',`/api/works/${sample}/comments/browser`));
commentsError.respond(request(commentsError,'POST',`/api/works/${sample}/comments/browser`),{detail:'评论分页已过期，请重新开始'},409);await tick();
assert.ok(commentsError.find('评论分页已过期，请重新开始'),'评论冲突显示服务端具体原因');
function commentPage() {
  const sent=[];
  class XHR {
    constructor(){this.events={};sent.push(this);}
    open(method,url){this.method=method;this.url=url;}
    setRequestHeader(){}
    addEventListener(name,fn){(this.events[name]??=[]).push(fn);}
    send(){this.sent=true;}
    abort(){this.aborted=true;this.onabort?.();}
  }
  return {sent,window:{XMLHttpRequest:XHR,Headers,fetch:async()=>({url:''}),localStorage:{getItem:()=>''},getComputedStyle:()=>({display:'block',visibility:'visible'})}};
}
const commentToken='a'.repeat(32),commentPath=`/api/works/${sample}/comments/browser`,commentTemplateURL=`https://www.douyin.com/aweme/v1/web/comment/list/?aweme_id=${sample}`;
const captcha={visible:false,getBoundingClientRect:()=>({width:100,height:100})};
const rootOnly=commentPage(),rootOnlyBrowser=browser(`https://www.douyin.com/video/${sample}`,{pageContext:rootOnly.window,captcha,onCommentClaim(){const naturalRoot=new rootOnly.window.XMLHttpRequest();naturalRoot.open('GET',commentTemplateURL);naturalRoot.send();}});
rootOnlyBrowser.find('保存评论').click();await until(()=>request(rootOnlyBrowser,'POST',commentPath));
rootOnlyBrowser.respond(request(rootOnlyBrowser,'POST',commentPath),{work_id:sample,token:commentToken,account_role:'secondary',status:{operation:'browser'},next:{root_id:'123',cursor:0}});
await until(()=>rootOnlyBrowser.find('请在当前作品手动展开一组回复后继续，借用当前登录浏览器保存。'));
assert.equal(rootOnly.sent.length,1,'只有一级模板时不能自行发出回复请求');
rootOnlyBrowser.find('停止补抓').click();
const protectedPage=commentPage(),protectedBrowser=browser(`https://www.douyin.com/video/${sample}`,{pageContext:protectedPage.window,captcha,onCommentClaim(){const observed=new protectedPage.window.XMLHttpRequest();observed.open('GET',commentTemplateURL);observed.send();}});
protectedBrowser.find('保存评论').click();await until(()=>request(protectedBrowser,'POST',commentPath));
const rootSession={work_id:sample,token:commentToken,account_role:'secondary',status:{operation:'browser'},next:{root_id:'',cursor:0}};
protectedBrowser.respond(request(protectedBrowser,'POST',commentPath),rootSession);
await until(()=>protectedPage.sent.length>=2&&protectedPage.sent.at(-1).sent);
const pendingXHR=protectedPage.sent.at(-1);
captcha.visible=true;protectedBrowser.callbacks.watchCaptcha();await until(()=>pendingXHR.aborted);
await until(()=>request(protectedBrowser,'POST',commentPath+'/'+commentToken+'/finish'));const blockedFinish=request(protectedBrowser,'POST',commentPath+'/'+commentToken+'/finish');
assert.equal(body(blockedFinish).status,'blocked');
protectedBrowser.respond(blockedFinish,{});await tick();captcha.visible=false;protectedBrowser.callbacks.detect();await tick();
assert.equal(protectedPage.sent.length,2,'验证消失后不自动恢复请求');
const blockedBeforeStart=commentPage();captcha.visible=true;
const blockedBrowser=browser(`https://www.douyin.com/video/${sample}`,{pageContext:blockedBeforeStart.window,captcha});
blockedBrowser.find('保存评论').click();await tick();
assert.equal(request(blockedBrowser,'POST',commentPath),undefined,'已有验证时不创建新补抓任务');
assert.equal(blockedBeforeStart.sent.length,0,'已有验证时不发抖音请求');captcha.visible=false;
console.log('PASS: 作品/作者识别、直播博主下载与订阅、单博主缓存/降级/取消、作品总数与切换隔离、订阅与提交反馈、媒体凭据边界、视图暂停、图集边界');

{
  const anchor={left:600,top:264,width:44,height:44,radius:12};
  const pill={left:602,top:152,width:40,height:94};
  const bounds={width:1200,height:800};
  const locked={reference:pill,left:0,right:650,top:0,bottom:780};
  const slot=senderPosition(anchor,bounds,300,[pill],locked);
  assert.equal(slot.left+slot.width/2,622);
  assert.equal(slot.top+slot.height+12,pill.top);
  assert.equal(slot.closePanel,false);
  const narrow=senderPosition(anchor,bounds,300,[pill],{...locked,right:638});
  assert.equal(narrow.blocked,true);
  assert.equal(narrow.closePanel,true);
  assert.equal(narrow.left,slot.left,'边界收窄不得水平回退');
  const covered=senderPosition(anchor,bounds,300,[pill,{left:slot.left,top:slot.top,width:44,height:44}],locked);
  assert.equal(covered.blocked,true);
  assert.equal(covered.left,slot.left,'槽位被原生控件占据不得横跳');
  const compactAI={...anchor,left:110},compactPill={...pill,left:112};
  const compact=senderPosition(compactAI,bounds,300,[compactPill],{...locked,right:250,reference:compactPill});
  assert.equal(compact.blocked,false,'原生按钮有位置');
  assert.equal(compact.closePanel,true,'不能用竖向面板盖住上下切换箭头');
}
