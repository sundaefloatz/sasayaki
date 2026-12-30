/* The two-deck audio engine. It never fetches or writes listening/progress data.
 * A's source and queue remain owned by the shell. B events are display state only.
 * Captured media sources are one-shot: keep their references for the page lifetime. */
(function(root){
  'use strict';
  const EQ_PRESETS=[['Standard',[0,0,0,0]],['Ear focus',[-2,0,3,1]],['Bass boost',[6,0,0,0]],
    ['Treble boost',[0,0,0,5]],['Immersive',[3,-1,0,2]],['Relax',[1,0,0,-4]]];
  function create(options){
    const main=options.main, layer=options.createAudio?options.createAudio():document.createElement('audio');
    layer.preload='none';layer.id='kasau';layer.loop=false;
    if(!options.createAudio){layer.hidden=true;document.body.appendChild(layer);}
    const change=()=>{if(options.onChange)options.onChange(snapshot());};
    const notice=m=>{if(options.onNotice)options.onNotice(m);};
    const clamp=(v,min,max)=>Math.max(min,Math.min(max,Number.isFinite(+v)?+v:min));
    const decks={A:{el:main,gain:1,norm:1,muted:false,pan:0,graph:null,panSupported:true},
                 B:{el:layer,gain:.55,norm:1,muted:false,pan:0,graph:null,panSupported:true}};
    let context=null,bus=null,master=1,masterMuted=false,fade=1,track=null,revision=0;
    let status='empty',error='',linked=false,autoPaused=false,group=false;
    let eqName='Standard',eqFilters=null,eqSupported=true;
    let sessionPause=null;
    function save(){if(options.save)options.save({gainA:decks.A.gain,gain:decks.B.gain,
      panA:decks.A.pan,pan:decks.B.pan,follow:linked,loop:layer.loop});}
    function ramp(param,value){
      try{param.cancelScheduledValues(context.currentTime);param.setTargetAtTime(value,context.currentTime,.02);}
      catch(_){param.value=value;}
    }
    function apply(){
      const common=(masterMuted?0:master)*fade;
      if(bus)ramp(bus.gain,common);
      for(const d of Object.values(decks)){
        const level=d.muted?0:d.gain*d.norm;   // norm: per-work loudness ceiling (setNorm), 1 = untouched
        if(d.graph){ramp(d.graph.gain.gain,level);d.el.volume=1;d.el.muted=false;}
        else{d.el.volume=clamp(level*common,0,1);d.el.muted=d.muted||masterMuted;}
        if(d.graph&&d.graph.pan)ramp(d.graph.pan.pan,d.pan);
      }
    }
    function ensureContext(){
      if(context)return context;
      const Ctor=options.AudioContext||(typeof window!=='undefined'&&(window.AudioContext||window.webkitAudioContext));
      if(!Ctor)return null;
      try{
        const candidate=new Ctor(),gain=candidate.createGain();gain.gain.value=1;gain.connect(candidate.destination);
        context=candidate;bus=gain;
        context.addEventListener&&context.addEventListener('statechange',change);
        apply();return context;
      }catch(_){notice('Stereo balance is unavailable. Volume and playback remain available.');return null;}
    }
    function resumeContext(){
      if(!context||context.state==='running')return Promise.resolve();
      try{return Promise.resolve(context.resume()).catch(()=>{});}catch(_){return Promise.resolve();}
    }
    function capture(name){
      const d=decks[name];if(d.graph)return d.graph;
      const ctx=ensureContext();if(!ctx){d.panSupported=false;return null;}
      // Build optional nodes BEFORE the irreversible capture. Once captured, a failed panner
      // can be bypassed, and the source always retains a route through gain to the master bus.
      let gain,pan=null;
      try{gain=ctx.createGain();gain.gain.value=d.muted?0:d.gain;
        if(ctx.createStereoPanner){try{pan=ctx.createStereoPanner();pan.pan.value=d.pan;}catch(_){}}
        if(pan){gain.connect(pan);pan.connect(bus);}else gain.connect(bus);
      }catch(_){d.panSupported=false;notice('Audio balance is unavailable in this browser.');return null;}
      let source;
      try{source=ctx.createMediaElementSource(d.el);}catch(_){
        try{gain.disconnect();if(pan)pan.disconnect();}catch(__){}
        d.panSupported=false;return null;
      }
      d.graph={source,gain,pan};d.panSupported=!!pan;
      try{source.connect(gain);}catch(_){
        // Keep the irreversible capture reference; do not try capturing this element again.
        try{source.connect(bus);}catch(__){}
        notice('The audio graph could not be connected. Reload if this track is silent.');
      }
      apply();resumeContext();return d.graph;
    }
    function stateOf(name){const d=decks[name],el=d.el;return {paused:el.paused,
      sec:Number.isFinite(el.currentTime)?el.currentTime:0,dur:Number.isFinite(el.duration)?el.duration:0,
      gain:d.gain,norm:d.norm,muted:d.muted,pan:d.pan,panSupported:d.panSupported,
      loop:name==='B'?layer.loop:!!main.loop};}
    function snapshot(){return {A:stateOf('A'),B:Object.assign(stateOf('B'),{id:track&&track.id,
      work:track,status,error,revision}),linked,master,masterMuted,fade,
      eq:eqName,eqSupported,contextState:context?context.state:'native'};}
    function setEQ(name){
      const preset=EQ_PRESETS.find(p=>p[0]===name);if(!preset)return false;
      if(name!=='Standard'&&!eqFilters){
        const ctx=ensureContext();if(!ctx){eqSupported=false;change();return false;}
        let candidate=[];
        try{
          candidate=['lowshelf','peaking','peaking','highshelf'].map((type,i)=>{
            const f=ctx.createBiquadFilter();f.type=type;f.frequency.value=[100,1000,3000,8000][i];f.Q.value=1;f.gain.value=0;return f;
          });
          for(let i=0;i<candidate.length-1;i++)candidate[i].connect(candidate[i+1]);
          const graph=capture('A');if(!graph)throw Error('Capture unavailable');
          candidate.at(-1).connect(graph.gain);
          graph.source.disconnect();graph.source.connect(candidate[0]);
          eqFilters=candidate;
        }catch(_){
          candidate.forEach(f=>{try{f.disconnect();}catch(e){}});
          const graph=decks.A.graph;if(graph){try{graph.source.disconnect();graph.source.connect(graph.gain);}catch(e){}}
          eqSupported=false;notice('Equalizer is unavailable in this browser.');change();return false;
        }
      }
      if(eqFilters)preset[1].forEach((value,i)=>ramp(eqFilters[i].gain,value));
      eqName=name;resumeContext();change();return true;
    }
    function playDeck(name){
      const d=decks[name];if(!d||!d.el.getAttribute('src'))return Promise.resolve(false);
      const token=revision;resumeContext();
      let attempt;try{attempt=d.el.play();}catch(e){attempt=Promise.reject(e);}
      return Promise.resolve(attempt).then(()=>{
        if(name==='B'&&token!==revision)return false;
        if(name==='B'){status='playing';error='';}
        change();return true;
      },e=>{
        if(name==='B'&&token!==revision)return false;
        if(e&&e.name==='AbortError')return false;
        // Only a refused start (NotAllowedError) is cured by tapping play. Anything else means this
        // browser cannot play the file (no sound track, a video format it cannot open): say that,
        // instead of promising that a tap will help.
        const refused=!e||e.name==='NotAllowedError';
        const why=refused?'':'This file cannot be played in this browser'+(e&&e.name?' ('+e.name+')':'')+'.';
        if(name==='B'){status='paused';error=refused?'Tap Layer B play to start audio.':why;}
        // The shell already shows a persistent retry action for main media errors.
        if(!(name==='A'&&d.el.error&&options.inlineMainErrors))
          notice(!refused?why:name==='B'?'Layer B is ready. Tap its play button to start.':'Audio is ready. Tap the main play button to start.');
        change();return false;
      });
    }
    function pause(name,manual=true){
      if(!decks[name])return;
      if(manual&&sessionPause)sessionPause[name]=null;
      if(name==='B'&&manual)autoPaused=false;
      decks[name].el.pause();
      if(name==='B'&&track)status='paused';
      change();
    }
    function setLayer(work){
      if(!work||!work.id||work.remoteOnly||work.canPlay===false||work.kind==='video')return false;
      if(track&&track.id===work.id&&layer.getAttribute('src'))return true;
      revision++;autoPaused=false;track=work;error='';status='loading';
      layer.pause();layer.src='/audio?id='+encodeURIComponent(work.id);
      capture('B');apply();change();playDeck('B');return true;
    }
    function removeLayer(){
      if(sessionPause)sessionPause.B=null;
      revision++;track=null;status='empty';error='';autoPaused=false;
      layer.pause();layer.removeAttribute('src');layer.load();change();
    }
    function toggle(name){const d=decks[name];if(!d)return;if(d.el.paused)playDeck(name);else pause(name);}
    function setGain(name,value){const d=decks[name];if(!d)return;d.gain=clamp(value,0,1);d.muted=false;apply();save();change();}
    // Per-work loudness ceiling (EBU R128, app.html computes it from /loudness). Multiplies gain in
    // apply(); never saved -- it belongs to the loaded work, not the user's settings. Non-numbers -> 1.
    // anything that is not a finite number (null, '', false ...) means "no ceiling", never 0 -> -20 dB
    function setNorm(name,value){const d=decks[name];if(!d)return;d.norm=(typeof value==='number'&&Number.isFinite(value))?Math.max(.1,Math.min(1,value)):1;apply();change();}
    function setPan(name,value){
      const d=decks[name];if(!d)return false;
      const next=clamp(value,-1,1);
      if(next!==0&&!capture(name)?.pan){d.panSupported=false;notice('Stereo balance is unavailable in this browser.');change();return false;}
      d.pan=next;resumeContext();apply();save();change();return true;
    }
    function setMaster(value,muted,coefficient){master=clamp(value,0,1);masterMuted=!!muted;fade=clamp(coefficient,0,1);apply();}
    function seek(name,sec){const el=decks[name]&&decks[name].el;if(el&&Number.isFinite(el.duration)&&el.duration>0){
      el.currentTime=clamp(sec,0,el.duration);change();}}
    function groupToggle(){
      sessionPause=null;
      const shouldPause=!main.paused||!!track&&!layer.paused;
      group=true;autoPaused=false;
      if(shouldPause){pause('A');pause('B');}else{playDeck('A');if(track)playDeck('B');}
      group=false;change();
    }
    // OS/headset transport addresses the mix. Remember actual playing decks and their sources,
    // so Resume never wakes a manually paused layer or a replacement selected after OS Pause.
    function pauseSession(){
      if(main.paused&&layer.paused)return;
      sessionPause={A:main.paused?null:main.getAttribute('src'),B:layer.paused?null:layer.getAttribute('src'),revision};
      group=true;pause('A',false);pause('B',false);group=false;
    }
    function playSession(){
      const plan=sessionPause;sessionPause=null;
      if(!plan)return playDeck('A');
      group=true;const attempts=[];
      if(plan.A&&plan.A===main.getAttribute('src'))attempts.push(playDeck('A'));
      if(plan.B&&plan.revision===revision&&plan.B===layer.getAttribute('src'))attempts.push(playDeck('B'));
      group=false;return Promise.all(attempts);
    }
    function stopSession(){sessionPause=null;group=true;pause('A');pause('B');group=false;}
    main.addEventListener('pause',()=>{if(linked&&!group&&track&&!layer.paused){autoPaused=true;pause('B',false);}change();});
    main.addEventListener('play',()=>{resumeContext();if(linked&&!group&&autoPaused){autoPaused=false;playDeck('B');}change();});
    layer.addEventListener('error',()=>{
      if(!track||!layer.getAttribute('src'))return;
      status='error';error='Layer B could not load. Choose another track or retry.';notice(error);change();
    });
    // B listeners only update B's view. No shell progress/review/ledger handlers are shared.
    for(const type of ['timeupdate','loadedmetadata','durationchange','seeked','play','pause','ended','waiting','playing']){
      layer.addEventListener(type,()=>{
        if(track){if(type==='waiting')status='loading';else if(type==='playing'||type==='play')status='playing';
          else if(type==='pause'||type==='ended')status='paused';}change();
      });
    }
    const saved=options.saved||{};
    decks.A.gain=clamp(saved.gainA==null?1:saved.gainA,0,1);
    decks.B.gain=clamp(saved.gain==null?.55:saved.gain,0,1);
    decks.A.pan=clamp(saved.panA||0,-1,1);decks.B.pan=clamp(saved.pan||0,-1,1);
    linked=typeof saved.follow==='boolean'?saved.follow:false;
    layer.loop=typeof saved.loop==='boolean'?saved.loop:false;
    // Restore settings only. Sources and AudioContext stay uncreated until a user action.
    apply();
    return {snapshot,setLayer,removeLayer,play:playDeck,pause,toggle,seek,setGain,setNorm,setPan,setMaster,setEQ,groupToggle,pauseSession,playSession,stopSession,
      setMute(name,value){if(!decks[name])return;decks[name].muted=!!value;apply();change();},
      setLinked(value){linked=!!value;autoPaused=false;save();change();},
      setLoop(value){layer.loop=!!value;save();change();},
      resume(){if(decks.A.pan)capture('A');resumeContext();},
      audibleMain(){return !main.muted&&decks.A.gain>0&&!decks.A.muted&&master>0&&!masterMuted&&fade>0&&
        (!decks.A.graph||context.state==='running');},
      elements:{A:main,B:layer}};
  }
  if(typeof module!=='undefined'&&module.exports)module.exports={create,EQ_PRESETS};
  else root.SasaDeckEngine={create,EQ_PRESETS};
})(typeof window!=='undefined'?window:globalThis);
