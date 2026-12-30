// realm.js and the login gateway (docs/2026-10-02-login-design.md section 5): the fetch wrapper,
// the media-error check and the /auth/me-driven nav. realm.js is a browser IIFE, so it runs here
// in a vm against a small stub DOM. No network, no browser.
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('fs');
const path=require('path');
const vm=require('vm');
const SRC=fs.readFileSync(path.join(__dirname,'..','realm.js'),'utf8');
const origin='http://localhost:8080';
const tick=()=>new Promise(r=>setTimeout(r,5));

class HTMLMediaElement{}
function node(tag){
  const n={tagName:String(tag).toUpperCase(),children:[],attrs:{},style:{},className:'',textContent:'',href:'',target:'',title:'',
    setAttribute(k,v){this.attrs[k]=String(v);},getAttribute(k){return k in this.attrs?this.attrs[k]:null;},
    hasAttribute(k){return k in this.attrs;},appendChild(c){this.children.push(c);c.parentNode=this;return c;},
    remove(){},addEventListener(){},querySelectorAll(sel){return sel==='a'?this.children.filter(c=>c.tagName==='A'):[];}};
  Object.defineProperty(n,'innerHTML',{set(){n.children=[];},get(){return '';}});
  return n;
}
function response(status,body,headers){
  headers=headers||{};
  return {status,ok:status>=200&&status<300,headers:{get:k=>headers[k]===undefined?null:headers[k]},json:()=>Promise.resolve(body)};
}
// One page load. framed: the page sits in the /app shell's iframe (the normal case for content pages).
// readyState 'loading': the DOMContentLoaded listeners are kept in calls.docListeners for the test to fire.
function load({pathname='/library',search='?realm=core',framed=true,me={status:404},routes={},hasNav=true,readyState='complete'}={}){
  const calls={fetch:[],topReplace:[],replace:[],events:[],winListeners:[],docListeners:[],created:[]};
  const location={href:origin+pathname+search,origin,pathname,search,hash:'',replace:u=>calls.replace.push(u)};
  const topLoc={pathname:'/app',search:'?p='+encodeURIComponent(pathname+search),replace:u=>calls.topReplace.push(u)};
  const nav=node('div');nav.id='realmnav';
  const body=node('body');
  const document={readyState,documentElement:{dataset:{},style:{setProperty(){}},removeAttribute(){}},
    head:node('head'),body,createElement:tag=>{const n=node(tag);calls.created.push(n);return n;},
    getElementById:id=>(id==='realmnav'&&hasNav)?nav:null,
    querySelectorAll:()=>[],querySelector:()=>null,addEventListener:(type,fn)=>calls.docListeners.push({type,fn}),
    dispatchEvent:e=>{calls.events.push(e);return true;}};
  const store={sasa_shell:'1'};
  const nativeFetch=function(url,opts){
    calls.fetch.push({url,opts:opts||{},self:this});
    if(url==='/auth/me')return Promise.resolve(response(me.status,me.body));
    const r=routes[url];
    return r?Promise.resolve(response(r.status,r.body||{},r.headers)):Promise.resolve(response(200,{}));
  };
  const win={location,document,URL,Date,Promise,Array,Object,JSON,encodeURIComponent,HTMLMediaElement,
    CustomEvent:class{constructor(type,init){this.type=type;this.detail=init&&init.detail;}},
    localStorage:{getItem:k=>(k in store?store[k]:null),setItem:(k,v)=>{store[k]=String(v);}},
    history:{pushState(){},replaceState(){}},matchMedia:()=>({matches:false}),
    addEventListener:(type,fn,capture)=>calls.winListeners.push({type,fn,capture}),postMessage(){},fetch:nativeFetch};
  win.window=win;win.self=win;
  win.top=framed?{location:topLoc,postMessage(){}}:win;
  const ctx=vm.createContext(win);
  vm.runInContext(SRC,ctx);
  // Technical pages are nested under details. Include them when checking
  // exactly which destinations the signed-in account can reach.
  const links=n=>n.children.flatMap(c=>c.tagName==='A'?[c.textContent]:links(c));
  return {ctx,win,calls,nav,nativeFetch,labels:()=>links(nav)};
}

test('fetch is wrapped once and a gateway 401 sends the TOP window to /login with next',async()=>{
  const page=load({routes:{'/library.json':{status:401,body:{error:'auth_required'},headers:{'X-Sasayaki-Auth':'required'}}}});
  assert.notEqual(page.win.fetch,page.nativeFetch);
  assert.equal(page.win.fetch.__sasaAuth,true);
  const r=await page.win.fetch('/library.json');
  assert.equal(r.status,401,'the page still gets its response');
  assert.deepEqual(page.calls.topReplace,['/login?next='+encodeURIComponent('/app?p='+encodeURIComponent('/library?realm=core'))]);
  const self=page.calls.fetch.find(c=>c.url==='/library.json').self;
  assert.ok(self&&self.document===page.win.document,'native fetch keeps window as this (no Illegal invocation)');
  // a second copy of realm.js on the same page must not wrap again
  const before=page.win.fetch;vm.runInContext(SRC,page.ctx);
  assert.equal(page.win.fetch,before);
});

test('only a 401 that carries X-Sasayaki-Auth: required redirects; never on /login',async()=>{
  const page=load({routes:{'/a':{status:401,body:{}},'/b':{status:403,body:{error:'forbidden'},headers:{'X-Sasayaki-Auth':'required'}}}});
  await page.win.fetch('/a');await page.win.fetch('/b');
  assert.deepEqual(page.calls.topReplace,[]);
  const login=load({pathname:'/login',search:'',framed:false,routes:{'/x':{status:401,headers:{'X-Sasayaki-Auth':'required'}}}});
  await login.win.fetch('/x');
  assert.deepEqual(login.calls.topReplace,[]);assert.deepEqual(login.calls.replace,[]);
});

test('no gateway (/auth/me 404): nothing set, full nav, no Account link',async()=>{
  const page=load({me:{status:404}});
  await tick();
  assert.equal(page.win.SASA_AUTH,undefined);
  assert.equal(page.calls.events.filter(e=>e.type==='sasa:auth').length,0);
  assert.ok(page.labels().includes('SETTINGS'));
  assert.ok(!page.labels().includes('ACCOUNT'));
});

test('signed in: SASA_AUTH + sasa:auth, nav limited to pages, Account link after the nav buttons',async()=>{
  const me={authenticated:true,configured:true,username:'listener',role:'user',pages:['/app','/home','/library','/discover','/wiki','/stats','/account']};
  const page=load({me:{status:200,body:me}});
  await tick();
  assert.equal(page.win.SASA_AUTH.username,'listener');
  const ev=page.calls.events.find(e=>e.type==='sasa:auth');
  assert.ok(ev);assert.equal(ev.detail.role,'user');
  assert.deepEqual(page.labels(),['HOME','LIBRARY','DISCOVER','WIKI','STATS','ACCOUNT']);
  const acct=page.nav.children.filter(c=>c.tagName==='A').pop();
  assert.equal(acct.href,'/account');assert.equal(acct.target,'_top');
  const admin=load({me:{status:200,body:{authenticated:true,configured:true,username:'a',role:'admin',
    pages:['/','/index.html','/app','/home','/library','/discover','/wiki','/ai-chat','/import','/stats','/health','/metrics','/debug','/settings','/sandbox','/account']}}});
  await tick();
  assert.deepEqual(admin.labels(),['HOME','LIBRARY','DISCOVER','WIKI','IMPORT','STATS','HEALTH','INTEL','DEBUG','SETTINGS','ACCOUNT']);
  assert.ok(!admin.labels().includes('CHAT'),'harness access does not require a Chat navigation page');
});

test('a media error asks /auth/me and redirects only when the session is gone',async()=>{
  const gone=load({me:{status:200,body:{authenticated:false,configured:true}}});
  await tick();
  const listener=gone.calls.winListeners.find(l=>l.type==='error');
  assert.ok(listener);assert.equal(listener.capture,true,'error does not bubble: capture phase');
  const meCalls=()=>gone.calls.fetch.filter(c=>c.url==='/auth/me').length;
  const n=meCalls();
  listener.fn({target:{tagName:'IMG'}});await tick();
  assert.equal(meCalls(),n,'only media elements count');
  listener.fn({target:new HTMLMediaElement()});await tick();
  assert.equal(meCalls(),n+1);
  assert.equal(gone.calls.topReplace.length,1);
  const fine=load({me:{status:200,body:{authenticated:true,configured:true,username:'a',role:'admin',pages:[]}}});
  await tick();
  fine.calls.winListeners.find(l=>l.type==='error').fn({target:new HTMLMediaElement()});await tick();
  assert.deepEqual(fine.calls.topReplace,[]);
  const nogw=load({me:{status:404}});
  await tick();
  nogw.calls.winListeners.find(l=>l.type==='error').fn({target:new HTMLMediaElement()});await tick();
  assert.deepEqual(nogw.calls.topReplace,[]);
});

test('the /app shell document itself: wrapped fetch, media watch, no Account link',async()=>{
  // The shell polls /library.json and owns the <video>: an expired session there must reach /login too.
  const me={authenticated:true,configured:true,username:'listener',role:'user',pages:['/app','/home','/library','/account']};
  const shell=load({pathname:'/app',search:'?p=%2Flibrary',framed:false,me:{status:200,body:me},
    routes:{'/library.json':{status:401,body:{error:'auth_required'},headers:{'X-Sasayaki-Auth':'required'}}}});
  await tick();
  assert.equal(shell.win.fetch.__sasaAuth,true,'the shell wraps fetch as well');
  const listener=shell.calls.winListeners.find(l=>l.type==='error');
  assert.ok(listener);assert.equal(listener.capture,true);
  assert.equal(shell.win.SASA_AUTH.username,'listener');
  // the content frame owns navigation UI: nothing, Account included, is rendered into the shell
  assert.deepEqual(shell.labels(),[]);
  assert.ok(!shell.calls.created.some(n=>n.tagName==='A'),'no anchor anywhere in the shell document');
  await shell.win.fetch('/library.json');
  assert.deepEqual(shell.calls.replace,['/login?next='+encodeURIComponent('/app?p=%2Flibrary')]);
});

test('/auth/me answering before DOMContentLoaded: the first build already has the filtered nav',async()=>{
  const me={authenticated:true,configured:true,username:'listener',role:'user',pages:['/app','/home','/library','/discover','/wiki','/stats','/account']};
  const page=load({me:{status:200,body:me},readyState:'loading'});
  await tick();                                   // /auth/me has resolved; the page is still parsing
  assert.equal(page.win.SASA_AUTH.username,'listener');
  assert.deepEqual(page.labels(),[],'no build before DOMContentLoaded');
  const ready=page.calls.docListeners.filter(l=>l.type==='DOMContentLoaded');
  assert.ok(ready.length>=1);
  ready.forEach(l=>l.fn());
  assert.deepEqual(page.labels(),['HOME','LIBRARY','DISCOVER','WIKI','STATS','ACCOUNT']);
});
