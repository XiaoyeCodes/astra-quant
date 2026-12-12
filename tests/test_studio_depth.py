"""Public order book quality measurements remain isolated from the trading ledger."""
from pathlib import Path
from copy import deepcopy
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"bridge"))
from test_studio_engine import BTC,fixture
from app.studio import depth,backup
from app.studio.api import Runtime
from app.studio.market import HOUR,SYMBOLS,Market,PublicFeed,DEFAULT_RULES,atomic,boundary,now_ms
from app.studio.ledger import IntegrityError
from app.studio.service import Service
from app.studio.market import digest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"tools"))
from studio_verify_forward import check


class Public:
    def __init__(self):
        self.calls=[]
        self.asks=[[100,1],[101,3]]
        self.bids=[[99,2],[98,2]]
        self.lag=25
        self.fail=False

    def get(self,path,**params):
        self.calls.append((path,params))
        if self.fail:
            raise OSError("no feed")
        return {"ts":str(now_ms()-self.lag),"a":self.asks,"b":self.bids}


class DepthAuditTests(unittest.TestCase):
    def setUp(self):
        self.feed=Public()

    def test_public_only_checks_and_staleness(self):
        self.assertEqual(depth.observe(self.feed,BTC)["status"],"ok")
        self.assertEqual(self.feed.calls,[("orderbook",{"symbol":BTC,"limit":20})])
        self.feed.lag=10001
        self.assertEqual(depth.observe(self.feed,BTC)["status"],"stale")
        self.feed.lag=0
        for bad in ([[98,2]],[[101,1],[99,1]],[[101,0]],[[float("nan"),1]],[[True,1]]):
            self.feed.asks=bad
            self.assertEqual(depth.observe(self.feed,BTC)["status"],"unavailable")
        with self.assertRaises(ValueError):
            PublicFeed().get("orderbook",symbol=BTC,limit=20,id="never-transmitted")

    def test_walks_each_level_only_once_and_matches_same_filled_size(self):
        q=depth.observe(self.feed,BTC)
        orders=[dict(oid=str(i),book=k,symbol=BTC,qty=qty,side=side,due=1,emergency=False)
                for i,(k,qty,side) in enumerate([("trend",3,"buy"),("balance",2,"buy"),("grid",3,"sell")])]
        record={"orders":orders,"snapshot":q,"due":1,"symbol":BTC}
        refs={o["oid"]:o for o in orders}
        fills={"0":{"qty":2,"price":100},"1":{"qty":2,"price":101},"2":{"qty":3,"price":99}}
        first,second,third=depth.estimate(record,refs,fills)
        self.assertEqual(first["ratio"],1)
        self.assertEqual(first["observed"],100.50)
        self.assertAlmostEqual(first["adverseBps"],50)
        self.assertEqual(second["ratio"],.5)
        self.assertIsNone(second["observed"])
        self.assertNotIn("adverseBps",second)
        self.assertAlmostEqual(third["observed"],(99*2+98)/3)
        self.assertGreater(third["adverseBps"],0)
        with self.assertRaises(IntegrityError):
            depth.estimate(record,{},fills)

    def paper(self,key=None):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        m=Market(root,self.feed)
        timer=patch("time.time_ns")
        clock=timer.start()
        self.addCleanup(timer.stop)
        stamp=1700002800000//HOUR*HOUR
        clock.return_value=(stamp+60_000)*1_000_000
        for sym,bars in fixture(403,stamp//HOUR-400).items():
            atomic(m.path(sym),bars)
        atomic(m.folder/"instruments.json",dict(ts=now_ms(),rules=DEFAULT_RULES))
        svc=Service(root,m)
        k=svc.create("paper",{},key=key)
        rt=Runtime(root)
        rt.service=svc
        clock.return_value=(stamp+HOUR+60_000)*1_000_000
        return svc,rt,k,clock

    def receipt(self):
        s,rt,k,clock=self.paper("forward")
        steps=[]
        for _ in range(2):
            rt._tick()
            d,rows,events=s.db.snapshot(k)
            proof=s.verify(k)
            steps.append(dict(boundary=d["state"]["last"],observed=d["changed"],deltaSeconds=60,
                              events=proof["events"],pending=proof["pending"],fills=proof["fills"],
                              equity=rows[-1]["equity"],chain=proof["checksum"]))
            rt.service=s=Service(s.root,market=s.market)
            clock.return_value+=HOUR*1_000_000
        data={k:v[-171:-1] for k,v in s.market.data(SYMBOLS).items()}
        doc=dict(mode="public-paper-test",steps=steps,passed=True,restarted=True,version=d["version"],
                 config=d["config"],rules=d["rules"],start=d["start"],created=d["created"],
                 inputHash=digest(data),events=events,rows=rows,timing=proof["timing"],
                 compare=s.compare(k),parity=dict(state=True,samples=True,events=True),
                 depth=depth.summary(s.db,k,events,d["revision"],True))
        return doc,data

    def test_offline_receipt_rebuilds_finances_and_public_book(self):
        doc,data=self.receipt()
        checked=check(doc,data)
        self.assertEqual(checked["fills"],doc["compare"]["fills"])
        self.assertEqual(checked["samplesHash"],doc["compare"]["samplesHash"])
        self.assertGreater(checked["depth"]["valid"],0)
        self.assertEqual(checked["depth"]["missingSnapshots"],0)

    def test_offline_receipt_rejects_modified_measurements(self):
        doc,data=self.receipt()
        for edit in (lambda d:d["events"][0].update(seq=3),
                     lambda d:d["rows"][1].update(equity=0),
                     lambda d:d["compare"].update(stateHash=""),
                     lambda d:d["steps"][0].update(chain=""),
                     lambda d:d["steps"][1].update(observed=0),
                     lambda d:d["depth"]["sources"][0]["snapshot"].update(ts=0),
                     lambda d:d["depth"]["rows"][0].update(observed=1000000)):
            changed=deepcopy(doc)
            edit(changed)
            with self.subTest(line=edit.__code__.co_firstlineno),self.assertRaises(ValueError):
                check(changed,data)
        with self.assertRaisesRegex(ValueError,"缺少公开行情"):
            check(doc,dict(data,BTCUSDT=data["BTCUSDT"][1:]))

    def test_observation_commits_separately_survives_replay_and_backup(self):
        svc,rt,k,clock=self.paper()
        self.feed.asks=[[100,50000.]]
        k2=svc.create("paper",{})
        rt._tick()
        first=svc.detail(k)
        before=svc.verify(k)
        self.assertEqual(len(self.feed.calls),3)
        self.assertEqual(first["depth"]["valid"],len(first["state"]["pending"]))
        self.assertGreater(first["depth"]["valid"],0)
        self.assertEqual(first["depth"]["comparable"],0)
        self.assertEqual(svc.detail(k2)["depth"]["count"],0)
        self.assertEqual(depth.capture(svc,[k]),0)
        self.assertEqual(svc.verify(k),before)
        clock.return_value+=HOUR*1_000_000
        rt._tick()
        d=svc.detail(k)
        self.assertGreater(d["depth"]["comparable"],0)
        self.assertTrue(svc.compare(k)["passed"])
        snap=svc.root/"test.zip"
        backup.backup(svc,snap)
        reopened=Service(backup.restore(snap,svc.root/"restored"))
        self.assertEqual(reopened.detail(k)["depth"],d["depth"])
        with svc.db.transaction(True) as db:
            db.execute("UPDATE depth_samples SET body='{}' WHERE run=?",(k,))
        self.assertIn("error",svc.detail(k)["depth"])
        self.assertTrue(svc.compare(k)["passed"])
        with self.assertRaises(IntegrityError):
            depth.verify(svc.db)

    def test_no_quote_or_late_quote_does_not_change_trades(self):
        svc,rt,k,clock=self.paper()
        self.feed.fail=True
        rt._tick()
        self.assertTrue(svc.detail(k)["depth"]["count"])
        self.assertEqual(svc.detail(k)["depth"]["valid"],0)
        self.assertTrue(svc.compare(k)["passed"])
        clock.return_value+=(HOUR+181_000)*1_000_000
        self.feed.calls.clear()
        rt._tick()
        self.assertFalse(self.feed.calls)
        self.assertTrue(svc.compare(k)["passed"])

    def test_bad_depth_adapter_cannot_undo_committed_bar(self):
        svc,rt,k,clock=self.paper()
        with patch("app.studio.depth.capture",side_effect=RuntimeError("failure")),self.assertLogs("astra.studio"):
            rt._tick()
        self.assertEqual(svc.compare(k)["bars"],1)
        self.assertEqual(svc.db.notes()[0]["kind"],"depth")
