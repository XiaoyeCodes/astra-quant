"""ASGI mixed-load drill. A simulated clock and stubbed depth never count as live evidence."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import platform
import sys
import tempfile
from time import perf_counter,sleep
from unittest.mock import patch
from starlette.testclient import TestClient

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/"tools"),str(ROOT/"bridge")]
from app.studio.api import create_app
from app.studio.instance import Lease
from app.studio.market import SYMBOLS, Market, HOUR, atomic, digest
from app.studio.matrix import cases
from app.studio.service import active
from studio_load import stats


def verify(condition):
    if not condition:
        raise RuntimeError("模拟并发检查未通过，请检查状态、逐笔记录及运行环境")


def exercise(source,end):
    if type(end) is not int or end%(24*HOUR):
        raise ValueError("请指定 UTC 零点作为结束时间")
    start=end-24*HOUR
    with Lease(source):
        original=Market(source)
        bars=original.data(SYMBOLS,1,end=end)
        info=original.instruments()
    if (not info["ts"] or bars[SYMBOLS[0]][-1].t+HOUR!=end
            or bars[SYMBOLS[0]][0].t>start-(180*9+168)*24*HOUR):
        raise ValueError("需覆盖指定终点及此前至少 1789 天公开行情，并已同步交易规则")
    with tempfile.TemporaryDirectory(prefix="astra-interleave-") as tmp:
        folder=Path(tmp)
        m=Market(folder)
        for k,v in bars.items():atomic(m.path(k),v)
        with patch("time.time_ns") as clock,patch("app.studio.depth.capture",return_value=False):
            def set_stamp(stamp):
                now=stamp+60000
                clock.return_value=now*1_000_000
                atomic(m.folder/"instruments.json",dict(ts=now,rules=info["rules"]))
            set_stamp(start)
            app=create_app(folder)
            rt=app.state.runtime
            rt.auto=rt.ai=False
            tick,reads,detail=[],[],[]
            with TestClient(app,base_url="http://127.0.0.1:8090") as c,ThreadPoolExecutor(max_workers=2) as pool:
                svc=rt.service
                ids=[svc.create("paper",list(cases(h))[i%2][1],key=f"sample{i}") for i,h in enumerate([1]*8+[4]*2+[24]*2)]
                def get(resource):
                    r=c.get("/api/v2/"+resource)
                    verify(r.status_code==200)
                    return r.json()
                def update():
                    then=perf_counter()
                    rt._tick()
                    return perf_counter()-then
                def read(target,ts):
                    then=perf_counter()
                    body=get(target)
                    ts.append(perf_counter()-then)
                    return body
                then=perf_counter()
                job=c.post("/api/v2/matrix",json={"days":180,"windows":9,"end":start}).json()["job"]
                def state():
                    return get("job?id="+job)
                verify(state()["state"]=="running")
                overlapping=0
                observed=None
                for i in range(1,25):
                    if observed is None and state()["state"]=="running":
                        overlapping+=1
                    elif observed is None:
                        observed=perf_counter()-then
                    stamp=start+i*HOUR
                    set_stamp(stamp)
                    before={d['id']:d for d in svc.db.runs()}
                    work=pool.submit(update)
                    d=read("status",reads)
                    verify(len(d["runs"])==12 and not d["live"] and not d["aiEnabled"] and not d["quarantine"])
                    current=read("account?id="+ids[(i-1)%12],detail)
                    verify(current["verification"]["ok"])
                    tick.append(work.result())
                    verify(not svc.problems)
                    for record in svc.db.runs():
                        h=record["config"]["hours"]*HOUR
                        if active(before[record["id"]]):verify(record["state"]["last"]==stamp//h*h)
                    if i%4==0:print(i,overlapping,stats(tick),stats(reads),flush=True)
                while (obj:=state())["state"]=="running" and perf_counter()-then<300:sleep(.1)
                if observed is None:observed=perf_counter()-then
                verify(obj["state"]=="done")
                matrix=obj["value"]
                verify(matrix.pop("checksum")==digest(matrix) and len(matrix["windows"])==9 and
                       all(len(w["trials"])==21 for w in matrix["windows"]))
                proofs=[svc.compare(k) for k in ids]
                verify(all(p["passed"] and not p["recovered"] for p in proofs))
                output=dict(mode="simulated-clock-mixed-ASGI",publicNetwork=False,live=False,forwardHours=0,
                            sourceHash=digest(bars),python=platform.python_version(),system=platform.system(),
                            begin=start,end=end,users=1,accounts=12,hours=24,overlapTicks=overlapping,
                            backgroundCases=189,backgroundResult=digest(matrix),observedBy=round(observed,3),
                            tick=stats(tick),status=stats(reads),account=stats(detail),
                            totals={k:sum(p[k] for p in proofs) for k in ("bars","events","fills","recovered")},
                            verified=len(proofs),passed=overlapping>=1 and max(tick)<45)
                print(json.dumps(output,ensure_ascii=False),flush=True)
                return output


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data",type=Path,default=ROOT/"data")
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--end",type=int,default=1797033600000,help="UTC Unix milliseconds, exclusive")
    args=parser.parse_args()
    if args.out.exists():
        raise ValueError("请选择新的输出路径")
    result=exercise(args.data,args.end)
    args.out.parent.mkdir(parents=True,exist_ok=True)
    with args.out.open("x",encoding="utf8") as output:
        json.dump(result,output)
    verify(result["passed"])


if __name__=="__main__":
    main()
