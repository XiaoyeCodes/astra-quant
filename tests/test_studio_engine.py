"""Acceptance tests for the shared execution path. No network or credentials."""
import copy
import math
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"bridge"))

from app.studio.engine import Portfolio, day
from app.studio.execution import proof, reserved, totals
from app.studio.ledger import reconcile, IntegrityError
from app.studio.market import HOUR, SYMBOLS, Bar, aggregate, align, validate, DataError
from app.studio.research import simulate, evaluation
from app.studio.metrics import sampled, before_flat, max_dd
from app.studio.strategies import checked

BTC = SYMBOLS[0]


def fixture(n=320, start=0):
    out = {}
    for j,s in enumerate(SYMBOLS):
        bars = []
        opening = 100
        for i in range(n):
            close = 100+8*math.sin(i/(5+2*j)) + 0.03*i
            bars.append(Bar((i+start)*HOUR,opening,max(opening,close)+.1,min(opening,close)-.1,close,10000.))
            opening = close
        out[s] = bars
    return out


def single():
    return checked(dict(books=[dict(id="trend", symbol=BTC, weight=100, window=12)]))


class ChartTests(unittest.TestCase):
    def test_downsampling_preserves_true_drawdown_and_both_series(self):
        seq=[100,93,160,99,180,161,174,165]
        rows=[dict(ts=i,equity=v,benchmark=b) for i,(v,b) in
              enumerate(zip(seq,[100,97,95,91,82,202,20,150]))]
        points=sampled(rows,7,initial=101.)
        self.assertEqual([p["ts"] for p in points],[0,1,3,4,5,6,7])
        self.assertEqual(max(p["dd"] for p in points),max_dd([101]+seq))
        self.assertAlmostEqual(points[2]["dd"],1-99/160)
        self.assertNotIn("dd",rows[0])

    def test_focus_includes_flat_and_initial_loss(self):
        rows=[dict(ts=i,equity=9,benchmark=11) for i in range(3)]
        self.assertEqual(before_flat(rows,dict(afterFlat=0)),[])
        points=before_flat(rows,dict(initial=10,afterFlat=2))
        self.assertEqual(len(points),1)
        self.assertAlmostEqual(points[0]["dd"],.1)
        self.assertEqual(sampled([]),[])

    def test_large_plot_sorted_bounded_and_exact(self):
        seq=[100+20*math.sin(i/20)+math.cos(i/14) for i in range(43824)]
        rows=[dict(ts=i,equity=v,benchmark=100+3*math.sin(i/12)) for i,v in enumerate(seq)]
        points=sampled(rows,initial=100)
        self.assertLessEqual(len(points),360)
        self.assertEqual([p["ts"] for p in points],sorted(set(p["ts"] for p in points)))
        self.assertEqual((points[0]["ts"],points[-1]["ts"]),(0,len(seq)-1))
        self.assertEqual(max(p["dd"] for p in points),max_dd([100]+seq))
        for func in (min,max):
            self.assertEqual(func(p["benchmark"] for p in points),func(p["benchmark"] for p in rows))


class TimelineTests(unittest.TestCase):
    def test_market_validation(self):
        rows = fixture(100)[BTC]
        self.assertEqual(len(validate(rows[::-1],99*HOUR)),99)
        for invalid in (rows+rows[:1],rows[:2]+rows[3:],[rows[1]._replace(o=0)],
                        [rows[0]._replace(v=float("nan"))],[[True]*6]):
            with self.assertRaises(DataError):
                validate(invalid,100*HOUR)
        self.assertEqual(len(aggregate(rows[2:],24)),3)
        aligned = align({"x":rows, "y":rows[12:98]},4)
        self.assertEqual(aligned["x"][0].t,12*HOUR)
        self.assertEqual(aligned["x"][-1].t,92*HOUR)

    def test_untrusted_config(self):
        for raw in ({"live":True},{"capital":True},{"gross":101},{"hours":2},{"hours":True},
                    {"feeBps":float("nan")},{"symbols":["ETHUSDT","ETHUSDT"]},{"books":[]}):
            with self.assertRaises(ValueError):
                checked(raw)
        c=checked({})
        c["books"][0]["weight"]=95
        with self.assertRaises(ValueError):
            checked(c)

    def test_prefix_and_recovery(self):
        x = fixture(1200)
        c = checked({})
        a = simulate(c,x)
        b = simulate(c,x,stepped=True)
        self.assertEqual(a.rows,b.rows)
        self.assertEqual(a.events,b.events)
        self.assertEqual(a.engine.state,b.engine.state)
        self.assertGreater(a.metrics["trades"],2)
        self.assertTrue(all(t["ts"] >= x[BTC][168].t+HOUR for t in a.events))

    def test_evaluation(self):
        result = evaluation(single(),fixture(250))
        self.assertTrue(result["prefixPassed"])
        self.assertEqual(len(result["walkForward"]),3)
        for p,q in zip(result["walkForward"],result["walkForward"][1:]):
            self.assertEqual(p["end"],q["testStart"])

    def test_monthly_series_and_contribution_reconcile(self):
        c=checked({})
        r=simulate(c,fixture(2400))
        m=r.metrics
        self.assertAlmostEqual(math.prod(1+x["total"] for x in m["monthly"])-1,m["total"])
        self.assertAlmostEqual(sum(x["contribution"] for x in m["attribution"]),m["total"])
        self.assertAlmostEqual(sum(x["fees"] for x in m["attribution"]),m["fees"])
        self.assertEqual(sum(x["active"] for x in m["monthly"]),m["activeBars"])
        for x in m["attribution"]:
            self.assertAlmostEqual(x["realized"]+x["unrealized"],x["final"]-x["initial"])
        r=evaluation(c,fixture(400))
        self.assertEqual(len(r["standalone"]),3)
        self.assertEqual({x["weight"] for x in r["standalone"]},{80})

    def test_no_lookahead_on_future_price(self):
        a=fixture(150)
        b=copy.deepcopy(a)
        for j in range(100,150):
            b[BTC][j] = Bar(j*HOUR,150,180,100,170,1000.)
        cfg = single()
        x,y = simulate(cfg,a),simulate(cfg,b)
        self.assertEqual(x.rows[:88],y.rows[:88])
        self.assertEqual([e for e in x.events if e["ts"]<100*HOUR],
                         [e for e in y.events if e["ts"]<100*HOUR])

    def test_singular_day_rollover(self):
        self.assertNotEqual(day(15*HOUR),day(16*HOUR))
        e = Portfolio(single())
        data = fixture(30)
        for i in range(12,16):
            last,_ = e.step(data,i)
        e.step(data,16)
        self.assertAlmostEqual(e.state["dayStart"],last["equity"])
        with self.assertRaises(ValueError):
            e.step(data,16)
        with self.assertRaises(ValueError):
            e.step(data,19)


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.port = Portfolio(single())
        self.b = self.port.state["books"]["trend"]
        self.p = {BTC:100.}
        self.v = {BTC:1e7}
        self.port.state["prices"] = self.p

    def test_reservations_and_partial_ioc(self):
        e=self.port
        e.submit("trend",BTC,"buy",1000,100,"test")
        e.submit("trend",BTC,"buy",1000,100,"duplicate")
        self.assertEqual(len(e.state["pending"]),1)
        self.assertGreater(reserved(e.state,"trend"),999)
        e.match(self.p,{BTC:20.})
        self.assertEqual([x["kind"] for x in e.events],["order","fill","cancel"])
        self.assertEqual(self.b["positions"][BTC]["qty"],.1)
        self.assertEqual(reserved(e.state,"trend"),0)
        proof(e.state)

    def test_delay_gap_and_risk_limit(self):
        e=Portfolio(dict(single(),delay=2, perAsset=5))
        e.submit("trend",BTC,"buy",1000,100,"decision")
        e.match(self.p,self.v)
        self.assertEqual(len(e.state["pending"]),1)
        e.clock=HOUR
        e.match({BTC:122.},self.v)
        eq,cash,ex=totals(e.state,{BTC:122.})
        self.assertLessEqual(ex[BTC],eq*.05)
        self.assertLess(cash,10000)
        proof(e.state)

    def test_exchange_lot_min_and_max(self):
        e=self.port
        e.rules={BTC:dict(price=2,size=4,min=1,minQty=.1,maxQty=.5)}
        e.submit("trend",BTC,"buy",5,100,"小额")
        self.assertFalse(e.state["pending"])
        e.submit("trend",BTC,"buy",500,100,"超限")
        self.assertEqual(e.state["pending"][0]["qty"],.5)
        self.assertLess(reserved(e.state,"trend"),51)
        e.match(self.p,{BTC:10})
        self.assertEqual(e.events[-1]["kind"],"reject")
        reconcile(e.state,e.events)

    def test_cash_units_and_trade_basis_all_reconciled(self):
        e=self.port
        e.submit("trend",BTC,"buy",200,100,"买入")
        e.match(self.p,self.v)
        e.submit("trend",BTC,"sell",100,100,"卖出")
        e.match(self.p,self.v)
        self.assertEqual(reconcile(e.state,e.events)["fills"],2)
        e.events[-1]["pnl"]+=.10
        with self.assertRaises(IntegrityError):
            reconcile(e.state,e.events)

    def test_halt_dust_is_not_flat_and_retry(self):
        e=self.port
        e.submit("trend",BTC,"buy",8,100,"buy")
        e.match(self.p,self.v)
        e.control("halt")
        self.assertEqual(e.state["status"],"exiting")
        e.match({BTC:10},self.v)
        e._exit_orders({BTC:10})
        self.assertEqual(e.state["status"],"exiting")
        self.assertTrue(self.b["positions"])
        e._exit_orders(self.p)
        e.match(self.p,self.v)
        e._exit_orders(self.p)
        self.assertEqual(e.state["status"],"stopped")
        self.assertFalse(self.b["positions"])
        with self.assertRaises(ValueError):
            e.control("resume")

    def test_strategy_exception_isolated(self):
        e=Portfolio({})
        from app.studio.engine import targets
        def fail(spec,*a):
            if spec["id"]=="trend":
                raise ValueError("test")
            return targets(spec,*a)
        with patch("app.studio.engine.targets", fail):
            _,events=e.step(fixture(),168)
        self.assertTrue(any(x["kind"]=="risk" and x["book"]=="trend" for x in events))
        self.assertEqual(e.state["books"]["balance"]["status"],"running")

    def test_no_later_buy_after_loss(self):
        e=self.port
        e.submit("trend",BTC,"buy",1200,100,"start")
        e.match(self.p,self.v)
        e.submit("trend",BTC,"buy",500,100,"pending")
        e._guard({BTC:40.})
        self.assertEqual(e.state["status"],"exiting")
        self.assertFalse(e.state["pending"])
        e.submit("trend",BTC,"buy",500,100,"blocked")
        self.assertFalse(e.state["pending"])

    def test_netting_multiple_books(self):
        e=Portfolio({"perAsset":5})
        for k in e.state["books"]:
            e.submit(k,BTC,"buy",1500,100,"shared")
        e.match(self.p,self.v)
        eq,_,ex=totals(e.state,self.p)
        self.assertLessEqual(ex[BTC],eq*.05)
        self.assertEqual(sum(b["fills"] for b in e.state["books"].values()),1)

    def test_all_disabled_is_not_running(self):
        e=self.port
        e.control("halt","trend")
        self.assertEqual(e.state["status"],"stopped")

    def test_tamper_fails(self):
        self.b["cash"]+=1
        with self.assertRaises(ValueError):
            proof(self.port.state)
