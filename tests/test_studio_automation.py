"""Exercise the local scheduler, HTTP boundary and paid feature without network requests."""
import sys
from pathlib import Path
import json
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"bridge"))
from test_studio_engine import fixture
from starlette.testclient import TestClient
from app.studio import automation as desk, discovery, openai_advisor as gpt
from app.studio.api import create_app
from app.studio.market import DEFAULT_RULES, HOUR, Market, atomic, boundary, now_ms
from app.studio.ledger import IntegrityError


class DeskTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.app=create_app(self.root)
        self.rt=self.app.state.runtime
        self.rt.auto=False
        self.rt.ai=False
        self.client=TestClient(self.app,base_url="http://127.0.0.1:8090").__enter__()
        self.addCleanup(self.client.__exit__,None,None,None)
        self.rt.auto=True  # use deterministic manual clock ticks
        self.svc=self.rt.service
        self.db=self.svc.db

    def post(self,route,body,code=200):
        r=self.client.post("/api/v2/"+route,json=body)
        self.assertEqual(r.status_code,code,r.text[:250])
        return r.json()

    def market(self,n=4650):
        self.svc.market.publish(fixture(n,boundary()//HOUR-n),dict(rules=DEFAULT_RULES,ts=now_ms()))

    def daily(self,enabled=True):
        return self.post("daily",dict(enabled=enabled,confirm="本地研究"))

    def test_schedule_is_local_persistent_and_never_enables_ai(self):
        self.assertFalse(desk.setting(self.db))
        self.post("daily",dict(enabled=True),400)
        self.post("daily",dict(enabled=1,confirm="本地研究"),400)
        self.post("daily",dict(enabled=True,confirm="本地研究",live=False),400)
        self.post("discovery",dict(ai=True,confirm="本地研究"),400)
        self.post("discovery",dict(ai=True,confirm="单次训练摘要"),400)
        self.daily()
        from app.studio.ledger import Ledger
        self.assertTrue(desk.setting(Ledger(self.db.path)))
        self.assertIsNone(self.rt.proposals)
        day=desk.DAY*20000
        for offset,expected in [(desk.DUE-1,False),(desk.DUE,True),(desk.DAY-1,True)]:
            with patch.object(desk,"now_ms",return_value=day+offset):
                self.assertEqual(self.rt.daily.due(self.db),expected)
        self.assertEqual(desk.due_at(day+desk.DUE,day),day+desk.DAY+desk.DUE)
        self.daily(False)
        self.assertFalse(self.rt.daily.due(self.db))
        self.assertEqual(self.rt.daily.run(self.rt,scheduled=True),{"skipped":True})

    def test_local_research_repeats_are_idempotent_and_never_start_accounts(self):
        self.market()
        with patch.object(gpt,"_post",side_effect=AssertionError("paid request")),patch.object(
                self.rt,"_sync",side_effect=AssertionError("unexpected sync")):
            job=self.post("discovery",dict(ai=False,confirm="本地研究"))["job"]
            for _ in range(600):
                data=self.client.get("/api/v2/job?id="+job).json()
                if data["state"]!="running":
                    break
                time.sleep(.05)
            self.assertEqual(data["state"],"done",data)
            report=self.client.get("/api/v2/automation").json()["report"]
            self.assertEqual(report["count"],17)
            self.assertEqual(self.rt.daily.run(self.rt)["id"],report["id"])
            self.assertEqual(len(discovery.history(self.db)),1)
            self.assertEqual(self.db.runs(),[])
            saved=self.client.get("/api/v2/trial-file?id="+report["id"])
            self.assertEqual(saved.json(),report)
            self.assertIn("attachment",saved.headers["content-disposition"])
            self.assertEqual(self.client.get("/api/v2/trial-file?id=bogus").status_code,400)

    def test_ledger_issues_block_publication_and_retries_are_bounded(self):
        self.daily()
        self.market()
        self.svc.create("paper",{},key="check")
        with patch.object(self.svc,"verify",side_effect=IntegrityError("bad")),patch.object(
                discovery,"run",side_effect=AssertionError("published")):
            with self.assertRaises(IntegrityError):
                self.rt.daily.run(self.rt)
            self.assertEqual(self.rt.daily.failures,0)
            for _ in range(3):
                with self.assertRaises(IntegrityError):
                    self.rt.daily.run(self.rt,scheduled=True)
            self.assertFalse(self.rt.daily.due(self.db))
            self.assertEqual(self.rt.daily.retry,(now_ms()//desk.DAY+1)*desk.DAY+desk.DUE)
            self.assertIn("核对失败",self.rt.status()["error"])
        self.assertIsNone(discovery.latest(self.db))

    def test_paid_window_requires_separate_authority_and_reserves_before_dispatch(self):
        grant={"days":7,"confirm":"限期发送训练摘要"}
        self.post("proposal-window",grant,400)
        self.daily()
        self.post("proposal-window",grant,400)
        self.rt.openai=self.rt.ai=True
        self.post("proposal-window",dict(grant,days=99),400)
        self.post("proposal-window",dict(grant,confirm="本地研究"),400)
        self.post("proposal-window",grant)
        with patch.object(self.rt,"research_job") as submit:
            self.rt.scheduled_job()
            submit.assert_called_once_with(True,scheduled=True)
            self.rt.scheduled_job()
            submit.assert_called_with(False,scheduled=True)
            self.assertEqual(self.rt.proposals["remaining"],6)
            with patch("app.studio.api.now_ms",return_value=self.rt.proposals["until"]):
                self.rt.scheduled_job()
                submit.assert_called_with(False,scheduled=True)
        self.assertIsNone(self.rt.proposals)
        self.post("proposal-window",grant)
        self.daily(False)
        self.assertIsNone(self.rt.proposals)

    def test_guard_status_is_allowlisted_and_has_expiry(self):
        path=self.root/"studio"/"guard.json"
        self.assertIsNone(desk.guard_status(self.root))
        for delay,expected in [(0,True),(61000,False)]:
            atomic(path,dict(updated=now_ms()-delay,state="running",extra="private"))
            data=desk.guard_status(self.root)
            self.assertEqual(data["fresh"],expected)
            self.assertNotIn("extra",data)
        path.write_text("{",encoding="utf8")
        self.assertFalse(desk.guard_status(self.root)["fresh"])

    def test_gpt_schema_excludes_risk_and_the_held_out_period(self):
        rows=fixture(200)
        split=200*HOUR
        idea=dict(rule="trend",window=24,symbol="ETHUSDT")
        def response(obj):
            return dict(model=gpt.MODEL,status="completed",output=[dict(type="message",role="assistant",
                content=[dict(type="output_text",text=json.dumps(dict(ideas=[obj])))])])
        with patch.object(gpt,"_post",return_value=response(idea)) as model:
            name,label,c=desk.propose(rows,split)[0]
            self.assertEqual(name,"gpt1")
            self.assertEqual(c["books"][0]["weight"],80)
            sent=json.loads(model.call_args.args[0]["input"])
            self.assertEqual(set(sent),{"market","observations","strategies"})
            self.assertNotIn("tools",model.call_args.args[0])
            with self.assertRaises(ValueError):
                desk.propose(rows,split+HOUR)
            self.assertEqual(model.call_count,1)
            for bad in (dict(idea,live=True),dict(idea,window=23),dict(idea,rule="exec"),
                        dict(idea,symbol="OTHER"),dict(idea,weight=100),dict(idea,rule="rotation")):
                model.return_value=response(bad)
                with self.assertRaises(gpt.ModelError):
                    desk.propose(rows,split)
