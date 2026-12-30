/* Shared player tools. The adapter supplies the existing A element and transport: this module
 * never assigns a media source, owns a queue, or records listening time. */
(function(root){
  'use strict';
  const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  function productFor(work,products){
    if(!work)return null;const id=String(work.id).replace(/\\/g,'/');
    const candidates=[];
    for(const p of products||[]){
      const dirs=[];if(p.circle&&p.title)dirs.push('DLsite/Audio/'+p.circle+'/'+p.title);
      if(p.jacket)dirs.push(String(p.jacket).replace(/\\/g,'/').split('/').slice(0,-1).join('/'));
      for(const dir of dirs)if(dir&&id.startsWith(dir+'/'))candidates.push({length:dir.length,product:p});
    }
    return candidates.sort((a,b)=>b.length-a.length)[0]?.product||null;
  }
  // Both players retry the same media element. A format error can also mean a
  // temporary server failure, so keep Retry available alongside the original.
  function playbackFeedback(doc,adapter){
    const audio=adapter.audio,work=adapter.work;
    const notices=[...doc.querySelectorAll('#seek,#fpseek')].map(input=>{
      const row=doc.createElement('div');row.className='playback-feedback';row.hidden=true;
      row.innerHTML='<span role="status"></span><button type="button">Retry</button><a download hidden>Download original</a>';
      row.querySelector('button').onclick=retry;
      input.closest('.pseek,.fpseek').before(row);
      return row;
    });
    if(!notices.length)return;
    let timer,failedAt=0,resume=null;
    function show(message='',failed=false){
      clearTimeout(timer);
      const item=failed&&work();
      const original=item?.id&&!item.remoteOnly&&item.canDownload!==false&&[3,4].includes(audio.error?.code);
      for(const row of notices){
        row.hidden=!message;row.firstElementChild.textContent=message;
        row.querySelector('button').hidden=!failed;
        const link=row.querySelector('a');link.hidden=!original;
        if(original)link.href='/download?id='+encodeURIComponent(item.id);
        else link.removeAttribute('href');
      }
    }
    function waiting(){
      clearTimeout(timer);
      timer=setTimeout(()=>{
        if(audio.getAttribute('src')&&!audio.error&&!audio.paused&&audio.readyState<3)
          show(audio.currentTime?'Buffering…':'Loading media…');
      },500);
    }
    function retry(){
      if(!audio.getAttribute('src')||!work())return;
      resume={id:work().id,position:failedAt,rate:audio.playbackRate};
      show('Reconnecting…');audio.load();
      if(adapter.playMain)adapter.playMain();
      else audio.play().catch(()=>{if(!audio.error&&audio.paused)show('Press Play to resume.');});
    }
    audio.addEventListener('loadedmetadata',()=>{
      const last=resume;resume=null;
      if(!last||last.id!==work()?.id)return;
      audio.playbackRate=last.rate;
      if(last.position>0&&last.position<audio.duration)audio.currentTime=last.position;
    });
    audio.addEventListener('loadstart',()=>{if(resume?.id!==work()?.id)resume=null;show();waiting();});
    for(const event of ['waiting','stalled'])audio.addEventListener(event,waiting);
    for(const event of ['playing','canplay','emptied','pause','ended'])
      audio.addEventListener(event,()=>{if(!audio.error)show();});
    audio.addEventListener('error',()=>{
      if(!audio.getAttribute('src')||!audio.error)return;
      failedAt=audio.currentTime||resume?.position||root._resumeSnapTarget||0;
      const avi=audio.error.code===4&&/\.avi$/i.test(work()?.id||'');
      show(avi?'This browser couldn’t play the AVI file.':audio.error.code===3?'Couldn’t decode this file.':'Couldn’t load this track.',true);
    });
  }
  function mount(adapter){
    const doc=adapter.document||document,audio=adapter.audio,$=id=>doc.getElementById(id);
    const work=()=>adapter.work(),cues=()=>adapter.cues()||[],fmt=adapter.format;
    playbackFeedback(doc,adapter);
    const title=w=>w?adapter.title(w):'Nothing playing';
    const getPref=(key,fallback)=>{try{return localStorage.getItem(key)||fallback;}catch(e){return fallback;}};
    const setPref=(key,value)=>{try{localStorage.setItem(key,value);}catch(e){}};
    const dialogs=new Map();let returnFocus=null,bookmarks={},bookmarkLoaded=false,bookmarkRequest=null,bookBusy=false;
    let products=null,productRequest=null,galleryProduct=null,galleryIndex=-1,galleryTab='images';
    let readLanguage=getPref('sasa_readmode_lang','both'),readIndex=-2,readWork=null,readCues=null,readReveal=false,openRevision=0;
    let searchQuery='',matches=[],matchPosition=-1,loop=null,matchedCues=null,matchedQuery=null,transcriptObserver=null,unsubscribeTranscript=null;
    const currentCue=()=>root.SasaTranscriptWindow.cueIndexAt(cues(),audio.currentTime);
    function dialog(name,heading,body,extra=''){
      const d=doc.createElement('dialog');d.id='sasa-'+name;d.className='sasa-tools-dialog '+extra;
      d.setAttribute('aria-labelledby','sasa-'+name+'-title');
      d.innerHTML='<header><h2 id="sasa-'+name+'-title">'+heading+'</h2><button type="button" class="sasa-close" data-close aria-label="Close '+heading+'">×</button></header>'+body+'<p class="sasa-feedback" role="status"></p>';
      doc.body.appendChild(d);d.querySelector('[data-close]').onclick=()=>{openRevision++;d.close();};
      d.addEventListener('cancel',()=>{openRevision++;});
      d.addEventListener('close',()=>{if(![...dialogs.values()].some(x=>x.open)&&returnFocus?.isConnected)returnFocus.focus();});
      dialogs.set(name,d);return d;
    }
    function feedback(message){const d=[...dialogs.values()].find(d=>d.open);if(d)d.querySelector('.sasa-feedback').textContent=message;else adapter.notice(message);}
    function show(name){
      const d=dialogs.get(name);if(!d)return;
      if(![...dialogs.values()].some(x=>x.open))returnFocus=doc.activeElement;
      for(const other of dialogs.values())if(other!==d&&other.open)other.close();
      d.querySelector('.sasa-feedback').textContent='';if(!d.open)d.showModal();
    }
    const hub=dialog('tools','Player tools','<div class="sasa-tool-grid">'+[
      ['bookmarks','Bookmarks & clips'],['eq','Equalizer · Main A'],['search','Search transcript'],['radio','Vibe radio'],
      ['reading','Reading mode'],['bedside','Bedside mode'],['gallery','Companion gallery'],
      ...(adapter.shell?[['shortcuts','Keyboard shortcuts  ?']]:[])
    ].map(([key,label])=>'<button type="button" data-tool="'+key+'">'+label+'</button>').join('')+'</div><p>These tools keep your current mix playing while you browse.</p><details><summary>Playback recovery</summary><p>Switching to the classic library stops this mix. Audio in the classic player stops when you browse to another page.</p><a id="sasa-classic-link">Switch to classic player</a></details>');
    hub.querySelectorAll('[data-tool]').forEach(button=>button.onclick=()=>open(button.dataset.tool));
    if(adapter.shell){
      const bindings=[
        ['Play or pause','Space','K'],['Back or forward 15 seconds','J','L'],
        ['Back or forward 30 seconds','Shift + J','Shift + L'],['Previous or next track','←','→'],
        ['Volume down or up','↓','↑'],['Mute or unmute','M'],['Up next','T'],
        ['Shuffle','S'],['Cycle repeat mode','R'],['Show transcript','C'],
        ['Search transcript',/Mac|iPhone|iPad/.test(navigator.platform)?'⌘ + K':'Ctrl + K'],
        ['Bookmark this moment','A'],['Loop current cue','O'],['Close panel','Esc'],['Show shortcuts','?']
      ];
      dialog('shortcuts','Keyboard shortcuts','<dl class="sasa-keys">'+bindings.map(([label,...keys])=>
        '<div><dt>'+label+'</dt><dd>'+keys.map(key=>'<kbd>'+key+'</kbd>').join(' ')+'</dd></div>'
      ).join('')+'</dl>');
    }
    const bmDialog=dialog('bookmarks','Bookmarks & clips','<p id="sasa-book-work"></p><label for="sasa-book-label">Bookmark label</label><input id="sasa-book-label" type="text" maxlength="500" placeholder="A note about this moment"><div class="sasa-actions"><button type="button" id="sasa-book-add">Bookmark current moment</button><button type="button" id="sasa-book-export">Export Markdown</button></div><div id="sasa-book-list"></div>');
    const eqDialog=dialog('eq','Equalizer · Main A','<p>Shape Main A without changing the volume or balance of Layer B.</p><div class="sasa-presets" id="sasa-eq-presets"></div>');
    $('sasa-eq-presets').innerHTML=adapter.eqPresets.map(([name])=>'<button type="button" data-eq="'+esc(name)+'">'+esc(name)+'</button>').join('');
    $('sasa-eq-presets').onclick=e=>{const button=e.target.closest('[data-eq]');if(!button)return;
      if(adapter.setEQ(button.dataset.eq)===false){feedback('Equalizer is unavailable in this browser.');return;}
      setPref('sasa_eq',button.dataset.eq);renderEQ();};
    function renderEQ(){eqDialog.querySelectorAll('[data-eq]').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.eq===adapter.getEQ())));}
    const radioDialog=dialog('radio','Vibe radio','<p>Continue with nearby tracks from your library. Main A advances; Layer B keeps its place.</p><p id="sasa-radio-state"></p><div class="sasa-actions"><button type="button" id="sasa-radio-start">Start from Main A</button><button type="button" id="sasa-radio-stop">Stop radio</button></div>');
    function renderRadio(){const s=adapter.radioState();$('sasa-radio-state').textContent=s?'Radio on · '+title(work()):'Radio off';$('sasa-radio-stop').disabled=!s;}
    $('sasa-radio-start').onclick=async()=>{if(!work()){feedback('Play a track first, or start radio from a library card.');return;}const ok=await adapter.startRadio(work());renderRadio();if(!ok)feedback('No nearby playable tracks are available for this work yet.');};
    $('sasa-radio-stop').onclick=()=>{adapter.stopRadio();renderRadio();};
    const reading=dialog('reading','Reading mode','<div class="sasa-reading-languages">'+[['ja','JA'],['en','EN'],['both','Both'],['blurred','Hide translation'],['ko','KO']].map(([key,label])=>'<button data-language="'+key+'">'+label+'</button>').join('')+'</div><div id="sasa-reading-lines"></div>','sasa-fullscreen');
    reading.querySelectorAll('[data-language]').forEach(button=>button.onclick=()=>{readLanguage=button.dataset.language;readReveal=false;setPref('sasa_readmode_lang',readLanguage);readIndex=-2;renderReading();});
    const bedside=dialog('bedside','Bedside mode','<p id="sasa-bed-title"></p><p id="sasa-bed-time"></p><div class="sasa-bed-zones"><button data-bed="back" aria-label="Back 15 seconds Main A">↶</button><button data-bed="toggle" aria-label="Play Main A" id="sasa-bed-toggle">▶</button><button data-bed="forward" aria-label="Forward 15 seconds Main A">↷</button></div><p>Main A controls · sleep timer and layer settings stay active.</p>','sasa-fullscreen sasa-bedside');
    bedside.querySelectorAll('[data-bed]').forEach(button=>button.onclick=()=>{if(button.dataset.bed==='toggle')adapter.toggle();else adapter.seek(audio.currentTime+(button.dataset.bed==='back'?-15:15));renderBedside();});
    const gallery=dialog('gallery','Companion gallery','<p id="sasa-gallery-title"></p><div class="sasa-actions" id="sasa-gallery-tabs"></div><div id="sasa-gallery-body"></div>','sasa-gallery');
    const viewer=dialog('image','Companion image','<div class="sasa-image-view"><button id="sasa-image-prev" aria-label="Previous image">❮</button><img id="sasa-image-content" alt="Companion artwork"><button id="sasa-image-next" aria-label="Next image">❯</button></div><button id="sasa-image-back">Back to gallery</button>','sasa-fullscreen');
    $('sasa-image-prev').onclick=()=>showImage(galleryIndex-1);$('sasa-image-next').onclick=()=>showImage(galleryIndex+1);$('sasa-image-back').onclick=()=>show('gallery');
    viewer.addEventListener('cancel',e=>{e.preventDefault();show('gallery');});
    function listFor(id){const value=bookmarks[id];return Array.isArray(value)?value:value?[value]:[];}
    function loadBookmarks(){if(bookmarkRequest)return bookmarkRequest;if(bookmarkLoaded)return Promise.resolve();
      bookmarkRequest=fetch('/bookmarks.json',{cache:'no-store'}).then(r=>{if(!r.ok)throw Error();return r.json();}).then(data=>{bookmarks=data||{};bookmarkLoaded=true;renderBookmarks();renderMarkers();})
        .catch(()=>feedback('Bookmarks could not be loaded. Reopen this panel to retry.')).finally(()=>{bookmarkRequest=null;});return bookmarkRequest;
    }
    async function saveBookmark(id,entry,remove=false){
      if(bookBusy)return false;bookBusy=true;renderBookmarks();
      try{const response=await fetch(remove?'/bookmarks/delete':'/bookmarks/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id,bookmarkId:entry.id,...(!remove?{t:entry.t,end:entry.end??'',text:entry.text}:{})})});
        if(!response.ok)throw Error();const result=await response.json();if(!result.ok)throw Error();
        bookmarks[id]=listFor(id).filter(b=>b.id!==entry.id);if(!remove)bookmarks[id].push(entry);return true;
      }catch(e){feedback('Bookmark could not be saved. Your previous bookmarks are unchanged.');return false;}
      finally{bookBusy=false;renderBookmarks();renderMarkers();}
    }
    async function addBookmark(){const w=work();if(!w){feedback('Play a track first.');return;}
      const at=audio.currentTime,cue=cues()[currentCue()],label=$('sasa-book-label').value.trim()||(cue&&(cue.ja||cue.en||cue.ko))||'At '+fmt(at);
      await loadBookmarks();if(!bookmarkLoaded)return;if(work()?.id!==w.id){feedback('The track changed. Choose a moment in the current track.');return;}
      const entry={id:crypto.randomUUID?crypto.randomUUID():Date.now().toString(36)+Math.random().toString(36).slice(2),t:Math.max(0,at),end:null,text:String(label).slice(0,500)};
      if(await saveBookmark(w.id,entry)){$('sasa-book-label').value='';feedback('Bookmark saved.');}
    }
    $('sasa-book-add').onclick=addBookmark;
    function renderBookmarks(){const w=work();$('sasa-book-work').textContent=title(w);$('sasa-book-add').disabled=bookBusy||!w;
      const rows=w?listFor(w.id).slice().sort((a,b)=>a.t-b.t):[];
      $('sasa-book-list').innerHTML=rows.length?rows.map(b=>'<div class="sasa-book-row" data-book="'+esc(b.id)+'"><button data-book-action="seek">'+esc(fmt(b.t))+'</button><span>'+esc(b.text)+'</span>'+(b.end>b.t?'<small>Clip to '+esc(fmt(b.end))+'</small>':'<button data-book-action="stretch">Set clip end here</button>')+'<button data-book-action="delete" aria-label="Delete bookmark">×</button></div>').join(''):'<p>No bookmarks for this work yet.</p>';
      $('sasa-book-list').querySelectorAll('button').forEach(button=>button.disabled=bookBusy);
    }
    $('sasa-book-list').onclick=e=>{const button=e.target.closest('[data-book-action]'),row=button&&button.closest('[data-book]'),w=work();if(!row||!w)return;
      const b=listFor(w.id).find(b=>b.id===row.dataset.book);if(!b)return;
      if(button.dataset.bookAction==='seek'){adapter.seek(b.t);return;}
      if(button.dataset.bookAction==='delete'){saveBookmark(w.id,b,true);return;}
      if(audio.currentTime<=b.t+1){feedback('Move past the bookmark before setting its clip end.');return;}
      saveBookmark(w.id,{...b,end:audio.currentTime});
    };
    function exportBookmarks(){const w=work(),rows=w?listFor(w.id).slice().sort((a,b)=>a.t-b.t):[];if(!rows.length){feedback('No bookmarks to export.');return;}
      const md='# '+title(w)+'\n\n*'+(w.creator||'')+'*\n\n'+rows.map(b=>'- **'+fmt(b.t)+(b.end>b.t?'–'+fmt(b.end):'')+'** — '+String(b.text||'').replace(/\r?\n/g,' ')).join('\n')+'\n';
      const url=URL.createObjectURL(new Blob([md],{type:'text/markdown'})),link=doc.createElement('a');link.href=url;link.download=(w.creator+' - '+title(w)).replace(/[\\/:*?"<>|]/g,'_').slice(0,120)+'.md';doc.body.appendChild(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);
    }
    $('sasa-book-export').onclick=exportBookmarks;
    // Native range inputs own seeking. Previewing a time must not seek, resume
    // the audio, or write listening progress.
    const tip=doc.createElement('span');tip.id='seek-preview';tip.hidden=true;
    tip.setAttribute('aria-hidden','true');doc.body.appendChild(tip);
    let tipOwner;
    function hidePreview(){tip.hidden=true;tipOwner=null;}
    doc.addEventListener('scroll',hidePreview,true);
    root.addEventListener('resize',hidePreview);
    function bindTimeline(slider,media){
      if(!slider||!media)return;
      const update=()=>{
        const duration=media.duration;
        const ratio=slider.value/slider.max;
        slider.style.setProperty('--played',ratio*100+'%');
        if(Number.isFinite(duration)&&duration>0)slider.setAttribute('aria-valuetext',fmt(duration*ratio)+' of '+fmt(duration));
        else slider.removeAttribute('aria-valuetext');
      };
      const preview=event=>{
        if(!Number.isFinite(media.duration)||!media.duration)return;
        const box=slider.getBoundingClientRect();
        const ratio=event.type==='input'?slider.value/slider.max:
          Math.max(0,Math.min(1,(event.clientX-box.left-6)/Math.max(1,box.width-12)));
        tipOwner=slider;tip.hidden=false;tip.textContent=fmt(ratio*media.duration);
        tip.style.left=Math.max(46,Math.min(innerWidth-46,box.left+6+ratio*(box.width-12)))+'px';
        tip.style.top=Math.max(34,box.top-5)+'px';
      };
      const hide=()=>{if(tipOwner===slider)hidePreview();};
      for(const event of ['pointermove','pointerdown'])slider.addEventListener(event,preview);
      slider.addEventListener('input',event=>{update();preview(event);});
      for(const event of ['pointerleave','pointercancel','pointerup','blur','change'])slider.addEventListener(event,hide);
      for(const event of ['timeupdate','loadedmetadata','durationchange','emptied'])media.addEventListener(event,update);
      media.addEventListener('emptied',hide);
      update();
    }
    for(const id of ['seek','fpseek'])bindTimeline($(id),audio);
    for(const id of ['mixMiniSeek','mixLayerSeek'])bindTimeline($(id),adapter.layerAudio);
    const markerHosts=['seek','fpseek'].map(id=>{const input=$(id);if(!input)return null;const host=doc.createElement('div');host.className='sasa-book-markers';input.parentNode.appendChild(host);return host;}).filter(Boolean);
    function renderMarkers(){const w=work(),dur=audio.duration,rows=w?listFor(w.id):[];
      for(const host of markerHosts){host.innerHTML=Number.isFinite(dur)&&dur>0?rows.map(b=>{
        const left=Math.max(0,Math.min(100,b.t/dur*100)),width=Math.max(0,Math.min(100-left,(b.end-b.t)/dur*100));
        return (b.end>b.t?'<span class="sasa-book-range" style="left:'+left+'%;width:'+width+'%"></span>':'')+'<button type="button" style="left:'+left+'%" data-seek="'+Number(b.t)+'" aria-label="Bookmark '+esc(b.text||fmt(b.t))+'" title="'+esc(b.text||fmt(b.t))+'"></button>';
      }).join(''):'';
        host.querySelectorAll('button').forEach(button=>button.onclick=e=>{e.stopPropagation();adapter.seek(+button.dataset.seek);});}
      doc.querySelectorAll('.bm-badge').forEach(el=>{el.textContent=rows.length;el.hidden=!rows.length;});
    }
    const transcript=$('transcript'),body=$('trbody');
    if(transcript&&body){
      let row=transcript.querySelector('.trsearch');if(!row){row=doc.createElement('div');row.className='trsearch';body.before(row);}
      row.innerHTML='<input type="search" id="trsearchbox" aria-label="Search Main A transcript" placeholder="Search transcript…"><span id="trsearchcount" role="status"></span><button id="trsearchup" aria-label="Previous match">↑</button><button id="trsearchdown" aria-label="Next match">↓</button><button id="sasa-search-seek" title="Seek to this match">Go</button><button id="sasa-cue-loop" aria-pressed="false" title="Loop current cue (O); Shift-click another cue to extend">Loop cue</button>';
      $('trsearchbox').oninput=()=>{searchQuery=$('trsearchbox').value.trim().toLocaleLowerCase();matchPosition=-1;adapter.transcript?.pauseFollow();applySearch();};
      $('trsearchbox').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();stepMatch(e.shiftKey?-1:1);}};
      $('trsearchup').onclick=()=>stepMatch(-1);$('trsearchdown').onclick=()=>stepMatch(1);
      $('sasa-search-seek').onclick=()=>{const cue=cues()[matches[matchPosition]];if(cue)adapter.seek(cue.t0);};
      $('sasa-cue-loop').onclick=toggleCueLoop;
      body.addEventListener('click',extendFromClick,true);
      if(adapter.transcript)unsubscribeTranscript=adapter.transcript.subscribe(decorateTranscript);
      else {transcriptObserver=new MutationObserver(()=>decorateTranscript());transcriptObserver.observe(body,{childList:true});}
    }
    function extendFromClick(event){const row=event.target.closest('.trcue');if(event.shiftKey&&loop&&row){event.preventDefault();event.stopImmediatePropagation();extendCueLoop(+row.dataset.i);}}
    function decorateTranscript(){if(!body)return;
      body.querySelectorAll('.trcue').forEach(row=>{const index=+row.dataset.i,c=cues()[index]||{},hit=!!searchQuery&&[c.ja,c.en,c.ko,c.text].some(text=>String(text||'').toLocaleLowerCase().includes(searchQuery));
        row.classList.toggle('trhit',hit);row.classList.toggle('trcur',index===matches[matchPosition]);
        row.classList.toggle('loop',!!loop&&index>=loop.cues[0]&&index<=loop.cues[1]);});
    }
    function applySearch(scroll=true){if(!body)return;const dataChanged=matchedCues!==cues();
      if(matchedCues!==cues()||matchedQuery!==searchQuery){matchedCues=cues();matchedQuery=searchQuery;matches=root.SasaTranscriptWindow.findMatches(matchedCues,searchQuery);}
      if(matches.length&&(matchPosition<0||matchPosition>=matches.length))matchPosition=0;
      if(!matches.length)matchPosition=-1;
      $('trsearchcount').textContent=searchQuery?(matches.length?(matchPosition+1)+'/'+matches.length:'0/0'):'';
      $('sasa-search-seek').disabled=matchPosition<0;
      if(scroll&&matchPosition>=0)adapter.transcript?.reveal(matches[matchPosition]);decorateTranscript();
      if(scroll&&!adapter.transcript)body.querySelector('.trcue[data-i="'+matches[matchPosition]+'"]')?.scrollIntoView({block:'center'});
      if(dataChanged&&reading.open)renderReading();
    }
    function stepMatch(direction){if(!matches.length)return;matchPosition=(matchPosition+direction+matches.length)%matches.length;applySearch();}
    function setLoop(next){loop=next;if(adapter.loopChanged)adapter.loopChanged(loop);
      if($('sasa-cue-loop')){$('sasa-cue-loop').setAttribute('aria-pressed',String(!!loop));$('sasa-cue-loop').textContent=loop?'Loop off':'Loop cue';}
      if($('fploop'))$('fploop').classList.toggle('on',!!loop);
      decorateTranscript();
    }
    function cueBounds(a,b){const list=cues(),lo=Math.min(a,b),hi=Math.max(a,b);if(!list[lo]||!list[hi])return null;
      const end=list[hi].t1||list[hi+1]?.t0||(Number.isFinite(audio.duration)?audio.duration:0);if(!(end>list[lo].t0))return null;
      return {workId:work()?.id,t0:list[lo].t0,t1:end,cues:[lo,hi]};
    }
    function toggleCueLoop(){if(loop){setLoop(null);return;}const index=currentCue(),next=cueBounds(index,index);if(!next){feedback('Choose a transcript cue before looping.');return;}setLoop(next);}
    function extendCueLoop(index){if(loop)setLoop(cueBounds(loop.cues[0],index));}
    function renderReading(){if(!reading.open)return;const list=cues(),index=Math.max(0,currentCue());
      reading.querySelectorAll('[data-language]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.language===readLanguage)));
      if(index!==readIndex||readWork!==work()?.id||readCues!==list){readIndex=index;readWork=work()?.id;readCues=list;
        $('sasa-reading-lines').innerHTML=list.length?[-2,-1,0,1,2].map(offset=>index+offset).filter(i=>i>=0&&i<list.length).map(i=>{const c=list[i];let text='';
          if(['ja','both','blurred'].includes(readLanguage))text+='<span class="sasa-reading-ja">'+esc(c.ja||c.text||'').replace(/\n/g,'<br>')+'</span>';
          if(['en','both','blurred'].includes(readLanguage))text+='<span class="sasa-reading-en'+(readLanguage==='blurred'&&!readReveal?' blurred':'')+'">'+esc(c.en||'').replace(/\n/g,'<br>')+'</span>';
          if(readLanguage==='ko')text+='<span>'+esc(c.ko||'No Korean line').replace(/\n/g,'<br>')+'</span>';
          return '<button class="sasa-reading-line'+(i===index?' current':'')+'" data-cue="'+i+'">'+text+'</button>';
        }).join(''):'<p>No transcript for this work yet.</p>';
        $('sasa-reading-lines').querySelectorAll('[data-cue]').forEach(button=>button.onclick=e=>{if(e.target.closest('.blurred')){readReveal=true;readIndex=-2;renderReading();return;}adapter.seek(list[+button.dataset.cue].t0);});
      }
      const cue=list[index],next=list[index+1],line=reading.querySelector('[data-cue="'+index+'"]');line?.classList.toggle('current',currentCue()<0||root.SasaTranscriptWindow.activeCueAt(list,audio.currentTime)>=0);if(cue&&line)line.style.setProperty('--read-progress',Math.max(0,Math.min(100,(audio.currentTime-cue.t0)/Math.max(.5,(cue.t1||next?.t0||cue.t0+8)-cue.t0)*100))+'%');
    }
    function renderBedside(){if(!bedside.open)return;$('sasa-bed-title').textContent=title(work());$('sasa-bed-time').textContent=fmt(audio.currentTime)+' / '+fmt(audio.duration||0);$('sasa-bed-toggle').textContent=audio.paused?'▶':'❚❚';$('sasa-bed-toggle').setAttribute('aria-label',(audio.paused?'Play':'Pause')+' Main A');}
    function loadProducts(){if(products)return Promise.resolve(products);if(productRequest)return productRequest;
      productRequest=fetch('/dlsite.json',{cache:'no-store'}).then(r=>{if(!r.ok)throw Error();return r.json();}).then(data=>products=Array.isArray(data)?data:data.products||[]).finally(()=>{productRequest=null;});return productRequest;
    }
    async function gallerySet(w){
      const id=String(w?.id||'').replace(/\\/g,'/'),d=await fetch('/gallery.json',{cache:'no-store'}).then(r=>r.ok?r.json():null).catch(()=>null);
      return (d?.index?.sets||[]).filter(s=>id.startsWith(s.prefix+'/')).sort((a,b)=>b.prefix.length-a.prefix.length)[0];
    }
    async function openGallery(product,revision=++openRevision){try{if(!product){const id=work()?.id;await loadProducts();if(id!==work()?.id||revision!==openRevision)return;product=productFor(work(),products);}if(!product){
        const set=adapter.openPage&&await gallerySet(work());if(revision!==openRevision)return;
        if(!set){feedback('No companion images or scripts for this work.');return;}
        for(const d of dialogs.values())if(d.open)d.close();
        adapter.openPage('/gallery#set='+set.id);return;
      }
      galleryProduct=product;galleryTab=(product.images||[]).length?'images':'scripts';renderGallery();show('gallery');
    }catch(e){feedback('Companion gallery could not be loaded. Try again.');}}
    function renderGallery(){if(!galleryProduct)return;$('sasa-gallery-title').textContent=galleryProduct.title||'Companion files';
      $('sasa-gallery-tabs').innerHTML=['images','scripts'].map(tab=>'<button data-gallery-tab="'+tab+'" aria-pressed="'+(tab===galleryTab)+'">'+(tab==='images'?'Images':'Scripts')+' ('+(galleryProduct[tab]||[]).length+')</button>').join('');
      $('sasa-gallery-tabs').querySelectorAll('button').forEach(button=>button.onclick=()=>{galleryTab=button.dataset.galleryTab;renderGallery();});
      const content=$('sasa-gallery-body');if(galleryTab==='images'){content.innerHTML='<div class="sasa-gallery-grid">'+(galleryProduct.images||[]).map((path,i)=>'<button data-image="'+i+'" aria-label="Open companion image '+(i+1)+'"><img loading="lazy" src="/dlimg?id='+encodeURIComponent(path)+'" alt="Companion artwork '+(i+1)+'"></button>').join('')+'</div>';
        content.querySelectorAll('[data-image]').forEach(button=>button.onclick=()=>showImage(+button.dataset.image));
      }else content.innerHTML=(galleryProduct.scripts||[]).map(s=>'<section><h3>'+esc(s.name||'Script')+'</h3><pre>'+esc(s.text||'')+'</pre></section>').join('')||'<p>No scripts available.</p>';
    }
    function showImage(index){const images=galleryProduct?.images||[];if(!images.length)return;galleryIndex=(index+images.length)%images.length;$('sasa-image-content').src='/dlimg?id='+encodeURIComponent(images[galleryIndex]);show('image');}
    function open(name='tools'){
      const revision=++openRevision;
      if(name==='hub')name='tools';
      if(name==='search'){for(const d of dialogs.values())if(d.open)d.close();adapter.openTranscript();$('trsearchbox')?.focus();return;}
      if(name==='gallery'){openGallery(null,revision);return;}
      if(name==='tools')$('sasa-classic-link').href=adapter.classicURL();
      if(['bookmarks','reading','bedside','eq'].includes(name)&&!work()){adapter.notice('Play a track first.');return;}
      show(name);
      if(name==='bookmarks'){renderBookmarks();loadBookmarks();}
      if(name==='reading'){readIndex=-2;renderReading();}
      if(name==='bedside')renderBedside();
      if(name==='eq')renderEQ();
      if(name==='radio')renderRadio();
    }
    function changed(){renderRadio();renderMarkers();if(bmDialog.open)renderBookmarks();if(reading.open)renderReading();if(bedside.open)renderBedside();}
    audio.addEventListener('loadedmetadata',()=>{loadBookmarks();renderMarkers();});
    function resetTranscript(){setLoop(null);searchQuery='';matches=[];matchPosition=-1;matchedCues=null;matchedQuery=null;readIndex=-2;readCues=null;
      if($('trsearchbox'))$('trsearchbox').value='';applySearch(false);if(reading.open)renderReading();else $('sasa-reading-lines').replaceChildren();}
    audio.addEventListener('loadstart',()=>{resetTranscript();changed();});
    for(const event of ['timeupdate','play','pause','seeked'])audio.addEventListener(event,()=>{if(event==='timeupdate'&&loop){if(loop.workId!==work()?.id)setLoop(null);else if(audio.currentTime>=loop.t1)adapter.seek(loop.t0);}renderReading();renderBedside();});
    doc.addEventListener('keydown',e=>{if(viewer.open&&['ArrowLeft','ArrowRight'].includes(e.code)){e.preventDefault();showImage(galleryIndex+(e.code==='ArrowLeft'?-1:1));}});
    return {open,openGallery,changed,addBookmark,renderMarkers,applySearch,resetTranscript,toggleCueLoop,extendCueLoop,getCueLoop:()=>loop,searching:()=>!!searchQuery,active:()=>[...dialogs.values()].some(d=>d.open),
      disposeTranscript(){transcriptObserver?.disconnect();unsubscribeTranscript?.();body?.removeEventListener('click',extendFromClick,true);matchedCues=null;readCues=null;matches=[];},
      close(){openRevision++;for(const d of dialogs.values())if(d.open)d.close();},loadProducts,
      async galleryByKey(key){const revision=++openRevision,rows=await loadProducts();if(revision!==openRevision)return;const p=rows.find(p=>p.jacket===key||(p.circle+'/'+p.title)===key);if(p)openGallery(p,revision);else adapter.notice('Companion gallery not found.');}};
  }
  root.SasaPlayerTools={mount,productFor};
})(typeof window==='undefined'?globalThis:window);
