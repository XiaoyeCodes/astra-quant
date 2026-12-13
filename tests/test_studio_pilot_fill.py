"""No API access. Exact local fills and safety checks at a fake BTC top of book."""
import json
from pathlib import Path
import random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
from app.studio.pilot_fill import new_account, validate, mark, execute

NOW = 1735747199000  # 2025-01-01 23:59:59 in Beijing
RULES = dict(price=2, size=6, min=1., minQty=0., maxQty=0.)


def book(ts=NOW, bid=50000., ask=None, **kw):
    ask = bid + .01 if ask is None else ask
    return dict(dict(ts=ts, bid=bid, ask=ask, bidQty=1., askQty=1., last=(bid+ask)/2), **kw)


def trade(a, action, target, tick, rules=RULES, force=False):
    return execute(a, tick, tick["ts"], dict(action=action, targetPct=target), rules, force=force)


class PilotFill(unittest.TestCase):
    def test_round_trip(self):
        a = new_account()
        self.assertTrue(validate(a))
        x = trade(a, "buy", 5, book())
        self.assertEqual((x["fillSide"], x["price"]), ("buy", 50025.02))
        self.assertAlmostEqual(x["fee"], x["qty"]*x["price"]*.001, places=8)
        self.assertAlmostEqual(a["avgPrice"] * a["qty"], 10000 - a["cash"], places=7)
        self.assertAlmostEqual(a["equity"], a["cash"] + a["qty"]*50000)
        self.assertTrue(4.999 < a["exposurePct"] <= 5)
        self.assertGreater(a["avgPrice"], x["price"])
        self.assertLess(a["pnl"], 0)
        y = trade(a, "sell", 0, book(NOW+1, bid=51000.01))
        self.assertEqual(y["price"], 50974.5)
        self.assertEqual(y["qty"], x["qty"])
        self.assertEqual((a["qty"], a["avgPrice"], a["basis"], a["streak"]), (0., 0., 0., 0))
        self.assertEqual(a["realized"], a["pnl"])
        self.assertAlmostEqual(a["fees"], x["fee"]+y["fee"])
        self.assertGreater(a["realized"], 0)
        self.assertTrue(validate(a))

    def test_hold_marks_no_cross_and_no_double_fill(self):
        a = new_account()
        q = book(askQty=.001)
        self.assertEqual(trade(a, "buy", 5, q)["qty"], .001)
        self.assertIsNone(trade(a, "buy", 5, q)["fillSide"])
        held = a["qty"]
        for i, (action, pct) in enumerate([("hold", 0), ("buy", 0), ("sell", 4)], 1):
            r = trade(a, action, pct, book(NOW+i, bid=49000))
            self.assertEqual((r["fillSide"],r["qty"],r["fee"],r["price"]), (None,0.,0.,0.))
            self.assertEqual(a["qty"], held)
            self.assertEqual(a["bid"], 49000)
        self.assertEqual(a["fills"], 1)

    def test_partial_depth_max_qty_and_reduce(self):
        a = new_account()
        r = trade(a, "buy", 5, book(askQty=.00200067))
        self.assertEqual(r["qty"], .002)
        self.assertIn("一档", r["note"])
        self.assertEqual(trade(a, "buy", 5, book(NOW+1), dict(RULES, maxQty=.0025))["qty"], .0025)
        self.assertEqual(a["qty"], .0045)
        before = a["avgPrice"]
        trade(a,"sell",1,book(NOW+2, bid=50500))
        self.assertAlmostEqual(a["avgPrice"], before, places=4)
        self.assertTrue(.999 <= a["exposurePct"] <= 1.001)
        self.assertEqual(trade(a, "sell", 0, book(NOW+3,bidQty=.0005), force=True)["qty"], .0005)
        self.assertGreater(a["qty"],0.)
        self.assertTrue(validate(a))

    def test_force_dust_still_honours_quote(self):
        a = new_account()
        self.assertIsNone(trade(a, "buy", 5, book(askQty=.00001))["fillSide"])
        self.assertIsNone(trade(a, "buy", 5, book(askQty=.0005), dict(RULES, minQty=.001))["fillSide"])
        trade(a, "buy", 5, book(askQty=.001001))
        trade(a, "sell", 0, book(NOW+1, bidQty=.001))
        self.assertEqual(a["qty"], .000001)
        self.assertIsNone(trade(a, "sell", 0, book(NOW+2))["fillSide"])
        self.assertIsNone(trade(a,"sell",0,book(NOW+3,bidQty=.0000001),force=True)["fillSide"])
        r = trade(a,"sell",0,book(NOW+4),dict(RULES,size=5),force=True)
        self.assertTrue(r["dust"])
        self.assertIn("尾差", r["note"])
        self.assertEqual((a["qty"],a["cash"]), (0.,a["equity"]))
        self.assertEqual(a["pnl"],a["realized"])

    def test_avoid_immediate_stop_from_extreme_spread(self):
        a = new_account()
        result = trade(a, "buy", 5, book(ask=95000.))
        self.assertIsNone(result["fillSide"])
        self.assertIn("价差", result["note"])
        self.assertEqual(a["cash"], 10000.)

    def test_beijing_day_reset_and_daily_stop(self):
        a = new_account()
        trade(a, "buy", 5, book())
        self.assertEqual(a["day"],"2025-01-01")
        previous = a["equity"]
        self.assertIn("单日", mark(a, book(NOW+1000,bid=25000), NOW+1000))
        self.assertEqual(a["day"], "2025-01-02")
        self.assertEqual(a["dayStart"], previous)
        self.assertIsNone(trade(a, "buy", 5, book(NOW+2000,bid=25000))["fillSide"])

    def test_peak_stop(self):
        a = new_account()
        trade(a, "buy", 5, book())
        self.assertIsNone(mark(a, book(NOW+1,bid=180000), NOW+1))
        self.assertIn("回撤", mark(a, book(NOW+2,bid=50000), NOW+2))

    def test_fee_inclusive_stop_and_mark(self):
        a = new_account()
        trade(a, "buy", 5, book())
        self.assertGreater(a["avgPrice"] * .94, 47040.)
        self.assertIn("6%",mark(a,book(NOW+1,bid=47040),NOW+1))
        self.assertIsNone(trade(a,"buy",5,book(NOW+2,bid=47040))["fillSide"])
        self.assertEqual(trade(a,"sell",0,book(NOW+3,bid=47040),force=True)["fillSide"],"sell")
        self.assertEqual(a["qty"],0.)

    def test_streak(self):
        a = new_account()
        for n in range(4):
            trade(a,"buy",5,book(NOW+n*2))
            r = trade(a, "sell", 0, book(NOW+n*2+1))
        self.assertIn("连续", r["risk"])
        self.assertIn("连续", mark(a, book(NOW+10), NOW+10))
        self.assertIsNone(trade(a,"buy",5,book(NOW+11))["fillSide"])

    def test_bad_quotes_do_not_mutate(self):
        a = new_account()
        mark(a,book(),NOW)
        before = a.copy()
        for bad in [book(NOW-1), book(NOW+1501), book(NOW,ask=49000),book(bidQty=0),
                    book(ask=float("nan")),book(last=float("inf")),book(ts=True), {},
                    book(askQty=True),book(last=-1)]:
            with self.assertRaises(ValueError):
                mark(a,bad,NOW)
            self.assertEqual(a,before)
        with self.assertRaises(ValueError):
            execute(a, book(), NOW+5001, dict(action="sell",targetPct=0), RULES, force=True)
        self.assertEqual(a,before)
        q = book()
        del q["last"]
        mark(a,q,NOW)
        self.assertEqual(a["last"],50000.005)

    def test_bad_inputs_are_atomic(self):
        a = new_account()
        for action, pct, force in [("buy",1,True), ("sell",1,True), ("long",2,False),
                                   ("buy",True,False),("buy",5.0,False),("sell",-1,False),
                                   ("buy",6,False)]:
            with self.assertRaises(ValueError):
                trade(a,action,pct,book(),force=force)
        for r in [dict(RULES, price=15), dict(RULES, size=-1), {}, dict(RULES,min=0)]:
            with self.assertRaises(ValueError):
                trade(a,"buy",1,book(),r)
        self.assertEqual(a,new_account())
        for k in ["qty","equity","basis","exposurePct","cash","realized","pnl","avgPrice"]:
            with self.assertRaises(ValueError):
                validate(dict(a,**{k:1.}))

    def test_seeded_json_sequence(self):
        rng = random.Random(42)
        a = new_account()
        fills = 0
        for i in range(500):
            q = book(NOW+i, bid=round(rng.uniform(47500,51000),2),
                     askQty=rng.uniform(.0001,.006), bidQty=rng.uniform(.0001,.006))
            if mark(a,q,NOW+i):
                if a["qty"]:
                    trade(a, "sell", 0, q, force=True)
                a = new_account()
                continue
            action = rng.choice(["buy","sell","hold"])
            out = trade(a, action, rng.randrange(6), q)
            a = json.loads(json.dumps(a,allow_nan=False))
            self.assertTrue(validate(a))
            if out["fillSide"]:
                fills += 1
                if action == "buy":
                    self.assertLessEqual(a["exposurePct"],5.)
                self.assertLessEqual(out["qty"],q["askQty" if action=="buy" else "bidQty"])
        self.assertGreater(fills,50)
