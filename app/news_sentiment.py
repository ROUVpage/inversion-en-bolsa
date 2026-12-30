"""Tono determinista de los titulares del día (RSS y Alpaca News), sin servicios de pago."""
from __future__ import annotations

import re
from datetime import date, datetime
from difflib import SequenceMatcher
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
    r"bankruptcy|layoffs?|war|fears?|weak(?:ens)?|warn(?:s|ing)?|caída|caida|recesión|recesion"
)
_UP = r"(?:ris(?:e|es)|rose|surg(?:e|es|ed)|jump(?:s|ed)?|climb(?:s|ed)?|soar(?:s|ed)?|spike[sd]?)"
_DOWN = r"(?:fall(?:s)?|fell|drop(?:s|ped)?|slid(?:e|es)?|sink(?:s)?|declin(?:e|es|ed))"
# Frases cuyo signo para el ETF difiere del de las palabras sueltas: (patrón, +1/-1)
_OVERRIDES = {
    "QLD": [(rf"yields? (?:do not |not |no longer )?{_UP}", -1),
            (rf"yields? (?:do not |not |no longer )?{_DOWN}", 1)],
    "TLT": [(rf"yields? (?:do not |not |no longer )?{_UP}", -1),
            (rf"yields? (?:do not |not |no longer )?{_DOWN}", 1)],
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
    text = headline.lower()
    balance = 0
    occupied: list[tuple[int, int]] = []
    patterns = [*_OVERRIDES.get(ticker, []), (_POSITIVE, 1), (_NEGATIVE, -1)]
    for pattern, sign in patterns:
        for match in re.finditer(rf"\b(?:{pattern})\b", text):
            if any(match.start() < end and match.end() > start for start, end in occupied):
                continue
            prefix = re.split(r"[.,;:!?]", text[:match.start()])[-1]
            previous = re.findall(r"\b\w+\b", prefix + " " + match.group())[:-1][-3:]
            negated = any(word in {"no", "sin", "not", "without", "descarta", "evita", "frena"}
                          for word in previous)
            balance += -sign if negated else sign
            occupied.append(match.span())
    return (balance > 0) - (balance < 0)


def _deduplicate(headlines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: list[dict[str, Any]] = []
    keys: list[str] = []
    signs: list[tuple[int, ...]] = []
    for item in headlines:
        key = " ".join(re.findall(r"\w+", item["headline"].casefold()))
        if not key:
            continue
        words = set(key.split())
        markers = words & {"no", "sin", "not", "without", "descarta", "evita", "frena"}
        numbers = {word for word in words if any(char.isdigit() for char in word)}
        polarity_signature = tuple(polarity(ticker, item["headline"]) for ticker in _RELEVANCE)
        duplicate = next((index for index, previous in enumerate(keys)
                          if markers == set(previous.split()) & {"no", "sin", "not", "without", "descarta", "evita", "frena"}
                          and numbers == {word for word in previous.split() if any(char.isdigit() for char in word)}
                          and signs[index] == polarity_signature
                          and SequenceMatcher(None, key, previous).ratio() >= 0.9), None)
        if duplicate is None:
            keys.append(key)
            signs.append(polarity_signature)
            unique.append({**item, "symbols": list(item.get("symbols") or [])})
        else:
            unique[duplicate]["symbols"] = list(set(unique[duplicate]["symbols"]) | set(item.get("symbols") or []))
    return unique


def news_scores(headlines: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    scores = {}
    headlines = _deduplicate(headlines)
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
