from __future__ import annotations

import asyncio
import json
import math
import os
import threading
import uuid
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.alpaca_client import AlpacaGateway

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config_macro.json"
STATIC_PATH = ROOT / "app" / "static"
CONFIG: dict[str, Any] = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
GATEWAY = AlpacaGateway(CONFIG)

app = FastAPI(title="Macro Desk | Alpaca", version="1.0.0")
app.mount("/static", StaticFiles(directory=STATIC_PATH), name="static")


class CalculateRequest(BaseModel):
    indicators: dict[str, Any] = Field(default_factory=dict)
    fomc_mode: bool = False


class PreviewRequest(BaseModel):
    ticker: str
    account_capital_usd: float = Field(gt=0)
    risk_pct: float = Field(gt=0, le=100)
    entry_price: float = Field(gt=0)
    quantity: int | None = Field(default=None, ge=1)


class OrderRequest(PreviewRequest):
    confirmed: bool = False


class CloseAllRequest(BaseModel):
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
    or_high: float = Field(gt=0)
    vwap: float = Field(gt=0)


class FinishSimulationRequest(BaseModel):
    result_pct: float
    eur_per_usd: float = Field(gt=0)


class ExecutionManager:
    TERMINAL_STAGES = {"LIQUIDEZ", "COMPLETED", "CANCELLED", "EXPIRED", "FAILED"}

    def __init__(self, state_path: Path | None = None, log_path: Path | None = None) -> None:
        self.state_path = state_path or ROOT / "paper_execution.json"
        self.log_path = log_path or ROOT / "trades_log.json"
        self.lock = threading.RLock()
        self.state = self._read_json(self.state_path, None)
        self.task: asyncio.Task[None] | None = None

    @staticmethod
    def _read_json(path: Path, default: Any) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return default

    @staticmethod
    def _write_json(path: Path, payload: Any) -> None:
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)

    @staticmethod
    def _now_et() -> datetime:
        return datetime.now(ZoneInfo("America/New_York"))

    @staticmethod
    def _parse_et(value: str) -> time:
        return time.fromisoformat(value)

    @staticmethod
    def _round_price(price: float) -> float:
        return round(price, 2 if price >= 1 else 4)

    @staticmethod
    def _label(strategy: str) -> str:
        return "MODO ESTRELLA 50%+50% (08:32 ET → 09:45 ET)" if strategy == "STAR" else "MODO ORB (100% a las 09:45 ET)"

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
                "market_time_et": now.isoformat(),
                "local_time_madrid": now.astimezone(ZoneInfo("Europe/Madrid")).isoformat(),
                "trades": self._records()[-50:][::-1],
                "metrics": self._metrics(),
            }

    def start(self, request: ExecutionStartRequest) -> dict[str, Any]:
        ticker = request.ticker.upper()
        if ticker not in CONFIG["assets"]:
            raise HTTPException(status_code=400, detail="Ticker no configurado")
        verified_score = request.score_total
        veto_detected = request.veto
        if request.mode == "paper":
            if request.indicators is None:
                raise HTTPException(status_code=400, detail="Paper requiere indicadores para recalcular score y vetos en backend.")
            indicators = _derive_indicators(request.indicators)
            results = {asset: calculate_asset(asset, indicators) for asset in CONFIG["assets"]}
            candidate = results[ticker]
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
        orb_time = self._parse_et(rules["orb_confirm_time_et"])
        if request.mode == "paper":
            if now.weekday() > 4:
                raise HTTPException(status_code=409, detail="Hoy no es una sesión bursátil.")
            if now.time() >= orb_time:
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
                "position_qty": 0,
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
            passed = request.price > request.or_high and request.price > request.vwap
            phase2 = {"status": "CONFIRMED" if passed else "NO_CONFIRMATION", "or_high": request.or_high, "vwap": request.vwap, "price": request.price}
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
                    "qty": int(float(stop_leg["qty"])),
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
            self.state["position_qty"] = int(position["qty"])
            self.state["average_entry_price"] = position["avg_entry_price"]
            capital = float(self.state.get("capital_usd") or 0)
            if capital > 0:
                self.state["position_fraction"] = min(
                    1.0, self.state["position_qty"] * self.state["average_entry_price"] / capital
                )
        else:
            self.state["position_qty"] = 0
            self.state["position_fraction"] = 0.0
        return position

    def _submit_buy(
        self, allocation: float, price: float, phase: str, extended_hours: bool, native_stop_pct: float | None = None
    ) -> bool:
        notional = self.state["capital_usd"] * allocation
        quantity = math.floor(notional / price)
        if quantity < 1:
            self.state["last_error"] = "La asignación no alcanza para una acción entera a precio límite."
            return False
        client_order_id = f"md-{self.state['session_id'][:10]}-{phase.lower()}"
        native_stop_price = self._round_price(price * (1 + native_stop_pct / 100)) if native_stop_pct is not None else None
        order = GATEWAY.submit_limit_buy(
            self.state["ticker"], quantity, self._round_price(price), client_order_id, extended_hours, native_stop_price
        )
        self.state["entry_orders"].append({"id": order["id"], "client_order_id": client_order_id, "phase": phase, "seen_qty": 0, "seen_value": 0, "legs": order.get("legs", [])})
        self.state["last_order_notional_usd"] = round(quantity * price, 2)
        return True

    def _submit_stop(self, position: dict[str, float], stop_pct: float) -> None:
        quantity = int(position["qty"])
        if quantity < 1:
            return
        stop_price = self._round_price(position["avg_entry_price"] * (1 + stop_pct / 100))
        active_stops = [
            order for order in self.state.get("stop_orders", [])
            if order.get("status") not in {"held", "filled", "canceled", "rejected", "expired"}
        ]
        self.state["stop_orders"] = active_stops
        covered_qty = sum(int(order.get("qty", 0)) for order in active_stops)
        for current in active_stops:
            if current.get("stop_price") == stop_price:
                continue
            try:
                order = GATEWAY.replace_native_stop(current["id"], int(current["qty"]), stop_price)
                current.update({"id": order["id"], "stop_price": stop_price, "status": order["status"].lower().split(".")[-1]})
            except Exception as error:
                self.state["last_error"] = f"No se pudo actualizar el stop nativo: {error}"
                return
        missing_qty = max(0, quantity - covered_qty)
        if missing_qty:
            client_order_id = f"md-{self.state['session_id'][:10]}-stop"
            order = GATEWAY.submit_native_stop(self.state["ticker"], missing_qty, stop_price, client_order_id)
            current = {
                "id": order["id"], "client_order_id": client_order_id, "qty": missing_qty,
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
        quote = GATEWAY.latest_quote(self.state["ticker"])
        bid, ask = quote["bid"], quote["ask"]
        if ask <= 0 or bid <= 0 or ask < bid:
            self.state["last_error"] = "Cotización premarket inválida."
            return
        spread_pct = (ask - bid) / ask * 100
        self.state["phase1"]["spread_pct"] = round(spread_pct, 5)
        if spread_pct > CONFIG["execution"]["max_spread_pct"]:
            self.state["phase1"]["status"] = "SKIPPED_SPREAD"
            self.state["stage"] = "WAIT_ORB"
            return
        if not self._submit_buy(CONFIG["execution"]["premarket_allocation"], ask, "PHASE1", True):
            self.state["phase1"]["status"] = "INSUFFICIENT_CAPITAL"
            self.state["stage"] = "WAIT_ORB"
            return
        self.state["phase1"]["status"] = "ORDER_SENT"
        self.state["stage"] = "PREMARKET"

    def _cancel_pending_entry(self) -> None:
        for order in self.state["entry_orders"]:
            if order.get("status") not in {"filled", "canceled", "rejected", "expired"}:
                GATEWAY.cancel_order(order["id"])

    def _paper_phase2(self, now: datetime) -> None:
        phase1_orders = [order for order in self.state["entry_orders"] if order.get("phase") == "PHASE1"]
        if any(order.get("status") not in {"filled", "canceled", "rejected", "expired"} for order in phase1_orders):
            self.state["phase2"].update({"status": "SKIPPED_ENTRY_CANCEL_PENDING", "allocation_pct": 0})
            self.state["phase2_processed"] = True
            self.state["stage"] = "POSITION_OPEN" if self.state["position_qty"] else "COMPLETED"
            return
        bars = GATEWAY.opening_range_bars(self.state["ticker"], now.date())
        if not bars:
            self.state["phase2"].update({"status": "NO_ORB_DATA", "allocation_pct": 0})
            self.state["phase2_processed"] = True
            self.state["stage"] = "POSITION_OPEN" if self.state["position_qty"] else "COMPLETED"
            return
        or_high = max(bar["high"] for bar in bars)
        volume = sum(bar["volume"] for bar in bars)
        vwap = sum(bar["vwap"] * bar["volume"] for bar in bars) / volume if volume else 0
        price = GATEWAY.latest_trade_price(self.state["ticker"])
        self.state["phase2"].update({"or_high": or_high, "vwap": vwap, "price": price})
        confirmed = price > or_high and price > vwap
        if not confirmed:
            self.state["phase2"].update({"status": "NO_CONFIRMATION", "allocation_pct": 0})
            self.state["phase2_processed"] = True
            self.state["stage"] = "POSITION_OPEN" if self.state["position_qty"] else "COMPLETED"
            return
        phase1_filled = any(order.get("phase") == "PHASE1" and order.get("seen_qty", 0) > 0 for order in self.state["entry_orders"])
        allocation = CONFIG["execution"]["orb_allocation"] if self.state["strategy"] == "STAR" and phase1_filled else 1.0
        if allocation < 1:
            allocation = min(allocation, max(0.0, 1.0 - self.state["position_fraction"]))
        quote = GATEWAY.latest_quote(self.state["ticker"])
        if quote["ask"] <= 0:
            raise RuntimeError("No hay Ask válido para la orden ORB.")
        current_position = self._position()
        native_stop_pct = None if current_position else CONFIG["assets"][self.state["ticker"]]["sl_regular"]
        submitted = self._submit_buy(allocation, quote["ask"], "PHASE2", False, native_stop_pct)
        phase2_status = "ORDER_SENT" if submitted else "INSUFFICIENT_CAPITAL"
        self.state["phase2"].update({"status": phase2_status, "allocation_pct": round(allocation * 100) if submitted else 0})
        self.state["phase2_processed"] = True
        self.state["stage"] = "POSITION_OPEN"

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
        if not position or int(position["qty"]) < 1:
            self._finalize_if_closed()
            return
        for stop_order in self.state.get("stop_orders", []):
            try:
                GATEWAY.cancel_order(stop_order["id"])
            except Exception:
                pass
        client_order_id = f"md-{self.state['session_id'][:10]}-hardexit"
        order = GATEWAY.submit_market_sell(self.state["ticker"], int(position["qty"]), client_order_id)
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
            now = self._now_et()
            if now.date().isoformat() != self.state["session_date_et"]:
                self.state["stage"] = "EXPIRED"
                self.state["last_error"] = "La sesión terminó sin cerrar la ejecución. Revisa la posición Paper manualmente."
                self._save_state()
                return
            try:
                self._refresh_orders()
                position = self._position()
                if self.state["strategy"] == "STAR" and self.state["stage"] in {"WAIT_PREMARKET", "PREMARKET"} and self.state["phase1"]["status"] == "PENDING" and now.time() >= self._parse_et(CONFIG["execution"]["premarket_entry_time_et"]):
                    self._paper_phase1()
                if self.state["stage"] == "PREMARKET":
                    phase1_filled = any(order.get("phase") == "PHASE1" and order.get("seen_qty", 0) > 0 for order in self.state["entry_orders"])
                    if phase1_filled and now.time() < self._parse_et(CONFIG["execution"]["regular_open_et"]):
                        current_price = GATEWAY.latest_trade_price(self.state["ticker"])
                        asset = CONFIG["assets"][self.state["ticker"]]
                        threshold = self.state["average_entry_price"] * (1 + asset["sl_premarket"] / 100)
                        if current_price <= threshold and not self.state["virtual_stop_triggered"]:
                            quote = GATEWAY.latest_quote(self.state["ticker"])
                            quantity = int(position["qty"]) if position else 0
                            if quantity > 0 and quote["bid"] > 0:
                                offset = CONFIG["execution"]["premarket_exit_limit_offset_pct"]
                                limit_price = self._round_price(quote["bid"] * (1 - offset / 100))
                                client_order_id = f"md-{self.state['session_id'][:10]}-vstop"
                                order = GATEWAY.submit_limit_sell(self.state["ticker"], quantity, limit_price, client_order_id, True)
                                self.state["exit_orders"].append({"id": order["id"], "client_order_id": client_order_id, "seen_qty": 0, "seen_value": 0})
                                self.state["virtual_stop_triggered"] = True
                                self.state["stop_kind"] = "virtual"
                open_time = self._parse_et(CONFIG["execution"]["regular_open_et"])
                if not self.state["regular_open_processed"] and now.time() >= open_time:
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
                if self.state["regular_open_processed"] and not self.state["phase2_processed"] and now.time() >= self._parse_et(CONFIG["execution"]["orb_confirm_time_et"]):
                    if self.state["virtual_stop_triggered"]:
                        self.state["phase2"].update({"status": "SKIPPED_AFTER_VIRTUAL_STOP", "allocation_pct": 0})
                        self.state["phase2_processed"] = True
                    else:
                        self._paper_phase2(now)
                position = self._position()
                if position and self.state["regular_open_processed"] and not self.state["hard_exit_sent"]:
                    self._manage_trailing(position)
                if now.time() >= self._parse_et(CONFIG["execution"]["hard_exit_et"]) and not self.state["hard_exit_sent"]:
                    self._hard_exit()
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
            derived[target] = float(actual) - float(consensus)
    return derived


def _microstructure(asset: dict[str, Any], indicators: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    checks: list[dict[str, Any]] = []
    failures: list[str] = []
    for rule in asset.get("microstructure", []):
        check = {key: value for key, value in rule.items() if key not in {"field", "label", "kind"}}
        matched = _compare(indicators.get(rule["field"]), check)
        is_veto = rule.get("kind") == "veto" and matched
        passed = not matched if rule.get("kind") == "veto" else matched
        checks.append({"label": rule["label"], "passed": passed, "veto": is_veto})
        if not passed:
            failures.append(rule["label"])
    return checks, failures


def calculate_asset(ticker: str, indicators: dict[str, Any]) -> dict[str, Any]:
    asset = CONFIG["assets"][ticker]
    totals = {"us": 0, "partners": 0, "context": 0}
    matched_rules: list[dict[str, Any]] = []
    for rule in asset.get("score_rules", []):
        if _rule_matches(rule, indicators):
            totals[rule["block"]] += rule["points"]
            matched_rules.append({"block": rule["block"], "label": rule["label"], "points": rule["points"]})

    caps = CONFIG["meta"]["block_caps"]
    capped = {
        block: min(points, caps[block])
        for block, points in totals.items()
    }
    score = sum(capped.values())
    vetoes = [rule["label"] for rule in asset.get("veto_rules", []) if _rule_matches(rule, indicators)]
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
            "scores": capped,
            "raw_scores": totals,
            "state": state,
            "vetoes": [],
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
        "scores": capped,
        "raw_scores": totals,
        "state": state,
        "vetoes": vetoes,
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


@app.get("/api/account/summary")
def account_summary() -> dict[str, Any]:
    try:
        return GATEWAY.account_summary()
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(status_code=502, detail=f"No se pudieron leer los datos de cuenta: {error}") from error


@app.on_event("startup")
async def start_execution_worker() -> None:
    EXECUTION.start_worker()


@app.on_event("shutdown")
async def stop_execution_worker() -> None:
    await EXECUTION.stop_worker()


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
    now_utc = datetime.now(ZoneInfo("UTC"))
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
    risk_budget = request.account_capital_usd * request.risk_pct / 100
    per_share_risk = request.entry_price * abs(asset["initial_stop_pct"]) / 100
    calculated_shares = math.floor(risk_budget / per_share_risk)
    shares = min(request.quantity, calculated_shares) if request.quantity is not None else calculated_shares
    limit_price = round(request.entry_price * (1 + asset["limit_buffer_pct"] / 100), 2)
    return {
        "ticker": ticker,
        "side": "buy",
        "shares": shares,
        "entry_price": request.entry_price,
        "limit_price": limit_price,
        "risk_budget_usd": round(risk_budget, 2),
        "estimated_max_loss_usd": round(shares * per_share_risk, 2),
        "position_value_usd": round(shares * limit_price, 2),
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
