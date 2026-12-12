"""Offline, reproducible study plans. No optimisation on the evaluation period."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
import statistics

from .engine import Portfolio, ENGINE
from .market import HOUR, DEFAULT_RULES, DataError, digest, encode
from .metrics import bootstrap, performance, sampled, corr, max_dd, returns, before_flat
from .strategies import checked, warmup


@dataclass
class Result:
    engine: Portfolio
    rows: list
    events: list
    metrics: dict
    benchmark: str


def buy_hold(price, first, cfg):
    return price/(first*(1+cfg["slipBps"]/10000)*(1+cfg["feeBps"]/10000))-1


def simulate(c, data, rules=None, start=None, end=None, name="study", stepped=False, *, checkpoint=None,
             version=ENGINE):
    """Use a fresh account per distinct run. End is exclusive. Keep pre-start history for indicators."""
    c = checked(c)
    bm = "BTCUSDT" if "BTCUSDT" in c["symbols"] else c["symbols"][0]
    sample = data[bm]
    a = warmup(c)-1 if start is None else start
    z = len(sample) if end is None else end
    if a < warmup(c)-1 or not a < z <= len(sample):
        raise ValueError("共同历史样本不足，请缩短观察期或先同步更多数据")
    engine = Portfolio(c, rules, name, version=version)
    first = sample[a].o
    rows, events = [], []
    for i in range(a,z):
        if checkpoint and (i-a)%256==0:
            checkpoint()
        if stepped:
            # Deliberately remove all future data, recreate the engine at irregular checkpoints.
            if i > a and (i-a)%37 == 0:
                engine = Portfolio(c, rules, name, json.loads(encode(engine.state)), version=version)
            short = {s:v[i-(warmup(c)-1):i+1] for s,v in data.items()}
            row, batch = engine.step(short, warmup(c)-1)
        else:
            row, batch = engine.step(data,i)
        row["benchmark"] = c["capital"]*(1+buy_hold(sample[i].c,first,c))
        rows.append(row)
        events.extend(batch)
    perf = performance(c,rows,events,rows[-1]["benchmark"]/c["capital"]-1,engine.state["books"])
    return Result(engine,rows,events,perf,bm)


def passive(c,data,start,end,bm):
    """Fixed initial holdings. No hindsight sizing by the strategy's realised exposure."""
    assets=c["symbols"]
    budget=min(c["gross"],c["perAsset"]*len(assets))/100
    def line(symbols,fraction):
        initial=1-fraction
        each=fraction/len(symbols)
        units={s:each/(data[s][start].o*(1+c["slipBps"]/10000)*(1+c["feeBps"]/10000))
               for s in symbols}
        path=[1]+[initial+sum(units[s]*data[s][i].c for s in symbols) for i in range(start,end)]
        return dict(initialWeight=fraction,total=path[-1]-1,maxDD=max_dd(path))
    return dict(cash=dict(initialWeight=0.,total=0.,maxDD=0.),single=line([bm],1.),
                basket=line(assets,budget))


def comparison_group(c,rules,series_hash,*,version=ENGINE):
    # Different warmups may precede the same evaluation calendar.
    keys=("hours","symbols","capital","feeBps","slipBps","delay","participation")
    return digest([version,series_hash,rules,{k:c[k] for k in keys}])


def comparable(a,b):
    if a["id"]==b["id"]:
        raise ValueError("请选择另一份报告")
    if (a.get("version")!=b.get("version") or not a.get("comparisonGroup")
            or a["comparisonGroup"]!=b.get("comparisonGroup")
            or a["start"]!=b["start"] or a["end"]!=b["end"]):
        raise ValueError("对比要求引擎、正式区间行情、周期、标的顺序、本金、成本、延迟、参与率和交易规则相同")


def contrast(ledger,left,right):
    a,b=ledger.report(left),ledger.report(right)
    comparable(a,b)
    x,y=ledger.full_curve(a),ledger.full_curve(b)
    if not x or len(x)!=len(y) or any(u["ts"]!=v["ts"] for u,v in zip(x,y)):
        raise ValueError("研究权益序列没有对齐")
    def ret(r):
        return returns([a["config"]["capital"]]+[u["equity"] for u in r])
    ma,mb=a["metrics"],b["metrics"]
    diff=sorted(k for k in set(a["config"])|set(b["config"]) if a["config"].get(k)!=b["config"].get(k))
    return dict(left=left,right=right,bars=len(x),changed=diff,correlation=corr(ret(x),ret(y)),
                bothActive=sum(u["gross"]>.01 and v["gross"]>.01 for u,v in zip(x,y)),
                delta={k:ma[k]-mb[k] for k in ("total","maxDD","fees","slippage","avgExposure","sells","activeBars")},
                comparisonGroup=a["comparisonGroup"])


WINDOW_DAYS=(7,14,30,90,180,365)


def independent_windows(reports,data,begin,end,days,*,checkpoint=None):
    """Reset cash, positions and risk on fixed, non-overlapping periods.

    The last window ends at the original report end. No position or parameter
    selection is carried over. Each study supplies its own frozen start history.
    """
    if type(days) is not int or days not in WINDOW_DAYS:
        raise ValueError("请选择支持的分段天数")
    if not 1<=len(reports)<=2:
        raise ValueError("分段核验支持一份或两份报告")
    if len(reports)==2:
        comparable(*reports)
    left=reports[0]
    step=left["config"]["hours"]*HOUR
    width=days*24*HOUR//step
    count=min(10,(end-begin)//width)
    if count<2:
        raise ValueError("原研究区间不足两个完整分段，请缩短分段或延长研究")
    start=end-count*width
    sample=data[left["benchmark"]]
    rows=[]
    for a in range(start,end,width):
        z=a+width
        row={"start":sample[a].t,"end":sample[z-1].t+step,"trials":[]}
        for doc in reports:
            run=simulate(doc["config"],data,doc["rules"],a,z,checkpoint=checkpoint,version=doc["version"])
            metrics=run.metrics
            selected={k:metrics[k] for k in ("total","maxDD","fees","slippage","avgExposure",
                    "activeBars","bars","trades","sells","flatAt","afterFlat","smallSample","benchmark")}
            selected.update(status=run.engine.state["status"],eventsHash=digest(run.events),
                            historyHash=digest({s:v[a-warmup(doc["config"])+1:z] for s,v in data.items()}))
            row["trials"].append(selected)
        rows.append(row)
    summaries=[]
    for i,doc in enumerate(reports):
        trials=[row["trials"][i] for row in rows]
        results=[t["total"] for t in trials]
        summaries.append(dict(
            id=doc["id"],title=doc["title"],config=doc["config"],rules=doc["rules"],
            settingsHash=doc["settingsHash"],historyHash=doc["historyHash"],
            wins=sum(x>0 for x in results),losses=sum(x<0 for x in results),
            zeros=sum(x==0 for x in results),median=statistics.median(results),
            worst=min(results),best=max(results),worstDD=max(t["maxDD"] for t in trials),
            stopped=sum(t["status"]=="stopped" for t in trials),
            smallSamples=sum(t["smallSample"] for t in trials),
            beatBenchmark=sum(t["total"]>t["benchmark"] for t in trials)))
    result=dict(format="astra-windows/1",engine=left["version"],days=days,barsPerWindow=width,count=count,
                reportStart=left["start"],start=sample[start].t,end=left["end"],omittedBars=start-begin,
                benchmark=left["benchmark"],summaries=summaries,rows=rows)
    return dict(result,checksum=digest(result))


def report(result, data, start, end):
    engine, perf = result.engine, result.metrics
    version = engine.state["version"]
    c = engine.c
    watch = {s:bars[start-warmup(c)+1:end] for s,bars in data.items()}
    period=digest({s:bars[start:end] for s,bars in data.items()})
    return dict(version=version, config=c, rules=engine.rules, metrics=perf, benchmark=result.benchmark,
                periodHash=period,comparisonGroup=comparison_group(c,engine.rules,period,version=version),
                passive=passive(c,data,start,end,result.benchmark),
                beforeFlat=before_flat(result.rows,perf),
                start=result.rows[0]["ts"]-HOUR*c["hours"], end=result.rows[-1]["ts"],
                historyHash=digest(watch), settingsHash=digest([version,c,engine.rules]),
                eventsHash=digest(result.events), plotVersion=2,
                curve=sampled(result.rows,initial=c["capital"]),
                terminal=engine.state, monteCarlo=bootstrap(result.rows,c["capital"],c["hours"]))


def variants(c):
    for scale in (.75,1,1.25):
        case = deepcopy(c)
        for b in case["books"]:
            b["window"] = max(12,min(720,round(b["window"]*scale)))
        yield scale,case


def compact(m):
    return {k:m[k] for k in ("total","maxDD","trades","sells","feeShare","benchmark",
                               "sharpe","avgExposure","smallSample","activeBars","bars")}


def evaluation(c, data, rules=None, start=None, end=None, *, saved=None, checkpoint=None, version=ENGINE):
    """Run robustness checks on a common calendar. No evaluation period selects a live setting."""
    c = checked(c)
    rules = rules or DEFAULT_RULES
    variants_ = list(variants(c))
    lookback = max(warmup(x) for _,x in variants_)-1
    a = max(start or 0, lookback)
    sample = data[c["symbols"][0]]
    z = len(sample) if end is None else end
    step = HOUR*c["hours"]
    if saved is not None:
        # Importing earlier candles must not move an existing study's common
        # calendar. Older reports stored the effective start but no input seal.
        if (not isinstance(saved,dict) or type(saved.get("start")) is not int
                or not 0<z<=len(sample) or saved.get("end")!=sample[z-1].t+step):
            raise DataError("稳健性验证的原始区间无效")
        fixed = (saved["start"]-sample[0].t)//step
        if not a<=fixed<z or sample[fixed].t!=saved["start"]:
            raise DataError("稳健性验证的共同区间或预热行情缺失")
        a = fixed
    n = z-a
    if n < 120:
        raise ValueError("压力测试需预热后至少 120 根完整 K 线")
    # The longest sensitivity variant may read bars before the base study's
    # own warmup. Seal that entire interval, including volume and all symbols.
    seal = {}
    if saved is None or "inputs" in saved:
        inputs = dict(warmupBars=lookback,historyStart=sample[a-lookback].t,
                      historyHash=digest({s:v[a-lookback:z] for s,v in data.items()}))
        if saved is not None and saved["inputs"]!=inputs:
            raise DataError("稳健性验证的预热或正式行情校验值不同")
        seal["inputs"] = inputs
    width = n//5
    split = a+width*3

    def trial(config, begin=a, finish=z):
        return compact(simulate(config,data,rules,begin,finish,checkpoint=checkpoint,version=version).metrics)

    # Three rolling training windows of 2/5 each and the following disjoint test folds.
    folds = []
    for j in range(3):
        l,m = a+j*width, a+(j+2)*width
        r = m+width if j<2 else z
        scores = [(scale,x,trial(x,l,m)) for scale,x in variants_]
        scale,best,train = max(scores,key=lambda row:(row[2]["total"]-row[2]["maxDD"],-abs(1-row[0])))
        folds.append(dict(trainStart=sample[l].t, testStart=sample[m].t, end=sample[r-1].t+HOUR*c["hours"],
                          scale=scale, train=train, test=trial(best,m,r)))
    result = simulate(c,data,rules,a,z,checkpoint=checkpoint,version=version)
    stress = dict(c,feeBps=min(c["feeBps"]*2,200),slipBps=min(c["slipBps"]*2,500))
    # Compare identical events (including rejections), balances and timestamps against truncated history.
    prefix_end = min(z,a+max(256,min(n,2000)))
    stepped = simulate(c,data,rules,a,prefix_end,stepped=True,checkpoint=checkpoint,version=version)
    # A close and the following open share timestamps. Compare the exact event prefix.
    parity = (result.events[:len(stepped.events)] == stepped.events and
              result.rows[:prefix_end-a] == stepped.rows and
              (prefix_end != z or len(result.events)==len(stepped.events)))
    if not parity:
        raise ValueError("逐步回放与批量结果不一致，停止生成结论")
    # Isolate each enabled strategy with the same combined budget and execution caps.
    # These counterfactuals do not participate in window selection.
    budget=min(100,sum(b["weight"] for b in c["books"]))
    standalone=[]
    if len(c["books"])>1:
        for spec in c["books"]:
            solo=dict(c,books=[dict(spec,weight=budget)])
            standalone.append(dict(id=spec["id"],weight=budget,**trial(solo)))
    return dict(**seal,start=sample[a].t, end=sample[z-1].t+step,standalone=standalone,
                base=compact(result.metrics), split=sample[split].t,
                inSample=trial(c,a,split), outOfSample=trial(c,split,z),
                stress=trial(stress), latency=trial(dict(c,delay=min(c["delay"]+1,5))),
                liquidity=trial(dict(c,participation=max(.001,c["participation"]/5))),
                sensitivity=[{"scale":s,**trial(x)} for s,x in variants_],
                walkForward=folds, prefixBars=prefix_end-a, prefixPassed=parity,
                bootstrap=bootstrap(result.rows,c["capital"],c["hours"]))
