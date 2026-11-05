/* Saved local candidates and explicit, bounded local sample generation. No canonical writes. */
(function () {
  'use strict';
  if (window.SASA_REDIRECTING) return;
  const $ = id => document.getElementById(id);
  const PAGE = 100, RUN_PAGE = 50, HISTORY_PAGE = 20;
  const roles = ['transcription', 'translation', 'research', 'sound_cues'];
  const labels = {acoustic_transcription:'Transcribed from audio', text_derived:'Derived from text', acoustic_detection:'Detected from audio', text_inference:'Suggested from text'};
  const hints = {transcription:'Use Review English subtitles to judge natural wording. Timing and readability checks cannot confirm what was said in Japanese.', translation:'Read the English subtitles and mark wording that feels awkward, unclear or unnatural. Fluent wording alone does not prove accuracy.', research:'Research claims need their own source checks.', sound_cues:'Audio detections and text suggestions are labeled separately.'};
  const state = {work:'', role:'translation', runs:[], runContext:'', runOffset:0, nextRuns:null, epoch:0, controller:null,
    historyOffset:0, historyNext:null, historyController:null, historySeq:0, saving:false, acceptance:null, positive:new Map(), pendingSeek:null, seekTimer:null,pairScope:'cues'};
  const sides = Object.fromEntries(['A','B'].map(name=>[name,{name,run:null,rows:[],selected:null,offset:0,next:null,controller:null,sourceController:null,seq:0,sourceSeq:0,mode:'cues',outputState:'empty'}]));
  const generation = {work:'',seq:0,controller:null,timer:null,options:null,job:null,busy:false,intent:null,parentRun:null,baseline:null};
  const cleanId = value => String(value||'').replace(/\\/g,'/');
  function element(tag, text, className) { const el=document.createElement(tag); if(text!=null)el.textContent=text; if(className)el.className=className; return el; }
  function status(message, kind='') { $('pageStatus').textContent=message; $('pageStatus').className='status '+kind; }
  function isAbort(error) { return error && error.name==='AbortError'; }
  function time(ms) { const sec=Math.floor(ms/1000); return Math.floor(sec/60)+':'+String(sec%60).padStart(2,'0')+'.'+String(ms%1000).padStart(3,'0'); }
  function date(value) { const d=new Date(value); return Number.isNaN(d.getTime())?'Unknown date':d.toLocaleString(); }
  function passLabel(run) { return ({direct_translation:'Direct translation',revision:'Revision pass',word_aligned_presentation:'Word-aligned layout · original ASR',preprocessing_brief:'Context brief',acoustic_scan:'Audio scan'})[run?.parameters?.operation]||(run?.role==='transcription'?'Transcription pass':'Pass not recorded'); }
  function noDetections(run) { return run?.role==='sound_cues'&&run.evidence_kind==='acoustic_detection'&&run.coverage?.decoded_complete===true&&run.coverage.outcome==='no_detections'&&run.cue_count===0; }
  function coverageLabel(run) {
    const coverage=run?.coverage;if(!coverage)return '';
    return time(coverage.decoded_duration_ms)+' decoded · '+coverage.windows_scored+' windows scored · '+coverage.windows_skipped+' skipped by the silence gate';
  }
  async function api(path, fields, options={}) {
    const url=new URL(path,location.origin), init={cache:'no-store',credentials:'same-origin',signal:options.signal};
    if(options.post){init.method='POST';init.headers={'Content-Type':'application/json','X-Sasayaki-Review':'1'};init.body=JSON.stringify(fields);}
    else Object.entries(fields).forEach(([key,value])=>{if(value!=null)url.searchParams.set(key,String(value));});
    const response=await fetch(url,init);
    if(Number(response.headers.get('Content-Length'))>8388608)throw Error('The response was too large.');
    const reader=response.body?.getReader(); let raw='';
    if(reader){
      const decoder=new TextDecoder('utf-8',{fatal:true});let size=0;
      try{while(true){const part=await reader.read();if(part.done)break;size+=part.value.byteLength;if(size>8388608)throw Error('The response was too large.');raw+=decoder.decode(part.value,{stream:true});}raw+=decoder.decode();}
      catch(error){await reader.cancel().catch(()=>{});throw error;}finally{reader.releaseLock();}
    }else raw=await response.text();
    let data;try{data=JSON.parse(raw);}catch(_){throw Error('The server did not return comparison data.');}
    if(!response.ok||!data.ok)throw Error(data.error||'Comparison request failed.');
    return data.result;
  }
  /* PAIR_REVIEW_BEGIN: explicit scope; no selected-cue fallback to whole runs. */
  function reviewable(side) {
    return side.outputState==='ready'&&side.run?.status==='completed'&&side.run.role===state.role&&
      (!side.run.work_id||cleanId(side.run.work_id)===state.work);
  }
  function pairReady() {
    return !state.saving&&reviewable(sides.A)&&reviewable(sides.B)&&sides.A.run.run_id!==sides.B.run.run_id&&
      (state.pairScope==='whole'||state.pairScope==='cues'&&!!sides.A.selected&&!!sides.B.selected);
  }
  function pairKey() { return [state.work,state.role,state.pairScope,sides.A.run?.run_id,sides.B.run?.run_id,
    state.pairScope==='cues'?sides.A.selected?.cue_id:'',state.pairScope==='cues'?sides.B.selected?.cue_id:''].join('|'); }
  function clearPairNote() { $('pairNote').value=''; }
  function savedScope(run) {
    const sample=run?.parameters?.selection;
    return sample&&!sample.full_source?'saved sample only · cues '+sample.start_ordinal+'–'+(sample.start_ordinal+sample.cue_count-1)+' of '+sample.source_total_cues:'entire saved run';
  }
  function runIdentity(run,id) { return (run?.engine?.model_id||'Model unavailable')+' · run '+id; }
  function pairReviewPayload(verdict) {
    if(!pairReady())return null;
    const note=$('pairNote').value.trim();if(note.length>2048)return null;
    const payload={kind:'comparison',run_id:sides.A.run.run_id,other_run_id:sides.B.run.run_id,verdict};
    if(state.pairScope==='cues'){payload.cue_id=sides.A.selected.cue_id;payload.other_cue_id=sides.B.selected.cue_id;}
    if(note)payload.note=note;return payload;
  }
  /* PAIR_REVIEW_END */
  function stopSide(side) { side.seq++;side.sourceSeq++;side.controller?.abort();side.sourceController?.abort();side.controller=null;side.sourceController=null;side.rows=[];side.selected=null;side.next=null;side.outputState='empty';if(state.pairScope==='cues')clearPairNote(); }
  function buttons() {
    for(const side of Object.values(sides)){
      const completed=reviewable(side)&&!state.saving,hasCue=!!side.selected&&completed;
      document.querySelectorAll('.cue-actions[data-side="'+side.name+'"] button').forEach(b=>b.disabled=!hasCue);
      document.querySelectorAll('.whole-actions[data-side="'+side.name+'"] button').forEach(b=>b.disabled=!completed);
      $('note'+side.name).disabled=!hasCue;$('correction'+side.name).disabled=!hasCue;
      $('accept'+side.name).disabled=!(completed&&state.positive.has(side.run.run_id));
      $('revise'+side.name).disabled=!revisionSelection(side.run)||generationBusy();
      $('revise'+side.name).parentElement.hidden=state.role!=='translation';
      $('revise'+side.name).title=revisionSelection(side.run)?'Use this exact source sample as the revision draft.':'Requires a completed English translation sample with its source language and range recorded (up to 60 cues).';
    }
    const pair=pairReady();
    document.querySelectorAll('[data-pair]').forEach(b=>b.disabled=!pair);
    $('pairNote').disabled=!pair;
    $('pairHeading').textContent=state.pairScope==='whole'?'Entire saved runs':'Selected cues';
    $('pairScopeHint').textContent=state.pairScope==='whole'?
      'This comparison includes all saved output, including pages you have not opened. A saved sample is only that sample, not the rest of the work.':
      'Choose one cue on each side. Check timing and meaning; cue numbers alone do not establish a match. Switching pages clears that side’s cue selection.';
    const identities=Object.values(sides).filter(side=>side.run).map(side=>side.name+': '+runIdentity(side.run,side.run.run_id)+
      (state.pairScope==='whole'?' · '+savedScope(side.run):side.selected?' · cue '+side.selected.cue_id:' · no cue selected'));
    let message='';
    if(!sides.A.run||!sides.B.run)message='Choose two saved candidates.';
    else if(sides.A.run.run_id===sides.B.run.run_id)message='Choose two different saved runs.';
    else if(!reviewable(sides.A)||!reviewable(sides.B))message='Load two completed outputs for this work and role before comparing. Retry a failed output load with Refresh.';
    else if(!pair&&state.pairScope==='cues')message='Choose one timed cue on each side, or explicitly choose Entire saved runs for untimed output.';
    $('pairLabel').textContent=identities.concat(message?[message]:[]).join('\n');
  }
  function clearSide(side) {
    stopSide(side);clearPairNote();side.run=null;side.offset=0;
    $('candidate'+side.name).removeAttribute('data-output-mode');
    $('candidate'+side.name).querySelectorAll('.quality-summary').forEach(node=>node.remove());
    for(const name of ['meta','provenance','cues'])$(name+side.name).replaceChildren();
    $('text'+side.name).textContent='';$('text'+side.name).hidden=true;$('cues'+side.name).hidden=false;
    $('pageLabel'+side.name).textContent='No output loaded';$('selection'+side.name).textContent='Select a cue to judge it.';
    $('source'+side.name).textContent='No cue selected.';$('note'+side.name).value='';
    $('previous'+side.name).disabled=true;$('next'+side.name).disabled=true;buttons();
  }
  function metadata(side) {
    const run=side.run, box=$('meta'+side.name);box.replaceChildren();
    for(const value of [run.language||'und',run.status,labels[run.evidence_kind]||run.evidence_kind]){
      box.append(element('span',value,'badge'+(value==='Suggested from text'?' inferred':String(value).includes('audio')?' acoustic':'')));
    }
    box.append(element('span',passLabel(run),'badge'));
    const sample=run.parameters?.selection;
    if(sample&&!sample.full_source)box.append(element('span','Sample · '+sample.cue_count+' / '+sample.source_total_cues+' cues','badge'));
    $('candidate'+side.name).querySelector('.whole-review p').textContent=sample&&!sample.full_source?
      'These buttons judge the saved sample only, not the rest of this work.':
      'These buttons apply to every output in the run, including pages you have not opened.';
    if(noDetections(run))box.append(element('span','No detections','badge acoustic'));
    const quality=run.parameters?.subtitle_quality;
    const qualityBox=element('div','',quality?'quality-summary':'quality-summary pending');
    if(!quality || quality.status==='not_checked')qualityBox.textContent='Readability not checked yet.';
    else {
      const flags=quality.flag_counts&&typeof quality.flag_counts==='object'?Object.entries(quality.flag_counts).filter(([,count])=>Number.isInteger(count)&&count>0):[];
      qualityBox.append(element('strong','Automated subtitle checks'));
      if(typeof quality.profile==='string'&&Number.isInteger(quality.cue_count))qualityBox.append(element('span',quality.profile.replaceAll('_',' ')+' profile · '+quality.cue_count+' cues checked.'));
      qualityBox.append(element('span',quality.flagged_count>0?quality.flagged_count+' cues need a closer look.':quality.flagged_count===0?'No readability flags were recorded.':'Flag total unavailable.'));
      for(const [name,count] of flags)qualityBox.append(element('span',count+' '+name.replaceAll('_',' ')+' flag'+(count===1?'':'s')+'.'));
      qualityBox.append(element('span','These checks do not verify the source speech or translation accuracy.'));
    }
    if(state.role==='transcription'||state.role==='translation')$('candidate'+side.name).insertBefore(qualityBox,$('candidate'+side.name).querySelector('.provenance'));
    const dl=$('provenance'+side.name);dl.replaceChildren();
    const fields={Model:run.engine.model_id,Pass:passLabel(run),Condition:run.parameters.condition||'Not recorded',Runtime:run.engine.runtime,Endpoint:run.engine.endpoint_id||'Not recorded',Revision:run.engine.revision||'Not recorded',Created:date(run.created_at),Run:run.run_id,Output:run.artifact_sha256,Prompt:run.prompt_sha256||'Not recorded / not applicable',Parameters:JSON.stringify(run.parameters,null,2),Inputs:JSON.stringify(run.inputs,null,2),Validation:'Structure only — quality needs your judgment'};
    if(run.coverage)fields['Audio coverage']=coverageLabel(run);
    if(run.evidence_kind==='acoustic_detection')fields['Detection scores']='Relative class scores, not a probability that a sound occurred.';
    Object.entries(fields).forEach(([key,value])=>{dl.append(element('dt',key),element('dd',value));});
  }
  async function chooseRun(side, id) {
    clearSide(side);side.run=state.runs.find(run=>run.run_id===id)||null;
    if(!side.run){$('cues'+side.name).append(element('div','No saved candidate for this role.','empty-output'));buttons();return;}
    metadata(side);buttons();
    if(side.run.status!=='completed'){$('cues'+side.name).append(element('div','This run failed: '+(side.run.failure?.message||'No candidate was produced.'),'empty-output'));return;}
    side.mode=state.role==='research'&&side.run.text_characters>0?'text':'cues';
    const summaryOnly=side.mode==='text'||noDetections(side.run);
    $('candidate'+side.name).dataset.outputMode=summaryOnly?'summary':'cues';
    if(summaryOnly)$('candidate'+side.name).querySelector('.whole-review').open=true;
    await loadPage(side,0);
  }
  async function loadPage(side,offset) {
    if(!side.run)return;
    stopSide(side);side.offset=offset;const seq=side.seq, epoch=state.epoch, rid=side.run.run_id;
    side.controller=new AbortController();side.outputState='loading';const signal=side.controller.signal;
    $('source'+side.name).textContent='No cue selected.';$('note'+side.name).value='';
    $('cues'+side.name).replaceChildren(element('div','Loading saved output…','empty-output'));
    $('text'+side.name).textContent='';$('pageLabel'+side.name).textContent='Loading…';buttons();
    try{
      const textMode=side.mode==='text',limit=textMode?8000:PAGE;
      const page=await api('/ai-outputs/'+(textMode?'text':'cues'),{work_id:state.work,run_id:rid,offset,limit},{signal});
      if(seq!==side.seq||epoch!==state.epoch||rid!==side.run?.run_id)return;
      side.next=page.next_offset;$('previous'+side.name).disabled=offset===0;$('next'+side.name).disabled=side.next==null;
      $('pageLabel'+side.name).textContent=page.total?(offset+1)+'–'+Math.min(offset+limit,page.total)+' / '+page.total+(textMode?' characters':' cues'):'No timed cues';
      $('cues'+side.name).hidden=textMode;$('text'+side.name).hidden=!textMode;
      if(textMode){$('text'+side.name).textContent=page.text;$('selection'+side.name).textContent='Untimed research text. Judge this saved run individually, or compare Entire saved runs below.';}
      else{
        side.rows=page.cues;$('cues'+side.name).replaceChildren();
        if(!page.cues.length)$('cues'+side.name).append(element('div',noDetections(side.run)?'Scan completed with no detections at its recorded settings. '+coverageLabel(side.run)+'. This does not prove the audio contains no relevant sounds.':'No timed cues in this run.','empty-output'));
        for(const cue of page.cues){
          const button=element('button',null,'cue-row');button.type='button';button.dataset.cue=cue.cue_id;button.setAttribute('aria-pressed','false');
          button.append(element('span',cue.cue_id+' · '+time(cue.start_ms)+' — '+time(cue.end_ms),'cue-time'),element('span',cue.text,'cue-copy'));
          button.onclick=()=>selectCue(side,cue);$('cues'+side.name).append(button);
        }
        $('cues'+side.name).scrollTop=0;
        $('selection'+side.name).textContent=noDetections(side.run)?'No timed detections to select. Listen, then judge this scan individually or compare Entire saved runs below.':page.cues.length?'Select a cue to judge it.':'No timed cues to select. Use an entire saved run judgment if you can assess this output.';
        if(noDetections(side.run))$('pageLabel'+side.name).textContent='0 detections · completed scan';
      }
      side.outputState='ready';buttons();
    }catch(error){if(!isAbort(error)&&epoch===state.epoch&&seq===side.seq){side.outputState='error';$('cues'+side.name).hidden=false;$('text'+side.name).hidden=true;$('cues'+side.name).replaceChildren(element('div',error.message,'empty-output'));$('pageLabel'+side.name).textContent='Could not load';status(error.message,'error');buttons();}}
  }
  async function showSource(side,cue) {
    side.sourceController?.abort();side.sourceController=new AbortController();const seq=++side.sourceSeq,epoch=state.epoch;
    const target=$('source'+side.name);
    if(Object.prototype.hasOwnProperty.call(cue,'source_text')){target.textContent=cue.source_text||'The preserved source text is empty.';return;}
    const refs=cue.source_cues||[];
    if(!refs.length){target.textContent='Source text was not saved with this cue. Input hashes are available under provenance.';return;}
    target.textContent='Loading linked source…';
    try{
      // At most four linked cues in the preview. Further links stay in provenance.
      const source=[];
      for(const ref of refs.slice(0,4)){
        const item=await api('/ai-outputs/cue',{work_id:state.work,run_id:ref.run_id,cue_id:ref.cue_id},{signal:side.sourceController.signal});
        source.push(item.cue.cue_id+' · '+time(item.cue.start_ms)+'\n'+item.cue.text);
      }
      if(seq===side.sourceSeq&&epoch===state.epoch)target.textContent=source.join('\n\n')+(refs.length>4?'\n\nMore source links are recorded in this cue.':'');
    }catch(error){if(!isAbort(error)&&seq===side.sourceSeq&&epoch===state.epoch)target.textContent='Linked source could not be loaded: '+error.message;}
  }
  function selectCue(side,cue) {
    side.selected=cue;$('note'+side.name).value='';if(state.pairScope==='cues')clearPairNote();
    $('cues'+side.name).querySelectorAll('.cue-row').forEach(row=>row.setAttribute('aria-pressed',String(row.dataset.cue===cue.cue_id)));
    const area=$('selection'+side.name);area.replaceChildren(element('span','Cue '+cue.cue_id+' selected. '));
    const seek=element('button','Listen here','small');seek.type='button';
    seek.onclick=()=>playAt(cue.start_ms/1000);
    area.append(seek);buttons();showSource(side,cue);
  }
  function post(message){window.top.postMessage({sasa:true,v:1,...message},location.origin);}
  function finishSeek(){
    const pending=state.pendingSeek, now=window.SHELL_NOW;
    if(!pending||pending.work!==state.work||cleanId(now?.id)!==pending.work||!now.dur)return;
    post({type:'intent',op:'seekTo',sec:pending.sec});if(now.paused)post({type:'intent',op:'toggle'});
    clearTimeout(state.seekTimer);state.pendingSeek=null;status('Playing this work at '+time(Math.round(pending.sec*1000))+'.');
  }
  function playAt(sec=0){
    if(!state.work||state.work.startsWith('remote:')){status('This saved source bookmark has no local audio to play.');return;}
    if(!window.SASA_EMBEDDED){status('Open the persistent player to listen while comparing.');return;}
    clearTimeout(state.seekTimer);state.pendingSeek={work:state.work,sec};
    if(cleanId(window.SHELL_NOW?.id)===state.work&&window.SHELL_NOW.dur)finishSeek();
    else{
      post({type:'play',id:state.work,queueIds:[state.work],realm:window.SASA_REALM||'core'});
      status('Opening this work in the existing player…');
      state.seekTimer=setTimeout(()=>{state.pendingSeek=null;status('The player could not open this work. It may not have local audio.','error');},8000);
    }
  }
  document.addEventListener('sasa:now',finishSeek);
  async function loadRuns(offset=0, preferred={}) {
    const context=state.work+'|'+state.role;
    const previous=state.runContext===context?{A:sides.A.run?.run_id,B:sides.B.run?.run_id}:{};
    const wanted={...previous,...preferred};state.runContext=context;
    const epoch=++state.epoch;state.controller?.abort();state.controller=new AbortController();
    const work=state.work,role=state.role,signal=state.controller.signal;
    state.historyController?.abort();state.positive.clear();state.runOffset=offset;state.runs=[];
    for(const side of Object.values(sides)){clearSide(side);$('run'+side.name).replaceChildren(element('option','Loading…'));}
    if(!state.work){status('Choose a work to see its saved runs.');return;}
    status('Loading saved '+state.role.replace('_',' ')+' runs…');
    try{
      const page=await api('/ai-outputs/runs',{work_id:work,role,offset,limit:RUN_PAGE},{signal});
      if(epoch!==state.epoch)return;
      const extra=[];
      for(const id of new Set(Object.values(wanted).filter(Boolean))){
        if(page.runs.some(run=>run.run_id===id))continue;
        if(epoch!==state.epoch)return;
        try{const run=await api('/ai-outputs/run',{work_id:work,run_id:id},{signal});if(run.role===role)extra.push(run);}catch(error){if(isAbort(error))throw error;}
      }
      if(epoch!==state.epoch)return;
      state.runs=[...page.runs,...extra];state.nextRuns=page.next_offset;
      generationParents();
      $('runsPrevious').disabled=offset===0;$('runsNext').disabled=state.nextRuns==null;
      $('runSummary').textContent=page.runs.length?(offset+1)+'–'+(offset+page.runs.length)+' saved runs':'No saved runs for this role';
      for(const side of Object.values(sides)){
        const select=$('run'+side.name);select.replaceChildren();
        const empty=element('option',page.runs.length?'Choose a candidate':'No saved runs');empty.value='';select.append(empty);
        for(const run of state.runs){const option=element('option',run.engine.model_id+' · '+passLabel(run)+' · '+run.engine.runtime+' · '+run.run_id.slice(0,8));option.value=run.run_id;select.append(option);}
        const explicit=Object.prototype.hasOwnProperty.call(preferred,side.name),id=wanted[side.name];
        select.value=state.runs.some(run=>run.run_id===id)?id:explicit?'':page.runs[side.name==='A'?0:1]?.run_id||'';
      }
      status(page.runs.length?'Review the saved output, choose a comparison scope, then record your judgment.':'No candidates yet. Local workers can save separate variants here.');
      await Promise.all([chooseRun(sides.A,$('runA').value),chooseRun(sides.B,$('runB').value),loadHistory(0)]);
      if(epoch===state.epoch&&preferred.B&&!state.runs.some(run=>run.run_id===preferred.B))status('The saved result is open, but its chosen baseline could not be loaded.','error');
    }catch(error){if(!isAbort(error)&&epoch===state.epoch){status(error.message,'error');$('runSummary').textContent='Saved runs could not be loaded';}}
  }
  async function saveReview(payload, message) {
    if(state.saving)return null;
    const epoch=state.epoch,work=state.work;state.saving=true;buttons();status('Saving your judgment…');
    try{
      const event=await api('/ai-outputs/review',{work_id:work,...payload},{post:true});
      if(epoch===state.epoch){
        if(event.kind==='assessment'&&!event.cue_id){if(event.verdict==='correct')state.positive.set(event.run_id,event);else state.positive.delete(event.run_id);}
        status(message+' Saved as a new history entry.','success');await loadHistory(0);
      }
      return event;
    }catch(error){if(epoch===state.epoch)status('Not saved: '+error.message,'error');return null;}
    finally{state.saving=false;buttons();}
  }
  async function assess(side, verdict, whole=false, correction=false) {
    if(!reviewable(side)||(!whole&&!side.selected))return;
    const payload={kind:'assessment',run_id:side.run.run_id,verdict};
    if(!whole){payload.cue_id=side.selected.cue_id;const note=$('note'+side.name).value.trim();if(correction){if(!note){status('Write a correction before saving it.');return;}payload.correction=note;}else if(note)payload.note=note;}
    await saveReview(payload,whole?'Whole-run judgment recorded.':'Cue judgment recorded.');
  }
  async function loadHistory(offset=0) {
    if(!state.work)return;
    const seq=++state.historySeq,epoch=state.epoch;state.historyController?.abort();state.historyController=new AbortController();
    const signal=state.historyController.signal;
    try{
      const page=await api('/ai-outputs/history',{work_id:state.work,offset,limit:HISTORY_PAGE},{signal});
      if(seq!==state.historySeq||epoch!==state.epoch)return;
      // History is bounded to 20 events. Resolve missing identities with at most
      // four concurrent metadata reads; never load cue/text bodies for history.
      const runInfo=new Map(state.runs.map(run=>[run.run_id,run]));
      const missing=[...new Set(page.events.flatMap(event=>[event.run_id,event.other_run_id]).filter(Boolean))].filter(id=>!runInfo.has(id));
      let cursor=0;
      await Promise.all(Array.from({length:Math.min(4,missing.length)},async()=>{
        while(cursor<missing.length){const id=missing[cursor++];if(signal.aborted)return;
          try{runInfo.set(id,await api('/ai-outputs/run',{work_id:state.work,run_id:id},{signal}));}
          catch(error){if(isAbort(error))return;}
        }
      }));
      if(seq!==state.historySeq||epoch!==state.epoch)return;
      if(offset===0)state.positive.clear();
      state.historyOffset=offset;state.historyNext=page.next_offset;$('historyPrevious').disabled=!offset;$('historyNext').disabled=page.next_offset==null;
      const list=$('historyList');list.replaceChildren();
      if(!page.events.length)list.append(element('li','No judgments yet. Your original candidates remain untouched.'));
      const seen=new Set();
      for(const event of page.events){
        const li=element('li');li.append(element('span',date(event.created_at),'history-time'));
        const compared=event.kind==='comparison',run=runInfo.get(event.run_id),other=runInfo.get(event.other_run_id);
        let text=(compared?'Comparison':'Assessment')+' · '+event.verdict.replaceAll('_',' ')+' · '+(event.cue_id?'Selected cues':compared?'Entire saved runs':'Entire saved run');
        if(run?.role)text+=' · '+run.role.replaceAll('_',' ');
        text+='\n'+(compared?'A: ':'')+runIdentity(run,event.run_id)+(event.cue_id?' · cue '+event.cue_id:' · '+(run?savedScope(run):'saved scope metadata unavailable'));
        if(event.other_run_id)text+='\nB: '+runIdentity(other,event.other_run_id)+(event.other_cue_id?' · cue '+event.other_cue_id:' · '+(other?savedScope(other):'saved scope metadata unavailable'));
        if(event.correction)text+='\nCorrection: '+event.correction;if(event.note)text+='\n'+event.note;
        if(event.supersedes)text+='\nRevises an earlier judgment.';li.append(element('span',text));list.append(li);
        if(offset===0&&event.kind==='assessment'&&!event.cue_id&&!seen.has(event.run_id)){
          seen.add(event.run_id);if(event.verdict==='correct')state.positive.set(event.run_id,event);else state.positive.delete(event.run_id);
        }
      }
      buttons();
    }catch(error){if(!isAbort(error)&&epoch===state.epoch&&seq===state.historySeq)$('historyList').replaceChildren(element('li','History could not be loaded: '+error.message));}
  }
  function beginAcceptance(side) {
    const review=state.positive.get(side.run?.run_id);if(!review||!reviewable(side))return;
    state.acceptance={work:state.work,run:side.run,review,epoch:state.epoch};$('acceptConfirm').checked=false;$('acceptSubmit').disabled=true;
    $('acceptSummary').textContent=side.run.engine.model_id+' · '+side.run.run_id.slice(0,8);$('acceptDialog').showModal();
  }
  function generationMessage(message,kind='') {
    $('generationStatus').textContent=message;$('generationStatus').className='status '+kind;
  }
  function generationBusy() { return generation.busy||['queued','running'].includes(generation.job?.state); }
  function generationChoice() {
    const value=$('generationModel').value,options=generation.options;if(!options)return null;
    if(value.startsWith('profile:')){const profile=(options.profiles||[]).find(item=>item.id===value.slice(8));return profile&&profile.usable!==false?{model:profile.model,profile_id:profile.id}:null;}
    return (options.models||[]).some(item=>item.id===value)?{model:value}:null;
  }
  function revisionSelection(run) {
    if(state.role!=='translation'||run?.status!=='completed'||run.language!=='en')return null;
    const language=run.parameters?.source_language,sample=run.parameters?.selection;
    if(!['ja','zh','ko'].includes(language))return null;
    const start=sample?.start_ordinal||1,count=sample?.cue_count||run.cue_count,total=sample?.source_total_cues||run.cue_count;
    if(!Number.isInteger(start)||!Number.isInteger(count)||!Number.isInteger(total)||start<1||count<1||count>60||start+count-1>total)return null;
    return {language,start,count,total};
  }
  function generationButtons() {
    const busy=generationBusy(),ready=!!generation.options;
    for(const id of ['generationModel','generationStart','generationCount'])$(id).disabled=!ready||busy;
    $('generationLanguage').disabled=busy;
    $('generationParent').disabled=!ready||busy;
    $('generationCheck').disabled=generation.busy||!state.work;
    $('generationSubmit').disabled=!ready||busy||!generationChoice();
    $('generationResume').disabled=busy||(generation.job?.requires_retry_confirmation&&!$('generationRetryConfirm').checked);
    $('generationRefresh').disabled=generation.busy;
    for(const side of Object.values(sides))$('revise'+side.name).disabled=busy||!revisionSelection(side.run);
  }
  function generationParents() {
    const select=$('generationParent'),previous=select.value,options=generation.options;
    const direct=element('option','Translate directly from the source');direct.value='';select.replaceChildren(direct);
    if(!options||state.role!=='translation')return;
    const first=Number($('generationStart').value),count=Number($('generationCount').value);
    const candidates=state.runs.slice();if(generation.parentRun&&!candidates.some(run=>run.run_id===generation.parentRun.run_id))candidates.push(generation.parentRun);
    for(const run of candidates){
      if(run.status!=='completed'||run.language!=='en'||!(run.inputs||[]).some(x=>x.kind==='subtitles'&&x.sha256===options.source_sha256))continue;
      const sample=run.parameters?.selection;
      if(sample?(sample.start_ordinal!==first||sample.cue_count!==count||sample.source_total_cues!==options.source_total_cues):(first!==1||count!==options.source_total_cues))continue;
      const option=element('option','Revise '+run.engine.model_id+' · '+run.run_id.slice(0,8));option.value=run.run_id;select.append(option);
    }
    if(Array.from(select.options).some(x=>x.value===previous))select.value=previous;
  }
  function stopGeneration() {
    generation.seq++;generation.controller?.abort();generation.controller=null;
    clearTimeout(generation.timer);generation.timer=null;generation.busy=false;
  }
  function generationContext() {
    $('generationPanel').hidden=state.role!=='translation';
    if(generation.work===state.work){generationButtons();return;}
    stopGeneration();generation.work=state.work;generation.options=null;generation.job=null;generation.intent=null;generation.parentRun=null;generation.baseline=null;
    $('generationModel').replaceChildren(element('option','Check available choices'));
    $('generationModel').firstChild.value='';$('generationStart').value='1';$('generationCount').value='24';
    $('generationSource').textContent='Choose a work, then check its source subtitles. Output language: English.';
    for(const id of ['generationProgress','generationResume','generationRefresh','generationView','generationRetryLabel'])$(id).hidden=true;
    $('generationRetryConfirm').checked=false;generationMessage('No generation started.');generationButtons();
    if($('generationPanel').open&&state.work&&state.role==='translation')loadGenerationOptions();
  }
  function generationError(error) {
    const messages={SOURCE_CHANGED:'Source subtitles changed. Check the source again before starting.',
      SOURCE_HASH_MISMATCH:'Source subtitles changed. Check the source again before starting.',
      SOURCE_SUBTITLES_UNAVAILABLE:'No source subtitles were found for this language.',
      NO_SOURCE_SUBTITLES:'No source subtitles were found for this language.',
      COMPARISON_BUSY:'Another comparison is running. Wait for it to finish before starting another.',
      JOB_ALREADY_RUNNING:'Another comparison job is running. Check progress before starting another.',
      GENERATION_BUSY:'Another comparison job is running. Try again after it finishes.',
      LOCAL_LITERAL_ENDPOINT_REQUIRED:'Choose a local IP endpoint in Model settings before generating.',
      SAVED_MODEL_REQUIRED:'Save a translation model in Model settings first.',
      MODEL_NOT_CONFIGURED:'This model is no longer saved. Check source & models again.',
      RESUME_SETTINGS_CHANGED:'Model settings changed. This saved job keeps its original settings and cannot continue with the new ones.',
      RESUME_SOURCE_CHANGED:'Source subtitles changed. Start a fresh comparison against the updated source.',
      WORKER_TIME_BUDGET_REACHED:'The run reached its two-minute limit. Saved progress is kept.',
      NAS_LINUX_REQUIRED:'Start comparisons from the NAS app.',
      RETURNED_MODEL_MISMATCH:'The endpoint returned a different model. Check the saved model settings.',
      PROFILE_NOT_FOUND:'This comparison connection was removed. Check source & models again.',
      PROFILE_MODEL_MISMATCH:'The connection’s model changed. Check source & models again.',
      PROFILE_KEY_MISSING:'Configure this connection’s API key on the Sasayaki server before generating.',
      PROFILE_KEY_MISSING_OR_INVALID:'Configure this connection’s API key on the Sasayaki server before generating.',
      PROFILE_ID_RETIRED:'This connection was removed. Check source & models and choose a current connection.',
      REVISION_SOURCE_MISMATCH:'This saved draft no longer matches the current source subtitles. Generate a new baseline first.',
      REVISION_SELECTION_MISMATCH:'Use the same source range as the saved draft when revising it.',
      PRODUCTION_REQUIRES_LINUX:'Start comparisons from the NAS app.',
      UNCERTAIN_REQUEST_REQUIRES_EXPLICIT_RETRY:'The last request has no saved response. Retrying could repeat work.'};
    return messages[error?.message]||error?.message||'The comparison request could not be completed.';
  }
  function showGenerationJob(job) {
    if(job.job_id!==generation.job?.job_id||!job.requires_retry_confirmation)$('generationRetryConfirm').checked=false;
    generation.job=job;clearTimeout(generation.timer);generation.timer=null;
    const selection=job.selection||{},count=selection.cue_count||generation.options?.limits?.default_cues||0;
    const range=selection.start_ordinal?'cues '+selection.start_ordinal+'–'+(selection.start_ordinal+count-1):'the selected cues';
    const total=Number(job.total_batches)||0,done=Number(job.completed_batches)||0;
    $('generationProgress').hidden=!total;$('generationMeter').max=Math.max(1,total);$('generationMeter').value=Math.min(done,total);
    $('generationProgressText').textContent=done+' / '+total+' batches saved';
    $('generationResume').hidden=!job.can_resume;
    $('generationRetryLabel').hidden=!job.requires_retry_confirmation;
    $('generationResume').textContent=job.requires_retry_confirmation?'Retry unfinished request':'Continue sample';
    $('generationView').hidden=job.state!=='completed'||!job.run_id;
    $('generationRefresh').hidden=false;
    const connection=(job.profile_label?job.profile_label+' · ':'')+job.model;
    const messages={queued:'Queued locally: '+connection+' · '+range+'.',running:'Generating with '+connection+' · '+range+'.',
      paused:'Paused · '+connection+'. Saved batches are kept; Continue sample runs the next part.',
      completed:(selection.full_source?'Translation complete':'Sample complete')+' · '+connection+' · '+count+' / '+(selection.source_total_cues||count)+' source cues. Open it below to judge the result.',
      failed:'Generation failed · '+connection+'. '+generationError({message:job.error||'No completed sample was produced.'}),
      interrupted:'Generation stopped · '+connection+'. Saved progress is retained.'+(job.error?' '+generationError({message:job.error}):'')};
    generationMessage(messages[job.state]||'Unknown job state. Check progress again.',job.state==='completed'?'success':['failed','interrupted'].includes(job.state)?'error':'');
    generationButtons();
    if(['queued','running'].includes(job.state)&&!document.hidden){
      const seq=generation.seq;generation.timer=setTimeout(()=>{if(seq===generation.seq)refreshGeneration();},2500);
    }
  }
  async function loadGenerationOptions() {
    if(!state.work||generation.busy)return;
    stopGeneration();const seq=generation.seq,work=state.work;generation.busy=true;generation.controller=new AbortController();
    generationMessage('Checking this work’s source subtitles and saved model choices…');generationButtons();
    try{
      const options=await api('/ai-outputs/jobs/options',{work_id:work,source_language:$('generationLanguage').value},{signal:generation.controller.signal});
      if(seq!==generation.seq||work!==state.work)return;
      generation.options=options;const selected=$('generationModel').value;
      $('generationModel').replaceChildren();
      for(const profile of options.profiles||[]){const option=element('option',profile.label+' · '+profile.model+(profile.usable===false?' · key unavailable':''));option.value='profile:'+profile.id;option.disabled=profile.usable===false;$('generationModel').append(option);}
      for(const model of options.models||[]){const option=element('option','App '+(model.label||'model')+' · '+model.id);option.value=model.id;$('generationModel').append(option);}
      const available=Array.from($('generationModel').options).filter(option=>!option.disabled);
      $('generationModel').value=available.some(option=>option.value===selected)?selected:available.some(option=>option.value===options.default_model)?options.default_model:available[0]?.value||'';
      const maximum=Math.min(60,options.limits?.max_cues||60,options.source_total_cues);
      $('generationStart').max=String(options.source_total_cues);$('generationCount').max=String(maximum);
      $('generationCount').value=String(Math.min(Number($('generationCount').value)||24,maximum));
      generationParents();
      $('generationSource').textContent=options.source_total_cues+' source cues available. Select a sample of up to '+maximum+' cues. Output: English.';
      generation.intent=null;generation.busy=false;
      if(options.latest_job)showGenerationJob(options.latest_job);
      else{generation.job=null;generationMessage('Ready. Choose a model and cue range, then Generate sample.');}
    }catch(error){if(!isAbort(error)&&seq===generation.seq){generation.options=null;generationMessage(generationError(error),'error');}}
    finally{if(seq===generation.seq){generation.busy=false;generationButtons();}}
  }
  async function refreshGeneration() {
    if(!generation.job)return loadGenerationOptions();
    if(generation.busy)return;
    clearTimeout(generation.timer);const seq=generation.seq,work=state.work,job=generation.job.job_id;
    generation.busy=true;generation.controller=new AbortController();generationButtons();
    try{
      const value=await api('/ai-outputs/jobs/status',{work_id:work,job_id:job},{signal:generation.controller.signal});
      if(seq===generation.seq&&work===state.work){generation.busy=false;showGenerationJob(value);}
    }catch(error){if(!isAbort(error)&&seq===generation.seq)generationMessage('Progress could not be checked. '+generationError(error)+' Use Check progress; this does not start another job.','error');}
    finally{if(seq===generation.seq){generation.busy=false;generationButtons();}}
  }
  async function submitGeneration(resume=false) {
    if(generationBusy()||(!resume&&!generation.options))return;
    const seq=generation.seq,work=state.work;
    let payload;
    if(resume){
      if(!generation.job?.can_resume||generation.job.requires_retry_confirmation&&!$('generationRetryConfirm').checked)return;
      payload={work_id:work,job_id:generation.job.job_id,retry_failed:!!$('generationRetryConfirm').checked};
    }else{
      const start=Number($('generationStart').value),count=Number($('generationCount').value),options=generation.options;
      if(!Number.isInteger(start)||!Number.isInteger(count)||start<1||count<1||count>Math.min(60,options.limits?.max_cues||60)||start+count-1>options.source_total_cues){generationMessage('Choose a cue range within the available source subtitles.','error');return;}
      const choice=generationChoice();if(!choice){generationMessage('Choose an available comparison connection or app model.','error');return;}
      const fields={work_id:work,...choice,source_language:options.source_language,target_language:'en',source_sha256:options.source_sha256,cue_start:start,cue_count:count};
      if($('generationParent').value)fields.revise_run=$('generationParent').value;
      generation.baseline=fields.revise_run||sides.B.run?.run_id||sides.A.run?.run_id||null;
      const signature=JSON.stringify(fields);
      if(!generation.intent||generation.intent.signature!==signature){const bytes=crypto.getRandomValues(new Uint8Array(16));generation.intent={signature,payload:{...fields,request_id:Array.from(bytes,x=>x.toString(16).padStart(2,'0')).join('')}};}
      payload=generation.intent.payload;
    }
    $('generationRetryConfirm').checked=false;
    generation.busy=true;generation.controller=new AbortController();generationButtons();generationMessage(resume?'Continuing the saved sample…':'Starting the selected sample…');
    try{
      const job=await api('/ai-outputs/jobs/'+(resume?'resume':'start'),payload,{post:true,signal:generation.controller.signal});
      if(seq===generation.seq&&work===state.work){generation.busy=false;generation.intent=null;$('generationRetryConfirm').checked=false;showGenerationJob(job);}
    }catch(error){if(!isAbort(error)&&seq===generation.seq){generationMessage(generationError(error)+' Check progress before starting again.','error');$('generationRefresh').hidden=false;}}
    finally{if(seq===generation.seq){generation.busy=false;generationButtons();}}
  }
  $('generationPanel').addEventListener('toggle',()=>{if($('generationPanel').open&&!generation.options)loadGenerationOptions();});
  $('generationCheck').onclick=loadGenerationOptions;
  $('generationForm').onsubmit=event=>{event.preventDefault();submitGeneration();};
  $('generationLanguage').onchange=()=>{generation.options=null;generation.intent=null;loadGenerationOptions();};
  $('generationModel').onchange=generationButtons;
  $('generationStart').oninput=generationParents;$('generationCount').oninput=generationParents;
  $('generationResume').onclick=()=>submitGeneration(true);$('generationRefresh').onclick=refreshGeneration;
  $('generationRetryConfirm').onchange=generationButtons;
  $('generationView').onclick=async()=>{const work=state.work,run=generation.job?.run_id;if(!run)return;const baseline=generation.job.revise_run||generation.baseline||sides.B.run?.run_id||sides.A.run?.run_id||null;await loadRuns(0,{A:run,B:baseline===run?null:baseline});if(work===state.work)$('candidateA').scrollIntoView({block:'start'});};
  async function beginRevision(side) {
    const run=side.run,sample=revisionSelection(run),work=state.work;if(!sample||generationBusy())return;
    generation.parentRun=run;generation.baseline=run.run_id;generation.options=null;generation.intent=null;
    $('generationLanguage').value=sample.language;$('generationStart').value=String(sample.start);$('generationCount').value=String(sample.count);$('generationPanel').open=true;
    await loadGenerationOptions();
    if(work!==state.work||!generation.options)return;
    const options=generation.options;
    if(options.source_total_cues!==sample.total||!(run.inputs||[]).some(input=>input.kind==='subtitles'&&input.sha256===options.source_sha256)){
      generationMessage('The current source subtitles differ from this saved draft. Generate a new baseline before revising.','error');return;
    }
    $('generationStart').value=String(sample.start);$('generationCount').value=String(sample.count);generationParents();
    if(!Array.from($('generationParent').options).some(option=>option.value===run.run_id)){generationMessage('This saved draft cannot be revised with the current source range.','error');return;}
    $('generationParent').value=run.run_id;generationMessage('Draft selected: '+run.engine.model_id+'. Choose the connection that should revise this exact sample.');generationButtons();$('generationPanel').scrollIntoView({block:'start'});
  }
  document.addEventListener('visibilitychange',()=>{clearTimeout(generation.timer);if(!document.hidden&&['queued','running'].includes(generation.job?.state))refreshGeneration();});
  function chooseWork(value, updateURL=true) {
    clearTimeout(state.seekTimer);state.pendingSeek=null;
    state.pairScope=['research','sound_cues'].includes(state.role)?'whole':'cues';$('pairScope').value=state.pairScope;clearPairNote();
    state.work=value.trim()?cleanId(value):'';$('workId').value=state.work;
    generationContext();
    $('playThisWork').disabled=!state.work||state.work.startsWith('remote:');
    if(updateURL){const url=new URL(location.href);if(state.work)url.searchParams.set('work_id',state.work);else url.searchParams.delete('work_id');url.searchParams.set('role',state.role);history.replaceState(null,'',url.pathname+url.search);}
    loadRuns(0);
  }
  $('workForm').addEventListener('submit',e=>{e.preventDefault();chooseWork($('workId').value);});
  $('playThisWork').onclick=()=>playAt(0);
  document.querySelectorAll('[data-role]').forEach(button=>button.onclick=()=>{
    state.role=button.dataset.role;document.querySelectorAll('[data-role]').forEach(b=>b.setAttribute('aria-pressed',String(b===button)));$('roleHint').textContent=hints[state.role];chooseWork(state.work);
  });
  for(const side of Object.values(sides)){
    $('run'+side.name).onchange=()=>chooseRun(side,$('run'+side.name).value);
    $('previous'+side.name).onclick=()=>loadPage(side,Math.max(0,side.offset-(side.mode==='text'?8000:PAGE)));
    $('next'+side.name).onclick=()=>{if(side.next!=null)loadPage(side,side.next);};
    document.querySelectorAll('.cue-actions[data-side="'+side.name+'"] [data-assessment]').forEach(button=>button.onclick=()=>assess(side,button.dataset.assessment));
    document.querySelectorAll('.whole-actions[data-side="'+side.name+'"] [data-whole]').forEach(button=>button.onclick=()=>assess(side,button.dataset.whole,true));
    $('correction'+side.name).onclick=()=>assess(side,'incorrect',false,true);$('accept'+side.name).onclick=()=>beginAcceptance(side);
    $('revise'+side.name).onclick=()=>beginRevision(side);
  }
  $('pairScope').onchange=()=>{state.pairScope=$('pairScope').value;clearPairNote();buttons();};
  document.querySelectorAll('[data-pair]').forEach(button=>button.onclick=async()=>{
    const payload=pairReviewPayload(button.dataset.pair);if(!payload){if($('pairNote').value.trim().length>2048)status('Keep the pair note to 2,048 characters or fewer.','error');return;}
    const key=pairKey(),note=$('pairNote').value;
    const event=await saveReview(payload,state.pairScope==='whole'?'Entire saved runs compared.':'Selected cues compared.');
    if(event&&pairKey()===key&&$('pairNote').value===note)clearPairNote();
  });
  $('acceptConfirm').onchange=()=>{$('acceptSubmit').disabled=!$('acceptConfirm').checked;};
  $('acceptSubmit').onclick=async()=>{
    const selection=state.acceptance;if(!selection||!$('acceptConfirm').checked||selection.epoch!==state.epoch)return;
    $('acceptSubmit').disabled=true;
    try{
      const receipt=await api('/ai-outputs/acceptance',{work_id:selection.work,run_id:selection.run.run_id,review_id:selection.review.review_id,expected_artifact_sha256:selection.run.artifact_sha256,confirm:true},{post:true});
      if(selection.epoch===state.epoch)status('Acceptance receipt '+receipt.acceptance_id.slice(0,8)+' saved. Served subtitles are unchanged.','success');$('acceptDialog').close();
    }catch(error){status('Acceptance not saved: '+error.message,'error');$('acceptSubmit').disabled=false;}
  };
  $('runsPrevious').onclick=()=>loadRuns(Math.max(0,state.runOffset-RUN_PAGE));$('runsNext').onclick=()=>{if(state.nextRuns!=null)loadRuns(state.nextRuns);};
  $('refreshRuns').onclick=()=>loadRuns(0);$('refreshHistory').onclick=()=>loadHistory(0);
  $('historyPrevious').onclick=()=>loadHistory(Math.max(0,state.historyOffset-HISTORY_PAGE));$('historyNext').onclick=()=>{if(state.historyNext!=null)loadHistory(state.historyNext);};
  window.addEventListener('pagehide',()=>{state.epoch++;clearTimeout(state.seekTimer);state.pendingSeek=null;state.controller?.abort();state.historyController?.abort();Object.values(sides).forEach(stopSide);stopGeneration();});
  window.addEventListener('pageshow',e=>{if(e.persisted){loadRuns(state.runOffset);if(generation.job)refreshGeneration();}});
  const url=new URL(location.href);state.role=roles.includes(url.searchParams.get('role'))?url.searchParams.get('role'):'translation';
  document.querySelectorAll('[data-role]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.role===state.role)));$('roleHint').textContent=hints[state.role];
  $('backLibrary').href='/library?realm='+encodeURIComponent(window.SASA_REALM||'core');
  // Keep the initial URL unchanged until realm.js completes the shell hello.
  // Rewriting it here would disagree with the shell's pending navigation target.
  chooseWork(url.searchParams.get('work_id')||'',false);
})();
