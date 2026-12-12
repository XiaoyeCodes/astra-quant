"""The HTTP surface never launches an exchange or reads secrets in these tests."""
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"bridge"))
from test_studio_engine import fixture, single, BTC
from app.studio import advisory
from app.studio.api import create_app
from app.studio.market import Market, HOUR, DEFAULT_RULES, atomic, boundary, now_ms
from app.studio.ledger import IntegrityError
from app.studio.backup import restore
from app.studio.service import Service
from starlette.testclient import TestClient


class StudioHTTP(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/"data"
        m=Market(self.root)
        for s,bars in fixture(420,boundary()//HOUR-420).items():
            atomic(m.path(s),bars)
        atomic(m.folder/"instruments.json",dict(rules=DEFAULT_RULES,ts=now_ms()))
        self.app=create_app(self.root)
        self.rt=self.app.state.runtime
        self.rt.auto=False
        self.rt.ai=False
        self.c=TestClient(self.app,base_url="http://127.0.0.1:8090").__enter__()
        self.addCleanup(self.c.__exit__,None,None,None)
        self.url="/api/v2/"

    def submit(self,path,body,expected=200):
        r=self.c.post(self.url+path,json=body)
        self.assertEqual(r.status_code,expected,r.text[:450])
        return r.json()

    def wait(self,key):
        for _ in range(200):
            j=self.c.get(self.url+"job",params={"id":key}).json()
            if j["state"]!="running":
                self.assertEqual(j["state"],"done",j)
                return j["value"]
            time.sleep(.04)
        self.fail("job timeout")

    def test_input_guards(self):
        for bad in ({"mode":"live"},{"live":True},{"id":"../etc","mode":"replay","config":{}}):
            self.submit("create",bad,400)
        self.submit("create",dict(id="z",mode="paper",config={}),400)
        self.submit("observe",dict(confirm="发送公开行情"),404)
        for origin in ("http://bad.site","http://127.0.0.1:8080","null"):
            r=self.c.post(self.url+"sync",json={},headers={"Origin":origin})
            self.assertEqual(r.status_code,403)
        self.assertEqual(self.c.get(self.url+"status",headers={"Host":"evil.example"}).status_code,403)
        self.assertEqual(self.c.post(self.url+"create",json=[]).status_code,400)
        self.assertEqual(self.c.post(self.url+"create",json={"value":"x"*35000}).status_code,400)
        self.assertEqual(self.c.get(self.url+"health").json()["live"],False)

    def test_account_flow(self):
        u=self.url
        status=self.c.get(u+"status").json()
        self.assertEqual(len(status["catalog"]),5)
        self.assertTrue(status["market"][BTC]["current"])
        self.assertEqual(len(self.c.get(u+"chart?symbol=BTCUSDT&hours=4&n=12").json()["rows"]),12)
        account=dict(id="demo",mode="replay",config=single())
        self.submit("create",account)
        self.submit("create",account,409)
        self.submit("control",dict(id="demo",revision=1,action="advance",count=200))
        self.submit("control",dict(id="demo",revision=1,action="pause"),409)
        self.submit("control",dict(id="demo",revision=2,action="halt"),400)
        self.assertTrue(self.c.get(u+"verify?id=demo").json()["ok"])
        self.assertTrue(self.c.get(u+"export?id=demo&format=csv").text.lstrip("\ufeff").startswith("seq,ts"))
        self.assertEqual(self.c.get(u+"account?id=demo").json()["state"]["bars"],200)

    def test_invalid_local_data_preserves_status_and_logs(self):
        market=self.rt.service.market
        market.path(BTC).write_text("null",encoding="utf-8")
        atomic(market.folder/"instruments.json",dict(rules={},ts=now_ms()))
        x=self.c.get(self.url+"status").json()
        self.assertFalse(x["market"][BTC]["current"])
        self.assertIsNone(x["radar"])
        self.assertIsNone(x["instruments"]["ts"])
        self.assertIn("校验失败",x["error"])
        self.submit("create",dict(mode="paper",id="p",config={},confirm="模拟"),400)

    def test_job_and_backup_restore(self):
        (self.root/".env").write_text("FAKE=not-exported",encoding="utf-8")
        k=self.wait(self.submit("study",dict(name="验算",config=single()))["job"])
        report=self.c.get(self.url+"export?type=report&id="+k).json()
        self.assertIn("eventsHash",report)
        file=self.wait(self.submit("backup",{})["job"])
        archive=self.root/"studio"/"backups"/file
        with ZipFile(archive) as z:
            self.assertNotIn(".env",z.namelist())
        dest=self.root.parent/"recover"
        restore(archive,dest)
        restored=Service(dest)
        archived=restored.db.report(k)
        self.assertEqual(dict(archived,curve=restored.db.full_curve(archived)),report)
        self.assertEqual(len(report["curve"]),report["metrics"]["bars"])
        csv=self.c.get(self.url+"export?type=report&format=equity&id="+k).text
        self.assertIn("nav_trend",csv)
        self.assertEqual(len(csv.splitlines()),report["metrics"]["bars"]+1)
        self.assertTrue(self.wait(self.submit("reproduce",dict(id=k))["job"])["passed"])
        with self.assertRaises(ValueError):
            restore(archive,dest)
        with ZipFile(archive,"a") as z:
            z.writestr("../bad","bad")
        with self.assertRaises(IntegrityError):
            restore(archive,self.root.parent/"bad")

    def test_observer_has_no_control_rights(self):
        self.rt.ai=True
        self.submit("observe",{},404)
        answer=dict(regime="up",confidence=.7,strategy="trend",tokens=100,model="fake",reasons=[])
        with patch.object(advisory.llm,"judge",AsyncMock(return_value=answer)):
            self.wait(self.submit("observe",{"confirm":"发送公开行情"})["job"])
        status=self.c.get(self.url+"status").json()
        self.assertEqual(status["advice"]["count"],1)
        self.assertEqual(status["advice"]["scored"],0)
        self.assertFalse(status["runs"])
        doc=status["advice"]["recent"][0]
        self.assertNotIn("input",doc)
        self.assertGreater(doc["entry"],doc["created"])
