"""Detect reports that may lean on the crowd's price.

Research providers are never shown the market price, but web search can still
bring it in: a summary that says "Kalshi has this at 18%" or "bookmakers price
it at 5/1" has probably anchored on that number, and the resulting "edge" is
mostly noise around the market. We cannot strip that knowledge out of the
estimate, so we flag it — as *possible* anchoring — and let the trader (and the
Kelly multiplier) discount the edge.

Naming a venue is not the same as quoting its price: "Polymarket documentation",
"resolves under Kalshi's rules" or "the Kalshi CEO said" say nothing about the
odds. So venue names only count when the same sentence carries a price cue,
while phrases that only exist to talk about prices ("implied probability",
"betting odds", "bookmakers") count on their own. URLs are never scanned."""

from __future__ import annotations

import re

from .types import ResearchOutput

# Venues: flagged only together with a price cue in the same sentence.
_VENUES: list[tuple[str, str]] = [
    ("Polymarket", r"polymarket"),
    ("Kalshi", r"kalshi"),
    ("PredictIt", r"predictit"),
    ("Manifold", r"manifold(?:\.| )markets?"),
    ("Betfair", r"betfair"),
    ("Smarkets", r"smarkets"),
    ("DraftKings", r"draftkings"),
    ("FanDuel", r"fanduel"),
    ("bet365", r"bet365"),
    ("BetMGM", r"betmgm"),
    ("Pinnacle", r"pinnacle(?:\.com| sports)"),
    ("William Hill", r"william ?hill"),
    ("prediction market", r"prediction[- ]markets?"),
    ("betting market", r"betting[- ]markets?"),
]
# Price talk by itself: flagged wherever it appears.
_DIRECT: list[tuple[str, str]] = [
    ("Oddschecker", r"oddschecker"),
    ("betting odds", r"betting[- ]odds"),
    ("bookmakers", r"bookmakers?|bookies?"),
    ("sportsbooks", r"sports ?books?"),
    ("moneyline", r"money ?lines?"),
    ("implied probability", r"implied (?:probability|probabilities|odds|chance)"),
    ("market odds", r"market (?:odds|consensus|pricing|implies|implied)"),
    ("decimal/fractional odds", r"(?:decimal|fractional|american) odds"),
]
_PRICE_CUE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:%|¢|cents?\b|percent\b)"  # 18%, 62¢, 40 cents
    r"|\b\d+/\d+\b"  # fractional odds 5/1
    r"|(?<![\w.])[+-]\d{3}\b"  # american odds +150
    r"|\b(?:odds|priced?|pricing|implie[sd]|trading at|trades at|favou?rites?|underdogs?)\b",
    re.IGNORECASE,
)
_URL = re.compile(
    r"https?://\S+|\bwww\.\S+|\b[\w-]+\.(?:com|org|net|io|co)(?:/\S*)?", re.IGNORECASE
)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|[;\n]")


def _rx(pat: str) -> re.Pattern[str]:
    return re.compile(rf"\b(?:{pat})\b", re.IGNORECASE)


_VENUES_RX = [(label, _rx(p)) for label, p in _VENUES]
_DIRECT_RX = [(label, _rx(p)) for label, p in _DIRECT]

ANCHORING_REASON = "possible market-price anchoring"


def _texts(r: ResearchOutput) -> list[str]:
    # resolution_notes is left out on purpose: it legitimately talks about how
    # Polymarket resolves the market, which says nothing about the price.
    # Sources contribute their titles only; URLs are stripped everywhere.
    out = [r.summary, r.base_rate]
    out += [d.claim for d in r.drivers]
    out += [c.event for c in r.catalysts]
    out += [s.title for s in r.sources]
    out += [m.note for m in r.method_estimates]
    return [_URL.sub(" ", t) for t in out if t]


def quotes_market_price(text: str) -> bool:
    """Whether a text, such as a page's title, names a market or bookmaker price."""
    return bool(_mentions([_URL.sub(" ", text)]))


def market_odds_mentions(r: ResearchOutput) -> list[str]:
    """Labels of market or bookmaker prices the report may refer to, in pattern order."""
    return _mentions(_texts(r))


def _mentions(texts: list[str]) -> list[str]:
    sentences = [s for t in texts for s in _SENTENCE.split(t) if s.strip()]
    priced = [s for s in sentences if _PRICE_CUE.search(s)]
    found = [label for label, rx in _VENUES_RX if any(rx.search(s) for s in priced)]
    found += [label for label, rx in _DIRECT_RX if any(rx.search(s) for s in sentences)]
    return found


def anchoring_warning(mentions: list[str]) -> str | None:
    if not mentions:
        return None
    shown = ", ".join(mentions[:4]) + (" …" if len(mentions) > 4 else "")
    return (
        f"Possible market-price anchoring: the report appears to cite market or bookmaker odds "
        f"({shown}), so its estimate may be anchored to the crowd and the real edge smaller than shown."
    )
