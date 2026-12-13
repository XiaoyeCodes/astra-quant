"""Offline tests for the BTC-only observation. No external requests or real accounts."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
from app.studio import advisory, openai_advisor as gpt
from app.studio.btc_guard import diagnostic
from app.studio.market import HOUR, atomic, digest
from app.studio.service import Service
from test_studio_engine import fixture
from test_studio_openai import CLOSE, NOW, output


class BTCObservation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = self.enterContext(patch("time.time_ns", return_value=NOW * 1_000_000))
        self.send = self.enterContext(patch.object(gpt, "_post", return_value=output(strategy="btcguard")))
        self.svc = Service(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.path = self.svc.market.path(gpt.BTC)
        self.tape = fixture(721 + 25, CLOSE // HOUR - 721)[gpt.BTC]
        atomic(self.path, self.tape[:721])

    async def observe(self):
        # No quote hub, no other symbols or account information available.
        return await advisory.observe_openai(self.svc, None, btc_only=True)

    async def test_btc_only_closed_features_and_one_immutable_observation(self):
        key = await self.observe()
        with self.assertRaises(ValueError):
            await self.observe()
        self.send.assert_called_once()
        body = self.send.call_args.args[0]
        self.assertNotIn("tools", body)
        self.assertFalse(body["store"])
        self.assertIn("Bitwise", body["instructions"])
        self.assertIn("Man AHL", body["instructions"])
        schema = body["text"]["format"]["schema"]
        self.assertEqual(schema["properties"]["strategy"]["enum"], ["btcguard","idle"])
        payload = json.loads(body["input"])
        self.assertEqual(set(payload["strategies"]), {"btcguard","idle"})
        self.assertEqual(set(payload["observations"]), {gpt.BTC})
        features = payload["observations"][gpt.BTC]
        self.assertNotIn("intrahour", features)
        expected = diagnostic(self.tape[:721])
        for field in ("fastEMA","slowEMA","priorHigh","priorLow","annualVolPct","tier","entry","exit"):
            self.assertEqual(features["diagnostic"][field], expected[field])
        with self.svc.db.transaction() as db:
            row = db.execute("SELECT * FROM forecasts WHERE id=?", (key,)).fetchone()
        sealed, _, _ = advisory._read(row)
        self.assertEqual(sealed["input"]["hash"], digest(self.svc.market.read(gpt.BTC)))
        self.assertEqual(sealed["method"], gpt.BTC_METHOD)
        self.assertEqual((sealed["entry"], sealed["target"]), (CLOSE+HOUR, CLOSE+25*HOUR))
        self.assertEqual(self.svc.listing(), [])

    async def test_short_sample_and_wrong_strategy_rejected(self):
        atomic(self.path, self.tape[1:721])
        with self.assertRaises(ValueError):
            await self.observe()
        self.send.assert_not_called()
        atomic(self.path, self.tape[:721])
        self.send.return_value = output(strategy="grid")
        with self.assertRaises(gpt.ModelError):
            await self.observe()
        with self.assertRaises(gpt.ModelError):
            gpt.parse_response(output(strategy="btcguard"))
        self.assertEqual(advisory.summary(self.svc.db)["count"], 0)

    async def test_first_bar_changed_while_model_runs_prevents_store(self):
        def change(_body):
            atomic(self.path, [self.tape[0]._replace(v=17.)] + self.tape[1:721])
            return output(strategy="idle")
        self.send.side_effect = change
        with self.assertRaises(ValueError):
            await self.observe()
        self.assertEqual(advisory.summary(self.svc.db)["count"], 0)

    async def test_score_requires_all_721_bars_and_24_complete_future_intervals(self):
        self.send.return_value = output(strategy="idle")
        await self.observe()
        self.clock.return_value = (NOW + 24 * HOUR) * 1_000_000
        atomic(self.path, self.tape)
        advisory.score(self.svc)
        self.assertEqual(advisory.summary(self.svc.db)["scored"], 0)
        self.clock.return_value = (NOW + 25 * HOUR) * 1_000_000
        atomic(self.path, [self.tape[0]._replace(v=17.)] + self.tape[1:])
        advisory.score(self.svc)
        self.assertEqual(advisory.summary(self.svc.db)["scored"], 0)
        atomic(self.path, self.tape)
        advisory.score(self.svc)
        advisory.verify(self.svc.db)
        report = advisory.summary(self.svc.db)
        self.assertEqual(report["scored"], 1)
        self.assertEqual(report["recent"][0]["result"]["start"], self.tape[722].o)
        self.assertEqual(report["recent"][0]["result"]["close"], self.tape[-1].c)
