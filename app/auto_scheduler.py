from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, BinaryIO
from zoneinfo import ZoneInfo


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
    def __init__(self, root: Path, gateway: Any, autopilot: Any, collector: Any, state_root: Path | None = None) -> None:
        self.root = root
        self.state_root = state_root if state_root is not None else root
        self.gateway = gateway
        self.autopilot = autopilot
        self.collector = collector
        self.task: asyncio.Task[None] | None = None
        self.manual_task: asyncio.Task[None] | None = None
        self.manual_start_lock = asyncio.Lock()
        self.lock_file: BinaryIO | None = None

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

    async def run(self) -> None:
        try:
            await asyncio.to_thread(self.autopilot.recover_interrupted_daily_study)
        except (OSError, ValueError) as error:
            logging.getLogger(__name__).exception("No se pudo recuperar el estudio diario: %s", error)
        while True:
            try:
                await self.run_daily(self._now_et())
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
            except RuntimeError:
                self.lock_file.close()
                self.lock_file = None
                raise

    async def stop(self) -> None:
        try:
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
        finally:
            if self.lock_file:
                self.lock_file.close()
                self.lock_file = None
