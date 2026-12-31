import json
import unittest
from datetime import datetime
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from app.health_position_monitor import (
    ENABLE_PARTIAL_TP,
    ENABLE_TRAILING_STOP,
    RISK_CONFIG,
    plan_health_position,
    serialize_health_result,
)


class HealthPositionMonitorTests(unittest.TestCase):
    def setUp(self):
        self.verify_protection = Mock(return_value={"verified": True, "reason": None})

    def test_initial_stop_is_the_nearest_valid_level(self):
        for ticker, expected in (
            ("LLY", 98.75), ("UNH", 99.0), ("ABBV", 99.15),
            ("MRK", 99.25), ("JNJ", 99.35),
        ):
            with self.subTest(ticker=ticker):
                plan = plan_health_position(
                    ticker, 100, 100, orb_low=None, vwap=None,
                    protection=self.verify_protection(),
                )
                self.assertEqual(plan["initial_stop"], expected)
        plan = plan_health_position(
            "LLY", 100, 100, orb_low=99.5, vwap=99.8,
            protection=self.verify_protection(),
        )
        self.assertEqual(plan["initial_stop"], 99.8)
        invalid_levels = plan_health_position(
            "LLY", 100, 100, orb_low=101, vwap=100,
            protection=self.verify_protection(),
        )
        self.assertEqual(invalid_levels["initial_stop"], 98.75)
        with self.assertRaises(ValueError):
            plan_health_position("LLY", 100, 100, orb_low=float("nan"), vwap=None,
                                 protection=self.verify_protection())

    def test_trailing_starts_after_threshold_and_never_loosens(self):
        self.assertTrue(ENABLE_TRAILING_STOP)
        exact = plan_health_position(
            "LLY", 100, 101.5, orb_low=99.6, vwap=99.2,
            protection=self.verify_protection(),
        )
        self.assertFalse(exact["trailing_active"])
        self.assertEqual(exact["stop_loss"], 99.6)

        raised = plan_health_position(
            "LLY", 100, 101, orb_low=99.6, vwap=99.2, high_water_price=102,
            protection=self.verify_protection(),
        )
        self.assertTrue(raised["trailing_active"])
        self.assertEqual(raised["stop_loss"], 100.47)
        self.assertEqual(raised["action"], "HOLD")

        triggered = plan_health_position(
            "LLY", 100, 100.4, orb_low=99.6, vwap=99.2,
            high_water_price=raised["high_water_price"], prior_stop=raised["stop_loss"],
            protection=self.verify_protection(),
        )
        self.assertEqual(triggered["stop_loss"], 100.47)
        self.assertEqual(triggered["action"], "CLOSE_STOP")
        disabled = plan_health_position(
            "LLY", 100, 101, orb_low=99.6, vwap=99.2, high_water_price=102,
            prior_stop=100.47, enable_trailing=False, protection=self.verify_protection(),
        )
        self.assertFalse(disabled["trailing_active"])
        self.assertEqual(disabled["stop_loss"], 100.47)

    def test_double_price_closes_even_if_protection_is_unverified(self):
        self.assertFalse(ENABLE_PARTIAL_TP)
        self.assertFalse(RISK_CONFIG["ENABLE_X2_TRAILING"])
        verify_protection = Mock(return_value={"verified": False, "reason": "Stop no confirmado"})
        below = plan_health_position(
            "LLY", 100, 199.99, orb_low=99.5, vwap=99.0,
            protection=verify_protection(), enable_trailing=False,
        )
        self.assertEqual(below["action"], "HOLD")
        plan = plan_health_position(
            "LLY", 100, 200, orb_low=99.5, vwap=99.0,
            protection=verify_protection(),
        )
        self.assertEqual(plan["take_profit_x2"], 200)
        self.assertEqual(plan["action"], "CLOSE_TAKE_PROFIT_X2")
        self.assertFalse(plan["x2_trailing_active"])
        self.assertFalse(plan["protection_verified"])
        self.assertEqual(plan["protection_reason"], "Stop no confirmado")
        self.assertEqual(verify_protection.call_count, 2)
        with self.assertRaises(ValueError):
            plan_health_position("LLY", 100, 200, orb_low=None, vwap=None,
                                 protection={"verified": False})

    def test_x2_trailing_raises_stop_and_closes_only_when_crossed(self):
        with patch.dict(RISK_CONFIG, {"ENABLE_X2_TRAILING": True}):
            def evaluate(price, previous=None):
                return plan_health_position(
                    "LLY", 100, price, orb_low=99.5, vwap=99.8,
                    high_water_price=previous["high_water_price"] if previous else None,
                    prior_stop=previous["stop_loss"] if previous else None,
                    protection=self.verify_protection(),
                )

            first = evaluate(200)
            self.assertTrue(first["x2_trailing_active"])
            self.assertEqual((first["action"], first["stop_loss"]), ("HOLD", 195))
            raised = evaluate(220, first)
            self.assertEqual((raised["action"], raised["stop_loss"]), ("HOLD", 213.4))
            retraced = evaluate(214, raised)
            self.assertEqual((retraced["action"], retraced["stop_loss"]), ("HOLD", 213.4))
            triggered = evaluate(213.4, retraced)
            self.assertEqual((triggered["action"], triggered["stop_loss"]), ("X2_TRAILING_STOP", 213.4))
            gap = evaluate(190, raised)
            self.assertEqual((gap["action"], gap["stop_loss"]), ("X2_TRAILING_STOP", 213.4))

            prior = plan_health_position(
                "LLY", 100, 200, orb_low=None, vwap=None, prior_stop=198,
                protection=self.verify_protection(),
            )
            self.assertEqual((prior["action"], prior["stop_loss"]), ("HOLD", 198))

    def test_invalid_x2_config_or_config_keys_as_tickers_are_rejected(self):
        with patch.dict(RISK_CONFIG, {"ENABLE_X2_TRAILING": True, "X2_TRAIL_PCT": 1}):
            with self.assertRaisesRegex(ValueError, "configuración"):
                plan_health_position("LLY", 100, 200, orb_low=None, vwap=None,
                                     protection=self.verify_protection())
        with self.assertRaisesRegex(ValueError, "Ticker"):
            plan_health_position("ENABLE_X2_TRAILING", 100, 200, orb_low=None, vwap=None,
                                 protection=self.verify_protection())

    def test_audit_result_uses_confirmed_complete_fills_and_local_times(self):
        et = ZoneInfo("America/New_York")
        opened_at = datetime(2026, 12, 23, 9, 45, tzinfo=et)
        closed_at = datetime(2026, 12, 23, 15, 52, tzinfo=et)
        entries = [{"qty": 0.1, "price": 100}, {"qty": 0.2, "price": 101}]
        exits = [{"qty": 0.1, "price": 200}, {"qty": 0.2, "price": 202}]
        result = serialize_health_result(
            "LLY", entries, exits, opened_at=opened_at, closed_at=closed_at,
            exit_reason="TAKE_PROFIT_X2", score_total=85, eur_per_usd=0.92,
        )
        payload = json.loads(json.dumps({"resultado_final": result}, allow_nan=False))
        record = payload["resultado_final"]
        self.assertEqual(record["result_usd"], 30.2)
        self.assertEqual(record["result_pct"], 100.0)
        self.assertEqual(record["result_eur"], 27.78)
        self.assertFalse(record["fees_included"])
        self.assertEqual(record["capital_deployed_usd"], 30.2)
        self.assertEqual(record["closed_at_et"], "2026-12-23T15:52:00-05:00")
        self.assertEqual(record["closed_at_cet"], "2026-12-23T21:52:00+01:00")
        self.assertEqual(record["exit_fills"], exits)
        self.assertEqual(record["exit_reason"], "TAKE_PROFIT_X2")

        with self.assertRaisesRegex(ValueError, "cierre total"):
            serialize_health_result("LLY", entries, exits[:1], opened_at=opened_at,
                                    closed_at=closed_at, exit_reason="TAKE_PROFIT_X2")
        with self.assertRaises(ValueError):
            serialize_health_result("LLY", entries, exits, opened_at=opened_at.replace(tzinfo=None),
                                    closed_at=closed_at, exit_reason="TAKE_PROFIT_X2")

        spring_open = datetime(2026, 3, 17, 9, 45, tzinfo=et)
        spring_close = datetime(2026, 3, 17, 16, 5, tzinfo=et)
        loss = serialize_health_result(
            "LLY", [{"qty": 1, "price": 100}], [{"qty": 1, "price": 98}],
            opened_at=spring_open, closed_at=spring_close, exit_reason="STOP_LOSS", score_total=0,
        )
        self.assertEqual((loss["result_usd"], loss["result_pct"]), (-2.0, -2.0))
        self.assertIsNone(loss["result_eur"])
        self.assertEqual(loss["closed_at_cet"], "2026-03-17T21:05:00+01:00")


if __name__ == "__main__":
    unittest.main()
