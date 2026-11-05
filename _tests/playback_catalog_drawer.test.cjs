const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const source=fs.readFileSync(require('node:path').join(__dirname,'../app.html'),'utf8');
const modelStart=source.indexOf('*/',source.indexOf('/* PLAYBACK_MODEL_BEGIN:'))+2;
const model=source.slice(modelStart,source.indexOf('/* PLAYBACK_MODEL_END */'));
const context=vm.createContext({});
vm.runInContext(model+';globalThis.api={reconcilePlaybackCatalog,resolvePlaybackQueue,drawerWindow};',context);
const {reconcilePlaybackCatalog,resolvePlaybackQueue,drawerWindow}=context.api;
const ids=rows=>Array.from(rows,w=>w.id);

test('refresh prunes deleted future tracks without stopping either active deck or another realm queue',()=>{
  const rows=['current','layer','deleted','kept'].map(id=>({id,realm:'core',title:id}));
  rows.push({id:'other-queued',realm:'sandbox'},{id:'other-unused',realm:'sandbox'});
  const previous=new Map(rows.map(w=>[w.id,w]));
  const state=reconcilePlaybackCatalog(previous,rows.filter(w=>w.id!=='other-unused'),
    {realm:'core',currentId:'current',layerId:'layer',radioRealm:null},[{id:'kept',title:'Updated',largeMetadata:'must not retain'}]);
  assert.deepEqual(ids(state.queue),['current','layer','kept','other-queued']);
  assert.equal(state.byId.has('deleted'),false);
  assert.equal(state.byId.has('other-unused'),false);
  assert.equal(state.byId.get('current').title,'current');
  assert.equal(state.byId.get('kept').title,'Updated');
  assert.equal('largeMetadata' in state.byId.get('kept'),false);
});

test('radio may retain the other realm index but never a removed same-realm future track',()=>{
  const previous=new Map([['gone',{id:'gone',realm:'core'}],['neighbor',{id:'neighbor',realm:'sandbox'}]]);
  const state=reconcilePlaybackCatalog(previous,[previous.get('gone')],
    {realm:'core',currentId:null,layerId:null,radioRealm:'sandbox'},[]);
  assert.deepEqual(ids(state.all),['neighbor']);assert.equal(state.queue.length,0);
});

test('13,250 queue IDs resolve with one map lookup each and preserve queue order',()=>{
  const requested=Array.from({length:13250},(_,i)=>'fixture/'+i);
  const byId=new Map(requested.map(id=>[id,{id,realm:'core'}]));
  let lookups=0;const lookup={get:id=>{lookups++;return byId.get(id);}};
  const queue=resolvePlaybackQueue(requested,lookup);
  assert.equal(lookups,requested.length);assert.deepEqual(ids(queue),requested);
  assert.deepEqual(ids(resolvePlaybackQueue(['remote:x','missing',null],byId)),['missing']);
});

test('every queue/album and playlist-picker row remains reachable within a 40-row window',()=>{
  const total=13250+91,visited=[];
  for(let page=1;page<=Math.ceil(total/40);page++){
    const win=drawerWindow(total,page);assert.ok(win.end-win.start<=40);
    for(let i=win.start;i<win.end;i++)visited.push(i);
  }
  assert.deepEqual(visited,Array.from({length:total},(_,i)=>i));
  assert.equal(drawerWindow(total,999999).end,total);
  assert.equal(drawerWindow(0,999999).page,1);
  assert.equal(drawerWindow(total,'bad').page,1);
});

test('ordinary progress ticks omit the queue without traversing it; replay still includes every ID',()=>{
  const fn=source.slice(source.indexOf('function nowState('),source.indexOf('function sendNow('));
  let maps=0;
  const ctx=vm.createContext({shellRadio:{snapshot:()=>null},curId:'a',au:{currentTime:12,duration:120,paused:false,playbackRate:1},
    volMuted:false,volMaster:1,playerMix:{snapshot:()=>({B:{id:null}})},QUEUE:{map:fn=>{maps++;return [{id:'a'},{id:'b'}].map(fn);}}});
  vm.runInContext(fn,ctx);
  const tick=ctx.nowState(false);assert.equal('queueIds' in tick,false);assert.equal(maps,0);
  assert.deepEqual(Array.from(ctx.nowState().queueIds),['a','b']);assert.equal(maps,1);
  assert.deepEqual(Array.from(ctx.nowState({type:'play'}).queueIds),['a','b']);
});

test('all executable app inline scripts parse',()=>{
  for(const match of source.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)){
    if(/\bsrc\s*=|application\/ld\+json|application\/json/i.test(match[1]))continue;
    new vm.Script(match[2]);
  }
});
