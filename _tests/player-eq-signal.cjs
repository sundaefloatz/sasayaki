/* Actual browser DSP, synthetic samples only. Verifies EQ audibility and isolation from B. */
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');const {chromium}=require('playwright');
(async()=>{
 const browser=await chromium.launch({headless:true,executablePath:process.env.SASA_BROWSER||'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'});
 try{const page=await browser.newPage();await page.addScriptTag({content:fs.readFileSync(path.join(__dirname,'../player-engine.js'),'utf8')});
  const results=await page.evaluate(async()=>{
   class Media{constructor(hz){this.hz=hz;this.paused=true;this.listeners={};this.attrs={};this.duration=1;this.currentTime=0;this.volume=1;}addEventListener(t,f){(this.listeners[t]??=[]).push(f);}emit(t){for(const f of this.listeners[t]||[])f();}getAttribute(k){return this.attrs[k]||null;}removeAttribute(k){delete this.attrs[k];}set src(v){this.attrs.src=v;}play(){this.paused=false;this.emit('play');return Promise.resolve();}pause(){this.paused=true;this.emit('pause');}load(){}}
   async function run({hz=30,eq='Standard',b=false,master=1,reset=false}){
    let context,captures=0;
    class Adapter{constructor(){context=new OfflineAudioContext(2,48000,48000);context.resume=()=>Promise.resolve();context.createMediaElementSource=media=>{captures++;const source=context.createBufferSource(),buffer=context.createBuffer(2,48000,48000);for(let channel=0;channel<2;channel++){const a=buffer.getChannelData(channel);for(let i=0;i<a.length;i++)a[i]=.05*Math.sin(2*Math.PI*media.hz*i/48000);}source.buffer=buffer;source.start();return source;};return context;}}
    const main=new Media(hz),layer=new Media(hz);main.src='a';const engine=SasaDeckEngine.create({main,createAudio:()=>layer,AudioContext:Adapter});
    if(b){engine.setLayer({id:'b'});engine.setGain('B',1);engine.setGain('A',0);}
    engine.setPan('A',.01);engine.setPan('A',0);engine.setEQ(eq);if(reset)engine.setEQ('Standard');engine.setMaster(master,false,1);
    const buffer=await context.startRendering(),data=buffer.getChannelData(0);let squares=0;for(let i=24000;i<data.length;i++)squares+=data[i]*data[i];return {rms:Math.sqrt(squares/(data.length-24000)),captures};
   }
   return {standard:await run({}),bass:await run({eq:'Bass boost'}),trebleBase:await run({hz:12000}),treble:await run({hz:12000,eq:'Treble boost'}),bBase:await run({b:true}),bEQ:await run({b:true,eq:'Bass boost'}),reset:await run({eq:'Bass boost',reset:true}),master:await run({eq:'Bass boost',master:.4})};
  });
  const ratio=results.bass.rms/results.standard.rms;assert.ok(ratio>1.95&&ratio<2.01,'30Hz bass gain should approach +6dB');
  const treble=results.treble.rms/results.trebleBase.rms;assert.ok(treble>1.65&&treble<1.79,'12kHz treble gain is audible');
  assert.ok(Math.abs(results.bEQ.rms-results.bBase.rms)<1e-6,'A EQ must never affect B');
  assert.ok(Math.abs(results.reset.rms-results.standard.rms)<1e-6,'Standard restores neutral signal');
  assert.ok(Math.abs(results.master.rms/results.bass.rms-.4)<1e-6,'master applies exactly once');assert.equal(results.bEQ.captures,2);
  console.log(JSON.stringify({passed:true,cases:6,bassRatio:ratio,trebleRatio:treble,results}));
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exit(1);});
