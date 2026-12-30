/* Complete player-tool flows against synthetic audio and in-memory API responses only.
 * No production files, external services, reviews, bookmarks or listening ledger are modified. */
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),http=require('node:http');
const {chromium}=require('playwright');
const root=path.resolve(__dirname,'..');
const wav=(()=>{const rate=8000,seconds=180,n=rate*seconds,b=Buffer.alloc(44+n*2);b.write('RIFF');b.writeUInt32LE(b.length-8,4);b.write('WAVEfmt ',8);b.writeUInt32LE(16,16);b.writeUInt16LE(1,20);b.writeUInt16LE(1,22);b.writeUInt32LE(rate,24);b.writeUInt32LE(rate*2,28);b.writeUInt16LE(2,32);b.writeUInt16LE(16,34);b.write('data',36);b.writeUInt32LE(n*2,40);for(let i=0;i<n;i++)b.writeInt16LE(Math.sin(i*2*Math.PI*110/rate)*1000,44+i*2);return b;})();
(async()=>{
 let server=null,base=process.env.SASA_TEST_URL;
 if(!base){server=http.createServer((req,res)=>{const url=new URL(req.url,'http://localhost');const aliases={'/app':'app.html','/library':'library.html','/wiki':'wiki.html','/settings':'settings.html'};const name=aliases[url.pathname]||(/^\/[a-z][a-z0-9-]*\.(js|css)$/.test(url.pathname)?url.pathname.slice(1):null);if(name&&fs.existsSync(path.join(root,name))){res.setHeader('Content-Type',name.endsWith('.html')?'text/html':name.endsWith('.css')?'text/css':'text/javascript');res.end(fs.readFileSync(path.join(root,name)));}else{res.setHeader('Content-Type','application/json');res.end('{}');}});await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));base='http://127.0.0.1:'+server.address().port;}
 const browser=await chromium.launch({headless:true,executablePath:process.env.SASA_BROWSER||'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'});
 try{
  const context=await browser.newContext({viewport:{width:1280,height:900},acceptDownloads:true}),page=await context.newPage(),errors=[],writes=[],beats=[];
  const works=['one','two','three'].map((name,i)=>({id:'DLsite/Audio/Fixture/Album/'+name+'.wav',base:name,title:'Fixture '+name,creator:'Fixture',dur:180,kind:'audio',platform:'dlsite',tags:[],date:'2026-09-21'}));
  const neighbors={'Fixture/one':[{k:'Fixture/two'},{k:'Fixture/three'}],'Fixture/three':[{k:'Fixture/one'}]},saved={};let failSave=false;
  const product={circle:'Fixture',title:'Album',jacket:'DLsite/Audio/Fixture/Album/cover.png',images:['image1.png','image2.png'],scripts:[{name:'Script.txt',text:'Fixture <script> & script text'}]};
  const cues=[{t0:0,t1:10,ja:'一つ',en:'soft rain',ko:'하나'},{t0:10,t1:20,ja:'二つ',en:'quiet whisper',ko:'둘'},{t0:20,t1:30,ja:'三つ',en:'gentle rain',ko:'셋'}];
  page.on('pageerror',e=>errors.push(e.message));
  await context.addInitScript(()=>{window.fixtureSessionActions={};const old=navigator.mediaSession?.setActionHandler.bind(navigator.mediaSession);if(old)navigator.mediaSession.setActionHandler=(action,fn)=>{window.fixtureSessionActions[action]=fn;return old(action,fn);};});
  await context.route('**/*',async route=>{
   const request=route.request(),u=new URL(request.url());if(u.origin!==new URL(base).origin)return route.abort();
   if(['/player-tools.js','/player-tools.css','/player-radio.js'].includes(u.pathname))return route.fulfill({contentType:u.pathname.endsWith('.css')?'text/css':'text/javascript',body:fs.readFileSync(path.join(root,u.pathname.slice(1)))});
   if(u.pathname==='/library/revision')return route.fulfill({json:{revision:'fixture'}});
   if(u.pathname==='/library.json')return route.fulfill({json:works});
   if(u.pathname==='/audio')return route.fulfill({contentType:'audio/wav',body:wav,headers:{'Accept-Ranges':'bytes'}});
   if(u.pathname==='/subs')return route.fulfill({json:{cues,lang:'en'}});
   if(u.pathname==='/similar_works.json')return route.fulfill({json:{works:neighbors}});
   if(u.pathname==='/dlsite.json')return route.fulfill({json:{products:[product]}});
   if(u.pathname==='/dlimg')return route.fulfill({contentType:'image/svg+xml',body:'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"><rect width="100" height="100" fill="teal"/></svg>'});
   if(u.pathname==='/bookmarks.json')return route.fulfill({json:saved});
   if(u.pathname==='/bookmarks/save'){
    const body=JSON.parse(request.postData());writes.push(body);if(failSave)return route.fulfill({status:500,json:{ok:false}});
    saved[body.id]=(saved[body.id]||[]).filter(b=>b.id!==body.bookmarkId);saved[body.id].push({id:body.bookmarkId,t:body.t,end:body.end||null,text:body.text});return route.fulfill({json:{ok:true}});
   }
   if(u.pathname==='/bookmarks/delete'){const b=JSON.parse(request.postData());saved[b.id]=(saved[b.id]||[]).filter(x=>x.id!==b.bookmarkId);return route.fulfill({json:{ok:true}});}
   if(['/progress.json','/reviews.json'].includes(u.pathname))return route.fulfill({json:{}});
   if(u.pathname==='/listen'){beats.push(JSON.parse(request.postData()));return route.fulfill({json:{ok:true}});}
   if(['/progress/save','/reviews/save'].includes(u.pathname))return route.fulfill({json:{ok:true}});
   return route.continue();
  });
  await page.goto(base+'/library?realm=core');await page.waitForFunction(()=>window.SasaTools&&ALL.length===3);
  let frame=page.frames().find(f=>f.parentFrame());await frame.waitForFunction(()=>ALL.length===3);
  await frame.evaluate(id=>playWork(ALL.find(w=>w.id===id)),works[0].id);
  await page.waitForFunction(()=>!au.paused&&au.currentTime>.3&&CUES.length===3);
  await frame.evaluate(id=>kasStart(ALL.find(w=>w.id===id)),works[1].id);
  await page.waitForFunction(()=>SasaPlayer.getState().B.id&&!SasaPlayer.getState().B.paused);
  await page.evaluate(()=>{window.fixtureA=au;window.fixtureB=playerMix.elements.B;window.fixtureASrc=au.src;});
  const stable=async(label)=>assert.equal(await page.evaluate(()=>au===fixtureA&&playerMix.elements.B===fixtureB&&au.src===fixtureASrc&&!au.paused&&!fixtureB.paused),true,label);
  await page.locator('#mixToolsMini').click();
  const output=process.env.SASA_QA_OUTPUT;if(output){fs.mkdirSync(output,{recursive:true});await page.screenshot({path:path.join(output,'player-tools-desktop.png')});}
  await page.locator('[data-tool="bookmarks"]').click();
  await page.locator('#sasa-book-label').fill('Saved fixture moment');await page.locator('#sasa-book-add').click();await page.waitForSelector('.sasa-book-row');
  assert.equal(saved[works[0].id].length,1);assert.equal(writes[0].id,works[0].id);
  await page.evaluate(()=>playerMix.seek('A',12));await page.locator('[data-book-action="stretch"]').click();await page.waitForFunction(()=>document.querySelector('.sasa-book-row small'));
  assert.ok(saved[works[0].id][0].end>=12);
  const download=page.waitForEvent('download');await page.locator('#sasa-book-export').click();assert.match((await download).suggestedFilename(),/\.md$/);
  failSave=true;await page.locator('#sasa-book-add').click();await page.waitForFunction(()=>document.querySelector('#sasa-bookmarks .sasa-feedback').textContent.includes('could not'));
  assert.equal(saved[works[0].id].length,1);assert.equal(await page.locator('.sasa-book-row').count(),1);failSave=false;
  await page.keyboard.press('Escape');await stable('bookmark save/export never replaces or pauses either media element');
  await page.locator('#mixToolsMini').click();await page.locator('[data-tool="eq"]').click();await page.locator('#sasa-eq-presets [data-eq="Bass boost"]').click();
  assert.equal(await page.evaluate(()=>playerMix.snapshot().eq),'Bass boost');await page.locator('#sasa-eq-presets [data-eq="Standard"]').click();await page.keyboard.press('Escape');await stable('EQ preserves both sources and playback');
  await page.evaluate(()=>SasaTools.open('search'));await page.locator('#trsearchbox').fill('rain');assert.equal(await page.locator('#trsearchcount').innerText(),'1/2');await page.locator('#trsearchdown').click();assert.equal(await page.locator('#trsearchcount').innerText(),'2/2');
  await page.locator('#sasa-search-seek').click();await page.waitForFunction(()=>au.currentTime>=20&&au.currentTime<22);
  await page.evaluate(()=>playerMix.seek('A',11));await page.waitForFunction(()=>!au.seeking);await page.locator('#sasa-cue-loop').click();
  assert.deepEqual(await page.evaluate(()=>SasaTools.getCueLoop().cues),[1,1]);
  await page.locator('.trcue[data-i="2"]').click({modifiers:['Shift']});assert.deepEqual(await page.evaluate(()=>SasaTools.getCueLoop().cues),[1,2]);
  await page.evaluate(()=>{au.currentTime=31;au.dispatchEvent(new Event('timeupdate'));});await page.waitForFunction(()=>au.currentTime>=10&&au.currentTime<12);
  await page.locator('#sasa-cue-loop').click();assert.equal(await page.evaluate(()=>SasaTools.getCueLoop()),null);await page.evaluate(()=>playerMix.seek('A',21));await page.locator('#trx').click();
  await page.evaluate(()=>SasaTools.open('reading'));assert.match(await page.locator('#sasa-reading-lines').innerText(),/gentle rain/);await page.locator('[data-language="ko"]').click();assert.match(await page.locator('#sasa-reading-lines').innerText(),/셋/);await page.keyboard.press('Escape');await stable('reading and transcript search preserve media identity');
  await page.evaluate(()=>SasaTools.open('bedside'));await page.locator('#sasa-bed-toggle').click();assert.equal(await page.evaluate(()=>au.paused),true);assert.equal(await page.evaluate(()=>fixtureB.paused),false);await page.locator('#sasa-bed-toggle').click();await page.keyboard.press('Escape');await stable('bedside resumes A without resetting B');
  await page.evaluate(()=>SasaTools.open('gallery'));await page.waitForSelector('#sasa-gallery[open]');await page.locator('[data-image="0"]').click();await page.locator('#sasa-image-next').click();assert.match(await page.locator('#sasa-image-content').getAttribute('src'),/image2/);await page.keyboard.press('Escape');await page.locator('[data-gallery-tab="scripts"]').click();assert.match(await page.locator('#sasa-gallery-body pre').innerText(),/Fixture <script> & script text/);await page.keyboard.press('Escape');await stable('gallery does not navigate or touch A/B');
  await page.evaluate(()=>SasaNavigate('/wiki?realm=core'));await page.waitForFunction(()=>SasaNavController.framePath()==='/wiki?realm=core');await stable('tools survive content-page navigation');
  await page.evaluate(()=>SasaTools.open('bookmarks'));assert.equal(await page.locator('.sasa-book-row').count(),1);await page.locator('[data-book-action="delete"]').click();await page.waitForFunction(()=>!document.querySelector('.sasa-book-row'));await page.keyboard.press('Escape');
  const timeBeforeRadio=await page.evaluate(()=>au.currentTime);await page.evaluate(()=>startShellRadio(curId));assert.ok(await page.evaluate(t=>au.currentTime>=t,timeBeforeRadio),'starting radio from current A does not reset it');await stable('radio seed preserves current mix');
  await page.evaluate(()=>step(1));await page.waitForFunction(id=>curId===id&&!au.paused,works[2].id);
  assert.equal(await page.evaluate(()=>fixtureB===playerMix.elements.B&&!fixtureB.paused),true);assert.equal(await page.evaluate(()=>au===fixtureA),true,'radio changes the existing element source only');
  await page.evaluate(()=>shellRadio.stop());assert.equal(await page.evaluate(()=>shellRadio.snapshot()),null);
  if(output){await page.evaluate(()=>{if(tdOpen)closeDrawer();openFull();});await page.waitForFunction(()=>getComputedStyle(document.getElementById('fullplayer')).opacity==='1');await page.screenshot({path:path.join(output,'player-full-desktop.png')});await page.setViewportSize({width:375,height:812});await page.mouse.move(0,0);await page.screenshot({path:path.join(output,'player-full-android-width.png')});assert.ok(await page.locator('#mixGainB').evaluate(el=>el.getBoundingClientRect().bottom)<812,'both deck volume controls fit on the phone screen');await page.setViewportSize({width:320,height:812});assert.equal(await page.locator('#fullplayer').evaluate(el=>el.scrollWidth<=el.clientWidth),true,'320px player must not overflow horizontally');await page.screenshot({path:path.join(output,'player-full-320.png')});await page.setViewportSize({width:375,height:812});await page.locator('#mixToolsFull').click();await page.screenshot({path:path.join(output,'player-tools-android-width.png')});await page.keyboard.press('Escape');await page.keyboard.press('Escape');}
  await page.evaluate(()=>fixtureSessionActions.pause());assert.equal(await page.evaluate(()=>au.paused&&fixtureB.paused),true);await page.evaluate(()=>fixtureSessionActions.play());await page.waitForFunction(()=>!au.paused&&!fixtureB.paused);
  await page.evaluate(()=>playerMix.pause('B'));await page.evaluate(()=>fixtureSessionActions.pause());await page.evaluate(()=>fixtureSessionActions.play());await page.waitForFunction(()=>!au.paused);assert.equal(await page.evaluate(()=>fixtureB.paused),true,'OS resume respects manual B pause');
  await page.evaluate(()=>fixtureSessionActions.seekto({seekTime:30}));await page.waitForFunction(()=>au.currentTime>=30&&au.currentTime<32);
  await page.evaluate(()=>fixtureSessionActions.stop());assert.equal(await page.evaluate(()=>au.paused&&fixtureB.paused),true);
  assert.ok(beats.every(b=>b.id!==works[1].id),'B never writes listening credit');
  // The same shared tools mount in standalone recovery, with its original transport adapter.
  const classic=await context.newPage();classic.on('pageerror',e=>errors.push(e.message));await classic.goto(base+'/library?realm=core&shell=0');await classic.waitForFunction(()=>window.SasaTools&&ALL.length===3);
  await classic.evaluate(id=>playWork(ALL.find(w=>w.id===id)),works[0].id);await classic.waitForFunction(()=>!au.paused&&CUES.length===3);
  await classic.evaluate(()=>openBmPanel());await classic.waitForSelector('#sasa-bookmarks[open]');await classic.keyboard.press('Escape');await classic.evaluate(()=>openReadingMode());await classic.waitForSelector('#sasa-reading[open]');await classic.keyboard.press('Escape');await classic.evaluate(()=>au.pause());
  // An outstanding bookmark fetch must never combine A's old identity with a replacement's time.
  const race=await context.newPage();race.on('pageerror',e=>errors.push(e.message));let releaseBooks,releaseGallery;
  const booksGate=new Promise(resolve=>{releaseBooks=resolve;}),galleryGate=new Promise(resolve=>{releaseGallery=resolve;});
  await race.route('**/bookmarks.json',async route=>{await booksGate;return route.fulfill({json:{}});});
  await race.route('**/dlsite.json',async route=>{await galleryGate;return route.fulfill({json:{products:[product]}});});
  await race.goto(base+'/app?p='+encodeURIComponent('/library?realm=core'));await race.waitForFunction(()=>window.SasaTools&&ALL.length===3);
  await race.evaluate(id=>{QUEUE=[ALL.find(w=>w.id===id)];playWork(QUEUE[0]);},works[0].id);await race.waitForFunction(()=>!au.paused);
  const writesBeforeRace=writes.length;await race.evaluate(()=>{window.pendingBookmark=SasaTools.addBookmark();});
  await race.evaluate(id=>playWork(ALL.find(w=>w.id===id)),works[2].id);releaseBooks();await race.evaluate(()=>pendingBookmark);
  assert.equal(writes.length,writesBeforeRace,'track replacement while loading bookmarks does not write a mixed record');
  await race.evaluate(()=>{SasaTools.open('gallery');SasaTools.open('bedside');});releaseGallery();await race.waitForResponse(response=>new URL(response.url()).pathname==='/dlsite.json');
  assert.equal(await race.locator('#sasa-bedside').evaluate(d=>d.open),true);assert.equal(await race.locator('#sasa-gallery').evaluate(d=>d.open),false,'late gallery cannot replace a newer tool');
  await race.evaluate(()=>playerMix.stopSession());
  assert.deepEqual(errors,[]);console.log(JSON.stringify({passed:true,features:['bookmarks','clips','export','save failure','EQ','transcript search','reading','bedside','gallery','radio','MediaSession','classic reuse'],bookmarkWrites:writes.length,beats:beats.length,browserErrors:errors}));
 }finally{await browser.close();if(server){server.closeAllConnections();await new Promise(resolve=>server.close(resolve));}}
})().catch(error=>{console.error(error);process.exit(1);});
