"""Only archive the V2 ledger and public inputs. Restore to a NEW data root."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import json
import os
import tempfile
import zipfile

from .ledger import IntegrityError, Ledger
from .pilot import audit as audit_pilot
from .demo import validate_journal
from .discovery import verify as verify_discovery
from .advisory import verify as verify_advice
from .depth import verify as verify_depth
from .market import SYMBOLS, Market, digest, encode, now_ms


def files():
    return {"astra.sqlite3", "market/instruments.json","market/checksums.json"} | {f"market/{sym}.json" for sym in SYMBOLS}


def check_database(path):
    if not Path(path).is_file():
        raise IntegrityError("账本缺失，停止校验")
    db=Ledger(path)
    with db.transaction() as conn:
        if conn.execute("PRAGMA integrity_check").fetchone()[0]!="ok":
            raise IntegrityError("备份数据库不完整")
        if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise IntegrityError("账本存在失去关联的流水或研究数据")
        reports=dict(conn.execute("SELECT id,scope FROM reports LEFT JOIN report_scope ON report=id ORDER BY id"))
    for d in db.runs():
        db.verify(d["id"])
    for key in reports:
        doc=db.report(key)
        if reports[key]!=doc.get("comparisonGroup"):
            raise IntegrityError("报告对比索引校验失败")
        if "samplesHash" in doc:
            db.full_curve(doc)
    validate_journal(db)
    audit_pilot(db)
    verify_advice(db)
    verify_depth(db)
    verify_discovery(db)
    return list(reports)


def verify_workspace(service, *, deep=False):
    """With an exclusive lease, optionally rerun every study and account offline."""
    ids=check_database(service.db.path)
    accounts=service.db.runs()
    result=dict(ok=True,reports=len(ids),runs=[service.verify(d["id"]) for d in accounts])
    if deep:
        market=service.market
        market.instruments()
        inputs={}
        for sym in SYMBOLS:
            series=market.read(sym)
            inputs[sym]=dict(hours=len(series),digest=digest(series))
        result.update(market=inputs,sealed=(market.folder/"checksums.json").is_file(),
                      replay=[service.compare(d["id"]) for d in accounts],
                      studies=[service.reproduce(key) for key in ids])
    return result


def backup(service, destination):
    dest=Path(destination)
    dest.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
        tmp=Path(folder)
        db=tmp/"astra.sqlite3"
        with service.lock, service.market._read_lock:
            service.market.instruments()
            for sym in SYMBOLS:
                service.market.read(sym)
            service.db.backup(db)
            check_database(db)
            inputs=[("astra.sqlite3",db)]
            for sym in SYMBOLS:
                src=service.market.path(sym)
                if not src.exists():
                    src=service.root/"candles"/f"{sym}_1h.json"
                if src.exists():
                    inputs.append((f"market/{sym}.json",src))
            for name in ("instruments.json","checksums.json"):
                path=service.market.folder/name
                if path.exists():
                    inputs.append(("market/"+name,path))
            manifest={"schema":1,"created":now_ms(),"hashes":{}}
            with zipfile.ZipFile(tmp/"snapshot.zip","w",zipfile.ZIP_DEFLATED,compresslevel=3) as z:
                for name,path in inputs:
                    data=path.read_bytes()
                    manifest["hashes"][name]=sha256(data).hexdigest()
                    z.writestr(name,data)
                z.writestr("manifest.json",encode(manifest))
        # Avoid replacing an existing backup, including on Windows.
        with dest.open("xb") as fp:
            with (tmp/"snapshot.zip").open("rb") as stream:
                while chunk:=stream.read(1024*1024):
                    fp.write(chunk)
            fp.flush()
            os.fsync(fp.fileno())
    return manifest


def restore(archive, destination):
    dest=Path(destination)
    if dest.exists():
        raise ValueError("恢复目录已存在。选择全新路径，避免覆盖当前账户")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
        root=Path(folder)/"verify"
        (root/"studio"/"market").mkdir(parents=True)
        with zipfile.ZipFile(archive) as z:
            names=z.namelist()
            if ("manifest.json" not in names or len(names)!=len(set(names))
                    or set(names)-files()-{"manifest.json"} or "astra.sqlite3" not in names
                    or sum(i.file_size for i in z.infolist())>2_000_000_000):
                raise IntegrityError("文件清单异常")
            manifest=json.loads(z.read("manifest.json"))
            if manifest.get("schema")!=1 or set(manifest["hashes"])!=set(names)-{"manifest.json"}:
                raise IntegrityError("快照版本或清单不匹配")
            for name,checksum in manifest["hashes"].items():
                data=z.read(name)
                if sha256(data).hexdigest()!=checksum:
                    raise IntegrityError("快照校验不符")
                (root/"studio"/name).write_bytes(data)
        check_database(root/"studio"/"astra.sqlite3")
        market=Market(root)
        for sym in SYMBOLS:
            market.read(sym)
        market.instruments()
        if dest.exists():
            raise ValueError("目标目录已存在")
        root.rename(dest)
    return dest
