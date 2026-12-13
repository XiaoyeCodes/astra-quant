"""Causal spot strategies. Each decision sees closed bars through the current index only."""
from __future__ import annotations

import math
import statistics
from copy import deepcopy

from . import btc_guard
from .market import SYMBOLS


CATALOG = {
    "trend": {
        "label": "通道突破", "window": 120,
        "thesis": "趋势延续时用突破入场，价格跌出较短通道即退出。",
        "rules": "收盘高于此前 N 根最高价时持有，低于此前 N/2 根最低价退出，否则维持。单币种。",
        "risk": "横盘时可能反复止损，跳空可能穿过退出价。"},
    "revert": {
        "label": "均值回归", "window": 48,
        "thesis": "短期偏离可能回到局部均值，避开部分持续下跌。",
        "rules": "此前 N 根收盘均值下方 2 个标准差买入，回到均值退出。跌幅超过 8% 时不持仓。",
        "risk": "快速下跌时均值可能持续下移。"},
    "rotation": {
        "label": "相对动量", "window": 168,
        "thesis": "上涨阶段用跨币种强弱排序，弱势期保留现金。",
        "rules": "每 N/7 根比较 N 根涨幅，只持有排名第一且涨幅超过 1% 的币种。无合格标的则退出。",
        "risk": "币种相关性高，动量反转和换仓成本可能抵消收益。"},
    "balance": {
        "label": "波动率再平衡", "window": 96,
        "thesis": "按各资产近期波动的倒数分配资金，限制单一高波动资产的影响。",
        "rules": "每 N/4 根计算过去 N 根对数收益波动率，以倒数归一化配置。小额偏移不交易。",
        "risk": "波动率突变和相关性上升时不能保证分散风险。"},
    "grid": {
        "label": "分层目标仓位", "window": 72,
        "thesis": "围绕滚动均价分层调整仓位，测试震荡假设。",
        "rules": "均价附近半仓。以过去 N 根波动为间距，偏离一层增减 20%。跌破均价 10% 清空。按下一根开盘模拟。",
        "risk": "与旧版挂单网格规则不同，趋势市存在逆势风险。"},
}


ALL_RULES = {**CATALOG, btc_guard.ID: btc_guard.SPEC}


def default_config():
    return {
        "capital": 10000.0, "hours": 1, "symbols": list(SYMBOLS),
        "feeBps": 10, "slipBps": 5, "delay": 1, "participation": 0.5,
        "gross": 80, "perAsset": 45, "perOrder": 12, "loss": 10,
        "drawdown": 8, "daily": 4, "bookDrawdown": 12, "stop": 6,
        "lossStreak": 4, "band": 3, "maxOrders": 12,
        "books": [
            {"id": "trend", "symbol": "BTCUSDT", "weight": 30, "window": 120},
            {"id": "rotation", "symbol": "ETHUSDT", "weight": 25, "window": 168},
            {"id": "balance", "symbol": "SOLUSDT", "weight": 25, "window": 96},
        ],
    }


def _number(v, lo, hi, name, integer=False):
    if (isinstance(v, bool) or not isinstance(v, (float, int)) or not lo <= v <= hi
            or not math.isfinite(v) or (integer and not isinstance(v, int))):
        raise ValueError(f"{name} 超出范围 {lo}–{hi}" + ("，需整数" if integer else ""))
    return v


LIMITS = {
    "capital": (100, 10_000_000), "feeBps": (0, 200), "slipBps": (0, 500),
    "delay": (1, 5, True), "participation": (0.001, 5), "gross": (1, 100),
    "perAsset": (1, 100), "perOrder": (0.1, 100), "loss": (0.1, 90),
    "drawdown": (0.1, 90), "daily": (0.1, 50), "bookDrawdown": (0.1, 90),
    "stop": (0.1, 90), "lossStreak": (1, 50, True),
    "band": (0.1, 25), "maxOrders": (1, 30, True),
}


def checked(raw):
    if not isinstance(raw, dict):
        raise ValueError("方案需为对象")
    c = default_config()
    if set(raw) - set(c) - {"cooldown"}:
        raise ValueError("存在未知配置项")
    c.update(deepcopy(raw))
    wait=_number(c.get("cooldown",0),0,720,"cooldown",True)
    if not wait:
        c.pop("cooldown",None)  # Preserve the fingerprint of permanently stopped V2 configurations.
    for name, (lo, hi, *integer) in LIMITS.items():
        _number(c[name], lo, hi, name, bool(integer))
    if type(c["hours"]) is not int or c["hours"] not in (1, 4, 24):
        raise ValueError("请选择 1 小时、4 小时或日线")
    syms = c["symbols"]
    if (not isinstance(syms, list) or not syms or any(s not in SYMBOLS for s in syms)
            or len(set(syms)) != len(syms)):
        raise ValueError("交易对重复或不在开放列表")
    if not isinstance(c["books"], list) or not 1 <= len(c["books"]) <= len(CATALOG):
        raise ValueError("至少选择一套策略")
    seen = set()
    for b in c["books"]:
        if not isinstance(b, dict) or set(b) != {"id", "symbol", "weight", "window"}:
            raise ValueError("每个策略需提供类型、标的、资金占比和观察期")
        k = b["id"]
        if not isinstance(k, str) or k not in ALL_RULES or k in seen or b["symbol"] not in syms:
            raise ValueError("策略重复、未知或标的无效")
        if k == btc_guard.ID and (syms != [btc_guard.SYMBOL] or len(c["books"]) != 1 or c["hours"] != 1):
            raise ValueError("BTC 趋势与波动控制仅适用于单独的 BTCUSDT 小时模拟账户")
        seen.add(k)
        _number(b["weight"], 1, 100, "资金比例")
        _number(b["window"], 12, 720, "观察期", True)
    if sum(b["weight"] for b in c["books"]) > 100:
        raise ValueError("分配资金超过本金")
    return c


def new_config(raw):
    """Canonicalise new user requests only. Keep old identities valid on replay.

    JS serialises 10000.0 as 10000, Python retains the trailing .0 in JSON.
    Both describe the same amount of cash. Don't sort the declared books or
    market symbols as that would change order priority and tie breaking.
    """
    c=checked(raw)
    c["capital"]=float(c["capital"])
    for name in LIMITS:
        if name!="capital" and type(c[name]) is float and c[name].is_integer():
            c[name]=int(c[name])
    for book in c["books"]:
        if type(book["weight"]) is float and book["weight"].is_integer():
            book["weight"]=int(book["weight"])
    return c


def warmup(c):
    if c["books"][0]["id"] == btc_guard.ID:
        return btc_guard.HISTORY + 1
    return max(b["window"] for b in c["books"]) + 1


def volatility(rows, i, n):
    # Log returns, trailing only. The floor prevents a flat series from taking the full budget.
    return max(0.001, statistics.pstdev(
        math.log(rows[j].c/rows[j-1].c) for j in range(i-n+1, i+1)))


def targets(spec, series, i, previous):
    """Fraction of this independent book's equity. No leverage, no shorting."""
    k, s, n = spec["id"], spec["symbol"], spec["window"]
    if i < n:
        raise ValueError("策略预热期不足")
    if k == btc_guard.ID:
        return btc_guard.target(series[s][max(0, i - btc_guard.HISTORY):i+1], n, previous)
    current = series[s][i]
    ts = current.t
    if k in ("rotation", "balance"):
        interval = max(1, n // (7 if k == "rotation" else 4))
        step = ts - series[s][i-1].t
        if previous is not None and (ts//step) % interval:
            return previous, "等待再平衡时点"
        if k == "rotation":
            ranking = {sym: bars[i].c/bars[i-n].c-1 for sym,bars in series.items()}
            best = max(ranking, key=ranking.get)
            return ({best: 1.0} if ranking[best] > .01 else {}), f"强度最高 {best} {ranking[best]:+.2%}"
        inv = {sym: 1/volatility(bars, i, n) for sym,bars in series.items()}
        return {sym: w/sum(inv.values()) for sym,w in inv.items()}, "按历史波动倒数分配"
    window = series[s][i-n:i]
    if k == "trend":
        if current.c > max(b.h for b in window):
            return {s: 1.0}, "突破上轨"
        if current.c < min(b.l for b in window[-(n//2):]):
            return {}, "跌破退出通道"
        return previous or {}, "通道内维持"
    mean = statistics.fmean(b.c for b in window)
    if k == "revert":
        dev = math.sqrt(sum((b.c-mean)**2 for b in window)/n)
        if current.c < mean*.92 or current.c >= mean:
            return {}, "跌幅保护或已回归均值"
        if dev > 0 and current.c <= mean-2*dev:
            return {s: 1.0}, "低于均值两个标准差"
        return previous or {}, "等待回归"
    if k == "grid":
        if current.c < mean*.9:
            return {}, "跌破区间"
        tick = max(0.01, 2*volatility(series[s], i, n))
        level = round((current.c/mean-1)/tick)
        weight = min(1.0, max(0.0, 0.5 - level*.2))
        return ({s: weight} if weight else {}), f"均价偏移 {level:+d} 层"
    raise ValueError("未知策略")
