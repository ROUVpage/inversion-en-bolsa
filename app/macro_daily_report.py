from __future__ import annotations

import json
import logging
import math
import os
import re
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from app.news_sentiment import news_scores, published_date_et
from app.state_directory import read_state

load_dotenv()


ET_ZONE = ZoneInfo("America/New_York")
FRED_SERIES = (
    "FEDFUNDS", "DGS10", "CPIAUCSL", "PCEPI", "PAYEMS", "UNRATE", "BAMLH0A0HYM2",
    "CES0500000003", "RSAFS", "GDPC1", "ICSA", "DCOILWTICO",
)
FRED_INDICATOR_FIELDS = {
    "cpi_pce_actual_pp", "nfp_actual_k", "unemployment_change_pp", "ahe_actual_pp",
    "retail_actual_pct", "gdp_actual_pct", "hy_spread_change_bps", "claims_actual_k",
}
LIVE_INDICATOR_FIELDS = {"qld_change_pct", "kre_change_pct", "uso_spread_pct", "uso_above_vwap"}


class _FredLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if "api.stlouisfed.org/fred/series/observations" in message:
            record.msg = re.sub(r"(api_key=)[^&\s\"']+", r"\1[REDACTED]", message)
            record.args = ()
        return True


logging.getLogger("httpx").addFilter(_FredLogFilter())


def required_indicator_fields(config: dict[str, Any]) -> set[str]:
    required: set[str] = set()
    for pair in config.get("derived_differences", {}).values():
        required.update(pair)

    def collect(condition: dict[str, Any]) -> None:
        if "field" in condition:
            required.add(condition["field"])
        for item in condition.get("conditions", []):
            collect(item)

    for asset in config.get("assets", {}).values():
        for rule in asset.get("score_rules", []) + asset.get("veto_rules", []):
            required.add(rule["field"])
            collect(rule["condition"])
        for rule in asset.get("microstructure", []):
            required.add(rule["field"])
    for rules in config.get("experimental_score_rules", {}).values():
        for rule in rules:
            required.add(rule["field"])
            collect(rule["condition"])
    return required - set(config.get("derived_differences", {}))


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _fred_indicators(fred: dict[str, dict[str, Any]]) -> tuple[dict[str, float | None], dict[str, str | None]]:
    sources = {
        "cpi_pce_actual_pp": "CPIAUCSL", "nfp_actual_k": "PAYEMS",
        "unemployment_change_pp": "UNRATE", "ahe_actual_pp": "CES0500000003",
        "retail_actual_pct": "RSAFS", "gdp_actual_pct": "GDPC1",
        "hy_spread_change_bps": "BAMLH0A0HYM2", "claims_actual_k": "ICSA",
        "wti_fred_change_pct": "DCOILWTICO", "us10y_fred_change_bps": "DGS10",
    }

    def adjacent(record: dict[str, Any], months: int) -> bool:
        try:
            latest = date.fromisoformat(record["date"])
            previous = date.fromisoformat(record["previous_date"])
        except (TypeError, ValueError):
            return False
        return (latest.year - previous.year) * 12 + latest.month - previous.month == months

    def percent(record: dict[str, Any], power: int = 1, months: int | None = None) -> float | None:
        latest, previous = record["latest"], record["previous"]
        if (latest is None or previous is None or latest <= 0 or previous <= 0
                or (months is not None and not adjacent(record, months))):
            return None
        try:
            value = float(((Decimal(str(latest)) / Decimal(str(previous))) ** power - 1) * 100)
        except OverflowError:
            return None
        return value if math.isfinite(value) else None

    results = {
        "cpi_pce_actual_pp": percent(fred["CPIAUCSL"], months=1),
        "nfp_actual_k": fred["PAYEMS"]["delta"] if adjacent(fred["PAYEMS"], 1) else None,
        "unemployment_change_pp": fred["UNRATE"]["delta"] if adjacent(fred["UNRATE"], 1) else None,
        "ahe_actual_pp": percent(fred["CES0500000003"], months=1),
        "retail_actual_pct": percent(fred["RSAFS"], months=1),
        "gdp_actual_pct": percent(fred["GDPC1"], 4, months=3),
        "hy_spread_change_bps": (
            float(Decimal(str(fred["BAMLH0A0HYM2"]["delta"])) * 100)
            if fred["BAMLH0A0HYM2"]["delta"] is not None else None
        ),
        "claims_actual_k": fred["ICSA"]["latest"] / 1000 if fred["ICSA"]["latest"] is not None else None,
        "wti_fred_change_pct": percent(fred["DCOILWTICO"]),
        "us10y_fred_change_bps": (
            float(Decimal(str(fred["DGS10"]["delta"])) * 100)
            if fred["DGS10"]["delta"] is not None else None
        ),
    }
    results = {key: _number(value) for key, value in results.items()}
    return results, {key: fred[series]["date"] for key, series in sources.items()}


class MacroDailyReport:
    def __init__(self, root: Path, gateway: Any, config: dict[str, Any], state_root: Path | None = None) -> None:
        self.root = root
        self.gateway = gateway
        self.config = config
        state_root = state_root if state_root is not None else root
        self.output_path = state_root / "auto_indicators.json"
        self.breaking_news_path = state_root / "breaking_news.json"
        self.calendar_block_path = state_root / ".finnhub_calendar_block.json"
        self.calendar_status = "disabled"
        self.seen_news: dict[str, set[str]] = {"rss": set(), "alpaca": set()}
        self.macro_data: dict[str, Any] = {}

    def _fred_series(self, series_id: str, api_key: str, today: date) -> tuple[dict[str, Any], str | None]:
        result: dict[str, Any] = {"latest": None, "previous": None, "delta": None, "date": None, "previous_date": None}
        try:
            response = httpx.get(
                "https://api.stlouisfed.org/fred/series/observations",
                params={"series_id": series_id, "api_key": api_key, "file_type": "json",
                        "sort_order": "desc", "limit": 100},
                timeout=10.0,
            )
            response.raise_for_status()
            observations = response.json().get("observations")
            if not isinstance(observations, list):
                raise ValueError("Respuesta sin observaciones.")
            values: dict[date, float] = {}
            for observation in observations:
                if not isinstance(observation, dict):
                    continue
                try:
                    observed = date.fromisoformat(observation.get("date", ""))
                except (TypeError, ValueError):
                    continue
                value = _number(observation.get("value"))
                if value is not None and observed <= today:
                    values[observed] = value
            dates = sorted(values, reverse=True)
            if dates:
                result.update({"latest": values[dates[0]], "date": dates[0].isoformat()})
            if len(dates) < 2:
                return result, f"FRED {series_id}: menos de dos observaciones válidas."
            latest, previous = values[dates[0]], values[dates[1]]
            delta = float(Decimal(str(latest)) - Decimal(str(previous)))
            if not math.isfinite(delta):
                return result, f"FRED {series_id}: variación fuera de rango."
            result.update({"previous": previous, "previous_date": dates[1].isoformat(), "delta": delta})
            return result, None
        except httpx.HTTPStatusError as error:
            return result, f"FRED {series_id}: HTTP {error.response.status_code}."
        except (httpx.RequestError, ValueError, TypeError, AttributeError) as error:
            return result, f"FRED {series_id}: respuesta o conexión no válida ({type(error).__name__})."

    def _calendar(self, api_key: str, now: datetime) -> tuple[dict[str, Any] | None, list[str], list[str]]:
        consensus: dict[str, Any] = {"inflation": None, "employment": None, "interest_rates": None}
        if os.getenv("FINNHUB_ECONOMIC_ENABLED", "false").strip().lower() not in {"1", "true", "yes"}:
            self.calendar_status = "disabled"
            return None, [], []
        today = now.astimezone(ET_ZONE).date()
        block = read_state(self.calendar_block_path, dict)
        try:
            blocked_date = date.fromisoformat(block["blocked_date_et"]) if block is not None else None
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("Estado de bloqueo de Finnhub inválido; no se consultará el calendario.") from error
        if blocked_date is not None and blocked_date >= today:
            self.calendar_status = "blocked_403"
            return None, [], []
        if not api_key:
            self.calendar_status = "missing_key"
            return None, [], ["Finnhub: MACRO_API_KEY no configurada; consenso no disponible."]
        try:
            response = httpx.get(
                "https://finnhub.io/api/v1/calendar/economic",
                params={"from": today.isoformat(), "to": (today + timedelta(days=1)).isoformat()},
                headers={"X-Finnhub-Token": api_key},
                timeout=10.0,
            )
            response.raise_for_status()
            events = response.json().get("economicCalendar")
            if not isinstance(events, list):
                raise ValueError("Respuesta sin calendario.")
            by_category: dict[str, list[dict[str, Any]]] = {key: [] for key in consensus}
            unverified_time = False
            for event in events:
                if not isinstance(event, dict) or str(event.get("country", "")).upper() != "US":
                    continue
                name = event.get("event")
                if not isinstance(name, str):
                    continue
                text = name.lower()
                if re.search(r"\b(cpi|pce|inflation|consumer price|personal consumption expenditure)", text):
                    category = "inflation"
                elif re.search(r"\b(payrolls?|employment|unemployment|nonfarm|non-farm)\b", text):
                    category = "employment"
                elif re.search(r"\b(interest rate|federal funds|fed funds|fed rate|fomc rate)\b", text):
                    category = "interest_rates"
                else:
                    continue
                stamp = event.get("time")
                if not isinstance(stamp, str):
                    continue
                try:
                    event_time = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                except ValueError:
                    continue
                verified = event_time.tzinfo is not None
                event_day = event_time.astimezone(ET_ZONE).date() if verified else event_time.date()
                if event_day != today:
                    continue
                unverified_time |= not verified
                by_category[category].append({
                    "event": name, "time": stamp, "time_zone_verified": verified,
                    "unit": event.get("unit"),
                    "actual": _number(event.get("actual")) if verified and event_time <= now else None,
                    "consensus": _number(event.get("estimate")),
                })
            for category, items in by_category.items():
                consensus[category] = items or None
            warnings = ["Finnhub: algunas horas carecen de zona horaria; fecha ET no verificada."] if unverified_time else []
            self.calendar_status = "ok"
            return consensus, ["Finnhub"], warnings
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 403:
                temporary = self.calendar_block_path.with_suffix(".json.tmp")
                temporary.write_text(json.dumps({"blocked_date_et": today.isoformat()}), encoding="utf-8")
                os.replace(temporary, self.calendar_block_path)
                self.calendar_status = "blocked_403"
                return None, [], []
            self.calendar_status = "error"
            return None, [], [f"Finnhub: HTTP {error.response.status_code}."]
        except (httpx.RequestError, ValueError, TypeError, AttributeError) as error:
            self.calendar_status = "error"
            return None, [], [f"Finnhub: respuesta o conexión no válida ({type(error).__name__})."]

    def _load_source(self) -> dict[str, Any]:
        now = datetime.now(ET_ZONE)
        today = now.date()
        key = os.getenv("FRED_API_KEY", "").strip()
        if key:
            with ThreadPoolExecutor(max_workers=len(FRED_SERIES)) as executor:
                records = list(executor.map(lambda series: self._fred_series(series, key, today), FRED_SERIES))
        else:
            empty = {"latest": None, "previous": None, "delta": None, "date": None, "previous_date": None}
            records = [(dict(empty), f"FRED {series}: FRED_API_KEY no configurada.") for series in FRED_SERIES]
        fred = {series: record[0] for series, record in zip(FRED_SERIES, records)}
        ok = [f"FRED {series}" for series, (_, error) in zip(FRED_SERIES, records) if error is None]
        failed = [error for _, error in records if error is not None]
        if not any(item["latest"] is not None for item in fred.values()):
            failed.append("FRED: no se pudo obtener ninguna serie.")
        consensus, calendar_ok, calendar_failed = self._calendar(os.getenv("MACRO_API_KEY", "").strip(), now)
        indicators = {key: None for key in required_indicator_fields(self.config)}
        converted, dates = _fred_indicators(fred)
        indicators.update(converted)
        missing = sorted(key for key in FRED_INDICATOR_FIELDS if indicators.get(key) is None)
        if missing:
            failed.append("Indicadores obligatorios no disponibles: " + ", ".join(missing))
        self.macro_data = {
            "fred_series": fred, "indicator_observation_dates": dates,
            "consensus": consensus, "consensus_status": self.calendar_status,
            "macro_sources_ok": ok + calendar_ok,
            "macro_sources_failed": failed + calendar_failed,
            "macro_complete": not missing,
        }
        return indicators

    def _load_rss(self) -> tuple[list[dict[str, Any]], list[str]]:
        urls = self.config.get("macro_sources", {}).get("rss_urls", [])
        articles: list[dict[str, Any]] = []
        warnings: list[str] = []
        user_agent = (
            os.getenv("RSS_USER_AGENT", "").strip()
            or os.getenv("SEC_USER_AGENT", "").strip()
            or "MacroPaperDashboard/1.0 (personal-research@localhost)"
        )
        for url in urls:
            try:
                request = urllib.request.Request(url, headers={
                    "User-Agent": user_agent,
                    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                })
                with urllib.request.urlopen(request, timeout=15) as response:
                    xml_root = ET.fromstring(response.read())
            except (OSError, ET.ParseError, ValueError) as error:
                warnings.append(f"{url}: {error}")
                logging.getLogger(__name__).warning("No se pudo consultar un feed RSS: %s", error)
                continue
            for item in xml_root.findall('.//item'):
                articles.append({
                    "headline": item.findtext('title', default=''),
                    "summary": item.findtext('description', default=''),
                    "url": item.findtext('link', default=''),
                    "source": url,
                    "created_at": item.findtext('pubDate', default=''),
                })
        return articles, warnings

    def _alpaca_news(self) -> tuple[list[dict[str, Any]], str | None]:
        if not self.config.get("macro_sources", {}).get("alpaca_news", False):
            return [], "Noticias Alpaca desactivadas."
        connection = self.gateway.status()
        if not connection.get("configured") or not connection.get("paper") or not connection.get("connected"):
            return [], connection.get("message", "Noticias Alpaca no disponibles.")
        try:
            return self.gateway.get_news(["QQQ", "USO", "KRE", "TLT", "SPY"], limit=50), None
        except Exception as error:
            return [], f"Noticias Alpaca no disponibles: {error}"

    @staticmethod
    def _news_keys(articles: list[dict[str, Any]]) -> set[str]:
        return {
            str(article.get("url") or article.get("id") or
                (str(article.get("headline", "")) + "|" + str(article.get("created_at", ""))))
            for article in articles if article.get("url") or article.get("id") or article.get("headline")
        }

    def run(self) -> dict[str, Any]:
        read_state(self.output_path, dict)
        read_state(self.breaking_news_path, dict)
        read_state(self.calendar_block_path, dict)
        indicators = self._load_source()
        if not isinstance(indicators, dict):
            raise ValueError("Los indicadores macro deben ser un objeto JSON.")
        return self._collect_news(indicators, None)

    def run_radar(self) -> dict[str, Any]:
        output = read_state(self.output_path, dict)
        if output is None:
            output = {}
        indicators = output.get("indicators", {})
        if not isinstance(indicators, dict):
            raise ValueError("Los indicadores del radar deben ser un objeto JSON.")
        return self._collect_news(indicators, output)

    def _collect_news(self, indicators: dict[str, Any], previous_output: dict[str, Any] | None) -> dict[str, Any]:
        rss_news, rss_warnings = self._load_rss()
        alpaca_news, alpaca_warning = self._alpaca_news()
        rss_keys = self._news_keys(rss_news)
        alpaca_keys = self._news_keys(alpaca_news)
        breaking_terms = (
            "fed", "fomc", "rate cut", "rate hike", "emergency", "cpi", "nfp",
            "payroll", "oil", "iran", "bank", "recession", "halt", "tariff", "tariffs",
            "inflation", "circuit breaker", "war", "missile", "default",
        )
        combined = rss_news + alpaca_news
        breaking = []
        extreme = False
        for article in combined:
            text = f"{article.get('headline', '')} {article.get('summary', '')}".lower()
            matches = [term for term in breaking_terms if re.search(r"\b" + re.escape(term) + r"\b", text)]
            if matches:
                breaking.append({**article, "matches": matches})
            if re.search(r"\b(?:emergency|halt|circuit breaker|war|missile|iran|bank failure|bank run|default|recession)\b", text):
                extreme = True
            if re.search(r"\btariffs?\b", text) and re.search(r"\b(?:chips?|semiconductors?|energy|oil|gas|crude)\b", text):
                extreme = True

        now_et = datetime.now(timezone.utc).astimezone(ZoneInfo("America/New_York"))
        previous = read_state(self.breaking_news_path, dict)
        if previous is None:
            previous = {}
        previous_at = previous.get("updated_at_et")
        if previous.get("veto_breaking_news") and isinstance(previous_at, str):
            previous_time = datetime.fromisoformat(previous_at.replace("Z", "+00:00"))
            if previous_time.tzinfo is None:
                raise ValueError("Fecha del veto de noticias sin zona horaria.")
            extreme = extreme or previous_time.astimezone(now_et.tzinfo).date() == now_et.date()
        veto_breaking_news = bool(extreme or rss_warnings)

        # Titulares publicados hoy (ET), acumulados entre lecturas para no perder los que salen del feed.
        today = now_et.date()
        day_news = {
            item["key"]: item for item in previous.get("day_news", [])
            if previous.get("news_date_et") == today.isoformat()
        }
        for article in combined:
            headline = str(article.get("headline", "")).strip()
            if headline and published_date_et(article.get("created_at")) == today:
                key = next(iter(self._news_keys([article])))
                day_news[key] = {"key": key, "headline": headline, "symbols": article.get("symbols", [])}
        scores = news_scores(list(day_news.values()))
        breaking_payload = {
            "news_date_et": today.isoformat(),
            "day_news": list(day_news.values()),
            "updated_at_et": now_et.isoformat(),
            "breaking_news": breaking,
            "veto_breaking_news": veto_breaking_news,
            "rss_warnings": rss_warnings,
        }
        temporary = self.breaking_news_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(breaking_payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, self.breaking_news_path)

        indicators_updated_at = (
            now_et.isoformat() if previous_output is None
            else previous_output.get("indicators_updated_at_et", previous_output.get("updated_at_et"))
        )
        try:
            indicators_time = datetime.fromisoformat(indicators_updated_at.replace("Z", "+00:00"))
            macro_fresh = bool(indicators) and indicators_time.tzinfo is not None and indicators_time.astimezone(now_et.tzinfo).date() == now_et.date()
        except (AttributeError, ValueError):
            macro_fresh = False
        macro = self.macro_data if previous_output is None else previous_output
        macro_ok = list(macro.get("macro_sources_ok", []))
        macro_failed = list(macro.get("macro_sources_failed", []))
        output = {
            **(previous_output or {}),
            **(self.macro_data if previous_output is None else {}),
            "_comment": "Generado por macro_daily_report.py con datos FRED y calendario opcional.",
            "updated_at_et": now_et.isoformat(),
            "indicators_updated_at_et": indicators_updated_at,
            "updated_at_cet": now_et.astimezone(ZoneInfo("Europe/Madrid")).isoformat(),
            "source": "macro_daily_report" if previous_output is None else previous_output.get("source", "radar de noticias"),
            "indicators": indicators,
            "news_date_et": today.isoformat(),
            "news_scores": scores,
            "breaking_news": breaking,
            "veto_breaking_news": veto_breaking_news,
            "sources_ok": (macro_ok if macro_fresh else []) + [
                url for url in self.config.get("macro_sources", {}).get("rss_urls", [])
                if not any(warning.startswith(url + ":") for warning in rss_warnings)
            ] + (["Alpaca News"] if alpaca_warning is None else []),
            "sources_failed": macro_failed + ([] if macro_fresh else ["Indicadores macro no disponibles o antiguos."]) + rss_warnings + ([alpaca_warning] if alpaca_warning else []),
        }
        temporary = self.output_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, self.output_path)
        rss_new = len(rss_keys - self.seen_news["rss"])
        alpaca_new = len(alpaca_keys - self.seen_news["alpaca"])
        self.seen_news["rss"].update(rss_keys)
        self.seen_news["alpaca"].update(alpaca_keys)
        return {
            "updated_at_et": now_et.isoformat(),
            "indicators": len(indicators),
            "rss_articles": len(rss_news),
            "alpaca_articles": len(alpaca_news),
            "rss_new": rss_new,
            "rss_warnings": rss_warnings,
            "alpaca_new": alpaca_new if alpaca_warning is None else None,
            "alpaca_warning": alpaca_warning,
            "sources_ok": output["sources_ok"],
            "sources_failed": output["sources_failed"],
            "macro_complete": output.get("macro_complete"),
            "breaking_news": len(breaking),
            "veto_breaking_news": veto_breaking_news,
        }


if __name__ == "__main__":
    from app.alpaca_client import AlpacaGateway
    from app.state_directory import state_directory

    root = Path(__file__).resolve().parent.parent
    config = json.loads((root / "config_macro.json").read_text(encoding="utf-8"))
    print(json.dumps(MacroDailyReport(root, AlpacaGateway(config), config, state_root=state_directory(root)).run(), ensure_ascii=False))
