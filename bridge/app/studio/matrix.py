"""Fixed spot studies on disjoint calendars. No fitting or account activity."""
from __future__ import annotations

from statistics import median

from .engine import ENGINE
from .intrabar import examine
from .ledger import reconcile
from .market import HOUR, SYMBOLS, align, digest
from .research import simulate
from .strategies import CATALOG, new_config, warmup


DAY=24*HOUR


def cases(hours):
    """No model fitting. Same total budget, cadence measured in strategy bars."""
    yield "default",new_config(dict(hours=hours))
    books=[dict(id=k,window=spec["window"],weight=16,symbol=SYMBOLS[0])
           for k,spec in CATALOG.items()]
    yield "five",new_config(dict(hours=hours,books=books))
    for spec in books:
        yield spec["id"],new_config(dict(hours=hours,books=[dict(spec,weight=80)]))


def period(source,info,end=None,days=180,verbose=False,*,checkpoint=None):
    if type(days) is not int or not 1<=days<=730 or (end is not None and (type(end) is not int or end%DAY)):
        raise ValueError("请选择 1–730 天及 UTC 零点的结束时间")
    last=end or ((source[SYMBOLS[0]][-1].t+HOUR)//DAY*DAY)
    start=last-days*DAY
    hours=(1,4,24)
    left=start-max((warmup(c)-1)*h for h in hours for _,c in cases(h))*HOUR
    raw=align(source,1,left,last)
    sample=raw[SYMBOLS[0]]
    if sample[0].t!=left or sample[-1].t+HOUR!=last:
        raise ValueError("缓存需要覆盖整个区间和日线策略的预热数据")
    actual=align(raw,1,start,last)
    trials=[]
    for h in hours:
        bars=align(raw,h)
        a=(start-left)//(h*HOUR)
        for name,c in cases(h):
            run=simulate(c,bars,info["rules"],a,checkpoint=checkpoint)
            replay=simulate(c,bars,info["rules"],a,stepped=True,checkpoint=checkpoint)
            if (run.rows!=replay.rows or run.events!=replay.events or
                    run.engine.state!=replay.engine.state):
                raise ValueError(f"{name} {h}h 前缀回放不一致")
            proof=reconcile(run.engine.state,run.events)
            check=examine(c,actual,run.rows)
            m=run.metrics
            dd=[check[k]["drawdown"] for k in ("strategy","hourly","stress")]
            if (check["start"]!=start or check["end"]!=last or dd[0]!=m["maxDD"]
                    or dd!=sorted(dd) or proof["fills"]!=m["trades"]):
                raise ValueError(f"{name} {h}h 持仓估值与原始回测不一致")
            stats={k:m[k] for k in ("total","maxDD","avgExposure","bars","trades","sells","fees",
                                    "slippage","smallSample","activeBars","flatAt","firstRisk",
                                    "benchmark","partial","rejected","afterFlat","attribution")}
            trials.append(dict(name=name,config=c,metrics=stats,status=run.engine.state["status"],
                               inputHash=digest({s:v[a-warmup(c)+1:] for s,v in bars.items()}),
                               eventsHash=digest(run.events),samplesHash=digest(run.rows),
                               stateHash=digest(run.engine.state),intrabar=check,reconciled=True,prefixPassed=True))
            if verbose:
                print(f"{h:2d}h {name:9s} {m['total']:+8.3%} | {dd[0]:7.3%} {dd[1]:7.3%} {dd[2]:7.3%}",
                      m["trades"],m["sells"],run.engine.state["status"],flush=True)
    body=dict(format="astra-study-matrix/1",engine=ENGINE,days=days,historyStart=left,
              start=start,end=last,rawHash=digest(raw),periodHash=digest(actual),
              rules=info["rules"],trials=trials)
    return dict(body,checksum=digest(body))


def sweep(market,end=None,days=180,windows=1,verbose=False,*,checkpoint=None):
    if type(windows) is not int or not 1<=windows<=10:
        raise ValueError("分段数量应在 1–10 之间")
    if type(days) is not int or not 1<=days<=730 or (
            end is not None and (type(end) is not int or end<=0 or end%DAY)):
        raise ValueError("请选择 1–730 天及 UTC 零点的结束时间")
    if checkpoint:
        checkpoint()
    source,info=market.snapshot(SYMBOLS)
    sample=source[SYMBOLS[0]]
    anchor=end or (sample[-1].t+HOUR)//DAY*DAY
    required=days*windows+max(warmup(c)-1 for _,c in cases(24))
    if anchor>sample[-1].t+HOUR or anchor-required*DAY<sample[0].t:
        raise ValueError(f"对照需覆盖终点之前至少 {required} 天的三币行情，含日线预热。请同步行情或缩短区间")
    latest=period(source,info,end,days,verbose,checkpoint=checkpoint)
    if windows==1:
        return latest
    samples=[latest]
    for _ in range(windows-1):
        if verbose:
            print("window ending",samples[-1]["start"],flush=True)
        samples.append(period(source,info,samples[-1]["start"],days,checkpoint=checkpoint))
    samples.reverse()
    summaries=[]
    for i,case in enumerate(latest["trials"]):
        trials=[x["trials"][i] for x in samples]
        if any(t["config"]!=case["config"] or t["name"]!=case["name"] for t in trials):
            raise ValueError("分段参数不符")
        returns=[t["metrics"]["total"] for t in trials]
        summaries.append(dict(name=case["name"],hours=case["config"]["hours"],
              wins=sum(r>0 for r in returns),losses=sum(r<0 for r in returns),median=median(returns),
              low=min(returns),high=max(returns),stopped=sum(t["status"]=="stopped" for t in trials),
              small=sum(t["metrics"]["smallSample"] for t in trials),
              worstHourlyDD=max(t["intrabar"]["hourly"]["drawdown"] for t in trials),
              worstStressDD=max(t["intrabar"]["stress"]["drawdown"] for t in trials)))
    body=dict(format="astra-matrix-windows/1",engine=ENGINE,days=days,count=windows,
              start=samples[0]["start"],end=latest["end"],summaries=summaries,windows=samples)
    return dict(body,checksum=digest(body))
