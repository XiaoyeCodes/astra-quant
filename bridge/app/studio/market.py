"""Public Bitget spot data. One UTC hourly timeline, immutable closed candles."""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

HOUR = 3600_000
SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
# Conservative static backtest assumptions, replaced by a frozen instrument snapshot when available.
DEFAULT_RULES = {
    "BTCUSDT": {"price": 2, "size": 6, "min": 5.0},
    "ETHUSDT": {"price": 2, "size": 4, "min": 5.0},
    "SOLUSDT": {"price": 2, "size": 4, "min": 5.0},
}


class DataError(ValueError):
    pass


def validate_rule(rule):
    """Verify a cached snapshot too. Never silently fall back after corrupt input."""
    if (not isinstance(rule,dict) or not {"price","size","min"} <= rule.keys()
            or set(rule)-{"price","size","min","minQty","maxQty"}):
        raise DataError("交易规则字段不完整")
    for key in ("price","size"):
        if type(rule[key]) is not int or not 0 <= rule[key] <= 10:
            raise DataError("价格或数量精度异常")
    for key in ("min","minQty","maxQty"):
        n=rule.get(key,0)
        if type(n) not in (int,float) or not 0 <= n < 1e15:
            raise DataError("交易金额或数量限制异常")
    if (not 0 < rule["min"] < 1e6 or
            rule.get("maxQty") and rule["maxQty"] < rule.get("minQty",0)):
        raise DataError("最小金额或数量范围无效")
    return rule


class Bar(NamedTuple):
    t: int
    o: float
    h: float
    l: float
    c: float
    v: float


def now_ms():
    return time.time_ns() // 1_000_000


def boundary():
    # Allow the venue a short grace period to finalise the just closed bar.
    return (now_ms() - 15_000) // HOUR * HOUR


def encode(value):
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def atomic(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as f:
            tmp = Path(f.name)
            f.write(encode(value))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def validate(rows, end, *, step=HOUR):
    if step not in (HOUR, 60_000):
        raise DataError("未知行情间隔")
    if not isinstance(rows,(list,tuple)):
        raise DataError("K 线应为数组")
    bars = []
    for row in rows:
        try:
            if not isinstance(row, (list, tuple)) or len(row) < 6 or any(isinstance(x, bool) for x in row[:6]):
                raise DataError("字段不足")
            b = Bar(int(row[0]), *(float(v) for v in row[1:6]))
            if b.t != float(row[0]) or b.t % step or b.t < 0:
                raise DataError("时标无效")
        except (TypeError, OverflowError, ValueError) as exc:
            raise DataError("K 线格式无效") from exc
        if not (all(math.isfinite(x) for x in b[1:]) and 1e-10 <= b.l <= min(b.o, b.c)
                and max(b.o, b.c) <= b.h < 1e15 and 0 <= b.v < 1e18):
            raise DataError(f"{b.t} 行情数值无效")
        if b.t + step <= end:
            bars.append(b)
    bars.sort()
    for x, y in zip(bars, bars[1:]):
        if y.t != x.t + step:
            unit = "小时" if step==HOUR else "分钟"
            raise DataError(f"{unit}数据重复或缺失，位置 {x.t} → {y.t}")
    return bars


def aggregate(rows, hours):
    if hours not in (1, 4, 24):
        raise DataError("仅支持 UTC 1h、4h、1d")
    if hours == 1:
        return rows
    if not rows:
        return []
    offset = (-rows[0].t // HOUR) % hours
    result = []
    for i in range(offset, len(rows) - hours + 1, hours):
        group = rows[i:i+hours]
        result.append(Bar(group[0].t, group[0].o, max(b.h for b in group), min(b.l for b in group),
                          group[-1].c, sum(b.v for b in group)))
    return result


def align(series, hours=1, start=None, end=None):
    """Only trim non-overlapping tails. Never forward-fill missing market data."""
    if not series or any(not bars for bars in series.values()):
        raise DataError("缺少本地行情，请同步后再试")
    first = max([bars[0].t for bars in series.values()] + [start or 0])
    last = min(bars[-1].t + HOUR for bars in series.values())
    if end is not None:
        last = min(last, end)
    out = {s: aggregate(bars[(first-bars[0].t)//HOUR:(last-bars[0].t)//HOUR], hours)
           for s, bars in series.items()}
    if first >= last or any(not rows for rows in out.values()):
        raise DataError("缺少共同时间区间")
    reference = next(iter(out.values()))
    if any(len(v) != len(reference) or v[0].t != reference[0].t or v[-1].t != reference[-1].t
           or any(b.t - a.t != HOUR * hours for a, b in zip(v, v[1:])) for v in out.values()):
        raise DataError("行情未对齐")
    return out


class PublicFeed:
    base = "https://api.bitget.com/api/v3/market/"
    _rate = threading.Lock()
    _last_call = 0.0

    def __init__(self, proxy=""):
        self.proxy = proxy

    def get(self, endpoint, **params):
        if endpoint not in ("instruments", "candles", "history-candles", "tickers","orderbook"):
            raise DataError("仅允许公开行情")
        depth=endpoint=="orderbook"
        if depth and (set(params)!={"symbol","limit"} or params["symbol"] not in SYMBOLS or params["limit"]!=20):
            raise DataError("盘口只允许公开标的和 20 档")
        url = self.base + endpoint + "?" + urllib.parse.urlencode(dict(category="SPOT", **params))
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"https": self.proxy}) if self.proxy
                                             else urllib.request.ProxyHandler())
        display_only = depth or endpoint=="tickers" or (endpoint=="candles" and params.get("interval")=="1m")
        attempts=1 if display_only else 4
        for n in range(attempts):
            with self._rate:
                time.sleep(max(0, self._last_call + 0.12 - time.monotonic()))
                PublicFeed._last_call = time.monotonic()
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "ASTRA/2.0"})
                with opener.open(req, timeout=4 if display_only else 9) as response:
                    payload = json.loads(response.read(2_000_000))
                if not isinstance(payload,dict):
                    raise DataError("交易所返回格式不正确")
                if payload.get("code") == "00000" and isinstance(payload.get("data"), dict if depth else list):
                    return payload["data"]
                if payload.get("code") not in ("429", "40010", "40725"):
                    raise DataError("公开行情请求被交易所拒绝")
            except (OSError, json.JSONDecodeError, urllib.error.URLError,UnicodeError,RecursionError):
                pass
            if n+1 < attempts:
                time.sleep(2 ** n)
        raise DataError("公开行情暂不可用，检查代理和网络后重试")

    def rules(self, symbol):
        info = next((x for x in self.get("instruments",symbol=symbol)
                     if isinstance(x,dict) and x.get("symbol")==symbol),{})
        if (info.get("status")!="online" or info.get("category")!="SPOT"
                or info.get("quoteCoin")!="USDT" or info.get("baseCoin")!=symbol[:-4]):
            raise DataError(f"{symbol} 未开放交易")
        try:
            rule = {"price":int(info["pricePrecision"]), "size":int(info["quantityPrecision"]),
                    "min":float(info["minOrderAmount"]), "minQty":float(info["minOrderQty"]),
                    "maxQty":float(info.get("maxOrderQty") or 0)}
        except (TypeError,ValueError,KeyError,OverflowError):
            raise DataError("交易精度或最小金额异常") from None
        return validate_rule(rule)

    def segment(self, symbol, start, end):
        """Fetch backwards by timestamp. A page may contain the boundary candle."""
        out = {}
        cursor = end
        while cursor > start:
            data = self.get("history-candles", symbol=symbol, interval="1H", endTime=cursor,
                            limit=min(100, (cursor-start)//HOUR + 1))
            page = validate(data, cursor)
            if not page:
                raise DataError(f"{symbol} 未返回 {cursor} 之前的数据")
            for b in page:
                if start <= b.t < end:
                    out[b.t] = b
            cursor = page[0].t
        if len(out) != (end-start)//HOUR:
            raise DataError(f"{symbol} 行情有缺口，请稍后重试")
        return validate(list(out.values()), end)


class Market:
    """Reader for the existing data/candles archive plus a separate, write-on-success V2 cache."""

    _inputs = [*(s+".json" for s in SYMBOLS),"instruments.json"]
    _commit = [*_inputs,"checksums.json"]

    def __init__(self, root, feed=None):
        self.root = Path(root)
        self.feed = feed or PublicFeed()
        self.folder = self.root / "studio" / "market"
        self.lock = threading.Lock()
        self._cache = {}
        self._read_lock = threading.RLock()

    def path(self, symbol):
        if symbol not in SYMBOLS:
            raise DataError("交易对未开放")
        return self.folder / f"{symbol}.json"

    @staticmethod
    def _hash(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    @staticmethod
    def _manifest(path, names):
        try:
            values=json.loads(path.read_bytes())
            if (not isinstance(values,dict) or set(values)!=set(names)
                    or any(not isinstance(x,str) or len(x)!=64 for x in values.values())):
                raise ValueError
            return values
        except (ValueError,TypeError,RecursionError) as exc:
            raise DataError("行情提交清单异常，需核对备份") from exc

    def _recover(self):
        # Called only with the single-writer lease and the in-process reader lock.
        # A crash before writing the marker leaves all previous files intact.
        # A crash after that point is completed on the next open, before serving data.
        pending=self.folder/".pending.json"
        if not pending.exists():
            return
        hashes=self._manifest(pending,self._commit)
        remaining=[]
        for name in self._commit:
            stage=self.folder/(name+".next")
            dst=self.folder/name
            src=stage if stage.is_file() else dst
            if not src.is_file() or self._hash(src)!=hashes[name]:
                raise DataError("行情提交不完整，已冻结。请从备份恢复到新目录")
            if src==stage:
                remaining.append((stage,dst))
        self._cache.clear()
        for stage,dst in remaining:
            os.replace(stage,dst)
        pending.unlink()

    def publish(self, series, info):
        """Publish one complete set. Do not expose a mix of old and new public inputs."""
        if (not isinstance(series,dict) or set(series)!=set(SYMBOLS) or not isinstance(info,dict)
                or not isinstance(info.get("rules"),dict) or set(info["rules"])!=set(SYMBOLS)):
            raise DataError("行情或规则不完整")
        if type(info.get("ts")) is not int or not 0<info["ts"]<=now_ms()+30000:
            raise DataError("交易规则时间戳异常")
        cutoff=boundary()
        snap={}
        for s in SYMBOLS:
            bars=validate(series[s],cutoff)
            if not bars or len(bars)!=len(series[s]):
                raise DataError("不能发布空行情或尚未收盘的数据")
            snap[s+".json"]=bars
        if len({bars[-1].t for bars in snap.values()})!=1:
            raise DataError("行情终点不一致，保留上一份完整数据")
        snap["instruments.json"]={"ts":info["ts"],"rules":{s:validate_rule(info["rules"][s]) for s in SYMBOLS}}
        with self._read_lock:
            self._recover()
            hashes={}
            for name,obj in snap.items():
                stage=self.folder/(name+".next")
                atomic(stage,obj)
                hashes[name]=self._hash(stage)
            stage=self.folder/"checksums.json.next"
            atomic(stage,hashes)
            hashes["checksums.json"]=self._hash(stage)
            atomic(self.folder/".pending.json",hashes)
            self._recover()

    def _seal(self,name):
        path=self.folder/"checksums.json"
        if not path.exists():
            return None
        return self._manifest(path,self._inputs)[name]

    @staticmethod
    def _load(path,expected):
        raw=path.read_bytes()
        if expected and hashlib.sha256(raw).hexdigest()!=expected:
            raise DataError(f"{path.name} 校验失败，请从备份恢复")
        try:
            return json.loads(raw)
        except (ValueError,RecursionError) as exc:
            raise DataError(f"{path.name} 无法解析，请检查备份") from exc

    def read(self, symbol, end=None):
        end = boundary() if end is None else end
        with self._read_lock:
            self._recover()
            path=self.path(symbol)
            seal=self._seal(path.name)
            if not path.exists() and not seal:
                path=self.root / "candles" / f"{symbol}_1h.json"
            if not path.exists():
                if seal:
                    raise DataError("同步后的行情文件缺失，请从备份恢复")
                return []
            stat=path.stat()
            key = (path, stat.st_mtime_ns, stat.st_size, end, seal)
            cached = self._cache.get(symbol)
            if cached and cached[0] == key:
                return cached[1]
            bars = validate(self._load(path,seal), end)
            self._cache[symbol] = (key, bars)
            return bars

    def instruments(self):
        with self._read_lock:
            self._recover()
            return self._instruments()

    def _instruments(self):
        path = self.folder / "instruments.json"
        seal=self._seal(path.name)
        if not path.exists():
            if seal:
                raise DataError("缺少交易规则，请重新同步")
            return {"ts": None, "rules": DEFAULT_RULES}
        try:
            payload=self._load(path,seal)
            if (set(payload["rules"]) != set(SYMBOLS) or type(payload["ts"]) is not int
                    or not 0 < payload["ts"] <= now_ms()+30000):
                raise DataError("交易规则时间戳或币种异常")
            return {"ts":payload["ts"],"rules":{s:validate_rule(payload["rules"][s]) for s in SYMBOLS}}
        except (TypeError,KeyError,ValueError,OverflowError,RecursionError) as exc:
            raise DataError("本地交易精度校验失败，请重新同步") from exc

    def summary(self):
        result = {}
        for sym in SYMBOLS:
            try:
                rows = self.read(sym)
                result[sym] = dict(count=len(rows), start=rows[0].t if rows else None,
                                   end=rows[-1].t + HOUR if rows else None,
                                   current=bool(rows and rows[-1].t+HOUR == boundary()),
                                   close=rows[-1].c if rows else None,
                                   change=rows[-1].c / rows[-25].c - 1 if len(rows) > 24 else None,
                                   source="本地历史 + Bitget V3" if self.path(sym).exists() else ("原始缓存" if rows else "无数据"))
            except (OSError, ValueError):
                result[sym] = dict(count=0, current=False, error="行情校验失败")
        return result

    def data(self, symbols, hours=1, start=None, end=None):
        with self._read_lock:
            bound = boundary()
            return align({s:self.read(s, bound) for s in symbols}, hours, start, end)

    def snapshot(self, symbols, hours=1):
        # Take both inputs under the same publication lock. A concurrent
        # refresh cannot give a study the previous candles with new rules.
        with self._read_lock:
            return self.data(symbols,hours), self.instruments()

    def sync(self, days=90):
        if type(days) is not int or not 1 <= days <= 2000:
            raise DataError("同步区间必须在 1 到 2000 天之间")
        if not self.lock.acquire(blocking=False):
            raise DataError("已有同步任务")
        try:
            end = boundary()
            start = end-days*24*HOUR

            def update(sym):
                old = self.read(sym, end)
                if not old or old[-1].t + HOUR < start:
                    # Keep the intervening period too. Never truncate or silently splice a gap.
                    left = old[-1].t + HOUR if old else start
                    rows = old + self.feed.segment(sym, left, end)
                else:
                    before = self.feed.segment(sym, start, old[0].t) if start < old[0].t else []
                    after = self.feed.segment(sym, old[-1].t + HOUR, end) if old[-1].t + HOUR < end else []
                    rows = before + old + after
                if not rows or rows[-1].t + HOUR != end:
                    raise DataError(f"{sym} 未同步到最新收盘")
                return sym, rows, self.feed.rules(sym)

            with ThreadPoolExecutor(max_workers=3) as pool:
                updates = list(pool.map(update, SYMBOLS))
            self.publish({sym:rows for sym,rows,_ in updates},
                         {"ts": now_ms(), "rules": {sym: spec for sym, _, spec in updates}})
            return self.summary()
        finally:
            self.lock.release()
