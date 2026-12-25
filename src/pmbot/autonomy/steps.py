"""The runtime's autonomy steps (roadmap v0.11 §3): reconcile, exits, entries.

The cycle order is reconcile → settlements → review → exits → scan → entries:
exits run before entries, so a cycle that fails halfway has reduced exposure,
not added to it. The runtime computes no risk of its own. It selects and ranks;
prepare_order and commit_prepared apply every limit, and the quotas here are
re-counted inside the commit transaction."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..db import now_sec, start_of_utc_day
from ..db.repo import find_open_position, get_open_positions, realized_pnl_today
from ..polymarket.fresh import fresh_markets
from ..polymarket.normalize import market_probability
from ..polymarket.public import fetch_order_book
from ..polymarket.types import PmMarket
from ..risk.mandate import kill_switch_on
from ..trading.ledger import atomic, current_epoch_id
from ..trading.orders import (
    CommitRefusedError,
    OrderOutcome,
    OrderRejectedError,
    OrderRequest,
    OrderUnknownError,
    commit_prepared,
    prepare_order,
)
from ..utils.bot_config import bool_setting, num_setting
from .epochs import sync_epoch
from .reconcile import ReconcileResult, find_anomalies, reconcile

# Counted toward the entry quotas (§6.1); the rest never use quota.
QUOTA_STATUSES = ("filled", "partial", "pending")
# Commit refusals that say nothing about the report: it is decided again next cycle.
UNDECIDED = ("kill_switch", "settings_changed", "lock_busy")
# Review actions recorded as a skipped exit decision on a runtime position.
RECORDED_SKIPS = ("REASSESS", "WATCH", "NO EXIT LIQUIDITY", "REFRESH", "UNKNOWN")


class StepSkipped(Exception):
    """A step that did not run, and why (the cycle records it as skipped)."""


@dataclass
class Cycle:
    """What one cycle's steps hand each other."""

    run_id: int
    reconcile: ReconcileResult | None = None
    reconcile_failed: bool = False
    review_rows: list[Any] = field(default_factory=list)
    scan: Any = None  # commands.scan.ScanResult
    research_failed: int = 0
    researched: int = 0
    research_blocked: str | None = None
    failed_steps: list[str] = field(default_factory=list)
    epoch_id: int | None = None


_current: Cycle | None = None


def begin_cycle(run_id: int) -> Cycle:
    global _current
    _current = Cycle(run_id)
    return _current


def current() -> Cycle:
    return _current if _current is not None else begin_cycle(0)


def autonomy_on() -> bool:
    return bool_setting("autonomy.paper")


# --- decisions ---------------------------------------------------------------------


def insert_decision(db: sqlite3.Connection, **f: Any) -> int:
    f.setdefault("created_at", now_sec())
    cols = list(f)
    cur = db.execute(
        f"INSERT INTO autonomy_decisions ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
        tuple(f[c] for c in cols),
    )
    return int(cur.lastrowid or 0)


def decision_status(out: OrderOutcome) -> str:
    """The decision mirrors its order (§9.10): nothing filled is 'unfilled'."""
    if out.shares <= 1e-9:
        return "unfilled"
    if out.requested_shares is not None and out.shares + 1e-9 < out.requested_shares:
        return "partial"
    return "filled"


def _decision_hook(
    base: dict[str, Any], p: Any
) -> Callable[[sqlite3.Connection, OrderOutcome], None]:
    def hook(db: sqlite3.Connection, out: OrderOutcome) -> None:
        insert_decision(
            db,
            **base,
            shares=out.requested_shares,
            bound=p.bound,
            prepared_book_at=p.fetched_at,
            committed_at=time.time(),
            status=decision_status(out),
            order_ref=out.order_ref,
            epoch_id=current_epoch_id(db),
        )

    return hook


def _place(
    db: sqlite3.Connection,
    req: OrderRequest,
    base: dict[str, Any],
    recheck: Callable[[sqlite3.Connection], str | None] | None = None,
) -> tuple[str, str | None]:
    """Prepare and commit one runtime order, with its decision in the commit
    TX. A stale prepare is prepared once more. Returns (status, reason); a
    refusal writes a 'rejected' decision in its own transaction."""
    reason: str | None = None
    blocked = 0
    for attempt in range(2):
        try:
            p = prepare_order(db, req)
            out = commit_prepared(
                db, p, recheck=recheck, on_commit=_decision_hook(base, p)
            )
            return decision_status(out), None
        except CommitRefusedError as e:
            reason = str(e)
            if e.code == "stale_prepare" and attempt == 0:
                continue
            if e.code in UNDECIDED:
                blocked = 1
            break
        except OrderUnknownError:
            raise  # it may have gone through: the step fails, nothing is refused
        except OrderRejectedError as e:
            reason = str(e)
            if req.action == "buy" and kill_switch_on():
                blocked = 1  # `kill` came in the middle of the step
            break
        except sqlite3.IntegrityError as e:
            # The decision's unique index: another decision for the same report or
            # verdict committed first. The TX rolled back as a whole.
            return "duplicate", str(e)
    with atomic(db):
        insert_decision(
            db,
            **base,
            shares=req.shares,
            status="skipped" if blocked else "rejected",
            reason=(reason or "refused")[:300],
            blocked=blocked,
            epoch_id=current_epoch_id(db),
        )
    return "blocked" if blocked else "rejected", reason


# --- step 0: reconcile -----------------------------------------------------------


def step_reconcile(db: sqlite3.Connection) -> dict[str, int]:
    ctx = current()
    ctx.reconcile_failed = True  # until it finishes
    ctx.epoch_id = sync_epoch(db)
    r = reconcile(db)
    ctx.reconcile, ctx.reconcile_failed = r, False
    out: dict[str, Any] = {"repaired": r.repaired, "anomalies": len(r.anomalies)}
    if r.anomalies:
        out["warning"] = f"{len(r.anomalies)} anomaly(ies): {r.anomalies[0].detail}"
    return out


# --- step 3: exits ---------------------------------------------------------------


def step_exits(db: sqlite3.Connection) -> dict[str, int]:
    """EXIT on an open runtime paper position becomes a paper sell of its
    current ledger shares. Other positions are never touched."""
    ctx = current()
    if ctx.reconcile is None:
        raise StepSkipped("reconcile did not complete")
    counts = {"exits": 0, "rejected": 0, "skipped": 0}
    blocked = ctx.reconcile.blocked_positions()
    todo: list[tuple[Any, dict[str, Any]]] = []
    for row in ctx.review_rows:
        if row.position_id is None:
            continue
        pos = db.execute(
            "SELECT * FROM positions WHERE id = ?", (row.position_id,)
        ).fetchone()
        if (
            pos is None
            or pos["paper"] != 1
            or pos["status"] != "open"
            or pos["source"] != "runtime"
        ):
            continue
        if db.execute(
            "SELECT 1 FROM autonomy_decisions WHERE kind = 'exit' AND position_id = ? AND review_key = ?",
            (pos["id"], ctx.run_id),
        ).fetchone():
            continue  # this verdict already has its decision
        base = {
            "run_id": ctx.run_id,
            "kind": "exit",
            "market_id": pos["market_id"],
            "position_id": pos["id"],
            "review_key": ctx.run_id,
            "side": pos["side"],
            "report_id": row.report_id,
            "decision_vwap": row.gross_vwap,
            "decision_book_at": row.book_at,
        }
        if row.action != "EXIT":
            if row.action in RECORDED_SKIPS:
                with atomic(db):
                    insert_decision(
                        db,
                        **base,
                        shares=pos["shares"],
                        status="skipped",
                        reason=row.action,
                        epoch_id=current_epoch_id(db),
                    )
                counts["skipped"] += 1
            continue
        if pos["id"] in blocked:
            with atomic(db):
                insert_decision(
                    db,
                    **base,
                    shares=pos["shares"],
                    status="skipped",
                    reason="anomaly on this position",
                    epoch_id=current_epoch_id(db),
                )
            counts["skipped"] += 1
            continue
        todo.append((pos, base))
    if not todo:
        return counts
    fetched = fresh_markets([p["market_id"] for p, _ in todo])
    for pos, base in todo:
        market = fetched.markets.get(pos["market_id"])
        if market is None:
            with atomic(db):
                insert_decision(
                    db,
                    **base,
                    shares=pos["shares"],
                    status="rejected",
                    reason=f"market unavailable ({fetched.error or 'not returned'})",
                    epoch_id=current_epoch_id(db),
                )
            counts["rejected"] += 1
            continue
        # The ledger's shares now, never a cached number (§5.2, §6.3).
        held = find_open_position(db, pos["market_id"], pos["side"], True)
        shares = float(held["shares"]) if held else 0.0
        req = OrderRequest(
            market=market,
            side=pos["side"],
            action="sell",
            shares=shares,
            paper=True,
            source="runtime",
            exit_reference=base["decision_vwap"],
        )
        status, _ = _place(db, req, base)
        counts["exits" if status in ("filled", "partial") else "rejected"] += 1
    return counts


# --- step 5: entries ---------------------------------------------------------------


def _quota_count(db: sqlite3.Connection, where: str, params: tuple[Any, ...]) -> int:
    marks = ", ".join("?" for _ in QUOTA_STATUSES)
    return int(
        db.execute(
            f"SELECT COUNT(*) FROM autonomy_decisions WHERE kind = 'entry' AND status IN ({marks}) AND {where}",
            (*QUOTA_STATUSES, *params),
        ).fetchone()[0]
    )


def quota_problem(db: sqlite3.Connection, run_id: int) -> str | None:
    """The three autonomy quotas, counted by status (§6.1). Also run inside
    the commit TX, so two entries cannot both take the last slot."""
    per_cycle = _quota_count(db, "run_id = ?", (run_id,))
    cap = num_setting("autonomy.max_entries_per_cycle")
    if per_cycle >= cap:
        return f"max_entries_per_cycle reached ({per_cycle}/{cap:g})"
    today = _quota_count(db, "created_at >= ?", (start_of_utc_day(),))
    cap = num_setting("autonomy.max_entries_per_day")
    if today >= cap:
        return f"max_entries_per_day reached ({today}/{cap:g})"
    open_ = int(
        db.execute(
            "SELECT COUNT(*) FROM positions WHERE paper = 1 AND status = 'open' AND source = 'runtime'"
        ).fetchone()[0]
    ) + int(
        db.execute(
            "SELECT COUNT(*) FROM autonomy_decisions WHERE kind = 'entry' AND status = 'pending'"
        ).fetchone()[0]
    )
    cap = num_setting("autonomy.max_open_positions")
    if open_ >= cap:
        return f"max_open_positions reached ({open_}/{cap:g})"
    return None


def degraded_reason(db: sqlite3.Connection, ctx: Cycle) -> str | None:
    """Reduce-only for this cycle (§6.2): entries are suspended, exits run."""
    if ctx.failed_steps:
        return f"step failed this cycle ({', '.join(ctx.failed_steps)})"
    prev = db.execute(
        "SELECT id, status FROM runs WHERE id < ? AND status != 'running' ORDER BY id DESC LIMIT 1",
        (ctx.run_id,),
    ).fetchone()
    if prev is not None and prev["status"] in ("partial", "blocked"):
        return f"previous cycle #{prev['id']} was {prev['status']}"
    if ctx.reconcile is not None:
        # Read again: this cycle's settlements may have found one.
        blocking = [a for a in find_anomalies(db) if a.blocks_entries]
        if blocking or any(a.blocks_entries for a in ctx.reconcile.anomalies):
            return f"{len(blocking) or 1} reconcile anomaly(ies)"
    if ctx.research_blocked:
        return f"research blocked: {ctx.research_blocked}"
    tried = ctx.researched + ctx.research_failed
    if tried and ctx.research_failed * 2 > tried:
        return f"research failed for {ctx.research_failed} of {tried} markets tried"
    return None


@dataclass
class Candidate:
    market: PmMarket
    report: Any
    fetched: dict[str, Any]
    kelly: Any
    book_error: str | None = None


def _candidates(db: sqlite3.Connection, ctx: Cycle) -> tuple[list[Candidate], int, int]:
    """This cycle's scan rows with a valid non-shadow report and no open paper
    position in the market, sized exactly as analyze would. Returns the
    candidates, how many were tried and how many had a book that failed."""
    from ..history.snapshots import fetch_books
    from ..research import cache_stale_reason, latest_report
    from ..trading.ai_policy import adaptive_kelly
    from ..trading.bankroll import get_bankroll

    s = ctx.scan
    if s is None:
        return [], 0, 0
    held = {p["market_id"] for p in get_open_positions(db, True)}
    out: list[Candidate] = []
    tried = book_failed = 0
    bankroll = get_bankroll(db, True).available
    # Read again: other markets' research ran since the scan listed these (§3.1).
    rows = [r for r in s.rows if r.stale is None and r.market_id not in held]
    now = fresh_markets([r.market_id for r in rows if r.market_id in s.markets])
    for row in rows:
        listed = s.markets.get(row.market_id)
        if listed is None:
            continue
        m = now.markets.get(row.market_id, listed)
        report = latest_report(db, m.id)
        if (
            report is None
            or getattr(report, "shadow", False)
            or report.id != row.report_id
        ):
            continue
        if cache_stale_reason(report, market_probability(m)) is not None:
            continue
        tried += 1
        if row.market_id in now.markets:
            fetched = fetch_books(m, fetch_order_book)
            errors = [
                f"{side}: {f.error}" for side, f in fetched.items() if f.book is None
            ]
        else:
            fetched = {}
            errors = [f"market not read again: {now.error or 'not returned'}"]
        book_failed += bool(errors)
        out.append(
            Candidate(
                m,
                report,
                fetched,
                adaptive_kelly(m, report, bankroll, fetched),
                "; ".join(errors) or None,
            )
        )
    out.sort(key=lambda c: -(c.kelly.executable_edge if c.kelly.shares > 0 else -1))
    return out, tried, book_failed


def step_entries(db: sqlite3.Connection) -> dict[str, int]:
    from ..trading.ai_policy import adaptive_kelly
    from ..trading.bankroll import get_bankroll

    ctx = current()
    if ctx.reconcile is None:
        raise StepSkipped("reconcile did not complete")
    if ctx.scan is None:
        raise StepSkipped("no scan results this cycle")
    counts: dict[str, Any] = {"entries": 0, "rejected": 0, "skipped": 0, "blocked": 0}
    cands, tried, book_failed = _candidates(db, ctx)
    block = None
    if kill_switch_on():
        block = "kill switch is on"
    elif (reason := degraded_reason(db, ctx)) is not None:
        block = f"degraded: {reason}"
    elif tried and book_failed * 2 > tried:
        block = f"degraded: {book_failed} of {tried} candidates' market data failed to fetch"
    elif realized_pnl_today(db, True) <= -num_setting("mandate.max_daily_loss"):
        block = "daily loss limit reached"
    min_edge = max(
        num_setting("autonomy.min_net_edge"), num_setting("risk.min_edge_threshold")
    )
    for c in cands:
        m = c.market
        # Ranked on the step's opening bankroll; sized on the bankroll now, as
        # the AI policy re-sizes it: an earlier entry this cycle spent cash.
        k = adaptive_kelly(m, c.report, get_bankroll(db, True).available, c.fetched)
        exists = db.execute(
            "SELECT 1 FROM autonomy_decisions WHERE kind = 'entry' AND market_id = ? AND report_id = ? AND blocked = 0",
            (m.id, c.report.id),
        ).fetchone()
        if exists:
            continue  # a report produces at most one entry decision (§5.1)
        books_at = [f.fetched_at for f in c.fetched.values() if f.book is not None]
        base = {
            "run_id": ctx.run_id,
            "kind": "entry",
            "market_id": m.id,
            "report_id": c.report.id,
            "side": k.side,
            "net_edge": k.executable_edge if k.shares > 0 else None,
            "model_prob": c.report.probability_yes,
            "market_prob": market_probability(m),
            "decision_vwap": k.entry_price if k.pricing_source == "clob" else None,
            "decision_book_at": min(books_at) if books_at else None,
        }
        cycle_block = block or quota_problem(db, ctx.run_id)
        if cycle_block:
            with atomic(db):
                insert_decision(
                    db,
                    **base,
                    shares=k.shares,
                    status="skipped",
                    reason=cycle_block,
                    blocked=1,
                    epoch_id=current_epoch_id(db),
                )
            counts["blocked"] += 1
            counts.setdefault("block_reason", cycle_block)
            continue
        if c.book_error:
            with atomic(db):
                insert_decision(
                    db,
                    **base,
                    shares=None,
                    status="rejected",
                    reason=f"market data unavailable ({c.book_error})"[:300],
                    epoch_id=current_epoch_id(db),
                )
            counts["rejected"] += 1
            continue
        reason = None
        if k.shares <= 0:
            reason = k.skipped_reason or "Kelly sized 0 shares"
        elif k.executable_edge < min_edge - 1e-9:
            reason = (
                f"net edge {k.executable_edge * 100:.1f}pp < {min_edge * 100:.1f}pp"
            )
        if reason:
            with atomic(db):
                insert_decision(
                    db,
                    **base,
                    shares=k.shares,
                    status="skipped",
                    reason=reason[:300],
                    epoch_id=current_epoch_id(db),
                )
            counts["skipped"] += 1
            continue
        req = OrderRequest(
            market=m,
            side=k.side,
            action="buy",
            shares=k.shares,
            paper=True,
            source="runtime",
            model_prob=c.report.probability_yes,
            market_prob=market_probability(m),
        )
        status, why = _place(
            db, req, base, recheck=lambda d: quota_problem(d, ctx.run_id)
        )
        if status == "blocked":
            counts["blocked"] += 1
            counts.setdefault("block_reason", why)
        else:
            counts["entries" if status in ("filled", "partial") else "rejected"] += 1
    result: dict[str, Any] = {k: v for k, v in counts.items() if k != "block_reason"}
    if block or "block_reason" in counts:
        result["warning"] = f"entries skipped: {block or counts['block_reason']}"
    return result
