"""Application boundary. Paper, historical replay, research and legacy accounts never share cash."""
from __future__ import annotations

import copy
from pathlib import Path
import secrets
import threading

from .engine import Portfolio, ENGINE, risk_lines
from .execution import reserved
from .ledger import Ledger, IntegrityError, Conflict, safe_id
from .market import HOUR, SYMBOLS, Market, DataError, boundary, digest, now_ms
from .metrics import performance, sampled
from .research import buy_hold, simulate, report, evaluation
from .strategies import checked, warmup


def _id():
    return secrets.token_hex(8)


def title(raw, fallback):
    if not isinstance(raw,str) or len(raw)>48 or any(ord(x)<32 for x in raw):
        raise ValueError("名称应为 1–48 个可见字符")
    return raw.strip() or fallback


def _range(c,series,begin,end):
    step = c["hours"]*HOUR
    sample = series[c["symbols"][0]]
    if not sample:
        raise DataError("没有可以回放的行情")
    first,last = sample[0].t, sample[-1].t+step
    for t in (begin,end):
        if t is not None and (type(t) is not int or t % step or not first<=t<=last):
            raise ValueError("请选择已有数据范围内的 UTC 整周期")
    a = (begin-first)//step if begin is not None else warmup(c)-1
    z = (end-first)//step if end is not None else len(sample)
    if a < warmup(c)-1 or z<=a:
        raise ValueError(f"起点前需至少 {warmup(c)-1} 根已收盘 K 线，结束时间须晚于起点")
    return a,z


def active(d):
    return not d.get("archived") and d["state"]["status"]!="stopped"


class Service:
    def __init__(self,root,market=None):
        self.root=Path(root)
        self.market=market or Market(root)
        self.db=Ledger(self.root / "studio" / "astra.sqlite3")
        self.lock=threading.RLock()
        self.problems={}
        self._recover()

    def _recover(self):
        for d in self.db.scan()[0]:
            if not active(d):
                continue
            try:
                self.verify(d["id"])
            except (ValueError, KeyError, OSError) as exc:
                self.problems[d["id"]]=str(exc)

    def verify(self,key):
        with self.lock:
            try:
                return self.db.verify(key)
            except IntegrityError as exc:
                self.problems[key]=str(exc)
                raise

    def _ready(self,key,revision=None):
        d=self.db.read(key)
        if revision is not None and (type(revision) is not int or d["revision"]!=revision):
            raise Conflict("账户已更新，请刷新再操作")
        # Verify before each write, including tampering since the last in-process check.
        if self.verify(key)["revision"]!=d["revision"]:
            raise Conflict("对账过程中账户已变化，请刷新")
        return d

    def _commit(self,d,rows,events,action):
        self.db.commit(d,rows,events,action)

    def _dataset(self,c):
        return self.market.data(c["symbols"],c["hours"])

    def study(self,raw,name="",begin=None,end=None,stress=False):
        c=checked(raw)
        name=title(name, "稳健性验证" if stress else "组合回测")
        data=self._dataset(c)
        a,z=_range(c,data,begin,end)
        key=_id()
        # Both inputs and the simulated instrument rules are frozen for this entire experiment.
        info=self.market.instruments()
        rules=info["rules"]
        # The database key is distinct from the deterministic study order namespace.
        r=simulate(c,data,rules,a,z)
        body=report(r,data,a,z)
        body.update(id=key,title=name,created=now_ms(),instrumentTime=info["ts"],events=r.events)
        if stress:
            body["evaluation"]=evaluation(c,data,rules,a,z)
        self.db.add_report(key,name,body,r.rows)
        return key

    def reproduce(self,key):
        """Repeat a saved experiment using its exact dates, strategy settings and precision snapshot."""
        saved=self.db.report(key)
        if saved.get("version")!=ENGINE:
            raise ValueError("请使用生成报告时的引擎版本")
        c=checked(saved["config"])
        data=self._dataset(c)
        a,z=_range(c,data,saved["start"],saved["end"])
        window={s:v[a-warmup(c)+1:z] for s,v in data.items()}
        if digest(window)!=saved["historyHash"]:
            raise DataError("原始行情校验值不同，无法复现此报告")
        trial=simulate(c,data,saved["rules"],a,z)
        rebuilt=report(trial,data,a,z)
        if "evaluation" in saved:
            rebuilt["evaluation"]=evaluation(c,data,saved["rules"],a,z)
        checks={k:digest(saved.get(k))==digest(v) for k,v in rebuilt.items()}
        checks["events"]=saved["events"]==trial.events
        if "samplesHash" in saved:
            checks["samples"]=self.db.full_curve(saved)==trial.rows
        if not all(checks.values()):
            raise IntegrityError("复现差异出现在 "+", ".join(k for k,v in checks.items() if not v))
        return {"id":key,"passed":True,"checks":checks,"bars":len(trial.rows),
                "events":len(trial.events),"fills":trial.metrics["trades"]}

    def create(self,mode,raw,name="",begin=None,end=None,key=None):
        if mode not in ("replay","paper"):
            raise ValueError("仅支持历史回放或公开行情模拟")
        key=safe_id(key or _id())
        if len(key)>20:
            raise ValueError("账户编号过长")
        c=checked(raw)
        title_=title(name,"历史回放" if mode=="replay" else "前向模拟")
        with self.lock:
            existing,quarantine=self.db.scan()
            if key in quarantine:
                raise Conflict("该账户快照已隔离，不能重复使用原编号")
            if any(d["id"]==key for d in existing):
                raise Conflict("重复的启动请求，请检查账户列表")
            if sum(active(d) for d in existing)>=12:
                raise ValueError("最多同时保留 12 个活动账户，请先归档旧回放")
            data=self._dataset(c)
            step=c["hours"]*HOUR
            sample=data[c["symbols"][0]]
            bm="BTCUSDT" if "BTCUSDT" in data else c["symbols"][0]
            info=self.market.instruments()
            if mode=="paper":
                if begin is not None or end is not None:
                    raise ValueError("前向模拟不能指定历史起点")
                last=boundary()//step*step
                if (not sample or sample[-1].t+step!=last or len(sample)<warmup(c)
                        or not info["ts"] or not 0<=now_ms()-info["ts"]<=24*HOUR):
                    raise DataError("公开行情或精度规则已过期，请先同步")
                # First decision uses the next closed bar. No historical fills at activation.
                start,limit=last,None
                a=len(sample)
                base=data[bm][-1].c
                hash_=None
            else:
                a,z=_range(c,data,begin,end)
                start,limit=sample[a].t,sample[z-1].t+step
                base=data[bm][a].o
                hash_=digest({s:v[a-warmup(c)+1:z] for s,v in data.items()})
            engine=Portfolio(c,info["rules"],key)
            engine.state["last"]=start
            engine.state["prices"]={s:v[a-1].c for s,v in data.items()}
            d=dict(id=key,mode=mode,name=title_,start=start,end=limit,created=now_ms(),version=ENGINE,
                   config=c,rules=info["rules"],instrumentTime=info["ts"],
                   benchmark=bm,base=base,historyHash=hash_, tail=self._tail(data,a,c),state=engine.state)
            self._commit(d,[],[],"create")
            return key

    @staticmethod
    def _tail(data,i,c):
        return digest({s:v[i-warmup(c)+1:i] for s,v in data.items()})

    def advance(self,key,count=None,revision=None,recover=False):
        with self.lock:
            d=self._ready(key,revision)
            if d.get("archived"):
                raise ValueError("账户已归档")
            c=d["config"]
            step=c["hours"]*HOUR
            data=self._dataset(c)
            sample=data[c["symbols"][0]]
            first=sample[0].t
            index=(d["state"]["last"]-first)//step
            if (not warmup(c)-1 <= index <= len(sample)
                    or self._tail(data,index,c)!=d["tail"]):
                raise DataError("预热行情发生变化或已缺失，已冻结。请核实原始文件")
            if d["mode"]=="paper":
                target=boundary()//step*step
                if sample[-1].t+step!=target:
                    raise DataError("未获得最新完整收盘，暂停推进")
                if len(sample)-index>1 and not recover:
                    raise DataError("存在断线缺口，需人工确认历史补算")
                if len(sample)-index>720:
                    raise DataError("缺失超过 720 个周期，请归档后新建模拟账户")
                info=self.market.instruments()
                if not info["ts"] or not 0<=now_ms()-info["ts"]<=24*HOUR:
                    raise DataError("交易规则已过期，请同步后重试")
                if any(info["rules"][s]!=d["rules"][s] for s in c["symbols"]):
                    raise DataError("交易规则已经变化，需核实后重新建立模拟账户")
                stop=len(sample)
            else:
                if type(count) is not int or not 1<=count<=50000:
                    raise ValueError("推进步数仅限整数 1–50000")
                last=(d["end"]-first)//step
                left=(d["start"]-first)//step-warmup(c)+1
                if last>len(sample) or left<0:
                    raise DataError("回放行情不完整")
                # Reject even an edit to the *future* part of a frozen replay before
                # committing any changes. This hash is never a feature seen by a strategy.
                if digest({s:v[left:last] for s,v in data.items()})!=d["historyHash"]:
                    raise DataError("完整回放行情校验失败，不提交本批次")
                stop=min(index+count,last)
            if stop<=index:
                return 0
            engine=Portfolio(c,d["rules"],key,d["state"])
            rows,events=[],[]
            for i in range(index,stop):
                row,batch=engine.step(data,i)
                row["benchmark"]=c["capital"]*(1+buy_hold(data[d["benchmark"]][i].c,d["base"],c))
                rows.append(row)
                events.extend(batch)
            d["tail"]=self._tail(data,stop,c)
            if recover and d["mode"]=="paper" and len(rows)>1:
                d["recovered"]=d.get("recovered",0)+len(rows)
            self._commit(d,rows,events,"recover" if recover else "close")
            self.problems.pop(key,None)
            return len(rows)

    def control(self,key,action,book=None,revision=None):
        with self.lock:
            d=self._ready(key,revision)
            if d.get("archived"):
                raise ValueError("账户已归档")
            if action=="archive":
                if book is not None:
                    raise ValueError("归档仅对整个账户生效")
                if d["mode"]=="paper" and active(d) and any(
                        b["positions"] for b in d["state"]["books"].values()):
                    raise ValueError("请先停止并核实全部持仓")
                engine=Portfolio(d["config"],d["rules"],key,d["state"])
                engine.cancel("归档撤销未成交模拟单")
                d["archived"]=True
                batch=engine.events
            else:
                engine=Portfolio(d["config"],d["rules"],key,d["state"])
                at=now_ms() if d["mode"]=="paper" else None
                batch=engine.control(action,book,at=at)
            self._commit(d,[],batch,action)

    def listing(self):
        result=[]
        for d in self.db.scan()[0]:
            key=d["id"]
            st=d["state"]
            step=d["config"]["hours"]*HOUR
            missing=max(0,(boundary()-st["last"])//step) if d["mode"]=="paper" else 0
            result.append(dict(id=key,name=d["name"],mode=d["mode"],status=st["status"],
                               revision=d["revision"],bars=st["bars"],last=st["last"],end=d["end"],
                               archived=d.get("archived",False),issue=self.problems.get(key),missing=missing))
        return result

    def detail(self,key):
        doc,rows,events=self.db.snapshot(key)
        st,c=doc["state"],doc["config"]
        metrics=performance(c,rows,events,rows[-1]["benchmark"]/c["capital"]-1 if rows else None,st["books"])
        return dict(**doc,metrics=metrics,events=events[-200:],curve=sampled(rows),
                    issue=self.problems.get(key),lines=risk_lines(c,st),
                    frozen={k:reserved(st,k) for k in st["books"]})

    def tick(self):
        """Do not replay a gap silently. The UI can explicitly authorise historical catch-up."""
        for d in self.db.scan()[0]:
            if d["mode"]!="paper" or not active(d):
                continue
            key=d["id"]
            try:
                self.advance(key)
                self.problems.pop(key,None)
            except (ValueError,OSError) as exc:
                if self.problems.get(key)!=str(exc):
                    self.db.note("freeze",str(exc),key)
                self.problems[key]=str(exc)
