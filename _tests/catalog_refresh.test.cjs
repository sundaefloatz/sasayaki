const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const {create,bind}=require('../catalog-refresh.js');
function deferred(){let resolve,reject;const promise=new Promise((yes,no)=>{resolve=yes;reject=no;});return {promise,resolve,reject};}
const settle=()=>new Promise(resolve=>setImmediate(resolve));
function clock(){let id=0;const timers=new Map();return {timers,setTimer:(fn,ms)=>{timers.set(++id,{fn,ms});return id;},clearTimer:id=>timers.delete(id),tick(ms){const entry=[...timers].find(([,v])=>v.ms===ms);assert.ok(entry,'expected scheduled '+ms);timers.delete(entry[0]);entry[1].fn();}};}
function fixture(overrides={}){
  const time=clock(),applied=[],states=[],loads=[];let revision='a';
  const controller=create({...time,readRevision:async()=>revision,load:async options=>{loads.push(options);return [{id:revision}];},
    apply:(rows,info)=>applied.push({rows,info}),state:(value,info)=>states.push({value,info}),...overrides});
  return {time,applied,states,loads,controller,setRevision:value=>revision=value};
}

test('open page fetches only changed revisions; manual scan is the only forceScan request',async()=>{
  const f=fixture();await f.controller.start();assert.equal(f.loads.length,1);assert.equal(f.applied[0].info.initial,true);
  f.time.tick(15000);await settle();assert.equal(f.loads.length,1);
  f.setRevision('b');f.time.tick(15000);await settle();assert.equal(f.loads.length,2);
  assert.deepEqual(f.loads[1],{revision:'b',refresh:true,forceScan:false});
  await f.controller.refresh();assert.deepEqual(f.loads[2],{revision:'b',refresh:true,forceScan:true});
  f.controller.stop();assert.equal(f.time.timers.size,0);
});

test('revision is sampled before rows so an event during initial load is not lost',async()=>{
  const gate=deferred();let calls=0;const f=fixture({load:async()=>++calls===1?gate.promise:[{id:'after'}]});
  const first=f.controller.start();await settle();f.setRevision('b');gate.resolve([{id:'before'}]);await first;
  await f.controller.check();assert.equal(calls,2);assert.equal(f.applied[1].rows[0].id,'after');f.controller.stop();
});

test('focus and timer requests coalesce; hiding cancels checks and late results cannot update the page',async()=>{
  const gate=deferred();let calls=0;const f=fixture({load:async()=>{calls++;return gate.promise;}});
  const old=f.controller.start();await settle();assert.equal(f.controller.check(),old);assert.equal(calls,1);
  f.controller.pause();gate.resolve([{id:'late'}]);await old;assert.equal(f.applied.length,0);assert.equal(f.time.timers.size,0);
  await f.controller.start();assert.equal(f.applied.length,1);assert.equal(calls,2);f.controller.stop();
});

test('manual refresh supersedes an older pending load instead of publishing it later',async()=>{
  const gate=deferred();let calls=0;const f=fixture({load:async()=>++calls===1?gate.promise:[{id:'fresh'}]});
  const old=f.controller.start();await settle();await f.controller.refresh();gate.resolve([{id:'stale'}]);await old;
  assert.deepEqual(f.applied.map(x=>x.rows[0].id),['fresh']);f.controller.stop();
});

test('transient failures retain the last good rows and retry the uncommitted changed revision',async()=>{
  let fail=false;const f=fixture({load:async()=>{if(fail)throw Error('offline');return [{id:'good'}];}});
  await f.controller.start();f.setRevision('b');fail=true;assert.equal((await f.controller.check()).ok,false);
  assert.equal(f.applied.length,1);assert.deepEqual(f.states.at(-1),{value:'error',info:{initial:false}});
  fail=false;assert.equal((await f.controller.check()).changed,true);assert.equal(f.applied.length,2);f.controller.stop();
});

test('malformed revisions or catalogs cannot replace usable rows with an empty success',async()=>{
  let bad=false;const f=fixture({load:async()=>bad?{error:'bad'}:[{id:'good'}]});
  await f.controller.start();f.setRevision('b');bad=true;assert.equal((await f.controller.check()).ok,false);
  assert.equal(f.applied.length,1);f.setRevision({revision:'c'});assert.equal((await f.controller.check()).ok,false);
  assert.equal(f.applied.length,1);f.controller.stop();
});

test('hidden revision transport is aborted and no timer survives page disposal',async()=>{
  let signal;const gate=deferred();const f=fixture({readRevision:async value=>{signal=value;return gate.promise;}});
  const old=f.controller.start();await settle();f.controller.pause();assert.equal(signal.aborted,true);
  gate.resolve('late');await old;assert.equal(f.loads.length,0);f.controller.stop();
  assert.equal((await f.controller.start()).paused,true);assert.equal(f.time.timers.size,0);
});

test('a timed-out revision check reports failure and allows the next visible check',async()=>{
  let calls=0;const f=fixture({readRevision:signal=>++calls===1?new Promise((_yes,no)=>signal.addEventListener('abort',()=>no(Error('timeout')))):Promise.resolve('a')});
  const first=f.controller.start();await settle();f.time.tick(8000);assert.equal((await first).ok,false);
  assert.equal(f.states.at(-1).value,'error');await f.controller.check();assert.equal(f.applied.length,1);f.controller.stop();
});

test('browser lifecycle binds foreground refresh and removes listeners on departure',async()=>{
  function target(){const listeners=new Map();return {listeners,addEventListener:(name,fn)=>listeners.set(name,fn),removeEventListener:name=>listeners.delete(name),emit(name,event={}){listeners.get(name)?.(event);}};}
  const win=target(),doc={...target(),visibilityState:'visible'};let rev='a',checks=0,loads=0;
  win.fetch=async(url,options)=>{checks++;assert.equal(url,'/library/revision?realm=sandbox');assert.equal(options.cache,'no-store');return {ok:true,json:async()=>({revision:rev})};};
  const controller=bind({window:win,document:doc,realm:'sandbox',load:async()=>{loads++;return [];},apply:()=>{}});
  controller.start();await settle();assert.equal(loads,1);doc.visibilityState='hidden';doc.emit('visibilitychange');
  win.emit('focus');await settle();assert.equal(checks,1);
  rev='b';doc.visibilityState='visible';doc.emit('visibilitychange');win.emit('focus');await settle();assert.equal(loads,2);
  win.emit('pagehide',{persisted:false});assert.equal(win.listeners.size,0);assert.equal(doc.listeners.size,0);
});

test('library refresh keeps user state and active standalone transport, and updates facets and selection',()=>{
  const source=fs.readFileSync(path.join(__dirname,'../library.html'),'utf8');
  const view=source.split('/* CATALOG_REFRESH_VIEW_BEGIN:')[1].split('/* CATALOG_REFRESH_VIEW_END */')[0];
  const functionSource=view.slice(view.indexOf('function applyLibrarySnapshot'));
  const calls=[],elements=new Map();const el=id=>{if(!elements.has(id))elements.set(id,{id,dataset:{},hidden:false,style:{},textContent:'',setAttribute(){},focus(){doc.activeElement=this;},setSelectionRange(){}});return elements.get(id);};
  const doc={activeElement:el('q'),getElementById:el};doc.activeElement.value='creator:Fixture';doc.activeElement.selectionStart=4;doc.activeElement.selectionEnd=4;
  const old=[{id:'fixture/a'}],queue=[{id:'fixture/playing'}],selection=new Set(['fixture/a','fixture/removed']);
  const context=vm.createContext({window:{scrollX:0,scrollY:730,SASA_EMBEDDED:false,scrollTo:value=>calls.push(['scroll',value]),_mgmtInit:()=>calls.push('counts')},
    document:doc,ALL:old,WORK_BY_ID:new Map(old.map(x=>[x.id,x])),QUEUE:queue,curId:'fixture/playing',LIBRARY_STATE:'ready',NOART:new Set(['fixture/a']),
    libraryRefreshMessage:'',sameLibraryMetadata:(a,b)=>JSON.stringify(a)===JSON.stringify(b),setLibrary(rows){context.ALL=rows;context.WORK_BY_ID=new Map(rows.map(x=>[x.id,x]));for(const id of selection)if(!context.WORK_BY_ID.has(id))selection.delete(id);},
    renderSrcBar:()=>calls.push('sources'),render(){context.QUEUE=[{id:'browse/new'}];calls.push('render');},buildSug:()=>calls.push('suggestions'),renderContinueShelf:()=>calls.push('continue'),
    loadManqLocal:()=>{throw Error('must not reload manual queue');},loadRadioLocal:()=>{throw Error('must not reset radio');},playWork:()=>{throw Error('must not replay deeplink');}});
  vm.runInContext(functionSource,context);
  context.applyLibrarySnapshot([{id:'fixture/a'},{id:'fixture/b'}],{initial:false});
  assert.equal(context.QUEUE,queue);assert.equal(doc.activeElement.value,'creator:Fixture');assert.deepEqual([...selection],['fixture/a']);
  assert.equal(calls.includes('sources'),true);assert.equal(calls.includes('suggestions'),true);assert.equal(calls.includes('counts'),true);
  assert.equal(calls.at(-1)[0],'scroll');assert.equal(calls.at(-1)[1].top,730);assert.match(context.libraryRefreshMessage,/1 added/);
  const count=calls.length;context.applyLibrarySnapshot([{id:'fixture/a'},{id:'fixture/b'}],{initial:false});assert.equal(calls.length,count,'unchanged metadata should not rebuild cards');
  context.libraryRefreshState('error',{initial:false});assert.equal(context.LIBRARY_STATE,'ready');assert.match(el('libraryStatusText').textContent,/current library is still here/);
});
