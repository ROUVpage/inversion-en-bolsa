import asyncio
import json
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from zoneinfo import ZoneInfo

from app.auto_scheduler import AutoScheduler
from app.health_position_monitor import RISK_CONFIG
from app.main import DailyAutopilot, app, lifespan


ET = ZoneInfo("America/New_York")


def et(hour, minute, second=0):
    return datetime(2026, 12, 23, hour, minute, second, tzinfo=ET)


class HealthMonitorIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.state_patch = patch("app.main.STATE_ROOT", self.root)
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.automatic_patch = patch("app.main.AUTOMATIC")
        self.automatic = self.automatic_patch.start()
        self.addCleanup(self.automatic_patch.stop)
        self.automatic.state = {}
        self.execution_patch = patch("app.main.EXECUTION")
        self.execution = self.execution_patch.start()
        self.addCleanup(self.execution_patch.stop)
        self.execution.state = {}
        self.gateway = MagicMock()
        self.gateway.market_close_et.return_value = et(16, 0)
        self.snapshot = {"account_mode": "paper", "positions": [], "closed_positions": []}
        self.provider = Mock(side_effect=lambda now: self.snapshot)
        self.autopilot = DailyAutopilot()
        self.scheduler = AutoScheduler(self.root, self.gateway, self.autopilot, MagicMock(),
                                       state_root=self.root, health_position_provider=self.provider)

    def position(self, now, price):
        return {
            "ticker": "LLY", "position_id": "paper-position-1", "entry_price": 100,
            "current_price": price, "observed_at": now.isoformat(),
            "orb_low": 99.5, "vwap": 99.8, "high_water_price": 100,
            "protection": {"verified": False, "reason": "Stop no confirmado"},
        }

    def closed_position(self):
        return {
            "ticker": "LLY", "position_id": "paper-position-1", "confirmed": True,
            "opened_at": et(9, 45).isoformat(), "closed_at": et(15, 52).isoformat(),
            "entry_fills": [{"qty": 0.1, "price": 100}],
            "exit_fills": [{"qty": 0.1, "price": 200}], "exit_reason": "TAKE_PROFIT_X2",
        }

    def monitor_state(self):
        path = self.root / "data" / "health_position_monitor.json"
        return json.loads(path.read_text(encoding="utf-8"))["sessions"]["2026-12-23"]["LLY"]

    async def test_lifespan_injects_provider_into_running_scheduler(self):
        self.scheduler.health_position_provider = None
        self.scheduler.start = Mock()
        self.scheduler.stop = AsyncMock()
        self.execution.stop_worker = AsyncMock()
        self.automatic.stop_worker = AsyncMock()
        app.state.health_position_provider = self.provider
        self.addCleanup(lambda: delattr(app.state, "health_position_provider"))
        with patch("app.main.SCHEDULER", self.scheduler), patch("app.main.COLLECTOR") as collector, \
             patch("app.main.AUTOPILOT") as autopilot, patch("app.main.validate_state_directory", return_value=set()):
            collector.stop = AsyncMock()
            autopilot.stop = AsyncMock()
            async with lifespan(app):
                self.assertIs(self.scheduler.health_position_provider, self.provider)
                self.scheduler.start.assert_called_once()
            self.scheduler.stop.assert_awaited_once()

    async def test_scheduler_evaluates_position_and_preserves_trailing_on_restart(self):
        self.snapshot["positions"] = [self.position(et(10, 0), 102)]
        self.scheduler._now_et = Mock(return_value=et(10, 0))
        with patch("app.auto_scheduler.asyncio.sleep", new=AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.scheduler.run_health_positions()
        first = self.monitor_state()["plan"]
        self.assertEqual(first["initial_stop"], 99.8)
        self.assertTrue(first["trailing_active"])
        self.assertEqual(first["stop_loss"], 100.47)
        self.assertFalse(first["protection_verified"])

        self.snapshot["positions"] = [self.position(et(10, 0, 4), 100.4)]
        restarted = AutoScheduler(self.root, self.gateway, self.autopilot, MagicMock(),
                                  state_root=self.root, health_position_provider=self.provider)
        await restarted.schedule_health_positions(et(10, 0, 4))
        plan = self.monitor_state()["plan"]
        self.assertEqual((plan["high_water_price"], plan["stop_loss"], plan["action"]),
                         (102, 100.47, "CLOSE_STOP"))
        await restarted.schedule_health_positions(et(10, 2))
        self.assertIn("precio no es reciente", restarted.health_position_error)
        self.assertEqual(self.monitor_state()["plan"], plan)
        self.gateway.submit_market_sell.assert_not_called()
        self.gateway.submit_limit_buy.assert_not_called()

    async def test_audit_persists_late_confirmed_x2_once(self):
        self.snapshot["positions"] = [self.position(et(15, 52), 200)]
        await self.scheduler.schedule_health_positions(et(15, 52))
        self.assertEqual(self.monitor_state()["plan"]["action"], "CLOSE_TAKE_PROFIT_X2")
        self.snapshot["positions"] = []
        self.scheduler._now_et = Mock(return_value=et(16, 5))
        await self.scheduler.schedule_phase3(et(16, 5))
        path = self.root / "data" / "audit_log.json"
        self.assertIsNone(json.loads(path.read_text(encoding="utf-8"))[0]["resultado_final"])

        self.snapshot["closed_positions"] = [self.closed_position()]
        await self.scheduler.schedule_phase3(et(16, 6))
        original = path.read_bytes()
        records = json.loads(original)
        self.assertEqual(len(records), 5)
        self.assertEqual(records[0]["salida_sugerida"], "CLOSE_TAKE_PROFIT_X2")
        self.assertEqual(records[0]["resultado_final"]["result_usd"], 10)
        self.assertEqual(records[0]["resultado_final"]["exit_reason"], "TAKE_PROFIT_X2")
        await self.scheduler.schedule_phase3(et(16, 7))
        self.assertEqual(path.read_bytes(), original)
        self.gateway.submit_market_sell.assert_not_called()

    async def test_unconfirmed_or_partial_closure_is_not_recorded(self):
        closed = self.closed_position()
        closed["confirmed"] = False
        self.snapshot["closed_positions"] = [closed]
        self.scheduler._now_et = Mock(return_value=et(16, 5))
        await self.scheduler.schedule_phase3(et(16, 5))
        self.assertIn("no está confirmado", self.scheduler.health_position_error)
        path = self.root / "data" / "audit_log.json"
        self.assertIsNone(json.loads(path.read_text(encoding="utf-8"))[0]["resultado_final"])
        closed["confirmed"] = True
        closed["exit_fills"][0]["qty"] = 0.05
        await self.scheduler.schedule_phase3(et(16, 6))
        self.assertIn("cierre total", self.scheduler.health_position_error)
        self.assertIsNone(json.loads(path.read_text(encoding="utf-8"))[0]["resultado_final"])

    async def test_x2_trailing_survives_restart_and_audit_records_confirmed_reason(self):
        with patch.dict(RISK_CONFIG, {"ENABLE_X2_TRAILING": True}):
            self.snapshot["positions"] = [self.position(et(10, 0), 200)]
            await self.scheduler.schedule_health_positions(et(10, 0))
            self.assertEqual((self.monitor_state()["plan"]["action"], self.monitor_state()["plan"]["stop_loss"]),
                             ("HOLD", 195))
            self.snapshot["positions"] = [self.position(et(10, 0, 4), 220)]
            await self.scheduler.schedule_health_positions(et(10, 0, 4))
            self.assertEqual(self.monitor_state()["plan"]["stop_loss"], 213.4)

            restarted = AutoScheduler(self.root, self.gateway, self.autopilot, MagicMock(),
                                      state_root=self.root, health_position_provider=self.provider)
            self.snapshot["positions"] = [self.position(et(10, 0, 8), 214)]
            await restarted.schedule_health_positions(et(10, 0, 8))
            self.assertEqual((self.monitor_state()["plan"]["action"], self.monitor_state()["plan"]["stop_loss"]),
                             ("HOLD", 213.4))
            self.snapshot["positions"] = [self.position(et(10, 0, 12), 213.4)]
            await restarted.schedule_health_positions(et(10, 0, 12))
            self.assertEqual(self.monitor_state()["plan"]["action"], "X2_TRAILING_STOP")

            self.snapshot["positions"] = []
            closed = self.closed_position()
            closed["exit_reason"] = "X2_TRAILING_STOP"
            self.snapshot["closed_positions"] = [closed]
            restarted._now_et = Mock(return_value=et(16, 5))
            await restarted.schedule_phase3(et(16, 5))
            records = json.loads((self.root / "data" / "audit_log.json").read_text(encoding="utf-8"))
            self.assertEqual(records[0]["salida_sugerida"], "X2_TRAILING_STOP")
            self.assertEqual(records[0]["resultado_final"]["exit_reason"], "X2_TRAILING_STOP")


if __name__ == "__main__":
    unittest.main()
