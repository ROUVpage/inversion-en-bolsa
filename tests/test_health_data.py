import copy
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.health_data import adapt_health_data
from app.health_scoring import SCORE_RULES


class HealthDataTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 23, 9, 47, tzinfo=ZoneInfo("America/New_York"))
        stamp = self.now.isoformat()
        self.market = {
            "price": {"value": 100, "as_of": stamp},
            "spread": {"bid": 99.99, "ask": 100, "as_of": stamp},
            "orb_15m": {"open": 98, "high": 101, "low": 97, "close": 100, "complete": True, "as_of": stamp},
            "vwap": {"value": 99, "as_of": stamp},
            "rvol": {"value": 1.2, "as_of": stamp},
            "pdh": {"value": 105, "as_of": stamp},
            "pdl": {"value": 95, "as_of": stamp},
        }
        self.arguments = {
            "alpaca": self.market, "yahoo": {},
            "evidence": {key: True for rules in SCORE_RULES.values() for key in rules},
            "evidence_as_of": stamp,
            "pe": {"current": 15, "historical_mean": 20, "current_as_of": stamp},
            "veto_sources": {
                name: {"veto": False, "checked_at": stamp, "coverage_hours": 48}
                for name in ("sec_8k", "yahoo_news", "fda")
            },
            "max_spread_pct": 0.08, "mode": "fixture",
        }

    def test_complete_fixture_is_ready_but_not_trading_safe(self):
        result = adapt_health_data("LLY", self.now, **self.arguments)
        self.assertTrue(result["ready"])
        self.assertEqual(result["missing_fields"], [])
        self.assertFalse(result["trading_safe"])
        self.assertEqual(result["evaluation"]["score_total"], 90)

    def test_rvol_thresholds_are_cumulative_at_the_exact_boundaries(self):
        for rvol, score in ((0.99, 85), (1.0, 90), (1.49, 90), (1.5, 95), (1.99, 95), (2.0, 100)):
            with self.subTest(rvol=rvol):
                arguments = copy.deepcopy(self.arguments)
                arguments["alpaca"]["rvol"]["value"] = rvol
                result = adapt_health_data("LLY", self.now, **arguments)
                self.assertEqual(result["evaluation"]["score_total"], score)
                self.assertTrue(result["ready"])

    def test_missing_rvol_cannot_be_substituted_by_evidence(self):
        arguments = copy.deepcopy(self.arguments)
        del arguments["alpaca"]["rvol"]
        result = adapt_health_data("LLY", self.now, **arguments)
        self.assertFalse(result["ready"])
        self.assertIsNone(result["evaluation"]["score_total"])
        self.assertIn("rvol", result["missing_fields"])

    def test_missing_field_blocks_and_valid_fallback_is_recorded(self):
        arguments = copy.deepcopy(self.arguments)
        del arguments["alpaca"]["price"]
        missing = adapt_health_data("LLY", self.now, **arguments)
        self.assertFalse(missing["ready"])
        self.assertIn("price", missing["missing_fields"])
        arguments["yahoo"]["price"] = copy.deepcopy(self.market["price"])
        fallback = adapt_health_data("LLY", self.now, **arguments)
        self.assertTrue(fallback["ready"])
        self.assertEqual(fallback["source_fallbacks"], {"price": "yahoo"})
        self.assertFalse(fallback["trading_safe"])

    def test_stale_data_and_incomplete_veto_coverage_are_blocked(self):
        arguments = copy.deepcopy(self.arguments)
        arguments["alpaca"]["spread"]["as_of"] = (self.now - timedelta(seconds=31)).isoformat()
        arguments["veto_sources"]["sec_8k"]["coverage_hours"] = 24
        result = adapt_health_data("LLY", self.now, **arguments)
        self.assertFalse(result["ready"])
        self.assertIn("spread", result["missing_fields"])
        self.assertIn("veto_sources.sec_8k", result["missing_fields"])

    def test_unh_requires_cms_and_live_fallback_cannot_authorize_trading(self):
        arguments = copy.deepcopy(self.arguments)
        self.assertIn("veto_sources.cms", adapt_health_data("UNH", self.now, **arguments)["missing_fields"])
        arguments["veto_sources"]["cms"] = {
            "veto": False, "checked_at": self.now.isoformat(), "coverage_hours": 48,
        }
        arguments["mode"] = "live"
        arguments["yahoo"]["price"] = arguments["alpaca"].pop("price")
        result = adapt_health_data("UNH", self.now, **arguments)
        self.assertTrue(result["ready"])
        self.assertFalse(result["trading_safe"])

    def test_anomalous_spread_is_contrasted_with_fallback(self):
        arguments = copy.deepcopy(self.arguments)
        arguments["yahoo"]["spread"] = copy.deepcopy(self.market["spread"])
        arguments["alpaca"]["spread"]["bid"] = 90
        result = adapt_health_data("LLY", self.now, **arguments)
        self.assertTrue(result["ready"])
        self.assertEqual(result["source_fallbacks"], {"spread": "yahoo"})
        self.assertFalse(result["trading_safe"])

    def test_orb_observed_before_0945_is_not_complete(self):
        arguments = copy.deepcopy(self.arguments)
        arguments["alpaca"]["orb_15m"]["as_of"] = self.now.replace(hour=9, minute=44, second=59).isoformat()
        result = adapt_health_data("LLY", self.now, **arguments)
        self.assertFalse(result["ready"])
        self.assertIn("orb_15m", result["missing_fields"])


if __name__ == "__main__":
    unittest.main()
