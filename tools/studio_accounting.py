"""Reconcile individual spot fills separately in Decimal, with fixed random stress settings."""
from __future__ import annotations

import argparse
from collections import Counter,defaultdict
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from random import Random
import sys
from time import perf_counter

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"bridge"))
from app.studio.instance import Lease
from app.studio.strategies import CATALOG,new_config,warmup
from app.studio.research import simulate
from app.studio.market import Market,align,HOUR,SYMBOLS,encode,digest
from app.studio.ledger import reconcile
from app.studio.intrabar import examine


def evaluate(i,gen,datasets,tape,rules,total,cases):
    pick=gen.choice
    h=[1,4,24][i%3]
    syms=gen.sample(list(SYMBOLS),pick([1,2,3,3,3]))
    books=gen.sample(list(CATALOG),pick([1,2,3,4,5,5]))
    params=[dict(id=k,weight=pick([90,100,80,50])//len(books),window=pick([12,13,36,48,96,155,320]),symbol=pick(syms)) for k in books]
    c=new_config(dict(hours=h,capital=pick([100,100.1,1200.55,10000,500000,9999999.99,10000000]),symbols=syms,books=params,
      feeBps=pick([0,.1,10,12.5,55,200]),slipBps=pick([0,4,5,11.5,500]),
      delay=pick([1,1,2,3,5]),participation=pick([.001,.07,.5,1.25,5]),maxOrders=pick([1,2,5,12,30]),
      gross=pick([1,15,60,80,100]),perAsset=pick([5,23,45,95,100]),perOrder=pick([.1,1,12,50,100]),band=pick([.1,1,3,10]),cooldown=pick([0,0,1,4,24,60]),
      loss=pick([.1,10,90]),drawdown=pick([1,8,80]),daily=pick([1,4,50]),bookDrawdown=pick([2,12,90]),
      stop=pick([.1,4,6,20,90]),lossStreak=pick([1,4,10,50])))
    seq=datasets[h]
    n=pick([96,180,240,360])
    a=gen.randint(warmup(c)-1,len(seq[syms[0]])-n)
    z=a+n
    series={s:seq[s] for s in syms}
    record=dict(index=i,config=c,a=a,z=z)
    cases.append(record)
    x=simulate(c,series,rules,a,z)
    y=simulate(c,series,rules,a,z,stepped=True)
    assert x.events==y.events and x.rows==y.rows and x.engine.state==y.engine.state,'prefix'
    ev=x.events
    rec=reconcile(x.engine.state,ev)
    lo=x.rows[0]["ts"]-HOUR*h
    sub=align({s:tape[s] for s in syms},1,lo,x.rows[-1]["ts"])
    marks=examine(c,sub,x.rows)
    assert marks['strategy']['drawdown']==x.metrics['maxDD']
    assert marks['strategy']['drawdown']<=marks['hourly']['drawdown']<=marks['stress']['drawdown']
    # Stream decimal cash and inventory from fills alone. Never look at the engine snapshot.
    def decimal(v):return Decimal(str(v))
    wallet=decimal(c["capital"])
    qty=defaultdict(Decimal)
    fills=defaultdict(list)
    for e in ev:
        if e['kind']=='fill':
            fills[e['ts']].append(e)
    verified=0
    for offset,row in enumerate(x.rows):
        j=a+offset
        local=Counter()
        for e in fills[row['ts']-h*HOUR]:
            direction=1 if e["side"]=="buy" else -1
            wallet-=decimal(e['cost'])*direction+decimal(e['fee'])
            s=e['symbol']
            qty[s]+=decimal(e['qty'])*direction
            local[s]+=e['qty']
            assert qty[s]>=0 and wallet>=Decimal('-0.000001'),'negative assets'
            assert e['qty']>=rules[s].get('minQty',0) and e['cost']>=rules[s]['min']-1e-7,'lot'
            assert abs(float(decimal(e['qty'])*decimal(e['price']))-e['cost'])<2e-7,'value'
            assert abs(float(decimal(e['qty'])*decimal(e['price'])*decimal(c['feeBps'])/10000)-e['fee'])<2e-7,'fee'
            rate=1+direction*decimal(c['slipBps'])/10000
            expected=(decimal(series[s][j].o)*rate).quantize(Decimal(1).scaleb(-rules[s]['price']),
                rounding=ROUND_CEILING if direction>0 else ROUND_FLOOR)
            assert decimal(e['price'])==expected,'price tick'
            assert local[s]<=series[s][j-1].v*c['participation']/100+1e-7,'liquidity'
            if direction>0:
                inv={symbol:float(qty[symbol])*series[symbol][j].o for symbol in syms}
                equity=float(wallet)+sum(inv.values())
                assert inv[s]<=equity*c['perAsset']/100+1e-5,'per-asset cap'
                assert sum(inv.values())<=equity*c['gross']/100+1e-5,'gross cap'
            verified+=1
        assert abs(float(wallet)-row['cash'])<1e-5,'cash'
        wealth=wallet+sum(qty[s]*decimal(series[s][j].c) for s in syms)
        assert abs(float(wealth)-row['equity'])<1e-5,'NAV'
        assert all(abs(float(qty[s]*decimal(series[s][j].c))-row['exposure'][s])<1e-5 for s in syms),'exposure'
    assert verified==rec['fills']==x.metrics['trades']
    total.update(dict(cases=1,bars=n,orders=x.engine.state['counter'],fills=verified,events=len(ev),
        partial=x.metrics['partial'],rejected=x.metrics['rejected'],cooldowns=x.metrics['cooldowns'],
        stops=int(x.engine.state['status']=='stopped')))
    record.update(events=digest(ev),curve=digest(x.rows),state=digest(x.engine.state),trades=verified)


def verify(root,count=400,seed=20261212,start=1639288800000,end=1797055200000):
    # This is an acceptance test, not a method to choose parameters or rank returns.
    if not __debug__:
        raise ValueError("检查依赖断言，请勿使用 Python 优化模式")
    if type(count) is not int or not 1<=count<=1000:
        raise ValueError("请选择 1–1000 组测试")
    if start>=end or start%HOUR or end%HOUR:
        raise ValueError("请指定按小时对齐的完整区间")
    with Lease(root):
        raw,info=Market(root).snapshot(SYMBOLS)
    if not info["ts"]:
        raise ValueError("请先同步公开规则")
    tape=align(raw,1,start,end)
    days=align(tape,24)
    if len(tape[SYMBOLS[0]])*HOUR!=end-start or len(days[SYMBOLS[0]])<680:
        raise ValueError("需要完整的指定区间和至少 680 根日线")
    datasets={1:tape,4:align(tape,4),24:days}
    total,cases,errors=Counter(),[],[]
    gen=Random(seed)
    then=perf_counter()
    for i in range(count):
        try:
            evaluate(i,gen,datasets,tape,info["rules"],total,cases)
        except (ValueError,ArithmeticError,AssertionError,KeyError,IndexError) as exc:
            errors.append(dict(index=i,error=str(exc),name=type(exc).__name__))
        if i%100==99:
            print('checked',i+1,'failed',len(errors),flush=True)
    return dict(seed=seed,count=count,start=start,end=end,totals=dict(total),historyHash=digest(tape),
                rules=info["rules"],errors=errors,casesHash=digest(cases),
                seconds=round(perf_counter()-then,3))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data",type=Path,default=ROOT/"data")
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--count",type=int,default=400)
    parser.add_argument("--seed",type=int,default=20261212)
    parser.add_argument("--start",type=int,default=1639288800000,help="UTC Unix milliseconds")
    parser.add_argument("--end",type=int,default=1797055200000,help="UTC Unix milliseconds, exclusive")
    args=parser.parse_args()
    if args.out.exists():
        raise ValueError("请选择新的输出路径")
    result=verify(args.data,args.count,args.seed,args.start,args.end)
    args.out.parent.mkdir(parents=True,exist_ok=True)
    with args.out.open("x",encoding="utf8") as stream:
        stream.write(encode(result))
    print('done',result['seconds'],result['totals'],result["casesHash"],flush=True)
    if result["errors"]:
        raise SystemExit("存在未通过的用例，请核对测试摘要")


if __name__=="__main__":
    main()
