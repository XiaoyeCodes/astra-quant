/* One on-screen quote subscription. Never advances the strategy or changes closed bars. */
(() => {
  'use strict';
  const fresh=q=>q && Number.isSafeInteger(q.ts) && Date.now()-q.ts>=-1500 && Date.now()-q.ts<=5000;
  function create(paint){
    let session=null, target='';
    function stop(){
      if(!session) return;
      clearInterval(session.timer);
      clearTimeout(session.expiry);
      session.request?.abort();
      session=null;
    }
    async function tick(s){
      if(s!==session || s.request)return;
      const req=new AbortController();
      s.request=req;
      const timeout=setTimeout(()=>req.abort(),1800);
      let q;
      try{
        const resp=await fetch('/api/v2/quote?symbol='+encodeURIComponent(s.symbol),{cache:'no-store',signal:req.signal});
        if(resp.ok) q=await resp.json();
      }catch{/* The next tick retries the local service. */}
      finally{clearTimeout(timeout);s.request=null;}
      if(s!==session || document.hidden)return;
      if(q?.symbol!==s.symbol) q=null;
      if(q?.status==='ok' && fresh(q) && Number.isFinite(q.last) && q.last>0 &&
         Number.isFinite(q.change) && q.change>=-1 && ['rest','ws'].includes(q.source) && q.ts>=s.latest){
        s.latest=q.ts;
        s.quote=q;
        s.status=q.source;
        clearTimeout(s.expiry);
        // A suspended or stalled local request cannot extend the lifetime of the last tick.
        s.expiry=setTimeout(()=>{
          if(session!==s || s.quote!==q)return;
          s.quote=null;
          s.status='stale';
          paint(s.symbol,null,s.status);
        },Math.max(0,5001+q.ts-Date.now()));
      }else if(!fresh(s.quote) || q?.status==='disabled'){
        s.quote=null;
        s.status=['disabled','connecting'].includes(q?.status)?q.status:'stale';
      }
      if(s.status==='disabled')clearInterval(s.timer);
      paint(s.symbol,s.quote,s.status);
    }
    function watch(symbol){
      target=symbol;
      if(!target || document.hidden){
        stop();
        return;
      }
      if(target!==session?.symbol){
        stop();
        const s=session={symbol:target,quote:null,status:'connecting',latest:0,request:null};
        s.timer=setInterval(()=>tick(s),1000);
        tick(s);
      }
      if(session.quote && !fresh(session.quote)){session.quote=null;session.status='stale';}
      paint(target,session.quote,session.status);
    }
    function pin(symbol){
      watch('');
      paint(symbol,null,'aligned');
    }
    document.addEventListener('visibilitychange',()=>watch(target));
    window.addEventListener('pagehide',stop);
    window.addEventListener('pageshow',e=>{if(e.persisted)watch(target);});
    return {watch,pin};
  }
  window.StudioQuotes={create};
})();
