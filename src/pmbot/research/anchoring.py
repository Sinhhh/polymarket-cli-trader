"""Detect reports that lean on the crowd's price.

Research providers are never shown the market price, but web search can still
bring it in: a summary that says "Kalshi has this at 18%" or "bookmakers price
it at 5/1" has probably anchored on that number, and the resulting "edge" is
mostly noise around the market. We cannot strip that knowledge out of the
estimate, so we flag it and let the trader discount the edge."""

from __future__ import annotations

import re

from .types import ResearchOutput

# (label shown to the user, pattern). Patterns are matched case-insensitively
# with word boundaries, and kept specific enough that ordinary prose ("the
# pinnacle of", "market price of bitcoin") does not trigger them.
_PATTERNS: list[tuple[str, str]] = [
    ("Polymarket", r"polymarket"),
    ("Kalshi", r"kalshi"),
    ("PredictIt", r"predictit"),
    ("Manifold", r"manifold(?:\.| )markets?"),
    ("Betfair", r"betfair"),
    ("Smarkets", r"smarkets"),
    ("Oddschecker", r"oddschecker"),
    ("DraftKings", r"draftkings"),
    ("FanDuel", r"fanduel"),
    ("bet365", r"bet365"),
    ("BetMGM", r"betmgm"),
    ("Pinnacle", r"pinnacle(?:\.com| sports)"),
    ("William Hill", r"william ?hill"),
    ("prediction market", r"prediction[- ]markets?"),
    ("betting market", r"betting[- ]markets?"),
    ("betting odds", r"betting[- ]odds"),
    ("bookmakers", r"bookmakers?|bookies?"),
    ("sportsbooks", r"sports ?books?"),
    ("moneyline", r"money ?lines?"),
    ("implied probability", r"implied (?:probability|probabilities|odds|chance)"),
    ("market odds", r"market (?:odds|consensus|pricing|implies|implied)"),
    ("decimal/fractional odds", r"(?:decimal|fractional|american) odds"),
]
_COMPILED = [
    (label, re.compile(rf"\b(?:{pat})\b", re.IGNORECASE)) for label, pat in _PATTERNS
]


def _texts(r: ResearchOutput) -> list[str]:
    # resolution_notes is left out on purpose: it legitimately talks about how
    # Polymarket resolves the market, which says nothing about the price.
    out = [r.summary, r.base_rate]
    out += [d.claim for d in r.drivers]
    out += [c.event for c in r.catalysts]
    out += [f"{s.title} {s.url}" for s in r.sources]
    return out


def market_odds_mentions(r: ResearchOutput) -> list[str]:
    """Labels of market or bookmaker prices the report refers to, in pattern order."""
    text = "\n".join(t for t in _texts(r) if t)
    return [label for label, rx in _COMPILED if rx.search(text)]


def anchoring_warning(mentions: list[str]) -> str | None:
    if not mentions:
        return None
    shown = ", ".join(mentions[:4]) + (" …" if len(mentions) > 4 else "")
    return (
        f"The report cites market or bookmaker odds ({shown}) — its estimate may be "
        "anchored to the crowd, so the real edge is likely smaller than shown."
    )
