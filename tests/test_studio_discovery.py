"""Isolated offline research. No network or credentials."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridge"))
from test_studio_engine import fixture
from app.studio import discovery
from app.studio.ledger import Conflict, IntegrityError
from app.studio.market import DEFAULT_RULES, HOUR, SYMBOLS, DataError, digest, now_ms
from app.studio.service import Service
from app.studio.strategies import new_config


def proposal(key="gpt1", symbol=SYMBOLS[1], window=24, **changes):
    spec = dict(id="trend", symbol=symbol, weight=80, window=window)
    return key, "突破观察", new_config(dict(books=[spec], **changes))


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.service = Service(tmp.name)
        self.db = self.service.db
        self.end = 20000 * discovery.DAY
        self.series = fixture(960, self.end // HOUR - 960)
        self.publish(self.series)

    def publish(self, series):
        self.service.market.publish(series, dict(rules=DEFAULT_RULES, ts=now_ms()))

    def test_legacy_empty_and_complete_journal(self):
        self.assertIsNone(discovery.latest(self.db))
        self.assertEqual(discovery.history(self.db), [])
        discovery.verify(self.db)
        with self.assertRaises(ValueError):
            discovery.get(self.db, "research-1")
        result = discovery.run(self.service, 30)
        self.assertEqual((result["end"], result["count"], result["totalTrials"]), (self.end, 17, 17))
        self.assertEqual(result["split"], self.end - 9 * discovery.DAY)
        self.assertEqual(result["test"]["bars"], 9 * 24)
        self.assertTrue(result["verified"])
        self.assertFalse(result["overlap"])
        self.assertEqual(result["proposed"], 0)
        self.assertGreater(result["threshold"], 3)
        self.assertEqual(result["verdict"], "rejected")
        self.assertTrue(result["reasons"])
        trials = result["trials"]
        self.assertEqual(len(trials), 17)
        self.assertEqual(len({digest(t["config"]) for t in trials}), 17)
        self.assertEqual(sum(t["status"] == "selected" for t in trials), 1)
        self.assertEqual(max(trials, key=lambda t: t["score"])["name"], result["selected"])
        self.assertTrue(all(t["train"]["bars"] == 21 * 24 for t in trials))
        self.assertTrue(all(t["train"]["trace"] for t in trials))
        self.assertEqual(result, discovery.get(self.db, result["id"]))
        self.assertEqual(result, discovery.latest(Service(self.service.root).db))
        self.assertEqual(self.db.runs(), [])
        self.assertEqual(self.db.reports(), [])
        discovery.verify(self.db)

    def test_repeated_day_never_requests_proposal_or_retests(self):
        report = discovery.run(self.service, 30)
        self.publish(fixture(969, self.end // HOUR - 960))
        proposal_call = Mock(side_effect=AssertionError)
        with patch.object(discovery, "simulate", side_effect=AssertionError):
            self.assertEqual(discovery.run(self.service, 30, propose=proposal_call), report)
            with self.assertRaises(Conflict):
                discovery.run(self.service, 31, propose=proposal_call)
        proposal_call.assert_not_called()
        self.assertEqual(len(discovery.history(self.db)), 1)

    def test_trial_count_overlapping_windows_audit_and_corruption(self):
        first = discovery.run(self.service, 30)
        self.publish(fixture(984, self.end // HOUR - 960))
        second = discovery.run(self.service, 30)
        self.assertEqual(second["totalTrials"], 34)
        self.assertGreater(second["threshold"], first["threshold"])
        self.assertTrue(second["overlap"])
        self.assertEqual(discovery.get(self.db, first["id"]), first)
        latest = discovery.history(self.db, limit=1)
        self.assertEqual([x["id"] for x in latest], [second["id"]])
        self.assertNotIn("trials", latest[0])
        discovery.verify(self.db)
        with self.db.transaction(True) as conn:
            conn.execute("DELETE FROM discoveries WHERE end_ms=?", (self.end,))
        with self.assertRaises(IntegrityError):
            discovery.verify(self.db)
        with self.db.transaction(True) as conn:
            conn.execute("UPDATE discoveries SET body='{}'")
        for reader in (discovery.verify, discovery.latest, discovery.history):
            with self.assertRaises(IntegrityError):
                reader(self.db)

    def test_backup_and_restore_keep_all_trials_and_reject_damage(self):
        from app.studio.backup import backup, restore
        report = discovery.run(self.service, 30)
        path = self.service.root / "study.zip"
        backup(self.service, path)
        restored = Service(restore(path, self.service.root / "restored"))
        self.assertEqual(discovery.latest(restored.db), report)
        with self.db.transaction(True) as conn:
            conn.execute("UPDATE discoveries SET checksum='damaged'")
        with self.assertRaises(IntegrityError):
            backup(self.service, self.service.root / "damaged.zip")

    def test_holdout_price_does_not_affect_selection_or_prompt(self):
        observed = []

        def propose(train, split):
            self.assertEqual(set(train), set(SYMBOLS))
            self.assertEqual(split, self.end - 9 * discovery.DAY)
            for rows in train.values():
                self.assertEqual(len(rows), 200)
                self.assertEqual(rows[-1].t + HOUR, split)
                self.assertTrue(all(b.t < split for b in rows))
            observed.append(digest(train))
            train.clear()
            return [proposal(), proposal("gpt2"), proposal("gpt3", SYMBOLS[0], 60)]

        first = discovery.run(self.service, 30, propose=propose)
        self.assertEqual((first["requested"], first["proposed"], first["count"]), (3, 2, 19))
        self.assertEqual(first["trials"][-1]["source"], "gpt")
        with tempfile.TemporaryDirectory() as folder:
            altered = Service(folder)
            for symbol, bars in self.series.items():
                for i, b in enumerate(bars):
                    if b.t >= first["split"]:
                        bars[i] = b._replace(c=b.c * 2, h=b.h * 2)
            altered.market.publish(self.series, dict(rules=DEFAULT_RULES, ts=now_ms()))
            other = discovery.run(altered, 30, propose=propose)
        self.assertEqual(observed[0], observed[1])
        for key in ("trials", "trainHash", "selected", "split"):
            self.assertEqual(first[key], other[key])
        self.assertNotEqual(first["historyHash"], other["historyHash"])
        self.assertNotEqual(first["test"]["trace"], other["test"]["trace"])

    def test_proposal_cannot_override_risk_or_costs_and_input_is_bounded(self):
        for ideas in ([], [proposal(window=72)], [proposal(perOrder=85)], [proposal(feeBps=0)],
                      [proposal(delay=2)], [proposal("gpt5")], [proposal(), proposal()]):
            with self.assertRaises(ValueError):
                discovery.run(self.service, 30, propose=lambda *_: ideas)
        self.assertIsNone(discovery.latest(self.db))
        proposal_call = Mock()
        for days in (True, 0, 30.0, 731):
            with self.assertRaises(ValueError):
                discovery.run(self.service, days, propose=proposal_call)
        with self.assertRaises(DataError):
            discovery.run(self.service, 180, propose=proposal_call)
        proposal_call.assert_not_called()
        self.assertEqual(self.db.runs(), [])

    def test_failed_candidates_never_disappear_and_no_winner_never_passes(self):
        with patch.object(discovery, "simulate", side_effect=ValueError("private details")):
            report = discovery.run(self.service, 30)
        self.assertEqual(report["verdict"], "rejected")
        self.assertIsNone(report["test"])
        self.assertIsNone(report["selected"])
        self.assertFalse(report["verified"])
        self.assertTrue(all(row["status"] == "failed" for row in report["trials"]))
        self.assertNotIn("private details", str(report))
        discovery.verify(self.db)

    def test_replay_mismatch_stops_holdout_without_trying_another_winner(self):
        simulate = discovery.simulate
        calls = []

        def divergent(*args, **kwargs):
            result = simulate(*args, **kwargs)
            if kwargs.get("stepped"):
                calls.append(args[0])
                result.rows[-1]["equity"] += 1
            return result

        with patch.object(discovery, "simulate", side_effect=divergent):
            report = discovery.run(self.service, 30)
        self.assertFalse(report["verified"])
        self.assertEqual(report["verdict"], "rejected")
        self.assertIsNone(report["test"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(sum(bool(t["error"]) for t in report["trials"]), 1)

    def test_independent_fill_pricing_detects_missing_slippage(self):
        result = discovery.simulate(new_config({}), self.series)
        fill = next(e for e in result.events if e["kind"] == "fill")
        self.assertGreater(fill["slippage"], 0)
        fill["slippage"] = 0
        with self.assertRaisesRegex(IntegrityError, "滑点"):
            discovery._stats(result, self.series)

    def test_equivalent_generated_plan_is_not_counted_twice(self):
        duplicate = new_config(dict(books=[dict(id="revert", symbol=SYMBOLS[0], window=36, weight=80)]))
        report = discovery.run(self.service, 30, propose=lambda *_: [("gpt1", "均值回归", duplicate)])
        self.assertEqual((report["requested"], report["proposed"], report["count"]), (1, 0, 17))
        self.assertFalse(any(t["error"] for t in report["trials"]))

    def test_one_in_process_job_never_nests_another_paid_callback(self):
        nested = Mock(side_effect=AssertionError)

        def propose(*_):
            with self.assertRaises(Conflict):
                discovery.run(self.service, 30, propose=nested)
            return [proposal()]

        self.assertEqual(discovery.run(self.service, 30, propose=propose)["proposed"], 1)
        nested.assert_not_called()
