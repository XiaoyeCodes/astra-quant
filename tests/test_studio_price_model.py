"""Tick-precision regressions and reopening pre-patch accounts without repricing history."""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext
from pathlib import Path
from random import Random
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"bridge"))
from app.studio.engine import ENGINE, LEGACY_ENGINE, Portfolio
from app.studio.execution import slipped_price
from app.studio.ledger import IntegrityError
from app.studio.market import Bar, DEFAULT_RULES, HOUR, SYMBOLS, Market, atomic, now_ms, digest
from app.studio.research import simulate, report, evaluation, comparable
from app.studio.service import Service, read_plan, study_plan
from app.studio.strategies import new_config

BTC=SYMBOLS[0]


class PriceModelTests(unittest.TestCase):
    def test_quotes_exactly_on_a_tick_do_not_move_again(self):
        for p,s,buy,expected in [(44618,50,False,44394.91),(48967.4,500,True,51415.77),
                                 (171.8,500,True,180.39),(228,50,False,226.86),
                                 (100,0,True,100),(100,0,False,100),
                                 (100.001,0,True,100.01),(100.001,0,False,100),
                                 (100,1e-40,True,100.01),(100,1e-40,False,99.99)]:
            with self.subTest(p=p,s=s,buy=buy):
                self.assertEqual(slipped_price(p,s,2,buy),expected)

    def test_decimal_oracle_on_precision_tails(self):
        gen=Random(39)
        with localcontext() as ctx:
            ctx.prec=60
            for places in range(11):
                tick=Decimal(1).scaleb(-places)
                for _ in range(100):
                    value=gen.randint(1,10**10)/10**gen.choice([4,7,10])
                    bps=gen.choice([.01,.1,5,10,12.5,50,500,gen.random()*500])
                    for side,rounding in [(True,ROUND_CEILING),(False,ROUND_FLOOR)]:
                        rate=Decimal(str(bps))/10000
                        exact=Decimal(str(value))*(1+rate if side else 1-rate)
                        want=float(exact.quantize(tick,rounding=rounding))
                        self.assertEqual(slipped_price(value,bps,places,side),want)

    def test_old_and_new_use_own_estimate_and_fill(self):
        for version,expected in [(LEGACY_ENGINE,51415.78),(ENGINE,51415.77)]:
            p=Portfolio(dict(slipBps=500),version=version)
            qty=.011
            p.submit("trend",BTC,"buy",qty*expected+.001,48967.4,"price test")
            o=p.state["pending"][0]
            self.assertEqual(qty,o["qty"])
            self.assertAlmostEqual(o["reserve"],qty*expected*1.001+1e-8,8)
            p.match({s:48967.4 for s in SYMBOLS},{s:100. for s in SYMBOLS})
            self.assertEqual([e["price"] for e in p.events if e["kind"]=="fill"],[expected])

    def test_unknown_or_changed_version_is_rejected(self):
        with self.assertRaises(ValueError):
            Portfolio({},version="newer")
        legacy=Portfolio({},version=LEGACY_ENGINE)
        with self.assertRaisesRegex(ValueError,"版本"):
            Portfolio({},state=legacy.state)

    def test_earlier_plan_is_checked_before_reusing_parameters(self):
        src=dict(config=new_config(dict(slipBps=50)),name="参数",start=None,end=None,stress=True)
        v1=study_plan(src,version=LEGACY_ENGINE)
        self.assertEqual(read_plan(v1),src)
        self.assertEqual(study_plan(read_plan(v1))["engine"],ENGINE)
        with self.assertRaises(ValueError):
            read_plan(dict(v1,engine=ENGINE))
        with self.assertRaises(ValueError):
            read_plan(dict(v1,engine="unknown"))


class VersionedRecoveryTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name)
        m=Market(self.root)
        self.config=new_config(dict(symbols=[BTC],books=[dict(id="trend",symbol=BTC,weight=100,
                                                       window=12)],slipBps=500))
        bars=[]
        for i in range(420):
            pos=i%24
            price=48967.4 if 12<=pos<18 else 47000.
            bars.append(Bar((400000+i)*HOUR,price,price,price,price,1000.))
        for s in SYMBOLS:
            atomic(m.path(s),bars)
        atomic(m.folder/"instruments.json",dict(ts=now_ms(),rules=DEFAULT_RULES))
        self.s=Service(self.root)
        self.series=m.data([BTC])

    def earlier(self):
        commit=self.s._commit
        def first(d,rows,events,action):
            self.assertEqual((action,rows,events),("create",[],[]))
            d["version"]=d["state"]["version"]=LEGACY_ENGINE
            commit(d,rows,events,action)
        with patch.object(self.s,"_commit",side_effect=first):
            return self.s.create("replay",self.config,key="earlier")

    def test_old_account_retains_order_price_across_restart_and_controls(self):
        old=self.earlier()
        self.assertEqual(self.s.advance(old,1),1)
        self.assertTrue(self.s.db.read(old)["state"]["pending"])
        service=Service(self.root)
        self.assertEqual(service.advance(old,2),2)
        service.control(old,"pause")
        service.control(old,"resume")
        service.advance(old,64)
        service.control(old,"archive")
        results=service.compare(old)
        self.assertTrue(results["passed"])
        self.assertEqual(results["version"],LEGACY_ENGINE)
        new=service.create("replay",self.config,key="current")
        service.advance(new,3)
        self.assertEqual(service.compare(new)["version"],ENGINE)
        for key,want in [(old,51415.78),(new,51415.77)]:
            _,_,events=service.db.snapshot(key)
            self.assertEqual(next(e["price"] for e in events if e["kind"]=="fill"),want)

    def test_ledger_does_not_accept_mismatched_versions(self):
        key=self.earlier()
        old=self.s.db.read(key)
        old["state"]["version"]=ENGINE
        with self.assertRaises(IntegrityError):
            self.s.db.commit(old,[],[],"pause")
        self.assertEqual(self.s.db.read(key)["state"]["version"],LEGACY_ENGINE)

    def test_old_study_windows_and_stress_use_original_price_model(self):
        cfg,x=self.config,self.series
        old=simulate(cfg,x,DEFAULT_RULES,12,420,version=LEGACY_ENGINE)
        prefix=simulate(cfg,x,DEFAULT_RULES,12,420,stepped=True,version=LEGACY_ENGINE)
        self.assertEqual(old.events,prefix.events)
        doc=report(old,x,12,420)
        key="oldstudy"
        doc.update(id=key,title=key,created=now_ms(),instrumentTime=now_ms(),events=old.events,
                   evaluation=evaluation(cfg,x,DEFAULT_RULES,12,420,version=LEGACY_ENGINE))
        self.s.db.add_report(key,key,doc,old.rows)
        newer=self.s.study(cfg)
        self.assertTrue(self.s.reproduce(key)["passed"])
        self.assertTrue(self.s.reproduce(newer)["passed"])
        self.assertEqual(self.s.intrabar(key)["engine"],LEGACY_ENGINE)
        self.assertNotEqual(self.s.db.report(newer)["eventsHash"],doc["eventsHash"])
        with self.assertRaisesRegex(ValueError,"引擎"):
            comparable(self.s.db.report(key),self.s.db.report(newer))
        data=self.s.windows(key,7)
        self.assertEqual(data["engine"],LEGACY_ENGINE)
        a=420-2*7*24
        part=simulate(cfg,x,DEFAULT_RULES,a,a+7*24,version=LEGACY_ENGINE)
        self.assertEqual(data["rows"][0]["trials"][0]["eventsHash"],digest(part.events))


if __name__=="__main__":
    unittest.main()
