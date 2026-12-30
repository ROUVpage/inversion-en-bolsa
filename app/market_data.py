from __future__ import annotations

import asyncio
import copy
import logging
import math
import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
MAX_DATA_AGE_SECONDS = 30
MAX_ENTRY_PRICE_AGE_SECONDS = 90
MAX_DISPLAY_PRICE_AGE_SECONDS = 180
# El feed IEX deja minutos sin barra: se toleran con estos límites.
MIN_OPENING_BARS = 5
MAX_VWAP_LAG_MINUTES = 3


def _positive(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(ET)
    return None


def _fresh(timestamp: datetime | None, now: datetime, max_age: int = MAX_DATA_AGE_SECONDS) -> bool:
    if timestamp is None:
        return False
    age = (now - timestamp).total_seconds()
    return -5 <= age <= max_age


def _empty_symbol() -> dict[str, Any]:
    return {
        "last_price": None, "bid": None, "ask": None, "spread_pct": None,
        "vwap": None, "vwap_through_et": None, "score_vwap": None, "OR_High": None, "OR_Low": None, "or_complete": False,
        "open_0930": None, "close_0945": None, "trend_15m_bullish": None, "price_above_vwap": None,
        "barras_15m": None, "vwap_lag_min": None,
        "previous_close": None, "trade_at": None, "price_age_seconds": None,
        "entry_price_fresh": False, "quote_at": None, "errors": {},
    }


class MarketData:
    def __init__(self, gateway: Any, symbols: list[str], max_spread_pct: float) -> None:
        self.gateway = gateway
        self.symbols = symbols
        self.max_spread_pct = max_spread_pct
        self.lock = threading.Lock()
        self.logged_blocks: set[tuple[str, date, str]] = set()
        self.state: dict[str, Any] = {
            "active": False, "updated_at_et": None,
            "symbols": {symbol: _empty_symbol() for symbol in symbols},
            "error": "Aún no hay datos de mercado.",
        }

    def _collect_symbol(self, ticker: str, now: datetime, previous_day: date | None) -> dict[str, Any]:
        result = _empty_symbol()
        errors = result["errors"]
        started = time.monotonic()
        try:
            snapshot = self.gateway.market_snapshot(ticker)
        except Exception as error:
            errors["snapshot"] = f"No se pudo consultar Alpaca: {error}"
            logging.getLogger(__name__).warning("%s: %s", ticker, errors["snapshot"])
        else:
            checked_at = now + timedelta(seconds=time.monotonic() - started)
            trade = getattr(snapshot, "latest_trade", None)
            trade_time = _timestamp(getattr(trade, "timestamp", None))
            price = _positive(getattr(trade, "price", None))
            if trade_time is not None:
                result["trade_at"] = trade_time.isoformat()
            if price is not None and _fresh(trade_time, checked_at, MAX_DISPLAY_PRICE_AGE_SECONDS):
                result["last_price"] = price
            elif price is None:
                errors["trade"] = "Última operación sin precio válido o no disponible."
            elif trade_time is None:
                errors["trade"] = "Última operación sin fecha válida con zona horaria."
            else:
                age = (checked_at - trade_time).total_seconds()
                errors["trade"] = (
                    f"Última operación caducada o con fecha futura: edad {age:.1f} segundos "
                    f"(máximo {MAX_DISPLAY_PRICE_AGE_SECONDS}; tolerancia futura 5 segundos)."
                )

            quote = getattr(snapshot, "latest_quote", None)
            quote_time = _timestamp(getattr(quote, "timestamp", None))
            bid = _positive(getattr(quote, "bid_price", None))
            ask = _positive(getattr(quote, "ask_price", None))
            if _fresh(quote_time, checked_at):
                result.update({"bid": bid, "ask": ask, "quote_at": quote_time.isoformat()})
            if bid is not None and ask is not None and ask >= bid and _fresh(quote_time, checked_at):
                result["spread_pct"] = float((Decimal(str(ask)) - Decimal(str(bid))) / Decimal(str(ask)) * 100)
            else:
                errors["quote"] = "Cotización ausente, inválida o caducada."

            daily_bars = (getattr(snapshot, "daily_bar", None), getattr(snapshot, "previous_daily_bar", None))
            prior = [
                (bar_time, _positive(getattr(bar, "close", None)))
                for bar in daily_bars
                if (bar_time := _timestamp(getattr(bar, "timestamp", None))) is not None
                and bar_time.date() == previous_day
            ]
            prior = [(bar_time, close) for bar_time, close in prior if close is not None]
            if prior:
                result["previous_close"] = max(prior, key=lambda item: item[0])[1]
            else:
                errors["previous_close"] = "Cierre previo no disponible."

        regular_start = now.replace(hour=9, minute=30, second=0, microsecond=0)
        premarket = now < regular_start
        start = now.replace(hour=4, minute=0, second=0, microsecond=0) if premarket else regular_start
        try:
            bars = (self.gateway.premarket_session_bars(ticker, now) if premarket
                    else self.gateway.regular_session_bars(ticker, now))
            completed = now.replace(second=0, microsecond=0)
            session = [
                bar for bar in bars
                if (bar_time := _timestamp(getattr(bar, "timestamp", None))) is not None
                and start <= bar_time < completed
            ]
            if not session:
                raise ValueError("No hay barras intradía completas.")
            if not premarket:
                opening_end = start + timedelta(minutes=15)
                opening = [bar for bar in session if _timestamp(bar.timestamp) < opening_end]
                by_minute = {_timestamp(bar.timestamp): bar for bar in opening}
                result["barras_15m"] = f"{len(by_minute)}/15"
                if now >= opening_end:
                    head = sorted(time_ for time_ in by_minute if time_ < start + timedelta(minutes=2))
                    tail = sorted(time_ for time_ in by_minute if time_ >= opening_end - timedelta(minutes=3))
                    reason = None
                    if len(by_minute) < MIN_OPENING_BARS:
                        reason = f"Solo {len(by_minute)}/15 barras entre 09:30 y 09:45 ET (mínimo {MIN_OPENING_BARS})."
                    elif not head:
                        reason = "Sin barras en el tramo inicial 09:30–09:32 ET."
                    elif not tail:
                        reason = "Sin barras en el tramo final 09:42–09:45 ET."
                    else:
                        first = _positive(getattr(by_minute[head[0]], "open", None))
                        last = _positive(getattr(by_minute[tail[-1]], "close", None))
                        if first is None or last is None:
                            reason = "Apertura o cierre de la vela de 15 minutos no disponible."
                        else:
                            result.update({"open_0930": first, "close_0945": last,
                                           "trend_15m_bullish": last > first})
                    if reason:
                        errors["trend"] = reason
                        key = (ticker, now.date(), reason)
                        if key not in self.logged_blocks:
                            self.logged_blocks.add(key)
                            logging.getLogger("uvicorn.error").warning("%s: entrada ORB bloqueada. %s", ticker, reason)
                highs = [_positive(getattr(bar, "high", None)) for bar in opening]
                lows = [_positive(getattr(bar, "low", None)) for bar in opening]
                if opening and all(value is not None for value in highs + lows):
                    if all(high >= low for high, low in zip(highs, lows)):
                        result["OR_High"] = max(highs)
                        result["OR_Low"] = min(lows)
                        result["or_complete"] = now >= opening_end
                    else:
                        errors["orb"] = "Una barra tiene máximo inferior al mínimo."
                else:
                    errors["orb"] = "Rango de apertura no disponible o incompleto."
            weighted = []
            for bar in session:
                volume = _positive(getattr(bar, "volume", None))
                vwap = _positive(getattr(bar, "vwap", None))
                if volume is None or vwap is None:
                    raise ValueError("Falta volumen o VWAP en una barra intradía.")
                weighted.append((volume, vwap))
            total_volume = sum(volume for volume, _ in weighted)
            total_value = sum(volume * vwap for volume, vwap in weighted)
            if not math.isfinite(total_volume) or not math.isfinite(total_value):
                raise ValueError("Volumen o VWAP fuera de rango.")
            result["score_vwap"] = total_value / total_volume
            through = max(_timestamp(bar.timestamp) for bar in session) + timedelta(minutes=1)
            lag = int((completed - through).total_seconds() // 60)
            if lag <= MAX_VWAP_LAG_MINUTES:
                result["vwap"] = result["score_vwap"]
                result["vwap_through_et"] = through.isoformat()
                result["vwap_lag_min"] = lag
            else:
                errors["vwap"] = (f"VWAP no disponible: la última barra tiene {lag} minutos de retraso "
                                  f"(máximo {MAX_VWAP_LAG_MINUTES}).")
        except Exception as error:
            errors["bars"] = f"No se pudieron calcular VWAP/ORB: {error}"
            logging.getLogger(__name__).warning("%s: %s", ticker, errors["bars"])
        return result

    async def refresh(self, now: datetime, previous_day: date | None) -> None:
        now = now.astimezone(ET)
        collected = await asyncio.gather(
            *(asyncio.to_thread(self._collect_symbol, ticker, now, previous_day) for ticker in self.symbols),
            return_exceptions=True,
        )
        symbols = {}
        for ticker, result in zip(self.symbols, collected):
            if isinstance(result, BaseException):
                logging.getLogger(__name__).error("Error inesperado en %s: %s", ticker, result)
                empty = _empty_symbol()
                empty["errors"]["snapshot"] = str(result)
                symbols[ticker] = empty
            else:
                symbols[ticker] = result
        with self.lock:
            self.state = {"active": True, "updated_at_et": now.isoformat(), "symbols": symbols, "error": None}

    def pause(self, reason: str) -> None:
        with self.lock:
            self.state["active"] = False
            self.state["error"] = reason

    def snapshot(self, now: datetime | None = None, *, display: bool = False) -> dict[str, Any]:
        now = (now or datetime.now(ET)).astimezone(ET)
        with self.lock:
            state = copy.deepcopy(self.state)
        updated = state["updated_at_et"]
        try:
            updated_at = datetime.fromisoformat(updated) if updated else None
        except (TypeError, ValueError):
            updated_at = None
        stale = not state["active"] or not _fresh(_timestamp(updated_at), now)
        if stale and state["active"]:
            state["error"] = "Snapshot de mercado ausente o caducado."
        for item in state["symbols"].values():
            for field, stamp, fields in (
                ("trade", "trade_at", ("last_price",)),
                ("quote", "quote_at", ("bid", "ask", "spread_pct")),
            ):
                try:
                    timestamp = datetime.fromisoformat(item[stamp]) if item[stamp] else None
                except (TypeError, ValueError):
                    timestamp = None
                timestamp = _timestamp(timestamp)
                max_age = (MAX_DISPLAY_PRICE_AGE_SECONDS if display else MAX_ENTRY_PRICE_AGE_SECONDS) if field == "trade" else MAX_DATA_AGE_SECONDS
                if field == "trade":
                    item["price_age_seconds"] = (now - timestamp).total_seconds() if timestamp else None
                    item["entry_price_fresh"] = not stale and _fresh(timestamp, now, MAX_ENTRY_PRICE_AGE_SECONDS)
                if (stale and (field != "trade" or not display)) or not _fresh(timestamp, now, max_age):
                    for key in fields:
                        item[key] = None
                    item["errors"].setdefault(field, f"Dato ausente o caducado (máximo {max_age} s).")
            if stale:
                item.update({"vwap": None, "vwap_through_et": None, "score_vwap": None, "OR_High": None, "OR_Low": None,
                             "or_complete": False, "previous_close": None, "open_0930": None,
                             "close_0945": None, "trend_15m_bullish": None, "barras_15m": None,
                             "vwap_lag_min": None})
                item["errors"]["bars"] = "Snapshot ausente o caducado."
            elif item["vwap"] is not None:
                try:
                    through = _timestamp(datetime.fromisoformat(item["vwap_through_et"]))
                except (TypeError, ValueError):
                    through = None
                lag = (None if through is None
                       else (now.replace(second=0, microsecond=0) - through).total_seconds() / 60)
                if lag is None or not 0 <= lag <= MAX_VWAP_LAG_MINUTES:
                    item["vwap"] = None
                    item["vwap_through_et"] = None
                    item["vwap_lag_min"] = None
                    item["errors"]["vwap"] = "VWAP regular caducado."
                else:
                    item["vwap_lag_min"] = int(lag)
            price, vwap = item["last_price"], item["vwap"]
            item["price_above_vwap"] = (price > vwap if item["entry_price_fresh"]
                                        and price is not None and vwap is not None else None)
        return state

    def item_eligible(self, item: dict[str, Any] | None) -> bool:
        return bool(item and item["last_price"] is not None and item["spread_pct"] is not None
                    and item.get("entry_price_fresh", True)
                    and item["spread_pct"] <= self.max_spread_pct)

    def eligible(self, ticker: str, now: datetime | None = None) -> bool:
        return self.item_eligible(self.snapshot(now)["symbols"].get(ticker))
