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
from fastapi import HTTPException

from app.main import AutomaticManager, AutomaticModeRequest, DailyAutopilot, ExecutionManager, automatic_configure


ET = ZoneInfo("America/New_York")


def et(hour, minute):
    return datetime(2026, 12, 23, hour, minute, tzinfo=ET)


class AutoSafetyTests(unittest.TestCase):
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

    def test_fractional_buy_rounds_down_within_each_phase_budget(self):
        with TemporaryDirectory() as directory, patch("app.main.GATEWAY") as gateway:
            manager = ExecutionManager(Path(directory) / "paper.json")
            manager.state = {
                "capital_usd": 30, "ticker": "QLD", "session_id": "fractional-session",
                "entry_orders": [],
            }
            gateway.is_fractionable.return_value = True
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
             patch("app.main.AUTOMATIC._entry_indicators", side_effect=ValueError("Veto activo")):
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
