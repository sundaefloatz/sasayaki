const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');

let hasBrowser=false;
try{require.resolve('playwright');hasBrowser=true;}catch{}
for(const width of [1280,390])test(`Discover runtime, player creator filters and queue edits during playback at ${width}px`,{skip:!hasBrowser&&'requires Playwright'},async()=>{
  const {chromium}=require('playwright');
  const browser=await chromium.launch({executablePath:process.env.SASA_BROWSER||'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'});
  const creator='Test & 星';
  const rows=[creator,creator,creator+' Plus'].map((name,i)=>({
    id:'Fixture/'+i+'.wav',base:'Audio '+i,title:'Audio '+i,creator:name,dur:33,kind:'audio',subs:['ja','en'],tags:[],date:'2026-12-01'
  }));
  delete rows[0].dur; // Discover must also work before a local file has been indexed.
  const wav=Buffer.alloc(44+8000*33,128);
  wav.write('RIFF');wav.writeUInt32LE(wav.length-8,4);wav.write('WAVEfmt ',8);
  wav.writeUInt32LE(16,16);wav.writeUInt16LE(1,20);wav.writeUInt16LE(1,22);
  wav.writeUInt32LE(8000,24);wav.writeUInt32LE(8000,28);wav.writeUInt16LE(1,32);
  wav.writeUInt16LE(8,34);wav.write('data',36);wav.writeUInt32LE(wav.length-44,40);
  try{
    const page=await browser.newPage({viewport:{width,height:900},hasTouch:width<500,reducedMotion:'reduce'});
    page.setDefaultTimeout(5000);
    const errors=[];
    page.on('pageerror',e=>errors.push(e.message));
    await page.route('**/*',route=>{
      const url=new URL(route.request().url());
      if(url.hostname!=='fixture.test')return route.abort();
      let f=url.pathname.slice(1);
      if(['app','library'].includes(f))f+='.html';
      if(/^[\w.-]+\.(js|css|html)$/.test(f)&&fs.existsSync(path.join(__dirname,'..',f)))return route.fulfill({path:path.join(__dirname,'..',f)});
      if(f==='audio')return route.fulfill({contentType:'audio/wav',body:wav});
      return route.fulfill({json:f==='library.json'?rows:f==='library/revision'?{revision:'1'}:{}});
    });
    await page.goto('http://fixture.test/app?p='+encodeURIComponent('/library?realm=core'));
    const frame=page.frameLocator('#stage');
    const card=frame.locator('#discoverRow [data-id="Fixture/0.wav"]');
    await card.scrollIntoViewIfNeeded();
    const badge=card.locator('.art > .dur-badge');
    assert.equal(await badge.textContent(),'0:33');
    assert.ok(await page.evaluate(()=>document.getElementById('au').paused));
    assert.ok(await badge.evaluate(e=>e.checkVisibility({opacityProperty:true,visibilityProperty:true})));
    if(width>=500)await card.hover();
    await card.locator('.play').click();
    await page.waitForFunction(()=>!document.getElementById('au').paused);
    await page.evaluate(()=>window.fixtureMedia=document.getElementById('au'));
    // All compact actions stay on a single line, including a running sleep timer.
    await page.locator('#mixSleep').click();
    await page.locator('#mixSleepMenu [data-min="30"]').click();
    assert.equal(await page.locator('#mixSleep').textContent(),'30m');
    assert.ok(await page.locator('.mix-mini-footer').evaluate(footer=>{
      const controls=[...footer.querySelectorAll(':scope > button,#volrange')].map(el=>el.getBoundingClientRect());
      return controls.every(r=>r.width>0&&Math.abs((r.top+r.bottom)/2-(controls[0].top+controls[0].bottom)/2)<1)&&
        controls[0].right<=controls[1].left&&footer.scrollWidth<=footer.clientWidth;
    }));
    await page.locator('#mixbalance').click();
    await page.locator('#mixPanA').waitFor();
    assert.equal(await page.locator('#fpsleeplbl').textContent(),'30m');
    await page.locator('#fpsleep').click();
    await page.locator('#fpsleepmenu [data-min="0"]').click();
    assert.equal(await page.locator('#mixSleep').textContent(),'');
    await page.locator('#fpclose').click();
    for(const id of ['pcr','fpcr2']){
      if(id==='fpcr2')await page.locator('#mixexpand').click();
      await page.locator('#'+id).click();
      await frame.locator('#grid .card').first().waitFor();
      await page.waitForFunction(()=>document.querySelector('#stage').contentWindow.location.search.includes('inc_creator'));
      await frame.locator('#grid .card').nth(1).waitFor();
      assert.deepEqual((await frame.locator('#grid .card').evaluateAll(cards=>cards.map(c=>c.dataset.id))).sort(),rows.slice(0,2).map(w=>w.id));
      assert.ok(await page.evaluate(()=>fixtureMedia===document.getElementById('au')&&!fixtureMedia.paused&&!document.querySelector('#fullplayer').classList.contains('up')));
      await page.evaluate(()=>window.SasaNavigate('/library?realm=core'));
      await frame.locator('#grid .card').nth(2).waitFor();
    }
    // Edits affect the next transport action but never reassign the running source.
    await page.locator('#mixQueue').click();
    const item=n=>page.locator('#tdbody [data-position="'+n+'"]');
    const action=async(n,type)=>{
      await item(n).locator('[data-action=options]').click();
      await item(n).locator('[data-action='+type+']').click();
    };
    const original=await page.locator('#tdbody .tdrow').evaluateAll(rs=>rs.map(r=>r.dataset.id));
    assert.equal(original.length,3);
    assert.equal(original[0],rows[0].id);
    await action(2,'next');
    assert.equal(await item(1).getAttribute('data-id'),original[2]);
    if(width>=500)await item(1).dragTo(item(2));
    else await action(1,'down');
    assert.equal(await item(1).getAttribute('data-id'),original[1]);
    await action(1,'remove');
    assert.equal(await item(1).getAttribute('data-id'),original[2]);
    assert.equal(await page.locator('#tdbody .tdrow').count(),2);
    assert.ok(await page.evaluate(()=>fixtureMedia===document.getElementById('au')&&!fixtureMedia.paused));
    await page.locator('#tdclose').click();
    await page.locator('#next').click();
    await page.waitForFunction(id=>new URL(document.getElementById('au').src).searchParams.get('id')===id,original[2]);
    assert.deepEqual(errors,[]);
  }finally{await browser.close();}
});
