const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const {create,shellEnabled}=require('../realm.js');

const reply=rows=>({ok:true,json:async()=>rows});
function deferred(){let resolve,reject;const promise=new Promise((yes,no)=>{resolve=yes;reject=no;});return {promise,resolve,reject};}

test('shell and visible page share one in-flight catalog request',async()=>{
  const gate=deferred();let calls=0;
  const session=create({fetch:()=>{calls++;return gate.promise;}});
  const shell=session.load('core'),page=session.load('core');
  await Promise.resolve();assert.equal(calls,1);
  gate.resolve(reply([{id:'fixture/a'}]));
  assert.deepEqual(await shell,await page);
  await session.load('core');assert.equal(calls,1);
});

test('cache expires and retains at most one realm snapshot',async()=>{
  let time=0,calls=0;
  const session=create({now:()=>time,ttl:60,fetch:async()=>{calls++;return reply([]);}});
  await session.load('core');time=59;await session.load('core');assert.equal(calls,1);
  time=60;await session.load('core');assert.equal(calls,2);
  await session.load('sandbox');assert.equal(calls,3);
  await session.load('core');assert.equal(calls,4);
  session.clear();await session.load('core');assert.equal(calls,5);
});

test('late response cannot publish over a force-refreshed playback index',async()=>{
  const old=deferred(),fresh=deferred(),published=[],signals=[];let calls=0,oldParsed=false;
  const session=create({fetch:(_url,{signal})=>{signals.push(signal);return ++calls===1?old.promise:fresh.promise;},loaded:(realm,rows)=>published.push(rows[0].title)});
  const first=session.load('core'),rejected=assert.rejects(first,{name:'AbortError',message:'Library request superseded'});await Promise.resolve();
  const second=session.load('core',{refresh:true});await Promise.resolve();
  assert.equal(signals[0].aborted,true);assert.equal(signals[1].aborted,false);
  await rejected;
  fresh.resolve(reply([{id:'a',title:'New'}]));await second;
  // Even a transport ignoring abort cannot parse or publish its obsolete body.
  old.resolve({ok:true,json:async()=>{oldParsed=true;return [{id:'a',title:'Old'}];}});
  await new Promise(resolve=>setImmediate(resolve));assert.equal(oldParsed,false);
  assert.deepEqual(published,['New']);
  assert.equal((await session.load('core'))[0].title,'New');
});

test('failed and malformed responses are retried instead of cached as empty success',async()=>{
  let calls=0;
  const session=create({fetch:async()=>++calls===1?{ok:false}:calls===2?reply({error:'bad'}):reply([])});
  await assert.rejects(session.load('core'),/unavailable/);
  await assert.rejects(session.load('core'),/Invalid/);
  assert.deepEqual(await session.load('core'),[]);assert.equal(calls,3);
});

test('recovery URL overrides this visit without changing the saved setting',()=>{
  const saved='1';assert.equal(shellEnabled('0',saved),false);
  assert.equal(shellEnabled(null,saved),true);
  assert.equal(shellEnabled(null,'0'),false); // explicit Settings opt-out survives
  assert.equal(shellEnabled('1','0'),true);
});

test('a stalled catalog request times out and the next visit can retry',async()=>{
  let calls=0;
  const session=create({timeout:10,fetch:(_url,{signal})=>{
    if(++calls>1)return Promise.resolve(reply([]));
    return new Promise((_resolve,reject)=>signal.addEventListener('abort',()=>reject(new Error('aborted')),{once:true}));
  }});
  await assert.rejects(session.load('core'),{name:'AbortError',message:'Library request timed out'});
  assert.deepEqual(await session.load('core'),[]);assert.equal(calls,2);
});

test('alternating realms share at most two pending requests and keep exact realm results',async()=>{
  const calls=[],published=[];
  const session=create({fetch:(url,{signal})=>{const gate=deferred();calls.push({url,signal,...gate});return gate.promise;},loaded:realm=>published.push(realm)});
  const waiting=[];
  for(let i=0;i<20;i++){waiting.push(session.load(i%2?'sandbox':'core'));await Promise.resolve();}
  assert.equal(calls.length,2);assert.equal(calls.filter(call=>!call.signal.aborted).length,2);
  const core=[{id:'core-only'}],sandbox=[{id:'sandbox-only'}];
  calls[1].resolve(reply(sandbox));await waiting[1];
  calls[0].resolve(reply(core));
  const rows=await Promise.all(waiting);
  rows.forEach((row,i)=>assert.deepEqual(row,i%2?sandbox:core));
  assert.deepEqual(published,['sandbox']);
});

test('older playback ensure can index its realm after newer visible page completes',async()=>{
  const gates={core:deferred(),sandbox:deferred()},indexed=new Map(),published=[];
  const session=create({fetch:url=>gates[new URL(url,'http://fixture.test').searchParams.get('realm')].promise,
    loaded:(realm,rows)=>{published.push(realm);for(const row of rows)indexed.set(row.id,row);}});
  const ensured=session.ensure('core');
  const visible=session.load('sandbox');await Promise.resolve();
  gates.sandbox.resolve(reply([{id:'visible-sandbox'}]));const visibleRows=await visible;
  gates.core.resolve(reply([{id:'playing-core'}]));assert.equal(await ensured,undefined);
  assert.deepEqual(visibleRows,[{id:'visible-sandbox'}]);assert.equal(indexed.has('playing-core'),true);
  assert.deepEqual(published,['sandbox','core']);
  // The ensure cannot replace the visible realm's settled raw cache.
  assert.equal(await session.load('sandbox'),visibleRows);
  assert.deepEqual(published,['sandbox','core','sandbox']);
});

test('same-realm refresh cancels an older ensure without cancelling the other realm',async()=>{
  const calls=[],published=[];
  const session=create({fetch:(url,{signal})=>{const gate=deferred();calls.push({url,signal,...gate});return gate.promise;},loaded:realm=>published.push(realm)});
  const old=session.ensure('core'),oldRejected=assert.rejects(old,{name:'AbortError'});
  const other=session.load('sandbox');await Promise.resolve();
  const fresh=session.ensure('core',{refresh:true});await Promise.resolve();
  assert.equal(calls[0].signal.aborted,true);assert.equal(calls[1].signal.aborted,false);
  assert.equal(calls.filter(call=>!call.signal.aborted).length,2);
  calls[1].resolve(reply([{id:'other'}]));await other;
  calls[2].resolve(reply([{id:'fresh'}]));await fresh;await oldRejected;
  calls[0].resolve(reply([{id:'old'}]));await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(published,['core']);
});

test('an ensure queued from settled data cannot republish after a newer same-realm refresh',async()=>{
  let calls=0;const published=[];
  const session=create({fetch:async()=>reply([{id:'a',version:++calls}]),loaded:(_realm,rows)=>published.push(rows[0].version)});
  await session.load('core');
  const old=session.ensure('core'),rejected=assert.rejects(old,{name:'AbortError'});
  const fresh=session.load('core',{refresh:true});
  await rejected;assert.equal((await fresh)[0].version,2);
  assert.deepEqual(published,[1,2]);
});

test('clear aborts all pending realms, invalidates settled data, and permits clean retry',async()=>{
  const calls=[],published=[];
  const session=create({fetch:(url,{signal})=>{const gate=deferred();calls.push({url,signal,...gate});return gate.promise;},loaded:realm=>published.push(realm)});
  const a=session.load('core'),aRejected=assert.rejects(a,{name:'AbortError'});
  const b=session.ensure('sandbox'),bRejected=assert.rejects(b,{name:'AbortError'});await Promise.resolve();
  session.clear();assert.deepEqual(calls.map(call=>call.signal.aborted),[true,true]);
  await Promise.all([aRejected,bRejected]);
  const retry=session.load('core');await Promise.resolve();assert.equal(calls.length,3);
  calls[2].resolve(reply([{id:'retry'}]));assert.deepEqual(await retry,[{id:'retry'}]);
  calls[0].resolve(reply([{id:'old-core'}]));calls[1].resolve(reply([{id:'old-sandbox'}]));
  await new Promise(resolve=>setImmediate(resolve));assert.deepEqual(published,['core']);
});

test('background release frees settled data but preserves a pending playback lookup',async()=>{
  const calls=[];
  const session=create({fetch:(_url,{signal})=>{const gate=deferred();calls.push({signal,...gate});return gate.promise;}});
  const playing=session.ensure('core');await Promise.resolve();session.release();
  assert.equal(calls[0].signal.aborted,false);calls[0].resolve(reply([{id:'a'}]));await playing;
  session.release();const next=session.load('core');await Promise.resolve();assert.equal(calls.length,2);
  calls[1].resolve(reply([{id:'b'}]));assert.deepEqual(await next,[{id:'b'}]);
});

test('settled snapshot actually expires without another load or a clock freshness check',async()=>{
  const timers=new Map();let serial=0,calls=0;
  const session=create({now:()=>0,ttl:25,timeout:500,fetch:async()=>{calls++;return reply([{id:String(calls)}]);},
    setTimer:(fn,ms)=>{const id=++serial;timers.set(id,{fn,ms});return id;},clearTimer:id=>timers.delete(id)});
  await session.load('core');assert.equal(calls,1);
  const expiry=[...timers.values()].find(item=>item.ms===25);assert.ok(expiry);
  expiry.fn();assert.equal(timers.size,0);
  assert.deepEqual(await session.load('core'),[{id:'2'}]);assert.equal(calls,2);
  session.clear();assert.equal(timers.size,0);
});

test('browser ensure does not clone; page loads clone independently from the shared snapshot',async()=>{
  const source=fs.readFileSync(path.join(__dirname,'../realm.js'),'utf8');
  const start=source.indexOf('  var catalogSession=null;'),end=source.indexOf('  window.sasaInvalidateCatalog=',start);
  let calls=0,clones=0;const events=[],rows=[{id:'a',tags:['initial']}];
  const window={SASA_EMBEDDED:false,fetch:async()=>{calls++;return reply(rows);},dispatchEvent:event=>events.push(event)};
  const context=vm.createContext({window,SasaCatalogSession:{create},CustomEvent:class{constructor(type,init){this.type=type;this.detail=init.detail;}},
    structuredClone:value=>{clones++;return structuredClone(value);}});
  vm.runInContext(source.slice(start,end),context);
  assert.equal(await window.sasaEnsureCatalog('core'),undefined);assert.equal(calls,1);assert.equal(clones,0);
  const first=await window.sasaLoadCatalog('core');first[0].tags.push('page edit');
  const second=await window.sasaLoadCatalog('core');assert.deepEqual(second[0].tags,['initial']);
  assert.deepEqual(rows[0].tags,['initial']);assert.equal(calls,1);assert.equal(clones,2);assert.equal(events.length,1);
});

test('a page revision bypasses an older shell snapshot even inside its TTL',async()=>{
  const urls=[];const session=create({fetch:async url=>{urls.push(url);return reply([{id:String(urls.length)}]);}});
  await session.load('core',{revision:'old'});
  assert.equal((await session.load('core',{revision:'new'}))[0].id,'2');
  await session.load('core',{revision:'new'});assert.equal(urls.length,2);
  assert.deepEqual(urls,['/library.json?realm=core','/library.json?realm=core']);session.clear();
});

test('manual force scan is explicit and cannot reuse a settled or pending snapshot',async()=>{
  const urls=[];const session=create({fetch:async url=>{urls.push(url);return reply([]);}});
  await session.load('sandbox',{revision:'a'});
  await session.load('sandbox',{revision:'a',forceScan:true});
  await session.load('sandbox',{revision:'b',refresh:true});
  assert.deepEqual(urls,['/library.json?realm=sandbox','/library.json?realm=sandbox&refresh=1','/library.json?realm=sandbox']);session.clear();
});

test('versioned navigation supersedes an unversioned playback fetch without stale publication',async()=>{
  const gate=deferred(),published=[];let calls=0;
  const session=create({fetch:async()=>++calls===1?gate.promise:reply([{id:'new'}]),loaded:(_r,rows)=>published.push(rows[0].id)});
  const old=session.ensure('core'),rejected=assert.rejects(old,{name:'AbortError'});await Promise.resolve();
  assert.deepEqual(await session.load('core',{revision:'new'}),[{id:'new'}]);await rejected;
  gate.resolve(reply([{id:'stale'}]));await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(published,['new']);session.clear();
});
