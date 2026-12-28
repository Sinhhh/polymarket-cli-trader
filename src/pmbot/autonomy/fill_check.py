"""How optimistic a paper fill is: the same book, read once more a little later
(docs/roadmap/pre-p3-changes.md §4).

A paper order takes what the book shows at once; a real one arrives later. So after
each paper fill of the runtime this asks how much of it could still be had, and at
what price. Only `pmbot execution` reads the FILL_CHECK event: no size, gate or
decision does, and a check that fails changes nothing.

Paper takes nothing from the real book, so this shows how far the book moves, not the
effect of pmbot's own order. MIN_SECONDS is an assumption, not a measured delay."""

from __future__ import annotations

import sqlite3
import time
from time import sleep
from typing import Any

from ..history.store import FILL_CHECK, history_enabled, record_event
from ..polymarket.public import fetch_order_book
from ..trading.execution import simulate_paper_fill

MIN_SECONDS = 5


def check_fills(db: sqlite3.Connection, run_id: int, kind: str) -> None:
    """Check this cycle's paper fills of one kind (entry or exit), oldest first."""
    if not history_enabled():
        return
    try:
        fills = db.execute(
            "SELECT o.id, o.market_id, o.asset_id, o.action, o.bound, o.filled_shares, d.committed_at,"
            " (SELECT SUM(f.shares * f.price) / SUM(f.shares) FROM fills f WHERE f.order_ref = o.id) AS price"
            " FROM autonomy_decisions d JOIN orders o ON o.id = d.order_ref"
            " WHERE d.run_id = ? AND d.kind = ? AND d.status IN ('filled', 'partial') AND o.mode = 'paper'"
            " ORDER BY o.id",
            (run_id, kind),
        ).fetchall()
        for f in fills:
            _check(db, dict(f))
    except Exception:  # noqa: BLE001 — a report only: it never fails the step
        return


def _check(db: sqlite3.Connection, f: dict[str, Any]) -> None:
    wait = f["committed_at"] + MIN_SECONDS - time.time()
    if wait > 0:
        sleep(min(wait, MIN_SECONDS))  # never longer, whatever the clock did
    seen: dict[str, Any] = dict.fromkeys(
        ("still_fillable", "vwap", "best_bid", "best_ask", "book_at")
    )
    error = None
    try:
        book = fetch_order_book(f["asset_id"])
        est = simulate_paper_fill(book, f["action"], f["filled_shares"], f["bound"])
        seen = {
            "still_fillable": est.fillable_shares,
            "vwap": est.gross_vwap,
            "best_bid": book.best_bid,
            "best_ask": book.best_ask,
            "book_at": book.timestamp,
        }
    except Exception as e:  # noqa: BLE001 — recorded, not tried again
        error = f"{type(e).__name__}: {e}"[:200]
    record_event(
        db,
        FILL_CHECK,
        f["market_id"],
        {
            "order_ref": f["id"],
            "action": f["action"],
            "seconds": round(time.time() - f["committed_at"], 2),
            "filled_shares": f["filled_shares"],
            "fill_price": f["price"],
            **seen,
            "error": error,
        },
    )
