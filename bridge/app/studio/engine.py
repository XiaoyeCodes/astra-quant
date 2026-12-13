"""One closed-bar pipeline for historical runs, step-by-step replay and public-feed paper."""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

from . import btc_guard
from .execution import SpotBroker, money, proof, totals, value
from .market import DEFAULT_RULES, HOUR
from .strategies import checked, targets, warmup

ZONE = timezone(timedelta(hours=8))
LEGACY_ENGINE = "spot-close-v2.0"
ENGINE = "spot-close-v2.0.1"
SUPPORTED_ENGINES = (ENGINE, LEGACY_ENGINE)


def day(ts):
    return datetime.fromtimestamp(ts / 1000, ZONE).date().isoformat()


def initial(c, run_id, *, version=ENGINE):
    books = {}
    for spec in c["books"]:
        q = money(c["capital"] * spec["weight"]/100)
        books[spec["id"]] = dict(initial=q, cash=q, peak=q, positions={}, target=None,
                                 status="running", realized=0., fees=0., turnover=0., streak=0, fills=0,
                                 reason="等待已收盘数据", stops={})
    return dict(version=version, id=run_id, seq=0, counter=0, day=None, dayStart=c["capital"],
                reserve=money(c["capital"]-sum(b["cash"] for b in books.values())), peak=c["capital"],
                last=None, prices={}, pending=[], books=books, status="running", reason="", bars=0)


def risk_lines(c, st):
    return {"最大亏损": st.get("base", c["capital"])*(1-c["loss"]/100),
            "峰值回撤": st["peak"]*(1-c["drawdown"]/100),
            "单日亏损": st["dayStart"]*(1-c["daily"]/100)}


class Portfolio(SpotBroker):
    def __init__(self, config, rules=None, run_id="study", state=None, *, version=ENGINE):
        c = checked(config)
        if version not in SUPPORTED_ENGINES:
            raise ValueError("不支持此撮合引擎版本")
        super().__init__(state if state is not None else initial(c, run_id, version=version),
                         c, rules or DEFAULT_RULES, legacy_prices=version==LEGACY_ENGINE)
        if self.state["version"] != version or self.state["id"] != run_id:
            raise ValueError("快照版本或账户不匹配")
        # JSON sorts object keys. Processing priority is the declared portfolio order,
        # including after a restart between two bars, never database key order.
        keys = [spec["id"] for spec in c["books"]]
        if set(keys) != set(self.state["books"]):
            raise ValueError("策略清单与快照不匹配")
        self.state["books"] = {k:self.state["books"][k] for k in keys}
        if self.state["prices"]:
            self.state["prices"] = {s:self.state["prices"][s] for s in c["symbols"]}
        self.step_ms = HOUR*c["hours"]
        self.clock = self.state["last"] or 0
        proof(self.state)

    def _stop(self, reason, key=None, temporary=False):
        obj = self.state if key is None else self.state["books"][key]
        if obj["status"]=="exiting" and not temporary and obj.pop("coolAfterExit",False):
            # A subsequent manual stop, loss streak or book drawdown overrides a pending wait.
            obj["reason"]=reason
            self.emit("risk",reason,book=key)
            return
        if obj["status"] in ("exiting", "stopped"):
            return
        if (key is not None and temporary and self.c.get("cooldown")
                and obj["status"]=="running" and self.state["status"]=="running"):
            obj["coolAfterExit"]=True
        obj.pop("eligible",None)
        self.cancel(reason, key)
        obj.update(status="exiting", reason=reason)
        self.emit("risk", reason, book=key)

    def _guard(self, prices):
        c, st = self.c, self.state
        eq, _, _ = totals(st, prices)
        st["peak"] = max(st["peak"], eq)
        name, line = max(risk_lines(c,st).items(), key=lambda x:x[1])
        if eq <= line:
            self._stop(f"{name}，权益 {eq:.2f} ≤ {line:.2f}")
        for key,b in st["books"].items():
            if b["status"] in ("exiting","stopped") and not b.get("coolAfterExit"):
                continue
            nav = value(b, prices)
            b["peak"] = max(b["peak"], nav)
            if nav <= b["peak"]*(1-c["bookDrawdown"]/100):
                self._stop("策略回撤达限", key)
            elif b["streak"] >= c["lossStreak"]:
                self._stop("连续亏损卖出次数达限", key)
            elif any(prices[s] * p["qty"] <= p["basis"]*(1-c["stop"]/100)
                     for s,p in b["positions"].items()):
                self._stop("持仓相对含费成本跌幅达限",key,temporary=True)
        return eq

    def after_fill(self, prices):
        self._guard(prices)

    def _exit_orders(self, prices):
        st = self.state
        if st["status"] == "stopped":
            return
        all_out = st["status"] == "exiting"
        for k,b in st["books"].items():
            if all_out:
                b.pop("eligible",None)
                b.pop("coolAfterExit",None)
            elif b["status"]=="cooldown":
                if st["status"]=="running" and self.clock==st["last"] and self.clock>=b["eligible"]:
                    b.pop("eligible")
                    b.update(status="running",target=None,reason="冷却期结束，重新计算目标")
                    self.emit("eligible",b["reason"],book=k)
                continue
            if not all_out and b["status"] != "exiting":
                continue
            if all_out and b["status"] not in ("exiting","stopped"):
                b.update(status="exiting",reason=st["reason"])
            for s,p in sorted(b["positions"].items()):
                self.submit(k,s,"sell",p["qty"]*prices[s],prices[s],"风险退出",True)
            if not b["positions"] and b["status"] != "stopped":
                if b.get("coolAfterExit"):
                    if any(o["book"]==k for o in st["pending"]):
                        continue
                    b.pop("coolAfterExit")
                    eligible=self.clock+self.c["cooldown"]*self.step_ms
                    b.update(status="cooldown",eligible=eligible,target=None,reason="已卖清，等待止损冷却期")
                    self.emit("cooldown",b["reason"],book=k,eligible=eligible)
                    continue
                b["status"] = "stopped"
                self.emit("flat","该策略零持仓",book=k)
        if not all_out and all(b["status"] in ("exiting", "stopped") and not b.get("coolAfterExit")
                               for b in st["books"].values()):
            st.update(status="exiting", reason="所有策略均已停止或正在退出")
            all_out = True
        if all_out and not st["pending"] and all(not b["positions"] for b in st["books"].values()):
            st["status"] = "stopped"
            self.emit("flat","模拟账户零挂单、零持仓")

    def control(self, action, key=None, at=None):
        """A pause forbids fresh risk but does not disarm protective exits."""
        self.events = []
        st = self.state
        self.clock = max(st["last"] or 0, at or 0)
        if key is not None and (not isinstance(key,str) or key not in st["books"]):
            raise ValueError("策略不存在")
        if key and st["status"] in ("exiting","stopped"):
            raise ValueError("账户停止中或已停止")
        obj = st["books"][key] if key else st
        if action == "halt":
            self._stop("人工停止", key)
            self._exit_orders(st["prices"])
        elif action == "pause" and obj["status"] == "running":
            obj["status"] = "paused"
            self.cancel("暂停撤销普通挂单",key,buys_only=True)
            self.emit("pause","暂停新增风险，保留持仓和保护性退出",book=key)
        elif action == "resume" and obj["status"] == "paused":
            obj["status"] = "running"
            self.emit("resume","恢复运行，风险起点不变",book=key)
        else:
            raise ValueError("当前状态不能执行该操作")
        proof(st)
        return self.events

    def _reduce_excess(self, prices):
        # A price shock can take existing inventory over a cap; cancel buys and resize pro rata.
        st,c = self.state,self.c
        eq,cash,ex = totals(st,prices)
        gross = eq-cash
        ratios = {s:min(1.,eq*c["perAsset"]/100/max(1e-12,v),
                        eq*c["gross"]/100/max(1e-12,gross)) for s,v in ex.items()}
        if min(ratios.values()) >= 1-1e-8:
            return False
        self.cancel("持仓被动超限",buys_only=True)
        for k,b in st["books"].items():
            for s,p in sorted(b["positions"].items()):
                if ratios[s] < 1-1e-8:
                    total = p["qty"]*prices[s]
                    qty_value = min(total,max(total*(1-ratios[s]+0.001),self.rules[s]["min"]*1.1))
                    self.submit(k,s,"sell",qty_value,prices[s],"资产或组合被动超限",True)
        return True

    def _plan(self, series, i, close):
        st,c = self.state,self.c
        if st["status"] != "running":
            return
        eq = totals(st,close)[0]
        wanted = []
        for spec in c["books"]:
            key = spec["id"]
            b = st["books"][key]
            if b["status"] != "running":
                continue
            try:
                previous = b["target"]
                if key == btc_guard.ID and not b["positions"]:
                    # A rejected entry never counts as an existing position.
                    previous = None
                w, reason = targets(spec, series, i, previous)
                if key == btc_guard.ID and b["positions"] and not previous:
                    w, reason = {}, "等待 BTC 剩余退出成交"
                if (set(w)-set(close) or any(not math.isfinite(x) or x<0 for x in w.values())
                        or sum(w.values()) > 1.00000001):
                    raise ValueError("目标权重越界")
            except (ValueError, ArithmeticError, IndexError, KeyError, TypeError):
                self._stop("策略计算异常，隔离该策略",key)
                continue
            if b["target"] != w:
                self.emit("signal",reason, book=key, weights=w)
                self.cancel("目标仓位已变化",key)
                b["target"],b["reason"] = w,reason
            nav = value(b,close)
            for s in c["symbols"]:
                held = b["positions"].get(s,{}).get("qty",0)*close[s]
                wished = nav*w.get(s,0)
                diff = wished-held
                if key == btc_guard.ID and held and w and (diff > 0 or previous == w):
                    # No averaging down or drift rebalancing. Hard caps still apply above.
                    continue
                if not diff or (wished and abs(diff) < nav*c["band"]/100):
                    continue
                wanted.append((key,s,diff,reason))
        # Submit reductions before increases. Each strategy can spend only its own free cash.
        for key,s,diff,reason in sorted(wanted,key=lambda x:x[2] > 0):
            amount = min(abs(diff),eq*c["perOrder"]/100)
            if diff > 0:
                amount = min(amount,self.room(close,s))
            self.submit(key,s,"buy" if diff>0 else "sell",amount,close[s],reason)

    def step(self, series, i):
        """Boundary t marks bar open. Decisions are time-stamped at t + interval."""
        st, c = self.state,self.c
        self.events = []
        if i < warmup(c)-1 or set(series) != set(c["symbols"]):
            raise ValueError("标的或预热窗口不符")
        bars = {s:series[s][i] for s in c["symbols"]}
        t = next(iter(bars.values())).t
        if (any(b.t != t for b in bars.values()) or t % self.step_ms
                or (st["last"] is not None and t != st["last"])):
            raise ValueError("时序重复或缺失，拒绝重复下单")
        self.clock = t
        opening = {s:b.o for s,b in bars.items()}
        close = {s:b.c for s,b in bars.items()}
        if st["day"] != day(t):
            st["dayStart"] = totals(st, st["prices"] or opening)[0]
            st["day"] = day(t)
        self._guard(opening)
        self.match(opening,{s:series[s][i-1].v for s in bars})
        self.clock = t+self.step_ms
        st.update(last=self.clock, prices=close, bars=st["bars"]+1)
        eq = self._guard(close)
        self._exit_orders(close)
        if not self._reduce_excess(close):
            self._plan(series,i,close)
        proof(st)
        _,cash,exposure = totals(st,close)
        row = {"ts": self.clock, "equity": money(eq), "cash": money(cash),
               "gross": (eq-cash)/eq if eq else 0, "exposure": exposure,
               "nav": {k:money(value(b,close)) for k,b in st["books"].items()}}
        return row, self.events
