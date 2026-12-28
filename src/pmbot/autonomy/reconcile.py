"""Step 0, reconcile (roadmap v0.11 §4.4): recover what a crash left half-done.

It runs under the runtime lock, with no age threshold: no second runtime can
be writing, and another connection's uncommitted rows are invisible, so every
visible row is a committed state.

- Legacy paper orders in 'submitting' (written before v0.11, in four
  transactions) are finalised from their fills, never re-booked.
- Anything else inconsistent is an anomaly: audited (AUTONOMY_ANOMALY), shown by
  `run --status`, and it blocks entries until it is resolved (live positions
  are reported too, but only block when the paper account is affected).

Reconcile never creates, resubmits or replaces an order, and never edits a fill
or a position. Live orders are left to `sync`."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any

from ..db.repo import audit
from ..db.schema import legacy_unmapped
from ..eval.settle import conflicted_markets
from ..trading.ledger import TERMINAL, atomic, status_for, update_order

EPS = 1e-6
PNL_EPS = 1e-3  # dollars


@dataclass
class Anomaly:
    kind: str
    detail: str
    position_id: int | None = None
    decision_id: int | None = None
    order_ref: int | None = None
    blocks_entries: bool = True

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
    return out + _settlement_anomalies(db) + _pnl_anomalies(db)


def _settlement_anomalies(db: sqlite3.Connection) -> list[Anomaly]:
    """A settlement row exists if and only if its position is settled, except for
    positions settled before v13 whose payout the migration could not tell."""
    out = []
    unmapped = legacy_unmapped(db)
    for p in db.execute(
        """SELECT p.id, p.paper, p.status, s.id AS settlement FROM positions p
           LEFT JOIN settlements s ON s.position_id = p.id
           WHERE (p.status = 'settled') != (s.id IS NOT NULL) ORDER BY p.id"""
    ):
        if p["settlement"] is not None:
            kind = "settlement_without_position_update"
            detail = f"position #{p['id']} is {p['status']} but has a settlement"
        elif p["id"] in unmapped:
            kind = "legacy_unmapped"
            detail = (
                f"position #{p['id']} was settled before 0.11.1 with an unclear payout"
            )
        else:
            kind = "position_without_settlement"
            detail = f"position #{p['id']} is settled but has no settlement row"
        out.append(
            Anomaly(kind, detail, position_id=p["id"], blocks_entries=p["paper"] == 1)
        )
    for market, c in conflicted_markets(db).items():
        out.append(
            Anomaly(
                "resolution_conflict",
                f"market {market} now pays {c.get('payout_yes')} a YES share, but was settled at "
                + ", ".join(f"{b:g}" for b in c.get("booked") or []),
            )
        )
    return out


def _pnl_anomalies(db: sqlite3.Connection) -> list[Anomaly]:
    """The realized P&L of a finished paper position must be its fills plus its
    settlement. Positions whose fills are not all linked (from before v13) cannot
    be checked and are skipped."""
    out = []
    for p in db.execute(
        """SELECT p.id, p.realized_pnl, p.side, s.shares, s.payout_yes,
                  SUM(CASE o.action WHEN 'buy' THEN f.shares ELSE -f.shares END) AS net,
                  SUM(CASE o.action WHEN 'buy' THEN -1 ELSE 1 END * f.shares * f.price) AS cash
           FROM positions p
           JOIN fills f ON f.position_id = p.id JOIN orders o ON o.id = f.order_ref
           LEFT JOIN settlements s ON s.position_id = p.id
           WHERE p.paper = 1 AND (p.status = 'closed' OR (p.status = 'settled' AND s.id IS NOT NULL))
           GROUP BY p.id"""
    ):
        left = float(p["shares"] or 0)
        if abs(p["net"] - left) > 10 * EPS:
            continue
        paid = 0.0
        if left:
            paid = p["payout_yes"] if p["side"] == "yes" else 1 - p["payout_yes"]
        want, have = p["cash"] + left * paid, float(p["realized_pnl"] or 0)
        if abs(want - have) > PNL_EPS:
            out.append(
                Anomaly(
                    "realized_pnl_mismatch",
                    f"position #{p['id']}: realized ${have:.2f} ≠ ${want:.2f} from its fills and settlement",
                    position_id=p["id"],
                )
            )
    return out


def position_fill_shares(db: sqlite3.Connection, p: Any) -> float:
    """Shares the fills of a position add up to, buys minus sells: the fills linked
    to it, and any from before links existed (v0.11.1 §6.4) that are on its market
    and side since it opened."""
    r = db.execute(
        """SELECT COALESCE(SUM(CASE o.action WHEN 'buy' THEN f.shares ELSE -f.shares END), 0)
           FROM fills f JOIN orders o ON o.id = f.order_ref
           WHERE o.mode = 'paper' AND (f.position_id = ? OR (
             f.position_id IS NULL AND o.market_id = ? AND o.side = ? AND f.timestamp >= ?))""",
        (p["id"], p["market_id"], p["side"], p["opened_at"]),
    ).fetchone()
    return float(r[0])


def reconcile(db: sqlite3.Connection) -> ReconcileResult:
    r = ReconcileResult(repaired=repair_legacy(db))
    r.anomalies = find_anomalies(db)
    for a in r.anomalies:
        audit(db, "AUTONOMY_ANOMALY", None, a.to_dict())
    return r
