"""Epochs: the conditions the runtime P&L is measured under (roadmap v0.11 §7).

An epoch starts when autonomy.paper is turned on, and whenever a guarded setting
(utils/bot_config), the model, the prompts or STRATEGY_VERSION changes while it is
on. The kill switch does not: it stops buying, not how decisions are made. The
runtime checks at the start of every cycle. A position's P&L belongs to the
epoch whose BUY fill opened it (positions.epoch_id), wherever it closes."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from ..db import now_sec
from ..db.repo import audit, get_open_positions
from ..utils.bot_config import bool_setting, guarded_settings


def epoch_values() -> dict[str, Any]:
    from ..history.versions import STRATEGY_VERSION, role_hashes
    from ..llm.providers import current_model

    return {
        **guarded_settings(),
        "model": current_model(),  # the setting may be empty and .env decide
        "strategy_version": STRATEGY_VERSION,
        "prompt_hashes": role_hashes(),
    }


def epoch_is_current(db: sqlite3.Connection) -> bool:
    """Whether the epoch in progress, if any, was started under what is set now."""
    e = open_epoch(db)
    return e is None or e["settings_hash"] == settings_hash(epoch_values())


def settings_hash(values: dict[str, Any]) -> str:
    blob = json.dumps(values, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def open_epoch(db: sqlite3.Connection) -> sqlite3.Row | None:
    row: sqlite3.Row | None = db.execute(
        "SELECT * FROM autonomy_epochs WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row


def _end(db: sqlite3.Connection, epoch_id: int, reason: str) -> None:
    db.execute(
        "UPDATE autonomy_epochs SET ended_at = ?, end_reason = ? WHERE id = ?",
        (now_sec(), reason, epoch_id),
    )
    audit(db, "AUTONOMY_EPOCH_ENDED", None, {"epoch_id": epoch_id, "reason": reason})


def _start(db: sqlite3.Connection, values: dict[str, Any]) -> int:
    from ..trading.bankroll import paper_balance

    inventory = [
        {
            "id": p["id"],
            "market_id": p["market_id"],
            "side": p["side"],
            "shares": p["shares"],
            "avg_price": p["avg_price"],
            "source": p.get("source"),
            "epoch_id": p.get("epoch_id"),
        }
        for p in get_open_positions(db, True)
    ]
    cur = db.execute(
        """INSERT INTO autonomy_epochs (started_at, settings_hash, settings_json, bankroll, cash, inventory_json)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            now_sec(),
            settings_hash(values),
            json.dumps(values, sort_keys=True, default=str),
            float(values.get("paper.bankroll") or 0),
            paper_balance(db).cash,
            json.dumps(inventory),
        ),
    )
    epoch_id = int(cur.lastrowid or 0)
    audit(db, "AUTONOMY_EPOCH_STARTED", None, {"epoch_id": epoch_id})
    return epoch_id


def sync_epoch(db: sqlite3.Connection) -> int | None:
    """Start, rotate or end the epoch to match the settings now. Returns the
    epoch in progress (None while autonomy is off)."""
    from ..trading.ledger import atomic

    with atomic(db):
        current = open_epoch(db)
        if not bool_setting("autonomy.paper"):
            if current is not None:
                _end(db, int(current["id"]), "autonomy turned off")
            return None
        values = epoch_values()
        if current is not None and current["settings_hash"] == settings_hash(values):
            return int(current["id"])
        if current is not None:
            _end(db, int(current["id"]), "settings changed")
        return _start(db, values)


# --- P&L by epoch ------------------------------------------------------------------


@dataclass
class EpochPnl:
    epoch_id: int
    started_at: int
    ended_at: int | None
    end_reason: str | None
    positions: int = 0
    open_positions: int = 0
    realized: float = 0.0
    unrealized: float = 0.0
    fees: float = 0.0
    # Excluded from the evidence figures above (§8.3), counted here.
    excluded_fees_unknown: int = 0
    excluded_anomaly: int = 0
    fills: int = 0
    slippage_pp: list[float] = field(default_factory=list)

    @property
    def final(self) -> bool:
        return self.ended_at is not None and self.open_positions == 0


def epoch_pnl(
    db: sqlite3.Connection,
    marks: dict[int, float] | None = None,
    anomalous: set[int] | None = None,
) -> list[EpochPnl]:
    """Runtime P&L per epoch, newest first, from the positions it opened
    (source 'runtime', epoch_id N), wherever they closed. `marks` maps an open
    position id to the review's walked bid per share (unrealized at that price;
    unmarked open positions count 0). Positions with an unknown fee or an
    anomaly are counted and left out."""
    marks, anomalous = marks or {}, anomalous or set()
    out = []
    for e in db.execute("SELECT * FROM autonomy_epochs ORDER BY id DESC"):
        r = EpochPnl(e["id"], e["started_at"], e["ended_at"], e["end_reason"])
        for p in db.execute(
            "SELECT * FROM positions WHERE paper = 1 AND source = 'runtime' AND epoch_id = ?",
            (e["id"],),
        ):
            r.positions += 1
            is_open = p["status"] == "open"
            r.open_positions += is_open
            if p["fees_unknown"]:
                r.excluded_fees_unknown += 1
                continue
            if p["id"] in anomalous:
                r.excluded_anomaly += 1
                continue
            r.realized += float(p["realized_pnl"] or 0)
            r.fees += float(p["fees"] or 0)
            if is_open and p["id"] in marks:
                r.unrealized += (marks[p["id"]] - p["avg_price"]) * p["shares"]
        for d in db.execute(
            """SELECT d.decision_vwap, o.id AS ref FROM autonomy_decisions d
               JOIN orders o ON o.id = d.order_ref
               WHERE d.epoch_id = ? AND d.decision_vwap IS NOT NULL AND d.status IN ('filled','partial')""",
            (e["id"],),
        ):
            f = db.execute(
                "SELECT SUM(shares * price), SUM(shares) FROM fills WHERE order_ref = ?",
                (d["ref"],),
            ).fetchone()
            if f[1]:
                r.fills += 1
                r.slippage_pp.append(abs(f[0] / f[1] - d["decision_vwap"]) * 100)
        out.append(r)
    return out
