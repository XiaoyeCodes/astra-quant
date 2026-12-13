"""Fixed, spot-only BTC trend hypothesis (Dec 2026). No network or mutable model state."""
from __future__ import annotations

import math

from .market import HOUR, boundary

ID = "btcguard"
SYMBOL = "BTCUSDT"
HISTORY = 720
SPEC = {
    "label": "BTC 趋势与波动控制",
    "window": 168,
    "thesis": "只在上升趋势与通道突破同时确认时参与，风险升高时降低持仓。",
    "rules": "仅 BTC 现货 1 小时。近 720 根收盘计算 EMA240/480，快线高出慢线超过 0.5%，"
             "收盘高于快线并突破此前 N 根最高价才入场。收盘低于慢线、快线低于慢线或"
             "跌破此前 72 根最低价即退出。以 25% 除以 168 小时年化波动，向下取整到"
             "策略资金的 25% 一档，最多 100%。持有期间只降档，不加仓。",
    "risk": "可能错过反弹，震荡时会有假突破。波动率滞后，止损和仓位上限不能消除跳空风险。",
}


def config():
    # Called by the local UI. Keep this separate from the historical five-rule benchmark.
    from .strategies import new_config
    return new_config(dict(capital=10000, symbols=[SYMBOL], hours=1,
                           books=[dict(id=ID, symbol=SYMBOL, weight=5, window=168)],
                           gross=5, perAsset=5, perOrder=5, daily=2, drawdown=8,
                           bookDrawdown=12, stop=6, cooldown=24, band=3))


def diagnostic(rows, breakout=168):
    """rows ends at the decision close. No reference to the next open or unfinished candle."""
    if len(rows) < HISTORY + 1 or not 12 <= breakout <= HISTORY:
        raise ValueError("BTC 趋势策略缺少小时线预热")
    if rows[-1].t - rows[-HISTORY-1].t != HISTORY * HOUR:
        raise ValueError("BTC 趋势策略需要连续小时线")
    # Use a bounded seed so a shorter live tape and a multi-year offline run agree exactly.
    fast = slow = rows[-HISTORY].c
    a, b = 2 / 241, 2 / 481
    for r in rows[1-HISTORY:]:
        fast += a * (r.c - fast)
        slow += b * (r.c - slow)
    high = max(r.h for r in rows[-1-breakout:-1])
    low = min(r.l for r in rows[-73:-1])
    close = rows[-1].c
    moves = [math.log(y.c / x.c) for x, y in zip(rows[-169:-1], rows[-168:])]
    mean = math.fsum(moves) / 168
    vol = math.sqrt(math.fsum((r - mean)**2 for r in moves) * (365 * 24 / 167))
    if not all(math.isfinite(x) for x in (fast, slow, high, low, close, vol)):
        raise ValueError("BTC 行情指标无效")
    tier = math.floor(4 * min(1., .25 / vol)) / 4 if vol else 1.
    return dict(fastEMA=fast, slowEMA=slow, priorHigh=high, priorLow=low,
                annualVolPct=vol * 100, tier=tier, close=close, asOf=rows[-1].t + HOUR,
                entry=fast > slow * 1.005 and close > fast and close > high and tier > 0,
                exit=close < slow or fast < slow or close < low or tier == 0)


def target(rows, breakout, previous):
    signal = diagnostic(rows, breakout)
    if previous:
        if signal["exit"]:
            return {}, "BTC 趋势退出或波动超过可参与上限"
        level = min(previous[SYMBOL], signal["tier"])
        return {SYMBOL: level}, "BTC 波动升高降档" if level < previous[SYMBOL] else "保持 BTC 档位"
    if signal["entry"]:
        return {SYMBOL: signal["tier"]}, f"BTC 双均线转强并突破前 {breakout} 小时上轨"
    return {}, "等待 BTC 双均线、通道和波动条件同时成立"


def active_ids(records):
    return [d["id"] for d in records if d["mode"] == "paper" and not d.get("archived")
            and d["state"]["status"] == "running" and ID in d["state"]["books"]]


def panel(market, records):
    ids = active_ids(records)
    signal = None
    try:
        rows = market.read(SYMBOL)
        if len(rows) > HISTORY and rows[-1].t + HOUR == boundary():
            signal = diagnostic(rows)
    except (ValueError, ArithmeticError, OSError):
        pass
    return dict(id=ID, spec=SPEC, defaults=config(), active=bool(ids),
                accounts=ids, runId=ids[0] if ids else None, signal=signal)
