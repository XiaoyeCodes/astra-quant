"""CLI-only Bitget UTA *demo* rehearsal of eligible paper IOC orders.

There is no live mode. This module is only used by tools/studio_demo.py. Exchange receipts
are evidence, not simulation fills. No private credential or raw HTTP response is persisted.
"""
from __future__ import annotations

from base64 import b64encode
from decimal import Decimal, ROUND_DOWN, ROUND_UP, InvalidOperation
from hashlib import sha256
import hmac
import http.client
import json
import os
import re
import ssl
import time
from urllib.parse import urlencode

from .ledger import IntegrityError, Conflict
from .market import HOUR, SYMBOLS, boundary, digest, encode, now_ms

BASE="/api/v3/"
POST={"trade/place-order","trade/cancel-order"}
GET={"account/assets","trade/order-info","trade/fills","trade/unfilled-orders","market/instruments"}
TERMINAL={"cancelled","filled"}
STATES={"live","new","partially_filled",*TERMINAL}
MAX_AMOUNT=Decimal("25")


class Uncertain(ValueError):
    """A submission may have been accepted. Only a read-only lookup can resolve this."""


def amount(raw,positive=False):
    if not isinstance(raw,(str,float,int,Decimal)) or not re.fullmatch(
            r"[0-9]{1,18}(?:\.[0-9]{1,18})?",format(raw,"f") if isinstance(raw,Decimal) else str(raw)):
        raise ValueError("交易所数量字段无效")
    x=Decimal(str(raw))
    if positive and x<=0:
        raise ValueError("需要正数")
    return x


def identifier(x):
    if not isinstance(x,str) or not re.fullmatch("[0-9]{1,36}",x):
        raise ValueError("交易所编号无效")
    return x


class DemoREST:
    """Fixed host, TLS, no redirects, explicit demo-only credentials and headers."""
    def __init__(self,key,secret,passphrase):
        if any(not value or not value.isascii() or not value.isprintable() for value in (key,secret,passphrase)):
            raise ValueError("缺少独立的模拟交易凭据或格式无效")
        self.key,self.secret,self.passphrase=key,secret,passphrase
        self.account=sha256(key.encode()).hexdigest()[:20]
        self.last_call=0.
        self.proxy=None
        endpoint=os.environ.get("ASTRA_DEMO_LOOPBACK_PROXY","")
        if endpoint:
            target=re.fullmatch(r"http://(127\.0\.0\.1|\[::1\]):([1-9][0-9]{0,4})",endpoint)
            if not target or int(target[2])>65535:
                raise ValueError("模拟交易代理仅支持明确指定的本机 HTTP 回环地址和端口，禁止携带凭据")
            self.proxy=(target[1].strip("[]"),int(target[2]))

    def _connection(self):
        if self.proxy is None:
            return http.client.HTTPSConnection("api.bitget.com",timeout=8)
        # CONNECT carries no API credentials. HTTPSConnection verifies the tunnel
        # destination's hostname and certificate before transmitting signed requests.
        conn=http.client.HTTPSConnection(*self.proxy,timeout=8,context=ssl.create_default_context())
        conn.set_tunnel("api.bitget.com",443)
        return conn

    @classmethod
    def configured(cls):
        if os.environ.get("ASTRA_ENABLE_DEMO")!="1":
            raise ValueError("交易所模拟接口默认关闭")
        return cls(*(os.environ.get("ASTRA_DEMO_"+k,"") for k in ("KEY","SECRET","PASSPHRASE")))

    def request(self,method,resource,params):
        if not ((method=="GET" and resource in GET) or (method=="POST" and resource in POST)):
            raise ValueError("仅允许指定的模拟交易接口")
        if method=="POST":
            if params.get("category")!="SPOT" or not re.fullmatch("astrad[a-f0-9]{24}",params.get("clientOid","")):
                raise ValueError("仅允许当前工作台的模拟现货订单")
            if resource=="trade/cancel-order" and set(params)!={"category","clientOid"}:
                raise ValueError("只能按演练订单编号撤销")
            if resource=="trade/place-order" and (set(params)!={
                    "category","symbol","side","qty","price","orderType","timeInForce","clientOid","autoBorrow"}
                    or params.get("autoBorrow")!="no" or params.get("symbol") not in SYMBOLS or
                    params.get("orderType")!="limit" or params.get("timeInForce")!="ioc" or
                    params.get("side") not in ("buy","sell") or
                    amount(params["qty"],True)*amount(params["price"],True)>MAX_AMOUNT):
                raise ValueError("仅允许限额内的模拟 IOC")
        path=BASE+resource
        if method=="GET" and params:
            path+="?"+urlencode(sorted(params.items()))
        body=encode(params) if method=="POST" else ""
        time.sleep(max(0,self.last_call+.15-time.monotonic()))
        self.last_call=time.monotonic()
        stamp=str(now_ms())
        content=(stamp+method+path+body).encode()
        sig=b64encode(hmac.new(self.secret.encode(),content,sha256).digest()).decode()
        headers={"ACCESS-KEY":self.key,"ACCESS-PASSPHRASE":self.passphrase,"ACCESS-TIMESTAMP":stamp,
                 "ACCESS-SIGN":sig,"paptrading":"1","Content-Type":"application/json","locale":"zh-CN"}
        conn=self._connection()
        try:
            conn.request(method,path,body=body.encode() if body else None,headers=headers)
            resp=conn.getresponse()
            result=json.loads(resp.read(2_000_000))
            shape=list if resource=="market/instruments" else dict
            if (resp.status!=200 or not isinstance(result,dict) or result.get("code")!="00000"
                    or not isinstance(result.get("data"),shape)):
                code=str(result.get("code")) if isinstance(result,dict) else ""
                raise Uncertain("交易所响应待核实，代码 "+(code if re.fullmatch("[0-9]{3,8}",code) else "未知"))
            return result["data"]
        except (OSError,http.client.HTTPException,UnicodeError,json.JSONDecodeError,RecursionError):
            raise Uncertain("模拟交易连接或响应异常，请使用原 clientOid 查询。") from None
        finally:
            conn.close()


def source(service, run):
    d=service.db.read(run)
    if (d["mode"]!="paper" or d.get("archived") or d.get("recovered")
            or d["state"]["status"]!="running" or d["config"]["delay"]!=1
            or any(o["emergency"] for o in d["state"]["pending"])):
        raise ValueError("需要运行中、未补算、无额外延迟、无保护性委托的前向账户")
    if service.verify(run)["revision"]!=d["revision"]:
        raise Conflict("前向账户正在更新")
    return d


def current(service, d):
    step=d["config"]["hours"]*HOUR
    if d["state"]["last"]!=boundary()//step*step:
        return False
    info=service.market.instruments()
    stats=service.market.summary()
    return bool(info["ts"] and 0<=now_ms()-info["ts"]<24*HOUR and all(
        stats[s]["current"] and d["rules"][s]==info["rules"][s] for s in d["config"]["symbols"]))


def check_spot(api,symbol,rule):
    rows=api.request("GET","market/instruments",{"category":"SPOT","symbol":symbol})
    matches=[r for r in rows if isinstance(r,dict) and r.get("symbol")==symbol] if isinstance(rows,list) else []
    if len(matches)!=1 or symbol not in SYMBOLS:
        raise ValueError("模拟现货交易对不可用")
    item=matches[0]
    if (item.get("status")!="online" or item.get("category")!="SPOT" or item.get("quoteCoin")!="USDT"
            or item.get("baseCoin")!=symbol[:-4] or item.get("pricePrecision")!=str(rule["price"])
            or item.get("quantityPrecision")!=str(rule["size"])
            # preview() enforces the local minimum even when the demo venue permits less.
            or amount(item.get("minOrderQty"))>Decimal(str(rule.get("minQty",0)))
            or any(amount(item.get(field))!=Decimal(str(rule.get(key,0))) for field,key in
                   (("minOrderAmount","min"),("maxOrderQty","maxQty")))):
        raise ValueError("模拟现货交易状态或交易规则与本地前向账户不符")


def preview(service,run,oid,cap="10"):
    """A capped, independent demonstration. Does not advance or alter the local source account."""
    d=source(service,run)
    st=d["state"]
    o=next((o for o in st["pending"] if o["oid"]==oid),None)
    if (not o or o["emergency"] or st["status"]!="running"
            or st["books"][o["book"]]["status"]!="running" or o["due"]!=o["placed"]):
        raise ValueError("需要当前有效、无延迟、非保护性在途模拟委托")
    sym=o["symbol"]
    if not 0<=now_ms()-o["placed"]<=15*60_000 or not current(service,d):
        raise ValueError("委托超过 15 分钟、行情已过期或规则已变更")
    cap=amount(cap,True)
    if cap>MAX_AMOUNT:
        raise ValueError("单次交易所模拟最大名义金额为 25 USDT")
    rule=d["rules"][sym]
    buy=o["side"]=="buy"
    limit=Decimal(str(o["reference"]))*(1+Decimal(str(d["config"]["slipBps"]))/10000*(1 if buy else -1))
    limit=limit.quantize(Decimal(1).scaleb(-rule["price"]),rounding=ROUND_UP if buy else ROUND_DOWN)
    if limit<=0:
        raise ValueError("限价无效")
    qty=min(Decimal(str(o["qty"])),cap/limit).quantize(Decimal(1).scaleb(-rule["size"]),rounding=ROUND_DOWN)
    if qty*limit<Decimal(str(rule["min"])) or qty<Decimal(str(rule.get("minQty",0))):
        raise ValueError("模拟额度低于最小金额或数量")
    key="astrad"+digest([run,oid])[:24]
    payload=dict(category="SPOT",symbol=sym,side=o["side"],orderType="limit",timeInForce="ioc",autoBorrow="no",
                 qty=format(qty,"f"),price=format(limit,"f"),clientOid=key)
    token=digest([run,d["revision"],oid,payload])[:12]
    return dict(run=run,source=oid,revision=d["revision"],payload=payload,confirm=token,
                expires=o["placed"]+15*60_000,notional=format(qty*limit,"f"))


def check_assets(api,p):
    open_orders=api.request("GET","trade/unfilled-orders",{"category":"SPOT"})
    if open_orders.get("list")!=[]:
        raise ValueError("模拟账户有未完成现货订单或接口信息不完整")
    account=api.request("GET","account/assets",{})
    buy=p["side"]=="buy"
    coin="USDT" if buy else p["symbol"][:-4]
    rows=[r for r in account.get("assets",[]) if r.get("coin")==coin]
    need=amount(p["qty"])*(amount(p["price"]) if buy else 1)*Decimal("1.005")
    if len(rows)!=1 or amount(rows[0].get("available"))<need:
        raise ValueError("模拟账户可用余额不足，含 0.5% 余量")


def validated_details(st,raw):
    """A successful placement response is only an acknowledgement, never a fill."""
    p=st["plan"]["payload"]
    if any(raw.get(k)!=p[k] for k in ("symbol","category","side","clientOid","orderType","timeInForce")):
        raise Uncertain("交易所回报归属不一致")
    order=identifier(raw["orderId"])
    if st.get("orderId") and st["orderId"]!=order:
        raise Uncertain("交易所订单编号发生变化")
    status=raw["orderStatus"]
    if status=="canceled":  # Bitget guide uses this spelling, UTA order-info documents "cancelled".
        status="cancelled"
    qty=amount(p["qty"],True)
    price=amount(p["price"],True)
    filled=amount(raw["cumExecQty"])
    value=amount(raw["cumExecValue"])
    if (status not in STATES or amount(raw["qty"])!=qty or amount(raw["price"])!=price
            or (filled>0)!=(value>0) or filled>qty
            or (status=="filled") != (filled==qty)
            or status=="partially_filled" and not 0<filled<qty
            or status in {"new","live"} and filled!=0
            or filled<amount(st.get("filled","0")) or value<amount(st.get("value","0"))):
        raise Uncertain("订单累计成交状态冲突")
    return dict(orderId=order,venue=status,filled=format(filled,"f"),value=format(value,"f"))


def add_fees(totals,items):
    if not isinstance(items,list) or not items:
        raise Uncertain("手续费数据缺失")
    for fee in items:
        coin,units=fee["feeCoin"],str(fee["fee"])
        if not re.fullmatch("[A-Za-z0-9]{1,16}",coin) or not re.fullmatch(
                r"-?[0-9]{1,18}(?:\.[0-9]{1,18})?",units):
            raise Uncertain("手续费币种或金额无效")
        totals[coin]=totals.get(coin,Decimal(0))+Decimal(units)


def verify_fills(api,st,observed,order_fees=None):
    expected=amount(observed["filled"])
    p=st["plan"]["payload"]
    total=value=Decimal(0)
    seen,fees={},{}
    cursor=""
    for page in range(12):
        if page and total==expected:
            break
        q={"category":"SPOT","orderId":observed["orderId"],"limit":"100"}
        if cursor:
            q["cursor"]=cursor
        data=api.request("GET","trade/fills",q)
        if not isinstance(data.get("list"),list):
            raise Uncertain("交易所未返回成交列表")
        if expected==0 and (data["list"] or data.get("cursor")):
            raise Uncertain("订单累计成交为零但明细未确认为空")
        if not data["list"]:
            break
        for row in data["list"]:
            key=identifier(row["execId"])
            if (row.get("orderId")!=observed["orderId"] or
                    any(row.get(k)!=p[k] for k in ("symbol","category","clientOid","side","orderType"))):
                raise Uncertain("成交明细归属不符")
            if key in seen:
                if seen[key]!=digest(row):
                    raise Uncertain("重复成交编号内容冲突")
                continue
            seen[key]=digest(row)
            qty=amount(row["execQty"],True)
            px=amount(row["execPrice"],True)
            cost=amount(row["execValue"],True)
            limit=amount(p["price"],True)
            if (abs(px*qty-cost)>Decimal(".0000001") or
                    (px>limit if p["side"]=="buy" else px<limit)):
                raise Uncertain("成交金额或限价不符")
            total+=qty
            value+=cost
            add_fees(fees,row.get("feeDetail"))
        candidate=data.get("cursor")
        if not candidate or candidate==cursor:
            break
        cursor=identifier(candidate)
    if (total!=expected or abs(value-amount(observed["value"]))>Decimal(".0000001")
            or not set(st.get("execIds",[]))<=seen.keys()):
        raise Uncertain("逐笔成交与累计数量、金额不符，暂不确认终态")
    # Retain only hashes. Older receipts retained IDs and totals without row hashes.
    prior=st.get("execHashes",{})
    if any(seen.get(key)!=fingerprint for key,fingerprint in prior.items()):
        raise Uncertain("历史成交明细发生变化")
    legacy=bool(st.get("legacyIdsOnly") or st.get("execIds") and "execHashes" not in st)
    if legacy and set(st.get("execIds",[]))==seen.keys():
        if (amount(st["filled"])!=total or abs(amount(st["value"])-value)>Decimal(".0000001")
                or {k:Decimal(v) for k,v in st["fees"].items()}!=fees):
            raise Uncertain("历史成交合计与当前明细不符")
    fee_check="detail_only" if expected else "no_fill"
    if order_fees is not None and order_fees!=[]:
        reported={}
        add_fees(reported,order_fees)
        if reported!=fees and (expected or any(reported.values())):
            raise Uncertain("订单汇总手续费与成交明细不符")
        fee_check="matched" if expected else "no_fill"
    return dict(execIds=sorted(seen),execHashes=seen,legacyIdsOnly=legacy,feeCheck=fee_check,
                fees={k:format(v,"f") for k,v in fees.items()})


class Rehearsal:
    """Append every transition to the local ledger. No automatic retry after a write."""
    def __init__(self,service,api):
        self.service,self.db,self.api=service,service.db,api

    def read(self,key):
        with self.db.transaction() as db:
            return self._read(db,key)

    def _read(self,db,key):
        if not re.fullmatch("astrad[a-f0-9]{24}",key):
            raise ValueError("订单编号无效")
        state=None
        chain=""
        for rev,row in enumerate(db.execute(
                "SELECT * FROM demo_log WHERE client=? ORDER BY revision",(key,)),1):
            obj=json.loads(row["body"])
            chain=digest([chain,obj])
            if (chain!=row["fingerprint"] or rev!=row["revision"] or rev!=obj["revision"]
                    or obj["plan"]["payload"]["clientOid"]!=key):
                raise IntegrityError("模拟交易所回报校验失败")
            if obj["account"]!=self.api.account:
                raise Conflict("模拟凭据与委托归属不一致")
            state=obj
        if state is None:
            raise ValueError("未找到模拟委托")
        return state

    def _write(self,db,st):
        key=st["plan"]["payload"]["clientOid"]
        last=db.execute("SELECT * FROM demo_log WHERE client=? ORDER BY revision DESC LIMIT 1",(key,)).fetchone()
        rev=last["revision"] if last else 0
        if st.get("revision",0)!=rev:
            raise Conflict("回报已更新，请查询最新记录")
        state=dict(st,revision=rev+1,ts=now_ms())
        chain=digest([last["fingerprint"] if last else "",state])
        db.execute("INSERT INTO demo_log VALUES(?,?,?,?,?)",(key,rev+1,state["ts"],encode(state),chain))
        return state

    def record(self,st,phase,**info):
        with self.db.transaction(True) as db:
            return self._write(db,dict(st,phase=phase,**info))

    def submit(self,run,oid,cap,confirm,*,window=None):
        plan=preview(self.service,run,oid,cap)
        if plan["confirm"]!=confirm:
            raise ValueError("请先核对模拟预览和订单确认码")
        order=plan["payload"]
        key=order["clientOid"]
        origin=self.db.read(run)
        if origin["revision"]!=plan["revision"]:
            raise Conflict("模拟委托已变动")
        symbol=order["symbol"]
        check_spot(self.api,symbol,origin["rules"][symbol])
        check_assets(self.api,order)
        if not current(self.service,origin):
            raise Conflict("交易所预检期间行情或规则已变动")
        with self.db.transaction(True) as db:
            latest=self.db._read(db,run)
            if latest["revision"]!=plan["revision"] or now_ms()>plan["expires"]:
                raise Conflict("模拟委托已过期或变动")
            previous=[]
            for row in db.execute("SELECT DISTINCT client FROM demo_log"):
                if row["client"]==key:
                    raise Conflict("该委托已登记，禁止重复发送")
                other=self._read(db,row["client"])
                if other["phase"] not in TERMINAL:
                    raise Conflict("存在尚未核实的委托，请先查询或撤销")
                previous.append(other["plan"])
            if window is not None:
                # Deduct the entire submitted limit notional, including cancellations. The
                # budget check and the intent write share BEGIN IMMEDIATE across processes.
                window.authorize(latest,plan,previous)
                plan["follow"]=window.tag
                plan["followUntil"]=window.until
            # Write uncertainty before the first network write. A crash cannot lead to resubmission.
            st=self._write(db,dict(plan=plan,account=self.api.account,phase="unknown"))
        try:
            ack=self.api.request("POST","trade/place-order",order)
            if ack.get("clientOid")!=key:
                raise Uncertain("委托回执编号不匹配")
            order_id=identifier(ack["orderId"])
        except (ValueError,KeyError,OSError,TypeError,AttributeError):
            return self.record(st,"unknown",note="提交结果待核实，禁止重复发送")
        return self.record(st,"accepted",orderId=order_id,note="交易所仅确认接收，请查询实际成交")

    def reconcile(self,key):
        st=self.read(key)
        if st["phase"] in TERMINAL:
            return st
        try:
            raw=self.api.request("GET","trade/order-info",{"clientOid":key})
            summary=validated_details(st,raw)
            fills=verify_fills(self.api,st,summary,raw.get("feeDetail"))
        except Uncertain as exc:
            return self.record(st,"unknown",feeCheck="unresolved",note=f"{exc}，请保留原编号查询")
        except (ValueError,KeyError,TypeError,OSError,InvalidOperation,AttributeError):
            return self.record(st,"unknown",feeCheck="unresolved",note="订单与明细待核实，请保留原编号查询")
        note={"matched":"累计数量、金额和分币种手续费已与明细核对",
              "detail_only":"累计数量和金额已核对。手续费仅有逐笔明细，缺少订单汇总",
              "no_fill":"累计成交为零，交易所成交列表为空"}[fills["feeCheck"]]
        if fills["legacyIdsOnly"]:
            note+="。旧回执仅保留成交编号和合计，无法回查原始逐笔摘要"
        return self.record(st,summary["venue"],**summary,**fills,note=note)

    def cancel(self,key,confirm):
        st=self.read(key)
        if key!=confirm or st["phase"] not in {"live","new","partially_filled"}:
            raise ValueError("需先确认当前为可撤状态并输入委托编号")
        state=self.record(st,"cancel_requested",note="撤销结果待核实")
        try:
            self.api.request("POST","trade/cancel-order",{"category":"SPOT","clientOid":key})
        except (ValueError,OSError):
            pass
        # Even a successful cancellation acknowledgement can race the last fill.
        return self.reconcile(key)


def validate_journal(db):
    """Offline detection of inconsistent or overwritten exchange evidence."""
    with db.transaction() as conn:
        current,chain,rev,plan,account=None,"",0,None,None
        for row in conn.execute("SELECT * FROM demo_log ORDER BY client,revision"):
            if current!=row["client"]:
                current,chain,rev,plan,account=row["client"],"",0,None,None
            rev+=1
            try:
                doc=json.loads(row["body"])
                chain=digest([chain,doc])
                if rev==1:
                    plan,account=doc["plan"],doc["account"]
                if (row["revision"]!=rev or doc["revision"]!=rev or doc["ts"]!=row["ts"]
                        or row["fingerprint"]!=chain or doc["plan"]!=plan or doc["account"]!=account
                        or plan["payload"]["clientOid"]!=current):
                    raise ValueError
            except (KeyError,TypeError,ValueError):
                raise IntegrityError("模拟交易所回报校验失败") from None


def overview(db):
    validate_journal(db)
    with db.transaction() as conn:
        rows=list(conn.execute("""SELECT client,body FROM demo_log d WHERE revision=(
             SELECT max(revision) FROM demo_log WHERE client=d.client) ORDER BY ts DESC LIMIT 40"""))
    out=[]
    for row in rows:
        doc=json.loads(row["body"])
        plan=doc["plan"]
        out.append(dict(id=row["client"],ts=doc["ts"],phase=doc["phase"],source=plan["source"],
                        run=plan["run"],notional=plan["notional"],follow=bool(plan.get("follow")),
                        feeCheck=doc.get("feeCheck"),note=doc.get("note"),
                        symbol=plan["payload"]["symbol"],side=plan["payload"]["side"],
                        qty=plan["payload"]["qty"],filled=doc.get("filled"),fees=doc.get("fees",{})))
    return out
