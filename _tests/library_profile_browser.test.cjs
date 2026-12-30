const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
let chromium;
try{({chromium}=require('playwright'));}catch{}
const creator='Example Voice 例の声';
const rows=['Rain at the window','Tea in the reading room','An evening walk through the autumn forest','Little bookshop','Coffee house whispers','Night train to Kyoto','A quiet afternoon'].map((title,i)=>({
  id:'work'+i+'.wav',base:title,title,creator:i<3?creator:i===3?creator+' Plus':'Aki & Friends',kind:'audio',
  date:'2026-10-'+(25-i),dur:[3661,1800,29,352,723,124,920][i],platform:'dlsite',tags:['whisper','rain','forest'],subs:['ja','en'],rating:i===1?null:4.7
}));
rows.push({...rows[0],id:'hidden.wav',hidden:true});
for(const width of [1280,390,320])test('Library creator header and compact metadata at '+width+'px',{skip:!chromium&&'requires Playwright'},async()=>{
  const browser=await chromium.launch({executablePath:process.env.SASA_BROWSER||'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'});
  try{
    const page=await browser.newPage({viewport:{width,height:900},hasTouch:width<500,reducedMotion:'reduce'});
    page.setDefaultTimeout(5000);
    const errors=[];
    page.on('pageerror',e=>errors.push(e.message));
    await page.route('**/*',route=>{
      const url=new URL(route.request().url());if(url.hostname!=='fixture.test')return route.abort();
      let f=url.pathname.slice(1);
      if(f==='library')f+='.html';
      if(/^(?:fonts\/)?[\w.-]+\.(js|css|html|ttf|woff2)$/.test(f)&&fs.existsSync(path.join(__dirname,'..',f)))return route.fulfill({path:path.join(__dirname,'..',f)});
      if(f==='wikinote')return route.fulfill({contentType:'text/plain',body:'## Profile\nA field recordist from Kyoto who collects the sounds of rain.'});
      if(f==='pfp'||f==='wikimg')return route.fulfill({status:404,body:''});
      return route.fulfill({json:({
        'library.json':rows,'library/revision':{revision:'1'},'wiki.json':[{creator,profile:true}],
        'progress.json':{'work3.wav':{sec:20,dur:352,pct:.057},'work1.wav':{sec:1800,dur:1800,pct:1,finished:true}},
        'reviews.json':{'work0.wav':{stars:5}}
      })[f]||{}});
    });
    await page.goto('http://fixture.test/library?realm=core&shell=0&inc_creator='+encodeURIComponent(creator));
    await page.locator('#grid .card').first().waitFor();
    await page.locator('.fhbio').waitFor();
    assert.match(await page.locator('.fhbio').textContent(),/field recordist/);
    assert.match(await page.locator('#filterHead .fhc').textContent(),/3 works · 1h 31m 30s/);
    const first=page.locator('#grid [data-id="work0.wav"]');
    await first.locator('.summary-user').waitFor();
    assert.equal(await first.locator('.summary-rating').textContent(),'★ 4.7');
    assert.equal(await first.locator('.summary-tags').textContent(),'whisper · rain');
    assert.equal(await page.locator('#continueShelf').isVisible(),false);
    assert.equal(await page.locator('#grid .card').count(),3);
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    await page.locator('#filterHead .fhportrait img').waitFor({state:'detached'});
    await page.locator('#grid .card').first().locator('.obi-av img').waitFor({state:'detached'});
    await page.evaluate(()=>document.fonts.ready);
    if(process.env.SASA_QA_OUTPUT)await page.screenshot({path:path.join(process.env.SASA_QA_OUTPUT,'creator-'+width+'.png')});
    const completed=page.locator('#grid [data-id="work1.wav"]');
    if(width>600)await completed.hover();
    assert.ok(await completed.evaluate(el=>{
      const done=el.querySelector('.done-badge').getBoundingClientRect(),time=el.querySelector('.dur-badge').getBoundingClientRect();
      return done.bottom<=time.top||done.left>=time.right;
    }),'finished mark leaves duration readable');
    await page.locator('#q').fill('reading room');
    await page.locator('.fhall').click();
    assert.equal(await page.locator('#grid .card').count(),3);
    await page.locator('#q').fill('not in library');
    await page.locator('#empty .empty-action').click();
    await page.locator('#continueShelf').waitFor();
    assert.equal(await page.locator('#grid .card').count(),7);
    assert.equal(await page.locator('#filterHead').isVisible(),false);
    assert.deepEqual(errors,[]);
  }finally{await browser.close();}
});
