"""UTA demo contract tests. The transport is always a fake. Never submit to a network."""
import base64
from decimal import Decimal
import hashlib
import hmac
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"bridge"))
from test_studio_engine import fixture
from app.studio import demo
from app.studio.ledger import Conflict, IntegrityError
from app.studio.market import Market, HOUR, DEFAULT_RULES, atomic, boundary
from app.studio.service import Service


class Venue:
    account="test-identity"
    def __init__(self):
        self.posts=[]
        self.phase="live"
        self.timeout=False
        self.no_balance=False
        self.incomplete=False
        self.wrong=False
        self.duplicate=False
        self.cancel_timeout=False

    def request(self,verb,path,data):
        if path=="market/instruments":
            sym=data["symbol"]
            rule=DEFAULT_RULES[sym]
            return [dict(category="SPOT",symbol=sym,status="online",baseCoin=sym[:-4],quoteCoin="USDT",
                         pricePrecision=str(rule["price"]),quantityPrecision=str(rule["size"]),
                         minOrderAmount=str(rule["min"]),minOrderQty="0",maxOrderQty="0")]
        if path=="trade/unfilled-orders":
            return {"list":[]}
        if path=="account/assets":
            return {"assets":[{"coin":"USDT","available":"0" if self.no_balance else "1000"}]}
        if verb=="POST":
            self.posts.append(path)
            if path=="trade/place-order":
                self.order=dict(data,orderId="123456")
                if self.timeout:
                    raise TimeoutError
                return self.order
            if path=="trade/cancel-order":
                self.phase="cancelled"
                if self.cancel_timeout:
                    raise TimeoutError
                return {}
            raise AssertionError(path)
        qty=Decimal(self.order["qty"])
        if self.phase in ("new","live"):
            qty=Decimal(0)
        if self.phase in ("partially_filled","cancelled"):
            qty/=2
        price=self.order["price"]
        value=qty*Decimal(price)
        if path=="trade/order-info":
            return dict(self.order,orderStatus=self.phase,cumExecQty=str(qty),cumExecValue=str(value),
                        symbol="WRONG" if self.wrong else self.order["symbol"])
        if path=="trade/fills":
            if not qty:
                return {"list":[]}
            row=dict(self.order,execPrice=price,execValue=str(value),execQty=str(qty),execId="123",
                     feeDetail=[{"feeCoin":"USDT","fee":"0.002"}])
            other=dict(row,execId="124")
            if self.phase=="filled":
                row.update(execValue=str(value/2),execQty=str(qty/2))
                other=dict(row,execId="124")
            rows=[row,other] if self.phase=="filled" else [row]
            if self.duplicate:
                rows.append(row)
            return {"list":[] if self.incomplete else rows}
        raise AssertionError(path)


class DemoTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder=Path(tmp.name)
        m=Market(folder)
        now=boundary()
        data=fixture(501,now//HOUR-501)
        for s,rows in data.items():
            atomic(m.path(s),rows[:-1])
        atomic(m.folder/"instruments.json",{"ts":now-HOUR,"rules":DEFAULT_RULES})
        self.s=Service(folder)
        with patch("app.studio.service.boundary",return_value=now-HOUR):
            self.runid=self.s.create("paper",{})
        for s,rows in data.items():
            atomic(m.path(s),rows)
        self.s.advance(self.runid)
        self.oid=self.s.db.read(self.runid)["state"]["pending"][0]["oid"]
        clock=patch("app.studio.demo.now_ms",return_value=now+40_000)
        clock.start()
        self.addCleanup(clock.stop)
        self.venue=Venue()
        self.r=demo.Rehearsal(self.s,self.venue)
        self.plan=demo.preview(self.s,self.runid,self.oid)
        self.key=self.plan["payload"]["clientOid"]

    def send(self):
        return self.r.submit(self.runid,self.oid,"10",self.plan["confirm"])

    def test_submission_has_no_simulation_cash_side_effects(self):
        before=self.s.db.snapshot(self.runid)
        self.assertEqual(self.send()["phase"],"accepted")
        with self.assertRaises(Conflict):
            self.send()
        self.assertEqual(len(self.venue.posts),1)
        self.assertEqual(self.r.reconcile(self.key)["phase"],"live")
        self.venue.phase="partially_filled"
        self.assertEqual(self.r.reconcile(self.key)["phase"],"partially_filled")
        self.venue.phase="filled"
        self.venue.duplicate=True
        final=self.r.reconcile(self.key)
        self.assertEqual(final["phase"],"filled")
        self.assertEqual(final["fees"],{"USDT":"0.004"})
        self.assertEqual(self.r.reconcile(self.key),final)
        self.assertEqual(self.s.db.snapshot(self.runid),before)
        self.assertEqual(len(demo.overview(self.s.db)),1)

    def test_timeout_freezes_resubmission_across_restarts(self):
        self.venue.timeout=True
        self.assertEqual(self.send()["phase"],"unknown")
        self.s=Service(self.s.root)
        self.r=demo.Rehearsal(self.s,self.venue)
        with self.assertRaises(Conflict):
            self.send()
        self.assertEqual(self.venue.posts,["trade/place-order"])
        self.venue.phase="filled"
        self.assertEqual(self.r.reconcile(self.key)["phase"],"filled")

    def test_cancel_timeout_then_confirm_partial_fills(self):
        self.send()
        self.venue.phase="partially_filled"
        self.r.reconcile(self.key)
        self.venue.cancel_timeout=True
        r=self.r.cancel(self.key,self.key)
        self.assertEqual(r["phase"],"cancelled")
        self.assertGreater(Decimal(r["filled"]),0)
        with self.assertRaises(ValueError):
            self.r.cancel(self.key,self.key)

    def test_inconsistent_exchange_keeps_intent_unresolved(self):
        self.send()
        self.venue.phase="filled"
        self.venue.incomplete=True
        self.assertEqual(self.r.reconcile(self.key)["phase"],"unknown")
        self.venue.incomplete=False
        self.venue.wrong=True
        self.assertEqual(self.r.reconcile(self.key)["phase"],"unknown")
        self.venue.wrong=False
        self.venue.account="different-account"
        with self.assertRaises(Conflict):
            self.r.reconcile(self.key)

    def test_ledger_tamper_rejected(self):
        self.send()
        with self.s.db.transaction(True) as db:
            db.execute("UPDATE demo_log SET fingerprint='bad' WHERE revision=1")
        with self.assertRaises(IntegrityError):
            self.r.read(self.key)

    def test_limits_age_balance_and_confirmation(self):
        with self.assertRaises(ValueError):
            self.r.submit(self.runid,self.oid,"10","wrong")
        with self.assertRaises(ValueError):
            demo.preview(self.s,self.runid,self.oid,"26")
        with self.assertRaises(ValueError):
            demo.preview(self.s,self.runid,self.oid,"NaN")
        self.venue.no_balance=True
        with self.assertRaises(ValueError):
            self.send()
        with patch("app.studio.demo.now_ms",return_value=boundary()+16*60000):
            with self.assertRaisesRegex(ValueError,"过期"):
                self.send()
        self.assertEqual(self.venue.posts,[])

    def test_never_falls_back_to_live_keys_and_signs_exact_bytes(self):
        with patch.dict(os.environ,{"BITGET_API_KEY":"fake"},clear=True):
            with self.assertRaises(ValueError):
                demo.DemoREST.configured()
        api=demo.DemoREST("demo","testsecret","testphrase")
        conn=MagicMock()
        conn.getresponse.return_value.status=200
        conn.getresponse.return_value.read.return_value=b'{"code":"00000","data":{}}'
        with patch.object(demo.http.client,"HTTPSConnection",return_value=conn) as tls:
            api.request("POST","trade/place-order",self.plan["payload"])
            api.request("GET","trade/order-info",{"clientOid":self.key})
            with self.assertRaises(ValueError):
                api.request("POST","trade/place-order",dict(self.plan["payload"],category="MARGIN"))
            with self.assertRaises(ValueError):
                api.request("POST","transfer",{})
        tls.assert_called_with("api.bitget.com",timeout=8)
        self.assertEqual(conn.request.call_count,2)
        for call in conn.request.call_args_list:
            h=call.kwargs["headers"]
            self.assertEqual(h["paptrading"],"1")
            message=(h["ACCESS-TIMESTAMP"]+"".join(call.args)).encode()+(call.kwargs["body"] or b"")
            self.assertEqual(h["ACCESS-SIGN"],base64.b64encode(
                hmac.new(b"testsecret",message,hashlib.sha256).digest()).decode())

    def test_loopback_connect_is_explicit_and_preserves_verified_demo_tls(self):
        with patch.object(demo.os,"environ",{"HTTPS_PROXY":"http://127.0.0.1:7890"}):
            direct=demo.DemoREST("demo","testsecret","testphrase")
            self.assertIsNone(direct.proxy)
        for host,uri in (("127.0.0.1","127.0.0.1"),("::1","[::1]")):
            with patch.object(demo.os,"environ",{"ASTRA_DEMO_LOOPBACK_PROXY":f"http://{uri}:7890"}):
                api=demo.DemoREST("demo","testsecret","testphrase")
            conn=MagicMock()
            conn.getresponse.return_value.status=200
            conn.getresponse.return_value.read.return_value=b'{"code":"00000","data":{}}'
            with patch.object(demo.http.client,"HTTPSConnection",return_value=conn) as tls:
                api.request("GET","trade/order-info",{"clientOid":self.key})
                self.assertEqual(tls.call_args.args,(host,7890))
                context=tls.call_args.kwargs["context"]
                self.assertTrue(context.check_hostname)
                self.assertEqual(context.verify_mode,demo.ssl.CERT_REQUIRED)
                conn.set_tunnel.assert_called_once_with("api.bitget.com",443)
                headers=conn.request.call_args.kwargs["headers"]
                self.assertEqual(headers["paptrading"],"1")
                self.assertNotIn("Proxy-Authorization",headers)
                self.assertTrue(conn.request.call_args.args[1].startswith("/api/v3/"))

    def test_invalid_proxy_never_connects_or_reverts_to_direct(self):
        for value in ("https://127.0.0.1:7890","http://localhost:7890","http://127.0.0.1:0",
                      "http://127.0.0.1:99999","http://user:pass@127.0.0.1:7890","http://127.0.0.1:7890/",
                      "http://127.0.0.1:7890?x","http://127.0.0.1:7890#x","http://127.0.0.1:7890\n",
                      "http://192.168.0.10:7890","http://127.0.0.1.example:7890","http://[::2]:7890"):
            with patch.object(demo.os,"environ",{"ASTRA_DEMO_LOOPBACK_PROXY":value}), \
                    patch.object(demo.http.client,"HTTPSConnection",side_effect=AssertionError), \
                    self.assertRaises(ValueError):
                demo.DemoREST("demo","testsecret","testphrase")
        with patch.object(demo.os,"environ",{"ASTRA_DEMO_LOOPBACK_PROXY":"http://127.0.0.1:7890"}):
            api=demo.DemoREST("demo","testsecret","testphrase")
        with patch.object(demo.http.client,"HTTPSConnection") as tls:
            tls.return_value.request.side_effect=demo.ssl.SSLCertVerificationError()
            with self.assertRaises(demo.Uncertain):
                api.request("GET","account/assets",{})
            self.assertEqual(tls.call_count,1)
            tls.return_value.close.assert_called_once()

    def test_demo_minimum_can_only_be_less_restrictive_than_local(self):
        symbol="ETHUSDT"
        rule=dict(DEFAULT_RULES[symbol],minQty=.0005)
        row=self.venue.request("GET","market/instruments",{"symbol":symbol})[0]
        for remote in ("0","0.0004","0.0005"):
            with patch.object(self.venue,"request",return_value=[dict(row,minOrderQty=remote)]):
                demo.check_spot(self.venue,symbol,rule)
        for change in (dict(minOrderQty="0.0006"),dict(minOrderQty=None),dict(minOrderQty="-1"),
                       dict(maxOrderQty="1"),dict(minOrderAmount="1"),dict(pricePrecision="9"),
                       dict(quantityPrecision="7")):
            with patch.object(self.venue,"request",return_value=[dict(row,**change)]),self.assertRaises(ValueError):
                demo.check_spot(self.venue,symbol,rule)
        # A reduced demo threshold must never weaken the local order-size floor.
        account=self.s.db.read(self.runid)
        pending=account["state"]["pending"][0]
        pending["qty"]=0.0004
        pending["reference"]=20000
        account["rules"][pending["symbol"]]=rule
        with patch.object(demo,"source",return_value=account),patch.object(demo,"current",return_value=True), \
                self.assertRaisesRegex(ValueError,"最小金额或数量"):
            demo.preview(self.s,self.runid,self.oid)
