"""Deterministic spot broker. Orders are reserved at decision time and matched once (IOC)."""
from __future__ import annotations

import math
from decimal import Decimal, ROUND_DOWN, ROUND_UP

from .market import HOUR

EPS = 1e-7


def quantize(number: float, decimals: int, up=False):
    return float(Decimal(str(number)).quantize(Decimal(1).scaleb(-decimals),
                                               rounding=ROUND_UP if up else ROUND_DOWN))


def slipped_price(price, bps, decimals, buying):
    """Apply quoted decimal bps before rounding once to a venue price tick.

    A binary product such as 44618 * .995 can fall just below an exact tick.
    Divide integers so the rounding decision never sees that intermediate.
    Prices and basis points have already been range-checked.
    """
    base, scale = Decimal(str(price)).as_integer_ratio()
    change, unit = Decimal(str(bps)).as_integer_ratio()
    unit *= 10000
    ticks = 10 ** decimals
    steps, remainder = divmod(base * (unit + change if buying else unit - change) * ticks,
                              scale * unit)
    if buying and remainder:
        steps += 1
    return steps / ticks


def money(x):
    return round(x, 8)


def value(book, prices):
    return book["cash"] + math.fsum(pos["qty"]*prices[s] for s,pos in book["positions"].items())


def totals(state, prices):
    exposure = {s:0.0 for s in prices}
    cash = state["reserve"]
    for book in state["books"].values():
        cash += book["cash"]
        for s,p in book["positions"].items():
            exposure[s] += p["qty"] * prices[s]
    return cash + math.fsum(exposure.values()), cash, exposure


def reserved(state, book_id):
    return money(sum(o["reserve"] for o in state["pending"] if o["book"] == book_id))


def proof(state):
    """Hard accounting invariants. Never continue after a broken reservation or short position."""
    ids, pending_sells, order_ids = set(), {}, set()
    if not math.isfinite(state["reserve"]) or state["reserve"] < -EPS:
        raise ValueError("保留现金异常")
    for order in state["pending"]:
        key = order["book"], order["symbol"]
        if (key in ids or order["book"] not in state["books"] or order["qty"] <= 0
                or order["oid"] in order_ids or order["due"] < order["placed"] or order["reference"] <= 0
                or not all(math.isfinite(order[n]) for n in ("qty","reference","reserve"))
                or order["side"] not in ("buy","sell") or order["reserve"] < 0
                or (order["side"]=="buy") != (order["reserve"]>0)):
            raise ValueError("在途订单冲突")
        ids.add(key)
        order_ids.add(order["oid"])
        if order["side"] == "sell":
            pending_sells[key] = order["qty"]
    for k,b in state["books"].items():
        if b.get("coolAfterExit") and b["status"]!="exiting":
            raise ValueError("止损退出状态异常")
        if b["status"]=="cooldown" and (type(b.get("eligible")) is not int or b["positions"]
                                        or any(o["book"]==k for o in state["pending"])):
            raise ValueError("冷却期不允许有持仓或委托")
        if not math.isfinite(b["cash"]) or b["cash"] < reserved(state,k)-EPS:
            raise ValueError("现金或冻结金额不符")
        for s,p in b["positions"].items():
            if (not math.isfinite(p["qty"]) or p["qty"] <= 0 or not math.isfinite(p["basis"])
                    or p["basis"] <= 0 or p["qty"] < pending_sells.get((k, s), 0)-EPS):
                raise ValueError("持仓成本或数量异常")
        if any(book == k and s not in b["positions"] for book,s in pending_sells):
            raise ValueError("待卖订单没有匹配持仓")
        lhs = b["cash"] + sum(p["basis"] for p in b["positions"].values())
        if abs(lhs - b["initial"] - b["realized"]) > 0.00001:
            raise ValueError("账本借贷不平")


class SpotBroker:
    def __init__(self, state, config, rules, *, legacy_prices=False):
        self.state, self.c, self.rules = state, config, rules
        self.legacy_prices = legacy_prices
        self.events = []

    def _price(self, price, places, buying):
        if self.legacy_prices:
            # Existing V2.0 accounts and reports must replay their original arithmetic.
            slip = self.c["slipBps"]/10000
            return quantize(price*(1+slip if buying else 1-slip), places, up=buying)
        return slipped_price(price, self.c["slipBps"], places, buying)

    def emit(self, kind, reason, **details):
        self.state["seq"] += 1
        e = dict(seq=self.state["seq"], ts=self.clock, kind=kind, reason=reason, **details)
        self.events.append(e)
        return e

    def cancel(self, reason, book=None, buys_only=False):
        keep = []
        for order in self.state["pending"]:
            if ((book is None or order["book"] == book)
                    and (not buys_only or order["side"] == "buy")):
                self.emit("cancel", reason, **order)
            else:
                keep.append(order)
        self.state["pending"] = keep

    def submit(self, key, s, side, amount, price, reason, emergency=False):
        # Amount is quote value including no fees. A buy must also have cash for all costs.
        c, st = self.c, self.state
        book = st["books"][key]
        rule = self.rules[s]
        if any(o["book"] == key and o["symbol"] == s for o in st["pending"]):
            return
        if len(st["pending"]) >= c["maxOrders"]:
            return
        buying = side == "buy"
        if buying and (st["status"] != "running" or book["status"] != "running"):
            return
        reserve = 0.0
        if buying:
            free = max(0, book["cash"] - reserved(st, key))
            # Include anticipated price impact and fee in the reservation. A worse gap can
            # still cause an IOC partial fill. Never borrow from a different book.
            estimated_px = self._price(price,rule["price"],True)
            amount = min(amount, free/(1+self.fee))
            qty = quantize(amount/estimated_px, rule["size"])
            reserve = min(free, money(qty*estimated_px*(1+self.fee) + 1e-8))
        else:
            held = book["positions"].get(s, {}).get("qty", 0)
            qty = quantize(min(held, amount/price+1e-12), rule["size"])
        if rule.get("maxQty"):
            qty = quantize(min(qty,rule["maxQty"]),rule["size"])
            if buying:
                reserve = min(reserve,money(qty*estimated_px*(1+self.fee)+1e-8))
        if qty <= 0 or qty < rule.get("minQty",0) or qty*price < rule["min"]:
            if not buying and held and emergency and not book.get("dust",{}).get(s):
                book.setdefault("dust", {})[s] = held
                self.emit("blocked", "余额低于最小下单额，保留残仓记录", book=key, symbol=s, qty=held)
            return
        st["counter"] += 1
        order = dict(oid=f"{st['id']}-{st['counter']:09d}", book=key, symbol=s, side=side,
                     qty=qty, reserve=reserve, reference=price, placed=self.clock, emergency=emergency,
                     due=self.clock + (0 if emergency else c["delay"]-1) * HOUR*c["hours"])
        st["pending"].append(order)
        self.emit("order", reason, **order)

    @property
    def fee(self):
        return self.c["feeBps"]/10000

    def room(self, prices, symbol):
        eq, cash, exp = totals(self.state, prices)
        # Protect caps after fee and adverse slippage, even when several books buy the same asset.
        haircut = 1 + self.fee + self.c["slipBps"]/10000 + .00001
        return max(0.0, min(eq*self.c["gross"]/100-(eq-cash),
                            eq*self.c["perAsset"]/100-exp[symbol],
                            eq*self.c["perOrder"]/100) / haircut)

    def match(self, prices, volumes):
        """Match only previously submitted intents. Use the preceding closed bar's volume."""
        st, c = self.state, self.c
        available = {s:v*c["participation"]/100 for s,v in volumes.items()}
        for order in sorted(st["pending"], key=lambda o:(o["side"]=="buy", not o["emergency"], o["oid"])):
            if order not in st["pending"] or order["due"] > self.clock:
                continue
            st["pending"].remove(order)
            key, s, side = order["book"], order["symbol"], order["side"]
            b = st["books"][key]
            buying = side == "buy"
            if buying and (b["status"] != "running" or st["status"] != "running"):
                self.emit("cancel", "风控冻结", **order)
                continue
            rule = self.rules[s]
            px = self._price(prices[s],rule["price"],buying)
            if px <= 0:
                self.emit("reject", "无法按价格精度成交", **order)
                continue
            qty = min(order["qty"], max(0, available[s]))
            if buying:
                free = min(order["reserve"], b["cash"]-reserved(st,key))
                qty = min(qty, free/(px*(1+self.fee)), self.room(prices,s)/px)
                # After the fill equity shrinks by the fee and price impact. Bound quantity exactly.
                eq, cash, exp = totals(st,prices)
                impact = max(0, px*(1+self.fee) - prices[s])
                for cap, used in ((c["perAsset"]/100,exp[s]), (c["gross"]/100,eq-cash)):
                    qty = min(qty, max(0, cap*eq-used)/(prices[s]+impact*cap))
            else:
                qty = min(qty, b["positions"].get(s, {}).get("qty",0))
            qty = quantize(max(qty,0), rule["size"])
            if qty <= 0 or qty < rule.get("minQty",0) or qty*px < rule["min"]:
                self.emit("reject", "流动性、现金、风险额度或交易精度不足", **order)
                continue
            cost, fee = money(qty*px), money(qty*px*self.fee)
            available[s] -= qty
            pnl = None
            if buying:
                pos = b["positions"].setdefault(s, {"qty":0.0, "basis":0.0})
                pos["qty"] = round(pos["qty"]+qty,rule["size"])
                pos["basis"] = money(pos["basis"]+cost+fee)
                b["cash"] = money(b["cash"]-cost-fee)
            else:
                pos = b["positions"][s]
                basis = money(pos["basis"] * qty/pos["qty"])
                pnl = money(cost-fee-basis)
                pos["qty"] = round(pos["qty"]-qty,rule["size"])
                pos["basis"] = money(pos["basis"]-basis)
                if not pos["qty"]:
                    del b["positions"][s]
                    b.get("dust",{}).pop(s,None)
                b["cash"] = money(b["cash"]+cost-fee)
                b["realized"] = money(b["realized"]+pnl)
                b["streak"] = b["streak"]+1 if pnl < 0 else 0
            b["fees"] = money(b["fees"]+fee)
            b["turnover"] = money(b["turnover"]+cost)
            b["fills"] += 1
            partial = qty < order["qty"]-1e-12
            self.emit("fill", "模拟部分成交" if partial else "模拟成交", oid=order["oid"], book=key,
                      symbol=s, side=side, qty=qty, price=px, cost=cost, fee=fee, pnl=pnl,
                      partial=partial, cash=b["cash"], slippage=money(abs(px-prices[s])*qty))
            if partial:
                rest = dict(order, qty=round(order["qty"]-qty,rule["size"]))
                self.emit("cancel", "IOC 撤销未成交部分", **rest)
            self.after_fill(prices)

    def after_fill(self, prices):
        """Portfolio implements the risk check before subsequent orders are matched."""
