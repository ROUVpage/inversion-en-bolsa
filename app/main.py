from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import threading
import uuid
import urllib.request
import re
import tempfile
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Any, Callable, Literal
from zoneinfo import ZoneInfo

from alpaca.common.exceptions import APIError
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from requests.exceptions import RequestException

from app.alpaca_client import AlpacaGateway
from app.auth import AuthenticationMiddleware
from app.auto_scheduler import AutoScheduler, radar_delay
from app.charts import ChartData
from app.macro_daily_report import FRED_INDICATOR_FIELDS, LIVE_INDICATOR_FIELDS, MacroDailyReport
from app.market_data import MAX_DATA_AGE_SECONDS, MAX_ENTRY_PRICE_AGE_SECONDS, MarketData
from app.news_sentiment import NEWS_MAX_POINTS, NEWS_NEUTRAL_POINTS
from app.state_directory import CRITICAL_STATE_FILES, read_state, state_directory, validate_state_directory

ROOT = Path(__file__).resolve().parent.parent
STATE_ROOT = state_directory(ROOT)
STATE_STARTUP_MISSING = validate_state_directory(STATE_ROOT)
MAX_PAPER_CAPITAL_USD = 30.0
FRACTIONAL_QUANTITY_STEP = Decimal("0.000000001")
CONFIG_PATH = ROOT / "config_macro.json"
STATIC_PATH = ROOT / "app" / "static"
CONFIG: dict[str, Any] = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
GATEWAY = AlpacaGateway(CONFIG)
MARKET = MarketData(GATEWAY, list(CONFIG["assets"]), CONFIG["execution"]["max_spread_pct"])
CHARTS = ChartData(GATEWAY, list(CONFIG["assets"]))


def _with_live_indicators(
    payload: dict[str, Any], market: dict[str, Any], *, indicative: bool = False
) -> dict[str, Any]:
    nested = isinstance(payload.get("indicators"), dict)
    indicators = dict(payload["indicators"] if nested else payload)
    symbols = market["symbols"]
    for ticker in ("QLD", "USO", "KRE", "TLT"):
        item = symbols[ticker]
        price, previous = item["last_price"], item["previous_close"]
        if indicative and price is None:
            price = _indicative_midpoint(item)
        change = (float((Decimal(str(price)) / Decimal(str(previous)) - 1) * 100)
                  if price is not None and previous is not None else None)
        indicators[f"{ticker.lower()}_change_pct"] = change if change is not None and math.isfinite(change) else None
        vwap = item.get("score_vwap")
        indicators[f"{ticker.lower()}_above_vwap"] = (
            price > vwap if price is not None and vwap is not None else None
        )
    indicators["uso_spread_pct"] = symbols["USO"]["spread_pct"]
    if payload.get("news_date_et") == EXECUTION._now_et().date().isoformat():
        for ticker, news in (payload.get("news_scores") or {}).items():
            indicators[f"{ticker.lower()}_news_score"] = news.get("score")
    return {**payload, "indicators": indicators} if nested else indicators


def _indicative_midpoint(item: dict[str, Any]) -> float | None:
    bid, ask, spread = item.get("bid"), item.get("ask"), item.get("spread_pct")
    if (bid is None or ask is None or spread is None
            or not all(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
                       for value in (bid, ask, spread))
            or bid <= 0 or ask < bid or spread < 0 or spread > CONFIG["execution"]["max_spread_pct"]):
        return None
    return float((Decimal(str(bid)) + Decimal(str(ask))) / 2)


def _market_results(results: dict[str, dict[str, Any]], market: dict[str, Any]) -> None:
    for ticker, result in results.items():
        item = market["symbols"][ticker]
        spread = item["spread_pct"]
        if item["last_price"] is None or spread is None or spread > CONFIG["execution"]["max_spread_pct"]:
            if result["state"] != "En Veto":
                result["state"] = "Liquidez"
            result["microstructure_failures"].append("Precio o spread de Alpaca no verificable o fuera de límite.")


def _missing_score_fields(ticker: str, indicators: dict[str, Any]) -> list[str]:
    missing = []
    for rule in CONFIG["experimental_score_rules"][ticker]:
        value = indicators.get(rule["field"])
        if rule["condition"]["op"] == "truthy":
            valid = isinstance(value, bool)
        else:
            valid = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        if not valid:
            missing.append(rule["field"])
    return missing


def _eligible_results(indicators: dict[str, Any], market: dict[str, Any]) -> dict[str, dict[str, Any]]:
    results = {
        ticker: calculate_asset(ticker, indicators)
        for ticker in CONFIG["assets"]
        if not _missing_score_fields(ticker, indicators)
        and MARKET.item_eligible(market["symbols"].get(ticker))
    }
    _market_results(results, market)
    for ticker, result in results.items():
        item = market["symbols"][ticker]
        price, vwap = item.get("last_price"), item.get("vwap")
        if (price is None or vwap is None or price <= vwap) and result["state"] == "Operable":
            result["state"] = "Liquidez"
            result.setdefault("microstructure_failures", []).append("Precio no confirmado sobre el VWAP.")
    return results


def _entry_requirements(
    ticker: str, result: dict[str, Any], item: dict[str, Any], news_veto: bool | None, now: datetime
) -> dict[str, Any]:
    """Estado de cada requisito obligatorio y motivos exactos de bloqueo."""
    rules = CONFIG["execution"]
    premarket = now.time() < EXECUTION._parse_et(rules["regular_open_et"])
    threshold = rules["score_min_premarket" if premarket else "score_min_orb"]
    conditions = _orb_conditions(item)
    spread = item.get("spread_pct")
    limit = min([rules["max_spread_pct"]] + [
        rule["value"] for rule in CONFIG["assets"][ticker].get("microstructure", [])
        if rule["field"] == f"{ticker.lower()}_spread_pct" and rule.get("op") == "lte"
    ])
    spread_ok = None if spread is None else spread <= limit
    reasons = []
    if news_veto is not False:
        reasons.append("Veto de noticias activo." if news_veto else "Estado del veto de noticias no disponible.")
    reasons.extend(f"Veto: {label}" for label in result.get("vetoes", []))
    if not premarket:
        if conditions["trend_15m_bullish"] is None:
            reasons.append(conditions["motivo_vela"] or "Vela 09:30–09:45 pendiente.")
        elif not conditions["trend_15m_bullish"]:
            reasons.append("Vela 09:30–09:45 no alcista.")
    if conditions["price_above_vwap"] is None:
        reasons.append("Precio o VWAP no disponible.")
    elif not conditions["price_above_vwap"]:
        reasons.append("El precio no está por encima del VWAP.")
    if not spread_ok:
        reasons.append("Spread no disponible." if spread is None else f"Spread {spread:.4f}% fuera del límite {limit}%.")
    score = result.get("score_total")
    if score is not None and score >= 0 and score < threshold:
        reasons.append(f"Nota {score} inferior al umbral {threshold}.")
    return {
        "trend_15m_bullish": None if premarket else conditions["trend_15m_bullish"],
        "barras_15m": conditions["barras_15m"],
        "price_above_vwap": conditions["price_above_vwap"],
        "vwap_lag_min": conditions["vwap_lag_min"],
        "veto_noticias": news_veto, "spread_ok": spread_ok,
        "threshold": threshold, "blocked_reasons": reasons,
    }


class EntryVetoError(ValueError):
    pass


class EntryDataUnavailableError(ValueError):
    pass


class EntryConditionError(ValueError):
    pass


def _orb_conditions(item: dict[str, Any]) -> dict[str, Any]:
    opening, closing = item.get("open_0930"), item.get("close_0945")
    price, vwap = item.get("last_price"), item.get("vwap")
    return {
        "open_0930": opening, "close_0945": closing, "price": price, "vwap": vwap,
        "price_vs_vwap_pct": (price / vwap - 1) * 100 if price is not None and vwap is not None and vwap > 0 else None,
        "price_timestamp": item.get("trade_at"),
        "price_age_seconds": item.get("price_age_seconds"),
        "trend_15m_bullish": closing > opening if opening is not None and closing is not None else None,
        "price_above_vwap": price > vwap if price is not None and vwap is not None else None,
        "barras_15m": item.get("barras_15m"), "motivo_vela": (item.get("errors") or {}).get("trend"),
        "vwap_lag_min": item.get("vwap_lag_min"),
    }


def _log_market_block(market: dict[str, Any], reason: str) -> None:
    for ticker, item in market.get("symbols", {}).items():
        logging.getLogger("uvicorn.error").info("Entrada bloqueada %s: %s motivo=%s",
                                               ticker, _orb_conditions(item), reason)


def _orb_candidates(
    indicators: dict[str, Any], market: dict[str, Any], rejected: dict[str, str], tickers: list[str]
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    candidates: dict[str, dict[str, Any]] = {}
    waiting: list[str] = []
    for ticker in tickers:
        if ticker in rejected:
            continue
        item = market["symbols"].get(ticker)
        conditions = _orb_conditions(item or {})
        result = calculate_asset(ticker, indicators)
        reason = None
        if result["state"] == "En Veto":
            rejected[ticker] = "Veto activo: " + ", ".join(result.get("vetoes", []))
            reason = rejected[ticker]
        elif (not item or _missing_score_fields(ticker, indicators)
                or any(item.get(key) is None for key in ("last_price", "spread_pct", "ask"))):
            waiting.append(ticker)
            missing = _missing_score_fields(ticker, indicators)
            missing_market = [key for key in ("last_price", "spread_pct", "ask") if (item or {}).get(key) is None]
            reason = f"Datos pendientes: indicadores={missing}, mercado={missing_market}, errores={(item or {}).get('errors', {})}"
        else:
            spread_labels = {
                rule["label"] for rule in CONFIG["assets"][ticker].get("microstructure", [])
                if rule["field"] == f"{ticker.lower()}_spread_pct" and rule.get("kind") != "veto"
            }
            spread_failures = [failure for failure in result.get("microstructure_failures", []) if failure in spread_labels]
            other_failures = [failure for failure in result.get("microstructure_failures", []) if failure not in spread_labels]
            if result.get("conflict"):
                reason = "Señales macro en conflicto."
            elif other_failures:
                reason = "Filtros no cumplidos: " + ", ".join(other_failures)
            elif conditions["trend_15m_bullish"] is None or conditions["price_above_vwap"] is None:
                waiting.append(ticker)
                reason = conditions["motivo_vela"] or "Precio, VWAP o vela no disponible."
            elif not conditions["trend_15m_bullish"]:
                reason = "Vela 09:30–09:45 no alcista."
            elif not conditions["price_above_vwap"]:
                reason = "El precio no está por encima del VWAP."
            elif not MARKET.item_eligible(item) or spread_failures:
                waiting.append(ticker)
                reason = "Precio o spread no verificable o fuera de límite."
            elif result["score_total"] < CONFIG["execution"]["score_min_orb"]:
                reason = (f"score_insuficiente: macro={result.get('macro_score')} + news={result.get('news_score')} "
                          f"= {result['score_total']} < {CONFIG['execution']['score_min_orb']}")
            elif result["state"] != "Operable":
                reason = "El activo no cumple los criterios de entrada."
            else:
                candidates[ticker] = result
                reason = "Candidato admitido; pendiente de selección y validación final."
            if ticker not in candidates and ticker not in waiting:
                rejected[ticker] = reason
        logging.getLogger("uvicorn.error").info(
            "Evaluación ORB %s: %s macro=%s news=%s total=%s motivo=%s",
            ticker, conditions, result.get("macro_score"), result.get("news_score"), result.get("score_total"), reason,
        )
    return candidates, waiting


def auto_trade_enabled() -> bool:
    return os.getenv("AUTO_TRADE_ENABLED", "false").strip().lower() in {"1", "true", "yes"}


def _paper_budget(value: Any) -> float:
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("El capital Paper debe ser numérico.") from error
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("El capital Paper debe ser mayor que cero y finito.")
    return min(amount, MAX_PAPER_CAPITAL_USD)


def _floor_fractional_quantity(value: float | Decimal) -> Decimal:
    quantity = Decimal(str(value))
    if not quantity.is_finite() or quantity < 0:
        raise ValueError("La cantidad debe ser finita y no negativa.")
    return quantity.quantize(FRACTIONAL_QUANTITY_STEP, rounding=ROUND_DOWN)


def _remaining_stop_quantity(order: dict[str, Any]) -> Decimal:
    quantity = _floor_fractional_quantity(order.get("qty", 0))
    filled = _floor_fractional_quantity(order.get("seen_qty", 0))
    return max(Decimal(0), quantity - filled)


def _require_entry_state() -> None:
    missing = sorted(STATE_STARTUP_MISSING & CRITICAL_STATE_FILES)
    if missing:
        raise ValueError("Falta estado crítico (" + ", ".join(missing) + "); entradas Paper bloqueadas.")
    for name in sorted(CRITICAL_STATE_FILES):
        if read_state(STATE_ROOT / name, dict) is None:
            raise ValueError(f"{name} no está disponible; entradas Paper bloqueadas.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    with tempfile.TemporaryFile(dir=STATE_ROOT):
        pass
    STATE_STARTUP_MISSING.update(validate_state_directory(STATE_ROOT))
    await asyncio.to_thread(EXECUTION.reconcile_on_startup)
    SCHEDULER.start()
    try:
        COLLECTOR.start()
        EXECUTION.start_worker()
        AUTOMATIC.start_worker()
        AUTOPILOT.start()
        yield
    finally:
        try:
            await AUTOPILOT.stop()
            await EXECUTION.stop_worker()
            await AUTOMATIC.stop_worker()
            await COLLECTOR.stop()
        finally:
            await SCHEDULER.stop()


app = FastAPI(title="Macro Desk | Alpaca", version="1.0.0", lifespan=lifespan)
app.add_middleware(AuthenticationMiddleware)
app.mount("/static", StaticFiles(directory=STATIC_PATH), name="static")


class CalculateRequest(BaseModel):
    indicators: dict[str, Any] = Field(default_factory=dict)
    fomc_mode: bool = False


class PreviewRequest(BaseModel):
    ticker: str
    account_capital_usd: float = Field(gt=0)
    risk_pct: float = Field(gt=0, le=100)
    entry_price: float = Field(gt=0)
    quantity: float | None = Field(default=None, gt=0)


class OrderRequest(PreviewRequest):
    confirmed: bool = False


class CloseAllRequest(BaseModel):
    confirmed: bool = False


class SimulatedDepositRequest(BaseModel):
    amount_usd: float = Field(gt=0, le=10_000_000)
    confirmed: bool = False


class ExecutionStartRequest(BaseModel):
    ticker: str
    score_total: int
    capital_usd: float = Field(gt=0)
    eur_per_usd: float = Field(gt=0)
    indicators: dict[str, Any] | None = None
    mode: Literal["simulation", "paper"] = "simulation"
    veto: bool = False
    confirmed: bool = False


class SimulatePhaseOneRequest(BaseModel):
    bid: float = Field(gt=0)
    ask: float = Field(gt=0)
    entry_price: float | None = Field(default=None, gt=0)


class SimulatePhaseTwoRequest(BaseModel):
    price: float = Field(gt=0)
    open_0930: float = Field(gt=0)
    close_0945: float = Field(gt=0)
    vwap: float = Field(gt=0)


class FinishSimulationRequest(BaseModel):
    result_pct: float
    eur_per_usd: float = Field(gt=0)


class AutomaticModeRequest(BaseModel):
    enabled: bool
    capital_usd: float | None = Field(default=None, gt=0, le=MAX_PAPER_CAPITAL_USD)
    eur_per_usd: float | None = Field(default=None, gt=0)
    confirmed: bool = False


class SimulatedAccountStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or STATE_ROOT / "simulation_account.json"
        self.lock = threading.Lock()

    def _read(self) -> dict[str, Any]:
        data = read_state(self.path, dict)
        if data is None:
            return {"cash": 0.0, "total_deposits": 0.0, "updated_at": None}
        try:
            return {
                "cash": float(data.get("cash", 0)),
                "total_deposits": float(data.get("total_deposits", 0)),
                "updated_at": data.get("updated_at"),
            }
        except (TypeError, ValueError) as error:
            raise ValueError("simulation_account.json contiene valores inválidos.") from error

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(temporary, self.path)

    def summary(self) -> dict[str, Any]:
        with self.lock:
            data = self._read()
        return {
            "connected": True,
            "simulated": True,
            "mode": "Simulación",
            "currency": "USD",
            "cash": data["cash"],
            "assets_value": 0.0,
            "equity": data["cash"],
            "last_equity": None,
            "session_pnl": None,
            "session_return_pct": None,
            "total_deposits": data["total_deposits"],
            "updated_at": data["updated_at"],
            "positions": [],
        }

    def deposit(self, amount_usd: float) -> dict[str, Any]:
        with self.lock:
            data = self._read()
            data["cash"] += amount_usd
            data["total_deposits"] += amount_usd
            data["updated_at"] = datetime.now(ZoneInfo("UTC")).isoformat()
            self._write(data)
        return self.summary()


SIMULATED_ACCOUNT = SimulatedAccountStore()


class ExecutionManager:
    TERMINAL_STAGES = {"LIQUIDEZ", "COMPLETED", "CANCELLED", "EXPIRED", "FAILED"}

    def __init__(self, state_path: Path | None = None, log_path: Path | None = None) -> None:
        self.state_path = state_path or STATE_ROOT / "paper_execution.json"
        self.log_path = log_path or STATE_ROOT / "trades_log.json"
        self.lock = threading.RLock()
        self.state = self._read_json(self.state_path, None)
        self.task: asyncio.Task[None] | None = None
        self.recovery_checked = False
        self.recovery_error: str | None = None

    @staticmethod
    def _read_json(path: Path, default: Any) -> Any:
        payload = read_state(path, list if isinstance(default, list) else dict)
        return default if payload is None else payload

    @staticmethod
    def _write_json(path: Path, payload: Any) -> None:
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)

    @staticmethod
    def _now_et() -> datetime:
        return datetime.now(timezone.utc).astimezone(ZoneInfo("America/New_York"))

    @staticmethod
    def _parse_et(value: str) -> time:
        return time.fromisoformat(value)

    @staticmethod
    def _round_price(price: float) -> float:
        return round(price, 2 if price >= 1 else 4)

    @staticmethod
    def _label(strategy: str) -> str:
        return "MODO ESTRELLA 50%+50% (08:32 ET → antes de 09:50 ET)" if strategy == "STAR" else "MODO ORB (09:45–09:50 ET)"

    @staticmethod
    def _order_ids(records: list[dict[str, Any]]) -> set[str]:
        found: set[str] = set()
        for record in records:
            if record.get("id"):
                found.add(str(record["id"]))
            found.update(ExecutionManager._order_ids(record.get("legs", [])))
        return found

    @staticmethod
    def _order_status(order: dict[str, Any]) -> str:
        return str(order.get("status", "")).lower().split(".")[-1]

    def _adopt_open_order(self, order: dict[str, Any]) -> bool:
        client_order_id = str(order.get("client_order_id") or "")
        prefix = f"md-{self.state['session_id'][:10]}-"
        if not client_order_id.startswith(prefix):
            return False
        phase = client_order_id[len(prefix):]
        filled_qty = float(order.get("filled_qty") or 0)
        record = {
            "id": str(order["id"]),
            "client_order_id": client_order_id,
            "status": self._order_status(order),
            "seen_qty": filled_qty,
            "seen_value": filled_qty * float(order.get("filled_avg_price") or 0),
            "legs": order.get("legs", []),
        }
        if phase in {"phase1", "phase2"} and order.get("side") == "buy":
            record["phase"] = phase.upper()
            self.state.setdefault("entry_orders", []).append(record)
            return True
        if phase in {"vstop", "hardexit"} and order.get("side") == "sell":
            self.state.setdefault("exit_orders", []).append(record)
            if phase == "hardexit":
                self.state["hard_exit_sent"] = True
                self.state["stage"] = "EXIT_PENDING"
            return True
        if phase.startswith("stop-") and order.get("side") == "sell":
            record.update({
                "qty": float(order.get("qty") or 0),
                "stop_price": float(order.get("stop_price") or 0),
            })
            self.state.setdefault("stop_orders", []).append(record)
            self.state["stop_order"] = record
            self.state["stop_kind"] = "native"
            return True
        return False

    def reconcile_on_startup(self) -> bool:
        with self.lock:
            try:
                _require_entry_state()
                status = GATEWAY.status()
                if not status.get("configured") or not status.get("paper") or not status.get("connected"):
                    raise RuntimeError("No se puede reconciliar con Alpaca Paper; entradas bloqueadas.")
                open_orders = GATEWAY.get_open_orders()
                positions = GATEWAY.get_open_positions()
                if not self.state or self.state.get("mode") != "paper" or not self._is_active():
                    if open_orders or positions:
                        raise RuntimeError(
                            "Alpaca tiene órdenes o posiciones sin ejecución Paper persistida; "
                            "revisión manual requerida."
                        )
                    self.recovery_checked = True
                    self.recovery_error = None
                    return True

                if self.state.get("entry_submission_pending"):
                    self._reconcile_pending_entry()
                    if not self.state.get("entry_submission_pending"):
                        self._refresh_orders()

                tracked = self._order_ids(
                    self.state.get("entry_orders", [])
                    + self.state.get("exit_orders", [])
                    + self.state.get("stop_orders", [])
                )
                for order in open_orders:
                    if str(order["id"]) in tracked:
                        continue
                    if not self._adopt_open_order(order):
                        raise RuntimeError(
                            f"Orden abierta no reconciliada ({order.get('client_order_id') or order['id']}); "
                            "entradas bloqueadas."
                        )

                unrelated = [
                    position["symbol"] for position in positions
                    if position["symbol"] != self.state["ticker"]
                ]
                if unrelated:
                    raise RuntimeError(
                        "Hay posiciones ajenas a la ejecución en Alpaca Paper: "
                        + ", ".join(unrelated)
                        + ". Revisión manual requerida."
                    )
                if positions and not self.state.get("entry_fills"):
                    raise RuntimeError(
                        "Hay una posición Paper sin fills persistidos; no se puede reconstruir con seguridad."
                    )
                if positions:
                    position = self._position()
                    entry_qty = sum(float(fill["qty"]) for fill in self.state["entry_fills"])
                    exit_qty = sum(float(fill["qty"]) for fill in self.state.get("exit_fills", []))
                    if position is None or abs(position["qty"] - (entry_qty - exit_qty)) > 1e-8:
                        raise RuntimeError("La posición Paper no coincide con los fills persistidos.")
                self._refresh_orders()
                if self.state.get("position_qty", 0) > 0 and self._now_et().time() >= self._parse_et(
                    CONFIG["execution"]["regular_open_et"]
                ):
                    active_stops = [
                        order for order in self.state.get("stop_orders", [])
                        if self._order_status(order) not in {"filled", "canceled", "rejected", "expired"}
                    ]
                    covered_qty = sum((float(_remaining_stop_quantity(order)) for order in active_stops), 0.0)
                    if covered_qty + 1e-8 < float(self.state["position_qty"]):
                        raise RuntimeError("Stop nativo incompleto tras reinicio; revisión manual requerida.")
                self._save_state()
                self.recovery_checked = True
                self.recovery_error = None
                return True
            except (OSError, ValueError, RuntimeError, APIError, RequestException) as error:
                self.recovery_checked = False
                self.recovery_error = str(error)
                logging.getLogger(__name__).error("Reconciliación Paper bloqueada: %s", error)
                return False

    def _records(self) -> list[dict[str, Any]]:
        return self._read_json(self.log_path, [])

    def _save_state(self) -> None:
        if self.state is not None:
            self._write_json(self.state_path, self.state)

    def _is_active(self) -> bool:
        return bool(self.state and self.state.get("stage") not in self.TERMINAL_STAGES)

    def _metrics(self) -> dict[str, Any]:
        records = self._records()
        closed = [record for record in records if record.get("result_usd") is not None]
        paper = [record for record in closed if record.get("execution") == "PAPER"]
        simulations = [record for record in closed if record.get("execution") == "SIMULATION"]
        wins = sum(1 for record in paper if record["result_usd"] > 0)
        net_usd = sum(float(record["result_usd"]) for record in paper)
        eur_records = [record for record in paper if record.get("result_eur") is not None]
        net_eur = sum(float(record["result_eur"]) for record in eur_records)
        return {
            "closed_trades": len(closed),
            "paper_closed_trades": len(paper),
            "simulation_closed_trades": len(simulations),
            "simulation_net_usd": round(sum(float(record["result_usd"]) for record in simulations), 2),
            "win_rate_pct": round(wins / len(paper) * 100, 2) if paper else 0.0,
            "net_usd": round(net_usd, 2),
            "net_eur": round(net_eur, 2) if eur_records else None,
        }

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            current = json.loads(json.dumps(self.state)) if self.state else None
            now = self._now_et()
            stop_status = "SIN POSICIÓN"
            if current and current.get("stage") not in self.TERMINAL_STAGES:
                if current.get("stop_order") or current.get("stop_orders"):
                    stop_status = "NATIVO (Alpaca)"
                elif current.get("stage") == "PREMARKET" or current.get("phase1", {}).get("status") == "FILLED":
                    stop_status = "VIRTUAL (Pre-Market)"
            return {
                "active": current,
                "mode_label": self._label(current["strategy"]) if current else "LIQUIDEZ",
                "stop_status": stop_status,
                "recovery_checked": self.recovery_checked,
                "recovery_error": self.recovery_error,
                "market_time_et": now.isoformat(),
                "local_time_madrid": now.astimezone(ZoneInfo("Europe/Madrid")).isoformat(),
                "trades": self._records()[-50:][::-1],
                "metrics": self._metrics(),
            }

    def start(
        self, request: ExecutionStartRequest, market: dict[str, Any] | None = None,
        orb_rejected: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        ticker = request.ticker.upper()
        if ticker not in CONFIG["assets"]:
            raise HTTPException(status_code=400, detail="Ticker no configurado")
        verified_score = request.score_total
        veto_detected = request.veto
        if request.mode == "paper":
            if request.capital_usd > MAX_PAPER_CAPITAL_USD:
                raise HTTPException(
                    status_code=422,
                    detail=f"El límite Paper por ejecución es {MAX_PAPER_CAPITAL_USD:.2f} USD.",
                )
            if not self.recovery_checked or self.recovery_error:
                raise HTTPException(
                    status_code=409,
                    detail=self.recovery_error or "Reconciliación Paper pendiente; entradas bloqueadas.",
                )
            try:
                _require_entry_state()
            except ValueError as error:
                raise HTTPException(status_code=409, detail=str(error)) from error
            if request.indicators is None:
                raise HTTPException(status_code=400, detail="Paper requiere indicadores para recalcular score y vetos en backend.")
            market = market if market is not None else MARKET.snapshot(self._now_et())
            indicators = _derive_indicators(request.indicators)
            if self._now_et().time() >= self._parse_et(CONFIG["execution"]["orb_confirm_time_et"]):
                results, _ = _orb_candidates(indicators, market, dict(orb_rejected or {}), list(CONFIG["assets"]))
            else:
                results = _eligible_results(indicators, market)
            candidate = results.get(ticker)
            if candidate is None:
                return {"started": False, "stage": "LIQUIDEZ", "mode_label": "LIQUIDEZ", "reason": "Faltan datos válidos o recientes para este ticker."}
            verified_score = candidate["score_total"]
            veto_detected = candidate["state"] == "En Veto"
            if candidate["state"] != "Operable" or _recommend(results, indicators) != ticker:
                return {"started": False, "stage": "LIQUIDEZ", "mode_label": "LIQUIDEZ", "reason": "El backend no confirma score operable, microestructura y prioridad para este ticker."}
        rules = CONFIG["execution"]
        if veto_detected or verified_score < rules["score_min_orb"]:
            return {"started": False, "stage": "LIQUIDEZ", "mode_label": "LIQUIDEZ", "reason": "Score < 60 o veto activo."}
        if request.mode == "paper" and not request.confirmed:
            raise HTTPException(status_code=400, detail="Se requiere confirmación explícita para activar Paper.")
        if request.mode == "paper" and (not GATEWAY.status()["configured"] or not GATEWAY.is_paper):
            raise HTTPException(status_code=503, detail="Paper Trading requiere claves configuradas y ALPACA_PAPER=true.")

        strategy = "STAR" if verified_score >= rules["score_min_premarket"] else "ORB"
        now = self._now_et()
        entry_time = self._parse_et(rules["premarket_entry_time_et"])
        open_time = self._parse_et(rules["regular_open_et"])
        if request.mode == "paper":
            if now.weekday() > 4:
                raise HTTPException(status_code=409, detail="Hoy no es una sesión bursátil.")
            if now.time() >= self._parse_et(rules["orb_entry_deadline_et"]):
                raise HTTPException(status_code=409, detail="La ventana de entrada ORB ya ha terminado.")

        with self.lock:
            if self._is_active():
                raise HTTPException(status_code=409, detail="Ya existe una ejecución activa.")
            if request.mode == "paper" and GATEWAY.has_open_positions():
                raise HTTPException(status_code=409, detail="La cuenta ya tiene una posición abierta.")
            if request.mode == "simulation":
                initial_stage = "SIMULATION_READY"
            elif strategy == "STAR" and now.time() < entry_time:
                initial_stage = "WAIT_PREMARKET"
            elif strategy == "STAR" and now.time() < open_time:
                initial_stage = "PREMARKET"
            else:
                initial_stage = "WAIT_ORB"

            session_id = uuid.uuid4().hex
            self.state = {
                "session_id": session_id,
                "ticker": ticker,
                "score_total": verified_score,
                "strategy": strategy,
                "mode": request.mode,
                "mode_label": self._label(strategy),
                "stage": initial_stage,
                "session_date_et": now.date().isoformat(),
                "capital_usd": request.capital_usd,
                "eur_per_usd": request.eur_per_usd,
                "position_fraction": 0.0,
                "position_qty": 0.0,
                "average_entry_price": None,
                "phase1": {"status": "PENDING" if strategy == "STAR" else "NOT_REQUIRED", "spread_pct": None, "allocation_pct": 50},
                "phase2": {"status": "PENDING", "or_high": None, "vwap": None, "price": None, "allocation_pct": None},
                "entry_orders": [],
                "exit_orders": [],
                "entry_fills": [],
                "exit_fills": [],
                "stop_order": None,
                "stop_orders": [],
                "stop_kind": None,
                "stop_pct": None,
                "virtual_stop_triggered": False,
                "regular_open_processed": False,
                "phase2_processed": False,
                "orb_rejected": dict(orb_rejected or {}),
                "hard_exit_sent": False,
                "high_water_price": None,
                "trailing_stop_pct": None,
                "last_error": None,
                "created_at_et": now.isoformat(),
            }
            self._save_state()
            return {"started": True, **self.snapshot()}

    def simulate_phase1(self, request: SimulatePhaseOneRequest) -> dict[str, Any]:
        with self.lock:
            if not self.state or self.state["mode"] != "simulation" or self.state["stage"] != "SIMULATION_READY":
                raise HTTPException(status_code=409, detail="Inicia primero una sesión de simulación.")
            if self.state["strategy"] != "STAR":
                self.state["phase1"]["status"] = "NOT_REQUIRED"
                self._save_state()
                return self.snapshot()
            if request.ask < request.bid:
                raise HTTPException(status_code=400, detail="Ask debe ser mayor o igual que Bid.")
            spread_pct = (request.ask - request.bid) / request.ask * 100
            self.state["phase1"]["spread_pct"] = round(spread_pct, 5)
            if spread_pct > CONFIG["execution"]["max_spread_pct"]:
                self.state["phase1"]["status"] = "SKIPPED_SPREAD"
                self.state["stage"] = "SIMULATION_WAIT_ORB"
            else:
                entry_price = request.entry_price or request.ask
                self.state["phase1"].update({"status": "FILLED", "entry_price": entry_price, "allocation_pct": 50})
                self.state["position_fraction"] = 0.5
                self.state["average_entry_price"] = entry_price
                self.state["stage"] = "SIMULATION_WAIT_ORB"
            self._save_state()
            return self.snapshot()

    def simulate_phase2(self, request: SimulatePhaseTwoRequest) -> dict[str, Any]:
        with self.lock:
            if not self.state or self.state["mode"] != "simulation":
                raise HTTPException(status_code=409, detail="No hay sesión de simulación activa.")
            if self.state["stage"] not in {"SIMULATION_READY", "SIMULATION_WAIT_ORB"}:
                raise HTTPException(status_code=409, detail="La Fase 2 ya se procesó o la sesión no está lista.")
            conditions = _orb_conditions({"open_0930": request.open_0930, "close_0945": request.close_0945,
                                          "last_price": request.price, "vwap": request.vwap})
            passed = conditions["trend_15m_bullish"] and conditions["price_above_vwap"]
            phase2 = {"status": "CONFIRMED" if passed else "NO_CONFIRMATION", **conditions}
            if passed:
                if self.state["strategy"] == "STAR" and self.state["position_fraction"] > 0:
                    allocation = CONFIG["execution"]["orb_allocation"]
                    prior_fraction = self.state["position_fraction"]
                    prior_price = self.state["average_entry_price"]
                    self.state["average_entry_price"] = (prior_price * prior_fraction + request.price * allocation) / (prior_fraction + allocation)
                    self.state["position_fraction"] += allocation
                else:
                    allocation = 1.0
                    self.state["position_fraction"] = 1.0
                    self.state["average_entry_price"] = request.price
                phase2["allocation_pct"] = round(allocation * 100)
                self.state["stage"] = "SIMULATION_POSITION_OPEN"
            else:
                phase2["allocation_pct"] = 0
                self.state["stage"] = "SIMULATION_POSITION_OPEN" if self.state["position_fraction"] > 0 else "SIMULATION_NO_ENTRY"
            self.state["phase2"] = phase2
            self.state["phase2_processed"] = True
            self._save_state()
            return self.snapshot()

    def finish_simulation(self, request: FinishSimulationRequest) -> dict[str, Any]:
        with self.lock:
            if not self.state or self.state["mode"] != "simulation" or self.state["position_fraction"] <= 0:
                raise HTTPException(status_code=409, detail="No hay una posición simulada que cerrar.")
            deployed = self.state["capital_usd"] * self.state["position_fraction"]
            result_usd = deployed * request.result_pct / 100
            record = {
                "date_et": self.state["created_at_et"],
                "closed_at_et": self._now_et().isoformat(),
                "ticker": self.state["ticker"],
                "score_total": self.state["score_total"],
                "mode": "50%+50%" if self.state["strategy"] == "STAR" else "ORB",
                "execution": "SIMULATION",
                "result_pct": request.result_pct,
                "result_usd": round(result_usd, 2),
                "eur_per_usd": request.eur_per_usd,
                "result_eur": round(result_usd * request.eur_per_usd, 2),
                "capital_deployed_usd": round(deployed, 2),
            }
            self._append_trade(record)
            self.state["stage"] = "COMPLETED"
            self.state["result"] = record
            self._save_state()
            return self.snapshot()

    def cancel_simulation(self) -> dict[str, Any]:
        with self.lock:
            if not self.state or self.state["mode"] != "simulation" or not self._is_active():
                raise HTTPException(status_code=409, detail="No hay una simulación activa que cancelar.")
            if self.state["position_fraction"] > 0:
                raise HTTPException(status_code=409, detail="Cierra primero la posición simulada para registrar el resultado.")
            self.state["stage"] = "CANCELLED"
            self._save_state()
            return self.snapshot()

    def _append_trade(self, record: dict[str, Any]) -> None:
        records = self._records()
        records.append(record)
        self._write_json(self.log_path, records)

    def _poll_order(self, order_record: dict[str, Any], side: str) -> None:
        order = GATEWAY.get_order(order_id=order_record["id"])
        filled_qty = float(order["filled_qty"])
        average = float(order["filled_avg_price"])
        value = filled_qty * average
        previous_qty = float(order_record.get("seen_qty", 0))
        previous_value = float(order_record.get("seen_value", 0))
        delta_qty = filled_qty - previous_qty
        if delta_qty > 0 and average > 0:
            delta_value = value - previous_value
            fill = {"qty": delta_qty, "price": delta_value / delta_qty}
            (self.state["entry_fills"] if side == "buy" else self.state["exit_fills"]).append(fill)
            order_record["seen_qty"] = filled_qty
            order_record["seen_value"] = value
        order_record["status"] = order["status"].lower().split(".")[-1]
        if order.get("legs"):
            order_record["legs"] = order["legs"]

    def _refresh_orders(self) -> None:
        for order in self.state["entry_orders"]:
            self._poll_order(order, "buy")
            stop_leg = next((leg for leg in order.get("legs", []) if leg.get("group_role") == "stop_loss"), None)
            if stop_leg:
                stop_order = next((existing for existing in self.state["stop_orders"] if existing["id"] == stop_leg["id"]), None)
                if stop_order is None:
                    stop_order = {"seen_qty": 0, "seen_value": 0}
                    self.state["stop_orders"].append(stop_order)
                stop_order.update({
                    "id": stop_leg["id"],
                    "client_order_id": stop_leg["client_order_id"],
                    "qty": float(stop_leg["qty"]),
                    "stop_price": self._round_price(float(stop_leg["stop_price"])),
                    "status": stop_leg["status"].lower().split(".")[-1],
                })
                self.state["stop_order"] = stop_order
                self.state["stop_kind"] = "native"
                self.state["stop_pct"] = CONFIG["assets"][self.state["ticker"]]["sl_regular"]
        for order in self.state["exit_orders"]:
            self._poll_order(order, "sell")
        for stop_order in self.state.get("stop_orders", []):
            self._poll_order(stop_order, "sell")
        if self.state.get("stop_order") and not self.state.get("stop_orders"):
            self._poll_order(self.state["stop_order"], "sell")

    def _position(self) -> dict[str, float] | None:
        position = GATEWAY.get_position(self.state["ticker"])
        if position:
            self.state["position_qty"] = float(position["qty"])
            self.state["average_entry_price"] = position["avg_entry_price"]
            capital = float(self.state.get("capital_usd") or 0)
            if capital > 0:
                self.state["position_fraction"] = min(
                    1.0, self.state["position_qty"] * self.state["average_entry_price"] / capital
                )
        else:
            self.state["position_qty"] = 0.0
            self.state["position_fraction"] = 0.0
        return position

    def _reconcile_pending_entry(self) -> None:
        pending = self.state.get("entry_submission_pending")
        if not pending:
            return
        try:
            order = GATEWAY.get_order(client_order_id=pending["client_order_id"])
            if (order.get("client_order_id") != pending["client_order_id"]
                    or order.get("symbol") != self.state["ticker"] or order.get("side") != "buy"):
                raise ValueError("La orden encontrada no coincide con la compra pendiente.")
            if not any(item["id"] == order["id"] for item in self.state["entry_orders"]):
                if not self._adopt_open_order(order):
                    raise ValueError("No se pudo asociar la orden pendiente a la sesión.")
                self.state["entry_orders"][-1].update({"seen_qty": 0, "seen_value": 0})
            record = next(item for item in self.state["entry_orders"] if item["id"] == order["id"])
            self._poll_order(record, "buy")
            phase = pending["phase"]
            if phase == "PHASE1":
                self.state["phase1"]["status"] = "ORDER_SENT"
                self.state["stage"] = "PREMARKET"
            else:
                self.state["phase2"]["status"] = "ORDER_SENT"
                self.state["phase2_processed"] = True
                self.state["stage"] = "POSITION_OPEN"
            self.state["entry_submission_pending"] = None
            self._save_state()
        except (OSError, ValueError, RuntimeError, APIError, RequestException) as error:
            self.state["last_error"] = f"Compra pendiente de confirmación en Alpaca: {error}"

    def _submit_buy(
        self, allocation: float, price: float, phase: str, extended_hours: bool, native_stop_pct: float | None = None,
        verify_before_submit: Callable[[], None] | None = None,
    ) -> bool:
        if self.state.get("entry_submission_pending"):
            raise RuntimeError("Una compra anterior no está confirmada; revisión de Alpaca requerida.")
        capital = float(self.state["capital_usd"])
        if not math.isfinite(capital) or capital <= 0 or capital > MAX_PAPER_CAPITAL_USD:
            self.state["last_error"] = "La ejecución supera el límite Paper autorizado."
            return False
        limit_price = self._round_price(price)
        if not math.isfinite(limit_price) or limit_price <= 0:
            self.state["last_error"] = "El precio límite no es válido."
            return False
        allocation_budget = Decimal(str(capital)) * Decimal(str(allocation))
        quantity = _floor_fractional_quantity(allocation_budget / Decimal(str(limit_price)))
        if quantity <= 0:
            self.state["last_error"] = "La asignación no alcanza para adquirir una participación."
            return False
        fractional = quantity != quantity.to_integral_value()
        if fractional and quantity * Decimal(str(limit_price)) < Decimal("1"):
            self.state["last_error"] = "La asignación es inferior al mínimo de 1 USD para una orden fraccionaria."
            return False
        if fractional and not GATEWAY.is_fractionable(self.state["ticker"]):
            self.state["last_error"] = f"Alpaca no permite fracciones para {self.state['ticker']}; entrada bloqueada."
            return False
        if not self.state["entry_orders"] and (GATEWAY.get_open_orders() or GATEWAY.get_open_positions()):
            raise RuntimeError("Hay órdenes o posiciones en Alpaca; nueva entrada bloqueada.")
        if phase == "PHASE2" and self._now_et().time() >= self._parse_et(CONFIG["execution"]["orb_entry_deadline_et"]):
            raise RuntimeError("La ventana de entrada ORB ha terminado.")
        client_order_id = f"md-{self.state['session_id'][:10]}-{phase.lower()}"
        native_stop_price = self._round_price(limit_price * (1 + native_stop_pct / 100)) if native_stop_pct is not None else None
        self.state["entry_submission_pending"] = {"phase": phase, "client_order_id": client_order_id}
        self._save_state()
        try:
            if verify_before_submit:
                verify_before_submit()
            if phase == "PHASE2" and self._now_et().time() >= self._parse_et(CONFIG["execution"]["orb_entry_deadline_et"]):
                raise RuntimeError("La ventana de entrada ORB ha terminado.")
        except (OSError, ValueError, RuntimeError, APIError, RequestException):
            self.state["entry_submission_pending"] = None
            self._save_state()
            raise
        order = GATEWAY.submit_limit_buy(
            self.state["ticker"], float(quantity), limit_price, client_order_id, extended_hours,
            None if fractional else native_stop_price,
        )
        self.state["entry_orders"].append({
            "id": order["id"], "client_order_id": client_order_id, "phase": phase,
            "requested_qty": float(quantity), "fractional": fractional,
            "seen_qty": 0, "seen_value": 0, "legs": order.get("legs", []),
        })
        self.state["entry_submission_pending"] = None
        self.state["last_order_notional_usd"] = round(float(quantity * Decimal(str(limit_price))), 2)
        self._save_state()
        return True

    def _submit_stop(self, position: dict[str, float], stop_pct: float) -> None:
        quantity = _floor_fractional_quantity(position["qty"])
        if quantity <= 0:
            return
        stop_price = self._round_price(position["avg_entry_price"] * (1 + stop_pct / 100))
        active_stops = [
            order for order in self.state.get("stop_orders", [])
            if order.get("status") not in {"held", "filled", "canceled", "rejected", "expired"}
        ]
        self.state["stop_orders"] = active_stops
        covered_qty = sum((_remaining_stop_quantity(order) for order in active_stops), Decimal(0))
        for current in active_stops:
            if current.get("stop_price") == stop_price:
                continue
            try:
                order = GATEWAY.replace_native_stop(current["id"], stop_price)
                current.update({"id": order["id"], "stop_price": stop_price, "status": order["status"].lower().split(".")[-1]})
            except Exception as error:
                self.state["last_error"] = f"No se pudo actualizar el stop nativo: {error}"
                return
        missing_qty = _floor_fractional_quantity(max(Decimal(0), quantity - covered_qty))
        if missing_qty:
            client_order_id = f"md-{self.state['session_id'][:10]}-stop-{uuid.uuid4().hex[:8]}"
            order = GATEWAY.submit_native_stop(self.state["ticker"], float(missing_qty), stop_price, client_order_id)
            current = {
                "id": order["id"], "client_order_id": client_order_id, "qty": float(missing_qty),
                "stop_price": stop_price, "seen_qty": 0, "seen_value": 0,
                "status": order["status"].lower().split(".")[-1],
            }
            self.state["stop_orders"].append(current)
        self.state["stop_order"] = self.state["stop_orders"][0] if self.state["stop_orders"] else None
        self.state["stop_kind"] = "native"
        self.state["stop_pct"] = stop_pct
        current_trailing = self.state.get("trailing_stop_pct")
        self.state["trailing_stop_pct"] = max(stop_pct, current_trailing) if current_trailing is not None else stop_pct

    def _paper_phase1(self) -> None:
        quote = MARKET.snapshot(self._now_et())["symbols"][self.state["ticker"]]
        ask = quote["ask"]
        if not MARKET.item_eligible(quote):
            self.state["last_error"] = "Precio o spread premarket no verificable."
            self.state["phase1"]["status"] = "PENDING"
            self.state["stage"] = "PREMARKET"
            logging.getLogger("uvicorn.error").info("Entrada premarket %s: %s motivo=%s",
                                                   self.state["ticker"], _orb_conditions(quote), self.state["last_error"])
            return
        spread_pct = quote["spread_pct"]
        self.state["phase1"]["spread_pct"] = round(spread_pct, 5)
        if spread_pct > CONFIG["execution"]["max_spread_pct"]:
            self.state["phase1"]["status"] = "SKIPPED_SPREAD"
            self.state["stage"] = "WAIT_ORB"
            logging.getLogger("uvicorn.error").info("Entrada premarket %s: %s motivo=spread fuera de límite",
                                                   self.state["ticker"], _orb_conditions(quote))
            return
        if not self._submit_buy(CONFIG["execution"]["premarket_allocation"], ask, "PHASE1", True):
            self.state["phase1"]["status"] = "INSUFFICIENT_CAPITAL"
            self.state["stage"] = "WAIT_ORB"
            logging.getLogger("uvicorn.error").info("Entrada premarket %s: %s motivo=%s",
                                                   self.state["ticker"], _orb_conditions(quote), self.state.get("last_error"))
            return
        self.state["phase1"]["status"] = "ORDER_SENT"
        self.state["stage"] = "PREMARKET"
        logging.getLogger("uvicorn.error").info("Entrada premarket %s: %s motivo=orden enviada",
                                               self.state["ticker"], _orb_conditions(quote))

    def _cancel_pending_entry(self) -> None:
        for order in self.state["entry_orders"]:
            if order.get("status") not in {"filled", "canceled", "rejected", "expired", "pending_cancel"}:
                GATEWAY.cancel_order(order["id"])

    def _paper_phase2(self, now: datetime) -> None:
        phase1_orders = [order for order in self.state["entry_orders"] if order.get("phase") == "PHASE1"]
        if any(order.get("status") not in {"filled", "canceled", "rejected", "expired"} for order in phase1_orders):
            self.state["phase2"].update({"status": "SKIPPED_ENTRY_CANCEL_PENDING", "allocation_pct": 0})
            self.state["phase2_processed"] = True
            self.state["stage"] = "POSITION_OPEN" if self.state["position_qty"] else "COMPLETED"
            return
        market = MARKET.snapshot(now)["symbols"][self.state["ticker"]]
        if not MARKET.item_eligible(market):
            wide = market["spread_pct"] is not None and market["spread_pct"] > CONFIG["execution"]["max_spread_pct"]
            self.state["phase2"].update({"status": "WAITING_SPREAD" if wide else "WAITING_DATA", "allocation_pct": 0})
            self.state["last_error"] = "Spread fuera de límite." if wide else "Precio o spread ORB no verificable."
            logging.getLogger("uvicorn.error").info("Confirmación ORB %s: %s motivo=%s",
                                                   self.state["ticker"], _orb_conditions(market), self.state["last_error"])
            return
        conditions = _orb_conditions(market)
        self.state["phase2"].update(conditions)
        if conditions["trend_15m_bullish"] is None or conditions["price_above_vwap"] is None:
            self.state["phase2"].update({"status": "NO_ORB_DATA", "allocation_pct": 0})
            logging.getLogger("uvicorn.error").info("Confirmación ORB %s: %s motivo=vela o VWAP no disponible",
                                                   self.state["ticker"], conditions)
            return
        confirmed = conditions["trend_15m_bullish"] and conditions["price_above_vwap"]
        if not confirmed:
            self.state["phase2"].update({"status": "NO_CONFIRMATION", "allocation_pct": 0})
            self.state["phase2_processed"] = True
            self.state["stage"] = "POSITION_OPEN" if self.state["position_qty"] else "COMPLETED"
            logging.getLogger("uvicorn.error").info("Confirmación ORB %s: %s motivo=tendencia o VWAP no confirma",
                                                   self.state["ticker"], conditions)
            return
        phase1_filled = any(order.get("phase") == "PHASE1" and order.get("seen_qty", 0) > 0 for order in self.state["entry_orders"])
        allocation = CONFIG["execution"]["orb_allocation"] if self.state["strategy"] == "STAR" and phase1_filled else 1.0
        if allocation < 1:
            allocation = min(allocation, max(0.0, 1.0 - self.state["position_fraction"]))
        quote = market
        current_position = self._position()
        native_stop_pct = None if current_position else CONFIG["assets"][self.state["ticker"]]["sl_regular"]

        def verify_before_submit() -> None:
            current = self._now_et()
            latest = MARKET.snapshot(current)
            try:
                if not AUTOMATIC.state["enabled"]:
                    raise EntryVetoError("Nuevas entradas automáticas desactivadas.")
                indicators = _derive_indicators(AUTOMATIC._entry_indicators(current, latest))
            except EntryVetoError:
                raise
            except (OSError, ValueError, RuntimeError) as error:
                raise EntryDataUnavailableError(str(error)) from error
            rejected: dict[str, str] = {}
            candidates, waiting = _orb_candidates(indicators, latest, rejected, [self.state["ticker"]])
            if waiting:
                raise EntryDataUnavailableError("Datos ORB pendientes o spread fuera de límite antes del envío.")
            if self.state["ticker"] not in candidates:
                raise EntryConditionError(rejected.get(self.state["ticker"], "Criterios ORB no cumplidos."))
            if latest["symbols"][self.state["ticker"]]["ask"] != quote["ask"]:
                raise EntryDataUnavailableError("La cotización cambió antes del envío; se requiere una nueva lectura.")
            item = latest["symbols"][self.state["ticker"]]
            confirmed = MARKET.snapshot(self._now_et())["symbols"][self.state["ticker"]]
            fields = ("last_price", "ask", "spread_pct", "previous_close", "score_vwap",
                      "open_0930", "close_0945", "vwap")
            if any(confirmed.get(field) != item.get(field) for field in fields):
                raise EntryDataUnavailableError("Los datos cambiaron o caducaron antes del envío.")
            self.state["score_total"] = candidates[self.state["ticker"]]["score_total"]

        submitted = self._submit_buy(
            allocation, quote["ask"], "PHASE2", False, native_stop_pct, verify_before_submit
        )
        phase2_status = "ORDER_SENT" if submitted else "INSUFFICIENT_CAPITAL"
        self.state["phase2"].update({"status": phase2_status, "allocation_pct": round(allocation * 100) if submitted else 0})
        logging.getLogger("uvicorn.error").info("Confirmación ORB %s: %s motivo=%s",
                                               self.state["ticker"], conditions, phase2_status)
        self.state["phase2_processed"] = True
        self.state["stage"] = "POSITION_OPEN" if submitted or current_position else "COMPLETED"

    def _manage_trailing(self, position: dict[str, float]) -> None:
        price = GATEWAY.latest_trade_price(self.state["ticker"])
        high_water = max(float(self.state.get("high_water_price") or price), price)
        self.state["high_water_price"] = high_water
        entry_price = position["avg_entry_price"]
        peak_pct = (high_water / entry_price - 1) * 100
        asset = CONFIG["assets"][self.state["ticker"]]
        stop_pct = asset["sl_regular"]
        if peak_pct >= asset["breakeven_trigger_pct"]:
            stop_pct = 0.0
        if peak_pct >= asset["trailing_start_pct"]:
            increments = math.floor((peak_pct - asset["trailing_start_pct"]) / asset["trailing_step_trigger_pct"])
            stop_pct = asset["trailing_initial_stop_pct"] + increments * asset["trailing_step_raise_pct"]
        prior_stop_pct = self.state.get("trailing_stop_pct")
        if prior_stop_pct is None or stop_pct > prior_stop_pct:
            self.state["trailing_stop_pct"] = stop_pct
        self._submit_stop(position, float(self.state["trailing_stop_pct"]))
        if price <= entry_price * (1 + float(self.state.get("trailing_stop_pct", asset["sl_regular"])) / 100):
            self.state["stage"] = "EXIT_PENDING"

    def _hard_exit(self) -> None:
        self._cancel_pending_entry()
        position = self._position()
        if not position or float(position["qty"]) <= 0:
            self._finalize_if_closed()
            return
        for stop_order in self.state.get("stop_orders", []):
            try:
                GATEWAY.cancel_order(stop_order["id"])
            except Exception:
                pass
        client_order_id = f"md-{self.state['session_id'][:10]}-hardexit"
        order = GATEWAY.submit_market_sell(self.state["ticker"], float(position["qty"]), client_order_id)
        self.state["exit_orders"].append({"id": order["id"], "client_order_id": client_order_id, "seen_qty": 0, "seen_value": 0})
        self.state["hard_exit_sent"] = True
        self.state["stage"] = "EXIT_PENDING"

    def _finalize_if_closed(self) -> None:
        entry_qty = sum(fill["qty"] for fill in self.state["entry_fills"])
        exit_qty = sum(fill["qty"] for fill in self.state["exit_fills"])
        if entry_qty <= 0 or exit_qty + 1e-8 < entry_qty:
            return
        entry_cost = sum(fill["qty"] * fill["price"] for fill in self.state["entry_fills"])
        exit_value = sum(fill["qty"] * fill["price"] for fill in self.state["exit_fills"])
        result_usd = exit_value - entry_cost
        record = {
            "date_et": self.state["created_at_et"],
            "closed_at_et": self._now_et().isoformat(),
            "ticker": self.state["ticker"],
            "score_total": self.state["score_total"],
            "mode": "50%+50%" if self.state["strategy"] == "STAR" else "ORB",
            "execution": "PAPER",
            "result_pct": round(result_usd / entry_cost * 100, 4) if entry_cost else 0,
            "result_usd": round(result_usd, 2),
            "eur_per_usd": self.state["eur_per_usd"],
            "result_eur": round(result_usd * self.state["eur_per_usd"], 2),
            "capital_deployed_usd": round(entry_cost, 2),
            "entry_fills": self.state["entry_fills"],
            "exit_fills": self.state["exit_fills"],
        }
        self._append_trade(record)
        self.state["result"] = record
        self.state["stage"] = "COMPLETED"

    def _tick(self) -> None:
        with self.lock:
            if not self._is_active() or self.state["mode"] != "paper":
                return
            if not auto_trade_enabled():
                self.state["last_error"] = "AUTO_TRADE_ENABLED=false: órdenes automáticas y protección automatizada desactivadas."
                self._save_state()
                return
            if not self.recovery_checked or self.recovery_error:
                self.state["last_error"] = self.recovery_error or "Reconciliación Paper pendiente; worker pausado."
                self._save_state()
                return
            now = self._now_et()
            if now.date().isoformat() != self.state["session_date_et"]:
                self.state["stage"] = "EXPIRED"
                self.state["last_error"] = "La sesión terminó sin cerrar la ejecución. Revisa la posición Paper manualmente."
                self._save_state()
                return
            try:
                self._reconcile_pending_entry()
                self._refresh_orders()
                position = self._position()
                if (self.state["strategy"] == "STAR" and self.state["stage"] in {"WAIT_PREMARKET", "PREMARKET"}
                        and self.state["phase1"]["status"] == "PENDING"
                        and not self.state.get("entry_submission_pending")
                        and self._parse_et(CONFIG["execution"]["premarket_entry_time_et"]) <= now.time()
                        < self._parse_et(CONFIG["execution"]["regular_open_et"])):
                    try:
                        if not AUTOMATIC.state["enabled"]:
                            raise ValueError("Nuevas entradas automáticas desactivadas.")
                        current = self._now_et()
                        market = MARKET.snapshot(current)
                        indicators = _derive_indicators(AUTOMATIC._entry_indicators(current, market))
                        candidate = _eligible_results(indicators, market).get(self.state["ticker"])
                        if not candidate or candidate["state"] != "Operable" or candidate["score_total"] < CONFIG["execution"]["score_min_premarket"]:
                            raise ValueError("El activo no cumple los datos o la puntuación premarket.")
                    except (OSError, ValueError, RuntimeError) as error:
                        self.state["stage"] = "PREMARKET"
                        self.state["last_error"] = str(error)
                    else:
                        self._paper_phase1()
                if self.state["stage"] == "PREMARKET":
                    phase1_filled = any(order.get("phase") == "PHASE1" and order.get("seen_qty", 0) > 0 for order in self.state["entry_orders"])
                    pending = self.state.get("entry_submission_pending") or {}
                    phase1_filled = phase1_filled or bool(position and pending.get("phase") == "PHASE1")
                    if phase1_filled and now.time() < self._parse_et(CONFIG["execution"]["regular_open_et"]):
                        current_price = GATEWAY.latest_trade_price(self.state["ticker"])
                        asset = CONFIG["assets"][self.state["ticker"]]
                        threshold = self.state["average_entry_price"] * (1 + asset["sl_premarket"] / 100)
                        if current_price <= threshold and not self.state["virtual_stop_triggered"]:
                            quote = GATEWAY.latest_quote(self.state["ticker"])
                            quantity = float(position["qty"]) if position else 0.0
                            if quantity > 0 and quote["bid"] > 0:
                                offset = CONFIG["execution"]["premarket_exit_limit_offset_pct"]
                                limit_price = self._round_price(quote["bid"] * (1 - offset / 100))
                                client_order_id = f"md-{self.state['session_id'][:10]}-vstop"
                                order = GATEWAY.submit_limit_sell(self.state["ticker"], quantity, limit_price, client_order_id, True)
                                self.state["exit_orders"].append({"id": order["id"], "client_order_id": client_order_id, "seen_qty": 0, "seen_value": 0})
                                self.state["virtual_stop_triggered"] = True
                                self.state["stop_kind"] = "virtual"
                open_time = self._parse_et(CONFIG["execution"]["regular_open_et"])
                if not self.state["hard_exit_sent"] and not self.state["regular_open_processed"] and now.time() >= open_time:
                    self._cancel_pending_entry()
                    for exit_order in self.state["exit_orders"]:
                        if exit_order.get("status") not in {"filled", "canceled", "rejected", "expired"}:
                            GATEWAY.cancel_order(exit_order["id"])
                    self._refresh_orders()
                    position = self._position()
                    if position:
                        self._submit_stop(position, CONFIG["assets"][self.state["ticker"]]["sl_regular"])
                    self.state["regular_open_processed"] = True
                    self.state["stage"] = "WAIT_ORB" if position or self.state["strategy"] in {"STAR", "ORB"} else "COMPLETED"
                if not self.state["hard_exit_sent"] and self.state["regular_open_processed"] and not self.state["phase2_processed"] and now.time() >= self._parse_et(CONFIG["execution"]["orb_confirm_time_et"]):
                    if self.state.get("entry_submission_pending"):
                        self.state["phase2"].update({"status": "UNCONFIRMED_ENTRY", "allocation_pct": 0})
                        self.state["phase2_processed"] = True
                        self.state["last_error"] = "Compra pendiente de confirmación; nuevas entradas bloqueadas."
                    elif now.time() >= self._parse_et(CONFIG["execution"]["orb_entry_deadline_et"]):
                        self.state["phase2"].update({"status": "WINDOW_EXPIRED", "allocation_pct": 0})
                        self.state["phase2_processed"] = True
                        self.state["stage"] = "POSITION_OPEN" if position else "COMPLETED"
                        self.state["last_error"] = "La ventana ORB ha terminado a las 09:50 ET."
                    elif self.state["virtual_stop_triggered"]:
                        self.state["phase2"].update({"status": "SKIPPED_AFTER_VIRTUAL_STOP", "allocation_pct": 0})
                        self.state["phase2_processed"] = True
                    else:
                        try:
                            if not AUTOMATIC.state["enabled"]:
                                raise EntryVetoError("Nuevas entradas automáticas desactivadas.")
                            current = self._now_et()
                            market = MARKET.snapshot(current)
                            indicators = _derive_indicators(AUTOMATIC._entry_indicators(current, market))
                        except EntryVetoError as error:
                            self.state["phase2"].update({"status": "LIQUIDEZ", "allocation_pct": 0})
                            self.state["phase2_processed"] = True
                            self.state["stage"] = "POSITION_OPEN" if position else "COMPLETED"
                            self.state["last_error"] = str(error)
                        except (OSError, ValueError, RuntimeError) as error:
                            self.state["phase2"].update({"status": "WAITING_DATA", "allocation_pct": 0})
                            self.state["last_error"] = str(error)
                        else:
                            can_switch = not position and not self.state["entry_orders"]
                            tickers = list(CONFIG["assets"]) if can_switch else [self.state["ticker"]]
                            rejected = self.state.setdefault("orb_rejected", {})
                            assessment_error = None
                            try:
                                if not isinstance(rejected, dict):
                                    raise ValueError("Estado de descartes ORB inválido.")
                                candidates, waiting = _orb_candidates(indicators, market, rejected, tickers)
                            except (KeyError, TypeError, ValueError) as error:
                                assessment_error = str(error)
                                candidates, waiting = {}, []
                                logging.getLogger(__name__).error("Evaluación ORB bloqueada: %s", error)
                            self._save_state()
                            ticker = _recommend(candidates, indicators)
                            if ticker is None:
                                status = "EVALUATION_ERROR" if assessment_error else "WAITING_DATA" if waiting else "LIQUIDEZ"
                                self.state["phase2"].update({"status": status, "allocation_pct": 0})
                                self.state["last_error"] = assessment_error or ("Faltan datos ORB o el spread supera el límite." if waiting else "Ningún activo cumple los criterios ORB.")
                                if not waiting:
                                    self.state["phase2_processed"] = True
                                    self.state["stage"] = "POSITION_OPEN" if position else "COMPLETED"
                            else:
                                if ticker != self.state["ticker"]:
                                    self.state["ticker"] = ticker
                                    self.state["strategy"] = "ORB"
                                    self.state["mode_label"] = self._label("ORB")
                                    self.state["phase1"]["status"] = "NOT_REQUIRED"
                                self.state["score_total"] = candidates[ticker]["score_total"]
                                self.state["phase2"].update({
                                    key: candidates[ticker].get(key)
                                    for key in ("macro_score", "news_score", "total_score")
                                })
                                try:
                                    self._paper_phase2(self._now_et())
                                except EntryDataUnavailableError as error:
                                    self.state["phase2"]["status"] = "WAITING_DATA"
                                    self.state["last_error"] = str(error)
                                except EntryConditionError as error:
                                    rejected[ticker] = str(error)
                                    self.state["last_error"] = str(error)
                                    if not can_switch:
                                        self.state["phase2"]["status"] = "LIQUIDEZ"
                                        self.state["phase2_processed"] = True
                                        self.state["stage"] = "POSITION_OPEN" if position else "COMPLETED"
                                except EntryVetoError as error:
                                    self.state["phase2"]["status"] = "LIQUIDEZ"
                                    self.state["phase2_processed"] = True
                                    self.state["stage"] = "POSITION_OPEN" if position else "COMPLETED"
                                    self.state["last_error"] = str(error)
                                except (OSError, ValueError, RuntimeError, APIError, RequestException) as error:
                                    self.state["last_error"] = str(error)
                                    if not self.state.get("entry_submission_pending"):
                                        self.state["phase2"]["status"] = "ENTRY_ERROR"
                                        self.state["phase2_processed"] = True
                                        self.state["stage"] = "POSITION_OPEN" if position else "COMPLETED"
                                if can_switch and self.state["phase2"]["status"] in {"NO_CONFIRMATION", "LIQUIDEZ", "INSUFFICIENT_CAPITAL"} and self.state["phase2_processed"]:
                                    rejected[ticker] = "Los datos finales no cumplen los criterios ORB."
                                    self.state["phase2_processed"] = False
                                    self.state["stage"] = "WAIT_ORB"
                                    self._save_state()
                position = self._position()
                if position and self.state["regular_open_processed"] and not self.state["hard_exit_sent"]:
                    self._manage_trailing(position)
                self._refresh_orders()
                self._position()
                self._finalize_if_closed()
                self._save_state()
            except Exception as error:
                self.state["last_error"] = str(error)
                self._save_state()

    async def run(self) -> None:
        while True:
            await asyncio.to_thread(self._tick)
            await asyncio.sleep(CONFIG["execution"]["virtual_stop_poll_seconds"])

    def start_worker(self) -> None:
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run())

    async def stop_worker(self) -> None:
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass


EXECUTION = ExecutionManager()


class AutomaticManager:
    def __init__(self) -> None:
        self.state_path = STATE_ROOT / "automatic_state.json"
        self.indicators_path = STATE_ROOT / "auto_indicators.json"
        self.task: asyncio.Task[None] | None = None
        self.lock = threading.RLock()
        self.enabled = os.getenv("AUTO_ENABLED", "false").strip().lower() in {"1", "true", "yes"}
        self.url = os.getenv("AUTO_INDICATORS_URL", "").strip()
        stored = read_state(self.state_path, dict)
        if stored is None:
            stored = {}
        self.state = {
            "enabled": self.enabled,
            "capital_usd": _paper_budget(stored.get("capital_usd", os.getenv("AUTO_CAPITAL_USD", 30))),
            "eur_per_usd": float(stored.get("eur_per_usd", os.getenv("AUTO_EUR_PER_USD", 0.92))),
            "last_session": stored.get("last_session"),
            "last_entry_session": stored.get("last_entry_session"),
            "last_evaluation_at": stored.get("last_evaluation_at"),
            "last_status": stored.get("last_status", "Esperando activación"),
            "last_error": stored.get("last_error"),
            "last_scores": stored.get("last_scores"),
            "orb_evaluation_date": stored.get("orb_evaluation_date"),
            "orb_rejected": stored.get("orb_rejected", {}),
            "source": "auto_indicators.json",
        }

    def _save(self) -> None:
        with self.lock:
            self.state["capital_usd"] = _paper_budget(self.state["capital_usd"])
            temporary = self.state_path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(self.state, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, self.state_path)

    def snapshot(self) -> dict[str, Any]:
        return {
            **self.state,
            "paper_ready": GATEWAY.status()["configured"] and GATEWAY.is_paper,
            "auto_trade_enabled": auto_trade_enabled(),
        }

    def configure(self, request: AutomaticModeRequest) -> dict[str, Any]:
        with self.lock:
            with EXECUTION.lock:
                self.state["enabled"] = request.enabled
                if request.capital_usd is not None:
                    self.state["capital_usd"] = _paper_budget(request.capital_usd)
                if request.eur_per_usd is not None:
                    self.state["eur_per_usd"] = request.eur_per_usd
                self.state["last_status"] = "Armado" if request.enabled else "Nuevas entradas desactivadas"
                self.state["last_error"] = None
                self._save()
                if not request.enabled and auto_trade_enabled() and (EXECUTION.state or {}).get("mode") == "paper":
                    failures = []
                    for order in EXECUTION.state.get("entry_orders", []):
                        if order.get("status") in {"filled", "canceled", "rejected", "expired", "pending_cancel"}:
                            continue
                        try:
                            GATEWAY.cancel_order(order["id"])
                            order["status"] = "pending_cancel"
                        except (APIError, RequestException, OSError, RuntimeError) as error:
                            failures.append(f"{order['id']}: {error}")
                    EXECUTION._save_state()
                    if failures:
                        self.state["last_error"] = "Cancelación no confirmada: " + "; ".join(failures)
                        self._save()
                        raise HTTPException(status_code=502, detail=f"Entradas desactivadas, pero {self.state['last_error']}. Revisa Alpaca.")
        return self.snapshot()

    def _load_indicators(self) -> dict[str, Any]:
        payload: Any
        if self.url:
            request = urllib.request.Request(self.url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(request, timeout=15) as response:
                payload = json.loads(response.read().decode("utf-8"))
        else:
            payload = read_state(self.indicators_path, dict)
            if payload is None:
                raise FileNotFoundError(f"No existe {self.indicators_path}.")
        return self._validate_indicators(payload)

    def _validate_indicators(self, payload: Any, *, per_asset: bool = False) -> dict[str, Any]:
        if isinstance(payload, dict) and isinstance(payload.get("indicators"), dict):
            payload = payload["indicators"]
        if not isinstance(payload, dict):
            raise ValueError("La fuente automática debe contener un objeto JSON de indicadores.")

        required = FRED_INDICATOR_FIELDS if per_asset else FRED_INDICATOR_FIELDS | LIVE_INDICATOR_FIELDS
        missing = sorted(key for key in required if key not in payload)
        if missing:
            raise ValueError(f"Indicadores automáticos faltantes: {', '.join(missing[:12])}")
        incomplete = [key for key in required if payload.get(key) is None]
        if incomplete:
            raise ValueError(f"Indicadores automáticos incompletos: {', '.join(incomplete[:12])}")
        invalid = sorted(
            key for key in required
            if (not isinstance(payload[key], bool) if key == "uso_above_vwap" else
                isinstance(payload[key], bool) or not isinstance(payload[key], (int, float))
                or not math.isfinite(payload[key]))
        )
        invalid.extend(
            key for key, value in payload.items()
            if key not in required and isinstance(value, float) and not math.isfinite(value)
        )
        if invalid:
            raise ValueError(f"Indicadores automáticos inválidos: {', '.join(invalid)}")
        return payload

    def _read_local_payload(self, now: datetime) -> dict[str, Any]:
        payload = read_state(self.indicators_path, dict)
        if payload is None:
            raise FileNotFoundError(f"No existe {self.indicators_path}.")
        updated = payload.get("indicators_updated_at_et", payload.get("updated_at_et"))
        if not isinstance(updated, str):
            raise ValueError("Falta updated_at_et en auto_indicators.json.")
        try:
            updated_at = datetime.fromisoformat(updated.replace("Z", "+00:00"))
        except ValueError as error:
            raise ValueError("updated_at_et no es una fecha válida.") from error
        if updated_at.tzinfo is None or updated_at.astimezone(ZoneInfo("America/New_York")).date() != now.date():
            raise ValueError("auto_indicators.json no está actualizado a la sesión ET actual.")
        return payload

    def _entry_indicators(self, now: datetime, market: dict[str, Any] | None = None) -> dict[str, Any]:
        _require_entry_state()
        if not EXECUTION.recovery_checked or EXECUTION.recovery_error:
            raise ValueError(EXECUTION.recovery_error or "Reconciliación Paper pendiente; entradas bloqueadas.")
        payload = self._read_local_payload(now)
        if payload.get("veto_breaking_news") is True or self.state.get("breaking_veto") is True:
            raise EntryVetoError("Veto de noticias activo.")
        if payload.get("veto_breaking_news") is not False:
            raise ValueError("Estado del veto de noticias no disponible.")
        if payload.get("macro_complete") is False:
            raise ValueError("Estudio macro incompleto; mantener LIQUIDEZ.")
        report = COLLECTOR.report_result()
        try:
            report_at = datetime.fromisoformat(report["updated_at_et"].replace("Z", "+00:00"))
        except (KeyError, AttributeError, ValueError) as error:
            raise ValueError("Fecha del radar de noticias no disponible.") from error
        if report_at.tzinfo is None or report_at.astimezone(ZoneInfo("America/New_York")).date() != now.date():
            raise ValueError("El radar de noticias no está actualizado a la sesión ET actual.")
        if report.get("veto_breaking_news") is True:
            raise EntryVetoError("Veto de noticias activo.")
        if report.get("veto_breaking_news") is not False:
            raise ValueError("Estado del veto del radar no disponible.")
        rss_urls = CONFIG["macro_sources"]["rss_urls"]
        if report.get("alpaca_warning") and len(report.get("rss_warnings", [])) >= len(rss_urls):
            raise ValueError("No hay noticias Alpaca ni RSS oficiales disponibles.")
        market = market if market is not None else MARKET.snapshot(now)
        return self._validate_indicators(_with_live_indicators(payload, market), per_asset=True)

    def _tick(self, force: bool = False) -> None:
        with self.lock:
            self._tick_locked(force)

    def _tick_locked(self, force: bool = False) -> None:
        if not self.state["enabled"] and auto_trade_enabled():
            return
        now = EXECUTION._now_et()
        session = now.date().isoformat()
        if not auto_trade_enabled():
            self.state["last_status"] = "SIMULACIÓN"
            self.state["last_error"] = "AUTO_TRADE_ENABLED=false: órdenes automáticas desactivadas."
            try:
                market = MARKET.snapshot(now)
                payload = _with_live_indicators(self._read_local_payload(now), market)
                indicators = _derive_indicators(self._validate_indicators(payload))
                self.state["last_scores"] = {
                    ticker: calculate_asset(ticker, indicators)["score_total"]
                    for ticker in CONFIG["assets"]
                }
                self.state["last_evaluation_at"] = now.isoformat()
                for ticker, score in self.state["last_scores"].items():
                    logging.getLogger("uvicorn.error").info("Evaluación simulada %s: %s total=%s motivo=%s",
                        ticker, _orb_conditions(market["symbols"][ticker]), score, self.state["last_error"])
            except (OSError, ValueError, RuntimeError) as error:
                self.state["last_scores"] = None
                self.state["last_error"] += f" Evaluación no disponible: {error}"
            self._save()
            return
        if self.state.get("last_entry_session") == session:
            if EXECUTION._is_active():
                self.state["last_status"] = "Ejecución activa; esperando o supervisando posición"
            else:
                self.state["last_status"] = "LIQUIDEZ"
                self.state["last_error"] = "Ya se evaluó o intentó una entrada automática en esta sesión."
            self._save()
            return
        evaluation = EXECUTION._parse_et(CONFIG["execution"]["premarket_entry_time_et"])
        if not force and now.time() < evaluation:
            return
        if now.time() >= EXECUTION._parse_et(CONFIG["execution"]["orb_entry_deadline_et"]):
            self.state["last_status"] = "LIQUIDEZ"
            self.state["last_error"] = "La ventana para iniciar una ejecución ha terminado."
            self._save()
            return
        connection = GATEWAY.status()
        if not connection["configured"] or not connection["paper"]:
            self.state["last_status"] = "Bloqueado"
            self.state["last_error"] = "Alpaca Paper no está autenticado."
            self._save()
            return
        try:
            if not GATEWAY.is_trading_day(now.date()):
                self.state["last_session"] = session
                self.state["last_status"] = "No bursátil"
                self._save()
                return
            market: dict[str, Any] = {}
            try:
                market = MARKET.snapshot(now)
                indicators = _derive_indicators(self._entry_indicators(now, market))
            except EntryVetoError as error:
                _log_market_block(market, str(error))
                if now.time() >= EXECUTION._parse_et(CONFIG["execution"]["orb_confirm_time_et"]):
                    self.state["last_entry_session"] = session
                self.state["last_status"] = "LIQUIDEZ"
                self.state["last_error"] = str(error)
                self._save()
                return
            except (OSError, ValueError, json.JSONDecodeError, RuntimeError) as error:
                _log_market_block(market, str(error))
                self.state["last_status"] = "LIQUIDEZ"
                self.state["last_error"] = str(error)
                self._save()
                return
            rejected: dict[str, str] = {}
            waiting: list[str] = []
            if now.time() >= EXECUTION._parse_et(CONFIG["execution"]["orb_confirm_time_et"]):
                if self.state.get("orb_evaluation_date") != session:
                    self.state["orb_evaluation_date"] = session
                    self.state["orb_rejected"] = {}
                rejected = self.state["orb_rejected"]
                results, waiting = _orb_candidates(indicators, market, rejected, list(CONFIG["assets"]))
            else:
                results = _eligible_results(indicators, market)
                for name, result in results.items():
                    logging.getLogger("uvicorn.error").info(
                        "Evaluación premarket %s: %s requisitos=%s",
                        name, _orb_conditions(market["symbols"][name]),
                        _entry_requirements(name, result, market["symbols"][name], False, now),
                    )
            ticker = _recommend(results, indicators)
            if not ticker:
                for name, result in results.items():
                    logging.getLogger("uvicorn.error").info(
                        "Entrada bloqueada %s: %s requisitos=%s", name,
                        _orb_conditions(market["symbols"][name]),
                        _entry_requirements(name, result, market["symbols"][name], False, now),
                    )
            self.state["last_session"] = session
            self.state["last_evaluation_at"] = now.isoformat()
            if not ticker:
                self.state["last_status"] = "LIQUIDEZ"
                self.state["last_error"] = "Faltan datos ORB o el spread supera el límite." if waiting else "No hay activos con datos y condiciones operables."
                if now.time() >= EXECUTION._parse_et(CONFIG["execution"]["orb_confirm_time_et"]) and not waiting:
                    self.state["last_entry_session"] = session
                self._save()
                return
            score = results[ticker]["score_total"]
            capital_usd = _paper_budget(self.state["capital_usd"])
            request = ExecutionStartRequest(
                ticker=ticker,
                score_total=score,
                capital_usd=capital_usd,
                eur_per_usd=float(self.state["eur_per_usd"]),
                indicators=indicators,
                mode="paper",
                veto=results[ticker]["state"] == "En Veto",
                confirmed=True,
            )
            if EXECUTION._is_active():
                self.state["last_status"] = "Ejecución activa; supervisando posición"
            else:
                if not MARKET.eligible(ticker, EXECUTION._now_et()):
                    self.state["last_status"] = "LIQUIDEZ"
                    self.state["last_error"] = "Precio o spread de Alpaca no verificable o fuera de límite."
                    self._save()
                    return
                self.state["last_entry_session"] = session
                self._save()
                result = EXECUTION.start(request, market=market, orb_rejected=rejected)
                if not result.get("started"):
                    self.state["last_entry_session"] = None
                self.state["last_status"] = "Ejecución iniciada" if result.get("started") else result.get("reason", "No iniciado")
            self.state["last_error"] = None
        except Exception as error:
            self.state["last_status"] = "Error"
            self.state["last_error"] = str(error)
        self._save()

    def run_now(self) -> dict[str, Any]:
        self._tick(force=True)
        return self.snapshot()

    async def run(self) -> None:
        calendar_day = None
        market_close = None
        previous_day = None
        next_calendar_attempt = 0.0
        loop = asyncio.get_running_loop()
        while True:
            started = loop.time()
            now = EXECUTION._now_et()
            if now.weekday() < 5 and time(8, 28) <= now.time() < time(15, 52):
                if calendar_day != now.date() and loop.time() >= next_calendar_attempt:
                    try:
                        market_close = await asyncio.to_thread(GATEWAY.market_close_et, now.date())
                        previous_day = await asyncio.to_thread(GATEWAY.previous_trading_day, now.date()) if market_close else None
                        calendar_day = now.date()
                    except Exception as error:
                        next_calendar_attempt = loop.time() + 60
                        logging.getLogger(__name__).error("Calendario del Nivel 2 no disponible: %s", error)
                        self.state["last_status"] = "LIQUIDEZ"
                        self.state["last_error"] = f"Calendario de mercado no disponible: {error}"
                        MARKET.pause(self.state["last_error"])
                if calendar_day == now.date() and market_close is not None and now < market_close - timedelta(minutes=8):
                    try:
                        await MARKET.refresh(now, previous_day)
                        finished = EXECUTION._now_et()
                        if finished.date() == now.date() and finished.time() < time(15, 52) and finished < market_close - timedelta(minutes=8):
                            await asyncio.to_thread(self._tick)
                        else:
                            MARKET.pause("Fuera de la sesión operativa.")
                    except Exception as error:
                        logging.getLogger(__name__).exception("Error del bucle de mercado")
                        self.state["last_status"] = "LIQUIDEZ"
                        self.state["last_error"] = f"Error del bucle de mercado: {error}"
                        MARKET.pause(self.state["last_error"])
                elif calendar_day == now.date():
                    self.state["last_status"] = "LIQUIDEZ"
                    self.state["last_error"] = "Mercado cerrado o fuera de la sesión operativa."
                    MARKET.pause(self.state["last_error"])
            else:
                MARKET.pause("Fuera de la sesión operativa.")
            await asyncio.sleep(max(0.0, 4 - (loop.time() - started)))

    def start_worker(self) -> None:
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run())

    async def stop_worker(self) -> None:
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass

        MARKET.pause("Bucle de mercado detenido.")


AUTOMATIC = AutomaticManager()


def collector_delay(now: datetime, last_attempt: datetime | None) -> float:
    now = now.astimezone(ZoneInfo("America/New_York"))
    start = now.replace(hour=8, minute=28, second=0, microsecond=0)
    end = now.replace(hour=8, minute=35, second=0, microsecond=0)
    in_window = start <= now < end
    if last_attempt is None or (in_window and last_attempt < start):
        return 0
    interval = 30 if in_window else 300
    delay = max(0.0, interval - (now.timestamp() - last_attempt.timestamp()))
    next_boundary = start if now < start else end if in_window else start + timedelta(days=1)
    return min(delay, max(0.0, next_boundary.timestamp() - now.timestamp()))


class IndicatorCollector:
    def __init__(self, report: MacroDailyReport) -> None:
        self.report = report
        self.task: asyncio.Task[None] | None = None
        self.stop_event: asyncio.Event | None = None
        self.cycle_lock = asyncio.Lock()
        self.calendar_date: date | None = None
        self.market_close: datetime | None = None
        self.state: dict[str, Any] = {
            "active": False, "last_read_at": None, "rss_new": None,
            "rss_warnings": [], "alpaca_new": None, "alpaca_warning": None, "error": None,
            "sources_ok": [], "sources_failed": [],
        }
        self.last_report: dict[str, Any] | None = None

    def snapshot(self) -> dict[str, Any]:
        return dict(self.state)

    def report_result(self) -> dict[str, Any]:
        if not self.state["active"] or self.last_report is None:
            raise RuntimeError(self.state["error"] or "Recolector todavía sin lectura válida.")
        return self.last_report

    def _collect(self) -> dict[str, Any]:
        result = self.report.run_radar()
        json.loads(self.report.output_path.read_text(encoding="utf-8"))
        with AUTOMATIC.lock:
            AUTOMATIC.state["breaking_veto"] = result["veto_breaking_news"]
            AUTOMATIC._save()
        return result

    @staticmethod
    def _now_et() -> datetime:
        return datetime.now(ZoneInfo("America/New_York"))

    def _market_close_et(self, day: date) -> datetime | None:
        return self.report.gateway.market_close_et(day)

    async def _wait(self, delay: float) -> None:
        try:
            await asyncio.wait_for(self.stop_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass

    async def run(self) -> None:
        last_attempt = None
        while not self.stop_event.is_set():
            now = self._now_et()
            if now.weekday() >= 5 or now.time() < time(8, 28):
                self.state = {**self.state, "active": False}
                await self._wait(60)
                continue
            if self.calendar_date != now.date():
                try:
                    self.market_close = await asyncio.to_thread(self._market_close_et, now.date())
                    self.calendar_date = now.date()
                except Exception as error:
                    logging.getLogger(__name__).error("No se pudo verificar el calendario del radar: %s", error)
                    self.state = {**self.state, "active": False, "error": f"Calendario no disponible: {error}"}
                    await self._wait(60)
                    continue
            if self.market_close is None or now >= self.market_close - timedelta(minutes=8):
                self.state = {**self.state, "active": False}
                await self._wait(60)
                continue
            delay = radar_delay(now, last_attempt)
            if delay > 0:
                await self._wait(delay)
                continue
            last_attempt = now
            try:
                async with self.cycle_lock:
                    result = await asyncio.to_thread(self._collect)
                self.last_report = result
                self.state = {
                    "active": True, "last_read_at": datetime.now(timezone.utc).isoformat(),
                    "rss_new": result["rss_new"], "rss_warnings": result["rss_warnings"],
                    "alpaca_new": result["alpaca_new"],
                    "alpaca_warning": result["alpaca_warning"], "error": None,
                    "sources_ok": result["sources_ok"], "sources_failed": result["sources_failed"],
                }
            except Exception as error:
                logging.getLogger(__name__).exception("Error en el recolector de indicadores")
                self.state = {**self.state, "active": False, "error": str(error)}

    def start(self) -> None:
        if self.task is None or self.task.done():
            self.stop_event = asyncio.Event()
            self.task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        if self.task and self.stop_event:
            self.stop_event.set()
            await self.task
            self.state = {**self.state, "active": False}


COLLECTOR = IndicatorCollector(MacroDailyReport(ROOT, GATEWAY, CONFIG, state_root=STATE_ROOT))


class DailyAutopilot:
    def __init__(self) -> None:
        self.state_path = STATE_ROOT / "daily_state.json"
        self.task: asyncio.Task[None] | None = None
        self.lock = threading.RLock()
        self.stop_event: asyncio.Event | None = None
        self.last_news_check = None
        self.last_sondeo_check = None

    def _read_state(self) -> dict[str, Any]:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(state, dict):
            raise ValueError("daily_state.json debe contener un objeto JSON.")
        return state

    def _write_state(self, state: dict[str, Any]) -> None:
        temporary = self.state_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, self.state_path)

    def snapshot(self) -> dict[str, Any]:
        now = EXECUTION._now_et()
        state = self._read_state()
        if state.get("date") != now.date().isoformat():
            state = {"date": now.date().isoformat(), "status": "ESPERANDO 07:45 ET", "tasks": {}, "next_task": "07:45 ET escaneo diario", "hard_exit_done": False}
        state["market_time_et"] = now.isoformat()
        state["market_time_madrid"] = now.astimezone(ZoneInfo("Europe/Madrid")).isoformat()
        state["auto_trade_enabled"] = auto_trade_enabled()
        state["simulated_scores"] = AUTOMATIC.state.get("last_scores")
        return state

    def _set(self, status: str, task: str, result: Any = None, next_task: str | None = None) -> dict[str, Any]:
        with self.lock:
            now = EXECUTION._now_et()
            state = self._read_state()
            if state.get("date") != now.date().isoformat():
                state = {"date": now.date().isoformat(), "status": status, "tasks": {}, "next_task": next_task, "hard_exit_done": False}
            state["status"] = status
            state["tasks"] = state.get("tasks", {})
            state["tasks"][task] = {"at": now.isoformat(), "result": result}
            if next_task:
                state["next_task"] = next_task
            self._write_state(state)
            return state

    def _guard(self, task: str) -> bool:
        state = self._read_state()
        return task not in state.get("tasks", {})

    def daily_study_reserved(self, now: datetime) -> bool:
        with self.lock:
            state = self._read_state()
            return state.get("date") == now.date().isoformat() and bool(state.get("daily_study_done"))

    def reserve_daily_study(self, now: datetime) -> bool:
        with self.lock:
            state = self._read_state()
            if state.get("date") != now.date().isoformat():
                state = {"date": now.date().isoformat(), "status": "ESPERANDO 07:45 ET", "tasks": {}, "next_task": "07:45 ET escaneo diario", "hard_exit_done": False}
            if state.get("daily_study_done"):
                return False
            state.update({"daily_study_done": True, "daily_study_at_et": now.isoformat(), "daily_study_status": "running"})
            self._write_state(state)
            return True

    def recover_interrupted_daily_study(self) -> None:
        with self.lock:
            state = self._read_state()
            changed = False
            if state.get("daily_study_done") and state.get("daily_study_status") == "running":
                state["daily_study_status"] = "error"
                state["daily_study_error"] = "Estudio interrumpido al cerrar el servidor."
                changed = True
            if state.get("manual_study_status") == "running":
                state["manual_study_status"] = "error"
                state["manual_study_error"] = "Estudio interrumpido al cerrar el servidor."
                changed = True
            if changed:
                self._write_state(state)

    def finish_daily_study(self, now: datetime, status: str, error: str | None) -> None:
        with self.lock:
            state = self._read_state()
            if state.get("date") != now.date().isoformat():
                logging.getLogger(__name__).error("El estudio diario terminó después de cambiar la sesión ET.")
                return
            state["daily_study_status"] = status
            state["daily_study_error"] = error
            self._write_state(state)

    def start_manual_study(self, now: datetime) -> None:
        with self.lock:
            state = self._read_state()
            if state.get("date") != now.date().isoformat():
                state = {"date": now.date().isoformat(), "status": "ESPERANDO 07:45 ET", "tasks": {}, "next_task": "07:45 ET escaneo diario", "hard_exit_done": False}
            state.update({"manual_study_at_et": now.isoformat(), "manual_study_status": "running", "manual_study_error": None})
            self._write_state(state)

    def finish_manual_study(self, now: datetime, status: str, error: str | None) -> None:
        with self.lock:
            state = self._read_state()
            if state.get("date") != now.date().isoformat():
                logging.getLogger(__name__).error("El estudio manual terminó después de cambiar la sesión ET.")
                return
            state["manual_study_status"] = status
            state["manual_study_error"] = error
            self._write_state(state)

    def start(self) -> None:
        if self.task is None or self.task.done():
            self.stop_event = asyncio.Event()
            self.task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        if self.task and self.stop_event:
            self.stop_event.set()
            await self.task

    async def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                await asyncio.to_thread(self._tick)
            except Exception as error:
                self._set("ERROR AUTOPILOT", "error", str(error), "Reintentando en 5 segundos")
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass

    def _tick(self) -> None:
        with self.lock:
            self._tick_locked()

    def _tick_locked(self) -> None:
        now = EXECUTION._now_et()
        if now.weekday() >= 5:
            self._set("FIN DE SEMANA", "weekend", "Mercados cerrados", "Próximo día hábil")
            return
        state = self._read_state()
        if state.get("date") != now.date().isoformat():
            state = {"date": now.date().isoformat(), "status": "ESPERANDO 07:45 ET", "tasks": {}, "next_task": "07:45 ET escaneo diario", "hard_exit_done": False}
            self._write_state(state)

        if EXECUTION._parse_et("08:28:00") <= now.time() <= EXECUTION._parse_et("08:35:00"):
            sondeo_key = now.strftime("%H:%M")
            last = self.last_sondeo_check
            if last is None or (now.timestamp() - last) >= 30:
                self.last_sondeo_check = now.timestamp()
                try:
                    report = COLLECTOR.report_result()
                    self._set("VIGILANDO PRE-MARKET", "sondeo_" + sondeo_key, report, "08:32 ET fase pre-market")
                except Exception as error:
                    self._set("ERROR SONDEO", "sondeo_" + sondeo_key, str(error), "Reintentando en 30 segundos")

        if now.time() >= EXECUTION._parse_et("08:32:00") and self._guard("08_32_phase1"):
            try:
                AUTOMATIC._tick(force=True)
                self._set(AUTOMATIC.state["last_status"], "08_32_phase1", AUTOMATIC.state["last_error"], "09:30 ET transición regular")
            except Exception as error:
                self._set("ERROR 08:32", "08_32_phase1", str(error), "09:30 ET transición regular")

        if EXECUTION._parse_et("08:32:00") <= now.time() <= EXECUTION._parse_et("15:52:00"):
            last = self.last_news_check
            if last is None or (now.timestamp() - last) >= 60:
                self.last_news_check = now.timestamp()
                try:
                    report = COLLECTOR.report_result()
                    self._set("RADAR NOTICIAS ACTIVO", "news_radar", report, "09:45 ET ORB")
                except Exception as error:
                    self._set("ERROR RADAR", "news_radar", str(error), "Reintentando en 60 segundos")

        if now.time() >= EXECUTION._parse_et("09:30:00") and self._guard("09_30_regular"):
            self._set("TRANSICIÓN MERCADO REGULAR", "09_30_regular", "stop virtual desactivado por worker", "09:45 ET ORB")

        if now.time() >= EXECUTION._parse_et("09:45:01") and self._guard("09_45_orb"):
            self._set("OPERANDO ORB", "09_45_orb", "fase ORB evaluada por worker", "15:52 ET cierre obligatorio")

        close_et = None
        if GATEWAY.is_paper and GATEWAY.api_key and GATEWAY.secret_key:
            close_et = GATEWAY.market_close_et(now.date())
        hard_exit_at = close_et - timedelta(minutes=8) if close_et is not None else None
        if hard_exit_at is not None and now >= hard_exit_at:
            state = self._read_state()
            if not state.get("hard_exit_done"):
                try:
                    if not auto_trade_enabled():
                        self._set("SIMULACIÓN", "close_simulated", "Cierre no enviado: AUTO_TRADE_ENABLED=false.", "Próximo día hábil")
                        return
                    with EXECUTION.lock:
                        GATEWAY.close_all_positions(cancel_orders=True)
                        if EXECUTION._is_active() and EXECUTION.state["mode"] == "paper":
                            EXECUTION.state["hard_exit_sent"] = True
                            EXECUTION.state["stage"] = "EXIT_PENDING"
                            EXECUTION._save_state()
                    execution = EXECUTION.snapshot().get("active") or {}
                    log_path = STATE_ROOT / "trades_log.json"
                    try:
                        records = json.loads(log_path.read_text(encoding="utf-8"))
                    except (FileNotFoundError, json.JSONDecodeError):
                        records = []
                    records.append({
                        "date_et": now.date().isoformat(),
                        "closed_at_et": now.isoformat(),
                        "ticker": execution.get("ticker"),
                        "score_total": execution.get("score_total"),
                        "mode": "50%+50%" if execution.get("strategy") == "STAR" else ("ORB" if execution.get("strategy") else None),
                        "execution": "PAPER",
                        "result_pct": None,
                        "result_usd": None,
                        "result_eur": None,
                        "note": "Cierre diario automático; P&L pendiente de reconciliar fills.",
                    })
                    log_temporary = log_path.with_suffix(".json.tmp")
                    log_temporary.write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")
                    os.replace(log_temporary, log_path)
                    state["hard_exit_done"] = True
                    state["status"] = "CERRADO"
                    state["next_task"] = "Próximo día hábil"
                    state.setdefault("tasks", {})["15_52_close"] = {"at": now.isoformat(), "result": "posiciones cerradas y órdenes canceladas"}
                    self._write_state(state)
                except Exception as error:
                    self._set("ERROR CIERRE 15:52", "15_52_close", str(error), "Reintentando cierre")


AUTOPILOT = DailyAutopilot()
SCHEDULER = AutoScheduler(ROOT, GATEWAY, AUTOPILOT, COLLECTOR, state_root=STATE_ROOT)


def _compare(value: Any, condition: dict[str, Any]) -> bool:
    if value is None:
        return False
    op = condition["op"]
    if op == "all":
        return all(_compare(value, item) for item in condition["conditions"])
    if op == "any":
        return any(_compare(value, item) for item in condition["conditions"])
    if op == "truthy":
        return bool(value)
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return False
    if op == "gte":
        return numeric >= condition["value"]
    if op == "lte":
        return numeric <= condition["value"]
    if op == "gt":
        return numeric > condition["value"]
    if op == "lt":
        return numeric < condition["value"]
    if op == "between":
        return condition["min"] <= numeric <= condition["max"]
    raise ValueError(f"Operador de comparación no reconocido: {op}")


def _rule_matches(rule: dict[str, Any], indicators: dict[str, Any]) -> bool:
    return _condition_matches(rule["condition"], indicators, rule["field"])


def _condition_matches(
    condition: dict[str, Any], indicators: dict[str, Any], default_field: str | None = None
) -> bool:
    op = condition["op"]
    if op == "all":
        return all(_condition_matches(item, indicators, default_field) for item in condition["conditions"])
    if op == "any":
        return any(_condition_matches(item, indicators, default_field) for item in condition["conditions"])
    field = condition.get("field", default_field)
    comparison = {key: value for key, value in condition.items() if key != "field"}
    return _compare(indicators.get(field), comparison)


def _derive_indicators(indicators: dict[str, Any]) -> dict[str, Any]:
    derived = dict(indicators)
    for target, (actual_key, consensus_key) in CONFIG.get("derived_differences", {}).items():
        actual = indicators.get(actual_key)
        consensus = indicators.get(consensus_key)
        if actual is not None and consensus is not None:
            actual_number, consensus_number = float(actual), float(consensus)
            if not math.isfinite(actual_number) or not math.isfinite(consensus_number):
                raise ValueError(f"Datos no válidos para calcular {target}.")
            derived[target] = float(Decimal(str(actual_number)) - Decimal(str(consensus_number)))
        else:
            derived[target] = None
    return derived


def _microstructure(asset: dict[str, Any], indicators: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    checks: list[dict[str, Any]] = []
    failures: list[str] = []
    optional_fields = {"us10y_micro_bps", "us10y_change_bps", "us30y_change_bps", "wti_change_pct"}
    for rule in asset.get("microstructure", []):
        check = {key: value for key, value in rule.items() if key not in {"field", "label", "kind"}}
        if indicators.get(rule["field"]) is None and rule["field"] in optional_fields:
            checks.append({"label": rule["label"], "passed": None, "veto": False})
            continue
        matched = _compare(indicators.get(rule["field"]), check)
        is_veto = rule.get("kind") == "veto" and matched
        passed = not matched if rule.get("kind") == "veto" else matched
        checks.append({"label": rule["label"], "passed": passed, "veto": is_veto})
        if not passed:
            failures.append(rule["label"])
    return checks, failures


def calculate_asset(ticker: str, indicators: dict[str, Any]) -> dict[str, Any]:
    asset = CONFIG["assets"][ticker]
    totals = {"macro": 0}
    matched_rules: list[dict[str, Any]] = []
    for rule in CONFIG["experimental_score_rules"][ticker]:
        if _rule_matches(rule, indicators):
            totals[rule["block"]] += rule["points"]
            matched_rules.append({"block": rule["block"], "label": rule["label"], "points": rule["points"]})

    caps = CONFIG["meta"]["block_caps"]
    capped = {
        block: min(points, caps[block])
        for block, points in totals.items()
    }
    news_score = indicators.get(f"{ticker.lower()}_news_score")
    if (not isinstance(news_score, int) or isinstance(news_score, bool)
            or not 0 <= news_score <= NEWS_MAX_POINTS):
        news_score = NEWS_NEUTRAL_POINTS
    macro_score = capped["macro"]
    score = macro_score + news_score
    vetoes = [rule["label"] for rule in asset.get("veto_rules", []) if _rule_matches(rule, indicators)]
    def condition_fields(condition: dict[str, Any], default: str) -> set[str]:
        if condition["op"] in {"all", "any"}:
            return set().union(*(condition_fields(item, default) for item in condition["conditions"]))
        return {condition.get("field", default)}

    unverified_vetoes = [
        rule["label"] for rule in asset.get("veto_rules", [])
        if any(indicators.get(field) is None for field in condition_fields(rule["condition"], rule["field"]))
    ]
    checks, failures = _microstructure(asset, indicators)
    vetoes.extend(check["label"] for check in checks if check["veto"])
    conflict = bool(indicators.get("macro_us_favorable")) and bool(indicators.get("macro_us_adverse"))
    if vetoes:
        score = -100
        state = "En Veto"
    elif conflict:
        score = 0
        state = "Liquidez"
    else:
        state = "Operable" if score >= CONFIG["meta"]["score_threshold"] and not failures else "Liquidez"
        return {
            "ticker": ticker,
            "name": asset["name"],
            "priority": asset["priority"],
            "score_total": score,
            "macro_score": macro_score, "news_score": news_score, "total_score": score,
            "scores": capped,
            "raw_scores": totals,
            "state": state,
            "vetoes": [],
            "unverified_vetoes": unverified_vetoes,
            "conflict": False,
            "matched_rules": matched_rules,
            "microstructure": checks,
            "microstructure_failures": failures,
            "position": {key: asset[key] for key in ("expected_return", "initial_stop_pct", "breakeven_trigger_pct", "trailing_start_pct", "trailing_initial_stop_pct", "trailing_step_trigger_pct", "trailing_step_raise_pct", "limit_buffer_pct")},
        }

    return {
        "ticker": ticker,
        "name": asset["name"],
        "priority": asset["priority"],
        "score_total": score,
        "macro_score": macro_score, "news_score": news_score, "total_score": score,
        "scores": capped,
        "raw_scores": totals,
        "state": state,
        "vetoes": vetoes,
        "unverified_vetoes": unverified_vetoes,
        "conflict": conflict,
        "matched_rules": matched_rules,
        "microstructure": checks,
        "microstructure_failures": failures,
        "position": {key: asset[key] for key in ("expected_return", "initial_stop_pct", "breakeven_trigger_pct", "trailing_start_pct", "trailing_initial_stop_pct", "trailing_step_trigger_pct", "trailing_step_raise_pct", "limit_buffer_pct")},
    }


def _recommend(results: dict[str, dict[str, Any]], indicators: dict[str, Any]) -> str | None:
    operable = [result for result in results.values() if result["state"] == "Operable"]
    if not operable:
        return None
    eligible = {result["ticker"]: result for result in operable}
    if "QLD" in eligible and "TLT" in eligible:
        refuge = any(_compare(indicators.get(rule["field"]), rule) for rule in CONFIG["decision"]["refuge_tlt_conditions"])
        if refuge:
            return "TLT"
    return min(operable, key=lambda result: result["priority"])["ticker"]


@app.get("/")
def home() -> FileResponse:
    return FileResponse(STATIC_PATH / "index.html")


@app.get("/api/config")
def get_config() -> dict[str, Any]:
    return CONFIG


NEWS_SYMBOLS = ["QQQ", "QLD", "USO", "KRE", "TLT", "AAPL", "NVDA", "TSMC"]


def _news_report(news: list[dict[str, Any]]) -> dict[str, Any]:
    positive = ("beats", "strong", "raises", "cut", "cuts", "stimulus", "surge", "rally", "optimistic", "growth", "declines oil", "lower rates", "rate cut")
    negative = ("miss", "weak", "tariff", "war", "attack", "downgrade", "crisis", "bankruptcy", "recession", "surge in", "higher rates", "rate hike", "inflation")
    ticker_aliases = {"QLD": ("QQQ", "QLD", "nasdaq", "technology", "tech"), "USO": ("USO", "oil", "crude", "WTI", "OPEC"), "KRE": ("KRE", "regional bank", "banks", "bank"), "TLT": ("TLT", "treasury", "yield", "bond")}
    articles_by_ticker: dict[str, list[dict[str, Any]]] = {ticker: [] for ticker in ticker_aliases}
    for article in news:
        text = f"{article.get('headline', '')} {article.get('summary', '')}".lower()
        for ticker, aliases in ticker_aliases.items():
            if any(alias.lower() in text for alias in aliases) or any(symbol.upper() in [str(s).upper() for s in article.get("symbols", [])] for symbol in aliases):
                articles_by_ticker[ticker].append(article)

    ticker_reports = {}
    for ticker, articles in articles_by_ticker.items():
        positive_count = 0
        negative_count = 0
        evidence = []
        for article in articles[:8]:
            text = f"{article.get('headline', '')} {article.get('summary', '')}".lower()
            positive_count += sum(1 for term in positive if term in text)
            negative_count += sum(1 for term in negative if term in text)
            evidence.append({
                "headline": article.get("headline", ""),
                "source": article.get("source", ""),
                "created_at": article.get("created_at", ""),
                "url": article.get("url", ""),
            })
        if positive_count > negative_count:
            tone = "Positivo"
        elif negative_count > positive_count:
            tone = "Negativo"
        else:
            tone = "Neutral"
        ticker_reports[ticker] = {"tone": tone, "article_count": len(articles), "positive_signals": positive_count, "negative_signals": negative_count, "evidence": evidence}

    combined = " ".join(f"{article.get('headline', '')} {article.get('summary', '')}" for article in news).lower()
    suggestions = {
        "china_stimulus": bool(re.search(r"china.{0,40}(stimulus|pbo[cC]|rrr|lpr)|stimulus.{0,40}china", combined)),
        "new_us_china_tariff": bool(re.search(r"(us|united states).{0,50}china.{0,30}tariff|china.{0,50}(tariff|trade war)", combined)),
        "taiwan_geopolitical_veto": bool(re.search(r"taiwan.{0,50}(tension|military|blockade|strait)|strait.{0,50}taiwan", combined)),
        "chip_tariff_or_bis_block": bool(re.search(r"chip.{0,40}(tariff|ban|restriction)|bis.{0,30}(restriction|ban)", combined)),
    }
    return {
        "generated_at": datetime.now(ZoneInfo("Europe/Madrid")).isoformat(),
        "article_count": len(news),
        "tickers": ticker_reports,
        "suggested_qualitative_flags": suggestions,
        "disclaimer": "Informe heurístico basado en titulares/resúmenes. No sustituye cifras oficiales ni debe activar operaciones automáticamente.",
    }


@app.get("/api/news-report")
def news_report() -> dict[str, Any]:
    connection = GATEWAY.status()
    if not connection.get("configured") or not connection.get("paper"):
        raise HTTPException(status_code=503, detail="Credenciales Alpaca Paper necesarias para consultar noticias.")
    try:
        news = GATEWAY.get_news(NEWS_SYMBOLS, limit=50)
        return _news_report(news)
    except Exception as error:
        raise HTTPException(status_code=502, detail=f"No se pudo generar el informe de noticias: {error}") from error


@app.get("/api/live-analysis")
def live_analysis() -> dict[str, Any]:
    now = EXECUTION._now_et()
    market = MARKET.snapshot(now)
    display_market = MARKET.snapshot(now, display=True)
    response = {
        "source": "auto_indicators.json + Alpaca",
        "updated_at": now.astimezone(ZoneInfo("Europe/Madrid")).isoformat(),
        "market": display_market,
        "quotes": display_market["symbols"],
    }
    try:
        payload = AUTOMATIC._read_local_payload(now)
        allow_indicative = MARKET.gateway.data_feed == "iex"
        live_payload = _with_live_indicators(payload, market, indicative=allow_indicative)
        live_indicators = live_payload.get("indicators", live_payload)
        if not isinstance(live_indicators, dict):
            raise ValueError("Los indicadores deben ser un objeto JSON.")
        indicators = _derive_indicators(live_indicators)
        results: dict[str, dict[str, Any]] = {}
        unavailable: dict[str, list[str]] = {}
        score_expires_at: dict[str, str] = {}
        for ticker in CONFIG["experimental_score_rules"]:
            invalid = _missing_score_fields(ticker, indicators)
            if invalid:
                unavailable[ticker] = invalid
                continue
            item = market["symbols"][ticker]
            indicative = allow_indicative and item["last_price"] is None and _indicative_midpoint(item) is not None
            try:
                timestamps = [
                    datetime.fromisoformat(value.replace("Z", "+00:00"))
                    for value in (market["updated_at_et"], item["quote_at"] if indicative else item["trade_at"])
                ]
                if any(value.tzinfo is None for value in timestamps):
                    raise ValueError("Fecha sin zona horaria.")
                expires = min(
                    timestamps[0] + timedelta(seconds=MAX_DATA_AGE_SECONDS),
                    timestamps[1] + timedelta(seconds=MAX_DATA_AGE_SECONDS if indicative else MAX_ENTRY_PRICE_AGE_SECONDS),
                )
                if expires <= now:
                    raise ValueError("Datos de mercado caducados.")
            except (TypeError, ValueError, AttributeError):
                unavailable[ticker] = ["fecha de mercado no disponible o caducada"]
                continue
            results[ticker] = calculate_asset(ticker, indicators)
            results[ticker]["score_indicative"] = indicative
            if indicative:
                results[ticker]["score_price"] = _indicative_midpoint(item)
            score_expires_at[ticker] = expires.isoformat()
        _market_results(results, market)
        blocked_reason = None
        selected = None
        orb_rejected: dict[str, str] = {}
        try:
            entry_indicators = _derive_indicators(AUTOMATIC._entry_indicators(now, market))
            if (EXECUTION._parse_et(CONFIG["execution"]["orb_confirm_time_et"]) <= now.time()
                    < EXECUTION._parse_et(CONFIG["execution"]["orb_entry_deadline_et"])):
                with AUTOMATIC.lock:
                    session_used = AUTOMATIC.state.get("last_entry_session") == now.date().isoformat()
                    if AUTOMATIC.state.get("orb_evaluation_date") == now.date().isoformat():
                        orb_rejected.update(AUTOMATIC.state.get("orb_rejected", {}))
                with EXECUTION.lock:
                    execution = dict(EXECUTION.state or {})
                    active = EXECUTION._is_active() and execution.get("session_date_et") == now.date().isoformat()
                tickers = list(CONFIG["assets"])
                if active:
                    orb_rejected.update(execution.get("orb_rejected", {}))
                    if execution.get("entry_orders") or execution.get("position_qty") or execution.get("entry_submission_pending"):
                        tickers = [execution["ticker"]]
                entry_results, _ = _orb_candidates(entry_indicators, market, orb_rejected, tickers)
                if (active and execution.get("phase2_processed")) or (not active and session_used):
                    entry_results = {}
            else:
                entry_results = _eligible_results(entry_indicators, market)
            selected = _recommend(entry_results, entry_indicators)
            if selected is None:
                blocked_reason = "No hay activos con datos y condiciones operables."
        except (OSError, ValueError, RuntimeError) as error:
            blocked_reason = str(error)
        news_veto: bool | None = None
        try:
            report = COLLECTOR.report_result()
            flags = (payload.get("veto_breaking_news"), report.get("veto_breaking_news"))
            if True in flags or AUTOMATIC.state.get("breaking_veto") is True:
                news_veto = True
            elif flags == (False, False):
                news_veto = False
        except (AttributeError, OSError, ValueError, RuntimeError):
            pass
        for ticker, result in results.items():
            result["requirements"] = _entry_requirements(
                ticker, result, market["symbols"][ticker], news_veto, now)
            news = (payload.get("news_scores") or {}).get(ticker, {})
            result["news_headlines"] = {key: news.get(key) for key in ("positive", "negative")}
        if blocked_reason:
            for result in results.values():
                if result["state"] != "En Veto":
                    result["state"] = "Liquidez"
        for ticker in orb_rejected:
            if ticker in results and results[ticker]["state"] != "En Veto":
                results[ticker]["state"] = "Liquidez"
        return {
            **response,
            "ok": True,
            "assets": results,
            "recommended": selected,
            "recommendation_label": selected or "Liquidez",
            "blocked_reason": blocked_reason,
            "unavailable": unavailable,
            "orb_rejected": orb_rejected,
            "score_expires_at_et": score_expires_at,
            "indicator_observation_dates": payload.get("indicator_observation_dates", {}),
        }
    except (OSError, ValueError, RuntimeError) as error:
        return {
            **response,
            "ok": False,
            "assets": {},
            "recommended": None,
            "recommendation_label": "Liquidez",
            "error": str(error),
        }


@app.get("/api/account/summary")
def account_summary() -> dict[str, Any]:
    connection = GATEWAY.status()
    if not connection["configured"] or not connection["paper"]:
        return SIMULATED_ACCOUNT.summary()
    try:
        return GATEWAY.account_summary()
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(status_code=502, detail=f"No se pudieron leer los datos de cuenta: {error}") from error


@app.post("/api/account/simulated-deposit")
def simulated_deposit(request: SimulatedDepositRequest) -> dict[str, Any]:
    if not request.confirmed:
        raise HTTPException(status_code=400, detail="Confirma el aumento de saldo simulado.")
    connection = GATEWAY.status()
    if connection["configured"] and connection["paper"]:
        raise HTTPException(
            status_code=409,
            detail="Este botón solo modifica el saldo local de Simulación. El balance Paper se gestiona desde Alpaca.",
        )
    return SIMULATED_ACCOUNT.deposit(request.amount_usd)


@app.get("/api/autopilot")
def autopilot_status() -> dict[str, Any]:
    return AUTOPILOT.snapshot()


@app.get("/api/charts")
def market_charts() -> dict[str, Any]:
    try:
        return CHARTS.snapshot(EXECUTION._now_et())
    except Exception as error:
        logging.getLogger("uvicorn.error").warning("Gráficas no disponibles: %s", error)
        return {"ok": False, "error": str(error)}


@app.get("/api/collector")
def collector_status() -> dict[str, Any]:
    return COLLECTOR.snapshot()


@app.get("/api/automatic")
def automatic_status() -> dict[str, Any]:
    return AUTOMATIC.snapshot()


@app.post("/api/automatic")
def automatic_configure(request: AutomaticModeRequest) -> dict[str, Any]:
    if not request.confirmed:
        raise HTTPException(status_code=400, detail="Confirma el cambio de modo automático.")
    return AUTOMATIC.configure(request)


@app.post("/api/macro-study/run-now", status_code=202)
async def macro_study_run_now() -> dict[str, str]:
    try:
        await SCHEDULER.start_manual()
    except RuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"status": "running"}


@app.post("/api/automatic/run-now")
def automatic_run_now() -> dict[str, Any]:
    if not GATEWAY.status()["configured"] or not GATEWAY.is_paper:
        raise HTTPException(status_code=503, detail="La prueba automática inmediata requiere Alpaca Paper autenticado.")
    if GATEWAY.has_open_positions():
        raise HTTPException(status_code=409, detail="Hay posiciones abiertas; no se inicia una nueva evaluación automática.")
    return AUTOMATIC.run_now()


@app.get("/api/execution")
def execution_status() -> dict[str, Any]:
    return EXECUTION.snapshot()


@app.post("/api/execution/start")
async def start_execution(request: ExecutionStartRequest) -> dict[str, Any]:
    if request.mode == "paper":
        try:
            trading_day = await asyncio.to_thread(GATEWAY.is_trading_day, EXECUTION._now_et().date())
        except RuntimeError as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        except Exception as error:
            raise HTTPException(status_code=503, detail=f"No se pudo validar el calendario Alpaca: {error}") from error
        if not trading_day:
            raise HTTPException(status_code=409, detail="Alpaca no indica una sesión de mercado para hoy.")
    result = await asyncio.to_thread(EXECUTION.start, request)
    if result.get("started"):
        EXECUTION.start_worker()
    return result


@app.post("/api/execution/simulate/phase1")
def simulate_phase1(request: SimulatePhaseOneRequest) -> dict[str, Any]:
    return EXECUTION.simulate_phase1(request)


@app.post("/api/execution/simulate/phase2")
def simulate_phase2(request: SimulatePhaseTwoRequest) -> dict[str, Any]:
    return EXECUTION.simulate_phase2(request)


@app.post("/api/execution/simulate/close")
def finish_simulation(request: FinishSimulationRequest) -> dict[str, Any]:
    return EXECUTION.finish_simulation(request)


@app.post("/api/execution/simulate/cancel")
def cancel_simulation() -> dict[str, Any]:
    return EXECUTION.cancel_simulation()


@app.get("/api/tracker")
def tracker() -> dict[str, Any]:
    snapshot = EXECUTION.snapshot()
    return {"trades": snapshot["trades"], "metrics": snapshot["metrics"]}


@app.get("/api/status")
def status() -> dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    return {
        "ok": True,
        "utc": now_utc.isoformat(),
        "market_time": now_utc.astimezone(ZoneInfo("America/New_York")).isoformat(),
        "local_time": now_utc.astimezone(ZoneInfo("Europe/Madrid")).isoformat(),
        "connection": GATEWAY.status(),
        "trading_mode": "Paper" if GATEWAY.status()["configured"] and GATEWAY.is_paper else "Simulación",
        "live_orders_enabled": CONFIG["safety"]["live_orders_enabled"],
        "execution": EXECUTION.snapshot(),
    }


@app.post("/api/calculate")
def calculate(request: CalculateRequest) -> dict[str, Any]:
    indicators = _derive_indicators(request.indicators)
    results = {ticker: calculate_asset(ticker, indicators) for ticker in CONFIG["assets"]}
    selected = _recommend(results, indicators)
    return {
        "assets": results,
        "recommended": selected,
        "recommendation_label": selected or "Liquidez",
        "evaluation_time": CONFIG["meta"]["fomc_evaluation"] if request.fomc_mode else CONFIG["meta"]["standard_evaluation"],
        "fomc_mode": request.fomc_mode,
    }


def _preview(request: PreviewRequest) -> dict[str, Any]:
    ticker = request.ticker.upper()
    if ticker not in CONFIG["assets"]:
        raise HTTPException(status_code=400, detail="Ticker no configurado")
    asset = CONFIG["assets"][ticker]
    risk_budget = Decimal(str(request.account_capital_usd)) * Decimal(str(request.risk_pct)) / Decimal(100)
    per_share_risk = Decimal(str(request.entry_price)) * Decimal(str(abs(asset["initial_stop_pct"]))) / Decimal(100)
    calculated_shares = _floor_fractional_quantity(risk_budget / per_share_risk)
    shares = min(_floor_fractional_quantity(request.quantity), calculated_shares) if request.quantity is not None else calculated_shares
    limit_price = round(request.entry_price * (1 + asset["limit_buffer_pct"] / 100), 2)
    position_value = shares * Decimal(str(limit_price))
    return {
        "ticker": ticker,
        "side": "buy",
        "shares": float(shares),
        "entry_price": request.entry_price,
        "limit_price": limit_price,
        "risk_budget_usd": round(float(risk_budget), 2),
        "estimated_max_loss_usd": round(float(shares * per_share_risk), 2),
        "position_value_usd": round(float(position_value), 2),
        "stop_loss_pct": asset["initial_stop_pct"],
        "mode": "Paper" if GATEWAY.is_paper else "Simulación",
        "requires_confirmation": True,
        "paper_ready": GATEWAY.status()["configured"],
    }


@app.post("/api/order/preview")
def order_preview(request: PreviewRequest) -> dict[str, Any]:
    return _preview(request)


@app.post("/api/order/submit")
def order_submit(request: OrderRequest) -> dict[str, Any]:
    if not request.confirmed:
        raise HTTPException(status_code=400, detail="Se requiere confirmación explícita")
    raise HTTPException(status_code=409, detail="Las compras deben pasar por /api/execution/start y el motor de fases con stop-loss.")


@app.post("/api/positions/close-all")
def close_all(request: CloseAllRequest) -> dict[str, Any]:
    if not request.confirmed:
        raise HTTPException(status_code=400, detail="Se requiere confirmación explícita")
    try:
        return GATEWAY.close_all_positions()
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
