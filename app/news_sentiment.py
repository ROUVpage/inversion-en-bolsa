"""Tono determinista de los titulares del día (RSS y Alpaca News), sin servicios de pago."""
from __future__ import annotations

import re
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
NEWS_MAX_POINTS = 35
NEWS_NEUTRAL_POINTS = 17
MIN_CLASSIFIED_HEADLINES = 3

_MARKET = r"stocks?|wall street|s&p|dow|markets?|econom(?:y|ic)|fed|fomc|inflation|cpi|jobs|payrolls?"
# símbolos propios, palabras propias, y si le afectan los titulares de mercado general
_RELEVANCE = {
    "QLD": ({"QLD", "QQQ"}, r"nasdaq|tech(?:nology)?|semiconductors?|chips?", True),
    "USO": ({"USO"}, r"oil|crude|opec|wti|brent", False),
    "KRE": ({"KRE"}, r"banks?|banking|lenders?", True),
    "TLT": ({"TLT"}, r"treasur(?:y|ies)|bonds?|yields?|fed|fomc|inflation|cpi|rate (?:cut|hike)s?", False),
}
_POSITIVE = (
    r"rall(?:y|ies|ied)|surg(?:e|es|ed)|soar(?:s|ed)?|jump(?:s|ed)?|gain(?:s|ed)?|ris(?:e|es)|rose|climb(?:s|ed)?|"
    r"rebound(?:s|ed)?|beats?|upgrade[sd]?|record high|rate cuts?|stimulus|strong|optimism|boost(?:s|ed)?|recovery"
)
_NEGATIVE = (
    r"plung(?:e|es|ed)|slump(?:s|ed)?|sink(?:s|ing)?|drop(?:s|ped)?|fall(?:s|ing)?|fell|tumbl(?:e|es|ed)|"
    r"sell-?off|miss(?:es|ed)?|downgrade[sd]?|crisis|recession|rate hikes?|tariffs?|sanctions?|defaults?|"
    r"bankruptcy|layoffs?|war|fears?|weak(?:ens)?|warn(?:s|ing)?"
)
_UP = r"(?:ris(?:e|es)|rose|surg(?:e|es|ed)|jump(?:s|ed)?|climb(?:s|ed)?|soar(?:s|ed)?|spike[sd]?)"
_DOWN = r"(?:fall(?:s)?|fell|drop(?:s|ped)?|slid(?:e|es)?|sink(?:s)?|declin(?:e|es|ed))"
# Frases cuyo signo para el ETF difiere del de las palabras sueltas: (patrón, +1/-1)
_OVERRIDES = {
    "QLD": [(rf"yields? {_UP}", -1), (rf"yields? {_DOWN}", 1)],
    "TLT": [(rf"yields? {_UP}", -1), (rf"yields? {_DOWN}", 1)],
    "USO": [
        (r"(?:opec|supply|production|output) cuts?", 1),
        (rf"(?:inventor(?:y|ies)|stockpiles) (?:build|increase|{_UP})", -1),
        (rf"(?:inventor(?:y|ies)|stockpiles) (?:draw|{_DOWN})", 1),
        (r"glut", -1),
    ],
}


def _found(pattern: str, text: str) -> int:
    return len(re.findall(rf"\b(?:{pattern})\b", text))


def published_date_et(value: Any) -> date | None:
    text = str(value or "").strip()
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            stamp = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
    return stamp.astimezone(ET).date() if stamp.tzinfo else None


def is_relevant(ticker: str, headline: str, symbols: list[str]) -> bool:
    own_symbols, keywords, follows_market = _RELEVANCE[ticker]
    text = headline.lower()
    if own_symbols & set(symbols) or _found(keywords, text):
        return True
    return follows_market and ("SPY" in symbols or bool(_found(_MARKET, text)))


def polarity(ticker: str, headline: str) -> int:
    text, balance = headline.lower(), 0
    for pattern, sign in _OVERRIDES.get(ticker, []):
        regex = rf"\b(?:{pattern})\b"
        balance += sign * len(re.findall(regex, text))
        text = re.sub(regex, " ", text)
    balance += _found(_POSITIVE, text) - _found(_NEGATIVE, text)
    return (balance > 0) - (balance < 0)


def news_scores(headlines: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    scores = {}
    for ticker in _RELEVANCE:
        values = [
            polarity(ticker, item["headline"]) for item in headlines
            if is_relevant(ticker, item["headline"], item.get("symbols", []))
        ]
        positive, negative = values.count(1), values.count(-1)
        classified = positive + negative
        score = (NEWS_NEUTRAL_POINTS if classified < MIN_CLASSIFIED_HEADLINES
                 else int(NEWS_MAX_POINTS * positive / classified + 0.5))
        scores[ticker] = {"score": score, "positive": positive, "negative": negative}
    return scores
