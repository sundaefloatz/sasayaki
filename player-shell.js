/* Player views consume the same engine state. Neither view owns/recreates media elements. */
function renderShellMix(){if(window.SasaPlayer)window.SasaPlayer.render();}
(function(){
  'use strict';
  const mini=pl.querySelector('.pwrap'),transport=pl.querySelector('.pbtns');
  mini.insertBefore(transport,mini.querySelector('.pseek'));
  const tag=document.createElement('div');tag.className='mix-tag';tag.textContent='A · MAIN';
  pl.querySelector('.pmeta').prepend(tag);
  const footer=document.createElement('div');footer.className='mix-mini-footer';footer.dataset.nosleepwake='';
  footer.innerHTML='<span class="mix-caption-label">Master</span>';
  footer.appendChild($('pvol'));
  footer.insertAdjacentHTML('beforeend','<button type="button" id="mixbalance">Balance</button><button type="button" id="mixexpand">Expand</button><button type="button" id="mixToolsMini">More player tools</button>');
  mini.appendChild(footer);
  $('seek').setAttribute('aria-label','Seek Main A');$('fpseek').setAttribute('aria-label','Seek Main A');
  $('volrange').setAttribute('aria-label','Master volume');$('fpvolrange').setAttribute('aria-label','Master volume');

  const bmini=document.createElement('section');bmini.className='mix-mini-b';bmini.hidden=true;
  bmini.innerHTML='<div class="mix-tag">B · LAYER</div><div class="mix-mini-head"><button class="mix-mini-title" id="mixMiniTitle"></button><button class="pbtn big" id="mixMiniPlay"></button></div><div class="pseek"><span class="ptime" id="mixMiniTime">0:00</span><input class="prange" type="range" min="0" max="1000" value="0" id="mixMiniSeek" aria-label="Seek Layer B"><span class="ptime r" id="mixMiniDuration">0:00</span></div>';
  mini.insertBefore(bmini,footer);
  const badge=document.createElement('div');badge.className='mix-tag';badge.textContent='A · MAIN';$('deckA').prepend(badge);
  const placeholder=document.createElement('span');placeholder.className='mix-art-placeholder';placeholder.id='mixMainInitial';placeholder.textContent='♪';$('fpcov').prepend(placeholder);

  function levels(name){
    return '<div class="mix-level" data-nosleepwake><label class="mix-field-label" for="mixGain'+name+'">Volume '+name+'<span id="mixGainValue'+name+'"></span></label><div class="mix-level-controls"><button class="fps" id="mixMute'+name+'"></button><input type="range" class="fprange" min="0" max="100" id="mixGain'+name+'"></div></div>'+
      '<details class="mix-pan" open data-nosleepwake><summary>Balance '+name+' <span id="mixPanSummary'+name+'">Centre</span></summary><label class="mix-field-label" for="mixPan'+name+'">Balance '+name+'<span id="mixPanValue'+name+'"></span></label><input type="range" min="-100" max="100" step="1" id="mixPan'+name+'" aria-label="Balance '+name+'"><div class="mix-presets">'+
      [[-100,'Hard L'],[-50,'L'],[0,'Centre'],[50,'R'],[100,'Hard R']].map(([value,label])=>'<button type="button" data-pan-deck="'+name+'" data-pan-value="'+value+'">'+label+'</button>').join('')+'</div></details>';
  }
  $('deckA').insertAdjacentHTML('beforeend',levels('A'));
  const deckB=document.createElement('section');deckB.id='deckB';deckB.className='fpmain mix-deck';deckB.hidden=true;
  deckB.innerHTML='<div class="mix-tag">B · LAYER</div><div class="fpcov"><span class="mix-art-placeholder" id="mixLayerInitial">♪</span><img id="mixLayerImage" alt=""></div><div class="fpti" id="mixLayerTitle"></div><div class="fpcr" id="mixLayerCreator"></div><div class="mix-status" id="mixLayerStatus" role="status"></div>'+
    '<div class="fpseek"><span class="ptime" id="mixLayerTime">0:00</span><input class="fprange" type="range" min="0" max="1000" value="0" id="mixLayerSeek" aria-label="Seek Layer B"><span class="ptime r" id="mixLayerDuration">0:00</span></div>'+
    '<div class="fpctrl"><button class="fpb" id="mixLayerBack" aria-label="Back 15 seconds Layer B">↶</button><button class="fpb pp" id="mixLayerPlay"></button><button class="fpb" id="mixLayerForward" aria-label="Forward 15 seconds Layer B">↷</button></div>'+levels('B')+
    '<div class="mix-layer-options" data-nosleepwake><label><input type="checkbox" id="mixLoop"> Loop B</label><button class="mix-small-button" id="mixReplace">Replace B</button><button class="mix-small-button" id="mixRemove">Remove B</button></div>';
  $('fpdecks').appendChild(deckB);
  const shared=document.createElement('div');shared.className='mix-shared';shared.dataset.nosleepwake='';
  shared.innerHTML='<button class="fpb mix-group" id="mixBoth"></button><span class="mix-caption-label">BOTH · MASTER</span>';
  shared.appendChild($('fpvolrow'));shared.appendChild($('fprow2'));
  shared.insertAdjacentHTML('beforeend','<button class="mix-small-button" id="mixChoose">Add layer from library</button><label><input type="checkbox" id="mixLinked"> Link play/pause</label><label>Speed A <select id="mixRate" aria-label="Main A playback speed"><option value="0.5">0.5×</option><option value="0.75">0.75×</option><option value="1">1×</option><option value="1.25">1.25×</option><option value="1.5">1.5×</option><option value="2">2×</option></select></label><a class="mix-small-button" id="mixDownload">Download A</a><span class="mix-caption-label">CC: Main A</span>');
  fp.appendChild(shared);
  shared.insertAdjacentHTML('beforeend','<button class="mix-small-button" id="mixToolsFull">More player tools</button>');
  function openTools(){window.SasaTools?.open('tools');}
  $('mixToolsMini').onclick=$('mixToolsFull').onclick=openTools;
  function chooseLayer(){
    closeFull();
    const path='/library?realm='+((ALL.find(w=>w.id===curId)||{}).realm||'core')+'&chooseLayer=1';
    if(window.SasaNavigate)window.SasaNavigate(path);
    else if(window.SasaNavController)window.SasaNavController.navigate(path);
    else setStage(path);
  }
  function icon(button,paused,who){button.innerHTML=paused?ICON_PLAY:ICON_PAUSE;
    button.title=(paused?'Play ':'Pause ')+who;button.setAttribute('aria-label',button.title);}
  function panLabel(value){return value===0?'Centre':(value<0?'L ':'R ')+Math.round(Math.abs(value)*100)+'%';}
  function setValue(id,value){if(document.activeElement!==$(id))$(id).value=value;}
  let lastA=null,lastB=null,lastStateKey='',lastCompact=null;
  const compactQuery=matchMedia('(max-width:600px)');compactQuery.addEventListener('change',()=>render());
  function render(){
    const state=playerMix.snapshot(),b=state.B,work=ALL.find(w=>w.id===curId)||null;
    if('mediaSession' in navigator)navigator.mediaSession.playbackState=state.A.paused&&(!b.id||b.paused)?'paused':'playing';
    bmini.hidden=deckB.hidden=!b.id;fp.classList.toggle('has-layer',!!b.id);
    const compact=!!b.id&&compactQuery.matches;if(compact!==lastCompact){lastCompact=compact;fp.querySelectorAll('.mix-pan').forEach(details=>details.open=!compact);}
    if(curId)pl.classList.add('up');
    if(work!==lastA){lastA=work;$('mixMainInitial').textContent=(work&&work.creator||'♪').trim().slice(0,1);
      const accent=work&&work.realm==='sandbox'?'#22d3ee':'#e4405f';
      [pl,$('deckA')].forEach(el=>{el.style.setProperty('--pk',accent);el.style.setProperty('--pk2',accent);});
      $('mixDownload').hidden=!work||work.remoteOnly||work.canDownload===false;
      if(work)$('mixDownload').href='/download?id='+encodeURIComponent(work.id);
    }
    if(b.work!==lastB){lastB=b.work;coverImage($('mixLayerImage'),b.work);
      $('mixLayerTitle').textContent=b.work?titleOf(b.work):'';
      $('mixLayerTitle').title=$('mixLayerTitle').textContent;
      $('mixMiniTitle').textContent=$('mixLayerTitle').textContent;
      $('mixMiniTitle').title=$('mixLayerTitle').textContent;
      $('mixLayerCreator').textContent=b.work&&b.work.creator||'';
      $('mixLayerInitial').textContent=(b.work&&b.work.creator||'♪').trim().slice(0,1);
    }
    const translatedB=b.work?titleOf(b.work):'';
    if($('mixLayerTitle').textContent!==translatedB){$('mixLayerTitle').textContent=translatedB;$('mixLayerTitle').title=translatedB;$('mixMiniTitle').textContent=translatedB;$('mixMiniTitle').title=translatedB;}
    $('pti').title=$('fpti2').title=work?titleOf(work):'';
    for(const id of ['mixLayerPlay','mixMiniPlay'])icon($(id),b.paused,'Layer B');
    icon($('mixBoth'),state.A.paused&&(!b.id||b.paused),'both tracks');
    $('mixLayerStatus').textContent=b.error||(b.status==='loading'?'Loading…':b.paused?'Paused':'');
    $('mixLayerTime').textContent=$('mixMiniTime').textContent=fmtT(b.sec);
    $('mixLayerDuration').textContent=$('mixMiniDuration').textContent=fmtT(b.dur);
    for(const id of ['mixLayerSeek','mixMiniSeek']){setValue(id,b.dur?Math.round(b.sec/b.dur*1000):0);$(id).disabled=!b.dur;}
    for(const name of ['A','B']){const d=state[name];setValue('mixGain'+name,Math.round(d.gain*100));setValue('mixPan'+name,Math.round(d.pan*100));
      $('mixGainValue'+name).textContent=(d.muted?'Muted · ':'')+Math.round(d.gain*100)+'%';
      $('mixPanValue'+name).textContent=d.panSupported?panLabel(d.pan):'Unavailable';
      $('mixPanSummary'+name).textContent=$('mixPanValue'+name).textContent;
      $('mixPan'+name).setAttribute('aria-valuetext',panLabel(d.pan));$('mixPan'+name).disabled=!d.panSupported;
      const mute=$('mixMute'+name);mute.innerHTML=d.muted?ICON_VOL_MUTE:ICON_VOL;
      mute.title=(d.muted?'Unmute ':'Mute ')+name;mute.setAttribute('aria-label',mute.title);
      document.querySelectorAll('[data-pan-deck="'+name+'"]').forEach(button=>{button.disabled=!d.panSupported;
        button.setAttribute('aria-pressed',String(+button.dataset.panValue===Math.round(d.pan*100)));});
    }
    $('mixLoop').checked=b.loop;$('mixLinked').checked=state.linked;
    $('mixChoose').textContent=b.id?'Replace B from library':'Add layer from library';
    $('mixRate').value=String(au.playbackRate||1);
    const key=JSON.stringify([b.id,b.status,b.paused,state.A.paused,state.A.gain,b.gain,state.linked]);
    if(key!==lastStateKey){lastStateKey=key;sendNow();}
  }
  for(const id of ['mixLayerPlay','mixMiniPlay'])$(id).onclick=()=>playerMix.toggle('B');
  for(const id of ['mixLayerSeek','mixMiniSeek'])$(id).oninput=()=>playerMix.seek('B',playerMix.snapshot().B.dur*$(id).value/1000);
  $('mixLayerBack').onclick=()=>playerMix.seek('B',playerMix.snapshot().B.sec-15);
  $('mixLayerForward').onclick=()=>playerMix.seek('B',playerMix.snapshot().B.sec+15);
  for(const name of ['A','B']){
    $('mixGain'+name).oninput=()=>playerMix.setGain(name,$('mixGain'+name).value/100);
    $('mixPan'+name).oninput=()=>playerMix.setPan(name,$('mixPan'+name).value/100);
    $('mixMute'+name).onclick=()=>playerMix.setMute(name,!playerMix.snapshot()[name].muted);
  }
  document.querySelectorAll('[data-pan-deck]').forEach(button=>button.onclick=()=>playerMix.setPan(button.dataset.panDeck,+button.dataset.panValue/100));
  $('mixRemove').onclick=()=>{_layerLookup++;playerMix.removeLayer();};
  $('mixBoth').onclick=()=>playerMix.groupToggle();
  $('mixLinked').onchange=()=>playerMix.setLinked($('mixLinked').checked);
  $('mixLoop').onchange=()=>playerMix.setLoop($('mixLoop').checked);
  $('mixRate').onchange=()=>{au.playbackRate=+$('mixRate').value;try{localStorage.setItem('sasa_speed',String(au.playbackRate));}catch(e){}};
  $('mixChoose').onclick=$('mixReplace').onclick=chooseLayer;
  $('mixexpand').onclick=$('mixMiniTitle').onclick=openFull;
  $('mixbalance').onclick=()=>{openFull();$('mixPanA').focus();};
  document.addEventListener('pointerdown',()=>playerMix.resume(),{capture:true});
  document.addEventListener('keydown',()=>playerMix.resume(),{capture:true});
  let rate=1;try{rate=+localStorage.getItem('sasa_speed')||1;}catch(e){}
  au.playbackRate=Math.max(.5,Math.min(2,rate));
  window.SasaPlayer={ready:true,getState:()=>({id:curId,queueIds:QUEUE.map(w=>w.id),...playerMix.snapshot()}),render,openTools};
  fp.setAttribute('role','dialog');fp.setAttribute('aria-modal','true');fp.setAttribute('aria-label','Now playing');
  let returnFocus=null;
  function overlayVisibility(){const open=fp.classList.contains('up');fp.inert=!open;fp.setAttribute('aria-hidden',String(!open));
    if(open){if(!fp.contains(document.activeElement)){returnFocus=document.activeElement;$('fpclose').focus();}}
    else if(returnFocus&&returnFocus.isConnected){returnFocus.focus();returnFocus=null;}}
  new MutationObserver(overlayVisibility).observe(fp,{attributes:true,attributeFilter:['class']});overlayVisibility();
  fp.addEventListener('keydown',event=>{
    if(event.key!=='Tab'||ccOpen||tdOpen)return;
    const buttons=[...fp.querySelectorAll('button:not(:disabled),input:not(:disabled),select:not(:disabled),a[href]')].filter(el=>el.offsetParent!==null);
    const first=buttons[0],last=buttons[buttons.length-1];if(!first)return;
    if(event.shiftKey&&document.activeElement===first){event.preventDefault();last.focus();}
    else if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first.focus();}
  });
  render();
})();
