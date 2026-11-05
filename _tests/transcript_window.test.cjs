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

for(const name of ['app.html','library.html'])test(name+' ignores old subtitle responses and errors, including a repeated same-track request',async()=>{
  const source=fs.readFileSync(path.join(base,name),'utf8'),start=source.indexOf('function loadSubs(w)'),end=source.indexOf('function syncCue()',start);
  const pending=[],messages=[],elements=new Map();
  const ctx=vm.createContext({AbortController,Error,Array,Math,Number,Promise,
    CUES:[],curCue:-1,curId:'A',subsRevision:0,subsAbort:null,CUELOOP:null,au:{currentTime:0},
    $:id=>{if(!elements.has(id))elements.set(id,{textContent:'',classList:{remove(){}}});return elements.get(id);},
    titleOf:w=>w.id,window:{SasaTools:{resetTranscript(){},applySearch(){}}},cueIndexAt:()=>0,syncCue(){},
    transcriptView:{reset(){},message:s=>messages.push(s)},fetch:(url,options)=>new Promise((resolve,reject)=>pending.push({url,options,resolve,reject}))});
  vm.runInContext(source.slice(start,end),ctx);
  ctx.loadSubs({id:'A'});ctx.loadSubs({id:'A'});assert.equal(pending[0].options.signal.aborted,true);
  pending[1].resolve({ok:true,json:async()=>({cues:[{t0:2,en:'new'}],lang:'en'})});await new Promise(setImmediate);
  pending[0].resolve({ok:true,json:async()=>({cues:[{t0:0,en:'stale'}],lang:'ja'})});await new Promise(setImmediate);
  assert.equal(ctx.CUES[0].en,'new');assert.equal(elements.get('trlang').textContent,'en');
  ctx.loadSubs({id:'A'});ctx.curId='B';ctx.loadSubs({id:'B'});
  pending[3].resolve({ok:true,json:async()=>({cues:[{t0:3,en:'current B'}]})});await new Promise(setImmediate);
  const before=messages.length;pending[2].reject(Error('late A failure'));await new Promise(setImmediate);
  assert.equal(ctx.CUES[0].en,'current B');assert.equal(messages.length,before);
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
