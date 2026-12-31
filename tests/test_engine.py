import os
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from alpaca.trading.enums import OrderClass, OrderType, TimeInForce

from app.alpaca_client import AlpacaGateway
from app.news_sentiment import news_scores, polarity
from app.main import (
    CalculateRequest,
    CONFIG,
    ExecutionManager,
    ExecutionStartRequest,
    FinishSimulationRequest,
    OrderRequest,
    PreviewRequest,
    SimulatePhaseOneRequest,
    SimulatePhaseTwoRequest,
    SimulatedAccountStore,
    SimulatedDepositRequest,
    AutomaticManager,
    _derive_indicators,
    _news_report,
    calculate,
    calculate_asset,
    order_submit,
    simulated_deposit,
    _preview,
)


class DecisionEngineTests(unittest.TestCase):
    def test_news_report_returns_tickers_and_disclaimer(self):
        report = _news_report([{
            "headline": "Technology stocks rally after strong earnings",
            "summary": "Nasdaq companies report strong growth",
            "source": "Demo",
            "created_at": "2026-12-23T12:00:00Z",
            "url": "https://example.com/news",
            "symbols": ["QQQ"],
        }])
        self.assertEqual(report["article_count"], 1)
        self.assertIn("QLD", report["tickers"])
        self.assertIn("disclaimer", report)

    def test_live_analysis_is_reported_when_source_is_incomplete(self):
        from app.main import live_analysis
        result = live_analysis()
        self.assertIn(result["ok"], (True, False))
        self.assertIn("source", result)
        self.assertIn("updated_at", result)

    def test_automatic_source_rejects_null_indicators(self):
        with TemporaryDirectory() as temporary:
            manager = AutomaticManager()
            manager.url = ""
            manager.indicators_path = Path(temporary) / "auto_indicators.json"
            manager.indicators_path.write_text('{"indicators":{"cpi":null}}', encoding="utf-8")
            with self.assertRaises(ValueError):
                manager._load_indicators()

    def test_real_consensus_and_inclusive_qld_entry(self):
        result = calculate(CalculateRequest(indicators={
                    "cpi_pce_actual_pp": -0.1,
                    "cpi_pce_consensus_pp": 0,
                    "taiwan_exports_surprise_pct": 5,
                    "korea_chip_exports_yoy_pct": 10,
                    "qld_change_pct": 0.16,
                    "qld_above_vwap": False,
                    "us10y_micro_bps": 2,
                    "wti_change_pct": 0,
                    "hy_spread_change_bps": 0,
                    "us10y_fred_change_bps": 0,
                }))
        self.assertEqual(result["assets"]["QLD"]["score_total"], 82)
        self.assertEqual(result["assets"]["QLD"]["state"], "Operable")
        self.assertEqual(result["recommended"], "QLD")

    def test_inflation_veto_wins_at_inclusive_boundary(self):
        result = calculate(CalculateRequest(indicators={"cpi_pce_actual_pp": 0.2, "cpi_pce_consensus_pp": 0}))
        self.assertEqual(result["assets"]["QLD"]["score_total"], -100)
        self.assertEqual(result["assets"]["QLD"]["state"], "En Veto")

    def test_missing_consensus_invalidates_old_surprise_and_veto_boundary_is_exact(self):
        unknown = _derive_indicators({"cpi_pce_actual_pp": 0.5, "cpi_pce_surprise_pp": 0.2})
        self.assertIsNone(unknown["cpi_pce_surprise_pp"])
        known = _derive_indicators({"cpi_pce_actual_pp": 0.5, "cpi_pce_consensus_pp": 0.3})
        self.assertEqual(known["cpi_pce_surprise_pp"], 0.2)
        self.assertEqual(calculate_asset("QLD", known)["state"], "En Veto")

    def test_us_conflict_forces_zero_and_liquidity(self):
        result = calculate(CalculateRequest(indicators={"macro_us_favorable": True, "macro_us_adverse": True}))
        qld = result["assets"]["QLD"]
        self.assertEqual(qld["score_total"], 0)
        self.assertEqual(qld["state"], "Liquidez")

    def test_uso_spread_boundary_is_inclusive(self):
        result = calculate(CalculateRequest(indicators={
                    "crude_inventory_actual_m": -3,
                    "crude_inventory_consensus_m": 0,
                    "uso_above_vwap": True,
                    "uso_spread_pct": 0.03,
                }))
        uso = result["assets"]["USO"]
        self.assertEqual(uso["score_total"], 17)
        self.assertEqual(uso["microstructure_failures"], [])

    def test_kre_microstructure_veto_sets_minus_100(self):
        kre = calculate_asset("KRE", {"us10y_change_bps": 15.01})
        self.assertEqual(kre["score_total"], -100)
        self.assertEqual(kre["state"], "En Veto")

    def test_experimental_score_and_unknown_optional_vetoes(self):
        qld = calculate_asset("QLD", {
            "qld_change_pct": 0.16, "qld_above_vwap": True, "cpi_pce_actual_pp": 0.3,
            "hy_spread_change_bps": 0, "us10y_fred_change_bps": 0, "qld_news_score": 35,
        })
        self.assertEqual(qld["score_total"], 100)
        self.assertEqual(qld["state"], "Operable")
        self.assertTrue(qld["unverified_vetoes"])
        self.assertTrue(any(check["passed"] is None for check in qld["microstructure"]))
        qld = calculate_asset("QLD", {
            "qld_change_pct": 0.15, "qld_above_vwap": True, "cpi_pce_actual_pp": 0.31,
        })
        self.assertEqual(qld["score_total"], 17)
        self.assertEqual(qld["state"], "Liquidez")

    def test_experimental_scores_for_all_assets_and_existing_veto(self):
        indicators = {
            "qld_change_pct": 0.16, "qld_above_vwap": True,
            "uso_change_pct": 0.1, "uso_above_vwap": True, "uso_spread_pct": 0.03,
            "kre_change_pct": 0.21, "kre_above_vwap": True,
            "tlt_change_pct": 0.1, "tlt_above_vwap": True,
            "cpi_pce_actual_pp": 0.3, "hy_spread_change_bps": 0, "wti_fred_change_pct": 0.1,
            "us10y_fred_change_bps": 0,
            **{f"{ticker}_news_score": 35 for ticker in ("qld", "uso", "kre", "tlt")},
        }
        for ticker, macro in (("QLD", 65), ("USO", 65), ("KRE", 45), ("TLT", 45)):
            with self.subTest(ticker=ticker):
                result = calculate_asset(ticker, indicators)
                self.assertEqual(
                    (result["macro_score"], result["news_score"], result["total_score"]), (macro, 35, macro + 35))
                self.assertEqual(result["state"], "Operable")
        indicators["nfp_actual_k"] = -1
        self.assertEqual(calculate_asset("QLD", indicators)["state"], "En Veto")

    def test_news_tone_is_neutral_without_enough_headlines(self):
        def scores(*headlines):
            return news_scores([{"headline": text, "symbols": []} for text in headlines])

        self.assertEqual(scores("Stocks rally", "Stocks surge")["QLD"]["score"], 17)
        self.assertEqual(scores("Stocks rally", "Stocks surge", "Nasdaq jumps")["QLD"]["score"], 35)
        self.assertEqual(scores("Stocks plunge", "Markets slump", "Nasdaq tumbles")["QLD"]["score"], 0)
        rising_yields = scores("Treasury yields rise", "Treasury yields surge", "Treasury yields jump")
        self.assertEqual(rising_yields["TLT"]["score"], 0)

    def test_news_negation_and_duplicate_headlines(self):
        self.assertEqual(polarity("QLD", "Stocks face no recession"), 1)
        self.assertEqual(polarity("QLD", "Stocks do not rally"), -1)
        self.assertEqual(polarity("QLD", "Stocks no longer face recession"), 1)
        self.assertEqual(polarity("QLD", "Mercado sin caída"), 1)
        self.assertEqual(polarity("TLT", "Treasury yields do not rise"), 1)
        items = [{"headline": title, "symbols": ["QLD"]} for title in (
            "Stocks rally after strong earnings",
            "Stocks rally after strong earnings!",
            "Stocks rally after strong earning",
            "Stocks slump",
        )]
        score = news_scores(items)["QLD"]
        self.assertEqual((score["positive"], score["negative"], score["score"]), (1, 1, 17))
        different = news_scores([{"headline": title, "symbols": ["QLD"]} for title in (
            "Stocks rally after earnings", "Stocks do not rally after earnings", "Stocks plunge",
        )])["QLD"]
        self.assertEqual((different["positive"], different["negative"]), (1, 2))
        opposite = news_scores([{"headline": title, "symbols": ["QLD"]} for title in (
            "Markets rally after company releases its quarterly trading update",
            "Markets slump after company releases its quarterly trading update",
        )])["QLD"]
        self.assertEqual((opposite["positive"], opposite["negative"]), (1, 1))

    def test_position_size_uses_stop_risk_and_order_confirmation(self):
        request = PreviewRequest(ticker="QLD", account_capital_usd=10000, risk_pct=1, entry_price=100)
        preview = _preview(request)
        self.assertEqual(preview["shares"], 33.333333333)
        self.assertEqual(preview["estimated_max_loss_usd"], 100)
        self.assertEqual(preview["limit_price"], 100.05)

        capped = _preview(PreviewRequest(
            ticker="QLD", account_capital_usd=10000, risk_pct=1, entry_price=100, quantity=0.125
        ))
        self.assertEqual(capped["shares"], 0.125)

        with self.assertRaises(HTTPException) as rejected:
            order_submit(OrderRequest(**request.model_dump()))
        self.assertEqual(rejected.exception.status_code, 400)
        with self.assertRaises(HTTPException) as blocked:
            order_submit(OrderRequest(**request.model_dump(), confirmed=True))
        self.assertEqual(blocked.exception.status_code, 409)

    def test_star_simulation_spread_orb_and_usd_eur_tracker(self):
        class NoBrokerCalls:
            def __getattr__(self, _name):
                raise AssertionError("La simulación no debe llamar a Alpaca")

        with TemporaryDirectory() as temporary, patch("app.main.GATEWAY", NoBrokerCalls()):
            manager = ExecutionManager(Path(temporary) / "state.json", Path(temporary) / "trades.json")
            started = manager.start(ExecutionStartRequest(
                ticker="QLD", score_total=80, capital_usd=10000, eur_per_usd=0.92, mode="simulation"
            ))
            self.assertTrue(started["started"])
            self.assertEqual(started["active"]["strategy"], "STAR")

            first = manager.simulate_phase1(SimulatePhaseOneRequest(bid=100, ask=100.08, entry_price=100.08))
            self.assertEqual(first["active"]["phase1"]["status"], "FILLED")
            self.assertLessEqual(first["active"]["phase1"]["spread_pct"], 0.08)

            second = manager.simulate_phase2(SimulatePhaseTwoRequest(price=101, open_0930=100, close_0945=100.5, vwap=100.7))
            self.assertEqual(second["active"]["phase2"]["status"], "CONFIRMED")
            self.assertEqual(second["active"]["phase2"]["allocation_pct"], 50)

            closed = manager.finish_simulation(FinishSimulationRequest(result_pct=2, eur_per_usd=0.92))
            self.assertEqual(closed["metrics"]["simulation_closed_trades"], 1)
            self.assertEqual(closed["metrics"]["simulation_net_usd"], 200)
            self.assertEqual(closed["metrics"]["paper_closed_trades"], 0)
            self.assertEqual(closed["trades"][0]["result_eur"], 184)

    def test_star_skips_wide_spread_and_orb_confirmation_is_strict(self):
        with TemporaryDirectory() as temporary:
            manager = ExecutionManager(Path(temporary) / "state.json", Path(temporary) / "trades.json")
            manager.start(ExecutionStartRequest(
                ticker="USO", score_total=80, capital_usd=5000, eur_per_usd=0.9, mode="simulation"
            ))
            first = manager.simulate_phase1(SimulatePhaseOneRequest(bid=100, ask=100.09))
            self.assertEqual(first["active"]["phase1"]["status"], "SKIPPED_SPREAD")
            second = manager.simulate_phase2(SimulatePhaseTwoRequest(price=100.5, open_0930=100, close_0945=100, vwap=99.5))
            self.assertEqual(second["active"]["phase2"]["status"], "NO_CONFIRMATION")
            self.assertEqual(second["active"]["phase2"]["allocation_pct"], 0)

    def test_orb_mode_allocates_full_capital_only_after_breakout(self):
        with TemporaryDirectory() as temporary:
            manager = ExecutionManager(Path(temporary) / "state.json", Path(temporary) / "trades.json")
            started = manager.start(ExecutionStartRequest(
                ticker="KRE", score_total=60, capital_usd=7000, eur_per_usd=0.91, mode="simulation"
            ))
            self.assertEqual(started["active"]["strategy"], "ORB")
            result = manager.simulate_phase2(SimulatePhaseTwoRequest(price=51, open_0930=50, close_0945=50.9, vwap=50.8))
            self.assertEqual(result["active"]["phase2"]["status"], "CONFIRMED")
            self.assertEqual(result["active"]["phase2"]["allocation_pct"], 100)

    def test_score_below_threshold_or_veto_returns_liquidity(self):
        with TemporaryDirectory() as temporary:
            manager = ExecutionManager(Path(temporary) / "state.json", Path(temporary) / "trades.json")
            below = manager.start(ExecutionStartRequest(
                ticker="TLT", score_total=59, capital_usd=1000, eur_per_usd=0.9, mode="simulation"
            ))
            vetoed = manager.start(ExecutionStartRequest(
                ticker="TLT", score_total=90, capital_usd=1000, eur_per_usd=0.9, mode="simulation", veto=True
            ))
            self.assertEqual(below["stage"], "LIQUIDEZ")
            self.assertEqual(vetoed["stage"], "LIQUIDEZ")

    def test_paper_start_recalculates_client_score_from_indicators(self):
        class PaperGateway:
            is_paper = True

            def status(self):
                return {"configured": True}

            def has_open_positions(self):
                return False

        indicators = {
            "cpi_pce_actual_pp": -0.1,
            "cpi_pce_consensus_pp": 0,
            "taiwan_exports_surprise_pct": 5,
            "korea_chip_exports_yoy_pct": 10,
            "qld_change_pct": 0.16,
            "qld_above_vwap": False,
            "us10y_micro_bps": 2,
            "wti_change_pct": 0,
        }
        fixed_time = datetime(2026, 12, 22, 8, 0, tzinfo=ZoneInfo("America/New_York"))
        with TemporaryDirectory() as temporary, patch("app.main.STATE_ROOT", Path(temporary)), \
             patch("app.main.STATE_STARTUP_MISSING", set()), \
             patch("app.main.GATEWAY", PaperGateway()), \
             patch.object(ExecutionManager, "_now_et", return_value=fixed_time):
            for name in ("automatic_state.json", "daily_state.json"):
                (Path(temporary) / name).write_text("{}", encoding="utf-8")
            manager = ExecutionManager(Path(temporary) / "state.json", Path(temporary) / "trades.json")
            manager.recovery_checked = True
            result = manager.start(ExecutionStartRequest(
                ticker="QLD", score_total=99, capital_usd=30, eur_per_usd=0.92,
                indicators=indicators, mode="paper", confirmed=True,
            ), market={"symbols": {
                ticker: {"last_price": 100.0, "spread_pct": 0.01}
                for ticker in ("QLD", "USO", "KRE", "TLT")
            }})
            self.assertTrue(result["started"])
            self.assertEqual(result["active"]["score_total"], 65)
            self.assertEqual(result["active"]["strategy"], "ORB")

    def test_alpaca_requests_use_valid_limit_market_and_oto_types(self):
        class FakeTradingClient:
            def __init__(self):
                self.requests = []
                self.replacements = []

            def submit_order(self, order_data):
                self.requests.append(order_data)
                return SimpleNamespace(
                    id=f"order-{len(self.requests)}",
                    client_order_id=order_data.client_order_id,
                    status="new",
                    symbol=order_data.symbol,
                    side=order_data.side,
                    qty=order_data.qty,
                    filled_qty="0",
                    filled_avg_price=None,
                    limit_price=getattr(order_data, "limit_price", None),
                    stop_price=getattr(order_data, "stop_price", None),
                    group_role=None,
                    legs=[],
                )

            def replace_order_by_id(self, order_id, order_data):
                self.replacements.append((order_id, order_data))
                return SimpleNamespace(
                    id=order_id, client_order_id="native-stop", status="new",
                    symbol="QLD", side="sell", qty="0.125", filled_qty="0",
                    filled_avg_price=None, limit_price=None, stop_price=order_data.stop_price,
                    group_role=None, legs=[],
                )

        with patch.dict(os.environ, {"ALPACA_API_KEY": "paper-key", "ALPACA_SECRET_KEY": "paper-secret", "ALPACA_PAPER": "true"}):
            gateway = AlpacaGateway(CONFIG)
            fake_client = FakeTradingClient()
            gateway._client = fake_client
            gateway.submit_limit_buy("QLD", 5, 100, "phase-one", extended_hours=True)
            premarket = fake_client.requests[-1]
            self.assertEqual(premarket.type, OrderType.LIMIT)
            self.assertEqual(premarket.time_in_force, TimeInForce.DAY)
            self.assertTrue(premarket.extended_hours)
            self.assertIsNone(premarket.notional)

            gateway.submit_limit_buy("QLD", 0.125, 100, "fractional-entry")
            fractional = fake_client.requests[-1]
            self.assertEqual(fractional.qty, 0.125)
            self.assertIsNone(fractional.order_class)

            gateway.submit_limit_buy("QLD", 5, 100, "orb-entry", native_stop_price=97)
            orb = fake_client.requests[-1]
            self.assertEqual(orb.type, OrderType.LIMIT)
            self.assertEqual(orb.order_class, OrderClass.OTO)
            self.assertEqual(orb.stop_loss.stop_price, 97)

            gateway.submit_native_stop("QLD", 0.125, 97, "native-stop")
            self.assertEqual(fake_client.requests[-1].type, OrderType.STOP)
            self.assertEqual(fake_client.requests[-1].qty, 0.125)
            gateway.replace_native_stop("native-stop", 98)
            self.assertEqual(fake_client.replacements[-1][1].stop_price, 98)
            self.assertIsNone(fake_client.replacements[-1][1].qty)
            gateway.submit_market_sell("QLD", 0.125, "hard-exit")
            self.assertEqual(fake_client.requests[-1].type, OrderType.MARKET)
            self.assertEqual(fake_client.requests[-1].qty, 0.125)

    def test_account_summary_reports_cash_positions_equity_and_session_return(self):
        class FakeTradingClient:
            def get_account(self):
                return SimpleNamespace(cash="400", equity="1000", last_equity="950", currency="USD")

            def get_all_positions(self):
                return [SimpleNamespace(
                    symbol="QLD", qty="3", current_price="200", market_value="600",
                    unrealized_pl="30", unrealized_plpc="0.05",
                )]

        with patch.dict(os.environ, {"ALPACA_API_KEY": "paper-key", "ALPACA_SECRET_KEY": "paper-secret", "ALPACA_PAPER": "true"}):
            gateway = AlpacaGateway(CONFIG)
            gateway._client = FakeTradingClient()
            summary = gateway.account_summary()
        self.assertEqual(summary["cash"], 400)
        self.assertEqual(summary["assets_value"], 600)
        self.assertEqual(summary["equity"], 1000)
        self.assertEqual(summary["session_pnl"], 50)
        self.assertAlmostEqual(summary["session_return_pct"], 50 / 950 * 100)
        self.assertEqual(summary["positions"][0]["unrealized_return_pct"], 5)

    def test_simulated_deposit_is_confirmed_persistent_and_never_touches_paper(self):
        class NoPaperConnection:
            def status(self):
                return {"configured": False, "paper": True}

        with TemporaryDirectory() as temporary:
            store = SimulatedAccountStore(Path(temporary) / "simulation_account.json")
            self.assertEqual(store.summary()["cash"], 0)
            with patch("app.main.SIMULATED_ACCOUNT", store), patch("app.main.GATEWAY", NoPaperConnection()):
                with self.assertRaises(HTTPException) as unconfirmed:
                    simulated_deposit(SimulatedDepositRequest(amount_usd=750, confirmed=False))
                self.assertEqual(unconfirmed.exception.status_code, 400)
                result = simulated_deposit(SimulatedDepositRequest(amount_usd=750, confirmed=True))
                self.assertEqual(result["cash"], 750)
                self.assertTrue(result["simulated"])

            reloaded = SimulatedAccountStore(Path(temporary) / "simulation_account.json")
            self.assertEqual(reloaded.summary()["equity"], 750)

            class ConnectedPaper:
                def status(self):
                    return {"configured": True, "paper": True}

            with patch("app.main.SIMULATED_ACCOUNT", reloaded), patch("app.main.GATEWAY", ConnectedPaper()):
                with self.assertRaises(HTTPException) as paper_rejected:
                    simulated_deposit(SimulatedDepositRequest(amount_usd=100, confirmed=True))
                self.assertEqual(paper_rejected.exception.status_code, 409)

    def test_paper_start_recalculates_client_score_from_indicators(self):
        class PaperGateway:
            is_paper = True

            def status(self):
                return {"configured": True}

            def has_open_positions(self):
                return False

        indicators = {
            "cpi_pce_actual_pp": -0.1,
            "cpi_pce_consensus_pp": 0,
            "taiwan_exports_surprise_pct": 5,
            "korea_chip_exports_yoy_pct": 10,
            "qld_change_pct": 0.16,
            "qld_above_vwap": False,
            "us10y_micro_bps": 2,
            "wti_change_pct": 0,
            "hy_spread_change_bps": 0,
            "us10y_fred_change_bps": 1,
        }
        fixed_time = datetime(2026, 12, 22, 8, 0, tzinfo=ZoneInfo("America/New_York"))
        with TemporaryDirectory() as temporary, patch("app.main.STATE_ROOT", Path(temporary)), \
             patch("app.main.STATE_STARTUP_MISSING", set()), \
             patch("app.main.GATEWAY", PaperGateway()), \
             patch.object(ExecutionManager, "_now_et", return_value=fixed_time):
            for name in ("automatic_state.json", "daily_state.json"):
                (Path(temporary) / name).write_text("{}", encoding="utf-8")
            manager = ExecutionManager(Path(temporary) / "state.json", Path(temporary) / "trades.json")
            manager.recovery_checked = True
            result = manager.start(ExecutionStartRequest(
                ticker="QLD", score_total=99, capital_usd=30, eur_per_usd=0.92,
                indicators=indicators, mode="paper", confirmed=True,
            ), market={"symbols": {
                ticker: {"last_price": 100.0, "spread_pct": 0.1 if ticker == "KRE" else 0.01, "vwap": 99.5}
                for ticker in ("QLD", "USO", "KRE", "TLT")
            }})
            self.assertTrue(result["started"])
            self.assertEqual(result["active"]["score_total"], 62)
            self.assertEqual(result["active"]["strategy"], "ORB")


if __name__ == "__main__":
    unittest.main()
