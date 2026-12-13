"""Short-lived Bitget DEMO rehearsals, driven by the separate command-line process.

Nothing here schedules work in Studio. The decision source is an existing, verified
paper account. The only network writer is demo.Rehearsal.submit.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json
import time

from . import demo
from .demo import check_spot, current, source
from .ledger import Conflict
from .market import Market, boundary, digest, now_ms


class ReaderMarket(Market):
    """Do not complete a live Studio writer's staged market update from the CLI."""
    def _recover(self):
        if (self.folder/".pending.json").exists():
            raise Conflict("行情正在提交或需要工作台恢复，请稍后再试")


@dataclass(frozen=True)
class Window:
    """An absolute expiry and accounting scope. The checksum prevents parameter mix-ups."""
    start: int
    minutes: int
    orders: int
    cap: Decimal
    budget: Decimal
    tag: str

    @property
    def until(self):
        return self.start+self.minutes*60_000

    @classmethod
    def make(cls, d, start, minutes, orders, cap, budget):
        cap,budget=demo.amount(cap,True),demo.amount(budget,True)
        if (type(minutes) is not int or not 1<=minutes<=1440 or type(orders) is not int or not 1<=orders<=10
                or cap>demo.MAX_AMOUNT or not cap<=budget<=100):
            raise ValueError("限时 1–1440 分钟，最多 1–10 单，单笔 ≤25，累计限价金额在单笔上限与 100 USDT 之间")
        if any(cap<Decimal(str(d["rules"][s]["min"])) for s in d["config"]["symbols"]):
            raise ValueError("有交易对的最小委托额大于单笔额度")
        spec=f"{start}-{minutes}-{orders}-{cap:f}-{budget:f}"
        tag=digest(["demo/1",d["id"],d["created"],d["version"],d["config"],d["rules"],spec])[:20]
        return cls(start,minutes,orders,cap,budget,tag)

    def token(self):
        return f"{self.start}-{self.minutes}-{self.orders}-{self.cap:f}-{self.budget:f}-{self.tag}"

    @classmethod
    def restore(cls,d,token):
        try:
            start,minutes,orders,cap,budget,_=token.split("-")
            window=cls.make(d,int(start),int(minutes),int(orders),cap,budget)
        except (AttributeError,TypeError,ValueError):
            raise ValueError("确认串格式无效，请先离线预演") from None
        if token!=window.token() or not window.start<=now_ms()<window.until:
            raise ValueError("账户、参数、时间或确认串不符，请先离线预演")
        return window

    def remaining(self,plans):
        own=[p for p in plans if p.get("follow")==self.tag]
        spent=sum((demo.amount(p["notional"],True) for p in own), Decimal(0))
        return self.orders-len(own),self.budget-spent

    def authorize(self,d,plan,previous):
        Window.restore(d,self.token())
        if plan["run"]!=d["id"]:
            raise Conflict("前向账户与演练目标不符")
        count,budget=self.remaining(previous)
        if count<=0 or demo.amount(plan["notional"],True)>min(self.cap,budget):
            raise Conflict("本次模拟跟单的笔数或额度已用完")
        if any(p.get("followUntil",0)>now_ms() and p.get("follow")!=self.tag for p in previous):
            raise Conflict("已有其他模拟跟单窗口，请等待原窗口结束")


def plan_follow(service,run,*,minutes=120,orders=3,cap="10",budget="30"):
    """No credentials, exchange requests or account writes."""
    d=source(service,run)
    if not current(service,d):
        raise ValueError("账户或行情落后，先同步并核对最新收盘及精度")
    demo.validate_journal(service.db)
    w=Window.make(d,now_ms(),minutes,orders,cap,budget)
    with service.db.transaction() as db:
        rows=db.execute("""SELECT client,body FROM demo_log d WHERE revision=(
             SELECT max(revision) FROM demo_log WHERE client=d.client)""")
        registered={r["client"]:json.loads(r["body"]) for r in rows}
    if any(r["phase"] not in demo.TERMINAL for r in registered.values()):
        raise Conflict("存在未核实委托，请先 reconcile-demo")
    if any(r["plan"].get("followUntil",0)>w.start for r in registered.values()):
        raise Conflict("已有模拟跟单窗口，请使用原确认串或等待原窗口结束")
    ready=[]
    skipped=[]
    remaining=w.budget
    for o in d["state"]["pending"]:
        try:
            if len(ready)>=w.orders or remaining<=0:
                raise ValueError("已达本次预演笔数或累计额度")
            p=demo.preview(service,run,o["oid"],min(w.cap,remaining))
            if p["payload"]["clientOid"] in registered:
                raise ValueError("已登记，禁止重发")
            ready.append(p["payload"])
            remaining-=demo.amount(p["notional"],True)
        except ValueError as exc:
            skipped.append(dict(source=o["oid"],reason=str(exc)))
    return dict(mode="offline",live=False,run=run,minutes=minutes,maxOrders=orders,cap=f"{w.cap:f}",
                budget=f"{w.budget:f}",expiresUTC=datetime.fromtimestamp(w.until/1000,timezone.utc).isoformat(),
                symbols=d["config"]["symbols"],candidates=ready,skipped=skipped,
                plannedNotional=format(w.budget-remaining,"f"),
                scope="包括当前合格委托和时限内的新委托。每笔按限价乘数量扣减，取消和未成交不退额度。",
                confirm=w.token(),command=f"follow-demo {run} --confirm {w.token()}")


def receipts(broker):
    with broker.db.transaction() as db:
        return [broker._read(db,r["client"]) for r in db.execute("SELECT DISTINCT client FROM demo_log")]


def check_demo(broker,run):
    d=source(broker.service,run)
    if not current(broker.service,d):
        raise ValueError("行情或规则未就绪")
    if any(r["phase"] not in demo.TERMINAL for r in receipts(broker)):
        raise Conflict("存在未核实委托，请先 reconcile-demo")
    for sym in d["config"]["symbols"]:
        check_spot(broker.api,sym,d["rules"][sym])
    if broker.api.request("GET","trade/unfilled-orders",{"category":"SPOT"}).get("list")!=[]:
        raise Conflict("模拟账户存在未结现货委托或回执缺失")
    assets=broker.api.request("GET","account/assets",{}).get("assets")
    if not isinstance(assets,list) or not any(isinstance(r,dict) and r.get("coin")=="USDT"
                                            and demo.amount(r.get("available"))>=0 for r in assets):
        raise ValueError("无法核实模拟账户 USDT 余额")
    return dict(mode="demo-read-only",run=run,symbols=d["config"]["symbols"],live=False,
                note="模拟账户与现货规则读取通过。交易权限、实际成交及费用仍需另行验证。")


def reconcile_demo(broker):
    """Only GET requests. Never replace a timed-out order, or cancel an unrecognized one."""
    updates=[]
    for state in receipts(broker):
        if state["phase"] not in demo.TERMINAL:
            key=state["plan"]["payload"]["clientOid"]
            result=broker.reconcile(key)
            updates.append(dict(clientOid=key,phase=result["phase"],filled=result.get("filled")))
    remote=broker.api.request("GET","trade/unfilled-orders",{"category":"SPOT"})
    clear=remote.get("list")==[] and all(r["phase"] in demo.TERMINAL for r in receipts(broker))
    return dict(mode="demo-query-only",live=False,updates=updates,clear=clear,
                note="仅核对 ASTRA 在途委托及远端现货挂单，不代表整个交易所账户账实相符")


def follow_step(broker,run,w):
    """At most one new intent per call. An unknown result requires manual reconciliation."""
    service=broker.service
    d=source(service,run)
    Window.restore(d,w.token())
    history=receipts(broker)
    if any(r["phase"] not in demo.TERMINAL for r in history):
        raise Conflict("存在未核实委托，请先 reconcile-demo")
    plans=[r["plan"] for r in history]
    count,budget=w.remaining(plans)
    if count<=0 or budget<min(Decimal(str(d["rules"][s]["min"])) for s in d["config"]["symbols"]):
        return dict(status="finished",reason="本次笔数或可用额度已用完")
    if not current(service,d):
        if 0<=now_ms()-boundary()<120_000:
            return dict(status="waiting",reason="等待本小时行情同步")
        raise Conflict("行情、规则或账户进度落后，跟单已停止")
    previous={p["source"] for p in plans if p["run"]==run}
    for o in d["state"]["pending"]:
        if o["oid"] in previous or now_ms()-o["placed"]>900_000:
            continue
        if d["state"]["books"][o["book"]]["status"]!="running":
            continue
        cap=min(w.cap,budget)
        p=demo.preview(service,run,o["oid"],cap)
        w.authorize(d,p,plans)
        st=broker.submit(run,o["oid"],cap,p["confirm"],window=w)
        key=p["payload"]["clientOid"]
        if st["phase"]=="accepted":
            # An IOC may still be matching on the first read. Only repeat a query
            # for a known, validated order. Never repeat a placement or an unknown.
            for wait in (0,0.5,1.5):
                if wait:
                    time.sleep(wait)
                st=broker.reconcile(key)
                if st["phase"] not in {"live","new","partially_filled"}:
                    break
        return dict(status="settled" if st["phase"] in demo.TERMINAL else "blocked",
                    clientOid=key,phase=st["phase"],filled=st.get("filled"),note=st["note"])
    return dict(status="waiting",reason="等待合格前向委托")


def follow_demo(broker,run,token,emit):
    w=Window.restore(source(broker.service,run),token)
    deadline=time.monotonic()+(w.until-now_ms())/1000
    emit(check_demo(broker,run))
    previous=None
    while now_ms()<w.until and time.monotonic()<deadline:
        event=follow_step(broker,run,w)
        if event["status"]=="finished":
            return event
        if event!=previous:
            emit(event)
        if event["status"]=="blocked":
            raise Conflict("交易所状态未确认，已停止跟单。请执行 reconcile-demo 核对，禁止重发")
        previous=event
        delay=15 if event["status"]=="waiting" else 1
        time.sleep(max(0,min(delay,deadline-time.monotonic())))
    return dict(status="finished",reason="已到绝对截止时间")
