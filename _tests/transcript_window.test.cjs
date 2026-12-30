const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const base=path.join(__dirname,'..');
const context=vm.createContext({});vm.runInContext(fs.readFileSync(path.join(base,'transcript-window.js'),'utf8'),context);
const api=context.SasaTranscriptWindow;
const cues=Array.from({length:10000},(_,i)=>({t0:i*2,t1:i*2+2,ja:'Synthetic cue '+i,en:i===9876||i===9998?'Needle near the end':'English '+i}));

test('every cue in a 10,000-cue transcript is reachable, searchable, and looked up by timestamp',()=>{
  assert.deepEqual(Array.from(api.findMatches(cues,'nEeDlE')),[9876,9998]);
  assert.equal(api.cueIndexAt(cues,19753),9876);assert.equal(api.cueIndexAt(cues,-1),-1);
  const visited=[];for(let page=1;page<=100;page++){const range=api.windowRange(cues.length,page);assert.ok(range.end-range.start<=100);for(let i=range.start;i<range.end;i++)visited.push(i);}
  assert.deepEqual(visited,Array.from({length:10000},(_,i)=>i));assert.equal(api.windowRange(10000,999).page,100);
});

test('search finds a Chinese phrase in the original transcript',()=>{
  assert.deepEqual(Array.from(api.findMatches([{en:'rain'},{zh:'听雨声'}],'雨声')),[1]);
});

test('the drawer warns when English stops at 38:10 and Japanese continues to 60:40',()=>{
  assert.equal(api.coverageGap([{t0:2285,t1:2290,en:'rain',ja:'雨'},{t0:3630,t1:3640,ja:'雨',en:'*…*'}]),
    'English ends at 38:10 · Japanese continues to 60:40');
});

test('no warning unless the source exceeds English by both two minutes and ten percent',()=>{
  for(const [en,ja] of [[3540,3640],[600,720],[1800,1980]]){
    assert.equal(api.coverageGap([{t0:0,t1:en,en:'rain'},{t0:en,t1:ja,ja:'雨'}]),'');
  }
});

test('a single transcript lane cannot produce an English coverage warning',()=>{
  for(const lane of ['ja','en'])assert.equal(api.coverageGap([{t0:3600,t1:3640,[lane]:'rain'}]),'');
});

test('the warning names Chinese when Japanese is absent, but prefers Japanese when both exist',()=>{
  const chinese=[{t0:2285,t1:2290,en:'rain',zh:'雨'},{t0:3630,t1:3640,zh:'雨'}];
  assert.equal(api.coverageGap(chinese),'English ends at 38:10 · Chinese continues to 60:40');
  assert.equal(api.coverageGap([{...chinese[0],ja:'雨'},chinese[1]]),'');
});

for(const name of ['app.html','library.html'])test(name+' ignores old subtitle responses and errors, including a repeated same-track request',async()=>{
  const source=fs.readFileSync(path.join(base,name),'utf8'),start=source.indexOf('function loadSubs(w)'),end=source.indexOf('function syncCue()',start);
  const pending=[],messages=[],elements=new Map();
  const ctx=vm.createContext({AbortController,Error,Array,Math,Number,Promise,
    SasaTranscriptWindow:api,CUES:[],curCue:-1,curId:'A',subsRevision:0,subsAbort:null,CUELOOP:null,au:{currentTime:0},
    $:id=>{if(!elements.has(id))elements.set(id,{textContent:'',classList:{remove(){}}});return elements.get(id);},
    titleOf:w=>w.id,window:{SasaTools:{resetTranscript(){},applySearch(){}}},cueIndexAt:()=>0,syncCue(){},
    transcriptView:{reset(){},message:s=>messages.push(s)},fetch:(url,options)=>new Promise((resolve,reject)=>pending.push({url,options,resolve,reject}))});
  vm.runInContext(source.slice(start,end),ctx);
  ctx.loadSubs({id:'A'});ctx.loadSubs({id:'A'});assert.equal(pending[0].options.signal.aborted,true);
  pending[1].resolve({ok:true,json:async()=>({cues:[{t0:2,t1:2290,en:'new'},{t0:3630,t1:3640,ja:'雨'}],src:{ja:'creator',en:'machine'}})});await new Promise(setImmediate);
  pending[0].resolve({ok:true,json:async()=>({cues:[{t0:0,en:'stale'}],lang:'ja'})});await new Promise(setImmediate);
  assert.equal(ctx.CUES[0].en,'new');assert.equal(elements.get('trlang').textContent,'JA creator · EN machine');
  assert.equal(elements.get('trgap').textContent,'English ends at 38:10 · Japanese continues to 60:40');
  ctx.loadSubs({id:'A'});ctx.curId='B';ctx.loadSubs({id:'B'});
  assert.equal(elements.get('trgap').textContent,'');
  pending[3].resolve({ok:true,json:async()=>({cues:[],src:{},why:'No talking in this work'})});await new Promise(setImmediate);
  const before=messages.length;pending[2].reject(Error('late A failure'));await new Promise(setImmediate);
  assert.equal(ctx.CUES.length,0);assert.equal(messages.at(-1),'No talking in this work');assert.equal(messages.length,before);
});

test('an untranslated English cue displays a dimmed explanation instead of the marker',async()=>{
  const {chromium}=require('playwright');
  const browser=await chromium.launch({headless:true,executablePath:process.env.SASA_BROWSER||'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'});
  try{
    const page=await browser.newPage();
    await page.setContent('<div id="body"></div>');
    await page.addScriptTag({path:path.join(base,'transcript-window.js')});
    await page.evaluate(()=>SasaTranscriptWindow.mount({body:document.getElementById('body'),format:String,
      cues:()=>[{t0:0,en:'*…*'},{t0:1,en:'ordinary line'}]}).setOpen(true));
    const lines=page.locator('.trcue .tce');
    assert.deepEqual(await lines.allTextContents(),['line not translated','ordinary line']);
    const [marker,ordinary]=await lines.evaluateAll(nodes=>nodes.map(el=>Number(getComputedStyle(el).opacity)));
    assert.ok(marker>0&&marker<ordinary);
  }finally{await browser.close();}
});

test('Chinese uses the source slot once, or a separate slot after English when Japanese is present',async()=>{
  const {chromium}=require('playwright');
  const browser=await chromium.launch({headless:true,executablePath:process.env.SASA_BROWSER||'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'});
  try{
    const page=await browser.newPage();
    await page.setContent('<div id="body"></div>');
    await page.addScriptTag({path:path.join(base,'transcript-window.js')});
    await page.evaluate(()=>SasaTranscriptWindow.mount({body:document.getElementById('body'),format:String,
      cues:()=>[{t0:0,zh:'听雨声'},{t0:1,ja:'雨の音',en:'rain',zh:'雨声'}]}).setOpen(true));
    const rows=page.locator('.trcue');
    const slots=row=>row.locator('.tcb > div').evaluateAll(nodes=>nodes.map(el=>[el.className,el.textContent]));
    assert.deepEqual(await slots(rows.nth(0)),[['tcj','听雨声']]);
    assert.deepEqual(await slots(rows.nth(1)),[['tcj','雨の音'],['tce','rain'],['tcz','雨声']]);
  }finally{await browser.close();}
});

test('10,000-cue browser: lazy rows, remote search, paging/follow, seek, loop extension, triggers, reading, and disposal',async()=>{
  const {chromium}=require('playwright');
  const browser=await chromium.launch({headless:true,executablePath:process.env.SASA_BROWSER||'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'});
  try{
    const page=await browser.newPage({viewport:{width:390,height:844}}),errors=[];page.on('pageerror',e=>errors.push(e.message));await page.route('**/*',r=>r.abort());
    await page.setContent('<style>#trbody{height:400px;overflow:auto}.trcue{height:50px}dialog{width:300px}</style><div id="transcript"><div id="trbody"></div></div>');
    await page.addScriptTag({path:path.join(base,'transcript-window.js')});await page.addScriptTag({path:path.join(base,'player-tools.js')});
    await page.evaluate(()=>{
      window.cues=Array.from({length:10000},(_,i)=>({t0:i*2,t1:i*2+2,ja:'Synthetic cue '+i,en:i===9876||i===9998?'Needle near the end':'English '+i}));
      window.audio=Object.assign(new EventTarget(),{currentTime:0,duration:20000,paused:false});window.seeks=[];
      const seek=t=>{seeks.push(t);audio.currentTime=t;};
      window.view=SasaTranscriptWindow.mount({body:document.getElementById('trbody'),cues:()=>cues,format:String,seek,
        markers:()=>[{t:19754.5,label:'Synthetic trigger'}]});
      window.tools=SasaPlayerTools.mount({audio,work:()=>({id:'fixture',title:'Fixture'}),cues:()=>cues,transcript:view,format:String,title:w=>w.title,
        seek,notice:()=>{},toggle(){},openTranscript:()=>view.setOpen(true),eqPresets:[],getEQ:()=>'',setEQ:()=>true,radioState:()=>null,startRadio(){},stopRadio(){},classicURL:()=>'/'});
      view.reset();view.refresh();
    });
    assert.equal(await page.locator('.trcue').count(),0,'closed drawer must not create cue DOM');
    await page.evaluate(()=>{view.setCurrent(0);view.setOpen(true);});assert.equal(await page.locator('.trcue').count(),100);
    await page.locator('#trsearchbox').fill('needle');assert.equal(await page.locator('#trsearchcount').textContent(),'1/2');
    assert.equal(await page.locator('.trcur').getAttribute('data-i'),'9876');assert.equal(await page.locator('.trcue').count(),100);assert.equal(await page.locator('.trtrig').count(),1);
    await page.locator('#sasa-search-seek').click();assert.equal(await page.evaluate(()=>seeks.at(-1)),19752);
    await page.locator('#trsearchdown').click();assert.equal(await page.locator('.trcur').getAttribute('data-i'),'9998');
    await page.locator('#trsearchup').click();assert.equal(await page.locator('.trcur').getAttribute('data-i'),'9876');
    await page.locator('.trtrig').click();assert.equal(await page.evaluate(()=>seeks.at(-1)),19754.5);
    await page.locator('#trsearchbox').fill('');
    await page.locator('[data-page]').fill('50');await page.locator('[data-jump]').click();assert.equal(await page.locator('.trcue').first().getAttribute('data-i'),'4900');
    await page.evaluate(()=>view.setCurrent(9998));assert.equal(await page.locator('.trcue').first().getAttribute('data-i'),'4900','playback must not yank manual pages');
    await page.locator('[data-current]').click();assert.equal(await page.locator('.trcue').first().getAttribute('data-i'),'9900');assert.equal(await page.evaluate(()=>view.state().follow),false);
    await page.locator('[data-follow]').click();await page.evaluate(()=>view.setCurrent(400));assert.equal(await page.locator('.trcue').first().getAttribute('data-i'),'400');
    await page.locator('#trbody').dispatchEvent('wheel');await page.evaluate(()=>view.setCurrent(9998));assert.equal(await page.locator('.trcue').first().getAttribute('data-i'),'400');
    await page.locator('[data-page]').fill('99');await page.locator('[data-jump]').click();
    await page.locator('.trcue[data-i="9876"]').click();assert.equal(await page.evaluate(()=>seeks.at(-1)),19752);
    await page.locator('#sasa-cue-loop').click();assert.deepEqual(await page.evaluate(()=>tools.getCueLoop().cues),[9876,9876]);
    await page.locator('.trcue[data-i="9878"]').click({modifiers:['Shift']});assert.deepEqual(await page.evaluate(()=>tools.getCueLoop().cues),[9876,9878]);
    assert.equal(await page.locator('.trcue.loop').count(),3);await page.evaluate(()=>view.refresh());assert.equal(await page.locator('.trcue.loop').count(),3);
    await page.locator('[data-nav="next"]').click();await page.locator('.trcue[data-i="9998"]').click({modifiers:['Shift']});
    assert.deepEqual(await page.evaluate(()=>tools.getCueLoop().cues),[9876,9998]);assert.equal(await page.locator('.trcue.loop').count(),99);
    await page.locator('[data-nav="prev"]').click();assert.equal(await page.locator('.trcue.loop').count(),24);
    await page.locator('.trcue[data-i="9878"]').click({modifiers:['Shift']});
    await page.evaluate(()=>{audio.currentTime=19760;audio.dispatchEvent(new Event('timeupdate'));});assert.equal(await page.evaluate(()=>seeks.at(-1)),19752,'cue loop still seeks to its beginning');
    await page.evaluate(()=>tools.open('reading'));assert.equal(await page.locator('.sasa-reading-line').count(),5);assert.match(await page.locator('#sasa-reading-lines').innerText(),/Synthetic cue 9876/);
    await page.evaluate(()=>{tools.close();view.setOpen(false);});assert.equal(await page.locator('.trcue').count(),0);assert.equal(await page.locator('.trtrig').count(),0);
    await page.evaluate(()=>view.setOpen(true));assert.equal(await page.locator('.trcue.loop').count(),3);
    await page.evaluate(()=>{cues=[];view.reset();tools.resetTranscript();});assert.equal(await page.locator('.trcue').count(),0);assert.equal(await page.evaluate(()=>tools.getCueLoop()),null);
    await page.evaluate(()=>{audio.paused=true;tools.open('reading');cues=[{t0:0,t1:3,en:'Late subtitle while paused'}];view.refresh();tools.applySearch(false);});
    assert.match(await page.locator('#sasa-reading-lines').innerText(),/Late subtitle while paused/);
    await page.evaluate(()=>{view.dispose();tools.disposeTranscript();});assert.equal(await page.locator('.trwindow').count(),0);assert.deepEqual(errors,[]);
  }finally{await browser.close();}
});

test('a line stops being current once its time is over, so a stuck cue does not stay lit',()=>{
  const list=[{t0:0,t1:20},{t0:2325.7,t1:2330}];
  assert.deepEqual([-1,10,20.5,100,2326].map(t=>api.activeCueAt(list,t)),[-1,0,0,-1,1]);
  assert.equal(api.activeCueAt([{t0:0}],100),0);
});
