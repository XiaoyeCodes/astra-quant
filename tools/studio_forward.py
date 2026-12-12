"""Bounded public-feed acceptance test. No private API, no user's database or notifications."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"bridge"))
from app.studio.api import Runtime
from app.studio import depth
from app.studio.market import Market, SYMBOLS, HOUR, atomic, digest, now_ms
from app.studio.research import simulate
from app.studio.strategies import checked


def iso(ts):
    return datetime.fromtimestamp(ts/1000,timezone.utc).isoformat()


async def monitor(root,periods,target):
    rt=Runtime(root)
    rt.auto=True
    rt.ai=False
    await rt.start()
    evidence={"mode":"public-paper-test","steps":[],"passed":False}
    try:
        await asyncio.to_thread(rt._sync,45)
        c=checked({})
        key=rt.service.create("paper",c,"临时前向验收",key="forward")
        d=rt.service.db.read(key)
        start=d["start"]
        evidence.update(start=start,created=d["created"],config=c,rules=d["rules"])
        due=start+periods*HOUR
        atomic(target,evidence)
        print("started",iso(d["created"]),"bar start",iso(start),"finish after",iso(due),flush=True)
        deadline=time.monotonic()+periods*3600+780
        for i in range(1,periods+1):
            while True:
                if time.monotonic()>deadline or now_ms()>start+i*HOUR+720_000:
                    raise RuntimeError("公开收盘超时，保留失败证据 "+str(rt.error))
                meta=rt.service.db.read(key)
                if meta["state"]["bars"]>=i:
                    break
                await asyncio.sleep(15)
            d,rows,events=rt.service.db.snapshot(key)
            if d["state"]["bars"]!=i or d.get("recovered") or d["state"]["last"]!=start+i*HOUR:
                raise RuntimeError("存在缺口或不连续处理")
            check=rt.service.verify(key)
            point=dict(boundary=start+i*HOUR,observed=d["changed"],events=check["events"],
                       pending=check["pending"],fills=check["fills"],equity=rows[-1]["equity"],
                       chain=check["checksum"],deltaSeconds=(d["changed"]-start-i*HOUR)/1000)
            evidence["steps"].append(point)
            atomic(target,evidence)
            print("closed",iso(point["boundary"]),point,flush=True)
            if i==1 and i<periods:
                # The next receipt must come from the reopened SQLite database.
                await rt.stop()
                rt=Runtime(root)
                rt.auto=True
                rt.ai=False
                await rt.start()
                if rt.service.verify(key)!=check:
                    raise RuntimeError("重启校验失败")
                evidence["restarted"]=True
        # A bar becomes durable before optional public book measurement. Finish that work first.
        await rt.stop()
        quotes=depth.summary(rt.service.db,key,events,d["revision"],True)
        evidence["depth"]=quotes
        x=rt.service.market.data(c["symbols"],1)
        a=(start-x[SYMBOLS[0]][0].t)//HOUR
        expected=simulate(c,x,d["rules"],a,a+periods,name=key)
        def trading(seq):
            # Forward uses the activation mark for its *passive benchmark*. Offline uses first open.
            return [{k:v for k,v in r.items() if k!="benchmark"} for r in seq]
        parity=dict(events=expected.events==events,samples=trading(rows)==trading(expected.rows),
                    state=expected.engine.state==d["state"])
        evidence.update(parity=parity,events=events,rows=rows,compare=rt.service.compare(key),
                        timing=check["timing"],version=d["version"],
                        inputHash=digest({s:v[a-168:a+periods] for s,v in x.items()}))
        if not all(parity.values()) or check["timing"]["timely"]!=periods:
            raise RuntimeError("前向模拟和回测存在差异 "+str(parity))
        evidence["passed"]=True
        print("verified",parity,"book samples",quotes["valid"],"price comparisons",quotes["comparable"],flush=True)
    except BaseException as exc:
        evidence["error"]=type(exc).__name__+" "+str(exc)[:180]
        raise
    finally:
        atomic(target,evidence)
        await rt.stop()


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--periods",type=int,default=2,choices=range(1,25))
    p.add_argument("--cache",type=Path,default=ROOT/"data"/"studio"/"market")
    p.add_argument("--out",type=Path,default=ROOT/"artifacts"/"studio-forward.json")
    args=p.parse_args()
    if args.out.exists():
        raise ValueError("测试证据文件已存在，请指定新的 --out")
    with tempfile.TemporaryDirectory(prefix="astra-forward-") as folder:
        market=Market(folder)
        market.folder.mkdir(parents=True)
        for s in SYMBOLS:
            file=args.cache/f"{s}.json"
            if file.is_file():
                shutil.copyfile(file,market.path(s))
        asyncio.run(monitor(Path(folder),args.periods,args.out))


if __name__=="__main__":
    main()
