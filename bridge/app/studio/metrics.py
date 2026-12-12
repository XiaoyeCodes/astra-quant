"""Performance from original capital; no hidden baseline reset or discard of stopped periods."""
from __future__ import annotations

import math
import random
import statistics
from datetime import datetime, timezone

from .market import HOUR


def returns(values):
    return [b/a-1 if a > 0 else 0.0 for a,b in zip(values,values[1:])]


def max_dd(values):
    peak, worst = 0.,0.
    for v in values:
        peak = max(peak,v)
        worst = max(worst,1-v/peak if peak else 0)
    return worst


def corr(x,y):
    if len(x) < 3 or len(y) != len(x):
        return None
    try:
        return round(statistics.correlation(x,y),4)
    except statistics.StatisticsError:
        return None


def sampled(rows, limit=360, *, initial=0.):
    # The worst drawdown can occur between an interval's low and high. Compute
    # peaks on *all* account observations and keep the actual trough timestamp.
    if limit < 7:
        raise ValueError("采样至少需要 7 个点")
    peak=initial

    def annotate(row):
        nonlocal peak
        peak=max(peak,row["equity"])
        return dict(row,dd=1-row["equity"]/peak if peak else 0.)

    if len(rows) <= limit:
        return [annotate(r) for r in rows]
    result = [annotate(rows[0])]
    stride = math.ceil((len(rows)-2)/((limit-2)//5))
    for j in range(1,len(rows)-1,stride):
        chunk = [annotate(r) for r in rows[j:min(j+stride,len(rows)-1)]]
        selected={}
        for key in ("equity","benchmark"):
            for func in (min,max):
                point=func(chunk,key=lambda r:r[key])
                selected[point["ts"]]=point
        trough=max(chunk,key=lambda r:r["dd"])
        selected[trough["ts"]]=trough
        result.extend(selected[t] for t in sorted(selected))
    return result+[annotate(rows[-1])]


def before_flat(rows,metrics):
    after=metrics.get("afterFlat",0)
    if not 0<after<len(rows):
        return []
    return sampled(rows[:-after],initial=metrics["initial"])


def attribution(c,rows,books):
    result=[]
    for spec in c["books"]:
        k=spec["id"]
        b=books[k]
        nav=[b["initial"]]+[r["nav"][k] for r in rows]
        pnl=nav[-1]-nav[0]
        result.append(dict(id=k,initial=nav[0],final=nav[-1],total=pnl/nav[0],
                           contribution=pnl/c["capital"],maxDD=max_dd(nav),realized=b["realized"],
                           unrealized=pnl-b["realized"],turnover=b["turnover"],fees=b["fees"],
                           trades=b["fills"],status=b["status"],reason=b["reason"]))
    return result


def monthly(c,rows):
    # A bar ending exactly at midnight belongs to the month that just finished.
    previous=benchmark=c["capital"]
    result=[]
    for r in rows:
        stamp=datetime.fromtimestamp((r["ts"]-1)/1000,timezone.utc)
        label=f"{stamp.year}-{stamp.month:02d}"
        if not result or label!=result[-1]["month"]:
            result.append(dict(month=label,bars=0,active=0,open=previous,benchmarkOpen=benchmark))
        item=result[-1]
        item["bars"]+=1
        item["active"]+=int(r["gross"]>.01)
        previous,benchmark=r["equity"],r["benchmark"]
        item.update(close=previous,total=previous/item["open"]-1,benchmark=benchmark/item["benchmarkOpen"]-1)
    return result


def performance(c, rows, events, benchmark, books):
    initial = c["capital"]
    values = [initial] + [r["equity"] for r in rows]
    bars = len(rows)
    years = bars*c["hours"]/8760
    total = values[-1]/initial-1
    rets = returns(values)
    mean = statistics.fmean(rets) if rets else 0
    sd = statistics.pstdev(rets) if len(rets)>1 else 0
    down = math.sqrt(sum(min(r,0)**2 for r in rets)/max(1,bars))
    factor = math.sqrt(8760/c["hours"])
    dd = max_dd(values)
    cagr = (1+total)**(1/years)-1 if years >= 30/365 else None
    trades = [e for e in events if e["kind"]=="fill"]
    pnls = [e["pnl"] for e in trades if e["pnl"] is not None]
    won, lost = [p for p in pnls if p>0], [p for p in pnls if p<0]
    streak = worst = 0
    for x in pnls:
        streak = streak+1 if x<0 else 0
        worst = max(worst,streak)
    fees = sum(t["fee"] for t in trades)
    avg = sum(r["gross"] for r in rows)/max(1,bars)
    flat=next((e["ts"] for e in events if e["kind"]=="flat" and not e.get("book")),None)
    legs = {k:returns([b["initial"]]+[r["nav"][k] for r in rows]) for k,b in books.items()}
    correlations = [{"a":k,"b":l,"rho":corr(legs[k],legs[l])}
                    for k in legs for l in legs if k < l]
    return dict(
        initial=initial, final=values[-1], total=total, cagr=cagr, maxDD=dd,
        sharpe=mean/sd*factor if sd and years>=30/365 else None,
        sortino=mean/down*factor if down and years>=30/365 else None,
        calmar=cagr/dd if dd and cagr is not None else None,
        trades=len(trades), sells=len(pnls), winRate=len(won)/len(pnls) if pnls else None,
        payoff=statistics.fmean(won)/-statistics.fmean(lost) if won and lost else None,
        expectancy=statistics.fmean(pnls) if pnls else None,
        profitFactor=sum(won)/-sum(lost) if lost else None, worstStreak=worst,
        fees=fees, feeShare=fees/initial, slippage=sum(t["slippage"] for t in trades),
        turnover=sum(t["cost"] for t in trades)/initial, avgExposure=avg,
        activeBars=sum(r["gross"]>.01 for r in rows), bars=bars,
        flatAt=flat,afterFlat=sum(r["ts"]>flat for r in rows) if flat else 0,
        benchmark=benchmark, excess=total-benchmark if benchmark is not None else None,
        matchedExposureBenchmark=benchmark*avg if benchmark is not None else None,
        rejected=sum(e["kind"]=="reject" for e in events),
        partial=sum(bool(t["partial"]) for t in trades),
        correlations=correlations, smallSample=len(pnls)<30,
        attribution=attribution(c,rows,books),monthly=monthly(c,rows),
        cooldowns=sum(e["kind"]=="cooldown" for e in events),
        unlocked=sum(e["kind"]=="eligible" for e in events),
        riskEvents=[{k:e[k] for k in ("ts","book","kind","reason","eligible") if k in e}
                    for e in events if e["kind"] in ("risk","flat","blocked","cooldown","eligible")][:100],
        firstRisk=next((e for e in events if e["kind"]=="risk"),None))


def bootstrap(rows, capital, hours, seed=9473, reps=300):
    """Moving-block bootstrap of observed daily returns. This does not re-simulate stops."""
    daily = [capital]+[r["equity"] for r in rows[24//hours-1::24//hours]]
    r = returns(daily)
    if len(r)<30:
        return None
    rng = random.Random(seed)
    totals, dds = [],[]
    for _ in range(reps):
        values = [capital]
        while len(values) <= len(r):
            start = rng.randrange(len(r))
            for i in range(min(7,len(r)+1-len(values))):
                values.append(values[-1]*(1+r[(start+i)%len(r)]))
        totals.append(values[-1]/capital-1)
        dds.append(max_dd(values))
    return dict(seed=seed, paths=reps, days=len(r), block=7, p05=sorted(totals)[int(reps*.05)],
                median=statistics.median(totals), dd95=sorted(dds)[int(reps*.95)],
                negative=sum(x<0 for x in totals)/reps)
