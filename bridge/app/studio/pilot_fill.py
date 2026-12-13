"""Local BTC-only, top-of-book paper fills. No IO, subscriptions or venue orders."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP, ROUND_HALF_UP, localcontext

from .market import validate_rule

CN = timezone(timedelta(hours=8))
INITIAL = Decimal("10000")
FEE = Decimal("0.001")
SLIP = Decimal("0.0005")
UNIT = Decimal("0.00000001")
ZERO = Decimal(0)


def new_account():
    return dict(cash=10000., qty=0., avgPrice=0., basis=0., equity=10000., pnl=0., fees=0.,
                realized=0., peak=10000., exposurePct=0., fills=0, last=0., quoteTs=0, bid=0.,
                ask=0., day="", dayStart=10000., streak=0, lastFillTs=0)


def _num(x):
    if type(x) not in (int, float):
        raise ValueError("金额或行情字段类型无效")
    v = Decimal(str(x))
    if not v.is_finite() or abs(v) >= Decimal("1e20"):
        raise ValueError("金额或行情字段超出范围")
    return v


def _cash(x):
    return x.quantize(UNIT, rounding=ROUND_HALF_UP)


def validate(a):
    """Cash + unallocated cost basis is original capital plus net realised profit."""
    if not isinstance(a, dict) or not new_account().keys() <= a.keys():
        raise ValueError("BTC 模拟账本字段不完整")
    for k in ("fills", "quoteTs", "lastFillTs", "streak"):
        if type(a[k]) is not int or a[k] < 0:
            raise ValueError("模拟成交计数或报价时间无效")
    if (a["streak"] > a["fills"] or a["lastFillTs"] > a["quoteTs"]
            or not isinstance(a["day"], str)):
        raise ValueError("模拟账本记账顺序错误")
    d = {k: _num(a[k]) for k, default in new_account().items() if type(default) is float}
    if (any(v < 0 for k, v in d.items() if k not in ("pnl", "realized"))
            or d["equity"] <= 0 or d["dayStart"] <= 0 or d["peak"] < max(INITIAL, d["equity"])
            or bool(d["qty"]) != bool(d["basis"])
            or (a["quoteTs"] and not (0 < d["bid"] < d["ask"] and d["last"] > 0))
            or (d["qty"] and not a["quoteTs"])):
        raise ValueError("BTC 模拟资金、报价或持仓无效")
    held = d["qty"] * d["bid"]
    if (abs(d["basis"] + d["cash"] - INITIAL - d["realized"]) > UNIT
            or abs(d["avgPrice"] * d["qty"] - d["basis"]) > UNIT
            or (not d["qty"] and d["avgPrice"])
            or abs(d["cash"] + held - d["equity"]) > UNIT
            or abs(d["pnl"] + INITIAL - d["equity"]) > UNIT
            or abs(d["exposurePct"] - 100 * held / d["equity"]) > UNIT):
        raise ValueError("BTC 模拟账本对账失败")
    return True


def _quote(a, book, now):
    if (not isinstance(book, dict) or type(now) is not int or not 0 < now <= 253402214399999
            or type(book.get("ts")) is not int or not 0 < book["ts"] <= now + 1500
            or now - book["ts"] > 5000 or book["ts"] < a["quoteTs"]):
        raise ValueError("BTC 盘口时间无效、倒退或已过期")
    bid, ask, bq, aq = (_num(book.get(k)) for k in ("bid", "ask", "bidQty", "askQty"))
    last = _num(book["last"]) if "last" in book else (bid + ask) / 2
    if not (0 < bid < ask < 10**15 and 0 < last < 10**15 and 0 < min(bq, aq) <= max(bq, aq) < 10**18):
        raise ValueError("BTC 盘口价格交叉或数量异常")
    return bid, ask, bq, aq, last


def _mark(a, quote, ts, now):
    bid, ask, _, _, last = quote
    day = datetime.fromtimestamp(now // 1000, CN).date().isoformat()
    if day != a["day"]:
        # A gap across Beijing midnight is measured against the last observed equity.
        a.update(day=day, dayStart=a["equity"])
    held = _num(a["qty"]) * bid
    equity = _cash(_num(a["cash"]) + held)
    if equity <= 0:
        raise ValueError("模拟权益无效")
    a.update(bid=float(bid), ask=float(ask), last=float(last), quoteTs=ts,
             peak=max(a["peak"], float(equity)), equity=float(equity),
             pnl=float(equity - INITIAL), exposurePct=float(held * 100 / equity))
    validate(a)
    if equity <= _num(a["peak"]) * Decimal(".92"):
        return "账户自峰值回撤达到 8%"
    if equity <= _num(a["dayStart"]) * Decimal(".98"):
        return "北京时间单日亏损达到 2%"
    if a["streak"] >= 4:
        return "连续 4 笔卖出亏损"
    if held and held <= _num(a["basis"]) * Decimal(".94"):
        return "BTC 买一价较含费均价下跌达到 6%"
    return None


def mark(a, book, now):
    """Refresh the local account and report risk. The caller latches any stop."""
    with localcontext() as ctx:
        ctx.prec = 50
        validate(a)
        quote = _quote(a, book, now)
        updated = a.copy()
        reason = _mark(updated, quote, book["ts"], now)
        a.update(updated)
        return reason


def _fill(a, quote, ts, now, action, pct, rule, force):
    risk = _mark(a, quote, ts, now)

    def skip(note):
        return dict(note=note, fillSide=None, qty=0., price=0., fee=0., risk=risk)

    if action == "hold":
        return skip("保持当前仓位")
    buy = action == "buy"
    if risk and buy:
        return skip("已触发风控，禁止新增仓位")
    if ts <= a["lastFillTs"]:
        return skip("已使用该时刻盘口，等待新的买卖报价")
    bid, ask, bq, aq, _ = quote
    qty, cash, basis = (_num(a[k]) for k in ("qty", "cash", "basis"))
    target = Decimal(pct) / 100
    gap = target * _num(a["equity"]) - qty * bid
    if (buy and gap <= 0) or (not buy and gap >= 0):
        return skip("当前持仓已达到目标，或动作与目标方向不符")

    tick = Decimal(1).scaleb(-rule["price"])
    step = Decimal(1).scaleb(-rule["size"])
    px = ((ask * (1 + SLIP)).quantize(tick, rounding=ROUND_UP) if buy else
          (bid * (1 - SLIP)).quantize(tick, rounding=ROUND_DOWN))
    if px <= 0:
        return skip("按交易精度调整后的价格无效")
    # Target uses post-fee equity at the bid, not pre-trade equity.
    if buy:
        paid = px * (1 + FEE)
        if bid <= paid * Decimal(".94"):
            return skip("买卖价差及交易成本已达到持仓止损幅度，禁止新增仓位")
        desired = min(gap / (bid + target * (paid - bid)), cash / paid)
        available = aq
    else:
        received = px * (1 - FEE)
        desired = min(qty, -gap / (bid + target * (received - bid)))
        available = bq
    if rule.get("maxQty"):
        available = min(available, _num(rule["maxQty"]))
    units = min(available, desired).quantize(step, rounding=ROUND_DOWN)
    if buy:
        # Handle quote-currency rounding at an exact boundary conservatively.
        debit = _cash(units * px) + _cash(units * px * FEE)
        if debit > cash or (qty + units) * bid > target * _cash(cash - debit + (qty + units) * bid):
            units -= step
    tail = False
    if force and available >= qty and units != qty:
        units = qty
        tail = True
    if units <= 0:
        return skip("一档可成交数量或目标差额不足一个数量单位")
    if units < _num(rule.get("minQty", 0)) or units * px < _num(rule["min"]):
        if not (force and units == qty):
            return skip("一档深度或目标差额不足最小委托金额或数量")
        tail = True

    cost = _cash(units * px)
    fee = _cash(units * px * FEE)
    pnl = ZERO
    if buy:
        debit = cost + fee
        if cash < debit or cost <= 0:
            return skip("可用模拟余额不足或成交金额低于记账精度")
        cash -= debit
        qty += units
        basis += debit
        if qty * bid > target * _cash(cash + qty * bid):
            return skip("按当前成交精度会超过目标仓位")
    else:
        released = basis if units == qty else _cash(basis * units / qty)
        cash += cost - fee
        qty -= units
        basis -= released
        pnl = cost - fee - released
        a.update(realized=float(_num(a["realized"]) + pnl),
                 streak=a["streak"] + 1 if pnl < 0 else 0)

    a.update(cash=float(cash), qty=float(qty), basis=float(basis),
             avgPrice=float(basis / qty) if qty else 0.,
             fees=float(_num(a["fees"]) + fee), fills=a["fills"] + 1, lastFillTs=ts)
    risk = _mark(a, quote, ts, now) or risk
    note = "本地模拟买入 BTC" if buy else "本地模拟卖出 BTC"
    if available < desired:
        note += "，受一档深度或单笔数量上限限制，余量未成交"
    if tail:
        note += "，按模拟清仓规则处理尾差"
    return dict(note=note, fillSide=action, qty=float(units), price=float(px), fee=float(fee),
                realized=float(pnl), risk=risk, dust=tail)


def execute(a, book, now, decision, rules, *, force=False):
    """Mark and execute at most one local fill. Invalid inputs never mutate a."""
    if not isinstance(decision, dict) or type(force) is not bool:
        raise ValueError("模拟决策参数无效")
    action, pct = decision.get("action"), decision.get("targetPct")
    if (action not in ("buy", "sell", "hold") or type(pct) is not int or not 0 <= pct <= 5
            or force and (action != "sell" or pct != 0)):
        raise ValueError("动作、目标仓位或强制清仓参数无效")
    validate_rule(rules)
    with localcontext() as ctx:
        ctx.prec = 50
        validate(a)
        quote = _quote(a, book, now)
        updated = a.copy()
        result = _fill(updated, quote, book["ts"], now, action, pct, rules, force)
        validate(updated)
        a.update(updated)
        return result
