"""Check Studio's dashboard with simulated data and time in a temporary directory."""
import argparse
from datetime import datetime, timezone
from pathlib import Path
import tempfile
from unittest.mock import patch

from playwright.sync_api import sync_playwright, expect
from studio_browser import Market, fixture, boundary, HOUR, atomic, now_ms, DEFAULT_RULES, default_config, serve
from test_studio_engine import single
from app.studio.strategies import CATALOG


def seed(data):
    market=Market(data)
    for symbol,rows in fixture(1800,boundary()//HOUR-1800).items():
        atomic(market.path(symbol),rows)
    atomic(market.folder/"instruments.json",dict(ts=now_ms(),rules=DEFAULT_RULES))


def check(browser,url,runtime,args,software):
    svc=runtime.service
    page=browser.new_page(viewport={"width":1536,"height":960},reduced_motion="reduce")
    page.set_default_timeout(12000)
    errors=[]
    requests=[]
    page.on("pageerror",lambda error:errors.append(error.stack))
    page.on("console",lambda msg:errors.append(msg.text) if msg.type=="error" else None)
    page.on("request",lambda req:requests.append((req.method,req.url)))
    if software:
        page.add_init_script("""const orig=HTMLCanvasElement.prototype.getContext;
        HTMLCanvasElement.prototype.getContext=function(kind,...args){
          return kind.includes("webgl")?null:orig.apply(this,[kind,...args]);
        };""")
    name="compatible" if software else "webgl"
    q=page.locator
    def shot(label,selector=""):
        if not args.screens:
            return
        # Allow ResizeObserver and the reduced-motion draw interval to settle.
        page.evaluate("() => new Promise(done=>setTimeout(()=>requestAnimationFrame(done),120))")
        dest=args.screens/(name+"-"+label+".png")
        if selector:
            q(selector).screenshot(path=dest)
        else:
            page.screenshot(path=dest)
    def wait_deck():
        q("#eqValue span").wait_for()
        q("#deckCanvas" if software else "#halo").wait_for()
    try:
        page.goto(url+"/#market")
        wait_deck()
        expect(q("#deckSource")).to_have_value("account/forward")
        expect(q("#eqKind")).to_have_text("前向模拟权益")
        assert page.evaluate("ASTRA.deckTime(Date.UTC(2026,11,9,22),3600000)")=="09日22时"
        assert not any("/pulse?" in path for _,path in requests)
        q('#deckSource').select_option("account/review")
        expect(q("#eqKind")).to_have_text("历史回放权益")
        doc=svc.detail("review")
        expect(q("#eqValue")).to_have_text(f"{doc['metrics']['final']:,.2f}")
        assert page.evaluate("ASTRA.state.orders.length===0 && ASTRA.state.positions.length===0")
        q("#deckAlign").click()
        expect(q("#deckAlign")).to_have_attribute("aria-pressed","true")
        assert page.evaluate("ASTRA.state.candles.at(-1)[0]+ASTRA.state.step")==doc["state"]["last"]
        assert page.evaluate("ASTRA.state.orders.length")==len(doc["state"]["pending"])>0
        assert page.evaluate("ASTRA.state.positions.length")==1
        assert page.evaluate("ASTRA.state.ticker.last")==doc["state"]["prices"]["BTCUSDT"]
        expect(q("#latTitleCount")).to_have_text(str(doc["metrics"]["sells"]))
        assert page.evaluate("ASTRA.Lattice.landed.reduce((n,v)=>n+v,0)")==doc["metrics"]["sells"]
        shot("aligned")
        q('[data-ledger="orders"]').click()
        expect(q("#deckLedger tbody tr")).to_have_count(len(doc["state"]["pending"]))
        q('[data-ledger="positions"]').click()
        expect(q("#deckLedger tbody tr")).to_have_count(1)
        q('[data-ledger="trades"]').click()
        expect(q("#deckLedger tbody tr")).to_have_count(doc["metrics"]["trades"])
        q("#deckOpen").click()
        q('#page a[href="#cockpit/account/review"]').click()
        wait_deck()
        expect(q("#deckSource")).to_have_value("account/review")
        q("#deckSource").select_option("report/"+args.report)
        expect(q("#eqKind")).to_have_text("历史回测权益")
        expect(q("#graphMeta")).to_contain_text("5 个策略")
        q("#deckNode").select_option("st:trend")
        expect(q("#inspTitle")).to_have_text(CATALOG["trend"]["label"])
        assert page.evaluate("ASTRA.Graph.packets.length")==0
        q("#graph").scroll_into_view_if_needed()
        shot("strategies",".deck-map")
        q("#deckNode").select_option("s:ETHUSDT")
        q("#inspFocus").click()
        expect(q("#skyLabel")).to_contain_text("ETH")
        q("#deckOpen").click()
        q('#page a[href="#cockpit/report/'+args.report+'"]').click()
        wait_deck()
        expect(q("#deckSource")).to_have_value("report/"+args.report)
        q("#focusSel").select_option("SOLUSDT")
        expect(q("#skyLabel")).to_contain_text("SOL")
        expect(q('.watch[data-symbol="SOLUSDT"]')).to_have_attribute("aria-pressed","true")
        q('[data-unit="4"]').click()
        expect(q("#skyLabel")).to_contain_text("4H")
        q('[data-unit="24"]').click()
        expect(q("#skyLabel")).to_contain_text("1D")
        q('[data-style="holo"]').click()
        q("#deckCanvas" if software else "#tower").wait_for()
        q("#deckCam").click()
        q("#deckTrack").click()
        q("#deckParams").click()
        for key in ("ma7","ma25","ma99","boll","orders","sr"):
            b=q('[data-ind="'+key+'"]')
            initial=b.get_attribute("aria-pressed")
            b.click()
            assert initial!=b.get_attribute("aria-pressed")
            b.click()
        q("#deckCam").click()
        q("#deckParams").click()
        q("#deckWide").click()
        expect(q(".hud-tl")).not_to_be_visible()
        page.keyboard.press("Escape")
        expect(q(".hud-tl")).to_be_visible()
        q("#deckReset").click()
        q('[data-style="halo"]').click()
        q("#deckSource").select_option('market')
        expect(q("#eqValue")).to_have_text("—")
        q("#deckToggle").click()
        expect(q("#cockpit")).not_to_be_visible()
        assert page.evaluate("localStorage.getItem('astra.studio.deck')")=="false"
        page.goto(url+"/#market")
        page.reload()
        q("#plot").wait_for()
        expect(q("#cockpit")).not_to_be_visible()
        q("#deckToggle").click()
        expect(q("#cockpit")).to_be_visible()
        assert page.evaluate("localStorage.getItem('astra.studio.deck')")=="true"
        q('#deckSource').select_option("account/review")
        wait_deck()
        for width in (1920,1366,1180,1024,950,941,940,820,720,520,390,360,320):
            page.set_viewport_size({"width":width,"height":844})
            assert page.evaluate("document.documentElement.scrollWidth-innerWidth")<=1,(width,"overflow")
            if width>940:
                gap=page.evaluate("""()=>Math.min(...['l','r'].map(k=>
                    document.querySelector('.hud-b'+k).getBoundingClientRect().top-
                    document.querySelector('.hud-t'+k).getBoundingClientRect().bottom))""")
                assert gap>0,(width,"overlapping HUD",gap)
            if width in (941,390,320):
                page.evaluate("scrollTo(0,0)")
                shot(str(width))
        page.set_viewport_size({"width":1366,"height":900})
        with patch.object(svc.market.feed,"get",side_effect=mock_reader):
            q('[data-unit="minute"]').click()
            expect(q("#skyLabel")).to_contain_text("1min")
            expect(q("#pulseMeta")).to_contain_text("公开盘口")
            assert page.evaluate("ASTRA.state.candles.length")==199
            assert not page.evaluate("ASTRA.state.orders.length")
            q('[data-unit="1"]').click()
            expect(q("#skyLabel")).to_contain_text("1H")
        with patch.object(svc.market.feed,"get",side_effect=TimeoutError):
            q("#focusSel").select_option("ETHUSDT")
            expect(q("#skyLabel")).to_contain_text("ETH")
            q('[data-unit="minute"]').click()
            expect(q("#deckNote")).to_contain_text("分钟行情暂不可用")
            expect(q("#skyLabel")).to_contain_text("1H")
        q('a[href="#lab"]').first.click()
        q("#builder").wait_for()
        assert page.evaluate("document.getElementById('cockpit').hidden")
        assert all(method=="GET" and path.startswith(url+"/") and "/js/demo.js" not in path and
                   "/js/feed.js" not in path for method,path in requests),requests
        assert svc.detail("review")["revision"]==doc["revision"]
        assert not errors,errors[:3]
        print(name,"cockpit OK",len(requests),"read-only requests",flush=True)
    except Exception:
        print("cockpit errors",errors[:3],flush=True)
        shot("failure")
        raise
    finally:
        page.close()


def mock_reader(name,**kwargs):
    now=now_ms()
    if name=="orderbook":
        return dict(ts=now,a=[["101","2"]],b=[["99","3"]])
    assert name=="candles" and kwargs["interval"]=="1m"
    end=(now-2000)//60_000*60_000
    return [[end-i*60_000,99,101,98,100,10] for i in range(200)]


def check_empty(browser):
    with tempfile.TemporaryDirectory() as tmp,serve(Path(tmp)) as (url,runtime):
        page=browser.new_page(viewport={"width":390,"height":844},reduced_motion="reduce")
        errors=[]
        page.on("pageerror",lambda error:errors.append(error.stack))
        try:
            page.goto(url+"/#market")
            expect(page.locator("#stageWait")).to_contain_text("暂无可显示")
            expect(page.locator("#eqValue")).to_have_text("—")
            expect(page.locator("#lastPx")).to_have_text("—")
            expect(page.locator("#deckSource")).to_have_value("market")
            expect(page.locator("#page")).to_contain_text("同步近 90 天")
            page.locator("#stageWait a").click()
            expect(page.locator("#cockpit")).not_to_be_visible()
            assert not runtime.service.listing()
            assert not errors,errors
            print("empty cockpit OK",flush=True)
        finally:
            page.close()


def check_quotes(browser,url,runtime):
    """Advance a browser clock and a mock exchange independently of the historical book."""
    page=browser.new_page(viewport={"width":1366,"height":900},reduced_motion="reduce")
    q=page.locator
    errors=[]
    calls=[]
    page.on("pageerror",lambda error:errors.append(error.stack))
    base=now_ms()//1000*1000
    tick=dict(status="ok",source="ws",ts=base,last=48019.35,change=.014)
    def snapshot(symbol):
        calls.append(symbol)
        return dict(symbol=symbol,**tick)
    def advance(ms):
        page.clock.fast_forward(ms)
    try:
        page.clock.install(time=datetime.fromtimestamp(base/1000-60,timezone.utc))
        page.clock.pause_at(datetime.fromtimestamp(base/1000,timezone.utc))
        with patch.object(runtime.quotes,"snapshot",side_effect=snapshot):
            page.goto(url+"/#market")
            expect(q("#quoteState")).to_have_attribute("data-feed","ws")
            expect(q("#lastPx")).to_have_text("48,019.35")
            expect(q("#marketPrice")).to_have_text("48,019.35")
            before=page.evaluate("JSON.stringify(ASTRA.state.candles)")
            tick.update(ts=base+1000,last=48021.25)
            advance(999)
            assert len(calls)==1,calls
            advance(1)
            expect(q("#lastPx")).to_have_text("48,021.25")
            assert len(calls)==2 and page.evaluate("ASTRA.state.ticker.last")==48021.25
            assert page.evaluate("JSON.stringify(ASTRA.state.candles)")==before
            # Same price and new time, then a delayed packet and an outage.
            tick.update(ts=base+2000)
            advance(1000)
            expect(q("#quoteTime")).to_have_text(datetime.fromtimestamp(base/1000+2,timezone.utc).strftime("%H:%M:%S UTC"))
            tick.update(ts=base,last=1)
            with page.expect_response("**/quote?*"):
                advance(1000)
            expect(q("#lastPx")).to_have_text("48,021.25")
            tick.clear()
            tick.update(status="stale")
            advance(4200)
            expect(q("#quoteState")).to_have_attribute("data-feed","stale")
            assert page.evaluate("!ASTRA.state.live && ASTRA.state.ticker.last===ASTRA.state.candles.at(-1)[4]")
            tick.update(status="ok",source="rest",ts=base+8000,last=48023.60,change=-.003)
            advance(1000)
            expect(q("#quoteState")).to_have_attribute("data-feed","rest")
            expect(q("#marketPrice")).to_have_text("48,023.60")
            # Pinning an account suppresses the quote interval until the user returns.
            q("#deckAlign").dispatch_event("click")
            expect(q("#deckAlign")).to_have_attribute("aria-pressed","true")
            expect(q("#quoteState")).to_have_text("账本收盘")
            n=len(calls)
            advance(5000)
            assert len(calls)==n and page.evaluate("!ASTRA.state.live")
            tick.update(source="ws",ts=base+13200,last=48024.65)
            q("#deckAlign").dispatch_event("click")
            expect(q("#lastPx")).to_have_text("48,024.65")
            page.evaluate("""() => {
              Object.defineProperty(document,'hidden',{configurable:true,value:true});
              document.dispatchEvent(new Event('visibilitychange'));
            }""")
            n=len(calls)
            advance(10000)
            assert len(calls)==n
            tick.update(ts=base+23200,last=48028.75)
            page.evaluate("() => { delete document.hidden; document.dispatchEvent(new Event('visibilitychange')); }")
            expect(q("#lastPx")).to_have_text("48,028.75")
            assert not errors,errors
            print("quotes clock, stale, fallback, ledger, visibility OK",flush=True)
    finally:
        page.close()


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--channel",default="chrome")
    parser.add_argument("--screens",type=Path)
    args=parser.parse_args()
    if args.screens:
        args.screens.mkdir(exist_ok=True,parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        data=Path(tmp)
        seed(data)
        with serve(data) as (url,runtime),sync_playwright() as pw:
            svc=runtime.service
            svc.create("replay",single(),key="review")
            svc.advance("review",120,1)
            svc.create("paper",single(),key="forward")
            c=default_config()
            c["books"]=[dict(id=k,weight=16,window=spec["window"],symbol="BTCUSDT") for k,spec in CATALOG.items()]
            args.report=svc.study(c,"五策略 <b>测试</b>")
            browser=pw.chromium.launch(channel=args.channel,headless=True,args=["--enable-unsafe-swiftshader"])
            try:
                check_empty(browser)
                check_quotes(browser,url,runtime)
                for software in (False,True):
                    runtime._pulse_cache.clear()
                    check(browser,url,runtime,args,software)
            finally:
                browser.close()


if __name__=="__main__":
    main()
