"""Local supervisor for Studio's paper service. Never performs portfolio actions."""
from __future__ import annotations

import argparse
from collections import deque
import contextlib
import http.client
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import time

# The portable Windows interpreter runs with an isolated import path.
TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
import studio
from app.studio.instance import InUse, Lease
from app.studio.market import HOUR, SYMBOLS, atomic, encode, now_ms

SAMPLE_SECONDS = 15
HEARTBEAT_MS = 120_000
BACKOFF = (2, 10, 30)
CRASH_WINDOW = 600
MAX_LOG_BYTES = 256 * 1024


def guard_lock(root):
    lease = Lease(root)
    lease.path = lease.path.with_name("guard.lock")
    return lease


def stop_marker(root, started):
    return root / "studio" / f"guard-stop-{started}.flag"


def request_stop(root):
    """A stop request addresses only the current supervisor, never an arbitrary PID."""
    if not (root / "studio" / "guard.lock").is_file():
        print("没有正在运行的守护进程。")
        return
    try:
        with guard_lock(root):
            print("没有正在运行的守护进程。")
            return
    except InUse:
        pass
    state = root / "studio" / "guard.json"
    started = json.loads(state.read_text(encoding="utf-8")).get("started")
    if type(started) is not int or started < 1:
        raise ValueError("无法核对守护状态")
    stop_marker(root, started).touch()
    for _ in range(360):
        try:
            with guard_lock(root):
                print("守护进程已退出。")
                return
        except InUse:
            time.sleep(.25)
    raise RuntimeError("已请求退出，服务仍在等待。请检查守护记录和账本，未强制终止任何进程。")


def check_status(port):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", "/api/v2/status")
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("status unavailable")
        status = json.loads(response.read(8 * 1024 * 1024))
        if not isinstance(status, dict) or status.get("live") is not False:
            raise ValueError("unexpected service")
        return status
    finally:
        connection.close()


def diagnosis(status, now):
    """Return only a fixed local message. Never forward raw API or account output."""
    if not status.get("auto"):
        return "自动检查已关闭，前向模拟不会自动推进"
    poll = status.get("lastPoll")
    if type(poll) is not int or not -5_000 <= now - poll <= HEARTBEAT_MS:
        return "自动检查心跳超过两分钟或时钟异常，请核对服务和系统时间"
    if status.get("quarantine"):
        return "账本出现隔离记录，请核验备份"
    paper = [r for r in status["runs"] if r["mode"] == "paper"
             and not r.get("archived") and r["status"] != "stopped"]
    if any(r["missing"] > 1 for r in paper):
        return "前向模拟漏过多个收盘，已冻结，请人工核对补算"
    if any(r.get("issue") for r in paper):
        return "前向模拟暂停推进，请检查账户异常和交易规则"
    if status.get("error"):
        return "工作台报告异常，请查看风险与日志"
    # At each UTC close allow time for the 15 s grace period and a full poll.
    if paper and now % HOUR > HEARTBEAT_MS:
        if any(r["missing"] for r in paper) or not all(
                status["market"].get(s, {}).get("current") for s in SYMBOLS):
            return "前向模拟的公开行情或收盘入账延迟，请检查同步"
    return None


def backoff(crashes, now):
    while crashes and now - crashes[0] >= CRASH_WINDOW:
        crashes.popleft()
    if len(crashes) >= len(BACKOFF):
        return None
    crashes.append(now)
    return BACKOFF[len(crashes) - 1]


@contextlib.contextmanager
def awake(requested):
    """A thread-scoped idle-sleep request. Never alter any power plan."""
    if not requested:
        yield False
        return
    if os.name != "nt":
        raise RuntimeError("--keep-awake 仅适用于 Windows")
    import ctypes
    execution_state = ctypes.windll.kernel32.SetThreadExecutionState
    if not execution_state(0x80000001):  # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        raise OSError("申请保持系统唤醒失败")
    try:
        yield True
    finally:
        execution_state(0x80000000)  # ES_CONTINUOUS


class Guard:
    def __init__(self, args):
        self.args = args
        self.root = args.data.resolve()
        self.folder = self.root / "studio"
        self.state = dict(version=1, started=now_ms(), state=None, updated=None, lastPoll=None,
                          incident=None, lastError=None, lastErrorAt=None, restarts=0,
                          port=None, keepAwake=False)
        self.stop = stop_marker(self.root, self.state["started"])
        self.interrupted = False
        self.active_books = set()

    def stopping(self):
        return self.interrupted or self.stop.is_file()

    def publish(self, state, incident=None):
        now = now_ms()
        changed = (state, incident) != (self.state["state"], self.state["incident"])
        self.state.update(state=state, incident=incident, updated=now)
        if state in ("stopped", "failed"):
            self.state["keepAwake"] = False
        if incident and changed:
            self.state.update(lastError=incident, lastErrorAt=now)
        try:
            atomic(self.folder / "guard.json", self.state)
        except OSError:
            if state == "starting":
                raise
            print("写入守护状态失败，请检查磁盘。", file=sys.stderr, flush=True)
        if not changed:
            return
        print("ASTRA", state, incident or "", flush=True)
        if incident and self.args.notify and os.name == "nt":
            with contextlib.suppress(ImportError, RuntimeError, OSError):
                import winsound
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        try:
            log = self.folder / "guard-events.jsonl"
            if log.exists() and log.stat().st_size >= MAX_LOG_BYTES:
                log.replace(log.with_suffix(".jsonl.1"))
            with log.open("a", encoding="utf-8") as f:
                f.write(encode(self.state) + "\n")
        except OSError:
            print("写入守护事件失败，请检查磁盘。", file=sys.stderr, flush=True)

    def sample(self, info):
        try:
            status = check_status(info["port"])
            issue = diagnosis(status, now_ms())
            if type(status.get("lastPoll")) is int:
                self.state["lastPoll"] = status["lastPoll"]
            # A healthy process can still have just stopped its only paper strategy.
            # Alert once per transition, without exposing account IDs in the local log.
            books = {r["id"]: r["status"] for r in status["runs"]
                     if r["mode"] == "paper" and not r.get("archived")}
            if not issue and any(books.get(k) in ("cooldown", "exiting", "stopped")
                                 for k in self.active_books):
                issue = "前向账户进入冷却、退出或停止状态，请核对保护事件和人工操作"
            self.active_books = {k for k, state in books.items() if state in ("running", "paused")}
        except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException):
            issue = "工作台状态暂时不可读，请检查服务"
        self.publish("alert" if issue else "running", issue)

    def supervise(self):
        """Only the process we launched may be stopped or restarted."""
        token = secrets.token_hex(16)
        args = [sys.executable, "-B", str(TOOLS / "studio.py"), "--data", str(self.root),
                "serve", "--port", str(self.args.port), "--auto-port"]
        if self.args.open and not self.state["restarts"]:
            args.append("--open")
        child = subprocess.Popen(args, cwd=TOOLS.parent,
                                 env={**os.environ, "ASTRA_GUARD_ID": token},
                                 start_new_session=os.name != "nt",
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.state.update(port=None, lastPoll=None)
        since = time.monotonic()
        next_probe = since
        owner = None
        sent = False
        while child.poll() is None:
            now = time.monotonic()
            if self.stopping() and owner and not sent:
                try:
                    # The instance-specific flag requests the normal flush and lease release.
                    studio.owner(self.root).with_name(f"stop-{owner['id']}.flag").touch()
                    sent = True
                except OSError:
                    self.publish("alert", "无法请求工作台正常关闭，请检查磁盘和进程")
            if now >= next_probe:
                info = studio.running(self.root)
                if info and info.get("guard") == token:
                    owner = info
                    self.state["port"] = info["port"]
                    self.sample(info)
                elif owner or now - since > 45:
                    self.publish("alert", "工作台未响应或无法核对实例，保留原进程")
                next_probe = now + (SAMPLE_SECONDS if owner or now - since > 45 else .5)
            time.sleep(.25)
        return child.returncode

    def run(self):
        crashes = deque()
        # Do not adopt a running Studio, even if its management file is stale.
        with Lease(self.root):
            self.publish("starting")
        try:
            with awake(self.args.keep_awake) as enabled:
                self.state["keepAwake"] = enabled
                while not self.stopping():
                    if self.supervise() == 0 or self.stopping():
                        break
                    delay = backoff(crashes, time.monotonic())
                    if delay is None:
                        self.publish("failed", "十分钟内三次重启仍失败，停止重试，请检查本机日志")
                        return 1
                    self.publish("restarting", f"工作台异常退出，{delay} 秒后重启")
                    until = time.monotonic() + delay
                    while time.monotonic() < until and not self.stopping():
                        time.sleep(.25)
                    if not self.stopping():
                        self.state["restarts"] += 1
                        self.publish("starting")
            self.publish("stopped")
            return 0
        except (OSError, RuntimeError):
            self.publish("failed", "守护启动或运行失败，请检查运行环境与目录权限")
            raise
        finally:
            self.stop.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path(os.getenv("ASTRA_DATA") or studio.ROOT / "data"))
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--stop", action="store_true")
    view = parser.add_mutually_exclusive_group()
    view.add_argument("--open", action="store_true", help="open browser on first start")
    view.add_argument("--headless", action="store_true", help="no browser (default)")
    parser.add_argument("--keep-awake", action="store_true", help="prevent Windows idle sleep until exit")
    parser.add_argument("--notify", action="store_true", help="play a Windows sound on alert")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("端口应在 1024–65535 之间")
    if args.stop:
        request_stop(args.data.resolve())
        return 0
    guard = Guard(args)
    def cancel(*_):
        guard.interrupted = True
    signal.signal(signal.SIGINT, cancel)
    signal.signal(signal.SIGTERM, cancel)
    with guard_lock(guard.root):
        return guard.run()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except InUse:
        sys.exit("同一目录已有工作台或守护进程，请先正常停止原实例。")
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit(f"ASTRA · {exc}")
