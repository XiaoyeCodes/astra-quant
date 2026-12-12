'use strict';
const assert = require('node:assert/strict');
const test = require('node:test');
const model = require('../web/js/cockpit-model.js');
const H = 3600000, sym = 'BTCUSDT', eth = 'ETHUSDT';
const state = {
  market:{[sym]:{current:true,close:120},[eth]:{current:false,close:null}},
  version:'test',catalog:{trend:{label:'突破'},rotation:{label:'动量'}},
  runs:[],reports:[{id:'r',title:'回测'}]
};
const candles=[[H,105,123,99,120,100]];
function account(){
  const book={cash:350,fees:2,realized:9,fills:2,status:'running',positions:{[sym]:{basis:101,qty:1}}};
  return {id:'p',mode:'paper',config:{hours:1,symbols:[sym,eth],books:[
    {id:'trend',symbol:sym,weight:45,window:48},{id:'rotation',symbol:sym,weight:30,window:24}
  ]},state:{status:'running',last:2*H,reserve:250,prices:{[sym]:120,[eth]:60},
    books:{trend:book,rotation:{...book,cash:300,positions:{},fills:0,fees:0,realized:0}},
    pending:[{oid:'o3',book:'trend',price:999,reference:119,side:'buy',symbol:sym,qty:.1}]},
    metrics:{final:1020,trades:2,sells:1},
    events:[{kind:'signal'},{kind:'fill',ts:H,oid:'o1',qty:1,symbol:sym,book:'trend',cost:99,fee:1,side:'buy'},
      {kind:'fill',ts:H,oid:'o2',qty:1,symbol:sym,book:'trend',cost:110,fee:1,pnl:9,side:'sell',partial:true}]};
}
test('prioritizes open paper then replay, excludes damaged records, allows market only',()=>{
  const runs=[
    {id:'paused',mode:'replay',status:'paused'},{id:'broken',mode:'paper',issue:'failure'},
    {id:'old',mode:'paper',archived:true},{id:'active',mode:'paper',revision:3,status:'running'}];
  const choices=model.choices({...state,runs});
  assert.deepEqual(choices.map(c=>c.key),['account/active','account/paused','report/r','account/old','market']);
  assert.equal(choices[0].revision,3);
  assert.deepEqual(model.choices({...state,reports:[]}).map(c=>c.key),['market']);
});
test('no synthetic funds, quotes, orders or performance before choosing a ledger',()=>{
  const empty=model.build(state,'market',null,sym,[],H,null);
  assert.equal(empty.ticker,null);
  assert.equal(empty.cash,null);
  assert.equal(empty.equity,undefined);
  assert.equal(empty.timed,false);
  assert.deepEqual(empty.overlay.orders,[]);
  assert.equal(model.topology(empty).nodes.size,7);
  const q=model.build(state,'market',null,sym,candles,60000,{bids:[[119,1]],asks:[[121,2]]});
  assert.deepEqual(q.ticker,{last:120,bid:119,ask:121});
});
test('book reserves, fill PnL and active reference quotes respect V2 spot accounting',()=>{
  const doc=account(),before=structuredClone(doc);
  const s=model.build(state,'account/p',doc,sym,candles,H,null);
  assert.equal(s.timed,true);
  assert.equal(s.cash,900);
  assert.equal(s.exposure,120);
  assert.equal(s.openPnl,19);
  assert.equal(s.realized,9);
  assert.equal(s.cash+s.exposure,s.equity);
  assert.equal(s.trades.length,2);
  assert.equal(s.closed[0].pnlPct,9);
  assert.equal(s.overlay.orders[0].price,119);
  assert.equal(s.overlay.positions[0].entry,101);
  assert.equal(s.overlay.trades[1].partial,true);
  const network=model.topology(s);
  assert.ok(network.edges.some(e=>e.a==='st:rotation'&&e.b==='s:'+eth));
  assert.equal(network.edges.filter(e=>e.a==='st:trend').length,1);
  assert.ok(network.edges.every(e=>network.nodes.has(e.a)&&network.nodes.has(e.b)));
  assert.deepEqual(doc,before);
});
test('an account or report never overlays the wrong price, symbol, time, or period',()=>{
  const {state:terminal,config,metrics,events}=account();
  const doc={id:'r',terminal,config,metrics:{...metrics,trades:400},events};
  for(const [name,rows,step] of [[sym,[[0,105,123,99,120,100]],H],[eth,candles,H],
    [sym,[[H,105,123,99,119,100]],H],[sym,[[2*H-60000,105,123,99,120,100]],60000],
    [sym,[],H]]){
    const s=model.build(state,'report/r',doc,name,rows,step,null);
    assert.equal(s.mode,'report');
    assert.equal(s.short,true);
    assert.equal(s.timed,false);
    assert.equal(s.positions.length,1);
    for(const key of ['positions','trades','orders']) assert.deepEqual(s.overlay[key],[]);
  }
  const report=model.build(state,'report/r',doc,sym,candles,H,null);
  assert.ok(report.timed);
  assert.equal(report.status,'回测期末');
});
