"""Replay a frozen account from scratch using only recorded user controls and visible bar prefixes."""
from __future__ import annotations

from .engine import SUPPORTED_ENGINES, Portfolio
from .ledger import IntegrityError
from .market import HOUR, digest, DataError
from .research import buy_hold
from .strategies import warmup


def span_hash(data,start,stop):
    return digest({s:bars[start:stop] for s,bars in data.items()})


def archive(engine,at):
    """Seal simulated positions without fabricating trades. Keep the state for valuation."""
    engine.events=[]
    if at is not None:
        engine.clock=max(engine.clock,at)
    engine.cancel("归档撤销未成交模拟单")
    if any(b["positions"] for b in engine.state["books"].values()):
        engine.emit("sealed","带仓封存，仅停止模拟，不视为清仓或成交")
    return engine.events


def compare(doc,recorded,events,evidence,data):
    if doc["version"] not in SUPPORTED_ENGINES or "commands" not in doc:
        raise ValueError("此账户未记录可复跑的操作时间线，请用原版本核验账本")
    c=doc["config"]
    period=c["hours"]*HOUR
    sym=doc["benchmark"]
    series=data[sym]
    start=(doc["start"]-series[0].t)//period
    n=warmup(c)-1
    stop=start+len(recorded)
    paper=doc["mode"]=="paper"
    finish=stop if paper else (doc["end"]-series[0].t)//period
    if start<n or stop>finish or finish>len(series):
        raise DataError("核验所需的历史行情不完整")
    if span_hash(data,start-n,finish)!=doc["observedHash" if paper else "historyHash"]:
        raise DataError("核验所需的历史行情已变化，请核对备份")
    base=series[start-1].c if paper else series[start].o
    if base!=doc["base"]:
        raise IntegrityError("账户基准起价有变化")
    p=Portfolio(c,doc["rules"],doc["id"],version=doc["version"])
    p.state["last"]=doc["start"]
    p.state["prices"]={s:v[start-1].c for s,v in data.items()}
    offset=0
    cmd=0
    archived=False

    def check(batch):
        nonlocal offset
        for event in batch:
            if offset>=len(events) or event!=events[offset]:
                raise IntegrityError(f"事件 {offset+1} 不一致，请检查人工动作与委托流水")
            offset+=1

    for j in range(len(recorded)+1):
        while cmd<len(doc["commands"]) and doc["commands"][cmd]["after"]==j:
            action=doc["commands"][cmd]
            if archived:
                raise IntegrityError("封存后仍存在操作")
            if action["name"] in ("archive","seal"):
                check(archive(p,action["at"]))
                archived=True
            else:
                check(p.control(action["name"],action["book"],action["at"]))
            cmd+=1
        if j==len(recorded):
            break
        if archived:
            raise IntegrityError("封存后仍存在收盘记录")
        i=start+j
        prefix={s:v[i-n:i+1] for s,v in data.items()}
        row,batch=p.step(prefix,n)
        row["benchmark"]=c["capital"]*(1+buy_hold(series[i].c,base,c))
        check(batch)
        if row!=recorded[j]:
            raise IntegrityError(f"第 {j+1} 根的资金、分账权益或持仓市值不一致")
    if (offset!=len(events) or cmd!=len(doc["commands"]) or p.state!=doc["state"]
            or archived!=doc.get("archived",False) or span_hash(data,stop-n,stop)!=doc["tail"]):
        raise IntegrityError("账户末态、操作记录、行情尾部或委托数量不符")
    return dict(id=doc["id"],passed=True,version=doc["version"],revision=doc["revision"],
                controls=cmd,events=offset,fills=evidence["fills"],bars=len(recorded),
                recovered=doc.get("recovered",0),checksum=evidence["checksum"],
                stateHash=digest(p.state),eventsHash=digest(events),samplesHash=digest(recorded))
