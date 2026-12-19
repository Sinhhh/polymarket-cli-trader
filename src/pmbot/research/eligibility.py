"""Pre-event eligibility: may pmbot research (and size) this market now?

Research runs with web search. Once a match has started, a market has passed its
scheduled end, or a result has been proposed, the search can already show the
outcome. A forecast made then is not a forecast. These timestamps are different
things and are never substituted for one another:

- `event_start`: when the underlying event starts. Polymarket publishes it only
  for sports markets (`sports.game_start_time`).
- `end_date`: the market's scheduled end. For "by <date>" markets the event can
  happen at any time before it.
- `closed_time`: when the market actually closed.
- Market `start_date` is when the market was *created*; it is not used here.

Statuses, checked in this order:

| Status | When | Research |
|---|---|---|
| RESOLVED | closed with a final outcome | blocked |
| CLOSED | closed, outcome not final | blocked |
| RESULT_PENDING | UMA result requested, proposed or disputed | blocked |
| POST_END | scheduled end has passed | blocked |
| IN_PLAY | event start has passed | blocked |
| PRE_EVENT | event start is in the future | allowed |
| OPEN_WINDOW | no event start; scheduled end in the future | allowed |
| TIMING_UNKNOWN | neither time is known | allowed, with a warning |
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Literal

from ..polymarket.types import PmMarket

TimingStatus = Literal[
    "RESOLVED",
    "CLOSED",
    "RESULT_PENDING",
    "POST_END",
    "IN_PLAY",
    "PRE_EVENT",
    "OPEN_WINDOW",
    "TIMING_UNKNOWN",
]

ALLOWED: frozenset[str] = frozenset({"PRE_EVENT", "OPEN_WINDOW", "TIMING_UNKNOWN"})
# UMA lifecycle states in which a result is on the table but not final.
_PENDING_UMA = frozenset({"requested", "proposed", "disputed"})
_FINAL_UMA = frozenset({"resolved", "settled"})


def parse_ts(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _fmt(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(ts))


@dataclass(frozen=True)
class MarketTiming:
    status: TimingStatus
    reason: str
    checked_at: float
    event_start: str | None
    end_date: str | None

    @property
    def research_allowed(self) -> bool:
        return self.status in ALLOWED

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _final(m: PmMarket) -> bool:
    y, n = m.yes.price, m.no.price
    snapped = y is not None and (
        (y >= 0.99 and (n is None or n <= 0.01))
        or (y <= 0.01 and (n is None or n >= 0.99))
    )
    return (
        snapped
        or m.resolution_status == "resolved"
        or (m.uma_resolution_status or "") in _FINAL_UMA
    )


def market_timing(m: PmMarket, now: float | None = None) -> MarketTiming:
    now = time.time() if now is None else now
    start, end = parse_ts(m.event_start), parse_ts(m.end_date)

    def out(status: TimingStatus, reason: str) -> MarketTiming:
        return MarketTiming(status, reason, now, m.event_start, m.end_date)

    if m.closed:
        if _final(m):
            return out("RESOLVED", "market is resolved")
        return out("CLOSED", "market is closed")
    uma = m.uma_resolution_status or ""
    if uma in _PENDING_UMA:
        return out("RESULT_PENDING", f"a result is {uma} (UMA)")
    if end is not None and end <= now:
        return out("POST_END", f"scheduled end {_fmt(end)} has passed")
    if start is not None and start <= now:
        return out("IN_PLAY", f"event started at {_fmt(start)}")
    if start is not None:
        return out("PRE_EVENT", f"event starts at {_fmt(start)}")
    if end is not None:
        return out("OPEN_WINDOW", f"no event start published; ends {_fmt(end)}")
    return out("TIMING_UNKNOWN", "neither an event start nor a scheduled end is known")


class ResearchBlockedError(Exception):
    """Research refused because the result may already be public."""

    def __init__(self, market: PmMarket, timing: MarketTiming) -> None:
        self.timing = timing
        super().__init__(
            f"Research blocked for {market.slug or market.id}: {timing.reason} "
            f"({timing.status}). pmbot researches markets before the event only, "
            "because web search may already show the result."
        )
