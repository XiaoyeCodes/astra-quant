"""Immutable observation-only AI decisions. No execution or position functions."""
from __future__ import annotations

import asyncio
import json
import statistics

from .. import llm, regime
from .ledger import IntegrityError
from . import openai_advisor
from .market import HOUR, SYMBOLS, boundary, digest, encode, now_ms
from .strategies import CATALOG

BTC = "BTCUSDT"


def _sealed(key,stamp,body,link=None):
    return encode(dict(body,checksum=digest([key,BTC,stamp,link,body])))


def _read(row):
    try:
        key,stamp=row["id"],row["ts"]
        if row["sym"]!=BTC or key!=digest([BTC,stamp])[:20]:
            raise ValueError
        doc=json.loads(row["body"])
        checksum=doc.pop("checksum")
        if checksum!=digest([key,BTC,stamp,None,doc]):
            raise ValueError
        result=None
        if row["result"] is not None:
            result=json.loads(row["result"])
            if result.pop("checksum")!=digest([key,BTC,stamp,checksum,result]):
                raise ValueError
        return doc,checksum,result
    except (ValueError,TypeError,KeyError,AttributeError,RecursionError) as exc:
        raise IntegrityError("AI 观察记录校验失败，请检查备份") from exc


def verify(db):
    with db.transaction() as conn:
        for row in conn.execute("SELECT * FROM forecasts"):
            _read(row)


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


def recorded(db, stamp):
    with db.transaction() as conn:
        return conn.execute("SELECT 1 FROM forecasts WHERE id=?",(digest([BTC,stamp])[:20],)).fetchone() is not None


def store_openai(service, body):
    """Only called for locally produced observations. No HTTP endpoint accepts an answer."""
    btc_only=body["method"]==openai_advisor.BTC_METHOD
    data=openai_advisor.hourly(service.market,btc_only=btc_only)
    stamp=data[BTC][-1].t+HOUR
    key=digest([BTC,stamp])[:20]
    if (body["input"]["hash"]!=digest(data[BTC]) or body["input"]["marketsHash"]!=digest(data)
            or not stamp<=body["created"]<=now_ms() or body["created"]>=stamp+HOUR
            or body["entry"]!=stamp+HOUR or body["target"]!=stamp+25*HOUR
            or body["method"] not in ("btc-next-24h-v1", openai_advisor.BTC_METHOD)
            or body["input"]["system"]!=(openai_advisor.BTC_SYSTEM if btc_only else openai_advisor.SYSTEM)
            or (btc_only and body["answer"]["strategy"] not in openai_advisor.BTC_CHOICES)):
        raise ValueError("模型请求期间行情有变化或已跨小时，跳过本次观察")
    with service.db.transaction(True) as db:
        if stamp!=boundary() or now_ms()//HOUR*HOUR!=stamp:
            raise ValueError("模型请求期间已跨收盘，当前判断已过期")
        inserted=db.execute("INSERT OR IGNORE INTO forecasts(id,sym,ts,body) VALUES(?,?,?,?)",
                            (key,BTC,stamp,_sealed(key,stamp,body))).rowcount
        if not inserted:
            raise ValueError("这个小时已有观察，跳过重复记录")
    return key


async def observe_openai(service, hub, *, btc_only=False):
    stamp=boundary()
    if now_ms()//HOUR*HOUR!=stamp or recorded(service.db,stamp):
        raise ValueError("正在等待新收盘，或本小时已有观察")
    bars=await asyncio.to_thread(openai_advisor.hourly,service.market,btc_only=btc_only)
    quotes=None
    if not btc_only:
        # Fresh quotes are supplementary. BTC guard uses closed prices exclusively.
        for i in range(13):
            quotes={s:hub.snapshot(s) for s in SYMBOLS}
            if all(q["status"] in ("ok","disabled") for q in quotes.values()) or i==12:
                break
            await asyncio.sleep(.4)
    if stamp!=boundary() or now_ms()//HOUR*HOUR!=stamp or recorded(service.db,stamp):
        raise ValueError("观察窗口已变化，请等待新收盘")
    result=await openai_advisor.classify(bars,quotes,btc_only=btc_only)
    return await asyncio.to_thread(store_openai,service,result)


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
    if stamp!=boundary() or data!=service.market.read(BTC)[-200:]:
        raise ValueError("请求期间已跨收盘或行情发生变化，请使用最新数据")
    tokens=answer.get("tokens")
    if tokens is not None and (type(tokens) is not int or not 0<=tokens<1_000_000_000):
        answer["tokens"]=None
    if not isinstance(answer.get("model"),str):
        answer["model"]="未返回模型标识"
    answer["model"]=answer["model"][:120]
    # Score the next 24 *complete* hourly intervals after prediction, never a historical entry.
    entry=(ts//HOUR+1)*HOUR
    body=dict(input={"system":llm.SYSTEM,"prompt":prompt,"hash":digest(data)},created=ts,entry=entry,
              target=entry+24*HOUR,baseline=rule["regime"],answer=answer,
              method="btc-next-24h-v1",feeBps=10,slipBps=5)
    with service.db.transaction(True) as db:
        inserted=db.execute("INSERT OR IGNORE INTO forecasts(id,sym,ts,body) VALUES(?,?,?,?)",
                            (key,BTC,stamp,_sealed(key,stamp,body))).rowcount
        if not inserted:
            raise ValueError("这个小时已记录，避免重复计分")
    return key


def score(service):
    with service.db.transaction() as db:
        pending=list(db.execute("SELECT * FROM forecasts WHERE result IS NULL"))
    if not pending:
        return
    rows={b.t:b for b in service.market.read(BTC)}
    with service.db.transaction(True) as db:
        for record in pending:
            try:
                d,checksum,_=_read(record)
            except IntegrityError:
                continue
            btc_only=d["method"]==openai_advisor.BTC_METHOD
            if d["target"]>boundary() or d["method"] not in ("btc-next-24h-v1", openai_advisor.BTC_METHOD):
                continue
            count=openai_advisor.BTC_BARS if btc_only else 200
            history=[rows.get(t) for t in range(record["ts"]-count*HOUR,record["ts"],HOUR)]
            future=[rows.get(t) for t in range(d["entry"],d["target"],HOUR)]
            if digest(history)!=d["input"]["hash"] or len(future)!=24 or None in future:
                continue
            if btc_only:
                if digest({BTC:history})!=d["input"].get("marketsHash"):
                    continue
            elif "marketsHash" in d["input"]:
                try:
                    inputs=service.market.data(SYMBOLS,1,start=record["ts"]-200*HOUR,end=record["ts"])
                except (ValueError,OSError):
                    continue
                if digest(inputs)!=d["input"]["marketsHash"]:
                    continue
            entry,close=rows[d["entry"]].o,rows[d["target"]-HOUR].c
            ret=close/entry-1
            # Same cost model for both long-or-cash hypotheses. Independent, possibly overlapping trials.
            fee,slip=d["feeBps"]/10000,d["slipBps"]/10000
            net=close*(1-slip)*(1-fee)/(entry*(1+slip)*(1+fee))-1
            ai,base=d["answer"]["regime"],d["baseline"]
            outcome=dict(start=entry,close=close,change=ret,marketHash=digest(future),scoredAt=now_ms(),
                         aiNet=net if ai=="up" else 0.,ruleNet=net if base=="up" else 0.,
                         correct=(ret>0 if ai=="up" else ret<0) if ai in ("up","down") else None)
            db.execute("UPDATE forecasts SET result=? WHERE id=? AND body=? AND result IS NULL",
                       (_sealed(record["id"],record["ts"],outcome,checksum),record["id"],record["body"]))


def summary(db):
    with db.transaction() as conn:
        rows=list(conn.execute("SELECT * FROM forecasts ORDER BY ts DESC LIMIT 500"))
    data=[]
    invalid=0
    for row in rows:
        try:
            doc,_,result=_read(row)
        except IntegrityError:
            invalid+=1
            continue
        doc.pop("input",None)
        data.append(dict(id=row["id"],ts=row["ts"],**doc,result=result))
    scored=[d["result"] for d in data if d["result"]]
    disjoint=[]
    end=0
    for d in reversed(data):
        if d["result"] and d["entry"]>=end:
            disjoint.append(d["result"]["aiNet"]-d["result"]["ruleNet"])
            end=d["target"]
    directions=[r["correct"] for r in scored if r["correct"] is not None]
    return dict(recent=data[:20],count=len(data),scored=len(scored),
                invalid=invalid,overdue=sum(not d["result"] and d["target"]<=boundary() for d in data),
                nonOverlapping=len(disjoint),separateDelta=statistics.fmean(disjoint) if disjoint else None,
                tokens=sum(d["answer"].get("tokens") or 0 for d in data),
                directional=len(directions),accuracy=statistics.fmean(directions) if directions else None,
                delta=statistics.fmean(r["aiNet"]-r["ruleNet"] for r in scored) if scored else None)
