/* One listening writer per browser origin. Web Locks provide exclusive ownership. On insecure
 * LAN origins, the fallback uses a short storage lease: delayed claim confirmation, unique fencing
 * tokens, expiry/renewal, and a fresh ownership check immediately before every send. It is browser
 * coordination, not cross-device/server deduplication; localStorage offers no atomic CAS. */
(function(host){
  'use strict';
  function create(options={}){
    const now=options.now||Date.now,setTimer=options.setTimeout||setTimeout,clearTimer=options.clearTimeout||clearTimeout;
    const token=options.random||(()=>host.crypto&&host.crypto.randomUUID?host.crypto.randomUUID():Date.now().toString(36)+Math.random().toString(36).slice(2));
    const key=options.name||'sasa-listening-lease-v2',ttl=options.ttl||5000,settle=options.settle||100,retry=options.retry||500;
    let locks=Object.prototype.hasOwnProperty.call(options,'locks')?options.locks:host.navigator&&host.navigator.locks;
    let storage=options.storage;
    if(!Object.prototype.hasOwnProperty.call(options,'storage'))try{storage=host.localStorage;}catch(_){}
    const owner=token();let fence=null,wanted=false,held=false,pending=false,timer=null,releaseLock=null,unavailable=false;
    let backend=locks&&typeof locks.request==='function'?'locks':'storage';
    function setHeld(value){if(held===value)return;held=value;if(options.onChange)options.onChange(value);}
    function fail(){clearTimer(timer);timer=null;fence=null;pending=false;setHeld(false);unavailable=true;if(options.onUnavailable)options.onUnavailable();}
    function read(){if(!storage)throw Error('Storage unavailable');const raw=storage.getItem(key);if(!raw)return null;
      try{const value=JSON.parse(raw);return value&&typeof value.token==='string'&&Number.isFinite(value.expires)?value:null;}catch(_){return null;}}
    function schedule(delay=retry){clearTimer(timer);if(wanted&&!unavailable)timer=setTimer(acquire,delay);}
    function owns(){
      if(!wanted||!held||unavailable)return false;
      if(backend==='locks')return true;
      try{const current=read();if(current&&current.owner===owner&&current.token===fence&&current.expires>now())return true;
        fence=null;setHeld(false);schedule();return false;
      }catch(_){fail();return false;}
    }
    function renew(){
      if(!owns())return;
      try{
        storage.setItem(key,JSON.stringify({owner,token:fence,expires:now()+ttl}));
        // A concurrently resumed claimant may have fenced us out. Check again before credit.
        const current=read();if(!current||current.token!==fence){setHeld(false);schedule();return;}
        timer=setTimer(renew,Math.min(1000,ttl/3));
      }catch(_){fail();}
    }
    function acquireStorage(){
      try{
        const current=read();if(current&&current.expires>now()){schedule();return;}
        fence=token();const claim=fence;pending=true;
        storage.setItem(key,JSON.stringify({owner,token:claim,expires:now()+ttl}));
        timer=setTimer(()=>{
          pending=false;if(!wanted||fence!==claim)return;
          try{const check=read();if(check&&check.owner===owner&&check.token===claim&&check.expires>now()){
              setHeld(true);timer=setTimer(renew,Math.min(1000,ttl/3));
            }else{fence=null;schedule();}
          }catch(_){fail();}
        },settle);
      }catch(_){fail();}
    }
    function acquire(){
      if(!wanted||held||pending||unavailable)return;
      if(backend==='storage'){acquireStorage();return;}
      pending=true;
      let request;
      try{request=locks.request(key,{mode:'exclusive',ifAvailable:true},async lock=>{
        pending=false;if(!wanted)return;
        if(!lock){schedule();return;}
        await new Promise(resolve=>{releaseLock=resolve;setHeld(true);});
        releaseLock=null;setHeld(false);if(wanted)schedule();
      });}catch(_){pending=false;backend='storage';acquireStorage();return;}
      Promise.resolve(request).catch(()=>{pending=false;backend='storage';if(wanted)acquireStorage();});
    }
    function start(){if(unavailable)return false;wanted=true;if(!held&&!pending)acquire();return owns();}
    function run(write){if(!owns())return false;write();return true;}
    function stop(){
      wanted=false;clearTimer(timer);timer=null;pending=false;setHeld(false);
      if(releaseLock){const release=releaseLock;releaseLock=null;release();}
      if(backend==='storage'&&fence){try{const current=read();if(current&&current.owner===owner&&current.token===fence)storage.removeItem(key);}catch(_){} }
      fence=null;
    }
    return {start,owns,run,stop,status:()=>({backend,wanted,held:owns(),unavailable})};
  }
  if(typeof module!=='undefined'&&module.exports)module.exports={create};else host.SasaListeningLease={create};
})(typeof window==='object'?window:globalThis);
