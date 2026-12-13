"""Optional end-to-end browser test. The temporary server uses no external API or persistent accounts."""
import argparse
import json
from contextlib import contextmanager
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
import time

import uvicorn
from playwright.sync_api import sync_playwright

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/"bridge"),str(ROOT/"tests")]
from app.studio.api import create_app
from app.studio.engine import ENGINE, LEGACY_ENGINE
from app.studio.strategies import default_config, new_config
from app.studio.market import HOUR, DEFAULT_RULES, SYMBOLS, atomic, boundary, now_ms, Market, digest
from test_studio_engine import fixture


@contextmanager
def serve(data):
    app=create_app(data)
    app.state.runtime.auto=False
    app.state.runtime.quotes.enabled=False
    app.state.runtime.ai=False
    config=uvicorn.Config(app,host="127.0.0.1",port=0,log_level="warning",access_log=False)
    server=uvicorn.Server(config)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        url=f"http://127.0.0.1:{sock.getsockname()[1]}"
        thread=threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
        thread.start()
        try:
            for _ in range(250):
                if server.started:
                    break
                time.sleep(.04)
            assert server.started,"server failed to start"
            yield url,app.state.runtime
        finally:
            server.should_exit=True
            thread.join(10)
            assert not thread.is_alive()


def legacy_link(browser,url,args):
    """Render the real v1 shell with the feed offline, then use its v2 entry."""
    page=browser.new_page(viewport={"width":1536,"height":1000},reduced_motion="reduce")
    errors=[]
    page.on("pageerror",lambda e:errors.append(str(e)))
    def local(route):
        request=route.request
        if request.method!="GET" or not request.url.startswith(url+"/"):
            errors.append("unexpected legacy request")
            return route.abort()
        path=request.url[len(url):]
        if path=="/legacy-check":
            return route.fulfill(path=ROOT/"web"/"index.html",content_type="text/html; charset=utf-8")
        if path=="/vendor/three.min.js":
            return route.fulfill(path=ROOT/"web"/"vendor"/"three.min.js")
        if path=="/api/health":
            return route.fulfill(status=503,body="offline")
        route.continue_()
    page.route("**/*",local)
    try:
        page.set_default_timeout(15000)
        page.goto(url+"/legacy-check")
        page.evaluate("document.fonts.ready")
        link=page.locator('.topbar a[href="/studio"]')
        link.wait_for()
        for w in (1536,1024,768,520,390,360,320):
            page.set_viewport_size({"width":w,"height":844})
            # Emergency controls may be enabled on v1 installations.
            page.locator("#killBtn").evaluate("(e)=>{ e.hidden=false; }")
            header=page.locator(".topbar")
            gap=header.evaluate("e=>e.scrollWidth-e.clientWidth")
            box=link.bounding_box()
            print("v1 entry",w,gap,flush=True)
            if args.screens and w in (1536,390,320):
                header.screenshot(path=str(args.screens/f"v1-header-{w}.png"))
            assert gap<=1 and 0<=box["x"] and box["x"]+box["width"]<=w,(w,box,gap)
            assert page.locator("#homeMode").evaluate("e=>e.scrollWidth<=e.clientWidth+1")
        link.click()
        page.locator("#plot").wait_for()
        assert page.url==url+"/studio" and not errors,errors
    finally:
        page.close()


def check(browser,url,runtime,args):
    page=browser.new_page(viewport={"width":1536,"height":1000})
    page.set_default_timeout(15000)
    errors=[]
    page.on("pageerror",lambda e:errors.append(str(e)))
    rejected=[]
    def console(msg):
        if msg.type!="error":
            return
        # This run deliberately imports one modified file and requires HTTP 400.
        if msg.location.get("url")==url+"/api/v2/read-plan" and "400" in msg.text and not rejected:
            rejected.append(msg.text)
        else:
            errors.append(msg.text)
    page.on("console",console)
    page.on("request",lambda req:errors.append("unexpected host") if not req.url.startswith(url+"/") else None)

    def click(action,extra=""):
        page.locator("body:not([data-busy])").wait_for(state="attached")
        page.locator(f'[data-action="{action}"]'+extra).first.click()

    def show(selector):
        page.locator(selector).first.wait_for(state="visible")

    def goto(key,selector):
        page.locator('nav a[href="#'+key+'"]').click()
        show(selector)

    def capture(name):
        page.evaluate("document.fonts.ready")
        delta=page.evaluate("document.documentElement.scrollWidth-innerWidth")
        print(name,page.viewport_size,delta,flush=True)
        if args.screens:
            page.screenshot(path=str(args.screens/(name+".png")),full_page=True)
        assert delta<=1,(name,delta)

    try:
        page.goto(url,wait_until="domcontentloaded")
        show("#plot")
        assert page.locator(".watch").count()==3
        capture("market")
        click("symbol",'[data-symbol="ETHUSDT"]')
        show('h2:has-text("ETH / USDT")')
        click("time",'[data-hours="4"]')
        show('button.active[data-hours="4"]')
        page.locator("#plot").hover()
        page.locator("#plot").press("ArrowLeft")
        assert "UTC" in page.locator("#readout").inner_text()
        goto("lab","#builder")
        capture("lab")
        page.locator('input[name="name"]').fill('组合 A <b>示例</b>')
        click("range",'[data-days="30"]')
        page.locator('input[name="stress"]').check()
        with page.expect_download() as saved:
            click("savePlan")
        plan=saved.value.path()
        assert saved.value.suggested_filename.startswith("astra-plan-")
        original=json.loads(plan.read_text(encoding="utf8"))
        assert original["plan"]["config"]==default_config()
        assert original["engine"]==ENGINE
        click("reset")
        show("#builder")
        assert not page.locator('input[name="stress"]').is_checked()
        with page.expect_file_chooser() as chosen:
            click("loadPlan")
        chosen.value.set_files(plan)
        show("#confirm[open]")
        page.locator("#approve").click()
        page.locator('input[name="stress"]:checked').wait_for()
        assert page.locator('input[name="name"]').input_value()=="组合 A <b>示例</b>"
        assert runtime.service.db.runs()==[] and runtime.service.db.reports()==[]
        # JavaScript drops .0 when downloading JSON. The server hashed canonical numbers.
        earlier=dict(original,engine=LEGACY_ENGINE)
        legacy_plan=dict(earlier["plan"],config=new_config(earlier["plan"]["config"]))
        earlier["checksum"]=digest([earlier["format"],LEGACY_ENGINE,legacy_plan])
        page.locator("body:not([data-busy])").wait_for(state="attached")
        page.locator("#planFile").set_input_files(dict(name="legacy.json",mimeType="application/json",
                                                   buffer=json.dumps(earlier).encode()))
        show("#confirm[open]")
        assert "新版价格取整" in page.locator("#confirm").inner_text()
        page.locator("#approve").click()
        page.locator('#confirm[open]').wait_for(state='hidden')
        page.locator("body:not([data-busy])").wait_for(state="attached")
        assert runtime.service.db.runs()==[] and runtime.service.db.reports()==[]
        edited=json.loads(plan.read_text(encoding="utf8"))
        edited["plan"]["config"]["gross"]=99
        with page.expect_response(url+"/api/v2/read-plan") as denied:
            page.locator("#planFile").set_input_files(dict(name="invalid.json",mimeType="application/json",
                                                       buffer=json.dumps(edited).encode()))
        assert denied.value.status==400
        show('#notice:has-text("校验不一致")')
        assert page.locator('input[name="gross"]').input_value()=="80"
        click("study")
        page.locator("#log").wait_for(timeout=120000)
        assert "滚动训练" in page.locator("#page").inner_text()
        first=runtime.service.db.report(page.url.rsplit("/",1)[-1])
        assert first["config"]==default_config()
        assert type(first["config"]["capital"]) is float
        assert "<b>示例</b>" in page.locator("h1").inner_text()
        assert "策略贡献" in page.locator("#page").inner_text()
        click("reproduce")
        page.locator("#repro:not([hidden])").wait_for(timeout=120000)
        assert "复现通过" in page.locator("#repro").inner_text()
        click("intrabar")
        show('#intrabarResults:has-text("同步高低点假设")')
        with page.expect_download() as evidence:
            click("saveIntrabar")
        marks=json.loads(evidence.value.path().read_text(encoding="utf8"))
        fingerprint=marks.pop("checksum")
        assert fingerprint==digest(marks) and marks["count"]==720
        assert marks["sealed"] and marks["historyHash"]==first["periodHash"]
        assert marks["hourly"]==marks["strategy"]
        assert marks["stress"]["drawdown"]>=marks["hourly"]["drawdown"]
        if args.screens:
            page.locator("#intrabarPanel").screenshot(path=str(args.screens/"intrabar.png"))
        with page.expect_download() as equity:
            page.locator('a[download][href*="format=equity"]').click()
        assert equity.value.suggested_filename.endswith("equity.csv")
        capture("report")
        click("filter",'[data-kind="fill"]')
        with page.expect_download() as download:
            page.locator('a[download]').last.click()
        assert download.value.suggested_filename.endswith(".csv")
        click("reuse")
        show("#builder")
        page.locator('input[name="n_trend"]').fill('108')
        page.locator('input[name="cooldown"]').fill('24')
        page.locator('input[name="stress"]').uncheck()
        page.locator('input[name="name"]').fill('参数对照')
        click("study")
        show("#against")
        click("contrast")
        show('#comparison:has-text("720 根对齐")')
        assert "策略与预算" in page.locator("#comparison").inner_text()
        assert "持仓止损冷却" in page.locator("#comparison").inner_text()
        capture("comparison")
        page.select_option("#windowLength","7")
        click("windows")
        show('#windowResults:has-text("7 天 × 4 段")')
        assert page.locator("#windowResults tbody tr").count()==8
        with page.expect_download() as evidence:
            click("saveWindows")
        records=json.loads(evidence.value.path().read_text(encoding="utf8"))
        fingerprint=records.pop("checksum")
        assert fingerprint==digest(records) and records["omittedBars"]==48
        assert len(records["summaries"])==2
        if args.screens:
            page.locator("#windowPanel").screenshot(path=str(args.screens/"windows.png"))
        page.set_viewport_size({"width":390,"height":844})
        assert page.evaluate("document.documentElement.scrollWidth-innerWidth")<=1
        click("intrabar")
        show('#intrabarResults:has-text("同步高低点假设")')
        assert page.evaluate("document.documentElement.scrollWidth-innerWidth")<=1
        if args.screens:
            page.locator("#intrabarPanel").screenshot(path=str(args.screens/"mobile-intrabar.png"))
        page.select_option("#windowOther","")
        assert page.locator("#windowResults").inner_text()==""
        click("windows")
        show('#windowResults:has-text("7 天 × 4 段")')
        assert page.locator("#windowResults tbody tr").count()==4
        if args.screens:
            page.locator("#windowPanel").screenshot(path=str(args.screens/"mobile-windows.png"))
        page.set_viewport_size({"width":1536,"height":1000})
        click("reuse")
        show("#builder")
        assert page.locator('input[name="cooldown"]').input_value()=="24"
        click("replay")
        show('[data-action="advance"]')
        click("advance",'[data-count="24"]')
        show("#plot")
        capture("replay")
        click("pause")
        show("#confirm[open]")
        page.locator("#approve").click()
        show('[data-action="resume"]')
        click("resume")
        page.locator("#approve").click()
        page.locator("body:not([data-busy])").wait_for(state="attached")
        show('[data-action="pause"]')
        click("advance",'[data-count="50000"]')
        show('p:has-text("已到回放终点")')
        click("verify")
        show("#proof:not([hidden])")
        assert "校验通过" in page.locator("#proof").inner_text()
        click("compare")
        show('#proof:has-text("逐笔复跑一致")')
        goto("risk",'[data-action="backup"]')
        click("backup")
        show('td:has-text(".zip")')
        capture("risk")
        goto("ai",'[data-action="observe"]')
        assert page.locator('[data-action="observe"]').is_disabled()
        capture("observer")
        # The monitor was never started. Check confirmation and cancellation without any model request.
        previous=(runtime.ai,runtime.openai,runtime.auto)
        try:
            runtime.ai=runtime.openai=runtime.auto=True
            page.reload()
            show("#aiHours")
            page.select_option("#aiHours","6")
            click("aiStart")
            show("#confirm[open]")
            assert "6 次" in page.locator("#explain").inner_text()
            assert runtime.observation_window is None
            page.locator("#approve").click()
            show('[data-action="aiStop"]')
            window=runtime.observation_window
            assert window["through"]-window["next"]==5*HOUR
            click("aiStop")
            show("#aiHours")
            assert runtime.observation_window is None
            assert not any(job["kind"]=="observe" for job in runtime.jobs.values())
        finally:
            runtime.ai,runtime.openai,runtime.auto=previous
            page.reload()
            show('[data-action="observe"]')
        if not args.cache:
            goto("lab","#builder")
            click("paper")
            show("#confirm[open]")
            page.locator("#approve").click()
            show('div.actions span.pill:has-text("前向模拟")')
            goto("risk","#weekly")
            assert "四周前向记录" in page.locator("#weekly").inner_text()
            assert "公开盘口与模拟成交" in page.locator("#depth").inner_text()
            capture("weekly")
            click("halt")
            page.locator("#approve").click()
            show('div.actions span.pill:has-text("已停止")')
            click("archive")
            page.locator("#approve").click()
            show('div.actions span.pill:has-text("已归档")')
        page.set_viewport_size({"width":390,"height":844})
        for name,selector in [("market","#plot"),("lab","#builder"),("books","#log"),("risk","#log"),("ai",".dash")]:
            goto(name,selector)
            capture("mobile-"+name)
        goto("lab","#builder")
        page.locator('a[href="#matrix"]').first.click()
        show('#matrixScope')
        capture("matrix-empty")
        if page.locator('[data-action="sweep"]').is_disabled():
            assert "未覆盖" in page.locator("#matrixScope").inner_text()
        else:
            page.set_viewport_size({"width":1536,"height":1000})
            page.select_option("#matrixCount","9")
            if page.locator('[data-action="sweep"]').is_disabled():
                page.select_option("#matrixCount","1")
            old=len(runtime.service.db.runs()),len(runtime.service.db.reports())
            click("sweep")
            page.locator(".mx-cell").first.wait_for(timeout=240000)
            assert page.locator(".mx-cell").count()==21
            assert old==(len(runtime.service.db.runs()),len(runtime.service.db.reports()))
            click("selectMatrix",'[data-index="8"]')
            show('#matrixDetail h2:has-text("五策略等分")')
            page.locator("#notice").wait_for(state="hidden")
            with page.expect_download() as matrix:
                click("saveMatrix")
            matrix_doc=json.loads(matrix.value.path().read_text(encoding="utf8"))
            checksum=matrix_doc.pop("checksum")
            assert digest(matrix_doc)==checksum
            print("verified matrix",checksum,flush=True)
            latest=matrix_doc["windows"][-1] if "windows" in matrix_doc else matrix_doc
            reference=latest["trials"][8]
            capture("matrix")
            for width in (1180,961,720,390,360,320):
                page.set_viewport_size({"width":width,"height":844})
                assert page.evaluate("document.documentElement.scrollWidth-innerWidth")<=1,width
                if width==390 and args.screens:
                    page.locator(".mx-main").screenshot(path=str(args.screens/"mobile-matrix.png"))
            page.set_viewport_size({"width":390,"height":844})
            page.locator('[data-action="matrixPlan"]').last.click()
            page.locator("#approve").click()
            show('#builder')
            assert page.locator('select[name="hours"]').input_value()=="4"
            assert page.locator('input[name="book"]:checked').count()==5
            assert page.locator('input[name="w_revert"]').input_value()=="16"
            click("study")
            show("#log")
            rebuilt=runtime.service.db.report(page.url.rsplit("/",1)[-1])
            assert rebuilt["config"]==reference["config"]
            assert rebuilt["eventsHash"]==reference["eventsHash"]
            assert rebuilt["samplesHash"]==reference["samplesHash"]
            assert rebuilt["historyHash"]==reference["inputHash"]
            assert rebuilt["hourlyHash"]==latest["periodHash"]
            click("intrabar")
            show('#intrabarResults:has-text("逐小时收盘")')
            with page.expect_download() as detail:
                click("saveIntrabar")
            reviewed=json.loads(detail.value.path().read_text(encoding="utf8"))
            assert all(reviewed[k]==v for k,v in reference["intrabar"].items())
            assert len(runtime.service.db.runs())==old[0]
        assert not errors,errors
        for d in runtime.service.db.runs():
            assert runtime.service.verify(d["id"])["ok"]
        print("studio browser test OK",flush=True)
    except Exception:
        print(page.url,page.locator("body").inner_text()[:520],page.locator("#notice").text_content(),errors,flush=True)
        if args.screens:
            page.screenshot(path=str(args.screens/"failure.png"),full_page=True)
        raise
    finally:
        page.close()


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--channel",default="chrome",help="chrome, msedge or chromium")
    p.add_argument("--screens",type=Path)
    p.add_argument("--cache",type=Path,help="Read-only source directory of public market files")
    args=p.parse_args()
    if args.screens:
        args.screens.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        data=Path(tmp)
        m=Market(data)
        if args.cache:
            m.folder.mkdir(parents=True)
            for name in (*SYMBOLS,"instruments"):
                shutil.copyfile(args.cache/(name+".json"),m.folder/(name+".json"))
        else:
            for s,rows in fixture(1800,boundary()//HOUR-1800).items():
                atomic(m.path(s),rows)
            atomic(m.folder/"instruments.json",dict(ts=now_ms(),rules=DEFAULT_RULES))
        with serve(data) as (url,runtime),sync_playwright() as pw:
            browser=pw.chromium.launch(channel=args.channel,headless=True)
            try:
                legacy_link(browser,url,args)
                check(browser,url,runtime,args)
            finally:
                browser.close()


if __name__=="__main__":
    main()
