"""Windows acceptance for the actual portable zip. Never touches the development database."""
from __future__ import annotations

import argparse
from hashlib import sha256
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import tempfile
import time
from zipfile import ZipFile


def verify_export(doc):
    checksum=doc.pop("checksum")
    data=json.dumps(doc,allow_nan=False,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()
    if sha256(data).hexdigest()!=checksum:
        raise AssertionError("export checksum mismatch")


def check(archive,screen):
    with tempfile.TemporaryDirectory(prefix="astra 解压验收 ") as temp:
        root=Path(temp)/"ASTRA-Studio"
        with ZipFile(archive) as z:
            for n in z.namelist():
                if not n.startswith("ASTRA-Studio/") or ".." in PurePosixPath(n).parts or ":" in n or "\\" in n:
                    raise ValueError("Invalid member")
            z.extractall(temp)
        manifest=json.loads((root/"manifest.json").read_text(encoding="utf-8"))
        files={p.relative_to(root).as_posix():sha256(p.read_bytes()).hexdigest()
               for p in root.rglob("*") if p.is_file() and p.name!="manifest.json"}
        assert manifest["files"]==files
        # Remove Python from PATH. Use neither the developer's site packages nor their shell variables.
        env={k:os.environ[k] for k in ("SYSTEMROOT","WINDIR","COMSPEC","TEMP","TMP","USERPROFILE",
              "APPDATA","LOCALAPPDATA","PROGRAMDATA","PATHEXT") if k in os.environ}
        env["PATH"]=env["SYSTEMROOT"]+"\\System32;"+env["SYSTEMROOT"]
        env["ASTRA_ENABLE_AI"]="0"
        flags=subprocess.CREATE_NO_WINDOW
        python=root/"runtime"/"python.exe"
        def call(cmd,s=30):
            proc=subprocess.run(cmd,env=env,cwd=root,capture_output=True,timeout=s,
                                creationflags=flags,encoding="utf-8",errors="replace")
            if proc.returncode:
                raise RuntimeError(proc.stdout+proc.stderr)
            print(proc.stdout.strip()[:250],flush=True)
        call([str(python),"-B","-c","import sys,uvicorn,starlette,websockets,app.studio.api;print(sys.version,uvicorn.__version__,starlette.__version__,websockets.__version__)"])
        for script in sorted((root/"tools").glob("studio*.py")):
            call([str(python),"-B",str(script),"--help"])
        call([str(python),"-B","tools/studio.py","verify","--deep"],240)
        cmd=[str(root/"start-studio.bat"),"--headless"]
        process=subprocess.Popen(cmd,env=env,cwd=root,stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE,stderr=subprocess.STDOUT,creationflags=flags)
        owner=root/"data"/"studio"/"owner.json"
        try:
            for _ in range(300):
                if owner.exists() or process.poll() is not None:
                    break
                time.sleep(.1)
            if not owner.exists():
                message=process.stdout.read().decode("utf-8","replace") if process.poll() is not None else ""
                raise RuntimeError("portable server failed "+message)
            session=json.loads(owner.read_text(encoding="utf-8"))
            if "engine" in manifest:
                assert session["engine"]==manifest["engine"]
            port=session["port"]
            def api(path,body=None):
                httpc=http.client.HTTPConnection("127.0.0.1",port,timeout=35)
                try:
                    httpc.request("POST" if body is not None else "GET","/api/v2/"+path,
                                  json.dumps(body) if body is not None else None,{"Content-Type":"application/json"})
                    response=httpc.getresponse()
                    raw=response.read()
                    assert response.status==200,raw[:250]
                    return json.loads(raw)
                finally:
                    httpc.close()
            status=api("status")
            assert not status["live"] and not status["runs"] and not status["aiEnabled"] and not status["demo"]
            assert not status["quarantine"]
            assert api("health")["instance"]==session["id"]
            assert set(x["id"] for x in status["reports"])==set(manifest["history"]["reports"])
            assert len(api("chart?symbol=BTCUSDT&hours=1&n=80")["rows"])==80
            if screen:
                from playwright.sync_api import sync_playwright
                screen.mkdir(parents=True,exist_ok=True)
                with sync_playwright() as pw:
                    browser=pw.chromium.launch(channel="chrome",headless=True)
                    page=browser.new_page(viewport={"width":1560,"height":1020})
                    errors=[]
                    page.on("pageerror",lambda e:errors.append(str(e)))
                    page.on("request",lambda r:errors.append(r.url) if not r.url.startswith(session["url"]) else None)
                    page.goto(session["url"])
                    page.locator("#plot").wait_for()
                    page.evaluate("document.fonts.ready")
                    page.screenshot(path=screen/"portable-market.png")
                    page.locator("nav a[href='#lab']").click()
                    page.locator("#builder").wait_for()
                    page.screenshot(path=screen/"portable-lab.png")
                    page.locator(".history a").first.click()
                    page.locator("#plot").wait_for()
                    page.screenshot(path=screen/"portable-report.png")
                    if len(status["reports"])>1:
                        chart=api("report?id="+status["reports"][0]["id"])
                        assert max(r["dd"] for r in chart["curve"])==chart["metrics"]["maxDD"]
                        if chart["beforeFlat"]:
                            page.locator('[data-scope="active"]').click()
                            assert "显示截至" in page.locator("#windowNote").inner_text()
                            assert chart["beforeFlat"][-1]["ts"]==chart["metrics"]["flatAt"]
                        page.locator('[data-action="toggleBM"]').click()
                        assert "基准" not in page.locator("#readout").inner_text()
                        page.screenshot(path=screen/"portable-focus.png")
                        if chart["beforeFlat"]:
                            page.locator('[data-scope="all"]').click()
                        page.locator('[data-action="toggleBM"]').click()
                        page.locator('[data-action="contrast"]').click()
                        page.locator('#comparison:has-text("根对齐")').wait_for()
                        page.locator("#benchmarks").screenshot(path=screen/"portable-comparison.png")
                        if chart["metrics"]["bars"]>=1440:
                            page.select_option("#windowLength","30")
                            page.locator('[data-action="windows"]').click()
                            page.locator('#windowResults tbody').wait_for(timeout=120000)
                            page.locator("#windowPanel").screenshot(path=screen/"portable-windows.png")
                            with page.expect_download() as exported:
                                page.locator('[data-action="saveWindows"]').click()
                            doc=json.loads(exported.value.path().read_text(encoding="utf-8"))
                            verify_export(doc)
                            assert len(doc["summaries"])==2 and doc["end"]==chart["end"]
                        page.get_by_role("button",name="复制参数",exact=True).click()
                        with page.expect_download() as saved:
                            page.locator('[data-action="savePlan"]').click()
                        plan=saved.value.path()
                        page.locator('[data-action="reset"]').click()
                        page.locator("#planFile").set_input_files(plan)
                        page.locator("#approve").click()
                        page.locator('input[name="stress"]:checked').wait_for()
                        page.locator('input[name="stress"]').uncheck()
                        page.locator('input[name="name"]').fill("固定区间参数往返验收")
                        page.locator('[data-action="study"]').click()
                        page.locator("#log").wait_for(timeout=120000)
                        copy=api("report?id="+page.url.rsplit("/",1)[-1])
                        assert copy["id"]!=chart["id"]
                        for field in ("config","settingsHash","eventsHash","periodHash","historyHash",
                                      "comparisonGroup","metrics","curve","samplesHash"):
                            assert copy[field]==chart[field],field
                        assert page.locator(f'#against option[value="{chart["id"]}"]').count()==1
                        print("browser reused preset: hashes, events and equity all equal",flush=True)
                        page.locator('[data-action="intrabar"]').click()
                        page.locator('#intrabarResults tbody').wait_for(timeout=120000)
                        with page.expect_download() as detail:
                            page.locator('[data-action="saveIntrabar"]').click()
                        checked=json.loads(detail.value.path().read_bytes())
                        verify_export(checked)
                        assert checked["strategy"]["drawdown"]==copy["metrics"]["maxDD"]
                        assert checked["historyHash"]==copy["periodHash"] and checked["sealed"]
                        page.locator("nav a[href='#lab']").click()
                        page.locator("a[href='#matrix']").first.click()
                        page.locator("#matrixCount").wait_for()
                        page.select_option("#matrixCount","9")
                        if page.locator('[data-action="sweep"]').is_enabled():
                            page.locator('[data-action="sweep"]').click()
                            page.locator(".mx-cell").first.wait_for(timeout=300000)
                            assert page.locator(".mx-cell").count()==21
                            with page.expect_download() as exported:
                                page.locator('[data-action="saveMatrix"]').click()
                            studies=json.loads(exported.value.path().read_bytes())
                            tag=studies["checksum"]
                            verify_export(studies)
                            assert studies["count"]==9 and len(studies["summaries"])==21
                            for window in studies["windows"]:
                                verify_export(window)
                                assert len(window["trials"])==21 and all(
                                    t["prefixPassed"] and t["reconciled"] for t in window["trials"])
                            assert not api("status")["runs"]
                            print("portable: verified 189 cases",tag,flush=True)
                            page.locator("#notice").wait_for(state="hidden")
                            page.locator(".mx-layout").screenshot(path=screen/"portable-matrix.png")
                    browser.close()
                    assert not errors,errors
            for study in status["reports"]:
                key=study["id"]
                job=api("reproduce",{"id":key})["job"]
                deadline=time.monotonic()+240
                while True:
                    d=api("job?id="+job)
                    if d["state"]!="running":
                        break
                    assert time.monotonic()<deadline
                    time.sleep(.3)
                assert d["state"]=="done" and d["value"]["passed"],d
                print("verified study",key,d["value"]["bars"],flush=True)
            run="smoke"
            end=status["market"]["BTCUSDT"]["end"]
            api("create",dict(id=run,mode="replay",config={},start=end-24*30*3600_000))
            assert api("control",dict(id=run,action="advance",revision=1,count=720))["steps"]==720
            assert api("verify?id="+run)["ok"]
            job=api("compare",{"id":run})["job"]
            for _ in range(180):
                proof=api("job?id="+job)
                if proof["state"]!="running":
                    break
                time.sleep(.25)
            assert proof["state"]=="done" and proof["value"]["bars"]==720 and proof["value"]["passed"],proof
        finally:
            if owner.exists():
                call([str(root/"stop-studio.bat")],85)
            try:
                process.wait(timeout=10)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
                process.stdout.close()
        assert process.returncode==0 and not owner.exists()
        print("Windows portable zip startup, studies, replay, reconciliation & shutdown OK",flush=True)


if __name__=="__main__":
    cli=argparse.ArgumentParser()
    cli.add_argument("archive",type=Path)
    cli.add_argument("--screens",type=Path)
    a=cli.parse_args()
    check(a.archive,a.screens)
