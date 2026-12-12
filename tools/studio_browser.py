"""Optional end-to-end browser test. The temporary server uses no external API or persistent accounts."""
import argparse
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
from app.studio.market import HOUR, DEFAULT_RULES, SYMBOLS, atomic, boundary, now_ms, Market
from test_studio_engine import fixture


@contextmanager
def serve(data):
    app=create_app(data)
    app.state.runtime.auto=False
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


def check(browser,url,runtime,args):
    page=browser.new_page(viewport={"width":1536,"height":1000})
    page.set_default_timeout(15000)
    errors=[]
    page.on("pageerror",lambda e:errors.append(str(e)))
    page.on("console",lambda msg: errors.append(msg.text) if msg.type=="error" else None)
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
        click("study")
        page.locator("#log").wait_for(timeout=120000)
        assert "滚动训练" in page.locator("#page").inner_text()
        assert "<b>示例</b>" in page.locator("h1").inner_text()
        assert "策略贡献" in page.locator("#page").inner_text()
        click("reproduce")
        page.locator("#repro:not([hidden])").wait_for(timeout=120000)
        assert "复现通过" in page.locator("#repro").inner_text()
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
                check(browser,url,runtime,args)
            finally:
                browser.close()


if __name__=="__main__":
    main()
