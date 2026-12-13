/* Studio binding for the original ASTRA instruments. All data requests are read-only. */
(() => {
  'use strict';
  const A=window.ASTRA, model=window.CockpitModel, $=A.$, esc=A.esc, root=$('cockpit');
  const H=3600000, fmt=A.fmt, pc=x=>Number.isFinite(x)?fmt(100*x,2)+'%':'—';
  const stamp=t=>Number.isFinite(t)?new Date(t).toISOString().slice(5,16).replace('T',' '):'—';
  const put=(id,v)=>$(id).textContent=v;
  const html=(id,v)=>$(id).innerHTML=v;
  const ratio=(v,total)=>total>0?fmt(v/total*100,0)+'%':'—';
  const cell=(k,v)=>'<div><dt>'+esc(k)+'</dt><dd>'+esc(v)+'</dd></div>';
  const list=items=>items.map(([k,v])=>cell(k,v)).join('');
  const tag=x=>x>0?'pos':x<0?'neg':'';
  const muted=v=>'<div class="deck-muted">'+esc(v)+'</div>';
  const actions={buy:'买',sell:'卖'};
  const logged={order:'委托',signal:'信号',fill:'成交',reject:'拒单',cancel:'撤单',risk:'保护',flat:'清空',blocked:'残仓',pause:'暂停',resume:'恢复',sealed:'封存',eligible:'重评',cooldown:'冷却'};
  const modules={halo:{mod:A.Halo,canvas:$('halo')},holo:{mod:A.Holo,canvas:$('tower')}};
  const pressed=(node,value)=>node.setAttribute('aria-pressed',String(!!value));
  const tracker=new WeakMap();
  const observer='IntersectionObserver' in window?new IntersectionObserver(es=>{
    for(const e of es) { const state=tracker.get(e.target); if(state) state.visible=e.isIntersecting; }
  },{rootMargin:'90px'}):null;
  A.deckVisible=(el,t,rate=30)=>{
    if(root.hidden||document.hidden) return false;
    let entry=tracker.get(el);
    if(!entry){entry={visible:true,at:-Infinity};tracker.set(el,entry);observer?.observe(el);}
    if(!entry.visible||t-entry.at<1000/rate) return false;
    entry.at=t;return true;
  };
  A.deckWheel=e=>!e.ctrlKey&&!e.metaKey&&(root.classList.contains('immersive')||e.currentTarget===document.activeElement);
  A.deckTime=(t,step)=>{
    const iso=new Date(t).toISOString();
    if(step===60000)return iso.slice(11,16);
    if(step>=24*H)return iso.slice(5,10);
    return iso.slice(8,10)+'日'+iso.slice(11,13)+'时';
  };
  // Fit the default camera between the side panels. On mobile the panels sit below it.
  A.deckFov=(rect,style)=>{
    const rail=root.querySelector('.hud-tl');
    const gap=rail.offsetWidth && matchMedia('(min-width:941px)').matches
      ? rect.width-2*(rail.offsetWidth+rail.offsetLeft+6) : rect.width;
    const cone=style==='halo'?22/30:30/28;
    return Math.max(style==='halo'?40:36,360/Math.PI*Math.atan(cone*rect.height/(2*Math.max(1,gap))));
  };
  A.viewStyle=A.viewStyle==='holo'?'holo':'halo';
  A.camMode=A.camMode==='follow'?'follow':'orbit';
  A.reduceMotion=!!A.store.get('studio.reduced',A.reduceMotion);
  let data=null,context=null,chosen='',ledger='trades',minute=false,request=0,sourceVersion=0,waiting=false;
  let polling=null,bookTimer=null,doc=null,documentKey='',init=false,tip='',active=null;
  let aligned=null,alignRequest=0,aligning=false;
  function detach(){
    alignRequest++;aligned=null;aligning=false;
  }
  function hide(){
    root.hidden=true;document.documentElement.classList.remove('has-deck');
    root.classList.remove('immersive');pressed($('deckWide'),false);put('deckWide','沉浸');
    $('deckToggle').href='#cockpit';put('deckToggle','科幻驾驶舱');
    clearTimeout(polling);clearTimeout(bookTimer);request++;sourceVersion++;
    minute=false;waiting=false;tip='';detach();context=null;data=null;stopScene();
  }
  function stopScene(){
    if(active) active.mod?.setActive(false);
    active=null;
    for(const entry of Object.values(modules)) entry.canvas.hidden=true;
    $('deckCanvas').hidden=true;$('towerFallback').hidden=true;
  }
  function controls(){
    for(const b of root.querySelectorAll('[data-style]')) pressed(b,b.dataset.style===A.viewStyle);
    for(const b of root.querySelectorAll('[data-unit]')) pressed(b,b.dataset.unit===(minute?'minute':String(aligned?.hours||context?.interval)));
    $('deckAlign').hidden=!doc;
    pressed($('deckAlign'),aligned);
    $('deckAlign').disabled=aligning;
    put('deckAlign',aligning?'读取中…':aligned?'返回行情':'对齐账本');
    for(const b of root.querySelectorAll('[data-ind]')) pressed(b,A.vis[b.dataset.ind]);
    pressed($('deckStill'),A.reduceMotion);
    const follow=A.camMode==='follow',tower=A.viewStyle==='holo';
    pressed($('deckCam'),follow);put('deckCam',tower?'镜头居中':'跟随价格');
    $('deckTrack').hidden=!(follow&&tower);pressed($('deckTrack'),A.holoTrack);
    put('guide',follow?(tower&&!A.holoTrack?'居中镜头':data?.overlay.live?'跟随现价':'跟随收盘价'):A.reduceMotion?'手动旋转':'自动环绕');
  }
  function scene(){
    if(!data||root.hidden) return;
    const s=data.overlay,rows=s.candles,last=rows.at(-1);
    A.state=s;
    controls();
    if(!last){
      stopScene();
      $('stageWait').hidden=false;
      html('stageWait',waiting?'正在读取公开分钟线…':'暂无可显示的已收盘行情。<a href="#plain">查看常规行情与同步选项 →</a>');
      put('skyLabel','');return;
    }
    $('stageWait').hidden=true;
    const entry=modules[A.viewStyle];
    const n=A.viewStyle==='halo'?72:64;
    put('skyLabel',(aligned?'账本 · ':'')+s.focus.symbol.slice(0,-4)+' / USDT　·　'+period(s.step)+'　·　'+Math.min(rows.length,n)+' 根');
    if(active && active!==entry) stopScene();
    if(entry.ok===undefined){
      entry.canvas.hidden=false;
      try {
        // Some embedded browsers disable WebGL. Avoid starting a renderer that cannot draw.
        const probe=document.createElement('canvas');
        const gl=window.THREE&&entry.mod&&(probe.getContext('webgl2')||probe.getContext('webgl'));
        entry.ok=!!gl && entry.mod.init(entry.canvas);
        gl?.getExtension('WEBGL_lose_context')?.loseContext();
      }catch{entry.ok=false;}
    }
    $('towerFallback').hidden=!!entry.ok;
    if(entry.ok){
      $('deckCanvas').hidden=true;entry.canvas.hidden=false;
      if(active!==entry) { entry.mod.setActive(true);active=entry; }
      else entry.mod.update(s);
    }else{
      entry.canvas.hidden=true;$('deckCanvas').hidden=false;
      A.Projection.update(s);
    }
  }
  function period(step){return step===60000?'1min':step===24*H?'1D':step/H+'H';}
  function value(id,x,signed=false){
    const node=$(id);
    const str=signed?A.fmtSigned(x):fmt(x);
    node.classList.toggle('loss',signed&&x<0);
    node.classList.toggle('big',str.length>10);
    node.innerHTML=esc(str).replace(/(\.[0-9]+)$/,'<span>$1</span>');
  }
  function spark(s){
    const values=s.doc?[s.metrics.initial,...s.doc.curve.map(x=>x.equity)]:[];
    if(values.length<2){html('eqSpark',muted(s.doc?'等待第一根收盘':'选择一份回测或模拟账户'));return;}
    const lo=Math.min(...values),hi=Math.max(...values),y=x=>hi===lo?21:40-36*(x-lo)/(hi-lo);
    const path=values.map((v,i)=>(i?'L':'M')+((i*248)/(values.length-1)).toFixed(1)+' '+y(v).toFixed(1)).join('');
    const col=values.at(-1)>=values[0]?A.C.bull:A.C.bear;
    html('eqSpark','<svg viewBox="0 0 248 44" preserveAspectRatio="none" aria-label="账本收盘权益"><path d="'+path+'L248 44H0Z" fill="'+col+'" opacity=".1"/><path d="'+path+'" stroke="'+col+'" fill="none" stroke-width="1.4"/><path d="M0 '+y(values[0])+'h248" stroke="#a4b4c677" stroke-dasharray="2 4"/></svg>');
  }
  function quote(q,status){
    const s=data;
    if(!s||root.hidden||!context || (q && (aligned||aligning||q.symbol!==s.focus.symbol)))return;
    const view=s.overlay, prev=view.ticker?.last, price=q?.last??s.ticker?.last;
    const changed=price!==prev, switched=!!view.live!==!!q;
    const state=$('quoteState'), clock=$('quoteTime');
    state.dataset.feed=status;
    state.textContent=({ws:'实时 1s',rest:'备用报价',connecting:'连接中',stale:'行情延迟',
      disabled:'仅收盘',aligned:aligning?'读取中':'账本收盘'})[status];
    state.title=q?'Bitget 现货最近成交价，时间为交易所报价时间。下方为已收盘 K 线或盘口。':
      (aligned?'价格已固定在账本收盘时点':'暂无实时价，显示最近一根已收盘 K 线');
    clock.textContent=q?new Date(q.ts).toISOString().slice(11,19)+' UTC':s.ticker?period(s.step)+' 收盘':'';
    if(q) clock.dateTime=new Date(q.ts).toISOString();
    else clock.removeAttribute('datetime');
    if(changed || switched || A.state!==view) value('lastPx',price);
    if(q && view.live && changed && !A.reduceMotion && A.state===view){
      $('lastPx').animate?.([{color:price>prev?'#86d4ff':'#ffab8b'},{}],{duration:480});
    }
    const span=Math.max(1,Math.round(24*H/s.step)),day=s.candles.at(-span-1);
    const base=day||s.candles.at(-2),change=q?.change??(base?price/base[4]-1:null);
    $('lastChg').className=tag(change);
    put('lastChg',change!==null?A.fmtPct(change*100)+' '+(q||day?'24H':'上一根'):'等待行情');
    // Only this visual layer follows ticks. The closed series and account snapshot stay intact.
    view.live=!!q;
    view.ticker=q||s.ticker;
    if(A.state===view && s.candles.length && (changed||switched)){
      if(switched)controls();
      if(active)active.mod.refreshQuote(view);
      else A.Projection.update(view);
    }
  }
  function hud(s){
    const m=s.metrics,last=s.candles.at(-1),name=s.focus.symbol;
    const quote=s.ticker,book=s.book;
    const pending=s.orders.filter(o=>o.side==='buy').length;
    const gross=s.exposure/s.equity;
    put('eqKind',s.doc?s.label+'权益':'模拟权益');
    value('eqValue',s.equity);
    html('deckStats',list([['收益率',pc(m?.total)],['已实现',m?A.fmtSigned(s.realized):'—'],['胜率',pc(m?.winRate)],['最大回撤',pc(m?.maxDD)]]));
    spark(s);put('deckDate',s.doc?'账本截至 '+stamp(s.ts)+' UTC':'无活动账本');
    value('upnlValue',m?s.openPnl:null,true);
    html('deckExposure',list([['持仓',m?s.positions.length+' 笔':'—'],['买 / 卖',m?pending+' / '+(s.orders.length-pending):'—'],
      ['现金',m?A.fmtCompact(s.cash):'—'],['持仓价值',m?A.fmtCompact(s.exposure):'—']]));
    $('grossBar').style.width=(m?Math.max(0,Math.min(100,100*gross)):0)+'%';
    put('grossText','仓位 '+(m?pc(gross):'—'));put('bookState',s.status);
    html('deckLegs',s.legs.length?s.legs.map(leg=>'<span>'+esc(leg.label)+' '+leg.weight+'%</span>').join(''):'<a href="#lab">创建策略组合 ↗</a>');
    $('focusSel').value=name;
    const readings=book?[['买一',fmt(quote.bid)],['卖一',fmt(quote.ask)],['点差',fmt(quote.ask-quote.bid,2)]]:
      [[period(s.step)+' 开盘',fmt(last?.[1])],['高 / 低',last?fmt(last[2])+' / '+fmt(last[3]):'—'],['成交量',last?A.fmtCompact(last[5]):'—']];
    html('deckQuotes',list([...readings,['收盘 UTC',stamp(s.end)]]));
    const buys=s.trades.filter(x=>x.side==='buy'),sells=s.trades.filter(x=>x.side==='sell');
    const totalCost=(xs,k='cost')=>xs.reduce((n,x)=>n+x[k],0);
    const bv=totalCost(buys),sv=totalCost(sells),turn=bv+sv;
    value('flowVol',m?turn:null);
    put('flowScope',s.short?'最近 200 条事件内成交额 · USDT':'账本累计成交额 · USDT');
    html('deckTrades',list([['买入',m?buys.length+' 笔':'—'],['卖出',m?sells.length+' 笔':'—'],
      ['手续费',fmt(s.short?totalCost(s.trades,'fee'):m?.fees)],['滑点',fmt(s.short?totalCost(s.trades,'slippage'):m?.slippage)]]));
    $('flowBar').classList.toggle('split-bar',turn>0);
    $('flowBar').firstElementChild.style.width=(turn?bv/turn*100:0)+'%';
    put('buyRatio','买 '+ratio(bv,turn));put('sellRatio','卖 '+ratio(sv,turn));
    html('flowList',s.trades.slice(-3).reverse().map(x=>'<div><b class="'+(x.side==='buy'?'pos':'neg')+'">'+actions[x.side]+' '+x.symbol.slice(0,-4)+'</b><span>'+A.fmtAmt(x.qty)+' @ '+fmt(x.price)+'</span><time>'+stamp(x.ts).slice(6)+'</time></div>').join('')||'暂无模拟成交');
    const link=$('deckOpen');link.href=s.doc?'#'+(s.mode==='report'?'report/':'books/')+s.doc.id:'#lab';
    link.textContent=s.doc?(s.mode==='report'?'查看回测 ↗':'查看账户 ↗'):'创建研究 ↗';
    const warning=tip||s.doc?.issue;
    const note=warning|| (minute&&s.step!==60000?'分钟行情加载中，暂显缓存':s.doc?
      (s.timed?'收盘与账本一致，委托线表示参考价':'行情与账本分开显示，未叠加历史委托'):'未选择账本，仅展示公开行情');
    put('deckNote',note+(s.short?' · 成交样本限最近 200 条事件':''));
    $('deckNote').className=warning?'warn':'';
  }
  function records(s){
    const name=id=>s.legs.find(x=>x.id===id)?.label||s.statusData.catalog[id]?.label||'组合';
    const log=s.doc?.events||[];
    const t=s.trades.slice().reverse();
    const rows={orders:s.orders,positions:s.positions,trades:t};
    const heads={orders:['策略','标的','方向','数量','参考价'],positions:['策略','标的','数量','含费成本价','未实现'],trades:['时间 UTC','策略','标的','方向','成交价','数量','手续费']};
    const side=x=>actions[x.side]+(x.partial?' · 部分':x.emergency?' · 保护':'');
    const fields={
      orders:x=>[name(x.leg),x.symbol,side(x),A.fmtAmt(x.amount),fmt(x.price)],
      positions:x=>[name(x.leg),x.symbol,A.fmtAmt(x.size),fmt(x.entry),A.fmtSigned(x.upnl)],
      trades:x=>[stamp(x.ts),name(x.leg),x.symbol,side(x),fmt(x.price),A.fmtAmt(x.qty),fmt(x.fee,4)]
    };
    for(const b of root.querySelectorAll('[data-ledger]')){
      const key=b.dataset.ledger;pressed(b,key===ledger);
      b.textContent=({orders:'委托',positions:'持仓',trades:'成交'})[key]+' '+rows[key].length;
    }
    const entries=rows[ledger].map(x=>'<tr>'+fields[ledger](x).map(v=>'<td>'+esc(v)+'</td>').join('')+'</tr>');
    html('deckLedger',entries.length?'<table><thead><tr>'+heads[ledger].map(v=>'<th>'+v+'</th>').join('')+'</tr></thead><tbody>'+entries.join('')+'</tbody></table>':muted('当前账本没有此类记录'));
    html('deckLog',log.slice(-40).reverse().map(e=>'<div><time>'+stamp(e.ts)+'</time><b>'+esc(logged[e.kind]||e.kind)+'</b><span>'+esc(name(e.book))+' · '+esc(e.reason)+'</span></div>').join('')||muted('暂无事件。启动历史回放或前向模拟后可查看流水。'));
  }
  function render(){
    if(!context||root.hidden)return;
    const {status,symbol,interval,rows,live}=context;
    const micro=minute&&!!live?.rows.length,step=micro?60000:interval*H;
    const book=minute&&live?.book?.status==='ok'?live.book:null;
    const s=model.build(status,chosen,doc,aligned?.symbol||symbol,aligned?.rows||(micro?live.rows:rows),
      aligned?aligned.hours*H:step,book);
    s.overlay.asOf=aligned?s.end:null;
    data=s;hud(s);
    if(aligned||aligning)context.quotes.pin(symbol);
    else context.quotes.watch(symbol);
    scene();
    A.Lattice.update(s);
    A.Pulse.update({...s,orders:s.overlay.orders,trades:s.overlay.trades,closed:s.timed?s.closed:[]});
    A.Graph.studio(s,model.topology(s));
    records(s);
  }
  async function pulse(){
    if(!minute||!context||root.hidden||document.hidden) return;
    clearTimeout(polling);clearTimeout(bookTimer);
    const run=++request,sym=context.symbol;
    waiting=true;
    let result;
    try {result=await context.api('pulse?symbol='+sym);}catch{result=null;}
    if(!minute||run!==request||!context||context.symbol!==sym) return;
    waiting=false;
    if(result?.symbol!==sym||!Array.isArray(result.rows)||!result.rows.length){
      context.live=null;tip='分钟行情暂不可用，保留原缓存周期';
    }else{
      context.live=result;
      const book=result.book;
      const age=Date.now()-book?.ts;
      if(!book||book.status!=='ok'||!Number.isFinite(age)||age< -3000||age>20000){
        result.book=null;tip='盘口不可用或已过期，展示分钟成交量';
      }else{
        tip='';
        bookTimer=setTimeout(()=>{
          if(context?.live===result&&minute){result.book=null;tip='盘口已过期，等待刷新';render();}
        },Math.max(10,20000-age));
      }
    }
    render();
    polling=setTimeout(pulse,15000);
  }
  function setMinute(on){
    detach();
    minute=on;
    clearTimeout(polling);clearTimeout(bookTimer);request++;
    waiting=false;tip='';
    if(context) context.live=null;
    controls();
  }
  async function alignLedger(){
    if(!doc||!context)return;
    if(aligned){detach();tip='';render();return;}
    const {hours,symbols}=doc.config,terminal=doc.terminal||doc.state,end=terminal.last;
    const sym=symbols.includes(context.symbol)?context.symbol:symbols[0];
    setMinute(false);
    const seq=++alignRequest;
    aligning=true;render();
    let chart;
    try{chart=await context.api('chart?symbol='+sym+'&n=200&hours='+hours+'&end='+end);}catch{chart=null;}
    if(!context||seq!==alignRequest)return;
    aligning=false;
    const last=chart?.rows.at(-1);
    if(last&&last[0]+hours*H===end&&terminal.prices[sym]===last[4]){
      aligned=chart;
    }else tip='未找到与账本收盘一致的行情，保留常规周期';
    render();
  }
  function setSource(identity){
    detach();tip='';
    chosen=identity;doc=null;documentKey='';sourceVersion++;
    if(context)loadSource();
  }
  async function loadSource(){
    if(!context||root.hidden)return;
    const {api,status}=context,choice=model.choices(status).find(c=>c.key===chosen);
    const key=chosen+'@'+(choice?.revision||0);
    if(chosen==='market'||!choice){detach();doc=null;documentKey='';render();return;}
    if(documentKey===key&&doc){render();return;}
    const seq=++sourceVersion,[kind,id]=chosen.split('/');
    // Keep the last audited snapshot visible while re-reading a newer revision.
    // Dropping it here would replay every past fill as a new animation.
    if(!doc)render();
    let result;
    try { result=await api(kind+'?id='+encodeURIComponent(id)); }catch { result=null; }
    if(!context||root.hidden||seq!==sourceVersion) return;
    const follow=!!aligned;
    detach();
    if(result?.id===id){doc=result;documentKey=key;if(follow)return alignLedger();}
    else{doc=null;documentKey='';tip='账本暂不可用，当前仅展示行情';}
    render();
  }
  function start(){
    if(init) return;init=true;
    A.Lattice.init($('lattice'));A.Pulse.init($('book'),$('pulseChart'));A.Graph.init($('graph'));
    put('graphLegend','选择节点查看关联与分账。光点表示数据路径，策略连线粗细表示初始资金占比。');
    A.feed={setFocus:sym=>{detach();context?.select(sym);}};
    for(const node of [$('halo'),$('tower'),$('deckCanvas')]){
      node.tabIndex=0;
      node.addEventListener('pointerdown',()=>node.focus({preventScroll:true}));
      node.addEventListener('webglcontextlost',e=>{
        e.preventDefault();
        const entry=Object.values(modules).find(x=>x.canvas===node);
        if(entry){entry.ok=false;if(active===entry){stopScene();scene();}}
      });
      node.addEventListener('webglcontextrestored',()=>{
        const entry=Object.values(modules).find(x=>x.canvas===node);
        if(entry){entry.ok=true;scene();}
      });
    }
    $('focusSel').onchange=e=>A.feed.setFocus(e.target.value);
    $('deckAlign').onclick=alignLedger;
    $('deckSource').onchange=e=>{
      const key=e.target.value;
      A.store.set('studio.source',key);
      if(location.hash.startsWith('#cockpit/')) history.replaceState(null,'','#cockpit');
      setSource(key);
    };
    $('deckJump').onclick=()=>document.querySelector('#page').scrollIntoView({block:'start'});
    $('deckParams').onclick=()=>{
      $('deckIndicators').hidden=!$('deckIndicators').hidden;
      $('deckParams').setAttribute('aria-expanded',String(!$('deckIndicators').hidden));
    };
    $('deckStill').onclick=()=>{
      A.reduceMotion=!A.reduceMotion;A.store.set('studio.reduced',A.reduceMotion);controls();render();
    };
    $('deckReset').onclick=()=>{
      const cv=active?.canvas||$('deckCanvas');
      cv.dispatchEvent(new MouseEvent('dblclick'));cv.focus({preventScroll:true});
    };
    $('deckWide').onclick=()=>{
      const on=root.classList.toggle('immersive');
      pressed($('deckWide'),on);put('deckWide',on?'退出沉浸':'沉浸');
      root.scrollIntoView({block:'start'});
    };
    $('deckCam').onclick=()=>{
      A.camMode=A.camMode==='orbit'?'follow':'orbit';A.store.set('camMode',A.camMode);
      for(const entry of Object.values(modules)) if(entry.ok) entry.mod.onCamMode(A.camMode);
      scene();
    };
    $('deckTrack').onclick=()=>{A.holoTrack=!A.holoTrack;A.store.set('holoTrack',A.holoTrack);scene();};
    root.addEventListener('click',e=>{
      const b=e.target.closest('button');if(!b||!context)return;
      const {style,unit,ind,ledger:tab}=b.dataset;
      if(style){A.viewStyle=style;A.store.set('viewStyle',style);scene();}
      if(unit){
        setMinute(unit==='minute');
        if(minute){waiting=true;render();pulse();}
        else context.select(context.symbol,Number(unit));
      }
      if(ind){A.vis[ind]=!A.vis[ind];A.store.set('holoVis',A.vis);active?.mod.applyVisibility();scene();}
      if(tab&&data){ledger=tab;records(data);}
    });
    document.addEventListener('keydown',e=>{
      if(e.key==='Escape'&&root.classList.contains('immersive')) $('deckWide').click();
      if(e.key==='Escape'&&document.activeElement?.closest('.stage-sky'))document.activeElement.blur();
    });
    document.addEventListener('visibilitychange',()=>{
      if(!minute||!context)return;
      if(document.hidden){request++;clearTimeout(polling);clearTimeout(bookTimer);}
      else{context.live=null;render();pulse();}
    });
  }
  // Persist the user's choice on navigation. A market fetch may be cancelled
  // by a reload, another tab switch or a slow feed before show() ever runs.
  function rememberView(){
    const flag=location.hash.split('/')[0];
    if(flag==='#plain'||flag==='#cockpit') A.store.set('studio.deck',flag==='#cockpit');
  }
  window.addEventListener('hashchange',rememberView);
  rememberView();
  function show(next){
    const direct=location.hash.match(/^#cockpit\/(report|account)\/([a-zA-Z0-9_-]{1,28})$/);
    const key=direct?direct[1]+'/'+direct[2]:'';
    const flag=location.hash.split('/')[0];
    if(flag==='#plain'||(flag!=='#cockpit'&&!A.store.get('studio.deck',true))){hide();return;}
    const prev=context;context=next;
    if(prev?.symbol===next.symbol)context.live=prev.live;
    else{request++;tip='';detach();}
    root.hidden=false;document.documentElement.classList.add('has-deck');
    $('deckToggle').href='#plain';put('deckToggle','常规视图');
    start();
    const choices=model.choices(next.status);
    const target=key||chosen||A.store.get('studio.source','');
    const selected=choices.find(x=>x.key===target);
    const id=selected?.key||(target?'market':choices[0].key);
    if(id!==chosen){detach();tip='';doc=null;documentKey='';sourceVersion++;chosen=id;}
    if(target&&!selected) tip='所选账本不可用，已切换到行情';
    $('deckSource').replaceChildren(...choices.map(x=>new Option(x.label,x.key,false,x.key===chosen)));
    loadSource();
    if(minute&&(!context.live||prev?.symbol!==next.symbol)) pulse();
  }
  window.StudioDeck={show,hide,quote,resetInterval:()=>setMinute(false)};
})();
