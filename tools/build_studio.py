"""Build an offline Windows x64 release from a strict allowlist. Never copy a user's database."""
from __future__ import annotations

import argparse
from datetime import datetime,timezone
from hashlib import sha256
import io
import json
from pathlib import Path,PurePosixPath
import shutil
import sys
import tempfile
from zipfile import ZipFile,ZIP_DEFLATED

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"bridge"))
from app.studio.market import HOUR,Market,SYMBOLS,atomic,digest,now_ms
from app.studio.service import Service
from app.studio.engine import ENGINE
from app.studio.backup import check_database


# python.org/downloads/release/python-31411/ Windows embeddable package x64
PYTHON={"python-3.14.11-embed-amd64.zip":"52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964"}
# SHA-256 verified against the corresponding PyPI project JSON on 2026-12-12.
WHEELS={
    "anyio-4.16.0-py3-none-any.whl": "c66ae634e0b8228396b801741beb3294326d4b6102f7bba4041c0dfb58c29026",
    "click-8.5.1-py3-none-any.whl": "8bb5376d2006950386f8c6427613334a2acadc5f559cb80e638d00b4df957e37",
    "h11-0.16.0-py3-none-any.whl": "63cf8bbe7522de3bf65932fda1d9c2772064ffb3dae62d55932da54b31cb6c86",
    "idna-3.22-py3-none-any.whl": "31a31af1332d71003834bba75d6ace36b5c68932a27e803d745d3fb0e78988e4",
    "starlette-1.9.0-py3-none-any.whl": "fd3f159936e882d06c1108f84688f7cda2cf85fc6a592a50edbd175e882c2ddc",
    "typing_extensions-4.16.0-py3-none-any.whl": "481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8",
    "uvicorn-0.56.0-py3-none-any.whl": "978b4f27e7959078085df9213cc290aa1e3eb03de47dbee9dc3522dbd861827d",
    "websockets-16.0-py3-none-any.whl": "1637db62fad1dc833276dded54215f2c7fa46912301a24bd94d45d46a011ceec"
}
SOURCE=[
    "web/js/pilot.js","web/css/pilot.css",
    "tools/studio_guard.py","start-guard.bat","stop-guard.bat","web/js/automation.js","web/css/automation.css",
    "start-studio.bat","stop-studio.bat","install-studio.bat","tools/studio.py",
    "tools/studio_demo.py","tools/studio_validate.py","tools/studio_forward.py","tools/studio_load.py","tools/studio_soak.py",
    "tools/studio_verify_forward.py","tools/studio_matrix.py","tools/studio_accounting.py",
    "tools/studio_price_check.py",
    "bridge/requirements-studio.txt","web/studio.html","web/js/studio.js","web/js/studio-plots.js","web/js/studio-quotes.js",
    "web/css/astra.svg","web/css/studio.css","web/fonts/InstrumentSerif-Regular.ttf",
    "web/css/cockpit.css","web/vendor/three.min.js","web/vendor/three.LICENSE.txt",
    *("web/js/"+s+".js" for s in ("util","indicators","halo","tower","lattice","pulse",
                                  "graph","cockpit-model","cockpit-canvas","cockpit")),
    "web/fonts/JetBrainsMono-wght.ttf","web/fonts/OFL-InstrumentSerif.txt","web/fonts/OFL-JetBrainsMono.txt",
    *("bridge/app/"+s+".py" for s in ("__init__","config","llm","regime","security")),
    *("bridge/app/studio/"+s+".py" for s in ("__init__","advisory","api","backup","demo","engine",
                                             "automation","btc_guard","discovery","demo_follow","pilot","pilot_fill","pilot_model",
                                             "depth","execution","instance","intrabar","ledger","market","matrix","metrics",
                                             "openai_advisor","quotes","replay","research","service","strategies")),
]
DOCS=["docs/ARCHITECTURE_V2.md","docs/STUDIO.md","docs/PILOT.md","docs/VALIDATION_V2.md","docs/STUDIO_PROMPT.md",
      "docs/LIVE_CHECKLIST.md","docs/AUTOMATION.md","docs/DISCOVERY.md","docs/DEMO.md","docs/GUARD.md"]


def checksum(path):
    return sha256(path.read_bytes()).hexdigest()


def embed(root,cache,files,wheel=False):
    for filename,expected in files.items():
        data=(cache/filename).read_bytes()
        if sha256(data).hexdigest()!=expected:
            raise ValueError("安装包校验失败 "+filename)
        with ZipFile(io.BytesIO(data)) as z:
            if not any("license" in s.lower() for s in z.namelist()):
                raise ValueError("缺少许可证 "+filename)
            for item in z.infolist():
                p=PurePosixPath(item.filename)
                if (p.is_absolute() or ".." in p.parts or "\\" in item.filename or ":" in item.filename
                        or (item.external_attr>>16)&0o170000==0o120000):
                    raise ValueError("安装包路径不合规")
                if item.is_dir():
                    continue
                if wheel and (p.suffix.lower() in (".dll",".pyd",".exe",".pth") or ".data/" in item.filename):
                    raise ValueError("只接受指定纯 Python 依赖")
                dest=root/p
                dest.parent.mkdir(parents=True,exist_ok=True)
                with dest.open("xb") as fp:
                    fp.write(z.read(item))


def seed(source,root,days,full,study_end=None):
    """Copy validated public OHLCV only. Study identifiers and ledgers are created from scratch."""
    if (Path(root)/"studio").exists():
        raise ValueError("拒绝覆盖任何既有工作台目录")
    before=Market(source)
    market=Market(root)
    rules=before.instruments()
    if not rules["ts"]:
        raise ValueError("需要已经核实的交易规则快照")
    series={s:before.read(s) for s in SYMBOLS}
    if any(not rows for rows in series.values()):
        raise ValueError("公开缓存为空")
    market.publish(series,rules)
    series=market.data(SYMBOLS)
    times=series[SYMBOLS[0]]
    last=times[-1].t+HOUR
    end=last if study_end is None else study_end
    if type(end) is not int or end%HOUR or end>last:
        raise ValueError("研究截止时间须为缓存范围内的完整小时")
    available=(end-times[0].t)//(24*HOUR)
    if available<days+10:
        raise ValueError("公开缓存不足，请先执行 sync")
    service=Service(root,market)
    keys=[]
    if full:
        keys.append(service.study({},"长区间 · 默认保护线与停机",None,end,False))
        solo={"books":[dict(id="grid",weight=80,window=72,symbol=SYMBOLS[0])]}
        keys.append(service.study(solo,f"{days} 天 · BTC 分层仓位对照",end-days*24*HOUR,end,False))
    keys.append(service.study({},f"{days} 天 · 三策略稳健性",end-days*24*HOUR,end,True))
    for key in keys:
        if not service.reproduce(key)["passed"]:
            raise RuntimeError("预置报告未通过复核")
    if service.db.runs() or service.db.notes():
        raise RuntimeError("交付数据含有非公开账户或日志")
    check_database(service.db.path)
    with service.db.transaction() as conn:
        for table in ("runs","events","samples","forecasts","demo_log","notes","journal","depth_samples"):
            if conn.execute("SELECT COUNT(*) FROM "+table).fetchone()[0]:
                raise RuntimeError("临时发行账本应为空")
    return dict(end=last,studyEnd=end,count=len(times),hash=digest(series),reports=keys)


def build(a):
    if a.out.exists():
        raise ValueError("输出已存在，不能覆盖")
    a.out.parent.mkdir(exist_ok=True,parents=True)
    with tempfile.TemporaryDirectory(prefix="astra-release-") as tmp:
        root=Path(tmp)/"ASTRA-Studio"
        runtime=root/"runtime"
        embed(runtime,a.downloads,PYTHON)
        embed(runtime/"Lib"/"site-packages",a.downloads/"studio-wheels",WHEELS,wheel=True)
        # The official redistributable supports an isolated import path without pip or a system Python.
        (runtime/"python314._pth").write_bytes(b"python314.zip\r\n.\r\nLib/site-packages\r\n../bridge\r\n")
        for item in SOURCE+([] if a.smoke else DOCS):
            path=ROOT/item
            if path.is_symlink() or not path.resolve().is_relative_to(ROOT):
                raise ValueError(item)
            dest=root/item
            dest.parent.mkdir(parents=True,exist_ok=True)
            if item.endswith(".bat"):
                dest.write_bytes(path.read_text(encoding="utf-8").replace("\n","\r\n").encode("ascii"))
            else:
                shutil.copyfile(path,dest)
        history=seed(a.data,root/"data",a.days,not a.smoke,a.study_end)
        stamp=datetime.fromtimestamp(history["end"]/1000,timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        anchor=datetime.fromtimestamp(history["studyEnd"]/1000,timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        (root/"快速开始.txt").write_text(
            "ASTRA 星枢 2.1.0  /  自动化工作台  /  Windows x64\r\n\r\n"
            "请把整个压缩包解压到可写目录，再双击 start-studio.bat。\r\n"
            "浏览器会打开本机地址，默认端口 8090。如端口已占用，请查看启动窗口中的实际地址。\r\n"
            "退出请双击 stop-studio.bat。关闭浏览器不会停止服务。\r\n\r\n"
            "持续模拟请使用 start-guard.bat，退出使用 stop-guard.bat。不要同时启动两个版本。\r\n"
            "在自动化页同步行情、创建前向账户、开启每日研究。默认无付费模型调用。\r\n"
            "完整设置、过夜运行和风险限制请看 docs/AUTOMATION.md。\r\n\r\n"
            "市场总览默认打开时间光环，可切换全息 K 线台或右上角的常规视图。\r\n"
            "联网时现价每秒刷新，UTC 时间来自交易所。对齐账本时固定显示历史收盘价。\r\n"
            "支持拖动、点击后滚轮缩放、双击复位。1 分钟视图需要联网，仅展示公开行情。\r\n"
            "左下方选择回测或模拟账户。切换视图不会启动策略，撮合引擎保持 2.0.1。\r\n\r\n"
            f"内含 BTC、ETH、SOL 现货公开行情，截至 {stamp}。历史研究可离线使用。\r\n"
            f"研究页有固定至 {anchor} 的示例报告。历史回放可逐步查看成交与退出。\r\n"
            "前向模拟需先同步行情。默认组合五年测试亏损且早期停机，详情见 docs/VALIDATION_V2.md。\r\n"
            "默认没有运行中的账户。工作台不能下真实订单。历史与模拟结果不保证未来收益。\r\n"
            "升级前在风险与日志中创建备份。不要把新版本直接解压到已使用的目录。\r\n"
            "操作与恢复见 docs/STUDIO.md。第三方运行库和字体许可随对应文件保留。\r\n",encoding="utf-8-sig",newline="")
        paths={}
        for f in sorted(root.rglob("*")):
            if not f.is_file():
                continue
            name=f.relative_to(root).as_posix()
            if name.startswith("data/") and name not in {"data/studio/astra.sqlite3",
                    "data/studio/market/instruments.json","data/studio/market/checksums.json",
                    *(f"data/studio/market/{s}.json" for s in SYMBOLS)}:
                raise ValueError("禁止附带其他数据文件 "+name)
            if name.endswith((".log",".env",".pyc")) or "__pycache__" in name:
                raise ValueError("不允许的发行内容 "+name)
            paths[name]=checksum(f)
        manifest=dict(created=now_ms(),platform="Windows x64",ui="2.1.0",engine=ENGINE,runtime=PYTHON,wheels=WHEELS,history=history,files=paths)
        atomic(root/"manifest.json",manifest)
        release=Path(tmp)/"studio.zip"
        with ZipFile(release,"x",ZIP_DEFLATED,compresslevel=6) as z:
            for name in [*paths,"manifest.json"]:
                z.write(root/name,"ASTRA-Studio/"+name)
        with ZipFile(release) as z:
            if z.testzip():
                raise ValueError("发行包校验失败")
        with a.out.open("xb") as fp,release.open("rb") as src:
            shutil.copyfileobj(src,fp)
        print(len(paths),"files",a.out.stat().st_size,"bytes",checksum(a.out))
        print(json.dumps(history))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--downloads",required=True,type=Path,help="verified Python zip and studio-wheels/ directory")
    p.add_argument("--data",type=Path,default=ROOT/"data")
    p.add_argument("--days",type=int,default=180)
    p.add_argument("--study-end",type=int,help="Freeze example studies at a UTC hour (Unix milliseconds)")
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--smoke",action="store_true")
    build(p.parse_args())
