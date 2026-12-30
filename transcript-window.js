/* A complete transcript stays searchable in data; only an open, bounded cue page has DOM.
 * The controller never loads audio, changes a playlist, or truncates subtitle data. */
(function(root){
  'use strict';
  const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const show=value=>esc(value).replace(/\n/g,'<br>');
  function cueIndexAt(cues,time){let lo=0,hi=cues.length-1,index=-1;while(lo<=hi){const mid=(lo+hi)>>1;if(cues[mid].t0<=time){index=mid;lo=mid+1;}else hi=mid-1;}return index;}
  // The line to light up: none once its time is over (1 s of slack so short pauses don't blink).
  function activeCueAt(cues,time){const i=cueIndexAt(cues,time),end=i<0?NaN:Number(cues[i].t1);return end>0&&time>end+1?-1:i;}
  function findMatches(cues,query){query=String(query||'').trim().toLocaleLowerCase();const found=[];if(!query)return found;
    for(let i=0;i<cues.length;i++)if(['ja','zh','en','ko','text'].some(key=>String(cues[i][key]||'').toLocaleLowerCase().includes(query)))found.push(i);return found;}
  function coverageGap(cues){
    let enEnd=null,jaEnd=null,zhEnd=null;
    for(let i=cues.length-1;i>=0;i--){
      const c=cues[i];
      if(enEnd===null&&c.en&&c.en!=='*…*')enEnd=c.t1;
      if(jaEnd===null&&c.ja)jaEnd=c.t1;
      if(zhEnd===null&&c.zh)zhEnd=c.t1;
      if(enEnd!=null&&jaEnd!=null)break;
    }
    const sourceEnd=jaEnd??zhEnd;
    if(enEnd==null||sourceEnd==null||sourceEnd-enEnd<=120||sourceEnd<=enEnd*1.1)return '';
    const minutes=s=>Math.floor(s/60).toString().padStart(2,'0')+':'+String(Math.floor(s%60)).padStart(2,'0');
    return `English ends at ${minutes(enEnd)} · ${jaEnd!=null?'Japanese':'Chinese'} continues to ${minutes(sourceEnd)}`;
  }
  function windowRange(total,page,size=100){const pages=Math.max(1,Math.ceil(total/size));page=Math.max(1,Math.min(pages,Math.floor(Number(page)||1)));const start=(page-1)*size;return {page,pages,start,end:Math.min(total,start+size)};}
  function mount(adapter){
    const body=adapter.body,doc=body.ownerDocument,cues=()=>adapter.cues()||[],size=100,listeners=new Set();
    let open=false,disposed=false,page=1,current=-1,follow=true,message='Not subtitled yet';
    const bar=doc.createElement('div');bar.className='trwindow';bar.hidden=true;
    bar.style.cssText='flex:none;padding:8px 12px;display:none;gap:6px;flex-wrap:wrap;align-items:center;border-bottom:1px solid var(--line,#444);font:11px var(--mono,monospace)';
    bar.innerHTML='<button type="button" data-nav="prev" aria-label="Previous transcript page">←</button><span data-count role="status"></span><button type="button" data-nav="next" aria-label="Next transcript page">→</button><label>Page <input data-page type="number" min="1" aria-label="Transcript page" style="width:4.5em"></label><button type="button" data-jump>Go</button><button type="button" data-current>Current cue</button><button type="button" data-follow aria-pressed="true">Following</button>';
    body.before(bar);
    const $=s=>bar.querySelector(s);
    function controls(){const range=windowRange(cues().length,page,size);page=range.page;
      $('[data-count]').textContent=cues().length?(range.start+1)+'–'+range.end+' / '+cues().length:'0 cues';
      $('[data-page]').value=range.page;$('[data-page]').max=range.pages;
      $('[data-nav="prev"]').disabled=range.page<=1;$('[data-nav="next"]').disabled=range.page>=range.pages;
      $('[data-current]').disabled=current<0;$('[data-follow]').textContent=follow?'Following':'Resume following';$('[data-follow]').setAttribute('aria-pressed',String(follow));return range;}
    function decorate(){body.querySelectorAll('.trcue').forEach(row=>row.classList.toggle('on',+row.dataset.i===current));for(const fn of listeners)fn();}
    function render(){if(disposed)return;const range=controls();if(!open){body.replaceChildren();return;}
      const list=cues();if(!list.length){body.innerHTML='<div class="trnone">'+esc(message)+'</div>';for(const fn of listeners)fn();return;}
      const rows=[];for(let i=range.start;i<range.end;i++)rows.push({kind:'cue',t:list[i].t0,i});
      const lower=range.start?list[range.start].t0:-Infinity,upper=range.end<list.length?list[range.end].t0:Infinity;
      for(const marker of adapter.markers?.()||[])if(marker.t>=lower&&marker.t<upper)rows.push({kind:'marker',...marker});
      rows.sort((a,b)=>a.t-b.t);
      body.innerHTML=rows.map(row=>{if(row.kind==='marker')return '<div class="trtrig" data-t="'+Number(row.t)+'"><span class="tct">'+esc(adapter.format(row.t))+'</span><span class="ttlabel">'+esc(row.label)+'</span></div>';
        const c=list[row.i],source=c.ja||c.zh||c.text,en=c.en==='*…*'?'<div class="tce" style="opacity:.65">line not translated</div>':c.en?'<div class="tce">'+show(c.en)+'</div>':'';
        const zh=c.ja&&c.zh?'<div class="tcz">'+show(c.zh)+'</div>':'';
        return '<div class="trcue" data-i="'+row.i+'" data-t="'+Number(c.t0)+'"><span class="tct">'+esc(adapter.format(c.t0))+'</span><span class="tcb">'+(source?'<div class="tcj">'+show(source)+'</div>':'')+en+zh+(c.ko?'<div class="tck">'+show(c.ko)+'</div>':'')+'</span></div>';
      }).join('');decorate();}
    function pauseFollow(){if(disposed)return;follow=false;controls();}
    function reveal(index,options={}){if(disposed||index<0||index>=cues().length)return;const next=Math.floor(index/size)+1;
      if(options.manual!==false)pauseFollow();if(next!==page){page=next;render();}
      if(open&&options.scroll!==false)body.querySelector('.trcue[data-i="'+index+'"]').scrollIntoView({block:'center',behavior:'auto'});}
    function gotoPage(next){pauseFollow();page=windowRange(cues().length,next,size).page;render();body.scrollTop=0;}
    function currentCue(){if(current>=0)reveal(current,{manual:false});}
    function click(event){const row=event.target.closest('.trcue,.trtrig');if(row&&body.contains(row))adapter.seek(Number(row.dataset.t)||0);}
    function key(event){if(['ArrowUp','ArrowDown','PageUp','PageDown','Home','End',' '].includes(event.key))pauseFollow();}
    function pointer(event){if(event.target===body)pauseFollow();}
    $('[data-nav="prev"]').onclick=()=>gotoPage(page-1);$('[data-nav="next"]').onclick=()=>gotoPage(page+1);
    $('[data-jump]').onclick=()=>gotoPage($('[data-page]').value);$('[data-page]').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();gotoPage(e.target.value);}};
    $('[data-current]').onclick=()=>{pauseFollow();currentCue();};$('[data-follow]').onclick=()=>{follow=true;controls();currentCue();};
    body.tabIndex=0;body.addEventListener('click',click);body.addEventListener('wheel',pauseFollow,{passive:true});body.addEventListener('touchmove',pauseFollow,{passive:true});body.addEventListener('keydown',key);body.addEventListener('pointerdown',pointer);
    return {refresh:render,reveal,pauseFollow,subscribe(fn){listeners.add(fn);return ()=>listeners.delete(fn);},
      reset(text='Loading subtitles…'){page=1;current=-1;follow=true;message=text;render();},
      message(text){message=text;render();},
      setOpen(value){if(disposed)return;open=!!value;bar.hidden=!open;bar.style.display=open?'flex':'none';if(open&&follow&&current>=0)page=Math.floor(current/size)+1;render();if(open&&follow)currentCue();},
      setCurrent(index){if(disposed)return;const changed=index!==current;current=index;if(!open)return;controls();if(changed&&follow&&current>=0)reveal(current,{manual:false});decorate();},
      state:()=>({open,page,current,follow,size,disposed}),
      dispose(){if(disposed)return;disposed=true;open=false;body.replaceChildren();bar.remove();listeners.clear();body.removeEventListener('click',click);body.removeEventListener('wheel',pauseFollow);body.removeEventListener('touchmove',pauseFollow);body.removeEventListener('keydown',key);body.removeEventListener('pointerdown',pointer);}
    };
  }
  root.SasaTranscriptWindow={mount,cueIndexAt,activeCueAt,findMatches,windowRange,coverageGap};
})(typeof window==='undefined'?globalThis:window);
