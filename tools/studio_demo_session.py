"""Local interactive Bitget UTA demo only. Never persist credentials or put them on the command line."""
from __future__ import annotations
import json
import os
from pathlib import Path
import queue
import re
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))
sys.path.insert(0, str(ROOT / "tools"))
from app.studio import demo, demo_follow as follow
from app.studio.instance import Lease, InUse
from app.studio.market import PublicFeed, atomic, now_ms
from app.studio.service import Service

DATA = ROOT / "data"
RUN = "watch20261213"
FOLDER = DATA / "studio" / "demo-sessions"
TZ = timezone(timedelta(hours=8))


def local(ts):
    return datetime.fromtimestamp(ts / 1000, TZ).strftime("%Y-%m-%d %H:%M:%S")


def connect_local():
    if not (DATA / "studio" / "astra.sqlite3").is_file():
        raise ValueError("找不到本机模拟账本")
    proxy = urllib.request.getproxies().get("https", "").rstrip("/")
    if re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", proxy) and not urllib.request.proxy_bypass("api.bitget.com"):
        os.environ.setdefault("ASTRA_DEMO_LOOPBACK_PROXY", proxy)
    return Service(DATA, market=follow.ReaderMarket(DATA))


def status_ok():
    owner = json.loads((DATA / "studio" / "owner.json").read_text(encoding="utf8"))
    if type(owner["port"]) is not int or not 1024 <= owner["port"] <= 65535:
        raise ValueError("工作台端口异常")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = "http://127.0.0.1:" + str(owner["port"]) + "/api/v2/"
    with opener.open(url+"health", timeout=5) as resp:
        health = json.load(resp)
    if (health.get("instance") != owner["id"] or health.get("live") is not False
            or health.get("mode") != "simulation"):
        raise ValueError("工作台身份不符")
    with opener.open(url+"status", timeout=5) as resp:
        state = json.load(resp)
    if (state.get("live") is not False or not state.get("auto") or not state.get("lastPoll")
            or not 0 <= now_ms()-state["lastPoll"] <= 120000
            or not any(r["id"] == RUN and r["mode"] == "paper" and r["status"] == "running"
                       and not r["archived"] and not r.get("issue") for r in state["runs"])):
        raise ValueError("本地信号账户或服务心跳异常，请检查工作台")


def message(exc):
    # Only domain-defined messages, never raw HTTP errors or supplied credential values.
    if isinstance(exc, InUse):
        return "另一个本机演练窗口正在运行"
    if type(exc) in (ValueError, demo.Uncertain, demo.Conflict, demo.IntegrityError):
        if any("\u4e00" <= c <= "\u9fff" for c in str(exc)):
            return str(exc)[:140]
    return "检查失败（" + type(exc).__name__ + "），请检查网络、账户及模拟接口权限"


def prices(rows):
    feed = PublicFeed()
    marks = {}
    for s in {x["plan"]["payload"]["symbol"] for x in rows}:
        try:
            quote, = feed.get("tickers",symbol=s)
            if quote["symbol"] == s and quote["category"] == "SPOT":
                marks[s] = str(demo.amount(quote["lastPrice"],True))
        except (ValueError, OSError, KeyError, TypeError):
            continue
    return marks


def perform(api, stop, notify):
    from studio_demo_metrics import summarize
    lock = Lease(DATA)
    lock.path = FOLDER / "session.lock"
    with lock:
        service = connect_local()
        broker = demo.Rehearsal(service, api)
        status_ok()
        notify("checking", "正在核对模拟现货规则、未结委托与可用余额…")
        follow.check_demo(broker, RUN)
        if stop.is_set():
            return
        preview = follow.plan_follow(service, RUN, minutes=120,orders=3,cap="10",budget="30")
        window = follow.Window.restore(demo.source(service,RUN), preview["confirm"])
        deadline = time.monotonic() + (window.until-now_ms())/1000
        path = FOLDER / (str(window.start)+".json")
        record = {"mode":"Bitget UTA SPOT Demo","live":False,"run":RUN,"started":local(window.start),
                  "limitEnd":local(window.until),"cap":"10","budget":"30","maxOrders":3,
                  "phase":"running","timeline":[]}
        def save(info):
            record["updated"] = local(now_ms())
            record["status"] = info
            atomic(path,record)
        def own_receipts():
            return [item for item in follow.receipts(broker) if item["plan"].get("follow")==window.tag]
        def progress(text):
            record["timeline"].append(dict(time=local(now_ms()),message=text))
            save(text)
            notify("running",text+"\n计划截止 "+local(window.until)+"（北京时间）")
        progress("官方模拟账户预检通过，正在等待策略信号")
        previous = None
        hold = False
        reason = "两小时已结束"
        try:
            while now_ms() < window.until and time.monotonic() < deadline:
                if stop.is_set():
                    reason="用户提前停止"
                    break
                if not hold:
                    status_ok()
                    if stop.is_set() or time.monotonic() >= deadline or now_ms() >= window.until:
                        reason = "用户提前停止" if stop.is_set() else reason
                        break
                    event = follow.follow_step(broker,RUN,window)
                    if event["status"]=="blocked":
                        raise demo.Uncertain("提交结果待核实，停止新增委托")
                    if event["status"]=="finished":
                        hold=True
                    text = ("已达额度，余下时间只观察" if hold else
                            "已核实模拟回执 "+event["phase"]+"，累计委托 "+str(len(own_receipts()))+" 笔"
                            if event["status"]=="settled" else event["reason"])
                    if text != previous:
                        progress(text)
                        previous = text
                    else:
                        save(text)
                else:
                    save("已达额度，余下时间只观察")
                stop.wait(max(0,min(15,deadline-time.monotonic())))
        except Exception as exc:
            reason = message(exc)
            record["phase"]="halted"
        record["ended"]=local(now_ms())
        record["stopReason"]=reason
        record["phase"]="reconciling" if record["phase"]=="running" else record["phase"]
        save("已停止发送，正在只读对账")
        try:
            check=follow.reconcile_demo(broker)
            record["clear"]=check["clear"]
            states=own_receipts()
            record["orders"]=[dict(symbol=r["plan"]["payload"]["symbol"], side=r["plan"]["payload"]["side"],
                                   phase=r["phase"], filled=r.get("filled"), value=r.get("value"),
                                   fees=r.get("fees"), feeCheck=r.get("feeCheck")) for r in states]
            metrics=summarize(states,prices(states))
            record["metrics"]=metrics
            if not check["clear"]:
                record["phase"]="unresolved"
                metrics["netUSDT"]=None
            elif record["phase"]=="reconciling":
                record["phase"]="complete" if reason=="两小时已结束" else "stopped"
            info=reason+"，委托 "+str(metrics["orders"])+" 笔，成交明细 "+str(metrics["fills"])+" 笔。"
            if not check["clear"]:
                info+="有待核实委托，请检查模拟盘。"
        except Exception as exc:
            record["phase"]="unresolved"
            info="只读对账未完成，禁止重发。"+message(exc)
        save(info)
        notify("ended",info+"\n本机报告  "+path.name)
        return record


def show():
    import tkinter as tk
    from tkinter import ttk
    root=tk.Tk()
    root.title("ASTRA 星枢   ·   本机模拟演练")
    root.resizable(False,False)
    base=ttk.Frame(root,padding=(24,20))
    base.grid()
    base.columnconfigure(1,weight=1)
    def note(text,row,**kwargs):
        ttk.Label(base,text=text,wraplength=510,justify="left",**kwargs).grid(row=row,column=0,columnspan=2,sticky="w",pady=(0,10))
    note("Bitget 官方模拟盘  /  2 小时",0,font=("Microsoft YaHei UI",15,"bold"))
    note("ASTRA 本机工具，仅连接 api.bitget.com 模拟接口。请使用独立 UTA 模拟盘的 API 凭据，切勿填写登录密码、验证码或实盘密钥。",1)
    note("跟随 BTC、ETH、SOL 现货信号，最多 3 笔，每笔限价金额 ≤ 10 USDT，累计 ≤ 30 虚拟 USDT。到时停止发送并对账，不自动平仓。",2)
    fields=[]
    for i,k in enumerate(("模拟 API Key","模拟 Secret Key","API Passphrase"),3):
        ttk.Label(base,text=k).grid(row=i,column=0,sticky="w",padx=(0,20),pady=6)
        entry=ttk.Entry(base,show="•",width=46,exportselection=False)
        entry.grid(row=i,column=1,sticky="ew")
        fields.append(entry)
    note("仅在内存中用于本次演练，不保存在报告或聊天里。请保持电脑联网、唤醒。",6,foreground="#435a6b")
    check=tk.BooleanVar(value=False)
    confirm=ttk.Checkbutton(base,text="我使用的是独立的 Bitget 模拟盘 API 凭据",variable=check)
    confirm.grid(row=7,column=0,columnspan=2,sticky="w",pady=5)
    status=tk.StringVar(value="等待本机输入。预检通过后开始两小时计时。")
    ttk.Label(base,textvariable=status,wraplength=510,foreground="#175a68",justify="left").grid(
        row=8,column=0,columnspan=2,sticky="w",pady=13)
    frame=ttk.Frame(base)
    frame.grid(row=9,column=0,columnspan=2,sticky="e")
    events=queue.Queue()
    stop=threading.Event()
    active=False
    ended=False
    def notify(kind,info):
        events.put((kind,info))
    def work(api):
        try:
            result=perform(api,stop,notify)
            if result is None:
                notify("ended","已取消")
        except Exception as exc:
            notify("error",message(exc))
    def handle():
        nonlocal active,ended
        while not events.empty():
            kind,info=events.get()
            status.set(info)
            if kind in ("error","ended"):
                active=False
                ended=kind=="ended"
                cancel.configure(text="关闭")
                if not ended:
                    for entry in fields:entry.configure(state="normal")
                    confirm.configure(state="normal")
                    start.configure(state="normal")
                    stop.clear()
        root.after(300,handle)
    def launch():
        nonlocal active
        if active or ended:return
        if not check.get():
            status.set("请核对当前确为模拟盘凭据。")
            return
        try:
            connect_local()
            api=demo.DemoREST(*(e.get().strip() for e in fields))
        except Exception as exc:
            status.set(message(exc))
            return
        for entry in fields:
            entry.delete(0,"end")
            entry.configure(state="disabled")
        active=True
        confirm.configure(state="disabled")
        start.configure(state="disabled")
        cancel.configure(text="停止并对账")
        threading.Thread(target=work,args=(api,),daemon=False).start()
    def close():
        if active:
            stop.set()
            status.set("正在停止。已发出的委托需对账，请稍候。")
        else:
            root.destroy()
    cancel=ttk.Button(frame,text="关闭",command=close)
    cancel.pack(side="left",padx=8)
    start=ttk.Button(frame,text="预检并启动模拟",command=launch)
    start.pack(side="left")
    root.protocol("WM_DELETE_WINDOW",close)
    fields[0].focus_set()
    root.after(200,handle)
    root.mainloop()


if __name__=="__main__":
    if sys.argv[1:]==["--configured"]:
        connect_local()
        try:
            perform(demo.DemoREST.configured(),threading.Event(),lambda k,v:print(k,v,flush=True))
        except Exception as exc:
            sys.exit(message(exc))
    elif not sys.argv[1:]:
        show()
    else:
        sys.exit("请从本机模拟窗口启动，不要在命令行填写凭据。")
