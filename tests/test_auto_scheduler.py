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
from app.main import AutomaticManager, DailyAutopilot, _health_assessment, app
from app.state_directory import read_state, state_directory, validate_state_directory
from app.state_directory import state_directory


ET = ZoneInfo("America/New_York")


def et(day, hour, minute, second=0):
    return datetime(2026, 12, day, hour, minute, second, tzinfo=ET)


class RadarIntervalTests(unittest.TestCase):
    def test_phase3_audit_preserves_unknowns_and_is_idempotent(self):
        with TemporaryDirectory() as directory, patch("app.main.STATE_ROOT", Path(directory)), \
             patch("app.main.AUTOMATIC") as automatic, patch("app.main.EXECUTION") as execution:
            autopilot = DailyAutopilot()
            automatic.state = {
                "health_evaluated_at": et(23, 9, 47).isoformat(),
                "health_evaluations": {
                    "LLY": {"eligible": None, "score_total": None, "veto": None,
                            "missing": ["bars_15m_valid", "price_above_vwap", "spread_ok", "veto"]},
                    "ABBV": {"eligible": False, "score_total": 0, "veto": True, "reason": "FDA"},
                },
            }
            execution.state = {}
            autopilot.write_phase3_audit(et(23, 16, 5))
            path = Path(directory) / "data" / "audit_log.json"
            original = path.read_bytes()
            records = json.loads(original)
            self.assertEqual(len(records), 5)
            self.assertEqual(records[0]["accion"], "NO_EVALUADO")
            self.assertIsNone(records[0]["score_total"])
            self.assertIsNone(records[0]["precio_entrada"])
            self.assertIsNone(records[0]["resultado_final"])
            self.assertEqual(records[0]["motivo_bloqueo"],
                             "Datos no verificables: bars_15m_valid, price_above_vwap, spread_ok, veto")
            self.assertEqual(records[1]["motivo_veto"], "FDA")
            autopilot.write_phase3_audit(et(23, 16, 6))
            self.assertEqual(path.read_bytes(), original)
            autopilot.write_phase3_audit(et(24, 16, 5))
            result = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(len(result), 10)
            self.assertIsNone(result[5]["veto"])
            self.assertEqual(result[5]["accion"], "NO_EVALUADO")
            self.assertEqual(result[5]["motivo_bloqueo"], "Sin evaluación verificable de la sesión.")

    def test_phase3_audit_records_evaluation_error_only_for_the_current_session(self):
        with TemporaryDirectory() as directory, patch("app.main.STATE_ROOT", Path(directory)), \
             patch("app.main.AUTOMATIC") as automatic, patch("app.main.EXECUTION") as execution:
            autopilot = DailyAutopilot()
            automatic.state = {
                "health_attempted_at": et(23, 9, 47).isoformat(),
                "health_priority": {"status": "blocked", "reason": "Caché de Salud corrupta"},
            }
            execution.state = {}
            autopilot.write_phase3_audit(et(23, 16, 5))
            autopilot.write_phase3_audit(et(24, 16, 5))
            path = Path(directory) / "data" / "audit_log.json"
            records = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(records[0]["motivo_bloqueo"], "Caché de Salud corrupta")
            self.assertEqual(records[5]["motivo_bloqueo"], "Sin evaluación verificable de la sesión.")

    def test_phase3_audit_reports_actual_missing_health_predicates(self):
        with TemporaryDirectory() as directory, patch("app.main.STATE_ROOT", Path(directory)), \
             patch("app.main.AUTOMATIC") as automatic, patch("app.main.EXECUTION") as execution:
            evaluations, selection = _health_assessment(et(23, 9, 47))
            self.assertEqual(selection["status"], "blocked")
            automatic.state = {"health_evaluated_at": et(23, 9, 47).isoformat(),
                               "health_evaluations": evaluations}
            execution.state = {}
            DailyAutopilot().write_phase3_audit(et(23, 16, 5))
            path = Path(directory) / "data" / "audit_log.json"
            records = json.loads(path.read_text(encoding="utf-8"))
            for record in records:
                self.assertEqual(record["accion"], "NO_EVALUADO")
                for field in ("bars_15m_valid", "price_above_vwap", "spread_ok", "rvol_at_least_one", "veto"):
                    self.assertIn(field, record["motivo_bloqueo"])
                self.assertEqual(record["missing_fields"], evaluations[record["ticker"]]["missing_fields"])
                self.assertIn("veto_sources.sec_8k", record["missing_fields"])

    def test_failed_automatic_assessment_is_recorded_in_audit(self):
        with TemporaryDirectory() as directory, patch("app.main.STATE_ROOT", Path(directory)), \
             patch.dict(os.environ, {"AUTO_TRADE_ENABLED": "false"}), \
             patch("app.main.EXECUTION") as execution, patch("app.main.MARKET") as market, \
             patch("app.main._health_assessment", side_effect=ValueError("caché inválida")):
            execution._now_et.return_value = et(23, 9, 47)
            execution.state = {}
            market.snapshot.side_effect = ValueError("mercado no disponible")
            automatic = AutomaticManager()
            automatic._tick()
            self.assertEqual(automatic.state["health_attempted_at"], et(23, 9, 47).isoformat())
            with patch("app.main.AUTOMATIC", automatic):
                DailyAutopilot().write_phase3_audit(et(23, 16, 5))
            path = Path(directory) / "data" / "audit_log.json"
            records = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(all(record["motivo_bloqueo"] == "caché inválida" for record in records))

    def test_phase3_audit_reports_persisted_execution_and_refuses_corrupt_log(self):
        with TemporaryDirectory() as directory, patch("app.main.STATE_ROOT", Path(directory)), \
             patch("app.main.AUTOMATIC") as automatic, patch("app.main.EXECUTION") as execution:
            autopilot = DailyAutopilot()
            automatic.state = {"health_evaluated_at": et(23, 9, 47).isoformat(), "health_evaluations": {
                "LLY": {"eligible": True, "score_total": 85, "fase1_score": 30, "fase2_score": 55, "veto": False}
            }}
            execution.state = {
                "mode": "paper", "session_date_et": "2026-12-23", "ticker": "LLY",
                "entry_fills": [{"qty": 0.1, "price": 100}], "average_entry_price": 100,
                "phase2": {"vwap": 99}, "stop_order": {"stop_price": 99.1},
                "take_profit_x2": 200, "result": {"result_usd": 3},
            }
            autopilot.write_phase3_audit(et(23, 16, 5))
            path = Path(directory) / "data" / "audit_log.json"
            first = json.loads(path.read_text(encoding="utf-8"))[0]
            self.assertEqual(first["accion"], "COMPRA_CONFIRMADA")
            self.assertEqual((first["precio_entrada"], first["vwap"], first["stop_loss"], first["take_profit_x2"]),
                             (100, 99, 99.1, 200))
            self.assertEqual(first["resultado_final"], {"result_usd": 3})
            path.write_text("{", encoding="utf-8")
            with self.assertRaises(ValueError):
                autopilot.write_phase3_audit(et(24, 16, 5))
            self.assertEqual(path.read_text(encoding="utf-8"), "{")

    def test_phase3_audit_updates_late_reconciled_result_without_duplicate(self):
        with TemporaryDirectory() as directory, patch("app.main.STATE_ROOT", Path(directory)), \
             patch("app.main.AUTOMATIC") as automatic, patch("app.main.EXECUTION") as execution:
            autopilot = DailyAutopilot()
            automatic.state = {"health_evaluated_at": et(23, 9, 47).isoformat(), "health_evaluations": {
                "LLY": {"eligible": True, "score_total": 85, "veto": False},
            }}
            execution.state = {
                "mode": "paper", "session_date_et": "2026-12-23", "ticker": "LLY",
                "entry_orders": [{"id": "entry"}], "entry_fills": [], "result": None,
            }
            autopilot.write_phase3_audit(et(23, 16, 5))
            self.assertFalse(autopilot.phase3_audit_needs_update(et(23, 16, 6)))
            execution.state.update({
                "result": {"result_usd": 3.0}, "entry_fills": [{"qty": 0.1, "price": 100}],
                "average_entry_price": 100, "phase2": {"vwap": 99},
                "stop_order": {"stop_price": 99.1}, "take_profit_x2": 200,
            })
            self.assertTrue(autopilot.phase3_audit_needs_update(et(23, 16, 6)))
            autopilot.write_phase3_audit(et(23, 16, 6))
            path = Path(directory) / "data" / "audit_log.json"
            original = path.read_bytes()
            records = json.loads(original)
            self.assertEqual(len(records), 5)
            self.assertEqual(records[0]["resultado_final"], {"result_usd": 3.0})
            self.assertEqual(records[0]["accion"], "COMPRA_CONFIRMADA")
            self.assertEqual((records[0]["precio_entrada"], records[0]["vwap"], records[0]["stop_loss"],
                              records[0]["take_profit_x2"]), (100, 99, 99.1, 200))
            self.assertFalse(autopilot.phase3_audit_needs_update(et(23, 16, 7)))
            autopilot.write_phase3_audit(et(23, 16, 7))
            self.assertEqual(path.read_bytes(), original)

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
            for name in ("macro_daily_report.py", "alpaca_client.py", "state_directory.py", "news_sentiment.py"):
                shutil.copy2(project / "app" / name, root / "app" / name)
            (root / "config_macro.json").write_text(json.dumps({
                "macro_sources": {"rss_urls": [], "alpaca_news": False}
            }), encoding="utf-8")
            code = f"import sys,runpy; sys.path[:0] = {[str(root)] + sys.path!r}; runpy.run_module('app.macro_daily_report', run_name='__main__')"
            env = {**os.environ, "FRED_API_KEY": "", "MACRO_API_KEY": "", "APP_STATE_DIR": ""}
            result = subprocess.run([sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            output = json.loads((root / "auto_indicators.json").read_text(encoding="utf-8"))
            self.assertIsNone(output["fred_series"]["FEDFUNDS"]["latest"])
            self.assertIsNone(output["consensus"])
            self.assertTrue(any("FRED_API_KEY" in error for error in output["sources_failed"]))
            self.assertIn("updated_at_et", output)

    def test_state_directory_must_exist_and_be_absolute(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.dict(os.environ, {"APP_STATE_DIR": "", "RAILWAY_VOLUME_MOUNT_PATH": ""}):
                self.assertEqual(state_directory(root), root)
            with patch.dict(os.environ, {"APP_STATE_DIR": str(root), "RAILWAY_VOLUME_MOUNT_PATH": ""}):
                self.assertEqual(state_directory(Path("unused")), root)
            with patch.dict(os.environ, {"APP_STATE_DIR": "", "RAILWAY_VOLUME_MOUNT_PATH": str(root)}):
                self.assertEqual(state_directory(Path("unused")), root)
            with patch.dict(os.environ, {
                "APP_STATE_DIR": "", "STATE_DIR": str(root), "RAILWAY_VOLUME_MOUNT_PATH": ""
            }):
                self.assertEqual(state_directory(Path("unused")), root)
            for value in ("relative", str(root / "missing")):
                with self.subTest(value=value), patch.dict(os.environ, {
                    "APP_STATE_DIR": value, "RAILWAY_VOLUME_MOUNT_PATH": ""
                }):
                    with self.assertRaisesRegex(RuntimeError, "ruta de estado"):
                        state_directory(root)

    def test_state_validation_does_not_modify_json_and_rejects_corruption(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            names = (
                "automatic_state.json", "daily_state.json", "auto_indicators.json",
                "breaking_news.json", "paper_execution.json", "simulation_account.json",
                ".finnhub_calendar_block.json",
            )
            for name in names:
                (root / name).write_text("{}", encoding="utf-8")
            (root / "trades_log.json").write_text("[]", encoding="utf-8")
            original = {name: (root / name).read_bytes() for name in (*names, "trades_log.json")}
            self.assertEqual(validate_state_directory(root), set())
            self.assertEqual({name: (root / name).read_bytes() for name in original}, original)
            (root / "daily_state.json").write_text("{", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "daily_state.json"):
                validate_state_directory(root)
            self.assertEqual((root / "daily_state.json").read_text(encoding="utf-8"), "{")
            with self.assertRaisesRegex(ValueError, "JSON inválido"):
                read_state(root / "daily_state.json", dict)

    def test_application_and_report_use_same_configured_state_directory(self):
        project = Path(__file__).resolve().parent.parent
        with TemporaryDirectory() as directory:
            root = Path(directory)
            code = (
                f"import sys; sys.path.insert(0, {str(project)!r}); "
                "import json, app.main as m; "
                "print(json.dumps([str(m.AUTOMATIC.indicators_path), "
                "str(m.COLLECTOR.report.output_path), str(m.AUTOPILOT.state_path), "
                "str(m.EXECUTION.state_path), str(m.EXECUTION.log_path), "
                "str(m.SCHEDULER.state_root)]))"
            )
            env = {**os.environ, "APP_STATE_DIR": str(root), "ALPACA_API_KEY": "", "ALPACA_SECRET_KEY": ""}
            result = subprocess.run([sys.executable, "-c", code], cwd=project, env=env,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), [
                str(root / "auto_indicators.json"), str(root / "auto_indicators.json"),
                str(root / "daily_state.json"), str(root / "paper_execution.json"),
                str(root / "trades_log.json"), str(root),
            ])

    def test_daily_report_subprocess_writes_to_configured_state_directory(self):
        project = Path(__file__).resolve().parent.parent
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "app").mkdir()
            state = root / "state"
            state.mkdir()
            for name in ("macro_daily_report.py", "alpaca_client.py", "state_directory.py", "news_sentiment.py"):
                shutil.copy2(project / "app" / name, root / "app" / name)
            (root / "config_macro.json").write_text(json.dumps({
                "macro_sources": {"rss_urls": [], "alpaca_news": False}
            }), encoding="utf-8")
            code = f"import sys,runpy; sys.path[:0] = {[str(root)] + sys.path!r}; runpy.run_module('app.macro_daily_report', run_name='__main__')"
            env = {**os.environ, "FRED_API_KEY": "", "MACRO_API_KEY": "", "APP_STATE_DIR": str(state)}
            result = subprocess.run([sys.executable, "-c", code], cwd=root, env=env,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("updated_at_et", json.loads((state / "auto_indicators.json").read_text(encoding="utf-8")))
            self.assertFalse((root / "auto_indicators.json").exists())


class DailySchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_phase3_api_requires_login_and_reports_corrupt_log(self):
        auth = {"WEB_AUTH_USERNAME": "test", "WEB_AUTH_PASSWORD": "test-password",
                "WEB_SESSION_SECRET": "a" * 32, "WEB_COOKIE_SECURE": "false"}
        with TemporaryDirectory() as directory, patch.dict(os.environ, auth), \
             patch("app.main.STATE_ROOT", Path(directory)), patch("app.main.SCHEDULER.phase3_error", None):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                self.assertEqual((await client.get("/api/health-audit")).status_code, 401)
                await client.post("/login", data={"username": "test", "password": "test-password"},
                                  headers={"Origin": "http://test"})
                response = await client.get("/api/health-audit")
                self.assertEqual(response.json(), {"records": [], "error": None})
                path = Path(directory) / "data" / "audit_log.json"
                path.parent.mkdir()
                path.write_text("{", encoding="utf-8")
                self.assertEqual((await client.get("/api/health-audit")).status_code, 503)

    async def test_phase3_runs_only_after_close_and_retries_failure(self):
        gateway, autopilot = MagicMock(), MagicMock()
        gateway.market_close_et.return_value = et(23, 16, 0)
        scheduler = AutoScheduler(Path("."), gateway, autopilot, SimpleNamespace(cycle_lock=asyncio.Lock()))
        with patch.object(scheduler, "_now_et", return_value=et(23, 16, 5)):
            await scheduler.schedule_phase3(et(23, 16, 4))
            await scheduler.schedule_phase3(et(26, 16, 5))
            autopilot.write_phase3_audit.assert_not_called()
            autopilot.write_phase3_audit.side_effect = [OSError("disco"), None]
            await scheduler.schedule_phase3(et(23, 16, 5))
            self.assertIn("disco", scheduler.phase3_error)
            await scheduler.schedule_phase3(et(23, 16, 6))
            await scheduler.schedule_phase3(et(23, 16, 7))
            self.assertIsNone(scheduler.phase3_error)
            self.assertEqual(autopilot.write_phase3_audit.call_count, 2)

    async def test_phase3_scheduler_revisits_late_final_result(self):
        gateway, autopilot = MagicMock(), MagicMock()
        gateway.market_close_et.return_value = et(23, 16, 0)
        scheduler = AutoScheduler(Path("."), gateway, autopilot, SimpleNamespace(cycle_lock=asyncio.Lock()))
        autopilot.phase3_audit_needs_update.side_effect = [False, True, False]
        with patch.object(scheduler, "_now_et", return_value=et(23, 16, 8)):
            for minute in (5, 6, 7, 8):
                await scheduler.schedule_phase3(et(23, 16, minute))
        self.assertEqual(autopilot.write_phase3_audit.call_count, 2)
        self.assertEqual(autopilot.phase3_audit_needs_update.call_count, 3)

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

    async def test_schedulers_share_lock_through_state_directory(self):
        with TemporaryDirectory() as directory:
            state = Path(directory)
            collector = SimpleNamespace(cycle_lock=asyncio.Lock())
            first = AutoScheduler(state / "first", MagicMock(), MagicMock(), collector, state_root=state)
            second = AutoScheduler(state / "second", MagicMock(), MagicMock(), collector, state_root=state)
            with patch.object(first, "run", new_callable=AsyncMock), patch.object(second, "run", new_callable=AsyncMock):
                first.start()
                try:
                    with self.assertRaisesRegex(RuntimeError, "planificador activo"):
                        second.start()
                finally:
                    await first.stop()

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
