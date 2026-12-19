"""Point-in-time market observations.

Two kinds, kept apart because they come from different sources at different times:
- the Gamma quote (best bid/ask, last trade, spread) that pmbot's sizing actually
  used — compact, stored inline in the event;
- CLOB order books (top N levels per side for the YES and NO tokens), stored in
  the JSONL snapshot file.
Every observation carries the local time it was fetched (`fetched_at`), which is
what point-in-time checks use; the exchange's own book timestamp is kept as
`exchange_ts` (it can drift from the local clock)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..db import now_sec
from ..polymarket.normalize import market_probability
from ..polymarket.types import PmMarket, PmOrderBook
from ..utils.bot_config import num_setting
from .store import append_snapshot, new_snapshot_id
from .versions import EVENT_SCHEMA_VERSION

BookFetcher = Callable[[str], PmOrderBook]


def book_levels() -> int:
    return max(0, min(50, int(num_setting("history.book_levels"))))


def market_quote(m: PmMarket, observed_by: int | None) -> dict[str, Any]:
    """The Gamma quote pmbot priced the decision from. `observed_by` is an upper
    bound on when it was fetched (the market object was in hand by then)."""
    return {
        "source": "polymarket-gamma",
        "observed_by": observed_by,
        "best_bid": m.best_bid,
        "best_ask": m.best_ask,
        "spread": m.spread,
        "last_trade_price": m.last_trade_price,
        "market_prob": market_probability(m),
        "tick_size": m.tick_size,
        "min_order_size": m.min_order_size,
        "active": m.active,
        "closed": m.closed,
        "accepting_orders": m.accepting_orders,
        "end_date": m.end_date,
    }


def book_record(
    asset_id: str | None,
    book: PmOrderBook | None,
    *,
    levels: int,
    fetched_at: int,
    error: str | None = None,
) -> dict[str, Any]:
    if book is None:
        return {
            "asset_id": asset_id,
            "source": "polymarket-clob",
            "status": "error" if error else "missing",
            "error": error,
            "fetched_at": fetched_at,
        }
    bids = [[lv.price, lv.size] for lv in book.bids[:levels]]
    asks = [[lv.price, lv.size] for lv in book.asks[:levels]]
    return {
        "asset_id": asset_id or book.asset_id,
        "source": "polymarket-clob",
        "status": (
            "ok" if (book.bids or book.asks) else "empty"
        ),  # the book, not the kept levels
        "error": None,
        "fetched_at": fetched_at,
        "exchange_ts": book.timestamp,
        "best_bid": book.best_bid,
        "best_ask": book.best_ask,
        "spread": book.spread,
        "bids": bids,
        "asks": asks,
        "levels_available": {"bids": len(book.bids), "asks": len(book.asks)},
        # Fewer than N levels on a side: the snapshot is the whole visible book.
        "incomplete": len(book.bids) < levels or len(book.asks) < levels,
    }


@dataclass(frozen=True)
class BookFetch:
    asset_id: str | None
    book: PmOrderBook | None
    fetched_at: int  # local time the fetch returned
    error: str | None = None


def fetch_books(
    m: PmMarket, fetcher: BookFetcher, *, sides: tuple[str, ...] = ("yes", "no")
) -> dict[str, BookFetch]:
    """Fetch the order books of the given outcome tokens. Errors are kept, never raised."""
    out: dict[str, BookFetch] = {}
    for side in sides:
        asset = (m.yes if side == "yes" else m.no).asset_id
        if not asset:
            out[side] = BookFetch(None, None, now_sec(), "no asset id")
            continue
        try:
            out[side] = BookFetch(asset, fetcher(asset), now_sec())
        except Exception as err:  # noqa: BLE001 — kept in the result, not raised
            out[side] = BookFetch(
                asset, None, now_sec(), f"{type(err).__name__}: {err}"[:160]
            )
    return out


def book_records(
    fetched: dict[str, BookFetch], levels: int | None = None
) -> dict[str, dict[str, Any]]:
    n = book_levels() if levels is None else levels
    return {
        side: book_record(
            f.asset_id, f.book, levels=n, fetched_at=f.fetched_at, error=f.error
        )
        for side, f in fetched.items()
    }


def capture_books(
    m: PmMarket,
    fetcher: BookFetcher,
    *,
    sides: tuple[str, ...] = ("yes", "no"),
    levels: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Fetch and summarize the books of the given outcome tokens."""
    return book_records(fetch_books(m, fetcher, sides=sides), levels)


def write_market_snapshot(
    m: PmMarket,
    *,
    context: str,
    books: dict[str, dict[str, Any]],
    quote: dict[str, Any],
) -> tuple[str | None, str | None]:
    """Write one snapshot record. Returns (snapshot_id, error)."""
    ts = now_sec()
    sid = new_snapshot_id(ts)
    err = append_snapshot(
        {
            "v": EVENT_SCHEMA_VERSION,
            "kind": "market_snapshot",
            "snapshot_id": sid,
            "context": context,
            "recorded_at": ts,
            "market_id": m.id,
            "slug": m.slug,
            "quote": quote,
            "books": books,
        },
        ts,
    )
    return (None, err) if err else (sid, None)


def latest_data_time(
    quote: dict[str, Any], books: dict[str, dict[str, Any]]
) -> int | None:
    """The newest local observation time among the inputs of a decision."""
    times = [quote.get("observed_by")] + [b.get("fetched_at") for b in books.values()]
    known = [int(t) for t in times if isinstance(t, int | float)]
    return max(known) if known else None
