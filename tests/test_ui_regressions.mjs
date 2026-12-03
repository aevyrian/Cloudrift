import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import vm from 'node:vm';

const source=readFileSync(new URL('../app/static/app.js',import.meta.url),'utf8');
const helpers=createRequire(import.meta.url)('../app/static/app.js');
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const work=id=>({id,type:'视频',author:'作者',files:[{name:`${id}.mp4`,url:`/api/media/${id}/0`}]});

function browser(){
  const frames=[], listeners={}, notices=[];
  let requested=[], pending;
  const requests=[];
  class Node {
    constructor(tag='div',name='',text=''){this.tagName=tag.toUpperCase();this.className=name;this.textContent=text;this.children=[];this.dataset={};this.style={};this.hidden=false;this.paused=true;this.ended=false;this.events={};this.attrs={};}
    append(...nodes){for(const n of nodes){n.parentElement=this;this.children.push(n)}}
    prepend(n){n.parentElement=this;this.children.unshift(n)}
    replaceChildren(...nodes){for(const n of this.children)n.parentElement=null;this.children=[];this.append(...nodes)}
    remove(){if(this.parentElement){this.parentElement.children=this.parentElement.children.filter(n=>n!==this);this.parentElement=null}}
    setAttribute(key,val){this.attrs[key]=String(val)}
    getAttribute(key){return this.attrs[key]??null}
    removeAttribute(key){delete this.attrs[key]}
    addEventListener(event,fn){(this.events[event]??=[]).push(fn)}
    dispatch(event){for(const fn of this.events[event]||[])fn({target:this,preventDefault(){}})}
    click(){this.dispatch('click')}
    querySelector(selector){return this.querySelectorAll(selector)[0]||null}
    querySelectorAll(selector){const result=[];const test=n=>selector==='video'?n.tagName==='VIDEO':selector==='button'?n.tagName==='BUTTON':selector.startsWith('.')?n.className.split(/\s+/).includes(selector.slice(1)):false;const visit=n=>{for(const child of n.children){if(test(child))result.push(child);visit(child)}};visit(this);return result}
    getBoundingClientRect(){return {height:0,top:0,bottom:0}}
    get isConnected(){for(let n=this;n;n=n.parentElement)if(n===feed)return true;return false}
    get nextElementSibling(){const siblings=this.parentElement?.children||[];return siblings[siblings.indexOf(this)+1]||null}
    get previousElementSibling(){const siblings=this.parentElement?.children||[];return siblings[siblings.indexOf(this)-1]||null}
    scrollIntoView(){feed.scrollTop=feed.children.indexOf(this)*feed.clientHeight;requested.push(this.dataset.work)}
    play(){this.paused=false;return Promise.resolve()}
    pause(){this.paused=true}
    load(){}
    closest(selector){return selector==='.work'&&this.className.split(/\s+/).includes('work')?this:null}
  }
  const feed=new Node();feed.clientHeight=100;feed.scrollTop=0;
  const author=new Node('select');author.value='';
  Object.defineProperties(author, {
    options:{get:()=>author.children},
    selectedOptions:{get:()=>author.children.filter(option=>option.value===author.value)},
  });
  const nodes={feed,'search-query':{value:''},'search-author':author,'library-label':{},'back-recommendations':{},'shuffle-library':{},'clear-search':{}};
  const state={view:'library',favoriteKind:'works',items:[],generation:0,hasMore:false,loadingLibrary:false,token:'test',muted:false};
  const document={hidden:false,fullscreenElement:null,addEventListener:(event,fn)=>{listeners[event]=fn},exitFullscreen:async()=>{document.fullscreenElement=null;listeners.fullscreenchange?.()}};
  const context=vm.createContext({state,document,$:id=>nodes[id],element:(...args)=>new Node(...args),
    action:(label,operation)=>{const el=new Node('button','',label);el.addEventListener('click',async()=>{try{await operation()}catch(error){notices.push(error.message)}});return el},
    ...helpers,mediaURL:path=>path,formatDate:()=>'',empty(){},notice:text=>notices.push(text),
    api:(path,method,body,signal)=>{requests.push({path,method,body,signal});return pending;},
    URLSearchParams,AbortController,Option:function(label,value){return {textContent:label,value}},
    crypto:{getRandomValues:array=>array},performance:{now:()=>0},
    IntersectionObserver:class{observe(){}unobserve(){}disconnect(){}},
    setTimeout:()=>1,clearTimeout(){},requestAnimationFrame:fn=>{frames.push(fn);return frames.length}});
  vm.runInContext(source.slice(source.indexOf('  let playbackFrame='),source.indexOf('  function taskCard('))+
    '\nglobalThis.test={renderWork,syncPlayback,loadLibrary,setActive(value){activeCard=value},setFullscreen(value){fullscreenCard=value}};',context);
  function append(item){const card=context.test.renderWork(item,feed.children.length);feed.append(card);state.items.push(item);return card}
  function ready(card){const video=card.querySelector('video');video.playbackReady=true;video.playbackActive=true;video.paused=false;context.test.setActive(card);return video}
  function flush(){while(frames.length)frames.shift()()}
  return {state,feed,document,append,ready,flush,notices,requested,requests,nodes,test:context.test,setPending(value){pending=value}};
}

const url = request => new URL(request.path, 'https://example.test');
const page = (items, next_cursor=null, page_state=next_cursor?'more':'end') => ({items,next_cursor,page_state});
{
  const old=browser();
  const collection={...work('legacy-liked'), source:'legacy', author:'真实作者', author_id:'123', author_key:null};
  const card=old.append(collection);
  old.setPending(Promise.resolve(page([])));
  card.querySelector('.work-info').querySelector('button').click();
  await tick();
  const request=url(old.requests.at(-1));
  assert.equal(request.searchParams.get('author'),'真实作者','未重扫的旧作品不能用旧收藏者 UID 查询');
  assert.equal(request.searchParams.has('author_key'),false);
}
{
  const b=browser(), nickname='sec_uid:notARealUid';
  const unverified={...work('unverified'),author:nickname};
  const verified={...work('verified'),author:'已验证',author_key:nickname};
  b.setPending(Promise.resolve(page([unverified,verified])));
  await b.test.loadLibrary(true);
  const [nameOption,keyOption]=b.nodes['search-author'].options;
  assert.ok(keyOption && nameOption.value!==keyOption.value,'相同文本的昵称和身份必须保留独立选项');
  for(const [workId,param,other] of [['unverified','author','author_key'],['verified','author_key','author']]){
    const card=b.feed.children.find(node=>node.dataset.work===workId);
    card.querySelector('.work-info').querySelector('button').click();
    await tick();
    const request=url(b.requests.at(-1));
    assert.equal(request.searchParams.get(param),nickname);
    assert.equal(request.searchParams.has(other),false);
  }
}

const b=browser();
b.state.view='favorites';
const all=Array.from({length:21},(_,i)=>({...work(String(i+1)),favorite:true}));
b.setPending(Promise.resolve(page(all.slice(0,20), 'saved-boundary')));
await b.test.loadLibrary(true);
assert.equal(url(b.requests[0]).pathname,'/api/library/v2');
b.setPending(Promise.resolve({favorite:false}));
b.feed.children[0].querySelector('.favorite-tool').click();await tick();
assert.equal(b.state.items.length,19);
b.setPending(Promise.resolve(page([all[20]])));
await b.test.loadLibrary();
assert.equal(url(b.requests.at(-1)).searchParams.get('cursor'),'saved-boundary','取消收藏不改变键集边界');
assert.equal(b.state.items.at(-1).id,'21','下一页不能跳过原第21条');
{
  const player=browser(), first=player.append(work('first'));player.append(work('second'));const video=player.ready(first);
  let open=true;player.state.comments={isOpenFor:card=>open&&card===first,close(){open=false;}};
  video.ended=true;video.dispatch('ended');await tick();
  assert.equal(player.requested.length,0,'阅读评论时播完不得自动切换');
  open=false;player.test.syncPlayback();await tick();
  assert.equal(player.requested.length,0,'关闭评论后不得补触发刚才的自动切换');
}
{
  const player=browser(), first=player.append(work('first')), video=player.ready(first);let closed=0;
  player.state.comments={isOpenFor:()=>true,close(){closed++;}};player.document.hidden=true;player.test.syncPlayback();
  assert.equal(closed,0,'切换浏览器标签时保留评论面板');assert.equal(video.paused,true,'切换标签仍暂停播放');
}
{
  const moving=browser();moving.state.view='favorites';
  moving.setPending(Promise.resolve(page(all.slice(0,20).map(item=>({...item,favorite:true})),'saved-boundary')));
  await moving.test.loadLibrary(true);
  let resolveOld,resolveFresh;
  moving.setPending(new Promise(resolve=>{resolveOld=resolve;}));const oldPage=moving.test.loadLibrary();
  const oldRequest=moving.requests.at(-1);
  moving.setPending(Promise.resolve({favorite:false}));moving.feed.children[0].querySelector('.favorite-tool').click();
  moving.setPending(new Promise(resolve=>{resolveFresh=resolve;}));await tick();
  assert.equal(oldRequest.signal.aborted,true,'取消收藏时中止在途列表');
  resolveOld(page([all[20]]));await oldPage;
  assert.ok(!moving.state.items.some(item=>item.id==='21'),'旧分页请求不能在取消后写入');
  resolveFresh(page(all.slice(1)));await tick();
  assert.ok(moving.state.items.some(item=>item.id==='21'),'取消收藏时分页在途也不能漏掉作品');
}
{
  const searching=browser(), input=searching.nodes['search-query'];
  input.value='已提交';
  searching.setPending(Promise.resolve(page([work('old-first')], 'old-cursor')));
  await searching.test.loadLibrary(true);
  input.value='草稿';
  let finishOld;
  searching.setPending(new Promise(resolve=>{finishOld=resolve;}));
  const previous=searching.test.loadLibrary(), previousRequest=searching.requests.at(-1);
  assert.equal(url(previousRequest).searchParams.get('q'),'已提交','向下翻页不读取未提交的草稿');
  assert.equal(url(previousRequest).searchParams.get('cursor'),'old-cursor');
  input.value='新查询';
  searching.setPending(Promise.resolve(page([work('new-first')])));
  await searching.test.loadLibrary(true);
  const currentRequest=url(searching.requests.at(-1));
  assert.equal(currentRequest.searchParams.get('q'),'新查询');
  assert.equal(currentRequest.searchParams.has('cursor'),false);
  assert.equal(previousRequest.signal.aborted,true);
  finishOld(page([work('old-late')]));
  await previous;
  assert.deepEqual(Array.from(searching.state.items, item=>item.id), ['new-first']);
}
{
  const switching=browser();
  const loaded=()=>switching.feed.children.filter(node=>node.dataset.work).map(node=>node.dataset.work);
  const texts=node=>[node.textContent,...node.children.flatMap(texts)];
  switching.setPending(Promise.resolve(page([work('recommendation')], 'old')));
  await switching.test.loadLibrary(true);
  let finishOld, rejectFavorites;
  switching.setPending(new Promise(resolve=>{finishOld=resolve;}));
  const oldPage=switching.test.loadLibrary();
  switching.state.view='favorites';
  switching.setPending(new Promise((_,reject)=>{rejectFavorites=reject;}));
  const favorites=switching.test.loadLibrary(true);
  assert.deepEqual(loaded(), [], '进入收藏后首屏等待时不得显示推荐卡片');
  assert.deepEqual(Array.from(switching.state.items), []);
  assert.ok(texts(switching.feed).some(s=>s.includes('加载')));
  finishOld(page([work('stale')]));
  await oldPage;
  rejectFavorites(new Error('网络暂不可用'));
  await favorites;
  assert.deepEqual(loaded(), [], '首屏失败不能恢复旧卡片');
  assert.ok(texts(switching.feed).some(s=>s.includes('网络暂不可用')));
  const retry=switching.feed.querySelectorAll('button').find(node=>node.textContent==='重试');
  assert.ok(retry);
  switching.setPending(Promise.resolve(page([{...work('favorite'),author_key:'sec_uid:MS4wLjAB_next'}])));
  retry.click();
  await tick();
  assert.equal(url(switching.requests.at(-1)).searchParams.get('favorite'),'true');
  assert.deepEqual(loaded(), ['favorite']);

  switching.state.view='library';
  for (const [id, value, param] of [
    ['search-query', '新搜索词', 'q'], ['search-author', 'sec_uid:MS4wLjAB_next', 'author_key'],
  ]) {
    switching.nodes[id].value=param==='author_key'
      ? switching.nodes[id].options.find(option=>option.libraryAuthor?.value===value).value : value;
    let finish;
    switching.setPending(new Promise(resolve=>{finish=resolve;}));
    const loading=switching.test.loadLibrary(true);
    assert.deepEqual(loaded(), [], `${param} 切换时不显示上一次的卡片`);
    assert.equal(url(switching.requests.at(-1)).searchParams.get(param),value);
    finish(page([work(param)]));
    await loading;
    assert.deepEqual(loaded(), [param]);
  }
}
{
  const calls=[], nodes={}, s={token:'saved',auth:null};
  const ctx=vm.createContext({state:s,$:id=>nodes[id]??={},location:{hash:''},localStorage:{setItem(){}},
    api:async path=>{calls.push(path);return {version:'test',setup_required:false,capabilities:{library_v2:true}};},
    connectionMode(){},navigate:async view=>calls.push(view)});
  vm.runInContext(source.slice(source.indexOf('  async function initializeConnection('),source.indexOf('  function showStatus('))
    +'\nglobalThis.initializeConnection=initializeConnection;',ctx);
  await ctx.initializeConnection();
  assert.deepEqual(calls,['/api/auth/session','library'],'有效已保存密钥直达作品流，不等待 /api/status');
}


const persisted=new Map([['library_access_key','new-test-token']]);
const staleState={token:'old-test-token',generation:0,navigation:0};
const dummy=()=>({replaceChildren(){},reset(){},value:'',hidden:false});
const logoutContext=vm.createContext({state:staleState,localStorage:{getItem:k=>persisted.get(k),removeItem:k=>persisted.delete(k)},
 $:()=>dummy(),document:{querySelectorAll:()=>[]},switchView(){},taskView:{update(){}},connectionMode(){},AbortSignal,
 fetch:async()=>({ok:false,status:401,json:async()=>({detail:'expired'})})});
vm.runInContext(source.slice(source.indexOf('  async function api('),source.indexOf('  function empty('))+source.slice(source.indexOf('  function disconnect('),source.indexOf('  function connectionMode('))+';globalThis.api=api',logoutContext);
await assert.rejects(logoutContext.api('/api/legacy'));
assert.equal(persisted.get('library_access_key'),'new-test-token','旧标签登出不能删掉新标签保存的密钥');
staleState.token='current-test-token';persisted.set('library_access_key',staleState.token);
await assert.rejects(logoutContext.api('/api/legacy'));
assert.equal(persisted.get('library_access_key'),undefined,'同一标签登出仍应清理自身密钥');
console.log('UI regressions passed: favorites pagination and cross-tab login isolation.');
