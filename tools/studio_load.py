"""Capacity and recovery drill, using real saved OHLCV with a deliberately simulated clock."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from pathlib import Path
import json
import platform
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"bridge"))
from app.studio.backup import backup,restore
from app.studio.market import Market,SYMBOLS,HOUR,atomic,digest
from app.studio.service import Service,active
from app.studio.strategies import CATALOG,checked


def stats(runs):
    seq=sorted(runs)
    return {k:round(seq[max(0,ceil(len(seq)*p)-1)]*1000,1)
            for k,p in (("medianMs",.5),("p95Ms",.95),("maxMs",1))}


def exercise(source,ending=None):
    src=Market(source)
    source_rules=src.instruments()
    if not source_rules["ts"]:
        raise ValueError("请先同步公开交易规则")
    # Block starts at UTC midnight to exercise simultaneous 1h, 4h and daily closes.
    data=src.data(SYMBOLS,1,end=ending)
    day=24*HOUR
    end=(data[SYMBOLS[0]][-1].t+HOUR)//day*day
    start=end-4*day
    data={s:[b for b in bars if start-40*day<=b.t<end] for s,bars in data.items()}
    if min(len(bars) for bars in data.values())!=44*24:
        raise ValueError("需要最近 44 天的完整样本")
    def spec(i):
        names=list(CATALOG)
        subset=(names if i%3==0 else names[:3] if i%3==1 else names[-2:])
        return checked({
            "hours":1 if i<8 else 4 if i<10 else 24,
            "books":[dict(id=k,symbol=SYMBOLS[(j+i)%3],weight=80//len(subset),
                          window=(12,16,20,24)[i%4]) for j,k in enumerate(subset)]})

    def drill(root,clock):
        def tick_at(i):
            stamp=start+i*HOUR+60000
            clock.return_value=stamp*1_000_000
            atomic(market.folder/"instruments.json",dict(ts=stamp,rules=source_rules["rules"]))
        market=Market(root)
        for s,bars in data.items():
            atomic(market.path(s),bars)
        # The reader only exposes the closed prefix, just as during an incremental download.
        # The clock and rules timestamp are synthetic. This is not live forward evidence.
        tick_at(0)
        service=Service(root,market)
        keys=[service.create("paper",spec(i),key=f"load{i:02d}") for i in range(12)]
        try:
            service.create("paper",spec(1),key="overflow")
        except ValueError as exc:
            if "12" not in str(exc):
                raise
        else:
            raise RuntimeError("第 13 个活动账户没有被限制")
        elapsed=[]
        reads=[]
        gaps=[]
        restart=[]
        for i in range(1,97):
            if i in (12,13):
                continue
            tick_at(i)
            if i in (14,48,80):
                t=perf_counter()
                service=Service(root)
                restart.append(perf_counter()-t)
            before={k:service.db.read(k) for k in keys}
            t=perf_counter()
            service.tick()
            elapsed.append(perf_counter()-t)
            if i==14:
                for key,d in before.items():
                    if active(d) and d["config"]["hours"]==1:
                        if key not in service.problems or d!=service.db.read(key):
                            raise RuntimeError("缺口未能安全冻结 "+key)
                        if service.advance(key,recover=True)!=3:
                            raise RuntimeError("历史补算数量异常")
                        gaps.append(key)
            if service.problems:
                raise RuntimeError(str(service.problems))
            if i%12==0:
                t=perf_counter()
                with ThreadPoolExecutor(max_workers=4) as pool:
                    for account in pool.map(service.detail,keys):
                        if not account["verification"]["ok"]:
                            raise RuntimeError("并发读取时验证失败")
                reads.append(perf_counter()-t)
        if not gaps:
            raise RuntimeError("未覆盖模拟断线的活动账户")
        path=root/"snapshot.zip"
        t=perf_counter()
        backup(service,path)
        recovered=Service(restore(path,root/"restore"))
        restore_time=perf_counter()-t
        t=perf_counter()
        totals=dict(bars=0,events=0,fills=0,recovered=0)
        for key in keys:
            proof=service.compare(key)
            if proof!=recovered.compare(key):
                raise RuntimeError("恢复前后账户存在差异")
            for field in totals:
                totals[field]+=proof[field]
        return dict(tick=stats(elapsed),tickCount=len(elapsed),readAll=stats(reads),
                    startup=stats(restart),hours=96,feeds={"1h":8,"4h":2,"1d":2},
                    frozen=len(gaps),restoreMs=round(restore_time*1000),
                    compareTwiceMs=round((perf_counter()-t)*1000),totals=totals,accountLimit=True,
                    restored=12,compared=12,withinPoll=max(elapsed)<45)
    with tempfile.TemporaryDirectory(prefix="astra-load-") as tmp,patch("time.time_ns") as clock:
        results=drill(Path(tmp),clock)
    if not results["withinPoll"]:
        raise RuntimeError("该负载单次处理超过 45 秒")
    return dict(mode="historical-replay-simulated-clock",live=False,sourceHash=digest(data),
                system=platform.system(),python=platform.python_version(),start=start,end=end,**results)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data",type=Path,default=ROOT/"data")
    parser.add_argument("--end",type=int,help="exclusive UTC timestamp in milliseconds")
    parser.add_argument("--out",type=Path,default=ROOT/"artifacts"/"studio-load.json")
    args=parser.parse_args()
    result=exercise(args.data,args.end)
    atomic(args.out,result)
    print(json.dumps(result,ensure_ascii=False,indent=2))
