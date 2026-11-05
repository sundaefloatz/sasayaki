/* Classic-tool escape hatch stays discoverable and reaches a real standalone page.
 * All progress writes are intercepted; no audio is played. */
const assert=require('node:assert/strict');
const {chromium}=require('playwright');
(async()=>{
  const base=process.env.SASA_TEST_URL||'http://localhost:8789';
  const browser=await chromium.launch({headless:true,executablePath:process.env.SASA_BROWSER||'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'});
  try{
    const context=await browser.newContext(),page=await context.newPage(),errors=[],writes=[],media=[];
    const fixture={id:'fixture-tool.mp3',title:'Tool fixture',base:'Tool fixture',creator:'Fixture',dur:180,kind:'audio',tags:[]};
    page.on('pageerror',e=>errors.push(e.message));
    await context.route('**/*',route=>{
      const u=new URL(route.request().url());if(u.origin!==new URL(base).origin)return route.abort();
      if(u.pathname==='/library.json')return route.fulfill({json:[fixture]});
      if(u.pathname==='/progress.json')return route.fulfill({json:{[fixture.id]:{sec:20,dur:180,finished:false,hidden:false}}});
      if(u.pathname==='/progress/save'){writes.push(JSON.parse(route.request().postData()));return route.fulfill({json:{ok:true}});}
      if(['/audio','/listen'].includes(u.pathname))media.push(u.pathname);
      return route.continue();
    });
    await page.goto(base+'/library?realm=sandbox');await page.waitForFunction(()=>window.SasaPlayer?.ready);
    let frame=page.frames().find(f=>f.parentFrame());await frame.waitForSelector('#continueRow .shelf-dismiss');
    await frame.locator('#continueRow .shelf-dismiss').click();
    await frame.waitForFunction(()=>document.querySelectorAll('#continueRow .shelf-dismiss').length===0);
    assert.deepEqual(writes,[{id:fixture.id,sec:20,dur:180,finished:false,hidden:true}]);
    await page.locator('#hatch').click();await page.waitForSelector('#sasa-tools[open]');
    await page.locator('#sasa-tools summary').click();
    assert.match(await page.locator('#sasa-tools').innerText(),/Switching to the classic library stops this mix/);
    await page.locator('#sasa-tools summary').click();
    assert.equal(await page.locator('#sasa-classic-link').getAttribute('href'),'/library?realm=sandbox&shell=0');
    await page.keyboard.press('Escape');assert.equal(await page.locator('#sasa-tools').evaluate(e=>e.open),false);
    await page.setViewportSize({width:375,height:812});
    await page.evaluate(()=>{curId='fixture-tool.mp3';openFull();});
    const controlCenters=await page.locator('#deckA .fpctrl .fpb').evaluateAll(buttons=>buttons.map(button=>{const r=button.getBoundingClientRect();return r.y+r.height/2;}));
    assert.ok(Math.max(...controlCenters)-Math.min(...controlCenters)<1,'all seven phone transport controls share one row');
    await page.locator('#mixToolsFull').click();await page.keyboard.press('Escape');
    assert.equal(await page.evaluate(()=>fpOpen),true,'Escape closes tools before the player');
    assert.equal(await page.evaluate(()=>document.activeElement.id),'mixToolsFull','focus returns to invoking control');
    await page.keyboard.press('Escape');await page.evaluate(()=>pl.classList.add('up'));
    await page.locator('#mixToolsMini').focus();await page.keyboard.press('Space');await page.waitForSelector('#sasa-tools[open]');
    await page.locator('#sasa-tools [data-close]').click();
    await page.evaluate(()=>SasaNavigate('/settings?realm=sandbox'));
    frame=page.frames().find(f=>f.parentFrame());await frame.waitForSelector('#morePlayerTools');
    await frame.locator('#morePlayerTools').click();await page.waitForSelector('#sasa-tools[open]');
    await page.locator('#sasa-tools summary').click();await page.locator('#sasa-classic-link').click();await page.waitForURL('**/library?realm=sandbox&shell=0');
    await page.waitForFunction(()=>window.SASA_EMBEDDED===false&&document.querySelector('#grid .card'));
    assert.equal(new URL(page.url()).pathname,'/library','standalone recovery must not redirect back to shell');
    assert.deepEqual(media,[]);assert.deepEqual(errors,[]);
    console.log(JSON.stringify({passed:true,standalone:page.url(),manualDismissWrites:writes.length,mediaRequests:media,browserErrors:errors}));
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exit(1);});
