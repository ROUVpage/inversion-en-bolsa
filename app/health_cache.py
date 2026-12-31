from __future__ import annotations

import json
import math
import os
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.health_valuation import fetch_historical_pe
from app.state_directory import read_state, state_directory


ET = ZoneInfo("America/New_York")
COMPANIES = {
    "LLY": "0000059478",
    "ABBV": "0001551152",
    "MRK": "0000310158",
    "UNH": "0000731766",
    "JNJ": "0000200406",
}


def _annual_values(facts: dict[str, Any], concept: str, unit: str, as_of: date) -> dict[date, float]:
    standard = facts.get("facts")
    if not isinstance(standard, dict) or not isinstance(standard.get("us-gaap"), dict):
        raise ValueError("Respuesta SEC companyfacts inválida.")
    try:
        items = standard["us-gaap"][concept]["units"][unit]
    except KeyError:
        return {}
    except TypeError as error:
        raise ValueError(f"Datos SEC inválidos para {concept}.") from error
    if not isinstance(items, list):
        raise ValueError(f"Datos SEC inválidos para {concept}.")
    values: dict[date, tuple[date, float]] = {}
    for item in items:
        if not isinstance(item, dict) or item.get("form") not in {"10-K", "10-K/A"} or item.get("fp") != "FY":
            continue
        try:
            start = date.fromisoformat(item["start"])
            end = date.fromisoformat(item["end"])
            filed = date.fromisoformat(item["filed"])
        except (KeyError, TypeError, ValueError):
            continue
        raw = item.get("val")
        if (isinstance(raw, bool) or not isinstance(raw, (int, float))
                or not 330 <= (end - start).days <= 400 or not end <= filed <= as_of):
            continue
        try:
            value = float(raw)
        except OverflowError:
            continue
        if not math.isfinite(value):
            continue
        previous = values.get(end)
        if previous is None or filed > previous[0]:
            values[end] = (filed, value)
        elif filed == previous[0] and value != previous[1]:
            raise ValueError(f"Datos SEC contradictorios para {concept} en {end}.")
    return {period: value for period, (_, value) in values.items()}


def financial_evidence(facts: dict[str, Any], as_of: date) -> dict[str, Any]:
    eps = _annual_values(facts, "EarningsPerShareDiluted", "USD/shares", as_of)
    periods = sorted(eps)[-2:]
    if (len(periods) != 2 or not 330 <= (periods[1] - periods[0]).days <= 400
            or (as_of - periods[-1]).days > 550):
        return {"revenue_and_eps_growth": None, "fcf_positive_and_growing": None,
                "leverage_below_2_5": None, "fiscal_ends": [],
                "missing": ["Dos ejercicios SEC consecutivos de EPS", "Ingresos", "Flujo de caja libre", "Deuda neta/EBITDA"]}

    def matching(concepts: tuple[str, ...]) -> dict[date, float]:
        for concept in concepts:
            values = _annual_values(facts, concept, "USD", as_of)
            if all(period in values for period in periods):
                return values
        return {}

    revenue = matching(("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet"))
    operating = matching(("NetCashProvidedByUsedInOperatingActivities",))
    capex = matching(("PaymentsToAcquirePropertyPlantAndEquipment",))
    prior, latest = periods
    valid_revenue = bool(revenue and revenue[prior] > 0 and revenue[latest] > 0)
    growth = revenue[latest] > revenue[prior] and eps[latest] > eps[prior] if valid_revenue else None
    valid_cash = bool(operating and capex and capex[prior] >= 0 and capex[latest] >= 0)
    fcf = {str(period): operating[period] - capex[period] for period in periods} if valid_cash else {}
    if not all(math.isfinite(value) for value in fcf.values()):
        raise ValueError("Flujo de caja SEC fuera de rango.")
    fcf_growth = fcf[str(latest)] > fcf[str(prior)] and fcf[str(latest)] > 0 if valid_cash else None
    missing = []
    if growth is None:
        missing.append("Ingresos anuales comparables")
    if fcf_growth is None:
        missing.append("Flujo de caja libre anual comparable")
    missing.append("Deuda neta/EBITDA")
    return {"revenue_and_eps_growth": growth, "fcf_positive_and_growing": fcf_growth,
            "leverage_below_2_5": None, "fiscal_ends": [str(period) for period in periods],
            "revenue": {str(period): revenue[period] for period in periods} if valid_revenue else {},
            "eps_diluted": {str(period): eps[period] for period in periods}, "fcf": fcf, "missing": missing}


def fetch_sec_financials(cik: str, sec_user_agent: str, as_of: datetime) -> dict[str, Any]:
    if not sec_user_agent.strip():
        raise ValueError("SEC_USER_AGENT es obligatorio para consultar SEC EDGAR.")
    response = httpx.get(
        f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json",
        headers={"User-Agent": sec_user_agent, "Accept": "application/json"}, timeout=10.0,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Respuesta SEC companyfacts inválida.")
    return financial_evidence(payload, as_of.astimezone(ET).date())


def _read_cache(path: Path) -> dict[str, Any]:
    result = read_state(path, dict)
    if result is None:
        return {"version": 1, "complete": False, "companies": {}}
    if result.get("version") != 1 or result.get("complete") is not False or not isinstance(result.get("companies"), dict):
        raise ValueError("La caché de Salud tiene un formato no reconocido.")
    if any(ticker not in COMPANIES or not isinstance(entry, dict) for ticker, entry in result["companies"].items()):
        raise ValueError("La caché de Salud contiene empresas no válidas.")
    return result


def _date(value: object, now: datetime) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("La fecha de la caché de Salud no es válida.")
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError("La fecha de la caché de Salud no es válida.") from error
    if stamp.tzinfo is None or stamp > now:
        raise ValueError("La fecha de la caché de Salud carece de zona horaria o está en el futuro.")
    return stamp.astimezone(ET)


def _write_cache(path: Path, cache: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(cache, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def refresh_valuation_cache(path: Path, now: datetime, sec_user_agent: str, *, force: bool = False) -> dict[str, Any]:
    """Cache historical PER and partial SEC evidence, not live valuation or entry signals."""
    if now.tzinfo is None:
        raise ValueError("La fecha del refresco debe incluir zona horaria.")
    now = now.astimezone(ET)
    cache = _read_cache(path)
    for entry in cache["companies"].values():
        _date(entry.get("last_success_at_et"), now)
        _date(entry.get("last_attempt_at_et"), now)
        _date(entry.get("financial_at_et"), now)
        _date(entry.get("financial_attempt_at_et"), now)
    for ticker, cik in COMPANIES.items():
        old = cache["companies"].get(ticker, {})
        success = _date(old.get("last_success_at_et"), now)
        attempt = _date(old.get("last_attempt_at_et"), now)
        fresh = (old.get("status") == "ok" and isinstance(old.get("valuation"), dict)
                 and success is not None and (success.year, success.month) == (now.year, now.month))
        attempted_today = attempt is not None and attempt.date() == now.date()
        financial_at = _date(old.get("financial_at_et"), now)
        financial_attempt = _date(old.get("financial_attempt_at_et"), now)
        financial_fresh = (old.get("financial_status") == "partial" and isinstance(old.get("financial"), dict)
                           and financial_at is not None and (financial_at.year, financial_at.month) == (now.year, now.month))
        financial_attempted = financial_attempt is not None and financial_attempt.date() == now.date()
        refresh_pe = force or not (fresh or attempted_today)
        refresh_financial = force or not (financial_fresh or financial_attempted)
        if not refresh_pe and not refresh_financial:
            continue
        entry = {"valuation": None, "last_success_at_et": None, **old, "cik": cik}
        if refresh_pe:
            entry.update({"status": "error", "last_attempt_at_et": now.isoformat(), "error": None})
            try:
                result = fetch_historical_pe(ticker, cik, sec_user_agent, now)
            except (httpx.HTTPError, OSError, ValueError) as error:
                entry["error"] = str(error)
            else:
                entry.update({"status": "ok", "last_success_at_et": now.isoformat(), "valuation": result})
        if refresh_financial:
            entry.update({"financial_status": "error", "financial_attempt_at_et": now.isoformat(), "financial_error": None})
            try:
                result = fetch_sec_financials(cik, sec_user_agent, now)
            except (httpx.HTTPError, OSError, ValueError) as error:
                entry["financial_error"] = str(error)
            else:
                entry.update({"financial_status": "partial", "financial_at_et": now.isoformat(), "financial": result})
        cache["companies"][ticker] = entry
        cache["updated_at_et"] = now.isoformat()
        _write_cache(path, cache)
    return cache


if __name__ == "__main__":
    import sys

    root = Path(__file__).resolve().parent.parent
    destination = state_directory(root) / "data" / "fase1_cache.json"
    result = refresh_valuation_cache(
        destination, datetime.now(ET), os.getenv("SEC_USER_AGENT", ""), force="--force" in sys.argv[1:]
    )
    print(json.dumps(result, ensure_ascii=True, allow_nan=False))
