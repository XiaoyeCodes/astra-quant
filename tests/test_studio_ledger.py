"""Cross-process persistence, all-or-nothing validation, and real-time mode boundaries."""
import json
import sqlite3
from contextlib import closing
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
from app.studio.market import digest, encode
from app.studio.research import simulate
from app.studio.strategies import checked, default_config, new_config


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

    def test_empty_or_unrelated_database_is_not_silently_initialized(self):
        path=self.root/"damaged.db"
        path.touch()
        with self.assertRaisesRegex(IntegrityError,"截断"):
            Ledger(path)
        self.assertEqual(path.stat().st_size,0)
        with closing(sqlite3.connect(path)) as con:
            con.execute("CREATE TABLE other (id INT)")
        raw=path.read_bytes()
        with self.assertRaisesRegex(IntegrityError,"版本信息"):
            Ledger(path)
        self.assertEqual(raw,path.read_bytes())
        with closing(sqlite3.connect(path)) as con:
            con.execute("PRAGMA user_version=1")
        with self.assertRaisesRegex(IntegrityError,"核心表"):
            Ledger(path)

    def test_orphan_log_is_kept_without_creating_new_database(self):
        path=self.root/"missing.db"
        journal=path.with_name("missing.db-wal")
        journal.write_bytes(b"retain")
        with self.assertRaisesRegex(IntegrityError,"主文件"):
            Ledger(path)
        self.assertFalse(path.exists())
        self.assertEqual(journal.read_bytes(),b"retain")

    def test_verification_rejects_orphaned_foreign_keys(self):
        from app.studio.backup import check_database
        with closing(sqlite3.connect(self.s.db.path)) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("INSERT INTO samples VALUES('missing',123,'{}')")
            conn.commit()
        with self.assertRaisesRegex(IntegrityError,"失去关联"):
            check_database(self.s.db.path)

    def test_backup_rejects_inconsistent_research_index(self):
        from app.studio.backup import backup
        key=self.s.study(single())
        with self.s.db.transaction(True) as conn:
            conn.execute("UPDATE report_scope SET scope=? WHERE report=?",("wrong",key))
        dest=self.root/"should-not-exist.zip"
        with self.assertRaisesRegex(IntegrityError,"对比索引"):
            backup(self.s,dest)
        self.assertFalse(dest.exists())

    def test_deep_verification_replays_all_then_detects_changed_inputs(self):
        from app.studio.backup import verify_workspace
        self.s.advance(self.key,9)
        self.s.control(self.key,"archive")
        self.s.study(single())
        current=self.market.instruments()
        self.market.publish(self.bars,current)
        report=verify_workspace(self.s,deep=True)
        self.assertTrue(report["sealed"])
        self.assertEqual(report["replay"][0]["bars"],9)
        self.assertEqual(report["studies"][0]["bars"],388)
        self.assertEqual(report["market"][BTC]["hours"],400)
        changed=list(self.bars[BTC])
        changed[-1]=changed[-1]._replace(v=555.)
        self.market.publish({**self.bars,BTC:changed},current)
        self.assertTrue(verify_workspace(self.s)["ok"])
        with self.assertRaisesRegex(ValueError,"行情已变化"):
            verify_workspace(self.s,deep=True)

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

    def test_prefix_reconstruction_replays_commands_from_entered_intent(self):
        key=self.s.create("replay",{})
        self.s.advance(key,1)
        self.s.control(key,"pause","trend")
        self.s.advance(key,10)
        self.s.control(key,"resume","trend")
        self.s.control(key,"halt","trend")
        self.s.advance(key,5)
        self.s.control(key,"archive")
        reopened=Service(self.root)
        compared=reopened.compare(key)
        self.assertEqual(compared["controls"],4)
        self.assertEqual(compared["bars"],16)
        self.assertTrue(compared["passed"])
        self.assertEqual(compared["revision"],reopened.verify(key)["revision"])
        self.assertTrue(self.s.compare(self.key)["passed"])
        # Equal input and original accounting, changed strategy implementation.
        with patch("app.studio.engine.targets",return_value=({},"Changed")):
            with self.assertRaisesRegex(IntegrityError,"事件"):
                self.s.compare(key)

    def test_old_paper_inputs_are_protected_beyond_lookback(self):
        key=self.s.create("paper",single())
        t=boundary()
        future=fixture(430,t//HOUR-400)
        for sym,rows in future.items():
            atomic(self.market.path(sym),rows)
        with patch("time.time_ns",return_value=(t+24*HOUR+30_000)*1_000_000):
            atomic(self.market.folder/"instruments.json",dict(rules=DEFAULT_RULES,ts=now_ms()))
            self.s.advance(key,recover=True)
            self.assertTrue(self.s.compare(key)["passed"])
            change=list(future[BTC])
            change[400]=change[400]._replace(v=1.)
            atomic(self.market.path(BTC),change)
            with self.assertRaisesRegex(ValueError,"历史行情"):
                self.s.advance(key)
            with self.assertRaisesRegex(ValueError,"历史行情"):
                self.s.compare(key)

    def test_reproduce_study_including_stress_and_full_curve(self):
        key=self.s.study(single(),stress=True)
        doc=self.s.db.report(key)
        self.assertEqual(len(self.s.db.full_curve(doc)),388)
        self.assertTrue(self.s.reproduce(key)["checks"]["evaluation"])
        with self.s.db.transaction(True) as db:
            db.execute("UPDATE report_samples SET packed=X'00' WHERE report=?",(key,))
        with self.assertRaises(IntegrityError):
            self.s.reproduce(key)

    def test_stress_calendar_does_not_move_when_cache_grows(self):
        for sym,rows in self.bars.items():
            atomic(self.market.path(sym),rows[20:])
        key=self.s.study(single(),stress=True)
        doc=self.s.db.report(key)
        self.assertEqual(doc["start"],self.bars[BTC][32].t)
        self.assertEqual(doc["evaluation"]["start"],self.bars[BTC][35].t)
        self.assertEqual(doc["evaluation"]["inputs"],dict(warmupBars=15,
            historyStart=self.bars[BTC][20].t,
            historyHash=digest({s:v[20:] for s,v in self.bars.items()})))
        for sym,rows in self.bars.items():
            atomic(self.market.path(sym),rows)
        self.assertTrue(Service(self.root).reproduce(key)["checks"]["evaluation"])
        # The previous release already stored the common calendar. It can be
        # replayed without inventing a seal for inputs that were never hashed.
        doc["evaluation"].pop("inputs")
        with self.s.db.transaction(True) as db:
            db.execute("UPDATE reports SET body=?, checksum=? WHERE id=?",(encode(doc),digest(doc),key))
        self.assertTrue(self.s.reproduce(key)["checks"]["evaluation"])

    def test_stress_seals_only_the_required_extended_lookback(self):
        begin=self.bars[BTC][55].t
        end=self.bars[BTC][300].t
        key=self.s.study(single(),begin=begin,end=end,stress=True)
        baseline=self.s.study(single(),begin=begin,end=end)
        changed=list(self.bars[BTC])
        for i in (39,300):
            changed[i]=changed[i]._replace(v=152.)
        atomic(self.market.path(BTC),changed)
        self.assertTrue(self.s.reproduce(key)["passed"])
        changed[40]=changed[40]._replace(v=123.)
        atomic(self.market.path(BTC),changed)
        self.assertTrue(self.s.reproduce(baseline)["passed"])
        with self.assertRaisesRegex(ValueError,"稳健性验证.*校验"):
            self.s.reproduce(key)

    def test_stress_refuses_truncated_extra_history(self):
        key=self.s.study(single(),begin=self.bars[BTC][50].t,stress=True)
        for sym,rows in self.bars.items():
            atomic(self.market.path(sym),rows[38:])
        with self.assertRaisesRegex(ValueError,"稳健性验证.*缺失"):
            self.s.reproduce(key)

    def test_independent_windows_are_equal_calendar_resets(self):
        start,end=self.bars[BTC][50].t,self.bars[BTC][397].t
        a=self.s.study(single(),begin=start,end=end)
        bconf=single()
        bconf["books"][0]["window"]=32
        b=self.s.study(bconf,begin=start,end=end)
        actual=self.s.windows(a,7,b)
        self.assertEqual(self.s.windows(a,7,b),actual)
        self.assertEqual(actual["omittedBars"],11)
        self.assertEqual(actual["count"],2)
        self.assertEqual(actual["start"],end-336*HOUR)
        self.assertEqual(actual["end"],end)
        self.assertEqual(actual["rows"][0]["end"],actual["rows"][1]["start"])
        self.assertEqual(len(self.s.db.reports()),2)
        for row in actual["rows"]:
            for i,c in enumerate((single(),bconf)):
                offset=(row["start"]-self.bars[BTC][0].t)//HOUR
                trial=simulate(c,self.bars,DEFAULT_RULES,offset,offset+168)
                item=row["trials"][i]
                self.assertEqual(item["total"],trial.metrics["total"])
                self.assertEqual(item["eventsHash"],digest(trial.events))
                self.assertEqual(item["bars"],168)
        for s in actual["summaries"]:
            self.assertEqual(s["wins"]+s["losses"]+s["zeros"],2)
        checksum=actual.pop("checksum")
        self.assertEqual(checksum,digest(actual))

    def test_windows_reject_different_costs_or_modified_warmup(self):
        base=single()
        start=self.bars[BTC][50].t
        a=self.s.study(base,begin=start)
        b=self.s.study(dict(base,slipBps=8),begin=start)
        for other in (b,a):
            with self.assertRaises(ValueError):
                self.s.windows(a,7,other)
        for days in (False,7.,0,9,180):
            with self.assertRaises(ValueError):
                self.s.windows(a,days)
        base["books"][0]["window"]=48
        c=self.s.study(base,begin=start)
        changed=list(self.bars[BTC])
        changed[5]=changed[5]._replace(v=333.)
        atomic(self.market.path(BTC),changed)
        self.assertEqual(self.s.windows(a,7)["count"],2)
        with self.assertRaisesRegex(ValueError,"原始行情"):
            self.s.windows(a,7,c)

    def test_windows_respect_4h_alignment_and_limit(self):
        m=Market(self.root)
        end=(boundary()//(4*HOUR))*(4*HOUR)
        for sym,bars in fixture(2400,end//HOUR-2400).items():
            atomic(m.path(sym),bars)
        a=self.s.study(dict(single(),hours=4))
        out=self.s.windows(a,7)
        self.assertEqual(out["count"],10)
        self.assertEqual(out["end"],end)
        self.assertEqual(out["barsPerWindow"],42)
        self.assertGreater(out["omittedBars"],0)
        self.assertEqual(out["rows"][-1]["trials"][0]["bars"],42)

    def test_browser_and_cli_share_report_fingerprints(self):
        a=self.s.db.report(self.s.study({}))
        b=self.s.db.report(self.s.study({"capital":10000,"slipBps":5.0,"cooldown":0}))
        for field in ("settingsHash","comparisonGroup","samplesHash","eventsHash","metrics"):
            self.assertEqual(a[field],b[field],field)
        self.assertTrue(self.s.reproduce(b["id"])["passed"])
        self.assertTrue(self.s.compare(self.key)["passed"])

    def test_normalization_retains_fraction_and_declared_order(self):
        a=default_config()
        a["symbols"].reverse()
        a["books"].reverse()
        a["capital"]=10000.05
        a["books"][1]["weight"]=23.125
        self.assertEqual(a,new_config(a))
        self.assertNotEqual(digest(a),digest(default_config()))
        for bad in ({"delay":1.0},{"hours":4.0},{"capital":True},{"slipBps":1e20}):
            with self.assertRaises(ValueError):
                new_config(bad)

    def test_old_chart_checked_against_exact_rerun(self):
        key=self.s.study(single())
        old=self.s.db.report(key)
        old.pop("plotVersion")
        old.pop("beforeFlat")
        old["curve"]=self.s.db.full_curve(old)[::7]
        def update():
            with self.s.db.transaction(True) as db:
                db.execute("UPDATE reports SET body=?, checksum=? WHERE id=?",(encode(old),digest(old),key))
        update()
        self.assertTrue(self.s.reproduce(key)["passed"])
        old["curve"][4]["equity"]+=1
        update()
        with self.assertRaisesRegex(IntegrityError,"历史图表"):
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

    def test_shifted_event_primary_key_never_blocks_a_silent_next_insert(self):
        self.s.advance(self.key,90)
        with self.s.db.transaction(True) as db:
            changed=db.execute("UPDATE events SET seq=seq+1 WHERE run=? AND seq="
                               "(SELECT MAX(seq) FROM events WHERE run=?)",(self.key,self.key))
            self.assertEqual(changed.rowcount,1)
        with self.assertRaisesRegex(IntegrityError,"主键"):
            self.s.compare(self.key)
        self.assertIn(self.key,Service(self.root).problems)

    def test_shifted_sample_primary_key_prevents_export_and_advance(self):
        self.s.advance(self.key,3)
        with self.s.db.transaction(True) as db:
            db.execute("UPDATE samples SET ts=ts+? WHERE run=? AND ts="
                       "(SELECT MAX(ts) FROM samples WHERE run=?)",(HOUR,self.key,self.key))
        for action in (self.s.verify,self.s.audit,self.s.compare):
            with self.assertRaisesRegex(IntegrityError,"主键"):
                action(self.key)
        with self.assertRaisesRegex(IntegrityError,"主键"):
            self.s.advance(self.key,1)
        self.assertEqual(self.s.db.read(self.key)["revision"],2)

    def test_mismatched_snapshot_index_is_quarantined(self):
        with self.s.db.transaction(True) as db:
            db.execute("UPDATE runs SET changed=changed+1 WHERE id=?",(self.key,))
        self.assertEqual(self.s.db.scan(),([],[self.key]))
        with self.assertRaises(IntegrityError):
            self.s.verify(self.key)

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
            self.assertEqual(self.s.detail(k)["forward"]["recovered"],2)
            self.assertEqual(self.s.detail(k)["forward"]["timely"],0)
            self.assertFalse(self.s.detail(k)["forward"]["complete"])

    def test_weekly_reviews_require_real_elapsed_periods_and_unique_signoff(self):
        from app.studio.market import Bar
        day=24*HOUR
        t=boundary()//day*day
        history=[Bar(t+i*HOUR,100,101,99,100,1000) for i in range(-14*24,29*24)]
        # A controlled clock only tests the counters. It is never operational evidence.
        c=single()
        c["hours"]=24
        for s in SYMBOLS:
            atomic(self.market.path(s),history)
        with patch("time.time_ns") as clock:
            for i in range(30):
                ts=t+i*day+60000
                clock.return_value=ts*1_000_000
                atomic(self.market.folder/"instruments.json",dict(rules=DEFAULT_RULES,ts=ts))
                if i==0:
                    key=self.s.create("paper",c)
                    self.assertFalse(self.s.detail(key)["forward"]["canReview"])
                    continue
                self.assertEqual(self.s.advance(key),1)
                if i in (5,12,19,26):
                    self.assertTrue(self.s.detail(key)["forward"]["canReview"])
                    self.s.control(key,"review")
                    with self.assertRaises(ValueError):
                        Service(self.root).control(key,"review")
                d=self.s.detail(key)
                self.assertEqual(d["forward"]["timely"],i)
                self.assertEqual(d["forward"]["complete"],i==29)
                self.assertFalse(d["forward"]["live"])
            self.assertEqual(d["forward"]["reviewed"],[1,2,3,4])
            self.assertEqual(d["reviews"][-1]["week"],4)
            self.assertEqual(len(d["reviews"][-1]["checksum"]),64)
            self.s.control(key,"pause")
            self.assertFalse(self.s.detail(key)["forward"]["complete"])

    def test_delayed_receipt_and_archiving_without_a_fictitious_exit(self):
        t=boundary()
        k=self.s.create("paper",{})
        for sym,rows in fixture(403,t//HOUR-400).items():
            atomic(self.market.path(sym),rows)
        with patch("time.time_ns") as clock:
            for i in (1,2):
                clock.return_value=(t+i*HOUR+1200_000)*1_000_000
                with self.assertRaisesRegex(ValueError,"此前的收盘"):
                    self.s.control(k,"pause")
                self.s.advance(k)
            d=self.s.detail(k)
            self.assertEqual(d["forward"]["delayed"],2)
            holdings=d["state"]["books"]["balance"]["positions"]
            self.assertTrue(holdings)
            with self.assertRaisesRegex(ValueError,"全部持仓"):
                self.s.control(k,"archive")
            self.s.control(k,"seal")
            after=Service(self.root).detail(k)
            self.assertTrue(after["archived"] and after["unclosed"])
            self.assertEqual(holdings,after["state"]["books"]["balance"]["positions"])
            self.assertEqual(after["metrics"]["trades"],d["metrics"]["trades"])
            self.assertEqual(after["state"]["pending"],[])
            self.assertEqual(after["events"][-1]["kind"],"sealed")
            self.assertTrue(self.s.compare(k)["passed"])
            with self.assertRaisesRegex(ValueError,"已归档"):
                self.s.advance(k)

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

    def _interrupted_publish(self):
        import os
        replace=os.replace
        def interrupt(src,dst):
            if Path(dst).name=="ETHUSDT.json":
                raise OSError("power lost between two assets")
            return replace(src,dst)
        incoming={s:[bar._replace(v=bar.v+11) for bar in rows] for s,rows in self.bars.items()}
        info={"rules":DEFAULT_RULES,"ts":now_ms()-1000}
        with patch("app.studio.market.os.replace",side_effect=interrupt), self.assertRaisesRegex(OSError,"power lost"):
            self.market.publish(incoming,info)
        self.assertTrue((self.market.folder/".pending.json").exists())
        return incoming,info

    def test_mid_publish_restart_rolls_forward_without_mixing_inputs(self):
        incoming,info=self._interrupted_publish()
        restarted=Market(self.root)
        self.assertEqual(restarted.data(SYMBOLS),incoming)
        self.assertEqual(restarted.instruments(),info)
        self.assertFalse((self.market.folder/".pending.json").exists())
        self.assertFalse(list(self.market.folder.glob("*.next")))
        # Even a structurally valid edit to past volume is now detectable.
        atomic(self.market.path(BTC),self.bars[BTC])
        with self.assertRaisesRegex(ValueError,"校验失败"):
            restarted.read(BTC)

    def test_missing_staged_file_prevents_any_partial_read(self):
        self._interrupted_publish()
        (self.market.folder/"ETHUSDT.json.next").unlink()
        m=Market(self.root)
        with self.assertRaisesRegex(ValueError,"提交不完整"):
            m.read(BTC)
        with self.assertRaisesRegex(ValueError,"提交不完整"):
            m.instruments()
        self.assertTrue(all(not row["current"] for row in m.summary().values()))

    def test_failure_before_marker_keeps_previous_files(self):
        from app.studio import market
        before=self.market.data(SYMBOLS)
        def write(path,value):
            if path.name==".pending.json":
                raise OSError("disk full")
            return atomic(path,value)
        with patch.object(market,"atomic",side_effect=write), self.assertRaises(OSError):
            self.market.publish({s:rows[1:] for s,rows in before.items()},self.market.instruments())
        self.assertEqual(Market(self.root).data(SYMBOLS),before)
        self.market.publish(before,self.market.instruments())
        self.assertFalse(list(self.market.folder.glob("*.next")))

    def test_publication_rejects_bad_inputs_before_staging(self):
        current=self.market.instruments()
        self.market.publish(self.bars,current)
        original=(self.market.folder/"checksums.json").read_bytes()
        future=self.bars[BTC][-1]._replace(t=boundary()+HOUR)
        for broken in ([],self.bars[BTC][:-1],self.bars[BTC]+[future],
                       self.bars[BTC]+self.bars[BTC][-1:],self.bars[BTC][1:10]+self.bars[BTC][11:]):
            with self.assertRaises(ValueError):
                self.market.publish({**self.bars,BTC:broken},current)
        with self.assertRaises(ValueError):
            self.market.publish(self.bars,dict(current,ts=now_ms()+HOUR))
        self.assertEqual(original,(self.market.folder/"checksums.json").read_bytes())
        self.assertEqual(self.bars,Market(self.root).data(SYMBOLS))
        self.assertFalse(list(self.market.folder.glob("*.next")))

    def test_sealed_history_backup_and_missing_file(self):
        from app.studio.backup import backup,restore
        self.market.publish(self.bars,self.market.instruments())
        dest=self.root/"test.zip"
        backup(self.s,dest)
        restored=Market(restore(dest,self.root/"new"))
        self.assertEqual(restored.data(SYMBOLS),self.market.data(SYMBOLS))
        self.assertTrue((restored.folder/"checksums.json").exists())
        self.market.path(BTC).unlink()
        with self.assertRaisesRegex(ValueError,"缺失"):
            backup(self.s,self.root/"invalid.zip")
