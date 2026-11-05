const {test}=require('node:test');
const assert=require('node:assert/strict');
const nav=require('../shell-navigation.js');
const origin='http://localhost:8080';
test('preserves creator/work deep links and query without allowing a nested or foreign shell',()=>{
  assert.equal(nav.contentPath('/wiki?creator=sample&realm=sandbox#work-42',origin),'/wiki?creator=sample&realm=sandbox#work-42');
  for(const bad of ['/app?p=%2Fapp','//elsewhere.test','/\\elsewhere.test','javascript:alert(1)','https://elsewhere.test','/audio?id=one','/listen','/library\n'])assert.equal(nav.contentPath(bad,origin),null,bad);
  assert.equal(nav.contentPath('/library?shell=0&realm=core',origin),'/library?realm=core');
  assert.equal(nav.standaloneURL('/wiki#creator',origin),'/wiki?shell=0#creator');
});
test('navigation preserves the frame, gives one history entry, and ignores stale hello',()=>{
  const events={}, frameEvents={}, history=[],loads=[];
  const loc={origin,pathname:'/app',search:'?p=%2Flibrary',hash:''};
  const frameLoc={pathname:'blank',search:'',hash:'',replace(path){loads.push(path);}};
  const w={location:loc,addEventListener:(name,fn)=>events[name]=fn,history:{
    replaceState(state,_,href){history.push(['replace',state,href]);loc.search=href.slice(4);},
    pushState(state,_,href){history.push(['push',state,href]);loc.search=href.slice(4);}
  }};
  const frame={contentWindow:{location:frameLoc},addEventListener:(name,fn)=>frameEvents[name]=fn};
  const api=nav.install({window:w,frame});
  function arrive(path){const u=new URL(path,origin);Object.assign(frameLoc,{pathname:u.pathname,search:u.search,hash:u.hash});api.hello({path});}
  arrive('/library');
  assert.equal(api.navigate('/wiki#creator'),true);assert.equal(history.filter(x=>x[0]==='push').length,1);
  api.navigate('/stats');api.hello({path:'/wiki#creator'});assert.equal(api.current(),'/stats');
  arrive('/stats');assert.equal(api.framePath(),'/stats');
  assert.equal(api.hello({path:'/library'}),false,'old document hello must not rewrite history');
  loc.search='?p=%2Fwiki%23creator';events.popstate();arrive('/wiki#creator');
  assert.equal(loads.at(-1),'/wiki#creator');assert.equal(history.filter(x=>x[0]==='push').length,2);
  assert.equal(api.navigate('/app?p=%2Fapp'),false);
  api.navigate('/stats');
  api.navigate('/wiki#creator'); // cancel a pending navigation by returning to the still visible page
  assert.equal(loads.at(-1),'/wiki#creator');arrive('/wiki#creator');
  api.navigate('/wiki#other');arrive('/wiki#other');
  assert.equal(api.current(),'/wiki#other');
  api.navigate('/stats');api.navigate('/wiki#latest');
  Object.assign(frameLoc,{pathname:'/stats',search:'',hash:''});frameEvents.load();
  assert.equal(loads.at(-1),'/wiki#latest','an older document commit must restore the latest intent');
  arrive('/wiki#latest');
  Object.assign(frameLoc,{pathname:'/stats',search:'',hash:''});
  assert.equal(api.hello({path:'/stats'}),false,'a late document cannot replace an acknowledged newer intent');
  assert.equal(api.message({path:'/stats',replace:true}),false);
  frameEvents.load();assert.equal(loads.at(-1),'/wiki#latest');arrive('/wiki#latest');
});
