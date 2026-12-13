"""The HTTP surface never launches an exchange or reads secrets in these tests."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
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

    def test_gpt_window_needs_explicit_consent_and_has_no_instant_call(self):
        path="observe-window"
        yes={"hours":6,"confirm":"按小时发送公开行情"}
        self.submit(path,yes,404)
        self.rt.ai=self.rt.openai=True
        self.submit(path,yes,400)
        self.rt.auto=True
        for invalid in [{"hours":6},{"hours":1,"confirm":"发送公开行情"},
                        dict(yes,hours=True),dict(yes,hours=48),dict(yes,hours=-1)]:
            self.submit(path,invalid,400)
        self.assertIsNone(self.rt.observation_window)
        with patch.object(advisory,"observe_openai",new_callable=AsyncMock) as observe:
            window=self.submit(path,yes)["window"]
            self.assertEqual(window["through"]-window["next"],5*HOUR)
            status=self.c.get(self.url+"status").json()
            self.assertEqual(status["aiWindow"],window)
            self.assertFalse(status["live"])
            self.assertEqual(status["model"],"gpt-6.3-astra")
            self.assertIsNone(self.submit(path,{"hours":0})["window"])
            self.submit("observe",{},404)
            observe.assert_not_called()
            self.assertEqual(self.rt.service.listing(),[])

    def test_windows_are_read_only_and_job_export_is_exact(self):
        key=self.rt.service.study(single())
        job=self.submit("windows",{"id":key,"days":7})["job"]
        outcome=self.wait(job)
        self.assertEqual(outcome["count"],2)
        self.assertEqual(len(outcome["summaries"]),1)
        exported=self.c.get(self.url+"job",params={"id":job,"view":"file"}).json()["value"]
        self.assertEqual(json.loads(exported),outcome)
        self.assertNotIn("value",self.c.get(self.url+"status").json()["jobs"][-1])
        self.assertEqual(len(self.rt.service.db.reports()),1)
        self.assertFalse(self.rt.service.db.runs())

    def test_intrabar_verifies_original_marks_without_an_account(self):
        service=self.rt.service
        key=service.study(single())
        snapshot=service.db.report(key)
        job=self.submit("intrabar",{"id":key})["job"]
        result=self.wait(job)
        self.assertTrue(result["sealed"])
        self.assertEqual(result["historyHash"],snapshot["periodHash"])
        self.assertEqual(result["strategy"],result["hourly"])
        self.assertEqual(result["strategy"]["drawdown"],snapshot["metrics"]["maxDD"])
        self.assertGreaterEqual(result["stress"]["drawdown"],result["hourly"]["drawdown"])
        exported=self.c.get(self.url+"job",params={"id":job,"view":"file"}).json()["value"]
        self.assertEqual(json.loads(exported),result)
        self.assertEqual(service.db.report(key),snapshot)
        self.assertFalse(service.db.runs())

    def test_research_waits_for_paper_commit_without_holding_storage_locks(self):
        svc=self.rt.service
        entered,waiting,release=(threading.Event() for _ in range(3))
        def advancing():
            entered.set()
            if not release.wait(5):
                raise RuntimeError("研究没有释放锁")
            return []
        original=svc.checkpoint
        def checkpoint():
            waiting.set()
            original()
        with (ThreadPoolExecutor(max_workers=2) as pool, patch.object(svc,"tick",advancing),
              patch.object(svc,"checkpoint",checkpoint),patch("app.studio.depth.capture",return_value=False)):
            tick=pool.submit(self.rt._tick)
            try:
                self.assertTrue(entered.wait(3))
                study=pool.submit(svc.study,single())
                self.assertTrue(waiting.wait(3))
                self.assertFalse(study.done())
                self.assertTrue(svc.market.snapshot([BTC])[0][BTC])
                self.assertFalse(svc.db.reports())
            finally:
                release.set()
            tick.result(5)
            key=study.result(5)
        self.assertTrue(svc.reproduce(key)["passed"])

    def test_paper_error_releases_research_checkpoint(self):
        with patch.object(self.rt.service,"tick",side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.rt._tick()
        self.assertFalse(self.rt._paper_priority.locked())
        self.assertTrue(self.rt.service.study(single()))

    def test_matrix_returns_verified_data_but_cannot_start_or_change_books(self):
        service=self.rt.service
        m=service.market
        end=boundary()//(24*HOUR)*(24*HOUR)
        for s,rows in fixture(171*24,end//HOUR-171*24).items():
            atomic(m.path(s),rows)
        params=dict(days=2,windows=1,end=end)
        self.submit("matrix",dict(params,mode="paper"),400)
        job=self.submit("matrix",params)["job"]
        result=self.wait(job)
        self.assertEqual(len(result["trials"]),21)
        self.assertEqual(result["end"],end)
        self.assertFalse(service.db.runs())
        self.assertFalse(service.db.reports())
        exported=self.c.get(self.url+"job",params={"id":job,"view":"file"}).json()["value"]
        self.assertEqual(json.loads(exported),result)
        self.assertNotIn("value",self.c.get(self.url+"status").json()["jobs"][-1])

    def test_plan_roundtrip_is_inert_and_preserves_order(self):
        status=self.c.get(self.url+"status").json()
        c=status["defaults"]
        c["symbols"].reverse()
        c["books"].reverse()
        c["cooldown"]=24
        entry=dict(name="固定配置",start=None,end=None,stress=True,config=c)
        doc=self.submit("save-plan",entry)
        self.assertEqual(doc["format"],status["planFormat"])
        doc["plan"]["config"]["capital"]=10000
        self.assertEqual(self.submit("read-plan",doc),entry)
        self.assertEqual(self.rt.service.db.reports(),[])
        self.assertEqual(self.rt.service.db.runs(),[])
        self.assertFalse(self.rt.jobs)
        for wrong in [dict(doc,engine="new"),dict(doc,checksum=""),dict(doc,mode="paper")]:
            self.submit("read-plan",wrong,400)
        doc["plan"]["config"]["loss"]=19
        self.assertIn("校验",self.submit("read-plan",doc,400)["error"])

    def test_plan_rejects_partial_config_execution_fields_and_invalid_dates(self):
        c=self.c.get(self.url+"status").json()["defaults"]
        entry=dict(name="",start=None,end=None,stress=False,config=c)
        for change in [dict(config={}),dict(stress=1),dict(start=12),dict(end=True),
                       dict(start=3*HOUR,end=2*HOUR),dict(config=dict(c,apiKey="test")),
                       dict(mode="paper"),dict(id="account"),dict(name="line\nline")]:
            self.submit("save-plan",{**entry,**change},400)
        self.assertEqual(self.rt.service.db.runs(),[])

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

    def test_cockpit_assets_and_closed_history_cutoff(self):
        page=self.c.get("/")
        self.assertIn('id="cockpit"',page.text)
        self.assertNotIn('/js/demo.js',page.text)
        self.assertNotIn('/js/feed.js',page.text)
        for name in ("vendor/three.min.js","css/cockpit.css","js/cockpit.js","js/cockpit-model.js","js/studio-quotes.js",
                     "js/cockpit-canvas.js","js/halo.js","js/tower.js","js/lattice.js","js/graph.js","js/pulse.js"):
            self.assertIn(name,page.text)
            self.assertEqual(self.c.get("/"+name).status_code,200,name)
        for hours in (1,4,24):
            step=hours*HOUR
            end=(boundary()//step-3)*step
            query=self.url+f"chart?symbol=BTCUSDT&hours={hours}&n=10&end="
            rows=self.c.get(query+str(end)).json()["rows"]
            self.assertEqual([b[0] for b in rows],list(range(end-10*step,end,step)))
            for ts in (end+1,end-1000*step,boundary()+168*step):
                self.assertEqual(self.c.get(query+str(ts)).status_code,400)

    def test_quote_endpoint_is_display_only_and_rejects_unknown_markets(self):
        path=self.url+"quote?symbol="
        self.rt.quotes.enabled=False
        self.assertEqual(self.c.get(path+"BTCUSDT").json(),dict(status="disabled",symbol="BTCUSDT"))
        self.assertEqual(self.c.get(path+"OTHER").status_code,400)
        self.assertEqual(self.c.get(self.url+"quote").status_code,400)
        before=self.rt.service.market.path(BTC).read_bytes()
        with patch.object(self.rt.quotes,"snapshot",return_value=dict(status="ok",symbol=BTC,last=123.45)) as take:
            result=self.c.get(path+BTC)
            take.assert_called_once_with(BTC)
        self.assertEqual(result.headers["cache-control"],"no-store")
        self.assertEqual(result.json()["last"],123.45)
        self.assertEqual(self.rt.service.market.path(BTC).read_bytes(),before)
        self.assertEqual(self.rt.service.listing(),[])

    def test_cockpit_pulse_is_public_closed_cached_and_read_only(self):
        path=self.url+"pulse?symbol="
        svc=self.rt.service
        snapshot=svc.market.path(BTC).read_bytes()
        now=1_800_000_025_000
        end=now//60_000*60_000
        rows=[[end-i*60_000,99,101,98,100,0] for i in range(200)]
        calls=[]
        def read(name,**params):
            calls.append(name)
            if name=="candles":
                self.assertEqual(params,dict(symbol=BTC,interval="1m",limit=200))
                return rows
            self.assertEqual(name,"orderbook")
            self.assertEqual(params,dict(symbol=BTC,limit=20))
            return dict(ts=str(now),a=[["101","1"]],b=[["99","2"]])
        with patch.object(svc.market.feed,"get",side_effect=read), patch("app.studio.api.now_ms",return_value=now), \
                patch("app.studio.depth.now_ms",return_value=now):
            self.assertEqual(self.c.get(path+"UNKNOWN").status_code,400)
            self.assertFalse(calls)
            with ThreadPoolExecutor(max_workers=3) as group:
                results=list(group.map(lambda _:self.c.get(path+BTC).json(),range(3)))
            self.assertCountEqual(calls,["candles","orderbook"])
            self.assertTrue(all(x==results[0] for x in results))
            result=results[0]
            self.assertEqual(result["book"]["status"],"ok")
            self.assertEqual(result["book"]["bids"],[[99.,2.]])
            self.assertEqual(len(result["rows"]),199)
            self.assertEqual(result["rows"][-1][0],end-60_000)
        self.assertEqual(svc.market.path(BTC).read_bytes(),snapshot)
        self.assertEqual(svc.listing(),[])
        self.assertEqual(self.rt.jobs,{})

    def test_cockpit_bad_minutes_are_never_synthesized(self):
        now=1_800_000_025_000
        end=now//60_000*60_000
        rows=[[end-i*60_000,99,101,98,100,0] for i in range(1,201)]
        def read(name,**params):
            if name=="orderbook":
                return dict(ts=now-11_000,a=[[101,1]],b=[[99,2]])
            if data is None:
                raise TimeoutError
            return data
        with patch.object(self.rt.service.market.feed,"get",side_effect=read), \
                patch("app.studio.api.now_ms",return_value=now), patch("app.studio.depth.now_ms",return_value=now):
            for data in (rows[2:],rows[:50]+rows[51:],rows[:1]+rows[:-1],rows[:99],None):
                self.rt._pulse_cache.clear()
                result=self.c.get(self.url+"pulse?symbol="+BTC).json()
                self.assertEqual(result["rows"],[])
                self.assertEqual(result["book"]["status"],"stale")
                self.assertNotIn("bids",result["book"])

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
        self.assertEqual(self.wait(self.submit("compare",{"id":"demo"})["job"])["bars"],200)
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

    def test_corrupt_events_cannot_be_viewed_or_exported(self):
        self.submit("create",dict(id="abc",mode="replay",config={}))
        self.submit("control",dict(id="abc",action="advance",count=12,revision=1))
        with self.rt.service.db.transaction(True) as db:
            db.execute("UPDATE events SET body='{}' WHERE seq=1")
        for path in ("account","export","verify"):
            r=self.c.get(self.url+path+"?id=abc")
            self.assertEqual(r.status_code,409,r.text[:300])
            self.assertIn("校验",r.json()["error"])
        self.assertTrue(self.c.get(self.url+"status").json()["runs"][0]["issue"])

    def test_weekly_review_and_archive_require_consent(self):
        self.submit("create",dict(mode="paper",id="p",config={},confirm="模拟"))
        self.submit("control",dict(id="p",action="review",revision=1),400)
        self.submit("control",dict(id="p",action="seal",confirm="确认",revision=1),400)
        self.submit("control",dict(id="p",action="pause",book="",revision=1),400)
        r=self.c.get(self.url+"export?id=p").json()
        self.assertFalse(r["forward"]["complete"])
        self.assertEqual(r["verification"]["timing"]["timely"],0)
        self.assertEqual(r["run"]["revision"],1)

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

    def test_contrast_common_window_only_and_passive_benchmark(self):
        svc=self.rt.service
        left=boundary()-200*HOUR
        key=svc.study(single(),begin=left)
        alt=single()
        alt["books"][0]["window"]=36
        other=svc.study(alt,begin=left)
        x,y=svc.db.report(key),svc.db.report(other)
        self.assertEqual(x["comparisonGroup"],y["comparisonGroup"])
        self.assertNotEqual(x["historyHash"],y["historyHash"])
        self.assertAlmostEqual(x["passive"]["single"]["total"],x["metrics"]["benchmark"])
        self.assertAlmostEqual(x["passive"]["basket"]["initialWeight"],.8)
        self.assertEqual(x["passive"]["cash"]["total"],0)
        def compare(ref):
            return self.c.get(self.url+"contrast",params={"id":key,"with":ref})
        d=compare(other).json()
        self.assertEqual(d["changed"],["books"])
        self.assertEqual(d["bars"],200)
        self.assertAlmostEqual(d["delta"]["total"],x["metrics"]["total"]-y["metrics"]["total"])
        for bad in (key,svc.study(dict(alt,feeBps=15),begin=left),svc.study(alt,begin=left+HOUR)):
            self.assertEqual(compare(bad).status_code,400)
        # Same dates, changed underlying volume. The saved reports remain readable individually.
        rows=list(svc.market.read(BTC))
        rows[-3]=rows[-3]._replace(v=555)
        atomic(svc.market.path(BTC),rows)
        self.assertEqual(compare(svc.study(alt,begin=left)).status_code,400)

    def test_ai_defers_scoring_and_separates_overlapping_windows(self):
        svc=self.rt.service
        start=boundary()
        future=fixture(450,start//HOUR-420)[BTC]
        atomic(svc.market.path(BTC),future)
        answer=dict(regime="up",confidence=.6,strategy="trend",tokens=10,model="unit",reasons=[])
        with patch("time.time_ns") as clock, patch.object(advisory.llm,"judge",AsyncMock(return_value=answer)) as model:
            def at(i):
                clock.return_value=(start+i*HOUR+120_000)*1_000_000
            at(0)
            key=asyncio.run(advisory.observe(svc))
            with self.assertRaisesRegex(ValueError,"已记录"):
                asyncio.run(advisory.observe(svc))
            self.assertEqual(model.await_count,1)
            at(1)
            asyncio.run(advisory.observe(svc))
            at(24)
            advisory.score(svc)
            self.assertEqual(advisory.summary(svc.db)["scored"],0)
            at(25)
            advisory.score(svc)
            d=advisory.summary(svc.db)
            self.assertEqual(d["scored"],1)
            first=next(x for x in d["recent"] if x["id"]==key)
            result=first["result"]
            self.assertEqual(first["entry"],start+HOUR)
            self.assertEqual(result["start"],future[421].o)
            self.assertEqual(result["close"],future[444].c)
            net=future[444].c*.9995*.999/(future[421].o*1.0005*1.001)-1
            self.assertAlmostEqual(result["aiNet"],net)
            at(26)
            advisory.score(svc)
            d=advisory.summary(svc.db)
            self.assertEqual((d["scored"],d["nonOverlapping"]),(2,1))
            self.assertEqual(d["separateDelta"],result["aiNet"]-result["ruleNet"])
            at(30)
            advisory.score(svc)
            self.assertEqual(advisory.summary(svc.db),d)
            self.assertFalse(svc.db.runs())
            with svc.db.transaction(True) as db:
                db.execute("UPDATE forecasts SET result='{}' WHERE id=?",(key,))
            self.assertEqual(advisory.summary(svc.db)["invalid"],1)
            with self.assertRaises(IntegrityError):
                advisory.verify(svc.db)

    def test_observer_refuses_to_score_changed_inputs(self):
        svc=self.rt.service
        t=boundary()
        answer=dict(regime="down",confidence=.55,strategy="idle",tokens="?",model="fake",reasons=[])
        with patch("time.time_ns") as clock, patch.object(advisory.llm,"judge",AsyncMock(return_value=answer)):
            clock.return_value=(t+300_000)*1_000_000
            asyncio.run(advisory.observe(svc))
            later=fixture(450,t//HOUR-420)[BTC]
            later[325]=later[325]._replace(v=98)
            atomic(svc.market.path(BTC),later)
            clock.return_value=(t+28*HOUR)*1_000_000
            advisory.score(svc)
            d=advisory.summary(svc.db)
            self.assertEqual((d["tokens"],d["overdue"],d["scored"]),(0,1,0))
            with svc.db.transaction(True) as db:
                db.execute("UPDATE forecasts SET body='invalid'")
            status=self.c.get(self.url+"status").json()
            self.assertEqual(status["advice"]["invalid"],1)
            self.assertTrue(status["market"][BTC]["current"])

    def test_model_transport_rejects_untrusted_plaintext_before_open(self):
        llm=advisory.llm
        with patch.object(llm.settings,"llm_base_url","http://model.example.com"), \
             patch.object(llm.urllib.request,"build_opener") as network, self.assertRaises(llm.LLMError):
            llm._post({})
        network.assert_not_called()
        self.assertIsNone(llm._NoRedirect().redirect_request(None,None,302,"",{},"http://other.example.com"))
