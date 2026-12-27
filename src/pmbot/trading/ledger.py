"""Orders and fills: the local record of what pmbot asked for and what actually
executed. An order is an intent with a lifecycle; a fill is executed quantity.

    submitting ─► open ─► partially_filled ─► filled
        │           │            │
        │           ├────────────┴─► cancelled / expired
        ├─► rejected
        └─► unknown ─► (found by `sync`) open / partially_filled / filled
                    └► (not on the exchange after the grace period) rejected

Only fills move positions and only fills become `trades` rows. Every fill has a
unique `fill_id`, so booking the same execution twice is impossible: a repeat
is a no-op. A fill, its position change, its `trades` row and the order's
filled quantity are written in one transaction."""

from __future__ import annotations

import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal

from ..db import now_sec
from ..db.repo import (
    Row,
    apply_buy_fill,
    apply_sell_fill,
    audit,
    find_open_position,
    log_trade,
)
from .fees import UNKNOWN, FeeQuote

OrderStatus = Literal[
    "submitting",
    "open",
    "partially_filled",
    "filled",
    "cancelled",
    "rejected",
    "expired",
    "unknown",
]
TERMINAL: frozenset[str] = frozenset({"filled", "cancelled", "rejected", "expired"})
# Orders whose effect on the account is not settled locally yet.
UNRESOLVED: frozenset[str] = frozenset({"submitting", "unknown"})
NEEDS_SYNC: frozenset[str] = frozenset(
    {"submitting", "open", "partially_filled", "unknown"}
)


def current_epoch_id(db: sqlite3.Connection) -> int | None:
    """The autonomy epoch in progress (roadmap v0.11 §7.1), if any."""
    r = db.execute(
        "SELECT id FROM autonomy_epochs WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return int(r[0]) if r else None


class DatabaseBusyError(sqlite3.OperationalError):
    """Another writer held the database for the whole wait: the transaction
    never began, so nothing was written."""


@contextmanager
def atomic(db: sqlite3.Connection) -> Iterator[None]:
    """One transaction (the connection is in autocommit mode). Nests as a no-op."""
    if db.in_transaction:
        yield
        return
    try:
        db.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as e:
        if "locked" in str(e) or "busy" in str(e):
            raise DatabaseBusyError(str(e)) from e
        raise
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("COMMIT")


def _one(db: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> Row | None:
    r = db.execute(sql, params).fetchone()
    return dict(r) if r else None


def create_order(db: sqlite3.Connection, o: Row) -> int:
    """Record an order BEFORE it is submitted (status 'submitting'), so a crash or
    timeout mid-submit leaves a trace `sync` can resolve."""
    now = now_sec()
    row = {
        "intent_id": f"int-{now}-{secrets.token_hex(6)}",
        "status": "submitting",
        "filled_shares": 0.0,
        "created_at": now,
        "updated_at": now,
        **o,
    }
    cols = list(row)
    cur = db.execute(
        f"INSERT INTO orders ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
        tuple(row[c] for c in cols),
    )
    return int(cur.lastrowid or 0)


def get_order_row(db: sqlite3.Connection, ref: int) -> Row:
    row = _one(db, "SELECT * FROM orders WHERE id = ?", (ref,))
    if row is None:
        raise KeyError(f"no order {ref}")
    return row


def update_order(db: sqlite3.Connection, ref: int, **fields: Any) -> None:
    fields["updated_at"] = now_sec()
    sets = ", ".join(f"{k} = ?" for k in fields)
    db.execute(f"UPDATE orders SET {sets} WHERE id = ?", (*fields.values(), ref))


def status_for(requested: float, filled: float, *, resting: bool) -> OrderStatus:
    """The status implied by quantities: complete → filled; still on the book →
    open / partially_filled; no longer on the book with a remainder → cancelled."""
    if filled >= requested - 1e-6:
        return "filled"
    if resting:
        return "partially_filled" if filled > 1e-9 else "open"
    return "cancelled"


@dataclass
class FillBooked:
    fill_ref: int
    trade_ref: int
    shares: float
    price: float
    realized_pnl: float | None
    fee: float | None = None
    fee_source: str = "unknown"


def record_fill(
    db: sqlite3.Connection,
    order_ref: int,
    *,
    fill_id: str,
    shares: float,
    price: float,
    price_source: str,
    fee: FeeQuote | None = None,
    timestamp: int | None = None,
) -> FillBooked | None:
    """Book one execution: fill row + position + trades row + order quantity, atomically.
    Returns None (and changes nothing) when `fill_id` was already booked.
    `fee` is the fill's fee from trading/fees.py; None books it as unknown."""
    quote = fee or UNKNOWN
    if shares <= 1e-9:
        return None
    o = get_order_row(db, order_ref)
    paper = o["mode"] == "paper"
    ts = timestamp or now_sec()
    with atomic(db):
        try:
            cur = db.execute(
                "INSERT INTO fills (fill_id, order_ref, shares, price, fee, fee_source,"
                " fee_detail, price_source, mode, timestamp)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    fill_id,
                    order_ref,
                    shares,
                    price,
                    quote.fee,
                    quote.source,
                    quote.detail_json(),
                    price_source,
                    o["mode"],
                    ts,
                ),
            )
        except sqlite3.IntegrityError:
            return None  # already booked: idempotent
        fill_ref = int(cur.lastrowid or 0)
        before = float(o["filled_shares"])
        requested = float(o["requested_shares"])
        if before <= requested + 1e-6 < before + shares:
            # More than was sized and checked (a market BUY's dollar budget met
            # a better book). Booked as reported — never trimmed — and said once.
            audit(
                db,
                "ORDER_OVERFILL",
                o["market_id"],
                {
                    "order_ref": order_ref,
                    "requested_shares": requested,
                    "filled_shares": round(before + shares, 6),
                },
            )
        realized: float | None = None
        pos: Row | None
        if o["action"] == "buy":
            opened = find_open_position(db, o["market_id"], o["side"], paper) is None
            pos = apply_buy_fill(
                db,
                {
                    "market_id": o["market_id"],
                    "slug": o["slug"],
                    "question": o["question"],
                    "category": o["category"],
                    "event_id": o["event_id"],
                    "asset_id": o["asset_id"],
                    "side": o["side"],
                    "shares": shares,
                    "price": price,
                    "paper": paper,
                    "model_prob": o["model_prob"],
                    "market_prob": o["market_prob"],
                    "timestamp": ts,
                },
            )
            if opened and pos is not None:
                # The fill that opens a position names its source and epoch;
                # both stay until it closes (roadmap v0.11 §7.2).
                db.execute(
                    "UPDATE positions SET source = ?, epoch_id = ? WHERE id = ?",
                    (o["source"], current_epoch_id(db) if paper else None, pos["id"]),
                )
        else:
            pos = find_open_position(db, o["market_id"], o["side"], paper)
            basis = float(pos["shares"]) if pos else 0.0
            realized = apply_sell_fill(
                db, o["market_id"], o["side"], shares, price, paper
            )
            if shares > basis + 1e-6:
                # Tokens the ledger has no cost basis for (bought elsewhere):
                # their P&L is unknown. The fill is booked whole; realized P&L
                # covers only the shares with a basis (None if there are none).
                audit(
                    db,
                    "BASIS_UNKNOWN",
                    o["market_id"],
                    {
                        "order_ref": order_ref,
                        "mode": o["mode"],
                        "shares": shares,
                        "shares_with_basis": round(min(shares, basis), 6),
                        "shares_without_basis": round(shares - min(shares, basis), 6),
                        "price": price,
                    },
                )
        if pos is not None:
            db.execute(
                "UPDATE fills SET position_id = ? WHERE id = ?", (pos["id"], fill_ref)
            )
            # Fees are expensed when paid: accumulate them on the position.
            if quote.fee is None:
                db.execute(
                    "UPDATE positions SET fees_unknown = 1 WHERE id = ?", (pos["id"],)
                )
            else:
                db.execute(
                    "UPDATE positions SET fees = fees + ? WHERE id = ?",
                    (quote.fee, pos["id"]),
                )
        trade_ref = log_trade(
            db,
            {
                "timestamp": ts,
                "market_id": o["market_id"],
                "slug": o["slug"],
                "question": o["question"],
                "category": o["category"],
                "asset_id": o["asset_id"],
                "side": o["side"],
                "action": o["action"],
                "shares": shares,
                "price": price,
                "notional": round(shares * price, 2),
                "order_type": o["order_type"],
                "order_id": o["exchange_order_id"] or o["intent_id"],
                "status": "matched",  # a trades row is always executed quantity
                "paper": 1 if paper else 0,
                "realized_pnl": realized,
                "model_prob": o["model_prob"],
                "market_prob": o["market_prob"],
                "fee": quote.fee,
                "fee_source": quote.source,
            },
        )
        db.execute("UPDATE fills SET trade_ref = ? WHERE id = ?", (trade_ref, fill_ref))
        db.execute(
            "UPDATE orders SET filled_shares = filled_shares + ?, updated_at = ? WHERE id = ?",
            (shares, now_sec(), order_ref),
        )
    return FillBooked(
        fill_ref, trade_ref, shares, price, realized, quote.fee, quote.source
    )


class SettleRefusedError(Exception):
    """Nothing was booked. `code` is already_done, or
    settlement_without_position_update when a settlement row exists for a
    position that is still open."""

    def __init__(self, code: str, position_id: int) -> None:
        super().__init__(f"position #{position_id}: {code}")
        self.code = code


@dataclass
class Settled:
    pnl: float  # the position's lifetime realized P&L, gross of fees
    fees: float
    fees_unknown: bool


def forget_observation(db: sqlite3.Connection, market_id: str) -> None:
    """Drop a market's remembered reading once no open position needs it."""
    db.execute(
        """DELETE FROM resolution_observations WHERE market_id = ? AND NOT EXISTS
             (SELECT 1 FROM positions WHERE market_id = ? AND status = 'open')""",
        (market_id, market_id),
    )


def settle_position(
    db: sqlite3.Connection,
    position_id: int,
    payout_held: float,
    *,
    evidence: dict[str, Any] | None = None,
) -> Settled:
    """Pay out one position: `payout_held` dollars for each share of the side
    held (1, 0, or 0.5 for a split). One transaction with one settlement row per
    position, so a second settlement books nothing (roadmap v0.11.1 §2.3).
    `evidence` adds columns of the settlements row."""
    if db.in_transaction:
        # atomic() would join it, and a caller that catches an error here would
        # then commit half a settlement.
        raise RuntimeError("settle_position must run in a transaction of its own")
    payout_held = float(payout_held)
    with atomic(db):
        p = _one(db, "SELECT * FROM positions WHERE id = ?", (position_id,))
        if p is None or p["status"] != "open":
            raise SettleRefusedError("already_done", position_id)
        pnl = p["shares"] * (payout_held - p["avg_price"]) + (p["realized_pnl"] or 0)
        now = now_sec()
        payout_yes = payout_held if p["side"] == "yes" else 1 - payout_held
        row = {
            "verification": "verified",
            **(evidence or {}),
            "position_id": position_id,
            "market_id": p["market_id"],
            "payout_yes": payout_yes,
            "settled_at": now,
            "shares": p["shares"],
            "pnl": pnl,
            "source": "settle",
        }
        try:
            db.execute(
                f"INSERT INTO settlements ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                tuple(row.values()),
            )
        except sqlite3.IntegrityError as e:
            raise SettleRefusedError(
                "settlement_without_position_update", position_id
            ) from e
        changed = db.execute(
            "UPDATE positions SET status = 'settled', closed_at = ?, settled_outcome = ?,"
            " realized_pnl = ? WHERE id = ? AND status = 'open'",
            (now, payout_held, pnl, position_id),
        ).rowcount
        if changed != 1:
            raise SettleRefusedError("already_done", position_id)
        audit(
            db,
            "SETTLED",
            p["market_id"],
            {
                "position_id": position_id,
                "side": p["side"],
                "shares": p["shares"],
                "yesWon": None if payout_yes == 0.5 else payout_yes == 1,
                "payout_yes": payout_yes,
                "pnl": pnl,  # gross; fees below
                "fees": float(p["fees"] or 0),
                "fees_unknown": bool(p["fees_unknown"]),
                "paper": p["paper"] == 1,
            },
        )
        forget_observation(db, p["market_id"])
    return Settled(pnl, float(p["fees"] or 0), bool(p["fees_unknown"]))


def fills_for(db: sqlite3.Connection, order_ref: int) -> list[Row]:
    return [
        dict(r)
        for r in db.execute(
            "SELECT * FROM fills WHERE order_ref = ? ORDER BY id", (order_ref,)
        ).fetchall()
    ]


def orders_needing_sync(db: sqlite3.Connection, mode: str = "live") -> list[Row]:
    marks = ", ".join("?" for _ in NEEDS_SYNC)
    return [
        dict(r)
        for r in db.execute(
            f"SELECT * FROM orders WHERE mode = ? AND status IN ({marks}) ORDER BY id",
            (mode, *sorted(NEEDS_SYNC)),
        ).fetchall()
    ]


def unresolved_orders(
    db: sqlite3.Connection, mode: str, asset_id: str | None = None
) -> list[Row]:
    """Orders whose submission outcome is not known: they may or may not be on the exchange."""
    marks = ", ".join("?" for _ in UNRESOLVED)
    sql = f"SELECT * FROM orders WHERE mode = ? AND status IN ({marks})"
    params: list[Any] = [mode, *sorted(UNRESOLVED)]
    if asset_id is not None:
        sql += " AND asset_id = ?"
        params.append(asset_id)
    return [dict(r) for r in db.execute(sql, params).fetchall()]


def live_buys_since(db: sqlite3.Connection, ref: int) -> float:
    """Dollars live BUYs recorded after order `ref` may have cost, at their bounds."""
    v = db.execute(
        "SELECT COALESCE(SUM(requested_shares * bound), 0) FROM orders"
        " WHERE mode = 'live' AND action = 'buy' AND status != 'rejected' AND id > ?",
        (ref,),
    ).fetchone()[0]
    return float(v)


def unresolved_buy_worst_case(db: sqlite3.Connection, mode: str) -> float:
    """Dollars an unresolved BUY could have committed: its full size at its bound."""
    return sum(
        (o["requested_shares"] - o["filled_shares"]) * o["bound"]
        for o in unresolved_orders(db, mode)
        if o["action"] == "buy"
    )


def recent_orders(
    db: sqlite3.Connection, limit: int = 20, mode: str | None = None
) -> list[Row]:
    if mode is None:
        rows = db.execute(
            "SELECT * FROM orders ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM orders WHERE mode = ? ORDER BY id DESC LIMIT ?",
            (mode, limit),
        ).fetchall()
    return [dict(r) for r in rows]
