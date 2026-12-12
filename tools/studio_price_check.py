"""Compare both released fill-price formulas with exact decimal arithmetic on frozen quotes."""
from __future__ import annotations

import argparse
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"bridge"))
from app.studio.engine import Portfolio, ENGINE, LEGACY_ENGINE
from app.studio.instance import Lease
from app.studio.market import HOUR, SYMBOLS, Market, digest, encode

RATES=(0,5,10,12.5,50,500)


def audit(data, rules, rates=RATES):
    stats=[]
    for rate in rates:
        current=Portfolio(dict(slipBps=rate),rules)
        old=Portfolio(dict(slipBps=rate),rules,version=LEGACY_ENGINE)
        for symbol, rows in data.items():
            digits=rules[symbol]["price"]
            tick=Decimal(1).scaleb(-digits)
            for buying,rounding in [(True,ROUND_CEILING),(False,ROUND_FLOOR)]:
                ratio=Decimal(str(rate))/10000
                factor=1+ratio if buying else 1-ratio
                agg=dict(symbol=symbol,side="buy" if buying else "sell",bps=rate,
                         tested=0,oldMismatch=0,newMismatch=0)
                for r in rows:
                    for mark,price in (("open",r.o),("close",r.c)):
                        want=float((Decimal(str(price))*factor).quantize(tick,rounding=rounding))
                        agg["tested"]+=1
                        for label,model in (("old",old),("new",current)):
                            actual=model._price(price,digits,buying)
                            if want!=actual:
                                agg[label+"Mismatch"]+=1
                                agg.setdefault(label+"Example",dict(ts=r.t,mark=mark,price=price,
                                                   actual=actual,expected=want))
                stats.append(agg)
    return stats


def run(root,start,end):
    if start>=end or start%HOUR or end%HOUR:
        raise ValueError("请提供完整小时的有效区间")
    with Lease(root):
        market=Market(root)
        data=market.data(SYMBOLS,1,start,end)
        info=market.instruments()
    if any(len(series)*HOUR!=end-start for series in data.values()) or not info["ts"]:
        raise ValueError("缺少区间内的行情或交易规则")
    with localcontext() as ctx:
        ctx.prec=60
        rows=audit(data,info["rules"])
    totals={k:sum(row[k] for row in rows) for k in ("tested","oldMismatch","newMismatch")}
    return dict(version=ENGINE,compared=LEGACY_ENGINE,rules=info["rules"],hours=(end-start)//HOUR,
                start=start,end=end,historyHash=digest(data),totals=totals,rows=rows)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data",type=Path,default=ROOT/"data")
    parser.add_argument("--start",type=int,default=1639288800000,help="UTC milliseconds, inclusive")
    parser.add_argument("--end",type=int,default=1797055200000,help="UTC milliseconds, exclusive")
    parser.add_argument("--out",type=Path,required=True)
    args=parser.parse_args()
    if args.out.exists():
        raise ValueError("请选择新的输出路径")
    result=run(args.data,args.start,args.end)
    args.out.parent.mkdir(exist_ok=True,parents=True)
    with args.out.open("x",encoding="utf-8") as fp:
        fp.write(encode(result))
    print(result["historyHash"],result["totals"])
    if result["totals"]["newMismatch"]:
        raise SystemExit("价格取整与独立十进制计算不一致")
