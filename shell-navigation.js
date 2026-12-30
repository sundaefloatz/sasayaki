/* Shell navigation owns browser history; content documents never own the media element. */
(function(root,factory){
  const api=factory();
  if(typeof module==='object'&&module.exports)module.exports=api;
  else root.SasaNavigation=api;
})(typeof window==='undefined'?globalThis:window,function(){
  'use strict';
  const PAGES=new Set(['/','/home','/library','/discover','/gallery','/wiki','/ai-chat','/import','/stats','/dashboard','/health','/metrics','/debug','/settings','/sandbox','/ai-outputs']);
  function contentPath(value,origin){
    if(typeof value!=='string'||!value.startsWith('/')||value.startsWith('//')||/[\\\u0000-\u001f]/.test(value))return null;
    try{
      const u=new URL(value,origin);
      if(u.origin!==origin||!PAGES.has(u.pathname))return null;
      // shell=0 belongs to a deliberate top-level recovery link, never to a nested shell.
      u.searchParams.delete('shell');
      return u.pathname+u.search+u.hash;
    }catch(e){return null;}
  }
  function shellURL(path){return '/app?p='+encodeURIComponent(path);}
  function standaloneURL(path,origin){
    const u=new URL(contentPath(path,origin)||'/library',origin);
    u.searchParams.set('shell','0');
    return u.pathname+u.search+u.hash;
  }
  function install(options){
    const w=options.window, frame=options.frame, origin=w.location.origin;
    let current=contentPath(new URLSearchParams(w.location.search).get('p'),origin)||'/home';
    let pending=current, timer=null;
    const valid=p=>contentPath(p,origin);
    function framePath(){
      try{const l=frame.contentWindow.location;return valid(l.pathname+l.search+l.hash);}catch(e){return null;}
    }
    function remember(path,replace){
      const state={sasaPage:path};
      const href=shellURL(path);
      if(replace||w.location.pathname+w.location.search===href)w.history.replaceState(state,'',href);
      else w.history.pushState(state,'',href);
      current=path;
    }
    function waitForHello(){
      clearTimeout(timer);
      if(options.failure)options.failure(false);
      timer=setTimeout(()=>{if(options.failure)options.failure(true);},6000);
    }
    function load(path){
      pending=path;waitForHello();
      // replace prevents iframe navigations adding their own entries to joint session history.
      try{frame.contentWindow.location.replace(path);}catch(e){frame.src=path;}
    }
    function navigate(path,{replace=false,reload=false}={}){
      const target=valid(path);if(!target)return false;
      remember(target,replace);
      if(reload||pending||target!==framePath())load(target);
      return true;
    }
    function hello(data){
      const path=valid(data.path);
      // A previous document can finish loading after the next navigation has started.
      if(!path||path!==framePath()||path!==current||(pending&&path!==pending))return false;
      pending=null;clearTimeout(timer);
      if(options.failure)options.failure(false);
      if(options.ready)options.ready(data);
      return true;
    }
    function message(data){
      if(data.mode==='navigate')return navigate(data.path,{replace:!!data.replace});
      // State-only updates (filters/hash) are accepted only from the actual current frame.
      const path=valid(data.path);
      if(!path||pending||path!==framePath()||new URL(path,origin).pathname!==new URL(current,origin).pathname)return false;
      remember(path,data.replace!==false);return true;
    }
    frame.addEventListener('load',()=>{
      const path=framePath();
      // A hash hop in the visible document may not cancel an earlier document request.
      // If that old request commits, reload the latest intent instead of accepting it.
      if(path!==current){load(current);return;}
      if(path&&(!pending||path===pending)){
        if(options.replay)options.replay();
      }
    });
    w.addEventListener('popstate',()=>{
      const target=valid(new URLSearchParams(w.location.search).get('p'))||'/home';
      current=target;if(pending||target!==framePath())load(target);
    });
    remember(current,true);load(current);
    return {navigate,message,hello,framePath,retry:()=>load(current),current:()=>current,
      standalone:()=>standaloneURL(current,origin)};
  }
  return {contentPath,shellURL,standaloneURL,install};
});
