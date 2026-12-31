import asyncio
import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import httpx
from httpx import ASGITransport, AsyncClient

from app.auto_scheduler import AutoScheduler
from app.health_cache import COMPANIES, financial_evidence, refresh_valuation_cache
from app.main import app


ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 23, 8, 0, tzinfo=ET)
VALUATION = {"current": 12, "historical_mean": 20, "current_price_at": "2026-12-22T21:00:00+00:00"}


class HealthCacheTests(unittest.TestCase):
    def setUp(self):
        sec = patch("app.health_cache.fetch_sec_financials", return_value={"missing": ["Deuda neta/EBITDA"]})
        sec.start()
        self.addCleanup(sec.stop)

    def test_refresh_monthly_and_forced(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "data" / "fase1_cache.json"
            with patch("app.health_cache.fetch_historical_pe", return_value=VALUATION) as fetch:
                result = refresh_valuation_cache(path, NOW, "App contact@example.com")
                self.assertEqual(fetch.call_count, 5)
                self.assertFalse(result["complete"])
                self.assertEqual(set(result["companies"]), set(COMPANIES))
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), result)
                refresh_valuation_cache(path, NOW + timedelta(days=1), "App contact@example.com")
                self.assertEqual(fetch.call_count, 5)
                refresh_valuation_cache(path, NOW + timedelta(days=1), "App contact@example.com", force=True)
                self.assertEqual(fetch.call_count, 10)
                refresh_valuation_cache(path, datetime(2027, 1, 4, 8, tzinfo=ET), "App contact@example.com")
                self.assertEqual(fetch.call_count, 15)

    def test_sec_annual_financial_evidence_and_unavailable_leverage(self):
        def concept(unit, values):
            return {"units": {unit: [
                {"form": "10-K", "fp": "FY", "start": f"{year}-01-01", "end": f"{year}-12-31",
                 "filed": f"{year + 1}-02-15", "val": value}
                for year, value in zip((2024, 2025), values)
            ]}}
        facts = {"facts": {"us-gaap": {
            "EarningsPerShareDiluted": concept("USD/shares", [2, 3]),
            "Revenues": concept("USD", [100, 120]),
            "NetCashProvidedByUsedInOperatingActivities": concept("USD", [30, 40]),
            "PaymentsToAcquirePropertyPlantAndEquipment": concept("USD", [10, 15]),
        }}}
        result = financial_evidence(facts, NOW.date())
        self.assertTrue(result["revenue_and_eps_growth"])
        self.assertTrue(result["fcf_positive_and_growing"])
        self.assertEqual(result["fcf"]["2025-12-31"], 25)
        self.assertIsNone(result["leverage_below_2_5"])
        del facts["facts"]["us-gaap"]["PaymentsToAcquirePropertyPlantAndEquipment"]
        result = financial_evidence(facts, NOW.date())
        self.assertIsNone(result["fcf_positive_and_growing"])
        self.assertIn("Flujo de caja libre anual comparable", result["missing"])

    def test_sec_rejects_stale_or_contradictory_facts(self):
        entries = [
            {"form": "10-K", "fp": "FY", "start": f"{year}-01-01", "end": f"{year}-12-31",
             "filed": f"{year + 1}-02-15", "val": value}
            for year, value in ((2023, 1), (2024, 2))
        ]
        facts = {"facts": {"us-gaap": {"EarningsPerShareDiluted": {"units": {"USD/shares": entries}}}}}
        self.assertIsNone(financial_evidence(facts, NOW.date())["revenue_and_eps_growth"])
        entries.append({**entries[-1], "val": 4})
        with self.assertRaisesRegex(ValueError, "contradictorios"):
            financial_evidence(facts, NOW.date())

    def test_failed_fetch_does_not_invent_data_or_retry_same_day(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fase1_cache.json"
            with patch("app.health_cache.fetch_historical_pe", side_effect=httpx.ConnectError("unavailable")) as fetch:
                result = refresh_valuation_cache(path, NOW, "contact")
                self.assertTrue(all(entry["status"] == "error" and entry["valuation"] is None
                                    for entry in result["companies"].values()))
                self.assertEqual(fetch.call_count, 5)
                refresh_valuation_cache(path, NOW + timedelta(minutes=5), "contact")
                self.assertEqual(fetch.call_count, 5)
                refresh_valuation_cache(path, NOW + timedelta(days=1), "contact")
                self.assertEqual(fetch.call_count, 10)

    def test_failure_retains_old_data_as_error_not_valid(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fase1_cache.json"
            with patch("app.health_cache.fetch_historical_pe", return_value=VALUATION):
                refresh_valuation_cache(path, NOW, "contact")
            with patch("app.health_cache.fetch_historical_pe", side_effect=ValueError("SEC inválida")):
                result = refresh_valuation_cache(path, NOW + timedelta(days=1), "contact", force=True)
            for entry in result["companies"].values():
                self.assertEqual(entry["status"], "error")
                self.assertEqual(entry["error"], "SEC inválida")
                self.assertEqual(entry["valuation"], VALUATION)

    def test_sec_failure_retains_previous_evidence_but_marks_it_unavailable(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fase1_cache.json"
            with patch("app.health_cache.fetch_historical_pe", return_value=VALUATION), \
                 patch("app.health_cache.fetch_sec_financials", return_value={"revenue_and_eps_growth": True}):
                refresh_valuation_cache(path, NOW, "contact")
            with patch("app.health_cache.fetch_historical_pe", return_value=VALUATION), \
                 patch("app.health_cache.fetch_sec_financials", side_effect=httpx.ConnectError("SEC no disponible")):
                result = refresh_valuation_cache(path, NOW + timedelta(days=1), "contact", force=True)
            for entry in result["companies"].values():
                self.assertEqual(entry["financial_status"], "error")
                self.assertEqual(entry["financial_error"], "SEC no disponible")
                self.assertTrue(entry["financial"]["revenue_and_eps_growth"])
                self.assertEqual(entry["valuation"], VALUATION)

    def test_corrupt_or_future_cache_is_not_overwritten(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fase1_cache.json"
            path.write_text("{", encoding="utf-8")
            with self.assertRaises(ValueError):
                refresh_valuation_cache(path, NOW, "contact")
            self.assertEqual(path.read_text(encoding="utf-8"), "{")
            path.write_text(json.dumps({"version": 1, "complete": False, "companies": {
                "UNH": {"last_attempt_at_et": (NOW + timedelta(days=1)).isoformat()}}}), encoding="utf-8")
            original = path.read_bytes()
            with patch("app.health_cache.fetch_historical_pe") as fetch, self.assertRaisesRegex(ValueError, "futuro"):
                refresh_valuation_cache(path, NOW, "contact")
            fetch.assert_not_called()
            self.assertEqual(path.read_bytes(), original)

    def test_subprocess_uses_state_directory_and_reports_missing_sec_agent(self):
        project = Path(__file__).resolve().parent.parent
        with TemporaryDirectory() as directory:
            env = {**os.environ, "APP_STATE_DIR": directory, "SEC_USER_AGENT": ""}
            result = subprocess.run([sys.executable, "-m", "app.health_cache"], cwd=project, env=env,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            cache = json.loads((Path(directory) / "data" / "fase1_cache.json").read_text(encoding="utf-8"))
            self.assertFalse(cache["complete"])
            self.assertTrue(all(entry["status"] == "error" and "SEC_USER_AGENT" in entry["error"]
                                for entry in cache["companies"].values()))


class HealthCacheSchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_cache_worker_persists_failures_without_blocking_scheduler(self):
        project = Path(__file__).resolve().parent.parent
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"SEC_USER_AGENT": ""}):
            root = Path(directory)
            scheduler = AutoScheduler(project, MagicMock(), MagicMock(), SimpleNamespace(cycle_lock=asyncio.Lock()),
                                      state_root=root)
            await scheduler._run_health_cache(force=False)
            self.assertIn("LLY", scheduler.health_error)
            cache = json.loads((root / "data" / "fase1_cache.json").read_text(encoding="utf-8"))
            self.assertEqual(len(cache["companies"]), 5)

    async def test_authenticated_refresh_endpoint_and_status(self):
        auth = {"WEB_AUTH_USERNAME": "test", "WEB_AUTH_PASSWORD": "test-password",
                "WEB_SESSION_SECRET": "a" * 32, "WEB_COOKIE_SECURE": "false"}
        with TemporaryDirectory() as directory, patch.dict(os.environ, auth), \
             patch("app.main.STATE_ROOT", Path(directory)), \
             patch("app.main.SCHEDULER.start_manual_health_cache", new_callable=AsyncMock) as start:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                self.assertEqual((await client.get("/api/health-cache")).status_code, 401)
                login = await client.post("/login", data={"username": "test", "password": "test-password"},
                                          headers={"Origin": "http://test"})
                self.assertEqual(login.status_code, 303)
                status = await client.get("/api/health-cache")
                self.assertIsNone(status.json()["cache"])
                response = await client.post("/api/health-cache/refresh", headers={"Origin": "http://test"})
                self.assertEqual(response.status_code, 202)
                start.assert_awaited_once()
                start.side_effect = RuntimeError("Ya hay una actualización de PER en curso.")
                response = await client.post("/api/health-cache/refresh", headers={"Origin": "http://test"})
                self.assertEqual(response.status_code, 409)

    async def test_schedules_once_on_market_day_and_does_not_overlap_manual_refresh(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            gateway = MagicMock()
            gateway.market_close_et.return_value = NOW.replace(hour=16)
            scheduler = AutoScheduler(root, gateway, MagicMock(), SimpleNamespace(cycle_lock=asyncio.Lock()))
            scheduler.task = asyncio.create_task(asyncio.sleep(60))
            release = asyncio.Event()

            async def waiting_refresh(force):
                await release.wait()

            try:
                with patch.object(scheduler, "_now_et", return_value=NOW), \
                     patch.object(scheduler, "_run_health_cache", side_effect=waiting_refresh) as refresh:
                    await scheduler.schedule_health_cache(NOW.replace(hour=7, minute=44))
                    self.assertIsNone(scheduler.health_task)
                    await scheduler.schedule_health_cache(NOW)
                    await asyncio.sleep(0)
                    refresh.assert_called_once_with(force=False)
                    with self.assertRaisesRegex(RuntimeError, "en curso"):
                        await scheduler.start_manual_health_cache()
                    release.set()
                    await scheduler.health_task
                    await scheduler.schedule_health_cache(NOW + timedelta(minutes=1))
                    self.assertEqual(refresh.call_count, 1)
                    await scheduler.start_manual_health_cache()
                    await scheduler.health_task
                    refresh.assert_called_with(force=True)
            finally:
                await scheduler.stop()

    async def test_cache_worker_surfaces_failure_and_uses_configured_state_directory(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            scheduler = AutoScheduler(root, MagicMock(), MagicMock(), SimpleNamespace(cycle_lock=asyncio.Lock()))
            process = MagicMock(returncode=0)
            companies = {ticker: {"status": "ok"} for ticker in COMPANIES}
            companies["LLY"] = {"status": "error"}
            process.communicate = AsyncMock(return_value=(json.dumps({"companies": companies}).encode(), b""))
            with patch("app.auto_scheduler.asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=process) as launch:
                await scheduler._run_health_cache(force=True)
            self.assertIn("LLY", scheduler.health_error)
            self.assertEqual(launch.await_args.kwargs["env"]["APP_STATE_DIR"], str(root))
            self.assertIn("--force", launch.await_args.args)


if __name__ == "__main__":
    unittest.main()
