"""Exercise real process boundaries, lease ownership and clean restarts on a random local TCP port."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/"bridge"),str(ROOT/"tools")]
from app.studio.instance import Lease, InUse
from app.studio.market import Market, boundary, HOUR, atomic, DEFAULT_RULES, now_ms
from app.studio.service import Service, study_plan
from test_studio_engine import fixture, single
import studio


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data=Path(tmp.name)
        self.env={**os.environ,"ASTRA_DATA":str(self.data),"ASTRA_ENABLE_AI":"0","PYTHONUTF8":"1"}
        self.start=[sys.executable,"-B",str(ROOT/"tools"/"studio.py")]

    def test_lease_is_exclusive_and_reusable(self):
        with Lease(self.data):
            with self.assertRaises(InUse):
                Lease(self.data).acquire()
        with Lease(self.data):
            pass

    def cmd(self,*args):
        p=subprocess.run([*self.start,*args],env=self.env,cwd=ROOT,timeout=30,capture_output=True,encoding="utf-8")
        self.assertEqual(p.returncode,0,p.stdout+p.stderr)
        return p.stdout

    def test_offline_cli_import_of_portable_research_config(self):
        m=Market(self.data)
        end=boundary()
        for s,rows in fixture(500,end//HOUR-500).items():
            atomic(m.path(s),rows)
        atomic(m.folder/"instruments.json",dict(ts=now_ms(),rules=DEFAULT_RULES))
        raw=dict(name="研究设置",start=end-220*HOUR,end=end-30*HOUR,stress=False,config=single())
        fname=self.data/"中文方案.json"
        atomic(fname,study_plan(raw))
        service=Service(self.data)
        def study(*args):
            doc=json.loads(self.cmd("study","--config",str(fname),*args))
            return service.db.report(doc["id"])
        d=study()
        self.assertEqual((d["start"],d["end"],d["title"]),(raw["start"],raw["end"],raw["name"]))
        self.assertTrue(service.reproduce(d["id"])["passed"])
        d=study("--days","5","--name","区间覆盖")
        self.assertEqual((d["start"],d["end"],d["title"]),(end-120*HOUR,end,"区间覆盖"))
        self.assertEqual(service.db.runs(),[])

    def test_process_lifecycle_is_local_and_does_not_duplicate(self):
        m=Market(self.data)
        for s,rows in fixture(400,boundary()//HOUR-400).items():
            atomic(m.path(s),rows)
        atomic(m.folder/"instruments.json",dict(ts=now_ms(),rules=DEFAULT_RULES))
        service=Service(self.data)
        key=service.create("replay",single())
        service.advance(key,75)
        prior=service.verify(key)
        seen=set()
        for _ in range(2):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1",0))
                port=sock.getsockname()[1]
            p=subprocess.Popen([*self.start,"serve","--port",str(port),"--manual"],cwd=ROOT,
                               env=self.env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                               encoding="utf-8",creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            try:
                for _ in range(150):
                    info=studio.running(self.data)
                    if info or p.poll() is not None:
                        break
                    time.sleep(.1)
                if not info:
                    self.fail("server did not start"+(p.stdout.read() if p.poll() is not None else ""))
                # Windows venv may launch a second process via its interpreter redirector.
                # Probe the instance token + loopback port, which the launcher also verifies.
                self.assertEqual(info["port"],port)
                self.assertGreater(info["pid"],0)
                self.assertIsNone(p.poll())
                self.assertNotIn(info["id"],seen)
                seen.add(info["id"])
                self.assertIn("正在运行",self.cmd("serve","--port",str(port)))
                self.assertIn(str(info["pid"]),self.cmd("status"))
                self.assertIn("已停止",self.cmd("stop"))
                self.assertEqual(p.wait(timeout=15),0)
                self.assertFalse(studio.owner(self.data).exists())
                self.assertEqual(service.verify(key),prior)
            finally:
                if p.poll() is None and (live:=studio.running(self.data)) and live["port"]==port:
                    studio.stop(self.data,live)
                if p.poll() is None:
                    p.terminate()
                    p.wait(timeout=10)
                p.stdout.close()
        self.assertIn("没有终止",self.cmd("stop"))
        self.assertTrue(json.loads(self.cmd("verify"))["ok"])
        archive=self.data/"save.zip"
        self.cmd("backup","--out",str(archive))
        self.cmd("restore",str(archive),"--to",str(self.data/"recovered"))
        recovered=Service(self.data/"recovered")
        self.assertEqual(recovered.verify(key),prior)
        proof=json.loads(self.cmd("--data",str(self.data/"recovered"),"verify","--deep"))
        self.assertEqual(proof["replay"][0]["bars"],75)
        self.assertEqual(proof["market"]["BTCUSDT"]["hours"],400)
        self.assertFalse(proof["sealed"])
