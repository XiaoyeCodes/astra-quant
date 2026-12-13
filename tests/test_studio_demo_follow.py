"""Temporary offline ledger + fake UTA transport. No user credentials or network."""
import json
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import test_studio_demo as fixtures
from app.studio import demo, demo_follow as follow
from app.studio.ledger import Conflict, IntegrityError
from app.studio.service import Service


class SpotVenue(fixtures.Venue):
    def __init__(self):
        super().__init__()
        self.phase="filled"
        self.available=True
        self.foreign=False

    def request(self,verb,path,data):
        if path=="market/instruments" and not self.available:
            return []
        if path=="trade/unfilled-orders" and self.foreign:
            return {"list":[{"clientOid":"unrelated"}]}
        return super().request(verb,path,data)


class FollowTests(unittest.TestCase):
    def setUp(self):
        fixtures.DemoTests.setUp(self)
        clock=patch.object(follow,"now_ms",return_value=demo.now_ms())
        self.clock=clock.start()
        self.addCleanup(clock.stop)
        self.venue=SpotVenue()
        self.broker=demo.Rehearsal(self.s,self.venue)
        self.d=self.s.db.read(self.runid)

    def approve(self,**kwargs):
        plan=follow.plan_follow(self.s,self.runid,**kwargs)
        return follow.Window.restore(self.d,plan["confirm"])

    def test_offline_limits_expiry_and_account_binding(self):
        with patch.object(demo.DemoREST,"configured",side_effect=AssertionError), \
                patch.object(demo.http.client,"HTTPSConnection",side_effect=AssertionError):
            plan=follow.plan_follow(self.s,self.runid)
        self.assertEqual(plan["mode"],"offline")
        self.assertEqual(len(plan["candidates"]),3)
        self.assertLessEqual(Decimal(plan["plannedNotional"]),30)
        self.assertEqual(demo.overview(self.s.db),[])
        self.assertFalse(plan["live"])
        w=follow.Window.restore(self.d,plan["confirm"])
        for token in ("",w.token()+"1",w.token().replace("-3-","-4-")):
            with self.assertRaises(ValueError):
                follow.Window.restore(self.d,token)
        with self.assertRaises(ValueError):
            follow.Window.restore(dict(self.d,id="different"),w.token())
        for bad in ({"cap":"NaN"},{"cap":"26"},{"minutes":1441},{"orders":0},{"orders":11},
                    {"budget":"101"},{"budget":"9"}):
            with self.assertRaises(ValueError):
                self.approve(**bad)
        self.clock.return_value=w.until
        with self.assertRaises(ValueError):
            follow.follow_step(self.broker,self.runid,w)
        self.assertEqual(self.venue.posts,[])

    def test_no_spot_or_foreign_orders_or_unknown_intents(self):
        w=self.approve()
        self.venue.available=False
        with self.assertRaises(ValueError):
            follow.follow_demo(self.broker,self.runid,w.token(),lambda _:None)
        self.venue.available=True
        self.venue.foreign=True
        with self.assertRaises(Conflict):
            follow.check_demo(self.broker,self.runid)
        self.assertFalse(follow.reconcile_demo(self.broker)["clear"])
        self.assertFalse(self.venue.posts)
        self.venue.foreign=False
        self.venue.timeout=True
        self.assertEqual(follow.follow_step(self.broker,self.runid,w)["status"],"blocked")
        broker=demo.Rehearsal(Service(self.s.root),self.venue)
        with self.assertRaises(Conflict):
            follow.follow_step(broker,self.runid,w)
        self.venue.incomplete=True
        self.assertFalse(follow.reconcile_demo(broker)["clear"])
        self.venue.incomplete=False
        self.assertTrue(follow.reconcile_demo(broker)["clear"])
        self.assertEqual(self.venue.posts,["trade/place-order"])

    def test_absolute_budget_and_interleaved_processes(self):
        w=self.approve(budget="19",orders=5)
        self.assertEqual(follow.follow_step(self.broker,self.runid,w)["status"],"settled")
        other=demo.Rehearsal(Service(self.s.root),self.venue)
        with self.assertRaises(Conflict):
            follow.follow_step(other,self.runid,self.approve(budget="25"))
        self.assertEqual(follow.follow_step(other,self.runid,w)["status"],"settled")
        self.assertEqual(follow.follow_step(self.broker,self.runid,w)["status"],"finished")
        self.assertEqual(len(self.venue.posts),2)
        rows=demo.overview(self.s.db)
        self.assertTrue(all(r["follow"] and r["run"]==self.runid for r in rows))
        self.assertLessEqual(sum(Decimal(r["notional"]) for r in rows),19)
        self.assertEqual(self.s.db.read(self.runid),self.d)

    def test_two_processes_cannot_race_last_slot(self):
        w=self.approve(orders=1)
        other=demo.Rehearsal(Service(self.s.root),self.venue)
        def send(broker):
            try:
                return follow.follow_step(broker,self.runid,w)["status"]
            except Conflict:
                return "conflict"
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(send,[self.broker,other]))
        self.assertEqual(results.count("settled"),1)
        self.assertEqual(self.venue.posts,["trade/place-order"])

    def test_order_limit_charges_cancelled_and_stops_cli_loop(self):
        self.venue.phase="cancelled"
        w=self.approve(orders=1)
        events=[]
        with patch.object(follow.time,"sleep"):
            result=follow.follow_demo(self.broker,self.runid,w.token(),events.append)
        self.assertEqual(result["status"],"finished")
        self.assertEqual(events[-1]["phase"],"cancelled")
        self.assertEqual(len(self.venue.posts),1)
        self.assertNotIn(self.venue.account,json.dumps(events))
        with self.s.db.transaction(True) as db:
            db.execute("UPDATE demo_log SET fingerprint='bad' WHERE revision=1")
        with self.assertRaises(IntegrityError):
            follow.follow_step(self.broker,self.runid,w)

    def test_matching_is_polled_without_a_second_placement(self):
        w=self.approve()
        self.venue.phase="new"
        def settle(_):
            self.venue.phase="filled"
        with patch.object(follow.time,"sleep",side_effect=settle):
            result=follow.follow_step(self.broker,self.runid,w)
        self.assertEqual(result["phase"],"filled")
        self.assertEqual(self.venue.posts,["trade/place-order"])

    def test_expiry_while_reading_balance_blocks_first_post(self):
        w=self.approve()
        request=self.venue.request
        def slow_balance(verb,path,params):
            if path=="account/assets":
                self.clock.return_value=w.until
            return request(verb,path,params)
        with patch.object(self.venue,"request",side_effect=slow_balance):
            with self.assertRaises(ValueError):
                follow.follow_step(self.broker,self.runid,w)
        self.assertFalse(self.venue.posts)
        self.assertFalse(demo.overview(self.s.db))

    def test_no_leak_into_borrow_or_other_routes(self):
        api=demo.DemoREST("demo","fiction","example")
        with patch.object(demo.http.client,"HTTPSConnection",side_effect=AssertionError):
            for changes in ({"autoBorrow":"yes"},{"category":"MARGIN"},{"orderType":"market"},
                            {"timeInForce":"gtc"},{"newField":True}):
                with self.assertRaises(ValueError):
                    api.request("POST","trade/place-order",dict(self.plan["payload"],**changes))
            with self.assertRaises(ValueError):
                api.request("POST","trade/cancel-order",dict(category="SPOT",clientOid=self.key,orderId="1"))

    def test_market_reader_does_not_recover_a_live_writers_stage(self):
        market=follow.ReaderMarket(self.s.root)
        marker=market.folder/".pending.json"
        marker.write_text("{}")
        with self.assertRaises(Conflict):
            market.instruments()
        self.assertTrue(marker.is_file())

    @staticmethod
    def load_cli():
        from importlib.util import module_from_spec, spec_from_file_location
        spec=spec_from_file_location("demo_cli",Path(__file__).resolve().parents[1]/"tools/studio_demo.py")
        cli=module_from_spec(spec)
        spec.loader.exec_module(cli)
        return cli

    def test_cli_offline_with_temp_account(self):
        cli=self.load_cli()
        args=["studio_demo.py","--data",str(self.s.root),"plan-follow",self.runid]
        with patch.object(sys,"argv",args),patch("builtins.print") as log, \
                patch.object(demo.DemoREST,"configured",side_effect=AssertionError):
            cli.main()
        self.assertIn("follow-demo",json.loads(log.call_args.args[0])["command"])
        self.assertEqual(self.s.db.read(self.runid),self.d)

    def test_manual_cli_rejects_other_protective_order_and_unavailable_spot(self):
        cli=self.load_cli()
        args=["studio_demo.py","--data",str(self.s.root),"send-demo",self.runid,self.oid,
              "--confirm",self.plan["confirm"]]
        with patch.object(sys,"argv",args),patch.object(demo.DemoREST,"configured",return_value=self.venue), \
                patch.object(demo.http.client,"HTTPSConnection",side_effect=AssertionError):
            protected=self.s.db.read(self.runid)
            protected["state"]["pending"][1]["emergency"]=True
            with patch.object(cli,"Service",return_value=self.s), \
                    patch.object(self.s.db,"read",return_value=protected), \
                    patch.object(self.venue,"request",side_effect=AssertionError):
                with self.assertRaisesRegex(ValueError,"保护性委托"):
                    cli.main()
            self.venue.available=False
            with self.assertRaisesRegex(ValueError,"交易对不可用"):
                cli.main()
        self.assertFalse(self.venue.posts)
        self.assertFalse(demo.overview(self.s.db))

    def test_zero_cancelled_requires_an_explicit_empty_fill_list(self):
        self.broker.submit(self.runid,self.oid,"10",self.plan["confirm"])
        self.venue.phase="live"
        request=self.venue.request
        answers=iter([{"list":[{"execId":"late"}]},{},{"list":None},{"list":[],"cursor":"3"},{"list":[]}])
        def cancelled(verb,path,params):
            if path=="trade/fills":
                return next(answers)
            return dict(request(verb,path,params),orderStatus="canceled")
        with patch.object(self.venue,"request",side_effect=cancelled):
            for _ in range(4):
                self.assertEqual(self.broker.reconcile(self.key)["phase"],"unknown")
            result=self.broker.reconcile(self.key)
        self.assertEqual((result["phase"],result["feeCheck"]),("cancelled","no_fill"))

    def test_aggregate_fee_requires_same_coin_totals_and_valid_structure(self):
        self.broker.submit(self.runid,self.oid,"10",self.plan["confirm"])
        request=self.venue.request
        summaries=iter([[{"feeCoin":"BTC","fee":"0.004"}],[{"feeCoin":"USDT","fee":"0.005"}],
                        {"unrecognized":"shape"},[{"feeCoin":"USDT","fee":"0.003"},
                                                  {"feeCoin":"USDT","fee":"0.0010"}]])
        def fees(verb,path,params):
            out=request(verb,path,params)
            if path=="trade/order-info":
                out["feeDetail"]=next(summaries)
            return out
        with patch.object(self.venue,"request",side_effect=fees):
            for _ in range(3):
                self.assertEqual(self.broker.reconcile(self.key)["phase"],"unknown")
            result=self.broker.reconcile(self.key)
        self.assertEqual((result["phase"],result["feeCheck"]),("filled","matched"))

    def test_changed_known_execution_freezes_across_restart_even_if_totals_match(self):
        self.venue.phase="partially_filled"
        self.broker.submit(self.runid,self.oid,"10",self.plan["confirm"])
        old=self.broker.reconcile(self.key)
        self.assertEqual(old["feeCheck"],"detail_only")
        broker=demo.Rehearsal(Service(self.s.root),self.venue)
        self.venue.phase="filled"
        request=self.venue.request
        def changed(verb,path,params):
            out=request(verb,path,params)
            if path=="trade/fills":
                for row,fee in zip(out["list"],("0.001","0.003")):
                    row["feeDetail"]=[dict(feeCoin="USDT",fee=fee)]
            return out
        with patch.object(self.venue,"request",side_effect=changed):
            result=broker.reconcile(self.key)
        self.assertEqual(result["phase"],"unknown")
        self.assertEqual(result["execHashes"],old["execHashes"])
        self.assertEqual(broker.reconcile(self.key)["phase"],"filled")

    def test_legacy_id_only_receipt_discloses_missing_row_history(self):
        self.venue.phase="partially_filled"
        state=self.broker.submit(self.runid,self.oid,"10",self.plan["confirm"])
        raw=self.venue.request("GET","trade/order-info",{})
        self.broker.record(state,"partially_filled",filled=raw["cumExecQty"],value=raw["cumExecValue"],
                           execIds=["123"],fees={"USDT":"0.002"})
        updated=self.broker.reconcile(self.key)
        self.assertTrue(updated["legacyIdsOnly"])
        self.assertEqual(list(updated["execHashes"]),["123"])
        self.assertIn("旧回执",updated["note"])
