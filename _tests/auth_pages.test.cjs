// auth_account.html and auth_login.html (docs/2026-10-02-login-design.md section 4): the account page's
// sign-out buttons and the phone-sized inputs. The page script is a browser IIFE, so it runs here in a vm
// against a small stub DOM. No network, no browser.
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('fs');
const path=require('path');
const vm=require('vm');
const read=name=>fs.readFileSync(path.join(__dirname,'..',name),'utf8');
const ACCOUNT=read('auth_account.html');
const LOGIN=read('auth_login.html');
const tick=()=>new Promise(r=>setTimeout(r,5));

function scripts(html){return [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m=>m[1]);}
function response(status,body,headers){
  headers=headers||{};
  return {status,ok:status>=200&&status<300,headers:{get:k=>headers[k]===undefined?null:headers[k]},
    json:()=>Promise.resolve(body||{})};
}
function element(id){
  return {id,value:'',disabled:false,hidden:id==='body',textContent:'',className:'',handlers:{},
    addEventListener(type,fn){this.handlers[type]=fn;},focus(){}};
}
// One load of the account page, signed in. routes: path -> response, or 'reject' for a network failure.
async function account(routes){
  const els={};
  const calls={fetch:[],replace:[]};
  const document={getElementById:id=>els[id]||(els[id]=element(id))};
  const fetch=(url,opts)=>{
    calls.fetch.push({url,opts:opts||{}});
    if(url==='/auth/me')return Promise.resolve(response(200,{authenticated:true,configured:true,username:'ada',role:'admin'}));
    const r=routes[url];
    if(r==='reject')return Promise.reject(new TypeError('Failed to fetch'));
    return Promise.resolve(r||response(404,{error:'not_found'}));
  };
  const win={document,fetch,JSON,Promise,location:{replace:u=>calls.replace.push(u)}};
  win.window=win;win.self=win;win.top=win;
  vm.runInContext(scripts(ACCOUNT)[1],vm.createContext(win));
  await tick();
  return {els,calls,click:async id=>{els[id].handlers.click.call(els[id]);await tick();await tick();}};
}

test('the account page loads signed in',async()=>{
  const page=await account({});
  assert.equal(page.els.name.textContent,'ada');
  assert.equal(page.els.body.hidden,false);
  assert.deepEqual(page.calls.replace,[]);
});

test('sign out goes to /login once the session is revoked',async()=>{
  for(const id of ['logout','logoutAll']){
    const page=await account({'/auth/logout':response(200,{ok:true}),'/auth/logout-all':response(200,{ok:true})});
    await page.click(id);
    assert.deepEqual(page.calls.replace,['/login'],id);
    assert.equal(page.calls.fetch.at(-1).opts.method,'POST');
  }
});

test('a session that is already gone counts as signed out',async()=>{
  const gone=response(401,{error:'auth_required'},{'X-Sasayaki-Auth':'required'});
  const page=await account({'/auth/logout-all':gone});
  await page.click('logoutAll');
  assert.deepEqual(page.calls.replace,['/login']);
});

test('a refused or failed sign-out stays on the page and says so',async()=>{
  // 503: users.json does not parse, nothing was revoked; 403: a bad Origin. Going to /login would
  // bounce straight back to /app (the session is still valid) and hide that every session lives on.
  const cases=[['logoutAll','/auth/logout-all',response(503,{error:'store_unreadable'})],
               ['logout','/auth/logout',response(403,{error:'bad_origin'})],
               ['logoutAll','/auth/logout-all',response(401,{error:'invalid'})]];
  for(const [id,url,r] of cases){
    const page=await account({[url]:r});
    await page.click(id);
    assert.deepEqual(page.calls.replace,[],id+' '+r.status);
    assert.equal(page.els[id].disabled,false,'the button can be pressed again');
    assert.match(page.els.msg.textContent,/still signed in/i);
    assert.match(page.els.msg.textContent,new RegExp(String(r.status)));
  }
  const down=await account({'/auth/logout':'reject'});
  await down.click('logout');
  assert.deepEqual(down.calls.replace,[]);
  assert.equal(down.els.logout.disabled,false);
  assert.match(down.els.msg.textContent,/did not answer/);
});

test('text inputs are 16px so iOS Safari does not zoom the page on focus',()=>{
  for(const [name,html,selector] of [['auth_login.html',LOGIN,'input[type=text],input[type=password]{'],
                                     ['auth_account.html',ACCOUNT,'input[type=password]{']]){
    const start=html.indexOf(selector);
    assert.ok(start>=0,name);
    const rule=html.slice(start,html.indexOf('}',start));
    // after the font shorthand (which resets the size), or the shorthand wins
    assert.match(rule,/font:inherit;[^}]*font-size:16px/,name);
  }
});
