"""Recompute bounded local forward receipts from frozen public bars. Never accesses an account."""
from __future__ import annotations

import argparse
import json
import math
import re
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"bridge"))
from app.studio import depth
from app.studio.engine import LEGACY_ENGINE, SUPPORTED_ENGINES, Portfolio
from app.studio.instance import Lease
from app.studio.ledger import packed_hash, reconcile
from app.studio.market import HOUR, SYMBOLS, Market, digest, encode, validate, validate_rule
from app.studio.research import buy_hold
from app.studio.strategies import checked,warmup


def require(ok,note):
    if not ok:
        raise ValueError(note)


def check_depth(doc,planned,events):
    orders={e["oid"]:e for e in events if e["kind"]=="order"}
    fills={e["oid"]:e for e in events if e["kind"]=="fill"}
    observed=[]
    seen=set()
    for record in doc["sources"]:
        symbol,due=record["symbol"],record["due"]
        key=(due,symbol)
        require(key in planned and key not in seen,"盘口与在途委托错位")
        seen.add(key)
        revision,batch=planned[key]
        require(record["run"]=="forward" and revision==record["revision"]
                and batch==record["orders"],"盘口订单明细不匹配")
        q=record["snapshot"]
        require(q["status"] in ("ok","late","stale","unavailable"),"盘口状态异常")
        if q["status"]=="ok":
            a=depth._levels(q["asks"],True)
            b=depth._levels(q["bids"],False)
            require(b[0][0]<a[0][0] and due<=q["ts"] and due<=q["started"]<=q["received"]
                    and q["received"]<=due+depth.CAPTURE_MS
                    and -3000<=q["received"]-q["ts"]<=depth.AGE_MS,"盘口价差或时效异常")
        observed.extend(depth.estimate(record,orders,fills))
    valid=[item for item in observed if item["status"]=="ok"]
    deltas=[item["adverseBps"] for item in valid if "adverseBps" in item]
    summary=dict(count=len(observed),valid=len(valid),comparable=len(deltas),
                 thin=sum(x["ratio"]<1 for x in valid),
                 averageBps=math.fsum(deltas)/len(deltas) if deltas else None)
    require(doc["rows"]==observed and all(doc[k]==v for k,v in summary.items()),"可比价格或盘口统计不同")
    return dict(**summary,missingSnapshots=len(set(planned)-seen))


def check(doc,source):
    """No wall-clock substitution. Verify the contents, not the origin, of the supplied receipt."""
    require(doc["mode"]=="public-paper-test" and doc.get("passed") is True,"需要已结束的公开前向验收记录")
    # The first bounded 2.0 recorder did not yet write a version field.
    version=doc.get("version",LEGACY_ENGINE)
    require(version in SUPPORTED_ENGINES,"引擎版本不同")
    c=checked(doc["config"])
    require(c["hours"]==1 and c["symbols"]==list(SYMBOLS),"当前复核工具仅支持默认三币小时线")
    rules={s:validate_rule(doc["rules"][s]) for s in SYMBOLS}
    start=doc["start"]
    n=len(doc["steps"])
    require(1<=n<=24 and start%HOUR==0 and start<=doc["created"]<start+HOUR+15000,"启动时间异常")
    require(n==1 or doc.get("restarted") is True,"缺少重启记录")
    pre=warmup(c)-1
    end=start+n*HOUR
    series={s:[bar for bar in source[s] if start-pre*HOUR<=bar.t<end] for s in SYMBOLS}
    require(all(len(v)==pre+n for v in series.values()),"缺少公开行情或预热期")
    require(doc.get("inputHash")==digest(series),"数据摘要与验收记录不一致")
    p=Portfolio(c,rules,"forward",version=version)
    p.state["last"]=start
    p.state["prices"]={s:v[pre-1].c for s,v in series.items()}
    base=series[SYMBOLS[0]][pre-1].c
    events,rows,planned=[],[],{}
    last_chain=None
    for j,step in enumerate(doc["steps"]):
        boundary=start+(j+1)*HOUR
        lag=step["observed"]-boundary
        require(step["boundary"]==boundary and 0<=lag<=900000
                and step["deltaSeconds"]==lag/1000,"入账时间异常")
        visible={s:v[j:pre+j+1] for s,v in series.items()}
        row,batch=p.step(visible,pre)
        row["benchmark"]=c["capital"]*(1+buy_hold(visible[SYMBOLS[0]][-1].c,base,c))
        rows.append(row)
        events.extend(batch)
        proof=reconcile(p.state,events)
        require(step["equity"]==row["equity"] and all(step[k]==proof[k] for k in
                ("events","pending","fills")),"每次入账的资金或委托统计不同")
        require(isinstance(step["chain"],str) and re.fullmatch("[0-9a-f]{64}",step["chain"]),
                "入账流水摘要格式不正确")
        if last_chain is not None:
            expected=digest([last_chain,"forward",j+2,step["observed"],"close",
                             packed_hash([encode(e) for e in batch]),packed_hash([encode(row)])])
            require(step["chain"]==expected,"两次入账之间的流水摘要不同")
        last_chain=step["chain"]
        for o in p.state["pending"]:
            if not o["emergency"] and o["due"]==boundary:
                planned.setdefault((boundary,o["symbol"]),(j+2,[]))[1].append(o)
    require(doc.get("events")==events and doc.get("rows")==rows,"成交或权益序列不匹配")
    require(all(doc["parity"].get(k) is True for k in ("state","samples","events")),"原实验未通过逐笔对照")
    if "compare" in doc:
        cmp=doc["compare"]
        require(cmp.get("version")==version and cmp["stateHash"]==digest(p.state) and cmp["eventsHash"]==digest(events)
                and cmp["samplesHash"]==digest(rows) and cmp["checksum"]==last_chain
                and cmp["bars"]==n and cmp["passed"] is True,"原始复跑摘要不一致")
    if "timing" in doc:
        times=doc["timing"]
        require(times["timely"]==n and not times["recovered"] and not times["delayed"]
                and times["maxLagMs"]==max(t["observed"]-t["boundary"] for t in doc["steps"]),
                "原始时间统计不一致")
    return dict(passed=True,engine=version,start=start,end=end,bars=n,events=len(events),
                fills=proof["fills"],equity=rows[-1]["equity"],eventsHash=digest(events),
                samplesHash=digest(rows),stateHash=digest(p.state),
                depth=check_depth(doc["depth"],planned,events) if "depth" in doc else None)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files",nargs="+",type=Path)
    parser.add_argument("--data",type=Path,default=ROOT/"data")
    parser.add_argument("--tape",type=Path,help="bounded public OHLCV JSON file to verify without a workspace")
    args=parser.parse_args()
    if args.tape:
        cached=json.loads(args.tape.read_text(encoding="utf-8"))
        source={s:validate(cached[s],2**62) for s in SYMBOLS}
    else:
        with Lease(args.data):
            source=Market(args.data).data(SYMBOLS)
    for path in args.files:
        doc=json.loads(path.read_text(encoding="utf-8"))
        print(path.name,encode(check(doc,source)),flush=True)


if __name__=="__main__":
    try:
        main()
    except (ValueError,KeyError,TypeError,OSError,RuntimeError,IndexError,ArithmeticError) as exc:
        raise SystemExit(f"未通过离线校验 · {type(exc).__name__} · {exc}") from exc
