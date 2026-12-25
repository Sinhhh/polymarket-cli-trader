"""Shadow review: record what `pmbot review` concluded for every position, so exit
policies can later be compared with holding to resolution. Read-only with
respect to trading — this module has no path to execute_order().

Repeated observations are kept, not dropped: "still HOLD an hour later" is
information for an exit-policy replay. Each one is marked
`unchanged_since_prev` (and points at the previous event) when nothing it
depends on moved."""

from __future__ import annotations

import sqlite3
import uuid
from typing import TYPE_CHECKING, Any

from ..db import now_sec
from .snapshots import book_levels, book_record
from .store import (
    REVIEW_OBSERVATION,
    append_snapshot,
    events,
    new_snapshot_id,
    record_event,
)
from .versions import (
    EVENT_SCHEMA_VERSION,
    REVIEW_SETTING_PREFIXES,
    config_hash,
    config_snapshot,
    version_info,
)

if TYPE_CHECKING:
    from ..commands.review import FetchedBook, ReviewData, ReviewRow

# hold_edge moves smaller than this count as unchanged.
_EDGE_TOLERANCE = 0.001


def _warnings(row: ReviewRow, fetched: FetchedBook | None, paper: bool) -> list[str]:
    out = []
    if row.report_id is None:
        out.append("no research report")
    elif row.report_stale_reason:
        out.append(f"stale report: {row.report_stale_reason}")
    if row.report_id is not None and row.prob_low_held is None:
        out.append("no probability range (legacy report)")
    if row.action == "UNKNOWN":
        out.append(f"market unavailable: {row.reason}")
    if row.timing in ("IN_PLAY", "POST_END", "RESULT_PENDING"):
        out.append(f"{row.timing.lower()}: {row.timing_reason}; research is blocked")
    if fetched is not None and fetched.error:
        out.append(f"order book error: {fetched.error}")
    if row.unliquidated_shares:
        out.append(
            f"bids absorb only {row.liquidatable_shares:g}/{row.shares:g} shares"
        )
    if fetched is not None and fetched.book is not None and not fetched.book.bids:
        out.append("no bids in the book")
    if not paper:
        out.append("live fills since the last `pmbot sync` are not in the ledger")
    return out


def _same(prev: dict[str, Any], cur: dict[str, Any]) -> bool:
    """Nothing the action depends on moved: same action and report, same best bid,
    VWAP and liquidatable shares, hold edge within tolerance. The book's exchange
    timestamp is not compared — it changes on every fetch even when the book does not.
    """
    keys = ("action", "report_id", "best_bid", "gross_vwap", "liquidatable_shares")
    if any(prev.get(k) != cur[k] for k in keys):
        return False
    a, b = prev.get("hold_edge"), cur["hold_edge"]
    if a is None or b is None:
        return a is b
    return abs(a - b) < _EDGE_TOLERANCE


def _previous(
    db: sqlite3.Connection, position_id: int | None, mode: str
) -> dict[str, Any] | None:
    if position_id is None:
        return None
    for e in reversed(events(db, REVIEW_OBSERVATION)):
        p = e["payload"]
        if p.get("position_id") == position_id and p.get("mode") == mode:
            return {"event_id": e["id"], **p}
    return None


def record_review(
    db: sqlite3.Connection,
    data: ReviewData,
    books: dict[str, FetchedBook],
    *,
    paper: bool,
) -> str:
    """Record one REVIEW_OBSERVATION per row. Returns a one-line note for the user."""
    from ..commands.review import SUGGESTED_SLIPPAGE

    run_id = uuid.uuid4().hex[:12]
    mode = data.mode  # paper, live or shadow: observations of each are linked apart
    cfg = config_snapshot(REVIEW_SETTING_PREFIXES)
    versions = version_info()
    levels = book_levels()
    written, unchanged, errors = 0, 0, []
    for row in data.rows:
        asset = row.asset_id
        fetched = books.get(asset) if asset else None
        snapshot_id = None
        if fetched is not None and levels > 0:
            ts = now_sec()
            sid = new_snapshot_id(ts)
            err = append_snapshot(
                {
                    "v": EVENT_SCHEMA_VERSION,
                    "kind": "market_snapshot",
                    "snapshot_id": sid,
                    "context": "review",
                    "recorded_at": ts,
                    "market_id": row.market_id,
                    "slug": row.slug,
                    "books": {
                        row.side: book_record(
                            asset,
                            fetched.book,
                            levels=levels,
                            fetched_at=fetched.fetched_at,
                            error=fetched.error,
                        )
                    },
                },
                ts,
            )
            if err:
                errors.append(err)
            else:
                snapshot_id = sid
        decision_at = now_sec()
        data_at = fetched.fetched_at if fetched is not None else None
        payload: dict[str, Any] = {
            "run_id": run_id,
            "mode": mode,
            "observed_at": decision_at,
            "decision_at": decision_at,
            "data_at": data_at,
            "pit_ok": data_at is None or data_at <= decision_at,
            "position_id": row.position_id,
            "market_id": row.market_id,
            "slug": row.slug,
            "side": row.side,
            "asset_id": asset,
            "shares": row.shares,
            "avg_price": row.avg_price,
            "report_id": row.report_id,
            "report_created_at": row.report_created_at,
            "report_stale_reason": row.report_stale_reason,
            "model_prob_held": row.model_prob_held,
            "prob_low_held": row.prob_low_held,
            "prob_high_held": row.prob_high_held,
            "hold_edge": row.hold_edge,
            "hold_edge_low": row.hold_edge_low,
            "action": row.action,
            "reason": row.reason,
            "uncertain": row.uncertain,
            "best_bid": row.best_bid,
            "gross_vwap": row.gross_vwap,
            "net_vwap": row.net_vwap,
            "exit_fee": row.exit_fee,
            "gross_hold_edge": row.gross_hold_edge,
            "liquidatable_shares": row.liquidatable_shares,
            "unliquidated_shares": row.unliquidated_shares,
            "est_pnl_gross": row.est_pnl,
            "book_at": row.last_change_at,  # exchange timestamp of the book
            "book_fetched_at": data_at,
            "snapshot_id": snapshot_id,
            "slippage_assumption": SUGGESTED_SLIPPAGE,
            "suggested_command": row.suggested_command,
            "suggestion_blocked": row.suggestion_blocked,
            "expected_end": row.expected_end,
            "hours_to_end": row.hours_to_end,
            "timing": row.timing,
            "data_warnings": _warnings(row, fetched, paper),
            "versions": versions,
            "config": cfg,
            "config_hash": config_hash(cfg),
        }
        prev = _previous(db, row.position_id, mode)
        same = prev is not None and _same(prev, payload)
        payload["unchanged_since_prev"] = same
        payload["prev_event_id"] = prev["event_id"] if prev else None
        err = record_event(db, REVIEW_OBSERVATION, row.market_id, payload)
        if err:
            errors.append(err)
            continue
        written += 1
        unchanged += same
    note = f"Recorded {written} review observation(s) (run {run_id}"
    note += f", {unchanged} unchanged since the previous run)." if unchanged else ")."
    if errors:
        note += " Not recorded: " + "; ".join(dict.fromkeys(errors))
    return note
