/* Shared station selection. Media and accounting stay with the calling player. */
(function(root){
  'use strict';
  function create(options){
    let state=null,manual=[];
    const key=w=>w&&(w.creator+'/'+w.base);
    const playable=w=>w&&typeof w.id==='string'&&!w.id.startsWith('remote:')&&!w.remoteOnly&&w.canPlay!==false;
    const changed=()=>options.changed&&options.changed(snapshot());
    const snapshot=()=>state?{anchorKey:state.anchorKey,playedIds:state.playedIds.slice(),manualIds:manual.slice()}:null;
    function candidates(anchor){
      const works=options.works(),byKey=new Map(works.filter(playable).map(w=>[key(w),w]));
      const excluded=new Set([...(state?state.playedIds:[]),...(options.excludeIds?options.excludeIds():[])]);
      return (options.neighbors()[anchor]||[]).map(row=>byKey.get(row.k)).filter(w=>w&&!excluded.has(w.id));
    }
    function start(work){
      if(!playable(work))return false;
      const prev=state;state={anchorKey:key(work),playedIds:[work.id]};
      if(!candidates(state.anchorKey).length){state=prev;return false;}
      manual=[];changed();return true;
    }
    function stop(){state=null;manual=[];changed();}
    function queue(ids,front){
      if(!state)return;const works=options.works();
      const valid=ids.filter(id=>works.some(w=>w.id===id&&playable(w)));
      manual=manual.filter(id=>!valid.includes(id));manual=front?[...valid,...manual]:[...manual,...valid];changed();
    }
    function replaceQueue(ids){
      if(!state)return;
      const available=new Set(options.works().filter(playable).map(w=>w.id));
      manual=ids.filter(id=>available.has(id));changed();
    }
    function next(){
      if(!state)return null;
      let next=null;
      while(manual.length&&!next){const id=manual.shift();next=options.works().find(w=>w.id===id&&playable(w));}
      if(!next){const all=candidates(state.anchorKey),progress=options.progress();
        const unheard=all.filter(w=>!(progress[w.id]&&progress[w.id].sec>5));
        const pool=(unheard.length?unheard:all).slice(0,8);
        next=pool[Math.floor((options.random||Math.random)()*pool.length)];
      }
      if(!next){stop();return null;}
      state.anchorKey=key(next);state.playedIds.push(next.id);state.playedIds=state.playedIds.slice(-40);changed();return next;
    }
    return {start,stop,next,queue,replaceQueue,snapshot,hasCandidates:work=>!!(work&&candidates(key(work)).length)};
  }
  if(typeof module!=='undefined'&&module.exports)module.exports={create};else root.SasaRadio={create};
})(typeof window==='undefined'?globalThis:window);
