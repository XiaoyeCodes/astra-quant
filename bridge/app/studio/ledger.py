"""Single-machine durable ledger. One atomic commit per simulated step or control action."""
from __future__ import annotations

from contextlib import contextmanager, closing
from pathlib import Path
import hashlib
import json
import re
import sqlite3
import zlib

from .engine import SUPPORTED_ENGINES
from .execution import proof, money
from .market import HOUR, encode, digest, now_ms

SCHEMA = """
CREATE TABLE IF NOT EXISTS pilot_log(
    seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, body TEXT NOT NULL, fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pilot_head(
    id INTEGER PRIMARY KEY CHECK(id=1), seq INTEGER NOT NULL, fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS desk_schedule(
    id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
);
CREATE TABLE IF NOT EXISTS runs(
    id TEXT PRIMARY KEY, mode TEXT NOT NULL, revision INTEGER NOT NULL,
    document TEXT NOT NULL, checksum TEXT NOT NULL, changed INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events(
    run TEXT NOT NULL REFERENCES runs(id), seq INTEGER NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY(run,seq)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS samples(
    run TEXT NOT NULL REFERENCES runs(id), ts INTEGER NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY(run,ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS depth_samples(
    run TEXT NOT NULL REFERENCES runs(id), due INTEGER NOT NULL, symbol TEXT NOT NULL,
    body TEXT NOT NULL, checksum TEXT NOT NULL, PRIMARY KEY(run,due,symbol)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS notes(
    id INTEGER PRIMARY KEY, run TEXT, ts INTEGER NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS forecasts(
    id TEXT PRIMARY KEY, sym TEXT NOT NULL, ts INTEGER NOT NULL, body TEXT NOT NULL,
    result TEXT
);
CREATE TABLE IF NOT EXISTS demo_log(
    client TEXT NOT NULL, revision INTEGER NOT NULL, ts INTEGER NOT NULL,
    body TEXT NOT NULL, fingerprint TEXT NOT NULL,
    PRIMARY KEY(client,revision)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS reports(
    id TEXT PRIMARY KEY, created INTEGER NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
    checksum TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS report_samples(
    report TEXT PRIMARY KEY REFERENCES reports(id), packed BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS report_scope(
    report TEXT PRIMARY KEY REFERENCES reports(id), scope TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS journal(
    run TEXT NOT NULL REFERENCES runs(id), revision INTEGER NOT NULL, ts INTEGER NOT NULL,
    action TEXT NOT NULL, event_count INTEGER NOT NULL, bar_count INTEGER NOT NULL,
    fingerprint TEXT NOT NULL, PRIMARY KEY(run,revision)
) WITHOUT ROWID;
"""


class IntegrityError(ValueError):
    pass


class Conflict(ValueError):
    pass


def safe_id(key):
    if not isinstance(key,str) or not re.fullmatch("[A-Za-z0-9_-]{1,28}",key):
        raise ValueError("记录编号无效")
    return key


def packed_hash(items):
    h = hashlib.sha256()
    for item in items:
        h.update(item.encode())
        h.update(b"\n")
    return h.hexdigest()


def reconcile(state, events):
    """Independent cash + quantity reconstruction from immutable fills."""
    proof(state)
    balances = {k:b["initial"] for k,b in state["books"].items()}
    amounts, basis, active, fees, fills, turnover, realized = {}, {}, {}, {}, {}, {}, {}
    seen=set()
    sequence = 0
    for ev in events:
        sequence += 1
        if ev["seq"] != sequence:
            raise IntegrityError("事件序号不连续")
        kind = ev["kind"]
        if kind not in ("fill","cancel","order","reject"):
            continue
        oid, k, sym = ev["oid"],ev["book"],ev["symbol"]
        if kind == "order":
            if oid in seen or k not in balances or ev["qty"]<=0:
                raise IntegrityError("重复委托编号")
            seen.add(oid)
            active[oid] = ev
            continue
        order = active.get(oid)
        if not order or (order["book"],order["symbol"],order["side"]) != (k,sym,ev["side"]):
            raise IntegrityError("回报与委托不匹配")
        if kind != "fill":
            if abs(ev["qty"]-order["qty"]) > 1e-9:
                raise IntegrityError("撤销或拒单数量不符")
            del active[oid]
            continue
        sign = 1 if ev["side"]=="buy" else -1
        if ev["qty"] <= 0 or ev["qty"] > order["qty"]+1e-9 or abs(ev["price"]*ev["qty"]-ev["cost"])>1e-7:
            raise IntegrityError("成交与委托数量或金额不符")
        residual=round(order["qty"]-ev["qty"],10)
        if bool(ev["partial"]) != (residual>0) or ev["fee"] < 0 or ev["price"] <= 0:
            raise IntegrityError("部分成交或费用记录不符")
        if ev["partial"]:
            active[oid]=dict(order,qty=residual)
        else:
            del active[oid]
        old_cost=basis.get((k,sym),0)
        if sign==1:
            if ev["pnl"] is not None:
                raise IntegrityError("买入不应计入已实现收益")
            basis[k,sym]=money(old_cost+ev["cost"]+ev["fee"])
        else:
            held=amounts.get((k,sym),0)
            if held<ev["qty"]-1e-10 or not held:
                raise IntegrityError("卖出超过已成交持仓")
            part=money(old_cost*ev["qty"]/held)
            pnl=money(ev["cost"]-ev["fee"]-part)
            if ev["pnl"] is None or abs(pnl-ev["pnl"])>1e-6:
                raise IntegrityError("卖出收益与含费成本不符")
            realized[k]=money(realized.get(k,0)+pnl)
            basis[k,sym]=money(old_cost-part)
        amounts[k,sym] = round(amounts.get((k,sym),0)+sign*ev["qty"],10)
        turnover[k]=money(turnover.get(k,0)+ev["cost"])
        fees[k] = round(fees.get(k,0)+ev["fee"],8)
        fills[k] = fills.get(k,0)+1
        balances[k] = round(balances[k]-sign*ev["cost"]-ev["fee"],8)
        if abs(balances[k]-ev["cash"]) > 1e-5 or amounts[k,sym] < -1e-9:
            raise IntegrityError("逐笔现金或头寸不符")
    if state["seq"] != sequence or set(active) != {o["oid"] for o in state["pending"]}:
        raise IntegrityError("账本事件数或在途单不符")
    if len(seen)!=state["counter"] or any(any(active[o["oid"]].get(key)!=val for key,val in o.items())
                                          for o in state["pending"]):
        raise IntegrityError("在途单字段或委托计数不一致")
    for key,b in state["books"].items():
        if (abs(balances[key]-b["cash"]) > 1e-5 or abs(fees.get(key,0)-b["fees"]) > 1e-5
                or abs(realized.get(key,0)-b["realized"])>1e-5
                or abs(turnover.get(key,0)-b["turnover"])>1e-5 or fills.get(key,0)!=b["fills"]):
            raise IntegrityError("成交记录无法还原账户现金")
        for s in set(b["positions"]) | {sym for k,sym in amounts if k==key}:
            pos=b["positions"].get(s,{})
            if (abs(amounts.get((key,s),0)-pos.get("qty",0))>1e-9
                    or abs(basis.get((key,s),0)-pos.get("basis",0))>1e-5):
                raise IntegrityError("成交记录无法还原持仓")
    return {"events":sequence,"fills":sum(fills.values()),"pending":len(active),"cash":balances}


class Ledger:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True,exist_ok=True)
        existing=self.path.exists()
        if existing and self.path.stat().st_size<100:
            raise IntegrityError("原账本为空或被截断，停止初始化。请核对原目录和备份")
        if not existing and any(Path(str(self.path)+suffix).exists() for suffix in ("-wal","-shm","-journal")):
            raise IntegrityError("缺少账本主文件但仍有恢复日志。保留原目录，先核对备份")
        with closing(self.connect()) as db:
            version=db.execute("PRAGMA user_version").fetchone()[0]
            if existing and version==0:
                raise IntegrityError("已有数据库缺少工作台版本信息，请先核对备份")
            if version not in (0,1):
                raise IntegrityError("数据库版本不兼容，请先升级程序")
            if existing:
                tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"runs","events","samples","journal","reports"}<=tables:
                    raise IntegrityError("原账本缺少核心表，请使用已核验的备份恢复")
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            db.execute("PRAGMA user_version=1")

    def connect(self):
        db = sqlite3.connect(self.path,timeout=8,isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        return db

    @contextmanager
    def transaction(self, write=False):
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    @staticmethod
    def _read(db,key):
        row = db.execute("SELECT * FROM runs WHERE id=?",(safe_id(key),)).fetchone()
        if not row:
            raise ValueError("账户不存在")
        try:
            doc=json.loads(row["document"])
            if not isinstance(doc,dict) or not {"id","revision","mode","state","config","chain"}<=doc.keys():
                raise ValueError
        except (ValueError,TypeError,RecursionError):
            raise IntegrityError("快照无法解析，拒绝继续执行") from None
        if (doc.get("version") not in SUPPORTED_ENGINES or not isinstance(doc["state"],dict)
                or doc["state"].get("version")!=doc["version"]):
            raise IntegrityError("快照的撮合版本不可用或不一致")
        if (doc["id"]!=key or digest(doc)!=row["checksum"] or row["revision"]!=doc["revision"]
                or doc["mode"]!=row["mode"] or doc.get("changed")!=row["changed"]):
            raise IntegrityError("快照校验失败，拒绝继续执行")
        return doc

    def read(self,key):
        with self.transaction() as db:
            return self._read(db,key)

    def runs(self):
        with self.transaction() as db:
            return [self._read(db,row[0]) for row in db.execute("SELECT id FROM runs ORDER BY changed DESC")]

    def scan(self):
        """Fault isolation for the monitor only. Backup/restore still require every run to verify."""
        valid,invalid=[],[]
        with self.transaction() as db:
            for row in db.execute("SELECT id FROM runs ORDER BY changed DESC"):
                try:
                    valid.append(self._read(db,row["id"]))
                except (ValueError,TypeError,KeyError):
                    invalid.append(row["id"])
        return valid,invalid

    def commit(self, doc, rows, events, action):
        key = safe_id(doc["id"])
        if (doc.get("version") not in SUPPORTED_ENGINES or not isinstance(doc.get("state"),dict)
                or doc["state"].get("version")!=doc["version"]):
            raise IntegrityError("账户的撮合版本不可用或不一致")
        proof(doc["state"])
        revision = doc.get("revision",0)
        ts = now_ms()
        with self.transaction(True) as db:
            existing = db.execute("SELECT revision FROM runs WHERE id=?",(key,)).fetchone()
            if revision != (existing[0] if existing else 0):
                raise Conflict("账户已变化，请刷新后重试")
            last = self._read(db,key) if existing else None
            fixed=("version","created","rules","config","mode","start","end","historyHash","benchmark","base")
            if last and digest([last[k] for k in fixed]) != digest([doc[k] for k in fixed]):
                raise IntegrityError("账户执行规则应保持不变")
            prev_seq = last["state"]["seq"] if last else 0
            prev_bars = last["state"]["bars"] if last else 0
            step=doc["config"]["hours"]*HOUR
            if (prev_seq+len(events)!=doc["state"]["seq"] or prev_bars+len(rows)!=doc["state"]["bars"]
                    or doc["state"]["last"]!=doc["start"]+step*doc["state"]["bars"]
                    or any(r["ts"]!=doc["start"]+step*(prev_bars+i+1) for i,r in enumerate(rows))
                    or any(e["seq"]!=prev_seq+i+1 for i,e in enumerate(events))):
                raise IntegrityError("事件或 K 线提交不完整")
            values = [encode(e) for e in events]
            curve = [encode(r) for r in rows]
            rev = revision+1
            prev = last["chain"] if last else ""
            chain = digest([prev,key,rev,ts,action,packed_hash(values),packed_hash(curve)])
            after = dict(doc, revision=rev, changed=ts, chain=chain)
            db.execute("""INSERT INTO runs VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                       revision=excluded.revision, document=excluded.document, checksum=excluded.checksum,
                       changed=excluded.changed""",(key,doc["mode"],rev,encode(after),digest(after),ts))
            db.executemany("INSERT INTO events VALUES(?,?,?)",
                           ((key,e["seq"],v) for e,v in zip(events,values)))
            db.executemany("INSERT INTO samples VALUES(?,?,?)",((key,r["ts"],v) for r,v in zip(rows,curve)))
            db.execute("INSERT INTO journal VALUES(?,?,?,?,?,?,?)",
                       (key,rev,ts,action,len(events),len(rows),chain))
        doc.update(after)
        return doc

    @staticmethod
    def _records(db,key,table,base=0,step=1):
        # The journal hashes bodies in order. A changed last SQL key can retain
        # that order while blocking the next insert. Check the keys themselves.
        query={"events":"SELECT seq,body FROM events WHERE run=? ORDER BY seq",
               "samples":"SELECT ts,body FROM samples WHERE run=? ORDER BY ts"}[table]
        records=[]
        for i,(index,body) in enumerate(db.execute(query,(key,)),1):
            if type(index) is not int or index!=base+step*i or not isinstance(body,str):
                raise IntegrityError("流水主键或内容格式不符，停止推进并核对备份")
            records.append(body)
        return records

    def snapshot(self,key):
        return self.audit(key,True)[:3]

    def verify(self,key):
        return self.audit(key)

    def audit(self,key,include=False):
        """Verify before ever displaying/exporting events, all in one SQLite read snapshot."""
        with self.transaction() as db:
            doc = self._read(db,key)
            step=doc["config"]["hours"]*HOUR
            values = self._records(db,key,"events")
            bars = self._records(db,key,"samples",doc["start"],step)
            a,b,prev,rev = 0,0,"",0
            received,delayed,recovered,worst,controls=0,0,0,0,0
            changed=None
            for row in db.execute("SELECT * FROM journal WHERE run=? ORDER BY revision",(key,)):
                rev += 1
                changed=row["ts"]
                if (any(type(row[k]) is not int or row[k]<0 for k in ("bar_count","event_count"))
                        or type(changed) is not int or not isinstance(row["action"],str)):
                    raise IntegrityError("流水批次字段异常")
                x,y = a+row["event_count"],b+row["bar_count"]
                prev = digest([prev,key,rev,row["ts"],row["action"],packed_hash(values[a:x]),
                               packed_hash(bars[b:y])])
                if prev != row["fingerprint"] or row["revision"]!=rev:
                    raise IntegrityError("流水校验失败，请从备份恢复")
                if row["action"] in ("pause","resume","halt"):
                    controls+=1
                if y>b and doc["mode"]=="paper":
                    if row["action"]=="recover" or y>b+1:
                        recovered+=y-b
                    else:
                        lag=row["ts"]-doc["start"]-y*step
                        worst=max(worst,lag)
                        if 0<=lag<=900_000:
                            received+=1
                        else:
                            delayed+=1
                a,b = x,y
            if (prev!=doc["chain"] or rev!=doc["revision"] or changed!=doc["changed"]
                    or a!=len(values) or b!=len(bars)
                    or b!=doc["state"]["bars"] or doc["start"]+step*b!=doc["state"]["last"]):
                raise IntegrityError("快照与流水不一致")
            try:
                events=[json.loads(e) for e in values]
                evidence = reconcile(doc["state"],events)
                if include:
                    samples=[json.loads(r) for r in bars]
                    if any(r["ts"]!=doc["start"]+step*i for i,r in enumerate(samples,1)):
                        raise IntegrityError("权益序列不连续")
            except (KeyError,TypeError,ValueError,ArithmeticError,RecursionError) as exc:
                raise IntegrityError("资金或委托记录校验失败，请从备份核对") from exc
            result=dict(evidence, ok=True, revision=rev, bars=b, checksum=prev)
            if doc["mode"]=="paper":
                result["timing"]=dict(timely=received,delayed=delayed,recovered=recovered,
                                      maxLagMs=worst,manualControls=controls,windowMinutes=15)
            return (doc,samples,events,result) if include else result

    def note(self,kind,body,run=None):
        with self.transaction(True) as db:
            db.execute("INSERT INTO notes(run,ts,kind,body) VALUES(?,?,?,?)",(run,now_ms(),kind,encode(body)))

    def notes(self):
        with self.transaction() as db:
            return [dict(row) | {"body":json.loads(row["body"])}
                    for row in db.execute("SELECT * FROM notes ORDER BY id DESC LIMIT 80")]

    def report(self,key):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM reports WHERE id=?",(safe_id(key),)).fetchone()
            if not row:
                raise ValueError("报告不存在")
            try:
                body = json.loads(row["body"])
                if (not isinstance(body,dict) or body.get("id")!=key or digest(body)!=row["checksum"]
                        or body.get("title")!=row["title"]):
                    raise ValueError
            except (ValueError,TypeError,RecursionError) as exc:
                raise IntegrityError("研究报告校验失败") from exc
            return body

    def reports(self):
        with self.transaction() as db:
            return [dict(row) for row in db.execute(
                "SELECT id,created,title,scope FROM reports LEFT JOIN report_scope ON report=id "
                "ORDER BY created DESC,id LIMIT 100")]

    def full_curve(self,doc):
        if "samplesHash" not in doc:
            raise IntegrityError("旧报告未保存逐根权益，请重新回测")
        with self.transaction() as db:
            row=db.execute("SELECT packed FROM report_samples WHERE report=?",(safe_id(doc["id"]),)).fetchone()
        if row is None:
            raise IntegrityError("缺少逐根权益")
        try:
            inflater=zlib.decompressobj()
            raw=inflater.decompress(row["packed"],256*1024*1024)
            if not inflater.eof or inflater.unused_data or hashlib.sha256(raw).hexdigest()!=doc["samplesHash"]:
                raise ValueError
            records=json.loads(raw)
            if len(records)!=doc["metrics"]["bars"]:
                raise ValueError
            return records
        except (TypeError,zlib.error,ValueError,RecursionError) as exc:
            raise IntegrityError("报告权益校验失败，请核对备份") from exc

    def add_report(self,key,title,body,rows=None):
        packed=None
        if rows is not None:
            raw=encode(rows).encode()
            if len(raw)>256*1024*1024:
                raise ValueError("该区间报告过大，请缩短回测区间")
            body["samplesHash"]=hashlib.sha256(raw).hexdigest()
            packed=zlib.compress(raw,level=3)
        with self.transaction(True) as db:
            db.execute("INSERT INTO reports VALUES(?,?,?,?,?)",(safe_id(key),now_ms(),title,encode(body),digest(body)))
            if body.get("comparisonGroup"):
                db.execute("INSERT INTO report_scope VALUES(?,?)",(key,body["comparisonGroup"]))
            if packed is not None:
                db.execute("INSERT INTO report_samples VALUES(?,?)",(key,packed))

    def backup(self,path):
        path=Path(path)
        path.parent.mkdir(parents=True,exist_ok=True)
        with path.open("xb"):
            pass
        with closing(self.connect()) as src, closing(sqlite3.connect(path)) as dest:
            src.backup(dest)
            if dest.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise IntegrityError("数据库备份校验失败")
        return path
