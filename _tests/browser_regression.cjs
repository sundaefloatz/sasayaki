/* Run against disposable make_ui_fixture.py data only. No personal media or listening data. */
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const {chromium}=require('playwright');
(async()=>{
  const base=process.env.SASA_TEST_URL||'http://localhost:8788';
  const output=process.env.SASA_QA_OUTPUT||path.join(__dirname,'browser-output');fs.mkdirSync(output,{recursive:true});
  const browser=await chromium.launch({headless:true,executablePath:process.env.SASA_BROWSER||'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'});
  const context=await browser.newContext({viewport:{width:1366,height:900},acceptDownloads:true});
  const page=await context.newPage(),errors=[],beats=[];
  page.on('pageerror',e=>errors.push(e.message));
  page.on('request',r=>{if(new URL(r.url()).pathname==='/listen')beats.push(JSON.parse(r.postData()));});
  await context.route('**/*',route=>new URL(route.request().url()).origin===new URL(base).origin?route.continue():route.abort());
  const wikiCreators=['Fixture One','Fixture Two'].map(creator=>({creator,notes:1,profile:false,overview:false,works:[{base:'Quiet note',file:'Quiet note.md',kb:1}]}));
  await context.route('**/wiki.json*',route=>route.fulfill({json:wikiCreators}));
  await context.route('**/wikitr?*',route=>route.fulfill({contentType:'text/plain',body:'# Fixture research note\nA navigation test.'}));
  try{
    await page.goto(base+'/library?realm=core');
    await page.waitForSelector('#stage');await page.waitForFunction(()=>window.SasaPlayer?.ready);
    let frame=page.frames().find(f=>f.url().includes('/library'));
    await frame.waitForSelector('#grid .card');
    const ids=await frame.evaluate(()=>ALL.map(w=>w.id));
    assert.equal(ids.length,2,'fixture must have exactly two works');
    await frame.locator('#grid .card').first().click();
    await page.waitForFunction(()=>!document.getElementById('au').paused);
    await page.evaluate(()=>window.fixtureMedia=document.getElementById('au'));
    const before=await page.evaluate(()=>({src:fixtureMedia.src,time:fixtureMedia.currentTime}));
    {const card=frame.locator('#grid .card').nth(1);await card.evaluate(e=>e.scrollIntoView({block:'center'}));await card.hover();await card.evaluate(e=>Promise.allSettled(e.getAnimations({subtree:true}).filter(a=>a.effect.getComputedTiming().iterations!==Infinity).map(a=>a.finished)));} // the cover buttons only take clicks while the card is hovered (UI-4)
    await frame.locator('#grid [data-layer-id]').nth(1).click();
    await page.waitForFunction(()=>{const s=SasaPlayer.getState();return s.B.id&&!s.B.paused;});
    await page.locator('#mixexpand').click();
    await page.waitForFunction(()=>getComputedStyle(document.getElementById('fullplayer')).opacity==='1');
    await page.screenshot({path:path.join(output,'two-decks-desktop.png')});
    await page.locator('[data-pan-deck="B"][data-pan-value="-100"]').click();
    assert.equal(await page.evaluate(()=>SasaPlayer.getState().B.pan),-1);
    assert.equal(await page.evaluate(()=>SasaPlayer.getState().A.pan),0);
    await page.locator('#mixLayerPlay').click();
    assert.equal(await page.evaluate(()=>SasaPlayer.getState().B.paused),true);
    assert.equal(await page.evaluate(()=>SasaPlayer.getState().A.paused),false);
    await page.locator('#mixLayerPlay').click();
    // Navigation from real in-frame links; A's DOM identity/src and B survive.
    await page.keyboard.press('Escape');
    for(const route of ['/wiki','/settings','/stats','/import','/library']){
      frame=page.frames().find(f=>f.parentFrame());
      if(route==='/stats')await frame.locator('#realmnav details').evaluate(d=>{d.open=true;}); // Stats moved into the TECHNICAL group (UI-5)
      await frame.locator('#realmnav a').filter({hasText:route==='/wiki'?'WIKI':route.slice(1).toUpperCase()}).click();
      await page.waitForFunction(route=>new URL(document.getElementById('stage').contentWindow.location).pathname===route,route);
      assert.equal(await page.evaluate(()=>fixtureMedia===document.getElementById('au')),true);
      assert.equal(await page.evaluate(()=>fixtureMedia.src),before.src);
      assert.equal(await page.evaluate(()=>SasaPlayer.getState().B.paused),false);
    }
    assert.ok(await page.evaluate(t=>fixtureMedia.currentTime>t,before.time),'A time advances');
    await page.goBack();await page.waitForFunction(()=>document.getElementById('stage').contentWindow.location.pathname==='/import');
    await page.goForward();await page.waitForFunction(()=>document.getElementById('stage').contentWindow.location.pathname==='/library');
    // Same-document anchors still complete the handshake; a stale hello cannot rewind history.
    await page.evaluate(()=>SasaNavigate('/wiki?realm=core#creator-one'));
    await page.waitForFunction(()=>SasaNavController.framePath()==='/wiki?realm=core#creator-one');
    await page.evaluate(()=>SasaNavigate('/wiki?realm=core#creator-two'));
    await page.waitForFunction(()=>SasaNavController.framePath()==='/wiki?realm=core#creator-two');
    await page.evaluate(()=>{SasaNavigate('/stats?realm=core');SasaNavigate('/wiki?realm=core#creator-two');});
    await page.waitForFunction(()=>SasaNavController.framePath()==='/wiki?realm=core#creator-two');
    await page.evaluate(()=>SasaNavigate('/wiki?realm=core#Fixture%20One'));
    await page.waitForFunction(()=>SasaNavController.framePath()==='/wiki?realm=core#Fixture%20One');
    frame=page.frames().find(f=>f.parentFrame());
    await frame.locator('#creator .ctitle').filter({hasText:'Fixture One'}).waitFor();
    await frame.locator('#creator .wt').click();
    await frame.locator('#note .prose h1').filter({hasText:'Fixture research note'}).waitFor();
    await page.goBack();
    await frame.locator('#creator .ctitle').filter({hasText:'Fixture One'}).waitFor();
    await page.evaluate(()=>SasaNavigate('/wiki?realm=core#Fixture%20Two'));
    await frame.locator('#creator .ctitle').filter({hasText:'Fixture Two'}).waitFor();
    await page.goBack();
    await frame.locator('#creator .ctitle').filter({hasText:'Fixture One'}).waitFor();
    await page.evaluate(()=>SasaNavigate('/library?realm=core'));
    await page.waitForFunction(()=>SasaNavController.framePath()==='/library?realm=core');
    frame=page.frames().find(f=>f.parentFrame());await frame.waitForSelector('#grid .card');
    await frame.locator('#q').fill('Quiet');
    await page.waitForFunction(()=>new URLSearchParams(location.search).get('p').includes('q=Quiet'));
    await page.goBack();await page.waitForFunction(()=>SasaNavController.framePath()==='/library?realm=core');
    frame=page.frames().find(f=>f.parentFrame());await frame.waitForSelector('#grid .card');
    assert.equal(await frame.locator('#q').inputValue(),'');
    await page.locator('#mixexpand').click();
    const downloadPromise=page.waitForEvent('download');await page.locator('#mixDownload').click();
    const download=await downloadPromise;assert.ok(download.suggestedFilename().endsWith('.wav'));
    assert.equal(await page.evaluate(()=>SasaPlayer.getState().A.paused),false);
    await page.locator('#mixBoth').click();
    await page.waitForFunction(()=>SasaPlayer.getState().A.paused&&SasaPlayer.getState().B.paused);
    await page.locator('#mixBoth').click();
    await page.waitForFunction(()=>!SasaPlayer.getState().A.paused&&!SasaPlayer.getState().B.paused);
    await page.locator('#mixRemove').click();
    assert.equal(await page.evaluate(()=>SasaPlayer.getState().B.id),null);
    assert.equal(await page.evaluate(()=>SasaPlayer.getState().A.paused),false);
    await page.setViewportSize({width:375,height:812});
    await page.mouse.move(1,1);
    await page.screenshot({path:path.join(output,'player-phone.png')});
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'phone has no horizontal page overflow');
    assert.equal(await page.locator('#mixBoth').isVisible(),false,'single track has one play control');
    await page.locator('#fppp').click();
    assert.equal(errors.length,0,'browser exceptions: '+errors.join('; '));
    assert.ok(beats.every(b=>b.id!==ids[1]),'B must not write listening beats');
    console.log(JSON.stringify({passed:true,browserErrors:errors,beatCount:beats.length,screenshots:output}));
  }catch(e){
    console.error(await page.frames().find(f=>f.parentFrame())?.evaluate(()=>({state:document.readyState,wiki:typeof WIKI==='undefined'?null:WIKI,view:typeof LASTVIEW==='undefined'?null:LASTVIEW,body:document.body.innerText.slice(0,1600)})).catch(()=>null));
    await page.screenshot({path:path.join(output,'failure.png')}).catch(()=>{});
    console.error(JSON.stringify({url:page.url(),frames:page.frames().map(f=>f.url()),errors}));throw e;
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exit(1);});
