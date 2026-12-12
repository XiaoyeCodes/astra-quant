"""Cross-process persistence, all-or-nothing validation, and real-time mode boundaries."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"bridge"))
from test_studio_engine import fixture, single, BTC
from app.studio.market import Market, SYMBOLS, HOUR, DEFAULT_RULES, atomic, boundary, now_ms
from app.studio.ledger import Ledger, Conflict, IntegrityError
from app.studio.service import Service
from app.studio.research import simulate
from app.studio.strategies import checked


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.market=Market(self.root)
        self.bars=fixture(400,boundary()//HOUR-400)
        for k,v in self.bars.items():
            atomic(self.market.path(k),v)
        atomic(self.market.folder/"instruments.json",{"ts":now_ms(),"rules":DEFAULT_RULES})
        self.s=Service(self.root)
        self.key=self.s.create("replay",single(),key="sample")

    def test_exact_recovery_and_replay(self):
        key=self.key
        self.s.advance(key,50,revision=1)
        after=Service(self.root)
        after.advance(key,500,revision=2)
        self.assertEqual(after.advance(key,5),0)
        d,rows,ev=after.db.snapshot(key)
        oracle=simulate(single(),self.bars,name=key)
        self.assertEqual(rows,oracle.rows)
        self.assertEqual(ev,oracle.events)
        self.assertEqual(d["state"],oracle.engine.state)
        self.assertTrue(after.verify(key)["ok"])
        copy=after.db.backup(self.root/"safe.sqlite")
        self.assertEqual(Ledger(copy).verify(key),after.verify(key))

    def test_new_run_is_idempotent(self):
        with self.assertRaises(Conflict):
            self.s.create("replay",single(),key=self.key)
        with self.assertRaises(ValueError):
            self.s.create("live",single())
        with self.assertRaises(ValueError):
            self.s.create("replay",{"leverage":100})
        with self.assertRaises(Conflict):
            self.s.advance(self.key,12,revision=0)

    def test_multi_book_sqlite_restart_exact_all_rows(self):
        c=checked({"gross":40,"perAsset":20,"symbols":list(reversed(SYMBOLS))})
        data={s:self.bars[s] for s in c["symbols"]}
        key=self.s.create("replay",c,key="many")
        for size in (1,7,12,29,66,1,14,90,500):
            other=Service(self.root)
            other.advance(key,size)
        d,rows,ev=other.db.snapshot(key)
        oracle=simulate(c,data,name=key)
        self.assertEqual(ev,oracle.events)
        self.assertEqual(rows,oracle.rows)
        self.assertEqual(d["state"],oracle.engine.state)
        self.assertTrue(other.verify(key)["ok"])

    def test_same_study_has_stable_hash(self):
        first,second=[self.s.db.report(self.s.study(single())) for _ in range(2)]
        self.assertNotEqual(first["id"],second["id"])
        for k in ("settingsHash","historyHash","eventsHash","curve","metrics"):
            self.assertEqual(first[k],second[k])

    def test_reproduce_study_including_stress_and_full_curve(self):
        key=self.s.study(single(),stress=True)
        doc=self.s.db.report(key)
        self.assertEqual(len(self.s.db.full_curve(doc)),388)
        self.assertTrue(self.s.reproduce(key)["checks"]["evaluation"])
        with self.s.db.transaction(True) as db:
            db.execute("UPDATE report_samples SET packed=X'00' WHERE report=?",(key,))
        with self.assertRaises(IntegrityError):
            self.s.reproduce(key)

    def test_reproduction_rejects_different_history(self):
        key=self.s.study(single())
        changed=list(self.bars[BTC])
        changed[120]=changed[120]._replace(v=23)
        atomic(self.market.path(BTC),changed)
        with self.assertRaisesRegex(ValueError,"原始行情"):
            self.s.reproduce(key)

    def test_changed_future_replay_is_refused_before_first_commit(self):
        changed=list(self.bars[BTC])
        changed[350]=changed[350]._replace(v=11)
        atomic(self.market.path(BTC),changed)
        with self.assertRaisesRegex(ValueError,"回放行情校验"):
            self.s.advance(self.key,3)
        self.assertEqual(self.s.verify(self.key)["bars"],0)

    def test_concurrent_modify(self):
        barrier=threading.Barrier(2)
        result=[]
        def worker(s):
            barrier.wait(timeout=4)
            try:
                s.advance(self.key,5,revision=1)
                result.append("ok")
            except Conflict:
                result.append("conflict")
        other=Service(self.root)
        t=threading.Thread(target=worker,args=(other,))
        t.start()
        worker(self.s)
        t.join(timeout=5)
        self.assertEqual(sorted(result),["conflict","ok"])
        self.assertEqual(self.s.verify(self.key)["bars"],5)

    def test_tamper_freezes_startup(self):
        self.s.advance(self.key,20)
        with self.s.db.transaction(True) as db:
            db.execute("UPDATE events SET body='{}' WHERE seq=1")
        after=Service(self.root)
        self.assertIn(self.key,after.problems)
        with self.assertRaises(IntegrityError):
            after.advance(self.key,20)

    def test_failure_rolls_back_whole_step(self):
        with self.s.db.transaction(True) as db:
            db.execute("CREATE TRIGGER fail BEFORE INSERT ON samples BEGIN SELECT RAISE(ABORT,'disk full'); END")
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            self.s.advance(self.key,20)
        self.assertEqual(self.s.verify(self.key)["bars"],0)
        self.assertEqual(self.s.db.read(self.key)["revision"],1)

    def test_corrupt_snapshot_does_not_take_down_other_books(self):
        other=self.s.create("replay",single())
        with self.s.db.transaction(True) as db:
            db.execute("UPDATE runs SET document='not-json' WHERE id=?",(self.key,))
        service=Service(self.root)
        self.assertEqual(service.db.scan()[1],[self.key])
        self.assertEqual([x["id"] for x in service.listing()],[other])
        self.assertEqual(service.advance(other,5),5)
        with self.assertRaises(IntegrityError):
            service.advance(self.key,5)

    def test_in_process_corruption_prevents_writes(self):
        self.s.advance(self.key,10)
        self.s.verify(self.key)
        with self.s.db.transaction(True) as db:
            db.execute("UPDATE events SET body='{}' WHERE seq=1")
        with self.assertRaises(IntegrityError):
            self.s.advance(self.key,10)
        self.assertEqual(self.s.db.read(self.key)["state"]["bars"],10)
        self.assertIn(self.key,self.s.problems)

    def test_paper_expired_rule_is_frozen(self):
        paper=self.s.create("paper",single())
        atomic(self.market.folder/"instruments.json",dict(rules=DEFAULT_RULES,ts=now_ms()-25*HOUR))
        with self.assertRaisesRegex(ValueError,"过期"):
            self.s.advance(paper)
        self.s.tick()
        self.s.verify(paper)
        self.assertIn("过期",self.s.problems[paper])

    def test_freeze_changes_and_recovery(self):
        self.s.advance(self.key,4)
        changed=list(self.bars[BTC])
        changed[15]=changed[15]._replace(v=1)
        atomic(self.market.path(BTC),changed)
        with self.assertRaisesRegex(ValueError,"预热行情"):
            self.s.advance(self.key,10)
        self.assertEqual(self.s.verify(self.key)["bars"],4)

    def test_paper_gap_not_auto_filled(self):
        k=self.s.create("paper",single())
        self.assertEqual(self.s.advance(k),0)
        past=boundary()//HOUR
        more=fixture(402,past-400)
        for sym,rows in more.items():
            atomic(self.market.path(sym),rows)
        with patch("app.studio.service.boundary",return_value=(past+2)*HOUR), \
             patch("app.studio.market.boundary",return_value=(past+2)*HOUR):
            self.s.tick()
            self.assertIn(k,self.s.problems)
            self.assertEqual(self.s.verify(k)["bars"],0)
            self.assertEqual(self.s.advance(k,recover=True),2)
            self.assertEqual(self.s.detail(k)["recovered"],2)

    def test_study_and_controls_separate(self):
        c=single()
        k=self.s.study(c)
        report=self.s.db.report(k)
        self.assertIn("eventsHash",report)
        self.assertEqual(report["metrics"]["initial"],10000)
        self.s.control(self.key,"pause")
        self.s.advance(self.key,25)
        self.assertEqual(self.s.detail(self.key)["metrics"]["trades"],0)
        self.s.control(self.key,"resume")
        self.s.advance(self.key,10)
        self.s.control(self.key,"halt")
        self.s.advance(self.key,10)
        d=self.s.detail(self.key)
        self.assertEqual(d["state"]["status"],"stopped")
        self.assertTrue(self.s.verify(self.key)["ok"])
        self.assertEqual(self.s.db.report(k),report)

    def test_sync_interrupted(self):
        end=boundary()
        old={s:self.market.read(s) for s in SYMBOLS}
        class Fail:
            def segment(self,s,a,b):
                raise ValueError("connection interrupted")
        self.market.feed=Fail()
        with self.assertRaises(ValueError):
            self.market.sync(90)
        for sym in SYMBOLS:
            self.assertEqual(self.market.read(sym,end),old[sym])
