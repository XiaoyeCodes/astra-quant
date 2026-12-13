"""Independent tests of BTC guard execution and the local paper-only route."""
from __future__ import annotations

import math
from pathlib import Path
import statistics
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"bridge"))
from app.studio import btc_guard as btc, automation
from app.studio.api import Runtime
from app.studio.engine import Portfolio
from app.studio.market import HOUR, Bar, DEFAULT_RULES, atomic, boundary, now_ms
from app.studio.research import simulate
from app.studio.service import Service
from app.studio.strategies import checked, targets, warmup

S = btc.SYMBOL


def tape(length, first=0):
    prices = [30000 + 10 * n for n in range(length)]
    return [Bar(first + i*HOUR, p-10, p+1, p-11, p, 1000.) for i,p in enumerate(prices)]


class BtcGuard(unittest.TestCase):
    def test_scope_and_warmup(self):
        c = btc.config()
        self.assertEqual(warmup(c),721)
        for conf in (dict(c, hours=4), dict(c, symbols=[S,"ETHUSDT"]),
                     dict(c, books=c["books"]+[dict(id="trend", symbol=S, weight=5, window=120)])):
            with self.assertRaises(ValueError):
                checked(conf)
        with self.assertRaises(ValueError):
            btc.diagnostic(tape(720))
        with self.assertRaises(ValueError):
            btc.diagnostic(tape(722)[:30]+tape(722)[31:])

    def test_independent_indicators_and_strict_breakout(self):
        rows=tape(722)
        d=btc.diagnostic(rows)
        self.assertTrue(d["entry"])
        self.assertEqual(d["priorHigh"],rows[-2].h)
        self.assertEqual(d["priorLow"],rows[-73].l)
        for key,n in (("fastEMA",240),("slowEMA",480)):
            alpha=2/(n+1)
            independent = rows[-720].c*(1-alpha)**719 + math.fsum(
                alpha*(1-alpha)**j * rows[-1-j].c for j in range(719))
            self.assertAlmostEqual(d[key],independent,places=7)
        vol=statistics.stdev(math.log(b.c/a.c) for a,b in zip(rows[-169:-1],rows[-168:]))
        self.assertAlmostEqual(d["annualVolPct"],vol*math.sqrt(365*24)*100)
        rows[-2]=rows[-2]._replace(h=rows[-1].c)
        self.assertFalse(btc.diagnostic(rows)["entry"])

    def test_high_vol_and_reduction(self):
        rows=tape(721)
        for i in range(-168,0,2):
            x=rows[i].c*1.04
            rows[i]=rows[i]._replace(c=x,h=x)
        self.assertEqual(btc.diagnostic(rows)["tier"],0)
        self.assertEqual(btc.target(rows,168,{S:.75})[0],{})
        self.assertEqual(btc.target(tape(721),168,{S:.25})[0],{S:.25})

    def test_causal_fills_no_topups_after_partial_and_full_exit(self):
        c=btc.config()
        p=Portfolio(c)
        rows=tape(725)
        rows[720]=rows[720]._replace(v=0.6)
        data={S:rows}
        _,events=p.step(data,720)
        self.assertNotIn("fill",{e["kind"] for e in events})
        self.assertEqual([o["side"] for o in p.state["pending"]],["buy"])
        _,events=p.step(data,721)
        fill,=[e for e in events if e["kind"]=="fill"]
        self.assertEqual(fill["qty"],.003)
        self.assertEqual(fill["ts"],rows[721].t)
        self.assertEqual(p.state["pending"],[])
        # Price slips just below the 72-hour channel without triggering the 6% stop.
        level=rows[650].l-1
        rows[722]=rows[722]._replace(c=level,l=level)
        rows[723]=rows[723]._replace(o=level,l=level,h=level,c=level)
        p.step(data,722)
        self.assertEqual([o["side"] for o in p.state["pending"]],["sell"])
        p.step(data,723)
        self.assertFalse(p.state["books"][btc.ID]["positions"])
        a=simulate(c,data)
        b=simulate(c,data,stepped=True)
        self.assertEqual((a.rows,a.events),(b.rows,b.events))

    def test_next_real_close_only_one_decision_per_bar_and_faithful_replay(self):
        # Synthetic spot tape and a private temporary ledger. No clock changes outside this test.
        t0=boundary()
        rows=tape(724,t0-721*HOUR)
        with tempfile.TemporaryDirectory() as tmp, patch("time.time_ns") as clock:
            clock.return_value=(t0+60_000)*1_000_000
            svc=Service(Path(tmp))
            atomic(svc.market.path(S),rows[:721])
            atomic(svc.market.folder/"instruments.json",dict(rules=DEFAULT_RULES,ts=now_ms()))
            key=svc.create("paper",btc.config(),key="paperbtc")
            self.assertEqual(svc.tick(),[])
            for n in (1,2,3):
                clock.return_value=(t0+n*HOUR+60_000)*1_000_000
                atomic(svc.market.path(S),rows[:721+n])
                self.assertEqual(svc.tick(),[key])
                self.assertEqual(svc.tick(),[])
                doc=svc.detail(key)
                self.assertEqual(doc["state"]["bars"],n)
                self.assertEqual(doc["state"]["books"][btc.ID]["fills"]>0,n>=2)
                self.assertEqual(doc["verification"]["ok"],True)
            self.assertTrue(svc.compare(key)["stateHash"])

    def test_paper_id_and_window_cannot_fall_back_to_non_btc(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt=Runtime(Path(tmp))
            rt.service=svc=Service(Path(tmp))
            rt.auto=rt.ai=rt.openai=True
            end=boundary()
            atomic(svc.market.path(S),tape(721,end-721*HOUR))
            atomic(svc.market.folder/"instruments.json",dict(rules=DEFAULT_RULES,ts=now_ms()))
            key=svc.create("paper",btc.config(),key="btctest")
            panel=rt.status()["btcGuard"]
            self.assertEqual(panel["runId"],key)
            self.assertTrue(panel["active"] and panel["signal"]["entry"])
            self.assertEqual(automation.panel(rt)["paper"][0]["names"],[btc.SPEC["label"]])
            self.assertEqual(svc.detail(key)["state"]["pending"],[])
            self.assertTrue(rt.set_observation_window(6)["window"]["btcOnly"])
            svc.control(key,"pause",revision=svc.verify(key)["revision"])
            with patch.object(rt,"observation_due",return_value=True), patch.object(rt,"request_observation") as call:
                rt.observe_if_due()
                call.assert_not_called()
            self.assertIsNone(rt.observation_window)
            self.assertFalse(rt.status()["btcGuard"]["active"])
