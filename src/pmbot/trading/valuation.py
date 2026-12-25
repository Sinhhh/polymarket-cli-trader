"""What the open paper positions would pay if sold into the bids now, less the
taker fee of that sale (roadmap v0.11.1 §7). Shares the bids cannot take add 0.

A mark that cannot be fetched is unknown: never the last price, never the cost.
The account then has no value, and nothing is opened until it has one again."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any

from ..db import now_sec
from ..db.repo import get_open_positions
from ..polymarket.public import fetch_order_book
from ..polymarket.types import FeeParams
from ..utils.bot_config import num_setting
from .fees import params_from_json
from .liquidation import estimate_liquidation


@dataclass
class Valuation:
    value: float | None  # None: at least one mark is unknown
    fee_incomplete: bool = False
    problem: str | None = None
    mark_ids: list[int] = field(default_factory=list)
    values: dict[int, float] = field(default_factory=dict)  # by position id


def position_fee_schedule(
    db: sqlite3.Connection, pos: dict[str, Any]
) -> FeeParams | None:
    """The market's schedule as stored with this position's latest order."""
    r = db.execute(
        """SELECT fee_schedule FROM orders WHERE market_id = ? AND side = ? AND mode = 'paper'
             AND fee_schedule IS NOT NULL ORDER BY id DESC LIMIT 1""",
        (pos["market_id"], pos["side"]),
    ).fetchone()
    return params_from_json(r[0]) if r else None


def _mark(db: sqlite3.Connection, pos: dict[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = {
        "position_id": pos["id"],
        "shares": pos["shares"],
        "covered_shares": None,
        "value": None,
        "exit_fee": None,
        "last_change_at": None,
        "error": None,
    }
    try:
        book = fetch_order_book(pos["asset_id"])
    except Exception as e:  # noqa: BLE001 — any failure means an unknown value
        row["error"] = f"{type(e).__name__}: {e}"[:200]
    else:
        est = estimate_liquidation(
            book, pos["shares"], fee=position_fee_schedule(db, pos)
        )
        row["covered_shares"] = est.liquidatable_shares
        row["exit_fee"] = est.exit_fee
        row["value"] = est.gross_proceeds - (est.exit_fee or 0.0)
        row["last_change_at"] = book.timestamp
    row["marked_at"] = now_sec()
    cur = db.execute(
        f"INSERT INTO position_marks ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
        tuple(row.values()),
    )
    return {**row, "id": cur.lastrowid}


def value_positions(db: sqlite3.Connection) -> Valuation:
    """Mark every open paper position. A mark is used again while it is younger
    than `risk.max_mark_age_seconds` and the position holds the same shares."""
    out = Valuation(0.0)
    max_age = num_setting("risk.max_mark_age_seconds")
    failed = []
    for pos in get_open_positions(db, True):
        last = db.execute(
            "SELECT * FROM position_marks WHERE position_id = ? ORDER BY id DESC LIMIT 1",
            (pos["id"],),
        ).fetchone()
        if (
            last is not None
            and last["value"] is not None
            and abs(last["shares"] - pos["shares"]) < 1e-6
            and 0 <= now_sec() - last["marked_at"] <= max_age
        ):
            m = dict(last)
        else:
            m = _mark(db, pos)
        if m["value"] is None:
            failed.append(f"{pos['slug'] or pos['market_id']}: {m['error']}")
            continue
        out.mark_ids.append(int(m["id"]))
        out.values[int(pos["id"])] = float(m["value"])
        out.fee_incomplete |= m["exit_fee"] is None
    if failed:
        out.value = None
        out.problem = f"the paper account's value is unknown ({'; '.join(failed)})"
    else:
        out.value = sum(out.values.values())
    return out
