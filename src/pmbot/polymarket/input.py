"""Parse whatever the user typed into a market reference. Accepts:
  - polymarket.com URLs: /event/<event-slug>, /event/<event-slug>/<market-slug>, /market/<slug>
    (with or without protocol, query string, fragment or language prefix)
  - a condition ID (0x + 64 hex chars)
  - a numeric Gamma market ID
  - a bare slug (market or event — resolution tries both)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlparse


@dataclass(frozen=True)
class MarketRef:
    kind: Literal["url", "conditionId", "id", "slug"]
    value: str | None = None
    url: str | None = None
    event_slug: str | None = None
    market_slug: str | None = None


_CONDITION_ID = re.compile(r"0x[0-9a-fA-F]{64}")
_PM_URL = re.compile(r"^(https?://)?(www\.)?polymarket\.com/", re.IGNORECASE)


def parse_market_ref(raw: str) -> MarketRef:
    s = raw.strip()
    if _PM_URL.match(s):
        with_proto = s if re.match(r"^https?://", s, re.IGNORECASE) else f"https://{s}"
        path = urlparse(with_proto).path
        segs = [x for x in path.split("/") if x]
        start = next((i for i, x in enumerate(segs) if x in ("event", "market")), -1)
        clean = f"https://polymarket.com{path}"
        if start >= 0:
            a = segs[start + 1] if start + 1 < len(segs) else None
            b = segs[start + 2] if start + 2 < len(segs) else None
            if segs[start] == "market":
                return MarketRef("url", url=clean, event_slug=None, market_slug=a)
            return MarketRef("url", url=clean, event_slug=a, market_slug=b)
        return MarketRef(
            "url", url=clean, event_slug=segs[-1] if segs else None, market_slug=None
        )
    if _CONDITION_ID.fullmatch(s):
        return MarketRef("conditionId", value=s.lower())
    if s.isdigit():
        return MarketRef("id", value=s)
    # A slug copied from a truncated table cell ends in "…" (or "..."): treat it as a prefix.
    return MarketRef("slug", value=re.sub(r"(…|\.\.\.)$", "", s).lower())


def looks_like_market_ref(raw: str) -> bool:
    """Used by `search`: does the query look like a market reference rather than free text?
    Slugs are lowercase-hyphenated with no spaces and at least two hyphens
    ("will-bitcoin-hit-100k"); a single word like "crypto" is a search term."""
    ref = parse_market_ref(raw)
    if ref.kind != "slug":
        return True
    return not re.search(r"\s", raw.strip()) and (ref.value or "").count("-") >= 2


def market_url(slug: str | None, event_slug: str | None) -> str | None:
    if event_slug and slug:
        return f"https://polymarket.com/event/{event_slug}/{slug}"
    if event_slug:
        return f"https://polymarket.com/event/{event_slug}"
    if slug:
        return f"https://polymarket.com/market/{slug}"
    return None
