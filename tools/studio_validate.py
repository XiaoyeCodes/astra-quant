"""Offline research and restart evidence, reproducible against a fixed public cache."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import platform
import sys
import tempfile
from time import perf_counter

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"bridge"))
from app.studio.market import HOUR, SYMBOLS, Market, digest
from app.studio.engine import ENGINE
from app.studio.research import simulate, evaluation, report
from app.studio.service import Service
from app.studio.strategies import CATALOG, checked, warmup
from app.studio.backup import backup, restore


def describe(result):
    m=result.metrics
    first=m["firstRisk"]
    stop=next((e for e in result.events if e["kind"]=="flat" and not e.get("book")),None)
    return dict(**m,stop=stop["ts"] if stop else None,status=result.engine.state["status"],
                firstRiskHour=(first["ts"]-result.rows[0]["ts"])//HOUR+result.engine.c["hours"] if first else None,
                cash=result.rows[-1]["cash"],pending=len(result.engine.state["pending"]))


def restart(m,c,all_bars,left,right):
    """Reopen SQLite between batches and compare full objects, including every event."""
    key="study"
    rules=m.instruments()["rules"]
    expected=simulate(c,all_bars,rules,left,right,key)
    timeline=all_bars[SYMBOLS[0]]
    with tempfile.TemporaryDirectory() as folder:
        service=Service(folder,m)
        service.create("replay",c,begin=timeline[left].t,end=timeline[right-1].t+HOUR,key=key)
        start=perf_counter()
        batches=[]
        for n in (1,24,37,168,720,1024,50000):
            service=Service(folder,m)
            batches.append(service.advance(key,n))
        elapsed=perf_counter()-start
        doc,rows,events=service.db.snapshot(key)
        proof=service.verify(key)
        tests=dict(state=expected.engine.state==doc["state"],prefix=service.compare(key)["passed"],
                   rows=expected.rows==rows,events=expected.events==events,verified=proof["ok"])
        if not all(tests.values()):
            raise RuntimeError("回测回放不一致 "+str(tests))
        archive=Path(folder)/"verified.zip"
        backup(service,archive)
        db=Service(restore(archive,Path(folder)/"restored"))
        if db.verify(key)!=proof or db.db.snapshot(key)!=(doc,rows,events):
            raise RuntimeError("恢复结果不完整")
        return dict(batches=batches,bars=len(rows),events=len(events),fills=proof["fills"],
                    samplesHash=digest(rows),eventsHash=digest(events),restored=True,
                    seconds=round(elapsed,3),passed=tests)


def validate(data,begin=None,end=None,quick=False):
    mark=perf_counter()
    market=Market(data)
    first_at=begin if begin is not None else 0
    x=market.data(SYMBOLS,1,start=first_at,end=end)
    sample=x[SYMBOLS[0]]
    n=len(sample)
    if n<24*180+210:
        raise ValueError("需要预热期和至少 180 天历史。可先同步 365 天以上的小时线。")
    c=checked({})
    info=market.instruments()
    rules=info["rules"]
    if end is not None and sample[-1].t+HOUR!=end:
        raise ValueError("指定终点未包含在缓存")
    if begin is not None and sample[0].t!=begin:
        raise ValueError("指定起点未包含在缓存")
    result=dict(version=ENGINE,python=platform.python_version(),system=platform.system(),
                days=n/24,first=sample[0].t,last=sample[-1].t+HOUR,hours=n,rules=rules,
                inputHash=digest(x),config=c)
    recent=n-180*24
    result["parity"]=restart(market,c,x,recent,n)
    print("restart parity",result["parity"],flush=True)
    result["periods"]={}
    for name,a in (("all",warmup(c)-1),("180d",recent),("90d",n-90*24),("30d",n-30*24)):
        start=perf_counter()
        run=simulate(c,x,rules,a,n)
        elapsed=round(perf_counter()-start,3)
        result["periods"][name]=dict(start=sample[a].t,seconds=elapsed,**describe(run))
        print(name,run.metrics["total"],run.metrics["trades"],elapsed,"s",flush=True)
        if name=="all":
            rep=report(run,x,a,n)
            result["proof"]={k:rep[k] for k in ("settingsHash","historyHash","periodHash","eventsHash",
                                                "monteCarlo","passive")}
        del run
    print("running rolling tests",flush=True)
    result["evaluation"]=evaluation(c,x,rules,recent if quick else warmup(c)-1,n)
    result["standalone"]={}
    for k,item in CATALOG.items():
        case=checked({"books":[{"id":k,"symbol":SYMBOLS[0],"weight":60,"window":item["window"]}]})
        trial=simulate(case,x,rules,recent,n)
        result["standalone"][k]=describe(trial)
        print(k,trial.metrics["total"],trial.metrics["trades"],flush=True)
    periods=[]
    for left in range(recent,warmup(c)-2,-180*24):
        trial=simulate(c,x,rules,left,left+180*24)
        periods.append(dict(start=sample[left].t,end=sample[left+180*24-1].t+HOUR,**describe(trial)))
    result["blocks"]=periods[::-1]
    # Exploratory matched comparison documented before running this variant.
    # Do not choose or optimise the wait duration using these periods.
    alternative=checked(dict(c,cooldown=24))
    pairs=[]
    for base in result["blocks"]:
        left=(base["start"]-sample[0].t)//HOUR
        trial=simulate(alternative,x,rules,left,left+180*24)
        pairs.append(dict(start=base["start"],end=base["end"],**describe(trial)))
    result["cooldown24"]={"config":alternative,"blocks":pairs,
                          "all":describe(simulate(alternative,x,rules,warmup(c)-1,n))}
    result["seconds"]=round(perf_counter()-mark,3)
    return result


def instant(text):
    d=datetime.fromisoformat(text.replace("Z","+00:00"))
    if d.tzinfo is None:
        d=d.replace(tzinfo=timezone.utc)
    d=d.astimezone(timezone.utc)
    if d.minute or d.second or d.microsecond:
        raise ValueError("需要 UTC 整点")
    return int(d.timestamp()*1000)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data",type=Path,default=ROOT/"data")
    p.add_argument("--first",type=instant,help="UTC ISO start of source archive, including warmup")
    p.add_argument("--end",type=instant,help="UTC ISO end, exclusive")
    p.add_argument("--quick",action="store_true",help="limit walk-forward checks to the last 180 days")
    p.add_argument("--out",type=Path,default=ROOT/"artifacts"/"studio-validation.json")
    args=p.parse_args()
    result=validate(args.data,args.first,args.end,args.quick)
    args.out.parent.mkdir(exist_ok=True,parents=True)
    args.out.write_text(json.dumps(result,ensure_ascii=False,allow_nan=False,indent=2)+"\n",encoding="utf-8")
    print("saved",args.out,"seconds",result["seconds"])


if __name__=="__main__":
    main()
