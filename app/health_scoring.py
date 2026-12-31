from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any


HEALTH_PRIORITY = ("LLY", "ABBV", "MRK", "UNH", "JNJ")

# These predicates must be derived from independently verified, current sources.
SCORE_RULES: dict[str, dict[str, float]] = {
    "financial": {"revenue_and_eps_growth": 6, "fcf_positive_and_growing": 4.5, "leverage_below_2_5": 4.5},
    "valuation": {"pe_below_historical_mean": 3.75, "ev_ebitda_below_peers": 3.75},
    "environment": {"patent_risk_low": 3, "pipeline_favorable": 2.25, "competitive_position_strong": 2.25},
    "market_context": {
        "spy_positive": 3, "qqq_positive": 3, "us10y_nonrising": 3,
        "vix_nonrising": 3, "economic_calendar_clear": 3,
    },
    "relative_strength": {"outperforms_spy": 17.5, "outperforms_xlv": 17.5},
    "liquidity": {"rvol_at_least_one": 5, "rvol_at_least_1_5": 5, "rvol_at_least_2": 5, "spread_ok": 5},
}
HARD_GATES = ("bars_15m_valid", "trend_15m_bullish", "price_above_vwap", "spread_ok", "market_data_fresh")
MANDATORY = HARD_GATES


def _positive_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if math.isfinite(result) and result > 0 else None


def evaluate_health(evidence: Mapping[str, object], pe: Mapping[str, Any] | None) -> dict[str, Any]:
    """Score verified predicates; incomplete or malformed evidence never permits an entry."""
    data = dict(evidence)
    current = _positive_number(pe.get("current")) if pe is not None else None
    average = _positive_number(pe.get("historical_mean")) if pe is not None else None
    data["pe_below_historical_mean"] = current <= average if current is not None and average is not None else None

    required = {key for rules in SCORE_RULES.values() for key in rules} | set(HARD_GATES) | {"veto"}
    missing = sorted(key for key in required if not isinstance(data.get(key), bool))
    hard_gates = {key: data.get(key) if isinstance(data.get(key), bool) else None for key in HARD_GATES}
    veto = data.get("veto") if isinstance(data.get("veto"), bool) else None
    rvol_keys = ("rvol_at_least_one", "rvol_at_least_1_5", "rvol_at_least_2")
    if all(isinstance(data.get(key), bool) for key in rvol_keys):
        if (data[rvol_keys[2]] and not data[rvol_keys[1]]) or (data[rvol_keys[1]] and not data[rvol_keys[0]]):
            raise ValueError("Los tramos de RVOL son contradictorios.")
    if veto is True:
        return {"fase1_score": None, "fase2_score": None, "score_total": 0,
                "veto": True, "eligible": False, "reason": "veto", "missing": missing, "hard_gates": hard_gates}
    if missing:
        return {"fase1_score": None, "fase2_score": None, "score_total": None,
                "veto": veto, "eligible": None, "reason": "datos insuficientes", "missing": missing,
                "hard_gates": hard_gates}

    scores = {
        category: sum(weight for key, weight in rules.items() if data[key] is True)
        for category, rules in SCORE_RULES.items()
    }
    fase1 = sum(scores[key] for key in ("financial", "valuation", "environment"))
    fase2 = sum(scores[key] for key in ("market_context", "relative_strength", "liquidity"))
    total = fase1 + fase2
    failures = [key for key in HARD_GATES if data[key] is not True]
    if total < 60:
        failures.append("score_insuficiente")
    return {"fase1_score": fase1, "fase2_score": fase2, "score_total": total,
            "veto": False, "eligible": not failures, "reason": ", ".join(failures) or "elegible",
            "missing": [], "hard_gates": hard_gates, "breakdown": scores}


def select_health(evaluations: Mapping[str, Mapping[str, Any]]) -> dict[str, str | None]:
    """Rank complete eligible assessments; priority breaks ties only."""
    candidates: list[tuple[str, float]] = []
    for ticker in HEALTH_PRIORITY:
        result = evaluations.get(ticker)
        if not isinstance(result, Mapping) or (result.get("eligible") is not True and result.get("eligible") is not False):
            return {"status": "blocked", "ticker": None, "reason": f"{ticker}: evaluación incompleta"}
        score = result.get("score_total")
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            return {"status": "blocked", "ticker": None, "reason": f"{ticker}: puntuación no verificable"}
        try:
            score = float(score)
        except OverflowError:
            return {"status": "blocked", "ticker": None, "reason": f"{ticker}: puntuación no verificable"}
        veto = result.get("veto")
        missing = result.get("missing")
        hard_gates = result.get("hard_gates")
        if (not math.isfinite(score) or not 0 <= score <= 100
                or (veto is not True and veto is not False)
                or (veto is True and (score != 0 or result["eligible"] is True))
                or missing != []
                or not isinstance(hard_gates, Mapping)
                or any(not isinstance(hard_gates.get(key), bool) for key in HARD_GATES)):
            return {"status": "blocked", "ticker": None, "reason": f"{ticker}: evaluación contradictoria o incompleta"}
        eligible = veto is False and score >= 60 and all(hard_gates[key] for key in HARD_GATES)
        if result["eligible"] is not eligible:
            return {"status": "blocked", "ticker": None, "reason": f"{ticker}: evaluación contradictoria o incompleta"}
        if eligible:
            candidates.append((ticker, score))
    if candidates:
        ticker, _ = max(candidates, key=lambda candidate: candidate[1])
        return {"status": "selected", "ticker": ticker, "reason": None}
    return {"status": "etf_fallback", "ticker": None, "reason": None}
