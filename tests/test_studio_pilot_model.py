"""Offline public market and strict BTC virtual decision contract."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
from app.studio import pilot_model as pm
from app.studio.market import DataError, HOUR
from test_studio_engine import fixture

M = 60000
HOUR_END = 60000 * HOUR
END = HOUR_END + 32 * M
NOW = END + 10_000


def raw_book(**kwargs):
    return dict({"ts": str(NOW-500), "a":[["121", "0.1"]], "b":[["120", "0.25"]]}, **kwargs)


def reply(**kwargs):
    fields = dict(action="hold", style="wait", targetPct=0, reason="短时波动未覆盖双边成本。",
                  invalidation="若成交量放大且突破区间则重估。", confidence=.68)
    fields.update(kwargs)
    return dict(model=pm.model.MODEL, status="completed", output=[
        dict(type="reasoning"), dict(type="message", role="assistant", status="completed",
        content=[dict(type="output_text", text=json.dumps(fields))])], usage=dict(total_tokens=123))


class PilotModel(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("time.time_ns", return_value=NOW*1_000_000))
        self.post = self.enterContext(patch.object(pm.model, "_post", return_value=reply()))
        self.hours = fixture(201, HOUR_END//HOUR-200)[pm.BTC]
        self.minutes = [r._replace(t=END+(i-120)*M) for i,r in enumerate(fixture(121)[pm.BTC])]
        self.minutes[-1] = self.minutes[-1]._replace(h=99999., c=99999.)
        self.raw = raw_book()
        self.feed = Mock()
        def get(endpoint, **params):
            self.assertEqual(params["symbol"], "BTCUSDT")
            if endpoint == "orderbook":
                self.assertEqual(params["limit"], 20)
                return self.raw
            self.assertEqual((endpoint, params["interval"]), ("candles", "1m"))
            return list(reversed(self.minutes))
        self.feed.get.side_effect = get
        self.svc = SimpleNamespace(market=SimpleNamespace(feed=self.feed, read=Mock(return_value=self.hours)))
        self.ctx = dict(cash=10000., qty=0., avgPrice=None, equity=10000., exposurePct=0., pnl=0.,
                        fees=0., lastDecision=None, maxPct=5, nextSeconds=60)

    def test_public_features_exclude_unfinished_bars_and_refresh_book(self):
        snap = pm.snapshot(self.svc)
        self.svc.market.read.assert_called_once_with("BTCUSDT")
        self.assertEqual(set(snap), set(pm.BOOK_FIELDS + pm.SIGNALS))
        self.assertEqual(snap["ts"], NOW-500)
        self.assertEqual((snap["bidQty"],snap["askQty"],snap["last"]), (.25, .1, 120.5))
        self.assertEqual((snap["minuteEnd"], snap["hourEnd"]), (END, HOUR_END))
        self.assertEqual((snap["minuteClose"], snap["hourClose"]), (self.minutes[-2].c,self.hours[-2].c))
        self.assertNotIn(99999., snap.values())
        self.raw = raw_book(ts=NOW, a=[[122, .2]])
        book = pm.book(self.svc)
        self.assertEqual(set(book), set(pm.BOOK_FIELDS))
        self.assertEqual((book["last"],book["ts"]), (121.,NOW))
        self.post.assert_not_called()

    def test_bad_or_stale_public_data_never_accepted(self):
        for values in [dict(ts=NOW-5001), dict(ts=NOW+1501), dict(ts=False), dict(a=[[120,2]]),
                       dict(b=[[120,-1]]), dict(symbol="ETHUSDT"), dict(category="FUTURES"),
                       dict(b=[[120,1],[121,1]]), dict(a=[["NaN",1]])]:
            self.raw = raw_book(**values)
            with self.subTest(values=values), self.assertRaises(DataError):
                pm.book(self.svc)
        self.raw = raw_book()
        self.svc.market.read.return_value = self.hours[:-2]
        with self.assertRaises(DataError):
            pm.snapshot(self.svc)
        self.svc.market.read.return_value = self.hours
        self.minutes = self.minutes[:-2]
        with self.assertRaises(DataError):
            pm.snapshot(self.svc)
        self.post.assert_not_called()

    def test_public_timeout_retries_at_most_once(self):
        self.feed.get.side_effect = [DataError("超时"), raw_book()]
        self.assertEqual(pm.book(self.svc)["bid"], 120.)
        self.assertEqual(self.feed.get.call_count, 2)
        self.feed.get.reset_mock()
        self.feed.get.side_effect = DataError("断网")
        with self.assertRaises(DataError):
            pm.book(self.svc)
        self.assertEqual(self.feed.get.call_count, 2)
        self.post.assert_not_called()

    def test_duplicate_action_and_control_characters_rejected(self):
        snap = pm.snapshot(self.svc)
        bad = reply()
        part = bad["output"][1]["content"][0]
        part["text"] = '{"action":"buy",' + part["text"][1:]
        for response in [bad, reply(reason="行情\n出现变化"), reply(reason="行情\ud800")]:
            self.post.return_value = response
            with self.assertRaises(pm.model.ModelError):
                pm.decide(snap, self.ctx)

    def test_payload_only_allowed_fields_no_tools_and_one_model_call(self):
        snap = dict(pm.snapshot(self.svc), account="forbidden", extra="ETHUSDT")
        decision = pm.decide(snap, dict(self.ctx, apiKey="forbidden", user="unknown"))
        self.assertEqual((decision["action"], decision["model"], decision["tokens"]), ("hold",pm.model.MODEL,123))
        self.post.assert_called_once()
        req = self.post.call_args.args[0]
        self.assertNotIn("tools", req)
        self.assertFalse(req["store"])
        self.assertTrue(req["text"]["format"]["strict"])
        self.assertFalse(req["text"]["format"]["schema"]["additionalProperties"])
        self.assertNotIn("forbidden", req["input"])
        self.assertNotIn("ETHUSDT", req["input"])
        self.assertEqual(json.loads(req["input"])["simulation"], self.ctx)
        self.assertIn("30bp", req["instructions"])
        self.assertIn("Man AHL", req["instructions"])

    def test_valid_buy_sell_and_hold_while_invested(self):
        snap = pm.snapshot(self.svc)
        account = dict(self.ctx, qty=2., cash=9760., exposurePct=2.4, avgPrice=120.,
                       lastDecision="trend 短期价格上行", nextSeconds=900)
        for action, target, style in [("buy",4,"breakout"),("hold",0,"wait"),("sell",1,"defensive"),("sell",0,"reversion")]:
            self.post.return_value = reply(action=action, targetPct=target, style=style)
            result = pm.decide(snap, account)
            self.assertEqual((result["action"],result["targetPct"]), (action,target))

    def test_reject_unsafe_or_stale_input_before_model_call(self):
        snap = pm.snapshot(self.svc)
        for bad in [dict(lastDecision="bearer hidden"), dict(maxPct=6), dict(qty="0"),
                    dict(avgPrice=float("inf")), dict(cash=True), dict(pnl=float("nan"))]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                pm.decide(snap, dict(self.ctx, **bad))
        for bad in [dict(ts=NOW-5001),dict(minuteEnd=END-M),dict(hourEnd=HOUR_END-HOUR), dict(last=124)]:
            with self.assertRaises(DataError):
                pm.decide(dict(snap, **bad), self.ctx)
        self.post.assert_not_called()

    def test_invalid_or_inconsistent_outputs_never_become_orders(self):
        snap = pm.snapshot(self.svc)
        for bad in [reply(action="buy", style="trend"), reply(action="sell", style="defensive"),
                    reply(action="short"), reply(style="arbitrage"), reply(targetPct=6), reply(targetPct=True),
                    reply(targetPct=2.5), reply(confidence=-.1), reply(confidence=True), reply(confidence=float("nan")),
                    reply(extra="order"), reply(reason="wrong language"), reply(invalidation=""),
                    dict(reply(),status="incomplete"), dict(reply(),model="other"),
                    dict(reply(),output=[dict(type="function_call")]), None]:
            self.post.return_value = bad
            with self.assertRaises(pm.model.ModelError):
                pm.decide(snap, self.ctx)
        self.post.reset_mock()
        self.post.side_effect = pm.model.ModelError("模拟超时")
        with self.assertRaises(pm.model.ModelError):
            pm.decide(snap, self.ctx)
        self.post.assert_called_once()
