from __future__ import annotations

import json
import math
from datetime import datetime
from pathlib import Path
from typing import Any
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
    preview = _preview(request)
    if preview["shares"] < 1:
        raise HTTPException(status_code=400, detail="El riesgo seleccionado no permite comprar una acción")
    try:
        order = GATEWAY.submit_limit_buy(preview["ticker"], preview["shares"], preview["limit_price"])
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    return {"submitted": True, "preview": preview, "order": order}


@app.post("/api/positions/close-all")
def close_all(request: CloseAllRequest) -> dict[str, Any]:
    if not request.confirmed:
        raise HTTPException(status_code=400, detail="Se requiere confirmación explícita")
    try:
        return GATEWAY.close_all_positions()
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
