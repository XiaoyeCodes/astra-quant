"""Post-trade marks for fixed portfolios. This module never participates in a decision."""
from __future__ import annotations

import math

from .market import HOUR, DataError, digest
from .execution import money


class Drawdown:
    """Peak to later trough. Initial capital is the first peak."""

    def __init__(self,capital):
        self.peak=capital
        self.when=None
        self.worst=dict(drawdown=0.,peak=capital,trough=capital,peakTime=None,troughTime=None)

    def mark(self,when,high,low):
        if high>self.peak:
            self.peak=high
            self.when=when
        decline=1-low/self.peak
        if decline>self.worst["drawdown"]:
            self.worst=dict(drawdown=decline,peak=self.peak,trough=low,peakTime=self.when,troughTime=when)


def examine(c,series,rows):
    """Reprice each post-open inventory using only the hours inside its holding bar.

    Fills in the close-bar engine occur at the open. Between that open and the
    end of the strategy bar there is no change in cash or quantity. The simulated
    high-then-low path deliberately assumes synchronous extremes. It is a stress
    case, not an observation or a re-simulation of protective orders.
    """
    hours,assumed=c["hours"],c["capital"]
    symbols=c["symbols"]
    if (not rows or set(series)!=set(symbols) or
            any(len(series[s])!=hours*len(rows) for s in symbols)):
        raise DataError("逐小时行情与账户记录长度不同")
    start=rows[0]["ts"]-hours*HOUR
    if start%(hours*HOUR):
        raise DataError("研究区间未按策略周期对齐")
    closes=Drawdown(assumed)
    hourly=Drawdown(assumed)
    pressure=Drawdown(assumed)
    active=0
    for i,row in enumerate(rows):
        left=i*hours
        right=left+hours
        if row["ts"]!=start+right*HOUR or set(row["exposure"])!=set(symbols):
            raise DataError("研究时点或持仓标的与小时行情不符")
        cash=row["cash"]
        holding={s:row["exposure"][s]/series[s][right-1].c for s in symbols}
        if (not math.isfinite(cash) or cash < -1e-7
                or any(not math.isfinite(q) or q<0 for q in holding.values())):
            raise DataError("盘中估值仅支持非负现货头寸")
        if any(holding.values()):
            active+=hours
        for j in range(left,right):
            t=start+j*HOUR
            if any(series[s][j].t!=t for s in symbols):
                raise DataError("小时行情未对齐或中间有缺口")
            close=money(cash+math.fsum(holding[s]*series[s][j].c for s in symbols))
            if j==right-1:
                if abs(close-row["equity"])>1e-6:
                    raise DataError("逐小时估值无法还原策略收盘权益")
                # Preserve the exact recorded rounding at each strategy close.
                close=row["equity"]
            hourly.mark(t+HOUR,close,close)
            high=money(cash+math.fsum(holding[s]*series[s][j].h for s in symbols))
            low=money(cash+math.fsum(holding[s]*series[s][j].l for s in symbols))
            pressure.mark(t,max(high,close),min(low,close))
        closes.mark(row["ts"],close,close)
    return dict(start=start,end=rows[-1]["ts"],hours=hours,count=hours*len(rows),
                investedHours=active,historyHash=digest(series),
                strategy=closes.worst,hourly=hourly.worst,stress=pressure.worst)
