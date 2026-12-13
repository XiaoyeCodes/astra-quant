"""Local, opt-in experiment scheduler. No order or live-account interface."""
from __future__ import annotations

import json
import re

from . import discovery, openai_advisor as gpt
from .execution import totals
from .market import HOUR, SYMBOLS, boundary, now_ms, encode
from .strategies import ALL_RULES, CATALOG, new_config

DAY = 24 * HOUR
DUE = 2 * HOUR   # UTC 02:00 / Beijing 10:00, after the UTC day has closed
RETRY = 30 * 60_000


def setting(db):
    with db.transaction() as con:
        row = con.execute("SELECT enabled FROM desk_schedule WHERE id=1").fetchone()
    return row is not None and row[0] == 1


def change(db, enabled):
    if type(enabled) is not bool:
        raise ValueError("定时选项无效")
    with db.transaction(True) as con:
        con.execute("INSERT OR REPLACE INTO desk_schedule VALUES(1,?)", (int(enabled),))
        con.execute("INSERT INTO notes(ts,kind,body) VALUES(?,?,?)",
                    (now_ms(), "research", encode("每日本地研究已开启" if enabled else "每日本地研究已关闭")))
    return dict(enabled=enabled)


def due_at(stamp, last_end):
    day = stamp // DAY * DAY
    return day + DUE + (DAY if last_end >= day else 0)


class Daily:
    """The validated experiment log is the completion record. A restart never replays missed days."""
    def __init__(self):
        self.retry = 0
        self.failures = 0
        self.problem = None
        self.failure_day = None

    def due(self, db):
        now = now_ms()
        if now < self.retry or not setting(db):
            return False
        latest = discovery.latest(db)
        return now >= due_at(now, latest["end"] if latest else 0)

    def run(self, runtime, ai=False, *, scheduled=False):
        svc = runtime.service
        if scheduled and not setting(svc.db):
            return {"skipped": True}
        try:
            m = svc.market.summary()
            rules = svc.market.instruments()
            if (not all(row["current"] and row["count"] >= 190 * 24 for row in m.values())
                    or not rules["ts"] or not 0 <= now_ms() - rules["ts"] < 23 * HOUR):
                runtime._sync(200, observe_only=True)
            if not all(row["current"] for row in svc.market.summary().values()):
                raise ValueError("行情未同步到最新收盘，未进行研究")
            if ai and (not runtime.openai or not runtime.ai):
                raise ValueError("GPT 研究未启用")
            accounts, invalid = svc.db.scan()
            if invalid:
                raise ValueError("存在隔离账本，请先核对备份")
            for run in accounts:
                if run["mode"] == "paper" and not run.get("archived"):
                    svc.verify(run["id"])
            report = discovery.run(svc, propose=propose if ai else None)
            svc.db.note("research", f"自动研究 {report['id']} · {report['count']} 组 · " +
                        ("待复核" if report["verdict"] == "review" else "未通过"))
        except Exception as exc:
            if not scheduled:
                raise
            now = now_ms()
            if self.failure_day != now // DAY:
                self.failure_day = now // DAY
                self.failures = 0
            self.failures += 1
            self.retry = now + RETRY if self.failures < 3 else (now // DAY + 1) * DAY + DUE
            self.problem = f"研究或账本核对失败（{type(exc).__name__}），请核对行情和日志"
            svc.db.note("error", self.problem)
            raise
        self.problem = None
        self.retry = self.failures = 0
        return {"id": report["id"], "verdict": report["verdict"]}


def guard_status(root):
    path = root / "studio" / "guard.json"
    if not path.is_file():
        return None
    try:
        if path.is_symlink() or path.stat().st_size > 16384:
            raise ValueError
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict) or type(raw.get("updated")) is not int:
            raise ValueError
        result = {k: raw.get(k) for k in ("state", "updated", "lastPoll", "incident", "lastError",
                                         "lastErrorAt", "restarts", "started", "port", "keepAwake")}
        result["fresh"] = 0 <= now_ms() - raw["updated"] <= 60_000
        return result
    except (OSError, ValueError, RecursionError):
        return {"fresh": False, "state": "invalid"}


def panel(runtime, key=None):
    svc = runtime.service
    selected = discovery.get(svc.db, key) if key else discovery.latest(svc.db)
    recent = discovery.history(svc.db)
    enabled = setting(svc.db)
    day = now_ms()
    end = recent[0]["end"] if recent else 0
    paper = []
    for doc in svc.db.scan()[0]:
        if doc["mode"] != "paper" or doc.get("archived"):
            continue
        st, conf = doc["state"], doc["config"]
        equity, cash, _ = totals(st, st["prices"])
        paper.append(dict(id=doc["id"], name=doc["name"], status=st["status"], revision=doc["revision"],
                          capital=conf["capital"], equity=equity, cash=cash, last=st["last"], created=doc["created"],
                          bars=st["bars"], hours=conf["hours"], daily=conf["daily"], drawdown=conf["drawdown"],
                          trades=sum(b["fills"] for b in st["books"].values()), pending=len(st["pending"]),
                          names=[ALL_RULES[b["id"]]["label"] for b in conf["books"]],
                          issue=svc.problems.get(doc["id"])))
    return dict(guard=guard_status(svc.root), schedule=enabled, problem=runtime.daily.problem,
                proposals=runtime.proposals if runtime.proposals and day < runtime.proposals["until"] else None,
                next=max(runtime.daily.retry, due_at(day, end)) if enabled and runtime.auto else None,
                today=end == boundary() // DAY * DAY, paper=paper, report=selected,
                recent=[{k: r[k] for k in ("id", "end", "label", "verdict", "count")} for r in recent])


def propose(bars, split):
    """One explicitly confirmed request. The model can select only finite research hypotheses."""
    if set(bars) != set(SYMBOLS) or any(len(data) != 200 or any(
            b.t != split - (200-i) * HOUR for i, b in enumerate(data)) for data in bars.values()):
        raise ValueError("训练区间异常，未向模型发送数据")
    schema = {"type": "object", "additionalProperties": False, "required": ["ideas"], "properties": {
        "ideas": {"type": "array", "minItems": 1, "maxItems": 3, "items": {
            "type": "object", "additionalProperties": False, "required": ["rule", "symbol", "window"],
            "properties": {"rule": {"type": "string", "enum": list(CATALOG)},
                           "symbol": {"type": "string", "enum": list(SYMBOLS)},
                           "window": {"type": "integer", "enum": list(discovery.GPT_WINDOWS)}}}}}}
    public = gpt.public_input(bars)
    # Remove calendar labels and avoid supplying the date of the unseen period.
    public.pop("closedThroughUTC", None)
    public["strategies"].pop("idle", None)
    body = dict(model=gpt.MODEL, store=False, input=encode(public), max_output_tokens=1600,
                reasoning={"effort": "low"}, instructions=(
                    "只用给出的训练期公开行情特征提出一至三组不同的可证伪研究参数。"
                    "rotation 和 balance 是跨币种规则，symbol 固定 BTCUSDT。禁止输出交易指令。"),
                text={"format": dict(type="json_schema", name="research_candidates", strict=True, schema=schema)})
    res = gpt._post(body)
    try:
        if (res["status"] != "completed" or res.get("error") or
                not re.fullmatch(re.escape(gpt.MODEL) + r"(?:-\d{4}-\d{2}-\d{2})?", res["model"])):
            raise ValueError
        [message] = [m for m in res["output"] if m["type"] != "reasoning"]
        [part] = message["content"]
        if (message["type"] != "message" or message["role"] != "assistant" or
                message.get("status", "completed") != "completed" or part["type"] != "output_text"):
            raise ValueError
        data = json.loads(part["text"])
        if set(data) != {"ideas"} or not isinstance(data["ideas"], list) or not 1 <= len(data["ideas"]) <= 3:
            raise ValueError
        plans = []
        for index, spec in enumerate(data["ideas"], 1):
            if set(spec) != {"rule", "window", "symbol"}:
                raise ValueError
            k, s, n = spec["rule"], spec["symbol"], spec["window"]
            if (k not in CATALOG or s not in SYMBOLS or type(n) is not int or n not in discovery.GPT_WINDOWS
                    or (k in ("balance", "rotation") and s != SYMBOLS[0])):
                raise ValueError
            label = CATALOG[k]["label"] + ("" if k in ("rotation", "balance") else " · " + s[:-4])
            plans.append((f"gpt{index}", f"{label} · {n} 小时",
                          new_config(dict(books=[dict(id=k, window=n, weight=80, symbol=s)]))))
        return plans
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
        raise gpt.ModelError("候选参数不合规，未进行筛选或修改策略") from None
