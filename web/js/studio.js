/* ASTRA Studio. A same-origin client for the isolated spot simulator. */
(() => {
  'use strict';
  const $ = s => document.querySelector(s);
  const $$ = s => Array.from(document.querySelectorAll(s));
  const plots = window.StudioPlots;
  const page = $('#page'), hour = 3600000;
  const modes = {paper:'前向模拟', replay:'历史回放'};
  const statuses = {running:'运行中',paused:'已暂停',exiting:'正在退出',stopped:'已停止',archived:'已归档',cooldown:'冷却中'};
  const events = {order:'提交',signal:'信号',fill:'成交',cancel:'撤单',blocked:'残仓',reject:'拒单',
    pause:'暂停',resume:'恢复',risk:'风控',flat:'已清空',sealed:'带仓封存',error:'错误',backup:'备份',freeze:'冻结',sync:'同步',
    cooldown:'冷却',eligible:'重新评估',depth:'盘口观察'};
  const regimes = {up:'上行',down:'下行',range:'震荡',volatile:'剧烈波动'};
  const colors = {running:'up',paused:'warn',exiting:'down',risk:'down',blocked:'down',freeze:'down',error:'down',reject:'warn',fill:'up',up:'up',down:'down',volatile:'warn'};
  const labels = {BTCUSDT:'Bitcoin',ETHUSDT:'Ethereum',SOLUSDT:'Solana'};
  let state, account, report, draft, busy=false, generation=0, symbol='BTCUSDT', interval=1;
  let toastTimer, pageKey='', lastRefresh=0, measured=null, repriced=null;
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const num = (v,d=2) => Number.isFinite(v) ? v.toLocaleString('en-US',{minimumFractionDigits:d,maximumFractionDigits:d}) : '—';
  const pct = (v,signed=false,d=2) => Number.isFinite(v) ? (signed&&v>0?'+':'')+num(v*100,d)+'%' : '—';
  const color = v => v>0?'up':v<0?'down':'';
  const date = (t,n=16) => Number.isFinite(t) ? new Date(t).toISOString().slice(0,n).replace('T',' ') : '—';
  const sym = s => esc(s?.replace('USDT','') || '—');
  const strategySpec = id => id==='btcguard'?state.btcGuard?.spec:state.catalog[id];
  const strategy = id => esc(strategySpec(id)?.label || (id==='idle'?'观望':id||'组合'));
  const isGuard = c => c.books.some(b=>b.id==='btcguard');
  const action = (key,label,cls='',attrs='') => `<button type="button" class="${cls}" data-action="${key}" ${attrs}>${label}</button>`;
  const pill = (v,cls='') => `<span class="pill ${cls}">${esc(v)}</span>`;
  const heading = (name,other='') => `<div class="row heading"><h2>${name}</h2>${other}</div>`;
  const hero = (k,title,caption='',tools='') => `<div class="hero"><div><p class="kicker">${k}</p><h1 class="break">${esc(title)}</h1>${caption?' <p>'+esc(caption)+'</p>':''}</div><div class="actions">${tools}</div></div>`;
  const stat = (k,v,sub='',cls='') => `<div class="stat"><span>${k}</span><strong class="${cls}">${v}</strong>${sub?`<small>${sub}</small>`:''}</div>`;
  const empty = (name,desc,tools='',cls='') => `<section class="empty ${cls}"><h2>${esc(name)}</h2><p>${esc(desc)}</p>${tools}</section>`;
  const ncell = (v,cls='') => `<td class="num ${cls}">${v}</td>`;
  const gain = v => ncell(pct(v,true),color(v));
  const table = (heads,rows,cls='') => `<div class="tablewrap ${cls}"><table><thead><tr>${heads.map(k=>`<th class="${k[0]==='>'?'num':''}">${k.replace(/^>/,'')}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`;
  const dl = items => `<dl>${items.map(([k,v])=>`<dt>${k}</dt><dd>${v}</dd>`).join('')}</dl>`;
  const route = () => {
    const [name, id] = location.hash.slice(1).split('/');
    return [ ['market','pilot','auto','lab','matrix','risk','books','ai','report'].includes(name)?name:'market', /^[a-zA-Z0-9_-]{1,28}$/.test(id)?id:null ];
  };
  function toast(msg,err=false,hold=false) {
    const el=$('#notice'); clearTimeout(toastTimer);
    el.textContent=msg; el.classList.toggle('error',err); el.hidden=!msg;
    if(!hold) toastTimer=setTimeout(()=>el.hidden=true,err?8500:4600);
  }
  function confirmAction(title, explain, danger=false) {
    const dialog=$('#confirm');
    $('#question').textContent=title; $('#explain').textContent=explain;
    $('#approve').className=danger?'danger':'primary';
    dialog.returnValue='';
    return new Promise(resolve=>{
      dialog.addEventListener('close',()=>resolve(dialog.returnValue==='yes'),{once:true});
      dialog.showModal();
    });
  }
  async function api(path,data) {
    const resp=await fetch('/api/v2/'+path,{cache:'no-store',signal:AbortSignal.timeout(180000),
      ...(data===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)})});
    const body=await resp.json().catch(()=>({error:'服务返回格式异常，请检查本地进程'}));
    if(!resp.ok || (body?.error && !body?.version && body.state!=='failed')) throw new Error(body?.error || '请求失败，状态码 '+resp.status);
    return body;
  }
  async function task(kind,body,message) {
    const {job}=await api(kind,body);
    const start=Date.now();
    for(;;) {
      toast(message+' · '+Math.round((Date.now()-start)/1000)+' 秒',false,true);
      await new Promise(r=>setTimeout(r,650));
      const j=await api('job?id='+job+(['windows','intrabar','matrix'].includes(kind)?'&view=file':''));
      if(j.state==='done') return j.value;
      if(j.state==='failed') throw new Error(j.error);
    }
  }
  function status() {
    const m=Object.values(state.market);
    const ready=m.every(x=>x.current), latest=m.every(x=>x.end)?Math.min(...m.map(x=>x.end)):null;
    const jobs=state.jobs.filter(j=>j.state==='running');
    const issues=state.runs.filter(r=>r.issue);
    $('#feed').innerHTML=`<span class="${ready?'up':'warn'}"><i class="dot"></i>${ready?'小时线已更新':latest?'小时线待更新':'小时线不完整'}</span>
      <span>共同收盘 <b class="mono">${date(latest)} UTC</b></span>
      <span class="optional">Bitget 现货　/　${m.filter(x=>x.current).length} 个交易对已更新</span>
      ${issues.length?`<a href="#risk" class="down">${issues.length} 个账户待处理</a>`:''}
      ${state.error?`<a class="warn" href="#risk">${esc(state.error)}</a>`:''}
      ${jobs.length?`<span class="blue">后台任务 ${jobs.length}</span>`:''}
      <span class="right optional mono">${date(state.now+8*hour).slice(11)} 北京时间</span>`;
    $('#legacy').innerHTML=state.legacy?'<a href="/">返回原驾驶舱 ↗</a>':'<span class="mono">'+esc(state.version)+'</span>';
    $('#sync').disabled=jobs.some(j=>j.kind==='sync') || busy;
  }
  function radar() {
    const r=state.radar;
    if(!r) return empty('行情样本不足','状态分析需要 200 根连续 BTC 小时线。');
    const m=r.metrics;
    return `<div class="row"><h2>BTC 市场状态</h2>${pill(r.current?'规则观察':'历史快照',r.current?'':'warn')}</div>
      <div class="regime"><b class="${colors[r.regime]||''}">${esc(r.label)}</b><span class="subtle">规则强度 ${pct(r.confidence,false,0)}</span></div>
      ${dl([['趋势强度 ADX',num(m.adx,1)],['EMA50 / 24h',pct(m.emaSlope24h/100,true)],['真实波幅 ATR',num(m.atrPct)+'%'],['布林带宽度',num(m.bbWidthPct)+'%']])}
      <hr class="sep"><div class="row"><small>${date(r.asOf)} UTC</small><a href="#ai">查看依据 →</a></div>`;
  }
  const chart = eq => `<div id="readout" role="status"></div><canvas id="plot" tabindex="0" class="${eq?'equity':''}" aria-label="${eq?'组合、基准和回撤曲线':'K 线与成交量'}，左右方向键查看数值"></canvas>`;
  const quotes=window.StudioQuotes.create((name,q,status)=>{
    if(symbol!==name || route()[0]!=='market')return;
    window.StudioDeck?.quote(q,status);
    const node=$('#marketPrice');
    if(node?.dataset.symbol!==name)return;
    const m=state.market[name], change=q?.change??m.change;
    node.textContent=num(q?.last??m.close);
    $('#marketChange').textContent=pct(change,true)+'　24h';
    $('#marketChange').className='pill '+color(change);
    const feed=q?(q.source==='ws'?'实时 · 1s':'备用报价')+'　'+date(q.ts,19).slice(11)+' UTC':
      ({connecting:'连接中',stale:'报价延迟',disabled:'仅收盘',aligned:'已暂停现价'})[status];
    $('#marketPriceInfo').textContent=feed+'　/　最近小时收盘价 '+num(m.close)+' · '+date(m.end)+' UTC';
  });
  async function selectMarket(next,hours) {
    if(route()[0]!=='market'||!Object.hasOwn(state.market,next)) return;
    if(symbol!==next) quotes.watch('');
    symbol=next;
    if(hours) { interval=hours; window.StudioDeck?.resetInterval(); }
    plots.clear();
    try { await marketView(++generation); } catch(e) { failed(e); }
  }
  async function marketView(gen) {
    const m=state.market[symbol], list=Object.entries(state.market);
    const cache=await Promise.all(list.map(async ([s,r])=>r.count?api('chart?symbol='+s+'&n=25&hours=1').catch(()=>null):null));
    const data=m.count ? await api('chart?symbol='+symbol+'&n=200&hours='+interval).catch(()=>null) : null;
    if(gen!==generation) return;
    const fullRows=data?.rows||[];
    if(data) data.rows=data.rows.slice(innerWidth<680?-55:-132);
    const first=data?.rows[0], last=data?.rows.at(-1);
    const actions=`<a class="btn quiet" href="#cockpit">科幻驾驶舱 ↑</a><a class="btn quiet" href="#books">模拟账户　${state.runs.filter(d=>!d.archived).length}</a><a class="btn primary" href="#lab">＋　新建研究</a>`;
    page.innerHTML=hero('01　/　MARKET','市场总览','',actions)+`<div class="layout">
      <section class="panel">
        <div class="row segrow"><h2 class="headline">${sym(symbol)} / USDT <span class="chip">现货</span>${!m.current?pill('历史数据','warn'):''}</h2>
          <div class="segments" aria-label="图表周期">${[1,4,24].map(h=>action('time',h===24?'日线':h+'H',h===interval?'active':'',`data-hours="${h}" aria-pressed="${h===interval}"`)).join('')}</div></div>
        ${last?`<div class="price-row"><div class="price"><span id="marketPrice" data-symbol="${symbol}">${num(m.close)}</span><small>USDT</small></div><span id="marketChange" class="pill ${color(m.change)}">${pct(m.change,true)}　24h</span></div>
          <span id="marketPriceInfo" class="muted">最近小时收盘价　/　${date(m.end)} UTC</span>
          ${chart(false)}
          <div class="row chartfoot"><span>${data.rows.length} 根已收盘 K 线　·　时间为开盘时点</span>
          <span class="mono">${date(first[0],10)} — ${date(last[0]+interval*hour,10)} UTC</span></div>`:
          empty(m.error?'本地行情校验失败':'等待完整行情',m.error?'请到风险与日志检查本地缓存，恢复有效备份后再试。':'同步 Bitget 公开现货行情后即可查看。首次同步需要一些时间。',action('sync','同步近 90 天','primary'),'large')}
      </section>
      <aside class="stack market-side"><section class="panel flush">
        ${heading('自选行情','<span class="muted">收盘价 / 24h</span>')}
        ${list.map(([s,r],i)=>`<button class="watch ${s===symbol?'active':''}" data-action="symbol" data-symbol="${s}" aria-pressed="${s===symbol}">
          <span><b>${sym(s)}</b><small>${labels[s]}</small></span>
          <span>${plots.spark(cache[i]?.rows.map(row=>row[4])||[])}</span>
          <span class="mono">${num(r.close)}<small class="${color(r.change)}">${pct(r.change,true)}</small></span></button>`).join('')}
        </section><section class="panel">${radar()}</section></aside>
    </div>
    <div class="row section"><h2>策略库　<small>05 / SPOT</small></h2><a href="#lab">构建组合 →</a></div>
    <div class="cards">${Object.entries(state.catalog).map(([id,c],i)=>`<a href="#lab/${id}" class="card"><div class="row">
      <span class="mark">0${i+1}　${id.toUpperCase()}</span><span class="muted">↗</span></div><h3>${esc(c.label)}</h3><p>${esc(c.thesis)}</p>
      <small>观察 ${c.window} 根　·　${multi(id)?'跨币种':'单币种'}</small></a>`).join('')}</div>
    <div class="row section"><h2>本地行情覆盖</h2>${action('syncMore','补充历史','quiet compact')}</div>
    <section class="panel">${table(['交易对','来源','起始 UTC','截至 UTC','>小时线','>价格精度','>数量精度','>最小金额 USDT'],list.map(([id,x])=>{
      const r=state.instruments.rules[id];
      return `<tr><td>${id}</td><td>${esc(x.source||x.error||'无')}</td><td>${date(x.start)}</td><td>${date(x.end)}</td>${ncell(num(x.count,0))}${ncell(r.price)}${ncell(r.size)}${ncell(num(r.min))}</tr>`;
    }))}<p class="sub">精度快照　${state.instruments.ts?date(state.instruments.ts)+' UTC':'本地假设值，仅可用于回测'}。行情缓存可用于离线研究，创建前向模拟须先同步到最新收盘。</p></section>`;
    if(last) plots.display(data.rows);
    window.StudioDeck?.show({status:state,symbol,interval,rows:fullRows,api,select:selectMarket,quotes});
    if($('#cockpit').hidden) quotes.watch(symbol);
  }

  const multi = k => ['balance','rotation'].includes(k);
  const costs = {
    feeBps:['单边手续费 bp',0,200], slipBps:['单边滑点 bp',0,500], delay:['成交延迟 / 根',1,5,1],
    participation:['前根成交量上限 %',.001,5], band:['调仓偏差 %',.1,25], maxOrders:['在途订单上限',1,30,1]
  };
  const limits = {
    gross:['组合总仓位 %',1,100], perAsset:['单币种仓位 %',1,100], perOrder:['单次开仓 %',.1,100],
    loss:['本金亏损 %',.1,90], drawdown:['峰值回撤 %',.1,90], daily:['单日亏损 %',.1,50],
    bookDrawdown:['策略回撤 %',.1,90], stop:['持仓止损 %',.1,90], lossStreak:['连续亏损卖出次数',1,50,1],
    cooldown:['持仓止损冷却 / 根',0,720,1]
  };
  const option = (key,name,select) => `<option value="${esc(key)}" ${key===select?'selected':''}>${esc(name)}</option>`;
  const field = (key,label,value,attrs='') => `<label class="field">${label}<input name="${key}" value="${esc(value)}" ${attrs}></label>`;
  const inputN = (key,v,[label,min,max,step='any']) => field(key,label,v,`type="number" step="${step}" min="${min}" max="${max}" required`);
  const inputs = (group,c) => `<div class="form-grid">${Object.entries(group).map(([k,v])=>inputN(k,c[k]??0,v)).join('')}</div>`;
  function archives(id) {
    return `<section class="panel flush">${heading('研究记录',`<small>${state.reports.length} 份</small>`)}
      <div class="history">${state.reports.map(r=>`<a href="#report/${r.id}" class="entry ${id===r.id?'active':''}"><strong>${esc(r.title)}</strong><small>${date(r.created)} UTC　↗</small></a>`).join('')||'<p class="entry subtle">完成研究后可在此查看。</p>'}</div></section>`;
  }
  function blankDraft(id) {
    const guarded=id==='btcguard' && state.btcGuard?.defaults;
    const config=structuredClone(guarded||state.defaults);
    if(id && Object.hasOwn(state.catalog,id)) config.books=[{id,symbol,window:state.catalog[id].window,weight:60}];
    const data=guarded?[state.market.BTCUSDT]:Object.values(state.market);
    const end=Math.min(...data.map(d=>d.end||0)), first=Math.max(...data.map(d=>d.start||0));
    const start=end-first>=200*24*hour?end-180*24*hour:null;
    return {config,name:'',stress:false,start,end:null};
  }
  let matrixCache=null;
  const tfName=h=>h===24?'日线':h+' 小时';
  const matrixName=k=>k==='default'?'默认三策略':k==='five'?'五策略等分':state.catalog[k]?.label||k;
  function matrixView() {
    const prior=matrixCache?.result;
    const end=Math.floor(Math.min(...Object.values(state.market).map(x=>x.end||0))/(24*hour))*24*hour;
    const choices=(id,label,options,picked,unit)=>`<label class="field">${label}<select id="${id}">${options.map(n=>option(n,n+unit,picked)).join('')}</select></label>`;
    page.innerHTML=hero('02　/　CROSS-TIMEFRAME','跨周期对照','同一段行情，7 种固定配置，分别以 1 小时、4 小时、日线运行。每段从空仓开始。',
      '<a href="#lab" class="btn">返回策略研究</a>')+`<div class="stack">
      <section class="panel" id="matrixSettings">
        <div class="form-grid mx-form">
          ${choices('matrixDays','每段时长',[7,30,90,180,365],prior?.days||180,' 天')}
          ${choices('matrixCount','连续分段',[1,2,3,6,9,10],prior?.count||1,' 段')}
          <label class="field">终点 UTC 00:00 · 不含当天<input id="matrixEnd" required type="date" max="${end?date(end,10):''}" value="${end?date(prior?.end||end,10):''}"></label>
          ${action('sweep','运行对照　→','primary wide')}
        </div>
        <p class="sub" id="matrixScope"></p>
      </section>
      <div class="stack" id="matrixOutput"></div>
      <section class="panel" id="matrixMethod">${heading('固定参数与解读',pill('独立研究 · 不创建账户'))}
        <p class="subtle">使用 BTC、ETH、SOL 的共同小时行情。每组本金 10,000 USDT，分配 80%，另保留现金 20%。组合上限 80%，单币种 45%，单次买入 12%。手续费 10 bp，滑点 5 bp。使用工作台默认保护参数，止损后永久停用。</p>
        ${table(['配置','初始分配','观察期 / 根','交易范围'],[
          '<tr><td>默认三策略</td><td>突破 30% · 动量 25% · 再平衡 25%</td><td>120 / 168 / 96</td><td>三个标的</td></tr>',
          '<tr><td>五策略等分</td><td>下列五种策略各 16%</td><td>各自默认值</td><td>三个标的</td></tr>',
          ...Object.entries(state.catalog).map(([k,v])=>`<tr><td>${esc(v.label)}</td><td>单策略 80%</td><td>${v.window}</td><td>${multi(k)?'三个标的':'BTC'}</td></tr>`)])}
        <p class="sub">观察期按每种周期的根数计算，日线 120 根覆盖的时长与小时线不同。实际风险敞口可能低于预算。对照与研究表单相互独立，只使用本机缓存和当前交易规则快照。每组核验逐根重放、现金、成交、持仓及逐小时估值。</p>
        <p class="sub">不同配置共用市场样本，同一配置的各段也可能相关。每段独立重置资金及风控，收益不能拼接。选中结果后可以载入研究表单，系统不会按历史排名自动调整账户。</p>
      </section></div>`;
    $('#matrixSettings').addEventListener('input',matrixScope);
    matrixScope();
    if(matrixCache) renderMatrix();
  }
  function matrixScope() {
    const days=Number($('#matrixDays').value), windows=Number($('#matrixCount').value);
    const end=$('#matrixEnd').valueAsNumber, from=end-days*windows*24*hour;
    const first=Math.max(...Object.values(state.market).map(x=>x.start??Infinity));
    const enough=Number.isFinite(end) && $('#matrixEnd').validity.valid && first<=from-168*24*hour;
    const scope=$('#matrixScope');
    scope.textContent=$('#matrixEnd').value?
      date(from,10)+' — '+date(end,10)+' UTC　·　'+(21*windows)+' 组　·　含 168 天预热，共需 '+(days*windows+168)+' 天行情。'+
      (enough?'逐组校验需要一些时间，可在本页等待。':'当前缓存未覆盖，请同步更多历史、缩短时段或修改终点。'):'请选择已收盘且有足够历史的终点。';
    scope.classList.toggle('warn',!enough);
    $('[data-action="sweep"]').disabled=!enough;
    if(matrixCache && $('#matrixOutput')) {
      const x=matrixCache.result;
      $('#matrixOutput').hidden=days!==x.days || windows!==(x.count||1) || end!==x.end;
    }
    return {days,windows,end};
  }
  async function runMatrix() {
    const input=matrixScope();
    const raw=await task('matrix',input,'逐组计算与复核 '+input.windows*21+' 组固定配置');
    const result=JSON.parse(raw);
    matrixCache={raw,result,periods:result.windows||[result],selected:0};
    if($('#matrixOutput')) { renderMatrix(); matrixScope(); }
    toast('已完成跨周期核验，可下载结果或载入参数继续研究');
  }
  function renderMatrix() {
    const {periods,result}=matrixCache, all=periods.flatMap(x=>x.trials);
    const wins=all.filter(x=>x.metrics.total>0).length, losses=all.filter(x=>x.metrics.total<0).length;
    const first=periods[0].trials, n=first.length/3;
    const cell=i=>{
      const t=first[i], s=result.summaries?.[i], value=s?s.median:t.metrics.total;
      const list=periods.map(p=>p.trials[i].metrics.total);
      const tip=esc(matrixName(t.name)+' · '+tfName(t.config.hours)+' · '+pct(value,true));
      return `<button class="mx-cell" title="${tip}" aria-label="${tip}" data-action="selectMatrix" data-index="${i}" aria-pressed="false">
        <b class="mono ${color(value)}">${pct(value,true)}</b>
        ${s?`<span class="mx-track" aria-hidden="true">${list.map(v=>`<i class="${color(v)}"></i>`).join('')}</span>
          <small>${s.wins} 盈 · ${s.losses} 亏</small>`:`<small>${t.metrics.sells} 笔卖出</small>`}
      </button>`;
    };
    $('#matrixOutput').innerHTML=`<section class="panel">
      ${heading(date(result.start,10)+' — '+date(result.end,10),action('saveMatrix','下载对照 JSON','compact quiet'))}
      <div class="stats">${stat('通过复核',all.length+' 组',result.days+' 天 × '+periods.length+' 段')}
        ${stat('盈利 / 亏损 / 持平',wins+' / '+losses+' / '+(all.length-wins-losses),'独立初始资金')}
        ${stat('期末已停机',all.filter(t=>t.status==='stopped').length+' 组','组合已清空','warn')}
        ${stat('卖出不足 30 笔',all.filter(t=>t.metrics.smallSample).length+' 组','留意样本量','warn')}</div>
    </section>
    <div class="mx-layout">
      <section class="panel mx-main">${heading(periods.length>1?'各段收益中位数':'区间净收益',pill('点击数值查看明细'))}
        <div class="mx-grid"><span>配置</span>${[1,4,24].map(h=>`<span>${tfName(h)}</span>`).join('')}
          ${first.slice(0,n).map((t,i)=>`<strong>${esc(matrixName(t.name))}</strong>${cell(i)}${cell(n+i)}${cell(2*n+i)}`).join('')}
        </div>
        <p class="sub">${periods.length>1?'色块从左至右依时间排列，绿色盈利、橙色亏损、灰色持平。':''}已扣模拟费用与滑点，期末按收盘估值。</p>
      </section>
      <section class="panel" id="matrixDetail" aria-live="polite"></section>
    </div>`;
    renderMatrixSelection();
  }
  function renderMatrixSelection() {
    const {periods,result,selected}=matrixCache, group=periods.map(p=>p.trials[selected]);
    const t=group[0], s=result.summaries?.[selected];
    for(const btn of $$('.mx-cell')) btn.setAttribute('aria-pressed',String(Number(btn.dataset.index)===selected));
    const rows=group.map((r,i)=>`<tr><td>${date(periods[i].start,10)}</td>${gain(r.metrics.total)}
      ${ncell(pct(r.intrabar.hourly.drawdown))}${ncell(r.metrics.sells,r.metrics.smallSample?'warn':'')}
      <td>${esc(statuses[r.status])}</td><td>${action('matrixPlan','载入','compact quiet',`data-index="${i}" aria-label="载入 ${date(periods[i].start,10)} 参数"`)}</td></tr>`);
    $('#matrixDetail').innerHTML=`${heading(esc(matrixName(t.name))+'　/　'+tfName(t.config.hours),pill('预算 80%'))}
      <div class="stats three">${stat('最差收益',pct(s?.low??t.metrics.total,true))}
        ${stat('最好收益',pct(s?.high??t.metrics.total,true))}
        ${stat('期末停机',(s?.stopped??Number(t.status==='stopped'))+' / '+periods.length)}</div>
      ${table(['起点 UTC','>净收益','>小时回撤','>卖出','期末','参数'],rows)}
      <p class="sub">回撤按每小时收盘重新估值。黄色为卖出不足 30 笔。载入后可在研究页重新运行相同参数，查看交易流水和保护记录。</p>
      <details><summary>对比收盘、逐小时及压力回撤</summary>
        ${table(['起点 UTC','>策略收盘','>逐小时','>高低点压力','>平均持仓'],group.map((r,i)=>`<tr>
          <td>${date(periods[i].start,10)}</td>${ncell(pct(r.metrics.maxDD))}${ncell(pct(r.intrabar.hourly.drawdown))}
          ${ncell(pct(r.intrabar.stress.drawdown))}${ncell(pct(r.metrics.avgExposure))}</tr>`))}
        <p class="sub">压力情景假设各币每小时同步先到最高再到最低。仅对已有持仓估值，实际先后次序未知，没有重新模拟交易。</p>
      </details>`;
  }
  function lab(id) {
    if(!draft || (id && id!==draft.preset)) draft={...blankDraft(id),preset:id};
    const c=draft.config, guarded=isGuard(c);
    const choices=guarded?['BTCUSDT']:[...new Set([...c.symbols,...Object.keys(state.market)])];
    const priority=guarded?['btcguard']:[...new Set([...c.books.map(b=>b.id),...Object.keys(state.catalog)])];
    const rows=priority.map(k=>[k,strategySpec(k)]);
    const when=t=>t?date(t).replace(' ','T'):'';
    page.innerHTML=hero('02　/　RESEARCH','策略研究','按已收盘 K 线决策，最快在下一根开盘模拟成交。所有账户仅使用独立的模拟资金。',
      '<a href="#matrix" class="btn">跨周期对照</a>'+action('reset','恢复默认','quiet')+(state.reports.length?`<a href="#report/${state.reports[0].id}" class="btn">最近报告 ↗</a>`:''))+pilotDesk.link(state.pilotSummary)+
    `<form class="layout" id="builder" autocomplete="off">
      <div class="stack">
        <section class="panel">
          ${heading('研究设置','<span class="chip">现货 · 只做多</span>')}
          <div class="form-grid">
            ${field('name','研究或账户名称',draft.name,'type="text" placeholder="可选，最多 48 字" maxlength="48"')}
            ${inputN('capital',c.capital,['起始资金 USDT',100,10000000])}
            <label class="field">K 线周期<select name="hours" ${guarded?'disabled':''}>${[1,4,24].map(h=>option(h,h===24?'日线':h+' 小时',c.hours)).join('')}</select></label>
          </div>
          <hr class="sep">
          <div class="between"><div><h3>交易标的</h3><p class="sub">${guarded?'专属策略固定为 BTC/USDT 现货，按小时收盘决策。':'以所选交易对共同覆盖的时间段为准。'}</p></div>
            <div class="actions">${choices.map(s=>`<label class="check sym"><input type="checkbox" name="symbols" value="${s}" ${c.symbols.includes(s)?'checked':''} ${guarded?'disabled':''}>${sym(s)}</label>`).join('')}</div>
          </div>
          <hr class="sep">
          <div class="between heading"><h3>回测与回放区间 <small>UTC · 结束时点不含在内</small></h3>
            <div class="actions">${[30,90,180,365,0].map(n=>action('range',n?n+'天':'全部','compact quiet',`data-days="${n}"`)).join('')}</div>
          </div>
          <div class="form-grid two">${field('start','起点（留空自动预热）',when(draft.start),'type="datetime-local" step="3600"')}
            ${field('end','终点（留空使用最新收盘）',when(draft.end),'type="datetime-local" step="3600"')}</div>
          <p class="sub" id="coverage"></p>
        </section>
        <section class="panel">
          ${heading('策略与资金分配','<small>每种策略一份独立账本</small>')}
          <p class="sub">${guarded?esc(rows[0][1].thesis):'同一时刻的策略按下方顺序提出调仓目标，共用组合仓位上限。'}</p>
          ${rows.map(([k,item])=>{
            const b=c.books.find(x=>x.id===k);
            const single=multi(k)?'<label class="field">标的<select disabled><option>全选标的</option></select></label>':
              `<label class="field">标的<select name="s_${k}">${(guarded?choices:Object.keys(state.market)).map(s=>option(s,s.replace('USDT',''),b?.symbol||c.symbols[0])).join('')}</select></label>`;
            return `<div class="strategy" data-book="${k}">
              <div><label class="check"><input type="checkbox" name="book" value="${k}" ${b?'checked':''} ${guarded?'disabled':''}>${esc(item.label)}</label>
                <details class="plain"><summary>规则与局限</summary><p>${esc(item.rules)}</p><p class="warn">${esc(item.risk)}</p></details></div>
              ${single}${inputN('w_'+k,b?.weight??20,['本金占比 %',1,100])}${inputN('n_'+k,b?.window??item.window,['观察期 / 根',12,720,1])}</div>`;
          }).join('')}
        </section>
        <section class="panel">
          ${heading('成本与撮合','<small>1 bp = 0.01%</small>')}${inputs(costs,c)}
          <p class="sub">按上一根成交量限制容量，未成交的剩余数量立即撤销。费用和滑点均为研究假设。</p>
          <details open><summary>组合与策略风控</summary>${inputs(limits,c)}
            <p class="sub">冷却为 0 时，持仓止损后永久停用该策略。设为正数时，须整份策略卖清，再等指定根数才能重新计算目标。组合保护、策略回撤、连续亏损和手动停止始终锁定。</p>
            <p class="sub">时点为每根开盘与收盘，单日以北京时间计。风险退出也受流动性和精度限制，实际损失可能超过设定值。</p></details>
        </section>
      </div>
      <aside class="stack">
        <section class="panel stack tight">
          ${heading('运行方案','<span class="chip">USDT</span>')}
          <div id="budget"></div>
          <label class="check"><input type="checkbox" name="stress" ${draft.stress?'checked':''}>加入稳健性验证</label>
          <p class="muted">额外运行样本外、滚动窗口、成本翻倍、延迟、流动性与参数敏感性测试。</p>
          ${action('study','运行回测　→','primary wide')}
          <div class="split">${action('replay','历史回放','wide')}${action('paper','前向模拟','wide')}</div>
          <p class="muted">前向模拟使用后续公开行情，忽略历史起止时间。每次新建均独立计账。</p>
          ${state.planFormat?`<hr class="sep">
            <div class="split">${action('savePlan','保存方案','quiet wide')}${action('loadPlan','导入方案','quiet wide')}</div>
            <input type="file" accept=".json,application/json" id="planFile" hidden>
            <p class="muted">保存为本地 JSON 文件，仅含研究参数。留空的日期会随行情更新。导入后可以检查并修改，不会自动运行。</p>`:''}
        </section>${archives()}
      </aside>
    </form>`;
    const form=$('#builder');
    form.addEventListener('submit',ev=>ev.preventDefault());
    $('#planFile')?.addEventListener('change',importPlan);
    form.addEventListener('input',recalculate);
    form.addEventListener('change',ev=>{
      if(ev.target.name==='hours') {
        const step=Number(ev.target.value)*hour;
        for(const k of ['start','end']) {
          const f=form.elements[k];
          if(f.value) f.value=when(Math.floor(f.valueAsNumber/step)*step);
        }
      }
      recalculate();
    });
    recalculate();
  }

  function recalculate() {
    const form=$('#builder');
    if(!form) return;
    const el=form.elements;
    const symbols=$$('input[name="symbols"]:checked').map(i=>i.value);
    const guarded=isGuard(draft.config);
    const c=guarded?structuredClone(draft.config):{symbols,books:[]};
    for(const row of $$('.strategy')) {
      const k=row.dataset.book, check=row.querySelector('input[type=checkbox]');
      const selector=el['s_'+k];
      if(guarded) {
        selector.disabled=el['w_'+k].disabled=el['n_'+k].disabled=true;
        continue;
      }
      if(selector) {
        for(const option of selector.options) option.disabled=!symbols.includes(option.value);
        if(!symbols.includes(selector.value)) selector.value=symbols[0]||'';
        selector.disabled=!check.checked;
      }
      for(const f of ['w_'+k,'n_'+k]) el[f].disabled=!check.checked;
      const reference=draft.config.books.find(b=>b.id===k)?.symbol;
      if(check.checked) c.books.push({id:k,weight:Number(el['w_'+k].value),
        symbol:selector?.value||(symbols.includes(reference)?reference:symbols[0]),window:Number(el['n_'+k].value)});
    }
    for(const key of ['capital','hours',...Object.keys(costs),...Object.keys(limits)]) c[key]=Number(el[key].value);
    const weight=c.books.reduce((a,b)=>a+b.weight,0);
    const endpoint=k=>el[k].value?el[k].valueAsNumber:null;
    Object.assign(draft,{config:c,name:el.namedItem('name').value,stress:el.stress.checked,start:endpoint('start'),end:endpoint('end')});
    const step=c.hours*hour, data=symbols.map(s=>state.market[s]);
    const available=data.length && data.every(d=>d.count);
    const maxN=guarded?720:Math.max(0,...c.books.map(b=>b.window));
    const after=available?(Math.ceil(Math.max(...data.map(d=>d.start))/step)+maxN)*step:0;
    const until=available?Math.floor(Math.min(...data.map(d=>d.end))/step)*step:0;
    const range=(draft.start??after)>=after && (draft.end??until)<=until && (draft.start??after)<(draft.end??until) &&
      !(draft.start%step || draft.end%step);
    const paperReady=available && data.every(d=>d.current) && state.instruments.ts && state.now-state.instruments.ts<24*hour && after<until;
    $('#coverage').textContent=available?`预热 ${maxN} 根后可用区间　${date(after)} — ${date(until)} UTC${range?'':'。请检查起止时间、周期对齐或补充历史。'}`:'请先选择标的并同步行情';
    $('#coverage').classList.toggle('warn',!range);
    const issue=!symbols.length?'未选择交易对':!c.books.length?'请选择至少一种策略':weight>100?'策略分配合计超过 100%':!available?'请先同步行情':'';
    $('#budget').innerHTML=`<div class="row"><span class="subtle">已分配 ${c.books.length} 个策略</span><b class="mono ${weight>100?'down':'up'}">${num(weight,1)}%</b></div>
      <div class="bar" style="margin:10px 0 15px"><span style="width:${Math.min(100,Math.max(0,weight))}%" class="${weight>100?'alarm':''}"></span></div>
      ${dl([['初始资金',num(c.capital)],['未划拨现金',num(c.capital*(1-weight/100))],['总仓位上限',num(c.gross,1)+'%'],['单边成本假设',num(c.feeBps+c.slipBps,1)+' bp']])}
      ${c.cooldown?`<p class="sub warn">持仓止损后可再入场。清空后等待 ${num(c.cooldown,0)} 根，约 ${num(c.cooldown*c.hours,0)} 小时。</p>`:''}
      ${issue?`<p class="sub down">${issue}</p>`:''}${paperReady?'':'<p class="sub warn">前向模拟待同步最新行情和精度。</p>'}`;
    for(const k of ['study','replay','paper']) form.querySelector('[data-action="'+k+'"]').disabled=Boolean(issue) || !(k==='paper'?paperReady:range);
  }

  async function importPlan(event) {
    const file=event.target.files?.[0], current=$('#builder');
    event.target.value='';
    if(!file || busy || !current) return;
    busy=true; document.body.dataset.busy='true';
    try {
      if(file.size>16384) throw new Error('研究方案须为 16 KB 以内的 JSON 文件');
      let raw;
      try { raw=JSON.parse(await file.text()); }
      catch { throw new Error('文件不是有效的 JSON 研究方案'); }
      if(raw?.format!==state.planFormat || !(state.planEngines||[state.version]).includes(raw?.engine)) throw new Error('请选择支持的引擎版本导出的研究方案');
      const plan=await api('read-plan',raw);
      if(current!==$('#builder')) return;
      const c=plan.config;
      const summary=c.books.map(b=>strategySpec(b.id).label+' '+num(b.weight,1)+'%').join('、');
      const range=(plan.start?date(plan.start):'自动预热')+' — '+(plan.end?date(plan.end):'最新收盘');
      if(!await confirmAction('替换此页的研究设置？',
        (plan.name||'未命名')+'　'+num(c.capital)+' USDT，'+c.hours+' 小时线。'+summary+'。'+range+' UTC。'+
        (raw.engine!==state.version?'旧版参数将采用新版价格取整，结果可能变化。':'')+
        '仅载入草稿，不会启动回测或账户。')) return;
      if(current!==$('#builder')) return;
      draft=plan;
      if(location.hash!=='#lab') location.hash='lab'; else lab();
      toast('已载入方案，请检查配置和日期');
    } catch(e) { toast(e.message,true); }
    finally { busy=false; delete document.body.dataset.busy; }
  }
  const downloads = (id,type) => Object.entries({json:'完整 JSON',equity:'权益 CSV',csv:'事件 CSV'}).map(([f,label])=>
    `<a download class="btn compact" href="/api/v2/export?type=${type}&amp;id=${id}&amp;format=${f}">↓ ${label}</a>`).join('');
  function logs(doc,kind='') {
    const rows=doc.events.filter(e=>!kind || (kind==='risk'?['risk','flat','blocked','reject','cooldown','eligible'].includes(e.kind):e.kind===kind));
    return rows.length?table(['序号','时间 UTC','类型','策略','标的','方向','>数量','>成交价','>手续费','>已实现','原因 / 订单号'],rows.slice().reverse().map(e=>
      `<tr><td class="mono">${e.seq}</td><td>${date(e.ts)}</td><td>${pill(events[e.kind]||e.kind,colors[e.kind])}</td><td>${strategy(e.book)}</td>
        <td>${sym(e.symbol)}</td><td>${e.side==='buy'?'买入':e.side==='sell'?'卖出':'—'}</td>${ncell(esc(e.qty??'—'))}${ncell(num(e.price))}${ncell(num(e.fee,4))}${ncell(num(e.pnl),color(e.pnl))}
        <td class="wrap">${esc(e.reason)}${e.oid?`<br><small class="mono">${esc(e.oid)}</small>`:''}${e.weights?' '+esc(Object.entries(e.weights).map(([s,v])=>s+' '+pct(v)).join(' ')):''}</td></tr>`),'log'):'<p class="subtle">当前范围暂无相应记录。</p>';
  }
  const journal = doc => `<section class="panel">
    ${heading('事件流水',`<div class="actions">${downloads(doc.id,doc.mode?'account':'report')}</div>`)}
    <div class="between heading"><span class="muted">筛选最近 200 条事件，完整记录可导出。</span><div class="segments">
      ${[['','全部'],['fill','成交'],['signal','信号'],['risk','风控']].map(([k,l])=>action('filter',l,k?'':'active',`data-kind="${k}"`)).join('')}</div></div>
    <div id="log">${logs(doc)}</div></section>`;
  function overview(d) {
    const m=d.metrics;
    const risk=m.firstRisk, first=risk?date(risk.ts)+' UTC　'+strategy(risk.book)+' · '+esc(risk.reason):'';
    return `<section class="panel"><div class="stats">
      ${stat('组合权益 / USDT',num(m.final),'本金 '+num(m.initial))}
      ${stat('累计收益',pct(m.total,true),'超额 '+pct(m.excess,true),color(m.total))}
      ${stat('收盘最大回撤',pct(m.maxDD),'年化夏普 '+num(m.sharpe),m.maxDD?'down':'')}
      ${stat('平均持仓',pct(m.avgExposure),'持仓 '+num(m.activeBars,0)+' / '+num(m.bars,0)+' 根')}
      </div>${risk?`<p class="alert">首次触发保护　${first}</p>`:''}
      ${m.flatAt?`<p class="alert">账户清空于 ${date(m.flatAt)} UTC。其后 ${num(m.afterFlat,0)} 根未再交易，占全期 ${pct(m.afterFlat/Math.max(1,m.bars))}。</p>`:''}
      ${d.config.cooldown?`<p class="note">单次持仓止损清空后等待 ${d.config.cooldown} 根。已进入冷却 ${m.cooldowns} 次，到期重新评估 ${m.unlocked} 次。</p>`:''}
      ${d.curve.length?`<hr class="sep"><div class="row heading"><h2>权益走势</h2><div class="actions"><span class="legend up">组合</span><span id="bmLegend" class="legend blue">${sym(d.benchmark)} 买入持有</span><span class="legend down">回撤</span></div></div>
        <div class="between graph-controls"><div class="actions">
          ${d.beforeFlat?.length?`<div class="segments">${action('graph','完整区间','active','data-scope="all" aria-pressed="true"')}${action('graph','仅看清空前','','data-scope="active" aria-pressed="false"')}</div>`:''}
          ${action('toggleBM','隐藏基准','compact quiet','aria-pressed="false"')}
        </div><small id="windowNote">统计口径为完整区间</small></div>${chart(true)}
        <p class="muted">图表按时间抽样，指标使用完整序列。基准按${d.mode==='paper'?'启动前最近收盘':'首根开盘'}买入并扣除入场成本，期末按市值计算，未强制清仓。</p>`:empty('等待第一个收盘','推进回放或等待前向模拟的下一根收盘线。')}
    </section>
    <section class="panel">${heading('绩效与交易成本',m.smallSample?pill('卖出不足 30 笔 · 样本偏少','warn'):pill('卖出 '+m.sells+' 笔'))}
      <div class="grid">
        ${dl([['年化收益',pct(m.cagr,true)],['索提诺比率',num(m.sortino)],['卡尔玛比率',num(m.calmar)],['基准收益',pct(m.benchmark,true)],['基准 × 平均仓位',pct(m.matchedExposureBenchmark,true)]])}
        ${dl([['成交 / 卖出',m.trades+' / '+m.sells],['卖出盈利比例',pct(m.winRate)],['平均盈亏比',num(m.payoff)],['期望 / 笔',num(m.expectancy)],['最长连亏',m.worstStreak]])}
        ${dl([['总手续费',num(m.fees)],['费用 / 本金',pct(m.feeShare)],['总滑点',num(m.slippage)],['换手倍数',num(m.turnover)],['拒单 / 部分成交',m.rejected+' / '+m.partial]])}
      </div>
      <details><summary>策略相关性与统计口径</summary>
        ${m.correlations.map(x=>`<p>${strategy(x.a)}　×　${strategy(x.b)}　<b class="mono">${num(x.rho,3)}</b></p>`).join('')}
        <p>根据各策略逐周期权益收益计算相关性。样本过少或方差为零时显示「—」。年化类指标需要至少 30 天。每笔部分卖出单独计入已实现盈亏，盈亏比和胜率按卖出笔数计算。按平均仓位缩放的基准仅作粗略比较。</p>
      </details></section>`;
  }

  function intrabarPanel(d) {
    if(!d.samplesHash || !d.periodHash) return '';
    return `<section class="panel" id="intrabarPanel">
      ${heading('盘中回撤检查',action('intrabar','按小时检查','compact'))}
      <p class="subtle">用每笔模拟成交后的实际数量和现金按小时重新估值。${d.config.hours===1?'当前策略已按小时收盘计价，另可检查小时内的高低点压力。':'检查策略两次收盘之间曾经出现的回撤。'}不会重做交易或改变原报告。</p>
      <div id="intrabarResults" aria-live="polite"></div></section>`;
  }
  async function runIntrabar() {
    const current=report;
    const raw=await task('intrabar',{id:current.id},'按逐小时行情核对持仓回撤');
    if(report!==current || !$('#intrabarResults')) return;
    const p=JSON.parse(raw);
    const display=(key,label)=>{
      const v=p[key], hit=v.drawdown>=current.config.drawdown/100;
      return `<tr><td>${label}</td>${ncell(pct(v.drawdown,false,3),hit?'warn':'')}
        <td>${v.drawdown?(v.peakTime==null?'期初本金':date(v.peakTime)):'—'}</td>
        <td>${date(v.troughTime)}</td>${ncell(v.drawdown?num(v.peak):'—')}${ncell(v.drawdown?num(v.trough):'—')}</tr>`;
    };
    const change=(p.hourly.drawdown-p.strategy.drawdown)*100;
    $('#intrabarResults').innerHTML=`<hr class="sep">
      <div class="between heading"><p class="subtle">${num(p.count,0)} 个小时　·　${num(p.investedHours,0)} 小时有持仓</p>
        ${action('saveIntrabar','下载核验 JSON','quiet compact')}</div>
      ${table(['估值口径','>最大回撤','峰值 UTC','谷值 UTC','>峰值权益','>谷值权益'],[
        display('strategy',p.hours+'H 策略收盘'),display('hourly','逐小时收盘'),display('stress','同步高低点假设')])}
      <p class="note">${change>.0005?'逐小时收盘回撤比策略收盘多 '+num(change,3)+' 个百分点。':'逐小时和策略收盘的最大回撤一致或差距小于 0.001 个百分点。'}回撤达到设定值 ${pct(current.config.drawdown/100)} 的情形用黄色标出，仅供对照。</p>
      ${p.sealed?'':'<p class="alert">旧报告仅能校验聚合行情，无法确认每小时原始数据是否有变化。</p>'}
      <p class="sub">压力情景假设同一小时内所有持仓先同时达到各自最高价，再同时达到最低价。时间列按该小时起点显示。市场未必按此顺序变动，币种间也可能不同步。没有重新执行止损，不能据此判断实际触发时间或能否成交。</p>`;
    repriced={value:p,raw};
    toast('');
  }
  function allocation(d) {
    const m=d.metrics;
    if(!m.attribution) return '';
    const terminal=d.terminal||d.state;
    return `<section class="panel">
      ${heading('策略贡献',pill('期末 · '+(statuses[terminal.status]||'待确认'),colors[terminal.status]))}
      ${table(['策略','>权益','>收益率','>组合贡献','>最大回撤','>已实现','>浮动盈亏','>手续费','状态'],m.attribution.map(x=>
        `<tr><td>${strategy(x.id)}</td>${ncell(num(x.final))}${gain(x.total)}${gain(x.contribution)}${ncell(pct(x.maxDD))}
          ${ncell(num(x.realized),color(x.realized))}${ncell(num(x.unrealized),color(x.unrealized))}${ncell(num(x.fees))}
          <td>${pill(statuses[x.status],colors[x.status])}</td></tr>`))}
      <p class="sub">各自的收益率按分配给该策略的资金计算。组合贡献按组合初始本金计算，所有策略贡献相加等于组合收益。持仓时长按收盘仓位超过 1% 统计。</p>
      ${d.terminal?`<p class="subtle">期末持仓 ${pct(d.curve.at(-1)?.gross)}　·　在途 ${terminal.pending.length} 笔　${esc(terminal.reason)}</p>`:''}
      ${m.riskEvents?.length?`<details><summary>保护与退出记录　${m.riskEvents.length} 条</summary>
        ${table(['时间 UTC','范围','状态','原因'],m.riskEvents.map(e=>`<tr><td>${date(e.ts)}</td><td>${strategy(e.book)}</td>
        <td>${pill(events[e.kind],colors[e.kind])}</td><td class="wrap">${esc(e.reason)}</td></tr>`),'log')}</details>`:''}
      ${m.monthly?.length?`<details><summary>按月分解　${m.monthly.length} 个月</summary><p>按 UTC 归属月份，首尾月份可能只有部分数据。</p>
        ${table(['月份','>期初权益','>期末权益','>组合收益','>基准收益','>持仓 / 总根数'],m.monthly.slice().reverse().map(x=>`<tr><td>${esc(x.month)}</td>
          ${ncell(num(x.open))}${ncell(num(x.close))}${gain(x.total)}${gain(x.benchmark)}${ncell(x.active+' / '+x.bars)}</tr>`),'log')}</details>`:''}
    </section>`;
  }
  function versionNote(d) {
    if(d.version===state.version) return '';
    return `<div class="note">本记录仍按 ${esc(d.version)} 计算。复制参数创建的新研究或账户采用 ${esc(state.version)}，按十进制滑点取整，个别价格可能变化。跨版本报告不能直接配对。</div>`;
  }
  function manifest(d) {
    const c=d.config;
    return `<section class="panel">${heading('执行参数',pill(d.version))}
      <div class="row heading"><span class="subtle">${c.symbols.map(sym).join(' · ')}　/　${c.hours}H　/　${num(c.capital)} USDT</span>
        ${action('reuse','载入研究页','compact')}</div>
      ${table(['策略','标的','>预算占比','>观察期','>初始金额'],c.books.map(b=>`<tr><td>${strategy(b.id)}</td><td>${multi(b.id)?'全部':sym(b.symbol)}</td>
        ${ncell(num(b.weight,1)+'%')}${ncell(b.window)}${ncell(num(c.capital*b.weight/100))}</tr>`))}
      <details><summary>查看风控、撮合和校验值</summary>
        <div class="split">${[limits,costs].map(group=>dl(Object.entries(group).map(([k,v])=>[v[0],c[k]??0]))).join('')}</div>
        <hr class="sep">
        <p>精度快照　${d.instrumentTime?date(d.instrumentTime)+' UTC':'静态假设'}</p>
        ${[['行情',d.historyHash||d.observedHash],['稳健性验证行情（含最长预热）',d.evaluation?.inputs?.historyHash],['配置',d.settingsHash],['事件',d.eventsHash],['流水链',d.chain]].map(([k,v])=>v?`<p>${k}</p><code class="code">${esc(v)}</code>`:'').join('')}
      </details></section>`;
  }
  function robustness(d) {
    const e=d.evaluation, mc=d.monteCarlo;
    const bootstrap=mc?`<section class="panel">${heading('重抽样情景',pill(mc.paths+' 条路径'))}
      <div class="stats">${stat('收益第 5 百分位',pct(mc.p05,true))}${stat('收益中位数',pct(mc.median,true))}${stat('回撤第 95 百分位',pct(mc.dd95))}${stat('负收益样本比例',pct(mc.negative))}</div>
      <p class="subtle">以 ${mc.days} 个完整日收益为样本，按 ${mc.block} 天区块重复抽取，随机种子 ${mc.seed}。未在新路径上重跑风控，结果不能解释为未来亏损概率。</p>
      </section>`:'';
    if(!e) return bootstrap;
    const cases=[['共同区间',e.base],['前段约 60%',e.inSample],['后段约 40%',e.outOfSample],['费用和滑点 ×2',e.stress],
      ['延迟 +1 根',e.latency],['成交量上限 ÷5',e.liquidity],...e.sensitivity.map(x=>['观察期 ×'+x.scale,x])];
    return `<section class="panel">${heading('稳健性验证',pill('逐步一致 '+e.prefixBars+' 根',e.prefixPassed?'up':'warn'))}
      <p class="subtle">共同起点 ${date(e.start)} UTC　·　样本分界 ${date(e.split)} UTC。为预留最长观察期，起点可能与主报告不同。各分段独立重置本金。</p>
      ${e.inputs?`<p class="sub">从 ${date(e.inputs.historyStart)} UTC 起额外保留 ${e.inputs.warmupBars} 根预热数据。复现时校验覆盖全部观察期的行情摘要。</p>`:'<p class="sub">此旧报告保留了共同起点，未单独记录最长观察期所用的行情摘要。</p>'}
      ${table(['情景','>净收益','>回撤','>基准','>平均仓位','>成交','>卖出'],cases.map(([label,x])=>`<tr><td>${label}</td>${gain(x.total)}${ncell(pct(x.maxDD))}${gain(x.benchmark)}${ncell(pct(x.avgExposure))}${ncell(x.trades)}${ncell(x.sells,x.smallSample?'warn':'')}</tr>`))}
      ${e.standalone?.length?`<hr class="sep"><h3>相同预算下单独运行</h3>
        <p class="sub">逐个策略独立分配 ${num(e.standalone[0].weight,1)}% 本金，保留原有组合和单币种限制。与原组合中的实际贡献分开解读。</p>
        ${table(['方案','>净收益','>最大回撤','>平均仓位','>卖出','>手续费 / 本金'],[e.base,...e.standalone].map(x=>`<tr>
          <td>${x.id?strategy(x.id):'原组合'}</td>${gain(x.total)}${ncell(pct(x.maxDD))}${ncell(pct(x.avgExposure))}
          ${ncell(x.sells,x.smallSample?'warn':'')}${ncell(pct(x.feeShare))}</tr>`))}`:''}
      <hr class="sep"><h3>滚动训练与样本外验证</h3>
      ${table(['训练起点','测试区间 UTC','>窗口倍数','>训练收益','>测试收益','>测试回撤','>测试卖出'],e.walkForward.map(f=>`<tr><td>${date(f.trainStart,10)}</td><td>${date(f.testStart,10)} → ${date(f.end,10)}</td>${ncell(f.scale)}${gain(f.train.total)}${gain(f.test.total)}${ncell(pct(f.test.maxDD))}${ncell(f.test.sells,f.test.smallSample?'warn':'')}</tr>`))}
      <p class="sub">训练阶段按累计收益减最大回撤选择窗口，后续测试段不参与该次选择。黄色卖出数小于 30。成本等压力参数受输入上下限约束。</p></section>`+bootstrap;
  }
  function references(d) {
    if(!d.passive) return '';
    const others=state.reports.filter(r=>r.id!==d.id&&r.scope===d.comparisonGroup);
    return `<section class="panel" id="benchmarks">${heading('同一行情下的对照','<small>回测区间与入场成本相同</small>')}
      ${table(['持有方式','>初始配置','>净收益','>最大回撤'],[['现金',d.passive.cash],
        [sym(d.benchmark)+' 满仓',d.passive.single],['所选标的等额买入',d.passive.basket]].map(([name,b])=>
          `<tr><td>${name}</td>${ncell(pct(b.initialWeight))}${gain(b.total)}${ncell(pct(b.maxDD))}</tr>`))}
      <p class="sub">现金按零利息计算。等额买入的初始配置受组合与单币种上限约束。被动基准只在起点买入一次，不再调仓，忽略最小手数和成交量。</p>
      <hr class="sep">${heading('与其他报告比较',pill(others.length+' 份可比'))}
      ${others.length?`<div class="form-grid two"><label class="field">对比报告<select id="against">${others.map(r=>option(r.id,r.title+' · '+date(r.created),null)).join('')}</select></label>
        <div class="actions">${action('contrast','对比两份报告','compact')}</div></div><div id="comparison" aria-live="polite"></div>`:
        '<p class="subtle">可复制本报告的参数，更换策略或调整风控，运行后在这里比较。</p>'}
      <p class="sub">仅匹配相同引擎、正式区间行情、周期、标的顺序、本金、交易规则、费用、滑点、延迟与参与率的报告。预热期可以不同。</p>
      </section>`;
  }
  async function contrast() {
    const a=report, key=$('#against').value;
    const [b,diff]=await Promise.all([api('report?id='+key),api('contrast?id='+a.id+'&with='+key)]);
    if(report!==a||$('#against')?.value!==key) return;
    const fields={...costs,...limits,books:['策略与预算']};
    const changed=diff.changed.map(k=>esc(fields[k]?.[0]||k)).join('、')||'无';
    const rows=[['组合收益','total',pct],['最大回撤','maxDD',pct],['平均仓位','avgExposure',pct],
      ['持仓超过 1% 的周期','activeBars',x=>num(x,0)],['手续费','fees',num],['滑点','slippage',num],['卖出笔数','sells',x=>num(x,0)]];
    $('#comparison').innerHTML=`<div class="note">A　${esc(a.title)}<br>B　<a href="#report/${b.id}">${esc(b.title)} ↗</a><br>参数差异　${changed}</div>
      ${table(['指标','>A / 当前','>B / 对照','>A − B'],rows.map(([k,f,format])=>
        `<tr><td>${k}</td>${ncell(format(a.metrics[f]))}${ncell(format(b.metrics[f]))}${ncell(format(diff.delta[f]))}</tr>`))}
      <p class="subtle">${num(diff.bars,0)} 根对齐，双方同时持仓超过 1% 有 ${num(diff.bothActive,0)} 根。逐周期收益相关系数 ${num(diff.correlation,3)}。</p>
      ${a.metrics.smallSample||b.metrics.smallSample?'<p class="alert">至少一份报告的卖出不足 30 笔。留意持仓差异和停机时间，避免按区间收益直接选策略。</p>':''}`;
  }
  function periodPanel(d) {
    const days=(d.end-d.start)/hour/24;
    const choices=(state.windowDays||[]).filter(n=>n*2<=days);
    if(!choices.length||!d.comparisonGroup) return '';
    const preferred=choices.filter(n=>days/n>=6).at(-1)??choices[0];
    const others=state.reports.filter(r=>r.id!==d.id&&r.scope===d.comparisonGroup);
    return `<section class="panel" id="windowPanel">
      ${heading('不同起点的表现',pill('固定参数 · 分段重跑'))}
      <p class="subtle">从报告终点向前取最多 10 段等长、不重叠的行情。每段重新分配初始资金，独立计算持仓和风控，预热只读此前历史。</p>
      <div class="form-grid window-form">
        <label class="field">每段长度<select id="windowLength">${choices.map(n=>option(n,n+' 天 × '+Math.min(10,Math.floor(days/n))+' 段',preferred)).join('')}</select></label>
        <label class="field">同区间对照<select id="windowOther">
          ${option('','只看本报告',others[0]?.id||'')}${others.map(r=>option(r.id,r.title+' · '+date(r.created),others[0]?.id)).join('')}
        </select></label>
        ${action('windows','分段重跑','wide')}
      </div><div id="windowResults" aria-live="polite"></div></section>`;
  }
  async function runWindows() {
    const current=report, partner=$('#windowOther').value, days=Number($('#windowLength').value);
    const label=i=>i?'B':'A';
    const raw=await task('windows',{id:current.id,days,with:partner||null},'按原报告参数重跑分段');
    const p=JSON.parse(raw);
    if(report!==current || $('#windowOther')?.value!==partner || Number($('#windowLength')?.value)!==days) return;
    const scale=Math.max(.0001,...p.rows.flatMap(r=>r.trials.map(t=>Math.abs(t.total))));
    const band=v=>{
      const length=49*Math.abs(v)/scale;
      return `<span class="win-band" aria-hidden="true"><i style="width:${length}%;left:${v<0?50-length:50}%;background:var(--${v<0?'red':'mint'})"></i></span>`;
    };
    const pair=p.summaries.length===2;
    const rows=p.rows.flatMap(r=>r.trials.map((t,i)=>`<tr>
      <td class="mono">${i?'':date(r.start,10)}</td>
      ${pair?'<td class="mono">'+label(i)+'</td>':''}
      <td class="win-bars">${band(t.total)}</td>${gain(t.total)}${ncell(pct(t.maxDD))}
      ${gain(t.benchmark)}${ncell(pct(t.avgExposure))}${ncell(num(t.sells,0))}
      <td class="${t.status==='stopped'?'warn':''}">${t.flatAt?date(t.flatAt):esc(statuses[t.status]||t.status)}</td>
    </tr>`));
    $('#windowResults').innerHTML=`<div class="between heading"><p class="subtle">${date(p.start)} — ${date(p.end)} UTC　·　${p.days} 天 × ${p.count} 段</p>
      ${action('saveWindows','下载分段 JSON','quiet compact')}</div>
      ${p.summaries.map((s,i)=>`<div class="note"><strong>${label(i)}　${esc(s.title)}</strong><br>
        盈利 ${s.wins} 段，亏损 ${s.losses} 段，持平 ${s.zeros} 段。收益中位数 ${pct(s.median,true)}，最差 ${pct(s.worst,true)}，最好 ${pct(s.best,true)}。<br>
        期末已停机 ${s.stopped} 段，卖出不足 30 笔 ${s.smallSamples} 段。收益高于 ${sym(p.benchmark)} 持有 ${s.beatBenchmark} 段。</div>`).join('')}
      ${table(['起点 UTC',...(pair?['组']:[]),'收益分布','>净收益','>回撤','>'+sym(p.benchmark)+' 持有','>平均持仓','>卖出','清空时间 UTC / 期末状态'],rows)}
      <p class="sub">${p.omittedBars?'原报告前 '+num(p.omittedBars,0)+' 根未纳入本次分段。':''}各段重新起算，不能直接复利拼接。相邻市场可能相关。更换起点属于历史敏感性检查，不能代替未见行情上的验证。</p>`;
    measured={value:p,raw};
    toast('');
  }
  function saveJson(value,name,raw) {
    const a=document.createElement('a');
    a.download='astra-'+name+'-'+value.checksum.slice(0,12)+'.json';
    a.href=URL.createObjectURL(new Blob([raw??JSON.stringify(value,null,2)],{type:'application/json'}));
    document.body.append(a); a.click(); a.remove();
    setTimeout(()=>URL.revokeObjectURL(a.href),5000);
  }
  async function reportView(id,gen) {
    const d=await api('report?id='+id);
    if(gen!==generation) return;
    report=d;
    page.innerHTML=hero('02　/　STUDY REPORT',d.title,date(d.start)+' → '+date(d.end)+' UTC　·　期末按收盘估值',
      `<a href="#cockpit/report/${d.id}" class="btn">驾驶舱 ↗</a><a href="#lab" class="btn">研究设置</a>${action('reproduce','核对复现')}${action('reuse','复制参数','primary')}`)+
      `<div class="layout"><div class="stack">${versionNote(d)}<div id="repro" class="note" hidden></div>${overview(d)}${intrabarPanel(d)}${references(d)}${periodPanel(d)}${allocation(d)}${robustness(d)}${manifest(d)}${journal(d)}</div>
        <aside class="stack">${archives(id)}<div class="note">回测包含模拟成本，交易所精度采用单次快照。极端行情、排队和实际网络延迟可能改变结果。</div></aside></div>`;
    plots.display(d.curve,true,d.config.capital);
  }
  function switches(obj,key='',inactive=false) {
    if(!inactive&&key&&(obj.status==='cooldown'||obj.coolAfterExit)) {
      return action('halt','永久停止','danger compact',`data-book="${key}"`);
    }
    if(inactive || !['running','paused'].includes(obj.status)) return '';
    const attrs=key?`data-book="${key}"`:'',paused=obj.status==='paused';
    return `<div class="actions">${action(paused?'resume':'pause',paused?'恢复':'暂停','compact',attrs)}
      ${action('halt','停止并退出','danger compact',attrs)}</div>`;
  }
  function books(d) {
    const st=d.state, items=Object.entries(st.books);
    const controls=Boolean(d.mode&&!d.archived);
    const holdings=items.flatMap(([k,b])=>Object.entries(b.positions).map(([s,p])=>{
      const px=st.prices[s], total=px*p.qty;
      return `<tr><td>${strategy(k)}</td><td>${sym(s)}</td>${ncell(p.qty)}${ncell(num(p.basis/p.qty))}${ncell(num(px))}
        ${ncell(num(total))}${ncell(num(total-p.basis),color(total-p.basis))}${gain(total/p.basis-1)}</tr>`;
    }));
    return `<section class="panel">${heading('策略分账',`<small>保留现金　${num(st.reserve)} USDT</small>`)}
      ${table(['策略','状态','>可用现金','>冻结','>权益','>已实现','>费用','操作'],items.map(([k,b])=>{
        const nav=b.cash+Object.entries(b.positions).reduce((total,[s,p])=>total+p.qty*st.prices[s],0);
        const waiting=d.archived?'':b.eligible?`<br><small>最早 ${date(b.eligible)} UTC</small>`:b.coolAfterExit?'<br><small>卖清后进入冷却</small>':'';
        return `<tr><td>${strategy(k)}</td><td>${pill(d.archived?'已封存':statuses[b.status],d.archived?'':colors[b.status])}${waiting}</td>${ncell(num(b.cash-d.frozen[k]))}${ncell(num(d.frozen[k]))}
          ${ncell(num(nav))}${ncell(num(b.realized),color(b.realized))}${ncell(num(b.fees))}<td>${switches(b,k,!controls||['exiting','stopped'].includes(st.status))||'—'}</td></tr>`;
      }))}
      <details><summary>策略最近一次决策</summary>${items.map(([k,b])=>`<p>${strategy(k)}　${esc(b.reason)}　·　连续亏损卖出 ${b.streak} 笔</p>`).join('')}</details></section>
      <section class="panel">${heading('持仓',pill(holdings.length+' 笔'))}
        ${holdings.length?table(['策略','标的','>数量','>含费均价','>收盘','>市值','>浮动盈亏','>涨跌'],holdings):'<p class="subtle">当前账户没有资产持仓。</p>'}
        <hr class="sep">${heading('在途委托',pill(st.pending.length+' 笔'))}
        ${st.pending.length?table(['策略','标的','方向','>数量','>参考价','>冻结金额','最早撮合 UTC','类型'],st.pending.map(o=>
          `<tr><td>${strategy(o.book)}</td><td>${sym(o.symbol)}</td><td>${o.side==='buy'?'买入':'卖出'}</td>${ncell(o.qty)}${ncell(num(o.reference))}${ncell(num(o.reserve))}<td>${date(o.due)}</td><td>${o.emergency?'保护性':'普通'}</td></tr>`)):'<p class="subtle">当前没有未完成的委托。</p>'}
      </section>`;
  }

  function publicBook(d) {
    const q=d.depth;
    if(!q) return '';
    const label={ok:'有效',unavailable:'获取失败',late:'晚于窗口',stale:'过期'};
    const head=heading('公开盘口与模拟成交',pill('20 档 · 仅观察'));
    if(q.error) return `<section class="panel">${head}<p class="alert bad">${esc(q.error)}</p></section>`;
    return `<section class="panel" id="depth">${head}
      <div class="stats">${stat('有效记录',q.valid+' / '+q.count,'按普通委托统计')}
        ${stat('深度不足',q.thin,'未覆盖整笔委托',q.thin?'warn':'')}
        ${stat('同量可比',q.comparable,'已取得模拟成交价')}
        ${stat('平均不利差',num(q.averageBps)+' bp','逐单算术平均',q.averageBps>0?'warn':'')}</div>
      ${q.rows.length?table(['观察 UTC','策略','标的','方向','>距开盘 / 秒','>价差 bp','>数量覆盖','>盘口均价','>模拟成交价','>不利差 bp','记录'],q.rows.map(r=>
        `<tr><td>${date(r.received,19)}</td><td>${strategy(r.book)}</td><td>${sym(r.symbol)}</td><td>${r.side==='buy'?'买入':'卖出'}</td>
          ${ncell(num((r.received-r.due)/1000,1))}${ncell(num(r.spreadBps))}${ncell(pct(r.ratio),r.ratio<1?'warn':'')}
          ${ncell(num(r.observed,4))}${ncell(num(r.simulated,4))}${ncell(num(r.adverseBps),r.adverseBps>0?'warn':'')}
          <td>${pill(label[r.status]||'未知',r.status==='ok'?'':'warn')}<br><small class="mono">${esc(r.oid)}</small></td></tr>`),'log'):
        '<p class="subtle">等待后续普通模拟委托。不会用日后的盘口代替当时的报价。</p>'}
      <details><summary>如何理解交易成本偏差</summary>
        <p>自动推进或同步入账后读取公开买卖盘。只记录当期到期的普通委托，不含保护单和人工补算。观察窗口是开盘后 3 分钟，拒绝过时或异常报价。下单量、资金和账户不会发给交易所。</p>
        <p>按同账户的委托顺序消耗可见数量，分账之间不重复使用。数量覆盖按原申请数量计算。成交前显示全量估价，成交后按实际模拟成交量重新计算均价。可见深度不足时留空。</p>
        <p>不利差为正表示当时可见价格比模拟成交价更贵或卖得更低。这里未加手续费。最近 20 条在表中显示，完整快照随账户 JSON 导出。盘口可能瞬间撤销，估算不代表真实成交。</p>
      </details>
    </section>`;
  }
  function accounts(id,risk) {
    return `<section class="panel flush">${heading('账户列表',pill(state.runs.length+' 个'))}
      <div class="history">${state.runs.map(r=>{
        const k=r.archived?'archived':r.status;
        return `<a href="#${risk?'risk':'books'}/${r.id}" class="entry ${id===r.id?'active':''}"><div class="row"><strong>${esc(r.name)}</strong>
          ${pill(r.issue?'待检查':r.unclosed?'带仓封存':statuses[k],r.issue||r.unclosed?'warn':colors[k])}</div>
          <small>${modes[r.mode]} · ${num(r.bars,0)} 根</small><small>${date(r.last)} UTC</small></a>`;
      }).join('')||'<span class="entry subtle">还没有模拟账户</span>'}</div></section>`;
  }
  function controls(d,r,risk) {
    const st=d.state, replay=d.mode==='replay', done=replay && st.last===d.end;
    const seal=!replay&&Object.values(st.books).some(b=>Object.keys(b.positions).length>0);
    const changes=`<div class="actions">${action('verify','核验账本','compact')}${!d.archived?(seal?action('seal','带仓封存','compact danger'):action('archive','归档','compact quiet')):''}
      ${d.commands?action('compare','逐笔复跑','compact'):''}
      <a class="btn compact quiet" href="#${risk?'books':'risk'}/${d.id}">${risk?'持仓与交易':'风险详情'} ↗</a></div>`;
    return `<section class="panel stack tight">
      <div class="between"><div class="actions"><h2 class="break">${esc(d.name)}</h2>${pill(modes[d.mode])}${pill(d.archived?'已归档':statuses[st.status],d.archived?'':colors[st.status])}</div>
      ${switches(st,'',d.archived)}</div>
      <p class="subtle">${date(d.start)} → ${date(st.last)} UTC　·　${st.bars} 根　·　${d.config.hours}H　·　版本 ${d.revision}
        ${d.recovered?'　·　人工补算 '+d.recovered+' 根':''}</p>
      ${st.reason?`<p class="alert">${esc(st.reason)}</p>`:''}
      ${d.issue?`<p class="alert bad">${esc(d.issue)}</p>`:''}
      ${d.unclosed?'<p class="alert">此账户带仓封存。资产按封存前最后的收盘价估值，未模拟卖出，后续不会再推进。</p>':''}
      ${!d.archived&&st.status==='paused'?'<p class="alert">暂停仅禁止增加风险。已有持仓继续计价，卖单与保护性退出仍可能成交。</p>':''}
      ${!d.archived&&st.status==='exiting'?'<p class="alert bad">尚未清空。请检查在途退出委托和小额残仓，只有零挂单且零持仓才能确认停止。</p>':''}
      ${!d.archived && replay?(done?'<p class="note">已到回放终点，保留期末持仓和未成交记录。归档会撤销模拟委托并封存当时持仓。</p>':
        `<div class="between"><div class="actions">${[1,24,168,50000].map(n=>action('advance',n===50000?'到终点':'＋ '+n+' 根',n===1?'primary':'',`data-count="${n}"`)).join('')}</div>
          <small>回放终点 ${date(d.end)} UTC</small></div>`):''}
      ${!d.archived && !replay && st.status!=='stopped'?`<div class="between"><span class="subtle">${state.auto?'服务运行期间自动检查收盘行情':'自动同步已关闭，需手动同步'} · 待处理 ${r.missing} 个周期</span>
        ${r.missing>1&&r.missing<=720?action('recover','确认历史补算','compact'):''}</div>`:''}
      <div class="between">${changes}<span class="muted mono">${d.id}</span></div>
      <div id="proof" class="note" hidden></div>
    </section>`;
  }
  function observationRecord(d) {
    const p=d.forward;
    if(!p) return '';
    const mark=p.reviewed.includes(p.week);
    return `<section class="panel" id="weekly">
      ${heading('四周前向记录',pill(p.complete?'记录完整':'核验中',p.complete?'up':''))}
      <div class="stats three">${stat('已覆盖的真实时间',num(p.observedHours/24,1)+' 天','目标 28 天，从创建时刻计起')}
        ${stat('按时入账',num(p.timely,0)+' / '+num(d.state.bars,0),'收盘后 '+p.windowMinutes+' 分钟内')}
        ${stat('延迟 / 人工补算',num(p.delayed,0)+' / '+num(p.recovered,0),'最长自动入账延迟 '+num(p.maxLagMs/1000,1)+' 秒',p.delayed||p.recovered?'warn':'')}</div>
      <div class="between"><div class="actions">${[1,2,3,4].map(i=>pill('第 '+i+' 周 · '+(p.reviewed.includes(i)?'已核验':i<p.week?'未核验':i===p.week?'本周':'待开始'),p.reviewed.includes(i)?'up':i<p.week?'warn':'')).join('')}</div>
        ${p.canReview?action('review','确认本周对账','compact'):mark?pill('本周已核验','up'):''}</div>
      <p class="subtle">最新收盘${p.caughtUp?'已处理':'待处理'}　·　品种规则${p.rulesCurrent?'有效':'需同步或核实'}　·　人工干预 ${p.manualControls} 次　·　卖出 ${d.metrics.sells} 笔</p>
      <p class="note">周次从创建时起每 7 天计算，漏记无法补签。核验前请核对现金、持仓和在途单。四周记录用于检查运行连续性，不能证明策略盈利，也不会自动开启实盘。</p>
      ${d.reviews?.length?`<details><summary>每周核验凭据</summary>${table(['周次','记录时间 UTC','>成交','>挂单','流水摘要'],d.reviews.map(r=>`<tr><td>${r.week}</td><td>${date(r.at)}</td>${ncell(r.fills)}${ncell(r.pending)}<td class="mono">${esc(r.checksum.slice(0,16))}</td></tr>`))}</details>`:''}
    </section>`;
  }
  function riskPanel(d) {
    const eq=d.metrics.final, s=d.state;
    const used=Object.fromEntries(d.config.symbols.map(k=>[k,0]));
    for(const b of Object.values(s.books)) for(const [sym,p] of Object.entries(b.positions)) used[sym]+=s.prices[sym]*p.qty;
    const exp=Object.values(used).reduce((a,b)=>a+b,0);
    return `<section class="panel">${heading('账户保护线','<span class="chip">USDT</span>')}
      <div class="stats">${stat('当前权益',num(eq))}${stat('历史高点',num(s.peak))}
        ${stat('日初权益',num(s.dayStart),esc(s.day||'待首根收盘'))}${stat('当前回撤',pct(1-eq/s.peak))}</div>
      ${table(['条件','>触发权益','>剩余缓冲','状态'],Object.entries(d.lines).map(([k,line])=>`<tr><td>${esc(k)}</td>${ncell(num(line))}${ncell(num(eq-line),eq<=line?'down':'')}<td>${eq<=line?pill('达到阈值','down'):pill('线以上','up')}</td></tr>`))}
      <hr class="sep">${heading('仓位与额度')}
      ${table(['范围','>市值','>占比','>上限','>剩余额度'],[['组合',exp],...Object.entries(used)].map(([k,v])=>{
        const cap=(k==='组合'?d.config.gross:d.config.perAsset)/100;
        return `<tr><td>${sym(k)}</td>${ncell(num(v))}${ncell(pct(v/eq))}${ncell(pct(cap))}${ncell(num(eq*cap-v),v>eq*cap?'down':'')}</tr>`;
      }))}
      <p class="sub">价格变化可能让已有仓位被动超限。系统将撤销新增风险的委托并尝试减仓，成交取决于下一个可撮合时点。</p></section>`;
  }
  function exchangeReceipts() {
    const receipts=state.demo||[];
    const venue={accepted:'已受理',live:'在途',new:'撮合中',unknown:'待核实',cancel_requested:'正在撤销',partially_filled:'部分成交',filled:'全部成交',cancelled:'已撤销'};
    return `<details ${receipts.length?'open':''}><summary>Bitget Demo 回执　${receipts.length} 条</summary>
      <p>供独立的模拟交易所联调使用。网页只读取本地记录。委托受理后需再查询实际成交，暂未核实的请求不得重发。</p>
      ${receipts.length?table(['时间 UTC','标的','方向','状态','>委托量','>累计成交','客户端编号'],receipts.map(r=>`<tr>
        <td>${date(r.ts)}</td><td>${sym(r.symbol)}</td><td>${r.side==='buy'?'买入':'卖出'}</td>
        <td>${pill(venue[r.phase]||r.phase,['filled','cancelled'].includes(r.phase)?'up':'warn')}</td>
        ${ncell(esc(r.qty))}${ncell(esc(r.filled??'—'))}<td class="mono">${esc(r.id)}</td></tr>`),'log'):''}</details>`;
  }
  function health() {
    return `<section class="panel">${heading('系统与恢复',pill('实盘关闭'))}
      ${state.error?`<p class="alert bad">${esc(state.error)}</p>`:''}
      ${state.quarantine?.length?`<p class="alert bad">已隔离账户　${state.quarantine.map(esc).join(' / ')}</p>`:''}
      <div class="stats three">${stat('自动收盘检查',state.auto?'已启用':'已关闭',state.lastPoll?date(state.lastPoll)+' UTC':'服务运行时生效')}
        ${stat('服务运行时长',num((state.now-state.started)/60000,0)+' min','单机 SQLite 账本')}
        ${stat('本次启动最近同步',state.lastSync?date(state.lastSync).slice(11):'—',state.lastSync?date(state.lastSync,10)+' UTC':'缓存时间见市场总览')}</div>
      <div class="between"><p class="subtle">备份工作台账本与公开行情，不包含旧账户和密钥。文件保存在数据目录的 studio/backups 下。</p>
        ${action('backup','创建备份')}</div>
      ${exchangeReceipts()}
      <hr class="sep">${heading('系统记录','<small>最近 80 条</small>')}
      ${state.notes.length?table(['UTC','类别','账户','记录'],state.notes.map(n=>`<tr><td>${date(n.ts)}</td><td>${pill(events[n.kind]||n.kind,colors[n.kind])}</td><td>${esc(n.run||'系统')}</td><td class="wrap">${esc(n.body)}</td></tr>`),'log'):'<p class="subtle">暂时没有系统事件。</p>'}
      </section>`;
  }
  function guardPanel(d) {
    const g=state.btcGuard, b=d.state.books.btcguard;
    if(!g || !b || d.mode!=='paper' || d.archived) return '';
    const cfg=d.config.books.find(x=>x.id===g.id);
    const signal=cfg.window===g.spec.window?g.signal:null;
    const active=g.active && state.auto && state.aiEnabled && state.aiWindow;
    const ai=!g.active?'专属模式未开启':!state.aiEnabled?'AI 未配置':active?
      '自动研判至 '+date(active.through+8*hour).slice(5)+' 北京时间':'自动研判已关闭';
    const held=Boolean(b.positions.BTCUSDT);
    const paused=d.state.status!=='running'||b.status!=='running'||d.issue;
    const status=paused?'暂停新增仓位':!signal?'等待数据':!state.auto?'手动推进':
      held?(signal.exit?'触发退出条件':signal.tier<b.target?.BTCUSDT?'触发降仓条件':'维持持仓'):
      signal.entry?'满足入场条件':'等待入场条件';
    const header=heading(strategy(g.id),pill(status,paused||!signal?'warn':'blue'));
    return `<section class="panel">${header}
      ${signal?`<div class="stats">
        ${stat('EMA 240 小时',num(signal.fastEMA),'慢线 EMA 480　'+num(signal.slowEMA))}
        ${stat('入场上轨 · '+cfg.window+' 小时',num(signal.priorHigh),'退出下轨 72 小时　'+num(signal.priorLow))}
        ${stat('年化波动率',num(signal.annualVolPct)+'%','近 168 小时 · 策略资金档位 '+pct(signal.tier,false,0))}
        ${stat('BTC 收盘 · USDT',num(signal.close),date(signal.asOf+8*hour)+' 北京时间')}
      </div><p class="sub">快线须高于慢线 0.5% 以上，收盘同时突破快线与入场上轨，且波动档位大于零。策略预算占本金 ${num(cfg.weight,1)}%，持仓期间只减不加。</p>`:
      `<p class="sub">${cfg.window===g.spec.window?'等待 721 根连续且最新的 BTC 小时线。':'此账户使用自定义通道，实际判断见策略分账。'}</p>`}
      <div class="row"><small>GPT 提出初始规则，模拟引擎执行。后续 AI 研判独立记录。　${ai}</small><a href="#ai">查看研判 ↗</a></div>
    </section>`;
  }
  async function accountView(id,risk,gen) {
    const preferred=state.btcGuard?.active?state.btcGuard.runId:null;
    const selected=id?state.runs.find(x=>x.id===id):(state.runs.find(x=>x.id===preferred)||state.runs.find(x=>!x.archived)||state.runs[0]);
    let d, error;
    if(selected) {
      try { d=await api('account?id='+selected.id); }
      catch(e) { error=e.message; }
    }
    if(gen!==generation) return;
    account=d;
    if(!id&&selected) {
      pageKey='#'+(risk?'risk':'books')+'/'+selected.id;
      history.replaceState(null,'',pageKey);
    }
    const title=risk?hero('04　/　RISK & AUDIT','风险与日志','核对保护线、账户事件和本地备份。暂停或重启不会重置风险起点。',action('refresh','刷新')):
      hero('03　/　SIMULATION','模拟账户','历史回放与前向模拟各自保存进度，账户之间不共享资金。',(d?`<a class="btn" href="#cockpit/account/${d.id}">驾驶舱 ↗</a>`:'')+action('refresh','刷新')+'<a class="btn primary" href="#lab">＋　新建账户</a>');
    const content=d?versionNote(d)+controls(d,selected,risk)+(risk?observationRecord(d)+riskPanel(d):guardPanel(d)+overview(d)+allocation(d))+books(d)+publicBook(d)+journal(d)+manifest(d):
      empty(error?'无法打开该账户':'创建第一份模拟账户',error||'到策略研究页选择交易对与策略，再选择历史回放或前向模拟。','<a class="btn" href="#lab">前往研究页 →</a>','panel');
    page.innerHTML=title+(risk?'':pilotDesk.link(state.pilotSummary))+`<div class="layout rail"><aside class="stack">${accounts(selected?.id,risk)}
      <div class="note">${risk?'风险按每根开盘与收盘检查，K 线内部的价格路径不可见。停止后请核实持仓与未完成委托。':'历史回放由你手动推进。前向模拟需保持本地服务运行。断线跨过多个收盘时，须人工确认补算。'}</div></aside>
      <div class="stack">${risk?health():''}${content}</div></div>`;
    if(d&&!risk) plots.display(d.curve,true,d.config.capital);
  }

  function modelPanel(gpt,job) {
    const latest=state.advice.recent[0], a=latest?.answer, schedule=state.aiWindow;
    const beijing=t=>date(t+8*hour,19).slice(5);
    const model=gpt?'GPT-6.3 Astra':state.model;
    const fresh=!!latest && latest.ts===state.radar?.asOf && state.radar?.current;
    const snapshots=Object.entries(a?.snapshot||{});
    if(!gpt && !latest) return '';
    const control=!gpt||!state.aiEnabled?'':!state.auto?
      '<p class="note">手动模式仅支持单次研判。</p>':
      schedule?`<div class="row"><p class="sub">下次 ${beijing(schedule.next)} 北京时间<br>截至 ${beijing(schedule.through)} 收盘</p>
        ${action('aiStop','停止自动研判','quiet')}</div>`:
      `<div class="row ai-controls"><select id="aiHours" aria-label="自动研判时长">
        <option value="1">下一个整点</option><option value="6">接下来 6 个整点</option><option value="24">接下来 24 个整点</option></select>
        ${action('aiStart','开启自动研判','quiet')}</div>`;
    return `<section class="panel ai-panel">
      <div class="bar-ai">${heading('行情研判',pill(job?.state==='running'?'研判中':fresh?'本小时记录':latest?'上次记录':'待研判',fresh?'up':''))}
        <small class="mono">${esc(a?.model||model||'')}</small></div>
      ${job?.state==='failed'?`<p class="alert bad">${esc(job.error)}</p>`:''}
      ${latest?`<div class="ai-grid"><div>
        <p class="kicker">BTC / USDT　·　${beijing(latest.created)} 北京时间</p>
        <div class="regime"><b class="${colors[a.regime]||''}">${esc(regimes[a.regime]||a.label)}</b><span>模型自评 ${pct(a.confidence,false,0)}</span></div>
        <p>适配策略　<strong>${strategy(a.strategy)}</strong></p>
        <p class="sub">${esc(a.fit||'')}</p>
        ${a.strategy!=='idle'&&strategySpec(a.strategy)?`<a href="#lab/${esc(a.strategy)}">查看策略参数 →</a>`:''}
      </div><div class="ai-reasons">
        ${(a.reasons||[]).map(v=>`<p>${esc(v)}</p>`).join('')}
        ${a.invalidation?`<p class="warn">需重新评估　${esc(a.invalidation)}</p>`:''}
      </div></div>
      <div class="badges ai-tags">${snapshots.map(([k,v])=>`<span class="pill">${sym(k)}　${num(v.last)}　${pct(v.sinceClosePct/100,true,3)}</span>`).join('')}</div>
      <p class="sub">依据 ${beijing(latest.ts)} 收盘数据${snapshots.length?'及盘中公开报价。上方涨跌相对该小时收盘。':'。'} 模型自评不等于胜率。策略建议不改变仓位。</p>`:
        state.btcGuard?.active?'<p class="sub">仅用 BTC 已收盘小时线评估专属策略或观望，记录依据与失效条件。</p>':
        '<p class="sub">根据三种现货行情，在五种策略与观望中选择研究候选，记录依据与失效条件。</p>'}
      ${gpt?`<div class="auto-ai"><div><h3>逐小时研判　${pill(schedule?'运行中':'已关闭',schedule?'up':'')}</h3>
        <p class="sub">每个整点收盘后至多请求一次，按 API 用量计费。到期或工作台重启即停止。</p></div>${control}</div>`:''}
    </section>`;
  }
  function observation() {
    const a=state.advice, r=state.radar;
    const gpt=state.aiProvider==='openai',job=state.jobs.filter(j=>j.kind==='observe').at(-1);
    const recorded=r?.current&&a.recent.some(x=>x.ts===r.asOf);
    const guard=state.btcGuard?.active?state.btcGuard:null;
    const ready=r?.current&&(!gpt||(guard?Boolean(guard.signal):Object.values(state.market).every(m=>m.current&&m.count>=200)));
    const caption=guard?'BTC 专属模式 · 只分析 BTC/USDT 已收盘行情，评估趋势与波动控制策略。':gpt?'参考 BTC、ETH、SOL，判断 BTC 趋势与策略适配性。':'观察 BTC/USDT。';
    page.innerHTML=hero('05　/　OBSERVATIONS','AI 观察',caption+'本页研判只作记录，不操作持仓。',
      (guard?.runId?`<a class="btn" href="#books/${encodeURIComponent(guard.runId)}">BTC 模拟账户 ↗</a>`:'')+
      action('observe',recorded?'本小时已记录':job?.state==='running'?'研判中…':'记录本小时判断','primary',recorded||job?.state==='running'||!state.aiEnabled||!ready?'disabled':''))+pilotDesk.link(state.pilotSummary)+
      `<div class="stack">${gpt&&state.aiEnabled&&!ready?`<p class="note">单次研判需要 ${guard?'BTC 的 721 根':'BTC、ETH、SOL 各 200 根'}最新连续小时线。请点击上方「同步行情」更新数据。逐小时研判开启后会自动同步。</p>`:''}
        ${modelPanel(gpt,job)}<div class="dash"><section class="panel">
        ${heading('观察表现',pill(state.aiEnabled?state.model:'模型未启用',state.aiEnabled?'up':''))}
        ${a.invalid?`<p class="alert bad">${a.invalid} 条观察记录校验未通过，已从统计中隔离。请核对备份。</p>`:''}
        ${a.overdue?`<p class="alert">${a.overdue} 条记录已到期，需同步行情并核对原始输入后才能评分。</p>`:''}
        <div class="stats">${stat('有效观察',a.count,'最近 500 次')}${stat('已评分',a.scored,'未到期 '+(a.count-a.scored-a.overdue))}
        ${stat('方向命中率',pct(a.accuracy),'方向样本 '+a.directional)}${stat('对规则平均净差',pct(a.delta,true),'单次观察',color(a.delta))}</div>
        ${!state.aiEnabled?'<p class="note">本地规则可单独使用。外部模型默认关闭，需在启动环境设置 ASTRA_ENABLE_AI=1 和模型配置，再由你手动确认发送公开行情。请勿在此粘贴密钥。</p>':''}
        <details open><summary>如何计分</summary><p>每小时最多记录一次。以记录后的下一完整小时开盘为起点，24 小时后收盘为终点。仅上行判断模拟持有 BTC，其他判断保留现金。规则与模型均按单边 10 bp 手续费和 5 bp 滑点计算，评分在行情同步时更新。</p>
        <p>方向命中率只统计明确上涨或下跌的样本。持有时段可能重叠，净差无法直接累加为投资回报。已记录用量 ${num(a.tokens,0)} tokens。</p>
        <p>从最早到期记录依次剔除重叠时段，保留 ${a.nonOverlapping} 条。其单次平均净差为 ${pct(a.separateDelta,true)}。策略标签仅供观察，不计入收益。</p></details>
      </section>
      <aside class="panel">${radar()}${r?`<details open><summary>判断依据</summary>${r.reasons.map(x=>`<p>${esc(x)}</p>`).join('')}</details>`:''}</aside></div>
      <section class="panel">${heading('观察记录','<small>最近 20 次 / UTC</small>')}
        ${a.recent.length?table(['记录时间','评分终点','规则','模型','策略标签','>24h 涨跌','>净差','模型理由'],a.recent.map(t=>`<tr><td>${date(t.created)}</td><td>${date(t.target)}</td>
          <td>${esc(regimes[t.baseline])}</td><td>${pill(regimes[t.answer.regime]||t.answer.regime,colors[t.answer.regime])}<small> ${esc(t.answer.model)} · ${pct(t.answer.confidence,false,0)}</small></td>
          <td>${strategy(t.answer.strategy)}</td>${gain(t.result?.change)}${gain(t.result?t.result.aiNet-t.result.ruleNet:null)}
          <td class="wrap">${esc([t.answer.reasons].flat().join(' · '))}</td></tr>`)):
          empty('暂无观察记录','可手动研判或开启定时段观察。仅使用本地策略研究时无需配置模型。')}
      </section></div>`;
  }
  async function refresh(quiet=false) {
    const gen=++generation, [name,id]=route(), nextKey=location.hash;
    if(name!=='pilot') pilotDesk.hide();
    if(name!=='market') quotes.watch('');
    if(name!=='market' || nextKey==='#plain') window.StudioDeck?.hide();
    const previous=state, next=await api('status');
    if(gen!==generation) return;
    state=next; lastRefresh=Date.now(); status();
    if(quiet && pageKey===nextKey) {
      if(name==='pilot') return;
      if(previous?.pilotSummary?.status!==next.pilotSummary?.status) {
        const entry=page.querySelector('.pilot-link');
        if(entry) entry.outerHTML=pilotDesk.link(next.pilotSummary);
      }
      if(name==='lab') recalculate();
      const changed=JSON.stringify(previous?.market)!==JSON.stringify(next.market);
      const current=account && state.runs.find(r=>r.id===account.id);
      const guardChange=JSON.stringify(previous?.btcGuard)!==JSON.stringify(next.btcGuard);
      const redraw=name==='auto' || (name==='market' && (changed || JSON.stringify(previous?.runs)!==JSON.stringify(next.runs) ||
        JSON.stringify(previous?.reports)!==JSON.stringify(next.reports))) || (name==='ai' && (guardChange || changed || previous?.advice.scored!==next.advice.scored
          ||previous?.advice.recent[0]?.id!==next.advice.recent[0]?.id||previous?.aiWindow?.next!==next.aiWindow?.next
          ||previous?.aiWindow?.through!==next.aiWindow?.through||previous?.aiProvider!==next.aiProvider
          ||previous?.aiEnabled!==next.aiEnabled||JSON.stringify(previous?.jobs)!==JSON.stringify(next.jobs)))
        || (name==='books' && (current?.revision!==account?.revision || current?.issue!==account?.issue ||
          (account?.state.books.btcguard && (guardChange||previous?.aiEnabled!==next.aiEnabled||previous?.aiWindow?.through!==next.aiWindow?.through)) ||
          previous?.runs.length!==next.runs.length || (account?.mode==='paper' && (changed||previous?.lastDepth!==next.lastDepth))))
        || (name==='risk' && (changed || current?.revision!==account?.revision || current?.issue!==account?.issue ||
          previous?.notes[0]?.id!==next.notes[0]?.id || previous?.error!==next.error || previous?.lastDepth!==next.lastDepth));
      if(!redraw) return;
    }
    for(const a of $$('#nav a')) {
      const on=a.hash==='#'+(['report','matrix'].includes(name)?'lab':name);
      a.classList.toggle('active',on); if(on) a.setAttribute('aria-current','page'); else a.removeAttribute('aria-current');
    }
    const diff=pageKey!==nextKey;
    pageKey=nextKey;
    plots.clear(); account=null; report=null; measured=null; repriced=null;
    if(diff) { page.innerHTML=empty('正在读取…',''); window.scrollTo(0,0); }
    if(name==='market') await marketView(gen);
    else if(name==='pilot') await pilotDesk.open();
    else if(name==='auto') {
      const result=await api('automation'+(id?'?id='+id:''));
      if(gen===generation) autoDesk.render(state,result);
    }
    else if(name==='lab') lab(id);
    else if(name==='matrix') matrixView();
    else if(name==='ai') observation();
    else if(name==='report'&&id) await reportView(id,gen);
    else if(name==='report') lab();
    else await accountView(id,name==='risk',gen);
  }
  function failed(e) {
    const message=e.name==='TimeoutError'?'服务响应超时，请先刷新记录确认操作是否完成。':e.message||'无法访问本地服务';
    if(!state || !page.querySelector('section.panel')) page.innerHTML=empty('暂时无法加载',message,action('refresh','重新连接'),'panel large');
    toast(message,true);
    $('#feed').innerHTML='<span class="warn">当前请求未成功，请检查服务和数据状态。</span>'+action('refresh','刷新','compact quiet');
  }
  async function control(button,key) {
    const d=account, book=button.dataset.book, label=book?strategySpec(book).label:d.name;
    const asks={
      halt:['停止「'+label+'」并尝试退出？','撤销未成交委托，为已有持仓提交模拟退出单。回放需继续推进，前向模拟需等待后续收盘。停止后不可恢复。',true],
      pause:['暂停「'+label+'」？','撤销未成交买单并暂停新增风险。持仓继续计价，已有卖单和风控仍会执行。'],
      resume:['恢复「'+label+'」？','下一个决策时点允许按原风险起点继续运行。'],
      archive:['归档「'+label+'」？','封存账户并撤销模拟委托。历史记录与期末持仓将保留，归档后无法推进。',true],
      seal:['带仓封存「'+label+'」？','该操作不可撤销。将停止推进并撤销模拟委托，保留未卖出的持仓和最后估值。不会成交或确认清仓。',true],
      review:['确认「'+label+'」本周对账？','仅在已逐项核对可用现金、冻结金额、持仓和在途单后确认。当前流水摘要将写入本周的核验记录。'],
      recover:['补算断线期间的行情？','将使用缺失区间的历史行情补算模拟成交，并保留补算标记。这些成交无法代表当时的实际成交。']
    };
    if(asks[key] && !await confirmAction(...asks[key])) return;
    const result=await api('control',{id:d.id,book,action:key,revision:d.revision,confirm:key==='seal'?'保留未清持仓':'确认',
      ...(button.dataset.count?{count:Number(button.dataset.count)}:{})});
    await refresh();
    toast(result.steps===undefined?'账户操作已记录':'已推进 '+result.steps+' 根');
  }
  const pilotDesk=window.PilotDesk({page,esc,num,pct,color,date,hour,action,pill,heading,hero,stat,
    table,ncell,dl,api,toast,confirmAction,visible:()=>route()[0]==='pilot',busy:()=>busy});
  const autoDesk=window.AutomationDesk({page,esc,num,pct,color,date,hour,action,pill,heading,hero,stat,
    table,ncell,gain,dl,statuses,api,task,toast,confirmAction,refresh,
    load:value=>{draft=value;location.hash='lab';}});
  async function execute(button) {
    const key=button.dataset.action;
    if(key.startsWith('pilot-')) {await pilotDesk.execute(button);return;}
    if(key.startsWith('desk-')) {await autoDesk.execute(button);return;}
    if(key==='refresh') { await refresh(); toast('已刷新'); return; }
    if(key==='symbol'||key==='time') {
      await selectMarket(button.dataset.symbol||symbol,Number(button.dataset.hours)); return;
    }
    if(key==='sync'||key==='syncMore') {
      let days=90;
      if(key==='syncMore') {
        const n=window.prompt('输入要覆盖的天数（1–2000）。将保留现有历史，仅下载缺失部分。','365');
        if(n===null) return;
        days=Number(n);
        if(!Number.isInteger(days)||days<1||days>2000) throw new Error('请输入 1–2000 之间的整数');
      }
      await task('sync',{days},'正在同步公开行情');
      await refresh(); toast('行情与交易精度已更新'); return;
    }
    if(key==='reset') { draft=null; if(location.hash!=='#lab') location.hash='lab'; else lab(); return; }
    if(key==='range') {
      const form=$('#builder'), days=Number(button.dataset.days), c=draft.config;
      const step=c.hours*hour, last=Math.floor(Math.min(...c.symbols.map(s=>state.market[s].end||0))/step)*step;
      form.elements.start.value=last&&days&&Number.isFinite(last)?date(last-days*24*hour).replace(' ','T'):'';
      form.elements.end.value=''; recalculate(); return;
    }
    if(key==='loadPlan') { $('#planFile').click(); return; }
    if(['study','replay','paper','savePlan'].includes(key)) {
      const form=$('#builder');
      for(const input of form.querySelectorAll('input:invalid')) {
        if(input.closest('details')) input.closest('details').open=true;
      }
      if(!form.reportValidity()) return;
      recalculate();
      const {config,name,stress,start,end}=structuredClone(draft);
      if(key==='savePlan') {
        const plan=await api('save-plan',{config,name,start,end,stress});
        saveJson(plan,'plan');
        toast('已生成研究方案文件');
        return;
      }
      if(key==='study') {
        const id=await task('study',{config,name,start,end,stress},stress?'正在执行回测和稳健性验证':'正在回测');
        toast('回测完成，报告已保存'); location.hash='report/'+id; return;
      }
      const paper=key==='paper';
      if(paper&&!await confirmAction('启动独立前向模拟？','服务运行时会从 Bitget 获取公开行情并模拟记账，不会下真实订单。起始资金 '+num(config.capital)+' USDT。断线超过一个周期需人工补算。'+(config.cooldown?'已允许持仓止损卖清后等待 '+config.cooldown+' 根重新评估入场。':''))) return;
      const id=Array.from(crypto.getRandomValues(new Uint8Array(8)), x=>x.toString(16).padStart(2,'0')).join('');
      await api('create',{id,mode:key,config,name,start:paper?null:start,end:paper?null:end,confirm:'模拟'});
      location.hash='books/'+id; toast('已建立'+modes[key]+'账户'); return;
    }
    if(key==='reuse') {
      const d=report||account;
      draft={config:structuredClone(d.config),name:d.name||d.title,stress:Boolean(d.evaluation),
        start:d.mode==='paper'?null:d.start,end:d.mode==='paper'?null:d.end};
      location.hash='lab'; return;
    }
    if(key==='graph'||key==='toggleBM') {
      const doc=report||account, toggle=$('[data-action="toggleBM"]');
      if(key==='graph') for(const b of $$('[data-action="graph"]')) {
        b.classList.toggle('active',b===button); b.setAttribute('aria-pressed',String(b===button));
      }
      const focus=$('[data-action="graph"].active')?.dataset.scope==='active';
      if(key==='toggleBM') toggle.setAttribute('aria-pressed',String(toggle.getAttribute('aria-pressed')!=='true'));
      const hidden=toggle.getAttribute('aria-pressed')==='true';
      toggle.textContent=hidden?'显示基准':'隐藏基准'; $('#bmLegend').hidden=hidden;
      const points=focus?doc.beforeFlat:doc.curve;
      $('#windowNote').textContent=focus?'显示截至 '+date(points.at(-1).ts)+' UTC，统计仍按完整区间':'统计口径为完整区间';
      plots.display(points,true,doc.config.capital,!hidden);
      return;
    }
    if(key==='contrast') { await contrast(); return; }
    if(key==='sweep') { await runMatrix(); return; }
    if(key==='saveMatrix'&&matrixCache) { saveJson(matrixCache.result,'matrix',matrixCache.raw); return; }
    if(key==='selectMatrix'&&matrixCache) {
      matrixCache.selected=Number(button.dataset.index);
      renderMatrixSelection();
      if(innerWidth<=1180) $('#matrixDetail').scrollIntoView({block:'start'});
      return;
    }
    if(key==='matrixPlan'&&matrixCache) {
      const part=matrixCache.periods[Number(button.dataset.index)], trial=part.trials[matrixCache.selected];
      const title=matrixName(trial.name)+' · '+tfName(trial.config.hours)+' · '+date(part.start,10);
      if(!await confirmAction('将这组参数载入策略研究？',title+'。会替换当前表单和日期，保留已有报告与账户。请在研究页检查后手动运行。')) return;
      draft={config:structuredClone(trial.config),name:title,start:part.start,end:part.end,stress:false};
      location.hash='lab'; return;
    }
    if(key==='intrabar') { await runIntrabar(); return; }
    if(key==='saveIntrabar'&&repriced) { saveJson(repriced.value,'intrabar',repriced.raw); return; }
    if(key==='windows') { await runWindows(); return; }
    if(key==='saveWindows'&&measured) { saveJson(measured.value,'windows',measured.raw); return; }
    if(key==='reproduce') {
      const id=report.id;
      const proof=await task('reproduce',{id},'使用原始参数、行情与精度复跑');
      toast('与已保存的研究一致');
      if(report?.id===id && $('#repro')) {
        $('#repro').hidden=false;
        $('#repro').textContent='✓　复现通过。已核对 '+proof.bars+' 个权益点、'+proof.events+' 条事件和 '+proof.fills+' 笔成交。';
      }
      return;
    }
    if(key==='filter') {
      for(const b of $$('[data-action=filter]')) b.classList.toggle('active',b===button);
      $('#log').innerHTML=logs(account||report,button.dataset.kind); return;
    }
    if(key==='compare') {
      const id=account.id;
      const result=await task('compare',{id},'按当时可见的行情和人工操作重建账户');
      if(account?.id!==id) return;
      $('#proof').hidden=false;
      $('#proof').innerHTML=`<div class="up">✓　逐笔复跑一致　/　版本 ${result.revision}</div>
        ${result.bars} 个权益点、${result.events} 条事件、${result.fills} 笔成交与最终账户状态一致。
        重放了 ${result.controls} 次人工操作，包含 ${result.recovered} 根补算。仅核对本地模拟。
        <code class="code">${esc(result.stateHash)}</code>`;
      toast('逐笔复跑一致');
      return;
    }
    if(key==='verify') {
      const id=account.id, result=await api('verify?id='+id);
      if(account?.id!==id) return;
      $('#proof').hidden=false;
      $('#proof').innerHTML=`<div class="up">✓　版本 ${result.revision} 校验通过　/　${result.bars} 根</div>现金、持仓和委托流水已核对。<code class="code">${esc(result.checksum)}</code>`;
      return;
    }
    if(key==='backup') {
      const name=await task('backup',{},'正在备份工作台账本和缓存');
      await refresh(); toast('备份已保存　studio/backups/'+name);return;
    }
    if(key==='aiStart'||key==='aiStop') {
      const hours=key==='aiStop'?0:Number($('#aiHours').value);
      const scope=state.btcGuard?.active?'BTC 已收盘的':'三个交易对的';
      if(hours&&!await confirmAction('开启 GPT 自动研判？',`接下来 ${hours} 个整点收盘后，最多调用 ${hours} 次 GPT-6.3 Astra。只发送${scope}公开行情摘要、指标和策略说明，产生 OpenAI API 费用。模型无交易权限。`))return;
      await api('observe-window',{hours,confirm:'按小时发送公开行情'});
      await refresh();toast(hours?'自动研判已开启':'自动研判已停止，已发出的请求可能仍会完成');return;
    }
    if(key==='observe') {
      const scope=state.aiProvider==='openai'&&!state.btcGuard?.active?'BTC、ETH、SOL':'BTC';
      if(!await confirmAction('发送公开行情给模型？',`将向已配置的模型服务发送 ${scope} 公开行情摘要、指标与策略描述，可能发生模型调用费用。不会发送账户或持仓。`)) return;
      await task('observe',{confirm:'发送公开行情'},'正在记录观察'); await refresh(); toast('已记录，待后续行情评分'); return;
    }
    if(['pause','resume','archive','seal','review','halt','recover','advance'].includes(key)) await control(button,key);
  }
  document.addEventListener('change',ev=>{
    if(ev.target.id==='against') $('#comparison').textContent='';
    if(['windowLength','windowOther'].includes(ev.target.id)) {
      $('#windowResults').textContent=''; measured=null;
    }
  });
  document.addEventListener('click',async ev=>{
    const button=ev.target.closest('button[data-action]');
    if(!button || busy || button.disabled) return;
    busy=true; document.body.dataset.busy='true';
    button.setAttribute('aria-busy','true');
    try { await execute(button); }
    catch(e) { toast(e.message,true); }
    finally {
      busy=false; delete document.body.dataset.busy; button.removeAttribute('aria-busy');
      if(state) $('#sync').disabled=false;
    }
  });
  window.addEventListener('hashchange',()=>refresh().catch(failed));
  document.addEventListener('visibilitychange',()=>{
    if(!document.hidden && !busy && Date.now()-lastRefresh>30000) refresh(true).catch(failed);
  });
  setInterval(()=>{ if(!document.hidden && !busy) refresh(true).catch(failed); },45000);
  refresh().catch(failed);
})();
