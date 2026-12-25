"""Markets read again before money (roadmap v0.11.1 §3): after research, before
an entry is sized, and inside prepare for an AI BUY. A failed read is reported,
never replaced by the market already in hand."""

from __future__ import annotations

from collections.abc import Callable

from .public import MarketFetch, fetch_markets_by_ids
from .types import PmMarket


def _open_markets(ids: list[str]) -> MarketFetch:
    return fetch_markets_by_ids(ids, closed=False)


# Replaced in tests; production reads Gamma.
fetcher: Callable[[list[str]], MarketFetch] = _open_markets


def fresh_markets(ids: list[str]) -> MarketFetch:
    if not ids:
        return MarketFetch()
    try:
        return fetcher(ids)
    except Exception as e:  # noqa: BLE001 — a read that failed, whatever the reason
        return MarketFetch({}, list(ids), f"{type(e).__name__}: {e}"[:200])


def fresh_market(market_id: str) -> tuple[PmMarket | None, str | None]:
    """The market as it is now, or None and why it could not be read."""
    f = fresh_markets([market_id])
    m = f.markets.get(market_id)
    return m, None if m else f.error or "no open market with this id"
