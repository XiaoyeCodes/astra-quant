"""Observation-only GPT-6.3 Astra adapter. No exchange credentials, tools or order API."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import urllib.error
import urllib.request

from .. import llm, regime
from .btc_guard import HISTORY, diagnostic
from .market import HOUR, SYMBOLS, boundary, digest, now_ms
from .strategies import CATALOG

MODEL = "gpt-6.3-astra"
ENDPOINT = "https://api.openai.com/v1/responses"
BTC = "BTCUSDT"
BTC_BARS = HISTORY + 1
BTC_METHOD = "btcguard-next-24h-v1"
BTC_CHOICES = ("btcguard", "idle")
BTC_SYSTEM = (
    "你是 BTC/USDT 本地现货模拟的独立观察员。只根据已收盘的 BTC 小时线评估接下来 24 个完整小时的方向。"
    "Bitwise BITC 的双均线方案提示趋势过滤也可能错过反弹，Global X BTRN 曾使用分档敞口，"
    "Man AHL 的趋势研究重视波动上升时降风险和控制换手。多币研究结果不能套用到单币，期货基差策略不适用。"
    "只评估已固定的 btcguard 规则是否适应当前行情，证据不足可选 idle。区分策略适配、入场条件和 24 小时方向。"
    "不得改参数、输出订单或仓位指令、承诺收益或编造资料。regime 取 up 上行、down 下行、range 震荡或 volatile 剧烈波动。"
    "confidence 取 0 到 1 的主观把握程度。reasons 给出两到三条简短中文证据，fit 和 invalidation 各用一句简明中文。"
)
BTC_RULES = (
    "仅使用现货多头与现金。最近 720 根小时收盘首价初始化 EMA。快线 EMA240 超过慢线 EMA480 的 1.005 倍，"
    "且收盘高于快线及此前 168 小时最高价，才满足趋势入场条件。收盘低于慢线、快线低于慢线或收盘跌破"
    "此前 72 小时最低价时退出。按近 168 小时对数收益年化波动和 25% 目标波动率将策略资金比例向下取到"
    "25% 一档，最高 100%，不足一档保持现金。策略资金上限为模拟本金的 5%，持仓期间只减不加。"
    "下一根开盘模拟，单边手续费 10bp、滑点 5bp。"
)
SYSTEM = (
    "你是现货模拟平台的独立行情观察员。评估 BTC/USDT 当前趋势，以接下来 24 个完整小时的方向为观察目标。"
    "参考 BTC、ETH、SOL 的小时线和跨币种相对强弱。现价快照只用于识别盘中偏离，不能当作已经收盘或已经确认的突破。"
    "在提供的策略目录中只选一个适配当前环境的研究候选，说明何时失效。若证据不足、风险过大或矛盾，允许选 idle。"
    "策略适配与当前是否触发开仓信号分开。不得提供订单、仓位指令或收益承诺，不要补造新闻或指标。"
    "regime 取 up 上行、down 下行、range 震荡、volatile 剧烈波动。confidence 是 0 到 1 的主观把握程度，不是胜率。"
    "reasons 用两到三条简短中文，引用本次输入的量化证据。fit 和 invalidation 各用一句简明中文。"
)


class ModelError(llm.LLMError):
    """Only local, fixed descriptions may be surfaced to the Studio UI."""


def api_key():
    """Use a process secret, or a local profile reference. Never echo or cache its contents."""
    path = os.getenv("ASTRA_OPENAI_KEY_FILE", "").strip()
    if not path:
        key = os.getenv("OPENAI_API_KEY", "").strip()
    else:
        label = os.getenv("ASTRA_OPENAI_KEY_LABEL", "").strip()
        try:
            file = Path(path)
            if not label or not file.is_absolute() or file.stat().st_size > 256_000:
                return ""
            lines = file.read_text(encoding="utf-8-sig").splitlines()
            matches = [i for i, line in enumerate(lines) if line.strip() == label]
            if len(matches) != 1 or matches[0]+1 >= len(lines):
                return ""
            key = lines[matches[0]+1].strip()
        except (OSError, ValueError):
            return ""
    return key if re.fullmatch(r"sk-[a-zA-Z0-9_-]{20,500}", key) else ""


def hourly(market, *, btc_only=False):
    symbols = (BTC,) if btc_only else SYMBOLS
    count = BTC_BARS if btc_only else 200
    data = market.data(symbols, 1)
    end = boundary()
    bars = {s: data[s][-count:] for s in symbols}
    if any(len(v)!=count or v[-1].t+HOUR != end or
           any(y.t-x.t != HOUR for x,y in zip(v,v[1:])) for v in bars.values()):
        if btc_only:
            raise ValueError("需要 BTC 最近 721 根连续且已收盘的小时线")
        raise ValueError("需要 BTC、ETH、SOL 各 200 根连续且已更新的小时线")
    return bars


def _btc_input(bars):
    """One frozen, public tape. No account information or intrahour prices."""
    rows = bars[BTC]
    if set(bars) != {BTC} or len(rows) != BTC_BARS or any(
            b.t-a.t != HOUR for a,b in zip(rows,rows[1:])):
        raise ValueError("BTC 观察样本不完整")
    diag = diagnostic(rows)
    fields = ("close","fastEMA","slowEMA","priorHigh","priorLow","annualVolPct","tier","entry","exit")
    if any(type(diag[k]) not in (int,float,bool) or not math.isfinite(diag[k]) for k in fields):
        raise ValueError("BTC 诊断指标无效")
    end = rows[-1].t + HOUR
    features = dict(metrics=regime.analyse(rows[-200:])["metrics"],
                    diagnostic={k:diag[k] for k in fields},
                    returnPct={str(h):round((rows[-1].c/rows[-1-h].c-1)*100,3)
                               for h in (1,4,24,72,168,240,480,720)},
                    last12HourlyCloses=[b.c for b in rows[-12:]])
    return dict(market="Bitget SPOT",closedThroughUTC=datetime.fromtimestamp(end/1000,timezone.utc).isoformat(),
                observations={BTC:features},strategies={"btcguard":BTC_RULES,"idle":"观望"})


def public_input(bars, quotes=None):
    """Allowlist public numeric features. Never include the caller's portfolio or free-form fields."""
    end = bars[BTC][-1].t + HOUR
    stamp = now_ms()
    stats = {}
    for symbol in SYMBOLS:
        seq = bars[symbol]
        metrics = regime.analyse(seq)["metrics"]
        closes = [bar.c for bar in seq]
        row = dict(metrics=metrics, returnPct={str(h):round((closes[-1]/closes[-1-h]-1)*100,3)
                                              for h in (1,4,24,96,168)},
                   previous120hHigh=max(b.h for b in seq[-121:-1]),
                   previous60hLow=min(b.l for b in seq[-61:-1]),
                   last12HourlyCloses=closes[-12:])
        q = (quotes or {}).get(symbol)
        if (isinstance(q,dict) and q.get("status")=="ok" and q.get("symbol")==symbol
                and type(q.get("ts")) is int and 0 <= stamp-q["ts"] <= 5000 and q["ts"] >= end
                and type(q.get("last")) in (int,float) and math.isfinite(q["last"]) and q["last"]>0):
            row["intrahour"] = dict(last=q["last"], exchangeMs=q["ts"],
                                    sinceClosePct=round((q["last"]/closes[-1]-1)*100,3))
        stats[symbol]=row
    strategies = {k:dict(name=v["label"],hours=v["window"],rules=v["rules"]) for k,v in CATALOG.items()}
    strategies["idle"]=dict(name="观望",rules="等方向与波动风险更清晰再评估")
    return dict(market="Bitget SPOT",closedThroughUTC=datetime.fromtimestamp(end/1000,timezone.utc).isoformat(),
                observations=stats,strategies=strategies)


def _choices(btc_only):
    return BTC_CHOICES if btc_only else (*CATALOG,"idle")


def request_body(prompt, *, btc_only=False):
    properties={
        "regime":{"type":"string","enum":list(regime.LABELS)},
        "confidence":{"type":"number"},
        "strategy":{"type":"string","enum":list(_choices(btc_only))},
        "reasons":{"type":"array","items":{"type":"string"}},
        "fit":{"type":"string"},
        "invalidation":{"type":"string"},
    }
    schema=dict(type="object",properties=properties,required=list(properties),additionalProperties=False)
    return dict(model=MODEL,store=False,instructions=BTC_SYSTEM if btc_only else SYSTEM,input=prompt,
                reasoning={"effort":"low"},max_output_tokens=1600,
                text={"format":dict(type="json_schema",name="spot_observation",strict=True,schema=schema)})


def _post(body):
    key=api_key()
    if not key:
        raise ModelError("未配置可用的 OpenAI 项目密钥")
    req=urllib.request.Request(ENDPOINT, data=json.dumps(body,ensure_ascii=False,allow_nan=False).encode(),
                              headers={"Content-Type":"application/json","Authorization":"Bearer "+key})
    try:
        with urllib.request.build_opener(llm._NoRedirect()).open(req,timeout=75) as resp:
            return json.loads(resp.read(1_000_000))
    except urllib.error.HTTPError as exc:
        msg={400:"请求格式未被接受",401:"密钥验证失败",403:"项目权限不足",404:"项目无法访问指定模型",
             429:"额度不足或达到速率限制"}.get(exc.code,"请求失败")
        raise ModelError(f"OpenAI {msg}（HTTP {exc.code}）") from None
    except (OSError, ValueError, RecursionError):
        raise ModelError("OpenAI 连接失败或响应不可读取") from None


def parse_response(res, *, btc_only=False):
    bad=ModelError("模型输出不完整或未通过校验，本次不采纳")
    if not isinstance(res,dict) or res.get("status")!="completed" or res.get("error"):
        raise bad
    if not re.fullmatch(re.escape(MODEL)+r"(?:-\d{4}-\d{2}-\d{2})?",str(res.get("model",""))):
        raise ModelError("返回的模型与指定的 GPT-6.3 Astra 不一致")
    try:
        items=res["output"]
        if not isinstance(items,list) or any(m["type"] not in ("reasoning","message") for m in items):
            raise bad
        messages=[m for m in items if m["type"]=="message"]
        if len(messages)!=1 or messages[0].get("role")!="assistant" or messages[0].get("status","completed")!="completed":
            raise bad
        parts=messages[0]["content"]
        if len(parts)!=1 or parts[0]["type"]!="output_text":
            raise bad
        data=json.loads(parts[0]["text"])
        if not isinstance(data,dict) or set(data)!={"confidence","regime","strategy","reasons","fit","invalidation"}:
            raise bad
        if (type(data["confidence"]) not in (int,float) or not 0<=data["confidence"]<=1 or
                data["regime"] not in regime.LABELS or data["strategy"] not in _choices(btc_only) or
                not isinstance(data["reasons"],list) or not 1<=len(data["reasons"])<=3):
            raise bad
        phrases=[*data["reasons"],data["fit"],data["invalidation"]]
        if any(not isinstance(x,str) or not x.strip() or len(x)>240 or "sk-" in x for x in phrases):
            raise bad
        usage=res.get("usage") or {}
        stats={k:v for k,v in usage.items() if k in ("input_tokens","output_tokens","total_tokens")
               and type(v) is int and 0<=v<1_000_000_000}
        return dict(data,label=regime.LABELS[data["regime"]],model=res["model"],tokens=stats.get("total_tokens"),usage=stats)
    except (TypeError,ValueError,KeyError,IndexError,AttributeError,RecursionError):
        raise bad from None


async def classify(bars, quotes=None, *, btc_only=False):
    stamp=bars[BTC][-1].t+HOUR
    if stamp!=boundary():
        raise ValueError("行情已经跨小时，等待新收盘")
    public=_btc_input(bars) if btc_only else public_input(bars,quotes)
    prompt=json.dumps(public,ensure_ascii=False,separators=(",",":"),allow_nan=False)
    request=request_body(prompt,btc_only=btc_only)
    result=await asyncio.to_thread(_post,request)
    answer=parse_response(result,btc_only=btc_only)
    now=now_ms()
    if stamp!=boundary() or now//HOUR*HOUR!=stamp:
        raise ValueError("模型回复时已跨小时，本次不计入观察")
    answer["snapshot"]={s:item["intrahour"] for s,item in public["observations"].items() if "intrahour" in item}
    entry=(now//HOUR+1)*HOUR
    return dict(input={"system":request["instructions"],"prompt":prompt,"hash":digest(bars[BTC]),"marketsHash":digest(bars)},
                created=now,entry=entry,target=entry+24*HOUR,baseline=regime.analyse(bars[BTC][-200:])["regime"],
                answer=answer,method=BTC_METHOD if btc_only else "btc-next-24h-v1",feeBps=10,slipBps=5)
