from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
LOOKBACK_DAYS = 14
LIVE_CACHE_SECONDS = 10
IDLE_CACHE_SECONDS = 300


def chart_range(now: datetime, sessions: list[tuple[date, datetime]]) -> tuple[str, datetime, datetime]:
    """Elige la sesión y el tramo a dibujar: (modo, inicio, fin)."""
    now = now.astimezone(ET)
    for day, close in sorted(sessions, reverse=True):
        start = datetime.combine(day, datetime.min.time(), ET).replace(hour=9, minute=30)
        if now < start:
            continue
        window_end = start + timedelta(minutes=20)
        if now < window_end:
            return "live", start, window_end
        if now < close:
            return "window", start, window_end
        return "session", start, close
    raise ValueError("No hay ninguna sesión bursátil reciente.")


def build_series(bars: list[Any], start: datetime, end: datetime) -> list[dict[str, Any]]:
    points: list[dict[str, Any]] = []
    total_volume = total_value = 0.0
    for bar in sorted(bars, key=lambda item: item.timestamp):
        stamp = bar.timestamp.astimezone(ET)
        if not start <= stamp < end:
            continue
        volume = float(bar.volume or 0)
        if volume > 0 and bar.vwap:
            total_volume += volume
            total_value += volume * float(bar.vwap)
        points.append({
            "t": stamp.isoformat(),
            "open": float(bar.open),
            "close": float(bar.close),
            "vwap": total_value / total_volume if total_volume else None,
        })
    return points


class ChartData:
    def __init__(self, gateway: Any, symbols: list[str]) -> None:
        self.gateway = gateway
        self.symbols = symbols
        self.lock = threading.Lock()
        self.cached: dict[str, Any] | None = None
        self.expires = 0.0

    def snapshot(self, now: datetime) -> dict[str, Any]:
        now = now.astimezone(ET)
        with self.lock:
            if self.cached and time.monotonic() < self.expires and self._same_range(now):
                return self.cached
            sessions = self.gateway.market_sessions(now.date() - timedelta(days=LOOKBACK_DAYS), now.date())
            mode, start, end = chart_range(now, sessions)
            # Solo barras de minutos ya terminados.
            until = min(end, now.replace(second=0, microsecond=0))
            bars = self.gateway.bars_between(self.symbols, start, until) if until > start else {}
            self.cached = {
                "ok": True, "mode": mode, "start_et": start.isoformat(), "end_et": end.isoformat(),
                "symbols": {symbol: build_series(bars.get(symbol, []), start, until) for symbol in self.symbols},
            }
            self.sessions = sessions
            self.expires = time.monotonic() + (LIVE_CACHE_SECONDS if mode == "live" else IDLE_CACHE_SECONDS)
            return self.cached

    def _same_range(self, now: datetime) -> bool:
        mode, start, _ = chart_range(now, self.sessions)
        return mode == self.cached["mode"] and start.isoformat() == self.cached["start_et"]
