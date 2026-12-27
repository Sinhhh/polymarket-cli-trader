"""The live account stops itself (roadmap v0.12 §9): after each `sync`, some findings
turn the kill switch on. Only a person turns it off, and a finding that is still
there at the next sync turns it on again.

- An order whose outcome stays unknown, or a token on which the ledger and the wallet
  disagree, in every sync over UNSETTLED_AFTER seconds. The time runs from the first
  sync that saw it: after a long absence one reading proves nothing.
- With live.dedicated_wallet: an open order or a position pmbot did not make. A second
  host on the same wallet, or a stolen key, shows itself this way.
- With live.max_total_loss: what the account has lost in all."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..db.repo import audit
from ..trading.ledger import unresolved_orders
from ..utils.bot_config import bool_setting, num_setting
from .mandate import engage_kill_switch, kill_switch_on

UNSETTLED_AFTER = 600  # seconds
_SEEN = "live_guard"  # meta key: {finding: when a sync first saw it}


def _unsettled(
    db: sqlite3.Connection, mismatches: dict[str, str], now: int
) -> list[str]:
    row = db.execute("SELECT value FROM meta WHERE key = ?", (_SEEN,)).fetchone()
    seen: dict[str, int] = json.loads(row[0]) if row else {}
    found = {
        f"order:{o['id']}": f"the outcome of order #{o['id']} is still unknown"
        for o in unresolved_orders(db, "live")
    }
    found |= {f"asset:{a}": f"still a mismatch: {t}" for a, t in mismatches.items()}
    since = {k: seen.get(k, now) for k in found}
    if since != seen:
        db.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (_SEEN, json.dumps(since)),
        )
    return [t for k, t in found.items() if now - since[k] >= UNSETTLED_AFTER]


def _foreign_orders(db: sqlite3.Connection, open_orders: list[Any]) -> list[str]:
    """`open_orders` was read before this reads the ledger: pmbot stores an order's
    id before it sends it, so one of its own is always known here."""
    known = {
        str(r[0]).lower()
        for r in db.execute(
            "SELECT exchange_order_id FROM orders WHERE exchange_order_id IS NOT NULL"
        )
    }
    # An unresolved order without an id may be any order on its token.
    maybe = {
        o["asset_id"]
        for o in unresolved_orders(db, "live")
        if not o["exchange_order_id"]
    }
    return [
        f"an open order pmbot did not place ({o.id})"
        for o in open_orders
        if str(o.id).lower() not in known and str(o.asset_id) not in maybe
    ]


def total_pnl(db: sqlite3.Connection, wallet: list[Any]) -> float:
    """Net result of the live account: what the ledger realized by selling and by
    settlement, less the known fees, plus what the wallet's other positions, resolved
    ones included, are worth over their cost. One redeemed outside pmbot before the
    ledger settled it is in neither."""
    sold, fees = db.execute(
        "SELECT COALESCE(SUM(realized_pnl), 0), COALESCE(SUM(fee), 0)"
        " FROM trades WHERE paper = 0"
    ).fetchone()
    settled = db.execute(
        "SELECT asset_id, shares * (settled_outcome - avg_price) FROM positions"
        " WHERE paper = 0 AND status = 'settled' AND settled_outcome IS NOT NULL"
    ).fetchall()
    booked = {r[0] for r in settled}
    held = sum(
        p.current_value - p.cost_basis for p in wallet if p.asset_id not in booked
    )
    return float(sold) - float(fees) + sum(float(r[1]) for r in settled) + float(held)


def check_account(
    db: sqlite3.Connection,
    *,
    now: int,
    mismatches: dict[str, str],
    imported: list[dict[str, Any]],
    open_orders: list[Any] | None,
    wallet: list[Any] | None,
) -> str | None:
    """Turn the kill switch on if something calls for it; returns why when this call
    did. None for `open_orders` or `wallet` = not read: nothing is concluded."""
    why = _unsettled(db, mismatches, now)
    if bool_setting("live.dedicated_wallet"):
        why += _foreign_orders(db, open_orders or [])
        why += [f"a position pmbot did not open ({i['market']})" for i in imported]
    limit = num_setting("live.max_total_loss")
    if limit > 0 and wallet is not None:
        loss = -total_pnl(db, wallet)
        if loss >= limit:
            why.append(f"total loss ${loss:.2f} reached live.max_total_loss")
    if not why or kill_switch_on():
        return None
    reason = "automatic: " + "; ".join(why[:3])
    confirmed = engage_kill_switch(reason)
    audit(
        db,
        "KILL_SWITCH",
        None,
        {"on": True, "reason": reason, "confirmed": confirmed, "automatic": True},
    )
    return reason
