"""Daily offline search. Only the training winner can reach the holdout."""
from __future__ import annotations

import json
import math
import statistics
import threading
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from .engine import ENGINE
from .ledger import Conflict, IntegrityError, reconcile
from .market import DataError, HOUR, SYMBOLS, align, digest, encode, now_ms
from .matrix import cases
from .metrics import returns
from .research import simulate, variants
from .strategies import CATALOG, new_config, warmup


DAY = 24 * HOUR
FORMAT = "astra-discovery/1"
GPT_WINDOWS = (24, 36, 60, 84, 144, 192)
_running = threading.Lock()
SCHEMA = """CREATE TABLE IF NOT EXISTS discoveries(
    end_ms INTEGER PRIMARY KEY, body TEXT NOT NULL, checksum TEXT NOT NULL
)"""


def _plans():
    """A fixed menu declared before inspecting any price or model result."""
    for name, config in cases(1):
        if name not in CATALOG:
            yield name, ("默认组合" if name == "default" else "五策略等分"), config
            continue
        for scale, candidate in variants(config):
            window = candidate["books"][0]["window"]
            key = name if scale == 1 else f"{name}-{window}"
            yield key, f"{CATALOG[name]['label']} · {window} 小时", candidate


def _threshold(total):
    # Approximate one-sided normal reference for screening only, not a p-value.
    normal = statistics.NormalDist()
    return normal.inv_cdf(1 - (1 - normal.cdf(3)) / total)


def _audit_fills(result, tape):
    """Independently price each fill from the opening candle, not the broker's report."""
    config = result.engine.c
    slip = Decimal(str(config["slipBps"])) / 10000
    for event in result.events:
        if event["kind"] == "risk" and event["reason"].startswith("策略计算异常"):
            raise IntegrityError("策略计算异常")
        if event["kind"] != "fill":
            continue
        symbol = event["symbol"]
        series = tape[symbol]
        bar = series[(event["ts"] - series[0].t) // HOUR]
        buy = event["side"] == "buy"
        tick = Decimal(1).scaleb(-result.engine.rules[symbol]["price"])
        price = Decimal(str(bar.o)) * (1 + slip if buy else 1 - slip)
        px = float(price.quantize(tick, rounding=ROUND_CEILING if buy else ROUND_FLOOR))
        fee = round(event["qty"] * px * (config["feeBps"] / 10000), 8)
        impact = round(event["qty"] * abs(px - bar.o), 8)
        if (bar.t != event["ts"] or px != event["price"] or fee != event["fee"]
                or impact != event["slippage"]):
            raise IntegrityError("成交价、手续费或滑点核对失败")


def _stats(result, tape):
    """Use entire observed 24-hour blocks, including idle days, for a descriptive t."""
    metrics = result.metrics
    _audit_fills(result, tape)
    proof = reconcile(result.engine.state, result.events)
    if proof["fills"] != metrics["trades"]:
        raise IntegrityError("成交数与复核流水不一致")
    daily = returns([metrics["initial"]] + [row["equity"] for row in result.rows[23::24]])
    sd = statistics.stdev(daily) if len(daily) > 1 else 0
    t = statistics.fmean(daily) * math.sqrt(len(daily)) / sd if sd else None
    selected = {k: metrics[k] for k in ("total", "maxDD", "trades", "sells", "fees",
                "slippage", "benchmark", "activeBars", "bars", "partial", "afterFlat")}
    return dict(selected, tStat=t, fullDays=len(daily), status=result.engine.state["status"],
                trace=digest([result.rows, result.events, result.engine.state]))


def _extend(plans, proposals):
    """Validate the narrow research vocabulary again, including unmodified risk parameters."""
    if not isinstance(proposals, list) or not 1 <= len(proposals) <= 3:
        raise ValueError("研究候选数量需为 1 至 3")
    seen = {digest(c) for _, _, c in plans}
    names = set()
    for name, label, raw in proposals:
        if (name not in ("gpt1", "gpt2", "gpt3") or name in names
                or not isinstance(label, str) or not 1 <= len(label) <= 80):
            raise ValueError("研究候选名称无效")
        names.add(name)
        c = new_config(raw)
        spec = c["books"][0]
        if (spec["window"] not in GPT_WINDOWS or spec["weight"] != 80
                or (spec["id"] in ("balance", "rotation") and spec["symbol"] != SYMBOLS[0])
                or c != new_config(dict(books=[spec]))):
            raise ValueError("研究候选超出固定策略、观察期或风控限制")
        fingerprint = digest(c)
        if fingerprint not in seen:
            plans.append((name, label, c))
            seen.add(fingerprint)


def _validate(winner, training, data, rules, a, cut, threshold, checkpoint):
    config = winner["config"]

    def replay(c, tape, index, stepped=False):
        return _stats(simulate(c, tape, rules, index, stepped=stepped, checkpoint=checkpoint), tape)

    # The training and holdout runs each start with their own capital, orders and risk state.
    # Prefix replay drops later bars at every step and periodically reconstructs the engine.
    if replay(config, training, a, True) != winner["train"]:
        raise IntegrityError("训练段逐根对照失败")
    test = replay(config, data, cut)
    if replay(config, data, cut, True) != test:
        raise IntegrityError("留出段逐根对照失败")
    costs = dict(config, feeBps=config["feeBps"] * 2, slipBps=config["slipBps"] * 2)
    stress = replay(costs, data, cut)
    reasons = []
    for label, stats in (("训练段", winner["train"]), ("留出段", test)):
        if stats["total"] <= 0:
            reasons.append(label + "净收益未高于现金")
        if stats["trades"] < 100 or stats["sells"] < 30:
            reasons.append(label + "成交不足 100 笔或卖出不足 30 笔")
        if stats["tStat"] is None or stats["tStat"] <= threshold:
            reasons.append(label + "日收益 t 值未越过筛选线")
        if stats["status"] != "running":
            reasons.append(label + "触发组合停机")
    if stress["total"] <= 0 or stress["status"] != "running":
        reasons.append("双倍手续费和滑点下亏损、持平或停机")
    return test, stress, reasons


def _search(svc, data, info, plans, a, cut, previous, requested):
    training = {s: v[:cut] for s, v in data.items()}
    sample = data[SYMBOLS[0]]
    start, split, end = sample[a].t, sample[cut].t, sample[-1].t + HOUR
    total = len(plans) + (previous["totalTrials"] if previous else 0)
    threshold = _threshold(total)
    trials = []
    for name, label, config in plans:
        source = "gpt" if name.startswith("gpt") else "local"
        item = dict(name=name, label=label, config=config, train=None, score=None, source=source,
                    status="rejected", error=None)
        trials.append(item)
        try:
            stats = _stats(simulate(config, training, info["rules"], a, checkpoint=svc.checkpoint), training)
            item.update(train=stats, score=stats["total"] - stats["maxDD"])
        except (ValueError, ArithmeticError, IndexError, KeyError) as exc:
            item.update(status="failed", error=type(exc).__name__)

    # Resolve identical scores in the declared order. Never retry with the runner-up.
    winner = max((t for t in trials if t["train"] is not None), key=lambda t: t["score"], default=None)
    reasons = []
    test = stress = None
    if any(t["status"] == "failed" for t in trials):
        reasons.append("部分候选回测异常，整轮不通过")
    if winner:
        winner["status"] = "selected"
        try:
            test, stress, issues = _validate(winner, training, data, info["rules"], a, cut,
                                             threshold, svc.checkpoint)
            reasons.extend(issues)
        except (ValueError, ArithmeticError, IndexError, KeyError) as exc:
            winner["error"] = type(exc).__name__
            reasons.append("复核异常，无法确认流水、重放或成本压力结果")

    body = dict(format=FORMAT, engine=ENGINE, id=f"research-{end}", created=now_ms(), days=(end-start)//DAY,
                start=start, split=split, end=end, count=len(trials), totalTrials=total,
                previous=previous["checksum"] if previous else None, threshold=threshold,
                overlap=bool(previous and previous["end"] > split),
                rules=info["rules"], instrumentTime=info["ts"], historyHash=digest(data),
                trainHash=digest(training), trials=trials, test=test, stress=stress,
                selected=winner["name"] if winner else None, label=winner["label"] if winner else None,
                verified=test is not None, verdict="rejected" if reasons else "review", reasons=reasons,
                requested=requested, proposed=sum(t["source"] == "gpt" for t in trials))
    return dict(body, checksum=digest(body))


def _read(row):
    try:
        body = json.loads(row["body"])
        if (body["format"] != FORMAT or body["end"] != row["end_ms"]
                or body["count"] != len(body["trials"]) or digest(body) != row["checksum"]):
            raise ValueError
        return dict(body, checksum=row["checksum"])
    except (TypeError, KeyError, ValueError, RecursionError) as exc:
        raise IntegrityError("自动研究报告校验失败，请检查备份") from exc


def _exists(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='discoveries'").fetchone()


def _latest(conn):
    if _exists(conn):
        row = conn.execute("SELECT * FROM discoveries ORDER BY end_ms DESC LIMIT 1").fetchone()
        if row:
            return _read(row)
    return None


def latest(db):
    with db.transaction() as conn:
        return _latest(conn)


def get(db, key):
    with db.transaction() as conn:
        if isinstance(key, str) and 10 <= len(key) <= 24 and key.startswith("research-") and _exists(conn):
            row = conn.execute("SELECT * FROM discoveries WHERE end_ms=?", (key[9:],)).fetchone()
            if row:
                result = _read(row)
                if result["id"] == key:
                    return result
    raise ValueError("未找到这份自动研究报告")


def history(db, limit=30):
    if type(limit) is not int or not 1 <= limit <= 365:
        raise ValueError("研究记录数应为 1 至 365")
    with db.transaction() as conn:
        if not _exists(conn):
            return []
        rows = conn.execute("SELECT * FROM discoveries ORDER BY end_ms DESC LIMIT ?", (limit,))
        return [{k: v for k, v in _read(row).items() if k not in ("trials", "rules")} for row in rows]


def verify(db):
    """Old ledgers with no research table require no migration."""
    with db.transaction() as conn:
        if not _exists(conn):
            return
        count, prior = 0, None
        for row in conn.execute("SELECT * FROM discoveries ORDER BY end_ms"):
            report = _read(row)
            count += report["count"]
            if report["previous"] != prior or report["totalTrials"] != count:
                raise IntegrityError("自动研究历史缺失或试验总数不符")
            prior = report["checksum"]


def run(svc, days=180, *, propose=None):
    """One immutable result per UTC close. A proposal callback is strictly opt-in."""
    if not _running.acquire(blocking=False):
        raise Conflict("自动研究正在运行，请等待本轮结束")
    try:
        return _run(svc, days, propose)
    finally:
        _running.release()


def _run(svc, days, propose):
    if type(days) is not int or not 30 <= days <= 730:
        raise ValueError("自动研究区间应为 30 至 730 天")
    source, info = svc.market.snapshot(SYMBOLS)
    end = (source[SYMBOLS[0]][-1].t + HOUR) // DAY * DAY
    previous = latest(svc.db)
    if previous and previous["end"] == end:
        if previous["days"] != days:
            raise Conflict("同一收盘日已有另一研究区间，保留原记录")
        return previous
    if previous and previous["end"] > end:
        raise DataError("本地行情早于最近研究，请先同步")
    plans = list(_plans())
    a = max(warmup(config) - 1 for _, _, config in plans)
    left = end - days * DAY - a * HOUR
    data = align(source, 1, left, end)
    if len(data[SYMBOLS[0]]) != a + days * 24:
        raise DataError(f"需要至少 {days} 个完整 UTC 日并额外预热 {a} 小时，请先同步行情")
    cut = a + days * 24 * 7 // 10
    requested = 0
    if propose is not None:
        # Pass copies of only the last 200 closed training bars, never the holdout,
        # journal, account, candidate ranking or instrument snapshot.
        prompt = {s: v[cut - 200:cut] for s, v in data.items()}
        proposals = propose(prompt, data[SYMBOLS[0]][cut].t)
        _extend(plans, proposals)
        requested = len(proposals)
    result = _search(svc, data, info, plans, a, cut, previous, requested)
    # Never hold the writer lock during simulation. Commit every candidate, including losers,
    # together so a crash cannot publish a partial ranking or a test without its trials.
    with svc.db.transaction(True) as conn:
        conn.execute(SCHEMA)
        current = _latest(conn)
        if current and current["end"] == end and current["days"] == days:
            return current
        if (current["checksum"] if current else None) != result["previous"]:
            raise Conflict("研究记录已在另一任务更新，请刷新")
        conn.execute("INSERT INTO discoveries VALUES(?,?,?)",
                     (end, encode({k: v for k, v in result.items() if k != "checksum"}), result["checksum"]))
    return result
