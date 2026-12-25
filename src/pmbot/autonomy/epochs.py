"""Epochs: the conditions the runtime P&L is measured under (roadmap v0.11 §7).

An epoch starts when autonomy.paper is turned on, and whenever a guarded setting
(utils/bot_config), the model, the prompts or STRATEGY_VERSION changes while it is
on. The kill switch does not: it stops buying, not how decisions are made. The
runtime checks at the start of every cycle. An epoch is `evidence` only when
autonomy.evidence_plan holds the hash of the approved plan; without one it is a
`rehearsal`, and no result from it counts (roadmap v0.11.1 §10.2). A position's P&L belongs to the
epoch whose BUY fill opened it (positions.epoch_id), wherever it closes."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from ..db import now_sec
from ..db.repo import audit, get_open_positions
from ..utils.bot_config import (
    RESEARCH_BUDGET,
    bool_setting,
    get_bot_setting,
    guarded_settings,
)


def epoch_values() -> dict[str, Any]:
    from ..history.versions import STRATEGY_VERSION, role_hashes, search_hash
    from ..llm.providers import current_model

    return {
        **guarded_settings(),
        "model": current_model(),  # the setting may be empty and .env decide
        "strategy_version": STRATEGY_VERSION,
        "prompt_hashes": role_hashes(),
        "search_hash": search_hash(),
    }


def epoch_is_current(db: sqlite3.Connection) -> bool:
    """Whether the epoch in progress, if any, was started under what is set now."""
    e = open_epoch(db)
    return e is None or e["settings_hash"] == settings_hash(epoch_values())


EVIDENCE_FROM = 4  # epochs of an older strategy version are never evidence


def evidence_plan(settings_json: str) -> str | None:
    """The approved plan an epoch was started under, or None: a rehearsal."""
    try:
        values = json.loads(settings_json)
        major = int(str(values["strategy_version"]).lstrip("v").split(".")[0])
        plan = values.get("autonomy.evidence_plan")
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return str(plan) if plan and major >= EVIDENCE_FROM else None


_BUDGET = "autonomy_research_budget"  # meta key: the values this epoch last ran with


def _note_budget(db: sqlite3.Connection, epoch_id: int) -> None:
    """Record a research budget that changed within an epoch. It starts no epoch,
    but it changes which markets are looked at, so a result must report it."""
    now = {k: get_bot_setting(k) for k in RESEARCH_BUDGET}
    r = db.execute("SELECT value FROM meta WHERE key = ?", (_BUDGET,)).fetchone()
    last = json.loads(r[0]) if r else {}
    old = last.get("values") or {}
    if last.get("epoch_id") == epoch_id:
        changed = {k: [old.get(k), v] for k, v in now.items() if old.get(k) != v}
        if not changed:
            return
        audit(
            db,
            "RESEARCH_BUDGET_CHANGED",
            None,
            {"epoch_id": epoch_id, "changed": changed},
        )
    db.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        (_BUDGET, json.dumps({"epoch_id": epoch_id, "values": now})),
    )


def _budget_changes(db: sqlite3.Connection) -> dict[int, int]:
    out: dict[int, int] = {}
    for (payload,) in db.execute(
        "SELECT payload FROM audit_log WHERE type = 'RESEARCH_BUDGET_CHANGED'"
    ):
        e = json.loads(payload)["epoch_id"]
        out[e] = out.get(e, 0) + 1
    return out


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
    audit(
        db,
        "AUTONOMY_EPOCH_STARTED",
        None,
        {
            "epoch_id": epoch_id,
            "evidence_plan": values.get("autonomy.evidence_plan") or None,
            "research_budget": {k: get_bot_setting(k) for k in RESEARCH_BUDGET},
        },
    )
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
            epoch_id = int(current["id"])
        else:
            if current is not None:
                _end(db, int(current["id"]), "settings changed")
            epoch_id = _start(db, values)
        _note_budget(db, epoch_id)
        return epoch_id


# --- P&L by epoch ------------------------------------------------------------------


@dataclass
class EpochPnl:
    epoch_id: int
    started_at: int
    ended_at: int | None
    end_reason: str | None
    kind: str = "rehearsal"  # or "evidence"
    evidence_plan: str | None = None
    budget_changes: int = 0  # research budgets changed while it ran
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
    budget = _budget_changes(db)
    for e in db.execute("SELECT * FROM autonomy_epochs ORDER BY id DESC"):
        plan = evidence_plan(e["settings_json"])
        r = EpochPnl(
            e["id"],
            e["started_at"],
            e["ended_at"],
            e["end_reason"],
            kind="evidence" if plan else "rehearsal",
            evidence_plan=plan,
            budget_changes=budget.get(e["id"], 0),
        )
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
