const test=require('node:test'),assert=require('node:assert/strict');
const {create}=require('../listening-lease.js');
function world(){let now=10000,id=0,unique=0;const timers=new Map(),data=new Map();
  const storage={getItem:key=>data.get(key)||null,setItem:(key,value)=>data.set(key,value),removeItem:key=>data.delete(key)};
  const options={locks:null,storage,now:()=>now,random:()=>String(++unique),setTimeout:(fn,delay)=>{timers.set(++id,{fn,at:now+delay});return id;},clearTimeout:id=>timers.delete(id)};
  function tick(ms){const end=now+ms;let next;while((next=[...timers.entries()].filter(([,t])=>t.at<=end).sort((a,b)=>a[1].at-b[1].at)[0])){now=next[1].at;timers.delete(next[0]);next[1].fn();}now=end;}
  return {options,tick,data,storage,setNow:value=>{now=value;}};
}
test('fallback confirms ownership before any write and hands over after pause',()=>{
  const {options,tick}=world(),a=create(options),b=create(options);let writes=0;
  a.start();b.start();assert.equal(a.run(()=>writes++),false);assert.equal(b.owns(),false);
  tick(100);assert.equal(a.owns(),true);assert.equal(b.owns(),false);a.run(()=>writes++);assert.equal(writes,1);
  a.stop();tick(600);assert.equal(a.owns(),false);assert.equal(b.owns(),true);b.run(()=>writes++);assert.equal(writes,2);
});
test('a fenced former owner cannot flush buffered credit',()=>{
  const {options,tick,storage}=world(),a=create(options);a.start();tick(100);assert.equal(a.owns(),true);
  storage.setItem('sasa-listening-lease-v2',JSON.stringify({owner:'other',token:'new',expires:99999}));
  assert.equal(a.run(()=>assert.fail('stale write')),false);a.stop();assert.ok(storage.getItem('sasa-listening-lease-v2').includes('other'));
});
test('expired lease permits recovery and stale owner skips credit',()=>{
  const {options,tick,setNow}=world(),a=create(options),b=create(options);a.start();tick(100);
  setNow(20000);b.start();assert.equal(a.owns(),false);tick(100);assert.equal(b.owns(),true);
});
test('storage failures disable recording instead of enabling a second writer',()=>{
  let unavailable=0;const lease=create({locks:null,storage:{getItem(){throw Error('denied');}},onUnavailable:()=>unavailable++});
  lease.start();assert.equal(lease.owns(),false);assert.equal(lease.run(()=>assert.fail('write')),false);assert.equal(unavailable,1);
});
test('stopping while a claim is settling releases it without acquiring later',()=>{
  const {options,tick}=world(),a=create(options),b=create(options);a.start();a.stop();tick(200);assert.equal(a.owns(),false);b.start();tick(100);assert.equal(b.owns(),true);
});
test('renewal retains the same fencing token and keeps competitors out',()=>{
  const {options,tick,storage}=world(),a=create(options),b=create(options);a.start();tick(100);const first=JSON.parse(storage.getItem('sasa-listening-lease-v2'));
  b.start();tick(10000);const later=JSON.parse(storage.getItem('sasa-listening-lease-v2'));assert.equal(first.token,later.token);assert.ok(later.expires>first.expires);assert.equal(b.owns(),false);
});
