/* Visible-page catalog freshness. Revision checks are tiny; only a changed
 * revision fetches rows. The shell still owns the single bounded row snapshot. */
(function(root,factory){
  if(typeof module==='object'&&module.exports)module.exports=factory();
  else root.SasaCatalogRefresh=factory();
})(typeof window==='undefined'?globalThis:window,function(){
  function sameSnapshot(a,b){
    if(a===b)return true;
    if(!a||!b||typeof a!=='object'||typeof b!=='object'||Array.isArray(a)!==Array.isArray(b))return false;
    const keys=Object.keys(a);if(keys.length!==Object.keys(b).length)return false;
    return keys.every(key=>Object.prototype.hasOwnProperty.call(b,key)&&sameSnapshot(a[key],b[key]));
  }
  function create({readRevision,load,apply,state=()=>{},interval=15000,revisionTimeout=8000,
    setTimer=setTimeout,clearTimer=clearTimeout}){
    let active=false,disposed=false,ready=false,revision=null,timer=null,pending=null;
    function unschedule(){if(timer!==null){clearTimer(timer);timer=null;}}
    function current(record){return active&&!disposed&&pending===record;}
    function schedule(){unschedule();if(active&&!disposed)timer=setTimer(()=>{timer=null;check();},interval);}
    function cancel(){unschedule();if(pending){const old=pending;pending=null;clearTimer(old.deadline);old.controller.abort();}}
    function pause(){active=false;cancel();}
    function stop(){pause();disposed=true;}
    function check(force=false){
      if(!active||disposed)return Promise.resolve({ok:false,paused:true});
      if(pending&&!force)return pending.promise;
      if(force)cancel();else unschedule();
      const record={controller:new AbortController(),deadline:null};pending=record;
      const initial=!ready;
      state(initial?'loading':force?'refreshing':'checking',{initial});
      record.promise=Promise.resolve().then(async()=>{
        record.deadline=setTimer(()=>record.controller.abort(),revisionTimeout);
        let next;
        try{next=await readRevision(record.controller.signal);}finally{clearTimer(record.deadline);record.deadline=null;}
        if(!current(record)||record.controller.signal.aborted)return {ok:false,paused:true};
        if(typeof next!=='string'||!next.length||next.length>512)throw Error('Invalid catalog revision');
        const changed=initial||force||revision!==next;
        if(changed){
          if(!initial)state('refreshing',{initial:false});
          // The token was sampled BEFORE loading. An event arriving during the
          // load is intentionally noticed on the next check, never swallowed.
          const rows=await load({revision:next,refresh:!initial,forceScan:force});
          if(!current(record))return {ok:false,paused:true};
          if(!Array.isArray(rows))throw Error('Invalid library response');
          apply(rows,{initial,manual:force});ready=true;revision=next;
        }
        if(current(record))state(changed?'updated':'current',{initial,manual:force});
        return {ok:true,changed};
      }).catch(error=>{
        if(!current(record))return {ok:false,paused:true};
        state('error',{initial:!ready});return {ok:false,error};
      }).finally(()=>{
        if(pending===record){pending=null;schedule();}
      });
      return record.promise;
    }
    function start(){if(disposed)return Promise.resolve({ok:false,paused:true});active=true;return check();}
    return {start,pause,stop,check,refresh:()=>check(true)};
  }
  function bind({window:win=window,document:doc=document,realm='core',load,apply,state}){
    realm=realm==='sandbox'?'sandbox':'core';
    const controller=create({load,apply,state,readRevision:async signal=>{
      const response=await win.fetch('/library/revision?realm='+realm,{cache:'no-store',credentials:'same-origin',signal});
      if(!response.ok)throw Error('Library check unavailable');
      const value=await response.json();return value&&value.revision;
    }});
    const visible=()=>doc.visibilityState!=='hidden';
    const foreground=()=>{if(visible())controller.start();else controller.pause();};
    const departure=event=>{controller.pause();if(!event.persisted)dispose();};
    function dispose(){controller.stop();doc.removeEventListener('visibilitychange',foreground);win.removeEventListener('focus',foreground);win.removeEventListener('pageshow',foreground);win.removeEventListener('pagehide',departure);}
    doc.addEventListener('visibilitychange',foreground);win.addEventListener('focus',foreground);
    win.addEventListener('pageshow',foreground);win.addEventListener('pagehide',departure);
    return {start:foreground,refresh:()=>visible()?controller.refresh():Promise.resolve({ok:false,paused:true}),dispose};
  }
  return {create,bind,sameSnapshot};
});
