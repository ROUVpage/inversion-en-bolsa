from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, BinaryIO
from zoneinfo import ZoneInfo

from alpaca.common.exceptions import APIError
from requests.exceptions import RequestException

from app.health_scoring import HEALTH_PRIORITY
from app.health_position_monitor import plan_health_position, read_monitor_session, serialize_health_result
from app.state_directory import read_state


ET = ZoneInfo("America/New_York")


def radar_delay(now: datetime, last_attempt: datetime | None) -> float:
    now = now.astimezone(ET)
    start = now.replace(hour=8, minute=28, second=0, microsecond=0)
    end = now.replace(hour=8, minute=35, second=0, microsecond=0)
    in_window = start <= now < end
    if last_attempt is None or (in_window and last_attempt < start):
        return 0
    interval = 30 if in_window else 60
    delay = max(0.0, interval - (now.timestamp() - last_attempt.timestamp()))
    boundary = start if now < start else end if in_window else start + timedelta(days=1)
    return min(delay, max(0.0, boundary.timestamp() - now.timestamp()))


class AutoScheduler:
    def __init__(self, root: Path, gateway: Any, autopilot: Any, collector: Any, state_root: Path | None = None,
                 health_position_provider: Callable[[datetime], Mapping[str, Any]] | None = None,
                 health_exit_executor: Callable[[datetime, dict[str, Any]], Any] | None = None) -> None:
        self.root = root
        self.state_root = state_root if state_root is not None else root
        self.gateway = gateway
        self.autopilot = autopilot
        self.collector = collector
        self.task: asyncio.Task[None] | None = None
        self.manual_task: asyncio.Task[None] | None = None
        self.health_task: asyncio.Task[None] | None = None
        self.health_position_task: asyncio.Task[None] | None = None
        self.health_position_provider = health_position_provider
        self.health_exit_executor = health_exit_executor
        self.health_position_error: str | None = (
            None if health_position_provider is not None else "Proveedor de posiciones de Salud no configurado."
        )
        self.health_position_lock = threading.Lock()
        self.health_error: str | None = None
        self.health_auto_day = None
        self.phase3_error: str | None = None
        self.phase3_auto_day = None
        self.manual_start_lock = asyncio.Lock()
        self.lock_file: BinaryIO | None = None

    def monitor_health_positions(self, now: datetime, *, closed_only: bool = False) -> dict[str, Any]:
        """Record suggestions, never orders, from a trusted read-only Paper provider.

        The provider returns account_mode, positions and closed_positions. Each open
        position supplies its identity, entry/current prices, timestamp, entry ORB and
        VWAP, verified high-water price and protection status. Closed positions supply
        confirmed complete fills and their timestamps. Entry levels remain fixed.
        """
        if now.utcoffset() is None:
            raise ValueError("La fecha del monitor debe incluir zona horaria.")
        if self.health_position_provider is None:
            raise RuntimeError("Proveedor de posiciones de Salud no configurado.")
        now = now.astimezone(ET)
        with self.health_position_lock:
            snapshot = self.health_position_provider(now)
            if not isinstance(snapshot, Mapping) or snapshot.get("account_mode") != "paper":
                raise ValueError("El proveedor debe verificar que la cuenta es Paper.")
            positions, closed = snapshot.get("positions"), snapshot.get("closed_positions")
            if not isinstance(positions, list) or not isinstance(closed, list):
                raise ValueError("El proveedor debe devolver posiciones y cierres explícitos.")
            path = self.state_root / "data" / "health_position_monitor.json"
            state = read_state(path, dict)
            if state is None:
                state = {"sessions": {}}
            sessions = state.get("sessions")
            if not isinstance(sessions, dict):
                raise ValueError("Estado del monitor de Salud inválido.")
            session = now.date().isoformat()
            data = read_monitor_session(self.state_root, session)
            seen = set()
            for position in ([] if closed_only else positions):
                if not isinstance(position, dict):
                    raise ValueError("Posición de Salud inválida.")
                ticker, position_id = position.get("ticker"), position.get("position_id")
                if ticker not in HEALTH_PRIORITY or not isinstance(position_id, str) or not position_id.strip():
                    raise ValueError("Identidad de posición de Salud inválida.")
                if ticker in seen:
                    raise ValueError("Hay posiciones duplicadas para el mismo ticker.")
                seen.add(ticker)
                previous = data.get(ticker, {})
                if previous and previous.get("position_id") != position_id:
                    raise ValueError("La posición de Salud no coincide con la sesión registrada.")
                if previous.get("result") is not None:
                    raise ValueError("El proveedor presenta como abierta una posición ya cerrada.")
                if position.get("orb_low") is None or position.get("vwap") is None:
                    raise ValueError(f"{ticker}: faltan ORB o VWAP verificables.")
                if position.get("high_water_price") is None:
                    raise ValueError(f"{ticker}: falta el máximo verificable desde la entrada.")
                if previous.get("plan") and (previous.get("orb_low") != position["orb_low"]
                                             or previous.get("entry_vwap") != position["vwap"]):
                    raise ValueError(f"{ticker}: los niveles de entrada no coinciden con el estado persistido.")
                observed_at = datetime.fromisoformat(position.get("observed_at", ""))
                if observed_at.utcoffset() is None or not 0 <= (now - observed_at.astimezone(ET)).total_seconds() <= 90:
                    raise ValueError(f"{ticker}: el precio no es reciente o no tiene zona horaria.")
                kwargs = {
                    "orb_low": position["orb_low"], "vwap": position["vwap"],
                    "protection": position.get("protection"),
                    "high_water_price": position.get("high_water_price"),
                    "prior_stop": position.get("prior_stop"),
                }
                plan = plan_health_position(ticker, position.get("entry_price"), position.get("current_price"), **kwargs)
                prior_plan = previous.get("plan")
                if prior_plan is not None:
                    if not isinstance(prior_plan, dict) or prior_plan.get("entry_price") != plan["entry_price"]:
                        raise ValueError(f"{ticker}: la entrada no coincide con el estado persistido.")
                    kwargs["high_water_price"] = max(prior_plan["high_water_price"], plan["high_water_price"])
                    kwargs["prior_stop"] = max(prior_plan["stop_loss"], plan["stop_loss"])
                    plan = plan_health_position(ticker, position.get("entry_price"), position.get("current_price"), **kwargs)
                data[ticker] = {**previous, "position_id": position_id, "plan": plan,
                                "orb_low": position["orb_low"], "entry_vwap": position["vwap"],
                                "execution_source": position.get("execution_source"),
                                "observed_at_et": observed_at.astimezone(ET).isoformat()}
            for item in closed:
                if not isinstance(item, dict) or item.get("confirmed") is not True:
                    raise ValueError("El cierre de Salud no está confirmado por el proveedor.")
                ticker, position_id = item.get("ticker"), item.get("position_id")
                if ticker not in HEALTH_PRIORITY or not isinstance(position_id, str) or not position_id.strip():
                    raise ValueError("Identidad del cierre de Salud inválida.")
                opened_at = datetime.fromisoformat(item.get("opened_at", ""))
                closed_at = datetime.fromisoformat(item.get("closed_at", ""))
                if opened_at.utcoffset() is None or closed_at.utcoffset() is None or closed_at > now:
                    raise ValueError("Las fechas del cierre de Salud no son verificables.")
                if closed_at.astimezone(ET).date() != now.date():
                    continue
                previous = data.get(ticker, {})
                if previous and previous.get("position_id") != position_id:
                    raise ValueError("El cierre no coincide con la posición de Salud registrada.")
                result = serialize_health_result(
                    ticker, item.get("entry_fills"), item.get("exit_fills"),
                    opened_at=opened_at, closed_at=closed_at, exit_reason=item.get("exit_reason"),
                    score_total=item.get("score_total"), eur_per_usd=item.get("eur_per_usd"),
                )
                if previous.get("result") is not None and previous["result"] != result:
                    raise ValueError(f"{ticker}: los fills confirmados contradicen el cierre registrado.")
                data[ticker] = {**previous, "position_id": position_id, "result": result}
            if not data and session not in sessions:
                return {}
            if sessions.get(session) == data:
                return {ticker: data[ticker] for ticker in seen}
            sessions[session] = data
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
                    temporary = Path(handle.name)
                    json.dump(state, handle, ensure_ascii=False, indent=2, allow_nan=False)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            return {ticker: data[ticker] for ticker in seen}

    async def schedule_health_positions(self, now: datetime, *, closed_only: bool = False) -> None:
        if self.health_position_provider is None:
            return
        try:
            def cycle() -> None:
                suggestions = self.monitor_health_positions(now, closed_only=closed_only)
                if self.health_exit_executor is not None:
                    self.health_exit_executor(self._now_et(), suggestions)

            operation = asyncio.create_task(asyncio.to_thread(cycle))
            try:
                await asyncio.shield(operation)
            except asyncio.CancelledError:
                try:
                    await operation
                except (OSError, ValueError, TypeError, KeyError, RuntimeError, APIError, RequestException) as error:
                    self.health_position_error = str(error)
                    logging.getLogger(__name__).error("Falló la supervisión al detenerse: %s", error)
                raise
            self.health_position_error = None
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, APIError, RequestException) as error:
            self.health_position_error = str(error)
            logging.getLogger(__name__).error("No se pudieron supervisar posiciones de Salud: %s", error)

    async def run_health_positions(self) -> None:
        calendar_day = None
        close = None
        while True:
            now = self._now_et()
            if now.weekday() < 5 and now.time() >= time(9, 30) and now.time() < time(16):
                if calendar_day != now.date():
                    try:
                        close = await asyncio.to_thread(self.gateway.market_close_et, now.date())
                        calendar_day = now.date()
                    except (OSError, ValueError, RuntimeError, APIError, RequestException) as error:
                        self.health_position_error = str(error)
                        logging.getLogger(__name__).error("No se pudo verificar el calendario de Salud: %s", error)
                if calendar_day == now.date() and close is not None and now < close:
                    await self.schedule_health_positions(now)
            await asyncio.sleep(4)

    @staticmethod
    def _now_et() -> datetime:
        return datetime.now(ET)

    async def run_daily(self, now: datetime) -> None:
        now = now.astimezone(ET)
        if now.weekday() >= 5 or now.time() < time(7, 45):
            return
        if await asyncio.to_thread(self.autopilot.daily_study_reserved, now):
            return
        try:
            close = await asyncio.to_thread(self.gateway.market_close_et, now.date())
        except Exception as error:
            logging.getLogger(__name__).error("No se pudo verificar el calendario de mercado: %s", error)
            return
        if close is None:
            return
        async with self.collector.cycle_lock:
            launch_at = self._now_et()
            if launch_at.date() != now.date():
                return
            if not await asyncio.to_thread(self.autopilot.reserve_daily_study, launch_at):
                return
            await self._execute_study(launch_at, self.autopilot.finish_daily_study)

    async def start_manual(self) -> None:
        async with self.manual_start_lock:
            if self.task is None or self.task.done():
                raise RuntimeError("El planificador no está activo.")
            if self.manual_task is not None and not self.manual_task.done():
                raise RuntimeError("Ya hay un estudio manual en curso.")
            now = self._now_et()
            await asyncio.to_thread(self.autopilot.start_manual_study, now)
            self.manual_task = asyncio.create_task(self._run_manual(now))

    async def _run_manual(self, now: datetime) -> None:
        started = False
        try:
            async with self.collector.cycle_lock:
                started = True
                await self._execute_study(now, self.autopilot.finish_manual_study)
        except asyncio.CancelledError:
            if not started:
                await asyncio.to_thread(self.autopilot.finish_manual_study, now, "error", "Estudio interrumpido.")
            raise
        except Exception as error:
            logging.getLogger(__name__).exception("Falló el estudio manual")
            await asyncio.to_thread(self.autopilot.finish_manual_study, now, "error", str(error))

    async def _execute_study(self, launch_at: datetime, finish: Any) -> None:
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "app.macro_daily_report",
                cwd=str(self.root), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=120)
            if process.returncode:
                detail = stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(detail or f"El subproceso terminó con código {process.returncode}.")
            try:
                report = json.loads(stdout.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise RuntimeError("El estudio devolvió una respuesta JSON inválida.") from error
            if isinstance(report, dict) and report.get("macro_complete") is False:
                details = report.get("sources_failed", [])
                message = "; ".join(str(item) for item in details if isinstance(item, str))
                await asyncio.to_thread(finish, launch_at, "error", message or "Estudio macro incompleto; se mantiene LIQUIDEZ.")
            else:
                await asyncio.to_thread(finish, launch_at, "ok", None)
        except asyncio.CancelledError:
            if process is not None and process.returncode is None:
                process.kill()
                await process.communicate()
            await asyncio.to_thread(finish, launch_at, "error", "Estudio interrumpido.")
            raise
        except (OSError, RuntimeError, asyncio.TimeoutError) as error:
            if process is not None and process.returncode is None:
                process.kill()
                await process.communicate()
            logging.getLogger(__name__).error("Falló el estudio macroeconómico: %s", error)
            await asyncio.to_thread(finish, launch_at, "error", str(error))

    async def _run_health_cache(self, force: bool) -> None:
        process = None
        self.health_error = None
        try:
            args = [sys.executable, "-m", "app.health_cache"]
            if force:
                args.append("--force")
            process = await asyncio.create_subprocess_exec(
                *args, cwd=str(self.root), env={**os.environ, "APP_STATE_DIR": str(self.state_root)},
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=180)
            if process.returncode:
                raise RuntimeError(stderr.decode("utf-8", errors="replace").strip()
                                   or f"El subproceso terminó con código {process.returncode}.")
            try:
                report = json.loads(stdout.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise RuntimeError("La caché de Salud devolvió JSON inválido.") from error
            companies = report.get("companies") if isinstance(report, dict) else None
            if not isinstance(companies, dict) or set(companies) != set(HEALTH_PRIORITY):
                raise RuntimeError("La caché de Salud devolvió un resultado inválido.")
            failed = [ticker for ticker, item in companies.items()
                      if not isinstance(item, dict) or item.get("status") != "ok"]
            if failed:
                self.health_error = "PER no disponible: " + ", ".join(failed)
                logging.getLogger(__name__).warning("%s", self.health_error)
        except asyncio.CancelledError:
            if process is not None and process.returncode is None:
                process.kill()
                await process.communicate()
            self.health_error = "Actualización de PER interrumpida."
            raise
        except (OSError, RuntimeError, asyncio.TimeoutError) as error:
            if process is not None and process.returncode is None:
                process.kill()
                await process.communicate()
            self.health_error = str(error)
            logging.getLogger(__name__).error("Falló la caché de PER: %s", error)

    async def start_manual_health_cache(self) -> None:
        if self.task is None or self.task.done():
            raise RuntimeError("El planificador no está activo.")
        if self.health_task is not None and not self.health_task.done():
            raise RuntimeError("Ya hay una actualización de PER en curso.")
        self.health_task = asyncio.create_task(self._run_health_cache(force=True))

    async def schedule_health_cache(self, now: datetime) -> None:
        now = now.astimezone(ET)
        if now.weekday() >= 5 or now.time() < time(7, 45) or self.health_auto_day == now.date():
            return
        if self.health_task is not None and not self.health_task.done():
            return
        try:
            close = await asyncio.to_thread(self.gateway.market_close_et, now.date())
        except Exception as error:
            logging.getLogger(__name__).error("No se pudo verificar el calendario de Salud: %s", error)
            return
        if self._now_et().date() != now.date():
            return
        if self.health_task is not None and not self.health_task.done():
            return
        self.health_auto_day = now.date()
        if close is not None:
            self.health_task = asyncio.create_task(self._run_health_cache(force=False))

    async def schedule_phase3(self, now: datetime) -> None:
        now = now.astimezone(ET)
        if now.weekday() >= 5 or now.time() < time(16, 5):
            return
        try:
            close = await asyncio.to_thread(self.gateway.market_close_et, now.date())
            if self._now_et().date() != now.date():
                return
            if close is not None and now < close:
                return
            if close is not None:
                await self.schedule_health_positions(now, closed_only=True)
                if self.phase3_auto_day == now.date():
                    needs_update = await asyncio.to_thread(self.autopilot.phase3_audit_needs_update, now)
                    if needs_update is not True:
                        return
                await asyncio.to_thread(self.autopilot.write_phase3_audit, now)
            self.phase3_auto_day = now.date()
            self.phase3_error = None
        except (OSError, ValueError, RuntimeError, APIError, RequestException) as error:
            self.phase3_error = str(error)
            logging.getLogger(__name__).error("No se pudo registrar la auditoría Fase 3: %s", error)

    async def run(self) -> None:
        try:
            await asyncio.to_thread(self.autopilot.recover_interrupted_daily_study)
        except (OSError, ValueError) as error:
            logging.getLogger(__name__).exception("No se pudo recuperar el estudio diario: %s", error)
        while True:
            try:
                await self.run_daily(self._now_et())
                await self.schedule_health_cache(self._now_et())
                await self.schedule_phase3(self._now_et())
            except (OSError, ValueError) as error:
                logging.getLogger(__name__).exception("Error del planificador diario: %s", error)
            now = self._now_et()
            today_start = now.replace(hour=7, minute=45, second=0, microsecond=0)
            delay = min(30.0, (today_start - now).total_seconds()) if now < today_start else 30.0
            await asyncio.sleep(max(0.1, delay))

    def start(self) -> None:
        if self.task is None or self.task.done():
            if self.lock_file:
                self.lock_file.close()
                self.lock_file = None
            lock_file = (self.state_root / ".auto_scheduler.lock").open("a+b")
            try:
                lock_file.seek(0, os.SEEK_END)
                if lock_file.tell() == 0:
                    lock_file.write(b"\0")
                    lock_file.flush()
                lock_file.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                lock_file.close()
                raise RuntimeError("Ya hay un planificador activo en este directorio.") from error
            self.lock_file = lock_file
            try:
                self.task = asyncio.create_task(self.run())
                if self.health_position_provider is not None:
                    self.health_position_task = asyncio.create_task(self.run_health_positions())
                else:
                    logging.getLogger(__name__).warning("%s No se supervisan posiciones de Salud.",
                                                        self.health_position_error)
            except RuntimeError:
                self.lock_file.close()
                self.lock_file = None
                raise

    async def stop(self) -> None:
        try:
            if self.health_position_task:
                self.health_position_task.cancel()
                try:
                    await self.health_position_task
                except asyncio.CancelledError:
                    pass
            if self.manual_task and not self.manual_task.done():
                self.manual_task.cancel()
                try:
                    await self.manual_task
                except asyncio.CancelledError:
                    pass
            if self.task:
                self.task.cancel()
                try:
                    await self.task
                except asyncio.CancelledError:
                    pass
            if self.health_task and not self.health_task.done():
                self.health_task.cancel()
                try:
                    await self.health_task
                except asyncio.CancelledError:
                    pass
        finally:
            if self.lock_file:
                self.lock_file.close()
                self.lock_file = None
