import asyncio
import json
import os
import shutil
import subprocess
import sys
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from httpx import ASGITransport, AsyncClient

from app.auto_scheduler import AutoScheduler, radar_delay
from app.main import DailyAutopilot, app


ET = ZoneInfo("America/New_York")


def et(day, hour, minute, second=0):
    return datetime(2026, 12, day, hour, minute, second, tzinfo=ET)


class RadarIntervalTests(unittest.TestCase):
    def test_dynamic_intervals_and_boundaries(self):
        self.assertEqual(radar_delay(et(23, 8, 29, 10), et(23, 8, 29)), 20)
        self.assertEqual(radar_delay(et(23, 8, 34, 50), et(23, 8, 34, 30)), 10)
        self.assertEqual(radar_delay(et(23, 8, 35), et(23, 8, 34, 30)), 30)
        self.assertEqual(radar_delay(et(23, 10, 0, 10), et(23, 10, 0)), 50)
        self.assertEqual(radar_delay(et(23, 8, 28), et(23, 8, 27, 45)), 0)

    def test_daily_report_module_runs_in_subprocess(self):
        project = Path(__file__).resolve().parent.parent
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "app").mkdir()
            for name in ("macro_daily_report.py", "alpaca_client.py"):
                shutil.copy2(project / "app" / name, root / "app" / name)
            (root / "config_macro.json").write_text(json.dumps({
                "macro_sources": {"rss_urls": [], "alpaca_news": False}
            }), encoding="utf-8")
            code = f"import sys,runpy; sys.path[:0] = {[str(root)] + sys.path!r}; runpy.run_module('app.macro_daily_report', run_name='__main__')"
            env = {**os.environ, "FRED_API_KEY": "", "MACRO_API_KEY": ""}
            result = subprocess.run([sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            output = json.loads((root / "auto_indicators.json").read_text(encoding="utf-8"))
            self.assertIsNone(output["fred_series"]["FEDFUNDS"]["latest"])
            self.assertIsNone(output["consensus"])
            self.assertTrue(any("FRED_API_KEY" in error for error in output["sources_failed"]))
            self.assertIn("updated_at_et", output)


class DailySchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_manual_endpoint_accepts_request_and_reports_conflict(self):
        auth = {"WEB_AUTH_USERNAME": "test", "WEB_AUTH_PASSWORD": "test-password",
                "WEB_SESSION_SECRET": "a" * 32, "WEB_COOKIE_SECURE": "false"}
        with patch.dict(os.environ, auth), \
             patch("app.main.SCHEDULER.start_manual", new_callable=AsyncMock) as start:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                login = await client.post("/login", data={"username": "test", "password": "test-password"},
                                          headers={"Origin": "http://test"})
                self.assertEqual(login.status_code, 303)
                response = await client.post("/api/macro-study/run-now", headers={"Origin": "http://test"})
                self.assertEqual(response.status_code, 202)
                self.assertEqual(response.json(), {"status": "running"})
                start.side_effect = RuntimeError("Ya hay un estudio manual en curso.")
                response = await client.post("/api/macro-study/run-now", headers={"Origin": "http://test"})
                self.assertEqual(response.status_code, 409)
                self.assertIn("en curso", response.json()["detail"])

    async def test_only_one_scheduler_can_start_for_same_directory(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            collector = SimpleNamespace(cycle_lock=asyncio.Lock())
            first = AutoScheduler(root, MagicMock(), MagicMock(), collector)
            second = AutoScheduler(root, MagicMock(), MagicMock(), collector)
            with patch.object(first, "run", new_callable=AsyncMock), patch.object(second, "run", new_callable=AsyncMock):
                first.start()
                try:
                    with self.assertRaisesRegex(RuntimeError, "planificador activo"):
                        second.start()
                finally:
                    await first.stop()
                second.start()
                await second.stop()

    async def test_daily_study_runs_once_on_market_day(self):
        with TemporaryDirectory() as directory:
            autopilot = DailyAutopilot()
            autopilot.state_path = Path(directory) / "daily_state.json"
            gateway = MagicMock()
            gateway.market_close_et.return_value = et(23, 16, 0)
            collector = SimpleNamespace(cycle_lock=asyncio.Lock())
            scheduler = AutoScheduler(Path(directory), gateway, autopilot, collector)
            process = MagicMock(returncode=0)
            process.communicate = AsyncMock(return_value=(b"{}", b""))
            with patch.object(scheduler, "_now_et", return_value=et(23, 7, 45)), \
                 patch("app.auto_scheduler.asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=process) as launch:
                await scheduler.run_daily(et(23, 7, 44))
                await scheduler.run_daily(et(26, 8, 0))
                launch.assert_not_called()
                await asyncio.gather(scheduler.run_daily(et(23, 7, 45)), scheduler.run_daily(et(23, 7, 45)))
                await scheduler.run_daily(et(23, 8, 0))
                launch.assert_awaited_once()
            state = json.loads(autopilot.state_path.read_text(encoding="utf-8"))
            self.assertTrue(state["daily_study_done"])
            self.assertEqual(state["daily_study_at_et"], et(23, 7, 45).isoformat())
            self.assertEqual(state["daily_study_status"], "ok")

    async def test_interrupted_study_is_recorded_as_error_without_retry(self):
        with TemporaryDirectory() as directory:
            autopilot = DailyAutopilot()
            autopilot.state_path = Path(directory) / "daily_state.json"
            self.assertTrue(autopilot.reserve_daily_study(et(23, 7, 45)))
            autopilot.recover_interrupted_daily_study()
            state = json.loads(autopilot.state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["daily_study_status"], "error")
            self.assertTrue(autopilot.daily_study_reserved(et(23, 8, 0)))

    async def test_failure_is_recorded_and_not_relaunched(self):
        with TemporaryDirectory() as directory:
            autopilot = DailyAutopilot()
            autopilot.state_path = Path(directory) / "daily_state.json"
            gateway = MagicMock()
            gateway.market_close_et.return_value = et(23, 16, 0)
            scheduler = AutoScheduler(Path(directory), gateway, autopilot, SimpleNamespace(cycle_lock=asyncio.Lock()))
            process = MagicMock(returncode=1)
            process.communicate = AsyncMock(return_value=(b"", b"fuente no disponible"))
            with patch.object(scheduler, "_now_et", return_value=et(23, 7, 45)), \
                 patch("app.auto_scheduler.asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=process) as launch, \
                 self.assertLogs("app.auto_scheduler", level="ERROR"):
                await scheduler.run_daily(et(23, 7, 45))
                await scheduler.run_daily(et(23, 8, 0))
                launch.assert_awaited_once()
            state = json.loads(autopilot.state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["daily_study_status"], "error")
            self.assertIn("fuente no disponible", state["daily_study_error"])

    async def test_incomplete_report_is_recorded_as_error(self):
        with TemporaryDirectory() as directory:
            autopilot = DailyAutopilot()
            autopilot.state_path = Path(directory) / "daily_state.json"
            gateway = MagicMock()
            gateway.market_close_et.return_value = et(23, 16, 0)
            scheduler = AutoScheduler(Path(directory), gateway, autopilot, SimpleNamespace(cycle_lock=asyncio.Lock()))
            process = MagicMock(returncode=0)
            process.communicate = AsyncMock(return_value=(
                json.dumps({"macro_complete": False, "sources_failed": ["Indicadores faltantes"]}).encode(), b"",
            ))
            with patch.object(scheduler, "_now_et", return_value=et(23, 7, 45)), \
                 patch("app.auto_scheduler.asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=process):
                await scheduler.run_daily(et(23, 7, 45))
            state = json.loads(autopilot.state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["daily_study_status"], "error")
            self.assertIn("Indicadores faltantes", state["daily_study_error"])

    async def test_holiday_does_not_launch(self):
        with TemporaryDirectory() as directory:
            autopilot = DailyAutopilot()
            autopilot.state_path = Path(directory) / "daily_state.json"
            gateway = MagicMock()
            gateway.market_close_et.return_value = None
            scheduler = AutoScheduler(Path(directory), gateway, autopilot, SimpleNamespace(cycle_lock=asyncio.Lock()))
            with patch("app.auto_scheduler.asyncio.create_subprocess_exec", new_callable=AsyncMock) as launch:
                await scheduler.run_daily(et(25, 7, 45))
                launch.assert_not_called()
            self.assertFalse(autopilot.state_path.exists())

    async def test_manual_study_repeats_on_weekend_without_changing_daily_guard(self):
        with TemporaryDirectory() as directory:
            autopilot = DailyAutopilot()
            autopilot.state_path = Path(directory) / "daily_state.json"
            autopilot._write_state({"date": "2026-12-26", "daily_study_done": True, "daily_study_status": "ok"})
            scheduler = AutoScheduler(Path(directory), MagicMock(), autopilot, SimpleNamespace(cycle_lock=asyncio.Lock()))
            scheduler.task = asyncio.create_task(asyncio.sleep(60))
            process = MagicMock(returncode=0)
            process.communicate = AsyncMock(return_value=(b"{}", b""))
            try:
                with patch.object(scheduler, "_now_et", return_value=et(26, 10, 0)), \
                     patch("app.auto_scheduler.asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=process) as launch:
                    await scheduler.start_manual()
                    await scheduler.manual_task
                    await scheduler.start_manual()
                    await scheduler.manual_task
                self.assertEqual(launch.await_count, 2)
                state = autopilot._read_state()
                self.assertEqual(state["manual_study_status"], "ok")
                self.assertTrue(state["daily_study_done"])
                self.assertEqual(state["daily_study_status"], "ok")
            finally:
                await scheduler.stop()

    async def test_manual_study_rejects_overlap_and_records_interruption(self):
        with TemporaryDirectory() as directory:
            autopilot = DailyAutopilot()
            autopilot.state_path = Path(directory) / "daily_state.json"
            cycle_lock = asyncio.Lock()
            await cycle_lock.acquire()
            scheduler = AutoScheduler(Path(directory), MagicMock(), autopilot, SimpleNamespace(cycle_lock=cycle_lock))
            scheduler.task = asyncio.create_task(asyncio.sleep(60))
            try:
                with patch.object(scheduler, "_now_et", return_value=et(26, 10, 0)):
                    await scheduler.start_manual()
                    await asyncio.sleep(0)
                    with self.assertRaisesRegex(RuntimeError, "en curso"):
                        await scheduler.start_manual()
                    await scheduler.stop()
                self.assertEqual(autopilot._read_state()["manual_study_status"], "error")
            finally:
                cycle_lock.release()

    async def test_manual_study_records_incomplete_result(self):
        with TemporaryDirectory() as directory:
            autopilot = DailyAutopilot()
            autopilot.state_path = Path(directory) / "daily_state.json"
            scheduler = AutoScheduler(Path(directory), MagicMock(), autopilot, SimpleNamespace(cycle_lock=asyncio.Lock()))
            scheduler.task = asyncio.create_task(asyncio.sleep(60))
            process = MagicMock(returncode=0)
            process.communicate = AsyncMock(return_value=(b'{"macro_complete":false,"sources_failed":["FRED no disponible"]}', b""))
            try:
                with patch.object(scheduler, "_now_et", return_value=et(26, 10, 0)), \
                     patch("app.auto_scheduler.asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=process):
                    await scheduler.start_manual()
                    await scheduler.manual_task
                state = autopilot._read_state()
                self.assertEqual(state["manual_study_status"], "error")
                self.assertIn("FRED no disponible", state["manual_study_error"])
            finally:
                await scheduler.stop()


if __name__ == "__main__":
    unittest.main()
