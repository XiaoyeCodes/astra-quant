"""Isolated pilot tests. No outside API calls, actual GPT tokens or exchange accounts."""
import asyncio
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"bridge"))
from app.studio import pilot, pilot_model, backup
from app.studio.ledger import Conflict,IntegrityError
from app.studio.market import DEFAULT_RULES, atomic, now_ms
from app.studio.service import Service
from app.studio.api import create_app
from starlette.testclient import TestClient

def request(action="start",rev=0,plan="trial"):
    return dict(action=action,revision=rev,plan=plan,confirm="本地BTC模拟")

def quote(price=48000,age=5,qty=10):
    return dict(ts=now_ms()-age,bid=price-.05,ask=price+.05,bidQty=qty,askQty=qty,last=float(price))

def decision(action="buy",value=5):
    return dict(action=action,targetPct=value,style="trend",confidence=.72,reason="验证模拟买卖",
                invalidation="信号失效",model="test",tokens=12)

def setup(root):
    svc=Service(root)
    atomic(svc.market.folder/"instruments.json",dict(ts=now_ms(),rules=DEFAULT_RULES))
    return svc


class PilotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=self.enterContext(tempfile.TemporaryDirectory())
        self.clock=self.enterContext(patch("time.time_ns",return_value=time.time_ns()))
        self.svc=setup(Path(self.temp))
        self.p=pilot.Pilot(self.svc,True)
        self.price=48000
        self.feed=self.enterContext(patch.object(pilot_model,"snapshot",side_effect=lambda svc:quote(self.price,60)))
        self.book=self.enterContext(patch.object(pilot_model,"book",side_effect=lambda svc:quote(self.price)))
        self.decide=self.enterContext(patch.object(pilot_model,"decide",return_value=decision()))
        await self.p.control(request())

    async def once(self,action="buy",value=5):
        self.clock.return_value+=60_000_000_000
        self.decide.return_value=decision(action,value)
        a=self.p.read()
        await self.p.evaluate(self.p._reserve(a))
        return self.p.read()

    async def test_buy_trim_flat_and_verify(self):
        a=await self.once()
        self.assertGreater(a["qty"],0)
        self.assertLessEqual(a["exposurePct"],5)
        self.assertLess(a["equity"],10000)
        self.price=48100
        b=await self.once("sell",2)
        self.assertGreater(b["qty"],0)
        self.assertLess(b["qty"],a["qty"])
        c=await self.once("sell",0)
        self.assertEqual((c["qty"],c["fills"],c["status"]),(0,3,"ended"))
        self.assertEqual(c["pnl"],c["realized"])
        result=pilot.audit(self.svc.db,True)
        self.assertEqual([x["event"]["fillSide"] for x in result["records"] if x["event"]["kind"]=="fill"],
                         ["buy","sell","sell"])
        dest=Path(self.temp)/"test.zip"
        backup.backup(self.svc,dest)
        self.assertTrue(dest.is_file())

    async def test_pause_during_inference_and_restart(self):
        started,release=threading.Event(),threading.Event()
        def slow(*args):
            started.set()
            release.wait(3)
            return decision()
        self.decide.side_effect=slow
        task=asyncio.create_task(self.p.evaluate(self.p._reserve(self.p.read())))
        self.assertTrue(await asyncio.to_thread(started.wait,2))
        await self.p.control(request("pause",self.p.read()["revision"]))
        release.set()
        await task
        self.assertEqual((self.p.read()["fills"],self.p.read()["status"]),(0,"paused"))
        self.book.assert_not_called()
        await self.p.control(request("resume",self.p.read()["revision"],"session"))
        self.p.start()
        await self.p.stop()
        self.assertEqual(self.p.read()["status"],"paused")
        self.assertEqual(self.decide.call_count,1)

    async def test_decline_moved_or_stale_fill(self):
        self.book.side_effect=lambda svc:quote(49000)
        a=await self.once()
        self.assertEqual(a["fills"],0)
        self.assertEqual(self.p.panel()["events"][0]["kind"],"skipped")
        self.book.side_effect=lambda svc:quote(48000,12000)
        b=await self.once()
        self.assertEqual(b["fills"],0)
        self.assertEqual(self.p.panel()["events"][0]["kind"],"error")

    async def test_hold_new_limits_and_no_secret_in_error(self):
        with self.assertRaises(Conflict):
            await self.p.control(request())
        with self.assertRaises(ValueError):
            await self.p.control(dict(request(),symbol="ETHUSDT"))
        a=await self.once("hold",0)
        self.assertEqual(a["decisions"],1)
        self.assertEqual(a["fills"],0)
        self.decide.side_effect=RuntimeError("fake private body")
        b=await self.once()
        self.assertNotIn("private",str(self.p.panel()))
        self.assertFalse(b["busy"])
        self.assertEqual(b["attempts"],2)

    async def test_risk_close_on_fresh_book(self):
        await self.once()
        self.clock.return_value+=10_000_000_000
        self.price=43000
        await self.p.refresh()
        a=self.p.read()
        self.assertEqual(a["status"],"halted")
        self.assertEqual(a["qty"],0.)
        self.assertEqual(a["fills"],2)
        with self.assertRaises(Conflict):
            await self.p.control(request("resume",a["revision"]))
        self.assertTrue(pilot.audit(self.svc.db)["verified"])

    async def test_manual_close_does_not_reset_account(self):
        a=await self.once()
        await self.p.control(request("pause",a["revision"]))
        self.clock.return_value+=1_000_000_000
        await self.p.control(request("close",self.p.read()["revision"]))
        self.assertEqual(self.p.read()["qty"],0)
        self.assertLess(self.p.read()["cash"],10000.)
        self.assertTrue(pilot.audit(self.svc.db)["verified"])

    async def test_tamper_in_history_and_expired_response(self):
        slot=self.p._reserve(self.p.read())
        with patch.object(pilot,"now_ms",return_value=self.p.read()["until"]):
            self.assertIsNone(self.p._live(slot))
        self.assertEqual(self.p.read()["status"],"ended")
        with self.svc.db.transaction(True) as conn:
            conn.execute("DELETE FROM pilot_log WHERE seq=1")
        with self.assertRaises(IntegrityError):
            pilot.audit(self.svc.db)


class PilotEndpoints(unittest.TestCase):
    def test_http_local_model_and_export(self):
        path=Path(self.enterContext(tempfile.TemporaryDirectory()))
        setup(path)
        app=create_app(path)
        rt=app.state.runtime
        rt.ai=rt.auto=rt.openai=True
        self.enterContext(patch.object(pilot_model,"snapshot",side_effect=lambda svc:quote(age=200)))
        self.enterContext(patch.object(pilot_model,"book",side_effect=lambda svc:quote()))
        choose=self.enterContext(patch.object(pilot_model,"decide",return_value=decision()))
        with TestClient(app,base_url="http://127.0.0.1:8090") as http:
            url="/api/v2/pilot"
            self.assertIsNone(http.get(url).json()["account"])
            self.assertEqual(http.post(url,json=dict(request(),live=True)).status_code,400)
            self.assertEqual(http.post(url,json=request()).status_code,200)
            for _ in range(100):
                body=http.get(url).json()
                if body["account"]["fills"]: break
                time.sleep(.02)
            a=body["account"]
            self.assertEqual(a["fills"],1)
            self.assertEqual(http.post(url,json=request("pause",a["revision"])).status_code,200)
            self.assertEqual(http.get(url+"-export").json()["account"]["status"],"paused")
            self.assertEqual(http.get("/api/v2/status").json()["pilotSummary"]["status"],"paused")
            choose.assert_called_once()
