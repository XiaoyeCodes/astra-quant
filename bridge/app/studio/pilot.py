"""Autonomous BTC spot paper desk. A model can set targets only for this isolated ledger."""
from __future__ import annotations

import asyncio
import json
import logging
from decimal import Decimal

from . import openai_advisor as ai, pilot_fill as fill, pilot_model as model
from .ledger import Conflict, IntegrityError
from .market import DataError, HOUR, digest, encode, now_ms

ID = "btc-pilot"
BTC = "BTCUSDT"
PLANS = {"trial": (3, 5 * 60_000), "session": (24, 6 * HOUR)}
EXIT = dict(action="sell", targetPct=0)
LOG = logging.getLogger("astra.studio.pilot")


def _unpack(row, prior=None):
    try:
        doc = json.loads(row["body"])
        a, e = doc["account"], doc["event"]
        if (row["seq"] != a["seq"] or a["id"] != ID or e["kind"] != row["kind"]
                or (prior is not None and doc["previous"] != prior)
                or digest(doc) != row["fingerprint"]):
            raise ValueError
        fill.validate(a)
        return a, e
    except (KeyError, TypeError, ArithmeticError, ValueError, RecursionError):
        raise IntegrityError("AI 模拟账本校验失败，停止交易") from None


def _head(db):
    tip = db.execute("SELECT * FROM pilot_head WHERE id=1").fetchone()
    row = db.execute("SELECT * FROM pilot_log ORDER BY seq DESC LIMIT 1").fetchone()
    if not row and not tip:
        return None, ""
    if not row or not tip or (row["seq"],row["fingerprint"]) != (tip["seq"],tip["fingerprint"]):
        raise IntegrityError("AI 模拟账本的末笔记录缺失")
    return _unpack(row)[0], row["fingerprint"]


def audit(ledger, export=False):
    """Recompute the chain, balances, BTC inventory and paid fees from actual fills only."""
    cash, qty, fees, n, previous, count = Decimal(10000), Decimal(0), Decimal(0), 0, "", 0
    records = []
    with ledger.transaction() as db:
        head, tip = _head(db)
        for row in db.execute("SELECT * FROM pilot_log ORDER BY seq"):
            a, e = _unpack(row, previous)
            previous = row["fingerprint"]
            count += 1
            if e.get("fillSide"):
                side = e["fillSide"]
                amount = Decimal(str(e["qty"]))
                cost = (amount * Decimal(str(e["price"]))).quantize(Decimal(".00000001"), rounding="ROUND_HALF_UP")
                fee = Decimal(str(e["fee"]))
                if side not in ("buy", "sell") or min(cost,amount) <= 0 or fee < 0:
                    raise IntegrityError("AI 模拟成交记录无效")
                cash += (cost if side == "sell" else -cost) - fee
                qty += amount if side == "buy" else -amount
                fees += fee
                n += 1
            if (row["seq"] != count or a["fills"] != n or cash != Decimal(str(a["cash"]))
                    or qty != Decimal(str(a["qty"])) or fees != Decimal(str(a["fees"]))):
                raise IntegrityError("AI 模拟成交与余额不符")
            if export:
                records.append(dict(event=e, account=a, checksum=previous))
    if previous != tip:
        raise IntegrityError("AI 模拟流水缺失")
    return dict(format="astra-btc-pilot/1", mode="paper", live=False, symbol=BTC,
                records=records, count=count, account=head, checksum=tip, verified=True)


class Pilot:
    """One event-loop owner. Only market and model IO leave the event loop."""
    def __init__(self, service, available):
        self.svc, self.db, self.available = service, service.db, available
        self.worker = self.pending = None
        self.fault = None
        self.wake = asyncio.Event()
        self.last_poll = 0

    def read(self):
        with self.db.transaction() as db:
            return _head(db)[0]

    def save(self, a, kind, reason, **fields):
        fill.validate(a)
        now = now_ms()
        with self.db.transaction(True) as db:
            old, tip = _head(db)
            if (old or {}).get("seq",0) != a["seq"]:
                raise Conflict("AI 模拟状态已变化，请刷新")
            a["seq"] += 1
            a["revision"] += int(kind != "mark")
            a["updated"] = now
            event = dict(fields, kind=kind, ts=now, reason=reason, equity=a["equity"], pnl=a["pnl"],
                         bid=a["bid"], ask=a["ask"], quoteTs=a["quoteTs"], seq=a["seq"])
            doc = dict(previous=tip, account=a, event=event)
            fp = digest(doc)
            db.execute("INSERT INTO pilot_log VALUES (?,?,?,?)", (a["seq"],kind,encode(doc),fp))
            db.execute("INSERT OR REPLACE INTO pilot_head VALUES (1,?,?)",(a["seq"],fp))

    def summary(self):
        try:
            a = self.read()
            return dict(status="halted" if self.fault else a["status"],accountId=a["id"]) if a else None
        except IntegrityError:
            return dict(status="halted",accountId=ID)

    def panel(self):
        with self.db.transaction() as db:
            a, _ = _head(db)
            items = [_unpack(r)[1] for r in db.execute(
                "SELECT * FROM pilot_log WHERE kind NOT IN ('mark','reserve','input') ORDER BY seq DESC LIMIT 80")]
        if a and self.fault:
            a.update(status="halted",error=self.fault,busy=False)
        return dict(mode="paper",live=False,model=ai.MODEL,available=self.available and not self.fault,
                    symbol=BTC,account=a,events=items)

    def _rules(self):
        info = self.svc.market.instruments()
        if not info.get("ts") or not 0 <= now_ms()-info["ts"] < 24*HOUR:
            raise DataError("BTC 交易精度已过期，请同步行情")
        return info["rules"][BTC]

    def _stop(self, a, kind, reason):
        a.update(status="paused" if kind=="pause" else "ended",next=None,busy=False,reason=reason)
        self.save(a,kind,reason)

    async def control(self, b):
        if (set(b)-{"action","revision","confirm","plan"} or b.get("confirm")!="本地BTC模拟"
                or type(b.get("revision")) is not int):
            raise ValueError("仅支持明确确认的本地 BTC 模拟")
        if self.fault:
            raise IntegrityError(self.fault)
        a, action = self.read(), b.get("action")
        if b["revision"] != (a or {}).get("revision",0):
            raise Conflict("模拟账户已更新，请刷新后重试")
        if action in ("start","resume"):
            if not self.available:
                raise ValueError("需开启工作台 AI 和自动行情，才能启动本地模拟")
            if (action=="start" and a) or (action=="resume" and (not a or a["status"] not in ("paused","ended"))):
                raise Conflict("请核对 AI 模拟账户状态，不能重复启动")
            plan = b.get("plan","trial")
            if plan not in PLANS:
                raise ValueError("请选择本地试跑或限时模拟")
            rules = self._rules()
            start = now_ms()
            if not a:
                a = dict(fill.new_account(),id=ID,seq=0,revision=0,created=start,decisions=0,
                         totalTokens=0,totalAttempts=0,lastDecision=None,liquidating=False)
            calls, duration = PLANS[plan]
            a.update(status="running",plan=plan,started=start,until=start+duration,next=start,interval=60,
                     attempts=0,maxCalls=calls,busy=False,error=None,reason="等待最新行情",rules=rules,
                     startEquity=a["equity"],startFills=a["fills"])
            self.save(a,"start","已启动 BTC 自主模拟" if action=="start" else "沿用原持仓和风控续跑")
        elif action=="pause" and a and a["status"]=="running":
            self._stop(a,"pause","用户暂停，已撤销待处理决策，保留模拟持仓")
        elif action=="close" and a and a["status"] in ("paused","ended","halted") and a["qty"]:
            q = await asyncio.to_thread(model.book,self.svc)
            if self.read()["seq"] != a["seq"]:
                raise Conflict("账户变化，平仓请求已取消")
            self._sell(a,q,"手动结束虚拟持仓",False)
        else:
            raise ValueError("当前状态不能执行此操作")
        self.wake.set()
        return dict(ok=True,revision=a["revision"])

    def _sell(self,a,q,reason,risk):
        result=fill.execute(a,q,now_ms(),EXIT,a["rules"],force=True)
        if risk or result.get("risk"):
            a["status"]="halted"
        a.update(busy=False,next=None,liquidating=bool(a["qty"] and a["status"]=="halted"),
                 reason=reason,error=None)
        self.save(a,"risk" if risk else "close",reason,**EXIT,**result,book=q)

    def _live(self, slot):
        a=self.read()
        if not a or a["status"]!="running" or not a["busy"] or a["totalAttempts"]!=slot:
            return None
        if now_ms()>=a["until"]:
            self._stop(a,"expired","已到期，未执行迟到的决策")
            return None
        return a

    def _finish(self,a,kind,reason,**info):
        a["busy"]=False
        a["reason"]=reason
        a["error"]=reason if kind=="error" else None
        if a["attempts"]>=a["maxCalls"] or now_ms()>=a["until"]:
            a.update(status="ended",next=None)
        elif a["next"]<=now_ms():
            # Never burst after a slow call or clock jump.
            a["next"]=now_ms()+a["interval"]*1000
        self.save(a,kind,reason,**info)

    def _reserve(self,a):
        a["attempts"]+=1
        a["totalAttempts"]+=1
        seconds=60 if a["attempts"]<3 or a["plan"]=="trial" else 900
        a.update(busy=True,interval=seconds,next=now_ms()+seconds*1000,reason="正在读取行情与评估持仓",error=None)
        self.save(a,"reserve",a["reason"])
        return a["totalAttempts"]

    async def evaluate(self, slot):
        decision = None
        try:
            snap=await asyncio.to_thread(model.snapshot,self.svc)
            a=self._live(slot)
            if not a:
                return
            if self._rules()!=a["rules"]:
                raise DataError("BTC 交易规则已变化，本轮跳过")
            risk=fill.mark(a,snap,now_ms())
            if risk:
                self._sell(a,snap,risk,True)
                return
            context={k:a[k] for k in ("cash","qty","avgPrice","equity","exposurePct","pnl","fees","lastDecision")}
            context.update(maxPct=5,nextSeconds=a["interval"])
            self.save(a,"input","BTC 决策输入",snapshot=snap,context=context,slot=slot)
            decision=await asyncio.to_thread(model.decide,snap,context)
            if not self._live(slot):
                return
            # A decision can never be filled against the quote supplied to the model.
            q=await asyncio.to_thread(model.book,self.svc)
            a=self._live(slot)
            if not a:
                return
            now=now_ms()
            risk=fill.mark(a,q,now)
            if risk:
                self._sell(a,q,risk,True)
                return
            a["decisions"]+=1
            a["totalTokens"]+=decision.get("tokens") or 0
            a["lastDecision"]=f'{decision["style"]} / {decision["action"]} / {decision["reason"]}'[:180]
            data=dict(decision,slot=slot,reference=snap["last"],inputTs=snap["ts"],book=q)
            if (now-snap["ts"]>60_000 or q["ts"]<=snap["ts"] or now-q["ts"]>5000
                    or any(abs(q[k]/snap[k]-1)>.005 for k in ("last","bid","ask"))):
                result=dict(note="行情已变化或报价过期，本轮不成交",fillSide=None)
                kind="skipped"
            else:
                result=fill.execute(a,q,now,decision,a["rules"])
                kind="fill" if result["fillSide"] else ("decision" if decision["action"]=="hold" else "skipped")
            data.update(result)
            if result.get("risk"):
                a.update(status="halted",busy=False,next=None,liquidating=bool(a["qty"]),reason=result["risk"])
                self.save(a,"risk",**data)
            else:
                self._finish(a,kind,**data)
        except (IntegrityError,Conflict):
            raise
        except Exception as exc:
            a=self._live(slot)
            if not a:
                return
            detail = str(exc)[:120] if isinstance(exc,(ai.ModelError,DataError)) else "行情或决策不可用"
            note = detail+"，未模拟成交"
            self._finish(a,"error",note,slot=slot,discarded=decision)

    async def refresh(self):
        try:
            q=await asyncio.to_thread(model.book,self.svc)
            a=self.read()
            if not a or (a["status"]!="running" and not a["liquidating"]):
                return
            if q["ts"]<=a["quoteTs"]:
                return
            trigger=fill.mark(a,q,now_ms())
            if trigger or a["liquidating"]:
                self._sell(a,q,trigger or a["reason"],True)
            else:
                if a.get("error")=="报价缺失，等待新盘口":
                    a["error"]=None
                self.save(a,"mark","盘口估值")
        except (IntegrityError, Conflict):
            raise
        except (ValueError, OSError, ArithmeticError):
            a=self.read()
            if a and (a["status"]=="running" or a["liquidating"]) and not a["error"]:
                a["error"]="报价缺失，等待新盘口"
                self.save(a,"error",a["error"])

    async def loop(self):
        try:
            while True:
                self.wake.clear()
                if self.pending and self.pending.done():
                    self.pending.result()
                    self.pending=None
                a=self.read()
                running=a and a["status"]=="running"
                now=now_ms()
                if running and now>=a["until"]:
                    self._stop(a,"expired","达到时间上限，保留模拟持仓")
                    continue
                if running and now>=a["next"] and not self.pending:
                    if a["attempts"]>=a["maxCalls"]:
                        self._stop(a,"expired","达到决策次数上限，保留模拟持仓")
                        continue
                    slot=self._reserve(a)
                    self.pending=asyncio.create_task(self.evaluate(slot))
                    self.last_poll=now
                elif a and (running or a["liquidating"]) and now-self.last_poll >= (10_000 if a["qty"] else 45_000):
                    self.last_poll=now
                    await self.refresh()
                    continue
                try:
                    await asyncio.wait_for(self.wake.wait(),timeout=1 if running or self.pending or
                                            (a and a["liquidating"]) else 30)
                except asyncio.TimeoutError:
                    pass
        except Exception as exc:
            self.fault="AI 模拟已冻结，请核对本地账本"
            LOG.error("BTC paper worker stopped (%s)",type(exc).__name__)

    def start(self):
        # Never replay billable work from a backup or issue it again after a crash.
        try:
            a=audit(self.db)["account"]
            if a and a["status"]=="running":
                self._stop(a,"pause","工作台重新启动，保留持仓并暂停模型调用")
        except (IntegrityError,ValueError):
            self.fault="AI 模拟账本校验失败，保持冻结"
            return
        self.worker=asyncio.create_task(self.loop())

    async def stop(self):
        jobs=[j for j in (self.worker,self.pending) if j]
        for job in jobs:
            job.cancel()
        if jobs:
            await asyncio.gather(*jobs,return_exceptions=True)
        if not self.fault:
            a=self.read()
            if a and a["status"]=="running":
                self._stop(a,"pause","工作台关闭，保留持仓并暂停模型调用")
