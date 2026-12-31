from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal, TypedDict
from zoneinfo import ZoneInfo

from app.health_scoring import HEALTH_PRIORITY
from app.state_directory import read_state


RISK_CONFIG = {
    "LLY": Decimal("0.0125"),
    "UNH": Decimal("0.0100"),
    "ABBV": Decimal("0.0085"),
    "MRK": Decimal("0.0075"),
    "JNJ": Decimal("0.0065"),
    "ENABLE_X2_TRAILING": False,
    "X2_FLOOR_PCT": Decimal("1.95"),
    "X2_TRAIL_PCT": Decimal("0.03"),
}
ENABLE_TRAILING_STOP = True
ENABLE_PARTIAL_TP = False
TRAILING_RATE = Decimal("0.015")
ET = ZoneInfo("America/New_York")
MADRID = ZoneInfo("Europe/Madrid")


def read_monitor_session(state_root: Path, session: str) -> dict[str, Any]:
    state = read_state(state_root / "data" / "health_position_monitor.json", dict)
    if state is None:
        return {}
    sessions = state.get("sessions")
    if not isinstance(sessions, dict):
        raise ValueError("Estado del monitor de Salud inválido.")
    data = sessions.get(session, {})
    if not isinstance(data, dict) or any(
        ticker not in HEALTH_PRIORITY or not isinstance(item, dict)
        for ticker, item in data.items()
    ):
        raise ValueError("Sesión del monitor de Salud inválida.")
    return data


class ProtectionVerification(TypedDict):
    verified: bool
    reason: str | None


class HealthPositionPlan(TypedDict):
    ticker: str
    entry_price: float
    current_price: float
    initial_stop: float
    stop_loss: float
    high_water_price: float
    trailing_active: bool
    x2_trailing_active: bool
    take_profit_x2: float
    action: Literal["HOLD", "CLOSE_STOP", "CLOSE_TAKE_PROFIT_X2", "X2_TRAILING_STOP"]
    protection_verified: bool
    protection_reason: str | None


def _positive_number(value: object, name: str, *, allow_zero: bool = False) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError(f"{name} debe ser un número positivo y finito.")
    try:
        result = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError(f"{name} debe ser un número positivo y finito.") from error
    if not result.is_finite() or result < 0 or (result == 0 and not allow_zero):
        raise ValueError(f"{name} debe ser un número positivo y finito.")
    return result


def _json_number(value: Decimal, name: str) -> float:
    result = float(value)
    if not math.isfinite(result) or (value != 0 and result == 0):
        raise ValueError(f"{name} está fuera del rango serializable.")
    return result


def _ticker(ticker: str) -> None:
    if not isinstance(ticker, str) or ticker not in HEALTH_PRIORITY:
        raise ValueError("Ticker de Salud no configurado.")


def plan_health_position(
    ticker: str,
    entry_price: object,
    current_price: object,
    *,
    orb_low: object | None,
    vwap: object | None,
    protection: Mapping[str, object],
    high_water_price: object | None = None,
    prior_stop: object | None = None,
    enable_trailing: bool = ENABLE_TRAILING_STOP,
) -> HealthPositionPlan:
    """Calculate exit signals; the injected protection result is not broker verification."""
    _ticker(ticker)
    entry = _positive_number(entry_price, "El precio de entrada")
    current = _positive_number(current_price, "El precio actual")
    if not isinstance(enable_trailing, bool):
        raise ValueError("El estado del trailing debe ser booleano.")
    if not isinstance(protection, Mapping):
        raise ValueError("Falta el resultado de verificación de protección.")
    verified = protection.get("verified")
    if not isinstance(verified, bool):
        raise ValueError("Falta el resultado de verificación de protección.")
    reason = protection.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise ValueError("El motivo de protección debe ser texto.")
    if (isinstance(reason, str) and not reason.strip()) or (not verified and reason is None):
        raise ValueError("La protección no verificada debe incluir un motivo.")

    candidates = [entry * (1 - RISK_CONFIG[ticker])]
    for name, value in (("El mínimo ORB", orb_low), ("El VWAP", vwap)):
        if value is not None:
            candidate = _positive_number(value, name)
            if candidate < entry:
                candidates.append(candidate)
    initial_stop = max(candidates)
    previous_high = _positive_number(high_water_price, "El máximo previo") if high_water_price is not None else entry
    if previous_high < entry:
        raise ValueError("El máximo previo no puede ser inferior al precio de entrada.")
    high_water = max(previous_high, current)
    stop = initial_stop
    if prior_stop is not None:
        stop = max(stop, _positive_number(prior_stop, "El stop previo"))
    target = entry * 2
    x2_enabled = RISK_CONFIG["ENABLE_X2_TRAILING"]
    if not isinstance(x2_enabled, bool):
        raise ValueError("El estado del trailing x2 debe ser booleano.")
    x2_trailing_active = x2_enabled and high_water >= target
    trailing_active = enable_trailing and high_water > entry * (1 + TRAILING_RATE)
    if x2_trailing_active:
        floor = _positive_number(RISK_CONFIG["X2_FLOOR_PCT"], "El suelo x2")
        rate = _positive_number(RISK_CONFIG["X2_TRAIL_PCT"], "La distancia del trailing x2")
        if not 1 <= floor < 2 or rate >= 1:
            raise ValueError("La configuración del trailing x2 es inválida.")
        stop = max(stop, entry * floor, high_water * (1 - rate))
    elif trailing_active:
        stop = max(stop, high_water * (1 - TRAILING_RATE))

    action: Literal["HOLD", "CLOSE_STOP", "CLOSE_TAKE_PROFIT_X2", "X2_TRAILING_STOP"] = "HOLD"
    if x2_trailing_active and current <= stop:
        action = "X2_TRAILING_STOP"
    elif not x2_enabled and current >= target:
        action = "CLOSE_TAKE_PROFIT_X2"
    elif not x2_trailing_active and current <= stop:
        action = "CLOSE_STOP"
    return {
        "ticker": ticker, "entry_price": _json_number(entry, "La entrada"),
        "current_price": _json_number(current, "El precio actual"),
        "initial_stop": _json_number(initial_stop, "El stop inicial"),
        "stop_loss": _json_number(stop, "El stop"),
        "high_water_price": _json_number(high_water, "El máximo"),
        "trailing_active": trailing_active, "x2_trailing_active": x2_trailing_active,
        "take_profit_x2": _json_number(target, "El objetivo"),
        "action": action, "protection_verified": verified, "protection_reason": reason,
    }


def serialize_health_result(
    ticker: str,
    entry_fills: Sequence[Mapping[str, object]],
    exit_fills: Sequence[Mapping[str, object]],
    *,
    opened_at: datetime,
    closed_at: datetime,
    exit_reason: str,
    score_total: object | None = None,
    eur_per_usd: object | None = None,
) -> dict[str, Any]:
    """Create the audit's resultado_final from confirmed fills; amounts exclude fees."""
    _ticker(ticker)
    if (not isinstance(opened_at, datetime) or opened_at.utcoffset() is None
            or not isinstance(closed_at, datetime) or closed_at.utcoffset() is None
            or closed_at.astimezone(timezone.utc) < opened_at.astimezone(timezone.utc)):
        raise ValueError("Las fechas de apertura y cierre deben ser válidas y tener zona horaria.")
    if not isinstance(exit_reason, str) or not exit_reason.strip():
        raise ValueError("Falta el motivo de cierre confirmado.")

    def totals(fills: Sequence[Mapping[str, object]], label: str) -> tuple[Decimal, Decimal, list[dict[str, float]]]:
        if not isinstance(fills, (list, tuple)) or not fills:
            raise ValueError(f"Faltan ejecuciones de {label}.")
        quantity, value = Decimal(0), Decimal(0)
        normalized = []
        for fill in fills:
            if not isinstance(fill, Mapping):
                raise ValueError(f"Ejecución de {label} inválida.")
            qty = _positive_number(fill.get("qty"), f"Cantidad de {label}")
            price = _positive_number(fill.get("price"), f"Precio de {label}")
            quantity += qty
            value += qty * price
            normalized.append({"qty": _json_number(qty, "La cantidad"), "price": _json_number(price, "El precio")})
        return quantity, value, normalized

    entry_qty, cost, entries = totals(entry_fills, "entrada")
    exit_qty, proceeds, exits = totals(exit_fills, "salida")
    if entry_qty != exit_qty:
        raise ValueError("Las ejecuciones no confirman el cierre total de la posición.")
    if score_total is not None:
        score = _positive_number(score_total, "El score", allow_zero=True)
        if score > 100:
            raise ValueError("El score debe estar entre 0 y 100.")
        score_value: float | None = _json_number(score, "El score")
    else:
        score_value = None
    fx = _positive_number(eur_per_usd, "El cambio EUR/USD") if eur_per_usd is not None else None
    result = proceeds - cost
    return {
        "date_et": opened_at.astimezone(ET).isoformat(),
        "closed_at_et": closed_at.astimezone(ET).isoformat(),
        "closed_at_cet": closed_at.astimezone(MADRID).isoformat(),
        "ticker": ticker, "score_total": score_value, "mode": "HEALTH", "execution": "PAPER",
        "result_pct": round(_json_number(result / cost * 100, "El resultado porcentual"), 4),
        "result_usd": round(_json_number(result, "El resultado USD"), 2),
        "fees_included": False,
        "eur_per_usd": _json_number(fx, "El cambio") if fx is not None else None,
        "result_eur": round(_json_number(result * fx, "El resultado EUR"), 2) if fx is not None else None,
        "capital_deployed_usd": round(_json_number(cost, "El capital"), 2),
        "entry_fills": entries, "exit_fills": exits, "exit_reason": exit_reason,
    }
