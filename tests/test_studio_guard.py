"""Supervisor tests use disposable directories, loopback, and no model credentials."""
import argparse
from collections import deque
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import studio
import studio_guard as guard


class GuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="astra-guard-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "studio"
        self.args = argparse.Namespace(data=self.root, port=8090, keep_awake=False,
                                       open=False, notify=False)

    def test_faults_depend_on_paper_not_replay_and_do_not_echo_untrusted_details(self):
        now = 15 * guard.HOUR + 180_000
        run = dict(mode="replay", status="running", missing=4, issue="private details")
        check = dict(lastPoll=now, auto=True, runs=[run], market={})
        self.assertIsNone(guard.diagnosis(check, now))
        run["mode"] = "paper"
        self.assertIn("补算", guard.diagnosis(check, now))
        run["missing"] = 0
        self.assertNotIn("private", guard.diagnosis(check, now))
        run["issue"] = None
        self.assertIn("延迟", guard.diagnosis(check, now))
        check["market"] = {s: dict(current=True) for s in guard.SYMBOLS}
        self.assertIsNone(guard.diagnosis(check, now))
        self.assertIn("心跳", guard.diagnosis(check, now + guard.HEARTBEAT_MS + 1))
        check["quarantine"] = ["private details"]
        self.assertIn("隔离", guard.diagnosis(check, now))
        check["auto"] = False
        self.assertIn("关闭", guard.diagnosis(check, now))

    def test_debounce_preserve_last_error_and_rotate(self):
        watcher = guard.Guard(self.args)
        watcher.publish("starting")
        with patch.object(guard, "check_status", side_effect=OSError("private payload")):
            watcher.sample({"port": 8090})
            watcher.sample({"port": 8090})
        path = self.folder / "guard-events.jsonl"
        self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), 2)
        self.assertNotIn("private", path.read_text(encoding="utf-8"))
        with patch.object(guard, "MAX_LOG_BYTES", 1):
            watcher.publish("running")
        self.assertTrue(path.with_suffix(".jsonl.1").is_file())
        snapshot = self.snapshot()
        self.assertTrue(snapshot["lastErrorAt"])
        self.assertIn("暂时不可读", snapshot["lastError"])
        self.assertIsNone(snapshot["incident"])

    def test_portfolio_stopping_alerts_once_even_when_service_is_healthy(self):
        watcher = guard.Guard(self.args)
        book = dict(id="private-id", mode="paper", status="running", missing=0)
        current = {s: dict(current=True) for s in guard.SYMBOLS}
        status = dict(lastPoll=guard.now_ms(), auto=True, runs=[book], market=current)
        with patch.object(guard, "check_status", return_value=status):
            watcher.sample({"port": 8090})
            self.assertEqual(self.snapshot()["state"], "running")
            book["status"] = "exiting"
            watcher.sample({"port": 8090})
            self.assertIn("保护事件", self.snapshot()["incident"])
            book["status"] = "stopped"
            watcher.sample({"port": 8090})
            self.assertIsNone(self.snapshot()["incident"])
            self.assertIn("保护事件", self.snapshot()["lastError"])
        path = self.folder / "guard-events.jsonl"
        self.assertNotIn("private-id", path.read_text(encoding="utf-8"))

    def test_bounded_restart_with_rolling_window(self):
        times = deque()
        self.assertEqual([guard.backoff(times, i) for i in range(4)], [2, 10, 30, None])
        self.assertEqual(guard.backoff(times, 610), 2)
        with patch.object(guard.Guard, "supervise", return_value=1) as fail, \
                patch.object(guard, "BACKOFF", (0, 0, 0)):
            self.assertEqual(guard.Guard(self.args).run(), 1)
            self.assertEqual(fail.call_count, 4)
            self.assertEqual(self.snapshot()["state"], "failed")
            self.assertEqual(self.snapshot()["restarts"], 3)

    def test_no_adoption_or_blind_restart(self):
        with studio.Lease(self.root):
            with self.assertRaises(studio.InUse):
                guard.Guard(self.args).run()
        self.assertFalse((self.folder / "guard.json").exists())
        with patch.object(guard.Guard, "supervise", return_value=0) as clean:
            self.assertEqual(guard.Guard(self.args).run(), 0)
            self.assertEqual(clean.call_count, 1)
        self.assertEqual(self.snapshot()["state"], "stopped")

    def snapshot(self):
        return json.loads((self.folder / "guard.json").read_text(encoding="utf-8"))

    def test_isolated_process_start_restart_duplicate_refusal_and_graceful_stop(self):
        # Replace only the first child with a process that immediately exits abnormally.
        # No running process is killed. The next attempt runs the real Studio.
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = str(probe.getsockname()[1])
        boot = """
import os,sys,subprocess
sys.path.insert(0,sys.argv.pop(1))
import studio_guard
real = subprocess.Popen
def crash_first(args,**kwargs):
    subprocess.Popen = real
    return real([sys.executable,'-I','-B','-c','import os; os._exit(73)'],**kwargs)
subprocess.Popen = crash_first
sys.exit(studio_guard.main())
"""
        env = {**os.environ, "ASTRA_ENABLE_AI": "0", "ASTRA_AUTO_SYNC": "1",
               "ASTRA_LIVE_QUOTES": "0", "PYTHONUTF8": "1", "WEB_DIR": str(ROOT / "web")}
        common = dict(cwd=ROOT, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        script = [sys.executable, "-I", "-B", str(ROOT / "tools" / "studio_guard.py")]
        flags = ["--headless", "--data", str(self.root), "--port", port]
        process = subprocess.Popen([sys.executable, "-I", "-B", "-c", boot, str(ROOT / "tools"), *flags],
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **common)
        try:
            for _ in range(250):
                if process.poll() is not None:
                    self.fail(process.stdout.read().decode("utf-8", "replace"))
                if (self.folder / "guard.json").exists() and self.snapshot()["state"] == "running":
                    break
                time.sleep(.1)
            self.assertEqual(self.snapshot()["state"], "running", self.snapshot())
            info = studio.running(self.root)
            self.assertEqual(info["port"], self.snapshot()["port"])
            self.assertNotIn(info["guard"], json.dumps(self.snapshot()))
            self.assertTrue(self.snapshot()["lastPoll"])
            self.assertEqual(self.snapshot()["restarts"], 1)
            other = subprocess.run(script + flags, capture_output=True, timeout=8, **common)
            self.assertNotEqual(other.returncode, 0)
            self.assertEqual(studio.running(self.root)["id"], info["id"])
        finally:
            if process.poll() is None:
                subprocess.run(script + ["--data", str(self.root), "--stop"],
                               timeout=20, check=True, capture_output=True, **common)
            process.communicate(timeout=15)
        self.assertEqual(process.returncode, 0)
        self.assertEqual(self.snapshot()["state"], "stopped")
        self.assertIsNone(studio.running(self.root))
        with studio.Lease(self.root):
            pass


if __name__ == "__main__":
    unittest.main()
