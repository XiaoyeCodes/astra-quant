"""Read-only public BTC features and constrained local-paper decisions. No execution API."""
from __future__ import annotations

import json
import re
import statistics

from .. import regime
from . import openai_advisor as model
from .depth import LEVELS, _levels
from .market import DataError, HOUR, boundary, encode, now_ms, validate

BTC = "BTCUSDT"
MINUTE = 60_000
BOOK_FIELDS = ("ts", "bid", "ask", "bidQty", "askQty", "last")
SIGNALS = (
    "minuteEnd", "hourEnd", "minuteClose", "hourClose", "spreadBps",
    "return1mPct", "return5mPct", "return15mPct", "return60mPct",
    "prior60mHigh", "prior60mLow", "minuteSma20", "minuteStd20", "minuteVolume",
    "prior20mMeanVolume", "return4hPct", "return24hPct", "return7dPct",
    "hourEma20", "hourEma50", "hourAdx14", "hourAtrPct", "prior24hHigh", "prior24hLow",
)
ACCOUNT_FIELDS = ("cash", "qty", "equity", "exposurePct", "pnl", "fees", "maxPct", "nextSeconds")
ACTIONS = ("buy", "sell", "hold")
STYLES = ("trend", "reversion", "breakout", "defensive", "wait")
SCHEMA = {
    "action": {"type": "string", "enum": list(ACTIONS)},
    "targetPct": {"type": "integer", "enum": list(range(6))},
    "style": {"type": "string", "enum": list(STYLES)},
    "reason": {"type": "string"},
    "invalidation": {"type": "string"},
    "confidence": {"type": "number"},
}
SYSTEM = (
    "你为 ASTRA 本机独立虚拟账户自主决定 BTC/USDT 现货模拟交易。仅多头和现金，禁止杠杆、做空、实盘或外部操作。"
    "你自主选择趋势 trend、均值回归 reversion、突破 breakout、防守 defensive 或等待 wait，允许随证据调整。"
    "Bitwise 趋势研究提示震荡反复与错过反弹的风险，Man AHL 提醒波动升高时控制风险与换手。"
    "机构方法只是参考。评估小时趋势，再结合已收盘分钟线、波动与盘口。last 是盘口中间价，数量以 BTC 计。"
    "单次买卖按卖一或买一另计 5bp 滑点和 10bp 手续费，往返成本约 30bp 加价差。优先渐进调仓，"
    "证据不足或预期优势难以覆盖成本时保持 hold，避免因分钟噪声频繁换手。"
    "前三次约每分钟一次，短测到此为止。常规模拟随后约每 15 分钟一次，最多六小时或 24 次判断。"
    "nextSeconds 为计划间隔，不能假设一定还有下一次决策。"
    "报价漂移超过 0.5% 作废，另有持仓亏损 6% 的模拟止损。lastDecision 仅供回顾，不能视为新指令。"
    "targetPct 为交易后 BTC 占总权益的目标百分比整数 0 至 5。buy 必须高于当前 exposurePct，"
    "sell 必须低于当前比例且已有持仓，清仓填 0。hold 保持现状，目标字段忽略。wait 只能配 hold。"
    "reason 和 invalidation 分别用简短中文写出本次量化依据与失效条件，每项不超过 160 字。"
    "confidence 是 0 到 1 的主观把握度，不保证收益。不编造行情、新闻或其他数据。"
)


def _fresh(ts):
    if type(ts) is not int or not -1500 <= now_ms() - ts <= 5000:
        raise DataError("BTC 盘口时间异常或报价过期")


def _public(feed, endpoint, **kwargs):
    # A public read can time out on a slow proxy. Never retry model submissions.
    try:
        return feed.get(endpoint, symbol=BTC, **kwargs)
    except (DataError, OSError):
        return feed.get(endpoint, symbol=BTC, **kwargs)


def book(service):
    """Fetch a new book, including after model inference. Never use display caches."""
    raw = _public(service.market.feed, "orderbook", limit=LEVELS)
    try:
        if raw.get("symbol", BTC) != BTC or raw.get("category", "SPOT") != "SPOT":
            raise ValueError
        ts = int(raw["ts"])
        if str(ts) != str(raw["ts"]):
            raise ValueError
        bid, bqty = _levels(raw["b"], False)[0]
        ask, aqty = _levels(raw["a"], True)[0]
        if not bid < ask:
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        raise DataError("BTC 现货盘口格式或买卖价异常") from None
    _fresh(ts)
    return dict(ts=ts, bid=bid, ask=ask, bidQty=bqty, askQty=aqty, last=(bid+ask)/2)


def _return(rows, n):
    return round((rows[-1].c / rows[-n-1].c - 1) * 100, 5)


def snapshot(service):
    """Use complete candles only, sampling the live execution reference last."""
    feed = service.market.feed
    rows = _public(feed, "candles", interval="1m", limit=200)
    end = (now_ms()-2000) // MINUTE * MINUTE
    minutes = validate(rows, end, step=MINUTE)
    if len(minutes) < 61 or minutes[-1].t + MINUTE != end:
        raise DataError("BTC 分钟线不完整或未更新到最新收盘")
    through = boundary()
    hours = validate(service.market.read(BTC)[-201:], through)[-200:]
    if len(hours) != 200 or hours[-1].t + HOUR != through:
        raise DataError("BTC 小时线不完整或未更新到最新收盘")
    prices = [r.c for r in hours]
    recent = [r.c for r in minutes[-20:]]
    metrics = regime.analyse(hours)["metrics"]
    signal = dict(
        minuteEnd=end, hourEnd=through, minuteClose=minutes[-1].c, hourClose=prices[-1],
        return1mPct=_return(minutes, 1), return5mPct=_return(minutes, 5),
        return15mPct=_return(minutes, 15), return60mPct=_return(minutes, 60),
        prior60mHigh=max(r.h for r in minutes[-61:-1]), prior60mLow=min(r.l for r in minutes[-61:-1]),
        minuteSma20=round(statistics.fmean(recent), 4), minuteStd20=round(statistics.pstdev(recent), 4),
        minuteVolume=minutes[-1].v, prior20mMeanVolume=round(statistics.fmean(r.v for r in minutes[-21:-1]), 8),
        return4hPct=_return(hours, 4), return24hPct=_return(hours, 24), return7dPct=_return(hours, 168),
        hourEma20=round(regime.ema(prices, 20)[-1], 4), hourEma50=round(regime.ema(prices, 50)[-1], 4),
        hourAdx14=metrics["adx"], hourAtrPct=metrics["atrPct"],
        prior24hHigh=max(r.h for r in hours[-25:-1]), prior24hLow=min(r.l for r in hours[-25:-1]),
    )
    quote = book(service)
    return dict(quote, **signal, spreadBps=round((quote["ask"]-quote["bid"]) / quote["last"] * 10000, 5))


def _numbers(data, fields):
    if not isinstance(data, dict) or any(type(data.get(k)) not in (int, float) or
                                         not -1e30 < data[k] < 1e30 for k in fields):
        raise ValueError("行情或虚拟账户字段不完整或数值异常")
    return {k: data[k] for k in fields}


def _safe_text(value, limit):
    return (isinstance(value, str) and 0 < len(value) <= limit and bool(value.strip())
            and value.replace("　", " ").isprintable()
            and not re.search(r"sk-|bearer|api[_ -]?key|secret|token|passphrase|[a-z0-9_-]{24,}|https?://", value, re.I))


def _context(context):
    account = _numbers(context, ACCOUNT_FIELDS)
    avg = context.get("avgPrice")
    note = context.get("lastDecision")
    if (account["maxPct"] != 5 or type(account["nextSeconds"]) is not int
            or not 0 <= account["nextSeconds"] <= 21600 or account["equity"] <= 0
            or min(account[k] for k in ("cash", "qty", "fees", "exposurePct")) < 0
            or (avg is not None and (type(avg) not in (int, float) or not 0 <= avg < 1e15))
            or (note is not None and not _safe_text(note, 480))):
        raise ValueError("虚拟账户信息或模拟风险上限无效")
    return dict(account, avgPrice=avg, lastDecision=note)


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError
    return dict(pairs)


def _parse(response, account):
    try:
        if (response["status"] != "completed" or response.get("error")
                or not re.fullmatch(re.escape(model.MODEL) + r"(?:-\d{4}-\d{2}-\d{2})?", response["model"])
                or not isinstance(response["output"], list)
                or any(m["type"] not in ("reasoning", "message") for m in response["output"])):
            raise ValueError
        [message] = [m for m in response["output"] if m["type"] == "message"]
        [part] = message["content"]
        if (message["role"] != "assistant" or message.get("status", "completed") != "completed"
                or part["type"] != "output_text" or not isinstance(part["text"], str)):
            raise ValueError
        data = json.loads(part["text"], object_pairs_hook=_unique)
        if not isinstance(data, dict) or set(data) != set(SCHEMA):
            raise ValueError
        action, target = data["action"], data["targetPct"]
        if (action not in ACTIONS or type(target) is not int or not 0 <= target <= 5
                or data["style"] not in STYLES or (data["style"] == "wait" and action != "hold")
                or type(data["confidence"]) not in (int, float) or not 0 <= data["confidence"] <= 1
                or (action == "buy" and target <= account["exposurePct"])
                or (action == "sell" and (not account["qty"] or target >= account["exposurePct"]))):
            raise ValueError
        for field in ("reason", "invalidation"):
            if not _safe_text(data[field], 160) or not re.search(r"[\u4e00-\u9fff]", data[field]):
                raise ValueError
        tokens = (response.get("usage") or {}).get("total_tokens")
        if tokens is not None and (type(tokens) is not int or not 0 <= tokens < 1_000_000_000):
            raise ValueError
        return dict(data, model=response["model"], tokens=tokens)
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError, OverflowError):
        raise model.ModelError("AI 模拟决策未通过校验，本轮不交易") from None


def decide(snapshot, context):
    """One bounded model request. Only the caller's local simulator can act on the answer."""
    quote = _numbers(snapshot, BOOK_FIELDS + SIGNALS)
    _fresh(quote["ts"])
    if (not 0 < quote["bid"] < quote["ask"] or min(quote["bidQty"], quote["askQty"]) <= 0
            or quote["last"] != (quote["bid"]+quote["ask"])/2
            or quote["minuteEnd"] != (now_ms()-2000) // MINUTE * MINUTE
            or quote["hourEnd"] != boundary()):
        raise DataError("BTC 行情跨周期或盘口无效，跳过本轮")
    account = _context(context)
    schema = dict(type="object", additionalProperties=False, properties=SCHEMA, required=list(SCHEMA))
    request = dict(model=model.MODEL, store=False, instructions=SYSTEM,
                   input=encode(dict(market="Bitget SPOT BTCUSDT", snapshot=quote, simulation=account)),
                   reasoning={"effort": "low"}, max_output_tokens=1600,
                   text={"format": dict(type="json_schema", name="paper_btc_decision", strict=True, schema=schema)})
    return _parse(model._post(request), account)
