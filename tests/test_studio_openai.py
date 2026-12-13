"""Offline checks. No credentials, public network or persistent account required."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"bridge"))
from app.studio import advisory, openai_advisor as gpt
from app.studio.api import Runtime
from app.studio.market import HOUR, SYMBOLS, Market, atomic, DEFAULT_RULES
from test_studio_engine import fixture

CLOSE=60000*HOUR
NOW=CLOSE+5*60000


def output(**changes):
    data=dict(regime="range",confidence=.7,strategy="grid",reasons=["指标温和","方向不一致"],
              fit="区间特征较强",invalidation="连续突破后重估")
    data.update(changes)
    return dict(model=gpt.MODEL,status="completed",output=[
        dict(type="reasoning"),
        dict(type="message",role="assistant",content=[dict(type="output_text",text=json.dumps(data))])],
        usage={"input_tokens":210,"output_tokens":30,"total_tokens":240})


class ResponseContract(unittest.TestCase):
    def test_allowlist_rejects_incomplete_refusals_wrong_model_and_actions(self):
        valid=gpt.parse_response(output())
        self.assertEqual(valid["tokens"],240)
        self.assertEqual(valid["strategy"],"grid")
        for bad in [dict(output(),status="incomplete"),dict(output(),model="different"),
                    dict(output(),output=[dict(type="function_call")]),None,
                    dict(output(),output=[dict(type="message",role="assistant",content=[dict(type="refusal")])]),
                    output(confidence=True),output(confidence=1.5),output(confidence=float("nan")),
                    output(strategy="unsupported"),output(regime="bull"),output(order={"side":"buy"}),
                    output(fit=""),output(reasons=["x"]*9),output(invalidation=1)]:
            with self.subTest(bad=type(bad)),self.assertRaises(gpt.ModelError):
                gpt.parse_response(bad)

    def test_profile_selection_is_exact_and_never_uses_unrelated_credential(self):
        with tempfile.TemporaryDirectory() as d:
            file=Path(d)/"local.txt"
            fake="sk-"+"a"*40
            other="sk-"+"b"*40
            file.write_text(f"other\n{other}\n\nselected\n{fake}\n",encoding="utf-8-sig")
            with patch.dict(os.environ,dict(ASTRA_OPENAI_KEY_FILE=str(file),
                    ASTRA_OPENAI_KEY_LABEL="selected",OPENAI_API_KEY=other)):
                self.assertEqual(gpt.api_key(),fake)
                file.write_text(f"selected\n{fake}\nselected\n{other}\n",encoding="utf8")
                self.assertFalse(gpt.api_key())
                file.write_text("missing\n"+other,encoding="utf8")
                self.assertFalse(gpt.api_key())

    def test_fixed_endpoint_strict_json_and_safe_remote_errors(self):
        body=gpt.request_body("public")
        self.assertFalse(body["store"])
        self.assertTrue(body["text"]["format"]["strict"])
        self.assertFalse(set(body)&{"tools","temperature","max_tokens","messages"})
        with patch.object(gpt,"api_key",return_value="only-a-test"),patch.object(gpt.urllib.request,"build_opener") as make:
            make.return_value.open.side_effect=urllib.error.HTTPError(gpt.ENDPOINT,429,"private-error",{},None)
            with self.assertRaises(gpt.ModelError) as raised:
                gpt._post(body)
            self.assertIn("429",str(raised.exception))
            self.assertNotIn("private",str(raised.exception))
            self.assertNotIn("only-a-test",str(raised.exception))
            req=make.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url,"https://api.openai.com/v1/responses")
            self.assertNotIn(b"only-a-test",req.data)
            self.assertIsInstance(make.call_args.args[0],gpt.llm._NoRedirect)


class HourlyObservations(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock=self.enterContext(patch("time.time_ns",return_value=NOW*1_000_000))
        self.env=self.enterContext(patch.dict(os.environ,dict(ASTRA_ENABLE_AI="0",ASTRA_AUTO_SYNC="0",
                                                               ASTRA_LIVE_QUOTES="0")))
        self.tmp=self.enterContext(tempfile.TemporaryDirectory())
        root=Path(self.tmp)
        self.market=Market(root)
        self.base=CLOSE//HOUR-240
        self.publish(240)
        self.rt=Runtime(root)
        await self.rt.start()
        self.addAsyncCleanup(self.rt.stop)
        self.rt.ai=self.rt.openai=self.rt.auto=True
        self.svc=self.rt.service

    def publish(self,count):
        for s,v in fixture(count,self.base).items():
            atomic(self.market.path(s),v)
        atomic(self.market.folder/"instruments.json",dict(rules=DEFAULT_RULES,ts=NOW))

    async def test_public_features_only_single_record_and_scoring(self):
        feeds={s:dict(symbol=s,ts=NOW-10,last=130,status="ok",personal="private_field") for s in SYMBOLS}
        feeds[SYMBOLS[-1]]["ts"]=NOW-6000
        with patch.object(self.rt.quotes,"snapshot",side_effect=lambda s:feeds[s]),patch.object(gpt,"_post",return_value=output()) as post:
            key=await advisory.observe_openai(self.svc,self.rt.quotes)
            with self.assertRaises(ValueError):
                await advisory.observe_openai(self.svc,self.rt.quotes)
            post.assert_called_once()
            prompt=post.call_args.args[0]["input"]
            self.assertNotIn("private_field",prompt)
            self.assertNotIn("cash",prompt)
            record=json.loads(prompt)
            self.assertEqual(len(record["observations"]),3)
            self.assertEqual(len(record["strategies"]),6)
            self.assertIn("intrahour",record["observations"][SYMBOLS[0]])
            self.assertNotIn("intrahour",record["observations"][SYMBOLS[-1]])
        public=self.rt.status()["advice"]["recent"][0]
        self.assertEqual(public["id"],key)
        self.assertNotIn("input",public)
        self.assertEqual(public["entry"],CLOSE+HOUR)
        self.assertEqual(public["target"],CLOSE+25*HOUR)
        self.assertEqual(len(public["answer"]["snapshot"]),2)
        self.assertFalse(self.svc.listing())
        self.clock.return_value=(NOW+25*HOUR)*1_000_000
        self.publish(265)
        advisory.score(self.svc)
        self.assertEqual(advisory.summary(self.svc.db)["scored"],1)
        advisory.verify(self.svc.db)

    async def test_drop_crossed_or_changed_candles(self):
        bars=gpt.hourly(self.svc.market)
        with patch.object(gpt,"_post",return_value=output()):
            result=await gpt.classify(bars)
        result["input"]["marketsHash"]="unrelated"
        with self.assertRaises(ValueError):
            advisory.store_openai(self.svc,result)

        def advance(body):
            self.clock.return_value=(NOW+HOUR)*1_000_000
            return output()
        with patch.object(gpt,"_post",side_effect=advance),self.assertRaises(ValueError):
            await gpt.classify(bars)
        self.assertFalse(advisory.summary(self.svc.db)["count"])

    async def test_next_real_close_once_no_hourly_backfill_or_portfolio_action(self):
        with self.assertRaises(ValueError):
            self.rt.set_observation_window(True)
        self.rt.set_observation_window(6)
        self.assertFalse(self.rt.observation_due())
        self.clock.return_value=(CLOSE+HOUR+10000)*1_000_000
        self.assertFalse(self.rt.observation_due())
        self.clock.return_value=(NOW+HOUR)*1_000_000
        self.publish(241)
        with patch.object(gpt,"_post",return_value=output()) as post,patch.object(self.rt,"_tick") as tick:
            self.rt.observe_if_due()
            self.rt.observe_if_due()
            await asyncio.gather(*list(self.rt.tasks))
            self.assertEqual(advisory.summary(self.svc.db)["count"],1)
            self.assertFalse(self.rt.observation_due())
            post.assert_called_once()
            tick.assert_not_called()
            self.clock.return_value=(NOW+7*HOUR)*1_000_000
            self.rt.observe_if_due()
            self.assertIsNone(self.rt.observation_window)
            post.assert_called_once()
            self.assertFalse(self.svc.listing())

    async def test_failed_attempt_is_not_auto_retried_and_can_cancel(self):
        self.rt.set_observation_window(1)
        self.clock.return_value=(NOW+HOUR)*1_000_000
        self.publish(241)
        with patch.object(gpt,"_post",side_effect=gpt.ModelError("模拟超时")) as post:
            self.rt.observe_if_due()
            await asyncio.gather(*list(self.rt.tasks))
            self.rt.observe_if_due()
            post.assert_called_once()
            self.assertIsNone(self.rt.observation_window)
            self.assertEqual(next(iter(self.rt.jobs.values()))["state"],"failed")
            self.assertEqual(advisory.summary(self.svc.db)["count"],0)
        self.rt.set_observation_window(24)
        self.assertIsNone(self.rt.set_observation_window(0)["window"])
        self.rt.auto=False
        with self.assertRaises(ValueError):
            self.rt.set_observation_window(1)

    async def test_observation_only_sync_never_ticks_a_book(self):
        with patch.object(self.svc.market,"sync") as sync,patch.object(self.svc,"tick") as tick:
            self.rt._sync(30,observe_only=True)
            sync.assert_called_once_with(30)
            tick.assert_not_called()

    async def test_monitor_synchronizes_stale_data_then_observes_without_paper(self):
        self.rt.set_observation_window(6)
        # Three closes passed while offline. Only the newest complete period is eligible.
        self.clock.return_value=(NOW+3*HOUR)*1_000_000
        def sync(days):
            self.publish(243)
        attempt=self.rt.observe_if_due
        def finish_cycle():
            attempt()
            self.rt.stopping.set()
        with patch.object(self.svc.market,"sync",side_effect=sync) as fetch, \
                patch.object(self.rt,"observe_if_due",side_effect=finish_cycle), \
                patch.object(self.rt,"_tick") as tick,patch.object(gpt,"_post",return_value=output()) as post:
            await asyncio.wait_for(self.rt._monitor(),timeout=5)
            await asyncio.gather(*list(self.rt.tasks))
            tick.assert_not_called()
            fetch.assert_called_once_with(30)
            post.assert_called_once()
        self.assertIsNone(self.rt.error)
        self.assertEqual(self.rt.observation_window["next"],CLOSE+4*HOUR)
        self.assertEqual(advisory.summary(self.svc.db)["recent"][0]["ts"],CLOSE+3*HOUR)
        self.assertFalse(self.svc.listing())
