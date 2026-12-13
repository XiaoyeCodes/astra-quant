"""Inspect, reconcile or rehearse paper instructions in Bitget UTA DEMO only."""
import argparse
import json
from pathlib import Path
import os
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"bridge"))
from app.studio.service import Service
from app.studio.demo import preview, Rehearsal, DemoREST, overview
from app.studio.demo_follow import ReaderMarket, plan_follow, check_demo, reconcile_demo, follow_demo


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data",type=Path,default=Path(os.environ.get("ASTRA_DATA") or ROOT/"data"))
    s=p.add_subparsers(dest="cmd",required=True)
    s.add_parser("list",help="offline, inspect past rehearsals")
    s.add_parser("paper-accounts",help="offline, find local paper run IDs")
    a=s.add_parser("plan-follow",help="offline, preview a bounded demo session")
    a.add_argument("run")
    a.add_argument("--minutes",type=int,default=120)
    a.add_argument("--orders",type=int,default=3)
    a.add_argument("--cap",default="10")
    a.add_argument("--budget",default="30")
    a=s.add_parser("check-demo",help="GET only, inspect remote demo readiness")
    a.add_argument("run")
    s.add_parser("reconcile-demo",help="GET only, update unresolved local demo receipts")
    a=s.add_parser("follow-demo",help="use an explicit plan-follow token for a bounded demo run")
    a.add_argument("run")
    a.add_argument("--confirm",required=True)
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
    service=Service(args.data,market=ReaderMarket(args.data))
    if args.cmd=="preview":
        result=preview(service,args.run,args.order,args.cap)
    elif args.cmd=="list":
        result=overview(service.db)
    elif args.cmd=="paper-accounts":
        result=[r for r in service.listing() if r["mode"]=="paper" and not r["archived"]]
    elif args.cmd=="plan-follow":
        result=plan_follow(service,args.run,minutes=args.minutes,orders=args.orders,
                           cap=args.cap,budget=args.budget)
    else:
        broker=Rehearsal(service,DemoREST.configured())
        if args.cmd=="follow-demo":
            result=follow_demo(broker,args.run,args.confirm,
                               lambda event:print(json.dumps(event,ensure_ascii=False),flush=True))
        elif args.cmd=="check-demo":
            result=check_demo(broker,args.run)
        elif args.cmd=="reconcile-demo":
            result=reconcile_demo(broker)
        elif args.cmd=="send-demo":
            result=broker.submit(args.run,args.order,args.cap,args.confirm)
        elif args.cmd=="query-demo":
            result=broker.reconcile(args.client)
        elif args.cmd=="cancel-demo":
            result=broker.cancel(args.client,args.confirm)
        else:
            raise ValueError("未知操作")
        result.pop("account",None)
    print(json.dumps(result,ensure_ascii=False,indent=2))
    if args.cmd=="reconcile-demo" and not result["clear"]:
        raise SystemExit(2)


if __name__=="__main__":
    try:
        main()
    except (ValueError,OSError) as exc:
        print(f"ASTRA Demo · {exc}",file=sys.stderr)
        raise SystemExit(1)
    except KeyboardInterrupt:
        print("已停止本地演练。中断不会撤销已发送的模拟委托，请使用 reconcile-demo 核对。",file=sys.stderr)
        raise SystemExit(130)
