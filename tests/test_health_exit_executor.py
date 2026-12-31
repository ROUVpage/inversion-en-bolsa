import json
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from zoneinfo import ZoneInfo

from app.auto_scheduler import AutoScheduler
from app.health_position_monitor import RISK_CONFIG, plan_health_position
from app.main import DailyAutopilot


ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 23, 10, 0, tzinfo=ET)


class HealthExitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.patch_root = patch("app.main.STATE_ROOT", self.root)
        self.patch_root.start()
        self.addCleanup(self.patch_root.stop)
        self.autopilot = DailyAutopilot()
        self.gateway = MagicMock()
        self.gateway.is_paper = True
        self.gateway.config = {"safety": {"paper_trading_default": True}}
        self.gateway.market_close_et.return_value = NOW.replace(hour=16)
        self.gateway.get_open_orders.return_value = []
        self.gateway.get_position.return_value = {"qty": 0.1, "avg_entry_price": 100}
        self.gateway.market_snapshot.return_value = SimpleNamespace(
            latest_trade=SimpleNamespace(timestamp=NOW, price=200)
        )
        self.gateway.close_position.side_effect = lambda ticker: {
            "id": "broker-order", "client_order_id": "broker-client-id",
            "symbol": ticker, "side": "sell", "status": "partially_filled",
        }
        self.source = {"verified": True, "mode": "live", "trading_safe": True, "source": "alpaca", "fallbacks": {}}
        self.plan = plan_health_position(
            "LLY", 100, 200, orb_low=99.5, vwap=99.8, high_water_price=200,
            protection={"verified": False, "reason": "Sin stop confirmado"},
        )
        self.suggestions = {"LLY": {
            "position_id": "position-1", "plan": self.plan, "observed_at_et": NOW.isoformat(),
            "execution_source": self.source,
        }}

    def records(self):
        return json.loads((self.root / "data" / "audit_log.json").read_text(encoding="utf-8"))

    async def test_safe_lock_suggestion_and_existing_result_are_preserved(self):
        path = self.root / "data" / "audit_log.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps([{"fecha": "2026-12-23", "ticker": "LLY",
                                     "resultado_final": {"result_usd": 3}}]), encoding="utf-8")
        with patch.dict(os.environ, {"AUTO_TRADE_ENABLED": "false"}):
            for _ in range(2):
                result = self.autopilot.execute_exit_suggestions(
                    NOW, self.suggestions, self.gateway, paper_execution_enabled=True
                )
                self.assertEqual(result["LLY"], "BLOQUEADA")
        with patch.dict(os.environ, {"AUTO_TRADE_ENABLED": "true"}):
            self.autopilot.execute_exit_suggestions(NOW, self.suggestions, self.gateway)
        self.gateway.close_position.assert_not_called()
        self.gateway.get_position.assert_not_called()
        record = self.records()[0]
        self.assertEqual(record["resultado_final"], {"result_usd": 3})
        self.assertEqual(len(record["salidas_automaticas"]), 1)
        self.assertEqual(len(record["salidas_automaticas"][0]["eventos"]), 1)

    async def test_scheduler_executes_once_and_phase3_keeps_partial_unconfirmed(self):
        source_position = {
            "ticker": "LLY", "position_id": "position-1", "entry_price": 100,
            "current_price": 200, "observed_at": NOW.isoformat(), "orb_low": 99.5,
            "vwap": 99.8, "high_water_price": 200,
            "protection": {"verified": False, "reason": "Sin stop confirmado"},
            "execution_source": self.source,
        }
        provider = Mock(return_value={"account_mode": "paper", "positions": [source_position], "closed_positions": []})
        executor = lambda now, data: self.autopilot.execute_exit_suggestions(
            now, data, self.gateway, paper_execution_enabled=True
        )
        scheduler = AutoScheduler(self.root, self.gateway, self.autopilot, MagicMock(), state_root=self.root,
                                  health_position_provider=provider, health_exit_executor=executor)
        scheduler._now_et = Mock(return_value=NOW)
        with patch.dict(os.environ, {"AUTO_TRADE_ENABLED": "true"}):
            await scheduler.schedule_health_positions(NOW)
            await scheduler.schedule_health_positions(NOW)
            restarted = DailyAutopilot()
            self.assertEqual(restarted.execute_exit_suggestions(
                NOW, self.suggestions, self.gateway, paper_execution_enabled=True
            )["LLY"], "DUPLICADA")
            stop_plan = plan_health_position(
                "LLY", 100, 98.8, orb_low=99.5, vwap=99.8,
                protection={"verified": False, "reason": "Sin stop confirmado"},
            )
            stop_suggestion = {"LLY": {**self.suggestions["LLY"], "plan": stop_plan}}
            self.gateway.market_snapshot.return_value.latest_trade.price = 98.8
            self.assertEqual(restarted.execute_exit_suggestions(
                NOW, stop_suggestion, self.gateway, paper_execution_enabled=True
            )["LLY"], "BLOQUEADA")
        self.gateway.close_position.assert_called_once_with("LLY")
        entry = self.records()[0]
        self.assertIsNone(entry["resultado_final"])
        self.assertEqual([event["estado"] for event in entry["salidas_automaticas"][0]["eventos"]],
                         ["PENDIENTE_ENVIO", "PARCIAL"])
        with patch("app.main.AUTOMATIC") as automatic, patch("app.main.EXECUTION") as execution:
            automatic.state, execution.state = {}, {}
            self.autopilot.write_phase3_audit(NOW.replace(hour=16, minute=5))
        record = self.records()[0]
        self.assertNotIn("_pendiente_fase3", record)
        self.assertIsNone(record["resultado_final"])
        self.assertEqual(record["salidas_automaticas"][0]["estado"], "PARCIAL")

    async def test_uncertain_failure_is_audited_once_without_losing_other_result(self):
        path = self.root / "data" / "audit_log.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps([{"fecha": "2026-12-23", "ticker": "ABBV",
                                     "resultado_final": {"result_usd": 5}}]), encoding="utf-8")
        self.gateway.close_position.side_effect = TimeoutError("respuesta no recibida")
        with patch.dict(os.environ, {"AUTO_TRADE_ENABLED": "true"}):
            first = self.autopilot.execute_exit_suggestions(NOW, self.suggestions, self.gateway,
                                                            paper_execution_enabled=True)
            second = DailyAutopilot().execute_exit_suggestions(NOW, self.suggestions, self.gateway,
                                                               paper_execution_enabled=True)
        self.assertEqual((first["LLY"], second["LLY"]), ("INCIERTA", "DUPLICADA"))
        self.gateway.close_position.assert_called_once()
        records = {record["ticker"]: record for record in self.records()}
        self.assertEqual(records["ABBV"]["resultado_final"], {"result_usd": 5})
        self.assertIsNone(records["LLY"]["resultado_final"])
        events = records["LLY"]["salidas_automaticas"][0]["eventos"]
        self.assertEqual([item["estado"] for item in events], ["PENDIENTE_ENVIO", "INCIERTA"])
        self.assertIn("respuesta no recibida", events[-1]["detalle"])

    async def test_reconciles_broker_fill_without_inventing_final_result(self):
        client_id = "HEALTH-20261223-LLY-X2"
        with patch.dict(os.environ, {"AUTO_TRADE_ENABLED": "true"}):
            self.autopilot.execute_exit_suggestions(NOW, self.suggestions, self.gateway,
                                                   paper_execution_enabled=True)
        self.gateway.get_order.return_value = {
            "id": "broker-order", "client_order_id": client_id,
            "symbol": "LLY", "side": "sell", "status": "filled",
        }
        with patch.dict(os.environ, {"AUTO_TRADE_ENABLED": "false"}):
            self.autopilot.reconcile_exit_orders(NOW, self.gateway)
            self.autopilot.reconcile_exit_orders(NOW, self.gateway)
        self.gateway.get_order.assert_called_once_with(order_id="broker-order")
        self.gateway.close_position.assert_called_once()
        record = self.records()[0]
        self.assertIsNone(record["resultado_final"])
        self.assertEqual([event["estado"] for event in record["salidas_automaticas"][0]["eventos"]],
                         ["PENDIENTE_ENVIO", "PARCIAL", "EJECUTADA"])

    async def test_confirmed_broker_rejection_is_audited_without_resubmitting(self):
        self.gateway.close_position.side_effect = lambda ticker: {
            "id": "rejected-order", "client_order_id": "broker-client-id",
            "symbol": ticker, "side": "sell", "status": "rejected",
        }
        with patch.dict(os.environ, {"AUTO_TRADE_ENABLED": "true"}):
            first = self.autopilot.execute_exit_suggestions(NOW, self.suggestions, self.gateway,
                                                            paper_execution_enabled=True)
            second = self.autopilot.execute_exit_suggestions(NOW, self.suggestions, self.gateway,
                                                             paper_execution_enabled=True)
        self.assertEqual((first["LLY"], second["LLY"]), ("RECHAZADA", "DUPLICADA"))
        self.gateway.close_position.assert_called_once()
        self.assertEqual(self.records()[0]["salidas_automaticas"][0]["estado"], "RECHAZADA")

    async def test_concurrent_retries_never_submit_twice(self):
        barrier = threading.Barrier(2)

        def position(_ticker):
            barrier.wait(timeout=5)
            return {"qty": 0.1, "avg_entry_price": 100}

        self.gateway.get_position.side_effect = position

        def execute():
            try:
                return DailyAutopilot().execute_exit_suggestions(
                    NOW, self.suggestions, self.gateway, paper_execution_enabled=True
                )
            except RuntimeError as error:
                return str(error)

        with patch.dict(os.environ, {"AUTO_TRADE_ENABLED": "true"}), ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(execute) for _ in range(2)]
            [future.result(timeout=10) for future in futures]
        self.gateway.close_position.assert_called_once_with("LLY")

    async def test_protective_orders_fallback_and_stale_price_block_execution(self):
        cases = (
            ("orden", lambda: self.gateway.get_open_orders.return_value.append(
                {"symbol": "LLY", "side": "sell", "legs": []})),
            ("fuente", lambda: self.source.update({"source": "yahoo"})),
            ("fixture", lambda: self.source.update({"mode": "fixture"})),
            ("precio", lambda: setattr(self.gateway.market_snapshot.return_value.latest_trade,
                                       "timestamp", NOW - timedelta(seconds=31))),
        )
        with patch.dict(os.environ, {"AUTO_TRADE_ENABLED": "true"}):
            for _, setup in cases:
                self.gateway.get_open_orders.return_value = []
                self.source["source"] = "alpaca"
                self.source["mode"] = "live"
                self.gateway.market_snapshot.return_value.latest_trade.timestamp = NOW
                setup()
                result = self.autopilot.execute_exit_suggestions(
                    NOW, self.suggestions, self.gateway, paper_execution_enabled=True
                )
                self.assertEqual(result["LLY"], "BLOQUEADA")
        self.gateway.close_position.assert_not_called()

    async def test_x2_trailing_exit_is_audited_and_reconciled_without_duplicates(self):
        with patch.dict(RISK_CONFIG, {"ENABLE_X2_TRAILING": True}):
            plan = plan_health_position(
                "LLY", 100, 213.4, orb_low=99.5, vwap=99.8, high_water_price=220,
                protection={"verified": True, "reason": None},
            )
            suggestions = {"LLY": {**self.suggestions["LLY"], "plan": plan}}
            self.gateway.market_snapshot.return_value.latest_trade.price = 213.4
            with patch.dict(os.environ, {"AUTO_TRADE_ENABLED": "false"}):
                self.assertEqual(self.autopilot.execute_exit_suggestions(
                    NOW, suggestions, self.gateway, paper_execution_enabled=True
                )["LLY"], "BLOQUEADA")
            self.gateway.close_position.assert_not_called()
            with patch.dict(os.environ, {"AUTO_TRADE_ENABLED": "true"}):
                first = self.autopilot.execute_exit_suggestions(
                    NOW, suggestions, self.gateway, paper_execution_enabled=True
                )
                second = self.autopilot.execute_exit_suggestions(
                    NOW, suggestions, self.gateway, paper_execution_enabled=True
                )
                self.assertEqual((first["LLY"], second["LLY"]), ("PARCIAL", "DUPLICADA"))
                self.gateway.get_order.return_value = {
                    "id": "broker-order", "symbol": "LLY", "side": "sell", "status": "filled",
                }
                self.autopilot.reconcile_exit_orders(NOW, self.gateway)
            self.gateway.close_position.assert_called_once_with("LLY")
            attempt = self.records()[0]["salidas_automaticas"][0]
            self.assertEqual((attempt["motivo"], attempt["estado"]), ("X2_TRAILING_STOP", "EJECUTADA"))

    async def test_stale_x2_mode_or_unverified_high_blocks_exit(self):
        with patch.dict(RISK_CONFIG, {"ENABLE_X2_TRAILING": True}):
            stale = self.autopilot.execute_exit_suggestions(
                NOW, self.suggestions, self.gateway, paper_execution_enabled=True
            )
            self.assertEqual(stale["LLY"], "BLOQUEADA")
            plan = plan_health_position(
                "LLY", 100, 213.4, orb_low=99.5, vwap=99.8, high_water_price=220,
                protection={"verified": True, "reason": None},
            )
            plan["high_water_price"] = 199
            suggestions = {"LLY": {**self.suggestions["LLY"], "plan": plan}}
            invalid = self.autopilot.execute_exit_suggestions(
                NOW, suggestions, self.gateway, paper_execution_enabled=True
            )
            self.assertEqual(invalid["LLY"], "BLOQUEADA")
        self.gateway.close_position.assert_not_called()
        self.assertIn("máximo previo", self.records()[0]["salidas_automaticas"][-1]["eventos"][-1]["detalle"])


if __name__ == "__main__":
    unittest.main()
