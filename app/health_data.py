from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime, time
from typing import Any, Literal
from zoneinfo import ZoneInfo

from app.health_scoring import evaluate_health


ET = ZoneInfo("America/New_York")


def _number(value: object, *, zero: bool = False) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and (number >= 0 if zero else number > 0) else None


def _fresh(value: object, now: datetime, seconds: int) -> bool:
    if not isinstance(value, str):
        return False
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    if stamp.tzinfo is None:
        return False
    age = (now - stamp).total_seconds()
    return -5 <= age <= seconds and stamp.astimezone(ET).date() == now.astimezone(ET).date()


def _market_field(source: Mapping[str, Any], field: str, now: datetime) -> Any:
    record = source.get(field)
    if not isinstance(record, Mapping):
        return None
    age = 30 if field == "spread" else 90 if field == "price" else 180
    if not _fresh(record.get("as_of"), now, age):
        return None
    if field == "spread":
        bid, ask = _number(record.get("bid")), _number(record.get("ask"))
        if bid is None or ask is None or ask < bid:
            return None
        return {"bid": bid, "ask": ask, "pct": (ask - bid) / ask * 100}
    if field == "orb_15m":
        opening, high, low, close = (_number(record.get(key)) for key in ("open", "high", "low", "close"))
        observed_at = datetime.fromisoformat(record["as_of"].replace("Z", "+00:00")).astimezone(ET)
        if (record.get("complete") is not True or now.astimezone(ET).time() < time(9, 45)
                or observed_at.time() < time(9, 45)
                or opening is None or high is None or low is None or close is None):
            return None
        if high < max(opening, close) or low > min(opening, close) or high < low:
            return None
        return {"open": opening, "high": high, "low": low, "close": close}
    return _number(record.get("value"))


def adapt_health_data(
    ticker: str,
    now: datetime,
    *,
    alpaca: Mapping[str, Any],
    yahoo: Mapping[str, Any],
    evidence: Mapping[str, object],
    pe: Mapping[str, Any] | None,
    veto_sources: Mapping[str, Any],
    evidence_as_of: object,
    max_spread_pct: float,
    mode: Literal["live", "fixture"] = "live",
) -> dict[str, Any]:
    """Normalize source records; fixture results must never authorize live orders."""
    if now.tzinfo is None:
        raise ValueError("La fecha de Salud debe incluir zona horaria.")
    if mode not in ("live", "fixture"):
        raise ValueError("Modo de datos de Salud no válido.")
    if ticker not in ("LLY", "ABBV", "MRK", "UNH", "JNJ"):
        raise ValueError("Ticker de Salud no válido.")
    threshold = _number(max_spread_pct, zero=True)
    if threshold is None:
        raise ValueError("Límite de spread no válido.")
    now = now.astimezone(ET)
    market: dict[str, Any] = {}
    fallbacks: dict[str, str] = {}
    missing: list[str] = []
    for field in ("price", "spread", "orb_15m", "vwap", "rvol", "pdh", "pdl"):
        value = _market_field(alpaca, field, now)
        if value is None or (field == "spread" and value["pct"] > threshold):
            alternative = _market_field(yahoo, field, now)
            if alternative is not None and (value is None or alternative["pct"] < value["pct"]):
                value = alternative
                fallbacks[field] = "yahoo"
        if value is None:
            missing.append(field)
        market[field] = value
    if market["pdh"] is not None and market["pdl"] is not None and market["pdh"] < market["pdl"]:
        missing.extend(("pdh", "pdl"))
        market["pdh"] = market["pdl"] = None

    source_names = ("sec_8k", "yahoo_news", "fda", "cms") if ticker == "UNH" else ("sec_8k", "yahoo_news", "fda")
    statuses = []
    for name in source_names:
        record = veto_sources.get(name)
        if (not isinstance(record, Mapping) or not isinstance(record.get("veto"), bool)
                or not _fresh(record.get("checked_at"), now, 86400)
                or _number(record.get("coverage_hours"), zero=True) is None
                or record["coverage_hours"] < 48):
            missing.append(f"veto_sources.{name}")
        else:
            statuses.append(record["veto"])
    veto = True if True in statuses else False if len(statuses) == len(source_names) else None
    predicates = dict(evidence)
    if not _fresh(evidence_as_of, now, 86400):
        predicates = {}
        missing.append("evidence_as_of")
    if pe is None or not _fresh(pe.get("current_as_of"), now, 90):
        pe = None
        missing.append("pe.current_as_of")
    predicates.update({
        "veto": veto,
        "market_data_fresh": not any(field in missing for field in ("price", "spread", "orb_15m", "vwap", "rvol", "pdh", "pdl")),
        "bars_15m_valid": True if market["orb_15m"] is not None else None,
        "trend_15m_bullish": (market["orb_15m"]["close"] > market["orb_15m"]["open"]
                              if market["orb_15m"] is not None else None),
        "price_above_vwap": (market["price"] > market["vwap"]
                             if market["price"] is not None and market["vwap"] is not None else None),
        "spread_ok": market["spread"]["pct"] <= threshold if market["spread"] is not None else None,
        "rvol_at_least_one": market["rvol"] >= 1 if market["rvol"] is not None else None,
        "rvol_at_least_1_5": market["rvol"] >= 1.5 if market["rvol"] is not None else None,
        "rvol_at_least_2": market["rvol"] >= 2 if market["rvol"] is not None else None,
    })
    evaluation = evaluate_health(predicates, pe)
    missing.extend(evaluation["missing"])
    missing_fields = sorted(set(missing))
    return {
        "ready": not missing_fields,
        "missing_fields": missing_fields,
        "source_fallbacks": fallbacks,
        "trading_safe": mode == "live" and not missing_fields and not fallbacks,
        "market": market,
        "evaluation": evaluation,
    }
