import json
import threading
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from app.alpaca_client import AlpacaGateway
from app.health_data import adapt_health_data
from app.health_scoring import HARD_GATES, SCORE_RULES
from fastapi import HTTPException

from app.main import AutomaticManager, AutomaticModeRequest, DailyAutopilot, EntryDataUnavailableError, EntryVetoError, ExecutionManager, _assert_etf_fallback, _eligible_results, _health_assessment, _orb_candidates, _recommend, automatic_configure


ET = ZoneInfo("America/New_York")


def et(hour, minute):
    return datetime(2026, 12, 23, hour, minute, tzinfo=ET)


def orb_market():
    missing = {"last_price": None, "spread_pct": None, "ask": None, "or_complete": False, "OR_High": None, "vwap": None}
    available = {"last_price": 100.0, "spread_pct": 0.01, "ask": 100.01, "or_complete": True, "OR_High": 101.0, "open_0930": 99.0, "close_0945": 100.0, "vwap": 99.5}
    return {"symbols": {"QLD": dict(available), "TLT": dict(available), "USO": dict(missing), "KRE": dict(missing)}}


def orb_indicators():
    return {
        "qld_change_pct": 0.2, "qld_above_vwap": True,
        "tlt_change_pct": 0.2, "tlt_above_vwap": True, "cpi_pce_actual_pp": 0.2,
        "hy_spread_change_bps": 0, "us10y_fred_change_bps": 0, "wti_fred_change_pct": 0,
    }


def assessment_result(eligible):
    return {
        "ready": True, "trading_safe": True, "missing_fields": [], "source_fallbacks": {},
        "market": {},
        "evaluation": {"eligible": eligible, "score_total": 85 if eligible else 55, "veto": False, "missing": [],
                       "hard_gates": {key: True for key in HARD_GATES}},
    }


def source_contract(ticker, now, *, eligible=False, missing=None, fallback=False, weaker=False):
    stamp = now.isoformat()
    market = {
        "price": {"value": 100, "as_of": stamp},
        "spread": {"bid": 99.99, "ask": 100, "as_of": stamp},
        "orb_15m": {"open": 98, "high": 101, "low": 97, "close": 100, "complete": True, "as_of": stamp},
        "vwap": {"value": 99, "as_of": stamp}, "rvol": {"value": 1.2, "as_of": stamp},
        "pdh": {"value": 105, "as_of": stamp}, "pdl": {"value": 95, "as_of": stamp},
    }
    if missing:
        del market[missing]
    yahoo = {"price": market.pop("price")} if fallback else {}
    source_names = ("sec_8k", "yahoo_news", "fda", "cms") if ticker == "UNH" else ("sec_8k", "yahoo_news", "fda")
    evidence = {key: eligible for rules in SCORE_RULES.values() for key in rules}
    if weaker:
        evidence["outperforms_xlv"] = False
    return adapt_health_data(
        ticker, now, alpaca=market, yahoo=yahoo,
        evidence=evidence,
        evidence_as_of=stamp,
        pe={"current": 15 if eligible else 25, "historical_mean": 20, "current_as_of": stamp},
        veto_sources={name: {"veto": False, "checked_at": stamp, "coverage_hours": 48} for name in source_names},
        max_spread_pct=0.08,
    )


class AutoSafetyTests(unittest.TestCase):
    def test_incomplete_health_cache_blocks_fallback_without_inventing_a_score(self):
        with TemporaryDirectory() as directory, patch("app.main.STATE_ROOT", Path(directory)):
            evaluations, selection = _health_assessment(et(9, 47))
        self.assertEqual(selection["status"], "blocked")
        self.assertTrue(all(item["eligible"] is None for item in evaluations.values()))
        self.assertTrue(all(item["score_total"] is None for item in evaluations.values()))
        for item in evaluations.values():
            self.assertFalse(item["ready"])
            self.assertEqual(item["source_fallbacks"], {})
            self.assertTrue({"orb_15m", "vwap", "spread", "rvol", "pdh", "pdl", "price",
                             "veto_sources.sec_8k"}.issubset(item["missing_fields"]))

    def test_incomplete_health_inputs_block_even_when_scores_appear_eligible(self):
        approved = {"eligible": True, "score_total": 85, "veto": False, "missing": []}
        with TemporaryDirectory() as directory, patch("app.main.STATE_ROOT", Path(directory)), \
             patch("app.health_data.evaluate_health", return_value=approved.copy()), \
             patch("app.main.GATEWAY") as gateway:
            evaluations, selection = _health_assessment(et(9, 47))
            self.assertEqual(selection["status"], "blocked")
            self.assertFalse(evaluations["LLY"]["ready"])
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {"capital_usd": 30, "ticker": "QLD", "session_id": "test", "entry_orders": []}
            gateway.is_fractionable.return_value = True
            gateway.get_open_orders.return_value = []
            gateway.get_open_positions.return_value = []
            with patch.object(manager, "_now_et", return_value=et(9, 47)):
                with self.assertRaises(EntryDataUnavailableError):
                    manager._submit_buy(1, 100, "PHASE2", False)
            gateway.submit_limit_buy.assert_not_called()

    def test_injected_provider_blocks_unsafe_data_and_audits_reason(self):
        for scenario in ("missing", "fallback"):
            with self.subTest(scenario=scenario), TemporaryDirectory() as directory, \
                 patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
                 patch("app.main.STATE_ROOT", Path(directory)), patch("app.main.GATEWAY") as gateway, \
                 patch("app.main.EXECUTION") as execution:
                fetcher = MagicMock(side_effect=lambda ticker, now: source_contract(
                    ticker, now, missing="vwap" if ticker == "LLY" and scenario == "missing" else None,
                    fallback=ticker == "LLY" and scenario == "fallback",
                ))
                automatic = AutomaticManager(health_fetcher=fetcher)
                automatic.state["enabled"] = True
                execution._now_et.return_value = et(9, 47)
                execution._parse_et.side_effect = lambda value: datetime.strptime(value, "%H:%M:%S").time()
                execution._is_active.return_value = False
                execution.state = {}
                gateway.status.return_value = {"configured": True, "paper": True}
                gateway.is_trading_day.return_value = True
                automatic._tick()
                self.assertEqual(automatic.state["health_priority"]["status"], "blocked")
                execution.start.assert_not_called()
                gateway.submit_limit_buy.assert_not_called()
                with patch("app.main.AUTOMATIC", automatic):
                    DailyAutopilot().write_phase3_audit(et(16, 5))
                records = json.loads((Path(directory) / "data" / "audit_log.json").read_text(encoding="utf-8"))
                if scenario == "missing":
                    self.assertIn("vwap", records[0]["missing_fields"])
                else:
                    self.assertEqual(records[0]["missing_fields"], [])
                self.assertIsNotNone(records[0]["motivo_bloqueo"])

    def test_injected_provider_selection_blocks_etfs_and_unprotected_health_order(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.STATE_ROOT", Path(directory)), patch("app.main.GATEWAY") as gateway, \
             patch("app.main.EXECUTION") as execution:
            fetcher = MagicMock(side_effect=lambda ticker, now: source_contract(
                ticker, now, eligible=ticker in ("LLY", "ABBV"), weaker=ticker == "LLY",
            ))
            automatic = AutomaticManager(health_fetcher=fetcher)
            automatic.state["enabled"] = True
            execution._now_et.return_value = et(9, 47)
            execution._parse_et.side_effect = lambda value: datetime.strptime(value, "%H:%M:%S").time()
            execution._is_active.return_value = False
            gateway.status.return_value = {"configured": True, "paper": True}
            gateway.is_trading_day.return_value = True
            automatic._tick()
            self.assertEqual(automatic.state["health_priority"]["ticker"], "ABBV")
            self.assertTrue(automatic.state["health_evaluations"]["LLY"]["eligible"])
            self.assertGreater(automatic.state["health_evaluations"]["ABBV"]["score_total"],
                               automatic.state["health_evaluations"]["LLY"]["score_total"])
            execution.start.assert_not_called()
            gateway.submit_limit_buy.assert_not_called()

    def test_injected_provider_enables_etf_fallback_only_for_complete_rejections(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.STATE_ROOT", Path(directory)), patch("app.main.GATEWAY") as gateway, \
             patch("app.main.EXECUTION") as execution, patch("app.main.MARKET") as market, \
             patch("app.main._orb_candidates", return_value=({
                 "QLD": {"ticker": "QLD", "score_total": 70, "state": "Operable"},
                 "TLT": {"ticker": "TLT", "score_total": 85, "state": "Operable"},
             }, [])):
            fetcher = MagicMock(side_effect=lambda ticker, now: source_contract(ticker, now))
            automatic = AutomaticManager(health_fetcher=fetcher)
            automatic.state["enabled"] = True
            execution._now_et.return_value = et(9, 47)
            execution._parse_et.side_effect = lambda value: datetime.strptime(value, "%H:%M:%S").time()
            execution._is_active.return_value = False
            execution.start.return_value = {"started": True}
            gateway.status.return_value = {"configured": True, "paper": True}
            gateway.is_trading_day.return_value = True
            market.snapshot.return_value = orb_market()
            market.eligible.return_value = True
            with patch.object(automatic, "_entry_indicators", return_value=orb_indicators()):
                automatic._tick()
                automatic._tick()
                restarted = AutomaticManager(health_fetcher=fetcher)
                restarted.state["enabled"] = True
                restarted._tick()
            self.assertEqual(automatic.state["health_priority"]["status"], "etf_fallback")
            execution.start.assert_called_once()
            self.assertEqual(execution.start.call_args.args[0].ticker, "TLT")
            self.assertEqual(automatic.state["last_entry_session"], "2026-12-23")

    def test_etf_ranking_uses_configured_priority_only_to_break_score_ties(self):
        results = {
            "TLT": {"ticker": "TLT", "score_total": 85, "state": "Operable"},
            "QLD": {"ticker": "QLD", "score_total": 85, "state": "Operable"},
            "USO": {"ticker": "USO", "score_total": 90, "state": "En Veto"},
        }
        self.assertEqual(_recommend(results, {}), "QLD")
        results["TLT"]["score_total"] = 86
        self.assertEqual(_recommend(results, {}), "TLT")
        results["TLT"]["score_total"] = float("nan")
        with self.assertRaises(ValueError):
            _recommend(results, {})

    def test_injected_provider_is_checked_again_before_etf_order(self):
        with TemporaryDirectory() as directory, patch("app.main.STATE_ROOT", Path(directory)), \
             patch("app.main.GATEWAY") as gateway:
            eligible = {"value": False}
            fetcher = lambda ticker, now: assessment_result(eligible["value"] and ticker == "LLY")
            automatic = AutomaticManager(health_fetcher=fetcher)
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {"capital_usd": 30, "ticker": "QLD", "session_id": "test", "entry_orders": []}
            gateway.is_fractionable.return_value = True
            gateway.get_open_orders.return_value = []
            gateway.get_open_positions.return_value = []
            _assert_etf_fallback(et(9, 47), fetcher)
            eligible["value"] = True
            with patch("app.main.AUTOMATIC", automatic), patch.object(manager, "_now_et", return_value=et(9, 47)):
                with self.assertRaises(EntryDataUnavailableError):
                    manager._submit_buy(1, 100, "PHASE2", False)
            gateway.submit_limit_buy.assert_not_called()
            self.assertIsNone(manager.state["entry_submission_pending"])

    def test_health_buy_is_blocked_until_execution_and_risk_are_integrated(self):
        with TemporaryDirectory() as directory, patch("app.main.GATEWAY") as gateway:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {"ticker": "LLY", "capital_usd": 30, "entry_orders": []}
            with self.assertRaisesRegex(EntryDataUnavailableError, "riesgo de Salud"):
                manager._submit_buy(1, 100, "PHASE2", False)
            gateway.submit_limit_buy.assert_not_called()

    def test_final_etf_submission_requires_health_fallback_and_regular_session(self):
        decisions = [
            (et(8, 32), [False] * 5, False),
            (et(9, 47), [None, False, False, False, False], False),
            (et(9, 47), [True, False, False, False, False], False),
            (et(9, 47), [False] * 5, True),
        ]
        for now, eligibility, allowed in decisions:
            with self.subTest(now=now, eligibility=eligibility), TemporaryDirectory() as directory, \
                 patch("app.main.GATEWAY") as gateway, \
                 patch("app.main.STATE_ROOT", Path(directory)), \
                 patch("app.main.adapt_health_data", side_effect=[
                     assessment_result(value) for value in eligibility
                 ]):
                manager = ExecutionManager(Path(directory) / "paper.json")
                manager.state = {"capital_usd": 30, "ticker": "QLD", "session_id": "test", "entry_orders": []}
                gateway.is_fractionable.return_value = True
                gateway.get_open_orders.return_value = []
                gateway.get_open_positions.return_value = []
                gateway.submit_limit_buy.return_value = {"id": "entry", "legs": []}
                with patch.object(manager, "_now_et", return_value=now):
                    if allowed:
                        self.assertTrue(manager._submit_buy(1, 100, "PHASE2", False))
                    else:
                        with self.assertRaises(EntryDataUnavailableError):
                            manager._submit_buy(1, 100, "PHASE2", False)
                        self.assertIsNone(manager.state["entry_submission_pending"])
                self.assertEqual(gateway.submit_limit_buy.call_count, int(allowed))

    def test_automatic_manager_only_starts_etfs_after_health_rejection(self):
        for eligibility, allowed in (([True, False, False, False, False], False),
                                     ([None, False, False, False, False], False),
                                     ([False] * 5, True)):
            with self.subTest(eligibility=eligibility), TemporaryDirectory() as directory, \
                 patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
                 patch("app.main.STATE_ROOT", Path(directory)), patch("app.main.GATEWAY") as gateway, \
                 patch("app.main.EXECUTION") as execution, patch("app.main.MARKET") as market, \
                 patch("app.main.adapt_health_data", side_effect=[
                     assessment_result(value) for value in eligibility
                 ] * 2), \
                 patch("app.main._orb_candidates", return_value=({"QLD": {"score_total": 85, "state": "Operable"}}, [])), \
                 patch("app.main._recommend", return_value="QLD"):
                manager = AutomaticManager()
                manager.state.update({"enabled": True, "last_entry_session": None})
                execution._now_et.return_value = et(9, 47)
                execution._parse_et.side_effect = lambda value: datetime.strptime(value, "%H:%M:%S").time()
                execution._is_active.return_value = False
                execution.start.return_value = {"started": True}
                gateway.status.return_value = {"configured": True, "paper": True}
                gateway.is_trading_day.return_value = True
                market.snapshot.return_value = orb_market()
                market.eligible.return_value = True
                with patch.object(manager, "_entry_indicators", return_value=orb_indicators()):
                    manager._tick()
                self.assertEqual(execution.start.call_count, int(allowed))
                if not allowed:
                    self.assertEqual(manager.state["last_status"], "LIQUIDEZ")

    def test_removed_price_change_filters_allow_qld_and_kre(self):
        indicators = {**orb_indicators(), "qld_change_pct": -1, "kre_change_pct": -1,
                      "us10y_fred_change_bps": 1}
        market = orb_market()
        market["symbols"]["KRE"] = dict(market["symbols"]["QLD"])
        candidates, waiting = _orb_candidates(indicators, market, {}, ["QLD", "KRE"])
        self.assertEqual(set(candidates), {"QLD", "KRE"})
        self.assertEqual(waiting, [])

    def test_low_score_log_contains_price_evidence_and_only_score_reason(self):
        indicators = {**orb_indicators(), "hy_spread_change_bps": 1, "qld_news_score": 10}
        market = orb_market()
        market["symbols"]["QLD"].update({
            "trade_at": "2026-12-23T09:46:30-05:00", "price_age_seconds": 35.5,
        })
        rejected = {}
        with self.assertLogs("uvicorn.error", level="INFO") as logs:
            candidates, waiting = _orb_candidates(indicators, market, rejected, ["QLD"])
        self.assertEqual(candidates, {})
        self.assertEqual(waiting, [])
        self.assertIn("score_insuficiente: macro=45 + news=10 = 55 < 60", rejected["QLD"])
        line = "\n".join(logs.output)
        for expected in ("'price': 100.0", "'vwap': 99.5", f"'price_vs_vwap_pct': {(100.0 / 99.5 - 1) * 100}",
                         "'price_timestamp': '2026-12-23T09:46:30-05:00'",
                         "'price_age_seconds': 35.5", "score_insuficiente"):
            self.assertIn(expected, line)

    def test_entry_needs_both_score_and_mandatory_requirements(self):
        high = {**orb_indicators(), "qld_news_score": 35}
        low = {**orb_indicators(), "hy_spread_change_bps": 1, "qld_news_score": 10}
        cases = [
            ("score and requirements", high, {}, True),
            ("red candle", high, {"close_0945": 98}, False),
            ("below vwap", high, {"vwap": 100.5}, False),
            ("score below threshold", low, {}, False),
        ]
        for name, indicators, changes, enters in cases:
            with self.subTest(name):
                market = orb_market()
                market["symbols"]["QLD"].update(changes)
                candidates, _ = _orb_candidates(indicators, market, {}, ["QLD"])
                self.assertEqual("QLD" in candidates, enters)

    def test_news_veto_blocks_entry_despite_high_score(self):
        indicators = {**orb_indicators(), "qld_news_score": 35}
        self.assertEqual(_eligible_results(indicators, orb_market())["QLD"]["score_total"], 100)
        with TemporaryDirectory() as directory, patch("app.main._require_entry_state"), \
             patch("app.main.EXECUTION.recovery_checked", True), patch("app.main.EXECUTION.recovery_error", None):
            manager = AutomaticManager()
            manager.indicators_path = Path(directory) / "auto_indicators.json"
            manager.indicators_path.write_text(json.dumps({
                "updated_at_et": et(9, 46).isoformat(), "veto_breaking_news": True, "indicators": indicators,
            }), encoding="utf-8")
            with self.assertRaisesRegex(EntryVetoError, "Veto de noticias"):
                manager._entry_indicators(et(9, 47), orb_market())
    def test_corrupt_paper_state_does_not_reset_execution(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "paper_execution.json"
            path.write_text("{", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "paper_execution.json"):
                ExecutionManager(path)

    def test_corrupt_automatic_state_does_not_reset_session_guard(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "automatic_state.json").write_text("{", encoding="utf-8")
            with patch("app.main.STATE_ROOT", root):
                with self.assertRaisesRegex(ValueError, "automatic_state.json"):
                    AutomaticManager()

    def test_saved_paper_budget_is_capped_and_api_rejects_higher_amounts(self):
        from pydantic import ValidationError

        with TemporaryDirectory() as directory, patch("app.main.STATE_ROOT", Path(directory)):
            path = Path(directory) / "automatic_state.json"
            path.write_text(json.dumps({"capital_usd": 10000, "last_entry_session": "2026-12-24"}),
                            encoding="utf-8")
            manager = AutomaticManager()
            self.assertEqual(manager.state["capital_usd"], 30)
            self.assertEqual(manager.state["last_entry_session"], "2026-12-24")
            with self.assertRaises(ValidationError):
                AutomaticModeRequest(enabled=True, capital_usd=30.01)

    def test_paper_restart_reconciliation_requires_clean_account_when_state_is_missing(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("automatic_state.json", "daily_state.json"):
                (root / name).write_text("{}", encoding="utf-8")
            manager = ExecutionManager(root / "paper_execution.json", root / "trades_log.json")
            with patch("app.main.STATE_ROOT", root), \
                 patch("app.main.STATE_STARTUP_MISSING", set()), \
                 patch("app.main.GATEWAY") as gateway:
                gateway.status.return_value = {"configured": True, "paper": True, "connected": True}
                gateway.get_open_orders.return_value = []
                gateway.get_open_positions.return_value = []
                self.assertTrue(manager.reconcile_on_startup())
                self.assertTrue(manager.recovery_checked)
                gateway.get_open_orders.return_value = [{
                    "id": "broker-order", "client_order_id": "manual-order",
                }]
                self.assertFalse(manager.reconcile_on_startup())
                self.assertIn("sin ejecución Paper persistida", manager.recovery_error)

    def test_paper_start_cannot_exceed_authorized_cap(self):
        from app.main import ExecutionStartRequest

        manager = ExecutionManager()
        manager.recovery_checked = True
        request = ExecutionStartRequest(
            ticker="QLD", score_total=80, capital_usd=31, eur_per_usd=0.92,
            indicators={}, mode="paper", confirmed=True,
        )
        with self.assertRaisesRegex(HTTPException, "límite Paper"):
            manager.start(request)

    @patch("app.main._assert_etf_fallback", lambda now: None)
    def test_fractional_buy_rounds_down_within_each_phase_budget(self):
        with TemporaryDirectory() as directory, patch("app.main.GATEWAY") as gateway:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "capital_usd": 30, "ticker": "QLD", "session_id": "fractional-session",
                "entry_orders": [],
            }
            gateway.is_fractionable.return_value = True
            gateway.get_open_orders.return_value = []
            gateway.get_open_positions.return_value = []
            gateway.submit_limit_buy.return_value = {"id": "entry", "legs": []}

            self.assertTrue(manager._submit_buy(0.5, 100.05, "PHASE1", True, native_stop_pct=-3))

            args = gateway.submit_limit_buy.call_args.args
            quantity = args[1]
            self.assertEqual(quantity, 0.149925037)
            self.assertLessEqual(quantity * args[2], 15)
            self.assertIsNone(args[5])
            gateway.is_fractionable.assert_called_once_with("QLD")

    def test_fractional_buy_fails_closed_if_asset_or_minimum_is_unsupported(self):
        with TemporaryDirectory() as directory, patch("app.main.GATEWAY") as gateway:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "capital_usd": 30, "ticker": "QLD", "session_id": "fractional-session",
                "entry_orders": [],
            }
            gateway.is_fractionable.return_value = False

            self.assertFalse(manager._submit_buy(0.5, 100.05, "PHASE1", True))
            self.assertIn("no permite fracciones", manager.state["last_error"])
            gateway.submit_limit_buy.assert_not_called()

            self.assertFalse(manager._submit_buy(0.01, 100.05, "PHASE2", False))
            self.assertIn("mínimo de 1 USD", manager.state["last_error"])
            gateway.is_fractionable.assert_called_once_with("QLD")

    def test_only_assets_with_complete_fresh_data_can_be_candidates(self):
        indicators = orb_indicators()
        market = {"symbols": {
            "QLD": {"last_price": 100, "spread_pct": 0.01, "vwap": 99.5},
            "USO": {"last_price": None, "spread_pct": 0.01},
            "KRE": {"last_price": None, "spread_pct": None},
            "TLT": {"last_price": None, "spread_pct": None},
        }}
        results = _eligible_results(indicators, market)
        self.assertEqual(list(results), ["QLD"])
        self.assertEqual(results["QLD"]["state"], "Operable")
        market["symbols"]["QLD"]["last_price"] = None
        self.assertEqual(_eligible_results(indicators, market), {})

    def test_orb_rejects_valid_failure_once_but_waits_for_other_assets(self):
        indicators = orb_indicators()
        market = orb_market()
        market["symbols"]["QLD"]["close_0945"] = 98
        market["symbols"]["TLT"]["last_price"] = None
        rejected = {}
        candidates, missing = _orb_candidates(indicators, market, rejected, ["QLD", "TLT"])
        self.assertEqual(candidates, {})
        self.assertEqual(missing, ["TLT"])
        self.assertIn("QLD", rejected)
        market["symbols"]["QLD"]["close_0945"] = 100
        market["symbols"]["TLT"]["last_price"] = 100
        candidates, missing = _orb_candidates(indicators, market, rejected, ["QLD", "TLT"])
        self.assertEqual(list(candidates), ["TLT"])
        self.assertEqual(missing, [])

    def test_orb_accepts_score_equal_to_sixty(self):
        market = orb_market()
        with patch("app.main.calculate_asset", return_value={"state": "Operable", "score_total": 60}):
            candidates, missing = _orb_candidates(orb_indicators(), market, {}, ["QLD"])
        self.assertIn("QLD", candidates)
        self.assertEqual(missing, [])

    def test_orb_requires_green_opening_candle_and_price_above_vwap(self):
        for opening, closing, vwap, expected in ((99, 100, 99.5, True), (100, 99, 99.5, False),
                                                  (99, 100, 100, False), (100, 100, 99.5, False)):
            with self.subTest(opening=opening, closing=closing, vwap=vwap):
                market = orb_market()
                market["symbols"]["QLD"].update({"open_0930": opening, "close_0945": closing, "vwap": vwap})
                rejected = {}
                candidates, waiting = _orb_candidates(orb_indicators(), market, rejected, ["QLD"])
                self.assertEqual("QLD" in candidates, expected)
                self.assertEqual("QLD" in rejected, not expected)
                self.assertEqual(waiting, [])

    def test_orb_waits_for_missing_trend_or_regular_vwap(self):
        for field in ("open_0930", "close_0945", "vwap"):
            market = orb_market()
            market["symbols"]["QLD"][field] = None
            rejected = {}
            candidates, waiting = _orb_candidates(orb_indicators(), market, rejected, ["QLD"])
            self.assertEqual(candidates, {})
            self.assertEqual(waiting, ["QLD"])
            self.assertEqual(rejected, {})

    def test_orb_waits_for_wide_spread_then_accepts_the_limit(self):
        market = orb_market()
        market["symbols"]["QLD"]["spread_pct"] = 0.1
        rejected = {}
        candidates, waiting = _orb_candidates(orb_indicators(), market, rejected, ["QLD"])
        self.assertEqual(candidates, {})
        self.assertEqual(waiting, ["QLD"])
        self.assertNotIn("QLD", rejected)
        market["symbols"]["QLD"]["spread_pct"] = 0.08
        candidates, waiting = _orb_candidates(orb_indicators(), market, rejected, ["QLD"])
        self.assertIn("QLD", candidates)
        self.assertEqual(waiting, [])

    def test_orb_rejects_other_failed_conditions_even_with_wide_spread(self):
        market = orb_market()
        market["symbols"]["QLD"].update({"spread_pct": 0.1, "close_0945": 98})
        rejected = {}
        candidates, waiting = _orb_candidates(orb_indicators(), market, rejected, ["QLD"])
        self.assertEqual(candidates, {})
        self.assertEqual(waiting, [])
        self.assertIn("QLD", rejected)

    def test_orb_still_rejects_veto_with_wide_spread(self):
        market = orb_market()
        market["symbols"]["QLD"]["spread_pct"] = 0.1
        indicators = {**orb_indicators(), "nfp_actual_k": -1}
        rejected = {}
        candidates, waiting = _orb_candidates(indicators, market, rejected, ["QLD"])
        self.assertEqual(candidates, {})
        self.assertEqual(waiting, [])
        self.assertIn("Veto activo: NFP", rejected["QLD"])

    def test_uso_waits_for_its_stricter_spread_limit(self):
        market = orb_market()
        market["symbols"]["USO"] = dict(market["symbols"]["QLD"], spread_pct=0.05)
        indicators = {
            "uso_change_pct": 0.1, "uso_above_vwap": True,
            "wti_fred_change_pct": 0.1, "uso_spread_pct": 0.05,
            "hy_spread_change_bps": 0, "cpi_pce_actual_pp": 0.2,
        }
        rejected = {}
        candidates, waiting = _orb_candidates(indicators, market, rejected, ["USO"])
        self.assertEqual(candidates, {})
        self.assertEqual(waiting, ["USO"])
        self.assertNotIn("USO", rejected)
        market["symbols"]["USO"]["spread_pct"] = 0.03
        indicators["uso_spread_pct"] = 0.03
        candidates, waiting = _orb_candidates(indicators, market, rejected, ["USO"])
        self.assertIn("USO", candidates)
        self.assertEqual(waiting, [])

    @patch("app.main._assert_etf_fallback", lambda now: None)
    def test_orb_missing_data_then_one_real_submission(self):
        from app.main import ExecutionStartRequest

        with TemporaryDirectory() as directory, patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.STATE_ROOT", Path(directory)), patch("app.main._require_entry_state"), \
             patch("app.main.AUTOMATIC") as automatic, patch("app.main.GATEWAY") as gateway, \
             patch("app.main.MARKET") as market:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.recovery_checked = True
            gateway.status.return_value = {"configured": True}
            gateway.is_paper = True
            gateway.has_open_positions.return_value = False
            gateway.get_open_orders.return_value = []
            gateway.get_open_positions.return_value = []
            gateway.is_fractionable.return_value = True
            gateway.submit_limit_buy.return_value = {"id": "entry", "legs": []}
            market.item_eligible.side_effect = lambda item: bool(item and item["last_price"] is not None and item["spread_pct"] is not None and item["spread_pct"] <= 0.08)
            automatic.state = {"enabled": True}
            automatic._entry_indicators.return_value = orb_indicators()
            request = ExecutionStartRequest(
                ticker="QLD", score_total=100, capital_usd=30, eur_per_usd=0.92,
                indicators=orb_indicators(), mode="paper", confirmed=True,
            )
            with patch.object(manager, "_now_et", return_value=et(9, 40)):
                self.assertTrue(manager.start(request, market=orb_market())["started"])
            manager.state["regular_open_processed"] = True
            missing = orb_market()
            missing["symbols"]["QLD"]["last_price"] = None
            missing["symbols"]["TLT"]["last_price"] = None
            market.snapshot.side_effect = [missing, orb_market(), orb_market(), orb_market(), orb_market()]
            with patch.object(manager, "_now_et", return_value=et(9, 47)), \
                 patch.object(manager, "_refresh_orders"), patch.object(manager, "_position", return_value=None), \
                 patch.object(manager, "_finalize_if_closed"):
                manager._tick()
                self.assertEqual(manager.state["phase2"]["status"], "WAITING_DATA")
                gateway.submit_limit_buy.assert_not_called()
                manager._tick()
                manager._tick()
            gateway.submit_limit_buy.assert_called_once()
            self.assertEqual(manager.state["phase2"]["status"], "ORDER_SENT")
            self.assertLessEqual(gateway.submit_limit_buy.call_args.args[1] * gateway.submit_limit_buy.call_args.args[2], 30)

    def test_orb_waits_for_data_and_switches_only_before_any_order(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.AUTOMATIC") as automatic, patch("app.main.MARKET") as market:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "mode": "paper", "stage": "WAIT_ORB", "strategy": "ORB", "ticker": "QLD",
                "session_date_et": "2026-12-23", "regular_open_processed": True,
                "phase2_processed": False, "virtual_stop_triggered": False, "phase1": {}, "phase2": {},
                "hard_exit_sent": False, "entry_orders": [], "position_qty": 0,
            }
            manager.recovery_checked = True
            automatic.state = {"enabled": True}
            automatic._entry_indicators.return_value = orb_indicators()
            first, second = orb_market(), orb_market()
            first["symbols"]["QLD"]["close_0945"] = 98
            first["symbols"]["TLT"]["last_price"] = None
            second["symbols"]["QLD"]["close_0945"] = 100
            market.snapshot.side_effect = [first, second]
            market.item_eligible.side_effect = lambda item: bool(item and item["last_price"] is not None and item["spread_pct"] is not None and item["spread_pct"] <= 0.08)
            def submit(_):
                manager.state["phase2"].update({"status": "ORDER_SENT"})
                manager.state["phase2_processed"] = True
            with patch.object(manager, "_now_et", return_value=et(9, 47)), \
                 patch.object(manager, "_refresh_orders"), patch.object(manager, "_position", return_value=None), \
                 patch.object(manager, "_paper_phase2", side_effect=submit) as entry, \
                 patch.object(manager, "_finalize_if_closed"):
                manager._tick()
                self.assertEqual(manager.state["phase2"]["status"], "WAITING_DATA")
                self.assertIn("QLD", manager.state["orb_rejected"])
                manager._tick()
                manager._tick()
            entry.assert_called_once()
            self.assertEqual(manager.state["ticker"], "TLT")

    def test_orb_does_not_switch_ticker_with_existing_position(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.AUTOMATIC") as automatic, patch("app.main.MARKET") as market:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "mode": "paper", "stage": "WAIT_ORB", "strategy": "STAR", "ticker": "QLD",
                "session_date_et": "2026-12-23", "regular_open_processed": True,
                "phase2_processed": False, "virtual_stop_triggered": False, "phase2": {},
                "hard_exit_sent": False, "entry_orders": [{"id": "existing"}],
            }
            manager.recovery_checked = True
            automatic.state = {"enabled": True}
            automatic._entry_indicators.return_value = orb_indicators()
            snapshot = orb_market()
            snapshot["symbols"]["QLD"]["last_price"] = None
            market.snapshot.return_value = snapshot
            position = {"qty": 0.1, "avg_entry_price": 100}
            with patch.object(manager, "_now_et", return_value=et(9, 47)), \
                 patch.object(manager, "_refresh_orders"), patch.object(manager, "_position", return_value=position), \
                 patch.object(manager, "_paper_phase2") as entry, patch.object(manager, "_manage_trailing") as stop, \
                 patch.object(manager, "_finalize_if_closed"):
                manager._tick()
            entry.assert_not_called()
            stop.assert_called_once_with(position)
            self.assertEqual(manager.state["ticker"], "QLD")
            self.assertEqual(manager.state["phase2"]["status"], "WAITING_DATA")

    def test_wide_spread_does_not_disable_existing_stop_monitor(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.AUTOMATIC") as automatic, patch("app.main.MARKET") as market:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "mode": "paper", "stage": "WAIT_ORB", "strategy": "STAR", "ticker": "QLD",
                "session_date_et": "2026-12-23", "regular_open_processed": True,
                "phase2_processed": False, "virtual_stop_triggered": False, "phase2": {},
                "hard_exit_sent": False, "entry_orders": [{"id": "existing"}],
            }
            manager.recovery_checked = True
            automatic.state = {"enabled": True}
            automatic._entry_indicators.return_value = orb_indicators()
            snapshot = orb_market()
            snapshot["symbols"]["QLD"]["spread_pct"] = 0.1
            market.snapshot.return_value = snapshot
            market.item_eligible.side_effect = lambda item: bool(item and item["last_price"] is not None and item["spread_pct"] is not None and item["spread_pct"] <= 0.08)
            position = {"qty": 0.1, "avg_entry_price": 100}
            with patch.object(manager, "_now_et", return_value=et(9, 47)), \
                 patch.object(manager, "_refresh_orders"), patch.object(manager, "_position", return_value=position), \
                 patch.object(manager, "_paper_phase2") as entry, patch.object(manager, "_manage_trailing") as stop, \
                 patch.object(manager, "_finalize_if_closed"):
                manager._tick()
            entry.assert_not_called()
            stop.assert_called_once_with(position)
            self.assertFalse(manager.state["phase2_processed"])
            self.assertNotIn("QLD", manager.state["orb_rejected"])

    def test_orb_order_is_not_sent_if_deadline_passes_during_validation(self):
        with TemporaryDirectory() as directory, patch("app.main.GATEWAY") as gateway:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {"capital_usd": 30, "ticker": "QLD", "session_id": "test", "entry_orders": []}
            gateway.is_fractionable.return_value = True
            gateway.get_open_orders.return_value = []
            gateway.get_open_positions.return_value = []
            with patch.object(manager, "_now_et", side_effect=[et(9, 49).replace(second=59), et(9, 50)]):
                with self.assertRaisesRegex(RuntimeError, "ventana"):
                    manager._submit_buy(1, 100, "PHASE2", False)
            gateway.submit_limit_buy.assert_not_called()
            self.assertIsNone(manager.state["entry_submission_pending"])

    def test_orb_order_is_not_sent_if_market_data_expires_before_submission(self):
        with TemporaryDirectory() as directory, patch("app.main.AUTOMATIC") as automatic, \
             patch("app.main.MARKET") as market, patch("app.main.GATEWAY") as gateway:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "ticker": "QLD", "session_id": "test", "capital_usd": 30, "strategy": "ORB",
                "phase2": {}, "entry_orders": [], "position_qty": 0, "position_fraction": 0,
            }
            automatic.state = {"enabled": True}
            automatic._entry_indicators.return_value = orb_indicators()
            gateway.is_fractionable.return_value = True
            gateway.get_open_orders.return_value = []
            gateway.get_open_positions.return_value = []
            market.item_eligible.return_value = True
            stale = orb_market()
            stale["symbols"]["QLD"]["last_price"] = None
            market.snapshot.side_effect = [orb_market(), orb_market(), stale]
            with patch.object(manager, "_now_et", return_value=et(9, 47)), \
                 patch.object(manager, "_position", return_value=None):
                with self.assertRaises(EntryDataUnavailableError):
                    manager._paper_phase2(et(9, 47))
            gateway.submit_limit_buy.assert_not_called()
            self.assertIsNone(manager.state["entry_submission_pending"])

    def test_orb_waits_when_spread_widens_before_submission(self):
        with TemporaryDirectory() as directory, patch("app.main.AUTOMATIC") as automatic, \
             patch("app.main.MARKET") as market, patch("app.main.GATEWAY") as gateway:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "ticker": "QLD", "session_id": "test", "capital_usd": 30, "strategy": "ORB",
                "phase2": {}, "entry_orders": [], "position_qty": 0, "position_fraction": 0,
            }
            automatic.state = {"enabled": True}
            automatic._entry_indicators.return_value = orb_indicators()
            gateway.is_fractionable.return_value = True
            gateway.get_open_orders.return_value = []
            gateway.get_open_positions.return_value = []
            market.item_eligible.side_effect = lambda item: bool(item and item["last_price"] is not None and item["spread_pct"] is not None and item["spread_pct"] <= 0.08)
            wide = orb_market()
            wide["symbols"]["QLD"]["spread_pct"] = 0.1
            market.snapshot.side_effect = [orb_market(), wide]
            with patch.object(manager, "_now_et", return_value=et(9, 47)), \
                 patch.object(manager, "_position", return_value=None):
                with self.assertRaises(EntryDataUnavailableError):
                    manager._paper_phase2(et(9, 47))
            gateway.submit_limit_buy.assert_not_called()
            self.assertIsNone(manager.state["entry_submission_pending"])

    def test_orb_rechecks_trend_and_vwap_before_sending(self):
        from app.main import EntryConditionError

        for field, value in (("close_0945", 98), ("vwap", 101)):
            with self.subTest(field=field), TemporaryDirectory() as directory, \
                 patch("app.main.AUTOMATIC") as automatic, patch("app.main.MARKET") as market, \
                 patch("app.main.GATEWAY") as gateway:
                manager = ExecutionManager(Path(directory) / "paper.json")
                manager.state = {
                    "ticker": "QLD", "session_id": "test", "capital_usd": 30, "strategy": "ORB",
                    "phase2": {}, "entry_orders": [], "position_qty": 0, "position_fraction": 0,
                }
                automatic.state = {"enabled": True}
                automatic._entry_indicators.return_value = orb_indicators()
                gateway.is_fractionable.return_value = True
                gateway.get_open_orders.return_value = []
                gateway.get_open_positions.return_value = []
                market.item_eligible.return_value = True
                changed = orb_market()
                changed["symbols"]["QLD"][field] = value
                market.snapshot.side_effect = [orb_market(), changed]
                with patch.object(manager, "_now_et", return_value=et(9, 47)), \
                     patch.object(manager, "_position", return_value=None):
                    with self.assertRaises(EntryConditionError):
                        manager._paper_phase2(et(9, 47))
                gateway.submit_limit_buy.assert_not_called()

    @patch("app.main._assert_etf_fallback", lambda now: None)
    def test_orb_retries_after_spread_recovers_and_submits_once(self):
        with TemporaryDirectory() as directory, patch("app.main.AUTOMATIC") as automatic, \
             patch("app.main.MARKET") as market, patch("app.main.GATEWAY") as gateway:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "ticker": "QLD", "session_id": "test", "capital_usd": 30, "strategy": "ORB",
                "phase2": {}, "phase2_processed": False, "entry_orders": [], "position_qty": 0,
                "position_fraction": 0,
            }
            automatic.state = {"enabled": True}
            automatic._entry_indicators.return_value = orb_indicators()
            gateway.is_fractionable.return_value = True
            gateway.get_open_orders.return_value = []
            gateway.get_open_positions.return_value = []
            gateway.submit_limit_buy.return_value = {"id": "entry", "legs": []}
            market.item_eligible.side_effect = lambda item: bool(item and item["last_price"] is not None and item["spread_pct"] is not None and item["spread_pct"] <= 0.08)
            wide = orb_market()
            wide["symbols"]["QLD"]["spread_pct"] = 0.1
            market.snapshot.side_effect = [wide, orb_market(), orb_market(), orb_market()]
            with patch.object(manager, "_now_et", return_value=et(9, 47)), \
                 patch.object(manager, "_position", return_value=None):
                manager._paper_phase2(et(9, 47))
                self.assertEqual(manager.state["phase2"]["status"], "WAITING_SPREAD")
                self.assertFalse(manager.state["phase2_processed"])
                gateway.submit_limit_buy.assert_not_called()
                manager._paper_phase2(et(9, 47))
            gateway.submit_limit_buy.assert_called_once()
            self.assertEqual(manager.state["phase2"]["status"], "ORDER_SENT")

    @patch("app.main._assert_etf_fallback", lambda now: None)
    def test_uncertain_buy_is_persisted_and_never_automatically_repeated(self):
        with TemporaryDirectory() as directory, patch("app.main.GATEWAY") as gateway:
            path = Path(directory) / "paper.json"
            manager = ExecutionManager(path)
            manager.state = {
                "capital_usd": 30, "ticker": "QLD", "session_id": "fractional-session",
                "entry_orders": [],
            }
            gateway.is_fractionable.return_value = True
            gateway.get_open_orders.return_value = []
            gateway.get_open_positions.return_value = []
            gateway.submit_limit_buy.side_effect = TimeoutError("resultado desconocido")
            with self.assertRaises(TimeoutError):
                manager._submit_buy(0.5, 100, "PHASE1", True)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["entry_submission_pending"]["phase"], "PHASE1")
            restarted = ExecutionManager(path)
            with self.assertRaisesRegex(RuntimeError, "no está confirmada"):
                restarted._submit_buy(0.5, 100, "PHASE1", True)
            gateway.submit_limit_buy.assert_called_once()

    def test_existing_broker_order_blocks_first_buy(self):
        with TemporaryDirectory() as directory, patch("app.main.GATEWAY") as gateway:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {"capital_usd": 30, "ticker": "QLD", "session_id": "test", "entry_orders": []}
            gateway.is_fractionable.return_value = True
            gateway.get_open_orders.return_value = [{"id": "existing"}]
            with self.assertRaisesRegex(RuntimeError, "órdenes o posiciones"):
                manager._submit_buy(0.5, 100, "PHASE1", True)
            gateway.submit_limit_buy.assert_not_called()

    def test_confirmed_pending_buy_is_adopted_without_resubmitting(self):
        with TemporaryDirectory() as directory, patch("app.main.GATEWAY") as gateway:
            manager = ExecutionManager(Path(directory) / "paper.json")
            client_id = "md-abcdefghij-phase1"
            manager.state = {
                "ticker": "QLD", "session_id": "abcdefghij123", "entry_orders": [], "entry_fills": [],
                "entry_submission_pending": {"phase": "PHASE1", "client_order_id": client_id},
                "phase1": {}, "stage": "PREMARKET",
            }
            gateway.get_order.return_value = {
                "id": "order", "client_order_id": client_id, "symbol": "QLD", "side": "buy",
                "status": "filled", "filled_qty": "0.1", "filled_avg_price": "100",
            }
            manager._reconcile_pending_entry()
            self.assertIsNone(manager.state["entry_submission_pending"])
            self.assertEqual(manager.state["entry_orders"][0]["seen_qty"], 0.1)
            self.assertEqual(manager.state["entry_fills"], [{"qty": 0.1, "price": 100}])
            self.assertEqual(manager.state["phase1"]["status"], "ORDER_SENT")
            gateway.submit_limit_buy.assert_not_called()

    def test_confirmed_pending_orb_buy_is_reconciled_without_resubmitting(self):
        with TemporaryDirectory() as directory, patch("app.main.GATEWAY") as gateway:
            manager = ExecutionManager(Path(directory) / "paper.json")
            client_id = "md-abcdefghij-phase2"
            manager.state = {
                "ticker": "QLD", "session_id": "abcdefghij123", "entry_orders": [], "entry_fills": [],
                "entry_submission_pending": {"phase": "PHASE2", "client_order_id": client_id},
                "phase2": {}, "phase2_processed": False, "stage": "WAIT_ORB",
            }
            gateway.get_order.return_value = {
                "id": "order", "client_order_id": client_id, "symbol": "QLD", "side": "buy",
                "status": "filled", "filled_qty": "0.1", "filled_avg_price": "100",
            }
            manager._reconcile_pending_entry()
            self.assertIsNone(manager.state["entry_submission_pending"])
            self.assertTrue(manager.state["phase2_processed"])
            self.assertEqual(manager.state["stage"], "POSITION_OPEN")
            gateway.submit_limit_buy.assert_not_called()

    def test_restart_reconciles_pending_filled_buy_before_checking_position(self):
        with TemporaryDirectory() as directory, patch("app.main.GATEWAY") as gateway, \
             patch("app.main._require_entry_state"):
            path = Path(directory) / "paper.json"
            client_id = "md-abcdefghij-phase1"
            path.write_text(json.dumps({
                "mode": "paper", "stage": "PREMARKET", "ticker": "QLD", "session_id": "abcdefghij123",
                "entry_orders": [], "exit_orders": [], "stop_orders": [], "entry_fills": [], "exit_fills": [],
                "entry_submission_pending": {"phase": "PHASE1", "client_order_id": client_id},
                "phase1": {}, "capital_usd": 30,
            }), encoding="utf-8")
            manager = ExecutionManager(path)
            gateway.status.return_value = {"configured": True, "paper": True, "connected": True}
            gateway.get_open_orders.return_value = []
            gateway.get_open_positions.return_value = [{"symbol": "QLD"}]
            gateway.get_position.return_value = {"qty": 0.1, "avg_entry_price": 100}
            gateway.get_order.return_value = {
                "id": "order", "client_order_id": client_id, "symbol": "QLD", "side": "buy",
                "status": "filled", "filled_qty": "0.1", "filled_avg_price": "100", "legs": [],
            }
            with patch.object(manager, "_now_et", return_value=et(8, 34)):
                self.assertTrue(manager.reconcile_on_startup())
            self.assertEqual(manager.state["entry_fills"], [{"qty": 0.1, "price": 100}])
            self.assertIsNone(manager.state["entry_submission_pending"])
            gateway.submit_limit_buy.assert_not_called()

    def test_premarket_transient_failure_retries_without_submitting_twice(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.AUTOMATIC") as automatic, patch("app.main.MARKET") as market, \
             patch("app.main._eligible_results", return_value={"QLD": {"state": "Operable", "score_total": 85}}):
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "mode": "paper", "stage": "PREMARKET", "strategy": "STAR", "ticker": "QLD",
                "session_date_et": "2026-12-23", "phase1": {"status": "PENDING"},
                "entry_orders": [], "hard_exit_sent": False, "regular_open_processed": False,
            }
            manager.recovery_checked = True
            automatic.state = {"enabled": True}
            automatic._entry_indicators.side_effect = [ValueError("dato ausente"), {}]
            market.snapshot.return_value = {}
            with patch.object(manager, "_now_et", return_value=et(8, 34)), \
                 patch.object(manager, "_refresh_orders"), patch.object(manager, "_position", return_value=None), \
                 patch.object(manager, "_paper_phase1") as entry, patch.object(manager, "_finalize_if_closed"):
                manager._tick()
                entry.assert_not_called()
                self.assertEqual(manager.state["phase1"]["status"], "PENDING")
                manager._tick()
                entry.assert_called_once()

    def test_unconfirmed_buy_does_not_disable_existing_stop_monitor(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.GATEWAY") as gateway:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "mode": "paper", "stage": "WAIT_ORB", "strategy": "ORB", "ticker": "QLD",
                "session_date_et": "2026-12-23", "regular_open_processed": True,
                "phase2_processed": False, "virtual_stop_triggered": False, "phase2": {},
                "hard_exit_sent": False, "entry_submission_pending": {"phase": "PHASE2", "client_order_id": "id"},
            }
            manager.recovery_checked = True
            gateway.get_order.side_effect = TimeoutError("sin conexión")
            position = {"qty": 1, "avg_entry_price": 100}
            with patch.object(manager, "_now_et", return_value=et(9, 45).replace(second=1)), \
                 patch.object(manager, "_refresh_orders"), patch.object(manager, "_position", return_value=position), \
                 patch.object(manager, "_paper_phase2") as entry, patch.object(manager, "_manage_trailing") as stop, \
                 patch.object(manager, "_finalize_if_closed"):
                manager._tick()
            entry.assert_not_called()
            stop.assert_called_once_with(position)
            self.assertEqual(manager.state["phase2"]["status"], "UNCONFIRMED_ENTRY")

    def test_invalid_orb_state_blocks_entry_but_keeps_stop_monitor(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.AUTOMATIC") as automatic, patch("app.main.MARKET") as market:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "mode": "paper", "stage": "WAIT_ORB", "strategy": "ORB", "ticker": "QLD",
                "session_date_et": "2026-12-23", "regular_open_processed": True,
                "phase2_processed": False, "virtual_stop_triggered": False, "phase2": {},
                "hard_exit_sent": False, "entry_orders": [{"id": "existing"}], "orb_rejected": [],
            }
            manager.recovery_checked = True
            automatic.state = {"enabled": True}
            automatic._entry_indicators.return_value = orb_indicators()
            market.snapshot.return_value = orb_market()
            position = {"qty": 0.1, "avg_entry_price": 100}
            with patch.object(manager, "_now_et", return_value=et(9, 47)), \
                 patch.object(manager, "_refresh_orders"), patch.object(manager, "_position", return_value=position), \
                 patch.object(manager, "_paper_phase2") as entry, patch.object(manager, "_manage_trailing") as stop, \
                 patch.object(manager, "_finalize_if_closed"):
                manager._tick()
            entry.assert_not_called()
            stop.assert_called_once_with(position)
            self.assertEqual(manager.state["phase2"]["status"], "EVALUATION_ERROR")
            self.assertIn("inválido", manager.state["last_error"])

    @patch("app.main._assert_etf_fallback", lambda now: None)
    def test_submit_timeout_does_not_skip_existing_stop_monitor(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.AUTOMATIC") as automatic, patch("app.main.MARKET") as market, \
             patch("app.main.GATEWAY") as gateway:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "mode": "paper", "stage": "WAIT_ORB", "strategy": "STAR", "ticker": "QLD",
                "session_id": "test", "capital_usd": 30, "position_fraction": 0.5,
                "session_date_et": "2026-12-23", "regular_open_processed": True,
                "phase2_processed": False, "virtual_stop_triggered": False, "phase2": {},
                "hard_exit_sent": False, "entry_orders": [{"id": "first", "phase": "PHASE1", "seen_qty": 0.1, "status": "filled"}],
            }
            manager.recovery_checked = True
            automatic.state = {"enabled": True}
            automatic._entry_indicators.return_value = orb_indicators()
            market.snapshot.return_value = orb_market()
            market.item_eligible.return_value = True
            gateway.is_fractionable.return_value = True
            gateway.submit_limit_buy.side_effect = TimeoutError("resultado desconocido")
            position = {"qty": 0.1, "avg_entry_price": 100}
            with patch.object(manager, "_now_et", return_value=et(9, 47)), \
                 patch.object(manager, "_refresh_orders"), patch.object(manager, "_position", return_value=position), \
                 patch.object(manager, "_manage_trailing") as stop, patch.object(manager, "_finalize_if_closed"):
                manager._tick()
            gateway.submit_limit_buy.assert_called_once()
            stop.assert_called_once_with(position)
            self.assertEqual(manager.state["entry_submission_pending"]["phase"], "PHASE2")

    def test_orb_does_not_execute_at_or_after_0950(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}):
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "mode": "paper", "stage": "WAIT_ORB", "strategy": "ORB",
                "session_date_et": "2026-12-23", "regular_open_processed": True,
                "phase2_processed": False, "virtual_stop_triggered": False,
                "phase2": {}, "hard_exit_sent": False,
            }
            manager.recovery_checked = True
            with patch.object(manager, "_now_et", return_value=et(9, 50)), \
                 patch.object(manager, "_refresh_orders"), patch.object(manager, "_position", return_value=None), \
                 patch.object(manager, "_paper_phase2") as entry, patch.object(manager, "_finalize_if_closed"):
                manager._tick()
            entry.assert_not_called()
            self.assertEqual(manager.state["phase2"]["status"], "WINDOW_EXPIRED")

    def test_fractional_native_stops_cover_added_position_without_truncation(self):
        with TemporaryDirectory() as directory, patch("app.main.GATEWAY") as gateway:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "session_id": "fractional-session", "ticker": "QLD",
                "stop_orders": [{
                    "id": "existing-stop", "qty": 0.2, "seen_qty": 0.1,
                    "stop_price": 90, "status": "new",
                }],
            }
            gateway.replace_native_stop.return_value = {"id": "existing-stop", "status": "new"}
            gateway.submit_native_stop.return_value = {"id": "new-stop", "status": "new"}

            manager._submit_stop({"qty": 0.3, "avg_entry_price": 100}, -3)

            gateway.replace_native_stop.assert_called_once_with("existing-stop", 97)
            args = gateway.submit_native_stop.call_args.args
            self.assertEqual(args[:3], ("QLD", 0.2, 97))
            self.assertRegex(args[3], r"^md-fractional-stop-[0-9a-f]{8}$")
            self.assertEqual(manager.state["stop_orders"][1]["qty"], 0.2)
            json.dumps(manager.state)

    def test_disabled_flag_blocks_all_automatic_stop_actions(self):
        with TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "false"}), \
             patch("app.main.GATEWAY") as gateway:
            manager = ExecutionManager(Path(directory) / "paper.json")
            for stage in ("PREMARKET", "POSITION_OPEN"):
                with self.subTest(stage=stage):
                    manager.state = {"stage": stage, "mode": "paper"}
                    manager._tick()
            for action in (
                "submit_limit_buy", "submit_limit_sell", "submit_market_sell",
                "submit_native_stop", "replace_native_stop", "cancel_order",
                "close_all_positions",
            ):
                getattr(gateway, action).assert_not_called()

    def test_disabled_flag_calculates_scores_without_trading(self):
        with TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "false"}), \
             patch("app.main.GATEWAY") as gateway, \
             patch("app.main.EXECUTION") as execution, \
             patch("app.main.calculate_asset", return_value={"score_total": 77}):
            manager = AutomaticManager()
            manager.state_path = Path(directory) / "automatic.json"
            execution._now_et.return_value = et(8, 32)
            with patch.object(manager, "_read_local_payload", return_value={"cpi_pce_actual_pp": 0}), \
                 patch.object(manager, "_validate_indicators", return_value={"cpi_pce_actual_pp": 0}):
                manager._tick(force=True)
            self.assertEqual(manager.state["last_scores"], {"QLD": 77, "USO": 77, "KRE": 77, "TLT": 77})
            execution.start.assert_not_called()
            gateway.submit_native_stop.assert_not_called()

    def test_disabled_flag_blocks_forced_evaluation_and_execution_worker(self):
        with TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "false"}), \
             patch("app.main.GATEWAY") as gateway, \
             patch("app.main.EXECUTION") as execution:
            automatic = AutomaticManager()
            automatic.state_path = Path(directory) / "automatic.json"
            execution._now_et.return_value = et(8, 32)
            automatic._tick(force=True)
            self.assertEqual(automatic.state["last_status"], "SIMULACIÓN")
            execution.start.assert_not_called()
            gateway.submit_limit_buy.assert_not_called()

            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {"stage": "PREMARKET", "mode": "paper"}
            manager._tick()
            gateway.submit_limit_buy.assert_not_called()
            gateway.submit_limit_sell.assert_not_called()
            gateway.submit_native_stop.assert_not_called()
            self.assertIn("AUTO_TRADE_ENABLED=false", manager.state["last_error"])

    def test_stale_file_and_breaking_veto_block_entry(self):
        with TemporaryDirectory() as directory:
            manager = AutomaticManager()
            manager.indicators_path = Path(directory) / "auto_indicators.json"
            with patch.object(manager, "_validate_indicators", return_value={"value": 1}), \
                 patch("app.main._require_entry_state"), \
                 patch("app.main.EXECUTION.recovery_checked", True), \
                 patch("app.main.EXECUTION.recovery_error", None), \
                 patch("app.main.COLLECTOR") as collector:
                collector.report_result.return_value = {
                    "updated_at_et": et(9, 44).isoformat(),
                    "veto_breaking_news": False,
                    "rss_warnings": [],
                    "alpaca_warning": None,
                }
                manager.indicators_path.write_text(json.dumps({
                    "updated_at_et": "2026-12-22T09:00:00-05:00",
                    "indicators": {"value": 1},
                }), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "sesión ET"):
                    manager._entry_indicators(et(9, 45))
                manager.indicators_path.write_text(json.dumps({
                    "updated_at_et": et(9, 44).isoformat(),
                    "veto_breaking_news": True,
                    "indicators": {"value": 1},
                }), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "Veto"):
                    manager._entry_indicators(et(9, 45))
                manager._validate_indicators.assert_not_called()

    def test_all_news_sources_unavailable_block_entry(self):
        with TemporaryDirectory() as directory:
            manager = AutomaticManager()
            manager.indicators_path = Path(directory) / "auto_indicators.json"
            manager.indicators_path.write_text(json.dumps({
                "updated_at_et": et(9, 44).isoformat(),
                "veto_breaking_news": False,
                "indicators": {},
            }), encoding="utf-8")
            with patch("app.main._require_entry_state"), \
                 patch("app.main.EXECUTION.recovery_checked", True), \
                 patch("app.main.EXECUTION.recovery_error", None), \
                 patch("app.main.COLLECTOR") as collector:
                collector.report_result.return_value = {
                    "updated_at_et": et(9, 44).isoformat(),
                    "veto_breaking_news": False,
                    "rss_warnings": ["Fed", "BLS", "EIA"],
                    "alpaca_warning": "Sin conexión",
                }
                with self.assertRaisesRegex(ValueError, "noticias Alpaca"):
                    manager._entry_indicators(et(9, 45))

    def test_forced_evaluation_sets_liquidity_for_stale_indicators(self):
        with TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.GATEWAY") as gateway, \
             patch("app.main.EXECUTION") as execution:
            manager = AutomaticManager()
            manager.state_path = Path(directory) / "automatic.json"
            manager.state["enabled"] = True
            manager.indicators_path = Path(directory) / "auto_indicators.json"
            manager.indicators_path.write_text(json.dumps({
                "updated_at_et": "2026-12-22T09:00:00-05:00",
                "veto_breaking_news": False,
                "indicators": {},
            }), encoding="utf-8")
            execution._now_et.return_value = et(8, 32)
            execution._parse_et.side_effect = lambda value: datetime.strptime(value, "%H:%M:%S").time()
            gateway.status.return_value = {"configured": True, "paper": True}
            gateway.is_trading_day.return_value = True
            manager._tick(force=True)
            self.assertEqual(manager.state["last_status"], "LIQUIDEZ")
            execution.start.assert_not_called()
            gateway.submit_limit_buy.assert_not_called()

    @patch("app.main._assert_etf_fallback", lambda now: None)
    def test_failed_start_can_retry_without_consuming_daily_guard(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.GATEWAY") as gateway, patch("app.main.EXECUTION") as execution, \
             patch("app.main.MARKET") as market, \
             patch("app.main._eligible_results", return_value={"QLD": {"score_total": 85, "state": "Operable"}}):
            manager = AutomaticManager()
            manager.state_path = Path(directory) / "automatic.json"
            manager.state.update({"enabled": True, "last_entry_session": None})
            execution._now_et.return_value = et(8, 32)
            execution._parse_et.side_effect = lambda value: datetime.strptime(value, "%H:%M:%S").time()
            execution._is_active.return_value = False
            execution.start.side_effect = [{"started": False, "reason": "dato cambió"}, {"started": True}]
            gateway.status.return_value = {"configured": True, "paper": True}
            gateway.is_trading_day.return_value = True
            market.eligible.return_value = True
            market.snapshot.return_value = orb_market()
            with patch.object(manager, "_entry_indicators", return_value={}), \
                 patch("app.main._recommend", return_value="QLD"):
                manager._tick(force=True)
                self.assertIsNone(manager.state["last_entry_session"])
                manager._tick(force=True)
            self.assertEqual(manager.state["last_entry_session"], "2026-12-23")
            self.assertEqual(execution.start.call_count, 2)

    @patch("app.main._assert_etf_fallback", lambda now: None)
    def test_automatic_orb_waits_for_missing_asset_and_persists_rejections(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.STATE_ROOT", Path(directory)), patch("app.main.GATEWAY") as gateway, \
             patch("app.main.EXECUTION") as execution, patch("app.main.MARKET") as market:
            manager = AutomaticManager()
            manager.state.update({"enabled": True, "last_entry_session": None})
            execution._now_et.return_value = et(9, 47)
            execution._parse_et.side_effect = lambda value: datetime.strptime(value, "%H:%M:%S").time()
            execution._is_active.return_value = False
            execution.start.return_value = {"started": True}
            gateway.status.return_value = {"configured": True, "paper": True}
            gateway.is_trading_day.return_value = True
            market.eligible.return_value = True
            market.item_eligible.side_effect = lambda item: bool(item and item["last_price"] is not None and item["spread_pct"] is not None and item["spread_pct"] <= 0.08)
            first, second = orb_market(), orb_market()
            first["symbols"]["QLD"]["close_0945"] = 98
            first["symbols"]["TLT"]["last_price"] = None
            market.snapshot.side_effect = [first, second]
            with patch.object(manager, "_entry_indicators", return_value=orb_indicators()):
                manager._tick()
                self.assertIn("QLD", manager.state["orb_rejected"])
                self.assertIsNone(manager.state["last_entry_session"])
                restored = AutomaticManager()
                self.assertIn("QLD", restored.state["orb_rejected"])
                manager._tick()
            self.assertEqual(execution.start.call_args.args[0].ticker, "TLT")
            self.assertIn("QLD", execution.start.call_args.kwargs["orb_rejected"])
            self.assertEqual(manager.state["last_entry_session"], "2026-12-23")

    @patch("app.main._assert_etf_fallback", lambda now: None)
    def test_automatic_orb_waits_for_spread_without_using_daily_guard(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.STATE_ROOT", Path(directory)), patch("app.main.GATEWAY") as gateway, \
             patch("app.main.EXECUTION") as execution, patch("app.main.MARKET") as market:
            manager = AutomaticManager()
            manager.state.update({"enabled": True, "last_entry_session": None})
            execution._now_et.return_value = et(9, 47)
            execution._parse_et.side_effect = lambda value: datetime.strptime(value, "%H:%M:%S").time()
            execution._is_active.return_value = False
            execution.start.return_value = {"started": True}
            gateway.status.return_value = {"configured": True, "paper": True}
            gateway.is_trading_day.return_value = True
            market.eligible.return_value = True
            market.item_eligible.side_effect = lambda item: bool(item and item["last_price"] is not None and item["spread_pct"] is not None and item["spread_pct"] <= 0.08)
            wide, narrow = orb_market(), orb_market()
            wide["symbols"]["QLD"]["spread_pct"] = 0.1
            wide["symbols"]["TLT"]["last_price"] = None
            narrow["symbols"]["TLT"]["last_price"] = None
            market.snapshot.side_effect = [wide, narrow]
            with patch.object(manager, "_entry_indicators", return_value=orb_indicators()):
                manager._tick()
                self.assertIsNone(manager.state["last_entry_session"])
                self.assertNotIn("QLD", manager.state["orb_rejected"])
                execution.start.assert_not_called()
                manager._tick()
            self.assertEqual(execution.start.call_args.args[0].ticker, "QLD")
            self.assertEqual(manager.state["last_entry_session"], "2026-12-23")

    def test_paper_start_after_0945_uses_orb_candidates_not_rejected_priority(self):
        from app.main import ExecutionStartRequest

        with TemporaryDirectory() as directory, patch("app.main.STATE_ROOT", Path(directory)), \
             patch("app.main._require_entry_state"), patch("app.main.GATEWAY") as gateway:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.recovery_checked = True
            gateway.status.return_value = {"configured": True}
            gateway.is_paper = True
            gateway.has_open_positions.return_value = False
            request = ExecutionStartRequest(
                ticker="TLT", score_total=100, capital_usd=30, eur_per_usd=0.92,
                indicators=orb_indicators(), mode="paper", confirmed=True,
            )
            with patch.object(manager, "_now_et", return_value=et(9, 47)):
                result = manager.start(request, market=orb_market(), orb_rejected={"QLD": "ORB no confirma"})
            self.assertTrue(result["started"])
            self.assertEqual(result["active"]["ticker"], "TLT")
            self.assertIn("QLD", result["active"]["orb_rejected"])

    def test_dashboard_does_not_recommend_an_orb_rejected_asset(self):
        from app.main import AUTOMATIC, EXECUTION, live_analysis
        from app.market_data import _empty_symbol

        now = et(9, 47)
        snapshot = orb_market()
        snapshot["updated_at_et"] = now.isoformat()
        for ticker, data in snapshot["symbols"].items():
            item = _empty_symbol()
            item.update(data)
            if item["last_price"] is not None:
                item.update({
                    "bid": 100, "previous_close": 99, "score_vwap": 99.5,
                    "quote_at": now.isoformat(), "trade_at": now.isoformat(),
                })
            snapshot["symbols"][ticker] = item
        with patch("app.main.MARKET") as market, \
             patch.object(EXECUTION, "_now_et", return_value=now), \
             patch.object(EXECUTION, "state", None), \
             patch.dict(AUTOMATIC.state, {"last_entry_session": None, "orb_evaluation_date": now.date().isoformat(),
                                          "orb_rejected": {"QLD": "ORB no confirma"}}), \
             patch.object(AUTOMATIC, "_read_local_payload", return_value={"indicators": orb_indicators()}), \
             patch.object(AUTOMATIC, "_entry_indicators", return_value=orb_indicators()):
            market.snapshot.return_value = snapshot
            market.gateway.data_feed = "iex"
            market.item_eligible.side_effect = lambda item: bool(item and item["last_price"] is not None and item["spread_pct"] is not None and item["spread_pct"] <= 0.08)
            result = live_analysis()
        self.assertEqual(result["recommended"], "TLT")
        self.assertIn("QLD", result["orb_rejected"])
        self.assertEqual(result["assets"]["QLD"]["state"], "Liquidez")

    def test_deactivation_blocks_forced_entry_and_cancels_pending_buys(self):
        with TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.GATEWAY") as gateway, \
             patch("app.main.EXECUTION") as execution:
            manager = AutomaticManager()
            manager.state_path = Path(directory) / "automatic.json"
            manager.state["enabled"] = True
            manager.state["eur_per_usd"] = 0.88
            execution.lock = threading.RLock()
            execution._is_active.return_value = True
            execution.state = {"mode": "paper", "entry_orders": [
                {"id": "pending", "status": "new"}, {"id": "done", "status": "filled"},
            ]}
            gateway.status.return_value = {"configured": True}
            gateway.is_paper = True
            manager.configure(AutomaticModeRequest(enabled=False))
            gateway.cancel_order.assert_called_once_with("pending")
            self.assertEqual(execution.state["entry_orders"][0]["status"], "pending_cancel")
            self.assertEqual(manager.state["eur_per_usd"], 0.88)
            manager._tick(force=True)
            execution.start.assert_not_called()
            gateway.submit_limit_buy.assert_not_called()

    def test_global_block_prevents_cancellation_on_deactivation(self):
        with TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "false"}), \
             patch("app.main.GATEWAY") as gateway, \
             patch("app.main.EXECUTION") as execution:
            manager = AutomaticManager()
            manager.state_path = Path(directory) / "automatic.json"
            execution.lock = threading.RLock()
            execution._is_active.return_value = True
            execution.state = {"mode": "paper", "entry_orders": [{"id": "pending", "status": "new"}]}
            gateway.status.return_value = {"configured": True}
            manager.configure(AutomaticModeRequest(enabled=False))
            gateway.cancel_order.assert_not_called()

    def test_cancellation_failure_is_reported_but_entries_stay_disabled(self):
        with TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.GATEWAY") as gateway, \
             patch("app.main.EXECUTION") as execution:
            manager = AutomaticManager()
            manager.state_path = Path(directory) / "automatic.json"
            manager.state["enabled"] = True
            execution.lock = threading.RLock()
            execution._is_active.return_value = True
            execution.state = {"mode": "paper", "entry_orders": [{"id": "pending", "status": "new"}]}
            gateway.cancel_order.side_effect = RuntimeError("sin conexión")
            with self.assertRaisesRegex(HTTPException, "Cancelación no confirmada"):
                manager.configure(AutomaticModeRequest(enabled=False))
            self.assertFalse(manager.state["enabled"])

    def test_confirmation_is_required_for_mode_change(self):
        with self.assertRaises(HTTPException) as error:
            automatic_configure(AutomaticModeRequest(enabled=True))
        self.assertEqual(error.exception.status_code, 400)

    def test_disabling_entries_keeps_position_stop_monitor(self):
        with TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.AUTOMATIC") as automatic:
            automatic.state = {"enabled": False}
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "mode": "paper", "stage": "WAIT_ORB", "strategy": "ORB",
                "session_date_et": "2026-12-23", "regular_open_processed": True,
                "phase2_processed": False, "virtual_stop_triggered": False,
                "phase2": {}, "hard_exit_sent": False,
            }
            manager.recovery_checked = True
            position = {"qty": 1, "avg_entry_price": 100}
            with patch.object(manager, "_now_et", return_value=et(9, 45).replace(second=1)), \
                 patch.object(manager, "_refresh_orders"), \
                 patch.object(manager, "_position", return_value=position), \
                 patch.object(manager, "_paper_phase2") as entry, \
                 patch.object(manager, "_manage_trailing") as stop_monitor, \
                 patch.object(manager, "_finalize_if_closed"):
                manager._tick()
            entry.assert_not_called()
            stop_monitor.assert_called_once_with(position)
            self.assertEqual(manager.state["phase2"]["status"], "LIQUIDEZ")

    def test_disabling_entries_keeps_virtual_stop(self):
        with TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.AUTOMATIC") as automatic, \
             patch("app.main.GATEWAY") as gateway:
            automatic.state = {"enabled": False}
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "mode": "paper", "stage": "PREMARKET", "strategy": "STAR",
                "session_date_et": "2026-12-23", "phase1": {"status": "ORDER_SENT"},
                "entry_orders": [{"phase": "PHASE1", "seen_qty": 1}],
                "average_entry_price": 100, "ticker": "QLD", "virtual_stop_triggered": False,
                "hard_exit_sent": False, "regular_open_processed": False, "phase2_processed": False,
                "exit_orders": [], "session_id": "test",
            }
            manager.recovery_checked = True
            gateway.latest_trade_price.return_value = 90
            gateway.latest_quote.return_value = {"bid": 90}
            gateway.submit_limit_sell.return_value = {"id": "exit", "client_order_id": "test"}
            with patch.object(manager, "_now_et", return_value=et(8, 34)), \
                 patch.object(manager, "_refresh_orders"), \
                 patch.object(manager, "_position", return_value={"qty": 1, "avg_entry_price": 100}), \
                 patch.object(manager, "_finalize_if_closed"):
                manager._tick()
            gateway.submit_limit_sell.assert_called_once()
            self.assertTrue(manager.state["virtual_stop_triggered"])

    def test_calendar_close_is_eight_minutes_before_early_close(self):
        gateway = AlpacaGateway({"safety": {"paper_trading_default": True}})
        client = MagicMock()
        client.get_calendar.return_value = [
            SimpleNamespace(date=et(0, 0).date(), close=et(13, 0).replace(tzinfo=None))
        ]
        with patch.object(gateway, "_trading_client", return_value=client):
            self.assertEqual(gateway.market_close_et(et(0, 0).date()), et(13, 0))

        with TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.ROOT", Path(directory)), \
             patch("app.main.GATEWAY") as fake_gateway, \
             patch("app.main.EXECUTION") as execution, \
             patch("app.main.AUTOMATIC._tick"):
            pilot = DailyAutopilot()
            pilot.state_path = Path(directory) / "daily.json"
            pilot._write_state({
                "date": "2026-12-23",
                "tasks": {"07_45_report": {}, "08_32_phase1": {}, "09_30_regular": {}, "09_45_orb": {}},
                "hard_exit_done": False,
            })
            pilot.last_news_check = et(12, 51).timestamp()
            fake_gateway.is_paper = True
            fake_gateway.api_key = "test"
            fake_gateway.secret_key = "test"
            fake_gateway.market_close_et.return_value = et(13, 0)
            execution._now_et.return_value = et(12, 51)
            execution._parse_et.side_effect = lambda value: datetime.strptime(value, "%H:%M:%S").time()
            execution._is_active.return_value = False
            execution.snapshot.return_value = {"active": None}
            execution.lock = threading.RLock()
            pilot._tick()
            fake_gateway.close_all_positions.assert_not_called()
            execution._now_et.return_value = et(12, 52)
            pilot._tick()
            pilot._tick()
            fake_gateway.close_all_positions.assert_called_once_with(cancel_orders=True)
            self.assertTrue(pilot._read_state()["hard_exit_done"])

    def test_veto_blocks_orb_but_keeps_position_stop_monitor(self):
        with TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch.dict("app.main.AUTOMATIC.state", {"enabled": True}), \
             patch("app.main.AUTOMATIC._entry_indicators", side_effect=EntryVetoError("Veto activo")):
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "mode": "paper", "stage": "WAIT_ORB", "strategy": "ORB",
                "session_date_et": "2026-12-23", "regular_open_processed": True,
                "phase2_processed": False, "virtual_stop_triggered": False,
                "phase2": {}, "hard_exit_sent": False,
            }
            manager.recovery_checked = True
            position = {"qty": 1, "avg_entry_price": 100}
            with patch.object(manager, "_now_et", return_value=et(9, 45).replace(second=1)), \
                 patch.object(manager, "_refresh_orders"), \
                 patch.object(manager, "_position", return_value=position), \
                 patch.object(manager, "_paper_phase2") as entry, \
                 patch.object(manager, "_manage_trailing") as stop_monitor, \
                 patch.object(manager, "_finalize_if_closed"):
                manager._tick()
            entry.assert_not_called()
            stop_monitor.assert_called_once_with(position)
            self.assertEqual(manager.state["phase2"]["status"], "LIQUIDEZ")

    def test_disabled_flag_blocks_scheduled_close(self):
        with TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "false"}), \
             patch("app.main.GATEWAY") as gateway, \
             patch("app.main.EXECUTION") as execution, \
             patch("app.main.AUTOMATIC._tick"):
            pilot = DailyAutopilot()
            pilot.state_path = Path(directory) / "daily.json"
            pilot._write_state({
                "date": "2026-12-23",
                "tasks": {"07_45_report": {}, "08_32_phase1": {}, "09_30_regular": {}, "09_45_orb": {}},
                "hard_exit_done": False,
            })
            pilot.last_news_check = et(12, 52).timestamp()
            gateway.is_paper = True
            gateway.api_key = "test"
            gateway.secret_key = "test"
            gateway.market_close_et.return_value = et(13, 0)
            execution._now_et.return_value = et(12, 52)
            execution._parse_et.side_effect = lambda value: datetime.strptime(value, "%H:%M:%S").time()
            pilot._tick()
            gateway.close_all_positions.assert_not_called()
            self.assertFalse(pilot._read_state()["hard_exit_done"])


if __name__ == "__main__":
    unittest.main()
