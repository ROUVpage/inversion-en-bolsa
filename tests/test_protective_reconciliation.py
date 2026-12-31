import unittest
from unittest.mock import Mock

from app.main import reconcile_protective_orders


def protective_order(order_id, *, qty="0.5", filled_qty="0", stop="99", side="sell", status="new"):
    return {
        "id": order_id, "symbol": "LLY", "side": side, "status": status,
        "qty": qty, "filled_qty": filled_qty, "stop_price": stop,
    }


class ProtectiveReconciliationTests(unittest.TestCase):
    def test_missing_order_requires_protection_before_entry(self):
        plan = reconcile_protective_orders("LLY", "0.5", "99", [])
        self.assertEqual(plan["cancel_order_ids"], [])
        self.assertEqual(plan["desired_protective_order"], {
            "symbol": "LLY", "side": "sell", "qty": "0.5", "stop_price": "99",
        })
        self.assertTrue(plan["submit_protective_order"])
        self.assertTrue(plan["entry_blocked"])

    def test_stale_and_duplicate_orders_cancel_before_replacement(self):
        orders = [
            protective_order("old", stop="98"),
            protective_order("duplicate", stop="98"),
        ]
        plan = reconcile_protective_orders("LLY", "0.5", "99", orders)
        self.assertEqual(plan["cancel_order_ids"], ["old", "duplicate"])
        self.assertFalse(plan["submit_protective_order"])
        self.assertTrue(plan["entry_blocked"])
        self.assertIsNotNone(plan["desired_protective_order"])

        confirmed = reconcile_protective_orders("LLY", "0.5", "99", [])
        self.assertTrue(confirmed["submit_protective_order"])
        changed_position = reconcile_protective_orders("LLY", "0.3", "99", [])
        self.assertEqual(changed_position["desired_protective_order"]["qty"], "0.3")

        for order in (
            protective_order("wrong-side", side="buy"),
            protective_order("wrong-qty", qty="0.4"),
            protective_order("fully-filled", qty="0.5", filled_qty="0.5"),
        ):
            with self.subTest(order=order["id"]):
                result = reconcile_protective_orders("LLY", "0.5", "99", [order])
                self.assertEqual(result["cancel_order_ids"], [order["id"]])
                self.assertFalse(result["submit_protective_order"])

        no_position = reconcile_protective_orders("LLY", "0", "99", orders)
        self.assertIsNone(no_position["desired_protective_order"])
        self.assertEqual(no_position["cancel_order_ids"], ["old", "duplicate"])
        self.assertTrue(no_position["entry_blocked"])

    def test_valid_order_is_kept_with_tolerance_and_remaining_quantity(self):
        valid = protective_order("valid", qty="0.7", filled_qty="0.2", stop="99.00005")
        plan = reconcile_protective_orders("LLY", "0.5", "99", [valid])
        self.assertEqual(plan["keep_order_id"], "valid")
        self.assertEqual(plan["cancel_order_ids"], [])
        self.assertIsNone(plan["desired_protective_order"])
        self.assertFalse(plan["entry_blocked"])
        self.assertFalse(plan["submit_protective_order"])

        duplicate = protective_order("duplicate")
        plan = reconcile_protective_orders("LLY", "0.5", "99", [valid, duplicate])
        self.assertEqual(plan["keep_order_id"], "valid")
        self.assertEqual(plan["cancel_order_ids"], ["duplicate"])
        self.assertTrue(plan["entry_blocked"])

    def test_failed_or_pending_cancellation_blocks_submission(self):
        order = protective_order("old", stop="98")
        gateway = Mock()
        gateway.cancel_order.side_effect = RuntimeError("cancelación no confirmada")
        initial = reconcile_protective_orders("LLY", "0.5", "99", [order])
        failures = {}
        for order_id in initial["cancel_order_ids"]:
            try:
                gateway.cancel_order(order_id)
            except RuntimeError as error:
                failures[order_id] = str(error)
        plan = reconcile_protective_orders("LLY", "0.5", "99", [order], failed_cancellations=failures)
        if plan["submit_protective_order"]:
            gateway.submit_native_stop()
        self.assertEqual(plan["failed_cancellations"], {"old": "cancelación no confirmada"})
        self.assertEqual(plan["cancel_order_ids"], [])
        self.assertTrue(plan["entry_blocked"])
        gateway.submit_native_stop.assert_not_called()

        pending = reconcile_protective_orders("LLY", "0.5", "99", [
            protective_order("old", stop="98", status="pending_cancel"),
        ])
        self.assertEqual(pending["waiting_order_ids"], ["old"])
        self.assertFalse(pending["submit_protective_order"])
        self.assertTrue(pending["entry_blocked"])

        for field, value in (("symbol", "ABBV"), ("filled_qty", "NaN")):
            with self.subTest(field=field):
                invalid = protective_order("invalid")
                invalid[field] = value
                with self.assertRaises(ValueError):
                    reconcile_protective_orders("LLY", "0.5", "99", [invalid])


if __name__ == "__main__":
    unittest.main()
