"""Offline endurance exercise. A simulated clock is NOT a live forward-test record."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import platform
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/"bridge"),str(ROOT/"tools")]
from app.studio import backup
from app.studio.market import HOUR, Market, SYMBOLS, atomic, digest
from app.studio.service import Service, active
from studio_load import stats


def exercise(source,end=None,days=30):
    if type(days) is not int or not 1<=days<=60 or (end is not None and end%HOUR):
        raise ValueError("请选择 1–60 天及完整小时的结束时间")
    origin=Market(source)
    bars=origin.data(SYMBOLS,1,end=end)
    last=bars[SYMBOLS[0]][-1].t+HOUR
    if end is not None and last!=end:
        raise ValueError("截止时刻没有完整行情")
    start=last-days*24*HOUR
    if bars[SYMBOLS[0]][0].t>start-171*24*HOUR:
        raise ValueError("保留至少 171 天的日线预热期")
    info=origin.instruments()
    if not info["ts"]:
        raise ValueError("需要已同步的公开交易规则")
    configs={"hourly":{},"four-hour":{"hours":4},"daily":{"hours":24},
             "single-grid":{"books":[dict(id="grid",weight=80,symbol=SYMBOLS[0],window=72)]}}
    clock_start=perf_counter()
    with tempfile.TemporaryDirectory(prefix="astra-soak-") as tmp:
        folder=Path(tmp)
        market=Market(folder)
        # This disposable cache contains a complete historical tape. Production
        # Market.read() must not expose its future portion at each simulated hour.
        for sym in SYMBOLS:
            atomic(market.path(sym),bars[sym])
        def update(i):
            stamp=start+i*HOUR+60000
            clock.return_value=stamp*1_000_000
            if i%12==0:
                atomic(market.folder/"instruments.json",dict(ts=stamp,rules=info["rules"]))
        ticks=[]
        restarts=[]
        active_hours={name:0 for name in configs}
        with patch("time.time_ns") as clock:
            update(0)
            svc=Service(folder,market)
            for name,c in configs.items():
                svc.create("paper",c,key=name)
            for i in range(1,days*24+1):
                update(i)
                if i%168==0:
                    old=[svc.verify(k) for k in configs]
                    then=perf_counter()
                    svc=Service(folder)
                    restarts.append(perf_counter()-then)
                    if old!=[svc.verify(k) for k in configs]:
                        raise RuntimeError("重启前后校验结果不同")
                before={d["id"]:d for d in svc.db.runs()}
                then=perf_counter()
                svc.tick()
                ticks.append(perf_counter()-then)
                if svc.problems:
                    raise RuntimeError("存在未预期的冻结 "+str(svc.problems))
                for d in svc.db.runs():
                    name=d["id"]
                    step=d["config"]["hours"]*HOUR
                    if active(before[name]):
                        active_hours[name]+=1
                        if d["state"]["last"]!=(start+i*HOUR)//step*step:
                            raise RuntimeError("时钟或周期错位 "+name)
                if any(svc.market.read(s)[-1].t+HOUR!=start+i*HOUR for s in SYMBOLS):
                    raise RuntimeError("未按模拟时间截断")
                if i%48==0 or i==1 or i==days*24:
                    print(f"accelerated {i}/{days*24} h",stats(ticks),active_hours,flush=True)
            if any(svc.detail(k)["forward"]["complete"] for k in configs):
                raise RuntimeError("无人工核验的模拟时钟不能形成四周证据")
            # Publish a final, fully closed set and prove every account after a restore.
            svc.market.publish(bars,svc.market.instruments())
            archive=folder/"soak.zip"
            backup.backup(svc,archive)
            recovered=Service(backup.restore(archive,folder/"restored"))
            proof=backup.verify_workspace(recovered,deep=True)
            if not proof["sealed"] or len(proof["replay"])!=len(configs):
                raise RuntimeError("备份深度核验失败")
            runs={}
            for check in proof["replay"]:
                key=check["id"]
                if svc.compare(key)!=check or check["recovered"]:
                    raise RuntimeError("恢复结果不同或使用了补算")
                d=svc.db.read(key)
                runs[key]=dict(bars=check["bars"],fills=check["fills"],events=check["events"],
                               samplesHash=check["samplesHash"],stateHash=check["stateHash"],
                               eventsHash=check["eventsHash"],status=d["state"]["status"],
                               activeHours=active_hours[key])
        return dict(mode="accelerated-historical-clock",live=False,countsTowardForward=False,
                    manualReviews=0,days=days,start=start,end=last,system=platform.system(),
                    python=platform.python_version(),history=digest(bars),hoursPerSymbol=len(bars[SYMBOLS[0]]),
                    rules=info["rules"],tick=stats(ticks),tickCount=len(ticks),
                    restarts=len(restarts),restartTime=stats(restarts) if restarts else None,
                    seconds=round(perf_counter()-clock_start,2),runs=runs,
                    recoveredFromBackup=len(runs),withinPoll=max(ticks)<45)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data",type=Path,default=ROOT/"data")
    parser.add_argument("--days",type=int,default=30)
    parser.add_argument("--end",type=int)
    parser.add_argument("--out",type=Path,default=ROOT/"artifacts"/"studio-soak.json")
    args=parser.parse_args()
    if args.out.exists():
        raise ValueError("请选择新的输出路径")
    result=exercise(args.data,args.end,args.days)
    atomic(args.out,result)
    print(json.dumps(result,ensure_ascii=False,indent=2))
    if not result["withinPoll"]:
        raise SystemExit("本机一次更新超过轮询间隔")
