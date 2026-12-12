"""Reprice a fixed grid of spot studies at hourly closes. Offline, no account writes."""
from __future__ import annotations

import argparse
from datetime import datetime,timezone
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"bridge"))
from app.studio.instance import Lease
from app.studio.market import Market, atomic
from app.studio.matrix import sweep


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data",type=Path,default=ROOT/"data")
    parser.add_argument("--days",type=int,default=180)
    parser.add_argument("--windows",type=int,default=1,help="disjoint calendar periods ending at --end")
    parser.add_argument("--end",type=int,help="UTC midnight, Unix milliseconds, exclusive")
    parser.add_argument("--out",type=Path,required=True)
    args=parser.parse_args()
    if args.out.exists():
        raise ValueError("请选择新的输出路径")
    with Lease(args.data):
        result=sweep(Market(args.data),args.end,args.days,args.windows,True)
    atomic(args.out,result)
    print("UTC",*[datetime.fromtimestamp(result[k]/1000,timezone.utc).isoformat() for k in ("start","end")])
    print(len(result.get("trials") or result["summaries"])*args.windows,"cases",result["checksum"])


if __name__=="__main__":
    main()
