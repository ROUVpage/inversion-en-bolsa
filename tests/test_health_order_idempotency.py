import unittest
from datetime import date
from unittest.mock import Mock

from app.health_scoring import HARD_GATES, HEALTH_PRIORITY
from app.main import plan_health_order


def evaluations(*eligible):
    return {
        ticker: {
            "eligible": ticker in eligible, "score_total": 85 if ticker in eligible else 55,
            "veto": False, "missing": [], "ready": True, "trading_safe": True,
            "missing_fields": [], "source_fallbacks": {},
            "hard_gates": {key: True for key in HARD_GATES},
        }
        for ticker in HEALTH_PRIORITY
    }


class HealthOrderPlanTests(unittest.TestCase):
    def setUp(self):
        self.day = date(2026, 12, 23)

    def test_unverified_protection_blocks_without_burning_key(self):
        verify_partial_fill_protection = Mock(return_value=False)
        keys = set()
        plan = plan_health_order(evaluations("LLY"), self.day, keys, verify_partial_fill_protection())
        self.assertEqual(plan["action"], "BLOCK")
        self.assertFalse(plan["burn_idempotency"])
        self.assertFalse(plan["allow_etf_fallback"])
        self.assertIn("protección", plan["audit_reason"].lower())
        self.assertEqual(keys, set())
        verify_partial_fill_protection.assert_called_once_with()

    def test_verified_protection_plans_only_first_eligible_ticker(self):
        verify_partial_fill_protection = Mock(return_value=True)
        keys = set()
        plan = plan_health_order(evaluations("ABBV", "MRK"), self.day, keys, verify_partial_fill_protection())
        self.assertEqual(plan, {
            "action": "BUY_HEALTH", "ticker": "ABBV", "burn_idempotency": True,
            "allow_etf_fallback": False, "audit_reason": None,
        })
        self.assertEqual(keys, set())
        verify_partial_fill_protection.assert_called_once_with()

        at_threshold = evaluations("ABBV")
        at_threshold["LLY"].update({"veto": True, "score_total": 0})
        at_threshold["ABBV"]["score_total"] = 60
        self.assertEqual(plan_health_order(at_threshold, self.day, keys, True)["ticker"], "ABBV")

    def test_existing_date_and_ticker_skip_duplicate(self):
        verify_partial_fill_protection = Mock(return_value=True)
        keys = {("2026-12-23", "LLY")}
        plan = plan_health_order(evaluations("LLY"), self.day, keys, verify_partial_fill_protection())
        self.assertEqual(plan["action"], "SKIP_DUPLICATE")
        self.assertEqual(plan["ticker"], "LLY")
        self.assertFalse(plan["burn_idempotency"])
        self.assertFalse(plan["allow_etf_fallback"])
        self.assertEqual(keys, {("2026-12-23", "LLY")})

        other_day = plan_health_order(evaluations("LLY"), date(2026, 12, 24), keys, True)
        self.assertEqual(other_day["action"], "BUY_HEALTH")
        other_ticker = plan_health_order(evaluations("ABBV"), self.day, keys, True)
        self.assertEqual(other_ticker["action"], "BLOCK")
        self.assertFalse(other_ticker["allow_etf_fallback"])

    def test_plans_highest_score_before_priority(self):
        assessments = evaluations("LLY", "ABBV")
        assessments["LLY"]["score_total"] = 65
        assessments["ABBV"]["score_total"] = 82
        plan = plan_health_order(assessments, self.day, set(), True)
        self.assertEqual((plan["action"], plan["ticker"]), ("BUY_HEALTH", "ABBV"))
        self.assertFalse(plan["allow_etf_fallback"])

    def test_fallback_requires_complete_safe_evaluation_and_no_prior_health_buy(self):
        self.assertEqual(plan_health_order(evaluations(), self.day, set(), True)["action"], "ETF_FALLBACK")
        self.assertTrue(plan_health_order(evaluations(), self.day, set(), True)["allow_etf_fallback"])
        incomplete = evaluations()
        incomplete["JNJ"]["ready"] = False
        fallback_source = evaluations("LLY")
        fallback_source["LLY"]["source_fallbacks"] = {"price": "yahoo"}
        invalid_score = evaluations("LLY")
        invalid_score["LLY"]["score_total"] = float("nan")
        invalid_lower_priority = evaluations("LLY")
        invalid_lower_priority["MRK"]["score_total"] = float("nan")
        for data, protection, keys in (
            (incomplete, True, set()),
            (evaluations(), False, set()),
            (evaluations(), True, {("2026-12-23", "LLY")}),
            (fallback_source, True, set()),
            (invalid_score, True, set()),
            (invalid_lower_priority, True, set()),
        ):
            with self.subTest(data=data, protection=protection, keys=keys):
                result = plan_health_order(data, self.day, keys, protection)
                self.assertEqual(result["action"], "BLOCK")
                self.assertFalse(result["allow_etf_fallback"])
                self.assertFalse(result["burn_idempotency"])

        for invalid in ({("2026-12-99", "LLY")}, {("2026-12-23", "QLD")}):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    plan_health_order(evaluations("LLY"), self.day, invalid, True)


if __name__ == "__main__":
    unittest.main()
