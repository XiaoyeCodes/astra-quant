"""Pure end-of-window valuation for prefiltered Bitget UTA demo receipts.

The UTA SPOT example reports a positive fee deducted in ETH:
https://www.bitget.com/legacy-docs/uta/trade/Get-Order-Details
https://www.bitget.com/zh-CN/legacy-docs/uta/trade/Get-Order-Fills
This field is distinct from classic spot's signed totalFee. Never infer
a rebate from a negative UTA amount without additional venue evidence.
"""
from collections import defaultdict
from decimal import Decimal, InvalidOperation, localcontext


ASSETS = {"BTCUSDT": "BTC", "ETHUSDT": "ETH", "SOLUSDT": "SOL"}
NOTE = ("仅估算本次模拟委托对期末资产价值的影响。买入扣 USDT 并增加交易币，卖出相反，"
        "按 UTA 正手续费扣减对应币种，非零余额变动按期末公开现价折算。"
        "不含原有持仓的涨跌、其他交易和未来平仓成本，不能代表整个账户盈亏。")


def _decimal(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite() or not -36 <= number.as_tuple().exponent <= 36 or number.adjusted() > 36:
        return None
    return number


def _text(value):
    return format(value.normalize(), "f") if value else "0"


def summarize(rows, marks):
    """Use exactly one validated final or latest receipt per submitted intent.

    Inputs are local demo_follow.receipts snapshots and symbol -> closing price.
    Return JSON-safe decimal strings. Provisional counts retain confirmed partial
    fills, but any unresolved receipt suppresses the portfolio contribution.
    """
    with localcontext() as ctx:
        ctx.prec = 96
        return _summarize(rows, marks or {})


def _summarize(rows, marks):
    fees, deltas = defaultdict(Decimal), defaultdict(Decimal)
    deltas["USDT"] = Decimal(0)
    prices, problems = {}, []
    orders = filled_orders = fills = unresolved = 0
    seen = set()
    for row in rows:
        payload = row["plan"]["payload"]
        client = payload.get("clientOid")
        if client and client in seen:
            problems.append("同一委托出现多条回执")
            continue
        seen.add(client)
        orders += 1
        terminal = row["phase"] in ("filled", "cancelled")
        if not terminal:
            unresolved += 1
            problems.append("存在尚未确认终态的委托")
        coin = ASSETS.get(payload["symbol"])
        side = payload["side"]
        if coin is None or side not in ("buy", "sell"):
            problems.append("不支持的交易币种或方向")
        quantity = _decimal(row.get("filled", "0" if not terminal else None))
        value = _decimal(row.get("value", "0" if not terminal else None))
        ids = row.get("execIds", [])
        if (quantity is None or value is None or quantity < 0 or value < 0
                or bool(quantity) != bool(value) or bool(quantity) != bool(ids)
                or (row["phase"] == "filled" and not quantity)):
            problems.append("成交明细或累计金额不完整")
            continue
        if quantity:
            filled_orders += 1
            fills += len(ids)
            if not row.get("fees"):
                problems.append("成交手续费未核实")
            if coin and side in ("buy", "sell"):
                direction = 1 if side == "buy" else -1
                deltas[coin] += quantity * direction
                deltas["USDT"] -= value * direction
        for asset, raw in row.get("fees", {}).items():
            fee = _decimal(raw)
            if fee is None:
                problems.append("手续费数值无效")
                continue
            fees[asset] += fee
            if asset not in ASSETS.values() and asset != "USDT":
                problems.append("存在无法折算的手续费币种")
            elif fee < 0:
                problems.append("存在负手续费，需先向交易所确认字段含义")
            else:
                deltas[asset] -= fee

    net = deltas["USDT"]
    for symbol, asset in ASSETS.items():
        if not deltas.get(asset):
            continue
        price = _decimal(marks.get(symbol))
        if price is None or price <= 0:
            problems.append(f"{symbol} 缺少有效期末价格")
            continue
        prices[symbol] = _text(price)
        net += deltas[asset] * price
    return dict(orders=orders, filledOrders=filled_orders, fills=fills, unresolved=unresolved,
                fees={k: _text(v) for k, v in sorted(fees.items())},
                deltas={k: _text(v) for k, v in sorted(deltas.items())} if not problems else None,
                marks=prices, netUSDT=None if problems else _text(net),
                reason="，".join(dict.fromkeys(problems)) or None, note=NOTE)
