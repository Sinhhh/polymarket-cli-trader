"""Step 0, reconcile (roadmap v0.11 §4.4): recover what a crash left half-done.

It runs under the runtime lock, with no age threshold: no second runtime can
be writing, and another connection's uncommitted rows are invisible, so every
visible row is a committed state.

- Legacy paper orders in 'submitting' (written before v0.11, in four
  transactions) are finalised from their fills, never re-booked.
- Anything else inconsistent is an anomaly: audited (AUTONOMY_ANOMALY), shown by
  `run --status`, and it blocks entries until it is resolved.

Reconcile never creates, resubmits or replaces an order, and never edits a fill
or a position. Live orders are left to `sync`."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any

from ..db.repo import audit
from ..trading.ledger import TERMINAL, atomic, status_for, update_order

EPS = 1e-6


@dataclass
class Anomaly:
    kind: str
    detail: str
    position_id: int | None = None
    decision_id: int | None = None
    order_ref: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


@dataclass
class ReconcileResult:
    repaired: int = 0
    anomalies: list[Anomaly] = field(default_factory=list)

    def blocked_positions(self) -> set[int]:
        return {a.position_id for a in self.anomalies if a.position_id is not None}


def repair_legacy(db: sqlite3.Connection) -> int:
    """L1/L2 (no fill) → rejected; L3 (fills booked) → status from the fills."""
    n = 0
    rows = db.execute(
        "SELECT * FROM orders WHERE mode = 'paper' AND status = 'submitting' ORDER BY id"
    ).fetchall()
    for o in rows:
        with atomic(db):
            filled = float(
                db.execute(
                    "SELECT COALESCE(SUM(shares), 0) FROM fills WHERE order_ref = ?",
                    (o["id"],),
                ).fetchone()[0]
            )
            fields: dict[str, Any]
            if filled <= EPS:
                status, fields = "rejected", {
                    "status": "rejected",
                    "note": "interrupted before fill (legacy)",
                }
            else:
                status = status_for(o["requested_shares"], filled, resting=False)
                fields = {"status": status, "filled_shares": filled}
            update_order(db, o["id"], **fields)
            audit(
                db,
                "RECONCILE",
                o["market_id"],
                {
                    "order_ref": o["id"],
                    "before": {
                        "status": o["status"],
                        "filled_shares": o["filled_shares"],
                    },
                    "after": {"status": status, "filled_shares": filled},
                },
            )
        n += 1
    return n


def find_anomalies(db: sqlite3.Connection) -> list[Anomaly]:
    out: list[Anomaly] = []
    for d in db.execute(
        "SELECT id, market_id, position_id FROM autonomy_decisions WHERE status = 'pending'"
    ):
        out.append(
            Anomaly(
                "pending_decision",
                f"decision #{d['id']} is pending",
                d["position_id"],
                d["id"],
            )
        )
    terminal = ", ".join(f"'{s}'" for s in sorted(TERMINAL))
    for d in db.execute(
        f"""SELECT d.id, d.position_id, o.id AS ref, o.status FROM autonomy_decisions d
            JOIN orders o ON o.id = d.order_ref WHERE o.status NOT IN ({terminal})"""
    ):
        out.append(
            Anomaly(
                "decision_order_not_final",
                f"decision #{d['id']}: order #{d['ref']} is {d['status']}",
                d["position_id"],
                d["id"],
                d["ref"],
            )
        )
    for o in db.execute(
        """SELECT o.id, o.filled_shares, COALESCE(SUM(f.shares), 0) AS s FROM orders o
           LEFT JOIN fills f ON f.order_ref = o.id WHERE o.mode = 'paper'
           GROUP BY o.id HAVING ABS(o.filled_shares - s) > ?""",
        (EPS,),
    ):
        out.append(
            Anomaly(
                "order_fills_mismatch",
                f"order #{o['id']}: filled_shares {o['filled_shares']:g} ≠ fills {o['s']:g}",
                order_ref=o["id"],
            )
        )
    for p in db.execute(
        "SELECT * FROM positions WHERE paper = 1 AND status = 'open' AND source = 'runtime'"
    ):
        held = position_fill_shares(db, p)
        if abs(held - p["shares"]) > EPS:
            out.append(
                Anomaly(
                    "position_fills_mismatch",
                    f"position #{p['id']}: {p['shares']:g} shares ≠ fills {held:g}",
                    position_id=p["id"],
                )
            )
    return out


def position_fill_shares(db: sqlite3.Connection, p: Any) -> float:
    """Shares the fills of a position add up to: buys minus sells on its market
    and side, in paper, since it opened."""
    r = db.execute(
        """SELECT COALESCE(SUM(CASE o.action WHEN 'buy' THEN f.shares ELSE -f.shares END), 0)
           FROM fills f JOIN orders o ON o.id = f.order_ref
           WHERE o.mode = 'paper' AND o.market_id = ? AND o.side = ? AND f.timestamp >= ?""",
        (p["market_id"], p["side"], p["opened_at"]),
    ).fetchone()
    return float(r[0])


def reconcile(db: sqlite3.Connection) -> ReconcileResult:
    r = ReconcileResult(repaired=repair_legacy(db))
    r.anomalies = find_anomalies(db)
    for a in r.anomalies:
        audit(db, "AUTONOMY_ANOMALY", None, a.to_dict())
    return r
