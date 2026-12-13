"""Local-only checks for the ticker cache, exchange clock and REST failover."""
import asyncio
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"bridge"))
from app.studio import quotes
from app.studio.quotes import QuoteHub, parse_quote

NOW = 1797091201000
BTC = "BTCUSDT"
ROW = dict(lastPrice="48025.06", price24hPcnt="-0.0023")


def frame(symbol=BTC, ts=NOW, **values):
    return json.dumps(dict(action="snapshot", ts=ts, data=[{**ROW, **values}],
                           arg=dict(instType="spot", topic="ticker", symbol=symbol)))


class TestQuotes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hub = QuoteHub(Mock(proxy=""))
        self.addAsyncCleanup(self.hub.stop)
        self.clock = self.enterContext(patch.object(quotes, "now_ms", return_value=NOW))
        self.opened = 0

        async def listen():
            self.opened += 1
            await asyncio.Event().wait()

        self.hub._listen = listen

    def test_fresh_spot_ticks_only(self):
        check = lambda x: parse_quote(BTC, x, str(NOW), "rest", NOW)
        self.assertEqual(check(ROW), dict(last=48025.06, change=-.0023, symbol=BTC, ts=NOW, source="rest"))
        for bad in (None, {}, "bad", 12, {**ROW,"symbol":"ETHUSDT"}, {**ROW,"category":"FUTURES"},
                    *({**ROW,"lastPrice":x} for x in [0, -1, True, "NaN", "inf", None, [], {}]),
                    *({**ROW,"price24hPcnt":x} for x in [-2, True, "NaN", "inf", None, []])):
            self.assertIsNone(check(bad), bad)
        for ts in (NOW-5001, NOW+1501, None, [], "invalid", NOW/1000):
            self.assertIsNone(parse_quote(BTC, ROW, ts, "ws", NOW))
        for key, value in [("instType","usdt-futures"), ("topic","trade"), ("symbol","XUSDT")]:
            packet = json.loads(frame())
            packet["arg"][key] = value
            self.hub._message(json.dumps(packet))
        self.assertFalse(self.hub.latest)

    async def test_shared_stream_same_price_later_time_and_no_rewind(self):
        hub = self.hub
        self.assertEqual(hub.snapshot(BTC)["status"], "connecting")
        hub._message(frame(ts=NOW-1000))
        for _ in range(12):
            self.assertEqual(hub.snapshot(BTC)["last"], 48025.06)
            self.assertEqual(hub.snapshot("ETHUSDT")["status"], "connecting")
        await asyncio.sleep(0)
        self.assertEqual(self.opened, 1)
        hub._message(frame())
        hub._message(frame(ts=NOW-500, lastPrice="1"))
        self.assertEqual(hub.snapshot(BTC)["ts"], NOW)
        self.assertEqual(hub.snapshot(BTC)["last"], 48025.06)
        self.clock.return_value = NOW + 5001
        self.assertEqual(hub.snapshot(BTC), dict(status="stale", symbol=BTC))
        hub.feed.get.assert_not_called()
        task = hub.stream
        hub._disconnect()
        await asyncio.sleep(0)
        self.assertTrue(task.cancelled())
        self.assertFalse(hub.latest)
        self.assertEqual(hub.snapshot(BTC)["status"], "connecting")
        await asyncio.sleep(0)
        self.assertEqual(self.opened, 2)

    async def test_rest_fallback_is_coalesced_and_cannot_replace_newer_stream(self):
        hub = self.hub
        hub.feed.get.return_value = [dict(ROW, category="SPOT", ts=str(NOW-800), symbol=BTC)]
        hub.snapshot(BTC)
        hub.started = time.monotonic()-5
        for _ in range(30):
            hub.snapshot(BTC)
        await hub.pending[BTC]
        self.assertEqual(hub.snapshot(BTC)["source"], "rest")
        hub.feed.get.assert_called_once_with("tickers", symbol=BTC)
        hub._message(frame(lastPrice="48026"))
        await hub._fallback(BTC)
        self.assertEqual(hub.snapshot(BTC)["source"], "ws")
        self.assertEqual(hub.snapshot(BTC)["last"], 48026)
        await hub.stop()
        self.assertIsNone(hub.stream)
        self.assertFalse(hub.latest)

    async def test_start_fallback_before_expiry_without_extending_the_quote_lifetime(self):
        hub=self.hub
        hub.snapshot(BTC)
        hub.started=time.monotonic()-10
        hub._message(frame())
        self.clock.return_value=NOW+quotes.REST_START_AGE_MS-1
        self.assertEqual(hub.snapshot(BTC)["source"],"ws")
        self.assertNotIn(BTC,hub.pending)
        hub.feed.get.side_effect=TimeoutError()
        self.clock.return_value=NOW+quotes.REST_START_AGE_MS
        for _ in range(10):
            self.assertEqual(hub.snapshot(BTC)["ts"],NOW)
        await hub.pending[BTC]
        hub.feed.get.assert_called_once_with("tickers",symbol=BTC)
        self.clock.return_value=NOW+quotes.MAX_AGE_MS+1
        self.assertEqual(hub.snapshot(BTC),dict(status="stale",symbol=BTC))
        hub._message(frame(ts=self.clock.return_value))
        self.assertEqual(hub.snapshot(BTC)["source"],"ws")

    async def test_offline_disabled_and_invalid_responses(self):
        hub = self.hub
        hub.enabled = False
        self.assertEqual(hub.snapshot(BTC)["status"], "disabled")
        self.assertIsNone(hub.stream)
        with self.assertRaises(ValueError):
            hub.snapshot("ETHBTC")
        hub.feed.get.side_effect = [TimeoutError(), [], [{}], [dict(ROW, symbol="ETHUSDT", category="SPOT", ts=NOW)]]
        for _ in range(4):
            await hub._fallback(BTC)
        self.assertFalse(hub.latest)
