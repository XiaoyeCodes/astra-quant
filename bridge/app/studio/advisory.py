"""Immutable observation-only AI decisions. No execution or position functions."""
from __future__ import annotations

import json
import statistics

from .. import llm, regime
from .market import HOUR, boundary, digest, encode, now_ms
from .strategies import CATALOG

BTC = "BTCUSDT"


def radar(market):
    try:
        bars = market.read(BTC)
        if len(bars)<200:
            return None
        sample=bars[-200:]
        result=regime.analyse(sample)
    except (ValueError,ArithmeticError,OSError):
        return None
    return dict(result,asOf=sample[-1].t+HOUR,current=sample[-1].t+HOUR==boundary())


async def observe(service):
    data=service.market.read(BTC)[-200:]
    rule=radar(service.market)
    if not rule or not rule["current"] or data[-1].t+HOUR!=rule["asOf"]:
        raise ValueError("需要最新 200 根已收盘 BTC 小时线")
    choices=[{"id":k,"label":v["label"],"summary":v["thesis"]} for k,v in CATALOG.items()]
    choices.append({"id":"idle","label":"观望","summary":"暂不参与"})
    prompt=llm.build_prompt("BTC/USDT",data,rule["metrics"],choices)
    stamp=rule["asOf"]
    key=digest([BTC,stamp])[:20]
    with service.db.transaction() as db:
        if db.execute("SELECT 1 FROM forecasts WHERE id=?",(key,)).fetchone():
            raise ValueError("这个小时已记录，避免同一根线重复计分")
    answer=await llm.judge("BTC/USDT",data,rule["metrics"],choices)
    ts=now_ms()
    # Score the next 24 *complete* hourly intervals after prediction, never a historical entry.
    entry=(ts//HOUR+1)*HOUR
    body=dict(input={"system":llm.SYSTEM,"prompt":prompt,"hash":digest(data)},created=ts,entry=entry,
              target=entry+24*HOUR,baseline=rule["regime"],answer=answer)
    with service.db.transaction(True) as db:
        db.execute("INSERT INTO forecasts(id,sym,ts,body) VALUES(?,?,?,?)",(key,BTC,stamp,encode(body)))
    return key


def score(service):
    with service.db.transaction() as db:
        pending=list(db.execute("SELECT id,body FROM forecasts WHERE result IS NULL"))
    if not pending:
        return
    rows={b.t:b for b in service.market.read(BTC)}
    with service.db.transaction(True) as db:
        for record in pending:
            d=json.loads(record["body"])
            if d["target"]-HOUR not in rows or d["entry"] not in rows:
                continue
            entry,close=rows[d["entry"]].o,rows[d["target"]-HOUR].c
            ret=close/entry-1
            # Same cost model for both long-or-cash hypotheses. Independent, possibly overlapping trials.
            net=close*(1-.0005)*(1-.001)/(entry*(1+.0005)*(1+.001))-1
            ai,base=d["answer"]["regime"],d["baseline"]
            outcome=dict(start=entry,close=close,change=ret,
                         aiNet=net if ai=="up" else 0.,ruleNet=net if base=="up" else 0.,
                         correct=(ret>0 if ai=="up" else ret<0) if ai in ("up","down") else None)
            db.execute("UPDATE forecasts SET result=? WHERE id=? AND result IS NULL",
                       (encode(outcome),record["id"]))


def summary(db):
    with db.transaction() as conn:
        rows=list(conn.execute("SELECT * FROM forecasts ORDER BY ts DESC LIMIT 500"))
    data=[]
    for row in rows:
        doc=json.loads(row["body"])
        doc.pop("input",None)
        data.append(dict(id=row["id"],ts=row["ts"],**doc,
                         result=json.loads(row["result"]) if row["result"] else None))
    scored=[d["result"] for d in data if d["result"]]
    directions=[r["correct"] for r in scored if r["correct"] is not None]
    return dict(recent=data[:20],count=len(data),scored=len(scored),
                tokens=sum(d["answer"].get("tokens") or 0 for d in data),
                directional=len(directions),accuracy=statistics.fmean(directions) if directions else None,
                delta=statistics.fmean(r["aiNet"]-r["ruleNet"] for r in scored) if scored else None)
