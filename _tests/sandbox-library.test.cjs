/* Browser-only metadata fixture. Routes are supplied in memory; no imports or media requests. */
const assert=require('node:assert/strict');
const {chromium}=require('playwright');
(async()=>{
  const base=process.env.SASA_TEST_URL||'http://localhost:8788',playlist='fixturePlaylist';
  const works=['first','second'].map((name,index)=>({id:'remote:youtube:'+name,title:name+' source title',base:name,
    creator:'Fixture channel',platform:'youtube',dur:180,date:'2026-09-21',kind:'audio',sandbox:true,
    remoteOnly:true,canPlay:false,canDownload:false,sourceUrl:'https://www.youtube.com/watch?v='+name,
    availability:index?'private':'public',playlistIds:[playlist],tags:[]}));
  const browser=await chromium.launch({headless:true,executablePath:process.env.SASA_BROWSER||'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'});
  try{
    const context=await browser.newContext(),page=await context.newPage(),errors=[],media=[];
    page.on('pageerror',error=>errors.push(error.message));
    page.on('request',request=>{if(['/audio','/download','/listen'].includes(new URL(request.url()).pathname))media.push(request.url());});
    await context.route('**/*',async route=>{
      const url=new URL(route.request().url());if(url.origin!==new URL(base).origin)return route.abort();
      if(url.pathname==='/library.json'&&url.searchParams.get('realm')==='sandbox')return route.fulfill({json:works});
      if(url.pathname==='/sandbox/playlists.json')return route.fulfill({json:{playlists:[{id:playlist,title:'Saved source mix',status:'complete',workIds:[works[1].id,works[0].id,works[1].id]}]}});
      return route.continue();
    });
    await page.goto(base+'/library?realm=sandbox&sourcePlaylist='+playlist);
    await page.waitForFunction(()=>window.SasaPlayer?.ready);
    const frame=page.frames().find(frame=>frame.parentFrame());
    await frame.waitForSelector('#grid .card');
    await frame.waitForFunction(()=>document.querySelectorAll('#grid .card').length===3);
    const ids=await frame.locator('#grid .card').evaluateAll(cards=>cards.map(card=>card.dataset.id));
    assert.deepEqual(ids,[works[1].id,works[0].id,works[1].id],'saved order including repeated occurrences');
    assert.equal(await frame.locator('#sourcePlaylist').inputValue(),playlist);
    assert.equal(new URL(new URL(page.url()).searchParams.get('p'),base).searchParams.get('sourcePlaylist'),playlist);
    assert.equal(await frame.locator('#grid [data-layer-id]').count(),0,'remote bookmarks cannot layer');
    await frame.locator('#grid .card').first().hover(); // UI-4 tucks .cdots (pointer-events:none) until the card is hovered; a cold click lands on the art canvas
    await frame.locator('#grid .cdots').first().click();
    assert.equal(await frame.locator('.cardmenu [data-act="source"]').count(),1);
    assert.equal(await frame.locator('.cardmenu [data-act="next"]').count(),0);
    assert.equal(await frame.locator('.cardmenu [data-act="layer"]').count(),0);
    assert.deepEqual(media,[],'source-only browsing never requests local media or writes listening beats');
    assert.deepEqual(errors,[]);console.log(JSON.stringify({passed:true,order:ids,mediaRequests:media,browserErrors:errors}));
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exit(1);});
