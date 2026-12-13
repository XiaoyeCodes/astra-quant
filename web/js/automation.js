/* Local control panel. No credentials and no exchange trading routes. */
'use strict';
window.AutomationDesk = function ({page,esc,num,pct,color,date,hour,action,pill,heading,hero,stat,
    table,ncell,gain,dl,statuses,api,task,toast,confirmAction,refresh,load}) {
  let status, view;
  const bj = (ts,n=16) => Number.isFinite(ts) ? date(ts+8*hour,n) : '—';
  const link = (where,label,kind='') => '<a class="btn '+kind+'" href="#'+where+'">'+label+'</a>';
  const age = stamp => Number.isFinite(stamp) ? Math.max(0,Math.round((status.now-stamp)/1000)) : null;
  const human = stamp => age(stamp)===null ? '暂无记录' : age(stamp)<120 ? age(stamp)+' 秒前' : bj(stamp);
  function account(a){
    const id=encodeURIComponent(a.id), issue=a.issue || (status.runs.find(r=>r.id===a.id)?.missing>1?'断线期间缺少收盘记录，请核对后补算':'');
    const on=a.status==='running' && status.auto && !issue && age(status.lastPoll)!==null && age(status.lastPoll)<=120;
    const delta=a.equity/a.capital-1, next=a.last+a.hours*hour;
    const covered=Math.min(30,Math.max(0,(a.last-a.created)/(24*hour)));
    return `<section class="panel watch-account">
      ${heading(esc(a.name),pill(issue?'需处理':on?'模拟运行中':!status.auto?'手动模式':a.status==='running'?'检查心跳':statuses[a.status]||'待检查',on?'up':'warn'))}
      <div class="watch-summary"><div><span>账户权益 · USDT</span><strong>${num(a.equity)}</strong>
        <small class="${color(delta)}">${pct(delta,true)}　<span class="subtle">起始 ${num(a.capital)}</span></small></div>
      <div>${dl([['可用及预留现金',num(a.cash)],['累计成交',a.trades+' 笔'],['在途委托',a.pending+' 笔']])}</div></div>
      <div class="watch-observation"><div class="row"><span>30 天观察期</span><span class="mono">${num(covered,2)} / 30 天</span></div>
      <progress max="30" value="${covered}"></progress>
      <small>按账本时间计算，含手工补算。达到 30 天不会切换到实盘。</small></div>
      <div class="sub">${a.names.map(esc).join('　·　')}</div>
      <div class="sub">每 ${a.hours} 小时决策　日亏损线 ${num(a.daily,1)}%　回撤线 ${num(a.drawdown,1)}%</div>
      ${issue?'<p class="alert">'+esc(issue)+'</p>':''}
      <div class="watch-next">${a.bars?'已推进 '+a.bars+' 根':'等待首次收盘'}　${on?'下一次检查 '+bj(next)+' 后':'最近收盘 '+bj(a.last)}</div>
      <div class="actions">${link('books/'+id,'持仓与控制 ↗','primary')}${link('risk/'+id,'核验与日志')}
      ${['running','paused'].includes(a.status)?action('desk-control',a.status==='running'?'暂停新增仓位':'恢复新增仓位','quiet','data-id="'+id+'"'):''}</div>
    </section>`;
  }
  function monitor(){
    const g=view.guard, valid=g?.fresh && String(g.port)===location.port;
    const state=valid?({running:'监测中',alert:'有异常',starting:'启动中',restarting:'重启中',failed:'守护失败',stopped:'已停止'}[g.state]||'未知'):(g?'记录已过期':'未启用');
    const healthy=valid&&g.state==='running', hb=age(status.lastPoll);
    const rows=[
      [status.auto && hb!==null && hb<=120,'服务心跳',status.auto?human(status.lastPoll):'手动模式'],
      [healthy,'独立守护',state+(valid?' · 重启 '+num(g.restarts,0)+' 次':'')],
      [view.schedule && status.auto,'每日本地研究',view.schedule?(status.auto?bj(view.next):'等待自动模式'):'未开启'],
      [!status.live,'真实资金','未接入']
    ];
    return `<section class="panel watch-health">
      ${heading('运行监控','<a href="#risk">日志 ↗</a>')}
      ${rows.map(([ok,k,v])=>`<div class="watch-line"><i class="${ok?'ok':'caution'}"></i><span>${k}</span><b>${esc(v)}</b></div>`).join('')}
      ${valid&&g.incident?'<p class="alert">'+esc(g.incident)+'</p>':''}
      ${g?.lastErrorAt?'<p class="sub">上次异常　'+bj(g.lastErrorAt)+'　'+esc(g.lastError)+'</p>':''}
      <p class="sub">${healthy?'服务异常退出会有限重试。休眠、断电或网络中断可使模拟暂停。':'启用守护请先退出普通工作台，再用 start-guard.bat 启动。'}</p>
      <p class="sub">关闭浏览器后服务继续运行。退出守护请用 stop-guard.bat。</p>
      <div class="actions">${action('desk-daily',view.schedule?'关闭每日研究':'开启每日研究','quiet',!status.auto&&!view.schedule?'disabled':'')}${action('refresh','刷新','quiet')}</div>
    </section>`;
  }
  function study(){
    const d=view.report, busy=status.jobs.some(j=>j.kind==='discovery'&&j.state==='running');
    const enabled=status.aiEnabled && status.aiProvider==='openai';
    const today=view.today, latest=view.recent[0]?.id;
    const controls=busy?pill('研究中','blue'):today?(d?.id===latest?pill('已记录','up'):link('auto','查看最新')):action('desk-run','立即研究','primary');
    const choices=view.recent.map(r=>'<a href="#auto/'+encodeURIComponent(r.id)+'" class="btn compact '+(d?.id===r.id?'active':'quiet')+'">'+bj(r.end,10)+'</a>').join('');
    const header=`<div class="row watch-head"><div><p class="kicker">RESEARCH　/　180 DAYS</p><h2>每日策略筛选</h2></div><div class="actions">${controls}
      ${enabled&&!busy&&!today?action('desk-propose','用 GPT 提案研究','quiet'):''}
      ${d?'<a class="btn quiet" href="/api/v2/trial-file?id='+encodeURIComponent(d.id)+'" download>导出记录 ↓</a>':''}</div></div>
      <p class="sub">北京时间 10:00 后研究最近 180 个完整 UTC 日，每天存一份。默认只使用本地规则。</p>
      ${view.problem?'<p class="alert">'+esc(view.problem)+'</p>':''}
      ${view.recent.length>1?'<div class="watch-dates">'+choices+'</div>':''}`;
    if(!d) return '<section class="panel">'+header+'<p class="watch-next">暂无结果。首次研究会检查行情并补齐预热数据。</p></section>';
    const chosen=d.trials.find(t=>t.name===d.selected), train=chosen?.train;
    const rank=[...d.trials].sort((a,b)=>(b.score??-Infinity)-(a.score??-Infinity));
    const stats=[[train,'训练段','前 70%'],[d.test,'留出段','后 30%'],[d.stress,'双倍成本','后 30%']];
    const blocks=stats.map(([s,label,n])=>`<div class="watch-stage">
      <div class="row"><span>${label}</span><small>${n}</small></div>
      <strong class="${color(s?.total)}">${pct(s?.total,true)}</strong>
      <small>${s?'最大回撤 '+pct(s.maxDD)+'　·　'+s.trades+' 笔':'未完成验证'}</small>
    </div>`).join('');
    const log=table(['候选规则','>净收益','>最大回撤','>成交笔数','>日收益 t 值','>评分','状态'],rank.map(t=>
      '<tr><td>'+esc(t.label)+(t.source==='gpt'?'　GPT':'')+'</td>'+gain(t.train?.total)+ncell(pct(t.train?.maxDD))+ncell(num(t.train?.trades,0))+ncell(num(t.train?.tStat))+ncell(pct(t.score,true))+
      '<td>'+(t.status==='failed'?pill('异常','warn'):t.name===d.selected?pill('送复核','blue'):'淘汰')+'</td></tr>'));
    const reasons=d.reasons.length?'<ul class="watch-reasons">'+d.reasons.map(x=>'<li>'+esc(x)+'</li>').join('')+'</ul>':'';
    return `<section class="panel watch-study">${header}
      <div class="watch-window"><div class="row"><span>训练 70%</span><span>留出复核 30%</span></div>
      <div class="watch-rail"></div>
      <div class="watch-times"><span>${bj(d.start,10)}</span><span>${bj(d.split,10)}</span><span>${bj(d.end,10)}</span></div></div>
      <div class="row"><h3>训练排名第一　${esc(d.label||'无有效结果')}</h3>
      ${d.verdict==='review'?pill('待人工复核','blue'):pill('未通过','warn')}</div>
      <div class="watch-stages">${blocks}</div>
      <p class="sub">本轮 ${d.count} 组，累计 ${d.totalTrials} 组。按训练净收益减最大回撤排名，仅复核首位。日收益 t 值筛选线 ${num(d.threshold,2)}。</p>
      ${d.overlap?'<p class="sub warn">与过往窗口有重叠，不能视为全新独立样本。</p>':''}
      ${d.requested?'<p class="sub">GPT 提出 '+d.requested+' 组，去重后新增 '+d.proposed+' 组。</p>':''}
      ${reasons}
      <p class="sub">${d.verified?'逐根复跑与原结果一致。':'逐根复跑未通过或未完成。'}研究结论不会改变运行中的账户。</p>
      ${d.verdict==='review'&&chosen?action('desk-load','载入研究设置','quiet'):''}
      <details class="watch-trials"><summary>全部训练记录　${d.count} 组</summary>${log}</details>
    </section>`;
  }
  function render(s,v){
    const expanded=page.querySelector('.watch-trials')?.open;
    status=s;view=v;
    const ready=Object.values(s.market).every(m=>m.current);
    const guard=s.btcGuard?.active?s.btcGuard:null;
    const accountId=v.paper[0]?.id;
    const receipt=s.demo.filter(d=>d.follow).slice(0,5);
    const fresh=s.auto&&ready&&s.instruments.ts&&s.now-s.instruments.ts>=0&&s.now-s.instruments.ts<24*hour;
    const empty=`<section class="panel watch-account">${heading('前向模拟',pill('尚未创建'))}
      <p>用 Bitget 后续的完整小时线模拟买卖。历史回放的持仓和成交不会带入。</p>
      ${dl([['初始虚拟资金','10,000 USDT'],['市场','BTC / ETH / SOL 现货'],['决策周期','1 小时'],['日亏损线 / 峰值回撤线','2% / 8%']])}
      <p class="sub">使用三策略固定对照组检验运行情况，未通过收益验证。无需交易所密钥。</p>
      <div class="actions">${fresh?action('desk-paper','创建前向模拟','primary'):!s.auto?pill('需自动模式','warn'):action('sync','同步公开行情','primary')}${link('lab','自定义策略')}</div></section>`;
    page.innerHTML=hero('AUTOMATION　/　2.1','自动化工作台','本地模拟 · Bitget 现货 · 时间为北京时间',
      (guard?.runId?link('books/'+encodeURIComponent(guard.runId),'BTC 模拟账户 ↗','primary'):link('books','模拟账户'))+link('lab','自定义策略 ↗'))+
      `<div class="watch-layout"><div class="watch-col">
      ${v.paper.map(account).join('')||empty}${study()}</div>
      <div class="watch-col">${monitor()}
      <section class="panel">${heading('GPT 研究助手',pill(s.aiEnabled&&s.aiProvider==='openai'?'可用':'未配置'))}
      <p class="sub">可在当天记录生成前选择「用 GPT 提案研究」，或授权限期自动提案。每次仅发送训练期公开行情摘要，最多补充 3 组参数。</p>
      ${v.proposals?'<p class="sub warn">剩余 '+num(v.proposals.remaining,0)+' 次，至 '+bj(v.proposals.until)+'，服务重启后授权失效。</p>':''}
      ${s.aiEnabled&&s.aiProvider==='openai'&&v.schedule&&s.auto?'<div class="actions">'+action('desk-window',v.proposals?'关闭定时 GPT 提案':'授权 7 日 GPT 提案','quiet')+'</div>':''}
      <p class="sub">${guard?'BTC 专属研判'+(s.aiWindow?'运行至 '+bj(s.aiWindow.through):'未开启')+'。':'逐小时行情研判独立运行，'}模型没有下单或修改风控的权限。</p>
      <div class="actions">${link('ai','查看 AI 观察 ↗')}</div></section>
      <section class="panel">${heading('Bitget 模拟演练',pill('独立命令行'))}
      <p class="sub">需要单独授权。页面不接收密钥，以下预演命令只读本地记录。</p>
      ${accountId?'<code class="code">python tools/studio_demo.py plan-follow '+esc(accountId)+'</code>':''}
      <small>便携包请用 runtime\\python.exe 代替 python。操作限制见 docs/DEMO.md。</small>
      ${receipt.map(x=>'<div class="watch-next">'+esc(x.symbol)+'　'+esc(x.phase)+'　'+bj(x.ts)+'</div>').join('')}
      </section></div></div>`;
    if(expanded&&page.querySelector('.watch-trials')) page.querySelector('.watch-trials').open=true;
  }
  async function execute(btn){
    const kind=btn.dataset.action;
    if(kind==='desk-paper'){
      if(!await confirmAction('启动独立前向模拟？','使用 10,000 虚拟 USDT，通道突破 30%、相对动量 25%、波动率再平衡 25%。单日亏损线 2%，单次新增仓位上限 8%。仅用于观察，无法下真实订单。'))return;
      const id='watch'+crypto.randomUUID().replaceAll('-','').slice(0,14);
      await api('create',{id,mode:'paper',config:{...status.defaults,daily:2,perOrder:8},name:'三策略 · 前向观察',confirm:'模拟'});
    }else if(kind==='desk-control'){
      const a=view.paper.find(x=>x.id===btn.dataset.id), pause=a.status==='running';
      if(!await confirmAction(pause?'暂停新增仓位？':'恢复新增仓位？',pause?'未成交买单会撤销，已有卖单与保护性退出继续执行。':'保留原有风险起点。下一次决策将允许新增模拟仓位。'))return;
      await api('control',{id:a.id,action:pause?'pause':'resume',revision:a.revision});
    }else if(kind==='desk-daily'){
      if(!await confirmAction(view.schedule?'关闭每日研究？':'开启每日研究？','已启动的任务会完成。开启时默认不调用付费模型，关闭将同时结束后续定时 GPT 提案。模拟账户独立运行。'))return;
      await api('daily',{enabled:!view.schedule,confirm:'本地研究'});
    }else if(kind==='desk-window'){
      const start=!view.proposals;
      if(!await confirmAction(start?'授权未来 7 天的 GPT 研究提案？':'关闭定时 GPT 提案？',start?'每天最多调用一次，累计最多 7 次，会产生 OpenAI API 费用。仅发送训练期三个交易对的公开摘要。失败不自动重试模型，重启后授权失效。':'已发出的请求可能仍会完成，本地筛选将继续。'))return;
      await api('proposal-window',{days:start?7:0,confirm:'限期发送训练摘要'});
    }else if(kind==='desk-run'||kind==='desk-propose'){
      const ai=kind==='desk-propose';
      if(ai&&!await confirmAction('单次调用 GPT 提案？','发送三个现货标的的公开训练摘要，可能产生 OpenAI API 费用。仅接受限定策略与窗口，不发送持仓。'))return;
      await task('discovery',{ai,confirm:ai?'单次训练摘要':'本地研究'},'同步行情并筛选候选');
      if(location.hash!=='#auto') {location.hash='auto';return;}
    }else if(kind==='desk-load'){
      const d=view.report, candidate=d.trials.find(t=>t.name===d.selected);
      if(!candidate||d.verdict!=='review')return;
      if(await confirmAction('载入复核参数？','只替换研究表单，不创建账户。请重新检查完整回测和风险设置。'))
        load({config:structuredClone(candidate.config),name:candidate.label,start:d.start,end:d.end,stress:true});
      return;
    }
    await refresh();
    toast('已更新自动化工作台');
  }
  return {render,execute};
};
