from __future__ import annotations

import json
import os
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


class MacroDailyReport:
    def __init__(self, root: Path, gateway: Any, config: dict[str, Any]) -> None:
        self.root = root
        self.gateway = gateway
        self.config = config
        self.output_path = root / "auto_indicators.json"
        self.breaking_news_path = root / "breaking_news.json"

    def _load_source(self) -> dict[str, Any]:
        macro_sources = self.config.get("macro_sources", {})
        local_path = macro_sources.get("authorized_json")
        if local_path:
            path = (self.root / local_path).resolve()
            payload = json.loads(path.read_text(encoding="utf-8"))
        else:
            url = os.getenv("AUTO_INDICATORS_URL", "").strip()
            if not url:
                raise ValueError("No hay fuente autorizada: macro_sources.authorized_json o AUTO_INDICATORS_URL.")
            request = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(request, timeout=15) as response:
                payload = json.loads(response.read().decode("utf-8"))
        if isinstance(payload.get("indicators"), dict):
            payload = payload["indicators"]
        if not isinstance(payload, dict):
            raise ValueError("La fuente macro debe devolver un objeto JSON.")
        return payload

    def _load_rss(self) -> list[dict[str, Any]]:
        urls = self.config.get("macro_sources", {}).get("rss_urls", [])
        articles: list[dict[str, Any]] = []
        for url in urls:
            request = urllib.request.Request(url, headers={"User-Agent": "MacroDesk/1.0"})
            with urllib.request.urlopen(request, timeout=15) as response:
                xml_root = ET.fromstring(response.read())
            for item in xml_root.findall('.//item'):
                articles.append({
                    "headline": item.findtext('title', default=''),
                    "summary": item.findtext('description', default=''),
                    "url": item.findtext('link', default=''),
                    "source": url,
                    "created_at": item.findtext('pubDate', default=''),
                })
        return articles

    def _alpaca_news(self) -> list[dict[str, Any]]:
        if not self.config.get("macro_sources", {}).get("alpaca_news", False):
            return []
        connection = self.gateway.status()
        if not connection.get("configured") or not connection.get("paper"):
            return []
        try:
            return self.gateway.get_news(["QQQ", "USO", "KRE", "TLT", "SPY"], limit=50)
        except Exception:
            return []

    def run(self) -> dict[str, Any]:
        indicators = self._load_source()
        incomplete = [key for key, value in indicators.items() if value is None]
        if incomplete:
            raise ValueError("Fuente macro incompleta: " + ", ".join(incomplete[:12]))
        rss_news = self._load_rss()
        alpaca_news = self._alpaca_news()
        breaking_terms = ("FOMC", "Fed emergency", "rate cut", "rate hike", "CPI", "NFP", "oil", "Iran", "bank", "recession", "halt")
        combined = rss_news + alpaca_news
        breaking = []
        for article in combined:
            text = f"{article.get('headline', '')} {article.get('summary', '')}".lower()
            matches = [term for term in breaking_terms if term.lower() in text]
            if matches:
                breaking.append({**article, "matches": matches})

        now_et = datetime.now(timezone.utc).astimezone(ZoneInfo("America/New_York"))
        breaking_payload = {
            "updated_at_et": now_et.isoformat(),
            "breaking_news": breaking,
            "veto_breaking_news": bool(breaking),
        }
        temporary = self.breaking_news_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(breaking_payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, self.breaking_news_path)

        output = {
            "_comment": "Generado por macro_daily_report.py desde fuentes autorizadas.",
            "updated_at_et": now_et.isoformat(),
            "source": "configured authorized sources",
            "indicators": indicators,
        }
        temporary = self.output_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, self.output_path)
        return {
            "updated_at_et": now_et.isoformat(),
            "indicators": len(indicators),
            "rss_articles": len(rss_news),
            "alpaca_articles": len(alpaca_news),
            "breaking_news": len(breaking),
            "veto_breaking_news": bool(breaking),
        }
