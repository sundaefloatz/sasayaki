// Unsupported bytes exercise HTMLMediaElement's real error listener, including
// the classic player. Downloads are checked by URL only; no files are saved.
const {test}=require('node:test');
const assert=require('node:assert/strict');
const path=require('node:path'),fs=require('node:fs');
let chromium;
try{({chromium}=require('playwright'));}catch{}
const root=path.resolve(__dirname,'..');
const cases=[
  ['avi',true,false],['avi',false,false],['avi',true,true],['wav',true,false],['wav',false,false]
];
for(const classic of [false,true])test((classic?'Classic':'Shell')+' playback errors respect original-file permissions',{skip:!chromium&&'requires Playwright'},async()=>{
  const browser=await chromium.launch({executablePath:process.env.SASA_BROWSER||'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'});
  try{
    const page=await browser.newPage({viewport:{width:1366,height:900},reducedMotion:'reduce'});
    page.setDefaultTimeout(6500);
    const rows=cases.map(([ext],i)=>({id:'Fixture/音 & #'+i+'.'+ext,title:'Test '+i,base:'Test '+i,creator:'Fixture',dur:60,kind:ext==='avi'?'video':'audio',tags:[]}));
    const errors=[];page.on('pageerror',e=>errors.push(e.message));
    await page.route('**/*',r=>{
      const url=new URL(r.request().url());
      if(url.hostname!=='fixture.test')return r.abort();
      let f=url.pathname.slice(1);
      if(f==='app'||f==='library')f+='.html';
      if(/^[\w.-]+\.(js|css|html)$/.test(f)&&fs.existsSync(path.join(root,f)))return r.fulfill({path:path.join(root,f)});
      if(f==='audio')return r.fulfill({contentType:'application/octet-stream',body:'unsupported fixture bytes'});
      return r.fulfill({json:f==='library.json'?rows:f==='library/revision'?{revision:'test'}:{}});
    });
    await page.goto('http://fixture.test/'+(classic?'library?shell=0&realm=core':'app?p=%2Flibrary%3Frealm%3Dcore'));
    await page.waitForFunction(()=>window.SasaTools&&ALL.length===5);
    for(const [i,[ext,canDownload,remoteOnly]] of cases.entries()){
      await page.evaluate(({id,canDownload,remoteOnly})=>{
        const w=ALL.find(row=>row.id===id);
        // The capability can change between requesting a source and receiving its error.
        playWork(w);Object.assign(w,{canDownload,remoteOnly});
      },{id:rows[i].id,canDownload,remoteOnly});
      await page.waitForFunction(id=>au.error?.code===4&&new URL(au.src).searchParams.get('id')===id,rows[i].id);
      const retry=page.locator('#player .playback-feedback button');
      await retry.waitFor();
      const links=page.locator('.playback-feedback a[href]');
      assert.equal(await links.count(),canDownload&&!remoteOnly?2:0);
      if(canDownload&&!remoteOnly)assert.equal(await links.first().getAttribute('href'),'/download?id='+encodeURIComponent(rows[i].id));
      if(ext==='avi')assert.match(await page.locator('#player .playback-feedback [role=status]').textContent(),/AVI/);
    }
    assert.deepEqual(errors,[]);
  }finally{await browser.close();}
});
