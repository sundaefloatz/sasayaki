const test=require('node:test');
const assert=require('node:assert/strict');
const {install}=require('../shell-navigation.js');

function fixture(){
  const origin='http://fixture.test',loads=[],history=[],events={},frameEvents={};
  const location={origin,pathname:'/app',search:'?p=%2Flibrary'};
  const frameLocation={pathname:'/',search:'',hash:'',replace:path=>loads.push(path)};
  const write=(kind,state,title,path)=>{const url=new URL(path,origin);Object.assign(location,{pathname:url.pathname,search:url.search});history.push({kind,state});};
  const window={location,history:{replaceState:(...args)=>write('replace',...args),pushState:(...args)=>write('push',...args)},addEventListener:(name,fn)=>events[name]=fn};
  const frame={contentWindow:{location:frameLocation},addEventListener:(name,fn)=>frameEvents[name]=fn};
  const setFrame=path=>{const url=new URL(path,origin);Object.assign(frameLocation,{pathname:url.pathname,search:url.search,hash:url.hash});};
  const navigation=install({window,frame});
  setFrame('/library');navigation.hello({path:'/library'});
  return {navigation,loads,history,setFrame,frameEvents};
}

test('ordinary content navigation only changes the one iframe',()=>{
  const f=fixture();f.navigation.navigate('/discover');
  assert.deepEqual(f.loads,['/library','/discover']);
  f.setFrame('/discover');assert.equal(f.navigation.hello({path:'/discover'}),true);
  assert.equal(f.navigation.current(),'/discover');
});

test('programmatic page navigation announces intent before the new document arrives',()=>{
  const f=fixture();
  assert.equal(f.navigation.message({mode:'navigate',path:'/wiki#fixture'}),true);
  f.setFrame('/wiki#fixture');
  assert.equal(f.navigation.hello({path:'/wiki#fixture'}),true);
  f.frameEvents.load();
  assert.equal(f.navigation.current(),'/wiki#fixture');
  assert.deepEqual(f.loads,['/library','/wiki#fixture']);
  assert.equal(f.history.at(-1).kind,'push');
});

test('an older iframe cannot override a newer pending shell navigation',()=>{
  const f=fixture();f.navigation.navigate('/discover');
  f.setFrame('/wiki#old');assert.equal(f.navigation.hello({path:'/wiki#old'}),false);
  f.frameEvents.load();assert.equal(f.loads.at(-1),'/discover');
  f.setFrame('/discover');assert.equal(f.navigation.hello({path:'/discover'}),true);
  assert.equal(f.navigation.current(),'/discover');
});

test('unknown or external paths never become shell content',()=>{
  const f=fixture();assert.equal(f.navigation.navigate('https://elsewhere.test/'),false);
  assert.equal(f.navigation.navigate('/audio?id=fixture'),false);
  assert.equal(f.navigation.current(),'/library');
});
