"""Post-trade diagnostics must never change orders, returns or saved inputs."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path[:0]=[str(Path(__file__).resolve().parents[1]/"bridge")]
from test_studio_engine import fixture, single, BTC
from app.studio.intrabar import examine
from app.studio.matrix import DAY, sweep
from app.studio.market import Bar, DataError, HOUR, SYMBOLS, atomic, boundary, digest, encode
from app.studio.service import Service


class IntrabarTests(unittest.TestCase):
    def test_matrix_refuses_short_or_misaligned_history(self):
        from app.studio.market import Market
        with tempfile.TemporaryDirectory() as folder:
            m=Market(Path(folder))
            end=boundary()//DAY*DAY
            for s,rows in fixture(170*24,end//HOUR-170*24).items():
                atomic(m.path(s),rows)
            for dates in [(end+1,1,1),(end,1,True),(end,1,-1),(end,False,1),(end,1,11),
                          (end,3,1),(end+DAY,1,1),(end,1,3),(0,1,1)]:
                with self.assertRaises(ValueError):
                    sweep(m,*dates)

    def test_identical_end_and_budget_for_every_case_and_every_window(self):
        from app.studio.market import Market
        with tempfile.TemporaryDirectory() as folder:
            m=Market(Path(folder))
            end=boundary()//DAY*DAY
            for s,rows in fixture(175*24,end//HOUR-175*24).items():
                atomic(m.path(s),rows)
            batch=sweep(m,end,2,2)
            self.assertEqual(batch.pop("checksum"),digest(batch))
            early,late=batch["windows"]
            self.assertEqual(late,sweep(m,end,2,1))
            self.assertEqual(early["end"],late["start"])
            self.assertEqual(len(batch["summaries"]),21)
            for report in batch["windows"]:
                self.assertEqual(report["end"]-report["start"],2*DAY)
                self.assertEqual(len(report["trials"]),21)
                self.assertEqual(sum(len(t["config"]["books"])==5 for t in report["trials"]),3)
                for t in report["trials"]:
                    self.assertTrue(t["prefixPassed"] and t["reconciled"])
                    self.assertEqual(t["intrabar"]["historyHash"],report["periodHash"])
                    self.assertEqual(t["metrics"]["bars"]*t["config"]["hours"],48)
                    self.assertEqual(sum(b["weight"] for b in t["config"]["books"]),80)
            for i,s in enumerate(batch["summaries"]):
                returns=[r["trials"][i]["metrics"]["total"] for r in (early,late)]
                self.assertEqual(s["median"],sum(returns)/2)
                self.assertEqual(s["wins"],sum(x>0 for x in returns))
                self.assertEqual(s["losses"],sum(x<0 for x in returns))

    def test_four_hour_mark_recovers_before_main_close(self):
        qty=50.
        hours=[Bar(i*HOUR,100.,100.,min(100.,x),x,1.) for i,x in enumerate([100.,80.,100.,100.])]
        row=dict(ts=4*HOUR,equity=10000.,cash=5000.,exposure={BTC:qty*100})
        c=dict(single(),symbols=[BTC],hours=4)
        d=examine(c,{BTC:hours},[row])
        self.assertEqual(d["strategy"]["drawdown"],0)
        self.assertAlmostEqual(d["hourly"]["drawdown"],.1)
        self.assertEqual(d["hourly"]["troughTime"],2*HOUR)
        self.assertIsNone(d["hourly"]["peakTime"])
        self.assertEqual(d["hourly"]["trough"],9000.)
        self.assertEqual(d["investedHours"],4)

    def test_synchronous_high_then_low_is_separate_from_hourly_marks(self):
        first,second=SYMBOLS[:2]
        c=dict(single(),symbols=[first,second])
        tape={s:[Bar(0,100.,120.,80.,100.,1.)] for s in (first,second)}
        rows=[dict(ts=HOUR,equity=10000.,cash=0.,exposure={first:4000.,second:6000.})]
        result=examine(c,tape,rows)
        self.assertEqual(result["strategy"],result["hourly"])
        self.assertEqual(result["hourly"]["drawdown"],0.)
        stress=result["stress"]
        self.assertAlmostEqual(stress["drawdown"],1/3)
        self.assertEqual((stress["peak"],stress["trough"]),(12000.,8000.))
        self.assertEqual((stress["peakTime"],stress["troughTime"]),(0,0))

    def test_different_holdings_and_no_activity(self):
        c=dict(single(),symbols=[BTC])
        data={BTC:[Bar(i*HOUR,100.,200.,50.,100.,1.) for i in range(3)]}
        rows=[dict(ts=(i+1)*HOUR,equity=10000.,cash=10000.,exposure={BTC:0.}) for i in range(3)]
        self.assertEqual(examine(c,data,rows)["stress"]["drawdown"],0)
        rows[1].update(cash=6000.,exposure={BTC:4000.})
        result=examine(c,data,rows)
        self.assertEqual(result["investedHours"],1)
        self.assertEqual(result["stress"]["troughTime"],HOUR)
        self.assertAlmostEqual(result["stress"]["drawdown"],1-8000/14000)

    def test_mismatched_marks_rejected(self):
        c=dict(single(),symbols=[BTC])
        data={BTC:[Bar(0,100.,120.,80.,100.,1.)]}
        row=dict(ts=HOUR,equity=10000.,cash=0.,exposure={BTC:10000.})
        for bad in (dict(row,ts=2*HOUR),dict(row,equity=9999.),dict(row,exposure={}),
                    dict(row,exposure={BTC:-1.},cash=10001.),dict(row,cash=-10.)):
            with self.assertRaises(DataError):
                examine(c,data,[bad])
        with self.assertRaises(DataError):
            examine(c,data,[])

    def test_daily_aggregate_cannot_mask_hourly_revision(self):
        with tempfile.TemporaryDirectory() as folder:
            svc=Service(Path(folder))
            end=boundary()//(24*HOUR)*24*HOUR
            tape=fixture(48*24,end//HOUR-48*24)
            for s,series in tape.items():
                atomic(svc.market.path(s),series)
            key=svc.study(dict(single(),hours=24))
            saved=svc.db.report(key)
            self.assertTrue(svc.reproduce(key)["passed"])
            d=svc.intrabar(key)
            self.assertEqual(d["count"],36*24)
            self.assertTrue(d["sealed"])
            self.assertEqual(d["historyHash"],saved["hourlyHash"])
            self.assertEqual(d.pop("checksum"),digest(d))
            before=svc.market.data(SYMBOLS,24)
            # Reallocate volume inside one day while keeping its aggregate identical.
            v=tape[BTC]
            v[-3],v[-2]=v[-3]._replace(v=9999.),v[-2]._replace(v=10001.)
            atomic(svc.market.path(BTC),v)
            self.assertEqual(svc.market.data(SYMBOLS,24),before)
            for method in (svc.intrabar,svc.reproduce):
                with self.assertRaisesRegex(DataError,"逐小时"):
                    method(key)
            self.assertEqual(svc.db.report(key),saved)
            # Legacy studies cannot certify the original detail tape.
            saved.pop("hourlyHash")
            with svc.db.transaction(True) as conn:
                conn.execute("UPDATE reports SET body=?,checksum=? WHERE id=?",(encode(saved),digest(saved),key))
            self.assertFalse(svc.intrabar(key)["sealed"])
            self.assertTrue(svc.reproduce(key)["passed"])
            self.assertFalse(svc.db.runs())
