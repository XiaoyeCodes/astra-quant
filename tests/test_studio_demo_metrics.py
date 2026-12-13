"""Pure in-memory UTA demo receipt fixtures. No exchange or credential access."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from studio_demo_metrics import summarize


def receipt(key="1", symbol="BTCUSDT", side="buy", qty="0.0002", value="20",
            fee="0.02", currency="USDT", phase="filled", count=1):
    payload = dict(clientOid="order-" + key, category="SPOT", symbol=symbol, side=side)
    return dict(account="never include in summary", plan=dict(payload=payload), phase=phase,
                filled=qty, value=value, fees={currency: fee} if fee is not None else {},
                execIds=[f"{key}-{i}" for i in range(count)])


class DemoMetricsTests(unittest.TestCase):
    def test_no_orders_or_no_fills_have_zero_contribution(self):
        for rows in ([], [receipt(phase="cancelled", qty="0", value="0", fee=None, count=0)]):
            result = summarize(rows, {})
            self.assertEqual(result["orders"], len(rows))
            self.assertEqual(result["filledOrders"], 0)
            self.assertEqual(result["fills"], 0)
            self.assertEqual(result["netUSDT"], "0")
            self.assertEqual(result["fees"], {})
            self.assertIsNone(result["reason"])

    def test_cashflow_and_marked_position_move_after_base_and_quote_fees(self):
        rows = [receipt(fee="0.0000002", currency="BTC", count=2),
                receipt("2", side="sell", qty="0.0001", value="11", fee="0.011", phase="cancelled"),
                receipt("3", "ETHUSDT", qty="0.005", value="10", fee="0.01"),
                receipt("4", "SOLUSDT", qty="0.1", value="10", fee="0.0001", currency="SOL")]
        original = deepcopy(rows)
        marks = {"BTCUSDT": "100000.00", "ETHUSDT": "2100", "SOLUSDT": "101.0"}
        result = summarize(rows, marks)
        self.assertEqual(rows, original)
        self.assertEqual(result["orders"], 4)
        self.assertEqual(result["filledOrders"], 4)
        self.assertEqual(result["fills"], 5)
        self.assertEqual(result["fees"], {"BTC": "0.0000002", "USDT": "0.021", "SOL": "0.0001"})
        self.assertEqual(result["deltas"], dict(USDT="-29.021", BTC="0.0000998", ETH="0.005", SOL="0.0999"))
        # -29.021 + 9.98 + 10.50 + 10.0899
        self.assertEqual(result["netUSDT"], "1.5489")
        self.assertEqual(result["unresolved"], 0)
        self.assertNotIn("never include", json.dumps(result, allow_nan=False))
        self.assertIsNone(result["reason"])

    def test_fully_offset_quantities_do_not_require_a_mark(self):
        rows = [receipt(), receipt("2", side="sell", value="22", fee="0.022")]
        result = summarize(rows, {})
        self.assertEqual(result["deltas"]["BTC"], "0")
        self.assertEqual(result["netUSDT"], "1.958")
        self.assertEqual(result["marks"], {})

    def test_disposal_without_window_buy_is_valued_as_a_negative_asset_change(self):
        result = summarize([receipt(side="sell", fee="0.02")], {"BTCUSDT": "120000"})
        self.assertEqual(result["netUSDT"], "-4.02")
        self.assertEqual(result["deltas"]["BTC"], "-0.0002")

    def test_unconfirmed_intent_or_partial_fill_withholds_contribution(self):
        pending = receipt("2")
        for key in ("execIds", "fees", "filled", "value"):
            del pending[key]
        for phase in ("accepted", "cancel_requested", "unknown", "live", "new"):
            pending["phase"] = phase
            result = summarize([receipt(phase="partially_filled"), pending], {"BTCUSDT": "100000"})
            self.assertEqual(result["orders"], 2)
            self.assertEqual(result["filledOrders"], 1)
            self.assertEqual(result["fills"], 1)
            self.assertEqual(result["unresolved"], 2)
            self.assertIsNone(result["netUSDT"])
            self.assertIn("终态", result["reason"])

    def test_missing_invalid_and_nonfinite_marks_are_never_coerced_to_zero(self):
        for price in (None, "0", "-1", "", "NaN", "Infinity", "1e100000", "x"):
            result = summarize([receipt()], {"BTCUSDT": price})
            self.assertIsNone(result["netUSDT"])
            self.assertIn("BTCUSDT", result["reason"])
            json.dumps(result, allow_nan=False)

    def test_unknown_or_ambiguous_fees_remain_signed_and_never_become_income(self):
        for row in (receipt(currency="BGB"), receipt(fee="-0.012"), receipt(fee=None)):
            result = summarize([row], {"BTCUSDT": "100000", "BGBUSDT": "4"})
            self.assertEqual(result["fees"], row["fees"])
            self.assertIsNone(result["netUSDT"])
            self.assertIsNone(result["deltas"])
            self.assertIn("手续费", result["reason"])

    def test_bad_symbol_missing_execution_or_duplicate_receipt_fails_closed(self):
        for rows in ([receipt(symbol="DOGEUSDT")], [receipt(count=0)], [receipt(), receipt()]):
            result = summarize(rows, {"BTCUSDT": "100000", "DOGEUSDT": "1"})
            self.assertIsNone(result["netUSDT"])
            self.assertTrue(result["reason"])

    def test_decimal_precision_survives_aggregation(self):
        rows = [receipt(qty="0.00001", value="1", currency="BTC", fee="0.000000000000000001")]
        self.assertEqual(summarize(rows, {"BTCUSDT": "100000"})["netUSDT"], "-0.0000000000001")
