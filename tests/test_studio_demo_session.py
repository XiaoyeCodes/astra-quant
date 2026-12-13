"""Drive only fixture venues and an accelerated, local clock. Never opens an exchange session."""
import sys
import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import test_studio_demo as fixtures
from test_studio_demo_follow import SpotVenue

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"tools"))
import studio_demo_session as session


class TrialTests(unittest.TestCase):
    def setUp(self):
        fixtures.DemoTests.setUp(self)
        for module in (session,session.follow):
            clock=patch.object(module,"now_ms",return_value=session.demo.now_ms())
            clock.start()
            self.addCleanup(clock.stop)
        self.fake=SpotVenue()
        self.folder=Path(self.s.root)/"studio"/"demo-sessions"
        for name,value in (("RUN",self.runid),("DATA",Path(self.s.root)),("FOLDER", self.folder),
                           ("status_ok",lambda:None),("connect_local",lambda:self.s),
                           ("prices",lambda rows:{"BTCUSDT":"105","ETHUSDT":"105","SOLUSDT":"105"})):
            p=patch.object(session,name,value)
            p.start()
            self.addCleanup(p.stop)
        self.sent=[]
        p=patch("http.client.HTTPSConnection",side_effect=AssertionError("no network allowed"))
        p.start()
        self.addCleanup(p.stop)

    def test_deadline_and_reconciliation(self):
        stop=session.threading.Event()
        offset=[0]
        def wait(_):
            offset[0]+=1
        stamp=time.monotonic()
        with patch.object(stop,"wait",wait),patch("time.monotonic",side_effect=lambda:stamp+(8000 if offset[0]>4 else 0)):
            data=session.perform(self.fake,stop,lambda *x:self.sent.append(x))
        self.assertTrue(data["clear"])
        self.assertEqual(data["phase"],"complete")
        self.assertLessEqual(len(self.fake.posts),3)
        self.assertGreater(len(self.fake.posts),0)
        self.assertEqual(data["metrics"]["orders"],len(self.fake.posts))
        self.assertEqual(self.sent[-1][0],"ended")
        [f]=list(self.folder.glob("*.json"))
        result=f.read_text(encoding="utf-8")
        self.assertNotIn('"account"',result)
        self.assertNotIn('"clientOid"',result)
        self.assertNotIn('"confirm"',result)

    def test_manual_stop_before_first_request(self):
        stop=session.threading.Event()
        stop.set()
        self.assertIsNone(session.perform(self.fake,stop,lambda *x:self.sent.append(x)))
        self.assertFalse(self.fake.posts)
        self.assertFalse(list(self.folder.glob("*.json")))

    def test_failed_account_check_does_not_begin_trial(self):
        self.fake.foreign=True
        with self.assertRaises(session.demo.Conflict):
            session.perform(self.fake,session.threading.Event(),lambda *x:self.sent.append(x))
        self.assertFalse(self.fake.posts)
        self.assertFalse(list(self.folder.glob("*.json")))
