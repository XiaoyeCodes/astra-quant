"""Abrupt child-process exits on disposable storage, with no cleanup handlers in the child."""
from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"bridge"))
from app.studio.instance import Lease
from app.studio.ledger import Conflict
from app.studio.market import Market, SYMBOLS, HOUR, DEFAULT_RULES, boundary, now_ms, digest, validate
from app.studio.service import Service
from test_studio_engine import fixture

KEY="isolated"
BATCH=75


def child(folder,mode,token):
    root=Path(folder).resolve()
    # Never operate on an arbitrary data directory passed on the command line.
    if (not root.name.startswith("astra-crash-") or root.parent!=Path(tempfile.gettempdir()).resolve()
            or (root/"test-token").read_text(encoding="ascii")!=token):
        raise ValueError("expected unique disposable test root")
    with Lease(root):
        s=Service(root)
        if mode in {"before","after"}:
            transaction=s.db.transaction

            @contextmanager
            def interrupt(write=False):
                with transaction(write) as conn:
                    yield conn
                    if write:
                        row=conn.execute("SELECT * FROM journal WHERE run=? AND revision=2",(KEY,)).fetchone()
                        if row is None or row["bar_count"]!=BATCH or row["event_count"]<1:
                            raise RuntimeError("wrong interruption point")
                        if mode=="before":
                            os._exit(71)
                if write and mode=="after":
                    os._exit(72)

            s.db.transaction=interrupt
            s.advance(KEY,BATCH,revision=1)
        elif mode in {"stage","publish"}:
            m=s.market
            replace=os.replace
            def fail_between_files(src,dst):
                replace(src,dst)
                if mode=="stage" and Path(dst).name=="checksums.json.next":
                    os._exit(73)
                if mode=="publish" and Path(src).name==SYMBOLS[0]+".json.next":
                    os._exit(74)
            rows={k:v[:-1] for k,v in m.data(SYMBOLS).items()}
            info=m.instruments()
            info["ts"]-=1000
            with patch("app.studio.market.os.replace",side_effect=fail_between_files):
                m.publish(rows,info)
        raise RuntimeError("child did not reach fault")


class CrashTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(prefix="astra-crash-")
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.token=secrets.token_hex(12)
        (self.root/"test-token").write_text(self.token,encoding="ascii")
        # Market.read represents all OHLCV fields as floats, including e.g. an opening 100.
        end=boundary()
        self.bars={s:validate(rows,end) for s,rows in fixture(400,end//HOUR-400).items()}
        self.info=dict(ts=now_ms(),rules=DEFAULT_RULES)
        market=Market(self.root)
        market.publish(self.bars,self.info)

    def interrupt(self,mode,expected):
        child_run=subprocess.run([sys.executable,"-B",str(Path(__file__).resolve()),
                                  str(self.root),mode,self.token],timeout=25,cwd=ROOT,
                                 capture_output=True,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        self.assertEqual(child_run.returncode,expected,child_run.stderr.decode("utf-8","replace"))
        with Lease(self.root):
            # The abruptly terminated process must have released its OS lock.
            return Service(self.root)

    def test_ledger_before_commit_keeps_original_and_can_retry(self):
        service=Service(self.root)
        service.create("replay",{},key=KEY)
        initial=service.db.snapshot(KEY)
        recovered=self.interrupt("before",71)
        self.assertEqual(recovered.db.snapshot(KEY),initial)
        self.assertEqual(recovered.advance(KEY,BATCH,revision=1),BATCH)
        self.assertTrue(recovered.compare(KEY)["passed"])
        self.assertGreater(recovered.verify(KEY)["fills"],0)

    def test_ledger_after_commit_rejects_duplicate_retry(self):
        service=Service(self.root)
        service.create("replay",{},key=KEY)
        recovered=self.interrupt("after",72)
        first=recovered.db.snapshot(KEY)
        self.assertEqual(first[0]["revision"],2)
        self.assertEqual(len(first[1]),BATCH)
        with self.assertRaises(Conflict):
            recovered.advance(KEY,BATCH,revision=1)
        self.assertEqual(first,recovered.db.snapshot(KEY))
        recovered.advance(KEY,5,revision=2)
        self.assertTrue(recovered.compare(KEY)["passed"])

    def test_publication_before_marker_leaves_all_old_files(self):
        m=self.interrupt("stage",73).market
        self.assertEqual(m.data(SYMBOLS),self.bars)
        self.assertEqual(m.instruments(),self.info)
        self.assertFalse((m.folder/".pending.json").exists())
        m.publish(self.bars,self.info)
        self.assertEqual(list(m.folder.glob("*.next")),[])

    def test_publication_mid_commit_completes_all_inputs(self):
        m=self.interrupt("publish",74).market
        expected={s:v[:-1] for s,v in self.bars.items()}
        self.assertEqual(m.data(SYMBOLS),expected)
        self.assertEqual(m.instruments()["ts"],self.info["ts"]-1000)
        self.assertFalse((m.folder/".pending.json").exists())
        self.assertEqual(list(m.folder.glob("*.next")),[])
        self.assertEqual(digest(Market(self.root).data(SYMBOLS)),digest(expected))


if __name__=="__main__":
    if len(sys.argv)==4 and sys.argv[2] in ("before","after","stage","publish"):
        child(*sys.argv[1:])
    else:
        unittest.main()
