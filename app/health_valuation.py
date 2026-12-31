from __future__ import annotations

import calendar
import math
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx


ET = ZoneInfo("America/New_York")


def _positive_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) and result > 0 else None


def historical_pe(companyfacts: dict[str, Any], chart: dict[str, Any], as_of: datetime) -> dict[str, Any]:
    if as_of.tzinfo is None:
        raise ValueError("La fecha de valoración debe incluir zona horaria.")
    today = as_of.astimezone(ET).date()
    try:
        facts = companyfacts["facts"]["us-gaap"]["EarningsPerShareDiluted"]["units"]["USD/shares"]
        result = chart["chart"]["result"][0]
        timestamps = result["timestamp"]
        closes = result["indicators"]["quote"][0]["close"]
        meta = result["meta"]
    except (KeyError, IndexError, TypeError) as error:
        raise ValueError("Faltan datos SEC o Yahoo necesarios para calcular el PER.") from error
    if not isinstance(facts, list) or not isinstance(timestamps, list) or not isinstance(closes, list) or len(timestamps) != len(closes):
        raise ValueError("La estructura SEC o Yahoo para el PER es inválida.")

    annual: dict[date, tuple[date, Any, date]] = {}
    for fact in facts:
        if not isinstance(fact, dict) or fact.get("form") not in {"10-K", "10-K/A"} or fact.get("fp") != "FY":
            continue
        try:
            start = date.fromisoformat(fact["start"])
            end = date.fromisoformat(fact["end"])
            filed = date.fromisoformat(fact["filed"])
        except (KeyError, TypeError, ValueError):
            continue
        if not 330 <= (end - start).days <= 400 or not end <= filed <= today:
            continue
        if end not in annual or filed > annual[end][0]:
            annual[end] = (filed, fact.get("val"), start)
        elif filed == annual[end][0] and fact.get("val") != annual[end][1]:
            raise ValueError(f"EPS anual SEC contradictorio para {end}.")
    years = sorted(annual)[-5:]
    if len(years) != 5 or any(not 330 <= (b - a).days <= 400 for a, b in zip(years, years[1:])):
        raise ValueError("No hay cinco ejercicios anuales SEC consecutivos.")

    try:
        split_events = result.get("events", {}).get("splits", {})
        if not isinstance(split_events, dict):
            raise ValueError("Eventos de split de Yahoo inválidos.")
        for event in split_events.values():
            if not isinstance(event, dict):
                raise ValueError("Eventos de split de Yahoo inválidos.")
            event_date = datetime.fromtimestamp(int(event["date"]), timezone.utc).astimezone(ET).date()
            if years[0] <= event_date <= today:
                raise ValueError("Hay un split en el periodo; no se puede comparar EPS y precios sin verificar ajustes.")
    except (KeyError, TypeError, OverflowError, OSError) as error:
        raise ValueError("Eventos de split de Yahoo inválidos.") from error

    monthly: dict[tuple[int, int], float] = {}
    for stamp, close in zip(timestamps, closes):
        price = _positive_number(close)
        if price is None:
            continue
        try:
            moment = datetime.fromtimestamp(int(stamp), timezone.utc).astimezone(ET)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        key = (moment.year, moment.month)
        if key in monthly:
            raise ValueError("Yahoo devolvió varias barras para el mismo mes.")
        monthly[key] = price

    values = []
    for year_end in years:
        filed, raw_eps, fiscal_start = annual[year_end]
        eps = _positive_number(raw_eps)
        if eps is None:
            raise ValueError(f"EPS anual no positivo o no disponible para {year_end}.")
        month_end = date(year_end.year, year_end.month, calendar.monthrange(year_end.year, year_end.month)[1])
        if month_end > year_end:
            month_end = year_end.replace(day=1) - timedelta(days=1)
        price = monthly.get((month_end.year, month_end.month))
        if month_end < fiscal_start or price is None:
            raise ValueError(f"Falta el último cierre mensual completo del ejercicio terminado {year_end}.")
        pe = price / eps
        if not math.isfinite(pe):
            raise ValueError(f"PER fuera de rango para {year_end}.")
        values.append({
            "fiscal_end": year_end.isoformat(), "filed": filed.isoformat(), "eps": eps,
            "price_month": month_end.isoformat(), "price": price, "pe": pe,
        })

    price = _positive_number(meta.get("regularMarketPrice"))
    try:
        stamp = datetime.fromtimestamp(int(meta["regularMarketTime"]), timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError, OSError) as error:
        raise ValueError("Yahoo no proporciona la fecha del precio actual.") from error
    if price is None or stamp > as_of.astimezone(timezone.utc):
        raise ValueError("Precio actual de Yahoo no válido o con fecha futura.")
    mean = sum(item["pe"] for item in values) / len(values)
    current = price / values[-1]["eps"]
    if not math.isfinite(mean) or not math.isfinite(current):
        raise ValueError("PER actual o media histórica fuera de rango.")
    return {
        "history": values,
        "historical_mean": mean,
        "current": current,
        "current_price": price,
        "current_price_at": stamp.isoformat(),
        "current_eps_fiscal_end": values[-1]["fiscal_end"],
    }


def fetch_historical_pe(ticker: str, cik: str, sec_user_agent: str, as_of: datetime) -> dict[str, Any]:
    if not sec_user_agent.strip():
        raise ValueError("SEC_USER_AGENT es obligatorio para consultar SEC EDGAR.")
    if not ticker.isalpha() or not cik.isdigit() or len(cik) != 10:
        raise ValueError("Ticker o CIK inválido.")
    sec = httpx.get(
        f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json",
        headers={"User-Agent": sec_user_agent, "Accept": "application/json"}, timeout=10.0,
    )
    sec.raise_for_status()
    yahoo = httpx.get(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker.upper()}",
        params={"range": "5y", "interval": "1mo", "events": "splits"},
        headers={"Accept": "application/json"}, timeout=10.0,
    )
    yahoo.raise_for_status()
    return historical_pe(sec.json(), yahoo.json(), as_of)
