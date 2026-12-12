"""The optional holding-stop cooldown cannot re-arm a hard kill or hide residual inventory."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"bridge"))

from app.studio.market import HOUR,Bar,atomic,Market
from app.studio.strategies import checked
from app.studio.engine import Portfolio
from app.studio.service import Service

BTC="BTCUSDT"


def config(**extra):
    return checked(dict(symbols=[BTC],books=[dict(id="grid",symbol=BTC,weight=80,window=12)],
                        perOrder=40,cooldown=2)|extra)


def source(volume=100000):
    bars=[]
    prev=100
    for i in range(60):
        px=100 if i<13 else 93
        bars.append(Bar(i*HOUR,prev,max(px,prev),min(px,prev),px,volume if i==13 else 100000))
        prev=px
    return {BTC:bars}


def closing(c=None,volume=100000):
    p=Portfolio(c or config())
    x=source(volume)
    for i in (12,13):
        p.step(x,i)
    return p,x


def book(p):
    return p.state["books"]["grid"]


class CooldownTests(unittest.TestCase):
    def test_absent_or_zero_preserves_original_behavior(self):
        c=config(cooldown=0)
        self.assertNotIn("cooldown",c)
        for v in (-1,False,1.25,721):
            with self.assertRaises(ValueError):
                config(cooldown=v)
        p,x=closing(c)
        p.step(x,14)
        for i in range(15,37):
            p.step(x,i)
        self.assertEqual(p.state["status"],"stopped")
        self.assertFalse(p.state["pending"])

    def test_wait_after_flat_and_keep_peak_and_streak(self):
        p,x=closing()
        self.assertTrue(book(p)["coolAfterExit"])
        self.assertEqual(book(p)["status"],"exiting")
        peak=book(p)["peak"]
        _,events=p.step(x,14)
        self.assertEqual(book(p)["status"],"cooldown")
        self.assertFalse(book(p)["positions"])
        self.assertFalse(p.state["pending"])
        self.assertEqual(book(p)["eligible"],17*HOUR)
        self.assertEqual(events[-1]["kind"],"cooldown")
        p=Portfolio(config(),state=json.loads(json.dumps(p.state)))
        p.step(x,15)
        self.assertIsNone(book(p)["target"])
        self.assertEqual(book(p)["status"],"cooldown")
        _,events=p.step(x,16)
        self.assertEqual([e["kind"] for e in events][:2],["eligible","signal"])
        self.assertEqual(book(p)["peak"],peak)
        self.assertEqual(book(p)["streak"],1)
        self.assertTrue(p.state["pending"])

    def test_no_countdown_on_partial_exit(self):
        p,x=closing(volume=200.)
        p.step(x,14)
        self.assertTrue(book(p)["positions"])
        self.assertTrue(book(p)["coolAfterExit"])
        self.assertNotIn("eligible",book(p))
        self.assertEqual(len(p.state["pending"]),1)
        p.step(x,15)
        self.assertEqual(book(p)["eligible"],18*HOUR)

    def test_streak_or_drawdown_beats_position_policy(self):
        for c in (config(lossStreak=1),config(bookDrawdown=1),config(drawdown=1),config(daily=1)):
            p,x=closing(c)
            for i in range(14,21):
                p.step(x,i)
            self.assertEqual(p.state["status"],"stopped")
            self.assertNotIn("eligible",book(p))
            self.assertNotIn("coolAfterExit",book(p))

    def test_manual_stop_during_partial_or_cooling_cannot_restart(self):
        for key in (None,"grid"):
            for volume in (200.,100000.):
                p,x=closing(volume=volume)
                p.step(x,14)
                p.control("halt",key)
                for i in range(15,24):
                    p.step(x,i)
                self.assertEqual(p.state["status"],"stopped")
                self.assertNotIn("eligible",book(p))
                self.assertFalse(book(p)["positions"])

    def test_account_pause_keeps_cooling_book_inactive(self):
        p,x=closing()
        p.step(x,14)
        p.control("pause")
        for i in range(15,20):
            p.step(x,i)
        self.assertFalse(p.state["pending"])
        self.assertEqual(book(p)["status"],"cooldown")
        p.control("resume")
        p.step(x,20)
        self.assertEqual(book(p)["status"],"running")
        self.assertEqual(book(p)["streak"],1)

    def test_sqlite_restart_during_wait_and_manual_override_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            m=Market(tmp)
            atomic(m.path(BTC),source()[BTC])
            svc=Service(tmp)
            k=svc.create("replay",config())
            svc.advance(k,3)
            self.assertEqual(svc.detail(k)["metrics"]["cooldowns"],1)
            restored=Service(tmp)
            restored.control(k,"halt","grid")
            restored.advance(k,10)
            self.assertEqual(restored.detail(k)["metrics"]["unlocked"],0)
            self.assertTrue(restored.compare(k)["passed"])
