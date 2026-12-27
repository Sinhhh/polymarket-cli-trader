"""Settlement sync: find markets we hold (locally) or have scored that have
resolved, then settle positions and label edge history with the outcome. This
feeds calibration and the backtest.

Money is booked only on a result the exchange has verified, at what it pays
(roadmap v0.11.1 §2). A verified market is not always at its payout price, so
1/0 settles at once, 0.5/0.5 on a second reading a day later, and anything else
waits."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Literal

from ..db import now_sec
from ..db.repo import (
    audit,
    get_open_positions,
    mark_edges_resolved,
    unresolved_edge_markets,
)
from ..history.events import record_resolution, resolution_verification
from ..history.store import events, history_enabled
from ..polymarket.public import fetch_markets_by_ids
from ..polymarket.types import PmMarket
from ..trading.ledger import (
    SettleRefusedError,
    atomic,
    forget_observation,
    settle_position,
)
from ..utils.network import TRIES, NetworkError, read_patiently

SPLIT_CONFIRM_SECONDS = 24 * 3600
UNCLEAR_ALERT_SECONDS = 72 * 3600
_PRICE_EPS = 0.001

Reading = float | Literal["split", "unclear", "wait"]


def payout_reading(m: PmMarket) -> Reading:
    """What one YES share pays: 1.0 or 0.0 when that is settled, else "split"
    (0.5, once confirmed), "unclear" (verified, but not at a payout price) or
    "wait" (not closed, or not verified by the exchange)."""
    if resolution_verification(m) != "verified":
        return "wait"
    y, n = m.yes.price, m.no.price
    if y is None or n is None:
        return "unclear"

    def at(yes: float) -> bool:
        return abs(y - yes) <= _PRICE_EPS and abs(n - (1 - yes)) <= _PRICE_EPS

    if at(1):
        return 1.0
    if at(0):
        return 0.0
    return "split" if at(0.5) else "unclear"


def resolved_yes(m: PmMarket) -> bool | None:
    """Who won, by closed-market prices alone: True if YES snapped to 1, False
    if NO did. Good enough to label edge history, never to book money."""
    if not m.closed:
        return None
    y, n = m.yes.price, m.no.price
    if y is not None and y >= 0.99 and (n is None or n <= 0.01):
        return True
    if y is not None and y <= 0.01 and (n is None or n >= 0.99):
        return False
    return None


def _fetch_closed(ids: list[str]) -> list[PmMarket]:
    res = fetch_markets_by_ids(ids, closed=True)
    if res.error:
        kind = NetworkError if res.no_answer else RuntimeError
        raise kind(f"Could not fetch markets: {res.error}")
    return list(res.markets.values())


@dataclass
class SettleSummary:
    checked: int
    positions_settled: int = 0
    edges_resolved: int = 0
    realized_pnl: float = 0.0  # net of the settled positions' known fees
    fees: float = 0.0
    fees_unknown: int = 0  # settled positions with fills of unknown fee
    # Verified outcomes recorded as RESOLUTION events (history), and outcomes
    # seen only through closed-market prices, which are not recorded.
    resolutions_recorded: int = 0
    resolutions_unverified: int = 0
    already_settled: int = 0  # settled by another process meanwhile
    splits_waiting: int = 0  # 0.5/0.5, not yet confirmed by a second reading
    unclear: int = 0  # verified, but not at a payout price
    conflicts: int = 0  # markets now paying something else than was booked
    network_retries: int = 0  # tries that got no answer before one did


def _forecast_markets_without_resolution(db: sqlite3.Connection) -> list[str]:
    """Markets pmbot has forecast whose outcome is not yet recorded, so outcomes
    get collected even where pmbot holds no position."""
    rows = db.execute(
        """SELECT DISTINCT market_id FROM research_reports
           WHERE market_id NOT IN (SELECT market_id FROM audit_log
                                   WHERE type = 'RESOLUTION' AND market_id IS NOT NULL)"""
    ).fetchall()
    return sorted(str(r[0]) for r in rows)


def _observe(db: sqlite3.Connection, m: PmMarket, reading: str) -> bool:
    """Remember a split or unclear reading between runs. True when it confirms a
    split. Times are pmbot's own clock when Gamma answered."""
    now = now_sec()
    with atomic(db):
        r = db.execute(
            "SELECT * FROM resolution_observations WHERE market_id = ?", (m.id,)
        ).fetchone()
        same = r is not None and r["reading"] == reading and now >= r["first_seen_at"]
        first = int(r["first_seen_at"]) if same else now
        alerted = r["alerted_at"] if same else None
        if (
            reading == "unclear"
            and alerted is None
            and now - first >= UNCLEAR_ALERT_SECONDS
        ):
            alerted = now
            audit(
                db,
                "SETTLEMENT_UNCLEAR",
                m.id,
                {
                    "first_seen_at": first,
                    "yes_price": m.yes.price,
                    "no_price": m.no.price,
                    "resolution_status": m.resolution_status,
                    "uma_resolution_status": m.uma_resolution_status,
                },
            )
        db.execute(
            """INSERT OR REPLACE INTO resolution_observations
                 (market_id, reading, first_seen_at, last_seen_at, seen_count, yes_price, no_price, alerted_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                m.id,
                reading,
                first,
                now,
                int(r["seen_count"]) + 1 if same else 1,
                m.yes.price,
                m.no.price,
                alerted,
            ),
        )
    return reading == "split" and same and now - first >= SPLIT_CONFIRM_SECONDS


def conflicted_markets(db: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Markets whose last RESOLUTION_CONFLICT audit still stands."""
    out: dict[str, dict[str, Any]] = {}
    for e in events(db, "RESOLUTION_CONFLICT"):
        if e["payload"].get("resolved"):
            out.pop(e["market_id"], None)
        else:
            out[e["market_id"]] = e["payload"]
    return out


def _conflicts(db: sqlite3.Connection, market_id: str, payout: float) -> bool:
    """Whether positions of this market were settled at another payout. Audited
    when it starts and when it ends; the ledger is never changed."""
    booked = [
        float(r[0])
        for r in db.execute(
            "SELECT DISTINCT payout_yes FROM settlements WHERE market_id = ?",
            (market_id,),
        )
    ]
    conflict = any(b != payout for b in booked)
    if conflict != (market_id in conflicted_markets(db)):
        audit(
            db,
            "RESOLUTION_CONFLICT",
            market_id,
            {"booked": booked, "payout_yes": payout, "resolved": not conflict},
        )
    return conflict


def _first_seen(db: sqlite3.Connection, market_id: str) -> int:
    r = db.execute(
        "SELECT first_seen_at FROM resolution_observations WHERE market_id = ?",
        (market_id,),
    ).fetchone()
    return int(r[0]) if r else now_sec()


def sync_settlements(db: sqlite3.Connection, *, patient: bool = False) -> SettleSummary:
    """Record outcomes and pay what is settled. `patient` waits out a short
    network failure: for the runtime, not for someone at the terminal."""
    open_ = get_open_positions(db)
    edge_markets = {e["market_id"] for e in unresolved_edge_markets(db)}
    record = history_enabled()
    forecast_ids = _forecast_markets_without_resolution(db) if record else []
    ids = list(
        dict.fromkeys(
            [p["market_id"] for p in open_] + sorted(edge_markets) + forecast_ids
        )
    )
    summary = SettleSummary(checked=len(ids))
    if patient:
        try:
            closed, summary.network_retries = read_patiently(lambda: _fetch_closed(ids))
        except NetworkError as e:
            raise NetworkError(f"{e} ({TRIES} tries)") from e
    else:
        closed = _fetch_closed(ids)
    for m in closed:
        if m.event_id:
            db.execute(
                "UPDATE research_reports SET event_id = ? WHERE market_id = ? AND event_id IS NULL",
                (m.event_id, m.id),
            )
        reading = payout_reading(m)
        if reading == "wait":
            db.execute(
                "DELETE FROM resolution_observations WHERE market_id = ?", (m.id,)
            )
            yes = resolved_yes(m)
            if yes is not None:
                summary.resolutions_unverified += record
                if m.id in edge_markets:
                    mark_edges_resolved(db, m.id, yes)
                    summary.edges_resolved += 1
            continue
        if isinstance(reading, str):
            if not _observe(db, m, reading):
                summary.splits_waiting += reading == "split"
                summary.unclear += reading == "unclear"
                continue
            reading = 0.5
        payout = reading
        if _conflicts(db, m.id, payout):
            summary.conflicts += 1
            continue
        if record and record_resolution(db, m, payout) is None:
            summary.resolutions_recorded += 1
        evidence = {
            "resolution_status": m.resolution_status,
            "uma_resolution_status": m.uma_resolution_status,
            "closed_time": m.closed_time,
            "first_seen_at": _first_seen(db, m.id),
        }
        for p in (x for x in open_ if x["market_id"] == m.id):
            held = payout if p["side"] == "yes" else 1 - payout
            try:
                s = settle_position(db, p["id"], held, evidence=evidence)
            except SettleRefusedError as e:
                # Settled elsewhere since the list was read, or an anomaly that
                # reconcile reports. Either way nothing was booked here.
                summary.already_settled += e.code == "already_done"
                continue
            summary.positions_settled += 1
            summary.realized_pnl += s.pnl - s.fees
            summary.fees += s.fees
            summary.fees_unknown += s.fees_unknown
        forget_observation(db, m.id)
        if m.id in edge_markets:
            mark_edges_resolved(db, m.id, None if payout == 0.5 else payout == 1)
            summary.edges_resolved += 1
    return summary
