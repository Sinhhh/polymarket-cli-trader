"""`run --status` autonomy lines (roadmap v0.11 §10). Read-only: the anomaly
checks run again here, without writing an audit."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any

from ..db import now_sec, start_of_utc_day
from ..db.repo import baseline_snapshot, get_latest_snapshot
from ..risk.circuit_breaker import paper_epoch_start
from ..utils.bot_config import bool_setting, num_setting
from ..utils.fmt import c
from .epochs import EpochPnl, epoch_pnl, open_epoch, start_line, start_problem
from .reconcile import Anomaly, find_anomalies
from .steps import Unreviewed, unreviewed

QUOTA_STATUSES = ("filled", "partial", "pending")


@dataclass
class StuckExits:
    """Held positions whose exit could not be judged for want of research."""

    positions: int = 0
    cycles: int = 0  # position-cycles
    longest_seconds: int = 0  # first to last of cycles in a row, so at least this


def stuck_exits(db: sqlite3.Connection, epoch_id: int) -> StuckExits:
    """Counts only (roadmap v0.12 §4.5): it decides later whether an exit rule is
    needed, and shows no price and no P&L."""
    rows = db.execute(
        """SELECT position_id, run_id, created_at FROM autonomy_decisions
           WHERE kind = 'exit' AND status = 'skipped' AND epoch_id = ?
             AND reason LIKE 'unreviewed (%' ORDER BY position_id, run_id""",
        (epoch_id,),
    ).fetchall()
    out = StuckExits(len({r["position_id"] for r in rows}), len(rows))
    prev, start = None, 0
    for r in rows:
        in_a_row = (
            prev is not None
            and prev["position_id"] == r["position_id"]
            and prev["run_id"] + 1 == r["run_id"]
        )
        start = start if in_a_row else int(r["created_at"])
        out.longest_seconds = max(out.longest_seconds, int(r["created_at"]) - start)
        prev = r
    return out


@dataclass
class AutonomyStatus:
    on: bool
    epoch_id: int | None
    epoch_since: int | None
    entries_today: int
    max_per_day: int
    open_positions: int
    max_open: int
    degraded: str | None
    epochs: list[EpochPnl] = field(default_factory=list)
    last_decisions: list[dict[str, Any]] = field(default_factory=list)
    anomalies: list[Anomaly] = field(default_factory=list)
    # The paper account at its last valid snapshot, and the snapshot its daily
    # P&L is measured from.
    account: dict[str, Any] | None = None
    baseline_at: int | None = None
    # Open runtime positions the last review had no usable view of (v0.11.1 §5.2).
    unreviewed: list[Unreviewed] = field(default_factory=list)
    stuck: StuckExits | None = None  # of the epoch in progress
    # Why the evidence epoch whose plan is set cannot start yet.
    waiting: str | None = None


def _marks(db: sqlite3.Connection) -> dict[int, float]:
    """The latest paper review's walked bid per share, by position."""
    from ..history.store import REVIEW_OBSERVATION, events

    out: dict[int, float] = {}
    for e in events(db, REVIEW_OBSERVATION):
        p = e["payload"]
        if (
            p.get("mode") == "paper"
            and p.get("position_id") is not None
            and p.get("gross_vwap") is not None
        ):
            out[int(p["position_id"])] = float(p["gross_vwap"])
    return out


def _baseline_at(db: sqlite3.Connection, account: dict[str, Any] | None) -> int | None:
    if account is None:
        return None
    try:
        b = baseline_snapshot(
            db, int(account["timestamp"]), "paper", paper_epoch_start(db)
        )
    except RuntimeError:
        return None
    return int(b["timestamp"]) if b else None


def _account_lines(s: AutonomyStatus) -> list[str]:
    a = s.account
    if a is None or a["portfolio_value"] is None:
        return []
    line = (
        f"  Account        equity ${a['portfolio_value']:,.2f} (cash ${a['cash_balance'] or 0:,.2f})"
        f" · drawdown {(a['drawdown_current'] or 0) * 100:.1f}% · 24 h {_money(a['daily_pnl'] or 0)}"
        f" · {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(a['timestamp']))}"
    )
    out = [line + (" · an exit fee is unknown" if a["fee_incomplete"] else "")]
    age = (int(a["timestamp"]) - s.baseline_at) / 3600 if s.baseline_at else 0
    if age > 48:
        out.append(
            c.yellow(
                f"  ⚠ The 24 h figure's baseline is {age:.0f} h old: no valid snapshot between"
            )
        )
    return out


def autonomy_status(
    db: sqlite3.Connection, degraded: str | None = None
) -> AutonomyStatus | None:
    """None when autonomy has never run and is off: no lines to show."""
    on = bool_setting("autonomy.paper")
    has_epochs = (
        db.execute("SELECT 1 FROM autonomy_epochs LIMIT 1").fetchone() is not None
    )
    anomalies = find_anomalies(db)
    if not on and not has_epochs and not anomalies:
        return None
    e = open_epoch(db)
    marks = ", ".join("?" for _ in QUOTA_STATUSES)
    today = db.execute(
        f"SELECT COUNT(*) FROM autonomy_decisions WHERE kind = 'entry' AND status IN ({marks}) AND created_at >= ?",
        (*QUOTA_STATUSES, start_of_utc_day()),
    ).fetchone()[0]
    open_ = db.execute(
        "SELECT COUNT(*) FROM positions WHERE paper = 1 AND status = 'open' AND source = 'runtime'"
    ).fetchone()[0]
    account = get_latest_snapshot(db, "paper")
    blocked = {a.position_id for a in anomalies if a.position_id is not None}
    return AutonomyStatus(
        on=on,
        epoch_id=int(e["id"]) if e else None,
        epoch_since=int(e["started_at"]) if e else None,
        entries_today=int(today),
        max_per_day=int(num_setting("autonomy.max_entries_per_day")),
        open_positions=int(open_),
        max_open=int(num_setting("autonomy.max_open_positions")),
        degraded=degraded,
        epochs=epoch_pnl(db, _marks(db), blocked)[:3],
        last_decisions=[
            dict(r)
            for r in db.execute(
                """SELECT d.kind, d.market_id, d.side, d.shares, d.status, d.reason, d.decision_vwap,
                          p.slug FROM autonomy_decisions d
                   LEFT JOIN positions p ON p.id = d.position_id
                   ORDER BY d.id DESC LIMIT 3"""
            )
        ],
        anomalies=anomalies,
        account=account,
        baseline_at=_baseline_at(db, account),
        unreviewed=unreviewed(db),
        stuck=stuck_exits(db, int(e["id"])) if e else None,
        waiting=start_problem(db),
    )


def _money(x: float) -> str:
    return ("+" if x >= 0 else "−") + f"${abs(x):,.2f}"


def _decision(d: dict[str, Any]) -> str:
    text = f"{d['kind']} {d.get('slug') or d['market_id']} {d['status']}"
    if d["status"] in ("filled", "partial") and d.get("shares"):
        px = f" @{d['decision_vwap']:.2f}" if d.get("decision_vwap") else ""
        text += f" {d['shares']:g} {str(d.get('side') or '').upper()}{px}"
    elif d.get("reason"):
        text += f" ({d['reason'][:60]})"
    return text


def render_autonomy(s: AutonomyStatus) -> list[str]:
    lines = [
        c.red(
            f"  ✗ Anomaly: {a.detail}"
            + (" (entries blocked until it is resolved)" if a.blocks_entries else "")
        )
        for a in s.anomalies[:5]
    ]
    if len(s.anomalies) > 5:
        lines.append(c.red(f"    … and {len(s.anomalies) - 5} more"))
    if not s.on:
        lines.append(c.dim("  Autonomy       off"))
    else:
        since = (
            time.strftime(" since %Y-%m-%d", time.gmtime(s.epoch_since))
            if s.epoch_since
            else ""
        )
        epoch = (
            f"epoch {s.epoch_id}{since}"
            if s.epoch_id
            else f"no epoch yet ({'waiting' if s.waiting else 'next cycle'})"
        )
        current = next((e for e in s.epochs if e.epoch_id == s.epoch_id), None)
        if current is not None:
            epoch = f"epoch {s.epoch_id} ({current.kind}){since}"
        lines.append(
            f"  Autonomy       on (paper) · {epoch} · entries today {s.entries_today}/{s.max_per_day}"
            f" · open {s.open_positions}/{s.max_open} · degraded: {s.degraded or 'no'}"
        )
        if current is not None and current.evidence_plan:
            lines.append(f"  Evidence plan  {current.evidence_plan[:12]}…")
        if current is not None and current.start:
            lines.append(f"  Epoch start    {start_line(current.start)}")
        if s.waiting:
            lines.append(
                c.yellow(f"  ⚠ The evidence epoch has not started: {s.waiting}")
            )
    lines += _account_lines(s)
    for u in s.unreviewed:
        lines.append(
            c.yellow(
                f"  ⚠ Unreviewed   {u.name} for {(now_sec() - u.since) / 3600:.1f} h: {u.reason}"
            )
        )
    if s.stuck and s.stuck.cycles:
        lines.append(
            f"  Stuck exits    {s.stuck.positions} position(s) in {s.stuck.cycles} review(s)"
            f" this epoch, longest {s.stuck.longest_seconds / 3600:.1f} h (no usable research)"
        )
    if s.epochs:
        # A person watching for faults needs these figures; they decide nothing.
        lines.append("  Runtime P&L    " + c.dim("(monitoring, not a read)"))
    for e in s.epochs:
        label = "                 "
        tag = f"epoch {e.epoch_id} ({e.kind}{', final' if e.final else ''})"
        if e.ended_at is not None and e.open_positions:
            body = f"{tag}: ended, {e.open_positions} position(s) still open · realized {_money(e.realized)}"
        else:
            body = (
                f"{tag}: realized {_money(e.realized)}"
                f" · unrealized {_money(e.unrealized)} · fees ${e.fees:,.2f}"
            )
            if e.slippage_pp:
                avg = sum(e.slippage_pp) / len(e.slippage_pp)
                body += f" · slippage avg {avg:.1f}pp ({e.fills} fills)"
        excluded = []
        if e.excluded_fees_unknown:
            excluded.append(f"{e.excluded_fees_unknown} fees_unknown")
        if e.excluded_anomaly:
            excluded.append(f"{e.excluded_anomaly} anomaly")
        if excluded:
            body += " · excluded: " + ", ".join(excluded)
        if e.budget_changes:
            n = e.budget_changes
            body += f" · research budget changed {n} time{'s' if n > 1 else ''}"
        lines.append(label + body)
    if s.last_decisions:
        lines.append(
            "  Last decisions " + " · ".join(_decision(d) for d in s.last_decisions)
        )
    return lines
