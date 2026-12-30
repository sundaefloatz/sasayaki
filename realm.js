/* One bounded catalog snapshot belongs to the shell, never to an inactive page.
 * Export the pure loader for fixture tests; no storage, media, or private files. */
(function(root,factory){
  if(typeof module==='object'&&module.exports)module.exports=factory();
  else root.SasaCatalogSession=factory();
})(typeof window==='undefined'?globalThis:window,function(){
  function create({fetch:request,now=Date.now,ttl=60000,timeout=65000,loaded=()=>{},setTimer=setTimeout,clearTimer=clearTimeout}){
    // Only one settled raw snapshot survives; at most one fetch per canonical realm
    // can be pending. Switching pages never cancels the other realm's playback lookup.
    let cached=null,expiry=null,selected=0,serial=0,published=0;
    const pending=new Map(),latest={core:0,sandbox:0};
    const timer=(fn,ms,idle=false)=>{const handle=setTimer(fn,ms);if(idle&&handle&&handle.unref)handle.unref();return handle;};
    const aborted=message=>Object.assign(new Error(message),{name:'AbortError'});
    function release(){
      cached=null;
      if(expiry!==null){clearTimer(expiry);expiry=null;}
    }
    function cancel(record,message){
      if(!record||record.done)return;
      record.done=true;record.cancelled=true;
      clearTimer(record.timer);
      if(pending.get(record.realm)===record)pending.delete(record.realm);
      record.reject(aborted(message));
      record.controller.abort();
    }
    function clear(){
      release();selected=0;latest.core=latest.sandbox=0;
      for(const record of pending.values())cancel(record,'Library request invalidated');
    }
    function demand(realm,options={}){
      realm=realm==='sandbox'?'sandbox':'core';
      const existing=cached&&cached.realm===realm?cached:pending.get(realm);
      const revisionChanged=typeof options.revision==='string'&&existing&&existing.revision!==options.revision;
      if(options.refresh||options.forceScan||revisionChanged){
        if(cached&&cached.realm===realm)release();
        cancel(pending.get(realm),'Library request superseded');
      }
      if(cached&&(cached.realm!==realm||now()-cached.at>=ttl))release();
      let record=cached||pending.get(realm);
      if(record){selected=record.id;return record;}
      record={realm,id:++serial,revision:options.revision,controller:new AbortController(),done:false,cancelled:false};
      latest[realm]=selected=record.id;
      record.promise=new Promise((resolve,reject)=>{record.resolve=resolve;record.reject=reject;});
      // The public load/ensure promises still reject; the internal owner cannot
      // produce an unhandled rejection when a departing page drops its request.
      record.promise.catch(()=>{});
      pending.set(realm,record);
      record.timer=timer(()=>cancel(record,'Library request timed out'),timeout);
      Promise.resolve().then(()=>{
        if(record.cancelled)return;
        return request('/library.json?realm='+realm+(options.forceScan?'&refresh=1':''),{cache:'no-store',credentials:'same-origin',signal:record.controller.signal});
      }).then(response=>{
        if(record.cancelled)return;
        if(!response.ok)throw new Error('Library unavailable');
        return response.json();
      }).then(data=>{
        if(record.cancelled)return;
        const rows=Array.isArray(data)?data:data&&data.works;
        if(!Array.isArray(rows))throw new Error('Invalid library response');
        record.done=true;record.at=now();clearTimer(record.timer);
        if(pending.get(realm)===record)pending.delete(realm);
        if(selected===record.id){
          release();cached=record;
          // Dispose even if the next page never asks for another catalog.
          expiry=timer(()=>{if(cached===record)release();},ttl,true);
        }
        record.resolve(rows);
      }).catch(error=>{
        if(record.done)return;
        record.done=true;clearTimer(record.timer);
        if(pending.get(realm)===record)pending.delete(realm);
        record.reject(error);
      });
      return record;
    }
    function serve(record,ensure){
      return record.promise.then(rows=>{
        if(record.cancelled||latest[record.realm]!==record.id)throw aborted('Library request superseded');
        // A page sees exactly the realm it requested. A playback ensure must also
        // index its realm even if a newer page request owns the raw snapshot.
        if((ensure||selected===record.id)&&published!==record.id){loaded(record.realm,rows);published=record.id;}
        return rows;
      });
    }
    function load(realm,options){return serve(demand(realm,options),false);}
    function ensure(realm,options){return serve(demand(realm,options),true).then(()=>undefined);}
    return {load,ensure,release,clear};
  }
  function shellEnabled(choice,stored){return choice==='0'?false:choice==='1'?true:stored!=='0';}
  return {create,shellEnabled};
});

/* realm.js — the shared Core⇄Sandbox realm shell for every Sasayaki page.
 *
 * One <script src="/realm.js"> + one <div id="realmnav"></div> per page gives that page:
 *   - a Core/Sandbox dropdown that folds in the old standalone SANDBOX button,
 *   - the standard nav (HOME LIBRARY DISCOVER WIKI IMPORT TECHNICAL SETTINGS) in the same place everywhere,
 *   - hrefs that carry the current realm so you stay in-realm as you move around,
 *   - a whole-page accent swap (rose #e4405f core -> cyan #22d3ee sandbox) via one CSS var override,
 *   - window.SASA_REALM + window.realmUrl(path) for the page's own data fetches.
 *
 * Realm resolution: ?realm=sandbox on the URL wins and is remembered; absent, localStorage decides;
 * default is core. Switching realm keeps you on the SAME path (only the logo points at the realm home).
 */
if(typeof window!=='undefined')(function () {
  var url = new URL(location.href);
  var shellChoice=url.searchParams.get('shell');
  var shellEnabled=true;
  try {
    // Recovery links affect this visit only. Settings owns the persistent preference.
    shellEnabled=SasaCatalogSession.shellEnabled(shellChoice,localStorage.getItem('sasa_shell'));
  }catch(e){shellEnabled=shellChoice!=='0';}
  var isShell=location.pathname==='/app';
  if(isShell)document.documentElement.dataset.shell='1';
  var contentPages=['/','/home','/library','/discover','/gallery','/wiki','/ai-chat','/import','/stats','/dashboard','/health','/metrics','/debug','/settings','/sandbox','/ai-outputs'];
  // Enter before any player interaction. ?shell=0 remains a bookmarkable recovery option.
  if(window.self===window.top&&!isShell&&shellEnabled&&contentPages.indexOf(location.pathname)!==-1){
    window.SASA_REDIRECTING=true;
    url.searchParams.delete('shell');
    if(!url.searchParams.has('realm')){
      try{url.searchParams.set('realm',localStorage.getItem('sasa_realm')==='sandbox'?'sandbox':'core');}catch(e){}
    }
    location.replace('/app?p='+encodeURIComponent(url.pathname+url.search+url.hash));
    return;
  }
  if(isShell&&window.self!==window.top){location.replace('/home');return;}
  var param = url.searchParams.get('realm');
  var realm;
  if (location.pathname.replace(/\/$/, '') === '/sandbox') {
    realm = 'sandbox';   // the sandbox overview is inherently sandbox — force it regardless of param/storage
    try { localStorage.setItem('sasa_realm', realm); } catch (e) {}
  } else if (param === 'sandbox' || param === 'core') {
    realm = param;
    try { localStorage.setItem('sasa_realm', realm); } catch (e) {}
  } else {
    try { realm = localStorage.getItem('sasa_realm') === 'sandbox' ? 'sandbox' : 'core'; } catch (e) { realm = 'core'; }
  }
  var SANDBOX = realm === 'sandbox';

  document.documentElement.dataset.realm = realm;
  window.SASA_REALM = realm;
  window.sasaRuntime = function (seconds) {
    if (!Number.isFinite(seconds) || seconds <= 0) return '';
    const total = Math.round(seconds), hours = Math.floor(total / 3600);
    const minutes = String(Math.floor(total / 60) % 60);
    return (hours ? hours + ':' + minutes.padStart(2,'0') : minutes) + ':' + String(total % 60).padStart(2,'0');
  };

  // --- persistent player shell (/app) detection --------------------------------------------------
  // True when this page is loaded inside app.html's iframe rather than opened directly. Pages don't
  // change their own rendering based on this (nav/content stay identical either way) -- it only
  // gates the play-link interceptor just below, so a click starts playback in the shell's persistent
  // <video> instead of navigating away from the page (and killing whatever's already playing).
  // Set on <html> synchronously (same timing as data-realm/data-theme above) so a page that needs to
  // hide its OWN player when embedded (library.html) can do it via CSS with no flash-of-local-player.
  window.SASA_EMBEDDED = (window.self !== window.top);
  if (window.SASA_EMBEDDED) document.documentElement.dataset.embedded = '1';

  // Child pages get independent rows for their filters/UI mutations, but use the
  // shell's network request and bounded snapshot. Navigation releases the old page.
  var catalogSession=null;
  function ownCatalog(){
    if(!catalogSession)catalogSession=SasaCatalogSession.create({
      fetch:function(){return window.fetch.apply(window,arguments);},
      loaded:function(r,rows){window.dispatchEvent(new CustomEvent('sasa:catalog',{detail:{realm:r,rows:rows}}));}
    });
    return catalogSession;
  }
  window.sasaLoadCatalog=function(r,options){
    if(window.SASA_EMBEDDED){
      try{if(window.top.sasaLoadCatalog)return window.top.sasaLoadCatalog(r,options);}catch(e){}
    }
    return ownCatalog().load(r,options).then(function(rows){
      return typeof structuredClone==='function'?structuredClone(rows):JSON.parse(JSON.stringify(rows));
    });
  };
  // Playback only needs the catalog event's compact index, not another full copy.
  window.sasaEnsureCatalog=function(r,options){
    if(window.SASA_EMBEDDED){
      try{if(window.top.sasaEnsureCatalog)return window.top.sasaEnsureCatalog(r,options);}catch(e){}
    }
    return ownCatalog().ensure(r,options);
  };
  window.sasaInvalidateCatalog=function(){
    if(window.SASA_EMBEDDED){try{if(window.top.sasaInvalidateCatalog){window.top.sasaInvalidateCatalog();return;}}catch(e){}}
    if(catalogSession)catalogSession.clear();
  };
  document.addEventListener('visibilitychange',function(){
    // Backgrounding frees settled rows without cancelling an active audio lookup.
    if(!window.SASA_EMBEDDED&&document.visibilityState==='hidden'&&catalogSession)catalogSession.release();
  });

  // Delegated click intercept: when embedded, a click on any "/library?play=<id>" link (the existing
  // cross-page deep-link convention already used by discover/wiki/home) posts a play request to the
  // shell instead of navigating the iframe to /library. Modifier/middle clicks are left alone so
  // "open in new tab" etc. keep working. The href itself is untouched -- this is purely a click-time
  // intercept, so standalone access (not embedded) and right-click/copy-link are unaffected.
  if (window.SASA_EMBEDDED) {
    document.addEventListener('click', function (e) {
      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      var a = e.target.closest('a[href]');
      if (!a) return;
      var playURL=new URL(a.href,location.origin);
      if(playURL.origin!==location.origin||playURL.pathname!=='/library'||a.target==='_blank'||a.hasAttribute('download'))return;
      var id = playURL.searchParams.get('play');
      if (!id) return;
      e.preventDefault();
      // queueIds from siblings in the clicked link's nearest list container (SHELL-SPEC §3.1).
      // Without this the shell falls back to [id] and repeat-all loops ONE track all night --
      // which, with the slice-3 ledger armed, books ~8h of phantom beats in an append-only file.
      // The heuristic is a RISK by design (a "you may also like" rail is the wrong container),
      // so the shell independently treats a 1-item queue + repeat-all as repeat-off; that fix
      // holds when this one picks badly. Container walk: nearest ancestor holding >1 play link.
      var box = a.parentElement, ids = [id];
      while (box && box !== document.body) {
        var links = box.querySelectorAll('a[href^="/library?play="]');
        if (links.length > 1) {
          ids = [];
          for (var i = 0; i < links.length; i++) {
            var pid = new URL(links[i].href, location.origin).searchParams.get('play');
            if (pid && ids.indexOf(pid) === -1) ids.push(pid);
          }
          break;
        }
        box = box.parentElement;
      }
      if (ids.indexOf(id) === -1) ids.unshift(id);
      window.top.postMessage({ sasa: true, v: 1, type: 'play', id: id, queueIds: ids, realm:playURL.searchParams.get('realm')||realm }, location.origin);
    });

    // --- sleep-timer wake detection (SHELL-SPEC §2.1 'activity', §6.4) --------------------------
    // The shell's sleepActivityReset listeners are bound to app.html's document and cannot see a tap
    // inside this iframe -- so during the final 60s fade a user reading the grid looks asleep. Post a
    // bare beat instead. Capture phase, so a page that preventDefaults its own clicks still counts.
    // [data-nosleepwake] is honoured HERE (mix surfaces are not "still awake"); the shell trusts it.
    // No payload, ever -- and never overloaded onto 'play', which rebuilds QUEUE unconditionally.
    var actAt = 0;
    var act = function (e) {
      if (e && e.target && e.target.closest && e.target.closest('[data-nosleepwake]')) return;
      var n = Date.now(); if (n - actAt < 1000) return; actAt = n;   // a hint, not a stream
      try { window.top.postMessage({ sasa: true, v: 1, type: 'activity' }, location.origin); } catch (err) {}
    };
    document.addEventListener('click', act, true);
    document.addEventListener('keydown', act, true);
    document.addEventListener('touchstart', act, { capture: true, passive: true });

    // --- slice 4: the shell↔page handshake (SHELL-SPEC §2) --------------------------------------
    // hello announces this page; the shell replies with {type:'shell'} (the capability flag) and
    // {type:'now'} (full player state), and REPLAYS both on every iframe load -- so these globals
    // are population-guaranteed after navigation, never assumed to have survived it. Prefs are
    // read fresh inside sayHello (not from the vars below) so this block has no ordering coupling.
    var post = function (m) { try { window.top.postMessage(Object.assign({ sasa: true, v: 1 }, m), location.origin); } catch (err) {} };
    var lsGet = function (k, d) { try { return localStorage.getItem(k) || d; } catch (e) { return d; } };
    var sayHello = function () {
      post({ type: 'hello', caps: [], path: location.pathname + location.search + location.hash, realm: realm,
             mobileTools: !!document.getElementById('realmnav') && typeof HTMLDialogElement !== 'undefined',
             theme: lsGet('sasa_theme', 'dark'), lang: lsGet('sasa_lang', 'en') });
    };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', sayHello);
    else sayHello();
    window.addEventListener('hashchange',sayHello);

    // Receive side. library.html registers no message listener of its own -- pages consume these
    // via the globals plus the 'sasa:now' / 'sasa:ack' DOM events, so realm.js stays page-agnostic.
    window.SASA_SHELL = window.SASA_SHELL || null;   // Set of caps once the shell replies
    window.SHELL_NOW = window.SHELL_NOW || null;     // last idempotent now-state from the shell
    window.addEventListener('message', function (e) {
      if (e.origin !== location.origin || e.source !== window.top || !e.data || e.data.sasa !== true) return;
      if (e.data.v != null && e.data.v !== 1) return;
      if (e.data.type === 'shell') {
        window.SASA_SHELL = new Set(Array.isArray(e.data.caps) ? e.data.caps : []);
        document.dispatchEvent(new CustomEvent('sasa:shell', { detail: e.data }));
      } else if (e.data.type === 'now') {
        // Clock ticks omit the unchanged queue; edge events and each new page replay it.
        window.SHELL_NOW = Object.assign({}, window.SHELL_NOW || {}, e.data);
        document.dispatchEvent(new CustomEvent('sasa:now', { detail: window.SHELL_NOW }));
      } else if (e.data.type === 'ack') {
        document.dispatchEvent(new CustomEvent('sasa:ack', { detail: e.data }));
      } else if (e.data.type === 'chrome') {
        // pad for the shell's mini player so the grid's last rows stay reachable (§2.2)
        var px = Math.max(0, e.data.bottomPx | 0);
        document.documentElement.style.setProperty('--shell-chrome-bottom', px + 'px');
        document.body.style.paddingBottom = px ? px + 'px' : '';
      }
    });

    // --- slice 4: capture-phase keyboard forwarder (SHELL-SPEC §6.2) ----------------------------
    // With focus in the grid, keys used to die at the frame boundary. Forward the known shortcut
    // set only; bail on chords, editable targets, an open page modal, and anything a page handler
    // already claimed. Space/arrows preventDefault here or the page scrolls under the shell's seek.
    var FWD = ['Space', 'ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown',
               'KeyM', 'KeyJ', 'KeyK', 'KeyL', 'KeyS', 'KeyR', 'KeyC', 'KeyT', 'KeyA', 'KeyO', 'Escape'];
    document.addEventListener('keydown', function (e) {
      if(e.defaultPrevented)return;
      if((e.ctrlKey||e.metaKey)&&e.code==='KeyK'&&!e.target.closest('input,textarea,[contenteditable="true"]')){e.preventDefault();post({type:'key',code:'KeyK',ctrl:true});return;}
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      var t = e.target;
      if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) return;
      if (document.querySelector('.modal.up,.modal.show,dialog[open],[role="dialog"][aria-modal="true"]')) return;
      if(e.key==='?'){e.preventDefault();post({type:'key',code:'Help'});return;}
      if (FWD.indexOf(e.code) === -1) return;
      if(t&&t.closest('button,select,a,input,[role="slider"]'))return;
      if (['Space', 'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight'].indexOf(e.code) !== -1) e.preventDefault();
      post({ type: 'key', code: e.code, shift: e.shiftKey, ctrl: e.ctrlKey, alt: e.altKey, meta: e.metaKey });
    }, true);
  }

  // All ordinary content links use one shell navigation owner; modified/new-tab clicks stay native.
  window.sasaNavigate=function(path,replace){
    if(window.SASA_EMBEDDED){
      window.top.postMessage({sasa:true,v:1,type:'nav',mode:'navigate',path:path,replace:!!replace},location.origin);
    }else location.href=path;
  };
  document.addEventListener('click',function(e){
    if(!window.SASA_EMBEDDED||e.defaultPrevented||e.button!==0||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey)return;
    var a=e.target.closest('a[href]');
    if(!a||a.hasAttribute('download')||(a.target&&a.target!=='_self'&&a.target!=='_top'))return;
    var u;try{u=new URL(a.href,location.origin);}catch(err){return;}
    if(u.origin!==location.origin||contentPages.indexOf(u.pathname)===-1||u.searchParams.get('shell')==='0')return;
    e.preventDefault();window.sasaNavigate(u.pathname+u.search+u.hash);
  });
  if(window.SASA_EMBEDDED){
    // replaceState changes filters/anchors without loading a page. Mirror the resulting location.
    ['pushState','replaceState'].forEach(function(method){
      var original=history[method].bind(history);
      history[method]=function(state,title,path){
        // Only the shell may add a joint session-history entry.
        history.__sasaReplace(state,title,path);
        window.top.postMessage({sasa:true,v:1,type:'nav',path:location.pathname+location.search+location.hash,replace:method!=='pushState'},location.origin);
      };
      if(method==='replaceState')history.__sasaReplace=original;
    });
  }

  // --- theme (light / dark) --------------------------------------------------------------------
  // Set BEFORE the style injection below (this is a synchronous head script) so there's no flash.
  // Default = dark (no attribute). realm.js overrides only ACCENT tokens for sandbox, and the light
  // block below overrides only NEUTRAL tokens — disjoint sets, so realm + theme compose cleanly.
  var theme = 'dark';
  try { if (localStorage.getItem('sasa_theme') === 'light') theme = 'light'; } catch (e) {}
  if (theme === 'light') document.documentElement.dataset.theme = 'light';
  window.SASA_THEME = theme;

  // --- nav layout (topbar / sidebar) ------------------------------------------------------------
  // Read synchronously (same as theme) so the rail/topbar is decided before first paint — no flash.
  // Mirrored from settings.json into localStorage by settings.html; default = topbar.
  var nav = 'topbar';
  try { if (localStorage.getItem('sasa_nav') === 'sidebar') nav = 'sidebar'; } catch (e) {}
  document.documentElement.dataset.nav = nav;
  window.SASA_NAV = nav;
  window.setNav = function (m) {
    nav = (m === 'sidebar') ? 'sidebar' : 'topbar';
    window.SASA_NAV = nav;
    document.documentElement.dataset.nav = nav;
    try { localStorage.setItem('sasa_nav', nav); } catch (e) {}
    build(); fixHome();   // re-render into the rail or the inline strip (both fns hoisted below)
  };

  if(window.matchMedia){
    var navBreakpoint=window.matchMedia('(max-width:720px)');
    if(navBreakpoint.addEventListener)navBreakpoint.addEventListener('change',function(){build();});
  }

  window.setTheme = function (t) {
    theme = (t === 'light') ? 'light' : 'dark';
    window.SASA_THEME = theme;
    if (theme === 'light') document.documentElement.dataset.theme = 'light';
    else document.documentElement.removeAttribute('data-theme');
    try { localStorage.setItem('sasa_theme', theme); } catch (e) {}
    document.querySelectorAll('.theme-tgl').forEach(function (b) { b.textContent = theme === 'light' ? '☾' : '☀'; });
    if(window.SASA_EMBEDDED)window.top.postMessage({sasa:true,v:1,type:'pref',key:'sasa_theme',value:theme},location.origin);
  };
  window.toggleTheme = function () { window.setTheme(theme === 'light' ? 'dark' : 'light'); };

  // realmUrl(path): carry the realm on a link/fetch. Core adds nothing (clean URLs); sandbox appends ?realm.
  window.realmUrl = function (path) {
    var u = new URL(path, location.origin);
    if(u.origin!==location.origin)return path;
    u.searchParams.set('realm', realm);
    return u.pathname + u.search + u.hash;
  };

  // --- creator spines (colour, short name, obi strip, CD shelf) -----------------------------------
  // One creator = one colour everywhere: the hue is hashed from the full name, sasa-theme.css fixes
  // lightness and chroma. `short` is the name that fits a narrow vertical strip: the native-script part
  // when there is one ("Example Voice 例の声" -> 例の声), else the Latin name without "ASMR" or a (suffix).
  var CJK = /^[぀-ヿㇰ-ㇿ㐀-鿿･-ﾟ々〆ー・가-힣]+/;
  window.sasaSpine = function (name) {
    name = String(name == null ? '' : name);
    var h = 2166136261, i;
    for (i = 0; i < name.length; i++) h = Math.imul(h ^ name.charCodeAt(i), 16777619) >>> 0;
    var at = name.search(/[^\u0000-\u024F]/), native = at < 0 ? null : name.slice(at).match(CJK);
    var latin = at > 0 ? name.slice(0, at).replace(/[\s·\-–—]+$/, '') : at < 0 ? name : '';
    // 75-135 is skipped: at this lightness it is mustard and olive, which muddies next to cover art
    return { hue: (135 + h % 300) % 360, latin: latin, short: native ? native[0] : (latin || name).replace(/\s*\(.*$|\s+ASMR$/, '') || '♪' };
  };
  function escHtml(s) { return String(s).replace(/[&<>"']/g, function (c) { return '&#' + c.charCodeAt(0) + ';'; }); }
  function spineFace(name, short) {
    var first = String.fromCodePoint((String(name || '♪').trim() || '♪').codePointAt(0));
    return '<span class="obi-av" aria-hidden="true">' + escHtml(first) + (name ? '<img src="/pfp?creator=' + encodeURIComponent(name) +
      '&amp;realm=' + (SANDBOX ? 'sandbox' : 'core') + '" alt="" loading="lazy" decoding="async" onerror="var w=this.dataset.wiki;if(w){delete this.dataset.wiki;this.src=w}else this.remove()"' +
      ' data-wiki="/wikimg?id=' + encodeURIComponent(name) + '">' : '') + '</span>' +
      '<span class="obi-name" aria-hidden="true">' + escHtml(short) + '</span>';
  }
  // The strip on a cover. `extra` is trusted markup from the page (its subtitle-language chips).
  window.sasaObi = function (name, extra) {
    var s = window.sasaSpine(name);
    return '<div class="obi" style="--hue:' + s.hue + '">' + spineFace(name, s.short) + (extra || '') + '</div>';
  };
  // The shelf: every creator as a CD spine, widest = most works. opts.pick(name) makes buttons that filter
  // in place, opts.href(name) makes links; opts.picked lists the creators currently filtered to; opts.noun is what is counted.
  window.sasaSpines = function (host, works, opts) {
    var counts = new Map(), picked = opts.picked || [];
    (works || []).forEach(function (w) { if (w.creator && !w.hidden) counts.set(w.creator, (counts.get(w.creator) || 0) + 1); });
    var names = Array.from(counts.keys()).sort(function (a, b) { return counts.get(b) - counts.get(a) || a.localeCompare(b); });
    var sig = names.map(function (n) { return n + counts.get(n); }).join('\n');
    if (host._spines !== sig) {
      host._spines = sig; host.innerHTML = '';
      names.forEach(function (n) {
        var s = window.sasaSpine(n), c = counts.get(n), el = document.createElement(opts.href ? 'a' : 'button');
        el.className = 'spine'; el._name = n; el.title = n + ' · ' + c + ' ' + (opts.noun || 'work') + (c === 1 ? '' : 's');
        el.setAttribute('aria-label', el.title);
        el.style.setProperty('--hue', s.hue);
        el.style.setProperty('--w', Math.round(17 + 3.7 * Math.log2(c + 1)) + 'px');
        el.innerHTML = spineFace(n, s.short) + '<i aria-hidden="true">' + c + '</i>';
        if (opts.href) el.href = opts.href(n);
        else { el.type = 'button'; el.addEventListener('click', function () { opts.pick(n); }); }
        host.appendChild(el);
      });
    }
    var on = null;
    Array.from(host.children).forEach(function (el) {
      var hit = picked.indexOf(el._name) !== -1; if (hit && !on) on = el;
      el.classList.toggle('on', hit);
      if (!opts.href) el.setAttribute('aria-pressed', String(hit));
    });
    host.classList.toggle('picked', !!on);
    if (on && (on.offsetLeft < host.scrollLeft || on.offsetLeft + on.offsetWidth > host.scrollLeft + host.clientWidth))
      host.scrollLeft = on.offsetLeft - (host.clientWidth - on.offsetWidth) / 2;
  };

  // --- the mark ---------------------------------------------------------------------------------
  // 囁 is written with one mouth (口) and three ears (耳). The mouth is the speech bubble, the ears stay
  // letters. Outlines come from Zen Maru Gothic (OFL); colours follow the realm. `full` adds the Latin name.
  var MARK = { e: 'M932 470Q918 470 907 458Q896 446 896 427V413Q843 416 779 420Q715 424 649 427Q582 430 520 433Q458 436 408 438Q395 439 386 430Q378 420 377 404Q376 390 385 380Q393 370 407 369Q442 367 484 366Q527 364 572 363V122H431Q419 122 410 112Q402 102 402 88Q402 74 410 64Q419 54 431 54H1117Q1129 54 1137 64Q1146 74 1146 88Q1146 102 1137 112Q1129 122 1117 122H969V427Q969 446 958 458Q948 470 932 470ZM1053 962Q1038 962 1028 950Q1018 939 1018 920V866Q986 871 942 878Q898 884 855 890Q812 896 782 900Q768 902 757 894Q746 887 743 868Q742 851 751 840Q759 829 773 828Q784 826 797 825Q810 824 824 823V550H797Q785 550 777 540Q769 530 769 517Q769 503 777 493Q785 483 797 483H1140Q1152 483 1160 493Q1168 503 1168 517Q1168 530 1160 540Q1152 550 1140 550H1088V920Q1088 939 1078 950Q1068 962 1053 962ZM682 962Q667 962 657 950Q647 939 647 920V866Q614 871 571 877Q528 883 486 889Q444 895 414 899Q399 901 389 894Q378 886 376 867Q374 850 383 839Q391 828 405 827Q415 826 428 824Q441 823 455 822V550H405Q393 550 385 540Q376 530 376 517Q376 503 385 493Q393 483 405 483H738Q750 483 759 493Q767 503 767 517Q767 530 759 540Q750 550 738 550H717V920Q717 939 707 950Q696 962 682 962ZM645 360Q712 357 777 354Q843 351 896 348V315H645ZM645 256H896V218H645ZM645 159H896V122H645ZM894 815Q928 811 961 808Q995 804 1018 801V759H894ZM894 598H1018V550H894ZM526 814Q559 810 591 806Q623 803 647 801V759H526ZM526 598H647V550H526ZM894 701H1018V656H894ZM526 701H647V656H526Z',
    b: 'M16,150H234C287,150 330,193 330,246V494C330,547 287,590 234,590H16C-37,590 -80,547 -80,494V246C-80,193 -37,150 16,150ZM-18,550L-40,702C-42,724 -18,732 -2,716L134,550ZM46,242C27,242 12,257 12,276V464C12,483 27,498 46,498H204C223,498 238,483 238,464V276C238,257 223,242 204,242Z',
    k: 'M1670 1036Q1558 1029 1483 999Q1408 970 1367 926Q1326 882 1317 828Q1307 774 1325 716Q1343 656 1392 621Q1440 587 1509 578Q1578 570 1658 590Q1651 575 1645 559Q1639 543 1633 527Q1575 529 1517 530Q1459 530 1405 529Q1375 528 1354 506Q1334 483 1336 453Q1336 422 1359 401Q1381 380 1412 382Q1452 384 1496 384Q1539 384 1585 382Q1582 371 1579 358Q1576 345 1572 334Q1534 335 1498 335Q1463 336 1431 336Q1400 335 1379 314Q1357 292 1358 261Q1358 231 1380 209Q1402 187 1432 188Q1456 189 1485 188Q1513 188 1542 187Q1540 175 1538 162Q1536 149 1535 137Q1531 107 1550 81Q1569 56 1600 52Q1632 48 1657 67Q1682 86 1685 117Q1687 133 1689 149Q1692 164 1694 180Q1723 177 1750 175Q1778 173 1802 171Q1832 167 1856 187Q1880 206 1883 236Q1887 266 1867 290Q1848 313 1818 318Q1795 319 1771 321Q1747 323 1722 325Q1726 349 1735 374Q1774 371 1812 367Q1850 363 1883 358Q1913 354 1937 374Q1960 394 1964 424Q1967 454 1948 477Q1929 501 1898 505Q1872 509 1843 512Q1814 515 1782 518Q1800 561 1821 598Q1841 636 1864 665Q1882 685 1882 712Q1882 740 1865 761Q1848 782 1822 788Q1795 794 1771 780Q1691 733 1624 719Q1557 706 1515 718Q1473 730 1465 760Q1453 812 1502 844Q1551 876 1680 885Q1712 887 1732 911Q1753 934 1750 967Q1748 999 1725 1018Q1701 1038 1670 1036Z',
    l: 'M108 5Q83 5 62 -4Q40 -13 25 -33Q19 -42 21 -50Q23 -57 32 -62Q41 -67 48 -65Q55 -63 62 -55Q70 -46 82 -41Q93 -36 110 -36Q132 -36 140 -44Q148 -51 148 -64Q148 -73 144 -79Q140 -84 127 -90Q115 -95 88 -102Q56 -109 41 -126Q26 -143 26 -168Q26 -189 36 -204Q46 -220 64 -229Q82 -237 106 -237Q132 -237 151 -228Q170 -219 182 -205Q188 -197 187 -189Q185 -182 177 -175Q169 -169 161 -170Q154 -172 147 -179Q140 -186 130 -191Q120 -196 105 -196Q90 -196 80 -190Q70 -183 70 -170Q70 -165 73 -159Q76 -154 86 -148Q97 -143 119 -138Q158 -128 175 -110Q193 -92 193 -65Q193 -31 170 -13Q147 5 108 5ZM315 2Q289 3 271 -9Q254 -22 254 -46Q254 -62 264 -74Q274 -86 290 -93Q306 -100 323 -100Q331 -101 338 -99Q345 -97 351 -94V-105Q351 -119 345 -123Q339 -127 328 -127Q319 -127 310 -125Q300 -123 291 -119Q282 -115 275 -116Q268 -117 264 -125Q259 -133 262 -140Q264 -147 274 -151Q286 -156 299 -160Q313 -163 328 -163Q359 -163 375 -150Q390 -138 390 -105V-36Q390 -32 391 -31Q392 -26 395 -25Q397 -23 400 -23Q403 -22 405 -22Q408 -21 408 -17Q408 -11 404 -6Q401 -1 393 0Q389 1 385 1Q381 2 377 2Q357 2 352 -11Q337 0 315 2ZM314 -34Q331 -35 342 -40Q352 -46 351 -56Q351 -64 344 -66Q337 -69 327 -68Q312 -67 303 -60Q294 -53 294 -45Q294 -40 299 -36Q304 -33 314 -34ZM528 3Q514 3 501 0Q488 -3 477 -10Q468 -16 467 -24Q466 -32 473 -39Q479 -45 486 -45Q492 -45 502 -40Q514 -33 531 -33Q543 -33 548 -36Q553 -39 553 -48Q553 -51 551 -54Q548 -57 540 -59Q533 -62 517 -65Q493 -69 480 -81Q467 -92 467 -114Q467 -129 475 -140Q483 -151 497 -157Q510 -163 527 -163Q551 -163 570 -155Q580 -150 581 -142Q582 -135 577 -127Q571 -120 564 -120Q558 -120 548 -123Q543 -125 538 -126Q533 -127 528 -127Q517 -127 513 -124Q509 -120 509 -116Q509 -112 511 -110Q513 -107 520 -104Q526 -102 540 -99Q568 -92 582 -80Q596 -67 596 -46Q596 -21 577 -9Q558 3 528 3ZM712 2Q685 3 668 -9Q651 -22 651 -46Q651 -62 661 -74Q671 -86 687 -93Q703 -100 720 -100Q728 -101 735 -99Q742 -97 747 -94V-105Q747 -119 742 -123Q736 -127 725 -127Q716 -127 706 -125Q697 -123 688 -119Q679 -115 672 -116Q665 -117 660 -125Q656 -133 658 -140Q661 -147 671 -151Q682 -156 696 -160Q710 -163 725 -163Q755 -163 771 -150Q787 -138 787 -105V-36Q787 -32 787 -31Q788 -26 791 -25Q794 -23 797 -23Q800 -22 802 -22Q804 -21 804 -17Q804 -11 801 -6Q797 -1 789 0Q786 1 782 1Q778 2 774 2Q754 2 749 -11Q734 0 712 2ZM711 -34Q728 -35 738 -40Q749 -46 748 -56Q748 -64 741 -66Q734 -69 723 -68Q708 -67 699 -60Q690 -53 691 -45Q691 -40 696 -36Q701 -33 711 -34ZM890 64H882Q872 64 867 58Q862 52 862 43Q862 25 874 26Q877 27 879 27Q882 27 885 27Q894 27 899 25Q903 23 905 19Q908 15 911 7L913 0L861 -134Q856 -146 860 -152Q863 -159 873 -159H875Q894 -159 900 -142L932 -50L961 -141Q967 -159 986 -159Q996 -159 1000 -152Q1004 -146 1000 -134L946 19Q941 34 934 44Q927 54 917 59Q907 64 890 64ZM1122 2Q1096 3 1079 -9Q1062 -22 1062 -46Q1062 -62 1072 -74Q1082 -86 1098 -93Q1114 -100 1131 -100Q1139 -101 1145 -99Q1152 -97 1158 -94V-105Q1158 -119 1152 -123Q1146 -127 1136 -127Q1127 -127 1117 -125Q1108 -123 1099 -119Q1089 -115 1083 -116Q1076 -117 1071 -125Q1067 -133 1069 -140Q1072 -147 1081 -151Q1093 -156 1107 -160Q1121 -163 1136 -163Q1166 -163 1182 -150Q1198 -138 1198 -105V-36Q1198 -32 1198 -31Q1199 -26 1202 -25Q1205 -23 1208 -23Q1211 -22 1213 -22Q1215 -21 1215 -17Q1215 -11 1212 -6Q1208 -1 1200 0Q1197 1 1193 1Q1189 2 1184 2Q1165 2 1160 -11Q1144 0 1122 2ZM1121 -34Q1139 -35 1149 -40Q1160 -46 1159 -56Q1159 -64 1152 -66Q1144 -69 1134 -68Q1119 -67 1110 -60Q1101 -53 1102 -45Q1102 -40 1107 -36Q1111 -33 1121 -34ZM1299 0Q1278 0 1278 -20V-214Q1278 -235 1299 -235H1299Q1320 -235 1320 -214V-93L1361 -147Q1366 -154 1373 -158Q1380 -161 1386 -161Q1393 -161 1398 -157Q1403 -153 1403 -146Q1404 -139 1397 -130L1362 -87L1406 -25Q1411 -18 1410 -12Q1409 -6 1404 -2Q1400 2 1393 2Q1382 2 1377 -1Q1372 -3 1369 -9L1320 -81V-20Q1320 0 1299 0ZM1508 0Q1487 0 1487 -22V-137Q1487 -159 1508 -159Q1529 -159 1529 -137V-22Q1529 0 1508 0ZM1508 -183Q1497 -183 1490 -190Q1482 -198 1482 -209Q1482 -219 1490 -227Q1497 -234 1508 -234Q1518 -234 1525 -227Q1533 -219 1533 -209Q1533 -198 1525 -190Q1518 -183 1508 -183Z',
    x: 234 };
  var markN = 0;
  function markSvg(full) {
    var id = 'sasa-mk' + (++markN), all = '<path d="' + MARK.e + '"/><path d="' + MARK.b + '"/><path d="' + MARK.k + '"/>';
    var g = 'url(#' + id + ')', latin = !full ? '' : '<g transform="translate(' + MARK.x + ' 1345)"><path class="mk-ink" d="' + MARK.l +
      '" stroke-width="108"/><path class="mk-word" d="' + MARK.l + '"/></g>';
    return '<svg class="mk" viewBox="-190 -70 2400 ' + (full ? 1530 : 1200) + '" aria-hidden="true" focusable="false"><defs><linearGradient id="' + id +
      '" x1="0" y1="0" x2="0" y2="1"><stop offset="0" class="mk-a"/><stop offset=".62" class="mk-b"/></linearGradient></defs>' +
      '<g class="mk-ink" stroke-width="150" transform="translate(0 26)">' + all + '</g><g class="mk-edge" stroke-width="78">' + all + '</g>' +
      '<path d="' + MARK.e + '" fill="' + g + '" stroke="' + g + '" stroke-width="26" stroke-linejoin="round"/>' +
      '<path d="' + MARK.k + '" fill="' + g + '"/><path d="' + MARK.b + '" fill="' + g + '"/>' + latin + '</svg>';
  }
  // Every page writes its logo as text ("Sasayaki//STATS"), which stays the fallback without this script.
  // Swap in the mark and keep the page's own label, if it has one.
  function brand() {
    var logos = document.querySelectorAll('.logo[data-realm-home]');
    for (var i = 0; i < logos.length; i++) {
      var a = logos[i]; if (a.dataset.mark) continue;
      var label = (a.textContent.split('//')[1] || '').replace('囁き', '').trim();
      a.dataset.mark = '1';
      a.setAttribute('aria-label', 'Sasayaki' + (label ? ' ' + label : ' home'));
      a.innerHTML = markSvg(false) + (label ? '<span class="mk-label">' + escHtml(label) + '</span>' : '');
      if (!label) a.classList.add('mk-plain');
    }
  }

  // --- palette swap: one override of the accent trio, scoped to the sandbox realm ---------------
  // Every page themes off --pk/--pk2/--pk3, so this single rule recolors the entire UI. Higher
  // specificity than :root and injected late, so it wins the cascade without touching any page CSS.
  var style = document.createElement('style');
  style.textContent =
    // The accent token is --pk on the static HTML pages but --cyan/--pink on the PS-generated
    // dashboard/debug/intel pages (68 uses of --cyan there, all = rose #e4405f). Override both
    // families so the whole app recolors regardless of which page you're on. (--teal is left
    // alone — it's a real distinct teal on the library page, only rose-ish on the dashboard.)
    'html[data-realm="sandbox"]{--pk:#22d3ee;--pk2:#67e8f9;--pk3:rgba(34,211,238,.14);' +
      '--cyan:#22d3ee;--pink:#67e8f9;--coral:#0aa5c4}' +
    // --- theme tokens -------------------------------------------------------------------------
    // Alpha tokens: the sweep replaces hardcoded rgba(255,255,255,*) hover-fills/borders with these
    // so they flip to black-alpha in light mode. Declared here (injected last) so every page gets them.
    ':root{--a04:rgba(255,255,255,.04);--a08:rgba(255,255,255,.08);--a12:rgba(255,255,255,.12);--a18:rgba(255,255,255,.18)}' +
    // Light neutrals — override BOTH token families (--surf* on static pages, --surface* on wiki/PS).
    // html[data-theme=light] (0,1,1) beats :root (0,1,0), so this wins; accents are untouched here.
    'html[data-theme="light"]{--bg:color-mix(in oklab,var(--pk) 9%,#f3efef);--surf:#ffffff;--surf2:color-mix(in oklab,var(--pk) 7%,#efebeb);--surface:#ffffff;--surface2:#eceae4;' +
      '--line:rgba(0,0,0,.09);--line2:rgba(0,0,0,.15);--txt:#1f191b;--muted:#665c60;--dim:#7b7175;' +
      '--a04:rgba(0,0,0,.035);--a08:rgba(0,0,0,.06);--a12:rgba(0,0,0,.09);--a18:rgba(0,0,0,.14)}' +
    // Light accent tweaks (must follow the sandbox rule so the cyan variant wins in sandbox+light):
    // the subtle --pk3 wash is near-invisible on white, so deepen it a touch per realm.
    'html[data-theme="light"]{--pk3:rgba(228,64,95,.10)}' +
    'html[data-theme="light"][data-realm="sandbox"]{--pk3:rgba(34,211,238,.16)}' +
    /* nav chrome, themes automatically via var(--pk) */
    '#realmnav{display:flex;align-items:center;gap:5px;flex:1 1 auto;min-width:0;overflow-x:auto;overflow-y:hidden;scrollbar-width:none}' +
    '#realmnav::-webkit-scrollbar{height:0}' +
    '#realmnav :focus-visible,#sasa-rail :focus-visible{outline:2px solid var(--accent-ink,var(--pk2));outline-offset:-2px}' +
    '#realmnav .mobile-menu{font:14px var(--mid,sans-serif);color:var(--txt,#fff);padding:0 10px;min-height:38px;background:var(--a08);border:none;border-radius:8px;margin-left:auto;display:flex;align-items:center;gap:7px;cursor:pointer}' +
    '#realmnav .mobile-menu svg{width:16px;height:16px}' +
    '#realmnav .mobile-pages{margin:12px auto auto;width:min(420px,calc(100vw - 24px));max-height:min(64dvh,480px);background:var(--bg,#241a20);color:var(--txt,#fff);padding:14px;border:1px solid var(--line2,#55464d);border-radius:16px;box-sizing:border-box;box-shadow:0 16px 50px #0005}' +
    '#realmnav .mobile-pages::backdrop{background:#09050b99;backdrop-filter:blur(4px)}' +
    '#realmnav .mobile-pages .menu-head{display:flex;gap:12px;align-items:center;margin-bottom:12px;font:600 18px var(--mid,sans-serif)}' +
    '#realmnav .menu-head strong{margin-right:auto}#realmnav .menu-head button{margin:0;min-width:38px;justify-content:center}' +
    '#realmnav .menu-grid{display:grid;grid-template-columns:1fr 1fr;gap:5px}' +
    '#realmnav .menu-grid a{font-size:15px;padding:12px;color:var(--txt,#fff);background:var(--a08)}' +
    '#realmnav .menu-grid .player-tools-link{font:15px var(--mid,sans-serif);text-align:left;padding:12px;border:0;border-radius:8px;color:var(--txt,#fff);background:var(--a08);cursor:pointer}' +
    '#realmnav .menu-grid a.on{color:var(--accent-ink,var(--pk2));background:var(--pk3)}' +
    '#realmnav .menu-grid strong{grid-column:1/-1;font:13px var(--mid,sans-serif);color:var(--muted,#baa);margin:10px 0 4px}' +
    '@media(max-width:720px){#realmnav .rt-opt{min-height:38px;padding-inline:9px}#realmnav>a{padding:10px 8px}}' +
    '@media(max-width:720px){.topinner{height:auto!important;min-height:54px;flex-wrap:wrap;gap:8px;padding-top:8px;padding-bottom:8px}.topinner>#realmnav{order:20;flex-basis:100%;width:100%;max-width:100%;min-height:34px}}' +
    '#realmnav>*{flex:none}' +
    // realm switcher: a one-click sliding 2-state toggle (thumb slides left=Core / right=Sandbox).
    // The glowing thumb is the active realm; clicking the other side slides it and switches.
    '.realm-tgl{position:relative;display:grid;grid-template-columns:1fr 1fr;align-items:stretch;' +
      'background:var(--a08);border:0;border-radius:8px;cursor:pointer;user-select:none;' +
      'overflow:hidden;line-height:0}' +
    '.realm-tgl .rthumb{position:absolute;top:0;bottom:0;left:0;width:50%;background:var(--pk);' +
      'border-radius:8px;transition:transform .28s cubic-bezier(.16,1,.3,1);z-index:0}' +
    '.realm-tgl[data-realm="sandbox"] .rthumb{transform:translateX(100%)}' +
    '.realm-tgl .rt-opt{position:relative;z-index:1;appearance:none;-webkit-appearance:none;background:transparent;' +
      'border:none;cursor:pointer;font:12px/1 var(--mid,ui-monospace),Menlo,Consolas,monospace;' +
      'padding:8px 13px;color:var(--muted,#9aa);transition:color .2s}' +
    '.realm-tgl .rt-opt.on{color:var(--on-pk,#fff)}' +
    '@media (prefers-reduced-motion:reduce){.realm-tgl .rthumb{transition:none}}' +
    '#realmnav a{font:13.5px var(--mid,ui-monospace),Menlo,Consolas,monospace;padding:6px 9px;border-radius:8px;display:block;text-transform:lowercase;' +
      'color:var(--muted,#9aa);text-decoration:none;transition:color .15s,background .15s,transform .12s ease-out;' +
      'white-space:nowrap;position:relative;will-change:transform;transform-origin:50% 100%}' +
    '#realmnav a:hover{color:var(--txt,#fff);background:var(--a08)}' +
    '#realmnav a.on{color:var(--accent-ink,var(--pk2));background:var(--pk3)}' +
    // labels are written in capitals in BTNS; show them as words
    '#realmnav a::first-letter,#realmnav summary::first-letter,#sasa-rail a::first-letter,#sasa-rail summary::first-letter{text-transform:uppercase}' +
    '.theme-tgl{border:1px solid var(--line2);background:transparent;color:var(--muted);cursor:pointer;' +
      'width:30px;height:30px;border-radius:8px;font-size:15px;line-height:1;display:inline-flex;' +
      'align-items:center;justify-content:center;transition:color .15s,background .15s,border-color .15s}' +
    '.theme-tgl:hover{color:var(--txt);border-color:var(--muted);background:var(--a08)}' +
    // --- sidebar (left-rail) layout — realm.js-owned, zero per-page HTML edits ------------------
    // In sidebar mode realm.js builds #sasa-rail (fixed, full height) and renders the nav into it;
    // each page's own top bar stays put (logo + page tools) and is shifted right by the body pad,
    // so nothing per-page needs to change. Tokens fall back across the static (--surf) and
    // PS-generated (--surface) families so the rail themes correctly on every page.
    '#sasa-rail{display:none}' +
    'html[data-nav="sidebar"]:not([data-shell]) body{padding-left:210px}' +
    'html[data-nav="sidebar"] #sasa-rail{position:fixed;left:0;top:0;bottom:0;width:210px;z-index:60;' +
      'display:flex;flex-direction:column;gap:2px;padding:18px 0 14px 12px;box-sizing:border-box;overflow-y:auto;overflow-x:hidden;' +
      '--ground:var(--library-ground,var(--bg));background:var(--bg)}' +
    '#sasa-rail a.rail-head{display:block;padding:0;margin:0 26px 16px 8px;background:none}' +
    '#sasa-rail .rail-head .mk{display:block;width:100%;height:auto}' +
    '#sasa-rail .realm-tgl{width:auto;margin:0 12px 14px 0}' +
    '#sasa-rail .realm-tgl .rt-opt{padding:8px 13px}' +
    '#sasa-rail a,#sasa-rail summary{position:relative;display:block;margin-right:12px;padding:10px 12px;border-radius:9px;' +
      'font:14.5px/1.3 var(--mid,ui-monospace),Menlo,Consolas,monospace;color:var(--muted,#9aa);text-decoration:none;white-space:nowrap;' +
      'text-transform:lowercase;transition:color .15s}' +
    '#sasa-rail a:hover,#sasa-rail summary:hover{color:var(--txt,#fff)}' +
    '#sasa-rail a.on{margin-right:0;border-radius:9px 0 0 9px;color:var(--accent-ink,var(--pk2));background:var(--ground)}' +
    '#sasa-rail a.on::before,#sasa-rail a.on::after{content:"";position:absolute;right:0;width:9px;height:9px;pointer-events:none}' +
    '#sasa-rail a.on::before{bottom:100%;background:radial-gradient(circle at 0 0,transparent 8.5px,var(--ground) 9px)}' +
    '#sasa-rail a.on::after{top:100%;background:radial-gradient(circle at 0 100%,transparent 8.5px,var(--ground) 9px)}' +
    '#sasa-rail>*{flex:none}#sasa-rail .rail-spacer{flex:1 1 auto;min-height:10px}' +
    '#sasa-rail .theme-tgl{align-self:flex-start}' +
    // mobile: the rail folds back into a horizontal top strip (no fixed gutter eating the screen)
    '@media (max-width:720px){' +
      'html[data-nav="sidebar"]:not([data-shell]) body{padding-left:0}' +
      'html[data-nav="sidebar"] #sasa-rail{position:sticky;top:0;left:auto;bottom:auto;width:auto;' +
        'flex-direction:row;align-items:center;gap:5px;padding:8px 12px;overflow-x:auto;overflow-y:hidden;' +
        'border-right:none;border-bottom:1px solid var(--line,var(--a12))}' +
      '#sasa-rail .rail-head{padding:2px 8px 2px 0}' +
      '#sasa-rail .rail-spacer{display:none}' +
      '#sasa-rail a{flex:none}' +
      '#sasa-rail .realm-tgl{width:auto;margin-bottom:0}}' +
    // --- TECHNICAL group: the technical pages fold into one collapsible dropdown ---------------
    // Rail (sidebar): an accordion - the summary row reads as a nav row, members indent below a
    // guide line. Inline topbar: the same <details> expands the bar in place - no absolutely
    // positioned panel, because #realmnav clips overflow-y (a body portal would need JS).
    // .nav-items sets its own display so the author rule beats the UA's closed-details hiding.
    '#realmnav summary,#sasa-rail summary{cursor:pointer;list-style:none}' +
    '#realmnav summary::-webkit-details-marker,#sasa-rail summary::-webkit-details-marker{display:none}' +
    '#realmnav summary{text-transform:lowercase;font:13.5px var(--mid,ui-monospace),Menlo,Consolas,monospace;padding:6px 9px;border-radius:8px;color:var(--muted,#9aa);white-space:nowrap}' +
    '#realmnav summary:hover{color:var(--txt,#fff);background:var(--a08)}' +
    '#realmnav summary.on{color:var(--accent-ink,var(--pk2));background:var(--pk3)}' +
    '#sasa-rail summary.on{color:var(--accent-ink,var(--pk2))}' +
    '#realmnav summary::after,#sasa-rail summary::after{content:"+";opacity:.5;margin-left:7px;font-size:11px}' +
    '#realmnav .nav-group[open] summary::after,#sasa-rail .nav-group[open] summary::after{content:"−"}' +
    '.nav-items{display:none;flex-direction:column;gap:2px}' +
    '.nav-group[open] .nav-items{display:flex}' +
    '#realmnav .nav-items{margin-top:4px;padding:5px;border:1px solid var(--line2);border-radius:10px;background:var(--surf,var(--surface,#14110f));box-shadow:0 10px 30px rgba(0,0,0,.45);min-width:132px}' +
    '#realmnav .nav-items{position:fixed;top:0;left:0;margin-top:0;z-index:80}' +   /* topbar dropdowns: a fixed panel escapes the #realmnav overflow-y clip (:400) instead of expanding the bar in place; build() positions it under the summary */
    '#sasa-rail .nav-items{margin:2px 0 4px 14px}' +
    // the mark, in the rail and in each page's own .logo
    '.mk-ink{fill:var(--mk-ink);stroke:var(--mk-ink);stroke-linejoin:round}.mk-edge{fill:#fff;stroke:#fff;stroke-linejoin:round}.mk-word{fill:#fff}' +
    '.mk-a{stop-color:var(--pk2)}.mk-b{stop-color:var(--pk)}' +
    /* pages with no accent of their own (the ops dashboard) still get the brand rose; :where() lets any page override it */
    ':where(html){--pk:#e4405f;--pk2:#ff7a99;--pk3:rgba(228,64,95,.14);--a08:rgb(255 255 255 / .08);--a12:rgb(255 255 255 / .12)}' +
    ':root{--mk-ink:color-mix(in oklab,var(--pk) 16%,#070406)}html[data-theme="light"]{--mk-ink:color-mix(in oklab,var(--pk) 30%,#1c0a10)}' +
    '.logo[data-mark]{display:flex;align-items:center;gap:10px;flex:none}.logo .mk{display:block;height:36px;width:auto}' +
    '.logo .mk-label{font:900 15px/1 var(--play,sans-serif);letter-spacing:.02em;color:var(--txt)}' +
    // with the rail showing, the mark is already there: so a page's own logo goes, and its top strip too if nothing else is in it
    '@media(min-width:721px){html[data-nav="sidebar"] .logo[data-mark]{display:none}' +
      'html[data-nav="sidebar"] #realmnav,html[data-nav="sidebar"] .topbar:not(:has(.topinner>:not(.logo,#realmnav,script,style))){display:none}}';
  document.head.appendChild(style);

  // --- the standard nav ------------------------------------------------------------------------
  var BTNS = [
    { label: 'HOME',      path: '/home' },
    { label: 'LIBRARY',   path: '/library' },
    { label: 'DISCOVER',  path: '/discover' },
    { label: 'GALLERY',   path: '/gallery' },
    { label: 'WIKI',      path: '/wiki' },
    { label: 'IMPORT',    path: '/import' },
    // the technical pages fold into one dropdown instead of five flat rows
    { group: 'TECHNICAL', items: [
      { label: 'DASHBOARD', path: '/dashboard' },
      { label: 'STATS',   path: '/stats' },
      { label: 'HEALTH',  path: '/health' },
      { label: 'INTEL',   path: '/metrics' },
      { label: 'DEBUG',   path: '/debug' }
    ] },
    { label: 'SETTINGS',  path: '/settings' }
  ];
  var here = location.pathname.replace(/\/$/, '') || '/';

  // --- login gateway (docs/2026-10-02-login-design.md §5) ---------------------------------------
  // auth_gateway.py answers an expired/missing session with 401 + X-Sasayaki-Auth: required (fetch)
  // or a 302 to /login (a navigation). Either way the whole TAB must go to the login page -- a login
  // form inside the shell's iframe would never reach the top document -- with next = the top path.
  // Without a gateway (a plain -Serve run) /auth/me is a 404 and all of this stays inert.
  var nativeFetch = window.fetch;
  var auth = null;              // the /auth/me answer once it arrives (null = no gateway / not yet)
  var toLoginSent = false;
  function toLogin() {
    if (location.pathname === '/login' || toLoginSent) return;
    toLoginSent = true;
    try {
      var t = window.top.location;
      window.top.location.replace('/login?next=' + encodeURIComponent(t.pathname + t.search));
    } catch (e) { location.replace('/login'); }
  }
  function authMe() {
    return nativeFetch.call(window, '/auth/me', { cache: 'no-store', credentials: 'same-origin' })
      .then(function (r) { return r.status === 200 ? r.json() : null; });   // 404: no gateway
  }
  if (typeof nativeFetch === 'function' && !nativeFetch.__sasaAuth) {
    // (a) wrap fetch once: every page fetch that hits a dead session sends the tab to /login
    var authFetch = function () {
      return nativeFetch.apply(window, arguments).then(function (r) {
        try { if (r && r.status === 401 && r.headers.get('X-Sasayaki-Auth') === 'required') toLogin(); } catch (e) {}
        return r;
      });
    };
    authFetch.__sasaAuth = true;
    window.fetch = authFetch;
    // (b) <audio>/<video> cannot report a 401 -- they just fail. On a media error ask the gateway
    // whether the session is gone (error does not bubble, so listen in the capture phase).
    var mediaCheckAt = 0;
    window.addEventListener('error', function (e) {
      var t = e && e.target;
      if (typeof HTMLMediaElement === 'undefined' || !(t instanceof HTMLMediaElement)) return;
      var now = Date.now(); if (now - mediaCheckAt < 5000) return; mediaCheckAt = now;
      authMe().then(function (me) { if (me && me.configured && !me.authenticated) toLogin(); }, function () {});
    }, true);
  }
  // (c) who is signed in: drives the nav (pages this account may open + an Account link)
  if (typeof nativeFetch === 'function') {
    authMe().then(function (me) {
      if (!me || typeof me !== 'object') return;
      auth = me;
      window.SASA_AUTH = me;
      try { document.dispatchEvent(new CustomEvent('sasa:auth', { detail: me })); } catch (e) {}
      if (document.readyState !== 'loading') { build(); fixHome(); }   // else the DOMContentLoaded build picks it up
    }, function () {});
  }

  function build() {
    if(isShell)return; // shell chrome consumes theme tokens; the content frame owns navigation UI.
    var inline = document.getElementById('realmnav');
    var sidebar = document.documentElement.dataset.nav === 'sidebar' && !(window.matchMedia && window.matchMedia('(max-width:720px)').matches);
    // theme toggle opt-in is declared on the inline #realmnav (data-theme-host); honor it in either mode.
    var themeHost = inline && inline.hasAttribute('data-theme-host');
    var rail = document.getElementById('sasa-rail');
    var host;
    if (sidebar) {
      if (inline) inline.innerHTML = '';            // vacate the inline strip — nav lives in the rail
      if (!rail) { rail = document.createElement('nav'); rail.id = 'sasa-rail'; rail.setAttribute('aria-label', 'primary'); document.body.appendChild(rail); }
      host = rail; host.innerHTML = '';
      var hd = document.createElement('a'); hd.className = 'rail-head'; hd.setAttribute('data-realm-home', ''); hd.setAttribute('aria-label', 'Sasayaki home');
      hd.innerHTML = markSvg(true); host.appendChild(hd);
    } else {
      if (rail) rail.remove();                       // switched back to topbar — drop the rail
      if (!inline) return;
      host = inline; host.innerHTML = '';
    }

    var tgl = document.createElement('div');
    tgl.className = 'realm-tgl';
    tgl.setAttribute('data-realm', realm);
    tgl.title = 'switch realm';
    var thumb = document.createElement('span'); thumb.className = 'rthumb'; tgl.appendChild(thumb);
    [['core', 'Core'], ['sandbox', 'Sandbox']].forEach(function (o) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'rt-opt' + (o[0] === realm ? ' on' : '');
      b.setAttribute('data-r', o[0]);
      b.textContent = o[1];
      b.addEventListener('click', function () { if (o[0] !== realm) switchRealm(o[0]); });
      tgl.appendChild(b);
    });
    host.appendChild(tgl);

    var signedIn = !!(auth && auth.authenticated);
    function mayOpen(b) {
      // signed in through the gateway: only the pages this account may open
      return !signedIn || !Array.isArray(auth.pages) || auth.pages.indexOf(b.path) !== -1;
    }
    function navLink(b) {
      var a = document.createElement('a');
      a.href = window.realmUrl(b.path);
      a.textContent = b.label;
      if (here === b.path || here.indexOf(b.path + '/') === 0) {a.className = 'on';a.setAttribute('aria-current','page');}
      return a;
    }
    BTNS.forEach(function (b) {
      if (b.group) {
        var items = b.items.filter(mayOpen);
        if (!items.length) return;                  // every member filtered out: hide the group
        var det = document.createElement('details');
        det.className = 'nav-group';
        var sum = document.createElement('summary');
        sum.textContent = b.group;
        if (items.some(function (it) { return here === it.path || here.indexOf(it.path + '/') === 0; })) sum.className = 'on';
        det.appendChild(sum);
        var panel = document.createElement('div');
        panel.className = 'nav-items';
        items.forEach(function (it) { panel.appendChild(navLink(it)); });
        det.appendChild(panel);
        host.appendChild(det);
        if (!sidebar) {
          det.addEventListener('toggle', function () {
            if (!det.open) return;
            closeNavDrops(det);                       // one dropdown open at a time
            var r = sum.getBoundingClientRect();
            panel.style.left = Math.max(8, Math.min(r.left, window.innerWidth - panel.offsetWidth - 8)) + 'px';
            panel.style.top = (r.bottom + 4) + 'px';
          });
        }
        return;
      }
      if (!mayOpen(b)) return;
      host.appendChild(navLink(b));
    });
    // on a phone the menu is a strip that scrolls sideways: start it at the page you are on
    if (!sidebar && window.requestAnimationFrame) window.requestAnimationFrame(function () {
      var cur = host.querySelector('a.on,summary.on'); if (!cur || host.scrollWidth <= host.clientWidth) return;
      var c = cur.getBoundingClientRect(), box = host.getBoundingClientRect();
      if (c.right > box.right || c.left < box.left) host.scrollLeft += c.left - box.left - (box.width - c.width) / 2;
    });
    // topbar dropdowns (fixed panels): one open at a time; close on outside click / Esc / scroll / resize.
    function closeNavDrops(except) {
      var gs = document.querySelectorAll('#realmnav .nav-group[open]');
      for (var i = 0; i < gs.length; i++) if (gs[i] !== except) gs[i].open = false;
    }
    if (!window.__sasaNavDrop) {
      window.__sasaNavDrop = 1;
      document.addEventListener('click', function (e) {
        var t = e.target;
        if (t && t.closest && t.closest('#realmnav .nav-group')) return;
        closeNavDrops(null);
      });
      document.addEventListener('keydown', function (e) {
        if (e.key !== 'Escape') return;
        var open = document.querySelector('#realmnav .nav-group[open]');
        var s = open && open.querySelector('summary');
        closeNavDrops(null);
        if (s) { try { s.focus(); } catch (err) {} }
      });
      window.addEventListener('scroll', function () { closeNavDrops(null); }, true);
      window.addEventListener('resize', function () { closeNavDrops(null); });
    }
    if (signedIn) {
      // target=_top: the account page belongs to the whole tab, never the shell's frame
      var acct = document.createElement('a');
      acct.href = '/account';
      acct.target = '_top';
      acct.textContent = 'ACCOUNT';
      acct.title = 'Account' + (auth.username ? ': ' + auth.username : '');
      host.appendChild(acct);
    }

    // theme toggle — only on pages that opt in via data-theme-host (the 6 web pages; NOT the
    // PS-generated dashboard/debug/intel, which stay dark until their own reskin). In the rail it
    // sits at the bottom, pushed down by a flex spacer.
    if (themeHost) {
      if (sidebar) { var sp = document.createElement('div'); sp.className = 'rail-spacer'; host.appendChild(sp); }
      var tg = document.createElement('button');
      tg.className = 'theme-tgl';
      tg.title = 'light / dark';
      tg.setAttribute('aria-label','Toggle light and dark theme');
      tg.textContent = window.SASA_THEME === 'light' ? '☾' : '☀';
      tg.addEventListener('click', function () { window.toggleTheme(); });
      host.appendChild(tg);
    }
    if (!sidebar && navBreakpoint && navBreakpoint.matches && typeof HTMLDialogElement!=='undefined') {
      // Keep the Library a tap away. Move the existing permission-filtered links
      // into a native dialog so narrow screens never cut the menu off mid-link.
      const open=document.createElement('button'),menu=document.createElement('dialog');
      open.className='mobile-menu';open.type='button';open.setAttribute('aria-haspopup','dialog');
      open.innerHTML='<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><path d="M2 4h16M2 10h16M2 16h16"/></svg>Menu';
      menu.className='mobile-pages';menu.setAttribute('aria-label','Navigation');
      menu.innerHTML='<div class="menu-head"><strong>Menu</strong><button class="mobile-menu" type="button" aria-label="Close menu">×</button></div><div class="menu-grid"></div>';
      const grid=menu.lastElementChild,head=menu.firstElementChild;
      const library=Array.from(host.querySelectorAll('a')).find(a=>a.pathname==='/library');
      const technical=[];
      for(const node of Array.from(host.children)){
        if(node===tgl)continue;
        if(node.classList.contains('theme-tgl'))head.insertBefore(node,head.lastElementChild);
        else if(node.tagName==='DETAILS'){
          const label=document.createElement('strong');label.textContent='Technical';
          technical.push(label,...node.querySelectorAll('a'));node.remove();
        }else grid.appendChild(node);
      }
      if(library)host.appendChild(library.cloneNode(true));
      if(window.SASA_EMBEDDED){
        const tools=document.createElement('button');
        tools.type='button';tools.className='player-tools-link';tools.textContent='Player tools';
        tools.onclick=()=>{menu.close();post({type:'intent',op:'openPlayerTools',realm});};
        grid.append(tools);
      }
      grid.append(...technical);
      open.onclick=()=>menu.showModal();
      head.lastElementChild.onclick=()=>menu.close();
      menu.addEventListener('click',e=>{
        if(e.target.closest('a'))menu.close();
        if(e.target===menu){
          const box=menu.getBoundingClientRect();
          if(e.clientX<box.left||e.clientX>box.right||e.clientY<box.top||e.clientY>box.bottom)menu.close();
        }
      });
      host.append(open,menu);
    } else if (!sidebar) initDock(host);
  }

  // --- dock magnification (macOS-dock style, magicui.design/docs/components/dock ported to ---
  // vanilla): nav buttons scale up as the cursor nears and settle back as it leaves. The CSS
  // transition on transform (.12s ease-out) smooths the per-mousemove target updates into a
  // spring-ish glide. Hover-capable pointers only (phones keep static buttons), and skipped
  // entirely under prefers-reduced-motion. transform-origin is 50% 100% (set in the injected
  // CSS above), so the horizontal center never shifts under scale — getBoundingClientRect's
  // center X stays stable and the distance math needs no untransformed-layout bookkeeping.
  function initDock(host) {
    try {
      if (!matchMedia('(hover: hover) and (pointer: fine)').matches) return;
      if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    } catch (e) { return; }
    var MAG = 1.3, DIST = 110;    // peak scale; px falloff radius (magicui: magnification/distance)
    var links = host.querySelectorAll('a');
    host.addEventListener('mousemove', function (e) {
      for (var i = 0; i < links.length; i++) {
        var r = links[i].getBoundingClientRect();
        var d = Math.abs(e.clientX - (r.left + r.width / 2));
        var f = d >= DIST ? 0 : Math.cos((d / DIST) * Math.PI / 2);   // smooth cosine falloff
        var s = 1 + (MAG - 1) * f;
        links[i].style.transform = s > 1.005 ? 'scale(' + s.toFixed(3) + ')' : '';
        links[i].style.zIndex = s > 1.1 ? '2' : '';
      }
    });
    host.addEventListener('mouseleave', function () {
      for (var i = 0; i < links.length; i++) { links[i].style.transform = ''; links[i].style.zIndex = ''; }
    });
  }

  function switchRealm(next) {
    try { localStorage.setItem('sasa_realm', next); } catch (e) {}
    var u = new URL(location.href);
    u.searchParams.set('realm',next);
    window.sasaNavigate(u.pathname + u.search + u.hash);
  }

  // realm-aware logo/home: core -> landing page "/home", sandbox -> "/sandbox" pipeline overview.
  // Any element marked data-realm-home gets its href retargeted.
  function fixHome() {
    var homes = document.querySelectorAll('[data-realm-home]');
    for (var i = 0; i < homes.length; i++) homes[i].setAttribute('href', SANDBOX ? '/sandbox' : '/home');
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { build(); brand(); fixHome(); });
  } else { build(); fixHome(); }
  brand();   // this script sits right after the logo, so the mark is there on the first paint
})();
