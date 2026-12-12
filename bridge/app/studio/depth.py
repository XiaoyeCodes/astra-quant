"""Independent public depth evidence. Never used for decisions, reservations or fills."""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json
import math

from .ledger import IntegrityError, safe_id
from .market import DataError, SYMBOLS, digest, encode, now_ms

LEVELS=20
# A late measurement can describe a different market. Report it as unavailable.
CAPTURE_MS=180_000
AGE_MS=10_000


def _levels(raw,ascending):
    if not isinstance(raw,list) or not 1<=len(raw)<=LEVELS:
        raise DataError("深度档位不完整")
    out=[]
    for row in raw:
        if not isinstance(row,list) or len(row)!=2 or any(isinstance(v,bool) for v in row):
            raise DataError("深度档位字段异常")
        price,qty=map(float,row)
        if (not math.isfinite(price) or not 1e-10<=price<1e15 or not math.isfinite(qty)
                or not 0<qty<1e18 or out and (price<=out[-1][0] if ascending else price>=out[-1][0])):
            raise DataError("深度数量或顺序异常")
        out.append([price,qty])
    return out


def observe(feed,symbol):
    """One short public request per symbol, shared by independent simulation accounts."""
    if symbol not in SYMBOLS:
        raise DataError("标的未开放")
    started=now_ms()
    try:
        d=feed.get("orderbook",symbol=symbol,limit=LEVELS)
        received=now_ms()
        ts=int(d["ts"])
        if str(ts)!=str(d["ts"]) or ts<=0:
            raise DataError("时间戳无效")
        ask,bid=_levels(d["a"],True),_levels(d["b"],False)
        if bid[0][0]>=ask[0][0]:
            raise DataError("买卖价交叉")
        if received<started or not -3000<=received-ts<=AGE_MS:
            return dict(status="stale",received=received,started=started,ts=ts)
        return dict(status="ok",received=received,started=started,ts=ts,bids=bid,asks=ask)
    except (KeyError,TypeError,ValueError,OSError,OverflowError,AttributeError):
        return dict(status="unavailable",received=now_ms(),started=started)


def _orders(d):
    st=d["state"]
    group=defaultdict(list)
    if d["mode"]!="paper" or d.get("archived"):
        return group
    for o in st["pending"]:
        if not o["emergency"] and o["due"]==st["last"]:
            group[o["symbol"]].append(o)
    return group


def capture(service,keys):
    """Optional post-commit work. A missing snapshot is never replaced by a later quote."""
    if not keys:
        return 0
    batches=[]
    for key in set(keys):
        d=service.db.read(key)
        for symbol,orders in _orders(d).items():
            batches.append((d["id"],d["revision"],d["state"]["last"],symbol,orders))
    if not batches:
        return 0
    current=now_ms()
    symbols=sorted({s for _,_,ts,s,_ in batches if 0<=current-ts<=CAPTURE_MS})
    with ThreadPoolExecutor(max_workers=3) as pool:
        snapshots=dict(zip(symbols,pool.map(lambda s:observe(service.market.feed,s),symbols)))
    count=0
    with service.db.transaction(True) as db:
        for key,rev,due,s,orders in batches:
            # A user may have paused, archived or superseded the request in flight.
            if service.db._read(db,key)["revision"]!=rev:
                continue
            q=snapshots.get(s,dict(status="late",received=current,started=current))
            if q["status"]=="ok" and (q["ts"]<due or not 0<=q["received"]-due<=CAPTURE_MS):
                q=dict(status="late",received=q["received"],started=q["started"],ts=q["ts"])
            record=dict(revision=rev,run=key,due=due,symbol=s,orders=orders,snapshot=q)
            inserted=db.execute("INSERT OR IGNORE INTO depth_samples VALUES(?,?,?,?,?)",
                                (key,due,s,encode(record),digest(record))).rowcount
            count+=inserted
    return count


def _decode(row):
    try:
        doc=json.loads(row["body"])
        if (digest(doc)!=row["checksum"] or doc["run"]!=row["run"] or doc["symbol"]!=row["symbol"]
                or doc["due"]!=row["due"] or doc["symbol"] not in SYMBOLS):
            raise ValueError
        return doc
    except (KeyError,TypeError,ValueError,RecursionError) as exc:
        raise IntegrityError("公开盘口记录校验失败，请核对备份") from exc


def verify(ledger):
    with ledger.transaction() as db:
        for row in db.execute("SELECT * FROM depth_samples"):
            _decode(row)


def _walk(levels,qty):
    """Consume at most the observed quantity. Never extrapolate an empty price level."""
    result=[]
    remaining=qty
    for level in levels:
        taken=min(remaining,level[1])
        if taken>0:
            result.append([level[0],taken])
            remaining-=taken
            level[1]-=taken
        if not remaining:
            break
    return result


def _dec(v):
    return Decimal(str(v))


def _price(lots,amount):
    need,notional=amount,Decimal(0)
    for px,qty in lots:
        take=min(qty,need)
        need-=take
        notional+=px*take
    return float(notional/amount) if not need and amount>0 else None


def estimate(record,order_events,fills):
    q=record["snapshot"]
    valid=q["status"]=="ok"
    levels={}
    if valid:
        for side,name in (("buy","asks"),("sell","bids")):
            levels[side]=[[_dec(px),_dec(n)] for px,n in q[name]]
        ask,bid=q["asks"][0][0],q["bids"][0][0]
    result=[]
    for o in sorted(record["orders"],key=lambda e:e["oid"]):
        original=order_events.get(o["oid"])
        if (not original or any(original[k]!=v for k,v in o.items()) or o["symbol"]!=record["symbol"]
                or o["due"]!=record["due"] or o["emergency"]):
            raise IntegrityError("盘口记录无法关联到历史委托")
        fill=fills.get(o["oid"])
        s=o["side"]
        row=dict(oid=o["oid"],book=o["book"],symbol=o["symbol"],side=s,due=o["due"],qty=o["qty"],
                 status=q["status"],received=q["received"],venue=q.get("ts"),
                 simulated=fill["price"] if fill else None,filledQty=fill["qty"] if fill else None)
        if valid:
            requested=_dec(o["qty"])
            lots=_walk(levels[s],requested)
            available=sum((v for px,v in lots),start=Decimal(0))
            same=_dec(fill["qty"]) if fill else requested
            px=_price(lots,same)
            row.update(available=float(available),ratio=float(available/requested),
                       spreadBps=(ask-bid)*20000/(ask+bid),observed=px)
            if fill and px is not None:
                row["adverseBps"]=(px/fill["price"]-1)*10000*(1 if s=="buy" else -1)
        result.append(row)
    return result


def summary(ledger,key,events,revision,full=False):
    with ledger.transaction() as db:
        records=[_decode(row) for row in db.execute(
            "SELECT * FROM depth_samples WHERE run=? ORDER BY due,symbol",(safe_id(key),))]
    orders={e["oid"]:e for e in events if e["kind"]=="order"}
    fills={e["oid"]:e for e in events if e["kind"]=="fill"}
    rows=[]
    for record in records:
        if record["revision"]<=revision:
            rows.extend(estimate(record,orders,fills))
    valid=[x for x in rows if x["status"]=="ok"]
    deltas=[r["adverseBps"] for r in valid if "adverseBps" in r]
    body=dict(count=len(rows),valid=len(valid),comparable=len(deltas),thin=sum(x["ratio"]<1 for x in valid),
              averageBps=math.fsum(deltas)/len(deltas) if deltas else None,
              rows=rows if full else list(reversed(rows[-20:])))
    if full:
        body["sources"]=[r for r in records if r["revision"]<=revision]
    return body
