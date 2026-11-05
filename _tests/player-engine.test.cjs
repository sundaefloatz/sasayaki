const test=require('node:test');
const assert=require('node:assert/strict');
const {create}=require('../player-engine.js');
class Media{
  constructor(){this.listeners={};this.paused=true;this.volume=1;this.currentTime=0;this.duration=100;this.attrs={};this.plays=[];}
  addEventListener(type,fn){(this.listeners[type]??=[]).push(fn);}
  emit(type){for(const fn of this.listeners[type]||[])fn({type});}
  set src(value){this.attrs.src=value;this.currentTime=0;}
  get src(){return this.attrs.src||'';}
  getAttribute(name){return this.attrs[name]??null;}
  removeAttribute(name){delete this.attrs[name];}
  play(){this.paused=false;this.emit('play');return Promise.resolve();}
  pause(){this.paused=true;this.emit('pause');}
  load(){}
}
class Param{constructor(value=1){this.value=value;}cancelScheduledValues(){}setTargetAtTime(value){this.value=value;}}
class Node{constructor(){this.edges=[];this.gain=new Param();this.pan=new Param(0);}connect(node){this.edges.push(node);}disconnect(){this.edges=[];}}
class Context{
  static count=0;
  constructor(){Context.count++;this.state='running';this.currentTime=0;this.destination=new Node();this.captures=new Map();this.gains=[];}
  createGain(){const node=new Node();this.gains.push(node);return node;}
  createStereoPanner(){return new Node();}
  createBiquadFilter(){const node=new Node();node.frequency=new Param();node.Q=new Param();return node;}
  createMediaElementSource(el){assert.equal(this.captures.has(el),false,'media elements must be captured only once');const node=new Node();this.captures.set(el,node);return node;}
  resume(){this.state='running';return Promise.resolve();}
  addEventListener(){}
}
function setup(extra={}){const main=new Media(),layer=new Media(),notices=[];const engine=create({main,createAudio:()=>layer,AudioContext:Context,onNotice:m=>notices.push(m),...extra});return{main,layer,engine,notices};}
test('loading settings does not create audio context, sources, or autoplay',()=>{
  Context.count=0;const {main,layer,engine}=setup({saved:{panA:.5,pan:-.5,gain:.4,follow:true}});
  assert.equal(Context.count,0);assert.equal(main.src,'');assert.equal(layer.src,'');assert.equal(layer.paused,true);assert.equal(engine.snapshot().linked,true);
});
test('adding/replacing/removing B preserves A source, position, and play state',async()=>{
  const {main,layer,engine}=setup();main.src='/audio?id=main';main.currentTime=42;await main.play();
  engine.setLayer({id:'bed1'});await Promise.resolve();engine.setLayer({id:'bed2'});await Promise.resolve();engine.removeLayer();
  assert.equal(main.src,'/audio?id=main');assert.equal(main.currentTime,42);assert.equal(main.paused,false);assert.equal(layer.src,'');assert.equal(layer.paused,true);
});
test('remote and video records cannot assign a layer stream',()=>{
  const {layer,engine}=setup();for(const work of [{id:'x',remoteOnly:true},{id:'x',canPlay:false},{id:'x',kind:'video'}])assert.equal(engine.setLayer(work),false);
  assert.equal(layer.src,'');
});
test('repeated layer selection does not reset its position or revision',()=>{
  const {layer,engine}=setup();engine.setLayer({id:'b'});layer.currentTime=35;const revision=engine.snapshot().B.revision;
  engine.setLayer({id:'b'});assert.equal(layer.currentTime,35);assert.equal(engine.snapshot().B.revision,revision);
});
test('A native gain and B captured gain remain independent under the master and mute',async()=>{
  const {main,engine}=setup();engine.setMaster(.5,false,1);engine.setGain('A',.8);engine.setLayer({id:'bed'});await Promise.resolve();engine.setGain('B',.3);
  assert.equal(main.volume,.4);engine.setMute('B',true);assert.equal(main.volume,.4);assert.equal(engine.snapshot().A.muted,false);
  engine.setMaster(.5,true,1);assert.equal(main.muted,true);engine.setMaster(.5,false,.2);assert.ok(Math.abs(main.volume-.08)<1e-9);
});
test('captures are one-shot through repeated panning and B replacement',()=>{
  const {engine}=setup();engine.setPan('A',.5);engine.setPan('A',-.5);engine.setLayer({id:'b'});engine.setLayer({id:'c'});engine.removeLayer();engine.setLayer({id:'d'});
  assert.equal(engine.snapshot().A.pan,-.5);
});
test('seeking and pausing B do not modify A',async()=>{
  const {main,engine}=setup();main.src='/main';main.currentTime=70;await main.play();engine.setLayer({id:'bed'});engine.seek('B',21);engine.pause('B');
  assert.equal(main.currentTime,70);assert.equal(main.paused,false);assert.equal(engine.snapshot().B.sec,21);
});
test('link mode resumes auto-paused B but respects an explicit B pause',async()=>{
  const {main,layer,engine}=setup();main.src='/main';await main.play();engine.setLayer({id:'bed'});await Promise.resolve();engine.setLinked(true);
  main.pause();assert.equal(layer.paused,true);await main.play();await Promise.resolve();assert.equal(layer.paused,false);
  engine.pause('B');main.pause();await main.play();assert.equal(layer.paused,true);
});
test('old play failures cannot overwrite the replacement layer',async()=>{
  const {layer,engine,notices}=setup();let reject;layer.play=()=>new Promise((_,r)=>{reject=r;});engine.setLayer({id:'old'});
  layer.play=()=>Promise.resolve();engine.setLayer({id:'new'});await Promise.resolve();reject(new Error('old failure'));await Promise.resolve();await Promise.resolve();
  assert.equal(engine.snapshot().B.id,'new');assert.equal(engine.snapshot().B.error,'');assert.equal(notices.length,0);
});
test('source removal error events do not resurrect B',()=>{const {layer,engine}=setup();engine.setLayer({id:'b'});engine.removeLayer();layer.emit('error');assert.equal(engine.snapshot().B.status,'empty');});
test('unsupported panning is explicit while native playback remains usable',()=>{
  class NoPan extends Context{createStereoPanner(){throw Error('unavailable');}}
  const {engine}=setup({AudioContext:NoPan});assert.equal(engine.setPan('A',.5),false);assert.equal(engine.snapshot().A.panSupported,false);assert.equal(engine.snapshot().A.pan,0);
});
test('B display events never require fetch or invoke a listening writer',()=>{
  const {layer,engine}=setup();const originalFetch=global.fetch;global.fetch=()=>{throw Error('B must not write listening data');};
  try{engine.setLayer({id:'b'});for(const name of ['timeupdate','pause','ended','progress'])layer.emit(name);assert.equal(engine.snapshot().B.id,'b');}
  finally{global.fetch=originalFetch;}
});
test('equalizer after B/panning captures A once and preserves media and master settings',()=>{
  const {main,layer,engine}=setup();main.src='/main';main.currentTime=37;engine.setLayer({id:'b'});engine.setMaster(.3,false,.8);engine.setGain('A',.7);
  engine.setPan('A',-.5);assert.equal(engine.setEQ('Bass boost'),true);assert.equal(engine.setEQ('Relax'),true);
  assert.equal(main.src,'/main');assert.equal(main.currentTime,37);assert.equal(layer.src,'/audio?id=b');
  assert.equal(engine.snapshot().A.pan,-.5);assert.equal(engine.snapshot().master,.3);assert.equal(engine.snapshot().eq,'Relax');
  assert.equal(engine.setEQ('Standard'),true);assert.equal(engine.snapshot().eq,'Standard');
});
test('failed equalizer creation does not capture or change the native A source',()=>{
  class NoEQ extends Context{createBiquadFilter(){throw Error('unsupported');}}
  const {main,engine}=setup({AudioContext:NoEQ});main.src='/main';assert.equal(engine.setEQ('Bass boost'),false);
  assert.equal(engine.snapshot().eq,'Standard');assert.equal(engine.snapshot().eqSupported,false);assert.equal(main.volume,1);
});
test('OS pause resumes exactly the decks that were playing',async()=>{
  const {main,layer,engine}=setup();main.src='/main';await main.play();engine.setLayer({id:'b'});await Promise.resolve();
  engine.pauseSession();assert.equal(main.paused,true);assert.equal(layer.paused,true);await engine.playSession();assert.equal(main.paused,false);assert.equal(layer.paused,false);
  engine.pause('B');engine.pauseSession();await engine.playSession();assert.equal(main.paused,false);assert.equal(layer.paused,true,'manual B pause survives OS pause/play');
});
test('OS resume cannot awaken replaced media sources or manually canceled decks',async()=>{
  const {main,layer,engine}=setup();main.src='/old';await main.play();engine.setLayer({id:'old-b'});await Promise.resolve();engine.pauseSession();
  main.src='/new';engine.setLayer({id:'new-b'});engine.pause('B');await engine.playSession();assert.equal(main.paused,true);assert.equal(layer.paused,true);
});
test('setNorm multiplies into apply() like gain, is clamped to a ceiling, and is never saved',()=>{
  const saves=[];const {main,layer,engine}=setup({saved:{gainA:.8},save:s=>saves.push(s)});
  assert.equal(engine.snapshot().A.norm,1);assert.equal(main.volume,.8);
  engine.setNorm('A',.5);assert.equal(engine.snapshot().A.norm,.5);assert.equal(main.volume,.4,'A: gain .8 x norm .5 without a graph');
  engine.setMaster(.5,false,1);assert.equal(main.volume,.2,'master still multiplies on top');
  engine.setGain('A',1);assert.equal(main.volume,.25,'a gain change keeps the norm term');
  engine.setNorm('A',1.7);assert.equal(engine.snapshot().A.norm,1,'never boosts above 1');
  engine.setNorm('A','nope');assert.equal(engine.snapshot().A.norm,1,'a non-number resets to 1');
  engine.setNorm('A',.5);assert.equal(layer.volume>0,true);assert.equal(engine.snapshot().B.norm,1,'per deck: B untouched');
  assert.equal(saves.some(s=>'norm' in s||'normA' in s),false,'norm is per-work state, not a saved setting');
});
test('setNorm reaches the deck gain node once a graph exists',()=>{
  let ctx=null;class Tracked extends Context{constructor(){super();ctx=this;}}
  const {main,engine}=setup({AudioContext:Tracked,saved:{gainA:.8}});
  engine.setNorm('A',.5);engine.setPan('A',.3);assert.ok(ctx,'capture created a context');
  const deckGain=ctx.gains[1];   // gains[0] is the master bus, gains[1] deck A's node (capture order)
  assert.equal(main.volume,1,'with a graph the element sits at 1 and the node carries the level');
  assert.equal(deckGain.gain.value,.4,'node level = gain .8 x norm .5');
  engine.setNorm('A',1);assert.equal(deckGain.gain.value,.8,'reset to 1 restores plain gain');
});
