/* Queue operations address occurrences, so two copies of a track stay distinct.
 * With shuffle on, edits change the playback permutation and leave the original
 * sequence intact for the listener who later switches shuffle off. */
(function(root){
  'use strict';
  function snapshot(queue,current,order){
    const slots=queue.map((work,i)=>({work,i}));
    const rows=order?order.map(i=>slots[i]):slots.slice();
    return {slots,rows,playing:slots[current],shuffle:!!order};
  }
  function commit(state,rows){
    const keep=new Set(rows);
    const slots=state.shuffle?state.slots.filter(s=>keep.has(s)).concat(rows.filter(s=>s.i==null)):rows;
    const index=new Map(slots.map((slot,i)=>[slot,i]));
    return {queue:slots.map(s=>s.work),index:index.get(state.playing)??-1,
      order:state.shuffle?rows.map(s=>index.get(s)):null};
  }
  function edit(state,action,from,to){
    const rows=state.rows.slice(),row=rows[from];
    if(!row||row===state.playing)return null;
    rows.splice(from,1);
    if(action==='next')to=rows.indexOf(state.playing)+1;
    if(action==='up')to=from-1;
    if(action==='down')to=from+1;
    if(action!=='remove'){
      if(!Number.isInteger(to)||to<0||to>rows.length||to===from)return null;
      rows.splice(to,0,row);
    }
    return {...commit(state,rows),focus:Math.min(action==='remove'?from:to,rows.length-1)};
  }
  function insert(state,works,front){
    const ids=new Set(works.map(w=>w.id));
    const rows=state.rows.filter(s=>s===state.playing||!ids.has(s.work.id));
    rows.splice(front?rows.indexOf(state.playing)+1:rows.length,0,...works.map(work=>({work})));
    return commit(state,rows);
  }

  // The drawer owns neither playback nor persistence. Its callbacks receive
  // positions in the displayed playback order, including the 40-row page offset.
  function bind(body,{edit,jump,playlist}){
    let drag=null;
    function clearDrag(){
      drag=null;
      body.querySelectorAll('.td-drag,.td-above,.td-below').forEach(r=>r.classList.remove('td-drag','td-above','td-below'));
    }
    body.addEventListener('dragstart',event=>{
      const row=event.target.closest('.tdrow[draggable=true]');
      if(!row)return;
      drag=row;event.dataTransfer.effectAllowed='move';
      event.dataTransfer.setData('text/plain',row.dataset.position);
      row.classList.add('td-drag');
    });
    body.addEventListener('dragover',event=>{
      const row=event.target.closest('.tdrow[data-position]');
      if(!drag||!drag.isConnected||!row)return;
      event.preventDefault();event.dataTransfer.dropEffect='move';
      body.querySelectorAll('.td-above,.td-below').forEach(el=>el.classList.remove('td-above','td-below'));
      if(row!==drag)row.classList.add(+row.dataset.position<+drag.dataset.position?'td-above':'td-below');
    });
    body.addEventListener('dragend',clearDrag);
    body.addEventListener('drop',event=>{
      const row=event.target.closest('.tdrow[data-position]');
      if(!drag||!drag.isConnected||!row)return;
      event.preventDefault();
      const from=+drag.dataset.position,to=+row.dataset.position;
      clearDrag();edit('move',from,to);
    });
    body.addEventListener('click',event=>{
      const row=event.target.closest('.tdrow');if(!row)return;
      if(row.hasAttribute('data-pl'))return playlist(row.dataset.pl);
      const position=+row.dataset.position;
      const btn=event.target.closest('button');if(!btn)return;
      if(btn.dataset.action==='options'){
        const opening=btn.getAttribute('aria-expanded')!=='true';
        body.querySelectorAll('[data-action=options]').forEach(other=>{
          other.setAttribute('aria-expanded','false');other.nextElementSibling.hidden=true;
        });
        btn.setAttribute('aria-expanded',String(opening));
        btn.nextElementSibling.hidden=!opening;
        if(opening)row.scrollIntoView({block:'nearest'});
      }else if(btn.dataset.action==='play')jump(position);
      else edit(btn.dataset.action,position);
    });
    body.addEventListener('keydown',event=>{
      if(event.key!=='Escape')return;
      const opened=body.querySelector('[data-action=options][aria-expanded=true]');
      if(opened){event.stopPropagation();opened.click();opened.focus();}
    });
  }
  const api={snapshot,edit,insert,bind};
  if(typeof module!=='undefined'&&module.exports)module.exports=api;
  else root.SasaQueue=api;
})(typeof window==='undefined'?globalThis:window);
