/* Offline visual and interaction checks. Run with node _tests/year_end_ui.cjs.
   Optionally set SASA_UI_BASELINE to a directory of previous UI files. */
const path=require('node:path'),fs=require('node:fs'),assert=require('node:assert/strict');
const {chromium}=require('playwright');
const root=path.resolve(__dirname,'..'),before=process.env.SASA_UI_BASELINE;
const output=path.join(root,'_team','screenshots','year-end',before?'before':'after');
fs.mkdirSync(output,{recursive:true});
const titles=['Soft rain on the veranda','Whispers and mint tea','A walk through the old forest','Snowfall at midnight','Letters from the seaside','Autumn leaves','Distant thunder','Wind chimes','Reading by candlelight','Night train','The garden after rain','Spring morning'];
const creators=['Sora · 空','Yuki · 雪','Akari · あかり','Rin · 凛'];
const rows=titles.map((title,i)=>({id:'Fixture/'+i+'.wav',title,base:title,creator:creators[i%4],date:'2026-12-'+(28-i),kind:'audio',thumb:'/thumb?id='+i,dur:i?432*i+31:180,subs:['ja','en'],tags:['rain','whisper','binaural'],platform:'youtube',rating:4.6,dlCount:1400}));
const wav=Buffer.alloc(44+8000*180,128);wav.write('RIFF');wav.writeUInt32LE(wav.length-8,4);wav.write('WAVEfmt ',8);wav.writeUInt32LE(16,16);wav.writeUInt16LE(1,20);wav.writeUInt16LE(1,22);wav.writeUInt32LE(8000,24);wav.writeUInt32LE(8000,28);wav.writeUInt16LE(1,32);wav.writeUInt16LE(8,34);wav.write('data',36);wav.writeUInt32LE(wav.length-44,40);
const art=n=>'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 480 360"><defs><linearGradient id="a" x2="0" y2="1"><stop stop-color="hsl('+n+',40%,38%)"/><stop offset="1" stop-color="#ffcaaf"/></linearGradient></defs><rect fill="url(#a)" width="480" height="360"/><circle cx="'+(120+n%220)+'" cy="140" r="60" fill="#fff0cc"/><path fill="#372443" opacity=".5" d="M0 260L140 180L280 266L410 180L480 230V360H0Z"/><path fill="#201e31" d="M0 276Q120 320 274 285T480 240V360H0Z"/></svg>';
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.SASA_BROWSER||'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'});
 try{
 for(const width of (process.argv.includes('--desktop-only')?[1366]:[1366,390,320])){
  const page=await browser.newPage({viewport:{width,height:width===1366?900:844},hasTouch:width<500,isMobile:width<500,reducedMotion:'reduce'});
  const errors=[];let fail=false;
  page.setDefaultTimeout(6500);
  page.on('pageerror',e=>errors.push(e.stack));
  await page.addInitScript(()=>{Math.random=()=>.31;});
  await page.route('**/*',r=>{
   const url=new URL(r.request().url());if(url.hostname!=='fixture.test')return r.abort();
   let f=url.pathname.slice(1);
   if(['app','home','discover','library','gallery','settings','stats','wiki','health','import','metrics','sandbox','console'].includes(f))f+='.html';
   if(/^(?:fonts\/)?[\w.-]+\.(?:js|css|html|woff2|ttf)$/.test(f)){
    const source=before&&fs.existsSync(path.join(before,f))?before:root;
    if(fs.existsSync(path.join(source,f)))return r.fulfill({path:path.join(source,f)});
   }
   if(f==='thumb'||f==='pfp')return r.fulfill({contentType:'image/svg+xml',body:art(((Number((url.searchParams.get('id')||'0').match(/\d+/)?.[0])||0)*43+238)%360)});
   if(f==='audio')return fail?r.fulfill({status:503}):r.fulfill({contentType:'audio/wav',body:wav,headers:{'Accept-Ranges':'bytes'}});
   const json={'library.json':rows,'library/revision':{revision:'fixture'},'reviews.json':{[rows[2].id]:{liked:true,stars:4}},'progress.json':{[rows[5].id]:{dur:2191,sec:1000,pct:.456,updated:1}},'subs':{cues:[{t0:0,t1:30,ja:'雨',en:'Soft rain'}]},'wiki.json':[]};
   return r.fulfill({json:json[f]||{}});
  });
  const shot=async name=>{
   await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
   await page.screenshot({path:path.join(output,width+'-'+name+'.png'),animations:'disabled'});
  };
  await page.goto('http://fixture.test/app?p='+encodeURIComponent('/library?realm=core'));
  const frame=page.frameLocator('#stage');
  await frame.locator('#grid .card').first().waitFor();
  await page.waitForFunction(()=>window.SasaPlayer?.ready&&ALL.length>0);
  await page.evaluate(()=>document.getElementById('stage').contentDocument.fonts.ready);
  await frame.locator('#grid img.thumb.on').first().waitFor({state:'attached'});
  await shot('library');
  if(!before&&width<720){
    await frame.locator('#mobileSort').selectOption('durd');
    assert.equal(await frame.locator('#grid .card').first().getAttribute('data-id'),rows.at(-1).id);
    await frame.locator('#mobileSort').selectOption('new');
    await frame.locator('#realmnav > .mobile-menu').click();
    await shot('navigation');
    const links=frame.locator('.mobile-pages a');
    assert.ok(await links.count()>=10);
    assert.equal(await page.locator('#hatch').isVisible(),false);
    await frame.locator('.mobile-pages .player-tools-link').tap();
    await page.locator('#sasa-tools[open] [data-close]').tap();
    await frame.locator('#foldersToggle').tap();
    await frame.locator('.folder-entry[data-creator]').first().tap();
    await frame.locator('.folder-entry[data-folder]').first().tap();
    const times=frame.locator('.folder-work .folder-entry-meta');
    assert.equal(await times.count(),3);
    assert.ok(await times.evaluateAll(spans=>spans.every(el=>el.offsetHeight>0 && el.clientWidth>=el.scrollWidth && /\d+:\d+/.test(el.textContent))));
    assert.ok(await page.evaluate(()=>au.paused));
    await shot('folders');
    await frame.locator('#foldersToggle').tap();
  }
  await page.evaluate(()=>{QUEUE=ALL.slice();playWork(QUEUE[0]);});
  await page.waitForFunction(()=>!au.paused&&au.readyState>=2);
  await page.locator('#mixexpand').waitFor();
  await shot('mini');
  if(!before&&width<500){
    for(const id of ['seek','volrange','pcr'])assert.ok((await page.locator('#'+id).boundingBox()).height>=30,id+' touch target');
  }
  if(!before){
    await page.locator('#mixFold').click();
    await shot('folded');
    assert.ok((await page.locator('#player').boundingBox()).height<80);
    await page.locator('#pp').click();await page.waitForFunction(()=>au.paused);
    await page.locator('#pp').click();await page.waitForFunction(()=>!au.paused);
    await page.locator('#mixFold').click();
    await page.locator('#mixQueue').click();
    await shot('queue');
    await page.locator('#tdclose').click();
  }
  await page.locator('#mixexpand').click();
  await page.waitForFunction(()=>getComputedStyle(document.getElementById('fullplayer')).opacity==='1');
  await shot('full');
  if(!before&&width<500){
    for(const id of ['fpseek','fpvolrange','fpcr2'])assert.ok((await page.locator('#'+id).boundingBox()).height>=32,id+' touch target');
    if(width===320){
      await page.setViewportSize({width:568,height:320});
      await shot('landscape');
      const play=await page.locator('#fppp').boundingBox();
      assert.ok(play.y>=0 && play.y+play.height<=320,'landscape audio transport fits without scrolling');
      await page.setViewportSize({width,height:568});
    }
  }
  await page.locator('#fpclose').click();
  await page.locator('#pcr').click();
  await frame.locator('#grid .card').nth(2).waitFor();
  await page.waitForFunction(()=>document.querySelector('#stage').contentWindow.location.search.includes('inc_creator')&&document.querySelector('#stage').contentDocument.querySelectorAll('#grid .card').length===3);
  await shot('creator');
  if(!before&&width<500){
    const first=await frame.locator('#grid .card .dur-badge').first().boundingBox();
    assert.ok(first.y>0 && first.y+first.height<(await page.locator('#player').boundingBox()).y,'first creator result is visible above player');
    if(width===320){
      assert.equal(await page.locator('#mixFold').getAttribute('aria-expanded'),'false');
      await page.locator('#mixFold').tap();
      await page.setViewportSize({width,height:844});
    }
  }
  if(!before){
   await page.evaluate(()=>{au.pause();au.currentTime=15;});
   await page.waitForFunction(()=>!au.seeking);
   const slider=page.locator('#seek');
   await slider.hover();
   assert.equal(await page.locator('#seek-preview').textContent(),'1:30');
   assert.equal(await page.evaluate(()=>au.currentTime),15);
   await shot('seek');
   await page.mouse.move(0,0);
   await frame.locator('#q').fill('?');
   await page.keyboard.press('?');
   assert.equal(await page.locator('#sasa-shortcuts').isVisible(),false);
   await frame.locator('#q').fill('');
   await frame.locator('#q').evaluate(el=>el.blur());
   await page.keyboard.press('?');
   await page.locator('#sasa-shortcuts').waitFor();
   await shot('shortcuts');
   await page.keyboard.press('Escape');
   await page.locator('#sasa-shortcuts').waitFor({state:'hidden'});
   fail=true;
   await page.evaluate(()=>playWork(ALL[1]));
   await page.locator('#player .playback-feedback button').waitFor();
   await shot('retry');
   fail=false;
   await page.locator('#player .playback-feedback button').click();
   await page.waitForFunction(()=>!au.paused&&au.readyState>=2&&document.querySelector('#player .playback-feedback').hidden);
   assert.equal(await page.locator('.playback-feedback a[href]').count(),0,'retry clears stale download links');
   assert.equal(await page.locator('#toast.show').count(),0,'retry clears the failure without a stale toast');
   await page.evaluate(()=>{au.pause();closeFull();});
   for(const route of ['home','discover','gallery','stats','wiki','settings','import','health','metrics','sandbox']){
    await page.evaluate(route=>window.SasaNavigate('/'+route),route);
    await page.waitForFunction(r=>{const w=document.querySelector('#stage').contentWindow;return w.location.pathname==='/'+r&&w.document.readyState==='complete';},route);
    await page.evaluate(()=>document.querySelector('#stage').contentDocument.fonts.ready);
    await shot(route);
    const overflow=await frame.locator('body').evaluate(el=>el.ownerDocument.documentElement.scrollWidth-innerWidth);
    assert.ok(overflow<=1,route+' overflow '+overflow+'px at '+width);
   }
   await page.evaluate(()=>window.SasaNavigate('/library?realm=sandbox'));
   await frame.locator('#grid .card').first().waitFor();
   await frame.locator('html').evaluate(()=>window.setTheme('light'));
   await shot('sandbox-light');
   assert.equal(await frame.locator('html').getAttribute('data-realm'),'sandbox');
   if(width===390){
    await page.route('**/player-queue.js',r=>r.fulfill({status:404,body:''}));
    await page.goto('http://fixture.test/app?p='+encodeURIComponent('/library?realm=core'));
    await page.waitForFunction(()=>window.SasaPlayer?.ready&&ALL.length>0);
    await page.evaluate(()=>{QUEUE=ALL.slice();playWork(QUEUE[0]);});
    await page.waitForFunction(()=>!au.paused&&au.readyState>=2);
    await page.locator('#mixQueue').click();
    assert.match(await page.locator('#toast').textContent(),/Up next/);
    assert.ok(await page.evaluate(()=>!tdOpen&&!au.paused));
   }
  }
  await page.evaluate(()=>playerMix.stopSession());
  console.log(width,errors);if(errors.length)process.exitCode=1;await page.close();
 }
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
