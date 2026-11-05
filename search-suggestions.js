/* Search the full catalog, but materialize only a small set of relevant suggestions. */
(function(root,factory){
  const api=factory();
  if(typeof module==='object'&&module.exports)module.exports=api;
  else root.SasaSearchSuggestions=api;
})(typeof globalThis==='object'?globalThis:this,function(){
  function collect(rows,query,{titleOf=w=>w.title||w.ja||'',tagOf=t=>t,limit=20}={}){
    const needle=String(query||'').trim().toLocaleLowerCase();
    if(!needle||needle.startsWith('~')||needle.startsWith('@'))return [];
    const out=[],seen=new Set(),cap=Math.max(1,Math.min(50,Math.floor(Number(limit))||20));
    const add=value=>{
      const text=String(value||'').trim();
      if(text&&text.toLocaleLowerCase().includes(needle)&&!seen.has(text)){
        seen.add(text);out.push(text);
      }
      return out.length>=cap;
    };
    for(const row of rows||[]){
      if(add(row.creator)||add(titleOf(row)))break;
      for(const tag of row.tags||[])if(add(tagOf(tag)))break;
      if(out.length>=cap)break;
    }
    return out;
  }
  return {collect};
});
