/* Only transform data already supplied by Studio. Never start a legacy feed or create an account. */
(() => {
  'use strict';
  const labels={paper:'前向模拟',replay:'历史回放',report:'历史回测',market:'只看行情'};
  const states={running:'运行中',paused:'已暂停',stopped:'已停止',exiting:'退出中',cooldown:'冷却中',archived:'已归档'};
  const sum=(xs,key)=>xs.reduce((n,x)=>n+x[key],0);
  function choices(status) {
    const runs=status.runs.filter(x=>!x.issue).map(x=>({key:'account/'+x.id,label:(x.archived?'已归档 · ':'')+labels[x.mode]+' · '+x.name,revision:x.revision,active:!x.archived&&x.status!=='stopped',paper:x.mode==='paper'}));
    const studies=status.reports.map(x=>({key:'report/'+x.id,label:'回测 · '+x.title}));
    const preferred='account/'+status.btcGuard?.runId;
    const paper=runs.filter(x=>x.active&&x.paper).sort((a,b)=>Number(b.key===preferred)-Number(a.key===preferred));
    return [...paper,...runs.filter(x=>x.active&&!x.paper),...studies,...runs.filter(x=>!x.active),{key:'market',label:'只看行情'}];
  }
  function build(status, source, doc, symbol, candles, step, book) {
    const terminal=doc?.terminal||doc?.state;
    const config=doc?.config;
    const mode=doc?.mode||(doc?'report':'market');
    const metrics=doc?.metrics;
    const positions=[],orders=[],trades=[],closed=[];
    const legs=(config?.books||[]).map(spec=>{
      const b=terminal.books[spec.id];
      for(const [sym,p] of Object.entries(b.positions)) {
        const mark=terminal.prices[sym];
        positions.push({symbol:sym,side:'long',leg:spec.id,entry:p.basis/p.qty,size:p.qty,mark,
          basis:p.basis,value:mark*p.qty,upnl:mark*p.qty-p.basis});
      }
      const rule=spec.id==='btcguard'?status.btcGuard?.spec:status.catalog[spec.id];
      return {...spec,label:rule?.label||spec.id,status:states[b.status]||'—',cash:b.cash,
        fees:b.fees,realized:b.realized,fills:b.fills,reason:b.reason,
        symbols:['rotation','balance'].includes(spec.id)?config.symbols:[spec.symbol]};
    });
    for(const o of terminal?.pending||[]) orders.push({...o,id:o.oid,price:o.reference,amount:o.qty,leg:o.book});
    for(const e of doc?.events||[]) if(e.kind==='fill'){
      const trade={...e,id:e.oid,time:e.ts,amount:e.qty,leg:e.book};
      trades.push(trade);
      if(e.side==='sell'&&Number.isFinite(e.pnl)){
        const basis=e.cost-e.fee-e.pnl;
        if(basis>0) closed.push({...trade,exit:e.price,pnlPct:100*e.pnl/basis});
      }
    }
    const mark=candles.at(-1), end=mark?mark[0]+step:null;
    const timed=!!mark&&terminal?.last===end&&config.symbols.includes(symbol)&&
      terminal.prices[symbol]===mark[4]&&config.hours*3600000===step;
    const start=candles[0]?.[0]??0;
    const line=metrics?.final;
    const st=mode==='report'?'回测期末':doc?.archived?'已归档':terminal?states[terminal.status]:'未选择';
    return {studio:true,source,doc,mode,label:labels[mode],status:st,legs,config,terminal,metrics,
      short:trades.length<(metrics?.trades||0)||closed.length<(metrics?.sells||0),
      statusData:status,ts:terminal?.last,step,end,timed,focus:{symbol},candles,
      ticker:mark?{last:mark[4],bid:book?.bids?.[0]?.[0],ask:book?.asks?.[0]?.[0]}:null,
      ticks:candles.map(r=>[r[0]+step,r[4]]),book,
      symbols:config?.symbols||Object.keys(status.market),trades,closed,positions,orders,
      realized:sum(legs,'realized'),openPnl:sum(positions,'upnl'),exposure:sum(positions,'value'),
      cash:terminal?sum(legs,'cash')+terminal.reserve:null,equity:line,
      overlay:{studio:true,source,step,focus:{symbol},candles,ticker:mark?{last:mark[4]}:null,
        orders:timed?orders:[],positions:timed?positions:[],
        trades:timed?trades.filter(x=>x.time>=start&&x.time<end):[]}};
  }
  function topology(s) {
    const f=x=>Number.isFinite(x)?x.toLocaleString('en-US',{maximumFractionDigits:2}):'—';
    const nodes=new Map(),edges=[];
    const add=(id,type,x,z,title,lines,rows,sym)=>{
      nodes.set(id,{id,type,x,z,title,lines:lines.map(x=>[x]),data:{kind:type,rows,symbol:sym}});
    };
    const link=(a,b,rel,w=0.35)=>edges.push({a,b,rel,w});
    const current=s.statusData.market[s.focus.symbol]?.current;
    add('ex','exchange',-5,0,'Bitget',['公开现货'],[
      ['市场','Bitget Spot'],['本机小时缓存',current?'已更新':'待同步'],['可选交易对',Object.keys(s.statusData.market).join(' · ')],['账户访问','无私有连接']]);
    add('eng','engine',-2.5,0,'ASTRA',[s.label],[
      ['引擎',s.doc?.version||s.statusData.version],['来源',s.label],['状态',s.status],
      ['资金',s.doc?f(s.equity)+' USDT':'—'],['实际下单','关闭']]);
    link('ex','eng','公开行情',.8);
    const legs=s.legs.length?s.legs:[{id:'observe',label:'市场观察',symbols:s.symbols}];
    const levels=(i,n)=>(i-(n-1)/2)*Math.min(2.24,5.8/Math.max(n-1,1));
    legs.forEach((leg,i)=>{
      const key='st:'+leg.id;
      const lines=leg.weight?[leg.weight+'% · '+leg.status]:['未分配资金'];
      const rows=leg.weight?[['初始占比',leg.weight+'%'],['观察长度',leg.window+' 根'],['交易对',leg.symbols.join(' · ')],
        ['分账现金',f(leg.cash)],['模拟成交',leg.fills+' 笔'],['累计费用',f(leg.fees)],['已实现',f(leg.realized)],
        ['状态',leg.status],['最近决策',leg.reason]]:[['来源','仅展示公开行情'],['模拟操作','未启用']];
      add(key,'strategy',0,levels(i,legs.length),leg.label,lines,rows);
      link('eng',key,'分配',leg.weight?leg.weight/100:.35);
      for(const symbol of leg.symbols) link(key,'s:'+symbol,'观察标的',leg.weight?Math.max(.15,leg.weight/100):.25);
    });
    s.symbols.forEach((symbol,i)=>{
      const z=levels(i,s.symbols.length),q=s.statusData.market[symbol];
      const pos=s.positions.filter(x=>x.symbol===symbol),o=s.orders.filter(x=>x.symbol===symbol);
      const fills=s.trades.filter(x=>x.symbol===symbol),sold=s.closed.filter(x=>x.symbol===symbol);
      const amount=sum(pos,'value'),pnl=sum(sold,'pnl');
      const side=k=>o.filter(x=>x.side===k).length;
      add('s:'+symbol,'symbol',2.5,z,symbol.replace('USDT',' / USDT'),['1H '+f(q.close)],
        [['交易对',symbol],['小时收盘',f(q.close)],['24H 涨跌',Number.isFinite(q.change)?f(q.change*100)+'%':'—'],
         ['账本估值价',f(s.terminal?.prices[symbol])],['委托 · 买 / 卖',side('buy')+' / '+side('sell')]],symbol);
      const id='r:'+symbol, title=pos.length?'持仓中':o.length?'待撮合':s.doc?'无持仓':'行情观察';
      add(id,'result',5,z,title,[s.doc?(s.short?'样本 ':'')+fills.length+' 笔成交':'公开现货'],
        [['交易对',symbol],['持仓数量',Number(sum(pos,'size').toFixed(8))],['持仓价值',f(amount)],['待撮合',o.length+' 笔'],
         [s.short?'样本内卖出':'模拟卖出',sold.length+' 笔'],[s.short?'样本内已实现':'已实现',f(pnl)],['未实现',f(sum(pos,'upnl'))]],symbol);
      Object.assign(nodes.get(id).data,{nb:side('buy'),ns:side('sell'),pos:pos[0]});
      link('s:'+symbol,id,'模拟结果',Math.max(.15,Math.min(1,amount/(s.equity||1))));
    });
    return {nodes,edges};
  }
  const api={build,choices,topology};
  if(typeof module!=='undefined') module.exports=api;
  else window.CockpitModel=api;
})();
