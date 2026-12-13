"""ASTRA local studio. No dotenv loading. All administrative commands use local files."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
import webbrowser

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"bridge"))
from app.studio.engine import ENGINE
from app.studio.instance import Lease, InUse
from app.studio.market import HOUR, Market, PublicFeed, atomic, now_ms
from app.studio.service import Service, read_plan
from app.studio.strategies import checked
from app.studio import backup


def owner(root):
    return root/"studio"/"owner.json"


def running(root):
    try:
        cfg=json.loads(owner(root).read_text(encoding="utf-8"))
        if (not re.fullmatch("[a-f0-9]{32}",cfg["id"]) or type(cfg["port"]) is not int
                or not 1024<=cfg["port"]<=65535):
            return None
        client=http.client.HTTPConnection("127.0.0.1",cfg["port"],timeout=2)
        try:
            client.request("GET","/api/v2/health")
            result=json.loads(client.getresponse().read(4096))
            if (result.get("mode")=="simulation" and result.get("live") is False
                    and result.get("instance")==cfg["id"]):
                return cfg
        finally:
            client.close()
    except (OSError,ValueError,TypeError,KeyError,AttributeError,http.client.HTTPException):
        pass
    return None


def stop(root,info):
    if not info:
        print("未找到可验证的本机工作台进程。没有终止任何进程。")
        return
    key=info["id"]
    mark=owner(root).with_name(f"stop-{key}.flag")
    mark.touch()
    for _ in range(300):
        # Windows may hold a short delete-pending handle. Avoid reopening the
        # management file as the service removes it.
        if not owner(root).exists():
            print("本机工作台已停止。")
            return
        time.sleep(.2)
    raise RuntimeError("已请求正常关闭。服务仍可能在等待后台任务完成，请稍后检查 status。")


def load_openai_profile(root):
    """A local reference only. The secret remains in the selected source file."""
    if "ASTRA_ENABLE_AI" in os.environ or "ASTRA_AI_PROVIDER" in os.environ:
        return
    profile=root/"studio-openai.json"
    if not profile.is_file():
        return
    try:
        if profile.is_symlink() or profile.stat().st_size>4096:
            raise ValueError
        spec=json.loads(profile.read_text(encoding="utf-8-sig"))
        if not isinstance(spec,dict) or set(spec)!={"keyFile","label"}:
            raise ValueError
        path,label=spec["keyFile"],spec["label"]
        if (not isinstance(path,str) or not Path(path).is_absolute() or path.startswith(("//","\\\\"))
                or not isinstance(label,str) or not label.strip() or len(label)>120):
            raise ValueError
        os.environ.update(ASTRA_ENABLE_AI="1",ASTRA_AI_PROVIDER="openai",
                          ASTRA_OPENAI_KEY_FILE=path,ASTRA_OPENAI_KEY_LABEL=label)
    except (ValueError,OSError):
        print("已忽略无效的本地模型配置，AI 观察保持关闭。")


def serve(root,args):
    import uvicorn
    load_openai_profile(root)
    from app.studio.api import create_app
    current=running(root)
    if current:
        print("工作台正在运行",current["url"])
        if args.open:
            webbrowser.open(f"http://127.0.0.1:{current['port']}/")
        return
    if not 1024<=args.port<=65535:
        raise ValueError("端口应在 1024–65535 之间")
    app=create_app(root)
    runtime=app.state.runtime
    if args.manual:
        runtime.auto=False
    if args.auto_port:
        for port in range(args.port,min(65536,args.port+10)):
            with socket.socket() as probe:
                try:
                    if hasattr(socket,"SO_EXCLUSIVEADDRUSE"):
                        probe.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
                    probe.bind(("127.0.0.1",port))
                except OSError:
                    continue
                args.port=port
                break
        else:
            raise RuntimeError("未找到可用的本机端口，请明确指定 --port")
    url=f"http://127.0.0.1:{args.port}/"
    key=runtime.instance
    info=dict(id=key,pid=os.getpid(),url=url,port=args.port,engine=ENGINE,started=now_ms())
    if re.fullmatch(r"[a-f0-9]{32}",os.getenv("ASTRA_GUARD_ID","")):
        info["guard"]=os.environ["ASTRA_GUARD_ID"]
    mark=owner(root).with_name(f"stop-{key}.flag")
    server=uvicorn.Server(uvicorn.Config(app,host="127.0.0.1",port=args.port,workers=1,
                           proxy_headers=False,access_log=False,log_level="warning"))
    done=threading.Event()

    def watch():
        try:
            while not server.started:
                if done.wait(.1):
                    return
            atomic(owner(root),info)
            print("ASTRA 现货研究与模拟",url,flush=True)
            print("本机服务运行中。关闭前请使用 Ctrl+C 或 stop-studio.bat。",flush=True)
            if args.open:
                webbrowser.open(url)
            while not done.wait(.3):
                if mark.is_file() or not owner(root).exists():
                    server.should_exit=True
                    return
        except Exception as exc:
            print("服务管理文件异常",type(exc).__name__,file=sys.stderr)
            server.should_exit=True

    thread=threading.Thread(target=watch,name="astra-studio-owner",daemon=True)
    thread.start()
    try:
        server.run()
        if not server.started:
            raise RuntimeError("服务启动失败，请检查日志、数据目录和端口占用")
    finally:
        done.set()
        thread.join(timeout=3)
        mark.unlink(missing_ok=True)
        for _ in range(30):
            try:
                if json.loads(owner(root).read_text(encoding="utf-8")).get("id")==key:
                    owner(root).unlink(missing_ok=True)
                break
            except FileNotFoundError:
                break
            except PermissionError:
                time.sleep(.1)


def command(args):
    root=args.data.resolve()
    if args.command=="serve":
        serve(root,args)
    elif args.command=="status":
        info=running(root)
        if info:
            print("正在运行",info["url"],"PID",info["pid"],"仅模拟")
        else:
            print("未检测到由本机脚本启动的工作台。")
    elif args.command=="stop":
        stop(root,running(root))
    elif args.command=="restore":
        print("已恢复到新目录",backup.restore(args.archive,args.to))
    elif args.command=="compare":
        with Lease(root):
            print(json.dumps(Service(root).compare(args.id),ensure_ascii=False,indent=2))
    elif args.command=="sync":
        with Lease(root):
            market=Market(root,PublicFeed(os.environ.get("BITGET_PROXY","")))
            print(json.dumps(market.sync(args.days),ensure_ascii=False,indent=2))
    elif args.command=="study":
        raw=json.loads(args.config.read_text(encoding="utf-8-sig")) if args.config else {}
        plan=read_plan(raw) if isinstance(raw,dict) and "format" in raw else {}
        if plan and raw["engine"]!=ENGINE:
            print("已校验旧版研究设置。新报告采用 "+ENGINE+"，价格取整可能不同。",file=sys.stderr)
        c=checked(plan["config"] if plan else raw)
        if args.days is not None and args.days<0:
            raise ValueError("研究时长不能为负数")
        with Lease(root):
            service=Service(root)
            x=service.market.data(c["symbols"],c["hours"])[c["symbols"][0]]
            if not x:
                raise ValueError("请先同步所需行情")
            last=x[-1].t+c["hours"]*HOUR
            first=last-args.days*24*HOUR if args.days else (None if args.days==0 else plan.get("start"))
            if args.days is None and plan.get("end") is not None:
                last=plan["end"]
            name=args.name or plan.get("name") or "离线研究"
            key=service.study(c,name,first,last,stress=args.stress or plan.get("stress",False))
            doc=service.db.report(key)
            print(json.dumps({"id":key,"report":"#report/"+key,"metrics":doc["metrics"]},ensure_ascii=False,indent=2))
    elif args.command in ("backup","verify"):
        if not (root/"studio"/"astra.sqlite3").is_file():
            raise ValueError("当前数据目录没有工作台账本")
        if args.command=="backup":
            with Lease(root):
                service=Service(root)
                target=args.out or (root/"studio"/"backups"/f"astra-{now_ms()}.zip")
                backup.backup(service,target)
                print("备份完成",target)
        elif args.deep:
            with Lease(root):
                result=backup.verify_workspace(Service(root),deep=True)
            print(json.dumps(result,ensure_ascii=False,indent=2))
        else:
            print(json.dumps(backup.verify_workspace(Service(root)),ensure_ascii=False,indent=2))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data",type=Path,default=Path(os.getenv("ASTRA_DATA") or ROOT/"data"))
    sub=p.add_subparsers(dest="command",required=True)
    a=sub.add_parser("serve",help="bind only to 127.0.0.1")
    a.add_argument("--port",type=int,default=8090)
    a.add_argument("--auto-port",action="store_true",help="try up to ten consecutive local ports")
    a.add_argument("--open",action="store_true",help="open the default browser after startup")
    a.add_argument("--manual",action="store_true",help="disable automatic feed refresh for forward simulations")
    sub.add_parser("status")
    sub.add_parser("stop")
    a=sub.add_parser("verify")
    a.add_argument("--deep",action="store_true",help="validate public inputs and rerun all studies and simulations")
    a=sub.add_parser("compare",help="replay the saved account with its manual actions")
    a.add_argument("id")
    a=sub.add_parser("sync")
    a.add_argument("--days",type=int,default=90)
    a=sub.add_parser("study")
    a.add_argument("--config",type=Path)
    a.add_argument("--days",type=int,help="Latest N days, overriding the saved research window")
    a.add_argument("--name",help="Override the study name")
    a.add_argument("--stress",action="store_true")
    a=sub.add_parser("backup")
    a.add_argument("--out",type=Path)
    a=sub.add_parser("restore")
    a.add_argument("archive",type=Path)
    a.add_argument("--to",type=Path,required=True)
    try:
        command(p.parse_args())
    except (ValueError,OSError,RuntimeError,sqlite3.Error,ImportError) as exc:
        print(f"ASTRA · {type(exc).__name__} · {exc}",file=sys.stderr)
        raise SystemExit(1)


if __name__=="__main__":
    main()
