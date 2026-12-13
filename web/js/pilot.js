/* Dedicated BTC paper account. Read-only polling never invokes a model or resumes a session. */
'use strict';
window.PilotDesk = function ({page,esc,num,pct,color,date,hour,action,pill,heading,hero,stat,
    table,ncell,dl,api,toast,confirmAction,visible,busy}) {
  const statusNames={running:'运行中',paused:'已暂停',ended:'本轮已结束',halted:'风控停机'};
  const styles={trend:'趋势跟随',reversion:'均值回归',breakout:'突破',defensive:'防御',wait:'等待'};
  const moves={buy:'买入',sell:'卖出',hold:'维持'};
  const kinds={decision:'AI 判断',fill:'模拟成交',risk:'风控',skipped:'跳过',error:'异常',start:'启动',pause:'暂停',expired:'到期',close:'手动平仓'};
  const plans={
    trial:{label:'短测 3 轮',description:'每分钟一次，最多 3 次，5 分钟内结束'},
    session:{label:'运行 6 小时',description:'前 3 轮每分钟一次，之后每 15 分钟一次，满 24 次或 6 小时即结束'}
  };
  const bj=(t,full=false)=>Number.isFinite(t)&&t>0?date(t+8*hour,19).slice(full?0:5):'—';
  const signed=v=>(v>0?'+':'')+num(v,4);
  const percent=v=>Number.isFinite(v)?num(v,2)+'%':'—';
  const sideColor=k=>k==='buy'?'up':k==='sell'?'down':'blue';
  const isDecision=e=>e.kind==='decision'||Boolean(e.action&&e.model);
  const statusTag=s=>pill(statusNames[s]||(s?'状态未知':'未启动'),s==='running'?'up':s==='halted'?'down':s==='paused'?'warn':'');
  let view=null, timer, sequence=0, filter='all';
  function link(summary) {
    return `<a class="pilot-link" href="#pilot"><strong>AI 交易</strong>${statusTag(summary?.status)}
      <span>由 AI 决定 BTC 买卖，单独模拟记账</span><b>查看账户 ↗</b></a>`;
  }

  function decision(a,events) {
    const e=events.find(isDecision);
    const label=e?.action==='hold'&&!a?.qty&&!e.targetPct?'观望':moves[e?.action]||'等待判断';
    return `<section class="panel pilot-decision">
      ${heading('最近一次 AI 判断',a?.busy?pill('分析中','blue'):`<small class="mono">${e?bj(e.ts):'BTC / USDT'}</small>`)}
      ${e?`<div class="pilot-verdict"><strong class="${sideColor(e.action)}">${label}</strong>
        ${pill(styles[e.style]||'未标注风格')}${Number.isFinite(e.confidence)?`<span class="subtle">模型自评 ${pct(e.confidence,false,0)}</span>`:''}</div>
        <div class="pilot-target">目标仓位 <b>${percent(e.targetPct)}</b>　<span>实际仓位 ${percent(a?.exposurePct)}</span></div>
        <p class="pilot-reason">${esc(e.reason||'本次未记录理由。')}</p>
        ${e.kind==='skipped'?`<p class="sub warn">本轮未成交　${esc(e.note||'请检查事件记录。')}</p>`:''}
        ${e.invalidation?`<p class="pilot-invalid"><b>重新评估条件</b>　${esc(e.invalidation)}</p>`:''}
        <p class="sub">自评不代表胜率。目标仓位须通过本地风控，成交以流水为准。</p>`:
        `<p class="pilot-verdict"><strong>${a?.busy?'正在分析':a?.status==='running'?'等待首次判断':'暂无判断'}</strong></p>
         <p class="pilot-reason">${a?'':'从 10,000 虚拟 USDT 开始。'}AI 根据 BTC 行情和模拟持仓选择交易风格、方向与目标仓位。条件不充分时可全程观望。</p>
         <p class="sub">这里会记录每次判断的理由与失效条件。只有通过本地校验的决定才会模拟成交。</p>`}
    </section>`;
  }
  function controls(data) {
    const a=data.account, running=a?.status==='running';
    const canRun=!a||['paused','ended'].includes(a.status);
    const canClose=['paused','ended','halted'].includes(a?.status)&&a.qty>0;
    const next=running?(a.busy?'正在分析':bj(a.next)):'—';
    const planButtons=Object.entries(plans).map(([plan,p],i)=>action(a?'pilot-resume':'pilot-start',
      (a?'续跑 · ':'')+p.label,i?'':'primary',`data-plan="${plan}" ${!data.available||a?.busy?'disabled':''}`)).join('');
    return `<section class="panel pilot-controls">
      ${heading('运行控制',statusTag(a?.status))}
      <div class="pilot-model"><span>模型</span><b class="mono">${esc(data.model||'未配置')}</b></div>
      ${a?`<div class="pilot-calls"><div class="row"><span>本轮尝试次数</span><b class="mono">${num(a.attempts,0)} / ${num(a.maxCalls,0)}</b></div>
        <progress aria-label="本轮调用次数" value="${num(a.attempts,0)}" max="${num(a.maxCalls,0)}"></progress></div>
        ${dl([['开始',bj(a.started)],['截止',bj(a.until)],['下次分析',next],
          ['本轮间隔',a.interval>0?(a.interval%60===0?num(a.interval/60,0)+' 分钟':num(a.interval,0)+' 秒'):'—']])}`:''}
      ${a?.error?`<p class="alert bad">${esc(a.error)}</p>`:''}
      ${a?.reason&&a.reason!==a.error&&a.reason!==data.events.find(isDecision)?.reason?`<p class="sub">${esc(a.reason)}</p>`:''}
      ${Number.isFinite(a?.totalTokens)?`<p class="sub">累计记录 ${num(a.totalTokens,0)} tokens，实际费用以 API 账单为准。</p>`:''}
      ${!data.available?`<p class="alert">模型服务暂不可用。请检查本机 AI 配置。</p>`:''}
      ${canRun?`<p class="sub">短测${plans.trial.description}。长时运行${plans.session.description}。</p>`:''}
      ${a?.status==='halted'?`<p class="alert">账户已锁定，不能续跑。${a.liquidating?'风控仍在尝试卖出残余模拟持仓。':''}</p>`:''}
      <div class="actions">
        ${running?action('pilot-pause','暂停 AI 交易','primary'):canRun?planButtons:''}
        ${canClose?action('pilot-close','模拟平仓','danger',a.busy?'disabled':''):''}
      </div>
      <p class="sub">${running?'暂停将取消后续 AI 操作。暂停或到期后保留持仓，可手动模拟平仓。':canRun?'调用模型按 API 用量计费。'+(a?'续跑保留现金、持仓与历史风控记录。':'启动前会再次确认。'):''}</p>
    </section>`;
  }
  function balances(a) {
    const exposure=Number.isFinite(a.exposurePct)?Math.max(0,Math.min(a.exposurePct/5*100,100)):0;
    return `<section class="panel pilot-equity">
      <div class="stats">
        ${stat('账户权益 · USDT',num(a.equity),'现金 '+num(a.cash))}
        ${stat('净盈亏 · USDT',signed(a.pnl),'已实现 '+signed(a.realized),color(a.pnl))}
        ${stat('BTC 持仓',num(a.qty,8),'含费均价 '+(a.qty>0?num(a.avgPrice):'—'))}
        ${stat('最近报价 · USDT',a.last>0?num(a.last):'—',bj(a.quoteTs))}
      </div>
      <div class="pilot-allocation">
        <span>BTC 仓位 <b class="mono">${percent(a.exposurePct)}</b></span>
        <div class="pilot-meter" aria-hidden="true"><i style="width:${exposure}%"></i></div><span>上限 5%</span>
        <span>模拟成交 ${num(a.fills,0)} 笔　累计手续费 ${num(a.fees,4)} USDT</span>
      </div>
    </section>`;
  }

  const filled=e=>['buy','sell'].includes(e.fillSide);
  const filters={all:['全部',()=>true],trade:['成交',filled],ai:['判断',isDecision],
    other:['风控与异常',e=>['risk','skipped','error'].includes(e.kind)]};
  function ledger(events) {
    const list=events.filter(filters[filter][1]);
    const buttons=Object.entries(filters).map(([id,[name]])=>action('pilot-filter',name,filter===id?'active':'',
      `data-filter="${id}" aria-pressed="${filter===id}"`)).join('');
    const rows=list.map(e=>{
      const trade=filled(e);
      const detail=[e.reason,e.note&&e.note!==e.reason&&e.note,e.invalidation&&('重新评估条件　'+e.invalidation)].filter(Boolean).map(esc).join('<br>');
      const meta=[e.model,Number.isFinite(e.tokens)&&num(e.tokens,0)+' tokens',
        e.bid>0&&e.ask>0&&'买一 / 卖一　'+num(e.bid)+' / '+num(e.ask),e.quoteTs&&'报价 '+bj(e.quoteTs)].filter(Boolean);
      return `<tr><td class="mono">${bj(e.ts)}<small>${esc(kinds[e.kind]||e.kind)}</small></td>
        <td>${trade?pill('成交 · '+moves[e.fillSide],sideColor(e.fillSide)):e.action?pill(moves[e.action]||'—',sideColor(e.action)):'—'}
          <small>${esc(styles[e.style]||'')}</small></td>
        ${ncell(percent(e.targetPct))}${ncell(trade?num(e.qty,8):'—')}${ncell(trade?num(e.price):'—')}${ncell(trade?num(e.fee,4):'—')}
        ${ncell(signed(e.pnl),color(e.pnl))}
        <td class="wrap">${detail||'—'}${meta.length?`<small>${meta.map(esc).join('　·　')}</small>`:''}</td></tr>`;
    });
    return `<section class="panel pilot-events">
      ${heading('决策与成交流水',`<div class="segments" aria-label="流水筛选">${buttons}</div>`)}
      ${rows.length?table(['北京时间 / 事件','方向 / 风格','>目标仓位','>成交量 BTC','>成交价','>手续费','>净盈亏','原因与依据'],rows,'log'):'<p class="subtle">暂无对应记录。</p>'}
      <p class="sub">最近 80 条记录按时间倒序显示。金额单位为 USDT，持仓按买一价估值。仅标有成交的记录会改变持仓。</p>
    </section>`;
  }

  function draw(data) {
    const a=data.account, scroll=page.querySelector('.pilot-events .tablewrap');
    const focused=page.contains(document.activeElement)?document.activeElement.dataset:null;
    const download=a?'<a class="btn quiet" href="/api/v2/pilot-export" download>下载全部记录 ↓</a>':'';
    page.innerHTML=hero('BTC / USDT　·　PAPER','AI 自主交易','独立本地模拟账户 · 仅 BTC 现货 · 北京时间',
      download+action('pilot-refresh','刷新'))+
      `<div class="pilot-stack stack">
        <div id="pilotAlert" class="alert bad" role="alert" hidden></div>
        ${a?balances(a):''}
        <div class="pilot-main">${decision(a,data.events)}${controls(data)}</div>
        <div class="pilot-meta"><span>只做多，不借币。仓位上限 5%　·　单边手续费 10 bp　·　滑点 5 bp</span>
          <span>页面每 8 秒检查一次　${a?'账本更新 '+bj(a.updated,true):'刷新不调用模型'}</span></div>
        ${ledger(data.events)}
      </div>`;
    const next=page.querySelector('.pilot-events .tablewrap');
    if(scroll&&next) next.scrollTo(scroll.scrollLeft,scroll.scrollTop);
    if(focused?.action) Array.from(page.querySelectorAll('button')).find(b=>b.dataset.action===focused.action&&
      b.dataset.filter===focused.filter&&b.dataset.plan===focused.plan)?.focus({preventScroll:true});
  }
  function hide() {
    clearTimeout(timer);sequence++;view=null;filter='all';
  }
  function schedule() {
    clearTimeout(timer);
    if(visible()) timer=setTimeout(()=>document.hidden||busy()?schedule():open(false),8000);
  }
  async function open(force=true) {
    const ticket=++sequence;
    clearTimeout(timer);
    try {
      const data=await api('pilot');
      if(!visible()||ticket!==sequence) return;
      if(data.mode!=='paper'||data.live!==false||!Array.isArray(data.events)) throw new Error('无法确认本地模拟账户状态。');
      if(!force&&busy()) return;
      if(force||!view||JSON.stringify(view)!==JSON.stringify(data)) draw(data);
      view=data;
    } catch(err) {
      if(!visible()||ticket!==sequence) return;
      view=null;
      const warning=page.querySelector('#pilotAlert');
      if(warning) {
        warning.textContent='刷新失败，以下为上次记录。'+err.message;
        warning.hidden=false;
        page.querySelectorAll('.pilot-controls button').forEach(b=>b.disabled=true);
      } else {
        page.innerHTML=`<section class="empty panel"><h2>无法读取 AI 模拟账户</h2><p>${esc(err.message)}</p>${action('pilot-refresh','重新连接')}</section>`;
      }
    } finally {
      if(ticket===sequence) schedule();
    }
  }
  async function execute(button) {
    if(!visible()) return;
    const command=button.dataset.action.slice(6);
    if(command==='refresh') return open();
    if(!view) throw new Error('请刷新 AI 模拟账户。');
    if(command==='filter') {
      if(Object.hasOwn(filters,button.dataset.filter)) {
        filter=button.dataset.filter;
        draw(view);
      }
      return;
    }
    const a=view.account, revision=a?.revision??0, body={action:command,confirm:'本地BTC模拟',revision};
    if(command==='pause'&&a?.status==='running') {
      // Pause immediately, including while a model call is in flight.
    } else if(command==='close'&&a?.qty>0&&!a.busy&&['paused','ended','halted'].includes(a.status)) {
      if(!await confirmAction('尝试卖出全部模拟 BTC？',`将按最新有效报价模拟卖出 ${num(a.qty,8)} BTC，计入单边手续费 10 bp 和滑点 5 bp。买一深度不足时可能留有持仓，请核对流水。`,true)) return;
    } else if(view.available&&!a?.busy&&((command==='start'&&!a)||(command==='resume'&&['ended','paused'].includes(a?.status)))) {
      const plan=button.dataset.plan;
      if(!Object.hasOwn(plans,plan)) return;
      body.plan=plan;
      const verb=a?'续跑':'启动';
      if(!await confirmAction(verb+' AI 自主模拟交易？',`向 ${view.model} 发送 BTC 行情、模拟资金与仓位摘要，由模型决定买入、卖出或维持。按 API 用量计费，${plans[plan].description}。仅 BTC 现货模拟，仓位上限 5%。${a?'沿用原持仓和历史风控记录。':''}到期停止调用，持仓保留。`)) return;
    } else return;
    if(!visible()||!view||view.account!==a) return;
    clearTimeout(timer);
    sequence++;
    try {
      await api('pilot',body);
      toast('操作已提交，请核对最新账户状态。');
    } finally {
      if(visible()) await open();
    }
  }
  return {open,hide,link,execute};
};
