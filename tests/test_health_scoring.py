import unittest

from app.health_scoring import HARD_GATES, HEALTH_PRIORITY, MANDATORY, SCORE_RULES, evaluate_health, select_health


class HealthScoringTests(unittest.TestCase):
    def setUp(self):
        self.evidence = {key: True for rules in SCORE_RULES.values() for key in rules}
        self.evidence.update({key: True for key in MANDATORY})
        self.evidence["veto"] = False
        self.pe = {"current": 15, "historical_mean": 20}

    def test_scoring_and_mandatory_trigger(self):
        result = evaluate_health(self.evidence, self.pe)
        self.assertEqual((result["fase1_score"], result["fase2_score"], result["score_total"]), (30, 70, 100))
        self.assertEqual(sum(sum(rules.values()) for rules in SCORE_RULES.values()), 100)
        self.assertEqual(result["breakdown"], {
            "financial": 15, "valuation": 7.5, "environment": 7.5,
            "market_context": 15, "relative_strength": 35, "liquidity": 20,
        })
        self.assertTrue(result["eligible"])
        for key in MANDATORY:
            with self.subTest(key=key):
                result = evaluate_health({**self.evidence, key: False}, self.pe)
                self.assertFalse(result["eligible"])
                self.assertIn(key, result["reason"])
                if key in ("trend_15m_bullish", "price_above_vwap"):
                    self.assertEqual(result["score_total"], 100)
                    self.assertFalse(result["hard_gates"][key])

    def test_missing_and_invalid_values_are_not_zero_or_eligible(self):
        for pe in (None, {}, {"current": float("nan"), "historical_mean": 20}):
            with self.subTest(pe=pe):
                result = evaluate_health(self.evidence, pe)
                self.assertIsNone(result["score_total"])
                self.assertIsNone(result["eligible"])
                self.assertIn("pe_below_historical_mean", result["missing"])
        result = evaluate_health({**self.evidence, "veto": None}, self.pe)
        self.assertIsNone(result["eligible"])

    def test_binary_veto_and_score_threshold(self):
        result = evaluate_health({"veto": True}, None)
        self.assertEqual(result["score_total"], 0)
        self.assertFalse(result["eligible"])
        evidence = {key: False for rules in SCORE_RULES.values() for key in rules}
        evidence.update({key: True for key in MANDATORY})
        evidence["veto"] = False
        result = evaluate_health(evidence, self.pe)
        self.assertLess(result["score_total"], 60)
        self.assertIn("score_insuficiente", result["reason"])
        self.assertFalse(result["eligible"])

    def test_exact_threshold_is_eligible(self):
        evidence = dict(self.evidence)
        for category in ("financial", "valuation", "environment"):
            for key in SCORE_RULES[category]:
                evidence[key] = False
        evidence.update({"rvol_at_least_1_5": False, "rvol_at_least_2": False})
        result = evaluate_health(evidence, {"current": 21, "historical_mean": 20})
        self.assertEqual(result["score_total"], 60)
        self.assertTrue(result["eligible"])

    def test_priority_blocks_unknown_and_only_falls_back_when_all_rejected(self):
        gates = {key: True for key in HARD_GATES}
        rejected = {"eligible": False, "score_total": 55, "veto": False, "missing": [], "hard_gates": gates}
        approved = {"eligible": True, "score_total": 85, "veto": False, "missing": [], "hard_gates": gates}
        evaluations = {ticker: rejected for ticker in HEALTH_PRIORITY}
        evaluations["MRK"] = approved
        evaluations["JNJ"] = approved
        self.assertEqual(select_health(evaluations)["ticker"], "MRK")
        evaluations["ABBV"] = {"eligible": None}
        self.assertEqual(select_health(evaluations)["status"], "blocked")
        evaluations = {ticker: rejected for ticker in HEALTH_PRIORITY}
        self.assertEqual(select_health(evaluations)["status"], "etf_fallback")
        del evaluations["UNH"]
        self.assertEqual(select_health(evaluations)["status"], "blocked")

    def test_selects_highest_score_before_using_priority_for_ties(self):
        gates = {key: True for key in HARD_GATES}
        rejected = {"eligible": False, "score_total": 55, "veto": False, "missing": [], "hard_gates": gates}
        evaluations = {ticker: dict(rejected) for ticker in HEALTH_PRIORITY}
        evaluations["LLY"].update({"eligible": True, "score_total": 65})
        evaluations["ABBV"].update({"eligible": True, "score_total": 82})
        self.assertEqual(select_health(evaluations)["ticker"], "ABBV")
        evaluations["LLY"]["score_total"] = 82
        self.assertEqual(select_health(evaluations)["ticker"], "LLY")
        evaluations["JNJ"]["hard_gates"] = {**gates, "price_above_vwap": None}
        self.assertEqual(select_health(evaluations)["status"], "blocked")

    def test_priority_rejects_malformed_or_contradictory_evaluations(self):
        gates = {key: True for key in HARD_GATES}
        accepted = {"eligible": True, "score_total": 60, "veto": False, "missing": [], "hard_gates": gates}
        for changes in ({"score_total": 59}, {"score_total": float("nan")}, {"score_total": True},
                        {"score_total": 101}, {"veto": True}, {"veto": None},
                        {"missing": ["spread_ok"]}, {"missing": None},
                        {"hard_gates": {**gates, "price_above_vwap": False}}, {"hard_gates": None}):
            with self.subTest(changes=changes):
                evaluations = {ticker: {"eligible": False, "score_total": 55, "veto": False,
                                        "missing": [], "hard_gates": gates} for ticker in HEALTH_PRIORITY}
                evaluations["LLY"] = {**accepted, **changes}
                result = select_health(evaluations)
                self.assertEqual(result["status"], "blocked")
        rejection = {"eligible": False, "score_total": 0, "veto": True, "missing": [], "hard_gates": gates}
        self.assertEqual(select_health({ticker: rejection for ticker in HEALTH_PRIORITY})["status"], "etf_fallback")
        self.assertEqual(select_health({ticker: {**rejection, "missing": ["spread_ok"]}
                                        for ticker in HEALTH_PRIORITY})["status"], "blocked")
        result = select_health({"LLY": {**rejection, "score_total": 5}})
        self.assertEqual(result["status"], "blocked")
        incomplete = {"eligible": False, "score_total": 55, "veto": False,
                      "missing": ["rvol_at_least_one"], "hard_gates": gates}
        result = select_health({"LLY": incomplete, "ABBV": accepted})
        self.assertEqual(result["status"], "blocked")

    def test_contradictory_rvol_thresholds_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "RVOL"):
            evaluate_health({**self.evidence, "rvol_at_least_1_5": False}, self.pe)


if __name__ == "__main__":
    unittest.main()
