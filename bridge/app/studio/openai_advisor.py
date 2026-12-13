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
from .market import HOUR, SYMBOLS, boundary, digest, now_ms
from .strategies import CATALOG

MODEL = "gpt-6.3-astra"
ENDPOINT = "https://api.openai.com/v1/responses"
BTC = "BTCUSDT"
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


def hourly(market):
    data = market.data(SYMBOLS, 1)
    end = boundary()
    bars = {s: data[s][-200:] for s in SYMBOLS}
    if any(len(v)!=200 or v[-1].t+HOUR != end or
           any(y.t-x.t != HOUR for x,y in zip(v,v[1:])) for v in bars.values()):
        raise ValueError("需要 BTC、ETH、SOL 各 200 根连续且已更新的小时线")
    return bars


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


def request_body(prompt):
    properties={
        "regime":{"type":"string","enum":list(regime.LABELS)},
        "confidence":{"type":"number"},
        "strategy":{"type":"string","enum":[*CATALOG,"idle"]},
        "reasons":{"type":"array","items":{"type":"string"}},
        "fit":{"type":"string"},
        "invalidation":{"type":"string"},
    }
    schema=dict(type="object",properties=properties,required=list(properties),additionalProperties=False)
    return dict(model=MODEL,store=False,instructions=SYSTEM,input=prompt,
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


def parse_response(res):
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
                data["regime"] not in regime.LABELS or data["strategy"] not in (*CATALOG,"idle") or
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


async def classify(bars, quotes=None):
    stamp=bars[BTC][-1].t+HOUR
    if stamp!=boundary():
        raise ValueError("行情已经跨小时，等待新收盘")
    public=public_input(bars,quotes)
    prompt=json.dumps(public,ensure_ascii=False,separators=(",",":"),allow_nan=False)
    result=await asyncio.to_thread(_post,request_body(prompt))
    answer=parse_response(result)
    now=now_ms()
    if stamp!=boundary() or now//HOUR*HOUR!=stamp:
        raise ValueError("模型回复时已跨小时，本次不计入观察")
    answer["snapshot"]={s:item["intrahour"] for s,item in public["observations"].items() if "intrahour" in item}
    entry=(now//HOUR+1)*HOUR
    return dict(input={"system":SYSTEM,"prompt":prompt,"hash":digest(bars[BTC]),"marketsHash":digest(bars)},
                created=now,entry=entry,target=entry+24*HOUR,baseline=regime.analyse(bars[BTC])["regime"],
                answer=answer,method="btc-next-24h-v1",feeBps=10,slipBps=5)
