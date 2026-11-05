/* Browser DSP checks, no server or listening data. OfflineAudioContext cannot capture an HTML
 * media element, so the injected capture adapter supplies known stereo buffers instead. The
 * real engine creates every gain/pan connection; browser_regression.cjs covers live elements. */
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const {chromium}=require('playwright');
(async()=>{
  const browser=await chromium.launch({headless:true,executablePath:process.env.SASA_BROWSER||'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'});
  try{
    const page=await browser.newPage();
    await page.addScriptTag({content:fs.readFileSync(path.join(__dirname,'../player-engine.js'),'utf8')});
    const results=await page.evaluate(async()=>{
      class Media{
        constructor(signal){this.signal=signal;this.paused=true;this.listeners={};this.attrs={};this.duration=1;this.currentTime=0;this.volume=1;}
        addEventListener(t,f){(this.listeners[t]??=[]).push(f);}
        emit(t){for(const f of this.listeners[t]||[])f();}
        getAttribute(k){return this.attrs[k]||null;}removeAttribute(k){delete this.attrs[k];}set src(v){this.attrs.src=v;}get src(){return this.attrs.src||'';}
        play(){this.paused=false;this.emit('play');return Promise.resolve();}pause(){this.paused=true;this.emit('pause');}load(){}
      }
      async function run({a=[1,1],b=null,gainA=1,gainB=1,master=1,fade=1,panA=0,panB=0,muteA=false,muteB=false,muteMaster=false}){
        let context,captures=0;
        class Adapter{
          constructor(){
            context=new OfflineAudioContext(2,24000,48000);
            context.resume=()=>Promise.resolve();
            context.createMediaElementSource=media=>{
              captures++;const node=context.createBufferSource(),buf=context.createBuffer(2,24000,48000);
              for(let channel=0;channel<2;channel++)buf.getChannelData(channel).fill(media.signal[channel]);
              node.buffer=buf;node.start(0);return node;
            };
            return context;
          }
        }
        const main=new Media(a),layer=new Media(b||[0,0]);main.src='fixture-a';
        const engine=SasaDeckEngine.create({main,createAudio:()=>layer,AudioContext:Adapter});
        engine.setGain('A',gainA);engine.setMaster(master,muteMaster,fade);
        // Capture A via its ordinary balance action; reset to desired position before rendering.
        engine.setPan('A',.01);engine.setPan('A',panA);
        if(b){engine.setLayer({id:'fixture-b'});engine.setGain('B',gainB);engine.setPan('B',panB);}
        engine.setMute('A',muteA);engine.setMute('B',muteB);
        const rendered=await context.startRendering();
        const avg=channel=>{const data=rendered.getChannelData(channel);let sum=0;for(let i=20000;i<data.length;i++)sum+=data[i];return sum/(data.length-20000);};
        return {left:avg(0),right:avg(1),captures};
      }
      return {
        centre:await run({a:[.25,.125]}),
        hardLeft:await run({a:[.25,.125],panA:-1}),
        hardRight:await run({a:[.25,.125],panA:1}),
        independent:await run({a:[1,1],b:[1,1],gainA:.5,gainB:.25,master:.4}),
        bMuted:await run({a:[1,1],b:[1,1],gainA:.5,gainB:.25,master:.4,muteB:true}),
        aMuted:await run({a:[1,1],b:[1,1],gainA:.5,gainB:.25,master:.4,muteA:true}),
        fade:await run({a:[1,1],b:[1,1],gainA:.5,gainB:.25,master:.4,fade:.25}),
        masterMuted:await run({a:[1,1],b:[1,1],master:.4,muteMaster:true}),
        split:await run({a:[.25,.25],b:[.125,.125],panA:-1,panB:1})
      };
    });
    const near=(actual,expected,label)=>assert.ok(Math.abs(actual-expected)<1e-5,`${label}: ${actual}, expected ${expected}`);
    for(const [name,left,right] of [['centre',.25,.125],['hardLeft',.375,0],['hardRight',0,.375],
      ['independent',.3,.3],['bMuted',.2,.2],['aMuted',.1,.1],['fade',.075,.075],['masterMuted',0,0],['split',.5,.25]]){
      near(results[name].left,left,name+' left');near(results[name].right,right,name+' right');
    }
    assert.equal(results.independent.captures,2);
    console.log(JSON.stringify({passed:true,cases:9,tolerance:1e-5,results}));
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exit(1);});
