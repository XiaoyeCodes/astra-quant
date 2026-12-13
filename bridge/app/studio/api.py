"""Loopback HTTP interface for ASTRA Studio. No real account, private orders or shell endpoints."""
from __future__ import annotations

import asyncio
import contextlib
import csv
from datetime import datetime, timezone
import io
import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .. import llm
from ..config import settings
from ..security import LocalOnlyGuard
from . import advisory, backup, demo, research, depth, matrix, openai_advisor
from .engine import ENGINE, SUPPORTED_ENGINES
from .instance import Lease, InUse
from .ledger import Conflict, IntegrityError
from .market import DataError, HOUR, Market, PublicFeed, SYMBOLS, DEFAULT_RULES, boundary, encode, now_ms, validate
from .quotes import QuoteHub
from .service import PLAN_FORMAT, Service, active, read_plan, study_plan
from .strategies import CATALOG, default_config

LOG = logging.getLogger("astra.studio")
ROOT = Path(__file__).resolve().parents[3]


def data_root():
    return Path(os.environ.get("ASTRA_DATA") or os.environ.get("DATA_DIR") or ROOT/"data").resolve()


def response(data, status=200):
    return JSONResponse(data,status_code=status,headers={"Cache-Control":"no-store"})


def csv_events(events):
    target=io.StringIO(newline="")
    fields=["seq","ts","kind","book","oid","symbol","side","qty","price","reference","cost",
            "fee","cash","pnl","slippage","partial","reason"]
    writer=csv.DictWriter(target,fieldnames=fields,extrasaction="ignore")
    writer.writeheader()
    for event in events:
        writer.writerow({k:"'"+v if isinstance(v,str) and v.startswith(("=","+","-","@")) else v
                         for k,v in event.items()})
    return target.getvalue().encode("utf-8-sig")


def csv_curve(rows,config):
    stream=io.StringIO(newline="")
    writer=csv.writer(stream)
    books=[b["id"] for b in config["books"]]
    symbols=config["symbols"]
    writer.writerow(["utc","ts","equity","cash","benchmark","gross","drawdown",
                     *("nav_"+k for k in books),*("value_"+k for k in symbols)])
    peak=config["capital"]
    for r in rows:
        peak=max(peak,r["equity"])
        stamp=datetime.fromtimestamp(r["ts"]/1000,timezone.utc).isoformat()
        writer.writerow([stamp,r["ts"],r["equity"],r["cash"],r["benchmark"],r["gross"],1-r["equity"]/peak,
                         *(r["nav"][k] for k in books),*(r["exposure"][k] for k in symbols)])
    return stream.getvalue().encode("utf-8-sig")


class Runtime:
    """One background loop. Observations only unless a user explicitly starts a paper book."""

    def __init__(self,root=None,legacy=False):
        self.root=Path(root or data_root())
        self.legacy=legacy
        self.service=None
        self.lease=Lease(self.root)
        self.instance=secrets.token_hex(16)
        self.jobs={}
        self.tasks=set()
        self.monitor=None
        self.stopping=asyncio.Event()
        self.error=None
        self.last_sync=None
        self.last_depth=None
        self.last_poll=None
        self._paper_priority=threading.Lock()
        # Read-only display data lives outside the persisted market and paper ledger.
        self._pulse_cache={}
        self._pulse_locks={symbol:asyncio.Lock() for symbol in SYMBOLS}
        self.quotes=QuoteHub(PublicFeed(settings.bitget_proxy), os.getenv("ASTRA_LIVE_QUOTES","1")=="1")
        self.openai=os.getenv("ASTRA_AI_PROVIDER","").lower()=="openai"
        self.ai=os.getenv("ASTRA_ENABLE_AI")=="1" and (
            bool(openai_advisor.api_key()) if self.openai else llm.available())
        self.observation_window=None
        self.auto=os.getenv("ASTRA_AUTO_SYNC","1")=="1"
        self.started=now_ms()

    async def start(self):
        if self.lease.file:
            return
        try:
            self.lease.acquire()
            self.service=await asyncio.to_thread(Service,self.root,Market(self.root,PublicFeed(settings.bitget_proxy)),
                                                 checkpoint=self._yield_to_paper)
        except (InUse,OSError,sqlite3.Error,ValueError) as exc:
            self.lease.close()
            if not self.legacy:
                raise
            self.service=None
            self.error="工作台目录已被占用或账本无法启动。请检查独立工作台和备份。"
            LOG.warning("Studio disabled in legacy service (%s)",type(exc).__name__)
            return
        if self.auto and self.monitor is None:
            self.stopping=asyncio.Event()
            self.monitor=asyncio.create_task(self._monitor())

    async def stop(self):
        self.observation_window=None
        if self.monitor:
            # Do not release the lease while a worker thread may be committing a bar.
            self.stopping.set()
            with contextlib.suppress(asyncio.CancelledError):
                await self.monitor
            self.monitor=None
        if self.tasks:
            await asyncio.gather(*list(self.tasks),return_exceptions=True)
        await self.quotes.stop()
        self.lease.close()

    def _yield_to_paper(self):
        # A study holds no market, account or database lock at this checkpoint.
        # Wait for an active close batch, then resume on the same frozen tape.
        with self._paper_priority:
            pass

    def _tick(self):
        svc=self.service
        with self._paper_priority:
            changed=svc.tick()
        try:
            if depth.capture(svc,changed):
                self.last_depth=now_ms()
        except Exception as exc:
            # Order book measurement is independent of the committed simulation.
            LOG.warning("Public book not recorded (%s)",type(exc).__name__)
            with contextlib.suppress(OSError,sqlite3.Error):
                svc.db.note("depth","盘口观察未能保存，模拟账户提交未受影响")

    def _sync(self,days,*,observe_only=False):
        svc=self.service
        try:
            svc.market.sync(days)
            self.last_sync=now_ms()
            self.error=None
            if not observe_only:
                self._tick()
            advisory.score(svc)
            svc.db.note("sync","公开行情已同步")
            return self.last_sync
        except Exception:
            self.error="行情同步或对账失败，检查最新收盘时间与系统记录"
            svc.db.note("error",self.error)
            raise

    def set_observation_window(self, hours):
        if not self.ai or not self.openai or not self.auto:
            raise ValueError("自动研判需要启用 GPT 与自动同步")
        if type(hours) is not int or hours not in (0,1,6,24):
            raise ValueError("请选择 1、6、24 个整点，或关闭自动研判")
        now=now_ms()//HOUR*HOUR
        self.observation_window=dict(next=now+HOUR,through=now+hours*HOUR) if hours else None
        return dict(window=self.observation_window)

    def observation_due(self):
        window=self.observation_window
        if not window:
            return False
        stamp=boundary()
        if stamp>window["through"]:
            self.observation_window=None
            return False
        return stamp>=window["next"] and stamp==now_ms()//HOUR*HOUR

    def request_observation(self):
        if not self.ai:
            raise ValueError("模型未启用")
        fn=(lambda:advisory.observe_openai(self.service,self.quotes)) if self.openai else (
            lambda:advisory.observe(self.service))
        return self.queue("observe",fn)

    def observe_if_due(self):
        if not self.observation_due():
            return
        stamp=boundary()
        window=self.observation_window
        # At most one automatic attempt per close. Never backfill missed calls or retry a paid timeout.
        self.observation_window=dict(next=stamp+HOUR,through=window["through"]) if stamp<window["through"] else None
        if advisory.recorded(self.service.db,stamp):
            return
        if not any(j["kind"]=="observe" and j["state"]=="running" for j in self.jobs.values()):
            self.request_observation()

    async def _monitor(self):
        while not self.stopping.is_set():
            try:
                self.last_poll=now_ms()
                runs,_=await asyncio.to_thread(self.service.db.scan)
                paper=any(d["mode"]=="paper" and active(d) for d in runs)
                if paper or self.observation_due():
                    m=await asyncio.to_thread(self.service.market.summary)
                    try:
                        stamp=self.service.market.instruments()["ts"]
                    except (ValueError,OSError):
                        stamp=None
                    if (not all(row["current"] for row in m.values()) or not stamp
                            or not 0 <= now_ms()-stamp < 23*HOUR):
                        if not self.service.market.lock.locked():
                            await asyncio.to_thread(self._sync,30,observe_only=not paper)
                    elif paper:
                        await asyncio.to_thread(self._tick)
                    if not self.stopping.is_set() and not self.service.market.lock.locked():
                        self.observe_if_due()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.error=f"自动更新失败（{type(exc).__name__}），保留原进度"
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.stopping.wait(),timeout=45)

    def status(self):
        svc=self.service
        err=self.error
        try:
            info=svc.market.instruments()
        except (ValueError,OSError):
            info={"ts":None,"rules":DEFAULT_RULES}
            err="交易精度文件校验失败，请重新同步。表格暂显示静态参考值。"
        quarantine=svc.db.scan()[1]
        try:
            rehearsals=demo.overview(svc.db)
        except IntegrityError:
            rehearsals=[]
            err="模拟交易所日志校验失败，请核对备份"
        if quarantine:
            err=f"{len(quarantine)} 个账户快照损坏，已隔离。请核对备份。"
        return dict(version=ENGINE,planEngines=SUPPORTED_ENGINES,planFormat=PLAN_FORMAT,windowDays=research.WINDOW_DAYS,
                    live=False,legacy=self.legacy,auto=self.auto,now=now_ms(),
                    quarantine=quarantine,demo=rehearsals,
                    started=self.started,lastSync=self.last_sync,lastPoll=self.last_poll,lastDepth=self.last_depth,error=err,
                    aiEnabled=self.ai,model=(openai_advisor.MODEL if self.openai else settings.llm_model) if self.ai else None,
                    aiProvider="openai" if self.openai else "legacy",aiWindow=self.observation_window,
                    market=svc.market.summary(),instruments=info,
                    runs=svc.listing(),reports=svc.db.reports(),catalog=CATALOG,defaults=default_config(),
                    notes=svc.db.notes(),radar=advisory.radar(svc.market),advice=advisory.summary(svc.db))

    def queue(self,kind,fn):
        if any(j["state"]=="running" and j["kind"]==kind for j in self.jobs.values()):
            raise Conflict("同类任务正在运行")
        while len(self.jobs)>=60:
            del self.jobs[next(k for k,v in self.jobs.items() if v["state"]!="running")]
        key=secrets.token_hex(10)
        j=self.jobs[key]=dict(id=key,kind=kind,state="running",started=now_ms())

        async def work():
            try:
                result=await fn()
                j.update(state="done",value=result)
            except (ValueError,llm.LLMError) as exc:
                j.update(state="failed",error=str(exc)[:180] if isinstance(exc,openai_advisor.ModelError) or not isinstance(exc,llm.LLMError)
                         else "模型请求未成功，检查配置和网络")
            except Exception as exc:
                LOG.error("task %s: %s",kind,type(exc).__name__)
                j.update(state="failed",error=f"{kind} 失败（{type(exc).__name__}）")
            finally:
                j["ended"]=now_ms()

        t=asyncio.create_task(work())
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)
        return {"job":key}

    def chart(self,sym,hours,count,end=None):
        if sym not in SYMBOLS or hours not in (1,4,24) or not 10<=count<=1000:
            raise ValueError("行情参数不正确")
        if end is not None and (end<=0 or end%(hours*HOUR)):
            raise ValueError("图表截止时刻必须是该周期的 UTC 收盘时刻")
        data=self.service.market.data([sym],hours,end=end)[sym]
        if end is not None and data[-1].t+hours*HOUR!=end:
            raise ValueError("本地没有对应时刻的行情")
        return dict(symbol=sym,hours=hours,rows=data[-count:])

    async def pulse(self, symbol):
        """Optional 1m screen, bounded to the same three public spot markets."""
        if symbol not in SYMBOLS:
            raise ValueError("仅支持已开放的现货标的")
        async with self._pulse_locks[symbol]:
            seen, result = self._pulse_cache.get(symbol, (0, None))
            if result and time.monotonic() - seen < 8:
                return result
            feed = self.service.market.feed
            def minutes():
                try:
                    rows = feed.get("candles", symbol=symbol, interval="1m", limit=200)
                    now = now_ms()
                    bars = validate(rows, now - 2000, step=60_000)
                    if 100 <= len(bars) <= 200 and now - bars[-1].t < 130_000:
                        return bars
                except (ValueError, OSError):
                    pass
                return []
            rows, book = await asyncio.gather(asyncio.to_thread(minutes),
                                              asyncio.to_thread(depth.observe, feed, symbol))
            result = dict(symbol=symbol, rows=rows, book=book, observed=now_ms())
            self._pulse_cache[symbol] = (time.monotonic(), result)
            return result

    def _backup(self):
        path=self.root/"studio"/"backups"/f"astra-{now_ms()}.zip"
        backup.backup(self.service,path)
        self.service.db.note("backup",path.name)
        return path.name

    async def dispatch(self,request):
        svc=self.service
        p=request.path_params["path"]
        args=request.query_params
        thread=asyncio.to_thread
        if request.method=="GET":
            key=args.get("id")
            if p=="health":
                return {"ok":True,"engine":ENGINE,"mode":"simulation","live":False,"instance":self.instance}
            if p=="status":
                result=await thread(self.status)
                result["jobs"]=[{k:v for k,v in j.items() if k!="value"} for j in list(self.jobs.values())[-10:]]
                return result
            if p=="chart":
                return await thread(self.chart,args.get("symbol"),int(args.get("hours","1")),int(args.get("n","180")),
                                    int(args["end"]) if "end" in args else None)
            if p=="pulse":
                return await self.pulse(args.get("symbol"))
            if p=="quote":
                return self.quotes.snapshot(args.get("symbol"))
            if p=="job" and key in self.jobs:
                job=self.jobs[key]
                if args.get("view")=="file" and job["kind"] in ("windows","intrabar","matrix") and job["state"]=="done":
                    # Keep numeric spellings intact in downloaded verification evidence.
                    return dict(job,value=encode(job["value"]))
                return job
            if p=="account":
                return await thread(svc.detail,key)
            if p=="verify":
                return await thread(svc.verify,key)
            if p=="contrast":
                return await thread(research.contrast,svc.db,key,args.get("with"))
            if p=="report":
                doc=await thread(svc.db.report,key)
                doc["events"]=doc["events"][-200:]
                return doc
            if p=="export":
                fmt=args.get("format","json")
                if fmt not in ("json","csv","equity"):
                    raise ValueError("未知的导出格式")
                if args.get("type")=="report":
                    doc=await thread(svc.db.report,key)
                    if fmt!="csv" and "samplesHash" in doc:
                        doc["curve"]=await thread(svc.db.full_curve,doc)
                    elif fmt=="equity":
                        raise ValueError("报告缺少完整权益数据，请重做回测")
                else:
                    meta,rows,events,evidence=await thread(svc.audit,key)
                    doc={"run":meta,"curve":rows,"events":events,"verification":evidence,
                         "forward":svc.progress(meta,evidence)}
                    if meta["mode"]=="paper" and fmt=="json":
                        doc["depth"]=await thread(depth.summary,svc.db,key,events,meta["revision"],True)
                csv_mode=fmt!="json"
                if fmt=="equity":
                    data=await thread(csv_curve,doc["curve"],doc.get("config") or doc["run"]["config"])
                else:
                    data=await thread(csv_events,doc["events"]) if csv_mode else await thread(encode,doc)
                suffix={"equity":"equity.csv","csv":"csv","json":"json"}[fmt]
                return Response(data,media_type="text/csv" if csv_mode else "application/json",
                                headers={"Content-Disposition":f'attachment; filename="astra-{key}.{suffix}"',
                                         "Cache-Control":"no-store"})
        elif request.method=="POST":
            data=bytearray()
            async for chunk in request.stream():
                data.extend(chunk)
                if len(data)>32768:
                    raise ValueError("请求过大")
            try:
                b=json.loads(data)
            except (ValueError,UnicodeError,RecursionError):
                raise ValueError("需要 JSON 对象") from None
            if not isinstance(b,dict) or any(k in b for k in ("live","secret","apiKey","leverage")):
                raise ValueError("只接受模拟交易请求")
            key=b.get("id")
            if p=="save-plan":
                return study_plan(b)
            if p=="read-plan":
                return read_plan(b)
            if p=="sync":
                return self.queue("sync",lambda:thread(self._sync,b.get("days",90)))
            if p=="reproduce":
                return self.queue("reproduce",lambda:thread(svc.reproduce,key))
            if p=="windows":
                return self.queue("windows",lambda:thread(svc.windows,key,b.get("days"),b.get("with")))
            if p=="intrabar":
                return self.queue("intrabar",lambda:thread(svc.intrabar,key))
            if p=="matrix":
                if set(b)!={"days","end","windows"}:
                    raise ValueError("跨周期对照仅接受天数、终点和分段数")
                return self.queue("matrix",lambda:thread(matrix.sweep,svc.market,b["end"],b["days"],b["windows"],
                                                          checkpoint=self._yield_to_paper))
            if p=="compare":
                return self.queue("compare",lambda:thread(svc.compare,key))
            if p=="study":
                if type(b.get("stress",False)) is not bool:
                    raise ValueError("验证选项无效")
                return self.queue("study",lambda:thread(svc.study,b.get("config"),b.get("name",""),
                                                       b.get("start"),b.get("end"),b.get("stress",False)))
            if p=="create":
                if not key or b.get("mode") not in ("paper","replay"):
                    raise ValueError("需要唯一编号及模拟类型")
                if b["mode"]=="paper" and b.get("confirm")!="模拟":
                    raise ValueError("请明确确认公开行情模拟")
                return {"id":await thread(svc.create,b["mode"],b.get("config"),b.get("name",""),
                                          b.get("start"),b.get("end"),key)}
            if p=="control":
                action=b.get("action")
                revision=b.get("revision")
                if type(revision) is not int:
                    raise ValueError("缺少账户版本号")
                if action in ("halt","archive","recover","review") and b.get("confirm")!="确认":
                    raise ValueError("需要再次确认")
                if action=="seal" and b.get("confirm")!="保留未清持仓":
                    raise ValueError("请明确确认保留未清持仓和委托历史")
                if action in ("advance","recover"):
                    if b.get("book") is not None:
                        raise ValueError("行情推进仅对整个账户生效")
                    d=await thread(svc.db.read,key)
                    if (action=="recover")!=(d["mode"]=="paper"):
                        raise ValueError("该操作与账户类型不符")
                    return {"steps":await thread(svc.advance,key,b.get("count",1),revision,action=="recover")}
                await thread(svc.control,key,action,b.get("book"),revision)
                return {"ok":True}
            if p=="backup":
                return self.queue("backup",lambda:thread(self._backup))
            if p=="observe" and self.ai and b.get("confirm")=="发送公开行情":
                return self.request_observation()
            if p=="observe-window" and self.ai and self.openai:
                if b.get("hours")!=0 and b.get("confirm")!="按小时发送公开行情":
                    raise ValueError("请先确认自动发送公开行情")
                return self.set_observation_window(b.get("hours"))
        return response({"error":"没有此操作或该功能未启用"},404)

    async def handle(self,request):
        if not self.service:
            return response({"error":self.error or "服务尚未就绪"},503)
        try:
            result=await self.dispatch(request)
            return result if isinstance(result,Response) else response(result)
        except (IntegrityError,Conflict) as exc:
            return response({"error":str(exc)},409)
        except (ValueError,TypeError,KeyError,OverflowError,RecursionError) as exc:
            msg=str(exc) if type(exc) in (ValueError,) or isinstance(exc,DataError) else "请求参数或数据格式有误"
            return response({"error":msg[:180]},400)
        except (sqlite3.Error,OSError) as exc:
            return response({"error":f"本地存储异常（{type(exc).__name__}），请核实账本"},503)


def endpoints(runtime):
    async def home(request):
        return FileResponse(Path(settings.web_dir)/"studio.html",headers={
            "Cache-Control":"no-store","X-Frame-Options":"DENY",
            "Content-Security-Policy":"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                                      "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"})
    return [Route("/api/v2/{path:str}",runtime.handle,methods=["GET","POST"]),
            Route("/studio.html",home),Route("/studio",home)]


def create_app(root=None):
    runtime=Runtime(root)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        await runtime.start()
        try:
            yield
        finally:
            await runtime.stop()

    routes=endpoints(runtime)
    routes.append(Route("/",routes[-1].endpoint))
    for folder in ("css","js","fonts","vendor"):
        routes.append(Mount("/"+folder,app=StaticFiles(directory=Path(settings.web_dir)/folder),name=folder))
    app=Starlette(lifespan=lifespan,routes=routes,middleware=[
        Middleware(LocalOnlyGuard,allowed_hosts={"localhost","127.0.0.1","::1"})])
    app.state.runtime=runtime
    return app


app=create_app()
