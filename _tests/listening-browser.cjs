/* Two actual fixture players compete for the listening lease, including standalone fallback.
 * All accounting writes are intercepted: this never changes even the disposable ledger. */
const assert=require('node:assert/strict');
const {chromium}=require('playwright');
(async()=>{
  const base=process.env.SASA_TEST_URL||'http://localhost:8788';
  const browser=await chromium.launch({headless:true,executablePath:process.env.SASA_BROWSER||'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'});
  try{
    const results=[];
    for(const fallback of [false,true]){
      const context=await browser.newContext(),beats=[],errors=[];
      if(fallback)await context.addInitScript(()=>Object.defineProperty(Navigator.prototype,'locks',{configurable:true,get:()=>undefined}));
      await context.route('**/*',async route=>{
        const url=new URL(route.request().url());if(url.origin!==new URL(base).origin)return route.abort();
        if(['/progress.json','/reviews.json'].includes(url.pathname))return route.fulfill({json:{}});
        if(url.pathname==='/listen'){const page=route.request().frame().page();beats.push({who:page===first?'shell':'standalone',body:JSON.parse(route.request().postData())});return route.fulfill({json:{ok:true}});}
        if(['/progress/save','/reviews/save'].includes(url.pathname))return route.fulfill({json:{ok:true}});
        return route.continue();
      });
      const first=await context.newPage();first.on('pageerror',e=>errors.push(e.message));
      await first.goto(base+'/app?p='+encodeURIComponent('/library?realm=core'));
      await first.waitForFunction(()=>window.SasaPlayer?.ready&&ALL.length===2);
      const frame=first.frames().find(frame=>frame.parentFrame());await frame.waitForSelector('#grid .card .art');
      const ids=await frame.evaluate(()=>ALL.map(w=>w.id));
      await frame.locator('#grid .card .art').first().click();
      await first.waitForFunction(()=>!au.paused&&ledgerLease.owns());
      assert.equal(await first.evaluate(()=>ledgerLease.status().backend),fallback?'storage':'locks');
      {const card=frame.locator('#grid .card').nth(1);await card.evaluate(e=>e.scrollIntoView({block:'center'}));await card.hover();await card.evaluate(e=>Promise.allSettled(e.getAnimations({subtree:true}).filter(a=>a.effect.getComputedTiming().iterations!==Infinity).map(a=>a.finished)));} // the cover buttons only take clicks while the card is hovered (UI-4)
      await frame.locator('#grid [data-layer-id]').nth(1).click();
      await first.waitForFunction(()=>SasaPlayer.getState().B.id&&!SasaPlayer.getState().B.paused);
      const second=await context.newPage();second.on('pageerror',e=>errors.push(e.message));
      await second.goto(base+'/library?shell=0&realm=core');await second.waitForSelector('#grid .card .art');
      await second.locator('#grid .card .art').first().click();
      await second.waitForFunction(()=>!au.paused&&au.currentTime>1);
      assert.equal(await second.evaluate(()=>ledgerLease.owns()),false,'second player waits for the current writer');
      await first.evaluate(()=>flushLedger());await second.evaluate(()=>flushLedger());
      await first.waitForFunction(()=>_heardLastT>0);
      assert.ok(beats.some(beat=>beat.who==='shell'&&beat.body.delta>0));
      assert.equal(beats.filter(beat=>beat.who==='standalone').length,0,'loser cannot flush a residue');
      await first.evaluate(()=>au.pause());
      await second.waitForFunction(()=>ledgerLease.owns());
      // A large real seek must not turn into credited listening time after handover.
      await second.evaluate(()=>{au.currentTime=120;});
      await second.waitForFunction(()=>!au.seeking&&au.currentTime>121);
      await second.waitForFunction(()=>_ledgerAccum>.4);
      const handoverBeat=second.waitForResponse(response=>new URL(response.url()).pathname==='/listen');
      await second.evaluate(()=>flushLedger());
      await handoverBeat;
      assert.ok(beats.some(beat=>beat.who==='standalone'&&beat.body.delta>0));
      assert.ok(beats.filter(beat=>beat.who==='standalone').every(beat=>beat.body.delta<3),'seek distance is never listening credit');
      await second.evaluate(()=>au.pause());
      await first.evaluate(()=>playerMix.play('A'));
      await first.waitForFunction(()=>ledgerLease.owns());
      await first.evaluate(()=>{au.pause();playerMix.removeLayer();});
      assert.ok(beats.every(beat=>beat.body.id===ids[0]),'layer B never writes the ledger');
      assert.deepEqual(errors,[]);
      results.push({backend:fallback?'storage':'locks',beats:beats.length,passed:true});
      await context.close();
    }
    console.log(JSON.stringify({passed:true,results}));
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exit(1);});
