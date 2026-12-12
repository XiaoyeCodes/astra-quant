"""Inspect or individually rehearse an existing paper instruction in Bitget UTA DEMO only."""
import argparse
import json
from pathlib import Path
import os
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"bridge"))
from app.studio.service import Service
from app.studio.demo import preview, Rehearsal, DemoREST, overview


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data",type=Path,default=Path(os.environ.get("ASTRA_DATA") or ROOT/"data"))
    s=p.add_subparsers(dest="cmd",required=True)
    s.add_parser("list",help="offline, inspect past rehearsals")
    for name in ("preview","send-demo"):
        a=s.add_parser(name)
        a.add_argument("run")
        a.add_argument("order")
        a.add_argument("--cap",default="10")
        if name=="send-demo":
            a.add_argument("--confirm",required=True)
    a=s.add_parser("query-demo")
    a.add_argument("client")
    a=s.add_parser("cancel-demo")
    a.add_argument("client")
    a.add_argument("--confirm",required=True)
    args=p.parse_args()
    if not (args.data/"studio"/"astra.sqlite3").is_file():
        raise ValueError("未找到工作台数据库")
    service=Service(args.data)
    if args.cmd=="preview":
        result=preview(service,args.run,args.order,args.cap)
    elif args.cmd=="list":
        result=overview(service.db)
    else:
        broker=Rehearsal(service,DemoREST.configured())
        if args.cmd=="send-demo":
            result=broker.submit(args.run,args.order,args.cap,args.confirm)
        elif args.cmd=="query-demo":
            result=broker.reconcile(args.client)
        elif args.cmd=="cancel-demo":
            result=broker.cancel(args.client,args.confirm)
        else:
            raise ValueError("未知操作")
        result.pop("account",None)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=="__main__":
    try:
        main()
    except (ValueError,OSError) as exc:
        print(f"ASTRA Demo · {exc}",file=sys.stderr)
        raise SystemExit(1)
