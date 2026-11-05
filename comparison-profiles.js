/* Owner-managed comparison connections. Credentials stay in the server environment. */
(function () {
  'use strict';
  if (window.SASA_REDIRECTING) return;
  const $ = id => document.getElementById(id);
  if (!$('comparisonProfilesList')) return;
  const MAX = 8, state = {profiles:[], saved:new Map(), revision:null, ready:false, busy:false, dirty:false, choices:new Map(), messages:new Map()};
  function el(tag, text, className) { const node=document.createElement(tag);if(text!=null)node.textContent=text;if(className)node.className=className;return node; }
  function stored(profile) { return {id:profile.id,label:profile.label,endpoint:profile.endpoint,model:profile.model,auth:profile.auth}; }
  function message(text, kind='') { $('comparisonProfilesStatus').textContent=text;$('comparisonProfilesStatus').className='hint connection-message '+kind; }
  function errorText(error) {
    const code=error?.code||'';
    if (/REVISION|STALE|CONFLICT/.test(code)) return 'The saved connections changed elsewhere. Your edits are still here. Reload saved connections to review the latest version before saving again.';
    if (/KEY|AUTH/.test(code)) return 'This connection needs its API key configured on the Sasayaki server. You can still enter a model ID manually.';
    if(code==='PROFILE_ID_RETIRED')return 'This connection was removed in another saved version. Reload the saved list, then add it as a new connection.';
    if(code==='PROFILE_HISTORY_LIMIT')return 'The server’s connection history limit has been reached. Keep your existing connections and review the retained history on the server.';
    if (/LOCAL|ENDPOINT|ADDRESS/.test(code)) return 'Use a local numeric IP address, or localhost, with the API path (usually /v1).';
    if (/TIMEOUT|UNREACHABLE|CONNECTION/.test(code)) return 'The server could not reach this connection. Check its address and whether the model server is running.';
    return error?.message||'The request could not be completed. Your edits are still here.';
  }
  async function request(path, payload) {
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),12000);
    try {
      const options={cache:'no-store',credentials:'same-origin',signal:controller.signal};
      if(payload!==undefined){options.method='POST';options.headers={'Content-Type':'application/json','X-Sasayaki-Review':'1'};options.body=JSON.stringify(payload);}
      const response=await fetch(path,options),data=await response.json();
      if(!response.ok||data.ok!==true){const error=Error('The request could not be completed. Your edits are still here.');error.code=String(data.error||'');throw error;}
      return data.result;
    } catch(error) { if(error.name==='AbortError')throw Error('The connection check timed out. Your edits are still here.');throw error; }
    finally { clearTimeout(timer); }
  }
  function controls() {
    $('comparisonProfilesAdd').disabled=!state.ready||state.busy||state.profiles.length>=MAX;
    $('comparisonProfilesSave').disabled=!state.ready||state.busy||!state.dirty;
    $('comparisonProfilesReload').disabled=state.busy;
    $('comparisonProfilesReload').textContent=state.dirty?'Reload saved (discard edits)':'Reload saved';
    $('comparisonProfilesCount').textContent=state.profiles.length+' / '+MAX+' connections';
    $('comparisonProfilesList').querySelectorAll('input,button').forEach(node=>node.disabled=state.busy);
  }
  function changed() { state.dirty=true;controls();message('Unsaved changes. Save connections when ready.'); }
  function input(profile,key,label,maximum,placeholder='') {
    const wrapper=el('label',label),field=el('input');field.type='text';field.value=profile[key];field.maxLength=maximum;field.spellcheck=false;
    field.id='comparison-'+key+'-'+profile.id;field.placeholder=placeholder;field.oninput=()=>{profile[key]=field.value;changed();};wrapper.append(field);return {wrapper,field};
  }
  function render() {
    const list=$('comparisonProfilesList');list.replaceChildren();
    if(!state.profiles.length)list.append(el('p','No saved connections yet. Add the server and model you want to compare.','hint'));
    for(const profile of state.profiles){
      const card=el('article',null,'connection-item'),saved=state.saved.get(profile.id);
      const name=input(profile,'label','Connection name',64,'AI server · Qwen');card.append(name.wrapper);
      const address=input(profile,'endpoint','API endpoint',2048,'http://192.168.1.10:8000/v1');address.field.readOnly=!!saved;card.append(address.wrapper);
      card.append(el('p',saved?'To change the address, remove this connection and add a new one.':'Use a local IP address reachable by Sasayaki. Localhost refers to the Sasayaki server.','hint'));
      const model=input(profile,'model','Model ID',256,'Choose a discovered model or enter its exact ID');
      const choices=el('datalist');choices.id='comparison-models-'+profile.id;model.field.setAttribute('list',choices.id);
      for(const id of state.choices.get(profile.id)||[]){const option=el('option');option.value=id;choices.append(option);}card.append(model.wrapper,choices);
      const auth=el('label',null,'connection-auth'),checkbox=el('input');checkbox.type='checkbox';checkbox.checked=profile.auth==='profile';
      checkbox.onchange=()=>{profile.auth=checkbox.checked?'profile':'none';changed();render();};auth.append(checkbox,el('span','Requires an API key'));card.append(auth);
      if(profile.auth==='profile'){
        const configured=saved?.auth==='profile'&&saved.key_configured===true;
        card.append(el('p',configured?'Server API key is configured.':'Enter the model ID, save this connection, then configure its key on the server.','hint'));
        if(saved?.key_env){const detail=el('details'),summary=el('summary','Server key setup'),hint=el('p','Set this environment variable on the Sasayaki server, then restart its app: ','hint');hint.append(el('code',saved.key_env));detail.append(summary,hint);card.append(detail);}
      }
      const actions=el('div',null,'connection-actions'),connect=el('button','List models','worker-button'),remove=el('button','Remove','worker-button');connect.type=remove.type='button';
      connect.onclick=()=>discover(profile.id);remove.onclick=()=>{state.profiles=state.profiles.filter(item=>item.id!==profile.id);state.choices.delete(profile.id);state.messages.delete(profile.id);changed();render();};actions.append(connect,remove);card.append(actions);
      const info=state.messages.get(profile.id);card.append(el('p',info?.text||'','hint connection-message '+(info?.kind||'')));list.append(card);
    }
    controls();
  }
  async function load() {
    if(state.busy)return;state.busy=true;controls();message('Loading saved connections…');
    try{
      const result=await request('/ai-outputs/profiles');
      if(!Array.isArray(result.profiles)||result.profiles.length>MAX)throw Error('The saved connection list could not be read.');
      state.saved=new Map(result.profiles.map(profile=>[profile.id,profile]));state.profiles=result.profiles.map(stored);state.revision=result.revision;state.ready=true;state.dirty=false;state.messages.clear();message('Connections ready.');
    }catch(error){message(errorText(error),'error');}
    finally{state.busy=false;render();}
  }
  async function discover(id) {
    const profile=state.profiles.find(item=>item.id===id);if(!profile||state.busy)return;
    const saved=state.saved.get(id);
    if(profile.auth==='profile'&&(!saved||saved.auth!==profile.auth)){
      state.messages.set(id,{text:'Save this connection first so discovery can use its server API key. A model ID can be entered manually.',kind:''});render();return;
    }
    const payload=saved&&saved.auth===profile.auth?{profile_id:id}:{endpoint:profile.endpoint.trim()};
    if(payload.endpoint===''){state.messages.set(id,{text:'Enter an API endpoint first.',kind:'error'});render();return;}
    state.busy=true;state.messages.set(id,{text:'Checking the model list…',kind:''});render();
    try{
      const result=await request('/ai-outputs/profiles/discover',payload);
      const models=[...new Set((result.models||[]).map(item=>typeof item==='string'?item:item.id).filter(item=>typeof item==='string'&&item))];
      state.choices.set(id,models);state.messages.set(id,{text:models.length?'Found '+models.length+' models. Choose one in Model ID, then save.':'The endpoint returned no models. You may enter an exact model ID manually.',kind:models.length?'success':''});
    }catch(error){state.messages.set(id,{text:errorText(error),kind:'error'});}
    finally{state.busy=false;render();}
  }
  async function save() {
    if(!state.ready||state.busy||!state.dirty)return;
    for(const profile of state.profiles){
      if(!profile.label.trim()||!profile.endpoint.trim()||!profile.model.trim()){message('Give every connection a name, endpoint and model ID.','error');return;}
      try{const url=new URL(profile.endpoint);if(!['http:','https:'].includes(url.protocol)||url.username||url.password||url.search||url.hash)throw Error();}
      catch(_){message('Use an HTTP(S) API endpoint without credentials, query text or fragments.','error');return;}
    }
    state.busy=true;controls();message('Saving connections…');
    try{
      const profiles=state.profiles.map(profile=>({...stored(profile),label:profile.label.trim(),endpoint:profile.endpoint.trim(),model:profile.model.trim()}));
      const result=await request('/ai-outputs/profiles/save',{profiles,revision:state.revision});
      state.saved=new Map(result.profiles.map(profile=>[profile.id,profile]));state.profiles=result.profiles.map(stored);state.revision=result.revision;state.dirty=false;message('Comparison connections saved.','success');
    }catch(error){message(errorText(error),'error');}
    finally{state.busy=false;render();}
  }
  $('comparisonProfilesAdd').onclick=()=>{if(!state.ready||state.busy||state.profiles.length>=MAX)return;const bytes=crypto.getRandomValues(new Uint8Array(16)),id=Array.from(bytes,value=>value.toString(16).padStart(2,'0')).join('');state.profiles.push({id,label:'',endpoint:'',model:'',auth:'none'});changed();render();$('comparison-label-'+id).focus();};
  $('comparisonProfilesReload').onclick=load;$('comparisonProfilesSave').onclick=save;
  load();
})();
