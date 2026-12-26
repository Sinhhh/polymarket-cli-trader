"""Data-access helpers. Every function takes the connection explicitly so tests
can pass create_db(':memory:'). Rows come back as plain dicts."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Literal, NotRequired, TypedDict

from . import now_sec, start_of_utc_day

Row = dict[str, Any]


def _all(db: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[Row]:
    return [dict(r) for r in db.execute(sql, params).fetchall()]


def _one(db: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> Row | None:
    r = db.execute(sql, params).fetchone()
    return dict(r) if r is not None else None


# ── Audit ────────────────────────────────────────────────────────────────────
def audit(
    db: sqlite3.Connection, type_: str, market_id: str | None, payload: Any
) -> None:
    db.execute(
        "INSERT INTO audit_log (timestamp, type, market_id, payload) VALUES (?, ?, ?, ?)",
        (now_sec(), type_, market_id, json.dumps(payload, default=str)),
    )


# ── Edges ────────────────────────────────────────────────────────────────────
def insert_edge(db: sqlite3.Connection, e: Row) -> int:
    cur = db.execute(
        """INSERT INTO edge_history (market_id, slug, question, category, end_date, timestamp, model_prob, market_prob, edge, confidence, report_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            e["market_id"],
            e.get("slug"),
            e.get("question"),
            e.get("category"),
            e.get("end_date"),
            e["timestamp"],
            e["model_prob"],
            e["market_prob"],
            e["edge"],
            e["confidence"],
            e.get("report_id"),
        ),
    )
    return int(cur.lastrowid or 0)


def edges_since(db: sqlite3.Connection, since: int) -> list[Row]:
    return _all(
        db,
        "SELECT * FROM edge_history WHERE timestamp >= ? ORDER BY timestamp ASC, id ASC",
        (since,),
    )


def latest_edges(db: sqlite3.Connection, limit: int = 50) -> list[Row]:
    return _all(
        db,
        """SELECT e.* FROM edge_history e
           JOIN (SELECT market_id, MAX(timestamp) AS ts FROM edge_history GROUP BY market_id) m
             ON m.market_id = e.market_id AND m.ts = e.timestamp
           ORDER BY ABS(e.edge) DESC LIMIT ?""",
        (limit,),
    )


def unresolved_edge_markets(db: sqlite3.Connection) -> list[Row]:
    return _all(
        db,
        "SELECT DISTINCT market_id, slug FROM edge_history"
        " WHERE resolved_outcome IS NULL AND resolved_at IS NULL",
    )


def mark_edges_resolved(
    db: sqlite3.Connection, market_id: str, yes_won: bool | None
) -> None:
    """Label a market's edges with who won. None is a split: resolved, with no
    winner to score against."""
    db.execute(
        "UPDATE edge_history SET resolved_outcome = ?, resolved_at = ? WHERE market_id = ? AND resolved_outcome IS NULL",
        (None if yes_won is None else int(yes_won), now_sec(), market_id),
    )


# ── Trades ───────────────────────────────────────────────────────────────────
_TRADE_COLS = (
    "timestamp",
    "market_id",
    "slug",
    "question",
    "category",
    "asset_id",
    "side",
    "action",
    "shares",
    "price",
    "notional",
    "order_type",
    "order_id",
    "status",
    "paper",
    "realized_pnl",
    "model_prob",
    "market_prob",
    "fee",
    "fee_source",
)


def log_trade(db: sqlite3.Connection, t: Row) -> int:
    t = {**t, "fee_source": t.get("fee_source") or "unknown"}
    cur = db.execute(
        f"INSERT INTO trades ({', '.join(_TRADE_COLS)}) VALUES ({', '.join('?' for _ in _TRADE_COLS)})",
        tuple(t.get(k) for k in _TRADE_COLS),
    )
    return int(cur.lastrowid or 0)


def recent_trades(
    db: sqlite3.Connection, limit: int = 20, paper: bool | None = None
) -> list[Row]:
    if paper is None:
        return _all(
            db,
            "SELECT * FROM trades ORDER BY timestamp DESC, id DESC LIMIT ?",
            (limit,),
        )
    return _all(
        db,
        "SELECT * FROM trades WHERE paper = ? ORDER BY timestamp DESC, id DESC LIMIT ?",
        (1 if paper else 0, limit),
    )


@dataclass
class FeesPaid:
    """Fees of the fills in a period. `total` sums the known fees; `unknown`
    counts fills whose fee is unknown (not included, never assumed 0)."""

    total: float = 0.0
    fills: int = 0
    estimated: int = 0
    actual: int = 0
    unknown: int = 0

    def to_dict(self) -> dict[str, float | int]:
        return {
            "total": round(self.total, 5),
            "fills": self.fills,
            "estimated": self.estimated,
            "actual": self.actual,
            "unknown": self.unknown,
        }


def fees_paid_since(db: sqlite3.Connection, since: int, paper: bool) -> FeesPaid:
    out = FeesPaid()
    for fee, source in db.execute(
        "SELECT fee, fee_source FROM fills WHERE mode = ? AND timestamp >= ?",
        ("paper" if paper else "live", since),
    ).fetchall():
        out.fills += 1
        if fee is None:
            out.unknown += 1
            continue
        out.total += float(fee)
        if source == "actual":
            out.actual += 1
        else:
            out.estimated += 1
    return out


DAY_START = "paper_day_start"  # meta key: when an evidence epoch last started


def paper_day_start(db: sqlite3.Connection) -> int:
    """What the paper account lost before an evidence epoch started is not a loss of
    the epoch's first day (docs/roadmap/p3-evidence-plan-2.md §3)."""
    r = db.execute("SELECT value FROM meta WHERE key = ?", (DAY_START,)).fetchone()
    return int(r[0]) if r else 0


def realized_pnl_today(
    db: sqlite3.Connection, paper: bool = False, *, net: bool = True
) -> float:
    """Realized P&L booked today (UTC), live only unless paper=True. Negative =
    loss. Net (default) subtracts the known fees of today's fills: a fee is an
    expense on the day it is paid, buys included (docs/architecture/fees.md)."""
    since = start_of_utc_day()
    if paper:
        since = max(since, paper_day_start(db))
    p = 1 if paper else 0
    trades = db.execute(
        "SELECT COALESCE(SUM(realized_pnl), 0) FROM trades WHERE timestamp >= ? AND paper = ? AND realized_pnl IS NOT NULL",
        (since, p),
    ).fetchone()[0]
    # positions.realized_pnl on a settled row is the lifetime total, which already
    # includes partial sells booked in `trades`. Count only the settlement leg here
    # (the shares still held at resolution), so each dollar is counted once.
    settled = db.execute(
        "SELECT COALESCE(SUM(shares * (settled_outcome - avg_price)), 0) FROM positions"
        " WHERE status = 'settled' AND closed_at >= ? AND paper = ? AND settled_outcome IS NOT NULL",
        (since, p),
    ).fetchone()[0]
    gross = float(trades) + float(settled)
    return gross - fees_paid_since(db, since, paper).total if net else gross


def shares_sold_without_basis_since(
    db: sqlite3.Connection, since: int, paper: bool = False
) -> float:
    """Shares sold since `since` that the ledger had no cost basis for
    (BASIS_UNKNOWN audits): their realized P&L is unknown and is not in
    realized_pnl_today()."""
    mode = "paper" if paper else "live"
    total = 0.0
    for (payload,) in db.execute(
        "SELECT payload FROM audit_log WHERE type = 'BASIS_UNKNOWN' AND timestamp >= ?",
        (since,),
    ).fetchall():
        try:
            d = json.loads(payload)
        except ValueError:
            continue
        if d.get("mode", "live") == mode:
            total += float(d.get("shares_without_basis") or 0.0)
    return round(total, 6)


# ── Positions ────────────────────────────────────────────────────────────────
def get_open_positions(db: sqlite3.Connection, paper: bool | None = None) -> list[Row]:
    if paper is None:
        return _all(
            db,
            "SELECT * FROM positions WHERE status = 'open' ORDER BY opened_at DESC, id DESC",
        )
    return _all(
        db,
        "SELECT * FROM positions WHERE status = 'open' AND paper = ? ORDER BY opened_at DESC, id DESC",
        (1 if paper else 0,),
    )


def find_open_position(
    db: sqlite3.Connection, market_id: str, side: str, paper: bool
) -> Row | None:
    return _one(
        db,
        "SELECT * FROM positions WHERE status = 'open' AND market_id = ? AND side = ? AND paper = ? LIMIT 1",
        (market_id, side, 1 if paper else 0),
    )


class OpenFill(TypedDict):
    market_id: str
    slug: str | None
    question: str | None
    category: str | None
    event_id: str | None
    asset_id: str
    side: str
    shares: float
    price: float
    paper: bool
    model_prob: float | None
    market_prob: float | None
    timestamp: NotRequired[int]  # the fill's own time; now when not given


def apply_buy_fill(db: sqlite3.Connection, f: OpenFill) -> Row:
    """Add a buy fill: open a position or average into the existing one."""
    existing = find_open_position(db, f["market_id"], f["side"], f["paper"])
    if existing:
        shares = existing["shares"] + f["shares"]
        avg = (
            existing["shares"] * existing["avg_price"] + f["shares"] * f["price"]
        ) / shares
        db.execute(
            "UPDATE positions SET shares = ?, avg_price = ? WHERE id = ?",
            (shares, avg, existing["id"]),
        )
        return {**existing, "shares": shares, "avg_price": avg}
    cur = db.execute(
        """INSERT INTO positions (market_id, slug, question, category, event_id, asset_id, side, shares, avg_price, paper, status, opened_at, model_prob_at_entry, market_prob_at_entry)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)""",
        (
            f["market_id"],
            f["slug"],
            f["question"],
            f["category"],
            f["event_id"],
            f["asset_id"],
            f["side"],
            f["shares"],
            f["price"],
            1 if f["paper"] else 0,
            f.get("timestamp") or now_sec(),
            f["model_prob"],
            f["market_prob"],
        ),
    )
    row = _one(db, "SELECT * FROM positions WHERE id = ?", (cur.lastrowid,))
    assert row is not None
    return row


def apply_sell_fill(
    db: sqlite3.Connection,
    market_id: str,
    side: str,
    shares: float,
    price: float,
    paper: bool,
) -> float | None:
    """Reduce a position by a sell fill. Returns realized P&L for the sold shares (None if no local position)."""
    pos = find_open_position(db, market_id, side, paper)
    if not pos:
        return None
    sold = min(shares, pos["shares"])
    pnl = sold * (price - pos["avg_price"])
    remaining = pos["shares"] - sold
    if remaining <= 1e-6:
        db.execute(
            "UPDATE positions SET shares = 0, status = 'closed', closed_at = ?, realized_pnl = COALESCE(realized_pnl, 0) + ? WHERE id = ?",
            (now_sec(), pnl, pos["id"]),
        )
    else:
        db.execute(
            "UPDATE positions SET shares = ?, realized_pnl = COALESCE(realized_pnl, 0) + ? WHERE id = ?",
            (remaining, pnl, pos["id"]),
        )
    return pnl


def settled_positions(db: sqlite3.Connection, paper: bool | None = None) -> list[Row]:
    if paper is None:
        return _all(
            db,
            "SELECT * FROM positions WHERE status = 'settled' ORDER BY closed_at DESC",
        )
    return _all(
        db,
        "SELECT * FROM positions WHERE status = 'settled' AND paper = ? ORDER BY closed_at DESC",
        (1 if paper else 0,),
    )


# ── Risk snapshots ───────────────────────────────────────────────────────────
_SNAP_COLS = (
    "timestamp",
    "cash_balance",
    "portfolio_value",
    "open_exposure",
    "available_bankroll",
    "daily_pnl",
    "drawdown_current",
    "drawdown_max",
    "positions_count",
    "circuit_breaker_on",
    "mode",
    "valuation",
    "fee_incomplete",
)
# A paper snapshot counts only when its positions were valued on their bids.
# Those from before 0.11.2 valued them at cost: another scale (v0.11.1 §7.3).
_COUNTS = "(mode = 'live' OR valuation IS NOT NULL)"

SnapshotMode = Literal["paper", "live"]


def snapshot_mode(paper: bool) -> SnapshotMode:
    return "paper" if paper else "live"


def insert_risk_snapshot(db: sqlite3.Connection, s: Row) -> int:
    """`s["mode"]` is required: a snapshot always belongs to one account (paper or live)."""
    if s.get("mode") not in ("paper", "live"):
        raise ValueError("risk snapshot needs mode 'paper' or 'live'")
    cur = db.execute(
        f"INSERT INTO risk_snapshots ({', '.join(_SNAP_COLS)}) VALUES ({', '.join('?' for _ in _SNAP_COLS)})",
        tuple(s.get(k) for k in _SNAP_COLS),
    )
    return int(cur.lastrowid or 0)


def get_latest_snapshot(db: sqlite3.Connection, mode: SnapshotMode) -> Row | None:
    return _one(
        db,
        f"SELECT * FROM risk_snapshots WHERE mode = ? AND {_COUNTS} ORDER BY timestamp DESC, id DESC LIMIT 1",
        (mode,),
    )


def snapshots_since(
    db: sqlite3.Connection, since: int, mode: SnapshotMode, after_id: int = 0
) -> list[Row]:
    return _all(
        db,
        "SELECT * FROM risk_snapshots WHERE timestamp >= ? AND mode = ? AND id > ?"
        " ORDER BY timestamp ASC, id ASC",
        (since, mode, after_id),
    )


class AccountUnknownError(RuntimeError):
    """What the account is worth now cannot be told: nothing new is opened."""


def baseline_snapshot(
    db: sqlite3.Connection, now: int, mode: SnapshotMode, after_id: int = 0
) -> Row | None:
    """What the day's P&L is measured from: the latest snapshot at least 24 h old,
    however old, or the account's first one while it is younger than that. So a gap
    in the snapshots never hides a loss (v0.11.1 §7.1). None: no snapshot yet."""
    where = f"mode = ? AND id > ? AND {_COUNTS}"
    if (
        _one(
            db, f"SELECT 1 FROM risk_snapshots WHERE {where} LIMIT 1", (mode, after_id)
        )
        is None
    ):
        return None
    r = _one(
        db,
        f"SELECT * FROM risk_snapshots WHERE {where} AND portfolio_value IS NOT NULL AND timestamp <= ?"
        " ORDER BY timestamp DESC, id DESC LIMIT 1",
        (mode, after_id, now - 86_400),
    ) or _one(
        db,
        f"SELECT * FROM risk_snapshots WHERE {where} AND portfolio_value IS NOT NULL"
        " ORDER BY timestamp ASC, id ASC LIMIT 1",
        (mode, after_id),
    )
    if r is None:
        raise AccountUnknownError(f"the {mode} account's snapshots cannot be read")
    return r


def max_portfolio_value(
    db: sqlite3.Connection, mode: SnapshotMode, after_id: int = 0
) -> float | None:
    v = db.execute(
        f"SELECT MAX(portfolio_value) FROM risk_snapshots WHERE mode = ? AND id > ? AND {_COUNTS}",
        (mode, after_id),
    ).fetchone()[0]
    return None if v is None else float(v)


# ── Alerts ───────────────────────────────────────────────────────────────────
def insert_alert(db: sqlite3.Connection, a: Row) -> None:
    db.execute(
        "INSERT INTO alerts (timestamp, market_id, slug, question, edge, model_prob, market_prob, confidence,"
        " net_edge, fee_class) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            now_sec(),
            a["market_id"],
            a.get("slug"),
            a.get("question"),
            a["edge"],
            a["model_prob"],
            a["market_prob"],
            a["confidence"],
            a.get("net_edge"),
            a.get("fee_class"),
        ),
    )


def recent_alerts(db: sqlite3.Connection, limit: int = 20) -> list[Row]:
    return _all(db, "SELECT * FROM alerts ORDER BY timestamp DESC LIMIT ?", (limit,))
