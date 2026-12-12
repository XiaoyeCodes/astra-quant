"""Compare the legacy V2 archive with fresh Bitget V3 hourly responses, read-only."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"bridge"))
from app.studio.market import SYMBOLS,HOUR,Market,PublicFeed,validate,atomic,boundary,digest,now_ms


def compare(m,sym):
    path=m.root/"candles"/f"{sym}_1h.json"
    legacy=validate(json.loads(path.read_text(encoding="utf-8")),boundary())
    if not legacy or not m.path(sym).is_file():
        raise ValueError(f"{sym} 需要原始和工作台两份独立历史")
    updated={x.t:x for x in m.read(sym)}
    start=legacy[0].t
    end=legacy[-1].t+HOUR
    if [updated.get(b.t) for b in legacy]!=legacy:
        raise ValueError(f"{sym} 本地两份历史不一致")
    # Include one adjacent candle before and after the original cache where available.
    a=start-HOUR if start-HOUR in updated else start
    z=end+HOUR if end in updated else end
    new=m.feed.segment(sym,a,z)
    local=[updated[x.t] for x in new]
    totals={n:sum(x[j]!=y[j] for x,y in zip(new,local)) for j,n in enumerate(("ts","open","high","low","close","volume"))}
    changes=[dict(t=x.t,local=list(y),v3=list(x)) for x,y in zip(new,local) if x!=y]
    result=dict(legacyCount=len(legacy),compared=len(new),start=a,end=z,delta=totals,
                legacyHash=digest(legacy),v3Hash=digest(new),localHash=digest(local),
                maxVolumeDiff=max(abs(x.v-y.v) for x,y in zip(new,local)),examples=changes[:4])
    print(sym,"checked",len(new),"differences",totals,flush=True)
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data",type=Path,default=ROOT/"data")
    p.add_argument("--out",type=Path,default=ROOT/"artifacts"/"history-comparison.json")
    a=p.parse_args()
    m=Market(a.data,PublicFeed(os.environ.get("BITGET_PROXY","")))
    t0=time.monotonic()
    with ThreadPoolExecutor(max_workers=3) as pool:
        results=dict(zip(SYMBOLS,pool.map(lambda s:compare(m,s),SYMBOLS)))
    ok=all(d["v3Hash"]==d["localHash"] for d in results.values())
    atomic(a.out,dict(matched=ok,ts=now_ms(),seconds=round(time.monotonic()-t0,2),results=results))
    if not ok:
        raise SystemExit("存在字段差异，请检查对比文件。源行情未改动。")


if __name__=="__main__":
    main()
