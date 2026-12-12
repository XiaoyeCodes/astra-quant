"""Application boundary. Paper, historical replay, research and legacy accounts never share cash."""
from __future__ import annotations

import copy
from pathlib import Path
import secrets
import threading

from .engine import Portfolio, ENGINE, SUPPORTED_ENGINES, risk_lines
from . import depth, intrabar
from .execution import reserved
from .ledger import Ledger, IntegrityError, Conflict, safe_id
from .market import HOUR, SYMBOLS, Market, DataError, align, boundary, digest, now_ms
from .metrics import performance, sampled, before_flat
from .research import buy_hold, simulate, report, evaluation, comparable, independent_windows
from .replay import archive, compare as replay_compare, span_hash
from .strategies import checked, default_config, new_config, warmup


PLAN_FORMAT="astra-study/1"


def _id():
    return secrets.token_hex(8)


def title(raw, fallback):
    if not isinstance(raw,str) or len(raw)>48 or any(ord(x)<32 for x in raw):
        raise ValueError("名称应为 1–48 个可见字符")
    return raw.strip() or fallback


def study_plan(raw,*,version=ENGINE):
    """Portable research inputs only. No account identifiers or execution requests."""
    if version not in SUPPORTED_ENGINES:
        raise ValueError("不支持此方案的引擎版本")
    if not isinstance(raw,dict) or set(raw)!={"config","name","start","end","stress"}:
        raise ValueError("方案应仅包含名称、完整参数、研究区间和验证选项")
    if type(raw["stress"]) is not bool:
        raise ValueError("验证选项无效")
    conf=raw["config"]
    if not isinstance(conf,dict) or not set(default_config()).issubset(conf):
        raise ValueError("方案配置不完整")
    c=new_config(conf)
    begin,end=raw["start"],raw["end"]
    for dt in (begin,end):
        if dt is not None and (type(dt) is not int or not 0<dt<4102444800000 or dt%(c["hours"]*HOUR)):
            raise ValueError("区间应为对齐的 UTC 时间或留空")
    if begin and end and begin>=end:
        raise ValueError("终点必须晚于起点")
    plan=dict(raw,config=c,name=title(raw["name"],""))
    try:
        fingerprint=digest([PLAN_FORMAT,version,plan])
    except UnicodeError as exc:
        raise ValueError("方案名称字符无效") from exc
    return dict(format=PLAN_FORMAT,engine=version,plan=plan,checksum=fingerprint)


def read_plan(raw):
    if (not isinstance(raw,dict) or set(raw)!={"format","engine","plan","checksum"}
            or raw["format"]!=PLAN_FORMAT or raw["engine"] not in SUPPORTED_ENGINES):
        raise ValueError("请使用支持的 ASTRA 研究方案 JSON")
    expected=study_plan(raw["plan"],version=raw["engine"])
    if raw["checksum"]!=expected["checksum"]:
        raise ValueError("方案校验不一致，请使用原文件")
    return expected["plan"]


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


WEEK=7*24*HOUR


class Service:
    def __init__(self,root,market=None,*,checkpoint=None):
        self.root=Path(root)
        self.checkpoint=checkpoint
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

    def audit(self,key):
        try:
            return self.db.audit(key,True)
        except IntegrityError as exc:
            self.problems[key]=str(exc)
            raise

    def compare(self,key):
        d,rows,events,proof=self.audit(key)
        result=replay_compare(d,rows,events,proof,self._dataset(d["config"]))
        if self.db.read(key)["revision"]!=d["revision"]:
            raise Conflict("逐笔复跑期间账户已更新，请重试")
        return result

    def progress(self,d,proof):
        """Operational observation only. A completed record never enables new trading modes."""
        if d["mode"]!="paper":
            return None
        now=now_ms()
        st,c=d["state"],d["config"]
        step=c["hours"]*HOUR
        hours=max(0,min(st["last"],now)-d["created"])/HOUR
        week=max(1,1+(now-d["created"])//WEEK)
        marked=d.get("reviews",[])
        weeks={x["week"] for x in marked}
        timing=proof["timing"]
        caught=st["last"]==boundary()//step*step
        current=False
        try:
            inst=self.market.instruments()
            current=(bool(inst["ts"]) and 0<=now-inst["ts"]<=24*HOUR and
                     all(inst["rules"][s]==d["rules"][s] for s in c["symbols"]))
        except (ValueError,OSError):
            pass
        healthy=active(d) and not self.problems.get(d["id"]) and caught and current
        clean=(hours>=28*24 and healthy and st["status"]=="running" and timing["timely"]==st["bars"]
               and not timing["manualControls"] and all(k in weeks for k in range(1,5)))
        return dict(**timing,week=week,reviewed=sorted(weeks),observedHours=round(hours,2),
                    goalHours=28*24,canReview=bool(healthy and st["bars"] and week not in weeks),
                    caughtUp=caught,rulesCurrent=current,complete=bool(clean),live=False)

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
        c=new_config(raw)
        name=title(name, "稳健性验证" if stress else "组合回测")
        hourly,info=self.market.snapshot(c["symbols"])
        data=align(hourly,c["hours"]) if c["hours"]>1 else hourly
        a,z=_range(c,data,begin,end)
        key=_id()
        # Both inputs and the simulated instrument rules are frozen for this entire experiment.
        rules=info["rules"]
        # The database key is distinct from the deterministic study order namespace.
        r=simulate(c,data,rules,a,z,checkpoint=self.checkpoint)
        body=report(r,data,a,z)
        body.update(id=key,title=name,created=now_ms(),instrumentTime=info["ts"],events=r.events)
        if c["hours"]>1:
            body["hourlyHash"]=digest(align(hourly,1,body["start"],body["end"]))
        if stress:
            body["evaluation"]=evaluation(c,data,rules,a,z,checkpoint=self.checkpoint)
        self.db.add_report(key,name,body,r.rows)
        return key

    def _study_input(self,saved,data=None):
        if saved.get("version") not in SUPPORTED_ENGINES:
            raise ValueError("请使用生成报告时的引擎版本")
        c=checked(saved["config"])
        if data is None:
            data=self._dataset(c)
        a,z=_range(c,data,saved["start"],saved["end"])
        window={s:v[a-warmup(c)+1:z] for s,v in data.items()}
        if digest(window)!=saved["historyHash"]:
            raise DataError("原始行情校验值不同，无法复现此报告")
        if digest([saved["version"],c,saved["rules"]])!=saved["settingsHash"]:
            raise IntegrityError("研究参数与历史摘要不一致")
        return c,data,a,z

    def windows(self,key,days,other=None):
        docs=[self.db.report(key)]
        _,data,a,z=self._study_input(docs[0])
        if other is not None:
            docs.append(self.db.report(other))
            comparable(*docs)
            self._study_input(docs[1],data)
        return independent_windows(docs,data,a,z,days,checkpoint=self.checkpoint)

    def _hourly(self,saved):
        c=saved["config"]
        series=self.market.data(c["symbols"],1,saved["start"],saved["end"])
        # Original hourly reports already contain a fingerprint of every hour.
        # For legacy 4h/1d reports only the aggregate can be guaranteed.
        expected=saved["periodHash"] if c["hours"]==1 else saved.get("hourlyHash")
        if (expected and digest(series)!=expected
                or c["hours"]>1 and digest(align(series,c["hours"]))!=saved["periodHash"]):
            raise DataError("逐小时行情与原报告的区间校验值不同")
        return series,bool(expected)

    def intrabar(self,key):
        saved=self.db.report(key)
        c,_,_,_=self._study_input(saved)
        series,sealed=self._hourly(saved)
        rows=self.db.full_curve(saved)
        result=intrabar.examine(c,series,rows)
        if result["strategy"]["drawdown"]!=saved["metrics"]["maxDD"]:
            raise IntegrityError("未能还原原报告的收盘回撤")
        result.update(format="astra-intrabar/1",engine=saved["version"],id=key,sealed=sealed,
                      samplesHash=saved["samplesHash"],settingsHash=saved["settingsHash"])
        return dict(result,checksum=digest(result))

    def reproduce(self,key):
        """Repeat a saved experiment using its exact dates, strategy settings and precision snapshot."""
        saved=self.db.report(key)
        c,data,a,z=self._study_input(saved)
        if "hourlyHash" in saved:
            self._hourly(saved)
        trial=simulate(c,data,saved["rules"],a,z,checkpoint=self.checkpoint,version=saved["version"])
        rebuilt=report(trial,data,a,z)
        if "evaluation" in saved:
            if not isinstance(saved["evaluation"],dict):
                raise IntegrityError("稳健性验证记录损坏")
            rebuilt["evaluation"]=evaluation(c,data,saved["rules"],a,z,saved=saved["evaluation"],
                                             checkpoint=self.checkpoint,version=saved["version"])
        # Older charts did not sample the benchmark or store exact drawdowns.
        # Check every original plot point against the rerun as well as all full samples.
        if "plotVersion" not in saved and "samplesHash" in saved:
            all_rows={r["ts"]:r for r in trial.rows}
            if not saved.get("curve") or any(all_rows.get(r["ts"])!=r
                    for r in saved["curve"]+saved.get("beforeFlat",[])):
                raise IntegrityError("历史图表数据与复现结果不一致")
            for k in ("curve","beforeFlat","plotVersion"):
                rebuilt.pop(k)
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
        c=new_config(raw)
        title_=title(name,"历史回放" if mode=="replay" else "前向模拟")
        with self.lock:
            existing,quarantine=self.db.scan()
            if key in quarantine:
                raise Conflict("该账户快照已隔离，不能重复使用原编号")
            if any(d["id"]==key for d in existing):
                raise Conflict("重复的启动请求，请检查账户列表")
            if sum(active(d) for d in existing)>=12:
                raise ValueError("最多同时保留 12 个活动账户，请先归档旧回放")
            data,info=self.market.snapshot(c["symbols"],c["hours"])
            step=c["hours"]*HOUR
            sample=data[c["symbols"][0]]
            bm="BTCUSDT" if "BTCUSDT" in data else c["symbols"][0]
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
                   benchmark=bm,base=base,historyHash=hash_, tail=self._tail(data,a,c),state=engine.state,
                   commands=[])
            if mode=="paper":
                d["observedHash"]=d["tail"]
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
            if d["mode"]=="paper":
                data,info=self.market.snapshot(c["symbols"],c["hours"])
            else:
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
                if not info["ts"] or not 0<=now_ms()-info["ts"]<=24*HOUR:
                    raise DataError("交易规则已过期，请同步后重试")
                if any(info["rules"][s]!=d["rules"][s] for s in c["symbols"]):
                    raise DataError("交易规则已经变化，需核实后重新建立模拟账户")
                stop=len(sample)
                origin=(d["start"]-first)//step-warmup(c)+1
                if (origin<0 or not d.get("observedHash")
                        or span_hash(data,origin,index)!=d["observedHash"]):
                    raise DataError("前向模拟的历史行情已改变或未留存，暂停推进")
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
            engine=Portfolio(c,d["rules"],key,d["state"],version=d["version"])
            rows,events=[],[]
            for i in range(index,stop):
                row,batch=engine.step(data,i)
                row["benchmark"]=c["capital"]*(1+buy_hold(data[d["benchmark"]][i].c,d["base"],c))
                rows.append(row)
                events.extend(batch)
            d["tail"]=self._tail(data,stop,c)
            if d["mode"]=="paper":
                d["observedHash"]=span_hash(data,origin,stop)
            if recover and d["mode"]=="paper":
                d["recovered"]=d.get("recovered",0)+len(rows)
            self._commit(d,rows,events,"recover" if recover else "close")
            self.problems.pop(key,None)
            return len(rows)

    def control(self,key,action,book=None,revision=None):
        with self.lock:
            d=self._ready(key,revision)
            if d.get("archived"):
                raise ValueError("账户已归档")
            at=now_ms() if d["mode"]=="paper" else None
            if action=="review":
                if book is not None or d["mode"]!="paper":
                    raise ValueError("每周核验仅对前向模拟账户生效")
                proof=self.verify(key)
                p=self.progress(d,proof)
                if not p["canReview"]:
                    raise ValueError("本周已核验或当前进度、交易规则不满足核验要求")
                compared=self.compare(key)
                d.setdefault("reviews",[]).append(dict(week=p["week"],at=now_ms(),last=d["state"]["last"],
                                                       revision=d["revision"],checksum=proof["checksum"],
                                                       stateHash=compared["stateHash"],eventsHash=compared["eventsHash"],
                                                       pending=proof["pending"],fills=proof["fills"]))
                batch=[]
            elif action in ("archive","seal"):
                if book is not None:
                    raise ValueError("归档仅对整个账户生效")
                unclosed=any(b["positions"] for b in d["state"]["books"].values())
                if action=="seal" and (d["mode"]!="paper" or not unclosed):
                    raise ValueError("只有留有持仓的前向模拟账户才能带仓封存")
                if action=="archive" and d["mode"]=="paper" and unclosed:
                    raise ValueError("请先停止并核实全部持仓")
                engine=Portfolio(d["config"],d["rules"],key,d["state"],version=d["version"])
                if unclosed:
                    d["unclosed"]=True
                d["archived"]=True
                batch=archive(engine,at)
            else:
                step=d["config"]["hours"]*HOUR
                if d["mode"]=="paper" and d["state"]["last"]!=boundary()//step*step:
                    raise ValueError("请先同步并处理此前的收盘，不能把当前操作应用到历史周期。也可封存账户")
                engine=Portfolio(d["config"],d["rules"],key,d["state"],version=d["version"])
                batch=engine.control(action,book,at=at)
            if action!="review" and "commands" in d:
                d["commands"].append(dict(after=d["state"]["bars"],at=at,book=book,name=action))
            self._commit(d,[],batch,action)
            if d.get("archived"):
                self.problems.pop(key,None)

    def listing(self):
        result=[]
        for d in self.db.scan()[0]:
            key=d["id"]
            st=d["state"]
            step=d["config"]["hours"]*HOUR
            missing=max(0,(boundary()-st["last"])//step) if d["mode"]=="paper" else 0
            result.append(dict(id=key,name=d["name"],mode=d["mode"],status=st["status"],
                               revision=d["revision"],bars=st["bars"],last=st["last"],end=d["end"],
                               archived=d.get("archived",False),unclosed=d.get("unclosed",False),
                               issue=self.problems.get(key),missing=missing))
        return result

    def detail(self,key):
        doc,rows,events,proof=self.audit(key)
        st,c=doc["state"],doc["config"]
        metrics=performance(c,rows,events,rows[-1]["benchmark"]/c["capital"]-1 if rows else None,st["books"])
        quotes=None
        if doc["mode"]=="paper":
            try:
                quotes=depth.summary(self.db,key,events,doc["revision"])
            except IntegrityError as exc:
                quotes={"error":str(exc)}
        return dict(**doc,metrics=metrics,events=events[-200:],curve=sampled(rows,initial=c["capital"]),
                    beforeFlat=before_flat(rows,metrics),
                    depth=quotes,
                    verification=proof,forward=self.progress(doc,proof),
                    issue=self.problems.get(key),lines=risk_lines(c,st),
                    frozen={k:reserved(st,k) for k in st["books"]})

    def tick(self):
        """Do not replay a gap silently. The UI can explicitly authorise historical catch-up."""
        changed=[]
        for d in self.db.scan()[0]:
            if d["mode"]!="paper" or not active(d):
                continue
            key=d["id"]
            try:
                if self.advance(key):
                    changed.append(key)
                self.problems.pop(key,None)
            except (ValueError,OSError) as exc:
                if self.problems.get(key)!=str(exc):
                    self.db.note("freeze",str(exc),key)
                self.problems[key]=str(exc)
        return changed
